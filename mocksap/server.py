"""The HTTP front end: routing, CSRF, authentication and fault injection."""
from __future__ import annotations

import base64
import datetime as _dt
import json
import random
import re
import secrets
import socketserver
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

from . import bapi, batch, clock as clocks, db, idoc, messages, metadata, oauth
from .store import open_items as _open_items, set_open_item as _set_open_item
from .odata import SapError, error_payload, whole_number
from .schema import SERVICES, service_for_path
from .service import (JSON_CT, UNSUPPORTED_STATUSES, Context, Response,
                      dispatch, parse_query)

SYSTEM_ID = "MCK"
UNSAFE = {"POST", "PUT", "PATCH", "MERGE", "DELETE"}

SCENARIOS = {
    "slow": "Delays the response by the configured slow delay",
    "timeout": "Sleeps far longer than any sane client timeout",
    "error": "500 with a Gateway technical error",
    "busy": "503, as when all dialog work processes are busy",
    "auth": "401 with a NetWeaver Basic realm",
    "forbidden": "403, missing authorization object",
    "lock": "423, document locked by another user",
    "precondition": "412, as when the entity was changed after it was read",
    "expired-token": "401 invalid_token, as when a bearer token has run out",
    "notfound": "404 resource not found",
    "csrf": "403 CSRF token validation failed",
}


class Config:
    def __init__(self, **kw):
        self.host = kw.get("host", "127.0.0.1")
        self.port = kw.get("port", 8000)
        self.db_path = kw.get("db_path", ":memory:")
        self.client = kw.get("client", "100")
        self.user = kw.get("user", "MOCKUSER")
        self.basic_auth = kw.get("basic_auth")  # "user:password" or None
        self.oauth = kw.get("oauth")            # "client_id:client_secret" or None
        self.token_ttl = kw.get("token_ttl", 3600)
        self.csrf = kw.get("csrf", True)
        self.require_if_match = kw.get("require_if_match", False)
        self.latency_ms = kw.get("latency_ms", 0)
        self.error_rate = kw.get("error_rate", 0.0)
        self.slow_ms = kw.get("slow_ms", 3000)
        self.log_requests = kw.get("log_requests", True)
        self.quiet = kw.get("quiet", False)
        self.seed_value = kw.get("seed_value", 42)
        self.clock = kw.get("clock", "")  # "YYYY-MM-DDTHH:MM", or real time
        # Two answers that are a matter of the client's conventions rather
        # than of what SAP does (#170). Neither has a setting that brings
        # back the behaviour it replaced: a rollback that follows a write
        # never answers S, and a refused query option is never ignored.
        self.rollback_type = str(kw.get("rollback_type") or "E").upper()
        if self.rollback_type not in bapi.ROLLBACK_TYPES:
            raise ValueError(
                "rollback_type is %s, not %r"
                % (" or ".join(bapi.ROLLBACK_TYPES), kw.get("rollback_type")))
        # None keeps the split: 501 for $search, 400 for the other two.
        self.unsupported_option_status = kw.get("unsupported_option_status")
        if self.unsupported_option_status not in (None,) + UNSUPPORTED_STATUSES:
            raise ValueError(
                "unsupported_option_status is %s, not %r"
                % (" or ".join(str(s) for s in UNSUPPORTED_STATUSES),
                   self.unsupported_option_status))


class Faults:
    """Programmable fault rules, driven through /_mock/faults."""

    def __init__(self):
        self.rules: List[dict] = []
        self._lock = threading.Lock()
        self._next_id = 1

    def add(self, rule: dict) -> dict:
        rule = self._checked(rule)
        with self._lock:
            rule["id"] = self._next_id
            self._next_id += 1
            rule.setdefault("count", 0)  # 0 = unlimited
            rule.setdefault("hits", 0)
            self.rules.append(rule)
            return rule

    @staticmethod
    def _checked(rule: dict) -> dict:
        """The rule, refused here if it could not be applied later (#158).

        A rule is applied to somebody else's request. One that cannot be -
        a status that is not a number, a pattern that does not compile -
        used to be stored with a 201 and then fail every request it matched
        with "Unexpected mock failure", which is a fault, but not the one
        asked for and not one its author could trace to the rule.
        """
        rule = dict(rule)
        if rule.get("status"):
            status = whole_number(rule["status"], "status")
            if not 100 <= status <= 599:
                raise SapError("status is an HTTP status code, not %r"
                               % (rule["status"],), 400)
            rule["status"] = status
        for name in ("count", "delay_ms"):
            if rule.get(name):
                rule[name] = whole_number(rule[name], name)
        for name in ("method", "match", "scenario"):
            if rule.get(name) is not None and not isinstance(rule[name], str):
                raise SapError("%s is text, not %r" % (name, rule[name]), 400)
        # A message is its text, or the whole object a `sap-message` carries.
        if not isinstance(rule.get("message") or "", (str, dict)):
            raise SapError("message is text or a message object, not %r"
                           % (rule["message"],), 400)
        try:
            re.compile(rule.get("match") or "")
        except re.error as bad:
            raise SapError("match is not a regular expression: %s" % bad, 400)
        return rule

    def clear(self) -> int:
        with self._lock:
            n = len(self.rules)
            self.rules = []
            return n

    def match(self, method: str, path: str) -> Optional[dict]:
        with self._lock:
            for rule in list(self.rules):
                # Matched on the method the client sent. HEAD is GET without
                # the body, so a GET rule covers it too; a HEAD rule only HEAD.
                wanted = (rule.get("method") or "").upper()
                if wanted and wanted != method and not (wanted == "GET" and method == "HEAD"):
                    continue
                pattern = rule.get("match", "")
                if pattern and not re.search(pattern, path):
                    continue
                rule["hits"] += 1
                if rule.get("count") and rule["hits"] >= rule["count"]:
                    self.rules.remove(rule)
                return rule
        return None


class MockSap:
    """Holds the shared state of a running mock system."""

    def __init__(self, config: Config):
        self.config = config
        # One connection, and one request on it at a time. Every handler is a
        # sequence - read the row, decide, write it back - and two of those
        # interleaving on a shared connection gave errors neither request
        # deserved and rows from requests that failed (#91). Re-entrant
        # because a $batch holds it and dispatches its members under it.
        self.lock = threading.RLock()
        self.conn = db.open_database(config.db_path)
        db.init_schema(self.conn)
        if db.counts(self.conn)["A_BusinessPartner"] == 0:
            db.seed(self.conn, config.seed_value)
        self.tokens = set()
        self.oauth = None
        if config.oauth:
            client_id, _, client_secret = config.oauth.partition(":")
            self.oauth = oauth.TokenStore(client_id, client_secret,
                                          config.token_ttl, config.user)
        self.faults = Faults()
        self.idoc_posting = idoc.PostingRules()
        self.bapi_behaviour = bapi.BehaviourRules()
        self.unit_of_work = bapi.UnitOfWork()
        # Installed as the process-wide clock, which is what every module
        # that computes a date reads. One mock per process holds one clock;
        # see `clock.py` on why it is an offset rather than a stored instant.
        self.clock = clocks.Clock(config.clock)
        # The clock it displaced is kept so `close` can put it back. A test
        # suite starts many mocks in one process, and a pinned clock left
        # installed after its own mock shut down would move the dates under
        # whatever ran next - which surfaces as a failure in an unrelated
        # test, a long way from the class that pinned it.
        self._previous_clock = clocks.install(self.clock)
        self.started = self.clock.now()
        self.rnd = random.Random(config.seed_value)

    def context(self, base_url: str, client: str, user: Optional[str] = None) -> Context:
        ctx = Context(self.conn, base_url, user or self.config.user, client,
                      require_if_match=self.config.require_if_match)
        ctx.unit_of_work = self.unit_of_work
        ctx.rollback_type = self.config.rollback_type
        ctx.unsupported_option_status = self.config.unsupported_option_status
        return ctx

    def close(self) -> None:
        """Release the database connection; used when a test shuts a mock down.

        Also puts back the clock this mock displaced, so a pinned clock does
        not outlive the mock that pinned it.
        """
        try:
            db.forget(self.conn)
            self.conn.close()
        except Exception:  # pragma: no cover - nothing useful to do here
            pass
        if clocks.current() is self.clock:
            # Only if nothing else has installed one since: putting back an
            # older clock over a newer mock's would be worse than leaving it.
            clocks.install(self._previous_clock)

    def new_token(self) -> str:
        token = secrets.token_urlsafe(18)
        self.tokens.add(token)
        return token


# --------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SAP NetWeaver Application Server (mock)"
    sys_version = ""
    mock: MockSap = None  # injected by make_server

    # -- plumbing ---------------------------------------------------------
    def log_message(self, fmt, *args):  # pragma: no cover - console noise
        if not self.mock.config.quiet:
            print("%s - %s" % (self.address_string(), fmt % args))

    def do_GET(self):
        self._handle("GET")

    def do_HEAD(self):
        self._handle("HEAD")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_MERGE(self):
        self._handle("MERGE")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_OPTIONS(self):
        self._send(Response(200, headers={
            "Allow": "GET, HEAD, POST, PUT, PATCH, MERGE, DELETE, OPTIONS",
            "Access-Control-Allow-Methods": "GET, HEAD, POST, PUT, PATCH, MERGE, DELETE, OPTIONS",
            "Access-Control-Allow-Headers":
                "Authorization, Content-Type, Accept, X-CSRF-Token, sap-client, "
                "sap-mock-scenario, If-Match, DataServiceVersion, MaxDataServiceVersion",
            "Access-Control-Expose-Headers": "X-CSRF-Token, Location, DataServiceVersion",
        }, body=b"", content_type=None))

    # -- main entry -------------------------------------------------------
    def _handle(self, method: str):
        started = time.time()
        self._issue_token = None
        self._principal = None
        # As sent: HEAD is routed as GET, but a fault rule is matched on this.
        self._client_method = method
        self._injected_message = None
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parsed.query
        headers = {k.lower(): v for k, v in self.headers.items()}
        body = b""
        try:
            # Read as HTTP defines it: digits and nothing else. `int()` would
            # take "-1", and `read(-1)` is a read to the end of a stream the
            # client is holding open for the answer - so the request hung.
            # Anything else it could not parse raised, and the connection
            # closed with no response at all (#158).
            declared = (headers.get("content-length") or "0").strip()
            if not (declared.isascii() and declared.isdigit()):
                # The body cannot be told from the next request, so nothing
                # after this one can be read from the connection either.
                self.close_connection = True
                raise SapError("Content-Length is a count of bytes, not %r"
                               % declared, 400)
            length = int(declared)
            body = self.rfile.read(length) if length else b""
            # HEAD is GET without the body, wherever GET is answered: routed
            # as GET, and the body dropped when it is sent. Every HEAD was
            # 405, a CSRF token fetch among them, which SAP's Cloud SDK for
            # JavaScript makes with HEAD by default (#229).
            response = self._route("GET" if method == "HEAD" else method,
                                   path, query, headers, body)
        except SapError as err:
            response = Response.error(err)
        except Exception as exc:  # pragma: no cover - defensive
            response = Response.error(SapError(
                "Unexpected mock failure: %s" % exc, 500,
                code="/IWBEP/CX_MGW_TECH_EXCEPTION"))

        if self._injected_message is not None and response.status < 400:
            injected = self._injected_message
            if isinstance(injected, str):
                injected = messages.message("MOCK/001", injected)
            response.headers.setdefault(
                "sap-message", messages.to_header([injected]) or "")

        if self._issue_token:
            response.headers["x-csrf-token"] = self._issue_token
            response.headers.setdefault(
                "Set-Cookie",
                "SAP_SESSIONID_%s_%s=%s; path=/"
                % (SYSTEM_ID, self.mock.config.client, uuid.uuid4().hex[:24]))

        duration = (time.time() - started) * 1000
        if self.mock.config.log_requests and not path.startswith("/_mock"):
            try:
                with self.mock.lock:
                    db.log_request(
                        self.mock.conn,
                        ts=clocks.stamp(), method=method, path=path,
                        query=query, headers=json.dumps(headers),
                        body=body[:8000].decode("utf-8", "replace"),
                        status=response.status, duration_ms=round(duration, 2))
            except Exception:
                pass
        self._send(response, head_only=(method == "HEAD"))

    def _send(self, response: Response, head_only: bool = False):
        body = b"" if head_only else response.body
        self.send_response(response.status)
        headers = dict(response.headers)
        headers.setdefault("Content-Length", str(len(response.body)))
        headers.setdefault("Access-Control-Allow-Origin", "*")
        headers.setdefault("sap-server", "true")
        headers.setdefault("sap-perf-fesrec", "%.6f" % (time.time() % 1000))
        headers.setdefault("sap-processing-info", "ODataBEP=,crp=,st=,MedCacheHub=,codeVersion=MOCK")
        for key, value in headers.items():
            if value is not None:
                self.send_header(key, value)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except BrokenPipeError:  # pragma: no cover
                pass

    # -- routing ----------------------------------------------------------
    def _route(self, method, path, query, headers, body) -> Response:
        cfg = self.mock.config
        opts = parse_query(query)

        if path.startswith("/_mock"):
            with self.mock.lock:
                return self._mock_api(method, path, opts, body)

        injected = self._inject_faults(method, path, headers, opts)
        if injected is not None:
            return injected

        # The OAuth endpoints sit in front of authentication - they are how a
        # client gets the credentials the rest of the surface demands - and in
        # front of CSRF, which a token request cannot have fetched yet.
        if path.startswith("/sap/bc/sec/oauth2/"):
            return self._oauth(method, path, headers, body)

        auth = self._check_auth(headers)
        if auth is not None:
            return auth

        client = opts.get("sap-client") or headers.get("sap-client") or cfg.client
        if client != cfg.client:
            raise SapError(
                "Client %s is not available in this system (mock client is %s)"
                % (client, cfg.client), 400, code="/IWFND/CM_CONSUMER")

        if cfg.latency_ms:
            time.sleep(cfg.latency_ms / 1000.0)
        if cfg.error_rate and self.mock.rnd.random() < cfg.error_rate:
            raise SapError(
                "Internal Server Error (injected by --error-rate)", 500,
                code="/IWBEP/CX_MGW_TECH_EXCEPTION")

        # Taken here and not sooner: the delays above - a fault rule's, the
        # slow and timeout scenarios, --latency - are a request waiting, and
        # one request waiting must not be every request waiting.
        with self.mock.lock:
            return self._serve(method, path, query, headers, body, opts, client)

    def _serve(self, method, path, query, headers, body, opts, client) -> Response:
        """The part of a request that touches the database, one at a time."""
        csrf = self._check_csrf(method, path, headers)
        if csrf is not None:
            return csrf

        base_url = self._base_url(headers)
        ctx = self.mock.context(base_url, client, self._principal)

        if path in ("/", "/index.html", "/sap", "/sap/"):
            return Response(body=_index_html(base_url), content_type="text/html;charset=utf-8")
        if path.rstrip("/").endswith("CATALOGSERVICE;v=2/ServiceCollection"):
            return self._catalog(base_url)

        if path.startswith("/sap/bc/rfc/"):
            return self._rfc_json(ctx, method, path, body)
        if path.startswith("/sap/bc/srt/"):
            return self._rfc_soap(ctx, method, path, body)
        if path.startswith("/sap/bc/idoc"):
            return self._idoc(ctx, method, path, opts, headers, body)

        svc, rest = service_for_path(path)
        if svc is not None:
            if (rest or "").strip("/") == "$batch":
                if method != "POST":
                    raise SapError("$batch requires POST", 405)
                content_type = headers.get("content-type", "")
                if svc.version >= 4 and "json" in content_type.lower():
                    return batch.handle_json_batch(ctx, body, svc.path)
                return batch.handle_batch(ctx, content_type, body, svc.path)
            return dispatch(ctx, method, path, query, headers, body)

        raise SapError("Resource not found for the segment '%s'" % path.strip("/"), 404)

    def _base_url(self, headers) -> str:
        host = headers.get("host") or "%s:%d" % (self.mock.config.host, self.mock.config.port)
        return "http://" + host

    # -- cross cutting ----------------------------------------------------
    def _check_auth(self, headers) -> Optional[Response]:
        """Basic, bearer, or both.  A request passes if it satisfies one of
        the mechanisms that are switched on; with none configured, the mock
        is open, as it has always been."""
        config = self.mock.config
        supplied = headers.get("authorization", "")
        store = self.mock.oauth

        if store is not None:
            token = oauth.bearer_token(supplied)
            if token is not None:
                try:
                    self._principal = store.validate(token).user
                    return None
                except oauth.OAuthError as err:
                    return self._bearer_challenge(err)
            if not config.basic_auth:
                return self._bearer_challenge(None)

        if config.basic_auth:
            if supplied.lower().startswith("basic "):
                try:
                    decoded = base64.b64decode(supplied.split(" ", 1)[1]).decode("utf-8")
                except Exception:
                    decoded = ""
                if decoded == config.basic_auth:
                    self._principal = config.basic_auth.split(":", 1)[0].upper()
                    return None
            return Response(
                401,
                headers={"WWW-Authenticate":
                         'Basic realm="SAP NetWeaver Application Server [%s/%s]"'
                         % (SYSTEM_ID, config.client)},
                body=error_payload(SapError("Authentication failed", 401)),
            )
        return None

    def _bearer_challenge(self, err) -> Response:
        """RFC 6750: name the problem in WWW-Authenticate, or just the realm
        when no credentials were presented at all."""
        realm = 'Bearer realm="SAP NetWeaver Application Server [%s/%s]"' % (
            SYSTEM_ID, self.mock.config.client)
        if err is None:
            message = "No bearer token was presented"
        else:
            realm += ', error="%s", error_description="%s"' % (err.error, err.description)
            message = err.description or err.error
        return Response(401, headers={"WWW-Authenticate": realm},
                        body=error_payload(SapError(message, 401)))

    def _check_csrf(self, method, path, headers) -> Optional[Response]:
        if not self.mock.config.csrf or not path.startswith("/sap/"):
            return None
        token_header = headers.get("x-csrf-token", "")
        if method in ("GET", "HEAD") and token_header.lower() == "fetch":
            self._issue_token = self.mock.new_token()
            return None
        if method in UNSAFE and token_header not in self.mock.tokens:
            return Response(
                403,
                headers={"x-csrf-token": "Required"},
                body=error_payload(SapError(
                    "CSRF token validation failed. Fetch a token with "
                    "'X-CSRF-Token: Fetch' on a GET request first.", 403,
                    code="/IWFND/CM_CSRF")),
            )
        return None

    def _inject_faults(self, method, path, headers, opts) -> Optional[Response]:
        scenario = (headers.get("sap-mock-scenario") or opts.get("sap-mock-scenario") or "").lower()
        rule = self.mock.faults.match(getattr(self, "_client_method", method), path)
        if rule and not scenario:
            scenario = (rule.get("scenario") or "").lower()
        if rule and rule.get("message") and not rule.get("status"):
            # a rule may warn without failing: remember it for the response
            self._injected_message = rule["message"]
            return None
        if rule and rule.get("status"):
            message = rule.get("message") or "Fault injected by mock rule %s" % rule["id"]
            if rule.get("delay_ms"):
                time.sleep(rule["delay_ms"] / 1000.0)
            return Response.error(SapError(message, int(rule["status"])))
        if not scenario:
            return None
        cfg = self.mock.config
        if scenario == "slow":
            time.sleep(cfg.slow_ms / 1000.0)
            return None
        if scenario == "timeout":
            time.sleep(120)
            return None
        if scenario == "error":
            return Response.error(SapError(
                "An exception was raised in the mock backend", 500,
                code="/IWBEP/CX_MGW_TECH_EXCEPTION"))
        if scenario == "busy":
            return Response(503, headers={"Retry-After": "30"}, body=error_payload(
                SapError("No dialog work process available", 503,
                         code="/IWFND/CM_MGW_RT")))
        if scenario == "auth":
            return Response(401, headers={
                "WWW-Authenticate": 'Basic realm="SAP NetWeaver Application Server [%s/%s]"'
                                    % (SYSTEM_ID, cfg.client)},
                body=error_payload(SapError("Authentication failed", 401)))
        if scenario == "forbidden":
            return Response.error(SapError(
                "No authorization to access Service '%s'" % path, 403,
                code="/IWFND/CM_BEC"))
        if scenario == "precondition":
            return Response(412, body=error_payload(SapError(
                "The entity was changed by another user after it was read",
                412, code="/IWBEP/CX_MGW_BUSI_EXCEPTION")))
        if scenario == "expired-token":
            return Response(401, headers={
                "WWW-Authenticate": 'Bearer realm="SAP NetWeaver Application Server '
                                    '[%s/%s]", error="invalid_token", '
                                    'error_description="The access token expired"'
                                    % (SYSTEM_ID, cfg.client)},
                body=error_payload(SapError("The access token expired", 401)))
        if scenario == "lock":
            return Response(423, body=error_payload(SapError(
                "Document is locked by user MOCKUSER", 423,
                code="/IWBEP/CX_MGW_BUSI_EXCEPTION")))
        if scenario == "notfound":
            return Response.error(SapError(
                "Resource not found for the segment '%s'" % path.strip("/"), 404))
        if scenario == "csrf":
            return Response(403, headers={"x-csrf-token": "Required"},
                            body=error_payload(SapError(
                                "CSRF token validation failed", 403, code="/IWFND/CM_CSRF")))
        raise SapError("Unknown mock scenario '%s'. Known: %s"
                       % (scenario, ", ".join(sorted(SCENARIOS))), 400)

    # -- endpoints --------------------------------------------------------
    def _catalog(self, base_url) -> Response:
        results = []
        for svc in SERVICES.values():
            uri = "%s/sap/opu/odata/IWFND/CATALOGSERVICE;v=2/ServiceCollection('%s_0001')" % (
                base_url, svc.name)
            results.append({
                "__metadata": {"id": uri, "uri": uri,
                               "type": "CATALOGSERVICE.Service"},
                "ID": "%s_0001" % svc.name,
                "Description": svc.title,
                "Title": svc.title,
                "TechnicalServiceVersion": 1,
                "TechnicalServiceName": svc.name,
                "ServiceUrl": base_url + svc.path,
                "MetadataUrl": base_url + svc.path + "/$metadata",
                "IsSapService": True,
                "UpdatedDate": "/Date(%d)/" % int(time.time() * 1000),
            })
        return Response(body={"d": {"results": results, "__count": str(len(results))}})

    def _oauth(self, method, path, headers, body) -> Response:
        store = self.mock.oauth
        rest = path[len("/sap/bc/sec/oauth2/"):].strip("/")
        if store is None:
            raise SapError(
                "OAuth is not switched on in this mock; start it with "
                "--oauth CLIENT_ID:CLIENT_SECRET", 404)
        if method != "POST":
            raise SapError("The OAuth endpoints require POST", 405)
        try:
            form = oauth.parse_form(body)
            basic = oauth.basic_credentials(headers.get("authorization", ""))
            if rest == "token":
                token = store.grant(form, basic)
                return Response(body=token.response(), headers={
                    "Cache-Control": "no-store", "Pragma": "no-cache"})
            if rest == "revoke":
                store.revoke(form.get("token", ""))
                return Response(200, body={}, content_type=None)  # RFC 7009: always 200
        except oauth.OAuthError as err:
            headers_out = {"Cache-Control": "no-store"}
            if err.status == 401:
                headers_out["WWW-Authenticate"] = 'Basic realm="oauth2"'
            return Response(err.status, body=err.payload(), headers=headers_out)
        raise SapError("Unknown OAuth endpoint '%s'" % rest, 404)

    def _rfc_json(self, ctx, method, path, body) -> Response:
        if method != "POST":
            raise SapError("RFC calls must use POST", 405)
        name = path[len("/sap/bc/rfc/"):].strip("/")
        if not name:
            return Response(body={"functions": sorted(bapi.FUNCTIONS)})
        try:
            params = json.loads(body.decode("utf-8")) if body.strip() else {}
        except (ValueError, UnicodeDecodeError) as exc:
            raise SapError("The request body is not valid JSON: %s" % exc, 400)
        if not isinstance(params, dict):
            raise SapError("The request body must be a JSON object of import parameters", 400)
        result = bapi.call(ctx, name, params, "json", self.mock.bapi_behaviour)
        return Response(body=result)

    def _rfc_soap(self, ctx, method, path, body) -> Response:
        if method != "POST":
            raise SapError("SOAP calls must use POST", 405)
        try:
            name, params = bapi.parse_soap(body)
            resolved = bapi.resolve(name)
            if resolved is None:
                raise SapError("Function module %s does not exist" % name, 500,
                               code="RFC_ERROR_FUNCTION_NOT_FOUND")
            result = bapi.call(ctx, resolved, params, "soap", self.mock.bapi_behaviour)
        except SapError as err:
            return Response(500 if err.status >= 500 else err.status,
                            body=bapi.soap_fault(err),
                            content_type='text/xml; charset=utf-8')
        return Response(body=bapi.soap_response(resolved, result),
                        content_type='text/xml; charset=utf-8')

    def _idoc(self, ctx, method, path, opts, headers, body) -> Response:
        rest = path[len("/sap/bc/idoc"):].strip("/")
        accept = (headers.get("accept", "") or "").lower()
        if "json" in accept:
            wants_xml = False          # an explicit Accept always wins
        elif "xml" in accept:
            wants_xml = True
        else:                          # otherwise answer in the dialect we were sent
            wants_xml = "xml" in (headers.get("content-type", "") or "").lower()
        if rest in ("", "idoc_xml"):
            if method == "POST":
                receipt = idoc.receive(ctx, headers.get("content-type", ""), body,
                                       self.mock.idoc_posting)
                if wants_xml:
                    return Response(201, body=idoc.receipt_xml(receipt),
                                    content_type="text/xml;charset=utf-8")
                return Response(201, body=receipt)
            if method == "GET":
                return Response(body={"results": idoc.listing(
                    ctx, whole_number(opts.get("limit", 50), "limit"), opts.get("mestyp", ""),
                    opts.get("settled", ""))})
            raise SapError("Method %s is not allowed on the IDoc endpoint" % method, 405)
        if rest == "generate":
            if method != "POST":
                raise SapError("IDoc generation requires POST", 405)
            payload = _json_object(body)
            mestyp = str(payload.get("mestyp") or payload.get("MESTYP")
                         or opts.get("mestyp") or "ORDERS")
            # What a message type is generated *from* is the generator's to
            # say: three read a sales order and a REMADV reads the payment it
            # advises (#106). An unknown type is refused by name here, before
            # anything is asked for, so the answer is about the type and not
            # about a missing field.
            wanted = idoc.source_of(mestyp)
            source = str(payload.get(wanted) or opts.get(wanted.lower()) or "")
            if not source:
                raise SapError("Provide a %s to generate a %s IDoc from"
                               % (wanted, mestyp.upper()), 400)
            out = idoc.generate(ctx, mestyp, source)
            if wants_xml or opts.get("format") == "xml":
                return Response(201, body=out["xml"], content_type="text/xml;charset=utf-8",
                                headers={"sap-idoc-docnum": out["docnum"]})
            return Response(201, body=out)
        segments = rest.split("/")
        docnum = segments[0]
        if len(segments) == 2 and segments[1] == "status":
            if method in ("PUT", "POST", "PATCH"):
                payload = _json_object(body)
                return Response(body=idoc.set_status(
                    ctx, docnum, str(payload.get("status", "53")), payload.get("text", "")))
            raise SapError("Use PUT to set an IDoc status", 405)
        record = idoc.get(ctx, docnum)
        if record is None:
            raise SapError("IDoc %s does not exist" % docnum, 404)
        if opts.get("format") == "xml" or wants_xml:
            return Response(body=record["payload"], content_type="text/xml;charset=utf-8")
        return Response(body=record)

    # -- mock control plane ------------------------------------------------
    def _mock_api(self, method, path, opts, body) -> Response:
        mock = self.mock
        rest = path[len("/_mock"):].strip("/")
        payload: Dict[str, Any] = {}
        if body.strip():
            try:
                payload = json.loads(body.decode("utf-8"))
            except ValueError:
                raise SapError("The request body is not valid JSON", 400)
            if not isinstance(payload, dict):
                # Every endpoint here reads named fields. A list or a bare
                # value is valid JSON and has none, and used to be a 500 from
                # whichever `.get` met it first (#158).
                raise SapError("The request body must be a JSON object, not %s"
                               % _json_kind(payload), 400)

        if rest in ("", "health"):
            return Response(body={
                "status": "UP",
                "system": SYSTEM_ID,
                "client": mock.config.client,
                "database": mock.config.db_path,
                "csrf": mock.config.csrf,
                "requireIfMatch": mock.config.require_if_match,
                "rollbackType": mock.config.rollback_type,
                "unsupportedOptionStatus": mock.config.unsupported_option_status,
                "auth": bool(mock.config.basic_auth),
                "oauth": bool(mock.oauth),
                "started": mock.started.replace(microsecond=0).isoformat() + "Z",
                "uptime_s": round((clocks.now() - mock.started).total_seconds(), 1),
                "clock": mock.clock.snapshot(),
            })
        if rest == "state":
            # The row counts are the body, as they always were, with the clock
            # under its own key: a client reading counts by entity name keeps
            # working, and `clock` cannot collide with an entity set.
            body = db.counts(mock.conn)
            body["clock"] = mock.clock.snapshot()
            return Response(body=body)
        if rest == "services":
            base = self._base_url({k.lower(): v for k, v in self.headers.items()})
            return Response(body={"services": [{
                "name": s.name, "title": s.title, "odataVersion": s.version,
                "url": base + s.path,
                "metadata": base + s.path + "/$metadata",
                "entitySets": list(s.sets),
            } for s in SERVICES.values()],
                "rfc": sorted(bapi.FUNCTIONS),
                "scenarios": SCENARIOS})
        if rest == "reset":
            if method != "POST":
                raise SapError("Use POST to reset the mock", 405)
            # Read before anything is deleted: a reset refused for its
            # arguments must not have emptied the database on the way.
            seeding = (
                whole_number(payload.get("seed", mock.config.seed_value), "seed"),
                whole_number(payload.get("orders", 25), "orders"),
                whole_number(payload.get("purchaseOrders", 12), "purchaseOrders"))
            db.reset(mock.conn)
            counts = db.seed(mock.conn, *seeding)
            mock.tokens.clear()
            mock.faults.clear()
            mock.idoc_posting.clear()
            mock.bapi_behaviour.clear()
            mock.unit_of_work.close()
            # Back to the pinned moment rather than to real time; see
            # `Clock.reset`. Without this, a suite that pins the clock and
            # resets between tests gets the pinned moment for its first test
            # and the wall clock for every test after it.
            mock.clock.reset()
            return Response(body={"reset": True, "counts": counts,
                                  "clock": mock.clock.snapshot()})
        if rest == "requests":
            limit = whole_number(opts.get("limit", 25), "limit")
            columns = "id,ts,method,path,query,status,duration_ms"
            if _verbose(opts):
                columns += ",headers,body"
            rows = mock.conn.execute(
                "SELECT %s FROM request_log ORDER BY id DESC LIMIT ?" % columns,
                (limit,)).fetchall()
            return Response(body={"results": [_logged_request(r) for r in rows]})
        if rest == "rfc-log":
            columns = "id,ts,function_name,protocol"
            if _verbose(opts):
                columns += ",request,response"
            rows = mock.conn.execute(
                "SELECT %s FROM rfc_log ORDER BY id DESC LIMIT ?" % columns,
                (whole_number(opts.get("limit", 25), "limit"),)).fetchall()
            return Response(body={"results": [_logged_call(r) for r in rows]})
        if rest == "idocs":
            ctx = mock.context(self._base_url({}), mock.config.client)
            return Response(body={"results": idoc.listing(
                ctx, whole_number(opts.get("limit", 50), "limit"), opts.get("mestyp", ""),
                opts.get("settled", ""))})
        if rest == "tokens":
            if mock.oauth is None:
                raise SapError("OAuth is not switched on in this mock", 404)
            if method == "GET":
                return Response(body={"results": mock.oauth.listing()})
            if method == "DELETE":
                return Response(body={"revoked": mock.oauth.revoke_all()})
            raise SapError("Method %s is not allowed on /_mock/tokens" % method, 405)
        if rest == "faults":
            if method == "GET":
                return Response(body={"results": mock.faults.rules,
                                      "scenarios": SCENARIOS})
            if method == "POST":
                return Response(201, body=mock.faults.add(payload))
            if method == "DELETE":
                return Response(body={"cleared": mock.faults.clear()})
            raise SapError("Method %s is not allowed on /_mock/faults" % method, 405)
        if rest == "idoc-posting":
            if method == "GET":
                return Response(body={
                    "results": mock.idoc_posting.rules,
                    "statuses": {s: idoc.STATUS_TEXT[s] for s in idoc.INBOUND_STATUSES}})
            if method == "POST":
                return Response(201, body=mock.idoc_posting.add(payload))
            if method == "DELETE":
                return Response(body={"cleared": mock.idoc_posting.clear()})
            raise SapError(
                "Method %s is not allowed on /_mock/idoc-posting" % method, 405)
        if rest == "open-items":
            ctx = mock.context(self._base_url({}), mock.config.client)
            if method == "GET":
                return Response(body={"results": _open_items(
                    mock.conn, opts.get("supplier", ""))})
            if method in ("PATCH", "POST", "PUT"):
                return Response(body=_set_open_item(ctx, payload))
            raise SapError(
                "Method %s is not allowed on /_mock/open-items" % method, 405)
        if rest == "advance":
            if method != "POST":
                raise SapError("Use POST to move the clock", 405)
            # Query string or body, because both are what a caller reaches
            # for: mock-bank's advance is a query string and a test that
            # already posts JSON everywhere should not have to special-case
            # this one.
            days = opts.get("days", payload.get("days"))
            to = opts.get("to", payload.get("to"))
            try:
                return Response(body=mock.clock.advance(days=days, to=to))
            except clocks.Invalid as bad:
                raise SapError(str(bad), 400)
        if rest == "bapi-behaviour":
            if method == "GET":
                return Response(body={"results": mock.bapi_behaviour.rules,
                                      "types": bapi.MESSAGE_TYPES})
            if method == "POST":
                return Response(201, body=mock.bapi_behaviour.add(payload))
            if method == "DELETE":
                return Response(body={"cleared": mock.bapi_behaviour.clear()})
            raise SapError(
                "Method %s is not allowed on /_mock/bapi-behaviour" % method, 405)
        raise SapError("Unknown mock endpoint '%s'" % rest, 404)


# Header names whose value is a credential rather than information. The
# request log stores every header, and `?verbose=1` hands them back through a
# control endpoint that `--auth` does not protect - so a mock that returned
# these would be teaching a client to leak its own token. The names are
# matched case-insensitively, because HTTP header names are.
REDACTED_HEADERS = frozenset((
    "authorization", "cookie", "set-cookie", "x-csrf-token", "proxy-authorization",
))
REDACTED = "<redacted by the mock>"


def _json_object(body: bytes) -> Dict[str, Any]:
    """A request body that is a JSON object, or {} for none; else a 400.

    The IDoc routes read named fields from their body, and `{bad`, `[1]` or a
    bare `x` reached the first `.get` as a 500 (#230), as `/_mock` once did
    (#158).
    """
    if not body.strip():
        return {}
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SapError("The request body is not valid JSON: %s" % exc, 400)
    if not isinstance(payload, dict):
        raise SapError("The request body must be a JSON object, not %s"
                       % _json_kind(payload), 400)
    return payload


def _json_kind(value) -> str:
    """What a JSON value is, in the words its author would use."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, str):
        return "a string"
    return "a number"


def _verbose(opts: Dict[str, Any]) -> bool:
    """Whether a log read asked for the stored payloads as well.

    Off by default, for two reasons. The payloads are capped at 20000
    characters each for an RFC call and 8000 for a request body, so a default
    `limit` of 25 could answer with half a megabyte where it now answers with
    a few hundred bytes. And a client already parsing these rows keeps the
    shape it was written against.
    """
    value = str(opts.get("verbose", "")).strip().lower()
    return value in ("1", "true", "yes", "on")


def _redact(headers: Dict[str, Any]) -> Dict[str, Any]:
    """The request's headers with every credential replaced by a marker.

    The marker is left in place of the value rather than the whole entry
    removed: a client debugging an auth failure needs to know the header was
    sent, which an absent key cannot tell it from one never set.
    """
    return {name: (REDACTED if name.lower() in REDACTED_HEADERS else value)
            for name, value in headers.items()}


def _logged_request(row) -> Dict[str, Any]:
    """One `request_log` row as the control plane reports it."""
    record = dict(row)
    if "headers" in record:
        try:
            parsed = json.loads(record["headers"] or "{}")
        except ValueError:                     # pragma: no cover - defensive
            parsed = {}
        record["headers"] = _redact(parsed if isinstance(parsed, dict) else {})
    return record


def _logged_call(row) -> Dict[str, Any]:
    """One `rfc_log` row as the control plane reports it.

    `request` and `response` are stored as JSON text and handed back parsed,
    because the caller's question is what was in `RETURN`, not what the
    serialisation looked like. A row that somehow holds invalid JSON is
    returned as the text it holds rather than dropped.
    """
    record = dict(row)
    for field in ("request", "response"):
        if field in record:
            try:
                record[field] = json.loads(record[field] or "null")
            except ValueError:                 # pragma: no cover - defensive
                pass
    return record


def _index_html(base_url: str) -> str:
    rows = "".join(
        '<tr><td><code>%s</code></td><td>V%d</td><td>%s</td>'
        '<td><a href="%s%s/$metadata">$metadata</a></td></tr>'
        % (svc.name, svc.version, svc.title, base_url, svc.path)
        for svc in SERVICES.values())
    functions = ", ".join("<code>%s</code>" % f for f in sorted(bapi.FUNCTIONS))
    return """<!doctype html><meta charset="utf-8"><title>Mock SAP system %s</title>
<style>body{font:15px/1.5 system-ui,sans-serif;margin:2rem auto;max-width:52rem;padding:0 1rem}
table{border-collapse:collapse;width:100%%}td,th{border-bottom:1px solid #ddd;padding:.4rem;text-align:left}
code{background:#f3f4f6;padding:.1rem .3rem;border-radius:3px}</style>
<h1>Mock SAP system %s / client 100</h1>
<p>A black-box SAP endpoint: it speaks the shapes, it does not do the ERP.</p>
<h2>OData services</h2><table>
<tr><th>Service</th><th>OData</th><th>Title</th><th>Metadata</th></tr>%s</table>
<h2>Other endpoints</h2>
<ul>
<li><code>POST /sap/bc/rfc/&lt;FUNCTION&gt;</code> - BAPI over JSON: %s</li>
<li><code>POST /sap/bc/srt/rfc/sap/&lt;service&gt;</code> - the same functions over SOAP</li>
<li><code>POST /sap/bc/idoc</code> - inbound IDoc (XML or EDI_DC40 flat file)</li>
<li><code>POST /sap/bc/idoc/generate</code> - outbound ORDERS05, INVOIC02 or
    DELVRY07 from a sales order, or a PEXR2002 remittance advice
    (<code>mestyp=REMADV</code>) from a clearing document</li>
<li><code>GET /sap/opu/odata/IWFND/CATALOGSERVICE;v=2/ServiceCollection</code> - service catalog</li>
<li><code>GET /sap/bc/idoc/&lt;DOCNUM&gt;</code> - read a stored IDoc,
    <code>PUT /sap/bc/idoc/&lt;DOCNUM&gt;/status</code> - set its status</li>
<li><code>GET /_mock/health</code>, <code>/_mock/state</code>, <code>/_mock/services</code>,
    <code>/_mock/requests</code>, <code>/_mock/rfc-log</code>, <code>/_mock/idocs</code>,
    <code>/_mock/faults</code>, <code>/_mock/idoc-posting</code>,
    <code>/_mock/bapi-behaviour</code>,
    <code>POST /_mock/reset</code></li>
<li><code>?verbose=1</code> on <code>/_mock/requests</code> or
    <code>/_mock/rfc-log</code> adds the stored payloads - a BAPI's
    <code>RETURN</code> table lives in the latter. Credential headers come back
    redacted.</li>
</ul>""" % (SYSTEM_ID, SYSTEM_ID, rows, functions)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # socketserver's default of five is fewer than a modest client pool:
    # eight threads opening connections at once had one refused in most
    # runs on macOS, before any request of theirs was read (#91).
    request_queue_size = 128

    def server_bind(self):
        # HTTPServer.server_bind sets `server_name` from socket.getfqdn(host),
        # a reverse lookup on the address it just bound. Nothing here reads
        # the name, and on a host whose resolver is slow to answer for that
        # address - a CI runner, a container with no reverse record - the
        # port does not open until the lookup returns, by which time whoever
        # was polling /_mock/health has given up on a start that failed for
        # no visible reason (#127). mock-edi and mock-bank bind the same way.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


def make_server(config: Config):
    mock = MockSap(config)

    class BoundHandler(Handler):
        mock = None

    BoundHandler.mock = mock

    httpd = _Server((config.host, config.port), BoundHandler)
    httpd.mock = mock
    return httpd

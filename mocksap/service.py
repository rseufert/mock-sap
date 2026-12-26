"""The OData V2 request dispatcher.

`dispatch` is deliberately transport agnostic: the HTTP server calls it, and
so does the $batch handler for every sub-request inside a multipart batch.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlencode, urlparse

from . import clock
from . import annotations as sap_annotations
from . import apply as odata_apply
from . import delta as odata_delta
from . import documents
from . import messages as sap_messages, metadata, metadata4, odata, odata4, store
from .odata import (LARGEST, SapError, build_orderby, build_where, check_writable,
                    collection_envelope, entity_envelope, entity_uri,
                    error_payload, etag_for, etag_matches, key_predicate,
                    parse_key_predicate, serialize_entity, to_db_value,
                    to_json_value)
from .schema import (COMPLEX_TYPES, ENTITY_TYPES, SERVICES, EntityType, Service,
                     capabilities, service_for_path)

JSON_CT = "application/json;charset=utf-8"
XML_CT = "application/xml;charset=utf-8"

_SHARED_OPTIONS = {
    "$filter", "$select", "$expand", "$orderby", "$top", "$skip", "$format",
    "$search", "$skiptoken", "sap-client", "sap-language", "saml2", "$callback",
    "!deltatoken",   # SAP's V2 services spell the delta token this way
}
# $count is a path segment in V2 (/A_SalesOrder/$count), not a query option
SUPPORTED_OPTIONS = _SHARED_OPTIONS | {"$inlinecount", "$links"}
SUPPORTED_OPTIONS_V4 = _SHARED_OPTIONS | {"$count", "$ref", "$apply", "$deltatoken"}

_SEGMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\(.*\))?$")


class Response:
    def __init__(self, status=200, headers=None, body=b"", content_type=JSON_CT):
        self.status = status
        self.headers = dict(headers or {})
        if content_type and "Content-Type" not in self.headers:
            self.headers["Content-Type"] = content_type
        if isinstance(body, (dict, list)):
            body = json.dumps(body, indent=2, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.body = body

    @classmethod
    def error(cls, err: SapError, fmt: str = "json", version: int = 2):
        if version >= 4:
            return cls(err.status, body=odata4.error_payload(err))
        if fmt == "xml":
            from xml.sax.saxutils import escape
            body = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<error xmlns="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata">'
                "<code>%s</code><message xml:lang=\"en\">%s</message></error>"
                % (escape(err.code), escape(err.message))
            )
            return cls(err.status, body=body, content_type=XML_CT)
        return cls(err.status, body=error_payload(err))


class Context:
    """Everything a request handler needs that is not part of the URL."""

    def __init__(self, conn, base_url, user="MOCKUSER", client="100",
                 require_if_match=False):
        self.conn = conn
        self.base_url = base_url
        self.user = user
        self.client = client
        # Newer Gateway services refuse to modify a concurrency-controlled
        # entity that arrives without a validator; classic ones do not.
        self.require_if_match = require_if_match
        # What function modules have written since the last commit, which a
        # running mock shares across requests; see `bapi.UnitOfWork`.
        self.unit_of_work = None
        # How two refusals are worded, which a run may choose; see `Config`.
        self.rollback_type = "E"
        self.unsupported_option_status = None


# --------------------------------------------------------------------------


def parse_query(query: str) -> Dict[str, str]:
    out = {}
    for key, value in parse_qsl(query, keep_blank_values=True):
        out[key] = value
    return out


def _wants_xml(opts: Dict[str, str], headers: Dict[str, str]) -> bool:
    fmt = (opts.get("$format") or "").lower()
    if fmt == "json":
        return False
    if fmt in ("xml", "atom"):
        return True
    accept = (headers.get("accept") or "").lower()
    return "application/json" not in accept and ("xml" in accept or "atom" in accept)


def _check_options(opts: Dict[str, str], version: int = 2,
                   unsupported_status: Optional[int] = None) -> None:
    allowed = SUPPORTED_OPTIONS_V4 if version >= 4 else SUPPORTED_OPTIONS
    for key in opts:
        if not key.startswith("$"):
            continue
        if key not in allowed:
            if key in SUPPORTED_OPTIONS or key in SUPPORTED_OPTIONS_V4:
                raise SapError(
                    "Query option '%s' belongs to OData V%d, and this service "
                    "speaks V%d" % (key, 2 if version >= 4 else 4, version), 400)
            raise SapError("Query option '%s' is not supported" % key, 400)
    _refuse_what_would_be_ignored(opts, unsupported_status)


# The statuses a run may give a refused option (#170). Both say the request
# will not be honoured as sent; which one a client maps to "unsupported" is
# its own convention.
UNSUPPORTED_STATUSES = (400, 501)


def _refuse_what_would_be_ignored(opts: Dict[str, str],
                                  status: Optional[int] = None) -> None:
    """Three options this mock used to accept and then do nothing with (#165).

    Each returned exactly what the request would have returned without it, so
    a client could not tell an option that was applied from one that was
    dropped: a `$search` that matched nothing still listed every row. An
    option that is not going to be honoured is refused, by name, with what to
    use instead.
    """
    if "$search" in opts:
        raise SapError(
            "$search is not implemented by this mock; narrow the read with "
            "$filter instead", status or 501)
    if "$skiptoken" in opts:
        raise SapError(
            "The $skiptoken '%s' is not one this system issued: this mock "
            "never pages a response, so it never hands one out. Page with "
            "$top and $skip" % opts["$skiptoken"], status or 400)
    fmt = (opts.get("$format") or "").strip().lower()
    if fmt and fmt != "json" and not fmt.startswith("application/json"):
        raise SapError(
            "$format=%s is not available for entity data, which this mock "
            "serves as JSON only. The service document and $metadata are the "
            "resources it serves as XML" % opts["$format"], status or 400)


def _split_options(text: str, separator: str) -> List[str]:
    """Split on `separator` at the top level, ignoring nested parentheses."""
    parts, buf, depth, in_str = [], "", 0, False
    for ch in text:
        if ch == "'":
            in_str = not in_str
        elif not in_str and ch == "(":
            depth += 1
        elif not in_str and ch == ")":
            depth -= 1
        if ch == separator and depth == 0 and not in_str:
            parts.append(buf)
            buf = ""
        else:
            buf += ch
    if buf.strip():
        parts.append(buf)
    return [p.strip() for p in parts if p.strip()]


def _parse_expand(expr: str, et: EntityType, version: int = 2) -> Dict[str, dict]:
    """Parse $expand into a tree of {"options": …, "expand": …} nodes.

    V2 expands by path (`to_Item/to_SalesOrder`); V4 nests options inside
    parentheses (`to_Item($select=Material;$top=5)`), which real V4 clients
    lean on heavily.
    """
    tree: Dict[str, dict] = {}
    for item in _split_options(expr, ","):
        options: Dict[str, str] = {}
        if item.endswith(")") and "(" in item:
            path, _, raw = item.partition("(")
            if version < 4:
                raise SapError(
                    "Options inside $expand are OData V4 syntax, and this "
                    "service speaks V2", 400, target=path.strip())
            for option in _split_options(raw[:-1], ";"):
                key, _, value = option.partition("=")
                key = key.strip()
                if key not in ("$select", "$filter", "$orderby", "$top", "$skip", "$count"):
                    raise SapError(
                        "Option '%s' is not supported inside $expand" % key, 400)
                options[key] = value.strip()
            item = path.strip()

        node, current_type = tree, et
        segments = item.split("/")
        for index, segment in enumerate(segments):
            nav = current_type.nav(segment)
            if nav is None:
                raise SapError(
                    "Navigation property '%s' not found in type '%s'"
                    % (segment, current_type.name), 400, target=segment)
            node = node.setdefault(segment, {"options": {}, "expand": {}})
            if index == len(segments) - 1:
                node["options"].update(options)
            current_type = ENTITY_TYPES[nav.target]
            node = node["expand"]
    return tree


def _complex_property(svc: Service, prop, row, rest: List[str]) -> Response:
    """A structured property read on its own, or one field of it.

    It is stored as one column a field (`Address_City`), so reading the
    property by its own name was a 500, "No item with that key" (#230).
    """
    if not rest:
        value = (odata4._complex_value(prop, row, []) if svc.version >= 4
                 else odata._complex_value(prop, row, svc, []))
        return Response(body={"d": {prop.name: value}})
    sub = next((p for p in COMPLEX_TYPES[prop.complex_type].props
                if p.name == rest[0]), None)
    if sub is None:
        raise SapError("Resource not found for the segment '%s'" % rest[0], 404)
    value = to_json_value(sub, row["%s_%s" % (prop.name, sub.name)])
    if len(rest) == 1:
        return Response(body={"d": {sub.name: value}})
    if rest[1:] == ["$value"]:
        return Response(body="" if value is None else str(value),
                        content_type="text/plain;charset=utf-8")
    raise SapError("Resource not found for the segment '%s'" % rest[1], 404)


def _int_option(opts, name) -> Optional[int]:
    if name not in opts:
        return None
    try:
        value = int(opts[name])
    except ValueError:
        raise SapError("Invalid value for %s: '%s'" % (name, opts[name]), 400)
    if value < 0:
        raise SapError("%s must not be negative" % name, 400)
    if value > LARGEST:
        raise SapError("%s is at most %d, not %s" % (name, LARGEST, opts[name]), 400)
    return value


def _render(ctx: Context, row, et: EntityType, svc: Service,
            select: Optional[List[str]], expand: Dict[str, dict]) -> dict:
    v4 = svc.version >= 4
    expanded: Dict[str, Any] = {}
    for nav_name, node in expand.items():
        nav = et.nav(nav_name)
        target = ENTITY_TYPES[nav.target]
        target_svc = _service_of(target.name, svc)
        options, subtree = node["options"], node["expand"]
        if nav.multiplicity == "*":
            where = " AND ".join('"%s" = ?' % remote for _l, remote in nav.join)
            params = [row[local] for local, _r in nav.join]
            if options.get("$filter"):
                extra, extra_params = build_where(
                    options["$filter"], target, target_svc.version)
                where, params = _merge_where(where, params, extra, extra_params)
            order = build_orderby(options["$orderby"], target) if options.get("$orderby") else ""
            kids = store.query(ctx.conn, target, where, params, order,
                               _int_option(options, "$top"), _int_option(options, "$skip"))
            child_select = _select_list(options, target) if options.get("$select") else None
            rendered = [_render(ctx, k, target, target_svc, child_select, subtree)
                        for k in kids]
            if (options.get("$count") or "").lower() == "true":
                expanded[nav_name + "@odata.count"] = store.count(
                    ctx.conn, target, where, params)
            # V4 expands to a bare array; V2 wraps it in a results object
            expanded[nav_name] = rendered if v4 else {"results": rendered}
        else:
            keys = {remote: row[local] for local, remote in nav.join}
            parent = store.get(ctx.conn, target, keys)
            child_select = _select_list(options, target) if options.get("$select") else None
            expanded[nav_name] = (
                _render(ctx, parent, target, target_svc, child_select, subtree)
                if parent else None)
    if v4:
        return odata4.serialize_entity(row, et, svc, ctx.base_url, select, expanded,
                                       etag=etag_for(et, row))
    return serialize_entity(row, et, svc, ctx.base_url, select, expanded)


def _service_of(type_name: str, fallback: Service) -> Service:
    """Which service should describe `type_name` in this response.

    The service handling the request wins, and after that only a service of
    the same dialect: an entity type now lives in a V2 and a V4 service at
    once, and answering a V4 request with V2 URLs - or V2 shapes - for an
    expanded entity would be worse than answering with an awkward URL.
    """
    if type_name in fallback.sets.values():
        return fallback
    candidates = [svc for svc in SERVICES.values() if type_name in svc.sets.values()]
    for svc in candidates:
        if svc.version == fallback.version:
            return svc
    return fallback


def _context_for(ctx: Context, svc: Service, set_name: str, opts,
                 single: bool = False) -> str:
    """The @odata.context a V4 response carries."""
    fragment = set_name
    select = (opts.get("$select") or "").strip()
    if select and select != "*":
        fragment += "(%s)" % ",".join(part.strip() for part in select.split(","))
    if single:
        fragment += "/$entity"
    return odata4.context_url(ctx.base_url, svc, fragment)


def _select_list(opts, et: EntityType) -> Optional[List[str]]:
    if "$select" not in opts or opts["$select"].strip() in ("", "*"):
        return None
    names = []
    for raw in opts["$select"].split(","):
        path = raw.strip()
        if not path:
            continue
        head = path.split("/")[0]
        prop = et.prop(head)
        if prop is None and et.nav(head) is None:
            raise SapError("Property '%s' not found in type '%s'" % (head, et.name),
                           400, target=head)
        # a path into a structured property selects part of it
        if "/" in path and prop is not None and prop.complex_type:
            if et.resolve(path) is None:
                raise SapError(
                    "Property '%s' not found in the structured property '%s'"
                    % (path.split("/", 1)[1], head), 400, target=path)
            names.append(path)
            continue
        names.append(head)
    return names


# --------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------


def dispatch(ctx: Context, method: str, path: str, query: str,
             headers: Dict[str, str], body: bytes) -> Response:
    svc, rest = service_for_path(path)
    if svc is None:
        raise SapError("Resource not found for the segment '%s'" % path.strip("/"), 404)
    opts = parse_query(query)
    xml = _wants_xml(opts, headers) and svc.version < 4
    try:
        return _dispatch(ctx, svc, rest, method.upper(), opts, headers, body, xml)
    except SapError as err:
        return Response.error(err, "xml" if xml else "json", svc.version)


def _dispatch(ctx, svc, rest, method, opts, headers, body, xml) -> Response:
    rest = rest.strip("/")

    if rest in ("", "/"):
        if method != "GET":
            raise SapError("Method %s is not allowed on the service document" % method, 405)
        if svc.version >= 4:
            return Response(body=odata4.service_document(svc, ctx.base_url))
        if xml:
            return Response(body=metadata.service_document_xml(svc, ctx.base_url),
                            content_type="application/atomsvc+xml;charset=utf-8")
        return Response(body=metadata.service_document_json(svc, ctx.base_url))

    if rest == "annotations":
        if method != "GET":
            raise SapError(
                "Method %s is not allowed on the annotation document" % method, 405)
        if not sap_annotations.has_annotations(svc):
            raise SapError(
                "This service publishes no annotation document. The V4 services "
                "carry their annotations inside $metadata, and the A2X APIs "
                "publish none, as SAP's own do not.", 404)
        return Response(body=sap_annotations.annotations_document(svc),
                        content_type=XML_CT,
                        headers={"DataServiceVersion": "2.0"})

    if rest == "$metadata":
        if method != "GET":
            raise SapError("Method %s is not allowed on $metadata" % method, 405)
        if svc.version >= 4:
            # V4 metadata negotiates: CSDL JSON when JSON is asked for
            accept = (headers.get("accept") or "").lower()
            if (opts.get("$format") or "").lower() == "json" or (
                    "json" in accept and "xml" not in accept):
                return Response(body=metadata4.metadata_json(svc),
                                headers={"OData-Version": "4.0"})
            return Response(body=metadata4.metadata_document(svc), content_type=XML_CT,
                            headers={"OData-Version": "4.0"})
        return Response(body=metadata.metadata_document(svc), content_type=XML_CT,
                        headers={"DataServiceVersion": "2.0"})

    _check_options(opts, svc.version, ctx.unsupported_option_status)
    segments = _split_path(rest)
    first = segments[0]
    m = _SEGMENT_RE.match(first)
    if not m:
        raise SapError("Resource not found for the segment '%s'" % first, 404)
    set_name, predicate = m.group(1), m.group(2)
    if set_name not in svc.sets:
        raise SapError("Resource not found for the segment '%s'" % set_name, 404)
    et = ENTITY_TYPES[svc.sets[set_name]]

    tail = segments[1:]

    # ---- collection level ------------------------------------------------
    if predicate is None:
        if tail == ["$count"]:
            if method != "GET":
                raise SapError("Method %s is not allowed on $count" % method, 405)
            if opts.get("$apply"):
                raise SapError(
                    "The $count segment cannot be combined with $apply; ask for "
                    "$count=true beside it instead", 400)
            where, params = _where_from(opts, et, svc.version)
            return Response(body=str(store.count(ctx.conn, et, where, params)),
                            content_type="text/plain;charset=utf-8")
        if tail:
            raise SapError("Resource not found for the segment '%s'" % tail[0], 404)
        _refuse_writes(svc, method, set_name)
        if method == "GET":
            return _read_collection(ctx, svc, et, set_name, opts, headers=headers)
        if method == "POST":
            _refuse_unless(capabilities(svc, et)[0], method, set_name, "creatable")
            return _create(ctx, svc, et, set_name, opts, body)
        raise SapError("Method %s is not allowed on entity set '%s'" % (method, set_name), 405)

    _refuse_writes(svc, method, set_name)
    keys = parse_key_predicate(predicate, et)

    # ---- entity level ----------------------------------------------------
    if not tail:
        if method == "GET":
            row = store.get(ctx.conn, et, keys)
            if row is None:
                raise SapError(_not_found(et, keys), 404)
            etag = etag_for(et, row)
            if etag and etag_matches(headers.get("if-none-match"), etag):
                return Response(304, headers={"ETag": etag}, body=b"", content_type=None)
            select = _select_list(opts, et)
            expand = _parse_expand(opts.get("$expand", ""), et, svc.version) if opts.get("$expand") else {}
            entity = _render(ctx, row, et, svc, select, expand)
            if svc.version >= 4:
                body = odata4.entity_envelope(
                    entity, _context_for(ctx, svc, set_name, opts, single=True))
                response = Response(body=body, headers={"OData-Version": "4.0"})
            else:
                response = Response(body=entity_envelope(entity))
            if etag:
                response.headers["ETag"] = etag
            return response
        if method in ("PATCH", "MERGE", "PUT"):
            _refuse_unless(capabilities(svc, et)[1], method, set_name, "updatable")
            _check_if_match(ctx, et, keys, headers)
            payload = _json_body(body)
            check_writable(et, payload, creating=False,
                           existing=store.get(ctx.conn, et, keys))
            _check_required(et, payload, "replace" if method == "PUT" else "merge")
            store.update(ctx.conn, et, keys, payload, merge=(method != "PUT"), user=ctx.user)
            warnings = sap_messages.after_write(ctx.conn, et, keys)
            etag = etag_for(et, store.get(ctx.conn, et, keys))
            response = Response(204, headers={"ETag": etag} if etag else {},
                                body=b"", content_type=None)
            return _with_messages(response, warnings)
        if method == "DELETE":
            _refuse_unless(capabilities(svc, et)[2], method, set_name, "deletable")
            _check_if_match(ctx, et, keys, headers)
            store.delete(ctx.conn, et, keys)
            return Response(204, body=b"", content_type=None)
        raise SapError("Method %s is not allowed on an entity" % method, 405)

    row = store.get(ctx.conn, et, keys)
    if row is None:
        raise SapError(_not_found(et, keys), 404)

    # ---- association links ($links in V2, $ref in V4) ---------------------
    if tail[0] == "$links" and svc.version < 4:
        return _links(ctx, svc, et, row, tail[1:], method, opts, body)
    if svc.version >= 4 and tail[-1] == "$ref" and len(tail) >= 2:
        return _links(ctx, svc, et, row, tail[:-1], method, opts, body)

    # ---- property value --------------------------------------------------
    if len(tail) >= 1 and et.prop(tail[0]) is not None:
        prop = et.prop(tail[0])
        if method != "GET":
            raise SapError("Method %s is not allowed on a property" % method, 405)
        if prop.complex_type:
            return _complex_property(svc, prop, row, tail[1:])
        value = to_json_value(prop, row[prop.name])
        if len(tail) == 2 and tail[1] == "$value":
            return Response(body="" if value is None else str(value),
                            content_type="text/plain;charset=utf-8")
        if len(tail) == 1:
            return Response(body={"d": {prop.name: value}})
        raise SapError("Resource not found for the segment '%s'" % tail[1], 404)

    # ---- navigation ------------------------------------------------------
    nav_segment = tail[0]
    nm = _SEGMENT_RE.match(nav_segment)
    nav = et.nav(nm.group(1)) if nm else None
    if nav is None:
        raise SapError("Resource not found for the segment '%s'" % nav_segment, 404)
    target = ENTITY_TYPES[nav.target]
    target_svc = _service_of(target.name, svc)
    target_set = _set_name(target_svc, target.name)

    join_where = " AND ".join('"%s" = ?' % remote for _l, remote in nav.join)
    join_params = [row[local] for local, _r in nav.join]

    if nm.group(2) or nav.multiplicity == "1":
        if nm.group(2):
            child_keys = parse_key_predicate(nm.group(2), target)
        else:
            child_keys = {remote: row[local] for local, remote in nav.join}
        child = store.get(ctx.conn, target, child_keys)
        if child is None:
            raise SapError(_not_found(target, child_keys), 404)
        if method == "GET":
            select = _select_list(opts, target)
            expand = _parse_expand(opts.get("$expand", ""), target, target_svc.version) if opts.get("$expand") else {}
            return Response(body=entity_envelope(
                _render(ctx, child, target, target_svc, select, expand)))
        raise SapError("Method %s is not allowed on this resource" % method, 405)

    if tail[1:] == ["$count"]:
        where, params = _where_from(opts, target, target_svc.version)
        combined, all_params = _merge_where(join_where, join_params, where, params)
        return Response(body=str(store.count(ctx.conn, target, combined, all_params)),
                        content_type="text/plain;charset=utf-8")
    if tail[1:]:
        raise SapError("Resource not found for the segment '%s'" % tail[1], 404)

    if method == "GET":
        return _read_collection(ctx, target_svc, target, target_set, opts,
                                extra_where=join_where, extra_params=join_params,
                                headers=headers)
    if method == "POST":
        _refuse_unless(capabilities(target_svc, target)[0], method, target_set, "creatable")
        parent_keys = {remote: row[local] for local, remote in nav.join}
        return _create(ctx, target_svc, target, target_set, opts, body, parent_keys)
    raise SapError("Method %s is not allowed on '%s'" % (method, nav_segment), 405)


def _not_found(et: EntityType, keys) -> str:
    return "No entity with key %s found in '%s'" % (
        ", ".join("%s='%s'" % (k, v) for k, v in keys.items()), et.name)


def _set_name(svc: Service, type_name: str) -> str:
    for set_name, tname in svc.sets.items():
        if tname == type_name:
            return set_name
    return type_name


def _split_path(rest: str) -> List[str]:
    """Split on '/' but keep key predicates intact."""
    out, buf, depth = [], "", 0
    for ch in rest:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "/" and depth == 0:
            out.append(buf)
            buf = ""
        else:
            buf += ch
    if buf:
        out.append(buf)
    return [unquote(s) for s in out if s]


def _where_from(opts, et, version: int) -> Tuple[str, list]:
    if "$filter" not in opts or not opts["$filter"].strip():
        return "", []
    return build_where(opts["$filter"], et, version)


def _merge_where(w1, p1, w2, p2):
    if w1 and w2:
        return "(%s) AND (%s)" % (w1, w2), list(p1) + list(p2)
    return (w1 or w2), list(p1) + list(p2)


def _refuse_writes(svc, method: str, set_name: str) -> None:
    """A read-only service takes no writes, and says so the way SAP does.

    Declaring it in $metadata is not enough on its own: a client that writes
    anyway would work here and fail against the real service, which is the
    one thing a mock must never do.
    """
    if method in ("GET", "HEAD") or not svc.read_only:
        return
    raise SapError(
        "'%s' is a read-only entity set: %s reports what other services post, "
        "and is not modified through it" % (set_name, svc.name),
        405, code="/IWBEP/CX_MGW_NOT_IMPL_EXC")


def _refuse_unless(allowed: bool, method: str, set_name: str, facet: str) -> None:
    """Refuse a write `$metadata` says the set does not take (#227).

    A posted document is the one case today: changed, deleted or given a line
    of its own (#248), it no longer agrees with the accounting document and
    open item it posted, and a client that did it here would be refused by SAP.
    """
    if allowed:
        return
    raise SapError(
        "Method %s is not allowed on entity set '%s': $metadata declares it not %s"
        % (method, set_name, facet), 405, code="/IWBEP/CX_MGW_NOT_IMPL_EXC")


def _read_collection(ctx, svc, et, set_name, opts, extra_where="", extra_params=(),
                     headers=None):
    if opts.get("$apply"):
        return _read_aggregate(ctx, svc, et, set_name, opts, extra_where, extra_params)
    headers = headers or {}
    token = odata_delta.token_option(opts)
    if token:
        return _read_delta(ctx, svc, et, set_name, opts, token, extra_where, extra_params)
    # Taken before the rows are read: a change landing between the query and the
    # mint would otherwise fall in the gap and never be reported.
    tracking = odata_delta.wants_tracking(headers)
    moment = clock.now() if tracking else None
    where, params = _where_from(opts, et, svc.version)
    where, params = _merge_where(extra_where, extra_params, where, params)
    order = build_orderby(opts["$orderby"], et) if opts.get("$orderby") else ""
    top = _int_option(opts, "$top")
    skip = _int_option(opts, "$skip")
    select = _select_list(opts, et)
    expand = _parse_expand(opts.get("$expand", ""), et, svc.version) if opts.get("$expand") else {}

    rows = store.query(ctx.conn, et, where, params, order, top, skip)
    total = _wants_count(opts, svc)
    if total:
        total = store.count(ctx.conn, et, where, params)
    else:
        total = None

    entities = [_render(ctx, r, et, svc, select, expand) for r in rows]
    link = None
    if tracking:
        odata_delta.require_change_property(et)
        link = _delta_link(ctx, svc, set_name, opts, moment)

    if svc.version >= 4:
        body = odata4.collection_envelope(
            entities, _context_for(ctx, svc, set_name, opts), total)
        if link:
            body["@odata.deltaLink"] = link
        response = Response(body=body, headers={"OData-Version": "4.0"})
    else:
        body = collection_envelope(entities, total)
        if link:
            body["d"]["__delta"] = link
        response = Response(body=body, headers={"DataServiceVersion": "2.0"})
    if link:
        response.headers["Preference-Applied"] = "odata.track-changes"
    return response


def _delta_link(ctx, svc, set_name, opts, moment=None) -> str:
    """Where the client comes back to ask what changed."""
    token = odata_delta.mint(moment)
    keep = [(key, value) for key, value in opts.items()
            if key in ("$filter", "$select", "$expand", "$format")]
    spelling = "$deltatoken=%s" % token if svc.version >= 4 else "!deltatoken='%s'" % token
    query = "&".join([urlencode(keep, safe="$,/'() ")] + [spelling]) if keep else spelling
    return "%s%s/%s?%s" % (ctx.base_url, svc.path, set_name, query)


def _read_delta(ctx, svc, et, set_name, opts, token, extra_where, extra_params) -> Response:
    """Answer with what changed since the token was issued, deletions included."""
    since = odata_delta.read(token)
    moment = clock.now()      # before the query, for the same reason
    where, params = _where_from(opts, et, svc.version)
    where, params = _merge_where(extra_where, extra_params, where, params)
    changed_where, changed_params = odata_delta.changed_since(et, since)
    where, params = _merge_where(where, params, changed_where, changed_params)

    select = _select_list(opts, et)
    expand = _parse_expand(opts.get("$expand", ""), et, svc.version) if opts.get("$expand") else {}
    rows = store.query(ctx.conn, et, where, params, "",
                       _int_option(opts, "$top"), _int_option(opts, "$skip"))
    entities = [_render(ctx, r, et, svc, select, expand) for r in rows]

    removed = odata_delta.deletions_since(ctx.conn, et, since)
    link = _delta_link(ctx, svc, set_name, opts, moment)

    if svc.version >= 4:
        for keys in removed:
            entities.append({
                "@id": "%s%s/%s%s" % (ctx.base_url, svc.path, set_name,
                                      key_predicate(et, keys)),
                "@removed": {"reason": "deleted"},
            })
        body = odata4.collection_envelope(
            entities, _context_for(ctx, svc, set_name, opts).replace(
                "#" + set_name, "#" + set_name + "/$delta", 1))
        body["@odata.deltaLink"] = link
        return Response(body=body, headers={"OData-Version": "4.0",
                                            "Preference-Applied": "odata.track-changes"})

    for keys in removed:
        uri = "%s%s/%s%s" % (ctx.base_url, svc.path, set_name, key_predicate(et, keys))
        entities.append({"__metadata": {"id": uri, "uri": uri, "deleted": True,
                                        "type": "%s.%s" % (svc.namespace, et.edm_name)}})
    body = collection_envelope(entities)
    body["d"]["__delta"] = link
    return Response(body=body, headers={"DataServiceVersion": "2.0",
                                        "Preference-Applied": "odata.track-changes"})


def _read_aggregate(ctx, svc, et, set_name, opts, extra_where, extra_params) -> Response:
    """Answer an $apply pipeline: rows of grouping keys and aggregates.

    These are not entities, so they carry no ETag, no id and no navigation -
    only what the pipeline produced, and a context naming those columns.
    """
    for option in ("$select", "$expand", "$filter"):
        if opts.get(option):
            raise SapError(
                "%s cannot be combined with $apply; put it inside the pipeline, "
                "as in $apply=filter(...)/groupby(...)" % option, 400)

    plan = odata_apply.parse(opts["$apply"], et)
    if extra_where:
        plan.where = ("(%s) AND (%s)" % (extra_where, plan.where)
                      if plan.where else extra_where)
        plan.params = list(extra_params) + list(plan.params)
    if opts.get("$orderby"):
        odata_apply._orderby(plan, opts["$orderby"])
    top, skip = _int_option(opts, "$top"), _int_option(opts, "$skip")
    if top is not None:
        plan.top = top
    if skip is not None:
        plan.skip = skip

    rows = odata_apply.run(ctx.conn, et, plan)

    total = None
    if _wants_count(opts, svc):
        counting = odata_apply.parse(opts["$apply"], et)
        counting.where, counting.params = plan.where, plan.params
        # how many groups there are, not how many this page shows
        counting.top = counting.skip = None
        counting.order = ""
        total = len(odata_apply.run(ctx.conn, et, counting))

    context = odata4.context_url(
        ctx.base_url, svc, "%s(%s)" % (set_name, ",".join(plan.names)))
    return Response(body=odata4.collection_envelope(rows, context, total),
                    headers={"OData-Version": "4.0"})


def _wants_count(opts, svc) -> bool:
    """V4 asks with $count=true, V2 with $inlinecount=allpages."""
    if svc.version >= 4:
        raw = (opts.get("$count") or "").lower()
        if raw in ("", "false"):
            return False
        if raw == "true":
            return True
        raise SapError("Invalid value '%s' for $count" % opts["$count"], 400)
    inline = (opts.get("$inlinecount") or "").lower()
    if inline == "allpages":
        return True
    if inline not in ("", "none"):
        raise SapError("Invalid value '%s' for $inlinecount" % opts["$inlinecount"], 400)
    return False


def _check_if_match(ctx: Context, et: EntityType, keys: Dict[str, Any],
                    headers: Dict[str, str]) -> None:
    """Enforce optimistic concurrency before a modifying request.

    Only types that declare a concurrency property have an ETag; for anything
    else a validator is meaningless and is ignored, which is how Gateway
    behaves for entity sets without ConcurrencyMode="Fixed".
    """
    row = store.get(ctx.conn, et, keys)
    if row is None:
        raise SapError(_not_found(et, keys), 404)
    etag = etag_for(et, row)
    if etag is None:
        return
    supplied = headers.get("if-match")
    if supplied is None:
        if ctx.require_if_match:
            raise SapError(
                "This request must carry an If-Match header with the ETag of "
                "'%s'. Read the entity first and send back its ETag." % et.name,
                428, code="/IWBEP/CX_MGW_BUSI_EXCEPTION")
        return
    if not etag_matches(supplied, etag):
        raise SapError(
            "The entity was changed by another user after it was read. Read it "
            "again and repeat the change (current ETag %s)." % etag,
            412, code="/IWBEP/CX_MGW_BUSI_EXCEPTION")


def _links(ctx, svc, et: EntityType, row, tail: List[str], method: str,
           opts: Dict[str, str], body: bytes) -> Response:
    """Serve `…/$links/<nav>`, the addressable form of an association.

    Reads answer with bare URIs instead of entities.  Writes re-point the
    foreign key columns named in `Nav.join`; where those columns are part of
    the dependent's key - which is the case for every composition, a sales
    order and its items for instance - repointing them would be a key change,
    and SAP rejects that.  `store.update` already draws exactly that line, so
    the write paths go through it rather than reimplementing the rule.
    """
    if not tail:
        raise SapError("The $links segment must be followed by a navigation property", 400)

    match = _SEGMENT_RE.match(tail[0])
    nav = et.nav(match.group(1)) if match else None
    if nav is None:
        raise SapError("Resource not found for the segment '%s'" % tail[0], 404)
    target = ENTITY_TYPES[nav.target]
    target_svc = _service_of(target.name, svc)
    predicate = match.group(2)
    rest = tail[1:]

    join_where = " AND ".join('"%s" = ?' % remote for _l, remote in nav.join)
    join_params = [row[local] for local, _r in nav.join]

    if rest == ["$count"]:
        if method != "GET":
            raise SapError("Method %s is not allowed on $count" % method, 405)
        where, params = _where_from(opts, target, target_svc.version)
        combined, all_params = _merge_where(join_where, join_params, where, params)
        return Response(body=str(store.count(ctx.conn, target, combined, all_params)),
                        content_type="text/plain;charset=utf-8")
    if rest:
        raise SapError("Resource not found for the segment '%s'" % rest[0], 404)

    if method == "GET":
        if predicate:
            raise SapError("A key predicate is not allowed when reading $links", 400)
        return _read_links(ctx, target_svc, target, nav, row, opts,
                           join_where, join_params)

    if method in ("POST", "PUT", "MERGE", "PATCH"):
        if nav.multiplicity == "*" and method != "POST":
            raise SapError(
                "Use POST to add a link to the collection '%s'" % nav.name, 405)
        if nav.multiplicity == "1" and method == "POST":
            raise SapError(
                "Use PUT to set the link '%s', which refers to a single entity" % nav.name,
                405)
        payload = _json_body(body)
        other = _resolve_link_uri(
            ctx, target_svc, target,
            payload.get("@odata.id") if svc.version >= 4 else payload.get("uri"))
        _write_link(ctx, et, row, nav, target, other)
        return Response(204, body=b"", content_type=None)

    if method == "DELETE":
        other = None
        if predicate:
            other_keys = parse_key_predicate(predicate, target)
            other = store.get(ctx.conn, target, other_keys)
            if other is None:
                raise SapError(_not_found(target, other_keys), 404)
        elif nav.multiplicity == "*":
            raise SapError(
                "Deleting a link in the collection '%s' needs the key of the entity "
                "to unlink, as in $links/%s(...)" % (nav.name, nav.name), 400)
        _write_link(ctx, et, row, nav, target, other, clear=True)
        return Response(204, body=b"", content_type=None)

    raise SapError("Method %s is not allowed on $links" % method, 405)


def _read_links(ctx, target_svc, target: EntityType, nav, row, opts,
                join_where, join_params) -> Response:
    v4 = target_svc.version >= 4
    if nav.multiplicity == "1":
        keys = {remote: row[local] for local, remote in nav.join}
        other = store.get(ctx.conn, target, keys)
        if other is None:
            raise SapError(_not_found(target, keys), 404)
        uri = entity_uri(ctx.base_url, target_svc, target, other)
        if v4:
            return Response(body={
                "@odata.context": odata4.context_url(
                    ctx.base_url, target_svc, "$ref"),
                "@odata.id": uri}, headers={"OData-Version": "4.0"})
        return Response(body={"d": {"uri": uri}})

    where, params = _where_from(opts, target, target_svc.version)
    where, params = _merge_where(join_where, join_params, where, params)
    order = build_orderby(opts["$orderby"], target) if opts.get("$orderby") else ""
    rows = store.query(ctx.conn, target, where, params, order,
                       _int_option(opts, "$top"), _int_option(opts, "$skip"))
    key = "@odata.id" if v4 else "uri"
    links = [{key: entity_uri(ctx.base_url, target_svc, target, r)} for r in rows]

    total = store.count(ctx.conn, target, where, params) \
        if _wants_count(opts, target_svc) else None
    if v4:
        return Response(
            body=odata4.collection_envelope(
                links, odata4.context_url(ctx.base_url, target_svc, "$ref"), total),
            headers={"OData-Version": "4.0"})
    return Response(body=collection_envelope(links, total),
                    headers={"DataServiceVersion": "2.0"})


def _resolve_link_uri(ctx, target_svc, target: EntityType, uri):
    """Turn the `{"uri": …}` payload of a link write into the row it names."""
    if not uri or not isinstance(uri, str):
        raise SapError(
            "The request body must be a JSON object holding the URI of the "
            'entity to link, as in {"uri": "…"} (V2) or {"@odata.id": "…"} (V4)',
            400, target="uri")
    path = urlparse(uri).path or uri
    segment = unquote(path.rstrip("/").rsplit("/", 1)[-1])
    match = _SEGMENT_RE.match(segment)
    if not match or not match.group(2):
        raise SapError("'%s' does not address an entity" % uri, 400, target="uri")
    set_name = match.group(1)
    expected = _set_name(target_svc, target.name)
    if set_name != expected:
        raise SapError(
            "The link must refer to an entity of '%s', but '%s' was given"
            % (expected, set_name), 400, target="uri")
    keys = parse_key_predicate(match.group(2), target)
    other = store.get(ctx.conn, target, keys)
    if other is None:
        raise SapError(_not_found(target, keys), 404)
    return other


def _write_link(ctx, et: EntityType, row, nav, target: EntityType, other,
                clear: bool = False) -> None:
    """Point a link at `other`, or clear it.

    For a to-many navigation the dependent carries the foreign key, so the
    *other* row is updated; for a to-one navigation this row carries it.
    """
    if nav.multiplicity == "*":
        subject, subject_type = other, target
        values = {remote: (None if clear else row[local]) for local, remote in nav.join}
    else:
        subject, subject_type = row, et
        values = {local: (None if clear else other[remote]) for local, remote in nav.join}
    for name, value in list(values.items()):
        if value is None:
            values[name] = store.initial_value(subject_type.prop(name))
    # A link is a property written another way: it may not change what an
    # update of the row could not (#227).
    if not subject_type.updatable:
        raise SapError("Links of '%s' are not changed: $metadata declares it not "
                       "updatable" % subject_type.name, 405,
                       code="/IWBEP/CX_MGW_NOT_IMPL_EXC")
    check_writable(subject_type, values, creating=False)
    keys = {p.name: subject[p.name] for p in subject_type.keys}
    store.update(ctx.conn, subject_type, keys, values, merge=True, user=ctx.user)


def _blank(value: Any) -> bool:
    """Nothing, or a string of nothing but spaces: no value an order can rest on."""
    return value is None or (isinstance(value, str) and not value.strip())


def _check_required(et: EntityType, payload: Any, write: str) -> None:
    """Refuse a write that leaves an entity without a property it requires.

    `write` is "create", "replace" (a PUT) or "merge" (a PATCH or MERGE). A
    create and a PUT store the payload as the entity entire, since a property
    a PUT leaves out is reset to empty, so every required property must be in
    it and not blank. A merge changes only what it sends, so only a required
    property it sends blank is refused (#265). Blank is empty after `strip()`:
    a sold-to party of spaces is no sold-to party (#245).
    """
    if not et.required or not isinstance(payload, dict):
        return
    # A property that does not exist is the first thing wrong with a payload,
    # and the insert or update says so by name; ask it first.
    store.split_payload(et, payload)
    if write == "merge":
        missing = [name for name in et.required
                   if name in payload and _blank(payload[name])]
    else:
        missing = [name for name in et.required if _blank(payload.get(name))]
    if not missing:
        return
    raise SapError("%s needs %s %s" % (et.name, ", ".join(missing), {
        "create": "to be created",
        "replace": "in a PUT, which replaces the whole entity",
        "merge": "and an update may not leave it empty",
    }[write]), 400, target=missing[0])


def _json_body(body: bytes) -> dict:
    if not body:
        raise SapError("A request body is required", 400)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SapError("The request body is not valid JSON: %s" % exc, 400)
    if isinstance(payload, dict) and "d" in payload and isinstance(payload["d"], dict):
        payload = payload["d"]
    if not isinstance(payload, dict):
        raise SapError("The request body must be a JSON object", 400)
    return payload


def _with_messages(response: Response, warnings: List[dict]) -> Response:
    """Attach warnings to a response without changing its status."""
    header = sap_messages.to_header(warnings)
    if header:
        response.headers["sap-message"] = header
    return response


# How `A_SupplierInvoice` spells the things `documents.post_supplier_invoice`
# asks for, and what an item of one spells. Declared rather than written out
# at the call site, so the two vocabularies sit side by side where a reader
# can check them against each other.
_SUPPLIER_INVOICE = {
    "InvoicingParty": "supplier",
    "SupplierInvoiceIDByInvcgParty": "reference",
    "CompanyCode": "company_code",
    "DocumentDate": "document_date",
    "PostingDate": "posting_date",
    "InvoiceGrossAmount": "gross",
    "DocumentCurrency": "currency",
    "PaymentTerms": "terms",
    "DueCalculationBaseDate": "baseline_date",
    "NetPaymentDays": "net_payment_days",
    "CashDiscount1Days": "discount1_days",
    "CashDiscount1Percent": "discount1_percent",
    "CashDiscount2Days": "discount2_days",
    "CashDiscount2Percent": "discount2_percent",
    "PaymentBlockingReason": "payment_block",
    "PaymentMethod": "payment_method",
    "BPBankAccountInternalID": "bank_details",
    "SupplierInvoiceIsCreditMemo": "credit_memo",
}

_SUPPLIER_INVOICE_ITEM = {
    "PurchaseOrder": "purchase_order",
    "PurchaseOrderItem": "purchase_order_item",
    "SupplierInvoiceItemAmount": "amount",
    "QuantityInPurchaseOrderUnit": "quantity",
    "PurchaseOrderQuantityUnit": "unit",
    "SupplierInvoiceItemText": "text",
}


def _posting_fields(et, payload, allowed, what="a supplier invoice",
                    when="the invoice posts"):
    """`payload` in a posting function's own vocabulary, or a refusal.

    Anything this route does not act on is refused by name, and the message
    says what it does take: a POST that appears to set the accounting
    document and silently does not is worse than one that says it cannot.

    Values go out as the **database** value, which for `Edm.DateTime` is the
    ISO date-time the posting functions read, whether the client sent ISO
    or V2's `/Date(ms)/`. It used to make the round trip on to the json
    value, which is V2 wire form either way: `[:10]` of
    `/Date(1790380800000)/` is `'/Date(1790'`, and a POST carrying a posting
    date answered 500 saying a valid date was not one (#200). The json form
    was doing nothing else - for a string it is the identity, and a decimal
    is the same text in both.
    """
    out = {}
    for name, value in payload.items():
        if name in ("__metadata", "__count", "__deferred") or et.nav(name):
            continue
        prop = et.prop(name)
        if prop is None:
            raise SapError(
                "Property '%s' does not exist in type '%s'" % (name, et.name),
                400, target=name)
        if name in allowed:
            out[allowed[name]] = to_db_value(prop, value)
        elif prop.key:
            # The document number comes from its own number range and the
            # year from the posting date, as they do for a document posted
            # any other way. Honouring a number the client chose is what let
            # a POST take the range's next value (#154).
            raise SapError(
                "Key property '%s' is assigned when %s and "
                "cannot be supplied" % (name, when), 400, target=name)
        else:
            raise SapError(
                "Property '%s' is not set when posting %s; "
                "this route takes %s" % (name, what, ", ".join(sorted(allowed))),
                400, target=name)
    return out


def _children(et, payload, nav_name):
    """The entities a deep insert gives for `nav_name`, read as any create's.

    `store.split_payload` holds each to being a JSON object (#151); the two
    posting routes read the navigation themselves, so `[5]`, `{"results": 7}`
    or `"abc"` got past it to a 500 (#230).
    """
    if payload.get(nav_name) is None:
        # Left out or null: no items, as these routes always read it.
        return []
    _, deep = store.split_payload(et, {nav_name: payload[nav_name]})
    return deep.get(nav_name, [])


def _post_supplier_invoice(ctx, et, payload):
    """A POST to `A_SupplierInvoice` posts the invoice, not just stores a row.

    `documents` is where a document is made - "a document created one way has
    to look like one created another" - and this route was the one caller
    going around it. So a POST landed an invoice with no accounting document
    and no open item: one that exists, says nothing about not being posted,
    and can never be paid, answered with a 201 (#97). It also drew its number
    from `MAX(existing) + 1` rather than from the number range, taking the
    value the next inbound `INVOIC` was going to use (#154).

    Going through `post_supplier_invoice` settles both, and makes the two ways
    an invoice gets into this mock produce the same thing.

    The entity publishes a gross and no split, so an invoice posted this way
    carries no input tax: its net is its gross. Items are optional, and if
    they all state an amount they have to come to that net - which is
    `post_supplier_invoice`'s own rule, not a second one here.
    """
    invoice = _posting_fields(et, payload, _SUPPLIER_INVOICE)
    # SAP's flag: "X" a credit memo (#242), blank an invoice.
    flag = str(invoice.get("credit_memo") or "").upper()
    if flag not in ("", "X"):
        raise SapError("SupplierInvoiceIsCreditMemo is %s; it is X for a credit "
                       "memo or blank for an invoice" % invoice["credit_memo"],
                       400, target="SupplierInvoiceIsCreditMemo")
    invoice["credit_memo"] = flag == "X"
    children = _children(et, payload, "to_SuplrInvcItemPurOrdRef")
    items = [_posting_fields(ENTITY_TYPES["A_SuplrInvcItemPurOrdRef"], child,
                             _SUPPLIER_INVOICE_ITEM) for child in children]
    if items:
        invoice["items"] = items
    posted = documents.post_supplier_invoice(ctx, invoice)
    return {"SupplierInvoice": posted["supplier_invoice"],
            "FiscalYear": posted["fiscal_year"]}


# How `A_MaterialDocumentHeader` and its items spell what
# `documents.post_goods_receipt` asks for. Beside the two above so a reader
# can check the three against each other.
_MATERIAL_DOCUMENT = {
    "ReferenceDocument": "delivery_note",
    "DocumentDate": "document_date",
    "PostingDate": "posting_date",
}

_MATERIAL_DOCUMENT_ITEM = {
    "Material": "material",
    "Plant": "plant",
    "PurchaseOrder": "purchase_order",
    "PurchaseOrderItem": "purchase_order_item",
    "GoodsMovementType": "movement_type",
    "QuantityInEntryUnit": "quantity",
    "EntryUnit": "unit",
}


def _post_goods_receipt(ctx, et, payload):
    """A POST to `A_MaterialDocumentHeader` posts the receipt.

    The same rule as the supplier invoice: `documents` is where a document is
    made, so a receipt posted over OData is the same thing as one posted any
    other way - the number comes from the `MATERIALDOCUMENT` range and the
    items are numbered in the order they arrive.

    Items are not optional here, unlike an invoice's. A material document
    with no items records that nothing arrived, and the whole point of this
    document is to be quotable by an invoice line.
    """
    receipt = _posting_fields(et, payload, _MATERIAL_DOCUMENT,
                              what="a goods receipt",
                              when="the receipt posts")
    children = _children(et, payload, "to_MaterialDocumentItem")
    receipt["items"] = [
        _posting_fields(ENTITY_TYPES["A_MaterialDocumentItem"], child,
                        _MATERIAL_DOCUMENT_ITEM,
                        what="a goods receipt item",
                        when="the receipt posts")
        for child in children]
    posted = documents.post_goods_receipt(ctx, receipt)
    return {"MaterialDocument": posted["material_document"],
            "MaterialDocumentYear": posted["material_document_year"]}


def _create(ctx, svc, et, set_name, opts, body, parent_keys=None) -> Response:
    payload = _json_body(body)
    # Before anything is written, and including the children of a deep
    # insert: a payload refused halfway is a payload that half happened.
    check_writable(et, payload, creating=True)
    _check_required(et, payload, "create")
    if et.name == "A_SupplierInvoice" and not parent_keys:
        keys = _post_supplier_invoice(ctx, et, payload)
    elif et.name == "A_MaterialDocumentHeader" and not parent_keys:
        keys = _post_goods_receipt(ctx, et, payload)
    else:
        keys = store.insert(ctx.conn, et, payload, user=ctx.user,
                            parent_keys=parent_keys)
    warnings = list(sap_messages.after_write(ctx.conn, et, keys))
    for nav in et.navs:
        if nav.multiplicity != "*" or nav.name not in payload:
            continue
        child = ENTITY_TYPES[nav.target]
        parent = store.get(ctx.conn, et, keys)
        for kid in store.children(ctx.conn, parent, et, nav):
            warnings.extend(sap_messages.after_write(
                ctx.conn, child, {p.name: kid[p.name] for p in child.keys}))
    row = store.get(ctx.conn, et, keys)
    expand = _parse_expand(opts.get("$expand", ""), et, svc.version) if opts.get("$expand") else {}
    entity = _render(ctx, row, et, svc, None, expand)
    location = entity_uri(ctx.base_url, svc, et, row)
    etag = etag_for(et, row)
    if svc.version >= 4:
        response_headers = {"Location": location, "OData-Version": "4.0"}
        if etag:
            response_headers["ETag"] = etag
        if warnings:
            # V4 services carry the same messages on the entity itself
            entity["SAP__Messages"] = [
                {k: v for k, v in m.items() if k != "details"} for m in warnings]
        return _with_messages(Response(
            201, headers=response_headers, body=odata4.entity_envelope(
                entity, _context_for(ctx, svc, set_name, opts, single=True))), warnings)
    response_headers = {"Location": location, "DataServiceVersion": "2.0"}
    if etag:
        response_headers["ETag"] = etag
    return _with_messages(
        Response(201, body=entity_envelope(entity), headers=response_headers), warnings)

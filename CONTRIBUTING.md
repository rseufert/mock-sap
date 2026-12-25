# Contributing

Thanks for looking. mock-sap is a black box that speaks SAP's wire shapes so
that integrations can be built and tested without an SAP system. Everything
below follows from that one purpose.

## What the project values

These are not style preferences; they decide what gets merged.

**Fidelity over convenience.** If SAP behaves a certain way, the mock behaves
that way - even when the real behaviour is inconvenient. `BAPI_SALESORDER_CHANGE`
ignores fields the X structure does not flag, and a call that forgets the X
structure changes nothing, because that is what a real BAPI does. A mock that
accepts what SAP rejects teaches a client a lie it will discover in production.

**Say when you are guessing.** Where a detail cannot be verified, the code says
so rather than implying authority. The `sap-message` classes and numbers are
plausible rather than authentic, and both the module and the README state it.
Inventing an entity set, a field or a behaviour that SAP does not have costs more
than leaving a gap.

**No dependencies.** The Python standard library and SQLite, nothing else. A mock
you cannot install in a locked-down CI image is a mock nobody runs. This is not
negotiable, and it is why there is a hand-written `$filter` parser rather than a
library.

**Declare, do not hand-write.** Entity sets, complex types, services and UI
annotations are declarations in `mocksap/schema.py`; tables, `$metadata`, payload
shapes and key handling are derived from them. If you find yourself writing the
same shape in two places, the declaration is missing.

**Refuse rather than half-implement.** An unsupported `$filter` function, an
unknown `$apply` transformation and a table `RFC_READ_TABLE` does not know all
produce an error that names what *is* supported. Silently ignoring an option is
the one thing worse than not having it.

**The wire is the product.** Behaviour a client cannot observe does not need to
exist; behaviour it can observe needs to be right. Document numbers come from
number ranges and items are numbered 10, 20, 30 because a client sees those. No
ATP check runs, because no client can tell.

## Getting set up

Nothing to install:

```bash
git clone https://github.com/rseufert/mock-sap
cd mock-sap
python3 -m mocksap --port 8000        # it is already runnable
python3 -m unittest discover -s tests -v
```

Python 3.8 or newer. CI runs the suite on 3.8 through 3.13 on Linux, and on
Windows; `macos.yml` runs it on macOS every night. So avoid syntax newer than 3.8.

Useful while working:

```bash
python3 tests/test_batch.py           # one surface
python3 tools/check_docs.py           # the docs coverage check CI runs
python3 tools/check_changelog.py      # and the changelog check
python3 tools/check_csdl.py           # the served $metadata against published CSDL
bash examples/demo.sh                 # the curl tour, against a running mock
```

## Where things live

[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) explains how a request flows and
why the layering is what it is; [`docs/FILES.md`](docs/FILES.md) describes every
file. Read the first before a change of any size.

| To add | Edit | Notes |
| --- | --- | --- |
| An entity set | `mocksap/schema.py`, then seed rows in `mocksap/db.py` | Tables, `$metadata`, payload shapes and keys follow automatically |
| A service | `mocksap/schema.py` | `version=4` for OData V4; entity types can be shared between services |
| A `$filter` function | `mocksap/odata.py`, `_Filter.parse_function` | Return a `_Frag`; use `combine()` so a repeated argument binds twice |
| A function module | `mocksap/bapi.py` | `@function(NAME, CamelAlias)` makes it reachable over JSON *and* SOAP |
| An IDoc type | `mocksap/idoc.py` | Add a generator and register it in `GENERATORS` |
| A failure scenario | `mocksap/server.py`, `SCENARIOS` | Add the description too: `/_mock/services` serves the list |
| A UI annotation | `mocksap/schema.py`, the `UI` on the entity type | Rendered into CSDL XML and JSON from the one declaration |

## What a good pull request looks like

- **A test that goes over HTTP.** Every test in `tests/` drives a real mock on a
  real socket; nothing is stubbed. Put it in the module for the surface you
  touched, or add one and give it a row in `docs/FILES.md`.
- **Assertions that could fail.** Check a total against the rows it summarises,
  not against itself. Two of the nastiest bugs in this project's history - a
  delta read that dropped deletions, a `$count` that counted the page instead of
  the groups - returned plausible answers and were caught only by comparing
  against something independently derived.
- **Something outside this project, if you touched `$metadata`.** The suite
  compares what the mock wrote to what `mocksap/schema.py` says it should have
  written, and `schema.py` wrote it — so both can be wrong together and nothing
  here notices. `tools/check_csdl.py` is the one check that cannot share that
  blind spot: it validates every `$metadata` against schemas OASIS and
  Microsoft published, vendored under `tests/samples/external/csdl/`. Run it
  before you push a change to `metadata.py`, `metadata4.py`, `annotations.py`
  or a property declaration. It needs `xmllint`; it says so if you lack it.
- **Documentation that keeps up.** `tools/check_docs.py` fails the build if a
  tracked file has no row in `docs/FILES.md`, if a row names a file that is gone,
  or if a module is missing from the README's layout block. It checks coverage,
  not prose - keeping the prose true is on you.
- **A test module that runs whole on its own.** `python3 tests/test_batch.py`
  has to run every test in the file, so the `if __name__` block goes last and
  `support` is imported before `mocksap`. The same tool checks both: a class
  below `unittest.main()` is skipped without a word, and the run still says OK.
- **A changelog entry, as its own file.** A pull request that touches `mocksap/`
  adds one file under [`changelog.d/`](changelog.d/), named
  `<issue>.<kind>.md` and holding the bullet exactly as it will appear in the
  release. Not a line under `## [Unreleased]`: that section is a pointer at this
  directory now, and an entry written there is never released. Two pull requests
  that each add a file cannot conflict, where two editing the same lines of
  `CHANGELOG.md` conflicted every time - and a pull request that conflicts with
  its base runs no CI at all, so whatever it said about being green was true of
  an older `main`. `changelog.d/README.md` has the format and the reason.

  `tools/check_changelog.py` enforces it: an *entry*, not merely a changed file,
  because the merge that lost one still touched the changelog. The same check
  holds released sections to being history and refuses to let an entry waiting
  for a release disappear. A change that genuinely needs no entry - a comment, a
  rename, a pure refactor - can carry the `no changelog` label, which lifts that
  one rule and leaves the others standing. Do not add the `[#nn]` link
  definition by hand; the release writes it.
- **No new dependencies.** See above.
- **A commit message that says what changed and why.** The why is the part a
  reader cannot reconstruct. Wrap at 72 characters.

Small, focused pull requests are easier to take than large ones. If you are
unsure whether something fits, open an issue first and say what you are trying to
test against the mock - that is usually the fastest way to the right shape.

**Merging.** The maintainer merges, after CI is green. **Squash is the only merge
method here**: one commit per pull request on `main`, so a change is reverted with
one revert and a bisect lands on a whole change rather than on half of one. The
cost is worth knowing: a squash writes a *new* commit, so `git branch --merged`
does not list a squashed branch. Its pull request says whether it was merged.

## Reporting a missing or wrong shape

The most useful bug report contains the payload a real SAP system returned, with
anything sensitive removed, beside what the mock returned. Field names, the exact
envelope and the status code all matter. If you cannot share a payload, the
service and the OData version plus a description of the difference is still
plenty to work with.

## Releasing (maintainers)

`pyproject.toml` is the only place the version is written; `mocksap.__version__`
reads it back from the installed package metadata.

### Before you tag

Projects install this one, and none of them learns from here that a release
happened. Who they are, and how each takes a new release, is `CONSUMERS` in
[`tools/check_changelog.py`](tools/check_changelog.py) - the same declaration
that writes the table at the head of every assembled release section, so this
page and what a release says cannot drift apart. Adding a consumer is one line
there.

What that declaration cannot hold is what to do about them.

**When the assembled section carries a list of things that answer differently,
tell every one of them before you tag.** 0.20.0 is why this step exists. Its
own release notes worked out that mock-acme's floor would take the release
immediately, that its last green nightly ran eight hours before the cent-level
change merged, and that several of its tests assert exact `Decimal` amounts -
and then it shipped, with all of that in the second-to-last section of an
85-line document mock-acme's maintainer had no reason to read. The finding was
right and reached nobody who could act on it. **A release body is not a
notification**, and writing a risk down is not the same as telling the person
it lands on.

**What a consumer was last green against is in its own repository's CI, not
here.** For one that installs `main` on a schedule, that is the fact which
decides whether to wait a day, and no amount of keeping `CONSUMERS` current
answers it.

**One release a day, at most.** 0.20.0 and 0.21.0 both went out on 2026-10-07,
each with a list like that, which is more than a project downstream can read -
let alone re-capture against - however correct each one is. Batch what is ready
and cut it once.

```bash
# bump `version` in pyproject.toml, commit, then:
git tag v0.8.0 && git push origin v0.8.0
gh release create v0.8.0 --generate-notes     # or write the notes by hand
```

Publishing the GitHub Release runs the tests, builds the distributions, checks
that the tag, `pyproject.toml` and the built wheel agree, and uploads to PyPI
through [Trusted Publishing](https://docs.pypi.org/trusted-publishers/) - there is
no API token anywhere. Running the `Publish` workflow by hand publishes to
TestPyPI instead.

The changelog section is assembled rather than written:

```bash
python3 tools/check_changelog.py --release 0.15.0
```

That writes the dated section from the files in `changelog.d/`, in Keep a
Changelog heading order, adds the version's compare link, re-points
`[Unreleased]`, defines every `[#nn]` the new section uses, and deletes the
fragments. Two things it leaves: the paragraph of prose the section opens with,
saying why anyone should upgrade - no tool can write that, and the check fails
while the placeholder is still there - and the version bump in
`pyproject.toml`. Both belong in the same commit as the assembled section.

**Folding an entry into another** is done in that commit too. A fix to
something added since the last release describes a bug no release had, so it
belongs in the entry it corrects, and the released section should say only
what a user of the last release will see. The changelog check reads any edit to
a waiting entry as losing it, so label the release pull request
`changelog folded`: the check then lets the release rewrite or remove waiting
entries and prints each one it folded. The label counts only in a pull request
that assembles a release section. Add it before you push, because a run reads
the labels the pull request had when that run started.

Verify the release by installing the exact version into a clean environment:

```bash
pip install --no-cache-dir "mock-sap==0.9.1"
```

Both parts of that matter, and they fix different problems that look the same
while you are watching them.

**Pin the version.** PyPI's index propagates per edge node, so an install
immediately after a release can still be served the previous one. A plain
`pip install --upgrade` will take it and report success.

**Pass `--no-cache-dir`.** pip caches the index page it fetched earlier, so a
virtualenv that has installed this package before - which is exactly the one
you reach for to verify a release - keeps being told the new version does not
exist:

```
ERROR: Could not find a version that satisfies the requirement mock-sap==0.9.1
       (from versions: 0.9.0)
```

That is not propagation, and waiting will not fix it. `--no-cache-dir` forces
a fresh index fetch, not merely a fresh download.

To tell the two apart, ask PyPI directly:

```bash
curl -s https://pypi.org/simple/mock-sap/ | grep 0.9.1
```

If the files are listed and pip still disagrees, it is pip's cache. If they
are not listed yet, it is propagation, and waiting is the right move.

## Licence

By contributing you agree that your work is licensed under the
[MIT Licence](LICENSE), like the rest of the project.

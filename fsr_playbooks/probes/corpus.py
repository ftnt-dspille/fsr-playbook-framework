"""The slip-probe corpus: load cases, and the pure verdict functions the live runner and the tests share.

A case file is a collection with one extra top-level ``probe:`` block::

    probe:
      id: "01"                      # unique; the file name starts with it
      title: for_each over dict.items
      kind: slip                    # slip (a bug) | control (must pass live and pass fsrpb)
      bug_class: jinja-attribute-shadowing
      fsrpb:                        # what fsrpb must say offline
        code: bad_value             # ErrorCode value
        severity: error             # error | warning | none (none = open gap, not caught yet)
        needle: METHOD              # substring of the message, or null
        catalog: packaged           # packaged (slim DB) | box (needs a box-warmed catalog)
      live:                         # what the run must do on a box
        outcome: fails              # fails | silent | passes | unobserved
        error: "built-in method"    # substring of the run failure text (outcome fails), or null
        readback:                   # silent outcomes: the stored value that proves it
          record: "FSRPB Probe 18 marker"
          field: description
          expect: "built-in method" # bug signature: the bug is live when the stored value contains it
          # correct: true           # optional: the bug is live when the stored value does NOT contain expect
          # expect: present         # the record must exist (any value); bug live when it is missing
      via: "03r"                    # optional: no readback of its own; judged by that companion probe
      proven_on: "8.0.1-6095"       # FortiSOAR build the live result was measured on
      notes: one line on what the case shows

The ``probe`` block is removed before the rest of the file is handed to fsrpb, so the
playbook text is exactly what the box receives.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..mcp_server._shared import load_yaml_text

SLIPS_DIR = Path(__file__).resolve().parent / "slips"

KINDS = ("slip", "control")
FSRPB_SEVERITIES = ("error", "warning", "none")
CATALOGS = ("packaged", "box")
LIVE_OUTCOMES = ("fails", "silent", "passes", "unobserved")
FAILED_STATUSES = frozenset({"failed", "finished_with_error", "terminated", "error", "no-run"})
PRESENT = "present"


@dataclass(frozen=True)
class FsrpbExpect:
    code: str | None
    severity: str
    needle: str | None
    catalog: str


@dataclass(frozen=True)
class Readback:
    record: str
    field: str
    # Substring of the stored value. None means the record must exist (any value).
    expect: str | None
    # False: expect is the bug's signature (bug live when it is in the stored value).
    # True: expect is the correct value (bug live when it is NOT in the stored value).
    correct: bool = False

    @property
    def present(self) -> bool:
        return self.expect is None


@dataclass(frozen=True)
class LiveExpect:
    outcome: str
    error: str | None
    readback: Readback | None
    via: str | None = None  # companion probe whose readback judges this case


@dataclass(frozen=True)
class Case:
    id: str
    title: str
    kind: str
    bug_class: str
    fsrpb: FsrpbExpect
    live: LiveExpect
    proven_on: str
    notes: str
    path: Path
    doc: dict[str, Any]

    @property
    def collection(self) -> str:
        return str(self.doc.get("collection") or "")

    @property
    def is_open_gap(self) -> bool:
        return self.kind == "slip" and self.fsrpb.severity == "none"


def _fail(path: Path, msg: str) -> ValueError:
    return ValueError(f"{path.name}: {msg}")


def _parse_meta(path: Path, meta: dict[str, Any]) -> tuple[FsrpbExpect, LiveExpect]:
    fs = meta.get("fsrpb") or {}
    lv = meta.get("live") or {}
    if not isinstance(fs, dict) or not isinstance(lv, dict):
        raise _fail(path, "fsrpb and live must be mappings")
    severity = fs.get("severity")
    if severity not in FSRPB_SEVERITIES:
        raise _fail(path, f"fsrpb.severity must be one of {FSRPB_SEVERITIES}")
    catalog = fs.get("catalog", "packaged")
    if catalog not in CATALOGS:
        raise _fail(path, f"fsrpb.catalog must be one of {CATALOGS}")
    fsrpb = FsrpbExpect(
        code=fs.get("code"),
        severity=severity,
        needle=fs.get("needle"),
        catalog=catalog,
    )
    if severity != "none" and not fsrpb.code:
        raise _fail(path, "fsrpb.code is required unless severity is none")
    outcome = lv.get("outcome")
    if outcome not in LIVE_OUTCOMES:
        raise _fail(path, f"live.outcome must be one of {LIVE_OUTCOMES}")
    rb = lv.get("readback")
    readback = None
    if rb is not None:
        if not isinstance(rb, dict) or not rb.get("record") or not rb.get("field"):
            raise _fail(path, "live.readback needs record and field")
        expect = rb.get("expect")
        if expect == PRESENT:
            expect = None
        readback = Readback(record=str(rb["record"]), field=str(rb["field"]),
                            expect=None if expect is None else str(expect),
                            correct=bool(rb.get("correct", False)))
    via = lv.get("via")
    if via is not None and readback is not None:
        raise _fail(path, "live.via and live.readback are exclusive")
    if outcome == "silent" and readback is None and via is None:
        raise _fail(path, "live.outcome silent needs a readback or via")
    live = LiveExpect(outcome=outcome, error=lv.get("error"), readback=readback,
                      via=None if via is None else str(via))
    return fsrpb, live


def load_cases(directory: Path | None = None) -> list[Case]:
    """Every case in the corpus, sorted by file name. Raises ValueError on a bad file."""
    root = Path(directory) if directory is not None else SLIPS_DIR
    cases: list[Case] = []
    seen: set[str] = set()
    for path in sorted(root.glob("*.yaml")):
        doc, _ = load_yaml_text(path.read_text(), allow_grounding=False)
        if not isinstance(doc, dict) or not isinstance(doc.get("probe"), dict):
            raise _fail(path, "needs a top-level probe: mapping")
        meta = dict(doc.pop("probe"))
        for key in ("id", "title", "kind", "bug_class", "proven_on"):
            if not meta.get(key):
                raise _fail(path, f"probe.{key} is required")
        if meta["kind"] not in KINDS:
            raise _fail(path, f"probe.kind must be one of {KINDS}")
        if str(meta["id"]) in seen:
            raise _fail(path, f"duplicate probe id {meta['id']}")
        seen.add(str(meta["id"]))
        fsrpb, live = _parse_meta(path, meta)
        if meta["kind"] == "control" and (fsrpb.severity != "none" or live.outcome != "passes"):
            raise _fail(path, "a control must have fsrpb.severity none and live.outcome passes")
        if meta["kind"] == "slip" and live.outcome == "passes":
            raise _fail(path, "a slip must fail, go silent or be unobserved (passes is for controls)")
        if not doc.get("collection") or not doc.get("playbooks"):
            raise _fail(path, "the file must hold a collection with playbooks")
        cases.append(Case(
            id=str(meta["id"]),
            title=str(meta["title"]),
            kind=str(meta["kind"]),
            bug_class=str(meta["bug_class"]),
            fsrpb=fsrpb,
            live=live,
            proven_on=str(meta["proven_on"]),
            notes=str(meta.get("notes") or ""),
            path=path,
            doc=doc,
        ))
    by_id = {c.id: c for c in cases}
    for c in cases:
        if c.live.via is not None and c.live.via not in by_id:
            raise ValueError(f"{c.path.name}: live.via names unknown probe {c.live.via}")
    return cases


def case_text(case: Case, *, collection: str | None = None) -> str:
    """The playbook text fsrpb receives. ``collection`` renames the collection and its playbooks."""
    doc = _deepcopy(case.doc)
    if collection is not None:
        doc["collection"] = collection
        for pb in doc.get("playbooks") or []:
            pb["name"] = collection
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=1000)


def _deepcopy(obj: Any) -> Any:
    import copy
    return copy.deepcopy(obj)


def fsrpb_items(text: str, db: Path) -> list[tuple[str, str, str]]:
    """Everything ``fsrpb verify`` says about the text offline, against the catalog ``db``.

    This is the same verify pipeline the CLI and the MCP tool run (compile, typed walk, per-step
    schema, reachability, branch targets), so an error from any stage counts. Returns
    (code, severity, message) with severity ``error`` for a required fix and ``warning`` for a
    warning. The live probe stage is off: it needs a box connection and adds no findings for a
    slip case (the live run is the other half).
    """
    from fsr_playbooks.mcp_server import verify_playbook

    res = verify_playbook(yaml_text=text, db_path=str(db))
    out: list[tuple[str, str, str]] = []
    for f in res.get("required_fixes") or []:
        out.append((str(f.get("code")), "error", str(f.get("message") or "")))
    for w in res.get("warnings") or []:
        out.append((str(w.get("code")), "warning", str(w.get("message") or "")))
    return list(dict.fromkeys(out))


def finding_matches(case: Case, items: list[tuple[str, str, str]]) -> bool:
    """Does a finding carry the code and needle the case recorded (the metadata check)?"""
    exp = case.fsrpb
    return any(code == exp.code and (exp.needle is None or exp.needle in msg)
               for code, _sev, msg in items)


def fsrpb_state(case: Case, items: list[tuple[str, str, str]], *, push_refused: bool = False) -> str:
    """CAUGHT, SLIPS or CLEAN/BLOCKED (controls). ``items`` come from ``fsrpb_items``.

    A slip is CAUGHT when fsrpb reports any error (any stage, any code), or any warning when the
    case is recorded as a warning. A push the box-side tooling refuses counts as caught too: the
    text never reaches the box.
    """
    if case.kind == "control":
        return "BLOCKED" if any(sev == "error" for _, sev, _ in items) else "CLEAN"
    if push_refused:
        return "CAUGHT"
    errors = any(sev == "error" for _, sev, _ in items)
    if case.fsrpb.severity == "warning":
        return "CAUGHT" if errors or any(sev == "warning" for _, sev, _ in items) else "SLIPS"
    return "CAUGHT" if errors else "SLIPS"


def observe(case: Case, *, run_status: str | None, readback_found: bool | None = None,
            readback_value: str | None = None) -> str:
    """What the box did: fails (run failed), silent (it finished but the stored value is wrong or
    the record is missing), or passes."""
    if (run_status or "").lower() in FAILED_STATUSES:
        return "fails"
    rb = case.live.readback
    if rb is not None:
        found = bool(readback_found)
        value = readback_value or ""
        if rb.present:
            wrong = not found
        elif rb.correct:
            wrong = not (found and rb.expect in value)
        else:
            wrong = found and rb.expect in value
        if wrong:
            return "silent"
    return "passes"


def live_state(case: Case, *, observed: str, error_text: str = "") -> str:
    """STILL FAILS LIVE, FAILS DIFFERENTLY, NO LONGER FAILS (FSR changed), NOT OBSERVABLE,
    PASSES LIVE or FAILS LIVE (controls).

    A case with a readback (its own, or ``via`` a companion) is judged only by the stored value:
    it is NOT OBSERVABLE only when the case has neither a readback nor a companion.
    """
    if case.kind == "control":
        return "PASSES LIVE" if observed == "passes" else "FAILS LIVE"
    exp = case.live.outcome
    if exp == "fails":
        if observed == "fails":
            if case.live.error is None or case.live.error in error_text:
                return "STILL FAILS LIVE"
            return "FAILS DIFFERENTLY"
        return "NO LONGER FAILS (FSR changed)"
    if exp == "silent":
        if observed == "silent":
            return "STILL FAILS LIVE"
        if observed == "fails":
            return "FAILS DIFFERENTLY"
        return "NO LONGER FAILS (FSR changed)"
    # unobserved: no readback and no failure text, so nothing shows the bug on the box
    return "FAILS DIFFERENTLY" if observed == "fails" else "NOT OBSERVABLE"


def verdict(case: Case, *, fsrpb: str, live: str) -> str:
    if case.kind == "control":
        return "CONTROL OK" if (live == "PASSES LIVE" and fsrpb == "CLEAN") else "CONTROL BROKEN"
    return f"{live} / {fsrpb}"

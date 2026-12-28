"""fsrpb slip-probe: run the slip corpus live on a FortiSOAR box and check every case.

For each case in ``fsr_playbooks/probes/slips/``:

  1. compile the case against the box's own catalog and record fsrpb's findings;
  2. push it into a uniquely named scratch collection with ``fsrpb push --instance``
     (probe pushes pass ``--allow-compile-errors``: a slip is supposed to compile);
  3. run it by name and read the run's failure text, or the stored value a readback
     record holds for a silent case;
  4. compare with the case's metadata and give one verdict:
       STILL FAILS LIVE / CAUGHT     the box fails as recorded and fsrpb flags it
       STILL FAILS LIVE / SLIPS      the box fails as recorded and fsrpb does not flag it
       NO LONGER FAILS (FSR changed) the box no longer fails (the FortiSOAR build moved)
       CONTROL OK / CONTROL BROKEN   a control must pass live and pass fsrpb
     (also FAILS DIFFERENTLY and NOT OBSERVABLE, see fsr_playbooks/probes/corpus.py);
  5. delete what it created: the collection (hard) and the records under the case's prefix.

Step logs must be kept for the failure text to exist. The runner reads the playbook log
config with pyfsr (``system_settings.get_playbook_log_config``, pyfsr >= the release that
added it; older pyfsr is reported as unchecked) and turns on what a probe needs for the
run, then restores it.

Reports: ``<out>/report.json`` and ``<out>/report.md`` (default ``scratch/slip-probes/<UTC>``).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import json
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
PROBE_PREFIX = "FSRPB Probe "


def add_parser(sub) -> None:
    sp = sub.add_parser(
        "slip-probe",
        help="run the slip corpus live on a box: STILL FAILS LIVE / CAUGHT or SLIPS per case",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sp.add_argument("--instance", metavar="NAME",
                    help="pyfsr instance to run on (required unless --list)")
    sp.add_argument("--only", metavar="ID[,ID...]",
                    help="run only these probe ids (e.g. 01,03r,16b)")
    sp.add_argument("--list", action="store_true",
                    help="list the corpus (offline) and exit")
    sp.add_argument("--out", metavar="DIR",
                    help="report directory (default scratch/slip-probes/<UTC stamp>)")
    sp.add_argument("--record", metavar="PATH",
                    help="also write the sanitised live results to PATH (the committed proven_live.json)")
    sp.add_argument("--timeout", type=float, default=60.0,
                    help="seconds to wait for each run (default 60); a run that never appears is recorded as no-run")
    sp.set_defaults(func=cmd_slip_probe)


def _select(cases, only: str | None):
    if not only:
        return cases
    wanted = [w.strip() for w in only.split(",") if w.strip()]
    known = {c.id for c in cases}
    missing = [w for w in wanted if w not in known]
    if missing:
        raise SystemExit(f"unknown probe id(s): {', '.join(missing)}")
    return [c for c in cases if c.id in wanted]


def _list(cases) -> int:
    print(f"{'id':6} {'kind':8} {'fsrpb':18} {'live':22} title")
    for c in cases:
        fs = f"{c.fsrpb.severity}:{c.fsrpb.code or '-'}"
        print(f"{c.id:6} {c.kind:8} {fs[:18]:18} {c.live.outcome:22} {c.title}")
    print(f"{len(cases)} case(s) in {cases[0].path.parent if cases else 'corpus'}")
    return 0


def _log_config(client, report: dict[str, Any]):
    """Make sure step logs are kept for the probe runs. Returns a restore callable."""
    settings = client.system_settings
    if not hasattr(settings, "get_playbook_log_config"):
        report["log_config"] = {"checked": False,
                                "note": "this pyfsr has no get_playbook_log_config; step logs unchecked"}
        return lambda: None
    cfg = settings.get_playbook_log_config()
    before = {"debug": bool(cfg.debug), "failed_runs": bool(cfg.failed_workflow),
              "allow_playbook_override": bool(cfg.allow_pb_to_override)}
    patch: dict[str, bool] = {}
    if not before["allow_playbook_override"]:
        patch["allow_playbook_override"] = True
    if not (before["debug"] or before["failed_runs"]):
        patch["failed_runs"] = True
    if patch:
        settings.set_playbook_log_config(**patch)
    report["log_config"] = {"checked": True, "before": before, "changed_for_probe": patch,
                            "step_logs_kept": True}
    if not patch:
        report["log_config"]["note"] = "step logs were already kept; nothing changed"
    else:
        report["log_config"]["note"] = ("step logs were off; turned on for the probe run and "
                                        "restored afterwards")

    def restore() -> None:
        if not patch:
            return
        settings.set_playbook_log_config(**{k: before[k] for k in patch})
    return restore


def _probe_query(prefix: str) -> dict[str, Any]:
    # `like` without a wildcard is an exact match: the trailing % makes it a prefix match.
    return {"logic": "AND", "filters": [{"field": "name", "operator": "like", "value": f"{prefix}%"}]}


def _records_with_prefix(client, prefix: str) -> list[Any]:
    page = client.records("alerts").query(_probe_query(prefix))
    members = getattr(page, "members", None)
    if members is None:
        members = list(page) if not isinstance(page, dict) else list(page.get("hydra:member") or [])
    return list(members)


def _sweep_records(client, prefix: str) -> int:
    before = len(_records_with_prefix(client, prefix))
    if before:
        client.records("alerts").delete_by_query(_probe_query(prefix), hard=True)
    return before


def _find_collection(client, name: str):
    for coll in client.workflow_collections.list():
        if getattr(coll, "name", None) == name:
            return coll
    return None


_REDACT = (
    (re.compile(r"https?://\S+"), "<box-url>"),
    (re.compile(r"/(?:Users|home)/[^\s'\"]+"), "<path>"),
)


def _redact(text: str) -> str:
    for pattern, repl in _REDACT:
        text = pattern.sub(repl, text)
    return text


def _push(instance: str, text: str) -> tuple[int, str]:
    from cli import (
        build_parser,  # the fsrpb CLI; tooling/ is on sys.path when run through fsrpb
    )
    with tempfile.TemporaryDirectory(prefix="slip-probe-") as tmp:
        path = Path(tmp) / "case.yaml"
        path.write_text(text)
        argv = ["push", str(path), "--instance", instance, "--allow-compile-errors"]
        out = io.StringIO()
        args = build_parser().parse_args(argv)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = args.func(args)
    return rc, out.getvalue()


def _steps(result) -> list[dict[str, Any]]:
    steps = []
    for s in getattr(result, "steps", None) or []:
        steps.append({"name": getattr(s, "name", None), "status": getattr(s, "status", None),
                      "result": getattr(s, "result_preview", None)})
    return steps


_T0: dict[str, float] = {}


def _stage(case, what: str) -> None:
    """Print the stage with the seconds the previous stage of this case took."""
    now = time.monotonic()
    prev = _T0.get(case.id)
    took = f" (+{now - prev:.1f}s)" if prev is not None else ""
    _T0[case.id] = now
    print(f"  {case.id}: {what}{took}", file=sys.stderr, flush=True)


def _run_case(client, case, instance: str, timeout: float) -> dict[str, Any]:
    from fsr_playbooks.probes import (
        case_text,
        finding_matches,
        fsrpb_items,
        fsrpb_state,
        live_state,
        observe,
        verdict,
    )
    from fsr_playbooks.warmup import box_catalog

    run_tag = uuid.uuid4().hex[:8]
    name = f"FSRPB Probe {case.id} {run_tag}"
    prefix = f"{PROBE_PREFIX}{case.id} "
    text = case_text(case, collection=name)
    row: dict[str, Any] = {
        "id": case.id, "title": case.title, "kind": case.kind, "bug_class": case.bug_class,
        "proven_on": case.proven_on, "collection": name,
        "expect": {"fsrpb": {"severity": case.fsrpb.severity, "code": case.fsrpb.code,
                             "needle": case.fsrpb.needle, "catalog": case.fsrpb.catalog},
                   "live": {"outcome": case.live.outcome, "error": case.live.error,
                            "readback": None if case.live.readback is None else {
                                "record": case.live.readback.record, "field": case.live.readback.field,
                                "expect": case.live.readback.expect or "absent"}}},
    }
    _stage(case, "sweep")
    row["swept_before"] = _sweep_records(client, prefix)
    _stage(case, "catalog")
    db = box_catalog(client, playbook=text)
    items = fsrpb_items(text, db)
    row["fsrpb_findings"] = [{"code": c, "severity": s, "message": m[:400]} for c, s, m in items]
    row["fsrpb_metadata_match"] = finding_matches(case, items)

    _stage(case, "push")
    push_rc, push_out = _push(instance, text)
    row["push_rc"] = push_rc
    row["push_log"] = _redact(push_out.strip())[-1200:]
    row["fsrpb"] = fsrpb_state(case, items, push_refused=push_rc != 0)
    if push_rc != 0:
        row.update({"live": "PUSH REFUSED", "observed": None,
                    "verdict": f"PUSH REFUSED / {row['fsrpb']}"})
        _cleanup(client, case, prefix, name, row)
        return row

    _stage(case, "run")
    started = time.time()
    import concurrent.futures as cf
    pool = cf.ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(client.playbooks.run_and_wait, name, collection=name, timeout=timeout, poll_interval=2)
    try:
        # run_and_wait's own timeout is not reliable on every box; this is the hard limit.
        result = fut.result(timeout=timeout + 30)
        pool.shutdown(wait=False)
    except (TimeoutError, cf.TimeoutError) as exc:
        pool.shutdown(wait=False, cancel_futures=True)
        # The trigger was accepted but no run record ever appeared (or it never finished).
        # That is a finding, not a probe error: it is recorded as a failure with its own text.
        result = None
        run_status = "no-run"
        error_text = f"NO RUN RECORDED within {timeout + 30:g}s ({exc or 'run did not finish'})"[:800]
        row.update({"run_status": run_status, "run_seconds": round(time.time() - started, 1),
                    "failing_step": None, "error_text": error_text, "steps": []})
    else:
        run_status = getattr(result, "status", None)
        failure = getattr(result, "failure", None)
        error_text = (getattr(failure, "error_message", None) or "") if failure is not None else ""
        if not error_text:
            error_text = "; ".join(str(s.get("result") or "") for s in _steps(result) if s.get("result"))
        row.update({"run_status": run_status, "run_seconds": round(time.time() - started, 1),
                    "failing_step": getattr(failure, "failing_step", None) if failure is not None else None,
                    "error_text": error_text[:800], "steps": _steps(result)})

    found = value = None
    if case.live.readback is not None:
        rb = case.live.readback
        matching = _readback_rows(client, prefix, rb.record)
        found = bool(matching)
        value = str(getattr(matching[0], rb.field, "") or "") if matching else ""
        row["readback"] = {"record": rb.record, "field": rb.field, "found": found, "value": value}
    _stage(case, "observe")
    observed = observe(case, run_status=run_status, readback_found=found, readback_value=value)
    live = live_state(case, observed=observed, error_text=error_text)
    row.update({"observed": observed, "live": live, "verdict": verdict(case, fsrpb=row["fsrpb"], live=live)})
    _cleanup(client, case, prefix, name, row)
    return row


def _readback_rows(client, prefix: str, record_name: str) -> list[Any]:
    rows = _records_with_prefix(client, prefix)
    return [r for r in rows if str(getattr(r, "name", "") or "").startswith(record_name)]


def _judge_via(rows: list[dict[str, Any]], cases: dict[str, Any]) -> None:
    """A case with ``live.via`` has no readback of its own: the companion probe's run is the
    evidence (same bug, same playbook shape, readback written). Copy its observation."""
    from fsr_playbooks.probes import live_state, verdict

    by_id = {r["id"]: r for r in rows}
    for row in rows:
        case = cases[row["id"]]
        if case.live.via is None:
            continue
        comp = by_id.get(case.live.via)
        if comp is None:
            row["note"] = f"companion {case.live.via} was not run; no live verdict"
            continue
        observed = comp.get("observed") or "passes"
        live = live_state(case, observed=observed, error_text=comp.get("error_text") or "")
        row.update({"observed": observed, "live": live,
                    "readback": comp.get("readback"),
                    "verdict": verdict(case, fsrpb=row["fsrpb"], live=live),
                    "via": case.live.via})


def _cleanup(client, case, prefix: str, name: str, row: dict[str, Any]) -> None:
    _stage(case, "cleanup")
    coll = _find_collection(client, name)
    coll_deleted = False
    if coll is not None:
        client.workflow_collections.delete(coll.uuid, hard=True)
        coll_deleted = True
    removed = _sweep_records(client, prefix)
    row["cleanup"] = {"collection_deleted": coll_deleted, "records_deleted": removed}


def _markdown(report: dict[str, Any]) -> str:
    lines = [f"# fsrpb slip probes: {report['instance']}", ""]
    lines.append(f"- FortiSOAR build: {report.get('fsr_version') or 'unknown'}")
    lc = report.get("log_config", {})
    lines.append(f"- Step logs: {lc.get('note', 'unchecked')}")
    lines.append(f"- Started {report['started']}, finished {report['finished']}")
    lines.append("")
    lines.append("| id | kind | verdict | live | fsrpb | error or readback |")
    lines.append("|---|---|---|---|---|---|")
    for r in report["cases"]:
        detail = (r.get("error_text") or "")[:90]
        if r.get("readback"):
            rb = r["readback"]
            detail = f"{rb['field']}={rb['value']!r}" if rb.get("found") else "record absent"
        lines.append(f"| {r['id']} | {r['kind']} | {r.get('verdict')} | {r.get('live')} | "
                     f"{r.get('fsrpb')} | {detail.replace('|', '/')} |")
    lines.append("")
    counts: dict[str, int] = {}
    for r in report["cases"]:
        counts[r.get("verdict", "?")] = counts.get(r.get("verdict", "?"), 0) + 1
    lines.append("Verdict counts: " + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    return "\n".join(lines) + "\n"


def _write_record(report: dict[str, Any], path: Path) -> None:
    """The committed summary of live results: verdicts and the measured error or readback. No hosts,
    no push output, no run ids."""
    rows = []
    for r in report["cases"]:
        rb = r.get("readback") or None
        rows.append({
            "id": r["id"], "kind": r["kind"], "bug_class": r["bug_class"], "proven_on": r.get("proven_on"),
            "verdict": r.get("verdict"), "live": r.get("live"), "observed": r.get("observed"),
            "run_status": r.get("run_status"), "error_text": (r.get("error_text") or "")[:300],
            "readback": None if rb is None else {"field": rb["field"], "found": rb["found"],
                                                 "value": (rb.get("value") or "")[:200]},
            "via": r.get("via"),
            "fsrpb": r.get("fsrpb"),
            "fsrpb_codes": sorted({f["code"] for f in r.get("fsrpb_findings", []) if f["severity"] == "error"}),
            "fsrpb_findings": [{"code": f["code"], "severity": f["severity"], "message": f["message"][:200]}
                               for f in r.get("fsrpb_findings", [])],
        })
    doc = {"fsr_version": report.get("fsr_version"), "run_date": report.get("started", "")[:8],
           "cases": rows}
    path.write_text(json.dumps(doc, indent=2) + "\n")


def cmd_slip_probe(args: argparse.Namespace) -> int:
    from fsr_playbooks.probes import load_cases
    cases = load_cases()
    if args.list:
        return _list(_select(cases, args.only))
    if not args.instance:
        print("slip-probe needs --instance <name> (or --list for the corpus)", file=sys.stderr)
        return 2
    chosen = _select(cases, args.only)
    # a case judged through a companion (live.via) needs the companion's run as its evidence
    chosen_ids = {c.id for c in chosen}
    by_id = {c.id: c for c in cases}
    for c in list(chosen):
        if c.live.via and c.live.via not in chosen_ids:
            chosen.append(by_id[c.live.via])
            chosen_ids.add(c.live.via)
    from pyfsr.instances import InstanceRegistry
    client = InstanceRegistry.load().client(args.instance)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = Path(args.out) if args.out else REPO / "scratch" / "slip-probes" / stamp
    out.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"instance": args.instance, "started": stamp, "cases": []}
    try:
        report["fsr_version"] = client.system.version().version
    except Exception:  # noqa: BLE001 - the version is context, not a gate
        report["fsr_version"] = None
    restore = _log_config(client, report)
    try:
        for case in chosen:
            row = _run_case(client, case, args.instance, args.timeout)
            report["cases"].append(row)
            print(f"{case.id:6} {row.get('verdict')}", flush=True)
    finally:
        restore()
    _judge_via(report["cases"], by_id)
    report["finished"] = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    (out / "report.json").write_text(json.dumps(report, indent=2, default=str))
    (out / "report.md").write_text(_markdown(report))
    if args.record:
        _write_record(report, Path(args.record))
    print(f"report: {out / 'report.md'}")
    bad = [r for r in report["cases"] if "BROKEN" in (r.get("verdict") or "")]
    return 1 if bad else 0

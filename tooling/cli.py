"""fsrpb CLI -- thin dispatcher over the compiler library.

Subcommands:
  refresh      -- re-run probes and rebuild the reference store JSON
  compile      -- YAML playbook -> FSR WorkflowCollection JSON
  validate     -- YAML playbook -> structured errors (no JSON output)
  decompile    -- FSR JSON -> simplified YAML
  roundtrip    -- FSR JSON -> IR -> FSR JSON, semantic diff
  explain      -- describe a connector / step / module from the store
"""
from __future__ import annotations

import argparse
import copy
import difflib
import json
import os
import re
import sys
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # annotation-only: keeps CLI startup free of compiler imports
    from fsr_playbooks.compiler.pipeline import CompileResult

# Local sibling modules (recover.py, picklists.py, …) and the legacy `tooling/`
# layout live alongside this file, not in an installed package. Put this dir on
# sys.path so deferred `from recover import …` / `from probes import …` resolve
# no matter how the CLI was launched: `python cli.py`, `python -m python.cli`,
# or the installed `fsrpb` console script (which runs from an arbitrary cwd).
_CLI_DIR = os.path.dirname(os.path.abspath(__file__))
if _CLI_DIR not in sys.path:
    sys.path.insert(0, _CLI_DIR)

# Repo root on path so `fsr_playbooks.*` resolves when cli.py is run as a script.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    from urllib3.exceptions import InsecureRequestWarning
    warnings.simplefilter("ignore", InsecureRequestWarning)
except Exception:
    pass

# Honor the same DB resolution as the rest of the codebase: $FSRPB_DB wins,
# then the dev cache `data/fsr_reference.db`, then the packaged slim catalog.
# Without this, the CLI ignored $FSRPB_DB and always opened the dev cache, so
# the tooling gate couldn't point it at the committed test fixture.
from fsr_playbooks._db import default_db_path  # noqa: E402
from fsr_playbooks.compiler.wire import as_record_list  # noqa: E402

DEFAULT_DB = default_db_path()


def _print_errors(errors) -> None:
    for e in errors:
        line = f"[{e.code.value}] {e.path}: {e.message}"
        if e.suggestion:
            line += f"\n    -> {e.suggestion}"
        print(line, file=sys.stderr)


def cmd_refresh(args: argparse.Namespace) -> int:
    if getattr(args, "conditional_refetch", False):
        os.environ["FSR_CONDITIONAL_REFETCH"] = "1"
    from store.export import build_reference_json
    out = build_reference_json()
    print(f"reference json: {out}")
    return 0


def _box_db(client, playbook: str | None = None) -> Path:
    """The per-box reference catalog for ``client``, warmed when missing or stale.

    With ``playbook`` only what that playbook uses is warmed (its connectors,
    modules and picklists); without it, everything. Stale = another box's stamp,
    moved module/field totals, or a changed set of connector configs. Compiling
    against it resolves `config:` names and `on_remote:` agents to the ids THIS
    box uses.
    """
    from fsr_playbooks.warmup import box_catalog
    path = box_catalog(client, playbook=playbook)
    print(f"catalog: {path}", file=sys.stderr)
    return path


def cmd_warm(args: argparse.Namespace) -> int:
    """Warm a box's catalog: what a playbook uses, everything stale, or everything now (--full)."""
    import time as _time

    from probes import _env  # type: ignore

    from fsr_playbooks.warmup import box_catalog
    client = _instance_client(args.instance) if args.instance else _env.get_client()
    playbook = Path(args.playbook).read_text() if args.playbook else None
    t = _time.perf_counter()
    path = box_catalog(client, playbook=playbook, full=args.full)
    level = "full" if args.full else ("playbook" if playbook else "stale sections")
    print(f"catalog: {path} ({level}, {_time.perf_counter() - t:.1f}s)")
    return 0


def _instance_client(name: str):
    from pyfsr.instances import InstanceRegistry  # type: ignore
    return InstanceRegistry.load().client(name)


def cmd_compile(args: argparse.Namespace) -> int:
    from fsr_playbooks.compiler import compile_yaml
    from fsr_playbooks.compiler.errors import ErrorCode
    text = Path(args.input).read_text()
    lax_codes = None
    if getattr(args, "lax", False):
        lax_codes = {ErrorCode.UNKNOWN_PARAM, ErrorCode.UNKNOWN_CONNECTOR,
                     ErrorCode.UNKNOWN_OPERATION}
    db = Path(args.db)
    if getattr(args, "instance", None):
        db = _box_db(_instance_client(args.instance), text)
    result = compile_yaml(text, db, lax_codes=lax_codes)
    if not result.ok:
        _print_errors(result.errors)
        return 1
    # Warnings used to vanish here: CompileResult.ok only means "no
    # *errors*" -- the findings list still carries severity=warning
    # diagnostics the author never got to see. Print them on success so
    # compile output is the complete health picture (two live-caught
    # playbook defects shipped to a staged box while their compiler
    # findings sat unread in this silent list).
    warns = [e for e in result.errors
             if getattr(e, "severity", "") == "warning"]
    if warns:
        print(f"compiled with {len(warns)} warning(s):", file=sys.stderr)
        _print_errors(warns)
    out = Path(args.output)
    out.write_text(json.dumps(result.fsr_json, indent=2))
    print(f"wrote {out}", file=sys.stderr)
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    """Render-path validator: simulate a playbook offline and report
    diagnostics (unreachable refs, missing keys, required-empty
    fields, …). See RENDER_PATH_VALIDATOR_PLAN.md.
    """
    text = Path(args.input).read_text()

    # Run through the parser so simplified-IR niceties (vars: →
    # arg_list:, name → id, top-level conditions/options hoisted into
    # arguments) match what the simulator expects. The parser
    # requires a `collection:` field -- synthesize one if absent so
    # users can analyze a playbooks-only file too.
    import yaml as _yaml
    raw = _yaml.safe_load(text) or {}
    if "collection" not in raw:
        raw = {"collection": "_analyze", **raw}
    from fsr_playbooks.compiler.parser import parse_yaml
    coll, errs = parse_yaml(_yaml.safe_dump(raw, sort_keys=False))
    if coll is None:
        for e in errs:
            print(f"  ✗ [parse/{e.code.value}] {e.message}", file=sys.stderr)
        return 1
    # Reserialize the parsed IR as YAML the simulator accepts. Each
    # parsed step is a dataclass -- convert via its .to_dict() (or
    # asdict if it's a plain dataclass).
    from dataclasses import asdict
    canonical_doc = {
        "playbooks": [
            {
                "name": pb.name,
                "steps": [
                    {k: v for k, v in asdict(s).items()
                     if v is not None and v != {}}
                    for s in pb.steps
                ],
            }
            for pb in coll.playbooks
        ],
    }
    text = _yaml.safe_dump(canonical_doc, sort_keys=False)

    branch_choices = json.loads(args.branch_choices) if args.branch_choices else None
    manual_choices = json.loads(args.manual_choices) if args.manual_choices else None
    trigger_input = json.loads(args.trigger_input) if args.trigger_input else None

    # The MCP tool is the canonical entry point; reuse it so CLI and
    # MCP behavior never drift.
    import fsr_playbooks.mcp_server as _mcp
    result = _mcp.analyze_playbook(
        yaml_text=text,
        playbook=args.playbook,
        input=trigger_input,
        branch_choices=branch_choices,
        manual_choices=manual_choices,
        execute_safe_ops=args.execute_safe_ops,
    )

    if args.json:
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("ok") else 1

    # Human-readable summary. Group by step in declaration order so
    # the user reads diagnostics top-down with their playbook.
    diags = result.get("diagnostics") or []
    if not diags:
        print(f"✓ {result.get('playbook', '?')}: no diagnostics "
              f"({result.get('steps_executed', 0)} steps simulated)",
              file=sys.stderr)
        return 0

    by_step: dict[str, list[dict]] = {}
    order: list[str] = []
    for d in diags:
        sid = d.get("step_id", "")
        if sid not in by_step:
            order.append(sid)
            by_step[sid] = []
        by_step[sid].append(d)

    SEV_GLYPH = {"error": "✗", "warning": "!", "info": "·"}
    for sid in order:
        print(f"\nstep: {sid}", file=sys.stderr)
        for d in by_step[sid]:
            glyph = SEV_GLYPH.get(d["severity"], "?")
            print(f"  {glyph} [{d['severity']}/{d['kind']}] {d['message']}",
                  file=sys.stderr)
            if d.get("location"):
                print(f"    at {d['location']}", file=sys.stderr)
            if d.get("suggestion"):
                print(f"    → {d['suggestion']}", file=sys.stderr)

    print(f"\n{result['error_count']} error(s), "
          f"{result['warning_count']} warning(s) across "
          f"{result.get('steps_executed', 0)} step(s)", file=sys.stderr)
    return 0 if result.get("ok") else 1


def cmd_dump_step_params(args: argparse.Namespace) -> int:
    """Audit known params per step type -- writes one Markdown file
    per step type combining resolver allowlists + corpus observations
    + flagged gaps.
    """
    from fsr_playbooks.compiler.step_param_audit import write_audit_dir
    out_dir = Path(args.out)
    db_path = Path(args.db)
    if not db_path.exists():
        print(f"reference DB not found: {db_path}", file=sys.stderr)
        return 1
    written = write_audit_dir(out_dir, db_path)
    print(f"wrote {len(written)} step-type audits to {out_dir}/",
          file=sys.stderr)
    print(f"  index: {out_dir / 'INDEX.md'}", file=sys.stderr)
    return 0


def cmd_audit_shapes(args: argparse.Namespace) -> int:
    """Diff resolver whitelists against the live playbook_steps corpus
    and audit ManualInput inputVariables tuples against
    _INPUT_FIELD_KINDS. Writes corpus_audit.md/.json under --out.
    """
    from probes.probe_corpus_audit import run
    db_path = Path(args.db)
    if not db_path.exists():
        print(f"reference DB not found: {db_path}", file=sys.stderr)
        return 1
    result = run(db_path, Path(args.out), only_type=args.type)
    sr = result["step_report"]
    fr = result["field_report"]
    drift = sum(1 for e in sr.values() if e.get("unexpected_keys"))
    uncovered = len(fr["uncovered_tuples"])
    print(f"audit-shapes: {len(sr)} step types · "
          f"{drift} with unexpected keys · "
          f"{uncovered} uncovered MI field tuples",
          file=sys.stderr)
    print(f"report: {result['out_dir']}/corpus_audit.md", file=sys.stderr)
    return 0


def cmd_purge(args: argparse.Namespace) -> int:
    """Hard-delete one or more playbooks (workflows) by name or UUID.

    Targets the workflow record only -- never the parent collection
    (which may hold unrelated playbooks) and never individual
    workflow_step rows (cascade is FSR's responsibility, not ours).
    """
    from probes import _env  # type: ignore

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()

    # Resolve every target to one or more workflow UUIDs
    to_delete: list[tuple[str, str]] = []  # (display_name, uuid)
    for ident in args.target:
        if _is_uuid(ident):
            r = client.session.get(
                client.base_url + f"/api/3/workflows/{ident}",
                verify=client.verify_ssl,
            )
            if r.status_code == 200:
                w = r.json()
                to_delete.append((w.get("name") or ident, ident))
            else:
                print(f"{ident}: not found", file=sys.stderr)
            continue
        r = client.session.get(
            client.base_url + "/api/3/workflows",
            params={"name": ident, "$limit": 50}, verify=client.verify_ssl,
        )
        members = r.json().get("hydra:member", []) if r.status_code == 200 else []
        exact = [m for m in members if m.get("name") == ident] or members
        if not exact:
            print(f"{ident}: not found", file=sys.stderr)
            continue
        for m in exact:
            to_delete.append((m.get("name") or ident, m["uuid"]))

    if not to_delete:
        return 1

    if args.dry_run:
        for name, uuid in to_delete:
            print(f"would purge: {name}  uuid={uuid}")
        return 0

    uuids = [u for _, u in to_delete]
    r = client.session.delete(
        client.base_url + "/api/3/delete/workflows?$hardDelete=true",
        json={"ids": uuids}, verify=client.verify_ssl,
    )
    if r.status_code >= 400 and r.status_code != 207:
        print(f"delete failed: HTTP {r.status_code}\n{r.text[:400]}",
              file=sys.stderr)
        return 1
    # 207 = multi-status; report any per-id failures from the body
    failures = []
    if r.status_code == 207:
        body = r.json() if r.text else {}
        failures = body.get("failure") or []
    for name, uuid in to_delete:
        print(f"purged: {name}  uuid={uuid}")
    for f in failures:
        print(f"  WARN per-id failure: {f}", file=sys.stderr)
    return 0


def _resolve_or_create_collection(client, name: str) -> tuple[str | None, str]:
    """Find the target collection by name; create a minimal one if missing.

    Returns (uuid, status) where status is "found" | "created" | "ambiguous"
    | "error:<msg>". The status is for the caller's reporting; uuid is None
    on any non-resolved case.

    Used by per-playbook push to anchor each workflow to its target
    collection's actual server uuid. Auto-create is the only way the
    studio's default bucket ("00 - FSR Studio") can come into existence
    on a fresh FSR; refusing to create here would force users to
    pre-provision the collection via the FSR UI.
    """
    try:
        r = client.session.get(
            f"{client.base_url}/api/3/workflow_collections",
            params={"name": name, "$limit": 5},
            verify=client.verify_ssl, timeout=20,
        )
    except Exception as e:  # noqa: BLE001
        return None, f"error:GET raised {e!r}"
    if r.status_code != 200:
        return None, f"error:GET HTTP {r.status_code} {r.text[:200]}"
    members = (r.json() or {}).get("hydra:member", []) or []
    # Filter for exact name match (API Platform's ?name= is a substring
    # search on some configs).
    exact = [m for m in members if m.get("name") == name]
    if len(exact) > 1:
        return None, f"ambiguous:{len(exact)} collections named {name!r}"
    if len(exact) == 1:
        return exact[0].get("uuid"), "found"
    # Not found -- create. Minimal body; FSR fills in the rest.
    try:
        cr = client.session.post(
            f"{client.base_url}/api/3/workflow_collections",
            json={"name": name, "description": "Auto-created by fsrpb"},
            verify=client.verify_ssl, timeout=30,
        )
    except Exception as e:  # noqa: BLE001
        return None, f"error:POST raised {e!r}"
    if cr.status_code not in (200, 201):
        return None, f"error:POST HTTP {cr.status_code} {cr.text[:200]}"
    return (cr.json() or {}).get("uuid"), "created"


def _cmd_push_per_playbook(args, coll_entity: dict, client) -> int:
    """Per-playbook push: each YAML playbook becomes an individual
    workflow upsert against a named target collection. Siblings under
    that collection are NEVER touched.

    Algorithm per workflow:
      1. Resolve target collection by name (auto-create if absent).
      2. Rewrite the workflow's parent `collection` IRI to point at the
         resolved target.
      3. Pre-check the deterministic uuid against the recycle bin via
         GET ?$showDeleted=true. If found (live or recycled), single-uuid
         hard-delete via DELETE /api/3/workflows/{uuid}?$hardDelete=true.
         Scope is one uuid by URL -- impossible to leak.
      4. POST /api/3/workflows with the fresh body.

    Each workflow is independent; one failure doesn't abort the rest.
    Returns 0 if every workflow succeeded; 4 otherwise.
    """
    target_name = coll_entity.get("name") or ""
    if not target_name:
        print("per-playbook push: target collection name is empty", file=sys.stderr)
        return 2
    target_uuid, status = _resolve_or_create_collection(client, target_name)
    if target_uuid is None:
        print(f"per-playbook push: {status}", file=sys.stderr)
        return 2
    print(
        f"target collection {target_name!r} ({status}): {target_uuid}",
        file=sys.stderr,
    )
    target_iri = f"/api/3/workflow_collections/{target_uuid}"

    workflows = coll_entity.get("workflows") or []
    successes: list[tuple[str, str]] = []
    failures: list[tuple[str, str]] = []
    for wf in workflows:
        wf_uuid = wf.get("uuid")
        wf_name = wf.get("name") or "<unnamed>"
        if not wf_uuid:
            failures.append((wf_name, "no uuid on emitted workflow"))
            continue
        # Re-anchor to the resolved target collection.
        wf["collection"] = target_iri
        # Strip @id (FSR rejects on POST/PUT) -- emitter sets it for some shapes.
        wf_body = {k: v for k, v in wf.items() if not k.startswith("@")}

        # Pre-check via plain GET with $showDeleted=true -- one HTTP per
        # workflow, scope is the single uuid in the URL.
        try:
            pr = client.session.get(
                f"{client.base_url}/api/3/workflows/{wf_uuid}?$showDeleted=true",
                verify=client.verify_ssl, timeout=20,
            )
        except Exception as e:  # noqa: BLE001
            failures.append((wf_name, f"precheck raised {e!r}"))
            continue
        existed = pr.status_code == 200

        if existed:
            # Per-uuid hard-delete via CRUD endpoint (URL-scoped). Cascade
            # removes child steps/routes that belong to this workflow.
            # Foreign workflows in the same collection are untouched
            # because we never operate at the collection level here.
            try:
                dr = client.session.delete(
                    f"{client.base_url}/api/3/workflows/{wf_uuid}?$hardDelete=true",
                    verify=client.verify_ssl, timeout=30,
                )
            except Exception as e:  # noqa: BLE001
                failures.append((wf_name, f"hardDelete raised {e!r}"))
                continue
            if dr.status_code not in (200, 204):
                failures.append((
                    wf_name,
                    f"hardDelete HTTP {dr.status_code} {dr.text[:200]}",
                ))
                continue

        # POST the workflow.
        try:
            cr = client.session.post(
                f"{client.base_url}/api/3/workflows",
                json=wf_body, verify=client.verify_ssl, timeout=60,
            )
        except Exception as e:  # noqa: BLE001
            failures.append((wf_name, f"POST raised {e!r}"))
            continue
        if cr.status_code not in (200, 201):
            failures.append((
                wf_name,
                f"POST HTTP {cr.status_code} {cr.text[:300]}",
            ))
            continue
        successes.append((wf_name, wf_uuid))

    # Report.
    for name, uuid in successes:
        print(
            f"  ✓ {name}: {client.base_url}/playbooks/{uuid}",
            file=sys.stderr,
        )
    for name, err in failures:
        print(f"  ✗ {name}: {err}", file=sys.stderr)
    print(
        f"per-playbook push: {len(successes)} ok, {len(failures)} failed "
        f"(target={target_name!r})",
        file=sys.stderr,
    )
    return 0 if not failures else 4


def _collect_connectors(ir) -> list[str]:
    """Extract unique connector names from the compiled IR."""
    names: set[str] = set()
    if ir is None:
        return []
    for pb in ir.playbooks:
        for s in pb.steps:
            if (s.type or "").lower() == "connector":
                conn = (s.arguments or {}).get("connector")
                if isinstance(conn, str) and conn.strip():
                    names.add(conn.strip())
    return sorted(names)


def _connector_preflight(ir, client) -> None:
    """Warn about connectors used by the playbook that aren't installed.

    Queries the live box via ``check_connector_installed`` for each unique
    connector name extracted from the IR. Missing connectors produce a
    warning (push proceeds) so the user can install them after pushing.
    """
    from recipes.prechecks import check_connector_installed  # type: ignore

    connectors = _collect_connectors(ir)
    if not connectors:
        return
    missing: list[tuple[str, list[str]]] = []
    for name in connectors:
        result = check_connector_installed(client, name)
        if not result.ok and result.code == "connector_not_installed":
            missing.append((name, result.suggestions))
    if missing:
        print(
            f"⚠  {len(missing)} connector(s) not installed on this FSR:",
            file=sys.stderr,
        )
        for name, suggestions in missing:
            msg = f"   • {name}"
            if suggestions:
                msg += f"  (did you mean: {', '.join(suggestions[:3])}?)"
            print(msg, file=sys.stderr)
        print(
            "   Install via Content Hub or `fsrpb install-connector <name>`. "
            "Push proceeds; the playbook will fail at runtime until installed.",
            file=sys.stderr,
        )


_PUSH_CONFIG_PLACEHOLDER = "REPLACE_WITH_CONFIG_UUID"


def _push_input_text(raw: str, db: Path) -> str:
    """Accept native compiled exports, not just authored YAML.

    Feeding ``fsrpb push`` the compiled ``workflow_collections`` export the
    platform (or ``fsrpb pull`` / ``generate-recipe``) produces used to die
    with ``[missing_field] playbooks: at least one playbook is required`` --
    a misleading refusal for a file the same toolchain emitted. Detect that
    JSON shape and decompile it first (the same roundtrip ``fsrpb decompile``
    performs), then compile as usual.
    """
    if not raw.lstrip().startswith("{"):
        return raw
    try:
        src = json.loads(raw)
    except ValueError:
        return raw
    if isinstance(src, dict) and src.get("type") == "workflow_collections" and "data" in src:
        from fsr_playbooks.compiler.decompiler import decompile_to_yaml

        print(
            "input is a compiled workflow_collections export -- "
            "decompiling to YAML for push",
            file=sys.stderr,
        )
        return decompile_to_yaml(src, db)
    return raw


def _unknown_connectors_in(errors) -> list[str]:
    """Connector names behind unknown_connector / unknown_operation errors."""
    from fsr_playbooks.compiler.errors import ErrorCode

    names: list[str] = []
    for e in errors:
        if e.code == ErrorCode.UNKNOWN_CONNECTOR:
            m = re.search(r"unknown connector: '([^']+)'", e.message)
        elif e.code == ErrorCode.UNKNOWN_OPERATION:
            m = re.search(r"on connector '([^']+)'", e.message)
        else:
            continue
        if m and m.group(1) not in names:
            names.append(m.group(1))
    return names


def _autowarm_and_recompile(text: str, args: argparse.Namespace,
                            result: CompileResult) -> CompileResult:
    """Recover a compile blocked by catalog-blindness: warm, then re-compile.

    The reference catalog is warmed from ONE instance. Pointing FSR_BASE_URL
    at another used to block every push with unknown_connector /
    unknown_operation verdicts the foreign catalog cannot actually support --
    seen live: an operation that EXISTS on the target was refused because the
    catalog predated the connector's install. Warm exactly the referenced
    connectors from the configured target (seconds each, never a full
    refresh), then retry the compile loop until no new unknowns surface.

    Only when warming is impossible (no live config / warm error) do the two
    verdict classes demote to warnings -- and only if the catalog's
    provenance actually differs from the configured target: after a
    successful warm, absence in the catalog IS evidence of a typo and stays
    fatal. Demotion re-compiles with ``lax_codes`` so the pipeline still
    emits its JSON (mutating severities on an already-blocked result cannot
    help -- a blocked compile ships no ``fsr_json`` to push).
    """
    from fsr_playbooks.compiler import compile_yaml
    from fsr_playbooks.compiler.errors import ErrorCode

    if not _unknown_connectors_in(result.errors):
        return result

    from probes import _env  # type: ignore

    db = Path(args.db)
    if _env.get_config().is_live():
        try:
            import sqlite3

            from provision_connector import (
                SOURCE_LIVE,
                load_from_instance,
                write_connector,
            )

            warmed: list[str] = []
            for _ in range(3):
                pending = [n for n in _unknown_connectors_in(result.errors) if n not in warmed]
                if not pending:
                    break
                conn = sqlite3.connect(db)
                try:
                    for name in pending:
                        info = load_from_instance(name)
                        row = write_connector(conn, info, SOURCE_LIVE, None)
                        warmed.append(row["connector"])
                        print(
                            f"auto-warmed {row['connector']} v{row['version']} from the "
                            f"configured target ({row['operations']} operations) -- the "
                            f"catalog could not validate it",
                            file=sys.stderr,
                        )
                finally:
                    conn.close()
                result = compile_yaml(text, db)
            if result.ok and warmed:
                # Connector ops now match the target, but the rest of the
                # catalog (picklists, module defs) may still be from another
                # appliance -- the primary provenance stamp intentionally
                # stays "mismatched" until a full warm aligns it. Say so once,
                # instead of letting the next compile re-warn mysteriously.
                try:
                    from provision_connector import _instance_mismatch_warning

                    conn = sqlite3.connect(db)
                    try:
                        residual = _instance_mismatch_warning(conn)
                    finally:
                        conn.close()
                    if residual:
                        print(
                            "note: connector ops warmed from the target, but the "
                            "catalog's picklists/module defs still carry provenance "
                            "from another instance -- run a full warmup to align",
                            file=sys.stderr,
                        )
                except Exception:  # noqa: BLE001 -- advisory only
                    pass
            return result
        except Exception as e:  # noqa: BLE001
            print(f"auto-warm failed ({e!r}); falling back to catalog as-warmed", file=sys.stderr)

    # Warming impossible: a foreign catalog still cannot assert unknown-ness.
    try:
        import sqlite3

        from provision_connector import _instance_mismatch_warning

        conn = sqlite3.connect(db)
        try:
            mismatch = _instance_mismatch_warning(conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 -- advisory only
        mismatch = None
    if mismatch:
        print(
            "catalog provenance differs from the configured target AND auto-warming "
            "was unavailable -- demoting unknown_connector / unknown_operation to "
            "warnings (absence in a foreign catalog is not evidence)",
            file=sys.stderr,
        )
        return compile_yaml(
            text, db,
            lax_codes={ErrorCode.UNKNOWN_CONNECTOR, ErrorCode.UNKNOWN_OPERATION},
        )
    return result


def _placeholder_step_holders(coll_entity: dict) -> list[str]:
    """Steps still carrying the generated config-UUID placeholder."""
    hits: list[str] = []
    for wf in coll_entity.get("workflows") or []:
        for st in wf.get("steps") or []:
            if isinstance(st, dict) and _PUSH_CONFIG_PLACEHOLDER in json.dumps(st):
                hits.append(f"{wf.get('name')} -> {st.get('name')}")
    return hits


def _ensure_workflows_active(coll_entity: dict, args: argparse.Namespace) -> None:
    """push delivers runnable state: workflows arrive isActive, not drafts.

    Recipes are generated inactive (they are samples until pointed at a
    real appliance), and an inactive push used to produce a deploy that
    LOOKS complete -- until the first run fails with
    ``CS-WF-1: referenced playbook non-existent or Inactive`` (seen live:
    every workflow of a freshly pushed ingest trio needed manual
    activation). Push is a deploy verb: it activates what it writes.
    ``--no-activate`` preserves the as-authored state.
    """
    if getattr(args, "no_activate", False):
        return
    inactive = [w.get("name") for w in coll_entity.get("workflows") or [] if not w.get("isActive")]
    for w in coll_entity.get("workflows") or []:
        w["isActive"] = True
    if inactive:
        print(
            f"activating {len(inactive)} workflow(s) that arrived inactive: "
            f"{', '.join(inactive)} (push --no-activate to leave them as-authored)",
            file=sys.stderr,
        )


def _settings_drift_guard(args: argparse.Namespace, coll_ir, client) -> int | None:
    """None to proceed; an exit code when the push must stop (refused or
    re-run after --take-box). See ``settings_sync`` for what counts as drift."""
    from settings_sync import (  # type: ignore
        box_config_vars,
        diff_config_vars,
        format_drifts,
        rewrite_yaml_from_box,
        setting_kinds,
        yaml_config_vars,
    )

    box = _fetch_live_collection(client, coll_ir.uuid or coll_ir.name) if coll_ir.name else None
    if not box:
        return None
    box_vars = box_config_vars(box)
    kinds = setting_kinds(coll_ir)
    drifts = diff_config_vars(yaml_config_vars(coll_ir), box_vars, kinds)
    if not drifts:
        return None
    if getattr(args, "take_box", False):
        if str(args.input).endswith(".json"):
            print("--take-box rewrites a YAML file; this input is compiled JSON. "
                  "Pull the YAML first (fsrpb pull-settings), or use --overwrite-box.",
                  file=sys.stderr)
            return 3
        path = Path(args.input)
        new_text, n = rewrite_yaml_from_box(path.read_text(), box_vars, kinds)
        path.write_text(new_text)
        print(f"take-box: {n} value(s) in {path} rewritten from the box", file=sys.stderr)
        args._settings_synced = True
        return cmd_push(args)
    print(
        "refusing to push: the box's Configuration values differ from the YAML:\n"
        + format_drifts(drifts)
        + "\n\nRe-run with --take-box to keep the box values (rewrites the YAML),"
        " or --overwrite-box to publish the YAML values.",
        file=sys.stderr,
    )
    return 3


def cmd_pull_settings(args: argparse.Namespace) -> int:
    """Write the box's Configuration values back into a settings YAML, keeping its
    comments. --dry-run reports what would change and writes nothing."""
    from settings_sync import (  # type: ignore
        box_config_vars,
        diff_config_vars,
        format_drifts,
        rewrite_yaml_from_box,
        setting_kinds,
        yaml_config_vars,
    )

    from fsr_playbooks.compiler.parser import parse_yaml

    path = Path(args.input)
    text = path.read_text()
    coll, errors = parse_yaml(text)
    if coll is None:
        _print_errors(errors)
        print("pull-settings: fix the YAML errors above first", file=sys.stderr)
        return 1
    client = _instance_client(args.instance)
    box = _fetch_live_collection(client, coll.uuid or coll.name)
    if not box:
        print(f"pull-settings: no collection {coll.name!r} on instance {args.instance!r}",
              file=sys.stderr)
        return 1
    box_vars = box_config_vars(box)
    kinds = setting_kinds(coll)
    drifts = diff_config_vars(yaml_config_vars(coll), box_vars, kinds)
    new_text, n = rewrite_yaml_from_box(text, box_vars, kinds)
    if n == 0:
        print("pull-settings: the YAML already matches the box", file=sys.stderr)
        return 0
    if drifts:
        print(format_drifts(drifts), file=sys.stderr)
    if getattr(args, "dry_run", False):
        print(f"pull-settings --dry-run: {n} value(s) would be written to {path} "
              f"from instance {args.instance!r}; nothing written", file=sys.stderr)
        return 0
    path.write_text(new_text)
    print(f"pull-settings: {n} value(s) written to {path} from instance {args.instance!r}",
          file=sys.stderr)
    return 0


def cmd_push(args: argparse.Namespace) -> int:
    """Compile YAML and POST/PUT the unwrapped collection to /api/3/workflow_collections.

    `/api/3/workflow_collections` is plain API Platform CRUD on the
    `WorkflowCollection` entity -- distinct from `/api/3/import_jobs`,
    which is for full configuration-bundle (Solution Pack) imports.
    Cascade-persist on the entity automatically writes nested
    `workflows[]` and their steps/routes.

    Mode semantics:
      safe (default)    -- preflight: classify every uuid the YAML would
                          write as fresh/live/recycled, restore any
                          recycled rows via PUT deletedAt:null, then
                          POST /api/3/bulkupsert/workflow_collections
                          with the YAML body (list-wrapped). Bulkupsert
                          recursively upserts children, sidestepping
                          Doctrine cascade-persist 409s. No hard-delete.
                          Foreign workflows under the collection are
                          preserved. See ``tooling/preflight.py``.
      create            -- POST only. Fails with 409 if UUID/name collides
                          (live or soft-deleted).
      update            -- PUT only. Fails with 404 if no record.
      upsert            -- POST to `/api/3/bulkupsert/workflow_collections`
                          (list-wrapped, items carry __unique). Creates
                          fresh rows and updates live ones. A uuid that
                          exists only in the recycle bin still fails
                          (stdClass handling in UpsertController.php) --
                          use safe (restores recycled rows first) or
                          replace for that case.
      replace           -- clean-slate hard-purge then POST. ``safe``
                          mode handles all the recycle-bin cases that
                          historically required ``replace``; use this
                          only when you genuinely want a fresh-uuid
                          re-create (e.g. recovering from corrupted
                          orphan child rows). Gated on
                          FSR_ALLOW_HARD_DELETE.
    """
    from probes import _env  # type: ignore

    from fsr_playbooks.compiler import compile_yaml

    # CLI flags override whatever .env has (must happen before get_config()).
    if getattr(args, "url", None):
        os.environ["FSR_BASE_URL"] = args.url
    if getattr(args, "user", None):
        os.environ["FSR_USERNAME"] = args.user
    if getattr(args, "password", None):
        os.environ["FSR_PASSWORD"] = args.password
    if getattr(args, "url", None) or getattr(args, "user", None) or getattr(args, "password", None):
        _env._cached_cfg = None  # force re-read with updated env

    raw = Path(args.input).read_text()
    if getattr(args, "instance", None):
        _client = _instance_client(args.instance)
        _env.get_client = lambda: _client  # push to the named instance
        _env.get_config().is_live = lambda: True  # type: ignore[method-assign]
        args.db = str(_box_db(_client, raw))
    elif _env.get_config().is_live() and not getattr(args, "no_box_catalog", False):
        args.db = str(_box_db(_env.get_client(), raw))

    # A compiled export can hold several collections (the connector build
    # merges them). The decompiler and this command each read only data[0],
    # which silently dropped every later collection -- split and push each.
    if not getattr(args, "_single_collection", False):
        collections = _split_compiled_envelope(raw)
        if collections is not None:
            return _push_collections_individually(args, collections)

    text = _push_input_text(raw, Path(args.db))
    result = compile_yaml(text, Path(args.db))
    if not result.ok:
        result = _autowarm_and_recompile(text, args, result)
    if not result.ok and getattr(args, "allow_compile_errors", False) and result.ir is not None:
        # slip-probe only: a case fsrpb blocks is pushed anyway, so it can be run live.
        from fsr_playbooks.compiler.emitter import emit
        from fsr_playbooks.compiler.pipeline import CompileResult
        blocking = [e for e in result.errors if e.severity != "warning"]
        print(f"allow-compile-errors: pushing with {len(blocking)} blocking finding(s)", file=sys.stderr)
        result = CompileResult(fsr_json=emit(result.ir),
                               errors=[e for e in result.errors if e.severity == "warning"],
                               ir=result.ir)
    if not result.ok:
        _print_errors(result.errors)
        return 1

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2

    coll_entity = result.fsr_json["data"][0]
    coll_uuid = coll_entity["uuid"]
    coll_name = coll_entity["name"]

    placeholders = _placeholder_step_holders(coll_entity)
    if placeholders:
        print(
            f"refusing to push: {len(placeholders)} step(s) still carry the generated "
            f"REPLACE_WITH_CONFIG_UUID placeholder (steps: {'; '.join(placeholders)}). "
            "Replace it with the target appliance's connector configuration UUID "
            "(fsrpb health, or client.connectors.list_configurations) and push again.",
            file=sys.stderr,
        )
        return 1
    _ensure_workflows_active(coll_entity, args)

    client = _env.get_client()

    # Drift guard: a box whose Configuration values differ from the YAML would
    # lose its edits on push. Refuse unless --take-box or --overwrite-box.
    if not getattr(args, "_settings_synced", False) and not getattr(args, "overwrite_box", False):
        rc = _settings_drift_guard(args, result.ir, client)
        if rc is not None:
            return rc

    # Connector installation preflight: verify every connector used by the
    # playbook is installed on the target box. Skips mock-only connectors
    # (none in practice) and is bypassed with --skip-connector-check.
    if not getattr(args, "skip_connector_check", False):
        _connector_preflight(result.ir, client)

    # Dispatch to per-playbook mode if the YAML used `into_collection:`
    # (or inherited the studio default). This path NEVER hard-deletes
    # the collection -- it only touches the listed workflows inside the
    # named target, leaving siblings untouched.
    target_mode = getattr(result.ir, "target_mode", "wrap")
    if target_mode == "per_playbook":
        return _cmd_push_per_playbook(args, coll_entity, client)

    def _put() -> tuple[bool, object]:
        try:
            return True, client.put(
                f"/api/3/workflow_collections/{coll_uuid}", coll_entity,
            )
        except Exception as e:  # noqa: BLE001
            return False, e

    def _post() -> tuple[bool, object]:
        try:
            return True, client.post("/api/3/workflow_collections", coll_entity)
        except Exception as e:  # noqa: BLE001
            return False, e

    def _upsert() -> tuple[bool, object]:
        # Same body contract as safe mode's bulkupsert: a LIST of
        # collections whose items carry the __unique hint (a bare object is
        # walked as if it were the list and crashes on its string
        # properties; without the hint the per-item upsert takes the create
        # path on existing rows). No preflight here, so a uuid that exists
        # only in the recycle bin still fails on the controller's stdClass
        # handling -- use safe (restores recycled rows first) or replace.
        try:
            return True, client.post(
                "/api/3/bulkupsert/workflow_collections",
                _bulkupsert_body(coll_entity),
            )
        except Exception as e:  # noqa: BLE001
            return False, e

    def _purge_soft_deleted(scope: dict[str, list[str]] | None = None) -> bool:
        """Hard-purge by UUID, scope-locked to the YAML's own uuids.

        Returns True on success; False on ABORT -- caller MUST NOT proceed
        to POST. Aborts on:
          - ``FSR_ALLOW_HARD_DELETE`` / ``FSR_ALLOW_E2E`` not set
          - scope exceeds ``MAX_*`` without ``--force-large-purge``
          - any per-batch delete HTTP/exception failure (no degraded purge)

        Scope is *strictly* the deterministic uuid5 set the compiler
        emitted for THIS YAML -- collection, workflows, steps, routes.
        Per ``emitter.py:132`` every child uuid is uuid5(collection_name,
        playbook_name, …); we don't need to discover anything from the
        server, which closes the historical scope-leak vector (an earlier
        version did a nested-route GET and name-matched candidates, which
        once contributed to a mass-deletion incident).

        Prefer the ``safe`` push mode for routine re-pushes; this path
        is only correct when you intentionally want a hard-delete +
        fresh-create with the same uuids.
        """
        # Killswitch -- required for any hard-delete path. Either
        # FSR_ALLOW_HARD_DELETE (purpose-specific) or FSR_ALLOW_E2E
        # (existing destructive-ops opt-in) satisfies the gate.
        _truthy = ("1", "true", "yes")
        if (
            os.environ.get("FSR_ALLOW_HARD_DELETE", "").lower() not in _truthy
            and os.environ.get("FSR_ALLOW_E2E", "").lower() not in _truthy
        ):
            print(
                "refusing hard-purge: set FSR_ALLOW_HARD_DELETE=true "
                "(or FSR_ALLOW_E2E=true) to enable",
                file=sys.stderr,
            )
            return False

        # If caller passed a scope (typically from preflight classification),
        # only delete those uuids -- avoids 500s from trying to delete uuids
        # the server doesn't have. Otherwise fall back to the full YAML
        # uuid set (safe by construction: deterministic uuid5 from THIS
        # compile's YAML; cannot reference any other collection).
        if scope is not None:
            wf_uuids = list(scope.get("workflows") or [])
            step_uuids = list(scope.get("workflow_steps") or [])
            route_uuids = list(scope.get("workflow_routes") or [])
        else:
            wf_uuids = [
                w["uuid"] for w in coll_entity.get("workflows", []) if w.get("uuid")
            ]
            step_uuids = []
            route_uuids = []
            for w in coll_entity.get("workflows", []):
                for s in w.get("steps", []):
                    if s.get("uuid"):
                        step_uuids.append(s["uuid"])
                for r in w.get("routes", []):
                    if r.get("uuid"):
                        route_uuids.append(r["uuid"])
        # Batch cap -- refuse runaway scopes.
        MAX_WF, MAX_STEPS = 50, 500
        force_large = bool(getattr(args, "force_large_purge", False))
        if not force_large and (
            len(wf_uuids) > MAX_WF or len(step_uuids) > MAX_STEPS
        ):
            print(
                f"purge aborted: scope too large "
                f"(wf={len(wf_uuids)}>{MAX_WF} or steps={len(step_uuids)}>{MAX_STEPS}). "
                f"Re-run with --force-large-purge if intentional.",
                file=sys.stderr,
            )
            return False

        # Bulk-delete just the collection -- FSR cascades through
        # workflows → steps → routes via Doctrine's onDelete=CASCADE
        # on the FK columns. Empirically verified on 7.6.x: a single
        # ``DELETE /api/3/delete/workflow_collections?$hardDelete=true``
        # with ``{ids:[coll_uuid]}`` removes the entire subtree, not
        # just the collection row. The earlier four-table sweep was
        # working around a stale assumption that cascade was unreliable.
        #
        # Child-table deletes are skipped entirely; targeting children
        # directly hits FK violations because the workflow's triggerStep
        # column FK-references one of the steps.
        coll_ids = (
            list(scope.get("workflow_collections") or [])
            if scope is not None else [coll_uuid]
        )
        # Drop child entity sweeps; keep them in the loop only when no
        # collection delete is happening (defensive; should be rare).
        if coll_ids:
            sweep_iter: tuple = (("workflow_collections", coll_ids),)
        else:
            sweep_iter = (
                ("workflow_routes", route_uuids),
                ("workflow_steps", step_uuids),
                ("workflows", wf_uuids),
            )
        for entity, ids in sweep_iter:
            if not ids:
                continue
            try:
                dr = client.session.delete(
                    client.base_url
                    + f"/api/3/delete/{entity}?$hardDelete=true",
                    json={"ids": ids},
                    verify=client.verify_ssl,
                )
            except Exception as e:  # noqa: BLE001
                print(
                    f"purge aborted mid-delete on {entity}: {e}",
                    file=sys.stderr,
                )
                return False
            if dr.status_code >= 400:
                print(
                    f"purge aborted mid-delete on {entity}: "
                    f"HTTP {dr.status_code} {dr.text[:800]}",
                    file=sys.stderr,
                )
                return False
        return True

    def _safe() -> tuple[bool, object, str]:
        """Preflight + recycle-bin restore + bulkupsert. No hard-delete.

        Returns (ok, payload_or_err, action).

        Flow:
          1. Preflight: classify every uuid the YAML would write as
             fresh / live / recycled. Print a summary.
          2. Restore any recycled rows via PUT ``deletedAt: null``.
             Required because ``bulkupsert`` has a PHP-8 stdClass bug
             on the recycle-bin resurrect path (UpsertController.php
             line 89) -- it only works for fresh + live records.
          3. Foreign-workflow check: if the target collection contains
             playbooks not in this YAML (e.g. added via the FSR UI
             after our last push), refuse. Empirically verified on
             7.6.x: bulkupsert REPLACES the collection's workflows[]
             with the list we send, Doctrine cascade-removes the rest.
             Override with ``--allow-foreign-loss``.
          4. ``POST /api/3/bulkupsert/workflow_collections`` with body
             ``[coll_entity]`` (the bulkupsert endpoint requires a list
             -- bare-object payloads hit UpsertController.php line 258:
             "Cannot access offset of type string on string"). The
             controller recursively upserts children, sidestepping the
             Doctrine cascade-persist 409 we hit with plain PUT.

        Hard-delete remains available only via ``--mode replace`` for
        corruption recovery / explicit clean-slate re-create.
        """
        import preflight as _pre
        inv = _pre.inventory_from_collection(coll_entity)
        try:
            cls = _pre.classify(client, inv)
        except Exception as e:  # noqa: BLE001
            return False, e, "PREFLIGHT_FAIL"
        print(_pre.summarize(inv, cls), file=sys.stderr)

        # Free unique-name slots held by recycle-bin rows whose uuid
        # differs from ours. FSR's unique-name constraint reserves the
        # name even for soft-deleted rows, so a name-only collision
        # would HTTP 500 the bulkupsert with UniqueConstraintViolation.
        # Rename (suffix __recycled_<epoch>) rather than hard-delete:
        # the row stays restorable, only its name moves aside.
        try:
            collisions = _pre.find_name_collisions(client, inv)
        except Exception as e:  # noqa: BLE001
            return False, e, "NAME_COLLISION_CHECK_FAIL"
        if collisions:
            total = sum(len(v) for v in collisions.values())
            print(
                f"preflight: {total} recycle-bin name collision(s); "
                f"renaming to free the unique-name slot",
                file=sys.stderr,
            )
            for entity, rows in collisions.items():
                for row in rows:
                    print(
                        f"  RENAME  {entity}/{row['uuid']}  "
                        f"{row.get('name')!r}",
                        file=sys.stderr,
                    )
            renamed, errs = _pre.rename_name_collisions(client, collisions)
            for err in errs:
                print(f"  rename error: {err}", file=sys.stderr)
            if errs:
                return False, RuntimeError(
                    f"rename failed for {len(errs)} row(s); aborting push"
                ), "RENAME_FAIL"

        # Restore any recycled rows BEFORE bulkupsert. The PHP-8 bug at
        # UpsertController.php line 89 makes bulkupsert fail on any row
        # whose deletedAt is non-null. Restoring is one PUT per row,
        # scope-limited to uuids in THIS YAML's deterministic uuid5 set.
        recycled = _pre.recycled_uuids(cls)
        total_recycled = sum(len(v) for v in recycled.values())
        if total_recycled:
            restored, errs = _pre.restore_recycled(client, recycled)
            print(
                f"preflight: restored {restored}/{total_recycled} row(s) "
                f"from recycle bin",
                file=sys.stderr,
            )
            for err in errs:
                print(f"  restore error: {err}", file=sys.stderr)
            if errs:
                return False, RuntimeError(
                    f"restore failed for {len(errs)} row(s); aborting push"
                ), "RESTORE_FAIL"

        # Foreign-workflow check -- BLOCKING by default. Empirically:
        # bulkupsert replaces the collection's workflows[] with what we
        # send and Doctrine cascade-removes the rest (verified live on
        # 7.6.x -- a UI-injected foreign workflow returned 404 after
        # bulkupsert). Override with --allow-foreign-loss.
        coll_row = cls.get("workflow_collections", {}).get(coll_uuid)
        if coll_row and coll_row.status in ("live", "recycled"):
            known_wfs = inv.by_entity.get("workflows") or []
            try:
                foreign = _pre.find_foreign_workflows(
                    client, coll_uuid, known_wfs,
                )
            except Exception as e:  # noqa: BLE001
                return False, e, "FOREIGN_CHECK_FAIL"
            if foreign and not getattr(args, "allow_foreign_loss", False):
                print(
                    f"\nsafe push aborted: collection contains "
                    f"{len(foreign)} workflow(s) not in this YAML:",
                    file=sys.stderr,
                )
                for w in foreign:
                    state = "recycled" if w.get("deletedAt") else "live"
                    print(
                        f"  FOREIGN ({state})  {w['uuid']}  {w.get('name')!r}",
                        file=sys.stderr,
                    )
                print(
                    "\nBulkupsert will cascade-remove them. Resolve by:\n"
                    "  - moving these playbooks to a different collection "
                    "via the FSR UI, or\n"
                    "  - adding them to this YAML so they're preserved, or\n"
                    "  - re-running with --allow-foreign-loss if you "
                    "intentionally want to drop them.",
                    file=sys.stderr,
                )
                return False, RuntimeError(
                    f"refused: {len(foreign)} foreign workflow(s) under "
                    f"collection {coll_uuid}"
                ), "FOREIGN_PRESENT"

        # Bulkupsert via _bulkupsert_body: list-wrapped, items carry the
        # __unique hint so an existing collection row resolves as an update.
        # Known 8.0.1 quirk (server-side): the update path re-creates the
        # routes relation with fresh uuids -- annotating children with
        # their @id does not prevent it (it 500s instead), so route uuids
        # are not stable across safe re-pushes. Workflow/step uuids, the
        # playbook URLs and every macro reference are unaffected; use
        # --mode replace when route-uuid identity must be restored.
        try:
            r = client.session.post(
                f"{client.base_url}/api/3/bulkupsert/workflow_collections",
                json=_bulkupsert_body(coll_entity),
                verify=client.verify_ssl, timeout=60,
            )
        except Exception as e:  # noqa: BLE001
            return False, e, "BULKUPSERT_RAISE"
        if r.status_code >= 400:
            # Wrap the response in a HTTPError so downstream error handler
            # (which inspects .response.status_code / .response.text) works.
            import requests
            err = requests.HTTPError(
                f"HTTP {r.status_code} bulkupsert failed",
                response=r,
            )
            return False, err, "BULKUPSERT_HTTP_ERR"
        try:
            payload = r.json()
        except Exception:  # noqa: BLE001
            payload = r.text
        return True, payload, "SAFE_BULKUPSERT"

    if args.mode == "create":
        ok, payload_or_err = _post()
        action = "POST"
    elif args.mode == "update":
        ok, payload_or_err = _put()
        action = "PUT"
    elif args.mode == "upsert":
        ok, payload_or_err = _upsert()
        action = "BULKUPSERT"
    elif args.mode == "replace":
        # Drift check -- same guard as safe mode. A replace purges the
        # entire collection (cascade-delete) then POSTs fresh. If someone
        # added a workflow via the FSR UI after our last pull, the purge
        # silently clobbers it. Refuse unless --confirm-overwrite. A pure
        # import (collection absent on the box) has no drift to check.
        known_wfs = [
            w["uuid"] for w in coll_entity.get("workflows", []) if w.get("uuid")
        ]
        try:
            import preflight as _pre
            foreign = _pre.find_foreign_workflows(client, coll_uuid, known_wfs)
        except Exception as e:  # noqa: BLE001
            print(f"drift check failed: {e}", file=sys.stderr)
            return 3
        if foreign and not getattr(args, "confirm_overwrite", False):
            print(
                f"\nreplace aborted: collection contains "
                f"{len(foreign)} workflow(s) not in this YAML:",
                file=sys.stderr,
            )
            for w in foreign:
                state = "recycled" if w.get("deletedAt") else "live"
                print(
                    f"  FOREIGN ({state})  {w['uuid']}  {w.get('name')!r}",
                    file=sys.stderr,
                )
            print(
                "\nThe purge will cascade-delete these. Resolve by:\n"
                "  - moving these playbooks to a different collection "
                "via the FSR UI, or\n"
                "  - adding them to this YAML so they're preserved, or\n"
                "  - re-running with --confirm-overwrite if you "
                "intentionally want to clobber them.",
                file=sys.stderr,
            )
            return 3
        # Explicit clean-slate hard-purge. Use only when `safe` won't do
        # -- typically recovery from corrupted orphan rows. Children are
        # deterministic uuid5 so this only deletes uuids THIS YAML emits.
        #
        # Scope the purge to the uuids the box actually holds (live or
        # recycled). An unscoped purge on a first-time import hard-deletes
        # a collection that does not exist, and FSR answers that with
        # HTTP 500 NotFoundHttpException -- so replace could never create
        # a collection, only re-create one.
        try:
            inv = _pre.inventory_from_collection(coll_entity)
            cls = _pre.classify(client, inv)
        except Exception as e:  # noqa: BLE001
            print(f"purge preflight failed: {e}", file=sys.stderr)
            return 3
        present = {
            entity: [u for u, row in rows.items() if row.status != "fresh"]
            for entity, rows in cls.items()
        }
        if not _purge_soft_deleted(scope=present):
            print(
                "push aborted: hard-purge refused; not POSTing. "
                "Re-run with --mode safe (default) for normal pushes, or "
                "--mode update / --mode create if a purge is not desired.",
                file=sys.stderr,
            )
            return 3
        ok, payload_or_err = _post()
        action = "PURGE+POST"
    else:  # safe (default)
        ok, payload_or_err, action = _safe()
    # Best-effort import of the history store. The CLI must keep
    # working even if the web/backend tree isn't available (e.g. the
    # core compile/push path is sometimes invoked from a stripped
    # checkout). All history calls below are wrapped accordingly.
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                               / "web" / "backend"))
        import history as _history  # type: ignore
    except Exception:  # noqa: BLE001
        _history = None  # type: ignore

    if not ok:
        e = payload_or_err
        r = getattr(e, "response", None)
        status = getattr(r, "status_code", "?")
        body = (r.text if r is not None else str(e))[:500]
        print(f"push failed: HTTP {status}\n{body}", file=sys.stderr)
        if _history is not None:
            _history.record_push(
                source_path=str(args.input),
                coll_uuid=coll_uuid, coll_name=coll_name,
                mode=args.mode, action=action, ok=False,
                http_status=status if isinstance(status, int) else None,
                workflows=[
                    {"uuid": w.get("uuid"), "name": w.get("name")}
                    for w in coll_entity.get("workflows", [])
                ],
                source_yaml=text,
                chat_session_id=_history.read_active_session(),
            )
        return 1
    resp = payload_or_err

    print(
        f"{action} {coll_name} ({len(coll_entity['workflows'])} playbook(s)) "
        f"uuid={coll_uuid[:8]} mode={args.mode}",
        file=sys.stderr,
    )
    base = client.base_url.rstrip("/")
    # Emit OSC 8 hyperlinks so modern terminals (iTerm2, Terminal.app,
    # WezTerm, kitty, VS Code, GNOME Terminal) cmd-click open them in
    # the browser. Plain-text terminals fall back to showing the URL.
    use_links = sys.stderr.isatty()
    workflow_records: list[dict[str, object]] = []
    for wf in coll_entity.get("workflows", []):
        wf_uuid = wf.get("uuid")
        wf_name = wf.get("name") or wf_uuid
        if not wf_uuid:
            continue
        # Per the FSR Angular router (main.playbookDetail state at
        # /playbooks/:id), :id is the workflow UUID -- not the
        # collection's. Verified against /js/app.min.*.js on the live
        # appliance: `Entity("workflows").get(e.id, …)`.
        url = f"{base}/playbooks/{wf_uuid}"
        # Confirm the API resource the SPA loads on that route actually
        # exists. /api/3/workflows/<uuid> is what the playbookDetail
        # state's resolver fetches; if it 404s the deep-link is dead.
        # Hitting the SPA URL itself can't catch this -- every path
        # serves the same index.html and returns 200.
        api_url = f"{base}/api/3/workflows/{wf_uuid}"
        try:
            check = client.session.get(
                api_url, verify=client.verify_ssl, timeout=10,
            )
            link_ok = check.status_code == 200
            status = check.status_code
        except Exception as e:  # noqa: BLE001
            link_ok = False
            status = f"ERR {type(e).__name__}"
        marker = "✓" if link_ok else f"✗ HTTP {status}"
        if use_links:
            link = f"\x1b]8;;{url}\x1b\\{url}\x1b]8;;\x1b\\"
            print(f"  {marker} {wf_name}: {link}", file=sys.stderr)
        else:
            print(f"  {marker} {wf_name}: {url}", file=sys.stderr)
        workflow_records.append({
            "uuid": wf_uuid, "name": wf_name,
            "link_url": url, "link_ok": link_ok,
        })

    if _history is not None:
        _history.record_push(
            source_path=str(args.input),
            coll_uuid=coll_uuid, coll_name=coll_name,
            mode=args.mode, action=action, ok=True,
            http_status=200,
            workflows=workflow_records,
            source_yaml=text,
            chat_session_id=_history.read_active_session(),
        )

    if args.json and resp is not None:
        print(json.dumps(resp, indent=2))
    return 0


def _bulkupsert_body(coll_entity: dict) -> list[dict]:
    """Body for POST /api/3/bulkupsert/workflow_collections.

    The route walks a LIST of collections; a bare object is walked as if it
    were the list and crashes on its string properties. Each item must also
    carry the unique-field hint: the per-item upsert resolves an existing
    row from the fields named in ``__unique``, and without the hint it falls
    back to the module's registered constraint columns -- which are empty
    for workflow_collections -- so it takes the create path and fails on the
    uuid unique constraint. Live-verified on 8.0.1: a fully-live re-push
    fails without the hint and upserts cleanly with it.

    Workflow-group entries (editor notes / layout) lose their uuid here.
    The upsert cascade re-inserts groups rather than linking them, so a
    group uuid that already exists on the box fails the whole collection
    push with a uuid unique-constraint 500. Group identity is cosmetic --
    notes and layout render identically whatever uuid they carry.
    """
    coll = copy.deepcopy(coll_entity)
    coll["__unique"] = ["uuid"]
    for wf in coll.get("workflows", []):
        for group in wf.get("groups", []):
            group.pop("uuid", None)
    return [coll]


def _split_compiled_envelope(raw: str) -> list[dict] | None:
    """Per-collection slices of a compiled multi-collection export.

    Returns None unless raw is a compiled ``workflow_collections`` export
    holding more than one collection.
    """
    if not raw.lstrip().startswith("{"):
        return None
    try:
        src = json.loads(raw)
    except ValueError:
        return None
    if not (isinstance(src, dict) and src.get("type") == "workflow_collections"):
        return None
    data = src.get("data")
    if not isinstance(data, list) or len(data) <= 1:
        return None
    return data


def _push_collections_individually(args: argparse.Namespace, collections: list[dict]) -> int:
    """Push each collection of a merged compiled export on its own.

    Every per-collection push runs the full cmd_push path (decompile,
    compile against the box catalog, preflight, mode dispatch) against a
    single-collection envelope, so nothing outside the named collection is
    touched. Stops at the first failing collection.
    """
    import tempfile

    total = len(collections)
    for index, coll in enumerate(collections, 1):
        print(f"push: collection {index}/{total}: {coll.get('name')}", file=sys.stderr)
        fd, tmp = tempfile.mkstemp(suffix=".json")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump({"type": "workflow_collections", "data": [coll]}, fh)
            ns = copy.copy(args)
            # The parent already resolved the box and pointed _env.get_client
            # at it, so the child push must NOT re-resolve the alias: the
            # parent's get_config() has since loaded the repo .env into
            # os.environ, and pyfsr's env-beats-registry rule then builds
            # InstanceRegistry.load() as an env-only registry that no longer
            # knows the alias ("unknown instance '<alias>'").
            ns.instance = None
            ns.input = tmp
            ns._single_collection = True
            rc = cmd_push(ns)
        finally:
            os.unlink(tmp)
        if rc:
            print(
                f"push: collection {index}/{total} failed; remaining "
                f"collections not pushed",
                file=sys.stderr,
            )
            return rc if isinstance(rc, int) else 1
    return 0


def _is_uuid(s: str) -> bool:
    import re
    return bool(re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", s or ""))


def _fetch_live_collection(client, ident: str) -> dict | None:
    """Return a single FSR collection envelope shape `{type, data:[{...}]}`,
    matching the corpus / decompiler input shape. `ident` is a name or UUID.

    Strategy: workflow_collections records don't auto-expand workflows[] in
    the standard CRUD response. We fetch the collection, then list its
    workflows separately with $relationships=true so steps + routes come
    inline (matches the export envelope shape).
    """
    if _is_uuid(ident):
        try:
            coll = client.get(f"/api/3/workflow_collections/{ident}")
        except Exception:
            return None
    else:
        # Filter by exact name. API Platform supports ?name=<value>.
        listing = client.get("/api/3/workflow_collections", params={"name": ident})
        members = listing.get("hydra:member") if isinstance(listing, dict) else None
        if not members:
            return None
        # If multiple, prefer exact-name match.
        coll = next((m for m in members if m.get("name") == ident), members[0])

    coll_uuid = coll.get("uuid")
    coll_iri = f"/api/3/workflow_collections/{coll_uuid}"
    wfs_resp = client.get(
        "/api/3/workflows",
        params={"collection": coll_iri, "$relationships": "true", "$limit": 500},
    )
    workflows = wfs_resp.get("hydra:member", []) if isinstance(wfs_resp, dict) else []
    coll = dict(coll)
    coll["workflows"] = workflows
    return {
        "type": "workflow_collections", "macros": [], "exported_tags": [],
        "data": [coll],
    }


def _fetch_workflow_export(client, uuids: list[str]) -> list[dict]:
    """Bulk-fetch full Workflow records via /api/3/workflows?$export=true.

    Each member in the result has steps/routes/groups expanded inline --
    the same shape collection-export produces, just per-workflow.
    """
    if not uuids:
        return []
    qs = "&".join([
        "$export=true", "$relationships=true",
        "uuid$in=" + ",".join(uuids), "$limit=500",
    ])
    r = client.session.get(
        client.base_url + "/api/3/workflows?" + qs,
        verify=client.verify_ssl,
    )
    r.raise_for_status()
    return r.json().get("hydra:member", [])


def _resolve_workflow_ident(client, ident: str, collection: str | None = None) -> str | None:
    """Resolve a name (or "Collection:Name") or UUID to a workflow UUID.

    When multiple workflows share the same name (common after FSR
    instances accumulate test imports across collections) we'd rather
    print a list and ask than silently grab a stale one. Pass an
    explicit collection or `Collection:Name` shorthand to disambiguate.
    """
    if _is_uuid(ident):
        return ident
    if collection is None and ":" in ident:
        collection, ident = ident.split(":", 1)
    listing = client.get("/api/3/workflows", params={"name": ident, "$limit": 50})
    members = listing.get("hydra:member") if isinstance(listing, dict) else []
    if not members:
        return None
    exact = [m for m in members if m.get("name") == ident] or members
    if collection:
        coll_listing = client.get("/api/3/workflow_collections",
                                  params={"name": collection, "$limit": 5})
        coll_members = coll_listing.get("hydra:member") if isinstance(coll_listing, dict) else []
        coll_iris = {f"/api/3/workflow_collections/{c.get('uuid')}" for c in coll_members
                     if c.get("name") == collection}
        narrowed = [m for m in exact if m.get("collection") in coll_iris]
        if narrowed:
            exact = narrowed
    if len(exact) > 1:
        print(f"warning: {len(exact)} workflows named {ident!r}; picking the "
              f"most recently modified. Use --collection to disambiguate or "
              f"pass a UUID directly:", file=sys.stderr)
        for m in exact[:10]:
            print(f"  {m.get('uuid')}  collection={m.get('collection')}  "
                  f"modified={m.get('modified')}", file=sys.stderr)
        exact.sort(key=lambda m: m.get("modified") or "", reverse=True)
    return exact[0].get("uuid")


def _fetch_workflow_with_refs(client, ident: str) -> dict | None:
    """Fetch one Workflow + transitive workflow_reference dependencies.

    Bundles them into a synthetic collection envelope keyed off the root
    playbook's parent collection -- so decompile produces a YAML where
    in-collection refs round-trip via local `target:` and cross-collection
    refs stay as IRIs. Cycles are broken by uuid de-dup.
    """
    root_uuid = _resolve_workflow_ident(client, ident)
    if not root_uuid:
        return None

    fetched: dict[str, dict] = {}
    pending = [root_uuid]
    while pending:
        new = [u for u in pending if u not in fetched]
        pending = []
        if not new:
            break
        for wf in _fetch_workflow_export(client, new):
            u = wf.get("uuid") or (wf.get("@id") or "").rsplit("/", 1)[-1]
            if not u:
                continue
            fetched[u] = wf
            # `as_record_list`, not a bare iteration: on the id-keyed wire
            # shape this loop would walk STRINGS, the `isinstance` guard below
            # would skip every one, and dependency discovery would come back
            # empty -- a pull that silently drops referenced sub-playbooks
            # rather than failing. Same defect class as 61a18c1, quieter.
            for s in as_record_list(wf.get("steps"), path="workflow.steps"):
                args = s.get("arguments")
                if not isinstance(args, dict):
                    continue
                ref = args.get("workflowReference")
                if isinstance(ref, str) and ref.startswith("/api/3/workflows/"):
                    dep = ref.rsplit("/", 1)[-1]
                    if dep not in fetched:
                        pending.append(dep)

    root = fetched.get(root_uuid)
    if not root:
        return None

    coll_iri = root.get("collection")
    coll_name = root.get("name") or ident
    coll_desc = ""
    coll_uuid = ""
    if isinstance(coll_iri, str) and coll_iri:
        try:
            cdata = client.get(coll_iri)
            coll_name = cdata.get("name") or coll_name
            coll_desc = cdata.get("description") or ""
            coll_uuid = cdata.get("uuid") or ""
        except Exception:  # noqa: BLE001
            pass

    return {
        "type": "workflow_collections", "macros": [], "exported_tags": [],
        "data": [{
            "@type": "WorkflowCollection",
            "name": coll_name,
            "description": coll_desc,
            "visible": True,
            "uuid": coll_uuid,
            "workflows": list(fetched.values()),
        }],
    }


def _decompile_to_yaml(coll, db_path: Path) -> str:
    """Thin shim -- kept for call-site stability; logic lives in
    `compiler.decompiler.decompile_to_yaml` so the MCP recipe tool and
    the CLI emit identical YAML."""
    from fsr_playbooks.compiler.decompiler import decompile_to_yaml as _impl
    return _impl(coll, db_path)


_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)


def _resolve_ref_arg(arg: str) -> str:
    """Accept a bare name/UUID *or* a full FSR UI URL.

    `https://198.51.100.10/playbooks/<uuid>` → extracts the UUID and, when the
    URL host differs from the configured FSR_BASE_URL, overrides it (via env,
    before get_config() is first called) so the pull targets the right box.
    Auth still comes from the environment -- set FSR_USERNAME/FSR_PASSWORD (or
    FSR_API_KEY) for that host if it isn't the default instance.
    """
    if "://" not in arg:
        return arg
    from urllib.parse import urlparse

    parsed = urlparse(arg)
    host = parsed.netloc
    if host:
        configured = os.environ.get("FSR_BASE_URL", "")
        cur_host = configured.replace("https://", "").replace("http://", "").split("/")[0]
        if host != cur_host:
            os.environ["FSR_BASE_URL"] = host
            print(f"targeting instance from URL: {host}", file=sys.stderr)
    m = _UUID_RE.search(parsed.path)
    return m.group(0) if m else arg


def cmd_pull(args: argparse.Namespace) -> int:
    """Fetch a single playbook (and its workflow_reference deps) as YAML.

    Walks workflow_reference IRIs transitively so the resulting YAML is
    self-contained: in-collection callees come along, cross-collection
    refs stay as IRIs (the decompiler emits them as-is).
    """
    from probes import _env  # type: ignore

    ref = _resolve_ref_arg(args.playbook)
    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()
    coll = _fetch_workflow_with_refs(client, ref)
    if coll is None:
        print(
            f"no playbook matching {ref!r} on {cfg.base_url} "
            f"(is this the right instance?)",
            file=sys.stderr,
        )
        return 1
    pulled = len(coll["data"][0]["workflows"])
    if pulled > 1:
        print(f"pulled {pulled} playbook(s) (root + refs)", file=sys.stderr)
    yaml_text = _decompile_to_yaml(coll, Path(args.db))
    if args.output:
        Path(args.output).write_text(yaml_text)
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(yaml_text)
    return 0


def cmd_pull_collection(args: argparse.Namespace) -> int:
    """Fetch every playbook in a collection (folder) and decompile to YAML."""
    from probes import _env  # type: ignore

    ref = _resolve_ref_arg(args.collection)
    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()
    coll = _fetch_live_collection(client, ref)
    if coll is None:
        print(
            f"no collection matching {ref!r} on {cfg.base_url} "
            f"(is this the right instance?)",
            file=sys.stderr,
        )
        return 1
    yaml_text = _decompile_to_yaml(coll, Path(args.db))
    if args.output:
        Path(args.output).write_text(yaml_text)
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(yaml_text)
    return 0


def _fetch_one_workflow(client, ident: str) -> dict | None:
    """Resolve `ident` (name | UUID | 'Collection:Name') and return the
    single workflow dict with steps + routes expanded inline (export shape)."""
    uuid = _resolve_workflow_ident(client, ident)
    if not uuid:
        return None
    members = _fetch_workflow_export(client, [uuid])
    return members[0] if members else None


def cmd_routes(args: argparse.Namespace) -> int:
    """List a playbook's workflow_routes with source/target step *names*.

    The raw API returns sourceStep/targetStep as IRIs; resolving them to
    step names is what you actually need when debugging why the canvas
    isn't drawing edges (orphan routes, mismatched UUIDs, missing labels).
    """
    from probes import _env  # type: ignore

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    wf = _fetch_one_workflow(_env.get_client(), args.playbook)
    if wf is None:
        print(f"no playbook matching {args.playbook!r}", file=sys.stderr)
        return 1

    name_by_iri: dict[str, str] = {}
    for s in wf.get("steps") or []:
        iri = s.get("@id") or f"/api/3/workflow_steps/{s.get('uuid')}"
        name_by_iri[iri] = s.get("name") or "?"

    rows = []
    for r in wf.get("routes") or []:
        src_iri = r.get("sourceStep") or ""
        tgt_iri = r.get("targetStep") or ""
        rows.append({
            "name": r.get("name"),
            "source_name": name_by_iri.get(src_iri, "<orphan>"),
            "target_name": name_by_iri.get(tgt_iri, "<orphan>"),
            "label": r.get("label"),
            "condition": r.get("condition"),
            "group": r.get("group"),
            "source_iri": src_iri,
            "target_iri": tgt_iri,
            "uuid": r.get("uuid"),
        })

    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    print(f"playbook: {wf.get('name')}  uuid={wf.get('uuid')}", file=sys.stderr)
    print(f"routes: {len(rows)}\n", file=sys.stderr)
    for r in rows:
        label = f" [{r['label']}]" if r['label'] else ""
        cond = f"  when={r['condition']}" if r['condition'] else ""
        flag = "  ORPHAN" if "<orphan>" in (r["source_name"], r["target_name"]) else ""
        print(f"  {r['source_name']:<32} -> {r['target_name']:<32}{label}{cond}{flag}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    """Dump a live playbook's steps + routes + layout for canvas debugging.

    Emits the structural data the FSR designer reads to draw the graph:
    every step with its top/left/group, every route with resolved
    source/target names. JSON by default, table with --table.
    """
    from probes import _env  # type: ignore

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    wf = _fetch_one_workflow(_env.get_client(), args.playbook)
    if wf is None:
        print(f"no playbook matching {args.playbook!r}", file=sys.stderr)
        return 1

    # Optional: overlay per-step execution status from a past run, so we can
    # see which routes COULD have fired (source executed AND target executed)
    # vs which weren't traversed. Uses the same step_detail=true endpoint
    # `fsrpb env` reads from -- historical-steps is empty on some FSR
    # instances so fall back to name-based lookup.
    exec_status_by_uuid: dict[str, str] = {}
    exec_status_by_name: dict[str, str] = {}
    if getattr(args, "task", None):
        client = _env.get_client()
        ident = args.task
        if "-" in ident and not ident.isdigit():
            # task_id UUID -> workflow PK
            pr = client.session.get(
                client.base_url + "/api/wf/api/workflows/"
                f"?task_id={ident}&parent_wf__isnull=True&format=json&limit=1",
                verify=client.verify_ssl,
            )
            members = (pr.json().get("hydra:member") or []) if pr.status_code == 200 else []
            if members:
                pk_url = members[0].get("@id") or ""
                url = client.base_url + "/api" + pk_url + "?step_detail=true"
            else:
                url = None
                print(f"warning: no run found for task_id {ident!r}", file=sys.stderr)
        else:
            url = client.base_url + f"/api/wf/api/workflows/{ident}/?step_detail=true"
        if url:
            r = client.session.get(url, verify=client.verify_ssl)
            if r.status_code == 200:
                for s in r.json().get("steps") or []:
                    nm = s.get("name") or ""
                    st = s.get("status") or "?"
                    if nm:
                        exec_status_by_name[nm] = st
                    u = s.get("uuid") or s.get("template_uuid")
                    if u:
                        exec_status_by_uuid[u] = st
            else:
                print(f"warning: run fetch failed HTTP {r.status_code}",
                      file=sys.stderr)

    name_by_iri: dict[str, str] = {}
    executed_iris: set[str] = set()
    steps = []
    for s in wf.get("steps") or []:
        iri = s.get("@id") or f"/api/3/workflow_steps/{s.get('uuid')}"
        name_by_iri[iri] = s.get("name") or "?"
        exec_st = (exec_status_by_uuid.get(s.get("uuid") or "")
                   or exec_status_by_name.get(s.get("name") or ""))
        if exec_st:
            executed_iris.add(iri)
        steps.append({
            "name": s.get("name"),
            "uuid": s.get("uuid"),
            "top": s.get("top"),
            "left": s.get("left"),
            "group": s.get("group"),
            "status": s.get("status"),
            "executed": exec_st,
            "arguments_keys": sorted((s.get("arguments") or {}).keys())
                if isinstance(s.get("arguments"), dict) else None,
        })

    routes = []
    for r in wf.get("routes") or []:
        src_iri = r.get("sourceStep") or ""
        tgt_iri = r.get("targetStep") or ""
        # Inferred-traversed: both endpoints executed in the run. Not the
        # same as "this route fired" (FSR doesn't expose that directly per
        # task), but close enough to highlight which routes the canvas
        # SHOULD have an executed-edge style for.
        # Treat "skipped" status as not-traversed (FSR records every step
        # in the run env including ones the Decision branched away from).
        def _ran(iri: str) -> bool:
            if iri not in executed_iris:
                return False
            nm = name_by_iri.get(iri, "")
            st = exec_status_by_name.get(nm) or ""
            return st not in ("skipped", "")
        traversed = bool(executed_iris) and _ran(src_iri) and _ran(tgt_iri)
        routes.append({
            "name": r.get("name"),
            "source": name_by_iri.get(src_iri, "<orphan>"),
            "target": name_by_iri.get(tgt_iri, "<orphan>"),
            "label": r.get("label"),
            "condition": r.get("condition"),
            "group": r.get("group"),
            "source_iri": src_iri,
            "target_iri": tgt_iri,
            "uuid": r.get("uuid"),
            "traversed": traversed if executed_iris else None,
        })

    out = {
        "name": wf.get("name"),
        "uuid": wf.get("uuid"),
        "triggerStep": wf.get("triggerStep"),
        "groups": wf.get("groups"),
        "steps": steps,
        "routes": routes,
    }

    if args.json or not args.table:
        print(json.dumps(out, indent=2, default=str))
        return 0

    print(f"playbook: {out['name']}  uuid={out['uuid']}\n", file=sys.stderr)
    print(f"steps: {len(steps)}", file=sys.stderr)
    for s in steps:
        ex = f"  exec={s['executed']}" if s.get("executed") else ""
        print(f"  {s['name']:<36} top={s['top']:<6} left={s['left']:<6} "
              f"group={s['group']}{ex}  uuid={s['uuid']}")
    print(f"\nroutes: {len(routes)}", file=sys.stderr)
    for r in routes:
        flag = "  ORPHAN" if "<orphan>" in (r["source"], r["target"]) else ""
        trav = ""
        if r.get("traversed") is True:
            trav = "  TRAVERSED"
        elif r.get("traversed") is False:
            trav = "  not-traversed"
        print(f"  {r['source']:<32} -> {r['target']:<32}  "
              f"label={r['label']}  group={r['group']}{flag}{trav}")
    return 0


def cmd_canvas_check(args: argparse.Namespace) -> int:
    """Sanity-check a live playbook's graph for canvas-rendering bugs.

    Catches the class of issue where the run/editor viewer shows step
    boxes but no edges between them -- orphan routes, missing layout
    coords, Decision branches without matching routes, duplicate or
    mismatched references. Pure data-shape lint; does not run anything.
    """
    from probes import _env  # type: ignore

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    wf = _fetch_one_workflow(_env.get_client(), args.playbook)
    if wf is None:
        print(f"no playbook matching {args.playbook!r}", file=sys.stderr)
        return 1

    steps = wf.get("steps") or []
    routes = wf.get("routes") or []
    step_iris: set[str] = set()
    name_by_iri: dict[str, str] = {}
    for s in steps:
        iri = s.get("@id") or f"/api/3/workflow_steps/{s.get('uuid')}"
        step_iris.add(iri)
        name_by_iri[iri] = s.get("name") or "?"

    findings: list[dict] = []

    def add(severity: str, code: str, message: str, **extra) -> None:
        findings.append({"severity": severity, "code": code,
                         "message": message, **extra})

    # 1. Steps missing layout coords -- designer needs these to place nodes.
    for s in steps:
        if s.get("top") is None or s.get("left") is None:
            add("error", "missing_layout",
                f"step {s.get('name')!r} has top={s.get('top')} left={s.get('left')}",
                step=s.get("name"))

    # 2. Routes pointing at steps that aren't in this workflow.
    for r in routes:
        for end in ("sourceStep", "targetStep"):
            iri = r.get(end)
            if iri and iri not in step_iris:
                add("error", "orphan_route",
                    f"route {r.get('name')!r} {end}={iri} is not a step in this workflow",
                    route=r.get("name"))

    # 3. Duplicate (source, target, label) triples -- designer dedups silently
    #    and the second edge can vanish.
    seen: dict[tuple, str] = {}
    for r in routes:
        key = (r.get("sourceStep"), r.get("targetStep"), r.get("label"))
        if key in seen:
            add("warning", "duplicate_route",
                f"duplicate route {r.get('name')!r} (same source/target/label "
                f"as {seen[key]!r})", route=r.get("name"))
        else:
            seen[key] = r.get("name")

    # 4. Decision branch coherence: every conditions[].step_iri should
    #    have a matching route from this Decision step. Missing routes
    #    are exactly what makes the canvas show no edge for a branch.
    for s in steps:
        args_d = s.get("arguments") if isinstance(s.get("arguments"), dict) else None
        if not args_d:
            continue
        conds = args_d.get("conditions")
        if not isinstance(conds, list):
            continue
        src_iri = s.get("@id") or f"/api/3/workflow_steps/{s.get('uuid')}"
        outgoing = {(r.get("targetStep"), r.get("label")) for r in routes
                    if r.get("sourceStep") == src_iri}
        for ci, c in enumerate(conds):
            if not isinstance(c, dict):
                continue
            tgt = c.get("step_iri")
            label = c.get("option")
            if not tgt:
                add("warning", "decision_missing_step_iri",
                    f"decision {s.get('name')!r} conditions[{ci}] has no step_iri",
                    step=s.get("name"))
                continue
            if tgt not in step_iris:
                add("error", "decision_branch_orphan",
                    f"decision {s.get('name')!r} conditions[{ci}].step_iri={tgt} "
                    f"is not a step in this workflow", step=s.get("name"))
                continue
            if (tgt, label) not in outgoing and (tgt, None) not in outgoing:
                add("error", "decision_route_missing",
                    f"decision {s.get('name')!r} branch option={label!r} -> "
                    f"{name_by_iri.get(tgt, tgt)} has no matching workflow_route "
                    f"(canvas will not draw this edge)", step=s.get("name"))

    # 5. Trigger step must exist in this workflow.
    trig = wf.get("triggerStep")
    if trig and trig not in step_iris:
        add("error", "trigger_orphan",
            f"triggerStep={trig} is not a step in this workflow")

    if args.json:
        print(json.dumps({"playbook": wf.get("name"), "uuid": wf.get("uuid"),
                          "findings": findings}, indent=2))
        return 0 if not any(f["severity"] == "error" for f in findings) else 1

    print(f"playbook: {wf.get('name')}  uuid={wf.get('uuid')}", file=sys.stderr)
    if not findings:
        print("canvas-check: OK", file=sys.stderr)
        return 0
    n_err = sum(1 for f in findings if f["severity"] == "error")
    n_warn = sum(1 for f in findings if f["severity"] == "warning")
    print(f"canvas-check: {n_err} error(s), {n_warn} warning(s)", file=sys.stderr)
    for f in findings:
        tag = "ERROR" if f["severity"] == "error" else "WARN "
        print(f"  {tag} [{f['code']}] {f['message']}")
    return 1 if n_err else 0


def cmd_diff(args: argparse.Namespace) -> int:
    """Compare local YAML against the live state of a collection."""
    from probes import _env  # type: ignore

    from fsr_playbooks.compiler import compile_yaml
    from fsr_playbooks.compiler.roundtrip import diff, normalize_collection

    text = Path(args.input).read_text()
    result = compile_yaml(text, Path(args.db))
    if not result.ok:
        _print_errors(result.errors)
        return 1

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()
    target_name = args.collection or result.fsr_json["data"][0]["name"]
    live = _fetch_live_collection(client, target_name)
    if live is None:
        print(f"no live collection matching {target_name!r}", file=sys.stderr)
        return 1

    a = normalize_collection(live)
    b = normalize_collection(result.fsr_json)
    diffs = diff(a, b, "collection")
    if not diffs:
        print(f"in sync: local YAML matches live collection {target_name!r}", file=sys.stderr)
        return 0
    for d in diffs:
        print(d)
    return 1


def _fetch_run_env(client, pb_execution: str) -> tuple[dict | None, str | None]:
    """Fetch a workflow run's `{vars: {...env, steps: {<Name_us>: result}}}`
    Jinja context. Returns (env_dict, error_str). Resolves either a workflow
    PK (digits) or a task_id UUID. Mirrors view.controller.js:534-538.
    """
    if "-" in pb_execution and not pb_execution.isdigit():
        pr = client.session.get(
            client.base_url + "/api/wf/api/workflows/"
            f"?task_id={pb_execution}&parent_wf__isnull=True&format=json&limit=1",
            verify=client.verify_ssl,
        )
        if pr.status_code != 200:
            return None, f"task_id lookup failed: HTTP {pr.status_code}"
        members = pr.json().get("hydra:member") or []
        if not members:
            return None, f"no workflow run found for task_id {pb_execution!r}"
        pk_url = members[0].get("@id") or ""
        url = client.base_url + "/api" + pk_url + "?step_detail=true"
    else:
        url = client.base_url + f"/api/wf/api/workflows/{pb_execution}/?step_detail=true"
    r = client.session.get(url, verify=client.verify_ssl)
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}: {r.text[:200]}"
    data = r.json()
    env_obj = data.get("env") or {}
    steps_arr = data.get("steps") or []
    steps_map: dict = {}
    for s in steps_arr:
        name = s.get("name")
        if isinstance(name, str):
            steps_map[name.replace(" ", "_")] = s.get("result") or {}
    return ({"vars": dict(env_obj, steps=steps_map),
             "_run_status": data.get("status"),
             "_run_name": data.get("name")}, None)


def cmd_jinja(args: argparse.Namespace) -> int:
    """Render a Jinja template against a context, using FSR's live engine.

    Three context-source flavors (combinable):
      --from-pb-execution PK           Use the {vars: ...} context from a past run
      --input FILE_OR_JSON    Load context from a JSON file or inline string
      --bind KEY=VALUE        Add/override a single value (repeatable)

    POST /api/wf/api/jinja-editor/ runs the template through the same engine
    as FSR's playbook runtime -- FSR-custom filters (`| tojson`, `| b64encode`,
    `| yaql`, …) all work. Use this to test that
    `{{ vars.steps.Get_organization.records[0].name }}` actually resolves
    against a real run before wiring it into the next step.
    """
    from probes import _env  # type: ignore
    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()

    context: dict = {}
    if args.from_pb_execution:
        env, err = _fetch_run_env(client, args.from_pb_execution)
        if err:
            print(f"--from-pb-execution {args.from_pb_execution!r}: {err}", file=sys.stderr)
            return 1
        # Strip the meta keys before sending to the engine.
        context = {k: v for k, v in (env or {}).items() if not k.startswith("_run_")}

    if args.input:
        raw = (Path(args.input).read_text() if Path(args.input).is_file() else args.input)
        try:
            inp = json.loads(raw)
        except Exception as e:  # noqa: BLE001
            print(f"--input parse failed: {e!r}", file=sys.stderr)
            return 1
        # Deep-merge: --input replaces top-level keys but doesn't blow away
        # vars.steps from --from-pb-execution unless it explicitly sets it.
        for k, v in (inp or {}).items():
            if k == "vars" and isinstance(v, dict) and isinstance(context.get("vars"), dict):
                context["vars"] = {**context["vars"], **v}
            else:
                context[k] = v

    for kv in (args.bind or []):
        if "=" not in kv:
            print(f"--bind expects KEY=VALUE, got {kv!r}", file=sys.stderr)
            return 1
        k, v = kv.split("=", 1)
        try:
            v_parsed = json.loads(v)
        except Exception:  # noqa: BLE001
            v_parsed = v  # plain string fallback
        # Dotted keys land inside vars: --bind vars.foo=1
        cur: dict = context
        parts = k.split(".")
        for p in parts[:-1]:
            cur.setdefault(p, {})
            cur = cur[p]
        cur[parts[-1]] = v_parsed

    try:
        r = client.post("/api/wf/api/jinja-editor/",
                        data={"template": args.template, "values": context})
    except Exception as e:  # noqa: BLE001
        print(f"render failed: {e!r}", file=sys.stderr)
        return 1
    if isinstance(r, dict):
        out = r.get("result") or r.get("output") or r.get("rendered") or r.get("value")
        if out is None:
            out = json.dumps(r, indent=2, default=str)
    else:
        out = str(r)
    print(out)
    return 0


def cmd_env(args: argparse.Namespace) -> int:
    """Dump the live Jinja context from a previous playbook run.

    Hits GET /api/wf/api/workflows/<pk>/?step_detail=true and rebuilds the
    `{vars: {...env, steps: {<name_underscored>: <result>}}}` shape that
    FSR's runtime exposes to templates. Mirrors the transform used by the
    Jinja editor widget (view.controller.js: step.name.split(" ").join("_")).

    Why this is useful: while building a playbook, the LLM (or the human)
    needs to know what fields are actually available at `vars.steps.<X>.Y`
    for the NEXT step. Running the playbook once and dumping its env tells
    you exactly what data shape the next step will see.

    Identifier: workflow PK (integer, e.g. 676747) or task_id (UUID).
    Pass --task-id explicitly for unambiguous UUID resolution.
    """
    from probes import _env  # type: ignore
    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()

    ident = args.pb_execution
    if args.task_id or (not ident.isdigit() and "-" in ident):
        # Resolve task_id → workflow PK via /api/wf/api/workflows/?task_id=…
        pr = client.session.get(
            client.base_url + "/api/wf/api/workflows/"
            f"?task_id={ident}&parent_wf__isnull=True&format=json&limit=1",
            verify=client.verify_ssl,
        )
        if pr.status_code != 200:
            print(f"task_id lookup failed: HTTP {pr.status_code}", file=sys.stderr)
            return 1
        members = pr.json().get("hydra:member") or []
        if not members:
            print(f"no workflow run found for task_id {ident!r}", file=sys.stderr)
            return 1
        pk_url = members[0].get("@id") or ""
        # @id is `/wf/api/workflows/<pk>/` -- needs `/api` prefix
        url = client.base_url + "/api" + pk_url + "?step_detail=true"
    else:
        url = client.base_url + f"/api/wf/api/workflows/{ident}/?step_detail=true"

    r = client.session.get(url, verify=client.verify_ssl)
    if r.status_code != 200:
        print(f"failed: HTTP {r.status_code}\n{r.text[:300]}", file=sys.stderr)
        return 1
    data = r.json()
    env_obj = data.get("env") or {}
    steps_arr = data.get("steps") or []
    steps_map: dict = {}
    for s in steps_arr:
        name = s.get("name")
        if isinstance(name, str):
            # Match the widget's transform exactly: spaces → underscores,
            # case preserved (so a step named "Get Org" becomes Get_Org).
            steps_map[name.replace(" ", "_")] = s.get("result") or {}
    values = {"vars": dict(env_obj, steps=steps_map)}
    if args.summary:
        _print_env_summary(data, env_obj, steps_arr, steps_map)
    else:
        print(json.dumps(values, indent=2, default=str))
    return 0


def cmd_mock_from_run(args: argparse.Namespace) -> int:
    """Write a successful past run's step outputs into the YAML as mock_result.

    Reads the run through pyfsr (the --instance registry alias), maps each
    executed connector / code_snippet step to its YAML step by name, and sets
    the step's ``mock_result:`` to the stored result verbatim, so downstream
    ``.data`` refs keep resolving in mock mode. Then renders every template in
    the playbook against the mocked outputs and reports refs that come out
    empty. See tooling/mock_from_run.py for the rules.
    """
    import mock_from_run as mfr

    src = Path(args.input)
    if not src.is_file():
        print(f"no such YAML file: {args.input}", file=sys.stderr)
        return 2
    text = src.read_text()
    try:
        pb_name = mfr.pick_playbook(text, args.playbook)
        yaml_steps = mfr._yaml_steps(text, pb_name)
        only = None
        if args.steps:
            only = {s.strip() for s in args.steps.split(",") if s.strip()}
        client = _instance_client(args.instance)
        if args.run == "latest":
            run = mfr.fetch_latest(client, pb_name, mfr.usable_for(yaml_steps))
        else:
            run = mfr.fetch_run(client, args.run, pb_name)
        plan = mfr.build_plan(text, pb_name, run, only=only,
                              max_items=args.max_items, redact=args.redact)
        mocked_text = mfr.write_mocks(text, pb_name, plan.mocks)
        checked, opaque, findings = mfr.render_check(mocked_text, pb_name, run, plan.mocks)
    except mfr.MockFromRunError as e:
        print(f"mock-from-run: {e}", file=sys.stderr)
        return 1

    print(f"playbook {pb_name!r} <- run {run.pk} (task {run.task_id or '-'}, "
          f"status {run.status}, {len(run.steps)} step records)", file=sys.stderr)
    for d in plan.decisions:
        mark = "+" if d.action == "mock" else "-"
        print(f"  {mark} {d.step} [{d.type}] {d.reason}", file=sys.stderr)
    print(f"mocked {len(plan.mocks)} step(s)", file=sys.stderr)
    for name, mv in plan.mocks.items():
        for note in mv.truncated:
            print(f"  ! truncated {name}: {note}", file=sys.stderr)
        if mv.replaced_existing:
            print(f"  ! replaced an existing mock_result on {name}", file=sys.stderr)
    if args.redact:
        print(f"redacted {plan.redacted} value(s) (e-mail, IPv4, bearer, secret keys)",
              file=sys.stderr)
    elif plan.sensitive_seen:
        hits = ", ".join(f"{k}={v}" for k, v in sorted(plan.sensitive_seen.items()))
        print(f"note: captured output holds sensitive-looking values ({hits}); "
              "pass --redact before committing this YAML", file=sys.stderr)

    print(f"render check: {checked} template(s) against the mocks, "
          f"{opaque} opaque read(s) not checked", file=sys.stderr)
    if not findings:
        print("  ok: every downstream ref resolves against the mocked outputs", file=sys.stderr)
    for f in findings:
        if f.unrendered:
            print(f"  ? {f.step} @ {f.location}: did not render ({f.unrendered})", file=sys.stderr)
        else:
            print(f"  ! {f.step} @ {f.location}: renders empty: {', '.join(f.empty)}"
                  f"\n      {f.template}", file=sys.stderr)

    if args.out:
        Path(args.out).write_text(mocked_text)
        print(f"wrote {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(mocked_text)
    return 0


# FSR injects these into every Jinja context; they are not authored data
# and only clutter the summary.
_SYSTEM_ENV_VARS = frozenset({
    "__schedule", "audit_info", "auth_info", "currentUser", "debug",
    "func_name", "globalMock", "last_run_at", "mockPlaybookId",
    "request", "resources", "result", "task_id", "useMockOutput",
})

# ANSI color codes for step status.
_STATUS_COLORS = {
    "finished": "32",   # green
    "failed": "31",     # red
    "terminated": "31", # red
    "skipped": "33",    # yellow
    "incipient": "90",  # gray (not yet run)
}


def _print_env_summary(data, env_obj, steps_arr, steps_map) -> None:
    """Human-friendly one-line-per-step view of a past run's Jinja context.

    Hides FSR system vars, shows playbook input params, and lists steps in
    execution order with status + value preview.
    """
    pb_name = data.get("name") or "?"
    pb_status = data.get("status") or "?"
    color = _STATUS_COLORS.get(pb_status, "1")
    print(_ansi(f"\nrun {pb_name!r} status=", "1") + _ansi(pb_status, color),
          file=sys.stderr)

    # --- input params (the useful part of vars top-level) ---
    inp = env_obj.get("input") or {}
    params = inp.get("params") or {}
    records = inp.get("records") or []
    if params:
        print(_ansi("  input.params:", "2"), file=sys.stderr)
        for k in sorted(params):
            v = params[k]
            preview = json.dumps(v, default=str)
            if len(preview) > 120:
                preview = preview[:117] + "..."
            print(f"    {k}: {preview}", file=sys.stderr)
    if records:
        print(_ansi(f"  input.records: ({len(records)} record(s))", "2"),
              file=sys.stderr)

    # --- author-set top-level vars (non-system) ---
    user_vars = {k: v for k, v in env_obj.items()
                 if k not in _SYSTEM_ENV_VARS and k != "input"}
    if user_vars:
        print(_ansi("  vars:", "2"), file=sys.stderr)
        for k in sorted(user_vars):
            preview = json.dumps(user_vars[k], default=str)
            if len(preview) > 120:
                preview = preview[:117] + "..."
            print(f"    {k}: {preview}", file=sys.stderr)

    # --- steps in execution order ---
    print(_ansi("  steps:", "2"), file=sys.stderr)
    # Sort by creation timestamp (execution order); fall back to name.
    ordered = sorted(steps_arr, key=lambda s: s.get("created") or "")
    for s in ordered:
        name = (s.get("name") or "?").replace(" ", "_")
        status = s.get("status") or "incipient"
        result = s.get("result")
        sc = _STATUS_COLORS.get(status, "90")
        if result == {} or result is None:
            preview = ""
        else:
            preview = json.dumps(result, default=str)
            if len(preview) > 120:
                preview = preview[:117] + "..."
        label = _ansi(f"{name:<32}", "0")
        st = _ansi(f"{status:<10}", sc)
        print(f"    {label} {st} {preview}", file=sys.stderr)


def _health_connectors_configs(client, name: str, version: str) -> list[tuple[str, str]]:
    """A connector's configurations as (display name, config_id) pairs.

    The definition POST carries the configuration rows (the same call pyfsr's
    connector_detail uses). The bare healthcheck endpoint keys the DEFAULT
    configuration -- so with configs that are live-but-not-default, or
    several configs in mixed health, it answers for at most one of them.
    """
    try:
        r = client.session.post(
            client.base_url
            + f"/api/integration/connectors/{name}/{version}/?format=json",
            json={}, verify=client.verify_ssl,
        )
        rows = (r.json() or {}).get("configuration") or []
    except Exception:  # noqa: BLE001 -- fall back to the default-config probe
        return []
    out = []
    for x in rows:
        cid = x.get("config_id")
        if cid:
            out.append((x.get("name") or cid, cid))
    return out


def _health_probe_config(client, name: str, version: str, config: str | None = None) -> str:
    """Probe one healthcheck endpoint (optionally one specific configuration)."""
    url = (client.base_url
           + f"/api/integration/connectors/healthcheck/{name}/{version}/")
    if config:
        url += f"?config={config}"
    r = client.session.get(url, verify=client.verify_ssl)
    if r.status_code == 404:
        return "no-config"
    return (r.json() or {}).get("status", "?")


def cmd_warmup(args: argparse.Namespace) -> int:
    """Warm a reference-catalog copy from the configured live box.

    The work is `fsr_playbooks.warmup.warm_catalog`; this only builds the client
    from .env, like the other live commands, and prints its report.
    """
    from probes import _env  # type: ignore

    from fsr_playbooks.warmup import WarmupError, warm_catalog

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    try:
        report = warm_catalog(
            _env.get_client(), args.warm_db,
            instance_label=args.label or cfg.instance_label or None,
        )
    except WarmupError as e:
        print(f"warmup refused: {e}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["committed"] and not report["errors"] else 1


def cmd_health(args: argparse.Namespace) -> int:
    """List configured-and-active connectors, with optional live healthcheck.

    Two endpoints:
      - POST /api/integration/connector_details/?configured=true&active=true
        Returns the set of connectors that have at least one configuration
        AND are active. One round-trip; the right starting point when
        deciding which connectors a playbook can actually call.
      - GET /api/integration/connectors/healthcheck/{name}/{version}/
        Per-connector live status -- {status, message, name, version,
        config_id}. status="Available" = configured + reachable;
        "Disconnected" = configured but upstream is down; 404 = no config.

    Default: list configured + active. Use --probe to also healthcheck
    each one (slower; one HTTP call per connector). For a single
    connector, pass its name as the positional arg -- that always probes.
    """
    from probes import _env  # type: ignore
    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()

    if args.connector:
        # Specific connector -- pick version from --version, or from the
        # configured-and-active listing (multiple installed versions are
        # common, e.g. hello-world ships at 1.0.4 / 1.1.0 / 1.0.5 / 1.1.1).
        version = args.version
        candidates: list[dict] = []
        if not version:
            r = client.session.post(
                client.base_url
                + "/api/integration/connector_details/?format=json&configured=true&exclude=operation&active=true",
                json={}, verify=client.verify_ssl,
            )
            rows = (r.json().get("data") or []) if r.status_code == 200 else []
            candidates = [x for x in rows if x.get("name") == args.connector]
            if not candidates:
                print(f"no configured connector named {args.connector!r}; "
                      f"pass --version to probe an unconfigured one",
                      file=sys.stderr)
                return 1
            if len(candidates) > 1 and not version:
                print(f"warning: {len(candidates)} versions of {args.connector!r} "
                      f"are configured -- pass --version to pick one. "
                      f"Probing the first.", file=sys.stderr)
            version = candidates[0].get("version")
        targets = [{"name": args.connector, "version": version}]
        do_probe = True
    else:
        r = client.session.post(
            client.base_url
            + "/api/integration/connector_details/?format=json&configured=true&exclude=operation&active=true",
            json={}, verify=client.verify_ssl,
        )
        rows = (r.json().get("data") or []) if r.status_code == 200 else []
        targets = [{"name": x.get("name"), "version": x.get("version"),
                    "label": x.get("label"), "config_count": x.get("config_count"),
                    "status_listed": x.get("status")}
                   for x in rows if x.get("name") and x.get("version")]
        do_probe = bool(args.probe)

    available, disconnected, other = [], [], []
    for t in targets:
        if do_probe:
            # Per-configuration probing. The bare endpoint answers for the
            # DEFAULT configuration only -- a lone healthy non-default config
            # read as "Disconnected" for a connector that was in fact working
            # (seen live: hunt succeeded minutes after a "Disconnected" probe).
            # With configs enumerable, probe each and report the real picture;
            # the bare default probe (and its 404/no-config) is kept for
            # connectors with no configurations to enumerate.
            try:
                if args.config:
                    states = [(args.config, _health_probe_config(client, t["name"], t["version"], args.config))]
                else:
                    configs = _health_connectors_configs(client, t["name"], t["version"])
                    if not configs:
                        states = []
                    else:
                        states = []
                        for cname, cid in configs:
                            try:
                                states.append((cname, _health_probe_config(client, t["name"], t["version"], cid)))
                            except Exception as e:  # noqa: BLE001
                                states.append((cname, f"error:{e!r}"))
                statuses = [s for _, s in states] if states else \
                    [_health_probe_config(client, t["name"], t["version"])]
                t["configs"] = states
                if "Available" in statuses:
                    status, bucket = "Available", available
                elif statuses and all(s == "Disconnected" for s in statuses):
                    status, bucket = "Disconnected", disconnected
                else:
                    status, bucket = (statuses[0] if len(statuses) == 1 else "?"), other
            except Exception as e:  # noqa: BLE001
                t["configs"] = []
                status = f"error:{e!r}"; bucket = other
            t["status"] = status
            bucket.append(t)
        else:
            t["status"] = t.get("status_listed") or "configured"
            available.append(t)

    if args.json:
        out = ({"available": available, "disconnected": disconnected, "other": other}
               if do_probe else {"configured": available})
        print(json.dumps(out, indent=2))
        return 0

    def _print(label: str, color: str, rows: list) -> None:
        if not rows: return
        print(_ansi(f"\n{label} ({len(rows)})", color))
        for r in rows:
            extra = f"  cfg={r.get('config_count')}" if r.get('config_count') is not None else ""
            cfgs = r.get("configs")
            if cfgs:
                short = {"Available": "ok", "Disconnected": "down"}
                parts = ", ".join(
                    f"{c}={short.get(s, s)}" for c, s in cfgs
                )
                extra = f"  cfg: {parts}"
            print(f"  {r['name']:<35} {r['version']:<10} {r['status']}{extra}")

    if do_probe:
        _print("Available", "32", available)
        _print("Disconnected", "33", disconnected)
        _print("Other / no-config", "2", other)
        print(_ansi(f"\n{len(available)} available · {len(disconnected)} disconnected "
                    f"· {len(other)} other", "1"), file=sys.stderr)
        return 0 if available else 1
    _print("Configured + active", "32", available)
    print(_ansi(f"\n{len(available)} configured · run with --probe to live-check each",
                "1"), file=sys.stderr)
    return 0


def cmd_run_op(args: argparse.Namespace) -> int:
    """Fire a single connector operation via /api/integration/execute/.

    Verified 2026-05-02: the workflow service dispatcher
    `wf/workflow/tasks/connector/` returns 403 for direct API-key calls
    (likely needs the workflow-internal HMAC headers). The PHP
    integration service has `/api/integration/execute/` which proxies to
    the same dispatcher with the right auth, accepts the same body
    shape, and returns `{operation, status, message, data}`.

    `--params` accepts a JSON string OR a path to a JSON file.
    """
    import sqlite3

    from probes import _env  # type: ignore

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2

    # Resolve canonical version from the store unless --version is given.
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    crow = conn.execute(
        "SELECT version FROM connectors WHERE name = ?", (args.connector,),
    ).fetchone()
    conn.close()
    if crow is None and not args.version:
        print(f"unknown connector {args.connector!r} (and no --version given)",
              file=sys.stderr)
        return 1
    version = args.version or crow["version"]

    params: dict = {}
    if args.params:
        if Path(args.params).is_file():
            params = json.loads(Path(args.params).read_text())
        else:
            params = json.loads(args.params)

    body = {
        "connector": args.connector,
        "operation": args.operation,
        "version": version,
        "config": args.config or "",
        "params": params,
    }
    client = _env.get_client()
    try:
        resp = client.post("/api/integration/execute/", body)
    except Exception as e:  # noqa: BLE001
        r = getattr(e, "response", None)
        status = getattr(r, "status_code", "?")
        text = (r.text if r is not None else str(e))[:500]
        print(f"run-op failed: HTTP {status}\n{text}", file=sys.stderr)
        return 1
    print(json.dumps(resp, indent=2) if resp is not None else "(empty response)")
    return 0


def _fetch_trigger_route_uuid(client, wf_uuid: str) -> str | None:
    """Pull `arguments.route` from the workflow's trigger step. /action
    wires the action button to a workflow via this route uuid, separate
    from the workflow uuid. None when the playbook isn't a
    cybersponse.action style (abstract_trigger has no route arg)."""
    try:
        r = client.session.get(
            client.base_url + f"/api/3/workflows/{wf_uuid}?$relationships=true",
            verify=client.verify_ssl)
    except Exception:  # noqa: BLE001
        return None
    if r.status_code != 200:
        return None
    w = r.json()
    trig_iri = w.get("triggerStep") or ""
    for s in w.get("steps") or []:
        if s.get("@id") == trig_iri or trig_iri.endswith(s.get("uuid") or ""):
            a = s.get("arguments") if isinstance(s.get("arguments"), dict) else {}
            return a.get("route")
    return None


def cmd_run_playbook(args: argparse.Namespace) -> int:
    """Manually trigger a deployed playbook via /api/triggers/1/.

    Two modes (live-verified):
      - default ("designer-run"): POST /api/triggers/1/notrigger/<route_uuid>
        body {input, request:{data:{}}, useMockOutput, globalMock}.
        Returns {task_id}. Used by the playbook designer Run button.
      - --record <module>:<uuid>: POST /api/triggers/1/action/<route_uuid>
        body {singleRecordExecution, __resource, __uuid, records:[<iri>]}.
        Used by record-context "Execute" menu (cybersponse.action triggers).

    Resolves <route_uuid> from the workflow's trigger step
    (arguments.route). Pass the playbook by name or workflow uuid.
    """
    from probes import _env  # type: ignore

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()

    wf_uuid = _resolve_workflow_ident(client, args.playbook, getattr(args, "collection", None))
    if not wf_uuid:
        print(f"no playbook matching {args.playbook!r}", file=sys.stderr)
        return 1

    input_data = {}
    if args.input:
        input_data = json.loads(
            Path(args.input).read_text() if Path(args.input).is_file()
            else args.input
        )

    # /notrigger takes the workflow uuid in the URL.
    # /action takes the trigger step's *route* uuid in the URL -- different
    # from the workflow uuid. The body's misleadingly-named `__uuid` is
    # the WORKFLOW uuid (not the record). `records[]` carries the record
    # IRI. Verified live 2026-05-03 against the FSR UI's Run-Action call.
    if args.record:
        if ":" not in args.record:
            print("--record must be <module>:<uuid>", file=sys.stderr)
            return 2
        module, rec_uuid = args.record.split(":", 1)
        route_uuid = _fetch_trigger_route_uuid(client, wf_uuid)
        if not route_uuid:
            print(f"could not find trigger.route on wf {wf_uuid[:8]} "
                  f"-- playbook trigger isn't a record-action style "
                  f"(cybersponse.action). For abstract_trigger playbooks, "
                  f"omit --record.", file=sys.stderr)
            return 1
        path = f"/api/triggers/1/action/{route_uuid}"
        body = {
            "singleRecordExecution": True,
            "__resource": module,
            "__uuid": wf_uuid,
            "records": [f"/api/3/{module}/{rec_uuid}"],
        }
    else:
        path = f"/api/triggers/1/notrigger/{wf_uuid}"
        # Trigger params (declared via `parameters: [...]` on the playbook)
        # ride in `request.data`, NOT `input`. FSR's runtime maps
        # request.data.<k> → vars.input.params.<k>. `input` is reserved
        # for the trigger record list (set automatically by /action).
        body = {
            "input": {},
            "request": {"data": input_data},
            # `useMockOutput=true` makes each step honor its arguments.mock_result;
            # `globalMock` must STAY FALSE for that to apply uniformly. With
            # globalMock=true, certain handlers (notably IngestBulkFeed) ignore
            # their mock_result and run live anyway. Verified 2026-05-04.
            "useMockOutput": bool(getattr(args, "mock", False)),
            "globalMock": False,
        }

    r = client.session.post(client.base_url + path, json=body, verify=client.verify_ssl)
    if r.status_code >= 400:
        print(f"run-playbook failed: HTTP {r.status_code}\n{r.text[:500]}",
              file=sys.stderr)
        return 1
    mode = "action" if args.record else "notrigger"
    print(f"triggered: wf={wf_uuid[:8]} mode={mode}", file=sys.stderr)
    try:
        resp = r.json()
    except Exception:  # noqa: BLE001
        resp = None
    if not args.follow:
        if resp is not None:
            print(json.dumps(resp, indent=2))
        return 0
    task_id = (resp or {}).get("task_id") if isinstance(resp, dict) else None
    if not task_id:
        print("(no task_id returned -- cannot follow; --record async fires "
              "have no task_id)", file=sys.stderr)
        return 0
    return _follow_task(client, task_id, args.follow_timeout, args.follow_interval)


def _follow_task(client, task_id: str, timeout_s: int, interval_s: int) -> int:
    """Poll /api/wf/api/workflows/?task_id=<id>&parent_wf__isnull=True
    until terminal status, then print final record. See store entry for
    /api/wf/api/workflows GET -- Django-side polling endpoint, the
    canonical run-status surface (sister historical-workflows/<id>/
    currently 500s)."""
    import time
    # Terminal statuses per workflow/0052_historical_workflow.py migration
    # (HistoricalWorkflow choices). 'rejected' is workflow-level only;
    # 'finished_with_error' is technically terminal too -- it means the run
    # completed but at least one step errored. We treat it as terminal+failed.
    terminal = {"finished", "failed", "terminated", "skipped",
                "finished_with_error", "rejected"}
    start = time.time()
    last_status = ""
    url = (client.base_url + "/api/wf/api/workflows/"
           "?format=json&limit=1&offset=0&ordering=-modified"
           f"&task_id={task_id}&parent_wf__isnull=True")
    while time.time() - start < timeout_s:
        r = client.session.get(url, verify=client.verify_ssl)
        if r.status_code != 200:
            print(f"poll failed: HTTP {r.status_code}", file=sys.stderr)
            return 1
        members = r.json().get("hydra:member") or []
        if members:
            rec = members[0]
            status = rec.get("status", "unknown")
            if status != last_status:
                print(f"  status: {status}  ({int(time.time()-start)}s)",
                      file=sys.stderr)
                last_status = status
            if status in terminal:
                if status == "finished":
                    print(json.dumps(rec, indent=2, default=str))
                    return 0
                # On non-clean terminal: surface step-level diagnostics so
                # the demo loop doesn't require manually re-running `fsrpb
                # steps <task_id>` to find the failure.
                print(_ansi(f"\nrun {status} -- step diagnostics:", "31"),
                      file=sys.stderr)
                try:
                    sr = client.session.get(
                        client.base_url
                        + f"/api/wf/api/historical-steps/?task_id={task_id}"
                          "&format=json&limit=200&ordering=created",
                        verify=client.verify_ssl,
                    )
                    items = sr.json().get("hydra:member", []) if sr.status_code == 200 else []
                except Exception:  # noqa: BLE001
                    items = []
                # The polling URL `/api/wf/api/workflows/?task_id=` trims
                # fields. Fetch the full record by PK to get `result`
                # (top-level "Error message") and embedded `steps[]` with
                # per-step status (verified via UI request 2026-05-03).
                # Note: @id is `/wf/api/workflows/<pk>/` -- needs `/api`
                # prefix to hit the actual route.
                full = rec
                pk_url = rec.get("@id") or ""
                if pk_url:
                    try:
                        fr = client.session.get(
                            client.base_url + "/api" + pk_url
                            + "?step_detail=true",
                            verify=client.verify_ssl,
                        )
                        if fr.status_code == 200:
                            full = fr.json()
                    except Exception:  # noqa: BLE001
                        pass
                top_err = full.get("result") or {}
                err_msg = (top_err.get("Error message") if isinstance(top_err, dict) else None) \
                          or full.get("errorMessage") or full.get("error")
                if err_msg:
                    print(_ansi(f"  Error message: {err_msg}", "31"), file=sys.stderr)
                wf_steps = full.get("steps") or []
                if not wf_steps and not items:
                    print(_ansi("  no per-step history; full workflow record:", "2"),
                          file=sys.stderr)
                    print(json.dumps(full, indent=2, default=str), file=sys.stderr)
                for s in wf_steps or items:
                    st = s.get("status") or "?"
                    name = (s.get("name") or "?")[:36]
                    color = "31" if st in ("failed", "finished_with_error", "terminated") \
                            else ("32" if st == "finished" else "2")
                    print(_ansi(f"  {st:<22} {name}", color), file=sys.stderr)
                    if st in ("failed", "finished_with_error"):
                        res = s.get("result") or {}
                        err = (res.get("Error message") or res.get("error")
                               or res.get("message") or json.dumps(res)[:300])
                        print(_ansi(f"    → {err}", "31"), file=sys.stderr)
                        # Show step input -- the Jinja-resolved arguments that
                        # were actually sent to the connector/sandbox.  This is
                        # the most valuable debugging data: for code_snippet
                        # steps it contains the resolved python code; for
                        # connector steps it has the operation + params.
                        inp = s.get("input")
                        if isinstance(inp, dict) and inp:
                            params = inp.get("params") or {}
                            connector = inp.get("connector")
                            operation = inp.get("operation")
                            if connector or operation:
                                print(_ansi(f"    connector: {connector} "
                                            f"operation: {operation}", "33"),
                                      file=sys.stderr)
                                if isinstance(params, dict) and params:
                                    pstr = json.dumps(params, default=str)
                                    if len(pstr) > 500:
                                        pstr = pstr[:500] + " …"
                                    print(_ansi(f"    params: {pstr}", "33"),
                                          file=sys.stderr)
                            if isinstance(params, dict) and "python_function" in params:
                                code = params["python_function"]
                                print(_ansi("    resolved code:", "33"),
                                      file=sys.stderr)
                                for line in code.splitlines():
                                    print(_ansi(f"      {line}", "33"),
                                          file=sys.stderr)
                print(file=sys.stderr)
                print(json.dumps({"task_id": task_id, "status": status,
                                  "uuid": rec.get("uuid")}, indent=2))
                return 2
        time.sleep(interval_s)
    print(f"timeout after {timeout_s}s; last status={last_status!r}",
          file=sys.stderr)
    return 1


def cmd_find(args: argparse.Namespace) -> int:
    """Find playbooks by step type, connector, operation, called-playbook, or text.

    Uses FSR's native API Platform filters:
      - steps.stepType.name=<Type>      (relational join)
      - steps.arguments$like=%<text>%   (JSON LIKE on serialized arguments)

    Filters AND together. With no filter: lists every playbook on the
    appliance -- useful for piping into grep but rarely the goal.
    """
    from probes import _env  # type: ignore

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()

    qs = ["$limit=500"]
    if args.step_type:
        qs.append(f"steps.stepType.name={args.step_type}")
    likes: list[str] = []
    # FSR's LIKE filter rejects double-quote chars in the needle, so we
    # match on the bare value. Connector + operation slugs are unique
    # enough that false positives are rare; use --text for exact JSON.
    if args.connector:
        likes.append(args.connector)
    if args.operation:
        likes.append(args.operation)
    if args.calls:
        # calls is a workflow uuid or name → resolve to uuid for IRI match
        ref_uuid = _resolve_workflow_ident(client, args.calls)
        if not ref_uuid:
            print(f"no workflow matching {args.calls!r}", file=sys.stderr)
            return 1
        likes.append(f"/api/3/workflows/{ref_uuid}")
    if args.text:
        likes.append(args.text)
    # Record-trigger graph: playbooks listening to module CREATE/UPDATE/DELETE
    # events. Combines a stepType filter with a module substring on the
    # trigger step's arguments. Side-effect map: any update_record against
    # the same module *can* fire these playbooks (filters evaluated live).
    trigger_step_types = {
        "on-create": "cybersponse.post_create",
        "on-update": "cybersponse.post_update",
        "on-delete": "cybersponse.post_delete",
        "pre-create": "cybersponse.pre_create",
        "pre-update": "cybersponse.pre_update",
        "pre-delete": "cybersponse.pre_delete",
    }
    if args.triggered_by:
        if not args.module:
            print("--triggered-by requires --module", file=sys.stderr)
            return 2
        st = trigger_step_types.get(args.triggered_by)
        if not st:
            print(f"unknown trigger kind {args.triggered_by!r}; one of "
                  f"{', '.join(trigger_step_types)}", file=sys.stderr)
            return 2
        # AND with any existing step_type filter would over-constrain; replace
        qs = [q for q in qs if not q.startswith("steps.stepType.name=")]
        qs.append(f"steps.stepType.name={st}")
        likes.append(args.module)
    for needle in likes:
        # URL-encode % as %25 and wrap with %25...%25
        from urllib.parse import quote
        qs.append(f"steps.arguments$like=%25{quote(needle, safe='')}%25")
    if args.active:
        qs.append("isActive=true")
    if args.collection:
        # Filter by parent collection name
        qs.append(f"collection.name={args.collection}")

    # --writes-to: union over the three FSR write step types in a single
    # POST /api/query/workflows call (payload-level OR, verified 2026-05-03
    # against ExpressionBuilder::logicOr in /opt/cyops-api/src/Query).
    write_step_types = ["UpdateRecord", "InsertData", "ApprovalManualInput"]
    if args.writes_to:
        body = {
            "logic": "AND",
            "filters": [
                {"logic": "OR", "filters": [
                    {"field": "steps.stepType.name", "operator": "eq", "value": st}
                    for st in write_step_types
                ]},
                {"field": "steps.arguments", "operator": "like",
                 "value": f"%{args.writes_to}%"},
            ] + [
                {"field": "steps.arguments", "operator": "like",
                 "value": f"%{n}%"} for n in likes
            ],
        }
        if args.active:
            body["filters"].append(
                {"field": "isActive", "operator": "eq", "value": True}
            )
        if args.collection:
            body["filters"].append(
                {"field": "collection.name", "operator": "eq", "value": args.collection}
            )
        r = client.session.post(
            client.base_url + "/api/query/workflows?$limit=500",
            json=body, verify=client.verify_ssl,
        )
        if r.status_code != 200:
            print(f"failed: HTTP {r.status_code}\n{r.text[:300]}", file=sys.stderr)
            return 1
        data = r.json()
        members = data.get("hydra:member", [])
        total = data.get("hydra:totalItems", len(members))
    else:
        url = client.base_url + "/api/3/workflows?" + "&".join(qs)
        r = client.session.get(url, verify=client.verify_ssl)
        if r.status_code != 200:
            print(f"failed: HTTP {r.status_code}\n{r.text[:300]}", file=sys.stderr)
            return 1
        data = r.json()
        members = data.get("hydra:member", [])
        total = data.get("hydra:totalItems", len(members))

    # Resolve collection IRI -> name for grouping (one extra GET per
    # distinct collection; cheap because there are usually few).
    coll_name_by_iri: dict[str, str] = {}
    for m in members:
        ci = m.get("collection")
        ci = ci if isinstance(ci, str) else ""
        if ci and ci not in coll_name_by_iri:
            try:
                coll_name_by_iri[ci] = client.get(ci).get("name", ci)
            except Exception:  # noqa: BLE001
                coll_name_by_iri[ci] = ci

    if args.json:
        out = [{
            "name": m.get("name"),
            "uuid": m.get("uuid"),
            "isActive": m.get("isActive"),
            "collection": coll_name_by_iri.get(m.get("collection") or "", ""),
            "tag": m.get("tag"),
        } for m in members]
        print(json.dumps({"total": total, "results": out}, indent=2))
        return 0

    # Group by collection for the "what products are impacted" view.
    by_coll: dict[str, list[dict]] = {}
    for m in members:
        cn = coll_name_by_iri.get(m.get("collection") or "", "(no collection)")
        by_coll.setdefault(cn, []).append(m)
    print(f"{total} playbook(s) matched across {len(by_coll)} collection(s)\n")
    for cn in sorted(by_coll):
        wfs = by_coll[cn]
        print(f"{cn}  ({len(wfs)})")
        for m in sorted(wfs, key=lambda x: x.get("name", "")):
            flag = "" if m.get("isActive") else "  [inactive]"
            print(f"  - {m.get('name','?')}{flag}  {m.get('uuid','')}")
        print()
    return 0


def cmd_triggers(args: argparse.Namespace) -> int:
    """List manual-trigger playbooks via /api/workflows/actions.

    This is the same API the FSR UI uses to populate a record's
    right-click "Execute" menu -- manual-trigger playbooks (cybersponse.action
    start step) optionally scoped to a module.
    """
    from probes import _env  # type: ignore

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()
    qs = ["$limit=250", "$relationships=true", "$triggerOnly=true"]
    if not args.inactive:
        qs.append("isActive=true")
    if args.module:
        qs.append(f"type={args.module}")
    r = client.session.get(
        client.base_url + "/api/workflows/actions?" + "&".join(qs),
        verify=client.verify_ssl,
    )
    if r.status_code != 200:
        print(f"failed: HTTP {r.status_code}\n{r.text[:400]}", file=sys.stderr)
        return 1
    data = r.json()
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    members = data.get("hydra:member", [])
    total = data.get("hydra:totalItems", len(members))
    label = args.module or "all modules"
    print(f"{total} manual-trigger playbook(s) for {label}\n")
    for m in members:
        ts_iri = m.get("triggerStep") or ""
        ts_uuid = ts_iri.rsplit("/", 1)[-1] if isinstance(ts_iri, str) else ""
        ts_args = {}
        for st in (m.get("steps") or []):
            if isinstance(st, dict) and st.get("uuid") == ts_uuid:
                ts_args = st.get("arguments") or {}
                break
        title = ts_args.get("title") or m.get("name", "?")
        resources = ts_args.get("resources") or []
        params_list = m.get("parameters") or []
        route = ts_args.get("route") or ""
        wf_uuid = (m.get("@id") or "").rsplit("/", 1)[-1]
        flag_active = "" if m.get("isActive") else " [inactive]"
        flag_single = " [single-record]" if ts_args.get("singleRecordExecution") else ""
        flag_norec = " [no-record]" if ts_args.get("noRecordExecution") else ""
        print(f"  {title}{flag_active}{flag_single}{flag_norec}")
        print(f"    workflow: {wf_uuid}  name: {m.get('name','')!r}")
        if resources:
            print(f"    resources: {', '.join(resources)}")
        if params_list:
            print(f"    parameters: {', '.join(params_list)}")
        if wf_uuid:
            print(f"    trigger: POST /api/triggers/1/notrigger/{wf_uuid}")
        if route:
            print(f"    route: {route}  (in trigger step args; not used in URL)")
        print()
    return 0


def _ansi(s: str, code: str) -> str:
    if not sys.stdout.isatty():
        return s
    return f"\033[{code}m{s}\033[0m"


def _human_age(iso_ts: str) -> str:
    """Convert an ISO-8601 timestamp into a short relative age (e.g. '12s', '4m', '3h')."""
    if not iso_ts:
        return "?"
    from datetime import datetime, timezone
    try:
        # Strip microsecond fractions beyond 6 digits + 'Z' → +00:00
        ts = iso_ts.rstrip("Z").split(".")
        head = ts[0]
        frac = (ts[1][:6] if len(ts) > 1 else "0").ljust(6, "0")
        dt = datetime.fromisoformat(head + "." + frac).replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return "?"
    delta = (datetime.now(timezone.utc) - dt).total_seconds()
    for unit, secs in [("d", 86400), ("h", 3600), ("m", 60)]:
        if delta >= secs:
            return f"{int(delta // secs)}{unit}"
    return f"{int(delta)}s"


def _resolve_workflow_pk(client, *, task_id: str | None = None,
                         input_pk: int | None = None) -> int | None:
    """Resolve the integer workflow pk needed for manual-input PUT.

    Try task_id first; otherwise look up by manual-wf-input id (which
    requires fetching the run that owns it -- we use the encrypted token
    field on the input record as a hint to find the awaiting run).
    """
    if task_id:
        r = client.session.get(
            client.base_url + "/api/wf/api/workflows/"
            f"?task_id={task_id}&parent_wf__isnull=True&format=json&limit=1",
            verify=client.verify_ssl,
        )
        members = r.json().get("hydra:member") or []
        if members:
            return int(members[0]["@id"].rstrip("/").split("/")[-1])
    if input_pk is not None:
        # Find the most-recently-modified awaiting run; in practice the
        # input was just queued so it's the latest.
        r = client.session.get(
            client.base_url + "/api/wf/api/workflows/"
            "?status=awaiting&parent_wf__isnull=True&ordering=-modified"
            "&format=json&limit=10",
            verify=client.verify_ssl,
        )
        members = r.json().get("hydra:member") or []
        if members:
            return int(members[0]["@id"].rstrip("/").split("/")[-1])
    return None


def _list_pending_inputs(client) -> list[dict]:
    # `limit` is required; without it the endpoint 500s. Use a large
    # value to fetch all pendings in one call.
    r = client.session.post(
        client.base_url + "/api/wf/api/manual-wf-input/list_wfinput/"
        "?format=json&limit=200",
        json={}, verify=client.verify_ssl,
    )
    if r.status_code != 200:
        raise RuntimeError(f"list_wfinput failed: {r.status_code} {r.text[:200]}")
    return r.json().get("hydra:member") or []


def cmd_inputs_list(args: argparse.Namespace) -> int:
    """Show pending manual_input prompts (paused playbook runs awaiting response)."""
    from probes import _env  # type: ignore
    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()
    items = _list_pending_inputs(client)
    if args.json:
        print(json.dumps(items, indent=2, default=str))
        return 0
    if not items:
        print("no pending manual inputs", file=sys.stderr)
        return 0

    rows = []
    for inp in items:
        rows.append({
            "id": inp.get("id"),
            "age": _human_age(inp.get("created", "")),
            "type": "approval" if inp.get("is_approval") else (inp.get("type") or "?"),
            "title": (inp.get("title") or "(untitled)")[:55],
            "owner": "self" if (inp.get("assignment_type") == "none") else (inp.get("assignment_type") or "?"),
        })

    widths = {k: max(len(k.upper()), max(len(str(r[k])) for r in rows)) for k in rows[0]}
    header = "  ".join(_ansi(k.upper().ljust(widths[k]), "1;36") for k in rows[0])
    print(header)
    print(_ansi("  ".join("─" * widths[k] for k in rows[0]), "2"))
    for r in rows:
        line = "  ".join(str(r[k]).ljust(widths[k]) for k in r)
        print(line)
    print(_ansi(f"\n{len(items)} pending  ·  fsrpb inputs respond <id>", "2"),
          file=sys.stderr)
    return 0


def cmd_inputs_show(args: argparse.Namespace) -> int:
    """Show the full schema + button options for a pending input."""
    from probes import _env  # type: ignore
    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()
    r = client.session.post(
        client.base_url + f"/api/wf/api/manual-wf-input/{args.id}/retrieve_wfinput/?format=json",
        json={}, verify=client.verify_ssl,
    )
    if r.status_code != 200:
        print(f"failed: HTTP {r.status_code}\n{r.text[:300]}", file=sys.stderr)
        return 1
    rec = r.json()
    if args.json:
        print(json.dumps(rec, indent=2, default=str))
        return 0

    schema = (rec.get("input") or {}).get("schema") or {}
    title = schema.get("title") or rec.get("title") or "(untitled)"
    desc = schema.get("description") or ""
    rmap = rec.get("response_mapping") or {}
    options = rmap.get("options") or []
    ivars = schema.get("inputVariables") or []

    print(_ansi(title, "1") + _ansi(f"   #{rec.get('id')}", "2"))
    if desc:
        # strip simple HTML tags for readability
        import re
        clean = re.sub(r"<[^>]+>", " ", desc).strip()
        clean = re.sub(r"\s+", " ", clean)
        print(_ansi(clean[:200] + ("…" if len(clean) > 200 else ""), "2"))
    print()

    if ivars:
        print(_ansi("INPUT VARIABLES", "1;36"))
        for v in ivars:
            req = " (required)" if v.get("required") else ""
            default = f"  default={v.get('default')!r}" if v.get("default") not in (None, "") else ""
            print(f"  {v.get('name','?'):20s} {v.get('type','?'):10s} {v.get('label','')!r}{req}{default}")
        print()
    if options:
        print(_ansi("OPTIONS", "1;36"))
        for o in options:
            star = " ★" if o.get("primary") else ""
            print(f"  - {o.get('option','?')}{star}")
        print()
    print(_ansi(f"Respond:  fsrpb inputs respond {rec.get('id')} "
                f"--option '{(options[0].get('option') if options else 'OK')}'"
                + (" --vars '{...}'" if ivars else ""), "2"))
    return 0


def cmd_inputs_respond(args: argparse.Namespace) -> int:
    """Submit a response to a pending manual_input and resume the run.

    Canonical mechanism (per fsr_src/app.unmin.js:52478 + 37731):
      POST /api/wf/api/workflows/<wf_pk>/wfinput_resume/
      Body: {
        input:            {<var_name>: <value>, ...},   # inputVariables
        step_iri:         "<chosen option's step_iri>", # routing
        step_id:          <int>,                         # from list_wfinput
        manual_input_id:  <int>,                         # the pending input pk
        approved:         true|false,                    # only when is_approval
        user:             "/api/3/people/<uuid>"         # auth context (optional)
      }

    Earlier we used PUT /manual-wf-input/<pk>/ which returns 200 but
    does NOT actually resume the run -- it only updates the record.
    """
    from probes import _env  # type: ignore
    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()

    # Fetch the input + schema so we can validate the user's response
    rr = client.session.post(
        client.base_url + f"/api/wf/api/manual-wf-input/{args.id}/retrieve_wfinput/?format=json",
        json={}, verify=client.verify_ssl,
    )
    if rr.status_code != 200:
        print(f"input #{args.id} not pending: HTTP {rr.status_code}", file=sys.stderr)
        return 1
    rec = rr.json()
    step_id = rec.get("step_id")
    rmap = rec.get("response_mapping") or {}
    options = rmap.get("options") or []
    schema = (rec.get("input") or {}).get("schema") or {}
    ivars = schema.get("inputVariables") or []

    # Resolve the chosen option (must match one of response_mapping.options).
    chosen_option = None
    if args.option:
        valid = [o.get("option") for o in options]
        if valid and args.option not in valid:
            print(f"unknown option {args.option!r}; valid: "
                  f"{', '.join(repr(v) for v in valid)}", file=sys.stderr)
            return 2
        chosen_option = next((o for o in options if o.get("option") == args.option), None)
    if chosen_option is None and options:
        chosen_option = next((o for o in options if o.get("primary")), options[0])
    if not chosen_option and options:
        print("no --option given and no default; "
              "use --option <label>", file=sys.stderr)
        return 2

    # inputVariable values
    iv_values = {}
    if args.vars:
        iv_values = json.loads(args.vars)
    missing = [v["name"] for v in ivars if v.get("required")
               and v["name"] not in iv_values]
    if missing:
        print(f"required inputVariables missing: {', '.join(missing)}; "
              f"pass --vars '{{...}}'", file=sys.stderr)
        return 2

    wf_pk = _resolve_workflow_pk(client, task_id=args.task_id, input_pk=int(args.id))
    if not wf_pk:
        print("could not resolve workflow pk; pass --task-id from the trigger response",
              file=sys.stderr)
        return 1

    body: dict = {
        "input": iv_values,
        "step_iri": (chosen_option or {}).get("step_iri"),
        "step_id": step_id,
        "manual_input_id": int(args.id),
    }
    if rec.get("is_approval"):
        body["approved"] = bool((chosen_option or {}).get("primary"))

    pr = client.session.post(
        client.base_url + f"/api/wf/api/workflows/{wf_pk}/wfinput_resume/?format=json",
        json=body, verify=client.verify_ssl,
    )
    if pr.status_code != 200:
        print(f"resume failed: HTTP {pr.status_code}\n{pr.text[:300]}", file=sys.stderr)
        return 1
    label = (chosen_option or {}).get("option", "?")
    print(_ansi(f"✓ resumed input #{args.id} → workflow {wf_pk} "
                f"(picked {label!r})", "32"), file=sys.stderr)
    if args.json:
        print(json.dumps(pr.json(), indent=2, default=str))
    return 0


def cmd_steps(args: argparse.Namespace) -> int:
    """Inspect every step of a playbook run by task_id.

    Reads /api/wf/api/historical-steps/?task_id=<id> (the only filter
    field actually wired on this endpoint per workflow.filtersets.
    HistoricalStepFilterSet.base_filters: id, name, func, status,
    task_id, initial, template_iri). Prints each step's name + status,
    plus its `result`/`input` JSONFields when --verbose.
    """
    from probes import _env  # type: ignore
    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()
    r = client.session.get(
        client.base_url + f"/api/wf/api/historical-steps/?task_id={args.task_id}"
        f"&format=json&limit=200&ordering=created",
        verify=client.verify_ssl,
    )
    if r.status_code != 200:
        print(f"failed: HTTP {r.status_code}", file=sys.stderr)
        return 1
    items = r.json().get("hydra:member", [])
    if args.json:
        print(json.dumps(items, indent=2, default=str))
        return 0
    if not items:
        print(f"no steps for task {args.task_id}", file=sys.stderr)
        return 1
    failed = 0
    rows = []
    for s in items:
        rows.append({
            "step": (s.get("name") or "?")[:38],
            "status": s.get("status") or "?",
            "func": s.get("func") or "",
            "ms": _step_duration_ms(s),
        })
        if s.get("status") in ("failed", "finished_with_error", "terminated"):
            failed += 1
    widths = {k: max(len(k.upper()), max(len(str(r[k])) for r in rows)) for k in rows[0]}
    print("  ".join(_ansi(k.upper().ljust(widths[k]), "1;36") for k in rows[0]))
    print(_ansi("  ".join("─" * widths[k] for k in rows[0]), "2"))
    for r in rows:
        line = "  ".join(str(r[k]).ljust(widths[k]) for k in r)
        if r["status"] in ("failed", "finished_with_error", "terminated"):
            line = _ansi(line, "31")
        elif r["status"] == "skipped":
            line = _ansi(line, "2")
        print(line)
    if args.verbose:
        print()
        for s in items:
            inp = s.get("input") or {}
            res = s.get("result") or {}
            args_ = s.get("args") or {}
            if not (inp or res or args_):
                continue
            print(_ansi(f"\n-- {s.get('name')} ({s.get('status')})", "1"))
            if args_: print(f"  args:   {json.dumps(args_, default=str)[:400]}")
            if inp:   print(f"  input:  {json.dumps(inp, default=str)[:400]}")
            if res:   print(f"  result: {json.dumps(res, default=str)[:400]}")
    print(_ansi(f"\n{len(items)} steps  ·  {failed} failed", "2"), file=sys.stderr)
    return 0 if failed == 0 else 2


def _step_duration_ms(s: dict) -> str:
    """Compute duration from started/completed; return '?' if not yet finished."""
    if not (s.get("started") and s.get("completed")):
        return "?"
    from datetime import datetime
    try:
        a = datetime.fromisoformat(s["started"].rstrip("Z").split(".")[0])
        b = datetime.fromisoformat(s["completed"].rstrip("Z").split(".")[0])
        return f"{int((b - a).total_seconds() * 1000)}"
    except Exception:  # noqa: BLE001
        return "?"


def cmd_status(args: argparse.Namespace) -> int:
    """List recent import_jobs with their state -- sanity check after a push."""
    from probes import _env  # type: ignore

    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()
    resp = client.get("/api/3/import_jobs", params={"$limit": args.limit})
    rows = resp.get("hydra:member", []) if isinstance(resp, dict) else []
    if not rows:
        print("no import_jobs found", file=sys.stderr)
        return 0
    for j in rows:
        status = j.get("status") or "?"
        progress = j.get("progressPercent")
        progress_s = f"{progress}%" if progress is not None else ""
        print(
            f"{j.get('uuid','')[:8]}  {(j.get('type') or '?'):<20}  "
            f"{status:<22}  {progress_s:<6}  "
            f"{j.get('currentlyImporting') or ''}"
        )
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    """Diagnose a failed playbook run by re-rendering each step's
    arguments against the run's actual `vars` env. Pure read; mutates
    nothing on the FSR. Pairs with `fsrpb runs` to find the pb_execution
    id of a failure."""
    text = Path(args.yaml).read_text()
    from fsr_playbooks.mcp_server import diagnose_yaml_against_pb_execution
    out = diagnose_yaml_against_pb_execution(text, args.pb_execution)
    if args.json:
        print(json.dumps(out, indent=2, default=str))
        return 0 if out.get("ok") else 1
    if not out.get("ok") and "code" in out and "step_diagnostics" not in out:
        print(f"FAIL [{out.get('code')}] {out.get('message')}", file=sys.stderr)
        return 1
    print(f"run_status: {out.get('run_status')!r}", file=sys.stderr)
    for d in out.get("step_diagnostics", []):
        tag = "OK  " if d.get("ok") else "FAIL"
        print(f"  {tag} [{d.get('code')}] {d['step']!r} {d['arg_path']}",
              file=sys.stderr)
        if not d.get("ok"):
            print(f"       template: {d['template']!r}", file=sys.stderr)
            if "message" in d:
                print(f"       message:  {d['message']}", file=sys.stderr)
    for h in out.get("hints", []):
        print(f"\nhint: {h}", file=sys.stderr)
    return 0 if out.get("ok") else 1


def cmd_picklist(args: argparse.Namespace) -> int:
    """Picklist exploration / resolution against the live FSR.

    Subcommands:
      list                       -- every picklist `listName.name`
      show <name>                -- items of one picklist
      for-field <module> <field> -- auto-discover picklist behind a field
      resolve <value> [--name]   -- friendly value -> IRI
    """
    sub = args.picklist_cmd
    if sub == "list":
        from fsr_playbooks.mcp_server import list_picklists
        out = list_picklists()
    elif sub == "show":
        from fsr_playbooks.mcp_server import get_picklist
        out = get_picklist(args.name)
    elif sub == "for-field":
        from fsr_playbooks.mcp_server import picklist_for_field
        out = picklist_for_field(args.module, args.field)
    elif sub == "resolve":
        from fsr_playbooks.mcp_server import resolve_picklist_value
        out = resolve_picklist_value(
            value=args.value,
            picklist_name=args.name, module=args.module, field=args.field,
        )
    else:
        print(f"unknown picklist subcommand {sub!r}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, default=str))
    return 0 if not out.get("error") else 1


def cmd_jinja_filter(args: argparse.Namespace) -> int:
    """Search the jinja filter catalog and (optionally) show real
    corpus examples. Pure local DB read."""
    from fsr_playbooks.mcp_server import find_jinja_filter, get_filter_examples
    if args.examples:
        out = get_filter_examples(args.query, limit=args.limit)
    else:
        out = find_jinja_filter(args.query, limit=args.limit)
    print(json.dumps(out, indent=2, default=str))
    return 0 if isinstance(out, list) or not out.get("error") else 1


def cmd_search(args: argparse.Namespace) -> int:
    """FTS over the live playbook corpus. Same as `find` but a single
    one-positional shorthand for `search_playbooks(q)`."""
    from fsr_playbooks.mcp_server import search_playbooks
    out = search_playbooks(args.query, limit=args.limit)
    if args.json:
        print(json.dumps(out, indent=2, default=str))
        return 0
    for hit in out:
        print(f"  {hit.get('name', '?')}  ({hit.get('collection', '?')})",
              file=sys.stderr)
        snip = hit.get("snippet", "")
        if snip:
            print(f"    {snip[:140]}", file=sys.stderr)
    return 0


def cmd_recipe(args: argparse.Namespace) -> int:
    """Recipe lookup. `fsrpb generate-recipe` mints; this reads back."""
    sub = args.recipe_cmd
    if sub == "find":
        from fsr_playbooks.mcp_server import find_recipe
        out = find_recipe(query=args.query or "", kind=args.kind,
                          limit=args.limit)
    elif sub == "show":
        from fsr_playbooks.mcp_server import find_recipe
        rs = find_recipe(query=args.name, limit=1)
        out = (rs["recipes"][0] if rs.get("recipes")
               else {"error": f"no recipe named {args.name!r}"})
    else:
        print(f"unknown recipe subcommand {sub!r}", file=sys.stderr)
        return 2
    if args.yaml and isinstance(out, dict) and out.get("yaml_template"):
        print(out["yaml_template"])
        return 0
    print(json.dumps(out, indent=2, default=str))
    return 0 if not (isinstance(out, dict) and out.get("error")) else 1


def cmd_demo_prep(args: argparse.Namespace) -> int:
    """Reset the configured FSR to a known demo state.

    Wraps `probe_cleanup` to delete leftover `fsrpb` test collections
    (`Compiler Demo*`, `*__fsrpb_probe__*`, `Compiler Examples*`) and
    any extra glob the user passes via `--pattern`. Gated on the same
    `FSR_ALLOW_E2E=true` envvar the probe enforces -- accidental import
    can't run this.
    """
    if os.environ.get("FSR_ALLOW_E2E", "").lower() not in (
        "1", "true", "yes",
    ):
        print("FSR_ALLOW_E2E not set -- refusing to mutate the live FSR. "
              "Set FSR_ALLOW_E2E=true and re-run.", file=sys.stderr)
        return 2
    extra = list(args.pattern or [])
    if extra:
        # Append user-provided globs to probe_cleanup's defaults
        # (the env var is the documented hand-off the probe already
        # honors at probe_cleanup.py:67).
        os.environ["FSRPB_CLEANUP_PATTERNS"] = ",".join(extra)
    from probes import probe_cleanup
    return probe_cleanup.main()


def cmd_matrix(args: argparse.Namespace) -> int:
    """One entry point over the eval harness: `matrix --lane screen|confirm`.

    This is a resolver, not a second harness. It turns a lane + a corpus slice
    into exactly the flags `evals` already takes, prints what it resolved
    BEFORE spending anything, and stamps the lane name into the matrix so the
    differ can refuse a screen-vs-confirm diff by name.

    Everything it can do was already possible by hand -- and that was the
    problem: the routing gate, the investigation calibration and the
    enhance-delivery gate each carried their own provider default, their own
    substrate, and their own idea of the corpus, so no two of their numbers
    were comparable.
    """
    from evals.lanes import LaneError, resolve

    try:
        plan = resolve(lane=args.lane, mode=args.mode, tasks=args.tasks,
                       allow_live=args.live_ok)
    except LaneError as e:
        print(str(e), file=sys.stderr)
        return 2

    # Say what will run before it runs. A lane run is minutes long; finding out
    # afterwards that it took the wrong substrate wastes the whole thing.
    # Load .env first (setdefault, idempotent) so the header can name the
    # CONCRETE model -- FRANK_MODEL usually lives there.
    from probes import _env  # type: ignore
    _env._load_dotenv()
    print(f"▶ matrix: {plan.describe()}", file=sys.stderr)

    # The lane rides in the environment because `run_matrix` records it, and
    # `run_matrix` is reachable from the plain `evals` path too.
    os.environ["EVAL_LANE"] = plan.lane.name

    ev = argparse.Namespace(
        models=plan.lane.models,
        tasks=",".join(plan.tasks),
        repeat=args.repeat,
        live=plan.lane.live,
        offline=plan.lane.offline,
        bundle=plan.lane.bundle,
        json=args.json,
        save=True,          # a lane run that is not archived cannot be diffed
        replay=None,
        baseline=args.baseline,
        list_runs=False,
    )
    return cmd_evals(ev)


def cmd_agreement(args: argparse.Namespace) -> int:
    """Publish the screen-vs-confirm agreement number (B3).

    Not a diff. `evals --baseline` refuses to compare two runs whose
    substrates disagree; here they are supposed to, and what is compared is
    the VERDICT each lane reached per task. The output names the tasks where
    the free lane failed to predict the paid one -- the only tasks a paid run
    is ever needed for again.
    """
    from evals.agreement import (
        AgreementError,
        agree,
        list_screens,
        load_screen,
        render_agreement,
    )
    if args.list_screens:
        runs = list_screens()
        if not runs:
            print("no archived screen (--repeat) runs", file=sys.stderr)
            return 0
        for r in runs:
            print(r)
        return 0
    if not (args.screen and args.confirm):
        print("both --screen <run_id> and --confirm <run_id> are required "
              "(see --list-screens)", file=sys.stderr)
        return 2
    try:
        rep = agree(load_screen(args.screen), load_screen(args.confirm))
    except (AgreementError, FileNotFoundError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(rep, indent=2, default=str))
    else:
        print(render_agreement(rep))
    # Exit non-zero on a disagreement so this can gate a milestone: a dropping
    # agreement number is the signal to re-screen, and it is the only honest
    # justification for spending tokens on the paid lane.
    return 1 if rep["agreement"] is None or rep["disagreements"] else 0


def cmd_evals(args: argparse.Namespace) -> int:
    """Run the LLM-evaluation harness over the task corpus.

    Prints a per-cell score table (Compiles / Runs / Works / gold byte-
    equal) plus per-model totals.
    Use `--json` to capture the full matrix for archiving.
    """
    from evals.harness import (
        delta_vs,
        list_runs,
        load_run,
        render_delta,
        render_text,
        run_matrix,
        save_run,
    )

    # Providers read their config straight off os.environ. A shell that exports
    # only *some* of a provider's vars (e.g. FRANK_BASE_URL + FRANK_API_KEY but
    # not FRANK_MODEL) otherwise ERRs every cell at provider init, which reads
    # as "the model scored 0" rather than "the harness was misconfigured".
    from probes import _env  # type: ignore
    _env._load_dotenv()
    # `--offline` is the flag form of EVAL_OFFLINE=1. Set BEFORE the dotenv
    # credentials get a chance to matter -- run_matrix strips them, but a
    # provider preflight below must not build a live client either.
    if getattr(args, "offline", False):
        os.environ["EVAL_OFFLINE"] = "1"
    # Which RECORDS the offline run can read. Without a bundle the record
    # surface answers every read empty-but-ok, and the investigation fixtures
    # measure an agent triaging an empty box.
    if getattr(args, "bundle", None):
        os.environ["EVAL_FIXTURE_BUNDLE"] = args.bundle
    if args.list_runs:
        runs = list_runs()
        if not runs:
            print("no archived eval runs", file=sys.stderr)
            return 0
        for r in runs:
            print(r)
        return 0
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    task_filter = ([t.strip() for t in args.tasks.split(",")]
                   if args.tasks else None)

    # Preflight the providers. run_matrix fans a provider-init failure out into
    # one 0/0 row PER TASK, so a missing env var renders as "the model scored
    # zero across the corpus" -- a misconfiguration wearing the costume of a
    # result. Refuse up front instead, and say which var is missing.
    from evals.providers import get_provider
    unusable = []
    for name in models:
        if name == "gold":
            continue  # needs a gold_lookup the harness builds; nothing to check
        try:
            get_provider(name)
        except Exception as e:  # noqa: BLE001
            unusable.append((name, e))
    if unusable:
        for name, err in unusable:
            print(f"provider {name!r} is not usable: {err}", file=sys.stderr)
        print("\nrefusing to run: a provider that cannot start would be scored "
              "0/0 on every task, which is indistinguishable from a real "
              "failing result.", file=sys.stderr)
        return 2
    if args.repeat and args.repeat > 1:
        from evals.agreement import save_screen
        from evals.harness import render_screen, screen_models
        screen = screen_models(model_names=models, task_names=task_filter,
                               repeats=args.repeat, live=args.live)
        if args.json:
            print(json.dumps(screen, indent=2, default=str))
        else:
            print(render_screen(screen))
        # ALWAYS archived, not only under --save. A repeat run is the only
        # run whose number is trustworthy enough to publish, and it used to be
        # the only one that could not be: --save was silently ignored on this
        # path, so the lane-agreement report had nothing on disk to read.
        print(f"\narchived screen: {save_screen(screen)}", file=sys.stderr)
        return 0 if any(v == "consistent"
                        for v in screen["verdicts"].values()) else 1
    if args.replay:
        from evals.harness import replay_run
        matrix = replay_run(args.replay, task_filter)
        if args.json:
            print(json.dumps(matrix, indent=2, default=str))
        else:
            print(render_text(matrix))
        print(f"\nreplayed {args.replay} against the CURRENT graders -- the "
              f"agent's behavior is whatever it was at capture time",
              file=sys.stderr)
        for g in matrix.get("replay_gaps") or []:
            print(f"  NOT re-graded -- {g}", file=sys.stderr)
        if args.save:
            print(f"archived: {save_run(matrix)}", file=sys.stderr)
        return 0

    # Checkpoint every finished row. `save_run` writes only after the whole
    # matrix completes, so without this a crash in the last task discards the
    # entire run -- 74 minutes and 33 scored tasks were lost that way once.
    # Always on: the cost is one appended line per task.
    from evals.harness import CRASH_LOG, recover_rows  # noqa: F401
    CRASH_LOG.parent.mkdir(parents=True, exist_ok=True)
    if CRASH_LOG.exists():
        CRASH_LOG.unlink()

    try:
        matrix = run_matrix(
            model_names=models, task_names=task_filter, live=args.live,
            checkpoint_path=CRASH_LOG,
        )
    except BaseException:
        # Includes KeyboardInterrupt: an interrupted run should still tell you
        # where its results went rather than leaving them to be found later.
        done = recover_rows(CRASH_LOG) if CRASH_LOG.exists() else []
        if done:
            print(f"\nrun did not complete -- {len(done)} scored task(s) "
                  f"checkpointed to {CRASH_LOG}", file=sys.stderr)
            print("recover with: evals.harness.recover_rows(<that path>)",
                  file=sys.stderr)
        raise

    run_dir = None
    if args.save or args.baseline:
        run_dir = save_run(matrix)
        matrix["run_id"] = run_dir.name
        # Fold the crash log into the run dir so the artifact is self-contained.
        try:
            CRASH_LOG.replace(run_dir / "rows.jsonl")
        except OSError:
            pass

    if args.json:
        print(json.dumps(matrix, indent=2, default=str))
    else:
        print(render_text(matrix))

    if run_dir is not None:
        print(f"\narchived: {run_dir}", file=sys.stderr)

    if args.baseline:
        try:
            prior = load_run(args.baseline)
        except FileNotFoundError as e:
            print(f"warning: {e}", file=sys.stderr)
        else:
            delta = delta_vs(prior, matrix)
            print()
            print(render_delta(delta))
            if not (delta.get("substrate") or {}).get("comparable", True):
                # Refused, not failed-on-regression: there is no honest
                # regression verdict to give across incomparable runs, and
                # returning 0 here would let a gate go green on a diff nobody
                # could read.
                print("\nREFUSED: baseline is not comparable to this run "
                      "(see above). No regression verdict was computed.",
                      file=sys.stderr)
                return 1
            regressed = [c for c in delta["cells"]
                         if c.get("status") == "regressed"]
            if regressed:
                print(f"\nFAIL: {len(regressed)} task(s) regressed vs "
                      f"baseline {args.baseline}", file=sys.stderr)
                for c in regressed:
                    print(f"  {c['model']}/{c['task']}: "
                          f"{c['before']:.0%} -> {c['after']:.0%}",
                          file=sys.stderr)
                return 1

    any_progress = any(s.get("score", 0) > 0
                       for s in matrix["summary"].values())
    return 0 if any_progress else 1


def cmd_chat_drive(args: argparse.Namespace) -> int:
    """Drive ONE scenario through the live connector's chat_turn, score it,
    render-validate it, and print a one-screen verdict (Chat Intelligence Plan
    Track A1/A2). Thin shim over `evals.chat_drive.run`."""
    from evals import chat_drive

    record = args.record
    if record:
        p = Path(record)
        record = json.loads(p.read_text()) if p.exists() else json.loads(record)

    return chat_drive.run(
        task_name=args.task, message=args.message, intent=args.intent,
        record=record, version=args.version, config=args.config,
        capture_fixture=args.capture_fixture, as_json=args.json,
    )


def cmd_assert(args: argparse.Namespace) -> int:
    """Run declarative outcome assertions against the live FSR.

    Reads a JSON list of assertions (file path, `-` for stdin, or
    inline JSON) and dispatches to the assert_playbook_outcome MCP
    tool. Exit 0 if all pass, 1 otherwise.
    """
    raw = args.input
    if raw == "-":
        payload = sys.stdin.read()
    elif raw.lstrip().startswith("[") or raw.lstrip().startswith("{"):
        payload = raw
    else:
        payload = Path(raw).read_text()
    try:
        assertions = json.loads(payload)
    except json.JSONDecodeError as e:
        print(f"failed to parse assertions JSON: {e}", file=sys.stderr)
        return 2
    if isinstance(assertions, dict):
        assertions = [assertions]
    from fsr_playbooks.mcp_server import assert_playbook_outcome
    result = assert_playbook_outcome(assertions)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1
    if "results" not in result:
        print(f"FAIL [{result.get('code')}] {result.get('message')}",
              file=sys.stderr)
        return 1
    for r in result["results"]:
        tag = "PASS" if r.get("ok") else "FAIL"
        print(f"{tag} [{r.get('code')}] {r.get('message')}", file=sys.stderr)
    print(f"\n{result['passed']}/{result['total']} assertion(s) passed",
          file=sys.stderr)
    return 0 if result.get("ok") else 1


def cmd_resolve(args: argparse.Namespace) -> int:
    """Run the Compiles+Runs success-ladder gate: structural + live prechecks.

    Wraps the resolve_yaml MCP tool -- useful for catching unresolved
    picklists and missing connector installs before push, in CI, or in
    a pre-commit hook.
    """
    text = Path(args.input).read_text()
    from fsr_playbooks.mcp_server import resolve_yaml
    result = resolve_yaml(text)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1
    s = result.get("structural", {})
    if s.get("ok"):
        print("structural: OK", file=sys.stderr)
    else:
        print(f"structural: {len(s.get('errors', []))} error(s)",
              file=sys.stderr)
        for e in s.get("errors", []):
            print(f"  [{e['code']}] {e['path']}: {e['message']}",
                  file=sys.stderr)
            if e.get("suggestion"):
                print(f"    → {e['suggestion']}", file=sys.stderr)
    summary = result.get("summary", {})
    if not summary.get("live_fsr"):
        print("prechecks: skipped (no live FSR configured)", file=sys.stderr)
    else:
        cc = summary.get("connectors_checked", 0)
        pc = summary.get("picklists_checked", 0)
        print(f"prechecks: {cc} connector(s), {pc} picklist value(s)",
              file=sys.stderr)
        for p in result.get("prechecks", []):
            tag = "OK  " if p.get("ok") else "FAIL"
            print(f"  {tag} [{p['code']}] {p['message']}", file=sys.stderr)
            if p.get("suggestions"):
                print(f"       did you mean: {', '.join(p['suggestions'])}",
                      file=sys.stderr)
    return 0 if result.get("ok") else 1


def cmd_graph(args: argparse.Namespace) -> int:
    """Render a YAML playbook's step flow as an ASCII graph.

    The view `compile` errors never give you: which step points where,
    which decision branch goes where, and -- the point -- which steps
    NOTHING points to. A wrong-wired new step is invisible in `analyze`
    (it simulates execution, so dead code never appears) and only a
    buried warning in compile output; here it is a flagged line.
    """
    from fsr_playbooks.compiler import compile_yaml
    from fsr_playbooks.compiler.validator import _reachable_step_ids, _trigger_id

    text = Path(args.input).read_text()
    result = compile_yaml(text, Path(args.db))
    if result.ir is None:
        _print_errors(result.errors)
        return 1
    if args.json:
        docs = []
        for pb in result.ir.playbooks:
            by_id = {s.id: s for s in pb.steps}
            trig = _trigger_id(pb)
            reach = _reachable_step_ids(pb, trig) if trig else set()

            def outgoing(s):
                out = []
                if s.next:
                    out.append((None, s.next))
                out.extend((s.branches or {}).items())
                out.extend((None, t) for t in (s.unlabeled_next or []))
                return [(lbl, t) for lbl, t in out if t in by_id]

            docs.append({
                "playbook": pb.name,
                "trigger": by_id[trig].type if trig in by_id else None,
                "steps": [{
                    "name": s.name, "id": s.id, "type": s.type,
                    "reachable": s.id in reach,
                    "next": [t for _, t in outgoing(s)],
                    "branches": {lbl: t for lbl, t in outgoing(s) if lbl},
                } for s in pb.steps],
            })
        print(json.dumps(docs, indent=2))
        return 0

    for pb in result.ir.playbooks:
        by_id = {s.id: s for s in pb.steps}
        trig = _trigger_id(pb)
        reach = _reachable_step_ids(pb, trig) if trig else set()
        print(f"\n{pb.name}  [trigger: {by_id[trig].type if trig in by_id else '?'}]")

        seen: set[str] = set()

        def outgoing(s):
            out = []
            if s.next:
                out.append((None, s.next))
            out.extend((s.branches or {}).items())
            out.extend((None, t) for t in (s.unlabeled_next or []))
            return [(lbl, t) for lbl, t in out if t in by_id]

        def walk(sid: str, depth: int, via: str | None) -> None:
            s = by_id[sid]
            flag = "" if sid in reach else "   ⚠ UNREACHABLE"
            via_txt = f"   (via {via})" if via else ""
            print(f"{'    ' * depth}{s.name}  ({s.type}){via_txt}{flag}")
            if sid in seen:
                print(f"{'    ' * (depth + 1)}↩ shown above")
                return
            seen.add(sid)
            outs = outgoing(s)
            for i, (lbl, tgt) in enumerate(outs):
                last = i == len(outs) - 1
                if lbl:
                    print(f"{'    ' * (depth + 1)}{'└─' if last else '├─'} [{lbl}]")
                    walk(tgt, depth + 2, s.name)
                else:
                    walk(tgt, depth + 1, None
                         if len(outs) == 1 else
                         ("└─" if last else "├─"))

        if trig:
            walk(trig, 0, None)
        orphans = [s for s in pb.steps if s.id not in reach]
        if orphans:
            print(f"  ⚠ {len(orphans)} unreachable step(s) -- nothing routes to them:")
            for s in orphans:
                outs = outgoing(s)
                tgt_txt = ", ".join(
                    (f"[{lbl}] " if lbl else "") + (by_id[t].name if t in by_id else t)
                    for lbl, t in outs) or "(no outgoing edges either)"
                print(f"      {s.name} ({s.type}) → {tgt_txt}")
    print("", file=sys.stderr)
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    from fsr_playbooks.compiler import compile_yaml
    text = Path(args.input).read_text()
    result = compile_yaml(text, Path(args.db))
    if not result.ok:
        _print_errors(result.errors)
        if args.json:
            print(json.dumps([e.to_dict() for e in result.errors], indent=2))
        return 1
    # A clean compile is NOT a clean playbook. Warning-severity diagnostics --
    # notably the reference lint's `bad_var_reference`, which is how a parent
    # reading a key its child never returns gets caught offline -- used to be
    # computed and then thrown away here, so `validate` printed a bare "ok"
    # over a playbook that would fail silently at runtime. Warnings are
    # reported; they still do not change the exit code.
    warnings = [e for e in result.errors if e.severity == "warning"]
    if warnings:
        _print_errors(warnings)
    if args.json:
        print(json.dumps([e.to_dict() for e in result.errors], indent=2))
    print(f"ok ({len(warnings)} warning(s))" if warnings else "ok",
          file=sys.stderr)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Mirror of the verify_playbook MCP tool. Returns 0 iff
    ready_to_push=True; 1 otherwise. Prints a human-readable punch list
    by default, or `--json` for the raw envelope."""
    from fsr_playbooks.mcp_server import verify_playbook
    text = Path(args.input).read_text()
    result = verify_playbook(
        yaml_text=text,
        playbook=args.playbook,
        live_probe=args.live_probe,
        verbose=args.verbose,
    )
    if args.json:
        print(json.dumps(result, indent=2))
        return 0 if result.get("ready_to_push") else 1
    print(f"ready_to_push: {result.get('ready_to_push')}", file=sys.stderr)
    for c in result.get("checks_run", []):
        mark = "ok" if c.get("ok") else "FAIL"
        print(f"  [{mark}] {c.get('name')}: {c.get('summary', '')}",
              file=sys.stderr)
    for f in result.get("required_fixes", []):
        line = f"  ✗ [{f.get('code')}] {f.get('message')}"
        if f.get("step"):
            line += f" (step: {f['step']})"
        if f.get("branch"):
            line += f" (branch: {f['branch']})"
        print(line, file=sys.stderr)
    for w in result.get("warnings", []):
        print(f"  ! [{w.get('code')}] {w.get('message')}", file=sys.stderr)
    for a in result.get("next_actions", []):
        print(f"  -> {a}", file=sys.stderr)
    return 0 if result.get("ready_to_push") else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    """Print the probe-derived param-type table for a connector.

    Useful for connector authors and for spot-checking what the static
    type validator will accept on each op. Reads `operation_params`
    directly -- no FSR calls. Phase 2.4 of STATIC_TYPE_VALIDATION_PLAN.
    """
    import sqlite3

    from fsr_playbooks.mcp_server._shared import DB_PATH
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    cn = conn.execute(
        "SELECT 1 FROM connectors WHERE name=?", (args.connector,),
    ).fetchone()
    if cn is None:
        # Suggest near matches so the user can correct a typo without
        # rerunning `find_connector`.
        import difflib
        all_names = [r[0] for r in conn.execute(
            "SELECT name FROM connectors").fetchall()]
        near = difflib.get_close_matches(args.connector, all_names, n=3)
        print(f"connector {args.connector!r} not found in store",
              file=sys.stderr)
        if near:
            print(f"  did you mean: {', '.join(repr(n) for n in near)}",
                  file=sys.stderr)
        return 2
    ops = conn.execute(
        "SELECT op_name FROM operations WHERE connector_name=? "
        "ORDER BY op_name", (args.connector,),
    ).fetchall()
    rows = conn.execute(
        "SELECT op_name, param_name, type AS widget, observed_type, "
        "       coerces_from, parent_param_name, options_json "
        "FROM operation_params WHERE connector_name=? "
        "ORDER BY op_name, parent_param_name IS NOT NULL, param_name",
        (args.connector,),
    ).fetchall()
    if args.json:
        out = {
            "connector": args.connector,
            "op_count": len(ops),
            "param_count": len(rows),
            "params": [dict(r) for r in rows],
            "coverage": _doctor_coverage([dict(r) for r in rows]),
        }
        print(json.dumps(out, indent=2, default=str))
        conn.close()
        return 0

    print(f"connector: {args.connector}")
    print(f"  {len(ops)} operation(s), {len(rows)} param(s)")
    cov = _doctor_coverage([dict(r) for r in rows])
    print(f"  typed: {cov['typed']}/{cov['total']} "
          f"({cov['fraction']:.0%}) -- "
          f"{cov['by_widget']} by widget, "
          f"{cov['by_name_or_probe']} by name/probe")
    print()
    by_op: dict[str, list] = {}
    for r in rows:
        by_op.setdefault(r["op_name"], []).append(r)
    op_filter = (args.op or "").lower()
    for op_name in sorted(by_op):
        if op_filter and op_filter not in op_name.lower():
            continue
        print(f"  {op_name}")
        for r in by_op[op_name]:
            obs = r["observed_type"] or "--"
            coerce = (f" coerces_from={r['coerces_from']}"
                      if r["coerces_from"] else "")
            indent = "    └─ " if r["parent_param_name"] else "    "
            opts = " [picklist]" if r["options_json"] else ""
            print(f"{indent}{r['param_name']:30s}  "
                  f"widget={r['widget'] or '?':10s}  "
                  f"observed_type={obs}{coerce}{opts}")
        print()
    conn.close()
    return 0


def _doctor_coverage(rows: list[dict]) -> dict[str, Any]:
    """Coverage summary used by both human and --json output. `by_widget`
    is rows where the widget alone settled the type; `by_name_or_probe`
    is the residue picked up later (name-pattern pass or live probe)."""
    total = len(rows)
    typed = sum(1 for r in rows if r.get("observed_type"))
    by_widget = sum(
        1 for r in rows
        if r.get("observed_type") and (
            (r.get("widget") or "").lower() in {
                "integer", "intger", "decimal", "numeric", "checkbox",
                "boolean", "password", "json", "object", "date",
                "datetime", "richtext", "textarea", "select",
                "multiselect"} or r.get("options_json"))
    )
    return {
        "total": total,
        "typed": typed,
        "untyped": total - typed,
        "fraction": (typed / total) if total else 0.0,
        "by_widget": by_widget,
        "by_name_or_probe": typed - by_widget,
    }


def cmd_generate_recipe(args: argparse.Namespace) -> int:
    from recipes import generate_data_ingest_recipe, generate_threat_feed_recipe
    from recipes.prechecks import run_recipe_prechecks

    from fsr_playbooks.compiler import rulesets as rs

    info = json.loads(Path(args.info_json).read_text())

    # Pre-emission: confirm the target connector is installed on the live
    # FSR and the picklist values we'll reference resolve. Catches silent
    # runtime failures at generation time. Skippable for offline use.
    if not args.skip_prechecks:
        try:
            from probes._env import get_client, get_config  # type: ignore
            cfg = get_config()
        except Exception:  # noqa: BLE001
            cfg = None
        if cfg and cfg.is_live():
            client = get_client()
            picklist_pairs: list[tuple[str, str]] = []
            if args.kind == "data-ingest":
                for v in (args.severity_enum.split(",")
                          if args.severity_enum else []):
                    if v.strip():
                        picklist_pairs.append(("Severity", v.strip()))
                for v in (args.status_enum.split(",")
                          if args.status_enum else []):
                    if v.strip():
                        picklist_pairs.append(
                            ("AlertStatus" if args.target_module == "alerts"
                             else "IncidentStatus", v.strip()))
            results = run_recipe_prechecks(
                client,
                connector_name=info.get("name") or "",
                connector_version=info.get("version"),
                picklist_values=picklist_pairs,
            )
            had_fail = False
            for r in results:
                tag = "OK  " if r.ok else "FAIL"
                print(f"  {tag} [{r.code}] {r.message}", file=sys.stderr)
                if r.suggestions:
                    print(f"       did you mean: {', '.join(r.suggestions)}",
                          file=sys.stderr)
                if not r.ok:
                    had_fail = True
            if had_fail:
                print("  prechecks failed; aborting. Re-run with "
                      "--skip-prechecks to emit anyway.", file=sys.stderr)
                return 2
        else:
            print("  prechecks skipped (no live FSR configured)",
                  file=sys.stderr)

    if args.kind == "threat-feed":
        out = generate_threat_feed_recipe(info, connector_config_uuid=args.config_uuid)
        ruleset = "feed-ingest"
    elif args.kind == "data-ingest":
        out = generate_data_ingest_recipe(
            info,
            target_module=args.target_module,
            fetch_op_name=args.fetch_op,
            dedup_field=args.dedup_field,
            severity_field=args.severity_field,
            status_field=args.status_field,
            severity_enum=args.severity_enum.split(",") if args.severity_enum else None,
            status_enum=args.status_enum.split(",") if args.status_enum else None,
            connector_config_uuid=args.config_uuid,
        )
        ruleset = "data-ingest"
    else:
        print(f"unknown recipe kind {args.kind!r}", file=sys.stderr)
        return 2

    out_path = Path(args.output) if args.output else None
    payload = json.dumps(out, indent=2)
    if out_path:
        out_path.write_text(payload)
        print(f"wrote {out_path}", file=sys.stderr)
    else:
        print(payload)

    # Self-validate against the ruleset bound to this kind
    issues = rs.validate(out, [ruleset])
    fails = [i for i in issues if i.severity == "fail"]
    for i in issues:
        tag = "FAIL" if i.severity == "fail" else "WARN"
        print(f"  {tag} [{i.rule_id}] {i.message}", file=sys.stderr)
    print(f"  generated; {len(issues)} validator issue(s) ({len(fails)} fail)", file=sys.stderr)
    return 1 if fails else 0


# -- connector completeness audit ---------------------------------------------

FIELD_MAPPING_DOC_NAMES = (
    "field-mapping.md", "FIELD-MAPPING.md", "ingestion-field-mapping.md",
)


def _audit_mock_registry(repo: Path) -> dict[str, str]:
    """Parse the ``MOCK_FIXTURES`` registry out of mocks/__init__.py, if any.

    The entra-id pattern: a literal dict mapping op name -> fixture path, read
    with ast (no import -- the module may pull test-only deps).
    """
    import ast

    init = repo / "mocks" / "__init__.py"
    if not init.exists():
        return {}
    try:
        tree = ast.parse(init.read_text())
    except SyntaxError:
        return {}
    for node in ast.walk(tree):
        values = None
        if isinstance(node, ast.Assign):
            values = [t for t in node.targets if isinstance(t, ast.Name) and t.id == "MOCK_FIXTURES"]
        elif isinstance(node, ast.AnnAssign):
            values = [node.target] if isinstance(node.target, ast.Name) and node.target.id == "MOCK_FIXTURES" else []
        if values and isinstance(node.value, ast.Dict):
            out = {}
            for k, v in zip(node.value.keys, node.value.values):
                try:
                    out[ast.literal_eval(k)] = ast.literal_eval(v)
                except Exception:  # noqa: BLE001 -- a non-literal key means an unreadable registry
                    return {}
            return out
    return {}


def _audit_repo(repo: Path) -> dict:
    """Score one connector repo against the completeness standard.

    Checks (the entra-id repo is the reference): mock fixtures covering the
    info.json operations -- detected across the fleet's three layouts (a
    MOCK_FIXTURES registry, fixtures/live/<op>.json captures, a fake-server
    mocks/ directory, or an inline fake module) --, error fixtures, offline
    tests that use the mocks, pydantic response models, an ingestion spec,
    docs including a field-mapping doc, and real screenshots (any PNG that
    is not a connector icon).
    """
    info_path = repo / "info.json"
    if not info_path.exists():
        return {"repo": repo.name, "error": "no info.json"}
    try:
        info = json.loads(info_path.read_text())
    except ValueError as exc:
        return {"repo": repo.name, "error": f"info.json unreadable: {exc}"}
    ops = [o.get("operation") for o in info.get("operations", []) if o.get("operation")]
    registry = _audit_mock_registry(repo)
    mocks_dir = repo / "mocks"
    mock_files = sorted(mocks_dir.rglob("*.json")) if mocks_dir.exists() else []
    fix_live = repo / "fixtures" / "live"
    fix_syn = repo / "fixtures" / "synthetic"
    live_files = sorted(fix_live.glob("*.json")) if fix_live.exists() else []
    syn_files = sorted(fix_syn.glob("*.json")) if fix_syn.exists() else []
    live_errors = sorted((fix_live / "errors").glob("*.json")) if (fix_live / "errors").exists() else []
    error_fixtures = sorted((mocks_dir / "errors").glob("*.json")) if (mocks_dir / "errors").exists() else []
    if not error_fixtures:
        # fake-server pattern keeps error fixtures alongside the successes,
        # named into them (execute_error_400_*.json, *_404.json, ...).
        error_fixtures = [p for p in mock_files if "error" in p.name.lower() or "error" in str(p.relative_to(mocks_dir)).lower()]
    error_fixtures = error_fixtures + live_errors
    tests = sorted((repo / "tests").glob("test_*.py")) if (repo / "tests").exists() else []
    conftest = repo / "tests" / "conftest.py"
    test_texts = [t.read_text() for t in tests] + ([conftest.read_text()] if conftest.exists() else [])
    mocks_in_tests = any(
        "MOCK_FIXTURES" in text or "from mocks" in text or "import mocks" in text
        or "mocks/" in text or "fixtures/" in text or "fake_feed" in text
        or "fake_graph" in text or "fake_server" in text or "http.server" in text
        or "ThreadingHTTPServer" in text
        for text in test_texts
    )
    cov_gate = any((repo / "tests" / name).exists() for name in COVERAGE_GATE_NAMES)
    pydantic_files = []
    for py in repo.rglob("*.py"):
        rel = py.relative_to(repo)
        if ".venv" in rel.parts or "build" in rel.parts:
            continue
        if rel.parts[0] == "tests" or rel.name.startswith("test_") or rel.name == "conftest.py":
            continue
        try:
            text = py.read_text(errors="replace")
        except OSError:
            continue
        if "from pydantic import" in text or "from pydantic " in text:
            pydantic_files.append(str(rel))
    has_ingestion = any((
        (repo / "playbooks" / "ingestion_spec.py").exists(),
        (repo / "tools" / "build_ingestion.py").exists(),
        (repo / "playbooks" / "ingestion.json").exists(),
    ))
    if not has_ingestion:
        # Generated-ingestion pattern (office-365-feed): build.py emits the
        # ingest-feeds collection straight into the compiled playbooks.json.
        compiled = repo / "playbooks" / "playbooks.json"
        if compiled.exists() and "/api/ingest-feeds/" in compiled.read_text(errors="replace"):
            has_ingestion = True
    field_mapping = any(
        p.exists()
        for p in [repo / "docs" / n for n in FIELD_MAPPING_DOC_NAMES] + [repo / n for n in FIELD_MAPPING_DOC_NAMES]
    )
    screenshots = [
        p for p in repo.rglob("*.png")
        if ".venv" not in str(p)
        and "reference/images" not in str(p)  # connector icon variants
        and "/scratch/" not in str(p)  # local-only staging
        and not p.name.lower().startswith("icon")
    ]
    docs_files = sorted((repo / "docs").glob("*")) if (repo / "docs").exists() else []
    if registry:
        pattern, success_fixtures = "registry", len(registry)
        missing_success = sorted(set(ops) - set(registry))
    elif live_files or syn_files:
        # fixtures-live pattern (the fleet's most common): sanitised live
        # captures named <op>.json, a fixtures/synthetic overlay for the ops a
        # live vault cannot produce (registry.py documents each), error
        # fixtures under errors/, gated per-repo by
        # tests/test_operation_coverage.py.
        pattern = "fixtures-live"
        covered = {p.stem for p in live_files} | {p.stem for p in syn_files}
        success_fixtures = len(live_files) + len([p for p in syn_files if p.name != "registry.py"])
        missing_success = [op for op in ops if op not in covered]
    elif mock_files:
        # fake-server pattern: conftest serves mocks/ over loopback HTTP; per-op
        # coverage is not enumerable, so the signal is files + wired tests.
        pattern, success_fixtures = "server", len(mock_files)
        missing_success = []
    elif any((repo / "tests").glob("fake_*.py")) or "http.server" in "\n".join(test_texts):
        # inline pattern: the fake lives as test code, no fixture tree.
        pattern, success_fixtures = "inline", 0
        missing_success = []
    else:
        pattern, success_fixtures = "none", 0
        missing_success = sorted(ops)
    extra = sorted(set(registry) - set(ops))
    return {
        "repo": repo.name,
        "version": info.get("version"),
        "ops": len(ops),
        "mocks": {
            "pattern": pattern,
            "registry": bool(registry),
            "success_fixtures": success_fixtures,
            "missing_success": missing_success,
            "not_an_op": extra,
            "error_fixtures": len(error_fixtures),
            "coverage_gate": cov_gate,
        },
        "tests": {"files": len(tests), "use_mocks": mocks_in_tests},
        "pydantic": {"files": pydantic_files},
        "ingestion": "present" if has_ingestion else "absent",
        "docs": {
            "readme": (repo / "README.md").exists(),
            "field_mapping": field_mapping,
            "docs_dir_files": len(docs_files),
        },
        "screenshots": len(screenshots),
    }


AUDIT_GAPS = ("missing_success", "not_an_op")

#: test filenames the fleet uses for the per-operation coverage gate
COVERAGE_GATE_NAMES = ("test_operation_coverage.py", "test_op_coverage.py", "test_fixture_gate.py")


def _audit_lines(rep: dict) -> list[str]:
    """Human-readable lines for one repo report, gaps first."""
    if "error" in rep:
        return [f"  {rep['repo']}: {rep['error']}"]
    lines = []
    mocks = rep["mocks"]
    if mocks["pattern"] in ("registry", "fixtures-live"):
        status = "ok" if not mocks["missing_success"] else "gaps"
    elif mocks["pattern"] in ("server", "inline"):
        status = "ok" if rep["tests"]["use_mocks"] else "unwired"
    else:
        status = "gaps"
    lines.append(f"{rep['repo']} {rep['version'] or '?'}: ops={rep['ops']} mocks={mocks['success_fixtures']}"
                 f" {mocks['pattern']} ({status}) errors={mocks['error_fixtures']}"
                 f" cov={'yes' if mocks['coverage_gate'] else 'NO'} tests={rep['tests']['files']}"
                 f"{' (use mocks)' if rep['tests']['use_mocks'] else ''}"
                 f" pydantic={len(rep['pydantic']['files'])} ingestion={rep['ingestion']}"
                 f" field-mapping={'yes' if rep['docs']['field_mapping'] else 'NO'}"
                 f" screenshots={rep['screenshots']}")
    if mocks["missing_success"]:
        lines.append(f"  missing success fixtures: {', '.join(mocks['missing_success'])}")
    if mocks["not_an_op"]:
        lines.append(f"  fixtures for unknown ops: {', '.join(mocks['not_an_op'])}")
    if mocks["pattern"] == "fixtures-live" and not mocks["coverage_gate"]:
        lines.append("  no per-op coverage gate file over the fixtures")
    if mocks["pattern"] in ("server", "inline") and not rep["tests"]["use_mocks"]:
        lines.append("  mock fixtures exist but no test/conftest references them")
    if not rep["tests"]["use_mocks"] and rep["tests"]["files"]:
        lines.append("  tests do not reference the mock registry")
    if not rep["pydantic"]["files"]:
        lines.append("  no pydantic response models")
    if rep["ingestion"] == "absent":
        lines.append("  no ingestion spec/playbook")
    if not rep["docs"]["field_mapping"]:
        lines.append("  no field-mapping doc (docs/field-mapping.md)")
    if not rep["screenshots"]:
        lines.append("  no screenshots (icon PNGs do not count)")
    return lines


def cmd_connector_audit(args: argparse.Namespace) -> int:
    """Audit connector repos against the completeness standard (mocks for every
    op, offline tests using them, pydantic response models, ingestion, docs
    including a field-mapping doc, screenshots)."""
    repos: list[Path] = [Path(p) for p in args.repos]
    if args.root:
        repos.extend(sorted(p.parent for p in Path(args.root).glob("*/info.json")))
    if not repos:
        print("no repos given (positional paths or --root)", file=sys.stderr)
        return 2
    reports = [_audit_repo(r) for r in repos]
    if args.json:
        print(json.dumps(reports, indent=1))
        return 0
    for rep in reports:
        for line in _audit_lines(rep):
            print(line)
    return 0


def cmd_validate_ingestion(args: argparse.Namespace) -> int:
    import os as _os

    from fsr_playbooks.compiler import rulesets as rs

    in_path = Path(args.input)
    doc = json.loads(in_path.read_text())
    # Auto-find sibling info.json (one dir up: connector_building/<conn>/playbooks/playbooks.json -> ../info.json)
    info_path = args.info_json
    if not info_path:
        candidates = [
            in_path.parent / "info.json",
            in_path.parent.parent / "info.json",
        ]
        for c in candidates:
            if c.exists():
                info_path = str(c)
                break
    if info_path:
        _os.environ["FSRPB_INFO_JSON"] = info_path
    if args.rulesets == "auto":
        chosen = rs.detect_rulesets(doc)
        if not chosen:
            print("auto-detect: no ingestion rulesets apply (no dataingestion-tagged workflow with Create Record/Ingest Bulk Feed found)", file=sys.stderr)
            return 0
        print(f"auto-detected rulesets: {chosen}", file=sys.stderr)
    else:
        chosen = [s.strip() for s in args.rulesets.split(",") if s.strip()]

    issues = rs.validate(doc, chosen)
    if args.json:
        print(json.dumps([i.to_dict() for i in issues], indent=2))
    else:
        for i in issues:
            tag = "FAIL" if i.severity == "fail" else "WARN"
            print(f"{tag} [{i.rule_id}] {i.path}\n      {i.message}", file=sys.stderr)
            if i.suggestion:
                print(f"      → {i.suggestion}", file=sys.stderr)
    fails = [i for i in issues if i.severity == "fail"]
    print(f"{len(issues)} issue(s); {len(fails)} fail, {len(issues)-len(fails)} warn", file=sys.stderr)
    return 1 if fails else 0


def cmd_decompile(args: argparse.Namespace) -> int:
    """FSR JSON -> authored-style YAML (one playbook, optionally filtered by name).

    Default output is the same minimal authoring YAML ``pull`` writes (it compiles back).
    ``--no-layout`` also drops step positions and uuids, for reading. ``--raw`` is the old
    internal dump (iris, resolved routes), kept for debugging the decompiler itself.
    """
    import yaml

    from fsr_playbooks.compiler.decompiler import decompile, decompile_to_yaml

    src = json.loads(Path(args.input).read_text())

    if not args.raw:
        if args.workflow:
            for c in src.get("data") or []:
                c["workflows"] = [w for w in c.get("workflows") or [] if w.get("name") == args.workflow]
            src["data"] = [c for c in src.get("data") or [] if c.get("workflows")]
            if not src["data"]:
                print(f"no playbook named {args.workflow!r}", file=sys.stderr)
                return 1
        text = decompile_to_yaml(src, Path(args.db), layout=not args.no_layout)
        if args.output:
            Path(args.output).write_text(text)
            print(f"wrote {args.output}", file=sys.stderr)
        else:
            sys.stdout.write(text)
        return 0

    coll = decompile(src, Path(args.db))

    if args.workflow:
        coll.playbooks = [p for p in coll.playbooks if p.name == args.workflow]
        if not coll.playbooks:
            print(f"no playbook named {args.workflow!r}", file=sys.stderr)
            return 1

    out = {
        "collection": coll.name,
        "description": coll.description,
        "visible": coll.visible,
        "playbooks": [
            {
                "name": pb.name,
                "description": pb.description or None,
                "tag": pb.tag or None,
                "is_active": pb.is_active,
                "trigger_step_id": pb.trigger_step_id,
                "steps": [
                    {
                        "id": s.id,
                        "type": s.type,
                        "name": s.name if s.name != s.id else None,
                        "arguments": s.arguments or None,
                        "next": s.next,
                        "branches": dict(s.branches) or None,
                        "unlabeled_next": list(s.unlabeled_next) or None,
                    }
                    for s in pb.steps
                ],
            }
            for pb in coll.playbooks
        ],
    }
    # Drop None-valued keys for readability
    def _clean(o):
        if isinstance(o, dict):
            return {k: _clean(v) for k, v in o.items() if v is not None}
        if isinstance(o, list):
            return [_clean(x) for x in o]
        return o
    yaml_text = yaml.safe_dump(_clean(out), sort_keys=False, allow_unicode=True)
    if args.output:
        Path(args.output).write_text(yaml_text)
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(yaml_text)
    return 0


def cmd_roundtrip(args: argparse.Namespace) -> int:
    from fsr_playbooks.compiler.roundtrip import roundtrip
    src = json.loads(Path(args.input).read_text())
    ok, diffs = roundtrip(src, Path(args.db))
    if ok:
        print("ok", file=sys.stderr)
        return 0
    for d in diffs:
        print(d, file=sys.stderr)
    return 1


def cmd_explain(args: argparse.Namespace) -> int:
    import sqlite3
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    if args.kind == "connector":
        row = conn.execute("SELECT * FROM connectors WHERE name = ?", (args.name,)).fetchone()
        if not row:
            print(f"no connector named {args.name!r}", file=sys.stderr)
            return 1
        print(f"{row['name']} v{row['version']}  ({row['category']})")
        print(row['description'] or "")
        ops = conn.execute(
            "SELECT op_name, title FROM operations WHERE connector_name = ? ORDER BY op_name",
            (args.name,),
        ).fetchall()
        print(f"\n{len(ops)} operations:")
        for o in ops:
            print(f"  {o['op_name']}  -- {o['title'] or ''}")
    elif args.kind == "step":
        row = conn.execute("SELECT * FROM step_types WHERE name = ?", (args.name,)).fetchone()
        if not row:
            print(f"no step type named {args.name!r}", file=sys.stderr)
            return 1
        print(f"{row['name']}  ({row['category']})")
        print(f"uuid: {row['uuid']}")
        print(f"occurrences: {row['occurrences']}")
        if row['args_schema_json']:
            schema = json.loads(row['args_schema_json'])
            handler = (schema.get('script') or '').rsplit('/', 1)[-1]
            print(f"handler: {handler}")
            h = conn.execute(
                "SELECT signature FROM step_handlers WHERE name = ?", (handler,)
            ).fetchone()
            if h:
                print(f"signature: {handler}{h['signature']}")
    elif args.kind == "handler":
        row = conn.execute("SELECT * FROM step_handlers WHERE name = ?", (args.name,)).fetchone()
        if not row:
            print(f"no handler named {args.name!r}", file=sys.stderr)
            return 1
        print(f"{row['name']}{row['signature']}")
        print(f"qualname: {row['qualname']}")
        print(f"module: {row['module']}")
        if row['doc']:
            print(f"\n{row['doc']}")
    elif args.kind == "filter":
        row = conn.execute(
            "SELECT * FROM jinja_macros WHERE name = ?", (args.name,)
        ).fetchone()
        if not row:
            print(f"no jinja filter named {args.name!r}", file=sys.stderr)
            return 1
        sig = row["signature"] or ""
        print(f"{row['name']}{sig}")
        if row["module"]:
            print(f"module: {row['module']}")
        if row["output_type_observed"]:
            print(f"observed return type: {row['output_type_observed']}")
        if row["output_type_declared"]:
            print(f"declared return type: {row['output_type_declared']}")
        if row["description"]:
            print(f"\n{row['description'].strip()}")
        if row["example"]:
            print(f"\nexample:\n  {row['example']}")
    elif args.kind == "module":
        row = conn.execute("SELECT * FROM modules WHERE name = ?", (args.name,)).fetchone()
        if not row:
            print(f"no module named {args.name!r}", file=sys.stderr)
            return 1
        print(f"{row['name']}  ({row['plural']})")
        if row["label"]:
            print(f"label: {row['label']}")
        if row["description"]:
            print(row["description"])
        fields = conn.execute(
            "SELECT field_name, type, required, picklist_options "
            "FROM module_fields WHERE module_name = ? ORDER BY field_name",
            (args.name,),
        ).fetchall()
        print(f"\n{len(fields)} fields:")
        for f in fields:
            req = " (required)" if f["required"] else ""
            print(f"  {f['field_name']:<30} {f['type']}{req}")
    elif args.kind == "recipe":
        row = conn.execute("SELECT * FROM recipes WHERE name = ?", (args.name,)).fetchone()
        if not row:
            # Best-effort: list available recipe names if exact match fails.
            print(f"no recipe named {args.name!r}", file=sys.stderr)
            available = conn.execute(
                "SELECT name FROM recipes ORDER BY name LIMIT 20"
            ).fetchall()
            if available:
                print("available:", file=sys.stderr)
                for r in available:
                    print(f"  {r['name']}", file=sys.stderr)
            return 1
        print(f"{row['name']}  ({row['kind']})")
        if row["when_to_use"]:
            print(row["when_to_use"])
        if row["yaml_template"]:
            print(f"\nYAML template:\n{row['yaml_template']}")
    else:
        print(f"unsupported kind: {args.kind}", file=sys.stderr)
        return 2
    return 0


def cmd_hub(args: argparse.Namespace) -> int:
    """Search or browse the FortiSOAR Content Hub (solutionpacks catalog).

    Examples:
      fsrpb hub search virustotal          # find connectors matching a query
      fsrpb hub search "threat intel"      # multi-word search
      fsrpb hub show abuseipdb             # show full ops + params for a connector
      fsrpb hub list --category "Threat Intelligence"  # list by category
    """
    from probes import _env  # type: ignore

    client = _env.get_client()
    if client is None:
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2

    sub = args.hub_cmd

    if sub == "search":
        query = args.query.lower()
        # Fetch a broad page and filter client-side (catalog is small enough)
        results = []
        page = 1
        while True:
            r = client.post(
                f"/api/query/solutionpacks?$limit=100&$page={page}",
                {
                    "logic": "AND",
                    "sort": [{"field": "label", "direction": "ASC"}],
                    "filters": [{"field": "type", "operator": "in", "value": ["connector"]}],
                },
            )
            members = r.get("hydra:member", [])
            if not members:
                break
            for sp in members:
                info = sp.get("infoContent") or {}
                name = info.get("name") or sp.get("name", "")
                label = info.get("label") or sp.get("label", "")
                desc = info.get("description") or sp.get("description", "")
                cat = info.get("category") or sp.get("category", "")
                if isinstance(cat, list):
                    cat = ", ".join(c if isinstance(c, str) else str(c) for c in cat)
                haystack = f"{name} {label} {desc} {cat}".lower()
                if query in haystack:
                    ops = info.get("operations", [])
                    installed = sp.get("installed", False)
                    results.append({
                        "name": name, "label": label, "category": cat,
                        "version": sp.get("version", ""), "installed": installed,
                        "ops": len(ops),
                        "description": desc[:80],
                    })
            if len(members) < 100:
                break
            page += 1

        if not results:
            print(f"no connectors matching {args.query!r}")
            return 0
        print(f"{'NAME':<35} {'VERSION':<10} {'OPS':>4}  {'INST':>4}  CATEGORY")
        print("-" * 90)
        for r in sorted(results, key=lambda x: x["name"]):
            inst = "yes" if r["installed"] else ""
            print(f"{r['name']:<35} {r['version']:<10} {r['ops']:>4}  {inst:>4}  {r['category']}")
        print(f"\n{len(results)} results")

    elif sub == "show":
        name = args.name
        r = client.post(
            "/api/query/solutionpacks?$limit=10",
            {
                "logic": "AND",
                "filters": [
                    {"field": "name", "operator": "eq", "value": name},
                    {"field": "type", "operator": "in", "value": ["connector"]},
                ],
            },
        )
        members = r.get("hydra:member", [])
        if not members:
            print(f"connector {name!r} not found in content hub", file=sys.stderr)
            return 1
        sp = members[0]
        info = sp.get("infoContent") or {}
        print(f"Name:        {info.get('name') or sp.get('name')}")
        print(f"Version:     {sp.get('version')}")
        print(f"Label:       {info.get('label') or sp.get('label')}")
        cat = info.get("category") or sp.get("category") or ""
        print(f"Category:    {', '.join(cat) if isinstance(cat, list) else cat}")
        print(f"Publisher:   {info.get('publisher') or sp.get('publisher')}")
        print(f"Installed:   {sp.get('installed', False)}")
        print(f"InfoPath:    {sp.get('infoPath') or 'N/A'}")
        desc = info.get("description") or sp.get("description") or ""
        print(f"Description: {desc[:120]}")
        ops = info.get("operations", [])
        print(f"\n{len(ops)} operations:")
        for op in ops:
            params = op.get("parameters", [])
            req = [p["name"] for p in params if p.get("required")]
            opt = [p["name"] for p in params if not p.get("required")]
            print(f"  {op.get('operation'):<35} {len(params):>3} params"
                  + (f"  required: {', '.join(req)}" if req else "")
                  + (f"  optional: {', '.join(opt[:3])}{'…' if len(opt)>3 else ''}" if opt else ""))

    elif sub == "list":
        cat_filter = (args.category or "").lower()
        r = client.post(
            "/api/query/solutionpacks?$limit=200",
            {
                "logic": "AND",
                "sort": [{"field": "label", "direction": "ASC"}],
                "filters": [{"field": "type", "operator": "in", "value": ["connector"]}],
            },
        )
        members = r.get("hydra:member", [])
        total = r.get("hydra:totalItems", len(members))
        print(f"{'NAME':<40} {'VERSION':<10} {'INSTALLED':>9}  CATEGORY")
        print("-" * 90)
        shown = 0
        for sp in members:
            info = sp.get("infoContent") or {}
            cat = info.get("category") or sp.get("category") or ""
            if isinstance(cat, list):
                cat = ", ".join(cat)
            if cat_filter and cat_filter not in cat.lower():
                continue
            inst = "yes" if sp.get("installed") else ""
            name = info.get("name") or sp.get("name", "")
            print(f"{name:<40} {sp.get('version',''):<10} {inst:>9}  {cat}")
            shown += 1
        print(f"\n{shown} shown (total in catalog: {total})")

    return 0


def cmd_runs(args: argparse.Namespace) -> int:
    """List recent workflow runs, optionally filtered to failures.

    Hits /api/wf/api/workflows/?status__in=...&parent_wf__isnull=True. Returns
    playbook name, task_id, status, modified timestamp, and the top-level
    error message when the run failed -- exactly what's needed to triage
    "my playbook is broken" without knowing which one.
    """
    from probes import _env  # type: ignore
    cfg = _env.get_config()
    if not cfg.is_live():
        print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
        return 2
    client = _env.get_client()
    # Django filter quirk: only single-value `status=<v>` works on this
    # endpoint; `status__in=` and `status__exact=` are silently ignored
    # and return all runs (verified live 2026-05-03). For multi-status
    # filtering we fetch wider and filter client-side.
    want_statuses: set[str] | None = None
    if args.status:
        want_statuses = {s.strip() for s in args.status.split(",") if s.strip()}
    elif not args.all:
        want_statuses = {"failed", "finished_with_error", "terminated"}
    if want_statuses and len(want_statuses) == 1:
        only = next(iter(want_statuses))
        qs = ["format=json", f"limit={args.limit}", "ordering=-modified",
              "parent_wf__isnull=True", f"status={only}"]
    else:
        # Fetch a wider window and client-side filter; FSR's index is
        # plenty fast for limit≤200.
        fetch_n = max(args.limit * 4, 50) if want_statuses else args.limit
        qs = ["format=json", f"limit={fetch_n}", "ordering=-modified",
              "parent_wf__isnull=True"]
    url = client.base_url + "/api/wf/api/workflows/?" + "&".join(qs)
    r = client.session.get(url, verify=client.verify_ssl)
    if r.status_code != 200:
        print(f"poll failed: HTTP {r.status_code}", file=sys.stderr)
        return 1
    members = r.json().get("hydra:member") or []
    if want_statuses and len(want_statuses) > 1:
        members = [m for m in members if m.get("status") in want_statuses]
        members = members[:args.limit]
    if args.json:
        print(json.dumps(members, indent=2, default=str))
        return 0
    if not members:
        print("(no runs)", file=sys.stderr)
        return 0
    for m in members:
        status = m.get("status", "?")
        name = (m.get("name") or "?")[:48]
        task_id = m.get("task_id") or ""
        modified = m.get("modified") or ""
        age = _human_age(modified) if modified else ""
        color = ("31" if status in ("failed", "finished_with_error", "terminated")
                 else "32" if status == "finished" else "33")
        print(_ansi(f"{status:<22}", color), end="")
        print(f" {name:<48} {task_id} {age}")
        # Surface error message inline when present.
        res = m.get("result")
        if isinstance(res, dict):
            err = res.get("Error message") or res.get("error")
            if err and status in ("failed", "finished_with_error"):
                err_str = str(err)[:160]
                print(_ansi(f"    → {err_str}", "31"))
    return 0


def cmd_e2e(args: argparse.Namespace) -> int:
    """Run a .test.yaml end-to-end: compile → push → trigger → poll → assert → cleanup.

    Subcommands:
      run <test.yaml>    Run a single test sidecar against the live instance.
      cleanup [PATTERN]  Hard-purge collections whose name matches glob(s).
                         Default patterns: 'FSRPB Demo*', 'Compiler Demo*',
                         '*__fsrpb_probe__*'. Override with one or more args.
    """
    from e2e.runner import cleanup_all, run_test
    from probes import _env  # type: ignore

    sub = getattr(args, "e2e_cmd", None)
    if sub == "run":
        if not getattr(args, "test", None):
            print("usage: fsrpb e2e run <test.yaml>", file=sys.stderr)
            return 2
        test_path = Path(args.test)
        if not test_path.exists():
            print(f"test spec not found: {test_path}", file=sys.stderr)
            return 2
        res = run_test(test_path, keep=getattr(args, "keep", False))
        print(json.dumps({
            "run_id": res.run_id, "ok": res.ok, "status": res.status,
            "task_id": res.task_id, "wf_pk": res.wf_pk,
            "coll_uuid": res.coll_uuid,
            "failures": res.failures,
            "log_dir": str(res.log_dir) if res.log_dir else None,
        }, indent=2))
        return 0 if res.ok else 1

    if sub == "cleanup":
        cfg = _env.get_config()
        if not cfg.is_live():
            print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
            return 2
        client = _env.get_client()
        patterns = args.patterns or [
            "FSRPB Demo*", "Compiler Demo*", "*__fsrpb_probe__*",
        ]
        n = cleanup_all(client, patterns)
        print(f"purged {n} collection(s) matching {patterns}", file=sys.stderr)
        return 0

    if sub == "all":
        # Discover and run every *.test.yaml under the search dir
        # (default: examples/). Useful for "is anything broken?" before
        # a release. Exit code = 0 iff every test passes.
        cfg = _env.get_config()
        if not cfg.is_live():
            print("FSR_BASE_URL / auth not configured (.env)", file=sys.stderr)
            return 2
        search_dir = Path(getattr(args, "dir", None)
                          or (Path(__file__).resolve().parents[1] / "examples"))
        if not search_dir.is_dir():
            print(f"search dir not found: {search_dir}", file=sys.stderr)
            return 2
        tests = sorted(search_dir.glob("*.test.yaml"))
        if not tests:
            print(f"no *.test.yaml files in {search_dir}", file=sys.stderr)
            return 2

        # Pre-pass cleanup (controllable) -- clears stale collections from
        # interrupted prior runs that would otherwise 409 on push.
        if not getattr(args, "no_cleanup", False):
            client = _env.get_client()
            patterns = ["FSRPB Demo*", "Compiler Demo*", "*__fsrpb_probe__*"]
            n = cleanup_all(client, patterns)
            if n:
                print(f"pre-cleanup: purged {n} stale collection(s)",
                      file=sys.stderr)

        keep = getattr(args, "keep", False)
        verbose = getattr(args, "verbose", False)
        results: list[tuple[str, bool, str]] = []
        for t in tests:
            name = t.stem.removesuffix(".test")
            print(_ansi(f"\n── {name} ──", "1;36"), file=sys.stderr)
            try:
                res = run_test(t, keep=keep, verbose=verbose)
                ok = res.ok
                detail = res.status or ("pass" if ok else "fail")
                if not ok and res.failures:
                    detail = f"{detail}: {res.failures[0][:100]}"
            except Exception as e:  # noqa: BLE001
                ok = False
                detail = f"EXC: {type(e).__name__}: {str(e)[:80]}"
            results.append((name, ok, detail))
            color = "32" if ok else "31"
            mark = "✓" if ok else "✗"
            print(_ansi(f"  {mark} {name}: {detail}", color), file=sys.stderr)

        # Summary
        passed = sum(1 for _, ok, _ in results if ok)
        failed = len(results) - passed
        print(_ansi(f"\n==== {passed} passed, {failed} failed of "
                    f"{len(results)} ====", "1"), file=sys.stderr)
        if failed:
            print("Failed:", file=sys.stderr)
            for name, ok, detail in results:
                if not ok:
                    print(_ansi(f"  ✗ {name}: {detail}", "31"), file=sys.stderr)
        if getattr(args, "json", False):
            print(json.dumps([
                {"name": n, "ok": ok, "detail": d}
                for n, ok, d in results
            ], indent=2))
        return 0 if failed == 0 else 1

    print("usage: fsrpb e2e {run,all,cleanup} ...", file=sys.stderr)
    return 2


def cmd_mcp(_args: argparse.Namespace) -> int:
    from fsr_playbooks.mcp_server import main as mcp_main
    mcp_main()
    return 0


def cmd_inventory(args: argparse.Namespace) -> int:
    """Audit what the SQLite reference store knows.

    Subcommands:
      summary        -- row counts per table, trust ratio, last probe runs,
                       attached api_examples_catalog status.
      connectors     -- list connectors with trust badges (filter via -q).
      api-examples   -- top products in the catalog by entry count.
      stale          -- probes that haven't run within --days (default 7).
      search <q>     -- cross-table search: connectors, ops, jinja, api examples.
    """
    import json as _json

    import inventory as inv

    sub = args.inv_cmd
    if sub == "summary":
        print(_json.dumps(inv.summary(), indent=2))
    elif sub == "connectors":
        rows = inv.list_connectors(limit=args.limit, q=args.q)
        print(_json.dumps(rows, indent=2))
    elif sub == "api-examples":
        rows = inv.list_api_example_products(limit=args.limit, q=args.q)
        print(_json.dumps(rows, indent=2))
    elif sub == "stale":
        rows = inv.stale_probes(max_age_days=args.days)
        print(_json.dumps(rows, indent=2))
    elif sub == "search":
        out = inv.cross_search(args.q, per_table_limit=args.limit)
        print(_json.dumps(out, indent=2))
    else:
        print(f"unknown inventory subcommand: {sub}")
        return 2
    return 0


def cmd_chat_stats(args: argparse.Namespace) -> int:
    """Summarise the chat agent's per-turn token telemetry.

    Reads the JSONL written by web/backend/llm/usage_log.py and prints
    three rollups:
      1. Per-session totals (input/output/cache split, biggest history).
      2. Worst turns by output cost (output + uncached input).
      3. Tool-call cost ranking (which tools blew up context).

    Use this to answer "what just spiked?" -- the worst-turn rollup
    pinpoints the round-trip; the tool ranking pinpoints the payload.
    """
    import collections
    from pathlib import Path

    if args.path:
        path = Path(args.path).expanduser()
    else:
        env = os.environ.get("STUDIO_USAGE_LOG")
        path = Path(env).expanduser() if env else (
            Path(__file__).resolve().parents[1]
            / "web" / "backend" / "usage.jsonl"
        )
    if not path.exists():
        print(f"no usage log at {path}", file=sys.stderr)
        return 1

    records = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if args.session:
        records = [r for r in records if r.get("session") == args.session]
    if not records:
        print("no records to summarise", file=sys.stderr)
        return 1

    # ---- 1. per-session rollup ----
    by_sess: dict[str, list[dict]] = collections.defaultdict(list)
    for r in records:
        by_sess[r.get("session", "?")].append(r)

    print(f"=== sessions ({len(by_sess)}) -- log: {path}")
    print(f"{'session':10} {'turns':>5} {'in':>7} {'out':>6} "
          f"{'cache_r':>8} {'cache_w':>8} {'hit%':>5} {'pfx':>4} "
          f"{'max_hist':>9}  first_ts")
    for sid, rs in sorted(by_sess.items(),
                          key=lambda kv: -sum(r.get("input_tokens", 0)
                                              + r.get("output_tokens", 0)
                                              for r in kv[1])):
        ti = sum(r.get("input_tokens", 0) for r in rs)
        to = sum(r.get("output_tokens", 0) for r in rs)
        cr = sum(r.get("cache_read", 0) for r in rs)
        cw = sum(r.get("cache_write", 0) for r in rs)
        mh = max((r.get("history_chars", 0) for r in rs), default=0)
        first = rs[0].get("ts", "")[:19]
        # hit% -- share of PREFIX-eligible input served from cache. The
        # denominator is cache_read + uncached input, because a hit reports
        # its tokens under cache_read and NOT under input_tokens.
        denom = cr + ti
        hit = (100.0 * cr / denom) if denom else 0.0
        # pfx -- distinct (tools, system) fingerprints this session used. 1 is
        # the goal: >1 means the advertised surface moved mid-session and every
        # change discarded the whole cached prefix. Blank for providers that
        # do not report one.
        fps = {r.get("prefix_fingerprint") for r in rs if r.get("prefix_fingerprint")}
        pfx = str(len(fps)) if fps else "-"
        print(f"{sid:10} {len(rs):5d} {ti:7d} {to:6d} {cr:8d} {cw:8d} "
              f"{hit:5.1f} {pfx:>4} {mh:9d}  {first}")

    # ---- 2. worst turns ----
    print()
    print(f"=== worst {args.top} turns (by uncached input + output) ===")
    print(f"{'session':10} {'#':>3} {'in':>7} {'out':>6} {'cache_r':>8} "
          f"{'hist_chars':>10}  stop  tool_calls")
    worst = sorted(records,
                   key=lambda r: -(r.get("input_tokens", 0)
                                   - r.get("cache_read", 0)
                                   + r.get("output_tokens", 0)))[:args.top]
    for r in worst:
        tcs = r.get("tool_calls") or []
        tc_summary = ", ".join(
            f"{t['name']}({t['result_chars']})"
            for t in tcs[:5]
        ) or "--"
        print(f"{r.get('session',''):10} {r.get('turn',0):3d} "
              f"{r.get('input_tokens',0):7d} {r.get('output_tokens',0):6d} "
              f"{r.get('cache_read',0):8d} {r.get('history_chars',0):10d}  "
              f"{(r.get('stop_reason') or '')[:8]:8}  {tc_summary}")

    # ---- 3. tool ranking ----
    print()
    print("=== tool-result cost ranking ===")
    print(f"{'tool':30} {'calls':>6} {'total_chars':>12} "
          f"{'avg_chars':>10} {'max_chars':>10}")
    by_tool: dict[str, list[int]] = collections.defaultdict(list)
    for r in records:
        for t in r.get("tool_calls") or []:
            by_tool[t.get("name", "?")].append(t.get("result_chars", 0))
    for name, sizes in sorted(by_tool.items(),
                              key=lambda kv: -sum(kv[1])):
        total = sum(sizes)
        print(f"{name:30} {len(sizes):6d} {total:12d} "
              f"{total // max(len(sizes),1):10d} {max(sizes):10d}")

    return 0


def cmd_agent_stats(args: argparse.Namespace) -> int:
    """Phase-1 analyzer for AGENT_QUALITY_PLAN.md.

    Scans `web/backend/history.db` and writes three artifacts:
      - docs/AGENT_TOOL_USAGE.md       per-tool census
      - docs/AGENT_DATA_GAPS.md        empty/repeated lookup needles
      - docs/AGENT_PROMPT_ADHERENCE.md structural prompt-rule checks
    Read-only against history.db.
    """
    import agent_stats
    out_dir = Path(args.out_dir) if args.out_dir else (
        Path(__file__).resolve().parents[1] / "docs"
    )
    try:
        paths = agent_stats.run(out_dir, db_path=args.history_db)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    for label, p in paths.items():
        print(f"{label:10} -> {p}")
    return 0


# Registry of all runnable probes.  Each entry: (module_path, description).
_PROBES: dict[str, tuple[str, str]] = {
    "connectors":    ("probes.probe_connectors",       "connectors / operations / operation_params"),
    "modules":       ("probes.probe_modules",           "FSR modules, fields, picklists, and teams"),
    "playbooks":     ("probes.probe_playbooks",         "step types, playbook corpus, trigger recipes"),
    "jinja":         ("probes.probe_jinja",             "Jinja filter catalog (live render)"),
    "jinja-backend": ("probes.probe_jinja_backend",     "Jinja filter signatures (backend introspect)"),
    "api-endpoints": ("probes.probe_api_endpoints",     "API endpoint inventory from Hydra root"),
    "step-handlers": ("probes.probe_step_handlers",     "FUNCTION_MAP step handler signatures"),
    "constraints":   ("probes.probe_playbook_constraints", "playbook constraint rules"),
    "cleanup":       ("probes.probe_cleanup",           "remove fsrpb test artifacts from FSR"),
    "jinja-corpus":  ("probes.probe_jinja_corpus",       "mine all Jinja blocks (expr/set/for/if/macro) + filter usage from live workflows"),
    "playbook-steps":("probes.probe_playbook_steps",     "index every step from every FSR playbook JSON export on disk"),
    "op-safety":     ("probes.probe_op_safety",          "classify each op safe/unsafe/unknown for verify_playbook"),
    "conformance":   ("probes.probe_corpus_conformance",  "compile every shipped solution-pack playbook; report fidelity + validator gaps (offline)"),
}


def cmd_chat_review(args: argparse.Namespace) -> int:
    """Mine one chat session for known failure patterns. Prints a
    structured report (or JSON with --json)."""
    import json as _json

    import chat_review
    try:
        report = chat_review.review_session(args.session_id, db_path=args.history_db)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except LookupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(_json.dumps(report.to_dict(), indent=2))
    else:
        print(chat_review.render_text(report))
    return 0


def _indent(text: str, prefix: str = "    ") -> str:
    return "\n".join(prefix + ln for ln in text.splitlines())


def cmd_chat_transcript(args: argparse.Namespace) -> int:
    """Dump a clean chronological transcript of a chat session for
    auditing -- user messages, assistant text, tool calls, tool results,
    and the per-turn ladder snapshots that drive the in-app loop UI.

    Reads `web/backend/history.db.chat_messages` (and friends) via
    `chat_review.load_session`, so anything visible in the History
    tab is also dumpable here without touching the running server.
    """
    import json as _json

    import chat_review
    try:
        s = chat_review.load_session(args.session_id, db_path=args.history_db)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except LookupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    turn_meta = {t["turn"]: t for t in s.get("turns", [])}
    messages = s.get("messages", [])

    if args.json:
        print(_json.dumps({
            "session_id": s["id"],
            "model": s.get("model"),
            "ts_first": s.get("ts_first"),
            "ts_last": s.get("ts_last"),
            "turn_count": s.get("turn_count"),
            "playbook_collection": s.get("playbook_collection"),
            "feedback": s.get("feedback"),
            "latest_push": s.get("latest_push"),
            "turns": [
                {**turn_meta[t], "messages": [
                    m for m in messages if m["turn"] == t
                ]} for t in sorted(turn_meta)
            ],
        }, indent=2, default=str))
        return 0

    print(f"# chat session {s['id']}")
    if s.get("playbook_collection"):
        print(f"# playbook: {s['playbook_collection']}")
    if s.get("model"):
        print(f"# model:    {s['model']}")
    if s.get("ts_first"):
        print(f"# first:    {s['ts_first']}")
    if s.get("ts_last"):
        print(f"# last:     {s['ts_last']}")
    fb = s.get("feedback")
    if fb:
        print(f"# feedback: {fb.get('rating')} -- {fb.get('summary') or ''}")
    push = s.get("latest_push")
    if push:
        print(f"# pushed:   {push.get('collection_name')} ({push.get('ts')})")
    print()

    cur_turn: int | None = None
    for m in messages:
        t = m["turn"]
        if t != cur_turn:
            cur_turn = t
            tm = turn_meta.get(t, {})
            cost = ""
            if tm.get("input_tokens") is not None:
                cost = (
                    f"  in={tm.get('input_tokens')} out={tm.get('output_tokens')}"
                    f" cache_read={tm.get('cache_read', 0)}"
                )
            print(f"── turn {t}{cost} ──")
        kind = m["kind"]
        ts = (m.get("ts") or "")[:19]
        if kind == "user":
            print(f"[{ts}] user:")
            print(_indent(m.get("content") or ""))
        elif kind == "assistant_text":
            print(f"[{ts}] assistant:")
            print(_indent(m.get("content") or ""))
        elif kind == "tool_use":
            args_text = m.get("content") or ""
            if not args.full and len(args_text) > 280:
                args_text = args_text[:280] + " …"
            print(f"[{ts}] tool_use {m.get('name')}({args_text})")
        elif kind == "tool_result":
            payload = m.get("content") or ""
            if not args.full and len(payload) > 280:
                payload = payload[:280] + " …"
            print(f"[{ts}] tool_result #{m.get('name')}: {payload}")
        elif kind == "ladder":
            try:
                snap = _json.loads(m.get("content") or "{}")
            except Exception:
                snap = {}
            rungs = snap.get("rungs") or []
            glyphs = []
            for r in rungs:
                state = r.get("state")
                tag = {"passed": "✓", "failed": "✗",
                       "skipped": "-", "pending": "·"}.get(state, "·")
                glyphs.append(f"{r.get('id', '?')[:5]}{tag}")
            print(
                f"[{ts}] ladder  errs={snap.get('error_count')}"
                f" warns={snap.get('warning_count')}"
                f" achieved=L{snap.get('achieved')}"
                f"  [{' '.join(glyphs)}]"
            )
        else:
            print(f"[{ts}] {kind}: {(m.get('content') or '')[:200]}")
        print()
    return 0


def cmd_find_step_examples(args: argparse.Namespace) -> int:
    """Search the playbook_steps corpus by step type + optional sub-key."""
    import json as _json
    import sqlite3
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    sql = ("SELECT step_name, playbook_name, source, source_path, "
           "arguments_json FROM playbook_steps WHERE step_type_name = ?")
    params: list[object] = [args.step_type]
    if args.contains:
        sql += " AND arguments_json LIKE ?"
        params.append(f"%{args.contains}%")
    sql += " LIMIT ?"
    params.append(args.limit)
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    for r in rows:
        try:
            r["arguments"] = _json.loads(r.pop("arguments_json"))
        except _json.JSONDecodeError:
            pass
    if args.json:
        print(_json.dumps(rows, indent=2))
        return 0
    print(f"{len(rows)} matches for step_type={args.step_type!r}"
          + (f" containing {args.contains!r}" if args.contains else ""))
    for r in rows:
        print(f"  - {r['step_name']!r}  ({r['playbook_name']}, {r['source']})")
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    """Run one or more reference-store probes against the live FSR instance.

    Each probe fetches a slice of FSR's metadata and writes it into
    data/fsr_reference.db.  All probes are idempotent -- re-running them
    updates the store in place without destroying existing data.

    Examples:
      fsrpb probe connectors            # refresh connector / op / param data
      fsrpb probe jinja jinja-backend   # refresh both Jinja probes
      fsrpb probe --all                 # run every probe in sequence
      fsrpb probe --list                # show available probes
    """
    if args.list:
        print("Available probes:")
        for name, (_, desc) in sorted(_PROBES.items()):
            print(f"  {name:<20} {desc}")
        return 0

    targets: list[str] = args.probes
    if args.all:
        # Deterministic order: connectors first (others may depend on it),
        # then modules, playbooks, jinja, jinja-backend, api-endpoints, rest.
        # op-safety must run after connectors (it reads operations rows).
        ordered = ["connectors", "modules", "playbooks", "jinja", "jinja-backend",
                   "api-endpoints", "step-handlers", "constraints", "op-safety"]
        targets = ordered + [k for k in _PROBES if k not in ordered]

    if not targets:
        print("specify probe names or --all  (use --list to see options)", file=sys.stderr)
        return 1

    failed: list[str] = []
    for name in targets:
        if name not in _PROBES:
            close = difflib.get_close_matches(name, list(_PROBES), n=1, cutoff=0.5)
            hint = f"  did you mean {close[0]!r}?" if close else ""
            print(f"unknown probe {name!r}{hint}", file=sys.stderr)
            failed.append(name)
            continue

        module_path, desc = _PROBES[name]
        print(f"\n{'='*60}")
        print(f"probe: {name}  ({desc})")
        print('='*60)
        try:
            import importlib
            mod = importlib.import_module(module_path)
            if getattr(args, "live", False):
                os.environ["FSRPB_PROBE_LIVE"] = "1"
            if getattr(args, "conditional_refetch", False):
                os.environ["FSR_CONDITIONAL_REFETCH"] = "1"
            rc = mod.main()
            if rc:
                print(f"[{name}] exited with code {rc}", file=sys.stderr)
                failed.append(name)
        except Exception as exc:  # noqa: BLE001
            print(f"[{name}] ERROR: {exc}", file=sys.stderr)
            import traceback

            traceback.print_exc()
            failed.append(name)

    if failed:
        print(f"\nFailed probes: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fsrpb")
    p.add_argument("--db", default=str(DEFAULT_DB), help="path to fsr_reference.db")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("refresh", help="rebuild reference store JSON")
    sp.add_argument("--conditional-refetch", action="store_true",
                    help="opt-in Tier-2 freshness: probes fetch via "
                         "conditional_refetch (TTL + If-None-Match) and only "
                         "rewrite changed collections. Default off = always "
                         "re-pull. Live-validate ETags on a box before relying "
                         "on this.")
    sp.set_defaults(func=cmd_refresh)

    sp = sub.add_parser("warm", help="warm a box's catalog: a playbook's needs, stale sections, or --full")
    sp.add_argument("playbook", nargs="?", help="warm only what this playbook uses")
    sp.add_argument("--full", action="store_true", help="re-read everything now")
    sp.add_argument("--instance", metavar="NAME", default=None, help="pyfsr instance (default: .env box)")
    sp.set_defaults(func=cmd_warm)

    sp = sub.add_parser("compile", help="YAML -> FSR JSON")
    sp.add_argument("--instance", metavar="NAME", default=None,
                    help="pyfsr instance to compile for: warms (or reuses) that box's "
                         "catalog and resolves config names / on_remote agents to its ids")
    sp.add_argument("input")
    sp.add_argument("-o", "--output", required=True)
    sp.add_argument("--lax", action="store_true",
                    help="demote unknown_param/unknown_connector/unknown_operation "
                         "to warnings (use for round-trip Path B on decompiled "
                         "playbooks, or when the catalog is behind the connector)")
    sp.set_defaults(func=cmd_compile)

    sp = sub.add_parser("dump-step-params",
        help="audit per-step-type params -- writes Markdown reports")
    sp.add_argument("--out", default="docs/step_params",
                    help="output directory (default: docs/step_params)")
    sp.add_argument("--db", default=str(DEFAULT_DB),
                    help="reference DB path")
    sp.set_defaults(func=cmd_dump_step_params)

    sp = sub.add_parser("audit-shapes",
        help="diff resolver whitelists vs playbook_steps corpus")
    sp.add_argument("--out", default="docs/corpus_audit")
    sp.add_argument("--db", default=str(DEFAULT_DB))
    sp.add_argument("--type", default=None,
                    help="filter to one step_type_name (e.g. ManualInput)")
    sp.set_defaults(func=cmd_audit_shapes)

    sp = sub.add_parser("analyze",
        help="render-path validator: simulate offline + report diagnostics")
    sp.add_argument("input", help="playbook YAML file")
    sp.add_argument("--playbook", default=None,
                    help="name of the workflow within the YAML "
                         "(default: first one)")
    sp.add_argument("--trigger-input", default=None,
                    help="JSON for vars.input.params (e.g. '{\"alert_id\":7}')")
    sp.add_argument("--branch-choices", default=None,
                    help="JSON map of {step_id: branch_label} pinning "
                         "decision routes")
    sp.add_argument("--manual-choices", default=None,
                    help="JSON map of {step_id: option_label} pinning "
                         "manual_input choices")
    sp.add_argument("--execute-safe-ops", action="store_true",
                    help="run read-only connector ops live for real "
                         "outputs (default: pure offline)")
    sp.add_argument("--json", action="store_true",
                    help="emit the full analyzer payload as JSON to stdout")
    sp.set_defaults(func=cmd_analyze)

    sp = sub.add_parser("pull", help="fetch a single playbook (+ ref deps) as YAML")
    sp.add_argument("playbook", help="workflow name or UUID")
    sp.add_argument("-o", "--output", default=None)
    sp.set_defaults(func=cmd_pull)

    sp = sub.add_parser("pull-settings",
                        help="write a live collection's Configuration values back into a settings YAML")
    sp.add_argument("input", help="the collection's YAML file (rewritten in place)")
    sp.add_argument("--instance", metavar="NAME", required=True,
                    help="pyfsr instance holding the collection")
    sp.add_argument("--dry-run", action="store_true",
                    help="report what would change; write nothing")
    sp.set_defaults(func=cmd_pull_settings)

    sp = sub.add_parser("pull-collection",
                        help="fetch every playbook in a collection as YAML")
    sp.add_argument("collection", help="collection name or UUID")
    sp.add_argument("-o", "--output", default=None)
    sp.set_defaults(func=cmd_pull_collection)

    sp = sub.add_parser("routes",
                        help="list a playbook's workflow_routes with resolved step names")
    sp.add_argument("playbook", help="workflow name, UUID, or 'Collection:Name'")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_routes)

    sp = sub.add_parser("inspect",
                        help="dump a live playbook's steps + routes + layout (canvas debug)")
    sp.add_argument("playbook", help="workflow name, UUID, or 'Collection:Name'")
    sp.add_argument("--json", action="store_true",
                    help="JSON output (default)")
    sp.add_argument("--table", action="store_true",
                    help="human-readable two-table layout instead of JSON")
    sp.add_argument("--task", default=None,
                    help="overlay execution status from this task_id "
                         "(historical-steps); marks each route TRAVERSED if "
                         "both endpoints executed in the run")
    sp.set_defaults(func=cmd_inspect)

    sp = sub.add_parser("canvas-check",
                        help="lint a live playbook for canvas-rendering bugs "
                             "(orphan routes, missing layout, decision branches "
                             "with no matching route)")
    sp.add_argument("playbook", help="workflow name, UUID, or 'Collection:Name'")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_canvas_check)

    sp = sub.add_parser("diff", help="semantic diff: local YAML vs live collection")
    sp.add_argument("input", help="local YAML")
    sp.add_argument("-c", "--collection", default=None,
                    help="live collection name (defaults to YAML's collection name)")
    sp.set_defaults(func=cmd_diff)

    sp = sub.add_parser("jinja", help="render a Jinja template against a run env / inline context")
    sp.add_argument("template", help="Jinja template string, e.g. '{{ vars.steps.Get_org.records[0].id }}'")
    sp.add_argument("--from-pb-execution", default=None,
                    help="seed context from a past run (workflow PK or task_id)")
    sp.add_argument("--input", default=None,
                    help="JSON file path or inline JSON to merge into context")
    sp.add_argument("--bind", action="append", default=[],
                    help="KEY=VALUE override (repeatable; dotted keys nest under vars). "
                         "Value is JSON-parsed if possible, else plain string")
    sp.set_defaults(func=cmd_jinja)

    sp = sub.add_parser("env", help="dump a past run's vars/steps Jinja context")
    sp.add_argument("pb_execution", help="workflow PK (integer) or task_id (UUID)")
    sp.add_argument("--task-id", action="store_true",
                    help="force UUID-as-task_id resolution (rarely needed; auto-detected)")
    sp.add_argument("--summary", action="store_true",
                    help="print a one-line-per-key index instead of full JSON")
    sp.set_defaults(func=cmd_env)

    sp = sub.add_parser(
        "mock-from-run",
        help="write a successful past run's step outputs into YAML as mock_result",
    )
    sp.add_argument("input", help="playbook YAML file to mock")
    sp.add_argument("--run", required=True, metavar="TASK_ID|latest",
                    help="a finished run's task_id or pk, or 'latest' (newest finished run "
                         "of the playbook with a successful connector/code_snippet step)")
    sp.add_argument("--instance", required=True, metavar="ALIAS",
                    help="pyfsr instance alias the run lives on (registry, not .env)")
    sp.add_argument("--playbook", metavar="NAME",
                    help="playbook name when the YAML holds several")
    sp.add_argument("--out", metavar="FILE",
                    help="write the mocked YAML here (default: stdout)")
    sp.add_argument("--steps", metavar="A,B",
                    help="mock exactly these steps (any type, record-mutating included); "
                         "default is every executed connector/code_snippet step")
    sp.add_argument("--max-items", type=int, default=20, metavar="N",
                    help="truncate every list in a captured output to N items (default 20; "
                         "each truncation is reported and noted in the YAML)")
    sp.add_argument("--redact", action="store_true",
                    help="replace e-mail, IPv4, bearer tokens and secret-named keys "
                         "in the captured output (public-repo hygiene)")
    sp.set_defaults(func=cmd_mock_from_run)

    sp = sub.add_parser("health", help="list configured connectors; --probe to live-check")
    sp.add_argument("connector", nargs="?",
                    help="connector name (omit to list all configured); single-name always probes")
    sp.add_argument("--version", default=None, help="connector version (default: looked up live)")
    sp.add_argument("--config", default=None,
                    help="config UUID to test (when a connector has multiple configurations)")
    sp.add_argument("--probe", action="store_true",
                    help="when listing all, also healthcheck each one (one extra round-trip per connector)")
    sp.add_argument("--json", action="store_true", help="emit JSON instead of grouped tables")
    sp.set_defaults(func=cmd_health)

    sp = sub.add_parser("run-op", help="fire a single connector operation in isolation")
    sp.add_argument("connector")
    sp.add_argument("operation")
    sp.add_argument("--params", default=None, help="JSON string or path to a JSON file")
    sp.add_argument("--version", default=None, help="override connector version (default: store)")
    sp.add_argument("--config", default=None, help="connector config name")
    sp.set_defaults(func=cmd_run_op)

    sp = sub.add_parser(
        "warmup",
        help="warm a reference-catalog copy from the live box (writes only --db)")
    # dest is not "db": the top-level --db has a default that a subparser would overwrite.
    sp.add_argument("--db", dest="warm_db", required=True,
                    help="reference DB to warm; created from the packaged catalog when absent. "
                         "The packaged file and the dev corpus are refused.")
    sp.add_argument("--label", default=None,
                    help="instance label stamped into _catalog_meta (default: FSR_INSTANCE_LABEL)")
    sp.set_defaults(func=cmd_warmup)

    sp = sub.add_parser("run-playbook", help="manually trigger a deployed playbook")
    sp.add_argument("playbook", help="workflow name, UUID, or 'Collection:Name'")
    sp.add_argument("--collection", default=None,
                    help="restrict name lookup to this collection (disambiguates duplicates)")
    sp.add_argument("--input", default=None, help="JSON string or path to a JSON file (designer-run mode)")
    sp.add_argument("--record", default=None, metavar="MODULE:UUID",
                    help="fire as record-context Execute (cybersponse.action triggers); e.g. alerts:db7afbf7-...")
    sp.add_argument("--follow", action="store_true",
                    help="poll task status until terminal (finished/failed/terminated/skipped)")
    sp.add_argument("--follow-interval", type=int, default=3, help="seconds between polls (default 3)")
    sp.add_argument("--follow-timeout", type=int, default=300, help="give up after N seconds (default 300)")
    sp.add_argument("--mock", action="store_true",
                    help="trigger with useMockOutput=true / globalMock=true so each step "
                         "returns its arguments.mock_result instead of executing live; useful "
                         "for validating playbook plumbing when the target connector is not "
                         "yet configured. Default: off.")
    sp.set_defaults(func=cmd_run_playbook)

    sp = sub.add_parser("steps", help="inspect a playbook run's per-step audit log by task_id")
    sp.add_argument("task_id", help="task_id from `run-playbook` output")
    sp.add_argument("-v", "--verbose", action="store_true", help="dump each step's args/input/result JSON")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_steps)

    sp = sub.add_parser("status", help="list recent import_jobs and their state")
    sp.add_argument("-n", "--limit", type=int, default=10)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("purge",
                        help="hard-delete one or more playbooks (workflows) "
                             "by name or UUID; never touches the parent "
                             "collection or step rows")
    sp.add_argument("target", nargs="+",
                    help="workflow name(s) or UUID(s)")
    sp.add_argument("--dry-run", action="store_true",
                    help="show counts without deleting")
    sp.set_defaults(func=cmd_purge)

    sp = sub.add_parser("push", help="compile + POST to /api/3/import_jobs (upsert)")
    sp.add_argument("input")
    drift = sp.add_mutually_exclusive_group()
    drift.add_argument("--take-box", action="store_true",
                       help="when the box's Configuration values differ from the YAML, "
                            "rewrite the YAML's values from the box (comments kept) and push")
    drift.add_argument("--overwrite-box", action="store_true",
                       help="when the box's Configuration values differ from the YAML, "
                            "publish the YAML values anyway (box-only vars stay on the box)")
    sp.add_argument("--instance", metavar="NAME", default=None,
                    help="pyfsr instance to push to (instead of FSR_BASE_URL / .env); "
                         "compiles against that box's auto-warmed catalog")
    sp.add_argument("--no-box-catalog", action="store_true",
                    help="compile against --db instead of the target box's auto-warmed catalog")
    sp.add_argument("--url", metavar="URL",
                    help="FortiSOAR base URL (overrides FSR_BASE_URL / .env)")
    sp.add_argument("--user", metavar="USER",
                    help="FortiSOAR username (overrides FSR_USERNAME / .env)")
    sp.add_argument("--password", metavar="PASS",
                    help="FortiSOAR password (overrides FSR_PASSWORD / .env)")
    sp.add_argument("--mode",
                    choices=["safe", "replace", "create", "update", "upsert"],
                    default="safe",
                    help="safe (default): preflight + restore recycled rows, "
                         "then PUT or POST. No hard-delete on this path. "
                         "create: POST only (409 on UUID/name collision). "
                         "update: PUT in-place (preserves unmodeled fields). "
                         "replace: hard-purge then POST -- gated on "
                         "FSR_ALLOW_HARD_DELETE; use only for recovery.")
    sp.add_argument("--json", action="store_true", help="print response JSON to stdout")
    sp.add_argument("--no-activate", action="store_true",
                    help="push workflows exactly as authored (keep an isActive: "
                         "false recipe inactive). Default: push activates the "
                         "workflows it writes -- an inactive push looks like a "
                         "successful deploy until the first run dies with "
                         "CS-WF-1 (referenced playbook non-existent or Inactive).")
    sp.add_argument("--force-large-purge", action="store_true",
                    help="replace mode: bypass the >50-workflow / >500-step "
                         "safety cap. Required only when an intentional purge "
                         "exceeds the cap.")
    sp.add_argument("--allow-foreign-loss", action="store_true",
                    help="safe mode: proceed even if the target collection "
                         "contains workflows not in this YAML. Bulkupsert "
                         "will cascade-remove them. Use only when you "
                         "intentionally want to drop them.")
    sp.add_argument("--confirm-overwrite", action="store_true",
                    help="replace mode: proceed even when the target "
                         "collection contains out-of-band workflows (added "
                         "via the FSR UI after your last pull). Without this "
                         "flag, replace mode refuses to purge when drift is "
                         "detected, preventing a silent clobber of UI edits.")
    sp.add_argument("--allow-compile-errors", action="store_true",
                    help="slip-probe only: push a playbook that fsrpb blocks, so a known-bad case "
                         "can be run live. Not for real pushes.")
    sp.add_argument("--skip-connector-check", action="store_true",
                    help="skip the live connector-installation preflight "
                         "(warnings only by default). Use when pushing to a "
                         "box that will have connectors installed later.")
    sp.set_defaults(func=cmd_push)

    sp = sub.add_parser("validate", help="validate YAML against the store")
    sp.add_argument("input")
    sp.add_argument("--json", action="store_true", help="emit errors as JSON on stdout")
    sp.set_defaults(func=cmd_validate)

    sp = sub.add_parser(
        "graph",
        help="render a YAML playbook's step flow as an ASCII graph "
             "(flags unreachable steps)",
    )
    sp.add_argument("input")
    sp.add_argument("--json", action="store_true", help="emit the graphs as JSON")
    sp.set_defaults(func=cmd_graph)

    sp = sub.add_parser(
        "verify",
        help="forcing-function pre-submit gate: compile + typed walk + "
             "schema checks (+ optional live probe)",
    )
    sp.add_argument("input")
    sp.add_argument("--playbook", default=None,
                    help="which playbook to verify (default: first in collection)")
    sp.add_argument("--live-probe", action="store_true",
                    help="probe safe ops via run_op for true output shapes")
    sp.add_argument("--verbose", action="store_true",
                    help="include full typed_walk + per-step shapes in evidence")
    sp.add_argument("--json", action="store_true",
                    help="emit raw result as JSON on stdout")
    sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser(
        "doctor",
        help="print the probe-derived param-type table for a connector",
    )
    sp.add_argument("connector", help="connector name (use `find_connector` to discover)")
    sp.add_argument("--op", default=None,
                    help="filter to ops whose name contains this substring")
    sp.add_argument("--json", action="store_true",
                    help="emit the table as JSON on stdout")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser(
        "resolve",
        help="Compiles+Runs gate: structural validation + live prechecks "
             "(connector installed, picklist values resolvable)",
    )
    sp.add_argument("input")
    sp.add_argument("--json", action="store_true",
                    help="emit full result as JSON on stdout")
    sp.set_defaults(func=cmd_resolve)

    sp = sub.add_parser(
        "diagnose",
        help="diagnose a failed run by re-rendering step args against "
             "the run's vars env (read-only)",
    )
    sp.add_argument("yaml", help="path to the playbook YAML")
    sp.add_argument("pb_execution",
                    help="workflow PK or task_id of the run")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_diagnose)

    sp = sub.add_parser(
        "picklist",
        help="picklist exploration + resolution against the live FSR",
    )
    psub = sp.add_subparsers(dest="picklist_cmd", required=True)
    psub.add_parser("list", help="every picklist listName.name") \
       .set_defaults(func=cmd_picklist)
    pl_show = psub.add_parser("show", help="items of one picklist")
    pl_show.add_argument("name")
    pl_show.set_defaults(func=cmd_picklist)
    pl_ff = psub.add_parser("for-field",
                            help="auto-discover picklist behind a field")
    pl_ff.add_argument("module")
    pl_ff.add_argument("field")
    pl_ff.set_defaults(func=cmd_picklist)
    pl_res = psub.add_parser("resolve", help="friendly value -> IRI")
    pl_res.add_argument("value")
    pl_res.add_argument("--name", default=None,
                        help="picklist listName.name (overrides discovery)")
    pl_res.add_argument("--module", default=None)
    pl_res.add_argument("--field", default=None)
    pl_res.set_defaults(func=cmd_picklist)

    sp = sub.add_parser(
        "jinja-filter",
        help="search the jinja filter catalog (and corpus examples)",
    )
    sp.add_argument("query", help="filter name or substring")
    sp.add_argument("--examples", action="store_true",
                    help="show real corpus expressions instead of hits")
    sp.add_argument("--limit", type=int, default=8)
    sp.set_defaults(func=cmd_jinja_filter)

    sp = sub.add_parser(
        "search",
        help="FTS over the live playbook corpus (one-positional)",
    )
    sp.add_argument("query")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser(
        "recipe",
        help="look up persisted recipes (use generate-recipe to create)",
    )
    rsub = sp.add_subparsers(dest="recipe_cmd", required=True)
    rf = rsub.add_parser("find", help="search by name/connector/kind")
    rf.add_argument("query", nargs="?", default="")
    rf.add_argument("--kind", default=None,
                    help="threat_feed | data_ingest")
    rf.add_argument("--limit", type=int, default=10)
    rf.add_argument("--yaml", action="store_true",
                    help="print just the yaml_template if exactly one hit")
    rf.set_defaults(func=cmd_recipe)
    rs_show = rsub.add_parser("show",
                              help="print one recipe by exact name")
    rs_show.add_argument("name")
    rs_show.add_argument("--yaml", action="store_true",
                         help="print yaml_template only")
    rs_show.set_defaults(func=cmd_recipe, query=None, kind=None, limit=1)

    sp = sub.add_parser(
        "demo",
        help="reset the configured FSR to a clean demo state",
    )
    dsub = sp.add_subparsers(dest="demo_cmd", required=True)
    sp_prep = dsub.add_parser(
        "prep",
        help="purge leftover fsrpb-test collections (FSR_ALLOW_E2E gated)",
    )
    sp_prep.add_argument("--pattern", action="append", default=[],
                         help="extra glob to purge (repeatable)")
    sp_prep.set_defaults(func=cmd_demo_prep)

    sp = sub.add_parser(
        "evals",
        help="LLM-evaluation harness: score each model's authoring on "
             "the task corpus (Compiles / Runs / Works + gold-fixture byte-equal)",
    )
    sp.add_argument("--models", default="agentic_frank",
                    help="comma-separated provider names. NOTE: only gold and "
                         "echo are truly box-free. Every agentic_* provider "
                         "runs a REAL tool loop, and those tools call a live "
                         "appliance (connector healthcheck, record reads) -- so "
                         "a slow or degraded box shows up as lower scores and "
                         "reads as an agent regression. Trust `mode=tool_"
                         "selection` fixtures (appliance-light, see "
                         "`make tool-gate`); treat `mode=investigation` scores "
                         "as suspect unless the box is known healthy. Set "
                         "FSR_TIMEOUT to bound the appliance calls. "
                         "DEFAULT: agentic_frank -- free, GLM 5.2 on the "
                         "Fortilab gateway, and a real tool loop, so it is the "
                         "only free provider that can score tool_selection. "
                         "FREE, no LLM: gold, echo -- but these only generate "
                         "YAML, so they score 0/0 on tool_selection fixtures; "
                         "ask for them explicitly when you want the compiler "
                         "path alone. "
                         "Other free tool loop: "
                         "agentic_lmstudio (needs LM Studio on :1234). "
                         "PAID: anthropic, openai, agentic_anthropic, "
                         "agentic_openai_api (= the production gpt-4.1-mini; "
                         "use only when the question is about that model).")
    sp.add_argument("--repeat", type=int, default=1,
                    help="run the matrix N times and print a per-model "
                         "consistency screen instead of one matrix; a model "
                         "is 'consistent' only if every fixture passes every "
                         "repeat")
    sp.add_argument("--tasks", default=None,
                    help="comma-separated task names; default = all")
    sp.add_argument("--live", action="store_true",
                    help="enable live Runs gate (resolve + dry-run) "
                         "against the live FSR")
    sp.add_argument("--offline", action="store_true",
                    help="bind the agent's tools to the simulated client and "
                         "strip the FSR_* credentials (= EVAL_OFFLINE=1). A "
                         "degrading box otherwise scores as agent regression.")
    sp.add_argument("--bundle", default=None, metavar="NAME",
                    help="serve the offline record surface (/api/3, "
                         "/api/query) from a fixture bundle instead of "
                         "empty-but-ok (= EVAL_FIXTURE_BUNDLE). "
                         "`soc_invest_surface` covers the invest_* fixtures; "
                         "without it they triage a box holding no records.")
    sp.add_argument("--json", action="store_true",
                    help="emit the full matrix as JSON on stdout")
    sp.add_argument("--save", action="store_true",
                    help="archive matrix.json + report.md under "
                         "data/eval_runs/<run_id>/ (auto-implied by "
                         "--baseline)")
    sp.add_argument("--replay", default=None, metavar="RUN_ID",
                    help="re-score an archived run with today's graders -- no "
                         "model call, sub-second. Grading and generation are "
                         "separate problems and only one needs a model. Use "
                         "this to iterate on gates/ir_assertions; it CANNOT "
                         "measure a prompt or tool-description change, because "
                         "the agent's behavior is frozen at capture time.")
    sp.add_argument("--baseline", default=None,
                    help="prior run id to diff against; prints a "
                         "per-cell delta table after the matrix")
    sp.add_argument("--list-runs", action="store_true",
                    help="list archived eval run ids and exit")
    sp.set_defaults(func=cmd_evals)

    sp = sub.add_parser(
        "agreement",
        help="publish the per-task agreement between a screen (--repeat) run "
             "and a confirm one: does the free lane still predict the paid "
             "one, and on which fixtures does it not?",
    )
    sp.add_argument("--screen", default=None, metavar="RUN_ID",
                    help="archived --repeat run for side A (any lane; "
                         "conventionally the cheaper one)")
    sp.add_argument("--confirm", default=None, metavar="RUN_ID",
                    help="archived --repeat run for side B, naming a "
                         "DIFFERENT lane. Pair it with `attribute` on either "
                         "side to blame a disagreement on the model or the "
                         "substrate rather than both at once.")
    sp.add_argument("--list-screens", action="store_true",
                    help="list archived --repeat runs and exit")
    sp.add_argument("--json", action="store_true",
                    help="emit the agreement report as JSON")
    sp.set_defaults(func=cmd_agreement)

    sp = sub.add_parser(
        "matrix",
        help="ONE testing entry point: run the corpus in a named LANE "
             "(screen = free/offline Frank, confirm = paid/live) and archive "
             "it with the lane stamped in, so two runs can be diffed only "
             "when they measured the same world",
    )
    sp.add_argument("--lane", default="screen",
                    choices=["screen", "confirm", "attribute"],
                    help="screen (DEFAULT): agentic_frank/GLM-5.2, offline, "
                         "soc_invest_surface bundle -- free and box-free, run "
                         "it on every change. confirm: agentic_openai_api "
                         "against a live appliance -- costs credits, needs "
                         "--live-ok, and exists to answer one question at "
                         "milestones: does the free lane still predict the "
                         "paid one? attribute: the paid model on the FREE "
                         "substrate -- costs credits but touches no box, and "
                         "exists so a screen-vs-confirm disagreement can be "
                         "pinned on the model or the substrate instead of "
                         "guessed at")
    sp.add_argument("--mode", default="all",
                    help="corpus slice, taken from each fixture's own `mode` "
                         "field: all (default), routing, invest, enhance, "
                         "repair, refuse, authoring -- plus `gate`, the five "
                         "name-pinned fixtures `make tool-gate` diffs against "
                         "its baseline")
    sp.add_argument("--tasks", default=None,
                    help="explicit comma-separated task names; overrides "
                         "--mode")
    sp.add_argument("--repeat", type=int, default=1,
                    help="run N times and print the consistency screen; a "
                         "single run lies (auto-memory: model screening "
                         "doctrine). Milestones only -- it is N times the "
                         "wall clock and, on the confirm lane, N times the "
                         "bill.")
    sp.add_argument("--baseline", default=None,
                    help="prior run id to diff against. The differ refuses "
                         "when the lanes/substrates/scorer disagree.")
    sp.add_argument("--live-ok", action="store_true",
                    help="deliberate opt-in required by any lane that spends "
                         "money or reaches a box")
    sp.add_argument("--json", action="store_true",
                    help="emit the full matrix as JSON on stdout")
    sp.set_defaults(func=cmd_matrix)

    sp = sub.add_parser(
        "chat-drive",
        help="drive ONE scenario through the live connector's chat_turn, "
             "score it (recall/quality/render), and print a verdict with the "
             "prompt lever for each failing gate",
    )
    sp.add_argument("--task", default=None,
                    help="existing investigation task fixture name "
                         "(e.g. invest_outbound_cleartext_c2)")
    sp.add_argument("--message", default=None,
                    help="ad-hoc scenario message (no fixture scoring)")
    sp.add_argument("--intent", default="triage", help="triage | build")
    sp.add_argument("--record", default=None,
                    help="optional record context: JSON string or path")
    sp.add_argument("--version", default="0.3.116",
                    help="deployed connector version to drive")
    sp.add_argument("--config", default="fsrpb-live",
                    help="connector config name")
    sp.add_argument("--capture-fixture", action="store_true",
                    help="(A2) propose a tasks/*.json + golden trace from this "
                         "run for review (ad-hoc --message runs only)")
    sp.add_argument("--json", action="store_true",
                    help="also emit the full run summary as JSON")
    sp.set_defaults(func=cmd_chat_drive)

    sp = sub.add_parser(
        "assert",
        help="Works gate: assert post-run outcomes (record exists, "
             "field equals, count) against the live FSR",
    )
    sp.add_argument("input",
                    help="path to JSON file with a list of assertions, "
                         "'-' for stdin, or an inline JSON array")
    sp.add_argument("--json", action="store_true",
                    help="emit full result as JSON on stdout")
    sp.set_defaults(func=cmd_assert)

    sp = sub.add_parser(
        "generate-recipe",
        help="generate an ingestion playbook collection from a connector info.json",
    )
    sp.add_argument("--kind", required=True, choices=["threat-feed", "data-ingest"], help="recipe kind")
    sp.add_argument("--info-json", required=True, help="path to connector info.json")
    sp.add_argument("--config-uuid", default="REPLACE_WITH_CONFIG_UUID",
                    help="FSR connector instance UUID; user replaces post-import if omitted")
    sp.add_argument("-o", "--output", default=None, help="write FSR JSON to this path; otherwise stdout")
    # data-ingest only
    sp.add_argument("--target-module", default="alerts",
                    help="(data-ingest) module IRI segment, e.g. 'alerts' or 'incidents' (default: alerts)")
    sp.add_argument("--fetch-op", default=None,
                    help="(data-ingest) override fetch op name when auto-detect picks the wrong one")
    sp.add_argument("--dedup-field", default=None,
                    help="(data-ingest) vendor field used as sourceId for dedup (auto-detected from op output_schema)")
    sp.add_argument("--severity-field", default="severity",
                    help="(data-ingest) field on each item carrying the vendor severity enum")
    sp.add_argument("--status-field", default="status",
                    help="(data-ingest) field on each item carrying the vendor status enum")
    sp.add_argument("--severity-enum", default=None,
                    help="(data-ingest) comma-separated vendor severity values, e.g. 'CRITICAL,HIGH,MEDIUM,LOW'")
    sp.add_argument("--status-enum", default=None,
                    help="(data-ingest) comma-separated vendor status values, e.g. 'Open,Investigating,Closed'")
    sp.add_argument("--skip-prechecks", action="store_true",
                    help="skip live-FSR prechecks (connector installed, "
                         "picklist values resolvable). Use offline.")
    sp.set_defaults(func=cmd_generate_recipe)

    sp = sub.add_parser(
        "validate-ingestion",
        help="run optional ingestion ruleset(s) against an FSR JSON collection export",
    )
    sp.add_argument("input", help="path to FSR workflow_collections JSON")
    sp.add_argument(
        "--rulesets",
        default="auto",
        help="comma list: data-ingest, feed-ingest, or 'auto' (detect from tags+steps). Default: auto",
    )
    sp.add_argument("--json", action="store_true", help="emit issues as JSON on stdout")
    sp.add_argument("--info-json", default=None,
                    help="connector info.json path (auto-detected next to or above the playbook file if omitted)")
    sp.set_defaults(func=cmd_validate_ingestion)

    sp = sub.add_parser(
        "connector-audit",
        help="score connector repos against the completeness standard (mocks per op, tests using them, pydantic models, ingestion, field-mapping doc, screenshots)",
    )
    sp.add_argument("repos", nargs="*", help="connector repo directories (with info.json)")
    sp.add_argument("--root", default=None,
                    help="scan every subdirectory of this root holding an info.json (e.g. ~/PycharmProjects/ConnectorsV2)")
    sp.add_argument("--json", action="store_true", help="emit full reports as JSON")
    sp.set_defaults(func=cmd_connector_audit)

    sp = sub.add_parser("decompile", help="FSR JSON -> YAML")
    sp.add_argument("input")
    sp.add_argument("-o", "--output", default=None)
    sp.add_argument("-w", "--workflow", default=None,
                    help="filter to a single workflow by exact name")
    sp.add_argument("--no-layout", action="store_true",
                    help="drop step positions and uuids (top/left/uuid): easier to read, still compiles")
    sp.add_argument("--raw", action="store_true",
                    help="the old internal dump (iris, resolved routes) instead of the authoring YAML")
    sp.set_defaults(func=cmd_decompile)

    sp = sub.add_parser("roundtrip", help="FSR JSON round-trip semantic diff")
    sp.add_argument("input")
    sp.set_defaults(func=cmd_roundtrip)

    sp = sub.add_parser("find", help="find playbooks by step-type / connector / op / caller / text")
    sp.add_argument("--step-type", help="WorkflowStepType name (Connectors, ManualInput, Decision, …)")
    sp.add_argument("--connector", help="connector name in any step's arguments.connector")
    sp.add_argument("--operation", help="operation name in any step's arguments.operation")
    sp.add_argument("--calls", help="playbooks that workflow_reference this name/uuid")
    sp.add_argument("--text", help="any substring in any step's serialized arguments")
    sp.add_argument("--collection", help="restrict to one collection (name)")
    sp.add_argument("--active", action="store_true", help="only isActive=true")
    sp.add_argument("--triggered-by",
                    choices=["on-create", "on-update", "on-delete",
                             "pre-create", "pre-update", "pre-delete"],
                    help="playbooks listening to this record-event (requires --module)")
    sp.add_argument("--module", help="module name (alerts, incidents, …) -- used with --triggered-by")
    sp.add_argument("--writes-to", metavar="MODULE",
                    help="playbooks with create_record / update_record / approval against this module")
    sp.add_argument("--json", action="store_true", help="emit JSON")
    sp.set_defaults(func=cmd_find)

    sp = sub.add_parser("inputs", help="list/respond to pending manual_input prompts")
    isub = sp.add_subparsers(dest="inputs_cmd", required=True)

    sp_list = isub.add_parser("list", help="show all pending manual_input prompts")
    sp_list.add_argument("--json", action="store_true")
    sp_list.set_defaults(func=cmd_inputs_list)

    sp_show = isub.add_parser("show", help="show form schema + button options for one prompt")
    sp_show.add_argument("id", type=int, help="manual-wf-input pk")
    sp_show.add_argument("--json", action="store_true")
    sp_show.set_defaults(func=cmd_inputs_show)

    sp_resp = isub.add_parser("respond", help="submit a response and resume the run")
    sp_resp.add_argument("id", type=int, help="manual-wf-input pk (from `inputs list`)")
    sp_resp.add_argument("--option", help="button label to pick (default: primary option)")
    sp_resp.add_argument("--vars", help="JSON dict of inputVariable values")
    sp_resp.add_argument("--task-id", help="task_id from the original trigger (helps resolve wf pk)")
    sp_resp.add_argument("--json", action="store_true")
    sp_resp.set_defaults(func=cmd_inputs_respond)

    sp = sub.add_parser("triggers", help="list manual-trigger playbooks for a module")
    sp.add_argument("module", nargs="?", default=None,
                    help="module name (alerts, incidents, indicators, …); omit for all")
    sp.add_argument("--inactive", action="store_true",
                    help="include unpublished playbooks (isActive=false)")
    sp.add_argument("--json", action="store_true", help="emit raw JSON")
    sp.set_defaults(func=cmd_triggers)

    sp = sub.add_parser("explain", help="describe a store entity")
    sp.add_argument("kind", choices=["connector", "step", "handler",
                                      "filter", "module", "recipe"])
    sp.add_argument("name")
    sp.set_defaults(func=cmd_explain)

    sp = sub.add_parser(
        "hub",
        help="search / browse the FortiSOAR Content Hub connector catalog",
        description=cmd_hub.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    hub_sub = sp.add_subparsers(dest="hub_cmd", required=True)

    h = hub_sub.add_parser("search", help="search connectors by name/category/description")
    h.add_argument("query", help="search term")

    h = hub_sub.add_parser("show", help="show ops and params for a specific connector")
    h.add_argument("name", help="connector name (e.g. abuseipdb)")

    h = hub_sub.add_parser("list", help="list all catalog connectors")
    h.add_argument("--category", help="filter by category (partial match)")

    sp.set_defaults(func=cmd_hub)

    sp = sub.add_parser("runs", help="list recent workflow runs (default: failed only)")
    sp.add_argument("--all", action="store_true",
                    help="include successful runs (default: failed/errored only)")
    sp.add_argument("--status", help="explicit status filter "
                    "(comma-separated, e.g. 'failed,finished_with_error,terminated')")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_runs)

    sp = sub.add_parser(
        "e2e",
        help="end-to-end test runner: compile→push→trigger→poll→assert→cleanup",
        description=cmd_e2e.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    e2e_sub = sp.add_subparsers(dest="e2e_cmd", required=True)
    e_run = e2e_sub.add_parser("run", help="run a single .test.yaml")
    e_run.add_argument("test", help="path to <fixture>.test.yaml")
    e_run.add_argument("--keep", action="store_true",
                       help="leave the deployed collection in place after the run")
    e_all = e2e_sub.add_parser("all",
                               help="run every *.test.yaml in a directory and report PASS/FAIL summary")
    e_all.add_argument("--dir", default=None,
                       help="search dir for *.test.yaml (default: examples/)")
    e_all.add_argument("--keep", action="store_true",
                       help="leave deployed collections in place after each run")
    e_all.add_argument("--no-cleanup", action="store_true",
                       help="skip the pre-pass purge of stale demo/test collections")
    e_all.add_argument("--json", action="store_true",
                       help="emit machine-readable per-test results to stdout")
    e_all.add_argument("--verbose", action="store_true",
                       help="show per-step run output for each test (default: summary only)")
    e_cln = e2e_sub.add_parser("cleanup",
                               help="hard-purge demo/test collections by glob")
    e_cln.add_argument("patterns", nargs="*",
                       help="name glob(s); defaults to FSRPB Demo* / Compiler Demo* / *__fsrpb_probe__*")
    sp.set_defaults(func=cmd_e2e)

    sp = sub.add_parser("mcp", help="start the MCP server (stdio transport)")
    sp.set_defaults(func=cmd_mcp)

    sp = sub.add_parser("inventory",
                        help="audit what the SQLite reference store knows")
    isub = sp.add_subparsers(dest="inv_cmd", required=True)
    isub.add_parser("summary", help="row counts, trust, last probes, catalog")
    sp_c = isub.add_parser("connectors", help="list connectors with trust badges")
    sp_c.add_argument("-q", default=None, help="filter substring")
    sp_c.add_argument("--limit", type=int, default=50)
    sp_a = isub.add_parser("api-examples",
                           help="top products in api_examples_catalog")
    sp_a.add_argument("-q", default=None, help="filter substring")
    sp_a.add_argument("--limit", type=int, default=50)
    sp_s = isub.add_parser("stale", help="probes older than --days")
    sp_s.add_argument("--days", type=int, default=7)
    sp_x = isub.add_parser("search",
                           help="cross-table search: connectors/ops/jinja/api examples")
    sp_x.add_argument("q", help="search needle")
    sp_x.add_argument("--limit", type=int, default=5,
                      help="per-table result cap")
    sp.set_defaults(func=cmd_inventory)

    sp = sub.add_parser(
        "chat-review",
        help="mine one chat session for known failure patterns",
    )
    sp.add_argument("session_id",
                    help="chat session id (from /api/history/sessions or "
                         "the History tab)")
    sp.add_argument("--history-db", default=None,
                    help="path to web/backend/history.db (defaults to "
                         "STUDIO_HISTORY_DB env or the standard location)")
    sp.add_argument("--json", action="store_true",
                    help="emit structured report as JSON on stdout")
    sp.set_defaults(func=cmd_chat_review)

    sp = sub.add_parser(
        "chat-transcript",
        help="dump a clean chronological transcript (user / assistant / tools / "
             "ladder snapshots) for a chat session -- for auditing",
    )
    sp.add_argument("session_id",
                    help="chat session id (from /api/history/sessions or "
                         "the History tab)")
    sp.add_argument("--history-db", default=None,
                    help="path to web/backend/history.db (defaults to "
                         "STUDIO_HISTORY_DB env or the standard location)")
    sp.add_argument("--json", action="store_true",
                    help="emit structured transcript as JSON on stdout")
    sp.add_argument("--full", action="store_true",
                    help="don't truncate tool args / results (default caps at 280 chars)")
    sp.set_defaults(func=cmd_chat_transcript)

    sp = sub.add_parser(
        "find-step-examples",
        help="search the playbook_steps corpus for real-world examples of a step type",
    )
    sp.add_argument("step_type",
                    help="step_types.name e.g. ManualInput, Decision, SetVariable")
    sp.add_argument("--contains", default=None,
                    help="optional substring that must appear in arguments_json "
                         "(e.g. 'ipv4', 'formType\":\"lookup', 'default\":true')")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_find_step_examples)

    sp = sub.add_parser("chat-stats",
                        help="summarise web/backend/usage.jsonl token telemetry")
    sp.add_argument("path", nargs="?", default=None,
                    help="path to usage JSONL (defaults to "
                         "$STUDIO_USAGE_LOG or web/backend/usage.jsonl)")
    sp.add_argument("--session", default=None,
                    help="filter to one session id")
    sp.add_argument("--top", type=int, default=10,
                    help="rows to show in tool-cost ranking (default 10)")
    sp.set_defaults(func=cmd_chat_stats)

    sp = sub.add_parser(
        "agent-stats",
        help="mine history.db for tool census, data gaps, prompt adherence",
        description=cmd_agent_stats.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sp.add_argument("--out-dir", default=None,
                    help="docs output dir (default: <repo>/docs)")
    sp.add_argument("--history-db", default=None,
                    help="history.db path (default: web/backend/history.db)")
    sp.set_defaults(func=cmd_agent_stats)

    sp = sub.add_parser(
        "probe",
        help="run reference-store probes against the live FSR instance",
        description=cmd_probe.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sp.add_argument("probes", nargs="*", metavar="PROBE",
                    help="probe name(s) to run (omit with --all)")
    sp.add_argument("--all", action="store_true", help="run all probes in order")
    sp.add_argument("--list", action="store_true", help="list available probes and exit")
    sp.add_argument("--live", action="store_true",
                    help="pass through to probes that support a live-FSR mode "
                         "(currently: playbook-steps)")
    sp.add_argument("--conditional-refetch", action="store_true",
                    help="opt-in Tier-2 freshness: the wired probes fetch via "
                         "conditional_refetch (TTL + If-None-Match) and only "
                         "rewrite changed collections. Default off = always "
                         "re-pull. Live-validate ETags on a box before relying "
                         "on this.")
    sp.set_defaults(func=cmd_probe)

    from recover import add_parser as _add_recover_parser
    _add_recover_parser(sub)

    from migrate import add_parser as _add_migrate_parser
    _add_migrate_parser(sub)

    from provision_connector import add_parser as _add_provision_parser
    _add_provision_parser(sub)

    from slip_probe import add_parser as _add_slip_probe_parser
    _add_slip_probe_parser(sub)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

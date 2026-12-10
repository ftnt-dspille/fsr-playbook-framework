"""MCP tools: Tools Recipe"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from fsr_playbooks.llm.tool_result import carry_partial, no_fsr_partial

from . import _shared, tools_jinja
from ._shared import (
    REPO_ROOT,
    _db,
    _err,
    _rows,
    load_yaml_text,
    mcp,
)

# Import DB_PATH for local use
DB_PATH = _shared.DB_PATH


def _corpus_index_path() -> Path:
    """Local-only Tier-B corpus catalog (WS4), a sibling of the reference DB.

    Built by ``python -m tooling.index_corpus``; gitignored, never shipped. On
    a wheel install there is no ``data/`` corpus, so this simply will not exist
    and ``find_recipe`` serves Tier-A (canonical) results only.
    """
    return Path(_shared.DB_PATH).parent / "corpus_index.db"


def _search_corpus(query: str, kind: str | None, limit: int) -> list[dict]:
    """Rank Tier-B real-corpus playbooks by token overlap. Metadata only.

    Returns light rows (name, summary, file_path, pack, kind, trigger) -- never
    YAML. The agent fetches ONE full playbook from ``file_path`` on demand.
    """
    path = _corpus_index_path()
    if not path.exists():
        return []
    from .tools_corpus import _tokens as _corpus_tokens
    toks = _corpus_tokens(query)
    kind_norm = kind.replace("-", "_") if kind else None

    try:
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        where = ["1=1"]
        args: list[Any] = []
        if kind_norm:
            where.append("(primary_kind = ? OR trigger_kind = ?)")
            args.extend([kind_norm, kind_norm])

        if toks:
            hit = ("(CASE WHEN name LIKE '%'||?||'%' "
                   "OR one_line_summary LIKE '%'||?||'%' "
                   "OR connectors_csv LIKE '%'||?||'%' "
                   "OR primary_kind LIKE '%'||?||'%' "
                   "OR tag LIKE '%'||?||'%' THEN 1 ELSE 0 END)")
            score = " + ".join([hit] * len(toks))
            params: list[Any] = []
            for t in toks:
                params.extend([t] * 5)
            sql = (f"SELECT name, one_line_summary, file_path, canonical_pack, "
                   f"copies_csv, primary_kind, trigger_kind, connectors_csv, "
                   f"step_count, is_active, flags, ({score}) AS mt "
                   f"FROM corpus_playbooks WHERE {' AND '.join(where)} "
                   f"AND ({score}) >= 1 "
                   # active + smaller first: the cleanest teaching copy
                   f"ORDER BY mt DESC, is_active DESC, step_count ASC, name LIMIT ?")
            rows = conn.execute(sql, tuple(params + args + params + [int(limit)])).fetchall()
        elif kind_norm:
            sql = (f"SELECT name, one_line_summary, file_path, canonical_pack, "
                   f"copies_csv, primary_kind, trigger_kind, connectors_csv, "
                   f"step_count, is_active, flags "
                   f"FROM corpus_playbooks WHERE {' AND '.join(where)} "
                   f"ORDER BY is_active DESC, step_count ASC, name LIMIT ?")
            rows = conn.execute(sql, tuple(args + [int(limit)])).fetchall()
        else:
            return []
    finally:
        conn.close()

    out: list[dict] = []
    for r in rows:
        d = dict(r)
        d.pop("mt", None)
        d["tier"] = "corpus"
        d["match"] = "tokens"
        out.append(d)
    return out


# --- failed-run provider hook ---------------------------------------------
# Finding a recent FAILED run needs a live client the host provides: the
# finder (`tools_triage.list_recent_failed_runs`) reaches the box through
# `probes._env`, which the Agentic assistant connector bridges onto its crudhub
# client. So the host opts in by injecting it here at import time, exactly as
# it does for the run_playbook auto-resolver
# (`llm.tools.set_run_playbook_auto_resolver`). Absent a host, the
# troubleshooter degrades cleanly to `no_failed_run_provider`.
_FAILED_RUN_PROVIDER: Any = None


def set_failed_run_provider(fn: Any) -> None:
    """Register the connector callable that lists recent failed runs.

    Signature: ``fn(limit: int = ..., playbook: str | None = ...) ->
    list[dict]`` where each dict carries at least ``task_id``/``pk``, ``name``,
    ``status`` and ``error_message`` (the shape of
    ``list_playbook_runs``)."""
    global _FAILED_RUN_PROVIDER
    _FAILED_RUN_PROVIDER = fn


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def assert_playbook_outcome(assertions: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify a playbook produced its intended effect on the live FSR.

    Run a list of declarative assertions against the live FSR (typically
    after `run_playbook`/`dry_run_playbook`) to confirm the playbook did
    what its description says it does -- closes Level 5 of the success
    ladder and gives the LLM-evaluation harness a deterministic scorer.

    Each assertion is a dict with one of three shapes:

    - `{"kind": "record_exists", "module": "alerts",
        "filters": {"name": "Demo alert", "severity.itemValue": "High"}}`
       passes when ≥1 matching record exists.

    - `{"kind": "record_count", "module": "indicators",
        "filters": {"sourceId": "feed-123"}, "op": "gte", "value": 10}`
       passes when the count satisfies the comparison. `op` is one of
       eq | ne | gt | gte | lt | lte.

    - `{"kind": "field_equals", "module": "alerts",
        "filters": {"name": "Demo alert"}, "field": "status.itemValue",
        "value": "Closed"}`
       requires exactly one matching record and checks a (dotted) field.

    `filters` accepts a friendly `{field: value, ...}` dict (AND-combined
    eq) OR a full `{logic, filters: [...]}` query body for OR / range /
    nested logic.

    Returns `{ok, total, passed, failed, results: [...]}` where each
    result has `ok`, `code`, `message`, plus echoed inputs and
    `observed`/`observed_count` so the agent can self-correct without
    a follow-up tool call.
    """
    if not isinstance(assertions, list) or not assertions:
        return {"ok": False, "code": "empty_assertions",
                "message": "assertions must be a non-empty list"}
    client = _shared._live_client()
    if client is None:
        return no_fsr_partial("the playbook outcome assertions", code="no_live_fsr",
                              message="FSR instance not configured")
    from . import tools_triage  # lazy: tools_triage imports this package at load
    results = [tools_triage._assert_one(client, a if isinstance(a, dict) else {})
               for a in assertions]
    passed = sum(1 for r in results if r.get("ok"))
    return {
        "ok": passed == len(results),
        "total": len(results), "passed": passed, "failed": len(results) - passed,
        "results": results,
    }

@mcp.tool()
def generate_recipe(
    kind: str,
    info_json_path: str,
    target_module: str = "alerts",
    fetch_op: str | None = None,
    dedup_field: str | None = None,
    severity_field: str = "severity",
    status_field: str = "status",
    severity_enum: list[str] | None = None,
    status_enum: list[str] | None = None,
    config_uuid: str = "REPLACE_WITH_CONFIG_UUID",
    persist: bool = False,
    when_to_use: str | None = None,
) -> dict[str, Any]:
    """Synthesize an ingestion playbook from a connector's `info.json`.

    Wraps the same generators `fsrpb generate-recipe` calls so an LLM
    agent can mint a recipe inline from a single tool call instead of
    shelling out. Returns both the FSR JSON (importable directly) and
    the decompiled YAML (so the agent can present an editable form to
    the user before pushing).

    Args:
        kind: `threat-feed` or `data-ingest`.
        info_json_path: filesystem path to the connector's info.json
            (typically pulled out of the RPM cache).
        target_module: data-ingest only -- `alerts` (default) or
            `incidents`.
        fetch_op: explicit fetch op override (data-ingest); auto-detect
            scans the connector's ops by name when omitted.
        dedup_field: vendor field used as `sourceId` for upsert.
        severity_field, status_field: vendor fields carrying severity /
            status enum strings.
        severity_enum, status_enum: comma list of vendor enum values
            (data-ingest only) -- needed for the picklist-resolve macro.
        config_uuid: connector configuration uuid; recipe ships
            `REPLACE_WITH_CONFIG_UUID` placeholder when omitted so the
            user can substitute post-import.
        persist: when True, decompile the FSR JSON to YAML and store
            into the `recipes` table keyed `<kind>:<connector>` so
            `find_recipe` can return it later.
        when_to_use: optional human-readable trigger description
            recorded with `persist=True`.

    Returns:
        {ok: true, kind, name, connector, fsr_json, yaml,
         persisted: bool} on success, or the standard error envelope
        with `code` ∈ {`bad_kind`, `info_json_missing`,
        `generator_failed`}.
    """
    if kind not in ("threat-feed", "data-ingest"):
        return _err("bad_kind",
                    f"unknown recipe kind {kind!r}",
                    suggestions=["threat-feed", "data-ingest"])
    p = Path(info_json_path)
    if not p.exists():
        return _err("info_json_missing",
                    f"info.json not found at {info_json_path}",
                    suggestions=["check the path",
                                 "extract from data/rpm_cache/"])
    try:
        info = json.loads(p.read_text())
    except Exception as exc:  # noqa: BLE001
        return _err("info_json_invalid", f"info.json parse failed: {exc}")

    sys.path.insert(0, str(REPO_ROOT / "tooling"))
    try:
        from recipes import (  # noqa: PLC0415
            generate_data_ingest_recipe,
            generate_threat_feed_recipe,
        )
        if kind == "threat-feed":
            fsr_json = generate_threat_feed_recipe(
                info, connector_config_uuid=config_uuid,
            )
        else:
            fsr_json = generate_data_ingest_recipe(
                info,
                target_module=target_module,
                fetch_op_name=fetch_op,
                dedup_field=dedup_field,
                severity_field=severity_field,
                status_field=status_field,
                severity_enum=severity_enum,
                status_enum=status_enum,
                connector_config_uuid=config_uuid,
            )
    except Exception as exc:  # noqa: BLE001
        return _err("generator_failed", repr(exc),
                    suggestions=["call list_configured_connectors to "
                                 "find a real config_uuid",
                                 "set fetch_op explicitly if auto-"
                                 "detect picked the wrong op"])

    # Decompile to YAML for the agent + (optional) persistence.
    try:
        from fsr_playbooks.compiler.decompiler import decompile_to_yaml  # noqa: PLC0415
        yaml_text = decompile_to_yaml(fsr_json, _shared.DB_PATH)
    except Exception as exc:  # noqa: BLE001
        yaml_text = f"# decompile failed: {exc!r}\n"

    connector = info.get("name") or "unknown"
    name = f"{kind.replace('-', '_')}:{connector}"
    persisted = False
    if persist:
        try:
            with sqlite3.connect(_shared.DB_PATH) as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO recipes
                       (name, kind, when_to_use, yaml_template, source_playbook)
                       VALUES (?,?,?,?,?)""",
                    (name, kind.replace("-", "_"),
                     when_to_use or f"{kind} ingestion for {connector}",
                     yaml_text, connector),
                )
                conn.commit()
            persisted = True
        except Exception:  # noqa: BLE001
            persisted = False

    return {
        "ok": True,
        "kind": kind,
        "name": name,
        "connector": connector,
        "fsr_json": fsr_json,
        "yaml": yaml_text,
        "persisted": persisted,
    }

@mcp.tool()
def find_recipe(query: str = "", kind: str | None = None,
                limit: int = 3) -> dict[str, Any]:
    """Look up example playbooks and step patterns by intent.

    The progressive front door to the playbook library. Two tiers come back:

    - ``recipes`` (Tier A): curated, box-free patterns that ship with the
      toolkit -- the vetted one-per-kind ``canonical`` set plus harvested
      ``example``/``step`` rows. Each carries its full YAML template (capped),
      ready to paste. Canonical rows always rank first.
    - ``corpus`` (Tier B): matches from the real solution-pack corpus, when the
      local ``corpus_index.db`` is present (it never ships). Metadata only --
      name, one-line summary, kind, trigger, connectors and a ``file_path``.
      Fetch ONE playbook's YAML from that path on demand; the corpus is never
      dumped wholesale.

    Ranking is by how many distinct tokens of `query` match, so
    "block ip fortigate" surfaces FortiGate blocking examples above unrelated
    ones. `query` is natural language like "block an IP" or "send email".
    `kind` is an authoring-pattern filter (e.g. `enrichment`, `containment`,
    `manual_input`), and still accepts `threat_feed` / `data_ingest` /
    `example` / `step`.
    """
    # Import token ranking function

    sql_parts = ["1=1"]
    args: list[Any] = []
    if kind:
        sql_parts.append("kind = ?")
        args.append(kind.replace("-", "_"))

    with _db() as conn:
        # First, try exact LIKE on name/source_playbook (for generated recipes
        # which have fixed names like "threat_feed:connectorname").
        # Also handle kind filter for generated recipes (threat_feed / data_ingest).
        is_generated_kind = kind and kind.replace("-", "_") in ("threat_feed", "data_ingest")
        if (query and not kind) or is_generated_kind:
            like_parts = [
                "name LIKE ? OR source_playbook LIKE ? OR when_to_use LIKE ?"
            ]
            like_args: list[Any] = []
            if query:
                like = f"%{query}%"
                like_args.extend([like, like, like])

            kind_sql = "kind IN ('threat_feed', 'data_ingest')"
            if is_generated_kind:
                assert kind is not None
                kind_str = kind.replace("-", "_")
                kind_sql = f"kind = '{kind_str}'"

            like_sql = (
                "SELECT name, kind, when_to_use, yaml_template, source_playbook "
                f"FROM recipes WHERE {kind_sql} "
            )
            if query:
                like_sql += f"AND ({' OR '.join(like_parts)}) "
            like_sql += "LIMIT ?"
            like_args.append(int(limit))
            exact_rows = _rows(conn, like_sql, tuple(like_args))
        else:
            exact_rows = []

        # Then, token-rank the examples corpus for natural-language queries.
        # Reuse the token_fallback ranking from tools_corpus.

        def _tokens(q: str) -> list[str]:
            from .tools_corpus import _tokens as _corpus_tokens
            return _corpus_tokens(q)

        # Tier-A ranking over the shipped recipes table: 'canonical' (the vetted
        # one-per-kind teaching set) plus harvested 'example'/'step' rows.
        # `kind` acts as an authoring-pattern filter: besides the literal
        # recipes.kind it also matches a canonical row named 'canonical:<kind>'.
        kind_norm = kind.replace("-", "_") if kind else None
        legacy_kinds = {"threat_feed", "data_ingest"}
        run_rank = bool(query) or (kind_norm not in legacy_kinds)
        ranked_rows = []
        if run_rank:
            toks = _tokens(query)
            kind_filter_sql = ""
            kind_args: list[Any] = []
            if kind_norm and kind_norm not in ("example", "step", "canonical"):
                kind_filter_sql = " AND (kind = ? OR name = ?)"
                kind_args = [kind_norm, f"canonical:{kind_norm}"]

            # canonical always ranks ahead of harvested examples
            canon_first = "CASE WHEN kind='canonical' THEN 1 ELSE 0 END"

            if toks:
                hit = ("(CASE WHEN name LIKE '%'||?||'%' ESCAPE '\\' "
                       "OR when_to_use LIKE '%'||?||'%' ESCAPE '\\' "
                       "THEN 1 ELSE 0 END)")
                score = " + ".join([hit] * len(toks))
                params: list[Any] = []
                for t in toks:
                    params.extend([t] * 2)  # name + when_to_use per token
                min_matches = 1 if len(toks) < 3 else 2
                sql = (f"""SELECT name, kind, when_to_use, yaml_template,
                                  source_playbook, ({score}) AS matched_tokens
                           FROM recipes
                           WHERE kind IN ('example', 'step', 'canonical')
                             {kind_filter_sql}
                             AND ({score}) >= {min_matches}
                           ORDER BY {canon_first} DESC, matched_tokens DESC, name
                           LIMIT ?""")
                ranked_rows = _rows(
                    conn, sql,
                    tuple(params + kind_args + params + [int(limit)]))
            else:
                # No query text (e.g. find_recipe(kind='enrichment')): still
                # return the canonical/example rows for that kind.
                sql = (f"""SELECT name, kind, when_to_use, yaml_template,
                                  source_playbook
                           FROM recipes
                           WHERE kind IN ('example', 'step', 'canonical')
                             {kind_filter_sql}
                           ORDER BY {canon_first} DESC, name
                           LIMIT ?""")
                ranked_rows = _rows(conn, sql, tuple(kind_args + [int(limit)]))

            for r in ranked_rows:
                r.pop("matched_tokens", None)
                r["match"] = "tokens"
                r["tier"] = "canonical" if r.get("kind") == "canonical" else "example"

        # Merge Tier-A results: exact first, then ranked
        all_rows = exact_rows + ranked_rows
        # Deduplicate by name
        seen: dict[str, dict] = {}
        for row in all_rows:
            if row["name"] not in seen:
                seen[row["name"]] = row

        final_rows = list(seen.values())[: int(limit)]

    # Tier-B: append real-corpus matches (local only) to fill the response,
    # always behind the curated Tier-A rows. Metadata only; YAML on demand.
    corpus_rows: list[dict] = []
    room = int(limit) - len(final_rows)
    if room > 0:
        corpus_rows = _search_corpus(query, kind, room)

    return {
        "ok": True,
        "count": len(final_rows) + len(corpus_rows),
        "recipes": final_rows,
        "corpus": corpus_rows,
    }


_JINJA_BLOCK_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)


def _walk_args_with_path(
    value: Any, prefix: str = "",
) -> list[tuple[str, str]]:
    """Yield (dotted_path, string_value) for every string leaf in a
    nested dict/list. Used to find Jinja templates inside step args."""
    out: list[tuple[str, str]] = []
    if isinstance(value, str):
        out.append((prefix or "(root)", value))
    elif isinstance(value, dict):
        for k, v in value.items():
            out.extend(_walk_args_with_path(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            out.extend(_walk_args_with_path(v, f"{prefix}[{i}]"))
    return out

@mcp.tool()
def diagnose_yaml_against_pb_execution(
    yaml_text: str, pb_execution: str,
) -> dict[str, Any]:
    """Diagnose why a playbook run failed by re-rendering each step's
    arguments against the run's actual `vars` env.

    Closes the failure-recovery loop: instead of squinting at FSR's
    per-step audit log, this tool pulls the run's `{vars: {...env,
    steps: {...}}}` context, then walks the YAML's step args and
    renders every embedded `{{ ... }}` block against that context.
    Surface output:

    - `run_status`: terminal status from the FSR side.
    - `step_diagnostics`: one row per (step, arg_path, template) with
      `rendered` on success or `code` + `message` on render failure.
      Common codes: `step_missing` (a referenced `vars.steps.<key>` has
      no entry in the run env -- typo or unreached step), `render_error`
      (Jinja engine threw -- bad filter/expr), `attribute_missing` (the
      template rendered "None" because a path traversed an empty leg).
    - `hints`: top-level suggestions distilled from the diagnostics
      (e.g. "step Foo references vars.steps.Bar but Bar didn't run").

    Args:
        yaml_text: the playbook YAML you want to diagnose.
        pb_execution: workflow PK (digits, e.g. "676747") OR task_id UUID
            of the failed (or completed) run to use as the env source.
    """
    # get_run_env is the library's OWN connector-agnostic run-env reader
    # (tools_connector_discovery) -- NOT the connector's tools_triage, which in
    # some connectors (fsr_soc_triage) does not export it, so the old
    # `tools_triage.get_run_env` path returned no_investigation_tools even on a
    # live box. This tool needs only the run env, never the triage module.
    from .tools_connector_discovery import get_run_env as _get_run_env
    env_out = _get_run_env(pb_execution)
    carried = carry_partial(env_out, pb_execution=pb_execution)
    if carried is not None:
        return carried
    if "error" in env_out or env_out.get("ok") is False:
        return _err(
            "run_env_unavailable",
            (env_out.get("error") or env_out.get("message")
             or "could not fetch run env"),
            suggestions=[
                "Confirm the pb_execution id / task_id is correct",
                "Historical runs are purged after ~60 min on most FSRs",
            ],
            pb_execution=pb_execution,
        )

    run_status = env_out.get("status")
    run_vars = env_out.get("vars") or {}
    steps_in_env = (run_vars.get("steps") or {}) if isinstance(run_vars, dict) else {}

    try:
        doc, _ = load_yaml_text(yaml_text)
    except Exception as exc:  # noqa: BLE001
        return _err("yaml_parse_failed", f"YAML parse error: {exc}",
                    suggestions=["Run `validate_yaml` first to surface "
                                 "structural issues"])

    diagnostics: list[dict[str, Any]] = []
    referenced_step_keys: set[str] = set()
    vars_steps_re = re.compile(r"vars\.steps\.([A-Za-z0-9_]+)")

    playbooks = doc.get("playbooks") or []
    for pb in playbooks if isinstance(playbooks, list) else []:
        if not isinstance(pb, dict):
            continue
        pb_name = pb.get("name") or "<unnamed>"
        for s in (pb.get("steps") or []):
            if not isinstance(s, dict):
                continue
            step_name = s.get("name") or s.get("id") or "<unnamed>"
            args = s.get("arguments") or s.get("args") or {}
            for arg_path, leaf in _walk_args_with_path(args):
                blocks = _JINJA_BLOCK_RE.findall(leaf)
                if not blocks:
                    continue
                # Track every vars.steps.<key> reference for hints.
                for blk in blocks:
                    for m in vars_steps_re.finditer(blk):
                        referenced_step_keys.add(m.group(1))
                # Render the full leaf string (preserves surrounding text).
                try:
                    r = tools_jinja.render_jinja(template=leaf,
                                     context=None,
                                     from_pb_execution=pb_execution)
                except Exception as exc:  # noqa: BLE001
                    diagnostics.append({
                        "playbook": pb_name, "step": step_name,
                        "arg_path": arg_path, "template": leaf,
                        "ok": False, "code": "render_threw",
                        "message": repr(exc),
                    })
                    continue
                if isinstance(r, dict) and r.get("error"):
                    diagnostics.append({
                        "playbook": pb_name, "step": step_name,
                        "arg_path": arg_path, "template": leaf,
                        "ok": False, "code": "render_error",
                        "message": str(r.get("error"))[:400],
                    })
                else:
                    rendered = (r.get("output") if isinstance(r, dict) else r)
                    code = "ok"
                    if rendered in ("", None, "None"):
                        code = "empty_render"
                    diagnostics.append({
                        "playbook": pb_name, "step": step_name,
                        "arg_path": arg_path, "template": leaf,
                        "rendered": rendered, "ok": code == "ok",
                        "code": code,
                    })

    # Distill top-level hints.
    hints: list[str] = []
    available = sorted(steps_in_env.keys())
    for key in sorted(referenced_step_keys):
        if key not in steps_in_env:
            hints.append(
                f"step reference `vars.steps.{key}` has no entry in the "
                f"run env -- either {key!r} did not execute, or the step "
                f"name in YAML doesn't match (use display name with "
                f"spaces→underscores). Available: "
                + (", ".join(available[:8]) or "(none)")
            )
    fail_n = sum(1 for d in diagnostics if not d.get("ok"))
    return {
        "ok": fail_n == 0 and run_status not in ("failed", "Failed"),
        "pb_execution": pb_execution,
        "run_status": run_status,
        "playbook_name": env_out.get("name"),
        "step_diagnostics": diagnostics,
        "available_step_keys": available,
        "summary": {
            "total_templates": len(diagnostics),
            "render_failures": fail_n,
            "referenced_step_keys": sorted(referenced_step_keys),
        },
        "hints": hints,
    }


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                      r"[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _looks_like_run_id(s: str) -> bool:
    """Workflow PK (all digits) or task_id (UUID)."""
    return s.isdigit() or bool(_UUID_RE.match(s))


@mcp.tool()
def why_did_playbook_fail(
    playbook_or_id: str, yaml_text: str | None = None,
) -> dict[str, Any]:
    """One-shot triage: given a playbook name OR a run id, fetch the most
    recent failed run's env, pull the live YAML if not provided, and
    render every Jinja block in the YAML against the run's vars to
    surface the failure cause. [pull:v3]

    Chains run lookup → the run's live Jinja env → a per-step render
    diagnosis in one call, plus a decompile pass when the caller doesn't
    ship YAML. Pass a run id to diagnose that specific run.

    Args:
        playbook_or_id: a playbook display name ("Block Indicator"),
            workflow PK (e.g. "676747"), or task_id UUID.
        yaml_text: optional. If omitted, the tool pulls the playbook
            from the live FSR and decompiles it. Provide explicitly to
            diagnose an in-progress edit against a past run.

    Returns:
        {ok, pb_execution, run_status, playbook_name, error_message,
         summary{total_templates, render_failures, referenced_step_keys},
         step_diagnostics[], hints[]} -- or {ok: False, code, message}
        on resolution failure.
    """
    # FSR's action execution deep-coerces op params before the connector sees
    # them (echo_param_types proves it live: a JSON string "7797" arrives as
    # int 7797). The chat loop is immune -- its tool args never cross the op
    # boundary -- but direct callers (playbook steps, the action panel, API
    # calls) are not, and `_looks_like_run_id` below would AttributeError on
    # the int before any diagnosis could start.
    if not isinstance(playbook_or_id, str):
        playbook_or_id = str(playbook_or_id)
    # Step 1 -- resolve playbook_or_id to a concrete run.
    run_match: dict[str, Any] | None = None
    error_message: str | None = None
    if _looks_like_run_id(playbook_or_id):
        pb_execution = playbook_or_id
    else:
        if _FAILED_RUN_PROVIDER is None:
            return _err(
                "no_failed_run_provider",
                "finding a failed run by playbook name needs the connector's "
                "failed-run provider, which is not registered (bare library, or "
                "the connector did not call set_failed_run_provider). Pass a "
                "workflow PK or task_id UUID as playbook_or_id instead.",
                playbook_or_id=playbook_or_id,
            )
        runs = _FAILED_RUN_PROVIDER(
            limit=1, playbook=playbook_or_id,
        )
        if not runs or runs[0].get("error"):
            msg = (runs[0].get("error") if runs else
                   "no recent failed runs matched")
            return _err(
                "no_failed_runs",
                f"no recent failed run found for {playbook_or_id!r}: {msg}",
                suggestions=[
                    "Confirm the playbook name (substring match, case-insensitive)",
                    "Try `list_playbook_runs(playbook=...)` directly",
                    "Pass a workflow PK or task_id UUID instead of a name",
                ],
                playbook_or_id=playbook_or_id,
            )
        run_match = runs[0]
        pb_execution = run_match.get("task_id") or str(run_match.get("pk") or "")
        error_message = run_match.get("error_message")
        if not pb_execution:
            return _err("missing_run_id",
                        "matched run has no task_id/pk",
                        run=run_match)

    # Step 2 -- if YAML wasn't supplied, pull the live playbook + decompile.
    if not yaml_text:
        # We have a run; get the playbook name to pull the live YAML. Use the
        # library's OWN get_run_env (tools_connector_discovery) -- it is
        # connector-agnostic and always present, unlike a connector tools_triage
        # module that may not export it.
        from .tools_connector_discovery import get_run_env as _get_run_env
        env_peek = _get_run_env(pb_execution)
        pb_name = env_peek.get("name") if isinstance(env_peek, dict) else None
        if not pb_name:
            return _err(
                "run_name_unknown",
                "could not resolve playbook name from run env",
                pb_execution=pb_execution,
                env_error=env_peek.get("error") if isinstance(env_peek, dict) else None,
            )
        # Package path first: the fetch is plain REST over the same live client
        # every MCP tool uses, and the decompiler ships in the package. The
        # repo-tooling fallback below needs `cli`/`probes` from a repo checkout
        # -- on an installed wheel `tooling/` does not exist, so EVERY name-only
        # diagnose died with `No module named 'cli'` before this branch existed.
        client = _shared._live_client()
        if client is not None:
            from ._workflow_pull import pull_collection_with_refs
            coll = pull_collection_with_refs(client, pb_name)
            if coll is None:
                return _err(
                    "playbook_not_found",
                    f"could not pull playbook {pb_name!r} from FSR",
                    suggestions=["Pass yaml_text= explicitly"],
                )
            try:
                from ..compiler.decompiler import decompile_to_yaml
                yaml_text = decompile_to_yaml(coll, DB_PATH)
            except Exception as exc:  # noqa: BLE001
                return _err("decompile_failed", repr(exc), playbook=pb_name)
        else:
            try:
                sys.path.insert(0, str(REPO_ROOT / "tooling"))
                from cli import (  # type: ignore
                    _decompile_to_yaml,
                    _fetch_workflow_with_refs,
                )
                from probes import _env as _env_mod  # type: ignore
            except Exception as exc:  # noqa: BLE001
                return _err("decompile_import_failed", repr(exc))
            cfg = _env_mod.get_config()
            if not cfg.is_live():
                return _err("fsr_not_configured",
                            "live FSR not configured; pass yaml_text= explicitly")
            client = _env_mod.get_client()
            coll = _fetch_workflow_with_refs(client, pb_name)
            if coll is None:
                return _err(
                    "playbook_not_found",
                    f"could not pull playbook {pb_name!r} from FSR",
                    suggestions=["Pass yaml_text= explicitly"],
                )
            try:
                yaml_text = _decompile_to_yaml(coll, DB_PATH)
            except Exception as exc:  # noqa: BLE001
                return _err("decompile_failed", repr(exc), playbook=pb_name)

    # Step 3 -- diagnose. `diagnose_yaml_against_pb_execution` finds JINJA render
    # failures; it says nothing about a RUNTIME step error (e.g. a create_record
    # that ran with no data → `insert_data() takes at least 2 positional
    # arguments`), which is exactly the class the linter-gap fixtures pin. So
    # also pull the run's typed failure projection (failing step + error
    # message) straight from the run record via pyfsr, and surface both.
    result = diagnose_yaml_against_pb_execution(yaml_text, pb_execution)
    if isinstance(result, dict):
        # pyfsr `why_failed(playbook)` returns the most recent run's typed failure
        # projection (status/failing_step/error_message) read from the full run
        # record, where the runtime error IS populated (the provider row's
        # error_message is often None for a just-failed live run). Enrichment
        # only -- guarded so an older pyfsr without it degrades to no enrichment,
        # never a tool failure.
        # Prefer the BY-PK fetch: `why_failed` resolves the playbook name to a
        # uuid server-side, which the on-platform crudhub bridge does not
        # answer (the run finder filters client-side for the same reason) and
        # silently returned no run. `run_failure(pk)` goes straight to the
        # execution record we already resolved, so it works everywhere; the
        # by-name path stays for the bare-name-without-run case.
        pb_for_failure = (playbook_or_id if not _looks_like_run_id(playbook_or_id)
                          else (run_match or {}).get("name"))
        rf = None
        _run_pk = (run_match or {}).get("pk") or pb_execution
        if _run_pk or pb_for_failure:
            from fsr_playbooks.run_failure import failure_of
            try:
                from probes._env import get_client as _get_client
                _pb_api = _get_client().playbooks
                rf = (failure_of(_pb_api, pk=str(_run_pk)) if _run_pk
                      else failure_of(_pb_api, playbook=pb_for_failure))
            except Exception:  # noqa: BLE001 -- enrichment only; never fail the tool
                rf = None
        if rf is not None:
            if rf["failing_step"] and not result.get("failing_step"):
                result["failing_step"] = rf["failing_step"]
            if rf["error_message"] and not error_message:
                error_message = rf["error_message"]
            if rf["status"] and not result.get("run_status"):
                result["run_status"] = rf["status"]
    if isinstance(result, dict) and error_message and not result.get("error_message"):
        result["error_message"] = error_message
    if isinstance(result, dict) and run_match:
        result["matched_run"] = {
            "task_id": run_match.get("task_id"),
            "pk": run_match.get("pk"),
            "name": run_match.get("name"),
            "status": run_match.get("status"),
            "modified": run_match.get("modified"),
        }
    return result


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
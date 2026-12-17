"""MCP tools: Tools Execution"""
from __future__ import annotations

import difflib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from fsr_playbooks.llm.tool_result import no_fsr_partial

from . import _shared
from ._readonly_command import op_call_is_read_only_command
from ._shared import (
    REPO_ROOT,
    _capability_gap_suggestion,
    _db,
    _err,
    _infer_shape,
    _store_observed_schema,
    mcp,
)

# Import DB_PATH for local use
DB_PATH = _shared.DB_PATH

# ---------------------------------------------------------------------------
# Connector preflight (config presence + cached healthcheck)
# ---------------------------------------------------------------------------
# Before executing an op we confirm the connector actually has an active
# configuration AND that its healthcheck passes. A misconfigured / disconnected
# connector is a user-fixable problem, so we surface it as a structured error
# the agent relays back to the user -- rather than firing the op blind and
# flailing to a different connector on the generic execution failure.
#
# Healthchecks hit the upstream vendor service, so we cache the result in
# sqlite (survives worker restarts): a healthy verdict is trusted for 4h; an
# unhealthy verdict only for 5 min so a fix the user just made is picked up
# quickly instead of being blocked for hours.
_HEALTH_TTL_HEALTHY_S = 4 * 3600
_HEALTH_TTL_UNHEALTHY_S = 5 * 60
_HEALTHY_STATUSES = {"available", "connected", "ok", "success"}


def _is_healthy_status(status: Any) -> bool:
    return isinstance(status, str) and status.strip().lower() in _HEALTHY_STATUSES


def _health_db() -> str:
    """Where the connector-health cache lives.

    Resolved per call rather than bound at import so a test (or a caller that
    sets ``$FSRPB_DB``/``$FSRPB_CACHE_DB`` late) still gets the right file.
    Not ``DB_PATH``: that can be the packaged catalog, and `_health_table`
    below is DDL that runs on the read path too -- so reading a cached verdict
    used to write to package data. See `_db.runtime_cache_db_path`.
    """
    from .._db import runtime_cache_db_path
    return str(runtime_cache_db_path())


def _health_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS connector_health (
               connector  TEXT NOT NULL,
               version    TEXT NOT NULL,
               config     TEXT NOT NULL DEFAULT '',
               status     TEXT,
               message    TEXT,
               checked_ts REAL,
               PRIMARY KEY (connector, version, config)
           )"""
    )


def _cached_health(connector: str, version: str,
                   config: str = "") -> dict[str, Any] | None:
    """Return the cached health row if still within its TTL, else None.

    `config` is the per-configuration key ("" = the connector's default /
    any-config verdict written by warmup)."""
    import time
    try:
        with sqlite3.connect(_health_db()) as conn:
            _health_table(conn)
            row = conn.execute(
                "SELECT status, message, checked_ts FROM connector_health "
                "WHERE connector=? AND version=? AND config=?",
                (connector, version, config or ""),
            ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if not row:
        return None
    status, message, ts = row
    if ts is None:
        return None
    ttl = _HEALTH_TTL_HEALTHY_S if _is_healthy_status(status) else _HEALTH_TTL_UNHEALTHY_S
    if (time.time() - ts) > ttl:
        return None
    return {"status": status, "message": message, "checked_ts": ts}


def forget_connector_availability(connector: str | None = None) -> None:
    """Drop cached availability verdicts so the next preflight re-probes live.

    The capability-gap card's "Re-check & continue" means the analyst just
    fixed the connector (configured it / repaired its health). Without this,
    the unhealthy-verdict TTL (5 min) and the configured-rows cache (2 min)
    keep serving the stale failure and the re-check LOOKS like a no-op.
    `connector=None` clears all health rows (used when the caller can't name
    the connector from the card)."""
    try:
        with sqlite3.connect(_health_db()) as conn:
            _health_table(conn)
            if connector:
                conn.execute("DELETE FROM connector_health WHERE connector=?",
                             (connector,))
            else:
                conn.execute("DELETE FROM connector_health")
    except Exception:  # noqa: BLE001
        pass
    _CONFIGURED_CACHE["rows"] = None
    _CONFIGURED_CACHE["ts"] = 0.0


def _store_health(connector: str, version: str, status: Any, message: str,
                  config: str = "") -> None:
    import time
    try:
        with sqlite3.connect(_health_db()) as conn:
            _health_table(conn)
            conn.execute(
                "INSERT OR REPLACE INTO connector_health "
                "(connector, version, config, status, message, checked_ts) "
                "VALUES (?,?,?,?,?,?)",
                (connector, version, config or "", status, message, time.time()),
            )
    except Exception:  # noqa: BLE001
        pass


# Live op-definition cache. The per-connector detail POST that enumerates a
# connector's operations + their params is heavy, and op definitions change
# only on a connector UPGRADE -- so cache the parsed ops list in sqlite (like
# health, this survives worker restarts and is visible across worker processes,
# which an in-process cache would not be). Keyed by (connector, version) so an
# upgrade naturally misses and re-fetches. Used by the un-synced grounding path
# (`validate_op_grounded`) and pre-warmed for un-synced connectors by
# `populate_op_definitions` -- so the first grounding call in a hunt is a cache
# hit instead of a multi-second live fetch repeated every pivot.
_OP_DEFS_TTL_S = 24 * 3600


def _op_defs_db() -> str:
    """Where the op-def cache lives: ``DB_PATH`` unless a caller diverts it.

    Defaults to ``DB_PATH`` deliberately -- the connector's op-existence tests
    isolate themselves by monkeypatching that module global, and routing this
    through `_health_db()` instead silently bypassed their isolation, leaking
    one test's cached ops into the next.

    ``$FSRPB_CACHE_DB`` (the same knob `runtime_cache_db_path` honours) moves
    it. `evals.offline.install()` sets it, because in a source checkout
    ``DB_PATH`` IS the reference store an eval is being measured against, and
    caching into it made that store change mid-run (#139). Read at call time,
    never bound at import, so a late monkeypatch still wins.
    """
    return os.environ.get("FSRPB_CACHE_DB") or str(DB_PATH)


def _op_defs_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS connector_op_defs (
               connector  TEXT NOT NULL,
               version    TEXT NOT NULL,
               ops_json   TEXT,
               checked_ts REAL,
               PRIMARY KEY (connector, version)
           )"""
    )


def _cached_op_defs(connector: str,
                    version: str) -> list[dict[str, Any]] | None:
    """Cached live op list for (connector, version) within TTL, else None."""
    import time
    try:
        with sqlite3.connect(_op_defs_db()) as conn:
            _op_defs_table(conn)
            row = conn.execute(
                "SELECT ops_json, checked_ts FROM connector_op_defs "
                "WHERE connector=? AND version=?",
                (connector, version or ""),
            ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if not row or row[1] is None:
        return None
    if (time.time() - row[1]) > _OP_DEFS_TTL_S:
        return None
    try:
        ops = json.loads(row[0]) if row[0] else []
    except (ValueError, TypeError):
        return None
    return ops if isinstance(ops, list) else None


def _store_op_defs(connector: str, version: str,
                   ops: list[dict[str, Any]]) -> None:
    import time
    try:
        with sqlite3.connect(_op_defs_db()) as conn:
            _op_defs_table(conn)
            conn.execute(
                "INSERT OR REPLACE INTO connector_op_defs "
                "(connector, version, ops_json, checked_ts) VALUES (?,?,?,?)",
                (connector, version or "", json.dumps(ops), time.time()),
            )
    except Exception:  # noqa: BLE001
        pass


_CONFIGURED_CACHE: dict[str, Any] = {"ts": 0.0, "rows": None}
_CONFIGURED_TTL_S = 120.0


def _agent_configured_rows(client) -> list[dict[str, Any]]:
    """Return configured connector rows from agent-proxied installs.

    Agent-proxied connectors show config_count=0 in connector_details?configured=true
    and are invisible to preflight. Fix: list active agents via GET /api/3/agents,
    then POST connector_details?agent={id}&active=true&exclude=operation per agent --
    this returns real config_count. Only include rows with config_count > 0 and
    status=Completed (installed-but-unconfigured agent connectors have config_count=0)."""
    try:
        ra = client.session.get(
            client.base_url + "/api/3/agents",
            verify=client.verify_ssl,
        )
        if ra.status_code != 200:
            return []
        members = ra.json().get("hydra:member") or []
        agent_ids = [m["agentId"] for m in members
                     if m.get("active") and m.get("agentId")]
    except Exception:  # noqa: BLE001
        return []

    result = []
    for agent_id in agent_ids:
        try:
            r = client.session.post(
                client.base_url
                + f"/api/integration/connector_details/?format=json"
                f"&agent={agent_id}&active=true&exclude=operation",
                json={}, verify=client.verify_ssl,
            )
            if r.status_code != 200:
                continue
            for row in (r.json().get("data") or []):
                if (row.get("config_count", 0) > 0
                        and row.get("status") == "Completed"):
                    row["_agent_id"] = agent_id
                    result.append(row)
        except Exception:  # noqa: BLE001
            continue
    return result


def _configured_rows(client, force: bool = False) -> list[dict[str, Any]]:
    """`_all_configured_rows`, cut to the configurations the calling analyst's
    teams can see (see `caller_scope`). Every config-name consumer -- run_op's
    resolver, the offer gate, the configured-connector listing -- reads this,
    so the agent never sees, offers or runs on another team's configuration."""
    from .caller_scope import filter_rows
    return filter_rows(client, _all_configured_rows(client, force))


def _all_configured_rows(client, force: bool = False) -> list[dict[str, Any]]:
    """Active, configured connectors on the live instance (by name+version).

    Cached in-process for a short TTL: preflight calls this on every `run_op`,
    and on a busy box the `connector_details` POST is non-trivial -- re-fetching
    it per op during a multi-pivot hunt is pure overhead. The set rarely
    changes within a session; a 2-minute TTL keeps it fresh enough.

    Also merges agent-proxied connectors (missed by the configured=true filter).
    """
    import time
    if (not force and _CONFIGURED_CACHE["rows"] is not None
            and (time.time() - _CONFIGURED_CACHE["ts"]) < _CONFIGURED_TTL_S):
        return _CONFIGURED_CACHE["rows"]
    r = client.session.post(
        client.base_url
        + "/api/integration/connector_details/?format=json&configured=true&exclude=operation&active=true",
        json={}, verify=client.verify_ssl,
    )
    if getattr(r, "status_code", 200) != 200:
        return _CONFIGURED_CACHE["rows"] or []
    rows = list(r.json().get("data") or [])
    by_name = {x.get("name"): x for x in rows}
    for ar in _agent_configured_rows(client):
        name = ar.get("name")
        existing = by_name.get(name)
        if existing is None:
            rows.append(ar)
            by_name[name] = ar
            continue
        # Same connector installed BOTH locally and on an agent. Don't drop the
        # agent row -- its agent-only configs would become invisible to
        # _resolve_config_id, so run_op couldn't map an agent config NAME to its
        # UUID and would skip the agent force-fail wrap (returning the empty
        # in-progress stub). Merge the agent's configuration entries + agent id
        # into the existing row so agent configs stay resolvable.
        merged = list(existing.get("configuration") or [])
        seen = {(c.get("config_id") or c.get("id"))
                for c in merged if isinstance(c, dict)}
        for c in (ar.get("configuration") or []):
            cid = (c.get("config_id") or c.get("id")) if isinstance(c, dict) else c
            if cid not in seen:
                merged.append(c)
                seen.add(cid)
        existing["configuration"] = merged
        existing.setdefault("_agent_id", ar.get("_agent_id"))
    _CONFIGURED_CACHE["rows"] = rows
    _CONFIGURED_CACHE["ts"] = time.time()
    return rows


def _row_config_ids(row: dict[str, Any]) -> list[str]:
    """Best-effort extract of individual configuration UUIDs from a
    connector_details row. The shape varies across FSR builds, so probe the
    common keys and accept either bare ids or {id/config_id/...} objects."""
    for key in ("configs", "configurations", "config", "configuration"):
        val = row.get(key)
        if isinstance(val, list) and val:
            ids = []
            for c in val:
                if isinstance(c, str):
                    ids.append(c)
                elif isinstance(c, dict):
                    cid = c.get("config_id") or c.get("id") or c.get("uuid")
                    if cid:
                        ids.append(str(cid))
            if ids:
                return ids
    return []


def _healthcheck_via_agents(client, connector: str,
                             version: str,
                             agent_id: str = "",
                             config: str = "") -> dict[str, Any]:
    """Return the real health status for an agent-proxied connector.

    Two paths:
    1. When `agent_id` is known: POST /api/integration/connectors/{name}/{version}/
       ?agent={agent_id} -- returns the connector detail with configuration[].health_status.
       When `config` is also supplied, returns that specific config's health_status;
       otherwise aggregates (any Available wins).
    2. Fallback: POST /api/integration/connectors/agents/{name}/{version}/ -- lists agent
       install rows and reads remote_status. Works when agent_id is unknown.

    Fails open on any error so a probe gap never silently drops a valid connector."""
    if agent_id:
        try:
            url = (client.base_url
                   + f"/api/integration/connectors/{connector}/{version}/"
                   f"?format=json&agent={agent_id}")
            r = client.session.post(url, json={}, verify=client.verify_ssl, timeout=10)
            if getattr(r, "status_code", 200) == 200:
                detail = r.json() if isinstance(r.json(), dict) else {}
                configs = detail.get("configuration") or []
                if config:
                    # Return the specific config's health_status (not an aggregate).
                    for cfg in configs:
                        if cfg.get("config_id") == config:
                            hs = cfg.get("health_status") or {}
                            st = hs.get("status")
                            if st:
                                return {"status": st, "message": hs.get("message", ""),
                                        "_via_agent_detail": True}
                # No specific config or config not found → aggregate across all.
                statuses = []
                for cfg in configs:
                    st = (cfg.get("health_status") or {}).get("status")
                    if st:
                        statuses.append(st)
                if statuses:
                    agg = next((s for s in statuses if _is_healthy_status(s)),
                               statuses[0])
                    return {"status": agg, "_via_agent_detail": True}
        except Exception:  # noqa: BLE001
            pass
    # Fallback: /connectors/agents/ endpoint (no agent_id needed)
    try:
        url = (client.base_url
               + f"/api/integration/connectors/agents/{connector}/{version}/"
               "?format=json&active=true")
        r = client.session.post(url, json={}, verify=client.verify_ssl, timeout=10)
        rows = r.json() if getattr(r, "status_code", 200) == 200 else []
        if not isinstance(rows, list):
            rows = []
        for row in rows:
            rs = (row.get("remote_status") or {}).get("status", "")
            if (row.get("status") == "Completed"
                    and rs in ("finished", "success", "")):
                return {"status": "Available", "_via_agents": True}
        if rows:
            return {"status": "Disconnected", "_via_agents": True}
    except Exception:  # noqa: BLE001
        pass
    return {"status": "Available", "_agents_unreachable": True}


def _live_healthcheck(client, connector: str, version: str,
                      config: str = "", agent_id: str = "") -> dict[str, Any]:
    """One live healthcheck call.

    `config` is an optional config UUID. `agent_id` is the FortiSOAR Agent's
    agentId -- when provided we read the cached health from the agent-scoped
    connector detail (the sync healthcheck endpoint dispatches an async job
    when ?agent= is supplied, not a usable synchronous result).
    """
    # Agent-proxied connectors: the ?agent= param on the healthcheck URL
    # triggers an async job (remote_status: in-progress), not a sync result.
    # Read the last-known health from the agent-scoped connector detail instead.
    if agent_id:
        return _healthcheck_via_agents(client, connector, version,
                                       agent_id=agent_id, config=config)
    url = f"/api/integration/connectors/healthcheck/{connector}/{version}/"
    if config:
        url += f"?config={config}"
    try:
        # timeout caps a single slow/hung vendor healthcheck (honored by the
        # requests-backed off-box client; the on-box crudhub session ignores
        # the kwarg harmlessly).
        r = client.session.get(client.base_url + url, verify=client.verify_ssl,
                               timeout=8)
        if getattr(r, "status_code", 200) != 200:
            data = {}
            try:
                data = r.json()
            except Exception:  # noqa: BLE001
                pass
        else:
            data = r.json()
    except Exception as exc:  # noqa: BLE001
        # On-box crudhub raises on non-2xx; extract the JSON body from the
        # exception message if present so we can inspect the status field.
        msg = str(exc)
        data = {}
        try:
            # crudhub embeds the response JSON in the exception string after "::"
            import re as _re
            m = _re.search(r"\{.*\}", msg, _re.DOTALL)
            if m:
                data = json.loads(m.group())
        except Exception:  # noqa: BLE001
            pass
        if not data:
            # The probe itself failed (timeout / network / unreachable
            # endpoint) -- we did NOT get an authoritative verdict from the
            # vendor. Tag it `_probe_failed` so callers can fail open and NOT
            # cache it: persisting a probe hiccup as "error" would poison the
            # 5-min unhealthy TTL and silently drop containment/enrichment ops
            # even after the connector recovers.
            return {"status": "error", "_probe_failed": True,
                    "message": f"healthcheck request failed: {exc!r}"}

    # When the healthcheck signals it couldn't find a local config (agent-
    # proxied connector) or returns an async response, fall back to the agents
    # endpoint for the real per-agent status.
    _needs_agent_fallback = (
        (not data.get("status") and data.get("remote_status"))
        or (data.get("status") == "Disconnected"
            and "configuration" in (data.get("message") or "").lower())
    )
    if _needs_agent_fallback:
        return _healthcheck_via_agents(client, connector, version)
    # Reached the endpoint but got no usable status (e.g. non-2xx with an
    # unparseable body) -- same as a probe failure: not an authoritative
    # unhealthy verdict, so tag it and let callers fail open rather than cache.
    if not (isinstance(data, dict) and data.get("status")):
        return {"status": "error", "_probe_failed": True,
                "message": "healthcheck returned no status"}
    return data


def populate_connector_health(client, time_budget_s: float = 60.0,
                              force: bool = False) -> dict[str, Any]:
    """Discover every configured+active connector and cache a healthcheck for
    each of its configs (plus a connector-level '' verdict = healthy if ANY
    config is healthy). Called by warmup so `run_op`'s preflight gets cache
    hits instead of probing the vendor service on the first use of each
    connector.

    Healthchecks hit the upstream vendor service and can be slow, so the pass
    is bounded by `time_budget_s` -- once the budget is exhausted we stop and
    leave the rest to be filled lazily by `run_op`'s preflight on first use
    (so warmup never blows the platform's op timeout). Connectors whose cached
    verdict is still within its TTL are SKIPPED unless `force=True`, so repeat
    warmups within a version's lifetime don't re-hammer vendor services.
    Best-effort: returns a summary, never raises."""
    import time
    start = time.time()
    try:
        rows = _configured_rows(client)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"configured list failed: {exc!r}"}

    checked = healthy = 0
    skipped = fresh = 0
    summary: list[dict[str, Any]] = []
    for row in rows:
        name = row.get("name")
        version = row.get("version") or ""
        if not name:
            continue
        # Skip connectors already checked recently (cache still within TTL).
        if not force and _cached_health(name, version) is not None:
            fresh += 1
            continue
        if (time.time() - start) > time_budget_s:
            skipped += 1
            continue
        agent_id = row.get("_agent_id") or ""
        config_ids = _row_config_ids(row)
        verdicts: list[str | None] = []
        any_authoritative = False
        # Per-config healthchecks (when we can see individual config UUIDs).
        for cid in config_ids:
            hc = _live_healthcheck(client, name, version, cid, agent_id=agent_id)
            status = hc.get("status")
            # A probe failure (timeout / unreachable) is not an authoritative
            # verdict -- don't cache it (would poison the unhealthy TTL and drop
            # ops after recovery). Still record the status locally so the
            # summary/aggregate reflects this pass.
            if not hc.get("_probe_failed"):
                _store_health(name, version, status, hc.get("message") or "",
                              config=cid)
                any_authoritative = True
            verdicts.append(status)
            checked += 1
        # Connector-level (default) verdict. When we enumerated configs, the
        # '' key reflects "any config healthy"; otherwise it's a direct probe.
        if config_ids:
            agg = next((v for v in verdicts if _is_healthy_status(v)),
                       verdicts[0] if verdicts else "unknown")
            # Only cache the aggregate if at least one config gave an
            # authoritative answer; an all-probe-failed connector must not
            # leave a cached unhealthy '' row.
            if any_authoritative:
                _store_health(name, version, agg,
                              "aggregate of per-config checks")
        else:
            hc = _live_healthcheck(client, name, version, agent_id=agent_id)
            agg = hc.get("status")
            if not hc.get("_probe_failed"):
                _store_health(name, version, agg, hc.get("message") or "")
            checked += 1
        if _is_healthy_status(agg):
            healthy += 1
        summary.append({"connector": name, "version": version,
                        "configs": len(config_ids), "status": agg})
    return {"ok": True, "checked": checked, "healthy": healthy,
            "unhealthy": len(summary) - healthy, "skipped": skipped,
            "fresh_cached": fresh, "elapsed_s": round(time.time() - start, 1),
            "connectors": summary}


def populate_op_definitions(client, time_budget_s: float = 60.0,
                            force: bool = False) -> dict[str, Any]:
    """Pre-warm the live op-definition cache (operations + their parameters)
    for the box's configured connectors, so the agent works off real,
    instance-accurate op signatures at cache speed.

    The per-connector detail POST returns each operation WITH its parameter
    list, so one fetch captures operations + operation-params together. We warm
    **un-synced connectors first** -- those absent from the bundled catalog
    (`store_ops_count == 0`, e.g. the virustotal case) have no
    offline fallback, so the grounding path would otherwise do a multi-second
    live fetch on every pivot. Remaining budget then warms synced connectors
    too (the bundle can lag the live box), newest-need first.

    Bounded by `time_budget_s` (background pass -- never blocks warmup);
    connectors with a fresh cache are skipped unless `force`. Anything not
    reached is filled lazily by `validate_op_grounded` on first use.
    Best-effort: returns a summary, never raises."""
    import time
    start = time.time()
    try:
        rows = _configured_rows(client)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"configured list failed: {exc!r}"}

    def _store_ops_count(name: str) -> int:
        try:
            with _db() as conn:
                return conn.execute(
                    "SELECT COUNT(*) FROM operations WHERE connector_name=?",
                    (name,),
                ).fetchone()[0]
        except sqlite3.Error:
            return 0

    # Un-synced connectors first: they have no offline grounding fallback.
    named = [r for r in rows if r.get("name")]
    named.sort(key=lambda r: _store_ops_count(r["name"]) != 0)

    warmed = skipped = fresh = budget_skipped = 0
    for row in named:
        name = row["name"]
        version = row.get("version") or ""
        if not force and _cached_op_defs(name, version) is not None:
            fresh += 1
            continue
        if (time.time() - start) > time_budget_s:
            budget_skipped += 1
            continue
        try:
            ops = _live_ops_for(client, name, force=True)
            if ops:
                warmed += 1
            else:
                skipped += 1
        except Exception:  # noqa: BLE001 -- best-effort; grounding backfills
            skipped += 1
    return {"ok": True, "warmed": warmed, "empty_or_failed": skipped,
            "fresh_cached": fresh, "budget_skipped": budget_skipped,
            "elapsed_s": round(time.time() - start, 1)}


_CONFIG_USED: dict[str, str] = {}


def note_config_used(connector: str, config_id: str) -> None:
    """Remember the configuration a live op on ``connector`` last ANSWERED on.

    An action card for a connector with several configs and no default has no
    config of its own, and an approved card with no config fails
    (INTEGRATION-12) and is consumed. The investigation's own reads already
    proved one config works, so the card preselects it (`config_used`).
    Process-wide and per connector: only a successful op writes it, and the
    analyst can still switch the config on the card."""
    if connector and config_id:
        _CONFIG_USED[connector] = str(config_id)


def config_used(connector: str) -> str:
    """The config id (or name) a live op on ``connector`` last answered on."""
    return _CONFIG_USED.get(connector, "")


#: Total time one card spends probing configs it has no cached verdict for.
_CONFIG_PROBE_BUDGET_S = 15.0


def reachable_config_options(client, connector: str,
                             options: list[dict[str, Any]]
                             ) -> tuple[list[dict[str, Any]], int]:
    """(options whose own healthcheck passes, how many could not be judged).

    Uses the same per-config health the run preflight uses (cache first, then
    one live probe, stored for the next caller). A probe that failed to give an
    authoritative verdict, or that the time budget skipped, is counted as
    unjudged, never as healthy and never as down."""
    import time
    rows = _configured_rows(client)
    row = next((r for r in rows if r.get("name") == connector), None) or {}
    version = row.get("version") or ""
    start = time.time()
    healthy: list[dict[str, Any]] = []
    unjudged = 0
    for opt in options:
        cid = str(opt.get("id") or "")
        health = _cached_health(connector, version, cid)
        if health is None:
            if (time.time() - start) > _CONFIG_PROBE_BUDGET_S:
                unjudged += 1
                continue
            hc = _live_healthcheck(client, connector, version, cid,
                                   agent_id=opt.get("agent_id") or "")
            if hc.get("_probe_failed"):
                unjudged += 1
                continue
            _store_health(connector, version, hc.get("status"),
                          hc.get("message") or "", config=cid)
            health = hc
        if _is_healthy_status(health.get("status")):
            healthy.append(opt)
    return healthy, unjudged


def connector_config_options(client, connector: str) -> list[dict[str, Any]]:
    """Every active configuration of ``connector`` an action could run on.

    One entry per config: ``{id, name, default, runs_on_agent, agent_id,
    agent_name}``. Agent-bound configs come from the per-agent listing (the
    master's own listing hides them), so this is the set an approved action
    card can choose from. Returns ``[]`` on any hiccup -- callers fail open."""
    try:
        rows = _configured_rows(client)
    except Exception:  # noqa: BLE001
        return []
    agent_of: dict[str, str] = {}
    try:
        for ar in _agent_configured_rows(client):
            if ar.get("name") == connector:
                for cid in _row_config_ids(ar):
                    agent_of[str(cid)] = ar.get("_agent_id") or ""
    except Exception:  # noqa: BLE001
        pass
    names: dict[str, str] = {}
    if agent_of:
        try:
            r = client.session.get(client.base_url + "/api/3/agents",
                                   verify=client.verify_ssl)
            for m in (r.json().get("hydra:member") or []):
                if m.get("agentId"):
                    names[m["agentId"]] = m.get("name") or ""
        except Exception:  # noqa: BLE001
            pass
    local = set()
    try:
        local = _local_config_ids(client)
    except Exception:  # noqa: BLE001
        pass
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if row.get("name") != connector:
            continue
        for key in ("configuration", "configurations", "configs", "config"):
            for c in row.get(key) or []:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("config_id") or c.get("id") or c.get("uuid") or "")
                if not cid or cid in seen:
                    continue
                seen.add(cid)
                agent_id = agent_of.get(cid, "") if cid not in local else ""
                out.append({
                    "id": cid,
                    "name": c.get("name") or cid,
                    "default": bool(c.get("default")),
                    "runs_on_agent": bool(agent_id),
                    "agent_id": agent_id,
                    "agent_name": names.get(agent_id, "") if agent_id else "",
                })
    return out


def _resolve_config_id(rows: list[dict[str, Any]], connector: str,
                       config_name: str) -> str:
    """Map a run_op `config` name/id to its UUID using configured rows.

    When `config_name` is empty, prefer the connector's default configuration
    and fall back to the sole configuration. This matters for agent-proxied
    connectors: the platform often has no local default, so execute must send
    the agent configuration UUID explicitly.
    """
    for row in rows:
        if row.get("name") != connector:
            continue
        for key in ("configs", "configurations", "config", "configuration"):
            configs = row.get(key) or []
            if config_name:
                for c in configs:
                    if isinstance(c, str) and c == config_name:
                        return c
                    if not isinstance(c, dict):
                        continue
                    cid = c.get("config_id") or c.get("id") or c.get("uuid")
                    if config_name in (c.get("name"), cid):
                        if cid:
                            return str(cid)
                continue
            for c in configs:
                if isinstance(c, dict) and c.get("default"):
                    cid = c.get("config_id") or c.get("id") or c.get("uuid")
                    if cid:
                        return str(cid)
            if len(configs) == 1:
                c = configs[0]
                if isinstance(c, str):
                    return c
                if isinstance(c, dict):
                    cid = c.get("config_id") or c.get("id") or c.get("uuid")
                    if cid:
                        return str(cid)
    return ""


def _live_ops_for(client, connector: str,
                  force: bool = False) -> list[dict[str, Any]]:
    """Live operation objects for a connector -- cache-first.

    Reads the sqlite op-def cache (`connector_op_defs`, keyed by version), and
    only on a miss does the heavy per-connector detail POST (then caches it).
    The list endpoint omits operations, so the detail POST is the only way to
    enumerate them (same path the catalogue sync uses). Returns `[]` on any
    hiccup so callers fail open. `force=True` bypasses the cache (used by the
    warmup pass)."""
    rows = _configured_rows(client)
    row = next((r for r in rows if r.get("name") == connector), None)
    if not row:
        return []
    version = row.get("version") or ""
    if not force:
        cached = _cached_op_defs(connector, version)
        if cached is not None:
            return cached
    cid = row.get("id") or row.get("uuid")
    if not cid:
        return []
    detail = client.post(f"/api/integration/connectors/{cid}/", {}) or {}
    ops = detail.get("operations") or []
    if not isinstance(ops, list):
        ops = []
    _store_op_defs(connector, version, ops)
    return ops


def _fetch_live_op(client, connector: str,
                   op: str) -> tuple[dict[str, Any] | None, list[str]]:
    """Return `(op_def, op_names)` from the LIVE connector definition.

    `op_def` is the matching operation object (with its `parameters` list) or
    None; `op_names` is every op name on the connector. Backed by the cached
    `_live_ops_for`, so repeat grounding calls in a hunt don't re-fetch. One
    lookup shared by op-existence AND param grounding. Returns `(None, [])` on
    any hiccup so callers fail open."""
    ops = _live_ops_for(client, connector)
    op_names = [n for n in ((o.get("operation") or o.get("name")) for o in ops)
                if isinstance(n, str) and n]
    op_def = next(
        (o for o in ops if (o.get("operation") or o.get("name")) == op), None)
    return op_def, op_names


def _op_not_in_live(connector: str, op: str,
                    op_names: list[str]) -> dict[str, Any] | None:
    """`unknown_operation` envelope when `op` isn't in a non-empty live op list,
    else None (an empty list can't prove non-existence)."""
    if not op_names or op in op_names:
        return None
    close = difflib.get_close_matches(op, op_names, n=5, cutoff=0.4)
    suggestions = [
        f"Use find_operation(connector={connector!r}) to list the real ops",
        "Then get_op_schema(connector, op) before run_op/emit_card(card_type='action')",
    ]
    if close:
        suggestions.insert(0, f"Did you mean one of: {close}?")
    return _err(
        "unknown_operation",
        f"operation '{op}' not found on live connector '{connector}' "
        f"({len(op_names)} ops available)",
        suggestions=suggestions,
        connector=connector,
        op=op,
        near=close,
    )


def _validate_op_live(client, connector: str, op: str) -> dict[str, Any] | None:
    """Confirm `op` exists on the LIVE connector definition.

    Used as the fallback when the offline reference store has no ops
    catalogued for `connector` (so `_validate_op_exists` couldn't decide).

    Returns an `unknown_operation` error (with near-matches) when the live
    op list is non-empty and `op` isn't in it; None otherwise -- including on
    ANY lookup failure, so a transient hiccup never false-rejects a real op
    (the execute call still reports genuine errors).
    """
    try:
        _op_def, op_names = _fetch_live_op(client, connector, op)
    except Exception:  # noqa: BLE001
        return None
    return _op_not_in_live(connector, op, op_names)


def _validate_op_params_live(op_def: dict[str, Any] | None, connector: str,
                             op: str,
                             params: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate `params` against a LIVE op definition's parameter list.

    The offline-store analog (`_shared._validate_op_params`) no-ops when the op
    has no params catalogued -- exactly the un-synced case that lets the agent
    burn turns guessing param names live (`ip`→`ip_address`→`indicator`, the
    `invest_excessive_mail_egress` flail). This closes that gap: unknown-param
    (typo detector) + missing-required, validated against the live connector
    definition. Deliberately loose -- select-option membership and type checks
    stay on the offline path; here we only reject names that don't exist and
    required names that are absent. Returns a `bad_params` envelope or None.

    Fails open (None) when the live op has no parameter list (can't prove a
    name is unknown), mirroring `_op_not_in_live`'s empty-list guard. Jinja
    template values are left alone -- only top-level membership is judged."""
    params = params or {}
    plist = (op_def or {}).get("parameters") or []
    if not isinstance(plist, list) or not plist:
        return None
    known: dict[str, dict[str, Any]] = {}
    for p in plist:
        if not isinstance(p, dict):
            continue
        name = p.get("name") or p.get("title")
        if name:
            known[name] = p
    if not known:
        return None

    issues: list[dict[str, Any]] = []
    for key in params:
        if key not in known:
            close = difflib.get_close_matches(key, list(known), n=3, cutoff=0.5)
            issues.append({
                "param": key, "problem": "unknown", "near": close,
                "detail": (f"'{key}' is not a parameter of {connector}/{op}"
                           + (f"; did you mean {close}?" if close else "")),
            })
    for name, p in known.items():
        if not p.get("required"):
            continue
        val = params.get(name)
        if name not in params or val is None or val == "":
            issues.append({
                "param": name, "problem": "missing_required",
                "detail": f"required parameter '{name}' "
                          f"({p.get('title') or name}) is missing",
            })
    if not issues:
        return None
    # The live op-def is already in hand (`known`), so embed a COMPACT param
    # signature inline rather than telling the agent to spend another round-trip
    # on get_op_schema (~6KB). One line per param: name, required flag, type, and
    # a select-option count (not the options themselves -- those stay in the full
    # schema). This turns the flail loop (fail -> discover -> retry, 3 turns +
    # heavy schema) into fail-with-the-answer -> retry (2 turns, tiny payload).
    valid_params = _compact_param_sig(plist)
    return _err(
        "bad_params",
        f"operation '{op}' on '{connector}' called with {len(issues)} "
        f"invalid argument(s) (validated against the live connector definition)",
        suggestions=[
            "Re-issue the call with corrected args using `valid_params` below "
            "(no need to call get_op_schema -- the full param list is inline).",
            f"For select options / types in detail, call "
            f"get_op_schema({connector!r}, {op!r}).",
        ],
        connector=connector,
        op=op,
        issues=issues,
        valid_params=valid_params,
    )


def _compact_param_sig(plist: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A minimal, low-token parameter signature from a live op param list:
    name + required + type, plus an option *count* when the param is a select
    (the option values themselves live in the full get_op_schema). Built so an
    agent that guessed a param name can correct it from the error alone."""
    sig: list[dict[str, Any]] = []
    for p in plist:
        if not isinstance(p, dict):
            continue
        name = p.get("name") or p.get("title")
        if not name:
            continue
        entry: dict[str, Any] = {"name": name}
        if p.get("required"):
            entry["required"] = True
        ptype = p.get("type") or p.get("fieldType")
        if ptype:
            entry["type"] = ptype
        opts = p.get("options") or p.get("choices")
        if isinstance(opts, list) and opts:
            entry["options_count"] = len(opts)
        sig.append(entry)
    return sig


def _preflight_connector(client, connector: str,
                         config_name: str = "") -> dict[str, Any] | None:
    """Return a structured error dict if `connector` is not configured or not
    healthy on the live instance; None when it's good to run.

    Infrastructure hiccups (the preflight calls themselves failing) do NOT
    block -- we let the actual execute surface those so we never false-negative
    a working connector on a transient lookup error.
    """
    # A config-less built-in (cyops_utilities) ships with FortiSOAR and never
    # has a saved configuration, so "no active configuration" is its normal
    # state. A pinned config name still goes through the lookup below.
    from ..compiler.record_op_checks import CONFIG_LESS_CONNECTORS
    if connector in CONFIG_LESS_CONNECTORS and not (config_name or "").strip():
        return None
    try:
        rows = _configured_rows(client)
    except Exception:  # noqa: BLE001
        from .caller_scope import current_caller
        if current_caller():
            # An analyst's call we cannot scope to their teams: refuse rather
            # than run on a configuration they may not be allowed to use.
            return _err("config_not_available",
                        f"could not check which '{connector}' configurations "
                        "you can use; try again.", connector=connector)
        return None  # can't preflight → don't block; execute will report real errors
    cands = [x for x in rows if x.get("name") == connector]
    if not cands:
        from .caller_scope import current_caller
        if current_caller():
            try:
                exists = any(x.get("name") == connector
                             for x in _all_configured_rows(client))
            except Exception:  # noqa: BLE001
                exists = False
            if exists:
                # Configured on the box, but every configuration belongs to
                # teams this analyst is not in. Not a missing config: saying
                # "add one" would send them to create a duplicate.
                return _err(
                    "config_not_available",
                    f"'{connector}' is configured on this FortiSOAR box, but "
                    "none of its configurations are shared with your teams, "
                    "so it can't run for you. A playbook step on it can still "
                    "be written; it runs once a configuration is shared.",
                    suggestions=["ask an administrator to add one of your "
                                 f"teams to a '{connector}' configuration"],
                    connector=connector,
                )
        return _err(
            "connector_not_configured",
            f"'{connector}' has no active configuration on this FortiSOAR "
            "instance, so its operations can't run. A playbook step on it "
            "can still be written; it runs once the connector is configured.",
            suggestions=[
                f"Add and activate a configuration for '{connector}' under "
                "Settings → Connectors, then retry.",
                "Use `list_configured_connectors` to see what IS configured "
                "and pick an available alternative.",
            ],
            connector=connector,
            # Never dead-end the analyst: if this connector is the only way to
            # do what they need (no equivalent configured alternative), forward
            # this into emit_capability_gap_card. During a wide enrichment
            # fan-out, prefer skip-and-mention instead (see system prompt).
            suggested_card=_capability_gap_suggestion(
                id=f"capgap_cfg_{connector}",
                missing=f"the '{connector}' connector",
                why=(f"'{connector}' has no active configuration on this "
                     f"instance, so its operations can't run"),
                fix_steps=[
                    f"Add and activate a configuration for '{connector}' "
                    f"under Settings → Connectors.",
                    "Save it and confirm it shows as Available.",
                ],
                resume_value="recheck_connector",
                tips=[
                    {"text": f"Keep '{connector}' configured so I can use it "
                             f"without an approval round-trip next time."},
                ],
                alternatives=[
                    {"label": "Skip this & note the gap", "value": "skip_gap"},
                ],
            ),
        )
    version = cands[0].get("version") or ""
    agent_id = cands[0].get("_agent_id") or ""
    config_id = _resolve_config_id(rows, connector, config_name)
    if config_name and not config_id:
        # A named config this analyst cannot see (another team's, or none by
        # that name). Running with "" would fall back to the connector's
        # default -- possibly another team's -- so refuse.
        visible = sorted({str(c["name"]) for r in rows if r.get("name") == connector
                          for c in (r.get("configuration") or [])
                          if isinstance(c, dict) and c.get("name")})
        return _err(
            "config_not_available",
            f"'{connector}' has no configuration named {config_name!r} that "
            "you can use.",
            suggestions=([f"configurations you can use: {', '.join(visible)}"]
                         if visible else [])
            + ["ask the analyst which configuration to use"],
            connector=connector,
        )

    # Healthcheck the connector BEFORE running an op. This is cheap -- the
    # healthcheck endpoint returns in ~0.5s (it's the connector's *ops* that
    # are slow when the upstream is down, not the healthcheck) -- and it's the
    # whole point of the gate: a Disconnected connector (e.g. FortiSIEM whose
    # SIEM is unreachable) is caught here in half a second instead of the agent
    # burning minutes on op timeouts. Result is cached (4h healthy / 5min
    # unhealthy) and pre-warmed by warmup's background pass, so repeat calls in
    # a hunt are free; an 8s per-call timeout caps a pathologically slow check.
    health = _cached_health(connector, version, config_id)
    if health is None:
        hc = _live_healthcheck(client, connector, version, config_id,
                               agent_id=agent_id)
        if hc.get("_probe_failed"):
            # The healthcheck probe itself failed (timeout / unreachable
            # endpoint), which is NOT an authoritative "connector down"
            # verdict. Don't cache it (would block ops for the 5-min unhealthy
            # TTL even after recovery) and fail OPEN -- let the op run. If the
            # upstream really is down the op fails loudly on its own, rather
            # than a probe hiccup manufacturing a capability gap here.
            return None
        status = hc.get("status")
        message = hc.get("message") or hc.get("error") or ""
        _store_health(connector, version, status, message, config=config_id)
        health = {"status": status, "message": message}

    if not _is_healthy_status(health.get("status")):
        return _err(
            "connector_unhealthy",
            f"'{connector}' is configured but its healthcheck is failing "
            f"(status: {health.get('status')!r}). {health.get('message') or ''}".strip(),
            suggestions=[
                f"Check the '{connector}' connector configuration "
                "(credentials, host, network reachability) and re-run its "
                "health check, then retry.",
            ],
            connector=connector,
            version=version,
            health_status=health.get("status"),
            suggested_card=_capability_gap_suggestion(
                id=f"capgap_health_{connector}",
                missing=f"a healthy '{connector}' connector",
                why=(f"'{connector}' is configured but its healthcheck is "
                     f"failing (status {health.get('status')!r})"
                     + (f": {health.get('message')}" if health.get('message')
                        else "")),
                fix_steps=[
                    f"Open the '{connector}' configuration and check "
                    f"credentials, host, and network reachability.",
                    "Re-run its health check until it returns Available.",
                ],
                resume_value="recheck_connector",
                tips=[
                    {"text": "A connector that fails its healthcheck is caught "
                             "here in ~0.5s instead of timing out mid-op -- fix "
                             "the config and I'll pick it straight back up."},
                ],
                alternatives=[
                    {"label": "Skip this & note the gap", "value": "skip_gap"},
                ],
            ),
        )
    return None


def _live_client_for_grounding():
    """Resolve a live FSR client for emit-time op grounding, or None when no
    live target is configured / probes are unavailable.

    Isolated so a caller without a client of its own (`emit_action_card`) shares
    `run_op`'s resolution path, and so tests can stub the live half. Never
    raises -- any resolution problem yields None (fail open)."""
    try:
        sys.path.insert(0, str(REPO_ROOT / "tooling"))
        from probes._env import get_client, get_config
    except ImportError:
        return None
    try:
        if not get_config().is_live():
            return None
        return get_client()
    except Exception:  # noqa: BLE001
        return None


def validate_op_grounded(connector: str, op: str,
                         params: dict[str, Any] | None = None,
                         client=None) -> dict[str, Any] | None:
    """Grounding guarantee shared by `run_op` AND `emit_card(card_type='action')`: a
    hallucinated/typo'd op -- or, when `params` is supplied, a call with
    unknown/missing-required arguments -- must NEVER reach the analyst (as an
    approval card) or the live box (as an execute). Returns an
    `unknown_operation` / `bad_params` error envelope or None to proceed.

    Two layers, matching the contract's "offline reference store, with a live
    connector-definition fallback":

    1. Offline store (`_validate_op_exists`) -- decisive when the connector's
       ops are catalogued. Offline PARAM validation lives in the callers'
       `_shared._validate_op_params`, which is likewise decisive when params
       are catalogued.
    2. Live connector definition -- used ONLY when the store has 0 ops for the
       connector (un-synced reference DB). A single detail fetch grounds BOTH
       the op name and (when `params` is given) the argument names, so the
       agent stops discovering param names by trial-and-error live (the
       `invest_excessive_mail_egress` flail / the deferred half of 1.6).
       Requires a configured live client; `run_op` passes its already-
       resolved+preflighted client, `emit_card(card_type='action')` lets us resolve lazily.

    Fails OPEN (returns None) on any client/preflight/lookup hiccup, so a
    transient problem never false-rejects a real op. This is why the live half
    can be added to the emit path without risking a false reject on a flaky
    network."""
    off_err = _shared._validate_op_exists(connector, op)
    if off_err is not None:
        return off_err
    # Offline returned None: either the op genuinely exists, or the connector
    # has 0 ops catalogued. Only the latter needs the live fallback -- avoid a
    # needless round-trip when the offline check was already decisive.
    try:
        with _db() as conn:
            store_ops_count = conn.execute(
                "SELECT COUNT(*) FROM operations WHERE connector_name=?",
                (connector,),
            ).fetchone()[0]
    except sqlite3.Error:
        return None  # store unreadable → fail open
    if store_ops_count != 0:
        return None  # op (and its params) are catalogued → offline is decisive
    # Un-synced connector → validate against the live definition.
    if client is None:
        client = _live_client_for_grounding()
    if client is None:
        return None  # no live target → can't prove non-existence → fail open
    try:
        preflight_err = _preflight_connector(client, connector)
    except Exception:  # noqa: BLE001
        return None
    if preflight_err is not None:
        # Connector itself isn't configured/healthy. We own only op-grounding
        # here, so fail open and let the caller's own preflight / the execute
        # surface the connector problem (run_op preflights separately; emit's
        # card will fail at execute-time preflight, which is the right gate).
        return None
    try:
        op_def, op_names = _fetch_live_op(client, connector, op)
    except Exception:  # noqa: BLE001
        return None
    op_err = _op_not_in_live(connector, op, op_names)
    if op_err is not None:
        return op_err
    if params is not None:
        try:
            return _validate_op_params_live(op_def, connector, op, params)
        except Exception:  # noqa: BLE001
            return None
    return None


# ---------------------------------------------------------------------------
# Output summarization -- keep enrichment blobs out of the LLM context
# ---------------------------------------------------------------------------
# Per-connector field whitelists. We prune to the fields that actually drive a
# verdict (and that the widget's ioc_card reads); everything else (per-engine
# results, whois, certificate chains, raw histograms) is dropped before the
# tool_result goes back into context.
_VT_ATTR_KEEP = {"last_analysis_stats", "reputation", "tags", "total_votes",
                 "categories", "country", "as_owner", "asn",
                 "last_analysis_date", "network", "regional_internet_registry"}
_SHODAN_KEEP = {"ip", "ip_str", "org", "isp", "asn", "country_name",
                "country_code", "city", "hostnames", "domains", "ports",
                "tags", "os", "last_update", "vulns"}
_ABUSEIPDB_KEEP = {"ipAddress", "abuseConfidenceScore", "countryCode",
                   "totalReports", "numDistinctUsers", "isTor",
                   "isWhitelisted", "usageType", "domain", "isp",
                   "lastReportedAt"}
_SUMMARIZE_MAX_BYTES = 6000


def _prune_known_enrichment(cn: str, data: Any) -> Any | None:
    """Field-whitelist prune for known threat-intel connectors. Preserves the
    original nesting (so downstream extractors keep working). None = not a
    known enricher."""
    if not isinstance(data, dict):
        return None
    if "virustotal" in cn and isinstance(data.get("attributes"), dict):
        kept = {k: data[k] for k in ("id", "type") if k in data}
        kept["attributes"] = {k: v for k, v in data["attributes"].items()
                              if k in _VT_ATTR_KEEP}
        return kept
    if "shodan" in cn and ("ip_str" in data or "ports" in data or "org" in data):
        return {k: v for k, v in data.items() if k in _SHODAN_KEEP}
    if "abuseipdb" in cn:
        nested = data.get("data")
        inner = nested if isinstance(nested, dict) else data
        pruned = {k: v for k, v in inner.items() if k in _ABUSEIPDB_KEEP}
        return {"data": pruned} if "data" in data else pruned
    if "fortiguard" in cn and isinstance(data.get("data"), list):
        # Keep the per-indicator verdict block; drop the big `location`
        # country histogram and anything else at the top level.
        out_recs = []
        for rec in data["data"][:5]:
            if not isinstance(rec, dict):
                continue
            vals = rec.get("values") or {}
            kept_vals = {k: vals[k] for k in
                        ("threatinfo", "geoip", "asn", "ptr", "riskinfo")
                        if k in vals}
            out_recs.append({"ip": rec.get("ip"), "values": kept_vals})
        return {"data": out_recs}
    return None


# --- Event/alert list digest (FortiSIEM / FortiAnalyzer hunting) -----------
# A hunt op (search_events, get_associated_events, FAZ get_alerts /
# get_events_for_incident / get_alert_event_logs, run_report, …) returns many
# homogeneous rows, each carrying a raw log blob + dozens of parsed fields.
# Dumping the first 5 raw rows is both lossy and bulky. For triage the agent
# reasons over AGGREGATES -- which IPs/users/hosts recur, what volume, what
# time spread -- so we collapse a long row list into a digest: count, time
# window, top-N facets with counts, and a few pruned sample rows. Shape-gated
# (>= this many uniform dict rows) so small/structured results pass through
# untouched. The full observed schema is still stored for authoring, and the
# agent can get_event_details / get_record a single row when it needs depth.
_DIGEST_MIN_ROWS = 8
_DIGEST_TOP_N = 8
_DIGEST_SAMPLES = 3
# Raw log / message payloads -- never worth echoing into context.
_RAW_BLOB_RE = re.compile(
    r"raw|_raw|rawmsg|rawevent|eventlog|logmessage|payload|rawmessage", re.I)
_TIME_HINT_RE = re.compile(r"time|date|timestamp|recv|epoch|seen", re.I)
# Facet families: indicator category → key-name substrings (matched
# case-insensitively against each row's keys). Covers FortiSIEM
# (srcIpAddr/destIpAddr/user/action/eventType) and FortiAnalyzer
# (srcip/dstip/user/devname/action/subtype) naming alike.
_FACET_FAMILIES: dict[str, tuple[str, ...]] = {
    "src_ip": ("srcipaddr", "srcip", "sourceip", "src_ip", "source_ip"),
    "dst_ip": ("destipaddr", "dstip", "destip", "destinationip", "dst_ip"),
    "user": ("username", "srcuser", "dstuser", "accountname", "user"),
    "host": ("hostname", "devname", "devicename", "computer", "endpoint",
             "host"),
    "action": ("action", "disposition"),
    "event": ("eventtype", "eventname", "event_type", "subtype", "rulename",
              "rule", "signature"),
    "severity": ("severity", "threatlevel", "priority", "level"),
    "dst_port": ("destport", "dstport", "destinationport", "dport"),
}


def _pick_family_keys(keys: list[str]) -> dict[str, str]:
    """Map each facet family to the best-matching key in `keys` (exact
    match preferred over substring), so we tally a consistent column."""
    low = {k: k.lower() for k in keys}
    chosen: dict[str, str] = {}
    for fam, subs in _FACET_FAMILIES.items():
        hit = next((k for k in keys if low[k] in subs), None)  # exact-ish
        if hit is None:
            hit = next((k for k in keys
                        if any(s in low[k] for s in subs)), None)
        if hit is not None:
            chosen[fam] = hit
    return chosen


def _prune_event(rec: dict[str, Any]) -> dict[str, Any]:
    """A single sample row with raw blobs dropped + strings capped."""
    out: dict[str, Any] = {}
    for k, v in rec.items():
        if _RAW_BLOB_RE.search(k) or v in (None, "", [], {}):
            continue
        out[k] = (v[:200] + "…") if isinstance(v, str) and len(v) > 200 else v
    return out


def _digest_record_list(data: Any) -> dict[str, Any] | None:
    """Collapse a long list of homogeneous event/alert rows into an
    aggregate digest. Returns None when `data` isn't a hunt-style row list."""
    if not (isinstance(data, list) and len(data) >= _DIGEST_MIN_ROWS
            and all(isinstance(x, dict) for x in data[:20])):
        return None
    keys = list(data[0].keys())
    fam_keys = _pick_family_keys(keys)
    from collections import Counter
    facets: dict[str, Any] = {}
    for fam, k in fam_keys.items():
        c: Counter = Counter()
        for rec in data:
            v = rec.get(k)
            if v not in (None, "", [], {}):
                c[str(v)[:80]] += 1
        if c:
            facets[fam] = {
                "field": k,
                "distinct": len(c),
                "top": [{"value": val, "count": ct}
                        for val, ct in c.most_common(_DIGEST_TOP_N)],
            }
    window = None
    time_key = next((k for k in keys if _TIME_HINT_RE.search(k)), None)
    if time_key:
        times = [rec.get(time_key) for rec in data if rec.get(time_key)]
        if times:
            window = {"field": time_key,
                      "min": str(min(times))[:40], "max": str(max(times))[:40]}
    return {
        "_digest": "event_list",
        "count": len(data),
        "time_window": window,
        "facets": facets,
        "samples": [_prune_event(r) for r in data[:_DIGEST_SAMPLES]],
        "note": (f"{len(data)} rows aggregated; {_DIGEST_SAMPLES} sample row(s) "
                 "shown. Use get_event_details / get_record for a single row's "
                 "full fields."),
    }


_GENERIC_MAX_KEYS = 40


def _truncate_generic(obj: Any, depth: int = 0) -> Any:
    """Bound an arbitrary payload: cap string length, list length, dict
    breadth, and recursion depth so an unknown op can't flood context."""
    if isinstance(obj, str):
        return obj if len(obj) <= 300 else obj[:300] + "…"
    if isinstance(obj, list):
        head = [_truncate_generic(x, depth + 1) for x in obj[:5]]
        if len(obj) > 5:
            head.append(f"…(+{len(obj) - 5} more items)")
        return head
    if isinstance(obj, dict):
        if depth >= 4:
            return {"…": "(truncated)"}
        # Empty fields say nothing and come first in a vendor's alphabetical
        # field order (a ServiceNow incident is ~100 fields, most of them ""):
        # a plain "first 40 keys" cut spent the budget on them and dropped
        # description/short_description. Drop them first, then cap, and say
        # how many fields went so the model knows the record is partial.
        full = {k: v for k, v in obj.items() if v not in (None, "", [], {})}
        kept = {k: _truncate_generic(v, depth + 1)
                for k, v in list(full.items())[:_GENERIC_MAX_KEYS]}
        if len(full) > _GENERIC_MAX_KEYS:
            kept["…"] = f"(+{len(full) - _GENERIC_MAX_KEYS} more fields)"
        return kept
    return obj


def _fortiedr_collector_utc(cn: str, op: str, data: Any) -> Any:
    """A raw FortiEDR ``get_collector_list`` reports ``lastSeenTime`` in the
    console's local timezone with no offset field, so a Running collector that
    checked in a minute ago looks hours stale. The offset is self-contained in
    this very payload (a Running collector heartbeats within minutes of now), so
    convert the collector times to UTC in place, shape unchanged. Idempotent:
    an already-UTC ``...Z`` value does not match the console format and is left
    alone, so edr_host's own conversion is never doubled. Event ops carry no
    heartbeat, so their windowing stays edr_host's job (it reads the offset off
    the collector roster); this only rescues the raw collector path."""
    if "fortiedr" not in cn or "get_collector_list" not in op.lower():
        return data
    from datetime import datetime, timezone

    from fsr_playbooks.mcp_server import tools_edr as _te
    rows = [r for r in (data if isinstance(data, list) else _te._rows(data))
            if isinstance(r, dict)]
    if not rows:
        return data
    off = _te._console_offset(rows, datetime.now(timezone.utc))
    if off is None:
        return data
    conv = {id(r): _te._utc_times(r, off) for r in rows}
    if isinstance(data, list):
        return [conv.get(id(r), r) for r in data]
    out = dict(data)
    for key in ("data", "collectors", "results", "samples"):
        if isinstance(out.get(key), list):
            out[key] = [conv.get(id(r), r) if isinstance(r, dict) else r
                        for r in out[key]]
            break
    return out


def _summarize_op_output(connector: str, op: str,
                         data: Any) -> tuple[Any, bool]:
    """Return (summarized_data, truncated?). Known enrichers are field-pruned;
    anything still over the byte budget is generically truncated."""
    data = _fortiedr_collector_utc(connector.lower(), op, data)
    pruned = _prune_known_enrichment(connector.lower(), data)
    truncated = pruned is not None
    if pruned is not None:
        data = pruned
    else:
        # Hunt-style row lists (FortiSIEM/FAZ events & alerts, and any op
        # returning many uniform records): collapse to an aggregate digest
        # instead of dumping raw rows. Shape-gated, so small/structured
        # results are untouched.
        digest = _digest_record_list(data)
        if digest is not None:
            return digest, True
    try:
        size = len(json.dumps(data, default=str))
    except Exception:  # noqa: BLE001
        return data, truncated
    if size <= _SUMMARIZE_MAX_BYTES:
        return data, truncated
    return _truncate_generic(data), True


# ---------------------------------------------------------------------------
# Agent-proxied run_op (force-fail playbook wrap)
# ---------------------------------------------------------------------------
# Agent-bound connector configs make POST /api/integration/execute/ fire-and-
# forget: the sync response is always {remote_status:"in-progress", result:{}},
# the op DOES run, but the real output is websocket-pushed and the transient
# ExecuteAction row is deleted (not REST-pollable). To get the result we route
# the op through a 2-step playbook [connector op] -> [set_variable {{ 1/0 }}].
# FSR discards step results on a SUCCESSFUL run (even with debug:true) but
# RETAINS them on a FAILED run, so the intentional Boom failure makes the
# connector step's real output recoverable. See memory
# fsr_agent_proxied_execute_async.md for the full live-verified recipe.

_AGENT_CFG_CACHE: dict[str, Any] = {"ts": 0.0, "ids": None}


def _local_config_ids(client) -> set[str]:
    """Config UUIDs runnable LOCALLY on the master node (the non-agent
    `configured=true` set). A raw /api/integration/execute/ against these
    returns inline results, so they must NOT be treated as agent-proxied --
    even when the same config_id also surfaces under a remote agent (a tenant
    `connector_details?agent=…` query echoes the master's shared configs)."""
    ids: set[str] = set()
    try:
        r = client.session.post(
            client.base_url
            + "/api/integration/connector_details/?format=json"
            "&configured=true&exclude=operation&active=true",
            json={}, verify=client.verify_ssl,
        )
        if getattr(r, "status_code", 200) == 200:
            for row in (r.json().get("data") or []):
                for cid in _row_config_ids(row):
                    ids.add(str(cid))
    except Exception:  # noqa: BLE001
        pass
    return ids


def _agent_config_ids(client) -> set[str]:
    """Cached set of config UUIDs that are ONLY reachable through a FortiSOAR
    Agent -- a raw /api/integration/execute/ against them is fire-and-forget, so
    run_op must route them through the force-fail playbook instead.

    Configs that are ALSO configured locally on the master are excluded: they
    execute inline directly, and the agent-wrap reads its result from a
    persisted workflow step that FSR truncates (large lists come back capped).
    Short TTL like _configured_rows (the agent install set rarely changes)."""
    import time
    if (_AGENT_CFG_CACHE["ids"] is not None
            and (time.time() - _AGENT_CFG_CACHE["ts"]) < _CONFIGURED_TTL_S):
        return _AGENT_CFG_CACHE["ids"]
    ids: set[str] = set()
    try:
        for row in _agent_configured_rows(client):
            for cid in _row_config_ids(row):
                ids.add(str(cid))
        # Drop anything also runnable locally -- direct execute is correct (and
        # lossless) for those; the wrap is only for agent-EXCLUSIVE configs.
        ids -= _local_config_ids(client)
    except Exception:  # noqa: BLE001 -- fail open: treat as non-agent
        ids = set()
    _AGENT_CFG_CACHE["ids"] = ids
    _AGENT_CFG_CACHE["ts"] = time.time()
    return ids


def _prune_hidden_for_wrap(connector: str, op: str, params: dict) -> list[str]:
    """Remove (in place) the params FSR would hide for these discriminator
    values; returns the dropped names. A catalog miss leaves params untouched."""
    try:
        from ..compiler.resolver import Resolver
        from ..compiler.skill_compiler import prune_hidden_params
        resolver = Resolver(DB_PATH)
        step = {"type": "connector", "connector": connector, "operation": op,
                "params": params}
        return prune_hidden_params(step, resolver.operation_param_rules)
    except Exception:  # noqa: BLE001 -- the compile below still reports a real conflict
        return []


def _run_op_via_agent_playbook(connector: str, op: str,
                               params: dict[str, Any], config_id: str,
                               version: str, agent_id: str,
                               client, timeout_s: int = 120,
                               step_name: str = "",
                               summarize: bool = True,
                               state_changing: bool = False) -> dict[str, Any]:
    """Execute an agent-bound op ONCE via a force-fail playbook and return its
    real result. Builds [connector op] -> [set_variable boom={{ 1/0 }}],
    pushes the UNWRAPPED collection, triggers it, polls to the (expected)
    failed terminal, reads the connector step result, then hard-purges.

    Returns the same envelope shape as run_op's execute path:
      success → {ok:true, data, output_shape, ..., _via_agent:true, _agent_id}
      connector op failed → {ok:false, status, message, _via_agent:true}
      timeout → {ok:false, status:"agent_timeout", ...}
    """
    import time

    import yaml as _yaml
    # Relative import: works both in dev (fsr_playbooks is top-level) and on the
    # FortiSOAR box (fsr_playbooks is a sub-package of the connector). The compiler
    # is the only dependency -- `_hard_purge` is inlined below so the wrap never
    # needs the repo-only `e2e` test package, which isn't vendored.
    try:
        from ..compiler import compile_yaml as _compile
    except Exception as e:  # noqa: BLE001
        return _err("agent_wrap_import_failed", f"import failed: {e!r}")

    # Filled by the finally-purge; attached to the success envelope by reference
    # so a leaked-cleanup regression is observable without box-side logs.
    _diag: dict[str, Any] = {}

    # Drop params the chosen branch hides. A direct execute ignores them (FSR
    # never sends a hidden field), but the wrap COMPILES the op as a playbook
    # step, and the compiler rightly refuses a two-branch param set -- so an
    # approved card carrying `duration` with time_to_live='1 Day' ran fine on
    # an on-box config and failed only on the agent. Same fix, same helper, as
    # the trace path (`prune_hidden_params`): the pruned set is what executes.
    params = dict(params or {})
    _pruned = _prune_hidden_for_wrap(connector, op, params)

    # Unique, non-colliding collection name so concurrent wraps never clash.
    suffix = str(int(time.time() * 1000))[-9:]
    coll_name = f"00 - Agent Run {connector} {suffix}"
    pb_name = f"AgentRun_{suffix}"
    coll_doc = {
        "collection": coll_name,
        "visible": False,
        "playbooks": [{
            "name": pb_name,
            "debug": True,
            "priority": "High",
            "steps": [
                {"name": "Start", "type": "start", "next": "Run"},
                {"name": "Run", "type": "connector", "next": "Boom",
                 "connector": connector,
                 "operation": op,
                 "config": config_id,
                 "params": params},
                {"name": "Boom", "type": "set_variable",
                 "vars": {"boom": "{{ 1/0 }}"}},
            ],
        }],
    }
    result = _compile(_yaml.safe_dump(coll_doc, sort_keys=False), DB_PATH)
    if not result.ok:
        return _err("agent_wrap_compile_failed",
                    "; ".join(e.message for e in result.errors))
    coll = result.compiled_json()["data"][0]
    coll_uuid = coll["uuid"]
    wf = coll["workflows"][0]
    wf_uuid = wf["uuid"]
    # `priority` ("High") is already a live-synced picklist IRI stamped by the
    # compiler's resolver, and `debug: true` is compiled in -- both ride the POST.

    try:
        # 1) UNWRAPPED push: bare collection dict via the raw session (the
        #    crudhub/pyfsr .post wrappers double-wrap → server-side TypeError).
        pr = client.session.post(
            client.base_url + "/api/3/workflow_collections",
            json=coll, verify=client.verify_ssl)
        if getattr(pr, "status_code", 500) >= 400:
            return _err("agent_wrap_push_failed",
                        f"HTTP {pr.status_code}: {pr.text[:300]}")

        # 2) Belt-and-braces: ensure debug is on so step results persist even
        #    if a future emitter change drops it (priority rides the POST).
        try:
            client.session.put(
                client.base_url + f"/api/3/workflows/{wf_uuid}",
                json={"debug": True}, verify=client.verify_ssl)
        except Exception:  # noqa: BLE001 -- compiled value already carries it
            pass

        # 3) Trigger (designer Run-button style).
        tr = client.session.post(
            client.base_url + f"/api/triggers/1/notrigger/{wf_uuid}",
            json={"input": {}, "request": {"data": {}},
                  "useMockOutput": False, "globalMock": False},
            verify=client.verify_ssl)
        if getattr(tr, "status_code", 500) >= 400:
            return _err("agent_wrap_trigger_failed",
                        f"HTTP {tr.status_code}: {tr.text[:300]}")
        task_id = (tr.json() or {}).get("task_id") if isinstance(tr.json(), dict) else None
        if not task_id:
            return _err("agent_wrap_no_task", "trigger returned no task_id")

        # 4) Poll to terminal (will be `failed` because of Boom).
        terminal = {"finished", "failed", "terminated",
                    "finished_with_error", "rejected"}
        poll_url = (client.base_url + "/api/wf/api/workflows/?format=json"
                    f"&limit=1&ordering=-modified&task_id={task_id}"
                    "&parent_wf__isnull=True")
        wf_pk = None
        start = time.time()
        while time.time() - start < timeout_s:
            try:
                pl = client.session.get(poll_url, verify=client.verify_ssl)
                members = (pl.json() or {}).get("hydra:member") or []
            except Exception:  # noqa: BLE001
                members = []
            if members and members[0].get("status") in terminal:
                wf_pk = (members[0].get("@id") or "").rstrip("/").rsplit("/", 1)[-1]
                break
            time.sleep(2)
        if not wf_pk:
            return _err("agent_timeout",
                        f"agent op did not complete within {timeout_s}s",
                        status="agent_timeout")

        # 5) Read the connector step result from the failed run.
        dr = client.session.get(
            client.base_url + f"/api/wf/api/workflows/{wf_pk}/?step_detail=true",
            verify=client.verify_ssl)
        detail = dr.json() if getattr(dr, "status_code", 500) == 200 else {}
        run_step = next((s for s in (detail.get("steps") or [])
                         if s.get("name") == "Run"), None)
        if run_step is None:
            return _err("agent_wrap_no_step",
                        "connector step result not found in failed run")
        step_res = run_step.get("result") or {}
        step_status = run_step.get("status")

        # 6) Disambiguate: Run finished + result.status Success ⇒ real success.
        #    Ignore the intentional Boom failure entirely.
        succeeded = (
            step_status in ("finished", "finished_with_error")
            and isinstance(step_res, dict)
            and (str(step_res.get("status", "")).lower() == "success"
                 or step_res.get("_status") is True)
        )
        if not succeeded:
            msg = ""
            if isinstance(step_res, dict):
                msg = (step_res.get("message") or step_res.get("Error message")
                       or json.dumps(step_res)[:600])
            _record_verification(connector, op, "tested_fail", str(msg)[:2000])
            return _err("execution_failed", str(msg) or "agent op failed",
                        status=str(step_status), _via_agent=True,
                        _agent_id=agent_id)

        data = step_res.get("data", step_res) if isinstance(step_res, dict) else step_res
        # Same no-op guard as the direct execute path -- an agent-routed
        # containment op reports its empty outcome buckets identically.
        if state_changing:
            empty = _acted_on_nothing(data)
            if empty is not None:
                msg = (f"{connector}.{op} returned success but acted on "
                       f"nothing: every result bucket is empty ({empty}). The "
                       f"action did NOT take effect -- do not report it as done.")
                _record_verification(connector, op, "tested_fail", msg[:2000])
                return _err("action_had_no_effect", msg,
                            suggestions=_NO_EFFECT_SUGGESTIONS,
                            data=data, _via_agent=True, _agent_id=agent_id)
        shape = _infer_shape(data)
        _store_observed_schema(connector, op, data)
        # Trace recorder (§2) -- full agent-routed output is the wiring source too.
        try:
            from fsr_playbooks.agent.skill_trace import (
                record_run_op as _record_skill_call,
            )
            _prefix = "data" if (isinstance(step_res, dict) and "data" in step_res) else ""
            _record_skill_call(connector, op, params, data,
                               step_name=step_name or None, ref_prefix=_prefix,
                               config=config_id or "", agent=agent_id or "")
        except Exception:
            pass
        note_config_used(connector, config_id)
        sample = data[0] if isinstance(data, list) and data else data
        top_keys = sorted(sample.keys()) if isinstance(sample, dict) else []
        summarized, truncated = (
            _summarize_op_output(connector, op, data)
            if summarize else (data, False))
        _record_verification(connector, op, "tested_pass",
                             "via agent force-fail playbook")
        out = {
            "ok": True,
            "data": summarized,
            "output_shape": shape,
            "output_top_keys": top_keys,
            "output_is_list": isinstance(data, list),
            "schema_cached": True,
            "_via_agent": True,
            "_agent_id": agent_id,
            "_cleanup": _diag,
        }
        if _pruned:
            out["ignored_params"] = _pruned
        if truncated:
            out["output_truncated"] = True
            out["note"] = ("Output summarized to keep context lean -- full shape "
                           "is in the reference store via get_op_schema.")
        return out
    finally:
        # Inline, ungated hard-purge of ONLY the UUIDs this wrap just created
        # (the scratch collection + its single workflow). Scope is limited to
        # locally-minted UUIDs -- no server-side discovery, no name matching --
        # so it's safe without the FSR_ALLOW_E2E gate the e2e harness uses.
        #
        # SINGLE-ROW deletes, not the bulk `/api/3/delete/{entity}` endpoint:
        # on-platform `client.session.delete` routes through crudhub
        # `make_request`, which does NOT forward a DELETE body, so the bulk
        # endpoint's `{"ids":[...]}` would arrive empty and delete nothing (this
        # silently leaked every scratch collection until 0.3.62). The single-row
        # CRUD endpoint needs no body. `$hardDelete=true` (WITH the `$`) skips
        # the recycle bin -- without `$` it soft-deletes and the uuid lingers;
        # `$showDeleted=true` also reaches a row already recycled by an older run.
        q = "?$hardDelete=true&$showDeleted=true"
        try:
            rw = client.session.delete(
                client.base_url + f"/api/3/workflows/{wf_uuid}{q}",
                verify=client.verify_ssl)
            _diag["wf"] = {"status": getattr(rw, "status_code", None),
                           "body": str(getattr(rw, "_data", ""))[:200]}
        except Exception as e:  # noqa: BLE001 -- best-effort cleanup
            _diag["wf"] = {"exc": repr(e)}
        try:
            rc = client.session.delete(
                client.base_url + f"/api/3/workflow_collections/{coll_uuid}{q}",
                verify=client.verify_ssl)
            _diag["coll"] = {"status": getattr(rc, "status_code", None),
                             "body": str(getattr(rc, "_data", ""))[:200]}
        except Exception as e:  # noqa: BLE001 -- best-effort cleanup
            _diag["coll"] = {"exc": repr(e)}


def _without_stack_trace(msg: Any) -> Any:
    """A connector error body minus its Python traceback. FortiSOAR returns
    `{"message": ..., "stack_trace": ...}`; live, the whole body reached the
    analyst's chat. The `message` says what went wrong; the trace is for logs."""
    if not isinstance(msg, str) or "stack_trace" not in msg:
        return msg
    try:
        body = json.loads(msg)
    except ValueError:
        return msg.split('"stack_trace"', 1)[0].rstrip(' ,{')
    if not isinstance(body, dict):
        return msg
    body.pop("stack_trace", None)
    if isinstance(body.get("message"), str) and body["message"].strip():
        return body["message"].strip()
    return json.dumps(body)


def _classify_execute_error(connector: str, op: str,
                            status: Any, msg: str) -> dict[str, Any]:
    """Shape an `/api/integration/execute/` failure into the right error code.

    A status-bearing HTTP error means the request REACHED the connector and it
    rejected the call -- that is NOT a transport/connectivity failure (the
    connector is up; its healthcheck passes). Mislabeling it `transport_failed`
    with "check connectivity" suggestions sent triage down a dead end on a
    perfectly healthy FortiSIEM (session yq8nhcix: the real error was "Invalid
    Incident Id" -- a wrong param, not a down connector). Classify by status and
    surface the connector's own message so the caller can self-repair.
    """
    msg = _without_stack_trace(msg)
    if isinstance(status, int) and 400 <= status < 500:
        return _err(
            "op_request_rejected",
            f"{connector}.{op} rejected the request (HTTP {status}): {msg}",
            suggestions=[
                "Re-check `params` against `get_op_schema` -- esp. that any ID "
                "is the value THIS connector expects (e.g. FortiSIEM's own "
                "incidentId, not the FortiSOAR record id).",
                "Fix the offending param and retry -- the connector is up; this "
                "is a bad-request, not a connectivity problem.",
            ],
            status=str(status),
        )
    if isinstance(status, int) and status >= 500:
        return _err(
            "upstream_error",
            f"{connector}.{op} failed upstream (HTTP {status}): {msg}",
            suggestions=[
                "The connector reached its backend but it errored -- inspect the "
                "message; often a malformed param or an unsupported query.",
                "Try a narrower/alternate op or simpler params; the connector "
                "itself is configured + healthy.",
            ],
            status=str(status),
        )
    # No HTTP response object → a genuine transport/connectivity failure.
    return _err(
        "transport_failed", msg,
        suggestions=[
            "Check FSR connectivity and `fsrpb health`",
            "Confirm the connector config is configured + active",
        ],
        status=str(status) if status is not None else "?",
    )


_NO_EFFECT_SUGGESTIONS = [
    "Check which param actually carries the targets for THIS branch -- "
    "`get_op_schema` lists a select param's children under its `onchange`, and "
    "they are NOT required-checked, so a wrong or blank one succeeds silently.",
    "Confirm the value you passed is non-empty: in a compiled step it is "
    "usually a Jinja ref, which renders empty when the upstream step returned "
    "no rows.",
]


def _acted_on_nothing(data: Any) -> str | None:
    """A short reason when a state-changing op reports success but its result
    says it touched nothing -- otherwise None.

    Containment/remediation ops report per-target OUTCOME BUCKETS: one list per
    thing that could happen, and every target lands in exactly one. FortiGate's
    `block_ip_new` returns::

        {"already_blocked": [], "newly_blocked": [], "error_with_block": [],
         "vdom_not_exist": []}

    All four empty means the target list it iterated was empty -- nothing was
    attempted, nothing errored, and the envelope still comes back
    `status: Success`. Live-verified on 8.0.0: calling that op with the Policy
    branch's `ip` param instead of the Quarantine branch's `ip_addresses` gives
    exactly that response and the appliance's ban list is unchanged, while the
    correct param returns `{"newly_blocked": ["<ip>"], ...}` and really blocks.

    The platform will not catch this for us: its required-field check reaches
    top-level params but NOT the conditional children under a param's
    `onchange` branch, so the one param naming the targets can be blank or
    missing and the call still succeeds. And in a compiled playbook the value is
    usually a Jinja ref -- an upstream enrichment step that returns no rows
    renders it empty, and the containment step then "succeeds" having blocked
    nobody.

    That is the P2 failure we most need to not have: gated correctly, approved
    by a human, reported as done, nothing contained. So a state-changing op
    whose entire result is empty buckets is reported as a FAILURE, not a
    success -- the agent must not be able to narrate a block that never
    happened.

    Deliberately narrow. Only a dict of 2+ keys whose values are ALL empty
    lists qualifies: that is the bucket-envelope signature. A bare `[]`, an
    empty dict, or a mixed-type payload is left alone -- plenty of ops
    legitimately return nothing, and this must never fire on a safe read.
    """
    if not isinstance(data, dict) or len(data) < 2:
        return None
    if not all(isinstance(v, list) for v in data.values()):
        return None
    if any(v for v in data.values()):
        return None
    return ", ".join(sorted(data))


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def run_op(
    connector: str,
    op: str,
    params: dict[str, Any] | None = None,
    config: str = "",
    confirm: bool = False,
    step_name: str = "",
    summarize: bool = True,
) -> dict[str, Any]:
    """Execute ONE connector operation live and return its real output -- the
    authoritative way to learn what a step actually produces when the static
    schema is missing or incomplete. Query/investigation/utility ops run
    automatically; remediation, containment, and management ops are
    destructive and return {requires_confirmation: true} unless you pass
    confirm=True. Pass confirm=True only when the analyst has approved the
    action -- in a triage turn, stage containment with emit_card(card_type='action')
    instead of executing it here. The observed output shape is cached, so
    get_op_schema returns it afterwards for free.

    This is the authoritative way to discover what a step produces when
    info.json has no output_schema or the static schema is incomplete.

    **Guardrails** -- operations are classified by their `category` field:
    - `query / investigation / utilities` → **safe**, runs automatically.
    - `remediation / containment / management` → **destructive**, requires
      `confirm=True`.  The tool returns `{requires_confirmation: true}` when
      confirm is omitted so the caller (agent or user) can decide explicitly.
    - Any other / unknown category → also requires `confirm=True`.

    Pass `confirm=True` only after the user has approved the action or you are
    certain it is a read-only probe with no side effects.

    On success:
    - Returns `{ok: true, data: <actual_output>, output_shape: <inferred_type_shape>}`
    - Stores the inferred shape in `output_schema_observed` so `get_op_schema`
      returns it on all future calls without re-running the operation.
    - Records a `live_op_exec / tested_pass` verification row.

    On failure:
    - Returns `{ok: false, status: <str>, message: <str>}` with the FSR error.
    - Records `live_op_exec / tested_fail` so the store tracks the attempt.

    `params` -- dict of input parameter values for the operation.
    `config` -- optional connector config name (leave empty for the default config).
    `confirm` -- set True to execute operations that are not auto-safe.
    `summarize` -- when True (default), large/list outputs are field-pruned,
        list-capped, and key-capped to keep agent context lean. Set False when
        the caller does its own bounded digest (e.g. the NOC FMG wrappers) and
        must see the raw rows -- the generic truncation drops dict keys past the
        first 40, which silently strips late-ordered fields like FMG `name`/`ip`.
    `step_name` -- optional short, descriptive Title-Case label for this step in a
        playbook compiled from the session (e.g. "Lookup IP Geolocation"). STRONGLY
        preferred for generic passthrough ops (`execute_api_request`,
        `generic_rest_api_call`, `make_rest_call`) whose op name titleizes to a
        meaningless "Execute Api Request"; describe what the call DOES instead.
        Leave empty for ops whose name already reads well. The recorder sanitizes
        it to the step-name charset and guarantees uniqueness, so collisions are
        de-duplicated automatically -- you don't need to number them.
    """
    sys.path.insert(0, str(REPO_ROOT / "tooling"))
    try:
        from probes._env import get_client, get_config
    except ImportError:
        return _err("probes_unavailable", "probes module not available")

    cfg = get_config()
    if not cfg.is_live():
        return no_fsr_partial("the connector op result", code="no_live_fsr",
                              message="FSR instance not configured")

    # Resolve connector version + op category from store
    with _db() as conn:
        conn.row_factory = sqlite3.Row
        crow = conn.execute(
            "SELECT version FROM connectors WHERE name=?", (connector,)
        ).fetchone()
        op_row = conn.execute(
            "SELECT category FROM operations WHERE connector_name=? AND op_name=?",
            (connector, op),
        ).fetchone()
        store_ops_count = conn.execute(
            "SELECT COUNT(*) FROM operations WHERE connector_name=?",
            (connector,),
        ).fetchone()[0]
        near = []
        if crow is None:
            near = [r[0] for r in conn.execute(
                "SELECT name FROM connectors WHERE name LIKE ? LIMIT 5",
                (f"%{connector}%",),
            ).fetchall()]
    if crow is None:
        # Before declaring it nonexistent, ask the box. A connector installed
        # after the last warmup is absent from the catalog but present on the
        # appliance, and "not found in store" then reads as "doesn't exist" --
        # sending the agent off to substitute some unrelated connector. See
        # _shared.stale_catalog_hint.
        stale = _shared.stale_catalog_hint(connector)
        if stale is not None:
            return _err(
                stale["code"], stale["message"],
                suggestions=stale["suggestions"],
                connector=connector,
            )
        return _err(
            "unknown_connector",
            f"connector '{connector}' not found in store",
            suggestions=_shared.unknown_connector_suggestions(connector, near),
            connector=connector,
        )
    version = crow["version"]

    # Reject a hallucinated/typo'd op BEFORE the risk gate, so a bad op name
    # surfaces as an actionable `unknown_operation` (with near-matches) the
    # agent can self-correct against -- rather than tripping the unknown-category
    # confirm prompt and then failing opaquely at execute on a phantom op.
    op_err = _shared._validate_op_exists(connector, op)
    if op_err is not None:
        return op_err

    # Validate the arguments against the op's parameter schema (required
    # fields, select-option membership, gross type errors) BEFORE we execute,
    # so a malformed call self-corrects up front instead of failing opaquely
    # at execute. No-op when the op has no params catalogued.
    _remap_note = None
    param_err = _shared._validate_op_params(connector, op, params)
    if param_err is not None:
        # Auto-recover the unambiguous single semantic-alias miss (ip→value,
        # host→hostName) instead of bouncing it back as bad_params -- but only if
        # the remapped params actually pass validation. Otherwise return the
        # (now actionable) error.
        remap = _shared._auto_remap_params(params, param_err.get("issues"))
        if remap and _shared._validate_op_params(
                connector, op, remap["params"]) is None:
            params = remap["params"]
            _remap_note = remap
        else:
            return param_err

    # Preflight: the connector must be configured + healthy on the live box.
    # A misconfigured/disconnected connector is a user-fixable problem, so we
    # surface it as a structured error instead of firing the op blind.
    client = get_client()
    preflight_err = _preflight_connector(client, connector, config)
    if preflight_err is not None:
        return preflight_err
    try:
        exec_config = (
            _resolve_config_id(_configured_rows(client), connector, config)
            or config
        )
    except Exception:  # noqa: BLE001
        exec_config = config

    # Live op + param fallback. The offline checks above can only catch a
    # phantom op / bad args when the connector's ops are catalogued. When the
    # store has NO ops for it (un-synced reference DB), validate BOTH the op
    # name and the argument names against the LIVE connector definition now
    # that preflight has confirmed it's configured -- so a hallucinated op or a
    # guessed param name is caught up front, before the confirm prompt and the
    # execute, instead of the agent discovering the real param names by trial
    # and error live. Shared with `emit_action_card` via validate_op_grounded
    # (pass our already-resolved client). Infra hiccups never block (fail open).
    if store_ops_count == 0:
        live_err = validate_op_grounded(connector, op, params=params,
                                        client=client)
        if live_err is not None:
            remap = _shared._auto_remap_params(params, live_err.get("issues"))
            if remap and validate_op_grounded(
                    connector, op, params=remap["params"], client=client) is None:
                params = remap["params"]
                _remap_note = remap
            else:
                return live_err

    category = op_row["category"] if op_row else None
    from .tools_discovery import _op_risk
    risk = _op_risk(op, category, params)
    if risk != "safe" and op_call_is_read_only_command(connector, op, params):
        # A command-exec op (ssh run_remote_command) is judged by the command
        # line it runs: a provable read is safe, anything else stays gated.
        risk = "safe"
    if risk != "safe" and not confirm:
        return {
            "ok": False,
            "code": "requires_confirmation",
            "requires_confirmation": True,
            "risk": risk,
            "category": category or "unknown",
            "connector": connector,
            "op": op,
            "message": (
                f"Operation '{op}' on '{connector}' has risk level '{risk}' "
                f"(category: {category!r}). Re-call with confirm=True after the "
                "user has approved, or confirm this is a safe read-only probe."
            ),
            "suggestions": [
                "If you're certain this is safe, retry with confirm=True",
                "Otherwise ask the user before mutating state on the live FSR",
            ],
        }

    # Agent-proxied configs: /api/integration/execute/ is fire-and-forget and
    # returns an empty in-progress stub (the op runs, but the result is
    # websocket-pushed, not inline). Detect PROACTIVELY -- before the execute --
    # and route through the force-fail playbook wrap, which runs the op exactly
    # once and recovers its real output. Never execute-then-detect: the raw
    # execute would fire the action a second time.
    try:
        agent_ids = _agent_config_ids(client)
    except Exception:  # noqa: BLE001 -- fail open to the normal execute path
        agent_ids = set()
    if exec_config and exec_config in agent_ids:
        agent_id = ""
        try:
            for row in _agent_configured_rows(client):
                if row.get("name") == connector and exec_config in _row_config_ids(row):
                    agent_id = row.get("_agent_id") or ""
                    break
        except Exception:  # noqa: BLE001
            agent_id = ""
        return _run_op_via_agent_playbook(
            connector, op, params or {}, exec_config, version, agent_id, client,
            step_name=step_name, summarize=summarize,
            state_changing=risk != "safe")

    body = {
        "connector": connector,
        "operation": op,
        "version": version,
        "config": exec_config,
        "params": params or {},
    }

    try:
        resp = client.post("/api/integration/execute/", body)
    except Exception as exc:  # noqa: BLE001
        r = getattr(exc, "response", None)
        status = getattr(r, "status_code", None)
        msg = (r.text if r is not None else str(exc))[:600]
        _record_verification(connector, op, "tested_fail", msg[:2000])
        return _classify_execute_error(connector, op, status, msg)

    if not isinstance(resp, dict):
        return _err(
            "bad_response_shape",
            f"unexpected response type: {type(resp).__name__}",
        )

    exec_status = resp.get("status", "")
    if exec_status not in ("Success", "success", "Completed", "completed", ""):
        msg = resp.get("message", "") or json.dumps(resp)[:600]
        _record_verification(connector, op, "tested_fail", msg[:2000])
        return _err(
            "execution_failed", msg,
            suggestions=[
                "Inspect `params` against `get_op_schema` required fields",
                "If auth/scope error, verify the connector config on FSR",
            ],
            status=exec_status,
        )

    data = resp.get("data", resp)

    # A state-changing op that reports success while its result says it touched
    # nothing is a failure. Checked BEFORE the schema store and the skill trace
    # so a no-op call is neither cached as this op's output shape nor compiled
    # into a playbook with the params that produced it.
    if risk != "safe":
        empty = _acted_on_nothing(data)
        if empty is not None:
            msg = (f"{connector}.{op} returned success but acted on nothing: "
                   f"every result bucket is empty ({empty}). The action did "
                   f"NOT take effect -- do not report it as done.")
            _record_verification(connector, op, "tested_fail", msg[:2000])
            return _err(
                "action_had_no_effect", msg,
                suggestions=_NO_EFFECT_SUGGESTIONS,
                status=exec_status or "Success",
                data=data,
            )

    shape = _infer_shape(data)
    # Store the FULL observed schema (accuracy matters for authoring), then
    # return a SUMMARIZED payload to the agent. Enrichment ops (VirusTotal,
    # Shodan, AbuseIPDB, …) can return huge blobs (per-engine analysis,
    # whois, certs) that would flood the LLM context with noise -- we prune to
    # the fields that actually drive a verdict, and generically cap anything
    # still oversized. The widget's ioc_card reads this same summarized shape.
    _store_observed_schema(connector, op, data)
    # Record the typed action trace (SKILL_BASED_PLAYBOOK_PLAN §2): the FULL
    # output `data` -- not the summarized payload below -- is the wiring source
    # for the session→YAML compile. No-op unless a session wrapper installed an
    # active trace, so studio/tests stay on raw run_op untouched.
    try:
        from fsr_playbooks.agent.skill_trace import record_run_op as _record_skill_call
        _prefix = "data" if (isinstance(resp, dict) and "data" in resp) else ""
        _record_skill_call(connector, op, params, data,
                           step_name=step_name or None, ref_prefix=_prefix,
                           config=exec_config or "")
    except Exception:
        pass  # recorder is best-effort; never break a live op over it
    note_config_used(connector, exec_config)
    # top_keys reflect the FULL shape so authoring references stay accurate.
    sample = data[0] if isinstance(data, list) and data else data
    top_keys = sorted(sample.keys()) if isinstance(sample, dict) else []
    summarized, truncated = (
        _summarize_op_output(connector, op, data)
        if summarize else (data, False))
    out = {
        "ok": True,
        "data": summarized,
        "output_shape": shape,
        "output_top_keys": top_keys,
        "output_is_list": isinstance(data, list),
        "schema_cached": True,
    }
    from ._citation_validator import payload_is_empty
    if payload_is_empty(data):
        # A search that ran and matched nothing is one source holding nothing for
        # this key. Typed (`empty`), so the evidence ledger counts it thin and
        # the model is not left to read "no rows" as "this key is clean".
        out["empty"] = True
        out["empty_note"] = empty_result_note(connector)
    if truncated:
        out["output_truncated"] = True
        out["note"] = ("Output summarized to keep context lean -- full shape is "
                       "in the reference store via get_op_schema.")
    if _remap_note:
        # Tell the agent the correct name so its NEXT call uses it directly.
        out["_param_autocorrected"] = (
            f"param {_remap_note['from']!r} was not valid for {connector}/{op}; "
            f"auto-mapped its value to the required param "
            f"{_remap_note['to']!r}. Use {_remap_note['to']!r} next time.")
    return out


def empty_result_note(connector: str) -> str:
    """What the model is told when a search ran and matched nothing. A record
    that is there may be worded differently from the question, so a word search
    that came back empty is retried before the source is called empty."""
    return (
        f"{connector} returned no rows for this query. That is this source "
        "holding nothing for this key, not proof the key is clean: other "
        "configured sources that hold activity or history can take the "
        "same key, and a different operation or field of this source may "
        "still hold it. If the query matched on words, the record may word "
        "the same thing differently: retry with other words for it, and in "
        "the long description as well as the title, before saying it is absent.")


def _record_verification(connector: str, op: str, status: str, notes: str) -> None:
    import datetime

    from .._db import writable_reference_db
    target = writable_reference_db()
    if target is None:
        return  # packaged catalog: enrichment is skipped, never written to
    ts = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None).isoformat()
    with sqlite3.connect(str(target)) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO verifications (kind, key, method, status, ts, notes)
               VALUES ('operation', ?, 'live_op_exec', ?, ?, ?)""",
            (f"{connector}:{op}", status, ts, notes),
        )



def _fetch_live_collection(client, coll_uuid: str) -> dict[str, Any] | None:
    """The appliance's current copy of this collection, as a `{"data":[...]}`
    envelope -- or None when it does not exist yet (a create).

    `$relationships=true` is required: without it the workflows/steps/routes
    come back as bare IRIs and the pre-write diff would see an empty playbook
    on the live side and wave every deletion through.

    Any *error* other than a clean 404 returns the sentinel `{}`, which
    `check_prewrite` treats as an unusable comparison and refuses on. A failed
    read must never be mistaken for "there was nothing there".
    """
    url = (f"/api/3/workflow_collections/{coll_uuid}"
           "?$relationships=true&$versions=true")
    try:
        payload = client.get(url)
    except Exception as e:  # noqa: BLE001
        r = getattr(e, "response", None)
        if getattr(r, "status_code", None) == 404:
            return None  # genuinely new -- nothing to overwrite
        return {}  # unknown failure: fail closed, do not assume "empty"
    if not isinstance(payload, dict) or not payload.get("uuid"):
        return {}
    # Validate the wire shape HERE, at the seam, rather than letting untyped
    # dicts run inward and surface as a `TypeError` from whichever consumer
    # indexed them first (that is exactly how 61a18c1 hid). `WireShapeError`
    # names the field and the shape it saw; the caller's fail-closed message
    # quotes it, so an unreadable pull reads as an unreadable pull.
    from fsr_playbooks.compiler.wire import normalize_live_collection
    return normalize_live_collection({"data": [payload]})


@mcp.tool()
def push_playbook(yaml_text: str,
                  acknowledged_drops: list[str] | None = None,
                  disable_checks: list[str] | None = None) -> dict[str, Any]:
    """Write a playbook directly to the live FortiSOAR instance, immediately
    and without asking. Prefer emit_card(card_type='playbook_offer') for anything an analyst
    is meant to review: that gives them a one-click card and a restore
    point, and is the correct terminal action of a build turn. Reach for
    push_playbook only when explicitly told to push or deploy right now.
    Idempotent (PUT, POST on 404, purge+POST on 409); run validate_yaml
    clean first.

    Idempotent: PUT first, POST on 404, hard-purge + POST on 409 (matches
    `fsrpb push --mode replace`). Use after `validate_yaml` returns clean.

    This push REPLACES the live playbook, so before writing it diffs what you
    are about to save against what is on the appliance and REFUSES if a step,
    route, argument or declared parameter that exists live is missing from
    yours. If you get `ok: false, code: "would_drop_fields"`, the usual cause
    is that you rewrote the playbook from memory instead of editing the real
    one: re-read it (analyze_playbook) and re-apply your change on top.

    Args:
        yaml_text: the full playbook YAML to write.
        acknowledged_drops: only when a deletion IS what was asked for -- name
            what you meant to remove. A bare step name ("Dead End") is enough;
            the exact paths from the refusal's `dropped` list also work. Routes
            that only disappeared BECAUSE a step did are covered by naming that
            step -- you never have to acknowledge those separately. Never pass
            something you did not intend to delete; that disables the only
            protection on this path.
        disable_checks: only to skip a verify check on purpose. Same vocabulary
            as verify_playbook: a check GROUP (jinja, shape, type, record, op,
            connector, graph, vars, value, structure) or a diagnostic `code`.
            Suppressed findings are reported, never silently dropped.

    The push first runs verify_playbook; any blocking finding (its
    `required_fixes`) refuses the write with `code: "verify_blocked"`.

    Returns:
        {ok: true, collection_uuid, collection_name, workflows: [{name, uuid}],
         action: "put"|"post"|"purge_post"} on success.
        {ok: false, errors: [...]} on compile failure.
        {ok: false, code: "verify_blocked", required_fixes, warnings, error}
         when verify_playbook reports a blocking finding.
        {ok: false, code: "would_drop_fields", dropped: [...], error: str}
         when the write would delete live data. Re-send the exact `dropped`
         paths as `acknowledged_drops` if the deletion is intended.
        {ok: false, code: "live_unreadable", dropped: [], error: str} when the
         appliance's current state could not be established. NOT the same as
         "nothing would be dropped": do NOT retry with acknowledged_drops --
         no acknowledgement can clear it. Re-read the live playbook first.
        {ok: false, error: str} on push failure.
    """
    sys.path.insert(0, str(REPO_ROOT / "tooling"))
    try:
        from e2e.runner import _push, _PushError
        from probes._env import get_client, get_config

        from fsr_playbooks.compiler import compile_yaml as _compile
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"import failed: {e!r}"}
    if not get_config().is_live():
        return no_fsr_partial("the pushed playbook", error="FSR instance not configured")
    result = _compile(yaml_text, _shared.DB_PATH)
    if not result.ok:
        return {"ok": False, "errors": [
            {"code": e.code.value, "path": e.path, "message": e.message,
             "suggestion": e.suggestion or ""}
            for e in result.errors
        ]}
    coll = result.compiled_json()["data"][0]

    # #222: the push runs the same whole-playbook gate as verify_playbook.
    # Compile only refuses the errors it owns; record fields, op params,
    # connector refs, graph and shape checks are verify-only, and a playbook
    # verify flags must not reach the appliance. Same `disable_checks`
    # convention as verify_playbook: a flagged check can be skipped by name,
    # and the suppressed findings stay in the answer.
    from .tools_verify import verify_playbook
    gate = verify_playbook(yaml_text, playbook=coll.get("name"),
                           disable_checks=disable_checks)
    if not gate["ready_to_push"]:
        codes = sorted({f.get("code", "?") for f in gate["required_fixes"]})
        return {"ok": False, "code": "verify_blocked",
                "required_fixes": gate["required_fixes"],
                "warnings": gate["warnings"],
                "suppressed_count": gate["suppressed_count"],
                "error": (f"verify refused the push: {len(gate['required_fixes'])} "
                          f"blocking finding(s) ({', '.join(codes)}). Fix them and "
                          "push again; to skip a check on purpose, pass "
                          "`disable_checks` with its group or code.")}
    client = get_client()

    # HARDEN-1: refuse a save that silently deletes live data. This is the
    # only point where both documents exist, so it is the only place the
    # check can be made -- the compiler cannot know what it is overwriting.
    from pydantic import ValidationError

    from fsr_playbooks.compiler.prewrite import check_prewrite
    from fsr_playbooks.compiler.wire import WireShapeError
    try:
        live = _fetch_live_collection(client, coll["uuid"])
    except (WireShapeError, ValidationError) as e:
        # Fail closed like the gate itself, but NAME the defect. Folding this
        # into the generic "could not run" refusal would recreate the failure
        # mode this whole layer exists to remove: a guard whose output looks
        # correct while a shape bug hides inside it.
        return {"ok": False, "code": "live_shape_unreadable",
                "error": (f"the appliance's copy of this playbook did not match "
                          f"a shape we can diff against: {e}")}
    verdict = check_prewrite(live, result.compiled_json(), acknowledged_drops)
    if not verdict.ok:
        # Propagate the verdict's OWN class. Hardcoding "would_drop_fields"
        # here reported an unreadable live pull -- which carries an empty
        # `dropped` -- as a field-loss refusal, so a caller following the
        # documented remedy retried with an empty acknowledgement against a
        # guard that can never accept one.
        return {"ok": False, "code": verdict.code or "would_drop_fields",
                "dropped": verdict.dropped, "error": verdict.message}

    import tempfile
    with tempfile.TemporaryDirectory() as td:
        try:
            _push(client, coll, Path(td))
        except _PushError as e:
            return {"ok": False, "error": str(e)}
    out = {
        "ok": True,
        "collection_uuid": coll["uuid"],
        "collection_name": coll["name"],
        "workflows": [{"name": w.get("name"), "uuid": w.get("uuid")}
                      for w in coll.get("workflows", [])],
    }
    # Advisory findings the gate let through (e.g. the catalog-not-warmed notice)
    # are reported on a successful write too, not only on a refusal.
    if gate["warnings"]:
        out["warnings"] = gate["warnings"]
    return out

def run_playbook_dev(playbook: str,
                     input: dict[str, Any] | None = None,
                     collection: str | None = None,
                     record: str | None = None,
                     follow: bool = True,
                     timeout_s: int = 180,
                     use_mock_output: bool = False) -> dict[str, Any]:
    """Developer helper: run a deployed playbook through the repo's dev tooling
    (`tooling/` cli + probes .env client), and (optionally) poll until terminal.

    Not an agent tool. The agent's `run_playbook` is
    `tools_playbook_run.run_playbook` (pyfsr typed trigger, approval-carded).
    This keeps the extras dev scripts use: `Collection:Name` / `collection`
    disambiguation, `use_mock_output`, and the `<module>:<uuid>` record form.

    Args:
        playbook: workflow name OR uuid OR `Collection:Name` shorthand
        input: trigger params; FSR maps these to `vars.input.params.<k>`
        collection: collection name to disambiguate duplicate workflow names
        record: "<module>:<uuid>" for record-context (cybersponse.action)
            triggers; omit for /notrigger style (designer Run button)
        follow: if True, poll until terminal status (default 180s timeout)
        timeout_s: poll timeout when follow=True
        use_mock_output: honor each step's `arguments.mock_result` instead
            of running live (good for dry-running without external API calls)

    Returns:
        {ok, status, task_id, wf_uuid, wf_pk, error_message?, failed_steps?}.
        `ok` is True only when status == "finished"; "finished_with_error"
        and "failed" return ok=False with diagnostics.
    """
    sys.path.insert(0, str(REPO_ROOT / "tooling"))
    try:
        from cli import _resolve_workflow_ident
        from e2e.runner import _fetch_trigger_route_uuid
        from probes._env import get_client, get_config
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"import failed: {e!r}"}
    if not get_config().is_live():
        return no_fsr_partial("the playbook run", error="FSR instance not configured")
    client = get_client()
    wf_uuid = _resolve_workflow_ident(client, playbook, collection)
    if not wf_uuid:
        return {"ok": False, "error": f"no playbook matching {playbook!r}"}

    if record:
        if ":" not in record:
            return {"ok": False, "error": "record must be '<module>:<uuid>'"}
        module, rec_uuid = record.split(":", 1)
        route_uuid = _fetch_trigger_route_uuid(client, wf_uuid)
        if not route_uuid:
            return {"ok": False, "error": (
                "no trigger.route on workflow -- playbook is not a "
                "record-action style trigger; omit `record`"
            )}
        path = f"/api/triggers/1/action/{route_uuid}"
        body = {"singleRecordExecution": True, "__resource": module,
                "__uuid": wf_uuid,
                "records": [f"/api/3/{module}/{rec_uuid}"]}
    else:
        path = f"/api/triggers/1/notrigger/{wf_uuid}"
        body = {"input": {}, "request": {"data": input or {}},
                "useMockOutput": bool(use_mock_output), "globalMock": False}

    try:
        r = client.session.post(client.base_url + path, json=body,
                                verify=client.verify_ssl)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"trigger failed: {e!r}"}
    if r.status_code >= 400:
        return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:300]}"}
    try:
        resp = r.json()
    except Exception:  # noqa: BLE001
        resp = {}
    task_id = resp.get("task_id") if isinstance(resp, dict) else None
    # The record-action route (/api/triggers/1/action/...) returns the plural
    # `task_ids` list, not `task_id` -- without this a cybersponse.action run
    # always reports "triggered" and never follows to terminal.
    if not task_id and isinstance(resp, dict):
        tids = resp.get("task_ids")
        if isinstance(tids, list) and tids:
            task_id = tids[0]
    if not follow or not task_id:
        return {"ok": True, "status": "triggered", "task_id": task_id,
                "wf_uuid": wf_uuid}

    import time
    terminal = {"finished", "failed", "terminated", "skipped",
                "finished_with_error", "rejected"}
    poll_url = (client.base_url + "/api/wf/api/workflows/?format=json"
                f"&limit=1&ordering=-modified&task_id={task_id}"
                "&parent_wf__isnull=True")
    start = time.time()
    while time.time() - start < timeout_s:
        try:
            pr = client.session.get(poll_url, verify=client.verify_ssl)
            members = (pr.json() or {}).get("hydra:member") or []
        except Exception:  # noqa: BLE001
            members = []
        if members:
            rec = members[0]
            status = rec.get("status", "unknown")
            if status in terminal:
                wf_pk = (rec.get("@id") or "").rstrip("/").rsplit("/", 1)[-1]
                ok = status == "finished"
                out: dict[str, Any] = {"ok": ok, "status": status,
                                       "task_id": task_id, "wf_uuid": wf_uuid,
                                       "wf_pk": wf_pk}
                if not ok:
                    # Pull the full record for step-level diagnostics.
                    # `step_detail=true` is LOAD-BEARING, not a nicety: without
                    # it the record carries no `steps` and an empty `result`,
                    # so a genuinely failed run reports `error_message: None`
                    # with `failed_steps: []` -- which reads as "no step
                    # failed" and cost a full misdiagnosis. The explanation was
                    # one query param away the whole time.
                    iri = (rec.get("@id") or "").rstrip("/")
                    try:
                        fr = client.session.get(
                            client.base_url + "/api" + iri
                            + "/?format=json&step_detail=true",
                            verify=client.verify_ssl)
                        full = fr.json() if fr.status_code == 200 else rec
                    except Exception:  # noqa: BLE001
                        full = rec
                    top = full.get("result") or {}
                    out["error_message"] = (
                        (top.get("Error message") if isinstance(top, dict) else None)
                        or full.get("errorMessage") or full.get("error"))
                    failed = []
                    for s in full.get("steps") or []:
                        if s.get("status") in ("failed", "finished_with_error",
                                               "terminated"):
                            res = s.get("result") or {}
                            failed.append({
                                "name": s.get("name"),
                                "status": s.get("status"),
                                "error": (res.get("Error message")
                                          or res.get("error")
                                          or res.get("message")
                                          or json.dumps(res)[:300]
                                          if isinstance(res, dict) else str(res)),
                            })
                    out["failed_steps"] = failed
                    # Last resort: a run can still die with nothing on the
                    # record we recognize -- notably a playbook that declares
                    # `parameters:` triggered with NO inputs, which dies at the
                    # start step and looks byte-identical to a product fault.
                    # Never hand back `failed` with no reason at all.
                    if not out.get("error_message") and not failed:
                        try:
                            rf = client.playbooks.why_failed(
                                playbook_uuid=wf_uuid)
                        except Exception:  # noqa: BLE001 -- enrichment only
                            rf = None
                        if rf is not None:
                            if getattr(rf, "error_message", None):
                                out["error_message"] = rf.error_message
                            if getattr(rf, "failing_step", None):
                                out["failed_steps"] = [
                                    {"name": rf.failing_step,
                                     "status": status,
                                     "error": rf.error_message}]
                    if not out.get("error_message") and not out["failed_steps"]:
                        out["error_message"] = (
                            f"run ended {status} but the run record carried no "
                            "failing step or message. Most often the playbook "
                            "declares `parameters:` and was triggered with no "
                            "`input` -- it dies at the start step. Check the "
                            "declared inputs, then re-read the run with "
                            "why_did_playbook_fail.")

                return out
        time.sleep(2)
    return {"ok": False, "status": "timeout", "task_id": task_id,
            "wf_uuid": wf_uuid,
            "error_message": f"timeout after {timeout_s}s"}

@mcp.tool()
def dry_run_playbook(yaml_text: str, playbook: str,
                     input: dict[str, Any] | None = None,
                     timeout_s: int = 180,
                     cleanup: bool = True,
                     use_mock_output: bool = False) -> dict[str, Any]:
    """Compile + push + run + auto-clean a playbook end-to-end on the live
    instance, to prove it actually executes. This DOES touch the live
    instance and DOES run the steps' real side effects, so do not use it to
    test containment or remediation. For a safe pre-push walkthrough that
    renders every step without executing anything destructive, use
    step_through_playbook instead. Cleans up the collection afterwards
    unless cleanup=False.

    Args:
        yaml_text: full YAML source.
        playbook: workflow name to trigger after push (one playbook in the
            collection -- the agent picks which one).
        input: trigger params (mapped to `vars.input.params.<k>`).
        timeout_s: poll timeout (default 180s).
        cleanup: hard-purge the collection after the run (default True).
            Set False to keep the collection on the instance for inspection.
        use_mock_output: run with each step's `arguments.mock_result` instead
            of live external calls. NOTE this is a *substitution*, not a kill
            switch: a step carrying no `mock_result` has nothing to substitute
            and runs LIVE. Containment steps are therefore checked, and a
            mocked run refuses to start if any of them is unmocked.

    Returns:
        {ok, status, task_id, wf_pk, collection_uuid, error_message?,
         failed_steps?, cleaned_up: bool}.
    """
    # Fail closed BEFORE pushing: a safety property that depends on a comment
    # is not a safety property. A "dry run" of a playbook whose containment
    # step carries no `mock_result` really contains, on a real firewall.
    if use_mock_output:
        try:
            from fsr_playbooks.compiler.skill_compiler import (
                unmocked_containment_steps as _unmocked,
            )

            from ._shared import load_yaml_text as _load
            doc = _load(yaml_text)[0] or {}
            bad = _unmocked(doc) if isinstance(doc, dict) else []
        except Exception:  # noqa: BLE001 -- never fail the tool on the check
            bad = []
        if bad:
            return {
                "ok": False, "stage": "precheck",
                "error_code": "unmocked_containment",
                "error": (
                    "refusing to 'dry run': "
                    + ", ".join(repr(n) for n in bad)
                    + " is a state-changing containment step with no "
                    "`arguments.mock_result`, so useMockOutput would NOT stop "
                    "it -- it would execute for real."),
                "unmocked_containment_steps": bad,
                "suggestions": [
                    "give each listed step a `mock_result` (a JSON string of a "
                    "representative response) and re-run",
                    "use step_through_playbook for a walkthrough that executes "
                    "nothing",
                ],
            }
    push = push_playbook(yaml_text)
    if not push.get("ok"):
        return {"ok": False, "stage": "push", **push}
    run = run_playbook_dev(playbook, input=input,
                           collection=push.get("collection_name"),
                           follow=True, timeout_s=timeout_s,
                           use_mock_output=use_mock_output)
    coll_uuid = push["collection_uuid"]
    cleaned = False
    if cleanup:
        try:
            from e2e.runner import _hard_purge
            from probes._env import get_client
            client = get_client()
            # Re-fetch the workflow uuids in case the push reshaped them.
            sys.path.insert(0, str(REPO_ROOT / "tooling"))
            _hard_purge(client, coll_uuid,
                        {"workflows": [{"uuid": w["uuid"]}
                                       for w in push.get("workflows", [])]})
            cleaned = True
        except Exception:  # noqa: BLE001
            cleaned = False
    return {**run, "stage": "run", "collection_uuid": coll_uuid,
            "cleaned_up": cleaned}

@mcp.tool()
def healthcheck_connector(name: str, version: str | None = None,
                          config: str | None = None) -> dict[str, Any]:
    """Live-check whether ONE connector configuration is reachable right now,
    after list_configured_connectors has told you it is configured. Use it
    to confirm the upstream vendor is actually up before recommending an op.
    Returns status Available (green) or Disconnected (configured, but the
    upstream is down); a 404 means no configuration exists on this instance
    at all.

    Use after `list_configured_connectors` to confirm the upstream service
    is actually up before recommending an op to the user.

    Args:
        name: connector name
        version: optional -- when omitted, the first configured version is used
        config: optional config UUID -- required when the connector has more
            than one configuration and you want a specific one

    Returns:
        {status, message, name, version, config_id}
        status="Available" → green; "Disconnected" → connector configured but
        upstream is down; HTTP 404 → no configuration on this instance.
    """
    try:
        from probes._env import get_client, get_config
    except Exception as e:  # noqa: BLE001
        return {"error": f"could not import _env: {e!r}"}
    cfg = get_config()
    if not cfg.is_live():
        return no_fsr_partial("the connector health check",
                              error="FSR instance not configured (FSR_BASE_URL / FSR_API_KEY missing in .env)")
    client = get_client()
    if version is None:
        try:
            r = client.session.post(
                client.base_url
                + "/api/integration/connector_details/?format=json&configured=true&exclude=operation&active=true",
                json={}, verify=client.verify_ssl,
            )
            rows = (r.json().get("data") or []) if r.status_code == 200 else []
        except Exception as e:  # noqa: BLE001
            return {"error": f"version lookup failed: {e!r}"}
        cands = [x for x in rows if x.get("name") == name]
        if not cands:
            return {"error": f"no configured connector named {name!r}; pass version explicitly"}
        version = cands[0].get("version")
    url = f"/api/integration/connectors/healthcheck/{name}/{version}/"
    if config:
        url += f"?config={config}"
    try:
        r = client.session.get(client.base_url + url, verify=client.verify_ssl)
    except Exception as e:  # noqa: BLE001
        return {"error": f"healthcheck request failed: {e!r}"}
    if r.status_code == 404:
        return {"name": name, "version": version, "status": "no-config",
                "http_status": 404, "message": "no configuration on this instance"}
    try:
        return r.json()
    except Exception:  # noqa: BLE001
        return {"name": name, "version": version, "http_status": r.status_code,
                "raw": r.text[:500]}


@mcp.tool()
def connector_health(name: str, version: str | None = None,
                     config: str | None = None) -> dict[str, Any]:
    """ONE connector health tool -- is it installed on this instance AND is
    its upstream reachable right now? Answers both questions in one call.

    Use it before authoring a step against a connector (a recipe that ships
    compile-clean still fails at runtime on a missing connector) and before
    recommending an op (configured but Disconnected means the vendor is
    down). For authoring, installed + configured is the bar: a Disconnected
    connector still gets the step the analyst asked for, with a note that
    its connection needs fixing before the playbook runs. Not-installed returns close-match names from the instance's real
    catalog; installed proceeds to a live reachability probe whose status is
    Available (green), Disconnected (configured, upstream down), or
    no-config (installed but never configured).

    Args:
        name: connector name (e.g. fortinet-fortigate).
        version: optional -- defaults to the first configured version.
        config: optional config UUID when more than one configuration exists.
    """
    from . import (  # noqa: PLC0415 - late import avoids a registration cycle
        healthcheck_connector,
        precheck_connector_installed,
    )
    inst = precheck_connector_installed(name, version)
    if inst.get("ok") is False:
        # Not installed / unreachable box: reachability is moot; surface the
        # close-match suggestions so the model can self-correct the name.
        return {**inst, "name": name, "stage": "installed"}
    health = healthcheck_connector(name, version=version, config=config)
    if isinstance(health, dict):
        return {**health, "name": name, "installed": True, "stage": "health"}
    return {"name": name, "installed": True, "stage": "health", "raw": health}


def _fetch_runs_both(client, *, limit: int, extra_qs: str = "") -> list[dict[str, Any]]:
    """Fetch from /workflows/ AND /historical-workflows/, merge by modified desc.

    FSR purges live workflow logs to the historical table every ~30-60 min for
    performance, so any triage tool that only hits /workflows/ goes blind to
    older failures. Historical also returns richer fields (`result`, `steps`,
    `env`) inline. Dedup by `@id` in case a run is in both during the move.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in ("/api/wf/api/workflows/", "/api/wf/api/historical-workflows/"):
        url = (client.base_url + path
               + f"?format=json&limit={limit}&ordering=-modified"
               + f"&parent_wf__isnull=True{extra_qs}")
        try:
            r = client.session.get(url, verify=client.verify_ssl)
        except Exception:  # noqa: BLE001
            continue
        if r.status_code != 200:
            continue
        for m in (r.json().get("hydra:member") or []):
            iri = m.get("@id") or ""
            if iri and iri in seen:
                continue
            seen.add(iri)
            m["_source"] = "historical" if "historical" in path else "live"
            out.append(m)
    out.sort(key=lambda m: m.get("modified") or "", reverse=True)
    return out


def _shape_run(m: dict) -> dict:
    res = m.get("result") if isinstance(m.get("result"), dict) else {}
    err = ((res.get("Error message") or res.get("error")
            or res.get("message")) if isinstance(res, dict) else None)
    pk_url = m.get("@id") or ""
    pk = pk_url.rstrip("/").rsplit("/", 1)[-1] if pk_url else None
    return {
        "task_id": m.get("task_id"),
        "name": m.get("name"),
        "status": m.get("status"),
        "error_message": err,
        "modified": m.get("modified"),
        "uuid": m.get("uuid"),
        "pk": pk,
        "source": m.get("_source"),  # "live" or "historical"
    }


# ---------------------------------------------------------------------------
# E2: Playbook test harness -- run_and_wait + execution_context in one call
# ---------------------------------------------------------------------------

@mcp.tool()
def run_playbook_test(
    playbook: str,
    collection: str | None = None,
    record: str | None = None,
    input: dict[str, Any] | None = None,
    timeout_s: int = 120,
    audit_window_s: int = 60,
) -> dict[str, Any]:
    """Trigger a deployed playbook, wait for completion, and return a full
    diagnostic package: per-step status with timing, failure details, and
    audit-log context showing what else changed on the record during the run.

    This is the one-call test harness for AI-driven playbook development.
    After compiling and deploying a playbook, call this to run it and get
    everything needed to debug in a single response.

    Args:
        playbook: workflow name OR uuid OR ``Collection:Name`` shorthand
        collection: collection name to disambiguate duplicate workflow names
        record: ``"<module>:<uuid>"`` for record-action triggers; omit for
            manual-trigger (designer Run button) style
        input: trigger params (mapped to ``vars.input.params.<k>``)
        timeout_s: max seconds to wait for terminal status (default 120)
        audit_window_s: seconds of buffer around the run window for
            concurrent-change detection (default 60)

    Returns:
        ``{ok, status, task_id, wf_pk, steps: [{name, status, duration_ms, is_slow}],
        failure: {failing_step, error_message} | null,
        audit_context: {concurrent_changes, other_playbooks, summary},
        slow_steps: [...]}``

        ``ok`` is True only when status == "finished". On failure, ``failure``
        carries the first failing step + error. ``audit_context`` shows what
        other playbooks or manual actions changed the same record during the
        run -- key for debugging race conditions and unexpected state.
    """
    sys.path.insert(0, str(REPO_ROOT / "tooling"))
    try:
        from probes._env import get_client, get_config
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"import failed: {e!r}"}
    if not get_config().is_live():
        return no_fsr_partial("the playbook test run", error="FSR instance not configured")
    client = get_client()

    # Resolve the playbook
    try:
        pb = client.playbooks.resolve(playbook, collection=collection)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"resolve failed: {e!r}"}
    if not pb:
        return {"ok": False, "error": f"no playbook matching {playbook!r}"}

    # Trigger + wait using pyfsr's run_and_wait
    try:
        if record:
            if ":" not in record:
                return {"ok": False, "error": "record must be '<module>:<uuid>'"}
            module, rec_uuid = record.split(":", 1)
            result = client.playbooks.run_and_wait(
                pb["name"],
                collection=collection,
                record_uuid=rec_uuid,
                module=module,
                timeout=timeout_s,
            )
        else:
            result = client.playbooks.run_and_wait(
                pb["name"],
                collection=collection,
                inputs=input or {},
                timeout=timeout_s,
            )
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"run failed: {e!r}"}

    # Build the step summaries with timing
    steps = []
    for s in result.steps:
        steps.append({
            "name": s.name or "(unnamed)",
            "status": s.status,
            "duration_ms": s.duration_ms,
            "is_slow": s.is_slow,
        })

    # Build failure details
    failure = None
    if result.failure:
        failure = {
            "failing_step": result.failure.failing_step,
            "error_message": result.failure.error_message,
        }

    # Get audit context if we have a run pk
    audit_ctx = None
    if result.pk:
        try:
            ctx = client.audit.execution_context(
                result.pk, window_seconds=audit_window_s
            )
            audit_ctx = {
                "concurrent_changes": len(ctx.concurrent_changes),
                "other_playbooks": ctx.other_playbooks,
                "summary": ctx.summary(),
            }
        except Exception:  # noqa: BLE001 -- audit is enrichment
            pass

    return {
        "ok": result.succeeded,
        "status": result.status,
        "task_id": result.task_id,
        "wf_pk": result.pk,
        "steps": steps,
        "slow_steps": [s["name"] for s in steps if s["is_slow"]],
        "failure": failure,
        "audit_context": audit_ctx,
    }

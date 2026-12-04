"""MCP tool: the live state of a FortiGate -- VPN tunnels and interfaces.

A NOC alert about a tunnel flap or a link going down was answered from the
alert's own text and from logs: nothing read what the firewall says NOW, so a
verdict could not cite the tunnel's state. `fgt_state` reads it, in one call.

Read-only by construction: it issues only `GET` requests, against a fixed list
of FortiOS monitor / configuration-read paths, each run through the
`fortigatev2` connector's generic REST operation (`execute_api_request`) by the
platform. Only a connector operation receives its configuration decrypted, so
the tool never handles the API token or the firewall's address, and neither is
ever returned, logged or echoed.
"""
from __future__ import annotations

import datetime as _dt
import time as _time
from typing import Any

from fsr_playbooks.llm.tool_result import source_gap_partial, tool_err
from fsr_playbooks.mcp_server import _shared
from fsr_playbooks.mcp_server._shared import mcp

#: The connector that reaches the firewall.
_FGT_CONNECTOR = "fortigatev2"
#: Its generic FortiOS REST operation (the connector holds the decrypted
#: API key; a platform API read of the configuration only sees ciphertext).
_FGT_OP = "execute_api_request"
#: Every path this tool may read. A GET to anything else is refused.
_PATHS = {
    "status": "/api/v2/monitor/system/status",
    "tunnels": "/api/v2/monitor/vpn/ipsec",
    "defined_tunnels": "/api/v2/cmdb/vpn.ipsec/phase1-interface",
    "interfaces": "/api/v2/monitor/system/interface",
}
_STALE_RETRY_S = 4
_MAX_ROWS = 100


class _GateError(Exception):
    """A failed read, shaped like a failed `run_op` so the shared gap helper
    can turn it into a partial result the agent can reason about."""

    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status

    def as_result(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "code": self.code,
                               "message": self.message}
        if self.status is not None:
            out["status"] = self.status
        return out


# ---------------------------------------------------------------------------
# Which firewall: a fortigatev2 connector configuration
# ---------------------------------------------------------------------------
def _configuration(client: Any, name: str) -> dict[str, Any]:
    """The `fortigatev2` configuration to read (name or id; else the default,
    else the only one), as {name}. Only configurations the calling analyst's
    teams can see are considered. The configuration's address and API key are
    never read here: the connector holds them (decrypted) and the read runs
    inside its operation. Raises `_GateError` when none fits."""
    from fsr_playbooks.mcp_server.tools_execution import (
        _configured_rows,
        _resolve_config_id,
    )

    rows = _configured_rows(client)
    cid = _resolve_config_id(rows, _FGT_CONNECTOR, name)
    configs = [c for r in rows if r.get("name") == _FGT_CONNECTOR
               for c in (r.get("configuration") or []) if isinstance(c, dict)]
    known = sorted({str(c.get("name")) for c in configs if c.get("name")})
    if not cid:
        if name and configs:
            raise _GateError(
                "config_not_available",
                f"No FortiGate configuration named {name!r}."
                + (f" Configured: {', '.join(known)}." if known else ""))
        raise _GateError(
            "connector_not_configured",
            "The FortiGate v2 connector (fortigatev2) is not installed or has "
            "no configuration on this FortiSOAR instance, so the firewall "
            "cannot be read." + (f" Pick one of: {', '.join(known)}." if known else ""))
    match = next((c for c in configs
                  if str(c.get("config_id") or c.get("id") or c.get("uuid")) == cid), {})
    return {"name": match.get("name") or name or cid}


def _gate_error(res: Any) -> _GateError:
    """A failed `run_op` answer as a `_GateError` with OUR wording: the
    connector's own message can name the firewall's address, so only its class
    (HTTP status, unauthorized, TLS, timeout) is carried over."""
    res = res if isinstance(res, dict) else {}
    code = str(res.get("code") or "")
    text = f"{res.get('message') or ''} {res.get('status') or ''}".lower()
    if code in ("unknown_connector", "stale_catalog", "connector_not_configured",
                "config_not_available", "connector_unhealthy"):
        if code == "stale_catalog":
            return _GateError("connector_not_configured",
                              "The FortiGate v2 connector (fortigatev2) is "
                              "installed but the connector catalog is still "
                              "refreshing; repeat the call in a moment.")
        if code in ("unknown_connector", "connector_not_configured"):
            return _GateError("connector_not_configured",
                              "The FortiGate v2 connector (fortigatev2) is not "
                              "installed or configured on this FortiSOAR instance.")
        return _GateError(code, "The FortiGate connector configuration is not "
                          "usable (check its health in FortiSOAR).")
    if "unauthorized" in text or "401" in text or "403" in text or "wrong api key" in text:
        return _GateError("op_request_rejected",
                          "The firewall refused the API token: the token lacks "
                          "read access to this data.", 401)
    if "ssl" in text or "certificate" in text:
        return _GateError("transport_failed", "TLS handshake with the firewall "
                          "failed (certificate not trusted).")
    if code in ("transport_failed", "agent_timeout") or any(
            t in text for t in ("timed out", "did not send", "invalid endpoint",
                                "connection")):
        return _GateError("transport_failed", "The firewall did not answer.")
    if "not found" in text or "404" in text:
        return _GateError("op_request_rejected",
                          "The firewall has no such resource (HTTP 404).", 404)
    if code in ("upstream_error",) or "500" in text:
        return _GateError("upstream_error", "The firewall answered with a "
                          "server error.", 500)
    return _GateError("op_request_rejected", "The firewall read was rejected.")


def _get(cfg: dict[str, Any], path: str, params: dict[str, Any] | None = None
         ) -> dict[str, Any]:
    """One GET against the firewall, run as the `fortigatev2` connector's
    generic REST operation through the platform. Returns the parsed FortiOS body
    or raises `_GateError`; nothing in the error carries the address or the
    token (the connector alone holds them)."""
    from fsr_playbooks.execution_api import mute_recording, run_op

    if path not in _PATHS.values():  # the read-only allowlist
        raise _GateError("op_request_rejected", "Path is not readable.")
    args: dict[str, Any] = {"endpoint": path, "method": "GET"}
    if params:
        args["query_params"] = dict(params)
    res: Any = None
    for attempt in range(2):
        try:
            # The tool's own trace step is recorded by the host, not this raw op.
            with mute_recording():
                res = run_op(_FGT_CONNECTOR, _FGT_OP, args, config=cfg["name"],
                             summarize=False)
        except Exception:  # noqa: BLE001 -- never let a platform error carry detail
            raise _GateError("transport_failed", "The firewall read could not "
                             "be run through the platform.") from None
        # A connector installed after the catalog was warmed is on the box but
        # not yet in the catalog: the first call triggers the re-warm, so wait a
        # moment and ask once more instead of calling it "not installed".
        if (attempt == 0 and isinstance(res, dict)
                and res.get("code") == "stale_catalog"):
            _time.sleep(_STALE_RETRY_S)
            continue
        break
    if not isinstance(res, dict) or not res.get("ok"):
        raise _gate_error(res)
    body = res.get("data")
    if isinstance(body, dict) and isinstance(body.get("data"), dict) \
            and "results" not in body:
        body = body["data"]
    if not isinstance(body, dict):
        raise _GateError("upstream_error", "The firewall's answer was not "
                         "usable.")
    return body


# ---------------------------------------------------------------------------
# Digests (pure: tested without a firewall)
# ---------------------------------------------------------------------------
def _iso(epoch: Any) -> str | None:
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)) or epoch <= 0:
        return None
    return _dt.datetime.fromtimestamp(int(epoch), _dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _subnets(nodes: Any) -> list[str]:
    return [str(n.get("subnet")) for n in (nodes or [])
            if isinstance(n, dict) and n.get("subnet")]


def digest_tunnel(raw: dict[str, Any]) -> dict[str, Any]:
    """One FortiOS monitor `vpn/ipsec` entry as a citable row. `state` is `up`
    when every phase-2 selector is up, `partial` when some are, `down` when none
    are or there is no selector at all."""
    selectors = []
    for p in raw.get("proxyid") or []:
        if not isinstance(p, dict):
            continue
        selectors.append({k: v for k, v in {
            "name": p.get("p2name"),
            "state": "up" if str(p.get("status")).lower() == "up" else "down",
            "local": _subnets(p.get("proxy_src")),
            "remote": _subnets(p.get("proxy_dst")),
            "bytes_in": p.get("incoming_bytes"),
            "bytes_out": p.get("outgoing_bytes"),
            "expires_in_s": p.get("expire"),
        }.items() if v not in (None, [], "")})
    ups = sum(1 for s in selectors if s["state"] == "up")
    state = ("down" if not selectors or ups == 0
             else "up" if ups == len(selectors) else "partial")
    row = {
        "name": raw.get("name"),
        "state": state,
        "remote_gateway": raw.get("rgwy"),
        "type": raw.get("type"),
        "user": raw.get("username") or None,
        "established": _iso(raw.get("creation_time")),
        "bytes_in": raw.get("incoming_bytes"),
        "bytes_out": raw.get("outgoing_bytes"),
        "selectors": selectors,
    }
    return {k: v for k, v in row.items() if v not in (None, "")}


def merge_tunnels(live: list[dict[str, Any]], defined: list[dict[str, Any]] | None,
                  name: str = "") -> list[dict[str, Any]]:
    """Live tunnel rows plus every configured tunnel the firewall holds no
    security association for (a tunnel that is down simply is absent from the
    monitor). `defined` is None when the configuration could not be read."""
    rows = list(live)
    seen = {str(r.get("name")) for r in rows}
    for d in defined or []:
        n = str(d.get("name") or "")
        if n and n not in seen:
            rows.append({k: v for k, v in {
                "name": n, "state": "down", "configured_only": True,
                "remote_gateway": d.get("remote-gw") or None,
                "note": "configured, no active security association"}.items()
                if v is not None})
    if name:
        rows = [r for r in rows if str(r.get("name", "")).lower() == name.lower()]
    rank = {"down": 0, "partial": 1, "up": 2}
    return sorted(rows, key=lambda r: (rank.get(r["state"], 3), str(r.get("name"))))


def digest_interface(raw: dict[str, Any]) -> dict[str, Any]:
    row = {
        "name": raw.get("name") or raw.get("id"),
        "link": "up" if raw.get("link") else "down",
        "ip": raw.get("ip") or None,
        "alias": raw.get("alias") or None,
        "speed_mbps": raw.get("speed"),
        "rx_errors": raw.get("rx_errors"),
        "tx_errors": raw.get("tx_errors"),
        "rx_bytes": raw.get("rx_bytes"),
        "tx_bytes": raw.get("tx_bytes"),
    }
    return {k: v for k, v in row.items() if v not in (None, "")}


def _summary(rows: list[dict[str, Any]], key: str) -> dict[str, int]:
    out: dict[str, int] = {"total": len(rows)}
    for r in rows:
        out[r[key]] = out.get(r[key], 0) + 1
    return out


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------
def _fail(exc: _GateError, echo: dict[str, Any]) -> dict[str, Any]:
    gap = source_gap_partial("the FortiGate state", exc.as_result(),
                             op="fgt_state", query=echo)
    return gap or tool_err(exc.code, exc.message, op="fgt_state", query=echo)


@mcp.tool()
def fgt_state(by: str = "tunnels", name: str = "", config: str = "",
              limit: int = 50) -> dict[str, Any]:
    """Read a FortiGate's live state NOW: IPsec VPN tunnels or interface links. Use it when an alert or ticket says a tunnel flapped, a site is down, or a link dropped, and cite the result instead of inferring state from logs. Read-only.

    ``by="tunnels"`` returns every IPsec tunnel with its state (up, partial when only some phase-2 selectors are up, or down; a configured tunnel with no active security association is listed down with ``configured_only``), remote gateway, when it came up, byte counters and per-selector state. ``by="interfaces"`` returns each interface's link state, address and error counters. Each result names the firewall (``gate``: configuration, hostname, version, serial) and the time of the read.

    Args:
      by: ``tunnels`` (default) or ``interfaces``.
      name: only the tunnel or interface with this exact name.
      config: the FortiGate connector configuration to read (default: the default one). Needed only when several are configured.
      limit: most rows to return (default 50, at most 100); the summary always counts every row.
    """
    by = (by or "").lower().strip()
    name = (name or "").strip()
    config = (config or "").strip()
    echo = {"by": by, "name": name, "config": config}
    if by not in ("tunnels", "interfaces"):
        return tool_err("bad_argument", f"unsupported by={by!r}: use 'tunnels' "
                        "or 'interfaces'", op="fgt_state", query=echo)
    try:
        limit = max(1, min(int(limit or 50), _MAX_ROWS))
    except (TypeError, ValueError):
        limit = 50

    client = _shared._live_client()
    if client is None:
        return _fail(_GateError("connector_not_configured",
                                "No FortiSOAR instance is connected, so no "
                                "FortiGate configuration can be read."), echo)
    try:
        cfg = _configuration(client, config)
        gate: dict[str, Any] = {"config": cfg["name"]}
        try:  # identity is context for the citation, never a reason to fail
            st = _get(cfg, _PATHS["status"])
            gate.update({k: v for k, v in {
                "hostname": (st.get("results") or {}).get("hostname"),
                "version": st.get("version"), "serial": st.get("serial")}.items()
                if v})
        except _GateError:
            pass
        if by == "tunnels":
            live = [digest_tunnel(r) for r in
                    (_get(cfg, _PATHS["tunnels"]).get("results") or [])
                    if isinstance(r, dict)]
            try:
                defined = [d for d in (_get(cfg, _PATHS["defined_tunnels"],
                                            {"format": "name|remote-gw"})
                                       .get("results") or []) if isinstance(d, dict)]
            except _GateError:
                defined = None
            rows = merge_tunnels(live, defined, name)
            key, summary_key = "tunnels", "state"
        else:
            res = _get(cfg, _PATHS["interfaces"]).get("results") or {}
            raw = list(res.values()) if isinstance(res, dict) else list(res)
            rows = sorted((digest_interface(r) for r in raw if isinstance(r, dict)),
                          key=lambda r: (r["link"] == "up", str(r.get("name"))))
            if name:
                rows = [r for r in rows if str(r.get("name", "")).lower() == name.lower()]
            key, summary_key, defined = "interfaces", "link", []
    except _GateError as exc:
        return _fail(exc, echo)

    out: dict[str, Any] = {
        "ok": True, "op": "fgt_state", "query": echo, "gate": gate,
        "read_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": _summary(rows, summary_key),
        key: rows[:limit],
    }
    if len(rows) > limit:
        out["truncated"] = True
    if name and not rows:
        out["note"] = f"No {key[:-1]} named {name!r} on this firewall."
    if by == "tunnels" and defined is None:
        out["note"] = ("Configured tunnels could not be read (the API token has "
                       "no configuration access), so a tunnel with no active "
                       "security association is absent from this list rather "
                       "than shown down.")
    return out

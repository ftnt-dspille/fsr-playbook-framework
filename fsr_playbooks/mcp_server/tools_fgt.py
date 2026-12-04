"""MCP tool: the live state of a FortiGate -- VPN tunnels and interfaces.

A NOC alert about a tunnel flap or a link going down was answered from the
alert's own text and from logs: nothing read what the firewall says NOW, so a
verdict could not cite the tunnel's state. `fgt_state` reads it, in one call.

Read-only by construction: it issues only `GET` requests, against a fixed list
of FortiOS monitor / configuration-read paths, with the API token of a
configured `fortigate-firewall` connector (the connector has no operation for
IPsec or interface state, so the read goes straight to the firewall's REST
API). The token is read from the platform configuration for the request and is
never returned, logged or echoed; neither is the firewall's address.
"""
from __future__ import annotations

import datetime as _dt
from typing import Any

from fsr_playbooks.llm.tool_result import source_gap_partial, tool_err
from fsr_playbooks.mcp_server import _shared
from fsr_playbooks.mcp_server._shared import mcp

#: The connector whose configuration names the firewall and its API token.
_FGT_CONNECTOR = "fortigate-firewall"
#: Every path this tool may read. A GET to anything else is refused.
_PATHS = {
    "status": "/api/v2/monitor/system/status",
    "tunnels": "/api/v2/monitor/vpn/ipsec",
    "defined_tunnels": "/api/v2/cmdb/vpn.ipsec/phase1-interface",
    "interfaces": "/api/v2/monitor/system/interface",
}
_TIMEOUT_S = 15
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
# Which firewall: the connector configuration
# ---------------------------------------------------------------------------
def _configuration(client: Any, name: str) -> dict[str, Any]:
    """The `fortigate-firewall` configuration to read (name or id; else the
    default, else the only one), as {name, address, port, api_key, vdom,
    verify_ssl}. Only configurations the calling analyst's teams can see are
    considered. Raises `_GateError` when none fits."""
    from fsr_playbooks.mcp_server.tools_execution import (
        _configured_rows,
        _resolve_config_id,
    )

    rows = _configured_rows(client)
    cid = _resolve_config_id(rows, _FGT_CONNECTOR, name)
    if not cid:
        known = sorted({str(c.get("name")) for r in rows
                        if r.get("name") == _FGT_CONNECTOR
                        for c in (r.get("configuration") or [])
                        if isinstance(c, dict) and c.get("name")})
        if name:
            raise _GateError(
                "config_not_available",
                f"No FortiGate configuration named {name!r}."
                + (f" Configured: {', '.join(known)}." if known else ""))
        raise _GateError(
            "connector_not_configured",
            "No FortiGate (fortigate-firewall) connector configuration is "
            "available." + (f" Pick one of: {', '.join(known)}." if known else ""))
    page = 1
    while page and page <= 20:
        r = client.session.get(
            client.base_url + f"/api/integration/configuration/?format=json&page={page}",
            verify=client.verify_ssl)
        if getattr(r, "status_code", 0) != 200:
            break
        body = r.json()
        items = (body.get("data", body.get("results")) if isinstance(body, dict)
                 else body)
        for it in items or []:
            if isinstance(it, dict) and str(it.get("config_id")) == cid:
                cfg = it.get("config") or {}
                if not cfg.get("address") or not cfg.get("api_key"):
                    raise _GateError(
                        "connector_not_configured",
                        f"FortiGate configuration {it.get('name')!r} has no "
                        "address or API key.")
                return {"name": it.get("name") or name, "address": cfg["address"],
                        "port": cfg.get("port"), "api_key": cfg["api_key"],
                        "vdom": cfg.get("vdom") or "root",
                        "verify_ssl": bool(cfg.get("verify_ssl", True))}
        body_next = body.get("nextPage") if isinstance(body, dict) else None
        page = page + 1 if body_next else 0
    raise _GateError("config_not_available",
                     "The FortiGate configuration could not be read.")


def _base_url(cfg: dict[str, Any]) -> str:
    addr = str(cfg["address"]).strip().rstrip("/")
    if "://" not in addr:
        addr = "https://" + addr
    port = cfg.get("port")
    tail = addr.split("://", 1)[1]
    return addr if (not port or ":" in tail) else f"{addr}:{port}"


def _get(cfg: dict[str, Any], path: str, params: dict[str, Any] | None = None
         ) -> dict[str, Any]:
    """One GET against the firewall. Returns the parsed JSON body or raises
    `_GateError`; nothing in the error carries the address or the token."""
    import requests  # lazy: only a live read needs it

    if path not in _PATHS.values():  # the read-only allowlist
        raise _GateError("op_request_rejected", "Path is not readable.")
    q = {"vdom": cfg["vdom"], **(params or {})}
    try:
        resp = requests.get(
            _base_url(cfg) + path, params=q, timeout=_TIMEOUT_S,
            headers={"Authorization": f"Bearer {cfg['api_key']}"},
            verify=cfg["verify_ssl"])
    except requests.exceptions.SSLError:
        raise _GateError("transport_failed", "TLS handshake with the firewall "
                         "failed (certificate not trusted).") from None
    except requests.exceptions.RequestException as exc:
        raise _GateError("transport_failed", "The firewall did not answer "
                         f"({type(exc).__name__}).") from None
    if resp.status_code in (401, 403):
        raise _GateError("op_request_rejected",
                         "The firewall refused the API token (HTTP "
                         f"{resp.status_code}): the token lacks read access to "
                         "this data.", resp.status_code)
    if resp.status_code >= 500:
        raise _GateError("upstream_error",
                         f"The firewall answered HTTP {resp.status_code}.",
                         resp.status_code)
    if resp.status_code != 200:
        raise _GateError("op_request_rejected",
                         f"The firewall answered HTTP {resp.status_code}.",
                         resp.status_code)
    try:
        body = resp.json()
    except ValueError:
        raise _GateError("upstream_error", "The firewall's answer was not "
                         "JSON.") from None
    return body if isinstance(body, dict) else {"results": body}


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

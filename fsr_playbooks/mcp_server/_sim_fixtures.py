"""Canned fixtures for :mod:`fsr_playbooks.mcp_server._sim_client`.

Kept separate from the client transport so the data is easy to read, extend,
and assert against in tests. Everything here is fabricated demo data --
plausible shapes, obviously-synthetic values.

The (connector, operation) registry below is the "lot of tools and functions
we simulate": each entry returns a result whose *shape* matches what the real
connector op returns, so the agent's downstream reasoning, the enrichment
summarizer, and the widget cards all behave as they would live.

Add a new op by dropping another entry in :data:`_EXECUTE`. Unknown pairs
fall back to :func:`_generic`, so a hunt never dead-ends in sim mode.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any


def _noc_scenarios_or_none():
    """NOC scenario manifest (investigation/triage data, connector-owned after
    REORG_PLAN Phase 1). Imported lazily and optionally: the authoring sim path
    stays usable in the bare library -- it simply contributes no NOC scenario
    rows when the connector-owned manifest isn't present."""
    try:
        from . import _noc_scenarios
    except ImportError:
        return None
    return _noc_scenarios


# ---------------------------------------------------------------------------
# Configured-connector roster (connector_details / list_configured_connectors)
# ---------------------------------------------------------------------------
# name -> version. All reported healthy + "Completed" in sim mode so the
# preflight gate passes and the agent has a fully-wired instance to work with.
_ROSTER: dict[str, str] = {
    "fortinet-fortisiem": "5.4.2",
    "splunk": "2.0.2",
    "elasticsearch": "4.0.0",
    "virustotal": "4.0.0",
    "shodan": "2.0.0",
    "abuseipdb": "1.0.0",
    "fortinet-fortiguard-threat-intelligence": "1.2.0",
    "fortigate-firewall": "2.1.0",
    "cyops_utilities": "3.0.0",
    "mitre-attack": "2.0.0",
    "fortinet-fortimanager-json-rpc": "2.0.0",
    "fortinet-fortianalyzer": "3.3.0",
}


def connector_rows() -> list[dict[str, Any]]:
    """The ``data`` list returned by /api/integration/connector_details/."""
    rows = []
    for name, version in _ROSTER.items():
        rows.append({
            "name": name,
            "version": version,
            "status": "Completed",
            "configs": [{"name": "simulation", "config_id": f"sim-{name}"}],
        })
    return rows


#: Rows per page of the configuration listing, as the appliance serves it.
CONFIG_PAGE_SIZE = 30
#: A team-owned configuration (not agent-usable by a caller outside that team).
PRIVATE_TEAM = "99999999-9999-9999-9999-999999999999"


def config_rows() -> list[dict[str, Any]]:
    """Every configuration on the simulated box, as /api/integration/
    configuration/ lists them: ``config_id``, ``name``, ``connector``, ``teams``.

    More than one page long (30 rows) on purpose: the real listing is paginated
    and ignores ``limit``, so a reader that stops at page 1 hides every config
    past it. A public ServiceNow config and a team-owned one sit on page 2.
    """
    rows = [{"config_id": f"sim-{n}", "name": "simulation", "connector": n,
             "teams": []} for n in _ROSTER]
    rows += [{"config_id": f"sim-filler-{i:02d}", "name": f"filler-{i:02d}",
              "connector": "cyops_utilities", "teams": []}
             for i in range(CONFIG_PAGE_SIZE + 4 - len(rows))]
    rows.append({"config_id": "sim-servicenow-mock", "name": "mock-snow",
                 "connector": "servicenow", "teams": []})
    rows.append({"config_id": "sim-servicenow-private", "name": "private-snow",
                 "connector": "servicenow",
                 "teams": [f"/api/3/teams/{PRIVATE_TEAM}"]})
    rows += [{"config_id": f"sim-tail-{i}", "name": f"tail-{i}",
              "connector": "cyops_utilities", "teams": []} for i in range(4)]
    return rows


def config_page(page: int) -> dict[str, Any]:
    """One page of the configuration listing, in the live envelope."""
    rows = config_rows()
    total, size = len(rows), CONFIG_PAGE_SIZE
    page = max(1, int(page))
    last = -(-total // size)
    return {"status": "Success", "totalItems": total, "itemsPerPage": size,
            "nextPage": page + 1 if page < last else None,
            "previousPage": page - 1 if page > 1 else None,
            "data": rows[(page - 1) * size: page * size]}


def connector_from_healthcheck_path(path: str) -> str:
    """Extract the connector name from a healthcheck URL.

    /api/integration/connectors/healthcheck/<connector>/<version>/?config=…
    """
    core = path.split("?", 1)[0]
    parts = [p for p in core.split("/") if p]
    if "healthcheck" in parts:
        i = parts.index("healthcheck")
        if i + 1 < len(parts):
            return parts[i + 1]
    return ""


def healthcheck(_name: str) -> dict[str, Any]:
    return {"status": "available", "message": "simulated -- connector reachable"}


# ---------------------------------------------------------------------------
# Per-(connector, operation) execute fixtures
# ---------------------------------------------------------------------------
# Demo entities the SIEM fixtures are wired around.
_C2_IP = "185.220.101.47"
_HOST = "WIN-HR-04"
_HOST_IP = "10.10.20.55"
_USER = "j.harmon"


def _siem_ip_context(params: dict) -> Any:
    ip = params.get("value") or params.get("ip") or _C2_IP
    return {
        "ipAddress": ip,
        "hostName": _HOST if ip == _HOST_IP else "(external)",
        "deviceType": "Workstation" if ip == _HOST_IP else "Unknown/External",
        "location": {"country": "DE", "city": "Frankfurt"} if ip == _C2_IP
                    else {"country": "US", "city": "Austin"},
        "firstSeen": "2026-05-29T06:14:02Z",
        "lastSeen": "2026-05-29T09:51:44Z",
        "knownMalicious": ip == _C2_IP,
        "tags": ["tor-exit", "c2-suspected"] if ip == _C2_IP else [],
    }


def _siem_host_context(params: dict) -> Any:
    host = params.get("value") or params.get("hostname") or _HOST
    return {
        "hostName": host,
        "ipAddress": _HOST_IP,
        "deviceType": "Workstation",
        "os": "Windows 11 23H2",
        "owner": _USER,
        "department": "Human Resources",
        "lastLogon": {"user": _USER, "time": "2026-05-29T06:02:11Z"},
        "openIncidents": 1,
        "criticality": "medium",
    }


def _siem_user_context(params: dict) -> Any:
    user = params.get("value") or params.get("user") or _USER
    return {
        "user": user,
        "displayName": "Jordan Harmon",
        "department": "Human Resources",
        "managedHosts": [_HOST],
        "recentLogons": [
            {"host": _HOST, "ip": _HOST_IP, "time": "2026-05-29T06:02:11Z",
             "result": "success"},
            {"host": _HOST, "ip": _HOST_IP, "time": "2026-05-28T17:48:33Z",
             "result": "success"},
        ],
        "riskScore": 62,
        "mfaEnabled": True,
    }


def _siem_search_events(params: dict) -> Any:
    """A short, ordered event sequence linking the host to the C2 IP."""
    return [
        {"phRecvTime": "2026-05-29T09:12:05Z", "eventType": "Traffic",
         "eventName": "Outbound Connection", "srcIpAddr": _HOST_IP,
         "destIpAddr": _C2_IP, "destPort": 443, "user": _USER,
         "action": "ALLOW", "bytesOut": 18422},
        {"phRecvTime": "2026-05-29T09:21:39Z", "eventType": "Traffic",
         "eventName": "Outbound Connection", "srcIpAddr": _HOST_IP,
         "destIpAddr": _C2_IP, "destPort": 443, "user": _USER,
         "action": "ALLOW", "bytesOut": 20144},
        {"phRecvTime": "2026-05-29T09:44:12Z", "eventType": "Traffic",
         "eventName": "Outbound Connection (Beacon)", "srcIpAddr": _HOST_IP,
         "destIpAddr": _C2_IP, "destPort": 443, "user": _USER,
         "action": "ALLOW", "bytesOut": 19877},
    ]


def _siem_incidents(_params: dict) -> Any:
    return [
        {"incidentId": "INC-2026-04821", "title": "Suspected C2 beaconing",
         "severity": "High", "status": "Active", "host": _HOST,
         "indicator": _C2_IP, "created": "2026-05-29T09:50:00Z"},
    ]


def _vt_query_ip(params: dict) -> Any:
    ip = params.get("ip") or params.get("value") or _C2_IP
    return {
        "id": ip,
        "type": "ip_address",
        "attributes": {
            "last_analysis_stats": {"malicious": 14, "suspicious": 2,
                                    "harmless": 52, "undetected": 18},
            "reputation": -41,
            "total_votes": {"harmless": 1, "malicious": 27},
            "tags": ["tor", "malicious-activity"],
            "country": "DE",
            "as_owner": "ForPrivacyNET",
            "asn": 60729,
            "network": "185.220.101.0/24",
            "last_analysis_date": 1748509200,
        },
    }


def _shodan_host(params: dict) -> Any:
    ip = params.get("ip") or params.get("value") or _C2_IP
    return {
        "ip_str": ip,
        "org": "ForPrivacyNET",
        "isp": "ForPrivacyNET",
        "asn": "AS60729",
        "country_name": "Germany",
        "country_code": "DE",
        "city": "Frankfurt",
        "hostnames": [],
        "ports": [22, 443, 9001, 9030],
        "tags": ["tor"],
        "os": None,
        "last_update": "2026-05-27T22:10:03Z",
        "vulns": [],
    }


def _abuseipdb(params: dict) -> Any:
    ip = params.get("ipAddress") or params.get("ip") or params.get("value") or _C2_IP
    return {
        "data": {
            "ipAddress": ip,
            "abuseConfidenceScore": 100,
            "countryCode": "DE",
            "totalReports": 1843,
            "numDistinctUsers": 412,
            "isTor": True,
            "isWhitelisted": False,
            "usageType": "Data Center/Web Hosting/Transit",
            "domain": "for-privacy.net",
            "isp": "ForPrivacyNET",
            "lastReportedAt": "2026-05-29T07:33:00Z",
        }
    }


def _firewall_block_ip(params: dict) -> Any:
    ip = (params.get("ip") or params.get("ip_address")
          or params.get("value") or _C2_IP)
    return {
        "status": "success",
        "message": f"Address object created and added to deny policy for {ip}",
        "policyId": "deny-c2-egress",
        "addressObject": f"BLOCK_{ip}",
        "blockedIp": ip,
    }


# ---------------------------------------------------------------------------
# NOC scenario -- FortiGate "FGT-BRANCH-04" stopped reporting to FortiManager.
# Deterministic device-down story: unreachable since 03:14, preceded by a WAN1
# link-down at 03:11; HA peer FGT-BRANCH-04-B is still up; the last policy push
# was clean (rules out a bad config push -> points at upstream/power).
# ---------------------------------------------------------------------------
_NOC_DEVICE = "FGT-BRANCH-04"
_NOC_SERIAL = "FGT60F0000000404"
_NOC_PEER = "FGT-BRANCH-04-B"
_NOC_PEER_SERIAL = "FGT60F0000000405"
_NOC_DOWN_TS = "2026-06-10T03:14:07Z"
_NOC_LASTLOG_TS = "2026-06-10T03:13:55Z"


def _fmg_device_row(down: bool) -> dict[str, Any]:
    return {
        "name": _NOC_DEVICE, "sn": _NOC_SERIAL, "ip": "10.40.4.1",
        "conn_status": 0 if down else 1, "conf_status": "insync",
        "db_status": "mod", "ha_mode": "a-p",
        "platform_str": "FortiGate-60F", "os_ver": "7.4.3",
        "last_checked": _NOC_DOWN_TS, "desc": "Branch 04 edge firewall",
        "last_resync": "2026-06-09T22:00:00Z", "mgmt_mode": "fmgfaz",
        "conn_mode": "active", "dev_status": "retrieved",
        "flags": ["reload_failed"],
        # `/dvmdb/adom/<a>/device/<name>` carries the vdom list (live shape).
        "vdom": [{"name": "root", "oid": 3, "opmode": "nat",
                  "vdom_type": "traffic", "devid": _NOC_DEVICE}],
    }


def _fmg_jsonrpc(rows: list[dict], url: str) -> dict[str, Any]:
    """Wrap rows in the real `fortinet-fortimanager-json-rpc` get envelope.

    The connector's `json_rpc_get` returns the row list under `get_response`
    (NOT the JSON-RPC `result[].data` shape) -- verified live against the
    connector (v1.2.6). Mirroring it here keeps the offline sim faithful to
    production so digest-shape regressions surface in tests."""
    return {"operation": None, "status": "Success", "message": "",
            "data": {"get_response": rows}}


def _fmg_tasks(params: dict) -> list[dict[str, Any]]:
    """The FMG task list, newest last, as `/task/task` returns it. `no loadsub`
    drops the per-device `line` arrays; an `id` filter keeps ids at or above
    its bound. Times are relative to now so a window query always has rows."""
    import time
    now = int(time.time())
    data = params.get("data") or {}
    tasks = [
        {"id": 201, "state": "done", "src": "fwm", "flags": 0, "percent": 100,
         "num_lines": 1, "num_err": 0, "num_warn": 0, "pid": 0, "adom": 3,
         "start_tm": now - 40 * 86400, "end_tm": now - 40 * 86400 + 600,
         "user": "admin", "title": "device firmware upgrade",
         "line": [{"detail": "Upgrade done successfully", "err": 0, "oid": 11,
                   "name": f"{_NOC_SERIAL}(7.4.2-b2571->7.4.3-b2573)",
                   "state": "done", "start_tm": now - 40 * 86400,
                   "end_tm": now - 40 * 86400 + 600}]},
        {"id": 210, "state": "done", "src": "install device", "flags": 0,
         "percent": 100, "num_lines": 2, "num_err": 0, "num_warn": 0, "pid": 7,
         "adom": 3, "start_tm": now - 7200, "end_tm": now - 7140,
         "user": "ops-apikey", "title": "Install Device",
         "line": [
             {"detail": "Installation to real device done", "err": 0,
              "oid": 11, "name": f"{_NOC_DEVICE}[copy]", "state": "done",
              "start_tm": now - 7200, "end_tm": now - 7150, "vdom": "root",
              "ip": "198.51.100.7"},
             {"detail": "install and save finished status=OK", "err": 0,
              "oid": 11, "name": _NOC_DEVICE, "state": "done",
              "start_tm": now - 7199, "end_tm": now - 7145}]},
        {"id": 211, "state": "done", "src": "install device", "flags": 0,
         "percent": 100, "num_lines": 1, "num_err": 0, "num_warn": 0, "pid": 8,
         "adom": 3, "start_tm": now - 3600, "end_tm": now - 3560,
         "user": "ops-apikey", "title": "Install Device",
         "line": [{"detail": "install and save finished status=OK", "err": 0,
                   "oid": 12, "name": "FGT-HQ-01", "state": "done",
                   "start_tm": now - 3600, "end_tm": now - 3560}]},
        {"id": 212, "state": "done", "src": "security console", "flags": 0,
         "percent": 100, "num_lines": 1, "num_err": 0, "num_warn": 0, "pid": 9,
         "adom": 3, "start_tm": now - 1800, "end_tm": now - 1795,
         "user": "ops-apikey", "title": "Install Package 'branch-edge'",
         "line": [{"detail": "No Installation Targets or no change made on "
                             "package [branch-edge]", "err": 0, "oid": 0,
                   "name": "root:branch-edge", "state": "done",
                   "start_tm": now - 1800, "end_tm": now - 1795}]},
    ]
    for flt in data.get("filter") or []:
        if isinstance(flt, list) and flt[:2] == ["id", ">="]:
            tasks = [t for t in tasks if t["id"] >= flt[2]]
    if "no loadsub" in (data.get("option") or []):
        tasks = [{k: v for k, v in t.items() if k != "line"} for t in tasks]
    return tasks


def _fmg_device_db_rows(url: str) -> list[dict[str, Any]] | None:
    """Device-database objects as `/pm/config/device/<d>/vdom/<v>/...` returns
    them (live shapes, addresses scrubbed). The newest route (oid 3637) is the
    blackhole an install added; FMG keeps no revisions, so the content is the
    only evidence."""
    if url.endswith("/router/static"):
        def route(oid, seq, dst, comment, blackhole="disable"):
            return {"oid": oid, "seq-num": seq, "dst": dst,
                    "gateway": "198.51.100.254" if blackhole == "disable"
                    else "0.0.0.0", "distance": 10, "priority": 1,
                    "device": ["port1"] if blackhole == "disable" else [],
                    "blackhole": blackhole, "comment": comment,
                    "status": "enable"}
        return [
            route(3628, 1, ["0.0.0.0", "0.0.0.0"], "MGMT DO NOT MODIFY"),
            route(3629, 2, ["198.18.0.0", "255.254.0.0"], "MGMT DO NOT MODIFY"),
            route(3637, 900, ["192.0.2.0", "255.255.255.0"], "change-ticket",
                  blackhole="enable"),
        ]
    if url.endswith("/system/interface"):
        return [
            {"oid": 109, "name": "port1", "ip": ["203.0.113.9", "255.255.255.0"],
             "status": "up", "role": "wan", "alias": "",
             "allowaccess": ["ping", "https", "ssh"],
             "ipv6": {"autoconf": "disable", "oid": 1}},
            {"oid": 110, "name": "port2", "ip": ["0.0.0.0", "0.0.0.0"],
             "status": "down", "role": "lan", "alias": "lan-uplink"},
        ]
    return None


def _fmg_json_rpc_get(params: dict) -> Any:
    url = str(params.get("url") or "")
    if "/pm/config/device/" in url:
        db = _fmg_device_db_rows(url)
        if db is not None:
            return _fmg_jsonrpc(db, url)
    if url.rstrip("/") == "/task/task":
        return _fmg_jsonrpc(_fmg_tasks(params), url)
    if url.endswith("/ha_slave"):
        rows = [
            {"name": _NOC_DEVICE, "sn": _NOC_SERIAL, "role": "master",
             "prio": 128, "conn_status": 0, "idx": 0},
            {"name": _NOC_PEER, "sn": _NOC_PEER_SERIAL, "role": "slave",
             "prio": 100, "conn_status": 1, "idx": 1},
        ]
        return _fmg_jsonrpc(rows, url)
    if "/_package/status" in url:
        rows = [
            {"pkg": "branch-edge", "dev": _NOC_DEVICE, "status": "installed"},
            {"pkg": "branch-edge", "dev": "FGT-HQ-01", "status": "installed"},
        ]
        return _fmg_jsonrpc(rows, url)
    # /dvmdb/.../device or /dvmdb/.../device/<name>
    if url.rstrip("/").endswith("/device"):
        rows = [
            _fmg_device_row(down=True),
            {"name": "FGT-HQ-01", "sn": "FGT100F000000001", "ip": "10.0.0.1",
             "conn_status": 1, "conf_status": "insync", "ha_mode": "a-p",
             "platform_str": "FortiGate-100F", "os_ver": "7.4.3",
             "last_checked": "2026-06-10T03:59:50Z"},
        ]
        # Manifest-driven NOC scenarios (vpn_tunnel_down, …) each contribute one
        # managed-device row, so a fleet sweep shows them alongside BRANCH-04.
        if (_noc := _noc_scenarios_or_none()) is not None:
            rows.extend(sc["fmg_row"] for sc in _noc.scenarios()
                        if sc.get("fmg_row"))
        return _fmg_jsonrpc(rows, url)
    # single named device
    return _fmg_jsonrpc([_fmg_device_row(down=True)], url)


def _faz_device_identity(params: dict) -> str:
    """The single device a bulk-log query is scoped to, or "".

    NOT `devid` -- that param is a device-TYPE bucket (All_FortiGate, …) and the
    real op rejects a hostname there. A per-device scope is expressed in
    `filter`, as `devname=<host>` (or `devid=<serial>`, which on FAZ log ROWS is
    the serial). The wrappers were corrected to send that wire shape; this
    fixture has to match it, or the sim would only agree with a call the
    appliance rejects -- which is how the broken wrapper stayed green offline
    while failing 100% of the time live.
    """
    p = params or {}
    flt = str(p.get("filter") or "")
    for key in ("devname=", "devid="):
        if key in flt:
            tail = flt.split(key, 1)[1]
            for sep in (" and ", " or ", " "):
                if sep in tail:
                    tail = tail.split(sep, 1)[0]
            if tail:
                return tail
    devid = str(p.get("devid") or "")
    # A bare bucket names no device; anything else is a legacy/hand-built call.
    return "" if devid.startswith("All_") else devid


def _faz_device_logs(params: dict) -> Any:
    """FAZ device logs. For a manifest NOC scenario (matched on the device the
    query is scoped to) return that scenario's canned ``faz_logs``; otherwise
    the default device-down story (WAN1 link-down at 03:11, last keepalive
    03:13:55, then silence)."""
    _noc = _noc_scenarios_or_none()
    sc = _noc.by_device(_faz_device_identity(params)) if _noc else None
    if sc and sc.get("faz_logs"):
        return {"data": list(sc["faz_logs"])}
    rows = [
        {"itime": _NOC_LASTLOG_TS, "type": "event", "subtype": "system",
         "logid": "0100022921", "action": "link-monitor",
         "devname": _NOC_DEVICE, "level": "critical",
         "msg": "Link monitor: WAN1 (wan1) is down"},
        {"itime": "2026-06-10T03:11:02Z", "type": "event", "subtype": "system",
         "logid": "0100020099", "action": "interface-stat-change",
         "devname": _NOC_DEVICE, "level": "warning",
         "msg": "Interface wan1 status changed to down"},
        {"itime": "2026-06-10T03:05:40Z", "type": "event", "subtype": "vpn",
         "logid": "0101037129", "action": "tunnel-down",
         "devname": _NOC_DEVICE, "level": "error",
         "msg": "IPsec tunnel HQ-BRANCH04 went down"},
    ]
    return {"data": rows}


def _siem_execute_api_request(params: dict) -> Any:
    """The FortiSIEM pub/v2 event-query engine (submit → progress → results).

    Every first-class SIEM pivot the triage tools expose (`siem_search`,
    `siem_raw_query`, …) is implemented as three `execute_api_request` calls
    against `/rest/pub/v2/query/…`, NOT as the `search_events` op above. With
    no entry here they fell through to :func:`_generic`, whose envelope carries
    no `queryId` -- so offline every SIEM pivot **submitted three times, slept
    between each, and came back `no_query_id`**. That is the third instance of
    the harness-gap-wearing-an-agent-failure shape (see the sim `connectors`
    API and the record surface): eight dead calls across the five `invest_*`
    fixtures in run 20260813T211826Z, each one charged to the agent's tool
    budget and each one costing it a hunt pivot.

    The engine answers **successfully and emptily**: a real queryId, progress
    100, zero events. Deliberate -- the fixture bundles carry a record surface
    (alerts/incidents) and no event table, so there is no captured SIEM
    evidence to serve. Synthesizing rows from the where-clause would hand the
    agent fabricated confirmation for any indicator it asked about, which is a
    worse lie than an empty window. "The query ran and matched nothing" is a
    real outcome an analyst gets often, and it terminates instead of spiraling.
    Bind an events table to a bundle and serve it here when one is captured.
    """
    endpoint = str((params or {}).get("endpoint") or "")
    if "query/progress" in endpoint:
        return {"progress": 100}
    if "query/events/results" in endpoint:
        return {"events": []}
    if "query/eventQuery" in endpoint:
        # Stable per-payload id, so a submit/poll/fetch triple is traceable and
        # two different queries never collide on one id.
        payload = (params or {}).get("payload") or {}
        import hashlib as _hashlib
        import json as _json
        digest = _hashlib.sha256(
            _json.dumps(payload, sort_keys=True, default=str).encode()
        ).hexdigest()[:12]
        return {"queryId": f"sim-{digest}"}
    return _generic("fortinet-fortisiem", "execute_api_request", params or {})


#: The simulated FortiEDR console sits this far from UTC. FortiEDR reports
#: event and collector times in the console's local zone with no offset field.
EDR_CONSOLE_OFFSET_H = -6


def _edr_local(minutes_ago: int = 0) -> str:
    from datetime import datetime, timedelta, timezone
    t = (datetime.now(timezone.utc).replace(tzinfo=None)
         + timedelta(hours=EDR_CONSOLE_OFFSET_H, minutes=-minutes_ago))
    return t.strftime("%Y-%m-%d %H:%M:%S")


def _edr_collectors(params: dict) -> Any:
    return [{"id": 1, "name": "ubuntu", "ipAddress": "198.51.100.77",
             "state": "Running", "lastSeenTime": _edr_local(3),
             "operatingSystem": "Ubuntu 22.04", "osFamily": "Linux",
             "collectorGroupName": "Servers", "organization": "Default",
             "version": "5.2.0"}]


def _edr_events(params: dict) -> Any:
    return [{"eventId": 1001, "device": "ubuntu", "firstSeen": _edr_local(90),
             "lastSeen": _edr_local(60), "action": "Block",
             "rules": ["Malicious File Execution"], "severity": "High"},
            {"eventId": 1002, "device": "ubuntu", "firstSeen": _edr_local(30),
             "lastSeen": _edr_local(20), "action": "Log",
             "rules": ["Suspicious Script"], "severity": "Medium"}]


_EXECUTE: dict[tuple[str, str], Callable[[dict], Any]] = {
    ("fortinet-fortisiem", "get_ip_context"): _siem_ip_context,
    ("fortinet-fortisiem", "get_host_context"): _siem_host_context,
    ("fortinet-fortisiem", "get_user_context"): _siem_user_context,
    ("fortinet-fortisiem", "search_events"): _siem_search_events,
    ("fortinet-fortisiem", "execute_api_request"): _siem_execute_api_request,
    ("fortinet-fortisiem", "get_incidents"): _siem_incidents,
    ("virustotal", "query_ip"): _vt_query_ip,
    ("shodan", "host_information"): _shodan_host,
    ("shodan", "query_ip"): _shodan_host,
    ("abuseipdb", "check_ip"): _abuseipdb,
    ("fortigate-firewall", "block_ip_new"): _firewall_block_ip,
    ("fortigate-firewall", "block_ip"): _firewall_block_ip,
    ("fortinet-fortimanager-json-rpc", "json_rpc_get"): _fmg_json_rpc_get,
    ("fortinet-fortianalyzer", "start_and_fetch_bulk_device_logs"):
        _faz_device_logs,
    ("fortinet-fortiedr", "get_collector_list"): _edr_collectors,
    ("fortinet-fortiedr", "get_event_list_extended"): _edr_events,
}


def _generic(connector: str, op: str, params: dict) -> Any:
    return {"ok": True, "simulated": True, "connector": connector,
            "operation": op, "params": params,
            "note": "no specific sim fixture; generic ok envelope"}


def execute(connector: Any, op: Any, params: dict) -> Any:
    fn = _EXECUTE.get((connector, op))
    if fn is not None:
        return fn(params or {})
    return _generic(connector, op, params or {})

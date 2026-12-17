"""Collection-level readiness (the `readiness:` block).

A playbook collection declares what must be true before it works: the
connectors it calls have a configuration, a system setting is on, a record
exists, a setting has been changed from its example value, and so on. The
Playbook Control Panel widget checks these on the box and offers the fix.

Like ``settings:``, the declaration is compiled onto the box as a carrier var,
``_readiness``, on every Configuration step of the collection. The widget reads
it from the step it already loads, with no repo access.

Wire shape (the value of ``_readiness``, a JSON-encoded string)::

    {"v": 1,
     "connectors": [
        {"name": "fortisase", "version": "1.2.0", "configs": ["prod-east"]},
        {"name": "email", "version": null, "configs": []}],
     "checks": [
        {"id": "taxii_on", "kind": "system_setting", "label": "TAXII server enabled",
         "setting": "taxii", "path": "status.enabled", "equals": true, "fix": "link"},
        ...]}

``connectors`` is derived (``connectors: auto``) or explicit (``connectors:
[...]``); ``version`` is the catalog version the compiler stamped on the
collection's connector steps (``null`` when none), and ``configs`` are the named
connector configurations the steps pin, sorted. ``checks`` keeps the authored
order and carries every key the author wrote, plus ``expect: "ok"`` on each
``connector_action`` check.

Authors never write ``_readiness``; the compiler owns it. Keys starting with
``_`` are metadata and are excluded from settings drift checks.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .errors import CompileError, ErrorCode
from .ir import Readiness
from .settings import is_configuration_step, public_vars, step_vars

READINESS_VAR = "_readiness"
READINESS_VERSION = 1
CHECK_KINDS = ("system_setting", "record_exists", "setting_changed",
               "connector_action", "manual")
COSTS = ("fast", "slow")
# Built-in FortiSOAR connectors that need no configuration. `connectors: auto`
# leaves them out; an explicit `connectors:` list may still name them.
BUILTIN_CONNECTORS = frozenset({"code-snippet", "cyops_utilities"})

_ID_RE = re.compile(r"^[a-z0-9_]+$")
_TOP_KEYS = frozenset({"connectors", "checks"})
_COMMON_KEYS = frozenset({"id", "kind", "label", "help", "after", "fix", "cost", "group"})
_KIND_FIELDS = {
    "system_setting": frozenset({"setting", "path", "equals"}),
    "record_exists": frozenset({"module", "where", "min"}),
    "setting_changed": frozenset({"setting", "not"}),
    "connector_action": frozenset({"connector", "operation", "params", "expect"}),
    "manual": frozenset(),
}
_KIND_REQUIRED = {
    "system_setting": ("setting", "path", "equals"),
    "record_exists": ("module",),
    "setting_changed": ("setting", "not"),
    "connector_action": ("connector", "operation"),
    "manual": (),
}


def _err(message: str, path: str, code: ErrorCode = ErrorCode.BAD_VALUE) -> CompileError:
    return CompileError(code=code, message=message, path=path,
                        check="value_readiness" if code is ErrorCode.BAD_VALUE else None)


# ---------------------------------------------------------------------------
# Authoring: parse and validate the `readiness:` block
# ---------------------------------------------------------------------------

def _config_var_names(playbooks: list[Any]) -> set[str]:
    names: set[str] = set()
    for pb in playbooks:
        for st in pb.steps:
            if is_configuration_step(st):
                names.update(public_vars(step_vars(st)))
    return names


def _check_fix(fix: Any, path: str, pb_names: set[str], errors: list[CompileError]) -> bool:
    if fix == "link":
        return True
    if isinstance(fix, dict) and len(fix) == 1:
        (key, val), = fix.items()
        if key == "run":
            if not isinstance(val, str) or val not in pb_names:
                errors.append(_err(
                    f"fix.run names {val!r}, which is not a playbook in this collection",
                    f"{path}.fix.run"))
                return False
            return True
        if key == "url":
            if not isinstance(val, str) or not (val.startswith("/") or val.startswith("#/")) \
                    or val.startswith("//"):
                errors.append(_err("fix.url must be an in-app path such as \"/modules/alerts\"",
                                   f"{path}.fix.url"))
                return False
            return True
    errors.append(_err(
        "fix must be \"link\", {run: <playbook name>} or {url: \"#/...\"}",
        f"{path}.fix"))
    return False


def _check_after_cycles(checks: list[dict[str, Any]], errors: list[CompileError]) -> None:
    ids = {c["id"] for c in checks}
    parent = {c["id"]: c["after"] for c in checks if "after" in c}
    for c in checks:
        if "after" in c and c["after"] not in ids:
            errors.append(_err(
                f"check {c['id']!r}: after names unknown check {c['after']!r}",
                f"readiness.checks.{c['id']}.after"))
    for start in parent:
        cur, seen = start, {start}
        while cur in parent:
            cur = parent[cur]
            if cur == start:
                errors.append(_err(
                    f"checks form a cycle through {start!r} (after: must not loop)",
                    f"readiness.checks.{start}.after"))
                break
            if cur in seen:
                break
            seen.add(cur)


def _parse_check(i: int, item: Any, pb_names: set[str], cfg_vars: set[str],
                 errors: list[CompileError]) -> dict[str, Any] | None:
    path = f"readiness.checks[{i}]"
    if not isinstance(item, dict):
        errors.append(_err("check must be a mapping", path))
        return None
    ok = True
    cid = item.get("id")
    if "id" not in item:
        errors.append(_err("check is missing required key id", path, ErrorCode.MISSING_FIELD))
        return None
    if not isinstance(cid, str) or not _ID_RE.match(cid):
        errors.append(_err("check id must match [a-z0-9_]+", f"{path}.id"))
        return None
    path = f"readiness.checks.{cid}"
    kind = item.get("kind")
    if "kind" not in item:
        errors.append(_err(f"check {cid!r} is missing required key kind", path,
                           ErrorCode.MISSING_FIELD))
        return None
    if kind not in CHECK_KINDS:
        errors.append(_err(f"check {cid!r}: kind must be one of {', '.join(CHECK_KINDS)}",
                           f"{path}.kind"))
        return None
    if "label" not in item:
        errors.append(_err(f"check {cid!r} is missing required key label", path,
                           ErrorCode.MISSING_FIELD))
        ok = False
    label = item.get("label")
    if "label" in item and (not isinstance(label, str) or not label.strip()):
        errors.append(_err(f"check {cid!r}: label must be a non-empty string", f"{path}.label"))
        ok = False
    allowed = _COMMON_KEYS | _KIND_FIELDS[kind]
    unknown = sorted(str(k) for k in item if k not in allowed)
    if unknown:
        errors.append(_err(
            f"check {cid!r} ({kind}): unknown key(s) {', '.join(unknown)}; allowed: "
            f"{', '.join(sorted(allowed))}", path))
        ok = False
    for req in _KIND_REQUIRED[kind]:
        if req not in item:
            errors.append(_err(f"check {cid!r} ({kind}) is missing required key {req}",
                               path, ErrorCode.MISSING_FIELD))
            ok = False
    help_ = item.get("help")
    if help_ is not None and not isinstance(help_, str):
        errors.append(_err(f"check {cid!r}: help must be a string", f"{path}.help"))
        ok = False
    after = item.get("after")
    if after is not None and (not isinstance(after, str) or not _ID_RE.match(after)):
        errors.append(_err(f"check {cid!r}: after must name a check id", f"{path}.after"))
        ok = False
    group = item.get("group")
    if group is not None and (not isinstance(group, str) or not group.strip()):
        errors.append(_err(f"check {cid!r}: group must be a non-empty string", f"{path}.group"))
        ok = False
    cost = item.get("cost")
    if cost is not None and cost not in COSTS:
        errors.append(_err(f"check {cid!r}: cost must be fast or slow", f"{path}.cost"))
        ok = False
    if "fix" in item and not _check_fix(item["fix"], path, pb_names, errors):
        ok = False

    out: dict[str, Any] = {"id": cid, "kind": kind, "label": label}
    if help_ is not None:
        out["help"] = help_
    if after is not None:
        out["after"] = after
    if group is not None:
        out["group"] = group
    if "fix" in item:
        out["fix"] = item["fix"]
    if cost is not None:
        out["cost"] = cost

    if kind == "system_setting":
        for k in ("setting", "path"):
            if k in item and (not isinstance(item[k], str) or not item[k]):
                errors.append(_err(f"check {cid!r}: {k} must be a non-empty string", f"{path}.{k}"))
                ok = False
        if "setting" in item:
            out["setting"] = item["setting"]
        if "path" in item:
            out["path"] = item["path"]
        if "equals" in item:
            out["equals"] = item["equals"]
    elif kind == "record_exists":
        if "module" in item:
            if not isinstance(item["module"], str) or not item["module"]:
                errors.append(_err(f"check {cid!r}: module must be a non-empty string",
                                   f"{path}.module"))
                ok = False
            out["module"] = item["module"]
        if "where" in item:
            if not isinstance(item["where"], dict) or not item["where"]:
                errors.append(_err(f"check {cid!r}: where must be a non-empty mapping of field: value",
                                   f"{path}.where"))
                ok = False
            out["where"] = item["where"]
        if "min" in item:
            m = item["min"]
            if isinstance(m, bool) or not isinstance(m, int) or m < 1:
                errors.append(_err(f"check {cid!r}: min must be a whole number of 1 or more",
                                   f"{path}.min"))
                ok = False
            out["min"] = m
    elif kind == "setting_changed":
        setting = item.get("setting")
        if "setting" in item:
            if not isinstance(setting, str) or setting not in cfg_vars:
                errors.append(_err(
                    f"check {cid!r}: setting {setting!r} is not a Configuration var of this "
                    f"collection (a setting: or a var of a Configuration step)",
                    f"{path}.setting"))
                ok = False
            out["setting"] = setting
        if "not" in item:
            vals = item["not"]
            if not isinstance(vals, list) or not vals:
                errors.append(_err(f"check {cid!r}: not must be a non-empty list of values",
                                   f"{path}.not"))
                ok = False
            out["not"] = vals
    elif kind == "connector_action":
        for k in ("connector", "operation"):
            if k in item and (not isinstance(item[k], str) or not item[k]):
                errors.append(_err(f"check {cid!r}: {k} must be a non-empty string", f"{path}.{k}"))
                ok = False
            if k in item:
                out[k] = item[k]
        if "params" in item:
            if not isinstance(item["params"], dict):
                errors.append(_err(f"check {cid!r}: params must be a mapping", f"{path}.params"))
                ok = False
            out["params"] = item["params"]
        expect = item.get("expect", "ok")
        if expect != "ok":
            errors.append(_err(f"check {cid!r}: expect must be ok", f"{path}.expect"))
            ok = False
        out["expect"] = "ok"

    try:
        json.dumps(out)
    except (TypeError, ValueError):
        errors.append(_err(
            f"check {cid!r}: values must be plain strings, numbers, booleans, lists or mappings",
            path))
        ok = False
    return out if ok else None


def parse_readiness(raw: Any, playbooks: list[Any], errors: list[CompileError]) -> Readiness | None:
    """Validate the `readiness:` block. Returns None when the block is absent.

    Also rejects an author-written ``_readiness`` var on a Configuration step,
    whether or not a block is declared, because the compiler owns that var.
    """
    for pb in playbooks:
        for st in pb.steps:
            if is_configuration_step(st) and READINESS_VAR in step_vars(st):
                errors.append(_err(
                    f"{READINESS_VAR} is reserved; the compiler writes it from readiness:",
                    f"playbooks.{pb.name}.Configuration"))
    if raw is None:
        return None
    if not isinstance(raw, dict):
        errors.append(_err("readiness must be a mapping with connectors: and checks:", "readiness"))
        return None
    ok = True
    unknown = sorted(str(k) for k in raw if k not in _TOP_KEYS)
    if unknown:
        errors.append(_err(f"unknown readiness key(s) {', '.join(unknown)}; allowed: "
                           f"{', '.join(sorted(_TOP_KEYS))}", "readiness"))
        ok = False

    connectors: list[str] | None = None
    conn_raw = raw.get("connectors", "auto")
    if conn_raw == "auto":
        connectors = None
    elif conn_raw == "none":
        connectors = []
    elif isinstance(conn_raw, list) and all(isinstance(c, str) and c for c in conn_raw):
        if len(set(conn_raw)) != len(conn_raw):
            errors.append(_err("readiness.connectors lists a connector twice", "readiness.connectors"))
            ok = False
        connectors = list(conn_raw)
    else:
        errors.append(_err("readiness.connectors must be auto, none, or a list of connector names",
                           "readiness.connectors"))
        ok = False

    checks_raw = raw.get("checks") or []
    if not isinstance(checks_raw, list):
        errors.append(_err("readiness.checks must be a list of check mappings", "readiness.checks"))
        return None

    pb_names = {pb.name for pb in playbooks}
    cfg_vars = _config_var_names(playbooks)
    checks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, item in enumerate(checks_raw):
        parsed = _parse_check(i, item, pb_names, cfg_vars, errors)
        if parsed is None:
            ok = False
            continue
        if parsed["id"] in seen:
            errors.append(_err(f"duplicate check id {parsed['id']!r}",
                               f"readiness.checks[{i}].id"))
            ok = False
            continue
        seen.add(parsed["id"])
        checks.append(parsed)
    _check_after_cycles(checks, errors)

    if not any(is_configuration_step(st) for pb in playbooks for st in pb.steps):
        errors.append(_err(
            "readiness needs a Configuration step (a set_variable step named Configuration) "
            "in this collection to carry it",
            "readiness", ErrorCode.MISSING_FIELD))
        ok = False
    if not ok:
        return None
    return Readiness(connectors=connectors, checks=checks)


# ---------------------------------------------------------------------------
# Compile: derive the connector list and write the carrier
# ---------------------------------------------------------------------------

def _connector_name(step: Any) -> str | None:
    if getattr(step, "type", None) == "set_variable":
        return None
    args = getattr(step, "arguments", None)
    if not isinstance(args, dict):
        return None
    name = args.get("connector")
    return name if isinstance(name, str) and name else None


def derive_connectors(playbooks: list[Any]) -> list[str]:
    """Every distinct connector a playbook step calls, sorted, built-ins left out."""
    names = {n for pb in playbooks for st in pb.steps
             if (n := _connector_name(st)) and n not in BUILTIN_CONNECTORS}
    return sorted(names)


def _version_key(v: str) -> tuple:
    parts = []
    for p in re.split(r"[.+-]", v):
        parts.append((0, int(p), "") if p.isdigit() else (1, 0, p))
    return tuple(parts)


def _connector_entries(playbooks: list[Any], names: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for name in names:
        configs: set[str] = set()
        versions: set[str] = set()
        for pb in playbooks:
            for st in pb.steps:
                if _connector_name(st) != name:
                    continue
                cfg = st.arguments.get("config")
                if isinstance(cfg, str) and cfg:
                    configs.add(cfg)
                ver = st.arguments.get("version")
                if isinstance(ver, str) and ver:
                    versions.add(ver)
        version = max(versions, key=_version_key) if versions else None
        out.append({"name": name, "version": version, "configs": sorted(configs)})
    return out


def attach_readiness(playbooks: list[Any], readiness: Readiness | None,
                     errors: list[CompileError]) -> None:
    """Write the ``_readiness`` carrier on every Configuration step.

    Runs after the resolver, so connector steps already carry the catalog
    ``version`` the compiler stamped. Mutates the IR; no errors are added.
    """
    if readiness is None:
        return
    names = readiness.connectors if readiness.connectors is not None else derive_connectors(playbooks)
    payload = json.dumps(
        {"v": READINESS_VERSION,
         "connectors": _connector_entries(playbooks, names),
         "checks": [dict(c) for c in readiness.checks]},
        separators=(",", ":"), ensure_ascii=False)
    for pb in playbooks:
        for st in pb.steps:
            if not is_configuration_step(st):
                continue
            # The resolver has already flattened the step's vars into a plain map,
            # so the carrier goes in as a flat key.
            st.arguments[READINESS_VAR] = payload


# ---------------------------------------------------------------------------
# Decompile: read the carrier back
# ---------------------------------------------------------------------------

def read_readiness(value: Any) -> dict[str, Any] | None:
    """The decoded ``_readiness`` document (str JSON or dict), or None."""
    doc = value
    if isinstance(value, str):
        try:
            doc = json.loads(value)
        except ValueError:
            return None
    if not isinstance(doc, dict) or not isinstance(doc.get("checks", []), list):
        return None
    return doc


def readiness_from_carriers(carriers: list[Any], playbooks: list[Any]) -> Readiness | None:
    """Rebuild the authored ``readiness:`` block from the carriers.

    The carriers are identical on every Configuration step, so the first one
    that decodes is used. The connector list collapses to ``auto`` when it equals
    the list the playbooks derive; the version and configs are not authored, so
    they are not kept (the compiler derives them again).
    """
    doc = next((d for d in (read_readiness(c) for c in carriers) if d is not None), None)
    if doc is None:
        return None
    names = [c["name"] for c in doc.get("connectors", []) if isinstance(c, dict) and isinstance(c.get("name"), str)]
    derived = derive_connectors(playbooks)
    if names == derived:
        connectors = None
    else:
        connectors = list(names)
    checks: list[dict[str, Any]] = []
    for c in doc.get("checks", []):
        if not isinstance(c, dict):
            continue
        entry = dict(c)
        if entry.get("kind") == "connector_action" and entry.get("expect") == "ok":
            entry.pop("expect")
        checks.append(entry)
    return Readiness(connectors=connectors, checks=checks)


def readiness_to_yaml(r: Readiness) -> dict[str, Any]:
    """The authored form of the block (defaults omitted where they read cleanly)."""
    if r.connectors is None:
        conn: Any = "auto"
    elif not r.connectors:
        conn = "none"
    else:
        conn = list(r.connectors)
    out: dict[str, Any] = {"connectors": conn}
    if r.checks:
        out["checks"] = [dict(c) for c in r.checks]
    return out

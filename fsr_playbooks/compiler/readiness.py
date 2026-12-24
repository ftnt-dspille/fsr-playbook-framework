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
``connector_action`` check that names no other.

A collection that holds several use cases also carries ``useCases`` (what the
setup wizard offers, and the playbooks and schedules each one switches on).
Checks and connectors then carry ``useCase`` tags. Without use cases neither key
is written, so older documents keep their exact shape.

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
               "global_variable", "role_permission", "connector_action", "manual")
GRANTS = ("create", "read", "update", "delete", "execute")
OVERVIEW_TABS = ("readiness", "overview", "settings", "actions", "runs", "records",
                 "inputs", "history")
OVERVIEW_TONES = ("ok", "warn", "bad")
COLLECTION_REF = "collection:"
COSTS = ("fast", "slow")
# Built-in FortiSOAR connectors that need no configuration. `connectors: auto`
# leaves them out; an explicit `connectors:` list may still name them.
BUILTIN_CONNECTORS = frozenset({"code-snippet", "cyops_utilities"})

_ID_RE = re.compile(r"^[a-z0-9_-]+$")
_UC_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_TOP_KEYS = frozenset({"connectors", "checks", "useCases"})
_USE_CASE_KEYS = frozenset({"id", "label", "summary", "default", "requires", "playbooks",
                            "schedules", "overview"})
_OVERVIEW_KEYS = frozenset({"metrics", "actions", "steps"})
_COMMON_KEYS = frozenset({"id", "kind", "label", "help", "after", "fix", "cost", "group", "useCase"})
_KIND_FIELDS = {
    "system_setting": frozenset({"setting", "path", "equals"}),
    "record_exists": frozenset({"module", "where", "min"}),
    "setting_changed": frozenset({"setting", "not"}),
    "global_variable": frozenset({"name", "not", "starts"}),
    "role_permission": frozenset({"role", "module", "grants"}),
    "connector_action": frozenset({"connector", "operation", "params", "expect"}),
    "manual": frozenset(),
}
_KIND_REQUIRED = {
    "system_setting": ("setting", "path", "equals"),
    "record_exists": ("module",),
    "setting_changed": ("setting", "not"),
    "global_variable": ("name",),
    "role_permission": ("role", "module"),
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


def _is_text(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _is_text_list(v: Any) -> bool:
    return isinstance(v, list) and all(_is_text(x) for x in v)


def _check_keys(item: dict[str, Any], allowed: frozenset[str], what: str, path: str,
                errors: list[CompileError]) -> bool:
    unknown = sorted(str(k) for k in item if k not in allowed)
    if unknown:
        errors.append(_err(f"{what}: unknown key(s) {', '.join(unknown)}; allowed: "
                           f"{', '.join(sorted(allowed))}", path))
    return not unknown


def _parse_tags(raw: Any, what: str, path: str, uc_ids: set[str],
                errors: list[CompileError]) -> str | list[str] | None:
    """A ``useCase`` tag: one use case id or a list of them, each declared in useCases."""
    ids = [raw] if isinstance(raw, str) else raw
    if not ids or not _is_text_list(ids):
        errors.append(_err(f"{what}: useCase must be a use case id or a list of them", path))
        return None
    ghosts = [i for i in ids if i not in uc_ids]
    if ghosts:
        errors.append(_err(f"{what}: useCase names unknown use case(s) {', '.join(ghosts)}", path))
        return None
    return raw


def _parse_overview(raw: Any, what: str, path: str, errors: list[CompileError]) -> bool:
    """Validate a use case's ``overview`` (metrics, actions, steps). It is carried as written."""
    if not isinstance(raw, dict):
        errors.append(_err(f"{what}: overview must be a mapping", path))
        return False
    ok = _check_keys(raw, _OVERVIEW_KEYS, f"{what} overview", path, errors)

    def bad(message: str, at: str) -> None:
        nonlocal ok
        errors.append(_err(f"{what} overview: {message}", at))
        ok = False

    for key in ("metrics", "actions", "steps"):
        if key in raw and not isinstance(raw[key], list):
            bad(f"{key} must be a list", f"{path}.{key}")
            return False
    for i, m in enumerate(raw.get("metrics", [])):
        at = f"{path}.metrics[{i}]"
        if not isinstance(m, dict) or not _is_text(m.get("label")) or not _is_text(m.get("module")):
            bad("a metric needs a label and a module", at)
            continue
        ok = _check_keys(m, frozenset({"label", "module", "filters", "tone"}), f"{what} metric",
                         at, errors) and ok
        if "tone" in m and m["tone"] not in OVERVIEW_TONES:
            bad(f"tone must be one of {', '.join(OVERVIEW_TONES)}", f"{at}.tone")
        filters = m.get("filters", [])
        if not isinstance(filters, list) or not all(
                isinstance(f, dict) and _is_text(f.get("field")) and "value" in f
                and set(f) <= {"field", "operator", "value"} for f in filters):
            bad("filters must be a list of {field, operator, value}", f"{at}.filters")
    for i, a in enumerate(raw.get("actions", [])):
        if not (_is_text(a) or (isinstance(a, dict) and _is_text(a.get("playbook"))
                                and set(a) <= {"playbook", "label"})):
            bad("an action is a playbook name or {playbook, label}", f"{path}.actions[{i}]")
    for i, s in enumerate(raw.get("steps", [])):
        at = f"{path}.steps[{i}]"
        if not isinstance(s, dict) or not _is_text(s.get("title")):
            bad("a step needs a title", at)
            continue
        ok = _check_keys(s, frozenset({"title", "text", "tab"}), f"{what} step", at, errors) and ok
        if "tab" in s and s["tab"] not in OVERVIEW_TABS:
            bad(f"tab must be one of {', '.join(OVERVIEW_TABS)}", f"{at}.tab")
    return ok


def _parse_use_cases(raw: Any, errors: list[CompileError]) -> list[dict[str, Any]] | None:
    """Validate ``useCases``. Returns the entries to carry, or None when one is wrong."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append(_err("readiness.useCases must be a list of use case mappings",
                           "readiness.useCases"))
        return None
    ok = True
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, u in enumerate(raw):
        path = f"readiness.useCases[{i}]"
        uid = u.get("id") if isinstance(u, dict) else None
        if not isinstance(uid, str) or not _UC_ID_RE.match(uid):
            errors.append(_err("a use case needs an id of letters, digits, _ or -", f"{path}.id"))
            ok = False
            continue
        if uid in seen:
            errors.append(_err(f"duplicate use case id {uid!r}", f"{path}.id"))
            ok = False
            continue
        seen.add(uid)
        what = f"use case {uid!r}"
        ok = _check_keys(u, _USE_CASE_KEYS, what, path, errors) and ok
        entry = dict(u)
        for key in ("label", "summary"):
            if key in u and not _is_text(u[key]):
                errors.append(_err(f"{what}: {key} must be a non-empty string", f"{path}.{key}"))
                ok = False
        if "default" in u:
            # YAML reads a bare on/off as a boolean; the wire value is the word.
            word = {True: "on", False: "off"}.get(u["default"]) if isinstance(u["default"], bool) \
                else u["default"]
            if word not in ("on", "off"):
                errors.append(_err(f"{what}: default must be on or off", f"{path}.default"))
                ok = False
            entry["default"] = word
        for key in ("requires", "playbooks", "schedules"):
            if key in u and not _is_text_list(u[key]):
                errors.append(_err(f"{what}: {key} must be a list of names", f"{path}.{key}"))
                ok = False
                entry.pop(key)
        if "overview" in u:
            ok = _parse_overview(u["overview"], what, f"{path}.overview", errors) and ok
        out.append(entry)
    for i, u in enumerate(out):
        for r in u.get("requires", []):
            if r not in seen or r == u["id"]:
                errors.append(_err(f"use case {u['id']!r}: requires names {r!r}, which is not "
                                   f"another use case", f"readiness.useCases[{i}].requires"))
                ok = False
    return out if ok else None


def _check_fix(fix: Any, path: str, pb_names: set[str] | None, errors: list[CompileError]) -> bool:
    if fix == "link":
        return True
    if isinstance(fix, dict) and len(fix) == 1:
        (key, val), = fix.items()
        if key == "run":
            if not _is_text(val) or (pb_names is not None and val not in pb_names):
                errors.append(_err(
                    f"fix.run names {val!r}, which is not a playbook in this collection "
                    f"or in a use case",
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


def _parse_check(i: int, item: Any, pb_names: set[str] | None, cfg_vars: set[str], uc_ids: set[str],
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
        errors.append(_err("check id must match [a-z0-9_-]+", f"{path}.id"))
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
    if "useCase" in item:
        tags = _parse_tags(item["useCase"], f"check {cid!r}", f"{path}.useCase", uc_ids, errors)
        if tags is None:
            ok = False
        else:
            out["useCase"] = tags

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
    elif kind == "global_variable":
        for k in ("name", "starts"):
            if k in item:
                if not _is_text(item[k]):
                    errors.append(_err(f"check {cid!r}: {k} must be a non-empty string", f"{path}.{k}"))
                    ok = False
                out[k] = item[k]
        if "not" in item:
            if not isinstance(item["not"], list):
                errors.append(_err(f"check {cid!r}: not must be a list of values", f"{path}.not"))
                ok = False
            out["not"] = item["not"]
    elif kind == "role_permission":
        for k in ("role", "module"):
            if k in item:
                if not _is_text(item[k]):
                    errors.append(_err(f"check {cid!r}: {k} must be a non-empty string", f"{path}.{k}"))
                    ok = False
                out[k] = item[k]
        if "grants" in item:
            g = item["grants"]
            if not g or not _is_text_list(g) or any(x not in GRANTS for x in g):
                errors.append(_err(f"check {cid!r}: grants must list any of {', '.join(GRANTS)}",
                                   f"{path}.grants"))
                ok = False
            out["grants"] = g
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
        if expect not in ("ok", "error"):
            errors.append(_err(f"check {cid!r}: expect must be ok or error", f"{path}.expect"))
            ok = False
        out["expect"] = expect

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

    use_cases = _parse_use_cases(raw.get("useCases"), errors)
    if use_cases is None:
        # The tags cannot be judged against a broken list, so report that list first.
        return None
    uc_ids = {u["id"] for u in use_cases}

    connectors: list[str] | None = None
    connector_tags: dict[str, Any] = {}
    conn_raw = raw.get("connectors", "auto")
    if isinstance(conn_raw, list):
        names: list[Any] = []
        for i, c in enumerate(conn_raw):
            if not isinstance(c, dict):
                names.append(c)
                continue
            path = f"readiness.connectors[{i}]"
            ok = _check_keys(c, frozenset({"name", "useCase"}), "connector", path, errors) and ok
            names.append(c.get("name"))
            if "useCase" in c and _is_text(c.get("name")):
                tags = _parse_tags(c["useCase"], f"connector {c['name']!r}", f"{path}.useCase",
                                   uc_ids, errors)
                if tags is None:
                    ok = False
                else:
                    connector_tags[c["name"]] = tags
        conn_raw = names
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
        errors.append(_err("readiness.connectors must be auto, none, or a list of connector names "
                           "(or {name, useCase} mappings)",
                           "readiness.connectors"))
        ok = False

    checks_raw = raw.get("checks") or []
    if not isinstance(checks_raw, list):
        errors.append(_err("readiness.checks must be a list of check mappings", "readiness.checks"))
        return None

    named = [n for u in use_cases for n in u.get("playbooks", [])]
    # A use case may take in another collection, whose playbooks are not in this file.
    pb_names = None if any(n.startswith(COLLECTION_REF) for n in named) \
        else {pb.name for pb in playbooks} | set(named)
    cfg_vars = _config_var_names(playbooks)
    checks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, item in enumerate(checks_raw):
        parsed = _parse_check(i, item, pb_names, cfg_vars, uc_ids, errors)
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
    return Readiness(connectors=connectors, checks=checks, use_cases=use_cases,
                     connector_tags=connector_tags)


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
    entries = _connector_entries(playbooks, names)
    for e in entries:
        if e["name"] in readiness.connector_tags:
            e["useCase"] = readiness.connector_tags[e["name"]]
    doc: dict[str, Any] = {"v": READINESS_VERSION, "connectors": entries}
    if readiness.use_cases:
        doc["useCases"] = readiness.use_cases
    doc["checks"] = [dict(c) for c in readiness.checks]
    payload = json.dumps(
        doc,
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
    tags = {c["name"]: c["useCase"] for c in doc.get("connectors", [])
            if isinstance(c, dict) and isinstance(c.get("name"), str) and c.get("useCase")}
    derived = derive_connectors(playbooks)
    if names == derived and not tags:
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
    use_cases = [dict(u) for u in doc.get("useCases") or [] if isinstance(u, dict)]
    return Readiness(connectors=connectors, checks=checks, use_cases=use_cases, connector_tags=tags)


def readiness_to_yaml(r: Readiness) -> dict[str, Any]:
    """The authored form of the block (defaults omitted where they read cleanly)."""
    if r.connectors is None:
        conn: Any = "auto"
    elif not r.connectors:
        conn = "none"
    else:
        conn = [{"name": n, "useCase": r.connector_tags[n]} if n in r.connector_tags else n
                for n in r.connectors]
    out: dict[str, Any] = {"connectors": conn}
    if r.use_cases:
        out["useCases"] = [dict(u) for u in r.use_cases]
    if r.checks:
        out["checks"] = [dict(c) for c in r.checks]
    return out

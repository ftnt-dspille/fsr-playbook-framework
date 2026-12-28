"""Collection-level operator settings (the `settings:` block).

A collection's settings are the knobs an operator changes from a dashboard
(thresholds, admin e-mail lists, durations). Each setting is a variable of one
or more ``Configuration`` steps: a ``set_variable`` step named ``Configuration``
in one of the collection's playbooks. Values live in those steps, so the box
is the source of truth at run time.

Compiling a collection writes the schema onto the box as a carrier var,
``_settings_schema``, on every Configuration step that carries at least one
setting. A widget reads it from the step it already loads, with no repo access.

Wire shape (the value of ``_settings_schema``, a JSON-encoded string)::

    {"v": 1, "settings": [
        {"name": "fg_critical", "kind": "integer", "label": "fg_critical",
         "min": 0, "max": 100, "read_only": false, "order": 1},
        {"name": "initial_block_seconds", "kind": "duration", "label": "...",
         "unit": "hours", "min": 1, "max": 168, "read_only": false, "order": 2},
        ...]}

Only the settings this step carries are listed. ``read_only`` is true when this
step's value is a Jinja expression (shown, never edited). ``order`` is the
position in the collection's ``settings:`` list; decompile sorts by it.

Keys starting with ``_`` are metadata, never settings: drift checks and
decompile ignore them.
"""
from __future__ import annotations

import ipaddress
import json
import re
from typing import Any

from .errors import CompileError, ErrorCode
from .ir import Setting

SCHEMA_VAR = "_settings_schema"
SCHEMA_VERSION = 1
KINDS = ("text", "textarea", "integer", "select", "ipv4", "email_list",
         "boolean", "duration")
DURATION_UNITS = ("seconds", "minutes", "hours", "days")
CONFIGURATION_STEP = "configuration"

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+$")
_ALLOWED_KEYS = frozenset({"name", "kind", "label", "tooltip", "min", "max",
                           "options", "unit", "visible_when"})
_JINJA_MARKERS = ("{{", "{%", "{#")


def is_jinja(value: Any) -> bool:
    return isinstance(value, str) and any(m in value for m in _JINJA_MARKERS)


def is_configuration_step(step: Any) -> bool:
    """A set_variable step named Configuration (case-insensitive)."""
    name = (getattr(step, "name", "") or getattr(step, "id", "") or "").strip()
    return getattr(step, "type", None) == "set_variable" and name.lower() == CONFIGURATION_STEP


def step_vars(step: Any) -> dict[str, Any]:
    """The flat {var: value} map of a set_variable step (IR form or wire form).

    The IR keeps the parser's ``arg_list`` of {name, value}; the wire form is
    already flat. Metadata keys (leading ``_``) are included here; callers that
    compare settings filter them with ``public_vars``.
    """
    args = getattr(step, "arguments", None)
    if args is None and isinstance(step, dict):
        args = step.get("arguments")
    if not isinstance(args, dict):
        return {}
    arg_list = args.get("arg_list")
    if isinstance(arg_list, list):
        return {str(it["name"]): it.get("value") for it in arg_list
                if isinstance(it, dict) and "name" in it}
    return dict(args)


def public_vars(vars_: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in vars_.items() if not str(k).startswith("_")}


# ---------------------------------------------------------------------------
# Authoring: parse and validate the `settings:` block
# ---------------------------------------------------------------------------

def parse_settings(raw: Any, errors: list[CompileError]) -> list[Setting]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append(CompileError(
            code=ErrorCode.BAD_VALUE, check="value_settings",
            message="settings must be a list of setting mappings",
            path="settings",
        ))
        return []
    out: list[Setting] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        path = f"settings[{i}]"
        if not isinstance(item, dict):
            errors.append(CompileError(code=ErrorCode.BAD_VALUE, check="value_settings",
                                       message="setting must be a mapping", path=path))
            continue
        unknown = sorted(str(k) for k in item if k not in _ALLOWED_KEYS)
        if unknown:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_settings",
                message=(f"unknown setting key(s) {', '.join(unknown)}; allowed: "
                         f"{', '.join(sorted(_ALLOWED_KEYS))}"),
                path=path))
            continue
        name = item.get("name")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_settings",
                message="setting name must be an identifier (letters, digits, _; starts with a letter)",
                path=f"{path}.name"))
            continue
        if name in seen:
            errors.append(CompileError(code=ErrorCode.BAD_VALUE, check="value_settings",
                                       message=f"duplicate setting {name!r}",
                                       path=f"{path}.name"))
            continue
        seen.add(name)
        kind = item.get("kind")
        if kind not in KINDS:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_settings",
                message=f"setting {name!r}: kind must be one of {', '.join(KINDS)}",
                path=f"{path}.kind"))
            continue
        ok = True
        label = item.get("label", name)
        if not isinstance(label, str) or not label:
            errors.append(CompileError(code=ErrorCode.BAD_VALUE, check="value_settings",
                                       message=f"setting {name!r}: label must be a non-empty string",
                                       path=f"{path}.label"))
            ok = False
        tooltip = item.get("tooltip")
        if tooltip is not None and not isinstance(tooltip, str):
            errors.append(CompileError(code=ErrorCode.BAD_VALUE, check="value_settings",
                                       message=f"setting {name!r}: tooltip must be a string",
                                       path=f"{path}.tooltip"))
            ok = False
        lo, hi = item.get("min"), item.get("max")
        if (lo is not None or hi is not None) and kind not in ("integer", "duration"):
            errors.append(CompileError(code=ErrorCode.BAD_VALUE, check="value_settings",
                                       message=f"setting {name!r}: min/max apply to integer and duration only",
                                       path=path))
            ok = False
        for bound_key, bound in (("min", lo), ("max", hi)):
            if bound is not None and (not isinstance(bound, int) or isinstance(bound, bool)):
                errors.append(CompileError(code=ErrorCode.BAD_VALUE, check="value_settings",
                                           message=f"setting {name!r}: {bound_key} must be an integer",
                                           path=f"{path}.{bound_key}"))
                ok = False
        if isinstance(lo, int) and isinstance(hi, int) and lo > hi:
            errors.append(CompileError(code=ErrorCode.BAD_VALUE, check="value_settings",
                                       message=f"setting {name!r}: min ({lo}) is above max ({hi})",
                                       path=path))
            ok = False
        options = item.get("options")
        if kind == "select":
            if (not isinstance(options, list) or not options
                    or not all(isinstance(o, str) and o for o in options)
                    or len(set(options)) != len(options)):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_settings",
                    message=f"setting {name!r}: select needs options, a non-empty list of distinct strings",
                    path=f"{path}.options"))
                ok = False
        elif options is not None:
            errors.append(CompileError(code=ErrorCode.BAD_VALUE, check="value_settings",
                                       message=f"setting {name!r}: options apply to select only",
                                       path=f"{path}.options"))
            ok = False
        unit = item.get("unit")
        if kind == "duration":
            if unit not in DURATION_UNITS:
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_settings",
                    message=f"setting {name!r}: duration needs unit: {' | '.join(DURATION_UNITS)}",
                    path=f"{path}.unit"))
                ok = False
        elif unit is not None:
            errors.append(CompileError(code=ErrorCode.BAD_VALUE, check="value_settings",
                                       message=f"setting {name!r}: unit applies to duration only",
                                       path=f"{path}.unit"))
            ok = False
        vw = item.get("visible_when")
        if vw is not None:
            if (not isinstance(vw, dict) or set(vw) != {"setting", "equals"}
                    or not isinstance(vw.get("setting"), str)):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_settings",
                    message=f"setting {name!r}: visible_when must be {{setting: <name>, equals: <value>}}",
                    path=f"{path}.visible_when"))
                ok = False
        if not ok:
            continue
        out.append(Setting(
            name=name, kind=kind, label=label, tooltip=tooltip,
            min=lo, max=hi,
            options=[str(o) for o in options] if kind == "select" and isinstance(options, list) else None,
            unit=unit if kind == "duration" else None,
            visible_when=dict(vw) if vw else None,
            order=len(out) + 1,
        ))
    names = {s.name for s in out}
    for s in out:
        if s.visible_when and s.visible_when["setting"] not in names:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_settings",
                message=(f"setting {s.name!r}: visible_when names unknown setting "
                         f"{s.visible_when['setting']!r}"),
                path=f"settings.{s.name}.visible_when"))
    return out


def check_value(setting: Setting, value: Any) -> str | None:
    """Why a literal value does not fit the setting's kind, or None.

    Jinja expressions are not checked: they are evaluated on the box.
    """
    if is_jinja(value):
        return None
    k = setting.kind
    if k in ("text", "textarea"):
        return None if isinstance(value, str) else "must be a string"
    if k == "boolean":
        return None if isinstance(value, bool) else "must be true or false"
    if k in ("integer", "duration"):
        if not isinstance(value, int) or isinstance(value, bool):
            return "must be an integer"
        if k == "duration" and value < 0:
            return "must not be negative"
        if setting.min is not None and value < setting.min:
            return f"is below min {setting.min}"
        if setting.max is not None and value > setting.max:
            return f"is above max {setting.max}"
        return None
    if k == "select":
        if value not in (setting.options or []):
            return f"must be one of {', '.join(setting.options or [])}"
        return None
    if k == "ipv4":
        try:
            ipaddress.IPv4Address(value)
        except (ValueError, TypeError):
            return "must be an IPv4 address"
        return None
    if k == "email_list":
        if not isinstance(value, list) or not all(isinstance(e, str) and _EMAIL_RE.match(e) for e in value):
            return "must be a list of e-mail addresses"
        return None
    return None


def _entry(setting: Setting, value: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": setting.name, "kind": setting.kind,
                             "label": setting.label or setting.name}
    if setting.tooltip is not None:
        entry["tooltip"] = setting.tooltip
    if setting.min is not None:
        entry["min"] = setting.min
    if setting.max is not None:
        entry["max"] = setting.max
    if setting.options is not None:
        entry["options"] = list(setting.options)
    if setting.unit is not None:
        entry["unit"] = setting.unit
    if setting.visible_when is not None:
        entry["visible_when"] = dict(setting.visible_when)
    entry["read_only"] = is_jinja(value)
    entry["order"] = setting.order
    return entry


def attach_settings(playbooks: list[Any], settings: list[Setting],
                    errors: list[CompileError]) -> None:
    """Validate settings against the Configuration steps and write the carrier.

    Mutates the IR: each Configuration step that carries a setting gets a
    ``_settings_schema`` var, and literal values are type-checked. Errors are
    appended, never raised.
    """
    if not settings:
        return
    config_steps = [(pb, s) for pb in playbooks for s in pb.steps if is_configuration_step(s)]
    carriers: dict[int, list[tuple[Setting, Any]]] = {}
    for i, setting in enumerate(settings):
        found = False
        for pb, step in config_steps:
            vars_ = step_vars(step)
            if setting.name not in vars_:
                continue
            found = True
            value = vars_[setting.name]
            carriers.setdefault(id(step), []).append((setting, value))
            problem = check_value(setting, value)
            if problem:
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_settings",
                    message=(f"playbook {pb.name!r} Configuration: setting "
                             f"{setting.name!r} {problem} (got {value!r})"),
                    path=f"playbooks.{pb.name}.Configuration.{setting.name}"))
        if not found:
            errors.append(CompileError(
                code=ErrorCode.MISSING_FIELD,
                message=(f"setting {setting.name!r} is not a var of any Configuration "
                         f"step (a set_variable step named Configuration) in this collection"),
                path=f"settings[{i}]"))
    for pb, step in config_steps:
        args = step.arguments
        if SCHEMA_VAR in step_vars(step):
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_settings",
                message=f"{SCHEMA_VAR} is reserved; the compiler writes it from settings:",
                path=f"playbooks.{pb.name}.Configuration"))
        pairs = carriers.get(id(step))
        if not pairs:
            continue
        pairs.sort(key=lambda p: p[0].order)
        payload = json.dumps(
            {"v": SCHEMA_VERSION, "settings": [_entry(s, v) for s, v in pairs]},
            separators=(",", ":"), ensure_ascii=False)
        arg_list = args.get("arg_list")
        if not isinstance(arg_list, list):
            arg_list = []
            args["arg_list"] = arg_list
        arg_list.append({"name": SCHEMA_VAR, "value": payload})


# ---------------------------------------------------------------------------
# Decompile: read the carrier back
# ---------------------------------------------------------------------------

def read_schema(value: Any) -> list[dict[str, Any]]:
    """The entries of one ``_settings_schema`` carrier value (str JSON or dict)."""
    doc = value
    if isinstance(value, str):
        try:
            doc = json.loads(value)
        except ValueError:
            return []
    if not isinstance(doc, dict) or not isinstance(doc.get("settings"), list):
        return []
    return [e for e in doc["settings"] if isinstance(e, dict) and isinstance(e.get("name"), str)]


def settings_from_carriers(carriers: list[Any]) -> list[Setting]:
    """Union the carriers of every Configuration step into collection settings,
    in ``order``. ``read_only`` is derived per value and is not kept."""
    merged: dict[str, dict[str, Any]] = {}
    for carrier in carriers:
        for e in read_schema(carrier):
            merged.setdefault(e["name"], e)
    out: list[Setting] = []
    for e in sorted(merged.values(), key=lambda x: (x.get("order") or 0, x["name"])):
        out.append(Setting(
            name=e["name"], kind=e.get("kind", "text"),
            label=e.get("label") or e["name"], tooltip=e.get("tooltip"),
            min=e.get("min"), max=e.get("max"), options=e.get("options"),
            unit=e.get("unit"), visible_when=e.get("visible_when"),
            order=len(out) + 1,
        ))
    return out


def setting_to_yaml(s: Setting) -> dict[str, Any]:
    """The authored form of one setting (defaults omitted, so it reads cleanly)."""
    out: dict[str, Any] = {"name": s.name, "kind": s.kind}
    if s.label and s.label != s.name:
        out["label"] = s.label
    if s.tooltip is not None:
        out["tooltip"] = s.tooltip
    if s.min is not None:
        out["min"] = s.min
    if s.max is not None:
        out["max"] = s.max
    if s.options is not None:
        out["options"] = list(s.options)
    if s.unit is not None:
        out["unit"] = s.unit
    if s.visible_when is not None:
        out["visible_when"] = dict(s.visible_when)
    return out

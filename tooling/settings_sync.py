"""Box <-> YAML sync for collection settings (Configuration-step vars).

The box is the source of truth at run time: operators edit Configuration
values from a dashboard. A push that would overwrite those values from a YAML
that does not know about them is refused (the drift guard in ``cli.cmd_push``).
These helpers compare the two sides and rewrite the YAML from the box while
keeping its comments (ruamel round-trip, as ``compiler/visual_model.py`` does).

Only Configuration-step vars take part. Keys starting with ``_`` (such as the
``_settings_schema`` carrier) are metadata and never compared.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass
from typing import Any

from fsr_playbooks.compiler.ir import Collection
from fsr_playbooks.compiler.settings import (
    is_configuration_step,
    public_vars,
    step_vars,
)

SET_VARIABLE_UUID = "04d0cf46-b6a8-42c4-8683-60a7eaa69e8f"

# The box stores integer and duration settings as JSON numbers; the widget and
# older writes may hold them as the string "2". Both are the same setting, so
# the drift guard and pull-settings compare them as equal and write the YAML's
# type (an unquoted int). Other kinds compare as they are.
_NUMERIC_KINDS = frozenset({"integer", "duration"})
_INT_RE = re.compile(r"-?\d+")


def setting_kinds(coll: Collection) -> dict[str, str]:
    """{setting name: kind} from the collection's ``settings:`` block."""
    return {s.name: s.kind for s in (coll.settings or [])}


def typed_value(value: Any, kind: str | None) -> Any:
    """The value as the setting's kind stores it: "2" -> 2 for integer and duration."""
    if isinstance(value, str):
        t = value.strip()
        if kind in _NUMERIC_KINDS and _INT_RE.fullmatch(t):
            return int(t)
        if kind == "boolean" and t.lower() in ("true", "false"):
            return t.lower() == "true"
    return value


def same_value(a: Any, b: Any, kind: str | None = None) -> bool:
    """True when two values of one setting are the same. Numeric settings compare
    by number ("2" == 2); everything else compares exactly."""
    if kind in _NUMERIC_KINDS:
        return typed_value(a, kind) == typed_value(b, kind)
    return a == b


@dataclass(frozen=True)
class Drift:
    playbook: str
    var: str
    kind: str          # "changed" (both sides, different value) | "box_only" (push would drop it)
    yaml_value: Any
    box_value: Any


def yaml_config_vars(coll: Collection) -> dict[str, dict[str, Any]]:
    """{playbook name: {var: value}} for the Configuration steps of a parsed YAML."""
    out: dict[str, dict[str, Any]] = {}
    for pb in coll.playbooks:
        merged: dict[str, Any] = {}
        for step in pb.steps:
            if is_configuration_step(step):
                merged.update(public_vars(step_vars(step)))
        if merged or any(is_configuration_step(s) for s in pb.steps):
            out[pb.name] = merged
    return out


def _wire_is_set_variable(step: dict) -> bool:
    st = step.get("stepType")
    if isinstance(st, dict):
        st = st.get("@id") or st.get("uuid") or st.get("name") or ""
    if isinstance(st, str):
        return st.endswith(SET_VARIABLE_UUID) or st.endswith("SetVariable")
    args = step.get("arguments")
    return isinstance(args, dict) and "connector" not in args


def box_config_vars(coll_wire: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{playbook name: {var: value}} for the Configuration steps of a live collection
    (the envelope ``cli._fetch_live_collection`` returns)."""
    out: dict[str, dict[str, Any]] = {}
    entries = coll_wire.get("data") or []
    coll = entries[0] if entries and isinstance(entries[0], dict) else coll_wire
    for wf in coll.get("workflows") or []:
        if not isinstance(wf, dict):
            continue
        merged: dict[str, Any] = {}
        has_config = False
        steps = wf.get("steps") or []
        if isinstance(steps, dict):
            steps = list(steps.values())
        for step in steps:
            if not isinstance(step, dict):
                continue
            if str(step.get("name") or "").strip().lower() != "configuration":
                continue
            if not _wire_is_set_variable(step):
                continue
            has_config = True
            merged.update(public_vars(step_vars(step)))
        if has_config:
            out[str(wf.get("name") or "")] = merged
    return out


def diff_config_vars(yaml_vars: dict[str, dict[str, Any]],
                     box_vars: dict[str, dict[str, Any]],
                     kinds: dict[str, str] | None = None) -> list[Drift]:
    """Differences that a push would silently rewrite on the box.

    A value that differs for a var both sides know is ``changed``: the box was
    edited, or the YAML was, and the two cannot be told apart without a
    baseline, so both need an explicit choice. A var only the box has is
    ``box_only``: the YAML no longer describes the box (the push merges step
    arguments, so the var stays on the box, unreviewed). A var only the YAML
    has is not drift (the push adds it) and is not reported.
    """
    drifts: list[Drift] = []
    for pb in sorted(set(yaml_vars) & set(box_vars)):
        y, b = yaml_vars[pb], box_vars[pb]
        for var in sorted(b):
            if var in y:
                if not same_value(y[var], b[var], (kinds or {}).get(var)):
                    drifts.append(Drift(pb, var, "changed", y[var], b[var]))
            else:
                drifts.append(Drift(pb, var, "box_only", None, b[var]))
    return drifts


def format_drifts(drifts: list[Drift]) -> str:
    lines = []
    for d in drifts:
        if d.kind == "changed":
            lines.append(f"  {d.playbook} / Configuration / {d.var}: "
                         f"yaml={d.yaml_value!r}  box={d.box_value!r}")
        else:
            lines.append(f"  {d.playbook} / Configuration / {d.var}: "
                         f"only on the box (the YAML does not declare it)  box={d.box_value!r}")
    return "\n".join(lines)


def rewrite_yaml_from_box(yaml_text: str, box_vars: dict[str, dict[str, Any]],
                          kinds: dict[str, str] | None = None) -> tuple[str, int]:
    """Return (new YAML text, number of values changed), comments preserved.

    For each playbook the box knows, every box Configuration var is written
    into the YAML's Configuration step, replacing the YAML value. Vars the YAML
    lacks are added to that step's ``vars:`` mapping. Nothing else changes.
    """
    from ruamel.yaml import YAML

    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.indent(mapping=2, sequence=4, offset=2)
    doc = yaml.load(yaml_text)
    changed = 0
    for pb in doc.get("playbooks") or []:
        name = pb.get("name")
        if name not in box_vars:
            continue
        box = box_vars[name]
        config_steps = [
            st for st in pb.get("steps") or []
            if str(st.get("name") or "").strip().lower() == "configuration"
            and st.get("type") == "set_variable"
        ]
        if not config_steps:
            continue
        for var, value in box.items():
            homes = [st for st in config_steps if var in (st.get("vars") or {})]
            if not homes:
                homes = config_steps[:1]
            kind = (kinds or {}).get(var)
            for step in homes:
                if step.get("vars") is None:
                    step["vars"] = {}
                if var in step["vars"] and same_value(step["vars"][var], value, kind):
                    continue
                step["vars"][var] = typed_value(value, kind)
                changed += 1
    buf = io.StringIO()
    yaml.dump(doc, buf)
    return buf.getvalue(), changed

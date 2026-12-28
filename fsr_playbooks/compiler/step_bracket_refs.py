"""Compile-time coercion of bracket-subscript step references.

FortiSOAR exposes a step's output to Jinja under the step's underscored name,
and only the dotted attribute spelling resolves it:

    {{ vars.steps.Get_Joke.data.joke }}          -> the joke
    {{ vars.steps['Get_Joke'].data.joke }}       -> EMPTY (the raw key misses)
    {{ vars.steps['Get Joke'].data.joke }}       -> EMPTY (and rejected at compile)

Verified on a live FortiSOAR 8.0.1 run: `vars.steps.Get_Joke is defined` is True
while `vars.steps['Get_Joke'] is defined` and `vars['steps']['Get_Joke'] is
defined` are both False, and the bracket form renders an empty string into a
set_variable step. Only the step-key segment is the problem: a bracket on the
result (`vars.steps.Get_Joke['data']['joke']`) resolves fine.

The validator used to accept the underscored bracket form as correct, so the
blank value shipped without a diagnostic. This pass runs right after parsing
and rewrites every bracket step key to the dotted underscored spelling when the
key names a step in the same playbook. The author wrote the intent (read that
step), so the coercion is mechanical and warn-only: each rewrite is reported.
A key that names no step is left alone for the validator to report.
"""
from __future__ import annotations

import re
from typing import Any

from .errors import CompileError, ErrorCode
from .ir import Collection

# `vars.steps['Key']`, `vars.steps["Key"]` and the `vars['steps']['Key']` spelling.
_STEP_BRACKET_RE = re.compile(
    r"\bvars(?:\.steps|\[\s*(['\"])steps\1\s*\])\[\s*(['\"])(?P<key>[^'\"\]]+?)\2\s*\]"
)
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _step_keys(pb) -> dict[str, str]:
    """Jinja key -> step id, the same spelling FSR and the validator use
    (display name with spaces replaced by underscores, falling back to id)."""
    keys: dict[str, str] = {}
    for s in pb.steps:
        base = (s.name or s.id or "").strip()
        keys.setdefault(base.replace(" ", "_"), s.id)
    return keys


def _rewrite_string(text: str, keys: dict[str, str], step_id: str,
                    fixes: list[CompileError]) -> str:
    def _sub(m: re.Match) -> str:
        raw = m.group("key")
        fixed = raw.strip().replace(" ", "_")
        if fixed not in keys or not _IDENT_RE.fullmatch(fixed):
            return m.group(0)  # not a step here -- the validator reports it
        fixes.append(CompileError(
            code=ErrorCode.BAD_VALUE, check="value_ref", severity="warning",
            message=(f"rewrote `{m.group(0)}` → `vars.steps.{fixed}`: FSR exposes a "
                     f"step's output under its dotted underscored name; the bracket "
                     f"lookup on the raw key renders empty at runtime"),
            path=step_id,
        ))
        return f"vars.steps.{fixed}"

    return _STEP_BRACKET_RE.sub(_sub, text)


def _walk(node: Any, keys: dict[str, str], step_id: str,
          fixes: list[CompileError]) -> Any:
    if isinstance(node, dict):
        for k, v in list(node.items()):
            node[k] = _walk(v, keys, step_id, fixes)
        return node
    if isinstance(node, list):
        for i, v in enumerate(node):
            node[i] = _walk(v, keys, step_id, fixes)
        return node
    if isinstance(node, str) and "steps" in node:
        return _rewrite_string(node, keys, step_id, fixes)
    return node


def normalize_step_bracket_refs(coll: Collection) -> list[CompileError]:
    """Rewrite `vars.steps['<step>']` bracket references to `vars.steps.<step>`
    in place; return one warning per rewrite."""
    fixes: list[CompileError] = []
    for pb in coll.playbooks:
        keys = _step_keys(pb)
        for s in pb.steps:
            if isinstance(s.arguments, dict):
                _walk(s.arguments, keys, s.id, fixes)
            if isinstance(s.for_each, dict):
                _walk(s.for_each, keys, s.id, fixes)
    return fixes

"""Compile-time coercion of `| default(x) | <filter that fails on None>` to `default(x, true)`.

Jinja's `default(x)` replaces only an UNDEFINED value. A field that is present but null
stays None, and the next filter fails. Verified on FortiSOAR 8.0.1's own Jinja engine
with step data {"tags": null}:

    {{ vars.steps.Get.data.tags | default([]) | length }}        -> "object of type 'NoneType' has no len()"
    {{ vars.steps.Get.data.tags | default([], true) | length }}  -> 0

An author who writes a fallback in front of `length`, `join`, `first`, ... means "use this
when there is no value", and null is no value. So this pass adds the boolean flag when the
default feeds a filter that fails on None, and reports a warning per rewrite. With the flag,
an empty string, 0 or false is also replaced by the fallback; in front of those filters that
is the intended reading (an empty value and the empty fallback give the same result).

Only the exact trap is touched: a one-argument `default(...)`/`d(...)` directly followed by
one of the None-unsafe filters. A default with the flag already, two arguments, a
`boolean=` keyword, or followed by any other filter is left alone.
"""
from __future__ import annotations

import re
from typing import Any

from .errors import CompileError, ErrorCode
from .ir import Collection
from .jinja_traps import _NONE_UNSAFE

_JINJA_BLOCK_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.S)
# One argument: a quoted string, an empty/simple list or dict, or a bare token with no comma,
# parenthesis or quote. Anything more complex is left for the linter's warning.
_ARG = (r"'[^']*'|\"[^\"]*\"|\[[^\[\](),]*\]|\{[^{}(),]*\}|[^'\"(),\[\]{}]+?")
_RE = re.compile(
    r"(?P<head>\|\s*(?P<fn>default|d)\(\s*)(?P<arg>" + _ARG + r")(?P<tail>\s*\))"
    r"(?=\s*\|\s*(?P<next>" + "|".join(sorted(_NONE_UNSAFE, key=len, reverse=True)) + r")\b)"
)


def _rewrite_block(block: str, step_id: str, fixes: list[CompileError]) -> str:
    def _sub(m: re.Match) -> str:
        arg = m.group("arg").strip()
        fixed = f"{m.group('head')}{arg}, true{m.group('tail')}"
        fixes.append(CompileError(
            code=ErrorCode.BAD_VALUE, check="value_jinja", severity="warning",
            message=(f"rewrote `{m.group(0).strip()}` -> `{fixed.strip()}` before "
                     f"`| {m.group('next')}`: default() alone replaces only an undefined value, "
                     f"so a field that is present but null stays None and `{m.group('next')}` "
                     f"fails at run time (live: \"object of type 'NoneType' has no len()\")"),
            path=step_id,
            suggestion=f"fix the source: | {m.group('fn')}({arg}, true) | {m.group('next')}",
        ))
        return fixed

    return _RE.sub(_sub, block)


def _rewrite_string(text: str, step_id: str, fixes: list[CompileError]) -> str:
    return _JINJA_BLOCK_RE.sub(lambda b: _rewrite_block(b.group(0), step_id, fixes), text)


def _walk(node: Any, step_id: str, fixes: list[CompileError]) -> Any:
    if isinstance(node, dict):
        for k, v in list(node.items()):
            node[k] = _walk(v, step_id, fixes)
        return node
    if isinstance(node, list):
        for i, v in enumerate(node):
            node[i] = _walk(v, step_id, fixes)
        return node
    if isinstance(node, str) and ("{{" in node or "{%" in node):
        return _rewrite_string(node, step_id, fixes)
    return node


def normalize_default_null_refs(coll: Collection) -> list[CompileError]:
    """Add `, true` to a one-argument default() that feeds a None-unsafe filter; one warning per rewrite."""
    fixes: list[CompileError] = []
    for pb in coll.playbooks:
        for s in pb.steps:
            for attr in ("arguments", "for_each", "when"):
                v = getattr(s, attr, None)
                if isinstance(v, (dict, list)):
                    _walk(v, s.id, fixes)
                elif isinstance(v, str) and ("{{" in v or "{%" in v):
                    try:
                        setattr(s, attr, _rewrite_string(v, s.id, fixes))
                    except (AttributeError, TypeError):
                        pass
    return fixes

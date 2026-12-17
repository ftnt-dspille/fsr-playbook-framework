"""Compile-time coercion of uncalled dict-method names to key lookups.

Jinja resolves `a.b` by trying the Python ATTRIBUTE `b` first and only then the
item `a['b']`. Step output is a dict, and a dict has eleven public methods
(items, keys, values, get, update, pop, popitem, copy, clear, setdefault,
fromkeys). So a key that shares one of those names is unreachable with a dot:

    {{ vars.steps.List.data.items }}      -> '<built-in method items of dict object at 0x...>'
    {{ vars.steps.List.data["items"] }}   -> the list stored under "items"

Verified on a live FortiSOAR 8.0.1 run (Microsoft Graph sample "Graph Paginated
User Listing"): the dotted form stored the method's repr in a set_variable step
while 4 users came back, with no step error; the subscript form stored the 4
user objects. A loop or `| length` over the dotted form fails instead
("object of type 'builtin_function_or_method' has no len()").

An uncalled method is never useful in a template, so the author meant the key:
this pass rewrites `.name` (no call parentheses) to `["name"]` and reports a
warning for each rewrite, so the source can be fixed too. A CALLED method
(`.items()`, `.get('x')`) is left alone, as is any method on other types
(`name.upper()`): a string or list has no keys, so there is nothing to convert to.
`vars.items` is FortiSOAR's own runtime key (the for_each loop reads it) and is
never rewritten.
"""
from __future__ import annotations

import re
from typing import Any

from .errors import CompileError, ErrorCode
from .ir import Collection

# Every public method of dict -- the full set of names a dotted lookup on a dict misroutes.
DICT_METHODS = ("items", "keys", "values", "get", "update", "pop", "popitem",
                "copy", "clear", "setdefault", "fromkeys")

_JINJA_BLOCK_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.S)
# A reference rooted at vars.<x> or a loop `item`, then dotted/bracketed segments, ending in
# `.<dict method>` that is NOT followed by a call `(` or by more identifier characters.
_REF_RE = re.compile(
    r"(?P<base>\b(?:vars\.[A-Za-z_][A-Za-z0-9_]*|item)"
    r"(?:\.[A-Za-z_][A-Za-z0-9_]*|\[[^\[\]]*\])*)"
    r"\.(?P<name>" + "|".join(DICT_METHODS) + r")\b(?!\s*\()"
)


def _rewrite_block(block: str, step_id: str, fixes: list[CompileError]) -> str:
    def _sub(m: re.Match) -> str:
        base, name = m.group("base"), m.group("name")
        fixed = f'{base}["{name}"]'
        fixes.append(CompileError(
            code=ErrorCode.BAD_VALUE, check="value_jinja", severity="warning",
            message=(f"rewrote `{m.group(0)}` -> `{fixed}`: '.{name}' with no call "
                     f"resolves to the dict METHOD (Jinja tries attributes before keys), "
                     f"so it renders '<built-in method {name}>' or fails when iterated; "
                     f"the compiled playbook reads the key instead"),
            path=step_id,
            suggestion=(f"fix the source: write {fixed} for the key, or {base}.{name}() "
                        f"if you meant to call the method"),
        ))
        return fixed

    return _REF_RE.sub(_sub, block)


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


def normalize_dict_method_refs(coll: Collection) -> list[CompileError]:
    """Rewrite uncalled `.<dict method>` references to `["<name>"]` in place; one warning per rewrite."""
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

"""Compile-time rename of set_variable keys that carry a dash or a dot.

A set_variable key is a variable name, and FortiSOAR stores it verbatim:
`my-key: v` lands in the step output as `"my-key": "v"`. Jinja cannot address
such a name with attribute syntax, though. `vars.my-key` parses as the
subtraction `vars.my - key`, and `vars.a.b` walks the attribute `a` then `b`,
so neither finds the stored key. Live on FortiSOAR 8.0.1 (probe
H05): a readback of `{{ vars.my-key }}` fails the step with CS-WF-5 ("'dict
object' has no attribute 'my'"); a dotted `a.b` key reads back as an empty
value with no step error (probe H24).

The author meant the name, so this pass renames the key to its underscore
spelling (`my-key` -> `my_key`, `a.b` -> `a_b`) and rewrites every reference
to it in the same playbook: `vars.<key>` (dotted, a dotted key with further
attributes included) and `vars['<key>']`. The rewrite happens inside Jinja
blocks only, so a literal string is never changed. Each rename and each
reference rewrite is reported as a warning, so the source gets fixed too.

It refuses (a blocking error, nothing rewritten) when the rewrite is not
safe: the new name collides with another key or a reserved runtime key, two
keys map to one name, or a dotted key's first segment is itself a variable
(then `vars.a.b` is ambiguous).
"""
from __future__ import annotations

import re
from typing import Any

from .errors import CompileError, ErrorCode
from .ir import Collection, Playbook, Step
from .validator import _RESERVED_VARS_KEYS

_JINJA_BLOCK_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.S)
_BAD_KEY_CHARS = ("-", ".")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _new_name(key: str) -> str:
    return key.replace("-", "_").replace(".", "_")


def _ref_patterns(key: str, new: str) -> list[tuple[re.Pattern[str], str]]:
    """Regexes for the two reference spellings of `key`, each with its replacement."""
    esc = re.escape(key)
    # `vars.my-key` / `vars.a.b`, not a longer name (`vars.my-key2`, `vars.a.bc`).
    dotted = re.compile(r"(?<![A-Za-z0-9_.])vars\." + esc + r"(?![A-Za-z0-9_\-])")
    bracket = re.compile(r"(?<![A-Za-z0-9_.])vars\[\s*(['\"])" + esc + r"\1\s*\]")
    return [(dotted, f"vars.{new}"), (bracket, f"vars.{new}")]


def _rewrite_block(block: str, renames: dict[str, str], step_id: str,
                   fixes: list[CompileError]) -> str:
    for old, new in renames.items():
        for pat, repl in _ref_patterns(old, new):
            def _sub(m: re.Match, old: str = old, new: str = new, repl: str = repl) -> str:
                fixes.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_ref", severity="warning",
                    message=(f"rewrote `{m.group(0)}` -> `{repl}`: the variable is stored as "
                             f"{old!r} but Jinja reads a dash or dot as an operator or an "
                             f"attribute, so this reference misses the value"),
                    path=step_id,
                    suggestion=f"name the variable {new!r} in the source",
                ))
                return repl
            block = pat.sub(_sub, block)
    return block


def _rewrite_string(text: str, renames: dict[str, str], step_id: str,
                    fixes: list[CompileError]) -> str:
    return _JINJA_BLOCK_RE.sub(
        lambda b: _rewrite_block(b.group(0), renames, step_id, fixes), text)


def _walk(node: Any, renames: dict[str, str], step_id: str,
          fixes: list[CompileError]) -> Any:
    if isinstance(node, dict):
        for k, v in list(node.items()):
            node[k] = _walk(v, renames, step_id, fixes)
        return node
    if isinstance(node, list):
        for i, v in enumerate(node):
            node[i] = _walk(v, renames, step_id, fixes)
        return node
    if isinstance(node, str) and ("{{" in node or "{%" in node):
        return _rewrite_string(node, renames, step_id, fixes)
    return node


def _set_items(s: Step) -> list[dict[str, Any]]:
    """The `{name, value}` entries a set_variable step writes (the parser's arg_list)."""
    if s.type != "set_variable" or not isinstance(s.arguments, dict):
        return []
    items = s.arguments.get("arg_list")
    if not isinstance(items, list):
        return []
    return [it for it in items if isinstance(it, dict) and isinstance(it.get("name"), str)]


def _plan(pb: Playbook, errors: list[CompileError]) -> dict[str, str]:
    """Old key -> new name for every key in `pb` that carries a dash or dot."""
    keys: set[str] = set()
    for s in pb.steps:
        keys.update(it["name"] for it in _set_items(s))
    renames: dict[str, str] = {}
    for key in sorted(k for k in keys if any(c in k for c in _BAD_KEY_CHARS)):
        new = _new_name(key)
        reason = None
        if not _IDENT_RE.fullmatch(new):
            reason = f"{new!r} is not a valid variable name"
        elif new in _RESERVED_VARS_KEYS:
            reason = f"{new!r} is a reserved FortiSOAR variable name"
        elif new in keys and new != key:
            reason = f"{new!r} is already a variable in this playbook"
        elif "." in key and key.split(".", 1)[0] in keys:
            reason = (f"its first segment {key.split('.', 1)[0]!r} is also a variable, so "
                      f"`vars.{key}` is ambiguous")
        if reason is None:
            for other in renames.values():
                if other == new:
                    reason = f"another key already maps to {new!r}"
                    break
        if reason is not None:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_ref", severity="error",
                message=(f"set_variable key {key!r} has a dash or dot and cannot be "
                         f"renamed safely: {reason}"),
                path=f"{pb.name}",
                suggestion=f"rename the key in the source to a plain identifier, "
                           f"e.g. {_safe_hint(key)!r}, and update its references",
            ))
            continue
        renames[key] = new
    return renames


def _safe_hint(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", key).lstrip("0123456789_") or "value"


def normalize_var_key_names(coll: Collection) -> list[CompileError]:
    """Rename dash/dot set_variable keys to underscore names and rewrite their
    references in place; one warning per rewrite. Unsafe cases are errors."""
    fixes: list[CompileError] = []
    for pb in coll.playbooks:
        errors: list[CompileError] = []
        renames = _plan(pb, errors)
        fixes.extend(errors)
        if not renames or any(e.severity == "error" for e in errors):
            continue
        for s in pb.steps:
            for item in _set_items(s):
                old = item["name"]
                if old not in renames:
                    continue
                new = renames[old]
                item["name"] = new
                fixes.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_ref", severity="warning",
                    message=(f"renamed set_variable key {old!r} -> {new!r}: FortiSOAR "
                             f"stores the dashed or dotted name, but Jinja cannot "
                             f"address it, so readers of the value got an error or an "
                             f"empty string"),
                    path=s.id,
                    suggestion=f"name the variable {new!r} in the source",
                ))
            for attr in ("arguments", "for_each", "when"):
                v = getattr(s, attr, None)
                if isinstance(v, (dict, list)):
                    _walk(v, renames, s.id, fixes)
                elif isinstance(v, str) and ("{{" in v or "{%" in v):
                    setattr(s, attr, _rewrite_string(v, renames, s.id, fixes))
    return fixes

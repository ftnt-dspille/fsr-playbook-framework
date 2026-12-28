"""Jinja runtime traps that render without a syntax error and then misbehave on FortiSOAR.

Each rule here is AST-based (jinja2's own parser), reads every Jinja string in a step
(arguments, for_each, when), and was seen failing live:

* ``jinja_dict_method``: ``vars.steps.X.data.items`` -- Jinja's getattr finds the dict's
  ``.items`` METHOD before the ``items`` key, so a loop over it dies with
  "CS-WF-8 ... 'builtin_function_or_method' object is not iterable" and a print shows
  ``<built-in method items ...>``. Same for keys/values/get/update/pop/... on dicts.
  Called forms (``.items()``) are fine.
* ``jinja_default_none``: ``x | default('') | length`` -- ``default`` only replaces an
  UNDEFINED value, so a field that is present but null stays None and the next filter
  dies ("object of type 'NoneType' has no len()"). ``default('', true)`` covers both.
* ``snippet_inlines_whole_step``: ``{{ vars.steps.X }}`` pasted into code-snippet Python.
  The engine inlines the whole step output (no size cap; multi-MB messages on big
  find_record results) and the sandbox token-scans the inlined text, so a record whose
  description contains a restricted word ('Array', 'open') fails the step.
* ``record_date_not_epoch``: an ISO string (``isoformat()`` / ``strftime('%Y-%m-%dT``)
  or epoch milliseconds written to a create/update_record field. FortiSOAR date fields
  store epoch SECONDS: ISO is refused with a misleading "boolean ... datetime" error and
  milliseconds are accepted and stored as a garbage date.
* ``for_each_not_list``: a ``for_each`` whose ``item`` is a ``vars.NAME`` that every writer
  sets to a literal that is not a JSON list (a string such as ``alpha,beta``, null, an int).
  Live on 8.0.1: "CS-WF-3: Invalid format of value for for_each loop" (probes H01-H03).
* ``numeric_filter_on_text``: ``int`` / ``float`` on a literal, or on a ``vars.NAME`` whose
  every writer is a non-numeric string. Jinja returns 0 silently (live: n=[0], probe H07).
* ``result_key_typo``: ``vars.steps.<connector step>.data.<path>`` where a key on the path is
  missing from the measured output of that operation (the grounded store next to the DB) but
  a key close to it is present. A warning: the measured keys are one run's sample, and an
  operation's keys can depend on its input (live: ``data.root.itme``, probe 17r).
* ``probe_unverified_read`` (live probe on, #225): a read of a live-probed connector step that
  the probe sample cannot settle -- the probe failed, or the read continues past a null, an empty
  list or an empty object. A key a populated probed object lacks is an error from the typed
  walker, with a did-you-mean (``missing_field_on_step_output``).
"""
from __future__ import annotations

import difflib
import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from jinja2 import Environment, nodes
from jinja2.exceptions import TemplateSyntaxError

from .. import module_schema
from .connector_output_refs import _connector_steps
from .errors import CompileError, ErrorCode
from .grounded_shapes import GroundedShapeStore
from .ir import Collection, Step

# Attribute names that resolve to a bound METHOD on a dict / list before Jinja falls
# back to the item of that name.
_DICT_METHODS = frozenset({"items", "keys", "values", "get", "update", "pop", "popitem",
                           "copy", "clear", "setdefault", "fromkeys"})
# List methods (count, index, ...) are left out: step data is almost always a dict, where
# `.count` is a plain key (148 of 151 corpus hits were `data.count` on a dict).
_LIST_METHODS: frozenset[str] = frozenset()

# Filters that fail on None (so `default('')` in front of them must also catch None).
# Filters that raise on None (len/iteration). int/float turn None into 0 and the string
# filters (lower, trim, replace...) stringify it to "None", so they do not fail and are left out.
_NONE_UNSAFE = frozenset({"length", "count", "join", "first", "last", "list", "sort", "unique",
                          "reverse", "sum", "max", "min", "truncate", "batch", "slice",
                          "selectattr", "rejectattr", "select", "reject", "map", "groupby"})

_ENV = Environment(extensions=["jinja2.ext.do", "jinja2.ext.loopcontrols"])

_ISO_RE = re.compile(r"\.isoformat\(\)|strftime\(\s*['\"][^'\"]*%Y-%m-%d[T ]")
_ISO_LITERAL_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_EPOCH_MS_RE = re.compile(r"(timestamp\b[^}|]*\*\s*1000\b)|(\*\s*1000\b[^}|]*timestamp)")
# The bare step, optionally serialised; any selecting filter (map, selectattr, first...) is fine.
_WHOLE_STEP_RE = re.compile(r"\{\{-?\s*vars\.steps\.([A-Za-z0-9_]+)\s*(\|\s*(tojson|to_json|string)\s*)?-?\}\}")


def _strings(v: Any, where: str) -> Iterator[tuple[str, str]]:
    if isinstance(v, dict):
        for k, x in v.items():
            yield from _strings(x, f"{where}.{k}" if where else str(k))
    elif isinstance(v, list):
        for i, x in enumerate(v):
            yield from _strings(x, f"{where}[{i}]")
    elif isinstance(v, str) and ("{{" in v or "{%" in v):
        yield where, v


def _step_strings(s: Step) -> Iterator[tuple[str, str]]:
    yield from _strings(s.arguments or {}, "arguments")
    for f in ("for_each", "when"):
        v = getattr(s, f, None)
        if v:
            yield from _strings(v, f)


def _dotted(node: nodes.Node) -> str | None:
    """`vars.steps.X.data` for a Getattr/Getitem chain rooted at a Name, else None."""
    parts: list[str] = []
    while True:
        if isinstance(node, nodes.Getattr):
            parts.append(f".{node.attr}")
            node = node.node
        elif isinstance(node, nodes.Getitem):
            arg = node.arg
            parts.append(f"[{arg.value!r}]" if isinstance(arg, nodes.Const) else "[...]")
            node = node.node
        elif isinstance(node, nodes.Name):
            return node.name + "".join(reversed(parts))
        else:
            return None


def _called(ast: nodes.Node) -> set[int]:
    return {id(c.node) for c in ast.find_all(nodes.Call)}


def _check_methods(ast: nodes.Node, s: Step, path: str) -> list[CompileError]:
    out: list[CompileError] = []
    called = _called(ast)
    for g in ast.find_all(nodes.Getattr):
        name = g.attr
        if name not in _DICT_METHODS and name not in _LIST_METHODS:
            continue
        if id(g) in called:
            continue
        ref = _dotted(g)
        # Only paths into playbook data (vars.*, loop items); a bare `loop.index` etc. is
        # Jinja's own object, never a dict.
        if not ref or not (ref.startswith("vars.") or ref.startswith("item")):
            continue
        base = ref[: -len(name) - 1]
        # `vars.items` etc. are FSR's own runtime keys (vars is the engine's context, and
        # `items` is a reserved key the for_each loop reads), not a dict lookup.
        if base == "vars":
            continue
        out.append(CompileError(
            code=ErrorCode.BAD_VALUE, check="value_jinja",
            message=(f"Jinja reference {ref} in step {s.id!r}: '.{name}' resolves to the "
                     f"dict METHOD, not a key named "
                     f"{name!r} (Jinja tries attributes before items) -- it renders as "
                     f"'<built-in method {name}>' and a loop over it fails with "
                     f"\"'builtin_function_or_method' object is not iterable\""),
            path=path,
            suggestion=(f"compile rewrites it to {base}['{name}'] (the key); fix the source the "
                        f"same way, or call it ({base}.{name}()) if you meant the method"),
            # Warning, not error: compile_yaml rewrites the uncalled name to the key
            # (dict_method_refs), so the shipped playbook is correct; the source still is not.
            severity="warning",
        ))
    return out


def _default_without_boolean(f: nodes.Filter) -> bool:
    if f.name not in ("default", "d"):
        return False
    if len(f.args) >= 2:
        return False
    if any(k.key == "boolean" for k in f.kwargs):
        return False
    return True


def _check_default_none(ast: nodes.Node, s: Step, path: str) -> list[CompileError]:
    out: list[CompileError] = []
    for f in ast.find_all(nodes.Filter):
        if f.name not in _NONE_UNSAFE or not isinstance(f.node, nodes.Filter):
            continue
        inner = f.node
        if not _default_without_boolean(inner):
            continue
        out.append(CompileError(
            code=ErrorCode.BAD_VALUE, check="value_jinja",
            message=(f"step {s.id!r}: `| default(...) | {f.name}` -- default() only replaces "
                     f"an UNDEFINED value; a field that is present but null stays None and "
                     f"`{f.name}` fails at run time (live: \"object of type 'NoneType' has no "
                     f"len()\")"),
            path=path,
            suggestion=("compile adds the flag (default_null_refs); fix the source too so null is "
                        "replaced: | default('', true)"),
            # Warning: compile rewrites the one-argument form to default(x, true), so the shipped
            # playbook is safe; the source still is not (proven-slips row 02).
            severity="warning",
        ))
    return out


def _date_severity(s: Step, sub: str, conn: sqlite3.Connection | None) -> str | None:
    """Severity for a date-looking write to `sub`, from the module catalog.

    With a catalog read from the target box, a field typed datetime is an error and a
    field typed anything else is no finding (the string is legitimately text). Without
    one -- or for a field the catalog does not know -- it stays a warning.
    """
    m = re.fullmatch(r"arguments\.fields\.([^.\[]+)", sub)
    module = module_schema.module_name((s.arguments or {}).get("module"))
    if not m or conn is None or not module:
        return "warning"
    field = m.group(1)
    if module_schema.is_datetime_field(conn, module, field):
        return "error" if module_schema.catalog_is_instance(conn) else "warning"
    if field in module_schema.field_names(conn, module):
        return None
    return "warning"


def _check_step(s: Step, spath: str, kinds: dict[str, str] | None = None,
                conn: sqlite3.Connection | None = None) -> list[CompileError]:
    errs: list[CompileError] = []
    # A plain (non-Jinja) ISO datetime literal written to a date field is the same failure
    # as an isoformat() render: the Jinja-string scan below never sees it, so check the field values.
    if s.type in ("create_record", "update_record") and isinstance(s.arguments, dict):
        flds = s.arguments.get("fields") or s.arguments.get("resource") or {}
        for fname, fval in (flds.items() if isinstance(flds, dict) else []):
            if isinstance(fval, str) and "{{" not in fval and _ISO_LITERAL_RE.search(fval):
                sev = _date_severity(s, f"arguments.fields.{fname}", conn)
                if sev:
                    errs.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_jinja",
                        message=(f"step {s.id!r} writes an ISO date string to field {fname!r} -- "
                                 f"FortiSOAR date fields take epoch SECONDS and refuse ISO with a "
                                 f"misleading \"boolean ... datetime\" error"),
                        path=f"{spath}.arguments.fields.{fname}",
                        suggestion="write epoch seconds, e.g. {{ arrow.utcnow().int_timestamp }}",
                        severity=sev,
                    ))
    for sub, text in _step_strings(s):
        path = f"{spath}.{sub}"
        try:
            ast = _ENV.parse(text)
        except TemplateSyntaxError:
            ast = None  # jinja_checks reports syntax errors
        if ast is not None:
            errs.extend(_check_methods(ast, s, path))
            errs.extend(_check_default_none(ast, s, path))
        if s.type == "code_snippet" and sub.split(".")[-1] in ("code", "python", "python_function"):
            for m in _WHOLE_STEP_RE.finditer(text):
                # Unbounded producers only: a find_record or connector result can be any
                # size and carries user text; a snippet's own small output is fine.
                if (kinds or {}).get(m.group(1)) not in ("find_record", "connector"):
                    continue
                errs.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_jinja",
                    message=(f"code_snippet {s.id!r} inlines the whole output of step "
                             f"{m.group(1)!r} into its Python -- the engine pastes the full "
                             f"result with no size cap, and the sandbox token-scans the pasted "
                             f"text, so a record whose text holds a restricted word (e.g. "
                             f"'Array', 'open') fails the step"),
                    path=path,
                    suggestion=("pass only the fields you need, e.g. "
                                f"{{{{ vars.steps.{m.group(1)} | map(attribute='name') | list | tojson }}}}, "
                                "or flatten them in a set_variable step first"),
                    severity="warning",
                ))
        if s.type in ("create_record", "update_record") and not sub.startswith(("arguments.module", "arguments.record")):
            iso = bool(_ISO_RE.search(text) or _ISO_LITERAL_RE.search(text))
            sev = _date_severity(s, sub, conn) if (iso or _EPOCH_MS_RE.search(text)) else None
            if sev and iso:
                errs.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_jinja",
                    message=(f"step {s.id!r} writes an ISO date string to a record field -- "
                             f"FortiSOAR date fields take epoch SECONDS and refuse ISO with a "
                             f"misleading \"boolean ... datetime\" error"),
                    path=path,
                    suggestion="write epoch seconds, e.g. {{ arrow.utcnow().int_timestamp }}",
                    severity=sev,
                ))
            if sev and _EPOCH_MS_RE.search(text):
                errs.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_jinja",
                    message=(f"step {s.id!r} writes epoch MILLISECONDS to a record field -- "
                             f"FortiSOAR accepts it and stores a garbage date; date fields are "
                             f"epoch seconds"),
                    path=path,
                    suggestion="drop the * 1000",
                    severity=sev,
                ))
    return errs


_VARS_ONLY_RE = re.compile(r"\A\s*\{\{\s*vars\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}\s*\Z")
# A read of a step's output: ``vars.steps.<key>`` then any dotted or bracket path
# (``.data.root.item``, ``.data['root']["item"]``, ``.data.items[0].name``).
_STEP_READ_RE = re.compile(
    r"vars\.steps\.([A-Za-z_][A-Za-z0-9_]*)"
    r"((?:\.[A-Za-z_][A-Za-z0-9_]*|\[\s*(?:'[^']*'|\"[^\"]*\"|\d+)\s*\])*)")
_SEGMENT_RE = re.compile(
    r"\.([A-Za-z_][A-Za-z0-9_]*)|\[\s*'([^']*)'\s*\]|\[\s*\"([^\"]*)\"\s*\]|\[\s*(\d+)\s*\]")


def _read_segments(path: str) -> list[str | int]:
    """The keys and indexes of a read path: ``.a['b"]`` -> ``["a", "b"]``, ``[0]`` -> ``[0]``."""
    out: list[str | int] = []
    for m in _SEGMENT_RE.finditer(path):
        if m.group(4) is not None:
            out.append(int(m.group(4)))
        else:
            out.append(next(g for g in m.groups()[:3] if g is not None))
    return out


def _data_reads(text: str):
    """(step key, whole match, path after ``.data``) for each read whose first key is ``data``."""
    for m in _STEP_READ_RE.finditer(text):
        segs = _read_segments(m.group(2))
        if segs[:1] == ["data"] and len(segs) > 1:
            yield m.group(1), m.group(0), segs[1:]


_NUMERIC_FILTERS = frozenset({"int", "float"})


def _literal_values(pb) -> dict[str, list[Any]]:
    """name -> the literal value of every writer of `vars.name` in one playbook.

    A name that any writer sets to a Jinja expression (or to a container holding one) is
    left out: its type is not knowable from the text, so no rule may claim it.
    """
    lits: dict[str, list[Any]] = {}
    dynamic: set[str] = set()
    for s in pb.steps:
        if s.type != "set_variable":
            continue
        for item in (s.arguments or {}).get("arg_list") or []:
            name, val = item.get("name"), item.get("value")
            if not isinstance(name, str):
                continue
            if "{{" in repr(val) or "{%" in repr(val):
                dynamic.add(name)
            else:
                lits.setdefault(name, []).append(val)
    return {k: v for k, v in lits.items() if k not in dynamic}


def _is_json_list(v: Any) -> bool | None:
    """True/False when the literal is or is not a list FSR can iterate; None when unknown.

    FSR parses a string for_each value as JSON (the H01 failure is a JSON decode error), so a
    JSON-list string is iterable. A dict is left unknown: no live probe covers it.
    """
    if isinstance(v, list):
        return True
    if isinstance(v, dict):
        return None
    if isinstance(v, str):
        try:
            return isinstance(json.loads(v), list)
        except ValueError:
            return False
    return False  # None, int, float, bool


def _for_each_findings(s: Step, spath: str, lits: dict[str, list[Any]]) -> list[CompileError]:
    fe = s.for_each if isinstance(s.for_each, dict) else None
    if not fe:
        return []
    m = _VARS_ONLY_RE.match(str(fe.get("item") or ""))
    if not m or m.group(1) not in lits:
        return []
    values = lits[m.group(1)]
    verdicts = [_is_json_list(v) for v in values]
    if not values or any(v is not False for v in verdicts):
        return []  # every writer must be a provably non-list literal
    shown = values[0]
    return [CompileError(
        code=ErrorCode.BAD_VALUE, check="value_jinja",
        message=(f"step {s.id!r} for_each reads vars.{m.group(1)}, which is set to the literal "
                 f"{shown!r} -- not a list. FortiSOAR fails the step at run time with \"CS-WF-3: "
                 f"Invalid format of value for for_each loop\" (live on 8.0.1 for a string, null "
                 f"and an int)"),
        path=f"{spath}.for_each.item",
        suggestion=("set the variable to a list (`vars: {items: [a, b]}`), or loop over a "
                    "step output that is a list"),
        severity="error",
    )]


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def _text_operand(node: nodes.Node, lits: dict[str, list[Any]]) -> bool | None:
    """True when the operand is provably non-numeric text; None when not provable."""
    if isinstance(node, nodes.Const) and isinstance(node.value, str):
        return not _is_number(node.value)
    if (isinstance(node, nodes.Getattr) and isinstance(node.node, nodes.Name)
            and node.node.name == "vars" and node.attr in lits):
        vals = lits[node.attr]
        if vals and all(isinstance(v, str) and not _is_number(v) for v in vals):
            return True
    return None


def _numeric_filter_findings(s: Step, spath: str,
                             lits: dict[str, list[Any]]) -> list[CompileError]:
    out: list[CompileError] = []
    for sub, text in _step_strings(s):
        try:
            ast = _ENV.parse(text)
        except TemplateSyntaxError:
            continue  # jinja_checks reports syntax errors
        for f in ast.find_all(nodes.Filter):
            if f.name not in _NUMERIC_FILTERS or f.node is None:
                continue
            if _text_operand(f.node, lits):
                out.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_jinja",
                    message=(f"step {s.id!r} applies `| {f.name}` to text that is not a number -- "
                             f"Jinja returns 0 silently, so the field stores 0 and the run "
                             f"finishes green (live on 8.0.1: n=[0] for 'abc')"),
                    path=f"{spath}.{sub}",
                    suggestion=("convert only text that holds a number; a value that is "
                                "not numeric needs its own branch, not `| int`"),
                    severity="error",
                ))
    return out


def _grounded_store(conn: sqlite3.Connection | None) -> GroundedShapeStore | None:
    """The measured-output store next to the reference DB, when the DB is a file that has one."""
    if conn is None:
        return None
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    main = next((r[2] for r in rows if r[1] == "main"), "")
    if not main:
        return None
    path = Path(main).parent / "grounded_shapes.json"
    return GroundedShapeStore.load(path) if path.exists() else None


def _result_key_findings(s: Step, spath: str, ops: dict[str, tuple[str, str]],
                         store: GroundedShapeStore | None) -> list[CompileError]:
    if store is None:
        return []
    out: list[CompileError] = []
    for sub, text in _step_strings(s):
        for key, whole, segs in _data_reads(text):
            target = ops.get(key)
            if not target or target[0] == "__code_snippet__":
                continue
            shape = store.shape_for(*target)
            cur = (shape or {}).get("keys", {}).get("data") if isinstance(shape, dict) else None
            for seg in segs:
                if not isinstance(cur, dict) or cur.get("kind") != "object" or not cur.get("keys"):
                    break
                if not isinstance(seg, str):
                    break
                keys = cur["keys"]
                if seg in keys:
                    cur = keys[seg]
                    continue
                near = _near_key(seg, list(keys))
                if near:
                    out.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_jinja",
                        message=(f"step {s.id!r} reads {whole} -- {seg!r} is not a key measured "
                                 f"on {target[0]}:{target[1]} (keys here: {sorted(keys)}); did you "
                                 f"mean {near!r}? A missing key renders empty at run time"),
                        path=f"{spath}.{sub}",
                        suggestion=f"use `{_with_key(whole, seg, near)}`",
                        severity="warning",
                    ))
                break
    return out


def _near_key(seg: str, keys: list[str]) -> str | None:
    near = difflib.get_close_matches(seg, keys, n=1, cutoff=0.7)
    return near[0] if near else None


def _with_key(whole: str, seg: str, near: str) -> str:
    """``whole`` with its last occurrence of ``seg`` swapped for ``near``."""
    i = whole.rfind(seg)
    return whole[:i] + near + whole[i + len(seg):] if i >= 0 else whole


def _partial_point(payload: Any, segs: list[str | int]) -> tuple[str, str] | None:
    """Walk a probed payload along a read's ``segs``. Return (what, where) at the first
    null, empty list or empty object the read continues past, else None.

    A read that ends on such a value is not a gap (it reads the value itself). A key missing
    from a populated object is not one either: the typed walker reports that as an error."""
    cur = payload
    where = "data"
    for seg in segs:
        if cur == "null":
            return ("null", where)
        if isinstance(cur, list):
            if not cur:
                return ("an empty list", where)
            if not isinstance(seg, int):
                return None
            cur = cur[0]
            where += f"[{seg}]"
        elif isinstance(cur, dict):
            if "__repeated__" in cur:
                return None
            if not cur:
                return ("an empty object", where)
            if not isinstance(seg, str) or seg not in cur:
                return None
            cur = cur[seg]
            where += f".{seg}"
        else:
            return None
    return None


def probed_read_findings(coll: Collection,
                         probed: dict[tuple[str, str], dict[str, Any]]) -> list[CompileError]:
    """Warnings for downstream reads a live probe cannot vouch for.

    ``probed`` maps (playbook name, step key) to that connector step's live probe outcome:
    ``{"ok": bool, "payload": <run_op output_shape> | None, "reason": str}``. Reads that a
    populated probed object already answers are left to the typed walker, which errors on a
    key missing from it. This check warns where the sample cannot settle the read: the probe
    failed, or a read continues past a null, an empty list or an empty object.
    """
    out: list[CompileError] = []
    for pi, pb in enumerate(coll.playbooks):
        for si, s in enumerate(pb.steps):
            spath = f"playbooks[{pi}].steps[{si}]"
            for sub, text in _step_strings(s):
                for key, whole, segs in _data_reads(text):
                    outcome = probed.get((pb.name, key))
                    if outcome is None:
                        continue
                    if not outcome.get("ok"):
                        out.append(CompileError(
                            code=ErrorCode.PROBE_UNVERIFIED_READ,
                            message=(f"step {s.id!r} reads {whole} but the live probe of "
                                     f"{key!r} failed ({outcome.get('reason') or 'no reason'}), "
                                     f"so the key is not checked against a live shape"),
                            path=f"{spath}.{sub}", severity="warning"))
                        continue
                    found = _partial_point(outcome.get("payload"), segs)
                    if found is None:
                        continue
                    why, at = found
                    out.append(CompileError(
                        code=ErrorCode.PROBE_UNVERIFIED_READ,
                        message=(f"step {s.id!r} reads {whole}, but the live probe of {key!r} "
                                 f"returned {why} at {at}, so the keys below it are not checked"),
                        path=f"{spath}.{sub}", severity="warning"))
    return out


def check_collection(coll: Collection, conn: sqlite3.Connection | None = None) -> list[CompileError]:
    """`conn` is the warmed module catalog (optional): it decides whether a date-looking
    write targets a real date field. The grounded output store, when it sits next to that
    DB file, feeds the result-key check."""
    errs: list[CompileError] = []
    store = _grounded_store(conn)
    ops_by_pb = _connector_steps(coll)
    for pi, pb in enumerate(coll.playbooks):
        kinds = {(x.name or x.id or "").strip().replace(" ", "_"): x.type for x in pb.steps}
        lits = _literal_values(pb)
        ops = ops_by_pb.get(pb.name, {})
        for si, s in enumerate(pb.steps):
            spath = f"playbooks[{pi}].steps[{si}]"
            errs.extend(_check_step(s, spath, kinds, conn))
            errs.extend(_for_each_findings(s, spath, lits))
            errs.extend(_numeric_filter_findings(s, spath, lits))
            errs.extend(_result_key_findings(s, spath, ops, store))
    return errs

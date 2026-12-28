#!/usr/bin/env python3
"""Generate docs/CHECKS.md: every check fsrpb can emit on a playbook.

The inventory comes from the source, not from a hand list. The walker parses
each module under fsr_playbooks/ (tests and the LLM agent loop excluded) and
records every emission site:

  * ``CompileError(...)``  -- the compiler's diagnostic record
  * ``Diagnostic(...)``    -- the typed walker's internal record (reference lint)
  * ``{"code": ..., "severity": ...}`` -- issue dicts (record, op, verify layer)
  * ``ErrorCode.X`` passed to a helper, and ``ErrorCode`` mapping dicts

Each site is placed in a pipeline stage by its file and function. The only
hand-written text is ``CODE_NOTES`` and ``CHECK_NOTES`` below: what a code
prevents. The test ``fsr_playbooks/tests/test_checks_catalogue.py`` fails when
a site is missing from the doc, when a doc row has no site, or when a code
has no note.

Usage (from the repo root)::

    .venv/bin/python scripts/gen_checks_catalogue.py            # print
    .venv/bin/python scripts/gen_checks_catalogue.py --write    # docs/CHECKS.md
    .venv/bin/python scripts/gen_checks_catalogue.py --pending-root DIR \\
        --pending-label "PR #50" --write     # also list sites from an unmerged tree
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PKG = "fsr_playbooks"
DOC = REPO / "docs" / "CHECKS.md"

# ---------------------------------------------------------------------------
# Scope. Everything under fsr_playbooks/ except tests, the LLM agent loop
# (documented in docs/GUARDS.md) and the agent/harness packages.
# ---------------------------------------------------------------------------
EXCLUDED_DIRS = ("tests", "llm", "harness", "agent", "__pycache__")

# ---------------------------------------------------------------------------
# Pipeline stages, in the order a compile or verify call reaches them.
# ---------------------------------------------------------------------------
STAGES: list[tuple[str, str, str]] = [
    (
        "entry",
        "0. Entry",
        "compile_yaml entry: the install self-check that refuses a half-overwritten install (pipeline.py).",
    ),
    (
        "autofix",
        "1. Autofix",
        "Mechanical YAML foot-gun fixes before parsing (pipeline.compile_yaml).",
    ),
    ("parse", "2. Parse", "YAML to IR (parser.parse_yaml); readiness block parsing."),
    (
        "normalize",
        "3. Normalize",
        "Step bracket refs coerced to dotted form (step_bracket_refs).",
    ),
    (
        "lint",
        "4. Lint",
        "Raw-text and parsed-IR lint (linter.lint): snippets, mock results, decisions, picklist names, Jinja traps.",
    ),
    (
        "resolve",
        "5. Resolve",
        "Resolver and typed args: catalog lookups, auto-rewrites, instance guard.",
    ),
    (
        "arg",
        "6. Argument and corpus validation",
        "ArgValidator and CorpusValidator against the catalog.",
    ),
    (
        "rewrite",
        "7. Connector output rewrite",
        "Warn-and-fix rewrite of connector output refs (connector_output_refs).",
    ),
    (
        "validate",
        "8. Validate",
        "Graph, Jinja paths, undefined vars, reserved names (validator.validate).",
    ),
    (
        "reflint",
        "9. Reference lint",
        "Typed walk of vars.steps references (reference_lint, typed_walker).",
    ),
    (
        "readiness",
        "10. Readiness attach",
        "Readiness carrier written after validation (readiness.attach_readiness).",
    ),
    (
        "verify",
        "11. Verify (MCP gate)",
        "verify_playbook: per-step schema checks, op and record checks, structure fixes.",
    ),
    (
        "probe",
        "12. Verify live probe",
        "Live safe-op probe of connector outputs (only with live_probe=True).",
    ),
    (
        "publish",
        "13. Publish gate",
        "Prewrite comparison against the live box before a write (prewrite.py).",
    ),
    (
        "mcp",
        "14. MCP compile tools",
        "validate_yaml / resolve_yaml / connector-config pin checks on the MCP surface.",
    ),
    (
        "aux",
        "15. Off the compile path",
        "Compiler modules not reached from compile or verify (see the Importers column).",
    ),
]
STAGE_IDS = [s[0] for s in STAGES]
STAGE_TITLE = {s[0]: s[1] for s in STAGES}
STAGE_BLURB = {s[0]: s[2] for s in STAGES}

# ---------------------------------------------------------------------------
# Hand-written text: what each code prevents. Keyed by ErrorCode value or by a
# dict code string. A check sub-tag, when it has a note, overrides the code note.
# ---------------------------------------------------------------------------
CODE_NOTES: dict[str, str] = {
    "parse_error": "The YAML does not parse, so nothing downstream can run.",
    "missing_field": "A required key is absent, so the step or playbook has no meaning.",
    "unknown_step_type": "A step type the compiler does not know would emit a step FSR rejects.",
    "unknown_connector": "A connector name not in the catalog would bind to nothing on the box.",
    "unknown_operation": "A connector operation the connector does not expose fails at run time.",
    "unknown_param": "A parameter the step type does not accept is silently dropped or rejected.",
    "unknown_next_step": "A route points at a step id that does not exist, so the run stops there.",
    "workflow_reference_unresolvable": "A workflow_reference target names no playbook, so the child call has nothing to run.",
    "duplicate_step_id": "Two steps share an id, so routes and references resolve to the wrong one.",
    "no_trigger": "No trigger step, so the playbook never starts.",
    "bad_value": "A literal value the target step or box will reject (see the check sub-tag).",
    "probe_unverified_read": "A read of a live-probed step that the probe sample cannot check: the probe failed, or the sample is null or empty where the read goes on. A key the populated sample lacks is an error instead.",
    "unreachable_step": "A step no route reaches, so it never runs. A dropped link in an authored playbook.",
    "jinja_syntax_error": "A Jinja template that does not parse fails when FSR renders it.",
    "unknown_jinja_filter": "A filter name FSR does not have fails at render time.",
    "non_boolean_condition": "A decision condition that renders a string, not a bool, crashes the decision step.",
    "bad_var_reference": "A vars.steps reference to a step or output key that does not exist renders empty.",
    "jinja_undefined_variable": "A bare Jinja name never defined in the step context renders empty or fails.",
    "instance_mismatch": "The catalog was warmed from a different box, so ids (picklists, configs) resolve wrongly.",
    "stale_catalog": "The catalog is behind the live box, so it may reject or misnames current objects.",
    "connector_config_missing": "The connector has no configuration on the target, so an empty config cannot bind.",
    "connector_config_no_default": "Configurations exist but none is the default, so an unpinned step may bind to nothing.",
    "unknown_connector_config": "A pinned configuration name that is not on the box.",
    "unknown_module": "A record step names a module the target does not have.",
    "required_record_field_missing": "A create_record omits a required field, and the record API rejects it.",
    "unknown_record_field": "A record field the module does not have is dropped or rejected on write.",
    "op_param_unknown": "A connector parameter the operation does not declare.",
    "op_param_unknown_name": "A connector parameter name the operation does not declare (a near-miss spelling).",
    "required_op_param_missing": "A connector operation's required parameter is not set, so the call fails.",
    "type_mismatch": "A value whose type does not match the target's declared type.",
    "missing_field_on_step_output": "A reference to an output key the producing step does not emit.",
    "unknown_shape_downstream_reference": "A downstream reference to a shape key the producer does not have.",
    "non_list_indexed": "An index applied to a value that is not a list.",
    "unknown_step_reference": "A step reference (in routes or vars) to a step that does not exist.",
    "unreachable_step_reference": "A reference to a step that exists but no route reaches first.",
    "branch_target_missing": "A branch names a target step that does not exist.",
    "var_read_before_definition": "A variable read before any step sets it.",
    "var_defined_other_branch": "A variable read in a branch that only another branch sets.",
    "loop_var_outside_for_each": "A loop variable used outside its for_each.",
    "set_var_reserved_key": "A set_variable key that collides with a reserved FSR name.",
    "picklist_drift": "A picklist value in the YAML the box no longer has.",
    "param_type": "A literal whose type does not match the connector parameter's declared type.",
    "snippet_sandbox": "A code snippet construct the FSR sandbox restricts or rejects at run time.",
    "effect_value_unlinked": "A record write built only from literals, so no link to the trigger or a prior step.",
    "no_effect_step": "A playbook with no step that changes state, which is usually a missing action.",
    "elided_document": "A YAML elision marker left in the playbook text, which is not valid content.",
    "internal": "The compiler install is broken or a check raised. The verdict cannot be trusted.",
    "requires_confirmation": "A step that needs an explicit approval before the write proceeds.",
    "no_live_fsr": "No box is configured, so a check that needs the live appliance could not run. The result is partial, not a pass.",
    "would_drop_fields": "A write would delete named fields from the live playbook. Refused unless the caller acknowledges each drop.",
    "live_unreadable": "The live playbook could not be read, so the gate cannot establish what it would overwrite. The write is refused, not assumed safe.",
    "jinja_now_undefined": "now() is not defined on FortiSOAR. A template that calls it fails at run time. A hard error (reference lint).",
    "bad_jinja_filter_chain": "A filter chain whose output type does not fit the next filter's input (jinja_typing), so the value is wrong or the render fails.",
}

CHECK_NOTES: dict[str, str] = {
    "picklist_drift": "A picklist value in the YAML the box no longer has (drift between YAML and box).",
    "param_type": "A literal whose type does not match the connector parameter's declared type.",
    "snippet_sandbox": "A code snippet construct the FSR sandbox restricts or rejects at run time.",
    "value_yaml": "bad_value family: the YAML document shape (playbook uid, step id, collection modes, exported tags, footgun autofixes).",
    "value_settings": "bad_value family: the settings: block (setting kinds, values, paths and types).",
    "value_trigger": "bad_value family: the `when:` trigger expansion (operators, arity, leaf filters).",
    "value_graph": "bad_value family: the route graph (routes into unreachable steps, branch targets, child playbook returns, step footguns).",
    "value_jinja": "bad_value family: Jinja references and runtime traps (vars.steps references, undefined names, uncalled dict methods, default() before None-unsafe filters, numeric filters, for_each).",
    "value_ref": "bad_value family: variable and key naming (reserved var keys, bracket and dotted references, connector output refs and rewrites).",
    "value_connector": "bad_value family: connector step arguments (connector, operation, config, agent, workflow_reference and trigger_tenant_playbook arguments).",
    "value_record": "bad_value family: record steps and fields (create/update/delete, find_record, record_action, query visibility, field values).",
    "value_step_args": "bad_value family: other step arguments (manual_input, input variables, message blocks, start, assigned team and the typed step expanders).",
    "value_picklist": "bad_value family: picklist labels and names written in a playbook (label to IRI, name drift).",
    "value_lint": "bad_value family: the linter's findings (mock results, message records, step names and ids, trigger overwrites, Norway-problem values, tojson booleans).",
    "value_catalog": "bad_value family: catalog lookups (module names, owners, priority, resolver argument and corpus checks).",
    "value_readiness": "bad_value family: the readiness: block (check kinds, required keys, fix urls).",
    "value_typed_args": "bad_value family: a typed step argument whose value fails its schema (the pydantic bridge and auto-correct warnings).",
}

# bad_value family tags, in the order docs/CHECKS.md lists them.
BAD_VALUE_FAMILIES: tuple[str, ...] = (
    "value_yaml", "value_settings", "value_trigger", "value_graph", "value_jinja",
    "value_ref", "value_connector", "value_record", "value_step_args", "value_picklist",
    "value_lint", "value_catalog", "value_readiness", "value_typed_args",
)

# Known dict-form codes that are not ErrorCode members (issue dicts).
DICT_ONLY_NOTES: dict[str, str] = {
    # Not a check: a Jinja2 engine constructed by a module (the engine table in the Jinja section, and
    # module-level environments in the lint). The row says which engine renders, and whether it sandboxes.
    "Environment": "Not a check: a Jinja2 engine the module renders with (no sandbox), not a diagnostic.",
}


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass
class Site:
    relpath: str
    line: int
    func: str
    kind: str  # CompileError | Diagnostic | issue-dict | enum-arg | mapping | kw-code
    code: str  # code value (string), or "<dynamic:NAME>"
    enum: str  # ErrorCode member name when known
    check: str  # check sub-tag or ""
    severity: str  # literal, "error|warning", or "dynamic"
    message: str  # template (placeholders as …)
    via: str = ""  # mapping dict the code came through
    stage: str = ""
    landed: str = "main"  # "main" or the pending label
    group: str = ""
    needs: str = ""  # catalog dependence (heuristic)
    importers: str = ""
    coverage: str = "none"  # message | check | code | none

    @property
    def key(self) -> tuple[str, str, str, str, str]:
        return (self.relpath, self.func, self.code, self.check, self.severity)


@dataclass
class Inventory:
    sites: list[Site] = field(default_factory=list)
    members: dict[str, str] = field(default_factory=dict)  # enum name -> value
    groups: dict[str, set[str]] = field(default_factory=dict)
    importers: dict[str, set[str]] = field(default_factory=dict)
    modules: list[str] = field(default_factory=list)
    scanned: list[str] = field(default_factory=list)
    forwarders: list[tuple[str, int, str, str]] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------
def _const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _enum_attr(node: ast.AST | None) -> str | None:
    """`ErrorCode.X` -> "X"; anything else -> None."""
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ErrorCode"
    ):
        return node.attr
    return None


def _template(node: ast.AST | None, env: dict[str, str]) -> str:
    """Literal text of a message expression, placeholders as an ellipsis."""
    if node is None:
        return ""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            _template(v, env) if isinstance(v, ast.Constant) else "…"
            for v in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _template(node.left, env) + _template(node.right, env)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
    ):
        return re.sub(r"\{[^}]*\}", "…", _template(node.func.value, env))
    if isinstance(node, ast.Name):
        return env.get(node.id, f"<{node.id}>")
    return "<expr>"


def _clip(text: str, n: int = 170) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _severity(node: ast.AST | None, default: str | None) -> str:
    if node is None:
        return default or "dynamic"
    lit = _const_str(node)
    if lit is not None:
        return lit
    if isinstance(node, ast.IfExp):
        a, b = _const_str(node.body), _const_str(node.orelse)
        if a is not None and b is not None:
            return "|".join(
                sorted(
                    {a, b},
                    key=lambda s: (
                        ["error", "warning"].index(s)
                        if s in ("error", "warning")
                        else 9
                    ),
                )
            )
    return "dynamic"


def _parse_enum(errors_py: Path) -> dict[str, str]:
    tree = ast.parse(errors_py.read_text())
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ErrorCode":
            for stmt in node.body:
                if isinstance(stmt, ast.Assign) and isinstance(
                    stmt.value, ast.Constant
                ):
                    for t in stmt.targets:
                        if isinstance(t, ast.Name):
                            out[t.id] = stmt.value.value
    return out


# Functions whose `code` parameter defaults to an ErrorCode member, indexed
# across the tree: a call that omits `code=` emits that default.
DEFAULT_CODE_FNS: dict[str, dict[str, str]] = {}  # name -> {defining relpath: default}


def _index_default_code_fns(roots: list[Path]) -> None:
    DEFAULT_CODE_FNS.clear()
    for root in roots:
        for path in (root / PKG).rglob("*.py"):
            if "__pycache__" in path.parts or path.name.startswith("test_"):
                continue
            rel = path.relative_to(root).as_posix()
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                a = node.args
                pos = list(a.args)
                defs: list[ast.AST | None] = [None] * (
                    len(pos) - len(a.defaults)
                ) + list(a.defaults)
                for arg, d in list(zip(pos, defs)) + list(
                    zip(a.kwonlyargs, a.kw_defaults)
                ):
                    if arg.arg == "code" and d is not None and _enum_attr(d):
                        DEFAULT_CODE_FNS.setdefault(node.name, {})[rel] = (
                            _enum_attr(d) or ""
                        )


def _mapping_base(node: ast.AST) -> str | None:
    """`TABLE.get(...)` or `TABLE[...]` -> "TABLE"; anything else -> None."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
    ):
        return node.func.value.id
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        return node.value.id
    return None


def _module_mappings(
    tree: ast.Module, enum_values: dict[str, str]
) -> dict[str, dict[str, str]]:
    """Module-level dict literals that map to ErrorCode members.

    Returns {dict_name: {string_key_or_"<value>": code_value}}. Used to resolve
    `CODE_MAP.get(...)` and `CODE_MAP[...]` code expressions.
    """
    out: dict[str, dict[str, str]] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Dict):
            targets = [node.target]
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
            targets = list(node.targets)
        else:
            continue
        for t in targets:
            if not isinstance(t, ast.Name):
                continue
            entries: dict[str, str] = {}
            for k, v in zip(node.value.keys, node.value.values):
                enum = _enum_attr(v)
                if enum is None:
                    continue
                ks = _const_str(k) or (
                    k.attr if isinstance(k, ast.Attribute) else "<value>"
                )
                entries[ks] = enum_values.get(enum, enum)
            if entries:
                out[t.id] = entries
    return out


# ---------------------------------------------------------------------------
# The visitor
# ---------------------------------------------------------------------------
class _SiteFinder(ast.NodeVisitor):
    def __init__(self, relpath: str, tree: ast.Module, enum_values: dict[str, str]):
        self.relpath = relpath
        self.enum_values = enum_values
        self.mappings = _module_mappings(tree, enum_values)
        self.sites: list[Site] = []
        self.forwarders: list[tuple[str, int, str, str]] = []
        self._scope: list[str] = []
        self._fns: list[ast.AST] = []
        # Names this file defines or imports: a call resolves to one of these.
        self.local_defs = {
            n.name
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.imported: dict[str, str] = {}  # local name -> source module's last part
        for n in tree.body:
            if isinstance(n, ast.ImportFrom):
                src = (n.module or "").split(".")[-1]
                for a in n.names:
                    self.imported[a.asname or a.name] = src
        self._env: dict[str, str] = {}

    def _local_codes(self, name: str) -> list[str]:
        """ErrorCode members a local variable is assigned in the innermost function.

        Covers `code = ErrorCode.A` and `code = ErrorCode.A if x else ErrorCode.B`.
        """
        for fn in reversed(self._fns):
            found: list[str] = []
            for node in ast.walk(fn):
                if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == name for t in node.targets
                ):
                    if isinstance(node.value, ast.IfExp):
                        vals = [node.value.body, node.value.orelse]
                    else:
                        vals = [node.value]
                    for v in vals:
                        for sub in ast.walk(v):
                            enum = _enum_attr(sub)
                            if enum is not None:
                                found.append(enum)
                        base = _mapping_base(v)
                        if base in self.mappings:
                            for value in self.mappings[base].values():
                                found.append(
                                    next(
                                        (
                                            k
                                            for k, x in self.enum_values.items()
                                            if x == value
                                        ),
                                        value,
                                    )
                                )
            if found:
                return sorted(set(found))
        return []

    def _helper_default(self, name: str) -> str | None:
        """The ErrorCode default of the helper this call resolves to, or None."""
        cands = DEFAULT_CODE_FNS.get(name)
        if not cands:
            return None
        if name in self.local_defs:
            return cands.get(self.relpath)
        if name in self.imported:
            src = self.imported[name]
            for rel, default in cands.items():
                if rel.rsplit("/", 1)[-1][:-3] == src:
                    return default
        return None

    def _param_default(self, name: str) -> str | None:
        """The ErrorCode default of a parameter, so `code=code` helpers resolve."""
        for fn in reversed(self._fns):
            a = fn.args  # type: ignore[attr-defined]
            pos = list(a.args)
            defs: list[ast.AST | None] = [None] * (len(pos) - len(a.defaults)) + list(
                a.defaults
            )
            pairs = list(zip(pos, defs)) + list(zip(a.kwonlyargs, a.kw_defaults))
            for arg, dflt in pairs:
                if arg.arg == name:
                    return _enum_attr(dflt) if dflt is not None else None
        return None

    # scope tracking ---------------------------------------------------------
    def _func(self) -> str:
        return ".".join(self._scope) if self._scope else "<module>"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._scope.append(node.name)
        self._fns.append(node)
        saved = self._env
        self._env = {}
        # Message variables: the last string template assigned to each name.
        for stmt in ast.walk(node):
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                tpl = _template(stmt.value, {})
                if tpl and not tpl.startswith("<"):
                    self._env[stmt.targets[0].id] = tpl
        self.generic_visit(node)
        self._env = saved
        self._fns.pop()
        self._scope.pop()

    visit_FunctionDef = _visit_fn
    visit_AsyncFunctionDef = _visit_fn

    # sites ---------------------------------------------------------------
    def _add(
        self,
        node: ast.AST,
        kind: str,
        code: str,
        enum: str,
        check: str,
        severity: str,
        message: str,
        via: str = "",
    ) -> None:
        if code.startswith("<") and not code.startswith("<via"):
            # Plumbing: the code arrives from a caller, which is its own site.
            self.forwarders.append(
                (self.relpath, getattr(node, "lineno", 0), self._func(), kind)
            )
            return
        self.sites.append(
            Site(
                relpath=self.relpath,
                line=getattr(node, "lineno", 0),
                func=self._func(),
                kind=kind,
                code=code,
                enum=enum,
                check=check,
                severity=severity,
                message=_clip(message),
                via=via,
            )
        )

    def _code_expr(self, node: ast.AST | None) -> tuple[str, str, str]:
        """(code value, enum name, via) for a code expression, or dynamic."""
        if node is None:
            return "<missing>", "", ""
        if isinstance(node, ast.Name):
            dflt = self._param_default(node.id)
            if dflt is not None:
                return self.enum_values.get(dflt, dflt), dflt, ""
        enum = _enum_attr(node)
        if enum is not None:
            return self.enum_values.get(enum, enum), enum, ""
        lit = _const_str(node)
        if lit is not None:
            return lit, "", ""
        # CODE_MAP.get(x, default) or CODE_MAP[x]: resolve through the mapping.
        base = None
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
        ):
            base = node.func.value.id
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
            base = node.value.id
        if base and base in self.mappings:
            vals = sorted(set(self.mappings[base].values()))
            return "<via:" + base + ">", "", base + "=" + ",".join(vals)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "value"
            or (isinstance(node, ast.Attribute) and node.attr == "value")
        ):
            return "<forwarded>", "", ""
        return "<dynamic>", "", ""

    def _emit_code_expr(
        self, node: ast.AST, kind: str, check: str, severity: str, message: str
    ) -> None:
        if isinstance(node, ast.Name) and self._param_default(node.id) is None:
            for enum in self._local_codes(node.id):
                self._add(
                    node,
                    kind,
                    self.enum_values.get(enum, enum),
                    enum,
                    check,
                    severity,
                    message,
                )
            if self._local_codes(node.id):
                return
        code, enum, via = self._code_expr(node)
        if via:
            # One site per candidate code the mapping can produce.
            mapping_name = via.split("=", 1)[0]
            for value in sorted(set(self.mappings[mapping_name].values())):
                member = next(
                    (k for k, v in self.enum_values.items() if v == value), ""
                )
                self._add(
                    node,
                    kind,
                    value,
                    member,
                    check,
                    severity,
                    message,
                    via=mapping_name,
                )
            return
        self._add(node, kind, code, enum, check, severity, message)

    def visit_Call(self, node: ast.Call) -> None:
        name = None
        if isinstance(node.func, ast.Name):
            name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            name = node.func.attr
        kw = {k.arg: k.value for k in node.keywords if k.arg}

        if name == "CompileError":
            code_node = kw.get("code", node.args[0] if node.args else None)
            msg_node = kw.get("message", node.args[1] if len(node.args) > 1 else None)
            check = _const_str(kw.get("check")) or ""
            sev = _severity(kw.get("severity"), "error")
            self._emit_code_expr(
                code_node, "CompileError", check, sev, _template(msg_node, self._env)
            )
        elif name == "Diagnostic":
            code = _const_str(kw.get("code"))
            if code is not None:
                sev = _severity(kw.get("severity"), "error")
                self._add(
                    node,
                    "Diagnostic",
                    code,
                    "",
                    "",
                    sev,
                    _template(kw.get("message"), self._env),
                )
        else:
            # Helper call that receives an ErrorCode (e.g. readiness `_err`).
            for k in node.keywords:
                if k.arg == "code" and (_enum_attr(k.value) or _const_str(k.value)):
                    code, enum, _ = self._code_expr(k.value)
                    self._add(node, "kw-code", code, enum, "", "error", "")
            for a in node.args:
                enum = _enum_attr(a)
                if enum is not None and name not in ("get",):
                    code, enum, _ = self._code_expr(a)
                    self._add(
                        node,
                        "enum-arg",
                        code,
                        enum,
                        "",
                        "error",
                        _template(node.args[0], self._env) if node.args else "",
                    )
            positional_enum = any(_enum_attr(a) is not None for a in node.args)
            default = self._helper_default(name)
            if default and "code" not in kw and not positional_enum:
                # Omitted `code=`: the helper's own ErrorCode default is the code.
                msg = next(
                    (
                        t
                        for t in (_template(a, self._env) for a in node.args)
                        if t and not t.startswith("<") and len(t) > 3
                    ),
                    "",
                )
                sev = "warning" if "warning" in name else "error"
                self._add(
                    node,
                    "helper-default",
                    self.enum_values.get(default, default),
                    default,
                    "",
                    sev,
                    msg,
                )
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        keys = {
            _const_str(k): v for k, v in zip(node.keys, node.values) if _const_str(k)
        }
        if "code" in keys and "severity" in keys:
            code_val = keys["code"]
            code = _const_str(code_val)
            if code is None:
                code = (
                    "<forwarded>"
                    if isinstance(code_val, ast.Attribute)
                    else "<dynamic>"
                )
            check = _const_str(keys.get("check")) or ""
            sev = _severity(keys["severity"], None)
            msg = _template(keys.get("message"), self._env)
            self._add(node, "issue-dict", code, "", check, sev, msg)
        self.generic_visit(node)


# ---------------------------------------------------------------------------
# Stage, needs, group, importers
# ---------------------------------------------------------------------------
CATALOG_TOKENS = (
    "conn",
    "_db(",
    "db_path",
    "sqlite",
    "catalog",
    "known_",
    "declared_params",
    "required_params",
    "module_schema",
    "picklist",
    "field_names",
    "configs_known",
    "config_names",
    "lookup",
    "reference_db",
    "resolver.conn",
    "_connector_op",
    "_module_",
)
WARMED_TOKENS = (
    "catalog_is_instance",
    "instance_guard",
    "instance_mismatch",
    "warmed",
    "_catalog_meta",
)
LIVE_TOKENS = ("live_probe", "probe(", "_live")


def stage_for(relpath: str, func: str) -> str:
    parts = relpath.split("/")
    name = parts[-1]
    leaf = func.split(".")[-1]
    if relpath == f"{PKG}/compiler/pipeline.py":
        return "entry"
    if relpath == f"{PKG}/compiler/parser.py":
        if leaf in ("_autofix_yaml_footguns", "_quote_scalar_on_line"):
            return "autofix"
        return "parse"
    if relpath == f"{PKG}/compiler/readiness.py":
        return "readiness" if leaf == "attach_readiness" else "parse"
    if relpath == f"{PKG}/compiler/step_bracket_refs.py":
        return "normalize"
    if relpath in (
        f"{PKG}/compiler/linter.py",
        f"{PKG}/compiler/snippet_checks.py",
        f"{PKG}/compiler/jinja_traps.py",
    ):
        return "lint"
    if (
        relpath == f"{PKG}/_catalog_meta.py"
        or "/resolver/" in relpath
        or "/typed_args/" in relpath
    ):
        return "resolve"
    if name in ("arg_validator.py", "corpus_validator.py"):
        return "arg"
    if name == "connector_output_refs.py":
        return "rewrite"
    if relpath in (f"{PKG}/compiler/validator.py", f"{PKG}/compiler/jinja_checks.py"):
        return "validate"
    if name in ("reference_lint.py", "typed_walker.py"):
        return "reflint"
    if name in ("record_op_checks.py", "effect_inventory.py"):
        return "verify"
    if name == "prewrite.py":
        return "publish"
    if relpath == f"{PKG}/mcp_server/tools_verify.py":
        return (
            "probe" if ("live" in leaf or leaf == "_live_probe_factory") else "verify"
        )
    if relpath == f"{PKG}/mcp_server/tools_execution.py":
        return "publish"
    if relpath in (
        f"{PKG}/mcp_server/tools_compile.py",
        f"{PKG}/mcp_server/tools_emit.py",
    ):
        return "mcp"
    return "aux"


LIVE_CALL_RE = re.compile(
    r"\bclient\.|_fetch_live|_live_|live_probe|render_jinja\(|"
    r"healthcheck|session\.get|\bfsr\."
)


def needs_for(node_src: str) -> str:
    """Dependence of a check, by a static token scan of its function and module.

    offline: reads only the playbook. catalog-db: reads the reference store.
    box-warmed catalog: the store was warmed from a box (instance-specific).
    live call: the code calls the appliance. Heuristic, not a proof.
    """
    modes: list[str] = []
    if any(t in node_src for t in CATALOG_TOKENS):
        modes.append("catalog-db")
        if any(t in node_src for t in WARMED_TOKENS):
            modes.append("box-warmed catalog")
    if LIVE_CALL_RE.search(node_src):
        modes.append("live call")
    return ", ".join(modes) or "offline"


def _function_sources(text: str, tree: ast.Module) -> dict[str, str]:
    lines = text.splitlines()
    out: dict[str, str] = {}

    def walk(nodes: list[ast.stmt], prefix: str) -> None:
        for n in nodes:
            if isinstance(n, ast.ClassDef):
                walk(n.body, f"{prefix}{n.name}.")
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{prefix}{n.name}"
                out[qual] = "\n".join(lines[n.lineno - 1 : (n.end_lineno or n.lineno)])
                walk(n.body, qual + ".")

    walk(tree.body, "")
    return out


def _in_scope(path: Path) -> bool:
    rel = path.relative_to(REPO if path.is_relative_to(REPO) else path.anchor)
    return not any(part in EXCLUDED_DIRS for part in rel.parts)


def scan_tree(
    root: Path, enum_values: dict[str, str], label: str, inv: Inventory
) -> None:
    pkg_dir = root / PKG
    files = sorted(p for p in pkg_dir.rglob("*.py") if "__pycache__" not in p.parts)
    for path in files:
        rel_pkg = path.relative_to(root).as_posix()
        if any(
            part in EXCLUDED_DIRS for part in path.relative_to(pkg_dir).parts[:-1]
        ) or path.name.startswith("test_"):
            inv.excluded.append(rel_pkg)
            continue
        text = path.read_text()
        tree = ast.parse(text)
        finder = _SiteFinder(rel_pkg, tree, enum_values)
        finder.visit(tree)
        inv.scanned.append(rel_pkg)
        inv.forwarders.extend(finder.forwarders)
        if not finder.sites:
            continue
        srcs = _function_sources(text, tree)
        for s in finder.sites:
            s.landed = label
            s.needs = needs_for(srcs.get(s.func, "") + "\n" + _module_head(text))
        inv.sites.extend(finder.sites)


def _module_head(text: str) -> str:
    """Module-level imports, so a catalog import counts for every site in the file."""
    return "\n".join(
        ln for ln in text.splitlines() if ln.startswith(("from ", "import "))
    )


def build_importers(root: Path, inv: Inventory) -> None:
    """Which compiler/MCP modules import each module (stem-level, approximate)."""
    pkg_dir = root / PKG
    stems = {p.stem for p in pkg_dir.rglob("*.py") if "__pycache__" not in p.parts}
    pat = re.compile(
        r"^\s*from\s+(\.+|fsr_playbooks\.[\w.]+\.|fsr_playbooks\.)?([\w.]*)\s+import",
        re.M,
    )
    for path in pkg_dir.rglob("*.py"):
        if (
            "__pycache__" in path.parts
            or path.name.startswith("test_")
            or any(
                part in EXCLUDED_DIRS for part in path.relative_to(pkg_dir).parts[:-1]
            )
        ):
            continue
        importer = path.relative_to(root).as_posix()
        for m in pat.finditer(path.read_text()):
            target = m.group(2).split(".")[-1] if m.group(2) else ""
            if target in stems and target != path.stem:
                inv.importers.setdefault(target, set()).add(importer)


def load_groups() -> dict[str, set[str]]:
    """Check groups from tools_verify.CHECK_GROUPS, read by AST (no import)."""
    tree = ast.parse((REPO / PKG / "mcp_server" / "tools_verify.py").read_text())
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "CHECK_GROUPS"
            and isinstance(node.value, ast.Dict)
        ):
            out: dict[str, set[str]] = {}
            for k, v in zip(node.value.keys, node.value.values):
                name = _const_str(k)
                if name is None:
                    continue
                codes = {
                    _const_str(e) for e in ast.walk(v) if _const_str(e) is not None
                }
                out[name] = {c for c in codes if c and c != name}
            return out
    raise SystemExit("CHECK_GROUPS not found in tools_verify.py")


# ---------------------------------------------------------------------------
# Tests coverage (static: the text of a test mentions the check)
# ---------------------------------------------------------------------------
def load_test_text() -> str:
    parts: list[str] = []
    for base in (REPO / PKG / "tests", REPO / "tooling" / "tests"):
        for p in base.rglob("*.py"):
            parts.append(p.read_text(errors="replace"))
    parts.append(
        (REPO / "conftest.py").read_text() if (REPO / "conftest.py").exists() else ""
    )
    return "\n".join(parts)


def _fragment(message: str) -> str:
    """The longest literal run of a message template (placeholders split runs)."""
    runs = [r.strip() for r in message.split("…") if len(r.strip()) >= 15]
    return max(runs, key=len) if runs else ""


def classify_coverage(sites: list[Site], test_text: str) -> None:
    for s in sites:
        frag = _fragment(s.message)
        if frag and frag in test_text:
            s.coverage = "message"
        elif (
            s.check
            and f'"{s.check}"' in test_text
            or s.check
            and f"'{s.check}'" in test_text
        ):
            s.coverage = "check"
        elif (s.enum and f"ErrorCode.{s.enum}" in test_text) or (
            s.code
            and not s.code.startswith("<")
            and (f'"{s.code}"' in test_text or f"'{s.code}'" in test_text)
        ):
            s.coverage = "code"
        else:
            s.coverage = "none"


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------
def module_stage(rel: str, inv: Inventory, seen: frozenset[str] = frozenset()) -> str:
    """A module's stage: its own, or the first pipeline stage that imports it."""
    own = stage_for(rel, "<module>")
    if own != "aux" or rel in seen:
        return own
    stem = rel.rsplit("/", 1)[-1][:-3]
    for imp in sorted(inv.importers.get(stem, set())):
        got = module_stage(imp, inv, seen | {rel})
        if got != "aux":
            return got
    return "aux"


def build(pending_root: Path | None = None, pending_label: str = "PR") -> Inventory:
    enum_values = _parse_enum(REPO / PKG / "compiler" / "errors.py")
    inv = Inventory(members=enum_values, groups=load_groups())
    roots = [REPO] + ([pending_root] if pending_root is not None else [])
    _index_default_code_fns(roots)
    scan_tree(REPO, enum_values, "main", inv)
    build_importers(REPO, inv)
    if pending_root is not None:
        pend = Inventory()
        scan_tree(pending_root, enum_values, pending_label, pend)
        main_keys = {s.key for s in inv.sites}
        for s in pend.sites:
            if s.key not in main_keys:
                inv.sites.append(s)
        pend_keys = {s.key for s in pend.sites}
        # Sites that exist on main but not in the pending tree are removed upstream
        # (not listed here); the doc describes main plus the pending additions.
        _ = pend_keys
    for s in inv.sites:
        s.stage = stage_for(s.relpath, s.func)
        if s.stage == "aux":
            s.stage = module_stage(s.relpath, inv)
        s.group = _group_of(s)
        stem = s.relpath.rsplit("/", 1)[-1][:-3]
        s.importers = ", ".join(
            sorted(p.rsplit("/", 1)[-1] for p in inv.importers.get(stem, set()))
        )
    classify_coverage(inv.sites, load_test_text())
    return inv


def _group_of(s: Site) -> str:
    if s.check in ("picklist_drift", "param_type", "snippet_sandbox"):
        return {
            "picklist_drift": "picklist",
            "param_type": "param_type",
            "snippet_sandbox": "snippet",
        }[s.check]
    if s.check.startswith("value_"):
        return s.check
    if s.check:
        return "value" if s.code == "bad_value" else ""
    for g, codes in sorted(_GROUPS.items()):
        if s.code in codes:
            return g
    return ""


_GROUPS: dict[str, set[str]] = {}


def describe(s: Site) -> str:
    if s.check and s.check in CHECK_NOTES:
        return CHECK_NOTES[s.check]
    if s.code in CODE_NOTES:
        return CODE_NOTES[s.code]
    if s.code in DICT_ONLY_NOTES:
        return DICT_ONLY_NOTES[s.code]
    return ""


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
TABLE_HEAD = (
    "| Site | Line | Code | Check | Severity | Group | Needs | Inspects | Prevents | Tests | Live | Landed |\n"
    "|---|---|---|---|---|---|---|---|---|---|---|---|"
)

_COVERAGE_LABEL = {
    "message": "message-asserted",
    "check": "check-referenced",
    "code": "code-only",
    "none": "**none**",
}


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


PROVEN_JSON = REPO / PKG / "probes" / "proven_live.json"
_PROVEN: dict[str, object] = {"rows": [], "cases": {}, "loaded": False}


def _load_proven() -> None:
    """The live results committed as fsr_playbooks/probes/proven_live.json, joined with the corpus
    metadata (bug class, the offline finding fsrpb must give). Empty when nothing is committed."""
    import json

    if _PROVEN["loaded"]:
        return
    _PROVEN["loaded"] = True
    if not PROVEN_JSON.exists():
        return
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from fsr_playbooks.probes import load_cases

    _PROVEN["rows"] = json.loads(PROVEN_JSON.read_text()).get("cases", [])
    _PROVEN["cases"] = {c.id: c for c in load_cases()}


def live_probe_ids(s: Site) -> list[str]:
    """Probe ids whose live result proves this check: the probe failed live as recorded, and fsrpb
    catches it with this code. Matched by code: a code shared by many sites lists its probes on each."""
    _load_proven()
    cases = _PROVEN["cases"]
    out: list[str] = []
    for r in _PROVEN["rows"]:  # type: ignore[union-attr]
        case = cases.get(r["id"])
        if case is None or case.fsrpb.code != s.code or r.get("fsrpb") != "CAUGHT":
            continue
        if r.get("live") == "STILL FAILS LIVE":
            out.append(r["id"])
    return out


def live_cell(s: Site) -> str:
    ids = live_probe_ids(s)
    return ", ".join(f"`{i}`" for i in ids) if ids else "--"


def _is_confirmed_gap(r: dict) -> bool:
    """A slip that fsrpb lets pass and that breaks live (fails, or stores a wrong value)."""
    return (r.get("kind") == "slip" and r.get("fsrpb") == "SLIPS"
            and r.get("live") in ("STILL FAILS LIVE", "FAILS DIFFERENTLY"))


def render_proven() -> list[str]:
    """The Proven live section: every probe with its live result and the check that catches it."""
    _load_proven()
    rows = _PROVEN["rows"]  # type: ignore[assignment]
    cases = _PROVEN["cases"]  # type: ignore[assignment]
    lines: list[str] = []
    w = lines.append
    w("## Proven live")
    w("")
    if not rows:
        w("No live results are committed yet (`fsr_playbooks/probes/proven_live.json`).")
        w("")
        return lines
    versions = sorted({str(r.get("proven_on") or "?") for r in rows})
    w(
        "Each probe is a playbook under `fsr_playbooks/probes/slips/` that FortiSOAR accepts and that "
        "misbehaves at run time. `fsrpb slip-probe --instance <name>` runs them on a box and records "
        "the live result. The table below is the committed record of the last live run. FortiSOAR "
        f"build{'s' if len(versions) > 1 else ''}: {', '.join(versions)}."
    )
    w("")
    gaps = [r for r in rows if _is_confirmed_gap(r)]
    w(
        f"{len(rows)} probes; {len(gaps)} confirmed open gap(s): fsrpb lets the playbook pass and the "
        "box breaks at run time or stores a wrong value. A gap has no catching check: it is listed for "
        "the fix, not in the Live column above. A probe that no longer fails on this build stays as a "
        "documented case (FSR accepts it)."
    )
    w("")
    w("| Probe | Kind | Bug class | Live result | Verdict | Catching check | FSR build |")
    w("|---|---|---|---|---|---|---|")
    for r in rows:
        case = cases.get(r["id"])
        if r.get("readback"):
            rb = r["readback"]
            live = (
                f"`{rb['field']}` = `{rb['value']}`" if rb.get("found")
                else "record absent"
            )
        else:
            live = _cell(str(r.get("error_text") or r.get("run_status") or "--")[:160])
            live = f"`{live}`" if live != "--" else live
        if case is not None and case.fsrpb.code and r.get("fsrpb") == "CAUGHT":
            n = sum(1 for sx in _SITES_FOR_RENDER if sx.code == case.fsrpb.code)
            catch = f"`{case.fsrpb.code}` ({case.fsrpb.severity}); {n} site(s) share the code"
        elif r.get("kind") == "control":
            catch = "control (no finding expected)"
        elif _is_confirmed_gap(r):
            catch = "**open gap**: no check emits this"
        else:
            catch = "not caught; FSR accepts it on this build (no gap)"
        w(
            f"| `{r['id']}` {_cell(case.title if case else '')} | {r.get('kind')} | "
            f"{_cell(r.get('bug_class') or '')} | {live} | {_cell(str(r.get('verdict') or '--'))} | "
            f"{catch} | {r.get('proven_on') or '?'} |"
        )
    w("")
    return lines


_SITES_FOR_RENDER: list[Site] = []


def row(s: Site) -> str:
    site = f"`{s.relpath.replace(PKG + '/', '')}::{s.func}`"
    code = f"`{s.code}`" + (f" ({s.enum})" if s.enum and s.enum != s.code else "")
    if s.kind != "CompileError":
        code += f" [{s.kind}]"
    if s.via:
        code += f" via `{s.via}`"
    check = f"`{s.check}`" if s.check else "--"
    return (
        f"| {site} | {s.line} | {code} | {check} | {s.severity} | {s.group or '--'} | "
        f"{s.needs} | {_cell(s.message) or '--'} | {_cell(describe(s)) or '**no note**'} | "
        f"{_COVERAGE_LABEL[s.coverage]} | {live_cell(s)} | {s.landed} |"
    )


def render(inv: Inventory) -> str:
    sites = sorted(
        inv.sites, key=lambda s: (STAGE_IDS.index(s.stage), s.relpath, s.line)
    )
    by_stage: dict[str, list[Site]] = defaultdict(list)
    for s in sites:
        by_stage[s.stage].append(s)
    lines: list[str] = []
    w = lines.append
    w("<!-- Generated by scripts/gen_checks_catalogue.py. Do not edit by hand. -->")
    w("")
    w("# fsrpb checks catalogue")
    w("")
    w(
        "Every diagnostic `fsrpb` can emit on a playbook, in pipeline order. The inventory is"
    )
    w("read from the source by `scripts/gen_checks_catalogue.py`; the test")
    w(
        "`fsr_playbooks/tests/test_checks_catalogue.py` fails when the code gains an emission site"
    )
    w("this file does not list. Regenerate with `make checks-doc`.")
    w("")
    w("## How to read a row")
    w("")
    w(
        "- **Site**: the module and the function that emits the diagnostic. **Line** is the line of the emission."
    )
    w(
        "- **Code**: the `ErrorCode` value (or the issue-dict code). **Check** is the fine sub-tag that the"
    )
    w(
        "  `disable_checks` toggle can target (`bad_value` is shared, so it needs its sub-tag)."
    )
    w(
        "- **Severity**: `error` blocks compile or verify. `warning` is advisory. `error|warning` means the"
    )
    w(
        "  emission picks one by a condition. `dynamic` means the severity is computed at run time."
    )
    w(
        "- **Group**: the `disable_checks` group in `tools_verify.CHECK_GROUPS` (`--` when a code is not in any group)."
    )
    w(
        "- **Needs**: `offline` (reads only the playbook text and step shape), `catalog-db` (reads the reference"
    )
    w(
        "  store), `+box-warmed` (only meaningful once the catalog was warmed from a box), `+live probe`"
    )
    w(
        "  (needs a live appliance). This is a static token scan of the function, not a proof."
    )
    w(
        "- **Tests**: a static check of the test suite. `message-asserted` means a distinctive fragment of the"
    )
    w(
        "  message text appears in a test. `check-referenced` means the check sub-tag appears. `code-only` means"
    )
    w(
        "  only the code appears, which is weak. `**none**` means no test mentions it. This does not prove a"
    )
    w("  test triggers the check.")
    w(
        "- **Landed**: `main`, or the label of an unmerged branch whose sites are listed alongside it."
    )
    w("")
    w("## Pipeline")
    w("")
    w(
        "A compile (`compile_yaml`) runs the stages in order and stops at the first blocking error"
    )
    w(
        "group. Warnings from earlier stages are kept. `verify_playbook` runs the compile, then the typed"
    )
    w(
        "walk, then the per-step schema checks, then the optional live probe, and returns one punch list."
    )
    w("")
    for sid in STAGE_IDS:
        blurb = STAGE_BLURB[sid]
        n = len(by_stage.get(sid, []))
        w(f"- **{STAGE_TITLE[sid]}** ({n} sites): {blurb}")
    w("")
    w("## Summary")
    w("")
    w(
        "| Stage | Sites | Error | Warning | Error or warning | Dynamic | Not tested (`none`) |"
    )
    w("|---|---|---|---|---|---|---|")
    for sid in STAGE_IDS:
        ss = by_stage.get(sid, [])
        if not ss:
            w(f"| {STAGE_TITLE[sid]} | 0 | 0 | 0 | 0 | 0 | 0 |")
            continue
        err = sum(1 for s in ss if s.severity == "error")
        warn = sum(1 for s in ss if s.severity == "warning")
        mixed = sum(1 for s in ss if "|" in s.severity)
        dyn = sum(1 for s in ss if s.severity == "dynamic")
        none = sum(1 for s in ss if s.coverage == "none")
        w(
            f"| {STAGE_TITLE[sid]} | {len(ss)} | {err} | {warn} | {mixed} | {dyn} | {none} |"
        )
    total = len(sites)
    w(
        f"| **Total** | **{total}** | | | | | **{sum(1 for s in sites if s.coverage == 'none')}** |"
    )
    w("")
    for sid in STAGE_IDS:
        ss = by_stage.get(sid, [])
        w(f"## {STAGE_TITLE[sid]}")
        w("")
        w(STAGE_BLURB[sid])
        w("")
        if not ss:
            w("No emission sites in this stage.")
            w("")
            continue
        w(TABLE_HEAD)
        for s in ss:
            w(row(s))
        w("")
    w("## ErrorCode members")
    w("")
    w("| Member | Value | Emission sites | In a disable group |")
    w("|---|---|---|---|")
    counts = Counter(s.code for s in sites)
    for name, value in sorted(inv.members.items(), key=lambda kv: kv[0]):
        grp = (
            ", ".join(sorted(g for g, codes in inv.groups.items() if value in codes))
            or "--"
        )
        n = counts.get(value, 0)
        w(f"| `{name}` | `{value}` | {n} | {grp} |")
    w("")
    w("## bad_value families")
    w("")
    w(
        "`bad_value` is shared by many sites, so each module or topic carries a `check` sub-tag. "
        "Put the tag in `disable_checks` to silence only that family; `value` silences the whole code. "
        "Two families are set at run time (`value_readiness` in the readiness helper, "
        "`value_typed_args` in the typed-args bridge and `add_warning`), so their site counts below "
        "come from the runtime helpers, not the static scan."
    )
    w("")
    w("| `disable_checks` token | Static sites | Modules | Covers |")
    w("|---|---|---|---|")
    fam_sites: dict[str, list[Site]] = defaultdict(list)
    for s in sites:
        if s.check.startswith("value_"):
            fam_sites[s.check].append(s)
    for tag in BAD_VALUE_FAMILIES:
        fs = fam_sites.get(tag, [])
        mods = ", ".join(sorted({x.relpath.removeprefix(PKG + "/") for x in fs})) or "runtime helpers"
        count = str(len(fs)) if fs else "runtime"
        w(f"| `{tag}` | {count} | {mods} | {CHECK_NOTES[tag].split(': ', 1)[1]} |")
    w("")
    w("## Off the compile path")
    w("")
    w(
        "Modules that define checks but are not imported by the compile or verify stages. Their checks run"
    )
    w("only where a caller imports them, so a playbook can pass the gate without them.")
    w("")
    w("| Module | Sites | Importers (stem match) |")
    w("|---|---|---|")
    aux_mods: dict[str, int] = Counter(s.relpath for s in sites if s.stage == "aux")
    for rel, n in sorted(aux_mods.items()):
        stem = rel.rsplit("/", 1)[-1][:-3]
        imps = sorted(p.rsplit("/", 1)[-1] for p in inv.importers.get(stem, set()))
        w(f"| `{rel.replace(PKG + '/', '')}` | {n} | {', '.join(imps) or 'none'} |")
    if not aux_mods:
        w("None.")
    w("")
    lines_extra = render_extra(inv)
    lines.extend(lines_extra)
    _SITES_FOR_RENDER[:] = sites
    lines.extend(render_proven())
    w("## Scope")
    w("")
    w(
        f"Forwarders: {len(inv.forwarders)} emission calls pass on a code they receive from a caller, so their"
    )
    w("codes are the callers' sites above and are not listed twice. Forwarding sites:")
    w("")
    for rel, line, func, kind in sorted(set(inv.forwarders)):
        w(f"- `{rel.replace(PKG + '/', '')}::{func}` line {line} ({kind})")
    w("")
    w(
        "Scanned: every module under `fsr_playbooks/` except tests and the packages `llm/`, `harness/`,"
    )
    w(
        "`agent/` (the LLM agent loop, documented in `docs/GUARDS.md`). Run-time error envelopes of the"
    )
    w(
        'playbook-run and execution tools (`{"ok": false, "code": "unknown_playbook", ...}`) are'
    )
    w(
        "operation failures, not checks on a playbook, and carry no `severity`, so they are not listed."
    )
    w("")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Extra sections: box data, Jinja rendering, type checks, other checks.
# Every row is derived from the source; the notes are keyed by module path and
# the test fails when a derived module has no note.
# ---------------------------------------------------------------------------
PULL_FILES = (
    "fsr_playbooks/warmup.py",
    "fsr_playbooks/_catalog_meta.py",
    "tooling/provision_connector.py",
)
PULL_DIRS = ("tooling/probes/",)
WRITE_SQL = re.compile(
    r"\b(?:INSERT(?:\s+OR\s+REPLACE)?\s+INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+([a-z_]\w*)",
    re.I,
)
READ_SQL = re.compile(r"\b(?:FROM|JOIN)\s+([a-z_]\w*)", re.I)
API_RE = re.compile(r"^/api/[^\s]*$")
RENDER_ENGINE = {
    "SandboxedEnvironment": "local Jinja2 sandbox",
    "Environment": "local Jinja2 (no sandbox)",
    "from_string": "local Jinja2 template",
    "render_jinja": "live FSR engine (box endpoint)",
    "_render": "live FSR engine (box endpoint)",
}
OPERATOR_TOKENS = (
    "=",
    "!=",
    "<>",
    ">",
    ">=",
    "<",
    "<=",
    "like",
    "in",
    "notin",
    "contains",
    "between",
    "isnull",
    "exists",
)
TYPE_MODULES = (
    "compiler/jinja_typing.py",
    "compiler/typed_walker.py",
    "compiler/typed_args/field_validator.py",
    "compiler/typed_args/trigger.py",
    "compiler/resolver/normalizers.py",
    "compiler/grounded_shapes.py",
    "compiler/corpus_validator.py",
    "compiler/arg_validator.py",
    "compiler/connector_output_refs.py",
)
TYPE_FN_RE = re.compile(
    r"type|shape|arity|operator|normalize_op|filter|chain|satisf|"
    r"coerce|datetime|picklist|iri|validate|infer|terminal|leaf|group|"
    r"expand|enum|corpus",
    re.I,
)

# Hand notes: what each module checks, and what it compares the result to.
RENDER_NOTES: dict[str, str] = {
    "compiler/jinja_traps.py": "Lint-time Jinja traps: renders a few snippets against a local engine to flag the ones the FSR engine would fail on (PR #50).",
    "compiler/jinja_render.py": "No render. AST scan of bare names; flags names not in Jinja builtins, FSR globals or locals.",
    "compiler/jinja_checks.py": "No render. Parses each template (syntax) and checks filter and test names against the packaged registry.",
    "compiler/validator.py": "No render. Parses templates to read the vars.* paths they reference (for the route and undefined-name checks).",
    "compiler/jinja_typing.py": "No render. Parses an expression to infer the terminal type of a filter chain.",
    "compiler/jinja_traps.py": "No render. Parses each template to find runtime traps (dict methods on step outputs, default() without the null flag, date writes).",
    "compiler/render_paths.py": "No render. Extracts the vars.* paths each step consumes. TemplateSyntaxError is swallowed here, so jinja_checks reports it.",
    "compiler/local_render.py": "Renders in a sandbox against a sample trigger record and recorded connector shapes, with no box. Reports the reads that come out empty.",
    "compiler/skill_verify.py": "Renders each wired reference in a StrictUndefined sandbox against captured outputs. An undefined ref fails the wire.",
    "mcp_server/tools_analysis.py": "Local sandbox preview of step values (MCP analysis tools), against stub vars context.",
    "mcp_server/tools_compile.py": "Offline by default. When a live render function is supplied, the render uses the box engine (runtime-identical).",
    "mcp_server/tools_jinja.py": "Live: posts the template to the box's Jinja engine and returns the rendered value.",
    "mcp_server/tools_recipe.py": "Live: renders recipe leaves through the box engine while grounding a recipe.",
    "compiler/jinja_traps.py": "No render. Parses each template to find runtime traps (default() that misses None, unsafe methods, ISO and epoch-ms dates) before a run.",
    "doctor.py": "Environment self-check: confirms the Jinja engine is importable. Compares nothing about a playbook.",
}
TYPE_NOTES: dict[str, str] = {
    "compiler/jinja_typing.py": "Tier-3 type inference for pure Jinja expressions: the terminal type of a filter chain, checked against the consuming parameter type.",
    "compiler/typed_walker.py": "Typed walk of the graph: synthesizes the shape of vars.steps.<step> per branch and checks each downstream path against it.",
    "compiler/typed_args/field_validator.py": "Record filters (trigger `when:` and find_record `query`): each field against the module schema, each value against its field type and picklist.",
    "compiler/typed_args/trigger.py": "Trigger `when:` filter shapes: operator vocabulary, arity per operator, and wrapping of the value by field kind.",
    "compiler/resolver/normalizers.py": "Argument normalization per step type: coerces and types the literal arguments the step model accepts.",
    "compiler/grounded_shapes.py": "Recorded connector output shapes (from measured runs) used by the typed walk where no live probe is available.",
    "compiler/corpus_validator.py": "Enum-like keys mined from the playbook_steps corpus: flags a value that no observed sample uses.",
    "compiler/arg_validator.py": "Per-step arguments against the handler signature recorded in step_handlers.",
    "compiler/connector_output_refs.py": "Connector output refs: a connector step returns an envelope, so the ref is rewritten to .data.<field> when the author dropped it.",
}
BOXDATA_NOTE = {
    "tags": "Warm stores tag names only; nothing in the check stages compares a tag.",
    "teams": "Read by the resolver to map team names to IRIs.",
    "agents": "Read by the resolver to map agent names to IRIs.",
}
OTHER_NOTES: dict[str, str] = {
    "compiler/wire.py": "Boundary models for box payloads (what the appliance returns). Wire-shape errors stop a bad payload before it reaches a check.",
    "compiler/prewrite.py": "Publish gate: refuses a write that silently drops fields from the live playbook unless the caller acknowledges each drop.",
    "compiler/effect_inventory.py": "Effect inventory: a record write built only from literals, and a playbook with no effect step (nudges).",
    "compiler/skill_verify.py": "Skill wiring verification: renders each wired ref and checks it resolves before push.",
    "mcp_server/tools_verify.py": "Verify layer: runs the compile, the typed walk, the per-step schema checks and the optional live probe, and returns one punch list.",
    "mcp_server/tools_execution.py": "Publish and live checks: live op validation, connector healthcheck, prewrite gate. Operation failures are not listed as checks.",
    "compiler/parser.py": "YAML autofixes (mechanical foot-gun repairs, each reported as a warning), applied before the parse.",
}


def _strings_by_func(tree: ast.Module) -> list[tuple[str, int, str]]:
    out: list[tuple[str, int, str]] = []

    class V(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scope: list[str] = []

        def _fn(self, node: ast.AST) -> None:
            self.scope.append(node.name)  # type: ignore[attr-defined]
            self.generic_visit(node)
            self.scope.pop()

        visit_FunctionDef = _fn
        visit_AsyncFunctionDef = _fn
        visit_ClassDef = _fn

        def visit_Constant(self, node: ast.Constant) -> None:
            if isinstance(node.value, str):
                out.append(
                    (".".join(self.scope) or "<module>", node.lineno, node.value)
                )

    V().visit(tree)
    return out


def _pkg_and_tooling_files() -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    for base in (PKG, "tooling"):
        for path in sorted((REPO / base).rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            if (
                "__pycache__" in path.parts
                or "tests" in path.parts
                or "llm" in path.parts[len(REPO.parts) :]
            ):
                continue
            if rel.startswith(f"{PKG}/llm/") or path.name.startswith("test_"):
                continue
            files.append((rel, path))
    return files


def box_data_rows(inv: Inventory) -> tuple[list[str], list[str], list[str]]:
    """(table rows, endpoint rows, table names) for the warm/refresh pull."""
    schema = (REPO / "data" / "schema.sql").read_text()
    tables = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", schema)
    writers: dict[str, list[tuple[str, str, bool]]] = defaultdict(list)
    readers: dict[str, list[tuple[str, str]]] = defaultdict(list)
    endpoints: list[tuple[str, str, int, str]] = []  # (rel, func, line, endpoint)
    pulled_mods: set[str] = set()
    for rel, path in _pkg_and_tooling_files():
        tree = ast.parse(path.read_text())
        pull = rel in PULL_FILES or rel.startswith(PULL_DIRS)
        for func, line, text in _strings_by_func(tree):
            if pull and API_RE.match(text):
                endpoints.append((rel, func, line, text))
                pulled_mods.add(rel)
            for m in WRITE_SQL.finditer(text):
                if m.group(1).lower() in tables:
                    writers[m.group(1).lower()].append((rel, func, pull))
            for m in READ_SQL.finditer(text):
                if m.group(1).lower() in tables:
                    readers[m.group(1).lower()].append((rel, func))
    rows: list[str] = []
    for t in tables:
        ws = sorted({(r, f, p) for r, f, p in writers.get(t, [])})
        rs = sorted({(r, f) for r, f in readers.get(t, [])})
        pulled = [w for w in ws if w[2]]
        check_rs = [
            (r, f)
            for r, f in rs
            if module_stage(r, inv) not in ("aux", "tooling")
            and r.startswith(f"{PKG}/")
        ]
        other_rs = [(r, f) for r, f in rs if (r, f) not in check_rs]
        if pulled and not check_rs:
            status = "**pulled from the box, no check reads it**"
        elif pulled:
            status = "pulled from the box, read by checks"
        elif ws:
            status = "filled by other tooling (not the box pull)"
        else:
            status = "no writer found"
        note = BOXDATA_NOTE.get(t, "")
        fmt = lambda lst: (
            ", ".join(f"`{r.split('/', 1)[-1]}::{f}`" for r, f in lst[:4])
            + (f" (+{len(lst) - 4})" if len(lst) > 4 else "")
            or "--"
        )  # noqa: E731
        rows.append(
            f"| `{t}` | {fmt([(r, f) for r, f, _ in ws]) if ws else '--'} | "
            f"{fmt(check_rs)} | {fmt(other_rs)} | {status} | {note or '--'} |"
        )
    ep_rows = [
        f"| `{text}` | `{rel}::{func}` line {line} |"
        for rel, func, line, text in sorted(set(endpoints))
    ]
    return rows, ep_rows, tables


def render_rows(inv: Inventory) -> list[str]:
    rows: list[str] = []
    for rel, path in _pkg_and_tooling_files():
        if not rel.startswith(f"{PKG}/"):
            continue
        tree = ast.parse(path.read_text())
        scope: list[str] = []

        class V(ast.NodeVisitor):
            def _fn(self, node: ast.AST) -> None:
                scope.append(node.name)  # type: ignore[attr-defined]
                self.generic_visit(node)
                scope.pop()

            visit_FunctionDef = _fn
            visit_AsyncFunctionDef = _fn

            def visit_Call(self, node: ast.Call) -> None:
                name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else (
                        node.func.attr if isinstance(node.func, ast.Attribute) else ""
                    )
                )
                engine = RENDER_ENGINE.get(name, "")
                if (
                    not engine
                    and name == "render"
                    and isinstance(node.func, ast.Attribute)
                ):
                    recv = node.func.value
                    if isinstance(recv, ast.Name) and recv.id == "local_render":
                        engine = "local sandbox (local_render.render)"
                    elif (
                        isinstance(recv, ast.Call)
                        and isinstance(recv.func, ast.Attribute)
                        and recv.func.attr == "from_string"
                    ):
                        engine = "local Jinja2 template"
                if engine:
                    stage = (
                        module_stage(rel, inv)
                        if stage_for(rel, ".".join(scope)) == "aux"
                        else stage_for(rel, ".".join(scope))
                    )
                    rows.append(
                        f"| `{rel.replace(PKG + '/', '')}::{'.'.join(scope) or '<module>'}` | "
                        f"{node.lineno} | `{name}` | {engine} | {STAGE_TITLE.get(stage, stage)} | "
                        f"{RENDER_NOTES.get(rel.replace(PKG + '/', ''), '**no note**')} |"
                    )
                self.generic_visit(node)

        V().visit(tree)
    return rows


def type_rows(inv: Inventory) -> tuple[list[str], list[str]]:
    fn_rows: list[str] = []
    for rel in TYPE_MODULES:
        path = REPO / PKG / rel
        if not path.exists():
            continue
        tree = ast.parse(path.read_text())
        srcs = _function_sources(path.read_text(), tree)
        for fn in sorted(srcs):
            leaf = fn.split(".")[-1]
            if not TYPE_FN_RE.search(leaf):
                continue
            n = sum(
                1 for s in inv.sites if s.relpath == f"{PKG}/{rel}" and s.func == fn
            )
            fn_rows.append(f"| `{rel}::{fn}` | {n} | {needs_for(srcs[fn])} |")
    op_rows: list[str] = []
    trig = REPO / PKG / "compiler" / "typed_args" / "trigger.py"
    found = sorted(
        {
            v
            for _, _, v in _strings_by_func(ast.parse(trig.read_text()))
            if v in OPERATOR_TOKENS
        }
    )
    op_rows.append(
        f"Operators recognised by `typed_args/trigger.py` (string literals): "
        f"{', '.join('`' + o + '`' for o in found)}."
    )
    return fn_rows, op_rows


def other_rows(inv: Inventory) -> list[str]:
    rows: list[str] = []
    for rel, note in OTHER_NOTES.items():
        path = REPO / PKG / rel
        if not path.exists():
            rows.append(f"| `{rel}` | **missing** | {note} |")
            continue
        text = path.read_text()
        tree = ast.parse(text)
        srcs = _function_sources(text, tree)
        mode = sorted(
            {tok.strip() for src in srcs.values() for tok in needs_for(src).split(",")}
        ) or ["offline"]
        stem = rel.rsplit("/", 1)[-1][:-3]
        tests = sum(
            1
            for t in (REPO / PKG / "tests").rglob("*.py")
            if stem in t.read_text(errors="replace")
        )
        sites = sum(1 for s in inv.sites if s.relpath == f"{PKG}/{rel}")
        rows.append(
            f"| `{rel}` | {len(srcs)} | {sites} | {', '.join(mode)} | {tests} | {note} |"
        )
    return rows


def typed_model_rows() -> list[str]:
    """Pydantic argument models behind the typed step types (rules, derived)."""
    rows: list[str] = []
    for path in sorted((REPO / PKG / "compiler" / "typed_args").rglob("*.py")):
        if "__pycache__" in path.parts or path.name.startswith("test_"):
            continue
        rel = path.relative_to(REPO / PKG).as_posix()
        tree = ast.parse(path.read_text())
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [ast.unparse(b) for b in node.bases]
            if not any(b.split(".")[-1] in ("StrictArgs", "BaseModel") for b in bases):
                continue
            fields = required = literal = 0
            validators: list[str] = []
            for st in node.body:
                if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                    fields += 1
                    if st.value is None:
                        required += 1
                    if "Literal[" in ast.unparse(st.annotation):
                        literal += 1
                if isinstance(st, ast.FunctionDef) and any(
                    "validator" in ast.unparse(d) for d in st.decorator_list
                ):
                    validators.append(st.name)
            rows.append(
                f"| `{rel}` | `{node.name}` | {fields} | {required} | {literal} | "
                f"{', '.join(f'`{v}`' for v in validators) or '--'} |"
            )
    return rows


def render_extra(inv: Inventory) -> list[str]:
    lines: list[str] = []
    w = lines.append
    rows, ep_rows, tables = box_data_rows(inv)
    w("## Box data pulled by refresh and warm")
    w("")
    w(
        "Everything `fsrpb warm` and `fsrpb refresh` read from a box, and the store table it lands in. The"
    )
    w(
        'writers and readers come from the SQL literals in the source. "Read by checks" counts the readers in'
    )
    w(
        "stages 1 to 13. Every fetch is a live call to the box. The check that reads the data at compile or verify"
    )
    w("time is catalog-db (box-warmed, because the store was filled from a box).")
    w("")
    w(
        "| Table (fsr_reference.db) | Written by | Read by checks | Read by other code | Status | Note |"
    )
    w("|---|---|---|---|---|---|")
    w("\n".join(rows) if rows else "| -- | -- | -- | -- | -- | -- |")
    w("")
    w(
        "Endpoints requested from the box by the pull code (`/api/...` literals, mode: live call):"
    )
    w("")
    w("| Endpoint | Requested by |")
    w("|---|---|")
    w("\n".join(ep_rows) if ep_rows else "| -- | -- |")
    w("")
    w("## Jinja rendering")
    w("")
    w(
        "Every call site that renders or parses Jinja. Local engines run in this process against sample"
    )
    w(
        "data. The live engine posts to the box. The stage shows when each runs (compile, verify, live"
    )
    w("probe, publish or run). A row with a live engine is a live call.")
    w("")
    w("| Site | Line | Call | Engine | Runs in | What it compares the result to |")
    w("|---|---|---|---|---|---|")
    rrows = render_rows(inv)
    w("\n".join(rrows) if rrows else "| -- | -- | -- | -- | -- | -- |")
    w("")
    w("## Type checking")
    w("")
    w(
        "Where types are inferred or checked. Jinja expression types are inferred for pure expressions"
    )
    w(
        "(`jinja_typing`). Trigger and find_record filters are checked by `field_validator` and"
    )
    w(
        "`typed_args/trigger`. Picklist values are checked against the box-warmed catalog when present."
    )
    w("")
    fn_rows, op_rows = type_rows(inv)
    for module in TYPE_MODULES:
        if (REPO / PKG / module).exists():
            w(f"- `{module}`: {TYPE_NOTES.get(module, '**no note**')}")
    w("")
    for op in op_rows:
        w(op)
    w("")
    w("| Function | Sites emitted | Needs |")
    w("|---|---|---|")
    w("\n".join(fn_rows) if fn_rows else "| -- | -- | -- |")
    w("")
    w("## Typed step models (pydantic rules)")
    w("")
    w(
        "Every typed step type validates its arguments with a pydantic model (`StrictArgs` is"
    )
    w(
        "`extra=forbid`, so an unknown key is `unknown_param`). The model's errors are mapped by"
    )
    w(
        "`typed_args/_bridge.py` onto three codes: `missing_field`, `unknown_param`, and `bad_value`"
    )
    w(
        "for everything else. The rules listed here are the model's own fields and validators."
    )
    w("")
    w("| Model file | Model | Fields | Required | Literal fields | Validators |")
    w("|---|---|---|---|---|---|")
    tm = typed_model_rows()
    w("\n".join(tm) if tm else "| -- | -- | -- | -- | -- | -- |")
    w("")
    w("## Other checks")
    w("")
    w(
        "Checks outside the compile path: YAML autofixes, wire-shape conformance of box payloads, the"
    )
    w(
        "publish gate, the verify layer and live operation checks. `verify_write` and `debug_playbook_run`"
    )
    w(
        "are MCP tools of the FortiSOAR server, not of this repository, so they are not listed here."
    )
    w("")
    w(
        "| Module | Functions | Sites | Needs (union over functions) | Test files naming it | What it does |"
    )
    w("|---|---|---|---|---|---|")
    w("\n".join(other_rows(inv)))
    w("")
    return lines


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    global _GROUPS
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--write", action="store_true", help="write docs/CHECKS.md")
    ap.add_argument(
        "--pending-root",
        type=Path,
        default=None,
        help="source tree of an unmerged branch to list alongside main",
    )
    ap.add_argument(
        "--pending-label",
        default="PR",
        help="label for sites that exist only in --pending-root",
    )
    args = ap.parse_args(argv)
    _GROUPS = load_groups()
    inv = build(args.pending_root, args.pending_label)
    text = render(inv)
    if args.write:
        DOC.write_text(text)
        print(f"wrote {DOC.relative_to(REPO)}: {len(inv.sites)} sites", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

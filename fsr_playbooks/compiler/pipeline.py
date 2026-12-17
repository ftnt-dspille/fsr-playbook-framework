"""End-to-end compile entry: YAML text -> FSR JSON dict + errors.

Library-first: this is what every consumer (CLI, MCP, widget) calls.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .arg_validator import ArgValidator
from .catalog_warmth import unwarmed_catalog_finding
from .connector_output_refs import rewrite_connector_output_refs
from .corpus_validator import CorpusValidator
from .default_null_refs import normalize_default_null_refs
from .dict_method_refs import normalize_dict_method_refs
from .emitter import emit
from .errors import CompileError, ErrorCode
from .find_picklist_labels import normalize_find_picklist_labels
from .ir import Collection
from .linter import lint
from .parser import _autofix_yaml_footguns, parse_yaml
from .readiness import attach_readiness
from .reference_lint import reference_lint
from .resolver import Resolver
from .step_bracket_refs import normalize_step_bracket_refs
from .teaching import enrich_diagnostics
from .validator import validate
from .var_key_names import normalize_var_key_names

# Step fields the compiler/parser/emitter rely on. If the loaded `ir.Step`
# is missing any of these, an install is half-overwritten (a stale wheel
# shadowing the editable repo -- pilot E10) and compiles will crash with an
# opaque `TypeError: Step.__init__() got an unexpected keyword argument …`
# mid-run. We assert it loudly at the entrypoint instead.
_EXPECTED_STEP_FIELDS = frozenset({
    "id", "type", "name", "arguments", "next", "branches",
    "unlabeled_next", "comment", "description", "for_each",
})

_self_check_error: str | None = None
_self_checked = False


def _self_check() -> str | None:
    """Detect a half-overwritten / shadowed `fsr_playbooks` install (E10).

    Two cheap probes, run once and cached:

    1. The loaded `ir` and `parser` modules must come from the same package
       directory. A stale wheel shadowing the editable repo splits them.
    2. The loaded `ir.Step` dataclass must carry every field the compiler
       passes to it. A stale `ir.py` missing (e.g.) `description` is the exact
       corruption that crashed the pilot at compile time.

    Returns a human-readable problem string, or None when healthy.
    """
    global _self_checked, _self_check_error
    if _self_checked:
        return _self_check_error

    problem: str | None = None
    try:
        from dataclasses import fields as _dc_fields

        from . import ir as _ir_mod
        from . import parser as _parser_mod
        from .ir import Step as _Step

        ir_dir = Path(getattr(_ir_mod, "__file__", "") or "").resolve().parent
        parser_dir = Path(getattr(_parser_mod, "__file__", "") or "").resolve().parent
        if ir_dir != parser_dir:
            problem = (
                "fsr_playbooks install looks split: ir.py loaded from "
                f"{ir_dir} but parser.py from {parser_dir}. A stale "
                "fsr_playbooks (e.g. an old wheel in site-packages) is "
                "shadowing the editable repo -- `pip uninstall fsr_playbooks` "
                "the stale copy or reinstall `-e .`."
            )
        else:
            have = {f.name for f in _dc_fields(_Step)}
            missing = _EXPECTED_STEP_FIELDS - have
            if missing:
                problem = (
                    f"loaded ir.Step is missing fields {sorted(missing)} that "
                    f"the compiler depends on (loaded from {ir_dir}). This is a "
                    "half-overwritten install -- reinstall fsr_playbooks "
                    "(`pip install -e .`) and remove any stale copy."
                )
    except Exception as e:  # pragma: no cover - defensive
        problem = f"fsr_playbooks self-check failed to run: {e!r}"

    _self_check_error = problem
    _self_checked = True
    return problem


@dataclass
class CompileResult:
    fsr_json: dict[str, Any] | None = None
    errors: list[CompileError] = field(default_factory=list)
    ir: Collection | None = None

    @property
    def ok(self) -> bool:
        blocking = [e for e in self.errors if e.severity != "warning"]
        return not blocking and self.fsr_json is not None

    def compiled_json(self) -> dict[str, Any]:
        """The emitted collection of a result that compiled clean. Check `ok`
        first: a result with blocking errors has no emitted JSON."""
        if self.fsr_json is None:
            raise ValueError("no emitted JSON: check `ok` before reading it")
        return self.fsr_json

    @property
    def warnings(self) -> list[CompileError]:
        return [e for e in self.errors if e.severity == "warning"]


def resolve_step_types(coll: Collection, db_path: Path) -> list[CompileError]:
    """Bind every step's step type on a blocked IR so it can be emitted.

    ``compile_yaml`` returns the IR of a blocked playbook without resolving it, and
    ``emit()`` refuses an unbound step. Diagnostic and slip-probe pushes need a
    runnable copy of such a playbook (a trigger with its real step type); this runs
    the resolver over the IR for that purpose and returns its findings. Blocking
    findings stay blocking: the caller decides whether to emit.
    """
    resolver = Resolver(db_path)
    try:
        return resolver.resolve(coll)
    finally:
        resolver.close()


def compile_yaml(
    text: str, db_path: Path,
    lax_codes: set[str] | None = None,
    reference_lint_enabled: bool = True,
) -> CompileResult:
    """Compile YAML to FSR JSON, plus one warning when the catalog is not box-warmed.

    The warning (see ``catalog_warmth``) is appended once per call, on every
    return path, so verify and the push gate carry it through as well.
    """
    result = _compile_yaml(text, db_path, lax_codes, reference_lint_enabled)
    finding = unwarmed_catalog_finding(db_path)
    if finding is not None:
        result.errors.append(finding)
    return result


def _compile_yaml(
    text: str, db_path: Path,
    lax_codes: set[str] | None = None,
    reference_lint_enabled: bool = True,
) -> CompileResult:
    """Compile body; see :func:`compile_yaml`.

    lax_codes: iterable of ErrorCode values (or their str) to demote from
    error → warning before blocking checks fire. Use for round-trip Path B
    where unknown_param / unknown_connector should not block emission.

    reference_lint_enabled: run the compile-time reference lint (default on),
    which adds *warnings* for unresolvable `vars.steps.X.foo` references. Pass
    False for round-trip / decompile paths where producer shapes are partial.
    """
    self_check_problem = _self_check()
    if self_check_problem is not None:
        return CompileResult(errors=[CompileError(
            code=ErrorCode.INTERNAL,
            message=self_check_problem,
            path="<install>",
        )])

    # Accept every spelling of a code: the ErrorCode enum, its ``str()``
    # (``"ErrorCode.UNKNOWN_PARAM"``), its ``.value`` (``"unknown_param"``), and
    # its ``.name`` (``"UNKNOWN_PARAM"``). A caller passing the friendly
    # ``.value`` string used to silently never match (the scan only compared
    # ``str(e.code)``), so a lax request was quietly ignored.
    def _code_forms(c: Any) -> set[str]:
        forms = {str(c)}
        val, name = getattr(c, "value", None), getattr(c, "name", None)
        if val is not None:
            forms.add(str(val))
        if name is not None:
            forms.add(str(name))
        return forms

    lax_set: set[str] = set()
    for c in lax_codes or set():
        lax_set |= _code_forms(c)

    def _demote(errs: list[CompileError]) -> list[CompileError]:
        if not lax_set:
            return errs
        for e in errs:
            if e.severity == "error" and _code_forms(e.code) & lax_set:
                e.severity = "warning"
        return errs

    # Fix mechanically-fixable YAML foot-guns ONCE, at the entry, so the
    # corrected text flows to BOTH the parser and the raw-text linter. Doing it
    # only inside parse_yaml left the linter reading the original text, so a
    # quoted Norway boolean (`display: Yes`) still tripped the lint. Each fix is
    # surfaced as a warning -- never silent.
    autofix_warnings: list[CompileError] = []
    text = _autofix_yaml_footguns(text, autofix_warnings)

    coll, errs = parse_yaml(text)
    errs = _demote(errs)
    parse_blocking = [e for e in errs if e.severity != "warning"]
    if parse_blocking or coll is None:
        # Even on parse failure we attempt the raw-text linter so the
        # caller sees the foot-gun cause when the parser bails out on
        # a derived symptom (e.g. branches mapping that became {True:}).
        lint_errs = lint(text, coll, db_path=db_path)
        return CompileResult(errors=autofix_warnings + errs + lint_errs, ir=coll)

    all_warnings: list[CompileError] = autofix_warnings + [
        e for e in errs if e.severity == "warning"]
    # `vars.steps['Get_Joke']` renders empty at runtime; coerce it to the dotted
    # form before any check reads the references (validator, lint, typed walk).
    all_warnings.extend(normalize_step_bracket_refs(coll))
    # `.items` / `.keys` ... with no call resolve to the dict METHOD; read the key instead.
    all_warnings.extend(normalize_dict_method_refs(coll))
    # `| default([]) | length` fails on a present-but-null field; add the boolean flag.
    all_warnings.extend(normalize_default_null_refs(coll))

    def _blocked(errs: list[CompileError]) -> CompileResult:
        # Attach teaching examples to errors on high-foot-gun step types (0b).
        enrich_diagnostics(coll, errs)
        return CompileResult(errors=errs, ir=coll)

    # `my-key` / `a.b` set_variable keys: rename + rewrite refs, or block when unsafe.
    key_fixes = normalize_var_key_names(coll)
    all_warnings.extend(key_fixes)
    if any(e.severity == "error" for e in key_fixes):
        return _blocked(all_warnings)

    lint_errs = _demote(lint(text, coll, db_path=db_path))
    if any(e.severity != "warning" for e in lint_errs):
        return _blocked(lint_errs)
    all_warnings.extend(lint_errs)

    def _has_blocking(errs: list[CompileError]) -> bool:
        _demote(errs)
        blocking = [e for e in errs if e.severity != "warning"]
        all_warnings.extend(e for e in errs if e.severity == "warning")
        return bool(blocking)

    resolver = Resolver(db_path)
    try:
        errs = resolver.resolve(coll)
        if _has_blocking(errs):
            return _blocked(errs)
        errs = ArgValidator(resolver.conn).validate(coll)
        if not _has_blocking(errs):
            errs = CorpusValidator(resolver.conn).validate(coll)
        # find_record picklist filters: a label becomes the item's IRI (box catalog).
        all_warnings.extend(normalize_find_picklist_labels(coll, resolver.conn))
    finally:
        resolver.close()
    if _has_blocking(errs):
        return _blocked(errs)

    # Connector-output ref repair (warn-and-fix): rewrite
    # `vars.steps.<connstep>.<x>` → `.data.<field>` so a connector op's output
    # actually flows onward. Runs on the resolved IR BEFORE validate() and the
    # reference lint so they see the CORRECTED refs (no double-report), and
    # mutates the IR so `emit()` ships the fixed reference.
    all_warnings.extend(rewrite_connector_output_refs(coll, db_path))

    errs = _demote(validate(coll))
    if _has_blocking(errs):
        return _blocked(errs)

    # Reference lint (warning-only): catch a bad `vars.steps.X.foo` offline.
    # Runs last, on a fully-resolved IR; only its hard codes (now()) block -- see reference_lint.
    if reference_lint_enabled:
        lint_errs = reference_lint(coll, existing=all_warnings, db_path=str(db_path))
        all_warnings.extend(lint_errs)
        # Hard walker codes (now(): undefined on FortiSOAR) block; everything else stays advisory.
        if any(e.severity == "error" for e in lint_errs):
            return _blocked(all_warnings)
    # Readiness carrier: written after the resolver so connector steps carry the
    # catalog version. Runs after validation, so no check sees the carrier var.
    attach_readiness(coll.playbooks, coll.readiness, all_warnings)
    enrich_diagnostics(coll, all_warnings)

    return CompileResult(fsr_json=emit(coll), errors=all_warnings, ir=coll)

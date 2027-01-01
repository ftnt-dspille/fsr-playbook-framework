"""NormalizerMixin -- step argument normalization and step type dispatching."""
from __future__ import annotations

import difflib
import sqlite3
from typing import TYPE_CHECKING, Any

from ... import module_schema
from ..errors import CompileError, ErrorCode
from ..ir import Playbook, Step

# field/value validation for trigger filters against the warmed catalog.
from ..typed_args import FieldValueValidator

# scalar-field validation for the api_endpoint (Custom API Endpoint) trigger.
from ..typed_args.steps import expand_api_endpoint as _expand_api_endpoint_typed
from ..typed_args.steps import expand_approval as _expand_approval_typed

# friendly code/config -> canonical CodeSnippet expansion (Phase 2 model).
from ..typed_args.steps import expand_code_snippet as _expand_code_snippet_typed
from ..typed_args.steps import expand_create_task as _expand_create_task_typed

# decision branch-promotion + condition-key typo check (Phase 2 model).
from ..typed_args.steps import expand_decision as _expand_decision_typed

# friendly-duration → canonical TimeBased expansion (Phase 2 model).
from ..typed_args.steps import expand_delay as _expand_delay_typed

# friendly delete_record -> canonical cyops_utilities DELETE expansion (Phase 2).
from ..typed_args.steps import expand_delete_record as _expand_delete_record_typed

# find_record scalar-field type validation (validation-only; Phase 2 model).
from ..typed_args.steps import expand_find_record as _expand_find_record_typed

# ingest_bulk_feed envelope validation (IngestBulkFeed; for_each mode logic
# owned by the emitter, collection/operation checks owned by the lint layer).
from ..typed_args.steps import expand_ingest_bulk_feed as _expand_ingest_bulk_feed_typed

# scalar-field validation for manual_input (transform stays imperative) (Phase 2).
from ..typed_args.steps import expand_manual_input as _expand_manual_input_typed

# post-write record-trigger (start_on_create/update/delete) module→resource +
# when→fieldbasedtrigger expansion, catalog-bound via a resolve_module callback.
from ..typed_args.steps import (
    expand_post_create_update as _expand_post_create_update_typed,
)

# scalar-flag validation for the record-action trigger (start + module) (Phase 2).
from ..typed_args.steps import expand_record_action as _expand_record_action_typed

# friendly module -> canonical collection IRI for record-write steps (Phase 2).
from ..typed_args.steps import expand_record_crud as _expand_record_crud_typed

# P5 lighter envelope validation-only models (transform stays imperative).
from ..typed_args.steps import expand_send_email as _expand_send_email_typed
from ..typed_args.steps import expand_set_api_keys as _expand_set_api_keys_typed

# set_variable arg-shape typing lives in the typed-args layer too (Phase 2,
# first per-step-type model). The reserved-key rename still runs earlier in
# the RewriterMixin; this only owns the arg_list → flat-dict unwrap.
from ..typed_args.steps import expand_set_variable as _expand_set_variable_typed
from ._constants import SHORT_TYPE_TO_FSR

# Field-based-trigger `when:` typing now lives in the typed-args layer. The
# operator tables + `_wrap_like_value` are re-exported here for backward
# compatibility: tests and callers import them FROM THIS MODULE, so they are
# unused locally and pyflakes wants to delete them.
#
# The suppressions must sit on each NAME, never once on the opening `import (`
# line. isort rewrites this block, and an opening-line suppression does not
# survive the rewrite -- F401 then removes the re-exports on the next --fix,
# which is exactly how `_TRIGGER_OPS` briefly stopped being importable here.
from ..typed_args.trigger import (  # isort: skip
    _TRIGGER_OP_ALIASES,  # noqa: F401
    _TRIGGER_OP_REWRITE,  # noqa: F401
    _TRIGGER_OPS,  # noqa: F401
    _wrap_like_value,  # noqa: F401
    expand_when as _expand_when_typed,
)
from ._constants import _looks_like_uuid


def _rewrite_query_filter_ops(
    query: Any, path: str, errors: list[CompileError],
) -> None:
    """Rewrite substring operators on a record-step query filter, in place.

    The `/api/query/<module>` layer historically had no scalar `contains` --
    the same gap the field-based trigger has, so this reuses the trigger's
    rewrite table and wildcard wrapper rather than growing a second vocabulary.
    `like` with an explicit `%` is the canonical substring match the query
    layer honours. While `contains`/`startswith` also work on FSR 8.0.0-6034
    (live-verified), `like` with `%` is the safe cross-version form.

        {"field": "description", "operator": "like", "_operator": "like",
         "value": "%test%", "type": "primitive"}

    Both `operator` and `_operator` are rewritten: the platform reads the
    former and the designer reads the latter, and a step where they disagree
    renders with the wrong operator selected in the UI.
    """
    if not isinstance(query, dict):
        return
    filters = query.get("filters")
    if not isinstance(filters, list):
        return
    for i, f in enumerate(filters):
        if not isinstance(f, dict):
            continue
        # `op:` (the trigger spelling) is an alias, never a key the wire keeps.
        if "op" in f and not f.get("operator"):
            f["operator"] = f.get("_operator") or f["op"]
            f.setdefault("_operator", f["operator"])
        f.pop("op", None)
        orig = f.get("operator") or f.get("_operator")
        if not isinstance(orig, str):
            continue
        key = orig.lower()
        if key not in _TRIGGER_OP_REWRITE:
            continue
        op, wrap = _TRIGGER_OP_REWRITE[key]
        value, changed = _wrap_like_value(f.get("value"), wrap)
        f["operator"] = op
        f["_operator"] = op
        if changed:
            f["value"] = value
        errors.append(CompileError(
            code=ErrorCode.BAD_VALUE, check="value_record", severity="warning",
            message=(f"operator {orig!r} has no scalar FSR equivalent "
                     f"-- compiling to {op!r} with a {wrap}-wrapped "
                     f"`%` pattern (SQL LIKE)"),
            path=f"{path}.query.filters[{i}].operator",
        ))



# Trigger keys seen across the playbook corpus (abstract_trigger and
# cybersponse.action rows of playbook_steps) plus the documented friendly keys.
# An unknown key on a trigger was folded into its arguments and dropped.
_TRIGGER_OPTION_KEYS = {"step_variables", "__triggerLimit", "triggerOnReplicate", "triggerOnSource"}
# One corpus abstract_trigger is a data-ingestion trigger; its wire keys are valid.
_INGESTION_TRIGGER_KEYS = {
    "@id", "@type", "agentId", "batch_preference", "connector_action", "connector_action_inputs",
    "connector_icon", "connector_label", "connector_mapping", "connector_name", "connector_version",
    "createUser_id", "default", "description", "event_id", "exit_if_running", "installed_by",
    "modifyUser_id", "poll", "sample_data", "schedule", "start_time", "tag", "trigger_condition",
    "type", "uuid",
}
_RECORD_ACTION_FRIENDLY = {"module", "modules", "button_label", "title", "requires_record", "run_mode",
                           "inputs", "inputVariables", "mock_result"}
_RECORD_ACTION_CANONICAL = _TRIGGER_OPTION_KEYS | {
    "inputVariables", "resources", "route", "singleRecordExecution", "noRecordExecution",
    "executeButtonText", "displayConditions", "_promptexpanded", "showToasterMessage",
}


# The Execute-dialog field shape per formType, as FSR's own playbook designer saves it
# (surveyed across a live 8.0 box). formType is the key the dialog reads: an input with
# no formType draws no field, and when no input draws one the Execute menu item does
# nothing at all -- no dialog, no run, no error (live-verified on 8.0). dataType/type
# follow from the formType; `lookup` takes its type from the target module, so it is
# not filled here.
_TRIGGER_INPUT_SHAPES: dict[str, tuple[str, str] | None] = {
    "text": ("text", "string"),
    "textarea": ("text", "string"),
    "richtext": ("text", "string"),
    "html": ("text", "string"),
    "password": ("text", "string"),
    # text-dataType sub-formats (webAddress.html family)
    "email": ("text", "string"),
    "url": ("text", "string"),
    "domain": ("text", "string"),
    "ipv4": ("text", "string"),
    "ipv6": ("text", "string"),
    "phone": ("text", "string"),
    "filehash": ("text", "string"),
    "integer": ("integer", "integer"),
    "decimal": ("decimal", "number"),
    "datetime": ("datetime", "integer"),
    "checkbox": ("checkbox", "boolean"),
    "dynamicList": ("dynamicList", "array"),
    "file": ("file", "string"),
    "emailTemplate": ("emailTemplate", "string"),
    "object": ("object", "object"),
    "picklist": ("picklist", "picklists"),
    "multiselectpicklist": ("multiselectpicklist", "picklists"),
    "lookup": None,
}
_TRIGGER_INPUT_NEEDS_SOURCE = {"picklist", "multiselectpicklist", "lookup"}

# Operators FSR's visibilityQuery filters accept (friendly `visible_when:` keys).
_VISIBLE_WHEN_OPS = ("eq", "neq", "lt", "lte", "gt", "gte", "in", "nin", "isnull")
_VISIBLE_WHEN_LIST_OPS = {"in", "nin"}


def _picklist_data_source(list_name: str) -> dict[str, Any]:
    """The dataSource a picklist field carries: every value of one managed list,
    in display order. Shape from a live 8.0.1 playbook (the bare `picklist:` key
    is not stored by FSR, so the dataSource is the whole binding)."""
    return {
        "model": "picklists",
        "query": {
            "sort": [{"field": "orderIndex", "direction": "ASC"}],
            "logic": "AND",
            "filters": [{"field": "listName__name", "value": list_name, "operator": "eq"}],
        },
    }


# Default value FSR writes on an emailTemplate field when none is set.
_EMAIL_TEMPLATE_DEFAULT = {"content": "", "selectedTemplate": None, "subject": None}


def _complete_trigger_input_variables(
    input_vars: Any, path: str, errors: list[CompileError],
) -> Any:
    """Give each record-action trigger input the shape the Execute dialog needs.

    `{name: x}` is the documented shorthand; on its own it draws no field. A missing
    formType defaults to a text field, a missing label to the name in title case, and
    dataType/type follow from the formType. Explicit keys always win. Malformed entries
    and formTypes the dialog does not know are errors/warnings rather than a silently
    dead button.
    """
    if not isinstance(input_vars, list):
        errors.append(CompileError(
            code=ErrorCode.BAD_VALUE, check="value_step_args",
            message="inputVariables must be a list of inputs, each `{name: ...}`",
            path=path,
        ))
        return input_vars
    out = []
    for i, iv in enumerate(input_vars):
        if isinstance(iv, str) and iv:
            iv = {"name": iv}
        if not isinstance(iv, dict) or not isinstance(iv.get("name"), str) or not iv["name"]:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message=(f"inputVariables[{i}] has no `name:` -- every input needs one; "
                         "it is the key the playbook reads as vars.input.params.<name>"),
                path=f"{path}[{i}]",
                suggestion="write it as `{name: my_input}`",
            ))
            out.append(iv)
            continue
        iv = dict(iv)
        form = iv.setdefault("formType", "text")
        iv.setdefault("label", iv["name"].replace("_", " ").strip().title())
        if form not in _TRIGGER_INPUT_SHAPES:
            _fnear = difflib.get_close_matches(
                str(form), sorted(_TRIGGER_INPUT_SHAPES), n=1, cutoff=0.6)
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                severity="warning",
                message=(f"inputVariables[{i}] ({iv['name']!r}): formType {form!r} is not one "
                         "the Execute dialog is known to draw; the field may not appear"),
                path=f"{path}[{i}].formType",
                suggestion=(f"did you mean {_fnear[0]!r}? one of: "
                            if _fnear else "one of: ") + ", ".join(_TRIGGER_INPUT_SHAPES),
                near=_fnear[0] if _fnear else None,
            ))
        else:
            shape = _TRIGGER_INPUT_SHAPES[form]
            if shape:
                iv.setdefault("dataType", shape[0])
                iv.setdefault("type", shape[1])
            if form in _TRIGGER_INPUT_NEEDS_SOURCE and not iv.get("dataSource"):
                errors.append(CompileError(
                    code=ErrorCode.MISSING_FIELD,
                    severity="warning",
                    message=(f"inputVariables[{i}] ({iv['name']!r}): a {form} field needs "
                             "`dataSource:` (the picklist or module it offers); without it "
                             "the field has nothing to choose from"),
                    path=f"{path}[{i}].dataSource",
                ))
        out.append(iv)
    return out

class NormalizerMixin:
    """Methods for normalizing step arguments and dispatching by step type."""

    conn: sqlite3.Connection

    # The Resolver (resolver/__init__.py) composes this mixin with
    # CatalogLookupMixin (catalog.py), PicklistMixin (picklists.py), and
    # ConnectorArgsMixin (connector_args.py). The attrs/methods below are
    # provided by those siblings at runtime; declared here under TYPE_CHECKING
    # only so mypy can resolve them while checking this mixin in isolation.
    # Keep these signatures in sync with their real definitions.
    if TYPE_CHECKING:
        # from CatalogLookupMixin (catalog.py)
        _UNIVERSAL_STEP_KEYS: set[str]
        def step_type(self, short_or_canonical: str) -> sqlite3.Row | None: ...
        def suggest_step_type(self, name: str) -> str | None: ...
        def handler_for_step_type(self, step_type_row: sqlite3.Row) -> str | None: ...
        def resolve_module_name(
            self, raw: str, path: str, errors: list[CompileError],
        ) -> str: ...
        def module_unique_columns(self, module: str) -> list[str] | None: ...
        def resolve_config_id(
            self, connector: str, config_name: str | None = None,
        ) -> str | None: ...
        def operation_param_rules(
            self, connector: str, op: str,
        ) -> list[tuple[str, str | None, str | None]]: ...
        def operation_param_required_rules(
            self, connector: str, op: str,
        ) -> list[tuple[str, str | None, str | None, bool, str | None]]: ...

        @staticmethod
        def _check_unknown_keys(
            a: dict, kind: str, friendly: set[str], canonical: set[str],
            path: str, errors: list[CompileError],
        ) -> bool: ...

        # from PicklistMixin (picklists.py)
        _INPUT_FIELD_KINDS: dict[str, dict[str, Any]]
        _INPUT_FIELD_TITLE: dict[str, str]
        def _resolve_picklist_friendly_tokens(
            self, step: Step, path: str, errors: list[CompileError],
        ) -> None: ...
        def _suggest_specific_kind(self, name: str, label: str) -> str | None: ...

        # from ConnectorArgsMixin (connector_args.py)
        def _resolve_connector_args(
            self, step: Step, path: str, errors: list[CompileError],
        ) -> None: ...
        def _resolve_workflow_reference_args(
            self, step: Step, path: str, errors: list[CompileError],
            pb_by_name: dict[str, Playbook],
        ) -> None: ...
        def _resolve_trigger_tenant_playbook_args(
            self, step: Step, path: str, errors: list[CompileError],
        ) -> None: ...

    def _resolve_step(
        self, step: Step, path: str, errors: list[CompileError],
        pb_by_name: dict[str, Playbook] | None = None,
        pb_name: str | None = None,
    ) -> None:
        st = self.step_type(step.type)
        if st is None:
            sug = self.suggest_step_type(step.type)
            # Common authoring mistake: `type: for_each` (or `forEach`,
            # `for-each`, `foreach`). `for_each` is a step *modifier*,
            # not a step type -- surface that explicitly so the agent
            # doesn't waste turns guessing alternative step names.
            if step.type and step.type.lower().replace("-", "_") in {
                "for_each", "foreach"
            }:
                msg = (
                    "for_each is a step modifier, not a step type. "
                    "Remove `type: for_each` and instead attach a "
                    "`for_each:` block (sibling to `arguments:`) on the "
                    "step you want to iterate -- e.g. `type: "
                    "create_record` / `update_record` / "
                    "`workflow_reference` with `for_each: {item: '{{ "
                    "vars.list }}', parallel: false}`."
                )
                errors.append(CompileError(
                    code=ErrorCode.UNKNOWN_STEP_TYPE,
                    message=msg,
                    path=f"{path}.type",
                    suggestion=msg,
                ))
                return
            if step.type == "insert_record":
                errors.append(CompileError(
                    code=ErrorCode.UNKNOWN_STEP_TYPE,
                    message=(
                        "`insert_record` was removed -- it was a legacy alias "
                        "for `create_record` (both compile to InsertData). Use "
                        "`type: create_record` instead."
                    ),
                    path=f"{path}.type",
                    near="create_record",
                    suggestion="did you mean 'create_record'?",
                ))
                return
            # A record-action (Execute-menu / right-click) trigger is NOT its own
            # short type -- it is `start` WITH a `module:`, which this resolver
            # switches to `cybersponse.action` below. Authors reasonably guess a
            # name like `record_action` / `start_on_action` / `manual_action`, and
            # plain edit-distance cannot help: the answer is a different ARGUMENT
            # on a type they already know, not a nearby name. `start_on_action` in
            # particular matches `start_on_update` closely enough that the generic
            # suggestion actively points the wrong way.
            lowered = step.type.lower()
            if "action" in lowered or lowered in ("record_trigger", "manual_trigger"):
                msg = (
                    f"unknown step type: {step.type!r}. A record-action trigger "
                    "(the module's Execute menu) is not a separate type -- use "
                    "`type: start` WITH a `module:`, e.g.\n"
                    "  - type: start\n"
                    "    name: Start\n"
                    "    module: alerts\n"
                    "    button_label: Do the thing\n"
                    "    requires_record: true      # false = no record context\n"
                    "    run_mode: per_record       # or once_for_all\n"
                    "`type: start` with no `module:` stays a designer/referenced "
                    "trigger. See `step_help('start')` for the full arg schema."
                )
                errors.append(CompileError(
                    code=ErrorCode.UNKNOWN_STEP_TYPE,
                    message=msg,
                    path=f"{path}.type",
                    near="start",
                    suggestion=msg,
                ))
                return
            errors.append(CompileError(
                code=ErrorCode.UNKNOWN_STEP_TYPE,
                message=f"unknown step type: {step.type!r}",
                path=f"{path}.type",
                near=sug,
                suggestion=f"did you mean {sug!r}?" if sug else None,
            ))
            return
        if _unauthorable(step.type, st):
            near = _UNAUTHORABLE_NEAR.get(st["name"])
            errors.append(CompileError(
                code=ErrorCode.UNKNOWN_STEP_TYPE,
                message=(
                    f"`{step.type}` is not a step type this compiler can build: no "
                    "playbook in the library uses it and its arguments are not "
                    "known, so whatever it is given compiles to a step that does "
                    "nothing at runtime."
                    + (f" Use `type: {near}`." if near else
                       " Use one of the documented step types (step_help).")),
                path=f"{path}.type",
                near=near,
                suggestion=f"did you mean {near!r}?" if near else None,
            ))
            return
        step.step_type_uuid = st["uuid"]
        step.step_type_name = st["name"]
        step.handler = self.handler_for_step_type(st)

        # `type: start` covers both flavors of manual trigger. If the
        # author bound a module, switch the resolved step type to
        # `cybersponse.action` (record-listing Execute menu / right-click).
        # Otherwise stay on `cybersponse.abstract_trigger` (designer-only
        # manual). Either way the playbook is still runnable from the
        # designer Run button.
        if step.type == "start" and isinstance(step.arguments, dict):
            if step.arguments.get("module") or step.arguments.get("modules"):
                action_row = self.conn.execute(
                    "SELECT * FROM step_types WHERE name = ?",
                    ("cybersponse.action",),
                ).fetchone()
                if action_row is not None:
                    step.step_type_uuid = action_row["uuid"]
                    step.step_type_name = action_row["name"]
                    step.handler = self.handler_for_step_type(action_row)
                self._normalize_record_action_args(step, path, errors, pb_name)

        if step.type in ("start_on_create", "start_on_update", "start_on_delete"):
            self._normalize_post_create_update_args(step, path, errors, pb_name)

        if step.type == "api_endpoint":
            self._normalize_api_endpoint_args(step, path, errors)

        if step.type in ("create_record", "update_record"):
            self._normalize_record_crud_args(step, path, errors)

        if step.type == "find_record":
            self._normalize_find_record_args(step, path, errors)

        if step.type == "delay":
            self._normalize_delay_args(step, path, errors)

        if step.type == "code_snippet":
            self._normalize_code_snippet_args(step, path, errors)

        if step.type == "manual_input":
            self._normalize_manual_input_args(step, path, errors)
        if step.type == "decision":
            self._normalize_decision_args(step, path, errors)
        if step.type == "send_email":
            self._normalize_send_email_args(step, path, errors)
        if step.type == "create_task":
            self._normalize_create_task_args(step, path, errors)
        if step.type == "set_api_keys":
            self._normalize_set_api_keys_args(step, path, errors)
        if step.type == "approval":
            self._normalize_approval_args(step, path, errors)
        if step.type == "ingest_bulk_feed":
            self._normalize_ingest_bulk_feed_args(step, path, errors)

        # `stop` / `end` synthesize the canonical Utils: No Operation call,
        # then fall through to connector arg resolution. `utilities` (the
        # editor's "Utilities" palette entry) is the same connector-family
        # alias, but defaults ONLY `connector` -- the author picks the utility
        # op (convert_json_to_csv, make_cyops_request, …); it then falls
        # through to connector arg resolution like the rest. `send_email` is
        # the same kind of alias, but defaults BOTH `connector: smtp` and
        # `operation: send_email` (the friendly author never spells either).
        if step.type in ("stop", "end", "utilities"):
            a = step.arguments if isinstance(step.arguments, dict) else {}
            a.setdefault("connector", "cyops_utilities")
            if step.type in ("stop", "end"):  # no-op terminals only
                a.setdefault("operation", "no_op")
                a.setdefault("config", "")
                a.setdefault("params", {})
            step.arguments = a
        if step.type == "send_email":
            a = step.arguments if isinstance(step.arguments, dict) else {}
            a.setdefault("connector", "smtp")
            a.setdefault("operation", "send_email")
            step.arguments = a

        # `delete_record` synthesizes the cyops_utilities make_cyops_request
        # DELETE call, then falls through to connector arg resolution.
        if step.type == "delete_record":
            self._normalize_delete_record_args(step, path, errors)

        # Per-step-type argument validation
        if step.type == "connector" or step.type in (
                "stop", "end", "delete_record", "utilities", "send_email"):
            self._resolve_connector_args(step, path, errors)
            # message block still applies to connector steps -- fall through.
        elif step.type == "workflow_reference":
            self._resolve_workflow_reference_args(step, path, errors, pb_by_name or {})
        elif step.type == "trigger_tenant_playbook":
            self._resolve_trigger_tenant_playbook_args(step, path, errors)
        elif step.type == "set_variable":
            self._normalize_set_variable_args(step, path, errors)
        elif step.type == "start":
            self._normalize_start_args(step, path, errors)
        # decision: no further ref-checking in v1 -- args are free-form jinja.

        # message: posts a collaboration comment after the step runs.
        # Supported on all step types except delay (Wait) and set_api_keys,
        # which the FSR engine doesn't wire a post_message call for.
        _NO_MESSAGE_TYPES = {
            "delay", "set_api_keys",
            "start", "start_on_create", "start_on_update", "start_on_delete",
        }
        if (step.type not in _NO_MESSAGE_TYPES
                and isinstance(step.arguments, dict)
                and isinstance(step.arguments.get("message"), dict)):
            self._normalize_message_block(step, path, errors)

    def _normalize_record_action_args(
        self, step: Step, path: str, errors: list[CompileError],
        pb_name: str | None = None,
    ) -> None:
        """Fill canonical args for record-bound triggers.

        Friendly inputs:
          module:           single module name (or modules: [list])
          button_label:     Trigger Button Label -- what the user sees in the
                            Execute menu. Defaults to blank, in which case FSR
                            shows the *playbook* name (NOT the step name).
                            Don't reuse the step's `name:` for this; that field
                            names the canvas node, not the button.
          requires_record:  bool, default True. False = "Does not require record
                            input to run" -- button shows on the module listing's
                            Execute menu but no record context is passed.
          run_mode:         'per_record' (default) | 'once_for_all' -- when
                            requires_record=True, controls whether the playbook
                            fires once per selected record or once for all.

        Everything else fills with the canonical defaults observed across the
        live FSR corpus.
        """
        import uuid as _uuidmod
        a = step.arguments if isinstance(step.arguments, dict) else {}
        if self._check_unknown_keys(
            a, "start (record action)", _RECORD_ACTION_FRIENDLY, _RECORD_ACTION_CANONICAL, path, errors,
        ):
            return
        # Scalar-flag type validation via the typed-args layer
        # (`typed_args.steps.expand_record_action`, model `RecordActionArgs`).
        # Validation-only -- it never mutates `a`; the canonical transform below
        # (route uuid5, displayConditions, the noRecordExecution/
        # singleRecordExecution flag pair) stays here. Catches a mistyped
        # `run_mode`/`requires_record` that would otherwise silently mis-route.
        _expand_record_action_typed(a, path, errors)
        # Trigger Button Label -- separate from step.name. Empty means
        # FSR will show the playbook name in the Execute menu.
        button_label = a.pop("button_label", None) or a.pop("title", None) or ""
        if not button_label and pb_name:
            button_label = pb_name
            errors.append(CompileError(
                code=ErrorCode.MISSING_FIELD,
                message=(f"`button_label:` not set on {step.type} -- "
                         f"defaulting to playbook name {pb_name!r}; set "
                         "`button_label:` explicitly to override"),
                path=f"{path}.arguments.button_label",
                severity="warning",
            ))
        modules_raw = a.pop("module", None) or a.pop("modules", None) or a.get("resources")
        if isinstance(modules_raw, str):
            modules = [modules_raw]
        elif isinstance(modules_raw, list):
            modules = [str(m) for m in modules_raw]
        else:
            modules = []
        if not modules:
            modules = ["alerts", "incidents"]
            errors.append(CompileError(
                code=ErrorCode.MISSING_FIELD,
                message=(f"`module:` not set on {step.type} -- defaulting to "
                         "[alerts, incidents]; set `module:` explicitly to "
                         "override"),
                path=f"{path}.arguments.module",
                severity="warning",
            ))
        requires_record = bool(a.pop("requires_record", True))
        run_mode = a.pop("run_mode", "per_record")
        # FSR's `title` is the persisted Trigger Button Label.
        a["title"] = button_label
        a["resources"] = modules
        # Deterministic route UUID so re-pushes stay stable. Hash from
        # the title + resources keeps the action button identity consistent
        # across imports.
        if not a.get("route"):
            seed = (button_label or step.name or "") + "|" + ",".join(sorted(modules))
            a["route"] = str(_uuidmod.uuid5(_uuidmod.NAMESPACE_OID, seed))
        # Two ways to declare the Execute form: the friendly `inputs:` list
        # (expanded here, same as manual_input's) or the raw `inputVariables:`
        # escape hatch. Both at once is ambiguous, so it is an error.
        if "inputs" in a:
            raw_inputs = a.pop("inputs")
            if "inputVariables" in a:
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_record",
                    message=("a start step takes `inputs:` (friendly) or "
                             "`inputVariables:` (raw), not both"),
                    path=f"{path}.arguments",
                    suggestion="keep `inputs:` and drop `inputVariables:`",
                ))
            else:
                a["inputVariables"] = self._expand_input_variables(
                    raw_inputs, path, errors)
        a.setdefault("inputVariables", [])
        a["inputVariables"] = _complete_trigger_input_variables(
            a["inputVariables"], f"{path}.arguments.inputVariables", errors)
        # ACTION_TRIGGER input shape (bundle lines 34560-34564): one
        # `{{vars.request.data["<name>"]}}` entry per declared input variable,
        # plus the record list. With no input variables, params stays the empty
        # array the live corpus uses.
        input_vars = a.get("inputVariables") or []
        _iv_names = [iv["name"] for iv in input_vars
                     if isinstance(iv, dict) and isinstance(iv.get("name"), str)]
        _dupes = sorted({n for n in _iv_names if _iv_names.count(n) > 1})
        if _dupes:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_record",
                severity="warning",
                message=(
                    f"inputVariables declares {_dupes} more than once -- "
                    "the duplicates fold into one params mapping, but they "
                    "are almost always an editing artifact; keep one entry "
                    "per name"
                ),
                path=f"{path}.arguments.inputVariables",
            ))
        params_shape: Any = {
            # Percent-formatting on purpose: this is a Jinja template literal,
            # so an f-string would have to quadruple every brace to emit the
            # two Jinja needs (`{{{{vars...}}}}`).
            iv["name"]: '{{vars.request.data["%s"]}}' % iv["name"]  # noqa: UP031
            for iv in input_vars
            if isinstance(iv, dict) and iv.get("name")
        } or []
        a.setdefault("step_variables", {"input": {"params": params_shape,
                                                  "records": "{{vars.input.records}}"}})
        a.setdefault("triggerOnSource", True)
        a.setdefault("triggerOnReplicate", False)
        # noRecordExecution: True = "Does not require record input to run".
        # singleRecordExecution: True = per-record run; False = once for all.
        # When requires_record=False, run_mode is irrelevant.
        a["noRecordExecution"] = not requires_record
        a["singleRecordExecution"] = (requires_record and run_mode == "per_record")
        a.setdefault("__triggerLimit", True)
        a.setdefault("executeButtonText", "Execute")
        a.setdefault("showToasterMessage", {"visible": False, "messageVisible": True})
        # Empty per-module display filter -- button shows for all records.
        a.setdefault("displayConditions",
                     {m: {"sort": [], "limit": 30, "logic": "AND", "filters": []}
                      for m in modules})
        # trigger_filter: friendly alias for the canonical fieldbasedtrigger.
        if "trigger_filter" in a and "fieldbasedtrigger" not in a:
            a["fieldbasedtrigger"] = a.pop("trigger_filter")
        step.arguments = a

    def _normalize_post_create_update_args(
        self, step: Step, path: str, errors: list[CompileError],
        pb_name: str | None = None,
    ) -> None:
        """Canonical args for cybersponse.post_create / post_update / post_delete.

        Friendly inputs:
          module:  single module name (or modules: [list]).
          when:    optional fieldbasedtrigger filter -- fires only when the
                   query matches the post-write record state (the pre-delete
                   state for post_delete), OR (for post_update) when the listed
                   fields *changed*.
                   Shape: {logic: AND|OR, filters: [{field, op, value?}]}
                   `op: changed` needs no value (post_update only).

        Emits the canonical FSR shape: resource/resources, step_variables,
        fieldbasedtrigger.
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        if "condition" in a:
            # Accepted as a universal step key but never read by a record
            # trigger: live, a start_on_create with `condition:` compiled
            # clean and the playbook ran on every alert.
            errors.append(CompileError(
                code=ErrorCode.UNKNOWN_PARAM,
                message=f"{step.type}: `condition` is not read by a record trigger; "
                        f"the playbook would run on every record",
                path=f"{path}.arguments.condition",
                suggestion="filter with `when: {logic: AND, filters: [{field, op, value}]}`",
            ))
            return
        _FRIENDLY = {"module", "modules", "when", "trigger_filter",
                     "mock_result"}
        _CANONICAL = {
            "resource", "resources", "step_variables", "triggerOnSource",
            "triggerOnReplicate", "__triggerLimit", "fieldbasedtrigger",
            "useMockOutput",
            # Trigger schema version (post-update only in corpus, e.g. "2.0.2").
            "version",
        }
        if self._check_unknown_keys(
            a, step.type, _FRIENDLY, _CANONICAL, path, errors,
        ):
            return
        # Delegate the friendly→canonical transform to the typed-args layer
        # (`typed_args.steps.expand_post_create_update`), which owns
        # `PostCreateUpdateArgs` and the module→resource/resources + when→
        # fieldbasedtrigger transform, byte-for-byte with the body it replaces
        # (same setdefaults, same empty-default-to-[alerts, incidents] +
        # warning). `resolve_module_name` is threaded in as a callback because
        # module canonicalization needs the catalog. Already-set canonical
        # keys win -- the transform uses `setdefault`, never clobbering.
        new = _expand_post_create_update_typed(
            a, step.type, path, errors, self.resolve_module_name,
        )
        if new is None:
            return  # not a dict -- leave step.arguments untouched
        # Field/value validation against the warmed catalog. Runs after the
        # filter tree is structurally valid. With multiple resolved modules a
        # field may legitimately exist on only some of them, so a finding is
        # emitted only when it holds for *every* module (invalid everywhere).
        modules = new.get("resources", []) or [new.get("resource", "alerts")]
        self._validate_trigger_fields(new, modules, path, errors)
        step.arguments = new

    def _normalize_delete_record_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """delete_record → cyops_utilities.make_cyops_request (method DELETE).

        FortiSOAR has no first-class delete step type; deletion is performed by
        a connector step hitting the internal API. Grounded on real corpus
        playbooks (4 DELETE-method cyops_utilities steps).

        Friendly inputs (exactly one targeting mode required):
          record:  a single record IRI ('/api/3/<module>/<uuid>') or '@id'
                   jinja -- deleted directly.
          module + record_id:  build '/api/3/<module>/<record_id>'.
          module + query:  bulk delete via '/api/3/delete-with-query/<module>';
                   `query` is a filter dict {logic, filters:[…]} (json-encoded
                   into the request body) or a raw jinja/string body.
          show_deleted:  bool -- append '?$showDeleted=true' (default true for the
                   query form, false for single-record).
          iri / method / body:  raw escape hatches (passed through verbatim).
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        _FRIENDLY = {"record", "record_id", "module", "modules", "query",
                     "show_deleted"}
        _CANONICAL = {"connector", "operation", "operationTitle", "config",
                      "params", "iri", "method", "body"}
        if self._check_unknown_keys(
            a, step.type, _FRIENDLY, _CANONICAL, path, errors,
        ):
            return
        # Bulk delete filters go through the same substring-operator rewrite as
        # find_record's, before the query is json-encoded into the request body.
        _rewrite_query_filter_ops(a.get("query"), path, errors)
        # Delegate the friendly→canonical transform to the typed-args layer
        # (`typed_args.steps.expand_delete_record`), which owns the
        # `DeleteRecordArgs` model. `resolve_module_name` is threaded in because
        # module canonicalization needs the catalog. A ``None`` return means
        # "leave unchanged" (not a dict, or a hard targeting error was appended).
        new = _expand_delete_record_typed(
            a, path, errors, self.resolve_module_name,
        )
        if new is not None:
            step.arguments = new

    def _normalize_api_endpoint_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Canonical args for ``cybersponse.api_call`` (the API-Endpoint trigger).

        Friendly inputs:
          route:                  the endpoint name -- becomes the URL path
                                  segment exposed at
                                  ``POST /api/triggers/1/<route>``.
          authentication_methods: optional. Defaults to **token-based**
                                  (``[""]``) -- the only mode that exposes
                                  the route at ``/api/triggers/1/<route>``
                                  (no ``deferred/`` prefix). The empty-string
                                  wire value is awkward to write and read, so
                                  it's the default; authors never need to spell
                                  ``authentication_methods: [""]``. Set
                                  ``["anonymous"]`` for No-Auth or ``["Basic"]``
                                  for HTTP Basic (both route at
                                  ``deferred/<route>``).

        Trigger infrastructure fields (``__triggerLimit``, ``triggerOnSource``,
        ``triggerOnReplicate``, ``step_variables``) are auto-filled to the
        canonical shape FSR's designer emits, mirroring the other trigger step
        types -- so the minimal clean form

            - name: Start
              type: api_endpoint
              route: lookup_ip

        compiles to the same wire shape as a fully-specified token-based
        trigger. Live-grounded on an exported private playbook (see
        ``tests/test_owners_private_api_trigger.py``).
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        # Scalar type-validation via the typed-args layer (`typed_args.steps.
        # expand_api_endpoint`, model `ApiEndpointArgs`). Validation-only -- it
        # never mutates `a`; the token-based auth default + trigger-infra
        # setdefaults below stay here. Catches a wrong-typed `route`/auth list
        # that would otherwise silently produce a malformed trigger.
        _expand_api_endpoint_typed(a, path, errors)
        _FRIENDLY = {"route", "authentication_methods", "mock_result", "condition"}
        _CANONICAL = {
            "step_variables", "triggerOnSource", "triggerOnReplicate",
            "__triggerLimit", "useMockOutput", "version",
        }
        if self._check_unknown_keys(
            a, step.type, _FRIENDLY, _CANONICAL, path, errors,
        ):
            return
        # Token-based is the sane default -- it's the only auth mode that
        # exposes the playbook at `POST /api/triggers/1/<route>` (the
        # `deferred/`-prefixed modes aren't invokable that way). The wire
        # value is the awkward empty-string `[""]`; fill it so authors never
        # have to write `authentication_methods: [""]`.
        a.setdefault("authentication_methods", [""])
        # Expose the inbound HTTP request body + query params to the playbook
        # at `vars.steps.<name>.input.params.{api_body,api_params}`.
        a.setdefault("step_variables", {
            "input": {
                "params": {
                    "api_body": "{{vars.request.data}}",
                    "api_params": "{{vars.request.params}}",
                },
            },
        })
        a.setdefault("triggerOnSource", True)
        a.setdefault("triggerOnReplicate", False)
        a.setdefault("__triggerLimit", True)
        step.arguments = a

    def _validate_trigger_fields(
        self, a: dict, modules: list[str], path: str,
        errors: list[CompileError],
    ) -> None:
        """Validate `fieldbasedtrigger` filters against the catalog.

        Silent no-op when there are no filters or no resolved modules. Each
        module is validated into its own bucket; a finding is promoted only
        when present for every module. Buckets are keyed by error `path`
        (stable across modules for a given filter) -- the messages embed the
        module name and per-module valid lists, so they would never intersect.
        A field/value valid on any one module is therefore never flagged.
        """
        fbt = a.get("fieldbasedtrigger")
        if not isinstance(fbt, dict):
            return
        filters = fbt.get("filters")
        if not isinstance(filters, list) or not filters or not modules:
            return
        validator = FieldValueValidator(self.conn)
        validator.label_compare_is_error = True
        per_module: list[dict[str | None, CompileError]] = []
        for m in modules:
            bucket: list[CompileError] = []
            validator.validate_trigger_filters(filters, m, path, bucket)
            per_module.append({e.path: e for e in bucket})
        common = set(per_module[0])
        for keys in per_module[1:]:
            common &= set(keys)
        for key in sorted(common, key=lambda p: p or ""):
            errors.append(per_module[0][key])

    def _expand_when(
        self, when, step_type: str, path: str, errors: list[CompileError],
    ):
        """Compile a friendly `when:` block into a `fieldbasedtrigger` dict.

        Delegates to the typed-args layer (`typed_args.trigger.expand_when`),
        which owns the `WhenGroup`/`WhenLeaf` models, the operator
        alias/rewrite/wildcard-wrap semantics, and nested AND/OR authoring.
        """
        return _expand_when_typed(when, step_type, path, errors)

    def _normalize_record_crud_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Friendly `module: alerts` → canonical IRI keys.

        - create_record (InsertData):
            module → collection ('/api/3/<m>')
        - update_record (UpdateRecord):
            module → collectionType ('/api/3/<m>')
            record → collection    (the targeted record IRI; `collection:` is
            rejected on update -- it was the record IRI but collided with
            create's module-IRI `collection`, the #1 record-CRUD footgun)

        `module:` is mandatory on create/update (an explicit canonical IRI key
        is an escape hatch). find_record's handler takes `module:` directly;
        nothing to do there. Already-set canonical keys win -- never clobber.
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        _FRIENDLY = {"module", "mock_result", "condition", "record", "fields",
                     "field_operations", "tags_operation", "operation", "link",
                     "unlink",
                     # Uniqueness-conflict settings on create_record; the
                     # typed layer turns these into resource.__replace /
                     # resource.__fieldsToUpdate.
                     "on_conflict", "update_fields"}
        _CANONICAL = {
            "collection", "collectionType", "resource", "operation",
            "fieldOperation", "__recommend", "_showJson", "step_variables",
            "__bulk", "for_each",
            # Tag merge semantics on record writes; observed enum value:
            # "OverwriteTags" (other values exist in the FSR UI).
            "tagsOperation",
            # Upsert mode flag (InsertData with is_upsert=true).
            "is_upsert",
            # Connector-mode insert/update: config UUID + version string.
            "config", "version",
        }
        if self._check_unknown_keys(
            a, step.type, _FRIENDLY, _CANONICAL, path, errors,
        ):
            return

        # `field_operations: {recordTags: Append}` → wire `fieldOperation`.
        #
        # Per-field merge intent, as used by 349 of 370 update steps on a live
        # 7.x box (almost always for recordTags). This maps the friendly key to
        # the wire key; it does NOT promise the platform honours it.
        #
        # MEASURED, 8.0 lab box, 12 combinations of operation / fieldOperation /
        # tagsOperation, writing recordTags=[Incoming] over a seeded
        # [KeepMe, AlsoKeep]: every single one REPLACED the tag list. Append,
        # Overwrite, Replace, fieldOperation Append/Overwrite/lowercase,
        # tagsOperation OverwriteTags/AppendTags, and omitting the keys entirely
        # all produced [Incoming]. Scalar fields were written in every case.
        #
        # So a `resource.recordTags` write is destructive on 8.0 regardless of
        # these keys. Whether they bite on 7.x, or on relationship fields rather
        # than tags, is NOT established -- do not tell authors this key protects
        # existing tags until that is measured.
        if "field_operations" in a and "fieldOperation" not in a:
            fo = a.pop("field_operations")
            if isinstance(fo, dict):
                a["fieldOperation"] = fo
                # Re-measured on 8.0 and still inert: every combination of
                # operation / fieldOperation / tagsOperation REPLACED the tag
                # list, including on the upsert endpoint with __replace "true"
                # and with recordTags named in __fieldsToUpdate. The only
                # append is `link:`.
                #
                # Warned rather than dropped, because silence is the whole
                # problem: the step compiles green, runs green, and quietly
                # loses every tag that was already on the record.
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_record",
                    severity="warning",
                    message=(
                        "`field_operations:` has no effect on 8.0 -- a "
                        "`fields:` write REPLACES a multi-value field whatever "
                        "this is set to, so existing tags are lost silently."
                    ),
                    path=f"{path}.field_operations",
                    suggestion=(
                        "to append, move the value to `link:` "
                        "(e.g. `link: {recordTags: [...]}`), which is the only "
                        "mechanism measured to add without replacing"
                    ),
                ))
            else:
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_record",
                    message=("`field_operations:` must be a mapping of "
                             "field name → Append|Overwrite"),
                    path=f"{path}.field_operations",
                ))
        else:
            a.pop("field_operations", None)

        # `tags_operation: OverwriteTags` → wire `tagsOperation`.
        if "tags_operation" in a and "tagsOperation" not in a:
            a["tagsOperation"] = a.pop("tags_operation")
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_record",
                severity="warning",
                message=(
                    "`tags_operation:` has no effect on 8.0 -- the tag list is "
                    "replaced by a `fields:` write regardless of this key."
                ),
                path=f"{path}.tags_operation",
                suggestion="to append tags, use `link: {recordTags: [...]}`",
            ))
        else:
            a.pop("tags_operation", None)

        # `link: {indicators: [...]}` → `resource.__link`, the ONLY mechanism
        # measured to actually append to a multi-value field.
        #
        # A plain `fields:` write replaces the collection outright (2 linked
        # indicators + write 1 => 1 remain). `__link` adds without disturbing
        # what is there (2 + link 1 => 3, and unrelated tags survive). It is
        # what the platform's own escalation engine uses to attach alerts and
        # assets to a case.
        #
        # Values may be bare uuids or IRIs. `__link` rides inside the `resource`
        # payload because that dict becomes the PUT body.
        #
        # `unlink:` is the same primitive in reverse (`resource.__unlink`),
        # measured on 8.0: 2 linked indicators, unlink 1, leaves 1. Detaching
        # otherwise means reading the collection, removing one entry and
        # writing the rest back through `fields:` -- which races anything else
        # touching that record, and drops the lot if the read comes back short.
        for friendly, wire in (("link", "__link"), ("unlink", "__unlink")):
            val = a.pop(friendly, None)
            if val is None:
                continue
            if isinstance(val, dict):
                res = a.setdefault("resource", {})
                if isinstance(res, dict):
                    res.setdefault(wire, val)
            else:
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_record",
                    message=(f"`{friendly}:` must be a mapping of relationship "
                             f"name -> list of record uuids/IRIs to "
                             + ("attach" if friendly == "link" else "detach")),
                    path=f"{path}.{friendly}",
                ))

        # NB: `operation:` enum drift is already checked by the corpus
        # validator, which also supplies a near-match suggestion and skips
        # Jinja-valued operations. Don't duplicate it here.

        # Delegate the friendly module->IRI transform to the typed-args layer
        # (`typed_args.steps.expand_record_crud`), which owns `RecordCrudArgs`.
        # `resolve_module_name` is threaded in because module canonicalization
        # needs the catalog. A ``None`` return means "leave unchanged" (input
        # wasn't a dict). The picklist-token rewrite below stays in the resolver
        # (catalog-bound), running on the rewritten arguments.
        new = _expand_record_crud_typed(
            a, step.type, path, errors, self.resolve_module_name,
        )
        if new is not None:
            a = new
        step.arguments = a

        # An update names the record it writes. Without `record:` the step
        # compiles, imports, and fails at run time with nothing to update;
        # every one of the 1342 update steps in the reference corpus sets it.
        if step.type == "update_record" and not a.get("collection"):
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_record",
                message="update_record has no `record:` -- it has nothing to write to",
                path=f"{path}.arguments.record",
                suggestion=("set the IRI, e.g. `record: \"{{ vars.input.records[0]['@id'] }}\"` "
                            "or `record: \"{{ vars.steps.find[0]['@id'] }}\"`"),
            ))

        # An upsert with nothing to match on is not an upsert.
        #
        # `/api/3/upsert/<m>` reconciles duplicates by the module's UNIQUE
        # CONSTRAINT -- `sourceId` on alerts, `cVEID` on CVEs. A payload that
        # omits those columns gives it no natural key, so it INSERTS every
        # single run: three runs leave three records, each carrying whatever
        # that run wrote. Nothing errors, the run is green, and the symptom
        # (each record holding one tag, or one value) reads exactly like an
        # append or an update that is silently failing -- which is a much
        # harder thing to go looking for than a missing field.
        #
        # Warned, never blocked: the constraint can be satisfied by a Jinja
        # value the compiler cannot see through, and a module may legitimately
        # have no constraint at all. Silent when the catalog cannot answer.
        coll = a.get("collection")
        if (step.type == "create_record"
                and isinstance(coll, str)
                and coll.startswith("/api/3/upsert/")):
            module = coll[len("/api/3/upsert/"):]
            unique = self.module_unique_columns(module)
            resource = a.get("resource")
            if unique and isinstance(resource, dict):
                missing = [c for c in unique if c not in resource]
                if missing:
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_record",
                        severity="warning",
                        message=(
                            f"upsert on `{module}` does not set "
                            f"{', '.join(repr(c) for c in missing)} -- the "
                            f"column(s) it matches duplicates on. With no "
                            f"natural key in the payload it inserts a NEW "
                            f"record on every run instead of updating."
                        ),
                        path=f"{path}.arguments.fields",
                        suggestion=(
                            f"set {', '.join(repr(c) for c in missing)} in "
                            f"`fields:`, or drop the upsert if a new record "
                            f"per run is what you want"
                        ),
                    ))

        # Friendly picklist tokens → IRIs. If the resource payload sets a
        # picklist-backed field to a bare string label (e.g. status:
        # "Closed"), rewrite to the canonical /api/3/picklists/<uuid>
        # IRI so callers don't have to spell out the `| picklist(...)`
        # filter in every write. Jinja expressions and existing IRIs
        # pass through untouched.
        self._resolve_picklist_friendly_tokens(step, path, errors)

    def _normalize_find_record_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Friendly `filters:` form → wire `query:` envelope.

        Handler signature is `find_data(module, query, partial=True, **kw)`.
        The friendly form lets authors write flat `filters:` / `limit:` /
        `logic:` instead of the raw wire `query: {sort: [], limit, logic,
        filters: [{type: primitive, field, value, operator, _operator}]}`.
        An existing `query:` is still accepted (back-compat).
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        _FRIENDLY = {"filters", "limit", "logic", "relationships", "sort",
                     "select", "max_relations"}
        _CANONICAL = {
            "module", "query", "partial", "mock_result", "condition",
            "step_variables", "checkboxFields",
        }
        self._check_unknown_keys(
            a, step.type, _FRIENDLY, _CANONICAL, path, errors,
        )
        # Scalar-field type validation via the typed-args layer
        # (`typed_args.steps.expand_find_record`), which owns the `FindRecordArgs`
        # model. Validation-only -- runs before the friendly→canonical transform.
        _expand_find_record_typed(a, path, errors)

        # Phase B1: friendly `filters:` → wire `query:` envelope.
        # Only transform when `filters:` is present AND `query:` is not
        # (an explicit `query:` wins -- back-compat for authored wire shapes).
        friendly_filters = isinstance(a.get("filters"), list) and "query" not in a
        if friendly_filters:
            filters_in = a.pop("filters")
            limit = a.pop("limit", 30)
            logic = a.pop("logic", "AND")
            # `sort:` -- authors write [{field, direction}]; the editor also
            # persists `_fieldName`/`_fieldTitle` on each entry (observed on
            # every sorted step in the shipped Solution Pack playbooks), so
            # fill them in rather than emitting a half-populated row the
            # designer would render blank.
            sort_in = a.pop("sort", None)
            wire_sort: list[dict[str, Any]] = []
            for so in (sort_in or []):
                if isinstance(so, str):
                    so = {"field": so}
                if not isinstance(so, dict):
                    continue
                fld = so.get("field")
                wire_sort.append({
                    "field": fld,
                    "direction": (so.get("direction") or "ASC").upper(),
                    "_fieldName": so.get("_fieldName", fld),
                    "_fieldTitle": so.get("_fieldTitle", fld),
                })
            wire_filters = []
            date_module = module_schema.module_name(a.get("module"))
            for f in filters_in:
                if not isinstance(f, dict):
                    wire_filters.append(f)
                    continue
                # A date filter sent as `primitive` is a 400 from /api/query. The inference
                # below only runs when `type` is absent, so an explicit `primitive` on a date
                # field with an epoch-number value slipped through (proven-slips row 16b).
                fval = f.get("value")
                if (f.get("type") == "primitive"
                        and isinstance(fval, (int, float)) and not isinstance(fval, bool)
                        and module_schema.is_datetime_field(self.conn, date_module, f.get("field"))):
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_record",
                        message=(f"find_record filter on date field {f.get('field')!r} sets "
                                 f"type: primitive with the number {fval!r} -- /api/query answers "
                                 f"400 for a primitive date filter (live: Internal Server Error)"),
                        path=f"{path}.arguments.filters",
                        suggestion=("drop `type: primitive` so the date filter is sent as datetime, "
                                    "or give an ISO 8601 string value with type: primitive"),
                    ))
                ftype = f.get("type") or (
                    "datetime" if module_schema.is_datetime_field(
                        self.conn, date_module, f.get("field")) else "primitive")
                wf: dict[str, Any] = {"type": ftype}
                wf["field"] = f.get("field")
                wf["value"] = f.get("value")
                # `op:` is the trigger `when:` spelling, and models carry it
                # over. Unread here, it rode to the wire beside a defaulted
                # `operator: eq` -- `op: contains` searched for an exact name
                # and the step found nothing, green at compile time.
                op = f.get("operator") or f.get("op") or "eq"
                if (f.get("operator") and f.get("op")
                        and str(f["operator"]).lower() != str(f["op"]).lower()):
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_record",
                        message=(f"filter on {f.get('field')!r} sets both "
                                 f"operator: {f['operator']!r} and op: "
                                 f"{f['op']!r}"),
                        path=f"{path}.arguments.filters",
                        suggestion="keep one: operator",
                    ))
                wf["operator"] = op
                wf["_operator"] = op
                # Carry through any extra keys the author set (e.g. _value)
                for k, v in f.items():
                    if k not in ("type", "field", "value", "operator", "op"):
                        wf.setdefault(k, v)
                wire_filters.append(wf)
            a["query"] = {
                "sort": wire_sort,
                "limit": limit,
                "logic": logic,
                "filters": wire_filters,
            }
            # `select:` → query.__selectFields. The editor only persists that
            # projection when checkboxFields is truthy (see the pop below), so
            # asking for a projection has to turn the flag on -- otherwise the
            # field list is silently discarded a few lines later and the step
            # fetches full records.
            select_in = a.pop("select", None)
            if isinstance(select_in, (list, tuple)) and select_in:
                a["query"]["__selectFields"] = list(select_in)
                a["checkboxFields"] = True
            a.setdefault("checkboxFields", False)

        # Substring operators (`contains`, `startswith`, …) → `like` with a
        # wildcard-wrapped value. Runs after the friendly→wire transform so it
        # covers both the `filters:` form and a hand-authored `query:`.
        _rewrite_query_filter_ops(a.get("query"), path, errors)

        # `relationships: true` → append `?$relationships=true` to module
        if a.get("relationships") is True:
            mod = a.get("module")
            if isinstance(mod, str) and "$relationships=true" not in mod:
                a["module"] = mod + ("&" if "?" in mod else "?") + "$relationships=true"
            a.pop("relationships", None)

        # `max_relations: N` → `&$fsr_max_relation_count=N`.
        #
        # Caps how many related records come back per relationship. The shipped
        # playbooks pair it with `$relationships=true` in 60+ steps (values seen
        # live: 10, 15, 100, 500, 1000, 5000, 10000), because expanding
        # relationships without a cap can pull an unbounded child set -- the
        # asset/identity link tables on a busy box run to hundreds of thousands
        # of rows. Only meaningful alongside relationships.
        _mrc = a.pop("max_relations", None)
        if isinstance(_mrc, int):
            mod = a.get("module")
            if isinstance(mod, str) and "$fsr_max_relation_count=" not in mod:
                a["module"] = mod + ("&" if "?" in mod else "?") + \
                    f"$fsr_max_relation_count={_mrc}"
            if "$relationships=true" not in str(a.get("module", "")):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_record",
                    severity="warning",
                    message=(
                        "`max_relations:` caps expanded relationships but "
                        "`relationships: true` is not set -- the cap has no "
                        "effect without relationship expansion"
                    ),
                    path=f"{path}.max_relations",
                ))

        # `limit:` must ALSO ride on the module as `?$limit=N`.
        #
        # query.limit alone is ignored at execution: the handler pages the
        # module endpoint, and the page size comes from the query string, not
        # the body. Live-verified by seeding a lab box with 120 matching
        # records -- `query.limit: 5000` returned 30, and so did a `limit` at
        # argument level; moving it onto the module returned all 120.
        #
        # This is a silent-wrong failure, which is why the limit is emitted in
        # BOTH places: the body value keeps the wire shape faithful to what the
        # editor round-trips, while the suffix is what actually takes effect.
        # Without it a playbook validates clean, runs green, and quietly
        # processes only the first 30 records.
        _q = a.get("query")
        _limit = _q.get("limit") if isinstance(_q, dict) else None
        if isinstance(_limit, int) and _limit != 30:
            mod = a.get("module")
            if isinstance(mod, str) and "$limit=" not in mod:
                a["module"] = mod + ("&" if "?" in mod else "?") + f"$limit={_limit}"

        # Editor rule (bundle line 34498): query.__selectFields only persists
        # when checkboxFields is truthy; otherwise the editor deletes it before
        # POST so a stale field projection doesn't ship.
        q = a.get("query")
        if isinstance(q, dict) and not a.get("checkboxFields"):
            q.pop("__selectFields", None)

        self._validate_find_record_fields(a, friendly_filters, path, errors)

    def _validate_find_record_fields(
        self, a: dict, friendly: bool, path: str, errors: list[CompileError],
    ) -> None:
        """Filter / sort / projection fields and picklist values against the
        module -- the same checks a trigger's filters get. A find on a field
        the module does not have, or on a picklist value from the wrong list
        (`state: Open`), otherwise compiles clean and quietly matches nothing.
        """
        module = module_schema.module_name(a.get("module"))
        q = a.get("query")
        if not module or not isinstance(q, dict):
            return
        validator = FieldValueValidator(self.conn)
        # The validator appends `.filters[i]` itself.
        base = f"{path}.arguments" if friendly else f"{path}.arguments.query"
        if isinstance(q.get("filters"), list):
            validator.validate_filters(q["filters"], module, base, errors)
        named: list[tuple[str, str]] = []
        for i, so in enumerate(q.get("sort") or []):
            field = so.get("field") if isinstance(so, dict) else None
            if isinstance(field, str):
                named.append((field, f"{path}.arguments.sort[{i}].field"))
        for i, f in enumerate(q.get("__selectFields") or []):
            named.append((f, f"{path}.arguments.select[{i}]"))
        validator.validate_field_names(named, module, errors)

    def _normalize_send_email_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Friendly SMTP email step -- a `SendMail` connector-family alias.

        The connector/op defaults (`connector: smtp`, `operation: send_email`)
        are applied in the caller's connector-family defaulting block; this
        method owns only the unknown-key check + scalar type-validation. The
        smtp connector's `send_email` op takes `body`/`from` natively (no
        rename -- verified live on 8.0), so the friendly author surface is the
        flat email fields (`to`/`subject`/`body`/`from`/`cc`/`bcc`/
        `attachments`); `_resolve_connector_args` auto-lifts them into `params:`
        + stamps `version`/`operationTitle` from the catalog.
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        # `display_name` is the connector envelope's friendly spelling of wire
        # `arguments.name`; send_email is a connector-family alias, so a pulled
        # send_email step carries it and must be able to recompile. Its absence
        # here is what made the live round-trip test fail on content the box
        # itself produced.
        _FRIENDLY = {"body", "from", "display_name"}
        _CANONICAL = {
            "to", "body", "from", "cc", "bcc", "subject", "attachments",
            "config", "connector", "version", "params", "operation",
            "operationTitle", "step_variables", "display_name",
        }
        if self._check_unknown_keys(
            a, step.type, _FRIENDLY, _CANONICAL, path, errors,
        ):
            return
        # Scalar type-validation via the typed-args layer (`typed_args.steps.
        # expand_send_email`, model `SendEmailArgs`). Validation-only -- never
        # mutates `a`. Catches a wrong-typed to/cc/subject that would otherwise
        # ride through.
        _expand_send_email_typed(a, path, errors)
        step.arguments = a

    def _normalize_create_task_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Friendly ManualTask (CreateTask).

        The editor hardcodes `collection: tasks` (bundle line 37569) and wraps
        the task module form fields into `resource`. We accept an authored
        `resource:` and fill the collection; the resource is POSTed as-is.
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        _CANONICAL = {"collection", "resource", "step_variables", "message"}
        if self._check_unknown_keys(
            a, step.type, set(), _CANONICAL, path, errors,
        ):
            return
        a.setdefault("collection", "tasks")
        a.setdefault("resource", {})
        # Scalar type-validation via the typed-args layer (`typed_args.steps.
        # expand_create_task`, model `CreateTaskArgs`). Validation-only --
        # never mutates `a`; runs after the collection/resource setdefaults.
        # Catches a wrong-typed resource (e.g. a string) that would otherwise
        # ride through.
        _expand_create_task_typed(a, path, errors)
        step.arguments = a

    def _normalize_set_api_keys_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """SetAPIKeys -- `public_key`/`private_key` (both jinja-capable). No
        compile-time transform; the controller only validates UI state."""
        a = step.arguments if isinstance(step.arguments, dict) else {}
        _CANONICAL = {"public_key", "private_key"}
        self._check_unknown_keys(a, step.type, set(), _CANONICAL, path, errors)
        # Scalar type-validation via the typed-args layer (`typed_args.steps.
        # expand_set_api_keys`, model `SetApiKeysArgs`). Validation-only -- never
        # mutates `a`. Catches a wrong-typed public_key/private_key (e.g. a
        # list) that would otherwise ride through.
        _expand_set_api_keys_typed(a, path, errors)
        step.arguments = a

    def _normalize_approval_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Friendly Approval.

        The editor hardcodes `collection: approvals` (bundle line 37501) and
        builds an `approvals` record under `resource` (assignedTo / owners /
        userOwners / approvaldescription / status). We fill the collection and
        pass the author's `resource` / `response_mapping` / `timeout` through.
        Legacy `approvers` is accepted but not synthesized (the editor migrates
        it into `resource.assignedTo`/`owners` on save).
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        _CANONICAL = {
            "collection", "resource", "response_mapping", "timeout",
            "step_variables", "approvers",
        }
        if self._check_unknown_keys(
            a, step.type, set(), _CANONICAL, path, errors,
        ):
            return
        a.setdefault("collection", "approvals")
        a.setdefault("resource", {})
        # Scalar type-validation via the typed-args layer (`typed_args.steps.
        # expand_approval`, model `ApprovalArgs`). Validation-only -- never
        # mutates `a`; runs after the collection/resource setdefaults. Catches a
        # wrong-typed resource/timeout (e.g. `timeout: "soon"`) that would
        # otherwise ride through.
        _expand_approval_typed(a, path, errors)
        step.arguments = a

    def _normalize_ingest_bulk_feed_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Friendly IngestBulkFeed -- bulk-ingest sibling of Create Record.

        Inherits InsertDataCtrl (renders insertData.html); POSTs to
        /api/ingest-feeds/<module> and deletes operation/fieldOperation
        (implicitly upsert). The author writes canonical-shaped ``collection``
        + ``resource`` + ``for_each`` directly -- there is no friendly->canonical
        rename here, so this is validation-only. The semantic invariants the
        editor enforces (collection must start /api/ingest-feeds/, no
        operation/fieldOperation) are owned by the lint layer
        (rulesets/_shared.py), and the for_each loop-mode normalization
        (parallel/batch_size pruning, batch_size defaulting) is owned by the
        emitter's _clean_step_arguments -- so this layer neither mutates nor
        duplicates either.
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        # Scalar type-validation via the typed-args layer (`typed_args.steps.
        # expand_ingest_bulk_feed`, model `IngestBulkFeedArgs`). Validation-only
        # -- never mutates `a`. Catches a wrong-typed collection/resource (e.g.
        # `collection: 123`, `resource: "x"`) that would otherwise ride through.
        _expand_ingest_bulk_feed_typed(a, path, errors)
        step.arguments = a

    def _expand_input_variables(
        self, raw: Any, path: str, errors: list[CompileError],
    ) -> list[dict[str, Any]]:
        """Expand the friendly `inputs:` list into FSR's canonical
        inputVariables shape.

        Used by `manual_input` (`inputs:`) and by a record-action start step
        (`inputs:` on `type: start` with `module:`), so one friendly form drives
        both input forms.

        Friendly per-field keys:
          name      -- required; variable name (referenced after resume as
                      `vars.steps.<step_name>.input.<name>`, or on a start step as
                      `vars.input.params.<name>`)
          kind      -- required; one of the keys of `_INPUT_FIELD_KINDS`
                      (text, textarea, richtext, html, password, email, url,
                      domain, ipv4, ipv6, filehash, phone, integer, decimal,
                      checkbox, datetime, select, multiselect, picklist,
                      multiselectpicklist, lookup, emailTemplate, file, image,
                      json). Determines formType / dataType / templateUrl.
          label     -- display label; defaults to `name`
          tooltip   -- optional helper text
          required  -- bool, default false
          default   -- default value (literal or jinja)
          options   -- for kind=select/multiselect; list of strings or jinja that
                      resolves to a list
          picklist  -- for kind=picklist/multiselectpicklist; the managed FSR
                      picklist's name (e.g. Severity). Compiles to a dataSource.
          module    -- for kind=lookup; the module the typeahead searches
                      (people, alerts, indicators, ...). Compiles to a dataSource.
          visible_when -- optional condition on another input; the field only
                      shows while it holds. See `_build_visibility_query`.

        Already-expanded entries (those carrying their own formType +
        templateUrl) pass through untouched, so authors who need a
        bespoke field shape can still drop in raw FSR inputVariable
        dicts.
        """
        if not isinstance(raw, list):
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message="`inputs:` must be a list of input mappings",
                path=f"{path}.arguments.inputs",
            ))
            return []
        visibility_refs: list[tuple[str, list[str], str]] = []
        out: list[dict[str, Any]] = []
        for i, item in enumerate(raw):
            ipath = f"{path}.arguments.inputs[{i}]"
            if not isinstance(item, dict):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_step_args",
                    message="each `inputs[]` entry must be a mapping",
                    path=ipath,
                ))
                continue
            # Pass-through escape hatch -- if the author wrote the full
            # canonical shape (or anything close), trust them.
            if "formType" in item and "templateUrl" in item:
                out.append(item)
                continue
            name = item.get("name")
            kind = item.get("kind") or item.get("type")
            if not kind:
                # Same default the trigger inputVariables path applies: an input
                # with no kind is a plain text field. Unknown kinds still error.
                kind = "text"
            if not name:
                errors.append(CompileError(
                    code=ErrorCode.MISSING_FIELD,
                    message="`inputs[].name` is required",
                    path=f"{ipath}.name",
                ))
                continue
            if kind not in self._INPUT_FIELD_KINDS:
                # Common aliases the agent reaches for first; mapped to
                # the canonical kind. Catches the most frequent typos
                # before falling through to difflib.
                _ALIASES = {
                    "hostname": "domain", "host": "domain", "fqdn": "domain",
                    "ip": "ipv4", "ipaddress": "ipv4", "ipv": "ipv4",
                    "hash": "filehash", "sha256": "filehash",
                    "sha1": "filehash", "md5": "filehash",
                    "string": "text", "str": "text", "tel": "phone", "bool": "checkbox",
                    "boolean": "checkbox", "int": "integer", "num": "integer",
                    "number": "integer", "dropdown": "select",
                    "list": "select", "datetime-local": "datetime",
                    "date": "datetime", "time": "datetime",
                }
                import difflib as _difflib
                guess = _ALIASES.get(str(kind or "").lower())
                if not guess:
                    matches = _difflib.get_close_matches(
                        str(kind or ""),
                        sorted(self._INPUT_FIELD_KINDS),
                        n=1, cutoff=0.6,
                    )
                    guess = matches[0] if matches else None
                msg = (
                    f"`inputs[].kind` must be one of "
                    f"{', '.join(sorted(self._INPUT_FIELD_KINDS))}; "
                    f"got {kind!r}"
                )
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_step_args",
                    message=msg,
                    path=f"{ipath}.kind",
                    suggestion=(f"did you mean {guess!r}?"
                                if guess else None),
                    near=guess,
                ))
                continue
            # Hint: warn when a text-typed field's name/label clearly maps
            # to a more specific kind (ipv4, email, url, domain, filehash).
            # FSR validates the user's input against formType, so picking
            # the wrong kind silently accepts garbage.
            if kind == "text":
                hint = self._suggest_specific_kind(
                    str(item.get("name", "")),
                    str(item.get("label", "")),
                )
                if hint:
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_step_args",
                        message=(f"input field {name!r} looks like a {hint!r} "
                                 f"value but kind is 'text' -- switch to "
                                 f"kind: {hint} so FSR validates the format"),
                        path=f"{ipath}.kind",
                        severity="warning",
                    ))
            spec = self._INPUT_FIELD_KINDS[kind]
            # Strict per-entry whitelist -- surface obvious typos.
            allowed = {"name", "kind", "type", "label", "tooltip",
                       "required", "default", "options", "module",
                       "picklist", "visible_when"}
            unknown = sorted(set(item) - allowed)
            if unknown:
                errors.append(CompileError(
                    code=ErrorCode.UNKNOWN_PARAM,
                    message=(
                        f"unknown key(s) on inputs[] entry: "
                        f"{', '.join(repr(k) for k in unknown)}"
                    ),
                    path=ipath,
                    suggestion=(
                        "friendly keys: name, kind, label, tooltip, "
                        "required, default, options, module, picklist, visible_when"
                    ),
                ))
                continue
            default = item.get("default")
            if kind == "emailTemplate" and default is None:
                default = dict(_EMAIL_TEMPLATE_DEFAULT)
            field: dict[str, Any] = {
                "name": name,
                "type": spec["type"],
                "label": item.get("label") or name,
                "title": self._INPUT_FIELD_TITLE.get(kind, kind.title()),
                "usable": True,
                "tooltip": item.get("tooltip", ""),
                "dataType": spec["dataType"],
                "formType": spec["formType"],
                "required": bool(item.get("required", False)),
                "collection": bool(spec.get("collection", False)),
                "_expanded": True,
                "templateUrl": spec["templateUrl"],
                "defaultValue": default,
                "_previousName": "",
                "playbookField": True,
                "jinjaExpressionView": True,
                "useRecordFieldDefault": False,
                # Live UI writes these on every input field; FSR's form renderer
                # keys required-ness off `requiredCondition`, not just `required`.
                "requiredCondition": "required" if bool(item.get("required", False)) else "notrequired",
                "_addRequiredConditions": True,
            }
            if kind in ("select", "multiselect"):
                opts = item.get("options")
                if opts is None:
                    errors.append(CompileError(
                        code=ErrorCode.MISSING_FIELD,
                        message=f"`kind: {kind}` needs `options:` (list or jinja)",
                        path=f"{ipath}.options",
                    ))
                    continue
                # The dynamicList widget JSON.parses its `options`. A literal
                # list serializes to a valid JSON array in the emitted wire JSON,
                # so it passes through untouched. A JINJA string, however, must
                # resolve to JSON at RUNTIME -- a bare `{{ vars.x }}` that renders
                # a Python list emits single-quoted repr, fails JSON.parse, and
                # shows an EMPTY dropdown. Warn the author to pipe it | tojson.
                if (isinstance(opts, str) and "{{" in opts
                        and "tojson" not in opts and "to_json" not in opts):
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_step_args",
                        message=("`options:` jinja must resolve to JSON for the "
                                 "dynamicList widget (it JSON.parses options); "
                                 "pipe the source list through `| tojson`, else "
                                 "the dropdown renders empty"),
                        path=f"{ipath}.options",
                        severity="warning",
                    ))
                field["options"] = opts
                # dynamicList-specific keys the live UI writes; without them the
                # widget can fail to bind and render an empty control.
                # (`collection` came from the kind's spec: true for multiselect.)
                field["searchable"] = False
                field["mmdUpdate"] = True
                field["lengthConstraint"] = True
                field["allowedGridColumn"] = False
            # lookup → `type` carries the FSR module name (people, alerts,
            # indicators, etc.). Live FSR keys typeahead lookups off this.
            if kind == "lookup":
                module = item.get("module") or item.get("type")
                if not module or module == "lookup":
                    errors.append(CompileError(
                        code=ErrorCode.MISSING_FIELD,
                        message=("`kind: lookup` needs `module: <name>` "
                                 "(e.g. people, alerts, indicators) -- FSR "
                                 "keys the typeahead off this module"),
                        path=f"{ipath}.module",
                        suggestion="module: people",
                    ))
                    continue
                field["type"] = module
                # A lookup's dataSource is the module it searches; without it the
                # typeahead has nothing to query.
                field["dataSource"] = {"model": module}
            # picklist → a dataSource over every value of the named managed list.
            # FSR stores the binding as dataSource only (no bare `picklist` key).
            if kind in ("picklist", "multiselectpicklist"):
                pl = item.get("picklist") or item.get("options")
                if not pl or not isinstance(pl, str):
                    errors.append(CompileError(
                        code=ErrorCode.MISSING_FIELD,
                        message=(f"`kind: {kind}` needs `picklist: "
                                 "<name>` to bind a managed FSR picklist"),
                        path=f"{ipath}.picklist",
                        suggestion="picklist: Severity",
                    ))
                    continue
                field["dataSource"] = _picklist_data_source(pl)
            elif kind == "file" or kind == "image":
                field["dataSource"] = {"model": "files"}
            if "visible_when" in item:
                built = self._build_visibility_query(
                    item["visible_when"], ipath, errors)
                if built is None:
                    continue
                query, refs = built
                field["_addVisibilityConditions"] = True
                field["visibilityQuery"] = query
                visibility_refs.append((name, refs, ipath))
            out.append(field)
        # A visibility condition on an input this form does not declare can
        # never match, so the field would stay hidden for good.
        declared = {f.get("name") for f in out if isinstance(f, dict)}
        for fname, refs, ipath in visibility_refs:
            for ref in refs:
                if ref not in declared:
                    _dnear = difflib.get_close_matches(
                        str(ref),
                        sorted(d for d in declared if isinstance(d, str)),
                        n=1, cutoff=0.6)
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_step_args",
                        severity="warning",
                        message=(f"visible_when on {fname!r} reads {ref!r}, which "
                                 "is not an input of this form -- the field "
                                 "will stay hidden"
                                 + (f" (did you mean {_dnear[0]!r}?)" if _dnear else "")),
                        path=f"{ipath}.visible_when",
                        suggestion=(f"declared inputs: {', '.join(sorted(str(d) for d in declared if d))}"
                                    if declared else None),
                        near=_dnear[0] if _dnear else None,
                    ))
        return out

    def _build_visibility_query(
        self, spec: Any, ipath: str, errors: list[CompileError],
    ) -> tuple[dict[str, Any], list[str]] | None:
        """Compile a friendly `visible_when:` into FSR's visibilityQuery.

        Forms accepted:
          visible_when: {field: scenario, eq: Specify}                 # one condition
          visible_when: [{field: a, eq: x}, {field: b, in: [y, z]}]    # ANDed
          visible_when: {logic: OR, conditions: [{...}, {...}]}        # explicit logic

        Each condition names another input in `field:` and exactly one
        operator key: eq, neq, lt, lte, gt, gte, in, nin, isnull. `in`/`nin`
        take a list. `isnull: true` tests for an empty value.

        Returns (visibilityQuery, [field names read]), or None after recording
        an error.
        """
        vpath = f"{ipath}.visible_when"
        logic = "AND"
        if isinstance(spec, dict) and "conditions" in spec:
            logic = str(spec.get("logic", "AND")).upper()
            conds = spec.get("conditions")
        elif isinstance(spec, dict):
            conds = [spec]
        elif isinstance(spec, list):
            conds = spec
        else:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_record",
                message="visible_when must be a mapping or a list of mappings",
                path=vpath,
                suggestion="visible_when: {field: scenario, eq: Specify}",
            ))
            return None
        if logic not in ("AND", "OR"):
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_record",
                message=f"visible_when logic must be AND or OR; got {logic!r}",
                path=f"{vpath}.logic",
            ))
            return None
        if not isinstance(conds, list) or not conds:
            errors.append(CompileError(
                code=ErrorCode.MISSING_FIELD,
                message="visible_when needs at least one condition",
                path=f"{vpath}.conditions" if isinstance(spec, dict) else vpath,
            ))
            return None
        filters: list[dict[str, Any]] = []
        refs: list[str] = []
        for j, cond in enumerate(conds):
            cpath = f"{vpath}[{j}]"
            if not isinstance(cond, dict) or not isinstance(cond.get("field"), str) or not cond.get("field"):
                errors.append(CompileError(
                    code=ErrorCode.MISSING_FIELD,
                    message="each visible_when condition needs `field:` -- the name of another input",
                    path=cpath,
                    suggestion="{field: scenario, eq: Specify}",
                ))
                return None
            ops = [k for k in cond if k != "field"]
            if len(ops) != 1 or ops[0] not in _VISIBLE_WHEN_OPS:
                # Common synonyms agents reach for, mapped to the canonical op,
                # before difflib catches the near-misses.
                _OP_ALIASES = {
                    "equals": "eq", "equal": "eq", "is": "eq", "==": "eq",
                    "notequals": "neq", "not_equals": "neq", "ne": "neq", "!=": "neq",
                    "lessthan": "lt", "greaterthan": "gt",
                    "lessthanorequal": "lte", "greaterthanorequal": "gte",
                    "contains": "in", "notin": "nin", "not_in": "nin",
                    "empty": "isnull", "null": "isnull",
                }
                _ocand = _OP_ALIASES.get(str(ops[0]).lower()) if len(ops) == 1 else None
                _onear = ([_ocand] if _ocand else difflib.get_close_matches(
                    str(ops[0]), list(_VISIBLE_WHEN_OPS), n=1, cutoff=0.6)
                    if len(ops) == 1 else [])
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_record",
                    message=(f"visible_when condition on {cond['field']!r} needs exactly "
                             f"one operator key: {', '.join(_VISIBLE_WHEN_OPS)}"
                             + (f" (did you mean {_onear[0]!r}?)" if _onear else "")),
                    path=cpath,
                    near=_onear[0] if _onear else None,
                ))
                return None
            op = ops[0]
            value = cond[op]
            if op == "isnull":
                if value is not True:
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_record",
                        message="visible_when `isnull:` takes `true` (the field is empty)",
                        path=cpath,
                    ))
                    return None
                value = None
            elif op in _VISIBLE_WHEN_LIST_OPS and not isinstance(value, list):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_record",
                    message=f"visible_when `{op}:` needs a list of values",
                    path=cpath,
                    suggestion=f"{op}: [A, B]",
                ))
                return None
            filters.append({"field": cond["field"], "operator": op, "value": value})
            refs.append(cond["field"])
        return {"sort": [], "limit": 30, "logic": logic, "filters": filters}, refs

    def _normalize_decision_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Promote inline `next:` on each condition into `step.branches`.

        Friendly authoring shape that avoids the parallel `branches:` map:

            conditions:
              - option: "Greater Than 10"
                condition: "{{ vars.input.value > 10 }}"
                next: greater_step
              - option: "Else"
                default: true
                next: not_greater_step

        The `next:` key is stripped from the emitted condition entry and
        copied into `step.branches[option] = next` so the existing emitter
        path (which resolves label → step_iri off `step.branches`) handles
        wiring without authors having to maintain a parallel map.

        Delegates to the typed-args layer (`typed_args.steps.expand_decision`),
        which owns the `DecisionArgs`/`DecisionCondition` models. Beyond the
        byte-identical branch-promotion, the typed condition model now catches
        a mistyped condition key (e.g. `nxt:`) that previously dropped the
        branch silently. Mutates `step.arguments`/`step.branches` in place.
        """
        _expand_decision_typed(step.arguments, step.branches, path, errors)

    def _shape_assigned_team(
        self, value: Any, path: str, errors: list[CompileError],
    ) -> list[dict[str, Any]]:
        """Shape `owner_detail.assignedToTeam` into the wire format FSR writes.

        The UI writes a list of OBJECTS -- `[{"iri": "/api/3/teams/<uuid>",
        "teamname": "SOC Team"}]`. Emitting a bare list of strings routes (when
        the string is an IRI) but leaves the editor's Team picker with nothing
        to bind to, so it renders blank; if anyone opens that step and saves it
        the empty dropdown can be written back as unassigned, silently breaking
        gate routing. A bare team NAME does not even route -- FSR cannot resolve
        it and the gate is created unowned and invisible.

        Accepts a name, an IRI, an object, or a list of any of those, and
        resolves both directions against the warmed `teams` table (name ↔ iri),
        the same table `_resolve_owners` uses.
        """
        items = value if isinstance(value, list) else [value]
        # Detect an unsynced/absent `teams` table without crashing on a slim DB.
        try:
            n = self.conn.execute("SELECT count(*) FROM teams").fetchone()[0]
        except sqlite3.OperationalError:
            n = 0
        out: list[dict[str, Any]] = []
        for item in items:
            if isinstance(item, dict):
                iri, name = item.get("iri"), item.get("teamname")
            elif isinstance(item, str):
                iri, name = (item, None) if item.startswith("/api/") else (None, item)
            else:
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_step_args",
                    message=(f"assignedToTeam entry must be a team name, a team "
                             f"IRI, or {{iri, teamname}} (got {type(item).__name__})"),
                    path=path,
                ))
                continue
            if iri and not name:
                row = self.conn.execute(
                    "SELECT name FROM teams WHERE iri = ?", (iri,),
                ).fetchone() if n else None
                if row:
                    name = row[0]
                else:
                    # Routing still works off the IRI; only the picker label is
                    # missing. Warn rather than fail -- an IRI for a team that
                    # exists only on the target box is a legitimate authoring
                    # choice, and warmup is not always available offline.
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_step_args",
                        message=(f"team IRI {iri!r} has no name in the `teams` "
                                 f"reference table -- the editor's Team picker "
                                 f"will render blank. Run warmup against the "
                                 f"target SOAR, or write the team name."),
                        path=path,
                        severity="warning",
                    ))
            elif name and not iri:
                if n == 0:
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_step_args",
                        message=(f"assigned team {name!r} can't be resolved -- the "
                                 f"`teams` reference table is unsynced. Run warmup "
                                 f"against the target SOAR, or use the team IRI "
                                 f"(`/api/3/teams/<uuid>`) directly."),
                        path=path,
                    ))
                    continue
                row = self.conn.execute(
                    "SELECT iri FROM teams WHERE name = ?", (name,),
                ).fetchone()
                if row:
                    iri = row[0]
                else:
                    candidates = [r[0] for r in self.conn.execute(
                        "SELECT name FROM teams").fetchall()]
                    sug = difflib.get_close_matches(name, candidates, n=1, cutoff=0.5)
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_step_args",
                        message=(f"unknown assigned team {name!r}; valid: "
                                 f"{', '.join(sorted(candidates))}"),
                        path=path,
                        near=sug[0] if sug else None,
                        suggestion=(f"did you mean {sug[0]!r}?" if sug else None),
                    ))
                    continue
            entry: dict[str, Any] = {}
            if iri:
                entry["iri"] = iri
            if name:
                entry["teamname"] = name
            if entry:
                out.append(entry)
        return out

    def _normalize_manual_input_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Friendly manual_input authoring shape:

            title: "Approve?"
            description: "Optional markdown body"
            options: [Continue]                  # or [{option: yes, primary: true}, {option: no}]
            inputs:                              # optional fields to collect
              - {name: comment, kind: textarea, label: "Comment", required: true}
              - {name: severity, kind: select, options: [Low, Med, High]}

        Expands to FSR's canonical InputBased shape (input.schema +
        response_mapping + the dozen always-present sibling fields).
        Already-canonical args (with `input` + `response_mapping`)
        pass through untouched.
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        # Typed scalar-field validation (Phase 2, validation-only): catches a
        # wrong-typed title/flag/timeout as a clean BAD_VALUE before the
        # friendly→canonical transform below. The transform itself stays here --
        # `expand_manual_input` never mutates and returns None. Model also backs
        # `emit_step_arg_schema("manual_input")`.
        _expand_manual_input_typed(a, path, errors)
        # Hard rule: if `input` is provided, it MUST be a dict. FSR's
        # runtime calls .get() on it. Producing a string here is a common
        # LLM failure mode that previously slipped through to a runtime
        # crash (`'str' object has no attribute 'get'`).
        raw_input = a.get("input")
        if raw_input is not None and not isinstance(raw_input, dict):
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message=(
                    f"manual_input.arguments.input must be a mapping "
                    f"(got {type(raw_input).__name__}); FSR will crash with "
                    f"\"'str' object has no attribute 'get'\""
                ),
                path=f"{path}.arguments.input",
                suggestion='use: input: { title: "...", options: [...] }',
            ))
            return
        # Whitelist -- friendly + canonical (incl. mode-driven extensions).
        # Each canonical key is permitted at the syntax level; the
        # mode-aware co-presence checker below catches incoherent
        # combinations (e.g. external email keys in an internal-only
        # prompt). See MI_DECISION_VALIDATION_AUDIT.md §0 for the model.
        _FRIENDLY = {"title", "description", "options", "inputs",
                     "audience", "assignee", "email", "assign_to"}
        _CANONICAL = {
            "type", "input", "record", "is_approval", "isRecordLinked",
            "owner_detail", "step_variables", "response_mapping",
            "email_notification", "inline_channel_list",
            "external_channel_list", "unauthenticated_input", "resources",
            # Audience-mode + email-template keys (live in 13-142 of 168 MIs)
            "agent_id", "timeout", "inputExternalUser", "inputInternalUsers",
            "internal_email_subject", "external_email_subject",
            "customEmailExternal", "customEmailInternal",
            "custom_email_body_external", "custom_email_body_internal",
            "external_email_attachments", "internal_email_attachments",
            "message", "label",
        }
        unknown = sorted(set(a) - _FRIENDLY - _CANONICAL
                         - self._UNIVERSAL_STEP_KEYS)
        if unknown:
            errors.append(CompileError(
                code=ErrorCode.UNKNOWN_PARAM,
                message=(
                    f"manual_input: unknown argument(s) "
                    f"{', '.join(repr(k) for k in unknown)}; "
                    f"FSR drops these silently at runtime"
                ),
                path=f"{path}.arguments",
                suggestion=(
                    "friendly form: title, description, options, inputs · "
                    "canonical form: type=InputBased|DecisionBased, "
                    "input.schema, response_mapping, record, owner_detail, "
                    "agent_id, timeout, …"
                ),
            ))
            return
        # MI mode is inferred: `inputs:` present → InputBased (form),
        # absent → DecisionBased (button-only). No `mode:` or `type:` key
        # at the authoring level -- the collision with step-level `type:`
        # makes it impossible to hoist safely.
        if "type" in a:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message=(
                    "manual_input: `type:` is not settable -- the "
                    "compiler infers InputBased when `inputs:` is "
                    "present and DecisionBased otherwise"
                ),
                path=f"{path}.arguments.type",
            ))
            return
        if isinstance(a.get("input"), dict) and isinstance(
                a.get("response_mapping"), dict):
            step.arguments = a
            return
        # Phase D1: friendly `email:` → wire `email_notification:` block.
        # Authors write `email: {enabled: true, subject: "...", recipients: [...]}`
        # instead of the raw wire `email_notification: {enabled, smtpParameters: [...]}`.
        email_friendly = a.pop("email", None)
        if isinstance(email_friendly, dict):
            en = {"enabled": email_friendly.get("enabled", True)}
            recipients = email_friendly.get("recipients", [])
            if isinstance(recipients, str):
                recipients = [recipients]
            # smtpParameters: [{to, subject, body, from, cc, bcc}] -- the wire shape.
            params: dict[str, Any] = {}
            if recipients:
                params["to"] = recipients
            if email_friendly.get("subject"):
                params["subject"] = email_friendly["subject"]
            if email_friendly.get("body"):
                params["body"] = email_friendly["body"]
            if email_friendly.get("from"):
                params["from"] = email_friendly["from"]
            en["smtpParameters"] = [params] if params else []
            a["email_notification"] = en
        # Phase D1: friendly `assign_to:` → wire `owner_detail:` block.
        # Authors write `assign_to: {person: "..."}` or `assign_to: {team: "..."}`
        # instead of the raw wire `owner_detail: {isAssigned: true, assignedToPerson/...}`.
        assign_friendly = a.pop("assign_to", None)
        if isinstance(assign_friendly, dict):
            od: dict[str, Any] = {"isAssigned": True}
            if assign_friendly.get("person"):
                od["assignedToPerson"] = assign_friendly["person"]
            if assign_friendly.get("team"):
                od["assignedToTeam"] = self._shape_assigned_team(
                    assign_friendly["team"],
                    f"{path}.arguments.assign_to.team", errors,
                )
            if assign_friendly.get("record_field"):
                od["assignedToRecord"] = True
            a["owner_detail"] = od
        # Raw `owner_detail:` written by hand (or round-tripped from a decompile)
        # gets the same treatment -- the wire shape is a list of objects, and a
        # bare IRI or name routes but leaves the editor's Team picker blank.
        raw_od_in = a.get("owner_detail")
        if isinstance(raw_od_in, dict) and raw_od_in.get("assignedToTeam"):
            raw_od_in["assignedToTeam"] = self._shape_assigned_team(
                raw_od_in["assignedToTeam"],
                f"{path}.arguments.owner_detail.assignedToTeam", errors,
            )
        title = a.pop("title", None) or step.name or "Awaiting input"
        # A bare `message: "text"` is the friendly way to write the prompt, but
        # FSR's `message` argument is NOT prose -- on a real appliance it is the
        # comment/notification object `{content, records, tags, tenant, type}`
        # (11 of 12 manual_inputs captured from live playbooks). Passing a string
        # through made the engine call `.get()` on it and the RUN DIED with
        # `'str' object has no attribute 'get'` -- offline validation was clean,
        # so this only ever showed up as a failed run. The prompt already has a
        # home in `input.schema.description`, so fold it in there and drop the
        # scalar rather than synthesising a `type` picklist IRI we cannot know.
        # A dict `message` is a real FSR notification and rides through untouched.
        message = a.get("message")
        if isinstance(message, str):
            a.pop("message")
        # FSR's runtime rejects a manual_input with an empty description body even
        # though it validates fine offline. Fall back to the title (always
        # non-empty) so a description-less prompt still runs. See AGENT_DX_PLAN D1.
        description = (a.pop("description", None)
                       or (message if isinstance(message, str) and message.strip() else None)
                       or title)
        raw_options = a.pop("options", None) or [{"option": "Continue", "primary": True}]
        options: list[dict[str, Any]] = []
        # Per-option `next:` -- promote into the step's branch map so the
        # emitter can resolve label → step_iri the same way it does for
        # decision steps. Previously the key was silently stripped, leaving
        # multi-button prompts with no targets. See audit §3.
        author_set_primary = False
        for o in raw_options:
            if isinstance(o, str):
                options.append({"option": o})
            elif isinstance(o, dict):
                if o.get("primary"):
                    author_set_primary = True
                opt_next = o.get("next")
                opt_label = o.get("option")
                if opt_next and opt_label:
                    step.branches.setdefault(opt_label, opt_next)
                options.append({k: v for k, v in o.items() if k != "next"})
        # Only auto-promote the first option to primary when the author
        # left every option unmarked. ~31% of live MIs ship with no
        # primary marker at all (FSR renders them as plain buttons).
        if options and not author_set_primary and len(options) > 1:
            # Multi-option prompts in the wild always pick a primary.
            options[0]["primary"] = True
        inputs = a.pop("inputs", None) or []
        expanded_inputs = self._expand_input_variables(inputs, path, errors)
        # Infer MI mode: form fields present → InputBased, otherwise
        # button-only → DecisionBased.
        a["type"] = "InputBased" if expanded_inputs else "DecisionBased"
        a["input"] = {
            "schema": {
                "title": title,
                "description": description,
                "inputVariables": expanded_inputs,
            },
        }
        a.setdefault("record", "")
        a.setdefault("is_approval", False)
        a.setdefault("isRecordLinked", False)
        a.setdefault("owner_detail", {"isAssigned": False})
        a.setdefault("step_variables", [])
        a["response_mapping"] = {
            "options": options,
            "duplicateOption": False,
            "customSuccessMessage": "Awaiting Playbook resumed successfully.",
        }
        a.setdefault("email_notification", {"enabled": False, "smtpParameters": []})
        a.setdefault("inline_channel_list", [])
        a.setdefault("external_channel_list", [])
        a.setdefault("unauthenticated_input", False)
        # Mode-aware co-presence checks (audit §0). Run after canonical
        # form is in place so we test the same shape that ships to FSR.
        self._check_manual_input_modes(a, path, errors)
        step.arguments = a
        # An approval gate is a DISTINCT FSR step type (`ApprovalManualInput`),
        # not merely an `is_approval` flag on a plain `ManualInput`. The two
        # share one dispatcher (`/wf/workflow/tasks/manual_input`) and render
        # mode (`InputBased` + the is_approval overlay -- see mi_output_catalog
        # APPROVAL_MI_STEP_TYPES), differing only by the workflow_step_type the
        # step points at. Authors set `is_approval: true`; without ALSO swapping
        # the resolved step type, FSR keeps the ManualInput type and renders a
        # plain input prompt -- the flag ships but the row never becomes an
        # approval gate (the accepted-then-discarded failure mode). Mirror the
        # `start`→`cybersponse.action` swap above: re-point the step type when
        # the flag is on. See MASTER_TRACKER 2026-07-17 follow-up (a).
        if a.get("is_approval"):
            # Say so in the compile output: an approval gate is a different step type on the box, and
            # a silent swap hides it from the author (the step still shows as a manual input to them).
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE,
                severity="warning",
                message=(f"step {step.name or step.id!r}: is_approval: true compiles to the legacy "
                         "ApprovalManualInput step type (an approval gate), not a plain manual input; "
                         "check it renders as an approval on the box before relying on it"),
                path=f"{path}.arguments.is_approval",
                suggestion="see playbook_yaml_reference(topic='manual_input') for the approval form",
                check="is_approval_legacy",
            ))
            approval_row = self.step_type("ApprovalManualInput")
            if approval_row is not None:
                step.step_type_uuid = approval_row["uuid"]
                step.step_type_name = approval_row["name"]
                step.handler = self.handler_for_step_type(approval_row)

    # External-distribution keys gated by audience=external. Internal-only
    # prompts shouldn't carry these; flag if they do.
    _MI_EXTERNAL_KEYS = (
        "customEmailExternal", "external_email_subject",
        "external_email_attachments", "custom_email_body_external",
    )

    def _check_manual_input_modes(
        self, a: dict[str, Any], path: str, errors: list[CompileError],
    ) -> None:
        """Enforce co-presence rules across the three UI-mode dimensions
        documented in MI_DECISION_VALIDATION_AUDIT.md §0:
          - Context: Record Linked vs Record Independent.
          - Audience: Internal vs External (open form to non-FSR users).
          - Assignment: owner_detail.isAssigned + exactly-one-target.
        """
        # Context -- `isRecordLinked` ↔ `record`.
        is_linked = bool(a.get("isRecordLinked"))
        record = a.get("record")
        if is_linked and not record:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message=("manual_input: isRecordLinked=true requires a "
                         "non-empty `record:` (the record IRI to attach "
                         "the prompt to)"),
                path=f"{path}.arguments.record",
                suggestion='record: "{{ vars.input.records[0][\'@id\'] }}"',
            ))
        if not is_linked and record:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message=("manual_input: `record:` is set but "
                         "isRecordLinked=false; FSR ignores `record` "
                         "in Record-Independent mode"),
                path=f"{path}.arguments.isRecordLinked",
                severity="warning",
                suggestion="set isRecordLinked: true to attach the "
                           "prompt to the record",
            ))
        # Audience -- internal vs external. External = unauthenticated_input
        # (link is publicly resolvable) OR inputExternalUser (form opens to
        # non-FSR users via channel).
        is_external = bool(a.get("unauthenticated_input")) or bool(a.get("inputExternalUser"))
        bad_ext = [k for k in self._MI_EXTERNAL_KEYS if a.get(k)]
        if not is_external and bad_ext:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message=(
                    f"manual_input: external-distribution key(s) "
                    f"{', '.join(repr(k) for k in bad_ext)} are set, but "
                    f"the prompt is internal-only (unauthenticated_input "
                    f"+ inputExternalUser are both false). FSR will "
                    f"silently drop these at runtime."
                ),
                path=f"{path}.arguments",
                suggestion="set unauthenticated_input: true (and usually "
                           "inputExternalUser: true) to enable external "
                           "delivery, or remove the customEmail*/external_* keys",
            ))
        if is_external and not (a.get("external_channel_list") or
                                 a.get("inline_channel_list")):
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message=("manual_input: external-mode prompt has no "
                         "delivery channels (external_channel_list and "
                         "inline_channel_list both empty); recipients "
                         "won't be notified"),
                path=f"{path}.arguments.external_channel_list",
                severity="warning",
            ))
        # Assignment -- owner_detail.isAssigned ↔ exactly-one-target.
        raw_od = a.get("owner_detail")
        od = raw_od if isinstance(raw_od, dict) else {}
        is_assigned = bool(od.get("isAssigned"))
        targets = {
            "assignedToPerson": od.get("assignedToPerson"),
            "assignedToTeam":   od.get("assignedToTeam"),
            "assignedToRecord": od.get("assignedToRecord"),
            "assignedToField":  od.get("assignedToField"),
        }
        populated = [k for k, v in targets.items()
                     if v not in (None, [], False, "")]
        if is_assigned and len(populated) != 1:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message=(
                    f"manual_input: owner_detail.isAssigned=true requires "
                    f"exactly one of assignedToPerson/Team/Record/Field "
                    f"populated (got {populated or 'none'})"
                ),
                path=f"{path}.arguments.owner_detail",
            ))
        if not is_assigned and populated:
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message=(
                    f"manual_input: owner_detail.isAssigned=false but "
                    f"{', '.join(populated)} populated; either set "
                    f"isAssigned=true or clear those keys"
                ),
                path=f"{path}.arguments.owner_detail",
            ))

    def _normalize_code_snippet_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Friendly Python-snippet step:

            code: |
              print("hi")
            config: test          # optional connector-config name (defaults to default)

        FSR's CodeSnippet step type uses the connector dispatcher under
        the hood (`script: /wf/workflow/tasks/connector`, connector
        `code-snippet`, op `python_inline_code_editor`). Args fill:
            connector, operation, version, params.python_function, config,
            operationTitle, step_variables, pickFromTenant.

        config UUID is resolved offline from the warmed `connector_configs`
        catalog table (Resolver.resolve_config_id) -- no live lookup, no
        dev-only `tooling/` import. Already-canonical args
        (`connector`+`operation`+`params`) pass through untouched.

        Delegates to the typed-args layer (`typed_args.steps.
        expand_code_snippet`), which owns the `CodeSnippetArgs` model and the
        friendly→canonical transform. A ``None`` return means "leave arguments
        unchanged" (not a dict, already canonical, or a friendly field failed
        validation).
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        if a.get("connector") and a.get("operation") and a.get("params"):
            self._require_nonempty_snippet(a.get("params"), path, errors)
            step.arguments = a
            return
        # Check for unknown keys before delegating to the typed layer.
        _FRIENDLY = {"code", "python", "config", "mock_result", "condition"}
        _CANONICAL = {
            "connector", "operation", "operationTitle", "version",
            "params", "step_variables", "pickFromTenant",
        }
        if self._check_unknown_keys(
            a, "code_snippet", _FRIENDLY, _CANONICAL, path, errors,
        ):
            return
        # Delegate the friendly→canonical transform to the typed-args layer
        # (`typed_args.steps.expand_code_snippet`), which owns the `CodeSnippetArgs` model.
        new = _expand_code_snippet_typed(a, path, errors)
        if new is None:
            return
        # Resolve the config UUID from the warmed connector_configs table.
        # The expand walk doesn't consume config, so we check for it here.
        config_name = None
        if "config" in new:
            config_val = new.pop("config")
            if isinstance(config_val, str) and not _looks_like_uuid(config_val):
                config_name = config_val
        cid = self.resolve_config_id("code-snippet", config_name) or ""
        new.setdefault("config", cid)
        self._require_nonempty_snippet(new.get("params"), path, errors)
        step.arguments = new

    @staticmethod
    def _require_nonempty_snippet(
        params, path: str, errors: list[CompileError],
    ) -> None:
        """Reject a code_snippet step whose resolved ``python_function`` is
        empty/whitespace.

        Two authoring paths land here with an empty snippet: a step-level
        ``connector:``/``operation:``/``params:`` block (which the parser
        does NOT hoist into ``arguments`` for non-connector steps, so the
        body is dropped), or a friendly form with no ``code:``/``python:``.
        Either way the step used to compile green and deploy a no-op
        snippet. Fail it with an actionable message instead.
        """
        code = ""
        if isinstance(params, dict):
            code = params.get("python_function") or ""
        if isinstance(code, str) and code.strip():
            return
        errors.append(CompileError(
            code=ErrorCode.MISSING_FIELD,
            message=(
                "code_snippet step has an empty `python_function` -- no code "
                "to run"
            ),
            path=f"{path}.arguments.params.python_function",
            suggestion=(
                "put the code under `arguments.params.python_function:` "
                "(canonical) or use the friendly `arguments.code:` form"
            ),
        ))

    def _normalize_delay_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Friendly delay step:

            seconds: 5      # or minutes/hours/days

        Expands to FSR's canonical TimeBased rule shape with the
        instance-wide `resume_playbook` channel UUID. Already-canonical
        args (top-level `type`, `delay`, `rule`) pass through untouched.
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        # Don't clobber explicit canonical input.
        if "rule" in a and "delay" in a:
            step.arguments = a
            return
        _FRIENDLY = {"seconds", "minutes", "hours", "days", "mock_result",
                     "condition"}
        # `timeout`: branch-resume variant {days, hours, minutes, step_iri};
        # used when a Delay anchors an "after timeout, resume at step X" path.
        _CANONICAL = {"type", "delay", "rule", "step_variables", "timeout"}
        if self._check_unknown_keys(
            a, "delay", _FRIENDLY, _CANONICAL, path, errors,
        ):
            return
        # Delegate the friendly→canonical transform to the typed-args layer
        # (`typed_args.steps.expand_delay`), which owns the `DelayArgs` model and
        # the duration coercion. A ``None`` return means "leave unchanged" (not a
        # dict, already canonical, or a duration value failed int validation).
        new = _expand_delay_typed(a, path, errors)
        if new is not None:
            step.arguments = new

    def _normalize_start_args(self, step: Step, path: str = "", errors: list[CompileError] | None = None) -> None:
        """abstract_trigger needs `arguments.step_variables.input.params`
        populated even when the playbook takes no input -- without it FSR's
        runtime fails with `pop expected at most 1 argument, got 2` when it
        tries to extract the input shape (verified live 2026-05-03).
        Mirrors the canonical default observed in every live playbook.
        """
        a = step.arguments if isinstance(step.arguments, dict) else {}
        if "inputs" in a and errors is not None:
            # `inputs:` is the Execute form of a record action. A designer-only
            # start (no `module:`) has no form to draw, so the inputs would be
            # dropped silently; say so instead.
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message=("`inputs:` on a start step needs `module:` -- without a "
                         "module the step is the designer-only Run button, which "
                         "draws no input form"),
                path=f"{path}.arguments.inputs",
                suggestion=("add `module: alerts` (or the module the Execute menu "
                            "should appear on), or drop `inputs:`"),
            ))
            return
        if errors is not None and self._check_unknown_keys(
            # A decompiled record action can arrive as a bare start carrying its wire keys.
            a, "start", _RECORD_ACTION_FRIENDLY, _RECORD_ACTION_CANONICAL | _INGESTION_TRIGGER_KEYS,
            path, errors,
        ):
            return
        a.setdefault("step_variables", {"input": {"params": []}})
        step.arguments = a

    def _normalize_set_variable_args(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        """Unwrap the parser-emitted `arg_list:` list into a flat
        {var_name: value} dict, matching FSR's wire format.

        The parser converts top-level `vars:` into `arguments.arg_list =
        [{name, value}, ...]`; we collapse that back into the flat shape
        FSR expects on the wire. `arg_list` is an internal handoff key --
        users write `vars:` at the step level (parser rejects anything
        else for set_variable steps).

        Delegates to the typed-args layer (`typed_args.steps.
        expand_set_variable`), which owns the `SetVariableArgs` model and the
        unwrap walk. A ``None`` return means "leave arguments unchanged"
        (no arg_list, non-list arg_list, or a malformed entry).
        """
        a = step.arguments
        if not isinstance(a, dict):
            return
        new = _expand_set_variable_typed(a, path, errors)
        if new is not None:
            step.arguments = new

    # FSR's built-in "Comment Type" picklist -- drives the message kind on
    # the record's collaboration panel. Only the Comment value is used;
    # the IRI is stable across stock FSR installs (sourced from
    # `fsrpb picklist show "Comment Type"`). If a deployment customizes
    # this picklist, authors can pass a full IRI instead of a name.
    _MESSAGE_TYPE_IRIS = {
        "comment": "/api/3/picklists/ff599189-3eeb-4c86-acb0-a7915e85ac3b",
    }
    _DEFAULT_MESSAGE_TYPE_IRI = _MESSAGE_TYPE_IRIS["comment"]

    def _normalize_message_block(
        self, step: Step, path: str, errors: list[CompileError],
    ) -> None:
        a = step.arguments
        msg = a["message"]
        mpath = f"{path}.arguments.message"
        # `tenant` is emitted by shipped Fortinet content (MSSP-aware comment
        # steps address the comment at a tenant). Confirmed against 400 stock
        # playbooks pulled from a live appliance: `tenant` is the ONLY key in
        # real content outside this set, and it appears in 9 of them -- so this
        # was compiler strictness rejecting valid product output, not a content
        # bug. Widened on that evidence rather than on a remembered error.
        _ALLOWED = {"content", "tags", "type", "thread", "record", "records",
                    "tenant"}
        unknown = sorted(set(msg) - _ALLOWED)
        if unknown:
            errors.append(CompileError(
                code=ErrorCode.UNKNOWN_PARAM,
                message=(f"set_variable.message: unknown key(s) "
                         f"{', '.join(repr(k) for k in unknown)}"),
                path=mpath,
                suggestion="allowed: content, tags, record(s), type, thread",
            ))
            return
        content = msg.get("content")
        if not content or not isinstance(content, str):
            errors.append(CompileError(
                code=ErrorCode.MISSING_FIELD,
                message="set_variable.message requires `content:` (string)",
                path=f"{mpath}.content",
            ))
            return
        # Wrap plain text in a <p> block -- the FSR comment widget renders
        # HTML and a bare string shows as one inline run.
        if "<" not in content:
            content = f"<p>{content}</p>"
        # Tags: friendly names → /api/3/tags/<name>. Already-IRI strings
        # pass through. FSR resolves the slug at import time.
        raw_tags = msg.get("tags") or []
        if not isinstance(raw_tags, list):
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_step_args",
                message="set_variable.message.tags must be a list",
                path=f"{mpath}.tags",
            ))
            return
        # Live tag verification -- if the reference store has been
        # populated via `fsrpb probe modules` (which now also hydrates
        # the tags table), warn on names that don't exist on the FSR
        # instance. Skip the check when the table is empty or missing
        # so the resolver degrades gracefully on a fresh install.
        known_tags: dict[str, str] = {}
        try:
            known_tags = {
                row["name"].lower(): row["iri"]
                for row in self.conn.execute(
                    "SELECT name, iri FROM tags"
                ).fetchall()
            }
        except sqlite3.Error:
            pass
        tag_iris: list[str] = []
        for t in raw_tags:
            if not isinstance(t, str):
                continue
            if t.startswith("/api/"):
                tag_iris.append(t)
                continue
            lookup = known_tags.get(t.lower())
            if lookup:
                tag_iris.append(lookup)
            else:
                if known_tags:
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_step_args",
                        message=(
                            f"set_variable.message.tags: tag {t!r} not "
                            "found on the FSR instance; it will be "
                            "auto-created on first use -- confirm the "
                            "spelling or pre-create the tag in the UI"
                        ),
                        path=f"{mpath}.tags",
                        severity="warning",
                    ))
                tag_iris.append(f"/api/3/tags/{t}")
        msg_type_raw = msg.get("type")
        # Live picklist lookup first -- probe_modules hydrates the
        # picklists table per-deployment, so deployments that customized
        # the Comment Type picklist resolve correctly here. The
        # _MESSAGE_TYPE_IRIS map is a fallback when the reference store
        # has not been populated.
        live_map: dict[str, str] = {}
        live_options: list[str] = []
        try:
            rows = self.conn.execute(
                "SELECT item_value, item_iri FROM picklists "
                "WHERE list_name = 'Comment Type'",
            ).fetchall()
            for row in rows:
                val = row["item_value"]
                live_options.append(val)
                live_map[val.strip().lower().replace(" ", "")] = row["item_iri"]
        except sqlite3.Error:
            pass
        default_iri = live_map.get("comment") or self._DEFAULT_MESSAGE_TYPE_IRI
        if msg_type_raw is None:
            msg_type = default_iri
        elif str(msg_type_raw).startswith("/api/"):
            msg_type = msg_type_raw
        else:
            key = str(msg_type_raw).strip().lower().replace(" ", "")
            if key in live_map:
                msg_type = live_map[key]
            elif key in self._MESSAGE_TYPE_IRIS:
                msg_type = self._MESSAGE_TYPE_IRIS[key]
            else:
                msg_type = default_iri
                known = ", ".join(live_options) if live_options else "Comment"
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_step_args",
                    message=(f"set_variable.message.type {msg_type_raw!r} is "
                             f"not a known Comment Type value ({known}) "
                             "or an IRI; defaulting to Comment"),
                    path=f"{mpath}.type",
                    severity="warning",
                ))
        thread = bool(msg.get("thread", False))
        # Record IRI: friendly `record:` (single) → `records:` jinja
        # string. The wire field is `records:` (singular IRI value, not a
        # list -- FSR templates the IRI in directly).
        rec_single = msg.get("record")
        rec_explicit = msg.get("records")
        rec_value: str | None
        if rec_explicit is not None:
            rec_value = rec_explicit
        elif rec_single is not None:
            rec_value = rec_single
        else:
            rec_value = None
        wire: dict = {
            "tags": tag_iris,
            "type": msg_type,
            "thread": thread,
            "content": content,
            "records": rec_value if rec_value is not None else "",
        }
        # Only emitted when present: accepting `tenant` in the allowlist but
        # dropping it here would turn a hard error into silent data loss, which
        # is the worse of the two failures. Absent on non-MSSP content, and the
        # wire shape must not grow a key the product did not send.
        if msg.get("tenant") is not None:
            wire["tenant"] = msg["tenant"]
        a["message"] = wire

    def _summarize_visible_set(
        self, rules: list[tuple[str, str | None, str | None]],
        select_param: str, value: str,
    ) -> list[str]:
        """Param names that become visible when `select_param == value`.

        Includes unconditional siblings (no parent rule) and the direct
        and transitive children gated by this choice. Used for consolidated
        param_set_conflict suggestions so the agent can replace a whole
        argument set in one pass.
        """
        from collections import defaultdict
        children_of: dict[tuple[str, str], list[str]] = defaultdict(list)
        for n, p, c in rules:
            if p is not None:
                children_of[(p, str(c))].append(n)
        all_names = {n for n, _, _ in rules}
        # Unconditional names that are not the select itself.
        cond_names = {n for n, p, _ in rules if p is not None}
        unconditional = sorted(all_names - cond_names - {select_param})
        visible = list(unconditional)
        seen = set(visible)
        # Walk gated children; include every option of any nested select
        # so the agent sees the full feasible neighborhood.
        frontier = [(select_param, value)]
        while frontier:
            sp, sv = frontier.pop()
            for child in children_of.get((sp, sv), []):
                if child in seen:
                    continue
                visible.append(child)
                seen.add(child)
                # Nested select: enqueue all of its options to expand
                # transitive children.
                for (ssp, ssv) in list(children_of.keys()):
                    if ssp == child:
                        frontier.append((ssp, ssv))
        return visible

    def _check_param_visibility(
        self, connector: str, operation: str,
        provided: dict, path: str, errors: list[CompileError],
    ) -> None:
        """Flag provided params whose visibility predicate is false.

        Each operation_params row that has a parent_param_name is only
        visible when that parent's value equals condition_value. If the
        author provides a conditional param without satisfying its rule,
        FSR still ships the value but the field is hidden in the UI and
        the operation typically rejects it at runtime -- silent failures.

        On first report, we emit the ROOT choice and complete feasible
        parameter sets (not layer-by-layer individual warnings), with
        severity="error" so FSR cannot hide the conflict behind a warning.
        """
        rules = self.operation_param_rules(connector, operation)
        if not rules:
            return
        # Group by param name; a param can have multiple visibility rules
        # (any one of them being satisfied makes the param visible).
        from collections import defaultdict
        rules_by_name: dict[str, list[tuple[str | None, str | None]]] = defaultdict(list)
        for name, parent, cond in rules:
            rules_by_name[name].append((parent, cond))
        # Track conflicts grouped by their ROOT gating parent so we can emit one
        # consolidated `param_set_conflict` summary at the end. When a param's
        # parent is itself not visible, we must walk up to find the true root.
        # This consolidation means the agent sees the full picture in one message
        # and can fix all incompatible params in one pass, not layer-by-layer.
        conflicts_by_parent: dict[str, list[str]] = {}

        def root_gating_param(p_name: str,
                              _seen: frozenset[str] = frozenset()) -> str | None:
            """Walk up the parent chain to the ROOT unsatisfied ancestor.

            A param is visible only if EVERY ancestor is satisfied, so the
            useful thing to report is the highest unsatisfied one -- the actual
            choice the author has to make. Reporting the immediate parent
            instead is what made `block_ip` take two rounds to fix: `ip` needs
            `ip_type`, which needs `method`, and naming `ip_type` first just
            moved the author one rung up a ladder they couldn't see.

            `_seen` threads down the recursion (a per-call local can't guard a
            cycle) so a self-referential rule set returns None instead of
            blowing the stack. Catalogued rules come from vendor metadata, so
            a malformed cycle is possible and must not crash a compile.
            """
            if p_name in _seen:
                return None
            _seen = _seen | {p_name}
            entries = rules_by_name.get(p_name)
            if not entries:
                return None
            # Top-level param → no gating.
            if any(parent is None for parent, _ in entries):
                return None
            parent_param = entries[0][0]
            if parent_param is None:
                return None
            # Parent absent entirely → keep climbing; the root is whatever the
            # parent itself is waiting on, or the parent when it waits on
            # nothing.
            if parent_param not in provided:
                return root_gating_param(parent_param, _seen) or parent_param
            # Parent present but itself invisible → report ITS root.
            parent_root = root_gating_param(parent_param, _seen)
            if parent_root is not None:
                return parent_root
            # Parent visible: is this param's condition on it satisfied?
            for parent, cond in entries:
                if parent in provided and str(provided[parent]) == str(cond):
                    return None  # visible
            # Parent is visible but holds the WRONG value for this param --
            # the author picked a branch and then set a param from a different
            # one. The parent is the gating choice.
            return parent_param

        for p_name, p_value in provided.items():
            entries = rules_by_name.get(p_name)
            if not entries:
                continue  # already handled by unknown-param branch
            # Top-level param (parent is NULL) → always visible.
            if any(parent is None for parent, _ in entries):
                continue
            # Conditional -- at least one rule must match the provided
            # parent value. If parent isn't provided, we can't satisfy.
            satisfied = False
            for parent, cond in entries:
                if parent in provided and str(provided[parent]) == str(cond):
                    satisfied = True
                    break
            if satisfied:
                continue
            # This param is not visible. Walk up to find the root gating param.
            gating = root_gating_param(p_name)
            if gating is not None:
                conflicts_by_parent.setdefault(gating, []).append(p_name)

            # Name the offending param specifically, alongside the consolidated
            # root-choice message below. The two answer different questions --
            # "which of my params is wrong" vs "what choice do I have to make"
            # -- and the consolidated one alone cannot say which param triggered
            # it when several are in play. This is the ONLY diagnostic that
            # fires when the gating parent IS provided but with a value from
            # another branch (method='Quarantine Based' + ip_block_policy),
            # since that case has no missing root to report.
            conds = ", ".join(f"{parent}={cond!r}" for parent, cond in entries)
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_record",
                message=(
                    f"param {p_name!r} on {connector}.{operation} is only "
                    f"valid when {conds}; FSR silently ignores the value "
                    f"at runtime (live-verified on 8.0.0 -- the field is "
                    f"hidden and the value has no effect)"
                ),
                path=f"{path}.arguments.params.{p_name}",
                suggestion=f"set the parent param to match, or remove {p_name!r}",
                severity="error",
            ))

        # One consolidated diagnostic per gating select -- lists the full
        # feasible param neighborhood under each option so the agent can
        # converge in one fix instead of cascading turn-by-turn.
        for gating, conflicting in conflicts_by_parent.items():
            chosen = provided.get(gating)
            # Discover all option values this select can take from rules.
            option_values = sorted({
                str(c) for n, p, c in rules if p == gating and c is not None
            })
            sets_by_option = {
                opt: self._summarize_visible_set(rules, gating, opt)
                for opt in option_values
            }
            chosen_str = (
                f"chosen value {gating}={chosen!r}"
                if chosen is not None else
                f"{gating!r} not provided"
            )
            valid_sets_blob = "; ".join(
                f"{gating}={opt!r} → {sets_by_option[opt]}"
                for opt in option_values
            )
            # Severity: a param-set conflict means FSR will hide the conflicting
            # params at runtime and likely reject the operation call. This is a
            # fatal error from the authoring perspective -- the code won't work.
            # We promote to severity="error" so ready_to_push accurately reflects
            # whether the playbook can execute. This is safe because
            # operation_param_rules already guards against false positives
            # (empty-string parent/condition coercion in catalog.py:324-326).
            errors.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_record",
                message=(
                    f"param-set conflict on {connector}.{operation}: "
                    f"{chosen_str} is incompatible with provided "
                    f"params {conflicting!r}"
                ),
                path=f"{path}.arguments.params",
                suggestion=(
                    f"pick one option for {gating!r} and use ONLY the "
                    f"params under it. Feasible sets: {valid_sets_blob}"
                ),
                severity="error",
            ))

    def _check_conditional_required(
        self, connector: str, operation: str,
        provided: dict, path: str, errors: list[CompileError],
    ) -> None:
        """Flag conditionally-required params that the chosen branch activates
        but the author omitted.

        The inverse of `_check_param_visibility`: there we reject a provided
        param whose gate is unsatisfied; here we reject a *missing* param that
        the chosen (or defaulted) parent value makes required. Visibility
        cascades, so this walks the chain -- e.g. block_ip_new(method='Policy
        Based') requires `ip_type` + `ip_block_policy`; ip_type='IPv4' then
        requires `ip`. A param with its own default_value is satisfied by the
        default (FSR pre-fills it) and is not flagged.
        """
        rules = self.operation_param_required_rules(connector, operation)
        if not rules:
            return
        # Per-param: default value, and the (parent, condition, required) rows.
        from collections import defaultdict
        rows_by_name: dict[str, list[tuple[str | None, str | None, bool]]] = defaultdict(list)
        default_of: dict[str, str | None] = {}
        for name, parent, cond, required, default in rules:
            # Warmup writes top-level parent/condition as empty strings (not
            # NULL); normalize so '' reads as "no parent / no condition".
            parent = parent or None
            cond = cond if cond not in (None, "") else None
            rows_by_name[name].append((parent, cond, required))
            if default not in (None, "") and name not in default_of:
                default_of[name] = default

        def effective(param: str):
            """Provided value if set & non-empty, else the param's default."""
            v = provided.get(param)
            if v not in (None, ""):
                return v
            return default_of.get(param)

        # A param is "active" (FSR would render + enforce it) iff it has a row
        # whose parent is None, or whose parent is active AND the parent's
        # effective value matches the condition. Memoized; cycle-guarded.
        active_cache: dict[str, bool] = {}

        def active(param: str, stack: frozenset) -> bool:
            if param in active_cache:
                return active_cache[param]
            if param in stack:  # defensive: a malformed cyclic schema
                return False
            result = False
            for parent, cond, _req in rows_by_name.get(param, []):
                if parent is None:
                    result = True
                    break
                if active(parent, stack | {param}) and \
                        str(effective(parent)) == str(cond):
                    result = True
                    break
            active_cache[param] = result
            return result

        missing: list[CompileError] = []
        for name, entries in rows_by_name.items():
            # Top-level required params (every row has parent None) used to be
            # deferred to the run_op preflight (_validate_op_params). But the
            # authoring flow (compile → verify_playbook → push) never runs that
            # preflight, so a missing top-level-required param compiled clean
            # and verify_playbook reported ready_to_push=True -- then FSR
            # rejected the call at runtime. We now flag it here as an *error*
            # (conditional/gated misses below stay warnings).
            pure_top_level = all(parent is None for parent, _cond, _req in entries)
            # Already supplied (non-empty literal/ref) → nothing to require.
            if provided.get(name) not in (None, ""):
                continue
            # A default satisfies the requirement (FSR ships the default).
            if default_of.get(name) not in (None, ""):
                continue
            if not active(name, frozenset()):
                continue
            # Required under the *active* branch? A param can be required in
            # one branch and optional in another; only the active row counts.
            req_here = False
            gate_desc = ""
            for parent, cond, required in entries:
                if not required:
                    continue
                if parent is None or (
                        active(parent, frozenset()) and
                        str(effective(parent)) == str(cond)):
                    req_here = True
                    gate_desc = (f" (required when {parent}={cond!r})"
                                 if parent is not None else " (required)")
                    break
            if not req_here:
                continue
            missing.append(CompileError(
                code=ErrorCode.MISSING_FIELD,
                message=(
                    f"required param {name!r} on {connector}.{operation} is "
                    f"missing{gate_desc}; FSR will reject the call at runtime"
                ),
                path=f"{path}.arguments.params.{name}",
                suggestion=f"add {name!r} to arguments.params",
                severity="error" if pure_top_level else "warning",
            ))

        # One sent param the chosen branch hides + one required param missing
        # is a rename (`ip` for block_ip_new's `ip_addresses`): say it, as the
        # run_op preflight does. Live, edit_playbook refused `ip` ten times
        # with "only valid when ip_type=..." and the turn never found
        # `ip_addresses`.
        if len(missing) == 1:
            stray = [p for p, v in provided.items()
                     if v not in (None, "") and p in rows_by_name
                     and not active(p, frozenset())]
            from .connector_args import renamed_param
            want = missing[0].path.rsplit(".", 1)[-1]
            renamed = renamed_param(stray, want) if stray else None
            if renamed:
                missing[0].message += f" -- send your {renamed!r} value as {want!r}"
                missing[0].suggestion = f"rename {renamed!r} to {want!r}"
        errors.extend(missing)


# Catalog step types written by their raw FSR name that have no short alias
# (so no typed argument contract) and appear in no playbook of the library.
# Live (analyst sim): asked to call an existing playbook, the model wrote
# `type: MapPlaybook, playbook: <name>` -- a real catalog row, zero uses -- and
# it compiled, verified, staged and walked clean while calling nothing.
_UNAUTHORABLE_NEAR = {
    "MapPlaybook": "workflow_reference",
    "ReferenceBlock": "workflow_reference",
    "action.reference.block": "workflow_reference",
    "SendEmail": "send_email",
    "ManualDecision": "manual_input",
}


def _unauthorable(written: str, row: Any) -> bool:
    if written in SHORT_TYPE_TO_FSR or row["name"] in _ALIASED:
        return False
    try:
        uses = row["occurrences"]
    except (IndexError, KeyError):
        return False  # an older catalog cannot say; do not guess
    return not uses


_ALIASED = frozenset(SHORT_TYPE_TO_FSR.values())

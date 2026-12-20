"""RewriterMixin -- automatic rewriting of variable references and reserved keys."""
from __future__ import annotations

import re as _re
import sqlite3

from ..errors import CompileError, ErrorCode


class RewriterMixin:
    """Methods for rewriting step refs, input param refs, reserved keys, and jinja."""

    conn: sqlite3.Connection

    # Step type can appear in the IR as either the friendly short form
    # ("set_variable") or the FSR canonical form ("SetVariable"). Both are
    # valid YAML; the parser does not normalize. Check both so PascalCase
    # steps are not silently skipped.
    _SET_VARIABLE_TYPES = frozenset({"set_variable", "SetVariable"})

    def _auto_rewrite_set_var_step_refs(
        self, pb, pi: int, errors: list[CompileError],
        renames: dict[str, str] | None = None,
    ) -> None:
        """Rewrite `vars.steps.<set_var_step>.<key>` → `vars.<key>`.

        A SetVariable value is bound at BOTH `vars.<key>` and
        `vars.steps.<step_name>.<key>` at runtime (live-verified on 8.0:
        a run's context carries the value in both places). `vars.<key>`
        is the canonical form, so rewrite to it and emit a WARNING -- never
        an error: the step-ref form is valid, and refusing it would send
        the agent round a repair loop for a playbook that already works.
        """
        # Map: jinja-key form of step name (spaces→underscores) → set of
        # variable names that step writes.
        sv_keys: dict[str, set[str]] = {}
        for step in pb.steps:
            if step.type not in self._SET_VARIABLE_TYPES or not isinstance(step.arguments, dict):
                continue
            jkey = (step.name or step.id or "").replace(" ", "_")
            if not jkey:
                continue
            args = step.arguments
            keys: set[str] = set()
            if isinstance(args.get("arg_list"), list):
                for it in args["arg_list"]:
                    if isinstance(it, dict) and "name" in it:
                        keys.add(it["name"])
            elif isinstance(args.get("variables"), list):
                # The "variables:" key is the YAML-friendly form the parser
                # preserves before the normalizer converts it to arg_list.
                for it in args["variables"]:
                    if isinstance(it, dict) and "name" in it:
                        keys.add(it["name"])
            else:
                for k in args.keys():
                    if k != "step_variables":
                        keys.add(k)
            if keys:
                sv_keys[jkey] = keys

        if not sv_keys:
            return

        # vars.steps.<jkey>.<key> or vars.steps.<jkey>['<key>'] / ["<key>"]
        # Tracks (jkey, key) → set of step indices where the rewrite fired,
        # so the warning can point at the offending step instead of the
        # whole playbook.
        rewrites_done: dict[tuple[str, str], set[int]] = {}
        _current_si = [-1]  # closed over by patch(); set by the loop below

        # Build search list: each (key_to_match, replacement_var_name).
        # Includes both current keys AND any pre-rename names so refs
        # written before the auto-rename get caught too.
        renames = renames or {}
        rev_renames = {new: old for old, new in renames.items()}

        def _step_ref_patterns(jkey: str, key: str) -> list:
            """All Jinja access forms for `vars.steps.<jkey>.<key>`.

            Covers any mix of dotted and bracketed access on either the
            step name OR the variable key:
              - vars.steps.<jkey>.<key>
              - vars.steps.<jkey>['<key>']  / ["<key>"]
              - vars.steps['<jkey>'].<key>  / ["<jkey>"].<key>
              - vars.steps['<jkey>']['<key>']  (any quote mix)
              - vars['steps']<step><key>     (rare; same combinatorics)
            """
            esc_j, esc_k = _re.escape(jkey), _re.escape(key)
            vs = r"\bvars(?:\.steps|\[\s*['\"]steps['\"]\s*\])"
            # Use non-capturing groups with character classes for the
            # quote chars -- avoids backref numbering issues when
            # composing step + key fragments. Quote-mismatch (e.g.
            # `vars.steps['SV"]`) is a YAML/Jinja syntax error anyway,
            # so character-class quoting is fine.
            sj_dot = r"\." + esc_j
            sj_br  = r"\[\s*['\"]" + esc_j + r"['\"]\s*\]"
            k_dot  = r"\." + esc_k + r"(?=\b|[^A-Za-z0-9_])"
            k_br   = r"\[\s*['\"]" + esc_k + r"['\"]\s*\]"
            k_get  = r"\.get\(\s*['\"]" + esc_k + r"['\"]\s*\)"
            patterns = []
            for sp in (sj_dot, sj_br):
                for kp in (k_dot, k_br, k_get):
                    patterns.append(_re.compile(vs + sp + kp))
            return patterns

        def patch(text: str) -> str:
            for jkey, keys in sv_keys.items():
                # current keys → vars.<current>
                for key in keys:
                    for pat in _step_ref_patterns(jkey, key):
                        new_text, n = pat.subn(f"vars.{key}", text)
                        if n:
                            rewrites_done.setdefault(
                                (jkey, key), set()
                            ).add(_current_si[0])
                            text = new_text
                # pre-rename keys → vars.<current>
                for cur in keys:
                    old = rev_renames.get(cur)
                    if not old:
                        continue
                    for pat in _step_ref_patterns(jkey, old):
                        new_text, n = pat.subn(f"vars.{cur}", text)
                        if n:
                            rewrites_done.setdefault(
                                (jkey, old), set()
                            ).add(_current_si[0])
                            text = new_text
            return text

        for si, step in enumerate(pb.steps):
            _current_si[0] = si
            self._walk_strings_inplace(step.arguments, patch)

        for (jkey, key), step_idxs in rewrites_done.items():
            for si in sorted(i for i in step_idxs if i >= 0):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_ref",
                    message=(
                        f"`vars.steps.{jkey}.{key}` rewritten to `vars.{key}` -- "
                        f"set_variable outputs live at top-level vars, not "
                        f"under the step-output namespace. While the step-ref "
                        f"form also works at runtime (live-verified 8.0.0), "
                        f"the top-level form is the canonical pattern."
                    ),
                    path=f"playbooks[{pi}].steps[{si}].arguments",
                    severity="warning",
                ))

    def _auto_rewrite_input_param_refs(
        self, pb, pi: int, errors: list[CompileError],
    ) -> None:
        """Rewrite `vars.input.<param>` → `vars.input.params.<param>`
        when `<param>` matches a declared playbook parameter.

        FSR exposes trigger inputs at `vars.input.params.<name>`. The
        agent commonly drops the `.params.` segment, which silently
        evaluates to empty at runtime. Mechanical translation > prompt
        rule (mirrors the SetVariable step-ref rewriter pattern).
        """
        params = [p for p in (pb.parameters or [])
                  if isinstance(p, str) and p
                  and p not in {"params", "records", "record"}]
        if not params:
            return

        rewrites_done: dict[str, set[int]] = {}
        _current_si = [-1]

        # vars.input.<p> | vars.input['<p>']  (dot or bracket on the param,
        # but only `vars.input.` -- bracket form on `input` is rare and
        # the substitution would be ambiguous to fix; skip it).
        # Negative lookahead skips already-correct `vars.input.params.<p>`.
        def _patterns(p: str) -> list:
            esc = _re.escape(p)
            vi = r"\bvars\.input(?!\.params\b)"
            tail_dot = r"\." + esc + r"(?=\b|[^A-Za-z0-9_])"
            tail_br  = r"\[\s*['\"]" + esc + r"['\"]\s*\]"
            return [
                (_re.compile(vi + tail_dot), f"vars.input.params.{p}"),
                (_re.compile(vi + tail_br), f"vars.input.params[{p!r}]"),
            ]

        def patch(text: str) -> str:
            for p in params:
                for pat, repl in _patterns(p):
                    new_text, n = pat.subn(repl, text)
                    if n:
                        rewrites_done.setdefault(p, set()).add(_current_si[0])
                        text = new_text
            return text

        for si, step in enumerate(pb.steps):
            _current_si[0] = si
            self._walk_strings_inplace(step.arguments, patch)

        for p in sorted(rewrites_done):
            for si in sorted(i for i in rewrites_done[p] if i >= 0):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_ref",
                    severity="warning",
                    message=(
                        f"`vars.input.{p}` rewritten to "
                        f"`vars.input.params.{p}` -- declared playbook "
                        f"parameters live under `vars.input.params.*`; the "
                        f"bare form evaluates to empty at runtime."
                    ),
                    path=f"playbooks[{pi}].steps[{si}].arguments",
                ))

    _VARS_INPUTS_RE = _re.compile(
        r"\bvars\.inputs(?:\.([A-Za-z_][A-Za-z0-9_]*)"
        r"|\[\s*['\"]([^'\"]+)['\"]\s*\])"
    )

    @staticmethod
    def _declared_input_names(pb) -> set[str]:
        """Names a playbook's trigger declares: its `parameters:` plus the start step's `inputVariables`."""
        names = {p for p in (pb.parameters or []) if isinstance(p, str) and p}
        for step in pb.steps:
            if (getattr(step, "type", "") or "") not in ("start", "start_on_create", "start_on_update"):
                continue
            for iv in (step.arguments or {}).get("inputVariables") or []:
                name = iv.get("name") if isinstance(iv, dict) else iv
                if isinstance(name, str) and name:
                    names.add(name)
        return names

    @staticmethod
    def _fed_input_names(pb) -> set[str]:
        """Declared names a run fills into `vars.input.params`: those with an `inputVariables` row.

        Live-verified: a name under `parameters:` only (plain start step) leaves `vars.input.params.<name>`
        and `vars.inputs.<name>` empty; only `vars.<name>` holds it. A module/record-action start maps them.
        """
        declared = {p for p in (pb.parameters or []) if isinstance(p, str) and p}
        fed: set[str] = set()
        for step in pb.steps:
            if (getattr(step, "type", "") or "") not in ("start", "start_on_create", "start_on_update"):
                continue
            args = step.arguments or {}
            if args.get("module") or args.get("resources"):
                return declared
            for key in ("inputVariables", "inputs"):
                for iv in args.get(key) or []:
                    name = iv.get("name") if isinstance(iv, dict) else iv
                    if isinstance(name, str) and name:
                        fed.add(name)
        return fed

    def _auto_rewrite_vars_inputs_refs(
        self, pb, pi: int, errors: list[CompileError],
    ) -> None:
        """`vars.inputs.<name>` -> `vars.input.params.<name>` for a declared input that a run fills.

        Live-verified on the lab box: a run started with `inputs=` fills `vars.inputs.<name>`; the Execute
        dialog, API trigger values and a parent playbook's call fill `vars.input.params.<name>`. Declared
        inputs therefore read as `vars.input.params`, PROVIDED the start step has an `inputVariables` row
        (or is a module start). A name under `parameters:` alone is flagged, not rewritten: neither form is
        filled. An undeclared `vars.inputs.<name>` is left as written and flagged.
        """
        declared = self._declared_input_names(pb)
        fed = self._fed_input_names(pb)
        rewritten: dict[str, set[int]] = {}
        unknown: dict[str, set[int]] = {}
        starved: dict[str, set[int]] = {}
        cur = [-1]

        def patch(text: str) -> str:
            def repl(m: _re.Match) -> str:
                name = m.group(1) or m.group(2)
                if name in fed:
                    rewritten.setdefault(name, set()).add(cur[0])
                    return f"vars.input.params.{name}" if m.group(1) else f"vars.input.params[{name!r}]"
                (starved if name in declared else unknown).setdefault(name, set()).add(cur[0])
                return m.group(0)
            return self._VARS_INPUTS_RE.sub(repl, text)

        for si, step in enumerate(pb.steps):
            cur[0] = si
            self._walk_strings_inplace(step.arguments, patch)

        for name in sorted(rewritten):
            for si in sorted(rewritten[name]):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_ref", severity="warning",
                    message=(f"`vars.inputs.{name}` rewritten to `vars.input.params.{name}` -- the inputs= "
                             f"route fills vars.inputs, but the Execute dialog, an API run with the trigger "
                             f"values and a parent playbook fill vars.input.params; params works on all of them"),
                    path=f"playbooks[{pi}].steps[{si}].arguments",
                ))
        for name in sorted(starved):
            for si in sorted(starved[name]):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_ref", severity="warning",
                    message=(f"{name!r} is listed under parameters: only, so `vars.inputs.{name}` reads empty on an "
                             f"API run, and rewriting it to `vars.input.params.{name}` would not help there "
                             f"(`vars.{name}` holds the value). Add it to the start step's inputVariables."),
                    path=f"playbooks[{pi}].steps[{si}].arguments",
                    suggestion=f"on the start step: inputVariables: [{{name: {name}, type: text, required: false}}]",
                ))
        for name in sorted(unknown):
            for si in sorted(unknown[name]):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_ref", severity="warning",
                    message=(f"`vars.inputs.{name}` is filled only by a run started with inputs=, not by the "
                             f"Execute dialog or a parent playbook's call; declare {name!r} under the start "
                             f"step's inputVariables (and parameters:) and read `vars.input.params.{name}`"),
                    path=f"playbooks[{pi}].steps[{si}].arguments",
                    suggestion=f"add {name!r} to parameters: and inputVariables: on the start step",
                ))

    def _steer_manual_input_param_refs(
        self, pb, pi: int, errors: list[CompileError],
    ) -> None:
        """Steer `vars.input.params.<name>` to the manual_input step that
        collects `<name>`.

        The model commonly reads an analyst-entered value off the trigger
        params bag (`vars.input.params.ip_address`) when the value is actually
        collected by a manual_input step and lives at
        `vars.steps.<step>.input.<name>`. When `<name>` is NOT a declared
        playbook parameter but EXACTLY ONE manual_input step declares an input
        field of that name, the right target is derivable -- steer the
        reference there with a warning rather than erroring. Ambiguous (more
        than one manual_input declares the field) or unmatched names fall
        through to `_validate_input_param_refs`, which still errors. Runs
        BEFORE that validation. Mechanical translation > prompt rule.
        """
        declared = {p for p in (pb.parameters or [])
                    if isinstance(p, str) and p}
        field_steps: dict[str, list[str]] = {}
        for step in pb.steps:
            if (getattr(step, "type", "") or "") != "manual_input":
                continue
            inputs = (step.arguments or {}).get("inputs")
            if not isinstance(inputs, list):
                continue
            for item in inputs:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    fn = item["name"]
                    bucket = field_steps.setdefault(fn, [])
                    if step.name and step.name not in bucket:
                        bucket.append(step.name)
        steerable = {n: s[0] for n, s in field_steps.items()
                     if n not in declared and len(s) == 1}
        if not steerable:
            return

        done: dict[tuple[str, str], set[int]] = {}
        _cur = [-1]

        def patch(text: str) -> str:
            for name, stepname in steerable.items():
                repl = f"vars.steps.{stepname.replace(' ', '_')}.input.{name}"
                esc = _re.escape(name)
                for pat in (
                    _re.compile(r"\bvars\.input\.params\." + esc
                                + r"(?=\b|[^A-Za-z0-9_])"),
                    _re.compile(r"\bvars\.input\.params\[\s*['\"]" + esc
                                + r"['\"]\s*\]"),
                ):
                    new_text, n = pat.subn(repl, text)
                    if n:
                        done.setdefault((name, stepname), set()).add(_cur[0])
                        text = new_text
            return text

        for si, step in enumerate(pb.steps):
            _cur[0] = si
            self._walk_strings_inplace(step.arguments, patch)

        for (name, stepname), sis in done.items():
            slug = stepname.replace(" ", "_")
            for si in sorted(i for i in sis if i >= 0):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_ref",
                    severity="warning",
                    message=(
                        f"`vars.input.params.{name}` steered to "
                        f"`vars.steps.{slug}.input.{name}` -- that value is "
                        f"collected by the manual input step {stepname!r}, not "
                        f"a trigger parameter."
                    ),
                    path=f"playbooks[{pi}].steps[{si}].arguments",
                ))

    # Reserved trigger inputs that exist at runtime WITHOUT a declared
    # `parameters:` entry: `vars.input.records` / `vars.input.record` are
    # the selected record(s) the trigger fired on; `vars.input.params` is
    # the params bag itself. Everything else under `vars.input.params.*`
    # MUST correspond to a declared playbook parameter, or the trigger has
    # no such input variable and the jinja evaluates empty at runtime.
    _PARAM_REF_RE = _re.compile(
        r"\bvars\.input\.params"
        r"(?:\.([A-Za-z_][A-Za-z0-9_]*)"          # .name
        r"|\[\s*['\"]([^'\"]+)['\"]\s*\])"          # ['name'] / ["name"]
    )

    def _validate_input_param_refs(
        self, pb, pi: int, errors: list[CompileError],
    ) -> None:
        """Error on `vars.input.params.<name>` references whose `<name>` is
        not a declared playbook parameter.

        FSR only materializes `vars.input.params.<name>` for parameters
        declared on the trigger step. A reference to an undeclared name
        silently evaluates to empty at runtime -- the classic "set_variable
        assumed vars.input.params.X but no parameter X was defined" bug.
        Run AFTER `_auto_rewrite_input_param_refs` so bare `vars.input.X`
        forms have already been promoted to their `.params.` shape.
        """
        declared = self._declared_input_names(pb)
        seen: dict[str, set[int]] = {}

        def scan(text: str, si: int) -> None:
            for m in self._PARAM_REF_RE.finditer(text):
                name = m.group(1) or m.group(2)
                if name and name not in declared:
                    seen.setdefault(name, set()).add(si)

        for si, step in enumerate(pb.steps):
            self._walk_strings_inplace_ro(step.arguments, lambda t, _si=si: scan(t, _si))

        for name in sorted(seen):
            for si in sorted(seen[name]):
                errors.append(CompileError(
                    code=ErrorCode.BAD_VALUE, check="value_ref",
                    message=(
                        f"`vars.input.params.{name}` references playbook "
                        f"parameter {name!r}, which is not declared. Add "
                        f"{name!r} to the playbook's `parameters:` list "
                        f"(editing the open playbook: {{op: add_parameter, "
                        f"name: {name}}}) so the "
                        f"trigger materializes it as an input variable -- "
                        f"otherwise the reference evaluates to empty at runtime."
                    ),
                    path=f"playbooks[{pi}].steps[{si}].arguments",
                    suggestion=(
                        f"add `parameters: [..., {name}]` to "
                        f"playbooks[{pi}] (the trigger step's inputs)"
                    ),
                ))

    # `vars.input.records[<n>].<field>` / `['<field>']`, and the single-record
    # `vars.input.record.<field>`: a read of the record the trigger fired on.
    _RECORD_REF_RE = _re.compile(
        r"\bvars\.input\.(?:records\s*\[\s*\d+\s*\]|record\b)"
        r"(?:\.([A-Za-z_][A-Za-z0-9_]*)"
        r"|\[\s*['\"]([^'\"]+)['\"]\s*\])"
    )
    _TRIGGER_TYPES = frozenset({"start", "start_on_create", "start_on_update",
                                "start_on_delete"})

    def _validate_input_record_refs(
        self, pb, pi: int, errors: list[CompileError],
    ) -> None:
        """Flag reads of a field the trigger module does not have.

        Live (analyst sim): three alert playbooks read
        `vars.input.records[0].destIp` / `.destinationAddress` -- the field is
        `destinationIp`. Each compiled, verified, and would have queried with
        an empty value on every run. The typed walk only resolves
        `vars.steps.*`, so nothing looked. This reuses the field validator the
        trigger filters and find_record already go through: same
        did-you-mean, same system fields, same severity rule (error against a
        catalog read from the target box, warning against a generic one).
        """
        from ...module_schema import module_name
        from ..typed_args.field_validator import FieldValueValidator
        trigger = next((s for s in pb.steps
                        if s.type in self._TRIGGER_TYPES), None)
        a = getattr(trigger, "arguments", None) or {}
        module = module_name(a.get("module") or a.get("resource"))
        if not module:
            return
        named: list[tuple[str, str]] = []
        seen: set[str] = set()
        for si, step in enumerate(pb.steps):
            def scan(text: str, _si: int = si) -> None:
                for m in self._RECORD_REF_RE.finditer(text):
                    field = m.group(1) or m.group(2)
                    if field and field not in seen:
                        seen.add(field)
                        named.append((field, f"playbooks[{pi}].steps[{_si}].arguments"))
            self._walk_strings_inplace_ro(step.arguments, scan)
        if named:
            FieldValueValidator(self.conn).validate_field_names(named, module, errors)

    @classmethod
    def _walk_strings_inplace_ro(cls, value, fn) -> None:
        """Read-only string walk: call `fn(str)` for every string leaf
        without mutating. Mirrors `_walk_strings_inplace`'s traversal."""
        if isinstance(value, dict):
            for v in value.values():
                if isinstance(v, str):
                    fn(v)
                else:
                    cls._walk_strings_inplace_ro(v, fn)
        elif isinstance(value, list):
            for v in value:
                if isinstance(v, str):
                    fn(v)
                else:
                    cls._walk_strings_inplace_ro(v, fn)

    @classmethod
    def _walk_strings_inplace(cls, value, fn) -> None:
        if isinstance(value, dict):
            for k, v in list(value.items()):
                if isinstance(v, str):
                    value[k] = fn(v)
                else:
                    cls._walk_strings_inplace(v, fn)
        elif isinstance(value, list):
            for i, v in enumerate(value):
                if isinstance(v, str):
                    value[i] = fn(v)
                else:
                    cls._walk_strings_inplace(v, fn)

    def _auto_coerce_timestamp_calls(self, pb, pi: int, errors: list[CompileError]) -> None:
        """Rewrite ``arrow...timestamp()`` to ``arrow...int_timestamp`` and warn.

        On FortiSOAR 8.0.1 the box's arrow exposes ``timestamp`` as an int property, so the Python
        call form fails at run time with ``'int' object is not callable``. The property form renders
        the epoch int. The rewrite is warning-level: the author's intent (an epoch) is unambiguous.
        """
        from ..time_exprs import coerce_timestamp_calls

        for si, step in enumerate(pb.steps):
            if not isinstance(step.arguments, dict) and not getattr(step, "for_each", None):
                continue
            for field_name in ("arguments", "for_each"):
                container = getattr(step, field_name, None)
                if not container:
                    continue
                hits: list[int] = []

                def _patch(text: str) -> str:
                    if "timestamp()" not in text:
                        return text
                    new, n = coerce_timestamp_calls(text)
                    hits.append(n)
                    return new

                self._walk_strings_inplace(container, _patch)
                if hits:
                    errors.append(CompileError(
                        code=ErrorCode.BAD_VALUE, check="value_ref",
                        message=(f"step {step.id!r}: arrow ... .timestamp() was rewritten to "
                                 f".int_timestamp ({sum(hits)} use(s)); on FortiSOAR 8.0.1 timestamp "
                                 f"is an int property and the call form fails at run time"),
                        path=f"playbooks[{pi}].steps[{si}].{field_name}",
                        suggestion="write .int_timestamp (no parentheses) in new playbooks",
                        severity="warning",
                    ))

    def _auto_rename_reserved_set_var_keys(
        self, pb, pi: int, errors: list[CompileError],
    ) -> dict[str, str]:
        """Rename any SetVariable keys that collide with FSR's reserved
        runtime names, then rewrite matching `vars.<reserved>` template
        references everywhere in the same playbook.

        Reserved keys (e.g. `message`, `result`, `input`) are treated by
        the FSR engine as structured envelopes; setting them to a plain
        string crashes the runtime with `'str' object has no attribute
        'get'`. Rather than failing compile, we mechanically rename
        `<reserved>` → `<reserved>_var` and patch downstream
        `vars.<reserved>` references so the playbook still does what
        the author meant. A warning is emitted per rename so the agent
        and the user see what we did.
        """
        # Lazy import to avoid a circular dep with validator.py.
        from fsr_playbooks.compiler.validator import _RESERVED_VARS_KEYS

        renames: dict[str, str] = {}
        for si, step in enumerate(pb.steps):
            if step.type not in self._SET_VARIABLE_TYPES or not isinstance(step.arguments, dict):
                continue
            args = step.arguments
            spath = f"playbooks[{pi}].steps[{si}]"
            # Three shapes: flat dict {name: value}, arg_list:[{name,value}],
            # or variables:[{name,value}] (pre-normalization YAML form).
            if isinstance(args.get("arg_list"), list):
                for k, item in enumerate(args["arg_list"]):
                    if isinstance(item, dict) and item.get("name") in _RESERVED_VARS_KEYS:
                        old = item["name"]
                        new = self._safe_rename(old, _RESERVED_VARS_KEYS)
                        item["name"] = new
                        renames[old] = new
                        errors.append(CompileError(
                            code=ErrorCode.BAD_VALUE, check="value_ref",
                            message=(
                                f"set_variable key {old!r} is reserved by FSR "
                                f"runtime; auto-renamed to {new!r}. Downstream "
                                f"`vars.{old}` references rewritten to "
                                f"`vars.{new}`."
                            ),
                            path=f"{spath}.arguments.arg_list[{k}].name",
                            severity="warning",
                        ))
            elif isinstance(args.get("variables"), list):
                for k, item in enumerate(args["variables"]):
                    if isinstance(item, dict) and item.get("name") in _RESERVED_VARS_KEYS:
                        old = item["name"]
                        new = self._safe_rename(old, _RESERVED_VARS_KEYS)
                        item["name"] = new
                        renames[old] = new
                        errors.append(CompileError(
                            code=ErrorCode.BAD_VALUE, check="value_ref",
                            message=(
                                f"set_variable key {old!r} is reserved by FSR "
                                f"runtime; auto-renamed to {new!r}. Downstream "
                                f"`vars.{old}` references rewritten to "
                                f"`vars.{new}`."
                            ),
                            path=f"{spath}.arguments.variables[{k}].name",
                            severity="warning",
                        ))
            else:
                for old in list(args.keys()):
                    if old in _RESERVED_VARS_KEYS and old != "step_variables":
                        # `message` as a dict is the record-message sugar
                        # (not a user var) -- leave it for the message
                        # normalizer downstream.
                        if old == "message" and isinstance(args[old], dict):
                            continue
                        # `ignore_errors` as a bool is a step-level
                        # property (suppress failure propagation), not a
                        # user variable -- do not rename it.
                        if old == "ignore_errors" and isinstance(args[old], bool):
                            continue
                        new = self._safe_rename(old, _RESERVED_VARS_KEYS)
                        args[new] = args.pop(old)
                        renames[old] = new
                        errors.append(CompileError(
                            code=ErrorCode.BAD_VALUE, check="value_ref",
                            message=(
                                f"set_variable key {old!r} is reserved by FSR "
                                f"runtime; auto-renamed to {new!r}. Downstream "
                                f"`vars.{old}` references rewritten to "
                                f"`vars.{new}`."
                            ),
                            path=f"{spath}.arguments.{old}",
                            severity="warning",
                        ))

        if not renames:
            return renames
        # Walk every string in every step's args and rewrite top-level
        # `vars.<old>` references. NOT `vars.steps.<X>.<old>` -- those
        # are step-output reads in a different namespace.
        for step in pb.steps:
            self._rewrite_vars_refs(step.arguments, renames, _re)
        return renames

    @staticmethod
    def _safe_rename(old: str, taken: set[str]) -> str:
        """Pick a non-reserved replacement for a reserved key."""
        for cand in (f"{old}_var", f"my_{old}", f"{old}_value", f"{old}_2"):
            if cand not in taken:
                return cand
        return f"{old}_renamed"

    def _rewrite_vars_refs(cls, value, renames: dict[str, str], _re) -> None:
        """In-place: rewrite `vars.<old>` and `vars['<old>']` to the new
        name throughout a nested args structure. Skips `vars.steps.*`."""
        if isinstance(value, dict):
            for k, v in list(value.items()):
                if isinstance(v, str):
                    value[k] = cls._patch_jinja(v, renames, _re)
                else:
                    cls._rewrite_vars_refs(v, renames, _re)
        elif isinstance(value, list):
            for i, v in enumerate(value):
                if isinstance(v, str):
                    value[i] = cls._patch_jinja(v, renames, _re)
                else:
                    cls._rewrite_vars_refs(v, renames, _re)

    @staticmethod
    def _patch_jinja(text: str, renames: dict[str, str], _re) -> str:
        """Rewrite top-level `vars.<old>` (any access form) → `vars.<new>`.

        Catches all three Jinja access forms:
          - dotted:    `vars.message`
          - single:    `vars['message']`
          - double:    `vars["message"]`
        Skips `vars.steps.<X>.<old>` -- that's the step-output namespace,
        handled by `_auto_rewrite_set_var_step_refs`.
        """
        for old, new in renames.items():
            esc = _re.escape(old)
            # Form 1: vars.<old>  (negative lookbehind blocks vars.steps.<old>)
            text = _re.sub(
                r"(?<!\.steps)\bvars\." + esc + r"(?=\b|[^A-Za-z0-9_])",
                f"vars.{new}", text,
            )
            # Form 2: vars['<old>'] / vars["<old>"]
            text = _re.sub(
                r"\bvars\[\s*(['\"])" + esc + r"\1\s*\]",
                f"vars.{new}", text,
            )
            # Form 3: vars.get('<old>') / vars.get("<old>")  -- keep the
            # .get() call (soft-fail semantics the author chose), just
            # swap the key string.
            text = _re.sub(
                r"(\bvars\.get\(\s*)(['\"])" + esc + r"\2(\s*\))",
                lambda m: f"{m.group(1)}{m.group(2)}{new}{m.group(2)}{m.group(3)}",
                text,
            )
        return text


"""Regression tests for the connector linter's false positives on working connectors.

Each test builds a small fixture connector in tmp_path. Each fix has a paired assertion that
the real defect it must still catch is still reported, so the fix cannot quietly weaken a check.
"""
from __future__ import annotations

import json
import textwrap
from pathlib import Path

from fsr_playbooks.connectors import Severity, resolve_dispatch, validate_connector
from fsr_playbooks.connectors.lint.runner import load_connector

CONNECTOR_BASE = textwrap.dedent("""
    from connectors.core.connector import Connector, ConnectorError

    class C(Connector):
        def execute(self, config, operation, params, **kwargs):
            return None

        def check_health(self, config):
            return True
""")


def _info(ops, *, publisher=True):
    info = {"name": "t", "label": "T", "version": "1.0.0", "description": "d", "category": "Tools",
            "operations": [{"operation": o["operation"], "title": o["operation"],
                            "description": "d", "parameters": o.get("parameters", [])} for o in ops]}
    if publisher:
        info["publisher"] = "P"
    return info


def _write(root: Path, *, info: dict, operations_py: str | None = None, connector_py: str | None = None,
           extra: dict[str, str] | None = None) -> Path:
    (root / "info.json").write_text(json.dumps(info))
    if operations_py is not None:
        (root / "operations.py").write_text(textwrap.dedent(operations_py))
    if connector_py is not None:
        (root / "connector.py").write_text(textwrap.dedent(connector_py))
    for name, src in (extra or {}).items():
        (root / name).write_text(textwrap.dedent(src))
    return root


def _errors(root: Path) -> set[str]:
    return {i.code for i in validate_connector(root) if i.severity == Severity.ERROR}


def _codes(root: Path, severity: Severity) -> set[str]:
    return {i.code for i in validate_connector(root) if i.severity == severity}


# --------------------------- OP005: health handler arity -------------------------

def test_health_handler_takes_config_only(tmp_path):
    # FortiSOAR calls check_health(config). A handler that takes only config is correct.
    ops = [{"operation": "check_health"}, {"operation": "ping"}]
    root = _write(tmp_path, info=_info(ops), connector_py=CONNECTOR_BASE, operations_py="""
        def health_check(config):
            return True

        def ping(config, params):
            return {}

        operations = {'check_health': health_check, 'ping': ping}
    """)
    assert "OP005" not in _errors(root)


def test_health_handler_with_no_arguments_is_still_flagged(tmp_path):
    ops = [{"operation": "check_health"}]
    root = _write(tmp_path, info=_info(ops), connector_py=CONNECTOR_BASE, operations_py="""
        def health_check():
            return True

        operations = {'check_health': health_check}
    """)
    assert "OP005" in _errors(root)


def test_operation_handler_still_needs_config_and_params(tmp_path):
    # The (config, params) requirement is unchanged for ordinary operations.
    ops = [{"operation": "ping"}]
    root = _write(tmp_path, info=_info(ops), connector_py=CONNECTOR_BASE, operations_py="""
        def ping(config):
            return {}

        operations = {'ping': ping}
    """)
    assert "OP005" in _errors(root)


# --------------------------- OP001: dispatch through execute() --------------------

FORTIGATE_STYLE_CONNECTOR = """
    from connectors.core.connector import Connector, ConnectorError
    from .operation import check_health, fortigate_operations

    class FortiGate(Connector):
        def execute(self, config, operation, params, **kwargs):
            action = fortigate_operations.get(operation)
            if action is None:
                raise ConnectorError('Unsupported operation: {}'.format(operation))
            return action(config, params)

        def check_health(self, config):
            return check_health(config)
"""

FORTIGATE_STYLE_OPERATION = """
    def check_health(config):
        return True

    def ping(config, params):
        return {}

    fortigate_operations = {'ping': ping}
"""


def test_dispatch_table_imported_into_connector_resolves(tmp_path):
    # The operation table lives in operation.py; connector.py's execute() looks it up.
    root = _write(tmp_path, info=_info([{"operation": "ping"}]),
                  connector_py=FORTIGATE_STYLE_CONNECTOR, extra={"operation.py": FORTIGATE_STYLE_OPERATION})
    assert "OP001" not in _errors(root)
    disp = resolve_dispatch(load_connector(root)[0])
    assert disp.found and disp.mapping == {"ping": "ping"}
    assert disp.path is not None and disp.path.name == "operation.py"


def test_declared_op_missing_from_imported_table_is_still_flagged(tmp_path):
    # Routing through execute() must not switch off OP002 for the table it reaches.
    root = _write(tmp_path, info=_info([{"operation": "ping"}, {"operation": "pong"}]),
                  connector_py=FORTIGATE_STYLE_CONNECTOR, extra={"operation.py": FORTIGATE_STYLE_OPERATION})
    assert "OP002" in _errors(root)


def test_lookup_of_unbound_table_is_still_op001(tmp_path):
    # execute() looks up a name that nothing defines or imports: it cannot reach a handler.
    root = _write(tmp_path, info=_info([{"operation": "ping"}]), connector_py="""
        from connectors.core.connector import Connector

        class C(Connector):
            def execute(self, config, operation, params, **kwargs):
                return ops_table.get(operation)(config, params)

            def check_health(self, config):
                return True
    """)
    assert "OP001" in _errors(root)


def test_connector_without_operations_py_routing_in_connector_is_clean(tmp_path):
    # Exchange-style: no operations.py, the dict lives in connector.py. Not a PKG003 error.
    root = _write(tmp_path, info=_info([{"operation": "ping"}]), connector_py="""
        from connectors.core.connector import Connector

        def ping(config, params):
            return {}

        supported_operations = {'ping': ping}

        class C(Connector):
            def execute(self, config, operation, params, **kwargs):
                fn = supported_operations.get(operation)
                return fn(config, params)

            def check_health(self, config):
                return True
    """)
    errors = _errors(root)
    assert "PKG003" not in errors and "OP001" not in errors


def test_missing_connector_py_is_still_an_error(tmp_path):
    root = _write(tmp_path, info=_info([{"operation": "ping"}]),
                  operations_py="def ping(config, params): return {}\n\noperations = {'ping': ping}\n")
    errors = _errors(root)
    assert "PKG004" in errors


# --------------------------- INFO010: label entries are not inputs ----------------

def test_label_section_header_needs_no_name(tmp_path):
    ops = [{"operation": "ping", "parameters": [
        {"type": "label", "label": "Basic Settings", "visible": True},
    ]}]
    root = _write(tmp_path, info=_info(ops), connector_py=CONNECTOR_BASE, operations_py="""
        def ping(config, params):
            return {}

        operations = {'ping': ping}
    """)
    assert "INFO010" not in _errors(root)


def test_nameless_input_parameter_is_still_an_error(tmp_path):
    ops = [{"operation": "ping", "parameters": [{"type": "text", "title": "Anon"}]}]
    root = _write(tmp_path, info=_info(ops), connector_py=CONNECTOR_BASE, operations_py="""
        def ping(config, params):
            return {}

        operations = {'ping': ping}
    """)
    assert "INFO010" in _errors(root)


# --------------------------- PARAM001: whole-dict escape ---------------------------

PARAM_OPERATIONS_BASE = """
    from pydantic import BaseModel

    class GetUserIn(BaseModel):
        user: str

    def _parse(model, params):
        return model(**params)

    def get_user(config, params):
        inp = _parse(GetUserIn, params)
        return inp.user

    def get_user_direct(config, params):
        inp = GetUserIn(**params)
        return inp.user

    operations = {'get_user': get_user, 'get_user_direct': get_user_direct}
"""


def test_params_passed_whole_to_a_model_reads_every_key(tmp_path):
    ops = [
        {"operation": "get_user", "parameters": [{"name": "user", "type": "text", "required": True}]},
        {"operation": "get_user_direct", "parameters": [{"name": "user", "type": "text", "required": True}]},
    ]
    root = _write(tmp_path, info=_info(ops), connector_py=CONNECTOR_BASE, operations_py=PARAM_OPERATIONS_BASE)
    assert "PARAM001" not in _codes(root, Severity.WARN)


def test_required_key_never_read_and_dict_not_escaped_is_still_warned(tmp_path):
    # The dict is only logged or indexed for another key: nothing hands it on whole, so the
    # required 'user' really is unread and must still be reported.
    ops = [{"operation": "get_user", "parameters": [{"name": "user", "type": "text", "required": True}]}]
    root = _write(tmp_path, info=_info(ops), connector_py=CONNECTOR_BASE, operations_py="""
        import logging
        logger = logging.getLogger('t')

        def get_user(config, params):
            logger.info('params: {}'.format(params))
            return params['other']

        operations = {'get_user': get_user}
    """)
    assert "PARAM001" in _codes(root, Severity.WARN)


# --------------------------- OP003: health key is not an operation ----------------

def test_check_health_key_in_dispatch_is_not_an_extra_op(tmp_path):
    ops = [{"operation": "ping"}]
    root = _write(tmp_path, info=_info(ops), connector_py=CONNECTOR_BASE, operations_py="""
        def health_check(config):
            return True

        def ping(config, params):
            return {}

        operations = {'check_health': health_check, 'ping': ping}
    """)
    assert "OP003" not in _codes(root, Severity.WARN)


def test_other_extra_dispatch_key_still_warns(tmp_path):
    ops = [{"operation": "ping"}]
    root = _write(tmp_path, info=_info(ops), connector_py=CONNECTOR_BASE, operations_py="""
        def ping(config, params):
            return {}

        def extra(config, params):
            return {}

        operations = {'ping': ping, 'extra': extra}
    """)
    assert "OP003" in _codes(root, Severity.WARN)


# --------------------------- INFO001 publisher ------------------------------------

def test_missing_publisher_warns_as_info016(tmp_path):
    root = _write(tmp_path, info=_info([{"operation": "ping"}], publisher=False), connector_py=CONNECTOR_BASE,
                  operations_py="def ping(config, params): return {}\n\noperations = {'ping': ping}\n")
    assert "INFO001" not in _errors(root)
    assert "INFO016" in _codes(root, Severity.WARN)

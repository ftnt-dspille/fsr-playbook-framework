"""fsr_playbooks.connectors: the connector static-validation core folded in from
the standalone connector toolkit. Pins that the move kept the behaviour: a clean
connector validates, a planted defect is caught, and the hardened dispatch
resolver handles incremental registration (no false 'op not dispatched')."""
from __future__ import annotations

import json
import textwrap
from pathlib import Path

from fsr_playbooks.connectors import (
    Severity,
    resolve_dispatch,
    scan,
    validate_connector,
)
from fsr_playbooks.connectors.lint.runner import load_connector

GOLDEN = Path(__file__).resolve().parents[2] / "tooling/evals/connector_build/golden/cg1_ipinfo"


def _errors(root: Path) -> set[str]:
    return {i.code for i in validate_connector(root) if i.severity == Severity.ERROR}


def test_golden_connector_validates_clean():
    assert _errors(GOLDEN) == set()
    assert scan(GOLDEN) == []


def test_missing_required_info_field_is_flagged(tmp_path):
    for f in ("operations.py", "connector.py"):
        (tmp_path / f).write_text((GOLDEN / f).read_text())
    info = json.loads((GOLDEN / "info.json").read_text())
    info.pop("label")
    (tmp_path / "info.json").write_text(json.dumps(info))
    assert "INFO001" in _errors(tmp_path)


def test_missing_publisher_is_a_warning_not_an_error(tmp_path):
    # Probe-proven: the importer accepts an info.json without 'publisher'.
    for f in ("operations.py", "connector.py"):
        (tmp_path / f).write_text((GOLDEN / f).read_text())
    info = json.loads((GOLDEN / "info.json").read_text())
    info.pop("publisher")
    (tmp_path / "info.json").write_text(json.dumps(info))
    assert "INFO001" not in _errors(tmp_path)
    warn = {i.code for i in validate_connector(tmp_path) if i.severity == Severity.WARN}
    assert "INFO016" in warn


def test_unknown_keys_warn_with_did_you_mean(tmp_path):
    # The importer silently ignores unknown keys, so a typo'd key installs
    # cleanly and the intended setting never applies. The linter warns with
    # a close-match suggestion instead of blocking.
    for f in ("operations.py", "connector.py"):
        (tmp_path / f).write_text((GOLDEN / f).read_text())
    info = json.loads((GOLDEN / "info.json").read_text())
    info["annotaion"] = "oops"  # top-level typo near 'annotation'? no -- near nothing top-level
    info["publiser"] = "Acme"  # top-level typo of 'publisher'
    info["operations"][0]["enable"] = False  # op-level typo of 'enabled' (8 shipped manifests carry it)
    (tmp_path / "info.json").write_text(json.dumps(info))
    issues = {i.code: i for i in validate_connector(tmp_path) if i.severity == Severity.WARN}
    assert "INFO014" in issues and "publiser" in issues["INFO014"].message and "'publisher'" in issues["INFO014"].message
    assert "INFO015" in issues and "enable" in issues["INFO015"].message and "'enabled'" in issues["INFO015"].message


def test_platform_keys_shipped_in_the_corpus_never_warn(tmp_path):
    # Keys real manifests carry (generic-dispatch sentinels, ingestion blocks)
    # are in the vocabulary and must stay silent.
    for f in ("operations.py", "connector.py"):
        (tmp_path / f).write_text((GOLDEN / f).read_text())
    info = json.loads((GOLDEN / "info.json").read_text())
    op = info["operations"][0]
    op["handler_method"] = False
    op["http_method"] = "GET"
    op["visible"] = True
    op["parameters"] = "list"
    info["ingestion_supported"] = False
    info["fsrMinCompatibility"] = "7.6.0"
    (tmp_path / "info.json").write_text(json.dumps(info))
    warns = [i.message for i in validate_connector(tmp_path) if i.severity == Severity.WARN and "not a known" in i.message]
    assert warns == [], warns


def test_prose_annotation_is_flagged(tmp_path):
    # The importer rejects a prose annotation with only the catch-all 'same
    # name' error; the linter must catch it before a deploy is attempted.
    for f in ("operations.py", "connector.py"):
        (tmp_path / f).write_text((GOLDEN / f).read_text())
    info = json.loads((GOLDEN / "info.json").read_text())
    info["operations"][0]["annotation"] = "Fetch a random dad joke"
    (tmp_path / "info.json").write_text(json.dumps(info))
    errors = _errors(tmp_path)
    assert "INFO012" in errors
    assert "INFO013" not in errors


def test_annotation_shapes_from_the_install_sweep(tmp_path):
    # Probe-proven on 8.0.1: a leading digit installs ('1_dad'), hyphens and
    # non-ASCII are rejected, and the cap is exactly 100 characters.
    for f in ("operations.py", "connector.py"):
        (tmp_path / f).write_text((GOLDEN / f).read_text())
    info = json.loads((GOLDEN / "info.json").read_text())
    info["operations"][0]["annotation"] = "1_dad"
    (tmp_path / "info.json").write_text(json.dumps(info))
    assert "INFO012" not in _errors(tmp_path)

    info["operations"][0]["annotation"] = "get-dad-joke"
    (tmp_path / "info.json").write_text(json.dumps(info))
    assert "INFO012" in _errors(tmp_path)

    info["operations"][0]["annotation"] = "a" * 101
    (tmp_path / "info.json").write_text(json.dumps(info))
    assert "INFO013" in _errors(tmp_path)

    info["operations"][0]["annotation"] = "a" * 100
    (tmp_path / "info.json").write_text(json.dumps(info))
    assert "INFO012" not in _errors(tmp_path) and "INFO013" not in _errors(tmp_path)


def test_incremental_dispatch_resolves(tmp_path):
    (tmp_path / "info.json").write_text(json.dumps({
        "name": "t", "label": "T", "version": "1.0.0", "publisher": "P",
        "operations": [{"operation": o, "title": o, "parameters": []} for o in ("a", "b")]}))
    (tmp_path / "operations.py").write_text(textwrap.dedent("""
        def a(config, params): pass
        def b(config, params): pass
        operations = {}
        operations['a'] = a
        operations['b'] = b
    """))
    (tmp_path / "connector.py").write_text(textwrap.dedent("""
        from connectors.core.connector import Connector
        class C(Connector):
            def execute(self, config, operation, params, **kwargs): pass
            def check_health(self, config): return True
    """))
    disp = resolve_dispatch(load_connector(tmp_path)[0])
    assert set(disp.mapping) == {"a", "b"}
    assert "OP002" not in _errors(tmp_path)

"""The connector-audit scorer: ops vs mock coverage, tests, models, docs."""
from __future__ import annotations

import json

from tooling.cli import (
    _audit_lines,
    _audit_mock_registry,
    _audit_repo,
    cmd_connector_audit,
)


def _make_repo(tmp_path, name="acme-edr", ops=("op_one", "op_two"), fixtures=("op_one",)):
    repo = tmp_path / name
    repo.mkdir(parents=True)
    (repo / "info.json").write_text(json.dumps({
        "version": "1.0.0",
        "operations": [{"operation": op, "title": op} for op in ops],
    }))
    if fixtures is not None:
        init = repo / "mocks" / "__init__.py"
        init.parent.mkdir()
        entries = ",\n    ".join(f'"{op}": "acme/{op}.json"' for op in fixtures)
        init.write_text(
            "from __future__ import annotations\n\n"
            "from pathlib import Path\n"
            "from typing import Any\n\n"
            f"MOCK_FIXTURES: dict[str, str] = {{\n    {entries},\n}}\n"
        )
        sub = repo / "mocks" / "acme"
        sub.mkdir()
        for op in fixtures:
            (sub / f"{op}.json").write_text("{}\n")
        (repo / "mocks" / "errors").mkdir()
        (repo / "mocks" / "errors" / "op_one-401.json").write_text("{}\n")
    return repo


def test_registry_parses_annotated_dict(tmp_path):
    repo = _make_repo(tmp_path)
    reg = _audit_mock_registry(repo)
    assert reg == {"op_one": "acme/op_one.json"}


def test_full_repo_has_no_gap_lines(tmp_path):
    repo = _make_repo(tmp_path, fixtures=("op_one", "op_two"))
    (repo / "tests").mkdir()
    t = repo / "tests" / "test_ops.py"
    t.write_text("from mocks import MOCK_FIXTURES\n")
    (repo / "models.py").write_text("from pydantic import BaseModel\n")
    (repo / "playbooks").mkdir()
    (repo / "playbooks" / "ingestion_spec.py").write_text("")
    (repo / "docs").mkdir()
    (repo / "docs" / "field-mapping.md").write_text("# mapping\n")
    (repo / "docs" / "img").mkdir()
    (repo / "docs" / "img" / "run.png").write_bytes(b"\x89PNG\r\n")
    (repo / "icon.png").write_bytes(b"\x89PNG\r\n")  # icons do not count
    rep = _audit_repo(repo)
    assert rep["ops"] == 2 and rep["mocks"]["success_fixtures"] == 2
    assert rep["mocks"]["missing_success"] == [] and rep["mocks"]["error_fixtures"] == 1
    assert rep["tests"]["use_mocks"] and rep["pydantic"]["files"] == ["models.py"]
    assert rep["ingestion"] == "present" and rep["docs"]["field_mapping"]
    assert rep["screenshots"] == 1  # icon.png excluded
    assert _audit_lines(rep) == [_audit_lines(rep)[0]]  # only the summary line


def test_fixtures_live_pattern_computes_missing_ops(tmp_path):
    repo = _make_repo(tmp_path, name="dfo-conn", ops=("op_one", "op_two", "op_three"), fixtures=None)
    live = repo / "fixtures" / "live"
    live.mkdir(parents=True)
    (live / "op_one.json").write_text("{}\n")
    (live / "op_two.json").write_text("{}\n")
    errs = live / "errors"
    errs.mkdir()
    (errs / "op_one.401.json").write_text("{}\n")
    # the synthetic overlay: an op a live system cannot produce, with its reason registry
    syn = repo / "fixtures" / "synthetic"
    syn.mkdir()
    (syn / "op_three.json").write_text("{}\n")
    (syn / "registry.py").write_text('SYNTHETIC_OPS = {"op_three": "cannot capture live"}\n')
    rep = _audit_repo(repo)
    assert rep["mocks"]["pattern"] == "fixtures-live"
    assert rep["mocks"]["missing_success"] == []  # op_three is covered by the synthetic overlay
    assert rep["mocks"]["success_fixtures"] == 3
    assert rep["mocks"]["error_fixtures"] == 1
    assert rep["mocks"]["coverage_gate"] is False
    lines = _audit_lines(rep)
    assert "cov=NO" in lines[0]
    assert any("no tests/test_operation_coverage.py" in line for line in lines)


def test_server_pattern_counts_mock_files_and_conftest(tmp_path):
    repo = _make_repo(tmp_path, name="feed-conn", ops=("op_one", "op_two"), fixtures=None)
    live = repo / "mocks" / "live"
    live.mkdir(parents=True)
    (live / "op_one.json").write_text("{}\n")
    (live / "op_two.json").write_text("{}\n")
    (live / "op_one_error_400.json").write_text("{}\n")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "conftest.py").write_text("FEED_DIR = 'mocks/live'\n")
    rep = _audit_repo(repo)
    assert rep["mocks"]["pattern"] == "server"
    assert rep["mocks"]["success_fixtures"] == 3
    assert rep["mocks"]["error_fixtures"] == 1  # named into the successes, not errors/
    assert rep["mocks"]["missing_success"] == []  # not enumerable for the server pattern
    assert rep["tests"]["use_mocks"]
    assert "(ok)" in _audit_lines(rep)[0]


def test_generated_ingestion_detected_from_compiled_json(tmp_path):
    repo = _make_repo(tmp_path, name="feed-conn", ops=("op_one",), fixtures=None)
    (repo / "playbooks").mkdir()
    (repo / "playbooks" / "playbooks.json").write_text(
        json.dumps({"data": [{"steps": [{"collection": "/api/ingest-feeds/allow_list_entry"}]}]})
    )
    rep = _audit_repo(repo)
    assert rep["ingestion"] == "present"


def test_icon_variants_do_not_count_as_screenshots(tmp_path):
    repo = _make_repo(tmp_path, name="feed-conn", ops=("op_one",), fixtures=None)
    icons = repo / "reference" / "images"
    icons.mkdir(parents=True)
    (icons / "feed_80x80.png").write_bytes(b"\x89PNG\r\n")
    (icons / "feed_32x32.png").write_bytes(b"\x89PNG\r\n")
    rep = _audit_repo(repo)
    assert rep["screenshots"] == 0


def test_server_pattern_unwired_is_flagged(tmp_path):
    repo = _make_repo(tmp_path, name="feed-conn", ops=("op_one",), fixtures=None)
    (repo / "mocks").mkdir()
    (repo / "mocks" / "op_one.json").write_text("{}\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text("def test_x():\n    pass\n")
    rep = _audit_repo(repo)
    assert rep["mocks"]["pattern"] == "server" and not rep["tests"]["use_mocks"]
    lines = _audit_lines(rep)
    assert "(unwired)" in lines[0]
    assert any("no test/conftest references them" in line for line in lines)


def test_bare_repo_lists_every_gap(tmp_path):
    repo = _make_repo(tmp_path, fixtures=None)
    rep = _audit_repo(repo)
    lines = _audit_lines(rep)
    assert any("missing success fixtures: op_one, op_two" in line for line in lines)
    assert any("no pydantic response models" in line for line in lines)
    assert any("no ingestion spec" in line for line in lines)
    assert any("no field-mapping doc" in line for line in lines)
    assert any("no screenshots" in line for line in lines)
    assert rep["mocks"]["registry"] is False and rep["mocks"]["error_fixtures"] == 0


def test_unknown_op_fixture_is_flagged(tmp_path):
    repo = _make_repo(tmp_path, ops=("op_one",), fixtures=("op_one", "op_three"))
    rep = _audit_repo(repo)
    assert rep["mocks"]["not_an_op"] == ["op_three"]
    assert any("fixtures for unknown ops: op_three" in line for line in _audit_lines(rep))


def test_cmd_scans_a_root_and_emits_json(tmp_path, capsys):
    _make_repo(tmp_path / "fleet", name="a")
    _make_repo(tmp_path / "fleet", name="b", fixtures=None)
    import argparse

    args = argparse.Namespace(repos=[], root=str(tmp_path / "fleet"), json=True)
    rc = cmd_connector_audit(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["repo"] for r in out] == ["a", "b"]
    assert "error" not in out[0] and out[0]["mocks"]["missing_success"] == ["op_two"]
    assert "error" not in out[1] and out[1]["mocks"]["registry"] is False

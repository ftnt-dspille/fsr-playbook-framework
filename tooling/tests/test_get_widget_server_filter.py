"""get_widget looks a widget up by exact name with a server-side ``name`` filter.

The full widget list is slow on a busy box and was downloaded on every lookup. The
exact-name read is the first request; only a miss falls back to the full list for
the case-insensitive match. Each test asserts which requests went out, not just the
answer.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / "fsr_read_mcp.py"


@pytest.fixture()
def read_mcp(monkeypatch):
    class Widget:
        def __init__(self, row):
            self._row = row

        def to_dict(self):
            return dict(self._row)

    rows = [
        {"uuid": "w-1", "name": "taskManagement", "version": "1.0.0"},
        {"uuid": "w-2", "name": "taskManagementPro", "version": "1.0.0"},
    ]
    calls: list[dict] = []

    class Widgets:
        def list(self, *, name=None, installed=None):
            calls.append({"name": name})
            members = rows if name is None else [r for r in rows if name in r["name"]]
            return [Widget(r) for r in members]

    class Client:
        widgets = Widgets()

    env = types.ModuleType("probes._env")
    env.get_config = lambda: types.SimpleNamespace(is_live=lambda: True)
    env.get_client = lambda: Client()
    probes = types.ModuleType("probes")
    probes._env = env
    monkeypatch.setitem(sys.modules, "probes", probes)
    monkeypatch.setitem(sys.modules, "probes._env", env)

    spec = importlib.util.spec_from_file_location("fsr_read_mcp_under_test", _MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._calls = calls
    return mod


def test_exact_name_is_a_server_side_filter(read_mcp):
    out = read_mcp.get_widget("taskManagement")
    assert out["uuid"] == "w-1"
    # One request, filtered by the exact name: no full-list download.
    assert read_mcp._calls == [{"name": "taskManagement"}]


def test_miss_falls_back_to_full_list_for_case_insensitive_match(read_mcp):
    out = read_mcp.get_widget("TASKMANAGEMENT")
    assert out["uuid"] == "w-1"
    # The exact filter found nothing (name differs in case), then the full list was read.
    assert read_mcp._calls == [{"name": "TASKMANAGEMENT"}, {"name": None}]


def test_unknown_widget_reports_not_found(read_mcp):
    out = read_mcp.get_widget("nope")
    assert "not found" in out["error"]

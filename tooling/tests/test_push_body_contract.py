"""The push body contract and the multi-collection split.

The bulkupsert route walks a LIST of collections and each item must carry
the __unique hint, or the per-item upsert takes the create path on rows
that already exist and dies on the uuid unique constraint. A compiled
export can also hold several collections; push used to read only data[0]
and silently drop the rest.
"""
from __future__ import annotations

import argparse
import json

from tooling.cli import (
    _bulkupsert_body,
    _push_collections_individually,
    _split_compiled_envelope,
)


def test_bulkupsert_body_is_list_wrapped_with_unique_hint():
    coll = {
        "uuid": "u1",
        "name": "n",
        "workflows": [
            {"uuid": "w1", "groups": [{"uuid": "g1", "name": "Note"}, {"name": "Noteless"}], "routes": []},
        ],
    }
    body = _bulkupsert_body(coll)
    assert isinstance(body, list) and len(body) == 1
    assert body[0]["__unique"] == ["uuid"]
    assert body[0]["uuid"] == "u1"
    assert body[0]["workflows"][0]["groups"][0].get("uuid") is None  # group uuids collide on re-push
    assert body[0]["workflows"][0]["groups"][1] == {"name": "Noteless"}
    assert coll["workflows"][0]["groups"][0]["uuid"] == "g1"  # the caller's entity is not mutated


def test_split_returns_slices_only_for_multi_collection_exports():
    multi = {"type": "workflow_collections", "data": [{"name": "a"}, {"name": "b"}]}
    assert [c["name"] for c in _split_compiled_envelope(json.dumps(multi))] == ["a", "b"]
    single = {"type": "workflow_collections", "data": [{"name": "a"}]}
    assert _split_compiled_envelope(json.dumps(single)) is None
    assert _split_compiled_envelope("name: x") is None  # authored YAML
    assert _split_compiled_envelope("{ not json") is None
    other = {"type": "something_else", "data": [{"name": "a"}, {"name": "b"}]}
    assert _split_compiled_envelope(json.dumps(other)) is None


def test_each_collection_is_pushed_through_the_full_path(monkeypatch, tmp_path):
    seen: list[tuple[str, bool]] = []
    envelopes: list[dict] = []

    def fake_cmd_push(ns):
        with open(ns.input) as fh:
            envelopes.append(json.load(fh))
        seen.append((ns.input, getattr(ns, "_single_collection", False), ns.instance))
        return 0 if len(seen) == 1 else 3

    monkeypatch.setattr("tooling.cli.cmd_push", fake_cmd_push)
    args = argparse.Namespace(input="original.json", mode="safe", instance="159")

    collections = [{"name": "one", "uuid": "u1"}, {"name": "two", "uuid": "u2"}]
    rc = _push_collections_individually(args, collections)

    assert rc == 3  # the failing collection's exit code
    assert len(seen) == 2  # the failure stops the run
    assert all(single for _, single, _ in seen)
    assert all(alias is None for _, _, alias in seen)  # child rides the parent's client
    for envelope in envelopes:
        assert envelope["type"] == "workflow_collections"
        assert len(envelope["data"]) == 1
    import os

    assert not any(os.path.exists(path) for path, _, _ in seen)  # temp files cleaned


def test_first_collection_failure_leaves_the_rest_unpushed(monkeypatch):
    seen: list[str] = []

    def fake_cmd_push(ns):
        with open(ns.input) as fh:
            seen.append(json.load(fh)["data"][0]["name"])
        return 1

    monkeypatch.setattr("tooling.cli.cmd_push", fake_cmd_push)
    args = argparse.Namespace(input="original.json", mode="safe")
    collections = [{"name": "one"}, {"name": "two"}, {"name": "three"}]
    assert _push_collections_individually(args, collections) == 1
    assert seen == ["one"]

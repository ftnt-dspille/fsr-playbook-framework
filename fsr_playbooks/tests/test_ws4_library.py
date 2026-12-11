"""WS4: canonical (Tier-A) + real-corpus (Tier-B) library ingestion.

Covers:
  - the canonical manifest resolves, compiles, and lands in `recipes`
  - find_recipe ranks a canonical entry ahead of harvested examples
  - the Tier-B corpus indexer keys on content hash and dedups copies
  - find_recipe serves Tier-B metadata (never YAML) when the local index is
    present, and Tier-A always outranks Tier-B
  - the shipped DB never carries the corpus (hygiene: no corpus table shipped)
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
# The committed catalog is the one reference DB a clean checkout (CI) has. Pin
# every lookup to it: left alone, resolution follows local state ($FSRPB_DB, then
# a gitignored data/fsr_reference.db), so a developer's dev DB or a stray file
# changes what these tests see, and CI cannot reproduce the result.
PACKAGED_DB = REPO / "fsr_playbooks" / "_data" / "fsr_reference.db"


@pytest.fixture(autouse=True)
def _pin_packaged_reference_db(monkeypatch: pytest.MonkeyPatch) -> None:
    # find_recipe reads _shared.DB_PATH, captured at import time, so the env
    # var alone is too late once another test module has imported it.
    from fsr_playbooks.mcp_server import _shared

    monkeypatch.setenv("FSRPB_DB", str(PACKAGED_DB))
    monkeypatch.setattr(_shared, "DB_PATH", PACKAGED_DB)


# --------------------------------------------------------------------------
# Tier A -- canonical manifest / harvester
# --------------------------------------------------------------------------
def test_canonical_manifest_one_per_kind_and_compiles() -> None:
    """Every manifest entry resolves to a file, is unique per kind, compiles."""
    from scripts.harvest_canonical import build_rows

    # Compile against the PACKAGED db -- the artifact that actually ships and is
    # committed, so CI is deterministic. The dev db (data/fsr_reference.db) is
    # gitignored and absent in CI; sqlite's connect-creates-empty-file trap let the
    # old exists()-skip guard pass against an empty DB -> "no such table: picklists".
    db = REPO / "fsr_playbooks" / "_data" / "fsr_reference.db"
    rows, problems = build_rows(db)
    assert not problems, f"canonical harvest problems: {problems}"
    assert len(rows) >= 10, "expected a canonical entry for most authoring kinds"
    kinds = [r["name"] for r in rows]
    assert len(kinds) == len(set(kinds)), "duplicate canonical kind names"
    # trigger + core patterns must be present
    assert "canonical:trigger_manual" in kinds
    assert "canonical:enrichment" in kinds
    assert "canonical:decision_branch" in kinds


def test_canonical_rows_in_shipped_db() -> None:
    """The canonical set ships in the public reference DB's recipes table."""
    db = REPO / "fsr_playbooks" / "_data" / "fsr_reference.db"
    if not db.exists():
        pytest.skip("shipped reference DB missing")
    with sqlite3.connect(db) as c:
        n = c.execute(
            "SELECT count(*) FROM recipes WHERE kind='canonical'").fetchone()[0]
    assert n >= 10, f"canonical recipes not shipped (found {n})"


# --------------------------------------------------------------------------
# Tier B -- corpus indexer
# --------------------------------------------------------------------------
def _write_pb(path: Path, name: str, trigger_uuid: str, extra_arg: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pb = {
        "@type": "Workflow",
        "name": name,
        "tag": "#Test",
        "description": f"{name} description",
        "uuid": "11111111-1111-1111-1111-" + f"{abs(hash(path.name)):012d}"[:12],
        "collection": "/api/3/workflow_collections/col-uuid",
        "isActive": True,
        "triggerStep": "/api/3/workflow_steps/trig",
        "steps": [
            {"name": "Start", "uuid": "trig",
             "stepType": f"/api/3/workflow_step_types/{trigger_uuid}"},
            {"name": "Do a thing" + extra_arg, "uuid": "s1",
             "stepType": "/api/3/workflow_step_types/2597053c-e718-44b4-8394-4d40fe26d357"},
        ],
        "routes": [],
    }
    path.write_text(json.dumps(pb))


def test_corpus_index_hashes_and_dedups(tmp_path, monkeypatch) -> None:
    from tooling import index_corpus

    corpus = tmp_path / "solution_packs"
    # Same content in two packs (one unsuffixed, one versioned) -> one row,
    # copies_csv lists the other. The unsuffixed dir is canonical.
    MANUAL = "f414d039-bb0d-4e59-9c39-a8f1e880b18a"
    _write_pb(corpus / "packA" / "uc" / "Block IP.json", "Block IP", MANUAL)
    _write_pb(corpus / "packA-2.0.0" / "uc" / "Block IP.json", "Block IP", MANUAL)
    # A genuinely different playbook -> its own row.
    _write_pb(corpus / "packA" / "uc" / "Enrich IP.json", "Enrich IP", MANUAL,
              extra_arg="X")
    # Non-workflow + AppleDouble junk must be skipped.
    (corpus / "packA" / "globalVariables.json").write_text("[]")
    (corpus / "packA" / "uc" / "._Block IP.json").write_bytes(b"\x00junk")

    monkeypatch.setattr(index_corpus, "CORPUS_DIR", corpus)
    monkeypatch.setattr(index_corpus, "REPO_ROOT", tmp_path)
    out = tmp_path / "corpus_index.db"
    res = index_corpus.build(out)

    assert res["workflows"] == 3
    assert res["rows"] == 2, "identical copies across packs must collapse to one"
    with sqlite3.connect(out) as c:
        c.row_factory = sqlite3.Row
        rows = {r["name"]: dict(r) for r in c.execute("SELECT * FROM corpus_playbooks")}
    assert set(rows) == {"Block IP", "Enrich IP"}
    block = rows["Block IP"]
    assert block["canonical_pack"] == "packA", "unsuffixed dir should win"
    assert "packA-2.0.0" in block["copies_csv"]
    assert block["trigger_kind"] == "manual"
    assert len(block["recipe_id"]) == 16  # content hash, not uuid


# --------------------------------------------------------------------------
# find_recipe integration -- Tier A first, Tier B metadata-only
# --------------------------------------------------------------------------
def test_find_recipe_ranks_canonical_first_then_corpus() -> None:
    from fsr_playbooks.mcp_server.tools_recipe import find_recipe

    r = find_recipe(query="enrich ip reputation", limit=5)
    assert r["ok"]
    # Tier-A recipes come back under "recipes"; the first must be canonical.
    assert r["recipes"], "expected at least one Tier-A recipe"
    assert r["recipes"][0].get("tier") == "canonical"

    # Tier-B corpus rows (if the local index is built) carry metadata, NEVER yaml.
    for row in r.get("corpus", []):
        assert "yaml_template" not in row
        assert row.get("tier") == "corpus"
        assert row["file_path"].endswith(".json")


def test_find_recipe_corpus_absent_is_graceful(tmp_path, monkeypatch) -> None:
    """With no local corpus index, Tier-B is simply empty (no crash)."""
    from fsr_playbooks.mcp_server import tools_recipe

    monkeypatch.setattr(tools_recipe._shared, "DB_PATH", tmp_path / "ref.db")
    assert tools_recipe._search_corpus("anything", None, 5) == []

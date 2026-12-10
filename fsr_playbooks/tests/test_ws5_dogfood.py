"""WS5: flagship dogfood playbooks are registered, ship, and are discoverable.

The three composite playbooks authored in WS5 (phishing triage, IOC
containment, multi-source enrichment fan-in) must:
  - resolve + compile cleanly through the canonical harvester,
  - land in the shipped reference DB's recipes table, and
  - surface from find_recipe for a natural-language query.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

FLAGSHIP = {
    "canonical:phishing_triage": "phishing_email_triage.yaml",
    "canonical:containment": "ioc_enrichment_containment.yaml",
    "canonical:enrichment_fanin": "alert_enrichment_fanin.yaml",
}


def test_flagship_files_exist_and_compile() -> None:
    """Each flagship YAML is present and compiles through the harvester."""
    from scripts.harvest_canonical import build_rows

    # Compile against the PACKAGED db -- the artifact that actually ships and is
    # committed, so CI is deterministic. The dev db (data/fsr_reference.db) is
    # gitignored and absent in CI; sqlite's connect-creates-empty-file trap let the
    # old exists()-skip guard pass against an empty DB -> "no such table: picklists".
    db = REPO / "fsr_playbooks" / "_data" / "fsr_reference.db"
    for fname in FLAGSHIP.values():
        assert (REPO / "examples" / fname).exists(), f"missing example {fname}"
    rows, problems = build_rows(db)
    assert not problems, f"canonical harvest problems: {problems}"
    by_name = {r["name"]: r for r in rows}
    for name, fname in FLAGSHIP.items():
        assert name in by_name, f"{name} not harvested"
        assert by_name[name]["source_playbook"] == fname


def test_flagship_rows_shipped() -> None:
    """The flagship canonical rows ship in the public reference DB."""
    db = REPO / "fsr_playbooks" / "_data" / "fsr_reference.db"
    if not db.exists():
        pytest.skip("shipped reference DB missing")
    with sqlite3.connect(db) as c:
        names = {
            r[0]
            for r in c.execute(
                "SELECT name FROM recipes WHERE kind='canonical'"
            ).fetchall()
        }
    for name in FLAGSHIP:
        assert name in names, f"{name} not shipped"


def test_flagship_discoverable_via_find_recipe() -> None:
    """A natural-language query surfaces each flagship as a canonical hit."""
    from fsr_playbooks.mcp_server.tools_recipe import find_recipe

    queries = {
        "canonical:phishing_triage": "phishing email triage disposition",
        "canonical:containment": "block malicious ip containment",
        "canonical:enrichment_fanin": "blend reputation from multiple sources",
    }
    for expected, query in queries.items():
        res = find_recipe(query)
        names = [r.get("name") for r in res.get("recipes", [])]
        assert expected in names, f"{query!r} did not surface {expected}: {names}"

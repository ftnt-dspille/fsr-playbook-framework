"""WS2a ship-set hygiene gate for the reference DB that ships in the PUBLIC
GitHub repo / PyPI wheel (fsr_playbooks/_data/fsr_reference.db).

The DB is assembled by warming against live lab boxes, then published. This gate
is the regression guard that the published artifact carries only version-generic
reference data -- never a box-capture table's rows, and never balloons past a
sane size.

Lab-provenance (IP / hostname / account) leaks are covered separately and more
thoroughly by fsr_playbooks/tests/test_no_infra_leaks_in_shipped_data.py, which
runs the infra-leak guard's raw-byte scanner over the same DB (catching strings
in free pages too). This file deliberately does not duplicate that -- it owns
the two checks that scanner cannot make: which tables shipped with rows, and how
big the artifact is.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DB = REPO / "fsr_playbooks" / "_data" / "fsr_reference.db"

# Box-capture tables: populated only while warming against a live box. They must
# ship empty -- their contents are box-specific and often sensitive.
NEVER_SHIP_TABLES = (
    "connector_configs", "connector_health", "playbooks_seen", "playbook_steps",
    "_probe_runs", "warmup_runs", "param_type_probes", "verifications",
    "teams", "tags",
    "solution_packs", "solution_pack_connectors", "solution_pack_deps",
)

MAX_DB_BYTES = 5 * 1024 * 1024  # ship budget: < 5 MB


@pytest.fixture(scope="module")
def conn():
    if not DB.exists():
        pytest.skip(f"reference DB missing: {DB}")
    c = sqlite3.connect(DB)
    yield c
    c.close()


def test_never_ship_tables_are_empty(conn):
    have = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    offenders = {}
    for t in NEVER_SHIP_TABLES:
        if t in have:
            n = conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            if n:
                offenders[t] = n
    assert not offenders, (
        f"box-capture tables shipped with rows (scrub before commit): {offenders}"
    )


def test_db_under_ship_budget():
    if not DB.exists():
        pytest.skip(f"reference DB missing: {DB}")
    size = DB.stat().st_size
    assert size < MAX_DB_BYTES, (
        f"reference DB is {size / 1024 / 1024:.1f} MB, over the "
        f"{MAX_DB_BYTES / 1024 / 1024:.0f} MB ship budget"
    )

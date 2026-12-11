#!/usr/bin/env python3
"""Harvest the Tier-A canonical playbook library into the recipes table.

WS4 Tier A: one vetted, box-free example per authoring *kind* (see
``data/canonical_recipes.yaml``). Unlike ``harvest_examples.py`` -- which bulk
-harvests every YAML a manifest globs and tags them ``kind='example'`` -- this
script inserts a small, curated set as ``kind='canonical'`` with a hand-written
``when_to_use``/``demonstrates`` so ``find_recipe`` can rank them ahead of the
real-corpus (Tier-B) matches.

These files SHIP in the public reference DB, so each is compiled first to prove
it is still valid and screened for credentials/real infrastructure (reusing the
``harvest_examples`` guards). Nothing box-specific belongs here.

Usage::

    python scripts/harvest_canonical.py                 # dev + packaged DB
    python scripts/harvest_canonical.py --db some.db     # one DB
    python scripts/harvest_canonical.py --dry-run
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import yaml

from scripts.harvest_examples import _compile_yaml, _has_credentials_or_ips

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = REPO_ROOT / "data" / "canonical_recipes.yaml"
EXAMPLES = REPO_ROOT / "examples"
DEV_DB = REPO_ROOT / "data" / "fsr_reference.db"
PACKAGED_DB = REPO_ROOT / "fsr_playbooks" / "_data" / "fsr_reference.db"

YAML_CAP = 8000  # a canonical file is small; cap generously but bound it


def _one_line(text: str) -> str:
    return " ".join((text or "").split())


def _load_manifest() -> list[dict]:
    data = yaml.safe_load(MANIFEST.read_text(encoding="utf-8")) or {}
    recipes = data.get("recipes") or []
    if not recipes:
        sys.exit(f"no recipes in {MANIFEST}")
    return recipes


def build_rows(db_for_compile: Path) -> tuple[list[dict], list[str]]:
    """Return (rows, problems). Each row is ready for INSERT."""
    rows: list[dict] = []
    problems: list[str] = []
    seen_kinds: set[str] = set()

    for entry in _load_manifest():
        fname = entry.get("file")
        kind = entry.get("kind")
        if not fname or not kind:
            problems.append(f"entry missing file/kind: {entry!r}")
            continue
        if kind in seen_kinds:
            problems.append(f"duplicate kind {kind!r} ({fname}) -- keep one per kind")
            continue
        path = EXAMPLES / fname
        if not path.exists():
            problems.append(f"{fname}: not found under examples/")
            continue

        text = path.read_text(encoding="utf-8")
        if _has_credentials_or_ips(text):
            problems.append(f"{fname}: credentials/real-infrastructure -- refused")
            continue

        ok, result = _compile_yaml(text, db_for_compile)
        if not ok:
            problems.append(f"{fname}: compile failed: {str(result)[:120]}")
            continue

        when = _one_line(entry.get("when_to_use", ""))
        demo = _one_line(entry.get("demonstrates", ""))
        when_to_use = when
        if demo:
            when_to_use = f"{when} Demonstrates: {demo}" if when else f"Demonstrates: {demo}"

        rows.append({
            "name": f"canonical:{kind}",
            "kind": "canonical",
            "when_to_use": when_to_use[:800],
            "yaml_template": text[:YAML_CAP],
            "source_playbook": fname,
        })
        seen_kinds.add(kind)

    return rows, problems


def _insert(db_path: Path, rows: list[dict]) -> int:
    with sqlite3.connect(str(db_path)) as conn:
        # Clear any stale canonical rows so renames/removals don't linger.
        conn.execute("DELETE FROM recipes WHERE kind = 'canonical'")
        for r in rows:
            conn.execute(
                """INSERT OR REPLACE INTO recipes
                   (name, kind, when_to_use, yaml_template, source_playbook)
                   VALUES (?,?,?,?,?)""",
                (r["name"], r["kind"], r["when_to_use"],
                 r["yaml_template"], r["source_playbook"]),
            )
        conn.commit()
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", type=Path, action="append", dest="dbs",
                    help="DB to update (repeatable; default dev + packaged)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    dbs = args.dbs or [DEV_DB, PACKAGED_DB]
    compile_db = next((d for d in dbs if d.exists()), DEV_DB)

    rows, problems = build_rows(compile_db)
    print(f"Canonical recipes resolved: {len(rows)}")
    for r in rows:
        print(f"  {r['name']:<34} <- {r['source_playbook']}")
    if problems:
        print("\nProblems:")
        for p in problems:
            print(f"  ! {p}")
        # A canonical file that no longer compiles is a hard failure: it would
        # ship a broken recipe. Refuse rather than silently drop coverage.
        return 1

    if args.dry_run:
        print(f"\nDry run: would write {len(rows)} rows to {len(dbs)} DB(s)")
        return 0

    for db in dbs:
        if not db.exists():
            print(f"  skip (missing): {db}")
            continue
        n = _insert(db, rows)
        print(f"  wrote {n} canonical rows -> {db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

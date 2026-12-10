#!/usr/bin/env python3
"""Index the solution-pack corpus into a LOCAL-only metadata catalog (WS4 Tier B).

The ~1,867 pack JSONs under ``data/solution_packs/`` are real, vendor-shipped
playbooks worth searching -- but they must NEVER ship in the public reference DB
(too big, and out of scope for the slim catalog). So this indexer writes a
SEPARATE sqlite file, ``data/corpus_index.db``, which is gitignored. It stores
*metadata only* -- no YAML/JSON blobs. ``find_recipe`` reads the on-disk JSON at
``file_path`` on demand when the agent asks for one specific playbook.

What it does, matching docs/plans/CORPUS_ANALYSIS.md:
  - walk ``data/solution_packs/**/*.json``; skip ``._`` AppleDouble + ``_zips/``
  - keep only real Workflow playbooks (``@type == "Workflow"``)
  - key each on a CONTENT HASH (not uuid; 231 uuids diverge across copies)
  - dedup: one canonical row per content hash, preferring the unsuffixed pack
    dir else the highest-version dir; the other copies go in ``copies_csv``
  - classify primary_kind / trigger_kind / connectors / hitl / conditional fields
  - one-line summary from name + description

Usage::

    python -m tooling.index_corpus                 # build data/corpus_index.db
    python -m tooling.index_corpus --stats          # build, then print a summary
    python -m tooling.index_corpus --out some.db
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CORPUS_DIR = REPO_ROOT / "data" / "solution_packs"
# Sibling of the reference DB, gitignored. Never the shipped _data DB.
DEFAULT_OUT = REPO_ROOT / "data" / "corpus_index.db"

# Trigger step-type UUIDs -> authoring kind. Stable FSR platform UUIDs;
# enumerated across the whole corpus (see CORPUS_ANALYSIS.md).
TRIGGER_UUID_KIND = {
    "f414d039-bb0d-4e59-9c39-a8f1e880b18a": "manual",       # cybersponse.action
    "ea155646-3821-4542-9702-b246da430a8d": "on_create",    # cybersponse.post_create
    "9300bf69-5063-486d-b3a6-47eb9da24872": "on_update",    # cybersponse.post_update
    "ef350fda-1771-477a-8f90-16f68cd7e5cb": "on_delete",    # cybersponse.post_delete
    "b348f017-9a94-471f-87f8-ce88b6a7ad62": "referenced",   # cybersponse.abstract_trigger
    "df26c7a2-4166-4ca5-91e5-548e24c01b5f": "api",          # cybersponse.api_call
}

# Step-type UUIDs that matter for classification (from the reference DB).
MANUAL_INPUT_UUIDS = {
    "fc04082a-d7dc-4299-96fb-6837b1baa0fe",  # ManualInput
    "a19333c2-c822-11ed-afa1-0242ac120002",  # ApprovalManualInput
    "6832e556-b9c7-497a-babe-feda3bd27dcg",  # Approval
    "dc61b68b-4967-4e82-b4ed-a1315aa81998",  # ManualDecision
}
DECISION_UUID = "12254cf5-5db7-4b1a-8cb1-3af081924b28"
REFERENCE_UUID = "74932bdc-b8b6-4d24-88c4-1a4dfbc524f3"   # WorkflowReference
# Connector-step type UUID (cybersponse connector action). Resolved from args.
CONNECTOR_HINT_KEYS = ("connector", "operation", "connectorVersion", "params")

SCHEMA = """
CREATE TABLE IF NOT EXISTS corpus_playbooks (
    recipe_id              TEXT PRIMARY KEY,   -- content hash (sha256, 16 hex)
    name                   TEXT NOT NULL,
    canonical_pack         TEXT,
    copies_csv             TEXT,               -- other pack dirs sharing this hash
    collection             TEXT,
    file_path              TEXT NOT NULL,      -- repo-relative, read on demand
    primary_kind           TEXT,
    flags                  TEXT,
    trigger_kind           TEXT,
    connectors_csv         TEXT,
    step_count             INTEGER,
    has_hitl               INTEGER,
    has_conditional_fields INTEGER,
    is_active              INTEGER,
    one_line_summary       TEXT,
    tag                    TEXT
);
CREATE INDEX IF NOT EXISTS ix_corpus_kind ON corpus_playbooks(primary_kind);
CREATE INDEX IF NOT EXISTS ix_corpus_trigger ON corpus_playbooks(trigger_kind);
"""

_VER_RE = re.compile(r"-(\d+(?:\.\d+)*)$")


def _iter_json(root: Path):
    for p in root.rglob("*.json"):
        if p.name.startswith("._"):
            continue
        if "_zips" in p.parts:
            continue
        if p.name in ("_catalog.json", "globalVariables.json", "tags.json"):
            continue
        yield p


def _content_hash(pb: dict) -> str:
    """Hash the playbook's *content*, independent of uuid/collection IRIs.

    Keys that differ between identical copies (uuid, collection, owners,
    timestamps) are dropped so cross-pack duplicates collapse to one hash.
    """
    norm = {
        "name": pb.get("name"),
        "tag": pb.get("tag"),
        "description": pb.get("description"),
        "triggerLimit": pb.get("triggerLimit"),
        "steps": _norm_steps(pb.get("steps") or []),
        "routes": _norm_routes(pb.get("routes") or []),
    }
    blob = json.dumps(norm, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _norm_steps(steps: list) -> list:
    out = []
    for s in steps:
        if not isinstance(s, dict):
            continue
        out.append({
            "name": s.get("name"),
            "stepType": _uuid_of(s.get("stepType")),
            "arguments": s.get("arguments"),
            "group": s.get("group"),
        })
    return sorted(out, key=lambda x: (x.get("name") or ""))


def _norm_routes(routes: list) -> list:
    out = []
    for r in routes:
        if isinstance(r, dict):
            out.append({"label": r.get("label"), "isExecuted": r.get("isExecuted")})
    return out


def _uuid_of(ref: object) -> str | None:
    if isinstance(ref, str):
        return ref.rsplit("/", 1)[-1] if "/" in ref else ref
    if isinstance(ref, dict):
        u = ref.get("uuid")
        if u:
            return str(u)
        at = ref.get("@id")
        if isinstance(at, str):
            return at.rsplit("/", 1)[-1]
    return None


def _pack_dir(path: Path) -> str:
    """Top-level pack directory under solution_packs (e.g. 'sOARFramework-3.4.0')."""
    rel = path.relative_to(CORPUS_DIR)
    return rel.parts[0] if rel.parts else ""


def _pack_rank(pack: str) -> tuple[int, tuple[int, ...]]:
    """Dedup preference: unsuffixed dir wins; else highest version.

    Returns a sort key; LARGER is preferred (we pick max()).
    """
    m = _VER_RE.search(pack)
    if not m:
        return (1, ())  # unsuffixed -> most preferred
    ver = tuple(int(x) for x in m.group(1).split("."))
    return (0, ver)


def _trigger_kind(pb: dict) -> str:
    steps = pb.get("steps") or []
    ts = pb.get("triggerStep")
    tsid = ts.rsplit("/", 1)[-1] if isinstance(ts, str) else None
    for s in steps:
        if isinstance(s, dict) and s.get("uuid") == tsid:
            u = _uuid_of(s.get("stepType"))
            return TRIGGER_UUID_KIND.get(u or "", "unknown")
    # Fallback: any step whose type is a known trigger uuid.
    for s in steps:
        if isinstance(s, dict):
            u = _uuid_of(s.get("stepType"))
            if u in TRIGGER_UUID_KIND:
                return TRIGGER_UUID_KIND[u]
    return "unknown"


def _classify(pb: dict) -> dict:
    steps = pb.get("steps") or []
    type_uuids = [_uuid_of(s.get("stepType")) for s in steps if isinstance(s, dict)]
    has_hitl = any(u in MANUAL_INPUT_UUIDS for u in type_uuids)
    has_decision = DECISION_UUID in type_uuids
    has_ref = REFERENCE_UUID in type_uuids

    connectors = _connectors(steps)
    name = (pb.get("name") or "").lower()
    tag = (pb.get("tag") or "").lower()
    txt = f"{name} {tag}"

    # conditional fields: a manual_input/trigger step carrying a visibilityQuery
    has_conditional = _has_conditional_fields(steps)

    trigger = _trigger_kind(pb)

    # primary_kind: cheap heuristic over name/tag/steps, preferring the most
    # specific signal. Mirrors the CORPUS_ANALYSIS taxonomy.
    def hit(*words: str) -> bool:
        return any(w in txt for w in words)

    if has_hitl and hit("approv"):
        kind = "hitl_approval"
    elif has_hitl:
        kind = "manual_input"
    elif hit("block", "quarantine", "isolate", "disable", "contain"):
        kind = "containment"
    elif hit("ingest", "fetch", "pull", "feed"):
        kind = "ingestion"
    elif hit("enrich", "reputation", "lookup", "investigate"):
        kind = "enrichment"
    elif hit("notify", "send email", "send message", "email", "teams", "slack"):
        kind = "notification"
    elif hit("escalate", "create incident", "create case", "ticket"):
        kind = "case_create"
    elif hit("hunt", "log search", "siem", "query"):
        kind = "siem_hunt"
    elif hit("fmg", "fortimanager", "ztp", "device group"):
        kind = "fortimanager_config"
    elif has_ref:
        kind = "orchestration"
    elif has_decision:
        kind = "decision_branch"
    else:
        kind = "general"

    flags = []
    if has_decision:
        flags.append("decision")
    if has_ref:
        flags.append("child_call")
    if pb.get("isActive") is False:
        flags.append("inactive")
    if (pb.get("tag") or "").startswith("#system") or "#system" in tag:
        flags.append("system")

    return {
        "primary_kind": kind,
        "trigger_kind": trigger,
        "connectors_csv": ",".join(connectors),
        "step_count": len(steps),
        "has_hitl": int(has_hitl),
        "has_conditional_fields": int(has_conditional),
        "flags": ",".join(flags),
    }


def _connectors(steps: list) -> list[str]:
    found: set[str] = set()
    for s in steps:
        if not isinstance(s, dict):
            continue
        args = s.get("arguments")
        if isinstance(args, dict):
            conn = args.get("connector") or args.get("name")
            op = args.get("operation")
            if conn and op and isinstance(conn, str):
                # only count real connector-call steps (connector + operation)
                found.add(conn.split("/")[0].strip())
    return sorted(c for c in found if c and len(c) < 60)


def _has_conditional_fields(steps: list) -> bool:
    for s in steps:
        if not isinstance(s, dict):
            continue
        args = s.get("arguments")
        if not isinstance(args, dict):
            continue
        # manual_input / trigger fields live under inputVariables / step; a
        # conditional field carries a visibilityQuery.
        if "visibilityQuery" in json.dumps(args):
            return True
    return False


def _summary(pb: dict) -> str:
    desc = (pb.get("description") or "").strip()
    name = (pb.get("name") or "").strip()
    if desc:
        one = " ".join(desc.split())
        return (one[:160]) if one else name
    return name[:160]


def build(out: Path) -> dict:
    if not CORPUS_DIR.exists():
        sys.exit(f"corpus not found: {CORPUS_DIR}\n"
                 f"populate it with: python -m tooling.harvest_solution_packs --from-repo")

    # Pass 1: read every workflow, hash it, bucket copies by hash.
    by_hash: dict[str, list[tuple[Path, dict]]] = defaultdict(list)
    n_files = n_wf = 0
    for p in _iter_json(CORPUS_DIR):
        n_files += 1
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict) or d.get("@type") != "Workflow":
            continue
        n_wf += 1
        by_hash[_content_hash(d)].append((p, d))

    # Pass 2: pick the canonical copy per hash, record the rest in copies_csv.
    rows: list[dict] = []
    for h, items in by_hash.items():
        items.sort(key=lambda it: _pack_rank(_pack_dir(it[0])), reverse=True)
        canon_path, pb = items[0]
        canon_pack = _pack_dir(canon_path)
        copies = sorted({_pack_dir(p) for p, _ in items[1:] if _pack_dir(p) != canon_pack})
        meta = _classify(pb)
        rows.append({
            "recipe_id": h,
            "name": pb.get("name") or canon_path.stem,
            "canonical_pack": canon_pack,
            "copies_csv": ",".join(copies),
            "collection": _uuid_of(pb.get("collection")) or "",
            "file_path": str(canon_path.relative_to(REPO_ROOT)),
            "is_active": int(pb.get("isActive") is not False),
            "one_line_summary": _summary(pb),
            "tag": pb.get("tag") or "",
            **meta,
        })

    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    with sqlite3.connect(str(out)) as conn:
        conn.executescript(SCHEMA)
        conn.executemany(
            """INSERT OR REPLACE INTO corpus_playbooks
               (recipe_id,name,canonical_pack,copies_csv,collection,file_path,
                primary_kind,flags,trigger_kind,connectors_csv,step_count,
                has_hitl,has_conditional_fields,is_active,one_line_summary,tag)
               VALUES (:recipe_id,:name,:canonical_pack,:copies_csv,:collection,
                :file_path,:primary_kind,:flags,:trigger_kind,:connectors_csv,
                :step_count,:has_hitl,:has_conditional_fields,:is_active,
                :one_line_summary,:tag)""",
            rows,
        )
        conn.commit()

    return {"files": n_files, "workflows": n_wf,
            "distinct": len(by_hash), "rows": len(rows), "out": str(out)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--stats", action="store_true")
    args = ap.parse_args()

    res = build(args.out)
    print(f"files walked:   {res['files']}")
    print(f"workflows:      {res['workflows']}")
    print(f"distinct hashes:{res['distinct']}")
    print(f"rows written:   {res['rows']} -> {res['out']}")

    if args.stats:
        with sqlite3.connect(str(args.out)) as conn:
            print("\nby primary_kind:")
            for k, c in conn.execute(
                "SELECT primary_kind,count(*) FROM corpus_playbooks "
                "GROUP BY primary_kind ORDER BY 2 DESC"):
                print(f"  {k:<20} {c}")
            print("\nby trigger_kind:")
            for k, c in conn.execute(
                "SELECT trigger_kind,count(*) FROM corpus_playbooks "
                "GROUP BY trigger_kind ORDER BY 2 DESC"):
                print(f"  {k:<20} {c}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

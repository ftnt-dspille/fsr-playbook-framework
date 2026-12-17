"""Compile-time rewrite of a find_record picklist filter from the item label to its IRI.

A picklist field holds the item's IRI (`/api/3/picklists/<uuid>`), not its
label. A find_record filter that compares the field with the label `High`
matches nothing, and the step says so only as `found=[0]`. Live on FortiSOAR
8.0.1 (probe H08): a `severity` filter with value `High` found 0 alerts, while
the same filter with the `High` item's IRI found records. The validator accepts the label on a find (its picklist check is
lenient there), so the wrong filter compiled clean.

With the box's own catalog, the label of a picklist field is rewritten to the
item's IRI and each rewrite is reported. Without the box's catalog the IRI
cannot be known for this box, so nothing is rewritten; a label that the
catalog knows is reported as a warning instead.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .. import module_schema
from .errors import CompileError, ErrorCode
from .ir import Collection


def _label_iris(conn: sqlite3.Connection, picklist: str) -> dict[str, str]:
    """Label -> item IRI for one picklist (items whose IRI the catalog knows)."""
    return {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT item_value, item_iri FROM picklists WHERE list_name=?", (picklist,)
        ).fetchall()
        if row[0] and row[1]
    }


def _filter_leaves(filters: Any):
    """Every leaf filter dict in a (possibly nested) filter list."""
    if not isinstance(filters, list):
        return
    for f in filters:
        if not isinstance(f, dict):
            continue
        if isinstance(f.get("filters"), list):
            yield from _filter_leaves(f["filters"])
        elif isinstance(f.get("field"), str):
            yield f


def _rewrite_leaf(f: dict, module: str, conn: sqlite3.Connection, instance: bool,
                  step_id: str, fixes: list[CompileError]) -> None:
    field = f["field"]
    if "." in field:
        return  # a relationship walk: the value belongs to the related record
    row = conn.execute(
        "SELECT picklist_name FROM module_fields WHERE module_name=? AND field_name=?",
        (module, field),
    ).fetchone()
    if not row or not row[0]:
        return
    picklist = row[0]
    iris = _label_iris(conn, picklist)
    if not iris:
        return

    value = f.get("value")
    values = value if isinstance(value, list) else [value]
    out: list[Any] = []
    for v in values:
        if not isinstance(v, str) or v not in iris:
            out.append(v)  # an IRI, a uuid, a Jinja value, or not a label of this list
            continue
        iri = iris[v]
        if not instance:
            fixes.append(CompileError(
                code=ErrorCode.BAD_VALUE, check="value_picklist", severity="warning",
                message=(f"find_record filter on picklist field {field!r} compares the label "
                         f"{v!r}; FortiSOAR stores the item's IRI, so this filter matches "
                         f"nothing. The catalog is not from a box, so the IRI was not "
                         f"substituted"),
                path=step_id,
                suggestion=f"compare with the item's IRI instead: {iri!r}",
            ))
            out.append(v)
            continue
        fixes.append(CompileError(
            code=ErrorCode.BAD_VALUE, check="value_picklist", severity="warning",
            message=(f"rewrote the find_record filter on picklist field {field!r} from the label "
                     f"{v!r} to the item's IRI {iri!r}: a picklist field holds the IRI, so the "
                     f"label matched nothing at run time"),
            path=step_id,
            suggestion=f"write the filter value as the IRI {iri!r} in the source",
        ))
        out.append(iri)
    f["value"] = out if isinstance(value, list) else out[0]


def normalize_find_picklist_labels(coll: Collection, conn: sqlite3.Connection) -> list[CompileError]:
    """Rewrite find_record picklist filter labels to item IRIs in place (box catalog);
    warn for a label that cannot be rewritten. One report per rewrite."""
    fixes: list[CompileError] = []
    instance = module_schema.catalog_is_instance(conn)
    for pb in coll.playbooks:
        for s in pb.steps:
            if s.type != "find_record" or not isinstance(s.arguments, dict):
                continue
            module = module_schema.module_name(s.arguments.get("module"))
            if not module:
                continue
            trees: list[Any] = []
            q = s.arguments.get("query")
            if isinstance(q, dict):
                trees.append(q.get("filters"))
            trees.append(s.arguments.get("filters"))
            for tree in trees:
                for leaf in _filter_leaves(tree):
                    _rewrite_leaf(leaf, module, conn, instance, s.id, fixes)
    return fixes

"""One visible finding when the reference catalog was not warmed from a box.

Several checks answer only from box data: a module's required fields, its
picklist values, a connector's configurations, the agents on the hub, the
instance a catalog was read from. On the packaged slim catalog (or any copy
never warmed from a box) those checks pass silently, so a playbook that a live
box would refuse still compiles and verifies clean.

:func:`unwarmed_catalog_finding` is called once per compile (from
``compile_yaml``, which verify and the push gate also run through). It returns a
single warning -- code ``STALE_CATALOG`` -- that names the checks which could not
run and the command that warms the catalog. It is a warning, never an error, so
it does not block ``ready_to_push``.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .. import module_schema
from .errors import CompileError, ErrorCode

# (check code, what it needs) for every check whose verdict depends on a
# box-warmed catalog. Kept in step with docs/CHECKS.md ("box-warmed catalog").
CATALOG_DEPENDENT_CHECKS: tuple[tuple[str, str], ...] = (
    ("unknown_module", "module names on the box (shipped names only here)"),
    ("required_record_field_missing", "required module fields"),
    ("unknown_record_field", "module field names"),
    ("picklist_drift", "picklist values"),
    ("connector_config_missing", "connector configurations"),
    ("unknown_connector_config", "connector configuration names"),
    ("connector_config_no_default", "default connector configuration"),
    ("instance_mismatch", "the instance the catalog was read from"),
    ("find_record picklist label rewrite", "picklist item IRIs"),
    ("agent binding", "agents on the hub"),
)

WARM_COMMAND = "fsrpb warm --full"


def _open_readonly(db_path: Path | str) -> sqlite3.Connection | None:
    """Read-only handle on the catalog. Never creates a file that is missing."""
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        return sqlite3.connect(uri, uri=True)
    except (sqlite3.Error, ValueError, OSError):
        return None


def is_unwarmed_notice(err: CompileError) -> bool:
    """True for the one catalog-not-warmed warning (tests and callers filter it out)."""
    return err.check == "catalog_not_warmed"


def unwarmed_catalog_finding(db_path: Path | str | None) -> CompileError | None:
    """The single STALE_CATALOG warning for a catalog that is not box-warmed.

    ``None`` when the catalog carries a box stamp (``base_url_hash`` or
    ``modules_warmed_at``), or when it cannot be opened (the resolver reports
    that on its own).
    """
    if db_path is None:
        return None
    conn = _open_readonly(db_path)
    if conn is None:
        return None
    try:
        if module_schema.catalog_is_instance(conn):
            return None
    finally:
        conn.close()
    names = [code for code, _ in CATALOG_DEPENDENT_CHECKS]
    return CompileError(
        code=ErrorCode.STALE_CATALOG,
        message=(
            f"reference catalog is not warmed from a box: {len(names)} checks "
            "that need the box's own data were skipped or reduced to shipped "
            f"data: {', '.join(names)}"
        ),
        path="",
        suggestion=(f"warm the catalog from the target box with `{WARM_COMMAND}` "
                    "(or `fsrpb warm <playbook>` for one playbook), then compile again"),
        severity="warning",
        check="catalog_not_warmed",
    )

"""Guard-fire records for the verdict consistency check (mcp_server/tools_emit.py).

The check runs inside the verdict tool, outside the loop; its firings are
recorded here so each name stays a registered literal (guard_fires.MECHANISMS).
"""
from __future__ import annotations

from .guard_fires import record_guard_fire


def record_contradiction(*, held: bool) -> None:
    """A harmless disposition at high severity: refused (first) or held (repeat)."""
    if held:
        record_guard_fire("tools.verdict_contradiction_held")
    else:
        record_guard_fire("tools.verdict_contradiction")

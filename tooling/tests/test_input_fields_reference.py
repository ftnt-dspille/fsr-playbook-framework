"""The complete input-field reference (WS2) is GENERATED from the compiler's
single source of truth, so it can never drift from what the resolver enforces.

Three guards:
  1. the generated reference names every kind / visibility operator / data-source
     kind the compiler actually accepts;
  2. get_step_type surfaces that reference for both input-form steps
     (manual_input and the record-action start);
  3. the hand-written docs/AUTHORING.md section documents the same full set
     (so the human doc the toolkit vendors cannot silently omit a kind).
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip(
    "mcp.server.mcpserver",
    reason="mcp package not installed (pip install mcp)",
)

import fsr_playbooks.mcp_server as mcp_server  # noqa: E402
from fsr_playbooks.compiler.resolver.normalizers import (  # noqa: E402
    _TRIGGER_INPUT_NEEDS_SOURCE,
    _VISIBLE_WHEN_OPS,
)
from fsr_playbooks.compiler.resolver.picklists import PicklistMixin  # noqa: E402
from fsr_playbooks.mcp_server.tools_discovery import (  # noqa: E402
    _INPUT_FIELDS_REFERENCE,
)

REPO = Path(__file__).resolve().parents[2]


def test_reference_names_every_enforced_kind():
    ref = _INPUT_FIELDS_REFERENCE
    for kind in PicklistMixin._INPUT_FIELD_KINDS:
        assert f"`{kind}`" in ref, f"kind {kind!r} missing from generated reference"


def test_reference_names_every_visibility_operator():
    ref = _INPUT_FIELDS_REFERENCE
    for op in _VISIBLE_WHEN_OPS:
        assert f"`{op}`" in ref, f"visible_when op {op!r} missing from reference"


def test_reference_names_every_data_source_kind():
    ref = _INPUT_FIELDS_REFERENCE
    for kind in _TRIGGER_INPUT_NEEDS_SOURCE:
        assert f"`{kind}`" in ref
    # The three per-kind data-source keys must be taught.
    for key in ("`options:`", "`picklist:`", "`module:`"):
        assert key in ref, f"data-source key {key} missing from reference"


@pytest.mark.parametrize("step", ["manual_input", "start"])
def test_get_step_type_surfaces_input_fields(step):
    md = mcp_server.get_step_type(step).get("markdown", "")
    assert "## input fields" in md, f"{step}: no input-fields section"
    # A representative typed kind and a visibility operator must be present.
    assert "`ipv4`" in md
    assert "`isnull`" in md


def test_authoring_doc_documents_every_kind_and_operator():
    """The hand-written docs/AUTHORING.md `inputs:` section is what the agentic
    toolkit vendors for `playbook_yaml_reference`. It must stay in step with the
    compiler: every kind, every visibility operator, and the three data-source
    keys appear in it, so adding a kind to the compiler without documenting it
    fails here."""
    doc = (REPO / "docs" / "AUTHORING.md").read_text(encoding="utf-8")
    # Scope to the input-fields section so unrelated prose can't give a match.
    start = doc.index("Input fields (`inputs:`)")
    section = doc[start:start + 6000]
    for kind in PicklistMixin._INPUT_FIELD_KINDS:
        assert f"`{kind}`" in section, f"AUTHORING.md omits kind {kind!r}"
    for op in _VISIBLE_WHEN_OPS:
        # `isnull` is documented as `isnull: true`; others as bare `op`.
        assert f"`{op}`" in section or f"`{op}:" in section, (
            f"AUTHORING.md omits visible_when op {op!r}")
    for key in ("`options`", "`picklist`", "`module`"):
        assert key in section, f"AUTHORING.md omits data-source key {key}"

"""Slip probes: playbooks that FortiSOAR accepts and that fail or misbehave at run time.

The corpus lives in ``slips/``, one YAML file per case. A case file is a normal fsrpb
collection with one extra top-level ``probe:`` block that holds its metadata (see
``corpus.py``). The offline test (``fsr_playbooks/tests/test_proven_slips.py``) and the
live runner (``fsrpb slip-probe``) read the same files.
"""
from fsr_playbooks.probes.corpus import (
    SLIPS_DIR,
    Case,
    FsrpbExpect,
    LiveExpect,
    Readback,
    case_text,
    finding_matches,
    fsrpb_items,
    fsrpb_state,
    live_state,
    load_cases,
    observe,
    verdict,
)

__all__ = [
    "SLIPS_DIR",
    "Case",
    "FsrpbExpect",
    "LiveExpect",
    "Readback",
    "case_text",
    "finding_matches",
    "fsrpb_items",
    "fsrpb_state",
    "live_state",
    "load_cases",
    "observe",
    "verdict",
]

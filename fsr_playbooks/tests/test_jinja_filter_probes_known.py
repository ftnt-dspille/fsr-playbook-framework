"""The unknown-filter check reads the probed filter names (jinja_filter_probes).

`jinja_checks._load_known` adds every filter the appliance rendered in the probe
table to the known set, so a filter proven on a box is never reported unknown.
This pins that read: a probed name the check does not know is a regression.
"""
from __future__ import annotations

import sqlite3

from fsr_playbooks._db import PACKAGED_SLIM_DB
from fsr_playbooks.compiler import jinja_checks


def test_every_probed_filter_is_in_the_known_filter_set():
    with sqlite3.connect(str(PACKAGED_SLIM_DB)) as conn:
        probed = {r[0] for r in conn.execute(
            "SELECT DISTINCT filter_name FROM jinja_filter_probes") if r[0]}
    assert probed, "the packaged catalog carries no probed filters"
    assert probed <= jinja_checks._KNOWN_FILTERS, sorted(probed - jinja_checks._KNOWN_FILTERS)

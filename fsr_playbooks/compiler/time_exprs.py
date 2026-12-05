"""Date/time Jinja forms that FortiSOAR's workflow engine renders differently from Python.

Live-verified on FortiSOAR 8.0.1 (the box's own Jinja, via a set_variable probe):

- ``{{ now() }}`` is undefined. The step fails with ``CS-WF-5: 'now' is undefined``.
- ``arrow.utcnow()`` and its ``.shift(...)`` / ``.isoformat()`` / ``.format(...)`` forms render as
  text.
- The box's arrow exposes ``timestamp`` as an int *property*. ``.timestamp()`` (the Python call)
  fails with ``'int' object is not callable``. ``.int_timestamp`` renders the epoch int.
- ``'%s' | strftime`` renders the epoch int. ``'%Y%m%d' | strftime`` renders an int such as
  ``20261205``.
"""
from __future__ import annotations

import re

# ``arrow.<chain>.timestamp()`` -- the call form. The chain may not cross a Jinja delimiter, so the
# rewrite stays inside one ``{{ ... }}`` expression.
_ARROW_TIMESTAMP_CALL = re.compile(r"(arrow\.[^{}]*?)\.timestamp\(\s*\)")

NOW_CALL_HINT = (
    "FortiSOAR's Jinja has no now(); the step fails at run time. Use "
    "{{ arrow.utcnow().format('YYYY-MM-DDTHH:mm:ss') }} for an ISO time, "
    "{{ arrow.utcnow().shift(hours=-1).int_timestamp }} for an epoch window start, or "
    "{{ '%s' | strftime }} for the epoch now"
)


def coerce_timestamp_calls(text: str) -> tuple[str, int]:
    """Rewrite ``arrow...timestamp()`` to ``arrow...int_timestamp``.

    Returns the new text and the number of rewrites made.
    """
    return _ARROW_TIMESTAMP_CALL.subn(r"\1.int_timestamp", text)

"""`variables:` is not the set_variable wrapper (`vars:` is). It used to compile clean and
leave every name under it unset, so a later connector step ran with blank parameters."""
from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler import compile_yaml

_PB = """
collection: C
playbooks:
  - name: P
    steps:
      - {name: Start, type: start_on_create, module: alerts, next: Window}
      - name: Window
        type: set_variable
        __KEY__:
          win_start: "x"
        next: End
      - {name: End, type: end}
"""


def _errors(key):
    res = compile_yaml(_PB.replace("__KEY__", key), default_db_path())
    return [e for e in res.errors if e.code.value == "bad_value" and "set_variable takes" in e.message]


def test_variables_wrapper_is_refused_with_the_vars_hint():
    errs = _errors("variables")
    assert errs and "`vars:`" in errs[0].message


def test_vars_wrapper_compiles():
    assert not _errors("vars")

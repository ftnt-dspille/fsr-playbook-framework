#!/usr/bin/env bash
# `make ci`: the checks .github/workflows/ci.yml runs, in the same order, in a
# venv built the way CI builds it (fresh, deps as CI installs them, the package
# installed editable from packaging/fsr_playbooks). The commands themselves live
# in scripts/ci_suite.sh, which the workflow also calls, so the two cannot drift.
#   CI_PYTHON=3.10 make ci    # pick a matrix leg (default 3.12)
set -euo pipefail
cd "$(dirname "$0")/.."
command -v uv >/dev/null || { echo "uv not on PATH (brew install uv)" >&2; exit 1; }
venv=.venv-ci
rm -rf "$venv"
uv venv -q --python "${CI_PYTHON:-3.12}" "$venv"
uv pip install -q --python "$venv/bin/python" pyyaml "ruamel.yaml" jinja2 openai \
  anthropic "mcp>=1.0" httpx pytest requests-mock anyio python-dotenv
uv pip install -q --python "$venv/bin/python" mypy==2.1.0 'rpds-py<2026.12'
uv pip install -q --python "$venv/bin/python" --no-deps -e packaging/fsr_playbooks

export PY="$PWD/$venv/bin/python"
scripts/ci_suite.sh lint
scripts/ci_suite.sh types
scripts/ci_suite.sh tests-pkg
scripts/ci_suite.sh tests-tooling
scripts/ci_suite.sh actionlint
echo "make ci: all CI checks passed"

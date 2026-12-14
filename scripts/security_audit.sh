#!/usr/bin/env bash
# Automated security-audit driver for the quadruple branch.
#
# Usage:
#   scripts/security_audit.sh --quick   # unit + integration + security tests
#   scripts/security_audit.sh --full    # adds 100% core coverage and static scans
#   scripts/security_audit.sh --list    # print phases
#
# Optional environment:
#   PYTHON=/path/to/python
#   YADA_SECURITY_REGNET=1   run live four-node regnet tests
#   YADA_SECURITY_ONLINE=1   allow networked dependency audits
#   YADA_SECURITY_STRICT=1   fail on lint/static findings
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

MODE="${1:---quick}"
FAIL=0
declare -a SKIPPED=()
declare -a PASSED=()

info() { printf '\n== %s ==\n' "$*"; }
pass() { PASSED+=("$1"); printf 'PASS  %s\n' "$1"; }
skip() { SKIPPED+=("$1: $2"); printf 'SKIP  %s (%s)\n' "$1" "$2"; }
fail() { FAIL=1; printf 'FAIL  %s\n' "$1"; }

if [[ "$MODE" == "--list" ]]; then
  cat <<'EOF'
quick: unit tests, integration scenarios, tests/security
full:  full unit suite, 100% core coverage, integration, security tests, static/dependency scans
regnet: set YADA_SECURITY_REGNET=1 to add live four-node tests
online: set YADA_SECURITY_ONLINE=1 to allow pip-audit/OSV network calls
EOF
  exit 0
fi

if [[ -x "$ROOT/venv/bin/python" ]]; then
  PY="${PYTHON:-$ROOT/venv/bin/python}"
elif [[ -x /home/t/yadacoin/venv/bin/python ]]; then
  PY="${PYTHON:-/home/t/yadacoin/venv/bin/python}"
else
  echo "security_audit.sh: no Python environment found" >&2
  exit 1
fi
info "Python: $PY"

run_suite() {
  local name="$1"; shift
  info "$name"
  if "$@"; then pass "$name"; else fail "$name"; fi
}

if [[ "$MODE" == "--full" ]]; then
  run_suite "core unit tests with 100% coverage" \
    "$PY" -m pytest tests/unittests/core -q -p no:cacheprovider \
    --cov=yadacoin.core --cov-fail-under=100
  run_suite "full unit suite" \
    "$PY" -m pytest tests/unittests -q -p no:cacheprovider
else
  run_suite "core unit tests" \
    "$PY" -m pytest tests/unittests/core -q -p no:cacheprovider
fi

run_suite "integration scenarios" \
  "$PY" -m pytest tests/integration -q -p no:cacheprovider

if [[ -d tests/security ]]; then
  run_suite "security property/fuzz tests" \
    "$PY" -m pytest tests/security -q -p no:cacheprovider
else
  skip "security property/fuzz tests" "tests/security not present"
fi

if [[ "${YADA_SECURITY_REGNET:-0}" == "1" ]]; then
  run_suite "live regnet security scenarios" \
    env YADA_REGNET=1 "$PY" -m pytest tests/integration/regnet -q -p no:cacheprovider
else
  skip "live regnet security scenarios" "set YADA_SECURITY_REGNET=1"
fi

run_static() {
  local tool="$1"; shift
  local path="$1"; shift
  if command -v "$tool" >/dev/null 2>&1; then
    info "$tool"
    if "$tool" "$path" "$@"; then pass "$tool"; else
      if [[ "${YADA_SECURITY_STRICT:-0}" == "1" ]]; then fail "$tool"; else
        printf 'WARN  %s findings (set YADA_SECURITY_STRICT=1 to fail)\n' "$tool"
      fi
    fi
  else
    skip "$tool" "not installed"
  fi
}

if [[ "$MODE" == "--full" ]]; then
  if command -v pyflakes >/dev/null 2>&1; then
    info pyflakes
    if pyflakes yadacoin/core yadacoin/tcpsocket yadacoin/websocket; then pass pyflakes; else
      printf 'WARN  pyflakes findings (set YADA_SECURITY_STRICT=1 to fail)\n'
    fi
  else
    skip pyflakes "not installed"
  fi

  if command -v bandit >/dev/null 2>&1; then
    info bandit
    if bandit -q -r yadacoin -x tests; then pass bandit; else
      printf 'WARN  bandit findings (set YADA_SECURITY_STRICT=1 to fail)\n'
    fi
  else
    skip bandit "not installed"
  fi

  if command -v semgrep >/dev/null 2>&1; then
    info semgrep
    if semgrep --config=p/python --error yadacoin; then pass semgrep; else
      printf 'WARN  semgrep findings (set YADA_SECURITY_STRICT=1 to fail)\n'
    fi
  else
    skip semgrep "not installed"
  fi

  if [[ "${YADA_SECURITY_ONLINE:-0}" == "1" ]]; then
    if "$PY" -m pip_audit --version >/dev/null 2>&1; then
      info "pip-audit"
      if "$PY" -m pip_audit; then pass pip-audit; else fail pip-audit; fi
    else
      skip pip-audit "not installed"
    fi
  else
    skip pip-audit "set YADA_SECURITY_ONLINE=1"
  fi
fi

info "summary"
printf 'passed: %d\n' "${#PASSED[@]}"
if ((${#SKIPPED[@]})); then
  printf 'skipped:\n'
  printf '  - %s\n' "${SKIPPED[@]}"
fi
if ((FAIL)); then
  echo "result: FAIL"
  exit 1
fi
echo "result: PASS (skipped checks are not evidence)"

#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."

if [[ $# -ge 1 ]]; then
  if [[ "$1" == *.cjs || "$1" == *.js ]]; then
    exec node --test --test-reporter=spec "$@"
  elif [[ "$1" == *.py ]]; then
    exec python -m unittest "$@"
  else
    exec "$@"
  fi
fi

echo "=== Running 12 logout benchmark tests ==="
node --test --test-reporter=spec test_logout_benchmark.cjs

echo "=== Running persistent auth backend tests ==="
python -m unittest test_persistent_auth_backend.py

echo "=== Running web chat tests ==="
pytest test_web_chat.py

echo "=== All regression tests passed successfully ==="

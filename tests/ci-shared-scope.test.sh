#!/usr/bin/env bash
# Structure test for the affected-only steps of .github/workflows/ci-shared.yml (G-218 W17). No network, no runner.
# Usage: bash tests/ci-shared-scope.test.sh     Needs: bash, python3 with PyYAML     Wall time: about 1 s.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
python3 -c 'import yaml' 2>/dev/null || { echo "ci-shared scope tests: needs python3 with PyYAML (pip install pyyaml)"; exit 2; }
exec python3 -I "$HERE/ci-shared-scope.test.py" "${CI_WF:-$HERE/../.github/workflows/ci-shared.yml}"

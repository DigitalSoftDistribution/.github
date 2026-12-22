#!/usr/bin/env bash
# Offline test of actions/ci-scope/scope.py (G-218 W17): the path-map scope of the shared CI. No network, no token, no runner.
# Usage: bash tests/ci-scope.test.sh     Needs: bash, python3 (standard library only)     Wall time: about 3 s.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
exec python3 -I "$HERE/ci-scope.test.py"

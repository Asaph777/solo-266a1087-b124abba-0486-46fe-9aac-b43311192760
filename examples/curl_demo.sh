#!/usr/bin/env bash
# Minimal curl walkthrough. Start the service first:
#   docker compose up --build        (or)   python -m cc_cache
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"

echo "--- health"
curl -fsS "$BASE/health"; echo

echo "--- first compile (miss)"
curl -fsS -X POST "$BASE/compile" \
  -H 'Content-Type: application/json' \
  --data @examples/request.json | tee /tmp/cc_resp.json; echo

KEY=$(python3 -c 'import json;print(json.load(open("/tmp/cc_resp.json"))["cache_key"])')

echo "--- second identical compile (hit)"
curl -fsS -X POST "$BASE/compile" \
  -H 'Content-Type: application/json' \
  --data @examples/request.json | python3 -m json.tool

echo "--- download the actual object"
curl -fsS "$BASE/objects/$KEY/download" -o firmware_target.o
file firmware_target.o 2>/dev/null || ls -l firmware_target.o
nm firmware_target.o | grep _cc_used | head -5 || true

echo "--- cache entries (legacy full listing)"
curl -fsS "$BASE/cache/entries" | python3 -m json.tool

echo "--- keyed inventory for the compiled key plus a missing key"
# Repeated keys are accepted (?keys=K1&keys=K2); comma-separated also works.
MISSING_KEY="0000000000000000000000000000000000000000000000000000000000000000"
curl -fsS "$BASE/cache/entries?keys=$KEY&keys=$MISSING_KEY" | python3 -m json.tool

echo "--- keyed inventory via POST JSON (CI batch check)"
curl -fsS -X POST "$BASE/cache/entries" \
  -H 'Content-Type: application/json' \
  --data "{\"keys\": [\"$KEY\", \"$MISSING_KEY\"]}" | python3 -m json.tool

echo
echo "Inventory checks done. For a stdlib-only walkthrough:"
echo "  python3 examples/inventory_demo.py"

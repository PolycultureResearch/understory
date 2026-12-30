#!/usr/bin/env bash
# Run every deterministic eval: the trap, realistic and multi-turn sets on each
# tenant that has the file. No model is called. Prints one line per set and
# exits non-zero if any item fails.
#
#   scripts/deterministic_evals.sh              # the four fixture tenants
#   scripts/deterministic_evals.sh alpenglow    # one tenant
set -uo pipefail
cd "$(dirname "$0")/.."

tenants=("$@")
if [ ${#tenants[@]} -eq 0 ]; then
  tenants=(alpenglow bristlecone meridian white_cube)
fi

failed=()
for tenant in "${tenants[@]}"; do
  for set in trap realistic multiturn; do
    file="tenants/$tenant/golden/$set.yml"
    [ "$set" = trap ] && file="tenants/$tenant/golden/questions.yml"
    [ -f "$file" ] || continue
    out=$(uv run understory eval --tenant "tenants/$tenant" --set "$set" --deterministic 2>&1 </dev/null)
    status=$?
    summary=$(grep -m1 -E '^[0-9]+/[0-9]+ passed' <<<"$out" | cut -d'|' -f1-2)
    printf '%-12s %-10s %s\n' "$tenant" "$set" "${summary:-no summary, exit $status}"
    if [ $status -ne 0 ]; then
      failed+=("$tenant/$set")
      echo "$out"
    fi
  done
done

if [ ${#failed[@]} -gt 0 ]; then
  echo "failed: ${failed[*]}"
  exit 1
fi

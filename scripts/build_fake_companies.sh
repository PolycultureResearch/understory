#!/usr/bin/env bash
# Generate the four fake companies and build their dbt projects.
#
#   scripts/build_fake_companies.sh [path to a fake_companies checkout]
#
# The path defaults to $FAKE_COMPANIES_DIR, then ../fake_companies. The checkout
# should be at the commit in .fake-companies-ref: the tenants' manifests and
# golden snapshots were taken on it. CI runs this on a cache miss. About a
# minute and a half on a laptop.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
cd "${1:-${FAKE_COMPANIES_DIR:-$here/../fake_companies}}"

want="$(tr -d '[:space:]' <"$here/.fake-companies-ref")"
have="$(git rev-parse HEAD 2>/dev/null || echo unknown)"
if [ "$have" != "$want" ]; then
  echo "warning: fake_companies is at $have, the pinned commit is $want" >&2
fi

uv sync --extra dbt

build() { # company, config, dbt project
  uv run fake-companies generate --config "configs/$2.yaml" --out "out/$1.duckdb"
  DBT_PROFILES_DIR="$PWD/dbt/$3" FAKE_DB="$PWD/out/$1.duckdb" \
    uv run dbt build --project-dir "dbt/$3"
}

build alpenglow alpenglow_retail_dtc retail_dtc
build bristlecone bristlecone_cpg cpg_wholesale
build meridian meridian_b2b_services b2b_services
build white_cube white_cube_b2c_app b2c_saas

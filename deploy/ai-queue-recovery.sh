#!/usr/bin/env bash
# Rebuild the lightweight AI queue independently from TenderLand collection.
# It is safe to retry after a temporary Google Sheets failure.
set -Eeuo pipefail
ROOT=/opt/tender-search
exec 9>"$ROOT/shared/daily-run.lock"
flock -n 9 || exit 0
export RELEASE_SHA="$(cat "$ROOT/shared/deployed-sha")" TENDER_ROOT="$ROOT"
cd "$ROOT/current"
exec docker compose --env-file "$ROOT/shared/.env" -p tender-search run --rm --no-deps app tender-search clean-ai-analysis

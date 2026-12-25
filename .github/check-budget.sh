#!/usr/bin/env bash
set -euo pipefail
date() { echo 1000; }
timeout() { echo "$GROUP_BUDGET_SECONDS:${LAPKA_NEXT_GROUP:-0}"; }
export GROUP_5_1_ENABLED=true RUN_GROUP=auto RUN_MODE=normal
JOB_STARTED_AT=990
[[ $(source .github/run-group.sh 3.1) == 120:1 ]]
JOB_STARTED_AT=675
[[ $(source .github/run-group.sh 3.1) == 80:1 ]]
[[ $(source .github/run-group.sh 5.1) == 120:0 ]]
RUN_GROUP=3.1
[[ $(source .github/run-group.sh 3.1) == 120:0 ]]
JOB_STARTED_AT=465
if (source .github/run-group.sh 5.1) >/dev/null; then exit 1; fi

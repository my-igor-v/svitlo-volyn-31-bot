#!/usr/bin/env bash
set -euo pipefail

# Reserve 15 s packaging, 60 s upload, 90 s sync and 15 s runner overhead.
remaining=$((JOB_STARTED_AT + 720 - $(date +%s) - 15 - 60 - 90 - 15))
if [[ "$1" == 3.1 && "${RUN_GROUP:-auto}" != 3.1 && "${RUN_MODE:-normal}" == normal && "$GROUP_5_1_ENABLED" == true ]]; then
    remaining=$((remaining - 135))
    export LAPKA_NEXT_GROUP=1
fi
if (( remaining <= 15 )); then
    echo "::error::Group $1 has insufficient time before the reserved deadline"
    exit 1
fi
export GROUP_BUDGET_SECONDS=$((remaining < 120 ? remaining : 120))
timeout --kill-after=5s "${GROUP_BUDGET_SECONDS}s" python -u bot.py --group "$1" --mode "${RUN_MODE:-normal}"

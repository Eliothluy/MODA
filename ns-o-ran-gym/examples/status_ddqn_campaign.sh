#!/usr/bin/env bash
# Read-only status dashboard for the Scope 2 RSLAQ DDQN campaign.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
GYM_DIR="${GYM_DIR:-${REPO_ROOT}/ns-o-ran-gym}"
RUN_TAG="${RUN_TAG:-20260811_rslaq_ddqn_paper}"
CAMPAIGN_ROOT="${CAMPAIGN_ROOT:-${GYM_DIR}/results_controlled/heuristics_metaheuristics/${RUN_TAG}/rslaq_ddqn_paper}"
PID_FILE="${CAMPAIGN_ROOT}/.orchestrator.pid"
LOG_FILE="${CAMPAIGN_ROOT}/orchestrator.log"

echo "=================================================================="
echo "Scope 2 RSLAQ DDQN Campaign Status — $(date '+%Y-%m-%d %H:%M:%S')"
echo "=================================================================="
if [[ -f "${PID_FILE}" ]]; then
    pid="$(cat "${PID_FILE}" 2>/dev/null || true)"
    if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
        echo "Orchestrator: RUNNING (PID=${pid})"
    else
        echo "Orchestrator: NOT RUNNING (stale PID=${pid:-none})"
    fi
else
    echo "Orchestrator: NOT RUNNING (no PID file)"
fi

if [[ -f "${CAMPAIGN_ROOT}/.block1_complete" ]]; then
    echo "Block 1 marker: DONE ($(cat "${CAMPAIGN_ROOT}/.block1_complete"))"
fi
if [[ -f "${CAMPAIGN_ROOT}/.scope2_complete" ]]; then
    echo "Scope 2 marker: DONE ($(cat "${CAMPAIGN_ROOT}/.scope2_complete"))"
fi

echo ""
echo "--- Training progress (5 scenarios x 10 seeds = 50 runs) ---"
printf "%-24s %8s %8s %8s\n" "Scenario" "Done" "Running" "Pending"
total_done=0
total_run=0
total_pend=0
for sc in low_traffic normal stressed congestion insufficient_resources; do
    done_c=0
    run_c=0
    pend_c=0
    for s in 1 2 3 4 5 6 7 8 9 10; do
        d="${CAMPAIGN_ROOT}/ddqn_paper_${sc}_seed${s}"
        if [[ -f "${d}/ddqn_best.pt" && -f "${d}/ddqn_summary.json" ]]; then
            done_c=$(( done_c + 1 ))
        elif pgrep -f "ddqn_paper_${sc}_seed${s}$" >/dev/null 2>&1; then
            run_c=$(( run_c + 1 ))
        else
            pend_c=$(( pend_c + 1 ))
        fi
    done
    printf "%-24s %5d/10 %8d %8d\n" "${sc}" "${done_c}" "${run_c}" "${pend_c}"
    total_done=$(( total_done + done_c ))
    total_run=$(( total_run + run_c ))
    total_pend=$(( total_pend + pend_c ))
done
printf "%-24s %5d/50 %8d %8d\n" "TOTAL" "${total_done}" "${total_run}" "${total_pend}"

echo ""
echo "--- Active workers ---"
active_py="$(pgrep -cf "rslaq_train_ddqn.py|eval_ddqn_closedloop.py" || true)"
active_ns3="$(pgrep -cf "ns3.46-rslaq-sim-default" || true)"
echo "Python workers: ${active_py} | ns-3 processes: ${active_ns3}"
for sc in low_traffic normal stressed congestion insufficient_resources; do
    for s in 1 2 3 4 5 6 7 8 9 10; do
        d="${CAMPAIGN_ROOT}/ddqn_paper_${sc}_seed${s}"
        if [[ ! -f "${d}/ddqn_summary.json" ]] && pgrep -f "ddqn_paper_${sc}_seed${s}$" >/dev/null 2>&1; then
            if [[ -f "${d}/ddqn_training_log.csv" ]]; then
                eps=$(( $(wc -l < "${d}/ddqn_training_log.csv") - 1 ))
                (( eps < 0 )) && eps=0
            else
                eps=0
            fi
            echo "  [ACTIVE] ${sc} seed=${s}: ${eps}/35 episodes"
        fi
    done
done

echo ""
echo "--- Dynamic closed-loop evaluations ---"
moda_ok="$(find "${REPO_ROOT}/models/closedloop_eval/method=rslaq_ddqn_dynamic" -name "candidate.json" 2>/dev/null | xargs -r grep -l '"status": "ok"' 2>/dev/null | wc -l || true)"
v2_ok="$(find "${CAMPAIGN_ROOT}/ddqn_dynamic_eval" -name "candidate.json" 2>/dev/null | xargs -r grep -l '"status": "ok"' 2>/dev/null | wc -l || true)"
echo "MODA (appStart=0.4):    ${moda_ok}/12 ok"
echo "v2 Path C (appStart=0.5): ${v2_ok}/50 ok"

echo ""
echo "--- Recent orchestrator log ---"
if [[ -f "${LOG_FILE}" ]]; then
    tail -n 15 "${LOG_FILE}"
else
    echo "(no log yet)"
fi

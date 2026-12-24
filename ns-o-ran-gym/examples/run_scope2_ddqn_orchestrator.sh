#!/usr/bin/env bash
# Scope 2 RSLAQ DDQN (paper-faithful: 50% static + 50% DDQN) orchestrator.
#
# Runs all 50 training runs (5 scenarios x 10 seeds, Hyp-set3 Table VI) with a
# strict pool of MAX_JOBS <= 8 single-threaded CPU workers:
#
#   Block 1 (29 runs — prioritizes completing the MODA n=3 table first):
#     low_traffic seeds 1..10
#     normal      seeds 1..10
#     stressed    seeds 1..3
#     congestion  seeds 1..3
#     insufficient_resources seeds 1..3
#     -> eval_ddqn_closedloop.py (appStart=0.4, 4 scenarios x seeds 1..3)
#     -> consolidate_ddqn_moda.py (updates models/ CSVs, radio eff., figures)
#
#   Block 2 (21 runs — completes full n=10 parity for Path C / Wilcoxon):
#     stressed               seeds 4..10
#     insufficient_resources seeds 4..10
#     congestion             seeds 4..10
#     -> eval_ddqn_closedloop.py (appStart=0.5, 5 scenarios x seeds 1..10)
#     -> analyze_ddqn_vs_meta.py (paper_v2_campaign/ unified table + Wilcoxon)
#
# Resumable: any run that already has ddqn_best.pt AND ddqn_summary.json is
# skipped automatically. Evaluations are cached per candidate.json.
#
# Usage:
#   bash examples/run_scope2_ddqn_orchestrator.sh
#   MAX_JOBS=6 bash examples/run_scope2_ddqn_orchestrator.sh
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
GYM_DIR="${GYM_DIR:-${REPO_ROOT}/ns-o-ran-gym}"
NS3_DIR="${NS3_DIR:-${REPO_ROOT}/ns-3-dev}"

if [[ -z "${PYTHON_BIN:-}" ]]; then
    if [[ -x "${GYM_DIR}/.venv/bin/python" ]]; then
        PYTHON_BIN="${GYM_DIR}/.venv/bin/python"
    else
        PYTHON_BIN="python3"
    fi
fi

MAX_JOBS="${MAX_JOBS:-8}"
if ! [[ "${MAX_JOBS}" =~ ^[0-9]+$ ]] || (( MAX_JOBS < 1 || MAX_JOBS > 8 )); then
    echo "[ERROR] MAX_JOBS must be an integer between 1 and 8, got: ${MAX_JOBS}" >&2
    exit 1
fi

# Guarantee 1 CPU thread per worker so MAX_JOBS workers <= MAX_JOBS cores.
export OMP_NUM_THREADS=1
export MKL_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1
export VECLIB_MAXIMUM_THREADS=1
export TORCH_NUM_THREADS=1

RUN_TAG="${RUN_TAG:-20260811_rslaq_ddqn_paper}"
CAMPAIGN_ROOT="${CAMPAIGN_ROOT:-${GYM_DIR}/results_controlled/heuristics_metaheuristics/${RUN_TAG}/rslaq_ddqn_paper}"
LOG_FILE="${CAMPAIGN_ROOT}/orchestrator.log"
PID_FILE="${CAMPAIGN_ROOT}/.orchestrator.pid"
WORKERS_LOG_DIR="${CAMPAIGN_ROOT}/.worker_logs"

mkdir -p "${CAMPAIGN_ROOT}" "${WORKERS_LOG_DIR}"

# Prevent duplicate orchestrator instances.
if [[ -f "${PID_FILE}" ]]; then
    existing_pid="$(cat "${PID_FILE}" 2>/dev/null || true)"
    if [[ -n "${existing_pid}" ]] && kill -0 "${existing_pid}" 2>/dev/null; then
        echo "[ERROR] Orchestrator already running with PID ${existing_pid} (${PID_FILE})" >&2
        exit 1
    fi
fi
echo $$ > "${PID_FILE}"

cleanup() {
    local current_pid
    current_pid="$(cat "${PID_FILE}" 2>/dev/null || true)"
    if [[ "${current_pid}" == "$$" ]]; then
        rm -f "${PID_FILE}"
    fi
}
trap cleanup EXIT

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "${LOG_FILE}"
}

train_one() {
    local scenario="$1"
    local seed="$2"
    local out_dir="${CAMPAIGN_ROOT}/ddqn_paper_${scenario}_seed${seed}"
    local wlog="${WORKERS_LOG_DIR}/${scenario}_seed${seed}.log"

    if [[ -f "${out_dir}/ddqn_best.pt" && -f "${out_dir}/ddqn_summary.json" ]]; then
        log "[SKIP ] ${scenario} seed=${seed} (already complete)"
        return 0
    fi

    mkdir -p "${out_dir}"
    log "[START] ${scenario} seed=${seed}"
    local t0
    t0="$(date +%s)"

    if "${PYTHON_BIN}" "${GYM_DIR}/examples/rslaq_train_ddqn.py" \
        --scenario "${scenario}" \
        --seed "${seed}" \
        --seed_cycle 999999 \
        --episodes 35 \
        --ntsr 100 \
        --max_steps 100 \
        --simTime 5.0 \
        --appStart 0.5 \
        --periodMs 10 \
        --ipcTimeoutMs 2000 \
        --txPower 43 \
        --tddPattern 'D|D|8D|4GB|4U|U|U' \
        --rlcMode um \
        --observation_mode paper \
        --action_mode discrete \
        --buffer_size 500 \
        --batch_size 350 \
        --lr 0.001 \
        --gamma 0.80 \
        --epsilon_start 1.0 \
        --epsilon_min 0.05 \
        --epsilon_decay 0.998 \
        --target_update 200 \
        --p_sta_static_fraction 0.5 \
        --p_sta_weights "0.3333,0.4000,0.2667" \
        --reward_alpha 0.3333 \
        --reward_beta 0.4000 \
        --reward_gamma 0.2667 \
        --reward_mode paper \
        --consecutive_outage_steps 5 \
        --warmup_steps 5 \
        --device cpu \
        --ns3_path "${NS3_DIR}" \
        --output "${out_dir}" \
        > "${wlog}" 2>&1; then
        local elapsed=$(( $(date +%s) - t0 ))
        log "[DONE ] ${scenario} seed=${seed} (${elapsed}s)"
    else
        local rc=$?
        local elapsed=$(( $(date +%s) - t0 ))
        log "[FAIL ] ${scenario} seed=${seed} rc=${rc} (${elapsed}s) see ${wlog}"
        return "${rc}"
    fi
}

run_pool() {
    local -a tasks=("$@")
    local running=0
    for task in "${tasks[@]}"; do
        local sc="${task%%:*}"
        local sd="${task##*:}"
        local out_dir="${CAMPAIGN_ROOT}/ddqn_paper_${sc}_seed${sd}"
        if [[ -f "${out_dir}/ddqn_best.pt" && -f "${out_dir}/ddqn_summary.json" ]]; then
            log "[SKIP ] ${sc} seed=${sd} (already complete)"
            continue
        fi
        while (( running >= MAX_JOBS )); do
            wait -n || true
            running=$(( running - 1 ))
        done
        train_one "${sc}" "${sd}" &
        running=$(( running + 1 ))
    done
    while (( running > 0 )); do
        wait -n || true
        running=$(( running - 1 ))
    done
}

cd "${GYM_DIR}"

log "=================================================================="
log "Scope 2 RSLAQ DDQN Orchestrator started (PID=$$, MAX_JOBS=${MAX_JOBS})"
log "CAMPAIGN_ROOT=${CAMPAIGN_ROOT}"
log "PYTHON_BIN=${PYTHON_BIN}"
log "Protocol: 50% static [0.3333,0.4000,0.2667] + 50% DDQN (198 actions)"
log "Hyp-set3: episodes=35 ntsr=100 L=500 btsz=350 lr=0.001 gamma=0.80"
log "=================================================================="

# ---- Block 1: 29 runs (closes MODA n=3 + light scenarios n=10) ----
BLOCK1=()
for s in 1 2 3 4 5 6 7 8 9 10; do BLOCK1+=("low_traffic:${s}"); done
for s in 1 2 3 4 5 6 7 8 9 10; do BLOCK1+=("normal:${s}"); done
for s in 1 2 3; do BLOCK1+=("stressed:${s}"); done
for s in 1 2 3; do BLOCK1+=("congestion:${s}"); done
for s in 1 2 3; do BLOCK1+=("insufficient_resources:${s}"); done

log "--- BLOCK 1 START (${#BLOCK1[@]} runs) ---"
run_pool "${BLOCK1[@]}"
log "--- BLOCK 1 TRAINING COMPLETE ---"

# Evaluate Block 1 for MODA closed-loop (appStart=0.4, 4 scenarios x seeds 1,2,3)
log "--- MODA DYNAMIC CLOSED-LOOP EVAL START (12 runs, appStart=0.4) ---"
if "${PYTHON_BIN}" "${GYM_DIR}/examples/eval_ddqn_closedloop.py" \
    --ddqn-root "${CAMPAIGN_ROOT}" \
    --ns3-dir "${NS3_DIR}" \
    --output-root "${REPO_ROOT}/models/closedloop_eval/method=rslaq_ddqn_dynamic" \
    --output-csv "${REPO_ROOT}/models/ddqn_moda_dynamic.csv" \
    --scenarios "low_traffic,normal,congestion,stressed" \
    --seeds "1,2,3" \
    --sim-time 5.0 \
    --app-start 0.4 \
    --drain-time 0.2 \
    --period-ms 10 \
    --ipc-timeout-ms 2000 \
    --jobs "${MAX_JOBS}" \
    --device cpu >> "${LOG_FILE}" 2>&1; then
    log "--- MODA DYNAMIC EVAL COMPLETE ---"
    if "${PYTHON_BIN}" "${GYM_DIR}/examples/consolidate_ddqn_moda.py" \
        --ddqn-csv "${REPO_ROOT}/models/ddqn_moda_dynamic.csv" >> "${LOG_FILE}" 2>&1; then
        log "--- MODA CONSOLIDATION & ARTIFACTS COMPLETE ---"
    else
        log "[WARN ] consolidate_ddqn_moda.py failed (check ${LOG_FILE})"
    fi
else
    log "[WARN ] MODA eval_ddqn_closedloop.py returned non-zero (check ${LOG_FILE})"
fi
date '+%Y-%m-%dT%H:%M:%S%z' > "${CAMPAIGN_ROOT}/.block1_complete"

# ---- Block 2: 21 runs (completes full 5x10 Scope 2) ----
BLOCK2=()
for s in 4 5 6 7 8 9 10; do BLOCK2+=("stressed:${s}"); done
for s in 4 5 6 7 8 9 10; do BLOCK2+=("insufficient_resources:${s}"); done
for s in 4 5 6 7 8 9 10; do BLOCK2+=("congestion:${s}"); done

log "--- BLOCK 2 START (${#BLOCK2[@]} runs) ---"
run_pool "${BLOCK2[@]}"
log "--- BLOCK 2 TRAINING COMPLETE ---"

# Full Path C dynamic evaluation (appStart=0.5, 5 scenarios x seeds 1..10)
log "--- V2 PATH C DYNAMIC CLOSED-LOOP EVAL START (50 runs, appStart=0.5) ---"
if "${PYTHON_BIN}" "${GYM_DIR}/examples/eval_ddqn_closedloop.py" \
    --ddqn-root "${CAMPAIGN_ROOT}" \
    --ns3-dir "${NS3_DIR}" \
    --output-root "${CAMPAIGN_ROOT}/ddqn_dynamic_eval" \
    --output-csv "${CAMPAIGN_ROOT}/ddqn_scored_v2_dynamic_all.csv" \
    --sim-time 5.0 \
    --app-start 0.5 \
    --drain-time 0.2 \
    --period-ms 10 \
    --ipc-timeout-ms 2000 \
    --jobs "${MAX_JOBS}" \
    --device cpu >> "${LOG_FILE}" 2>&1; then
    log "--- V2 PATH C DYNAMIC EVAL COMPLETE ---"
    if "${PYTHON_BIN}" "${GYM_DIR}/examples/analyze_ddqn_vs_meta.py" \
        --meta-csv "${REPO_ROOT}/paper_v2_campaign/v2_meta_unified_5scenarios.csv" \
        --ddqn-csv "${CAMPAIGN_ROOT}/ddqn_scored_v2_dynamic_all.csv" \
        --output-dir "${REPO_ROOT}/paper_v2_campaign/" >> "${LOG_FILE}" 2>&1; then
        log "--- V2 PATH C ANALYSIS & WILCOXON COMPLETE ---"
    else
        log "[WARN ] analyze_ddqn_vs_meta.py failed (check ${LOG_FILE})"
    fi
else
    log "[WARN ] V2 Path C eval_ddqn_closedloop.py returned non-zero (check ${LOG_FILE})"
fi

date '+%Y-%m-%dT%H:%M:%S%z' > "${CAMPAIGN_ROOT}/.scope2_complete"
log "=== SCOPE 2 ORCHESTRATOR FINISHED ==="

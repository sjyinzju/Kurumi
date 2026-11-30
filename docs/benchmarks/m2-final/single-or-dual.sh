#!/bin/bash
# Start the A-share lane with the first allocation. The regular runner handles two nodes.
set -euo pipefail
checkout="$1"
runtime="$3"
eval_id="$4"
receipt="$5"
root="$(dirname -- "$2")"
worker="$checkout/scripts/m2_gb10.slurm"
if [[ "$SLURM_JOB_NUM_NODES" -eq 2 ]]; then
    exec bash "$worker" "$@"
fi
[[ "$SLURM_JOB_NUM_NODES" -eq 1 && "$SLURM_NTASKS" -eq 1 ]]
dual="$root/runs/benchmarks/m2-final-${eval_id#m2-eval-}"
mkdir -p "$dual/stops"
attempt="$SLURM_JOB_ID.${SLURM_RESTART_COUNT:-0}"
stop="$dual/stops/$attempt"
promote="$dual/stops/$attempt.promote"
trap 'touch -- "$stop"' USR1
export SLURM_EXPORT_ENV=ALL

run_lane() {
    local lane="$1"
    shift
    local pid rc
    srun --ntasks=1 --ntasks-per-node=1 --gres=gpu:1 env SLURM_PROCID="$lane" \
        bash "$worker" "$@" worker "$stop" &
    pid=$!
    while :; do
        rc=0
        wait "$pid" || rc=$?
        if [[ $rc -eq 138 && -e "$stop" ]] && kill -0 "$pid" 2>/dev/null; then
            continue
        fi
        return "$rc"
    done
}

printf '%s A-share single GB10 job=%s node=%s\n' "$(date -u --iso-8601=seconds)" "$SLURM_JOB_ID" "$(hostname)"
rc=0
run_lane 0 "$@" || rc=$?
if [[ $rc -eq 0 && ! -e "$stop" ]]; then
    run_lane 1 "$@" || rc=$?
fi
if [[ -e "$stop" && ${SLURM_RESTART_COUNT:-0} -lt 16 ]]; then
    if [[ -e "$promote" ]]; then
        scontrol requeuehold "$SLURM_JOB_ID"
    else
        scontrol requeue "$SLURM_JOB_ID"
    fi
elif [[ $rc -ne 0 ]]; then
    exit "$rc"
else
    cd "$checkout"
    PYTHONPATH="$checkout/src${PYTHONPATH:+:$PYTHONPATH}" python3 scripts/m2_final_dual_state.py \
        complete "$runtime" "$receipt" "$eval_id" "$dual"
fi

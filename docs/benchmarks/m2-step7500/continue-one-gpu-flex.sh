#!/bin/bash
set -euo pipefail
code=$2
stage=$3
run=$4
original="$code/scripts/m2_step7500_gb10.initial.slurm"

if [[ ${5:-} == worker || $SLURM_JOB_NUM_NODES -eq 2 ]]; then
    exec bash "$original" "$@"
fi
[[ $# -eq 4 && $SLURM_JOB_NUM_NODES -eq 1 && $SLURM_NTASKS -eq 1 ]]
node=$(hostname -s)
[[ -s $stage/external-complete.json ]]
if [[ $node == pgx04 ]]; then
    [[ -s $stage/ashare-node-switch.json ]]
    export KURUMI_STEP7500_EQUIVALENT_GPU=1
else
    [[ $node == pgx03 ]]
fi
cd "$code"
export PYTHONPATH="$code/src${PYTHONPATH:+:$PYTHONPATH}" SLURM_EXPORT_ENV=ALL
python3 scripts/m2_step7500_state.py external "$stage" "$run"
stop="$stage/stops/$SLURM_JOB_ID.${SLURM_RESTART_COUNT:-0}"
trap 'touch -- "$stop"' USR1
echo "A-share continuation eval=$run job=$SLURM_JOB_ID node=$(hostname -s) restart=${SLURM_RESTART_COUNT:-0}"
srun --kill-on-bad-exit=0 --wait=0 --nodes=1 --ntasks=1 --ntasks-per-node=1 --gres=gpu:1 \
    bash "$original" "$@" worker "$stop" &
pid=$!
while :; do
    rc=0
    wait "$pid" || rc=$?
    if [[ $rc -eq 138 && -e $stop ]] && kill -0 "$pid" 2>/dev/null; then
        continue
    fi
    break
done
complete=0
python3 scripts/m2_step7500_state.py both "$stage" "$run" || complete=$?
if [[ $complete -eq 0 ]]; then
    echo "Both M2-step7500 GB10 benchmark lanes are complete."
elif [[ $complete -eq 3 && -e $stop && ${SLURM_RESTART_COUNT:-0} -lt 16 ]]; then
    echo "Requeuing the remaining A-share work from the committed ledger."
    scontrol requeue "$SLURM_JOB_ID"
else
    echo "M2-step7500 A-share continuation ended without a valid closure (srun=$rc, closure=$complete)." >&2
    if [[ $rc -ne 0 ]]; then exit "$rc"; fi
    exit 1
fi

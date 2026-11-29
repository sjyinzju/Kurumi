#!/bin/bash
# Run in the existing two-node staging allocation after the verified receipt arrives.
set -euo pipefail
root=$1
code=$2
inputs=$3
run=$4
lane=$5
receipt="$run/gb10_stage_received.json"
ashare_done="$run/ashare/m2_step4800/complete.json"
external_manifest="$run/external/karpo-m2/m2-step4800-20261129/run_manifest.json"
cd "$code"

external_complete() {
    [[ -f $external_manifest ]] && python3 -c \
        'import json,sys; sys.exit(json.load(open(sys.argv[1]))["state"] != "COMPLETE")' "$external_manifest"
}

if [[ ${6:-} == worker ]]; then
    stop=$7
    case $lane:$SLURM_PROCID in
        both:0)
            [[ ! -e $ashare_done ]] || exit 0
            exec bash "$code/scripts/m2_step4800_ashare_worker.sh" "$root" "$code" "$inputs" "$run" "$stop"
            ;;
        both:1)
            if external_complete; then exit 0; fi
            exec bash "$code/scripts/m2_step4800_external_worker.sh" "$root" "$code" "$inputs" "$run" "$stop"
            ;;
        *) exit 2 ;;
    esac
fi

[[ $lane == both && $SLURM_NTASKS == 2 && -r $receipt ]]
mkdir -p "$run/stops"
stop="$run/stops/$SLURM_JOB_ID.${SLURM_RESTART_COUNT:-0}"
trap 'touch "$stop"' USR1
export SLURM_EXPORT_ENV=ALL
srun --kill-on-bad-exit=0 --wait=0 --ntasks=2 --ntasks-per-node=1 --gres=gpu:1 \
    bash "$code/scripts/m2_step4800_gb10.slurm" "$root" "$code" "$inputs" "$run" "$lane" worker "$stop" &
pid=$!
while :; do
    rc=0
    wait "$pid" || rc=$?
    if [[ $rc -eq 138 && -e $stop ]] && kill -0 "$pid" 2>/dev/null; then
        continue
    fi
    break
done

if [[ -e $ashare_done ]] && external_complete; then
    echo "Both step4800 evaluation lanes are complete."
elif [[ -e $stop && ${SLURM_RESTART_COUNT:-0} -lt 16 ]]; then
    echo "Continuing Slurm job $SLURM_JOB_ID from the persisted prediction ledgers."
    scontrol requeue "$SLURM_JOB_ID"
else
    echo "The step4800 allocation ended with an incomplete lane (srun status $rc)." >&2
    if [[ $rc -ne 0 ]]; then exit "$rc"; fi
    exit 1
fi

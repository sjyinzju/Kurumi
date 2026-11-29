#!/bin/bash
#SBATCH --job-name=m2-step2500-eval
#SBATCH --partition=gpu
#SBATCH --qos=student
#SBATCH --ntasks-per-node=1
#SBATCH --cpus-per-task=4
#SBATCH --mem=108G
#SBATCH --gres=gpu:1
#SBATCH --time=04:00:00
#SBATCH --requeue
#SBATCH --signal=B:USR1@180
#SBATCH --export=NONE

set -euo pipefail
root=$1
code=$2
inputs=$3
run=$4
lane=$5
cd "$code"
receipt="$run/gb10_stage_received.json"
ashare_done="$run/ashare/m2_step2500/complete.json"
external_manifest="$run/external/karpo-m2/m2-step2500-20261129/run_manifest.json"

external_complete() {
    [[ -f $external_manifest ]] && python3 -c \
        'import json, sys; sys.exit(json.load(open(sys.argv[1]))["state"] != "COMPLETE")' "$external_manifest"
}

if [[ ${6:-} == worker ]]; then
    stop=$7
    if [[ $lane == both ]]; then
        case $SLURM_PROCID in
            0) lane=ashare ;;
            1) lane=external ;;
            *) exit 2 ;;
        esac
    fi
    set +u
    source "$root/activate.sh"
    set -u
    headers="$root/cache/native-build/python-3.12.3-1ubuntu0.17-arm64/usr/include"
    export CPATH="$headers/python3.12:$headers:$headers/aarch64-linux-gnu/python3.12${CPATH:+:$CPATH}"
    export PYTHONPATH="$code/src${PYTHONPATH:+:$PYTHONPATH}"
    export PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false
    export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
    case $lane in
        ashare)
            if [[ ! -e $ashare_done && ! -e $stop ]]; then
                exec python -u scripts/infer_ashare_return_benchmark.py --root "$root" --inputs "$inputs" \
                    --output "$run/ashare" --lock configs/benchmarks/ashare_return_v1.json \
                    --model m2_step2500 --interim-receipt "$receipt" --stop "$stop"
            fi
            ;;
        external)
            if ! external_complete && [[ ! -e $stop ]]; then
                exec python -u scripts/run_benchmarks.py run --runtime "$run/external.runtime.toml" \
                    --run-id m2-step2500-20261129 --interim-receipt "$receipt" --stop-file "$stop"
            fi
            ;;
        *) exit 2 ;;
    esac
    exit 0
fi

mkdir -p "$run/stops"
stop="$run/stops/$SLURM_JOB_ID.${SLURM_RESTART_COUNT:-0}"
trap 'touch "$stop"' USR1
export SLURM_EXPORT_ENV=ALL
srun --kill-on-bad-exit=1 --ntasks="$SLURM_NTASKS" --ntasks-per-node=1 --gres=gpu:1 \
    bash "$code/scripts/m2_step2500_gb10.slurm" "$root" "$code" "$inputs" "$run" "$lane" worker "$stop" &
pid=$!
while :; do
    rc=0
    wait "$pid" || rc=$?
    if [[ $rc -eq 138 && -e $stop ]]; then
        continue
    fi
    break
done
if [[ $rc -ne 0 ]]; then
    exit "$rc"
fi
if [[ -e $ashare_done ]] && external_complete; then
    echo "Both interim evaluation lanes are complete."
elif [[ -e $stop && ${SLURM_RESTART_COUNT:-0} -lt 16 ]]; then
    remaining=both
    if [[ -e $ashare_done ]]; then remaining=external; fi
    if external_complete; then remaining=ashare; fi
    if [[ $lane == both && $remaining != both ]] && next=$(sbatch --parsable --dependency="afterok:$SLURM_JOB_ID" \
        --nodes=1 --ntasks=1 --open-mode=append --output="$run/logs/%j.out" --error="$run/logs/%j.err" \
        "$code/scripts/m2_step2500_gb10.slurm" "$root" "$code" "$inputs" "$run" "$remaining"); then
        printf '%s\t%s\n' "${next%%;*}" "$remaining" > "$run/successor-$SLURM_JOB_ID"
        echo "Continued $remaining alone in Slurm job $next."
    else
        echo "Continuing $lane from its persisted predictions."
        scontrol requeue "$SLURM_JOB_ID"
    fi
else
    echo "Interim evaluation ended with an incomplete lane." >&2
    exit 1
fi

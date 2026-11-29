#!/bin/bash
#SBATCH --job-name=ashare-return-v1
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
output=$4
cd "$code"

if [[ ${5:-} == worker ]]; then
    stop=$6
    set +u
    source "$root/activate.sh"
    set -u
    headers="$root/cache/native-build/python-3.12.3-1ubuntu0.17-arm64/usr/include"
    export CPATH="$headers/python3.12:$headers:$headers/aarch64-linux-gnu/python3.12${CPATH:+:$CPATH}"
    export PYTHONPATH="$code/src${PYTHONPATH:+:$PYTHONPATH}"
    export PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false
    export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1

    run_model() {
        local model=$1
        shift
        if [[ ! -e $stop && ! -e $output/$model/complete.json ]]; then
            python -u scripts/infer_ashare_return_benchmark.py --root "$root" --inputs "$inputs" \
                --output "$output" --lock configs/benchmarks/ashare_return_v1.json \
                --model "$model" --stop "$stop" "$@"
        fi
    }

    if [[ $SLURM_NTASKS == 2 ]]; then
        run_model "m$SLURM_PROCID"
    else
        run_model m0 --priority-only
        run_model m1 --priority-only
        run_model m0
        run_model m1
    fi
    exit
fi

mkdir -p "$output/stops"
stop="$output/stops/$SLURM_JOB_ID.${SLURM_RESTART_COUNT:-0}"
trap 'touch "$stop"' USR1
export SLURM_EXPORT_ENV=ALL
srun --kill-on-bad-exit=1 --ntasks="$SLURM_NTASKS" --ntasks-per-node=1 --gres=gpu:1 \
    bash "$code/scripts/ashare_return_gb10.slurm" "$root" "$code" "$inputs" "$output" worker "$stop" &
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
if [[ -e $output/m0/complete.json && -e $output/m1/complete.json ]]; then
    echo "Both prediction ledgers are complete."
elif [[ -e $stop && ${SLURM_RESTART_COUNT:-0} -lt 16 ]]; then
    echo "Requeueing the same GB10 benchmark allocation from its durable prediction ledgers."
    scontrol requeue "$SLURM_JOB_ID"
else
    echo "Benchmark finished without both completion receipts. Inspect the prediction ledgers." >&2
    exit 1
fi

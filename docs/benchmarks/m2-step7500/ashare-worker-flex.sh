#!/bin/bash
# Final A-share lane inside the shared Slurm allocation.
set -euo pipefail
root=$1
code=$2
inputs=$3
run=$4
receipt=$5
commit=$6
stop=$7
ledger="$run/ashare/m2_step7500"
score="$run/ashare-score"
completion="$run/ashare-complete.json"
history="$run/ashare-history"
cd "$code"

set +u
source "$root/activate.sh"
set -u
headers="$root/cache/native-build/python-3.12.3-1ubuntu0.17-arm64/usr/include"
export CPATH="$headers/python3.12:$headers:$headers/aarch64-linux-gnu/python3.12${CPATH:+:$CPATH}"
export PYTHONPATH="$code/src:$run/dependencies${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1

if [[ -e $completion ]]; then
    exit 0
fi
if [[ ! -e $ledger/complete.json && ! -e $stop ]]; then
    entry=scripts/infer_m2_final_ashare.py
    if [[ ${KURUMI_STEP7500_EQUIVALENT_GPU:-0} == 1 ]]; then
        entry=scripts/ashare_equivalent_node.py
    fi
    python -u "$entry" --root "$root" --inputs "$inputs" \
        --output "$run/ashare" --lock configs/benchmarks/ashare_return_v1.json --model m2_step7500 \
        --receive-receipt "$receipt" --source-pin "$commit" --stop "$stop"
fi
if [[ -e $ledger/complete.json ]]; then
    test -s "$ledger/FIRST_PREDICTIONS.json"
    exec python -u scripts/score_m2_final_ashare.py --history "$history" --ledger "$ledger" \
        --output "$score" --completion "$completion" --receive-receipt "$receipt" --source-pin "$commit"
fi
[[ -e $stop ]]

#!/bin/bash
# Inside one Slurm task on GB10. Keep the previous benchmark inputs and runtime.
set -euo pipefail
root=$1
code=$2
inputs=$3
run=$4
stop=$5
receipt="$run/gb10_stage_received.json"
cd "$code"

if [[ -e $stop || -e $run/ashare/m2_step4800/complete.json ]]; then
    exit 0
fi
set +u
source "$root/activate.sh"
set -u
headers="$root/cache/native-build/python-3.12.3-1ubuntu0.17-arm64/usr/include"
export CPATH="$headers/python3.12:$headers:$headers/aarch64-linux-gnu/python3.12${CPATH:+:$CPATH}"
export PYTHONPATH="$code/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1

# The inherited inference stage order commits calibration, priority test, then remaining test.
exec python -u scripts/infer_ashare_return_benchmark.py --root "$root" --inputs "$inputs" \
    --output "$run/ashare" --lock configs/benchmarks/ashare_return_v1.json \
    --model m2_step4800 --interim-receipt "$receipt" --stop "$stop"

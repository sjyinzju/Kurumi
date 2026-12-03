#!/usr/bin/env bash
set -euo pipefail
umask 077
run=$1
code=$2
stage=$3
lane=$4
root=/home/shijunyu/kurumi-research
receipt="$stage/gb10-received.json"
test -s "$receipt"

case "$lane" in
    ashare) condition=GNA ;;
    external)
        bash "$(dirname "$0")/m3_gb10_lane-base.sh" "$run" "$code" "$stage" external
        [[ -s $stage/external-complete.json ]] || exit 0
        condition=G0
        ;;
    *) exit 2 ;;
esac

stop="$stage/stop-ashare-$SLURM_JOB_ID.${SLURM_RESTART_COUNT:-0}"
[[ ! -e $stop ]] || exit 0
exec 9>"$stage/ashare-$condition.lock"
flock -n 9
cd "$code"
set +u
source "$root/activate.sh"
set -u
headers="$root/cache/native-build/python-3.12.3-1ubuntu0.17-arm64/usr/include"
export CPATH="$headers/python3.12:$headers:$headers/aarch64-linux-gnu/python3.12${CPATH:+:$CPATH}"
export PYTHONPATH="$code/src:$root/runs/benchmarks/m2-final-20261128T073527Z/dependencies${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 TOKENIZERS_PARALLELISM=false
export OMP_NUM_THREADS=2 MKL_NUM_THREADS=2

holdout="$root/runs/benchmarks/ashare-return-v1/m0-m1-20261129/payload-d6a456d895f1/inputs"
runner=(python -u scripts/m3_gb10_ashare.py --root "$root" --run "$run" --receive-receipt "$receipt"
        --holdout-g0 "$holdout" --lock configs/benchmarks/ashare_return_v1.json --stop "$stop")
target="$stage/$condition"
if [[ ! -s $target/EVALUATION_COMPLETE.json ]]; then
    "${runner[@]}" --output "$target" --condition "$condition"
fi
[[ ! -e $stop ]] || exit 0
test -s "$target/EVALUATION_COMPLETE.json"

if [[ ${stage##*/} == step-00007500 ]]; then
    (
        if flock -n 7 && [[ ! -e $stop && ! -s $stage/M2-GNA/EVALUATION_COMPLETE.json ]]; then
            "${runner[@]}" --output "$stage/M2-GNA" --condition GNA \
                --m2-control "$root/runs/benchmarks/m2-step7500-20261130/gb10-received.json"
            [[ ! -e $stop ]] || exit 0
            test -s "$stage/M2-GNA/EVALUATION_COMPLETE.json"
        fi
    ) 7>"$stage/ashare-M2-GNA.lock"
fi
[[ ! -e $stop ]] || exit 0

exec 8>"$stage/ashare-complete.lock"
flock 8
[[ -s $stage/GNA/EVALUATION_COMPLETE.json && -s $stage/G0/EVALUATION_COMPLETE.json ]] || exit 0
if [[ ${stage##*/} == step-00007500 && ! -s $stage/M2-GNA/EVALUATION_COMPLETE.json ]]; then exit 0; fi
if [[ ! -s $stage/ashare-complete.json ]]; then
    python - "$receipt" "$stage/ashare-complete.json" <<'PY'
import json
from pathlib import Path
import sys
from kurumi.m1_model import write_json

source, output = map(Path, sys.argv[1:])
write_json(output, {"published": json.loads(source.read_bytes()), "conditions": ["GNA", "G0"]})
PY
fi

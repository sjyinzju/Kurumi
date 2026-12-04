#!/usr/bin/env bash
set -euo pipefail
umask 077
run=$1
code=$2
stage=$3
lane=$4
allocation_stage=${5:-"$stage"}
root=/home/shijunyu/kurumi-research
receipt="$stage/gb10-received.json"
test -s "$receipt"

prior="$run/stages/step-00002500"
next="$run/stages/step-00004800"
final="$run/stages/step-00007500"
restart=${SLURM_RESTART_COUNT:-0}
priority_external=false
if [[ $stage == "$next" && $allocation_stage == "$stage" &&
      -s $prior/ashare-complete.json && -s $prior/external-complete.json &&
      -s $final/gb10-received.json && ! -s $final/external-complete.json ]]; then
    priority_external=true
fi

case "$lane" in
    ashare)
        condition=GNA
        if $priority_external && [[ -s $stage/GNA/EVALUATION_COMPLETE.json ]]; then
            condition=G0
        fi
        ;;
    ashare-g0) condition=G0 ;;
    external)
        worker="$(dirname "$0")/m3_gb10_lane-base.sh"
        if $priority_external; then
            external_stop="$allocation_stage/stop-external-$SLURM_JOB_ID.$restart"
            [[ ! -e $external_stop ]] || exit 0
            printf 'Job %s restart %s is running step-00007500 external benchmarks\n' "$SLURM_JOB_ID" "$restart"
            bash "$worker" "$run" "$code" "$final" external "$external_stop" >> "$final/priority-external.log" 2>&1
            [[ -s $final/external-complete.json ]] || exit 0
        fi
        bash "$worker" "$run" "$code" "$stage" external
        [[ -s $stage/external-complete.json ]] || exit 0
        condition=G0
        ;;
    *) exit 2 ;;
esac

stop="$allocation_stage/stop-ashare-$SLURM_JOB_ID.$restart"
[[ ! -e $stop ]] || exit 0
exec 9>"$stage/ashare-$condition.lock"
flock -n 9 || exit 0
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

if [[ $lane == ashare && $condition == GNA && ! -s $stage/G0/EVALUATION_COMPLETE.json ]] &&
   { $priority_external || [[ $allocation_stage != "$stage" ]]; }; then
    exec 9>&-
    exec bash "$0" "$run" "$code" "$stage" ashare-g0 "$allocation_stage"
fi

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
if [[ ! -s $stage/GNA/EVALUATION_COMPLETE.json || ! -s $stage/G0/EVALUATION_COMPLETE.json ]]; then
    if [[ $stage == "$prior" && -s $next/gb10-received.json ]]; then
        next_lane=ashare
        if [[ -s $next/GNA/EVALUATION_COMPLETE.json ]]; then
            [[ ! -s $next/G0/EVALUATION_COMPLETE.json ]] || exit 0
            next_lane=ashare-g0
        fi
        printf 'Job %s restart %s is continuing step-00004800 on its available node\n' "$SLURM_JOB_ID" "$restart"
        exec 8>&- 9>&-
        if ! bash "$0" "$run" "$code" "$next" "$next_lane" "$allocation_stage" >> "$next/borrowed-ashare.log" 2>&1; then
            printf 'Job %s will retry the remaining step-00004800 work in its own allocation\n' "$SLURM_JOB_ID" >&2
        fi
    fi
    exit 0
fi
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
if [[ $stage == "$prior" ]]; then touch -- "$stop"; fi

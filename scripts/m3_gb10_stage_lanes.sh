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

prior="$run/stages/step-00002500"
final="$run/stages/step-00007500"
restart=${SLURM_RESTART_COUNT:-0}
priority_external=false
if [[ ( ${stage##*/} == step-00004800 || $stage == "$final" ) &&
      -s $prior/ashare-complete.json && -s $prior/external-complete.json &&
      -s $final/gb10-received.json && ! -s $final/external-complete.json ]]; then
    priority_external=true
fi
worker="$(dirname "$0")/m3_gb10_lane-base.sh"

if $priority_external && [[ $lane == ashare || $lane == external ]]; then
    shard=alphafin-pi
    if [[ $lane == external ]]; then shard=bigdata-acl; fi
    external_stop="$stage/stop-external-$SLURM_JOB_ID.$restart"
    [[ ! -e $external_stop ]] || exit 0
    printf 'Job %s restart %s is running step-00007500 %s\n' "$SLURM_JOB_ID" "$restart" "$shard"
    bash "$worker" "$run" "$code" "$final" external "$external_stop" "$shard"
    [[ ! -e $external_stop ]] || exit 0
    test -s "$final/external-$shard-complete.json"
    if [[ -s $final/external-bigdata-acl-complete.json && -s $final/external-alphafin-pi-complete.json ]]; then
        (
            flock 7
            [[ -s $final/external-complete.json || -e $external_stop ]] ||
                bash "$worker" "$run" "$code" "$final" external "$external_stop"
        ) 7>"$final/external-finalize.lock"
    fi
fi

case "$lane" in
    ashare)
        condition=GNA
        if $priority_external && [[ -s $stage/GNA/EVALUATION_COMPLETE.json ]]; then
            condition=G0
        fi
        ;;
    ashare-g0) condition=G0 ;;
    test-tail)
        [[ $stage == "$prior" && -s $stage/G0/EVALUATION_COMPLETE.json && ! -s $stage/GNA/EVALUATION_COMPLETE.json ]] || exit 0
        restart=$6
        export SLURM_RESTART_COUNT=$restart
        condition=GNA
        ;;
    external)
        bash "$worker" "$run" "$code" "$stage" external
        [[ -s $stage/external-complete.json ]] || exit 0
        condition=G0
        ;;
    *) exit 2 ;;
esac

stop="$stage/stop-ashare-$SLURM_JOB_ID.$restart"
[[ ! -e $stop ]] || exit 0
lock="$stage/ashare-$condition.lock"
if [[ $lane == test-tail ]]; then lock="$stage/ashare-G0.lock"; fi
exec 9>"$lock"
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
if [[ $lane == test-tail ]]; then
    "${runner[@]}" --output "$target" --condition GNA --test-tail-begin "$5"
    exit 0
fi
if [[ ! -s $target/EVALUATION_COMPLETE.json ]]; then
    "${runner[@]}" --output "$target" --condition "$condition"
fi
[[ ! -e $stop ]] || exit 0
test -s "$target/EVALUATION_COMPLETE.json"

if $priority_external && [[ $lane == ashare && $condition == GNA && ! -s $stage/G0/EVALUATION_COMPLETE.json ]]; then
    exec 9>&-
    exec bash "$0" "$run" "$code" "$stage" ashare-g0
fi

if [[ ${stage##*/} == step-00004800 && $condition == G0 && ! -s $stage/GNA/EVALUATION_COMPLETE.json ]]; then
    if ! "${runner[@]}" --output "$stage/GNA" --condition GNA --test-tail-auto; then
        printf '%s\n' 'The primary GNA worker will finish the remaining test packs' >&2
    fi
    [[ ! -e $stop ]] || exit 0
fi

control="$stage/M2-GNA"
if [[ ${stage##*/} == step-00007500 ]]; then
    reference=("${runner[@]}" --output "$control" --condition GNA
               --m2-control "$root/runs/benchmarks/m2-step7500-20261130/gb10-received.json")
    if [[ ! -s $control/EVALUATION_COMPLETE.json ]]; then
        for cohort in holdout validation; do
            result="$control/validation/metrics.json"
            if [[ $cohort == holdout ]]; then result="$control/holdout/scores.json"; fi
            [[ ! -s $result ]] || continue
            (
                if flock -n 7 && [[ ! -e $stop && ! -s $result ]]; then
                    "${reference[@]}" --m2-control-cohort "$cohort"
                    [[ -e $stop ]] || test -s "$result"
                fi
            ) 7>"$stage/ashare-M2-GNA-$cohort.lock"
            [[ ! -e $stop ]] || exit 0
        done
        if [[ -s $control/validation/metrics.json && ! -s $control/holdout/scores.json ]]; then
            if ! "${reference[@]}" --test-tail-auto; then
                printf '%s\n' 'The primary M2 control worker will finish the remaining test packs' >&2
            fi
            [[ ! -e $stop ]] || exit 0
        fi
    fi
fi
[[ ! -e $stop ]] || exit 0

exec 8>"$stage/ashare-complete.lock"
flock 8
[[ -s $stage/GNA/EVALUATION_COMPLETE.json && -s $stage/G0/EVALUATION_COMPLETE.json ]] || exit 0
if [[ ${stage##*/} == step-00007500 && ! -s $control/EVALUATION_COMPLETE.json ]]; then
    [[ -s $control/validation/metrics.json && -s $control/holdout/scores.json ]] || exit 0
    "${reference[@]}"
    [[ ! -e $stop ]] || exit 0
    test -s "$control/EVALUATION_COMPLETE.json"
fi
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

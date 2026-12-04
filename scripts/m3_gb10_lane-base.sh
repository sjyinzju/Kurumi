#!/usr/bin/env bash
set -euo pipefail
umask 077
run=$1
code=$2
stage=$3
lane=$4
shard=${6:-}
root=/home/shijunyu/kurumi-research
step=${stage##*/}
receipt=$stage/gb10-received.json
test -s "$receipt"
case "$step:$lane" in
    step-00002500:ashare|step-00004800:ashare|step-00007500:ashare|step-00002500:external|step-00004800:external|step-00007500:external) ;;
    *) exit 2 ;;
esac

stop=${5:-"$stage/stop-$lane-$SLURM_JOB_ID.${SLURM_RESTART_COUNT:-0}"}
completion=$stage/$lane-complete.json
[[ ! -s $completion ]] || exit 0
lock="$stage/$lane.lock"
if [[ -n $shard ]]; then
    case "$step:$lane:$shard" in
        step-00007500:external:bigdata-acl|step-00007500:external:alphafin-pi) ;;
        *) exit 2 ;;
    esac
    [[ ! -s $stage/external-$shard-complete.json && ! -e $stop ]] || exit 0
    lock="$stage/external-$shard.lock"
fi
exec 9>"$lock"
flock -n 9
trap 'touch -- "$stop"' USR1
cd "$code"
set +u
source "$root/activate.sh"
set -u
headers="$root/cache/native-build/python-3.12.3-1ubuntu0.17-arm64/usr/include"
export CPATH="$headers/python3.12:$headers:$headers/aarch64-linux-gnu/python3.12${CPATH:+:$CPATH}"
export PYTHONPATH="$code/src:$root/runs/benchmarks/m2-final-20261128T073527Z/dependencies${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 TOKENIZERS_PARALLELISM=false
export OMP_NUM_THREADS=2 MKL_NUM_THREADS=2

if [[ -n $shard ]]; then
    export PYTHONPATH="$code/scripts:$PYTHONPATH"
    exec python -u "$(dirname "$0")/m3_gb10_external_shard.py" --runtime "$stage/runtime.toml" \
        --receipt "$receipt" --lane "$shard" --stop "$stop"
fi

if [[ $lane == ashare ]]; then
    (
        holdout="$root/runs/benchmarks/ashare-return-v1/m0-m1-20261129/payload-d6a456d895f1/inputs"
        for condition in GNA G0; do
            target="$stage/$condition"
            [[ ! -e $stop ]] || exit 0
            if [[ ! -s $target/EVALUATION_COMPLETE.json ]]; then
                python -u scripts/m3_gb10_ashare.py --root "$root" --run "$run" --receive-receipt "$receipt" \
                    --holdout-g0 "$holdout" --lock configs/benchmarks/ashare_return_v1.json \
                    --output "$target" --stop "$stop" --condition "$condition"
            fi
        done
        [[ -s $stage/G0/EVALUATION_COMPLETE.json && -s $stage/GNA/EVALUATION_COMPLETE.json ]] || exit 0
        if [[ $step == step-00007500 && ! -s $stage/M2-GNA/EVALUATION_COMPLETE.json && ! -e $stop ]]; then
            python -u scripts/m3_gb10_ashare.py --root "$root" --run "$run" --receive-receipt "$receipt" \
                --holdout-g0 "$holdout" --lock configs/benchmarks/ashare_return_v1.json \
                --output "$stage/M2-GNA" --stop "$stop" --condition GNA \
                --m2-control "$root/runs/benchmarks/m2-step7500-20261130/gb10-received.json"
        fi
        if [[ $step == step-00007500 ]]; then test -s "$stage/M2-GNA/EVALUATION_COMPLETE.json" || exit 0; fi
        python - "$receipt" "$completion" <<'PY'
import json
from pathlib import Path
import sys
from kurumi.m1_model import write_json

source, destination = map(Path, sys.argv[1:])
write_json(destination, {'published': json.loads(source.read_bytes()), 'conditions': ['GNA', 'G0']})
PY
    ) &
else
    (
        eval_id="${run##*/}-$step"
        output="$stage/external/karpo-m3/$eval_id"
        python -u scripts/run_benchmarks.py run --runtime "$stage/runtime.toml" --run-id "$eval_id" \
            --gb10-receipt "$receipt" --stop-file "$stop"
        [[ -s $output/summary.csv && -s $output/pi_round2_full/metrics.json ]] || exit 0
        python -u scripts/m2_step7500_pi.py "$output/pi_round2_full" --model karpo-m3
        python - "$receipt" "$output/run_manifest.json" "$completion" <<'PY'
import json
import os
from pathlib import Path
import sys
from kurumi.m1_model import write_json

receipt, manifest, destination = map(Path, sys.argv[1:])
source, result = json.loads(receipt.read_bytes()), json.loads(manifest.read_bytes())
if result['state'] != 'COMPLETE' or result['identity']['model']['published'] != source:
    raise SystemExit('Incomplete external benchmark or product identity changed')
write_json(destination, {'published': source, 'coverage': result['coverage'],
                         'slurm_job_id': int(os.environ['SLURM_JOB_ID'])})
PY
    ) &
fi
pid=$!
while :; do
    rc=0
    wait "$pid" || rc=$?
    if [[ $rc -eq 138 && -e $stop ]] && kill -0 "$pid" 2>/dev/null; then continue; fi
    break
done
if [[ -s $completion ]]; then exit 0; fi
if [[ -e $stop && ${SLURM_RESTART_COUNT:-0} -lt 8 && $rc -eq 0 ]]; then
    if [[ ${KURUMI_M3_PARENT_OWNS_REQUEUE:-0} == 1 ]]; then exit 0; fi
    scontrol requeue "$SLURM_JOB_ID"
else
    exit "$((rc ? rc : 1))"
fi

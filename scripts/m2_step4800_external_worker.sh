#!/bin/bash
set -euo pipefail
if [[ $# -ne 5 ]]; then
    echo "Usage: $0 ROOT CODE INPUTS RUN STOP" >&2
    exit 2
fi
root="$1"
code="$2"
run="$4"
stop="$5"
cd "$code"

set +u
source "$root/activate.sh"
set -u
headers="$root/cache/native-build/python-3.12.3-1ubuntu0.17-arm64/usr/include"
if [[ -f "$headers/python3.12/Python.h" ]]; then
    export CPATH="$headers/python3.12:$headers/aarch64-linux-gnu/python3.12${CPATH:+:$CPATH}"
fi
export PYTHONPATH="$code/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 TOKENIZERS_PARALLELISM=false
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1

receipt="$run/gb10_stage_received.json"
runtime="$run/external.runtime.toml"
pending="$(mktemp "$run/.external.runtime.XXXXXX")"
trap 'rm -f -- "$pending"' EXIT
cat > "$pending" <<EOF
[paths]
repository_root = "$code"
python_executable = "$root/.venv/bin/python"
model_dir = "$root/models/karpo-decision-31B"
data_root = "$root/data/benchmarks/v1"
run_root = "$run/external"

[model]
key = "karpo-m2"
repo_id = "MachinePulseAI/karpo-decision-31B"
revision = "b8e6fd7463cea8662c556d6257955d7ef9c10d19"
checkpoint_role = "original_unmodified"
provenance_manifest = "$root/runs/setup/model-manifest.json"

[runtime]
device = "cuda:0"

[m2]
frozen_manifest = "$run/model/manifest.json"
m0_run = "$root/runs/benchmarks/v1/karpo-m0/m0-20261125T034500Z"
EOF
if [[ -f "$runtime" ]]; then
    cmp -s -- "$runtime" "$pending" || {
        echo "Step 4800 external runtime changed. Preserve the prior result directory." >&2
        exit 1
    }
else
    mv -- "$pending" "$runtime"
fi
rm -f -- "$pending"
trap - EXIT

if [[ -e "$stop" ]]; then
    exit 0
fi
exec python -u scripts/run_benchmarks.py run --runtime "$runtime" \
    --run-id m2-step4800-20261129 --interim-receipt "$receipt" --stop-file "$stop"

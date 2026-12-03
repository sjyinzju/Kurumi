#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 3 || ( $1 != profile && $1 != train ) ]]; then
    echo "Usage: $0 {profile|train} REMOTE_ROOT RUN_ID" >&2
    exit 2
fi

mode=$1
root=$(realpath "$2")
run=$3
stage=${KURUMI_TRAIN_STAGE:-m2}
[[ "$stage" == m2 || "$stage" == m3 ]]
[[ "$run" =~ ^${stage}-a1004-[0-9]{8}T[0-9]{6}Z$ ]]
code=$(cd -- "$(dirname -- "$0")/.." && pwd)
bundle="$root/data/m2-v3-60k-ready"
base="$root/assets/karpo-decision-31B"
m1="$root/assets/m1-epoch1"
python="$root/env/train/bin/python"
execution="$code/configs/training/m2_a1004_execution.json"
controls="$root/control/$run"
mkdir -p "$controls"
exec 9>"$controls/gpu.lock"
flock -n 9
extra=()
env_record="$root/ops/m2-environment.txt"
if [[ "$stage" == m3 ]]; then
    bundle="$root/data/kurumi-m3-train-60k-ready"
    execution="$controls/execution.json"
    if [[ "$mode" == profile || ! -f "$execution" ]]; then
        cp "$code/configs/training/m3_a1004_execution.json" "$execution"
    fi
    extra+=(--initializer-reference "$root/ops/m1-reference")
    env_record="$root/ops/train-environment.txt"
fi

export PYTHONPATH="$code/src:$bundle/vendor/karpo-decision/src"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export OMP_NUM_THREADS=2 MKL_NUM_THREADS=2
export TORCHINDUCTOR_CACHE_DIR="$root/cache/inductor"
export TORCH_NCCL_ASYNC_ERROR_HANDLING=1

commit=$(cat "$code/.${stage}-code-commit")
[[ "$commit" =~ ^[a-f0-9]{40}$ ]]
common=(
    --data-config "$bundle/training.json"
    --view "$bundle/native.sqlite"
    --model "$base"
    --provenance "$m1/base-model-manifest.json"
    --m1-frozen "$m1/manifest.json"
    --environment "$env_record"
    --code-commit "$commit"
    "${extra[@]}"
)
torchrun=("$python" -u -m torch.distributed.run --standalone --nnodes=1 --nproc_per_node=4)
trainer="$code/scripts/train_cn_m2_fsdp2.py"
if [[ "$mode" == profile ]]; then
    profiles="$root/runs/${stage}-profile/$run"
    mkdir -p "$profiles"
    if ! grep -Fxq "FSDP2 averaged gradient and global clipping match the eight-original reference" \
            "$controls/gradient-check.log" 2>/dev/null; then
        "${torchrun[@]}" "$code/scripts/check_m2_fsdp2_norm.py" > "$controls/gradient-check.log" 2>&1
    fi
    cases=(keep-0 keep-4 keep-2)
    if [[ "$stage" == m3 ]]; then
        "$python" - "$execution" "$controls" <<'PY' > "$controls/profile-cases"
import json
import sys
from pathlib import Path

execution = json.loads(Path(sys.argv[1]).read_bytes())
controls = Path(sys.argv[2])
for name, trial in execution["performance"]["profile_cases"].items():
    settings = execution | {"distributed": execution["distributed"] | trial.get("distributed", {})}
    (controls / f"execution-{name}.json").write_text(json.dumps(settings, indent=2) + "\n")
    print(name)
PY
        mapfile -t cases < "$controls/profile-cases"
    fi
    for trial_name in "${cases[@]}"; do
        output="$profiles/$trial_name"
        keep=${trial_name#keep-}
        trial_execution="$execution"
        [[ ! -f "$output/profile.json" ]] || continue
        if [[ -d "$output" ]]; then
            mv -- "$output" "$output.incomplete-$(date -u +%Y%m%dT%H%M%SZ)"
        fi
        entry=("$trainer")
        trial=()
        deadline=()
        if [[ "$stage" == m3 ]]; then
            keep=$("$python" -c 'import json,sys; print(json.load(open(sys.argv[1]))["performance"]["profile_cases"][sys.argv[2]]["keep"])' \
                "$execution" "$trial_name")
            trial_execution="$controls/execution-$trial_name.json"
            trial=(--warmup-updates 2 --profile-updates 12 --profile-checkpoint --profile-enforce-headroom)
            deadline=(timeout --signal=TERM --kill-after=60s 12m)
            if [[ "$trial_name" == keep-0 && "${KURUMI_PROFILE_TRACE:-1}" == 1 ]]; then
                entry=("$code/scripts/profile_m2_a1004.py" --trace-dir "$profiles/baseline-trace" --trace-update 2 --)
            fi
        fi
        if ! "${deadline[@]}" "${torchrun[@]}" "${entry[@]}" "${common[@]}" "${trial[@]}" \
                --execution-config "$trial_execution" --profile-keep "$keep" --output "$output" \
                > "$controls/profile-${trial_name#keep-}.log" 2>&1; then
            printf '%s\n' "profile $trial_name failed: $controls/profile-${trial_name#keep-}.log" >&2
            [[ "$trial_name" != keep-0 ]] || exit 1
        fi
    done
    if [[ "$stage" == m3 ]]; then
        printf '0\n' > "$controls/profile-exit"
        "$python" "$code/scripts/select_m2_a1004_profile.py" \
            --execution "$execution" --profiles "$profiles" --profile-exit "$controls/profile-exit" \
            --gradient-log "$controls/gradient-check.log" --gb10-reference "$root/ops/m1-reference/reference.json" \
            --evidence "$controls/profile-evidence.json"
    fi
else
    output="$root/runs/$stage/$run"
    args=()
    [[ ! -d "$output" ]] || args+=(--resume)
    if [[ "$stage" == m3 && -n "${KURUMI_ADOPT_EXECUTION_STEP:-}" ]]; then
        args+=(--adopt-execution "$KURUMI_ADOPT_EXECUTION_STEP")
    fi
    "${torchrun[@]}" "$trainer" "${common[@]}" --execution-config "$execution" --output "$output" \
        --profile-evidence "$controls/profile-evidence.json" "${args[@]}"
fi

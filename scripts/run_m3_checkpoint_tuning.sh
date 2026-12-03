#!/usr/bin/env bash
set -euo pipefail
umask 077

root=$(realpath "$1")
run=$2
candidate=$3
existing_profiles=${4:-}
measured_source=${5:-}
earlier_seconds=${6:-0}
[[ "$run" =~ ^m3-a1004-[0-9]{8}T[0-9]{6}Z$ && "$candidate" =~ ^[a-f0-9]{40}$ ]]
control="$root/control/$run"
formal="$root/runs/m3/$run"
code="$root/code/$candidate"
trial="$root/runs/m3-profile/$run/checkpoint-${candidate:0:12}"
result="$control/checkpoint-tuning-${candidate:0:12}"
old=$(<"$control/active-code-commit")
old_code="$root/code/$old"
bundle="$root/data/kurumi-m3-train-60k-ready"
base="$root/assets/karpo-decision-31B"
m1="$root/assets/m1-epoch1"
python="$root/env/train/bin/python"
test "$(<"$code/.m3-code-commit")" = "$candidate"
test ! -e "$trial"
test ! -e "$formal/TRAINING_COMPLETE.json"
if [[ -n "$existing_profiles" ]]; then
    existing_profiles=$(realpath -e "$existing_profiles")
    measured_source=$(realpath -e "$measured_source")
    [[ "$existing_profiles" == "$root/runs/m3-profile/$run/"* ]]
    [[ "$measured_source" == "$formal/checkpoints/step-"* ]]
    [[ "$earlier_seconds" =~ ^[0-9]+$ ]]
    test -s "$existing_profiles/reference/profile.json"
    test -s "$existing_profiles/overlap-only/profile.json"
fi
mkdir "$result"
cp "$control/execution.json" "$result/original-execution.json"
cp "$control/profile-evidence.json" "$result/original-evidence.json"

export KURUMI_TRAIN_STAGE=m3
export PYTHONPATH="$code/src:$bundle/vendor/karpo-decision/src"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 OMP_NUM_THREADS=2 MKL_NUM_THREADS=2
export TORCH_NCCL_ASYNC_ERROR_HANDLING=1 TORCHINDUCTOR_CACHE_DIR="$root/cache/inductor"

status() {
    printf '%s\n' "$1" > "$control/supervisor.status"
}

launch() {
    local commit=$1
    printf '%s\n' "$commit" > "$control/active-code-commit.new"
    mv "$control/active-code-commit.new" "$control/active-code-commit"
    status TRAINING
    bash "$root/code/$commit/scripts/run_m2_a1004.sh" train "$root" "$run"
}

restore_original_config() {
    cp "$result/original-execution.json" "$control/execution.json"
    cp "$result/original-evidence.json" "$control/profile-evidence.json"
    unset KURUMI_ADOPT_EXECUTION_STEP
}

recover() {
    trap - EXIT
    if [[ -e "$formal/TRAINING_COMPLETE.json" ]]; then
        status TRAINING_COMPLETE
        return
    fi
    restore_original_config
    launch "$old"
    test -s "$formal/TRAINING_COMPLETE.json"
    status TRAINING_COMPLETE
}

paused_at=$(date +%s)
python3 - "$old_code/scripts/train_cn_m2_fsdp2.py" "$formal" <<'PY'
import os
import signal
import sys
from pathlib import Path

trainer, formal = map(os.fsencode, sys.argv[1:])
matches = []
for process in Path("/proc").glob("[0-9]*"):
    try:
        command = (process / "cmdline").read_bytes().split(bytes([0]))
        if trainer in command and formal in command and b"torch.distributed.run" not in command:
            if b"RANK=0" in (process / "environ").read_bytes().split(bytes([0])):
                matches.append(int(process.name))
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        continue
if len(matches) != 1:
    raise SystemExit(f"Expected exactly one current M3 training rank zero, found {matches}")
os.kill(matches[0], signal.SIGTERM)
print(f"Requested a checkpoint and stop from formal M3 rank zero {matches[0]}", flush=True)
PY
trap recover EXIT
status SAVING_FOR_CHECKPOINT_PROFILE
flock -w 180 "$control/gpu.lock" true
read -r source_step source < <(python3 - "$formal" "$paused_at" <<'PY'
import json
import sys
from pathlib import Path
p = Path(sys.argv[1])
pointer = json.loads((p / "last.json").read_bytes())
source = (p / pointer["path"]).resolve()
ready = source / "READY.json"
assert source.parent == p / "checkpoints" and ready.stat().st_mtime >= int(sys.argv[2])
assert json.loads(ready.read_bytes()) == {"step": pointer["step"], "run_id": p.name}
print(pointer["step"], source)
PY
)

verification=()
if [[ -n "$existing_profiles" ]]; then
    status VERIFYING_MEASURED_OVERLAP
    trial="$existing_profiles"
    verification=(--measured-source "$measured_source" --earlier-seconds "$earlier_seconds")
else
    status PROFILING_FROM_CHECKPOINT
    flock -w 30 "$control/gpu.lock" timeout --signal=TERM --kill-after=30s 12m \
        "$python" -u -m torch.distributed.run --standalone --nnodes=1 --nproc_per_node=4 \
        "$code/scripts/profile_m2_a1004.py" --trace-dir "$result/trace" --trace-update 3 -- \
        --data-config "$bundle/training.json" --view "$bundle/native.sqlite" \
        --execution-config "$result/original-execution.json" --model "$base" \
        --provenance "$m1/base-model-manifest.json" --m1-frozen "$m1/manifest.json" \
        --initializer-reference "$root/ops/m1-reference" --environment "$root/ops/train-environment.txt" \
        --code-commit "$candidate" --output "$trial" --m3-profile-source "$source" \
        --profile-keep 0 --warmup-updates 3 --profile-updates 8 --profile-enforce-headroom \
        > "$result/profile.log" 2>&1 || true
fi

python3 "$code/scripts/select_m3_checkpoint_profile.py" --profiles "$trial" --source "$source" \
    --old-evidence "$result/original-evidence.json" --formal "$formal" --output "$result" \
    --target-code "$candidate" --paused-at "$paused_at" "${verification[@]}"
cat "$result/decision.json"
provenance="$formal/provenance/checkpoint-tuning-${candidate:0:12}"
mkdir "$provenance"
cp "$result/decision.json" "$provenance/"
for rank in 0 1 2 3; do
    if [[ -s "$result/trace/rank-$rank.json" ]]; then
        cp "$result/trace/rank-$rank.json" "$provenance/trace-rank-$rank.json"
    fi
done
if [[ ! -s "$result/execution.json" ]]; then
    exit 0
fi

cp "$result/execution.json" "$control/execution.json"
cp "$result/profile-evidence.json" "$control/profile-evidence.json"
export KURUMI_ADOPT_EXECUTION_STEP="$source_step"
trap - EXIT
if launch "$candidate" && [[ -s "$formal/TRAINING_COMPLETE.json" ]]; then
    status TRAINING_COMPLETE
    exit 0
fi
unset KURUMI_ADOPT_EXECUTION_STEP
restored_code=$(python3 - "$formal" "$result" <<'PY'
import json
import sys
from pathlib import Path
p, result = map(Path, sys.argv[1:])
last = json.loads((p / "last.json").read_bytes())
step = last["step"]
log = p / "logs/training.jsonl"
lines = log.read_bytes().splitlines(keepends=True)
kept = []
for line in lines:
    record = json.loads(line)
    if record["kind"] != "training" or record["step"] <= step:
        kept.append(line)
if kept != lines:
    (result / "uncommitted-training-tail.jsonl").write_bytes(b"".join(line for line in lines if line not in kept))
    updated = log.with_suffix(".resume")
    updated.write_bytes(b"".join(kept))
    updated.replace(log)
print(json.loads((p / last["path"] / "meta.json").read_bytes())["identity"]["code_commit"])
PY
)
if [[ "$restored_code" == "$old" ]]; then
    if [[ -d "$formal/provenance/execution-transition" ]]; then
        mv "$formal/provenance/execution-transition" "$result/failed-adoption"
    fi
    recover
else
    test "$restored_code" = "$candidate"
    launch "$candidate"
    test -s "$formal/TRAINING_COMPLETE.json"
    status TRAINING_COMPLETE
fi

#!/bin/bash
#SBATCH --partition=gpu
#SBATCH --gres=gpu:1
#SBATCH --nodes=2
#SBATCH --ntasks-per-node=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=112G
#SBATCH --time=04:00:00
#SBATCH -o cpt-%j.log
#SBATCH --job-name=kurumi-g0-cpt
#SBATCH --no-requeue
set -eo pipefail
umask 077
source "$CPT_ENV"
cd "$SLURM_SUBMIT_DIR"
export PYTHONPATH="$PWD/src" HF_HUB_OFFLINE=1 OMP_NUM_THREADS=4
export MASTER_ADDR=$(scontrol show hostnames "$SLURM_JOB_NODELIST" | head -1)
export MASTER_PORT=$((19000+SLURM_JOB_ID%10000))
export SLURM_JOB_END_TIME=${SLURM_JOB_END_TIME:-$(($(date +%s)+14300))}
export PYTORCH_ALLOC_CONF=expandable_segments:True
module=src/kurumi/backbone
test -s "$CPT_ROOT/tokens/ready.json"
test -s "$CPT_ROOT/G0/verified"
test -n "$CPT_COMMIT"
exec 9>"$CPT_ROOT/run.lock"
flock -n 9
srun --kill-on-bad-exit=1 python -u -m kurumi.backbone.train
state=$(python -c 'import json,sys
r=json.load(open(sys.argv[1]))
assert r["job"]==sys.argv[2]
print("complete" if r["done"] else "continue")' "$CPT_ROOT/run/result.json" "$SLURM_JOB_ID")
if [[ $state == continue ]]; then
    test "${1:-0}" -lt 1500
    unset SLURM_JOB_END_TIME
    sbatch --dependency="afterok:$SLURM_JOB_ID" --kill-on-invalid-dep=yes "$module/cpt.sbatch" "$((${1:-0}+1))"
fi

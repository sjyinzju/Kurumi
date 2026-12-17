#!/bin/bash
#SBATCH --partition=gpu
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=105G
#SBATCH --job-name=kurumi-g0-cpt
#SBATCH --no-requeue
set -eo pipefail
umask 077
source "$CPT_ENV"
cd "$SLURM_SUBMIT_DIR"
export PYTHONPATH="$PWD/src" HF_HUB_OFFLINE=1
module=src/kurumi/backbone
exec python -u -m kurumi.backbone.train --root "$G0_DIR" --corpus "$CPT_CORPUS" \
    --output "$CPT_OUTPUT" --commit "$CPT_COMMIT" --config "$module/g0.json" "$@"

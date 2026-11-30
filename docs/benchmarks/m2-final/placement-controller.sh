#!/bin/bash
set -euo pipefail
root="$(dirname -- "$2")"
eval_id="$4"
dual="$root/runs/benchmarks/m2-final-${eval_id#m2-eval-}"
if [[ "$SLURM_JOB_NUM_NODES" -eq 2 ]]; then
    mapfile -t nodes < <(scontrol show hostnames "$SLURM_JOB_NODELIST")
    [[ ${#nodes[@]} -eq 2 ]]
    ashare=pgx04
    external=
    for node in "${nodes[@]}"; do
        if [[ "$node" != "$ashare" ]]; then external="$node"; fi
    done
    [[ " ${nodes[*]} " == *" $ashare "* && -n "$external" ]]
    export SLURM_HOSTFILE="$dual/stops/${SLURM_JOB_ID}.${SLURM_RESTART_COUNT:-0}.hosts"
    printf '%s\n' "$ashare" "$external" > "$SLURM_HOSTFILE"
    export SLURM_DISTRIBUTION=arbitrary
    printf '%s resumed placement job=%s ashare=%s external=%s\n' \
        "$(date -u --iso-8601=seconds)" "$SLURM_JOB_ID" "$ashare" "$external"
fi
exec bash "$dual/incoming/single-or-dual-pre-placement.sh" "$@"

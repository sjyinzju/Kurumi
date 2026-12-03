#!/usr/bin/env bash
set -euo pipefail
umask 077
run=$1
code=$2
stage=$3
worker=$4
test -s "$stage/gb10-received.json"
test -s "$worker"

restart=${SLURM_RESTART_COUNT:-0}
ashare_stop="$stage/stop-ashare-$SLURM_JOB_ID.$restart"
external_stop="$stage/stop-external-$SLURM_JOB_ID.$restart"
trap 'touch -- "$ashare_stop" "$external_stop"' USR1
export KURUMI_M3_PARENT_OWNS_REQUEUE=1

log="$run/logs/$SLURM_JOB_NAME-$SLURM_JOB_ID"
srun --kill-on-bad-exit=0 --nodes=2 --ntasks=2 --ntasks-per-node=1 --gres=gpu:1 \
    --output="$log.%t.out" --error="$log.%t.err" bash -c '
    case "$SLURM_PROCID" in
        0) lane=ashare ;;
        1) lane=external ;;
        *) exit 2 ;;
    esac
    exec bash "$1" "$2" "$3" "$4" "$lane"
' worker "$worker" "$run" "$code" "$stage" &
process=$!
while :; do
    rc=0
    wait "$process" || rc=$?
    if [[ $rc -eq 138 && -e $ashare_stop ]] && kill -0 "$process" 2>/dev/null; then continue; fi
    break
done
if [[ -s $stage/ashare-complete.json && -s $stage/external-complete.json ]]; then exit 0; fi
if [[ -e $ashare_stop && $restart -lt 8 && $rc -eq 0 ]]; then
    scontrol requeue "$SLURM_JOB_ID"
else
    exit "$((rc ? rc : 1))"
fi

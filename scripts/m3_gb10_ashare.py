#!/usr/bin/env python
"""Run the fixed M3 validation and A-share v1 evaluation from a published stage."""

import argparse
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import MethodType

import numpy as np
import pyarrow.parquet as pq
import torch
from scipy.special import log_softmax
from torch.nn import functional as F

import infer_m2_final_ashare as runner
from infer_m2_final_validation import MASK_COUNTS, ORDER_SHA
from kurumi.cn_efficiency_data_v2 import CLASSES, file_sha
from kurumi.m1_model import LoRALinear, load_frozen, write_json
from kurumi.numeric_math import HORIZONS
from m3_gb10_identity import match_base, receive
from score_ashare_return_benchmark import collect, fit_temperatures, metrics_rows, save_predictions


def read(path):
    return json.loads(path.read_bytes())


def run_inference(args, folder, view, stages, lock, files, *, identity_loader, cohorts=runner.STAGES):
    hardware = runner.hardware
    if args.m2_control:
        profile = folder / 'profile.json'
        ledger = folder / 'predictions.sqlite'
        recorded = None
        if profile.is_file():
            recorded = read(profile)['identity']['runtime']
        elif ledger.is_file():
            with closing(sqlite3.connect(ledger.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='identity' AND type='table'").fetchone():
                    row = db.execute('SELECT data FROM identity').fetchone()
                    if row:
                        recorded = json.loads(row[0])['runtime']
        if recorded is not None:
            runtime = hardware()
            capacity = recorded['memory_bytes']
            # GB10 nodes can report slightly different unified memory sizes.
            if (runtime != recorded and abs(runtime['memory_bytes'] - capacity) <= (1 << 20)
                    and (runtime | {'memory_bytes': capacity}) == recorded):
                runner.log('gb10_memory_reporting', observed_bytes=runtime['memory_bytes'], recorded_bytes=capacity)
                runtime = recorded
            runner.hardware = lambda: runtime
    try:
        runner.infer(args, folder, view, stages, lock, files, cohorts=cohorts, identity_loader=identity_loader)
    finally:
        runner.hardware = hardware


def load_m3(root, model, lock, view, receipt_path, pin):
    base, _, original = runner.load_identity(root, 'm0', lock, view, None, None)
    frozen, receipt = receive(receipt_path)
    if receipt['model_commit'] != pin or model != f"m3-step-{receipt['step']:08d}":
        raise ValueError('The scheduled checkpoint differs from its published commit')
    match_base(frozen, original, original['native_revision'], view.manifest['native_source_files_sha256'])
    original['published'] = receipt
    return base, frozen, original


def load_frozen_with_cached_lora(base, frozen, device):
    checkpoint = load_frozen(base, frozen, device)

    def forward(module, x):
        if x.dtype != torch.bfloat16:
            return LoRALinear.forward(module, x)
        update = F.linear(F.linear(x, module.cached_A_bf16), module.cached_B_bf16)
        return module.base(x) + update * module.scale

    for module in checkpoint.backbone.modules():
        if isinstance(module, LoRALinear):
            module.register_buffer('cached_A_bf16', module.A.detach().to(torch.bfloat16), persistent=False)
            module.register_buffer('cached_B_bf16', module.B.detach().to(torch.bfloat16), persistent=False)
            module.forward = MethodType(forward, module)
    runner.log('cached_frozen_lora_bf16', device=str(device))
    return checkpoint


def validate(args, lock, receipt, tag, load_identity):
    folder = args.output / 'validation'
    result_path = folder / 'metrics.json'
    if result_path.is_file():
        result = read(result_path)
        if (result['published'], result['input_condition'], result['originals']) != (receipt, args.condition, 3000):
            raise ValueError('Saved validation metrics refer to a different stage or cohort')
        return not args.stop.exists()

    filename = args.run / 'validation' / f'validation-{args.condition}.sqlite'
    sealed = read(args.run / 'validation/inputs.json')['inputs'][args.condition]
    if file_sha(filename) != sealed['sha256']:
        raise ValueError('Changed fixed validation cache')
    folder.mkdir(parents=True, exist_ok=True)
    view = runner.View(filename)
    with closing(view.db):
        rows = [row for block in view.rows('confirm', 256) for row in block]
        ids = [row[1] for row in rows]
        targets = np.asarray([json.loads(row[2]) for row in rows])
        if (len(ids) != 3000 or hashlib.sha256('\n'.join(ids).encode()).hexdigest() != ORDER_SHA
                or (targets >= 0).sum(axis=0).tolist() != MASK_COUNTS
                or view.manifest['evaluation_subset']['source_native_sha256'] != sealed['source_native_sha256']):
            raise ValueError('Fixed validation IDs, masks or source differ')
        run_inference(args, folder, view, {'fixed_validation': rows}, lock, {**sealed, 'input_condition': args.condition},
                      cohorts=('fixed_validation',), identity_loader=load_identity)
    if args.stop.exists() or not (folder / 'complete.json').is_file():
        return False
    complete = read(folder / 'complete.json')
    path = folder / 'predictions.sqlite'
    if complete['counts'] != {'fixed_validation': 3000} or file_sha(path) != complete['ledger_sha256']:
        raise ValueError('Incomplete GB10 validation predictions')
    with closing(sqlite3.connect(path)) as ledger:
        logits = dict(ledger.execute('SELECT sample_id,logits FROM predictions'))
    if set(ids) != logits.keys():
        raise ValueError('Validation forecast IDs differ from the fixed cohort')
    logp = log_softmax(np.asarray([json.loads(logits[sid]) for sid in ids], dtype=np.float64), axis=-1)
    weight = np.asarray([row[3] for row in rows])
    metrics = list(metrics_rows({(tag, 'raw'): logp}, targets, weight, np.full(len(ids), 'unknown')))
    write_json(result_path, {'published': receipt, 'input_condition': args.condition,
                             'lora_bf16_cache': args.lora_bf16_cache,
                             'originals': 3000, 'metrics': metrics, 'throughput': complete})
    return True


def infer_test_tail(args, lock, receipt, load_identity):
    primary = args.output / 'holdout'
    tail = args.output / 'holdout-tail'
    if ((args.output / 'EVALUATION_COMPLETE.json').is_file() or (primary / 'complete.json').is_file()
            or (tail / 'complete.json').is_file()):
        return
    request_path = tail / 'request.json'
    current = None
    if args.test_tail_auto and not request_path.is_file():
        progress = primary / 'progress.json'
        if not progress.is_file():
            return
        current = read(progress)
        if current['stage'] != 'test_remaining':
            return
    view, cohorts, inputs = runner.inputs(args.run / 'holdout-gna', args.lock, lock)
    with closing(view.db):
        rows = cohorts['test_remaining']
        begin = args.test_tail_begin
        if args.test_tail_auto:
            if current is None:
                begin = read(request_path)['begin']
            else:
                done = current['counts']['test_remaining']
                if len(rows) - done < 512:
                    return
                begin = 256 * ((done + len(rows) + 256) // 512)
        if not 0 < begin < len(rows) or begin % 256:
            raise ValueError('The test tail must start at an original 256-sample pack boundary')
        tail.mkdir(parents=True, exist_ok=True)
        request = {'published': receipt, 'begin': begin}
        profile = read(primary / 'profile.json')
        for name, record in (('request.json', request), ('profile.json', profile)):
            path = tail / name
            if path.is_file():
                if read(path) != record:
                    raise ValueError('The test tail belongs to a different model, boundary or execution')
            else:
                write_json(path, record)
        run_inference(args, tail, view, {'test_remaining': rows[begin:]}, lock, inputs,
                      cohorts=('test_remaining',), identity_loader=load_identity)
        if args.test_tail_auto and (tail / 'complete.json').is_file() and not args.stop.exists():
            ledger = (primary / 'predictions.sqlite').resolve().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(ledger, uri=True)) as db:
                (done,) = db.execute("SELECT COALESCE(SUM(originals), 0) FROM batches WHERE stage='test_remaining'").fetchone()
            if len(rows) - done >= 160 and int(os.environ.get('SLURM_RESTART_COUNT', '0')) < 8:
                runner.log('parallel_test_tail_ready', originals=len(rows) - begin, primary_remaining=len(rows) - done)
                args.stop.touch()


def merge_test_tail(folder, receipt, view, rows):
    tail = folder.with_name('holdout-tail')
    completion = tail / 'complete.json'
    merged = folder / 'tail-merge.json'
    if not completion.is_file() or merged.is_file() or (folder / 'complete.json').is_file():
        return
    request = read(tail / 'request.json')
    begin = request['begin']
    if request['published'] != receipt or not 0 < begin < len(rows) or begin % 256:
        raise ValueError('The test tail does not match the frozen evaluation cohort')
    source = tail / 'predictions.sqlite'
    complete = read(completion)
    if complete['counts'] != {'test_remaining': len(rows) - begin} or file_sha(source) != complete['ledger_sha256']:
        raise ValueError('The test tail predictions are incomplete or changed')
    profile = read(folder / 'profile.json')
    if read(tail / 'profile.json') != profile:
        raise ValueError('The test tail used a different packing or attention profile')
    expected = {}
    for start in range(begin, len(rows), 256):
        groups = view.batches(rows[start:start + 256], 'compact', profile['chosen']['pack_tokens'], optimize=True)
        expected.update((row[1], row[-1]) for group in groups for row in group)

    with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as extra:
        identity = extra.execute('SELECT data FROM identity').fetchall()
        batches = extra.execute('SELECT * FROM batches ORDER BY id').fetchall()
        groups = {batch[0]: [] for batch in batches}
        for sample, logits, tokens, batch in extra.execute('SELECT * FROM predictions'):
            groups[batch].append((sample, logits, tokens))
    if {sid: tokens for group in groups.values() for sid, _, tokens in group} != expected:
        raise ValueError('The test tail does not contain its original sample IDs and token counts')

    added = 0
    with closing(sqlite3.connect(folder / 'predictions.sqlite', timeout=10)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT data FROM identity').fetchall() != identity:
                raise ValueError('The test tail differs in model, inputs, runner or hardware')
            previous = {sid: (logits, tokens) for sid, logits, tokens in
                        db.execute('SELECT sample_id, logits, tokens FROM predictions')}
            for batch in batches:
                group = groups[batch[0]]
                if batch[1] != 'test_remaining' or len(group) != batch[5] or sum(row[2] for row in group) != batch[6]:
                    raise ValueError('The test tail has an invalid recorded pack')
                if any(sid in previous for sid, _, _ in group):
                    if not all(previous.get(sid) == (logits, tokens) for sid, logits, tokens in group):
                        raise ValueError('The redundant test pack differs from the canonical predictions')
                    continue
                key = db.execute('INSERT INTO batches VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)', batch[1:]).lastrowid
                db.executemany('INSERT INTO predictions VALUES (?, ?, ?, ?)', [(*row, key) for row in group])
                added += len(group)
    write_json(merged, {'published': receipt, 'begin': begin, 'originals_added': added,
                        'source_ledger_sha256': complete['ledger_sha256'], 'job': complete['job'],
                        'node': complete['node']})


def holdout(args, lock, receipt, tag, load_identity):
    source = args.holdout_g0 if args.condition == 'G0' else args.run / 'holdout-gna'
    folder = args.output / 'holdout'
    result_path = folder / 'scores.json'
    if result_path.is_file():
        result = read(result_path)
        if (result['published'], result['input_condition']) != (receipt, args.condition):
            raise ValueError('Saved holdout scores refer to a different stage or cohort')
        return not args.stop.exists()
    folder.mkdir(parents=True, exist_ok=True)
    view, cohorts, inputs = runner.inputs(source, args.lock, lock)
    try:
        try:
            merge_test_tail(folder, receipt, view, cohorts['test_remaining'])
        except (ValueError, sqlite3.Error) as error:
            print(f'Test tail skipped: {error}', flush=True)
        run_inference(args, folder, view, cohorts, lock, inputs, identity_loader=load_identity)
        tokens = view.manifest['effective_tokens']['compact']
    finally:
        view.db.close()
    if args.stop.exists() or not (folder / 'complete.json').is_file():
        return False
    samples = pq.read_table(source / 'samples.parquet').to_pylist()
    targets = np.asarray([[row[k] if row[k] is not None else -1 for k in CLASSES] for row in samples])
    weights = np.asarray([row['weight'] for row in samples])
    cal = np.asarray([row['split'] == 'calibration' for row in samples])
    if (int(cal.sum()), int((~cal).sum()), int((targets[~cal] >= 0).sum())) != (2000, 6000, 17971):
        raise ValueError('Holdout cohorts differ from v1')
    logits, records, model, _ = collect(folder, samples, inputs, tag, tokens)
    fit = fit_temperatures(logits[cal], targets[cal], weights[cal])
    temps = np.asarray([fit[str(h)]['temperature'] for h in HORIZONS])
    logp = {(tag, 'raw'): log_softmax(logits, axis=-1),
            (tag, 'calibrated'): log_softmax(logits / temps[None, :, None], axis=-1)}
    states = np.asarray([row['market_state'] or 'unknown' for row in samples])
    evaluation = list(metrics_rows({name: lp[~cal] for name, lp in logp.items()},
                                   targets[~cal], weights[~cal], states[~cal]))
    save_predictions(folder / 'predictions.parquet', samples, logits, logp, records, tag)
    write_json(result_path, {'published': receipt, 'input_condition': args.condition,
                             'lora_bf16_cache': args.lora_bf16_cache,
                             'calibration': fit, 'test': evaluation, 'throughput': model['throughput']})
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('root', 'run', 'receive-receipt', 'holdout-g0', 'lock', 'output', 'stop'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--condition', choices=('G0', 'GNA'), required=True)
    parser.add_argument('--m2-control', type=Path)
    parser.add_argument('--m2-control-cohort', choices=('validation', 'holdout'))
    tail = parser.add_mutually_exclusive_group()
    tail.add_argument('--test-tail-begin', type=int)
    tail.add_argument('--test-tail-auto', action='store_true')
    args = parser.parse_args()
    if args.m2_control_cohort and not args.m2_control:
        parser.error('--m2-control-cohort requires the matched M2 reference receipt')
    _, receipt = receive(args.receive_receipt)
    args.source_pin = receipt['model_commit']
    args.model = f"m3-step-{receipt['step']:08d}"
    args.priority_only = False
    args.lora_bf16_cache = receipt['step'] in (4800, 7500) and not args.m2_control
    load_identity = load_m3
    if args.lora_bf16_cache:
        runner.load_frozen = load_frozen_with_cached_lora
    if args.m2_control:
        if receipt['step'] != 7500 or args.condition != 'GNA':
            raise ValueError('Run the matched M2 reference after the final M3 checkpoint on GNA')
        older = read(args.m2_control)
        args.model = runner.MODEL_KEY
        args.receive_receipt = args.m2_control
        args.source_pin = older['hf_complete_commit']
        _, reference = runner.verify_final_received(args.m2_control, args.source_pin)
        receipt = {'m3_comparison_stage': receipt, 'm2_reference': reference}
        load_identity = runner.load_identity
    lock = read(args.lock)
    if args.test_tail_begin is not None or args.test_tail_auto:
        if args.condition != 'GNA' or (not args.m2_control and receipt['step'] not in (2500, 4800)):
            raise ValueError('The parallel test tail requires GNA at M3 step 2500 or 4800, or the matched M2 control')
        if validate(args, lock, receipt, args.model, load_identity):
            infer_test_tail(args, lock, receipt, load_identity)
        return
    if args.m2_control_cohort:
        evaluate = validate if args.m2_control_cohort == 'validation' else holdout
        evaluate(args, lock, receipt, args.model, load_identity)
        return
    if (validate(args, lock, receipt, args.model, load_identity)
            and holdout(args, lock, receipt, args.model, load_identity)):
        write_json(args.output / 'EVALUATION_COMPLETE.json', {'published': receipt, 'input_condition': args.condition})


if __name__ == '__main__':
    main()

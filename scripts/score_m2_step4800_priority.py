"""Score the frozen 1,000-priority test cohort after its last batch commits."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

from kurumi.cn_efficiency_data_v2 import CLASSES, file_sha
from kurumi.m2_step4800 import MODEL_KEY
from score_ashare_return_benchmark import VARIANTS, fit_temperatures, metrics_rows, write_json
from score_m2_step2500_ashare import PRIOR, old_forecasts, probabilities


def run(history, ledger, output, manifest_sha256):
    manifest = json.loads((history / 'result_manifest.json').read_bytes())
    for name in ('samples.parquet', 'selection.json', 'temperatures.json'):
        if file_sha(history / name) != manifest['files_sha256'][name]:
            raise ValueError(f'Frozen historical bytes differ: {name}')
    samples = pq.read_table(history / 'samples.parquet').to_pylist()
    targets = np.asarray([[r[label] if r[label] is not None else -1 for label in CLASSES] for r in samples])
    weights = np.asarray([r['weight'] for r in samples])
    cal = np.asarray([r['split'] == 'calibration' for r in samples])
    priority = np.asarray([r['split'] == 'test' and r['priority'] for r in samples])
    if (len(samples), cal.sum(), priority.sum()) != (8000, 2000, 1000):
        raise ValueError('Unexpected frozen calibration or priority denominators')

    connection = sqlite3.connect(f'{(ledger / "predictions.sqlite").resolve().as_uri()}?mode=ro', uri=True)
    with closing(connection) as db:
        db.execute('BEGIN')
        identity = json.loads(db.execute('SELECT data FROM identity').fetchone()[0])
        records = {(stage, sample_id): json.loads(logits) for stage, sample_id, logits in db.execute(
            'SELECT b.stage,p.sample_id,p.logits FROM predictions p JOIN batches b ON p.batch=b.id '
            'WHERE b.stage IN (\'calibration\',\'test_priority\')')}
    if (identity['inputs'] != manifest['inputs'] or identity['model_key'] != MODEL_KEY
            or identity['model']['interim']['model_manifest_sha256'] != manifest_sha256):
        raise ValueError('The live ledger does not match the frozen inputs and verified step4800 model')
    cal_keys = [('calibration', row['sample_id']) for row, keep in zip(samples, cal, strict=True) if keep]
    priority_keys = [('test_priority', row['sample_id']) for row, keep in zip(samples, priority, strict=True) if keep]
    if records.keys() != set(cal_keys + priority_keys):
        raise ValueError('Both frozen cohorts must finish before priority scoring')

    cal_logits = np.asarray([records[key] for key in cal_keys], dtype=np.float64)
    priority_logits = np.asarray([records[key] for key in priority_keys], dtype=np.float64)
    if (cal_logits.shape != (2000, 3, 7) or priority_logits.shape != (1000, 3, 7)
            or not np.isfinite(cal_logits).all() or not np.isfinite(priority_logits).all()):
        raise ValueError('Unexpected logits in the live ledger')
    temperatures = fit_temperatures(cal_logits, targets[cal], weights[cal])
    historical = json.loads((history / 'temperatures.json').read_bytes())['models']
    test_p = {(key, method): lp[priority] for key in ('m0', 'm1') for method, lp in zip(
        VARIANTS, old_forecasts(history, samples, targets, key, historical[key], manifest), strict=True)}
    test_p.update({(MODEL_KEY, variant): lp for variant, lp in zip(
        VARIANTS, probabilities(priority_logits, temperatures), strict=True)})
    counts = np.asarray(json.loads((history / 'selection.json').read_bytes())['training_prior']['counts'])
    test_p[PRIOR] = np.broadcast_to(np.log(counts / counts.sum(axis=-1, keepdims=True)), (1000, 3, 7))
    states = np.asarray([r['market_state'] or 'unknown' for r, keep in zip(samples, priority, strict=True) if keep])
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json(output, {
        'scope': 'frozen_priority_only', 'full_test_complete': False, 'model_key': MODEL_KEY,
        'model_manifest_sha256': manifest_sha256, 'calibration_originals': 2000, 'test_originals': 1000,
        'test_targets': int((targets[priority] >= 0).sum()), 'temperatures': temperatures,
        'test': list(metrics_rows(test_p, targets[priority], weights[priority], states)),
    })


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('history', 'ledger', 'output'):
        parser.add_argument(f'--{name}', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    args = parser.parse_args()
    run(args.history, args.ledger, args.output, args.manifest_sha256)

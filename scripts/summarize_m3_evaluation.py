"""Assemble the M3 assessment from verified GB10 stage receipts."""

import csv
import json
import subprocess
from pathlib import Path


HISTORY = 'e3708a52782c6ad250e0da4ce2907b47be55cc3b'
HISTORY_PATH = 'docs/benchmarks/m2-step7500/ashare-comparison.json'
EXTERNAL_HISTORY_PATH = 'docs/benchmarks/m2-step7500/external-comparison.json'
EXTERNAL = {'finben_bigdata': 1472, 'finben_acl': 3720, 'alphafin_test': 1000, 'pi_round2_full': 90}
PI_POLICIES = ('pick>=0.5', 'pick')


def read(path):
    return json.loads(path.read_bytes())


def overall(rows, method):
    (row,) = [r for r in rows if r['group_type'] == 'overall' and r['horizon'] == 'all' and r['method'] == method]
    return {key: row[key] for key in ('j', 'nll', 'brier', 'rps', 'accuracy_7', 'direction_accuracy', 'ece')}


def condition(root, name, model_commit):
    validation = read(root / name / 'validation/metrics.json')
    holdout = read(root / name / 'holdout/scores.json')
    for record in (validation, holdout):
        source = record['published']
        if name == 'M2-GNA':
            source = source['m3_comparison_stage']
        if source['model_commit'] != model_commit or record['input_condition'] != name.removeprefix('M2-'):
            raise ValueError(f'Mismatched M3 evaluation inputs in {root.name}/{name}')
    return {
        'validation_raw': overall(validation['metrics'], 'raw'),
        'test_raw': overall(holdout['test'], 'raw'),
        'test_calibrated': overall(holdout['test'], 'calibrated'),
        'temperatures': holdout['calibration'],
    }


def summary(results, spool):
    offsite = read(spool / 'OFFSITE_VERIFIED.json')
    run = offsite['run_id']
    stages = []
    for step, model in sorted(offsite['stage_commits'].items()):
        root = results / step
        publication = read(root / 'published.json')
        if model != publication['model_commit']:
            raise ValueError(f'The evaluation refers to different stage weights: {step}')
        ext = root / 'external/karpo-m3' / f'{run}-{step}'
        with (ext / 'summary.csv').open(encoding='utf-8', newline='') as stream:
            external = list(csv.DictReader(stream))
        pi = read(ext / 'pi_round2_full/replay/rounds/round2/full/policies.json')
        if ({row['benchmark_id']: int(row['success']) for row in external} != EXTERNAL
                or (pi['decisions'], pi['questions']) != (90, 2070)):
            raise ValueError(f'Incomplete M3 external evaluation at {step}')
        jobs = read(root / 'jobs.json')
        external_completion = read(root / 'external-complete.json')
        jobs['jobs']['external'] = external_completion.get('slurm_job_id', jobs['jobs']['external'])
        stages.append({'step': int(step[5:]), 'training_originals': jobs['published']['training_originals'],
                       'model_commit': model, 'model_path': jobs['published']['path'],
                       'evaluation_commit': publication['evaluation_commit'], 'evaluation_path': publication['path'],
                       'jobs': jobs['jobs'], 'GNA': condition(root, 'GNA', model), 'G0': condition(root, 'G0', model),
                       'external': external, 'pi_policies': pi['policies']})
    if [row['step'] for row in stages] != [2500, 4800, 7500]:
        raise ValueError('Incomplete M3 stage set')
    best = min(stages, key=lambda stage: (stage['GNA']['validation_raw']['j'], stage['step']))
    last = stages[-1]
    history = json.loads(subprocess.check_output(
        ['git', 'show', f'{HISTORY}:{HISTORY_PATH}'], cwd=Path(__file__).resolve().parents[1],
    ))
    if history['inputs']['selection.json'] != '2fca991ee982ebdb252d59d72dca181a0c6b0bb9fd14403cd9e6604f9edc2e52':
        raise ValueError('The historical G0 results refer to a different holdout')
    models = ('m1', 'm2_step2500', 'm2_step4800', 'm2_step7500')
    historical = {name: overall([row for row in history['test'] if row['model'] == name], 'calibrated')
                  for name in models}
    external_history = json.loads(subprocess.check_output(
        ['git', 'show', f'{HISTORY}:{EXTERNAL_HISTORY_PATH}'], cwd=Path(__file__).resolve().parents[1],
    ))
    if external_history['protocol'] != 'kurumi-external-bench-v1' or any(
        row['originals'] != EXTERNAL[row['benchmark_id']]
        or (row['benchmark_id'] == 'pi_round2_full' and row['questions'] != 2070)
        for row in external_history['results']
    ):
        raise ValueError('The historical external results use a different protocol or coverage')
    return {'run_id': run, 'best_validation_step': best['step'], 'final_step': last['step'], 'stages': stages,
            'historical_G0': historical, 'historical_commit': HISTORY,
            'historical_external': external_history['results'],
            'matched_m2_GNA': condition(results / 'step-00007500', 'M2-GNA', last['model_commit'])}


def markdown(result):
    lines = ['# Kurumi M3 评估', '',
             f"固定 GNA 验证集上，按原样本加权 J 选定第 {result['best_validation_step']:,} 步。"
             f"全量训练的最终检查点为第 {result['final_step']:,} 步。", '',
             '| 阶段 | 累计原样本 | GNA 验证 J | G0 验证 J | GNA 测试校准 J | G0 测试校准 J |',
             '| ---: | ---: | ---: | ---: | ---: | ---: |']
    for s in result['stages']:
        a, b = s['GNA'], s['G0']
        lines.append(f"| {s['step']:,} | {s['training_originals']:,} | {a['validation_raw']['j']:.5f} | "
                     f"{b['validation_raw']['j']:.5f} | {a['test_calibrated']['j']:.5f} | {b['test_calibrated']['j']:.5f} |")
    m2 = result['matched_m2_GNA']['test_calibrated']
    m3 = result['stages'][-1]['GNA']['test_calibrated']
    lines.extend(['', '阶段选择使用固定的 3,000 条验证样本。温度来自独立的 2,000 条校准样本。'
                  '测试指标来自冻结的 6,000 条样本。', '',
                  f"第 7,500 步同输入 GNA 对照中，M2 的校准测试 J 为 {m2['j']:.5f}，"
                  f"M3 为 {m3['j']:.5f}，差值为 {m3['j']-m2['j']:+.5f}。", '',
                  '## G0 同输入对照', '',
                  '| 模型 | 校准测试 J | 七档准确率 | 方向准确率 |',
                  '| --- | ---: | ---: | ---: |'])
    for name, row in result['historical_G0'].items():
        label = 'M1' if name == 'm1' else 'M2 第 ' + name.split('step')[1] + ' 步'
        lines.append(f"| {label} | {row['j']:.5f} | {row['accuracy_7']:.2%} | {row['direction_accuracy']:.2%} |")
    for stage in result['stages']:
        row = stage['G0']['test_calibrated']
        lines.append(f"| M3 第 {stage['step']} 步 | {row['j']:.5f} | {row['accuracy_7']:.2%} | {row['direction_accuracy']:.2%} |")
    lines.extend(['', f'[固定历史结果](https://github.com/sjyinzju/Kurumi/blob/{HISTORY}/{HISTORY_PATH})', '',
                  '## 四项外部评测', '',
                  '| 模型 | BigData22 准确率 | ACL18 准确率 | AlphaFin-Test 准确率 | PI pick>=0.5 收益 | PI pick 收益 |',
                  '| --- | ---: | ---: | ---: | ---: | ---: |'])
    classification = ('finben_bigdata', 'finben_acl', 'alphafin_test')
    for name in ('m0', 'm1', 'm2_step2500', 'm2_step4800', 'm2_step7500'):
        label = name.upper() if '_step' not in name else f"M2 第 {int(name.split('step')[1]):,} 步"
        rows = {row.get('policy', row['benchmark_id']): row for row in result['historical_external'] if row['model'] == name}
        values = [f"{rows[key]['accuracy']:.2%}" for key in classification]
        values.extend(f"{rows[policy]['return_pct']:+.2f}%" for policy in PI_POLICIES)
        lines.append(f"| {label} | " + ' | '.join(values) + ' |')
    for stage in result['stages']:
        rows = {row['benchmark_id']: row for row in stage['external']}
        values = [f"{float(rows[key]['accuracy']):.2%}" for key in classification]
        values.extend(f"{stage['pi_policies'][policy]['return_pct']:+.2f}%" for policy in PI_POLICIES)
        lines.append(f"| M3 第 {stage['step']:,} 步 | " + ' | '.join(values) + ' |')
    lines.extend(['', f'[固定外部评测对照](https://github.com/sjyinzju/Kurumi/blob/{HISTORY}/{EXTERNAL_HISTORY_PATH})', '',
                  '## 固定权重与评估', ''])
    base = 'https://huggingface.co/sjyinzju/Kurumi-Research/tree'
    for s in result['stages']:
        lines.append(f"- 第 {s['step']:,} 步。GB10 作业 {s['jobs']['ashare']} 和 {s['jobs']['external']}。"
                     f" [固定模型]({base}/{s['model_commit']}/{s['model_path']}) · "
                     f"[验证、校准、测试与四项外部评估]({base}/{s['evaluation_commit']}/{s['evaluation_path']})")
    return '\n'.join([*lines, ''])


def write_summary(results, spool):
    result = summary(results, spool)
    outputs = {results / 'summary.json': json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n',
               results / 'report.md': markdown(result)}
    for file, value in outputs.items():
        temporary = file.with_suffix(file.suffix + '.incoming')
        temporary.write_text(value, encoding='utf-8', newline='\n')
        temporary.replace(file)
    return tuple(outputs)

# M2-step2500 A 股推理暂停快照

等待 M2-step4800 评测期间，step2500 在第 908 个完整批次落盘后退出。
校准 2,000 / 2,000，测试 2,490 / 6,000。剩余 3,510 条测试待续跑。当前发布包括完整校准结果与已推理的测试 logits。正式测试指标在补齐固定 6,000 条之后生成。

SQLite 通过完整性及外键校验，逐批对齐冻结的原生输入顺序与 token 数。已保存的 2,000 条校准 logits 重算温度，与首次校准的结果一致。 [停止回执](paused_snapshot.json) · [校准温度](calibration_temperatures.json)

## 续跑

完成 step4800 评测后，从 GB10 原有目录和只读模型恢复。原生账本会跳过已提交的完整批次。如需搬迁，解压 [SQLite 账本](predictions.sqlite.gz)，按暂停回执核验未压缩摘要，同时保留 [执行配置](profile.json) 和 [模型身份](model_identity.json)。

```bash
sbatch --nodes=1 --ntasks=1 --open-mode=append --output='/home/shijunyu/kurumi-research/runs/benchmarks/m2-step2500-20261129/logs/%j.out' --error='/home/shijunyu/kurumi-research/runs/benchmarks/m2-step2500-20261129/logs/%j.err' '/home/shijunyu/kurumi-research/runs/benchmarks/m2-step2500-20261129/code-39cc13ed6325/scripts/m2_step2500_gb10.slurm' '/home/shijunyu/kurumi-research' '/home/shijunyu/kurumi-research/runs/benchmarks/m2-step2500-20261129/code-39cc13ed6325' '/home/shijunyu/kurumi-research/runs/benchmarks/ashare-return-v1/m0-m1-20261129/payload-d6a456d895f1/inputs' '/home/shijunyu/kurumi-research/runs/benchmarks/m2-step2500-20261129' ashare
```

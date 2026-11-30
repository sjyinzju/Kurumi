# Kurumi 正式最佳 M2 评测

正式训练已完成 7,500 步，覆盖全部 60,000 条训练原样本。按固定 3,000 条验证集选择第 4,800 步。正式模型的 LoRA 和 Readout 与此前完成评测的 M2-step4800 逐字节一致。

## 已采用的完整评测

沿用 M2-step4800 的 2,000 条校准、6,000 条 A 股测试及四项外部评测。 [完整逐样本结果与报告](https://github.com/sjyinzju/Kurumi/blob/c34d1b09e9cf9f44e7413f5b23920f46f8b6150d/docs/benchmarks/m2-step4800/report.md)

## 重复作业的归档

作业 4498 在完整批次落盘后安全结束。归档保留其 499 条校准预测、完整 BigData22、ACL18 的 662 条阶段性响应，以及模型接收和推理回执。 [停止回执与校验值](superseded-allocation.json) · [重复作业的 BigData22 制品](external/report.md)

[收束与复用清单](result_manifest.json) · [正式训练归档验收](gb10-hf-archive-attestation.json)

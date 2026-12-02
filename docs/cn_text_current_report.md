# Kurumi M3 60,000 样本训练包

正式训练交付文件为 `kurumi-m3-train-60k-ready.tar.gz`，大小 881,217,346 字节。SHA-256 `a1f571bb65167341592ac35c2b06b08c354cdeb22492a3e600171e870be81f84`。训练包和金融文本通过本机交付。

版本 **cn-m3-train60-407d188b8e0d148a**。训练为原 M2 V3 的 60,000 条，另附原定 3,000 条验证。`native.sqlite` 是 Karpo 原生 GNA 训练入口，3 个期限为 1、5、20 交易会话，每个期限 7 个收益分档。样本、结构化输入、选项、标签、掩码、权重和顺序均已按 M2 原样本复核。

每条的结构化部分沿用 M2，包括 60 个历史交易会话及当时可得的个股、财务、行业和市场输入。文本使用样本截点前已经公开、且与发行人、历史行业或市场有明确关联的事件。同一期油品观测共用原刊日期，财报表格保留列角色、期别和单位。合同事件保留付款主体、触发条件、期限、计价基数及比例。

## 原生 token

| 分区 | 原样本 | M2 单条平均 | 新闻区新增平均 | 公告区新增平均 | M3 单条平均 | M3 P50 | M3 P95 | M3 最长 | 相对 M2 单条平均增量 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 训练 | 60,000 | 2865.0 | 408.2 | 638.9 | 3912.1 | 3921 | 4180 | 4,407 | +1047.1 / +36.55% |
| 验证 | 3,000 | 2936.2 | 455.1 | 633.6 | 4024.9 | 4031 | 4207 | 4,327 | +1088.6 / +37.08% |

这些数值来自实际编码并通过 SQLite 读回。同一跨来源事件可在联合文本的新闻区共用一个出处。新闻区与公告区的合计为文本实际增加量。

训练原生总量从 M2 的 171,897,552 增至 234,723,358。相比上一正式 M3 训练预算 234,723,397，本包变化 -39。有效独立事实引用共 855,021 次，平均每条 14.25 条。训练新闻覆盖 100.00%，公告覆盖 95.86%。

## Linux 训练入口

沿用 M2 的固定依赖与基座版本。先在目标训练环境安装匹配 CUDA 的 PyTorch，并按 `requirements-linux.txt` 安装其余依赖。`BASE_MODEL`、`BASE_PROVENANCE`、`M1_MANIFEST` 和 `RUN_DIR` 分别指向原基座权重、权重来源清单、已封存 M1 的 epoch 1 清单和训练输出目录。M1 冻结资产身份见 `m1_source.json`。

```bash
sha256sum -c SHA256SUMS
bash scripts/run_training.sh "$BASE_MODEL" "$BASE_PROVENANCE" "$M1_MANIFEST" "$RUN_DIR"
```

这条命令沿用原 M2 单进程、单 GPU 入口及初始化设置。续跑在最后加 `--resume`。模型权重沿用既有资产路径。CPU 可复查包内的原生训练和验证入口。

```bash
CUDA_VISIBLE_DEVICES=-1 python scripts/verify_training_bundle.py
```

## 包内字段

- `train.parquet`、`validation.parquet` 保存 M2 原样本、监督信号和权重。
- `train_text.parquet`、`validation_text.parquet` 保存实际模型输入的文本，`joint_news` 和 `joint_announcements` 为 GNA 使用的字段。
- `sample_evidence.parquet` 记录逐样本、逐事实的来源与截点。`source_facts.parquet` 保存已选证据的出处、可得时间、历史实体和事实。
- `native_token_counts.parquet` 保存逐原样本 token。`stats.json`、`payload.json` 和 `native.export.json` 保存密度、采样契约和入口核验结果。

# Kurumi

Kurumi 研究面向金融领域的通用决策模型。长期目标是让同一模型理解金融知识、调用不同专业分析能力，并将一个任务中学到的能力迁移到其他任务，形成可评测的综合决策。

## 当前基线

正式开发从 [G0](https://huggingface.co/Xlab-Kurumi/Kurumi/tree/G0) 开始。它以 Gemma 4 31B-it 衍生的 Karpo-decision-31B 为基础，已合并 M3-7500 权重，保留 Dense 骨干和独立 Readout。确切提交及文件见 [G0 版本清单](releases/G0.yaml)。

代码仓库处于工程初始化阶段。下一阶段计划开展骨干领域继续预训练、共享金融理解 LoRA 监督训练和统一评测建设。下图展示拟研究的计算流程。

```mermaid
flowchart TD
    A[金融任务与可用输入] --> B[共享金融理解骨干]
    B --> C[按需预路由]
    C --> D[负责专家]
    C -.按需激活.-> E[辅助专家集合]
    D --> F[跨层专业状态与阶段融合]
    E --> F
    F --> G[统一融合与后续骨干计算]
    G --> H[Readout 与概率校准]
    H --> I[金融决策输出]
```

## 仓库导航

[GitHub](https://github.com/sjyinzju/Kurumi) 管理代码、数据处理逻辑、实验配置、评测与项目规范。[模型仓库](https://huggingface.co/Xlab-Kurumi/Kurumi) 管理模型基线、检查点、LoRA 和专家权重。[数据仓库](https://huggingface.co/datasets/Xlab-Kurumi/Kurumi-Data) 按模块管理数据集及相关材料。

| 入口 | 内容 |
| --- | --- |
| [模块与负责人](docs/modules.md) · [源码](src/kurumi/) | 各模块的职责、目录和开发状态 |
| [架构设计](docs/architecture.md) · [接口约定](docs/interfaces.md) | 计算路径、训练阶段和模块间协作 |
| [数据契约](docs/data-contract.md) · [数据协作指南](https://huggingface.co/datasets/Xlab-Kurumi/Kurumi-Data/blob/main/CONTRIBUTING.md) | 数据质量、时间边界、评测隔离与按模块共享 |
| [benchmarks](benchmarks/) · [tests](tests/) | 评测集定义、适配和集成测试 |
| [configs](configs/) · [scripts](scripts/) · [releases](releases/) | 共享配置、执行工具和正式版本清单 |

参与开发请先读 [代码协作指南](CONTRIBUTING.md) 和 [模型交付指南](https://huggingface.co/Xlab-Kurumi/Kurumi/blob/main/CONTRIBUTING.md)。编程助手遵循 [AGENTS.md](AGENTS.md)。

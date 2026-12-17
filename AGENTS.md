# Kurumi 开发约定

- 修改前阅读 [README](README.md)、[协作指南](CONTRIBUTING.md) 和[模块分工](docs/modules.md)，沿实际调用链查看已有实现。涉及模型设计时先核对[架构](docs/architecture.md)与[接口](docs/interfaces.md)。
- 在任务所属模块内解决根因。复用现有入口和成熟组件，保持代码简单可读。尊重其他模块的独立训练与评测方式，避免无关重构、并行实现和临时兼容层。
- 模型加载与装配、公共训练和评测能力统一维护。修改公共接口前协调受影响模块，同步更新调用方、配置、测试和文档。
- 数据建设遵循[数据契约](docs/data-contract.md)。保留模块自主选用数据结构和处理方法的空间。按[数据协作指南](https://huggingface.co/datasets/Xlab-Kurumi/Kurumi-Data/blob/main/CONTRIBUTING.md)共享数据，处理代码留在 GitHub。
- 区分已发布能力和研究假设。专家划分、挂载位置、路由、融合、时序接入及超参数由实验决定。
- 实验记录基础模型与代码提交、数据版本和路径、配置及评测条件。按决策时点控制信息可用性，隔离封存集，禁止时间穿越、评测污染和虚构结论。
- GitHub 只提交相关源码、配置、文档和版本清单。权重按[模型交付指南](https://huggingface.co/Xlab-Kurumi/Kurumi/blob/main/CONTRIBUTING.md)交付。排除大型数据、凭证、本地环境和训练缓存。
- 提交前按改动验证真实路径，检查差异并清除临时产物。接口变更覆盖相关调用方，实验结论注明对应的运行记录。

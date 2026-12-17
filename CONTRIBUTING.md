# 参与 Kurumi 开发

在 [GitHub](https://github.com/sjyinzju/Kurumi) 维护数据处理、训练与评测代码、配置和公共规范，在[数据仓库](https://huggingface.co/datasets/Xlab-Kurumi/Kurumi-Data)共享数据集，在[模型仓库](https://huggingface.co/Xlab-Kurumi/Kurumi)交付权重和检查点。三个仓库沿用相同的模块标识，分支各自管理。

## 1. 接手模块

从[模块表](docs/modules.md)找到目录、负责人和依赖，阅读[计算路径](docs/architecture.md)与[公共接口约定](docs/interfaces.md)。与协作者确认这次要检验的问题、对照基线和评测方法。当前正式起点见 [G0 清单](releases/G0.yaml)。

使用 Python 3.11 或 3.12，在激活的虚拟环境中从仓库根目录执行以下命令。

```sh
python -m pip install -e ".[dev]"
python -c "import kurumi"
python -m ruff check .
```

基础环境提供 pytest 和 Ruff。训练依赖按模块实际需要引入并记录版本。入口和配置使用仓库相对路径，机器相关参数留在本地。

## 2. 选择 GitHub 分支

| 分支 | 用途 | 示例 |
| --- | --- | --- |
| `main` | 保持稳定可运行。常规修复、文档和小型配置调整可直接提交 | `main` |
| `feat/<module-or-feature>` | 模块功能开发 | `feat/backbone-cpt`、`feat/shared-lora`、`feat/expert-risk`、`feat/router` |
| `exp/<experiment>` | 探索性研究与方案验证 | `exp/timeseries-fusion`、`exp/progressive-fusion` |
| `integration/<generation>` | 多模块联调 | `integration/g1` |

从最新 `main` 起步，按工作内容建立短期分支。无需个人长期分支、`develop` 或专用修复分支。每次提交聚焦一个改动，使用 `<type>: <中文说明>`，例如 `feat: 支持风险专家独立加载`。验证后合入 `main`，清理已完成的短期分支。代码成熟即可合入，权重可在训练结束后交付。

## 3. 开发与联调

- 模块自行选择内部结构和训练方法，按需增加模型、损失、训练入口、配置和测试。支持单独训练、评测、保存和加载，专家还应能单独关闭或移除。
- 优先复用公共加载、装配、训练和评测能力。共用逻辑放回所属模块。公共工具、集成配置和跨模块测试分别放在 `scripts/`、`configs/` 和 `tests/`。
- 修改公共接口前，向受影响的负责人说明语义变化、旧权重影响和适配方式。同步更新接口版本、实现、调用方、配置、文档及相关测试。多模块联调可放在集成分支完成。
- 提交前检查差异、运行 Ruff，使用 `python -m pytest <测试路径>` 执行相关测试。模型改动验证独立加载和保存后的行为，涉及组合时再检查激活、关闭与集成路径。

## 4. 准备数据与记录实验

按[数据契约](docs/data-contract.md)检查质量、时间边界和评测隔离。各模块自行组织数据，按[数据协作指南](https://huggingface.co/datasets/Xlab-Kurumi/Kurumi-Data/blob/main/CONTRIBUTING.md)上传或下载指定目录。

以风险专家为例，实验 ID `g0/risk/001` 对应模型分支 `exp/g0/risk/001`。在 GitHub 提交可复现的配置与运行说明，记下实际运行的代码 SHA。改变实验方案时使用新的 ID。

| 阶段 | 应保留的信息 |
| --- | --- |
| 启动前 | 基础模型标签与完整 SHA、模块与接口版本、所用数据的提交 SHA 和仓库内路径、适用的切分方式、对照组、训练配置路径 |
| 运行时 | 启动命令、依赖版本、随机种子、训练步数和实际生效的参数 |
| 评测后 | 评测集版本、指标定义、结果、消融条件和所选检查点的依据 |

正式训练优先使用固定提交读取数据。若一次训练使用多个目录，记下实际使用的路径及对应版本。外部数据可记录来源版本和选取范围。保留单模块与整体验证结果，区分实测结果和待验证假设。

## 5. 交付权重与发布

1. 按[模型协作指南](https://huggingface.co/Xlab-Kurumi/Kurumi/blob/main/CONTRIBUTING.md)从指定检查点创建实验分支。交付模块增量、配置、指标与 `manifest.json`，字段和上传示例以该指南为准。
2. 向集成负责人提供实验 ID、模型分支的确切交付 SHA、模块路径及复现入口。集成负责人选择兼容版本，验证独立表现、组合表现和能力继承。新共享基线发布后，旧专家通过兼容性验证或重新适配后再接入。
3. 集成负责人统一验收并在模型仓库发布，固定正式标签和提交。随后在 `releases/` 登记该代次的清单，关联所选模块、代码、配置与评测记录，并更新首页。只为已发布版本建清单。

## 文件管理

GitHub 保留源码、可共享配置、文档和必要的评测摘要。数据和权重分别交付至对应仓库。受限样本、封存材料、凭证、本机路径、缓存和原始日志留在受控环境中。提交前用 `git diff --cached` 核对内容，特别检查新文件和实验配置。

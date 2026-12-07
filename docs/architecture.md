# 架构与数据流

## 四条链路

| 链路 | 入口 | 阶段与 PE | 视频素材 |
| --- | --- | --- | --- |
| Anchor Lean v2 | `run_pipeline.py init --prompt-set anchor/lean/v20261206` | `anchor/lean/v20261206` 的 step0、step1、step2、step3 审修、step4，重做加 step5 | 混合图片池（不读 `matching_images`）、主播／场地／音色；`prepare` 不需要 `--product-index` |
| Anchor Lean | `run_pipeline.py init --prompt-set anchor/lean/v20261201` | `anchor/lean/v20261201` 的 step0、step1、step2、step3 审修、step4 | 商品图、已采用搭配图、按身份解析的主播／场地／音色及可选补图 |
| Anchor VIP | `run_pipeline.py` CLI 默认 | 同样阶段，VIP PE | 同 Anchor Lean |
| Easy | `easy_video.py` | 无 DSH 文本阶段；用户提示词原样直送 YY | 商品图、搭配图；不带主播或场地 |
| Enhance | `run_pipeline.py init --prompt-set enhance/v20261201` | step0/step1 复用 Anchor Lean PE；step2/step3/step4 使用增强 PE | 商品图、已采用搭配图、可选补图；不带主播／场地／音色 |

`run_pipeline.py` 读取各目录 `chain.json`，检查阶段与 PE 引用，初始化时写入 `state.stage_chain`。旧名称可解析为规范路径。Easy 的 `chain.json` 没有文本阶段，调度入口会指向独立 `easy_video.py`，不会创建 DSH 文本 run。网页 [`video-creator.html`](../video-creator.html) 尚未接入这些 runner；点击开始只增加浏览器内存中的示例任务。

## Anchor／Enhance 的执行

```mermaid
flowchart LR
  Input[case 输入与图片] --> Init[init：快照输入、链路与模型]
  Init --> S0[step0 客户资料整理]
  S0 --> S1[step1 商品理解]
  S1 --> S2[step2 编剧]
  S2 --> Review[step3 一次审修]
  Review --> S4[step4 导演]
  S4 --> Prepare[prepare：校验并快照参考素材]
  Prepare --> YY[YY 视频 task_id]
  YY --> Result[collect：取回与校验成片]
```

step0、step1、step2、step4 各有独立 DSH 会话，step3 是只审 step2 的独立审修会话，同时接收完整商品理解，包括外观约束和未经确认的内容。用户逐阶段执行；文本阶段不会自动启动下一个阶段。step_final 默认走 YY HTTPS 路线，视频有独立 task_id。`prepare` 不提交生成，`run ... step_final` 才提交。旧 DSH／火山分支保留在 `video_stage.py`，但不是当前默认路线。

## 关键文件

| 文件 | 职责 |
| --- | --- |
| `scripts/run_pipeline.py` | Anchor／Enhance 的阶段调度、PE 映射、DSH 会话、输入与状态快照、一次审修、step_final 命令 |
| `scripts/easy_video.py` | Easy 的输入和图片校验、原样提示词、YY prepare／submit／status／collect |
| `scripts/production.py` | Anchor 参数规范化与锁定；Enhance 的三项制作参数；视频设置映射 |
| `scripts/input_stage.py`、`scripts/matching.py` | 商品图和搭配图的路径、原图／有效图、哈希及来源校验 |
| `scripts/video_stage.py` | Anchor／Enhance 的视频素材、参考清单、免费准备及提交／取回；YY 为默认，保留旧分支 |
| `scripts/yy_video.py` | YY 请求、模型规格、TOS、任务生命周期和取回校验 |
| `scripts/model_router.py`、`scripts/yy_router.py` | 默认候选和跨家族回退；错误只写 run 的内部日志，超过上限暂停请求 |
| `scripts/contracts.py`、`scripts/lean_contracts.py` | 离线结构和内容检查；运行阶段不以这些函数阻断模型回复 |
| `config/stage_models*.json` | 文本模型配置；Lean 审修目前为 `off`，VIP 为 `high` |
| `config/video_stage.json`、`config/yy/` | 默认 YY 生成路线、模型目录和策略 |
| `prompts/common/step_final_视频生成.md` | Anchor／Enhance 共用的视频 user 提示词模板 |

## 数据和状态

- `cases/` 保存可复用输入；`runs/<run_id>/input.json` 和 `inputs/` 是本次快照。`state.json` 保存规范 `prompt_set`、`stage_chain`、阶段会话、锁定参数、图片哈希和当前尝试。
- 每个文本阶段只提交一次，提交状态不明时用 `collect` 查询；失败后重做须新建 run。原文保留在 `raw.txt`，可解析时另存 JSON，否则交接原始文本；模型自报“不正常”和结构问题不作为下游门槛。step3 只审修一次，失败或空回复时沿用初稿，空初稿则跳过审修。历史导演审修的纯文本修订同时更新 `director.md` 与采用的 JSON，原始回复仍保留。文件、会话、参数快照及视频素材错误会报错，不会触发 PE 重跑。
- 视频准备快照素材身份、用途、顺序和哈希。YY 任务的提交状态、取回文件和校验值在相同 run 的 step_final attempt 中；提交前先保存 `submission-unknown`，拿到 task_id 后立即更新主状态。查询失败保留原任务，提交结果不明时不创建新任务；模型回退日志在 `reports/model-errors.log`。
- skill 的 `assets.json` 记录身份、文件版本和 TOS key；媒体字节不进 Git。Anchor 按本次选定的主播、基础穿搭和场地解析，Enhance／Easy 不读取这些身份媒体。

Lean 的准备步骤默认不超过片长四分之一；客户明确要求完整流程时，在 `配时预算.完整流程依据` 保留原句，可按要求配时，总片长仍锁定。未落实的客户要求或重做反馈写入 `未落实原因`；没有具体要求时仍保留实际展示结果的窗口。商品资料中的并列操作不因编号而变成先后步骤。

## 制作参数规则

Anchor Lean／VIP 只要求时长、清晰度、画幅、语音语言四项页面参数，任务内保持不变；音频和主播出镜固定为“是”，页面不可选。其余设置由脚本补默认值，客户本次要求修改且编剧采用时记录在 `制作参数调整`，调用方合并后传给审修、导演和视频准备。审修稿的调整须保留仍有效的原调整，始终相对任务初始配置计算。

新 run 保存 `production_rules=anchor-four-v1`；无该标记的旧 run 继续按原十项锁定快照校验，不自动迁移。这个标记保存参数规则，PE 文件本身仍从当前目录加载，不代表历史 PE 已归档。

Enhance 仍只锁定时长、清晰度、画幅。复用的 step0 根据调用方传入的 `创作模式=增强模式` 读取三项规格，不套用主播或语言要求；后续不绑定主播、场地或音色。Easy 继续使用独立 runner 的三项规格。

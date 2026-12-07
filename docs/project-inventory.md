# 项目文件与调用链盘点

本文按“保留 / 可合并 / 可删除 / 数据问题”梳理当前仓库。当前有 Anchor Lean v1、Anchor Lean v2（`anchor/lean/v20261206`，混合图片池，不读 `matching_images`）、Anchor VIP、Easy、Enhance 五条链路；网页仍是未接后端的设计稿。默认 step_final 已切到 YY，具体 variant 由 `config/yy/policy.json` 和当前模型目录选择。

## 0. 契约入口

| 契约 | 文件 | 说明 |
| --- | --- | --- |
| 阶段数据结构 | `scripts/contracts.py`、`scripts/lean_contracts.py` | 仅离线/测试，不在运行流程阻断 |
| YY 模型目录 | `config/yy/models.json` | 由 `sync_yy_models.py` 生成，运行时只读 |
| 默认/回退策略 | `config/yy/policy.json` + `scripts/model_router.py` | 价格、提示词门槛、家族顺序、错误上限 |
| YY 生成执行 | `scripts/yy_video.py` + `scripts/video_stage.py` | prepare/submit/status/collect |
| 自动切换执行 | `scripts/yy_router.py` | 逐模型尝试、3 次错误暂停、内部日志 |
| 网页任务状态 | `docs/web-service-contract.md` | 目标服务的 `display_status`；当前网页只显示本页记录 |
| 运行手册 | `docs/runbook.md` | 命令、状态恢复、YY/DSH 差异 |
| 架构与数据流 | `docs/architecture.md` | 文件职责、素材归属、模型切换契约 |

## 1. 主调用链

下图描述 Anchor Lean/VIP；Enhance 的前两阶段通过 `chain.json.prompts` 复用 Anchor Lean PE，后续使用自己的 PE 且不带主播／场地资产。Easy 没有文本阶段，使用 `scripts/easy_video.py` 直接提交用户提示词和图片。

```text
run_pipeline init
  → step0 客户资料整理
  → step1 商品理解
  → step2 编剧
  → step3 一次审修（只审 step2）
  → step4 导演
  → prepare step_final（YY，默认按 policy 选模型）
  → run step_final（单模型）或 yy_router.py（自动切换）
  → collect step_final
```

- `scripts/run_pipeline.py`：Anchor／Enhance 编排入口；负责 init、阶段顺序、DSH 会话、审修、state 和 step_final 命令。Easy 使用独立的 `easy_video.py`。
- `scripts/dsh_web.py`：DSH Web 登录、cookie、RPC 请求与响应校验。
- `scripts/production.py`：Anchor 四项页面锁定参数、两项模式固定值及其余默认值；旧 run 保留十项规则，Enhance 使用三项视频规格。
- `scripts/contracts.py`：按 VIP 结构做通用结构/类型/编号/时间覆盖校验；**仅测试/离线规则盘点，运行时不再调用**；Lean 有独立结构，应使用 `lean_contracts.py`，不能混用。
- `scripts/lean_contracts.py`：Lean 专用校验；同样**仅测试/离线规则盘点**，和 `contracts.py` 有部分重叠，可评估移到 `tests/`。
- `scripts/input_stage.py`：原图/有效图路径核验、step0 图片快照。
- `scripts/matching.py`：搭配图来源、有效版本和校验。
- `scripts/video_stage.py`：step_final；默认 YY，保留 DSH/火山分支；负责素材解析、免费准备、提交、查询和取回。
- `scripts/yy_video.py`：YY 底层客户端；模型目录、TOS 上传、请求体、prepare/submit/status/collect。
- `scripts/sync_yy_models.py`：从影跃模型广场抓取目录，更新 `config/yy/models.json`。
- `scripts/model_router.py`：默认模型条件、价格区间、候选排序和 3 次错误暂停策略。
- `scripts/yy_router.py`：读取已 prepared 的请求，按策略逐模型提交，仅在明确失败后切换；提交结果不明或查询失败时保留原任务。
- `scripts/video_models.py`：DSH 视频 profile 的解析与设置校验。
- `scripts/sync_assets.py`：TOS 凭证、上传、预签名和素材同步；`yy_video.py` 运行时只复用其签名函数，CLI 的素材缓存同步属于手动工具。
- `scripts/install_skills.py`：手动安装/更新 skill 到 DSH home，不是 run_pipeline 的运行时依赖。

## 2. 配置文件

| 文件 | 作用 | 建议 |
| --- | --- | --- |
| `config/yy/models.json` | YY 模型家族、variant、状态、价格、提示词上限、素材上限和默认模型 | 由 `sync_yy_models.py` 同步，不手改 |
| `config/yy/policy.json` | 默认模型价格区间、提示词门槛、回退家族和错误上限 | 保留；调策略改这里 |
| `config/yy/README.md` | 模型目录维护说明 | 保留 |
| `config/video_stage.json` | step_final 默认 route：当前 `yy` / `seedance-2.5` / `yy-v-z02g` | 保留 |
| `config/video_profiles.json` | DSH/YY 的 profile | 保留 |
| `config/stage_models.json` | VIP 各阶段文本模型 | 保留 |
| `config/stage_models_lean.json` | Lean 各阶段文本模型（含 step5）；审修关闭深度思考（off） | 保留；与 VIP 的 high 不同，不宜合并 |
| `config/stage_models_google.json`、`config/stage_models_lean_google.json` | 直连后端（`TEXT_BACKEND=direct`）按 provider 选的模型配置 | 保留；`DIRECT_PROVIDER=ark` 时回落到无后缀的同名文件 |
| `prompts/*/chain.json` | 阶段链、审修目标、可选的跨目录 PE 映射及模式 | 保留；四套入口各有用途 |
| `.gitignore` | 忽略 runs、本地依赖和 skill 媒体 | 保留 `converted-jpg/` 规则，归档本体已移到 `~/Desktop/converted-jpg/` |
| `.env.example` | DSH、YY、TOS 以及可选的直连后端变量（`TEXT_BACKEND`、`DIRECT_PROVIDER`、`GEMINI_*`、`ARK_*`） | 保留 |

## 3. DSH 插件

- `dsh-plugin/index.mjs`：注册 step0～step4 PE、切换指定会话模型、注册媒体 RPC。
- `dsh-plugin/video-tasks.mjs`：DSH 视频任务，仍是火山/旧路线的回退实现；YY 不走这里。
- `dsh-plugin/mask-faces.py`：`是否人脸遮盖=是` 时的遮脸处理；默认为“否”，开启时才调用。

## 4. 可删除 / 可合并候选

优先处理：

1. **LibTV 视频路线**：已从代码、配置、测试和文档删除；`connectors/libtv-connector` 仍是独立的本地 MCP/界面 connector，不属于 step_final，若不再使用可另行删除。
2. **旧迁移脚本**：已删除。
3. **`config/stage_models_lean.json`**：step0～step4 虽与 VIP 相同，但审修是 off，和 VIP 的 high 不同，不能直接合并；要合并需先统一审修推理等级。
4. **`scripts/contracts.py` / `scripts/lean_contracts.py`**：先对比重复规则，再决定合并；不建议为了少一个文件强行合并，容易把 Lean 的宽松规则带进 VIP。
5. **生成物目录**：`runs/` 已在 `.gitignore`；转换前的原图归档已移到 `~/Desktop/converted-jpg/`，不再占用项目目录；`output/` 不参与 step_final，清理前先核对其中的用户生成物。

不建议删除：

- `scripts/video_stage.py` 的 DSH/火山分支：保留可回退能力，YY 只是默认。
- `dsh-plugin/video-tasks.mjs`：DSH 插件和旧任务回读仍需要。
- `prompts/anchor/lean` 与 `prompts/anchor/vip` 分版本目录：两套 PE 是产品差异，不是重复代码；`prompts/easy` 是独立的简易模式链路。

## 5. 当前数据问题

- `ecommerce-locations/assets.json` 的 `P002-room-image` 原来指向不存在的 2K 文件；已改为 `湖边木栈桥_4K.jpg`（6144×4096 原图），并同步 sha256/bytes/tos_key。
- 默认主播图使用未遮脸原稿；文件大小、哈希和 TOS key 以各 skill 的 `assets.json` 为准，准备时按模型限制核验。
- `tests/matching-video.test.mjs` 的素材测试已改用当前存在的 P001；P002 的 4K 文件已纳入清单。

## 6. 关键调用约束

- 模型目录由 `scripts/sync_yy_models.py` 从模型广场同步；`config/yy/models.json` 运行时只读，`unavailable` 的 ID 不能 prepare。
- 默认模型由 `config/yy/policy.json` 决定：Seedance 2.5、参考图/视频/音频可用、提示词 ≥10,000、价格 1–5 元，取最便宜；当前 `yy-v-z02g`。
- `run_pipeline prepare --model <id>` 显式指定模型；不传时按 policy 默认。显式模型不会自动切换。
- `scripts/yy_router.py` 是带切换的生成入口：Seedance 2.5 → MAGI 2 最便宜 → Seedance 2.0 最便宜，最多 3 次错误；每个回退家族只取一个候选，正好对应 3 次预算；超过后暂停请求，错误只写 `reports/model-errors.log`；未来服务按状态契约展示，当前网页未接入。
- `config/video_stage.json` 仍保留 `provider=yy`、`yy_model=yy-v-z02g` 作为运行端快照；实际默认以 policy 为准。
- `prepare` 会按所选 variant 的 `max_prompt_chars` 校验完整提示词；回退候选也必须先过 policy 的 10,000 门槛。
- 本地图片默认上传 TOS 并用 24 小时预签名 URL；`tos.public_read=true` 时才用公共直链；`--inline` 只作显式回退。
- YY API key 从 `YINGYUE_API_KEY`、`~/.dsh/.env` 或 `--api-key` 读取；不要把 key 写进仓库。

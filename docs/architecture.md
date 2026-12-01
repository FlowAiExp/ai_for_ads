# 代码与数据组织

## 调度关系

```mermaid
flowchart TD
    Case["cases：业务参数 + 客户文本与搭配说明 + 视觉图片"] --> Init["run_pipeline.py init"]
    Init --> Run["runs/run_id：快照、状态、独立工作区"]
    Run --> Web["dsh_web.py：已有 DSH Web"]
    Web --> Plugin["dsh-plugin：当前阶段 system section + 会话模型"]
    Plugin --> S0["step0 图片文字、人脸与客户信息整理"]
    S0 --> S1["step1 商品理解"]
    S1 --> S2["step2 编剧"]
    S2 --> R2["step3 一次审修"]
    R2 --> S3["step4 导演"]
    S3 --> MD["director.md"]
    MD --> P4["run_pipeline.py prepare / run / collect step_final"]
    P4 --> V4["DSH ads-video/video-* RPC"]
    V4 --> S4["DSH provider credentials + Seedance"]
    S4 --> MP4["同一 run 下保存视频、素材清单和任务结果"]
```

step0～step4 每阶段各用一个独立 DSH session_id，互不继承上下文；step2 生成后自动开一个独立审修会话（step3）；step4 默认不再自动审修，需要时可用 `review step4` 手动触发；step_final 有自己的视频 task_id，复用 step0 会话作为任务身份。业务 run_id 将这些会话关联，不能混为同一种会话。

## 哪个文件负责什么

| 文件 | 职责 | 会写入什么 |
| --- | --- | --- |
| `scripts/run_pipeline.py` | 命令入口、case 快照与原图 hash 初始化、step0～step4阶段门控、文本输入组装、格式识别与文本兜底、等待与归档 | 对应 `runs/<run_id>/`；登录写 `.local/dsh/` |
| `scripts/production.py` | 十项原始锁定值、非锁定参数默认/类型/枚举、规范化与step2调整合并、视频API布尔映射 | 返回完整配置，不改原始输入快照 |
| `scripts/contracts.py` | 纯确定性结构/类型/枚举、编号引用、时间覆盖、口播词段与step4章节/建议承接校验；运行时不读 PE/skill，运行流程也不再调用这些函数 | 返回校验状态，不做文件读写或模型判断 |
| `scripts/input_stage.py` | 核验原图和有效版本的路径/内容，step0处理图从 DSH 分块取回，建立原图→有效图映射 | step0 attempt 的 `processed/`、`image-manifest.json`；state 的有效版本记录 |
| `scripts/video_stage.py` | step_final素材版本核验与分块上传、服务端免费准备/安全重选、付费提交、状态查询、人工绑定已有任务、视频取回与校验 | step_final attempt 目录；不持有 DSH provider key |
| `scripts/dsh_web.py` | 认证 cookie、RPC 信封、图片上传、响应核对 | cookie；远端 DSH 请求 |
| `scripts/install_skills.py` | 复制 skill 包的文字与清单、校验 SHA256，更新前备份；媒体缺失时跳过而非报错；默认同步所有探测到的 DSH home，`$DSH_HOME` 只追加不替代 | 各 DSH home 的 skills 和 skill-backups；与 run 调度分开 |
| `scripts/sync_assets.py` | 按 `assets.json` 的 sha256/bytes 校验本地副本，补传缺失的 TOS 对象、回写 `tos_key`，或按 `--fetch` 取回本地副本 | `.local/assets/index.json` 与各 skill 的 `assets.json`；不写 run |
| `dsh-plugin/index.mjs` | owner 鉴权、step0～step4阶段 PE 注册、只改变指定会话的模型、注册媒体 RPC | DSH 会话内状态，不改全局默认模型 |
| `dsh-plugin/video-tasks.mjs` | 在 DSH 服务端读取 skills 媒体、从 provider 配置解析凭证、TOS/Seedance任务生命周期；原子废弃未提交准备、GET核验并绑定人工确认的已有任务 | attempt/server/ 与 DSH 配置的素材缓存 |
| `config/stage_models.json`、`config/stage_models_lean.json` | VIP / Lean 的 step0～step4 与审修模型；Lean 的 step2 审修使用 low | 按预设在初始化时快照到 state |
| `scripts/lean_contracts.py` | Lean step2/step4 精简字段、逐句语速、镜头时间和导演承接校验 | 运行时阻断未通过契约的 Lean 稿 |
| `config/video_stage.json` | step_final 服务商和模型 | prepare 时核对；视频规格来自本次原始制作参数 |
| `prompts/<set>/*.md` | 该预设的 step0～step4 PE、审修 PE 与 step_final user prompt | 只读；step0～step4复制到 system.md，step_final复制并与导演稿组合 |
| `prompts/<set>/chain.json` | 该预设跑哪些阶段、哪些阶段审修 | 只读；init 时快照为 `state.stage_chain`，旧的 run 无此字段按 step0→step1→step2→step4 兼容 |
| `state.json` 的 `prompt_set` | 选择 `prompts/<name>/` 的 step0～step4 | init 时写入；run/review 按该目录读 PE；step_final 统一读 `prompts/common/`；缺省为 `vip_20261201` |
| `.agents/skills/*/SKILL.md` | 可发现的技能入口 | 只读知识源 |
| `.agents/skills/*/references/` | 人物、服装、场地、创作方法的档案；媒体原件不入 Git，字节以 TOS 对象为准 | 只读知识源 |
| `.agents/skills/*/assets.json` | 稳定资产标识、原始路径、SHA256/字节数，以及指向 TOS 对象的 `tos_key` | 素材更新时维护；不存运行状态、桶名和临时 URL |
| `cases/<name>/case.json` | 本 case 使用哪个 input.json 和哪些图片 | 只读输入清单 |
| `tests/*` | 程序回归测试 | 系统临时测试目录；不产生业务模型调用 |

## 输入如何传递

业务输入中的 `制作参数.是否生成音频` 必填字符串“是／否”，顶层 `补充素材生图提示词` 使用字符串“是／否”、省略时为“否”，不接受布尔值。仅在调用视频 API 时把音频开关映射为布尔值 `generate_audio`；补图开关也只在程序内部转换为布尔判断，传给 step4 的值仍为“是／否”。历史 run 快照保持原样，不自动改写；已提交的旧布尔值任务仍可 collect，或核对后 reconcile，只在校验上下文中临时转换开关。新提交与 prepare 仍严格采用“是／否”；旧格式输入需在 case 中更新后新建 run。

| 阶段 | 模型 / system 指令 | 本阶段 user 输入 | 成功产物 |
| --- | --- | --- | --- |
| step0 客户资料整理 | `deepseek-v4-1-flash-261017` / high；资料整理 PE | 创作要求、商品详情、补充文件、搭配要求、十项锁定设置；分别标明商品图、搭配图及说明 | 输出带来源的客户信息、图片文字与逐项商品操作资料；规格冲突阻断，正常时定位人脸并生成有效商品图与搭配图清单 |
| step1 商品理解 | `doubao-seed-2-1-pro-260915` / high；商品理解 PE | 客户原始文本与搭配说明、step0整理结果和全部有效视觉图片；不传制作参数 | 商品理解 JSON |
| step2 编剧 | `deepseek-v4-1-flash-261017` / high；编剧 PE | 规范化制作参数（原始输入另存）、输入身份（主播/穿搭/场地编号）、step0整理结果、step1商品理解及搭配图编号与说明 | 编剧稿 JSON（含实际采用的展示搭配）；允许的非锁定字段调整；客户端生成完整有效制作参数 |
| step4 导演 | `deepseek-v4-1-flash-261017` / high；导演 PE | 本 run 的有效制作参数 + 商品理解 + 编剧稿 + 搭配图编号与说明 + 主播、场地、导演 skill 名称 | 导演稿 JSON 和 `director.md`；原补图建议保留，生图提示词需显式开启 |
| step3 一次审修（默认自动；step4 可手动） | 独立会话；审修 PE | 当前阶段完整稿件、客户要求、商品依据、机器检查提示、编剧稿遗留问题 | `adopted.txt`；可解析时 `adopted-result.json`、`issues` |
| step_final 视频 | `doubao-seedance-2-0-fast-260128`；规格取本 run 的原始锁定参数 | step4完整导演稿 + 已填图片/音频编号的 step_final user prompt + 按输入身份（主播/穿搭/场地编号）解析的 DSH skill 媒体 + 显式选择的有效商品图 + step2采用的有效搭配图 + 可选补图 | Seedance `task_id`、状态、取回的视频和校验值 |

step0 将已知操作按部件、路径、位置和结果留作可追溯资料，不决定拍摄篇幅；step1 对照原文与图片核实，step2 依客户意图分配体验和演示的时间，step4 复核固定点与前后状态。step4 的输入由 `stage_input()` 组装：编剧稿、合并后的有效参数、step1 商品理解和技能名称。Lean 的 step2 只交全片设定、展示搭配与逐镜正文等必要字段；step4 严格沿用镜号、时间和台词，运行时单独校验。各阶段保留独立的事实和观看约束，结构校验不能代替成片的语义审核。字段空值及历史归档兼容规则见[运行指南](runbook.md#2-维护-case-输入)。

不会从 case 里复用旧的商品理解或编剧稿来替代本 run 的成果。原始 `input.json` 与制作参数保持原值；`normalize_production` 根据与 PE 对齐的合法非锁定默认值补齐完整配置，校验类型/枚举后交给 step2。step2 可覆盖非锁定字段，包括原输入省略但规范化后已存在的字段，不能增加未知字段或修改十项锁定值。客户端基于规范化配置合并调整并保存完整 `effective-production.json`；step4 提交前核对十项锁定值；旧模式还会比对非锁定字段，review-once 下不再比对。`视频时长`、`清晰度`、`是否生成音频`、`主播是否出镜`、`主播是否穿戴`、`语音语言`、`主播是否口播`、`画幅`、`画风`、`全片听感` 从初始化起锁定；执行时校验整个原始输入的指纹和十项锁定值，step4、step_final 再核验有效参数，step_final 从中提取四项视频生成规格。阶段 step0～step4 每阶段各用一个独立 DSH 会话；阶段 step_final 仍绑定同一个 `run_id` 和 step0 会话，但它不是聊天：DSH 插件创建单独的视频 `task_id`。

## 结果契约与校验边界

`scripts/contracts.py` 保留结构、类型、枚举、编号引用、时间覆盖和台词拼接等校验函数，但当前运行流程不再用它们中断 step0–step4：step0/step1 只要回合完成就继续，解析失败时原文保存为 `result.txt` 并传给下游；step2/step4 由一次审修兜底；step_final 只填模板，不校验导演稿结构。只有阶段自己返回 `状态＝不正常` 时才阻断下游。

`completed` 只表示该回合拿到了回复；step_final 仍校验取回文件的字节数与 SHA256。它不证明商品主张成立、口型同步、参考图适配或成片语义正确，仍须人工审核。格式问题保留原始响应，不自动改写。

## 展示搭配的素材传递

`scripts/matching.py` 统一搭配素材编号、来源和有效版本，交接结构由 `matching.py` 自己校验；各阶段见上表，字段与补图协议见[展示搭配](matching.md)。场地参考始终从 `ecommerce-locations/assets.json` 解析，`--matching-assets` 不替代 room。新增场景先作为独立场景 skill 资产维护；当前step_final只支持 `ecommerce-locations` 场地媒体，不支持把通用补图直接作为场景输入。主播与基础穿搭的选择、归属耦合沿用原逻辑。

## run、attempt 与 workspace

- **run**：一次完整业务任务。输入快照、step0处理图、三个创作文本阶段和step_final视频任务都归到同一个 run 目录。
- **attempt**：某阶段的一次执行。明确失败后的显式重试可建新 attempt；step_final未提交准备须经服务端原子确认废弃后才能重选，新旧记录由 `video_history` 串联。准备/提交状态未知先 collect，不盲目另建任务；旧尝试不覆盖。
- **workspace**：DSH 执行工具时的工作目录，容纳草稿、临时 Python、辅助检查输出。它不是最终成果目录。
- **reports**：从任务记录整理出的审计与复盘；它与稳定的项目文档分开。

新建本地任务默认把 DSH cwd 设置为 `runs/<run_id>/workspace/`。工作区说明要求把临时稿放在当前目录或 `.tmp/`。这是工作目录和指令隔离，不是操作系统级沙箱：模型仍可能通过绝对路径访问获准的其他文件；需要强制文件隔离时应由 DSH 服务端文件策略实施。

历史会话保留原来的 server_cwd，以免修改历史身份或错误影响已有 DSH 运行。旧任务适合查看、collect；全新 case 使用 init 创建新 run。远端 DSH 需要显式指定已创建的、该任务独享的服务器工作目录，服务端 workspace 不会自动镜像回客户端。

## skills 到底从哪里加载

“安装进 DSH”与“此次实际加载哪个副本”是两回事。运行请求只传 PE、业务 JSON、图片回执与 skill 名字，不传 skill 压缩包。DSH 在服务端自行发现 skills。

此前真实记录中，step2 和step4 的 skill 工具返回项目 `.agents/skills/` 为基目录。即使 cwd 改为项目内部的 run/workspace，仍可能发现祖先目录中的项目 skills，因此不能宣称这两个文本阶段只依赖全局副本。step_final 的媒体加载路径不同：视频插件明确从 DSH_HOME/skills 直接解析资产，不依赖模型的 skill 工具调用；准备结果会保存 `source: dsh-installed-skill`、skill 名称、资产 ID 和 SHA256，并与项目 manifest 比较。若将来要验证step1～step4只使用全局 skill 副本，应把服务端 cwd 放在项目之外并检查 skill 工具返回的 Base directory。

## 素材与 URL 的归属

| 内容 | 保存位置 | 是否属于单次 run |
| --- | --- | --- |
| 主播、服装、场地原图/线稿和声音原件 | skill references | 否，长期源素材 |
| 商品图和原始业务参数 | cases | 否，可复用 case 输入 |
| 本次原图快照、处理图及有效清单 | run 的 `inputs/` 与 step0 attempt | 是 |
| step_final预期媒体版本、实际媒体版本、来源职责与顺序 | step_final attempt 的 `expected-assets.json`、`assets.json`、`media-map.json` | 是 |
| DSH提交时实际传输方式和TOS URI | 本机 DSH 时为 step_final attempt/server/submitted-inputs.json | 是，提交后产生 |
| 已知上传对象的 SHA256→TOS URI 缓存 | DSH配置的 assetCacheRoot（本机当前为项目 `.local/assets/`） | 否，跨 run 共享私有状态 |
| 短期签名 URL | DSH服务端只在请求中临时使用 | 不是长期素材身份 |

新 run 在初始化时将原始商品图的编号、run 内路径和 SHA256 记入 `state.product_images`。step0 的 `image-manifest.json` 逐图保存 `original_sha256` 和有效版本 `sha256`，相同映射保留在 `state.effective_product_images`。step0/step1/step_final 使用前核对路径属于本 run、原图内容和有效版本；上传函数再按 `expected_hash` 核验实际读取字节，避免同路径文件被替换。

历史 run 不自动改写。缺少初始化 hash 的旧记录不能事后补证“初始化时的原版”证据；当前文件或step0 manifest的 hash 不能冒充初始化证据，新规则用新 run。

DSH 服务端按 SHA256 查跨 run 缓存，并验证 TOS 对象；缺失时上传，再生成本次请求的短期签名引用。不能凭同路径同文件名就认定内容没变。

## 第四步与素材管理

2026-11-30 已验证现有 `63646` 实例加载 `0.4.3`（package、文本 health、视频 health 一致），四个完整 skill 包与项目源文件一致，所需能力及配置核验通过；部署详情见[运行指南](runbook.md#1-准备已有-dsh-web)。后续运行仍以 doctor 回报为准，需 `matchingReferences`、`preparationReselection`、`manualReconciliation` 均为 true。step_final 按本次输入身份（主播、穿搭、场地编号）与口播设置，从当前服务的 `DSH_HOME/skills` 解析主播、音色和场地资产，未设置 `DSH_HOME` 时才用 `~/.dsh`；显式 `skillRoot` 可覆盖该位置。当前本机该端口使用 `~/.dsh-headless`，安装方法见运行指南。素材检查 manifest 的 SHA256，返回素材与项目清单校验。商品图由 Python 客户端通过认证的 DSH Web RPC 分块上传，服务端快照到对应 attempt，插件不接受调用方提供的任意服务器路径。step0 在服务端用 Pillow 遮脸（有可用框时），处理图分块取回本次 run。

DSH 插件从它自己的 `volcengine-ark` provider 配置读取 `apiKeyEnv` 凭证引用访问 Seedance。TOS 素材链路完全直连：服务端按内容 SHA256 复用/上传对象（签名 PUT 直传 + HEAD 核对长度），下载 URL 用同一对签名密钥按官方 TOS4-HMAC-SHA256 规范本地签发；签名实现内置于插件并有官方测试向量的离线单测。密钥引用 `TOS_ACCESS_KEY_ID` / `TOS_SECRET_ACCESS_KEY`，经当前实例的 `$DSH_HOME/.env` 注入，对应 IAM 用户只授予读写 `ai-for-ads/assets/*` 前缀，不依赖任何 CLI 或登录会话。签名 URL 提交前用 Range 请求做匿名可读性探测，不可读时显式失败，不回退 data URL。客户端不接触 provider key 与签名密钥；`config/video_stage.json` 的 `tosBucket` 在 prepare 时与服务端核对。`prepare`负责上传和核对，`run step_final`才创建视频生成任务，`collect step_final`只查询同一 `task_id` 并取回视频。导演稿保存为 `system.md` 审计快照；由于 contents API没有独立 system role，远端收到的是导演稿和 user prompt 合并后的文本。

step_final 的公用模板只需唯一的 `{参考素材清单}`，按实际上传顺序独立编号图片与音频，保留参考职责和画风边界，不改变主播与穿搭选择；兼容占位符规则见[第四步如何调用](runbook.md#5-第四步如何调用)。

免费准备失败保留attempt与错误；准备未知先查回并核验归档的预期资产。重选必须由服务端原子确认未提交，旧记录进入 `video_history`；提交未知不得自动重发。完整状态规则、免费prepare重放条件及人工绑定命令统一见[准备重选与提交恢复](runbook.md#准备重选与提交恢复)。状态查询和人工绑定均核验返回任务id、status及可得model/settings，不匹配时不覆盖任务记录；人工确认不是机器证明prompt一致性。

本机部署时 DSH 插件把任务记录保存在配置的 `runsRoot`，此处是项目 `runs/` 内当前 attempt 的 `server/`；客户端也在同一个 attempt 保存请求快照、素材清单、状态和最终 MP4。云端部署时服务端任务记录仍留在云端 DSH 的 runsRoot，客户端通过 DSH RPC 收取状态与视频文件；服务端调试明细不会自动复制回本地。

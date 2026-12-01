# 运行指南

## 1. 准备已有 DSH Web

本机服务为 `http://127.0.0.1:63646/`，由 `ai.deepseek.harness.web-fixed` LaunchAgent 管理，数据目录为 `~/.dsh-headless`。其他部署先确认实际 `DSH_HOME`；插件、skills、凭证和 `.env` 应属于同一实例，客户端不另起服务。

2026-11-30 已在此实例完成插件 `0.4.3` 与四个完整 skill 包更新，安装文件与项目源文件一致；重启后文本/视频 health 均为 `0.4.3`，能力与凭证配置、step0～step4 模型目录、视频provider/model/bucket及服务资源路径已核对，服务环境的 Pillow `10.3.0` 可用。仅做部署和只读核验，未调用付费生成。以下保留后续安装与更新步骤；每次更新仍须重新核验。首次使用先安装完整 skills 和插件：

```sh
python3 -B scripts/install_skills.py --update
dsh plugin --profile web add file:/Users/montxiao/ai_for_ads/dsh-plugin
```

本机同时存在两个 DSH 环境：`~/.dsh`（桌面应用）和 `~/.dsh-headless`（63646 的 launchd 服务，由 plist 的 `DSH_WEB_HOME` 指定）。skill 的媒体字节不入库，每个环境各自保存一份安装副本，所以**两边都必须同步**；只同步 `$DSH_HOME` 指向的那一个，正是两份漂移的原因。`install_skills.py` 默认探测所有已存在的 home，`$DSH_HOME` 只用于追加而不是替代：

```sh
python3 -B scripts/install_skills.py --check    # 只读比对，报告哪个 home 需要更新
python3 -B scripts/install_skills.py --update   # 备份并替换有差异的包
python3 -B scripts/install_skills.py --update --dsh-home ~/.dsh --dsh-home ~/.dsh-headless   # 显式指定
```

`--update` 会备份旧 skills 到各 home 的 `skill-backups/`，并同步完整包（包括导演补图等可选模块），不能只复制 `SKILL.md`。更新已有插件时：

```sh
python3 -B scripts/install_skills.py --update
dsh plugin --profile web remove dsh-ads-video
dsh plugin --profile web add file:/Users/montxiao/ai_for_ads/dsh-plugin
```

remove/add 避免 pnpm 的本地包缓存；不依赖硬链接同步。确认 `$DSH_HOME/profiles/web/package.json` 的 `dsh.profile.bundles` 包含 `dsh-ads-video`，安装依赖不会自动启用 bundle。

skill 的媒体字节（主播定妆照、场地图、音色）不提交 Git，只提交 `SKILL.md`、`profile.md`、知识文件和 `assets.json`。新克隆的仓库没有这些图片也能跑 step_final：插件按清单里的 `tos_key` 直接引用 TOS 对象，每次提交现签 24 小时 URL。本地副本只用于查看，缺失时取回而不是重传：

```sh
python3 -B scripts/sync_assets.py --dry-run   # 只读核对：哪些对象缺失或需上传
python3 -B scripts/sync_assets.py --fetch     # 从 TOS 取回缺失的本地副本并校验 SHA256
```

只有更换素材、桶或路径时才需要上传：`python3 -B scripts/sync_assets.py` 会校验本地文件与清单一致后补传缺失对象，并回写 `tos_key`。它不修改桶名，桶仍以 `config/video_stage.json` 为唯一来源。

`dsh` 未在 PATH 时，本机 CLI 为 `/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh`，调用时将整个路径加引号。

重启现有服务，再登录、检查：

```sh
launchctl kickstart -k gui/$(id -u)/ai.deepseek.harness.web-fixed
python3 -B scripts/run_pipeline.py login
python3 -B scripts/run_pipeline.py doctor
```

确认文本、视频插件均为 `0.4.4`，`matchingReferences`、`preparationReselection`、`manualReconciliation`、`credentialConfigured`、`tosConfigured`、`tosSignerConfigured` 为 true，且模型目录含配置中的 step0～step4 模型。doctor 回报才证明运行实例已加载新版，源码版本不证明部署完成。step0 图片处理还需服务端 `python3` 和 Pillow。

模型路由与凭证使用该 Web 实例的配置。TOS 签名密钥引用为 `TOS_ACCESS_KEY_ID`、`TOS_SECRET_ACCESS_KEY`，由 `$DSH_HOME/.env`（权限0600）注入，重启后生效；`tosBucket` 须与 `config/video_stage.json` 一致。签名和传输机制见[架构说明](architecture.md#第四步与素材管理)。

PE 在阶段提交时读取，无需安装；已成功阶段不会随源码更新重写，新输入或新规则应新建 run。页面仅作预览，业务执行使用 case 和命令行。

登录链接/token 通过不回显的交互输入，cookie 保存在 `.local/dsh/cookies.txt`，不提交 Git；过期时重新 login。

## 2. 维护 case 输入

仓库内保留的示例是坐垫 case，位于 `cases/cushion-1/`。其余 case 不入库，按同样结构自备：

```json
{
  "input": "input.json",
  "images": [
    "images/商品图1.png",
    "images/商品图2.png",
    "images/商品图3.png"
  ],
  "matching_images": []
}
```

`input.json` 保存原始输入，不预填整理结论。界面的创作输入放 `创作要求`，商品资料放 `商品详情`；场外系统已解析好的资料按份放进 `补充文件`，每项含唯一的 `来源` 和非空 `文本`。例如：

```json
{
  "创作要求": "想拍得像这段参考脚本，只借它先整体后细节的节奏；重点讲双鞋带。",
  "搭配要求": "",
  "商品详情": "深棕色拼浅粉色厚底板鞋，有两组鞋带。",
  "补充文件": [{"来源": "商品说明书.pdf", "文本": "资料中解析出的原文"}],
  "制作参数": {"视频时长": 15, "清晰度": "720p", "是否生成音频": "是", "主播是否穿戴": "是", "语音语言": "英文", "主播是否口播": "是", "画幅": "9:16", "画风": "真人感", "全片听感": "现场听感"}
}
```

上例仅展示客户文本和制作参数；实际 case 可保留主播、场地等业务配置。`case.json` 的 `images` 只列商品视觉图和模特演示图，不列补充资料内的图片。文件解析在场外完成，当前客户端只接收整理好的文本；图片模块的原图仍由 step0 识别人脸并摘录可读文字。十项制作设置由业务界面选定并在本次 run 内锁定；其中口播选“是”须有主播台词，穿戴选“是”须展示目标商品穿戴，不可实现时阻断。创作要求若明确提出相反设置，step0 会返回“不正常”和原因。初始化后修改输入须新建 run。每个新 case 建自己的文件夹和清单，路径不能逃出 case 目录，生成结果写入 runs。

主播、基础穿搭、场地和出镜的默认值分别是 Z001、C002、P002、自动；`input.json` 有值就用，空就用默认，step2 不再做匹配。

`主播是否穿戴` 只针对售卖的目标商品，不针对搭配物。非穿戴商品应选“否”或“自动”，仍可按出镜设置安排人物展示、接触或讲解；不要直接复用服装 case 的“是”。

step0 的 `客户信息整理` 按来源保存图片文字、商品资料、创作要求、客户表达重点、创作参考和疑点。新 step0 还须输出 `商品操作流程`：有操作时逐项记录对象、动作路径、`操作位置`、完成状态、资料缺口和来源；无操作时为 `[]`。`操作位置` 对安装表示固定点，一般操作可表示作用部位；不涉及位置时可留空，资料确有位置要求却未说明时须记录缺口。这些都是商品资料，不自动要求拍完整教程；“简单演示”的篇幅由 step2 根据创作要求决定。历史 step0 缺少该字段，或使用旧字段 `固定位置`，仍可读取，不回写归档。

step1 接收客户原文、step0 整理结果及有效图片；step2 接收整理结果和 step1 商品理解，不重新接收客户原文。参考脚本原文由 step0 的 `创作参考` 保留给 step2；step4 从 step2 编剧稿承接已采用内容。

`制作参数.是否生成音频` 必填字符串“是／否”；顶层 `补充素材生图提示词` 同样使用“是／否”，省略时为“否”，均不接受布尔值。音频只在底层视频 API 映射为布尔值 `generate_audio`。非锁定制作字段可省略，程序按与 PE 对齐的合法默认值规范化后完整传给step2；step2可调整这些非锁定字段，包括原输入省略的字段，原始输入快照不会被补写。

搭配输入及可选补图清单见[展示搭配](matching.md)。搭配图不混入商品图列表；没有搭配的旧清单无需修改。场景从独立场景 skill 选择，`--matching-assets` 不能替代场地参考；主播和基础穿搭的原选择逻辑不变。

## 3. 初始化并逐段执行

`--prompt-set` 选择预设目录，两套是各自独立的调用入口，只影响 step0～step4。Lean 保留 step0→step1→step2→step3→step4 与一次 step3 审修，使用精简分镜契约和短导演稿；step_final 统一读 `prompts/common/step_final_视频生成.md`。

Lean 需要 480p 时，先在本次 case 的原始输入中将“制作参数.清晰度”设为“480p”，再初始化新 run。现有 `cushion-1` 输入仍为 720p，预设不会改动锁定规格。

每个预设目录的 `chain.json` 声明跑哪些阶段、哪些阶段审修：

```json
{ "stages": ["step0", "step1", "step2", "step4"], "review": ["step2"] }
```

链路在 init 时快照进 `state.json.stage_chain`，之后改 `chain.json` 只影响新 run；`--review-stages` 可覆盖审修设置。要分叉时改 `chain.json` 的阶段列表并去掉不再需要的 PE 文件；执行不在链路上的阶段会直接报错，不会静默跳过。


```sh
python3 -B scripts/run_pipeline.py init --case cases/cushion-1/case.json
```

返回 run_id 与实际 session_id。初始化保存原始输入与图片副本、模型表、skills 发现列表，并创建专用工作区，不推理；新 run 默认只执行 step3 一次审修（审 step2），需要恢复 step4 导演审修时在 init 时传 `--review-stages step2,step4`；新 run 在 `state.product_images` 记录每张原始商品图的编号、run 内路径与 SHA256。历史 run 不改写，缺初始化 hash 不能事后补证初始化原版，新规则用新 run。

以下是 VIP 默认模型配置；Lean 保留 step0～step4 模型，step3 审修改为 low，详见 `config/stage_models_lean.json`。初始化时也可显式传 `--stage-models`：

| 阶段 | provider | model | 推理等级 |
| --- | --- | --- | --- |
| step0 | volcengine-ark | deepseek-v4-1-flash-261017 | high |
| step1 | volcengine-ark | doubao-seed-2-1-pro-260915 | high |
| step2 | volcengine-ark | deepseek-v4-1-flash-261017 | high |
| step4 | volcengine-ark | deepseek-v4-1-flash-261017 | high |
| review（step3 一次审修；step4 手动时） | volcengine-ark | deepseek-v4-1-flash-261017 | high |

审修模型来自本次预设默认模型表（VIP 为 `stage_models.json`，Lean 为 `stage_models_lean.json`）的 `review` 条目，初始化时与 step0～step4 一起快照进 state；`--provider`、`--model`、`--reasoning-effort` 只覆盖 step0～step4，不改审修模型。缺少 `review` 条目的配置会让 init 直接失败，旧 run 没有该快照时也会明确报错。

每个阶段各用一个独立 DSH Web 会话：step0 在 init 时创建，step1、step2、step4 在首次 run 时创建，互不继承上下文；step2 生成后自动开一个独立审修会话；step4 默认不自动审修，需要时用 `review <run_id> step4` 手动触发。各阶段不会自动触发下一步。step0 会整理创作要求、商品详情、补充文件与图片文字，检查十项锁定设置并识别人脸（有可辨人脸时），再产生 `image-manifest.json`：每张原图只对应一张有效图，未修改图沿用原图，修改图指向 step0 attempt 的 `processed/`；逐图保存 `original_sha256` 和有效版本 `sha256`，对应记录保留在 `state.effective_product_images`。step0/step1/step_final 使用前检查路径与内容版本，上传前再按 `expected_hash` 核验实际读取内容，不能靠同文件名认定版本不变。step2 接收完整规范化制作参数，成功后将允许调整的非锁定字段合并成完整 `effective-production.json` 交给 step4，十项原始锁定不变。每步完成后查看 run 的导航、状态和当前 attempt 结果。

```sh
python3 -B scripts/run_pipeline.py run <run_id> step0
python3 -B scripts/run_pipeline.py run <run_id> step1
python3 -B scripts/run_pipeline.py show <run_id>
# 打开 runs/<run_id>/README.md 查看产物，确认后自行执行下一条。
python3 -B scripts/run_pipeline.py run <run_id> step2
python3 -B scripts/run_pipeline.py run <run_id> step4
```

仍支持显式 `init --input <JSON> --image <图> --image <图>`，但不能和 --case 混用。自定义模型表使用 --stage-models；模型映射在初始化时固定，已有 run 不会跟随配置文件悄悄更换。

## 4. 等待、失败和重试

```sh
python3 -B scripts/run_pipeline.py collect <run_id> step2
```

step0～step4的run默认等待600秒，超时不代表远端任务失败。文本阶段collect只查询已有提交，不创建会话、不重发prompt。遇到DSH人工输入/审批时，在原Web会话处理，再collect。

step2 生成成功后会在独立会话里自动提交一次审修，同样用 `--wait` 轮询（默认 600 秒）；step4 默认不自动审修，需要时显式运行 `python3 -B scripts/run_pipeline.py review <run_id> step4`。审修超时只停止等待，不会请求取消，也不会采用初稿：`review` 保持 `submitted`，用 `review <run_id> step2|step4` 或 `collect <run_id> <stage>` 继续查询。对启用了审修的阶段，审修没有变成 `completed` 之前，下游阶段和 step_final 的准备都会被拒绝；step4 未审修时可直接进入 step_final。

旧布尔值开关的已提交任务可继续collect；校验时仅使用临时兼容副本，不改原始输入或十项锁定快照，也不据此放宽新任务的“是／否”类型要求。

step0～step4 明确结束的 failed/blocked 阶段可显式 `run <run_id> <stage> --retry`。submitted/submission-unknown 使用 collect；成功阶段不可覆盖，有后续阶段时不能重写上游。需要修改成功上游输入，应初始化新 run。step_final 准备未知、提交未知和未提交重选分别处理，见[准备重选与提交恢复](#准备重选与提交恢复)；不可把状态未知当成失败重新提交。

step0/step1 的回复不因格式问题中断：不能解析时原样保存为 `result.txt`，下游按文本读取；step2 交给一次审修，审修输出完整修订稿并直接采用；step4 默认不审修；step_final 只填模板，不校验导演稿结构。只有阶段自己返回 `状态＝不正常` 时才阻断下游。`completed` 只表示回合完成，不证明商品主张成立、口型同步或成片语义正确。

## 5. 第四步如何调用

每个 run 的入口是 `runs/<run_id>/README.md`，由调度器自动维护。step_final 的 attempt 文件随状态产生，准备失败也保留已创建的 attempt、当前状态和错误，不覆盖已有证据：

- 准备阶段：`system.md`（导演稿快照）、`user-prompt-template.md`、已填素材编号的 `user-prompt.txt`、与服务端一致的 `prompt.txt`、`media-map.json`、`prepare-request.json`、`uploaded-products.json`、`expected-assets.json`（预期资产hash/字节数档案）、`assets.json`、`prepared.json`。
- 本机 DSH 服务端状态位于该 attempt 下的 `server/`：有 task identity、skills 媒体快照和 `task.json`；真正提交后增加 `submitted-inputs.json` 与任务记录。
- 提交/收取后，客户端 attempt 增加 `submit-request.json`、`submit-result.json`、`task-latest.json`、`download.json` 和 `generated/video.mp4`。
- 人工绑定已有任务时增加 `reconcile-request.json`、`reconcile-result.json`；重选废弃的旧准备记录进入 `state.video_history`。

状态未知时先 `collect` 查询 DSH 侧记录；已有 task_id 不重复提交，没有 task_id 也不保证自动查回。

### 用 DSH 执行step_final

先完成本 run 的step0～step4。step_final 按本次 `selection`（主播、穿搭、场地编号）从 DSH 已安装 skills 读取对应媒体；编号来自 `input.json` 或默认值（Z001 / C002 / P002），step2 不再做匹配。不会固定使用 C002 或客厅，只有输入或默认值如此时才使用。目前 step_final 的媒体准备只支持 `ecommerce-hosts` 和 `ecommerce-locations`，按 `selection` 的主播和穿搭编号读取；出镜为否时不带主播图，口播为是时仍带音色。场地始终从 `ecommerce-locations/assets.json` 解析 room，新增场景须先作为独立场景 skill 资产维护，不能用通用补图或 `--matching-assets` 替代；没有已登记实际场地图时准备会阻断。step2 采用的搭配图自动从本次有效版本加载，step4的0～2项建议可通过 `--matching-assets` 挂接补图，但不自动生图、审图或绕过建议数量。所有参考图共用9张上限。商品图序号必须显式选择，读取的是step0清单中的有效版本。当前配置的视频模型为 `doubao-seedance-2-0-fast-260128`；视频生成使用十项锁定设置中的片长、画幅、清晰度和生成音频开关。以下示例只选商品图2、3、4：

```sh
python3 -B scripts/run_pipeline.py prepare <run_id> step_final --product-index 2 --product-index 3 --product-index 4
```

准备阶段会把商品图通过 DSH Web RPC 分块上传，并在 DSH 服务端读取安装好的 skills；返回资产与准备时归档的 `expected-assets.json` 按 SHA256/字节数核对。它不会调用 Seedance，也不会产生视频生成费用。先检查 `attempts/step_final-dsh-*/media-map.json`（图片和音频独立序号、职责及哈希）、`expected-assets.json`、`assets.json`、`prompt.txt`、`prepared.json`，确认主播、音色、场景、商品图选择和导演稿。

step_final 的公用 user 模板只有 `{参考素材清单}` 必需且恰好一次；旧主播/线稿/搭配条件占位符可选且至多一次，两个主播占位符不得混用，未知占位符会阻断。清单保留遮脸/线稿不进入成片、未替换造型参考、音色不复制样音原话/语言/背景及搭配用途；真人要求只在对应画风下生效。模板变化不改变实际媒体顺序或主播穿搭选择。准备成功后显式提交：

```sh
python3 -B scripts/run_pipeline.py run <run_id> step_final
```

这条命令会向 Seedance 创建视频任务，产生模型费用。之后只用 collect 轮询同一个 task_id 并在成功后取回视频，不会重提：

```sh
python3 -B scripts/run_pipeline.py collect <run_id> step_final
```

### 准备重选与提交恢复

`collect step_final` 只查询原 attempt/任务并取回结果，不创建新生成任务：

| 状态 | 含义与下一步 |
| --- | --- |
| `prepared` | 素材已准备，尚未提交。检查后显式 `run step_final`；需要改选择时按下方 `--reselect` 规则处理。 |
| `preparation-unknown` | 免费prepare结果未知。先collect查回，再按归档的 `expected-assets.json` 重新核验身份、配置、媒体顺序和hash/字节数；仅服务端明确不存在task记录时，collect可重放同attempt的免费prepare（依赖 0.4.3 起提供的 `task-missing` 错误码），不调用generation。 |
| `queued` / `running` | 已排队/处理中，继续collect同task_id，不重发。 |
| `submission-unknown` | 提交结果未知，禁止自动重发或重选。已知task_id继续collect；无id时按下方人工核对与reconcile处理。 |
| `completed` | 视频已取回并校验，不能重选或覆盖。新输入/新方案用新run。 |

更换已准备但未提交的商品/补图选择时显式执行，例如：

```sh
python3 -B scripts/run_pipeline.py prepare <run_id> step_final --product-index 1 --reselect
```

只有服务端原子确认旧attempt仍为 `prepared` 且未提交，才会废弃旧准备、新建attempt，旧记录写入 `video_history`；客户端为 `preparation-unknown` 但服务端确认为未提交prepared也可处理。已提交、提交未知、成功的任务一律不能重选。免费准备失败保留attempt与错误；明确终止的失败需先核对记录，再显式重新prepare，不覆盖证据。

若网络在提交时断开，先collect，不要重复运行 `run step_final`。若服务端保留为 `submission-unknown` 且没有taskId，不能假定自动查回或未产生费用。用户须在provider控制台根据服务端提交时间、模型、片长/画幅/清晰度/音频规格，以及本attempt的 `prompt.txt`、`expected-assets.json`、`media-map.json` 和可得 `server/submitted-inputs.json` 核对已有任务；确认对应的cgt任务号后执行：

```sh
python3 -B scripts/run_pipeline.py reconcile <run_id> step_final --task-id <已核对的cgt任务号> --confirm
python3 -B scripts/run_pipeline.py collect <run_id> step_final
```

reconcile仅对已有任务GET核验并绑定，不创建任务、不调用generation，保存 `reconcile-request.json` / `reconcile-result.json`。服务器在状态查询和reconcile时均核验返回id/status及可得model/settings，不匹配时保留原任务记录；`--confirm` 是用户核对声明，不是机器证明prompt/素材一致性。无法确认对应任务时保持未知状态，不盲目重提；已知task只需继续collect。

`run_id` 和 DSH `session_id` 延续step1～step4；Seedance 自己创建独立 `task_id`，step_final 不再发起一轮聊天模型会话。导演稿和 user prompt 按 Seedance contents API 的结构合并为一个文本内容；该 API 没有独立的 system role，因此 `system.md` 是导演稿快照，远端收到的是组合后的文本以及角色化参考媒体。DSH 服务端从其 `volcengine-ark` provider 配置的 `apiKeyEnv` 凭证引用取 API key；Python 客户端不读取或传递该 key。TOS 上传与缓存在 DSH 服务端完成，下载 URL 由服务端用同一对 TOS 签名密钥本地签发并在提交前匿名校验。

## 6. 本机与云端工作区

本机新任务默认 cwd 是 `runs/<run_id>/workspace/`。如果 DSH 在云端，先在服务端创建一个任务独享的工作区，再指定：

```sh
python3 -B scripts/run_pipeline.py --url https://你的DSH地址/ init \
  --case cases/cushion-1/case.json \
  --server-cwd /服务端任务目录/任务编号/workspace
```

客户端输入和结果记录在本地 run；远端 DSH 的工具草稿在指定服务端目录。远端运行服务需要同步该工作区才能形成单份完整归档；本客户端尚未实现远端目录镜像，不要把本机路径冒充远端文件路径。

## 7. 如何检查与整理

```sh
python3 -B -m unittest discover -s tests -p 'test_*.py'
node --test tests/*.test.mjs
```

这些是本地逻辑测试，不调用付费模型。run/workspace/.tmp 中是可再生草稿；保留 input、state、attempt 的请求和结果、素材版本、最终视频有助于复现。不提供自动删除整个 run 的命令；TOS对象清理也不是删除本地草稿的附带动作。

外部 DSH 的会话存储与 CLI 的登录缓存仍由对应服务管理。登录 cookie、完整响应与签名 URL 可能属于私有数据，.local 和 runs 都被 Git 忽略。

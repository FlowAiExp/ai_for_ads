# ai_for_ads

电商视频流程：**step0 客户资料整理 → step1 商品理解 → step2 编剧 → step3 一次审修 → step4 导演 → step_final 视频生成**。

先读本页了解目录；执行 case 看 [运行指南](docs/runbook.md)，理解代码看 [代码与数据组织](docs/architecture.md)。

## 当前实现到哪里

| 阶段 | 调度入口 | 实际执行端 | 状态 |
| --- | --- | --- | --- |
| step0 客户资料整理 | `scripts/run_pipeline.py run <run_id> step0` | DSH Web 的 DeepSeek 整理客户文本与搭配说明、识别人脸，DSH 端 Pillow 处理图片 | 已接入；当前服务状态以 doctor 为准 |
| step1 商品理解 | `scripts/run_pipeline.py run <run_id> step1` | 已有 DSH Web | 已实现 |
| step2 编剧 | 同上，阶段 `step2` | 同一个 DSH 会话 | 已实现 |
| step3 一次审修 | 随 `step2` 自动执行 | 独立审修会话 | 已实现；只做一次审修 |
| step4 导演 | 同上，阶段 `step4` | 同一个 DSH 会话 | 已实现 |
| step_final 视频生成 | `scripts/run_pipeline.py prepare <run_id> step_final` → `run <run_id> step_final` → `collect <run_id> step_final` | DSH Web 的 ads-video 插件，服务端解析 skills 与 provider 凭证 | 已接入；每次新建 run 执行 prepare → run → collect |

step0～step4 的文本阶段各用一个独立 DSH 会话（`<run_id>-step0/step1/step2/step4`），互不继承上下文；step2 生成后自动开一个 `<run_id>-review-step2` 会话执行 step3 一次审修；step4 默认不自动审修，需要时用 `review <run_id> step4` 手动触发。step0 整理客户文本与图片文字，核对锁定规格并定位人脸；无冲突时分别生成有效商品图与搭配图清单。step1 读取客户原文、step0 整理结果及全部有效图片。step_final 使用显式选择的商品图、step2 实际采用的搭配图及可选补图，并按本次输入的主播、穿搭、场地与口播设置从 DSH 已安装 skills 解析媒体，不能按测试案例固定 C002/客厅。step_final 使用相同 `run_id` 和 step0 会话作为任务身份，但在 DSH 服务端创建独立的 Seedance `task_id`。`prepare` 只上传/核对素材；只有执行 `run <run_id> step_final` 才会提交 Seedance 生成任务。

## step0～step_final 的调用关系

| 阶段 | 命令的实际动作 | 输入如何组装 | 模型与产物 |
| --- | --- | --- | --- |
| step0 客户资料整理 | `run <run_id> step0` | 创作要求、商品详情、搭配要求、已解析的补充文件、十项锁定设置及分别标明用途的原始商品图和搭配图 | DeepSeek V4.1 Flash / high 整理来源、创作意图和图片文字，核对规格并定位人脸；有可用人脸框时由 DSH Pillow 处理图片 |
| step1 商品理解 | `run <run_id> step1` 在 step1 独立会话提交一轮 | 客户原始文本与搭配说明、step0 整理结果及全部有效视觉图片；不传制作参数 | Doubao Seed 2.1 Pro / high；结果写入 `result.json`，无法解析时写 `result.txt` |
| step2 编剧 | `run <run_id> step2` 在 step2 独立会话 | 规范化制作参数（原始输入另存）、主播/服装/场地选择、step0 整理结果、step1商品理解及搭配图编号与说明 | DeepSeek V4.1 Flash / high；产出含展示搭配的编剧稿和非锁定参数调整，客户端保存完整 `effective-production.json` |
| step4 导演 | `run <run_id> step4` 在 step4 独立会话 | 有效制作参数 + step1商品理解 + step2编剧稿（经 step3 审修）+ 搭配图编号与说明 + 主播、场地、导演 skill 名称 | DeepSeek V4.1 Flash / high；产出导演稿和 `director.md`；补图生图提示词默认关闭，可在输入中显式开启 |
| step_final 视频 | `prepare` 准备，`run step_final` 提交，`collect step_final` 查询并取回 | 完整导演稿 + 填好素材编号的 step_final user prompt + 按输入身份解析的 DSH skill 媒体 + 显式选择的有效商品图 + step2 采用的有效搭配图 + 可选补图 | 从十项锁定设置中取片长、画幅、清晰度和音频开关作生成参数；DSH 服务端调用 Seedance Fast，视频 `task_id` 独立于 DSH `session_id` |

VIP 的 step0～step4 与审修模型值保存在 [stage_models.json](config/stage_models.json)；Lean 默认使用 [stage_models_lean.json](config/stage_models_lean.json)，其中一次 step3 审修为 low。step_final 的模型在 [video_stage.json](config/video_stage.json)。原始 `input.json` 快照不变；`normalize_production` 按 PE 的合法非锁定默认补齐配置后交给 step2，允许调整这些非锁定字段（包括原输入省略的字段），合并后的完整 `effective-production.json` 交给 step4。`视频时长`、`清晰度`、`是否生成音频`、`主播是否出镜`、`主播是否穿戴`、`语音语言`、`主播是否口播`、`画幅`、`画风`、`全片听感` 仍由原始输入锁定。业务音频和补图开关使用字符串“是／否”，底层 `generate_audio` 才是布尔值。

`scripts/contracts.py` 保留 VIP 的完整结构校验函数；Lean 的 step2/step4 在运行时使用 `scripts/lean_contracts.py` 检查精简字段、镜头时间、台词句段语速及 step2→step4 承接。step0/step1 仍在格式问题时记日志；Lean 的 step3 审修稿若未通过契约，会阻断下游。step4 默认不审修（可手动）；step_final 只填模板。`completed` 只表示拿到了回复，不证明商品主张、口型或成片语义正确。新 run 初始化时记录原图 SHA256，step0 manifest 保存原图与有效版本的映射，step0/step1/step_final 使用前校验路径和内容；历史 run 不补写初始化证据，新规则用新 run。完整规则见[架构说明](docs/architecture.md)。

2026-11-30 已更新现有 `63646` 实例：运行端与当时的源码同为 `0.4.3`，源码现为 `0.4.4`（支持无本地媒体的 skill 素材），运行端待重装后才生效；四个完整 skill 包已同步（含 C003、P002 和导演可选补图模块），重启后的 doctor 与配置核验通过；后续检查与更新见[运行指南](docs/runbook.md)。场景只走独立场景 skill 资产，通用补图不能替代场地参考；主播与基础穿搭选择的原逻辑不变。

## 目录按用途分开

```text
ai_for_ads/
├── README.md                 # 唯一总入口
├── docs/                     # 稳定的架构说明和运行指南
├── prompts/common/            # 公用 step_final 视频用户提示词；不随 VIP/Lean 分叉
├── prompts/vip_20261201/      # 完整版预设：step0→step1→step2→step3→step4，step3 自动审修
├── prompts/lean_20261201/     # 精简分镜预设：保留 step0→step1→step2→step3→step4，step3 自动一次审修
├── .agents/skills/           # 主播、场地、编剧、导演的源文件；只提交文字与清单
├── config/                   # 非敏感固定配置：step0～step4 模型表、step_final 视频模型/profile
├── scripts/                  # Python 调度、Web 协议、skill 安装与素材同步代码
├── dsh-plugin/               # DSH 服务端阶段 PE、模型选择、Seedance 任务插件
├── cases/                    # 可重复使用的 case 输入；不进 Git，只留目录占位
│   └── cushion-1/            # 唯一入库的示例 case
│       ├── case.json         # 输入文件与商品图的相对路径
│       ├── input.json        # 原始业务参数，不包含旧商品理解或编剧成果
│       └── images/           # 原始商品图片
├── tests/                    # 代码测试，不是业务 case
├── assets/ui-previews/       # video-creator.html 的示例封面图
├── scripts/video_stage.py    # step_final 素材上传、准备、提交、查询与取回
├── scripts/sync_assets.py    # skill 媒体与 TOS 对齐：上传补缺、回写 tos_key、按需取回
├── .local/                   # 本机共享私有状态；不提交 Git
│   ├── dsh/                  # DSH Web 登录 cookie（签名密钥在当前服务的 DSH_HOME/.env）
│   └── assets/index.json     # TOS 上传缓存索引，按 SHA256 记录
└── runs/                     # 所有业务运行产物；不提交 Git
    ├── README.md             # 运行记录导航
    └── <run_id>/             # 一次完整业务任务的全部可控产物
```

区别：**cases 是下次可以再次使用的输入；runs 是某一次执行的记录；tests 是验证程序逻辑的代码。** `.agents/skills/*/assets.json` 记录素材标识、原始路径、内容版本，以及 `tos_key`——**媒体字节不提交 Git**，主播定妆照、场地图和音色以 TOS 对象为准，本地副本仅供查看。step_final 每次提交时按 `tos_key` 现签有效期 24 小时的 URL，签名不落盘，所以清单里不存 URL。TOS 上传状态归 `.local/assets/` 与 run 素材清单管理。

换机器或本地副本缺失时，按 `assets.json` 记录取回即可，不需要重新上传：

```sh
python3 -B scripts/sync_assets.py --fetch        # 缺失的本地副本从 TOS 取回并校验
python3 -B scripts/sync_assets.py --dry-run      # 查看哪些对象需要上传或取回
```

## 展示搭配

`input.json.搭配要求` 填写搭配意图，图片放在 case 的 `matching/` 并登记到 `case.json.matching_images`。字段和交接规则见[展示搭配](docs/matching.md)。

## 开始一个 case

在项目根目录执行，要求 Python 3.9+，DSH Web 已运行在 `http://127.0.0.1:63646/`。客户端不启动新的 DSH 进程。

```sh
# 先按运行指南准备 DSH 插件与 skills；首次使用需要登录。
python3 -B scripts/run_pipeline.py login
python3 -B scripts/run_pipeline.py doctor

# 初始化只创建任务和会话，不进行模型推理。
python3 -B scripts/run_pipeline.py init --case cases/cushion-1/case.json
```

`cases/` 只入库 `cushion-1` 这一个示例，其余 case 不入库。新增 case 按 [case 结构](#目录按用途分开) 放好 `case.json`、`input.json`、`images/` 与可选的 `matching/`；`.gitignore` 已排除 `cases/*`，要提交某个 case 时把它加进白名单。

新 run 默认只审修 step2（即 step3 一次审修）；需要恢复 step4 导演审修时，init 时传 `--review-stages step2,step4`。

默认读取 `prompts/vip_20261201`。要试简易版时，init 加 `--prompt-set lean_20261201`；该值写入 `state.json`，后续 `run`、`review` 按这个目录读 step0～step4 的 PE。step_final 从 `prompts/common/step_final_视频生成.md` 读取，两套预设共用。旧 run 没有该字段时按 `vip_20261201` 兼容。

两套预设是各自独立的调用入口，`--prompt-set` 决定用哪一套 step0～step4。Lean 保留 step0→step1→step2→step3→step4 和一次 step3 审修；step2 输出以精简分镜为主体，step4 生成短导演稿。step_final 不随预设分叉，统一读 `prompts/common/step_final_视频生成.md`；搭配说明的详略由各预设的 `step_final_policy.json` 控制，两套预设当前都取 `compact`（提示词只留参考对象，完整说明随上传快照记录）。

Lean 要生成 480p 时，初始化前须在该 case 的原始 `制作参数.清晰度` 中指定 `480p`；预设不会改动已锁定的视频规格。当前 `cushion-1` 示例输入仍为 720p。

每个预设目录的 `chain.json` 声明这条链路跑哪些阶段、哪些阶段审修：

```json
{ "stages": ["step0", "step1", "step2", "step4"], "review": ["step2"] }
```

链路在 init 时快照进 `state.json.stage_chain`，之后改 `chain.json` 只影响新 run；`--review-stages` 可覆盖审修设置。要真正分叉时，改 `chain.json` 的阶段列表（例如去掉 `step1`）并删掉对应的 PE 文件即可，代码不用动——执行不在链路上的阶段会被直接拒绝。

取得 `run_id` 后，每次只执行一个阶段：

```sh
python3 -B scripts/run_pipeline.py run <run_id> step0
# 检查 step0 的 image-manifest.json 与处理图（有遮脸时），再执行 step1。
python3 -B scripts/run_pipeline.py run <run_id> step1
# 查看 runs/<run_id>/README.md 与阶段 result.json 或 result.txt，再决定下一步。
python3 -B scripts/run_pipeline.py run <run_id> step2
python3 -B scripts/run_pipeline.py run <run_id> step4
# 先准备第四步：序号按本次商品图选择。此例只选第2～4张；不调用生成模型。
python3 -B scripts/run_pipeline.py prepare <run_id> step_final --product-index 2 --product-index 3 --product-index 4
# 检查 attempts/step_final-dsh-*/media-map.json、expected-assets.json、assets.json、prompt.txt、prepared.json 后，再明确提交付费生成任务。
python3 -B scripts/run_pipeline.py run <run_id> step_final
# 异步等待后按需重复 collect；collect 不会创建新的生成任务。
python3 -B scripts/run_pipeline.py collect <run_id> step_final
```

不会自动运行下一阶段。中途断开用 `collect <run_id> <stage>` 查询原任务，不要盲目重提。step_final 的 `prepared` 表示尚未提交；只有服务端原子确认未提交后，才可用 `prepare <run_id> step_final --reselect` 更换选择。`submission-unknown` 禁止自动重发或重选；无 `task_id` 时不保证自动查回，须在 provider 控制台核对已有任务，再显式 `reconcile` 绑定，步骤见[失败恢复](docs/runbook.md#准备重选与提交恢复)。

### LibTV 文本生成视频通路

`step_final` 的默认路线仍是火山引擎 Seedance Fast。另有一条独立的 LibTV 路线验证入口，固定画布 `3a264d5c618948d79f9d52e708ec79c3`（画布 1）和模型 `magi-2`；MAGI-2 的清晰度在 `config/video_stage.json` 与 DSH 插件配置中固定为 `1080p`，即使传入 `480p`/`720p` 也会被覆盖。

```sh
# 只读检查：LibTV OAuth、固定画布、模型及强制清晰度
python3 -B scripts/libtv_video.py health

# 只准备，不生成；检查返回的 settings.resolution 应为 1080p
python3 -B scripts/libtv_video.py prepare --run-id ads-0000000000000003 --attempt-id step_final-libtv-test

# 以下命令会创建付费 LibTV 任务；run 会等待并下载成片
python3 -B scripts/libtv_video.py submit --run-id ads-0000000000000003 --attempt-id step_final-libtv-test
python3 -B scripts/libtv_video.py status --run-id ads-0000000000000003 --attempt-id step_final-libtv-test
python3 -B scripts/libtv_video.py collect --run-id ads-0000000000000003 --attempt-id step_final-libtv-test
```

LibTV 路线现在支持传入已有的画布图片/音频节点：`--image-node`、`--audio-node`；批量素材仍先用 LibTV 上传/入画布。完整广告的默认路线仍是火山 Seedance，LibTV 作为可选路线。每次生成都会新建一个 LibTV 视频节点；`generate_video` 超时后按唯一节点名回读，不能用同一任务重新提交。LibTV 任务超时后必须用同一 `run_id`/`attempt_id` 调 `status`/`collect` 回读。

## 一次运行的文件放哪里

```text
runs/<run_id>/
├── README.md                  # 自动维护的产物导航，含导演稿/视频链接
├── state.json                 # 状态、各阶段会话 ID、每阶段当前采用的 attempt
├── input.json                 # 本次原始业务输入快照
├── inputs/                    # 商品图等输入副本
├── skills.json                # 初始化时 DSH 返回的可发现 skills
├── workspace/                 # 新任务的默认 DSH 工作目录
│   ├── AGENTS.md              # 提醒模型将草稿保留在本工作区
│   └── .tmp/                  # 模型的临时稿和辅助检查
├── attempts/
│   └── <stage>-<attempt_id>/
│       ├── system.md          # 本次使用的完整 PE / 导演稿快照
│       ├── input.json         # 实际业务输入（文本阶段）
│       ├── model.json         # 模型选择（文本阶段）
│       ├── request.json       # 提交身份、图片回执或素材引用
│       ├── events.json        # DSH 事件（文本阶段）
│       ├── raw.txt            # 原始最终回复（文本阶段）
│       ├── result.json        # 可解析的结果或视频状态
│       ├── result.txt         # 无法解析时的原始回复（文本阶段）
│       ├── image-manifest.json # step0 的原图/有效图逐张映射
│       ├── processed/         # step0 经 DSH Pillow 处理后取回的图片
│       ├── director.md        # step4 成功后提取的完整剧本
│       ├── effective-production.json # step2 合成的完整有效制作参数
│       ├── media-map.json     # step_final 实际上传顺序、素材职责与校验值
│       ├── expected-assets.json # step_final 准备时预期的资产内容版本档案
│       ├── review/             # step3 一次审修的独立尝试与结果
│       ├── server/             # 本机 DSH 的服务端任务、技能素材快照与任务状态
│       └── generated/         # 第四步取回的视频
└── reports/                   # 此 run 的审核、复盘、skill 加载证据
```

不同类型阶段不一定拥有上图所有文件。step_final 客户端 attempt 保存 `prepare-request.json`、商品上传回执、`expected-assets.json`、`assets.json`、`prompt.txt`、任务状态和取回的视频，人工绑定时另存 `reconcile-request.json` / `reconcile-result.json`；本机 DSH 的服务端 `server/` 子目录保存 `task.json`、上传素材快照以及提交时的 `submitted-inputs.json`。云端 DSH 的服务端目录留在云端，不会自动镜像到客户端。具体文件以 run 导航和状态为准。

## 外部状态

DSH 自己的会话数据库、服务日志由服务端的 `DSH_HOME` 管理；未指定时默认 `~/.dsh/`，本机当前 `63646` 实例使用 `~/.dsh-headless/`。CLI 登录缓存仍由对应工具管理。这些是外部服务的共享状态，不能通过移动本项目文件强行归入某个 run。需要审计时，将选定会话的可见事件导出到本 run 的 `reports/`。

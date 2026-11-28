# 代码与数据组织

## 调度关系

```mermaid
flowchart TD
    Case["cases：业务参数 + 客户文本与搭配说明 + 视觉图片"] --> Init["run_pipeline.py init"]
    Init --> Run["runs/run_id：快照、状态、独立工作区"]
    Run --> Web["dsh_web.py：已有 DSH Web"]
    Web --> Plugin["dsh-plugin：当前阶段 system section + 会话模型"]
    Plugin --> S0["00 图片文字、人脸与客户信息整理"]
    S0 --> S1["01 商品理解"]
    S1 --> S2["02 编剧"]
    S2 --> S3["03 导演"]
    S3 --> MD["director.md"]
    MD --> P4["run_pipeline.py prepare / run / collect 04"]
    P4 --> V4["DSH ads-video/video-* RPC"]
    V4 --> S4["DSH provider credentials + Seedance"]
    S4 --> MP4["同一 run 下保存视频、素材清单和任务结果"]
```

00～03 共用一个 DSH session_id，每阶段独立提交；04 有自己的视频 task_id。业务 run_id 将二者关联，不能把二者混为同一种会话。

## 哪个文件负责什么

| 文件 | 职责 | 会写入什么 |
| --- | --- | --- |
| `scripts/run_pipeline.py` | 命令入口、case 读取、初始化、00～03阶段门控、文本输入组装、结果检查、等待与归档 | 对应 `runs/<run_id>/`；登录写 `.local/dsh/` |
| `scripts/input_stage.py` | 00处理图从 DSH 分块取回、校验并建立有效商品图清单 | 00 attempt 的 `processed/`、`image-manifest.json` |
| `scripts/video_stage.py` | 04商品图分块上传、服务端素材准备、Seedance提交、状态查询、视频分块取回与校验 | 04 attempt 目录；不持有 DSH provider key |
| `scripts/dsh_web.py` | 认证 cookie、RPC 信封、图片上传、响应核对 | cookie；远端 DSH 请求 |
| `scripts/install_skills.py` | 复制完整 skill 包、校验 SHA256，更新前备份 | DSH_HOME/skills 和 skill-backups；与 run 调度分开 |
| `dsh-plugin/index.mjs` | owner 鉴权、00～03阶段 PE 注册、只改变指定会话的模型、注册媒体 RPC | DSH 会话内状态，不改全局默认模型 |
| `dsh-plugin/video-tasks.mjs` | 在 DSH 服务端读取 skills 媒体、从 provider 配置解析凭证、TOS/Seedance任务生命周期 | attempt/server/ 与 DSH 配置的素材缓存 |
| `config/stage_models.json` | 00～03 模型与推理等级 | 初始化时快照到 state |
| `config/video_stage.json` | 04 服务商和模型 | prepare 时核对；视频规格来自本次原始制作参数 |
| `prompts/v2/*.md` | 00～03 PE 与 04 user prompt | 只读；00～03复制到 system.md，04复制并与导演稿组合 |
| `.agents/skills/*/SKILL.md` | 可发现的技能入口 | 只读知识源 |
| `.agents/skills/*/references/` | 人物、服装、场地、创作方法及媒体原件 | 只读知识源 |
| `.agents/skills/*/assets.json` | 稳定资产标识、文件位置、校验值 | 素材更新时维护；不存运行状态和临时 URL |
| `cases/<name>/case.json` | 本 case 使用哪个 input.json 和哪些图片 | 只读输入清单 |
| `tests/*` | 程序回归测试 | 系统临时测试目录；不产生业务模型调用 |

## 输入如何传递

| 阶段 | 模型 / system 指令 | 本阶段 user 输入 | 成功产物 |
| --- | --- | --- | --- |
| 00 客户资料整理 | `deepseek-v4-1-flash-261017` / high；资料整理 PE | 创作要求、商品详情、补充文件、搭配要求、九项锁定设置；分别标明商品图、搭配图及说明 | 输出带来源的客户信息整理与图片文字；规格冲突阻断，正常时定位人脸，分别生成有效商品图与搭配图清单 |
| 01 商品理解 | `doubao-seed-2-1-pro-260915` / high；商品理解 PE | 客户原始文本与搭配说明、00整理结果和全部有效视觉图片；不传制作参数 | 商品理解 JSON |
| 02 编剧 | `deepseek-v4-1-flash-261017` / high；编剧 PE | 原始制作参数、主播/服装/场地选择、00整理结果、01商品理解及搭配图编号与说明 | 编剧稿 JSON（含实际采用的展示搭配）；允许的非锁定字段调整；客户端生成完整有效制作参数 |
| 03 导演 | `deepseek-v4-1-flash-261017` / high；导演 PE | 本 run 的有效制作参数 + 商品理解 + 编剧稿 + 搭配图编号与说明 + 主播、场地、导演 skill 名称 | 导演稿 JSON、`director.md` 及原补充建议的可选生图提示词 |
| 04 视频 | `doubao-seedance-2-0-fast-260128`；规格取本 run 的原始锁定参数 | 03完整导演稿 + 已填图片/音频编号的 04 user prompt + 按02所选编号解析的 DSH skill 媒体 + 显式选择的有效商品图 + 02采用的有效搭配图 + 可选补图 | Seedance `task_id`、状态、取回的视频和校验值 |

不会从 case 里复用旧的商品理解或编剧稿来替代本 run 的成果。原始制作参数保持原值；02 的参数调整由客户端合并成 `effective-production.json`，03 使用这份完整配置。`视频时长`、`清晰度`、`是否生成音频`、`主播是否穿戴`、`语音语言`、`主播是否口播`、`画幅`、`画风`、`全片听感` 从初始化起锁定；执行时校验整个原始输入的指纹和九项锁定值，03、04 再核验有效参数，04 从中提取四项视频生成规格。阶段00～03共享一个 DSH `session_id`，每条命令只提交一个文本阶段。阶段04仍绑定同一个 `run_id`/`session_id`，但它不是第四轮聊天：DSH 插件创建单独的视频 `task_id`。

## 展示搭配的素材传递

`scripts/matching.py` 统一搭配素材编号、来源、有效版本和结果校验；各阶段见上表，字段与补图协议见[展示搭配](matching.md)。

## run、attempt 与 workspace

- **run**：一次完整业务任务。输入快照、00处理图、三个创作文本阶段和04视频任务都归到同一个 run 目录。
- **attempt**：某阶段的一次执行。失败重试建新 attempt，state 指向当前采用结果；旧尝试不覆盖。
- **workspace**：DSH 执行工具时的工作目录，容纳草稿、临时 Python、辅助检查输出。它不是最终成果目录。
- **reports**：从任务记录整理出的审计与复盘；它与稳定的项目文档分开。

新建本地任务默认把 DSH cwd 设置为 `runs/<run_id>/workspace/`。工作区说明要求把临时稿放在当前目录或 `.tmp/`。这是工作目录和指令隔离，不是操作系统级沙箱：模型仍可能通过绝对路径访问获准的其他文件；需要强制文件隔离时应由 DSH 服务端文件策略实施。

历史会话保留原来的 server_cwd，以免修改历史身份或错误影响已有 DSH 运行。旧任务适合查看、collect；全新 case 使用 init 创建新 run。远端 DSH 需要显式指定已创建的、该任务独享的服务器工作目录，服务端 workspace 不会自动镜像回客户端。

## skills 到底从哪里加载

“安装进 DSH”与“此次实际加载哪个副本”是两回事。运行请求只传 PE、业务 JSON、图片回执与 skill 名字，不传 skill 压缩包。DSH 在服务端自行发现 skills。

此前真实记录中，02 和03 的 skill 工具返回项目 `.agents/skills/` 为基目录。即使 cwd 改为项目内部的 run/workspace，仍可能发现祖先目录中的项目 skills，因此不能宣称这两个文本阶段只依赖全局副本。04 的媒体加载路径不同：视频插件明确从 DSH_HOME/skills 直接解析资产，不依赖模型的 skill 工具调用；准备结果会保存 `source: dsh-installed-skill`、skill 名称、资产 ID 和 SHA256，并与项目 manifest 比较。若将来要验证01～03只使用全局 skill 副本，应把服务端 cwd 放在项目之外并检查 skill 工具返回的 Base directory。

## 素材与 URL 的归属

| 内容 | 保存位置 | 是否属于单次 run |
| --- | --- | --- |
| 主播、服装、场地原图/线稿和声音原件 | skill references | 否，长期源素材 |
| 商品图和原始业务参数 | cases | 否，可复用 case 输入 |
| 本次原图快照、处理图及有效清单 | run 的 `inputs/` 与 00 attempt | 是 |
| 04实际媒体版本、来源职责、资产 ID、SHA256 | 04 attempt/assets.json | 是 |
| DSH提交时实际传输方式和TOS URI | 本机 DSH 时为 04 attempt/server/submitted-inputs.json | 是，提交后产生 |
| 已知上传对象的 SHA256→TOS URI 缓存 | DSH配置的 assetCacheRoot（本机当前为项目 `.local/assets/`） | 否，跨 run 共享私有状态 |
| 短期签名 URL | DSH服务端只在请求中临时使用 | 不是长期素材身份 |

DSH 服务端按 SHA256 查跨 run 缓存，并验证 TOS 对象；缺失时上传，再生成本次请求的短期签名引用。不能凭同路径同文件名就认定内容没变。

## 第四步与素材管理

源码插件版本为 `0.4.0`；运行前检查现有 `63646` 实例的 doctor 回报，搭配素材需要 `matchingReferences: true`。04按02编剧稿中的选定编号与启用状态，从当前服务的 `DSH_HOME/skills` 解析主播、音色和场地资产，未设置 `DSH_HOME` 时才用 `~/.dsh`；显式 `skillRoot` 可覆盖该位置。当前本机该端口使用 `~/.dsh-headless`，安装方法见运行指南。素材检查 manifest 的 SHA256，返回素材与项目清单校验。商品图由 Python 客户端通过认证的 DSH Web RPC 分块上传，服务端快照到对应 attempt，插件不接受调用方提供的任意服务器路径。00的人脸处理也在 DSH 服务端用 Pillow 执行，处理图分块取回本次 run。

DSH 插件从它自己的 `volcengine-ark` provider 配置读取 `apiKeyEnv` 凭证引用访问 Seedance。TOS 素材链路完全直连：服务端按内容 SHA256 复用/上传对象（签名 PUT 直传 + HEAD 核对长度），下载 URL 用同一对签名密钥按官方 TOS4-HMAC-SHA256 规范本地签发；签名实现内置于插件并有官方测试向量的离线单测。密钥引用 `TOS_ACCESS_KEY_ID` / `TOS_SECRET_ACCESS_KEY`，经当前实例的 `$DSH_HOME/.env` 注入，对应 IAM 用户只授予读写 `ai-for-ads/assets/*` 前缀，不依赖任何 CLI 或登录会话。签名 URL 提交前用 Range 请求做匿名可读性探测，不可读时显式失败，不回退 data URL。客户端不接触 provider key 与签名密钥；`config/video_stage.json` 的 `tosBucket` 在 prepare 时与服务端核对。`prepare`负责上传和核对，`run 04`才创建视频生成任务，`collect 04`只查询同一 `task_id` 并取回视频。导演稿保存为 `system.md` 审计快照；由于 contents API没有独立 system role，远端收到的是导演稿和 user prompt 合并后的文本。

失败或状态未知的提交保留在同一 run 的旧 attempt 中，重试另建 attempt，不覆盖已有证据。

本机部署时 DSH 插件把任务记录保存在配置的 `runsRoot`，此处是项目 `runs/` 内当前 attempt 的 `server/`；客户端也在同一个 attempt 保存请求快照、素材清单、状态和最终 MP4。云端部署时服务端任务记录仍留在云端 DSH 的 runsRoot，客户端通过 DSH RPC 收取状态与视频文件；服务端调试明细不会自动复制回本地。

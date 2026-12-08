# AI 视频工坊

本仓库包含四条创作链路、一个尚未接入后端的网页设计稿，以及 YY 视频生成脚本。当前网页 [`video-creator.html`](video-creator.html) 的“开始 AI 视频创作”只创建页面内的任务记录；真正运行须使用下方 CLI。网页的简易模式和主播模式可填写，AI 剧本增强按钮禁用，复刻和漫剧尚未开放。

## 选择链路

| 链路 | 提示词目录 | 当前入口 | 文本阶段 |
| --- | --- | --- | --- |
| 主播基础版 | `prompts/anchor/lean/v20261201/` | `run_pipeline.py init --prompt-set anchor/lean/v20261201` | step0 → step1 → step2 → step3 一次审修 → step4 |
| 主播基础版 v2 | `prompts/anchor/lean/v20261206/` | `run_pipeline.py init --prompt-set anchor/lean/v20261206` | 同上；重做时 `run <run_id> step5 --feedback "..."` 再重新 `prepare` |
| 主播 VIP | `prompts/anchor/vip/v20261201/` | `run_pipeline.py` CLI 默认 | 同上，使用 VIP 编剧与导演 PE |
| 简易模式 | `prompts/easy/v20261201/` | `easy_video.py` | 无文本阶段；用户视频提示词和商品／搭配图直送 YY |
| AI 剧本增强 | `prompts/enhance/v20261201/` | `run_pipeline.py init --prompt-set enhance/v20261201` | step0/step1 复用 Anchor Lean PE，step2/step3/step4 使用增强 PE；step_final 不带主播、场地或音色 |

`chain.json` 定义阶段、审修目标和可选的 PE 引用；新 run 会把链路快照到 `state.json`。旧名称 `lean_20261201`、`vip_20261201` 等可作为别名读取，新 run 存规范目录名。四套 PE 的当前文字是创作要求的来源，运行脚本只负责输入传递、状态、资产与视频请求。

v2（`anchor/lean/v20261206` 与当前默认的 `anchor/lean/v20261208`）只有一个混合图片池：所有图一起上传，不使用 `matching_images`，编号就是上传顺序。step1／step2 决定每张图的角色，step_final 按角色分组描述；`prepare` 不再需要 `--product-index`。详见 [v2 实现口径](docs/lean-minimal-v2.md#13-v20261206-的实现口径)。

## 运行主播或增强链路

文本阶段默认直连（`TEXT_BACKEND=direct`），按阶段调用模型，不需要 DSH。把 `TEXT_BACKEND` 设为 `dsh` 才走 DSH Web，此时需要已安装的插件与相关 skills，默认地址为 `http://127.0.0.1:63646/`。直连使用 `DIRECT_PROVIDER`（默认 google）与对应的 key，详见 [直连文本后端](docs/direct-backend.md)。先看 [运行指南](docs/runbook.md) 完成环境检查。

```sh
python3 -B scripts/run_pipeline.py login
python3 -B scripts/run_pipeline.py doctor
python3 -B scripts/run_pipeline.py init --case cases/cushion-1/case.json
# 从输出记下 run_id，以下每条命令只执行一个阶段
python3 -B scripts/run_pipeline.py run <run_id> step0
python3 -B scripts/run_pipeline.py run <run_id> step1
python3 -B scripts/run_pipeline.py run <run_id> step2
python3 -B scripts/run_pipeline.py run <run_id> step4
python3 -B scripts/run_pipeline.py prepare <run_id> step_final --product-index 1
python3 -B scripts/run_pipeline.py run <run_id> step_final
python3 -B scripts/run_pipeline.py collect <run_id> step_final
```

上面的示例用默认 VIP 链路；`cases/*` 现在是 v2 形态（混合图片池，没有 `matching_images`），跑 v1 需要另建带 `matching/` 的 case。v2 的命令见 [运行指南](docs/runbook.md#lean-v2anchorleanv20261206)。

增强链路需提供顶层 `分镜剧本` 和仅含 `视频时长`、`清晰度`、`画幅` 的 `制作参数`，在 `init` 时指定 `--prompt-set enhance/v20261201`。共享的 step0 按 `创作模式` 区分主播与增强模式，增强模式只读取三项规格。各阶段不会自动启动下一阶段；`prepare` 只准备素材，`run ... step_final` 才提交付费生成。等待超时使用 `collect` 查询原任务。默认视频配置是 [video_stage.json](config/video_stage.json) 中的 YY；`yy_router.py` 可按 [policy.json](config/yy/policy.json) 执行自动回退。模型目录见 [YY 路线说明](docs/yy-video-route.md)。

## 运行简易模式

简易模式使用独立 CLI。输入只包含商品资料、用户视频提示词及三项制作参数，商品图与搭配图合计最多 8 张。图片会按商品图在前、搭配图在后的顺序编号；用户提示词不会被改写。

```sh
python3 -B scripts/easy_video.py init --input /path/to/input.json --image /path/to/product.jpg
python3 -B scripts/easy_video.py prepare --run-id <easy-run-id>
python3 -B scripts/easy_video.py submit --run-id <easy-run-id>
python3 -B scripts/easy_video.py collect --run-id <easy-run-id>
```

输入样式见 [简易链路说明](prompts/easy/v20261201/README.md)。`submit` 会创建付费任务；`status` 和 `collect` 查询同一任务。提交结果不明或查询失败时保留原任务，禁止自动重发。

## 文件与边界

- `cases/` 是可复用输入；`runs/` 保存每次任务的输入快照、阶段回复、素材版本、视频任务和日志；`.local/` 保存本机私有状态。媒体字节不进 Git，skill 资产以各自的 `assets.json` 和 TOS 对象为准。
- `scripts/contracts.py` 与 `scripts/lean_contracts.py` 只做离线检查。PE 返回“不正常”、非 JSON 或缺字段时保留原文，继续交给下游；同一 run 的每个文本阶段只提交一次，`--retry` 也不能重提，重做须新建 run。step3 只审修一次，超时用 `collect` 查询。搭配内容问题记入 `reports/content-issues.log`，可识别的部分继续使用。文件、会话、参数快照和视频素材仍做运行检查，故障不会触发 PE 重跑。
- 主播模式锁定页面选定的时长、清晰度、画幅、语音语言；音频和主播出镜固定为“是”。其余设置缺省时补默认值，客户要求修改且编剧采用后写入 `制作参数调整`。新 run 记录 `production_rules=anchor-four-v1`，没有该标记的旧 run 仍按十项规则校验。

更多细节见 [架构](docs/architecture.md)、[运行指南](docs/runbook.md)、[展示搭配](docs/matching.md)、[网页服务契约草案](docs/web-service-contract.md)、[项目文件盘点](docs/project-inventory.md) 和 [服务器与 SSH 连接信息](docs/server.md)。

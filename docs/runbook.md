# 运行指南

## 1. 确认环境

本项目的 Anchor／Enhance 文本阶段连接已有 DSH Web，默认 `http://127.0.0.1:63646/`；Easy 直接调用 YY。客户端不会启动 DSH 服务。首次使用或更新插件、skill 后，在项目根目录检查：

```sh
python3 -B scripts/install_skills.py --check
python3 -B scripts/run_pipeline.py login
python3 -B scripts/run_pipeline.py doctor
```

`install_skills.py --update` 会先备份再同步完整 skill 包；媒体字节不入 Git，缺失副本可用 `python3 -B scripts/sync_assets.py --fetch` 按 `assets.json` 的哈希从 TOS 取回。插件安装与服务重启要针对实际运行的 DSH_HOME，不把源码已更新误认为服务已更新。YY 模型目录及 TOS 配置见 [YY 路线](yy-video-route.md) 和 [config/yy/README.md](../config/yy/README.md)。

## 2. Anchor Lean／VIP

`cases/<name>/case.json` 指向 `input.json` 和商品图，可选 `matching_images`。Anchor 必填时长、清晰度、画幅、语音语言；音频和主播出镜由脚本固定为“是”，其余设置补默认值，规则见 [架构](architecture.md#制作参数规则)。初始化后输入和图片会快照进新的 run，后续修改原 case 不改变已创建任务。

仓库里的 `cases/*` 现在是 v2 形态：只有 `input` 和 `images`，搭配图也在 `images/` 里，`input.json` 不带 `补充文件`、`编剧名字`、`剧情构想数量`。用 v1 链路跑这些 case 时，v1 会把 `images/` 里的搭配图当商品图，需要另建带 `matching/` 的 case。`客户指定主播`、`客户指定主播基础穿搭`、`场地名字` 留空时回落到默认 Z001／C002／P002；`商品详情` 留空时 step0/step1 收不到该字段，只靠图片和创作要求。

```sh
python3 -B scripts/run_pipeline.py init --case cases/cushion-1/case.json
# Lean：在上条命令添加 --prompt-set anchor/lean/v20261201
# 从输出取得 ads-... 的 run_id
python3 -B scripts/run_pipeline.py run <run_id> step0
python3 -B scripts/run_pipeline.py run <run_id> step1
python3 -B scripts/run_pipeline.py run <run_id> step2
python3 -B scripts/run_pipeline.py run <run_id> step4
python3 -B scripts/run_pipeline.py prepare <run_id> step_final --product-index 1
python3 -B scripts/run_pipeline.py run <run_id> step_final
python3 -B scripts/run_pipeline.py collect <run_id> step_final
```

CLI 默认使用 `anchor/vip/v20261201`；运行 Lean 时在 init 加 `--prompt-set anchor/lean/v20261201`。每条 `run` 只执行一个阶段，step2 后自动进行一次 step3 审修，step4 没有独立审修。运行中断或等待超时，用 `collect <run_id> <stage>` 查询同一会话；不要重新提交。`prepare` 会检查有效商品图、已采用搭配图、主播／场地／音色（如适用）、提示词长度及模型素材上限，但不创建付费任务。模型和参考图选择变更后要重新准备；已提交的任务不得重选。

### Lean v2（`anchor/lean/v20261206`）

```sh
python3 -B scripts/run_pipeline.py init --case cases/cushion-1/case.json --prompt-set anchor/lean/v20261206
python3 -B scripts/run_pipeline.py run <run_id> step0
python3 -B scripts/run_pipeline.py run <run_id> step1
python3 -B scripts/run_pipeline.py run <run_id> step2
python3 -B scripts/run_pipeline.py run <run_id> step4
python3 -B scripts/run_pipeline.py prepare <run_id> step_final
python3 -B scripts/run_pipeline.py run <run_id> step_final
python3 -B scripts/run_pipeline.py collect <run_id> step_final
# 重做：客户看完视频后写反馈，可重复多轮
python3 -B scripts/run_pipeline.py run <run_id> step5 --feedback "第二镜动作太快，结果没看清"
python3 -B scripts/run_pipeline.py prepare <run_id> step_final
python3 -B scripts/run_pipeline.py run <run_id> step_final
```

与 v1 的差别：

- `input.json` 必须有非空的 `商品名称`，否则 `init` 报错。
- 图片是一个混合池，`case.json` 不写 `matching_images`（写了会被忽略并记入 `state.matching_images_ignored`）；`prepare` 不需要 `--product-index`，主参考由 step2 的 `本片设定.主参考图片序号` 决定。
- `input.json` 可写 `视频模型id` 作为模型选择起点；`--model` 仍是权威值。
- `init` 会在没有 YY 模型支持锁定设置时报错；`prepare` 按本次请求筛选能跑的模型并记录候选链。
- 文本阶段可切到直连后端：`TEXT_BACKEND=direct`（`DIRECT_PROVIDER=google|ark`），此时人脸遮盖在本地完成。
- v2 用 lean 家族的模型配置（`config/stage_models_lean.json` 或直连的 `_google`／`_ark` 变体），它们包含 step5；不要用 `config/stage_models.json` 跑 v2。

## 3. Enhance

输入顶层必须有用户的 `分镜剧本`，制作参数只含 `视频时长`、`清晰度`、`画幅`。`step0`/`step1` 通过 `chain.json.prompts` 复用 Anchor Lean PE；后面使用 `prompts/enhance/v20261201/`。视频阶段不带主播、场地和音色，商品图仍需在准备时显式选择。运行命令与 Anchor 相同，只在初始化时加：

```sh
python3 -B scripts/run_pipeline.py init --input /path/to/enhance-input.json \
  --image /path/to/product.jpg --prompt-set enhance/v20261201
```

共享 step0 接收 `创作模式=增强模式`，只读取三项规格，不要求主播或语言设置。

## 4. Easy

Easy 无 DSH 文本阶段，不用 `run_pipeline.py init`。它只接收商品图、可选搭配图及用户原文；`prepare` 会生成参考清单并核验图片，`submit` 才创建 YY 付费任务。

```sh
python3 -B scripts/easy_video.py init --input /path/to/easy-input.json \
  --image /path/to/product.jpg --matching /path/to/matching.jpg
python3 -B scripts/easy_video.py prepare --run-id <easy-run-id>
python3 -B scripts/easy_video.py submit --run-id <easy-run-id>
python3 -B scripts/easy_video.py status --run-id <easy-run-id>
python3 -B scripts/easy_video.py collect --run-id <easy-run-id>
```

提示词最多 4000 字，商品图与搭配图合计最多 8 张，单张最大 19 MB。使用自定义目录时，每条命令都在子命令前加同一 `--runs-root /path/to/runs`；输入和 attempt 会写在该目录内。详见 [Easy 说明](../prompts/easy/v20261201/README.md)。

## 5. 状态、日志与恢复

- `runs/<run_id>/state.json` 是调度状态；`attempts/` 记录实际阶段输入、PE、模型、原始回复和素材快照。run 根目录的 `README.md` 是该任务的产物导航。
- 文本回合完成后保留原文；解析失败写 `result.txt`，可解析写 JSON。“不正常”、非 JSON 和缺字段不作为阶段阻断条件。编剧初稿为空时跳过审修并交给导演；审修失败或无输出时沿用初稿。同一 run 的文本阶段及其审修各只提交一次，`--retry` 不能重提文本阶段，重做须新建 run。step_final 仍需要可用的导演文本和真实素材；搭配内容缺字段或引用不明时，能识别的部分继续使用，问题写入 `reports/content-issues.log`。真实文件、哈希或规格错误会报错，不会重跑 PE。
- step_final 的 `prepared` 表示未提交。准备、提交或状态未知时先 `collect`；不能仅因等待超时就重发。YY 提交前会记录 `submission-unknown`，收到 task_id 后立即写回；查询出错仍保留原任务。若 YY 本地没有 task_id，须先核对 provider 记录，不能自动重发；`reconcile` 仅用于旧 DSH 路线。YY 自动回退使用 `python3 -B scripts/yy_router.py <run_id>`，错误留在 `reports/model-errors.log`，达到策略上限后暂停请求。
- 新运行规则不改写历史 run。旧名称如 `lean_20261201` 可解析为当前目录；旧 run 的阶段快照和旧素材仍按原记录核查，不能用新 PE 倒填历史结果。

网页 [`video-creator.html`](../video-creator.html) 当前只模拟任务列表、商品资产库与发布中心，没有调用以上命令，也不实际付费生成或发布。网页后端接口仍是 [设计契约](web-service-contract.md)。

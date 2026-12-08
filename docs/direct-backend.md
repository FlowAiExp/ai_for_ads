# 直连文本后端

本文说明 `TEXT_BACKEND=direct` 这条链路：文本阶段不走 DSH，直接调用模型接口。现在默认就是直连；把 `TEXT_BACKEND` 设为 `dsh` 才会回到 DSH 会话。

## 边界

| 层 | DSH 后端 | 直连后端 |
| :--- | :--- | :--- |
| step0 / step1 / step2 / 审修 / step4 | DSH 会话，agent 用工具读档案 | 一次 HTTP 调用，档案内联进提示词 |
| 视频 prepare / submit / collect | YY、好猫直连；方舟 Seedance 走 DSH 插件 | **支持 YY、好猫直连** |
| PE 文件 | 共用 | 共用 |
| payload 组装 | 共用 `build_stage_payload` | 共用同一函数 |
| 产物契约 | `attempts/<stage>-*/` | 同构，目录名带 `-direct-` |

方舟 Seedance 视频需要 DSH 插件进程内直连方舟，直连后端**有意不支持**。`init` 阶段就会拒绝这种组合，不会跑到视频才失败。

直连 `init` 使用本地 run 标识，不请求 DSH 创建会话。CLI 需由运行环境提供凭证；Web 启动时还会读取项目 `.env`。DSH 的凭证不会自动当作直连凭证使用。

## 开关

| 变量 | 取值 | 作用 |
| :--- | :--- | :--- |
| `TEXT_BACKEND` | `direct`（默认）/ `dsh` | 文本阶段走哪条路 |
| `DIRECT_PROVIDER` | `google`（默认）/ `volcengine-ark` | 直连调哪家模型 |
| `ARK_API_KEY` / `ARK_BASE_URL` | — | 方舟直连所需凭证 |
| `GEMINI_API_KEY` / `GEMINI_BASE_URL` | — | Gemini 直连所需凭证 |

同机部署两个端口时，用同一镜像、不同环境变量区分即可。

## 档案内联规则

直连拿不到 DSH 的 `skill`/`read` 工具，所以 `scripts/skill_loader.py` 把档案正文拼进用户消息，位置在业务 JSON 之前。

| 阶段 | 注入内容 |
| :--- | :--- |
| v1208 step2 编剧 | 所选主播身份、外形与声音边界，整套穿搭描述，场地描述及使用限制；附选择理由、步骤取舍、声画分工三类方法摘录，供按需使用；不附完整 skill、资产表、定妆拍法或剧情案例 |
| v1208 step4 导演 | 不注入外部 skill；使用独立导演 PE、商品事实和编剧稿 |
| 其他版本 step2 编剧 | 主播档案、基础穿搭档案、场地档案 + 编剧 SKILL、完整方法、一份示意稿 |
| 其他版本 step4 导演 | 导演 `SKILL.md`、导演方法与完整分镜示例；完整模式再加 handbook；不重复注入主播与场地 |
| enhance 模式 | 跳过主播、穿搭、场地，只留方法论 |
| step0 / step1 | 不注入 |

v1208 的版本判断为 `anchor/lean/v20261208`。所选档案不存在、编号无映射或必要章节缺失时明确报错，不静默漏拼；可选方法不存在时依 PE 创作。方法只摘取完整的方法章节，排除详细示例，不按字数截断句子。

主播种草（口播）新建 run 默认使用 `anchor/lean/v20261208`，与 video_gen 的口播模式同一套 PE。该版本只有一个混合图片池：网页上的商品图与搭配图在 init 时合并为一个池，搭配说明仍作为 `搭配要求` 传入，不再走 `matching_images`。

DSH 可以按需读取文件，直连一次提供选定正文和方法摘录，由模型决定怎样使用，二者不会逐字一致。拼接顺序为系统 PE → 用户消息中的档案与可选方法 → 业务 JSON → 输出要求；模型没有额外文件工具。

## 模型参数与超时

直连初始化默认按 `DIRECT_PROVIDER` 选择模型表：Google 使用 `stage_models_lean_google.json`，方舟使用 `stage_models_lean.json`；显式模型表和覆盖参数仍按原规则生效，已有 run 使用其保存的 `stage_models`。

方舟请求分别传递思考开关与 `reasoning_effort`，不再仅开启思考却遗漏强度。Gemini 3 使用 `generationConfig.thinkingConfig.thinkingLevel`。当前 Gemini 3.8 Flash 与 3.1 Pro 无法完全关闭思考，配置 `off` 时使用最低的 `low`，并在 `model.json` 中记录 `effective_reasoning_effort`；不能将它解读为真正关闭。参数依据：[方舟 Chat API](https://docs.volcengine.com/docs/ark/chat-api?lang=zh)、[Gemini 思考配置](https://ai.google.dev/gemini-api/docs/thinking)。

客户端默认单次 HTTP 等待从 240 秒调为 600 秒，减少较长文本阶段提前超时；这不是整个工作流的总时限。未知 provider 明确拒绝，不自动改调 Google。凭证检查在请求状态落盘之前完成，缺 Key 不再留下“可能已提交”状态。

step2 初稿先保存为采用稿，再进入自动快修，保证共享的快修输入能读到 `adopted.txt`；快修请求失败时继续保留初稿。系统 PE、业务 JSON、实际用户消息和模型信息分别保留在尝试目录，便于核对拼接。

## 图片

文本阶段的图片以 base64 内联发送。Gemini 原生接口只接受 inline data 或 Files API 的 `file_uri`，不接受任意公网 URL；方舟也接受 data URI，所以两条路统一用内联。

视频阶段不受影响：YY 的素材引用一直走 TOS 公共直链（`config/yy/models.json` 的 `tos.public_read: true`），签名 URL 只在私有桶场景启用。

## 与 DSH 的已知差异

- **结果不逐字相同**：模型厂商、上下文供给方式都不同，比较的是结构完整性和关键约束，不是文本相等。
- **审修语义**：DSH 是独立会话并可 `collect` 续查；直连是第二次同步请求，失败需重跑 `review`，没有待收集状态。
- **防重复提交**：DSH 靠会话的 `submission-unknown`；直连靠本地 state 的同一字段，提交前先落盘。

## 排查

```bash
# 当前任务的文本后端与模型
cat runs/<run_id>/attempts/step0-*/model.json

# 直连是否真的注入了档案（step2 起才有）
ls -l runs/<run_id>/attempts/step2-*/skill-context.md

# 实际发送的拼接文本；系统指令另存 system.md
cat runs/<run_id>/attempts/step2-*/user-prompt.txt

# 视频路线
cat config/video_stage.json
```

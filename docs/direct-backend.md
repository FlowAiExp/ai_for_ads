# 直连文本后端

本文说明 `TEXT_BACKEND=direct` 这条可选链路：文本阶段不走 DSH，直接调用模型接口。默认仍是 DSH，不设置环境变量时行为完全不变。

## 边界

| 层 | DSH 后端 | 直连后端 |
| :--- | :--- | :--- |
| step0 / step1 / step2 / 审修 / step4 | DSH 会话，agent 用工具读档案 | 一次 HTTP 调用，档案内联进提示词 |
| 视频 prepare / submit / collect | YY 直连；方舟 Seedance 走 DSH 插件 | **只支持 YY 直连** |
| PE 文件 | 共用 | 共用 |
| payload 组装 | 共用 `build_stage_payload` | 共用同一函数 |
| 产物契约 | `attempts/<stage>-*/` | 同构，目录名带 `-direct-` |

方舟 Seedance 视频需要 DSH 插件进程内直连方舟，直连后端**有意不支持**。`init` 阶段就会拒绝这种组合，不会跑到视频才失败。

## 开关

| 变量 | 取值 | 作用 |
| :--- | :--- | :--- |
| `TEXT_BACKEND` | `dsh`（默认）/ `direct` | 文本阶段走哪条路 |
| `DIRECT_PROVIDER` | `google`（默认）/ `volcengine-ark` | 直连调哪家模型 |
| `ARK_API_KEY` / `ARK_BASE_URL` | — | 方舟直连所需凭证 |
| `GEMINI_API_KEY` / `GEMINI_BASE_URL` | — | Gemini 直连所需凭证 |

同机部署两个端口时，用同一镜像、不同环境变量区分即可。

## 档案内联规则

直连拿不到 DSH 的 `skill`/`read` 工具，所以 `scripts/skill_loader.py` 把档案正文拼进用户消息，位置在业务 JSON 之前。

| 阶段 | 注入内容 |
| :--- | :--- |
| step2 编剧 | 主播档案、基础穿搭档案、场地档案 + 编剧 SKILL、完整方法、一份示意稿；不注入知识索引与来源表（不可跟随链接） |
| step4 导演 | 注入导演 `SKILL.md` + 导演方法 + 一份完整分镜示例；完整模式再加 `director-handbook.md`；不重复注入主播与场地 |
| enhance 模式 | 跳过主播、穿搭、场地，只留方法论 |
| step0 / step1 | 不注入 |

这是直连与 DSH 结果不会逐字一致的主要原因之一：DSH 让模型按需读，直连是一次性全量给。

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

# 视频路线
cat config/video_stage.json
```

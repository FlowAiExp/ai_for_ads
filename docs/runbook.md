# 运行指南

## 1. 准备已有 DSH Web

本机服务为 `http://127.0.0.1:63646/`，由 `ai.deepseek.harness.web-fixed` LaunchAgent 管理，数据目录为 `~/.dsh-headless`。其他部署先确认实际 `DSH_HOME`；插件、skills、凭证和 `.env` 应属于同一实例，客户端不另起服务。

先安装完整 skills 和插件：

```sh
export DSH_HOME="$HOME/.dsh-headless"
python3 -B scripts/install_skills.py --update
dsh plugin --profile web add file:/Users/montxiao/ai_for_ads/dsh-plugin
```

`--update` 会备份旧 skills。更新已有插件时先执行 `dsh plugin --profile web remove dsh-ads-video` 再 add，避免 pnpm 的本地包缓存；不依赖硬链接同步。确认 `$DSH_HOME/profiles/web/package.json` 的 `dsh.profile.bundles` 包含 `dsh-ads-video`，安装依赖不会自动启用 bundle。

`dsh` 未在 PATH 时，本机 CLI 为 `/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh`，调用时将整个路径加引号。

重启现有服务，再登录、检查：

```sh
launchctl kickstart -k gui/$(id -u)/ai.deepseek.harness.web-fixed
python3 -B scripts/run_pipeline.py login
python3 -B scripts/run_pipeline.py doctor
```

确认文本、视频插件均为 `0.4.0`，`matchingReferences`、`credentialConfigured`、`tosConfigured`、`tosSignerConfigured` 为 true，且模型目录含配置中的 00～03 模型。00 图片处理还需服务端 `python3` 和 Pillow。

模型路由与凭证使用该 Web 实例的配置。TOS 签名密钥引用为 `TOS_ACCESS_KEY_ID`、`TOS_SECRET_ACCESS_KEY`，由 `$DSH_HOME/.env`（权限0600）注入，重启后生效；`tosBucket` 须与 `config/video_stage.json` 一致。签名和传输机制见[架构说明](architecture.md#第四步与素材管理)。

PE 在阶段提交时读取，无需安装；已成功阶段不会随源码更新重写，新输入或新规则应新建 run。页面仅作预览，业务执行使用 case 和命令行。

登录链接/token 通过不回显的交互输入，cookie 保存在 `.local/dsh/cookies.txt`，不提交 Git；过期时重新 login。

## 2. 维护 case 输入

鞋子示例位于 `cases/shoes/`：

```json
{
  "input": "input.json",
  "images": [
    "images/商品图1.png",
    "images/商品图2.png",
    "images/商品图3.png",
    "images/商品图4.png"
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
  "制作参数": {"视频时长": 15, "清晰度": "720p", "是否生成音频": true, "主播是否穿戴": "是", "语音语言": "英文", "主播是否口播": "是", "画幅": "9:16", "画风": "真人感", "全片听感": "现场听感"}
}
```

上例仅展示客户文本和制作参数；实际 case 可保留主播、场地等业务配置。`case.json` 的 `images` 只列商品视觉图和模特演示图，不列补充资料内的图片。文件解析在场外完成，当前客户端只接收整理好的文本；图片模块的原图仍由 00 识别人脸并摘录可读文字。九项制作设置由业务界面选定并在本次 run 内锁定；其中口播选“是”须有主播台词，穿戴选“是”须展示目标商品穿戴，不可实现时阻断。创作要求若明确提出相反设置，00 会返回“不正常”和原因。初始化后修改输入须新建 run。每个新 case 建自己的文件夹和清单，路径不能逃出 case 目录，生成结果写入 runs。

`主播是否穿戴` 只针对售卖的目标商品，不针对搭配物。非穿戴商品应选“否”或“自动”，仍可按出镜设置安排人物展示、接触或讲解；不要直接复用服装 case 的“是”。

00 的 `客户信息整理` 按来源保存图片文字、商品资料、创作要求、客户表达重点、创作参考和疑点。01 接收客户原文、整理结果与全部有效视觉图；02 接收整理结果与 01 的商品理解，不重新接收客户原文。参考脚本的完整原文由 00 的 `创作参考` 保留给 02；03 从 02 编剧稿承接已采用范围。

搭配输入及可选补图清单见[展示搭配](matching.md)。搭配图不混入商品图列表；没有搭配的旧清单无需修改。

## 3. 初始化并逐段执行

```sh
python3 -B scripts/run_pipeline.py init --case cases/shoes/case.json
```

返回 run_id 与实际 session_id。初始化保存输入与图片副本、模型表、skills 发现列表，并创建专用工作区，不推理。

默认模型配置：

| 阶段 | provider | model | 推理等级 |
| --- | --- | --- | --- |
| 00 | volcengine-ark | deepseek-v4-1-flash-261017 | high |
| 01 | volcengine-ark | doubao-seed-2-1-pro-260915 | high |
| 02 | volcengine-ark | deepseek-v4-1-flash-261017 | high |
| 03 | volcengine-ark | deepseek-v4-1-flash-261017 | high |

同一个 run 只创建一个 DSH Web `session_id`。00、01、02、03 逐条在此会话中提交，不会自动触发下一步。00 会整理创作要求、商品详情、补充文件与图片文字，检查九项锁定设置并定位人脸，再产生 `image-manifest.json`：每张原图只对应一张有效图，未修改图沿用原图，修改图指向 00 attempt 的 `processed/`。02 成功后还会保存 `effective-production.json`：原始制作参数加上编剧允许调整的非锁定字段，03 读取它。每步完成后查看 run 的导航、状态和当前 attempt 结果。

```sh
python3 -B scripts/run_pipeline.py run <run_id> 00
python3 -B scripts/run_pipeline.py run <run_id> 01
python3 -B scripts/run_pipeline.py show <run_id>
# 打开 runs/<run_id>/README.md 查看产物，确认后自行执行下一条。
python3 -B scripts/run_pipeline.py run <run_id> 02
python3 -B scripts/run_pipeline.py run <run_id> 03
```

仍支持显式 `init --input <JSON> --image <图> --image <图>`，但不能和 --case 混用。自定义模型表使用 --stage-models；模型映射在初始化时固定，已有 run 不会跟随配置文件悄悄更换。

## 4. 等待、失败和重试

```sh
python3 -B scripts/run_pipeline.py collect <run_id> 02
```

run 默认等待600秒，超时不代表远端任务失败。collect 只查询已有提交，不创建会话、不重发 prompt。遇到 DSH 人工输入/审批时，在原 Web 会话处理，再 collect。

00～03 明确结束的 failed/blocked 阶段可显式 `run <run_id> <stage> --retry`。submitted/submission-unknown 使用 collect；成功阶段不可覆盖，有后续阶段时不能重写上游。需要修改成功上游输入，应初始化新 run。04 另有视频服务端 attempt 状态：准备完成后 `run 04` 才提交生成；提交结果未知或已排队时只用 `collect 04`，不要重复提交。

JSON 检查失败会保留 raw.txt 和 events.json，不自动修成另一份“成功”输出。基础结构检查不证明商品事实、口播效果和视频语义全部正确。

## 5. 第四步如何调用

每个 run 的入口是 `runs/<run_id>/README.md`，由调度器自动维护。04 的 attempt 文件随状态产生，失败或重试另建 attempt，不覆盖已有证据：

- 准备阶段：`system.md`（导演稿快照）、`user-prompt-template.md`、已填素材编号的 `user-prompt.txt`、与服务端一致的 `prompt.txt`、`media-map.json`、`prepare-request.json`、`uploaded-products.json`、`assets.json`、`prepared.json`。
- 本机 DSH 服务端状态位于该 attempt 下的 `server/`：有 task identity、skills 媒体快照和 `task.json`；真正提交后增加 `submitted-inputs.json` 与任务记录。
- 提交/收取后，客户端 attempt 增加 `submit-request.json`、`submit-result.json`、`task-latest.json`、`download.json` 和 `generated/video.mp4`。

提交结果未知时先 `collect` 查回 DSH 侧任务状态，不要重复提交已有 task_id。

### 用 DSH 执行04

先完成本 run 的00～03。04根据02的“本片创作基础”中所选主播、基础穿搭、场地及口播情况，从 DSH 已安装 skills 读取对应媒体；不会固定使用 C002 或客厅。目前 04 的媒体准备只支持 `ecommerce-hosts` 和 `ecommerce-locations`，按启用状态读取主播和基础穿搭；无人或仅声音的商品组合展示可省略主播图。若编剧选择尚无实际场地图的创作补充场地，准备阶段也会阻断。02 采用的搭配图自动从本次有效版本加载，与商品图共用 9 张图片上限；03 的建议图片可通过 `--matching-assets` 挂接。商品图序号必须显式选择，读取的是00清单中的有效版本。当前配置的视频模型为 `doubao-seedance-2-0-fast-260128`；视频生成使用九项锁定设置中的片长、画幅、清晰度和生成音频开关。以下示例只选商品图2、3、4：

```sh
python3 -B scripts/run_pipeline.py prepare <run_id> 04 --product-index 2 --product-index 3 --product-index 4
```

准备阶段会把商品图通过 DSH Web RPC 分块上传，并在 DSH 服务端读取安装好的 skills；返回的 skill 资产会与项目清单按 SHA256/字节数核对。它不会调用 Seedance，也不会产生视频生成费用。先检查 `attempts/04-dsh-*/media-map.json`（图片和音频各自的序号、职责及哈希）、`assets.json`、`prompt.txt`、`prepared.json`，确认主播、音色、场景、商品图选择和导演稿。准备成功后显式提交：

```sh
python3 -B scripts/run_pipeline.py run <run_id> 04
```

这条命令会向 Seedance 创建视频任务，产生模型费用。之后只用 collect 轮询同一个 task_id 并在成功后取回视频，不会重提：

```sh
python3 -B scripts/run_pipeline.py collect <run_id> 04
```

如果网络在提交时断开，先 `collect` 查回 DSH 侧任务状态；不要重复运行 `run 04`。DSH server 从其 `volcengine-ark` provider 配置中的凭证引用取 API key，Python 客户端不读取或传递该 key。TOS 上传与缓存也在 DSH 服务端完成。

`run_id` 和 DSH `session_id` 延续01～03；Seedance 自己创建独立 `task_id`，04 不再发起一轮聊天模型会话。导演稿和 user prompt 按 Seedance contents API 的结构合并为一个文本内容；该 API 没有独立的 system role，因此 `system.md` 是导演稿快照，远端收到的是组合后的文本以及角色化参考媒体。DSH 服务端从其 `volcengine-ark` provider 配置的 `apiKeyEnv` 凭证引用取 API key；Python 客户端不读取或传递该 key。TOS 上传与缓存在 DSH 服务端完成，下载 URL 由服务端用同一对 TOS 签名密钥本地签发并在提交前匿名校验。

## 6. 本机与云端工作区

本机新任务默认 cwd 是 `runs/<run_id>/workspace/`。如果 DSH 在云端，先在服务端创建一个任务独享的工作区，再指定：

```sh
python3 -B scripts/run_pipeline.py --url https://你的DSH地址/ init \
  --case cases/shoes/case.json \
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

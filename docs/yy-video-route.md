# YY（影跃）视频生成路线

本文记录 `scripts/yy_video.py` 的调用方式、素材、提示词和恢复规则。下方价格、状态与默认 variant 是仓库同步时的快照；实际选择以当前 `config/yy/models.json` 和 `config/yy/policy.json` 为准。

## 1. 适用范围

- YY 是直接 HTTPS 路线，不经过 DSH 视频插件；`run_pipeline` 的 `step_final` 现在默认使用这条路线。
- 模型规则统一在 `config/yy/models.json`。一个家族可以有多个 variant ID；独立 CLI 的 JSON 默认是 `seedance-2.5` 的 `yy-v-z02g`，流水线默认由 `config/yy/policy.json` 选。
- 历史验证任务使用过 `seedance-2.0`；现在默认模型已切换，不要再用旧命令里的模型假设。
- `run_pipeline ... prepare/run/collect step_final` 与独立 `scripts/yy_video.py` 共用同一份模型和请求规则；独立 CLI 适合手动排查。

## 1.1 模型目录

所有模型状态、价格、提示词上限和参考素材上限都在 `config/yy/models.json`：

| 家族 | variant ID | 价格（720P / 15 秒） | 提示词上限 | 状态 |
| --- | --- | --- | --- | --- |
| `Seedance 2.0` | `yy-v-s72d` | 1.3 元 | 10,000 | 可用；10k 兜底 |
| `Seedance 2.0` | `yy-v-l15t` | 2.3 元 | 12,000 | 可用；10k+ 兜底 |
| `Seedance 2.0` | `yy-v-z07g` | 0.62 元/秒（15 秒约 9.4 元） | 4,000 | 可用，按秒计费；不进入自动回退 |
| `Seedance 2.0` | `yy-v-n93c` | 3.5 元 | 5,000 | 可用；不进入自动回退 |
| `Seedance 2.0` | `yy-v-j933` | 3.0 元 | 20,000 | 不可用（历史，REVIEW_REQUIRED） |
| `Seedance 2.5` | `yy-v-z02g` | 3.8 元 | 45,000 | 可用，默认 |
| `Seedance 2.5` | `yy-v-z01f` | 5.5 元 | 20,000 | 可用；5.5 超过价格上限，不入自动回退 |
| `Seedance 2.5` | `yy-v-h11w` | 3.9 元 | 10,000 | 暂停服务 |
| `Seedance 2.5` | `yy-v-h12x` | 3.9 元 | 15,000 | 暂停服务 |
| `Seedance 2.5` | `yy-v-yf25` | 0.5 元 | 10,000 | 暂停服务 |
| `Seedance 2.5` | `yy-v-ys25` | 0.8 元 | 10,000 | 暂停服务 |
| `MAGI 2` | `yy-v-k1mg` | 1.1 元（1080P） | 15,000 | 可用 |
| `MAGI 2` | `yy-v-n82b` | 3.2 元（1080P） | 20,000 | 可用 |
| `MAGI 2` | `yy-v-s4m21` | 2.9 元（1080P） | 20,000 | 暂停服务 |

模型状态会变化，以上是当前同步快照；以 `sync_yy_models.py` 的结果为准。`default_model` 是 `seedance-2.5`，`default_variant` 是 `yy-v-z02g`。本地 Seedance 只开放 720P；MAGI 2 只有 1080P，是例外。模型下架时把对应 `status` 改成 `unavailable`，不要删除历史 ID；新增 ID 时在同一个 `variants` 数组里追加，保持 `id` 唯一。`yy-v-j933` 在 2026-12-04 提交返回 `REVIEW_REQUIRED`，保留 ID 但标记不可用；`yy-v-s4m21` 标为暂停服务。

## 1.2 目录同步

模型广场页面把数据放在 Next.js RSC 里；`scripts/sync_yy_models.py` 解码这些分块，只保留 Seedance 2.0、Seedance 2.5、MAGI 2 三个家族，Seedance 固定 720P，MAGI 保留其原生 1080P，并合并历史 ID（当前广场不再列出的标为不可用，不删除）。

```sh
python3 -B scripts/sync_yy_models.py
python3 -B scripts/sync_yy_models.py --dry-run
```

不要手工改价格、时长和提示词上限；刷新目录会覆盖。同步后可用 `python3 -B scripts/yy_video.py health` 检查线上 ID。

## 1.3 默认模型与切换

默认模型条件在 `config/yy/policy.json`，由 `scripts/model_router.py` 读取：

- 家族：Seedance 2.5
- 支持参考图、参考视频、参考音频
- 提示词上限 ≥10,000
- 价格 1–5 元（按本地 15 秒价）
- 取价格最低者；当前为 `yy-v-z02g`

切换顺序：Seedance 2.5 可选模型（按价格升序）→ MAGI 2 最便宜可选模型 → Seedance 2.0 最便宜可选模型。每个回退家族只取最便宜的一个，因此 3 个候选与 3 次错误预算对齐。所有候选的提示词上限都要求 ≥10,000，实际提交仍按各模型自己的上限校验。显式指定模型时只使用该模型，不自动切换。

`scripts/yy_router.py` 从已 prepared 的 step_final 读取 prompt 和参考 URL，逐个模型建新 attempt、提交、轮询；仅在明确失败后切换，最多 3 次错误。提交结果不明或轮询失败时保留原任务，用 `collect` 恢复，不创建下一次生成。达到上限后写 `reports/model-errors.log` 并暂停请求，`state.json` 保持 `generation_status=queued`，任务管理不展示错误日志，只显示“排队生成中”。

## 2. 正式素材路径

不要继续使用 `/tmp/yy_refs*` 或手工改名的文件。转换前的原图归档已移出项目（`~/Desktop/converted-jpg/`），只是备份，不是正式输入。正式调用从 run 目录和 skill 清单取路径：

| 提示词顺序 | 角色 | 正式来源 |
| --- | --- | --- |
| 图片1 | 主播 | `ecommerce-hosts/assets.json` 中与 state 的主播/穿搭对应的未遮脸原稿；默认 C002 用 `Z001-C002-original-image`，C003 用 `Z001-C003-original-image` |
| 图片2 起 | 商品 | `runs/<run_id>/inputs/NN-<name>.png`，按 step_final 选择的商品顺序，最多 7 张 |
| 商品之后 | 场地 | `ecommerce-locations/assets.json` 中 state 场地对应的图片；P002 为 `P002-room-image` |
| 场地之后 | 搭配物/椅子 | `runs/<run_id>/inputs/matching/<matching-id>.jpg`，按 state 实际采用的搭配图 |
| 音频1 | 主播音色 | `ecommerce-hosts/assets.json` 的 `Z001-voice-audio`，当前为 `鹿鹿音色.wav` |

编号必须按 `主播 → 商品 → 场地 → 搭配物 → 音频` 这个机制顺序连续生成，不能按图片文件名或上传顺序重排。

示例（只用于说明路径结构；正式调用应按 state 替换主播、穿搭、场地和商品）：

```python
import json
from pathlib import Path

root = Path("/Users/montxiao/ai_for_ads")
run = root / "runs" / "ads-b19a2acabd584949"

host_assets = json.loads((root / ".agents/skills/ecommerce-hosts/assets.json").read_text())["assets"]
room_assets = json.loads((root / ".agents/skills/ecommerce-locations/assets.json").read_text())["assets"]

host = root / ".agents/skills/ecommerce-hosts" / host_assets["Z001-C002-original-image"]["file"]
voice = root / ".agents/skills/ecommerce-hosts" / host_assets["Z001-voice-audio"]["file"]
room = root / ".agents/skills/ecommerce-locations" / room_assets["P002-room-image"]["file"]
products = [run / "inputs" / name for name in ("01-01.png", "02-02.png", "03-03.png")]
matching = run / "inputs" / "matching" / "matching-01.jpg"
```

`assets.json` 的 `file` 字段是相对 skill 目录的路径，不要相对仓库根目录直接拼接。skill 资产的实际扩展名以清单为准；当前 C002 和 P002 都是 `.png`，不要写死 `.jpg`。

## 3. 图片预处理

分辨率保持原样，不缩放。带 EXIF 或 ICC 描述文件的图片会被 YY 判为无效（`INVALID_REFERENCE`），所以这类图在首次上传前做一次规范化：应用 EXIF 方向、转 sRGB、透明通道压白底、存成 JPEG（`tos.jpeg_quality`，默认 95）；没有元数据的图保持原字节上传。之后同一张图从缓存直接复用，不再解码或编码。

- 支持 JPEG / PNG / WebP；
- 单图不超过 20MB；
- 不缩放；带元数据的图转 JPEG q95（主播约 2.4MB、场地约 2.6MB）；
- 原图超过 20MB 时直接报错，不用压缩降质绕过。

`tos.clean_metadata=true` 时启用上述规范化；`.local/assets/yy-clean.json` 记录“原图 sha256 → 清理后对象 key / 字节数 / MIME / 质量”，质量改动会让缓存失效并重做一次。遮脸备选版本 C002/C003 原始 PNG 分别约 28.7MB、23.2MB，超过 20MB 上限，只在明确需要遮脸版时才涉及。

## 4. 提示词

提示词来源是 step4 导演稿 + `prompts/common/step_final_视频生成.md`。上限由所选 variant 的 `max_prompt_chars` 决定，`prepare` 会按最终拼接后的完整提示词校验，不是只数字节。

上限按上表的 `max_prompt_chars`。默认 `yy-v-z02g` 的 45,000 字足够容纳完整导演稿和参考清单，Lean 不再需要单独的 4,450 字符导演稿上限。

历史 4,808 / 4,950 字符版本是在 5,000 上限下排障留下的记录，不是现在的默认目标。

参考素材编号现在是固定的机制顺序：

1. 图片1：主播；
2. 图片2–4：商品；
3. 图片5：场地；
4. 图片6：搭配物/椅子；
5. 音频1：主播音色。

`video_stage.render_user_prompt` 按这个顺序编号，清单固定输出“主播身份与基础造型参考 / 拍摄场地参考 / 商品参考 / 主播音色参考 / 搭配物参考对象”，并在编号前加 `@`。DSH 插件也按 host → products → room → matching → audio 组装 assets；不要再使用旧的 host → room → products 顺序。搭配物必须输出完整的“参考对象 / 本片用法 / 保持要求”，默认 `matching_detail=full`；这段是防止穿帮的关键，不能退回 compact。为容纳完整说明，最终 prompt 会压缩导演稿中的多余空行，但保留全部正文。

最终提示词中的 `P002`、`Z001`、`C003` 等内部选择编号由 `public_reference_text` 去掉；编号只保留在 `state.json`、`assets.json` 和 attempt 元数据里。4,808 版里出现 ID，是直接复制 step4 导演稿造成的，不是模板要求。

## 5. 标准调用流程

```bash
RUN=ads-b19a2acabd584949
ATTEMPT=step_final-yy-$(date +%Y%m%d-%H%M%S)
PROMPT=runs/$RUN/attempts/step_final-yy-preview-20261202-2125/prompt.txt

python3 -B scripts/yy_video.py prepare \
  --model seedance-2.0 \
  --prompt-file "$PROMPT" \
  --run-id "$RUN" --attempt-id "$ATTEMPT" \
  --image .agents/skills/ecommerce-hosts/references/lulu/outfits/c002/主播定妆照2_4K.jpg \
  --image runs/$RUN/inputs/matching/matching-01.jpg \
  --image runs/$RUN/inputs/01-01.png \
  --image runs/$RUN/inputs/02-02.png \
  --image runs/$RUN/inputs/03-03.png \
  --image .agents/skills/ecommerce-locations/references/outdoor/lakeside-wooden-dock/湖边木栈桥_2K.jpg \
  --audio .agents/skills/ecommerce-hosts/references/lulu/鹿鹿音色.wav \
  --duration 15 --ratio 9:16
```

`prepare` 免费，不需要 API key。检查生成的 `runs/$RUN/attempts/$ATTEMPT/yy/request.json`：

- `status` 应为 `prepared`；
- `images` 应为 6，`audios` 应为 1；
- 每项应以 `data:image/jpeg;base64,` 或 `data:audio/wav;base64,` 开头；
- `duration`、`ratio`、`resolution` 与模型规则一致。

确认后才提交：

```bash
export YINGYUE_API_KEY="$(cat /path/to/key)"
python3 -B scripts/yy_video.py submit --run-id "$RUN" --attempt-id "$ATTEMPT"
python3 -B scripts/yy_video.py status --run-id "$RUN" --attempt-id "$ATTEMPT"
# 只有 completed 后执行；collect 不会创建新任务
python3 -B scripts/yy_video.py collect --run-id "$RUN" --attempt-id "$ATTEMPT"
```

`submit` 返回的 `task id` 必须保留。轮询超时后用同一 task id 查询，不要重新提交；`collect` 只取回已完成的原任务。

## 6. 幂等与恢复

- 一个 `attempt_id` 只对应一个 prompt + 模型 + 素材组合；改动任何一项就换新的 `attempt_id`。
- `submit` 先写 `submission.json`，成功后保存 `task.json`；同一 attempt 有 task_id 时直接返回原任务，有提交记录但无 task_id 时拒绝重发。
- 网络中断后先 `status`／`collect`；`task.json` 有 id 就查原任务，没有 id 时先核对 provider 记录，不要换 attempt 重发。router 在提交前保存主状态，拿到 id 后立即写回，并与流水线共用 run 锁，防止并发提交。
- 任务失败（`GENERATION_FAILED`）由 YY 按规则退积分；不要把失败重试当成参数校验。
- `INVALID_REFERENCE` 先检查参考数量、文件大小和格式是否超限；不要靠反复提交试探。
- YY 没有公开的取消 API；不要依赖 `/cancel` 路由。

## 7. TOS 默认开启

默认就走 TOS：本地图片、视频、音频先校验大小/格式，请求里只放 TOS 直链，不再把图片转成 Base64。

同一份字节不重复上传：技能素材优先用 `assets.json` 的 `tos_key`，产品图/搭配图按 SHA256 查 `.local/assets/index.json`，清理过的图再查 `.local/assets/yy-clean.json`；命中后只 `HEAD` 核对长度和 MIME，未命中才上传到 `ai-for-ads/assets/<sha256>/…` 并登记索引。对象长度或 MIME 不一致时直接报错或重传，不会静默复用错误对象。

URL 形式由 `tos.public_read` 决定：默认 `false`，用 24 小时预签名 URL（只对 GET 有效）；设为 `true` 时用无签名公共直链。之前 `INVALID_REFERENCE` 的根因是参考图带 EXIF/ICC，清理元数据后预签名 URL 已用 4 秒小任务验证可用。

```bash
# 默认 TOS
python3 -B scripts/yy_video.py prepare ... 
```

只有调试或 TOS 不可用时，才显式回退：

```bash
python3 -B scripts/yy_video.py prepare ... --inline
```

TOS 凭证从 `TOS_ACCESS_KEY_ID` / `TOS_SECRET_ACCESS_KEY` 环境变量或 `~/.dsh/.env` 读取。TOS 不可读时直接报错，不自动回退 Base64，避免一次请求悄悄变成几十 MB。

## 8. 验收

```bash
ffprobe -v error -show_entries format=duration,size \
  -show_entries stream=codec_name,width,height,r_frame_rate \
  -of json runs/$RUN/attempts/$ATTEMPT/yy/video.mp4
python3 -B -m unittest discover -s tests -p 'test_yy_video.py'
```

除了文件存在，还要抽查关键帧：人物与服装是否按导演稿、商品结构是否正确、字幕是否被模型写错。本次成片出现过字幕 `Right wer I leen`（应为 `Right where I lean`），说明视频生成成功不等于文字正确，交付前必须看关键帧。

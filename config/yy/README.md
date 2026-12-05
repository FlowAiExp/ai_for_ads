# YY 模型目录

`models.json` 是 YY（影跃）路线的唯一模型目录。`scripts/yy_video.py`、`scripts/model_router.py` 和 `run_pipeline ... step_final` 都从这里读取模型、状态、价格和输入限制。

该文件由 `scripts/sync_yy_models.py` 从 `https://yingyue.video/models` 同步生成；手改价格、时长或提示词上限会在下次同步时被覆盖。

## 当前默认

- 家族：`seedance-2.5`
- variant：`yy-v-z02g`
- 720p 价格：3.8 元/条
- 提示词上限：45,000 字符
- 状态：可用

`default_model` 和 `default_variant` 在 JSON 顶部保留，供 `yy_video.py` 直接调用和展示使用。流水线 `prepare` 不指定 `--model` 时由 `config/yy/policy.json` 选默认模型；默认恰好也是 `yy-v-z02g`。

## 修改方式

- 日常更新：运行 `python3 -B scripts/sync_yy_models.py`；先用 `--dry-run` 看差异。
- 同步只保留 Seedance 2.0、Seedance 2.5、MAGI 2 三个家族；Seedance 固定 720P，MAGI 保留原生 1080P。
- 广场不再列出的 ID 会保留并标成 `unavailable`，不删除历史。
- 默认模型条件、价格区间和切换顺序在 `config/yy/policy.json`，由 `scripts/model_router.py` 读取；不要写死在目录或调用代码里。
- 临时手改只用于排障；改完后跑 `python3 -B scripts/yy_video.py models` 和 `health`。

必填字段：

```text
id, status, resolution, max_prompt_chars, price_yuan,
durations, ratios, max_images, max_videos, max_audios
```

`status` 只接受 `available` / `unavailable`。`max_prompt_chars` 会在 `prepare` 前按所选 variant 校验，超过时直接拒绝，不提交付费任务。

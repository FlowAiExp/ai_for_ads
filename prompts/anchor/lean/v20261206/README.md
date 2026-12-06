# lean/v20261206

Lean 新版提示词集，按 `lean-minimal-v2` 的输入输出整理。

## 正常流程

```
step0 客户资料整理
  → step1 商品理解
  → step2 编剧
  → step3 编剧快修（step2 的自动快修）
  → step4 导演
  → step_final 视频
```

`chain.json` 的 `stages` 是 step0、step1、step2、step4；`review` 是 step2。step3 沿用现有 pipeline 的自动快修机制（review），所以不在 `stages` 里。

## 重做流程

```
step_final 生成视频
  → 客户看完视频，填写重做反馈
  → step5 导演快修（按反馈修 step4 导演稿）
  → step_final 重新生成
```

step5 不在 `chain.json` 的正常 `stages` 里。只有 `重做反馈` 非空时才进入 step5；没有反馈时，step4 导演稿直接给 step_final。

## 文件说明

- `step0_客户资料整理.md`：拆客户要求、商品事实、卖点、操作和图片暂定角色。
- `step1_商品理解.md`：确认商品身份、款色、详细描述、外观约束、操作步骤、卖点和图片最终角色。
- `step2_编剧.md`：写时间轴分镜、台词、搭配引用和配时。
- `step3_编剧快修.md`：step2 的编剧快修；pipeline 已同时识别 `step3_编剧快修.md` 和 `step3_一次审修.md`。
- `step4_导演.md`：把 step3 稿扩成视频模型能执行的导演稿。
- `step5_导演快修.md`：重做时按客户反馈修 step4 导演稿。
- `chain.json`、`step_final_policy.json`：正常链路和视频参考策略。

step5 已接入调度：`run <run_id> step5 --feedback "..."` 需要非空反馈且 step4 已完成；完成后重新 `prepare` + `run step_final`，可重复。正常首次链路不包含 step5。

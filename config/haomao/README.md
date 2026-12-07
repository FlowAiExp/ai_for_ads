# 好猫（Haomao）视频路线

`ai_for_ads` 的第二条直连视频路线：本地 prepare → submit → status → collect，不经过 DSH 服务端。
协议是 Volc 兼容的 `POST /api/v3/contents/generations/tasks`，由好猫中转转发。

与影跃（`config/yy/`）的区别只有三处：请求体是 `content[]`（text + image_url/audio_url 带 role）、
状态是 `queued → processing → succeeded`、结果地址在 `content.video_url`。本地上传、尝试状态、
防重复提交的逻辑与影跃一致。

## 启用

改 `config/video_stage.json`（这是全局开关，改完直接生效）：

```json
{
  "provider": "haomao",
  "model": "seedance-2.5-flash",
  "tosBucket": "ark-auto-montxiao-1126-cn-beijing-default",
  "video_profile": "seedance-2.5-yy"
}
```

密钥三选一：环境变量 `HAOMAO_API_KEY`、写进 `~/.dsh/.env`、或命令行 `--api-key`。
本机 `~/.dsh/.env` 已配置。

档位与本仓库 `video_gen` 的约定保持一致：

| 档位 | 模型 | 清晰度 |
| --- | --- | --- |
| 极速测款 | `seedance-2.0` | 480p（也支持 720p） |
| 高质标准 | `seedance-2.5-flash` | 720p |

模型清单在 `config/haomao/models.json`，只列实测支持的时长/画幅/清晰度；新增模型改这个文件即可，
`haomao_video.py models` 会直接反映。

## 命令行

```bash
python3 scripts/haomao_video.py models      # 本地目录
python3 scripts/haomao_video.py health      # 拉 /v1/models，核对配置的模型是否在线
python3 scripts/haomao_video.py prepare ... # 上传参考素材到 TOS，只写请求，不发任务
python3 scripts/haomao_video.py submit --run-id ... --attempt-id ...
python3 scripts/haomao_video.py status --run-id ... --attempt-id ...
python3 scripts/haomao_video.py collect --run-id ... --attempt-id ...
python3 scripts/haomao_video.py run ...     # 一次跑完 prepare → submit → 轮询 → 下载
```

示例（5 秒 480p，直接用公网图）：

```bash
python3 scripts/haomao_video.py run \
  --model seedance-2.0 --duration 5 --ratio 9:16 --resolution 480p \
  --prompt "米色坐垫铺在木质摇椅上，窗边自然光，镜头缓慢横移" \
  --image https://example.com/product.jpg
```

产物与状态落在 `runs/<run-id>/attempts/<attempt-id>/haomao/`：`request.json`、`task.json`、
`result.json`、`video.mp4`。重复 `collect` 直接返回已有结果，不会重新生成。

## 注意

- 好猫没有幂等键。`submit` 前先写 `submission.json` 标记「结果未知」，失败或超时后不允许自动重发，
  只能先 `status`/`collect` 核对原任务；这是刻意的，避免重复计费。
- `config/haomao/models.json` 里 `price_per_second` 默认 0（中转站按秒计费但接口不返回单价），
  填上真实单价后成本才会进入统计。

# ai_for_ads_gemini

无 DSH 依赖的跨境电商广告视频生成平台（**Google Gemini 全文本/视觉编排 + 影跃 YY 视频生成 + 火山引擎 TOS**）。

## 核心架构

- **完全去除 DSH**：无需 Node.js / `dsh-web` / `systemd`，纯 Python 单容器即可运行。
- **文本与多模态理解（`step0`～`step4` + `step3` 一次审修）**：全部直连 **Google Gemini API**（支持官方 AI Studio、Vertex Express 及国内中转 `GEMINI_BASE_URL`），自动加载 `.agents/skills/` 主播/穿搭/场地档案与编剧/导演方法论库：
  - `step0` 资料整理：`gemini-3.8-flash`
  - `step1` 商品理解（多模态看图）：`gemini-3.1-pro-preview`
  - `step2` 编剧分镜：`gemini-3.1-pro-preview`
  - `step3` 一次审修：`gemini-3.8-flash`
  - `step4` 导演分镜稿：`gemini-3.1-pro-preview`
- **视频生成（`step_final`）**：保留直连 **影跃（YY）HTTPS API**（`Seedance 2.5` → `MAGI 2` → `Seedance 2.0` 自动容错切换）+ **Pillow 图片清洗 + 火山引擎 TOS 24 小时预签名直链**。
- **Web 服务与前端**：FastAPI + SQLite (WAL) + 单页前端 [video-creator.html](video-creator.html)，默认容器端口 `8102`，Nginx 对外端口 **`3002`**。

## 快速启动（阿里云 ECS）

```bash
cp .env.example .env
# 编辑 .env 填入 GEMINI_API_KEY / GEMINI_BASE_URL / YINGYUE_API_KEY / TOS_* / APP_BASIC_AUTH_PASSWORD

mkdir -p data/runs data/assets data/videos data/assets-cache
chmod -R 777 data

# 从 TOS 拉取主播/场地/音色基础素材
set -a && source .env && set +a
python3 -B scripts/sync_assets.py --fetch

# 启动单容器 Web 服务（127.0.0.1:8102）
docker compose -f docker-compose.ecs.yml up -d --build
```

Nginx 反代配置见 [deploy/nginx-http.conf](deploy/nginx-http.conf)（默认监听 `3002`），完整部署说明见 [docs/ecs-deploy.md](docs/ecs-deploy.md)。

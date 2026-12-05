# 阿里云 ECS 部署指南（DSH 本机常驻 + FastAPI Web 服务）

本文档说明如何将 `ai_for_ads` 部署到 Linux 阿里云 ECS 服务器。当前线上机器的 IP、密钥和已占用端口见 [服务器与 SSH 连接信息](server.md)。

## 整体架构

```text
浏览器 ──HTTPS(80/443)──▶ Nginx / Caddy ──▶ Docker: web (FastAPI + video-creator.html, 127.0.0.1:8100)
                                                 │
                                                 ├── 127.0.0.1:63646 ──▶ ECS 宿主机 systemd: dsh web (step0~step4)
                                                 └── HTTPS ────────────▶ 火山 TOS + 影跃 YY (step_final 视频生成)
```

- **公网只暴露 `80/443`**，DSH（`63646`）和 FastAPI（`8100`）均只监听 `127.0.0.1`。
- 内置 **HTTP Basic Auth**（通过 `.env` 的 `APP_BASIC_AUTH_USER` / `APP_BASIC_AUTH_PASSWORD` 开启），防止公网扫描触发付费生成。
- 默认端口 `8100`，与 `ai_export_opt`（`3000`）和 `ai_export_ads_video`（`3001`）不冲突，支持同机共存。

---

## 第 1 步：ECS 基础环境准备（Ubuntu / Debian 示例）

确保 ECS 已安装：
1. **Docker & Docker Compose**
2. **Node.js 20+**（用于运行 `@deepseek-ai/dsh`）
3. **Nginx**（或 Caddy）与 **Certbot**（配置 HTTPS）
4. 安全组放行 **TCP 80 / 443**（**不要**放行 `63646` 和 `8100`）

拉取代码到 `/opt/ai_for_ads`：

```bash
sudo mkdir -p /opt && cd /opt
git clone git@github.com:FlowAiExp/ai_for_ads.git
cd /opt/ai_for_ads
```

---

## 第 2 步：在 ECS 上安装并启动 DSH Web（`systemd`）

运行一键安装脚本安装 `@deepseek-ai/dsh`、同步 skills 和 `dsh-ads-video` 插件：

```bash
chmod +x deploy/setup-ecs-dsh.sh
sudo ./deploy/setup-ecs-dsh.sh
```

编辑 `/root/.dsh-headless/.env`（权限保持 `600`），填入火山方舟、TOS 与 YY 密钥：

```env
ARK_API_KEY=你的火山方舟API_Key
TOS_ACCESS_KEY_ID=你的TOS_AK
TOS_SECRET_ACCESS_KEY=你的TOS_SK
YINGYUE_API_KEY=你的影跃YY_Key
```

配置 DSH 的 `volcengine-ark` provider（若首次安装，可通过 `dsh` 配置文件或临时 SSH 端口转发 `ssh -L 63646:127.0.0.1:63646 root@8.138.40.105` 打开本机浏览器配置 provider 并获取 Remote Connection 登录 token；登录方式见 [服务器与 SSH 连接信息](server.md)）。

注册并启动 `systemd` 服务：

```bash
sudo cp deploy/dsh-web.service /etc/systemd/system/dsh-web.service
sudo systemctl daemon-reload
sudo systemctl enable --now dsh-web
sudo systemctl status dsh-web
```

---

## 第 3 步：准备 `.env` 与数据目录

```bash
cd /opt/ai_for_ads
cp .env.example .env
mkdir -p data/runs data/assets data/videos data/assets-cache data/dsh
chmod -R 777 data
```

编辑 `.env`，重点修改以下字段：

| 变量 | 说明 |
| :--- | :--- |
| `MOCK_AI` | 首次联调建议先设为 `true`（零费用验证页面、上传、轮询与归档）；验收通过后改回 `false` |
| `APP_BASIC_AUTH_USER` / `APP_BASIC_AUTH_PASSWORD` | 网页登录账号密码（务必修改为强密码） |
| `DSH_BASE_URL` | 宿主机同机部署保持 `http://127.0.0.1:63646/` |
| `DSH_LOGIN_TOKEN` | DSH Remote Connection 登录链接或 token（用于后端自动登录和 401 续期） |
| `YINGYUE_API_KEY` | 影跃（YY）视频生成 API Key |
| `TOS_ACCESS_KEY_ID` / `TOS_SECRET_ACCESS_KEY` / `TOS_BUCKET` | 火山引擎 TOS 凭证与桶名 |
| `ECS_DATA_DIR` | 宿主机数据目录绝对路径，默认 `/opt/ai_for_ads/data` |

### 检查基础素材（主播图 / 场地图 / 音色）

如果使用原有 TOS 桶且已有对应 AK/SK，执行以下命令可拉取本地校验副本：

```bash
python3 -B scripts/sync_assets.py --fetch
```

如果你新建了自己的 TOS 桶：将本地主播定妆照、场地图和 `鹿鹿音色.wav` 放入 `.agents/skills/` 对应路径后，执行 `python3 -B scripts/sync_assets.py` 上传并回写 `assets.json` 的 `tos_key`。

---

## 第 4 步：启动 Web 服务容器

在 ECS 上使用 `docker-compose.ecs.yml`（host 网络模式，自动直连本机 `127.0.0.1:63646` DSH）：

```bash
cd /opt/ai_for_ads
docker compose -f docker-compose.ecs.yml up -d --build
```

验证服务健康状态与 DSH 连通性：

```bash
curl -s http://127.0.0.1:8100/health
docker compose -f docker-compose.ecs.yml exec web python3 -B scripts/run_pipeline.py doctor
```

---

## 第 5 步：配置 Nginx 与 HTTPS

```bash
sudo cp /opt/ai_for_ads/deploy/nginx-http.conf /etc/nginx/sites-available/ai-for-ads
# 编辑 server_name 改为你的域名或 IP
sudo nano /etc/nginx/sites-available/ai-for-ads
sudo ln -sf /etc/nginx/sites-available/ai-for-ads /etc/nginx/sites-enabled/ai-for-ads
sudo nginx -t && sudo systemctl reload nginx

# 如有域名，开启免费 HTTPS 证书
sudo certbot --nginx -d 你的域名
```

---

## 第 6 步：上线前验收清单

1. 先设 `MOCK_AI=true`，打开网页输入 Basic Auth 账密，确认顶部显示 **`演练模式 (MOCK_AI)`**。
2. 测试新建商品 → 上传图片 → 简易模式提交任务 → 20 秒内自动完成并在「任务管理」和「商品资产库」播放成片 → 刷新页面数据不丢。
3. 改回 `MOCK_AI=false`，重启容器：`docker compose -f docker-compose.ecs.yml up -d`。
4. 排查任务内部日志（包含 DSH/YY 输出，不展示给前端用户）：
   - `GET /api/v1/runs/<run_id>/logs`
   - `docker compose -f docker-compose.ecs.yml logs -f web`
   - `sudo journalctl -u dsh-web -f`

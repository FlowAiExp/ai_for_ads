# 阿里云 ECS 部署指南（纯单容器 · 无 DSH · Google Gemini + YY）

## 架构总览

```text
浏览器 ──HTTP(:3002)──▶ Nginx ──▶ Docker: web (FastAPI + video-creator.html, 127.0.0.1:8102)
                                       ├── HTTPS ──▶ Google Gemini API (step0~step4 + step3 审修)
                                       └── HTTPS ──▶ 火山引擎 TOS + 影跃 YY (step_final 视频生成)
```

与原版 `ai_for_ads`（`:3003`）相比：
- **不需要**安装 Node.js / `@deepseek-ai/dsh` / `dsh-web.service`；
- 与原版 `ai_for_ads` 同机共存零冲突：容器监听 `127.0.0.1:8102`，Nginx 监听 **`3002`**。

## 部署命令

```bash
cd /opt/ai_for_ads_gemini
cp -n .env.example .env
mkdir -p data/runs data/assets data/videos data/assets-cache
chmod -R 777 data

# 1. 拉取主播/场地/音色素材
set -a && source .env && set +a
python3 -B scripts/sync_assets.py --fetch

# 2. 启动容器
docker compose -f docker-compose.ecs.yml up -d --build

# 3. 验证健康状态与 Gemini 配置
curl -s http://127.0.0.1:8102/health
docker compose -f docker-compose.ecs.yml exec web python3 -B scripts/run_pipeline.py doctor --live

# 4. 配置 Nginx (:3002) 与防火墙
cp deploy/nginx-http.conf /etc/nginx/sites-available/ai-for-ads-gemini
ln -sf /etc/nginx/sites-available/ai-for-ads-gemini /etc/nginx/sites-enabled/ai-for-ads-gemini
nginx -t && systemctl reload nginx
ufw allow 3002/tcp
```

阿里云安全组入方向放行 **TCP 3002** 后，访问 `http://<ECS公网IP>:3002/` 即可使用。

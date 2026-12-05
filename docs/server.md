# 服务器与 SSH 连接信息

本项目的线上环境是阿里云 ECS。需要登服务器时，按本文信息直连，不必另外询问地址。

## 连接参数

| 项目 | 值 |
| :--- | :--- |
| 公网 IP | `8.138.40.105` |
| 用户名 | `root` |
| 端口 | `22` |
| 登录方式 | 私钥 `~/.ssh/ai_for_ads_ecs`（ED25519），已配置免密 |
| 主机名 | `iZ7xvh3bchntk9gcugzjy0Z` |
| 系统 | Ubuntu 22.04.5 LTS / 内核 5.15 / 4 核 / 7.3G 内存 / 40G 系统盘 |

直连命令：

```bash
ssh -i ~/.ssh/ai_for_ads_ecs root@8.138.40.105
```

## 网页端访问

本项目网页端的公网地址：

```text
http://8.138.40.105:3003/
```

访问链路：公网 `3003` → Nginx → `127.0.0.1:8100`（`ai_for_ads` 容器）。

- 有 HTTP Basic Auth，认证弹窗显示 `AI Video Studio`，用户名 `admin`，密码存在服务器的 `/opt/ai_for_ads/.env`（`APP_BASIC_AUTH_PASSWORD`）。密码不写进仓库文档。
- **必须用 `http://` 打开**。3003 只监听明文 HTTP，没有 TLS 证书；用 `https://` 会报 `ERR_SSL_PROTOCOL_ERROR`（Safari 显示「此连接非私人连接」）。服务器上 80 和 443 当前都没有监听。
- 当前 `MOCK_AI=false`，即**真实调用付费生成**，登录后操作会实际消耗额度。
- 因为入口是 `8100` 的反向代理，直接访问 `8100` 走不通，只能走 `3003`。

## 常用操作

```bash
# 登录后进入项目目录
cd /opt/ai_for_ads

# 查看本项目的 Web 容器
docker compose -f docker-compose.ecs.yml ps
docker compose -f docker-compose.ecs.yml logs -f web

# 查看 DSH 常驻服务
systemctl status dsh-web
journalctl -u dsh-web -f

# 端口转发：把服务器上的 DSH（63646）映射到本机浏览器
ssh -i ~/.ssh/ai_for_ads_ecs -L 63646:127.0.0.1:63646 root@8.138.40.105
```

## 这台机器上还跑着什么

除本项目外，同机还有两套历史项目在用，改动端口或 Nginx 配置前先确认不会撞车：

| 端口 | 归属 | 说明 |
| :--- | :--- | :--- |
| `80/443` | Nginx | 公网入口，预留给域名与 HTTPS |
| `3003` | Nginx → `ai_for_ads` | **本项目网页端公网入口**（反代 `127.0.0.1:8100`） |
| `3000` | `ai_export_opt` | Docker 栈 |
| `3001` | `ai_export_ai_video` | Docker 栈（容器内 3000） |
| `8000` | `ai-copy-studio` | 独立容器，已占用 8000 |
| `8100` | `ai_for_ads` web | 仅监听 `127.0.0.1` |
| `63646` | `dsh-web` | DSH 常驻服务，仅监听 `127.0.0.1` |

## DSH 侧模型参数

DSH 调用火山方舟的模型参数（输出上限、是否真正关闭思考）配在 `/root/.dsh-headless/profiles/web/cordis.patch.yml`，仓库里保留了副本 `deploy/dsh-provider.patch.yml`。改完必须重启 `dsh-web`。细节见 [LLM Provider 配置](llm-provider.md)。

## 已知注意事项

- **磁盘偏紧**：40G 系统盘已用约 84%（剩约 6G）。新增镜像或数据前先看 `df -h`，必要时清理 `docker system prune -af` 和历史日志。
- **安全组**：公网可访问 `22`、`3003`（以及预留的 `80/443`）。`8100`、`63646` 只监听回环地址，不要对公网放开。
- **入口只有 3003**：Basic Auth 是当前唯一一道防线，且 `MOCK_AI=false` 会真实扣费，不要把 3003 无认证地暴露给不可信人群。
- **同机共存**：`ai_for_ads` 默认用 `8100`，与 `3000`、`3001` 不冲突；`8000` 已被占用，不要再分配。

## 换机器时怎么改

如果未来更换 ECS，只需更新本文件的「连接参数」表，并确认新机器上已写入 `~/.ssh/ai_for_ads_ecs.pub`。其余部署步骤见 [ECS 部署指南](ecs-deploy.md)。

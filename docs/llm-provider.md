# LLM Provider 配置（推理强度与输出上限）

本文说明 DSH 侧接入火山方舟（`volcengine-ark`）的模型参数配置。它不属于应用代码，改完只影响 DSH 调用模型的行为，不改变 `ai_for_ads` 的业务逻辑。

## 配置在哪

生效的文件是 DSH profile 下的补丁文件，不在本仓库里：

```
$DSH_HOME/profiles/web/cordis.patch.yml     # 线上为 /root/.dsh-headless/profiles/web/cordis.patch.yml
```

仓库里的 `deploy/dsh-provider.patch.yml` 是这份文件的副本，用于版本管理。修改流程：

```bash
# 在服务器上覆盖生效文件，然后重启 DSH
sudo cp /opt/ai_for_ads/deploy/dsh-provider.patch.yml /root/.dsh-headless/profiles/web/cordis.patch.yml
sudo systemctl restart dsh-web
```

DSH 只在启动时读这份配置，改完必须重启，`systemctl reload` 不生效。

## 两个关键参数

### maxTokens

控制单次回复的输出上限，与模型能力无关，写死在模型声明里。

| 模型 | 上下文 | 输出上限 |
| :--- | :--- | :--- |
| `deepseek-v4-1-flash-261017` | 256000 | 131072 |
| `doubao-seed-2-1-pro-260915` | 256000 | 131072 |

原来两处都是 `65536`。调到 `131072` 是因为审修（review）阶段曾出现输出被截断：思考内容把额度吃满，正文没写出来，回合结束原因是 `max-tokens`。

实测方舟接受更大的值（`262144` 也能通过参数校验），但超过上下文窗口的一半意义不大，输入一长就会互相挤占。

### 真正关闭思考：compat.thinkingFormat

```yaml
models:
  - id: deepseek-v4-1-flash-261017
    compat:
      thinkingFormat: deepseek
    reasoningEfforts:
      off:            # 空值
      low: low
      medium: medium
      high: high
```

`reasoningEfforts` 里 `off` 配成空值，含义是「不发送该参数」。对方舟来说，不发送就等于使用服务端默认值，而默认是**开启思考**。所以配置写着 `off`、实际模型仍在思考，会话记录里还能看到 reasoning 内容。

DSH 对此提供 `compat.thinkingFormat: deepseek`：开启后，`off` 会真正发送 `thinking: {type: disabled}`，其余等级发送 `thinking: {type: enabled}` 并附带强度。

实测效果（同一个任务的前后对比）：

| 阶段 | 改动前 | 改动后 |
| :--- | :--- | :--- |
| 会话内 reasoning 块 | 5 个 | 0 个 |
| 请求头 maxTokens | 65536 | 131072 |

方舟对两个模型都接受 `thinking: {type: disabled}`，返回中不再出现 `reasoning_content`。

## 与阶段配置的关系

`config/stage_models_lean.json` 和 `config/stage_models.json` 决定**每个阶段用哪个模型、哪个推理等级**；本文这份 DSH 配置决定**那个等级在请求里怎么表达**。两者要配套看：

- 阶段配置里写 `off`，只有在 DSH 侧配了 `compat.thinkingFormat: deepseek` 时才是真的不思考。
- 只有 `off` 能被空值覆盖，其余等级的值会原样作为 `reasoning_effort` 发出去，接入网关时可以按网关词汇改写。

## 排查方法

确认某次运行是否真的没思考，看 DSH 会话记录里的 reasoning 内容块数量：

```bash
zstdcat "$DSH_HOME/sessions/<workspace>/<session>/session.v4.jsonl.zstd" | grep -c '"type":"reasoning"'
```

返回 0 表示该会话没有产生思考内容。

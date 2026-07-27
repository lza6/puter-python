# Puter 逆向中转代理 — 限制与技术发现总结

> 本文记录在 `puter-python` + `puterjs-2api-cfwork` 逆向 Puter 为 OpenAI/Anthropic 兼容 API 过程中踩到的所有坑、已验证的硬事实、以及当前可行/不可行的路径。
>
> 目的：避免下次会话重复同一发现过程，给后来者一张明确的地图。

---

## 一、核心架构事实（已验证）

### 1. Puter 的真实后端 endpoint

```
POST https://api.puter.com/drivers/call
```

- **不需要浏览器运行时**。只要带 `auth_token`，裸 HTTP 调用即可。
- 请求体形状（NDJSON 流式）：
  ```json
  {
    "interface": "puter-chat-completion",
    "driver": "<driver 名>",
    "test_mode": false,
    "method": "complete",
    "args": {
      "messages": [...],
      "model": "<模型名>",
      "stream": true
    },
    "auth_token": "<JWT>"
  }
  ```
- 必须带的请求头：
  ```
  Content-Type: application/json
  Origin: https://docs.puter.com
  Referer: https://docs.puter.com/
  User-Agent: Mozilla/5.0 ... Chrome/120 ...
  ```
- **响应是 NDJSON**（一行一个 JSON），不是 SSE `data:` 格式。每行形如 `{"type":"text","text":"..."}`。

### 2. driver 路由表（实测）

| 模型前缀 | driver 名 |
|---------|----------|
| `gpt*`, `o1`, `o3`, `o4` | `openai-completion` |
| `claude*` | `claude` |
| `gemini*` | `gemini` |
| `grok*` | `xai` |
| `z-ai/glm-*`, `glm*` | **未知，待实测**（候选：`zai` / `z-ai` / `openai-completion`） |

> GLM-5.2 的 driver 名无法在 token 失效状态下确认。拿到可用 token 后，需对 `zai` / `z-ai` / `openai-completion` 三个候选逐一实测。

### 3. auth_token 的性质

- 是一个 JWT（`eyJ...` 开头，约 260 字符）。
- **会过期**，过期后 Puter 返回：
  ```json
  {
    "error": "Re-authentication required",
    "code": "reauth_required",
    "reason": "token_v1",
    "auth_id": "cfc492c6-...",
    "reauth_token": "eyJ..."  // 短时（10分钟）有效的续期凭证
  }
  ```
- **`reauth_token` 的续期端点未知**。盲试了 6 个路径全部 404：
  - `/reauth` `/auth/reauth` `/users/reauth` `/signin/reauth` `/v1/auth/reauth` `/v2/auth/reauth`
- `puter.js` 是 minified 的，端点路径被字符串拼接拆散，grep 挖不出。

---

## 二、匿名 Token 路线 — 已死（实测确认）

### 结论：Puter 当前**不再签发匿名 token**

用 Playwright headless Chromium 实测 4 次：

| 操作 | 结果 |
|------|------|
| 访问 `https://puter.com/` 后读 `localStorage` | 只有 `{"has_visited_before":"true"}`，**无 token** |
| 调 `puter.auth.signInAnonymously()` | `TypeError: ...is not a function`（方法不存在） |
| 调 `puter.ai.chat('hi')` | `{"status":401,"message":"Unauthorized"}` |
| 监听 `api.puter.com` 请求的 `authorization` 头 | **从未出现**（没触发任何带 token 的请求） |

`puter.auth` 暴露的方法只有：`signIn`, `isSignedIn`, `getUser`, `signOut`, `puter`, `authToken`, `APIOrigin`, `appID`。
**没有 `signInAnonymously`**。

### 原因

Puter 在 2025 年加了**绑卡验证**（"Verify Your Card"）来堵匿名白嫖的口子。这是平台级政策变更，不是我们代码的问题。所谓"用户付费"模型被收紧了。

### 之前为什么能匿名

记忆里"之前能匿名"的状态是 Puter **早期**的策略，那时访问首页会自动签发一个临时 JWT。**这个行为已经被 Puter 关掉**。继续基于匿名思路做自动 token 池是**死路**。

---

## 三、绑卡问题（用户提供）

- 旧账号 `2864660459` 状态：`This account is suspended.`（被封）
- 新建账号登录后：弹出 `Verify Your Card`（绑卡验证，"不会扣款"，但需绑卡）
- 绑卡验证无法用代码绕过，**只能人工完成**。

> 绑不绑卡是用户决策，自动化工具不应也无法替用户做。

---

## 四、当前唯一可行的闭环路径

```
[用户手动登录 Puter 一次（含绑卡）]
        ↓ Playwright 有头浏览器抓 localStorage / cookie
[拿到真实 auth_token]
        ↓ 存入 puter-python 的 SQLite accounts 表
[puter-python 服务用该 token 调上游]
        ↓ /v1/messages Anthropic 翻译层（已写好）
[Claude Code CLI 接入]
```

**前提**：必须有一个能登录的 Puter 号。在号搞定之前，整条链路无法实测 GLM-5.2 与 Claude Code 接入。

---

## 五、代码现状盘点

### 已完成

| 文件 | 状态 |
|------|------|
| `puter_bridge.py` | ✅ 已加 `iter_internal_events()` 中性事件流，支持 OpenAI/Anthropic 两种翻译层复用；GLM 模型名已加入；driver 映射加了 `zai` 候选（环境变量 `PUTER_GLM_DRIVER` 可覆盖） |
| `anthropic_provider.py` | ✅ 已新建。`/v1/messages` 端点，Anthropic↔OpenAI 双向翻译，支持流式 SSE 事件（`message_start`/`content_block_delta`/`message_stop`）与非流式；`tool_use`/`tool_result` 块映射写好 |
| `app.py` | ✅ 已注册 Anthropic 路由 |
| `token_manager.py` | ⚠️ 已写匿名 token 池脚本，但**匿名路已死，此脚本当前抓不到 token** |

### 已验证可跑的部分

- FastAPI 服务在 `127.0.0.1:8088` 启动正常，`/health`、`/v1/messages`、`/v1/chat/completions` 路由全部注册成功。
- 上游 `/drivers/call` 连通性正常（能拿到 401 响应，说明网络/headers/请求体形状全对，**只差一个有效 token**）。

### 阻塞点

1. **没有可用 token** → 无法实测 GLM-5.2 driver 名
2. **没有可登录的号** → 无法获取 token
3. **绑卡** → 人工决策，自动化无法推进

---

## 六、对接 Claude Code CLI 的缺口

`puter-python` 原本只有 OpenAI 格式（`/v1/chat/completions`）。Claude Code CLI 要的是 **Anthropic 格式**：

- `POST /v1/messages`
- 请求头：`x-api-key`、`anthropic-version: 2023-06-01`
- SSE 事件流：`message_start` → `content_block_start` → `content_block_delta`（`text_delta` / `input_json_delta`）→ `content_block_stop` → `message_delta` → `message_stop`
- `tool_use` / `tool_result` 块结构

**这部分翻译层已写好（`anthropic_provider.py`）**，但因无 token 未做端到端实测。最可能翻车的点：
- GLM 的 function calling 字段名与 Anthropic 不是 1:1
- 上游 tool_call 事件的具体形状未知（拿到 token 才能测）

---

## 七、备选方案（Puter 彻底走不通时）

如果绑卡放弃，把 `puter_bridge.py` 的上游适配层改成接：

1. **OpenRouter 免费模型层**（有免费 GLM/Claude 额度，需注册拿 key）
2. **Z.ai 官方 API**（有免费额度，$1.40/M input）
3. **SiliconFlow / 其他国产聚合**（部分有免费 GLM）

翻译层（`anthropic_provider.py`）是中性的，上游换掉就能复用。

---

## 八、安全与合规提示

- **绕 Puter 充值体系薅免费推理**，违反 Puter ToS，账号封禁风险自负。
- 文中所有 token 均为测试用例，**已过期/失效**，不构成可用凭证。
- 本文档仅供技术研究，不鼓励也不替用户做合规决策。

---

*最后更新：2026-07-27*
*生成者：逆向探索过程记录*

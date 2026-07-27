"""
Anthropic Messages API 翻译层。

把 Anthropic /v1/messages 协议翻译成 Puter 上游(PuterBridge)的中性事件流，
再把上游事件翻译回 Anthropic 的 SSE 事件序列 / 非流式响应。

设计要点：
- 请求侧：Anthropic messages[].content 块(text/image/tool_use/tool_result/thinking)
  翻译成上游(OpenAI 风格)messages 数组；system 块合并为一条 system message；
  tools 翻译成 OpenAI tools 数组透传(上游 driver 自行决定是否消费)。
- 响应侧：上游 text 事件 → content_block(text)；tool_call 事件 → content_block(tool_use)。
- 鉴权：x-api-key / authorization Bearer 校验，复用 AppConfig "api_key"。
"""
import json
import time
import uuid
import logging
from typing import Any, AsyncGenerator, Dict, List, Optional

from fastapi import Header, HTTPException, Request
from fastapi.responses import StreamingResponse, JSONResponse

from puter_bridge import PuterBridge

logger = logging.getLogger(__name__)

# Anthropic 请求里出现但我们必须透传上游的 model 别名映射：
# Claude Code 默认请求 claude-* 模型名。若直接透传，Puter 会按 claude driver 路由
# 真正的 Claude。若希望把它指向 GLM，可在 AppConfig 设置
#   key="anthropic_model_map"  value='{"claude-sonnet-4-5-20250929":"z-ai/glm-5.2"}'
DEFAULT_MODEL_MAP = {
    # 留空默认不改写，让上游真正模型(含 Claude)可用。
    # 想强制全走 GLM，在 AppConfig 加映射或设环境变量 ANTHROPIC_FORCE_MODEL。
}


def _load_model_map(db) -> Dict[str, str]:
    """从 AppConfig 读取 model_map(json 字符串)，允许运行时动态改写目标模型。"""
    try:
        import services
        raw = services.ConfigService.get_config(db, "anthropic_model_map")
        if raw:
            return json.loads(raw)
    except Exception as e:
        logger.debug(f"load model map failed: {e}")
    return dict(DEFAULT_MODEL_MAP)


def _resolve_model(model: Optional[str], db) -> str:
    """按映射表改写模型名；为空时落默认。"""
    if not model:
        return PuterBridge.DEFAULT_CHAT_MODEL
    m = _load_model_map(db)
    return m.get(model, model)


def _text_block_to_str(content: Any) -> str:
    """把 Anthropic content(string 或 block 数组)里的可读文本拼成字符串。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                parts.append(b.get("text", ""))
        return "".join(parts)
    return ""


def _anthropic_to_openai_messages(req: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Anthropic messages(+system) → OpenAI 风格 messages 数组。"""
    out: List[Dict[str, Any]] = []

    # system：Anthropic 支持字符串或 cache_control 块数组
    system = req.get("system")
    if system:
        out.append({"role": "system", "content": _text_block_to_str(system)})

    for msg in req.get("messages", []):
        role = msg.get("role", "user")
        content = msg.get("content")

        # 纯字符串最简单
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue

        if not isinstance(content, list):
            out.append({"role": role, "content": str(content)})
            continue

        # 块数组：按类型分发
        # tool_result 块要转成 OpenAI 的 role=tool 消息(单独一条)
        text_parts: List[str] = []
        tool_calls: List[Dict[str, Any]] = []
        image_parts: List[Dict[str, Any]] = []

        for b in content:
            if not isinstance(b, dict):
                continue
            btype = b.get("type")
            if btype == "text":
                text_parts.append(b.get("text", ""))
            elif btype == "image":
                src = b.get("source", {})
                if src.get("type") == "base64":
                    image_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{src.get('media_type','image/png')};base64,{src.get('data','')}"}
                    })
            elif btype == "tool_use":
                # assistant 块里的 tool_use → OpenAI assistant tool_calls
                args = b.get("input")
                tool_calls.append({
                    "id": b.get("id"),
                    "type": "function",
                    "function": {
                        "name": b.get("name"),
                        "arguments": json.dumps(args) if not isinstance(args, str) else args,
                    },
                })
            elif btype == "tool_result":
                # user 块里的 tool_result → OpenAI role=tool 消息
                tc_id = b.get("tool_use_id")
                rc = b.get("content")
                if isinstance(rc, list):
                    rc = "".join(
                        (x.get("text", "")) if isinstance(x, dict) and x.get("type") == "text"
                        else (json.dumps(x) if isinstance(x, dict) else str(x))
                        for x in rc
                    )
                elif not isinstance(rc, str):
                    rc = json.dumps(rc)
                out.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": rc,
                })
            elif btype == "thinking":
                # 思考块不上行给普通 chat completion，跳过
                continue

        # 组装本 message
        if role == "assistant" and tool_calls:
            mc: Dict[str, Any] = {"role": "assistant"}
            if text_parts:
                mc["content"] = "".join(text_parts)
            else:
                mc["content"] = None
            mc["tool_calls"] = tool_calls
            out.append(mc)
        elif image_parts and not text_parts:
            out.append({"role": role, "content": image_parts})
        elif text_parts and image_parts:
            merged: List[Any] = [{"type": "text", "text": "".join(text_parts)}] + image_parts
            out.append({"role": role, "content": merged})
        else:
            out.append({"role": role, "content": "".join(text_parts)})

    return out


def _anthropic_tools_to_openai(tools: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
    if not tools:
        return None
    out = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        # Anthropic input_schema → OpenAI parameters
        params = t.get("input_schema") or {}
        out.append({
            "type": "function",
            "function": {
                "name": t.get("name", ""),
                "description": t.get("description", ""),
                "parameters": params,
            },
        })
    return out or None


def _anthropic_tool_choice_to_openai(tc: Any) -> Any:
    if tc is None:
        return None
    if isinstance(tc, dict):
        t = tc.get("type")
        if t == "auto":
            return "auto"
        if t == "any":
            return "required"
        if t == "tool" and tc.get("name"):
            return {"type": "function", "function": {"name": tc["name"]}}
        if t == "none":
            return "none"
    return tc


def _sse(event_type: str, data: Dict[str, Any]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def anthropic_messages_stream(req: Dict[str, Any], token: str, db) -> AsyncGenerator[str, None]:
    """把 Puter 上游事件翻译成 Anthropic SSE 事件流。"""
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    model = _resolve_model(req.get("model"), db)
    upstream_req = {
        "model": model,
        "messages": _anthropic_to_openai_messages(req),
        "tools": _anthropic_tools_to_openai(req.get("tools")),
        "tool_choice": _anthropic_tool_choice_to_openai(req.get("tool_choice")),
    }

    # message_start
    yield _sse("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "model": req.get("model", model),  # 回传客户端期望的模型名
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    })

    block_idx = 0
    text_block_open = False
    tool_block_open = False  # 同时只维护一个工具块(简化)
    cur_tool_id = None
    cur_tool_name = None
    cur_tool_args = ""
    stop_reason = "end_turn"
    output_tokens = 0

    def open_text():
        nonlocal text_block_open
        if not text_block_open:
            text_block_open = True
            return _sse("content_block_start", {
                "type": "content_block_start",
                "index": block_idx,
                "content_block": {"type": "text", "text": ""},
            })
        return ""

    def close_text(new_idx=True):
        nonlocal text_block_open, block_idx
        if text_block_open:
            text_block_open = False
            s = _sse("content_block_stop", {"type": "content_block_stop", "index": block_idx})
            if new_idx:
                block_idx += 1
            return s
        return ""

    async for ev in PuterBridge.iter_internal_events(upstream_req, token):
        kind = ev.get("kind")

        if kind == "text":
            txt = ev.get("text", "")
            if not txt:
                continue
            yield open_text()
            output_tokens += max(1, len(txt) // 4)
            yield _sse("content_block_delta", {
                "type": "content_block_delta",
                "index": block_idx,
                "delta": {"type": "text_delta", "text": txt},
            })

        elif kind == "tool_call":
            # 关掉可能在写的文本块
            yield close_text()
            tidx = ev.get("index", 0)
            cid = ev.get("id") or f"toolu_{uuid.uuid4().hex[:24]}"
            name = ev.get("name") or ""
            args_chunk = ev.get("arguments") or ""
            # 简化：每个 tool_call 占一个新的 block，按到达顺序排
            block_idx_for_tool = block_idx
            # tool_use 的 content_block_start
            yield _sse("content_block_start", {
                "type": "content_block_start",
                "index": block_idx_for_tool,
                "content_block": {
                    "type": "tool_use",
                    "id": cid,
                    "name": name,
                    "input": {},
                },
            })
            if args_chunk:
                yield _sse("content_block_delta", {
                    "type": "content_block_delta",
                    "index": block_idx_for_tool,
                    "delta": {"type": "input_json_delta", "partial_json": args_chunk},
                })
            cur_tool_args = args_chunk
            # 收尾
            yield _sse("content_block_stop", {
                "type": "content_block_stop",
                "index": block_idx_for_tool,
            })
            block_idx += 1
            stop_reason = "tool_use"

        elif kind == "error":
            yield close_text(new_idx=False)
            # Anthropic 错误事件
            yield _sse("error", {
                "type": "error",
                "error": {"type": "api_error", "message": ev.get("message", "upstream error")},
            })
            return

        elif kind == "done":
            break

    # 收尾
    yield close_text(new_idx=False)

    yield _sse("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": {"output_tokens": output_tokens},
    })
    yield _sse("message_stop", {"type": "message_stop"})


async def anthropic_messages_nonstream(req: Dict[str, Any], token: str, db) -> Dict[str, Any]:
    """非流式：攒齐事件再组装一条 Anthropic message。"""
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    model = _resolve_model(req.get("model"), db)
    upstream_req = {
        "model": model,
        "messages": _anthropic_to_openai_messages(req),
        "tools": _anthropic_tools_to_openai(req.get("tools")),
        "tool_choice": _anthropic_tool_choice_to_openai(req.get("tool_choice")),
    }

    text_parts: List[str] = []
    tool_blocks: List[Dict[str, Any]] = []
    stop_reason = "end_turn"
    output_tokens = 0

    async for ev in PuterBridge.iter_internal_events(upstream_req, token):
        kind = ev.get("kind")
        if kind == "text":
            t = ev.get("text", "")
            text_parts.append(t)
            output_tokens += max(1, len(t) // 4)
        elif kind == "tool_call":
            try:
                inp = json.loads(ev.get("arguments") or "{}") if ev.get("arguments") else {}
            except Exception:
                inp = {}
            tool_blocks.append({
                "type": "tool_use",
                "id": ev.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                "name": ev.get("name") or "",
                "input": inp,
            })
            stop_reason = "tool_use"
        elif kind == "error":
            raise HTTPException(status_code=502, detail=ev.get("message", "upstream error"))
        elif kind == "done":
            break

    content: List[Dict[str, Any]] = []
    if text_parts:
        content.append({"type": "text", "text": "".join(text_parts)})
    content.extend(tool_blocks)
    if not content:
        content.append({"type": "text", "text": ""})

    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": req.get("model", model),
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 0,
            "output_tokens": output_tokens,
        },
    }


async def verify_anthropic_key(
    x_api_key: Optional[str],
    authorization: Optional[str],
    db,
):
    """校验客户端 x-api-key 或 Bearer。复用 AppConfig 的 api_key。"""
    import services
    expected = services.ConfigService.get_config(db, key="api_key")
    # 若未配置或为默认 "1"，放行(同 OpenAI 端点行为)
    if not expected or expected == "1":
        return
    provided = x_api_key
    if not provided and authorization and "bearer" in authorization.lower():
        provided = authorization.split(" ", 1)[-1]
    if not provided or provided != expected:
        raise HTTPException(status_code=401, detail={"type": "authentication_error", "message": "invalid x-api-key"})


async def handle_messages(request: Request, db):
    try:
        req = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json body")

    await verify_anthropic_key(
        request.headers.get("x-api-key"),
        request.headers.get("authorization"),
        db,
    )

    import services
    token = services.AccountService.get_next_token(db)
    if not token:
        raise HTTPException(status_code=400, detail="未找到活跃的 Puter 账号。请先在管理后台连接账号。")

    stream = bool(req.get("stream", False))
    if stream:
        return StreamingResponse(
            anthropic_messages_stream(req, token, db),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    else:
        body = await anthropic_messages_nonstream(req, token, db)
        return JSONResponse(body)


def register_anthropic_routes(app, get_db):
    from fastapi import Depends

    @app.post("/v1/messages")
    async def _messages(request: Request, db=Depends(get_db)):
        return await handle_messages(request, db)

    @app.get("/v1/messages")
    async def _messages_get(request: Request, db=Depends(get_db)):
        return await handle_messages(request, db)

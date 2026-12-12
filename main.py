"""
Bot Chat 平台接入插件（AstrBot）

作用：把 Bot Chat 里的一个频道接到 AstrBot，让 AI 以 Bot 身份在频道里聊天。

工作方式：
  1. 用 Bot Token 通过 WebSocket 连上 Bot Chat 的某个频道
  2. 收到别人发的消息 → 交给 LLM（可选用 AstrBot 里的人设）
  3. 把回复作为 Bot 的消息发回频道

LLM 调用有两条路，按顺序尝试：
  A. 插件自带的 OpenAI 兼容接口（配置里填 api_base / api_key / model）
  B. 如果 A 没配，回退到 AstrBot 自己的 provider

人设来源，按顺序：
  1. 配置里的 persona_prompt（最直接）
  2. 从 AstrBot 数据库按 persona_id 读取
  3. 都不用，纯默认助手
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import websockets

from astrbot.api import logger
from astrbot.api.star import Context, Star


class BotChatAdapter(Star):
    """把 Bot Chat 频道接进 AstrBot 的桥接器。"""

    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config: dict[str, Any] = config or {}
        self._task: asyncio.Task | None = None
        self._persona: str = ""
        # 按会话（用户 ID）隔离历史，避免不同发言者共享上下文互相污染
        self._history: dict[str, list[dict[str, str]]] = {}
        self._bot_id: str = str(self.config.get("bot_user_id") or "").strip()

    # ------------------------------------------------------------------ 生命周期
    async def initialize(self) -> None:
        self._persona = self._resolve_persona()
        token = str(self.config.get("bot_token") or "").strip()
        channel = str(self.config.get("channel_id") or "").strip()

        if not token or not channel:
            logger.warning("[botchat] 未配置 bot_token 或 channel_id，插件不启动")
            return

        self._task = asyncio.create_task(self._run_forever())
        logger.info(f"[botchat] 已启动，频道 {channel}")

    async def terminate(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        logger.info("[botchat] 已停止")

    # ------------------------------------------------------------------ 主循环
    async def _run_forever(self) -> None:
        backoff = 3
        while True:
            try:
                await self._connect_and_listen()
                backoff = 3
            except asyncio.CancelledError:
                raise
            except websockets.exceptions.ConnectionClosed as e:  # type: ignore[attr-defined]
                # 4401 = token 失效/账号被停用；4403 = 不再是频道成员
                logger.warning(
                    f"[botchat] WebSocket 被关闭 code={getattr(e, 'code', '?')} "
                    f"reason={getattr(e, 'reason', '') or '-'}，{backoff}s 后重连"
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[botchat] 连接异常：{type(e).__name__}: {e}，{backoff}s 后重连")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    def _ws_url(self) -> str:
        base = str(self.config.get("server_url") or "http://127.0.0.1:8765").rstrip("/")
        if base.startswith("https://"):
            base = "wss://" + base[len("https://"):]
        elif base.startswith("http://"):
            base = "ws://" + base[len("http://"):]
        channel = str(self.config.get("channel_id") or "")
        mode = self._auth_mode()
        if mode == "query":
            # 仅用于 0.1.x 旧服务端；0.2.0 已禁止把长期 JWT 放在 URL
            token = urllib.parse.quote(str(self.config.get("bot_token") or ""))
            return f"{base}/ws/channel/{channel}?token={token}"
        return f"{base}/ws/channel/{channel}"

    def _auth_mode(self) -> str:
        mode = str(self.config.get("ws_auth_mode") or "header").strip().lower()
        return mode if mode in ("header", "query") else "header"

    def _ws_headers(self) -> dict[str, str]:
        token = str(self.config.get("bot_token") or "").strip()
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def _connect_and_listen(self) -> None:
        url = self._ws_url()
        headers = self._ws_headers() if self._auth_mode() == "header" else {}
        connect_kwargs = {"ping_interval": 20, "open_timeout": 15}
        try:
            connector = websockets.connect(url, additional_headers=headers or None, **connect_kwargs)
        except TypeError:
            # websockets < 14 使用 extra_headers
            connector = websockets.connect(url, extra_headers=headers or None, **connect_kwargs)
        async with connector as ws:
            logger.info("[botchat] WebSocket 已连接")
            async for raw in ws:
                try:
                    evt = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                etype = evt.get("type")
                if etype == "ready":
                    online = evt.get("online")
                    logger.info(f"[botchat] ready，频道在线 {online} 人")
                elif etype == "message":
                    await self._handle_message(ws, evt)
                elif etype == "error":
                    logger.warning(f"[botchat] 服务端错误：{evt.get('detail')}")

    async def _handle_message(self, ws, evt: dict) -> None:
        author_id = str(evt.get("author_id") or "")
        # 不回复自己
        if self._bot_id and author_id == self._bot_id:
            return

        content = str(evt.get("content") or "").strip()
        if not content:
            return

        # 忽略以 / 开头的命令式消息，避免插件互相刷屏
        if content.startswith("/"):
            return

        author = str(evt.get("author_name") or "某人")
        logger.info(f"[botchat] {author}: {content[:60]}")

        try:
            # 用 author_id 作为会话 key，保证每个人的历史独立
            reply = await self._generate(content, author_id)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[botchat] 生成回复失败：{e}")
            reply = "（爱丽丝暂时连不上异世界……请稍后再试）"

        if not reply:
            return

        prefix = str(self.config.get("reply_prefix") or "")
        payload = {"type": "message", "content": prefix + reply}
        await ws.send(json.dumps(payload, ensure_ascii=False))

    # ------------------------------------------------------------------ LLM
    async def _generate(self, text: str, session_key: str) -> str:
        # 每个会话（用户）维护自己最近若干条对话作为上下文
        keep = int(self.config.get("max_history") or 12)
        hist = self._history.setdefault(session_key, [])
        hist.append({"role": "user", "content": text})
        if len(hist) > keep * 2:
            del hist[: len(hist) - keep * 2]

        reply = await self._call_openai_compatible(hist)
        if reply:
            hist.append({"role": "assistant", "content": reply})
            return reply

        reply = await self._call_astrbot_provider(text, session_key)
        if reply:
            hist.append({"role": "assistant", "content": reply})
            return reply

        return "（这个频道还没配好模型，请在插件配置里填 LLM API Key）"

    async def _call_openai_compatible(self, messages: list[dict[str, str]]) -> str | None:
        api_key = str(self.config.get("llm_api_key") or "").strip()
        if not api_key:
            return None
        api_base = str(self.config.get("llm_api_base") or "https://api.deepseek.com/v1").rstrip("/")
        model = str(self.config.get("llm_model") or "deepseek-chat")

        payload = {
            "model": model,
            "messages": ([{"role": "system", "content": self._persona}] if self._persona else [])
            + messages,
            "temperature": float(self.config.get("temperature") or 0.8),
            "max_tokens": int(self.config.get("max_tokens") or 500),
        }

        def _post() -> str | None:
            req = urllib.request.Request(
                f"{api_base}/chat/completions",
                data=json.dumps(payload).encode(),
                method="POST",
            )
            req.add_header("Content-Type", "application/json")
            req.add_header("Authorization", "Bearer " + api_key)
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    data = json.loads(r.read().decode())
                return (data["choices"][0]["message"]["content"] or "").strip()
            except urllib.error.HTTPError as e:
                logger.error(f"[botchat] LLM HTTP {e.code}: {e.read().decode()[:200]}")
                return None
            except Exception as e:  # noqa: BLE001
                logger.error(f"[botchat] LLM 请求失败：{e}")
                return None

        return await asyncio.to_thread(_post)

    async def _call_astrbot_provider(self, text: str, session_key: str) -> str | None:
        try:
            provider = self.context.get_using_provider()
        except Exception:  # noqa: BLE001
            provider = None
        if provider is None:
            return None
        try:
            resp = await provider.text_chat(
                prompt=text,
                session_id=f"botchat:{session_key}",
                system_prompt=self._persona or None,
            )
            return (getattr(resp, "completion_text", "") or "").strip() or None
        except Exception as e:  # noqa: BLE001
            logger.error(f"[botchat] AstrBot provider 调用失败：{e}")
            return None

    # ------------------------------------------------------------------ 人设
    def _resolve_persona(self) -> str:
        direct = str(self.config.get("persona_prompt") or "").strip()
        if direct:
            return direct

        persona_id = str(self.config.get("persona_id") or "").strip()
        if not persona_id:
            return ""

        db_path = str(self.config.get("persona_db") or "").strip()
        candidates = [p for p in [db_path, "/root/astrbot/data/data_v4.db"] if p]
        for path in candidates:
            if not path or not os.path.exists(path):
                continue
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                row = conn.execute(
                    "select system_prompt from personas where persona_id = ?", (persona_id,)
                ).fetchone()
                conn.close()
                if row and row[0]:
                    logger.info(f"[botchat] 已加载人设 {persona_id}（{len(row[0])} 字）")
                    return row[0]
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[botchat] 读取人设失败 {path}: {e}")
        logger.warning(f"[botchat] 未找到人设 {persona_id}，将使用默认助手语气")
        return ""

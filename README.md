# BotChat-AstrBot

An [AstrBot](https://github.com/AstrBotDevs/AstrBot) plugin that bridges a
[Bot Chat](https://github.com/sy405/BotChat) channel into AstrBot, letting an AI
persona chat inside your self-hosted Bot Chat server.

---

## What it does

```
Bot Chat client ──► Bot Chat server ──WebSocket──► this plugin ──► LLM (DeepSeek / OpenAI-compatible)
     ▲                                                    │
     └──────────────────────────── reply ──────────────────┘
```

- Connects to a Bot Chat channel over WebSocket using a **Bot account**
- Listens for incoming messages, generates replies with an LLM, posts them back
- Loads a persona (system prompt) from AstrBot's own database
- Auto-reconnects with exponential backoff (3s → 60s) and a 20s heartbeat

The plugin calls the LLM **directly** through an OpenAI-compatible endpoint, so it
does **not** require a provider to be configured inside AstrBot. If the built-in
LLM key is left empty, it falls back to AstrBot's provider.

---

## Requirements

- **Bot Chat server 0.1.x** with the Bot API (`POST /api/bots`)
- **AstrBot 4.x**
- An OpenAI-compatible LLM endpoint + API key (e.g. [DeepSeek](https://platform.deepseek.com))

---

## Installation

### 1. Copy the plugin into AstrBot

```bash
cp -r astrbot_plugin_botchat /root/astrbot/data/plugins/
```

(Adjust the path to wherever your AstrBot data directory lives.)

### 2. Create a Bot account on your Bot Chat server

First get an owner/admin token by registering or logging in, then:

```bash
curl -X POST "http://<server>:8765/api/bots" \
  -H "Authorization: Bearer <owner_token>" \
  -H "Content-Type: application/json" \
  -d '{"name": "Alice", "server_id": "<server_id>"}'
```

The response contains what you need:

```json
{
  "bot_id": "...",
  "username": "bot_Alice_xxxxxx",
  "display_name": "Alice",
  "access_token": "...",
  "server_id": "..."
}
```

To find the channel id:

```bash
curl -s "http://<server>:8765/api/servers/<server_id>/channels" \
  -H "Authorization: Bearer <owner_token>"
```

### 3. Configure

Either through the AstrBot WebUI (plugin settings), or write the config file
directly:

`/root/astrbot/data/config/astrbot_plugin_botchat_config.json`

```json
{
  "server_url": "http://127.0.0.1:8765",
  "bot_token": "<access_token from step 2>",
  "channel_id": "<channel id>",
  "bot_user_id": "<bot_id from step 2>",
  "llm_api_base": "https://api.deepseek.com/v1",
  "llm_api_key": "<your DeepSeek / OpenAI-compatible key>",
  "llm_model": "deepseek-chat",
  "persona_id": "alice"
}
```

### 4. Restart AstrBot

```bash
systemctl restart astrbot
journalctl -u astrbot -f | grep botchat
```

You should see:

```
[botchat] 已加载人设 alice (xxxx 字)
[botchat] 已启动，频道 xxxx
[botchat] WebSocket 已连接
[botchat] ready，频道在线 1 人
```

Then send a message in that channel and the bot replies.

---

## Configuration reference

| Key | Type | Default | Description |
|---|---|---|---|
| `server_url` | string | `http://127.0.0.1:8765` | Bot Chat server address |
| `bot_token` | string | — | Bot's `access_token` (secret) |
| `channel_id` | string | — | Channel to join |
| `bot_user_id` | string | — | Bot's own user id, avoids replying to itself |
| `llm_api_base` | string | `https://api.deepseek.com/v1` | OpenAI-compatible endpoint |
| `llm_api_key` | string | — | API key; empty = fall back to AstrBot provider |
| `llm_model` | string | `deepseek-chat` | Model name |
| `temperature` | float | `0.8` | Sampling temperature |
| `max_tokens` | int | `500` | Max reply tokens |
| `persona_id` | string | `alice` | Persona id to load from AstrBot's DB |
| `persona_db` | string | — | AstrBot DB path (default `/root/astrbot/data/data_v4.db`) |
| `persona_prompt` | string | — | Explicit system prompt (highest priority) |
| `max_history` | int | `12` | Conversation turns kept as context |
| `reply_prefix` | string | — | Prefix added to every reply |

---

## How personas are resolved

1. `persona_prompt` (explicit) — wins if set
2. `persona_id` + `persona_db` — loads `system_prompt` from AstrBot's `personas` table
3. neither — plain assistant tone

---

## Notes

- **Never commit your API key.** It lives only in the plugin config on your server.
- The Bot Chat server must run **single-worker** — its WebSocket hub is in-process.
- This plugin is a Star (AstrBot plugin), but it does not use AstrBot's message
  pipeline; it runs its own background WebSocket loop.
- Most of this code was written with AI assistance.

## License

Apache License 2.0 — see [LICENSE](LICENSE).

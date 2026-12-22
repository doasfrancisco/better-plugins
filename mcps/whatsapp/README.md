# WhatsApp MCP Server (Beeper-backed)

Query WhatsApp (and other networks) via the Beeper Desktop local API at `http://localhost:23373`. Supersedes the Electron/Puppeteer implementations in `mcps/whatsapp_legacy/` and `mcps/whatsapp_legacy_v2/`.

## Tools

| Tool | What it does |
|------|---------------|
| `beeper_get_my_info` | Returns `/v1/info` server metadata + `/v1/accounts` connected networks. |
| `whatsapp_list_chats` | List WhatsApp chats (DMs + groups) filtered by `query`, `tag`, and/or `since` (ISO timestamp). |
| `whatsapp_get_messages` | Read messages in a chat by `chat_id`. Default window: last 48h; override via `since` (ISO datetime). |
| `whatsapp_download_files` | Download attachment tokens from `get_messages` output into `~/Downloads`. |
| `whatsapp_tag_contacts` | Add/remove tags on chats by `chat_id` (from `list_chats`). Batch: `[{chat_id, tags, action}]`. |
| `whatsapp_send_message` | Send a text message to one chat: `chat_id`, `text`, `client_key`, optional `reply_to_message_id`. Write operation: the agent shows the exact text and chat and waits for the user's confirmation first. |

## Sending without double sends

The Beeper Desktop API has no idempotency key for sends, so the MCP keeps one itself in `sent.json` (next to `server.py`, gitignored, entries kept 30 days, the text is stored only as a hash).

- Give each message a new unique `client_key` (for example a UUID) and keep it with the draft.
- After a timeout or a `send_outcome_unknown` error, call again with the **same** `client_key`, `chat_id` and `text`. The call returns the first result with `duplicate: true` and sends nothing new, or finds the message in the chat, or answers `send_outcome_unknown` again.
- Never send the same draft with a new key unless `whatsapp_get_messages` shows that it is not in the chat.
- The SDK's own automatic retries are off for sends.

Errors start with a code: `empty_text`, `invalid_client_key`, `invalid_chat_id`, `chat_not_found`, `not_whatsapp_chat`, `reply_not_found`, `client_key_conflict`, `send_in_progress`, `send_rejected`, `beeper_error`, `beeper_unreachable` (nothing was sent), and `send_outcome_unknown`.

The token in `.env` must have the `write` scope.

## Setup

1. Install [Beeper Desktop](https://www.beeper.com) v4.1.169+.
2. Enable the Desktop API: **Settings → Developers → Beeper Desktop API → toggle on**.
3. Create an access token: **Settings → Developers → Approved connections → "+"**.
4. Add it to the repo root `.env`:
   ```
   BEEPER_ACCESS_TOKEN='...'
   ```
5. Install dependencies:
   ```bash
   cd mcps/whatsapp
   uv sync
   ```

## Tests

```bash
uv run python -m unittest test_send_message -v
```

They use a fake Beeper client and never send a message.

## Run it locally

```bash
uv run fastmcp run server.py
```

## Connect to Claude Code

```bash
claude mcp add -s user whatsapp -- uv run --directory /path/to/repo/mcps/whatsapp fastmcp run server.py
```

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx

_log_dir = Path(__file__).parent / "logs"
_log_dir.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[RotatingFileHandler(_log_dir / "beeper.log", maxBytes=5_000_000, backupCount=1)],
)

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import File
from beeper_desktop_api import APIConnectionError, APIStatusError, APITimeoutError, NotFoundError
from beeper_client import build_client

mcp = FastMCP(
    "Beeper",
    instructions="""IMPORTANT: Always discover a tool's schema with ToolSearch BEFORE calling it for the first time.

To read WhatsApp messages:
1. Call whatsapp_list_chats to find the chat and grab its id.
   - Requires at least one of: query (name/phone substring), tag, or since (ISO timestamp).
2. Pass that id into whatsapp_get_messages to read the conversation.

CRITICAL — whatsapp_get_messages returns pre-formatted conversation output.
You MUST paste the ENTIRE text content into your response as a verbatim code block.
Do NOT summarize, paraphrase, abbreviate, or skip any messages. Show EVERY line.

Attachments appear as [token] "fileName" in whatsapp_get_messages output.
To download, pass the tokens to whatsapp_download_files, and pass the matching
real file names via `names` (same order). Save each returned file to ~/Downloads
under its returned name (the real fileName when provided).

To send a WhatsApp message (whatsapp_send_message) — this is a WRITE operation:
1. Find the chat with whatsapp_list_chats and take its id.
2. Tell the user EXACTLY what you will send and to whom: the chat name, the chat id,
   and the full message text, verbatim.
3. STOP your turn. Do NOT call whatsapp_send_message in the same message.
   Wait for the user to reply with an explicit confirmation.
4. Only then call whatsapp_send_message with that chat_id, that exact text, and a new
   unique client_key. If the call times out or fails with send_outcome_unknown, retry
   with the SAME client_key; never invent a new key for the same message.""",
)

_client = None
def _get_client():
    global _client
    if _client is None:
        _client = build_client()
    return _client

def _json(data) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, default=str)

def _to_dict(obj):
    if isinstance(obj, list):
        return [_to_dict(x) for x in obj]
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    return obj


# ── Tag store (tags.json) ────────────────────────────────────────────

_TAGS_PATH = Path(__file__).parent / "tags.json"

def _read_tags() -> dict:
    with _TAGS_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)
        
def _write_tags(data: dict) -> None:
    with _TAGS_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


# ── WhatsApp-flavored tools ──────────────────────────────────────────

def _other_participant(chat: dict) -> dict:
    """Return the non-self participant of a DM (or empty dict)."""
    items = (chat.get("participants") or {}).get("items") or []
    for p in items:
        if not p.get("isSelf"):
            return p
    return {}

def _chat_matches(chat: dict, query: str) -> bool:
    """AND-of-words match on title, ids, and phone."""
    q_words = [w for w in query.lower().split() if w]
    if not q_words:
        return True
    other = _other_participant(chat)
    haystacks = [
        str(chat.get("title") or "").lower(),
        str(chat.get("id") or "").lower(),
        str(other.get("id") or "").lower(),
        str(other.get("fullName") or "").lower(),
        str(other.get("phoneNumber") or "").lower(),
    ]
    return all(any(qw in h for h in haystacks) for qw in q_words)

def _shape_chat(chat: dict, tags: list[str]) -> dict:
    """Project a Beeper Chat into the WhatsApp MCP contact shape."""
    is_group = chat.get("type") == "group"
    other = {} if is_group else _other_participant(chat)
    phone = (other.get("phoneNumber") or "").lstrip("+")
    return {
        "id": chat.get("id"),
        "name": chat.get("title"),
        "number": phone,
        "isGroup": is_group,
        "unreadCount": chat.get("unreadCount"),
        "pinned": chat.get("isPinned"),
        "archived": chat.get("isArchived"),
        "muted": chat.get("isMuted"),
        "lastActivity": chat.get("lastActivity"),
        "preview": chat.get("preview"),
        "tags": tags,
    }


@mcp.tool()
def whatsapp_list_chats(
    query: str | None = None,
    tag: str | None = None,
    since: str | None = None,
) -> str:
    """List WhatsApp chats (DMs + groups). At least one of `query`, `tag`, or `since` is required.
      • query  — substring match on chat title, id, contact name, or phone
      • tag    — filter by tag (e.g. family, work, partner, followup)
      • since  — ISO datetime; chats with lastActivity at or after this time

    Each result includes its tags. Pass a result's id into whatsapp_get_messages
    to read the conversation.

    Default tags: family, work, partner, followup. Custom tags are auto-created
    on first use via whatsapp_tag_contacts.
    """
    if not query and not tag and not since:
        return "Pass at least one of `query`, `tag`, or `since`."

    client = _get_client()
    contact_tags = _read_tags().get("contacts", {})

    chats = [_to_dict(c) for c in client.chats.list(account_ids=["whatsapp"])]

    if query:
        chats = [c for c in chats if _chat_matches(c, query)]
    if tag:
        chats = [c for c in chats if tag in contact_tags.get(c.get("id") or "", [])]
    if since:
        chats = [c for c in chats if (c.get("lastActivity") or "") >= since]

    shaped = [_shape_chat(c, contact_tags.get(c.get("id") or "", [])) for c in chats]
    return _json(shaped)


_MEDIA_LABELS = {
    "IMAGE": "📷  Photo",
    "VIDEO": "🎥  Video",
    "VOICE": "🎤  Voice note",
    "AUDIO": "🎵  Audio",
    "FILE": "📎  File",
    "STICKER": "💬  Sticker",
    "LOCATION": "📍  Location",
    "REACTION": "👍  Reaction",
    "NOTICE": "ℹ️",
}
_DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_MONTH_NAMES = ["January", "February", "March", "April", "May", "June",
                "July", "August", "September", "October", "November", "December"]

def _parse_ts(ts) -> datetime:
    if isinstance(ts, datetime):
        return ts
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))


# ── Media prefix (cached once per process) ───────────────────────────

_MEDIA_PREFIX: str | None = None  # e.g. "mxc://local.beeper.com/doasfrancisco_"

def _get_media_prefix() -> str:
    global _MEDIA_PREFIX
    if _MEDIA_PREFIX is None:
        accts = _get_client().accounts.list()
        matrix = next((a for a in accts if a.network in ("Beeper", "Beeper (Matrix)")), None)
        if not matrix:
            raise RuntimeError("Beeper (Matrix) account not found in accounts.list()")
        user_id = matrix.user.id  # "@doasfrancisco:beeper.com"
        username = user_id.lstrip("@").split(":")[0]
        _MEDIA_PREFIX = f"mxc://local.beeper.com/{username}_"
    return _MEDIA_PREFIX

def _strip_prefix(mxc_id: str) -> str:
    """mxc://local.beeper.com/doasfrancisco_<hash> → <hash>. Fallback: return as-is."""
    if not mxc_id:
        return ""
    try:
        prefix = _get_media_prefix()
        if mxc_id.startswith(prefix):
            return mxc_id[len(prefix):]
    except Exception:
        pass
    return mxc_id

def _format_messages(messages: list[dict]) -> str:
    messages = sorted(messages, key=lambda m: _parse_ts(m.get("timestamp")))
    lines: list[str] = []
    last_date = ""
    for m in messages:
        dt = _parse_ts(m.get("timestamp")).astimezone()
        date_key = dt.strftime("%Y-%m-%d")
        if date_key != last_date:
            last_date = date_key
            if lines:
                lines.append("")
            lines.append(f"-- {_DAY_NAMES[dt.weekday()]}, {_MONTH_NAMES[dt.month - 1]} {dt.day} --")

        hour12 = dt.hour % 12 or 12
        ampm = "PM" if dt.hour >= 12 else "AM"
        time = f"{hour12}:{dt.minute:02d} {ampm}"

        sender = "< You" if m.get("isSender") else f"> {m.get('senderName') or m.get('senderID') or ''}"

        caption = m.get("text") or ""
        mtype = m.get("type")
        label = _MEDIA_LABELS.get(mtype)

        if label and mtype != "TEXT":
            atts = m.get("attachments") or []
            att = atts[0] if atts else None
            token_part = ""
            if att:
                file_name = att.get("fileName") or ""
                hash_part = _strip_prefix(att.get("id") or "")
                ext = Path(file_name).suffix
                if hash_part:
                    token_part = f" [{hash_part}{ext}]"
                    if file_name:
                        token_part += f' "{file_name}"'
            caption_part = f" ({caption})" if caption else ""
            body = f"{label}{token_part}{caption_part}"
        else:
            body = caption

        lines.append(f"{sender} ({time}) -- {body}")
    return "\n".join(lines)


@mcp.tool()
def whatsapp_get_messages(chat_id: str, since: str | None = None) -> str:
    """Read messages from a WhatsApp chat (DM or group) by chat_id.

      • chat_id — Matrix room id from whatsapp_list_chats (e.g. "!abc:beeper.local")
      • since   — ISO datetime; only messages at or after this time. Default: 48h ago.

    Returns pre-formatted conversation output — paste the entire block verbatim.
    Do NOT summarize, paraphrase, abbreviate, or skip any messages.
    """
    if not since:
        since = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()

    client = _get_client()
    messages = [_to_dict(m) for m in client.messages.search(chat_ids=[chat_id], date_after=since)]
    if not messages:
        return f"No messages in the requested window (since {since})."

    formatted = _format_messages(messages)
    return f"[VERBATIM — paste this entire block into your response. Do NOT summarize or skip lines.]\n\n{formatted}"


@mcp.tool()
def whatsapp_tag_contacts(entries: list[dict]) -> str:
    """Add or remove tags on one or more WhatsApp chats (DMs or groups) in a single call.

    Each entry: {chat_id, tags, action}.
      • chat_id — Matrix room id from whatsapp_list_chats (e.g. "!abc:beeper.local")
      • tags    — list of tag names (e.g. ["family", "followup"])
      • action  — "add" (default) or "remove"

    Custom tags are auto-created with an empty description on first use.
    Default tags: family, work, partner, followup.
    """
    data = _read_tags()
    tags_map = data.setdefault("tags", {})
    contact_tags = data.setdefault("contacts", {})
    lines = []

    for entry in entries:
        chat_id = entry.get("chat_id")
        tags = entry.get("tags") or []
        action = entry.get("action", "add")

        if not chat_id or not tags:
            lines.append(f'"{chat_id}": missing chat_id or tags')
            continue

        current = set(contact_tags.get(chat_id, []))
        if action == "remove":
            current.difference_update(tags)
        else:
            for t in tags:
                tags_map.setdefault(t, {"description": ""})
            current.update(tags)

        if current:
            contact_tags[chat_id] = sorted(current)
        else:
            contact_tags.pop(chat_id, None)

        lines.append(f'"{chat_id}": [{", ".join(sorted(current))}]')

    _write_tags(data)
    return "\n".join(lines)


_log = logging.getLogger("whatsapp.send")
_SENT_PATH = Path(__file__).parent / "sent.json"
_SENT_LOCK = threading.Lock()
_SENT_KEEP_DAYS = 30
_SEND_TIMEOUT_SECONDS = 30
_STALE_SENDING_SECONDS = 120
_RESOLVE_WAIT_SECONDS = 5
_RESOLVE_POLL_SECONDS = 0.5
_CLIENT_KEY_MAX = 200


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _read_sent() -> dict:
    if not _SENT_PATH.exists():
        return {}
    with _SENT_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def _write_sent(data: dict) -> None:
    tmp = _SENT_PATH.with_name(_SENT_PATH.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, _SENT_PATH)


def _update_sent(key: str, entry: dict | None) -> None:
    with _SENT_LOCK:
        data = _read_sent()
        if entry is None:
            data.pop(key, None)
        else:
            data[key] = entry
        _write_sent(data)


def _claim_send(key: str, entry: dict) -> dict | None:
    cutoff = _now() - timedelta(days=_SENT_KEEP_DAYS)
    with _SENT_LOCK:
        data = {k: v for k, v in _read_sent().items() if _parse_ts(v["started_at"]) >= cutoff}
        existing = data.get(key)
        if existing is None:
            data[key] = entry
        _write_sent(data)
        return existing


def _fingerprint(chat_id: str, text: str, reply_to_message_id: str | None) -> str:
    raw = json.dumps([chat_id, text, reply_to_message_id or ""], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _sent_result(entry: dict, key: str, duplicate: bool) -> str:
    return _json({
        "status": "sent",
        "chat_id": entry["chat_id"],
        "message_id": entry["message_id"],
        "pending_message_id": entry["pending_message_id"],
        "client_key": key,
        "duplicate": duplicate,
    })


def _unknown_error(key: str, chat_id: str) -> ToolError:
    return ToolError(
        f"send_outcome_unknown: the send with client_key {key!r} to chat {chat_id!r} may or may not "
        "have reached WhatsApp, and the message was not found in the chat yet. Retry later with the "
        "SAME client_key; it never sends twice. If you must decide now, read the chat with "
        "whatsapp_get_messages, and send with a NEW client_key only if the message is not there."
    )


def _beeper_error(exc: Exception) -> ToolError:
    if isinstance(exc, APIStatusError):
        return ToolError(f"beeper_error: Beeper answered {exc.status_code}: {exc.message}. Nothing was sent.")
    return ToolError(f"beeper_unreachable: the Beeper Desktop API did not answer ({type(exc).__name__}). Nothing was sent.")


def _find_own_message(client, chat_id: str, text: str, started_at: str) -> str | None:
    since = (_parse_ts(started_at) - timedelta(minutes=1)).isoformat()
    try:
        messages = [_to_dict(m) for m in client.messages.search(chat_ids=[chat_id], date_after=since)]
    except Exception:
        _log.exception("lookup of an unknown send failed")
        return None
    for m in messages:
        if m.get("isSender") and (m.get("text") or "").strip() == text.strip():
            return m.get("id")
    return None


def _handle_existing(client, key: str, fingerprint: str, entry: dict, text: str) -> str:
    if entry.get("fingerprint") != fingerprint:
        raise ToolError(
            f"client_key_conflict: client_key {key!r} was already used for a different chat, text or "
            "reply. Nothing was sent. Use a new client_key for a new message."
        )
    status = entry.get("status")
    if status == "sent":
        return _sent_result(entry, key, True)
    stale = (_now() - _parse_ts(entry["started_at"])).total_seconds() > _STALE_SENDING_SECONDS
    if status == "sending" and not stale:
        raise ToolError(
            f"send_in_progress: a send with client_key {key!r} started at {entry['started_at']} has not "
            "finished. Nothing new was sent. Retry with the same client_key in a few seconds."
        )
    found = _find_own_message(client, entry["chat_id"], text, entry["started_at"])
    if not found:
        raise _unknown_error(key, entry["chat_id"])
    entry.update(status="sent", message_id=found, pending_message_id=entry.get("pending_message_id") or found,
                 sent_at=_now().isoformat())
    _update_sent(key, entry)
    return _sent_result(entry, key, True)


def _check_target(client, chat_id: str, reply_to_message_id: str | None) -> None:
    try:
        chat = _to_dict(client.chats.retrieve(chat_id))
    except NotFoundError:
        raise ToolError(
            f"chat_not_found: there is no chat with id {chat_id!r}. Nothing was sent. "
            "Take the id from whatsapp_list_chats."
        ) from None
    except Exception as exc:
        raise _beeper_error(exc) from None
    if not str(chat.get("accountID") or "").startswith("whatsapp"):
        raise ToolError(f"not_whatsapp_chat: chat {chat_id!r} is not a WhatsApp chat. Nothing was sent.")
    if not reply_to_message_id:
        return
    try:
        client.get(f"/v1/chats/{chat_id}/messages/{reply_to_message_id}", cast_to=object)
    except NotFoundError:
        raise ToolError(
            f"reply_not_found: there is no message {reply_to_message_id!r} in chat {chat_id!r}. Nothing was sent."
        ) from None
    except Exception as exc:
        raise _beeper_error(exc) from None


def _resolve_message_id(client, chat_id: str, pending_id: str) -> str:
    deadline = time.monotonic() + _RESOLVE_WAIT_SECONDS
    while True:
        try:
            msg = client.get(f"/v1/chats/{chat_id}/messages/{pending_id}", cast_to=object)
            if isinstance(msg, dict) and msg.get("id") and msg["id"] != pending_id:
                return msg["id"]
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return pending_id
        time.sleep(_RESOLVE_POLL_SECONDS)


def _not_sent(exc: Exception) -> bool:
    if isinstance(exc, APIStatusError):
        return exc.status_code < 500
    if isinstance(exc, APIConnectionError):
        return isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout))
    return False


@mcp.tool()
def whatsapp_send_message(
    chat_id: str,
    text: str,
    client_key: str,
    reply_to_message_id: str | None = None,
) -> str:
    """Send a text message to one WhatsApp chat. WRITE operation: only call it after the user
    has seen the exact text and the chat, and has confirmed.

      • chat_id             — chat id from whatsapp_list_chats (e.g. "!abc:beeper.local")
      • text                — the message text, sent as given. Must not be empty.
      • client_key          — a unique key for THIS message (e.g. a UUID), at most 200 chars.
                              A retry with the same key never sends twice: it returns the
                              first result. A new message needs a new key.
      • reply_to_message_id — optional id of a message in the same chat to reply to.

    Returns JSON: status ("sent"), chat_id, message_id, pending_message_id, client_key,
    duplicate (true when this key was already sent and nothing new was sent).

    Errors (nothing is sent): empty_text, invalid_client_key, invalid_chat_id, chat_not_found,
    not_whatsapp_chat, reply_not_found, client_key_conflict, send_in_progress, send_rejected,
    beeper_error, beeper_unreachable. Error send_outcome_unknown: the result is not known; retry
    with the same client_key.
    """
    if not isinstance(chat_id, str) or not chat_id.strip():
        raise ToolError("invalid_chat_id: chat_id is empty. Nothing was sent. Take the id from whatsapp_list_chats.")
    if not isinstance(text, str) or not text.strip():
        raise ToolError("empty_text: the text is empty. Nothing was sent.")
    if not isinstance(client_key, str) or not client_key.strip() or len(client_key) > _CLIENT_KEY_MAX:
        raise ToolError(
            f"invalid_client_key: client_key must be a non-empty string of at most {_CLIENT_KEY_MAX} "
            "characters, unique for each message. Nothing was sent."
        )
    if reply_to_message_id is not None and not reply_to_message_id.strip():
        reply_to_message_id = None

    client = _get_client()
    fingerprint = _fingerprint(chat_id, text, reply_to_message_id)

    with _SENT_LOCK:
        existing = _read_sent().get(client_key)
    if existing is not None:
        return _handle_existing(client, client_key, fingerprint, existing, text)

    _check_target(client, chat_id, reply_to_message_id)

    entry = {
        "status": "sending",
        "fingerprint": fingerprint,
        "chat_id": chat_id,
        "started_at": _now().isoformat(),
    }
    existing = _claim_send(client_key, entry)
    if existing is not None:
        return _handle_existing(client, client_key, fingerprint, existing, text)

    params = {"text": text}
    if reply_to_message_id:
        params["reply_to_message_id"] = reply_to_message_id
    try:
        resp = client.with_options(max_retries=0, timeout=_SEND_TIMEOUT_SECONDS).messages.send(chat_id, **params)
    except Exception as exc:
        _log.warning("send failed: key=%s chat=%s error=%s", client_key, chat_id, type(exc).__name__)
        if _not_sent(exc):
            _update_sent(client_key, None)
            if isinstance(exc, APIStatusError):
                raise ToolError(
                    f"send_rejected: Beeper refused the message ({exc.status_code}: {exc.message}). Nothing was sent."
                )
            raise _beeper_error(exc)
        entry["status"] = "unknown"
        _update_sent(client_key, entry)
        raise _unknown_error(client_key, chat_id)

    sent_chat_id = resp.chat_id or chat_id
    pending_id = resp.pending_message_id
    entry.update(
        status="sent",
        chat_id=sent_chat_id,
        pending_message_id=pending_id,
        message_id=_resolve_message_id(client, sent_chat_id, pending_id),
        sent_at=_now().isoformat(),
    )
    try:
        _update_sent(client_key, entry)
    except Exception:
        _log.exception("could not record sent message: key=%s", client_key)
    return _sent_result(entry, client_key, False)


_BEEPER_BASE = os.getenv("BEEPER_BASE_URL", "http://localhost:23373")
_BEEPER_TOKEN = os.getenv("BEEPER_ACCESS_TOKEN", "")


def _normalize_token(t: str, prefix: str) -> tuple[str, str]:
    user_prefix = prefix.rsplit("/", 1)[-1]
    if t.startswith(("mxc://", "localmxc://")):
        base, _, last = t.rpartition("/")
        stem, dot, ext = last.rpartition(".")
        if dot and ext.isalnum() and len(ext) <= 5:
            return f"{base}/{stem}", last
        return t, last
    p = Path(t)
    hash_part = p.stem
    if hash_part.startswith(user_prefix):
        hash_part = hash_part[len(user_prefix):]
    return f"{prefix}{hash_part}", f"{hash_part}{p.suffix}"


@mcp.tool()
def whatsapp_download_files(tokens: list[str], names: list[str] | None = None) -> list[File]:
    """Download attachments shown as [token] "fileName" in whatsapp_get_messages output.

      • tokens — attachment tokens from get_messages. Accepted forms:
        bare hash token ("hash.jpg"), prefixed token ("user_hash.jpg"),
        or full mxc URL ("mxc://local.beeper.com/user_hash").
      • names  — optional real file names, same order as tokens (the "fileName"
        shown next to each token). When given, each file is returned under
        its real name.

    Streams file bytes from Beeper's serve endpoint and returns them directly
    to the client. No files are saved on the server.
    Save each returned file to ~/Downloads under its returned name.
    """
    prefix = _get_media_prefix()
    results = []

    for i, t in enumerate(tokens):
        if not t:
            continue

        mxc_url, default_name = _normalize_token(t, prefix)
        name = default_name
        if names and i < len(names) and names[i]:
            name = names[i]

        resp = httpx.get(
            f"{_BEEPER_BASE}/v1/assets/serve",
            params={"url": mxc_url},
            headers={"Authorization": f"Bearer {_BEEPER_TOKEN}", "Accept": "*/*"},
            timeout=60,
        )
        resp.raise_for_status()
        fmt = Path(name).suffix.lstrip(".") or "bin"
        results.append(File(data=resp.content, format=fmt, name=Path(name).stem))

    return results


if __name__ == "__main__":
    mcp.run()

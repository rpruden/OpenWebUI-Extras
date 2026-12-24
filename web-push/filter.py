"""
title: Open WebUI Web Push
author: rpruden
version: 1.0.0
description: Sends iOS / desktop web push notifications when a reply finishes.
"""

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from typing import Optional

from pydantic import BaseModel, Field

DATA_DIR = "/app/backend/data"
PUSH_DIR = os.path.join(DATA_DIR, "push")
PYLIBS = os.path.join(DATA_DIR, "pylibs")
DB_PATH = os.path.join(DATA_DIR, "webui.db")
BUILD_DIR = "/app/build"
STATIC_DIRS = ("/app/backend/open_webui/static", os.path.join(BUILD_DIR, "static"))
INDEX_HTML = os.path.join(BUILD_DIR, "index.html")
SW_NAME = "push-sw.js"
CLIENT_NAME = "push-client.js"
SCRIPT_TAG = '<script src="/static/push-client.js" defer></script>'

if PYLIBS not in sys.path:
    sys.path.append(PYLIBS)

_HEAL_DONE = False


def _log(*args):
    try:
        print("[owui-push]", *args)
    except Exception:
        pass


def _load_vapid():
    with open(os.path.join(PUSH_DIR, "vapid.json"), "r", encoding="utf-8") as fh:
        return json.load(fh)


def _client_version():
    try:
        with open(os.path.join(PUSH_DIR, CLIENT_NAME), "rb") as fh:
            return hashlib.md5(fh.read()).hexdigest()[:8]
    except Exception:
        return ""


def heal_build():
    """Keep the served push assets in step with the masters in data/push."""
    global _HEAL_DONE
    if _HEAL_DONE:
        return
    try:
        for static_dir in STATIC_DIRS:
            if not os.path.isdir(static_dir):
                continue
            for name in (SW_NAME, CLIENT_NAME):
                src_path = os.path.join(PUSH_DIR, name)
                dest = os.path.join(static_dir, name)
                try:
                    with open(src_path, "rb") as src:
                        blob = src.read()
                except Exception:
                    continue
                try:
                    with open(dest, "rb") as cur:
                        same = cur.read() == blob
                except Exception:
                    same = False
                if not same:
                    with open(dest, "wb") as dst:
                        dst.write(blob)
                    os.chmod(dest, 0o644)
                    _log("restored", dest)
        if os.path.exists(INDEX_HTML):
            with open(INDEX_HTML, "r", encoding="utf-8") as fh:
                html = fh.read()
            version = _client_version()
            tag = '<script src="/static/push-client.js%s" defer></script>' % (
                ("?v=" + version) if version else ""
            )
            patched = re.sub(
                r'<script src="/static/push-client\.js[^"]*"[^>]*></script>', tag, html
            )
            if tag not in patched and CLIENT_NAME not in patched and "</head>" in patched:
                patched = patched.replace("</head>", "\t" + tag + "\n\t</head>", 1)
            if patched != html:
                with open(INDEX_HTML, "w", encoding="utf-8") as fh:
                    fh.write(patched)
                _log("patched", INDEX_HTML, version)
        _HEAL_DONE = True
    except Exception as exc:
        _log("heal failed:", exc)


def _attention_count(user_id, mode="conversations"):
    """Unread count for the app badge.

    mode="conversations" (default): one per unread conversation, as Open WebUI
    itself sees them. Chats: updated after the user's last read, ignoring ones with
    a reply still being generated. Channels: a member with a top-level message
    newer than its last read, skipping channels the member muted ("Mentions only").

    mode="messages": every unread message. Chats: assistant messages newer than the
    user's last read. Channels: messages by anyone other than the member newer than
    the member's last read (thread replies included), skipping muted channels.
    """
    if not user_id:
        return 0
    messages = str(mode or "").strip().lower() == "messages"
    total = 0
    try:
        with sqlite3.connect(DB_PATH, timeout=5) as db:
            if messages:
                row = db.execute(
                    "select count(*) from chat_message m "
                    "join chat c on c.id = m.chat_id "
                    "where c.user_id = ? and coalesce(c.archived, 0) = 0 "
                    "and m.role = 'assistant' "
                    "and m.created_at > coalesce(c.last_read_at, 0)",
                    (user_id,),
                ).fetchone()
                total += int((row or [0])[0] or 0)
                row = db.execute(
                    "select count(*) from message m "
                    "join channel_member cm on cm.channel_id = m.channel_id "
                    "join channel c on c.id = cm.channel_id "
                    "where cm.user_id = ? and c.deleted_at is null and c.archived_at is null "
                    "and coalesce(cm.is_channel_muted, 0) = 0 "
                    "and m.created_at > coalesce(cm.last_read_at, 0) "
                    "and (m.user_id is null or m.user_id != cm.user_id)",
                    (user_id,),
                ).fetchone()
                total += int((row or [0])[0] or 0)
            else:
                row = db.execute(
                    "select count(*) from chat c where c.user_id = ? "
                    "and coalesce(c.archived, 0) = 0 "
                    "and c.updated_at > coalesce(c.last_read_at, 0) "
                    "and not exists (select 1 from chat_message m where m.chat_id = c.id "
                    "and m.role = 'assistant' and m.done = 0)",
                    (user_id,),
                ).fetchone()
                total += int((row or [0])[0] or 0)
                row = db.execute(
                    "select count(distinct cm.channel_id) from channel_member cm "
                    "join channel c on c.id = cm.channel_id "
                    "join message m on m.channel_id = cm.channel_id and m.parent_id is null "
                    "and m.created_at > coalesce(cm.last_read_at, 0) "
                    "and (m.user_id is null or m.user_id != cm.user_id) "
                    "where cm.user_id = ? and c.deleted_at is null and c.archived_at is null "
                    "and coalesce(cm.is_channel_muted, 0) = 0",
                    (user_id,),
                ).fetchone()
                total += int((row or [0])[0] or 0)
    except Exception as exc:
        _log("attention count failed:", exc)
    return total


URGENT_PREFIXES = ("\U0001f6a8", "\u203c", "\u26a0")


def _is_urgent(text):
    """Urgent pushes are the ones whose message starts with a siren/warning mark."""
    return str(text or "").lstrip().startswith(URGENT_PREFIXES)


PUBLIC_ORIGIN = ""


def _push_payload(title, body, url, tag, urgent, badge, origin):
    """One payload shape for both delivery paths.

    iOS 18.4+ reads the Declarative Web Push part (web_push 8030) and shows the
    notification without waking the service worker; `navigate` is the absolute url a
    tap opens. Everywhere else the service worker reads the same values from
    `notification` (with the top-level copies as a fallback for older workers).
    `app_badge` is the user's unread conversation count, so the icon badge is
    corrected by the push itself; it is sent in both the proposed top-level spot
    and the place Safari 18.4-26.1 reads.
    """
    base = str(origin or PUBLIC_ORIGIN).rstrip("/")
    path = url or "/"
    absolute = base + path if path.startswith("/") else path
    note = {
        "title": title,
        "body": body,
        "navigate": absolute,
        "tag": tag,
        "silent": False,
    }
    if urgent:
        note["data"] = {"urgent": True}
    if badge is not None:
        note["app_badge"] = str(int(badge))
    payload = {
        "web_push": 8030,
        "notification": note,
        "title": title,
        "body": body,
        "url": path,
        "tag": tag,
        "urgent": bool(urgent),
    }
    if badge is not None:
        payload["app_badge"] = int(badge)
    return payload


def _clean(text):
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[#>*_`~|]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _presence_from_settings(settings):
    presence = (settings or {}).get("push_presence")
    return presence if isinstance(presence, dict) else {}


def _device_is_foreground(sub, presence, grace_seconds):
    """True only when THIS device reported the app visible within the grace window.

    Presence is recorded per device, so an open desktop tab never mutes a phone.
    """
    if not grace_seconds:
        return False
    device_id = sub.get("device_id")
    if not device_id or not isinstance(presence, dict):
        return False
    if presence.get("device_id") != device_id:
        return False
    try:
        age_ms = int(time.time() * 1000) - int(presence.get("ts") or 0)
    except Exception:
        return False
    return age_ms <= grace_seconds * 1000


def _subs_from_settings(settings):
    """Subscriptions for a user, one per device.

    A browser that saved itself twice (same device_id, new endpoint) keeps only its
    newest entry, so the same device is never pushed twice for one message.
    """
    subs = (settings or {}).get("push_subscriptions") or []
    if isinstance(subs, dict):
        subs = [subs]
    items = [s for s in subs if isinstance(s, dict) and s.get("endpoint")]
    items.sort(key=lambda s: int(s.get("ts") or 0), reverse=True)
    out = []
    seen = set()
    seen_devices = set()
    for sub in items:
        keys = sub.get("keys") or {}
        endpoint = sub.get("endpoint")
        device = sub.get("device_id")
        if endpoint in seen or (device and device in seen_devices):
            continue
        if isinstance(keys, dict) and keys.get("p256dh") and keys.get("auth"):
            seen.add(endpoint)
            if device:
                seen_devices.add(device)
            out.append({"endpoint": endpoint, "keys": keys, "device_id": device})
    return out


def _channel_targets(channel_id):
    """user_id -> [subscriptions] for active members of a channel."""
    targets = {}
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
        cur = con.cursor()
        rows = cur.execute(
            "SELECT user_id, is_active FROM channel_member WHERE channel_id = ?",
            (channel_id,),
        ).fetchall()
        con.close()
    except Exception as exc:
        _log("channel member lookup failed:", exc)
        return targets
    member_ids = [r[0] for r in rows if r[1] in (1, True, "1")]
    if not member_ids:
        return targets
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
        cur = con.cursor()
        for uid in member_ids:
            row = cur.execute("SELECT settings FROM user WHERE id = ?", (uid,)).fetchone()
            if not row:
                continue
            try:
                settings = json.loads(row[0] or "{}")
            except Exception:
                settings = {}
            subs = _subs_from_settings(settings)
            if subs:
                targets[uid] = {"subs": subs, "presence": _presence_from_settings(settings)}
        con.close()
    except Exception as exc:
        _log("channel subscription lookup failed:", exc)
    return targets


def _drop_subscription(user_id, endpoint):
    try:
        con = sqlite3.connect(DB_PATH, timeout=10)
        cur = con.cursor()
        row = cur.execute("SELECT settings FROM user WHERE id = ?", (user_id,)).fetchone()
        if not row:
            con.close()
            return
        settings = json.loads(row[0] or "{}")
        subs = settings.get("push_subscriptions") or []
        if isinstance(subs, dict):
            subs = [subs]
        kept = [s for s in subs if not (isinstance(s, dict) and s.get("endpoint") == endpoint)]
        if len(kept) != len(subs):
            settings["push_subscriptions"] = kept
            cur.execute(
                "UPDATE user SET settings = ?, updated_at = ? WHERE id = ?",
                (json.dumps(settings), int(time.time()), user_id),
            )
            con.commit()
        con.close()
    except Exception as exc:
        _log("drop subscription failed:", exc)


def _send_one(sub, payload, vapid, ttl=900, urgent=False):
    from pywebpush import WebPushException, webpush

    headers = {"Urgency": "high"} if urgent else None
    try:
        resp = webpush(
            subscription_info={"endpoint": sub["endpoint"], "keys": sub["keys"]},
            data=json.dumps(payload),
            vapid_private_key=vapid.get("private_key_path") or vapid["private_pem"],
            vapid_claims={"sub": vapid["subject"]},
            ttl=ttl,
            headers=headers,
            timeout=15,
        )
        status = getattr(resp, "status_code", 201)
        return "ok" if status in (200, 201, 202) else "status:%s" % status
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (404, 410):
            return "gone"
        _log("push failed:", status, str(exc)[:200])
        return "error:%s" % status
    except Exception as exc:
        _log("push error:", str(exc)[:200])
        return "error"


async def _load_valves():
    try:
        from open_webui.models.functions import Functions

        data = await Functions.get_function_valves_by_id("owui_web_push")
        return Filter.Valves(**(data or {}))
    except Exception as exc:
        _log("valve load failed:", exc)
        return Filter().Valves()


def _sender_info(user_id):
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
        row = con.execute("SELECT name, email FROM user WHERE id = ?", (user_id,)).fetchone()
        con.close()
        if not row:
            return "", ""
        return (row[0] or (row[1] or "").split("@")[0] or "Someone"), (row[1] or "").lower()
    except Exception:
        return "", ""


def _muted_members(channel_id):
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
        rows = con.execute(
            "SELECT user_id FROM channel_member WHERE channel_id = ? AND is_channel_muted = 1",
            (channel_id,),
        ).fetchall()
        con.close()
        return {r[0] for r in rows}
    except Exception:
        return set()


MENTION_RE = re.compile(r"<@([A-Z]):([^|>]+)(?:\|[^>]+)?>")


def _mentioned_user_ids(content):
    """User ids mentioned in channel content, same syntax Open WebUI parses.

    Mentions are stored as <@U:<user_id>> or <@U:<user_id>|Name>; only user
    mentions (U) count here, model mentions (<@M:...>) are ignored.
    """
    ids = {
        m[1].strip().lower()
        for m in MENTION_RE.findall(str(content or ""))
        if m[0] == "U"
    }
    ids.discard("")
    return ids


def _skip_channel_ids(names_or_ids):
    """Resolve the skip_channel_names valve to channel ids.

    Entries are channel names (case does not matter) or channel ids, comma separated.
    Names are looked up in the database on every call, so renaming a channel changes
    what is skipped. A name that matches nothing is ignored.
    """
    tokens = [t.strip() for t in str(names_or_ids or "").split(",") if t.strip()]
    if not tokens:
        return set()
    wanted = {t.lower() for t in tokens}
    ids = {t for t in tokens if len(t) == 36 and t.count("-") == 4}
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
        for cid, name in con.execute("SELECT id, name FROM channel"):
            if (name or "").strip().lower() in wanted:
                ids.add(cid)
        con.close()
    except Exception as exc:
        _log("skip channel lookup failed:", exc)
    return ids


def _skip_user_ids(names_or_ids):
    """Resolve a skip_users valve (skip_to_users, skip_from_users) to user ids.

    Entries are user names, emails or user ids, comma separated. Names and emails
    are looked up in the database on every call (case does not matter), so
    renaming a user changes what is skipped. An entry that matches no user is
    ignored.
    """
    tokens = [t.strip() for t in str(names_or_ids or "").split(",") if t.strip()]
    if not tokens:
        return set()
    wanted = {t.lower() for t in tokens}
    ids = {t for t in tokens if len(t) == 36 and t.count("-") == 4}
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB_PATH, uri=True)
        for uid, name, email in con.execute("SELECT id, name, email FROM user"):
            if (
                (name or "").strip().lower() in wanted
                or (email or "").strip().lower() in wanted
            ):
                ids.add(uid)
        con.close()
    except Exception as exc:
        _log("skip user lookup failed:", exc)
    return ids


async def _channel_human_push(channel_id, sender_id, content, data):
    """Push a human's channel message to the other active members' devices."""
    try:
        valves = await _load_valves()
        if not valves.enabled or not valves.notify_channel_members:
            return
        if str(channel_id) in _skip_channel_ids(
            getattr(valves, "skip_channel_names", "")
        ):
            return
        from_ids = _skip_user_ids(getattr(valves, "skip_from_users", ""))
        sender_name = _sender_info(sender_id)[0]
        if sender_id in from_ids:
            return  # a bot account's own channel post; its model reply pushes on its own
        targets = _channel_targets(channel_id)
        targets.pop(sender_id, None)
        for skipped_id in _skip_user_ids(getattr(valves, "skip_to_users", "")):
            targets.pop(skipped_id, None)
        allow_mentions = bool(getattr(valves, "muted_channel_mentions", True))
        mentioned = _mentioned_user_ids(content) if allow_mentions else set()
        for muted_id in _muted_members(channel_id):
            if str(muted_id).lower() not in mentioned:
                targets.pop(muted_id, None)
        if not targets:
            return
        text = _clean(content)[: int(valves.body_chars)]
        urgent = _is_urgent(content)
        ch_title = data.get("title") or "Channel"
        ch_body = ("%s: %s" % (sender_name, text)) if sender_name else text
        ch_url = "/channels/%s" % channel_id
        ch_tag = "channel-%s%s" % (channel_id, ("-u%d" % int(time.time())) if urgent else "")
        origin = getattr(valves, "public_origin", "")
        vapid = _load_vapid()
        grace = int(valves.presence_grace_seconds)
        for uid, info in targets.items():
            badge = await asyncio.to_thread(_attention_count, uid, valves.badge_mode)
            payload = _push_payload(ch_title, ch_body, ch_url, ch_tag, urgent, badge, origin)
            for sub in info.get("subs") or []:
                if _device_is_foreground(sub, info.get("presence") or {}, grace):
                    if valves.debug:
                        _log("skip channel push (foreground):", uid)
                    continue
                result = await asyncio.to_thread(
                    _send_one,
                    sub,
                    payload,
                    vapid,
                    3600 if urgent else 900,
                    urgent,
                )
                if valves.debug:
                    _log("channel push", uid, result)
                if result == "gone":
                    _drop_subscription(uid, sub.get("endpoint"))
    except Exception as exc:
        _log("channel push failed:", exc)


def _install_channel_hook():
    """Wrap channels.send_notification so human channel posts also push.

    Open WebUI's own channel webhook event is gated behind ui.enable_user_webhooks
    (off by default), so we hook the notification entry point in-process instead.
    The wrapper looks the implementation up on each call, so reloading this module
    after an edit takes effect without a restart.
    """
    try:
        import types

        hooks = sys.modules.get("owui_push_hooks")
        if hooks is None:
            hooks = types.ModuleType("owui_push_hooks")
            hooks.dispatch_channel = None
            sys.modules["owui_push_hooks"] = hooks
        hooks.dispatch_channel = _channel_human_push

        from open_webui.routers import channels as channels_router

        current = channels_router.send_notification
        if getattr(current, "_owui_push_wrapped", False):
            return
        original = current

        async def wrapped(request, channel, message, active_user_ids=None, db=None):
            try:
                hooks_mod = sys.modules.get("owui_push_hooks")
                fn = getattr(hooks_mod, "dispatch_channel", None)
                if fn:
                    asyncio.create_task(
                        fn(
                            channel.id,
                            message.user_id,
                            message.content,
                            {"title": getattr(channel, "name", None) or "Channel"},
                        )
                    )
            except Exception as exc:
                _log("channel hook error:", exc)
            return await original(request, channel, message, active_user_ids, db)

        wrapped._owui_push_wrapped = True
        channels_router.send_notification = wrapped
        _log("channel notification hook installed")
    except Exception as exc:
        _log("channel hook install failed:", exc)


_install_channel_hook()


def _hooks_module():
    import types

    hooks = sys.modules.get("owui_push_hooks")
    if hooks is None:
        hooks = types.ModuleType("owui_push_hooks")
        hooks.dispatch_channel = None
        sys.modules["owui_push_hooks"] = hooks
    return hooks


def _install_routes():
    """Serve the worker (and the diagnostics sink) from the app itself.

    Image updates wipe patched files such as main.py, but this module lives in the
    database, so it re-installs the routes on the first request after any restart.
    """
    try:
        from starlette.responses import Response
        from starlette.routing import Mount, Route
        from open_webui.main import app

        async def serve_push_worker(request):
            path = os.path.join(PUSH_DIR, SW_NAME)
            if not os.path.isfile(path):
                return Response("Not found", status_code=404)
            with open(path, "rb") as fh:
                blob = fh.read()
            return Response(
                blob,
                media_type="application/javascript",
                headers={
                    "Service-Worker-Allowed": "/",
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                },
            )

        async def serve_index(request):
            if not os.path.isfile(INDEX_HTML):
                return Response("Not found", status_code=404)
            with open(INDEX_HTML, "rb") as fh:
                blob = fh.read()
            return Response(
                blob,
                media_type="text/html; charset=utf-8",
                headers={"Cache-Control": "no-cache, must-revalidate"},
            )

        async def sw_report(request):
            try:
                raw = await request.body()
                line = "%s %s\n" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                    raw.decode("utf-8", "replace").replace("\n", " ")[:2000],
                )
                with open(os.path.join(PUSH_DIR, "report.log"), "a", encoding="utf-8") as fh:
                    fh.write(line)
            except Exception:
                pass
            return Response("ok", media_type="text/plain")

        from fastapi import APIRouter, Depends
        from open_webui.utils.auth import get_current_user

        badge_router = APIRouter()

        @badge_router.get("/push-badge")
        async def push_badge(user=Depends(get_current_user)):
            valves = await _load_valves()
            count = await asyncio.to_thread(
                _attention_count, getattr(user, "id", None), valves.badge_mode
            )
            return {"count": count}

        wanted = list(badge_router.routes) + [
            Route("/", serve_index, methods=["GET", "HEAD"]),
            Route("/push-sw.js", serve_push_worker, methods=["GET", "HEAD"]),
            Route("/push-sw-report", sw_report, methods=["POST"]),
        ]
        routes = app.router.routes
        for route in list(routes):
            if getattr(route, "path", None) in {r.path for r in wanted}:
                routes.remove(route)
        spa = None
        for idx, route in enumerate(routes):
            if isinstance(route, Mount) and getattr(route, "path", None) in ("", "/"):
                spa = idx
                break
        if spa is None:
            routes.extend(wanted)
        else:
            routes[spa:spa] = wanted
        _log("installed routes", [r.path for r in wanted], "at index", spa)
    except Exception as exc:
        _log("route install failed:", exc)


_install_routes()
heal_build()


class Filter:
    class Valves(BaseModel):
        enabled: bool = Field(default=True, description="Send web push notifications")
        body_chars: int = Field(default=170, description="Max characters of reply text in the notification")
        presence_grace_seconds: int = Field(
            default=120,
            description="Skip a device that reported the app visible this recently (per device, so a desktop tab never mutes a phone)",
        )
        notify_channel_members: bool = Field(
            default=True,
            description="Notify other channel members when a model reply is posted in a channel",
        )
        muted_channel_mentions: bool = Field(
            default=True,
            description="In a muted channel a direct @mention still pushes (Open WebUI's own rule); false makes a mute stop every push from that channel",
        )
        skip_to_users: str = Field(
            default="",
            description="Comma separated user names, emails or ids that never receive pushes; names and emails are matched case-insensitively",
        )
        skip_from_users: str = Field(
            default="",
            description="Comma separated user names, emails or ids whose channel messages do not push, e.g. bots or apps posting in channels; their model replies still push when the app passes metadata.variables.channel_id",
        )
        skip_channel_names: str = Field(
            default="",
            description="Comma separated channel names (or ids) that never push; names are matched case-insensitively",
        )
        badge_mode: str = Field(
            default="conversations",
            description="What the app badge counts: 'conversations' = one per unread chat or channel; 'messages' = every unread message",
        )
        debug: bool = Field(default=False, description="Log push decisions")
        public_origin: str = Field(
            default=PUBLIC_ORIGIN,
            description="Origin of this Open WebUI; tap targets in push payloads are made absolute with it",
        )

    def __init__(self):
        self.valves = self.Valves()

    async def outlet(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __metadata__: Optional[dict] = None,
        **kwargs,
    ) -> dict:
        try:
            if self.valves.enabled:
                await self._notify(body or {}, __user__ or {}, __metadata__ or {})
        except Exception as exc:
            _log("outlet failed:", exc)
        return body

    async def _notify(self, body, user, meta):
        heal_build()

        if meta.get("subagent") or meta.get("automation_id"):
            return

        messages = body.get("messages") or []
        if not messages:
            return
        last = messages[-1] or {}
        raw = (last.get("content") or "").strip()
        if not raw:
            return

        text = _clean(raw)[: int(self.valves.body_chars)]
        urgent = _is_urgent(raw)
        chat_id = body.get("chat_id") or meta.get("chat_id") or ""
        variables = meta.get("variables") or {}
        channel_id = None
        if isinstance(variables, dict):
            channel_id = variables.get("channel_id") or variables.get("channelId")
        if channel_id and str(channel_id) in _skip_channel_ids(
            self.valves.skip_channel_names
        ):
            return

        model = meta.get("model")
        if isinstance(model, dict):
            model_name = model.get("name") or model.get("id") or ""
        else:
            model_name = str(model or "")

        skip_to_ids = _skip_user_ids(getattr(self.valves, "skip_to_users", ""))

        targets = {}
        if channel_id and self.valves.notify_channel_members:
            targets = _channel_targets(channel_id)
            # Never push the service account that produced the channel reply.
            targets.pop(user.get("id"), None)
            for skipped_id in skip_to_ids:
                targets.pop(skipped_id, None)
            # Muted members only get pushed when the reply mentions them.
            mentioned = (
                _mentioned_user_ids(raw)
                if bool(getattr(self.valves, "muted_channel_mentions", True))
                else set()
            )
            for muted_id in _muted_members(channel_id):
                if str(muted_id).lower() not in mentioned:
                    targets.pop(muted_id, None)
            url = "/channels/%s" % channel_id
            title = model_name or "Channel"
        else:
            uid = user.get("id")
            if not uid or uid in skip_to_ids:
                return
            subs = _subs_from_settings(user.get("settings"))
            if not subs:
                return
            targets = {uid: {"subs": subs, "presence": _presence_from_settings(user.get("settings"))}}
            url = "/c/%s" % chat_id if chat_id else "/"
            title = model_name or "Open WebUI"

        if not targets:
            return

        notify_title = title
        notify_tag = (channel_id or chat_id or "owui") + (
            ("-u%d" % int(time.time())) if urgent else ""
        )
        origin = getattr(self.valves, "public_origin", "")
        vapid = _load_vapid()
        grace = int(self.valves.presence_grace_seconds)
        now_ms = int(time.time() * 1000)
        for uid, info in targets.items():
            subs = info.get("subs") or []
            presence = info.get("presence") or {}
            badge = await asyncio.to_thread(
                _attention_count, uid, self.valves.badge_mode
            )
            payload = _push_payload(
                notify_title, text, url, notify_tag, urgent, badge, origin
            )
            for sub in subs:
                if _device_is_foreground(sub, presence, grace):
                    if self.valves.debug:
                        _log("skip (foreground):", uid, sub.get("device_id"))
                    continue
                result = await asyncio.to_thread(
                    _send_one, sub, payload, vapid, 3600 if urgent else 900, urgent
                )
                if self.valves.debug:
                    _log(
                        "sent",
                        uid,
                        result,
                        "presence_age_ms",
                        now_ms - int(presence.get("ts") or 0),
                    )
                if result == "gone":
                    _drop_subscription(uid, sub.get("endpoint"))

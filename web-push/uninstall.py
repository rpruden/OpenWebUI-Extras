#!/usr/bin/env python3
"""Remove Open WebUI Web Push from an Open WebUI container.

Run as root inside the open-webui container, from the folder that holds
uninstall.py:

    python3 uninstall.py
    python3 uninstall.py --purge-settings

What it does
  1. Deletes the owui_web_push row from <data-dir>/webui.db
  2. Deletes <data-dir>/push/ (the VAPID keys go with it; --keep-keys keeps them)
  3. Deletes <data-dir>/pylibs/ (--keep-pylibs keeps it)
  4. Removes the push-client.js <script> tag from /app/build/index.html and the
     static copies of push-client.js / push-sw.js
  5. With --purge-settings: also removes push_subscriptions and push_presence
     from every user's settings

The filter's routes and the channel hook stay in the running Open WebUI process
until it restarts: restart the open-webui container after uninstalling.
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import time

FUNCTION_ID = "owui_web_push"
CLIENT_NAME = "push-client.js"
SW_NAME = "push-sw.js"
SETTING_KEYS = ("push_subscriptions", "push_presence")


def log(*msg):
    print("[uninstall]", *msg, flush=True)


def remove_row(db_path):
    con = sqlite3.connect(db_path, timeout=15)
    cols = {row[1] for row in con.execute("pragma table_info(function)")}
    if "id" not in cols:
        con.close()
        log("no function table in", db_path)
        return
    row = con.execute("select 1 from function where id = ?", (FUNCTION_ID,)).fetchone()
    if row:
        con.execute("delete from function where id = ?", (FUNCTION_ID,))
        con.commit()
        log("deleted function row", FUNCTION_ID)
    else:
        log("no function row", FUNCTION_ID, "to delete")
    con.close()


def purge_settings(db_path):
    con = sqlite3.connect(db_path, timeout=15)
    cols = {row[1] for row in con.execute("pragma table_info(user)")}
    if "settings" not in cols:
        con.close()
        log("user table has no settings column; nothing to purge")
        return
    changed = 0
    now = int(time.time())
    for uid, raw in con.execute("select id, settings from user").fetchall():
        if not raw:
            continue
        try:
            settings = json.loads(raw) or {}
        except Exception:
            continue
        if not isinstance(settings, dict):
            continue
        hit = False
        for key in SETTING_KEYS:
            if key in settings:
                settings.pop(key, None)
                hit = True
        if hit:
            sets = ["settings = ?"]
            params = [json.dumps(settings)]
            if "updated_at" in cols:
                sets.append("updated_at = ?")
                params.append(now)
            params.append(uid)
            con.execute(
                "update user set %s where id = ?" % ", ".join(sets), params
            )
            changed += 1
    con.commit()
    con.close()
    log("removed push settings from %d user(s)" % changed)


def strip_index(index_html):
    if not os.path.isfile(index_html):
        return
    with open(index_html, "r", encoding="utf-8") as fh:
        html = fh.read()
    patched = re.sub(
        r'[ \t]*<script src="/static/push-client\.js[^"]*"[^>]*></script>[ \t]*\r?\n?',
        "",
        html,
    )
    if patched != html:
        with open(index_html, "w", encoding="utf-8") as fh:
            fh.write(patched)
        log("removed the push-client script tag from", index_html)
    else:
        log("no push-client script tag in", index_html)


def remove_static(static_dirs):
    for static_dir in static_dirs:
        for name in (CLIENT_NAME, SW_NAME):
            path = os.path.join(static_dir, name)
            if os.path.isfile(path):
                os.remove(path)
                log("removed", path)


def remove_dir(path, keep, what):
    if not os.path.isdir(path):
        log(what, "not present:", path)
        return
    if keep:
        log("keeping", path)
        return
    shutil.rmtree(path)
    log("removed", path)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("OWUI_DATA_DIR", "/app/backend/data"),
        help="Open WebUI data directory (default: /app/backend/data)",
    )
    parser.add_argument(
        "--build-dir",
        default="/app/build",
        help="Open WebUI frontend build directory (default: /app/build)",
    )
    parser.add_argument(
        "--backend-static",
        default="/app/backend/open_webui/static",
        help="Open WebUI backend static directory",
    )
    parser.add_argument(
        "--keep-keys", action="store_true",
        help="keep <data-dir>/push (VAPID keys, subscriptions stay valid)",
    )
    parser.add_argument(
        "--keep-pylibs", action="store_true",
        help="keep <data-dir>/pylibs",
    )
    parser.add_argument(
        "--purge-settings", action="store_true",
        help="also remove push_subscriptions and push_presence from every user's settings",
    )
    args = parser.parse_args()

    data_dir = os.path.abspath(args.data_dir)
    db_path = os.path.join(data_dir, "webui.db")
    if not os.path.isfile(db_path):
        raise SystemExit("no webui.db under %s (run inside the open-webui container)" % data_dir)

    remove_row(db_path)
    if args.purge_settings:
        purge_settings(db_path)
    remove_static([args.backend_static, os.path.join(args.build_dir, "static")])
    strip_index(os.path.join(args.build_dir, "index.html"))
    remove_dir(os.path.join(data_dir, "push"), args.keep_keys, "push dir")
    remove_dir(os.path.join(data_dir, "pylibs"), args.keep_pylibs, "pylibs dir")

    print()
    log("done.")
    log("restart the open-webui container so the routes and channel hook go away")
    log("(without --keep-keys, devices have to opt in again after a re-install)")


if __name__ == "__main__":
    main()

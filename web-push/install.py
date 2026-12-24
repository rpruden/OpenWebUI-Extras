#!/usr/bin/env python3
"""Install the Open WebUI Web Push filter into an Open WebUI container.

Run as root inside the open-webui container, from the folder that holds this
file (filter.py, push-client.js, push-sw.js, config.toml next to it):

    python3 install.py
    python3 install.py --origin https://chat.example.com --subject mailto:you@example.com

What it does
  1. Copies filter.py, push-sw.js and push-client.js to <data-dir>/push/
  2. Installs pywebpush (and its dependencies) into <data-dir>/pylibs/ if the
     Open WebUI image does not already ship it
  3. Generates a VAPID key pair on first run (vapid.json + vapid_private.pem)
  4. Writes the VAPID public key and the [pill] block of config.toml into
     push-client.js, copies it into the served static folders and bumps the
     ?v= hash in /app/build/index.html
  5. Inserts or updates the `owui_web_push` global filter row in webui.db

Re-running is safe: existing VAPID keys and valves are kept. The [valves] block
of config.toml is written on the first install; after that the valves stored in
Open WebUI win until you pass --reset-valves.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import tomllib
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
FUNCTION_ID = "owui_web_push"
FUNCTION_NAME = "Open WebUI Web Push"
FUNCTION_DESC = "Sends web push notifications when a reply finishes."
PLACEHOLDER = "__VAPID_PUBLIC_KEY__"
PILL_RE = re.compile(r"var PILL_CFG = \{[^\n]*\};")
SCRIPT_RE = re.compile(r'<script src="/static/push-client\.js[^"]*"[^>]*></script>')

DEFAULT_VALVES = {
    "enabled": True,
    "body_chars": 170,
    "presence_grace_seconds": 120,
    "notify_channel_members": True,
    "muted_channel_mentions": True,
    "skip_to_users": "",
    "skip_from_users": "",
    "skip_channel_names": "",
    "debug": False,
    "public_origin": "",
    "badge_mode": "conversations",
}
DEFAULT_PILL = {
    "right_px": 14,
    "bottom_px": 90,
    "background": "rgba(0,30,85,0.78)",
    "color": "#eaf3ff",
    "border": "rgba(255,255,255,0.18)",
}


def log(*msg):
    print("[install]", *msg, flush=True)


def load_config(path):
    """Read config.toml into (valves, pill), falling back to the defaults."""
    data = {}
    if path:
        if not os.path.isfile(path):
            raise SystemExit("config file not found: %s" % path)
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        log("read", path)
    valves = dict(DEFAULT_VALVES)
    pill = dict(DEFAULT_PILL)
    for section, target, defaults in (
        ("valves", valves, DEFAULT_VALVES),
        ("pill", pill, DEFAULT_PILL),
    ):
        for key, value in (data.get(section) or {}).items():
            if key in defaults:
                target[key] = value
            else:
                log("warning: unknown key [%s] %s ignored" % (section, key))
    if valves["badge_mode"] not in ("conversations", "messages"):
        raise SystemExit(
            "badge_mode must be 'conversations' or 'messages', got %r" % valves["badge_mode"]
        )
    return valves, pill


def _can_import(pylibs):
    probe = "import sys; sys.path.insert(0, %r); import pywebpush" % pylibs
    return subprocess.run(
        [sys.executable, "-c", probe], stderr=subprocess.DEVNULL
    ).returncode == 0


def install_pylibs(pylibs, skip):
    """Make `import pywebpush` work from <data-dir>/pylibs."""
    if _can_import(pylibs):
        log("pywebpush already importable from", pylibs)
        return True
    if skip:
        log("pywebpush missing in %s and --skip-pip was given" % pylibs)
        return False
    os.makedirs(pylibs, exist_ok=True)
    log("installing pywebpush into", pylibs)
    # --no-deps: the Open WebUI image already ships cryptography, requests and
    # aiohttp. Installing a second copy into pylibs would shadow the image's
    # own versions on sys.path.
    cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--upgrade",
           "--no-deps", "--target", pylibs, "pywebpush", "py-vapid", "http-ece"]
    if subprocess.run(cmd).returncode == 0 and _can_import(pylibs):
        return True
    log("trying a full install with dependencies")
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--quiet", "--upgrade",
         "--target", pylibs, "pywebpush"]
    )
    if proc.returncode != 0 or not _can_import(pylibs):
        log("pip install failed; install pywebpush manually with: "
            "python3 -m pip install --target %s pywebpush" % pylibs)
        return False
    return True


def admin_email(db_path):
    try:
        con = sqlite3.connect(db_path, timeout=10)
        row = con.execute(
            "select email from user where role = 'admin' order by created_at limit 1"
        ).fetchone()
        con.close()
        return (row[0] if row and row[0] else "").lower()
    except Exception:
        return ""


def ensure_vapid(push_dir, subject):
    """Return the VAPID dict, generating a key pair on first run."""
    path = os.path.join(push_dir, "vapid.json")
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            vapid = json.load(fh)
        if not vapid.get("public_key"):
            raise SystemExit("existing vapid.json has no public_key")
        log("keeping existing VAPID keys; devices stay subscribed")
        return vapid

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    raw_pub = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    public_key = base64.urlsafe_b64encode(raw_pub).rstrip(b"=").decode()

    pem_path = os.path.join(push_dir, "vapid_private.pem")
    fd = os.open(pem_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(pem)

    vapid = {
        "public_key": public_key,
        "private_pem": pem,
        "subject": subject,
        "created_at": int(time.time()),
        "private_key_path": pem_path,
    }
    jfd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(jfd, "w", encoding="utf-8") as fh:
        json.dump(vapid, fh, indent=1)
    log("generated VAPID key pair at", push_dir)
    log("BACK THIS UP: losing vapid.json / vapid_private.pem unsubscribes every device")
    return vapid


def copy_assets(push_dir, public_key, pill):
    os.makedirs(push_dir, exist_ok=True)
    for name in ("filter.py", "push-sw.js", "push-client.js"):
        src = os.path.join(HERE, name)
        if not os.path.isfile(src):
            raise SystemExit("missing file next to install.py: %s" % src)
        dest = os.path.join(push_dir, name)
        if name == "push-client.js":
            with open(src, "r", encoding="utf-8") as fh:
                text = fh.read()
            text = text.replace(PLACEHOLDER, public_key)
            text, count = PILL_RE.subn(
                lambda m: "var PILL_CFG = %s;" % json.dumps(pill, sort_keys=True),
                text,
                count=1,
            )
            if count != 1:
                log("warning: no PILL_CFG line found in push-client.js; [pill] not applied")
            with open(dest, "w", encoding="utf-8") as fh:
                fh.write(text)
        else:
            with open(src, "rb") as fh:
                blob = fh.read()
            with open(dest, "wb") as fh:
                fh.write(blob)
        os.chmod(dest, 0o644)
        log("wrote", dest)


def heal_static(push_dir, build_dir, backend_static):
    """Copy the assets into the static folders and patch index.html right now.

    Open WebUI only re-imports the filter module when its content string changes,
    so after a [pill]-only re-install the filter's own heal_build() never runs
    again and the browser would keep the old script. Doing the same work here
    makes the change visible on the next page load, no restart needed.
    """
    for static_dir in (backend_static, os.path.join(build_dir, "static")):
        if not os.path.isdir(static_dir):
            continue
        for name in ("push-sw.js", "push-client.js"):
            src = os.path.join(push_dir, name)
            dest = os.path.join(static_dir, name)
            try:
                with open(src, "rb") as fh:
                    blob = fh.read()
            except Exception:
                continue
            try:
                with open(dest, "rb") as cur:
                    same = cur.read() == blob
            except Exception:
                same = False
            if not same:
                with open(dest, "wb") as fh:
                    fh.write(blob)
                os.chmod(dest, 0o644)
                log("refreshed", dest)

    index_html = os.path.join(build_dir, "index.html")
    if not os.path.isfile(index_html):
        return
    try:
        with open(os.path.join(push_dir, "push-client.js"), "rb") as fh:
            version = hashlib.md5(fh.read()).hexdigest()[:8]
    except Exception:
        version = ""
    tag = '<script src="/static/push-client.js%s" defer></script>' % (
        ("?v=" + version) if version else ""
    )
    with open(index_html, "r", encoding="utf-8") as fh:
        html = fh.read()
    patched = SCRIPT_RE.sub(tag, html)
    if tag not in patched and "push-client.js" not in patched and "</head>" in patched:
        patched = patched.replace("</head>", "\t" + tag + "\n\t</head>", 1)
    if patched != html:
        with open(index_html, "w", encoding="utf-8") as fh:
            fh.write(patched)
        log("patched", index_html, version)


def upsert_function(db_path, push_dir, config_valves, origin, reset_valves):
    src_path = os.path.join(push_dir, "filter.py")
    with open(src_path, "r", encoding="utf-8") as fh:
        content = fh.read()
    con = sqlite3.connect(db_path, timeout=15)
    cols = {row[1] for row in con.execute("pragma table_info(function)")}
    if not {"id", "user_id", "content", "is_active", "is_global"} <= cols:
        raise SystemExit("unexpected function table schema in %s" % db_path)
    row = con.execute(
        "select id, valves from function where id = ?", (FUNCTION_ID,)
    ).fetchone()
    now = int(time.time())

    if row:
        try:
            existing = json.loads(row[1]) if row[1] else {}
        except Exception:
            existing = {}
        if reset_valves or not existing:
            valves = dict(config_valves)
            if reset_valves:
                log("valves reset from the config file")
        else:
            valves = dict(existing)
            log("keeping existing valves (pass --reset-valves to re-apply the config file)")
        if origin:
            valves["public_origin"] = origin
        sets = ["content = ?", "updated_at = ?", "is_active = 1", "is_global = 1"]
        params = [content, now]
        if "valves" in cols:
            sets.append("valves = ?")
            params.append(json.dumps(valves))
        if "version_id" in cols:
            sets.append("version_id = ?")
            params.append(uuid.uuid4().hex)
        params.append(FUNCTION_ID)
        con.execute(
            "update function set %s where id = ?" % ", ".join(sets), params
        )
        log("updated function row", FUNCTION_ID)
    else:
        valves = dict(config_valves)
        if origin:
            valves["public_origin"] = origin
        admin = con.execute(
            "select id from user where role = 'admin' order by created_at limit 1"
        ).fetchone()
        if not admin:
            raise SystemExit("no admin user found in %s" % db_path)
        values = {
            "id": FUNCTION_ID,
            "user_id": admin[0],
            "name": FUNCTION_NAME,
            "type": "filter",
            "content": content,
            "meta": json.dumps({"description": FUNCTION_DESC, "manifest": {}}),
            "created_at": now,
            "updated_at": now,
            "valves": json.dumps(valves),
            "is_active": 1,
            "is_global": 1,
            "version_id": uuid.uuid4().hex,
        }
        values = {k: v for k, v in values.items() if k in cols}
        con.execute(
            "insert into function (%s) values (%s)"
            % (", ".join(values), ", ".join("?" for _ in values)),
            list(values.values()),
        )
        log("inserted function row", FUNCTION_ID, "with the config file valves")
    con.commit()
    con.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("OWUI_DATA_DIR", "/app/backend/data"),
        help="Open WebUI data directory (default: /app/backend/data)",
    )
    parser.add_argument(
        "--config",
        default="",
        help="TOML config file (default: config.toml next to install.py, if present)",
    )
    parser.add_argument(
        "--origin",
        default="",
        help="Public https origin of your Open WebUI, stored in the public_origin valve",
    )
    parser.add_argument(
        "--subject",
        default="",
        help="VAPID contact for first-time key generation (default: mailto:<admin email>)",
    )
    parser.add_argument(
        "--reset-valves",
        action="store_true",
        help="overwrite the valves stored in the function with the values from the config file",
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
        "--skip-pip", action="store_true", help="do not pip install pywebpush"
    )
    args = parser.parse_args()

    data_dir = os.path.abspath(args.data_dir)
    db_path = os.path.join(data_dir, "webui.db")
    if not os.path.isfile(db_path):
        raise SystemExit("no webui.db under %s (run inside the open-webui container)" % data_dir)
    push_dir = os.path.join(data_dir, "push")
    pylibs = os.path.join(data_dir, "pylibs")

    config_path = args.config
    if config_path:
        if not os.path.isfile(config_path):
            raise SystemExit("config file not found: %s" % config_path)
    else:
        candidate = os.path.join(HERE, "config.toml")
        config_path = candidate if os.path.isfile(candidate) else ""
    if not config_path:
        log("no config.toml found; using the built-in defaults")
    config_valves, pill = load_config(config_path)

    os.makedirs(push_dir, exist_ok=True)
    subject = args.subject or ("mailto:%s" % (admin_email(db_path) or "admin@example.com"))
    vapid = ensure_vapid(push_dir, subject)
    copy_assets(push_dir, vapid["public_key"], pill)
    upsert_function(db_path, push_dir, config_valves, args.origin, args.reset_valves)
    heal_static(push_dir, args.build_dir, args.backend_static)
    ok = install_pylibs(pylibs, args.skip_pip)

    print()
    log("done.")
    if not ok:
        log("!! pywebpush is NOT installed yet: pushes will fail until it is")
    log("next: open WebUI -> Settings -> Admin -> Functions -> %s" % FUNCTION_NAME)
    log("      check the valves (they come from config.toml on first install)")
    log("      then open the app and tap the bell to subscribe this device")
    log("      (restart the open-webui container if the filter does not load)")


if __name__ == "__main__":
    main()

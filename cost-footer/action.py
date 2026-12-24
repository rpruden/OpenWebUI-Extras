"""
title: Cost Footer: Refresh Prices
author: local
version: 1.0.0
description: Downloads the public model price list used by the Cost Footer filter and saves it as a static snapshot. Admins only.
"""

import asyncio
import json
import os
import sqlite3
import time
import urllib.request

DB_PATH = "/app/backend/data/webui.db"
FILTER_ID = "owui_cost_footer"

# Must match PRICES_FILE in filter.py (both read COST_FOOTER_PRICES_FILE).
PRICES_FILE = os.environ.get(
    "COST_FOOTER_PRICES_FILE", "/app/backend/data/cost-footer/prices.json"
)

LITELLM_PRICES_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/"
    "model_prices_and_context_window.json"
)

PRICE_FIELDS = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
)


def _price_url():
    """advanced.price_url from the Cost Footer filter valves, else the default."""
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "select valves from function where id = ?", (FILTER_ID,)
            ).fetchone()
        finally:
            conn.close()
        valves = json.loads(row[0]) if row and row[0] else {}
        advanced = valves.get("advanced") if isinstance(valves, dict) else None
        if isinstance(advanced, str) and advanced.strip():
            adv = json.loads(advanced)
            if isinstance(adv, dict) and str(adv.get("price_url") or "").strip():
                return str(adv["price_url"]).strip()
    except Exception:
        pass
    return LITELLM_PRICES_URL


def _download(url):
    req = urllib.request.Request(url, headers={"User-Agent": "owui-cost-footer"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if not isinstance(data, dict):
        raise ValueError("price list is not a JSON object")
    prices = {}
    for key, entry in data.items():
        if not isinstance(entry, dict):
            continue
        trimmed = {f: entry[f] for f in PRICE_FIELDS if entry.get(f) is not None}
        if "input_cost_per_token" not in trimmed and "output_cost_per_token" not in trimmed:
            continue
        prices[str(key)] = trimmed
    return prices


def _write_snapshot(path, url, prices):
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"fetched_at": int(time.time()), "url": url, "prices": prices}, fh)
    os.replace(tmp, path)


class Action:
    async def action(self, body: dict = None, __user__: dict = None, __event_emitter__=None):
        async def toast(kind, message):
            if __event_emitter__:
                await __event_emitter__(
                    {"type": "notification", "data": {"type": kind, "content": message}}
                )

        if (__user__ or {}).get("role") != "admin":
            await toast("error", "Only an admin can refresh the Cost Footer price list.")
            return None
        url = _price_url()
        try:
            prices = await asyncio.to_thread(_download, url)
            await asyncio.to_thread(_write_snapshot, PRICES_FILE, url, prices)
        except Exception as e:
            print("[cost-footer] price refresh failed:", e)
            await toast("error", f"Cost Footer price refresh failed: {e}")
            return None
        await toast("success", f"Cost Footer prices refreshed: {len(prices)} models.")
        return None

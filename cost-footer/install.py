#!/usr/bin/env python3
"""Install the Open WebUI Cost Footer filter into an Open WebUI container.

Run as root inside the open-webui container, from the folder that holds this
file (filter.py, action.py and config.toml next to it):

    python3 install.py
    python3 install.py --config config.local.toml --reset-valves --refresh-prices

What it does
  1. Reads the [valves] block of the config file (default: config.toml next to
     this script, if present) and checks the values; [valves.advanced] is a
     TOML table and is stored as JSON in the advanced valve
  2. Inserts or updates the `owui_cost_footer` global filter row in webui.db
     with filter.py as its content, and the `owui_cost_footer_refresh` action
     row with action.py (the "Refresh Cost Prices" button)
  3. With --refresh-prices, downloads the public price list and saves the
     static snapshot the filter reads (<data-dir>/cost-footer/prices.json)

Re-running is safe: the valves stored in Open WebUI are kept, and only the
code is refreshed. Pass --reset-valves to replace the valves with the config
file; only values that differ from the built-in defaults are written, so
everything else shows "Default" in the Open WebUI editor.
"""

import argparse
import json
import os
import re
import sqlite3
import time
import tomllib
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
FUNCTION_ID = "owui_cost_footer"
FUNCTION_NAME = "Cost Footer"
FUNCTION_DESC = "Appends the cost of the reply and the running chat total to answers from priced models."
ACTION_ID = "owui_cost_footer_refresh"
ACTION_NAME = "Cost Footer: Refresh Prices"
ACTION_DESC = "Downloads the public model price list used by the Cost Footer filter and saves it as a static snapshot."

DEFAULT_TEMPLATE = "[{localModelName}{rateLabel} · {replyCost} this reply · {convCost} chat]"

# Must match the Valves defaults in filter.py.
DEFAULT_VALVES = {
    "enabled": True,
    "template": DEFAULT_TEMPLATE,
    "currency": "USD",
    "models": ["*"],
    "advanced": "",
}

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

WINDOW_RE = re.compile(r"^\s*\d{1,2}\s*[-,]\s*\d{1,2}\s*$")
CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")
ADVANCED_KEYS = (
    "price_table",
    "model_source",
    "off_peak",
    "currency_rate",
    "currency_symbol",
    "price_url",
    "debug",
)
OFF_PEAK_KEYS = ("source", "models", "windows", "weekends", "multiplier")


def log(*msg):
    print("[install]", *msg, flush=True)


def _adv_error(msg):
    raise SystemExit("advanced: %s" % msg)


def _check_price_entry(where, value):
    if isinstance(value, bool):
        raise SystemExit("%s: price must be a number, list or object" % where)
    if isinstance(value, (int, float)):
        if value < 0:
            raise SystemExit("%s: price must not be negative" % where)
        return
    if isinstance(value, dict):
        for key in ("input", "output", "cached", "cache_write", "cached_input", "cache_creation"):
            val = value.get(key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0):
                raise SystemExit("%s: price.%s must be a number >= 0" % (where, key))
        return
    if isinstance(value, (list, tuple)):
        if not (1 <= len(value) <= 4):
            raise SystemExit("%s: price list must be [input], [input, output] or [input, cached, cache_write, output]" % where)
        for item in value:
            if item is not None and (isinstance(item, bool) or not isinstance(item, (int, float)) or item < 0):
                raise SystemExit("%s: price list values must be numbers >= 0 or null" % where)
        return
    raise SystemExit("%s: price must be a number, list or object" % where)


def _check_advanced(adv):
    if not isinstance(adv, dict):
        raise SystemExit("advanced must be a JSON object")
    for key in adv:
        if key not in ADVANCED_KEYS:
            _adv_error("unknown key %r (allowed: %s)" % (key, ", ".join(ADVANCED_KEYS)))
    if "price_table" in adv:
        table = adv["price_table"]
        if not isinstance(table, dict):
            _adv_error("price_table must be an object like {\"model\": [input, output]}")
        for model, value in table.items():
            _check_price_entry("price_table[%s]" % model, value)
    if "model_source" in adv and not isinstance(adv["model_source"], (dict, str)):
        _adv_error("model_source must be an object or a 'model=source' string")
    if "currency_rate" in adv:
        val = adv["currency_rate"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
            _adv_error("currency_rate must be a number >= 0")
    if "currency_symbol" in adv and not isinstance(adv["currency_symbol"], str):
        _adv_error("currency_symbol must be a string")
    if "price_url" in adv and not isinstance(adv["price_url"], str):
        _adv_error("price_url must be a string")
    if "debug" in adv and not isinstance(adv["debug"], bool):
        _adv_error("debug must be true or false")
    if "off_peak" in adv:
        rules = adv["off_peak"]
        if not isinstance(rules, list):
            _adv_error("off_peak must be a list of rules (use [[valves.advanced.off_peak]])")
        for i, rule in enumerate(rules):
            where = "off_peak[%d]" % i
            if not isinstance(rule, dict):
                _adv_error("%s must be an object" % where)
            for key in rule:
                if key not in OFF_PEAK_KEYS:
                    _adv_error("%s: unknown key %r (allowed: %s)" % (where, key, ", ".join(OFF_PEAK_KEYS)))
            windows = rule.get("windows", ["12-18"])
            if isinstance(windows, str):
                windows = [w for w in windows.replace(";", ",").split(",") if w.strip()]
            if not isinstance(windows, list) or not windows:
                _adv_error("%s.windows must be a list like [\"12-18\"]" % where)
            for win in windows:
                if not isinstance(win, str) or not WINDOW_RE.match(win):
                    _adv_error("%s.windows: %r must look like 12-18" % (where, win))
            mult = rule.get("multiplier", 0.5)
            if isinstance(mult, bool) or not isinstance(mult, (int, float)) or mult <= 0:
                _adv_error("%s.multiplier must be a number > 0" % where)
            if "weekends" in rule and not isinstance(rule["weekends"], bool):
                _adv_error("%s.weekends must be true or false" % where)


def load_config(path):
    """Read the [valves] block of a TOML config into a full valves dict."""
    data = {}
    if path:
        if not os.path.isfile(path):
            raise SystemExit("config file not found: %s" % path)
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        log("read", path)
    valves = dict(DEFAULT_VALVES)
    valves["models"] = list(DEFAULT_VALVES["models"])
    for key, value in (data.get("valves") or {}).items():
        if key in valves:
            valves[key] = value
        else:
            log("warning: unknown key [valves] %s ignored" % key)
    if not isinstance(valves["template"], str) or not valves["template"].strip():
        raise SystemExit("template must not be empty")
    if not isinstance(valves["currency"], str) or not CURRENCY_RE.match(valves["currency"]):
        raise SystemExit("currency must be a 3-letter code, e.g. USD")
    valves["currency"] = valves["currency"].upper()
    models = valves["models"]
    if isinstance(models, str):
        models = [m.strip() for m in models.replace("\n", ",").split(",") if m.strip()]
    if not isinstance(models, list) or not all(isinstance(m, str) and m.strip() for m in models):
        raise SystemExit("models must be a list of model ids, e.g. [\"gpt-6-luna\", \"deepseek-v4.1-flash\"] or [\"*\"]")
    valves["models"] = [m.strip() for m in models]
    valves["enabled"] = bool(valves["enabled"])

    adv = valves["advanced"]
    if isinstance(adv, dict):
        pass
    elif isinstance(adv, str):
        adv = adv.strip()
        if adv:
            try:
                adv = json.loads(adv)
            except Exception as e:
                raise SystemExit("advanced is not valid JSON: %s" % e)
        else:
            adv = {}
    else:
        raise SystemExit("advanced must be a table ([valves.advanced]) or a JSON string")
    _check_advanced(adv)
    valves["advanced"] = adv
    return valves


def stored_valves(valves):
    """Only the values that differ from the defaults are stored, so the rest
    show "Default" in Open WebUI's valve editor."""
    stored = {}
    for key in ("enabled", "template", "currency", "models"):
        if valves[key] != DEFAULT_VALVES[key]:
            stored[key] = valves[key]
    if valves.get("advanced"):
        stored["advanced"] = json.dumps(valves["advanced"], separators=(",", ":"), sort_keys=True)
    return stored


def upsert_row(con, cols, function_id, name, ftype, desc, content, valves_json, reset_valves):
    now = int(time.time())
    row = con.execute("select id from function where id = ?", (function_id,)).fetchone()
    if row:
        sets = ["content = ?", "updated_at = ?", "is_active = 1", "is_global = 1"]
        params = [content, now]
        if "valves" in cols and reset_valves:
            sets.append("valves = ?")
            params.append(valves_json)
        if "version_id" in cols:
            sets.append("version_id = ?")
            params.append(uuid.uuid4().hex)
        params.append(function_id)
        con.execute("update function set %s where id = ?" % ", ".join(sets), params)
        log("updated function row", function_id)
        return
    admin = con.execute(
        "select id from user where role = 'admin' order by created_at limit 1"
    ).fetchone()
    if not admin:
        raise SystemExit("no admin user found")
    values = {
        "id": function_id,
        "user_id": admin[0],
        "name": name,
        "type": ftype,
        "content": content,
        "meta": json.dumps({"description": desc, "manifest": {}}),
        "created_at": now,
        "updated_at": now,
        "valves": valves_json,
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
    log("inserted function row", function_id)


def refresh_prices(data_dir, url):
    """Download the price list and write the static snapshot the filter reads."""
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
    folder = os.path.join(data_dir, "cost-footer")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "prices.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"fetched_at": int(time.time()), "url": url, "prices": prices}, fh)
    os.replace(tmp, path)
    log("refreshed price list: %d models -> %s" % (len(prices), path))
    return path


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
        "--reset-valves",
        action="store_true",
        help="replace the valves stored in the function with the values from the config file",
    )
    parser.add_argument(
        "--refresh-prices",
        action="store_true",
        help="download the public price list and save the static snapshot the filter reads",
    )
    args = parser.parse_args()

    data_dir = os.path.abspath(args.data_dir)
    db_path = os.path.join(data_dir, "webui.db")
    if not os.path.isfile(db_path):
        raise SystemExit("no webui.db under %s (run inside the open-webui container)" % data_dir)
    filter_path = os.path.join(HERE, "filter.py")
    action_path = os.path.join(HERE, "action.py")
    for path in (filter_path, action_path):
        if not os.path.isfile(path):
            raise SystemExit("missing file next to install.py: %s" % path)

    config_path = args.config
    if config_path:
        if not os.path.isfile(config_path):
            raise SystemExit("config file not found: %s" % config_path)
    else:
        default = os.path.join(HERE, "config.toml")
        if os.path.isfile(default):
            config_path = default

    valves = load_config(config_path)
    with open(filter_path, "r", encoding="utf-8") as fh:
        filter_content = fh.read()
    with open(action_path, "r", encoding="utf-8") as fh:
        action_content = fh.read()

    con = sqlite3.connect(db_path, timeout=15)
    cols = {row[1] for row in con.execute("pragma table_info(function)")}
    if not {"id", "user_id", "content", "is_active", "is_global"} <= cols:
        raise SystemExit("unexpected function table schema in %s" % db_path)
    upsert_row(
        con, cols, FUNCTION_ID, FUNCTION_NAME, "filter", FUNCTION_DESC,
        filter_content, json.dumps(stored_valves(valves)), args.reset_valves,
    )
    upsert_row(
        con, cols, ACTION_ID, ACTION_NAME, "action", ACTION_DESC,
        action_content, "{}", True,
    )
    con.commit()
    con.close()

    if args.refresh_prices:
        url = str(valves["advanced"].get("price_url") or LITELLM_PRICES_URL)
        try:
            refresh_prices(data_dir, url)
        except Exception as e:
            log("warning: price refresh failed:", e)
    else:
        snapshot = os.path.join(data_dir, "cost-footer", "prices.json")
        if not os.path.isfile(snapshot):
            log("note: no price snapshot at %s yet (use --refresh-prices or the Refresh Prices action)" % snapshot)
    log("done.")


if __name__ == "__main__":
    main()

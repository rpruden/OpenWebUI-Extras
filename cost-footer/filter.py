"""
title: Cost Footer
author: local
version: 3.0.1
description: Appends the cost of the reply and the running chat total to answers from priced models.
"""

import asyncio
import fnmatch
import json
import os
import re
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlparse

from pydantic import BaseModel, Field

DB_PATH = "/app/backend/data/webui.db"

# Static price list snapshot (LiteLLM model_prices_and_context_window.json as
# USD per token, trimmed). Written by the "Cost Footer: Refresh Prices" action
# or install.py --refresh-prices; the filter only ever reads this file.
PRICES_FILE = os.environ.get(
    "COST_FOOTER_PRICES_FILE", "/app/backend/data/cost-footer/prices.json"
)

# Where a refresh downloads the public list from when advanced.price_url is
# not set. No API key is needed.
LITELLM_PRICES_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/"
    "model_prices_and_context_window.json"
)

# Daily exchange rate from the European Central Bank via frankfurter.app,
# used only when currency is not USD and no currency_rate override is set.
FX_URL = "https://api.frankfurter.app/latest?from=USD&to={}"
FX_TTL = 24 * 3600

DEFAULT_TEMPLATE = "[{localModelName}{rateLabel} · {replyCost} this reply · {convCost} chat]"

CURRENCIES = [
    "USD", "EUR", "GBP", "CAD", "AUD", "JPY", "CNY", "INR", "MXN", "CHF",
    "SEK", "NOK", "NZD", "SGD", "BRL", "PLN", "ZAR",
]

CURRENCY_SYMBOLS = {
    "USD": "$", "EUR": "€", "GBP": "£", "CAD": "CA$", "AUD": "A$", "JPY": "¥",
    "CNY": "¥", "INR": "₹", "MXN": "MX$", "CHF": "CHF ", "SEK": "kr ",
    "NOK": "kr ", "NZD": "NZ$", "SGD": "S$", "BRL": "R$", "PLN": "zł ",
    "ZAR": "R",
}

# Built-in sources: name -> host patterns of their API base URLs. The source is
# guessed from the provider base URL that serves the model in Open WebUI and is
# used as the prefix to try in the price list, e.g. "openrouter/<model>".
SOURCES = {
    "openai": ("api.openai.com",),
    "ollama": ("ollama.com",),
    "anthropic": ("api.anthropic.com",),
    "openrouter": ("openrouter.ai",),
    "opencode": ("opencode.ai",),
    "gemini": ("generativelanguage.googleapis.com",),
    "groq": ("api.groq.com",),
    "mistral": ("api.mistral.ai",),
    "deepseek": ("api.deepseek.com",),
    "xai": ("api.x.ai",),
    "azure": (".openai.azure.com",),
    "bedrock": ("bedrock-runtime.", "bedrock."),
    "together": ("api.together.xyz",),
    "fireworks": ("api.fireworks.ai",),
}

# Peak/off-peak rules applied automatically by source. "windows" are the peak
# hours on weekdays in UTC; weekends are off-peak all day. Off-peak cost is
# multiplied by "multiplier" (both providers halve their prices off-peak).
# advanced.off_peak replaces this list.
OFF_PEAK_RULES = [
    {
        "source": "ollama",
        "models": "deepseek*",
        "windows": ["12-18"],
        "weekends": True,
        "multiplier": 0.5,
    },
    {
        "source": "deepseek",
        "models": "*",
        "windows": ["01-04", "06-10"],
        "weekends": True,
        "multiplier": 0.5,
    },
]

ADVANCED_KEYS = (
    "price_table",
    "model_source",
    "off_peak",
    "currency_rate",
    "currency_symbol",
    "price_url",
    "debug",
)

_STATE = {
    "sf": None,  # (path, mtime, lower-case price index)
    "fx": {},  # code -> (rate or None, fetched_at)
}


def _connect():
    return sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)


def _split_list(text):
    if isinstance(text, (list, tuple)):
        items = [str(i) for i in text]
    else:
        items = str(text or "").replace("\n", ",").split(",")
    return [i.strip() for i in items if i.strip()]


def _matches(patterns, *names):
    """True when a pattern list (comma separated, * wildcards, any case) matches a name."""
    pats = patterns if isinstance(patterns, (list, tuple)) else _split_list(patterns)
    lows = [str(n).lower() for n in names if n]
    for pat in pats:
        p = str(pat).strip().lower()
        if not p:
            continue
        for low in lows:
            if fnmatch.fnmatchcase(low, p):
                return True
    return False


def _name_variants(name):
    """A model name plus the same name without an Ollama-style :tag suffix."""
    name = str(name or "").strip()
    out = []
    if name:
        out.append(name)
        base = name.rsplit(":", 1)[0]
        if base and base != name:
            out.append(base)
    return out


# ---------------------------------------------------------------- prices


def _price_entry(value):
    """Normalise a price to {input, cached, cache_write, output}, USD per 1M tokens."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        value = [value]
    if isinstance(value, (list, tuple)):
        if len(value) == 4:
            inp, cached, write, out = value
        elif len(value) == 2:
            inp, out = value
            cached = write = None
        elif len(value) == 1:
            inp = out = value[0]
            cached = write = None
        else:
            return None
        try:
            inp = float(inp)
            out = inp if out is None else float(out)
            cached = None if cached is None else float(cached)
            write = None if write is None else float(write)
        except (TypeError, ValueError):
            return None
    elif isinstance(value, dict):
        try:
            inp = float(value.get("input", value.get("input_cost", 0)) or 0)
            out = float(value.get("output", value.get("output_cost", 0)) or 0)
            cached = value.get("cached", value.get("cached_input"))
            write = value.get("cache_write", value.get("cache_creation"))
            cached = None if cached is None else float(cached)
            write = None if write is None else float(write)
        except (TypeError, ValueError):
            return None
    else:
        return None
    if inp < 0 or out < 0:
        return None
    return {"input": inp, "cached": cached, "cache_write": write, "output": out}


def _parse_price_table(value):
    """Manual price table: JSON text or a dict, model -> price. Raises on bad JSON."""
    if isinstance(value, dict):
        raw = value
    else:
        text = str(value or "").strip()
        if not text:
            return {}
        raw = json.loads(text)
        if not isinstance(raw, dict):
            raise ValueError("price_table must be a JSON object")
    table = {}
    for key, val in raw.items():
        entry = _price_entry(val)
        if entry is not None:
            table[str(key).strip()] = entry
    return table


def _table_lookup(table, *names):
    if not table:
        return None
    lower = {str(k).lower(): v for k, v in table.items()}
    for name in names:
        for variant in _name_variants(name):
            hit = lower.get(variant.lower())
            if hit is not None:
                return hit
    for key, price in table.items():
        if any(ch in key for ch in "*?[") and _matches([key], *names):
            return price
    return None


def _load_price_list():
    """Load the static price snapshot written by the refresh button/install."""
    path = PRICES_FILE
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    cached = _STATE.get("sf")
    if cached and cached[0] == path and cached[1] == mtime:
        return cached[2]
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("prices"), dict):
            data = data["prices"]
        index = {str(k).lower(): v for k, v in data.items() if isinstance(v, dict)}
    except Exception as e:
        print("[cost-footer] price file unreadable:", e)
        index = {}
    _STATE["sf"] = (path, mtime, index)
    return index


def _litellm_entry(index, candidates):
    if not index:
        return None
    for cand in candidates:
        if not cand:
            continue
        entry = index.get(cand.lower())
        if not isinstance(entry, dict):
            continue
        inp = entry.get("input_cost_per_token")
        out = entry.get("output_cost_per_token")
        if inp is None and out is None:
            continue
        cached = entry.get("cache_read_input_token_cost")
        write = entry.get("cache_creation_input_token_cost")
        return {
            "input": float(inp or 0.0) * 1_000_000,
            "cached": None if cached is None else float(cached) * 1_000_000,
            "cache_write": None if write is None else float(write) * 1_000_000,
            "output": float(out or 0.0) * 1_000_000,
        }
    return None


def _resolve_price(model_id, base_id, source, manual, prices_index):
    names = [n for n in (model_id, base_id) if n]
    price = _table_lookup(manual, *names)
    if price:
        return price
    if prices_index:
        candidates = []
        for name in names:
            for variant in _name_variants(name):
                if source:
                    candidates.append("%s/%s" % (source, variant))
                candidates.append(variant)
        price = _litellm_entry(prices_index, candidates)
        if price:
            return price
    return None


# ---------------------------------------------------------------- sources


def _host_matches(host, pattern):
    if pattern.startswith("."):
        return host.endswith(pattern)
    if pattern.endswith("."):
        return host.startswith(pattern)
    return host == pattern or host.endswith("." + pattern)


def _source_for_host(host, provider=""):
    host = (host or "").lower()
    if host:
        for name, patterns in SOURCES.items():
            for pat in patterns:
                if _host_matches(host, pat):
                    return name
    provider = (provider or "").lower()
    if provider in SOURCES:
        return provider
    return ""


def _parse_model_source(value):
    """Parse model_source: dict, JSON object or 'model=source, ...' pairs."""
    if isinstance(value, dict):
        return {
            str(k).strip(): str(v).strip() for k, v in value.items() if str(k).strip()
        }
    text = str(value or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            raw = json.loads(text)
        except Exception:
            return {}
        return (
            {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip()}
            if isinstance(raw, dict)
            else {}
        )
    mapping = {}
    for part in text.replace("\n", ",").split(","):
        sep = "=" if "=" in part else (":" if ":" in part else "")
        if not sep:
            continue
        key, val = part.split(sep, 1)
        if key.strip() and val.strip():
            mapping[key.strip()] = val.strip()
    return mapping


def _source_map(conn):
    """model id -> (source, host) from Open WebUI's provider connection settings."""
    result = {}
    try:
        rows = dict(conn.execute("SELECT key, value FROM config").fetchall())
    except Exception:
        return result
    providers = set()
    for key in rows:
        if key.endswith(".api_base_urls"):
            providers.add(key[: -len(".api_base_urls")])
        elif key.endswith(".base_urls"):
            providers.add(key[: -len(".base_urls")])
    for prov in providers:
        if "." in prov:
            continue  # rag.openai..., images.openai... are not provider connections
        try:
            urls_raw = rows.get("%s.api_base_urls" % prov) or rows.get("%s.base_urls" % prov)
            urls = json.loads(urls_raw) if urls_raw else []
            cfgs = json.loads(rows.get("%s.api_configs" % prov) or "{}")
        except Exception:
            continue
        if not isinstance(urls, list) or not isinstance(cfgs, dict):
            continue
        for idx, cfg in cfgs.items():
            if not isinstance(cfg, dict) or cfg.get("enable") is False:
                continue
            try:
                url = str(urls[int(idx)])
            except (ValueError, IndexError, TypeError):
                continue
            host = urlparse(url).hostname or ""
            source = _source_for_host(host, prov)
            for mid in cfg.get("model_ids") or []:
                if mid:
                    result[str(mid)] = (source, host)
    return result


def _source_for(model_id, base_id, mapping, source_map):
    """Explicit model_source entry wins; else the provider base URL guess."""
    for name in (model_id, base_id):
        if not name:
            continue
        if name in mapping:
            return mapping[name]
        for key, val in mapping.items():
            if any(ch in key for ch in "*?[") and fnmatch.fnmatchcase(name.lower(), key.lower()):
                return val
    for name in (model_id, base_id):
        if name and name in source_map:
            return source_map[name][0]
    return ""


# ---------------------------------------------------------------- cost


def _reply_cost(usage, price, multiplier=1.0):
    """USD cost of one reply from its usage block and a price dict."""
    if not isinstance(usage, dict) or not price:
        return None
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    if inp is None:
        inp = usage.get("prompt_tokens") or 0
    if out is None:
        out = usage.get("completion_tokens") or 0
    try:
        inp = float(inp or 0)
        out = float(out or 0)
    except (TypeError, ValueError):
        return None

    p_in = price.get("input") or 0.0
    p_out = price.get("output") or 0.0
    p_cached = price.get("cached")
    p_write = price.get("cache_write")

    if p_cached is None and p_write is None:
        # No cache rates: every input token at the input rate.
        total = inp * p_in + out * p_out
    else:
        details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
        details = details if isinstance(details, dict) else {}
        try:
            cached = float(details.get("cached_tokens") or 0)
            write = float(details.get("cache_write_tokens") or 0)
        except (TypeError, ValueError):
            cached = write = 0.0
        fresh = max(inp - cached - write, 0.0)
        total = fresh * p_in + out * p_out
        total += cached * (p_in if p_cached is None else p_cached)
        total += write * (p_in if p_write is None else p_write)
    total = total / 1_000_000
    return total * float(multiplier or 1.0)


def _parse_window(text):
    m = re.match(r"^\s*(\d{1,2})\s*[-,]\s*(\d{1,2})\s*$", str(text or ""))
    if not m:
        return (12, 18)
    start, end = int(m.group(1)), int(m.group(2))
    if not (0 <= start < 24 and 0 <= end <= 24):
        return (12, 18)
    return (start, end)


def _parse_windows(value):
    """Peak windows (UTC hours), e.g. ["12-18"] or "01-04, 06-10"."""
    if isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        parts = str(value or "").replace(";", ",").split(",")
    wins = [_parse_window(p) for p in parts if str(p).strip()]
    return wins or [(12, 18)]


def _in_windows(hour, windows):
    for start, end in windows:
        if start <= end:
            if start <= hour < end:
                return True
        elif hour >= start or hour < end:
            return True
    return False


def _off_peak(now, windows, weekends):
    """True when the off-peak rate applies: outside the peak windows."""
    if now.weekday() >= 5:
        return bool(weekends)
    return not _in_windows(now.hour, windows)


def _normalise_off_peak(value):
    """Validate advanced.off_peak into a rule list (raises ValueError)."""
    if not isinstance(value, (list, tuple)):
        raise ValueError("off_peak must be a list of rules")
    rules = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("each off_peak rule must be an object")
        try:
            mult = float(item.get("multiplier", 0.5))
        except (TypeError, ValueError):
            raise ValueError("off_peak multiplier must be a number")
        if mult <= 0:
            raise ValueError("off_peak multiplier must be greater than 0")
        rules.append(
            {
                "source": str(item.get("source") or "").strip().lower(),
                "models": item.get("models", "*"),
                "windows": _parse_windows(item.get("windows", ["12-18"])),
                "weekends": bool(item.get("weekends", True)),
                "multiplier": mult,
            }
        )
    return rules


def _rule_for(rules, source, *names):
    for rule in rules:
        if rule.get("source") and rule["source"] != (source or "").lower():
            continue
        if _matches(rule.get("models", "*"), *names):
            return rule
    return None


DEFAULT_OFF_PEAK_RULES = _normalise_off_peak(OFF_PEAK_RULES)


def _fetch_fx(code):
    """Units of `code` per USD from frankfurter.app, cached a day."""
    now = time.time()
    hit = _STATE["fx"].get(code)
    if hit and now - hit[1] < FX_TTL:
        return hit[0]
    rate = None
    try:
        req = urllib.request.Request(
            FX_URL.format(code), headers={"User-Agent": "owui-cost-footer"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        rate = float((data.get("rates") or {}).get(code))
        if rate <= 0:
            rate = None
    except Exception as e:
        print("[cost-footer] exchange rate lookup failed:", e)
        rate = hit[0] if hit else None
    _STATE["fx"][code] = (rate, now)
    return rate


# ---------------------------------------------------------------- footer text


def _money(x):
    if x >= 1:
        return f"{x:.2f}"
    if x >= 0.01:
        return f"{x:.3f}"
    if x >= 0.0001:
        return f"{x:.4f}"
    return "0.00"


_TEMPLATE_VAR = re.compile(r"\{(\w+)\}")


def _template_regex(template):
    """A regex matching a rendered template at the end of a message.

    Literal parts are escaped; every {variable} becomes a wildcard, which is
    what lets the filter strip old footers from history whatever they say.
    """
    parts = _TEMPLATE_VAR.split(template)
    out = []
    for i, part in enumerate(parts):
        out.append(re.escape(part) if i % 2 == 0 else r"[^\n]*?")
    return re.compile(r"\s*" + "".join(out) + r"\s*\Z")


# A footer can only sit at the very end of a message. Scanning just the tail
# keeps the lazy wildcards away from long single-line content (e.g. tool
# output), where two adjacent wildcards backtrack catastrophically.
_FOOTER_TAIL_MIN = 512
_FOOTER_TAIL_MARGIN = 256


def _footer_window(template):
    footer_re = _template_regex(template)
    trailing = _TEMPLATE_VAR.split(template)[-1].rstrip()
    window = max(_FOOTER_TAIL_MIN, len(template) + _FOOTER_TAIL_MARGIN)
    return footer_re, trailing, window


def _strip_footer(text, footer_re, trailing, window):
    if not isinstance(text, str) or not text:
        return text
    tail = text[-window:]
    if trailing and not tail.rstrip().endswith(trailing):
        return text
    if not footer_re.search(tail):
        return text
    return text[:-window] + footer_re.sub("", tail)


def _render_template(template, values):
    return _TEMPLATE_VAR.sub(lambda m: str(values.get(m.group(1), "")), template)


def _strip_output_footer(message, footer_re, trailing="", window=_FOOTER_TAIL_MIN):
    output = message.get("output")
    if not isinstance(output, list):
        return
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        parts = item.get("content")
        if isinstance(parts, str):
            item["content"] = _strip_footer(parts, footer_re, trailing, window)
        elif isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part["text"] = _strip_footer(part["text"], footer_re, trailing, window)


def _append_output_footer(
    message, footer, footer_re, trailing="", window=_FOOTER_TAIL_MIN
):
    output = message.get("output")
    if not isinstance(output, list):
        return
    for item in reversed(output):
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        parts = item.get("content")
        if isinstance(parts, str):
            content = _strip_footer(parts, footer_re, trailing, window).rstrip()
            item["content"] = f"{content}\n\n{footer}"
            return
        if isinstance(parts, list):
            for part in reversed(parts):
                if (
                    isinstance(part, dict)
                    and part.get("type") == "output_text"
                    and isinstance(part.get("text"), str)
                ):
                    text = _strip_footer(part["text"], footer_re, trailing, window).rstrip()
                    part["text"] = f"{text}\n\n{footer}"
                    return


def _footer_pick(valves, user_id, model_id, conn):
    """User pick > model default > models valve."""
    picked = None
    default = None
    try:
        row = conn.execute("SELECT settings FROM user WHERE id = ?", (user_id,)).fetchone()
        if row and row[0]:
            settings = json.loads(row[0]) if isinstance(row[0], str) else row[0]
            control = (
                ((settings or {}).get("ui") or {})
                .get("params", {})
                .get("model_controls", {})
                .get(model_id)
            )
            if isinstance(control, dict):
                picked = control.get("cost_footer")
    except Exception:
        picked = None
    if picked in ("on", "off"):
        return picked == "on"
    try:
        mrow = conn.execute("SELECT params FROM model WHERE id = ?", (model_id,)).fetchone()
        if mrow and mrow[0]:
            params = json.loads(mrow[0]) if isinstance(mrow[0], str) else mrow[0]
            control = ((params or {}).get("model_controls") or {}).get("cost_footer") or {}
            default = control.get("default")
    except Exception:
        default = None
    if default in ("on", "off"):
        return default == "on"
    models = getattr(valves, "models", None)
    if models is None or models == "":
        models = []
    if models == ["*"]:
        return True
    return _matches(models, model_id)


def _parse_advanced(text):
    """advanced valve: optional JSON overrides. Raises on bad JSON."""
    text = str(text or "").strip()
    if not text:
        return {}
    raw = json.loads(text)
    if not isinstance(raw, dict):
        raise ValueError("advanced must be a JSON object")
    return raw


class Filter:
    class Valves(BaseModel):
        enabled: bool = Field(
            default=True,
            description="Turn the cost footer on or off everywhere",
        )
        template: str = Field(
            default=DEFAULT_TEMPLATE,
            description="Footer text, with {variables} filled in; see the README for the list",
        )
        currency: str = Field(
            default="USD",
            description="Currency shown in the footer; the symbol and exchange rate are worked out automatically",
            json_schema_extra={"input": {"type": "select", "options": CURRENCIES}},
        )
        models: list[str] = Field(
            default=["*"],
            description="Models that show the footer by default: 'All priced models' = every model with a known price, empty = none. A model's own Cost footer setting and the user's pick win over this",
            json_schema_extra={"input": {"type": "multiselect", "options": "model_options"}},
        )
        advanced: str = Field(
            default="",
            description="Optional overrides as JSON: price_table, model_source, off_peak, currency_rate, currency_symbol, price_url, debug. Leave empty for automatic prices and off-peak rules (see the README)",
        )

        @classmethod
        def model_options(cls):
            options = [{"value": "*", "label": "All priced models"}]
            try:
                conn = _connect()
                try:
                    rows = conn.execute("SELECT id, name FROM model").fetchall()
                finally:
                    conn.close()
            except Exception:
                rows = []
            rows = sorted(
                (r for r in rows if r and r[0] and r[0] != "*"),
                key=lambda r: str(r[1] or r[0]).lower(),
            )
            for mid, name in rows:
                options.append({"value": mid, "label": name or mid})
            return options

    def __init__(self):
        self.valves = self.Valves()

    async def inlet(self, body: dict):
        """Keep earlier footers out of the prompt."""
        try:
            template = str(getattr(self.valves, "template", "") or DEFAULT_TEMPLATE)
            footer_re, trailing, window = _footer_window(template)
            for message in body.get("messages") or []:
                content = message.get("content")
                if isinstance(content, str):
                    message["content"] = _strip_footer(
                        content, footer_re, trailing, window
                    )
                _strip_output_footer(message, footer_re, trailing, window)
        except Exception as e:
            print("[cost-footer] inlet error:", e)
        return body

    async def outlet(self, body: dict, __user__: dict = None):
        try:
            valves = self.valves
            if not bool(getattr(valves, "enabled", True)):
                return body
            chat_id = body.get("chat_id") or ""
            message_id = body.get("id")
            messages = body.get("messages") or []
            if not chat_id or not message_id or not messages:
                return body
            model_id = str(body.get("model") or "")
            if not model_id:
                return body
            template = str(getattr(valves, "template", "") or DEFAULT_TEMPLATE)
            footer_re, trailing, window = _footer_window(template)

            try:
                adv = _parse_advanced(getattr(valves, "advanced", ""))
            except Exception as e:
                print("[cost-footer] advanced ignored:", e)
                adv = {}
            debug = bool(adv.get("debug", False))

            try:
                manual = _parse_price_table(adv.get("price_table", ""))
            except Exception as e:
                print("[cost-footer] price_table ignored:", e)
                manual = {}
            mapping = _parse_model_source(adv.get("model_source", ""))
            rules = DEFAULT_OFF_PEAK_RULES
            if "off_peak" in adv:
                try:
                    rules = _normalise_off_peak(adv["off_peak"])
                except Exception as e:
                    print("[cost-footer] off_peak ignored:", e)

            conn = _connect()
            try:
                if not _footer_pick(valves, (__user__ or {}).get("id"), model_id, conn):
                    return body
                models = conn.execute("SELECT id, name, base_model_id FROM model").fetchall()
                rows = conn.execute(
                    "SELECT id, model_id FROM chat_message WHERE chat_id = ?", (chat_id,)
                ).fetchall()
                source_map = _source_map(conn)
            finally:
                conn.close()

            bases = {mid: (base or mid) for mid, _name, base in models}
            names = {mid: (_name or mid) for mid, _name, _base in models}
            message_models = {rid[len(chat_id) + 1 :]: mid for rid, mid in rows}

            prices_index = _load_price_list()

            now = datetime.now(timezone.utc)

            code = str(getattr(valves, "currency", "USD") or "USD").upper()
            symbol = str(
                adv.get("currency_symbol") or CURRENCY_SYMBOLS.get(code) or (code + " ")
            )
            try:
                rate = float(adv.get("currency_rate", 0.0) or 0.0)
            except (TypeError, ValueError):
                rate = 0.0
            if rate <= 0:
                if code == "USD":
                    rate = 1.0
                else:
                    rate = await asyncio.to_thread(_fetch_fx, code) or 1.0
            if debug:
                print("[cost-footer] currency", code, "rate", rate, "model", model_id)

            resolved = {}

            def price_for(mid):
                if mid not in resolved:
                    base = bases.get(mid, mid)
                    source = _source_for(mid, base, mapping, source_map)
                    price = _resolve_price(mid, base, source, manual, prices_index)
                    resolved[mid] = (price, source)
                    if debug:
                        print(
                            "[cost-footer] price", mid, "base", base,
                            "source", source, "found", bool(price),
                        )
                return resolved[mid]

            total = 0.0
            reply = None
            for message in messages:
                if message.get("role") != "assistant":
                    continue
                mid = message_models.get(message.get("id")) or model_id
                usage = message.get("usage") or (message.get("info") or {}).get("usage")
                price, source = price_for(mid)
                if not price:
                    continue
                base = bases.get(mid, mid)
                rule = _rule_for(rules, source, mid, base)
                off = bool(rule) and _off_peak(now, rule["windows"], rule["weekends"])
                cost = _reply_cost(usage, price, rule["multiplier"] if off else 1.0)
                if cost is None:
                    continue
                cost = cost * rate
                total += cost
                if message.get("id") == message_id:
                    reply = cost
            if reply is None:
                return body

            base = bases.get(model_id, model_id)
            label = names.get(model_id) or names.get(base) or base
            _price, source = price_for(model_id)
            rule = _rule_for(rules, source, model_id, base)
            off_active = bool(rule) and _off_peak(now, rule["windows"], rule["weekends"])
            rate_label = ""
            if rule:
                rate_label = " · " + ("off-peak" if off_active else "on-peak")

            reply_msg = None
            for message in messages:
                if message.get("id") == message_id:
                    reply_msg = message
                    break
            usage = {}
            if reply_msg is not None:
                usage = reply_msg.get("usage") or (reply_msg.get("info") or {}).get("usage") or {}
            details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
            details = details if isinstance(details, dict) else {}
            inp_tokens = usage.get("input_tokens")
            if inp_tokens is None:
                inp_tokens = usage.get("prompt_tokens") or 0
            out_tokens = usage.get("output_tokens")
            if out_tokens is None:
                out_tokens = usage.get("completion_tokens") or 0
            cached_tokens = details.get("cached_tokens") or 0
            try:
                hit_pct = round(100.0 * float(cached_tokens) / float(inp_tokens)) if inp_tokens else 0
            except (TypeError, ValueError, ZeroDivisionError):
                hit_pct = 0

            values = {
                "localModelName": label,
                "remoteModelName": base,
                "source": source,
                "offPeakTrue": "true" if off_active else "false",
                "rateLabel": rate_label,
                "replyCost": f"{symbol}{_money(reply)}",
                "convCost": f"{symbol}{_money(total)}",
                "currency": code,
                "currencySymbol": symbol,
                "inputTokens": int(inp_tokens or 0),
                "outputTokens": int(out_tokens or 0),
                "cachedTokens": int(cached_tokens or 0),
                "cacheHitPct": hit_pct,
            }
            footer = _render_template(template, values)
            if debug:
                print("[cost-footer] footer", footer)

            if reply_msg is not None:
                content = _strip_footer(
                    reply_msg.get("content") or "", footer_re, trailing, window
                ).rstrip()
                reply_msg["content"] = f"{content}\n\n{footer}"
                _append_output_footer(reply_msg, footer, footer_re, trailing, window)
        except Exception as e:
            print("[cost-footer] error:", e)
        return body

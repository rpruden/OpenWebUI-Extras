# Cost Footer for Open WebUI

Appends a one-line cost footer to every answer from a priced model: what the reply cost and the running total for the chat.

```
[gpt-6-luna · off-peak · $0.0034 this reply · $0.4210 chat]
```

It reads the token usage Open WebUI already receives from the provider, so **no provider API keys are involved** and the model itself needs no internet or search access. Prices come from a static snapshot of the public LiteLLM list, with an optional manual price table on top.

## Install

Edit `cost-footer/config.toml` for your settings (or copy it to `config.local.toml` and edit that), then:

```sh
git clone https://github.com/rpruden/OpenWebUI-Extras.git
cd OpenWebUI-Extras/cost-footer
docker cp . open-webui:/tmp/cost-footer
docker exec -it open-webui python3 /tmp/cost-footer/install.py
```

This installs two functions: the **Cost Footer** filter (`owui_cost_footer`) and a small **Cost Footer: Refresh Prices** action (`owui_cost_footer_refresh`, admin only) that downloads the price list on demand. Re-running `install.py` is safe: it refreshes the code and keeps the valves you changed in the WebUI; pass `--reset-valves` to replace the stored valves with the config file, and `--refresh-prices` to download the price-list snapshot right away (both: `python3 install.py --config config.local.toml --reset-valves --refresh-prices`). Only values that differ from the built-in defaults are stored, so untouched valves keep showing **Default** in the editor. `uninstall.py` deletes both rows; restart Open WebUI to unload them.

Then open WebUI → **Settings → Admin → Functions → Cost Footer**, check the valves, and press **Refresh Cost Prices** from the message actions menu once to fetch the price list. `install.py --refresh-prices` does the same from the command line.

## Valves

| Valve | Default | What it does |
| --- | --- | --- |
| `enabled` | `true` | Master switch for the footer. |
| `template` | `[...{rateLabel} · {replyCost} this reply · {convCost} chat]` | Footer text, `{variables}` filled in (table below). |
| `currency` | `"USD"` | Dropdown of common currency codes. The symbol is picked automatically; USD = 1, anything else uses the daily ECB rate from frankfurter.app (needs outbound HTTPS) unless overridden. |
| `models` | `["*"]` | Models that show the footer by default: checkbox list of your models plus **All priced models** (`*`). Empty = none. A model's own `model_controls.cost_footer` default and the user's own pick win over this. |
| `advanced` | `""` | Optional JSON overrides, empty by default — see below. |

Everything else lives in `advanced`, as JSON, and only when you need to override the automatic behaviour:

| `advanced` key | What it does |
| --- | --- |
| `price_table` | Manual prices, USD per million tokens: `{"model": [input, cached, cache_write, output]}`. `cached`/`cache_write` may be `null`; two numbers mean `[input, output]`, one number means input = output (`0.0` for a free model). Keys may be ids, names, `:tag`-less names or `*` patterns. Wins over the snapshot. |
| `model_source` | Map models to sources: `{"model": "source"}` (or `model=source, ...`). Empty = guess from the provider base URL. |
| `off_peak` | List of off-peak rules that **replaces** the built-in table (see below). |
| `currency_symbol`, `currency_rate` | Override the automatic symbol / units of currency per USD. |
| `price_url` | Where **Refresh Cost Prices** downloads the list from; default LiteLLM `model_prices_and_context_window.json`. |
| `debug` | `true` prints pricing decisions to the server log. |

In `config.local.toml` the same settings are a `[valves.advanced]` table; `install.py` stores it as JSON in the valve, e.g.:

```toml
[valves.advanced]
price_table = { "deepseek-v4.1-flash:1214" = [0.0158, 0.063] }
[[valves.advanced.off_peak]]
source = "ollama"
models = "deepseek*"
windows = ["12-18"]
weekends = true
multiplier = 1.0
```

A zero cost (e.g. a free model with price `0.0`) still shows a footer, `$0.00`.

### Template variables

| Variable | Example | Meaning |
| --- | --- | --- |
| `localModelName` | `gpt-6-luna` | Display name of the model you picked (falls back to its id). |
| `remoteModelName` | `gpt-6.1-terra` | Base model id that was priced. |
| `source` | `openai` | Source the model was matched to (see below), may be empty. |
| `rateLabel` | `" · off-peak"` | `" · off-peak"` or `" · on-peak"` when an off-peak rule matches the model, else empty. |
| `offPeakTrue` | `true` | `true` while off-peak applies, else `false`. |
| `replyCost` | `$0.0034` | Cost of this reply, symbol included. |
| `convCost` | `$0.4210` | Running total for the chat, symbol included. |
| `currency` | `USD` | Currency code. |
| `currencySymbol` | `$` | Currency symbol. |
| `inputTokens` | `1523` | Input tokens of this reply (prompt tokens). |
| `outputTokens` | `412` | Output tokens of this reply (completion tokens). |
| `cachedTokens` | `1024` | Cached input tokens, when the provider reports them. |
| `cacheHitPct` | `67` | Cached share of the input tokens, whole percent. |

Unknown `{names}` render as empty. The footer is stripped from older messages before each prompt (the inlet matches the template's literal text with every `{variable}` as a wildcard), so it never reaches the model, and the same footer is written into the structured `output` parts Open WebUI 0.14+ renders. Keep enough literal text in a custom template for that match to be unambiguous.

### Cost maths

- Prompt/input tokens × input price, completion/output tokens × output price.
- When the usage block reports `cached_tokens` / `cache_write_tokens` **and** the price has cached / cache-write rates, those tokens are charged at their rates and the rest at the input rate. Without cache rates every input token is charged at the input rate.
- Chat total: every assistant message in the chat with a usage block and a known price, including the new reply.
- Off-peak replies are multiplied by the matching rule's `multiplier` (0.5 in the built-in rules).
- Prices are USD per 1,000,000 tokens; amounts are multiplied by the currency rate for display.

## Prices

Lookup order for a model, first hit wins:

1. `advanced.price_table` — exact model id or base id (case-insensitive, ignoring an Ollama `:tag` suffix), then `*` patterns.
2. The static snapshot at `/app/backend/data/cost-footer/prices.json` — a trimmed copy of LiteLLM's `model_prices_and_context_window.json`: for each name (model id, base id) and each tag-less variant, try `<source>/<name>` then `<name>`.

The filter **never downloads anything during a chat**. The snapshot is written only by the **Refresh Cost Prices** action button (admin only) or `install.py --refresh-prices`, and the filter reloads the file automatically when its modification time changes.

`deepseek-v4.1-flash:1214` on an `ollama` connection therefore resolves to the list's `ollama/deepseek-v4.1-flash` even though the `:1214` key does not exist: the tag is stripped and the Ollama Cloud source is guessed from the provider base URL.

## Sources

A *source* is where a model is billed and whose price list matches it. With `model_source` empty the filter guesses: it reads Open WebUI's provider connection settings (`<provider>.api_base_urls` / `ollama.base_urls` plus `*.api_configs`) to find the base URL listed for that model, then matches the host:

| Source | Host |
| --- | --- |
| `openai` | `api.openai.com` |
| `ollama` | `ollama.com` (Ollama Cloud; a local Ollama falls back to `ollama` by provider name) |
| `anthropic` | `api.anthropic.com` |
| `openrouter` | `openrouter.ai` |
| `opencode` | `opencode.ai` |
| `gemini` | `generativelanguage.googleapis.com` |
| `groq` | `api.groq.com` |
| `mistral` | `api.mistral.ai` |
| `deepseek` | `api.deepseek.com` |
| `xai` | `api.x.ai` |
| `azure` | `*.openai.azure.com` |
| `bedrock` | `bedrock-runtime.*`, `bedrock.*` |
| `together` | `api.together.xyz` |
| `fireworks` | `api.fireworks.ai` |

If the host is not in the table the provider name is used when it is a known source, otherwise the source stays empty. `model_source` entries (`{"gpt-6-luna": "openrouter"}` or `model=source, ...`) win over the guess; any source name you invent is used as-is as the price-list prefix (`openrouter/<model>`).

A source only guides the lookup: the public list is a best guess at list prices and **will differ from your bill** when you use a reseller, negotiated rates, an off-peak discount or a bridge that reports its own numbers. Put your real numbers in `price_table` — it always wins, with or without a source.

## Off-peak pricing

Built in and applied automatically; no model list needed. `windows` are the **peak** hours on weekdays in UTC; everything else, including the whole weekend, is off-peak. The cost is multiplied by `multiplier` while off-peak:

| Source | Models | Peak windows (UTC, Mon–Fri) | Off-peak multiplier |
| --- | --- | --- | --- |
| `ollama` (Ollama Cloud) | `deepseek*` | `12-18` | 0.5 |
| `deepseek` (DeepSeek API) | `*` | `01-04` and `06-10` | 0.5 |

DeepSeek's Chinese public holidays are not tracked, so those days show as normal days. `advanced.off_peak` replaces the table above when you want other windows, models or a multiplier of 1.0 (label only); leave `source` out to match any source.

## Internet access

- **Nothing** is needed from the model: usage arrives in the completion response, so manually priced models work fully offline and without any API key.
- Outbound HTTPS from the Open WebUI container is used by **Refresh Cost Prices** / `install.py --refresh-prices` (the price list) and, when `currency` is not USD and `currency_rate` is not set, the daily ECB exchange rate. Chats themselves never call out for prices.

## Notes and limits

- Responses without a usage block (some bridges) get no footer; nothing is estimated.
- If an older message has no known price it is left out of the chat total.
- The snapshot only changes when you refresh it; a newly added model stays unpriced until the next refresh (or add it to `price_table`).
- Ollama Cloud usage blocks carry no cached-token counts, so list prices that include a cached rate charge all input at the input rate and can overstate such replies; a blended `price_table` entry is the workaround (see `config.local.toml`).
- The public list's entries are per-token costs from LiteLLM, converted to per-million; entries without token costs (embedding/rerank models, etc.) are ignored.
- A custom `template` whose literal text is only punctuation or common words could match ordinary text when stripping; see the note above.
- The chat total uses Open WebUI's `chat_message` table to know which model produced each reply, falling back to the current model.

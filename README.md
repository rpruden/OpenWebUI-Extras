# OpenWebUI-Extras

Additions for [Open WebUI](https://github.com/open-webui/open-webui) that are not part of the core project.

## [web-push](web-push/) — Web Push for Open WebUI

Gives Open WebUI real browser push notifications: alerts on your phone and desktop even when the app is closed, plus the unread count on the app icon. Works with iOS 18.4+ Safari, Android Chrome and desktop browsers.

### Install

Edit `web-push/config.toml` for your settings (every line is commented; at minimum set `public_origin` to your https origin), then:

```sh
git clone https://github.com/rpruden/OpenWebUI-Extras.git
cd OpenWebUI-Extras/web-push
docker cp . open-webui:/tmp/web-push
docker exec -it open-webui python3 /tmp/web-push/install.py
```

Then open WebUI → **Settings → Admin → Functions → Open WebUI Web Push**, check the valves, open the app in a browser and tap the 🔔 bell to allow notifications on that device.

`install.py` copies the filter, service worker and page script into the Open WebUI data directory, applies `config.toml` (valves, bell position and colours), installs `pywebpush` when the image does not have it, generates your VAPID key pair and registers the filter as a global function. It is safe to run again: valves you changed in the WebUI are kept unless you pass `--reset-valves`. Everything lives in Open WebUI's own data directory, so it survives image updates and re-applies itself — no second app or other container involved. `uninstall.py` removes it again.

Valves, how it works and limits: [web-push/README.md](web-push/README.md)

## [cost-footer](cost-footer/) — Cost Footer for Open WebUI

Appends a one-line cost footer to answers from priced models: what this reply cost and the running total for the chat. Usage comes from the completion response, so no provider API keys are needed and manual prices work offline.

### Install

Edit `cost-footer/config.toml` for your settings (currency, models, optional price overrides), then:

```sh
git clone https://github.com/rpruden/OpenWebUI-Extras.git
cd OpenWebUI-Extras/cost-footer
docker cp . open-webui:/tmp/cost-footer
docker exec -it open-webui python3 /tmp/cost-footer/install.py
```

Then open WebUI → **Settings → Admin → Functions → Cost Footer**, check the valves, and press **Refresh Cost Prices** in the message actions menu to fetch the price list.

Valves, template variables, sources and limits: [cost-footer/README.md](cost-footer/README.md)

## License

MIT — see [LICENSE](LICENSE).

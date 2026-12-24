# Web Push for Open WebUI

Web Push notifications for Open WebUI. When there is something to tell you, your phone and desktop get a native notification even when the app is closed, and the app icon carries a badge with the number of unread conversations. Works with iOS 18.4+ Safari (Declarative Web Push), Android Chrome and desktop browsers.

It is one global Open WebUI function (`owui_web_push`) plus a service worker and a small page script. Nothing else to run and no other container or app involved: everything it uses lives in Open WebUI's data directory (`/app/backend/data`), which survives image updates, and the filter re-installs its own routes and static files after a restart.

## When a push is sent

The filter hooks the points where Open WebUI has something to notify about:

- a model reply finishes in one of your chats → that user's devices, tap opens `/c/<chat_id>`
- a model reply is posted in a channel and the caller sets `metadata.variables.channel_id` (as a channel bot app does) → the other active channel members, tap opens `/channels/<id>`
- a person posts in a channel → the other active channel members, tap opens `/channels/<id>`

Skipped: the device that has the app open and visible (per-device presence), muted channels (except a direct @mention of you), `skip_to_users`, `skip_from_users`, `skip_channel_names`, and subagent/automation runs.

## Files

| File | What it is |
| --- | --- |
| `filter.py` | The Open WebUI function (type `filter`, global, id `owui_web_push`). Sends pushes, serves `/push-sw.js` and `/push-badge`, wraps channel notifications, and restores the static assets after an image update. |
| `push-client.js` | Page script. Opt-in bell pill, browser subscription, keeping the subscription saved in the user's settings, per-device "app is on screen" heartbeat, badge refresh. |
| `push-sw.js` | Service worker (scope `/`). Shows the notification on browsers without Declarative Web Push, paints the badge and handles taps. |
| `install.py` | Copier + key generator + database registration. Run it inside the container. |
| `uninstall.py` | Removes the filter, its files and the script tag again. Run it inside the container. |
| `config.toml` | Settings for `install.py`: the valves and the bell pill's position and colours. Every line is commented. |

## Requirements

- Open WebUI in Docker, tested on 0.14.x, Python 3.10+ in the container (the official image has it).
- HTTPS on your Open WebUI origin. Browsers only grant web push in a secure context, and the absolute links in push payloads need the public origin.
- No extra infrastructure: pushes go from the container to the browser vendors' push services (Apple, Google, Mozilla) over ordinary outbound HTTPS.

## Install

Open `config.toml` in the `web-push/` folder and adjust what you want (every line has a comment; at minimum set `public_origin` to your https origin). Then:

```sh
git clone https://github.com/rpruden/OpenWebUI-Extras.git
cd OpenWebUI-Extras/web-push
docker cp . open-webui:/tmp/web-push
docker exec -it open-webui python3 /tmp/web-push/install.py
```

Use your own container name. (`--origin https://chat.example.com` on the command line sets `public_origin` too, if you prefer.)

Then:

1. Open WebUI → **Settings → Admin → Functions → Open WebUI Web Push** (admin accounts only) and check the valves (below). They are filled in from `config.toml` on the first install.
2. Open the app in a browser, tap the 🔔 pill in the bottom-right corner and allow notifications. Each device opts in for itself.
3. Send a message and switch away; the reply should arrive as a push.

`install.py` does the following, and is safe to run again:

- copies `filter.py`, `push-sw.js` and `push-client.js` to `/app/backend/data/push/`
- `pip install --target /app/backend/data/pylibs pywebpush` if the image does not already have it (pass `--skip-pip` to skip)
- generates a VAPID key pair on first run: `/app/backend/data/push/vapid.json` and `vapid_private.pem` (0600), and puts the public key and the `[pill]` settings of `config.toml` into `push-client.js`
- refreshes `push-client.js` / `push-sw.js` in the static folders and the `?v=` tag in `/app/build/index.html` (Open WebUI only re-imports the filter when its code changes, so the installer does this itself)
- inserts or updates the `owui_web_push` row in `/app/backend/data/webui.db` as an active global filter

Options: `--data-dir` (default `/app/backend/data`), `--config` (default `config.toml` next to `install.py`), `--origin`, `--subject` (VAPID contact, default `mailto:<admin email>`), `--reset-valves`, `--build-dir`, `--backend-static`, `--skip-pip`.

### Changing settings later

The valves are stored in Open WebUI's database, so you can change them in the WebUI (Settings → Admin → Functions → Open WebUI Web Push) or in `config.toml`:

- edit `config.toml` → run `install.py --reset-valves` → the valves become exactly what the file says
- run `install.py` **without** `--reset-valves` → valves you set in the WebUI stay as they are
- the `[pill]` block (bell position and colours) is baked into `push-client.js` on every install, so edit the file and run `install.py` again; it also refreshes the served copies in the static folders and the `?v=` hash in `/app/build/index.html`, so a plain page reload shows the new pill (no restart, no need to wait for a filter reload)

**Back up `/app/backend/data/push/vapid.json` and `vapid_private.pem`.** Losing them invalidates every device subscription: users have to opt in again. Neither file belongs in git — this repo's `.gitignore` excludes them.

The function id `owui_web_push` is looked up by name by the channel hook, so do not rename it.

## Valves

| Valve | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Send pushes at all. |
| `body_chars` | `170` | Maximum characters of reply text in the notification. |
| `presence_grace_seconds` | `120` | Skip a device that reported the app visible this recently. Per device, so an open desktop tab never mutes a phone. |
| `notify_channel_members` | `true` | Also push model replies in channels to the other channel members. |
| `muted_channel_mentions` | `true` | In a muted channel a direct @mention still pushes, like Open WebUI's own notification. `false` makes a mute stop every push from that channel. |
| `skip_to_users` | `""` | Comma separated user names, emails or ids that never receive pushes, e.g. a bot/service account. Names are looked up in the database, case-insensitively; renaming a user changes what is skipped. |
| `skip_from_users` | `""` | Comma separated user names, emails or ids whose channel messages do not push, e.g. bots or apps posting in channels. Their model replies still push (when the app passes `metadata.variables.channel_id`), so this avoids a push per post plus one per reply. Names are matched like `skip_to_users`. |
| `skip_channel_names` | `""` | Comma separated channel names (or ids) that never push. Names are looked up in the database, case-insensitively; renaming the channel changes what is skipped. |
| `debug` | `false` | Log push decisions. |
| `public_origin` | `""` | Origin of your Open WebUI (`https://chat.example.com`). Used to make tap targets absolute. |
| `badge_mode` | `"conversations"` | What the icon badge counts, see below. |

**`badge_mode`**

- `conversations` (default) — one per unread conversation. A chat counts once when it has activity newer than your last read; a channel counts once when it has a new message. The number stays small and matches Open WebUI's own unread marks.
- `messages` — every unread message. Model replies in your chats count one by one, and in channels every message from someone else counts (thread replies too). Tippy-tappy but truer if you like a big number.

## Push and Open WebUI's own settings

The filter reads Open WebUI's own state instead of keeping a second list of preferences:

- **Muted channel** (Mute on a channel → "Muted. Direct @mentions can still notify you.") → no pushes from that channel, whether a person or a model posts, **except a direct @mention of you** (`<@U:<your id>>`), which is pushed just as Open WebUI's own notification does. Unmute the channel to get everything again. The `muted_channel_mentions` valve (`true` by default) turns the mention exception off for a hard mute.
- **Chats** have no mute or notification setting in Open WebUI 0.14, so there is nothing to follow: a chat pushes whenever a model reply finishes for you, unless that device has the app open and visible.
- **Settings → Notifications → "Allow browser notifications for completed responses"** (`ui.notificationEnabled`) is deliberately not read. It switches Open WebUI's own in-app browser and Tether alerts and is off for anyone who never turned it on; the 🔔 bell in the app is this filter's own opt-in, per device.
- **App open and visible on that device** → no push to that device (the page's presence heartbeat, `presence_grace_seconds`).

## How it works

**Subscriptions.** Each device's browser subscription lives in that user's Open WebUI settings as `push_subscriptions`, one entry per `device_id`, newest wins. The page script saves it with `POST /api/v1/users/user/settings/update`.

**Presence.** The page posts a heartbeat every 45 s while visible (`push_presence` in settings). A push is skipped only for the device whose own `device_id` matches and reported within `presence_grace_seconds`. The page also clears presence when it goes hidden or closes, so the grace period is only a fallback for a force-quit or a lost network.

**Badge.** Every push carries `app_badge`, the user's unread count from `_attention_count()`, and `GET /push-badge` (session cookie auth) serves the same number for the page script, which refreshes the badge while the app is on screen. The `badge_mode` valve picks what is counted: `conversations` (default) counts unread chats plus channels with newer messages that the member has not muted; `messages` counts the unread messages themselves. It is per-user, not per-device: reading on one device is corrected on the others by the next push.

**Channel messages from people.** Open WebUI's own `channel.message_posted` webhook event sits behind `ui.enable_user_webhooks`, which is off by default, so the filter wraps `open_webui.routers.channels.send_notification` in-process instead. Sender (unless in `skip_from_users`), muted members (unless the message @mentions them) and `skip_to_users` are excluded; the body is `Name: text`. The wrapper is in-memory: after a container restart it is reinstalled by the first model reply (the filter module is imported then).

**Self-healing assets.** Image updates wipe `/app/build`. `heal_build()` re-copies `push-sw.js` and `push-client.js` into the static folders and re-adds the `<script>` tag to `/app/build/index.html` on the first request after a restart, and the filter also serves `/` itself with the patched index.

**Payload.** One JSON object for both delivery paths: iOS 18.4+ reads the Declarative Web Push part (`web_push: 8030`, `notification.navigate`), everything else the service worker's `notification`, with top-level copies as fallback.

```json
{"web_push": 8030,
 "notification": {"title": "...", "body": "...", "navigate": "https://chat.example.com/c/<id>",
                  "tag": "<chat or channel id>", "silent": false, "app_badge": "3",
                  "data": {"urgent": true}},
 "title": "...", "body": "...", "url": "/c/<id>", "tag": "...", "urgent": false, "app_badge": 3}
```

**Urgent.** A message starting with 🚨, ‼ or ⚠ goes out with `Urgency: high`, a one-hour TTL (15 minutes otherwise), a unique `tag` so it never replaces an earlier notification, and `requireInteraction` + vibrate in the service worker path.

## Limits

- No push to a device that has the app open and in front of the user.
- After a container restart the filter module is imported by the first model reply. That import is what installs the channel-message hook (and, after an image update, restores the static files), so a channel post made before that reply is not pushed. Workarounds: just send a message; or make a scripted model call on boot — `curl` to `POST /api/chat/completions` with an Open WebUI API key and a cheap model does it, and a cron job, systemd timer or home automation can fire that a minute after the container starts; or visit Settings → Admin → Functions in the admin UI, which loads the function modules too.
- Web Push cannot break through iOS Focus or Sleep. A true critical alert needs a native app (e.g. a companion app that can post `interruption-level: critical`).
- iOS ignores `tag`: notifications stack rather than coalescing per conversation.
- Apple may drop a subscription (404/410); the filter then removes it from the user's settings.

## Uninstall

Run `uninstall.py` inside the container:

```sh
docker cp uninstall.py open-webui:/tmp/uninstall.py
docker exec -it open-webui python3 /tmp/uninstall.py
```

It deletes the `owui_web_push` row, `/app/backend/data/push/` (VAPID keys included — pass `--keep-keys` to keep them), `/app/backend/data/pylibs/` (`--keep-pylibs`), the static copies of `push-client.js` / `push-sw.js` and the `<script>` tag in `/app/build/index.html`. `--purge-settings` also removes the `push_subscriptions` and `push_presence` entries from every user's settings.

Restart the open-webui container afterwards: the routes and channel hook live in its memory until then.

## License

MIT, see [../LICENSE](../LICENSE).

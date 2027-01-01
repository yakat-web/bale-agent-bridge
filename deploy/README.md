# Deployment cookbook

Scenario choice: [../docs/SCENARIOS.md](../docs/SCENARIOS.md). This file is
the how: services, containers, Windows, migration, backup, uninstall.

## Environment file (all service scenarios)

`/etc/bale-bridge/bale-bridge.env`, `chmod 600`, owned by the service user.
Never commit it.

```ini
BALE_BOT_TOKEN=<bot token>
BALE_QUEUE_URL=https://gw.example.com/bale-webhook.php
BALE_QUEUE_TOKEN=<queue token, webhook scenarios only>
BALE_CONSOLE_TOKEN=<only if the console binds beyond localhost>
```

## systemd (VPS / home server)

```bash
sudo useradd --system --home /var/lib/bale-bridge bale-bridge
sudo mkdir -p /opt/bale-agent-bridge /etc/bale-bridge /var/lib/bale-bridge
sudo cp -r agent client console /opt/bale-agent-bridge/
sudo cp agent/polling-config.example.json /etc/bale-bridge/polling-config.json
# edit polling-config.json (owner/bot ids, mode); write the env file above
sudo chown -R bale-bridge /var/lib/bale-bridge
sudo cp deploy/bale-polling.service /etc/systemd/system/   # no-host polling
sudo cp deploy/bale-console.service /etc/systemd/system/   # optional console
sudo cp deploy/bale-fastlane.service /etc/systemd/system/  # webhook only
sudo systemctl daemon-reload
sudo systemctl enable --now bale-polling
journalctl -u bale-polling -f   # logs never contain the token
```

Webhook on a VPS instead: serve `webhook/bale-webhook.php` with PHP-FPM
behind your TLS reverse proxy, config + data outside the web root exactly
as on shared hosting (README setup steps 4–5).

**Access logs:** the webhook secret is in the `?s=` query string, so redact
it before it reaches disk. nginx example: define a log format without
`$args`/`$request_uri` for this location, e.g.
`access_log /var/log/nginx/bale.log bale_noquery;` with
`log_format bale_noquery '$remote_addr $time_local $request_method $uri $status';`
Apache: use a `LogFormat` with `%U` instead of `%r`. On shared hosting you
cannot always change the format — then ask the host, restrict log access,
and rotate the webhook secret if logs were exposed.

**Fast lane helper:** defaults to `client/bale_api.py`; Muse/Secure-Vault
deployments set `BALE_API_HELPER=../muse/bale_muse.py` in the env file.

## Docker (polling, outbound-only)

```bash
cp agent/polling-config.example.json deploy/polling-config.json  # fill it in
printf 'BALE_BOT_TOKEN=...\n' > deploy/.env && chmod 600 deploy/.env
docker compose -f deploy/docker-compose.yml up -d
docker compose -f deploy/docker-compose.yml logs -f
```

No inbound port is published; the data volume holds queue/offset/state and
the access lists. The console can run on the host against the same files,
or as a second container sharing the volume (bind localhost, use your VPN
or an authenticated proxy to reach it).

## Windows (home PC, no host)

Polling and the console are plain Python 3; no admin rights needed.

```powershell
py -m pip --version   # any Python 3.10+
$env:BALE_BOT_TOKEN = "<bot token>"   # this session only
py agent\bale_polling.py --config polling-config.json --data-dir bale-bridge-data
```

Run at logon with Task Scheduler (no password stored in the task; set the
token as a *user* environment variable instead):

```powershell
schtasks /Create /TN "BalePolling" /SC ONLOGON /TR "py C:\path\to\bale-agent-bridge\agent\bale_polling.py --config C:\path\to\polling-config.json --data-dir C:\path\to\bale-bridge-data"
```

Stop it from Task Scheduler (End task) or Ctrl+C in its window. The bot
answers only while the PC is on and online — that is the no-host trade-off.

## Migrating receiver

**Polling → webhook:** 1) deploy `bale-webhook.php` + config outside
docroot; 2) `getWebhookInfo` (stop and ask if a webhook you don't own is
set); 3) stop the poller; 4) `setWebhook` to
`https://<host>/bale-webhook.php?s=<webhook_secret>`; 5) send yourself a
message and watch it queue; 6) copy access lists (`auto-chats.json`,
`co-owners.json`, `allowed-users.json`, `blocked.json`) beside the
receiver counter so whitelists/blocks survive. The poller's `offset.json`
is meaningless to the webhook; archive it with the old data dir.

**Webhook → polling:** 1) prepare `polling-config.json` + data dir, copy
the same access-list files into it; 2) `deleteWebhook`; 3) start the
poller (a 409 means the webhook is still set — re-check
`getWebhookInfo`); 4) fetch/ack any leftover webhook queue items before
deleting host data.

## Backup / restore

Back up the data directory (queue, counter, state, offset, access lists,
history, approvals, console drafts/config) and the config files. Secrets
(bot token, webhook secret, queue token) belong in your password manager,
not in the backup archive. Restore = put the files back with the same
ownership/permissions and start the same scenario; a restored
`offset.json` may replay a few updates — dedupe by `update_id` absorbs it.

## Uninstall (per scenario)

- **Polling:** stop the service/task/container, delete the data dir and
  config. Nothing was registered with Bale, so nothing to unset there.
- **Webhook:** `deleteWebhook`, delete `bale-webhook.php` and the data
  directory outside docroot, stop the fast lane.
- **Console:** stop the service; delete `console-drafts.json` /
  `console-config.json` if retiring supervision.
- **Retiring the bot itself:** revoke the token in BotFather. Rotating
  instead: issue a new token, update the env/secret store everywhere
  (poller, console, agent helper), restart; webhook URL/secret are
  unaffected by a token rotation.

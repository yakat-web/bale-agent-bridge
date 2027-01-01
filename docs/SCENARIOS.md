# Scenarios — pick your deployment

[فارسی](SCENARIOS.fa.md) · Modes: [MODES.md](MODES.md) · Console:
[OPERATOR-CONSOLE.md](OPERATOR-CONSOLE.md) · Deploy files:
[../deploy/README.md](../deploy/README.md)

Every combination below uses the same admission policy and the same queue
record shape (`{received_at, admit_reason, is_owner, media, update}`), so
the agent side does not change when the receiver does.

## Receiver options

| # | Scenario | Needs | How updates arrive | Filtering | Best for |
|---|---|---|---|---|---|
| A | **No host — polling** (`agent/bale_polling.py`) | A machine that stays on (home PC, old laptop, Raspberry Pi); no public IP, no domain | Long-poll `getUpdates` outbound | On the agent machine, after arrival | `private`, workable `semi` |
| B | **Shared PHP hosting — webhook** (`webhook/bale-webhook.php`) | Any HTTPS shared host + domain/subdomain | Bale pushes to your URL instantly | On the host, before queueing; strangers cost nothing | `semi` (reference), `public` |
| C | **VPS / container** (polling as a service, or webhook behind your reverse proxy) | A VPS or Docker host | Either of the above, always-on | Either of the above | Any mode, 24/7, console co-hosted |

## Agent options

| Agent runtime | Token handling | Helper |
|---|---|---|
| Muse | Secure Vault custom connector (surrogate credential, never raw) | `muse/bale_muse.py` + `muse/CONNECTOR.example.md` |
| Any other agent / script | `BALE_BOT_TOKEN` environment variable set by the user | `client/bale_api.py`, `client/bale_queue.py` |

## Mode × receiver

| Mode | A: polling (no host) | B: shared-host webhook | C: VPS/container |
|---|---|---|---|
| `private` | ✅ recommended | ✅ | ✅ |
| `semi` | ✅ workable (spam reaches your machine first) | ✅ recommended | ✅ |
| `public` | ❌ not recommended (every stranger's update hits your machine; token lives there) | ✅ recommended (host filters, rate-limits, blocklist before queueing) | ✅ with webhook; ⚠️ polling only with tuned caps |

## Optional pieces (any scenario)

| Piece | What it adds | Needs |
|---|---|---|
| Operator console (`console/bale_console.py`, or a runtime-native build per [OPERATOR-CONSOLE.md](OPERATOR-CONSOLE.md)) | Human supervision: chats, drafts pre-send approval, post-send review, access decisions, send-as-bot | Local data dir; localhost/VPN access |
| Fast lane (`agent/bale_fastlane.py`) | ~1 s approval taps, repeated typing, mode-aware notifications | Webhook queue (`?fetch=1`) |
| Approvals (`agent/bale_approvals.py`) | Owner ✅/❌ for complex group work | Any receiver |
| Per-chat history (`agent/bale_history.py`) | Follow-up context, quoted replies | Any receiver |
| Local STT (`agent/bale_stt.py`, [STT.md](STT.md)) | Offline Persian voice transcription | TinyASR build on agent machine |

## Choosing, in one pass

1. No host and the bot is mostly for you → **A + `private`** (or `semi` if a
   few trusted people/groups join). Start: README "No host? Polling mode".
2. You have (or can get) cheap shared hosting and want groups/strangers
   filtered before they cost anything → **B + `semi`**; go `public` only
   with the preset agent access in [MODES.md](MODES.md).
3. You want it always-on, co-host the console, or run several bots →
   **C**: polling service (`deploy/bale-polling.service` /
   `deploy/docker-compose.yml`) or the PHP receiver behind your proxy.
4. Add the console when a human must supervise; add the fast lane when
   approval taps must feel instant (webhook only).

## Switching receiver later

Polling → webhook: deploy the receiver, `getWebhookInfo`, then
`setWebhook` (polling stops receiving the moment a webhook is set — stop
the poller first so its 409s don't look like an outage). Webhook →
polling: stop nothing on the host yet, `deleteWebhook`, then start the
poller; queued-but-unacked webhook items stay fetchable until you ack or
delete the host data. Full steps: [../deploy/README.md](../deploy/README.md).

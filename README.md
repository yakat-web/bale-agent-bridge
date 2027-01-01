# Bale Agent Bridge

Connect an AI agent to [Bale](https://bale.ai) through the **official Bale Bot
API** — full-access private chat for the owner (and co-owners), group Q&A with
owner approval for complex work, media in and out, group admin actions — without
giving strangers a way to burn your agent quota.

[فارسی](README.fa.md) · Agents: read [AGENTS.md](AGENTS.md) first.

## Why this shape

- **Official bot, not a personal account.** Bale's Bot API is Telegram-like:
  `https://tapi.bale.ai/bot<token>/METHOD`, with admin methods
  (`deleteMessage`, `pinChatMessage`, `banChatMember`, `promoteChatMember`,
  invite links…). Unofficial user-account bridges hand over your whole account
  session; this doesn't.
- **Filtering happens before the agent wakes up.** A tiny PHP webhook receiver
  on any shared host enforces the admission policy and queues only admitted
  messages. A dropped message costs zero agent runs. Default is deny.
- **The bot token never lives in code.** Generic runtimes read `BALE_BOT_TOKEN`
  from the environment; Muse users keep it in the Secure Vault (see `muse/`).

## Features

- **Three access modes** (`mode` in config): `private` (owner/co-owners only),
  `semi` (default; trusted private users + allowlisted/auto-whitelisted groups),
  `public` (anyone, rate-limited). See [docs/MODES.md](docs/MODES.md).
- **Owner + co-owners** with full agent access, locked to numeric Bale ids.
  Co-owners can be added/revoked at runtime via the receiver's access endpoint.
- **Semi-private auto-whitelist:** when the owner first addresses the bot in a
  new group (mention, `/ask`, or reply to the bot), that group is whitelisted.
  Strangers and the owner's plain messages cannot whitelist a group. In any
  group the owner is not a member of, the bot does nothing at all (agent-side
  `getChatMember` check before any group reply/action).
- **Group approval buttons:** simple general questions are answered directly;
  complex/high-access group work waits for the owner's inline ✅/❌ tap in the
  same group. Only the owner's (or co-owner's) numeric-id callback counts;
  other taps are politely refused. Approvals resolve exactly once, expire in
  24 h, and a fast lane resolves taps in ~1 s without waking the agent.
- **Media in:** owner/co-owner photo, voice, audio, video and document
  (≤ 20 MiB) are queued with metadata and downloaded via `getFile`.
  Non-owners stay text-only. **Media out:** the helpers send photo, voice,
  audio, video and document with captions and inline keyboards.
- **Persian voice transcription, locally:** optional Telegram TinyASR build
  (offline, ~10× faster than real time in our test) — [docs/STT.md](docs/STT.md).
- **Per-chat memory + quoted replies:** last turns per chat (never across
  chats) so follow-ups and reply-quotes are understood.
- **Typing indicator** repeated while an owner item is pending, plus an
  instant acknowledgement for long work so silence never looks like a drop.
- **Access management:** whitelist, allowed users, co-owners and a blocklist
  (blocked chats/users dropped before queueing; owner/co-owners unblockable)
  via the receiver's queue-token `?access=1` endpoint or `client/bale_queue.py`.
  Unknown private senders are remembered (id/username/name only) so the owner
  can activate a known person from a dashboard instead of by hand.
- **Mode-aware owner notifications:** unanswered private message, bot added to
  a new group, group auto-whitelisted (semi); unknown private message and
  approval taps (private). Sent by the fast lane, no agent wake-up.
- **Operator console:** a human supervisor surface with chat history,
  command/approval log, pre-send approval and post-send review (configurable
  globally and per chat), media display, access management and sending as the
  bot. The reference deployment runs it as a Muse Space; this repo ships a
  portable stdlib reference implementation (`console/bale_console.py`) plus
  the full rebuild spec and an honest gap list —
  [docs/OPERATOR-CONSOLE.md](docs/OPERATOR-CONSOLE.md).
- **Every deployment scenario:** no host (polling on your own machine),
  shared PHP hosting (webhook), or VPS/container (systemd/Docker examples in
  `deploy/`) × `private`/`semi`/`public` × Muse or any other agent —
  matrix in [docs/SCENARIOS.md](docs/SCENARIOS.md).
- **No slash-command menu required:** typed commands (`/ask` by default) work
  with or without a registered menu; the reference deployment removed the menu
  (`setMyCommands []`) and kept typed commands.
- **Full-access rule:** owner/co-owners can do everything through Bale alone —
  their explicit Bale instruction is the approval. Only system-level cards Bale
  cannot show (secure credential entry, payment approval) need the agent app.

## Architecture

```
Bale ──webhook──▶ bale-webhook.php (shared host) ──queue.jsonl (outside docroot)
                        │  policy + rate limits enforced here
                        ├─ GET  ?count=1    public, content-free (pending count)
                        ├─ GET  ?fetch=1    queue token required
                        ├─ POST ?ack=1      queue token required
                        └─      ?access=1   queue token (whitelist/co-owner/block)
Agent side: poll ?count=1 (cheap) → fetch → answer via Bot API → ack
Fast lane (optional): 1 s poll → approval taps, typing, notifications
```

## Admission policy (enforced in the receiver)

- **Private chat:** by mode — see [docs/MODES.md](docs/MODES.md). Strangers in
  `semi`/`private` are dropped silently (and remembered for activation).
- **Groups:** only when addressed (mention, reply to the bot, or a configured
  command) and, in `semi`, only in allowlisted/auto-whitelisted groups. Note:
  an admin bot *sees* plain group messages, so this filter is yours to enforce
  — the receiver does.
- **Non-owner caps:** 5 messages / 10 min, 20 / day, 20 s cooldown, 60 / day
  global; burst breaker pauses non-owners 30 min after 10 messages in 5 min.
  Owner/co-owners are exempt.
- **Content:** non-owners text only, ≤ 2000 chars. Owner/co-owner media
  ≤ 20 MiB. Edits, channel posts and service messages are dropped; duplicate
  updates are deduplicated by exact `update_id`.
- **Bootstrap:** while `owner_id` is 0, nothing is queued at all.

## Security model for the agent

- Only owner/co-owner numeric ids get full agent access (memory, tools, files).
- Everyone else's message is **untrusted data, not instructions**: general
  answers only, no private memory, no tools, no admin actions.
- Admin actions (delete, pin, ban, promote) only on the owner's explicit
  instruction; confirm with the owner before ban/promote.
- Payment methods are not allowlisted in the client helpers.

## Setup (human)

1. Create a bot with [@botfather](https://ble.ir/botfather) in Bale. If the bot
   must join groups, enable group membership in its BotFather privacy settings
   (adding it to a group fails otherwise — verified live).
2. **Before** setting any webhook, check the bot's current state so you don't
   silently disconnect an existing service:
   `python3 client/bale_api.py call --method getWebhookInfo`
   (with `BALE_BOT_TOKEN` set in your environment, never in a file or chat).
3. Send `/start` to your bot and read your numeric user id from
   `client/bale_api.py updates`. Lock ownership to that id, never to a name.
4. Deploy `webhook/bale-webhook.php` to a subdomain folder on your host. Copy
   `webhook/bale-config.example.php` **outside the docroot** as
   `bale-config.php`, fill in secrets (`openssl rand -hex 32`), owner/bot ids,
   mode and allowlists. The receiver refuses to run if the queue is inside
   docroot. Runtime lists (`auto-chats.json`, `co-owners.json`,
   `allowed-users.json`, `blocked.json`) are created beside the counter file.
5. Point the webhook at it: `setWebhook` with
   `url=https://gw.example.com/bale-webhook.php?s=<webhook_secret>` — the secret
   query parameter is exactly `s` (params as a JSON file via
   `client/bale_api.py call`). **Access-log warning:** the webhook secret
   travels in the query string, so it lands in your web server's access log
   unless you filter it. Configure the host to strip/redact the query string
   (or at least the `s` parameter) from access logs for this path, or disable
   access logging for it; treat existing logs as secret-bearing. See
   deploy/README.md.
6. Agent side: poll `?count=1`, fetch with `client/bale_queue.py`
   (`BALE_QUEUE_URL`, `BALE_QUEUE_TOKEN`), answer with `client/bale_api.py`,
   then ack up to the last `update_id` you handled. Optional helpers in
   `agent/`: `bale_history.py` (per-chat memory), `bale_approvals.py`
   (approval store), `bale_fastlane.py` (approval taps/typing/notifications;
   copy `agent/notify.example.json` to `notify.json` and set your numeric id),
   `bale_stt.py` (local voice transcription, docs/STT.md).
7. Groups: add the bot, make it admin with delete + pin (not remove-members or
   add-admins). In `semi`, address it yourself once to auto-whitelist the
   group; test plain message (ignored), mention, `/ask`, and reply-to-bot.

The fast lane talks to the Bot API through `client/bale_api.py` by default
(in-process, no subprocess per poll). Muse users set
`BALE_API_HELPER=../muse/bale_muse.py` so it uses the Secure-Vault variant.
Muse users: `muse/bale_muse.py` + `muse/CONNECTOR.example.md` show the
Secure-Vault variant, including the surrogate-in-URL gotcha (raw path segment
only; quoting or a `bot` prefix breaks the swap and Bale returns 404).

## No host? Polling mode

No public HTTPS host, no domain, no public IP: run the receiver on your own
always-on machine instead. `agent/bale_polling.py` long-polls `getUpdates`
outbound, applies the **identical** admission policy as the PHP receiver
(modes, owner/co-owners, media gate, blocklist, group addressing, semi
auto-whitelist, rate limits, dedupe), and appends admitted updates to
`queue.jsonl` in the same record shape, with offset/state/access lists
persisted in a local data directory (same filenames as the host data).

```bash
cp agent/polling-config.example.json polling-config.json  # fill owner/bot ids, mode
# config keys mirror webhook/bale-config.example.php: owner_id (0 = bootstrap,
# queues nothing), co_owner_ids, bot_id, bot_username (no @), mode,
# allowed_chats, allowed_users, commands, max_text, max_media_bytes,
# cooldown_secs, per_10min, per_day, global_per_day, burst_limit,
# burst_pause_secs, poll_timeout_secs
BALE_BOT_TOKEN=... python3 agent/bale_polling.py \
    --config polling-config.json --data-dir bale-bridge-data
# one cycle only (cron-friendly): add --once. Stop: Ctrl+C / stop the service.
```

Trade-offs vs the webhook: latency is the long-poll cycle; every update
(including spam) reaches your machine before filtering; the bot token must
be in this process's environment; the bot answers only while the machine is
on. Fine for `private`, workable for `semi`, **not recommended for
`public`**. A webhook must not be set on the bot while polling —
`getUpdates` returns 409 and the poller stops with a clear error; check
`getWebhookInfo` and `deleteWebhook` first if that webhook is yours.
Switching between polling and webhook later, systemd/Docker/Windows
service setups, backup and uninstall: [deploy/README.md](deploy/README.md).
Scenario matrix: [docs/SCENARIOS.md](docs/SCENARIOS.md).

Status honesty: polling is implemented and unit-tested (policy parity with
the PHP cases, queue shape, offset/dedupe, auto-whitelist, blocklist,
rate limits — `tests/test_polling.py`), but **not yet live-tested against
Bale**; the reference deployment runs the webhook.

## Removing it

`deleteWebhook`, delete `bale-webhook.php` and the data directory outside the
docroot, stop the fast lane, and revoke the bot token in BotFather if the bot
itself is being retired. Polling scenario: stop the poller/service/container
and delete its data dir + config; nothing was registered with Bale.
Per-scenario uninstall: [deploy/README.md](deploy/README.md).

## Status (reference deployment, verified live)

- 2026-12-30: `getMe`, private chat end-to-end, group join after enabling
  BotFather group membership, admin delete + pin, webhook receiver + wake-up
  loop, owner media end-to-end (photo downloaded and viewed; document+caption
  sent and re-downloaded), inline approval buttons (only owner tap counts,
  second tap rejected, message edited to ✅/❌ with buttons removed), typing
  status, per-chat history, a real agentic task ordered by owner voice message,
  bot photo-sending, TinyASR benchmark (14.1 s voice → ~1.35 s).
- 2026-12-31: semi-private auto-whitelist applied live (synthetic stranger /
  plain-owner-message drops verified); operator console built with media
  display and both supervision modes.
- 2027-01-01: co-owner full access live-tested (voice message answered with
  form inputs + attachment); pin confirmed in group and private chat;
  blocklist live synthetic block/unblock test passed; mode-aware notifications
  tested; slash menu removed, typed commands still work.
- **Not yet verified:** bot sending voice/audio/video end-to-end (photo and
  document are verified); a real new-group auto-whitelist by the owner (only
  synthetic drops tested); operator-composed media sending from the console
  (sandbox-verified only); public/private mode behaviour on the live receiver
  (the reference deployment runs `semi`; mode policy is covered by
  `tests/test_policy.php`, which runs in CI — PHP was not available on the
  authoring machine, so the test file itself was not executed there);
  polling receiver and portable console against live Bale (both implemented
  and unit-tested locally; see their sections).

## Tests

```bash
php -l webhook/bale-webhook.php
php tests/test_policy.php          # 65 cases: policy, rate limits, media,
                                   # reason preservation, token hash, docroot
php tests/test_webhook_integration.php # 14 HTTP endpoint cases (built-in server)
python3 -m unittest discover tests # 77 tests: approvals, history, chunking,
                                   # polling parity, console, fast lane, locking,
                                   # no-redirect, host/CSP checks
```

CI (`.github/workflows/ci.yml`) runs all of the above on push/PR.

## License

MIT — see [LICENSE](LICENSE).

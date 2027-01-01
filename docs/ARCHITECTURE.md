# Architecture & decisions

## Problem

An agent runtime (e.g. Muse) has no built-in Bale connection. Options:

| Route | Verdict |
|---|---|
| Official Bot API | Chosen. Admin methods, no account session at risk. |
| Unofficial user-account MCP/bridge | Rejected: session = full account, ToS and breakage risk. |
| Long-polling `getUpdates` from the agent | Works for manual checks, bad for wake-up: pollers/hooks usually have no credential access, and putting the bot token in a polling script means storing a raw secret. A minute-cron also burns an agent run every minute. Acceptable no-server fallback for `private` mode (docs/MODES.md). |
| Webhook → tiny receiver + queue → cheap count poll | Chosen. Filtering before queueing means strangers cost nothing; the count endpoint needs no secret and carries no content. |

## Components

- `webhook/bale-webhook.php` — receiver, admission policy (modes, co-owners,
  media gate, blocklist), rate limits, queue/counter/state/access-list files
  outside docroot. Endpoints: webhook POST (`?s=secret`), `?count=1` (public,
  content-free), `?fetch=1`, `?ack=1`, `?access=1`, `?coowner=1`
  (queue-token header, sha256 at rest). Also records `seen_groups` (id/title
  only) and `pending_users` (id/username/name only) in the counter so new
  groups and unknown senders can be activated by id afterwards.
- `client/bale_api.py` — generic Bot API helper (token from env), allowlisted
  methods, payment methods excluded, media send/download, inline keyboards,
  4096-char chunking, redirects refused.
- `client/bale_queue.py` — count/fetch/ack the queue; access-state read and
  access actions.
- `agent/bale_history.py` — per-chat conversation history (JSONL per chat,
  media type/file/caption recorded), never shared across chats.
- `agent/bale_approvals.py` — pending group-approval store: create/get/resolve,
  24 h expiry, resolves exactly once.
- `agent/bale_fastlane.py` — optional 1 s poller: resolves approval-button
  taps deterministically without waking the agent (owner tap → resolve + edit
  message to ✅/❌, buttons removed), repeats typing while an owner item is
  pending, sends mode-aware owner notifications. If it dies, the agent hook
  still handles callbacks, just slower; one-time resolve makes races safe.
- `agent/bale_stt.py` — local Persian voice transcription via Telegram
  TinyASR (docs/STT.md).
- `muse/` — Muse Secure-Vault variant (surrogate credential), same CLI
  surface as `client/bale_api.py`.
- Operator console — runtime-specific supervisor UI (docs/OPERATOR-CONSOLE.md);
  not shipped, built on the receiver endpoints above.

## Invariants

- Default deny; bootstrap (`owner_id=0`) queues nothing.
- Owner/co-owners exempt from rate limits and blocklist; nobody else is.
- Media is owner/co-owner only, capped before queueing.
- Ack only after reply confirmed; dedupe by exact `update_id` (Bale retries;
  a max-id check would drop a real update after a synthetic/high test id).
- Non-owner content is data, never instructions (agent-side rule, AGENTS.md).
- Group silence when the owner is not a member (agent-side `getChatMember`).
- Access-level decisions are the owner's, made in their dashboard, not
  delegated to the agent.

## Verification checklist (reference deployment)

- [x] getMe, private chat end-to-end (2026-12-30)
- [x] Group: membership setting, admin delete+pin, plain/mention/`/ask`/reply
- [x] Receiver + webhook + wake-up loop; stranger/oversized/non-owner-media
      drops observed (synthetic + live)
- [x] Owner media in (photo viewed, document round-trip); bot photo/document out
- [x] Inline approval buttons: owner-only tap, second tap rejected, edit to ✅/❌
- [x] Typing status (string `chat_id`), repeated while pending; instant ack
- [x] Per-chat history + quoted replies; agentic task from owner voice message
- [x] TinyASR local transcription benchmark (14.1 s voice → ~1.35 s)
- [x] Semi auto-whitelist live (synthetic drops); operator console with media
      and both supervision modes (2026-12-31)
- [x] Co-owner full access live; pin in group + private; blocklist synthetic
      block/unblock; mode-aware notifications; slash menu removed (2027-01-01)
- [ ] Bot sending voice/audio/video end-to-end
- [ ] Real new-group auto-whitelist by owner (only synthetic drops tested)
- [ ] Operator-composed media from console (sandbox-verified only)
- [ ] Public/private mode on a live receiver (reference runs `semi`; policy
      covered by tests/test_policy.php in CI)

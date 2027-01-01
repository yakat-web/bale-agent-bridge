# Operator console (design)

A human supervisor surface over the bridge: see every chat, review what the
agent did, correct mistakes, and send as the bot. In the reference deployment
this is a Muse Space (Persian RTL, phone-first). This repo ships a portable
reference implementation (`console/bale_console.py`, stdlib only) plus this
design contract, so another agent/runtime can rebuild the full console on the
receiver endpoints (`?fetch=1`, `?access=1`) plus the agent-side history
store. Gaps between the reference implementation and the Space are listed
honestly at the end.

## What it shows

- Chat list (compact rows, search, tags with filter: all / untagged / tag with
  count; tags are created/coloured/attached/removed by the operator, never
  auto-assigned) and conversation view with Jalali day separators, message
  order/preview by real Bale timestamp.
- Media in and out: photo previews, voice/audio players with durations, video
  player, downloadable documents, captions/transcripts underneath; a media
  badge when a legacy file is missing.
- Command/approval log (what was asked, what was approved, by whom).
- Access management in Settings: open/close conversation per group,
  approve/reject special access, revoke co-owner, whitelist add/remove,
  blocked chats/users section (owner/co-owners unblockable).
- Pending access-request cards: the owner chooses **full access / allowed chat
  only / block / reject** per request. These decisions are the owner's own,
  made in the dashboard — never delegated to the agent. Full-access people
  never appear as pending. @username entry auto-resolves the numeric id from
  the known directory and shows it before applying; unknown people must message
  the bot first (Bale `getChat` by @username can 404).

## Supervision modes (both, configurable)

Configurable globally and per chat; the agent reads the chat's mode before
replying.

- **Pre-send approval:** the agent submits a draft (text or media with caption)
  instead of sending; the operator approves, edits, or rejects it in the
  console; approved drafts are dispatched as the bot.
- **Post-send review:** the agent sends normally; history registers in the
  console near-simultaneously (hourly sync only catches misses); the operator
  can flag a problem and send a correction/follow-up. Unreviewed counters count
  only in this mode.

The operator can also compose and send as the bot directly (text and media
with captions) through the console outbox.

## Hard UX rules (learned from owner testing)

- **Never full-page refresh, in any state.** A new chat adds its row, a new
  message adds its bubble, another chat patches only its row. Scroll position,
  typing, and voice playback are never disturbed.
- Compact rows (≥8 chats above the fold on a phone), full names not ids,
  designed empty states, search, 44 px touch targets, RTL-correct chrome.
- Media must render — a text-only console fails the lived test.
- Speed is a feature: register incoming messages and replies in the console
  immediately, not via a minutes-later background sync.

## Verification status (reference deployment)

Built 2026-12-31; media display and direct registration added the same day
after owner complaints; access management, tags, notifications-by-mode and
blocking added 2027-01-01; UX audit fixes (compact 57 px rows, RTL, contrast,
search/empty states, white-space scroll fix) built 2027-01-01. Operator media
sending is sandbox-verified only; some widths (320/768/1024) and dark mode were
not screenshot-verified; owner's final check was pending at documentation time.

## Reference implementation in this repo

`console/bale_console.py` — dependency-free Python stdlib server + one
embedded page, so the console is an option in every scenario (polling,
shared-host webhook with local history, VPS/container), not only in
runtimes that can host a Space:

```bash
python3 console/bale_console.py --data-dir bale-bridge-data \
    --history-dir agent/history --approvals-file agent/approvals.json
# agent side, pre-send supervision: submit a draft instead of sending
python3 console/bale_console.py submit-draft --chat-id <id> --text-file draft.txt
```

What it does: compact chat rows with search; conversation view from the
per-chat history JSONL (media shown as type/caption badge); pending queue
items; group approvals list; pre-send drafts with approve / edit / reject
(approved drafts dispatch as the bot when `BALE_BOT_TOKEN` is set, and say
so honestly when it is not); compose-and-send as the bot; pending
access-request cards with the owner's four choices; access state read from
and written to the same files the receivers read (`auto-chats.json`,
`co-owners.json`, `allowed-users.json`, `blocked.json`, `counter.json`
`pending_users`); supervision mode global + per chat persisted to
`console-config.json`; page polls state every 3 s and re-renders only on
change, never disturbing the composer (no full-page refresh). Binds
127.0.0.1 by default; any wider bind requires `BALE_CONSOLE_TOKEN`.
Pure logic (access actions, pending choices, draft resolution, supervision
resolution, chat listing) is unit-tested in `tests/test_console.py`; the
server was smoke-tested locally, not against live Bale.

### Gaps vs the reference Space console (honest list)

- No chat tags/filter, no Jalali day separators (timestamps are raw), no
  @username directory resolution, no per-chat supervision UI control
  (config file + API only; global mode has a UI control).
- Media renders as type/caption badges, not inline photo/voice/video
  players; no operator media upload/compose (text only).
- No live registration hook: it reads history/queue files on poll, so
  freshness depends on the agent writing history promptly.
- Single-operator token auth only; no multi-user roles/audit log.
- RTL Persian chrome, but not screenshot-verified at phone widths.

## Rebuild spec (for another agent/runtime)

Data model: chats keyed by numeric chat id (history JSONL per chat:
`{ts, role, name, text, media?{type,file,caption}}`); queue items
`{received_at, admit_reason, is_owner, media, update}`; approvals
`{id, chat_id, requester, task, access, status, created_at}` resolving
exactly once; drafts `{id, chat_id, text, media, status, created_at}`
resolving exactly once; access lists as above; supervision config
`{global_mode, per_chat{chat_id: mode}}` with modes
`pre_send | post_send | off`, per-chat overriding global; pending requests
from `pending_users` (id/username/name only — never message content).

Screens: (1) chat list — compact rows (≥8 above the fold on a phone),
search, unread/pending counters that respect supervision mode; (2)
conversation — real timestamps, media players/previews, captions and
transcripts under media, quoted-reply context; (3) review queue — drafts
(pre-send) and unreviewed sent items (post-send) with approve/edit/reject
and flag/correction; (4) access — pending cards (full / allowed / block /
reject, owner's own decision), whitelist, co-owners, allowed users,
blocklist (owner/co-owners unblockable and never pending), group
open/close; (5) settings — supervision global + per chat, notifications
by mode. Compose-as-bot from the conversation screen (text + media).

Rules that must survive any rebuild: never full-page refresh in any state
(patch the changed row/bubble only; preserve scroll, typing, voice
playback); full names not ids; designed empty states; 44 px targets;
media must render; access decisions are the owner's, never the agent's;
the bot token never reaches the browser.

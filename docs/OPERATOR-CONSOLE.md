# Operator console (design)

A human supervisor surface over the bridge: see every chat, review what the
agent did, correct mistakes, and send as the bot. In the reference deployment
this is a Muse Space (Persian RTL, phone-first); the console code itself is
runtime-specific and **not shipped in this repo**. This document is the design
contract so another agent/runtime can rebuild it on the receiver endpoints
(`?fetch=1`, `?access=1`) plus the agent-side history store.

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

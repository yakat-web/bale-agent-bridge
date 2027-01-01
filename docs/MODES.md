# Access modes / حالت‌های دسترسی

Set `mode` in `bale-config.php`. Policy is enforced in the receiver before
queueing, so dropped messages never wake the agent. Owner and co-owners have
full access in every mode; media is owner/co-owner only in every mode; blocked
chats/users are dropped in every mode (owner/co-owners unblockable).

| Mode | Private chat | Groups | Who can talk |
|---|---|---|---|
| `private` | owner + co-owners only | none | only full-access people |
| `semi` (default) | owner/co-owners + `allowed_users` | allowlisted + auto-whitelisted, when addressed | full-access fully; trusted privately; group members with approval for complex work |
| `public` | anyone (text, rate-limited) | any group, when addressed | everyone, within the preset agent access below |

## Semi auto-whitelist

No manual group list needed. When the **owner or a co-owner** addresses the bot
in a new group (mention, `/ask`, or reply to the bot), that group is recorded
in `auto_file` and works from then on. Strangers cannot whitelist a group, and
the owner's plain (unaddressed) messages do not whitelist either. Before
answering in any group, the agent still verifies the owner is a member
(`getChatMember`); if not, it stays silent and does nothing at all.

## Public preset agent access

Public mode is only safe with a preset, enforced agent-side: general answers
only by default — no private memory, files, tools, or admin actions for
non-owners; complex/high-access requests need the owner's in-group approval
button. Rate limits in the receiver (per-user, global, burst breaker) and the
blocklist are the cost/abuse guard; tune them before going public.

## Notifications by mode

- `semi`: unanswered private message, bot added to a new group, group
  auto-whitelisted.
- `private`: unknown private message and approval taps only.
- Sent by the fast lane (`agent/bale_fastlane.py` + `notify.json`), no agent
  wake-up.

## Server or not?

- **Webhook receiver (this repo):** needs any public HTTPS host — shared
  hosting is enough; no VPS. Instant delivery, policy filtering before the
  agent wakes, auto-whitelist/access state on the host.
- **Polling (`getUpdates` from the agent machine):** no server at all. The
  agent polls Bale directly on a timer; latency = poll interval, and every
  update (including spam) reaches the agent machine before filtering, so
  public mode costs more and reacts slower. Fine for `private`, workable for
  `semi`, not recommended for `public`.

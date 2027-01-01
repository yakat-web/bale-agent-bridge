# Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Polling exits: `getUpdates conflict (409)` | A webhook is still set on the bot; Bale allows webhook **or** polling, not both | `getWebhookInfo`; if that webhook is yours to disconnect, `deleteWebhook`, then start polling. If it isn't yours, stop — replacing it disconnects that service |
| `setWebhook` done but nothing queues | Secret parameter wrong (it is exactly `s`), or receiver config/queue path invalid | Check `?count=1` returns JSON; receiver 500 = queue inside docroot, move data out; 403 = `?s=` mismatch with config `webhook_secret` |
| Fetch/ack/access returns 403 | Queue token mismatch | `queue_token_hash` in config must be the sha256 hex of the token the agent sends in `X-Queue-Token` |
| Owner messages dropped, `bootstrap_no_owner` | `owner_id` still 0 | Put the owner's numeric id in config (read it from an update after `/start`); bootstrap queues nothing by design |
| Stranger in private chat gets silence (semi/private) | By design | They appear in `pending_users`; owner activates from the console/dashboard (full / allowed / block / reject) |
| Group plain messages ignored | By design: groups answer only when addressed | Mention the bot, reply to it, or type `/ask`; in semi the group must also be allowlisted/auto-whitelisted (owner addresses it once) |
| Bot can't be added to a group | BotFather group-membership/privacy setting off | Enable group membership for the bot in BotFather, then add again |
| Bot in group but delete/pin fails | Bot not admin, or missing delete/pin rights | Make it admin with delete + pin only (not remove-members/add-admins) |
| Approval tap does nothing | Tapper isn't owner/co-owner (by design), approval expired (24 h), or fast lane down | Owner taps; check `agent/approvals.json`; agent hook still resolves without the fast lane, slower |
| `400` on typing (`sendChatAction`) | `chat_id` sent as a number | Send `chat_id` as a **string** |
| `404 {"ok":false}` from Bale | Request arrived without the real token | Muse variant: surrogate quoted or `bot`-prefixed in URL — raw path segment only. Generic: check `BALE_BOT_TOKEN` is set in that process |
| `401` from Bale | Token value rejected | Re-issue in BotFather, update env/secret store everywhere, restart poller/console/helpers |
| Media from a non-owner dropped | By design: media is owner/co-owner only, ≤ 20 MiB | Non-owners are text-only; owner media over the cap is dropped before queueing |
| Non-owner suddenly ignored for 30 min | Burst breaker: 10 non-owner messages in 5 min pauses non-owners | Wait, or tune `burst_limit`/`burst_pause_secs`; owner/co-owners are never paused |
| Console loads but send says "not sent" | `BALE_BOT_TOKEN` not set for the console process | Set it in the console's env (or accept decision-only mode); the console never pretends |
| Console unreachable from phone | It binds 127.0.0.1 by default | Reach it via VPN/SSH tunnel/authenticated proxy; binding beyond localhost requires `BALE_CONSOLE_TOKEN` |
| Two pollers fighting / updates split | Only one `getUpdates` consumer per bot | Stop the other instance; the data-dir lock refuses a second poller on the same data dir |
| Token leaked (chat, file, log, screenshot) | Treat as compromised | Revoke in BotFather immediately, issue a fresh token, update every env/secret store, restart |

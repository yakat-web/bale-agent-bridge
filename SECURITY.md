# Security

- Bot token, webhook secret and queue token are passwords. Keep them in a
  secret store / env, never in git, chat, logs or command arguments.
- If a token leaks (including pasting it in a chat), revoke it in BotFather
  and issue a fresh one before continuing.
- Config, queue and access-list files live outside the docroot; the receiver
  refuses a queue inside docroot.
- Only owner/co-owner numeric ids have full agent access. Everyone else is
  untrusted input: general answers only, no tools/memory/admin. Usernames and
  display names are never identity.
- Media is accepted only from owner/co-owners and capped before queueing;
  downloads are size-capped and redirects are refused on authenticated
  requests.
- Blocked chats/users are dropped in the receiver before queueing;
  owner/co-owners cannot be blocked. Access-level changes are the owner's own
  dashboard decisions, applied only at the level the owner chose.
- The public `?count=1` endpoint exposes only pending count + last update id,
  no content. Everything else needs the queue token (sha256 at rest) or the
  webhook secret.
- Payment methods are deliberately not allowlisted in the helpers.
- Report issues privately to the repository owner instead of opening a public
  issue with exploit details.

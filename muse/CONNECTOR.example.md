# Bale (Muse custom connector example)

Register the bot token through Muse's secure API-access flow — never in
chat or files — with:

```json
{
  "provider": "bale",
  "auth_scheme": "api_key",
  "placement": "url_path_segment:/{}",
  "api_hosts": ["tapi.bale.ai"]
}
```

Then `muse/bale_muse.py` (rename `CREDENTIAL` to your connector id) calls the
Bot API with the credential surrogate. Critical gotcha, verified live
2026-12-30: the surrogate must stay **unquoted as one whole path segment** —
`https://tapi.bale.ai/<surrogate>/<method>`. Percent-encoding its colon, or
adding a `bot` prefix before it, stops the runtime swap and Bale returns
`404 {"ok":false}` unauthenticated. The raw segment form returns 200.

Prove access with a harmless read before any change, and check
`getWebhookInfo` before `setWebhook` so an existing service is never
disconnected silently. Keep redirects disabled on authenticated requests.

The helper has the same CLI as `client/bale_api.py` (`me`, `updates`, `send`
with `--reply-to`/`--keyboard-file`, `download`, `send-media`, `call`).
Media download uses `https://tapi.bale.ai/file/<surrogate>/<file_path>` — same
raw-segment rule. Payment methods are not allowlisted.

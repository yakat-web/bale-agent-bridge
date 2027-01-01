<?php
// Copy OUTSIDE the docroot as bale-config.php and fill in real values.
// Never commit the real file. Generate secrets with: openssl rand -hex 32
// queue_token_hash is hash('sha256', <queue token you keep agent-side>),
// i.e. the raw sha256 hex digest (an optional 'sha256:' prefix is accepted)
return [
    'webhook_secret'   => 'CHANGE-ME-long-random-secret',
    'queue_token_hash' => 'CHANGE-ME-sha256-hex-of-queue-token',
    'queue_file'       => '/home/USER/bale-bridge-data/queue.jsonl',
    'counter_file'     => '/home/USER/bale-bridge-data/counter.json',
    'state_file'       => '/home/USER/bale-bridge-data/state.json',
    'owner_id'         => 0,          // your numeric Bale user id; 0 = bootstrap, queues nothing
    'co_owner_ids'     => [],         // extra full-access numeric ids (or manage via ?access=1)
    'bot_id'           => 0,          // numeric bot id from getMe
    'bot_username'     => 'your_bot', // without @
    'mode'             => 'semi',     // private | semi | public (see docs/MODES.md)
    'auto_file'        => '/home/USER/bale-bridge-data/auto-chats.json', // semi: groups the owner auto-whitelisted
    'allowed_chats'    => [],         // group chat ids the bot may answer in (semi; optional with auto-whitelist)
    'allowed_users'    => [],         // extra trusted user ids for private chat (semi)
    'commands'         => ['ask'],    // group commands that address the bot (typed; menu optional)
    'max_text'         => 2000,       // non-owner text cap (chars)
    'max_media_bytes'  => 20971520,   // owner/co-owner media cap (20 MiB, Bale getFile limit)
    'cooldown_secs'    => 20,
    'per_10min'        => 5,
    'per_day'          => 20,
    'global_per_day'   => 60,
    'burst_limit'      => 10,
    'burst_pause_secs' => 1800,
];

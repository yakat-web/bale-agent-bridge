<?php
// Bale webhook receiver + tiny queue. Deploy only with bale-config.php
// (generated at deploy time, never committed) returning:
//   ['webhook_secret' => '...',
//    'queue_token_hash' => '<sha256 hex of the queue token>',
//    'queue_file' => '/absolute/path/outside/docroot/queue.jsonl',
//    'counter_file' => '/absolute/path/outside/docroot/counter.json',
//    'state_file' => '/absolute/path/outside/docroot/state.json',
//    'owner_id' => 123456, 'bot_id' => 789, 'bot_username' => 'name_bot',
//    'allowed_chats' => [-100123], 'allowed_users' => []]
// Policy is enforced HERE, before queueing, so a stranger's message never
// wakes the agent and costs nothing. Default is deny: with owner_id unset
// (bootstrap) nothing is queued at all. Access modes (config 'mode'):
// private | semi (default) | public -- see docs/MODES.md. Owner and
// co-owners (config 'co_owner_ids' or co-owners.json beside the counter)
// have full access; media is owner/co-owner only; blocked chats/users
// (blocked.json) are dropped before queueing.
// The public ?count=1 endpoint exposes only pending count + last update id,
// so an agent-side poller/hook can poll it without any secret. Message
// content is only returned to a caller presenting the queue token.
// Queue-token endpoints: ?fetch=1, ?ack=1, ?access=1 (whitelist / co-owner /
// allowed-user / block management), ?coowner=1 (activate a co-owner).
// queue_token_hash is the raw sha256 hex digest; an optional 'sha256:'
// prefix is also accepted for robustness (see queue_token_hash_matches()).

declare(strict_types=1);
header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');

// Lexically normalize a path (no filesystem access): forward slashes, no
// trailing slash, '.'/'..' segments resolved. Pure, for unit tests.
function normalize_path(string $path): string {
    $path = str_replace('\\', '/', $path);
    $isAbsolute = str_starts_with($path, '/');
    $parts = [];
    foreach (explode('/', $path) as $part) {
        if ($part === '' || $part === '.') continue;
        if ($part === '..') {
            if ($parts !== [] && end($parts) !== '..') array_pop($parts);
            elseif (!$isAbsolute) $parts[] = '..';
            continue;
        }
        $parts[] = $part;
    }
    $normalized = implode('/', $parts);
    if ($isAbsolute) $normalized = '/' . $normalized;
    return $normalized === '' ? ($isAbsolute ? '/' : '.') : $normalized;
}

// True when $path is $dir itself or inside it. Separator-aware, so a
// sibling sharing a name prefix (/var/www/gw-data vs /var/www/gw) is NOT
// inside. Pure, for unit tests.
function path_within_dir(string $path, string $dir): bool {
    $path = normalize_path($path);
    $dir = normalize_path($dir);
    if ($path === $dir) return true;
    if ($dir === '/') return str_starts_with($path, '/');
    return str_starts_with($path, $dir . '/');
}

// Stored hash is the raw sha256 hex digest; an optional 'sha256:' prefix
// (and either hex case) is accepted. Comparison stays constant-time.
function queue_token_hash_matches(string $storedHash, string $given): bool {
    $storedHash = trim($storedHash);
    if (stripos($storedHash, 'sha256:') === 0) {
        $storedHash = trim(substr($storedHash, 7));
    }
    return $given !== '' && $storedHash !== ''
        && hash_equals(strtolower($storedHash), hash('sha256', $given));
}

// The queue record's admit_reason must keep the specific policy reason
// (e.g. group_auto_whitelist, which the fast lane keys its notification
// on); rate_ok()'s generic 'ok'/'owner' only fills an empty policy
// reason, and a rate denial replaces it with the denial reason.
function merge_admit_reason(string $policyReason, bool $rateAdmit, string $rateReason): string {
    if (!$rateAdmit) return $rateReason;
    return $policyReason !== '' ? $policyReason : $rateReason;
}

// --- Data-directory locking -------------------------------------------------
// One dedicated lock file per data directory ('.bale-bridge.lock', opened
// 'c', never renamed) guards every read-modify-write cycle over the
// queue, counter and access-list files, so concurrent webhook / ack /
// access requests cannot interleave. The lock is reentrant within a
// request (depth counter), so nested helpers (rate_ok) cannot
// self-deadlock. Handlers choose shared vs exclusive upfront; upgrading
// a held shared lock is refused rather than risking an upgrade deadlock.
// Lock ordering: the counter-directory lock is taken before the rate-state
// lock when they differ, never the reverse. Handlers hold the lock until
// they exit; PHP closing the handle at request end releases it.
$GLOBALS['bale_data_locks'] = [];
function data_lock_path(string $dataDir): string {
    $real = realpath($dataDir);
    $dir = $real !== false ? $real : rtrim($dataDir, '/\\');
    if ($dir === '') $dir = '.';
    return $dir . DIRECTORY_SEPARATOR . '.bale-bridge.lock';
}
function data_lock_acquire(string $dataDir, bool $exclusive): bool {
    $path = data_lock_path($dataDir);
    if (isset($GLOBALS['bale_data_locks'][$path])) {
        $lock = &$GLOBALS['bale_data_locks'][$path];
        if ($exclusive && !$lock['exclusive']) return false; // no upgrades
        $lock['depth']++;
        return true;
    }
    $fh = @fopen($path, 'c');
    if ($fh === false) return false;
    if (!flock($fh, $exclusive ? LOCK_EX : LOCK_SH)) { fclose($fh); return false; }
    $GLOBALS['bale_data_locks'][$path] = ['handle' => $fh, 'depth' => 1,
                                          'exclusive' => $exclusive];
    return true;
}
function data_lock_release(string $dataDir): void {
    $path = data_lock_path($dataDir);
    if (!isset($GLOBALS['bale_data_locks'][$path])) return;
    $lock = &$GLOBALS['bale_data_locks'][$path];
    if (--$lock['depth'] > 0) return;
    flock($lock['handle'], LOCK_UN);
    fclose($lock['handle']);
    unset($GLOBALS['bale_data_locks'][$path]);
}
// Writers fail closed when the data directory cannot be locked; readers
// proceed unlocked (atomic renames still prevent torn reads) rather than
// break the public count/fetch endpoints on a read-only data directory.
function require_data_lock(string $dataDir, bool $exclusive): void {
    if (data_lock_acquire($dataDir, $exclusive)) return;
    if ($exclusive) {
        http_response_code(500);
        echo json_encode(['ok' => false, 'error' => 'data directory not lockable']);
        exit;
    }
}

// Write via a temp file in the same directory + rename, so readers never
// see a torn file. Preserves the replaced file's permissions; new files
// get the usual 0666 & ~umask. Callers hold the data lock.
function atomic_write_file(string $file, string $contents): bool {
    $dir = dirname($file);
    $tmp = @tempnam($dir, '.bale-tmp-');
    if ($tmp === false) return false;
    $tmpDir = realpath(dirname($tmp));
    $wantDir = realpath($dir);
    if ($tmpDir === false || $wantDir === false || $tmpDir !== $wantDir) {
        @unlink($tmp); // tempnam fell back to the system temp directory
        return false;
    }
    $fh = @fopen($tmp, 'wb');
    if ($fh === false) { @unlink($tmp); return false; }
    $length = strlen($contents);
    $offset = 0;
    while ($offset < $length) {
        $written = fwrite($fh, substr($contents, $offset));
        if ($written === false || $written === 0) {
            fclose($fh); @unlink($tmp); return false;
        }
        $offset += $written;
    }
    fflush($fh);
    fclose($fh);
    $perms = is_file($file) ? ((int) fileperms($file) & 0777)
                            : (0666 & ~umask());
    @chmod($tmp, $perms);
    if (!@rename($tmp, $file)) { @unlink($tmp); return false; }
    return true;
}
function write_json_file(string $file, $data): bool {
    $json = json_encode($data);
    return $json !== false && atomic_write_file($file, $json);
}

// Config and queue live OUTSIDE the docroot. Point BALE_BRIDGE_CONFIG at the
// config file (tests/test_webhook_integration.php uses this override with a
// temp config/data directory), or keep it at
// ../../bale-bridge-data/bale-config.php relative to this file (e.g.
// receiver in public_html/gw.example.com/, data in ~/bale-bridge-data/).
$configPath = getenv('BALE_BRIDGE_CONFIG')
    ?: __DIR__ . '/../../bale-bridge-data/bale-config.php';
$config = require $configPath;
$queueFile = $config['queue_file'] ?? '';
$counterFile = $config['counter_file'] ?? '';
if ($queueFile === '' || $counterFile === ''
    || path_within_dir(realpath(dirname($queueFile)) ?: dirname($queueFile), __DIR__)) {
    http_response_code(500);
    echo json_encode(['ok' => false, 'error' => 'queue must live outside docroot']);
    exit;
}

function read_counter(string $file): array {
    if (!is_file($file)) return ['pending' => 0, 'last_update_id' => 0];
    $data = json_decode((string) file_get_contents($file), true);
    return is_array($data) ? $data + ['pending' => 0, 'last_update_id' => 0]
                           : ['pending' => 0, 'last_update_id' => 0];
}
function write_counter(string $file, array $counter): bool {
    return write_json_file($file, $counter);
}
function queue_token_ok(array $config): bool {
    return queue_token_hash_matches((string) ($config['queue_token_hash'] ?? ''),
                                    (string) ($_SERVER['HTTP_X_QUEUE_TOKEN'] ?? ''));
}

// Extract media metadata from a message, or null for plain text.
// Photo arrives as an array of sizes; keep the largest. Only the owner may
// send media (enforced in policy_decide); the queue carries this metadata
// so the agent can download via Bale getFile.
function extract_media(array $msg): ?array {
    foreach (['document', 'voice', 'audio', 'video'] as $type) {
        if (isset($msg[$type]) && is_array($msg[$type])) {
            $f = $msg[$type];
            return ['type' => $type,
                    'file_id' => (string) ($f['file_id'] ?? ''),
                    'file_name' => (string) ($f['file_name'] ?? ''),
                    'mime_type' => (string) ($f['mime_type'] ?? ''),
                    'file_size' => (int) ($f['file_size'] ?? 0),
                    'caption' => (string) ($msg['caption'] ?? '')];
        }
    }
    if (isset($msg['photo']) && is_array($msg['photo']) && $msg['photo'] !== []) {
        $best = null;
        foreach ($msg['photo'] as $size) {
            if (is_array($size) && ($best === null
                || (int) ($size['file_size'] ?? 0) > (int) ($best['file_size'] ?? 0))) {
                $best = $size;
            }
        }
        if ($best !== null) {
            return ['type' => 'photo',
                    'file_id' => (string) ($best['file_id'] ?? ''),
                    'file_name' => '',
                    'mime_type' => 'image/jpeg',
                    'file_size' => (int) ($best['file_size'] ?? 0),
                    'caption' => (string) ($msg['caption'] ?? '')];
        }
    }
    return null;
}

// --- Admission policy -------------------------------------------------------
// Returns [admit, reason, sender_id, is_owner, media]. Rate limits are
// applied separately in rate_ok() so this stays a pure function of the update.
function policy_decide(array $update, array $config): array {
    $ownerId = (int) ($config['owner_id'] ?? 0);
    if ($ownerId === 0) return [false, 'bootstrap_no_owner', 0, false, null];

    $msg = $update['message'] ?? null;
    $cb = $update['callback_query'] ?? null;
    if ($cb !== null) {
        $senderId = (int) ($cb['from']['id'] ?? 0);
        $chat = $cb['message']['chat'] ?? [];
        $text = '';
    } elseif (is_array($msg)) {
        $senderId = (int) ($msg['from']['id'] ?? 0);
        $chat = $msg['chat'] ?? [];
        $text = (string) ($msg['text'] ?? $msg['caption'] ?? '');
    } else {
        return [false, 'not_a_message', 0, false, null]; // edits, service msgs, etc.
    }
    if ($senderId === 0) return [false, 'no_sender', 0, false, null];
    $coOwners = array_map('intval', array_merge($config['co_owner_ids'] ?? [], $config['co_owners_file_ids'] ?? []));
    $isOwner = $senderId === $ownerId || in_array($senderId, $coOwners, true);
    $trusted = $isOwner || in_array($senderId, array_map('intval', $config['allowed_users'] ?? []), true);
    $chatType = (string) ($chat['type'] ?? '');
    $chatId = (int) ($chat['id'] ?? 0);
    if (!$isOwner) {
        $blockedChats = array_map('intval', $config['blocked_chats'] ?? []);
        $blockedUsers = array_map('intval', $config['blocked_users'] ?? []);
        if (in_array($chatId, $blockedChats, true)) return [false, 'blocked_chat', $senderId, false, null];
        if (in_array($senderId, $blockedUsers, true)) return [false, 'blocked_user', $senderId, false, null];
    }

    $media = ($cb === null && is_array($msg)) ? extract_media($msg) : null;
    if ($media !== null) {
        // Media is owner-only, capped before queueing (Bale getFile itself
        // tops out at 20 MB). Non-owners stay text-only, caption or not.
        if (!$isOwner) return [false, 'nonowner_media', $senderId, false, null];
        if ($media['file_id'] === '') return [false, 'media_no_file_id', $senderId, true, null];
        if ($media['file_size'] > (int) ($config['max_media_bytes'] ?? 20971520)) {
            return [false, 'media_too_large', $senderId, true, null];
        }
    }
    if (!$isOwner) {
        // Non-owners: text only, bounded length.
        if ($cb === null && trim($text) === '') return [false, 'nonowner_media', $senderId, false, null];
        $len = function_exists('mb_strlen') ? mb_strlen($text, 'UTF-8') : strlen($text);
        if ($len > (int) ($config['max_text'] ?? 2000)) return [false, 'too_long', $senderId, false, null];
    }

    $mode = $config['mode'] ?? 'semi'; // private | semi | public
    if ($chatType === 'private') {
        if ($mode === 'public') return [true, 'private_public', $senderId, $isOwner, $media];
        if ($mode === 'private') return $isOwner ? [true, 'private_owner', $senderId, true, $media]
                        : [false, 'private_mode_stranger', $senderId, false, null];
        return $trusted ? [true, 'private_trusted', $senderId, $isOwner, $media]
                        : [false, 'private_stranger', $senderId, false, null];
    }
    if ($chatType === 'group' || $chatType === 'supergroup') {
        $botUsername = strtolower((string) ($config['bot_username'] ?? ''));
        $mentioned = $botUsername !== '' && stripos($text, '@' . $botUsername) !== false;
        $replyToBot = $cb === null && (int) ($msg['reply_to_message']['from']['id'] ?? 0) === (int) ($config['bot_id'] ?? -1);
        $commands = $config['commands'] ?? ['ask'];
        $command = $commands !== [] && preg_match('/^\/(' . implode('|', array_map(
            fn($c) => preg_quote((string) $c, '/'), $commands))
            . ')(@\S+)?(\s|$)/i', trim($text)) === 1;
        $addressed = $mentioned || $replyToBot || $command;
        if ($mode === 'private') return [false, 'private_mode_group', $senderId, $isOwner, null];
        if ($mode === 'public') {
            if ($cb !== null) return [true, 'group_callback', $senderId, $isOwner, null];
            return $addressed ? [true, 'group_public', $senderId, $isOwner, $media]
                              : [false, 'group_not_addressed', $senderId, $isOwner, null];
        }
        $allowedChats = array_map('intval', array_merge($config['allowed_chats'] ?? [], $config['auto_chats'] ?? []));
        if (!in_array($chatId, $allowedChats, true)) {
            // Semi-private auto-whitelist: owner addressing the bot in a new
            // group admits it; handler persists the chat id to auto_file.
            if ($isOwner && $addressed) return [true, 'group_auto_whitelist', $senderId, true, $media];
            return [false, 'group_not_allowed', $senderId, $isOwner, null];
        }
        if ($cb !== null) return [true, 'group_callback', $senderId, $isOwner, null];
        if ($addressed) return [true, 'group_addressed', $senderId, $isOwner, $media];
        return [false, 'group_not_addressed', $senderId, $isOwner, null];
    }
    return [false, 'chat_type_' . $chatType, $senderId, $isOwner, null]; // channels etc.
}

// Per-user + global rate limits for non-owners, with a burst circuit
// breaker. State lives outside docroot; owner is exempt.
function rate_ok(array $config, int $senderId, bool $isOwner): array {
    if ($isOwner) return [true, 'owner'];
    $stateFile = $config['state_file'] ?? '';
    if ($stateFile === '') return [false, 'no_state_file'];
    $now = time();
    $today = gmdate('Y-m-d', $now); // UTC day bucket, host timezone aside
    // Full read-modify-write under the data lock (reentrant when the
    // webhook handler already holds it for the same directory).
    if (!data_lock_acquire(dirname($stateFile), true)) {
        return [false, 'state_unwritable'];
    }
    $state = is_file($stateFile)
        ? json_decode((string) file_get_contents($stateFile), true) : null;
    if (!is_array($state) || ($state['day'] ?? '') !== $today) {
        $state = ['day' => $today, 'users' => [], 'global_day' => 0,
                  'burst' => [], 'paused_until' => 0];
    }
    $reason = 'ok';
    $user = $state['users'][(string) $senderId] ?? ['recent' => [], 'day_count' => 0, 'last' => 0];
    $user['recent'] = array_values(array_filter($user['recent'], fn($t) => $now - (int) $t < 600));
    $state['burst'] = array_values(array_filter($state['burst'], fn($t) => $now - (int) $t < 300));
    if ($now < (int) $state['paused_until']) $reason = 'burst_paused';
    elseif ($now - (int) $user['last'] < (int) ($config['cooldown_secs'] ?? 20)) $reason = 'cooldown';
    elseif (count($user['recent']) >= (int) ($config['per_10min'] ?? 5)) $reason = 'per_10min';
    elseif ((int) $user['day_count'] >= (int) ($config['per_day'] ?? 20)) $reason = 'per_day';
    elseif ((int) $state['global_day'] >= (int) ($config['global_per_day'] ?? 60)) $reason = 'global_per_day';
    if ($reason === 'ok') {
        $user['recent'][] = $now;
        $user['day_count'] = (int) $user['day_count'] + 1;
        $user['last'] = $now;
        $state['users'][(string) $senderId] = $user;
        $state['global_day'] = (int) $state['global_day'] + 1;
        $state['burst'][] = $now;
        if (count($state['burst']) >= (int) ($config['burst_limit'] ?? 10)) {
            $state['paused_until'] = $now + (int) ($config['burst_pause_secs'] ?? 1800);
            $state['burst'] = [];
        }
    }
    $written = write_json_file($stateFile, $state);
    data_lock_release(dirname($stateFile));
    if (!$written) return [false, 'state_unwritable'];
    return [$reason === 'ok', $reason];
}

if (getenv('BALE_WEBHOOK_LIB') === '1') return; // tests include policy only

$method = $_SERVER['REQUEST_METHOD'] ?? 'GET';

// Public, content-free poll for the Muse hook.
if ($method === 'GET' && isset($_GET['count'])) {
    $counter = read_counter($counterFile);
    echo json_encode(['pending' => (int) $counter['pending'],
                      'last_update_id' => (int) $counter['last_update_id']]);
    exit;
}

// Authenticated fetch of queued updates.
if ($method === 'GET' && isset($_GET['fetch'])) {
    if (!queue_token_ok($config)) { http_response_code(403); echo '{"ok":false}'; exit; }
    require_data_lock(dirname($counterFile), false);
    $lines = is_file($queueFile) ? file($queueFile, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES) : [];
    $items = array_values(array_filter(array_map(
        fn($line) => json_decode($line, true), $lines ?: [])));
    $counter = read_counter($counterFile);
    $blockedFile = dirname($counterFile) . '/blocked.json';
    $blocked = is_file($blockedFile) ? json_decode((string) file_get_contents($blockedFile), true) : [];
    if (!is_array($blocked)) $blocked = [];
    echo json_encode(['ok' => true, 'items' => $items,
                      'dropped' => (int) ($counter['dropped'] ?? 0),
                      'last_drop_reason' => $counter['last_drop_reason'] ?? null,
                      'seen_groups' => $counter['seen_groups'] ?? [],
                      'pending_users' => $counter['pending_users'] ?? [],
        'blocked_chats' => array_values(array_map('intval', $blocked['chats'] ?? [])),
        'blocked_users' => array_values(array_map('intval', $blocked['users'] ?? []))]);
    exit;
}

if ($method === 'POST' && isset($_GET['ack'])) {
    if (!queue_token_ok($config)) { http_response_code(403); echo '{"ok":false}'; exit; }
    $body = json_decode((string) file_get_contents('php://input'), true);
    $upto = (int) ($body['upto_update_id'] ?? 0);
    // Exclusive data lock: the queue rewrite and the counter update are
    // mutually exclusive with webhook appends (same lock), so an append
    // can neither be lost by the rewrite nor double-counted in pending.
    require_data_lock(dirname($counterFile), true);
    $kept = [];
    $lines = is_file($queueFile) ? file($queueFile, FILE_IGNORE_NEW_LINES) : [];
    foreach ($lines ?: [] as $line) {
        if (trim($line) === '') continue;
        $item = json_decode(trim($line), true);
        $uid = (int) ($item['update']['update_id'] ?? 0);
        if ($uid > $upto) $kept[] = trim($line);
    }
    $rewritten = atomic_write_file($queueFile,
        $kept === [] ? '' : implode("\n", $kept) . "\n");
    if (!$rewritten) {
        http_response_code(500); echo '{"ok":false}'; exit;
    }
    $counter = read_counter($counterFile);
    $counter['pending'] = count($kept);
    write_counter($counterFile, $counter);
    echo json_encode(['ok' => true, 'pending' => count($kept)]);
    exit;
}

// Authenticated co-owner activation (queue token): body {user_id}.
if ($method === 'POST' && isset($_GET['coowner'])) {
    if (!queue_token_ok($config)) { http_response_code(403); echo '{"ok":false}'; exit; }
    $body = json_decode((string) file_get_contents('php://input'), true);
    $uid = (int) ($body['user_id'] ?? 0);
    if ($uid <= 0) { http_response_code(400); echo '{"ok":false}'; exit; }
    require_data_lock(dirname($counterFile), true);
    $coFile = dirname($counterFile) . '/co-owners.json';
    $co = is_file($coFile) ? json_decode((string) file_get_contents($coFile), true) : [];
    if (!is_array($co)) $co = [];
    $co = array_values(array_unique(array_merge(array_map('intval', $co), [$uid])));
    write_json_file($coFile, $co);
    echo json_encode(['ok' => true, 'co_owners' => $co]);
    exit;
}

// Authenticated access management (queue token): state + whitelist/co-owner edits.
if (isset($_GET['access'])) {
    if (!queue_token_ok($config)) { http_response_code(403); echo '{"ok":false}'; exit; }
    $dir = dirname($counterFile);
    // POST edits are a full read-modify-write under the exclusive lock;
    // GET reads a consistent snapshot under the shared lock.
    require_data_lock($dir, $method === 'POST');
    $autoFile = $config['auto_file'] ?? ($dir . '/auto-chats.json');
    $coFile = $dir . '/co-owners.json';
    $readList = function($f) { $v = is_file($f) ? json_decode((string) file_get_contents($f), true) : []; return is_array($v) ? array_values(array_map('intval', $v)) : []; };
    if ($method === 'POST') {
        $body = json_decode((string) file_get_contents('php://input'), true);
        $action = (string) ($body['action'] ?? ''); $id = (int) ($body['id'] ?? 0);
        if ($id === 0) { http_response_code(400); echo '{"ok":false}'; exit; }
        if ($action === 'whitelist_add' || $action === 'whitelist_remove') {
            $list = $readList($autoFile);
            $list = $action === 'whitelist_add' ? array_values(array_unique(array_merge($list, [$id])))
                                                : array_values(array_diff($list, [$id]));
            write_json_file($autoFile, $list);
        } elseif ($action === 'coowner_add' || $action === 'coowner_remove') {
            $list = $readList($coFile);
            $list = $action === 'coowner_add' ? array_values(array_unique(array_merge($list, [$id])))
                                              : array_values(array_diff($list, [$id]));
            write_json_file($coFile, $list);
            if ($action === 'coowner_add') {
                $counter = read_counter($counterFile);
                if (isset($counter['pending_users'][(string) $id])) {
                    unset($counter['pending_users'][(string) $id]);
                    write_counter($counterFile, $counter);
                }
            }
        } elseif ($action === 'allowed_add' || $action === 'allowed_remove') {
            $allowedFile = $dir . '/allowed-users.json';
            $list = $readList($allowedFile);
            $list = $action === 'allowed_add' ? array_values(array_unique(array_merge($list, [$id])))
                                              : array_values(array_diff($list, [$id]));
            write_json_file($allowedFile, $list);
            if ($action === 'allowed_add') {
                $counter = read_counter($counterFile);
                if (isset($counter['pending_users'][(string) $id])) {
                    unset($counter['pending_users'][(string) $id]);
                    write_counter($counterFile, $counter);
                }
            }
        } elseif (in_array($action, ['block_chat','unblock_chat','block_user','unblock_user'], true)) {
            $blockedFile = $dir . '/blocked.json';
            $blocked = is_file($blockedFile) ? json_decode((string) file_get_contents($blockedFile), true) : [];
            if (!is_array($blocked)) $blocked = [];
            $key = str_ends_with($action, '_chat') ? 'chats' : 'users';
            $list = array_values(array_map('intval', $blocked[$key] ?? []));
            $list = str_starts_with($action, 'block_') ? array_values(array_unique(array_merge($list, [$id])))
                                                       : array_values(array_diff($list, [$id]));
            $blocked[$key] = $list;
            write_json_file($blockedFile, $blocked);
        } else { http_response_code(400); echo '{"ok":false}'; exit; }
    }
    $counter = read_counter($counterFile);
    $blockedFile = $dir . '/blocked.json';
    $blocked = is_file($blockedFile) ? json_decode((string) file_get_contents($blockedFile), true) : [];
    if (!is_array($blocked)) $blocked = [];
    echo json_encode(['ok' => true,
        'owner_id' => (int) ($config['owner_id'] ?? 0),
        'allowed_chats' => array_values(array_map('intval', $config['allowed_chats'] ?? [])),
        'whitelisted_chats' => $readList($autoFile),
        'co_owners' => array_values(array_unique(array_merge(array_map('intval', $config['co_owner_ids'] ?? []), $readList($coFile)))),
        'allowed_users' => array_values(array_unique(array_merge(array_map('intval', $config['allowed_users'] ?? []), $readList($dir . '/allowed-users.json')))),
        'seen_groups' => $counter['seen_groups'] ?? [],
        'pending_users' => $counter['pending_users'] ?? [],
        'blocked_chats' => array_values(array_map('intval', $blocked['chats'] ?? [])),
        'blocked_users' => array_values(array_map('intval', $blocked['users'] ?? []))]);
    exit;
}

// Bale webhook delivery: POST with secret in the query string.
if ($method === 'POST') {
    $secret = $_GET['s'] ?? '';
    if (!hash_equals((string) ($config['webhook_secret'] ?? ''), (string) $secret)
        || ($config['webhook_secret'] ?? '') === '') {
        http_response_code(403); echo '{"ok":false}'; exit;
    }
    $raw = file_get_contents('php://input');
    if ($raw === false || strlen($raw) > 262144) {
        http_response_code(413); echo '{"ok":false}'; exit;
    }
    $update = json_decode($raw, true);
    if (!is_array($update) || !isset($update['update_id'])) {
        http_response_code(400); echo '{"ok":false}'; exit;
    }
    // Exclusive data lock for the whole dedupe -> policy -> queue-append
    // -> counter cycle, mutually exclusive with ack/access edits.
    require_data_lock(dirname($counterFile), true);
    $counter = read_counter($counterFile);
    // Exact-id dedupe (Bale retries): a max-id check would drop a real
    // update arriving after a synthetic/high test id.
    $seen = array_map('intval', $counter['seen_ids'] ?? []);
    if (in_array((int) $update['update_id'], $seen, true)) {
        echo '{"ok":true,"duplicate":true}'; exit;
    }
    $seen[] = (int) $update['update_id'];
    $counter['seen_ids'] = array_slice($seen, -500);
    $counter['last_update_id'] = (int) $update['update_id'];
    // Remember group ids/titles only (no message content) so a new group
    // the owner adds the bot to can be allowlisted by id afterwards.
    $seenChat = $update['message']['chat'] ?? $update['my_chat_member']['chat'] ?? null;
    if (is_array($seenChat) && in_array($seenChat['type'] ?? '', ['group', 'supergroup'], true)) {
        $groups = is_array($counter['seen_groups'] ?? null) ? $counter['seen_groups'] : [];
        $groups[(string) (int) ($seenChat['id'] ?? 0)] = [
            'title' => (string) ($seenChat['title'] ?? ''),
            'type' => (string) ($seenChat['type'] ?? ''),
            'last_seen' => time(),
        ];
        $counter['seen_groups'] = array_slice($groups, -20, null, true);
    }
    $autoFile = $config['auto_file'] ?? (dirname($counterFile) . '/auto-chats.json');
    if (is_file($autoFile)) {
        $auto = json_decode((string) file_get_contents($autoFile), true);
        if (is_array($auto)) $config['auto_chats'] = $auto;
    }
    $coFile = dirname($counterFile) . '/co-owners.json';
    if (is_file($coFile)) {
        $co = json_decode((string) file_get_contents($coFile), true);
        if (is_array($co)) $config['co_owners_file_ids'] = $co;
    }
    $allowedFile = dirname($counterFile) . '/allowed-users.json';
    if (is_file($allowedFile)) {
        $allowed = json_decode((string) file_get_contents($allowedFile), true);
        if (is_array($allowed)) $config['allowed_users'] = array_values(array_unique(array_merge($config['allowed_users'] ?? [], array_map('intval', $allowed))));
    }
    $blockedFile = dirname($counterFile) . '/blocked.json';
    if (is_file($blockedFile)) {
        $blocked = json_decode((string) file_get_contents($blockedFile), true);
        if (is_array($blocked)) {
            $config['blocked_chats'] = $blocked['chats'] ?? [];
            $config['blocked_users'] = $blocked['users'] ?? [];
        }
    }
    [$admit, $reason, $senderId, $isOwner, $media] = policy_decide($update, $config);
    if ($admit && $reason === 'group_auto_whitelist') {
        $autoChatId = (int) ($update['message']['chat']['id'] ?? 0);
        $auto = array_values(array_unique(array_merge($config['auto_chats'] ?? [], [$autoChatId])));
        write_json_file($autoFile, $auto);
    }
    if ($admit) {
        [$rateAdmit, $rateReason] = rate_ok($config, $senderId, $isOwner);
        $reason = merge_admit_reason($reason, $rateAdmit, $rateReason);
        $admit = $rateAdmit;
    }
    if (!$admit && $reason === 'private_stranger') {
        // Remember id/username only so the owner can activate a known person.
        $from = $update['message']['from'] ?? [];
        $pending = is_array($counter['pending_users'] ?? null) ? $counter['pending_users'] : [];
        $pending[(string) $senderId] = ['username' => (string) ($from['username'] ?? ''),
            'name' => trim(($from['first_name'] ?? '') . ' ' . ($from['last_name'] ?? '')),
            'last_seen' => time()];
        $counter['pending_users'] = array_slice($pending, -10, null, true);
    }
    if (!$admit) {
        // Silent drop: no reply, no queue, no agent wake, zero cost.
        $counter['dropped'] = (int) ($counter['dropped'] ?? 0) + 1;
        $counter['last_drop_reason'] = $reason;
        write_counter($counterFile, $counter);
        echo '{"ok":true,"dropped":true}';
        exit;
    }
    $record = json_encode(['received_at' => time(), 'admit_reason' => $reason,
                           'is_owner' => $isOwner, 'media' => $media,
                           'update' => $update],
                          JSON_UNESCAPED_UNICODE);
    // Append under the data lock already held (same lock as ack's
    // rewrite); flock on the queue file itself is kept for any external
    // LOCK_EX appenders.
    $queueLine = $record . "\n";
    $queueFh = @fopen($queueFile, 'ab');
    $appended = $queueFh !== false && flock($queueFh, LOCK_EX)
        && fwrite($queueFh, $queueLine) === strlen($queueLine) && fflush($queueFh);
    if ($queueFh !== false) { flock($queueFh, LOCK_UN); fclose($queueFh); }
    if (!$appended) {
        http_response_code(500); echo '{"ok":false}'; exit;
    }
    $counter['pending'] = (int) $counter['pending'] + 1;
    write_counter($counterFile, $counter);
    echo '{"ok":true}';
    exit;
}

http_response_code(405);
echo '{"ok":false}';

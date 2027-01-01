<?php
// Webhook integration tests: php tests/test_webhook_integration.php
// Starts the receiver on PHP's built-in server with a temp config/data
// directory (via the BALE_BRIDGE_CONFIG env override), then exercises the
// count / webhook / fetch / ack / access endpoints over HTTP. Self-
// contained: cleans up its server process and temp directory, prints the
// case count, exits nonzero on any failure.
declare(strict_types=1);

$repoRoot = dirname(__DIR__);
$webhookDir = $repoRoot . '/webhook';
$tmp = sys_get_temp_dir() . '/bale-bridge-it-' . getmypid()
    . '-' . bin2hex(random_bytes(4));
$dataDir = $tmp . '/data';
if (!mkdir($dataDir, 0700, true) && !is_dir($dataDir)) {
    fwrite(STDERR, "FAIL cannot create temp dir $dataDir\n");
    exit(1);
}

$queueToken = 'integration-queue-token';
$config = [
    'webhook_secret' => 'integration-webhook-secret',
    // Prefixed form on purpose: the receiver must accept 'sha256:<hex>'.
    'queue_token_hash' => 'sha256:' . hash('sha256', $queueToken),
    'queue_file' => "$dataDir/queue.jsonl",
    'counter_file' => "$dataDir/counter.json",
    'state_file' => "$dataDir/state.json",
    'auto_file' => "$dataDir/auto-chats.json",
    'owner_id' => 111,
    'co_owner_ids' => [444], // config-only co-owner; ?access=1 must list it
    'bot_id' => 999,
    'bot_username' => 'my_bot',
    'mode' => 'semi',
    'allowed_chats' => [-1001],
    'allowed_users' => [222],
    'commands' => ['ask'],
    'cooldown_secs' => 0,
    'per_10min' => 100,
    'per_day' => 100,
    'global_per_day' => 100,
    'burst_limit' => 100,
];
$configPath = "$tmp/bale-config.php";
file_put_contents($configPath, '<?php return ' . var_export($config, true) . ';');

$GLOBALS['it_proc'] = null;
$GLOBALS['it_tmp'] = $tmp;
function it_cleanup(): void {
    $proc = $GLOBALS['it_proc'] ?? null;
    if (is_resource($proc)) {
        $GLOBALS['it_proc'] = null;
        proc_terminate($proc);
        proc_close($proc);
    }
    $tmp = $GLOBALS['it_tmp'] ?? '';
    // Only ever delete our own temp directory.
    if ($tmp !== '' && str_starts_with(basename($tmp), 'bale-bridge-it-')
        && str_starts_with($tmp, sys_get_temp_dir()) && is_dir($tmp)) {
        $items = new RecursiveIteratorIterator(
            new RecursiveDirectoryIterator($tmp, FilesystemIterator::SKIP_DOTS),
            RecursiveIteratorIterator::CHILD_FIRST);
        foreach ($items as $item) {
            $item->isDir() ? @rmdir($item->getPathname())
                           : @unlink($item->getPathname());
        }
        @rmdir($tmp);
    }
}
register_shutdown_function('it_cleanup');

// Pick a free port, then hand it to the built-in server.
$sock = stream_socket_server('tcp://127.0.0.1:0', $errno, $errstr);
if ($sock === false) {
    fwrite(STDERR, "FAIL cannot reserve a port: $errstr\n");
    exit(1);
}
$port = (int) substr(strrchr(stream_socket_get_name($sock, false), ':'), 1);
fclose($sock);

$env = getenv();
if (!is_array($env)) $env = [];
unset($env['BALE_WEBHOOK_LIB']);
$env['BALE_BRIDGE_CONFIG'] = $configPath;
$logFile = "$tmp/server.log";
$proc = proc_open(
    [PHP_BINARY, '-S', "127.0.0.1:$port", '-t', $webhookDir],
    [['pipe', 'r'], ['file', $logFile, 'a'], ['file', $logFile, 'a']],
    $pipes, $repoRoot, $env);
if (!is_resource($proc)) {
    fwrite(STDERR, "FAIL cannot start php -S\n");
    exit(1);
}
$GLOBALS['it_proc'] = $proc;
fclose($pipes[0]);
$base = "http://127.0.0.1:$port/bale-webhook.php";

// Returns [status, decoded-json-or-null, raw-body].
function http_req(string $method, string $url, ?array $body = null,
                  ?string $token = null): array {
    $headers = [];
    if ($body !== null) $headers[] = 'Content-Type: application/json';
    if ($token !== null) $headers[] = 'X-Queue-Token: ' . $token;
    $context = stream_context_create(['http' => [
        'method' => $method,
        'header' => implode("\r\n", $headers),
        'content' => $body === null ? '' : json_encode($body),
        'ignore_errors' => true,
        'timeout' => 5,
    ]]);
    $raw = @file_get_contents($url, false, $context);
    $status = 0;
    if (isset($http_response_header[0])
        && preg_match('#^HTTP/\S+ (\d+)#', $http_response_header[0], $m) === 1) {
        $status = (int) $m[1];
    }
    $decoded = is_string($raw) ? json_decode($raw, true) : null;
    return [$status, is_array($decoded) ? $decoded : null,
            is_string($raw) ? $raw : ''];
}

$fail = 0;
$cases = 0;
$check = function (bool $cond, string $label) use (&$fail, &$cases): void {
    $cases++;
    if (!$cond) $fail++;
    echo ($cond ? 'PASS' : 'FAIL') . " $label\n";
};
$update = function (int $id, int $from, string $type, int $chat, string $text): array {
    return ['update_id' => $id, 'message' => [
        'from' => ['id' => $from, 'first_name' => 'Test'],
        'chat' => ['id' => $chat, 'type' => $type, 'title' => 'Test group'],
        'text' => $text]];
};

try {
    // Wait for the server to answer (not a counted case).
    $ready = false;
    for ($i = 0; $i < 50 && !$ready; $i++) {
        $status = proc_get_status($proc);
        if (!$status['running']) break;
        [$code, $json] = http_req('GET', "$base?count=1");
        $ready = $code === 200 && $json !== null && isset($json['pending']);
        if (!$ready) usleep(100000);
    }
    if (!$ready) throw new RuntimeException('built-in server did not come up');

    // 1: public count endpoint.
    [$code, $json] = http_req('GET', "$base?count=1");
    $check($code === 200 && ($json['pending'] ?? null) === 0,
        'count: 200 with pending 0');

    // 2: wrong webhook secret is refused.
    [$code] = http_req('POST', "$base?s=wrong-secret",
        $update(1000, 111, 'private', 111, 'hi'));
    $check($code === 403, 'webhook: wrong secret 403');

    // 3: owner addressing the bot in a new group auto-whitelists it.
    [$code, $json] = http_req('POST', "$base?s=integration-webhook-secret",
        $update(1001, 111, 'group', -3003, '@my_bot hello'));
    $check($code === 200 && ($json['ok'] ?? null) === true
        && !isset($json['dropped']), 'webhook: auto-whitelist update accepted');

    // 4: fetch without the queue token is refused.
    [$code] = http_req('GET', "$base?fetch=1");
    $check($code === 403, 'fetch: no queue token 403');

    // 5-6: fetch with the token; admit_reason keeps the policy reason
    // (group_auto_whitelist), not rate_ok's generic 'owner'.
    [$code, $json] = http_req('GET', "$base?fetch=1", null, $queueToken);
    $check($code === 200 && count($json['items'] ?? []) === 1,
        'fetch: one queued item');
    $check(($json['items'][0]['admit_reason'] ?? null) === 'group_auto_whitelist',
        'fetch: admit_reason preserved (group_auto_whitelist)');

    // 7: ?access=1 merges config co_owner_ids with co-owners.json.
    [$code, $json] = http_req('GET', "$base?access=1", null, $queueToken);
    $check($code === 200 && in_array(444, $json['co_owners'] ?? [], true),
        'access: config co-owner listed');

    // 8: adding a file co-owner keeps the config one in the response.
    [$code, $json] = http_req('POST', "$base?access=1",
        ['action' => 'coowner_add', 'id' => 555], $queueToken);
    $check($code === 200 && in_array(444, $json['co_owners'] ?? [], true)
        && in_array(555, $json['co_owners'] ?? [], true),
        'access: coowner_add response merges config + file');

    // 9-10: ack drains the queue.
    [$code, $json] = http_req('POST', "$base?ack=1",
        ['upto_update_id' => 1001], $queueToken);
    $check($code === 200 && ($json['pending'] ?? null) === 0,
        'ack: pending back to 0');
    [$code, $json] = http_req('GET', "$base?fetch=1", null, $queueToken);
    $check($code === 200 && ($json['items'] ?? null) === [],
        'fetch: empty after ack');

    // 11-12: stranger private message is dropped and remembered as pending.
    [$code, $json] = http_req('POST', "$base?s=integration-webhook-secret",
        $update(1002, 333, 'private', 333, 'hi'));
    $check($code === 200 && ($json['dropped'] ?? null) === true,
        'webhook: stranger private dropped');
    [$code, $json] = http_req('GET', "$base?access=1", null, $queueToken);
    $check($code === 200 && isset($json['pending_users'][333]),
        'access: stranger remembered in pending_users');

    // 13-14: trusted private message queued with its policy reason.
    [$code, $json] = http_req('POST', "$base?s=integration-webhook-secret",
        $update(1003, 222, 'private', 222, 'hi'));
    $check($code === 200 && ($json['ok'] ?? null) === true
        && !isset($json['dropped']), 'webhook: trusted private accepted');
    [$code, $json] = http_req('GET', "$base?fetch=1", null, $queueToken);
    $check($code === 200 && count($json['items'] ?? []) === 1
        && ($json['items'][0]['admit_reason'] ?? null) === 'private_trusted',
        'fetch: admit_reason preserved (private_trusted)');
} catch (Throwable $e) {
    $fail++;
    echo 'FAIL exception: ' . $e->getMessage() . "\n";
}

if ($fail > 0 && is_file($logFile)) {
    echo "--- server log ---\n" . (string) file_get_contents($logFile) . "\n";
}
echo $fail === 0 ? "ALL PASS ($cases cases)\n" : "$fail FAILURES ($cases cases)\n";
it_cleanup();
exit($fail ? 1 : 0);

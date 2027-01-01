<?php
// Policy tests: php tests/test_policy.php
declare(strict_types=1);
putenv('BALE_WEBHOOK_LIB=1');
$tmp = sys_get_temp_dir() . '/bale-bridge-test-' . getmypid();
@mkdir($tmp, 0700, true);
$config = [
    'webhook_secret' => 'x', 'queue_token_hash' => 'x',
    'queue_file' => "$tmp/queue.jsonl", 'counter_file' => "$tmp/counter.json",
    'state_file' => "$tmp/state.json",
    'owner_id' => 111, 'co_owner_ids' => [444], 'bot_id' => 999,
    'bot_username' => 'my_bot',
    'allowed_chats' => [-1001], 'allowed_users' => [222], 'commands' => ['ask'],
];
file_put_contents("$tmp/bale-config.php", '<?php return ' . var_export($config, true) . ';');
putenv("BALE_BRIDGE_CONFIG=$tmp/bale-config.php");
require __DIR__ . '/../webhook/bale-webhook.php';

function msg(int $from, string $type, int $chat, string $text, ?int $replyFrom = null): array {
    $m = ['from' => ['id' => $from], 'chat' => ['id' => $chat, 'type' => $type], 'text' => $text];
    if ($replyFrom !== null) $m['reply_to_message'] = ['from' => ['id' => $replyFrom]];
    return ['update_id' => 1, 'message' => $m];
}
function media_msg(int $from, string $type, int $chat, int $size): array {
    return ['update_id' => 1, 'message' => [
        'from' => ['id' => $from], 'chat' => ['id' => $chat, 'type' => $type],
        'document' => ['file_id' => 'F1', 'file_name' => 'a.pdf',
                       'mime_type' => 'application/pdf', 'file_size' => $size],
        'caption' => 'see this']];
}
function callback(int $from, int $chat): array {
    return ['update_id' => 1, 'callback_query' => [
        'from' => ['id' => $from], 'data' => 'appr:x:approve',
        'message' => ['chat' => ['id' => $chat, 'type' => 'group']]]];
}
$cases = [
    // [update, config override, expected admit, label]
    [msg(111, 'private', 111, 'hi'), [], true, 'owner private'],
    [msg(444, 'private', 444, 'hi'), [], true, 'co-owner private'],
    [msg(222, 'private', 222, 'hi'), [], true, 'trusted private'],
    [msg(333, 'private', 333, 'hi'), [], false, 'stranger private dropped'],
    [msg(333, 'group', -1001, 'hello all'), [], false, 'group not addressed'],
    [msg(333, 'group', -1001, '@my_bot hello'), [], true, 'group mention'],
    [msg(333, 'group', -1001, '/ask hello'), [], true, 'group /ask'],
    [msg(333, 'group', -1001, 'thanks', 999), [], true, 'group reply to bot'],
    [msg(333, 'group', -2002, '@my_bot hello'), [], false, 'group not allowlisted'],
    [msg(111, 'private', 111, 'hi'), ['owner_id' => 0], false, 'bootstrap queues nothing'],
    [['update_id' => 1, 'edited_message' => []], [], false, 'edited message dropped'],
    // media: owner/co-owner only, capped
    [media_msg(111, 'private', 111, 1000), [], true, 'owner media'],
    [media_msg(444, 'private', 444, 1000), [], true, 'co-owner media'],
    [media_msg(333, 'group', -1001, 1000), [], false, 'non-owner media dropped'],
    [media_msg(111, 'private', 111, 99999999), [], false, 'oversized media dropped'],
    // blocklist: non-owners only, owner/co-owner unblockable
    [msg(333, 'private', 333, 'hi'), ['mode' => 'public', 'blocked_users' => [333]], false, 'blocked user dropped'],
    [msg(333, 'group', -1001, '@my_bot hi'), ['blocked_chats' => [-1001]], false, 'blocked chat dropped'],
    [msg(111, 'private', 111, 'hi'), ['blocked_users' => [111]], true, 'owner unblockable'],
    [msg(444, 'private', 444, 'hi'), ['blocked_users' => [444]], true, 'co-owner unblockable'],
    // callbacks (approval buttons) admitted in allowed groups
    [callback(111, -1001), [], true, 'owner callback in allowed group'],
    [callback(333, -2002), [], false, 'callback in unknown group dropped'],
    // modes
    [msg(333, 'private', 333, 'hi'), ['mode' => 'public'], true, 'public: stranger private'],
    [msg(333, 'group', -3003, '@my_bot hi'), ['mode' => 'public'], true, 'public: any group mention'],
    [msg(333, 'group', -3003, 'plain'), ['mode' => 'public'], false, 'public: group not addressed'],
    [msg(222, 'private', 222, 'hi'), ['mode' => 'private'], false, 'private: trusted dropped'],
    [msg(444, 'private', 444, 'hi'), ['mode' => 'private'], true, 'private: co-owner admitted'],
    [msg(111, 'group', -1001, '@my_bot hi'), ['mode' => 'private'], false, 'private: group dropped'],
    [msg(111, 'group', -3003, '@my_bot hi'), ['mode' => 'semi'], true, 'semi: owner auto-whitelists new group'],
    [msg(444, 'group', -3003, '@my_bot hi'), ['mode' => 'semi'], true, 'semi: co-owner auto-whitelists new group'],
    [msg(111, 'group', -3003, 'plain'), ['mode' => 'semi'], false, 'semi: owner plain msg no whitelist'],
    [msg(333, 'group', -3003, '@my_bot hi'), ['mode' => 'semi'], false, 'semi: stranger new group dropped'],
    [msg(333, 'group', -3003, '@my_bot hi'), ['mode' => 'semi', 'auto_chats' => [-3003]], true, 'semi: auto-whitelisted group works'],
];
$fail = 0;
foreach ($cases as [$update, $override, $want, $label]) {
    [$admit] = policy_decide($update, $override + $config);
    $ok = $admit === $want;
    if (!$ok) $fail++;
    echo ($ok ? 'PASS' : 'FAIL') . " $label\n";
}
// --- Extra unit cases: rate_ok, extract_media, reason preservation,
// queue-token hash forms, docroot prefix logic. Each check() is one case.
$extra = 0;
$check = function (bool $cond, string $label) use (&$fail, &$extra): void {
    $extra++;
    if (!$cond) $fail++;
    echo ($cond ? 'PASS' : 'FAIL') . " $label\n";
};

// rate_ok (8 cases)
$check(rate_ok($config, 111, true) === [true, 'owner'], 'rate: owner exempt');
$rateCfg = array_merge($config, ['state_file' => "$tmp/rate-basic.json"]);
$check(rate_ok($rateCfg, 333, false) === [true, 'ok'], 'rate: first non-owner ok');
$check(rate_ok($rateCfg, 333, false) === [false, 'cooldown'], 'rate: immediate repeat cooldown');
$check(rate_ok(array_merge($config, ['state_file' => "$tmp/rate-perday.json",
    'cooldown_secs' => 0, 'per_day' => 0]), 333, false) === [false, 'per_day'],
    'rate: per_day cap');
$check(rate_ok(array_merge($config, ['state_file' => "$tmp/rate-global.json",
    'cooldown_secs' => 0, 'global_per_day' => 0]), 333, false) === [false, 'global_per_day'],
    'rate: global_per_day cap');
$check(rate_ok(array_merge($config, ['state_file' => '']), 333, false)
    === [false, 'no_state_file'], 'rate: no state file fails closed');
$now = time();
file_put_contents("$tmp/rate-burst.json", json_encode([
    'day' => gmdate('Y-m-d', $now), 'users' => [], 'global_day' => 0,
    'burst' => [], 'paused_until' => $now + 3600]));
date_default_timezone_set('Asia/Tehran');
$check(rate_ok(array_merge($config, ['state_file' => "$tmp/rate-burst.json"]),
    333, false) === [false, 'burst_paused'], 'rate: burst pause, UTC day bucket');
date_default_timezone_set('UTC');
file_put_contents("$tmp/rate-10min.json", json_encode([
    'day' => gmdate('Y-m-d', $now),
    'users' => ['333' => ['recent' => array_fill(0, 5, $now - 60),
                          'day_count' => 5, 'last' => $now - 60]],
    'global_day' => 5, 'burst' => [], 'paused_until' => 0]));
$check(rate_ok(array_merge($config, ['state_file' => "$tmp/rate-10min.json"]),
    333, false) === [false, 'per_10min'], 'rate: per_10min cap');

// extract_media (5 cases)
$check(extract_media(media_msg(111, 'private', 111, 1000)['message']) === [
    'type' => 'document', 'file_id' => 'F1', 'file_name' => 'a.pdf',
    'mime_type' => 'application/pdf', 'file_size' => 1000, 'caption' => 'see this'],
    'media: document fields + caption');
$check(extract_media(['caption' => 'cap', 'photo' => [
    ['file_id' => 'small', 'file_size' => 10],
    ['file_id' => 'big', 'file_size' => 99],
    ['file_id' => 'mid', 'file_size' => 50]]]) === [
    'type' => 'photo', 'file_id' => 'big', 'file_name' => '',
    'mime_type' => 'image/jpeg', 'file_size' => 99, 'caption' => 'cap'],
    'media: photo picks largest size');
$check(extract_media(['voice' => ['file_id' => 'V1',
    'mime_type' => 'audio/ogg', 'file_size' => 123]]) === [
    'type' => 'voice', 'file_id' => 'V1', 'file_name' => '',
    'mime_type' => 'audio/ogg', 'file_size' => 123, 'caption' => ''],
    'media: voice fields');
$check(extract_media(['text' => 'hi']) === null, 'media: plain text is null');
$check(extract_media(['photo' => []]) === null, 'media: empty photo is null');

// reason preservation (6 cases)
[$autoAdmit, $autoReason] = policy_decide(msg(111, 'group', -3003, '@my_bot hi'), $config);
$check($autoAdmit && $autoReason === 'group_auto_whitelist',
    'reason: policy auto-whitelist reason');
$check(merge_admit_reason('group_auto_whitelist', true, 'owner') === 'group_auto_whitelist',
    'reason: auto-whitelist survives owner rate result');
$check(merge_admit_reason('private_trusted', true, 'ok') === 'private_trusted',
    'reason: policy reason survives ok rate result');
$check(merge_admit_reason('', true, 'ok') === 'ok',
    'reason: empty policy reason falls back to ok');
$check(merge_admit_reason('', true, 'owner') === 'owner',
    'reason: empty policy reason falls back to owner');
$check(merge_admit_reason('group_addressed', false, 'cooldown') === 'cooldown',
    'reason: rate denial replaces policy reason');

// queue-token hash forms (7 cases)
$token = 'queue-token-for-test';
$tokenHash = hash('sha256', $token);
$check(queue_token_hash_matches($tokenHash, $token), 'token: raw hex accepted');
$check(queue_token_hash_matches('sha256:' . $tokenHash, $token),
    'token: sha256: prefix accepted');
$check(queue_token_hash_matches('SHA256:' . strtoupper($tokenHash), $token),
    'token: uppercase prefix + hex accepted');
$check(!queue_token_hash_matches($tokenHash, 'wrong-token'), 'token: wrong token rejected');
$check(!queue_token_hash_matches('', $token), 'token: empty stored hash rejected');
$check(!queue_token_hash_matches($tokenHash, ''), 'token: empty given token rejected');
$_SERVER['HTTP_X_QUEUE_TOKEN'] = $token;
$check(queue_token_ok(['queue_token_hash' => 'sha256:' . $tokenHash]),
    'token: queue_token_ok accepts prefixed hash');
unset($_SERVER['HTTP_X_QUEUE_TOKEN']);

// docroot prefix logic (7 cases)
$check(path_within_dir('/var/www/gw-data', '/var/www/gw') === false,
    'path: sibling prefix is not inside');
$check(path_within_dir('/var/www/gw/sub', '/var/www/gw') === true,
    'path: child is inside');
$check(path_within_dir('/var/www/gw', '/var/www/gw') === true,
    'path: equal is inside');
$check(path_within_dir('/var/www/gw/sub', '/var/www/gw/') === true,
    'path: trailing slash on dir');
$check(path_within_dir('/var/www', '/var/www/gw') === false,
    'path: parent is not inside');
$check(path_within_dir('/anything', '/') === true, 'path: root contains absolute');
$check(path_within_dir('/var/www/gw/../gw-data', '/var/www/gw') === false,
    'path: dotdot sibling is not inside');

$total = count($cases) + $extra;
echo $fail === 0 ? "ALL PASS ($total cases)\n" : "$fail FAILURES ($total cases)\n";
exit($fail ? 1 : 0);

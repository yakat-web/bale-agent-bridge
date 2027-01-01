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
echo $fail === 0 ? "ALL PASS (" . count($cases) . " cases)\n" : "$fail FAILURES\n";
exit($fail ? 1 : 0);

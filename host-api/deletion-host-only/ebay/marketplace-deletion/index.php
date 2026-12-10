<?php
/**
 * eBay Marketplace Account Deletion — HOST-ONLY durable front door.
 *
 * Desktop/GOLIATH tunnel is OFF. This script MUST:
 *   - ACK eBay challenge (GET ?challenge_code=...)
 *   - Persist POST notifications to local queue/
 *   - Return 200 to eBay without forwarding to any desktop agent
 *
 * Optional later: desktop catch-up via GET /queue + POST /queue/ack (Bearer).
 * Agent forward stays disabled unless config explicitly enables it.
 *
 * Map on api.example.com:
 *   /ebay/marketplace-deletion          → this index.php
 *   /ebay/marketplace-deletion/queue    → same (path ends with /queue)
 *   /ebay/marketplace-deletion/queue/ack
 */
declare(strict_types=1);

$configPath = __DIR__ . '/config.php';
if (!is_file($configPath)) {
    http_response_code(500);
    header('Content-Type: application/json; charset=utf-8');
    echo json_encode(['error' => 'config.php missing — copy config.example.php and fill from existing host secrets']);
    exit;
}
/** @var array $config */
$config = require $configPath;

$queueDir = (string)($config['queue_dir'] ?? (__DIR__ . '/queue'));
$pending = $queueDir . '/pending';
$done = $queueDir . '/done';
foreach ([$queueDir, $pending, $done] as $d) {
    if (!is_dir($d) && !mkdir($d, 0750, true) && !is_dir($d)) {
        http_response_code(500);
        header('Content-Type: application/json; charset=utf-8');
        echo json_encode(['error' => 'queue_dir_unwritable', 'path' => $d]);
        exit;
    }
}

function json_out(int $code, array $payload): void
{
    http_response_code($code);
    header('Content-Type: application/json; charset=utf-8');
    header('Cache-Control: no-store');
    echo json_encode($payload, JSON_UNESCAPED_SLASHES);
    exit;
}

function bearer_ok(array $config): bool
{
    $expected = (string)($config['forward_token'] ?? $config['queue_token'] ?? '');
    if ($expected === '') {
        return false;
    }
    $hdr = $_SERVER['HTTP_AUTHORIZATION'] ?? $_SERVER['REDIRECT_HTTP_AUTHORIZATION'] ?? '';
    if (stripos($hdr, 'Bearer ') === 0 && hash_equals($expected, substr($hdr, 7))) {
        return true;
    }
    $alt = (string)($_SERVER['HTTP_X_S_MART_FORWARD_TOKEN'] ?? '');
    return $alt !== '' && hash_equals($expected, $alt);
}

function enqueue_payload(string $pending, array $payload, string $raw): string
{
    $meta = $payload['metadata'] ?? [];
    $nid = is_array($meta) ? (string)($meta['notificationId'] ?? $meta['eventId'] ?? '') : '';
    if ($nid === '') {
        $note = $payload['notification'] ?? [];
        if (is_array($note)) {
            $nid = (string)($note['notificationId'] ?? '');
        }
    }
    if ($nid === '') {
        $nid = 'n_' . date('YmdHis') . '_' . bin2hex(random_bytes(4));
    }
    $safe = preg_replace('/[^A-Za-z0-9._-]/', '_', $nid) ?: ('n_' . bin2hex(random_bytes(6)));
    $file = $pending . '/' . $safe . '.json';
    if (!is_file($file)) {
        $ok = file_put_contents(
            $file,
            json_encode([
                'enqueued_at' => date('c'),
                'source' => 'host',
                'payload' => $payload,
                'raw_len' => strlen($raw),
            ], JSON_UNESCAPED_SLASHES | JSON_PRETTY_PRINT)
        );
        if ($ok === false) {
            json_out(500, ['error' => 'enqueue_failed', 'id' => $safe]);
        }
    }
    return $safe;
}

/**
 * Optional live forward — OFF by default for host-only cutover.
 * Never block or fail the eBay ACK on forward errors.
 */
function maybe_forward_agent(array $config, string $raw): array
{
    $mode = strtolower((string)($config['agent_mode'] ?? 'off'));
    if ($mode === '' || $mode === 'off' || $mode === 'disabled') {
        return ['attempted' => false, 'ok' => null, 'mode' => 'off'];
    }
    $agent = (string)($config['agent_url'] ?? getenv('S_MART_DELETION_AGENT_URL') ?: '');
    if ($agent === '') {
        return ['attempted' => false, 'ok' => null, 'mode' => $mode, 'reason' => 'agent_url_empty'];
    }
    if (!function_exists('curl_init')) {
        return ['attempted' => false, 'ok' => null, 'mode' => $mode, 'reason' => 'curl_missing'];
    }
    $timeout = (int)($config['agent_timeout_sec'] ?? 2);
    $ch = curl_init($agent);
    curl_setopt_array($ch, [
        CURLOPT_POST => true,
        CURLOPT_HTTPHEADER => [
            'Content-Type: application/json',
            'Authorization: Bearer ' . (string)($config['forward_token'] ?? ''),
        ],
        CURLOPT_POSTFIELDS => $raw,
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_CONNECTTIMEOUT => max(1, $timeout),
        CURLOPT_TIMEOUT => max(1, $timeout),
    ]);
    $body = curl_exec($ch);
    $errno = curl_errno($ch);
    $status = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
    curl_close($ch);
    return [
        'attempted' => true,
        'ok' => ($errno === 0 && $status >= 200 && $status < 300),
        'mode' => $mode,
        'http_status' => $status,
        'curl_errno' => $errno,
        // Do not echo upstream body (may contain PII).
        'bytes' => is_string($body) ? strlen($body) : 0,
    ];
}

$path = parse_url($_SERVER['REQUEST_URI'] ?? '/', PHP_URL_PATH) ?: '/';
$method = strtoupper((string)($_SERVER['REQUEST_METHOD'] ?? 'GET'));

// --- Queue drain API (optional desktop catch-up later) ---
if (str_ends_with($path, '/queue') || str_ends_with($path, '/queue/')) {
    if ($method !== 'GET') {
        json_out(405, ['error' => 'method_not_allowed']);
    }
    if (!bearer_ok($config)) {
        json_out(401, ['error' => 'unauthorized']);
    }
    $items = [];
    foreach (glob($pending . '/*.json') ?: [] as $file) {
        $raw = file_get_contents($file);
        $data = json_decode($raw ?: 'null', true);
        if (!is_array($data)) {
            continue;
        }
        $items[] = [
            'id' => basename($file, '.json'),
            'enqueued_at' => $data['enqueued_at'] ?? null,
            'payload' => $data['payload'] ?? $data,
        ];
    }
    json_out(200, ['items' => $items, 'count' => count($items)]);
}

if (str_ends_with($path, '/queue/ack') || str_ends_with($path, '/queue/ack/')) {
    if ($method !== 'POST') {
        json_out(405, ['error' => 'method_not_allowed']);
    }
    if (!bearer_ok($config)) {
        json_out(401, ['error' => 'unauthorized']);
    }
    $body = json_decode(file_get_contents('php://input') ?: 'null', true);
    $ids = is_array($body) ? ($body['ids'] ?? []) : [];
    $moved = 0;
    foreach ($ids as $id) {
        $safe = preg_replace('/[^A-Za-z0-9._-]/', '_', (string)$id);
        $src = $pending . '/' . $safe . '.json';
        if (!is_file($src)) {
            continue;
        }
        $dest = $done . '/' . $safe . '.json';
        if (@rename($src, $dest)) {
            $moved++;
        }
    }
    json_out(200, ['acked' => $moved]);
}

// --- eBay challenge + health ---
if ($method === 'GET') {
    $challenge = (string)($_GET['challenge_code'] ?? '');
    if ($challenge === '') {
        // Ops health (not used by eBay). Distinct from old forwarder 400 Missing challenge_code.
        json_out(200, [
            'service' => 's-mart-ebay-marketplace-deletion',
            'mode' => 'host_only',
            'ok' => true,
            'queue' => [
                'pending_dir' => $pending,
                'pending_count' => count(glob($pending . '/*.json') ?: []),
            ],
            'agent_mode' => (string)($config['agent_mode'] ?? 'off'),
            'hint' => 'Pass challenge_code for eBay verification',
        ]);
    }
    $token = (string)($config['verification_token'] ?? '');
    $endpoint = (string)($config['endpoint'] ?? '');
    if ($token === '' || $endpoint === '') {
        json_out(500, ['error' => 'verification_token_or_endpoint_missing']);
    }
    // eBay: challengeResponse = sha256(challengeCode + verificationToken + endpoint)
    $hash = hash('sha256', $challenge . $token . $endpoint);
    json_out(200, ['challengeResponse' => $hash]);
}

// --- eBay notification POST: persist + ACK (never 502 for dead desktop) ---
if ($method === 'POST') {
    $raw = file_get_contents('php://input') ?: '';
    $payload = json_decode($raw, true);
    if (!is_array($payload)) {
        $payload = ['raw' => $raw];
    }
    $safe = enqueue_payload($pending, $payload, $raw);
    $forward = maybe_forward_agent($config, $raw);
    // Host queue is source of truth. Forward outcome must not change eBay ACK.
    json_out(200, [
        'status' => 'accepted',
        'queued' => $safe,
        'mode' => 'host_only',
        'forward' => $forward,
    ]);
}

json_out(405, ['error' => 'method_not_allowed']);

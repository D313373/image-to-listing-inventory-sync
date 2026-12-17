<?php
/**
 * eBay Marketplace Account Deletion — durable host front door.
 * GET  ?challenge_code=...  → challengeResponse JSON
 * POST body                 → enqueue + 200 ACK (even if desktop is offline)
 * GET  /queue               → desktop drain (Bearer token)
 * POST /queue/ack           → {"ids":[...]} mark drained
 *
 * Map api.example.com/ebay/marketplace-deletion → this script
 * (and /queue, /queue/ack via rewrite or sibling scripts).
 */
declare(strict_types=1);

$configPath = __DIR__ . '/config.php';
if (!is_file($configPath)) {
    http_response_code(500);
    header('Content-Type: application/json');
    echo json_encode(['error' => 'config.php missing']);
    exit;
}
$config = require $configPath;
$queueDir = $config['queue_dir'] ?? (__DIR__ . '/queue');
$pending = $queueDir . '/pending';
$done = $queueDir . '/done';
foreach ([$queueDir, $pending, $done] as $d) {
    if (!is_dir($d)) {
        mkdir($d, 0750, true);
    }
}

function json_out(int $code, array $payload): void
{
    http_response_code($code);
    header('Content-Type: application/json');
    echo json_encode($payload, JSON_UNESCAPED_SLASHES);
    exit;
}

function bearer_ok(array $config): bool
{
    $expected = (string)($config['forward_token'] ?? '');
    if ($expected === '') {
        return false;
    }
    $hdr = $_SERVER['HTTP_AUTHORIZATION'] ?? $_SERVER['REDIRECT_HTTP_AUTHORIZATION'] ?? '';
    if (stripos($hdr, 'Bearer ') === 0 && substr($hdr, 7) === $expected) {
        return true;
    }
    $alt = $_SERVER['HTTP_X_S_MART_FORWARD_TOKEN'] ?? '';
    return hash_equals($expected, (string)$alt);
}

$path = parse_url($_SERVER['REQUEST_URI'] ?? '/', PHP_URL_PATH) ?: '/';
$method = $_SERVER['REQUEST_METHOD'] ?? 'GET';

// --- Queue drain API ---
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

if (str_ends_with($path, '/queue/ack')) {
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
        rename($src, $dest);
        $moved++;
    }
    json_out(200, ['acked' => $moved]);
}

// --- eBay challenge ---
if ($method === 'GET') {
    $challenge = $_GET['challenge_code'] ?? '';
    if ($challenge === '') {
        json_out(200, [
            'service' => 's-mart-ebay-marketplace-deletion',
            'ok' => true,
            'hint' => 'Pass challenge_code for eBay verification',
        ]);
    }
    $token = (string)($config['verification_token'] ?? '');
    $endpoint = (string)($config['endpoint'] ?? '');
    $hash = hash('sha256', $challenge . $token . $endpoint);
    json_out(200, ['challengeResponse' => $hash]);
}

// --- eBay notification POST ---
if ($method === 'POST') {
    $raw = file_get_contents('php://input') ?: '';
    $payload = json_decode($raw, true);
    if (!is_array($payload)) {
        $payload = ['raw' => $raw];
    }
    $meta = $payload['metadata'] ?? [];
    $nid = is_array($meta) ? (string)($meta['notificationId'] ?? $meta['eventId'] ?? '') : '';
    if ($nid === '') {
        $nid = 'n_' . date('YmdHis') . '_' . bin2hex(random_bytes(4));
    }
    $safe = preg_replace('/[^A-Za-z0-9._-]/', '_', $nid);
    $file = $pending . '/' . $safe . '.json';
    if (!is_file($file)) {
        file_put_contents($file, json_encode([
            'enqueued_at' => date('c'),
            'payload' => $payload,
        ], JSON_UNESCAPED_SLASHES | JSON_PRETTY_PRINT));
    }
    // Optional live forward to desktop (best-effort; queue is source of truth)
    $agent = getenv('S_MART_DELETION_AGENT_URL') ?: '';
    if ($agent) {
        $ch = curl_init($agent);
        curl_setopt_array($ch, [
            CURLOPT_POST => true,
            CURLOPT_HTTPHEADER => [
                'Content-Type: application/json',
                'Authorization: Bearer ' . ($config['forward_token'] ?? ''),
            ],
            CURLOPT_POSTFIELDS => $raw,
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_TIMEOUT => 5,
        ]);
        @curl_exec($ch);
        @curl_close($ch);
    }
    json_out(200, ['status' => 'accepted', 'queued' => $safe]);
}

json_out(405, ['error' => 'method_not_allowed']);

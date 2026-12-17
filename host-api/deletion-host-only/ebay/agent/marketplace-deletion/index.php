<?php
/**
 * Former desktop-tunnel forward stub.
 *
 * GOLIATH/desktop is OFF. This path must NOT 502 waiting on trycloudflare.
 * Default: disabled. Optional: mirror persist into the host queue (no forward).
 */
declare(strict_types=1);

header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');

$method = strtoupper((string)($_SERVER['REQUEST_METHOD'] ?? 'GET'));
$mode = 'disabled';

// Optional: if sibling host queue exists, allow persist-only without tunnel.
$hostQueueIndex = dirname(__DIR__, 2) . '/marketplace-deletion/index.php';
$hostConfig = dirname(__DIR__, 2) . '/marketplace-deletion/config.php';
$allowQueue = is_file($hostConfig) && is_file($hostQueueIndex);

if ($method === 'GET') {
    http_response_code(200);
    echo json_encode([
        'service' => 's-mart-ebay-agent-marketplace-deletion',
        'mode' => $mode,
        'ok' => true,
        'desktop_required' => false,
        'hint' => 'Desktop tunnel disabled. Use /ebay/marketplace-deletion (host queue).',
    ], JSON_UNESCAPED_SLASHES);
    exit;
}

if ($method === 'POST') {
    // Persist into host queue by including its enqueue logic via config+dirs,
    // without invoking any agent URL.
    if ($allowQueue) {
        /** @var array $config */
        $config = require $hostConfig;
        $queueDir = (string)($config['queue_dir'] ?? (dirname(__DIR__, 2) . '/marketplace-deletion/queue'));
        $pending = $queueDir . '/pending';
        if (!is_dir($pending)) {
            @mkdir($pending, 0750, true);
        }
        $raw = file_get_contents('php://input') ?: '';
        $payload = json_decode($raw, true);
        if (!is_array($payload)) {
            $payload = ['raw' => $raw];
        }
        $meta = $payload['metadata'] ?? [];
        $nid = is_array($meta) ? (string)($meta['notificationId'] ?? $meta['eventId'] ?? '') : '';
        if ($nid === '') {
            $nid = 'agent_' . date('YmdHis') . '_' . bin2hex(random_bytes(4));
        }
        $safe = preg_replace('/[^A-Za-z0-9._-]/', '_', $nid) ?: ('agent_' . bin2hex(random_bytes(6)));
        $file = $pending . '/' . $safe . '.json';
        if (!is_file($file) && is_dir($pending)) {
            file_put_contents($file, json_encode([
                'enqueued_at' => date('c'),
                'source' => 'agent_path_disabled_mirror',
                'payload' => $payload,
            ], JSON_UNESCAPED_SLASHES | JSON_PRETTY_PRINT));
        }
        http_response_code(200);
        echo json_encode([
            'status' => 'accepted',
            'mode' => 'host_queue_mirror',
            'queued' => $safe,
            'desktop_required' => false,
        ], JSON_UNESCAPED_SLASHES);
        exit;
    }

    http_response_code(200);
    echo json_encode([
        'status' => 'disabled',
        'mode' => $mode,
        'desktop_required' => false,
        'hint' => 'Deploy /ebay/marketplace-deletion host queue; agent tunnel not used.',
    ], JSON_UNESCAPED_SLASHES);
    exit;
}

http_response_code(405);
echo json_encode(['error' => 'method_not_allowed']);

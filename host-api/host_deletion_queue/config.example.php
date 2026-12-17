<?php
// Copy to config.php on the host (do not commit secrets).
return [
    'verification_token' => '<REDACTED>',
    'endpoint' => 'https://api.example.com/ebay/marketplace-deletion',
    'forward_token' => '<REDACTED>',
    // Relative to this folder:
    'queue_dir' => __DIR__ . '/queue',
];

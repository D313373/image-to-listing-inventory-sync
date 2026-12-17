<?php
/**
 * Copy to config.php on the host (do NOT commit secrets).
 *
 * Preserve the EXISTING Hostinger verification_token + endpoint that already
 * pass eBay challenge (live GET ?challenge_code=… returns 200 today).
 * Do not invent tokens, RuNames, or change the eBay-facing endpoint URL.
 */
return [
    // Same value already configured on api.example.com for challenge hash.
    'verification_token' => '<PASTE_EXISTING_EBAY_MARKETPLACE_DELETION_VERIFICATION_TOKEN>',

    // Must match the URL registered with eBay Marketplace Account Deletion.
    'endpoint' => 'https://api.example.com/ebay/marketplace-deletion',

    // Bearer for optional /queue + /queue/ack drain (desktop catch-up later).
    // Reuse existing EBAY_DELETION_FORWARD_TOKEN / queue token if present on host.
    'forward_token' => '<PASTE_EXISTING_QUEUE_OR_FORWARD_TOKEN_IF_ANY>',
    'queue_token' => '<OPTIONAL_ALIAS_SAME_AS_FORWARD_TOKEN>',

    // HOST-ONLY default: do not forward to desktop/GOLIATH tunnel.
    // Values: off | best_effort  (best_effort never fails the eBay ACK)
    'agent_mode' => 'off',
    'agent_url' => '', // leave empty; was S_MART_DELETION_AGENT_URL / trycloudflare
    'agent_timeout_sec' => 2,

    'queue_dir' => __DIR__ . '/queue',
];

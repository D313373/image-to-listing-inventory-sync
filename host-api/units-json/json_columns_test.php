<?php
/** Run: php host-api/units-json/json_columns_test.php */
require __DIR__ . '/json_columns.php';

function ok($c, $m) { if (!$c) { fwrite(STDERR, "FAIL: $m\n"); exit(1); } }
function valid($s) { if ($s === null) return true; json_decode($s); return json_last_error() === JSON_ERROR_NONE; }

// INSERT: omitted columns, '' and null never reach the DB as ''
$ins = ms_units_json_row(['source' => 'discord', 'item_specifics' => '', 'ebay_offer' => null], true);
foreach (MS_UNITS_JSON_COLUMNS as $c) {
    ok(array_key_exists($c, $ins), "insert has $c");
    ok($ins[$c] !== '' && valid($ins[$c]), "insert $c valid");
}
ok($ins['ebay_inventory_item'] === '{}' && $ins['ebay_offer'] === '{}', 'NOT NULL columns -> {}');
ok($ins['item_specifics'] === null && $ins['source_payload'] === null && $ins['ebay_sync_meta'] === null, 'nullable -> NULL');

// UPDATE: only present keys; '' / null / invalid text normalized
$upd = ms_units_json_row(['item_specifics' => '', 'ebay_offer' => '', 'ebay_inventory_item' => 'not json',
    'ebay_sync_meta' => ['intake' => ['state' => 'drafted']], 'ebay_offer_listing' => '{"a":1}', 'source_payload' => '{bad'], false);
ok(array_keys($upd) === ['item_specifics', 'source_payload', 'ebay_inventory_item', 'ebay_offer', 'ebay_offer_listing', 'ebay_sync_meta'], 'update keys');
ok($upd['item_specifics'] === null && $upd['source_payload'] === null, 'update nullable blank/invalid -> NULL');
ok($upd['ebay_offer'] === '{}' && $upd['ebay_inventory_item'] === '{}', 'update NOT NULL blank/invalid -> {}');
ok($upd['ebay_sync_meta'] === '{"intake":{"state":"drafted"}}', 'arrays/objects json_encode');
ok($upd['ebay_offer_listing'] === '{"a":1}', 'valid JSON string passes through');
ok(ms_units_json_row(['title' => 'x'], false) === [], 'update without JSON keys touches nothing');

// a column the table does not have is never returned (live table has no specs_json, and may lack others)
$cols = array_values(array_diff(MS_UNITS_JSON_COLUMNS, ['ebay_product_compatibility']));
$ins2 = ms_units_json_row(['ebay_product_compatibility' => '{"a":1}'], true, $cols);
ok(!array_key_exists('ebay_product_compatibility', $ins2) && count($ins2) === count($cols), 'insert skips columns the table lacks');
ok(!array_key_exists('specs_json', ms_units_json_row(['specs_json' => ''], true)), 'specs_json is not a JSON column');

// misc
ok(ms_units_json_value('ebay_offer', []) === '{}', 'empty array -> {}');
ok(ms_units_json_value('item_specifics', ['Brand' => ['x']]) === '{"Brand":["x"]}', 'aspects encode');
ok(ms_units_json_value('item_specifics', [1, 2]) === '[1,2]', 'list encodes');
ok(ms_units_json_value('source_payload', 'null') === null && ms_units_json_value('ebay_offer', 'null') === '{}', "'null' text treated as null");
ok(ms_units_json_value('source_payload', '5') === '5', 'valid scalar passes');
ok(ms_units_json_value('source_payload', NAN) === null, 'NaN -> NULL');
echo "ok units JSON columns (php)\n";

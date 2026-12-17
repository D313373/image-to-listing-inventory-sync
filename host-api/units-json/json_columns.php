<?php
/**
 * JSON_VALID-safe values for inventory_units JSON columns (MariaDB: CHECK (json_valid(col))).
 *
 * '' fails the CHECK. Call ms_units_json_row() on the FINAL column values (after any PATCH deep-merge,
 * right before binding) for both INSERT and UPDATE, so no write path (create, update, bulk, import,
 * retire, media side effects) can bind ''.
 *
 *   INSERT: $cols = ms_units_json_row($body, true);   // every JSON column present, valid
 *   UPDATE: $cols = ms_units_json_row($merged, false); // only the keys present in $merged
 *   then bind each $cols[col] (string|null) as a normal text parameter.
 */

const MS_UNITS_JSON_COLUMNS = [
    'item_specifics', 'source_payload', 'ebay_inventory_item', 'ebay_offer',
    'ebay_offer_listing', 'ebay_product_compatibility', 'ebay_sync_meta',
];
const MS_UNITS_JSON_NOT_NULL = ['ebay_inventory_item', 'ebay_offer'];

/** One column value -> valid JSON text, or null for a nullable column. NOT NULL columns get '{}'. */
function ms_units_json_value(string $col, $v): ?string
{
    $fallback = in_array($col, MS_UNITS_JSON_NOT_NULL, true) ? '{}' : null;

    if (is_array($v) || is_object($v)) {
        if ($v === []) {
            return '{}';
        }
        $s = json_encode($v, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_PARTIAL_OUTPUT_ON_ERROR);
        return $s === false ? '{}' : $s;
    }
    if (is_bool($v) || is_int($v)) {
        return json_encode($v);
    }
    if (is_float($v)) {
        return is_finite($v) ? json_encode($v) : $fallback;
    }
    if (is_string($v) && trim($v) !== '') {
        $d = json_decode($v);
        if (json_last_error() === JSON_ERROR_NONE && $d !== null) {
            return $v;
        }
    }
    return $fallback;
}

/**
 * @param string[]|null $tableColumns the table's real columns (SHOW COLUMNS); a JSON column the table lacks is never returned
 * @return array<string,?string> col => JSON text|null (insert: all columns; update: only keys present in $row)
 */
function ms_units_json_row(array $row, bool $insert, ?array $tableColumns = null): array
{
    $out = [];
    foreach (MS_UNITS_JSON_COLUMNS as $col) {
        if ($tableColumns !== null && !in_array($col, $tableColumns, true)) {
            continue;
        }
        if (!array_key_exists($col, $row)) {
            if ($insert) {
                $out[$col] = ms_units_json_value($col, null);
            }
            continue;
        }
        $out[$col] = ms_units_json_value($col, $row[$col]);
    }
    return $out;
}

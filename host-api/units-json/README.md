# units JSON columns (server side)

`api.example.com` source is not in this repo; `json_columns.php` is the drop-in for it.
Every write to `inventory_units` (POST /v1/units, PATCH /v1/units/{id}, bulk, import, retire) must pass the
final column values through `ms_units_json_row($values, $isInsert)` right before binding.

- INSERT: all 7 JSON columns bound (pass the table's real column list as the 3rd arg to skip any the table lacks); omitted/''/null/invalid -> `'{}'` (NOT NULL: `ebay_inventory_item`, `ebay_offer`) or `NULL`.
- UPDATE: only keys present; same normalization. Run it AFTER the deep-merge, on the merged value.
- arrays/objects -> `json_encode`; valid JSON strings pass through.

Test: `php host-api/units-json/json_columns_test.php`. DB heal + defaults: `heal-json-columns.sql`.

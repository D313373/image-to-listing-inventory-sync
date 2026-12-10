# Runtime processed_ids.json lives here on the VPS. Do not wipe with inventory.

To reprocess one message (e.g. uid=17 after a WRITE fix), remove **that key only** §0 (`EmailState.unmark_uid` / exact-key pop). Never `rm` this file.

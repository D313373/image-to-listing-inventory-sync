Hostinger / api.example.com — durable deletion queue
===========================================================

Problem: if the warehouse PowerShell is closed, a desktop-only listener
misses Marketplace Account Deletion POSTs. eBay still needs a timely ACK.

Solution (this folder):
  1) eBay → https://api.example.com/ebay/marketplace-deletion
       GET  challenge (hash with verification token + endpoint)
       POST notification → save JSON into queue/pending/ → ACK 200 to eBay
  2) Desktop run_intake drains:
       GET  /ebay/marketplace-deletion/queue   (Bearer EBAY_DELETION_FORWARD_TOKEN)
       POST /ebay/marketplace-deletion/queue/ack  {"ids":[...]}
       then ebay_pii_purge locally (deterministic — no Cursor agent)

Deploy
------
Copy these PHP files onto the Hostinger site that serves api.example.com,
under a path that maps to /ebay/marketplace-deletion (adjust rewrite as needed).

Set env / config.php:
  verification_token = same as EBAY_MARKETPLACE_DELETION_VERIFICATION_TOKEN
  endpoint           = https://api.example.com/ebay/marketplace-deletion
  forward_token      = same as EBAY_DELETION_FORWARD_TOKEN on the desktop

Desktop tools/.env:
  EBAY_DELETION_QUEUE_PULL_URL=https://api.example.com/ebay/marketplace-deletion/queue
  EBAY_DELETION_QUEUE_ACK_URL=https://api.example.com/ebay/marketplace-deletion/queue/ack
  EBAY_DELETION_FORWARD_TOKEN=<REDACTED>

Optional: host may still FORWARD to the desktop agent URL when online, but
queue-on-host is the durability guarantee.

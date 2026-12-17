# S-Mart seller reply style (one-shot study)

Source: Trading `GetMemberMessages` **Answered** ASQ on live catalog item IDs
(2026-11-25). eBay returns seller text in a plain `<Response>...</Response>`
node. Sampled **17** answered exchanges (~8–12 clear seller-side replies after
filtering out inverted seller-initiated rows). Also aligned with existing
thank-you / Best Offer notes in this repo.

**Runtime:** this file is loaded once per process and applied deterministically.
Do **not** re-fetch history or call an LLM on every poll.

## Tone highlights

- Short and direct — often one line (“Yes”, “Yah I can do that”, “Thank you!”).
- Casual first person (“I”, “I’ll”, “We’ve”) more than corporate “we are pleased”.
- Ops-honest when delayed or checking stock (“sorry”, “let me check”, “not everything has been posted yet”).
- Practical problem-solving (combine ship, free ship, tracking) over marketing.
- Warm but not salesy; contractions OK; no emoji walls or formal legalese in ASQ.

## Do

1. Answer the ask first in the opening line (Yes / No / price / fact).
2. Keep replies brief (1–3 short sentences unless listing 1–2 alternatives).
3. Use plain language and contractions (“I’ll”, “We’ve”, “don’t”).
4. If unsure about stock/shipping, say you’ll check — don’t invent.
5. Offer at most 1–2 concrete next steps or alternate live listings with links.

## Don’t

1. Don’t write long essays or repeat the listing title back.
2. Don’t sound like a corporate ticket bot (“We apologize for any inconvenience…”).
3. Don’t invent chargers, ETA, tracking, or inventory you don’t have.
4. Don’t spam many alternate SKUs — two max.
5. Don’t invent a sale from Messages — if a price works, tell them to Buy It Now / send a Best Offer so checkout (and catalog Sold sync) can complete.

## Price asks in ASQ (same bands as Best Offer)

Auto-replies may counter / accept / decline numeric price asks using the same
rules as `best_offers.py` (near-list accept, 90% then 85% counters, below-floor
decline). Keep those replies short; always point Accept toward BIN/Best Offer
checkout — ASQ text never marks stock Sold by itself.

## Example shapes (for auto-reply authors)

- Charger / yes-no: `Yes — it includes the charger.` / `I don’t show a charger in our notes on this one — check the listing photos.`
- Stock check: `Let me check our stock — not everything is posted yet.`
- Alt listing: lead with the fact we don’t have that brand, then one similar live link.
- Price ask: `Appreciate the offer! We can do $X — Buy It Now or send a Best Offer at that price.`
- Thanks: `Thank you!`

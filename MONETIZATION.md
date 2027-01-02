# 9 Lyfe Music — Monetization Plan 💸

**Design principle: artists prosper first, the platform prospers from that.**
Every revenue feature below is priced so a creator would choose it voluntarily
over the alternatives (labels, DistroKid-only distribution, Bandcamp's 15%,
Patreon’s ~8–12% + processing, etc.).

## The headline split — 90 / 10

| Sale of $10.00 | Amount |
|---|---|
| Artist receives | **$9.00 (90%)** |
| 9 Lyfe platform fee | $1.00 (10%) |
| Fan pays | $10.00 (fee is *never* added on top for fans) |

- The split is snapshotted onto every order item at purchase time
  (`platform_fee_cents` / `artist_net_cents`), so a future fee change can
  never rewrite history. Any fee change applies only to future sales, with
  60 days' notice to creators.
- Card processing (~2.9% + 30¢ per order, charged by Stripe) is itemized on
  payout statements. Early on the platform absorbs small-order drag and
  nudges fans toward bundles/wallets; statements always show gross → fee →
  processing → net, line by line. No hidden deductions, ever.

## Revenue streams (in launch order)

1. **Transaction fee — 10%** on track sales, merch, and digital goods.
   The primary engine. Scales only when creators earn.
2. **Advertising — 100% platform.** CPM campaigns in feed/sidebar/player/hero,
   always labeled “SPONSORED”, genre-targeted. This subsidizes free creator
   accounts. Future opt-in: brands sponsor an individual creator's page and
   split that placement **70% creator / 30% platform** — launching only for
   creators who explicitly opt in.
3. **Creator Pro (phase 2, optional $12/mo).** Not a paywall — a discount-and-
   tools upgrade: fee drops **10% → 5%**, advanced analytics, custom creator
   subdomain, priority feed placement, larger upload allowance. Breakeven for
   an artist is ~$240/mo in sales, so only sellers who gain from it subscribe.
4. **Tips & fan memberships (phase 2).** 90/10, same split, recurring fan support.
5. **Sync & licensing marketplace (phase 3).** Free listings; 15% success fee
   only when a license closes. Brands/film pay for discovery, creators pay
   nothing upfront.

## Unit economics — honesty check 📊

Stripe processing is the silent killer of cheap music sales, so do the math:

| Scenario | Gross | Platform fee (10%) | Processing est. | What’s left |
|---|---|---|---|---|
| 1,000 orders × $3 basket | $3,000 | $300 | ~$387 | **−$87** ⚠️ |
| 1,000 orders × $12 basket | $12,000 | $1,200 | ~$648 | **+$552** ✅ |
| 1M ad impressions @ $5 CPM | — | — | — | **$5,000** ✅ |

Takeaways baked into the roadmap: encourage bundles (vinyl + download),
price floors that nudge $1.49+ single tracks, wallets in phase 2, and ads
carrying the free tier while sales volume builds.

## Payouts

- **Now:** every sale writes a payout-ledger row (gross / fee / net). Creator
  Studio shows net payout live. The owner pays out monthly from the ledger
  (`GET /api/payouts/me` per creator) until automated payouts launch.
- **Phase 2:** Stripe Connect Express — creators onboard once (KYC/tax),
  then automatic weekly payouts over a low $25 threshold (on request: $10).
  The `stripe_account_id` column already exists on `users`.

## Artist protections (public commitments worth publishing)

1. 90% is the *starting* split — it can only improve for creators (Pro = 95%).
2. Fee changes: prospective only, 60+ days' notice, never retroactive.
3. Creators set their own prices and can leave anytime; their fan/follower
   list export is a phase-2 feature we intend to honor.
4. Ads never disguise themselves as content, and creator pages are ad-free
   unless the creator opts into sponsorships.
5. Full line-item statements for every cent (gross, fee, processing, net).

## Going live with payments (Stripe)

Code is ready; it runs in **demo mode** until keys are present.
1. Create a free account at **stripe.com** → copy **test keys**
   (`pk_test_…` / `sk_test_…`) from Developers → API keys
2. On Render: service → **Settings → Environment** add
   `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`, `PLATFORM_FEE_PERCENT=10`
3. Stripe Dashboard → Developers → **Webhooks** → add endpoint
   `https://9lyfemusic.com/api/stripe/webhook`, events
   `checkout.session.completed` + `checkout.session.async_payment_succeeded`,
   copy the signing secret → env `STRIPE_WEBHOOK_SECRET`
4. Test with card `4242 4242 4242 4242` (any future date/CVC) on the live
   site, then swap in **live keys** and repeat the webhook step.
5. Redeploy (Render auto-deploys on GitHub push) and place a real $1 test —
   refund yourself from the Stripe dashboard if you like.

> Never commit keys to GitHub or paste them in chat. Render's env-var store
> is where they belong. This document is product guidance, not tax/legal advice;
> marketplace tax handling (Stripe Tax / facilitator rules) should be reviewed
> with a professional before real payouts at scale.

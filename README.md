# 9 Lyfe Music 🎵

**Own your sound. Sell direct. Build your 9 Lyfe.**

A full-stack music platform for original music creators, artists, and producers to:

- 🎤 Create a creator profile (bio, genre, city, links, brand color)
- 🎵 Upload tracks — by file upload or audio URL — free or priced, with covers, explicit flags and durations
- 🤝 Connect: follow other creators, discover by genre, comment and like
- 🛍️ Sell music & merchandise directly to fans (vinyl, apparel, sample packs, beat licenses…)
- 📻 A personal feed of followed creators + trending
- 🎧 A streaming player with a buy-to-own library (30-second previews on paid tracks)
- 🎛️ A creator Studio: plays, followers, revenue chart, sales feed, and full **create / edit / delete** for tracks, products and campaigns
- 📣 An advertiser portal: CPM campaigns with placement & genre targeting, daily budget caps, live impressions/clicks/CTR/spend reporting, pause-and-resume — clearly labeled “SPONSORED” slots in the feed, sidebar, player and hero

## Run it

```bash
pip install -r requirements.txt
python app.py            # http://localhost:5000  (PORT env var respected)
```

The database (`data/9lyfe.db`) and demo content are created automatically on
first run. **Demo logins** (password `demo1234` for all):

| Account | Email |
|---|---|
| Fan — Alex Rivera | `demo@9lyfe.com` |
| Creator — SOLÉ (R&B, Phoenix) | `sole@9lyfe.com` |
| Advertiser — Sonique Audio | `ads@sonique.com` |

Also seeded: D.Cole Beats, Luna Park, Kai Rivers, The Desert Sons, Zara Moon —
with 14 tracks (SoundHelix preview streams), 8 products, follows, likes,
comments, a week of sales, and 4 live ad campaigns so every screen is alive
on first load.

## How it's built

| Layer | Choice | Why |
|---|---|---|
| API | Flask, JSON under `/api/*` | Dependency-light, easy to shard into services later |
| DB | SQLite (WAL) behind one `db()` factory | Zero-config today; swap the factory for Postgres when traffic grows — schema is already relational with FKs & cascade deletes |
| Auth | Email + PBKDF2-hashed passwords, signed session cookies | Simple now; the session boundary is where JWT/Redis sessions slot in |
| Frontend | Single-page app (`templates/index.html`), no build step | Instant deploys, nothing to compile; API-first so a native app can reuse it |
| Uploads | Local `uploads/` served at `/uploads/*` | The endpoint already returns a URL, so pointing it at S3/Cloudflare R2 + CDN needs no API change |
| Money | Integer cents everywhere, prices always re-read server-side at checkout | No floating-point money bugs, no client-side price tampering |
| Lists | `limit`/`offset` pagination everywhere data can grow | Keeps big catalogs fast |

### Data model

`users` (fans/creators/advertisers — anyone can turn on a creator profile) ·
`follows` · `tracks` · `likes` · `comments` · `merch` · `orders` +
`order_items` (each item snapshots price + creator for payouts/reporting) ·
`ad_campaigns` (bid CPM, daily budget, placement, genre target, impressions,
clicks, status).

## Ads & monetization — how it makes money

1. **Creator sales** — tracks & merch sold direct; today checkout is a demo
   payment flow, ready to drop in Stripe/PayPal. Platform fee can be applied
   as a % on `order_items`.
2. **Advertising (built in, ready to scale)** — an auction per slot scores
   campaigns by `bid × genre relevance`, rotates by impressions served, and
   hard-caps spend at the daily budget. Impressions are counted when an ad is
   served; clicks on interaction. Estimated spend = impressions × CPM/1000.
   Pricing tiers (Launch free → Growth $49/mo → Scale custom) are served from
   `/api/ads/tiers`.
3. **Scaling ads with traction** — as the audience grows: raise CPM floors,
   add frequency capping & pacing, geo/device targeting, conversion tracking,
   creator-collab sponsorships (a creator's store page is premium inventory),
   and self-serve advertiser billing. The `/api/platform` endpoint already
   tracks the traction metrics (users, plays, impressions) advertisers buy.

## Payments & the artist split

Checkout runs in **demo mode** until Stripe keys are set, then switches to
Stripe-hosted Checkout automatically (`STRIPE_SECRET_KEY`,
`STRIPE_PUBLISHABLE_KEY`, `STRIPE_WEBHOOK_SECRET` env vars — see
`MONETIZATION.md`). Every sale snapshots an artist-first split into the
payout ledger: **artists keep 90%**, the platform's configurable fee
(`PLATFORM_FEE_PERCENT`, default 10) is deducted from the sale price, and
the Studio shows gross / fee / net per creator (`/api/payouts/me`).
Ownership and merch stock apply only when Stripe's webhook confirms payment.

## Scaling path

- **Now:** one Flask process + SQLite + local uploads — runs anywhere for $0.
- **Next:** Postgres (change `db()` only), stateless API workers behind a load
  balancer, uploads to object storage + CDN, Redis for sessions/feeds/ad
  frequency caps.
- **Later:** split services (catalog, social graph, orders, ad server),
  background jobs for stats rollups, full-text search (Postgres FTS/Meilisearch),
  and a native iOS/Android client against the same JSON API.

## API quick tour

```
POST /api/auth/register | login | logout        GET  /api/auth/me
PUT  /api/profile                                POST /api/follow/<creator_id>
GET  /api/creators · /api/creators/<id>          GET  /api/feed
GET|POST /api/tracks · PUT|DELETE /api/tracks/<id>
POST /api/tracks/<id>/play|like · GET|POST …/comments
GET|POST /api/merch · PUT|DELETE /api/merch/<id>
POST /api/orders · GET /api/library · GET /api/dashboard
GET  /api/ads?placement=&genre=  (auction)       POST /api/ads/<id>/click
GET|POST /api/ads · PUT|DELETE /api/ads/<id> · GET /api/ads/my|stats|tiers
POST /api/upload (audio/image)                   GET  /api/platform · /api/health
```

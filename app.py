#!/usr/bin/env python3
"""
9 Lyfe Music — backend API
--------------------------
A deliberately small, dependency-light Flask + SQLite service that is
structured so it can scale horizontally:

  * Stateless JSON API under /api/*  (sessions are signed cookies; swap for
    JWT + Redis when you shard the API.  All money is integer cents.)
  * SQLite now, Postgres later — every query goes through db() so the
    connection factory is the single place to change.  Pagination is
    limit/offset everywhere a list can grow.
  * Uploads land on local disk now; the /api/upload contract already returns
    a URL, so pointing it at S3/Cloudflare R2 + CDN later needs no API change.
  * The ad server is a simple auction: eligible campaigns are scored by
    bid x genre-relevance x rotation, budget-capped per day, and throttled
    by a per-placement frequency cap on the client.  That same scoring
    function is where real pacing, targeting and billing plug in.

Run:  pip install -r requirements.txt && python app.py   (port $PORT, default 5000)
"""
import hashlib
import json
import os
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, jsonify, request, session, render_template, send_from_directory
from werkzeug.utils import secure_filename

try:
    import stripe
except Exception:  # payments fall back to demo mode without the library/key
    stripe = None

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "data", "9lyfe.db")
UPLOAD_DIR = os.path.join(BASE, "uploads")
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "9lyfe-dev-secret-change-in-production")
app.config["MAX_CONTENT_LENGTH"] = 60 * 1024 * 1024  # 60 MB uploads
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True


@app.after_request
def allow_preview_framing(response):
    # The live-preview pane embeds the app in an iframe on the preview host;
    # never let framing headers block it.
    response.headers.pop("X-Frame-Options", None)
    response.headers["Content-Security-Policy"] = "frame-ancestors *"
    return response

ALLOWED_AUDIO = {".mp3", ".wav", ".ogg", ".m4a", ".flac"}
ALLOWED_IMG = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}


# ---------------------------------------------------------------- payments config
# Artist-first split: the creator keeps (100 - fee)% of every sale by default.
# The fee is env-configurable so it can be lowered for top creators later
# without a code change. See MONETIZATION.md.
def platform_fee_percent():
    try:
        return min(90.0, max(0.0, float(os.environ.get("PLATFORM_FEE_PERCENT", "10"))))
    except Exception:
        return 10.0


def fee_cents(price_cents):
    return min(price_cents, max(0, int(round(price_cents * platform_fee_percent() / 100))))


def stripe_key():
    return os.environ.get("STRIPE_SECRET_KEY", "")


def payments_live():
    return bool(stripe is not None and stripe_key())


# --------------------------------------------------------------------------- db
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def money(v):
    """Dollars (float/str from a form) -> integer cents."""
    try:
        return max(0, int(round(float(v or 0) * 100)))
    except Exception:
        return 0


SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  salt TEXT NOT NULL,
  name TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'fan',            -- fan | creator | advertiser
  is_creator INTEGER NOT NULL DEFAULT 0,
  bio TEXT DEFAULT '', genre TEXT DEFAULT 'All Genres', location TEXT DEFAULT '',
  website TEXT DEFAULT '', cover_url TEXT DEFAULT '', avatar_color TEXT DEFAULT '#8b5cf6',
  emoji TEXT DEFAULT '🎵', created_at TEXT NOT NULL,
  stripe_account_id TEXT DEFAULT ''        -- future Stripe Connect payouts
);
CREATE TABLE IF NOT EXISTS follows(
  follower_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  following_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  PRIMARY KEY(follower_id, following_id));
CREATE TABLE IF NOT EXISTS tracks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  creator_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title TEXT NOT NULL, genre TEXT NOT NULL DEFAULT 'Pop',
  description TEXT DEFAULT '', audio_url TEXT NOT NULL DEFAULT '',
  cover_url TEXT DEFAULT '', duration TEXT DEFAULT '3:00',
  price_cents INTEGER NOT NULL DEFAULT 0, plays INTEGER NOT NULL DEFAULT 0,
  explicit INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS likes(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
  PRIMARY KEY(user_id, track_id));
CREATE TABLE IF NOT EXISTS comments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  body TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS merch(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  creator_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'Merch',
  description TEXT DEFAULT '', price_cents INTEGER NOT NULL DEFAULT 0,
  stock INTEGER NOT NULL DEFAULT 0, image_url TEXT DEFAULT '',
  emoji TEXT DEFAULT '🛍️', color TEXT DEFAULT '#8b5cf6', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  buyer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  total_cents INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
  payment_status TEXT NOT NULL DEFAULT 'paid',  -- paid | pending
  stripe_session_id TEXT DEFAULT '', stripe_payment_intent TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS order_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  item_type TEXT NOT NULL,               -- track | merch
  item_id INTEGER NOT NULL,
  price_cents INTEGER NOT NULL DEFAULT 0,
  creator_id INTEGER NOT NULL DEFAULT 0,
  platform_fee_cents INTEGER NOT NULL DEFAULT 0,
  artist_net_cents INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS ad_campaigns(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  advertiser_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  brand TEXT NOT NULL, title TEXT NOT NULL, copy TEXT DEFAULT '',
  cta_label TEXT DEFAULT 'Learn more', cta_url TEXT DEFAULT '#',
  image_url TEXT DEFAULT '', emoji TEXT DEFAULT '📣',
  placement TEXT NOT NULL DEFAULT 'feed',     -- feed | sidebar | player | hero
  genre_target TEXT NOT NULL DEFAULT 'All Genres',
  bid_cpm_cents INTEGER NOT NULL DEFAULT 500, -- price per 1,000 impressions
  daily_budget_cents INTEGER NOT NULL DEFAULT 2000,
  impressions INTEGER NOT NULL DEFAULT 0, clicks INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active',      -- active | paused | draft
  ends_at TEXT DEFAULT '', created_at TEXT NOT NULL);
"""


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 120_000).hex()
    return h, salt


def add_user(c, email, password, name, role="fan", is_creator=0, **kw):
    h, salt = hash_pw(password)
    c.execute(
        "INSERT INTO users(email,password_hash,salt,name,role,is_creator,bio,genre,location,website,cover_url,avatar_color,emoji,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (email.lower(), h, salt, name, role, is_creator, kw.get("bio", ""), kw.get("genre", "All Genres"),
         kw.get("location", ""), kw.get("website", ""), kw.get("cover_url", ""),
         kw.get("avatar_color", "#8b5cf6"), kw.get("emoji", "🎵"), now()))
    return c.execute("SELECT id FROM users WHERE email=?", (email.lower(),)).fetchone()["id"]


def migrate(c):
    """Add payment columns to pre-existing databases (idempotent)."""
    def add(table, col, decl):
        cols = [r["name"] for r in c.execute(f"PRAGMA table_info({table})").fetchall()]
        if col not in cols:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    add("users", "stripe_account_id", "TEXT DEFAULT ''")
    add("orders", "payment_status", "TEXT DEFAULT 'paid'")
    add("orders", "stripe_session_id", "TEXT DEFAULT ''")
    add("orders", "stripe_payment_intent", "TEXT DEFAULT ''")
    add("order_items", "platform_fee_cents", "INTEGER NOT NULL DEFAULT 0")
    add("order_items", "artist_net_cents", "INTEGER NOT NULL DEFAULT 0")
    # Backfill the artist/platform split on historical paid sales.
    pct = platform_fee_percent()
    c.execute("UPDATE order_items SET platform_fee_cents=CAST(price_cents*?/100.0+0.5 AS INTEGER), "
              "artist_net_cents=price_cents-CAST(price_cents*?/100.0+0.5 AS INTEGER) "
              "WHERE price_cents>0 AND artist_net_cents=0", (pct, pct))


def seed():
    c = db()
    c.executescript(SCHEMA)
    migrate(c)
    if c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]:
        c.close(); return
    demo = add_user(c, "demo@9lyfe.com", "demo1234", "Alex Rivera", "fan", emoji="🎧", avatar_color="#22c55e", genre="R&B")
    maya = add_user(c, "sole@9lyfe.com", "demo1234", "SOLÉ", "creator", 1, emoji="🌙", avatar_color="#a855f7",
                    bio="R&B singer-songwriter from Phoenix. Late-night soul, desert heat, diary entries turned into demos.",
                    genre="R&B", location="Phoenix, AZ", website="https://sole.music")
    cole = add_user(c, "dcole@9lyfe.com", "demo1234", "D.Cole Beats", "creator", 1, emoji="🔥", avatar_color="#f97316",
                    bio="Producer. I make beats artists actually finish songs on. Custom production + mixing opens monthly.",
                    genre="Hip-Hop", location="Atlanta, GA")
    luna = add_user(c, "luna@9lyfe.com", "demo1234", "Luna Park", "creator", 1, emoji="🌸", avatar_color="#ec4899",
                    bio="Indie-pop daydreamer. Bedroom recordings, big choruses, tiny ukulele that refuses to stay in tune.",
                    genre="Indie Pop", location="Los Angeles, CA")
    kai = add_user(c, "kai@9lyfe.com", "demo1234", "Kai Rivers", "creator", 1, emoji="⚡", avatar_color="#06b6d4",
                    bio="Electronic producer. Warehouse energy, hand-built synths, and 128 BPM of pure forward motion.",
                    genre="Electronic", location="Austin, TX")
    sons = add_user(c, "desertsons@9lyfe.com", "demo1234", "The Desert Sons", "creator", 1, emoji="🌵", avatar_color="#eab308",
                    bio="Rock band from Tucson. Telecasters, harmonies, and songs about highways that never end.",
                    genre="Rock", location="Tucson, AZ")
    zara = add_user(c, "zara@9lyfe.com", "demo1234", "Zara Moon", "creator", 1, emoji="✨", avatar_color="#f43f5e",
                    bio="Afrobeats x pop. Dance-floor melodies from Houston to Lagos, written in two languages at once.",
                    genre="Afrobeats", location="Houston, TX")
    brand = add_user(c, "ads@sonique.com", "demo1234", "Sonique Audio", "advertiser", emoji="🎧", avatar_color="#38bdf8",
                     bio="Advertiser demo account — this is who buys ad placements on 9 Lyfe.")
    add_user(c, "jules@9lyfe.com", "demo1234", "Jules Tran", "fan", emoji="🦊", avatar_color="#14b8a6")

    # demo follows so the feed is alive on first login
    for a, b in [(demo, maya), (demo, luna), (demo, cole), (demo, sons), (maya, luna), (luna, zara), (cole, kai)]:
        c.execute("INSERT OR IGNORE INTO follows VALUES(?,?)", (a, b))

    tracks = [
        (maya, "Midnight in the Desert", "R&B", "Written in one sitting at 2am after a drive out to-user. A slow-burn confession.", 1, 0, 48213, "3:47", 0),
        (maya, "Golden Hourstatic", "R&B", "Summer groove about catching feelings at sunset. Produced with D.Cole.", 2, 149, 31908, "3:12", 0),
        (cole, "Pocket Full of 808s", "Hip-Hop", "Beat tape opener. Free for non-commercial use — buy the license on 9 Lyfe.", 3, 99, 55402, "2:58", 1),
        (cole, "Studio Confessional", "Hip-Hop", "A freestyle over a dusty soul sample I found in my grandfather's record crate.", 4, 0, 27110, "4:05", 1),
        (luna, "Paper Planes & Postcards", "Indie Pop", "The song I wrote to my pen pal of six years. Ukulele, glockenspiel, zero chill.", 5, 129, 39876, "3:33", 0),
        (luna, "Birthday Cake (for One)", "Indie Pop", "Sad-pop about celebrating alone and honestly? Thriving.", 6, 0, 18544, "3:21", 0),
        (kai, "Voltage Bloom", "Electronic", "Built from a modular patch and a recording of lightning over Lady Bird Lake.", 7, 199, 44731, "4:44", 0),
        (kai, "Run the Night Circuit", "Electronic", "128 BPM warehouse closer. Tested live in Austin, works every time.", 8, 149, 29665, "3:58", 0),
        (sons, "Highway 85", "Rock", "Three chords, a Telecaster, and the road between Tucson and Ajo. Our live opener.", 9, 0, 22187, "4:12", 0),
        (sons, "Cactus Flower Crown", "Rock", "Folk-rock harmonies about blooming where nobody expects you to.", 10, 99, 15420, "3:36", 0),
        (zara, "Lagos to Houston", "Afrobeats", "Two flights, one dancefloor. Shoutout to everyone living between two homes.", 11, 149, 51266, "3:09", 0),
        (zara, "Moonlight Market", "Afrobeats", "Log drums meet a night market in Surulere. Turn it up.", 12, 0, 33098, "3:27", 0),
        (maya, "Slow Frequency", "Soul", "Old-soul ballad recorded live with a 6-piece band in one take.", 13, 249, 12877, "4:31", 0),
        (cole, "Producer's Prayer", "Soul", "Sampled gospel keys, confessional verses. My most personal beat yet.", 14, 299, 10654, "3:51", 1),
    ]
    track_ids = []
    for creator, title, genre, desc, n, price, plays, dur, expl in tracks:
        c.execute("INSERT INTO tracks(creator_id,title,genre,description,audio_url,cover_url,duration,price_cents,plays,explicit,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (creator, title, genre, desc,
                   f"https://www.soundhelix.com/examples/mp3/SoundHelix-Song-{n}.mp3", "", dur, price, plays, expl,
                   (datetime.now(timezone.utc) - timedelta(days=len(track_ids) * 3 + 2)).isoformat(timespec="seconds")))
        track_ids.append(c.execute("SELECT last_insert_rowid() id").fetchone()["id"])

    # likes + comments so tracks feel social
    for t in track_ids:
        for u in [demo, maya, luna, cole, kai, zara]:
            if (t + u) % 3:
                c.execute("INSERT OR IGNORE INTO likes VALUES(?,?)", (u, t))
    comments = [("This bridge lives in my head rent-free.", demo), ("Instant playlist add. 🔥", luna),
                ("The production on this is so clean — what did you mix on?", cole),
                ("Played this three times in a row on my drive home.", demo),
                ("SOLÉ never misses. New favorite.", zara)]
    for i, t in enumerate(track_ids[:6]):
        body, u = comments[i % len(comments)]
        c.execute("INSERT INTO comments(track_id,user_id,body,created_at) VALUES(?,?,?,?)", (t, u, body, now()))

    merch = [
        (maya, "SOLÉ — Midnight Vinyl LP", "Vinyl", "180g pressing of Midnight in the Desert with 8-page lyric booklet.", 3499, 42, "💿", "#a855f7"),
        (maya, "SOLÉ Desert Moon Hoodie", "Apparel", "Heavyweight hoodie, embroidered moon logo. Unisex S–XXL.", 6400, 18, "🧥", "#7c3aed"),
        (cole, "D.Cole Producer Pack Vol. 3", "Digital", "60 royalty-free loops & one-shots from the Pocket Full of 808s sessions.", 2900, 999, "🎚️", "#f97316"),
        (luna, "Luna Park Postcard Tee", "Apparel", "Vintage-wash tee with hand-drawn postcard artwork from the Paper Planes tour.", 3200, 27, "👕", "#ec4899"),
        (kai, "Voltage Bloom Tour Poster", "Print", "18×24 foil poster from the Run the Night Circuit warehouse shows.", 1800, 60, "🖼️", "#06b6d4"),
        (sons, "The Desert Sons — Cactus Cap", "Merch", "Embroidered cactus cap, adjustable strap, made in Tucson.", 2400, 35, "🧢", "#eab308"),
        (zara, "Lagos to Houston Hoodie", "Apparel", "Skyline-to-skyline artwork. 10% of profits fund girls' music programs in Houston.", 6800, 12, "🧥", "#f43f5e"),
        (maya, "Signed Lyric Sheet — Slow Frequency", "Print", "Hand-signed lyric sheet from the live-band session. Limited edition of 100.", 1500, 8, "✍️", "#c084fc"),
    ]
    merch_ids = []
    for creator, name, cat, desc, price, stock, emoji, color in merch:
        c.execute("INSERT INTO merch(creator_id,name,category,description,price_cents,stock,emoji,color,created_at)"
                  " VALUES(?,?,?,?,?,?,?,?,?)", (creator, name, cat, desc, price, stock, emoji, color, now()))
        merch_ids.append(c.execute("SELECT last_insert_rowid() id").fetchone()["id"])

    # seeded orders spread over the last week so dashboards/charts have a pulse
    buyers = [demo, 9]
    for i in range(18):
        day = datetime.now(timezone.utc) - timedelta(days=i % 7, hours=i % 11)
        buyer = buyers[i % 2]
        items = [(track_ids[i % len(track_ids)], "track"), (merch_ids[i % len(merch_ids)], "merch")][i % 2:]
        c.execute("INSERT INTO orders(buyer_id,total_cents,created_at) VALUES(?,?,?)", (buyer, 0, day.isoformat(timespec="seconds")))
        oid = c.execute("SELECT last_insert_rowid() id").fetchone()["id"]
        total = 0
        for item_id, typ in items:
            if typ == "track":
                r = c.execute("SELECT price_cents,creator_id FROM tracks WHERE id=?", (item_id,)).fetchone()
            else:
                r = c.execute("SELECT price_cents,creator_id FROM merch WHERE id=?", (item_id,)).fetchone()
            if r and r["price_cents"]:
                _fee = fee_cents(r["price_cents"])
                c.execute("INSERT INTO order_items(order_id,item_type,item_id,price_cents,creator_id,platform_fee_cents,artist_net_cents) VALUES(?,?,?,?,?,?,?)",
                          (oid, typ, item_id, r["price_cents"], r["creator_id"], _fee, r["price_cents"] - _fee))
                total += r["price_cents"]
        c.execute("UPDATE orders SET total_cents=? WHERE id=?", (total, oid))

    ads = [
        (brand, "Sonique", "Hear every 808. Literally.", "Studio-grade wireless headphones tuned by producers, for producers. 45-hour battery.", "Shop the drop", "https://example.com", "🎧", "sidebar", "All Genres", 650, 22000, 18420, 412),
        (brand, "Sonique", "Midnight in the Desert sounds better here", "SOLÉ's new record, mixed for Sonique drivers. Listen free on 9 Lyfe.", "Listen now", "#discover", "🎧", "feed", "R&B", 800, 26000, 12305, 388),
        (brand, "BeatLab", "3 free plugins for your next beat", "BeatLab's festival pack: saturation, width and groove — free through Friday.", "Get free plugins", "https://example.com", "🎚️", "player", "Hip-Hop", 500, 21000, 20110, 503),
        (brand, "Phoenix Fest", "Phoenix Fest 2026 — early birds", "SOLÉ, Kai Rivers and 40+ desert acts. Early-bird weekend passes on sale now.", "Get tickets", "https://example.com", "🎪", "hero", "All Genres", 900, 26000, 9870, 296),
    ]
    for a in ads:
        keys = ("advertiser_id", "brand", "title", "copy", "cta_label", "cta_url", "emoji", "placement",
                "genre_target", "bid_cpm_cents", "daily_budget_cents", "impressions", "clicks")
        c.execute("INSERT INTO ad_campaigns(advertiser_id,brand,title,copy,cta_label,cta_url,emoji,placement,genre_target,"
                  "bid_cpm_cents,daily_budget_cents,impressions,clicks,status,ends_at,created_at) "
                  "VALUES(:advertiser_id,:brand,:title,:copy,:cta_label,:cta_url,:emoji,:placement,:genre_target,"
                  ":bid_cpm_cents,:daily_budget_cents,:impressions,:clicks,'active','',:created_at)",
                  {**dict(zip(keys, a)), "created_at": now()})
    c.commit(); c.close()


init_db = seed  # seed() creates schema too


# --------------------------------------------------------------------------- helpers
def user_row(uid):
    c = db()
    r = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    c.close()
    return r


def public_user(r, c=None):
    """Serialize a user row; adds follower/following counts when cheap."""
    if r is None:
        return None
    d = dict(r)
    d.pop("password_hash", None); d.pop("salt", None)
    d["is_creator"] = bool(d.get("is_creator"))
    if c is not None:
        d["followers"] = c.execute("SELECT COUNT(*) n FROM follows WHERE following_id=?", (d["id"],)).fetchone()["n"]
        d["following"] = c.execute("SELECT COUNT(*) n FROM follows WHERE follower_id=?", (d["id"],)).fetchone()["n"]
        d["track_count"] = c.execute("SELECT COUNT(*) n FROM tracks WHERE creator_id=?", (d["id"],)).fetchone()["n"]
        d["total_plays"] = c.execute("SELECT COALESCE(SUM(plays),0) n FROM tracks WHERE creator_id=?", (d["id"],)).fetchone()["n"]
    me = session.get("uid")
    d["is_following"] = False
    if c is not None and me and me != d["id"]:
        d["is_following"] = bool(c.execute("SELECT 1 FROM follows WHERE follower_id=? AND following_id=?", (me, d["id"])).fetchone())
    d["is_me"] = bool(me and me == d["id"])
    return d


def track_row(c, r):
    d = dict(r)
    creator = c.execute("SELECT id,name,emoji,avatar_color,is_creator FROM users WHERE id=?", (d["creator_id"],)).fetchone()
    d["creator"] = dict(creator) if creator else {}
    d["likes_count"] = c.execute("SELECT COUNT(*) n FROM likes WHERE track_id=?", (d["id"],)).fetchone()["n"]
    d["comments_count"] = c.execute("SELECT COUNT(*) n FROM comments WHERE track_id=?", (d["id"],)).fetchone()["n"]
    me = session.get("uid")
    d["liked"] = bool(me and c.execute("SELECT 1 FROM likes WHERE user_id=? AND track_id=?", (me, d["id"])).fetchone())
    d["owned"] = bool(me and d["price_cents"] == 0 or (me and c.execute(
        "SELECT 1 FROM order_items oi JOIN orders o ON o.id=oi.order_id WHERE oi.item_type='track' AND oi.item_id=? AND o.buyer_id=? AND o.payment_status='paid'",
        (d["id"], me)).fetchone()))
    d["explicit"] = bool(d["explicit"])
    d["is_mine"] = bool(me and me == d["creator_id"])
    return d


def merch_row(c, r):
    d = dict(r)
    creator = c.execute("SELECT id,name,emoji,avatar_color FROM users WHERE id=?", (d["creator_id"],)).fetchone()
    d["creator"] = dict(creator) if creator else {}
    d["is_mine"] = bool(session.get("uid") and session.get("uid") == d["creator_id"])
    return d


def err(msg, code=400):
    return jsonify({"error": msg}), code


def login_required(f):
    @wraps(f)
    def wrap(*a, **kw):
        if not session.get("uid"):
            return err("Please sign in", 401)
        return f(*a, **kw)
    return wrap


def pagination():
    try:
        limit = min(100, max(1, int(request.args.get("limit", 50))))
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        limit, offset = 50, 0
    return limit, offset


def ad_public(c, r):
    d = dict(r)
    # estimated spend: impressions billed at CPM + clicks billed at 1/50 of CPM each
    d["estimated_spend_cents"] = round(d["impressions"] * d["bid_cpm_cents"] / 1000 + d["clicks"] * d["bid_cpm_cents"] / 50)
    d["ctr"] = round(100 * d["clicks"] / d["impressions"], 2) if d["impressions"] else 0
    d["is_mine"] = bool(session.get("uid") and session.get("uid") == d["advertiser_id"])
    return d


# --------------------------------------------------------------------------- pages / files
@app.route("/")
def index():
    # Works deployed either way: templates/index.html (normal) or
    # index.html at the repo root (if a GitHub web upload flattened it).
    if os.path.exists(os.path.join(BASE, "templates", "index.html")):
        return render_template("index.html")
    return send_from_directory(BASE, "index.html")


@app.route("/uploads/<path:filename>")
def uploads(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@app.route("/api/health")
def health():
    c = db()
    n = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
    c.close()
    return jsonify({"ok": True, "service": "9-lyfe-music", "version": "1.0.0", "users": n, "time": now()})


# --------------------------------------------------------------------------- auth
@app.route("/api/auth/register", methods=["POST"])
def register():
    b = request.get_json(force=True, silent=True) or {}
    email = (b.get("email") or "").strip().lower()
    pw = b.get("password") or ""
    name = (b.get("name") or "").strip()
    role = b.get("role") if b.get("role") in ("fan", "creator", "advertiser") else "fan"
    if not email or "@" not in email:
        return err("Enter a valid email")
    if len(pw) < 6:
        return err("Password needs at least 6 characters")
    if not name:
        return err("Tell us your display name")
    c = db()
    if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        c.close(); return err("That email already has an account — try signing in", 409)
    try:
        uid = add_user(c, email, pw, name, role, is_creator=1 if role == "creator" else 0,
                       emoji=b.get("emoji", "🎵"), avatar_color=b.get("avatar_color", "#8b5cf6"),
                       genre=b.get("genre", "All Genres"))
        c.commit()
    except sqlite3.IntegrityError:
        c.close(); return err("That email already has an account", 409)
    c.close()
    session["uid"] = uid
    return jsonify({"user": public_user(user_row(uid), db())}), 201


@app.route("/api/auth/login", methods=["POST"])
def login():
    b = request.get_json(force=True, silent=True) or {}
    email = (b.get("email") or "").strip().lower()
    pw = b.get("password") or ""
    r = user_row_by_email(email)
    if not r or hash_pw(pw, r["salt"])[0] != r["password_hash"]:
        return err("Email or password doesn't match our records", 401)
    session["uid"] = r["id"]
    c = db(); u = public_user(r, c); c.close()
    return jsonify({"user": u})


def user_row_by_email(email):
    c = db()
    r = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    c.close()
    return r


@app.route("/api/auth/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/auth/me")
def me():
    uid = session.get("uid")
    if not uid:
        return jsonify({"user": None})
    c = db(); u = public_user(user_row(uid), c); c.close()
    return jsonify({"user": u})


@app.route("/api/profile", methods=["PUT"])
@login_required
def edit_profile():
    b = request.get_json(force=True, silent=True) or {}
    uid = session["uid"]
    c = db()
    cur = user_row(uid)
    fields = {
        "name": (b.get("name") or cur["name"]).strip()[:80],
        "bio": (b.get("bio") or "")[:600],
        "genre": b.get("genre") or cur["genre"],
        "location": (b.get("location") or "")[:120],
        "website": (b.get("website") or "")[:300],
        "cover_url": (b.get("cover_url") or "")[:600],
        "avatar_color": b.get("avatar_color") or cur["avatar_color"],
        "emoji": (b.get("emoji") or cur["emoji"])[:8],
        "is_creator": 1 if b.get("is_creator") else 0,
    }
    if b.get("is_creator") and cur["role"] == "fan":
        fields["role"] = "creator"
    sets = ", ".join(f"{k}=?" for k in fields)
    c.execute(f"UPDATE users SET {sets} WHERE id=?", (*fields.values(), uid))
    c.commit(); c.close()
    c = db(); u = public_user(user_row(uid), c); c.close()
    return jsonify({"user": u})


# --------------------------------------------------------------------------- creators / social
@app.route("/api/creators")
def list_creators():
    q = (request.args.get("q") or "").lower()
    genre = request.args.get("genre") or ""
    limit, offset = pagination()
    c = db()
    rows = c.execute("SELECT * FROM users WHERE is_creator=1 ORDER BY id").fetchall()
    out = []
    for r in rows:
        u = public_user(r, c)
        if q and q not in (u["name"] + u["bio"] + u["genre"] + u["location"]).lower():
            continue
        if genre and genre != "All Genres" and u["genre"] != genre:
            continue
        out.append(u)
    c.close()
    return jsonify({"creators": out[offset:offset + limit], "total": len(out)})


@app.route("/api/creators/<int:cid>")
def creator_profile(cid):
    c = db()
    r = c.execute("SELECT * FROM users WHERE id=? AND is_creator=1", (cid,)).fetchone()
    if not r:
        c.close(); return err("Creator not found", 404)
    u = public_user(r, c)
    tracks = [track_row(c, t) for t in c.execute("SELECT * FROM tracks WHERE creator_id=? ORDER BY plays DESC", (cid,)).fetchall()]
    merch = [merch_row(c, m) for m in c.execute("SELECT * FROM merch WHERE creator_id=? ORDER BY created_at DESC", (cid,)).fetchall()]
    followers = [public_user(f, c) for f in c.execute(
        "SELECT u.* FROM users u JOIN follows f ON f.follower_id=u.id WHERE f.following_id=?", (cid,)).fetchall()]
    c.close()
    return jsonify({"creator": u, "tracks": tracks, "merch": merch, "followers": followers})


@app.route("/api/follow/<int:cid>", methods=["POST"])
@login_required
def toggle_follow(cid):
    me_id = session["uid"]
    if me_id == cid:
        return err("You can't follow yourself")
    c = db()
    if not c.execute("SELECT 1 FROM users WHERE id=? AND is_creator=1", (cid,)).fetchone():
        c.close(); return err("Creator not found", 404)
    cur = c.execute("SELECT 1 FROM follows WHERE follower_id=? AND following_id=?", (me_id, cid)).fetchone()
    if cur:
        c.execute("DELETE FROM follows WHERE follower_id=? AND following_id=?", (me_id, cid)); following = False
    else:
        c.execute("INSERT INTO follows VALUES(?,?)", (me_id, cid)); following = True
    c.commit()
    n = c.execute("SELECT COUNT(*) n FROM follows WHERE following_id=?", (cid,)).fetchone()["n"]
    c.close()
    return jsonify({"following": following, "followers": n})


@app.route("/api/following")
@login_required
def my_following():
    c = db()
    rows = c.execute("SELECT u.* FROM users u JOIN follows f ON f.following_id=u.id WHERE f.follower_id=?", (session["uid"],)).fetchall()
    out = [public_user(r, c) for r in rows]
    c.close()
    return jsonify({"creators": out})


# --------------------------------------------------------------------------- tracks
@app.route("/api/tracks")
def list_tracks():
    q = (request.args.get("q") or "").lower()
    genre = request.args.get("genre") or ""
    sort = request.args.get("sort") or "plays"
    limit, offset = pagination()
    c = db()
    rows = c.execute("SELECT * FROM tracks").fetchall()
    out = []
    for r in rows:
        t = track_row(c, r)
        if q and q not in (t["title"] + t["description"] + t["genre"] + t["creator"].get("name", "")).lower():
            continue
        if genre and genre != "All Genres" and t["genre"] != genre:
            continue
        out.append(t)
    key = {"plays": lambda t: -t["plays"], "likes": lambda t: -t["likes_count"],
           "recent": lambda t: -t["id"], "price": lambda t: t["price_cents"]}.get(sort, lambda t: -t["plays"])
    out.sort(key=key)
    c.close()
    return jsonify({"tracks": out[offset:offset + limit], "total": len(out)})


def validate_track(b, existing=None):
    title = (b.get("title") or (existing["title"] if existing else "")).strip()
    audio = (b.get("audio_url") or (existing["audio_url"] if existing else "")).strip()
    if not title:
        return None, "Give your track a title"
    if not audio:
        return None, "Add an audio URL — or upload an MP3 from the editor"
    ex = existing or {}
    return {
        "title": title[:160],
        "genre": b.get("genre") or ex.get("genre") or "Pop",
        "description": (b["description"] if "description" in b and b["description"] is not None else ex.get("description", ""))[:800],
        "audio_url": audio[:800],
        "cover_url": (b["cover_url"] if "cover_url" in b and b["cover_url"] is not None else ex.get("cover_url", ""))[:600],
        "duration": (b.get("duration") or ex.get("duration") or "3:00")[:10],
        "price_cents": money(b["price"]) if b.get("price") not in (None, "") else ex.get("price_cents", 0),
        "explicit": (1 if b["explicit"] else 0) if "explicit" in b else ex.get("explicit", 0),
    }, None


@app.route("/api/tracks", methods=["POST"])
@login_required
def create_track():
    b = request.get_json(force=True, silent=True) or {}
    data, problem = validate_track(b)
    if problem:
        return err(problem)
    c = db()
    c.execute("INSERT INTO tracks(creator_id,title,genre,description,audio_url,cover_url,duration,price_cents,plays,explicit,created_at)"
              " VALUES(:creator_id,:title,:genre,:description,:audio_url,:cover_url,:duration,:price_cents,0,:explicit,:created_at)",
              {**data, "creator_id": session["uid"], "created_at": now()})
    tid = c.execute("SELECT last_insert_rowid() id").fetchone()["id"]
    # uploading music makes you a creator — one tap, no separate application
    c.execute("UPDATE users SET is_creator=1, role=CASE WHEN role='fan' THEN 'creator' ELSE role END WHERE id=?", (session["uid"],))
    c.commit()
    t = track_row(c, c.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone())
    c.close()
    return jsonify({"track": t}), 201


@app.route("/api/tracks/<int:tid>", methods=["PUT"])
@login_required
def edit_track(tid):
    c = db()
    existing = c.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if not existing:
        c.close(); return err("Track not found", 404)
    if existing["creator_id"] != session["uid"]:
        c.close(); return err("This track isn't yours to edit", 403)
    b = request.get_json(force=True, silent=True) or {}
    data, problem = validate_track(b, dict(existing))
    if problem:
        c.close(); return err(problem)
    sets = ", ".join(f"{k}=?" for k in data)
    c.execute(f"UPDATE tracks SET {sets} WHERE id=?", (*data.values(), tid))
    c.commit()
    t = track_row(c, c.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone())
    c.close()
    return jsonify({"track": t})


@app.route("/api/tracks/<int:tid>", methods=["DELETE"])
@login_required
def delete_track(tid):
    c = db()
    r = c.execute("SELECT creator_id FROM tracks WHERE id=?", (tid,)).fetchone()
    if not r:
        c.close(); return err("Track not found", 404)
    if r["creator_id"] != session["uid"]:
        c.close(); return err("This track isn't yours to delete", 403)
    c.execute("DELETE FROM tracks WHERE id=?", (tid,))
    c.commit(); c.close()
    return jsonify({"ok": True})


@app.route("/api/tracks/<int:tid>/play", methods=["POST"])
def play_track(tid):
    c = db()
    c.execute("UPDATE tracks SET plays=plays+1 WHERE id=?", (tid,))
    c.commit()
    r = c.execute("SELECT plays FROM tracks WHERE id=?", (tid,)).fetchone()
    c.close()
    return jsonify({"ok": True, "plays": r["plays"] if r else 0})


@app.route("/api/tracks/<int:tid>/like", methods=["POST"])
@login_required
def like_track(tid):
    c = db()
    if not c.execute("SELECT 1 FROM tracks WHERE id=?", (tid,)).fetchone():
        c.close(); return err("Track not found", 404)
    cur = c.execute("SELECT 1 FROM likes WHERE user_id=? AND track_id=?", (session["uid"], tid)).fetchone()
    if cur:
        c.execute("DELETE FROM likes WHERE user_id=? AND track_id=?", (session["uid"], tid)); liked = False
    else:
        c.execute("INSERT INTO likes VALUES(?,?)", (session["uid"], tid)); liked = True
    c.commit()
    n = c.execute("SELECT COUNT(*) n FROM likes WHERE track_id=?", (tid,)).fetchone()["n"]
    c.close()
    return jsonify({"liked": liked, "likes_count": n})


@app.route("/api/tracks/<int:tid>/comments")
def list_comments(tid):
    c = db()
    rows = c.execute("SELECT cm.*, u.name AS user_name, u.emoji AS user_emoji, u.avatar_color FROM comments cm "
                     "JOIN users u ON u.id=cm.user_id WHERE cm.track_id=? ORDER BY cm.id DESC", (tid,)).fetchall()
    out = [dict(r) for r in rows]
    c.close()
    return jsonify({"comments": out})


@app.route("/api/tracks/<int:tid>/comments", methods=["POST"])
@login_required
def add_comment(tid):
    body = ((request.get_json(force=True, silent=True) or {}).get("body") or "").strip()[:500]
    if not body:
        return err("Write something first")
    c = db()
    c.execute("INSERT INTO comments(track_id,user_id,body,created_at) VALUES(?,?,?,?)", (tid, session["uid"], body, now()))
    c.commit(); c.close()
    return jsonify({"ok": True}), 201


@app.route("/api/feed")
def feed():
    """Tracks from creators you follow (when signed in), then trending + ads."""
    c = db()
    me_id = session.get("uid")
    mine = []
    if me_id:
        rows = c.execute("SELECT t.* FROM tracks t JOIN follows f ON f.following_id=t.creator_id "
                           "WHERE f.follower_id=? ORDER BY t.plays DESC", (me_id,)).fetchall()
        mine = [track_row(c, r) for r in rows]
    trending = [track_row(c, r) for r in
                c.execute("SELECT * FROM tracks ORDER BY plays DESC LIMIT 12").fetchall()
                if r["id"] not in {t["id"] for t in mine}]
    c.close()
    return jsonify({"following_tracks": mine, "trending": trending})


# --------------------------------------------------------------------------- merch
@app.route("/api/merch")
def list_merch():
    q = (request.args.get("q") or "").lower()
    cat = request.args.get("category") or ""
    limit, offset = pagination()
    c = db()
    out = []
    for r in c.execute("SELECT * FROM merch ORDER BY created_at DESC").fetchall():
        m = merch_row(c, r)
        if q and q not in (m["name"] + m["description"] + m["creator"].get("name", "")).lower():
            continue
        if cat and cat != "All" and m["category"] != cat:
            continue
        out.append(m)
    c.close()
    return jsonify({"merch": out[offset:offset + limit], "total": len(out)})


def validate_merch(b, existing=None):
    name = (b.get("name") or (existing["name"] if existing else "")).strip()
    if not name:
        return None, "Give your product a name"
    ex = existing or {}
    def _stock():
        try:
            return max(0, int(b["stock"])) if b.get("stock") not in (None, "") else ex.get("stock", 0)
        except Exception:
            return ex.get("stock", 0)
    return {
        "name": name[:160],
        "category": b.get("category") or ex.get("category") or "Merch",
        "description": (b["description"] if "description" in b and b["description"] is not None else ex.get("description", ""))[:800],
        "price_cents": money(b["price"]) if b.get("price") not in (None, "") else ex.get("price_cents", 0),
        "stock": _stock(),
        "image_url": (b["image_url"] if "image_url" in b and b["image_url"] is not None else ex.get("image_url", ""))[:600],
        "emoji": (b.get("emoji") or ex.get("emoji") or "🛍️")[:8],
        "color": b.get("color") or ex.get("color") or "#8b5cf6",
    }, None


@app.route("/api/merch", methods=["POST"])
@login_required
def create_merch():
    data, problem = validate_merch(request.get_json(force=True, silent=True) or {})
    if problem:
        return err(problem)
    c = db()
    c.execute("INSERT INTO merch(creator_id,name,category,description,price_cents,stock,image_url,emoji,color,created_at)"
              " VALUES(:cid,:name,:category,:description,:price_cents,:stock,:image_url,:emoji,:color,:created_at)",
              {**data, "cid": session["uid"], "created_at": now()})
    mid = c.execute("SELECT last_insert_rowid() id").fetchone()["id"]
    c.execute("UPDATE users SET is_creator=1, role=CASE WHEN role='fan' THEN 'creator' ELSE role END WHERE id=?", (session["uid"],))
    c.commit()
    m = merch_row(c, c.execute("SELECT * FROM merch WHERE id=?", (mid,)).fetchone())
    c.close()
    return jsonify({"merch": m}), 201


@app.route("/api/merch/<int:mid>", methods=["PUT"])
@login_required
def edit_merch(mid):
    c = db()
    existing = c.execute("SELECT * FROM merch WHERE id=?", (mid,)).fetchone()
    if not existing:
        c.close(); return err("Product not found", 404)
    if existing["creator_id"] != session["uid"]:
        c.close(); return err("This product isn't yours to edit", 403)
    data, problem = validate_merch(request.get_json(force=True, silent=True) or {}, dict(existing))
    if problem:
        c.close(); return err(problem)
    data["stock"] = int((request.get_json(force=True, silent=True) or {}).get("stock") or existing["stock"])
    sets = ", ".join(f"{k}=?" for k in data)
    c.execute(f"UPDATE merch SET {sets} WHERE id=?", (*data.values(), mid))
    c.commit()
    m = merch_row(c, c.execute("SELECT * FROM merch WHERE id=?", (mid,)).fetchone())
    c.close()
    return jsonify({"merch": m})


@app.route("/api/merch/<int:mid>", methods=["DELETE"])
@login_required
def delete_merch(mid):
    c = db()
    r = c.execute("SELECT creator_id FROM merch WHERE id=?", (mid,)).fetchone()
    if not r:
        c.close(); return err("Product not found", 404)
    if r["creator_id"] != session["uid"]:
        c.close(); return err("This product isn't yours to delete", 403)
    c.execute("DELETE FROM merch WHERE id=?", (mid,))
    c.commit(); c.close()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- orders / library / dashboard
def fulfill_order(c, oid, payment_intent=""):
    """Mark an order paid and apply stock changes (idempotent)."""
    row = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not row or row["payment_status"] == "paid":
        return False
    for it in c.execute("SELECT * FROM order_items WHERE order_id=?", (oid,)).fetchall():
        if it["item_type"] == "merch":
            c.execute("UPDATE merch SET stock=MAX(stock-1,0) WHERE id=?", (it["item_id"],))
    c.execute("UPDATE orders SET payment_status='paid', stripe_payment_intent=CASE WHEN ?<>'' THEN ? ELSE stripe_payment_intent END WHERE id=?",
              (payment_intent, payment_intent, oid))
    return True


@app.route("/api/orders", methods=["POST"])
@login_required
def create_order():
    """Checkout. Prices/stock always re-read server-side.

    Live mode (STRIPE_SECRET_KEY set): creates a pending order and returns a
    Stripe Checkout URL — stock and ownership apply only when the webhook
    confirms payment. Demo mode (default): instant paid order, same ledger.
    """
    b = request.get_json(force=True, silent=True) or {}
    items = b.get("items") or []
    if not items:
        return err("Your cart is empty")
    c = db()
    lines, total = [], 0
    for it in items:
        typ = it.get("type"); iid = int(it.get("id") or 0)
        if typ == "track":
            r = c.execute("SELECT * FROM tracks WHERE id=?", (iid,)).fetchone()
            if not r:
                c.close(); return err("A track in your cart no longer exists", 404)
            if r["price_cents"] == 0:
                continue
            already = c.execute("SELECT 1 FROM order_items oi JOIN orders o ON o.id=oi.order_id "
                                "WHERE o.buyer_id=? AND oi.item_type='track' AND oi.item_id=? AND o.payment_status='paid'",
                                (session["uid"], iid)).fetchone()
            if already:
                continue
        elif typ == "merch":
            r = c.execute("SELECT * FROM merch WHERE id=?", (iid,)).fetchone()
            if not r:
                c.close(); return err("A product in your cart no longer exists", 404)
            if r["stock"] < 1:
                c.close(); return err(f"“{r['name']}” just sold out")
        else:
            continue
        _price = r["price_cents"]
        _fee = fee_cents(_price)
        _label = r["title"] if typ == "track" else r["name"]
        lines.append((typ, iid, _price, r["creator_id"], _fee, _price - _fee, _label))
        total += _price
    if not lines:
        c.close(); return err("Nothing to buy — free tracks and items you own are skipped")
    live = payments_live()
    status = "pending" if live else "paid"
    c.execute("INSERT INTO orders(buyer_id,total_cents,created_at,payment_status) VALUES(?,?,?,?)",
              (session["uid"], total, now(), status))
    oid = c.execute("SELECT last_insert_rowid() id").fetchone()["id"]
    for typ, iid, price, creator, fee, net, _label in lines:
        c.execute("INSERT INTO order_items(order_id,item_type,item_id,price_cents,creator_id,platform_fee_cents,artist_net_cents) VALUES(?,?,?,?,?,?,?)",
                  (oid, typ, iid, price, creator, fee, net))
    if not live:
        for typ, iid, price, creator, fee, net, _label in lines:
            if typ == "merch":
                c.execute("UPDATE merch SET stock=MAX(stock-1,0) WHERE id=?", (iid,))
        c.commit()
        order = dict(c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone())
        c.close()
        return jsonify({"order": order, "mode": "demo", "payment_status": "paid",
                        "message": "Purchase complete — tracks are in your Library. (Demo mode: connect Stripe to take real cards.)"}), 201
    # Live Stripe-hosted checkout — ownership/stock apply on webhook.
    try:
        stripe.api_key = stripe_key()
        base = (os.environ.get("PUBLIC_BASE_URL") or request.url_root).rstrip("/")
        sess = stripe.checkout.Session.create(
            mode="payment",
            success_url=f"{base}/?payment=success&order={oid}",
            cancel_url=f"{base}/?payment=cancelled&order={oid}",
            line_items=[{
                "quantity": 1,
                "price_data": {"currency": "usd", "unit_amount": price,
                               "product_data": {"name": label}},
            } for _typ, _iid, price, _creator, _fee, _net, label in lines],
            metadata={"order_id": str(oid), "buyer_id": str(session["uid"])},
            payment_intent_data={"metadata": {"order_id": str(oid)}},
        )
    except Exception:
        c.rollback(); c.close()
        return err("Payments are not available right now — please try again shortly", 503)
    c.execute("UPDATE orders SET stripe_session_id=? WHERE id=?", (sess.id, oid))
    c.commit()
    order = dict(c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone())
    c.close()
    return jsonify({"order": order, "mode": "live", "payment_status": "pending",
                    "checkout_url": sess.url,
                    "message": "Redirecting to secure Stripe checkout…"}), 201


@app.route("/api/payments/config")
def payments_config():
    return jsonify({"mode": "live" if payments_live() else "demo",
                    "fee_percent": platform_fee_percent(), "currency": "usd",
                    "publishable_key": os.environ.get("STRIPE_PUBLISHABLE_KEY", "")})


@app.route("/api/orders/<int:oid>/status")
@login_required
def order_status(oid):
    c = db()
    row = c.execute("SELECT * FROM orders WHERE id=? AND buyer_id=?", (oid, session["uid"])).fetchone()
    if not row:
        c.close(); return err("Order not found", 404)
    # Webhooks are authoritative; polling the session is a safety net for
    # impatient buyers (and localhost demos where webhooks can't reach).
    if row["payment_status"] == "pending" and payments_live() and row["stripe_session_id"]:
        try:
            stripe.api_key = stripe_key()
            sess = stripe.checkout.Session.retrieve(row["stripe_session_id"])
            if sess.get("payment_status") == "paid":
                fulfill_order(c, oid, sess.get("payment_intent") or "")
                c.commit()
                row = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        except Exception:
            pass
    c.close()
    return jsonify({"order_id": oid, "payment_status": row["payment_status"]})


@app.route("/api/stripe/webhook", methods=["POST"])
def stripe_webhook():
    if not payments_live() or not os.environ.get("STRIPE_WEBHOOK_SECRET"):
        return err("Stripe webhooks are not configured", 503)
    payload = request.get_data(cache=True)
    try:
        event = stripe.Webhook.construct_event(
            payload, request.headers.get("Stripe-Signature", ""), os.environ["STRIPE_WEBHOOK_SECRET"])
    except Exception:
        return err("Invalid webhook signature", 400)
    if event.get("type") in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        obj = event.get("data", {}).get("object", {})
        oid = (obj.get("metadata") or {}).get("order_id")
        if oid:
            c = db()
            fulfill_order(c, int(oid), obj.get("payment_intent") or "")
            c.commit(); c.close()
    return jsonify({"received": True})


@app.route("/api/payouts/me")
@login_required
def my_payouts():
    """Creator payout ledger: gross sales, platform fees, net owed to artist."""
    uid = session["uid"]
    c = db()
    r = c.execute("SELECT COALESCE(SUM(oi.price_cents),0) gross, COALESCE(SUM(oi.platform_fee_cents),0) fees, "
                  "COALESCE(SUM(oi.artist_net_cents),0) net FROM order_items oi JOIN orders o ON o.id=oi.order_id "
                  "WHERE oi.creator_id=? AND o.payment_status='paid'", (uid,)).fetchone()
    pending = c.execute("SELECT COALESCE(SUM(oi.artist_net_cents),0) n FROM order_items oi JOIN orders o ON o.id=oi.order_id "
                        "WHERE oi.creator_id=? AND o.payment_status='pending'", (uid,)).fetchone()["n"]
    items = [dict(x) for x in c.execute(
        "SELECT oi.*, o.payment_status, o.created_at AS order_at, u.name AS buyer_name FROM order_items oi "
        "JOIN orders o ON o.id=oi.order_id JOIN users u ON u.id=o.buyer_id WHERE oi.creator_id=? ORDER BY oi.id DESC LIMIT 30",
        (uid,)).fetchall()]
    c.close()
    return jsonify({"gross_cents": r["gross"], "platform_fees_cents": r["fees"], "net_payout_cents": r["net"],
                    "pending_net_cents": pending, "fee_percent": platform_fee_percent(),
                    "mode": "live" if payments_live() else "demo", "items": items})


@app.route("/api/library")
@login_required
def library():
    c = db()
    orders = [dict(r) for r in c.execute("SELECT * FROM orders WHERE buyer_id=? ORDER BY id DESC", (session["uid"],)).fetchall()]
    owned = c.execute("SELECT t.* FROM tracks t JOIN order_items oi ON oi.item_type='track' AND oi.item_id=t.id "
                      "JOIN orders o ON o.id=oi.order_id WHERE o.buyer_id=? AND o.payment_status='paid'", (session["uid"],)).fetchall()
    return jsonify({"orders": orders, "tracks": [track_row(c, r) for r in owned]})


@app.route("/api/dashboard")
@login_required
def dashboard():
    uid = session["uid"]
    c = db()
    followers = c.execute("SELECT COUNT(*) n FROM follows WHERE following_id=?", (uid,)).fetchone()["n"]
    plays = c.execute("SELECT COALESCE(SUM(plays),0) n FROM tracks WHERE creator_id=?", (uid,)).fetchone()["n"]
    likes = c.execute("SELECT COUNT(*) n FROM likes l JOIN tracks t ON t.id=l.track_id WHERE t.creator_id=?", (uid,)).fetchone()["n"]
    agg = c.execute("SELECT COALESCE(SUM(oi.price_cents),0) gross, COALESCE(SUM(oi.platform_fee_cents),0) fees, "
                    "COALESCE(SUM(oi.artist_net_cents),0) net FROM order_items oi JOIN orders o ON o.id=oi.order_id "
                    "WHERE oi.creator_id=? AND o.payment_status='paid'", (uid,)).fetchone()
    revenue = agg["net"]  # artist payout (after platform fee) — backwards-compatible key
    sales = c.execute("SELECT COUNT(*) n FROM order_items oi JOIN orders o ON o.id=oi.order_id "
                      "WHERE oi.creator_id=? AND o.payment_status='paid'", (uid,)).fetchone()["n"]
    pending_net = c.execute("SELECT COALESCE(SUM(oi.artist_net_cents),0) n FROM order_items oi JOIN orders o ON o.id=oi.order_id "
                            "WHERE oi.creator_id=? AND o.payment_status='pending'", (uid,)).fetchone()["n"]
    my_tracks = [track_row(c, r) for r in c.execute("SELECT * FROM tracks WHERE creator_id=? ORDER BY plays DESC", (uid,)).fetchall()]
    my_merch = [merch_row(c, r) for r in c.execute("SELECT * FROM merch WHERE creator_id=? ORDER BY created_at DESC", (uid,)).fetchall()]
    recent = [dict(r) for r in c.execute(
        "SELECT oi.*, o.buyer_id, o.created_at AS order_at, u.name AS buyer_name FROM order_items oi "
        "JOIN orders o ON o.id=oi.order_id JOIN users u ON u.id=o.buyer_id WHERE oi.creator_id=? AND o.payment_status='paid' ORDER BY oi.id DESC LIMIT 8", (uid,)).fetchall()]
    # last-7-days revenue bars for the chart
    days = []
    for i in range(6, -1, -1):
        d = (datetime.now(timezone.utc) - timedelta(days=i)).date()
        n = c.execute("SELECT COALESCE(SUM(oi.artist_net_cents),0) n FROM order_items oi JOIN orders o ON o.id=oi.order_id WHERE oi.creator_id=? AND o.payment_status='paid' AND substr(o.created_at,1,10)=?", (uid, d.isoformat())).fetchone()
        days.append({"date": d.isoformat(), "label": d.strftime("%a"), "cents": n["n"]})
    c.close()
    return jsonify({
        "stats": {"followers": followers, "plays": plays, "likes": likes, "sales": sales, "revenue_cents": revenue,
                  "gross_sales_cents": agg["gross"], "platform_fees_cents": agg["fees"],
                  "net_payout_cents": agg["net"], "pending_payout_cents": pending_net,
                  "fee_percent": platform_fee_percent(),
                  "track_count": len(my_tracks), "merch_count": len(my_merch)},
        "tracks": my_tracks, "merch": my_merch, "recent_sales": recent, "revenue_by_day": days,
    })


@app.route("/api/platform")
def platform():
    """Public traction metrics — the audience advertisers pay to reach."""
    c = db()
    def one(sql):
        return c.execute(sql).fetchone()["n"]
    data = {
        "users": one("SELECT COUNT(*) n FROM users"),
        "creators": one("SELECT COUNT(*) n FROM users WHERE is_creator=1"),
        "tracks": one("SELECT COUNT(*) n FROM tracks"),
        "plays": one("SELECT COALESCE(SUM(plays),0) n FROM tracks"),
        "merch": one("SELECT COUNT(*) n FROM merch"),
        "orders": one("SELECT COUNT(*) n FROM orders"),
        "creator_revenue_cents": one("SELECT COALESCE(SUM(total_cents),0) n FROM orders WHERE payment_status='paid'"),
        "ad_impressions": one("SELECT COALESCE(SUM(impressions),0) n FROM ad_campaigns"),
        "ad_clicks": one("SELECT COALESCE(SUM(clicks),0) n FROM ad_campaigns"),
        "active_campaigns": one("SELECT COUNT(*) n FROM ad_campaigns WHERE status='active'"),
    }
    c.close()
    return jsonify(data)


# --------------------------------------------------------------------------- ads
@app.route("/api/ads")
def serve_ads():
    """Ad auction: among active, in-budget campaigns for a placement, score by
    bid x genre relevance, rotate by impressions so smaller budgets get airtime.
    Serving counts an impression (that's what advertisers pay CPM on)."""
    placement = request.args.get("placement") or "feed"
    genre = request.args.get("genre") or "All Genres"
    limit = min(3, max(1, int(request.args.get("limit", 1))))
    c = db()
    rows = c.execute("SELECT * FROM ad_campaigns WHERE status='active' AND placement=?", (placement,)).fetchall()
    scored = []
    for r in rows:
        a = ad_public(c, r)
        if a["ends_at"] and a["ends_at"] < now()[:10]:
            continue
        if a["estimated_spend_cents"] >= a["daily_budget_cents"]:
            continue
        relevance = 1.6 if a["genre_target"] == genre else (1.25 if a["genre_target"] == "All Genres" else 0.7)
        rotation = 1 / (1 + a["impressions"] / 8000)
        scored.append((a["bid_cpm_cents"] * relevance * rotation, a))
    scored.sort(key=lambda x: -x[0])
    picked = [a for _, a in scored[:limit]]
    for a in picked:
        c.execute("UPDATE ad_campaigns SET impressions=impressions+1 WHERE id=?", (a["id"],))
        a["impressions"] += 1
    c.commit(); c.close()
    return jsonify({"ads": picked})


@app.route("/api/ads/<int:aid>/click", methods=["POST"])
def ad_click(aid):
    c = db()
    c.execute("UPDATE ad_campaigns SET clicks=clicks+1 WHERE id=?", (aid,))
    c.commit()
    r = c.execute("SELECT cta_url FROM ad_campaigns WHERE id=?", (aid,)).fetchone()
    c.close()
    return jsonify({"ok": True, "url": r["cta_url"] if r else "#"})


@app.route("/api/ads/my")
@login_required
def my_ads():
    c = db()
    rows = c.execute("SELECT * FROM ad_campaigns WHERE advertiser_id=? ORDER BY id DESC", (session["uid"],)).fetchall()
    out = [ad_public(c, r) for r in rows]
    c.close()
    return jsonify({"campaigns": out})


def validate_ad(b, existing=None):
    title = (b.get("title") or (existing["title"] if existing else "")).strip()
    brand = (b.get("brand") or (existing["brand"] if existing else "")).strip()
    if not title or not brand:
        return None, "Campaigns need a brand name and a headline"
    bid = money(b.get("bid_cpm") if b.get("bid_cpm") is not None else (existing["bid_cpm_cents"] / 100 if existing else 5))
    budget = money(b.get("daily_budget") if b.get("daily_budget") is not None else (existing["daily_budget_cents"] / 100 if existing else 20))
    if bid < 100:
        return None, "Minimum bid is $1.00 CPM (per 1,000 impressions)"
    if budget < 500:
        return None, "Daily budget minimum is $5.00"
    ex = existing or {}
    return {
        "brand": brand[:80], "title": title[:160],
        "copy": (b["copy"] if "copy" in b and b["copy"] is not None else ex.get("copy", ""))[:300],
        "cta_label": (b.get("cta_label") or ex.get("cta_label") or "Learn more")[:40],
        "cta_url": (b["cta_url"] if "cta_url" in b and b["cta_url"] not in (None, "") else ex.get("cta_url", "#"))[:500],
        "image_url": (b["image_url"] if "image_url" in b and b["image_url"] is not None else ex.get("image_url", ""))[:600],
        "emoji": (b.get("emoji") or ex.get("emoji") or "📣")[:8],
        "placement": b.get("placement") if b.get("placement") in ("feed", "sidebar", "player", "hero") else ex.get("placement", "feed"),
        "genre_target": b.get("genre_target") or ex.get("genre_target") or "All Genres",
        "bid_cpm_cents": bid, "daily_budget_cents": budget,
        "ends_at": ((b["ends_at"] if "ends_at" in b and b["ends_at"] is not None else ex.get("ends_at", "")) or "")[:10],
    }, None


@app.route("/api/ads", methods=["POST"])
@login_required
def create_ad():
    data, problem = validate_ad(request.get_json(force=True, silent=True) or {})
    if problem:
        return err(problem)
    c = db()
    c.execute("INSERT INTO ad_campaigns(advertiser_id,brand,title,copy,cta_label,cta_url,image_url,emoji,placement,genre_target,bid_cpm_cents,daily_budget_cents,impressions,clicks,status,ends_at,created_at)"
              " VALUES(:aid,:brand,:title,:copy,:cta_label,:cta_url,:image_url,:emoji,:placement,:genre_target,:bid_cpm_cents,:daily_budget_cents,0,0,'active',:ends_at,:created_at)",
              {**data, "aid": session["uid"], "created_at": now()})
    aid = c.execute("SELECT last_insert_rowid() id").fetchone()["id"]
    c.execute("UPDATE users SET role=CASE WHEN role='fan' THEN 'advertiser' ELSE role END WHERE id=?", (session["uid"],))
    c.commit()
    a = ad_public(c, c.execute("SELECT * FROM ad_campaigns WHERE id=?", (aid,)).fetchone())
    c.close()
    return jsonify({"campaign": a}), 201


@app.route("/api/ads/<int:aid>", methods=["PUT"])
@login_required
def edit_ad(aid):
    c = db()
    existing = c.execute("SELECT * FROM ad_campaigns WHERE id=?", (aid,)).fetchone()
    if not existing:
        c.close(); return err("Campaign not found", 404)
    if existing["advertiser_id"] != session["uid"]:
        c.close(); return err("This campaign isn't yours", 403)
    b = request.get_json(force=True, silent=True) or {}
    if "status" in b and b["status"] in ("active", "paused", "draft"):
        c.execute("UPDATE ad_campaigns SET status=? WHERE id=?", (b["status"], aid)); c.commit()
        a = ad_public(c, c.execute("SELECT * FROM ad_campaigns WHERE id=?", (aid,)).fetchone()); c.close()
        return jsonify({"campaign": a})
    data, problem = validate_ad(b, dict(existing))
    if problem:
        c.close(); return err(problem)
    sets = ", ".join(f"{k}=?" for k in data)
    c.execute(f"UPDATE ad_campaigns SET {sets} WHERE id=?", (*data.values(), aid))
    c.commit()
    a = ad_public(c, c.execute("SELECT * FROM ad_campaigns WHERE id=?", (aid,)).fetchone())
    c.close()
    return jsonify({"campaign": a})


@app.route("/api/ads/<int:aid>", methods=["DELETE"])
@login_required
def delete_ad(aid):
    c = db()
    r = c.execute("SELECT advertiser_id FROM ad_campaigns WHERE id=?", (aid,)).fetchone()
    if not r:
        c.close(); return err("Campaign not found", 404)
    if r["advertiser_id"] != session["uid"]:
        c.close(); return err("This campaign isn't yours", 403)
    c.execute("DELETE FROM ad_campaigns WHERE id=?", (aid,))
    c.commit(); c.close()
    return jsonify({"ok": True})


AD_TIERS = [
    {"name": "Launch", "price": "$0", "unit": "test credits", "cpm_from": "$1.00", "perks": ["1 active campaign", "Feed + sidebar placements", "Genre targeting", "Basic impression reporting"]},
    {"name": "Growth", "price": "$49", "unit": "per month", "cpm_from": "$4.00", "perks": ["10 active campaigns", "All placements incl. player & hero", "Audience & CTR analytics", "Priority auction rotation"]},
    {"name": "Scale", "price": "Custom", "unit": "volume pricing", "cpm_from": "$3.00", "perks": ["Unlimited campaigns", "Creator-collab sponsorships", "Conversion tracking API", "Dedicated ad operations"]},
]


@app.route("/api/ads/tiers")
def ad_tiers():
    return jsonify({"tiers": AD_TIERS})


@app.route("/api/ads/stats")
@login_required
def ad_stats():
    """Advertiser-wide totals for the ads dashboard."""
    c = db()
    r = c.execute("SELECT COUNT(*) campaigns, COALESCE(SUM(impressions),0) impressions, COALESCE(SUM(clicks),0) clicks, "
                  "COALESCE(SUM(bid_cpm_cents*impressions/1000),0) spend FROM ad_campaigns WHERE advertiser_id=?",
                  (session["uid"],)).fetchone()
    c.close()
    return jsonify({"campaigns": r["campaigns"], "impressions": r["impressions"],
                    "clicks": r["clicks"], "estimated_spend_cents": int(r["spend"])})


# --------------------------------------------------------------------------- uploads
@app.route("/api/upload", methods=["POST"])
@login_required
def upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return err("No file received")
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in ALLOWED_AUDIO and ext not in ALLOWED_IMG:
        return err("Supported files: MP3/WAV/OGG/M4A audio or PNG/JPG/WebP images")
    name = f"{uuid.uuid4().hex[:10]}-{secure_filename(f.filename)}"
    f.save(os.path.join(UPLOAD_DIR, name))
    return jsonify({"url": f"/uploads/{name}", "kind": "audio" if ext in ALLOWED_AUDIO else "image"}), 201


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)

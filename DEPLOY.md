# Deploy 9 Lyfe Music to a public URL 🚀

## Option A — Instant temporary link (already live)
A Cloudflare quick tunnel is pointing at the running app for this session.
Share it freely — but keep in mind it only stays up while this workspace
session/server is running, and the address changes if the tunnel restarts.

## Option B — Permanent & free: Render (recommended, ~5 minutes)

The repo is pre-configured (`render.yaml` + `Procfile` + `gunicorn` in
`requirements.txt`), so Render deploys it as-is.

1. **Get the files onto GitHub** (easiest: no terminal needed)
   - Download `9-lyfe-music.zip` from the chat and unzip it
   - At github.com → **+ → New repository** → name it `9-lyfe-music` → **Create repository**
   - On the new repo page click **uploading an existing file**, then drag in
     everything *inside* the unzipped `9-lyfe-music` folder (so `app.py`,
     `render.yaml`, `Procfile`, etc. sit at the repo root — not inside a sub-folder)
   - Commit the upload. The included `.gitignore` skips the local database/uploads
   - _(Terminal alternative: `git init && git add . && git commit -m launch && git push`)_
2. **Create the service at render.com**
   - Sign up free → **New → Blueprint** (or New → Web Service, connect the repo)
   - Render reads `render.yaml` automatically:
     - Build: `pip install -r requirements.txt`
     - Start: `gunicorn app:app --bind 0.0.0.0:$PORT`
     - `SECRET_KEY` is auto-generated
3. **Deploy** — first build takes a few minutes. Your public URL appears at
   the top of the service page, e.g. `https://9-lyfe-music.onrender.com`
   (Render may add a suffix if the name is taken).

### Render free-tier notes
- The app **sleeps after ~15 min idle** on the free plan (first visit after
  that takes ~50 seconds to wake — normal).
- SQLite data + uploaded files live on an **ephemeral disk**: they reset on
  redeploy/restart, and the demo content re-seeds automatically. Perfect for
  a live demo; for real users follow the scaling path in `README.md`
  (Postgres + S3/R2 for uploads) — the code is already structured for that.
- Add a custom domain later in **Settings → Custom Domains** (free).

## Option C — Railway (also easy)
1. Push to GitHub as above.
2. railway.app → **New Project → Deploy from GitHub repo**.
3. Railway detects the `Procfile` (`gunicorn app:app --bind 0.0.0.0:$PORT`)
   and sets `PORT` itself. Generate a public domain in **Settings → Networking**.

## Run locally (any time)
```bash
pip install -r requirements.txt
python app.py            # → http://localhost:5000
# or: PORT=8000 python app.py
```

Demo logins (password `demo1234`): creator `sole@9lyfe.com`,
fan `demo@9lyfe.com`, advertiser `ads@sonique.com`.

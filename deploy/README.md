# Deploying reels-kg + the /wmv content studio

One pm2 process (`reels-kg`) runs uvicorn on `127.0.0.1:6350`. nginx listens on `:6360` and proxies to it.
The WMV pages live under `/wmv` with relative URLs and work over plain http.

Files here:

| File | What it does |
| --- | --- |
| `start-wmv.sh` | Sources `/opt/reels-kg/.env`, sets `REELS_DB_PATH`, `WMV_DB_PATH` and the media dirs, then runs uvicorn with `--proxy-headers --forwarded-allow-ips=127.0.0.1`, 1 worker. |
| `ecosystem.config.js` | pm2 app `reels-kg` → `start-wmv.sh`. |
| `env.example` | Every env var the app reads, names only. |

## First deploy

```bash
ssh root@91.99.102.124
cd /opt/reels-kg
git fetch && git checkout wmv-content && git pull
python3 -m venv .venv && .venv/bin/pip install -e .
mkdir -p logs wmv-media library

cp deploy/env.example .env && chmod 600 .env
# Fill in .env. Make the login hash with:
.venv/bin/python -c "from reels_kg.wmv.auth import hash_password; print(hash_password(input('password: ')))"
# WMV_SESSION_SECRET / WMV_API_TOKEN:  python3 -c "import secrets; print(secrets.token_urlsafe(32))"
# Leave WMV_COOKIE_SECURE=false while the site is plain http.
```

Copy the library videos (about 150 MB, the slim 720p renders) from the Mac:

```bash
rsync -av ~/Desktop/WMV-AJ/AI_Video/wmv-hyperframes/videos/renders/vox2/slim/ \
  root@91.99.102.124:/opt/reels-kg/library/
```

Build the mind map once (and again after the marketing docs change). The ingest reads the marketing
and hyperframes folders, so either run it on the Mac and copy the DB up, or point `WMV_MARKETING_ROOT` /
`WMV_HYPERFRAMES_ROOT` at copies on the server:

```bash
# on the Mac
WMV_DB_PATH=./wmv-content.sqlite .venv/bin/reels-kg wmv ingest
scp ./wmv-content.sqlite root@91.99.102.124:/opt/reels-kg/wmv-content.sqlite
```

Swap the old pm2 entry for the new one:

```bash
pm2 delete reels-kg || true
pm2 start deploy/ecosystem.config.js
pm2 save
```

nginx (`:6360`) must forward the client IP so the login rate limit sees real visitors:

```nginx
location / {
    proxy_pass http://127.0.0.1:6350;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;              # stream video byte ranges straight through
    client_max_body_size 2m;
}
```

`nginx -t && systemctl reload nginx`.

## Updating

```bash
cd /opt/reels-kg && git pull && .venv/bin/pip install -e . && pm2 restart reels-kg
```

The WMV schema migrates itself on the first request.

## Checks after every deploy

```bash
curl -sI http://127.0.0.1:6350/wmv/login | head -1          # 200
curl -s  http://127.0.0.1:6350/wmv/api/styles -o /dev/null -w '%{http_code}\n'   # 401 without auth
curl -s -H "Authorization: Bearer $WMV_API_TOKEN" http://127.0.0.1:6350/wmv/api/library | python3 -c \
  "import json,sys; f=json.load(sys.stdin)['files']; print('missing:', f['missing'])"   # missing: []
curl -I https://wheresmyvibe.com                               # still 200 (prod untouched)
pm2 ls                                                         # reels-kg, wmv-backend, wmv-frontend online
free -m                                                        # > 2 GB free while a job runs
```

## Pulling approved scripts into HyperFrames (on the Mac)

```bash
cd ~/Desktop/WMV-AJ/AI_Video/wmv-hyperframes
WMV_BASE_URL=http://91.99.102.124:6360 WMV_API_TOKEN=... node scripts/pull-approved.mjs --dry   # preview
WMV_BASE_URL=http://91.99.102.124:6360 WMV_API_TOKEN=... node scripts/pull-approved.mjs         # merge + mark exported
```

It fetches `GET /wmv/api/exports?status=approved` (approved, not yet exported), merges into
`videos/_series/vo-scripts.json`, and then calls `POST /wmv/api/scripts/{id}/mark-exported` for each merged
script. `--dry` writes and marks nothing.

## Rollback

`git checkout <previous sha> && pm2 restart reels-kg`. The DB files are not touched by a rollback.

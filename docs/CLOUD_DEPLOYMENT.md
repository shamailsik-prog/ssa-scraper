# Cloud deployment

The corpus service runs on one Linux server that the firm controls. That server is the
"trusted host" (`ENVIRONMENT=chambers` in `.env`, whatever its physical location): login-session
scraping runs only there, and login-session content, cookies and storage state never leave it.

## 1. Rent a server

Any provider works (Hetzner, DigitalOcean, Vultr, Linode, AWS Lightsail, Contabo, a local Pakistani
host). Choose:

| Item | Minimum | Comfortable |
|---|---|---|
| Image | Ubuntu 24.04 LTS (or 22.04, Debian 12) | same |
| vCPU | 2 | 4 |
| RAM | 4 GB | 8 GB |
| Disk | 80 GB SSD | 160 GB+ (original PDFs accumulate) |
| Region | a deliberate choice; record it in `DEPLOY_REGION` | same |

Open only ports 22, 80 and 443 in the provider's firewall (the installer also configures `ufw`).

Optional but recommended: point a DNS name (for example `corpus.yourfirm.pk`) at the server's IP
before installing. With a name, Caddy obtains a Let's Encrypt certificate automatically. Without
one, the dashboard is served on the IP with a self-signed certificate (encrypted; the browser warns
once).

## 2. Install

### Option A — from GitHub, no terminal (recommended)

The repository carries a workflow that rents the server and installs everything for you.

1. Create a DigitalOcean account and, under **API → Tokens**, generate a personal access token with
   read and write scopes. Copy it once; DigitalOcean will not show it again.
2. In this repository: **Settings → Secrets and variables → Actions → New repository secret**,
   name `DO_TOKEN`, paste the token. Optionally add `SGAI_API_KEY` the same way.
3. **Actions → deploy-cloud → Run workflow.** Choose the region and server size, optionally a DNS
   name, your reporters and earliest year. Press *Run workflow*.
4. After ten to fifteen minutes the run's **Summary** shows the dashboard address and the admin key.

Re-running the workflow updates the code on the same server and keeps its data and `.env`. The
workflow derives its SSH deploy key from `DO_TOKEN`, so no private key is stored anywhere; if you
rotate the token, the next run registers a new key and, for an existing server, you add it once
under the droplet's access settings or recreate the droplet.

### Option B — from a terminal on the server

SSH in as root (or a sudo user).

**If the repository is private** (it is, at the time of writing), GitHub needs a token to hand
out the code. Create one at GitHub → Settings → Developer settings → Fine-grained tokens: repository
access limited to `ssa-scraper`, permission *Contents: Read-only*, expiry as you prefer. Then:

```bash
read -rsp "GitHub token: " GH_TOKEN; echo; export GH_TOKEN
curl -fsSL -H "Authorization: Bearer $GH_TOKEN" \
  https://raw.githubusercontent.com/shamailsik-prog/ssa-scraper/main/cloud/install.sh \
  | sudo -E bash -s -- --domain corpus.yourfirm.pk --reporters PLD,SCMR,CLC,PLC,MLD,YLR,PCrLJ --earliest-year 1990 --region Frankfurt
```

The token is used only to download and later update the code; it is never written to disk.

**If the repository is public**, the same command without the token lines:

```bash
curl -fsSL https://raw.githubusercontent.com/shamailsik-prog/ssa-scraper/main/cloud/install.sh \
  | sudo bash -s -- --domain corpus.yourfirm.pk --reporters PLD,SCMR,CLC,PLC,MLD,YLR,PCrLJ --earliest-year 1990 --region Frankfurt
```

All flags are optional. The script:

1. installs Docker, git and a firewall;
2. clones the repository into `/opt/ssa-scraper`;
3. writes `.env` with fresh encryption key, admin key, database and role passwords
   (permissions 600), `ENVIRONMENT=chambers`, `ALLOW_LOGIN_SCRAPING=true`, `API_BIND=127.0.0.1`;
4. asks, on a hidden prompt, for the ScrapeGraph API key (press Enter to add it later);
5. writes the Caddy configuration for your domain or IP;
6. builds the image (Chromium is downloaded into it) and starts all services;
7. prints the dashboard address and the admin key.

The script never asks for PakistanLawSite credentials, and the service never stores them: the
human login on the dashboard's **Human login** tab is the only way a session is created, and only
the encrypted browser storage state is kept.

Re-running the same command later (with the token lines again while private) updates the code and restarts the stack; `.env` is kept.

## 3. First use

1. Open the dashboard address, paste the admin key, press **Connect**.
2. **Overview → Not configured**: anything listed there is a value in `/opt/ssa-scraper/.env`
   (`SGAI_API_KEY`, `SGAI_DAILY_CREDIT_CAP`, `OPENAI_API_KEY` for embeddings, and so on). After
   editing: `cd /opt/ssa-scraper && docker compose up -d`.
3. **Human login**: choose slot 1, **Start login**, tap the username field in the streamed page,
   type in the box under the picture (on a phone the keyboard opens there; on a computer you can
   also type straight into the picture), tap the password field, type, tick **I Agree with the
   Terms and Conditions**, tap **Sign in**, then **Complete**. Repeat on slot 2 so the alternate
   slot can continue the same cursor if the primary is lost. Under **Saved sign-in** on the same
   tab, save the username and password of each login once: the service then signs in again by
   itself when the site ends a session (it ticks the box below the password for you). A
   verification page is left for you (`NEEDS_HUMAN_LOGIN`).

   PakistanLawSite allows one login per account at a time. If the page shows **Logout From All
   Devices**, the account is still logged in elsewhere (your own browser or phone): enter the
   username and password once more in that box and the site logs you in here instead. Keep this in
   mind while the scraper runs: logging in to the site yourself with the same account ends the
   scraper's session (the slot shows NEEDS_HUMAN_LOGIN and you repeat this step).
4. **Archive storage**: add a target (a bucket, Dropbox, Google Drive, OneDrive, SFTP, SMB or a
   folder on the server). Configuration is encrypted at rest.
5. **Sources**: public courts, PakistanCode, the legislatures and the Gazette run on their own
   schedule. The Supreme Court website's robots.txt disallows its judgment path; that source halts
   for your review as the contract requires.
6. **Pacing and schedule**: PakistanLawSite runs on one login-session worker
   (`LOGIN_SESSION_CONCURRENCY=1`; any other value is refused), 4-9 s between fetches, 300 pages an
   hour and 2,500 a day (`LOGIN_DELAY_MIN/MAX`, `PAGES_PER_HOUR`, `PAGES_PER_DAY`); server size
   never changes these numbers. Beat dispatches due sources every 30 minutes (each source's
   `scrape_frequency_hours` sets when it is due again) and promotes staged records every 15
   minutes. After updating an existing server the installer sets `LOGIN_SESSION_CONCURRENCY=1` in
   `.env` if a 2 was left there and drops keys the service no longer reads.
7. **ScrapeGraph setup**: if `/admin/scrapegraph/status` shows `SGAI_API_KEY` as NOT CONFIGURED,
   managed/hybrid extraction will not run. Set the key on-server without putting it on a command
   line:
   `printf '%s' "$SGAI_API_KEY" | python3 /opt/ssa-scraper/cloud/set_env.py SGAI_API_KEY`.
   Use the same helper for `SGAI_DAILY_CREDIT_CAP` and `SGAI_PUBLIC_TEST_URL`.
   Then recreate runtime containers:
   `cd /opt/ssa-scraper && docker compose up -d --force-recreate api worker-public worker-scraper celery-beat`.

## 3a. Connect Google Drive (copies of the judgments in your own Drive)

The Archive tab's **Connect with Google** button uses Google's device sign-in. The page shows a
short code and a link to https://www.google.com/device. You sign in on Google's page and enter
the code. Nothing asks you to paste a client id or a secret, and there is no redirect URI, so
the same button works on a raw IP and on an sslip.io hostname.

The button needs a one-time OAuth client of type **TVs and Limited Input devices** on the
server. A Web application client cannot be reused for this button: Google fixes the type when
the client is created, and the device flow rejects a Web client. The refresh token already
stored on a server keeps copying without this client. Do not press **Reconnect with Google** on
a server that is already copying unless you mean to sign in again.

**Once, in Google's console:**

1. Open https://console.cloud.google.com and sign in with the Google account whose Drive should
   hold the copies (the same account already used on the main server).
2. At the top, select the existing project. Do not create a second project. If this is the first
   time, create a project named `SIKANDER Corpus` and select it.
3. Open **APIs & Services → Library**, search for **Google Drive API**, and press **Enable** if
   it is not already enabled.
4. Open **APIs & Services → OAuth consent screen** (Google may call it "Google Auth platform").
   If there is no app yet: choose **External**, app name `SIKANDER Corpus`, your email as support
   email and developer contact, and save. Under **Audience**, press **Publish app**. An app left
   in Testing loses its permission after seven days.
5. Open **APIs & Services → Credentials → Create credentials → OAuth client ID**.
   Application type **TVs and Limited Input devices**. Name `SIKANDER Connect`. Press **Create**.
6. Copy the **Client ID** and the **Client secret**. Do not put them in git or in a chat.

**Once, on each server** (the value never goes on the command line, and never into git):

7. On the server, set two shell variables from the Google page, then write them into `.env`:
   `export GOOGLE_OAUTH_CLIENT_ID='the client id'`
   `export GOOGLE_OAUTH_CLIENT_SECRET='the client secret'`
   `printf '%s' "$GOOGLE_OAUTH_CLIENT_ID" | python3 /opt/ssa-scraper/cloud/set_env.py GOOGLE_OAUTH_CLIENT_ID`
   `printf '%s' "$GOOGLE_OAUTH_CLIENT_SECRET" | python3 /opt/ssa-scraper/cloud/set_env.py GOOGLE_OAUTH_CLIENT_SECRET`
   `unset GOOGLE_OAUTH_CLIENT_ID GOOGLE_OAUTH_CLIENT_SECRET`
8. `cd /opt/ssa-scraper && docker compose up -d --force-recreate api`
   Only the API reads these two values, to start a sign-in. Copying uses the permission already
   stored in the database.

**Then, on the dashboard:**

9. Open **Archive storage**. The line under Google Drive says whether it is connected and, after
   a successful check, the Google account email. Keep *include PakistanLawSite judgments* ticked.
   Press **Connect with Google** (or **Reconnect with Google** when the permission is missing or
   Google has revoked it).
10. Open https://www.google.com/device, enter the code shown on the dashboard, sign in, and press
    Allow. If Google says the app is not verified, press Advanced and continue. Leave the
    dashboard open; it waits and then says connected. A folder named **SIKANDER AI Corpus** is
    created, or reused when this app can already see one of that name. Judgments are copied into
    that folder every 30 minutes.

**What this sign-in can and cannot see.** The device client may only ask for
`https://www.googleapis.com/auth/drive.file`. The mirror creates folders and files
(`files().create`) under the corpus folder and reads those back. It does not change or delete
other files. A folder created by a different Google Cloud project, or by hand, is invisible.
The main server's existing connection is left as it is. Reconnecting replaces the stored
permission with this client's permission. In the same Google Cloud project, Drive usually still
shows the folder that project created; if it does not, a new **SIKANDER AI Corpus** folder is
created and later copies go there. The old folder stays in Drive.

**Advanced (existing folder, Web client).** Open *Advanced: paste an OAuth client* only when the
copies must continue in a folder this app did not create. That form still takes a Web
application client id and secret and, when a folder link is pasted, asks for full Drive access.
Google rejects a redirect URI that is a raw IP. Register
`https://YOUR-HOST/oauth/google-drive/callback` on that Web client (for the hostname host,
`https://134-122-92-177.sslip.io/oauth/google-drive/callback`). The device button does not use
that URI.

**One deployment switch:** PakistanLawSite judgments are copied only when the deployment flag
`MIRROR_LOGIN_SESSION_ROWS` is on as well (specification 7.6). Run the **deploy-cloud** workflow
once with *mirror_login_session_rows* set to `true`; public-court judgments are copied without it.

The client secret and the permission Google grants are stored Fernet-encrypted in the
`archive_targets` table and never echoed by the API. To revoke, remove the app under your Google
account's *Security → Third-party access*, and disable the target on the dashboard. The Archive
tab then shows **Reconnect with Google**.

## 4. Operating

```bash
cd /opt/ssa-scraper
docker compose ps                         # health of every service
docker compose logs -f --tail=100         # live logs
docker compose logs worker-public         # one service
docker compose up -d                      # apply .env changes
docker compose down                       # stop (data is kept in Docker volumes)
```

Backups: the database lives in the `pgdata` volume, original documents under `raw/` and `live/`,
encrypted session state in the database. Archive targets are the off-server copy; run
**Reconcile storage** after restoring anything.

`docs/SPEC_COMPLIANCE.md` records where the service stands against the operator's working
specification.

## 5. What the overlay changes

`docker-compose.cloud.yml` adds Caddy (ports 80/443) and `API_BIND=127.0.0.1` keeps port 8000 off
the public interface. Everything you see in the dashboard, the admin key, the human-login
screencast and every keystroke you type into it therefore travels only over TLS. Do not run the
service on a public address without the overlay or an equivalent proxy.

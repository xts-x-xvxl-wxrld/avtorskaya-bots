# Deploying to a Linux VPS

Three long-running processes, one systemd template unit (`bots@.service`), one SQLite
file. Outbound connections only (Telegram MTProto, Moonshot, Google Sheets) — no
webhooks, no open ports besides SSH.

Written for Ubuntu 24.04 (Python 3.12 — the version the test suite is verified on).
The unit files have not been run on a real host yet; do the smoke test at the end.

## 0. Before you start

- **Pick a datacenter where Telegram is stable.** `issues.md` #17: from this Windows
  machine the MTProto connection dropped about every 2 minutes. If the VPS shows the
  same pattern in `journalctl`, move it or add a proxy (there's no proxy setting in the
  code yet — it would be a small change in `bot/userbot.py` / `bot/control_bot.py`).
- **Stop the local bots before starting the server ones.** Running the same Telegram
  account from two places at once makes the session key get rejected
  (`AUTH_KEY_DUPLICATED`) and doubles every reply.
- Fill the six `*_PAYMENT_*` values in `.env` (empty = clients get blank requisites).
- Moonshot account is capped at 3 requests/minute (`issues.md` #19) — check the plan.

## 1. Server prep (as root)

```bash
timedatectl set-timezone Europe/Moscow     # the team operates on Moscow time — see note below
apt update && apt install -y python3.12-venv sqlite3 tmux
adduser --system --group --home /opt/avtorskaya-bots bots
ufw allow OpenSSH && ufw enable
```

Timezone matters: order timestamps, deadline reminders, the 20-hour silence nudge and the
"today" in the system prompt all use the server's local time, so the server must be on
Moscow time (`Europe/Moscow`, UTC+3, no daylight saving). Check with `timedatectl` —
it should say `Time zone: Europe/Moscow (MSK, +0300)`. The services pick it up at start,
so set it *before* the first `systemctl start`.

**Small droplets (512 MB).** Each of the three Python processes sat at roughly 85–90 MB
right after startup in a local measurement (imports only, Windows, no traffic — expect it
to grow with chat history and file handling), so about 270 MB for the bots plus the OS.
On a 512 MB droplet that leaves almost no headroom, and the kernel's out-of-memory killer
would stop a bot mid-conversation. Minimum: add swap as a safety net. Better: resize the
droplet to 1 GB (RAM-only resize, reversible, about $2 more per month).

```bash
fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
echo 'vm.swappiness=10' > /etc/sysctl.d/99-swappiness.conf && sysctl --system > /dev/null
free -h        # Swap line should show 1.0Gi
```

Watch the disk too (10 GB on the smallest droplet): client uploads and deliverables
accumulate, and `backup.sh` keeps 14 days of archives on the same disk by default —
lower `KEEP_DAYS` or copy the archives off the droplet.

## 2. Ship the code (from Windows, in the project folder)

Deploy with an **empty `data/`** — don't copy the local one. It holds test chats, and
the `.session` files belong to the machine they were created on.

```powershell
tar --exclude=data --exclude=LIVE_USER_EXAMPLES --exclude=__pycache__ --exclude=.venv `
    --exclude=.env --exclude=*.session --exclude=*.log `
    --exclude=config/google_service_account.json -czf $env:TEMP\bots.tgz .
scp $env:TEMP\bots.tgz you@SERVER:/tmp/
scp .env you@SERVER:/tmp/bots.env
scp config\google_service_account.json you@SERVER:/tmp/
```

On the server:

```bash
sudo -u bots tar -xzf /tmp/bots.tgz -C /opt/avtorskaya-bots
sudo install -o bots -g bots -m 600 /tmp/bots.env /opt/avtorskaya-bots/.env
sudo install -o bots -g bots -m 600 /tmp/google_service_account.json /opt/avtorskaya-bots/config/
sudo rm /tmp/bots.tgz /tmp/bots.env /tmp/google_service_account.json
sudo -u bots mkdir -p /opt/avtorskaya-bots/data
sudo nano /opt/avtorskaya-bots/.env    # fill *_PAYMENT_*, delete IRINA_2FA_PASSWORD (unused)
```

## 3. Python environment

```bash
cd /opt/avtorskaya-bots
sudo -u bots python3.12 -m venv .venv
sudo -u bots .venv/bin/pip install -r requirements.txt
sudo -u bots .venv/bin/python -m unittest discover -s tests    # expect: OK
sudo -u bots .venv/bin/python scripts/setup_sheet.py           # checks Sheets access
```

## 4. Log the two Telegram accounts in (once, interactively)

The service refuses to start on a session that isn't logged in (exit code 78) — this is
deliberate, so it can't hammer Telegram with login-code requests. Log in by hand:

```bash
tmux new -s login
cd /opt/avtorskaya-bots
sudo -u bots .venv/bin/python run_irina.py     # enter the code from Telegram (+ 2FA password)
# wait for "Ирина userbot started, listening for messages...", then press Ctrl+C TWICE
# (Telethon swallows the first one and the bot just reconnects). Make sure the process is
# really gone (pgrep -f run_irina.py) before starting the service: the same Telegram
# session must never run in two places at once.
sudo -u bots .venv/bin/python run_albert.py    # same for Albert
```

Telegram will show a "new login from <server IP>" notice on each account — expected.
The control bot logs in with its bot token, no code needed.

## 5. Install and start the services

```bash
sudo cp deploy/bots@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bots@control bots@irina bots@albert
systemctl status 'bots@*'
journalctl -u bots@irina -f
```

If you install somewhere other than `/opt/avtorskaya-bots` or use a different user,
edit `User=`, `WorkingDirectory=`, `ExecStart=` and `ReadWritePaths=` in the unit.

Cap journal size so logs don't fill the disk: set `SystemMaxUse=500M` in
`/etc/systemd/journald.conf`, then `systemctl restart systemd-journald`.

## 5a. Watchdog: urgent messages to admins

```bash
sudo cp deploy/bots-watchdog.service deploy/bots-watchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo -u bots .venv/bin/python -m bot.watchdog --test      # every admin gets a test message
sudo systemctl enable --now bots-watchdog.timer
journalctl -u bots-watchdog -n 20
```

It checks once a minute and writes through the control bot's token, so it works when both bots are dead. It cannot
warn about its own server being off. For that, make a check on healthchecks.io (period 1 minute, grace 5 minutes),
connect Telegram there and put the check's address in `.env` as `WATCHDOG_PING_URL`. The ping carries no data.
Before stopping the bots for longer than two minutes, `sudo systemctl stop bots-watchdog.timer`.

## 6. Backups

The database is copied every 15 minutes (kept 2 days), everything else every night (kept 14 days). Every copy of a database is
checked before it counts. The watchdog (step 5a) warns admins when copies stop.

```bash
sudo mkdir -p /var/backups/avtorskaya-bots && sudo chown bots: /var/backups/avtorskaya-bots
sudo cp deploy/bots-backup@.service deploy/bots-backup-db.timer deploy/bots-backup-full.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start bots-backup@db bots-backup@full      # test run
sudo systemctl enable --now bots-backup-db.timer bots-backup-full.timer
```

The nightly archive holds sessions, `.env` and the Google key, and a dead VPS takes its own copies with it. So also pull it to
a computer: `deploy/pull_backup.ps1 -Server user@host` copies the newest one to `%USERPROFILE%\avtorskaya-backups` (kept 30 days,
result in `log.txt`); run it daily from the Windows Task Scheduler.

Restore the database (stop the watchdog too, or it reports the stopped bots):

```bash
sudo systemctl stop bots-watchdog.timer bots@irina bots@control
cd /opt/avtorskaya-bots/data && sudo mkdir /root/broken-db && sudo mv bot.db* /root/broken-db/
sudo sh -c 'gunzip -c /var/backups/avtorskaya-bots/db/bot-<stamp>.db.gz > bot.db' && sudo chown bots: bot.db
sudo systemctl start bots@control bots@irina bots-watchdog.timer
```

## 7. Smoke test before real clients

1. Each admin and worker sends `/subscribe` to the control bot; `/start` shows the menu.
2. From a spare Telegram account, message Irina: greeting → order details → price quote →
   requisites → "paid". Check the row in the Google Sheet and the card in the control bot.
3. `/claim` it, `/deliver` a file, approve it as admin, pay the balance, confirm the
   file arrives.
4. Repeat steps 2–3 once through Albert.
5. `sudo systemctl restart bots@irina` mid-conversation — the chat should carry on.

## After every update: check the alarms (required)

The last step of every deploy, after the bots are restarted and `bots-watchdog.timer` is running again:

```bash
cd /opt/avtorskaya-bots && sudo -u bots .venv/bin/python scripts/check_alarms.py
```

It takes a minute or two and stops nothing. It plays every failure the watchdog knows in a temporary folder, with the code just
installed, then checks the real watchdog, the balance and the outside signal. Fake alarms go nowhere; every admin gets one silent
message «✅ Обновление установлено, тревоги проверены», or a list of what failed. Exit code 1 means the deploy is not finished:
fix it or roll back.

Not covered: healthchecks.io raising its own alarm. No update changes it; every month or two, test it by hand (it alerts the group).

## After deployment: things to verify

**Possible lost updates (`issues.md` #20).** The code logs every time a save overwrites
a row that someone else changed after it was read. Check after the first few days of
real orders, and again after a week:

```bash
# count and show the warnings
sudo journalctl -u 'bots@*' --since '7 days ago' | grep LOST_UPDATE_SUSPECTED | tail -20

# summary by who was overwritten and which columns differed
sudo -u bots /opt/avtorskaya-bots/.venv/bin/python - <<'EOF'
import json, collections
rows = [json.loads(l) for l in open('/opt/avtorskaya-bots/data/lost_updates.jsonl', encoding='utf-8')]
print(len(rows), 'suspected lost updates')
by = collections.Counter(((r['overwritten_writer'] or 'unknown').split(':')[0], r['this_writer'].split(':')[0]) for r in rows)
for (lost, overwriter), n in by.most_common():
    print(f'{n:4d}  write from {lost} overwritten by {overwriter}')
cols = collections.Counter(c for r in rows for c in r['changed'])
print('columns that differed:', dict(cols.most_common(15)))
EOF
```

- **File missing or empty** after real traffic → it isn't happening; close #20.
- **Entries exist:** `changed` also lists columns the saving process changed on purpose,
  so look at the ones it had no reason to touch — `claimed_by`, `deliverable_approved`,
  `paused`, `payment_claim_notified` going back to an old value is a real clobber.
  Send those lines (and the matching `journalctl` window) and we'll decide on the
  field-level fix described in `issues.md` #20.

**Time zone.** `timedatectl` shows `Europe/Moscow`; the timestamps in the Google Sheet's
"Дата/время" column for a test order match Moscow wall-clock time.

## Changing the model or provider (for example Kimi → Qwen on OpenRouter)

The bots talk to any OpenAI-compatible endpoint. Settings are `LLM_API_KEY`, `LLM_BASE_URL`,
`LLM_MODEL` (the old `KIMI_*` names still work when `LLM_*` are unset). Don't switch on a hunch:
the agent depends on the model calling tools reliably, so compare first.

1. Store the OpenRouter key for the comparison script (typed hidden, never shown or logged;
   the bots do not read this variable):
   ```bash
   ssh -t root@<server> "bash /opt/avtorskaya-bots/deploy/set_llm_key.sh"
   ```
2. Replay the same client scenarios on each candidate (uses a throw-away database, fake
   payment details, no Telegram and no Google Sheet; only model calls cost money — cents):
   ```bash
   cd /opt/avtorskaya-bots
   sudo -u bots .venv/bin/python scripts/model_ab.py --models qwen/qwen3.7-plus,qwen/qwen3.8-flash --reasoning off --runs 2
   ```
   Read the summary: scenarios passed, guard firings (`narration_nudge`, `price_guard`, ...),
   how often `tool_choice` was rejected, cost, and time per scenario. Add `--verbose` to read
   the replies themselves.
3. To switch, set in `.env` (replacing the Kimi values) and restart:
   ```
   LLM_API_KEY=<OpenRouter key>
   LLM_BASE_URL=https://openrouter.ai/api/v1
   LLM_MODEL=qwen/qwen3.7-plus
   LLM_REASONING=off
   ```
   ```bash
   sudo systemctl restart bots@irina
   ```
   Roll back by restoring the old values and restarting. With OpenRouter the real cost of every
   call lands in `data/usage.jsonl` (`cost_usd`), so `scripts/usage_report.py` shows what a chat costs.

## Day to day

| Task | Command |
|---|---|
| Logs | `journalctl -u bots@irina -f` |
| Restart one | `sudo systemctl restart bots@irina` |
| After editing `.env` or code | restart all three: `sudo systemctl restart 'bots@*'` |
| Token / cost report | `sudo -u bots .venv/bin/python scripts/usage_report.py` |
| Session got logged out | `sudo systemctl stop bots@irina`, repeat step 4, start again |

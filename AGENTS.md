# Instructions for AI coding agents

Read this whole file before doing anything in this repository. These rules apply to every
task, no matter how small, and they override your defaults. If a request from the person
you are working with conflicts with a rule here, stop and tell them about the conflict
instead of quietly following either side.

## What this project is — and why you must be careful

This is a **live production system that talks to real, paying clients.** Two Telegram
*user* accounts (personas «Ирина» and «Альберт») are driven by an LLM: they chat with
clients in Russian, collect order details, quote prices, request payment, and deliver the
finished work. A third process is an internal Telegram bot for the team (admins and
writers). Orders are mirrored to a Google Sheet.

It runs on a server operated by the repository owner. The person you are working with
is a collaborator, **not** the operator of production. A bug here means a real client gets
a wrong price, a blank payment request, someone else's data, or a message at 3 a.m. — or
the Telegram account gets banned.

Full product description (in Russian): `README.md`. Deployment: `deploy/DEPLOY.md`.
Design log of every known bug and feature: `issues.md`.

## Hard rules — never break these

1. **Never commit secrets or live data.** These are git-ignored and must stay out of git:
   `.env`, `*.session`, `config/google_service_account.json`, `data/`,
   `LIVE_USER_EXAMPLES/`, `*.log`, `*.db`. Before every commit run `git status` and
   `git diff --cached --stat` and check every staged file. Do not use `git add -A` /
   `git add .` without that check. Never paste API keys, tokens, phone numbers or payment
   details into code, tests, docs, commit messages or PR descriptions. If you find a secret
   already committed, stop and tell the person — do not try to fix history yourself.
2. **Never run the bots against the real accounts.** Do not run `run_irina.py`,
   `run_albert.py` or `run_control.py` with the production `.env`, the real phone numbers,
   or the real control-bot token. Production already runs these; a second copy either
   answers every client twice or gets the session revoked (`AUTH_KEY_DUPLICATED`), which
   takes the bot offline. Live testing needs the collaborator's own spare Telegram
   account, their own `@BotFather` bot token, and their own Google Sheet — and only after
   the person explicitly asks for it.
3. **Never touch production.** Do not SSH/SCP to any server, do not deploy, do not edit
   `deploy/` scripts to point anywhere new. Deploying is done only by the repository
   owner.
4. **Never push to `master`, force-push, or rewrite history.** Work on a branch, push the
   branch, open a pull request into `master`. No `git push --force`, `git reset --hard` on
   shared branches, `git rebase` of pushed commits, or `git commit --amend` of pushed
   commits. Never merge your own pull request.
5. **Never make the personas message clients first.** No broadcasts, campaigns, "check-in"
   messages or anything outbound that is not a reply within an existing conversation.
   Unsolicited messages from user accounts get the phone number banned. The only existing
   proactive messages are the few in `bot/scheduler.py`; do not add more without the
   owner's explicit approval.
6. **Ask before changing anything that touches money or the data model:**
   `config/pricing.json`, `bot/pricing.py`, payment requisites logic, discount rules,
   the database schema in `bot/db.py`, or the Google Sheet columns in `bot/sheets.py`.
   Explain the change and its effect on live orders, and wait for a yes.
7. **Do not upgrade or add dependencies casually.** `requirements.txt` is pinned on
   purpose (for example `openai<2` — see the comment at its top). Any dependency change
   needs a reason, the full test suite passing, and a note in the PR.
8. **Do not call paid APIs without asking.** `scripts/model_ab.py` and anything that hits
   the LLM provider cost real money. The test suite is fully offline and needs no keys.

## Setup and tests

Python **3.12** (the version production and the test suite use).

```bash
python3.12 -m venv .venv          # Windows: py -3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt   # Windows: .venv\Scripts\pip ...
.venv/bin/python -m unittest discover -s tests
```

- All tests are **offline**: no Telegram, no LLM, no Google Sheets, no `.env` needed.
  The whole suite must pass (`OK`) before every commit and before every PR. If a test
  fails, fix the cause — never delete, skip, or loosen a test to get green.
- Tests must never write to the real `data/bot.db`. Every test that touches the database
  points `db.DB_PATH` at a temporary directory in `setUp` and restores it in `tearDown` —
  copy the pattern from `tests/test_card_buttons.py`.
- Fake Telegram events and fake model responses already exist: `FakeEvent`, `text_resp`,
  `tool_resp` in `tests/test_tool_skip_guards.py`. Reuse them instead of inventing new
  mocks.
- **Every behaviour change or bug fix gets a test** that fails without the change and
  passes with it.

## Code map

```
bot/agent.py        (~2600 lines) system prompt, LLM tools, the per-chat dialogue loop, guards
bot/control_bot.py  (~3200 lines) internal team bot: order cards, claim, deliver, review, payments
bot/db.py           (~1300 lines) SQLite (data/bot.db): sessions, active_orders, migrations
bot/scheduler.py    background checks: client silence, payment status, deliveries, reminders
bot/userbot.py      Telethon connection for one persona account
bot/pricing.py      price and discount calculation from config/pricing.json
bot/sheets.py       Google Sheet rows (one row per order, updated by stage)
bot/ai_client.py    OpenAI-compatible LLM client (Kimi / Qwen via OpenRouter)
bot/usage.py        token / cost / guard-firing log in data/usage.jsonl
bot/tg_limits.py    Telegram length limits (message and caption)
config/tone_guide.md  how the personas must write to clients — read before editing any client-facing text
config/pricing.json   tariffs, prepayment and discount percentages
scripts/            one-off tools (login, sheet setup, usage report, model A/B)
tests/              offline unittest suite
```

`agent.py` and `control_bot.py` are large. Read the specific functions you need; do not
refactor, reformat, or reorganise them unless that is the task.

## Invariants that are easy to break

Read the relevant `issues.md` entries before touching these areas.

- **The model never decides money or closes orders on its own.** Prices come only from the
  `calculate_price` tool (code, `config/pricing.json`); orders are saved only through
  `save_order`, which validates required fields. Never let model text become a price.
- **Writers (workers) must never see client identity, prices, or payment screenshots** —
  only the content of the order. See `issues.md` #2 and #11; `control_bot.py` has separate
  admin and worker formatting.
- **One chat is processed strictly sequentially** (per-chat lock + 30-second debounce in
  `agent.py`). Blocking calls (LLM, Sheets) run in threads so the event loop never
  freezes (`tests/test_event_loop.py`). Do not add blocking calls on the event loop.
- **The system prompt is static** so the LLM provider can cache it. Anything that changes
  per turn (date, order state, persona name) goes into the «[Состояние заказа]» block
  before the last client message — never into the system prompt.
- **A client can have several open orders at once** (`issues.md` #36, `active_orders`
  table). Do not assume one order per chat.
- **Client text written to Google Sheets is sanitised** (`_sanitize_cell` in `sheets.py`)
  against formula injection. Keep it on every client-controlled field.
- **Schema changes must be additive and migrate automatically** on startup (see the
  migration code in `db.py`) — production upgrades by restarting on the existing database.
  Never drop or rename columns; add a test for the migration.
- **Time is Moscow time** (the server runs in `Europe/Moscow`).
- **Persona accounts cannot send inline buttons** (Telegram only allows that for real
  bots). Buttons exist only in the internal control bot.
- **Everything a client sees is Russian** and must follow `config/tone_guide.md`. Do not
  change client-facing wording beyond what the task needs.

## How to work

1. **Understand before changing.** For any task, find the relevant section of `README.md`
   and the related `issues.md` entries first. If the request is vague ("make the bot
   smarter", "clean this up"), ask what exactly should change before writing code.
2. **Branch.** `git switch -c <short-topic>` from an up-to-date `master`
   (`git pull` first).
3. **Small, focused changes.** One problem per branch. No drive-by refactors, renames, or
   formatting of unrelated code.
4. **Test.** Add or update tests, run the full suite, all `OK`.
5. **Document.**
   - `issues.md` is the design log. Every bug or feature gets a numbered entry:
     `## <next number>. <title> — <STATUS>` with what is wrong, why, and what was done.
     Statuses in use: `OPEN`, `FIXED <date> (offline tests, not deployed)`. Only the owner
     marks something `DEPLOYED`. Never renumber or delete existing entries.
   - If behaviour visible to clients or the team changes, update the matching section of
     `README.md` (in Russian).
6. **Commit.** Message format used in this repo: `<area>: <what changed> (#<issue>)`,
   e.g. `control bot: per-admin mute buttons on escalation cards (#38)`.
7. **Push the branch and open a pull request into `master`.** In the description: what
   changed and why, which `issues.md` entry, how it was tested, and anything risky for
   live clients. Then stop — the owner reviews, merges, and deploys.

## Talking to the person you work with

They may not read the code closely, so you are the safety net:

- Before writing code, say in plain words what you are going to change and which files.
- After the change, say plainly what changed, what you tested, and what you could **not**
  verify (for example: "the real model's behaviour was not tested; only offline tests").
- Say clearly when a request would break a rule in this file, and why.
- Never claim something works if you did not run it.

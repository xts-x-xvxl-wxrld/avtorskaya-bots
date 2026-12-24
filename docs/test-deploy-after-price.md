# Test deploy of `code-decides` without merging

For the owner: puts the branch on the server, with the new after-price loop switched on for **one chat only**. Then run
[`live-test-after-price.md`](live-test-after-price.md) from your own Telegram.

**What reaches whom**

- Your test chat: the new loop with Luna (`AGENT_LOOP=test`, issues.md #87).
- **Everyone who writes to Irina:** the three fixes #85, #86 and #88 (corrections, payment amounts, price). They follow
  `COLLECT_HANDLER`, which is already on. Offline tests pass; they have not run in a live chat yet.
- Albert and the staff bot keep the old code until they restart. If one restarts by itself it loads the new files, which
  is fine: the loop stays limited to your chat.

No change to the database structure, `config/` or dependencies. Do it at a quiet hour: a message that arrives in the
30 seconds before the restart may get no answer.

Replace `SERVER` with your server's address. If a check does not show what is written here, stop: nothing is live until
step 6.

## 1. On your PC (PowerShell, in the repo folder)

First make sure the branch contains everything that is on `master`:

```powershell
git fetch origin; git log --oneline code-decides..origin/master
```

This must print **nothing**. If it lists commits, `master` has moved: merge it into `code-decides` and test again first,
or this deploy would undo what those commits fixed.

Then pack two versions: the branch, and the `master` it is built on (used only for comparison).

```powershell
git -c core.autocrlf=false archive --format=tar.gz -o "$env:TEMP\bots-test.tgz" code-decides
```

```powershell
git -c core.autocrlf=false archive --format=tar.gz -o "$env:TEMP\bots-base.tgz" origin/master
```

```powershell
scp "$env:TEMP\bots-test.tgz" "$env:TEMP\bots-base.tgz" root@SERVER:/root/
```

```powershell
ssh root@SERVER
```

Everything below runs on the server, **in this one session** (it uses the variables `APP`, `NEW`, `BASE` and
`CHAT`).

## 2. Unpack next to the live bot and check

```bash
APP=/opt/avtorskaya-bots; NEW=$(mktemp -d /root/bots-test-XXXX); BASE=$(mktemp -d /root/bots-base-XXXX); cd $APP
tar -xzf /root/bots-test.tgz -C $NEW && tar -xzf /root/bots-base.tgz -C $BASE
```

**The server must run exactly the `master` this branch is built on:**

```bash
diff -r --strip-trailing-cr -x __pycache__ $BASE/bot $APP/bot && echo "SAME AS MASTER"
```

Must print only `SAME AS MASTER`. **Anything else: stop.** The server then has code this branch does not know about, and
installing would silently remove it.

Now run the branch's tests:

```bash
(cd $NEW && PYTHONDONTWRITEBYTECODE=1 $APP/.venv/bin/python -m unittest discover -s tests 2>&1 | tail -3)
```

Must end with `OK`.

## 3. Check the current settings (shows no keys)

```bash
grep -E '^(LLM_BASE_URL|LLM_MODEL|LLM_REASONING|LLM_PROVIDER_ORDER|COLLECT_HANDLER|AGENT_LOOP)' .env
```

Needed: `LLM_BASE_URL=https://openrouter.ai/api/v1` and `COLLECT_HANDLER=on`, and no `AGENT_LOOP` line yet. Luna goes
through the same OpenRouter key. `LLM_MODEL` stays as it is.

## 4. Find your chat id

From the Telegram account you will test with, send Irina `test-4711` and wait a minute.

```bash
sudo -u bots sqlite3 data/bot.db "SELECT chat_id FROM sessions WHERE persona='irina' AND messages LIKE '%test-4711%';"
```

Exactly one number should come back. Put it here:

```bash
CHAT=123456789
```

See what this chat already has:

```bash
sudo -u bots sqlite3 data/bot.db "SELECT order_id, status, price FROM active_orders WHERE chat_id=$CHAT UNION ALL SELECT order_id, status, price FROM orders WHERE chat_id=$CHAT;"
```

If any order was ever paid (`in_progress`, `completed` and so on), the 10% discount will be refused. That is correct;
the live test script says which amounts to expect then.

## 5. Back up

```bash
sudo -u bots $APP/deploy/backup.sh
B=/root/predeploy-87; mkdir -m 700 $B && cp -a bot .env $B/ && ls $B/bot | head -3
```

The first command must print `backup ok`. If `mkdir` says the folder exists, a previous attempt left it: do not
overwrite it, use another name here and in the rollback.

## 6. Install and restart Irina only

```bash
for f in turn_loop phrases reader collect ai_client agent; do install -o bots -g bots -m 644 $NEW/bot/$f.py bot/$f.py; done
printf '\nAGENT_LOOP=test\nAGENT_LOOP_CHATS=%s\nAGENT_LOOP_MODEL=openai/gpt-6-luna\nAGENT_LOOP_REASONING=low\n' "$CHAT" >> .env
sudo -u bots env PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -c "from bot import userbot, agent as a; print(a.AGENT_LOOP, set(a.AGENT_LOOP_CHATS), a.AGENT_LOOP_MODEL, a.COLLECT_HANDLER)"
```

The last line must print `test {your id} openai/gpt-6-luna True`. If it prints anything else or an error, go to
"Full rollback": the running bot still has the old code. If it is right:

```bash
systemctl restart bots@irina && sleep 15 && systemctl is-active bots@irina && journalctl -u bots@irina --since '-1 min' --no-pager | tail -15
```

`active`, «started, listening for messages», no `Traceback`.

## 7. Test

Run `live-test-after-price.md`. To watch it live, in this session:

```bash
tail -f data/usage.jsonl | grep --line-buffered agent_loop
```

**Every line must show your chat id.** If you ever see another one, use "Stop the new loop" at once.

## Stop the new loop (keeps the three fixes)

```bash
cd /opt/avtorskaya-bots && sed -i 's/^AGENT_LOOP=.*/AGENT_LOOP=off/' .env && systemctl restart bots@irina
```

## Full rollback (back to `master`)

Restores the old code and settings. Orders and messages stay: do **not** restore the database, you would lose what
clients wrote since. The middle command removes a service mark that the new code leaves in some chats and the old code
would send to the model provider.

```bash
cd /opt/avtorskaya-bots && systemctl stop bots@irina
```

```bash
sudo -u bots .venv/bin/python - <<'EOF'
import json, sqlite3
c = sqlite3.connect("data/bot.db", timeout=30)
c.execute("BEGIN IMMEDIATE")
n = 0
for persona, chat, text in c.execute("SELECT persona, chat_id, messages FROM sessions WHERE messages LIKE '%\"change_request\"%'").fetchall():
    messages = json.loads(text)
    for m in messages:
        m.pop("change_request", None)
    c.execute("UPDATE sessions SET messages=? WHERE persona=? AND chat_id=?", (json.dumps(messages, ensure_ascii=False), persona, chat))
    n += 1
c.commit()
print("chats cleaned:", n)
EOF
```

```bash
B=/root/predeploy-87; for f in phrases reader collect ai_client agent; do cp -a $B/bot/$f.py bot/$f.py; done; rm bot/turn_loop.py; cp -a $B/.env .env
systemctl start bots@irina && sleep 15 && systemctl is-active bots@irina
```

If Albert or the staff bot restarted in the meantime, restart them too: `systemctl restart bots@albert bots@control`.

## Afterwards

- The server now runs code that is not in `master`. The next normal deploy from `master` would undo it, so either merge
  the branch or roll back before then.
- `$NEW`, `$BASE`, `/root/bots-test.tgz`, `/root/bots-base.tgz` and `/root/predeploy-87` can be deleted once you are sure. The last one holds a copy of
  `.env` with the keys.

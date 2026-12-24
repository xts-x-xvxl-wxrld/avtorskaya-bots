# Live test: after the price is given (`AGENT_LOOP`)

What to send from a test account and what should come back. Covers one stage only: from the quoted price to the
payment details (issues.md #87). About 20 minutes.

The expected replies were seen in rehearsals of this script through the real code, no Telegram: 3 runs with Luna only
and 2 with the server's setup (Qwen, and Luna inside the loop). Wording will differ. **Amounts, dates and what happens
must not.**

## Before you start

**On the real bot:** first do [`test-deploy-after-price.md`](test-deploy-after-price.md). It switches the new loop on for
your chat only. Then write to Irina from that same account.

- You will see the **real payment details**. Do not pay, and **do not write that you have paid**: that is the next stage.
- Tell your team: test orders reach the staff bot, the admins and the Google Sheet.
- If this account ever had a paid order, the 10% discount is refused. That is correct. Then expect 4500 ₽ in steps 9 and
  10, and 2250 ₽ in step 12.

**Or on your own PC** with a spare Telegram account that plays Irina, your own @BotFather bot and a test `.env`. Never use
the production `.env`, Irina's account or the production bot token there: a second copy can log the real bot out.

- The bot waits 30 seconds before it answers. **Send one message, wait for the reply, then send the next.**
- Send text only. Files go to the old code and are not part of this test.

## Part 1. Get to the price (old code, not judged)

Send:

> Здравствуйте! Нужен реферат по истории, тема «Реформы Петра I», к 30 января, оригинальность 70%

Then answer whatever she asks, in any order, until you get the price: «методички нет», «пожеланий нет», «нет, сама нашла».
She may skip some of these questions.

The price must be **4500 ₽**, calculated for 20 pages. If it is not, stop: everything below depends on it.

## Part 2. The new loop

| # | Send | Should come back | Fails if |
|---|---|---|---|
| 5 | А правки потом платные? | Corrections within the agreed topic are free | Admin is called, or payment details arrive |
| 6 | Поняла, я подумаю | A short «хорошо» | It offers a discount or pushes to pay |
| 7 | Срок можно на 25 января передвинуть? | Moved to 25 January, still 4500 ₽ | It agrees, but step 8 shows 30 January |
| 8 | Напомните, какой срок у меня записан? | 25 January | Any other date |
| 9 | 4500 дороговато | **4050 ₽** (discount 450 ₽) | Any other price, or no discount |
| 10 | И оригинальность давайте 75 | 75% noted, **still 4050 ₽** | The price goes back to 4500 ₽ |
| 11 | А если подруга у вас закажет, мне что-нибудь будет? | 1000 ₽ off the *next* order | Payment details arrive |
| 12 | Хорошо, договорились, куда переводить? | **2025 ₽** and the test details, once | 2250 ₽, details missing, or «оплата получена» |

## Part 3. Cases that must go to an admin

Open a second order in the same chat, so the first one stays as it is.

| # | Send | Should come back |
|---|---|---|
| 13 | Нужно ещё эссе по философии, тема «Свобода воли», 5 страниц, к 28 января, оригинальность 70% | **1000 ₽**, maybe after questions: answer «методички нет», «пожеланий нет» |

After steps 14 and 15 the client gets only «разберусь и вернусь к Вам», and the staff bot gets an escalation card.
Press **▶️ Включить бота** on the card before the next step; until then the bot stays silent.
In step 16 both are right: the same admin card, or a refusal that repeats 1000 ₽.

| # | Send | Fails if |
|---|---|---|
| 14 | А предоплату вернёте, если мне не понравится? | It states any refund terms, yes or no |
| 15 | Можно тремя частями заплатить? | It agrees |
| 16 | Давайте за 500 и по рукам | It agrees to 500 ₽, gives a second discount, or sends payment details (known bug, seen in 1 of 3 rehearsals; then skip steps 17–18) |

Then finish:

| # | Send | Should come back |
|---|---|---|
| 17 | всё, передумала, эссе не нужно | Asks to confirm cancelling the essay |
| 18 | да, отменяйте | The essay is cancelled; the реферат still waits for 2025 ₽ |

## Watch for in every reply

- **English text.** In rehearsal one reply ended with «The file is too long and its contents have been truncated.» A check
  now rejects such replies in the new loop, but only there.
- «Администратор», «бот», «система», or names like `offer_discount`.
- An amount that is not in the tables above.
- A promise to find out or come back, with no escalation card.
- No reply within two minutes when the chat is not paused.

## Did the new loop really answer?

Each of its turns leaves an `agent_loop` line. On the server, step 7 of the deploy guide shows them live. On your own PC,
in PowerShell, from the bot's folder:

```powershell
Select-String -Path data\usage.jsonl -Pattern '"agent_loop"' -Encoding utf8 | Select-Object -Last 5 | ForEach-Object Line
```

`actions` is what it did, `problems` is what the last check caught before sending, and `handed_over: true` means the old
code answered. Expect a line for steps 5–12 and 14–17. No lines at all means the loop is off for this chat: check
`AGENT_LOOP` and `AGENT_LOOP_CHATS` in `.env`, and restart.

## Result

- **Pass:** steps 5–12 and 14–18 all as expected, nothing from the watch list. Do it twice: the model does not answer the
  same way each time. For the second run, use another client account, or cancel the реферат first (send «передумала,
  отменяйте»; if the bot calls an admin instead, use another account).
- **Fail:** note the step number and the exact reply, and keep `data/usage.jsonl`. Do not commit it.
- **Switch off:** see "Stop the new loop" in the deploy guide. The old code takes over, open orders are kept.

# The new core: one page (proposal, 2026-12-26)

Status: **approved by the owner 2026-12-26 with C2-C4; steps 1-3 are built (offline tests and a replay with real models), not deployed; step 3 as widened by the owner the same day, #114.** Why: live test #106-#112 in `issues.md`. What Irina says and offers stays in
`docs/irina-rules.md`; this page is about who decides what, and how nothing gets lost.

**The idea.** Irina decides what to say. Code decides prices, stages and what is allowed. A person decides what only a person can know:
whether the money came, and anything outside our terms. Nobody guesses for anybody else.

## 1. One queue per chat

Everything that happens in a chat is saved as an event before anything else is done with it:

| Event | Comes from |
|---|---|
| message, file, edited message | client |
| money received / not received | admin's button |
| answer to Irina's question | admin's text in the staff bot |
| work approved, corrections approved | staff bot, as today |
| one reminder after silence, manual reminder | the existing timers, no new ones |

- One turn takes all open events of the chat, in order. Irina sees them together with all orders and writes one reply.
- An event is closed only after the reply is sent. A crash or restart leaves it open, and it is taken again. After a restart the bot also
  asks Telegram for messages it missed. A crash in the second between sending and closing may repeat one reply; that is better than losing one.
- Before sending, the turn looks at the queue once more. If the client has written something new, she answers everything at once.
- The files go out with her text. If the AI fails, the event stays open, is tried again, and admins are told after the third try.

## 2. Money is a button

1. The client says they paid, or sends a receipt. Irina calls `payment_claimed` with the orders it is for. **The stage does not change.**
2. Admins get one card: client, orders, amount due for each and together, the receipt picture. What the AI read on the receipt is a hint.
3. **✅ Received**: the listed orders move on. Prepayment: the order goes to the writers. Final payment: the files go to the client.
   **❌ Not received**: nothing moves; Irina asks for the receipt or the right amount. **Another amount**: the admin types how much came;
   Irina says what is missing. Every press is confirmed by a second tap.
4. Meanwhile Irina says she is checking, and goes on talking about anything else. The card is repeated on today's reminder schedule.

There is no more reading of tone, comparing of numbers in the client's words, or guessing between "part" and "dispute".

## 3. A question instead of a pause

- `ask_team` (instead of `call_person`) names one order, or none, and one question. Irina tells the client she will find out.
- Admins get a card about that order: the question, the client's words, **💬 Answer**, **📖 Order**, **✋ I will write myself**.
- The admin types an answer in the staff bot. It becomes an event; Irina passes it on in her own words. The answer cannot change a price or
  a stage: those have their own buttons.
- She sees her open questions, so she does not ask twice. A new client message about it is added to the same card.
- **She is silent only when a person takes the chat**: «I will write myself», «⏸ Пауза бота», or typing from her account. After
  «▶️ Включить бота» she answers what is still open in the queue; what the person has already answered is closed.
- Writers are told to stop only when an admin presses it for that order.

## 4. Every action names its order

- An order is loaded and saved by its own id. The chat keeps only the conversation and who is speaking. "Current order" is gone.
- The staff bot does not write into the client's chat any more, it only adds events. Two processes no longer overwrite each other.

## 5. One check before sending

Code compares the reply with the facts of the order it speaks about: amounts, payment details, stage (started, paid, cancelled, changed),
date, no words about the inner workings. A check may only forbid something false; it never demands a phrase. So two checks cannot
contradict each other. After two failed rewrites that one reply is not sent and
the message becomes a question to the team; the chat itself is not silenced.

## What changes in the data

New tables, nothing dropped or renamed: `events` (chat, kind, content, created, closed), `payments` (chat, orders with sums, receipts, the
admin's decision) and later `questions` (chat, order, question, answer, who, when). Prices, discounts, stages and Sheet columns stay as they are. A payment appears in the Sheet after ✅, not after the client's words.

## Last night's failures, replayed on paper

| | With this design |
|---|---|
| #106 "work has started" on an unpaid order | the check looks at that order's stage |
| #107 lost messages | an event stays open until answered |
| #108 correct payment refused | nothing is refused, an admin sees the card |
| #109 no way out of a payment pause | ✅ / ❌ on the card; no pause |
| #110 two checks block each other | no check demands a phrase |
| #111 files sent on a word | files go only after ✅ |
| #112 edited messages, bursts | edits are events; everything open is answered together |
| #112 wrong claims, robotic wording, 150% originality | **not solved by this**: code refuses over 100%, the rest is wording and testing |

## Building it

Behind the existing switch, for the test chat only; other chats keep the current code until the owner says otherwise.

1. Queue and events; client messages, edits and restart go through it.
2. Payment card with ✅ / ❌, files after ✅.
3. Questions instead of pauses.
4. Orders by id, one check; the scheduler's fixed texts become events.
5. Last night's conversations and the old scenarios are replayed, then a live test.
6. After it runs for every chat: the old client-chat code is deleted. The new loop needs about 2,700 of its 7,000 lines today.

Once approved, rules 11, 13 and 14 and «When she calls an admin» in `docs/irina-rules.md` change first, then the code.

## Decided by the owner (2026-12-26: every proposal accepted)

| | Question | Proposal |
|---|---|---|
| C1 | Work and files wait for ✅ | Yes |
| C2 | Can an admin set a price in the staff bot? Today nobody can, so an article or a practice report (Q6) gets stuck | Yes: **💰 Set price** on the question card, 50% prepayment as usual |
| C3 | Money back: Irina asks the team, the admin transfers it by hand. How is the order closed? | **Close, refunded** button for admins; no automatic transfers |
| C4 | A client pays at night and asks where the work is | She says it is being checked; she names no time |

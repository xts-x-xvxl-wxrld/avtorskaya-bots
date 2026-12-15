# Staff bot redesign

Ticket: `issues.md` #40. Status: **design agreed 2026-12-15**, not implemented yet.
The build plan (six steps, one PR each) is in the ticket.

---

## Step 1. Every function the staff bot has today

Legend:
- **Button**: keep, reachable by a button (no typing).
- **Alert**: keep as a message the bot sends on its own; at most a button or two under it.
- **Merge**: keep the function, but fold it into another screen.
- **Drop**: remove (a typed duplicate of something that already has a button).
- **?**: needs the owner's decision.

### Writer (исполнитель)

| # | Function | Today | Proposal |
|---|---|---|---|
| W1 | New paid order alert, with the client's files | alert + «✅ Взять заказ» | **Alert** + button |
| W2 | Browse free orders and take one | menu, `/orders`, `/claim ID` | **Button** (drop `/orders`, `/claim`) |
| W3 | My orders: see the card | menu, `/myorders` | **Button** (drop `/myorders`) |
| W4 | Get the client's files for my order | «📎 Файлы» | **Button** |
| W5 | Hand in finished work (files + comment for the admin) | «📤 Сдать работу», `/deliver ID` | **Button** (drop `/deliver`) |
| W6 | Corrections from the client → answer them | alert + «📤 Ответить на правки», `/reply ID` | **Alert** + button (drop `/reply`) |
| W7 | Work / answer sent back by the admin → resubmit | alert + button | **Alert** + button |
| W8 | Deadline and unanswered-corrections reminders | alert | **Alert** + «Открыть заказ» |
| W9 | "Payment not found, stop working" notice | alert | **Alert** |
| W10 | Turn new-order alerts on/off | `/subscribe`, `/unsubscribe` | **Button** (settings toggle) |
| W11 | Give up an order I took | not possible (admin only) | **Button** «Отказаться» → admin approves, decided 2026-12-15 (see below) |

### Admin

| # | Function | Today | Proposal |
|---|---|---|---|
| A1 | Overview of what's waiting | long text on the home screen | **Merge** into short counters on the home buttons |
| A2 | All active orders | menu (read-only), `/active` | **Button**, with actions on the card (A13–A16) |
| A3 | Escalation: bot stopped and needs help | alert every 30 min, menu, `/escalations` | **Alert** + buttons |
| A4 | Escalation: turn the bot back on in that chat | button, `/resume persona chat_id` | **Button** (drop the typed hint in the text) |
| A5 | Escalation: stop reminders, for me or for all admins | 2–3 buttons | **Merge** into one «🔕 Не напоминать» → choose me / all |
| A6 | Manual takeover (admin wrote from the persona account) | alert + keep off / turn on | **Alert** + buttons |
| A7 | Payment check: see the screenshot | alert, menu, `/payments` | **Alert** + button |
| A8 | Payment not found → pause / payment found → resume | buttons + `/pause_payment ID note`, `/resume_payment ID` | **Button** (optional comment as a step) |
| A9 | Review handed-in work: file, approve, send back with a reason | alert, menu, `/reviews` | **Alert** + buttons |
| A10 | Review: replace the file (all / add / one) | button + file upload | **Button** |
| A11 | Review: custom text to the client / back to standard | buttons | **Button** |
| A12 | Review an answer to corrections: approve / send back / replace | alert, menu | **Alert** + buttons |
| A13 | Hand an order to another writer or to me | `/reassign ID @user` only | **Button** (pick from the team list) |
| A14 | Return an order to the free list | `/unclaim ID`; button only after removing a writer | **Button** |
| A15 | Pause / resume the bot in any client chat | `/pause persona chat_id`, `/resume …` only | **Button** on the order card |
| A16 | Mark the writer as paid (the «Касса» tab in the Sheet) | `/paid_writer ID` only | **Button** on the order card |
| A17 | Clients we're waiting on (price or invoice sent, then silence) | menu, read-only | **Button**: filter under 🗂 Заказы + «Напомнить клиенту», decided 2026-12-15 (see below) |
| A18 | Bot declined a client (technical topic) | alert, text only | **Alert** |
| A19 | Can't deliver to a client N times in a row | alert, text only | **Alert** + «Открыть заказ» |
| A20 | Google Sheet sync broken | alert, text only | **Alert** |
| A21 | Overdue deadline / corrections unanswered too long / writer removed | alert with `/reassign` hint | **Alert** + «Передать заказ» button |
| A22 | Team: list | menu (read-only), `/list_staff` | **Button** |
| A23 | Team: add a writer by @username | `/add_writer` only | **Button** → type @username, with «✖ Отмена» |
| A24 | Team: remove a writer (+ return their orders) | `/remove_writer` only | **Button** with confirmation |
| A25 | Everything a writer can do (admins take orders too) | same menu | **Button**: decided 2026-12-15, admins write orders too |

---

## Display rules (draft, from the owner's brief)

1. **One item = one card = one phone screen.** A card is at most ~15 short lines of text and
   at most 4 rows of buttons. Long text (topic, corrections, escalation reason) is cut with
   «…» and opened with a «📖 Полностью» button.
2. **Every list is a card pager.** Opening a section shows the first card (newest or most urgent
   first). Under it, always in the same place:
   `[◀️] [3 / 7] [▶️]`
   `[⬅️ Назад] [🏠 Меню]`
   No text lists and no lists of buttons to choose from.
3. **Everything is a button.** Typing happens only when free text is unavoidable
   (a reason for sending work back, a text to the client, @username, files). Then the bot says
   exactly what to send and shows «✖ Отмена». Typed commands stay only as hidden
   backups, or are dropped.
4. **Only valid actions are shown.** The buttons depend on the order's state; no button that
   answers "you can't do that now".
5. **Irreversible actions ask once:** approving work (it goes to the client), sending back,
   returning an order to the free list, removing a writer.
6. **Same card everywhere.** An alert, a list page and a search result show the same card
   with the same buttons. After an action the card updates in place and shows the result
   («✅ Одобрено — Ольга, 14:02»).
7. **Navigation edits one message** instead of sending new ones, so the chat doesn't fill up.
   Alerts are the only new messages.
8. **No technical ids** (chat_id, persona keys). The order number is the only handle.
   Writers never see the client's name, the price or payment screenshots.

### Telegram limits the layout has to respect

- Button data ≤ 64 bytes (order number + action fits; long payloads don't).
- Text ≤ 4096 characters; a caption on a file ≤ 1024.
- A text message can't be edited into a file message: files are sent as a separate message
  («📎 Файлы» / «📎 Показать чек»).
- Other admins' copies of the same alert don't update on their own: whoever acts second
  gets "already handled by …". Making every copy update would mean remembering the message
  ids of each alert (a new table, so a database change that needs approval).

---

## Step 2. Admin vs writer, grouped into sections (draft)

Sections are grouped by **what the person came to do**, not by type of data:
"what needs me right now", "find or manage an order", "manage people", "my settings".
Alerts are not a section: they open the same card the section would show.

### Writer home (3 buttons, no sub-sections needed)

| Section | Contains |
|---|---|
| 🆕 Свободные заказы (N) | W1, W2: pager of free orders → «✅ Взять» |
| 📋 Мои заказы (N) | W3–W7, W11: pager of my orders → «📎 Файлы», «📤 Сдать работу» / «📤 Ответить на правки», «Отказаться» |
| ⚙️ Настройки | W10: new-order alerts on/off |

### Admin home

| Section | Contains |
|---|---|
| 📥 Ждут решения (N) | One queue instead of today's three sections, most urgent first: escalations (A3–A6), payments to check (A7–A8), work and answers to review (A9–A12), writers' «Отказаться» requests (W11). Every card in it is something only an admin can unblock. |
| 🗂 Заказы | All open orders, with filters as buttons: «В работе», «Свободные», «Ждём клиента» (A17), «Проблемные» (overdue, no writer, can't deliver). Order card actions: A13–A16. Later: find by order number. |
| 👥 Команда | A22–A24: pager of team members → «➖ Убрать»; «➕ Добавить исполнителя». |
| ⚙️ Настройки | Alerts on/off. |
| 📋 Мои заказы (N) | Decided 2026-12-15: admins also take and write orders (A25). Same as the writer's section (W3–W7), but the card shows the admin view (client, price). |

Admins take free orders from 🗂 Заказы → «Свободные» → «✅ Взять». The new-order alert
(W1) goes to admins as well, as today.

Decided 2026-12-15: an admin may approve their own handed-in work (as today; no
change in `_apply_approve_deliverable`).

Info-only alerts (A18–A20) need no section.

## Step 3. Screens and flows (to do)

## Step 3. Card contents and readability (draft, 2026-12-15)

Every order exists in two sizes:

- **Short card**: what you need to decide whether to look closer. Used in every list
  and every alert.
- **Full card**: opened with «📖 Подробнее», closed with «Свернуть». Everything the
  writer needs to do the work.

### Readability rules

1. **Two-line header:** line 1 = what it is (`Курсовая · 30 стр.`), line 2 = order
   number and state (`Заказ 1042 · свободен`). The header never changes position.
2. **One fact per line**, starting with a fixed icon. No `Label: value` lists, no
   paragraphs in the short card.
3. **At most 4–5 lines** in the short card. A long topic is cut to one line with «…».
4. **Human dates:** `20 дек (через 5 дн.)`, `сегодня в 14:02`, never `2026-12-20`.
5. **Empty fields are not shown** (no "Пожелания: —").
6. **The full card is split into small sections** (Тема / Требования / Пожелания / Срок)
   with blank lines between them, not one long block.
7. **Same icon = same meaning** everywhere (⏰ deadline, 📝 topic, 🎓 originality,
   📎 files, 👤 client, 💰 money, ✍️ writer).
8. **The card is plain text, not HTML or Markdown**, because client text can contain
   anything (as today in `_format_order`). Only the header could be made bold safely,
   since we write it ourselves.

### What each card shows

| Card | Short version | Extra in full version |
|---|---|---|
| Free order (writer) | type + volume, deadline, topic (1 line), originality, number of files | full topic, wishes, file list |
| My order (writer) | the same + what's next («Ждёт сдачи», «Есть правки») | full topic, wishes, corrections text |
| Order (admin) | type + volume, client + persona, price + paid %, writer, deadline | everything in the writer's full card + status history |
| Queue: payment | which payment, client, amount, when the receipt came | — («Показать чек» sends the photo) |
| Queue: review | order, who wrote it, number of files, comment (1 line) | full comment |
| Queue: escalation | order or client, reason (1–2 lines), how long ago | full reason |

Writers' cards keep hiding the client, price and payment (invariant from #2 / #11).

## Step 4. Screens and navigation (draft, 2026-12-15)

### Navigation map

```
/start or 🏠 Меню
│
├─ WRITER HOME            "Мария, исполнитель" + 1–2 summary lines
│   ├─ 🆕 Свободные заказы (N) ─ pager ─ card: [Подробнее] [✅ Взять заказ]
│   ├─ 📋 Мои заказы (N) ──────── pager ─ card: [Подробнее] [📎 Файлы клиента]
│   │                                          [📤 Сдать работу | 📤 Ответить на правки]
│   │                                          [Отказаться]
│   └─ ⚙️ Настройки ──────────── [🔔 Уведомления: вкл/выкл]
│
└─ ADMIN HOME             "Ольга, админ" + 1–2 summary lines
    ├─ 📥 Ждут решения (N) ───── pager, most urgent first, one card per decision:
    │      payment ─ [Показать чек] [Оплата есть] [Оплаты нет]
    │      review  ─ [Файлы] [✅ Одобрить] [↩️ На доработку] [Заменить файл]
    │      escalation ─ [Включить бота] [🔕 Не напоминать] [Открыть заказ]
    │      writer gives up ─ [В свободные] [Передать] [Оставить у исполнителя]
    ├─ 📋 Мои заказы (N) ──────── same as writer, admin view of the card
    ├─ 🗂 Заказы (N) ─ filter: [В работе] [Свободные] [Ждём клиента] [Проблемные]
    │      «Ждём клиента» card: [Напомнить клиенту] [Пауза бота]
    │      └─ pager ─ card: [Подробнее] [Передать] [В свободные] [Пауза бота]
    │                       [Исполнителю оплачено] / [✅ Взять] on free orders
    ├─ 👥 Команда (N) ─ pager ─ member card: [Её заказы] [Убрать]
    │      └─ [➕ Добавить] → type @username
    └─ ⚙️ Настройки
```

### Standard buttons and their places

| Row | Content |
|---|---|
| 1–2 | Actions for this card (only the ones valid right now) |
| next | Pager `◀️ · n / N · ▶️` (hidden when N = 1) |
| last | `⬅️ Назад` (one level up) · `🏠 Меню` when two or more levels deep |

### Home screen text

Short status, not a report: who you are and the 1–2 things that need you
(«1 сдать сегодня», «4 ждут вашего решения»). Counters on the buttons.
Today's long dashboard (`_dashboard_lines`) goes away.

### Picking a person («Передать»)

A short list of team members as buttons, each with how many orders they have now, plus
«Себе» and «✖ Отмена». This is the one place where a list of buttons beats a pager:
it's a choice, not something to read. Replaces `/reassign ID @user`.

### Typing steps

The bot says what to send, who will see it, and shows «✖ Отмена». After the text
arrives, the card it came from updates. Used for: reason for sending back work, own
text to the client, @username of a new writer, comment for "payment not found",
files when handing in or replacing work.

### Confirmations

One extra screen `[Да, <действие>] [Отмена]` for: approving work (it goes to the
client), sending work back, returning an order to the free list, removing a writer,
handing an order to someone else, answering a writer's «Отказаться» request,
reminding a client. Everything else acts at once.

### After an action

The card is edited in place to show the result and who did it
(«✅ Оплата подтверждена · Ольга, сегодня в 14:05»); the pager stays, so the next
item is one tap away. Toast notifications (`event.answer`) only for errors and
"already handled by …".

### Alerts

An alert is a new message with the same short card and buttons as in the section,
plus `🏠 Меню`. Pressing a button on an alert behaves exactly as on the section card.

### Writer gives up an order («Отказаться»), decided 2026-12-15: only with admin approval

The writer asks; an admin decides. The order stays with the writer until then.

1. Writer's own order card → «Отказаться» → typing step: «Напишите коротко, почему
   отказываетесь. Это увидят только админы.» + «✖ Отмена».
2. The writer's card now shows «⏳ Запрос на отказ отправлен», and «Отказаться» becomes
   «Отозвать запрос». The writer keeps working on the order until an admin answers.
3. The request lands in admins' 📥 Ждут решения (and as an alert):
   «Мария хочет отказаться от заказа 1042» · reason (1–2 lines) · stage
   («в работе» / «правки у исполнителя») · deadline («через 5 дн.»).
   Buttons: `[В свободные] [Передать] [Оставить у Марии]`.
   - «В свободные»: same as the admin's «В свободные» (`_apply_reassign(order, None, …)`),
     new-order alert goes out again.
   - «Передать»: the person picker (screen 9).
   - «Оставить у Марии»: optional comment typing step, then the writer gets
     «Админ оставил заказ 1042 за вами» + the comment.
4. The writer gets the answer as an alert with the order's short card.

Available at any stage while the order is with the writer (before hand-in, while
waiting for review, during corrections): the admin sees the stage and decides.
Not available once the order is completed.

Storage: the pending request and its reason need two new fields on the order
(for example `release_requested_at`, `release_reason`): an additive schema change in
`db.py`, needs the owner's yes at implementation time.

### «Напомнить клиенту» on «Ждём клиента» cards, decided 2026-12-15

This sends a message to the client from the persona account, outside a reply. AGENTS.md
rule 5 lists that as a ban risk, so it is limited:

- **The bot already sends one automatic reminder** 20 h after silence
  (`check_silence` in `scheduler.py`, `SILENCE_NUDGE_HOURS`, texts `NUDGE_TEXT` /
  `PAYMENT_SILENCE_NUDGE_TEXT`). The card shows whether it went out and when
  («Напоминание: отправлено вчера в 10:00»).
- The button appears only after the automatic reminder was sent and at least 24 h have
  passed since it, and works **once per order** («Напомнено вручную · Ольга, 17 дек»).
- Text: the same fixed, tone-guide-checked wording as the automatic reminder; the
  confirmation screen shows the exact text before sending. No model-written text.
- Not sent if the chat is paused, the model is mid-reply in that chat
  (`agent.chat_is_busy`), or the client wrote in the meantime (the card would have left
  «Ждём клиента» by then).
- Goes through the persona's own client (`mark_bot_send` + `_record_outbound`, as the
  scheduler does), so the dialogue history and the Sheet stay correct.
- Needs a way to send from the control bot process through the persona account. Today
  the control bot only writes flags to the DB and the persona processes do the sending,
  so this is likely a "send requested" flag picked up by the scheduler. Storing it may
  need a new column on the order (`manual_nudge_at`): a schema change, additive, needs
  the owner's yes at implementation time.

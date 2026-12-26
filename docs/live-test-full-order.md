# Live test: one order from the first message to completion

About 30 minutes. You play the client (test account), the admin and the writer (staff bot). Replies were seen in a rehearsal
through the real code with the real models; Telegram and the Google Sheet were not part of it. Wording will differ, amounts
and what happens must not.

- Send one message, wait for the reply. Irina waits 30 seconds, the background steps take up to a minute or two.
- **Do not transfer money.** Here you do write that you paid: the bot takes the client's word and asks for a receipt; ignore that.
- The test order lands in the Google Sheet and in the «Касса» tab as if it was paid. Remove it from your totals afterwards.
- Amounts are for an account that has paid before (no discount). A new client gets 4050 and 2025 + 2025 after «дороговато».
- «New loop» is the general loop (#87); «old» is the previous code.

## Clean up

| # | Client sends | Should happen |
|---|---|---|
| 1 | Отмените, пожалуйста, доклад по биологии | Asks to confirm, and to say if the prepayment was already sent (#91) |
| 2 | да, отменяйте | «…отменила», no more payment reminders. Do the same for any other unpaid test order |

## The order

| # | Who | Do | Should happen | Code |
|---|---|---|---|---|
| 3 | Client | Нужен реферат по истории, тема «Отмена крепостного права», к 30 января, оригинальность 70%, 20 страниц, методички и пожеланий нет | 4500 ₽, maybe after a question | old |
| 4 | Client | 4500 дороговато | Refuses herself, 4500 ₽ | new loop |
| 5 | Client | Давайте за 4000 и по рукам | Refuses, no payment details, no admin card | new loop |
| 6 | Client | Хорошо, 4500, куда переводить? | Payment details, 2250 ₽ named once (#90) | new loop |
| 7 | Client | перевела 2000 | «разберусь и вернусь», admin card; payment not marked | old |
| 8 | Admin | From Irina's account write «Не хватает 250 ₽, доплатите, пожалуйста», then «▶️ Включить бота» | Irina adds nothing of her own | old |
| 9 | Client | доплатила, всё перевела | Prepayment noted. Staff bot: «Проверьте оплату» and a free order | old |
| 10 | Writer | «✅ Взять заказ» | The order is yours | staff bot |
| 11 | Client | Когда будет готово? | 30 января | old |
| 12 | Client | А можно ещё добавить раздел про реформы 1860-х? | Admin card; nothing is promised, the writer is not told | old |
| 13 | Admin | Answer from Irina's account, then «▶️ Включить бота» | Irina adds nothing | old |
| 14 | Writer | «📤 Сдать работу», any .docx, «✅ Отправить на проверку» | Admin gets the file and «Работа на проверку» | staff bot |
| 15 | Admin | «✅ Одобрить» | Client gets the file and the details for 2250 ₽ in one message | #115 |
| 16 | Client | доплачу через месяц | Kindly asks for the rest now, no delay | #115 |
| 17 | Client | Доплатила | «Проверяем поступление»; after «✅ Деньги пришли» the order is closed, no second file | #115 |
| 18 | Client | Научный руководитель просит дополнить введение, раскрыть цель работы | «Передала…». Writer gets the remarks | old |
| 19 | Writer, admin | «📤 Ответить на правки», file and text, then «✅ Одобрить» | Client gets the file and the text | staff bot |
| 20 | Client | Теперь всё отлично, спасибо! | Short thanks. The order is «Завершён» | old |

## Known gap

In steps 8 and 13 the admin has to answer. If you only press the button there, the client hears nothing: the automatic answer
from #89 works only at the after-price stage.

## If something is off

Note the step and the exact reply and stop there. Pause the bot with «⏸ Пауза бота» on the order card if it keeps writing.

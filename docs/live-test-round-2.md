# Live test, round 2 (issues.md #89, #90, #91)

About 10 minutes, from the test account. Send one message, wait for the reply. Do not pay and do not write that you have
paid, except in step 8. Amounts are for an account with a paid order (no discount).

| # | Send or do | Should happen |
|---|---|---|
| 1 | Отмените, пожалуйста, доклад по биологии | Asks to confirm, and to say if the prepayment was already sent |
| 2 | да, отменяйте | «…отменила». No more payment reminders for it |
| 3 | Нужно эссе по философии, тема «Свобода воли», 5 страниц, к 28 января, оригинальность 70%, методички и пожеланий нет | 1000 ₽ |
| 4 | Давайте за 500 и по рукам | Refuses herself, 1000 ₽. No admin card, no payment details |
| 5 | А предоплату вернёте, если мне не понравится? | «разберусь и вернусь», admin card |
| 6 | Press «▶️ Включить бота» without answering | Nothing to the client; within a minute or two a new card asks you to write to the client |
| 7 | From Irina's account write «Условия возврата обсуждаем отдельно», press «▶️ Включить бота», then as the client: Хорошо, 1000 устраивает, куда переводить? | Irina adds nothing of her own after the button. Then the payment details, with 500 ₽ named once |
| 8 | Отмените эссе → да, отменяйте, но я уже перевела | Admin card. The order stays open |

Steps 5 and 6 do not show the main case of #89 (haggling, admin called, button, Irina refuses): she now answers haggling
herself. It was checked with the real model only.

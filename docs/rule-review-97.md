# Rule review for #97 (2026-12-26, commit ee1dc66)

Read-only review of what decides Irina's replies. Nothing in the bot was changed. Line numbers are for ee1dc66.

## Size

| | Today | Simple version (experiment) |
|---|---|---|
| Conversation code (agent, collect, reader, router, phrases, turn_loop, methodics) | ~6,300 lines in functions and constants | 258 lines on top of the shared actions |
| Main instructions | ~2,480 words + ~1,350 in the tool descriptions, 200+ words like «не», «нельзя», «только» | ~470 words |
| Ways to answer one message | 3 (two loops, then the old path) | 1 |
| Reasons to send a reply back to the AI (old path) | 14 | one check |
| Word patterns (regex) | 65 | about 19 |

By a trace of the calls, about 4,470 of the 6,300 lines are not needed by the staff bot, the scheduler, files, money or the new loop.
It is an estimate: file questions may need some of them back.

## Contradictions

| # | One place says | Another place says | Result |
|---|---|---|---|
| 1 | Old prompt: «Уточню и вернусь с ответом» when there is no date | Only «разберусь … вернусь» or the word «администратор» calls a person (`agent.py:91`) | A promise nobody hears about |
| 2 | A promise needs a person | Code itself sends «Секунду … вернусь с ответом» in three places (`agent.py:5120, 5779, 5812`) and alerts nobody | The client can wait forever |
| 3 | Old prompt: call a person from risk 3 of 10, «лучше лишний раз» | New loop: do not call a person if you can answer | Depends on which path took the message |
| 4 | Old prompt: still unhappy with the price after the discount, call a person | New loop: refuse herself, however often they ask | Same |
| 5 | Old path and price stage: «показать кусочек», call a person | Payment stage: refuse herself | Same (D6) |
| 6 | Old prompt: «для клиента ты — живой человек» | New loop: do not deny being a bot | Same (D1) |
| 7 | Writer gets the full prompt and all tools | Its task says «инструменты не вызывай»; if it calls one, the reply is thrown away (`agent.py:3598, 3641`) | Lost replies, a second model call |
| 8 | Prompt: call `start_new_order` for another work | Code refuses it when the router has decided (`agent.py:5151`) | The AI is told off for following the prompt |
| 9 | Prompt: collect one question at a time, then `calculate_price` and `save_order` | Code asks the questions and counts the price itself (#60, #88) | Two owners of one job |
| 10 | Checker: a second work must go to `other_matter` | After `request_prepayment` that action is closed | Chat paused on «да, подходит. и ещё реферат» |
| 11 | Simple version: refuse part payment | Also: call a person for a special condition | Admin called every time |
| 12 | Simple version: «ответь сама. После этого скажи, что разберёшься и вернёшься» | «После этого» was meant for calling a person | Likely cause of admin calls on «как там моя курсовая?» |

## Keep (code decides)

1. Prices and discounts come from `pricing.py` and the discount rule.
2. Every amount in a reply must be a real one; phone, bank and recipient only from code.
3. Prepayment only after the client has seen the price and agreed; another amount is not agreement.
4. Payment is marked only from the client's own words, for the full amount; a second reading confirms it.
5. An order changes only if the action succeeded, and the order is in the right stage.
6. Technical works are declined (`pricing.py` list).
7. Writers never see contacts, prices or receipts.
8. One message at a time per chat, the 30 s wait, silence while paused, file type and size limits.
9. «Разберусь и вернусь» only together with a call for a person, and the reverse: no silent failure without an alert.

## Merge (one place instead of several)

- Five prompts and twelve stage instructions: one short prompt plus facts.
- Order readers (`extract`, `intent`, `read`, collect plan, router): the AI itself, through actions that name an order.
- The 14 rewrite reasons and the claims checker: one check before sending.
- Two lists of when to call a person: the one in #97.

## Delete

- Ready-made replies in `phrases.py` and the escalation and refusal variants (automatic messages of the scheduler stay).
- Patterns that guess the client's meaning: doubt about price, draft request, remarks, new work, cancel, paid in full.
- Nudges about style: repeated reply, «стандартная» originality, volume, narration, unclear focus.
- Cutting sentences out of a finished reply and gluing questions, price or thanks to it.
- «Asked twice, call a person» (`collect.MAX_ASKS`).
- Switches `COLLECT_HANDLER`, `FIELD_EXTRACTION`, `MESSAGE_INTENT`, `ROUTER_NEW_ORDERS`.

Order of work: build the one path beside the old one, compare on the 18 chats, then delete the old path in one commit. Deleting piece
by piece first would break the path that still answers.

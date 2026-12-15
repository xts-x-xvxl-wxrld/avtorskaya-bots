"""
Отчёт по расходу токенов из data/usage.jsonl (его пишет bot/usage.py на каждый
вызов модели). Запуск:

    python scripts/usage_report.py                 # всё накопленное
    python scripts/usage_report.py --since 2026-10-04
    python scripts/usage_report.py --path other.jsonl
"""
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from bot import usage  # noqa: E402


def load(path: Path, since: str | None) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            if since and row["ts"] < since:
                continue
            rows.append(row)
    return rows


def totals(rows: list[dict]) -> dict:
    t = defaultdict(float)
    for r in rows:
        t["calls"] += 1
        t["prompt"] += r["prompt_tokens"]
        t["cached"] += r["cached_tokens"]
        t["write"] += r["cache_write_tokens"]
        t["completion"] += r["completion_tokens"]
        t["reasoning"] += r["reasoning_tokens"] or 0
        t["cost"] += r["cost_usd"] or 0
        t["latency"] += r["latency_s"]
    return t


def line(label: str, rows: list[dict]) -> str:
    t = totals(rows)
    hit = t["cached"] / t["prompt"] * 100 if t["prompt"] else 0
    return (
        f"{label:34s} calls={int(t['calls']):4d}  prompt={int(t['prompt']):8d}  cached={hit:5.1f}%  "
        f"completion={int(t['completion']):7d}  cost=${t['cost']:.4f}  avg_latency={t['latency'] / t['calls']:.1f}s"
    )


def group(rows: list[dict], key) -> dict:
    out = defaultdict(list)
    for r in rows:
        out[key(r)].append(r)
    return out


GUARD_MEANING = {
    "auto_escalation": "ответ обещал «передать/разберусь и вернусь», а escalate_to_admin не вызван — код эскалировал сам",
    "admin_word_replaced": "в ответе прозвучал «администратор» — клиенту ушла безопасная фраза",
    "originality_nudge": "клиент не назвал оригинальность, а ответ говорит, что выбран «стандартный» уровень — повтор вызова модели",
    "originality_nudge_ignored": "после повтора ответ всё ещё выбирает оригинальность за клиента — ушёл как есть",
    "payment_nudge": "клиент написал, что перевёл, а confirm_payment_sent не вызван — повтор вызова модели",
    "narration_nudge": "модель написала «сейчас посчитаю/записала», а инструмент не вызван — повтор вызова модели",
    "price_guard": "в ответе сумма в ₽, которую не вернул ни один инструмент — повтор вызова модели",
    "price_guard_fallback": "после повтора сумма всё ещё выдуманная — ответ заменён, чат эскалирован",
    "correction_nudge": "несколько заказов, замечания к сданной работе, а request_correction не вызван — повтор вызова модели",
    "correction_nudge_ignored": "после повтора request_correction так и не вызван — замечания к сданной работе не переданы",
    "stale_focus_nudge": "несколько заказов, фокус устарел, а ответ не уточняет, о какой работе речь — повтор вызова модели",
    "stale_focus_question": "после повтора вопрос о заказе так и не задан — клиенту ушёл вопрос, составленный кодом",
    "field_capture": "клиент назвал данные заказа, а чат-модель не вызвала update_order — поля записал код (отдельный вызов purpose=extract)",
}


def print_guards(guards: list[dict], n_turns: int) -> None:
    """Срабатывания кодовых страховок: по ним видно реальную частоту «молчаливых» пропусков
    инструмента у модели — то, что синтетический A/B (по 5 прогонов) показать не мог."""
    if not guards:
        print("\nСрабатываний кодовых страховок за период нет.")
        return
    per_event = group(guards, lambda r: r["event"])
    print(f"\nСрабатывания страховок (ходов с вызовом модели за период: {n_turns}):")
    for event, rs in sorted(per_event.items(), key=lambda kv: -len(kv[1])):
        rate = f"  ({len(rs) / n_turns * 100:.1f} на 100 ходов)" if n_turns else ""
        print(f"  {event:22s} {len(rs):4d}{rate}  — {GUARD_MEANING.get(event, '')}")
    print("Последние срабатывания:")
    for r in guards[-5:]:
        print(f"  {r['ts']} {r['event']:20s} {str(r.get('persona')):7s} {str(r.get('status')):14s} {str(r.get('snippet', ''))[:80]!r}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", default=str(usage.USAGE_LOG_PATH))
    ap.add_argument("--since", help="YYYY-MM-DD[ HH:MM:SS], только вызовы начиная с этого момента")
    args = ap.parse_args()

    path = Path(args.path)
    if not path.exists():
        print(f"Нет файла {path} — бот ещё не сделал ни одного вызова модели с учётом токенов.")
        return
    all_rows = load(path, args.since)
    if not all_rows:
        print("Нет записей за выбранный период.")
        return
    # строки purpose="guard" (bot/usage.record_event) — не вызовы модели: токенов у них нет
    guards = [r for r in all_rows if r.get("purpose") == "guard"]
    rows = [r for r in all_rows if r.get("purpose") != "guard"]

    print(f"Файл: {path}   период: {all_rows[0]['ts']} … {all_rows[-1]['ts']}\n")
    if not rows:
        print("Вызовов модели с учётом токенов за период нет.")
        print_guards(guards, 0)
        return
    print(line("ВСЕГО", rows))
    for purpose, rs in sorted(group(rows, lambda r: r["purpose"]).items()):
        print(line(f"  purpose={purpose}", rs))

    chat_rows = [r for r in rows if r["purpose"] == "chat"]
    if chat_rows:
        turns = group(chat_rows, lambda r: (r.get("persona"), r.get("chat_id"), r.get("turn")))
        sizes = sorted(len(v) for v in turns.values())
        first, later = [], []
        for v in turns.values():
            ordered = sorted(v, key=lambda r: r.get("iteration", 0))
            first.append(ordered[0])
            later.extend(ordered[1:])
        print(f"\nХодов (ответов клиенту): {len(turns)}   вызовов модели на ход: "
              f"среднее {sum(sizes) / len(sizes):.1f}, медиана {sizes[len(sizes) // 2]}, макс {sizes[-1]}")
        extract_cost = sum(r["cost_usd"] or 0 for r in rows if r["purpose"] == "extract")
        extract_note = f" (+${extract_cost / len(turns):.4f} на ход — фиксация полей, purpose=extract)" if extract_cost else ""
        print(f"Средняя цена хода: ${sum(r['cost_usd'] or 0 for r in chat_rows) / len(turns):.4f}{extract_note}")
        print("\nКеш по месту в ходе (первый вызов хода платит за промах после паузы клиента, остальные — внутри хода):")
        print(line("  первый вызов хода", first))
        if later:
            print(line("  последующие вызовы хода", later))

        print("\nПо стадии заказа:")
        for status, rs in sorted(group(chat_rows, lambda r: r.get("status")).items(), key=lambda kv: str(kv[0])):
            print(line(f"  {status}", rs))

        print("\nПо персоне:")
        for persona, rs in sorted(group(chat_rows, lambda r: r.get("persona")).items(), key=lambda kv: str(kv[0])):
            print(line(f"  {persona}", rs))

        print("\nСамые дорогие чаты:")
        per_chat = sorted(group(chat_rows, lambda r: (r.get("persona"), r.get("chat_id"))).items(),
                          key=lambda kv: -sum(r["cost_usd"] or 0 for r in kv[1]))
        for (persona, chat_id), rs in per_chat[:5]:
            print(line(f"  {persona}/…{str(chat_id)[-4:]}", rs))

        no_usage = sum(1 for r in rows if not r["prompt_tokens"])
        if no_usage:
            print(f"\n!! Вызовов без usage в ответе API: {no_usage} — по ним токены не посчитаны")
        nudges = sum(1 for r in chat_rows if r.get("nudge"))
        forced = sum(1 for r in chat_rows if r.get("tool_choice") == "required")
        not_stop = [r for r in chat_rows if r.get("finish_reason") not in ("stop", "tool_calls")]
        t = totals(chat_rows)
        print(f"\nВызовов после «нудж»-повтора (модель отделалась текстом): {nudges}")
        print(f"Вызовов с tool_choice=required: {forced}")
        print(f"Вызовов с необычным finish_reason (length и т.п.): {len(not_stop)}")
        print(f"Токенов записи в кеш (cache_write): {int(t['write'])}   reasoning_tokens (если API отдаёт): {int(t['reasoning'])}")
        share = t["completion"] * 15 / max(t["cost"] * 1_000_000, 1) * 100
        print(f"Доля output (completion) в стоимости чат-вызовов: {share:.0f}%")
    print_guards(guards, len(group(chat_rows, lambda r: (r.get("persona"), r.get("chat_id"), r.get("turn")))) if chat_rows else 0)


if __name__ == "__main__":
    main()

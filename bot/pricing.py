import json
import re
from datetime import date, datetime
from pathlib import Path
from typing import Optional

PRICING_PATH = Path(__file__).resolve().parent.parent / "config" / "pricing.json"

# Ключевые слова технических направлений (правило 1) — если тема или тип
# работы содержит любое из них, автоматический расчёт не выполняется вообще,
# независимо от типа работы (правило 31).
_TECHNICAL_KEYWORDS = (
    "программир", "информатик", "инженер", "математик", "физик", "хими",
    "алгоритм", "автоматизац", "схемотехник", "машиностроен", "строительств",
    "приборостроен", "вычислительн",
    # расширено по примерам заказчика (2026-11): технические работы не принимаются вовсе,
    # а прежний список ловил только прямые слова вроде «программирование» — «веб-приложение
    # на Django» или «расчёт редуктора» уходили в автоматическую цену. Основа защиты — правило в
    # промпте (модель отказывает по смыслу, см. decline_order); список — страховка.
    "программн", "дифференциальн", "алгебр", "геометри", "тригонометр", "механик",
    "термодинам", "электротехник", "электрическ", "электроэнерг", "электроник", "радиотехник",
    "теплотехник", "теплоэнергет", "гидравлик", "сопромат", "редуктор", "чертеж", "чертёж",
    "робототехник", "мехатроник", "строительн", "нейросет", "кибербезопасн", "субд",
    "веб-приложен", "веб приложен", "вебприложен", "телеграм-бот", "телеграм бот",
    "чат-бот", "чат бот", "чатбот",
)
# Не простые подстроки: слова с окончаниями и латиница. «Экономика», «маркетинг (в том числе
# цифровой и SEO)», «бизнес-план», «эконометрика» техническими НЕ считаются — см. тесты.
_TECHNICAL_IT_RE = re.compile(
    r"\bit\b|айти"
    r"|\b(?:django|python|java(?:script)?|c\+\+|c#|sql|html|css|php|linux|android|ios)\b"
    r"|мобильн\w*\s+приложен"
    r"|баз[аыеуой]\w*\s+данных"
    r"|нейронн\w*\s+сет|машинн\w*\s+обучен|искусственн\w*\s+интеллект"
    r"|информационн\w*\s+(?:систем|технолог|безопасност)"
    r"|защит\w*\s+информаци"
    r"|сопротивлен\w*\s+материал"
    r"|\bсмет",
    re.IGNORECASE,
)

# Порядок важен: более специфичные проверки идут раньше общих, чтобы не
# спутать похожие слова (например, «магистерская» раньше общих «мелких» слов).
_CATEGORY_KEYWORDS = [
    ("kandidat", ("кандидат",)),
    ("magistr", ("магистер",)),
    ("diplom", ("диплом", "вкр")),
    ("kursovaya", ("курсов", "курсач", "курсак", "курсяк")),
    ("referat", ("реферат",)),
    ("small_presentation", ("презентац", "преза", "презу", "презы", "презк", "слайд")),
    ("small_other", (
        "эссе", "речь", "доклад", "сообщени", "конспект", "тезис",
        "ответы на вопрос", "тест", "кейс", "аннотац", "рецензи",
        "аналитическ", "план", "обзор литератур",
    )),
    # Дальше — типы, которых нет в детальных правилах 1-33 (реферат/курсовая/
    # диплом/магистерская/кандидатская/мелкие работы); для них считаем по
    # старой схеме "среднее диапазона" — см. _calculate_legacy.
    ("statya", ("статья", "статью", "статьи", "научн")),
    ("praktika", ("практик",)),
]

_CANONICAL_LABELS = {
    "small_presentation": "Презентация",
    "small_other": "Мелкая работа",
    "referat": "Реферат",
    "kursovaya": "Курсовая",
    "diplom": "Диплом/ВКР",
    "magistr": "Магистерская диссертация",
    "kandidat": "Кандидатская диссертация",
    "statya": "Научная статья",
    "praktika": "Отчёт по практике",
}

_EMPTY_TEXT_MARKERS = ("", "нет", "нету", "-", "не будет", "без методички", "без пожеланий")


def load_pricing() -> dict:
    with open(PRICING_PATH, encoding="utf-8") as f:
        return json.load(f)


def writer_payout(price: int) -> int:
    """Сколько причитается исполнителю с заказа — фиксированный процент от
    цены (writer_payout_percent в pricing.json, сейчас 50%), одинаковый для
    всех исполнителей и типов работ. См. control_bot._writer_due / касса."""
    percent = load_pricing().get("writer_payout_percent", 50)
    return round((price or 0) * percent / 100)


def normalize_work_type(text: str) -> Optional[str]:
    """Старое публичное API (использовалось только внутри этого модуля) —
    возвращает человекочитаемое название категории, если тип распознан."""
    category = _classify_by_keywords(text)
    return _CANONICAL_LABELS.get(category) if category else None


def _coerce_int(value) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    match = re.search(r"\d+", str(value))
    return int(match.group()) if match else None


def _parse_percent(text: str) -> Optional[int]:
    """Оригинальность, как её назвал клиент, в проценты. None — если не
    указана или явно сказано, что требований нет (правило 18/19: тогда
    оригинальность не участвует в расчёте цены). Назван процент — он и действует, что бы ни стояло рядом:
    «60% (сервис проверки не указан)» — это 60, а не «без требований» (issues.md #98)."""
    if not text:
        return None
    t = text.strip().lower()
    if t in _EMPTY_TEXT_MARKERS:
        return None
    match = re.search(r"\d+", t)
    if match:
        return int(match.group())
    return None     # «не важно», «без требований», «не указана»


def _parse_date(text: str) -> Optional[date]:
    if not text:
        return None
    try:
        return datetime.strptime(text.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _is_technical(topic: str, work_type: str) -> bool:
    text = f"{topic or ''} {work_type or ''}".lower()
    if _TECHNICAL_IT_RE.search(text):
        return True
    return any(kw in text for kw in _TECHNICAL_KEYWORDS)


def _classify_by_keywords(work_type: str) -> Optional[str]:
    t = (work_type or "").lower()
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(kw in t for kw in keywords):
            return category
    return None


def _classify_by_volume(page_count: Optional[int], assumed: list) -> Optional[str]:
    """Правило 29 — если тип явно не назван, определяем его по объёму."""
    if page_count is None:
        return None
    if page_count <= 20:
        category = "referat"
    elif page_count <= 40:
        category = "kursovaya"
    elif page_count <= 80:
        category = "diplom"
    else:
        category = "kandidat"
    assumed.append(
        f"тип работы не назван явно клиентом — определён предположительно по "
        f"объёму ({page_count} стр.): «{_CANONICAL_LABELS[category]}», уточните у клиента"
    )
    return category


def _volume_surcharge(page_count: Optional[int], standard_pages: int, tolerance: int,
                       rate_per_page: int, standard_label: str, assumed: list) -> int:
    """Правила 15-17: доплата только за страницы сверх допустимого отклонения."""
    if page_count is None:
        assumed.append(f"объём не указан — принят стандартный объём {standard_label} ({standard_pages} стр.)")
        page_count = standard_pages
    over = max(0, page_count - (standard_pages + tolerance))
    return over * rate_per_page


def _price_small(category: str, page_count: Optional[int], slide_count: Optional[int],
                  originality_percent: Optional[int], pricing: dict, assumed: list) -> tuple:
    """Правила 4-8, 18: мелкие работы и презентации — по страницам/слайдам."""
    comments = []
    min_price = pricing["small_work_min_price"]

    if category == "small_presentation":
        if slide_count is None:
            assumed.append("количество слайдов не указано — применена минимальная стоимость мелкой работы")
            slide_count = 0
        base = max(slide_count * pricing["small_work_rate_per_slide"], min_price)
        comments.append("Речь к защите включена в стоимость в качестве бонуса")
    else:
        if page_count is None:
            assumed.append("объём (страниц) не указан — применена минимальная стоимость мелкой работы")
            page_count = 0
        base = max(page_count * pricing["small_work_rate_per_page"], min_price)

    if originality_percent is not None:
        comments.append(
            f"Оригинальность {originality_percent}% указана для справки — на цену мелкой работы не влияет"
        )
    return base, comments


def _price_referat(page_count: Optional[int], originality_percent: Optional[int],
                    cfg: dict, tolerance: int, assumed: list) -> tuple:
    """Правило 9: цена реферата зависит от требуемой оригинальности."""
    comments = []
    if not originality_percent:
        base = cfg["base_price_no_originality"]
    elif originality_percent <= 75:
        base = cfg["base_price_originality_75"]
    elif originality_percent <= 80:
        base = cfg["base_price_originality_80"]
    else:
        base = cfg["base_price_originality_80"]
        comments.append(
            f"Запрошенная оригинальность {originality_percent}% выше максимального тарифного "
            "порога (80%) — цена может потребовать ручной корректировки"
        )
    surcharge = _volume_surcharge(page_count, cfg["standard_pages"], tolerance,
                                   cfg["surcharge_per_page"], "реферат", assumed)
    return base, surcharge, comments


def _price_kursovaya(page_count: Optional[int], originality_percent: Optional[int],
                      cfg: dict, tolerance: int, assumed: list) -> tuple:
    """Правило 10: для курсовой оригинальность влияет на цену бинарно (есть/нет)."""
    base = cfg["base_price_with_originality"] if originality_percent else cfg["base_price_no_originality"]
    surcharge = _volume_surcharge(page_count, cfg["standard_pages"], tolerance,
                                   cfg["surcharge_per_page"], "курсовая", assumed)
    return base, surcharge, []


def _price_fixed(category: str, page_count: Optional[int], originality_percent: Optional[int],
                  cfg: dict, tolerance: int, assumed: list) -> tuple:
    """Правила 11-13, 19: диплом/магистерская/кандидатская — базовая цена
    фиксирована, оригинальность фиксируется в расчёте, но её не меняет."""
    comments = []
    base = cfg["base_price"]
    surcharge = _volume_surcharge(page_count, cfg["standard_pages"], tolerance,
                                   cfg["surcharge_per_page"], _CANONICAL_LABELS[category], assumed)
    if originality_percent is not None:
        comments.append(
            f"Требуемая оригинальность {originality_percent}% зафиксирована для исполнителя, "
            "на базовую цену не влияет"
        )
    return base, surcharge, comments


def _calculate_legacy(category: str, discount_type: str, pricing: dict) -> dict:
    """Научная статья и отчёт по практике не описаны в правилах 1-33 —
    считаем их по старой схеме (среднее диапазона min/max по прайсу)."""
    canonical = _CANONICAL_LABELS[category]
    rng = pricing["ranges"][canonical]
    round_to = pricing.get("round_to", 500)
    mid = (rng["min"] + rng["max"]) / 2
    base_price = round(mid / round_to) * round_to

    discount_amount = 0
    if discount_type == "decline_offer":
        percent = pricing.get("decline_discount_percent", 0)
        discount_amount = round(base_price * percent / 100 / round_to) * round_to
    elif discount_type in ("referral", "referral_credit"):
        discount_amount = pricing.get("referral_discount_flat", 0)

    price = max(base_price - discount_amount, 0)
    return {
        "price": int(price),
        "base_price": int(base_price),
        "volume_surcharge": 0,
        "rush_surcharge": 0,
        "discount_type": discount_type if discount_amount else "none",
        "discount_amount": int(discount_amount),
        "manual_reason": None,
        "work_type_matched": canonical,
        "comments": [],
        "assumed": [],
    }


def calculate_price(work_type: str, topic: str = "", discount_type: str = "none",
                     page_count=None, slide_count=None, originality: str = "",
                     deadline: str = "", order_date: str = "",
                     methodics: str = "", wishes: str = "") -> dict:
    """Считает предварительную стоимость по правилам 1-33 (см. договорённость
    с заказчиком). discount_type: 'none', 'decline_offer' (разовая скидка при
    сомнении клиента, только первый заказ), 'referral_credit' (кредит рекомендателю за
    приведённого клиента, issues.md #63) или 'referral' (прежняя скидка новому клиенту — только у
    заказов, рассчитанных до #63). Обе последние — referral_discount_flat.

    Методичка (methodics) и пожелания (wishes) — правила 23-28 требуют сверять
    их с рассчитанной ценой на предмет более строгих требований (объём,
    оригинальность, структура, источники и т.п.). Модуль не читает содержимое
    файлов — это делает менеджер вручную; здесь только фиксируется, что
    сверка нужна, если поле не пустое."""
    pricing = load_pricing()

    page_count = _coerce_int(page_count)
    slide_count = _coerce_int(slide_count)
    originality_percent = _parse_percent(originality)
    assumed: list = []

    if _is_technical(topic, work_type):
        return {
            "price": None,
            "base_price": None,
            "volume_surcharge": 0,
            "rush_surcharge": 0,
            "discount_type": "none",
            "discount_amount": 0,
            "manual_reason": "Требуется ручная оценка технической работы",
            # технические работы не принимаются вовсе: агент отказывает клиенту (agent.decline_order),
            # а не считает цену и не отдаёт на ручную оценку
            "technical": True,
            "work_type_matched": None,
            "comments": [],
            "assumed": [],
        }

    category = _classify_by_keywords(work_type)
    if category is None:
        category = _classify_by_volume(page_count, assumed)

    if category is None:
        return {
            "price": None,
            "base_price": None,
            "volume_surcharge": 0,
            "rush_surcharge": 0,
            "discount_type": "none",
            "discount_amount": 0,
            "manual_reason": f"не удалось распознать тип работы «{work_type}» по прайсу — цену называет менеджер вручную",
            "work_type_matched": None,
            "comments": [],
            "assumed": [],
        }

    if category in ("statya", "praktika"):
        return _calculate_legacy(category, discount_type, pricing)

    tolerance = pricing.get("volume_tolerance_pages", 5)
    comments: list = []

    if category in ("small_presentation", "small_other"):
        base, extra_comments = _price_small(category, page_count, slide_count,
                                             originality_percent, pricing, assumed)
        volume_surcharge = 0
        norm_days = pricing["small_work_standard_deadline_days"]
    elif category == "referat":
        cfg = pricing["referat"]
        base, volume_surcharge, extra_comments = _price_referat(
            page_count, originality_percent, cfg, tolerance, assumed)
        norm_days = cfg["standard_deadline_days"]
    elif category == "kursovaya":
        cfg = pricing["kursovaya"]
        base, volume_surcharge, extra_comments = _price_kursovaya(
            page_count, originality_percent, cfg, tolerance, assumed)
        norm_days = cfg["standard_deadline_days"]
    else:  # diplom / magistr / kandidat
        cfg = pricing[category]
        base, volume_surcharge, extra_comments = _price_fixed(
            category, page_count, originality_percent, cfg, tolerance, assumed)
        norm_days = cfg["standard_deadline_days"]

    comments.extend(extra_comments)
    subtotal = base + volume_surcharge

    # Правила 20-22: надбавка за срочность считается от суммы базовой цены и
    # доплаты за объём, ПОСЛЕ их расчёта — поэтому rush применяется к subtotal,
    # а не к base по отдельности.
    rush_surcharge = 0
    deadline_date = _parse_date(deadline)
    order_dt = _parse_date(order_date) or date.today()
    if deadline_date is not None:
        actual_days = (deadline_date - order_dt).days
        if actual_days < norm_days:
            rush_percent = pricing.get("rush_surcharge_percent", 30)
            rush_surcharge = round(subtotal * rush_percent / 100)
    else:
        assumed.append("срок сдачи не указан — надбавка за срочность не рассчитана")

    computed_price = subtotal + rush_surcharge

    if methodics and methodics.strip().lower() not in _EMPTY_TEXT_MARKERS:
        comments.append(
            "Есть методические указания — сверьте их требования (объём, оригинальность, "
            "структура, источники, приложения) с расчётом вручную; при более жёстких "
            "требованиях в методичке цена может потребовать ручной корректировки"
        )
    if wishes and wishes.strip().lower() not in _EMPTY_TEXT_MARKERS:
        comments.append(
            "В пожеланиях клиента могут быть дополнительные требования к сроку, объёму, "
            "оригинальности или структуре — проверьте, не влияют ли они на цену"
        )

    discount_amount = 0
    if discount_type == "decline_offer":
        percent = pricing.get("decline_discount_percent", 0)
        discount_amount = round(computed_price * percent / 100)
    elif discount_type in ("referral", "referral_credit"):
        discount_amount = pricing.get("referral_discount_flat", 0)

    price = max(computed_price - discount_amount, 0)

    return {
        "price": int(round(price)),
        "base_price": int(base),
        "volume_surcharge": int(volume_surcharge),
        "rush_surcharge": int(rush_surcharge),
        "discount_type": discount_type if discount_amount else "none",
        "discount_amount": int(discount_amount),
        "manual_reason": None,
        "work_type_matched": _CANONICAL_LABELS[category],
        "comments": comments,
        "assumed": assumed,
    }

"""Детерминированные проверки (линтер требований) — работают без LLM.

Дают воспроизводимые находки с точной строкой и страхуют LLM от пропусков.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Размытые слова/обороты (ISO 29148 5.2.7 «Requirements language criteria»)
WEAK_WORDS = [
    r"быстр\w*", r"удобн\w*", r"по возможности", r"при необходимости", r"и т\.\s?д\.?",
    r"и т\.\s?п\.?", r"достаточн\w*", r"своевременн\w*", r"оптимальн\w*", r"максимально",
    r"минимально", r"как правило", r"обычно", r"некотор\w+", r"различн\w+", r"и/или",
    r"соответствующ\w+", r"надёжн\w*|надежн\w*", r"эффективн\w*", r"гибк\w+", r"user[- ]friendly",
    r"интуитивн\w*", r"современн\w*", r"мгновенн\w*", r"в момент",
    r"незамедлительн\w*", r"исходный итог", r"тому подобн\w*", r"etc\.?",
]
PLACEHOLDERS = [r"\bTBD\b", r"\bTODO\b", r"заполня\w+ тестировщик\w*", r"не заполнен\w*",
                r"отметки не проставлены", r"Да / Нет", r"\?\?\?", r"\bxxx\b"]
MUTATING = r"(сохран|созда|измен|удал|обнов|замен|save|create|update|delete|set)"
HTTP_REASON = {200: "OK", 201: "Created", 202: "Accepted", 204: "No Content",
               400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
               409: "Conflict", 422: "Unprocessable", 429: "Too Many Requests",
               500: "Internal Server Error", 503: "Service Unavailable"}


@dataclass
class RuleHit:
    rule: str
    criterion: str
    severity: str
    line: int
    quote: str
    problem: str
    fix: str
    scope: str = "req"  # req | set


def _hit_lines(lines, pattern, flags=re.I):
    for i, ln in enumerate(lines, 1):
        for m in re.finditer(pattern, ln, flags):
            yield i, ln, m


def run_rules(lines: list[str]) -> list[RuleHit]:
    hits: list[RuleHit] = []
    text = "\n".join(lines)

    # 1. Размытые формулировки
    for w in WEAK_WORDS:
        for i, ln, m in _hit_lines(lines, rf"(?<!\w){w}(?!\w)"):
            if ln.lstrip().startswith("#") or ln.lstrip().startswith("|"):
                continue
            hits.append(RuleHit(
                "weak-word", "UNA", "minor", i, m.group(0),
                f"Размытое/неизмеримое слово «{m.group(0)}» допускает разные трактовки.",
                "Заменить на измеримое значение или явное определение термина."))

    # 2. Заглушки и незаполненные поля
    for p in PLACEHOLDERS:
        for i, ln, m in _hit_lines(lines, p):
            hits.append(RuleHit(
                "placeholder", "S-CMP", "major", i, ln.strip()[:160],
                f"Незаполненный элемент шаблона («{m.group(0)}»): документ не завершён.",
                "Заполнить раздел/чек-лист до передачи в разработку.", "set"))
            break
    for i, ln in enumerate(lines, 1):
        cells = [c.strip() for c in ln.strip().strip("|").split("|")] if ln.strip().startswith("|") else []
        if len(cells) >= 2 and cells[1] in ("—", "-", "–") and not set(ln) <= set("|:- "):
            hits.append(RuleHit(
                "empty-cell", "CMP", "major", i, ln.strip()[:160],
                f"Поле «{cells[0].strip('* ')}» не заполнено (прочерк).",
                "Указать значение или явно пометить «не применяется» с причиной."))
        if cells and all(c == "" for c in cells) and len(cells) >= 2:
            hits.append(RuleHit(
                "empty-row", "S-CMP", "major", i, ln.strip(),
                "Пустая строка таблицы (например, блок согласующих не заполнен).",
                "Заполнить ответственных/согласующих.", "set"))

    # 3. Смешение единиц измерения
    has_tenge = re.search(r"тенге|₸|KZT", text)
    has_tiyn = re.search(r"тиын\w*", text, re.I)
    if has_tenge and has_tiyn:
        for i, ln, m in _hit_lines(lines, r"тиын\w*"):
            hits.append(RuleHit(
                "mixed-units", "S-CNS", "major", i, ln.strip()[:200],
                "В документе одновременно используются тенге и тиыны; правило пересчёта и округления не задано.",
                "Зафиксировать единую единицу хранения/сравнения и правило конвертации (1 ₸ = 100 тиын).",
                "set"))
            break

    # 4. REST: изменяющая операция через GET
    for i, ln, m in _hit_lines(lines, r"REST type\W+\s*GET"):
        window = "\n".join(lines[max(0, i - 6): i + 6])
        if re.search(MUTATING, window, re.I):
            hits.append(RuleHit(
                "http-get-mutation", "COR", "critical", i, ln.strip(),
                "Метод изменяет данные (сохранение настройки), но объявлен как GET — нарушение семантики HTTP "
                "(RFC 9110: GET безопасен); параметры попадут в логи/кэши прокси.",
                "Использовать PUT/POST с JSON-телом; GET оставить только для чтения настроек."))
    # 5. Неверная пара «код — reason phrase»
    for i, ln, m in _hit_lines(lines, r"\b(\d{3})\b[.\s]*\w*\s*[—-]\s*([A-Za-z][A-Za-z ]+)"):
        code = int(m.group(1))
        reason = m.group(2).strip().lower()
        std = HTTP_REASON.get(code)
        if std and std.lower() not in reason and any(
            v.lower() in reason for k, v in HTTP_REASON.items() if k != code
        ):
            hits.append(RuleHit(
                "http-reason", "COR", "major", i, ln.strip(),
                f"Код {code} подписан как «{m.group(2).strip()}», стандартная фраза — «{std}».",
                "Согласовать код ответа и его смысл (200 OK / 201 Created)."))
    # 6. Коды ответа в примерах, отсутствующие в перечне статусов
    listed = set(int(c) for c in re.findall(r"^\*\*(\d{3})\.\*\*", text, re.M))
    if listed:
        for i, ln, m in _hit_lines(lines, r"^\*\*(\d{3})\*\*\s*$", 0):
            code = int(m.group(1))
            if code not in listed:
                hits.append(RuleHit(
                    "http-unlisted", "S-CNS", "major", i, ln.strip(),
                    f"Код {code} используется в примере, но отсутствует в перечне статусов метода.",
                    "Добавить код в перечень статусов или убрать пример.", "set"))
    # 7. Content-Type объявлен, тело не используется
    if re.search(r"Content-Type", text) and re.search(r"Тело не используется", text):
        for i, ln, m in _hit_lines(lines, r"Content-Type"):
            hits.append(RuleHit(
                "content-type-no-body", "COR", "minor", i, ln.strip(),
                "Указан Content-Type application/json, но тело запроса не используется.",
                "Убрать Content-Type либо перенести параметры в JSON-тело."))
            break
    # 8. Время без часового пояса
    for i, ln, m in _hit_lines(lines, r"\b\d{1,2}:\d{2}\b"):
        if not re.search(r"UTC|GMT|по [А-ЯA-Z]\w+|час\w* пояс|Алмат|Астан", ln):
            hits.append(RuleHit(
                "time-no-tz", "UNA", "minor", i, m.group(0),
                "Время указано без часового пояса.", "Указать часовой пояс (например, UTC+5)."))
    return hits

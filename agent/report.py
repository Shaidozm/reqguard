"""Формирование отчёта: Markdown (основной), HTML (для презентации), JSON (для CI/интеграций)."""
from __future__ import annotations

import html as H
import re

from .criteria import REQ_CRITERIA, SET_CRITERIA, SEV_ICON, SEV_RU, SEVERITIES, STATUS_ICON
from .grounding import fmt_lines
from .pipeline import RunResult

DEC_ICON = {"red": "🔴", "yellow": "🟡", "green": "🟢"}


def _c(s: str) -> str:
    """Безопасный текст для ячейки таблицы Markdown."""
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s.replace("|", "\\|")


def _q(s: str, n: int = 160) -> str:
    s = _c(s)
    return (s[: n - 1] + "…") if len(s) > n else s


def _loc(f) -> str:
    return fmt_lines(f.line_start, f.line_end) if f.line_start else "—"


def render_markdown(res: RunResult) -> str:
    d, reqs = res.decision, res.requirements
    active = [f for f in res.findings if f.status == "active"]
    req_f = [f for f in active if f.scope == "req"]
    set_f = [f for f in active if f.scope == "set"]
    out: list[str] = []
    w = out.append

    w(f"# Отчёт о проверке требований\n")
    w(f"**Документ:** «{res.doc.title}»  ")
    w(f"**Вердикт:** {DEC_ICON[d['code']]} **{d['title']}** · Индекс качества: **{d['quality_index']}/100** · "
      f"Требований: **{len(reqs)}** · Нарушений: **{len(active)}** "
      f"({', '.join(f'{SEV_ICON[s]} {SEV_RU[s]}: {d['counts'][s]}' for s in SEVERITIES)})"
      + (f" · Тест-зонд: ⛔ {d['tests_blocked']} из {d['tests_total']} тестов заблокировано"
         if d.get("tests_total") else "") + "\n")

    # 1. Паспорт
    w("## 1. Паспорт прогона\n")
    w("| Параметр | Значение |\n| :--- | :--- |")
    rows = [
        ("Название документа", res.doc.title),
        ("Файл / формат", f"`{res.doc.path.name}` / {res.doc.fmt}"),
        ("SHA-256 документа", f"`{res.doc.sha256[:16]}…`"),
        ("Дата и время прогона", f"{res.started} → {res.finished} ({res.duration_s} c)"),
        ("Модель", f"`{res.model}`"),
        ("Версия агента", res.agent_version),
        ("Режим", res.mode),
        ("Методика", "ISO/IEC/IEEE 29148:2018 п. 5.2.5 (10 критериев требования), п. 5.2.6 + IEEE 830-1998 п. 4.3 "
                     "(8 критериев набора); детерминированный линтер; независимый LLM-критик; "
                     "верификация каждой цитаты по тексту"),
    ]
    st = res.llm_stats
    if st:
        rows.append(("Обращений к LLM", f"{st.get('calls', 0)} (+{st.get('cached', 0)} из кэша), "
                                         f"токены: {st.get('prompt_tokens', 0)} вх. / {st.get('output_tokens', 0)} вых."))
    for k, v in rows:
        w(f"| {k} | {_c(v)} |")
    w("")

    # 2. Резюме
    s = res.summary or {}
    w("## 2. Резюме\n")
    if s.get("executive_summary"):
        w(s["executive_summary"] + "\n")
    w(f"> {DEC_ICON[d['code']]} **{d['title']}** — правило решения: {d['rule']}.\n")
    w("| Серьёзность | Кол-во | Смысл |\n| :--- | ---: | :--- |")
    meaning = {"critical": "блокирует разработку/тестирование", "major": "высокий риск дефекта или разночтения",
               "minor": "уточнение формулировки", "info": "к сведению"}
    for sv in SEVERITIES:
        w(f"| {SEV_ICON[sv]} {SEV_RU[sv]} | {d['counts'][sv]} | {meaning[sv]} |")
    w("")

    # 3. Нарезка
    w("## 3. Как агент нарезал требования\n")
    w("| ID в отчёте | ID в документе | Раздел | Место | Краткая формулировка | Цитата |")
    w("| :--- | :--- | :--- | :--- | :--- | :--- |")
    for r in reqs:
        loc = fmt_lines(r.line_start, r.line_end) if r.grounded else "⚠ не найдено"
        w(f"| **{r.rid}** | {_c(r.doc_ref)} | {_c(r.section)} | {loc} | {_c(r.summary)} | «{_q(r.quote, 120)}» |")
    w("")

    # 4. Матрица качества
    w("## 4. Матрица качества требований\n")
    codes = list(REQ_CRITERIA)
    w("| Требование | " + " | ".join(codes) + " | Балл |")
    w("| :--- | " + " | ".join(":---:" for _ in codes) + " | ---: |")
    for r in reqs:
        w(f"| {r.rid} ({_c(r.doc_ref)}) | " + " | ".join(STATUS_ICON.get(r.criteria.get(c, "na"), "—") for c in codes)
          + f" | {r.score} |")
    w("\nЛегенда: " + "; ".join(f"**{c}** — {n}" for c, (n, _, _) in REQ_CRITERIA.items())
      + ". ✅ соответствует, ⚠️ замечание, ❌ нарушение, — не применимо.\n")

    # 5. Проверка каждого требования
    w("## 5. Проверка каждого требования\n")
    for r in reqs:
        mine = [f for f in req_f if r.rid in f.rids]
        worst = next((sv for sv in SEVERITIES if any(f.severity == sv for f in mine)), None)
        badge = f"{SEV_ICON[worst]} {len(mine)} замеч." if worst else "✅ замечаний нет"
        w(f"### {r.rid} · {_c(r.doc_ref)} — {badge}\n")
        loc = fmt_lines(r.line_start, r.line_end) if r.grounded else "место не подтверждено"
        w(f"> «{_c(r.quote)}» — *{_c(r.section)}, {loc}*\n")
        fails = [f"{REQ_CRITERIA[c][0]} ({c}) {STATUS_ICON[v]}" for c, v in r.criteria.items()
                 if v in ("fail", "warn")]
        if fails:
            w("**Критерии с замечаниями:** " + ", ".join(fails) + "\n")
        if mine:
            w("| № | Критерий | Серьёзность | Место и цитата | Проблема | Как исправить |")
            w("| :--- | :--- | :--- | :--- | :--- | :--- |")
            for f in mine:
                cname = REQ_CRITERIA.get(f.criterion, SET_CRITERIA.get(f.criterion, (f.criterion,)))[0]
                prob = _c(f.problem) + (f" *Последствие:* {_c(f.impact)}" if f.impact else "")
                w(f"| {f.fid} | {cname} ({f.criterion}) | {SEV_ICON[f.severity]} {SEV_RU[f.severity]} | "
                  f"{_loc(f)}: «{_q(f.quote, 110)}» | {prob} | {_c(f.fix)} |")
            w("")
        if r.rewrite:
            w(f"**Предлагаемая формулировка:** {r.rewrite.strip()}\n")
        if r.test:
            w(f"**Проверочный сценарий:** {r.test.strip()}\n")

    # 6. Проверка набора
    w("## 6. Проверка набора требований\n")
    if res.set_criteria:
        w("| Критерий | Источник | Оценка | Комментарий |\n| :--- | :--- | :---: | :--- |")
        for sc in res.set_criteria:
            code = sc.get("code", "")
            name, src, _ = SET_CRITERIA.get(code, (code, "", ""))
            w(f"| {name} ({code}) | {src} | {STATUS_ICON.get((sc.get('status') or 'na').lower(), '—')} | "
              f"{_c(sc.get('summary'))} |")
        w("")
    for title, kind in (("6.1. Противоречия", "conflict"), ("6.2. Пробелы и пропущенные сценарии", "gap"),
                        ("6.3. Прочие замечания к набору", "other")):
        items = [f for f in set_f if (f.kind or "other") == kind]
        w(f"### {title}\n")
        if not items:
            w("Не выявлено.\n")
            continue
        w("| № | Серьёзность | Требования | Место и цитаты | Проблема | Решение |")
        w("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for f in items:
            quotes = " ↔ ".join(f"«{_q(q, 90)}»" for q in (f.quotes or [f.quote]) if q)
            w(f"| {f.fid} | {SEV_ICON[f.severity]} {SEV_RU[f.severity]} | {', '.join(f.rids) or '—'} | "
              f"{_loc(f)}: {quotes} | {_c(f.problem)} | {_c(f.fix)} |")
        w("")
    if res.coverage:
        w("### 6.4. Трассируемость: требования ↔ критерии приёмки\n")
        w("| Требование | Покрыто критериями приёмки | Комментарий |\n| :--- | :--- | :--- |")
        for c in res.coverage:
            cov = ", ".join(c.get("covered_by") or []) or "❌ не покрыто"
            w(f"| {c.get('rid', '')} | {cov} | {_c(c.get('note'))} |")
        uncovered = sum(1 for c in res.coverage if not c.get("covered_by"))
        w(f"\nНе покрыто критериями приёмки: **{uncovered} из {len(res.coverage)}**.\n")

    # 7. Тест-зонд
    if res.tests:
        blocked = [t for t in res.tests if t.get("status") == "blocked"]
        w("## 7. Тест-зонд: можно ли по документу написать тесты\n")
        w(f"Агент попытался написать **{len(res.tests)}** тест-кейсов, выводя ожидаемый результат только из текста "
          f"документа. **Заблокировано: {len(blocked)}** — для них результат по документу определить нельзя; "
          f"это прямое доказательство непроверяемости или противоречивости требований.\n")
        w("| № | Требования | Сценарий | Дано | Когда | Тогда (ожидаемый результат) | Статус |")
        w("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
        for t in res.tests:
            st = "✅ можно" if t.get("status") == "ok" else "⛔ заблокирован"
            w(f"| {t.get('id', '')} | {', '.join(t.get('rids') or []) or '—'} | {_c(t.get('title'))} | "
              f"{_c(t.get('given'))} | {_c(t.get('when'))} | {_c(t.get('then'))} | {st} |")
        if blocked:
            w("\n**Почему тесты заблокированы:**\n")
            w("| № | Блокер | Место и цитата |\n| :--- | :--- | :--- |")
            for t in blocked:
                ln = t.get("lines") or []
                loc = fmt_lines(ln[0], ln[1]) + ": " if ln else ""
                w(f"| {t.get('id', '')} | {_c(t.get('blocker'))} | {loc}«{_q(t.get('quote'), 110)}» |")
        w("")

    # 8. Уточняющие вопросы
    if res.questions:
        pr = {"high": "🔴 Высокий", "medium": "🟠 Средний", "low": "🟡 Низкий"}
        order = {"high": 0, "medium": 1, "low": 2}
        w("## 8. Уточняющие вопросы к аналитику и владельцу продукта\n")
        w("Без ответов эти места нельзя однозначно реализовать или проверить. Для ускорения согласования "
          "агент предлагает варианты ответа — заказчику достаточно выбрать.\n")
        w("| № | Приоритет | Вопрос | Что сломается без ответа | Требования | Варианты ответа |")
        w("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for q in sorted(res.questions, key=lambda x: order.get(str(x.get("priority")).lower(), 3)):
            opts = " / ".join(f"({chr(1072 + i)}) {_c(o)}" for i, o in enumerate(q.get("options") or []))
            w(f"| {q.get('id', '')} | {pr.get(str(q.get('priority')).lower(), _c(q.get('priority')))} | "
              f"{_c(q.get('question'))} | {_c(q.get('why'))} | {', '.join(q.get('rids') or []) or '—'} | {opts} |")
        w("")

    # 9. Сводка
    w("## 9. Сводка\n")
    w(f"* Требований выделено: **{len(reqs)}** (с подтверждённой цитатой: {sum(r.grounded for r in reqs)}).")
    w(f"* Нарушений всего: **{len(active)}** — по требованиям: {len(req_f)}, по набору: {len(set_f)}.")
    for sv in SEVERITIES:
        w(f"  * {SEV_ICON[sv]} {SEV_RU[sv]}: {d['counts'][sv]}")
    dropped = [f for f in res.findings if f.status != "active"]
    w(f"* Отсеяно критиком/верификацией цитат: {len(dropped)} (см. Приложение Б).")
    by_crit: dict[str, int] = {}
    for f in active:
        name = REQ_CRITERIA.get(f.criterion, SET_CRITERIA.get(f.criterion, (f.criterion,)))[0]
        by_crit[name] = by_crit.get(name, 0) + 1
    w("* Нарушения по критериям: " + ", ".join(f"{k} — {v}" for k, v in
                                              sorted(by_crit.items(), key=lambda x: -x[1])) + ".")
    if d.get("tests_total"):
        w(f"* Тест-зонд: заблокировано **{d['tests_blocked']} из {d['tests_total']}** тест-кейсов.")
    if res.questions:
        w(f"* Уточняющих вопросов к заказчику: **{len(res.questions)}**.")
    w(f"* Индекс качества документа: **{d['quality_index']}/100**.\n")
    crit = [f for f in active if f.severity == "critical"]
    w("**Критичные дефекты** (непроверяемые, противоречивые, неполные формулировки):\n")
    if crit:
        for f in crit:
            cname = REQ_CRITERIA.get(f.criterion, SET_CRITERIA.get(f.criterion, (f.criterion,)))[0]
            w(f"1. **{f.fid}** [{cname}] {', '.join(f.rids) or 'набор'}, {_loc(f)} — {_c(f.problem)}")
    else:
        w("Критичных дефектов не выявлено.")
    w("")

    # 10. Итог
    w("## 10. Итог\n")
    w(f"### {DEC_ICON[d['code']]} {d['title']}\n")
    if s.get("readiness_dev"):
        w(f"**Разработка:** {s['readiness_dev']}\n")
    if s.get("readiness_test"):
        w(f"**Тестирование:** {s['readiness_test']}\n")
    w("**Что исправить в первую очередь:**\n")
    pri = s.get("priorities") or []
    if pri:
        w("| # | Что исправить | Ссылки | Почему первым | Ответственный |\n| ---: | :--- | :--- | :--- | :--- |")
        for p in pri:
            w(f"| {p.get('order', '')} | {_c(p.get('title'))} | {', '.join(p.get('refs') or [])} | "
              f"{_c(p.get('why'))} | {_c(p.get('owner'))} |")
    else:
        for f in [f for f in active if f.severity in ("critical", "major")][:8]:
            w(f"1. **{f.fid}** — {_c(f.fix or f.problem)}")
    w("")
    if s.get("questions") and not res.questions:
        w("**Открытые вопросы к заказчику:**\n")
        for q in s["questions"]:
            w(f"- {q}")
        w("")

    # Приложения
    w("---\n## Приложение А. Критерии проверки\n")
    w("| Код | Критерий | Источник | Что проверяется |\n| :--- | :--- | :--- | :--- |")
    for code, (name, src, what) in {**REQ_CRITERIA, **SET_CRITERIA}.items():
        w(f"| {code} | {name} | {src} | {what} |")
    w("")
    w("## Приложение Б. Отсеянные находки (прозрачность)\n")
    if dropped:
        w("| № | Статус | Критерий | Проблема | Причина |\n| :--- | :--- | :--- | :--- | :--- |")
        for f in dropped:
            stt = "отклонено критиком" if f.status == "dropped" else "цитата не найдена в документе"
            w(f"| {f.fid} | {stt} | {f.criterion} | {_q(f.problem, 140)} | {_c(f.critic)} |")
    else:
        w("Нет.")
    w("")
    if res.notes:
        w("## Приложение В. Журнал прогона\n")
        for n in res.notes:
            w(f"- {n}")
        w("")
    w(f"*Отчёт сформирован автоматически агентом {res.agent_version}. "
      f"Источник каждого замечания: LLM, детерминированное правило или оба; все цитаты сверены с текстом документа.*")
    md = "\n".join(out) + "\n"
    # модель иногда пишет номер строки как «R-104» — превращаем несуществующие R-xx в «стр. N»
    valid = {r.rid for r in reqs}
    return re.sub(r"\bR-(\d+)\b",
                  lambda m: m.group(0) if m.group(0) in valid else f"стр. {int(m.group(1))}", md)


# --------------------------------------------------------------------- HTML
def _md_inline(s: str) -> str:
    s = H.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"(?<!\*)\*(?!\s)(.+?)\*", r"<i>\1</i>", s)
    s = re.sub(r"`(.+?)`", r"<code>\1</code>", s)
    return s.replace("\\|", "|")


def markdown_to_html(md: str, title: str) -> str:
    """Небольшой конвертер ровно под структуру нашего отчёта (без зависимостей)."""
    html_lines, i, lines = [], 0, md.split("\n")
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("|") and i + 1 < len(lines) and re.match(r"^\|\s*:?-", lines[i + 1]):
            head = [c.strip() for c in re.split(r"(?<!\\)\|", ln.strip())[1:-1]]
            i += 2
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                rows.append([c.strip() for c in re.split(r"(?<!\\)\|", lines[i].strip())[1:-1]])
                i += 1
            t = "<div class='tw'><table><thead><tr>" + "".join(f"<th>{_md_inline(h)}</th>" for h in head)
            t += "</tr></thead><tbody>" + "".join(
                "<tr>" + "".join(f"<td>{_md_inline(c)}</td>" for c in r) + "</tr>" for r in rows)
            html_lines.append(t + "</tbody></table></div>")
            continue
        m = re.match(r"^(#{1,3})\s+(.*)", ln)
        if m:
            lvl = len(m.group(1))
            txt = m.group(2)
            anchor = re.sub(r"\W+", "-", txt.lower()).strip("-")[:40]
            html_lines.append(f"<h{lvl} id='{anchor}'>{_md_inline(txt)}</h{lvl}>")
        elif ln.startswith("> "):
            html_lines.append(f"<blockquote>{_md_inline(ln[2:])}</blockquote>")
        elif re.match(r"^\s*(\*|-|\d+\.)\s+", ln):
            items = []
            while i < len(lines) and re.match(r"^\s*(\*|-|\d+\.)\s+", lines[i]):
                items.append(re.sub(r"^\s*(\*|-|\d+\.)\s+", "", lines[i]))
                i += 1
            html_lines.append("<ul>" + "".join(f"<li>{_md_inline(x)}</li>" for x in items) + "</ul>")
            continue
        elif ln.strip() == "---":
            html_lines.append("<hr>")
        elif ln.strip():
            html_lines.append(f"<p>{_md_inline(ln)}</p>")
        i += 1
    css = """
:root{--bg:#f7f8fa;--fg:#1d2330;--mut:#5b6578;--card:#fff;--line:#e3e7ee;--acc:#0a7d5a}
@media (prefers-color-scheme:dark){:root{--bg:#12151b;--fg:#e6e9ef;--mut:#9aa4b5;--card:#1a1f27;--line:#2a313c;--acc:#3ccf9a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1180px;margin:0 auto;padding:28px 16px 80px}
h1{font-size:30px;margin:.2em 0 .4em}h2{margin-top:2.2em;padding-bottom:.3em;border-bottom:2px solid var(--line)}
h3{margin-top:1.6em}blockquote{margin:.6em 0;padding:.6em 1em;background:var(--card);border-left:4px solid var(--acc);border-radius:6px}
.tw{overflow-x:auto;margin:.6em 0 1.2em;border:1px solid var(--line);border-radius:10px;background:var(--card)}
table{border-collapse:collapse;width:100%;font-size:13.5px}th,td{padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top;text-align:left}
th{position:sticky;top:0;background:var(--card);font-weight:600;color:var(--mut)}tr:last-child td{border-bottom:0}
code{background:var(--line);padding:1px 5px;border-radius:4px;font-size:12.5px}p{margin:.5em 0}hr{border:0;border-top:1px solid var(--line);margin:2em 0}
"""
    return (f"<!doctype html><html lang='ru'><head><meta charset='utf-8'><meta name='viewport' "
            f"content='width=device-width,initial-scale=1'><title>{H.escape(title)}</title><style>{css}</style>"
            f"</head><body><main>{''.join(html_lines)}</main></body></html>")

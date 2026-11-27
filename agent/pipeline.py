"""Оркестрация прогона агента.

  1. Чтение документа                    (loader)
  2. Детерминированный линтер            (rules)        — без LLM
  3. Нарезка на требования               (LLM → верификация цитат; fallback — парсер)
  4. Проверка каждого требования         (LLM, батчами, 10 критериев 29148/830)
  5. Проверка набора требований          (LLM: 8 критериев, конфликты, пробелы, покрытие)
  6. Слияние с линтером и дедупликация
  7. Независимый критик                  (LLM-as-judge: отсев ложных срабатываний)
  8. Верификация цитат                   (grounding: каждая находка → строка документа)
  9. Скоринг, решение о готовности, итог (детерминированно + LLM-резюме)
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path

from . import AGENT_NAME, __version__, prompts
from .criteria import REQ_CRITERIA, SET_CRITERIA, SEV_WEIGHT, SEVERITIES
from .grounding import Grounder
from .llm import LLMClient, LLMError
from .loader import Document
from .rules import run_rules


@dataclass
class Requirement:
    rid: str
    doc_ref: str
    section: str
    kind: str
    summary: str
    quote: str
    line_start: int = 0
    line_end: int = 0
    grounded: bool = False
    criteria: dict = field(default_factory=dict)
    rewrite: str = ""
    test: str = ""
    score: int = 100


@dataclass
class Finding:
    fid: str
    scope: str            # req | set
    rids: list
    criterion: str
    severity: str
    quote: str
    problem: str
    impact: str = ""
    fix: str = ""
    source: str = "LLM"
    kind: str = ""        # conflict | gap | other | (пусто для req)
    quotes: list = field(default_factory=list)
    line_start: int = 0
    line_end: int = 0
    grounded: bool = False
    critic: str = ""
    status: str = "active"  # active | dropped | unverified


@dataclass
class RunResult:
    doc: Document
    started: str
    finished: str
    duration_s: float
    model: str
    agent_version: str
    mode: str
    requirements: list
    findings: list
    set_criteria: list
    coverage: list
    summary: dict
    decision: dict
    llm_stats: dict
    notes: list
    tests: list = field(default_factory=list)
    questions: list = field(default_factory=list)


def agent_version() -> str:
    try:
        root = Path(__file__).resolve().parent.parent
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                             text=True, timeout=5, cwd=root).stdout.strip()
        # изменения в отчётах не делают версию агента «грязной»
        dirty = subprocess.run(["git", "status", "--porcelain", "--", ".", ":(exclude)reports"],
                               capture_output=True, text=True, timeout=5, cwd=root).stdout.strip()
        if sha:
            return f"{__version__} (commit {sha}{'-dirty' if dirty else ''})"
    except Exception:
        pass
    return f"{__version__} (git недоступен)"


def _norm_sev(s: str) -> str:
    s = (s or "").lower().strip()
    return s if s in SEVERITIES else "minor"


def _items(data, key: str) -> list:
    """Модель может вернуть {"key": [...]} или сразу [...] — принимаем оба варианта."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        val = data.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
    return []


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


# ----------------------------------------------------------------- fallback-нарезка
def fallback_segment(doc: Document) -> list[dict]:
    """Детерминированная нарезка Markdown (используется в --offline и при сбое LLM)."""
    skip = re.compile(r"Общие сведения|Ревью требований|Блок согласующих|Тестирование требований", re.I)
    out, part, h = [], "", ""
    table_idx = 0
    for ln in doc.lines:
        s = ln.strip()
        if s.startswith("#"):
            title = s.lstrip("#").strip()
            if s.startswith("## "):
                part = title.split(".")[0]
            h, table_idx = title, 0
            continue
        if not s or skip.search(h) or s.startswith("```") or s.startswith("---"):
            continue
        sect = f"{part} / {h}" if part else h
        m = re.match(r"^[*-]\s+\*\*([^*]+?)\.?\*\*\s*(.+)", s)
        if m:
            out.append({"doc_ref": m.group(1).strip(), "section": sect, "kind": "functional",
                        "summary": m.group(2)[:90], "quote": m.group(2)[:200]})
            continue
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if set(s) <= set("|:- ") or table_idx == 0:
                table_idx += 1 if not set(s) <= set("|:- ") else 0
                continue
            table_idx += 1
            body = " | ".join(c for c in cells if c)
            if body:
                out.append({"doc_ref": f"{h} / строка {table_idx - 1}", "section": sect, "kind": "other",
                            "summary": body[:90], "quote": body[:220]})
            continue
        m = re.match(r"^(\d+)\.\s+(.+)", s)
        if m:
            out.append({"doc_ref": f"{h} / п.{m.group(1)}", "section": sect, "kind": "other",
                        "summary": m.group(2)[:90], "quote": m.group(2)[:200]})
            continue
        if part and not s.startswith(">"):
            for k, sent in enumerate(re.split(r"(?<=[.!?])\s+(?=[А-ЯA-Z])", s), 1):
                if len(sent) > 12:
                    out.append({"doc_ref": f"{h} / п.{k}", "section": sect, "kind": "other",
                                "summary": sent[:90], "quote": sent[:200]})
    return out


# ----------------------------------------------------------------- агент
class RequirementsAgent:
    def __init__(self, llm: LLMClient | None, batch_size: int = 6, critic: bool = True,
                 verbose: bool = True):
        self.llm = llm
        self.batch_size = batch_size
        self.use_critic = critic
        self.verbose = verbose
        self.notes: list[str] = []

    def say(self, msg):
        if self.verbose:
            print(msg, flush=True)

    # ------------------------------------------------------------------ run
    def run(self, doc: Document) -> RunResult:
        tz = timezone(timedelta(hours=5))
        t0 = time.time()
        started = datetime.now(tz)
        g = Grounder(doc.lines)
        numbered = doc.numbered()

        self.say("[1/9] Детерминированный линтер…")
        hits = run_rules(doc.lines)
        self.say(f"      найдено сигналов: {len(hits)}")

        self.say("[2/9] Нарезка документа на требования…")
        raw = None
        if self.llm:
            try:
                data = self.llm.complete_json(prompts.SYSTEM, prompts.SEGMENT.replace("{doc}", numbered),
                                              tag="нарезка")
                raw = _items(data, "requirements")
            except LLMError as exc:
                self.notes.append(f"Нарезка LLM не удалась ({exc}); использован детерминированный парсер.")
        if not raw:
            raw = fallback_segment(doc)
        reqs: list[Requirement] = []
        for i, r in enumerate(raw, 1):
            q = (r.get("quote") or "").strip()
            m = g.locate(q)
            req = Requirement(f"R-{i:02d}", str(r.get("doc_ref", "—")), r.get("section", ""),
                              r.get("kind", "other"), r.get("summary", ""), q,
                              m.line_start, m.line_end, m.found)
            reqs.append(req)
        ungrounded = [r.rid for r in reqs if not r.grounded]
        if ungrounded:
            self.notes.append(f"Цитаты не найдены дословно для: {', '.join(ungrounded)} (проверьте нарезку).")
        self.say(f"      требований: {len(reqs)}")
        by_id = {r.rid: r for r in reqs}

        findings: list[Finding] = []
        set_criteria, coverage = [], []

        def add(**kw) -> Finding:
            f = Finding(fid="", **kw)
            findings.append(f)
            return f

        reqs_brief = json.dumps(
            [{"rid": r.rid, "doc_ref": r.doc_ref, "section": r.section, "kind": r.kind,
              "quote": r.quote, "lines": f"L{r.line_start:03d}-L{r.line_end:03d}" if r.grounded else "?"}
             for r in reqs], ensure_ascii=False, indent=0)

        if self.llm:
            self.say("[3/9] Проверка каждого требования (10 критериев)…")
            batches = list(_chunks(reqs, self.batch_size))
            for bi, batch in enumerate(batches, 1):
                payload = json.dumps([{"rid": r.rid, "doc_ref": r.doc_ref, "section": r.section,
                                       "quote": r.quote} for r in batch], ensure_ascii=False)
                try:
                    data = self.llm.complete_json(
                        prompts.SYSTEM,
                        prompts.EVAL_REQS.format(criteria=prompts.criteria_block(), reqs=payload, doc=numbered),
                        tag=f"требования {bi}/{len(batches)}")
                except LLMError as exc:
                    self.notes.append(f"Батч {bi} не проверен: {exc}")
                    continue
                for res in _items(data, "results"):
                    r = by_id.get(res.get("rid"))
                    if not r:
                        continue
                    crit = res.get("criteria") if isinstance(res.get("criteria"), dict) else {}
                    r.criteria = {k: (crit.get(k) or "na").lower() for k in REQ_CRITERIA}
                    r.rewrite = res.get("rewrite") or ""
                    r.test = res.get("test") or ""
                    for f in _items(res, "findings"):
                        add(scope="req", rids=[r.rid], criterion=f.get("criterion", "UNA"),
                            severity=_norm_sev(f.get("severity")), quote=f.get("quote", ""),
                            problem=f.get("problem", ""), impact=f.get("impact", ""), fix=f.get("fix", ""))

            self.say("[4/9] Проверка набора требований (8 критериев, конфликты, пробелы)…")
            try:
                data = self.llm.complete_json(
                    prompts.SYSTEM,
                    prompts.EVAL_SET.format(criteria=prompts.criteria_block(), reqs=reqs_brief, doc=numbered),
                    tag="набор требований")
                set_criteria = _items(data, "set_criteria")
                coverage = _items(data, "coverage")
                for c in _items(data, "conflicts"):
                    qs = [q for q in (c.get("quotes") or []) if q]
                    add(scope="set", rids=c.get("rids", []), criterion="S-CNS", kind="conflict",
                        severity=_norm_sev(c.get("severity")), quote=qs[0] if qs else "", quotes=qs,
                        problem=c.get("problem", ""), fix=c.get("fix", ""))
                for gp in _items(data, "gaps"):
                    add(scope="set", rids=[], criterion="S-CMP", kind="gap",
                        severity=_norm_sev(gp.get("severity")), quote=gp.get("quote", ""),
                        problem=f"{gp.get('topic', '')}: {gp.get('problem', '')}".strip(": "),
                        fix=gp.get("fix", ""))
                for o in _items(data, "other"):
                    add(scope="set", rids=[], criterion=o.get("criterion", "S-MOD"), kind="other",
                        severity=_norm_sev(o.get("severity")), quote=o.get("quote", ""),
                        problem=o.get("problem", ""), fix=o.get("fix", ""))
            except LLMError as exc:
                self.notes.append(f"Проверка набора не выполнена: {exc}")
        else:
            self.say("[3-4/9] Режим --offline: LLM-проверки пропущены.")

        self.say("[5/9] Верификация цитат и слияние с линтером…")
        for f in findings:
            f.rids = [x for x in (f.rids or []) if x in by_id]  # модель иногда путает R-xx с номерами строк
            qs = f.quotes or [f.quote]
            ms = [g.locate(q) for q in qs if q]
            ok = [m for m in ms if m.found]
            if ok:
                f.grounded = True
                f.line_start = min(m.line_start for m in ok)
                f.line_end = max(m.line_end for m in ok)
                f.quotes = [q for q, m in zip([q for q in qs if q], ms) if m.found]
                f.quote = f.quotes[0]
            elif f.scope == "req" and f.rids and by_id.get(f.rids[0]) and by_id[f.rids[0]].grounded:
                # цитата не подтверждена → привязываем к самому требованию, но помечаем
                r = by_id[f.rids[0]]
                f.line_start, f.line_end, f.quote = r.line_start, r.line_end, r.quote
                f.grounded = True
                f.source = "LLM (место уточнено по требованию)"
            else:
                f.status = "unverified"
            if f.scope == "set" and not f.rids and f.grounded:
                f.rids = [r.rid for r in reqs if r.grounded and
                          r.line_start <= f.line_end and f.line_start <= r.line_end]

        for h in hits:
            owner = next((r for r in reqs if r.grounded and r.line_start <= h.line <= r.line_end), None)
            dup = next((f for f in findings if f.status == "active" and f.line_start <= h.line <= f.line_end
                        and (f.criterion == h.criterion or
                             f.criterion[-3:] == h.criterion[-3:])), None)
            if dup:
                dup.source = "LLM + правило"
                continue
            if h.rule == "weak-word" and not owner:
                continue
            scope = "req" if owner and h.scope == "req" else "set"
            add(scope=scope, rids=[owner.rid] if owner else [], criterion=h.criterion,
                severity=h.severity, quote=h.quote, problem=h.problem, fix=h.fix,
                source=f"правило:{h.rule}", line_start=h.line, line_end=h.line, grounded=True,
                kind="" if scope == "req" else "other")

        if self.llm and self.use_critic:
            self.say("[6/9] Независимый критик (отсев ложных срабатываний)…")
            self._number(findings)
            active = [f for f in findings if f.status == "active"]
            for bi, batch in enumerate(_chunks(active, 20), 1):
                payload = json.dumps([{"id": f.fid, "scope": f.scope, "rids": f.rids,
                                       "criterion": f.criterion, "severity": f.severity,
                                       "quote": f.quote, "problem": f.problem} for f in batch],
                                     ensure_ascii=False)
                try:
                    data = self.llm.complete_json(
                        prompts.SYSTEM, prompts.CRITIC.format(findings=payload, doc=numbered),
                        tag=f"критик {bi}")
                except LLMError as exc:
                    self.notes.append(f"Критик (пакет {bi}) не выполнен: {exc}")
                    continue
                fmap = {f.fid: f for f in batch}
                for rv in _items(data, "reviews"):
                    f = fmap.get(rv.get("id"))
                    if not f:
                        continue
                    verdict = (rv.get("verdict") or "keep").lower()
                    f.critic = rv.get("reason", "")
                    if verdict == "drop":
                        f.status = "dropped"
                        if rv.get("duplicate_of"):
                            f.critic = f"Дубликат {rv['duplicate_of']}. {f.critic}"
                    elif verdict == "adjust":
                        f.severity = _norm_sev(rv.get("severity") or f.severity)
        else:
            self.say("[6/9] Критик пропущен.")

        # стабильная сортировка и окончательная нумерация
        order = {s: i for i, s in enumerate(SEVERITIES)}
        findings.sort(key=lambda f: (f.status != "active", f.scope != "req" and f.kind != "conflict",
                                     order[f.severity], f.line_start))
        self._number(findings)

        self.say("[7/9] Скоринг и решение о готовности…")
        active = [f for f in findings if f.status == "active"]
        for r in reqs:
            mine = [f for f in active if r.rid in f.rids]
            if not r.criteria:
                r.criteria = {k: "na" for k in REQ_CRITERIA}
            for f in mine:  # матрица согласована с подтверждёнными находками
                if f.criterion in r.criteria:
                    want = "fail" if f.severity in ("critical", "major") else "warn"
                    if r.criteria[f.criterion] != "fail":
                        r.criteria[f.criterion] = want
            vals = list(r.criteria.values())
            r.score = max(0, 100 - 8 * vals.count("fail") - 3 * vals.count("warn")
                          - sum(SEV_WEIGHT[f.severity] for f in mine))
        counts = {s: sum(1 for f in active if f.severity == s) for s in SEVERITIES}
        penalty = sum(SEV_WEIGHT[f.severity] for f in active)
        quality = max(0, round(100 - penalty * 100 / (penalty + 60 + 4 * len(reqs)))) if reqs else 0
        if counts["critical"]:
            decision = {"code": "red", "title": "НЕ ГОТОВ к разработке и тестированию",
                        "rule": f"есть критичные дефекты ({counts['critical']})"}
        elif counts["major"]:
            decision = {"code": "yellow", "title": "ГОТОВ С УСЛОВИЯМИ",
                        "rule": f"нет критичных, но есть существенные дефекты ({counts['major']})"}
        else:
            decision = {"code": "green", "title": "ГОТОВ", "rule": "критичных и существенных дефектов нет"}
        decision.update(quality_index=quality, counts=counts)

        tests, questions = [], []
        if self.llm:
            self.say("[8/9] Тест-зонд и уточняющие вопросы…")
            defects = json.dumps([{"id": f.fid, "rids": f.rids, "severity": f.severity, "problem": f.problem}
                                  for f in active if f.severity in ("critical", "major")][:40], ensure_ascii=False)
            try:
                data = self.llm.complete_json(
                    prompts.SYSTEM, prompts.PROBE.format(reqs=reqs_brief, defects=defects, doc=numbered),
                    tag="тест-зонд")
                tests = _items(data, "tests")
                questions = _items(data, "questions")
                for t in tests:
                    t["rids"] = [x for x in (t.get("rids") or []) if x in by_id]
                    t["status"] = "blocked" if str(t.get("status", "")).lower() == "blocked" else "ok"
                    m = g.locate(t.get("quote", "")) if t.get("quote") else None
                    t["lines"] = [m.line_start, m.line_end] if m and m.found else []
                for q in questions:
                    q["rids"] = [x for x in (q.get("rids") or []) if x in by_id]
            except LLMError as exc:
                self.notes.append(f"Тест-зонд не выполнен: {exc}")
        blocked = sum(1 for t in tests if t["status"] == "blocked")
        decision.update(tests_total=len(tests), tests_blocked=blocked)
        if blocked and decision["code"] == "green":
            decision.update(code="yellow", title="ГОТОВ С УСЛОВИЯМИ",
                            rule=f"заблокировано тест-кейсов: {blocked} из {len(tests)}")
        elif blocked:
            decision["rule"] += f"; тест-зонд: заблокировано {blocked} из {len(tests)} тест-кейсов"

        summary = {}
        if self.llm:
            self.say("[9/9] Итоговое резюме…")
            digest = json.dumps({
                "requirements": len(reqs), "counts": counts, "quality_index": quality,
                "findings": [{"id": f.fid, "rids": f.rids, "criterion": f.criterion, "severity": f.severity,
                              "kind": f.kind, "problem": f.problem, "fix": f.fix}
                             for f in active if f.severity in ("critical", "major")][:60],
            }, ensure_ascii=False)
            try:
                summary = self.llm.complete_json(
                    prompts.SYSTEM, prompts.SUMMARY.format(
                        digest=digest, decision=json.dumps(decision, ensure_ascii=False),
                        probe=json.dumps([{"id": t.get("id"), "status": t["status"], "title": t.get("title"),
                                           "blocker": t.get("blocker", "")} for t in tests], ensure_ascii=False)),
                    tag="резюме")
                if isinstance(summary, list):
                    summary = next((x for x in summary if isinstance(x, dict)), {})
            except LLMError as exc:
                self.notes.append(f"Резюме не сформировано: {exc}")

        finished = datetime.now(tz)
        return RunResult(
            doc=doc, started=started.strftime("%Y-%m-%d %H:%M:%S (UTC+5)"),
            finished=finished.strftime("%Y-%m-%d %H:%M:%S (UTC+5)"),
            duration_s=round(time.time() - t0, 1),
            model=self.llm.label if self.llm else "— (offline: только правила)",
            agent_version=f"{AGENT_NAME} {agent_version()}",
            mode="LLM + правила + критик + тест-зонд" if self.llm and self.use_critic else (
                "LLM + правила" if self.llm else "offline (правила)"),
            requirements=reqs, findings=findings, set_criteria=set_criteria, coverage=coverage,
            summary=summary, decision=decision, tests=tests, questions=questions,
            llm_stats=asdict(self.llm.stats) if self.llm else {}, notes=self.notes)

    @staticmethod
    def _number(findings):
        for i, f in enumerate(findings, 1):
            f.fid = f"F-{i:03d}"


def to_json(res: RunResult) -> dict:
    d = {
        "passport": {"document": res.doc.title, "file": res.doc.path.name, "format": res.doc.fmt,
                     "sha256": res.doc.sha256, "started": res.started, "finished": res.finished,
                     "duration_s": res.duration_s, "model": res.model, "agent_version": res.agent_version,
                     "mode": res.mode},
        "decision": res.decision, "summary": res.summary,
        "requirements": [asdict(r) for r in res.requirements],
        "findings": [asdict(f) for f in res.findings],
        "set_criteria": res.set_criteria, "coverage": res.coverage,
        "test_probe": res.tests, "questions": res.questions,
        "llm_stats": {k: v for k, v in res.llm_stats.items() if k != "log"}, "notes": res.notes,
    }
    return d

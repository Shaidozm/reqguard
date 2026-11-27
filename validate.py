#!/usr/bin/env python3
"""ReqGuard — запуск проверки документа требований одной командой.

    python validate.py docs/requirements.md reports/report.md

Рядом с отчётом .md создаются .html (для просмотра/презентации) и .json (для CI/интеграций).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from agent import AGENT_NAME, __version__  # noqa: E402
from agent.llm import LLMClient, LLMError, load_env  # noqa: E402
from agent.loader import LoadError, load_document  # noqa: E402
from agent.pipeline import RequirementsAgent, to_json  # noqa: E402
from agent.report import markdown_to_html, render_markdown  # noqa: E402


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(
        prog="validate.py",
        description=f"{AGENT_NAME} {__version__}: статическая проверка требований (ISO/IEC/IEEE 29148, IEEE 830)")
    ap.add_argument("input", help="путь к документу требований (.md, .txt, .pdf, .docx, .html)")
    ap.add_argument("output", help="путь к файлу отчёта (.md); рядом будут .html и .json")
    ap.add_argument("--provider", choices=["gemini", "openai", "anthropic", "ollama"],
                    help="провайдер LLM (по умолчанию — по найденному ключу, иначе gemini)")
    ap.add_argument("--model", help="модель (по умолчанию из .env или gemini-2.5-flash)")
    ap.add_argument("--batch-size", type=int, default=6, help="требований на один запрос к LLM")
    ap.add_argument("--rpm", type=float, help="ограничение запросов в минуту (бесплатный Gemini: 8)")
    ap.add_argument("--no-critic", action="store_true", help="отключить этап независимого критика")
    ap.add_argument("--no-cache", action="store_true", help="не использовать кэш ответов LLM")
    ap.add_argument("--offline", action="store_true", help="без LLM: только нарезка и правила (демо/CI)")
    ap.add_argument("--formats", default="md,html,json", help="форматы отчёта через запятую")
    ap.add_argument("--fail-on", choices=["critical", "major", "never"], default="never",
                    help="код выхода 2, если найдены дефекты такого уровня (quality gate в CI)")
    ap.add_argument("--env", default=str(ROOT / ".env"), help="путь к .env")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args(argv)

    load_env(a.env)
    load_env(Path.cwd() / ".env")
    verbose = not a.quiet
    try:
        doc = load_document(a.input)
    except LoadError as exc:
        print(f"Ошибка чтения: {exc}", file=sys.stderr)
        return 1
    if verbose:
        print(f"{AGENT_NAME} {__version__} · документ: «{doc.title}» ({doc.fmt}, {len(doc.lines)} строк)")

    llm = None
    if not a.offline:
        try:
            llm = LLMClient(a.provider, a.model, rpm=a.rpm,
                            cache_dir=None if a.no_cache else ROOT / ".cache", verbose=verbose)
            if verbose:
                print(f"Модель: {llm.label}")
        except LLMError as exc:
            print(f"Ошибка конфигурации LLM: {exc}", file=sys.stderr)
            return 1

    agent = RequirementsAgent(llm, batch_size=a.batch_size, critic=not a.no_critic, verbose=verbose)
    res = agent.run(doc)

    out = Path(a.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    fmts = {f.strip().lower() for f in a.formats.split(",")}
    md = render_markdown(res)
    written = []
    if "md" in fmts:
        out.write_text(md, encoding="utf-8")
        written.append(out)
    if "html" in fmts:
        p = out.with_suffix(".html")
        p.write_text(markdown_to_html(md, f"Отчёт: {doc.title}"), encoding="utf-8")
        written.append(p)
    if "json" in fmts:
        p = out.with_suffix(".json")
        p.write_text(json.dumps(to_json(res), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        written.append(p)

    d = res.decision
    print(f"\nГотово за {res.duration_s} c. Вердикт: {d['title']} · индекс качества {d['quality_index']}/100 · "
          f"требований {len(res.requirements)} · критичных {d['counts']['critical']}, "
          f"существенных {d['counts']['major']}")
    for p in written:
        print(f"  → {p}")
    if a.fail_on == "critical" and d["counts"]["critical"]:
        return 2
    if a.fail_on == "major" and (d["counts"]["critical"] or d["counts"]["major"]):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

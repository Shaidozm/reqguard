import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.grounding import Grounder  # noqa: E402
from agent.llm import extract_json  # noqa: E402
from agent.loader import load_document  # noqa: E402
from agent.pipeline import RequirementsAgent, fallback_segment  # noqa: E402
from agent.report import markdown_to_html, render_markdown  # noqa: E402
from agent.rules import run_rules  # noqa: E402

DOC = ROOT / "docs" / "requirements.md"


class GroundingTest(unittest.TestCase):
    def setUp(self):
        self.doc = load_document(DOC)
        self.g = Grounder(self.doc.lines)

    def test_exact_quote_with_markdown(self):
        m = self.g.locate("Ф-1. Держатель активной карты KZT задаёт целый порог")
        self.assertTrue(m.found)
        self.assertIn("Ф-1", self.doc.lines[m.line_start - 1])

    def test_fuzzy_and_yo(self):
        m = self.g.locate("Повторная доставка одного события процессинга сохраняет исходный итог")
        self.assertTrue(m.found)

    def test_hallucination_rejected(self):
        self.assertFalse(self.g.locate("Система должна поддерживать криптовалюту биткоин").found)


class RulesTest(unittest.TestCase):
    def test_detects_get_mutation_and_units(self):
        hits = run_rules(load_document(DOC).lines)
        rules = {h.rule for h in hits}
        self.assertIn("http-get-mutation", rules)
        self.assertIn("mixed-units", rules)
        self.assertIn("placeholder", rules)


class JsonTest(unittest.TestCase):
    def test_extract_json_fenced_and_trailing_comma(self):
        self.assertEqual(extract_json('```json\n{"a": [1, 2,],}\n```'), {"a": [1, 2]})


class OfflinePipelineTest(unittest.TestCase):
    def test_offline_run_produces_report(self):
        doc = load_document(DOC)
        self.assertGreater(len(fallback_segment(doc)), 15)
        res = RequirementsAgent(None, verbose=False).run(doc)
        md = render_markdown(res)
        for section in ("Паспорт прогона", "Как агент нарезал", "Проверка каждого требования",
                        "Проверка набора", "Сводка", "Итог"):
            self.assertIn(section, md)
        self.assertIn("<table>", markdown_to_html(md, "t"))


if __name__ == "__main__":
    unittest.main()

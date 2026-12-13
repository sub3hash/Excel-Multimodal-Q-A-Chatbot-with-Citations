"""Tests for SQL safety, citation verification and the full Q&A flow."""

from __future__ import annotations

import unittest

from helpers import ingest_sample, memory_container

from excelrag.adapters.memory import ScriptedLLM
from excelrag.domain.models import AnswerStatus, Citation, Claim, Evidence, EvidenceKind
from excelrag.qa.sql_guard import SqlGuard, UnsafeSQLError
from excelrag.qa.verifier import CitationVerifier

T = "`p.excelrag_t_demo.s_1`"


class SqlGuardTests(unittest.TestCase):
    """SqlGuard rules."""

    def setUp(self) -> None:
        """One guard for all cases."""
        self.g = SqlGuard(max_rows=50)

    def ok(self, sql: str) -> str:
        """Validate against the allow-list."""
        return self.g.validate(sql, {T}, "excelrag_")

    def test_select_gets_limit(self) -> None:
        """A plain SELECT is wrapped with a LIMIT."""
        self.assertIn("LIMIT 50", self.ok(f"SELECT region, SUM(units) FROM {T} GROUP BY region"))

    def test_extract_from_is_fine(self) -> None:
        """EXTRACT(... FROM col) is not mistaken for a table."""
        self.ok(f"SELECT EXTRACT(MONTH FROM d) m FROM {T}")

    def test_cte_is_fine(self) -> None:
        """CTE names are allowed as table references."""
        self.ok(f"WITH x AS (SELECT * FROM {T}) SELECT * FROM x")

    def test_blocks_writes_and_tricks(self) -> None:
        """Writes, multiple statements, comments and other tenants are rejected."""
        bad = [f"DELETE FROM {T}", f"SELECT 1; DROP TABLE {T}", f"SELECT * FROM {T} -- x",
               "SELECT * FROM `p.excelrag_t_other.s_1`", "SELECT * FROM `p.excelrag_core.chunks`",
               f"SELECT * FROM {T} JOIN `p.excelrag_t_other.s_2` USING(id)",
               "SELECT * FROM `p.excelrag_t_demo.INFORMATION_SCHEMA.TABLES`"]
        for sql in bad:
            with self.subTest(sql=sql), self.assertRaises(UnsafeSQLError):
                self.ok(sql)

    def test_keywords_inside_strings_are_ignored(self) -> None:
        """A forbidden word inside a string literal is fine."""
        self.ok(f"SELECT * FROM {T} WHERE notes = 'delete later'")


class VerifierTests(unittest.TestCase):
    """CitationVerifier rules."""

    def setUp(self) -> None:
        """One evidence item."""
        self.ev = [Evidence("T1", EvidenceKind.TABLE, Citation("f.xlsx", "Sales", "E3"), "x",
                            values=["57825.75", "0.125"])]

    def test_exact_rounded_and_percent(self) -> None:
        """Exact, display-rounded and percent forms pass."""
        claims = [Claim("Total revenue was 57,825.75.", ["T1"]), Claim("About 57,826 dollars.", ["T1"]),
                  Claim("Share was 12.5%.", ["T1"])]
        self.assertTrue(CitationVerifier().verify("q", claims, self.ev).ok)

    def test_invented_number_and_fake_id_fail(self) -> None:
        """A number not in evidence, a missing citation and an unknown id all fail."""
        claims = [Claim("Total revenue was 60,000.", ["T1"]), Claim("No source.", []), Claim("x", ["T9"])]
        self.assertEqual(len(CitationVerifier().verify("q", claims, self.ev).failed), 3)


class QAFlowTests(unittest.TestCase):
    """Planner -> SQL -> composer -> verifier with a scripted model."""

    def setUp(self) -> None:
        """Ingest the sample into a fresh container."""
        self.c = memory_container()
        ingest_sample(self.c)
        sales = next(e for e in self.c.tables.list_catalog("demo") if e.sheet == "Sales")
        self.table = self.c.tables.qualified_name("demo", sales.table_name)

    def ask(self, responses: list[dict]):  # noqa: ANN201
        """Run one question with queued model responses."""
        self.c.__dict__["llm"] = ScriptedLLM(responses)
        self.c.__dict__.pop("qa", None)
        return self.c.qa.ask("demo", "Which West order had the highest revenue?")

    def plan(self) -> dict:
        """A plan with one row-lookup SQL query."""
        return {"answerable": True, "use": ["sql"], "text_query": "", "image_query": "",
                "sql_queries": [{"purpose": "top west order",
                                 "sql": f"SELECT product, revenue_usd, _row FROM {self.table} "
                                        "WHERE region='West' ORDER BY revenue_usd DESC LIMIT 1"}]}

    def test_answer_cites_exact_row(self) -> None:
        """A correct answer is verified and cites the exact Excel row."""
        ans = self.ask([self.plan(), {"status": "answered", "answer": "",
                                      "claims": [{"text": "Trail Runner X brought in 24000.", "evidence_ids": ["T1.1"]}]}])
        self.assertEqual(ans.status, AnswerStatus.ANSWERED)
        self.assertEqual(ans.citations["T1.1"].label(), "retail_demo.xlsx › Sales › B6:E6")

    def test_hallucinated_number_is_removed(self) -> None:
        """If the model invents a number twice, the claim is dropped and status is not_found."""
        bad = {"status": "answered", "answer": "", "claims": [{"text": "It made 99999.", "evidence_ids": ["T1.1"]}]}
        ans = self.ask([self.plan(), bad, bad])
        self.assertEqual(ans.status, AnswerStatus.NOT_FOUND)
        self.assertTrue(ans.verification_notes)

    def test_unanswerable(self) -> None:
        """No evidence means not_found without calling the composer."""
        ans = self.ask([{"answerable": False, "use": [], "sql_queries": [], "text_query": "", "image_query": ""}])
        self.assertEqual(ans.status, AnswerStatus.NOT_FOUND)


if __name__ == "__main__":
    unittest.main()

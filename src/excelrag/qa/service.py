"""Facade for Q&A: plan -> run tools in parallel -> compose -> verify (one retry) -> cited Answer."""

from __future__ import annotations

import hashlib
import time
from concurrent.futures import ThreadPoolExecutor

from excelrag.common.logging import get_logger, log_event
from excelrag.domain.models import Answer, AnswerStatus, CatalogEntry, Claim, Evidence
from excelrag.domain.ports import Cache, TableRepository
from excelrag.qa.composer import Composer
from excelrag.qa.planner import Planner
from excelrag.qa.tools import RetrievalTool, ToolContext
from excelrag.qa.verifier import CitationVerifier

log = get_logger(__name__)

NOT_FOUND_TEXT = "I couldn't find this in the uploaded Excel data."


class QAService:
    """Single entry point used by the API and the ADK agent."""

    def __init__(self, tables: TableRepository, planner: Planner, tools: list[RetrievalTool],
                 composer: Composer, verifier: CitationVerifier, cache: Cache,
                 catalog_cache: Cache, max_workers: int = 4) -> None:
        """Wire collaborators."""
        self._tables = tables
        self._planner = planner
        self._tools = tools
        self._composer = composer
        self._verifier = verifier
        self._cache = cache
        self._catalog_cache = catalog_cache
        self._pool = ThreadPoolExecutor(max_workers=max_workers)

    def _catalog(self, tenant_id: str) -> list[CatalogEntry]:
        """Tenant catalog, cached briefly."""
        cached = self._catalog_cache.get(tenant_id)
        if cached is None:
            cached = self._tables.list_catalog(tenant_id)
            self._catalog_cache.set(tenant_id, cached)
        return cached

    @staticmethod
    def _cache_key(tenant_id: str, question: str, catalog: list[CatalogEntry]) -> str:
        """Key changes when the question or the tenant's data changes."""
        version = ",".join(sorted({f"{e.doc_id}:{e.doc_version}" for e in catalog}))
        raw = f"{tenant_id}|{' '.join(question.lower().split())}|{version}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def ask(self, tenant_id: str, question: str) -> Answer:
        """Answer a question with verified citations."""
        start = time.perf_counter()
        question = question.strip()[:2000]
        catalog = self._catalog(tenant_id)
        key = self._cache_key(tenant_id, question, catalog)
        if (hit := self._cache.get(key)) is not None:
            return hit

        plan = self._planner.plan(tenant_id, question, catalog)
        evidence: list[Evidence] = []
        if plan.answerable:
            ctx = ToolContext(tenant_id=tenant_id, question=question, plan=plan, catalog=catalog)
            for found in self._pool.map(lambda t: t.run(ctx), [t for t in self._tools if t.applies(ctx)]):
                evidence.extend(found)

        answer = self._answer(question, evidence)
        answer.latency_ms = int((time.perf_counter() - start) * 1000)
        log_event(log, "qa_done", status=answer.status.value, evidence=len(evidence),
                  claims=len(answer.claims), latency_ms=answer.latency_ms, tools=plan.use)
        if answer.status != AnswerStatus.UNVERIFIED:
            self._cache.set(key, answer)
        return answer

    def _answer(self, question: str, evidence: list[Evidence]) -> Answer:
        """Compose and verify, retrying once with the verifier's feedback."""
        if not evidence:
            return Answer(question, AnswerStatus.NOT_FOUND, NOT_FOUND_TEXT, [], {})
        by_id = {e.evidence_id: e for e in evidence}
        feedback, check = "", None
        for _ in range(2):
            draft = self._composer.compose(question, evidence, feedback)
            if draft.status == "not_found" or not draft.claims:
                return Answer(question, AnswerStatus.NOT_FOUND, draft.answer or NOT_FOUND_TEXT, [], {})
            check = self._verifier.verify(question, draft.claims, evidence)
            if check.ok:   # the reply is rebuilt from verified claims, so no unchecked text slips through
                text = " ".join(c.text for c in check.passed)
                return self._build(question, AnswerStatus.ANSWERED, text, check.passed, by_id, [])
            feedback = check.feedback()
        assert check is not None
        notes = [f"Removed unverified claim: {c.text} ({why})" for c, why in check.failed]
        if not check.passed:
            return Answer(question, AnswerStatus.NOT_FOUND, NOT_FOUND_TEXT, [], {}, notes)
        text = " ".join(c.text for c in check.passed)   # only verified sentences survive
        return self._build(question, AnswerStatus.UNVERIFIED, text, check.passed, by_id, notes)

    @staticmethod
    def _build(question: str, status: AnswerStatus, text: str, claims: list[Claim],
               by_id: dict[str, Evidence], notes: list[str]) -> Answer:
        """Attach citations for exactly the evidence the claims use."""
        cited = {i: by_id[i].citation for c in claims for i in c.evidence_ids}
        return Answer(question, status, text, claims, cited, notes)

"""Composer: writes the answer as claims, each tied to evidence ids (structured JSON output)."""

from __future__ import annotations

from dataclasses import dataclass

from excelrag.domain.models import Claim, Evidence, EvidenceKind
from excelrag.domain.ports import LLM, BlobStore
from excelrag.qa import prompts


@dataclass
class Draft:
    """Unverified answer from the model."""

    status: str
    answer: str
    claims: list[Claim]


class Composer:
    """Builds the grounded answer; sends the top images themselves for visual questions."""

    def __init__(self, llm: LLM, blobs: BlobStore | None, max_images: int = 2) -> None:
        """Set the model and (optionally) the blob store to fetch images."""
        self._llm = llm
        self._blobs = blobs
        self._max_images = max_images

    def compose(self, question: str, evidence: list[Evidence], feedback: str = "") -> Draft:
        """Ask the model for a cited answer."""
        listing = "\n".join(f"[{e.evidence_id}] ({e.kind.value}; {e.citation.label()}) {e.content[:3000]}"
                            for e in evidence)
        prompt = f"EVIDENCE:\n{listing or '(none)'}\n\nQUESTION: {question}"
        if feedback:
            prompt += f"\n\nYour previous answer failed verification:\n{feedback}\nFix it, citing only valid evidence."
        out = self._llm.generate_json(prompts.COMPOSER_SYSTEM, prompt, prompts.COMPOSER_SCHEMA,
                                      images=self._images(evidence))
        claims = [Claim(text=str(c.get("text", "")), evidence_ids=[str(i) for i in c.get("evidence_ids", [])])
                  for c in out.get("claims", [])]
        return Draft(status=str(out.get("status", "not_found")), answer=str(out.get("answer", "")), claims=claims)

    def _images(self, evidence: list[Evidence]) -> list[tuple[bytes, str]]:
        """Fetch the top image evidence so the model can look at the pixels, not only the caption."""
        if not self._blobs:
            return []
        out = []
        for e in [e for e in evidence if e.kind == EvidenceKind.IMAGE and e.citation.asset_uri][: self._max_images]:
            try:
                ext = e.citation.asset_uri.rsplit(".", 1)[-1].lower()
                out.append((self._blobs.read(e.citation.asset_uri), f"image/{'jpeg' if ext == 'jpg' else ext}"))
            except Exception:  # noqa: BLE001 - captions are still available
                continue
        return out

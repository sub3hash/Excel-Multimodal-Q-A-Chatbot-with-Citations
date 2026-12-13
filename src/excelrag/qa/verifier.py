"""Verifier: rejects any claim whose citations don't exist or whose numbers aren't in the cited evidence."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from excelrag.domain.models import Claim, Evidence

_CELL_REF = re.compile(r"\b[A-Z]{1,3}\d+(?::[A-Z]{1,3}\d+)?\b")
_NUM = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def numbers_in(text: str) -> list[str]:
    """Numeric tokens in text (cell references like D14 are ignored)."""
    return [n for n in _NUM.findall(_CELL_REF.sub(" ", text)) if any(ch.isdigit() for ch in n)]


def _to_float(token: str) -> float | None:
    """'1,234.5' -> 1234.5."""
    try:
        return float(token.replace(",", ""))
    except ValueError:
        return None


def number_supported(token: str, pool: set[float]) -> bool:
    """True if the claim number equals an evidence number (allowing display rounding or % scaling)."""
    x = _to_float(token)
    if x is None:
        return True
    decimals = len(token.split(".")[1]) if "." in token else 0
    tol = 0.5 * 10 ** -decimals + 1e-9
    return any(abs(x - y) <= tol or abs(x - y * 100) <= tol or abs(x - round(y, decimals)) <= 1e-9 for y in pool)


@dataclass
class Verification:
    """Outcome of verifying a draft."""

    passed: list[Claim] = field(default_factory=list)
    failed: list[tuple[Claim, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """All claims passed."""
        return not self.failed and bool(self.passed)

    def feedback(self) -> str:
        """Readable list of problems for a retry."""
        return "\n".join(f"- '{c.text}': {why}" for c, why in self.failed)


class CitationVerifier:
    """Deterministic checks; no LLM involved."""

    def verify(self, question: str, claims: list[Claim], evidence: list[Evidence]) -> Verification:
        """Check every claim."""
        by_id = {e.evidence_id: e for e in evidence}
        question_nums = {v for v in (_to_float(n) for n in numbers_in(question)) if v is not None}
        result = Verification()
        for claim in claims:
            if not claim.text.strip():
                continue
            if not claim.evidence_ids:
                result.failed.append((claim, "no citation"))
                continue
            missing = [i for i in claim.evidence_ids if i not in by_id]
            if missing:
                result.failed.append((claim, f"unknown evidence ids {missing}"))
                continue
            pool = set(question_nums)
            for i in claim.evidence_ids:
                pool |= {v for v in (_to_float(n) for val in by_id[i].values for n in numbers_in(val)) if v is not None}
            bad = [n for n in numbers_in(claim.text) if not number_supported(n, pool)]
            if bad:
                result.failed.append((claim, f"numbers not found in cited evidence: {bad}"))
                continue
            result.passed.append(claim)
        return result

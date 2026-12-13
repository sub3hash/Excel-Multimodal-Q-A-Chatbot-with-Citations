"""Vertex AI adapters (google-genai SDK): Gemini JSON generation, image description, embeddings."""

from __future__ import annotations

import json
import math
import threading
from typing import Any

from google import genai
from google.genai import types

from excelrag.common.resilience import retry
from excelrag.domain.ports import LLM, Embedder, ImageDescriber


def make_client(project_id: str, location: str) -> genai.Client:
    """Create a Vertex AI client (uses the Cloud Run service account via ADC)."""
    return genai.Client(vertexai=True, project=project_id, location=location)


class GeminiLLM(LLM):
    """Gemini 4 with schema-enforced JSON, fixed seed and a set thinking level (Gemini 4 ignores temperature)."""

    def __init__(self, client: genai.Client, model: str, seed: int, thinking_level: str = "LOW",
                 max_output_tokens: int = 8192) -> None:
        """Set client, model and decoding settings."""
        self._client = client
        self._model = model
        self._seed = seed
        self._thinking = thinking_level.upper()
        self._max_tokens = max_output_tokens   # includes thinking tokens

    def _thinking_config(self) -> types.ThinkingConfig | None:
        """Gemini 3+/4 take thinking_level; MINIMAL and thinking_budget are rejected by Gemini 4."""
        if not self._thinking or self._thinking == "DEFAULT":
            return None
        return types.ThinkingConfig(thinking_level=getattr(types.ThinkingLevel, self._thinking))

    @retry()
    def generate_json(self, system: str, prompt: str, schema: dict[str, Any],
                      images: list[tuple[bytes, str]] | None = None) -> dict[str, Any]:
        """Call Gemini and parse the JSON response."""
        parts: list[Any] = [types.Part.from_bytes(data=d, mime_type=m) for d, m in (images or [])]
        parts.append(prompt)
        response = self._client.models.generate_content(
            model=self._model,
            contents=parts,
            config=types.GenerateContentConfig(
                system_instruction=system,
                seed=self._seed,
                candidate_count=1,
                max_output_tokens=self._max_tokens,
                thinking_config=self._thinking_config(),
                response_mime_type="application/json",
                response_schema=schema,
            ),
        )
        return json.loads(response.text or "{}")


class GeminiImageDescriber(ImageDescriber):
    """Captions an image and transcribes any visible text with Gemini vision."""

    _SYSTEM = ("You describe images taken from business spreadsheets. Be factual and specific. "
               "Never guess values that are not visible.")
    _SCHEMA = {"type": "OBJECT", "properties": {"caption": {"type": "STRING"}, "ocr_text": {"type": "STRING"}},
               "required": ["caption", "ocr_text"]}

    def __init__(self, llm: LLM) -> None:
        """Use a multimodal LLM."""
        self._llm = llm

    def describe(self, data: bytes, mime_type: str, context: str) -> tuple[str, str]:
        """Return (caption, ocr_text)."""
        prompt = (f"The image is in a spreadsheet row with this data: {context or 'n/a'}.\n"
                  "Give a 1-3 sentence caption of what the image shows, and copy all visible text verbatim "
                  "into ocr_text (empty string if none).")
        out = self._llm.generate_json(self._SYSTEM, prompt, self._SCHEMA, images=[(data, mime_type)])
        return str(out.get("caption", "")), str(out.get("ocr_text", ""))


class VertexEmbedder(Embedder):
    """Gemini embeddings; batches requests and falls back to one-per-call if the model needs it.

    gemini-embedding-2 takes task instructions inside the text (prefixes); legacy models use task_type.
    """

    def __init__(self, client: genai.Client, model: str, dim: int, query_prefix: str = "",
                 doc_prefix: str = "", max_per_request: int = 100) -> None:
        """Set client, model, output size, task prefixes and batch size."""
        self._client = client
        self._model = model
        self._dim = dim
        self._legacy = model.endswith("-001") or model.startswith("text-")
        self._qprefix = "" if self._legacy else query_prefix
        self._dprefix = "" if self._legacy else doc_prefix
        self._max = max_per_request
        self._single = False
        self._lock = threading.Lock()

    @retry()
    def _call(self, texts: list[str], task: str) -> list[list[float]]:
        """One embed_content request."""
        cfg = types.EmbedContentConfig(output_dimensionality=self._dim,
                                       task_type=task if self._legacy else None)
        resp = self._client.models.embed_content(model=self._model, contents=texts, config=cfg)
        return [_normalize(list(e.values or [])) for e in (resp.embeddings or [])]

    def _embed(self, texts: list[str], task: str) -> list[list[float]]:
        """Embed with batching and single-item fallback."""
        out: list[list[float]] = []
        step = 1 if self._single else self._max
        for i in range(0, len(texts), step):
            batch = texts[i:i + step]
            try:
                out.extend(self._call(batch, task))
            except Exception:
                if len(batch) == 1:
                    raise
                with self._lock:
                    self._single = True
                out.extend(v for t in batch for v in self._call([t], task))
        return out

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed texts for storage."""
        return self._embed([self._dprefix + t for t in texts], "RETRIEVAL_DOCUMENT")

    def embed_query(self, text: str) -> list[float]:
        """Embed a question."""
        return self._embed([self._qprefix + text], "RETRIEVAL_QUERY")[0]


def _normalize(v: list[float]) -> list[float]:
    """L2-normalize (needed for truncated MRL embeddings)."""
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]

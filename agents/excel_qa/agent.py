"""Google ADK agent wrapper: lets `adk web` and `adk eval` drive the same verified QAService."""

from __future__ import annotations

import os

from google.adk.agents import LlmAgent
from google.adk.tools import ToolContext

from excelrag.container import Container

_container = Container()


def ask_excel_data(question: str, tool_context: ToolContext) -> dict:
    """Answer a question from the tenant's Excel data; returns a verified answer with citations."""
    tenant = tool_context.state.get("tenant_id") or os.environ.get("ADK_TENANT_ID", "demo")
    return _container.qa.ask(tenant, question).to_dict()


root_agent = LlmAgent(
    name="excel_qa",
    model=os.environ.get("LLM_MODEL", "gemini-4-hydrogen"),
    description="Answers questions from Excel data with exact cell citations.",
    instruction=(
        "For every user question, call ask_excel_data with the question. "
        "Reply with the tool's 'answer' exactly, then list each citation label from 'citations' "
        "(file › sheet › cells). If status is not_found, say the data does not contain the answer. "
        "Never add information that is not in the tool result."
    ),
    tools=[ask_excel_data],
)

"""Execution state shared by the orchestrator and the LangGraph runner."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field

from src.schemas.benchmark import BenchmarkOutput
from src.schemas.slice import ParsedQueryIntent


class PipelineState(BaseModel):
    """Complete state after a comparative run, including a halted clarification."""

    question: str
    query_id: str
    status: str
    intent: Optional[ParsedQueryIntent] = None
    disambiguation: dict[str, Any] = Field(default_factory=dict)
    disambiguation_source: str = ""
    clarification: Optional[str] = None
    constraint_errors: list[str] = Field(default_factory=list)
    knowledge_extension: dict[str, list[str]] = Field(default_factory=dict)
    generated_subquestions: list[dict[str, str]] = Field(default_factory=list)
    sub_tasks: list[str] = Field(default_factory=list)
    decompose_mode: str = ""
    use_extension_questions: bool = False
    nlg_evaluation: dict[str, Any] = Field(default_factory=dict)
    passages: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    retrieval_errors: dict[str, str] = Field(default_factory=dict)
    search_queries: dict[str, str] = Field(default_factory=dict)
    retrieval_mode: str = ""
    entry_headwords: list[str] = Field(default_factory=list)
    knowledge_entries: list[dict[str, Any]] = Field(default_factory=list)
    synthesis_source: str = ""
    feature_metrics: dict[str, Any] = Field(default_factory=dict)
    output: Optional[BenchmarkOutput] = None

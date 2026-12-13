"""End-to-end historical comparative question answering.

Disambiguation goes through the query-disambiguation language API.
Retrieval goes through Cross-Dataset Discovery, one search per slice.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from typing import Any

import dspy

from src.analytics.feature_engine import attach_corpus_analysis, compute_feature_metrics
from src.constraints.comparative import (
    DisambiguationAPIError,
    QueryDisambiguationClient,
)
from src.decomposition.qdmr_generator import decompose_question
from src.decomposition.modes import FEW_SHOT
from src.evaluation.nlg import evaluate_against_ground_truth
from src.knowledge_extension.expander import expand_knowledge, knowledge_extension_payload
from src.knowledge_extension.subquestions import (
    generate_facet_lemma_subquestions,
    retrieval_jobs_from_extension,
)
from src.orchestration.idd_client import (
    InDatasetDiscoveryClient,
    InDatasetDiscoveryError,
    use_in_dataset_discovery,
)
from src.orchestration.qd_client import (
    QueryDecompositionClient,
    QueryDecompositionError,
    instructions_from_result,
    use_query_decomposition,
)
from src.orchestration.slice_executor import RetrievalAPIError
from src.retrieval.corpora import corpus_name_for_id, dataset_ids_for_slice
from src.retrieval.entry_anchor import aspect_questions, headwords_from_entries, resolve_headwords
from src.retrieval.multi_slice_retriever import (
    CrossDatasetMultiSliceRetriever,
    MockMultiSliceRetriever,
    RetrievedPassage,
)
from src.schemas.benchmark import BenchmarkOutput, Citation
from src.schemas.concept import extract_concept
from src.schemas.slice import ComparisonSlice, ParsedQueryIntent, parse_query_intent, slices_from_disambiguation
from src.schemas.state import PipelineState

_log = logging.getLogger(__name__)


def retrieval_mode() -> str:
    """``entry`` (default): entry-anchored aspect retrieval; ``search``: one query per slice."""
    mode = (os.getenv("PILOT_RETRIEVAL_MODE") or "entry").strip().lower()
    return mode if mode in {"entry", "search"} else "entry"


def _slices_payload(slices: list[ComparisonSlice]) -> list[dict[str, Any]]:
    return [item.model_dump() for item in slices]


class GroundedSynthesizer(dspy.Signature):
    """Write an answer using ONLY the retrieved passages below.

    For one slice, describe what the sources say. For several slices, compare
    them. Every factual sentence must include one or more [ref_id] markers from
    the evidence. Do not use outside knowledge. If a slice has no passages, say
    that retrieval returned nothing for that slice. Never invent a contrast for
    a slice with no evidence.
    """

    question: str = dspy.InputField()
    evidence: str = dspy.InputField(desc="Retrieved passages, each prefixed with [ref_id], slice, and corpus")
    answer: str = dspy.OutputField(desc="Grounded answer; claims marked with [ref_id]")


def _query_id(question: str) -> str:
    return "p2-" + hashlib.sha1(question.encode("utf-8")).hexdigest()[:10]


def _dimension_name(comparison_type: str | None) -> str:
    if comparison_type == "cross_lingual":
        return "cross-lingual"
    if comparison_type in {"multi-dimensional", "multi_dimensional"}:
        return "multi-dimensional"
    if comparison_type == "descriptive":
        return "descriptive"
    return "temporal"


def _clarification(errors: list[str]) -> str:
    return (
        "This historical comparative query cannot be executed against the indexed archives. "
        + " ".join(errors)
        + " Restrict every slice to indexed sources from 1800 onward."
    )


def _variants(expansion: dict[str, Any], slices: list[ComparisonSlice]) -> dict[str, list[str]]:
    variants: dict[str, list[str]] = {}
    for slice_ in slices:
        words = expansion.get(slice_.slice_id) or []
        variants[slice_.slice_id] = [str(word) for word in words]
    return variants


_REF = re.compile(r"\[(ref_\d+)\]")
_SNIPPET = 500


def _citation_ids_in(text: str) -> set[str]:
    return set(_REF.findall(text or ""))


def _answer_is_grounded(
    answer: str,
    citations: list[Citation],
    empty_labels: list[str],
) -> bool:
    """True when every [ref_N] exists and empty slices are not fabricated."""
    if not answer.strip():
        return False
    allowed = {item.citation_id for item in citations}
    used = _citation_ids_in(answer)
    if allowed and not used:
        return False
    if used - allowed:
        return False
    lowered = answer.lower()
    for label in empty_labels:
        if not label:
            continue
        if label.lower() in lowered and "no indexed passage" not in lowered and "no retrieved" not in lowered:
            return False
    return True


_NO_EVIDENCE = re.compile(
    r"\b(do(?:es)? not (?:mention|contain|provide|discuss|address|include)|"
    r"no (?:information|mention|evidence|passage)|not (?:mentioned|covered|addressed) in)\b",
    re.IGNORECASE,
)


def _states_no_evidence(answer: str) -> bool:
    """A short answer that says the evidence does not cover the question, and cites nothing."""
    text = (answer or "").strip()
    return bool(text) and len(text) < 600 and not _REF.search(text) and bool(_NO_EVIDENCE.search(text))


def _mark_used(citations: list[Citation], answer: str) -> list[Citation]:
    used = _citation_ids_in(answer)
    return [item.model_copy(update={"used_in_answer": item.citation_id in used}) for item in citations]


def _publish_cited_only(answer: str, citations: list[Citation]) -> tuple[str, list[Citation]]:
    """Keep only passages the answer marks, remumbered as ref_1… in cite order."""
    marked = _mark_used(citations, answer)
    by_id = {item.citation_id: item for item in marked if item.used_in_answer}
    ordered_ids: list[str] = []
    for citation_id in _REF.findall(answer or ""):
        if citation_id in by_id and citation_id not in ordered_ids:
            ordered_ids.append(citation_id)
    mapping = {old: f"ref_{index}" for index, old in enumerate(ordered_ids, start=1)}
    published = [
        by_id[old].model_copy(update={"citation_id": mapping[old], "used_in_answer": True})
        for old in ordered_ids
    ]

    def _replace(match: re.Match[str]) -> str:
        old = match.group(1)
        return f"[{mapping[old]}]" if old in mapping else match.group(0)

    return _REF.sub(_replace, answer or ""), published


def _evidence_block(citations: list[Citation]) -> str:
    lines = []
    for item in citations:
        corpus = item.corpus_name or item.dataset_id or "retrieved"
        lines.append(
            f"[{item.citation_id}] slice={item.slice_id} ({item.slice_label}) "
            f"corpus={corpus} doc={item.source_document}\n{item.text_snippet}"
        )
    return "\n\n".join(lines)


def _synthesize_text(
    intent: ParsedQueryIntent,
    passages: dict[str, list[RetrievedPassage]],
    citations: list[Citation],
) -> str:
    by_slice: dict[str, list[Citation]] = {}
    for citation in citations:
        by_slice.setdefault(citation.slice_id, []).append(citation)
    sentences = [
        f"Comparing {intent.target_concept} across {len(intent.slices)} slices ({intent.dimension})."
    ]
    for slice_ in intent.slices:
        refs = by_slice.get(slice_.slice_id) or []
        if not refs:
            sentences.append(f"{slice_.label}: no indexed passage was returned.")
            continue
        marker = " ".join(f"[{item.citation_id}]" for item in refs[:2])
        sentences.append(f"{slice_.label}: {refs[0].text_snippet} {marker}")
    return " ".join(sentences)


class HistoricalQAOrchestrator(dspy.Module):
    """Parse, extend, decompose, retrieve, measure, and synthesize an N-way comparison."""

    def __init__(
        self,
        disambiguation_client: QueryDisambiguationClient | None = None,
        retriever: CrossDatasetMultiSliceRetriever | MockMultiSliceRetriever | None = None,
        decompose_mode: str = FEW_SHOT,
        use_extension_questions: bool = False,
        idd_client: InDatasetDiscoveryClient | None = None,
        llm_model: str | None = None,
        judge_llm_model: str | None = None,
        qd_client: QueryDecompositionClient | None = None,
    ):
        super().__init__()
        self.disambiguation_client = disambiguation_client or QueryDisambiguationClient()
        self.retriever = retriever or CrossDatasetMultiSliceRetriever()
        self.decompose_mode = decompose_mode
        self.use_extension_questions = bool(use_extension_questions)
        self.llm_model = (llm_model or "").strip() or None
        self.judge_llm_model = (judge_llm_model or "").strip() or None
        if idd_client is not None:
            self.idd_client = idd_client
        elif use_in_dataset_discovery():
            self.idd_client = InDatasetDiscoveryClient()
        else:
            self.idd_client = None
        self._idd_extend: dict[str, Any] | None = None
        if qd_client is not None:
            self.qd_client: QueryDecompositionClient | None = qd_client
        elif use_query_decomposition():
            self.qd_client = QueryDecompositionClient()
        else:
            self.qd_client = None

    def resolve(self, question: str, query_id: str | None = None) -> PipelineState:
        """Trust the query-disambiguation language API; local gate only on outage."""
        identifier = query_id or _query_id(question)
        try:
            remote = self.disambiguation_client.disambiguate_language(question)
            source = "query-disambiguation-api"
        except DisambiguationAPIError as exc:
            intent, errors = parse_query_intent(question)
            if errors or intent is None:
                return PipelineState(
                    question=question,
                    query_id=identifier,
                    status="clarification",
                    disambiguation_source="local-fallback",
                    clarification=_clarification(errors),
                    constraint_errors=errors,
                    disambiguation={"fallback_reason": str(exc), "proceed": False},
                )
            return PipelineState(
                question=question,
                query_id=identifier,
                status="disambiguated",
                intent=intent,
                disambiguation_source="local-fallback",
                disambiguation={"proceed": True, "fallback_reason": str(exc)},
            )
        if not remote.get("proceed"):
            errors = list(remote.get("constraint_errors") or [])
            return PipelineState(
                question=question,
                query_id=identifier,
                status="clarification",
                disambiguation=remote,
                disambiguation_source=source,
                clarification=str(remote.get("clarification") or _clarification(errors)),
                constraint_errors=errors,
            )
        slices = slices_from_disambiguation(remote)
        if not slices:
            return PipelineState(
                question=question,
                query_id=identifier,
                status="clarification",
                disambiguation=remote,
                disambiguation_source=source,
                clarification=_clarification(
                    ["No indexed archive slice matched the named period or language."]
                ),
                constraint_errors=[
                    "No indexed archive slice matched the named period or language."
                ],
            )
        concepts = list(remote.get("target_concepts") or [])
        intent = ParsedQueryIntent(
            original_query=question,
            target_concept=str(
                (concepts[0] if concepts else "") or extract_concept(question)
            ),
            dimension=_dimension_name(remote.get("comparison_type")),
            slices=slices,
        )
        return PipelineState(
            question=question,
            query_id=identifier,
            status="disambiguated",
            intent=intent,
            disambiguation=remote,
            disambiguation_source=source,
        )

    def extend(self, state: PipelineState) -> PipelineState:
        intent = state.intent
        assert intent is not None
        if self.idd_client is not None:
            try:
                # Let IDD extract the concept (LLM-first); do not pass the local
                # disambiguation concept, which can latch onto geo framing words.
                remote = self.idd_client.extend_knowledge(
                    state.question,
                    slices=_slices_payload(intent.slices),
                )
                self._idd_extend = remote
                concept = str(remote.get("concept") or "").strip()
                if concept:
                    intent.target_concept = concept
                expansion = dict(remote.get("expansion") or {})
                state.knowledge_extension = knowledge_extension_payload(expansion)
                state.knowledge_entries = [
                    item for item in remote.get("entries") or [] if isinstance(item, dict)
                ]
                state.status = "expanded"
                return state
            except InDatasetDiscoveryError:
                self._idd_extend = None
        expansion = expand_knowledge(state.question, intent.target_concept, intent.slices)
        state.knowledge_extension = knowledge_extension_payload(expansion)
        state.status = "expanded"
        return state

    def generate_subquestions(self, state: PipelineState) -> PipelineState:
        intent = state.intent
        assert intent is not None
        cached = self._idd_extend or {}
        remote_subs = cached.get("generated_subquestions")
        if self.idd_client is not None and isinstance(remote_subs, list) and remote_subs:
            state.generated_subquestions = [
                {str(key): str(value) for key, value in item.items()}
                if isinstance(item, dict)
                else {"question": str(item)}
                for item in remote_subs
            ]
        else:
            state.generated_subquestions = generate_facet_lemma_subquestions(
                state.question,
                intent.target_concept,
                intent.slices,
                dict(state.knowledge_extension),
            )
        state.use_extension_questions = self.use_extension_questions
        state.status = "subquestions_generated"
        return state

    def decompose(self, state: PipelineState) -> PipelineState:
        intent = state.intent
        assert intent is not None
        context = intent.target_concept or "the subject"
        if self.qd_client is not None:
            # Remote decomposition is owned by dg-query-decomposition. The local
            # decomposer below is only the fallback (service down / degraded plan).
            try:
                result = self.qd_client.decompose(
                    state.question,
                    slices=_slices_payload(intent.slices),
                    concept=intent.target_concept,
                )
                state.sub_tasks = instructions_from_result(result)
                state.decompose_mode = "query-decomposition"
                state.use_extension_questions = self.use_extension_questions
                state.status = "decomposed"
                return state
            except QueryDecompositionError as exc:
                _log.warning("query-decomposition unavailable, using local decomposer: %s", exc)
        state.sub_tasks = decompose_question(
            state.question, intent.slices, context, decompose_mode=self.decompose_mode
        )
        state.decompose_mode = self.decompose_mode
        state.use_extension_questions = self.use_extension_questions
        state.status = "decomposed"
        return state

    def retrieve(self, state: PipelineState) -> PipelineState:
        intent = state.intent
        assert intent is not None
        entry_capable = callable(getattr(self.retriever, "retrieve_entries", None)) and callable(
            getattr(getattr(self.retriever, "client", None), "corpus_analysis_search", None)
        )
        if retrieval_mode() == "entry" and entry_capable and not self.use_extension_questions:
            headwords, entry_queries, related, related_queries = headwords_from_entries(
                state.knowledge_entries
            )
            if not headwords:
                headwords = resolve_headwords(state.question, intent.target_concept)
                entry_queries = headwords[:1]
            aspects = aspect_questions(
                list(state.sub_tasks), state.question, [s.label for s in intent.slices]
            )
            passages, errors, queries = self.retriever.retrieve_entries(
                headwords,
                intent.slices,
                aspects,
                entry_queries=entry_queries,
                related_headwords=related,
                related_queries=related_queries,
            )
            state.passages = {
                slice_id: [item.model_dump() for item in items] for slice_id, items in passages.items()
            }
            state.retrieval_errors = errors
            state.search_queries = queries
            state.retrieval_mode = "entry"
            state.entry_headwords = headwords
            state.status = "retrieved"
            return state
        state.retrieval_mode = "search"
        expansion = dict(state.knowledge_extension)
        variants = _variants(expansion, intent.slices)
        jobs = (
            retrieval_jobs_from_extension(
                state.generated_subquestions, intent.slices, variants
            )
            if self.use_extension_questions
            else []
        )
        passages, errors, queries = self.retriever.retrieve_all(
            intent.target_concept,
            intent.slices,
            variants,
            list(state.sub_tasks),
            question_jobs=jobs or None,
        )
        state.passages = {
            slice_id: [item.model_dump() for item in items] for slice_id, items in passages.items()
        }
        state.retrieval_errors = errors
        state.search_queries = queries
        state.status = "retrieved"
        return state

    def measure(self, state: PipelineState) -> PipelineState:
        texts = {
            slice_id: [str(item.get("text") or "") for item in items]
            for slice_id, items in state.passages.items()
        }
        lenses = state.knowledge_extension.get("feature_lenses") or []
        metrics = compute_feature_metrics(texts, lenses)
        client = getattr(self.retriever, "client", None)
        analyze = getattr(client, "corpus_analysis_search", None)
        if callable(analyze):
            slice_ids = {item.slice_id for item in state.intent.slices} if state.intent else set()
            for slice_id, query in (state.search_queries or {}).items():
                if slice_ids and slice_id not in slice_ids:
                    continue
                local = metrics.setdefault(slice_id, {"passage_count": 0})
                slice_obj = None
                if state.intent:
                    slice_obj = next(
                        (item for item in state.intent.slices if item.slice_id == slice_id),
                        None,
                    )
                dataset_ids = dataset_ids_for_slice(slice_obj) if slice_obj else None
                try:
                    payload = analyze(query, dataset_ids=dataset_ids)
                    attach_corpus_analysis(local, payload)
                except (RetrievalAPIError, TimeoutError, OSError) as exc:
                    # Soft-fail: corpus-analysis is optional enrichment; do not
                    # abort synthesize/evaluate when CDD hangs or times out.
                    attach_corpus_analysis(local, None, error=str(exc))
        state.feature_metrics = metrics
        state.status = "features_computed"
        return state

    def synthesize(self, state: PipelineState) -> PipelineState:
        intent = state.intent
        assert intent is not None
        citations: list[Citation] = []
        number = 1
        for slice_ in intent.slices:
            for index, item in enumerate(state.passages.get(slice_.slice_id) or []):
                dataset_id = str(item.get("dataset_id") or slice_.corpus_id or "")
                snippet = str(item.get("text") or "")
                citations.append(
                    Citation(
                        citation_id=f"ref_{number}",
                        slice_id=slice_.slice_id,
                        slice_label=slice_.label,
                        source_document=str(item.get("doc_id") or ""),
                        dataset_id=dataset_id,
                        corpus_name=str(item.get("edition") or "") or corpus_name_for_id(dataset_id),
                        similarity=float(item["similarity"]) if item.get("similarity") is not None else None,
                        passage_index=index,
                        text_snippet=snippet[:_SNIPPET],
                    )
                )
                number += 1
        grouped: dict[str, list[RetrievedPassage]] = {
            slice_id: [RetrievedPassage.model_validate(item) for item in items]
            for slice_id, items in state.passages.items()
        }
        empty_labels = [
            slice_.label
            for slice_ in intent.slices
            if not (state.passages.get(slice_.slice_id) or [])
        ]
        answer = _synthesize_text(intent, grouped, citations)
        state.synthesis_source = "template"
        if getattr(dspy.settings, "lm", None) is not None and citations:
            for attempt in range(2):
                try:
                    prediction = dspy.Predict(GroundedSynthesizer)(
                        question=state.question,
                        evidence=_evidence_block(citations),
                    )
                except Exception as exc:  # noqa: BLE001 - transient LLM errors: retry once
                    _log.warning("synthesis attempt %d failed: %s", attempt + 1, exc)
                    continue
                model_answer = str(getattr(prediction, "answer", "") or "").strip()
                if _answer_is_grounded(model_answer, citations, empty_labels):
                    answer, state.synthesis_source = model_answer, "llm"
                elif _states_no_evidence(model_answer):
                    # An honest "the passages do not say" beats reciting passages.
                    answer, state.synthesis_source = model_answer, "llm-no-evidence"
                break
        answer, citations = _publish_cited_only(answer, citations)
        state.output = BenchmarkOutput(
            query_id=state.query_id,
            question=state.question,
            slices_evaluated=intent.slices,
            knowledge_extension=state.knowledge_extension,
            generated_subquestions=state.generated_subquestions,
            synthesized_answer=answer,
            feature_metrics=state.feature_metrics,
            grounded_citations=citations,
            nlg_evaluation=state.nlg_evaluation,
        )
        state.status = "ok"
        return state

    def evaluate(self, state: PipelineState) -> PipelineState:
        answer = state.output.synthesized_answer if state.output is not None else ""
        concept = state.intent.target_concept if state.intent is not None else ""
        if self.idd_client is not None:
            try:
                remote = self.idd_client.nlg_evaluate(
                    question=state.question,
                    hypothesis=answer,
                    query_id=state.query_id,
                )
                if remote.get("matched"):
                    from src.evaluation.details import nlg_metrics_with_details
                    from src.evaluation.report import build_evaluation_report

                    gold = str(remote.get("ground_truth") or "")
                    metrics = dict(remote.get("metrics") or {})
                    metric_details: dict = {}
                    if gold:
                        computed = nlg_metrics_with_details(answer, gold)
                        metric_details = computed["details"]
                        for key, value in computed["metrics"].items():
                            metrics.setdefault(key, value)
                    state.nlg_evaluation = {
                        "matched": True,
                        "question_id": str(remote.get("question_id") or state.query_id or ""),
                        "concept": str(remote.get("concept") or concept or ""),
                        "gold_question": str(remote.get("gold_question") or ""),
                        "gold_source": str(remote.get("gold_source") or ""),
                        "match": str(remote.get("match") or ""),
                        "ground_truth": gold,
                        "metrics": metrics,
                        "metric_details": metric_details,
                        "llm_judge": {
                            "available": False,
                            "reason": "NLG via in-dataset-discovery",
                        },
                        "summary": str(remote.get("summary") or ""),
                        "source": "in-dataset-discovery",
                    }
                    state.nlg_evaluation["evaluation_report"] = build_evaluation_report(
                        question=state.question,
                        answer=answer,
                        nlg_evaluation=state.nlg_evaluation,
                        query_id=str(state.nlg_evaluation.get("question_id") or ""),
                        decompose_mode=getattr(state, "decompose_mode", "") or "",
                        llm_model=self.llm_model or "",
                        judge_llm_model=self.judge_llm_model or "",
                    )
                    if state.output is not None:
                        state.output = state.output.model_copy(
                            update={"nlg_evaluation": state.nlg_evaluation}
                        )
                    state.status = "ok"
                    return state
                # IDD reachable but no gold row (stale image / child id): use pilot v2 file.
            except InDatasetDiscoveryError:
                pass
        state.nlg_evaluation = evaluate_against_ground_truth(
            state.question,
            answer,
            query_id=state.query_id,
            concept=concept,
            llm_model=self.llm_model,
            judge_llm_model=self.judge_llm_model,
            decompose_mode=getattr(state, "decompose_mode", None),
        )
        if state.output is not None:
            state.output = state.output.model_copy(
                update={"nlg_evaluation": state.nlg_evaluation}
            )
        state.status = "ok"
        return state

    def run(self, question: str, query_id: str | None = None) -> PipelineState:
        state = self.resolve(question, query_id)
        if state.status == "clarification" or state.intent is None:
            return state
        state = self.extend(state)
        state = self.generate_subquestions(state)
        state = self.decompose(state)
        state = self.retrieve(state)
        state = self.measure(state)
        state = self.synthesize(state)
        return self.evaluate(state)

    def forward(self, question: str, query_id: str | None = None) -> BenchmarkOutput:
        state = self.run(question, query_id)
        if state.output is None:
            raise ValueError(state.clarification or "The comparison did not proceed.")
        return state.output

"""Partitioned retrieval across N slices.

``CrossDatasetMultiSliceRetriever`` calls the Cross-Dataset Discovery search API.
``MockMultiSliceRetriever`` returns passages that contain the slice lemmas so tests
and offline runs can exercise the same interface.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed

from typing import Optional

from pydantic import BaseModel

from src.orchestration.slice_executor import (
    CrossDatasetDiscoveryClient,
    RetrievalAPIError,
    build_search_query,
)
from src.retrieval.corpora import dataset_ids_for_slice
from src.retrieval.entry_anchor import anchored_query, passage_metadata, title_matches
from src.schemas.slice import ComparisonSlice

_SYNTHESIZE = (
    "differ",
    "difference",
    "differences",
    "compare",
    "comparison",
    "contrast",
    "across",
    "synthesize",
)


class RetrievedPassage(BaseModel):
    slice_id: str
    doc_id: str
    text: str
    dataset_id: str = ""
    similarity: Optional[float] = None
    search_query: str = ""
    subquestion_id: str = ""
    entry_id: str = ""
    title: str = ""
    edition: str = ""
    anchored: bool = False
    related: bool = False


def _strip_step_prefix(instruction: str) -> str:
    text = instruction.strip()
    if text.startswith("#"):
        parts = text.split(None, 1)
        return parts[1] if len(parts) == 2 else text
    return text


def _is_synthesize(instruction: str) -> bool:
    lowered = instruction.lower()
    return any(token in lowered for token in _SYNTHESIZE)


def search_query_for_slice(
    concept: str,
    slice_: ComparisonSlice,
    variants: list[str],
    sub_tasks: list[str] | None = None,
) -> str:
    """Use the decomposed sub-question for this slice, without extra lemmas."""
    del variants
    matched = ""
    label = (slice_.label or "").strip().lower()
    language = (slice_.language or "").strip().lower()
    for instruction in sub_tasks or []:
        if _is_synthesize(instruction):
            continue
        body = _strip_step_prefix(instruction)
        haystack = body.lower()
        if label and label in haystack:
            matched = body
            break
        if language and language not in {"unspecified", "english"} and language in haystack:
            matched = body
            break
    if matched:
        return matched
    return build_search_query(concept, slice_.label, [], [])


def _dedupe_passages(items: list[RetrievedPassage]) -> list[RetrievedPassage]:
    seen: set[tuple[str, str, str]] = set()
    unique: list[RetrievedPassage] = []
    for item in items:
        key = (item.slice_id, item.doc_id, item.text[:120])
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _queries_from_jobs(jobs: list[dict], results: list[tuple[dict, list[RetrievedPassage] | str]]) -> dict[str, str]:
    queries: dict[str, str] = {}
    by_slice: dict[str, list[str]] = {}
    for job, _result in results:
        slice_id = job["slice"].slice_id
        queries[str(job["id"])] = str(job["query"])
        by_slice.setdefault(slice_id, []).append(str(job["query"]))
    for slice_id, parts in by_slice.items():
        queries[slice_id] = " ; ".join(parts)
    return queries


class MockMultiSliceRetriever:
    """In-memory retriever. Each passage mentions the slice lemmas."""

    def retrieve_slice(
        self,
        concept: str,
        slice_: ComparisonSlice,
        variants: list[str],
    ) -> list[RetrievedPassage]:
        lemmas = ", ".join(variants[:4]) if variants else concept
        text = (
            f"In {slice_.label}, {concept} is discussed through {lemmas}. "
            f"The passage mentions {variants[0] if variants else concept}."
        )
        return [
            RetrievedPassage(
                slice_id=slice_.slice_id,
                doc_id=f"{slice_.slice_id}-doc-1",
                text=text,
            )
        ]

    def retrieve_all(
        self,
        concept: str,
        slices: list[ComparisonSlice],
        variants_by_slice: dict[str, list[str]],
        sub_tasks: list[str] | None = None,
        question_jobs: list[dict] | None = None,
    ) -> tuple[dict[str, list[RetrievedPassage]], dict[str, str], dict[str, str]]:
        passages: dict[str, list[RetrievedPassage]] = {}
        errors: dict[str, str] = {}
        queries: dict[str, str] = {}
        if question_jobs:
            results: list[tuple[dict, list[RetrievedPassage] | str]] = []
            for job in question_jobs:
                slice_ = job["slice"]
                query = str(job["query"])
                hit = RetrievedPassage(
                    slice_id=slice_.slice_id,
                    doc_id=f"{slice_.slice_id}-{job.get('id') or 'doc'}",
                    text=(
                        f"In {slice_.label}, {concept} is discussed through {query}. "
                        f"The passage mentions {concept}."
                    ),
                    search_query=query,
                    subquestion_id=str(job.get("id") or ""),
                )
                passages.setdefault(slice_.slice_id, []).append(hit)
                results.append((job, [hit]))
            return (
                {key: _dedupe_passages(value) for key, value in passages.items()},
                errors,
                _queries_from_jobs(question_jobs, results),
            )
        if not slices:
            return passages, errors, queries
        with ThreadPoolExecutor(max_workers=max(1, len(slices))) as pool:
            futures = {
                pool.submit(
                    self.retrieve_slice,
                    concept,
                    slice_,
                    variants_by_slice.get(slice_.slice_id, []),
                ): slice_
                for slice_ in slices
            }
            for future in as_completed(futures):
                slice_ = futures[future]
                variants = variants_by_slice.get(slice_.slice_id, [])
                queries[slice_.slice_id] = search_query_for_slice(
                    concept,
                    slice_,
                    variants,
                    sub_tasks,
                )
                passages[slice_.slice_id] = future.result()
        return passages, errors, queries


class CrossDatasetMultiSliceRetriever:
    """Cross-Dataset Discovery search: one query per slice, or one per extension question."""

    def __init__(self, client: CrossDatasetDiscoveryClient | None = None, k: int = 5):
        self.client = client or CrossDatasetDiscoveryClient()
        self.k = k

    def retrieve_slice(
        self,
        concept: str,
        slice_: ComparisonSlice,
        variants: list[str],
        sub_tasks: list[str] | None = None,
    ) -> list[RetrievedPassage]:
        query = search_query_for_slice(concept, slice_, variants, sub_tasks)
        dataset_ids = dataset_ids_for_slice(slice_)
        payload = self.client.search(query, k=self.k, dataset_ids=dataset_ids)
        passages: list[RetrievedPassage] = []
        for item in payload.get("results") or []:
            if not isinstance(item, dict):
                continue
            similarity = item.get("similarity")
            passages.append(
                RetrievedPassage(
                    slice_id=slice_.slice_id,
                    doc_id=str(item.get("object_id") or ""),
                    text=str(item.get("content") or ""),
                    dataset_id=str(item.get("dataset_id") or ""),
                    similarity=float(similarity) if similarity is not None else None,
                )
            )
        return passages

    def retrieve_query(
        self,
        slice_: ComparisonSlice,
        query: str,
        *,
        subquestion_id: str = "",
    ) -> list[RetrievedPassage]:
        dataset_ids = dataset_ids_for_slice(slice_)
        payload = self.client.search(query, k=self.k, dataset_ids=dataset_ids)
        passages: list[RetrievedPassage] = []
        for item in payload.get("results") or []:
            if not isinstance(item, dict):
                continue
            similarity = item.get("similarity")
            passages.append(
                RetrievedPassage(
                    slice_id=slice_.slice_id,
                    doc_id=str(item.get("object_id") or ""),
                    text=str(item.get("content") or ""),
                    dataset_id=str(item.get("dataset_id") or ""),
                    similarity=float(similarity) if similarity is not None else None,
                    search_query=query,
                    subquestion_id=subquestion_id,
                )
            )
        return passages

    def retrieve_all(
        self,
        concept: str,
        slices: list[ComparisonSlice],
        variants_by_slice: dict[str, list[str]],
        sub_tasks: list[str] | None = None,
        question_jobs: list[dict] | None = None,
    ) -> tuple[dict[str, list[RetrievedPassage]], dict[str, str], dict[str, str]]:
        passages: dict[str, list[RetrievedPassage]] = {}
        errors: dict[str, str] = {}
        queries: dict[str, str] = {}
        if question_jobs:
            def _job(job: dict) -> tuple[dict, list[RetrievedPassage] | str]:
                try:
                    return job, self.retrieve_query(
                        job["slice"],
                        str(job["query"]),
                        subquestion_id=str(job.get("id") or ""),
                    )
                except RetrievalAPIError as exc:
                    return job, str(exc)

            results: list[tuple[dict, list[RetrievedPassage] | str]] = []
            with ThreadPoolExecutor(max_workers=max(1, min(6, len(question_jobs)))) as pool:
                futures = [pool.submit(_job, job) for job in question_jobs]
                for future in as_completed(futures):
                    job, result = future.result()
                    results.append((job, result))
                    slice_id = job["slice"].slice_id
                    if isinstance(result, str):
                        errors[str(job.get("id") or slice_id)] = result
                        passages.setdefault(slice_id, [])
                    else:
                        passages.setdefault(slice_id, []).extend(result)
            return (
                {key: _dedupe_passages(value) for key, value in passages.items()},
                errors,
                _queries_from_jobs(question_jobs, results),
            )
        if not slices:
            return passages, errors, queries

        def _one(slice_: ComparisonSlice) -> tuple[ComparisonSlice, list[RetrievedPassage] | str]:
            variants = variants_by_slice.get(slice_.slice_id, [])
            try:
                return slice_, self.retrieve_slice(concept, slice_, variants, sub_tasks)
            except RetrievalAPIError as exc:
                return slice_, str(exc)

        with ThreadPoolExecutor(max_workers=max(1, len(slices))) as pool:
            futures = [pool.submit(_one, slice_) for slice_ in slices]
            for future in as_completed(futures):
                slice_, result = future.result()
                variants = variants_by_slice.get(slice_.slice_id, [])
                queries[slice_.slice_id] = search_query_for_slice(
                    concept, slice_, variants, sub_tasks
                )
                if isinstance(result, str):
                    passages[slice_.slice_id] = []
                    errors[slice_.slice_id] = result
                else:
                    passages[slice_.slice_id] = result
        return passages, errors, queries

    def retrieve_entries(
        self,
        headwords: list[str],
        slices: list[ComparisonSlice],
        aspects: list[str],
        *,
        entry_queries: list[str] | None = None,
        related_headwords: list[str] | None = None,
        related_queries: list[str] | None = None,
        max_workers: int = 6,
    ) -> tuple[dict[str, list[RetrievedPassage]], dict[str, str], dict[str, str]]:
        """Search every aspect in every slice, then keep the subject's own entries first.

        Each slice gets one search for the headword itself (to find the entry) and one
        per aspect sub-question, made self-contained with the headword. Slice words
        ("present", "1800s") never enter a query: the slice is the dataset filter.
        """
        entry_queries = list(entry_queries or headwords[:1])
        related_headwords = list(related_headwords or [])
        jobs: list[dict] = []
        for slice_ in slices:
            for index, name in enumerate(entry_queries, start=1):
                jobs.append({"id": f"{slice_.slice_id}:entry{index}", "slice": slice_, "query": name})
            for index, name in enumerate(related_queries or [], start=1):
                jobs.append({"id": f"{slice_.slice_id}:related{index}", "slice": slice_, "query": name})
            for index, aspect in enumerate(aspects, start=1):
                jobs.append(
                    {
                        "id": f"{slice_.slice_id}:aspect{index}",
                        "slice": slice_,
                        "query": anchored_query(aspect, headwords),
                    }
                )

        def _run(job: dict) -> tuple[dict, list[RetrievedPassage] | str]:
            slice_ = job["slice"]
            dataset_ids = dataset_ids_for_slice(slice_)
            try:
                payload = self.client.corpus_analysis_search(job["query"], dataset_ids=dataset_ids)
                results = [r for r in payload.get("results") or [] if isinstance(r, dict)]
                if not results:
                    payload = self.client.search(job["query"], k=self.k * 2, dataset_ids=dataset_ids)
                    results = [r for r in payload.get("results") or [] if isinstance(r, dict)]
            except RetrievalAPIError as exc:
                return job, str(exc)
            return job, [
                _entry_passage(
                    r, slice_, headwords, query=job["query"], job_id=job["id"], related_headwords=related_headwords
                )
                for r in results
            ]

        collected: dict[str, list[RetrievedPassage]] = {s.slice_id: [] for s in slices}
        errors: dict[str, str] = {}
        queries: dict[str, list[str]] = {}
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(jobs) or 1))) as pool:
            for job, result in pool.map(_run, jobs):
                slice_id = job["slice"].slice_id
                queries.setdefault(slice_id, []).append(job["query"])
                if isinstance(result, str):
                    errors[job["id"]] = result
                else:
                    collected[slice_id].extend(result)
        budget = max(self.k, min(12, 2 * len(aspects) + 2))
        passages = {
            slice_id: select_anchored(items, budget, min_total=self.k) for slice_id, items in collected.items()
        }
        return passages, errors, {slice_id: " ; ".join(parts) for slice_id, parts in queries.items()}


def _round_robin_by_edition(items: list[RetrievedPassage]) -> list[RetrievedPassage]:
    """Best passage of each entry first, then the second best of each, and so on.

    One entry per edition for a single subject (Marriage in the 7th and 9th
    Britannica), one per subject for several (Paris, Berlin, Vienna, Moscow).
    """
    groups: dict[str, list[RetrievedPassage]] = {}
    for item in items:
        groups.setdefault(item.entry_id or item.title or item.edition or item.dataset_id, []).append(item)
    ordered: list[RetrievedPassage] = []
    queues = list(groups.values())
    while any(queues):
        for queue in queues:
            if queue:
                ordered.append(queue.pop(0))
    return ordered


def select_anchored(
    items: list[RetrievedPassage],
    budget: int,
    *,
    min_total: int,
    min_other_score: float = 4.0,
) -> list[RetrievedPassage]:
    """Passages from the subject's own entries first (spread over editions), then strong others."""
    unique = _dedupe_passages(items)
    by_score = sorted(unique, key=lambda p: p.similarity or 0.0, reverse=True)
    anchored = _round_robin_by_edition([p for p in by_score if p.anchored])
    related = _round_robin_by_edition([p for p in by_score if p.related and not p.anchored])
    others = [p for p in by_score if not p.anchored and not p.related]
    chosen = anchored[:budget]
    # Related entries (e.g. Divorce for Marriage) come on top of the budget, never
    # in place of the subject's own passages.
    chosen.extend(related[: max(1, budget // 3)])
    for item in others:
        if len(chosen) >= budget:
            break
        if len(chosen) < min_total or (item.similarity or 0.0) >= min_other_score:
            chosen.append(item)
    return chosen


def _entry_passage(
    item: dict,
    slice_: ComparisonSlice,
    headwords: list[str],
    *,
    query: str,
    job_id: str,
    related_headwords: list[str] | None = None,
) -> RetrievedPassage:
    meta = passage_metadata(item)
    text = str(item.get("content") or "")
    title = meta["title"] or text.split("\n", 1)[0][:80]
    similarity = item.get("similarity")
    return RetrievedPassage(
        slice_id=slice_.slice_id,
        doc_id=meta["entry_id"] or str(item.get("object_id") or ""),
        text=text,
        dataset_id=str(item.get("dataset_id") or ""),
        similarity=float(similarity) if similarity is not None else None,
        search_query=query,
        subquestion_id=job_id,
        entry_id=meta["entry_id"],
        title=title,
        edition=meta["edition"],
        anchored=title_matches(title, headwords),
        related=title_matches(title, related_headwords or []),
    )

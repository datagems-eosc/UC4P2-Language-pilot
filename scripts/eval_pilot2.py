"""Run the Pilot 2 benchmark through the pipeline and score retrieval and answers.

Usage::

    .venv/bin/python scripts/eval_pilot2.py --label baseline
    .venv/bin/python scripts/eval_pilot2.py --label fix1 --compare runs/eval/<baseline>.json
    .venv/bin/python scripts/eval_pilot2.py --only 9,10,11       # a few question ids

Every benchmark question (8 parents + their sub-questions) runs as a standalone
question, as in ``data/pilot2_evaluation.xlsx``. Services come from ``.env``.

Metrics per question:

* ``passage_recall``: share of gold source chunks that some retrieved passage
  overlaps (a shared 8-token sequence). Works whatever the search endpoint returns.
* ``entry_recall``: share of gold entry ids (``kp-eb0714-…``, ``article_Ehe``)
  among the retrieved passages' entry ids. Only when retrieval returns entry ids.
* ``judge_*``: the LLM judge (score, faithfulness, coverage, 1-5) against the gold answer.
* ``token_recall`` / ``rougeL_f1``: lexical overlap, kept for comparison with the sheet.

Writes ``runs/eval/<run_id>.json`` and a CSV next to it.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.decomposition.benchmark_fewshots import benchmark_path, load_benchmark  # noqa: E402

_TOKEN = re.compile(r"\w+", re.UNICODE)
_NGRAM = 8


def _tokens(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN.findall(text or "")]


def _ngrams(text: str, n: int = _NGRAM) -> set[tuple[str, ...]]:
    toks = _tokens(text)
    return {tuple(toks[i : i + n]) for i in range(max(0, len(toks) - n + 1))}


def _subquestions(item: dict[str, Any]) -> list[dict[str, Any]]:
    subs = item.get("Subquestions") or []
    if isinstance(subs, str):
        import ast

        subs = ast.literal_eval(subs)
    return [s for s in subs if isinstance(s, dict)]


def _gold_sources(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, str]] = []
    for meta in rows:
        key = (str(meta.get("id") or ""), str(meta.get("content") or "")[:200])
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "id": str(meta.get("id") or ""),
                "source": str(meta.get("source") or ""),
                "date": str(meta.get("date") or ""),
                "content": str(meta.get("content") or ""),
            }
        )
    return out


def benchmark_questions() -> list[dict[str, Any]]:
    """Parents and sub-questions in sheet order, numbered 0..N-1 like the sheet."""
    out: list[dict[str, Any]] = []
    for item in load_benchmark(benchmark_path()):
        subs = _subquestions(item)
        parent_sources = [m for s in subs for m in (s.get("source_metadata") or [])]
        out.append(
            {
                "question": str(item.get("Question") or "").strip(),
                "concept": str(item.get("Concept") or "").strip(),
                "gold_answer": str(item.get("Ground_Truth") or "").strip(),
                "gold_sources": _gold_sources(parent_sources),
                "kind": "main",
                "parent": str(item.get("Question_ID") or ""),
            }
        )
        for sub in subs:
            out.append(
                {
                    "question": str(sub.get("Question") or "").strip(),
                    "concept": str(sub.get("Concept") or item.get("Concept") or "").strip(),
                    "gold_answer": str(sub.get("Ground_Truth") or "").strip(),
                    "gold_sources": _gold_sources(sub.get("source_metadata") or []),
                    "kind": "sub",
                    "parent": str(item.get("Question_ID") or ""),
                }
            )
    for index, row in enumerate(out):
        row["qid"] = str(index)
    return out


def passage_recall(gold: list[dict[str, str]], passages: list[dict[str, Any]]) -> float | None:
    chunks = [_ngrams(g["content"]) for g in gold if g["content"]]
    chunks = [c for c in chunks if c]
    if not chunks:
        return None
    retrieved: set[tuple[str, ...]] = set()
    for p in passages:
        retrieved |= _ngrams(str(p.get("text") or ""))
    return sum(1 for c in chunks if c & retrieved) / len(chunks)


def entry_recall(gold: list[dict[str, str]], passages: list[dict[str, Any]]) -> float | None:
    wanted = {g["id"] for g in gold if g["id"]}
    got = {str(p.get("entry_id") or "") for p in passages} - {""}
    if not wanted or not got:
        return None
    return len(wanted & got) / len(wanted)


def _config() -> dict[str, Any]:
    keys = [
        "LLM_PROVIDER",
        "SCAYLE_MODEL_NAME",
        "JUDGE_LLM_MODEL",
        "QDMR_BACKEND",
        "USE_IN_DATASET_DISCOVERY",
        "USE_QUERY_DECOMPOSITION",
        "QUERY_DECOMPOSITION_URL",
        "QUERY_DISAMBIGUATION_URL",
        "IN_DATASET_DISCOVERY_URL",
        "CROSS_DATASET_DISCOVERY_URL",
        "CROSS_DATASET_SEARCH_MODE",
        "PILOT_RETRIEVAL_MODE",
    ]
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "status", "--porcelain", "--", "src"], cwd=ROOT, capture_output=True, text=True
            ).stdout.strip()
        )
    except OSError:
        commit, dirty = "", False
    return {
        "git_commit": commit + ("+dirty" if dirty else ""),
        "env": {k: os.getenv(k, "") for k in keys},
    }


def run_one(row: dict[str, Any], k: int) -> dict[str, Any]:
    from src.evaluation.judge import judge_synthesized_answer
    from src.evaluation.nlg import nlg_metrics
    from src.orchestration.pipeline import HistoricalQAOrchestrator
    from src.retrieval.multi_slice_retriever import CrossDatasetMultiSliceRetriever

    started = time.time()
    record: dict[str, Any] = {k_: row[k_] for k_ in ("qid", "kind", "parent", "question", "concept")}
    try:
        pipeline = HistoricalQAOrchestrator(retriever=CrossDatasetMultiSliceRetriever(k=k))
        state = pipeline.run(row["question"], query_id=f"eval-{row['qid']}")
    except Exception as exc:  # noqa: BLE001 - one failure must not stop the run
        record.update(status="error", error=f"{type(exc).__name__}: {exc}", seconds=time.time() - started)
        return record
    passages = [
        {**p, "slice_id": slice_id} for slice_id, items in (state.passages or {}).items() for p in items
    ]
    answer = state.output.synthesized_answer if state.output is not None else ""
    record.update(
        status=state.status,
        disambiguation_source=state.disambiguation_source,
        decompose_mode=state.decompose_mode,
        synthesis_source=state.synthesis_source,
        retrieval_mode=state.retrieval_mode,
        entry_headwords=list(state.entry_headwords),
        slices=[s.model_dump() for s in state.intent.slices] if state.intent else [],
        target_concept=state.intent.target_concept if state.intent else "",
        sub_tasks=list(state.sub_tasks or []),
        search_queries=dict(state.search_queries or {}),
        retrieval_errors=dict(state.retrieval_errors or {}),
        passages=[
            {
                "slice_id": p.get("slice_id"),
                "dataset_id": p.get("dataset_id"),
                "entry_id": p.get("entry_id", ""),
                "title": p.get("title", ""),
                "edition": p.get("edition", ""),
                "similarity": p.get("similarity"),
                "text": str(p.get("text") or "")[:1500],
            }
            for p in passages
        ],
        answer=answer,
        gold_answer=row["gold_answer"],
        gold_entry_ids=sorted({g["id"] for g in row["gold_sources"]}),
        passage_recall=passage_recall(row["gold_sources"], passages),
        entry_recall=entry_recall(row["gold_sources"], passages),
    )
    if answer and row["gold_answer"]:
        metrics = nlg_metrics(answer, row["gold_answer"])
        record["token_recall"] = metrics.get("token_recall")
        record["rougeL_f1"] = metrics.get("rougeL_f1")
        judge = judge_synthesized_answer(row["question"], row["gold_answer"], answer)
        if judge.get("available", True) and "score" in judge:
            record.update(
                judge_score=judge.get("score"),
                judge_faithfulness=judge.get("faithfulness"),
                judge_coverage=judge.get("coverage"),
                judge_verdict=judge.get("verdict"),
            )
        else:
            record["judge_error"] = judge.get("reason") or judge.get("error")
    record["seconds"] = round(time.time() - started, 1)
    return record


_SUMMARY_KEYS = (
    "passage_recall",
    "entry_recall",
    "judge_score",
    "judge_coverage",
    "judge_faithfulness",
    "token_recall",
    "rougeL_f1",
)


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    def avg(rows: list[dict[str, Any]], key: str) -> float | None:
        vals = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
        return round(mean(vals), 3) if vals else None

    out: dict[str, Any] = {}
    for name, rows in (
        ("all", records),
        ("main", [r for r in records if r.get("kind") == "main"]),
        ("sub", [r for r in records if r.get("kind") == "sub"]),
    ):
        out[name] = {"n": len(rows), **{key: avg(rows, key) for key in _SUMMARY_KEYS}}
    out["errors"] = sum(1 for r in records if r.get("status") == "error")
    out["decompose_modes"] = sorted({str(r.get("decompose_mode") or "") for r in records})
    return out


def _print_summary(summary: dict[str, Any], baseline: dict[str, Any] | None) -> None:
    print(f"\n{'metric':20} {'all':>8} {'main':>8} {'sub':>8}" + ("   Δall vs baseline" if baseline else ""))
    for key in _SUMMARY_KEYS:
        vals = [summary[s][key] for s in ("all", "main", "sub")]
        line = f"{key:20} " + " ".join(f"{v:8.3f}" if v is not None else f"{'-':>8}" for v in vals)
        if baseline:
            base = baseline["summary"]["all"].get(key)
            if base is not None and vals[0] is not None:
                line += f"   {vals[0] - base:+.3f}"
        print(line)
    print(f"errors: {summary['errors']}   decompose modes: {summary['decompose_modes']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--label", default="run")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--only", default="", help="Comma-separated question ids (sheet numbering).")
    parser.add_argument("--compare", default="", help="Earlier run JSON to compare against.")
    args = parser.parse_args()

    from src.llm import configure_lm_from_env

    if not configure_lm_from_env():
        sys.exit("No LLM credentials in the environment; the pipeline and judge need them.")

    rows = benchmark_questions()
    if args.only:
        wanted = {x.strip() for x in args.only.split(",") if x.strip()}
        rows = [r for r in rows if r["qid"] in wanted]

    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{args.label}-{uuid.uuid4().hex[:6]}"
    print(f"run {run_id}: {len(rows)} questions, {args.workers} workers")
    started = datetime.now(timezone.utc).isoformat()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        records = []
        for record in pool.map(lambda r: run_one(r, args.k), rows):
            records.append(record)
            print(
                f"  q{record['qid']:>3} {record.get('status', '?'):14} "
                f"recall={record.get('passage_recall')} judge={record.get('judge_score')} "
                f"cov={record.get('judge_coverage')} {record.get('seconds')}s"
                + (f"  {record['error']}" if record.get("error") else "")
            )
    summary = summarize(records)
    result = {
        "run_id": run_id,
        "label": args.label,
        "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "config": _config(),
        "k": args.k,
        "summary": summary,
        "records": records,
    }
    out_dir = ROOT / "runs" / "eval"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{run_id}.json"
    path.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    with (out_dir / f"{run_id}.csv").open("w", newline="", encoding="utf-8") as handle:
        cols = ["qid", "kind", "question", "status", "decompose_mode", *_SUMMARY_KEYS, "answer"]
        writer = csv.DictWriter(handle, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    baseline = json.loads(Path(args.compare).read_text(encoding="utf-8")) if args.compare else None
    _print_summary(summary, baseline)
    print(f"\nwrote {path}")


if __name__ == "__main__":
    main()

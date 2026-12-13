"""HTTP client for the dg-query-decomposition service.

All remote decomposition goes through this service (it used to be the
in-dataset-discovery ``/decompose`` endpoint, which has been removed).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

from src.oidc import OIDCTokenError, bearer_token_from_env

DEFAULT_QD_URL = "https://datagems-dev.scayle.es/query-decomposition"


class QueryDecompositionError(RuntimeError):
    """The query-decomposition service could not be called or gave no usable plan."""


def use_query_decomposition() -> bool:
    """True when the decompose step should call dg-query-decomposition.

    ``USE_QUERY_DECOMPOSITION`` decides when set. Otherwise it is on when
    ``QUERY_DECOMPOSITION_URL`` is configured, or when the pilot already runs in
    remote mode (``USE_IN_DATASET_DISCOVERY``), which used to own decomposition.
    """
    raw = (os.getenv("USE_QUERY_DECOMPOSITION") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    if (os.getenv("QUERY_DECOMPOSITION_URL") or "").strip():
        return True
    from src.orchestration.idd_client import use_in_dataset_discovery

    return use_in_dataset_discovery()


def slice_hints(slices: list[dict[str, Any]], concept: str = "") -> str:
    """Ask for the aspects of the subject, not one sub-question per slice.

    The pilot searches every aspect in every slice, using the slice only as the
    dataset filter. Periods or sources inside a sub-question would end up in the
    search query and pull in off-topic entries (e.g. "present" -> "Gegenwart"), so
    sub-questions must not name them. Each one must name the subject, because it
    is searched on its own.
    """
    parts = []
    for item in slices:
        label = str(item.get("label") or "").strip()
        if not label:
            continue
        language = str(item.get("language") or "").strip()
        parts.append(f"{label} ({language})" if language and language.lower() != "unspecified" else label)
    if not parts:
        return ""
    subject = f" about {concept}" if concept else ""
    return (
        "The answer is retrieved separately from each of these source periods: "
        + "; ".join(parts)
        + f". Break the question into the aspects{subject} it asks about (e.g. definition, "
        "requirements, history), one retrieve sub-question per aspect, and one per entity when "
        "the question names several. Each sub-question must name its subject explicitly and must "
        "NOT mention periods, dates, editions or sources. If the question asks only one thing, "
        "return it as a single step. If it compares, end with one step comparing the aspects "
        "across the periods."
    )


class QueryDecompositionClient:
    """Client for ``POST /query_decomposition``."""

    def __init__(self, base_url: str | None = None, token: str | None = None, timeout: float = 100.0):
        self.base_url = (base_url or os.getenv("QUERY_DECOMPOSITION_URL") or DEFAULT_QD_URL).rstrip("/")
        if token is not None:
            self.token: str | None = token
        else:
            explicit = os.getenv("QUERY_DECOMPOSITION_TOKEN")
            try:
                self.token = bearer_token_from_env(explicit)
            except OIDCTokenError:
                self.token = explicit
        self.timeout = timeout

    def decompose(
        self,
        question: str,
        *,
        slices: list[dict[str, Any]] | None = None,
        concept: str = "",
        strategy: str | None = None,
        llm_model: str | None = None,
    ) -> dict[str, Any]:
        """Return the service's ``result`` object (steps, stages, degraded, …)."""
        payload: dict[str, Any] = {"query": question}
        hints = slice_hints(slices or [], concept)
        partitions = [str(item.get("label") or "").strip() for item in slices or []]
        partitions = [label for label in partitions if label]
        if hints or partitions:
            # ``partitions`` (dg-query-decomposition >= 0.3): the pilot runs every
            # retrieve step once per slice, so the planner splits by aspect instead.
            payload["context"] = {
                **({"hints": hints} if hints else {}),
                **({"partitions": partitions} if partitions else {}),
            }
        if strategy:
            payload["strategy"] = strategy
        if llm_model:
            payload["llm_model"] = llm_model
        request = urllib.request.Request(
            f"{self.base_url}/query_decomposition",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                **({"Authorization": f"Bearer {self.token}"} if self.token else {}),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise QueryDecompositionError(f"query-decomposition returned HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise QueryDecompositionError(f"query-decomposition is unreachable: {exc}") from exc
        result = body.get("result") if isinstance(body, dict) else None
        if not isinstance(result, dict):
            raise QueryDecompositionError("query-decomposition returned no 'result' object.")
        return result


def instructions_from_result(result: dict[str, Any]) -> list[str]:
    """``#k question`` strings in plan order; raises if the plan is unusable."""
    if result.get("degraded"):
        notes = "; ".join(str(n) for n in result.get("notes") or [])
        raise QueryDecompositionError(f"query-decomposition returned a degraded plan ({notes})")
    steps = [s for s in result.get("steps") or [] if isinstance(s, dict)]
    out = [
        str(s.get("instruction") or f"#{s.get('step_index')} {s.get('question', '')}").strip()
        for s in steps
        if str(s.get("question") or "").strip()
    ]
    if not out:
        raise QueryDecompositionError("query-decomposition returned an empty plan.")
    return out

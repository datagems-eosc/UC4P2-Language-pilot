"""Decompose step delegates to dg-query-decomposition, local decomposer is the fallback."""

import json

import pytest

from src.constraints.comparative import HistoricalComparativeConstraints
from src.orchestration import qd_client as qd
from src.orchestration.idd_client import InDatasetDiscoveryClient
from src.orchestration.pipeline import HistoricalQAOrchestrator
from src.orchestration.qd_client import (
    QueryDecompositionClient,
    QueryDecompositionError,
    instructions_from_result,
    slice_hints,
    use_query_decomposition,
)

MARRIAGE = "How did a marriage look like in the 1800s compared to now?"

GOOD_RESULT = {
    "degraded": False,
    "steps": [
        {"step_index": 1, "question": "How did a marriage look like in the 1800s?", "instruction": "#1 How did a marriage look like in the 1800s?"},
        {"step_index": 2, "question": "How does a marriage look like in the present?", "instruction": "#2 How does a marriage look like in the present?"},
        {"step_index": 3, "question": "How does #1 differ from #2?", "instruction": "#3 How does #1 differ from #2?"},
    ],
}


class FakeQD:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def decompose(self, question, *, slices=None, concept="", strategy=None, llm_model=None):
        self.calls.append({"question": question, "slices": slices})
        if self.error:
            raise self.error
        return self.result


class ScriptedDisambiguation:
    def disambiguate_language(self, query, llm_model=None):
        return HistoricalComparativeConstraints.from_query(query).to_api_dict()



def _orchestrator(qd_client):
    return HistoricalQAOrchestrator(disambiguation_client=ScriptedDisambiguation(), qd_client=qd_client)


def test_decompose_uses_query_decomposition_service():
    fake = FakeQD(result=GOOD_RESULT)
    pipeline = _orchestrator(fake)
    state = pipeline.decompose(pipeline.resolve(MARRIAGE))
    assert state.decompose_mode == "query-decomposition"
    assert state.sub_tasks[0] == "#1 How did a marriage look like in the 1800s?"
    assert len(state.sub_tasks) == 3
    sent_labels = [s["label"] for s in fake.calls[0]["slices"]]
    assert sent_labels and all(isinstance(label, str) for label in sent_labels)


@pytest.mark.parametrize(
    "fake",
    [
        FakeQD(error=QueryDecompositionError("unreachable")),
        FakeQD(result={"degraded": True, "steps": [{"step_index": 1, "question": MARRIAGE}], "notes": ["LLM down"]}),
    ],
)
def test_decompose_falls_back_to_local_when_service_fails(fake):
    pipeline = _orchestrator(fake)
    state = pipeline.decompose(pipeline.resolve(MARRIAGE))
    assert state.decompose_mode != "query-decomposition"
    assert state.sub_tasks


def test_idd_client_no_longer_decomposes():
    assert not hasattr(InDatasetDiscoveryClient, "decompose")


def test_use_query_decomposition_flags(monkeypatch):
    for name in ("USE_QUERY_DECOMPOSITION", "QUERY_DECOMPOSITION_URL", "USE_IN_DATASET_DISCOVERY", "IN_DATASET_DISCOVERY_URL"):
        monkeypatch.delenv(name, raising=False)
    assert use_query_decomposition() is False
    monkeypatch.setenv("USE_IN_DATASET_DISCOVERY", "1")  # existing remote deployments
    assert use_query_decomposition() is True
    monkeypatch.setenv("USE_QUERY_DECOMPOSITION", "0")
    assert use_query_decomposition() is False
    monkeypatch.delenv("USE_IN_DATASET_DISCOVERY")
    monkeypatch.delenv("USE_QUERY_DECOMPOSITION")
    monkeypatch.setenv("QUERY_DECOMPOSITION_URL", "http://dg-query-decomposition:8080")
    assert use_query_decomposition() is True


def test_slice_hints_ask_for_aspects_without_periods():
    hints = slice_hints([{"label": "1800s", "language": "English"}, {"label": "present"}], "marriage")
    assert "1800s (English)" in hints and "present" in hints
    assert "aspects about marriage" in hints and "NOT mention periods" in hints
    assert slice_hints([]) == ""


def test_instructions_from_result():
    assert instructions_from_result(GOOD_RESULT)[2] == "#3 How does #1 differ from #2?"
    with pytest.raises(QueryDecompositionError, match="degraded"):
        instructions_from_result({"degraded": True, "steps": []})
    with pytest.raises(QueryDecompositionError, match="empty"):
        instructions_from_result({"degraded": False, "steps": []})


def test_client_posts_query_and_context(monkeypatch):
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"result": GOOD_RESULT}).encode()

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data)
        captured["auth"] = request.get_header("Authorization")
        return Response()

    monkeypatch.setattr(qd.urllib.request, "urlopen", fake_urlopen)
    client = QueryDecompositionClient(base_url="http://qd:8080/", token="tok")
    result = client.decompose(MARRIAGE, slices=[{"label": "1800s"}])
    assert result is not None and captured["url"] == "http://qd:8080/query_decomposition"
    assert captured["body"]["query"] == MARRIAGE
    assert "1800s" in captured["body"]["context"]["hints"]
    assert captured["body"]["context"]["partitions"] == ["1800s"]
    assert captured["auth"] == "Bearer tok"

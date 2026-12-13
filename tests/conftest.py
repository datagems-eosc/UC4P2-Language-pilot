"""Keep unit tests off the GPU checkpoint, a live language model and live DataGEMS services."""

import pytest


@pytest.fixture(autouse=True)
def offline_qdmr(monkeypatch):
    monkeypatch.setenv("QDMR_BACKEND", "dspy")
    monkeypatch.setenv("QDMR_MODEL_NAME_OR_PATH", "")
    monkeypatch.setenv("QDMR_MOCK", "false")
    monkeypatch.setenv("AUTH_DISABLED", "true")
    monkeypatch.setenv("JUDGE_DISABLED", "true")
    # .env turns the remote services on; tests that need a client pass one in.
    monkeypatch.setenv("USE_IN_DATASET_DISCOVERY", "0")
    monkeypatch.setenv("USE_QUERY_DECOMPOSITION", "0")

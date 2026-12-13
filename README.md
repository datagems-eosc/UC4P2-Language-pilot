# UC4P2 Language Pilot

Historical comparative QA for the DataGEMS language use case (Thematic Search). The pilot **orchestrates** the pipeline; portable steps call shared DataGEMS services:

| Step | Service | Path |
|------|---------|------|
| Disambiguate | [dg-query-disambiguation](https://github.com/datagems-eosc/dg-query-disambiguation) | `POST /query_disambiguation/language` |
| Decompose | [dg-query-decomposition](https://github.com/datagems-eosc/dg-query-decomposition) | `POST /query_decomposition` |
| Extend / NLG | [in-dataset-discovery](https://github.com/datagems-eosc/in-dataset-discovery) | `POST /extendKnowledge`, `/nlgEvaluate` |
| Retrieve / features | [Cross-Dataset Discovery](https://datagems-eosc.github.io/cross-dataset-discovery-docs/latest/api-overview/) | `POST /search/`, `/corpus-analysis-search/` |

Dev hosts: `https://datagems-dev.scayle.es/{language-pilot,query-disambiguation,in-dataset-discovery,…}`. Architecture (step → API): [`ARCHITECTURE.md`](ARCHITECTURE.md). Full curl catalog: [`API.md`](API.md). Live pilot **`0.1.31`**.

## HTTP API

```bash
pip install -r requirements.txt
cp .env.example .env   # fill DG_USERNAME / DG_PASSWORD and optional Scayle credentials
PYTHONPATH=. python -m uvicorn src.app.main:app --host 0.0.0.0 --port 8080
```

- API: http://localhost:8080
- Swagger: http://localhost:8080/swagger
- Health: http://localhost:8080/health
- HTML tree: http://localhost:8080/tree

```bash
curl -s -X POST "http://localhost:8080/ThematicExploration" \
  -H "Authorization: Bearer $(curl -sS --location 'https://datagems-dev.scayle.es/oauth/realms/dev/protocol/openid-connect/token' \
        --header 'Content-Type: application/x-www-form-urlencoded' \
        --data-urlencode 'grant_type=password' \
        --data-urlencode 'client_id=swagger-client' \
        --data-urlencode 'username=dg-user-1' \
        --data-urlencode 'password=dg-user-1' \
        --data-urlencode 'scope=openid datagems offline_access' | jq -r '.access_token')" \
  -H "Content-Type: application/json" \
  -d '{"query": "How did a marriage look like in the 1800s compared to now?"}'
```

`POST /compare` is a **deprecated** alias of `/ThematicExploration` — do not use it.

`POST /ThematicExploration/stream` is the same run as SSE: `event: step` after each finished node (`status=running`), then `event: done` with the final document. The `/tree` page uses this so the pipeline appears while it is still running.

Each pipeline node also has its own endpoint. It runs from the start through that node and returns that node as `result`, with the prefix in `pipeline`.

| Method | Path | Stops after |
|--------|------|-------------|
| GET | `/tree` | HTML tree of a run (open JSON, pick a benchmark question from the left drawer, or type one) |
| GET | `/tree/questions` | Benchmark questions from `data/*.json` for the tree drawer |
| POST | `/tree` | Same tree, from a posted ThematicExploration JSON |
| POST | `/ThematicExploration/stream` | Same run as `/ThematicExploration`, one SSE event per finished step (keeps a background job if the stream drops) |
| GET | `/ThematicExploration/runs/{job_id}` | Latest snapshot of a streamed run |
| GET | `/steps` | Catalog of step APIs |
| POST | `/steps/route` | `route` |
| POST | `/steps/disambiguate` | `disambiguate` → query-disambiguation |
| POST | `/steps/extend-knowledge` | `extend_knowledge` → in-dataset-discovery |
| POST | `/steps/generate-subquestions` | `generate_subquestions` (from IDD extend payload) |
| POST | `/steps/decompose` | `decompose` → dg-query-decomposition (local QDMR fallback) |
| POST | `/steps/retrieve` | `retrieve_slices` → Cross-Dataset Discovery |
| POST | `/steps/features` | `compute_features` → Cross-Dataset Discovery |
| POST | `/steps/synthesize` | `synthesize` (local) |
| POST | `/steps/evaluate` | `evaluate_answer` → in-dataset-discovery `/nlgEvaluate` |
| POST | `/steps/export` | `export_benchmark` (same as `/ThematicExploration`) |

```bash
curl -s -X POST "http://localhost:8080/steps/disambiguate" \
  -H "Authorization: Bearer $(curl -sS --location 'https://datagems-dev.scayle.es/oauth/realms/dev/protocol/openid-connect/token' \
        --header 'Content-Type: application/x-www-form-urlencoded' \
        --data-urlencode 'grant_type=password' \
        --data-urlencode 'client_id=swagger-client' \
        --data-urlencode 'username=dg-user-1' \
        --data-urlencode 'password=dg-user-1' \
        --data-urlencode 'scope=openid datagems offline_access' | jq -r '.access_token')" \
  -H "Content-Type: application/json" \
  -d '{"query": "How did a marriage look like in the 1800s compared to now?"}'
```

Optional fields:

| Field | Meaning |
|-------|---------|
| `query_id` | Stable id in the response / benchmark record |
| `until` | Stop after a LangGraph node (`disambiguate`, `retrieve_slices`, …) |
| `k` | Passages per slice (default 5) |
| `decompose_mode` | Decomposition prompting: `predict`, `cot`, or `few-shot` (default) |
| `llm_model` | Pipeline Scayle model (default `qwen3` / `SCAYLE_MODEL_NAME`) |
| `judge_llm_model` | Judge Scayle model (default `glm-5.3-flash` / `JUDGE_LLM_MODEL`) |
| `use_extension_questions` | If true, retrieve each knowledge-extension question as its own search (default: one search per slice) |
| `include_trace` | Include every node update |

The response `pipeline` list is the audit trail: one object per step with `step`, `name`, `title`, `outcome`, `summary`, and `output`. Convenience fields (`synthesized_answer`, `passages`, …) still sit at the top level. Set `include_trace` if you also need the raw LangGraph updates as `raw_trace`.

Dev cluster (after deploy). Protected POSTs need a DataGEMS AAI Bearer JWT, same contract as [dg-app-api](https://github.com/datagems-eosc/dg-app-api):

```text
Authorization: Bearer <access_token>
```

```text
https://datagems-dev.scayle.es/language-pilot/health
https://datagems-dev.scayle.es/language-pilot/swagger
https://datagems-dev.scayle.es/language-pilot/tree
```

```bash
curl -s -X POST "https://datagems-dev.scayle.es/language-pilot/ThematicExploration" \
  -H "Authorization: Bearer $(curl -sS --location 'https://datagems-dev.scayle.es/oauth/realms/dev/protocol/openid-connect/token' \
        --header 'Content-Type: application/x-www-form-urlencoded' \
        --data-urlencode 'grant_type=password' \
        --data-urlencode 'client_id=swagger-client' \
        --data-urlencode 'username=dg-user-1' \
        --data-urlencode 'password=dg-user-1' \
        --data-urlencode 'scope=openid datagems offline_access' | jq -r '.access_token')" \
  -H "Content-Type: application/json" \
  -d '{"query": "How did a marriage look like in the 1800s compared to now?"}'
```

Kubernetes manifests: [`UC4P2-Language-pilot-deployment-dev`](../UC4P2-Language-pilot-deployment-dev).

## Retrieval

Each comparison slice issues `POST /search/` (and `POST /corpus-analysis-search/`) on Cross-Dataset Discovery, restricted to the language corpora:

| Key | Name | Language / era | UUID |
|-----|------|----------------|------|
| Encyc | EncycNet | German, historical | `07382b91-5bc5-42f9-8391-33adc2460c19` |
| Kp | 19th C. Knowledge Project (Britannica) | English, historical | `d84d1a2e-127d-4393-91d0-afb7e4fd9c68` |
| Diderot | Encyclopédie | French, historical | `d5c34990-9acf-4349-91d4-924f58565922` |
| Wiki | Wikipedia | present-day | `1f6fba0c-9aea-4345-b5a3-457c924f9e0c` |

Retrieval has two modes, chosen with `PILOT_RETRIEVAL_MODE`:

- `entry` (default): entry-anchored aspect retrieval. Nearly all Pilot 2 gold evidence sits in the encyclopedia entry whose headword is the question's subject, once per edition. The pilot asks the LLM for the subject's headwords (English, German and French, because the Wikipedia subset uses German article titles). It then sends one `POST /corpus-analysis-search/` per slice for the headword, plus one per aspect sub-question. Period and slice words are removed from the sub-questions, because the slice is the dataset filter. Results carry `metadata.id`, `title` and `edition`. Each slice keeps passages from the subject's own entries first, alternating between editions (Britannica 7th ed. 1830, 9th ed. 1875), then other passages scored 4 or higher by CDD's reranker. Citations name the entry id and edition.
- `search`: the earlier behaviour. One `POST /search/` per slice with the decomposed sub-question for that slice.

With `use_extension_questions` on, the pilot always uses `search`. `/corpus-analysis-search/` reranks with an LLM and takes about 20–60 s, so raise `CROSS_DATASET_DISCOVERY_TIMEOUT` (seconds, default 60) when needed.

Auth uses a Keycloak password-grant token (`DG_USERNAME` / `DG_PASSWORD`) unless `CROSS_DATASET_DISCOVERY_TOKEN` is set.

`compute_features` then calls `POST /corpus-analysis-search/` on the same service (UC4P1-style features live in the result `metadata`). Local KWIC/collocations stay on the retrieved passages as a fallback if that call fails.

The final answer is synthesized only from `passages`. `grounded_citations` lists only the passages the answer marks with `[ref_N]`, remumbered from `ref_1`. Unused retrieval hits stay under `passages` / the retrieve step.

## Benchmark evaluation

`scripts/eval_pilot2.py` runs the 36 Pilot 2 benchmark questions (8 main questions and their sub-questions, numbered as in `data/pilot2_evaluation.xlsx`) through the pipeline, using the services in `.env`. It writes `runs/eval/<run_id>.json` and a CSV, including the configuration, git commit, retrieved passages and per-question scores:

- `passage_recall`: share of gold source chunks overlapped by a retrieved passage (a shared 8-token sequence)
- `entry_recall`: share of gold entry ids among the retrieved entries (`entry` mode only)
- `judge_score`, `judge_coverage`, `judge_faithfulness`: LLM judge against the gold answer, 1–5. In the human evaluation the judge correlated with human ratings at r = 0.89 and coverage at 0.83. Lexical metrics reached at most 0.48.

```bash
CROSS_DATASET_DISCOVERY_TIMEOUT=150 .venv/bin/python scripts/eval_pilot2.py --label my-change --compare runs/eval/<earlier>.json
```

## Tests

```bash
PYTHONPATH=. pytest
```

Notebook for the API and retrieval: [`notebooks/compare_api.ipynb`](notebooks/compare_api.ipynb). Open it from the repo root kernel (`PYTHONPATH` is set in the first cell).

"""Entry-anchored retrieval: title matching, metadata, aspects, selection."""

from src.retrieval.entry_anchor import (
    _parse_headwords,
    anchored_query,
    aspect_questions,
    passage_metadata,
    title_matches,
)
from src.retrieval.multi_slice_retriever import CrossDatasetMultiSliceRetriever
from src.schemas.slice import ComparisonSlice

HEADWORDS = ["Marriage", "Ehe", "Mariage"]


def test_title_matches_entry_heads_in_both_corpora():
    assert title_matches("MARRIAGE", HEADWORDS)
    assert title_matches("MARRIAGE, Law of", HEADWORDS)
    assert title_matches("article_Ehe", HEADWORDS)
    assert title_matches("article_Galileo Galilei", ["Galileo Galilei"])
    assert title_matches("GALILEI, Galileo", ["Galileo Galilei"])
    assert title_matches("GALILEO", ["Galileo Galilei"])
    assert not title_matches("MORAL PHILOSOPHY", ["Philosophy"])
    assert not title_matches("article_Deutsche Philosophie", ["Philosophie"])
    assert not title_matches("CLIMATE", ["Climate of Berlin"])
    assert not title_matches("article_Gegenwart", HEADWORDS)
    assert not title_matches("DOMICILE", HEADWORDS)
    assert not title_matches("article_Eherecht", HEADWORDS)


def test_passage_metadata_reads_nested_edition():
    item = {
        "content": "MARRIAGE, Law of ...",
        "metadata": {
            "id": "kp-eb0915-056505-0592-v1.xml",
            "title": "MARRIAGE, Law of",
            "year": "1823-1887",
            "dataset": "19th century knowledge project",
            "metadata": "{'edition': 'Britannica 9th Edition', 'original_file': 'x'}",
        },
    }
    meta = passage_metadata(item)
    assert meta["entry_id"] == "kp-eb0915-056505-0592-v1.xml"
    assert meta["edition"] == "Britannica 9th Edition"
    wiki = passage_metadata({"metadata": {"id": "article_Ehe", "title": "article_Ehe", "dataset": "Wikipedia"}})
    assert wiki["edition"] == "Wikipedia"


def test_aspect_questions_skip_compare_and_referencing_steps():
    plan = [
        "#1 How is marriage defined?",
        "#2 What is the legal age to marry?",
        "#3 How do the definitions in #1 and #2 differ?",
    ]
    assert aspect_questions(plan, "q") == ["How is marriage defined?", "What is the legal age to marry?"]
    assert aspect_questions(["#1 How do the sources differ on Odin?"], "q") == ["How do the sources differ on Odin?"]
    assert aspect_questions([], "fallback?") == ["fallback?"]


def test_anchored_query_names_the_subject_once():
    assert anchored_query("Which records of his birthdate exist?", ["Galileo Galilei"]) == (
        "Galileo Galilei: Which records of his birthdate exist?"
    )
    assert anchored_query("How is marriage defined?", HEADWORDS) == "How is marriage defined?"


def test_parse_headwords_flattens_languages():
    raw = 'Here: [{"en": "Marriage", "de": "Ehe", "fr": "Mariage"}]'
    assert _parse_headwords(raw) == ["Marriage", "Ehe", "Mariage"]
    assert _parse_headwords("no json") == []


class ScriptedCDD:
    def __init__(self):
        self.queries = []

    def corpus_analysis_search(self, query, dataset_ids=None):
        self.queries.append(query)
        rows = [
            ("article_Gegenwart", "Wikipedia", "article_Gegenwart", 5.0),
            ("MARRIAGE", "Britannica 7th Edition", "kp-eb0714-025803", 4.0),
            ("MARRIAGE, Law of", "Britannica 9th Edition", "kp-eb0915-056505", 3.0),
            ("DOMICILE", "Britannica 9th Edition", "kp-eb0907-000001", 3.0),
        ]
        return {
            "results": [
                {
                    "content": f"{title}\n{query} text {index}",
                    "dataset_id": "d",
                    "object_id": "o",
                    "similarity": score,
                    "metadata": {"id": entry, "title": title, "metadata": f"{{'edition': '{edition}'}}"},
                }
                for index, (title, edition, entry, score) in enumerate(rows)
            ]
        }

    def search(self, query, k=5, dataset_ids=None, search_mode=None):
        return {"results": []}


def test_retrieve_entries_prefers_subject_entries_across_editions():
    client = ScriptedCDD()
    retriever = CrossDatasetMultiSliceRetriever(client=client, k=2)
    slice_ = ComparisonSlice(slice_id="slice_1", label="19th century", language="English", period_start=1800, period_end=1899)
    passages, errors, queries = retriever.retrieve_entries(HEADWORDS, [slice_], ["How is marriage defined?"])
    assert not errors
    assert client.queries[0] == "Marriage"
    assert all("19th century" not in q for q in client.queries)
    chosen = passages["slice_1"]
    assert chosen[0].anchored and chosen[1].anchored
    assert {chosen[0].edition, chosen[1].edition} == {"Britannica 7th Edition", "Britannica 9th Edition"}
    assert all(p.title != "DOMICILE" for p in chosen)
    assert "Marriage" in queries["slice_1"]


def test_period_split_plans_collapse_into_aspects():
    labels = ["19th century", "present"]
    marriage = [
        "#1 What was the definition of a valid marriage in the Western hemisphere during the colonial period (16th-18th centuries)?",
        "#2 What was the definition of a valid marriage in the Western hemisphere during the 19th century?",
        "#3 What is the current definition of a valid marriage in the Western hemisphere in the 21st century?",
        "#4 How has the definition shifted based on #1, #2 and #3?",
    ]
    assert aspect_questions(marriage, "q", labels) == [
        "What was the definition of a valid marriage in the Western hemisphere?"
    ]
    galileo = [
        "#1 How is Galileo's origin reported in 19th century accounts?",
        "#2 How is Galileo's family reported in 19th century accounts?",
        "#3 How is Galileo's origin reported in present accounts?",
        "#4 How is Galileo's family reported in present accounts?",
    ]
    aspects = aspect_questions(galileo, "q", labels)
    assert len(aspects) == 2 and "origin" in aspects[0] and "family" in aspects[1]
    assert all("19th" not in a and "present" not in a for a in aspects)


def test_headwords_from_idd_entries():
    from src.retrieval.entry_anchor import headwords_from_entries

    single = [
        {
            "headwords": {"en": "Marriage", "de": "Ehe", "fr": "Mariage"},
            "related": [
                {"en": "Marriage law", "de": "Eherecht"},
                {"en": "Divorce", "de": "Scheidung"},
                {"en": "Civil marriage", "de": "Zivile Ehe"},
            ],
        }
    ]
    names, queries, related, related_queries = headwords_from_entries(single)
    assert names == ["Marriage", "Ehe", "Mariage"] and queries == ["Marriage"]
    assert related == ["Marriage law", "Eherecht", "Divorce", "Scheidung"]
    assert related_queries == ["Marriage law", "Divorce"]
    cities = [{"headwords": {"en": c}, "related": [{"en": "History"}]} for c in ("Paris", "Berlin")]
    names, queries, related, related_queries = headwords_from_entries(cities)
    assert queries == ["Paris", "Berlin"] and related == [] and related_queries == []
    assert headwords_from_entries([]) == ([], [], [], [])


def test_selection_spreads_over_subject_entries():
    from src.retrieval.multi_slice_retriever import RetrievedPassage, select_anchored

    def p(entry, score):
        return RetrievedPassage(slice_id="s", doc_id=entry, text=f"{entry} {score}", entry_id=entry,
                                title=entry, similarity=score, anchored=True)

    items = [p("vienna", 5), p("vienna", 5), p("vienna", 4), p("paris", 4), p("berlin", 3), p("moscow", 3)]
    chosen = select_anchored(items, 4, min_total=4)
    assert {c.entry_id for c in chosen} == {"vienna", "paris", "berlin", "moscow"}


def test_no_evidence_answers_are_recognised():
    from src.orchestration.pipeline import _states_no_evidence

    assert _states_no_evidence("The retrieved passages do not mention any nicknames for Dresden.")
    assert not _states_no_evidence("Dresden is called the Florence of the Elbe [ref_1].")
    assert not _states_no_evidence("Dresden is the capital of Saxony.")

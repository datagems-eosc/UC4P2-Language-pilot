"""Entry-anchored retrieval helpers for Pilot 2.

Nearly all Pilot 2 gold evidence sits in the encyclopedia entry whose headword is
the question's subject, once per edition (Britannica 7th ed. 1830, 9th ed. 1875,
Wikipedia). Cross-Dataset Discovery's ``/corpus-analysis-search/`` returns each
passage's entry ``id``, ``title`` and ``edition`` in ``metadata``, so retrieval can
prefer passages from the subject's own entry and spread them over editions.

Titles differ per corpus: Britannica uses upper-case English headwords
("MARRIAGE, Law of"), the Wikipedia subset uses German article names
("article_Ehe"). ``resolve_headwords`` therefore asks for the subject's names in
English, German and French.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from typing import Any

import dspy

_log = logging.getLogger(__name__)

_STEP_REF = re.compile(r"#\d+")
_STEP_PREFIX = re.compile(r"^\s*#\d+\s*")
_COMPARE_WORDS = (
    "differ",
    "difference",
    "compare",
    "comparison",
    "contrast",
    "synthesize",
)


class EncyclopediaHeadwords(dspy.Signature):
    """Name the encyclopedia entries a question is about.

    Return the main subject or subjects of the question (one per entity when the
    question names several, e.g. several cities), as encyclopedia headwords, not
    phrases about them: "Which key figures shaped the definition of philosophy?" is
    about "Philosophy". For each subject give its usual English headword and its
    German and French names as Wikipedia article titles (e.g. Marriage, Ehe,
    Mariage; Galileo Galilei, Galileo Galilei, Galilée). Only the names, no notes.
    """

    question: str = dspy.InputField()
    concept_hint: str = dspy.InputField(desc="Concept extracted earlier; may be too broad or too narrow")
    headwords_json: str = dspy.OutputField(
        desc='JSON list of objects: [{"en": "...", "de": "...", "fr": "..."}], one per subject'
    )


def _normalize(text: str) -> str:
    text = (text or "").strip()
    if text.lower().startswith("article_"):
        text = text[len("article_") :]
    text = re.sub(r"\s*\(.*?\)\s*", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def _title_head(title: str) -> str:
    """'MARRIAGE, Law of' -> 'marriage'; 'article_Galileo Galilei' -> 'galileo galilei'."""
    return _normalize(title).split(",")[0].strip()


def _parse_headwords(raw: str) -> list[str]:
    raw = (raw or "").strip()
    match = re.search(r"\[.*\]", raw, re.DOTALL)
    if not match:
        return []
    try:
        payload = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    names: list[str] = []
    for item in payload if isinstance(payload, list) else []:
        values = item.values() if isinstance(item, dict) else [item]
        for value in values:
            name = str(value or "").strip()
            if name and name.lower() not in {n.lower() for n in names}:
                names.append(name)
    return names


def resolve_headwords(question: str, concept: str) -> list[str]:
    """Subject headwords in English, German and French; ``[concept]`` without an LM."""
    fallback = [concept] if concept else []
    if getattr(dspy.settings, "lm", None) is None:
        return fallback
    try:
        prediction = dspy.Predict(EncyclopediaHeadwords)(question=question, concept_hint=concept or "")
        names = _parse_headwords(str(getattr(prediction, "headwords_json", "") or ""))
    except Exception as exc:  # noqa: BLE001 - headwords only sharpen retrieval
        _log.warning("headword resolution failed, using the concept: %s", exc)
        return fallback
    return names or fallback


def title_matches(title: str, headwords: list[str]) -> bool:
    """True when an entry title IS one of the headwords, not merely contains it.

    "MARRIAGE" and "MARRIAGE, Law of" (head "marriage") match Marriage;
    "GALILEI, Galileo" matches Galileo Galilei (same words, any order).
    "MORAL PHILOSOPHY", "article_Deutsche Philosophie" or "CLIMATE" (for
    "Climate of Berlin") do not: compound titles are other entries.
    """
    head = _title_head(title)
    if not head:
        return False
    full = set(re.findall(r"\w+", _normalize(title)))
    for word in headwords:
        name = _normalize(word)
        if not name:
            continue
        if head == name or full == set(re.findall(r"\w+", name)):
            return True
        if " " not in head and _is_proper_name(word):
            tokens = name.split()
            if head in (tokens[0], tokens[-1]):
                return True
    return False


def _is_proper_name(word: str) -> bool:
    """'Galileo Galilei' yes; 'Climate of Berlin', 'Ancient philosophy' no."""
    tokens = (word or "").split()
    return 1 < len(tokens) <= 3 and all(t[:1].isupper() for t in tokens)


def passage_metadata(item: dict[str, Any]) -> dict[str, str]:
    """Entry id, title and edition from a ``/corpus-analysis-search/`` result."""
    meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    nested: Any = meta.get("metadata")
    if isinstance(nested, str):
        try:
            nested = ast.literal_eval(nested)
        except (ValueError, SyntaxError):
            found = re.search(r"'edition':\s*'([^']+)'", nested)
            nested = {"edition": found.group(1)} if found else {}
    edition = str((nested or {}).get("edition") or "") if isinstance(nested, dict) else ""
    if not edition and meta.get("dataset"):
        edition = str(meta.get("dataset"))
    return {
        "entry_id": str(meta.get("id") or ""),
        "title": str(meta.get("title") or ""),
        "edition": edition,
        "year": str(meta.get("year") or ""),
    }


_ORD = r"\d{1,2}(?:st|nd|rd|th)?"
_PERIOD_PATTERNS = [
    rf"\(\s*{_ORD}\s*[-\u2013]\s*{_ORD}\s*centur(?:y|ies)\s*\)",
    rf"\b(?:in|during|of|from|for|throughout)\s+(?:the\s+)?(?:early\s+|late\s+|mid-?\s*)?{_ORD}[- ]centur(?:y|ies)\b",
    rf"\b(?:early\s+|late\s+|mid-?\s*)?{_ORD}[- ]centur(?:y|ies)\s+",
    r"\b(?:in|during)\s+the\s+(?:colonial|modern|medieval|present|current|contemporary)\s+(?:era|period|day|times)\b",
    r"\b(?:in|at)\s+(?:the\s+)?present(?:\s+day)?\b",
    r"\b(?:today|nowadays|now)\b",
    r"\b(?:current|contemporary|present-day|present|modern)\s+",
    r"\b(?:in|during|since|until|before|after|by)\s+(?:the\s+)?\d{3,4}s?\b",
]


def _strip_periods(text: str, labels: list[str]) -> str:
    out = text
    for label in sorted((lbl for lbl in labels if lbl), key=len, reverse=True):
        escaped = re.escape(label)
        out = re.sub(rf"\b(?:in|during|of|for)\s+(?:the\s+)?{escaped}\b", " ", out, flags=re.IGNORECASE)
        out = re.sub(rf"\b{escaped}\b", " ", out, flags=re.IGNORECASE)
    for pattern in _PERIOD_PATTERNS:
        out = re.sub(pattern, " ", out, flags=re.IGNORECASE)
    out = re.sub(r"\s+([?.,;:])", r"\1", out)
    return re.sub(r"\s{2,}", " ", out).strip(" ,;")


_STOP = {
    "a", "an", "the", "of", "in", "on", "at", "to", "for", "and", "or", "is", "are", "was", "were",
    "what", "how", "which", "who", "be", "been", "by", "with", "as", "its", "their", "does", "do", "did",
}


def _similar(left: str, right: str) -> bool:
    """Same aspect: identical content words once stop words and periods are gone."""
    a = {w for w in re.findall(r"\w+", left.lower()) if w not in _STOP}
    b = {w for w in re.findall(r"\w+", right.lower()) if w not in _STOP}
    return bool(a and b) and a == b


def aspect_questions(sub_tasks: list[str], fallback: str, slice_labels: list[str] | None = None) -> list[str]:
    """Retrieve steps of a plan, without periods, one per distinct aspect.

    Steps that reference other steps or compare are dropped. Period and slice
    phrases are removed because the slice is applied as the dataset filter, so a
    plan split by period ("... in the 19th century", "... in the present")
    collapses into one aspect that is searched in every slice.
    """
    labels = list(slice_labels or [])
    aspects: list[str] = []
    for task in sub_tasks or []:
        body = _STEP_PREFIX.sub("", task or "").strip()
        if not body or _STEP_REF.search(body):
            continue
        lowered = body.lower()
        if any(word in lowered for word in _COMPARE_WORDS) and len(sub_tasks) > 1:
            continue
        body = _strip_periods(body, labels) or body
        if not any(_similar(body, seen) for seen in aspects):
            aspects.append(body)
    if aspects:
        return aspects
    return [_strip_periods(fallback, labels) or fallback] if fallback else []


def anchored_query(aspect: str, headwords: list[str]) -> str:
    """Make a sub-question self-contained: name the subject when it does not."""
    lowered = (aspect or "").lower()
    english = [w for w in headwords[:1] if w]
    if not english or any(_normalize(w) in lowered for w in headwords if w):
        return aspect
    return f"{english[0]}: {aspect}"


def headwords_from_entries(
    entries: list[dict[str, Any]],
    *,
    max_subjects: int = 4,
    max_related: int = 2,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """From IDD ``extendKnowledge`` entries.

    Returns (subject names in all languages, one English query per subject,
    related names in all languages, one English query per related entry).

    Related entries are only used for a single-subject question; for several
    subjects (e.g. four cities) they are mostly noise and would multiply searches.
    """
    subjects = [e for e in entries or [] if isinstance(e, dict) and isinstance(e.get("headwords"), dict)]
    subjects = [e for e in subjects if str(e["headwords"].get("en") or "").strip()][:max_subjects]
    names: list[str] = []
    queries: list[str] = []
    for entry in subjects:
        heads = entry["headwords"]
        queries.append(str(heads["en"]).strip())
        for lang in ("en", "de", "fr"):
            name = str(heads.get(lang) or "").strip()
            if name and name.lower() not in {n.lower() for n in names}:
                names.append(name)
    related: list[str] = []
    related_queries: list[str] = []
    if len(subjects) == 1:
        for item in (subjects[0].get("related") or [])[:max_related]:
            english = str((item or {}).get("en") or "").strip()
            if english:
                related_queries.append(english)
            for lang in ("en", "de", "fr"):
                name = str((item or {}).get(lang) or "").strip()
                if name and name.lower() not in {n.lower() for n in names + related}:
                    related.append(name)
    return names, queries, related, related_queries

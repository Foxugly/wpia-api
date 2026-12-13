"""Find the articles that answer a question.

Three rankings (words, meaning, quoted article number), merged by reciprocal rank
fusion: an article well placed in several of them comes first."""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db.models import F, Q, QuerySet, Value
from django.db.models.functions import Coalesce
from pgvector.django import CosineDistance

from apps.api.errors import ServiceError
from apps.rules.models import Interpretation, RuleArticle, RuleVersion
from apps.rules.tree import reader
from apps.search.embeddings import embed
from apps.search.models import TEXT_CONFIG, Chunk, GlossaryTerm
from apps.search.rerank import rerank

LOGGER = logging.getLogger(__name__)

MAX_QUESTION = 1000
MAX_WORDS = 40
#: Chunks read from each ranking.
DEPTH = 40
#: The usual constant of reciprocal rank fusion.
RRF_K = 60
#: One language per source: the answers are in French.
LANGUAGE_ORDER = ["fr", "en", "nl"]

#: « article 21 », « art. 21.3 », « 21.3 » (a bare integer is just a figure).
ARTICLE_NUMBER = re.compile(
    r"\b(?:art(?:icles?|[.])?|regles?|rules?) {0,2}(\d{1,3}(?:\.\d{1,3}){0,5})"
    r"|(?<![\d.,])(\d{1,3}(?:\.\d{1,3}){1,5})(?![\d,])"
)
APPENDIX_NUMBER = re.compile(r"\b(?:annexe?|appendix|bijlage) {0,2}(\d{1,2})\b")
NOTE_NUMBER = re.compile(r"\b(frbn|kbzb) {0,2}(\d{1,3})\b")
APPENDIX_WORD = re.compile(r"^(?:annexe?|appendix|bijlage) ", re.IGNORECASE)
#: The best hits whose article is also read in the other rulebooks.
COUNTERPARTS = 3
#: The fused results the reranker orders, and what it reads of each.
RERANK_POOL = 30
RERANK_CHARS = 4000


@dataclass
class Hit:
    """An article or an interpretation, best first."""

    version: RuleVersion
    score: float
    article: RuleArticle | None = None
    interpretation: Interpretation | None = None

    @property
    def articles(self) -> list[RuleArticle]:
        """The article, or those the interpretation is about (rulebook order)."""
        if self.article:
            return [self.article]
        return self.interpretation.ordered_articles() if self.interpretation else []

    @property
    def number(self) -> str:
        """The article's number; an interpretation's first article's."""
        return next((a.number for a in self.articles), "")

    @property
    def numbers(self) -> list[str]:
        return [a.number for a in self.articles]


def _fold(text: str) -> str:
    """Lower case, no accent, single spaces."""
    decomposed = unicodedata.normalize("NFKD", text.replace("\x00", " ").lower())
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(plain.split())


def _english_terms(question: str) -> list[str]:
    """What the glossary says about the French terms of the question."""
    folded = _fold(question)
    out: list[str] = []
    for term in GlossaryTerm.objects.filter(active=True):
        for name in (term.term_fr, *term.synonyms_fr):
            # Each word may be plural.
            words = [re.escape(word) + "[sx]?" for word in _fold(name).split()]
            if words and re.search(rf"\b{' '.join(words)}\b", folded):
                out += term.terms_en
                break
    return list(dict.fromkeys(out))


def searched_versions(language: str | None = None) -> list[RuleVersion]:
    """The active version of each source, in `language` if it has one, otherwise
    in the language closest to French."""
    order = LANGUAGE_ORDER
    if language in LANGUAGE_ORDER:
        order = [language, *(lang for lang in LANGUAGE_ORDER if lang != language)]
    chosen: dict[int, RuleVersion] = {}
    versions = RuleVersion.objects.filter(active=True).select_related("source")
    for version in sorted(versions, key=lambda v: order.index(v.language)):
        chosen.setdefault(version.source_id, version)
    return list(chosen.values())


def query_text(question: str, terms: list[str]) -> str:
    """What is embedded to search by meaning (`terms`: from the glossary)."""
    return "\n".join([question, *terms])[:MAX_QUESTION]


def _chunks(versions: list[RuleVersion]) -> QuerySet[Chunk]:
    return Chunk.objects.filter(
        Q(article__version__in=versions) | Q(interpretation__version__in=versions)
    ).annotate(
        priority=Coalesce(
            "article__version__source__priority",
            "interpretation__version__source__priority",
        )
    )


def _by_words(
    question: str, terms: list[str], versions: list[RuleVersion]
) -> list[int]:
    """Any word may match, and a rare one counts more (« joueur » is everywhere)."""
    words = list(dict.fromkeys(re.findall(r"\w+", question.lower())))[:MAX_WORDS]
    scores: Counter[tuple[int, int]] = Counter()
    for language in {v.language for v in versions}:
        chunks = _chunks([v for v in versions if v.language == language])
        total = chunks.count()
        for text in words + (terms if language == "en" else []):
            query = SearchQuery(text, config=TEXT_CONFIG[language])
            # 1: a long text is not better because it is long.
            rank = SearchRank(F("search"), query, normalization=Value(1))
            rows = chunks.filter(search=query).values_list("priority", "pk", rank)
            weight = math.log(1 + total / (len(rows) or 1))
            for priority, pk, value in rows:
                scores[priority, pk] += weight * value
    ranked = sorted(scores.items(), key=lambda row: (-row[1], row[0]))
    return [pk for (_, pk), _ in ranked[:DEPTH]]


def _by_meaning(
    question: str,
    terms: list[str],
    versions: list[RuleVersion],
    user: Any,
    asked: Any = None,
    vector: list[float] | None = None,
) -> list[int]:
    if vector is None:
        text = query_text(question, terms)
        try:
            vector = embed([text], "query", user=user, asked=asked)[0]
        except ServiceError as exc:
            # The two other rankings still answer.
            LOGGER.warning("Search without embeddings: %s", exc.code)
            return []
    return list(
        _chunks(versions)
        .filter(embedding_model=settings.VOYAGE_MODEL)
        .annotate(distance=CosineDistance("embedding", vector))
        .filter(distance__lt=settings.SEARCH_MAX_DISTANCE)
        .order_by("distance", "priority", "pk")
        .values_list("pk", flat=True)[:DEPTH]
    )


def _by_number(question: str, versions: list[RuleVersion]) -> list[int]:
    """The articles the question names."""
    folded = _fold(question)
    numbers = [a or b for a, b in ARTICLE_NUMBER.findall(folded)][:10]
    # FRBN 16 in French is KBZB 16 in Dutch: either name finds it.
    patterns = [rf"^(frbn|kbzb) {i}$" for _, i in NOTE_NUMBER.findall(folded)[:10]]
    if appendices := APPENDIX_NUMBER.findall(folded)[:5]:
        # « annexe 3, article 1.1 » is not article 1.1.
        for appendix in appendices:
            name = rf"^(annexe?|appendix|bijlage) {appendix}"
            patterns += [rf"{name}, {re.escape(n)}$" for n in numbers] or [rf"{name}$"]
    else:
        patterns += [rf"^([a-z]+ )?{re.escape(n)}$" for n in numbers]
    out: list[int] = []
    for pattern in patterns:
        named = RuleArticle.objects.filter(
            version__in=versions, number__iregex=pattern
        ).select_related("parent")
        # A point included in its rule (2.2.2.1) is found as that rule (2.2.2).
        readers = {reader(article).pk for article in named[:20]}
        out += (
            Chunk.objects.filter(article__in=readers)
            .order_by("article__version__source__priority", "pk")
            .values_list("pk", flat=True)
        )
    return out


def _spellings(number: str) -> list[str]:
    """« Annexe 3, 1.2 » is « Appendix 3, 1.2 » in English, « Bijlage 3, 1.2 » in
    Dutch."""
    if not (match := APPENDIX_WORD.match(number)):
        return [number]
    rest = number[match.end() :]
    return [f"{word} {rest}" for word in ("Annexe", "Annex", "Appendix", "Bijlage")]


def national_spellings(number: str) -> list[str]:
    """« FRBN 16 » is « KBZB 16 » in the Dutch edition of the same rulebook."""
    if match := re.fullmatch(r"(?:FRBN|KBZB) (\d{1,3})", number):
        return [f"FRBN {match[1]}", f"KBZB {match[1]}"]
    return [number]


def counterparts(
    hits: list[Hit], top: int = COUNTERPARTS, language: str | None = None
) -> list[Hit]:
    """`hits`, each of the `top` first followed by the article that bears its
    number in the other rulebooks searched: FRBN 21.3 and World Aquatics 21.3.

    The rulebooks share their numbering, but a question in French mostly finds
    the French text: without this, the answer could not say where they differ.
    `language`: the one `hits` were searched in."""
    versions = searched_versions(language)
    if len({v.source_id for v in versions}) < 2:
        return hits
    present = {a.pk for h in hits for a in h.articles}
    out: list[Hit] = []
    for rank, hit in enumerate(hits):
        out.append(hit)
        if rank >= top or not hit.number:
            continue
        others = [v for v in versions if v.source_id != hit.version.source_id]
        found = RuleArticle.objects.filter(
            version__in=others, number__in=_spellings(hit.number)
        ).order_by("version__source__priority", "pk")
        for article in found:
            if article.pk not in present:
                present.add(article.pk)
                version = next(v for v in others if v.pk == article.version_id)
                out.append(Hit(version, hit.score, article))
    return out


def search(
    question: str,
    *,
    limit: int = 8,
    user: Any = None,
    meaning: bool = True,
    asked: Any = None,
    vector: list[float] | None = None,
    rerank: bool | None = None,
    language: str | None = None,
) -> list[Hit]:
    """`asked`: the chat Message this search serves (its cost goes to it);
    `vector`: the embedding of `query_text`, if already computed;
    `rerank`: let the reranker order the results (default: SEARCH_RERANK);
    `language`: search the rulebooks in this language where there is one."""
    question = question.replace("\x00", " ")[:MAX_QUESTION].strip()
    if not re.search(r"\w", question):
        return []
    versions = searched_versions(language)
    if not versions:
        return []
    terms = _english_terms(question)
    rankings = [
        _by_number(question, versions),
        _by_words(question, terms, versions),
        _by_meaning(question, terms, versions, user, asked, vector) if meaning else [],
    ]
    chunks = (
        Chunk.objects.filter(pk__in={pk for ranking in rankings for pk in ranking})
        .select_related("article__version__source", "interpretation__version__source")
        .prefetch_related("interpretation__articles")
        .defer("embedding", "search")
        .in_bulk()
    )
    hits: dict[tuple[str, int], Hit] = {}
    for ranking in rankings:
        seen: set[tuple[str, int]] = set()
        for pk in ranking:
            if not (chunk := chunks.get(pk)):
                continue  # deleted meanwhile
            owner = chunk.article or chunk.interpretation
            assert owner is not None  # chunk_one_owner
            key = (type(owner).__name__, owner.pk)
            # An article counts once per ranking, at its best chunk.
            if key in seen:
                continue
            seen.add(key)
            if key not in hits:
                version = owner.version
                hits[key] = Hit(version, 0.0, chunk.article, chunk.interpretation)
            hits[key].score += 1 / (RRF_K + len(seen))
    ordered = sorted(
        hits.items(),
        key=lambda kv: (-kv[1].score, kv[1].version.source.priority, kv[0]),
    )
    if settings.SEARCH_RERANK if rerank is None else rerank:
        named = set()
        for pk in rankings[0]:
            if chunk := chunks.get(pk):
                owner = chunk.article or chunk.interpretation
                named.add((type(owner).__name__, owner.pk))
        ordered = _reranked(question, ordered, named, user, asked)
    return [hit for _, hit in ordered[:limit]]


def _passage(hit: Hit) -> str:
    """What the reranker reads of a hit."""
    if hit.article:
        head = f"{hit.article.number} {hit.article.title}".strip()
        text = f"{head}\n{hit.article.text}"
    else:
        assert hit.interpretation is not None
        text = f"{hit.interpretation.title}\n{hit.interpretation.text}"
    return text[:RERANK_CHARS]


def _reranked(
    question: str,
    ordered: list[tuple[tuple[str, int], Hit]],
    named: set[tuple[str, int]],
    user: Any,
    asked: Any,
) -> list[tuple[tuple[str, int], Hit]]:
    """The articles the question names first (as fused), then the reranker's
    order; the fused order if the reranker fails."""
    first = [kv for kv in ordered if kv[0] in named]
    pool = [kv for kv in ordered if kv[0] not in named][:RERANK_POOL]
    if len(pool) < 2:
        return ordered
    try:
        passages = [_passage(hit) for _, hit in pool]
        order = rerank(question, passages, user=user, asked=asked)
    except ServiceError as exc:
        LOGGER.warning("Search without reranking: %s", exc.code)
        return ordered
    return first + [pool[i] for i in order]

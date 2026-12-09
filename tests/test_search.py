"""Finding the articles that answer a question (fake embeddings, no paid call)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from apps.api.errors import ServiceError
from apps.rules.models import Interpretation, RuleSource, RuleVersion
from apps.rules.services import activate, import_rules, index_interpretation
from apps.search import search as module
from apps.search.models import EMBEDDING_DIMENSIONS, Chunk, GlossaryTerm
from apps.search.search import MAX_QUESTION, search

EXTRACT = Path(__file__).parent / "fixtures" / "extrait-fictif.md"
FRENCH = """# 1 LE TERRAIN

1.1 Le terrain mesure 24 metres.

# 2 LES FAUTES

2.1 Le joueur qui retient un adversaire est exclu pendant 15 secondes.

2.2 Tout autre comportement est permis.

FRBN 1.- En Belgique, l'exclusion dure 10 secondes.

# ANNEXE 3 - LES TIRS

1.1 Cinq tirs par equipe.
"""

#: One direction per subject: what a real model would find close.
SUBJECTS = {"brutality": 1, "timeout": 2, "cap": 3, "yellow": 3, "penalty": 4}


def vector(*dims: int) -> list[float]:
    return [1.0 if i in dims else 0.0 for i in range(EMBEDDING_DIMENSIONS)]


class FakeEmbedder:
    """Texts on the same subject point the same way; the others never meet."""

    def __init__(self) -> None:
        self.queries: list[str] = []
        self.down: ServiceError | None = None
        self.unknown = 100

    def __call__(self, texts: list[str], input_type: str, user: Any = None) -> Any:
        if input_type == "query":
            self.queries += texts
            if self.down:
                raise self.down
        out = []
        for text in texts:
            dims = {d for word, d in SUBJECTS.items() if word in text.lower()}
            if not dims:
                self.unknown += 1
                dims = {self.unknown}
            out.append(vector(*dims))
        return out


@pytest.fixture(autouse=True)
def fake(monkeypatch, db):
    embedder = FakeEmbedder()
    monkeypatch.setattr("apps.rules.services.embed", embedder)
    monkeypatch.setattr(module, "embed", embedder)
    return embedder


def make(slug="wa", language="en", data=None, priority=100, active=True) -> RuleVersion:
    source = RuleSource.objects.get_or_create(
        slug=slug, defaults={"name": slug, "priority": priority}
    )[0]
    version = import_rules(
        source,
        edition="1",
        language=language,
        data=EXTRACT.read_bytes() if data is None else data.encode(),
        name="x.md",
    ).version
    if active:
        activate(version)
    return version


def found(question: str, **kw: Any) -> list[str]:
    return [hit.number for hit in search(question, **kw)]


def test_words_of_the_text_find_the_article_first() -> None:
    make()
    assert found("who may delay the game?")[0] == "3.3"


def test_meaning_finds_what_shares_no_word(fake, monkeypatch) -> None:
    make()
    monkeypatch.setitem(SUBJECTS, "violence", SUBJECTS["brutality"])
    assert found("violence")[0] == "4.2"


def test_the_glossary_gives_the_english_words(fake) -> None:
    make()
    term = GlossaryTerm.objects.create(
        term_fr="Temps mort", synonyms_fr=["pause demandée"], terms_en=["timeout"]
    )
    for question in ("Combien de TEMPS  MORTS ?", "une pause demandee ?"):
        assert found(question)[0] == "2.2"
        assert "timeout" in fake.queries[-1]
    found("Le longtemps mortel ?")
    assert "timeout" not in fake.queries[-1]
    term.active = False
    term.save()
    found("temps mort")
    assert "timeout" not in fake.queries[-1]


@pytest.mark.parametrize(
    "question", ["Que dit l'article 2.1.1 ?", "2.1.1", "art. 2.1.1."]
)
def test_a_quoted_number_finds_its_article_first(question) -> None:
    make()
    assert found(question)[0] == "2.1.1"


def test_numbers_of_chapters_appendices_and_national_provisions() -> None:
    make("be", "fr", FRENCH)
    assert found("article 2")[0] == "2"
    assert found("FRBN 1")[0] == found("la frbn 1 ?")[0] == "FRBN 1"
    assert found("annexe 3")[0] == "Annexe 3"
    assert found("annexe 3, article 1.1")[0] == "Annexe 3, 1.1"
    assert found("article 1.1")[0] == "1.1"


def test_a_plain_figure_is_not_an_article_number() -> None:
    make("be", "fr", FRENCH)
    assert found("exclu pendant 2 minutes ?")[0] == "2.1"


def test_only_active_versions_are_searched() -> None:
    version = make(active=False)
    assert found("delay the game") == []
    activate(version)
    assert found("delay the game")


def test_one_language_per_source_french_first() -> None:
    make("be", "fr", FRENCH)
    make("be", "nl", FRENCH.replace("exclu ", "uitgesloten "))
    make("wa", "en")
    hits = search("joueur adversaire exclu, player excluded")
    languages = {(h.version.source.slug, h.version.language) for h in hits}
    assert languages == {("be", "fr"), ("wa", "en")}


def test_the_higher_priority_source_wins_a_tie() -> None:
    make("wa", "fr", FRENCH, priority=20)
    make("be", "fr", FRENCH, priority=10)
    hits = search("article 2.1")
    assert [h.version.source.slug for h in hits[:2]] == ["be", "wa"]


def test_nothing_close_finds_nothing() -> None:
    make()
    assert found("recette tiramisu mascarpone") == []
    assert found("") == found("  ?! ") == []


def test_no_call_is_paid_for_an_empty_base(fake) -> None:
    assert found("delay the game") == [] and not fake.queries


def test_each_article_comes_once_within_the_limit() -> None:
    long = "1.1 " + "\n".join(f"timeout line {i} " + "x" * 90 for i in range(90))
    make(data=f"# 1 A\n\n{long}\n\n1.2 timeout again.\n")
    assert Chunk.objects.filter(article__number="1.1").count() > 2
    assert sorted(found("timeout")) == ["1.1", "1.2"]
    assert len(found("timeout", limit=1)) == 1


def test_an_interpretation_is_found_like_an_article() -> None:
    version = make()
    note = Interpretation.objects.create(
        article=version.articles.get(number="4.1"), title="Case 7", text="Splashing."
    )
    index_interpretation(note)
    hit = search("splashing")[0]
    assert (hit.interpretation, hit.article, hit.version) == (note, None, version)
    note.text = "Kicking."
    note.save()
    index_interpretation(note)
    assert found("kicking") and not found("splashing")


def test_words_still_work_when_the_embedding_service_is_down(fake) -> None:
    make()
    fake.down = ServiceError("ai_unavailable", "x", 502)
    assert found("delay the game")[0] == "3.3"


def test_a_question_is_bounded_and_never_query_syntax(fake) -> None:
    make()
    assert found("delay & | ! ( ) :* <-> ' \\ \x00 game")[0] == "3.3"
    found("word " * 5000)
    assert len(fake.queries[-1]) <= MAX_QUESTION

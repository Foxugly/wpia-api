"""The language of a question, from its small words (no call, no library).

Only the languages a rulebook may be in (fr, nl, en). Words shared by two of them
(« de », « en », « is », « in », « a ») are left out: they tell nothing."""

from __future__ import annotations

import re
import unicodedata

WORDS = {
    "fr": set(
        "le la les l un une des du d est sont et que qu qui quoi pour par pas sur au "
        "aux il elle ils ce cette ces combien quand comment pourquoi peut peuvent doit "
        "doivent dans avec quel quelle quels quelles se s ne y son sa ses faut apres "
        "lors entre ou si on"
        "".split()
    ),
    "nl": set(
        "het een van wat wanneer hoe mag mogen moet moeten wie welke waar er niet op "
        "aan bij voor met als dat die zijn wordt worden tussen hij ze kan kunnen deze "
        "dit geen naar heeft hebben ook of door om nog dan"
        "".split()
    ),
    "en": set(
        "the an and are of what when how may must who which where can does do to on "
        "for with if he she it this that there not after during between has have "
        "should would than by from"
        "".split()
    ),
}


def question_language(text: str) -> str | None:
    """fr, nl or en: the one most of the question's small words belong to; None
    when no word tells or two languages tie."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    words = re.findall(r"[a-z]+", plain)
    scores = {lang: sum(w in known for w in words) for lang, known in WORDS.items()}
    best = max(scores.values())
    winners = [lang for lang, score in scores.items() if score == best]
    return winners[0] if best and len(winners) == 1 else None

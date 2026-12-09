"""A rule and the points included in it (RuleArticle.included).

The points keep their own rows, so the superadmin can dissociate one; what is
read, searched and cited is the rule with its included points, numbers kept."""

from __future__ import annotations

from collections import defaultdict

from apps.rules.models import RuleArticle, RuleVersion

Included = dict[int, list[RuleArticle]]


def included_points(version: RuleVersion) -> Included:
    """The included points of each article of the version, in order."""
    out: Included = defaultdict(list)
    for point in version.articles.filter(included=True).order_by("position"):
        out[point.parent_id].append(point)  # type: ignore[index]
    return out


def whole_text(article: RuleArticle, included: Included | None = None) -> str:
    """The article's text followed by its included points (and theirs)."""
    if included is None:
        included = included_points(article.version)
    lines = [article.text] if article.text else []
    for point in included.get(article.pk, []):
        head = f"{point.number.rsplit(', ', 1)[-1]} {point.title}".strip()
        body = whole_text(point, included)
        if point.title or not body:
            lines += [head, body] if body else [head]
        else:
            lines.append(f"{head} {body}")
    return "\n".join(lines).strip()


def reader(article: RuleArticle) -> RuleArticle:
    """The article read in its place: itself, or the rule it is included in."""
    while article.included and article.parent_id:
        article = article.parent  # type: ignore[assignment]
    return article

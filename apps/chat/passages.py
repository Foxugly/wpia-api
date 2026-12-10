"""What Claude reads: each article found, with the articles it depends on."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field

from apps.rules.models import Interpretation, RuleArticle, RuleVersion
from apps.rules.tree import whole_text
from apps.search.search import Hit

#: An article is read with its parent as long as the whole stays under this.
MAX_PASSAGE = 4000
MAX_TOTAL = 40_000


@dataclass
class Block:
    """The smallest thing an answer can cite."""

    article: RuleArticle
    interpretation: Interpretation | None = None
    #: The article's text with its included points (apps.rules.tree).
    body: str | None = None

    @property
    def text(self) -> str:
        if self.interpretation:
            return f"{self.interpretation.title}\n{self.interpretation.text}"
        heading = f"{self.article.number} {self.article.title}".strip()
        body = self.article.text if self.body is None else self.body
        return f"{heading}\n{body}".strip()

    @property
    def key(self) -> tuple[int, int | None]:
        return (
            self.article.pk,
            self.interpretation.pk if self.interpretation else None,
        )

    @property
    def label(self) -> str:
        title = self.interpretation.title if self.interpretation else None
        return label(self.article.version, self.article.number, title)


@dataclass
class Passage:
    title: str
    #: The headings above, for Claude only (not citable).
    context: str
    blocks: list[Block] = field(default_factory=list)


def edition(version: RuleVersion) -> str:
    return f"{version.source.name} {version.edition}"


def label(version: RuleVersion, number: str, title: str | None = None) -> str:
    """« World Aquatics 2030, article 2.1 »; a number that starts with the
    source's name (a national rule « XYZB 1 ») says it once: « XYZB 1 (2031) »."""
    name = version.source.name
    if number.startswith(f"{name} "):
        out = f"{number} ({version.edition})"
    else:
        if number[:1].isdigit():
            number = f"article {number}"
        out = f"{edition(version)}, {number}"
    if title:
        out += f" ({title})"
    return out[:400]


class _Tree:
    """The articles of one version."""

    def __init__(self, version: RuleVersion) -> None:
        self.version = version
        self.articles = {a.pk: a for a in version.articles.order_by("position")}
        self.children: dict[int, list[RuleArticle]] = defaultdict(list)
        #: Included points, read within their rule (apps.rules.tree).
        self.points: dict[int, list[RuleArticle]] = defaultdict(list)
        for article in self.articles.values():
            article.version = version  # no query per article
            if article.parent_id:
                kind = self.points if article.included else self.children
                kind[article.parent_id].append(article)
        self.bodies = {
            pk: whole_text(a, self.points) for pk, a in self.articles.items()
        }

    def reader(self, article: RuleArticle) -> RuleArticle:
        while article.included and article.parent_id in self.articles:
            article = self.articles[article.parent_id]  # type: ignore[index]
        return article

    def under(self, article: RuleArticle) -> Iterator[RuleArticle]:
        yield article
        for child in self.children[article.pk]:
            yield from self.under(child)

    def size(self, article: RuleArticle) -> int:
        return sum(len(a.title) + len(self.bodies[a.pk]) for a in self.under(article))

    def above(self, article: RuleArticle) -> list[RuleArticle]:
        out: list[RuleArticle] = []
        while article.parent_id:
            article = self.articles[article.parent_id]
            out.insert(0, article)
        return out

    def root(self, article: RuleArticle) -> RuleArticle:
        """The widest article around this one that is still short."""
        for parent in reversed(self.above(article)):
            if self.size(parent) > MAX_PASSAGE:
                break
            article = parent
        return article

    def passage(self, article: RuleArticle) -> Passage:
        root = self.root(article)
        context = [article.section] + [
            f"{a.number} {a.title or a.text[:200]}" for a in self.above(root)
        ]
        out = Passage(edition(self.version), "\n".join(c for c in context if c))
        size = 0
        for member in self.under(root):
            size += len(member.title) + len(self.bodies[member.pk])
            # Always the root itself, however long.
            if out.blocks and size > MAX_PASSAGE:
                break
            out.blocks.append(Block(member, body=self.bodies[member.pk]))
        return out


def passages(hits: list[Hit]) -> list[Passage]:
    trees: dict[int, _Tree] = {}
    seen: set[int] = set()
    out: list[Passage] = []
    total = 0
    for hit in hits:
        # An interpretation found: read its first article (with the others'
        # interpretations, below).
        article = hit.articles[0]
        if article.pk in seen or total > MAX_TOTAL:
            continue
        if hit.version.pk not in trees:
            trees[hit.version.pk] = _Tree(hit.version)
        tree = trees[hit.version.pk]
        article = tree.reader(tree.articles.get(article.pk, article))
        if article.pk in seen:
            continue
        passage = tree.passage(article)
        passage.blocks = [b for b in passage.blocks if b.article.pk not in seen]
        seen |= {b.article.pk for b in passage.blocks}
        total += sum(len(b.text) for b in passage.blocks)
        out.append(passage)
    # The official interpretations of everything read, right after their article;
    # one about several articles read, once, after the first of them.
    # Those of an included point (made before they were refused) go with its rule.
    owner = {
        pk: tree.reader(a).pk
        for tree in trees.values()
        for pk, a in tree.articles.items()
        if tree.reader(a).pk in seen
    }
    notes: dict[int, list[Interpretation]] = defaultdict(list)
    links = Interpretation.articles.through.objects.filter(rulearticle__in=owner)
    # Never a draft (apps.rules.drafts): only what the superadmin validated.
    links = links.filter(interpretation__status=Interpretation.VALIDATED)
    found = Interpretation.objects.in_bulk({link.interpretation_id for link in links})
    for link in links.order_by("interpretation"):
        notes[owner[link.rulearticle_id]].append(found[link.interpretation_id])
    sent: set[int] = set()
    for passage in out:
        blocks: list[Block] = []
        for block in passage.blocks:
            blocks.append(block)
            for note in notes[block.article.pk]:
                if note.pk not in sent:
                    sent.add(note.pk)
                    blocks.append(Block(block.article, note))
        passage.blocks = blocks
    return out

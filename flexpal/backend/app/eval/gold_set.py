"""Build an evaluation gold set from the structured fields of claim documents.

The claims corpus states its facts as `Label Value` lines:

    Claim number C-1000
    Claim status CLOSED
    Current reserve EUR 0.00

That structure is what makes a *real* gold set possible here. Reference answers
are read straight out of the documents, so "correct" is a fact rather than
another model's opinion, and a wrong answer cannot be excused by a wrong
reference. Asking an LLM to invent question/answer pairs would make the eval
circular: the judge and the thing judged would share the same blind spots.

Only the claims half of the corpus has this structure. The Confluence half is
prose and would need generated pairs, which is a separate and weaker exercise --
so this builder deliberately covers claims only, and says so in its output.
"""

from __future__ import annotations

import logging
import random
import re
from dataclasses import asdict, dataclass, field

logger = logging.getLogger(__name__)

CLAIM_RE = re.compile(r"^Claim number\s+(?P<claim>[A-Z]-\d+)\s*$", re.MULTILINE)

# Label -> (question template, a short name for the field). Ordered: the first
# document that yields a given field for a given claim wins, so FNOL values take
# precedence over the adjuster report's restatement of them.
FIELDS: list[tuple[str, str, str]] = [
    ("Current reserve", "What is the current reserve on claim {claim}?", "reserve"),
    ("Reserve", "What is the current reserve on claim {claim}?", "reserve"),
    ("Claim status", "What is the claim status of claim {claim}?", "status"),
    ("Disposition", "What is the disposition of claim {claim}?", "disposition"),
    ("Paid to date", "How much has been paid to date on claim {claim}?", "paid"),
    ("Cause of loss", "What was the cause of loss for claim {claim}?", "cause"),
    ("Policy number", "Which policy number is associated with claim {claim}?", "policy"),
    ("Date of loss", "What is the date of loss for claim {claim}?", "date_of_loss"),
    ("Line of business", "What line of business is claim {claim}?", "lob"),
    ("Assigned adjuster", "Who is the assigned adjuster for claim {claim}?", "adjuster"),
    ("Adjuster", "Who is the assigned adjuster for claim {claim}?", "adjuster"),
    ("Insured", "Who is the insured on claim {claim}?", "insured"),
]

# A value has to look like an answer. These are the shapes that mean the
# extraction picked up a heading or a wrapped sentence instead of a field.
MAX_VALUE_CHARS = 80
_BAD_VALUE = re.compile(r"[.]\s|\bthe\b.*\bthe\b", re.IGNORECASE)

# Some labels also begin a heading: "Adjuster Report" is a document title, and
# matching it yields an adjuster called "Report". A name field needs at least
# two tokens, which rejects the heading and keeps "Albano Llopis Hierro".
MIN_TOKENS = {"adjuster": 2, "insured": 2}


@dataclass
class GoldItem:
    question: str
    reference: str
    claim: str
    field_name: str
    # The document the fact was read from. Lets the eval compute retrieval
    # hit@k deterministically, alongside the LLM-judged metrics.
    source_id: str
    source: str = "claims"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class GoldSetStats:
    documents_scanned: int = 0
    documents_parsed: int = 0
    claims_seen: int = 0
    items_built: int = 0
    items_sampled: int = 0
    rejected_values: int = 0
    by_field: dict[str, int] = field(default_factory=dict)


def _value_is_sane(value: str, field_name: str = "") -> bool:
    if not value or len(value) > MAX_VALUE_CHARS:
        return False
    if len(value.split()) < MIN_TOKENS.get(field_name, 1):
        return False
    # A field value is a value, not a sentence.
    return not _BAD_VALUE.search(value)


def extract_items(text: str, source_id: str) -> list[GoldItem]:
    """Pull every answerable field out of one claim document."""
    match = CLAIM_RE.search(text)
    if match is None:
        return []
    claim = match.group("claim")

    items: list[GoldItem] = []
    seen_fields: set[str] = set()
    for label, template, field_name in FIELDS:
        if field_name in seen_fields:
            continue
        # Anchored to a line start so "Reserve" cannot match inside
        # "Current reserve", which would duplicate the field under two labels.
        pattern = re.compile(rf"^{re.escape(label)}\s+(.+?)\s*$", re.MULTILINE)
        # Every match, not just the first: a label that also opens a heading
        # matches the heading earlier in the document than the real field.
        value = next(
            (
                candidate
                for candidate in (m.group(1).strip() for m in pattern.finditer(text))
                if _value_is_sane(candidate, field_name)
            ),
            None,
        )
        if value is None:
            continue
        seen_fields.add(field_name)
        items.append(
            GoldItem(
                question=template.format(claim=claim),
                reference=value,
                claim=claim,
                field_name=field_name,
                source_id=source_id,
            )
        )
    return items


class GoldSetBuilder:
    """Reads claim documents from an S3 source and emits question/answer pairs."""

    def __init__(self, source, limit: int = 100, seed: int = 1337):
        self.source = source
        self.limit = limit
        self.seed = seed

    def build(self) -> tuple[list[GoldItem], GoldSetStats]:
        stats = GoldSetStats()
        objects = self.source.list_objects()

        items: list[GoldItem] = []
        # One question per (claim, field): several documents restate the same
        # fact, and scoring the same fact repeatedly would weight whichever
        # claims happen to have the most documents.
        taken: set[tuple[str, str]] = set()

        for key in sorted(objects):
            if not key.startswith("claims/"):
                continue
            stats.documents_scanned += 1
            document = self.source.fetch(objects[key])
            if document is None or not document.text:
                continue
            stats.documents_parsed += 1

            found = extract_items(document.text, document.source_id)
            if not found:
                logger.debug("no claim number in %s", key)
                continue

            for item in found:
                token = (item.claim, item.field_name)
                if token in taken:
                    continue
                taken.add(token)
                items.append(item)
                stats.by_field[item.field_name] = stats.by_field.get(item.field_name, 0) + 1

        stats.claims_seen = len({item.claim for item in items})
        stats.items_built = len(items)

        # Sampled with a fixed seed, and stratified by field so a 100-item set
        # does not end up being 100 reserve questions. Without stratification the
        # sample mirrors field frequency, and the rarer fields -- the ones most
        # likely to break -- vanish from the eval.
        sampled = self._stratified_sample(items)
        stats.items_sampled = len(sampled)
        return sampled, stats

    def _stratified_sample(self, items: list[GoldItem]) -> list[GoldItem]:
        if len(items) <= self.limit:
            return items

        by_field: dict[str, list[GoldItem]] = {}
        for item in items:
            by_field.setdefault(item.field_name, []).append(item)

        rng = random.Random(self.seed)
        for bucket in by_field.values():
            rng.shuffle(bucket)

        chosen: list[GoldItem] = []
        fields_cycle = sorted(by_field)
        while len(chosen) < self.limit:
            progressed = False
            for name in fields_cycle:
                if by_field[name] and len(chosen) < self.limit:
                    chosen.append(by_field[name].pop())
                    progressed = True
            if not progressed:
                break
        chosen.sort(key=lambda i: (i.claim, i.field_name))
        return chosen

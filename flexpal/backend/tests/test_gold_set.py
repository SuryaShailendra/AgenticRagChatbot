"""Gold set extraction: the reference answers must be facts, not guesses."""

from app.eval.gold_set import GoldSetBuilder, GoldItem, extract_items

FNOL = """SYNTHETIC — MERIDIAN MUTUAL (FICTIONAL)
First Notice of Loss (FNOL)
Claim Summary
Claim number C-1000
Policy number COM-0000077
Line of business Commercial
Date of loss 05/12/2023
Cause of loss slip-and-fall
Claim status CLOSED
Current reserve EUR 0.00
Reporting Party
Insured Graciano Sole
Assigned adjuster Albano Llopis Hierro (liability)
Description of Loss
The insured contacted us regarding slip-and-fall that occurred on 05/12/2023.
"""

ADJUSTER_REPORT = """Meridian Mutual Insurance SE
Adjuster Report
Claim & Assignment
Claim number C-1000
Adjuster Albano Llopis Hierro (liability)
Disposition CLOSED — PAID
Reserve EUR 0.00
Paid to date EUR 22,950.00
"""


def test_extracts_fields_as_exact_values():
    items = {i.field_name: i for i in extract_items(FNOL, "C-1000:C-1000-fnol")}
    assert items["reserve"].reference == "EUR 0.00"
    assert items["status"].reference == "CLOSED"
    assert items["cause"].reference == "slip-and-fall"
    assert items["policy"].reference == "COM-0000077"
    assert items["date_of_loss"].reference == "05/12/2023"
    assert items["adjuster"].reference == "Albano Llopis Hierro (liability)"


def test_question_names_the_claim():
    items = extract_items(FNOL, "C-1000:C-1000-fnol")
    assert all("C-1000" in i.question for i in items)


def test_records_the_document_the_fact_came_from():
    items = extract_items(FNOL, "C-1000:C-1000-fnol")
    assert all(i.source_id == "C-1000:C-1000-fnol" for i in items)


def test_heading_is_not_mistaken_for_a_field():
    """'Adjuster Report' is a title; it must not yield an adjuster named Report."""
    items = {i.field_name: i for i in extract_items(ADJUSTER_REPORT, "C-1000:report")}
    assert items["adjuster"].reference == "Albano Llopis Hierro (liability)"


def test_prose_is_not_mistaken_for_a_field():
    """The description paragraph restates the cause; it must not become a value."""
    items = {i.field_name: i for i in extract_items(FNOL, "x")}
    assert items["cause"].reference == "slip-and-fall"


def test_document_without_a_claim_number_yields_nothing():
    assert extract_items("Some Confluence page about deployments.", "conf:1") == []


def test_current_reserve_wins_over_bare_reserve():
    """Both labels map to one field; the field must appear exactly once."""
    text = FNOL + "\nReserve EUR 999.00\n"
    reserves = [i for i in extract_items(text, "x") if i.field_name == "reserve"]
    assert len(reserves) == 1
    assert reserves[0].reference == "EUR 0.00"


class _FakeDoc:
    def __init__(self, text, source_id):
        self.text = text
        self.source_id = source_id


class _FakeSource:
    """Two claims, each with an FNOL and a report, plus a Confluence page."""

    def __init__(self):
        self._docs = {
            "claims/C-1000/fnol.pdf": _FakeDoc(FNOL, "C-1000:fnol"),
            "claims/C-1000/report.pdf": _FakeDoc(ADJUSTER_REPORT, "C-1000:report"),
            "claims/C-1001/fnol.pdf": _FakeDoc(FNOL.replace("C-1000", "C-1001"), "C-1001:fnol"),
            "confluence/ENG/page.md": _FakeDoc("A page with no claim number.", "ENG:page"),
        }

    def list_objects(self):
        return {k: object() for k in self._docs}

    def fetch(self, _obj):
        raise AssertionError("fetch must be called with the listed object")


class _KeyedSource(_FakeSource):
    def list_objects(self):
        return dict(self._docs)

    def fetch(self, doc):
        return doc


def test_build_skips_non_claims_prefixes():
    built, stats = GoldSetBuilder(_KeyedSource(), limit=100).build()
    assert stats.documents_scanned == 3  # the confluence page is not scanned
    assert {i.claim for i in built} == {"C-1000", "C-1001"}


def test_each_claim_field_appears_once_across_documents():
    """The FNOL and the report both state the reserve; it must be asked once."""
    built, _ = GoldSetBuilder(_KeyedSource(), limit=100).build()
    pairs = [(i.claim, i.field_name) for i in built]
    assert len(pairs) == len(set(pairs))


def test_sample_is_deterministic_for_a_seed():
    a, _ = GoldSetBuilder(_KeyedSource(), limit=5, seed=7).build()
    b, _ = GoldSetBuilder(_KeyedSource(), limit=5, seed=7).build()
    assert [i.question for i in a] == [i.question for i in b]


def test_sample_is_stratified_across_fields():
    """A small sample must not be all one field, or rare fields never get tested."""
    built, _ = GoldSetBuilder(_KeyedSource(), limit=6, seed=1).build()
    assert len({i.field_name for i in built}) >= 3


def test_sample_respects_the_limit():
    built, stats = GoldSetBuilder(_KeyedSource(), limit=4).build()
    assert len(built) == 4
    assert stats.items_sampled == 4
    assert stats.items_built > 4


def test_gold_item_round_trips_to_dict():
    item = GoldItem(question="q", reference="r", claim="C-1", field_name="reserve", source_id="s")
    assert item.to_dict()["reference"] == "r"

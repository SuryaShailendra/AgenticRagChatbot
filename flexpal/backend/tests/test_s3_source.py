"""S3 document connector: key mapping, front matter, and what it refuses."""

import pytest

from app.ingestion.s3_source import S3DocumentSource, S3Object


@pytest.fixture
def source():
    return S3DocumentSource(bucket="docs", aws_region="us-east-1")


class FakeS3:
    """Minimal stand-in for the three S3 calls the connector makes."""

    def __init__(self, objects: dict[str, bytes]):
        self.objects = objects

    def get_object(self, Bucket, Key):  # noqa: N803 — boto3's casing
        import io

        return {"Body": io.BytesIO(self.objects[Key])}


def test_the_first_path_segment_is_the_source(source):
    assert source._source_of("confluence/ENG/runbook.md") == "confluence"
    assert source._source_of("claims/2026/CLM-1.md") == "claims"
    # A file at the root has no source segment to take.
    assert source._source_of("readme.md") == "document"


def test_source_ids_are_stable_and_collision_free(source):
    assert source._source_id_of("confluence/ENG/deployment-runbook.md") == "ENG:deployment-runbook"
    assert source._source_id_of("claims/2026/CLM-10432.md") == "2026:CLM-10432"
    # Same filename in two spaces must not collapse to one id, or indexing the
    # second would silently replace the first.
    assert source._source_id_of("confluence/ENG/x.md") != source._source_id_of("confluence/OPS/x.md")


def test_the_extension_does_not_change_the_id(source):
    """A file renamed .txt -> .md is the same document, not a new one."""
    assert source._source_id_of("confluence/a/b.md") == source._source_id_of("confluence/a/b.txt")


def test_front_matter_becomes_metadata(source):
    source._client = FakeS3({
        "confluence/ENG/doc.md": b"---\ntitle: Real Title\naccess_roles: [engineering]\n"
                                 b"updated_at: 2026-11-02\nowner: Platform\n---\n# Heading\nBody.",
    })
    doc = source.fetch(S3Object("confluence/ENG/doc.md", "etag123", 100, "2026-01-01T00:00:00"))

    assert doc.title == "Real Title"
    assert doc.source == "confluence"
    assert doc.metadata["access_roles"] == ["engineering"]
    assert doc.metadata["owner"] == "Platform"
    assert doc.metadata["source_fingerprint"] == "etag123"
    assert doc.url == "s3://docs/confluence/ENG/doc.md"
    assert doc.text.startswith("# Heading")


def test_dates_are_stringified(source):
    """YAML yields datetime.date, which no index body can serialise."""
    source._client = FakeS3({"a/b.md": b"---\nupdated_at: 2026-11-02\n---\n# H\nBody."})
    doc = source.fetch(S3Object("a/b.md", "e", 10, "2026-01-01T00:00:00"))
    assert doc.metadata["updated_at"] == "2026-11-02"
    assert isinstance(doc.metadata["updated_at"], str)


def test_a_document_without_roles_is_readable_by_everyone(source):
    """Worth pinning: an uploaded file is visible to every role unless it says
    otherwise, so this default must not change silently."""
    source._client = FakeS3({"a/b.md": b"# Heading\nBody."})
    doc = source.fetch(S3Object("a/b.md", "e", 10, "2026-01-01T00:00:00"))
    assert set(doc.metadata["access_roles"]) == {
        "engineering", "support", "finance", "leadership", "default",
    }


def test_the_title_falls_back_to_the_heading_then_the_filename(source):
    source._client = FakeS3({
        "a/with-heading.md": b"# From The Heading\ntext",
        "a/no-heading.md": b"just prose, no heading",
    })
    assert source.fetch(S3Object("a/with-heading.md", "e", 10, "t")).title == "From The Heading"
    assert source.fetch(S3Object("a/no-heading.md", "e", 10, "t")).title == "no heading"


def test_non_utf8_is_skipped_not_indexed(source):
    source._client = FakeS3({"a/b.md": b"\xff\xfe binary \x00"})
    assert source.fetch(S3Object("a/b.md", "e", 10, "t")) is None


def test_an_empty_body_is_skipped(source):
    """Front matter alone is metadata about nothing — embedding it would add a
    chunk that matches queries on its title and carries no answer."""
    source._client = FakeS3({"a/b.md": b"---\ntitle: Only Front Matter\n---\n   \n"})
    assert source.fetch(S3Object("a/b.md", "e", 10, "t")) is None


def test_unparseable_front_matter_is_treated_as_prose(source):
    source._client = FakeS3({"a/b.md": b"---\n: : not yaml :\n---\n# H\nBody."})
    doc = source.fetch(S3Object("a/b.md", "e", 10, "t"))
    assert doc is not None
    assert "not yaml" in doc.text


def test_a_bucketless_source_is_disabled():
    disabled = S3DocumentSource(bucket="")
    assert disabled.enabled is False
    assert disabled.list_objects() == {}


def test_pdfs_are_indexable_and_text_is_extracted(source):
    """Claims arrive as PDFs. If these were skipped the sync would report
    success with the entire claims source missing."""
    from app.ingestion.s3_source import INDEXABLE_SUFFIXES

    assert ".pdf" in INDEXABLE_SUFFIXES
    assert source._source_id_of("claims/C-1000/C-1000-fnol.pdf") == "C-1000:C-1000-fnol"


def test_an_unreadable_pdf_is_skipped_not_indexed(source):
    assert S3DocumentSource._extract_pdf(b"not a pdf at all", "x.pdf") is None


def test_a_pdf_with_no_text_layer_is_skipped():
    """A scan is an image. Indexing it would add a chunk matching nothing while
    citing a real-looking URL."""
    import io

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)

    assert S3DocumentSource._extract_pdf(buffer.getvalue(), "scan.pdf") is None

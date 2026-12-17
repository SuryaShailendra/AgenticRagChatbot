"""S3 document connector.

Reads real documents out of an S3 prefix and hands them over in the same shape
the Confluence and Jira connectors would. This is a genuine source, not a
simulation: whatever is uploaded to the bucket is what gets indexed.

Layout. The first path segment is the source system, which is what makes
`source_filter` on /api/chat and /api/search work:

    s3://<bucket>/confluence/ENG/deployment-runbook.md
    s3://<bucket>/claims/2026/CLM-10432.md
    s3://<bucket>/policies/retention.md
                 ^^^^^^^^^^ source      ^^^^^^^^^^^^^ source_id derives from the key

Front matter is optional. A document may open with a YAML block, and anything in
it becomes metadata -- which is how a file declares who may read it:

    ---
    title: Deployment runbook
    access_roles: [engineering, support]
    updated_at: 2026-11-02
    ---

Without `access_roles` a document is readable by every role. That default is
deliberate and worth knowing: an uploaded file is visible to everyone unless it
says otherwise, so anything sensitive must carry the field.
"""

import logging
import re
from dataclasses import dataclass

from app.ingestion.corpus_simulator import SourceDocument

logger = logging.getLogger(__name__)

TEXT_SUFFIXES = (".md", ".markdown", ".txt", ".rst", ".adoc", ".csv", ".json", ".html")

# Extracted rather than decoded. Real claim files are PDFs -- FNOLs, adjuster
# reports, settlement letters -- so skipping them would leave the whole claims
# source unindexed while the sync reported success.
PDF_SUFFIXES = (".pdf",)

INDEXABLE_SUFFIXES = TEXT_SUFFIXES + PDF_SUFFIXES

# A PDF whose text layer is this short is a scan, not a document: the bytes are
# an image and the real content needs OCR, which is out of scope here. Indexing
# it anyway would add a chunk that matches nothing and cites a real-looking URL.
MIN_PDF_CHARS = 50

FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)

# Guards a single oversized object from exhausting the task's memory: a 512 MiB
# log file dumped into the bucket would otherwise be read whole.
MAX_BYTES = 5 * 1024 * 1024


def _primitive(value):
    """A value safe to put in chunk metadata: str, int, float, bool or a list of those."""
    if isinstance(value, bool) or isinstance(value, (int, float)) or value is None:
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return [_primitive(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _primitive(v) for k, v in value.items()}
    # dates, times and anything else exotic
    return str(value)


@dataclass
class S3Object:
    key: str
    etag: str
    size: int
    last_modified: str


class S3DocumentSource:
    def __init__(
        self,
        bucket: str,
        prefix: str = "",
        aws_region: str = "us-east-1",
        max_bytes: int = MAX_BYTES,
    ):
        self.bucket = bucket
        self.prefix = prefix.lstrip("/")
        self.max_bytes = max_bytes
        self.enabled = bool(bucket)
        self._aws_region = aws_region
        self._client = None

    def _s3(self):
        if self._client is None:
            import boto3

            self._client = boto3.client("s3", region_name=self._aws_region)
        return self._client

    def list_objects(self) -> dict[str, S3Object]:
        """Every indexable object under the prefix, keyed by its S3 key.

        Listing is cheap next to embedding, so the job lists everything on each
        run rather than tracking a watermark -- that is what lets it notice
        deletions, which a watermark cannot see.
        """
        if not self.enabled:
            return {}

        found: dict[str, S3Object] = {}
        paginator = self._s3().get_paginator("list_objects_v2")

        for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix):
            for item in page.get("Contents", []):
                key = item["Key"]
                if key.endswith("/") or item["Size"] == 0:
                    continue
                if not key.lower().endswith(INDEXABLE_SUFFIXES):
                    logger.info("Skipping %s: not a text document", key)
                    continue
                if item["Size"] > self.max_bytes:
                    logger.warning(
                        "Skipping %s: %d bytes exceeds the %d byte limit",
                        key, item["Size"], self.max_bytes,
                    )
                    continue
                found[key] = S3Object(
                    key=key,
                    # Quoted by the API; the quotes are not part of the value.
                    etag=item["ETag"].strip('"'),
                    size=item["Size"],
                    last_modified=item["LastModified"].isoformat(),
                )
        return found

    def fetch(self, obj: S3Object) -> SourceDocument | None:
        """Read one object and parse it into a SourceDocument."""
        response = self._s3().get_object(Bucket=self.bucket, Key=obj.key)
        raw = response["Body"].read()

        if obj.key.lower().endswith(PDF_SUFFIXES):
            text = self._extract_pdf(raw, obj.key)
            if text is None:
                return None
        else:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                logger.warning("Skipping %s: not valid UTF-8", obj.key)
                return None

        metadata, body = self._split_front_matter(text)
        if not body.strip():
            logger.warning("Skipping %s: no body after front matter", obj.key)
            return None

        source = self._source_of(obj.key)
        source_id = self._source_id_of(obj.key)

        resolved = {
            "source": source,
            "source_id": source_id,
            # Drives incremental sync and deletion detection.
            "source_fingerprint": obj.etag,
            "s3_key": obj.key,
            "updated_at": metadata.pop("updated_at", obj.last_modified),
            "access_roles": self._roles_of(metadata.pop("access_roles", None)),
            **metadata,
        }

        return SourceDocument(
            source=source,
            source_id=source_id,
            title=str(resolved.pop("title", None) or self._title_of(obj.key, body)),
            text=body.strip(),
            url=f"s3://{self.bucket}/{obj.key}",
            metadata=resolved,
        )

    @staticmethod
    def _extract_pdf(raw: bytes, key: str) -> str | None:
        """Text layer of a PDF, or None if there is not enough of one."""
        import io

        from pypdf import PdfReader

        try:
            reader = PdfReader(io.BytesIO(raw))
            pages = [page.extract_text() or "" for page in reader.pages]
        except Exception as exc:  # noqa: BLE001 — one unreadable PDF is not fatal
            logger.warning("Skipping %s: could not read the PDF (%s)", key, exc)
            return None

        text = "\n\n".join(page.strip() for page in pages if page.strip())
        if len(text) < MIN_PDF_CHARS:
            logger.warning(
                "Skipping %s: %d characters of text layer, likely a scan needing OCR",
                key, len(text),
            )
            return None
        return text

    # --- parsing -----------------------------------------------------------

    @staticmethod
    def _split_front_matter(text: str) -> tuple[dict, str]:
        match = FRONT_MATTER_RE.match(text)
        if not match:
            return {}, text

        import yaml

        try:
            parsed = yaml.safe_load(match.group(1)) or {}
        except yaml.YAMLError:
            logger.warning("Unreadable front matter, treating the file as plain text")
            return {}, text

        if not isinstance(parsed, dict):
            return {}, text

        # YAML turns `updated_at: 2026-11-02` into a datetime.date, which neither
        # the local index's JSON file nor an OpenSearch bulk body can serialise.
        # Coerce anything that is not already a JSON primitive.
        return {key: _primitive(value) for key, value in parsed.items()}, text[match.end():]

    @staticmethod
    def _source_of(key: str) -> str:
        """First path segment, or "document" for a file at the root."""
        head, _, tail = key.partition("/")
        return head if tail else "document"

    @staticmethod
    def _source_id_of(key: str) -> str:
        """Stable id from the key, so the same file always maps to the same doc.

        The key itself, minus the leading source segment and the extension. It
        must be stable: a changing id would orphan the previous chunks rather
        than replace them, leaving both versions retrievable.
        """
        _, _, rest = key.partition("/")
        path = rest or key
        for suffix in INDEXABLE_SUFFIXES:
            if path.lower().endswith(suffix):
                path = path[: -len(suffix)]
                break
        return path.strip("/").replace("/", ":") or key

    @staticmethod
    def _roles_of(value) -> list[str]:
        """Normalise access_roles. Absent means readable by every role."""
        if value is None:
            return ["engineering", "support", "finance", "leadership", "default"]
        if isinstance(value, str):
            return [role.strip() for role in value.split(",") if role.strip()]
        return [str(role).strip() for role in value if str(role).strip()]

    @staticmethod
    def _title_of(key: str, body: str) -> str:
        """First markdown heading, else the filename made readable."""
        for line in body.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                return stripped.lstrip("#").strip()
            if stripped:
                break
        name = key.rsplit("/", 1)[-1]
        for suffix in INDEXABLE_SUFFIXES:
            if name.lower().endswith(suffix):
                name = name[: -len(suffix)]
                break
        return name.replace("-", " ").replace("_", " ").strip() or key

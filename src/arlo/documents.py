"""
The one document format every connector produces.

A Document is clean Markdown plus metadata. Its identity is stable: the source
system plus that system's own ID for it (a Jira key, a Confluence page ID, a
file path in a repo, a Drive file ID, an upload ID). The content hash decides
whether a document changed since the last sync.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

# Lifecycle states of the content (Part 1.2 of the plan).
LIFECYCLES = ("released", "deprecated", "removed", "planned")


@dataclass
class Document:
    # Identity: "<system>:<native id>", e.g. "github:arangodb/docs-hugo:site/content/arangodb/3.12/aql/x.md"
    doc_id: str
    source: str  # name of the source in the registry
    title: str
    body: str  # clean Markdown, without the metadata header
    category: str  # AutoGraph category (one per product/version), e.g. "arangodb312"
    url: str = ""  # where a person can read it (used for citations)
    product: str = ""  # arangodb, cdp, ecosystem, amp, internal, roadmap ...
    version: str = ""  # "3.12", "4.x", "" when unversioned
    lifecycle: str = "released"
    last_modified: str = ""  # ISO 8601, from the source system
    section: str = ""  # e.g. "aql/functions"
    internal: bool = False
    tags: list[str] = field(default_factory=list)
    # Extra metadata from the source (Jira status, target release, ...). Strings only.
    extra: dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------------ derived
    @property
    def content_hash(self) -> str:
        """Hash of what gets loaded: the text as rendered, which includes key metadata."""
        return hashlib.sha256(self.render().encode("utf-8")).hexdigest()

    @property
    def file_name(self) -> str:
        """The file name used in the corpus folder and in the platform's File Manager."""
        return file_name_for(self.doc_id, self.title)

    def header_lines(self) -> list[str]:
        """
        Metadata written at the top of the text.

        The LLM reads these, so answers can name the version, say whether
        something is planned or removed, and say how fresh the source is.
        """
        lines = [f"# {self.title}", ""]
        facts = []
        if self.product:
            facts.append(f"Product: {PRODUCT_LABELS.get(self.product, self.product)}")
        if self.version:
            facts.append(f"Version: {self.version}")
        if self.lifecycle and self.lifecycle != "released":
            facts.append(f"Lifecycle: {self.lifecycle}")
        if self.internal:
            facts.append("Internal: yes (Arango employees only)")
        for key, value in self.extra.items():
            if value and not key.startswith("_"):  # "_" keys are bookkeeping, not content
                facts.append(f"{key}: {value}")
        if self.last_modified:
            facts.append(f"Last updated: {self.last_modified[:10]}")
        if self.url:
            facts.append(f"Source: {self.url}")
        if facts:
            lines.append(" | ".join(facts))
            lines.append("")
        return lines

    def render(self) -> str:
        return "\n".join(self.header_lines()) + "\n" + self.body.strip() + "\n"

    def metadata(self) -> dict:
        data = asdict(self)
        data.pop("body")
        data["hash"] = self.content_hash
        data["file_name"] = self.file_name
        return data

    @classmethod
    def from_metadata(cls, meta: dict, body: str) -> "Document":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        kwargs = {k: v for k, v in meta.items() if k in known and k != "body"}
        return cls(body=body, **kwargs)


PRODUCT_LABELS = {
    "arangodb": "ArangoDB",
    "cdp": "Arango Contextual Data Platform",
    "ecosystem": "Arango drivers, SDKs and integrations",
    "amp": "Arango Managed Platform (AMP)",
    "internal": "Arango internal",
    "roadmap": "Arango roadmap",
}


# ---------------------------------------------------------------------------- names
def slugify(text: str, max_length: int = 80) -> str:
    text = re.sub(r"\.(md|markdown|html?|txt|pdf|docx)$", "", text, flags=re.I)
    text = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return text[:max_length].strip("-") or "doc"


def file_name_for(doc_id: str, title: str = "") -> str:
    """
    A deterministic, unique, filesystem- and File-Manager-safe file name.

    The readable part comes from the native ID (its last path segments), the
    hash suffix guarantees uniqueness.
    """
    native = doc_id.split(":", 1)[-1]
    tail = "-".join([p for p in re.split(r"[/:]", native) if p][-4:]) or title
    digest = hashlib.sha1(doc_id.encode("utf-8")).hexdigest()[:10]
    return f"{slugify(tail, 90)}-{digest}.md"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------------------- text helpers
def html_to_markdown(html: str, base_url: str = "") -> tuple[str, str]:
    """
    Turn an HTML page into (title, Markdown), keeping only the main content.
    """
    from bs4 import BeautifulSoup
    from markdownify import markdownify

    soup = BeautifulSoup(html, "html.parser")
    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    h1 = soup.find("h1")
    if h1 and h1.get_text(strip=True):
        title = h1.get_text(strip=True)
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg"]):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.find(attrs={"role": "main"}) or soup.body or soup
    markdown = markdownify(str(main), heading_style="ATX", strip=["img"])
    return title, tidy_markdown(markdown)


def tidy_markdown(text: str) -> str:
    text = text.replace("\r\n", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"


def pdf_to_text(path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    pages = [(page.extract_text() or "").strip() for page in reader.pages]
    return tidy_markdown("\n\n".join(p for p in pages if p))


def docx_to_markdown(path) -> str:
    import docx  # python-docx

    document = docx.Document(str(path))
    out = []
    for para in document.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style = (para.style.name or "").lower() if para.style is not None else ""
        if style.startswith("heading"):
            level = re.sub(r"\D", "", style) or "2"
            out.append(f"{'#' * min(int(level) + 1, 6)} {text}")
        elif "list" in style:
            out.append(f"- {text}")
        else:
            out.append(text)
    for table in document.tables:
        rows = [[cell.text.strip().replace("\n", " ") for cell in row.cells] for row in table.rows]
        if rows:
            out.append("| " + " | ".join(rows[0]) + " |")
            out.append("|" + "---|" * len(rows[0]))
            out.extend("| " + " | ".join(r) + " |" for r in rows[1:])
    return tidy_markdown("\n\n".join(out))


def file_to_markdown(path) -> tuple[str, str]:
    """(title, Markdown) for a local file: .md, .txt, .html, .pdf or .docx."""
    from pathlib import Path

    path = Path(path)
    suffix = path.suffix.lower()
    title = path.stem.replace("_", " ").replace("-", " ").strip()
    if suffix in (".md", ".markdown", ".txt"):
        text = path.read_text(encoding="utf-8", errors="replace")
        meta, body = split_front_matter(text)
        title = str(meta.get("title") or first_heading(body) or title)
        return title, tidy_markdown(body)
    if suffix in (".html", ".htm"):
        page_title, body = html_to_markdown(path.read_text(encoding="utf-8", errors="replace"))
        return page_title or title, body
    if suffix == ".pdf":
        return title, pdf_to_text(path)
    if suffix == ".docx":
        body = docx_to_markdown(path)
        return first_heading(body) or title, body
    raise ValueError(f"Unsupported file type: {path.name}")


SUPPORTED_FILE_TYPES = (".md", ".markdown", ".txt", ".html", ".htm", ".pdf", ".docx")


def split_front_matter(text: str) -> tuple[dict, str]:
    """YAML front matter (--- ... ---) and the rest of the text."""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            import yaml

            try:
                meta = yaml.safe_load(text[3:end]) or {}
            except yaml.YAMLError:
                meta = {}
            rest = text[end + 4 :]
            return (meta if isinstance(meta, dict) else {}), rest.lstrip("\n")
    return {}, text


def first_heading(text: str) -> str:
    match = re.search(r"^#{1,3}\s+(.+)$", text, flags=re.M)
    return match.group(1).strip() if match else ""


# ---------------------------------------------------------------------------- similarity
def _stable_hash(text: str) -> int:
    # Python's hash() is randomised per process; signatures are stored, so use a stable one.
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "big")


def shingles(text: str, size: int = 5) -> set[int]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    if len(words) < size:
        return {_stable_hash(" ".join(words))} if words else set()
    return {_stable_hash(" ".join(words[i : i + size])) for i in range(len(words) - size + 1)}


SKETCH_SIZE = 128


def sketch(text: str, k: int = SKETCH_SIZE) -> list[int]:
    """
    A bottom-k sketch: the k smallest shingle hashes. Estimates the Jaccard
    similarity of two texts' word 5-grams; fast enough for thousands of documents.
    """
    return sorted(shingles(text))[:k]


def sketch_similarity(a: list[int], b: list[int], k: int = SKETCH_SIZE) -> float:
    if not a or not b:
        return 0.0
    set_a, set_b = set(a), set(b)
    union_bottom = sorted(set_a | set_b)[:k]
    both = sum(1 for h in union_bottom if h in set_a and h in set_b)
    return both / len(union_bottom)

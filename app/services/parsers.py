import csv
import io
import json
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class FAQPair:
    question: str
    answer: str


def parse_txt_bytes(data: bytes) -> str:
    """Decode UTF-8 (with latin-1 fallback) plain text or markdown uploads."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1", errors="replace")
    return text.replace("\x00", "").strip()


def parse_pdf_bytes(data: bytes) -> str:
    """Extract text from PDF bytes using pypdf."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError("PDF parsing requires the 'pypdf' package.") from exc

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise ValueError("Encrypted PDFs are not supported.")

    pages_text: list[str] = []
    for page in reader.pages:
        extracted = page.extract_text() or ""
        if extracted.strip():
            pages_text.append(extracted.strip())
    return "\n\n".join(pages_text).replace("\x00", "").strip()


_QA_BLOCK_RE = re.compile(
    r"(?:^|\n)\s*(?:Q|Question)\s*[:\-]\s*(.+?)\s*\n\s*(?:A|Answer)\s*[:\-]\s*(.+?)(?=(?:\n\s*(?:Q|Question)\s*[:\-])|\Z)",
    re.IGNORECASE | re.DOTALL,
)


def parse_faq_bytes(data: bytes, filename: str = "") -> list[FAQPair]:
    """Parse FAQ uploads from JSON, CSV, or plain-text 'Q: ... / A: ...' format."""
    raw = parse_txt_bytes(data)
    if not raw:
        return []

    lower_name = filename.lower()

    # 1. JSON array of {question, answer} (or {q, a})
    if lower_name.endswith(".json") or raw.startswith("[") or raw.startswith("{"):
        parsed = json.loads(raw)
        items = parsed if isinstance(parsed, list) else parsed.get("faqs") or parsed.get("items") or []
        pairs: list[FAQPair] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            q = str(item.get("question") or item.get("q") or "").strip()
            a = str(item.get("answer") or item.get("a") or "").strip()
            if q and a:
                pairs.append(FAQPair(question=q, answer=a))
        return pairs

    # 2. CSV with question/answer columns
    if lower_name.endswith(".csv"):
        reader = csv.DictReader(io.StringIO(raw))
        pairs = []
        for row in reader:
            norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            q = norm.get("question") or norm.get("q") or ""
            a = norm.get("answer") or norm.get("a") or ""
            if q and a:
                pairs.append(FAQPair(question=q, answer=a))
        return pairs

    # 3. Plain-text Q: / A: blocks
    pairs = []
    for match in _QA_BLOCK_RE.finditer(raw):
        q = " ".join(match.group(1).split())
        a = " ".join(match.group(2).split())
        if q and a:
            pairs.append(FAQPair(question=q, answer=a))
    return pairs


def format_faq_pairs_as_text(pairs: list[FAQPair]) -> str:
    return "\n\n".join(f"Q: {p.question}\nA: {p.answer}" for p in pairs)

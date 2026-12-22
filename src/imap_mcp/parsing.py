"""MIME parsing: headers, readable body text, attachment listing and text extraction."""

from __future__ import annotations

import email
import email.policy
import io
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.utils import getaddresses, parsedate_to_datetime

import html2text
from pypdf import PdfReader

log = logging.getLogger(__name__)

TEXT_ATTACHMENT_TYPES = {
    "text/plain",
    "text/csv",
    "text/markdown",
    "text/html",
    "text/calendar",
    "application/json",
    "application/xml",
    "text/xml",
    "application/csv",
}
PDF_TYPES = {"application/pdf", "application/x-pdf"}

# Links around images only, e.g. tracking pixels and social media icons.
_EMPTY_LINK = re.compile(r"\[\s*\]\([^()\n]*\)")
# Lines of whitespace and invisible characters, which newsletters use to pad the preview text.
_BLANK_LINES = re.compile(r"\n(?:[\s\u00ad\u034f\u200b-\u200f\u2060\ufeff]*\n)+")


def parse_bytes(raw: bytes) -> EmailMessage:
    """Parse a raw message."""
    return email.message_from_bytes(raw, policy=email.policy.default)


def decode_mime_words(value: str | bytes | None) -> str:
    """Decode RFC 2047 encoded words; tolerant towards broken input."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def addresses(value: str | None) -> list[str]:
    """Split an address header into `Name <address>` entries."""
    if not value:
        return []
    result = []
    for raw_name, addr in getaddresses([str(value)]):
        name = decode_mime_words(raw_name)
        result.append(f"{name} <{addr}>" if name else addr)
    return result


def iso_date(value: str | datetime | None) -> str | None:
    """Format as ISO 8601 in UTC, so that dates from different time zones sort and compare as text."""
    if value is None:
        return None
    try:
        if isinstance(value, str):
            value = parsedate_to_datetime(value)
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()
    except TypeError, ValueError, OverflowError:
        return None


def html_to_text(html: str) -> str:
    """Convert HTML to Markdown-like text without layout noise."""
    converter = html2text.HTML2Text()
    converter.body_width = 0
    converter.ignore_images = True
    converter.ignore_emphasis = False
    converter.unicode_snob = True
    text = _EMPTY_LINK.sub("", converter.handle(html))
    return _BLANK_LINES.sub("\n\n", f"\n{text}\n").strip()


def truncate(text: str, max_chars: int) -> tuple[str, bool]:
    """Return (text, whether it was cut)."""
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars] + "\n[… truncated]", True


def _decoded_payload(part: Message) -> bytes:
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) else b""


def _children(msg: Message) -> list[Message]:
    payload = msg.get_payload()
    return [child for child in payload if isinstance(child, Message)] if isinstance(payload, list) else []


def _decode_text(part: Message) -> str:
    payload = _decoded_payload(part)
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class Part:
    """A leaf MIME part with its IMAP-style section number (e.g. '2' or '1.2')."""

    section: str
    message: Message

    @property
    def content_type(self) -> str:
        """MIME type in lower case."""
        return self.message.get_content_type()

    @property
    def filename(self) -> str | None:
        """Decoded file name, if there is one."""
        name = self.message.get_filename()
        return decode_mime_words(name) if name else None

    @property
    def is_attachment(self) -> bool:
        """Whether the part is listed as an attachment instead of being shown as body text."""
        disposition = (self.message.get_content_disposition() or "").lower()
        if disposition == "attachment":
            return True
        if disposition == "inline" and self.filename:
            return not self.content_type.startswith("text/")
        return bool(self.filename) or not (
            self.content_type.startswith("text/") or self.content_type.startswith("multipart/")
        )

    def size(self) -> int:
        """Size of the decoded content in bytes."""
        return len(self.payload())

    def payload(self) -> bytes:
        """Return the decoded content."""
        if self.content_type == "message/rfc822":
            inner = _children(self.message)
            return inner[0].as_bytes() if inner else b""
        return _decoded_payload(self.message)


def walk_parts(msg: Message) -> Iterator[Part]:
    """Yield leaf parts numbered like IMAP body sections (RFC 3501, 6.4.5)."""
    yield from _walk(msg, "")


def _walk(msg: Message, prefix: str) -> Iterator[Part]:
    if msg.is_multipart():
        for index, child in enumerate(_children(msg), start=1):
            section = f"{prefix}.{index}" if prefix else str(index)
            if child.is_multipart() and child.get_content_type() != "message/rfc822":
                yield from _walk(child, section)
            else:
                yield Part(section, child)
    else:
        yield Part(prefix or "1", msg)


def body_text(msg: Message) -> tuple[str, str]:
    """Return (text, source) where source is 'text/plain', 'text/html' or 'none'."""
    texts = _body_texts(msg)
    if not texts:
        return "", "none"
    source = "text/html" if any(kind == "text/html" for _, kind in texts) else "text/plain"
    return "\n\n".join(text for text, _ in texts), source


def _body_texts(msg: Message) -> list[tuple[str, str]]:
    """Collect the non-empty (text, content type) blocks in reading order."""
    if msg.is_multipart() and msg.get_content_type() != "message/rfc822":
        variants = [texts for child in _children(msg) if (texts := _body_texts(child))]
        if msg.get_content_type() == "multipart/alternative":
            # The same content in several formats: prefer plain text.
            variants.sort(key=lambda texts: any(kind == "text/html" for _, kind in texts))
            variants = variants[:1]
        return [text for texts in variants for text in texts]
    kind = msg.get_content_type()
    if kind not in {"text/plain", "text/html"} or Part("", msg).is_attachment:
        return []
    text = _decode_text(msg)
    text = html_to_text(text) if kind == "text/html" else text.strip()
    return [(text, kind)] if text else []


def attachments(msg: Message) -> list[dict]:
    """List the attachments with the part number get_attachment expects."""
    return [
        {
            "part": part.section,
            "filename": part.filename,
            "content_type": part.content_type,
            "size": part.size(),
        }
        for part in walk_parts(msg)
        if part.is_attachment
    ]


def find_part(msg: Message, section: str) -> Part | None:
    """Find a leaf part by its section number."""
    for part in walk_parts(msg):
        if part.section == section:
            return part
    return None


def headers(msg: Message) -> dict:
    """Return the headers shown to the LLM."""
    return {
        "from": addresses(msg.get("From")),
        "to": addresses(msg.get("To")),
        "cc": addresses(msg.get("Cc")),
        "reply_to": addresses(msg.get("Reply-To")),
        "subject": decode_mime_words(msg.get("Subject")),
        "date": iso_date(msg.get("Date")),
        "message_id": (msg.get("Message-ID") or "").strip() or None,
    }


def _searchable(message_id: str) -> bool:
    return message_id.isascii() and message_id.isprintable()


def message_id(msg: Message) -> str:
    """Return the Message-ID, or "" if it is missing or cannot be used in an IMAP search."""
    value = (msg.get("Message-ID") or "").strip()
    return value if _searchable(value) else ""


def thread_ids(msg: Message) -> list[str]:
    """Message-IDs referenced by this message (References + In-Reply-To), oldest first."""
    ids: list[str] = []
    for header in ("References", "In-Reply-To"):
        for token in str(msg.get(header) or "").split():
            if token.startswith("<") and token.endswith(">") and _searchable(token) and token not in ids:
                ids.append(token)
    return ids


def extract_attachment_text(part: Part, max_chars: int) -> tuple[str | None, str]:
    """Return (text, note). Text is None when the type is not supported for extraction."""
    content_type = part.content_type
    payload = part.payload()
    filename = (part.filename or "").lower()
    if content_type in PDF_TYPES or filename.endswith(".pdf"):
        return _pdf_text(payload, max_chars)
    if content_type == "message/rfc822":
        inner = parse_bytes(payload)
        meta = headers(inner)
        text, _ = body_text(inner)
        head = f"From: {', '.join(meta['from'])}\nSubject: {meta['subject']}\nDate: {meta['date']}\n\n"
        text, cut = truncate(head + text, max_chars)
        return text, "truncated" if cut else "complete"
    if content_type in TEXT_ATTACHMENT_TYPES or filename.endswith((".txt", ".csv", ".md", ".json", ".xml")):
        text = _decode_text(part.message)
        if content_type == "text/html":
            text = html_to_text(text)
        text, cut = truncate(text, max_chars)
        return text, "truncated" if cut else "complete"
    return None, f"no text extraction for {content_type}"


def _pdf_text(payload: bytes, max_chars: int) -> tuple[str | None, str]:
    try:
        reader = PdfReader(io.BytesIO(payload))
        if reader.is_encrypted:
            return None, "PDF is encrypted"
        chunks: list[str] = []
        total = 0
        for page in reader.pages:
            text = page.extract_text() or ""
            chunks.append(text)
            total += len(text)
            if total > max_chars:
                break
    except Exception as exc:
        log.info("pdf extraction failed error=%s", type(exc).__name__)
        return None, "PDF could not be read"
    text, cut = truncate("\n\n".join(chunks).strip(), max_chars)
    if not text:
        return None, "PDF contains no extractable text (scanned?)"
    return text, "truncated" if cut else "complete"

from email.message import EmailMessage

from imap_mcp import parsing
from tests import mails


def extract(msg: EmailMessage, section: str) -> tuple[str, str]:
    part = parsing.find_part(msg, section)
    assert part is not None
    text, note = parsing.extract_attachment_text(part, 1000)
    return text or "", note


def test_plain_text_with_umlauts():
    msg = parsing.parse_bytes(mails.plain_umlauts())
    meta = parsing.headers(msg)
    assert meta["subject"] == "Prüfung der Bestellung"
    assert meta["from"] == ["Jürgen Müller <juergen@example.com>"]
    assert meta["date"].startswith("2026-03-02T09:00:00")
    body, source = parsing.body_text(msg)
    assert source == "text/plain"
    assert "Grüße aus Köln" in body
    assert parsing.attachments(msg) == []


def test_html_is_converted_to_text():
    body, source = parsing.body_text(parsing.parse_bytes(mails.html_only()))
    assert source == "text/html"
    assert "Neuigkeiten" in body and "**Welt**" in body
    assert "<p>" not in body


def test_attachments_are_listed_with_sections():
    msg = parsing.parse_bytes(mails.with_attachments())
    listed = parsing.attachments(msg)
    assert [(a["part"], a["filename"], a["content_type"]) for a in listed] == [
        ("2", "positionen.csv", "text/csv"),
        ("3", "rechnung.pdf", "application/pdf"),
        ("4", "logo.png", "image/png"),
    ]
    body, _ = parsing.body_text(msg)
    assert body == "Anbei die Rechnung und die Positionen."


def test_attachment_text_extraction():
    msg = parsing.parse_bytes(mails.with_attachments())
    csv_text, note = extract(msg, "2")
    assert "Äpfel;3" in csv_text and note == "complete"
    pdf_text, _ = extract(msg, "3")
    assert "Rechnung Nummer 42" in pdf_text
    png_text, png_note = extract(msg, "4")
    assert not png_text and "image/png" in png_note


def test_encoded_subject():
    meta = parsing.headers(parsing.parse_bytes(mails.encoded_subject()))
    assert meta["subject"] == "Grüße vom Team"


def test_thread_ids():
    third = parsing.parse_bytes(mails.thread()[2])
    assert parsing.thread_ids(third) == ["<t1@example.com>", "<t2@example.com>"]


def test_malformed_message_ids_are_ignored():
    # They cannot be sent in an IMAP search.
    msg = parsing.parse_bytes("Message-ID: <ü@x>\nReferences: <ä@x> <ok@x>\n\nx".encode())
    assert parsing.message_id(msg) == ""
    assert parsing.thread_ids(msg) == ["<ok@x>"]


def test_truncate():
    assert parsing.truncate("abc", 5) == ("abc", False)
    text, cut = parsing.truncate("abcdef", 3)
    assert cut and text.startswith("abc") and "truncated" in text


def test_attached_message_is_a_leaf():
    outer = EmailMessage()
    outer["Subject"] = "Fwd"
    outer.set_content("see attached")
    outer.add_attachment(parsing.parse_bytes(mails.plain_umlauts()))
    msg = parsing.parse_bytes(outer.as_bytes())
    listed = parsing.attachments(msg)
    assert [a["content_type"] for a in listed] == ["message/rfc822"]
    text, _ = extract(msg, listed[0]["part"])
    assert "Prüfung der Bestellung" in text and "Grüße aus Köln" in text


def multipart(subtype: str, *parts: tuple[str, str]) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = "x"
    getattr(msg, f"make_{subtype}")()
    for content_type, text in parts:
        maintype, sub = content_type.split("/")
        part = EmailMessage()
        if maintype == "text":
            part.set_content(text, subtype=sub)
        else:
            part.set_content(text.encode(), maintype=maintype, subtype=sub, disposition="attachment", filename="f")
        msg.attach(part)
    return parsing.parse_bytes(msg.as_bytes())


def test_body_continues_after_an_attachment():
    msg = multipart("mixed", ("text/plain", "before"), ("application/pdf", "x"), ("text/plain", "after"))
    assert parsing.body_text(msg) == ("before\n\nafter", "text/plain")


def test_plain_footer_does_not_replace_html_body():
    msg = multipart("mixed", ("text/html", "<p>The body</p>"), ("text/plain", "List footer"))
    assert parsing.body_text(msg) == ("The body\n\nList footer", "text/html")


def test_alternative_uses_plain_text_only():
    msg = multipart("alternative", ("text/plain", "plain"), ("text/html", "<p>html</p>"))
    assert parsing.body_text(msg) == ("plain", "text/plain")


def test_alternative_with_empty_plain_text_uses_html():
    msg = multipart("alternative", ("text/plain", " "), ("text/html", "<p>html</p>"))
    assert parsing.body_text(msg) == ("html", "text/html")


def test_html_layout_noise_is_removed():
    html = (
        '<a href="https://t.example/pixel"><img src="x"></a><p>&#847;&zwnj;&nbsp;&#847;</p>'
        '<p>Hi</p><br><br><br><br><p>see <a href="https://a.example/b">this</a></p>'
    )
    assert parsing.html_to_text(html) == "Hi\n\nsee [this](https://a.example/b)"


def test_dates_are_utc():
    assert parsing.iso_date("Mon, 02 Mar 2026 09:00:00 -0500") == "2026-03-02T14:00:00+00:00"


def test_date_out_of_range_is_ignored():
    assert parsing.iso_date("Fri, 31 Dec 9999 23:00:00 -0500") is None

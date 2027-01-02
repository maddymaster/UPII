"""Parse .mbox and .eml messages and replace likely sensitive patterns in body text."""

import mailbox
import os
import email
import re
from email.header import decode_header
from typing import Generator, Dict, Any, Optional
from upii.core.logger import logger


# Patterns used for minimisation (no real addresses — placeholders only).
_RE_EMAIL = re.compile(r'[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
_RE_URL = re.compile(r'https?://[^\s<>")\]]+', re.I)

# Passport / national ID / Aadhaar: the label word (optionally followed by
# "number", "no." or "#"), an optional ":", "=" or "#" separator, then the
# value itself. The value must be a 12-digit Aadhaar (optionally grouped 4-4-4)
# or a 6-16 character token of letters and digits, optionally dash-separated
# (AB1234567, 1234-5678), that contains a digit, so prose such as "My passport
# expired." or "Aadhaar mentioned" never matches and nothing after the label
# is swallowed.
_RE_ID_FIELD = re.compile(
    r'\b(passport|national_id|aadhaar)'
    r'(?:\s+(?:number|no\.?|\#))?'
    r'(?:\s*[:=#]\s*|\s+)'
    r'(?:\d{4}[ -]?\d{4}[ -]?\d{4}'
    r'|(?=[A-Z0-9-]{6,16}(?![A-Z0-9-]))(?=[A-Z0-9-]*\d)[A-Z0-9]+(?:-[A-Z0-9]+)*)\b',
    re.I,
)

# Card-like digit runs: 13-19 digits, optionally grouped with single spaces or
# dashes (4-4-4-4 Visa/Mastercard, 4-6-5 Amex, ...). Not preceded by "+" or
# "-", so international phone numbers are left to the phone rule.
_RE_CARD = re.compile(r'(?<![\d+-])\d(?:[ -]?\d){12,18}(?!\d)')

# International phone numbers (+CC prefix), variable-length groups. A "+"
# straight after "ZIP" is the US ZIP+4 code ("ZIP+4 12345-6789"), not a phone.
_RE_PHONE_INTL = re.compile(r'(?<![Zz][Ii][Pp])\+\d{1,3}(?:[- ]\d+)+')

# 7-digit local phone numbers: 8675309, 867-5309, 867 5309. A number right
# after a reference label (invoice, order, version, ID, room, ISBN, account
# no, part number, ZIP, ZIP+4, ref, ticket, PO) is a reference, not a phone,
# and is kept as written.
_RE_PHONE_LOCAL = re.compile(
    r'(?P<label>\b(?:invoice|order|version|id|room|isbn|zip(?:\+4)?|ref|ticket|po'
    r'|account(?:\s+(?:no\.?|number))?|part(?:\s+(?:no\.?|number))?)'
    r'\b[\s:#.]*)?'
    r'(?<![\d.-])\d{3}[- ]?\d{4}(?![\d-])',
    re.I,
)


def _luhn10_check(digits: str) -> bool:
    """Return True if *digits* passes the Luhn (mod-10) check."""
    nums = [int(d) for d in digits]
    # Process right-to-left, doubling every second digit.
    reverse = nums[::-1]
    total = 0
    for i, n in enumerate(reverse):
        if i % 2 == 1:
            d = n * 2
            if d > 9:
                d -= 9
            total += d
        else:
            total += n
    return total % 10 == 0


def _card_replace(m: "re.Match") -> str:
    text = m.group(0)
    digits = re.sub(r'[ -]', '', text)
    if digits == text:
        # An unbroken 13-19 digit run is treated as card-like and always redacted.
        return '[CARD_REDACTED]'
    # A grouped number is redacted only when it passes the Luhn check.
    return '[CARD_REDACTED]' if _luhn10_check(digits) else text


def _redact_id_fields(text: str) -> str:
    """Redact passport / national ID / Aadhaar values; keep the label."""
    return _RE_ID_FIELD.sub(lambda m: f'{m.group(1)}=[REDACTED]', text)


def _phone_local_replace(m: "re.Match") -> str:
    if m.group('label'):
        return m.group(0)
    return '[PHONE_REDACTED]'


def _minimise_sensitive(body: str) -> str:
    """Replace likely sensitive patterns in body text with placeholders.

    Returns a copy of *body* where ID fields, card numbers, phone numbers,
    email addresses and URLs have been replaced so that raw PII never reaches
    durable memory.
    """
    if not body:
        return body
    out = body

    # Passport / ID fields: label kept, value redacted.
    out = _redact_id_fields(out)
    # Card numbers before the phone rules, which match shorter digit runs.
    out = _RE_CARD.sub(_card_replace, out)
    # Phone numbers: international first, then 7-digit local.
    out = _RE_PHONE_INTL.sub('[PHONE_REDACTED]', out)
    out = _RE_PHONE_LOCAL.sub(_phone_local_replace, out)

    # Email addresses (keep sender / receiver fields untouched).
    out = _RE_EMAIL.sub('[EMAIL_REDACTED]', out)
    out = _RE_URL.sub('[URL_REDACTED]', out)
    return out


class EmailConnector:
    """
    Parses email files (.mbox, .eml) and extracts content.
    """

    @staticmethod
    def parse_mbox(file_path: str) -> Generator[Dict[str, Any], None, None]:
        """Parses an MBOX file and yields email data dictionaries."""
        if not os.path.exists(file_path):
            logger.error(f"Mbox file not found: {file_path}")
            return

        try:
            mbox = mailbox.mbox(file_path)
            for message in mbox:
                try:
                    yield EmailConnector._extract_message_data(
                        message, file_path, minimise=True,
                    )
                except Exception as e:
                    logger.warning(f"Failed to parse email message: {e}")
        except Exception as e:
            logger.error(f"Failed to open mbox {file_path}: {e}")

    @staticmethod
    def parse_eml(file_path: str) -> Generator[Dict[str, Any], None, None]:
        """Parse a single .eml file and yield email data dicts."""
        if not os.path.exists(file_path):
            logger.error(f"EML file not found: {file_path}")
            return

        try:
            with open(file_path, "rb") as fh:
                msg = email.message_from_bytes(fh.read())
            yield EmailConnector._extract_message_data(msg, file_path, minimise=True)
        except Exception as e:
            logger.error(f"Failed to parse eml {file_path}: {e}")

    @staticmethod
    def _extract_message_data(
        msg, source_file: str, minimise: bool = False,
    ) -> Dict[str, Any]:
        """Extracts title, sender, date, and body from an email message."""

        def decode_str(s: Optional[str]) -> str:
            if not s:
                return ""
            try:
                decoded_list = decode_header(s)
                return "".join(
                    (
                        t[0].decode(t[1] or "utf-8")
                        if isinstance(t[0], bytes)
                        else t[0]
                    )
                    for t in decoded_list
                )
            except Exception:
                return str(s)

        subject = decode_str(msg.get("subject")) or "No Subject"
        sender = decode_str(msg.get("from")) or "Unknown"
        date = msg.get("date", "")

        # Body extraction (minimised copy for durable content).
        raw_body = EmailConnector._extract_body(msg)

        if minimise:
            body = _minimise_sensitive(raw_body)
        else:
            body = raw_body

        return {
            "title": subject,
            "sender": sender,
            "date": date,
            "content": f"From: {sender}\nDate: {date}\nSubject: {subject}\n\n{body}",
            "source_type": "email",
            # We might want a unique ID for the email if available, else random
            "email_id": msg.get("Message-ID") or "",
            "source_file": source_file,
        }

    @staticmethod
    def _extract_body(msg) -> str:
        """Return decoded body text from *msg*."""
        body = ""
        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()
                content_disposition = str(part.get("Content-Disposition"))

                if content_type == "text/plain" and "attachment" not in content_disposition:
                    try:
                        body += part.get_payload(decode=True).decode(
                            "utf-8", errors="ignore",
                        )
                    except Exception:
                        pass
        else:
            try:
                body = msg.get_payload(decode=True).decode(
                    "utf-8", errors="ignore",
                )
            except Exception:
                pass
        return body

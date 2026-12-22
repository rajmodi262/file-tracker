"""Spot private information in file text (OCR of screenshots, documents, code). Only the KIND is stored -
never the number, key or password itself."""
import os
import re

import extract
from config import category

# Verhoeff checksum: real Aadhaar numbers pass it, random 12-digit numbers mostly don't
_D = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
      [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
      [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
      [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]]
_P = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
      [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
      [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8]]


def _verhoeff(num):
    c = 0
    for i, d in enumerate(reversed(num)):
        c = _D[c][_P[i % 8][int(d)]]
    return c == 0


def _luhn(num):
    total, alt = 0, False
    for d in reversed(num):
        n = int(d)
        if alt:
            n = n * 2 - 9 if n > 4 else n * 2
        total, alt = total + n, not alt
    return total % 10 == 0


SECRETS = [   # found in code and config too
    ('api key', re.compile(r'\b(sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|ghp_[A-Za-z0-9]{36}|'
                           r'github_pat_[A-Za-z0-9_]{40,}|xox[abpr]-[A-Za-z0-9-]{10,}|hf_[A-Za-z0-9]{30,}|gsk_[A-Za-z0-9]{40,})')),
    ('private key', re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----')),
    # a password written out literally: password = "abc123" / password: 'abc123' (not form fields or env lookups)
    ('password', re.compile(r'(?i)\b(?:password|passwd|pwd)\b\s*[:=]\s*["\'](?!\*{3}|x{3}|your|<|\{|\$|change|example|password|test)'
                            r'[^\s"\']{4,}["\']')),
    ('connection string', re.compile(r'(?i)\b(?:mongodb(?:\+srv)?|postgres(?:ql)?|mysql|redis)://[^\s:/@]+:[^\s@]{3,}@')),
]
PERSONAL = [  # only looked for in documents and screenshots
    ('pan card', re.compile(r'\b[A-Z]{3}[PCHFATBLJG][A-Z]\d{4}[A-Z]\b')),
    ('ifsc / bank', re.compile(r'(?i)\b[A-Z]{4}0[A-Z0-9]{6}\b(?=.{0,80}(?:a/?c|account))|(?:account\s*(?:no|number)\.?\s*[:\-]?\s*\d{9,18})')),
    ('otp', re.compile(r'(?i)\b(?:otp|one[- ]time password|verification code)\b[^0-9]{0,25}\d{4,8}\b')),
    ('upi id', re.compile(r'\b[\w.-]{3,}@(?:okaxis|okhdfcbank|okicici|oksbi|ybl|ibl|axl|paytm|apl|upi)\b')),
    ('passport', re.compile(r'(?i)passport[^A-Z0-9]{0,30}\b[A-Z][1-9]\d{6}\b')),
]
NAME_HINTS = [('password', re.compile(r'(?i)password|passwd|credential|secret')),
              ('id document', re.compile(r'(?i)aadha?a?r|pan[ _-]?card|passport|voter[ _-]?id|driving[ _-]?licen')),
              ('bank', re.compile(r'(?i)bank[ _-]?statement|passbook|cheque'))]


def detect(text, personal=True):
    """Kinds of private info in `text` (sorted list, may be empty)."""
    found = set()
    if not text:
        return []
    for kind, rx in SECRETS:
        if rx.search(text):
            found.add(kind)
    if personal:
        for kind, rx in PERSONAL:
            if rx.search(text):
                found.add(kind)
        # numbers only count with a matching word nearby (random 12-16 digit numbers often pass the checksums)
        low = text.lower()
        if re.search(r'aadha?a?r|uidai|government of india|आधार', low):
            for m in re.finditer(r'\b([2-9]\d{3})[ -]?(\d{4})[ -]?(\d{4})\b', text):
                if _verhoeff(''.join(m.groups())):
                    found.add('aadhaar')
                    break
        if re.search(r'\b(card|visa|mastercard|rupay|debit|credit|cvv|expiry|valid thru)\b', low):
            for m in re.finditer(r'\b(?:\d[ -]?){13,19}\b', text):
                digits = re.sub(r'\D', '', m.group(0))
                if 13 <= len(digits) <= 19 and digits[0] in '3456' and _luhn(digits):
                    found.add('card number')
                    break
    return sorted(found)


def from_name(name):
    return [kind for kind, rx in NAME_HINTS if rx.search(name)]


CHEAP_TEXT = {'.txt', '.md', '.py', '.js', '.ts', '.json', '.yaml', '.yml', '.toml', '.ini', '.cfg', '.env', '.ipynb',
              '.sh', '.bat', '.ps1', '.java', '.php', '.cs', '.go', '.sql', '.csv', '.properties', '.conf', '.xml', '.html'}


def check_file(path, name, size, known_text=None):
    """Kinds of private info in one file. Uses text already read for the AI when given; otherwise reads small
    text/code files directly (cheap, no AI). Returns '' when nothing was found."""
    kinds = set(from_name(name))
    ext = os.path.splitext(name)[1].lower()
    doc = category(name) in ('PDF', 'Word', 'PowerPoint', 'Image', 'Excel / Data', 'Text / Notes')
    text = known_text
    if text is None and ext in CHEAP_TEXT and size <= 300_000:
        try:
            text = extract.read_text(path, 120_000)
        except OSError:
            text = None
    kinds.update(detect(text, personal=doc and ext not in ('.json', '.xml', '.html')))
    return ', '.join(sorted(kinds))

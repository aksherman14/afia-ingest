"""Deterministic identifier normalization: GTIN/UPC/EAN, ISBN, NDC, PLU."""
from __future__ import annotations

import re

_DIGITS = re.compile(r"\D")


class InvalidIdentifier(ValueError):
    pass


def gtin_check_digit(body: str) -> int:
    """Check digit for a GTIN body (all digits except the last)."""
    total = 0
    for i, ch in enumerate(reversed(body)):
        total += int(ch) * (3 if i % 2 == 0 else 1)
    return (10 - total % 10) % 10


def normalize_gtin(raw: str | int) -> str:
    """Return a validated GTIN-14 (zero-padded) for UPC-A, EAN-8, EAN-13, GTIN-14.

    UPC-A '737628064502' and EAN-13 '0737628064502' both become '00737628064502'.
    UPC-E is expanded to UPC-A first. Raises InvalidIdentifier on a bad check digit.
    """
    s = _DIGITS.sub("", str(raw))
    if len(s) == 8 and s[0] in "01" and not _valid(s):
        # Could be UPC-E (number system 0/1). Try expansion.
        s = upce_to_upca(s)
    if len(s) == 6:  # UPC-E without number system / check digit is ambiguous
        raise InvalidIdentifier(f"ambiguous 6-digit code {raw!r}")
    if len(s) not in (8, 12, 13, 14):
        raise InvalidIdentifier(f"bad GTIN length {len(s)} for {raw!r}")
    if not _valid(s):
        raise InvalidIdentifier(f"bad GTIN check digit for {raw!r}")
    return s.zfill(14)


def _valid(s: str) -> bool:
    return s.isdigit() and gtin_check_digit(s[:-1]) == int(s[-1])


def upce_to_upca(upce: str) -> str:
    s = _DIGITS.sub("", upce)
    if len(s) != 8:
        raise InvalidIdentifier(f"UPC-E must be 8 digits: {upce!r}")
    ns, d, check = s[0], s[1:7], s[7]
    last = d[5]
    if last in "012":
        body = f"{ns}{d[0:2]}{last}0000{d[2:5]}"
    elif last == "3":
        body = f"{ns}{d[0:3]}00000{d[3:5]}"
    elif last == "4":
        body = f"{ns}{d[0:4]}00000{d[4]}"
    else:
        body = f"{ns}{d[0:5]}0000{last}"
    return body + check


def gtin_display(gtin14: str) -> str:
    """Shortest conventional form: UPC-A (12) for US codes, else EAN-13 / GTIN-14."""
    if gtin14.startswith("00"):
        return gtin14[2:]
    if gtin14.startswith("0"):
        return gtin14[1:]
    return gtin14


def try_gtin(raw) -> str | None:
    try:
        return normalize_gtin(raw)
    except InvalidIdentifier:
        return None


# ------------------------------------------------------------------ ISBN
def normalize_isbn(raw: str) -> str:
    s = re.sub(r"[^0-9Xx]", "", str(raw)).upper()
    if len(s) == 10:
        if not _isbn10_valid(s):
            raise InvalidIdentifier(f"bad ISBN-10 {raw!r}")
        body = "978" + s[:9]
        return body + str(gtin_check_digit(body))
    if len(s) == 13 and s.isdigit() and s[:3] in ("978", "979"):
        if not _valid(s):
            raise InvalidIdentifier(f"bad ISBN-13 {raw!r}")
        return s
    raise InvalidIdentifier(f"not an ISBN {raw!r}")


def _isbn10_valid(s: str) -> bool:
    if not re.fullmatch(r"\d{9}[\dX]", s):
        return False
    total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s))
    return total % 11 == 0


def isbn13_to_10(isbn13: str) -> str | None:
    if not isbn13.startswith("978"):
        return None
    body = isbn13[3:12]
    total = sum((10 - i) * int(c) for i, c in enumerate(body))
    check = (11 - total % 11) % 11
    return body + ("X" if check == 10 else str(check))


# ------------------------------------------------------------------ NDC
def normalize_ndc(raw: str) -> tuple[str, str]:
    """Return (scheme, value). Hyphenated NDCs keep their segment layout and are
    padded to the 5-4-2 (package) or 5-4 (product) layout. Unhyphenated 11-digit
    codes are split 5-4-2. 10-digit unhyphenated NDCs are ambiguous -> error.
    """
    s = str(raw).strip()
    parts = s.split("-")
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        a, b, c = parts
        if (len(a), len(b), len(c)) not in ((4, 4, 2), (5, 3, 2), (5, 4, 1), (5, 4, 2)):
            raise InvalidIdentifier(f"bad NDC layout {raw!r}")
        return "ndc_package", f"{a.zfill(5)}-{b.zfill(4)}-{c.zfill(2)}"
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        a, b = parts
        if (len(a), len(b)) not in ((4, 4), (5, 3), (5, 4)):
            raise InvalidIdentifier(f"bad NDC product layout {raw!r}")
        return "ndc_product", f"{a.zfill(5)}-{b.zfill(4)}"
    digits = _DIGITS.sub("", s)
    if len(digits) == 11:
        return "ndc_package", f"{digits[:5]}-{digits[5:9]}-{digits[9:]}"
    raise InvalidIdentifier(f"ambiguous or invalid NDC {raw!r}")


def ndc_product_of(package_ndc: str) -> str:
    return package_ndc.rsplit("-", 1)[0]


# ------------------------------------------------------------------ PLU
def normalize_plu(raw: str) -> str:
    """IFPS PLU: 4 digits (3000-4999 conventional), or 5 digits with a '9' prefix
    for organic. The leading 8 (GMO) prefix was retired by IFPS and is rejected."""
    s = _DIGITS.sub("", str(raw))
    if len(s) == 4 and 3000 <= int(s) <= 4999:
        return s
    if len(s) == 5 and s[0] == "9" and 3000 <= int(s[1:]) <= 4999:
        return s
    raise InvalidIdentifier(f"not a produce PLU {raw!r}")


def plu_is_organic(plu: str) -> bool:
    return len(plu) == 5 and plu[0] == "9"

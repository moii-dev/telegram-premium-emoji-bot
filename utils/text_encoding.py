"""Detect common UTF-8 text accidentally decoded as Windows-1251/Latin-1."""

import re

# UTF-8 Cyrillic starts with D0/D1; continuation bytes are 80..BF.
# Escapes keep the detector itself free of damaged source text.
_CONTINUATIONS = bytes(range(0x80, 0xC0)).decode("cp1251", errors="ignore")
_MOJIBAKE = re.compile(
    rf"(?:[\u0420\u0421][{re.escape(_CONTINUATIONS)}]){{2,}}"
    r"|[\u00d0\u00d1][\x80-\xbf]"
    r"|\u0440\u045f|\u0432\u0402|\u00e2\u20ac|\u00f0\u0178|\ufffd"
)


def has_mojibake(text: str) -> bool:
    return bool(_MOJIBAKE.search(text))

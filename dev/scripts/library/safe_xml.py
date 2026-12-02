#!/usr/bin/env python3
"""safe_xml.py — DTD/entity-expansion-safe XML parser (stdlib only, optional defusedxml).

Blocks XXE and Billion Laughs / quadratic-blowup entity expansion (CWE-611 / CWE-776)
by forbidding DOCTYPE, ENTITY declarations, unparsed entities, and external entity
references at both pre-check and expat handler layers.
"""
import re
import xml.etree.ElementTree as ET

try:
    from defusedxml import ElementTree as _DEFUSED_ET
except ImportError:
    _DEFUSED_ET = None

_FORBIDDEN_DECL_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


class UnsafeXMLError(ValueError):
    """Raised when XML input contains forbidden DTD/ENTITY declarations or exceeds size limits."""


def _forbid(kind):
    def _handler(*_args, **_kwargs):
        raise UnsafeXMLError(f"禁止的 XML 结构: {kind}")
    return _handler


def safe_fromstring(data, *, max_bytes=50 * 1024 * 1024):
    """Parse XML bytes or str safely without allowing DTD or entity expansion."""
    if isinstance(data, str):
        raw = data.encode("utf-8")
    elif isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
    else:
        raise UnsafeXMLError("XML 输入必须为 str 或 bytes")

    if len(raw) > max_bytes:
        raise UnsafeXMLError(f"XML 大小超过上限 ({len(raw)} > {max_bytes})")

    if _FORBIDDEN_DECL_RE.search(raw):
        raise UnsafeXMLError("拒绝包含 DOCTYPE 或 ENTITY 声明的 XML")

    if _DEFUSED_ET is not None:
        return _DEFUSED_ET.fromstring(raw)

    parser = ET.XMLParser()
    expat = getattr(parser, "parser", None)
    if expat is not None:
        expat.StartDoctypeDeclHandler = _forbid("DOCTYPE")
        expat.EntityDeclHandler = _forbid("ENTITY")
        expat.UnparsedEntityDeclHandler = _forbid("UNPARSED_ENTITY")
        expat.ExternalEntityRefHandler = _forbid("EXTERNAL_ENTITY")
    parser.feed(raw)
    return parser.close()

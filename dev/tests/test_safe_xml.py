#!/usr/bin/env python3
"""Unit tests for dev/scripts/library/safe_xml.py (XXE & Billion Laughs defense)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dev" / "scripts" / "library"))
import safe_xml  # noqa: E402


class TestSafeXml(unittest.TestCase):
    def test_parses_normal_and_namespaced_xml(self):
        root = safe_xml.safe_fromstring(
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            b'<url><loc>https://www.example.com/a</loc></url>'
            b'</urlset>'
        )
        locs = [el.text for el in root.iter() if el.tag.endswith("loc")]
        self.assertEqual(locs, ["https://www.example.com/a"])

    def test_blocks_billion_laughs_entity_expansion(self):
        payload = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE lolz ['
            '<!ENTITY lol "lol">'
            '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
            ']>'
            '<lolz>&lol2;</lolz>'
        )
        with self.assertRaises(safe_xml.UnsafeXMLError):
            safe_xml.safe_fromstring(payload)

    def test_blocks_external_entity_xxe(self):
        payload = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            '<foo>&xxe;</foo>'
        )
        with self.assertRaises(safe_xml.UnsafeXMLError):
            safe_xml.safe_fromstring(payload)

    def test_blocks_doctype_only_and_oversize(self):
        with self.assertRaises(safe_xml.UnsafeXMLError):
            safe_xml.safe_fromstring("<!DOCTYPE html><html></html>")
        with self.assertRaises(safe_xml.UnsafeXMLError):
            safe_xml.safe_fromstring("<a/>", max_bytes=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

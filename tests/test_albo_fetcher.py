import unittest
from pathlib import Path

from brescia_waze.fetchers.albo_brescia import (
    extract_next_page_url,
    extract_pagination_urls,
    parse_detail_html,
    parse_list_html,
)
from brescia_waze.parser.pdf_extractor import strip_p7m_to_pdf

FIXTURES = Path(__file__).parent / "fixtures"
BASE_URL = "https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio"


class TestAlboFetcher(unittest.TestCase):
    def test_parse_list_html_extracts_rows_and_ids(self) -> None:
        html = (FIXTURES / "albo_list.html").read_text(encoding="utf-8")
        items = parse_list_html(html, BASE_URL)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].source_id, "6262162")
        self.assertEqual(items[0].act_number, "4188")
        self.assertEqual(items[0].act_year, 2026)
        self.assertEqual(items[0].category, "ORDINANZE")
        self.assertIn("VIA SOLFERINO", items[0].title)
        self.assertEqual(items[0].pub_start, "17/12/2026")
        self.assertEqual(items[0].pub_end, "31/12/2026")

    def test_extract_pagination_urls_ignores_item_display_badges(self) -> None:
        html = (FIXTURES / "albo_list.html").read_text(encoding="utf-8")
        urls = extract_pagination_urls(html, BASE_URL)
        self.assertTrue(any("_cur=2" in u for u in urls))

        brescia_pag_html = (
            '<table><tr><td><a href="/lo/web/trasparenza/albo-pretorio/-/papca/display/2868011">1</a></td></tr></table>'
            '<div class="pagination"><ul id="master-detail-pagination-ul">'
            '<li><a href="/lo/web/trasparenza/albo-pretorio?_jcitygovalbopubblicazioni_WAR_jcitygovalbiportlet_paginationAction=NEXT&amp;_jcitygovalbopubblicazioni_WAR_jcitygovalbiportlet_action=mostraLista">Avanti</a></li>'
            '</ul></div>'
        )
        nxt = extract_next_page_url(brescia_pag_html, BASE_URL)
        self.assertIsNotNone(nxt)
        self.assertIn("paginationAction=NEXT", nxt or "")
        self.assertNotIn("papca/display", nxt or "")

    def test_parse_detail_decodes_atob_and_prefers_unsigned_pdf(self) -> None:
        html = (FIXTURES / "albo_detail.html").read_text(encoding="utf-8")
        atts = parse_detail_html(html, BASE_URL)
        self.assertEqual(len(atts), 2)
        self.assertFalse(atts[0].signed)
        self.assertIn("downloadSigned=false", atts[0].url)
        self.assertTrue(atts[1].signed)
        self.assertIn("_id=6383968", atts[1].url)

    def test_strip_p7m_to_pdf_fallback_finds_embedded_pdf(self) -> None:
        fake_der_prefix = b"\x30\x82\x01\x00\x06\x09PKCS7HEADER"
        pdf_payload = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
        fake_der_suffix = b"\x04\x08SIGNATUREBYTES"
        unwrapped = strip_p7m_to_pdf(fake_der_prefix + pdf_payload + fake_der_suffix)
        self.assertTrue(unwrapped.startswith(b"%PDF-1.4"))
        self.assertTrue(unwrapped.endswith(b"%%EOF"))


if __name__ == "__main__":
    unittest.main()

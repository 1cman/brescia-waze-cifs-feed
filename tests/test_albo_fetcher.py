import socket
import unittest
from pathlib import Path
from unittest.mock import patch

from brescia_waze.fetchers.albo_brescia import (
    _HttpClient,
    _is_dns_or_host_error,
    extract_next_page_url,
    extract_pagination_urls,
    fetch_recent_ordinances,
    parse_detail_html,
    parse_list_html,
)
from brescia_waze.geo import osm_snapper
from brescia_waze.parser.pdf_extractor import strip_p7m_to_pdf

FIXTURES = Path(__file__).parent / "fixtures"
BASE_URL = "https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio"


class _FakeResp:
    def __init__(self, status_code: int, url: str, content: bytes) -> None:
        self.status_code = status_code
        self.url = url
        self.content = content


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

    def test_is_dns_or_host_error_detects_gaierror_and_messages(self) -> None:
        self.assertTrue(_is_dns_or_host_error(socket.gaierror(-3, "Temporary failure in name resolution")))
        wrapped = RuntimeError("HTTP GET failed")
        wrapped.__cause__ = Exception("Failed to resolve 'albopretorio.comune.brescia.it'")
        self.assertTrue(_is_dns_or_host_error(wrapped))
        self.assertFalse(_is_dns_or_host_error(RuntimeError("Connection reset by peer")))

    def test_http_client_get_retries_on_502_503(self) -> None:
        sleeps: list[float] = []
        client = _HttpClient(max_attempts=3, backoff_base=2.0, sleep_fn=sleeps.append)
        responses = [
            _FakeResp(502, BASE_URL, b"bad gateway"),
            _FakeResp(503, BASE_URL, b"unavailable"),
            _FakeResp(200, BASE_URL, b"<html>ok</html>"),
        ]
        calls = 0

        def fake_get(url: str, params=None, timeout=None):
            nonlocal calls
            r = responses[calls]
            calls += 1
            return r

        with patch.object(client._session, "get", side_effect=fake_get):
            status, _, body = client.get(BASE_URL)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"<html>ok</html>")
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [2.0, 4.0])

    def test_http_client_post_retries_on_transient_error(self) -> None:
        sleeps: list[float] = []
        client = _HttpClient(max_attempts=3, backoff_base=1.5, sleep_fn=sleeps.append)
        calls = 0

        def fake_post(url: str, data=None, timeout=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("temporary reset")
            return _FakeResp(200, url, b"ok-post")

        client._session.post = fake_post  # type: ignore[method-assign]
        orig_build = client._build_session

        def fake_build():
            sess = orig_build()
            sess.post = fake_post
            return sess

        with patch.object(client, "_build_session", side_effect=fake_build):
            status, _, body = client.post(BASE_URL, {"k": "v"})
        self.assertEqual(status, 200)
        self.assertEqual(body, b"ok-post")
        self.assertEqual(calls, 2)
        self.assertEqual(sleeps, [1.5])

    def test_fetch_recent_ordinances_dns_short_circuits_and_retries_next_round(self) -> None:
        sleeps: list[float] = []
        calls: list[str] = []
        resets = 0
        valid_html = ("<html><body><table></table>" + (" " * 600) + "</body></html>").encode("utf-8")

        class _FakeClient:
            def get(self, url: str, params=None):
                calls.append(url)
                if len(calls) == 1:
                    raise RuntimeError(
                        "HTTP GET failed: Temporary failure in name resolution"
                    )
                return 200, url, valid_html

            def reset_session(self) -> None:
                nonlocal resets
                resets += 1

        items = fetch_recent_ordinances(
            max_pages=1,
            client=_FakeClient(),  # type: ignore[arg-type]
            portal_retry_delays=(10.0, 20.0),
            sleep_fn=sleeps.append,
        )
        self.assertEqual(items, [])
        # Should break out of fallback URLs on DNS error and only call BASE_URL once per round
        self.assertEqual(calls, [BASE_URL, BASE_URL])
        self.assertEqual(resets, 1)
        self.assertEqual(sleeps, [10.0])

    def test_fetch_recent_ordinances_raises_with_last_error_after_all_rounds(self) -> None:
        sleeps: list[float] = []

        class _AlwaysFailClient:
            def get(self, url: str, params=None):
                raise RuntimeError("NameResolutionError: failed to resolve host")

            def reset_session(self) -> None:
                pass

        with self.assertRaises(RuntimeError) as ctx:
            fetch_recent_ordinances(
                max_pages=1,
                client=_AlwaysFailClient(),  # type: ignore[arg-type]
                portal_retry_delays=(5.0, 10.0),
                sleep_fn=sleeps.append,
            )
        self.assertIn("3 round(s)", str(ctx.exception))
        self.assertIn("NameResolutionError", str(ctx.exception))
        self.assertEqual(sleeps, [5.0, 10.0])

    def test_query_overpass_with_mirrors_rotates_endpoints_before_retrying(self) -> None:
        called: list[str] = []

        def fake_post(url: str, data: dict[str, str], timeout: float = 30.0):
            called.append(url)
            if url == osm_snapper.OVERPASS_ENDPOINTS[0]:
                raise RuntimeError("502 Bad Gateway")
            return {"elements": [{"type": "way", "id": 1}]}

        with patch.object(osm_snapper, "_post_form_json", side_effect=fake_post), patch.object(
            osm_snapper.time, "sleep"
        ) as mock_sleep:
            res = osm_snapper._query_overpass_with_mirrors("[out:json];node(1);out;")

        self.assertEqual(res, {"elements": [{"type": "way", "id": 1}]})
        self.assertEqual(
            called,
            [osm_snapper.OVERPASS_ENDPOINTS[0], osm_snapper.OVERPASS_ENDPOINTS[1]],
        )
        mock_sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()

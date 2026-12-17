"""Fetcher for Comune di Brescia Albo Pretorio (JCityGov Liferay portlet)."""

from __future__ import annotations

import base64
from html.parser import HTMLParser
import logging
import re
import time
from typing import Any, Optional
from urllib.parse import parse_qs, urljoin, urlparse
import urllib.request

from brescia_waze.config import (
    ALBO_BASE_URL,
    ALBO_FALLBACK_URLS,
    PORTLET_ID,
    USER_AGENT,
)
from brescia_waze.models import RawAttachment, RawOrdinance
from brescia_waze.parser.prefilter import is_traffic_candidate

try:
    import requests
except ImportError:  # pragma: no cover - optional in offline minimal VM
    requests = None  # type: ignore[assignment]

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover - optional in offline minimal VM
    BeautifulSoup = None  # type: ignore[assignment]


logger = logging.getLogger(__name__)

_ACT_NUM_RE = re.compile(
    r"(?:ordinanza(?:\s+prot\.?)?|atto)\s*(?:n\.?|nr\.?|num\.?)?\s*[:.]?\s*0*(\d{1,8})(?:\s*/\s*(20\d{2}))?",
    re.IGNORECASE,
)
_REG_SLASH_RE = re.compile(r"\b(20\d{2})\s*/\s*0*(\d{1,8})\b")
_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_DATE_RE = re.compile(r"\b(\d{2}/\d{2}/20\d{2})\b")
_ID_PARAM_RE = re.compile(r"(?:_id=|/display/)(\d+)")
_ATOB_RE = re.compile(r"""atob\(\s*['"]([A-Za-z0-9+/=]+)['"]\s*\)""")
_WIN_OPEN_URL_RE = re.compile(r"""window\.open\(\s*['"](https?://[^'"]+|/[^'"]+)['"]""")


class _SimpleHTMLParser(HTMLParser):
    """Lightweight stdlib HTML fallback parser when BeautifulSoup is unavailable."""

    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self._in_title = False
        self.links: list[dict[str, str]] = []
        self._cur_link: Optional[dict[str, str]] = None
        self.tables: list[list[list[dict[str, Any]]]] = []
        self._in_table = False
        self._cur_table: list[list[dict[str, Any]]] = []
        self._cur_row: Optional[list[dict[str, Any]]] = None
        self._cur_cell: Optional[dict[str, Any]] = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t == "table":
            self._in_table = True
            self._cur_table = []
        elif t == "tr" and self._in_table:
            self._cur_row = []
        elif t in ("td", "th") and self._cur_row is not None:
            self._cur_cell = {"tag": t, "text": "", "links": []}
        elif t == "a":
            href = attr_map.get("href", "")
            link = {
                "href": href,
                "text": "",
                "title": attr_map.get("title", ""),
                "onclick": attr_map.get("onclick", ""),
                "data-title": attr_map.get("data-title", ""),
            }
            self._cur_link = link
            if self._cur_cell is not None:
                self._cur_cell["links"].append(link)
            self.links.append(link)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == "a":
            self._cur_link = None
        elif t in ("td", "th") and self._cur_cell is not None and self._cur_row is not None:
            self._cur_cell["text"] = " ".join(self._cur_cell["text"].split())
            self._cur_row.append(self._cur_cell)
            self._cur_cell = None
        elif t == "tr" and self._cur_row is not None:
            if self._cur_row:
                self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif t == "table" and self._in_table:
            self.tables.append(self._cur_table)
            self._in_table = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._cur_link is not None:
            self._cur_link["text"] += data
        if self._cur_cell is not None:
            self._cur_cell["text"] += data


class _HttpClient:
    """Thin HTTP client using requests if available, else urllib."""

    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = timeout
        self._session = requests.Session() if requests is not None else None
        if self._session is not None:
            self._session.headers.update(
                {
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
                }
            )

    def get(self, url: str, params: Optional[dict[str, str]] = None) -> tuple[int, str, bytes]:
        last_exc: Optional[Exception] = None
        for attempt in range(3):
            try:
                if self._session is not None:
                    resp = self._session.get(url, params=params, timeout=self.timeout)
                    return resp.status_code, str(resp.url), resp.content
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # nosec B310
                    return resp.status, resp.geturl(), resp.read()
            except Exception as exc:  # pragma: no cover - network retry
                last_exc = exc
                time.sleep(1.0 * (attempt + 1))
        raise RuntimeError(f"HTTP GET failed for {url}: {last_exc}")

    def post(self, url: str, data: dict[str, str]) -> tuple[int, str, bytes]:
        if self._session is not None:
            resp = self._session.post(url, data=data, timeout=self.timeout)
            return resp.status_code, str(resp.url), resp.content
        from urllib.parse import urlencode

        encoded = urlencode(data).encode("utf-8")
        req = urllib.request.Request(
            url, data=encoded, headers={"User-Agent": USER_AGENT}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # nosec B310
            return resp.status, resp.geturl(), resp.read()


def _extract_source_id(href: str, row_text: str, fallback_idx: int) -> str:
    parsed = urlparse(href)
    qs = parse_qs(parsed.query)
    for k, vals in qs.items():
        if k == "p_p_id":
            continue
        if (k == "id" or k.endswith("_id")) and vals and vals[0]:
            return vals[0]
    m = _ID_PARAM_RE.search(href)
    if m:
        return m.group(1)
    m_num = _ACT_NUM_RE.search(row_text)
    if m_num:
        return f"act-{m_num.group(1)}"
    return f"row-{fallback_idx}"


def _extract_act_number_and_year(
    num_cell: str, title: str, row_text: str, fallback_date: Optional[str] = None
) -> tuple[str, int]:
    year = 0
    num = ""

    # 1. Explicit "Ordinanza n. X/YYYY" or "Prot. N. X/YYYY" in title/text
    m = _ACT_NUM_RE.search(f"{title} {row_text}")
    if m:
        num = m.group(1)
        if m.group(2):
            year = int(m.group(2))

    # 2. Registro cell "2026/9396"
    m_reg = _REG_SLASH_RE.search(num_cell or row_text)
    if m_reg:
        if not year:
            year = int(m_reg.group(1))
        if not num:
            num = m_reg.group(2)

    if not year:
        m_y = _YEAR_RE.search(f"{num_cell} {title}")
        if m_y:
            year = int(m_y.group(1))
        elif fallback_date:
            m_y2 = _YEAR_RE.search(fallback_date)
            if m_y2:
                year = int(m_y2.group(1))
    if not year:
        from datetime import datetime

        year = datetime.now().year

    if not num:
        # Check ELIXFORMS or generic "N. 1234" avoiding year 202x
        m_n = re.search(r"\b(?:n\.?|elixforms)\s*0*(\d{1,7})\b", title, re.IGNORECASE)
        if m_n and not (len(m_n.group(1)) == 4 and m_n.group(1).startswith("20")):
            num = m_n.group(1)
        else:
            num = "0"
    return num, year


def _map_header_indices(headers: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, h in enumerate(headers):
        hl = h.lower()
        if "oggetto" in hl or "descrizione" in hl or "titolo" in hl:
            mapping.setdefault("title", idx)
        elif "categoria" in hl or "tipologia" in hl or "tipo" in hl:
            mapping.setdefault("category", idx)
        elif "numero atto" in hl or "n. atto" in hl or "nr. atto" in hl:
            mapping["number"] = idx
        elif "numero" in hl or "atto" in hl or "registro" in hl:
            mapping.setdefault("number", idx)
        if "pubblicaz" in hl or "periodo" in hl:
            mapping["dates"] = idx
        elif "dal" in hl or "data" in hl:
            mapping.setdefault("dates", idx)
    return mapping


def parse_list_html(html: str, base_url: str) -> list[RawOrdinance]:
    """Parse JCityGov / Liferay Albo Pretorio list HTML into RawOrdinance items."""
    ordinances: list[RawOrdinance] = []
    seen_ids: set[str] = set()

    if BeautifulSoup is not None:
        soup = BeautifulSoup(html, "lxml" if _has_lxml() else "html.parser")
        for table in soup.find_all("table"):
            headers = [th.get_text(" ", strip=True) for th in table.find_all("th")]
            col_map = _map_header_indices(headers)
            rows = table.find_all("tr")
            for idx, tr in enumerate(rows):
                cells = tr.find_all("td")
                if not cells:
                    continue
                cell_texts = [" ".join(td.get_text(" ", strip=True).split()) for td in cells]
                row_text = " | ".join(cell_texts)
                anchors = tr.find_all("a", href=True)
                detail_href = ""
                attachment_hrefs: list[RawAttachment] = []
                for a in anchors:
                    href = urljoin(base_url, a["href"])
                    label = " ".join(a.get_text(" ", strip=True).split()) or href.split("/")[-1]
                    href_l = href.lower()
                    if "downloadallegato" in href_l or href_l.endswith((".pdf", ".p7m")):
                        signed = (
                            "downloadsigned=true" in href_l
                            or href_l.endswith(".p7m")
                            or ".p7m" in label.lower()
                        )
                        attachment_hrefs.append(
                            RawAttachment(filename=label[:120], url=href, signed=signed)
                        )
                        if not detail_href:
                            detail_href = href
                    elif (
                        "mostradettaglio" in href_l
                        or "papca/display" in href_l
                        or "_id=" in href_l
                        or "dettaglio" in href_l
                    ):
                        detail_href = href

                if not detail_href and anchors:
                    detail_href = urljoin(base_url, anchors[0]["href"])
                if not detail_href:
                    continue

                data_id = str(tr.get("data-id") or "").strip()
                source_id = data_id or _extract_source_id(detail_href, row_text, idx)
                if source_id in seen_ids:
                    continue
                seen_ids.add(source_id)

                title = ""
                if "title" in col_map and col_map["title"] < len(cell_texts):
                    title = cell_texts[col_map["title"]]
                if not title:
                    title = max(cell_texts, key=len, default="")

                category = (
                    cell_texts[col_map["category"]]
                    if "category" in col_map and col_map["category"] < len(cell_texts)
                    else ""
                )
                num_cell = (
                    cell_texts[col_map["number"]]
                    if "number" in col_map and col_map["number"] < len(cell_texts)
                    else ""
                )
                date_cell = (
                    cell_texts[col_map["dates"]]
                    if "dates" in col_map and col_map["dates"] < len(cell_texts)
                    else row_text
                )
                pub_dates = _DATE_RE.findall(date_cell)
                all_dates = _DATE_RE.findall(row_text)
                pub_start = pub_dates[0] if len(pub_dates) >= 1 else None
                pub_end = pub_dates[1] if len(pub_dates) >= 2 else None
                act_date = all_dates[0] if all_dates else pub_start

                act_number, act_year = _extract_act_number_and_year(
                    num_cell, title, row_text, fallback_date=act_date
                )
                ordinances.append(
                    RawOrdinance(
                        source_id=source_id,
                        act_number=act_number,
                        act_year=act_year,
                        act_date=act_date,
                        pub_start=pub_start,
                        pub_end=pub_end,
                        category=category,
                        title=title,
                        detail_url=detail_href,
                        attachments=attachment_hrefs,
                    )
                )

        # Fallback: non-table card/list layout if table yielded nothing
        if not ordinances:
            for idx, a in enumerate(soup.find_all("a", href=True)):
                href = urljoin(base_url, a["href"])
                href_l = href.lower()
                if "mostradettaglio" in href_l or "papca/display" in href_l:
                    container = a.find_parent(["li", "div", "article"]) or a
                    text = " ".join(container.get_text(" ", strip=True).split())
                    source_id = _extract_source_id(href, text, idx)
                    if source_id in seen_ids:
                        continue
                    seen_ids.add(source_id)
                    dates = _DATE_RE.findall(text)
                    act_number, act_year = _extract_act_number_and_year(
                        "", text, text, fallback_date=dates[0] if dates else None
                    )
                    ordinances.append(
                        RawOrdinance(
                            source_id=source_id,
                            act_number=act_number,
                            act_year=act_year,
                            act_date=dates[0] if dates else None,
                            pub_start=dates[0] if dates else None,
                            pub_end=dates[1] if len(dates) >= 2 else None,
                            category="",
                            title=text[:400],
                            detail_url=href,
                        )
                    )
        return ordinances

    # Stdlib fallback parser when bs4 is absent
    parser = _SimpleHTMLParser()
    parser.feed(html)
    for table in parser.tables:
        headers = (
            [c["text"] for c in table[0]]
            if table and all(c["tag"] == "th" for c in table[0])
            else []
        )
        col_map = _map_header_indices(headers)
        for idx, row in enumerate(table):
            if all(c["tag"] == "th" for c in row):
                continue
            cell_texts = [c["text"] for c in row]
            row_text = " | ".join(cell_texts)
            links = [lnk for c in row for lnk in c["links"]]
            if not links:
                continue
            detail_href = ""
            atts: list[RawAttachment] = []
            for lnk in links:
                href = urljoin(base_url, lnk["href"])
                hl = href.lower()
                if "downloadallegato" in hl or hl.endswith((".pdf", ".p7m")):
                    signed = "downloadsigned=true" in hl or hl.endswith(".p7m")
                    atts.append(
                        RawAttachment(
                            filename=lnk["text"] or "allegato.pdf",
                            url=href,
                            signed=signed,
                        )
                    )
                    if not detail_href:
                        detail_href = href
                elif "mostradettaglio" in hl or "papca/display" in hl or "_id=" in hl:
                    detail_href = href
            if not detail_href:
                detail_href = urljoin(base_url, links[0]["href"])
            source_id = _extract_source_id(detail_href, row_text, idx)
            if source_id in seen_ids:
                continue
            seen_ids.add(source_id)
            title = (
                cell_texts[col_map["title"]]
                if "title" in col_map and col_map["title"] < len(cell_texts)
                else max(cell_texts, key=len, default="")
            )
            category = (
                cell_texts[col_map["category"]]
                if "category" in col_map and col_map["category"] < len(cell_texts)
                else ""
            )
            num_cell = (
                cell_texts[col_map["number"]]
                if "number" in col_map and col_map["number"] < len(cell_texts)
                else ""
            )
            date_cell = (
                cell_texts[col_map["dates"]]
                if "dates" in col_map and col_map["dates"] < len(cell_texts)
                else row_text
            )
            pub_dates = _DATE_RE.findall(date_cell)
            all_dates = _DATE_RE.findall(row_text)
            pub_start = pub_dates[0] if len(pub_dates) >= 1 else None
            pub_end = pub_dates[1] if len(pub_dates) >= 2 else None
            act_date = all_dates[0] if all_dates else pub_start
            act_number, act_year = _extract_act_number_and_year(
                num_cell, title, row_text, fallback_date=act_date
            )
            ordinances.append(
                RawOrdinance(
                    source_id=source_id,
                    act_number=act_number,
                    act_year=act_year,
                    act_date=act_date,
                    pub_start=pub_start,
                    pub_end=pub_end,
                    category=category,
                    title=title,
                    detail_url=detail_href,
                    attachments=atts,
                )
            )
    return ordinances


def extract_next_page_url(html: str, base_url: str) -> Optional[str]:
    """Extract the 'Avanti' / NEXT pagination link from JCityGov Liferay HTML."""
    if BeautifulSoup is not None:
        soup = BeautifulSoup(html, "lxml" if _has_lxml() else "html.parser")
        pag_container = soup.find(id="master-detail-pagination-ul") or soup.find(
            class_=re.compile(r"pagination|page-iterator", re.I)
        )
        scope = pag_container or soup
        for a in scope.find_all("a", href=True):
            raw_href = a["href"]
            if raw_href.startswith(("javascript:", "#")):
                continue
            href = urljoin(base_url, raw_href)
            hl = href.lower()
            text = a.get_text(" ", strip=True).lower()
            if "papca/display" in hl or "mostradettaglio" in hl:
                continue
            if (
                "paginationaction=next" in hl
                or "avanti" in text
                or "successiv" in text
                or "_cur=2" in hl
            ):
                return href
        return None

    parser = _SimpleHTMLParser()
    parser.feed(html)
    for lnk in parser.links:
        raw_href = lnk["href"]
        if raw_href.startswith(("javascript:", "#")):
            continue
        href = urljoin(base_url, raw_href)
        hl = href.lower()
        text = lnk["text"].strip().lower()
        if "papca/display" in hl or "mostradettaglio" in hl:
            continue
        if (
            "paginationaction=next" in hl
            or "avanti" in text
            or "successiv" in text
            or "_cur=2" in hl
        ):
            return href
    return None


def extract_pagination_urls(html: str, base_url: str) -> list[str]:
    """Extract pagination URLs inside pagination controls (never matching item rows)."""
    urls: list[str] = []
    seen: set[str] = set()
    nxt = extract_next_page_url(html, base_url)
    if nxt:
        seen.add(nxt)
        urls.append(nxt)

    if BeautifulSoup is not None:
        soup = BeautifulSoup(html, "lxml" if _has_lxml() else "html.parser")
        pag_container = soup.find(id="master-detail-pagination-ul") or soup.find(
            class_=re.compile(r"pagination|page-iterator", re.I)
        )
        if pag_container is not None:
            for a in pag_container.find_all("a", href=True):
                raw_href = a["href"]
                if raw_href.startswith(("javascript:", "#")):
                    continue
                href = urljoin(base_url, raw_href)
                hl = href.lower()
                if (
                    "papca/display" not in hl
                    and "paginationaction=last" not in hl
                    and href not in seen
                ):
                    seen.add(href)
                    urls.append(href)
        return urls

    parser = _SimpleHTMLParser()
    parser.feed(html)
    for lnk in parser.links:
        raw_href = lnk["href"]
        if raw_href.startswith(("javascript:", "#")):
            continue
        href = urljoin(base_url, raw_href)
        hl = href.lower()
        if (
            ("_cur=" in hl or "paginationaction=" in hl)
            and "papca/display" not in hl
            and href not in seen
        ):
            seen.add(href)
            urls.append(href)
    return urls


def _decode_onclick_url(onclick: str, base_url: str) -> Optional[str]:
    if not onclick:
        return None
    m_b64 = _ATOB_RE.search(onclick)
    if m_b64:
        try:
            decoded = base64.b64decode(m_b64.group(1)).decode("utf-8", errors="ignore").strip()
            if decoded:
                return urljoin(base_url, decoded)
        except Exception:
            pass
    m_open = _WIN_OPEN_URL_RE.search(onclick)
    if m_open:
        return urljoin(base_url, m_open.group(1))
    return None


def parse_detail_html(html: str, base_url: str) -> list[RawAttachment]:
    """Extract downloadable PDF / P7M attachment links from href or onclick atob()."""
    attachments: list[RawAttachment] = []
    seen_urls: set[str] = set()

    if BeautifulSoup is not None:
        soup = BeautifulSoup(html, "lxml" if _has_lxml() else "html.parser")
        candidates: list[tuple[str, str, str, str]] = []
        for a in soup.find_all(["a", "button"]):
            candidates.append(
                (
                    a.get("href", ""),
                    a.get_text(" ", strip=True),
                    a.get("title", "") or a.get("data-title", ""),
                    a.get("onclick", ""),
                )
            )
    else:
        parser = _SimpleHTMLParser()
        parser.feed(html)
        candidates = [
            (
                lnk["href"],
                lnk["text"],
                lnk.get("title", "") or lnk.get("data-title", ""),
                lnk.get("onclick", ""),
            )
            for lnk in parser.links
        ]

    for raw_href, text, title_attr, onclick in candidates:
        resolved_href = ""
        if onclick:
            decoded = _decode_onclick_url(onclick, base_url)
            if decoded:
                resolved_href = decoded
        if not resolved_href and raw_href and not raw_href.startswith(("javascript:", "#")):
            resolved_href = urljoin(base_url, raw_href)
        if not resolved_href:
            continue

        hl = resolved_href.lower()
        combined_label = f"{text} {title_attr}".strip()
        cl = combined_label.lower()
        is_attachment = (
            "downloadallegato" in hl
            or "p_p_resource_id=download" in hl
            or hl.endswith((".pdf", ".p7m", ".pdf.p7m"))
            or ".pdf" in cl
            or "allegat" in cl
            or "scarica atto" in cl
            or "download documento" in cl
        )
        if not is_attachment or resolved_href in seen_urls:
            continue
        seen_urls.add(resolved_href)
        signed = (
            "downloadsigned=true" in hl
            or hl.endswith(".p7m")
            or ".p7m" in cl
        )
        filename = combined_label or resolved_href.split("/")[-1].split("?")[0] or "ordinanza.pdf"
        attachments.append(RawAttachment(filename=filename[:160], url=resolved_href, signed=signed))

    # Prefer unsigned PDFs first
    attachments.sort(key=lambda att: (att.signed, att.url))
    return attachments


def extract_detail_fallback_text(html: str) -> str:
    """Extract readable metadata text from a detail page when PDF download fails."""
    if BeautifulSoup is not None:
        soup = BeautifulSoup(html, "lxml" if _has_lxml() else "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        main = (
            soup.find(id=re.compile(r"jcitygovalbopubblicazioni", re.I))
            or soup.find(class_=re.compile(r"jcitygov|albo|dettaglio", re.I))
            or soup.find("main")
            or soup.body
            or soup
        )
        return "\n".join(line.strip() for line in main.get_text("\n").splitlines() if line.strip())
    parser = _SimpleHTMLParser()
    parser.feed(html)
    lines = [" | ".join(c["text"] for c in row if c["text"]) for tbl in parser.tables for row in tbl]
    return "\n".join(lines)


def _has_lxml() -> bool:
    try:
        import lxml  # noqa: F401

        return True
    except ImportError:
        return False


def _inspect_forms(html: str, base_url: str) -> list[dict[str, Any]]:
    if BeautifulSoup is None:
        return []
    soup = BeautifulSoup(html, "lxml" if _has_lxml() else "html.parser")
    forms_info: list[dict[str, Any]] = []
    for form in soup.find_all("form"):
        inputs = []
        for inp in form.find_all(["input", "select"]):
            name = inp.get("name") or inp.get("id") or ""
            if inp.name == "select":
                opts = [
                    {"value": opt.get("value", ""), "label": opt.get_text(" ", strip=True)}
                    for opt in inp.find_all("option")
                ]
                inputs.append({"tag": "select", "name": name, "options": opts[:40]})
            else:
                inputs.append(
                    {
                        "tag": "input",
                        "type": inp.get("type", "text"),
                        "name": name,
                        "value": inp.get("value", "")[:80],
                    }
                )
        forms_info.append(
            {
                "id": form.get("id", ""),
                "method": form.get("method", "GET").upper(),
                "action": urljoin(base_url, form.get("action", "")),
                "fields": inputs[:50],
            }
        )
    return forms_info


def probe_portal() -> dict[str, Any]:
    """Probe the live Comune di Brescia Albo Pretorio and return diagnostics."""
    client = _HttpClient()
    candidates = [ALBO_BASE_URL, *ALBO_FALLBACK_URLS]
    attempts: list[dict[str, Any]] = []

    for url in candidates:
        try:
            status, final_url, raw = client.get(url)
            html = raw.decode("utf-8", errors="replace")
            soup = (
                BeautifulSoup(html, "lxml" if _has_lxml() else "html.parser")
                if BeautifulSoup is not None
                else None
            )
            title = soup.title.get_text(strip=True) if (soup and soup.title) else ""
            forms = _inspect_forms(html, final_url)
            table_headers = []
            row_count = 0
            if soup is not None:
                for tbl in soup.find_all("table"):
                    ths = [th.get_text(" ", strip=True) for th in tbl.find_all("th")]
                    trs = [tr for tr in tbl.find_all("tr") if tr.find_all("td")]
                    if ths or trs:
                        table_headers.append(ths)
                        row_count += len(trs)

            parsed_rows = parse_list_html(html, final_url)
            next_url = extract_next_page_url(html, final_url)
            sample_detail: dict[str, Any] = {}
            target_row = next(
                (r for r in parsed_rows if "ORDINANZ" in r.category.upper()),
                parsed_rows[0] if parsed_rows else None,
            )
            if target_row is not None:
                d_status, d_url, d_raw = client.get(target_row.detail_url)
                d_html = d_raw.decode("utf-8", errors="replace")
                atts = parse_detail_html(d_html, d_url)
                sample_detail = {
                    "target_source_id": target_row.source_id,
                    "status": d_status,
                    "url": d_url,
                    "attachments": [att.model_dump() for att in atts],
                    "text_excerpt": extract_detail_fallback_text(d_html)[:800],
                }

            report = {
                "requested_url": url,
                "status": status,
                "final_url": final_url,
                "page_title": title,
                "html_bytes": len(raw),
                "forms": forms,
                "table_headers": table_headers,
                "table_row_count": row_count,
                "parsed_count": len(parsed_rows),
                "next_page_url": next_url,
                "sample_rows": [r.model_dump() for r in parsed_rows[:10]],
                "sample_detail": sample_detail,
            }
            attempts.append(report)
            if status == 200 and (parsed_rows or forms):
                return {"ok": True, "primary": report, "attempts": attempts}
        except Exception as exc:
            attempts.append({"requested_url": url, "error": str(exc)})

    return {"ok": False, "attempts": attempts}


def _try_set_page_size_50(html: str, base_url: str, http: _HttpClient) -> Optional[tuple[str, str]]:
    """Use Brescia's form_page_size to fetch 50 results per page when present."""
    if BeautifulSoup is None:
        return None
    soup = BeautifulSoup(html, "lxml" if _has_lxml() else "html.parser")
    form = soup.find("form", id="form_page_size")
    if form is None:
        return None
    action = urljoin(base_url, form.get("action", ""))
    if not action:
        return None
    payload = {"hidden_page_size": "50", "hidden_page_to": "1"}
    try:
        st, u2, r2 = http.post(action, payload)
        if st == 200 and len(r2) > 1000:
            html2 = r2.decode("utf-8", errors="replace")
            if parse_list_html(html2, u2):
                return u2, html2
    except Exception as exc:
        logger.debug("Setting page size to 50 failed (%s), using default 20", exc)
    return None


def fetch_recent_ordinances(
    max_pages: int = 4,
    max_acts: int = 50,
    category_filter: Optional[str] = "ordinanz",
    client: Optional[_HttpClient] = None,
) -> list[RawOrdinance]:
    """Fetch recent traffic/roadwork ordinances from Comune di Brescia Albo Pretorio."""
    http = client or _HttpClient()
    html = ""
    current_url = ALBO_BASE_URL

    for url in (ALBO_BASE_URL, *ALBO_FALLBACK_URLS):
        try:
            status, final_url, raw = http.get(url)
            if status == 200 and len(raw) > 500:
                html = raw.decode("utf-8", errors="replace")
                current_url = final_url
                break
        except Exception as exc:
            logger.warning("Failed fetching %s: %s", url, exc)

    if not html:
        raise RuntimeError("Unable to reach any Comune di Brescia Albo Pretorio URL")

    # Try increasing page size to 50 for better coverage per request
    resized = _try_set_page_size_50(html, current_url, http)
    if resized is not None:
        current_url, html = resized

    pages_html: list[tuple[str, str]] = [(current_url, html)]
    cur_page_url, cur_page_html = current_url, html
    for _ in range(max(0, max_pages - 1)):
        next_url = extract_next_page_url(cur_page_html, cur_page_url)
        if not next_url:
            break
        try:
            st, u_next, raw_next = http.get(next_url)
            if st != 200:
                break
            next_html = raw_next.decode("utf-8", errors="replace")
            pages_html.append((u_next, next_html))
            cur_page_url, cur_page_html = u_next, next_html
        except Exception as exc:
            logger.warning("Pagination fetch failed for %s: %s", next_url, exc)
            break

    candidates: list[RawOrdinance] = []
    seen_ids: set[str] = set()
    for page_url, page_html in pages_html:
        for item in parse_list_html(page_html, page_url):
            if item.source_id in seen_ids:
                continue
            seen_ids.add(item.source_id)
            if is_traffic_candidate(item.title, item.category):
                candidates.append(item)
            if len(candidates) >= max_acts:
                break
        if len(candidates) >= max_acts:
            break

    # Populate detail page attachments and fallback metadata text
    for item in candidates:
        if item.detail_url and "downloadallegato" not in item.detail_url.lower():
            try:
                st, d_url, d_raw = http.get(item.detail_url)
                if st == 200:
                    d_html = d_raw.decode("utf-8", errors="replace")
                    atts = parse_detail_html(d_html, d_url)
                    if atts:
                        item.attachments = atts
                    fallback_txt = extract_detail_fallback_text(d_html)
                    if fallback_txt:
                        item.raw_text = fallback_txt
            except Exception as exc:
                logger.warning("Failed fetching detail %s: %s", item.detail_url, exc)
        elif not item.attachments and item.detail_url:
            item.attachments = [
                RawAttachment(
                    filename="ordinanza.pdf",
                    url=item.detail_url,
                    signed="downloadsigned=true" in item.detail_url.lower(),
                )
            ]

    return candidates


def download_attachment_bytes(url: str, client: Optional[_HttpClient] = None) -> bytes:
    """Download raw bytes for a PDF or .pdf.p7m attachment."""
    http = client or _HttpClient()
    status, _, raw = http.get(url)
    if status != 200:
        raise RuntimeError(f"Attachment download HTTP {status} for {url}")
    return raw

"""PDF and CAdES .pdf.p7m text extraction with OCR fallback."""

from __future__ import annotations

import io
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

try:
    import pdfplumber
except ImportError:  # pragma: no cover - optional in offline minimal VM
    pdfplumber = None  # type: ignore[assignment]

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover - optional in offline minimal VM
    PdfReader = None  # type: ignore[assignment]


logger = logging.getLogger(__name__)


def strip_p7m_to_pdf(data: bytes) -> bytes:
    """Extract embedded PDF bytes from a CAdES .pdf.p7m envelope if present."""
    if not data:
        return b""
    if data.lstrip().startswith(b"%PDF-"):
        idx = data.find(b"%PDF-")
        return data[idx:]

    # Try OpenSSL CMS verify (standard way to unwrap DER-encoded CAdES .p7m)
    if shutil.which("openssl"):
        for inform in ("DER", "PEM"):
            try:
                with tempfile.TemporaryDirectory() as tmpdir:
                    in_path = Path(tmpdir) / "signed.p7m"
                    out_path = Path(tmpdir) / "extracted.pdf"
                    in_path.write_bytes(data)
                    proc = subprocess.run(
                        [
                            "openssl",
                            "cms",
                            "-verify",
                            "-noverify",
                            "-inform",
                            inform,
                            "-in",
                            str(in_path),
                            "-out",
                            str(out_path),
                        ],
                        capture_output=True,
                        timeout=15,
                        check=False,
                    )
                    if proc.returncode == 0 and out_path.exists():
                        extracted = out_path.read_bytes()
                        if b"%PDF-" in extracted:
                            return extracted[extracted.find(b"%PDF-") :]
            except Exception as exc:  # pragma: no cover
                logger.debug("OpenSSL CMS unwrap (%s) failed: %s", inform, exc)

    # Pure-Python fallback: scan raw bytes for embedded %PDF- ... %%EOF
    start = data.find(b"%PDF-")
    if start != -1:
        end = data.rfind(b"%%EOF")
        if end != -1 and end > start:
            return data[start : end + len(b"%%EOF")]
        return data[start:]

    return data


def _ocr_pdf_bytes(pdf_bytes: bytes) -> str:
    """Run Italian tesseract OCR via pdftoppm when PDF is scanned images."""
    if not (shutil.which("tesseract") and shutil.which("pdftoppm")):
        return ""
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            pdf_path = tmp / "doc.pdf"
            pdf_path.write_bytes(pdf_bytes)
            subprocess.run(
                ["pdftoppm", "-png", "-r", "200", str(pdf_path), str(tmp / "page")],
                capture_output=True,
                timeout=45,
                check=False,
            )
            pages = sorted(tmp.glob("page-*.png"))
            texts: list[str] = []
            for page_img in pages[:8]:
                proc = subprocess.run(
                    ["tesseract", str(page_img), "stdout", "-l", "ita"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout:
                    texts.append(proc.stdout.strip())
            return "\n\n".join(texts)
    except Exception as exc:  # pragma: no cover
        logger.warning("OCR fallback failed: %s", exc)
        return ""


def extract_text_from_pdf_bytes(data: bytes) -> str:
    """Extract readable text from raw PDF or .pdf.p7m bytes."""
    pdf_bytes = strip_p7m_to_pdf(data)
    if not pdf_bytes.startswith(b"%PDF-"):
        return ""

    text_chunks: list[str] = []

    if pdfplumber is not None:
        try:
            with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
                for page in pdf.pages:
                    txt = page.extract_text() or ""
                    if txt.strip():
                        text_chunks.append(txt.strip())
        except Exception as exc:
            logger.debug("pdfplumber extraction failed: %s", exc)

    extracted = "\n\n".join(text_chunks).strip()

    if len(extracted.replace(" ", "").replace("\n", "")) < 80 and PdfReader is not None:
        try:
            reader = PdfReader(io.BytesIO(pdf_bytes))
            pypdf_chunks = [
                (page.extract_text() or "").strip() for page in reader.pages
            ]
            alt_text = "\n\n".join(c for c in pypdf_chunks if c).strip()
            if len(alt_text) > len(extracted):
                extracted = alt_text
        except Exception as exc:
            logger.debug("pypdf extraction failed: %s", exc)

    if len(extracted.replace(" ", "").replace("\n", "")) < 80:
        ocr_text = _ocr_pdf_bytes(pdf_bytes)
        if len(ocr_text) > len(extracted):
            extracted = ocr_text

    return extracted

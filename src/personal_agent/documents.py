from __future__ import annotations

import base64
import hashlib
import io
import math
import zipfile
from pathlib import Path

from pi_python import ImageContent, TextContent, ToolResult

from .storage.blobs import LocalBlobStore
from .voice.base import AUDIO_EXTENSIONS, MAX_AUDIO_BYTES
from .voice.service import detect_audio_mime
from .web_tools import wrap_untrusted_envelope

MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MiB cap per image
MAX_OFFICE_BYTES = 15 * 1024 * 1024  # 15 MiB cap for .docx/.pptx/.xlsx
MAX_PDF_BYTES = 20 * 1024 * 1024  # 20 MiB cap for .pdf
MAX_ZIP_ENTRIES = 2_000
MAX_ZIP_SINGLE_ENTRY_BYTES = 25 * 1024 * 1024  # 25 MiB per zip entry
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024  # 50 MiB total uncompressed XML
MAX_ZIP_COMPRESSION_RATIO = 100.0  # Reject extreme expansion ratios on >1 MiB entries

MAX_IMAGE_EDGE_PX = 1568  # Anthropic Vision recommended max dimension
MAX_PDF_TEXT_PAGES_DEFAULT = 5
MAX_PDF_IMAGE_PAGES = 4
MAX_PDF_PAGE_PIXELS = 4_000_000  # ~16 MiB RGBA max per rendered PDF page
MAX_PDF_TOTAL_PIXELS = 12_000_000  # ~48 MiB RGBA max across all pages in one call
MAX_XLSX_ROWS_PER_SHEET = 200
MAX_XLSX_COLS = 30
MAX_DOC_CHARS = 32_000

IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
OFFICE_EXTENSIONS: frozenset[str] = frozenset({".docx", ".pptx", ".xlsx"})
PDF_EXTENSIONS: frozenset[str] = frozenset({".pdf"})
RICH_DOCUMENT_EXTENSIONS: frozenset[str] = (
    IMAGE_EXTENSIONS | OFFICE_EXTENSIONS | PDF_EXTENSIONS | AUDIO_EXTENSIONS
)


def max_bytes_for_extension(ext: str) -> int | None:
    lower = ext.lower()
    if lower in IMAGE_EXTENSIONS:
        return MAX_IMAGE_BYTES
    if lower in OFFICE_EXTENSIONS:
        return MAX_OFFICE_BYTES
    if lower in PDF_EXTENSIONS:
        return MAX_PDF_BYTES
    if lower in AUDIO_EXTENSIONS:
        return MAX_AUDIO_BYTES
    return None


def parsed_cache_key(ext: str, raw: bytes) -> str:
    digest = hashlib.sha256(f"{ext.lower()}\0".encode("utf-8") + raw).hexdigest()
    return f"parsed/{digest[:2]}/{digest}.md"


def write_parsed_cache(blobs: LocalBlobStore, key: str, markdown_text: str) -> None:
    """Atomically store converted/transcribed Markdown in LocalBlobStore."""
    import os
    import tempfile

    dest = blobs._resolve_key(key)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}-", dir=dest.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(markdown_text)
            handle.flush()
        os.replace(tmp_name, dest)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def check_rich_document_size(size_bytes: int, *, filename: str, label: str) -> None:
    limit = max_bytes_for_extension(Path(filename).suffix)
    if limit is not None and size_bytes > limit:
        raise ValueError(
            f"Document '{label}' is too large ({size_bytes} bytes; max {limit} bytes)."
        )


def _validate_office_zip(raw: bytes, *, label: str) -> None:
    """Inspect Office OOXML archive metadata before parsing to block ZIP bombs."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise ValueError(
                    f"Office archive '{label}' has too many ZIP entries ({len(infos)} > {MAX_ZIP_ENTRIES})."
                )
            total_uncompressed = 0
            for info in infos:
                if info.file_size > MAX_ZIP_SINGLE_ENTRY_BYTES:
                    raise ValueError(
                        f"Office archive '{label}' entry '{info.filename}' uncompressed size "
                        f"({info.file_size} bytes) exceeds limit ({MAX_ZIP_SINGLE_ENTRY_BYTES} bytes)."
                    )
                if info.file_size > 1024 * 1024 and info.compress_size > 0:
                    ratio = info.file_size / float(info.compress_size)
                    if ratio > MAX_ZIP_COMPRESSION_RATIO:
                        raise ValueError(
                            f"Office archive '{label}' rejected as suspected ZIP bomb "
                            f"(entry '{info.filename}' expansion ratio {ratio:.1f}x > {MAX_ZIP_COMPRESSION_RATIO:.0f}x)."
                        )
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        f"Office archive '{label}' total uncompressed size exceeds limit "
                        f"({MAX_ZIP_UNCOMPRESSED_BYTES} bytes)."
                    )
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Office document '{label}' is not a valid ZIP/OOXML archive.") from exc


def detect_image_mime(raw: bytes) -> str | None:
    """Validate image magic bytes to prevent spoofed file extensions."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def _maybe_resize_image(raw: bytes, mime: str) -> tuple[bytes, str]:
    """Downscale oversized raster images (longest edge > 1568px) to save multimodal tokens."""
    if mime == "image/gif":
        return raw, mime
    try:
        from PIL import Image
    except ImportError:
        return raw, mime
    try:
        with Image.open(io.BytesIO(raw)) as img:
            w, h = img.size
            if max(w, h) <= MAX_IMAGE_EDGE_PX:
                return raw, mime
            scale = MAX_IMAGE_EDGE_PX / float(max(w, h))
            new_size = (max(1, int(w * scale)), max(1, int(h * scale)))
            resized = img.resize(new_size, Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            if mime == "image/jpeg":
                if resized.mode not in ("RGB", "L"):
                    resized = resized.convert("RGB")
                resized.save(buf, format="JPEG", quality=85)
                return buf.getvalue(), "image/jpeg"
            resized.save(buf, format="PNG")
            return buf.getvalue(), "image/png"
    except Exception:
        return raw, mime


IMAGE_SUFFIX_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def build_image_tool_result(
    raw: bytes,
    *,
    label: str,
    blobs: LocalBlobStore | None = None,
) -> ToolResult:
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError(
            f"Image '{label}' is too large ({len(raw)} bytes; max {MAX_IMAGE_BYTES} bytes)."
        )
    mime = detect_image_mime(raw)
    if mime is None:
        raise ValueError(f"File '{label}' does not have valid PNG/JPEG/WEBP/GIF image headers.")
    artifact_suffix = ""
    if blobs is not None:
        stored = blobs.put_bytes(raw, namespace="screenshots", suffix=IMAGE_SUFFIX_BY_MIME[mime])
        artifact_suffix = f", artifact_id={stored.artifact_id}"
    optimized, out_mime = _maybe_resize_image(raw, mime)
    b64 = base64.b64encode(optimized).decode("ascii")
    size_kb = max(1, round(len(optimized) / 1024))
    return ToolResult(
        content=[
            TextContent(f"# Image: {label} ({out_mime}, {size_kb} KB{artifact_suffix})"),
            ImageContent(data=b64, mime_type=out_mime),
        ]
    )


def parse_page_spec(pages: str, total_pages: int, *, max_pages: int) -> list[int]:
    """Parse 1-based page specification like '1-5' or '1,3,5-6' into sorted 0-based page indices."""
    if total_pages <= 0:
        return []
    clean = pages.strip()
    if not clean:
        end = min(total_pages, max_pages)
        return list(range(0, end))
    selected: list[int] = []
    seen: set[int] = set()
    for part in clean.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            start_s, _, end_s = token.partition("-")
            if not start_s.strip().isdigit() or not end_s.strip().isdigit():
                raise ValueError(f"Invalid page range '{token}'; use formats like '1-5' or '1,3,5'.")
            start_p, end_p = int(start_s.strip()), int(end_s.strip())
            if start_p < 1 or end_p < start_p:
                raise ValueError(f"Invalid page range '{token}'.")
            for p in range(start_p, min(end_p, total_pages) + 1):
                if p - 1 not in seen:
                    seen.add(p - 1)
                    selected.append(p - 1)
        else:
            if not token.isdigit():
                raise ValueError(f"Invalid page number '{token}'.")
            p = int(token)
            if 1 <= p <= total_pages and (p - 1) not in seen:
                seen.add(p - 1)
                selected.append(p - 1)
    if not selected:
        raise ValueError(f"Page spec '{pages}' matched no pages (document has {total_pages} page(s)).")
    if len(selected) > max_pages:
        raise ValueError(
            f"Requested {len(selected)} pages, exceeding single-call limit of {max_pages}. Narrow the `pages` range."
        )
    return selected


def _md_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    norm = [r + [""] * (width - len(r)) for r in rows]
    clean_rows = [[" ".join(str(c).split()).replace("|", "\\|") for c in r] for r in norm]
    header = "| " + " | ".join(clean_rows[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = ["| " + " | ".join(r) + " |" for r in clean_rows[1:]]
    return "\n".join([header, sep, *body])


def _extract_docx_markdown(raw: bytes) -> str:
    import docx  # type: ignore[import-untyped]

    doc = docx.Document(io.BytesIO(raw))
    blocks: list[str] = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style_name = (para.style.name or "").lower() if para.style else ""
        if style_name.startswith("heading"):
            digits = "".join(ch for ch in style_name if ch.isdigit())
            level = max(1, min(int(digits) if digits else 2, 6))
            blocks.append(f"{'#' * level} {text}")
        else:
            blocks.append(text)
    for table in doc.tables:
        rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
        if rows:
            blocks.append(_md_table(rows))
    return "\n\n".join(blocks).strip() or "(empty Word document)"


def _extract_pptx_markdown(raw: bytes) -> str:
    from pptx import Presentation  # type: ignore[import-untyped]

    prs = Presentation(io.BytesIO(raw))
    slides_out: list[str] = []
    for idx, slide in enumerate(prs.slides, start=1):
        parts: list[str] = [f"## Slide {idx}"]
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                text = "\n".join(p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip())
                if text:
                    parts.append(text)
            if getattr(shape, "has_table", False):
                rows = [[cell.text.strip() for cell in row.cells] for row in shape.table.rows]
                if rows:
                    parts.append(_md_table(rows))
        if getattr(slide, "has_notes_slide", False) and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append(f"> Speaker notes: {notes}")
        slides_out.append("\n\n".join(parts))
    return "\n\n---\n\n".join(slides_out).strip() or "(empty PowerPoint presentation)"


def _extract_xlsx_markdown(raw: bytes) -> str:
    import openpyxl  # type: ignore[import-untyped]

    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    try:
        sheets_out: list[str] = []
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows: list[list[str]] = []
            truncated_rows = False
            for r_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if r_idx > MAX_XLSX_ROWS_PER_SHEET:
                    truncated_rows = True
                    break
                vals = ["" if v is None else str(v) for v in row[:MAX_XLSX_COLS]]
                if any(v.strip() for v in vals):
                    rows.append(vals)
            body = _md_table(rows) if rows else "(empty sheet)"
            if truncated_rows:
                body += f"\n\n... [truncated after {MAX_XLSX_ROWS_PER_SHEET} rows]"
            sheets_out.append(f"## Sheet: {sheet_name}\n\n{body}")
        return "\n\n".join(sheets_out).strip() or "(empty workbook)"
    finally:
        wb.close()


def _extract_pdf_text(raw: bytes, *, pages: str) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw))
    total = len(reader.pages)
    if total == 0:
        return "(empty PDF document)"
    indices = parse_page_spec(pages, total, max_pages=20 if pages.strip() else MAX_PDF_TEXT_PAGES_DEFAULT)
    sections: list[str] = []
    low_text_pages: list[int] = []
    for idx in indices:
        txt = (reader.pages[idx].extract_text() or "").strip()
        if len(txt) < 20:
            low_text_pages.append(idx + 1)
        sections.append(f"## Page {idx + 1} of {total}\n\n{txt or '(no extractable text on this page)'}")
    footer_notes: list[str] = []
    if not pages.strip() and total > len(indices):
        footer_notes.append(
            f"[Showing pages 1-{len(indices)} of {total}. Pass pages='{len(indices) + 1}-{min(total, len(indices) + 5)}' to read more.]"
        )
    if low_text_pages:
        sample = ",".join(str(p) for p in low_text_pages[:4])
        footer_notes.append(
            f"[Page(s) {sample} have very little text (possibly scanned/diagram); call again with as_images=True and pages='{sample}' to inspect visually.]"
        )
    body = "\n\n".join(sections)
    if footer_notes:
        body += "\n\n" + "\n".join(footer_notes)
    return body


def compute_safe_pdf_render_scale(
    width_pt: float,
    height_pt: float,
    *,
    max_edge_px: int = MAX_IMAGE_EDGE_PX,
    max_page_pixels: int = MAX_PDF_PAGE_PIXELS,
    default_scale: float = 1.5,
) -> tuple[float, int, int]:
    """Compute a memory-safe pypdfium2 render scale bounded by longest edge and total pixel count."""
    if not (math.isfinite(width_pt) and math.isfinite(height_pt)) or width_pt <= 0 or height_pt <= 0:
        raise ValueError(f"Invalid PDF page dimensions: {width_pt}x{height_pt} pt.")
    longest = max(width_pt, height_pt)
    scale = min(default_scale, max_edge_px / float(longest))
    est_w = max(1, math.ceil(width_pt * scale))
    est_h = max(1, math.ceil(height_pt * scale))
    if est_w * est_h > max_page_pixels:
        scale *= math.sqrt(max_page_pixels / float(est_w * est_h))
        est_w = max(1, math.ceil(width_pt * scale))
        est_h = max(1, math.ceil(height_pt * scale))
    return scale, est_w, est_h


def _render_pdf_pages_as_images(raw: bytes, *, label: str, pages: str) -> ToolResult:
    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    pdf = pdfium.PdfDocument(raw)
    try:
        total = len(pdf)
        if total == 0:
            return ToolResult(content=[TextContent(f"# PDF: {label} (0 pages)")])
        indices = parse_page_spec(pages, total, max_pages=MAX_PDF_IMAGE_PAGES)
        blocks: list[TextContent | ImageContent] = [
            TextContent(
                f"# PDF Visual Pages: {label} (pages {', '.join(str(i + 1) for i in indices)} of {total})"
            )
        ]
        total_pixels = 0
        for idx in indices:
            page = pdf[idx]
            try:
                w_pt, h_pt = page.get_size()
                scale, est_w, est_h = compute_safe_pdf_render_scale(w_pt, h_pt)
                page_pixels = est_w * est_h
                if page_pixels > MAX_PDF_PAGE_PIXELS or (total_pixels + page_pixels) > MAX_PDF_TOTAL_PIXELS:
                    raise ValueError(
                        f"PDF '{label}' page {idx + 1} exceeds safe rendering pixel budget "
                        f"({est_w}x{est_h} px)."
                    )
                total_pixels += page_pixels
                bitmap = page.render(scale=scale)
                try:
                    pil_img = bitmap.to_pil()
                    buf = io.BytesIO()
                    pil_img.save(buf, format="PNG")
                finally:
                    bitmap.close()
            finally:
                page.close()
            optimized, out_mime = _maybe_resize_image(buf.getvalue(), "image/png")
            blocks.append(ImageContent(data=base64.b64encode(optimized).decode("ascii"), mime_type=out_mime))
        return ToolResult(content=blocks)
    finally:
        pdf.close()


def _paginate_markdown(
    markdown_text: str,
    *,
    label: str,
    offset: int = 1,
    limit: int = 400,
    max_chars: int = MAX_DOC_CHARS,
) -> str:
    lines = markdown_text.splitlines()
    if not lines:
        return wrap_untrusted_envelope("untrusted_file_data", "(empty)", name=label)
    start = max(1, offset)
    end = min(len(lines), start + max(1, limit) - 1)
    numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1)]
    header = f"# {label} (converted lines {start}-{end} of {len(lines)})\n"
    content = header + "\n".join(numbered)
    if len(content) > max_chars:
        content = content[:max_chars] + f"\n... [truncated {len(content) - max_chars} chars] ..."
    return wrap_untrusted_envelope("untrusted_file_data", content, name=label)


def read_rich_document(
    raw: bytes,
    *,
    filename: str,
    label: str,
    offset: int = 1,
    limit: int = 400,
    max_chars: int = MAX_DOC_CHARS,
    pages: str = "",
    as_images: bool = False,
    blobs: LocalBlobStore | None = None,
    register_screenshot_artifact: bool = False,
) -> ToolResult | str | None:
    """Handle images (ImageContent), Office docs (.docx/.pptx/.xlsx -> Markdown), and PDFs (text or page images).

    Returns None when filename is not a recognized rich document or image extension (caller handles plain text).
    """
    ext = Path(filename).suffix.lower()
    if ext not in RICH_DOCUMENT_EXTENSIONS:
        return None

    check_rich_document_size(len(raw), filename=filename, label=label)

    if ext in IMAGE_EXTENSIONS:
        return build_image_tool_result(
            raw,
            label=label,
            blobs=blobs if register_screenshot_artifact else None,
        )

    if ext in AUDIO_EXTENSIONS:
        if detect_audio_mime(raw, filename) is None:
            raise ValueError(f"Audio file '{label}' has invalid or unsupported audio content.")
        cached_audio_key = parsed_cache_key(ext, raw)
        if blobs is not None and blobs.exists(cached_audio_key):
            try:
                cached_md = blobs.get_text(cached_audio_key)
                return _paginate_markdown(
                    cached_md, label=label, offset=offset, limit=limit, max_chars=max_chars
                )
            except Exception:
                pass
        notice = (
            f"# 音频附件：{label}\n\n"
            "该音频尚未转写。请在桌面端「设置 -> 语音输入」中启用语音转写服务后重新上传，"
            "即可自动完成转写并供对话和记忆检索使用。"
        )
        return _paginate_markdown(notice, label=label, offset=offset, limit=limit, max_chars=max_chars)

    if ext in PDF_EXTENSIONS:
        if as_images:
            return _render_pdf_pages_as_images(raw, label=label, pages=pages)
        extracted = _extract_pdf_text(raw, pages=pages)
        return _paginate_markdown(extracted, label=label, offset=offset, limit=limit, max_chars=max_chars)

    # Office documents: pre-validate OOXML ZIP structure against ZIP bombs before XML parsing
    _validate_office_zip(raw, label=label)

    # Cache converted Markdown in LocalBlobStore by sha256 to avoid repeated XML parsing
    cached_key = parsed_cache_key(ext, raw)
    markdown_text: str | None = None
    if blobs is not None and blobs.exists(cached_key):
        try:
            markdown_text = blobs.get_text(cached_key)
        except Exception:
            markdown_text = None

    if markdown_text is None:
        if ext == ".docx":
            markdown_text = _extract_docx_markdown(raw)
        elif ext == ".pptx":
            markdown_text = _extract_pptx_markdown(raw)
        elif ext == ".xlsx":
            markdown_text = _extract_xlsx_markdown(raw)
        else:
            return None
        if blobs is not None:
            try:
                write_parsed_cache(blobs, cached_key, markdown_text)
            except Exception:
                pass

    return _paginate_markdown(markdown_text, label=label, offset=offset, limit=limit, max_chars=max_chars)

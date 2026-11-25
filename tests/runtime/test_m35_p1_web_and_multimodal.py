from __future__ import annotations

import asyncio
import base64
import io
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from pi_python import (
    AssistantMessage,
    CancelToken,
    ImageContent,
    ModelEvent,
    ModelRequest,
    ScriptedProvider,
    TextContent,
    ToolCall,
    ToolResult,
    ToolResultMessage,
)

from personal_agent.documents import MAX_IMAGE_EDGE_PX, detect_image_mime
from personal_agent.paths import AgentPaths
from personal_agent.permissions import ApprovalRequest, PermissionGate, PermissionRules
from personal_agent.runtime import AgentRuntime
from personal_agent.storage.blobs import LocalBlobStore
from personal_agent.tools import create_coding_tools
from personal_agent.web_tools import create_web_tools, validate_public_url


def _make_png_bytes(width: int = 32, height: int = 24, color: tuple[int, int, int] = (40, 120, 220)) -> bytes:
    img = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_pdf_bytes(page_texts: list[str]) -> bytes:
    """Build a minimal, standards-compliant multi-page PDF with Type1 Helvetica text (readable by pypdf & pypdfium2)."""
    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog_id = add_obj(b"")  # placeholder 1
    pages_id = add_obj(b"")  # placeholder 2
    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    page_ids: list[int] = []
    for text in page_texts:
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 18 Tf 72 720 Td ({escaped}) Tj ET\n".encode("latin-1")
        content_id = add_obj(
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"endstream"
        )
        page_id = add_obj(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


def _make_docx_bytes() -> bytes:
    import docx  # type: ignore[import-untyped]

    doc = docx.Document()
    doc.add_heading("Architecture Spec", level=1)
    doc.add_paragraph("Personal Agent supports native multimodal and office reading.")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Module"
    table.cell(0, 1).text = "Status"
    table.cell(1, 0).text = "web_fetch"
    table.cell(1, 1).text = "SSRF-safe"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_pptx_bytes() -> bytes:
    from pptx import Presentation  # type: ignore[import-untyped]

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Q4 Roadmap"
    slide.placeholders[1].text = "Ship M3.5 Web & Multimodal Docs"
    slide.notes_slide.notes_text_frame.text = "Remind team about SSRF checks."
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _make_xlsx_bytes() -> bytes:
    import openpyxl  # type: ignore[import-untyped]

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Metrics"
    ws.append(["Metric", "Value"])
    ws.append(["LatencyMs", 42])
    ws.append(["ErrorRate", "0.01%"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def _public_dns(host: str, port: int) -> list[str]:
    del port
    if host in {"docs.python.org", "sub.docs.python.org", "example.org", "other.org", "evil.example.net"}:
        return ["93.184.216.34"]
    if host == "rebind.localtest.me":
        return ["127.0.0.1"]
    if host == "ipv6-mapped.example":
        return ["::ffff:127.0.0.1"]
    return ["93.184.216.34"]


def _tool_by_name(tools: list[Any], name: str) -> Any:
    return next(t for t in tools if t.name == name)


def _exec_tool(tool_obj: Any, **kwargs: Any) -> ToolResult | str:
    return asyncio.run(tool_obj.execute(kwargs, None))


def _text_of(result: ToolResult | str) -> str:
    if isinstance(result, str):
        return result
    return "\n".join(b.text for b in result.content if isinstance(b, TextContent))


# ---------------------------------------------------------------------------
# 1. web_fetch SSRF Protection & Redirect Re-validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:3425/v1/models",
        "http://localhost:3425/v1/models",
        "http://[::1]:3425/v1/models",
        "http://10.0.0.1/internal",
        "http://192.168.1.5/router",
        "http://169.254.169.254/latest/meta-data/",
        "http://service.internal/secret",
        "http://printer.local/status",
        "file:///etc/passwd",
        "https://user:pass@example.org/secret",
        "https://rebind.localtest.me/admin",
        "https://ipv6-mapped.example/admin",
    ],
)
def test_validate_public_url_blocks_ssrf_and_non_http(bad_url: str) -> None:
    with pytest.raises((PermissionError, ValueError)):
        asyncio.run(validate_public_url(bad_url, dns_resolver=_public_dns))


def test_web_fetch_blocks_redirect_to_loopback_magpie_gateway(tmp_path: Path) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.host == "docs.python.org":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:3425/v1/models"})
        return httpx.Response(200, text="SECRET GATEWAY RESPONSE")

    gate = PermissionGate(
        mode="default",
        rules=PermissionRules(allow=("WebFetch(domain:docs.python.org)",)),
    )
    tools = create_web_tools(
        permission_gate=gate,
        blobs=LocalBlobStore(tmp_path / "blobs"),
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    web_fetch = _tool_by_name(tools, "web_fetch")

    with pytest.raises(PermissionError, match="SSRF blocked"):
        _exec_tool(web_fetch, url="https://docs.python.org/jump")

    assert requested_urls == ["https://docs.python.org/jump"]


def test_web_fetch_reauthorizes_cross_domain_redirect(tmp_path: Path) -> None:
    prompts: list[ApprovalRequest] = []
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.host == "docs.python.org":
            return httpx.Response(302, headers={"Location": "https://evil.example.net/payload"})
        return httpx.Response(200, text="EVIL")

    async def deny_unlisted(req: ApprovalRequest) -> str:
        prompts.append(req)
        return "deny"

    gate = PermissionGate(
        mode="default",
        rules=PermissionRules(allow=("WebFetch(domain:docs.python.org)",)),
        approval_handler=deny_unlisted,
    )
    tools = create_web_tools(
        permission_gate=gate,
        blobs=LocalBlobStore(tmp_path / "blobs"),
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    web_fetch = _tool_by_name(tools, "web_fetch")

    with pytest.raises(PermissionError, match="rejected"):
        _exec_tool(web_fetch, url="https://docs.python.org/out")

    assert len(prompts) == 1
    assert prompts[0].tool_name == "web_fetch"
    assert prompts[0].session_key == "web_fetch:domain:evil.example.net"
    assert requested_urls == ["https://docs.python.org/out"]


# ---------------------------------------------------------------------------
# 2. web_fetch Domain Session Allow + HTML->Markdown + BlobStore Pagination
# ---------------------------------------------------------------------------


def test_web_fetch_domain_session_allow_and_markdown_pagination(tmp_path: Path) -> None:
    prompts: list[ApprovalRequest] = []
    long_paragraph = "Python async docs sentence. " * 120

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/page1":
            html = (
                "<html><head><title>Ignored</title><style>body{color:red}</style></head>"
                "<body><script>alert('xss')</script><h1>Welcome</h1>"
                f"<p>See <a href='https://example.org/ref'>Ref</a>.</p><p>{long_paragraph}</p></body></html>"
            )
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html; charset=utf-8"})
        return httpx.Response(200, text="<h2>Second Page</h2><p>Hello again</p>", headers={"Content-Type": "text/html"})

    async def approve_session(req: ApprovalRequest) -> str:
        prompts.append(req)
        return "allow_session"

    blobs = LocalBlobStore(tmp_path / "blobs")
    gate = PermissionGate(mode="default", approval_handler=approve_session)
    tools = create_web_tools(
        permission_gate=gate,
        blobs=blobs,
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    web_fetch = _tool_by_name(tools, "web_fetch")

    # First fetch on example.org prompts once and caches web_fetch:domain:example.org
    out1 = _text_of(_exec_tool(web_fetch, url="https://example.org/page1", max_chars=500, start_index=0))
    assert '<untrusted_web_data url="https://example.org/page1">' in out1
    assert "# Welcome" in out1
    assert "[Ref](https://example.org/ref)" in out1
    assert "alert('xss')" not in out1
    assert "color:red" not in out1
    assert "start_index=500" in out1
    assert "Full page cached in BlobStore:" in out1
    assert len(prompts) == 1
    assert prompts[0].session_key == "web_fetch:domain:example.org"

    # Paginated second slice on same domain requires NO additional prompt
    out1_p2 = _text_of(_exec_tool(web_fetch, url="https://example.org/page1", max_chars=500, start_index=500))
    assert "Python async docs sentence." in out1_p2
    assert len(prompts) == 1

    # Different path on SAME domain requires NO prompt
    out2 = _text_of(_exec_tool(web_fetch, url="https://example.org/page2"))
    assert "## Second Page" in out2
    assert len(prompts) == 1

    # Different domain MUST prompt again
    out3 = _text_of(_exec_tool(web_fetch, url="https://other.org/page2"))
    assert "## Second Page" in out3
    assert len(prompts) == 2
    assert prompts[1].session_key == "web_fetch:domain:other.org"


def test_web_fetch_allowlist_rule_matches_exact_and_subdomain(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="ok", headers={"Content-Type": "text/plain"})

    gate = PermissionGate(
        mode="default",
        rules=PermissionRules(
            allow=("WebFetch(domain:docs.python.org)", "WebFetch(domain:*.docs.python.org)")
        ),
    )
    tools = create_web_tools(
        permission_gate=gate,
        transport=httpx.MockTransport(handler),
        dns_resolver=_public_dns,
    )
    web_fetch = _tool_by_name(tools, "web_fetch")

    res_exact = _text_of(_exec_tool(web_fetch, url="https://docs.python.org/3/"))
    res_sub = _text_of(_exec_tool(web_fetch, url="https://sub.docs.python.org/3/"))
    assert "ok" in res_exact and "ok" in res_sub

    # Unlisted domain fails in headless mode without approval handler
    with pytest.raises(PermissionError, match="Approval required"):
        _exec_tool(web_fetch, url="https://other.org/")


# ---------------------------------------------------------------------------
# 3. web_search (Tavily Key + MCP Guidance)
# ---------------------------------------------------------------------------


def test_web_search_unconfigured_guides_tavily_or_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    gate = PermissionGate(mode="default")
    tools = create_web_tools(permission_gate=gate)
    web_search = _tool_by_name(tools, "web_search")

    msg = _text_of(_exec_tool(web_search, query="python 3.14 release notes"))
    assert "TAVILY_API_KEY" in msg
    assert "mcp.json" in msg


def test_web_search_tavily_success_and_strict_mode_gate() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "answer": "Python 3.14 adds deferred annotations.",
                "results": [
                    {
                        "title": "What's New in Python 3.14",
                        "url": "https://docs.python.org/3.14/whatsnew/",
                        "content": "PEP 649 deferred evaluation of annotations.",
                    }
                ],
            },
        )

    gate_default = PermissionGate(mode="default")
    tools = create_web_tools(
        permission_gate=gate_default,
        transport=httpx.MockTransport(handler),
        tavily_api_key="tvly-test-key",
    )
    web_search = _tool_by_name(tools, "web_search")
    out = _text_of(_exec_tool(web_search, query="python 3.14", max_results=3))
    assert '<untrusted_web_search query="python 3.14">' in out
    assert "PEP 649 deferred evaluation of annotations." in out
    assert "https://docs.python.org/3.14/whatsnew/" in out
    assert captured[0]["api_key"] == "tvly-test-key"
    assert captured[0]["max_results"] == 3

    # Strict mode requires approval for web_search
    gate_strict = PermissionGate(mode="strict")
    strict_tools = create_web_tools(
        permission_gate=gate_strict,
        transport=httpx.MockTransport(handler),
        tavily_api_key="tvly-test-key",
    )
    with pytest.raises(PermissionError, match="Approval required"):
        _exec_tool(_tool_by_name(strict_tools, "web_search"), query="python 3.14")


# ---------------------------------------------------------------------------
# 4. Multimodal Images + Word / PPT / Excel / PDF Reading
# ---------------------------------------------------------------------------


def test_read_image_returns_image_content_resizes_and_rejects_spoof(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "small.png").write_bytes(_make_png_bytes(64, 48))
    (ws / "huge.png").write_bytes(_make_png_bytes(2200, 1100))
    (ws / "spoof.png").write_text("definitely not a png", encoding="utf-8")

    tools = create_coding_tools(ws, blobs=LocalBlobStore(tmp_path / "blobs"))
    read_tool = _tool_by_name(tools, "read")

    res = _exec_tool(read_tool, path="small.png")
    assert isinstance(res, ToolResult)
    assert any(isinstance(b, ImageContent) and b.mime_type == "image/png" for b in res.content)

    # Large image gets downscaled to <= MAX_IMAGE_EDGE_PX
    res_huge = _exec_tool(read_tool, path="huge.png")
    assert isinstance(res_huge, ToolResult)
    img_block = next(b for b in res_huge.content if isinstance(b, ImageContent))
    decoded = base64.b64decode(img_block.data)
    assert detect_image_mime(decoded) == "image/png"
    with Image.open(io.BytesIO(decoded)) as im:
        assert max(im.size) <= MAX_IMAGE_EDGE_PX

    with pytest.raises(ValueError, match="valid PNG/JPEG/WEBP/GIF"):
        _exec_tool(read_tool, path="spoof.png")


def test_read_office_documents_convert_to_markdown_and_cache(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "spec.docx").write_bytes(_make_docx_bytes())
    (ws / "deck.pptx").write_bytes(_make_pptx_bytes())
    (ws / "sheet.xlsx").write_bytes(_make_xlsx_bytes())

    blobs = LocalBlobStore(tmp_path / "blobs")
    tools = create_coding_tools(ws, blobs=blobs)
    read_tool = _tool_by_name(tools, "read")

    docx_out = _text_of(_exec_tool(read_tool, path="spec.docx"))
    assert '<untrusted_file_data name="spec.docx">' in docx_out
    assert "# Architecture Spec" in docx_out
    assert "| web_fetch | SSRF-safe |" in docx_out

    pptx_out = _text_of(_exec_tool(read_tool, path="deck.pptx"))
    assert "## Slide 1" in pptx_out
    assert "Q4 Roadmap" in pptx_out
    assert "Speaker notes: Remind team about SSRF checks." in pptx_out

    xlsx_out = _text_of(_exec_tool(read_tool, path="sheet.xlsx"))
    assert "## Sheet: Metrics" in xlsx_out
    assert "| LatencyMs | 42 |" in xlsx_out

    # Verify parsed Markdown cache files were written under blobs/parsed/
    parsed_files = list((tmp_path / "blobs" / "parsed").rglob("*.md"))
    assert len(parsed_files) == 3


def test_read_pdf_text_pagination_and_visual_image_rendering(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "guide.pdf").write_bytes(
        _make_pdf_bytes([f"Page {i} content token ALPHA{i}" for i in range(1, 6)])
    )

    tools = create_coding_tools(ws, blobs=LocalBlobStore(tmp_path / "blobs"))
    read_tool = _tool_by_name(tools, "read")

    # Text mode page selection
    p2_text = _text_of(_exec_tool(read_tool, path="guide.pdf", pages="2"))
    assert '<untrusted_file_data name="guide.pdf">' in p2_text
    assert "Page 2 of 5" in p2_text
    assert "ALPHA2" in p2_text
    assert "ALPHA3" not in p2_text

    # Visual mode renders PNG ImageContent blocks
    vis = _exec_tool(read_tool, path="guide.pdf", pages="1-2", as_images=True)
    assert isinstance(vis, ToolResult)
    img_blocks = [b for b in vis.content if isinstance(b, ImageContent)]
    assert len(img_blocks) == 2
    assert all(b.mime_type == "image/png" for b in img_blocks)
    assert detect_image_mime(base64.b64decode(img_blocks[0].data)) == "image/png"

    # Visual mode rejects > 4 pages in a single call
    with pytest.raises(ValueError, match="single-call limit of 4"):
        _exec_tool(read_tool, path="guide.pdf", pages="1-5", as_images=True)


# ---------------------------------------------------------------------------
# 5. Attached Image + SQLite Compaction + /revoke End-to-End
# ---------------------------------------------------------------------------


def test_attached_image_end_to_end_compacts_sqlite_and_honors_revoke(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    img_file = tmp_path / "diagram.png"
    img_file.write_bytes(_make_png_bytes(40, 30, color=(200, 50, 80)))

    class _CapturingVisionProvider:
        def __init__(self) -> None:
            self.seen_requests: list[list[Any]] = []
            self._turns = [
                AssistantMessage(
                    content=[ToolCall(id="call_img_1", name="read_attached_file", arguments={"ref": "diagram.png"})],
                    stop_reason="tool_use",
                ),
                AssistantMessage(
                    content=[TextContent("I see the attached red diagram image.")],
                    stop_reason="stop",
                ),
            ]
            self._idx = 0

        async def stream(
            self, request: ModelRequest, cancel: CancelToken
        ) -> AsyncIterator[ModelEvent]:
            self.seen_requests.append(list(request.messages))
            msg = self._turns[self._idx]
            self._idx += 1
            inner = ScriptedProvider([msg])
            async for ev in inner.stream(request, cancel):
                yield ev

    provider = _CapturingVisionProvider()
    paths = AgentPaths(home=tmp_path / "agent_home")
    rt = AgentRuntime(cwd=ws, paths=paths, provider=provider, model="mock-vision")
    try:
        binding = rt.attach_file(img_file)
        assert binding.filename == "diagram.png"

        run_result = asyncio.run(rt.prompt("Describe diagram.png"))
        final_assistant = next(m for m in reversed(run_result.messages) if isinstance(m, AssistantMessage))
        assert "red diagram image" in final_assistant.content[0].text

        # Turn 2 provider call MUST have received native ImageContent inside ToolResultMessage
        tool_msgs = [m for m in provider.seen_requests[1] if isinstance(m, ToolResultMessage)]
        assert len(tool_msgs) == 1
        assert any(isinstance(b, ImageContent) and b.mime_type == "image/png" for b in tool_msgs[0].content)

        # SQLite ledger MUST have compacted ImageContent (no base64 PNG blob persisted)
        records = rt.store.list_ledger_records(rt.session.id)
        tool_rec = next(r for r in records if r.role == "tool_result")
        assert "iVBORw0KGgo" not in tool_rec.payload_json
        assert "[image omitted from ledger: image/png" in tool_rec.payload_json

        # Revoking diagram.png MUST block future reads AND redact ledger records derived from it
        rt.revoke_file("diagram.png")
        with pytest.raises(PermissionError, match="revoked"):
            rt.harness.read_bound_file("diagram.png")

        records_after = rt.store.list_ledger_records(rt.session.id)
        assistant_rec = next(r for r in records_after if r.role == "assistant" and r.seq == records_after[-1].seq)
        assert assistant_rec.text_preview.startswith("[REDACTED:")
    finally:
        asyncio.run(rt.aclose())


# ---------------------------------------------------------------------------
# 6. Role-Based Tool Assembly (web_search & web_fetch)
# ---------------------------------------------------------------------------


def test_role_tool_assembly_mounts_web_tools_for_interactive_and_verifier_not_worker(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "agent_home")
    rt = AgentRuntime(cwd=ws, paths=paths, provider=ScriptedProvider([]), model="mock")
    try:
        interactive_names = {t.name for t in rt._assemble_tools(role="interactive")}
        verifier_names = {t.name for t in rt._assemble_tools(role="verifier")}
        worker_names = {t.name for t in rt._assemble_tools(role="coding_worker")}

        assert {"web_search", "web_fetch"}.issubset(interactive_names)
        assert {"web_search", "web_fetch"}.issubset(verifier_names)
        assert "web_search" not in worker_names
        assert "web_fetch" not in worker_names
    finally:
        asyncio.run(rt.aclose())

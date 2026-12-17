from pathlib import Path

from copanion.tools.browser.tools import FetchPDFTool


def test_fetch_pdf_resolves_local_file_urls_and_paths(tmp_path: Path):
    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")

    tool = FetchPDFTool()

    assert tool._resolve_local_pdf_path(pdf_path.as_uri()) == pdf_path
    assert tool._resolve_local_pdf_path(str(pdf_path)) == pdf_path
    assert tool._resolve_local_pdf_path("https://example.com/paper.pdf") is None


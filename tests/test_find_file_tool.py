import pytest

from copanion.core.exceptions import ShellError
from copanion.tools.shell.tools import FindFileTool


@pytest.mark.asyncio
async def test_find_file_uses_python_filesystem_api(tmp_path):
    nested = tmp_path / "a dir"
    nested.mkdir()
    match = nested / "target file.md"
    match.write_text("hello", encoding="utf-8")
    (tmp_path / "target file.txt").write_text("nope", encoding="utf-8")

    result = await FindFileTool().execute(
        path=str(tmp_path),
        pattern="target file.md",
    )

    assert str(match) in result


@pytest.mark.asyncio
async def test_find_file_missing_path_raises_tool_error(tmp_path):
    with pytest.raises(ShellError, match="Search path does not exist"):
        await FindFileTool().execute(path=str(tmp_path / "missing"), pattern="*.md")

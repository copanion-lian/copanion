import pytest

from copanion.core.exceptions import ShellError
from copanion.tools.shell.tools import ListDirectoryTool


@pytest.mark.asyncio
async def test_list_directory_uses_python_filesystem_api(tmp_path):
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    (tmp_path / "a dir").mkdir()
    (tmp_path / "a dir" / "nested.txt").write_text("nested", encoding="utf-8")

    result = await ListDirectoryTool().execute(path=str(tmp_path))

    assert "Directory:" in result
    assert "a dir" in result
    assert "b.txt" in result
    assert "type\tbytes\tmodified\tname" in result


@pytest.mark.asyncio
async def test_list_directory_missing_path_raises_tool_error(tmp_path):
    with pytest.raises(ShellError, match="Directory does not exist"):
        await ListDirectoryTool().execute(path=str(tmp_path / "missing"))

"""Exercise the actual BuildKit context filter without network access or a base image."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.integration
def test_docker_context_excludes_local_credentials(tmp_path):
    root = Path(__file__).resolve().parents[1]
    context = tmp_path / "context"
    context.mkdir()
    shutil.copyfile(root / ".dockerignore", context / ".dockerignore")
    private = {
        ".env", ".env.production", "genai.txt", "mcp_config.json",
        "data/endpoints/genai.txt", "src/copanion/.env.local",
        "skills/demo/templates/.env.private.json", ".azure/accessTokens.json",
        "src/copanion/__pycache__/local.py", "docs/.ssh/config.md",
        "skills/demo/templates/credentials.json", "skills/demo/templates/secrets.json",
    }
    public = {
        "requirements.txt", "src/copanion/main.py", "frontend/index.html",
        "skills/demo/SKILL.md", "skills/demo/templates/example.json",
        "scripts/demo/live_view.py", "examples/recommendation/artifacts/replay-src/app.js",
    }
    for name in private | public:
        path = context / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("test fixture", encoding="utf-8")

    output = tmp_path / "export"
    subprocess.run(
        ["docker", "buildx", "build", "--network=none", "-f", "-",
         "--output", f"type=local,dest={output}", "."],
        cwd=context, input="FROM scratch\nCOPY . /\n", text=True, check=True,
    )
    files = {f.relative_to(output).as_posix() for f in output.rglob("*") if f.is_file()}
    assert files == public

import io
import os
import subprocess
import sys

from dedar import archiver, extractor_template
from dedar.repository import Repository


def test_render_embeds_paths_exactly_as_given():
    text = extractor_template.render(repo_dir=".", receipt="receipt.gz")
    assert "REPO_DIR = '.'" in text
    assert "RECEIPT = 'receipt.gz'" in text

    text = extractor_template.render(repo_dir="/abs/repo", receipt="/abs/receipt.gz")
    assert "REPO_DIR = '/abs/repo'" in text
    assert "RECEIPT = '/abs/receipt.gz'" in text


def test_generated_script_is_stdlib_only_and_matches_real_extract(tmp_path):
    repo_dir = tmp_path / "repo"
    receipt = tmp_path / "receipt.gz"
    block = os.urandom(3000)
    payload = block + os.urandom(500) + block  # exercise a repeat-count shard ref

    with Repository(repo_dir) as repo:
        archiver.create(repo, receipt, io.BytesIO(payload))

    script = tmp_path / "stub.py"
    extractor_template.write(script, repo_dir=str(repo_dir), receipt=str(receipt))

    assert script.stat().st_mode & 0o111  # executable bit set

    # Run it in a subprocess with a minimal PATH, so a passing test proves
    # it genuinely needs nothing beyond the stdlib -- not just that dedar's
    # own dependencies happen to be importable in this environment.
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin"},
        check=True,
    )
    assert result.stdout == payload


def test_generated_script_source_imports_only_stdlib_modules():
    text = extractor_template.render(repo_dir=".", receipt="r.gz")
    import_line = next(line for line in text.splitlines() if line.startswith("import"))
    modules = [m.strip() for m in import_line.removeprefix("import").split(",")]
    assert set(modules) == {"gzip", "json", "os", "sys"}

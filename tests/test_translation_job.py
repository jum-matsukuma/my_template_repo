"""Exercise the shell job with failed translators, without network/git writes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("partial", [False, True])
def test_failed_translator_preserves_previous_translation(tmp_path, partial):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    ops = tmp_path / ".claude/ops"
    ops.mkdir(parents=True)
    (ops / "translate-prompt.md").write_text("Read @@SRC@@; write @@DEST@@")
    corpus = tmp_path / "research"
    corpus.mkdir()
    (corpus / "source.md").write_text("# English\n\nUpdated source.\n")
    docs = tmp_path / "docs/research-ja"
    docs.mkdir(parents=True)
    dest = docs / "topic.ja.md"
    original = "# 以前の訳\n\n残すべき全文。\n"
    dest.write_text(original)
    (corpus / "translate_manifest.json").write_text(
        json.dumps(
            {
                "docs": {
                    "topic": {
                        "src": str(corpus / "source.md"),
                        "srcSha": "new",
                        "title": "Topic",
                        "translated": {"srcSha": "old"},
                        "url": "https://example.com",
                        "votes": 0,
                        "images": 0,
                    }
                }
            }
        )
    )
    tool = ROOT / "kaggle-template/scripts/research_ja.py"
    # Prep's network work is not part of this test. All other commands are real.
    (scripts / "research_ja.py").write_text(
        "import runpy, sys\n"
        'if sys.argv[1] == "prep": sys.exit(0)\n'
        f'runpy.run_path({str(tool)!r}, run_name="__main__")\n'
    )
    partial_write = f"printf partial > '{dest}'\n" if partial else ""
    executables = {
        "claude": "#!/bin/bash\n" + partial_write + "exit 1\n",
        "git": '#!/bin/bash\ncase "$1" in\nrev-parse) echo main;;\nesac\nexit 0\n',
        "gh": "#!/bin/bash\nexit 1\n",
        "python3": f'#!/bin/bash\nexec "{sys.executable}" "$@"\n',
    }
    for name, source in executables.items():
        path = bin_dir / name
        path.write_text(source)
        path.chmod(0o755)
    conf = tmp_path / "ops.conf"
    conf.write_text(
        f'REPO="{tmp_path}"\nCOMP=example\nPREFIX=example\n'
        "TRANSLATE_ENABLED=1\nTRANSLATE_HTML=0\n"
    )
    env = dict(
        os.environ,
        CONF=str(conf),
        OPS_DIR=str(ops),
        PATH=str(bin_dir) + os.pathsep + os.defpath,
    )
    result = subprocess.run(
        ["bash", str(ROOT / ".claude/ops/translate.sh")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert dest.read_text() == original
    state = json.loads((corpus / "translate_manifest.json").read_text())
    assert state["docs"]["topic"]["translated"]["srcSha"] == "old"


@pytest.mark.parametrize("fail_first_push", [False, True])
def test_existing_translation_branch_receives_new_research(tmp_path, fail_first_push):
    """Use a real local Git remote; no hosting service or model calls."""
    repo = tmp_path / "repo"
    repo.mkdir()
    remote = tmp_path / "remote.git"

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    subprocess.run(
        ["git", "init", "--bare", str(remote)], check=True, capture_output=True
    )
    git("remote", "add", "origin", str(remote))
    scripts = repo / "scripts"
    scripts.mkdir()
    tool = ROOT / "kaggle-template/scripts/research_ja.py"
    (scripts / "research_ja.py").write_text(
        f'import runpy\nrunpy.run_path({str(tool)!r}, run_name="__main__")\n'
    )
    ops = repo / ".claude/ops"
    ops.mkdir(parents=True)
    (ops / "translate-prompt.md").write_text("Read: `@@SRC@@`\nWrite: `@@DEST@@`\n")
    raw = repo / "research/writeups"
    raw.mkdir(parents=True)
    (raw / "one.md").write_text("# One\n\nA detailed method.\n")
    manifest = {
        "writeups": {
            "alice/one": {
                "url": "https://www.kaggle.com/writeups/alice/one",
                "path": "research/writeups/one.md",
            }
        }
    }
    (repo / "research/manifest.json").write_text(json.dumps(manifest))
    git("add", ".")
    git("commit", "-m", "initial corpus")
    rolling = "ops/translate-example-rolling"
    git("branch", rolling)
    # Research was merged to main after the translation branch was created.
    (raw / "two.md").write_text("# Two\n\nAnother detailed method.\n")
    manifest["writeups"]["alice/two"] = {
        "url": "https://www.kaggle.com/writeups/alice/two",
        "path": "research/writeups/two.md",
    }
    (repo / "research/manifest.json").write_text(json.dumps(manifest))
    git("add", ".")
    git("commit", "-m", "new research")
    git("push", "origin", "main", rolling)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(
        f"#!{sys.executable}\nimport pathlib,re,sys\n"
        'prompt=sys.argv[sys.argv.index("-p")+1]\n'
        'src=re.search(r"Read: `([^`]+)`",prompt)[1]\n'
        'dest=pathlib.Path(re.search(r"Write: `([^`]+)`",prompt)[1])\n'
        "dest.write_text(pathlib.Path(src).read_text())\n"
    )
    claude.chmod(0o755)
    gh = bin_dir / "gh"
    gh.write_text(f'#!/bin/bash\nif [ "$2" = list ]; then echo {rolling}; fi\nexit 0\n')
    gh.chmod(0o755)
    python = bin_dir / "python3"
    python.write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    conf = tmp_path / "ops.conf"
    conf.write_text(
        f'REPO="{repo}"\nCOMP=example\nPREFIX=example\nBASE_BRANCH=main\n'
        "TRANSLATE_ENABLED=1\nTRANSLATE_HTML=0\n"
    )
    hook = remote / "hooks/pre-receive"
    if fail_first_push:
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
    env = dict(
        os.environ,
        CONF=str(conf),
        OPS_DIR=str(ops),
        PATH=str(bin_dir) + os.pathsep + os.defpath,
    )
    command = ["bash", str(ROOT / ".claude/ops/translate.sh")]
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    if fail_first_push:
        assert result.returncode != 0, result.stdout + result.stderr
        assert git("rev-parse", rolling) != git("rev-parse", f"origin/{rolling}")
        hook.unlink()
        result = subprocess.run(command, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert git("branch", "--show-current") == "main"
    exported = git("ls-tree", "-r", "--name-only", rolling, "--", "docs/research-ja")
    assert "wu-alice-one.ja.md" in exported
    assert "wu-alice-two.ja.md" in exported
    assert git("rev-parse", rolling) == git("rev-parse", f"origin/{rolling}")

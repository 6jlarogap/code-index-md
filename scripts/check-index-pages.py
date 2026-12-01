#!/usr/bin/env python3
"""Verify the Markdown page budget and exact source routes."""

from contextlib import redirect_stdout
from io import BufferedReader, BytesIO, TextIOWrapper
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import unquote, urlsplit


ROOT_DIR = Path(__file__).resolve().parents[1]
HOOK = ROOT_DIR / "hooks" / "reindex.sh"
LEFT = "docs/left/shared.md"
RIGHT = "docs/right/shared.md"
PYTHON = "docs/left/sample.py"
LATE = "Lookup target 299"
LONG_TITLE = "多字節の見出し🙂" * 1000
TIERED = {"HOT_LINES": "1", "TIER2_MAX_FILES": "1", "TIER3_MAX_LINES": "40"}


def fixture(root):
    (root / LEFT).parent.mkdir(parents=True)
    (root / RIGHT).parent.mkdir(parents=True)
    (root / LEFT).write_text("# Left match\nleft first\nleft second\n", encoding="utf-8")
    (root / PYTHON).write_text("def sample_route():\n    value = 42\n    return value\n", encoding="utf-8")
    lines = [""]
    for number in range(300):
        lines.extend((f"# Lookup target {number:03}", "right first", "right second"))
    (root / RIGHT).write_bytes((f"# {LONG_TITLE}\r\n" + "\n".join(lines) + "\n").encode())


def reindex(root, hook=HOOK, changed=None, **settings):
    env = dict(os.environ, CODE_INDEX_ROOT=str(root), **settings)
    event = json.dumps({"tool_input": {"file_path": str(root / changed)}}) if changed else None
    subprocess.run(["bash", hook], env=env, input=event, text=True, check=True, stdout=subprocess.DEVNULL)


def lookup(root, *args):
    return subprocess.run(
        ["bash", HOOK, "--lookup", *args],
        env=dict(os.environ, CODE_INDEX_ROOT=str(root)),
        text=True,
        capture_output=True,
    )


def pages(root):
    return {root / "CODE_INDEX.md", *(root / ".code-index").rglob("*.md")}


def links(page, root, body):
    for target in re.findall(r"\[\[([^\]]+)\]\]", body):
        path = (root if target.startswith(".code-index/") else page.parent) / target
        yield path.resolve()


def check_pages(root):
    all_pages = pages(root)
    for page in all_pages:
        contents = page.read_bytes()
        assert len(contents) <= 8192, (page, len(contents))
        for target in links(page, root, contents.decode("utf-8")):
            assert target in all_pages, (page, target)
    return all_pages


def expect_lookup(root, path, title, expected):
    result = lookup(root, path, title)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == expected, result.stdout


def verify(root, **settings):
    fixture(root)
    reindex(root, **settings)
    all_pages = check_pages(root)
    max_bytes = max(page.stat().st_size for page in all_pages)
    for path in (LEFT, RIGHT):
        result = lookup(root, path)
        assert result.returncode == 0, result.stderr
        page = root / result.stdout.strip()
        assert page in all_pages, result.stdout
        assert path in page.read_text(encoding="utf-8"), (path, page)
    expect_lookup(root, LEFT, "Left match", [f"{LEFT}:L1", "# Left match", "left first", "left second"])
    expect_lookup(root, PYTHON, "sample_route", [
        f"{PYTHON}:L1", "def sample_route():", "    value = 42", "    return value",
    ])
    expect_lookup(root, RIGHT, LONG_TITLE, [f"{RIGHT}:L1", f"# {LONG_TITLE}", "", "# Lookup target 000"])
    expected = [f"{RIGHT}:L900", f"# {LATE}", "right first", "right second"]
    expect_lookup(root, RIGHT, LATE, expected)
    audited_lookup(root)
    assert lookup(root, LEFT, LATE).returncode != 0
    assert lookup(root, "shared.md").returncode != 0

    moved = root / "moved-pages"
    moved.mkdir()
    earlier = {
        page for page in all_pages - {root / "CODE_INDEX.md"}
        if LATE not in page.read_text(encoding="utf-8")
    }
    assert earlier
    relocated = [(page, moved / str(number)) for number, page in enumerate(sorted(earlier))]
    for page, destination in relocated:
        page.rename(destination)
    expect_lookup(root, RIGHT, LATE, expected)
    for page, destination in relocated:
        destination.rename(page)

    right = root / RIGHT
    right.write_text(right.read_text(encoding="utf-8").replace(LATE, "Edited target"), encoding="utf-8")
    reindex(root, changed=RIGHT, **settings)
    assert lookup(root, RIGHT, LATE).returncode != 0
    expect_lookup(root, RIGHT, "Edited target", [expected[0], "# Edited target", *expected[2:]])
    updated_max = max(page.stat().st_size for page in check_pages(root))
    print(f"{root.name}: largest generated Markdown page {max(max_bytes, updated_max)} bytes")


def measure_baseline(root):
    root_page = root / "CODE_INDEX.md"
    contents = root_page.read_bytes()
    sizes = [len(contents)]
    hot_row = next(line for line in contents.decode("utf-8").splitlines() if f"| {RIGHT} |" in line)
    page, = links(root_page, root, hot_row)
    while True:
        contents = page.read_bytes()
        sizes.append(len(contents))
        body = contents.decode("utf-8")
        match = re.search(rf"`# {LATE}` → L(\d+)", body)
        if match:
            break
        page, = links(page, root, next(line for line in body.splitlines() if line.startswith("Continue:")))
    line = int(match[1])
    source = (root / RIGHT).read_bytes()
    output = b"".join(source.splitlines(keepends=True)[line - 1:line + 2])
    assert output == f"# {LATE}\nright first\nright second\n".encode(), output
    print(f"Baseline: {len(sizes)} Markdown pages, {sum(sizes)} bytes; source read {len(source)} bytes, output {len(output)} bytes")


def audited_lookup(root):
    source_path = root / RIGHT
    expected_source = f"# {LATE}\nright first\nright second\n".encode()
    expected_offset = source_path.stat().st_size - len(expected_source)
    reads = []
    seeks = []
    original_open = Path.open

    class SourceReader(BufferedReader):
        def seek(self, offset, whence=0):
            position = super().seek(offset, whence)
            seeks.append(position)
            return position

        def close(self):
            if not self.closed:
                reads.append((self.tell(), self.raw.tell()))
            super().close()

    def open_path(path, mode="r", *args, **kwargs):
        if path == source_path and mode == "rb":
            return SourceReader(original_open(path, mode, buffering=0))
        return original_open(path, mode, *args, **kwargs)

    output = BytesIO()
    stream = TextIOWrapper(output, encoding="utf-8", write_through=True)
    helper = ROOT_DIR / "hooks" / "index-pages.py"
    argv = [str(helper), "lookup", str(root), RIGHT, LATE, "3"]
    try:
        with patch.object(Path, "open", open_path), patch.object(sys, "argv", argv), redirect_stdout(stream):
            runpy.run_path(str(helper), run_name="__main__")
    except SystemExit as exc:
        if exc.code:
            raise
    assert seeks == [expected_offset], seeks
    end = expected_offset + len(expected_source)
    assert reads == [(end, end)], reads
    address, source = output.getvalue().split(b"\n", 1)
    assert address == f"{RIGHT}:L900".encode(), address
    assert source == expected_source, source
    return end - seeks[0], len(source)


def measure_candidate(root):
    root_page = root / "CODE_INDEX.md"
    sizes = [len(root_page.read_bytes())]
    page_paths = {str(page) for page in pages(root)}
    databases = set()

    def audit(event, args):
        if event == "open" and args[0] in page_paths:
            sizes.append(Path(args[0]).stat().st_size)
        if event == "sqlite3.connect":
            databases.add(Path(unquote(urlsplit(args[0]).path)))

    sys.addaudithook(audit)
    source_read, source_output = audited_lookup(root)
    print(f"Candidate: {len(sizes)} Markdown pages, {sum(sizes)} bytes; source read {source_read} bytes, output {source_output} bytes")
    for database in sorted(databases):
        print(f"Route store: {database.name}, {database.stat().st_size} bytes on disk")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="code-index-pages-") as directory:
        root = Path(directory)
        if len(sys.argv) > 1:
            baseline, candidate = root / "baseline", root / "candidate"
            for project, hook in ((baseline, Path(sys.argv[1])), (candidate, HOOK)):
                fixture(project)
                reindex(project, hook, **TIERED)
            measure_baseline(baseline)
            measure_candidate(candidate)
        else:
            verify(root / "flat", HOT_LINES="9999", HOT_SYMBOLS="9999")
            verify(root / "tiered", **TIERED)
    print("Index page and route checks OK.")

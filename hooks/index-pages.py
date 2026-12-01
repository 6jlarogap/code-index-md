"""Write bounded Markdown pages and index exact source lookups."""

from glob import escape
import itertools
import os
from pathlib import Path
import re
import sqlite3
import sys


PAGE_BYTES = 8192
FILE = re.compile(r"## (.+) \(\s*\d+ lines\)$")
SYMBOL = re.compile(r"- `(.*)` → L(\d+)(?: limit=\d+)?$")


def bounded_row(row, budget):
    encoded = row.encode()
    if len(encoded) <= budget:
        return encoded
    symbol = SYMBOL.fullmatch(row.rstrip("\n"))
    suffix = row[symbol.end(1):] if symbol else "\n"
    ending = ("…" + suffix).encode()
    return encoded[:budget - len(ending)].decode(errors="ignore").encode() + ending


def symbol_keys(path, symbol):
    if path.endswith(".md"):
        short = re.sub(r"^#{1,4}\s+|\s+#+\s*$", "", symbol).strip()
    elif path.endswith(".py"):
        short = re.sub(r"^(?:(?:async )?def|class)\s+", "", symbol).strip()
    elif path.endswith(".java"):
        before_args = symbol.split("(", 1)[0].split()
        short = before_args[-1] if before_args else symbol
    else:
        short = symbol.strip()
    return {symbol, short} - {""}


def source_offsets(root, routes):
    offsets = {}
    for _, path, _, _, line in routes:
        if line:
            offsets.setdefault(path, {})[line] = None
    for path, lines in offsets.items():
        position = 0
        last_line = max(lines)
        with (root / path).open("rb") as source:
            for number, content in enumerate(source, 1):
                if number in lines:
                    lines[number] = position
                if number == last_line:
                    break
                position += len(content)
        if lines[last_line] is None:
            raise ValueError(f"source changed during indexing: {path}")
    return offsets


def paginate(raw, dest, cap, index_dir, root):
    owner = ("CODE_INDEX.md" if dest == root / "CODE_INDEX.md"
             else ".code-index/" + dest.relative_to(index_dir).as_posix())
    old_pages = set(dest.parent.glob(escape(dest.name) + ".[0-9]*.md"))
    page_number = 1
    page = []
    size = 0
    key = None
    routes = []

    def page_name(number):
        return dest.name if number == 1 else f"{dest.name}.{number}.md"

    def continuation():
        return f"\nContinue: [[{page_name(page_number + 1)}]]\n".encode()

    def write_page(footer=b""):
        target = dest.with_name(page_name(page_number))
        old_pages.discard(target)
        temp = target.with_name(f".index-page-{os.getpid()}.tmp")
        try:
            data = b"".join(page) + footer
            assert len(data) <= PAGE_BYTES
            temp.write_bytes(data)
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)

    with raw.open(encoding="utf-8", errors="replace", newline="\n") as stream:
        for row in stream:
            footer = continuation()
            entry = bounded_row(row, PAGE_BYTES - len(footer))
            if page and (len(page) >= max(cap - 2, 1)
                         or size + len(entry) + len(footer) > PAGE_BYTES):
                write_page(footer)
                page_number += 1
                page.clear()
                size = 0
                entry = bounded_row(row, PAGE_BYTES - len(continuation()))
            page.append(entry)
            size += len(entry)
            label = row.rstrip("\r\n")
            page_path = owner if page_number == 1 else f"{owner}.{page_number}.md"
            heading = FILE.fullmatch(label)
            if label.startswith("## "):
                key = heading[1] if heading else None
                if key:
                    routes.append((owner, key, "", page_path, 0))
            symbol = SYMBOL.fullmatch(label)
            if key and symbol:
                routes.extend((owner, key, name, page_path, int(symbol[2]))
                              for name in symbol_keys(key, symbol[1]))
    write_page()
    for path in old_pages:
        path.unlink()

    offsets = source_offsets(root, routes)
    with sqlite3.connect(index_dir / ".routes.sqlite") as db:
        db.execute("""CREATE TABLE IF NOT EXISTS routes (
            owner TEXT, path TEXT, symbol TEXT, page TEXT, line INTEGER, offset INTEGER
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS route_key ON routes(path, symbol)")
        db.execute("CREATE INDEX IF NOT EXISTS route_owner ON routes(owner)")
        db.execute("DELETE FROM routes WHERE owner = ?", (owner,))
        db.executemany(
            "INSERT INTO routes VALUES (?, ?, ?, ?, ?, ?)",
            (route + (offsets[route[1]][route[4]] if route[4] else None,) for route in routes),
        )


def lookup(root, path, symbol="", count="3"):
    source = Path(os.path.abspath(root / path))
    try:
        source.resolve().relative_to(root)
        path = source.relative_to(root).as_posix()
    except ValueError:
        raise ValueError(f"source is outside the project: {path}") from None
    count = int(count)
    if count < 0:
        raise ValueError("line count must be nonnegative")
    database = root / ".code-index" / ".routes.sqlite"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        matches = db.execute(
            """SELECT page, line, offset FROM routes WHERE path = ? AND symbol = ?
               ORDER BY length(owner) DESC, line""", (path, symbol))
        for page, line, offset in matches:
            if not (root / page).is_file():
                continue
            if not symbol:
                print(page)
                return
            with source.open("rb") as stream:
                stream.seek(offset)
                print(f"{path}:L{line}", flush=True)
                sys.stdout.buffer.writelines(itertools.islice(stream, count))
            return
    raise ValueError(f"index lookup did not match {path}" + (f": {symbol}" if symbol else ""))


if __name__ == "__main__":
    try:
        mode, *args = sys.argv[1:]
        if mode == "page":
            raw, dest, cap, index_dir, root = args
            paginate(Path(raw), Path(dest), int(cap), Path(index_dir), Path(root))
        elif mode == "lookup" and 2 <= len(args) <= 4:
            lookup(Path(args[0]), *args[1:])
        else:
            raise ValueError("usage: reindex.sh --lookup PATH [HEADING_OR_SYMBOL [LINE_COUNT]]")
    except (OSError, sqlite3.Error, ValueError) as error:
        sys.exit(f"code-index: {error}")

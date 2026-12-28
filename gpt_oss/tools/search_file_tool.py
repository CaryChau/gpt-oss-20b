#!/usr/bin/env python3
"""
search_file_tool.py - find a file by name + rough parent path under a root.

Examples:
  python search_file_tool.py search edit_revision.php "\\controller\\report\\metalneed" --root D:\\www
  python search_file_tool.py set-root D:\\www
  echo '<|start|>assistant<|channel|>commentary to=functions.search_file <|constrain|>json<|message|>{"filename":"edit_revision.php","partial_path":"\\\\controller\\\\report\\\\metalneed"}<|call|>' | python search_file_tool.py harmony
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

CONFIG_FILE = Path(__file__).with_name(".search_tool_config.json")
SKIP_DIRS = {".git", ".svn", ".idea", ".vscode", "node_modules", "vendor", "__pycache__"}


# ---------------------------------------------------------------- root handling
def load_root():
    """Priority: env var > saved config."""
    env = os.environ.get("FILE_SEARCH_ROOT")
    if env:
        return env
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("root")
    except (OSError, ValueError):
        return None


def set_root(root):
    p = Path(root).expanduser()
    if not p.is_dir():
        return {"status": "error", "message": f"Not a directory: {root}"}
    CONFIG_FILE.write_text(json.dumps({"root": str(p.resolve())}), encoding="utf-8")
    return {"status": "ok", "root": str(p.resolve())}


def ask_root_interactively():
    """Only used when a human is at the terminal."""
    sys.stderr.write("No root set. Enter the project root directory: ")
    sys.stderr.flush()
    value = sys.stdin.readline().strip().strip('"')
    if not value:
        return None
    res = set_root(value)
    return res.get("root") if res["status"] == "ok" else None


# ---------------------------------------------------------------- matching
def _parts(path):
    """Split on / or \\, drop empties, case-insensitive."""
    return [p.lower() for p in re.split(r"[\\/]+", str(path)) if p and p != "."]


def _score(dir_parts, want):
    """3 = parent path ends with partial, 2 = contiguous inside, 1 = in order but gaps."""
    if not want:
        return 3
    n = len(want)
    if dir_parts[-n:] == want:
        return 3
    for i in range(len(dir_parts) - n + 1):
        if dir_parts[i:i + n] == want:
            return 2
    it = iter(dir_parts)
    if all(w in it for w in want):
        return 1
    return 0


def search_file(filename, partial_path="", root=None, max_results=20):
    root = root or load_root()
    if not root:
        if sys.stdin.isatty():
            root = ask_root_interactively()
        if not root:
            return {
                "status": "root_required",
                "message": "No search root is configured. Ask the user for the project "
                           "root directory, then call set_root with it.",
            }
    if not Path(root).is_dir():
        return {"status": "error", "message": f"Root is not a directory: {root}"}

    target = filename.lower()
    want = _parts(partial_path)
    hits = []

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for f in filenames:
            if f.lower() != target:
                continue
            full = Path(dirpath) / f
            score = _score(_parts(dirpath), want)
            if score:
                hits.append((score, full))

    hits.sort(key=lambda h: (-h[0], len(str(h[1]))))
    labels = {3: "exact_suffix", 2: "contiguous", 1: "loose"}
    results = [{"path": str(p), "relative": os.path.relpath(p, root), "match": labels[s]}
               for s, p in hits[:max_results]]

    return {
        "status": "ok" if results else "not_found",
        "root": str(root),
        "count": len(hits),
        "results": results,
    }


# ---------------------------------------------------------------- harmony I/O
TOOLS = {
    "search_file": lambda a: search_file(
        a["filename"], a.get("partial_path", ""), a.get("root"), a.get("max_results", 20)),
    "set_root": lambda a: set_root(a["root"]),
}

CALL_RE = re.compile(
    r"to=functions\.(?P<name>\w+).*?<\|message\|>(?P<args>.*?)<\|call\|>", re.S)


def handle_harmony(text):
    m = CALL_RE.search(text)
    if not m:
        return None
    name = m.group("name")
    try:
        args = json.loads(m.group("args"))
        result = TOOLS[name](args) if name in TOOLS else {
            "status": "error", "message": f"Unknown tool: {name}"}
    except (ValueError, KeyError) as e:
        result = {"status": "error", "message": f"Bad arguments: {e!r}"}
    # harmony tool-result message
    return (f"<|start|>functions.{name} to=assistant<|channel|>commentary"
            f"<|message|>{json.dumps(result, ensure_ascii=False)}<|end|>")


# ---------------------------------------------------------------- CLI
def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search")
    s.add_argument("filename")
    s.add_argument("partial_path", nargs="?", default="")
    s.add_argument("--root")
    s.add_argument("--max", type=int, default=20)

    r = sub.add_parser("set-root")
    r.add_argument("root")

    sub.add_parser("harmony", help="read a harmony tool call from stdin")

    a = ap.parse_args()
    if a.cmd == "search":
        out = search_file(a.filename, a.partial_path, a.root, a.max)
    elif a.cmd == "set-root":
        out = set_root(a.root)
    else:
        reply = handle_harmony(sys.stdin.read())
        print(reply or "No tool call found")
        return
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
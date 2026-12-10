import re
from pathlib import Path

MAX_LINES = 300
MAX_CHARS = 30_000
MAX_HITS = 40

EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    "node_modules",
    "vendor",
}

ROOT = Path(".").resolve()


def set_root(root: str | Path):
    """Set the PHP project root."""
    global ROOT
    ROOT = Path(root).resolve()

    if not ROOT.is_dir():
        raise ValueError(f"Project root does not exist: {ROOT}")


def _safe_path(rel: str) -> Path:
    p = (ROOT / rel).resolve()

    if ROOT != p and ROOT not in p.parents:
        raise ValueError("Path is outside the project root")

    return p


def _excluded(path: Path) -> bool:
    return any(part in EXCLUDED_DIRS for part in path.parts)


def read(
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
) -> str:
    try:
        p = _safe_path(path)

        if not p.is_file():
            return f"ERROR: file not found: {path}"

        raw = p.read_bytes()

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")

        lines = text.splitlines()
        total = len(lines)

        start = max(1, int(start_line or 1))

        if start > total:
            return (
                f"FILE {path} | lines {start}-{start} of {total}\n"
                "[end of file]"
            )

        end = (
            min(total, int(end_line))
            if end_line is not None
            else min(total, start + MAX_LINES - 1)
        )

        end = min(end, start + MAX_LINES - 1)

        out = [
            f"{i:>5}| {lines[i - 1]}"
            for i in range(start, end + 1)
        ]

        body = "\n".join(out)

        if len(body) > MAX_CHARS:
            body = body[:MAX_CHARS] + "\n...[truncated by size]"

        header = (
            f"FILE {path} | lines {start}-{end} of {total}"
        )

        footer = (
            f"\n[more: call read again with start_line={end + 1}]"
            if end < total
            else "\n[end of file]"
        )

        return header + "\n" + body + footer

    except Exception as e:
        return f"ERROR: {e}"

def _parts(s: str) -> list[str]:
    """Split on / or \\, lowercase, drop empties."""
    return [p.lower() for p in re.split(r"[\\/]+", s) if p and p != "."]


def _path_score(rel_parts: list[str], hint: list[str]) -> int:
    """0 = no match. Higher = better.

    Every hint segment must be a substring of some path segment, in order.
    Bonuses: contiguous segments, anchored at the end, exact segment matches.
    Shorter paths win ties.
    """
    if not hint:
        return 1

    i, pos = 0, []
    for h in hint:
        while i < len(rel_parts) and h not in rel_parts[i]:
            i += 1
        if i == len(rel_parts):
            return 0
        pos.append(i)
        i += 1

    score = 10
    if all(b - a == 1 for a, b in zip(pos, pos[1:])):
        score += 10                                  # contiguous
    if pos[-1] == len(rel_parts) - 1:
        score += 10                                  # ends at the file / last folder
    score += 3 * sum(rel_parts[p] == h for h, p in zip(hint, pos))  # exact segments
    score -= len(rel_parts)                          # prefer shallower paths
    return max(score, 1)


def search_files(
    pattern: str = "",
    glob: str = "**/*.php",
    path: str = "",
) -> str:
    """Find files by rough path and/or grep their contents (case-insensitive regex).

    path:    rough location, e.g. "\\controller\\report\\metalneed" or
             "controller/report/metalneed/edit_revision.php". Partial segment
             names are fine ("metal" matches "metalneed").
    pattern: regex to search inside the matched files. Leave empty to just
             list the matching file paths.
    """
    if not ROOT:
        return "ERROR: root not set. Ask the user for the project root."

    rx = None
    if pattern:
        try:
            rx = re.compile(pattern, re.I)
        except re.error as e:
            return f"ERROR: bad regex: {e}"

    hint = _parts(path)

    # 1) collect candidate files and rank them by path similarity
    ranked = []
    try:
        for p in ROOT.glob(glob):
            if not p.is_file():
                continue
            rel = p.relative_to(ROOT)
            if _excluded(rel):
                continue
            score = _path_score([x.lower() for x in rel.parts], hint)
            if score:
                ranked.append((score, p))
    except Exception as e:
        return f"ERROR: {e}"

    if not ranked:
        return "no files match path hint" if hint else "no files found"

    ranked.sort(key=lambda t: (-t[0], len(t[1].parts)))

    # 2) file-finder mode
    if rx is None:
        out = [p.relative_to(ROOT).as_posix() for _, p in ranked[:MAX_HITS]]
        if len(ranked) > MAX_HITS:
            out.append(f"[{len(ranked)} files matched; showing {MAX_HITS}. "
                       "Give a more specific path]")
        return "\n".join(out)

    # 3) content search, best path matches first
    hits = []
    for _, p in ranked:
        try:
            resolved = p.resolve()
            if ROOT not in resolved.parents:     # block symlinks escaping root
                continue
            lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
            for n, line in enumerate(lines, 1):
                if rx.search(line):
                    hits.append(f"{p.relative_to(ROOT).as_posix()}:{n}: {line.strip()[:160]}")
                    if len(hits) >= MAX_HITS:
                        return ("\n".join(hits)
                                + f"\n[stopped at {MAX_HITS} hits; narrow the pattern or path]")
        except Exception:
            continue

    return "\n".join(hits) if hits else "no matches"

MAX_FILE_BYTES = 5 * 1024 * 1024  # skip huge files

def _resolve_file(file: str):
    """Return (Path, None) on success or (None, error_message)."""
    # normalise separators so "\\function\\a.php" and "function/a.php" both work
    rel = "/".join(_parts(file))
    if not rel:
        return None, "ERROR: 'file' is empty"

    # 1) exact path under ROOT (also tolerates an absolute path inside ROOT)
    cand = Path(file) if Path(file).is_absolute() else ROOT / rel
    try:
        if cand.is_file():
            return cand.resolve(), None
    except OSError:
        pass

    # 2) rough match using the same ranking as search_files
    hint = _parts(file)
    ranked = []
    for p in ROOT.glob("**/*"):
        if not p.is_file():
            continue
        r = p.relative_to(ROOT)
        if _excluded(r):
            continue
        score = _path_score([x.lower() for x in r.parts], hint)
        # for a single file the last segment must match the filename closely
        if score and hint[-1] in r.name.lower():
            ranked.append((score, p))

    if not ranked:
        return None, f"ERROR: file not found: {file}"

    ranked.sort(key=lambda t: (-t[0], len(t[1].parts)))
    if len(ranked) > 1 and ranked[0][0] == ranked[1][0]:
        names = "\n".join(p.relative_to(ROOT).as_posix() for _, p in ranked[:10])
        return None, f"ERROR: ambiguous file, be more specific. Candidates:\n{names}"
    return ranked[0][1].resolve(), None


def search_keyword(pattern: str, file: str, context: int = 0) -> str:
    """Case-insensitive regex search inside ONE file.

    pattern: regex, e.g. "SELECT SUM"
    file:    path relative to ROOT, e.g. "function/invoice_monthly_test.php".
             A rough path or bare filename also works if it is unambiguous.
    context: number of surrounding lines to show with each hit (default 0)
    """
    if not ROOT:
        return "ERROR: root not set. Ask the user for the project root."
    if not pattern:
        return "ERROR: 'pattern' is empty"

    try:
        rx = re.compile(pattern, re.I)
    except re.error as e:
        return f"ERROR: bad regex: {e}"

    try:
        target, err = _resolve_file(file)
        if err:
            return err

        # block symlinks / absolute paths escaping the project root
        if ROOT != target and ROOT not in target.parents:
            return "ERROR: file is outside the project root"
        if _excluded(target.relative_to(ROOT)):
            return "ERROR: file is in an excluded location"
        if target.stat().st_size > MAX_FILE_BYTES:
            return f"ERROR: file too large (> {MAX_FILE_BYTES // 1024 // 1024} MB)"

        raw = target.read_bytes()
        if b"\x00" in raw[:4096]:
            return "ERROR: binary file"
        lines = raw.decode("utf-8", errors="replace").splitlines()
    except Exception as e:
        return f"ERROR: {e}"

    name = target.relative_to(ROOT).as_posix()
    context = max(0, min(int(context or 0), 10))
    hits, shown = [], set()
    total = 0

    for n, line in enumerate(lines, 1):
        if not rx.search(line):
            continue
        total += 1
        if len(hits) >= MAX_HITS:
            continue  # keep counting, stop collecting

        lo, hi = max(1, n - context), min(len(lines), n + context)
        for k in range(lo, hi + 1):
            if k in shown:
                continue
            shown.add(k)
            mark = ":" if k == n else "-"          # grep style: ':' hit, '-' context
            hits.append(f"{name}:{k}{mark} {lines[k - 1].strip()[:160]}")
        if context:
            hits.append("--")

    if not total:
        return f"no matches in {name}"
    if total > MAX_HITS:
        hits.append(f"[{total} matches; showing first {MAX_HITS}. Narrow the pattern]")
    return "\n".join(hits)

DISPATCH = {
    "read": read,
    "search_files": search_files,
    "search_keyword": search_keyword,
}

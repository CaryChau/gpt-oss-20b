#!/usr/bin/env python3
"""
rewrite_loop_tool.py - drive a local LLM through a MongoDB -> MySQL API rewrite,
one file at a time. State lives in the project root:

  rewrite_checklist.md   - "- [ ] path" / "- [x] path", one line per api file
  .rewrite_config.json   - language, folders, alias
  .rewrite_state.json    - per-file progress (saved / types / tables)
  .rewrite_backup/       - original copy of every file before it is overwritten
  types/                 - generated type/interface files
  mysql.sql              - appended CREATE TABLE statements

Setup (human, once):
  python rewrite_loop_tool.py init --language js --root D:\\inandin\admin_echargelink \\
         --api src/app/api --schema src/models
Then the LLM calls the tools below (also usable as CLI: status / next).
Root is found via env REWRITE_ROOT or by searching upward from the cwd.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

import shutil

CHUNK_THRESHOLD = int(os.environ.get("REWRITE_CHUNK_THRESHOLD", 6000))  # chars
PART_MAX = int(os.environ.get("REWRITE_PART_MAX", 2500))                 # chars per part
PARTS_DIR = ".rewrite_parts"

CONFIG_NAME, CHECKLIST_NAME = ".rewrite_config.json", "rewrite_checklist.md"
STATE_NAME, BACKUP_DIR, SQL_NAME, TYPES_DIR = ".rewrite_state.json", ".rewrite_backup", "mysql.sql", "mysql_types"

CODE_EXT = {"ts": (".ts", ".tsx"), "js": (".js", ".jsx", ".mjs")}
SCHEMA_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".json")
SKIP_DIRS = {"node_modules", ".git", ".next", "dist", "build", BACKUP_DIR}
SCHEMA_MAX_CHARS, SOURCE_WARN_CHARS, MAX_SCHEMA_FILES = 6000, 30000, 5

MONGO_RX = re.compile(
    r"mongoose|mongodb|MongoClient|clientPromise|dbConnect|connectDB|connectToDatabase"
    r"|ObjectId|new\s+Schema\b|@/models/", re.I)
DB_IMPORT_RX = re.compile(r"""(from\s+['"]@/lib/db['"]|require\(\s*['"]@/lib/db['"]\s*\))""")
CHECK_RX = re.compile(r"^- \[( |x)\] (.+?)(?:\s+\|\s+(.*))?$")
TABLE_RX = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?(\w+)[`\"]?", re.I)
INDEX_RX = re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+[`\"]?(\w+)[`\"]?", re.I)
ALLOWED_SQL_RX = re.compile(r"^CREATE\s+(TABLE|(UNIQUE\s+)?INDEX)\b", re.I)
PROTECT_MIN = int(os.environ.get("REWRITE_PROTECT_MIN", 400))   # min chars of markup to hide
KEEP_RX = re.compile(r"/\*\s*__KEEP_(\d+)__\s*\*/")
JSX_OPEN_RX = re.compile(r"\(\s*(?=<[A-Za-z>])")                # "(" directly followed by JSX


# ------------------------------------------------------------------ plumbing
def _find_root():
    env = os.environ.get("REWRITE_ROOT")
    if env:
        return Path(env).resolve()
    here = Path.cwd().resolve()
    for d in [here, *here.parents]:
        if (d / CONFIG_NAME).is_file():
            return d
    return None


def _load():
    """-> (root, cfg) or (None, None)."""
    root = _find_root()
    if root and (root / CONFIG_NAME).is_file():
        return root, json.loads((root / CONFIG_NAME).read_text(encoding="utf-8"))
    return None, None


NOT_INIT = ("ERROR: not initialised. Ask the user for language (ts/js), project root, "
            "api folder and schema folder, then call rewrite_init.")


def _inside(root: Path, p: Path) -> bool:
    p = p.resolve()
    return p == root or root in p.parents


def _rel(root: Path, p: Path) -> str:
    return p.resolve().relative_to(root).as_posix()


def _strip_comments(code: str) -> str:
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    return re.sub(r"(^|[^:])//.*", r"\1", code)

def _read_meta(root):
    f = root / CHECKLIST_NAME
    meta = {}
    if f.is_file():
        for line in f.read_text(encoding="utf-8").splitlines():
            m = CHECK_RX.match(line)
            if m and m.group(3):
                meta[m.group(2).split(" | ")[0].strip()] = m.group(3)
    return meta

def _write_checklist(root, items):
    meta = _read_meta(root)
    head = ("# MongoDB -> MySQL rewrite checklist\n\n"
            "Format: path | route | methods | mongo flag\n"
            "Managed by build_checklist.py / rewrite_loop_tool.py. Do not edit by hand.\n\n")
    body = "\n".join(f"- [{'x' if d else ' '}] {p}" + (f" | {meta[p]}" if p in meta else "")
                     for d, p in items)
    (root / CHECKLIST_NAME).write_text(head + body + "\n", encoding="utf-8")

def _read_checklist(root):
    f = root / CHECKLIST_NAME
    if not f.is_file():
        return []
    items = []
    for line in f.read_text(encoding="utf-8").splitlines():
        m = CHECK_RX.match(line)
        if m:
            path = m.group(2).split(" | ")[0].strip()
            items.append((m.group(1) == "x", path))
    return items

def _state(root):
    f = root / STATE_NAME
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(root, st):
    (root / STATE_NAME).write_text(json.dumps(st, indent=2), encoding="utf-8")


def _existing_tables(root):
    f = root / SQL_NAME
    return sorted(set(TABLE_RX.findall(f.read_text(encoding="utf-8")))) if f.is_file() else []


def _find_db_helper(root, cfg):
    for base in ("src/lib", "lib", "app/lib", "src/app/lib"):
        for ext in CODE_EXT[cfg["language"]]:
            p = root / base / f"db{ext}"
            if p.is_file():
                return _rel(root, p)
    return None

def _balance(code):
    """Net opened-minus-closed count of { ( [ outside strings/comments."""
    cnt = {"{": 0, "(": 0, "[": 0}
    pair = {"}": "{", ")": "(", "]": "["}
    state, interp, i, n = None, [], 0, len(code)
    while i < n:
        c, nx = code[i], (code[i + 1] if i + 1 < n else "")
        if state is None:
            if c == "/" and nx == "/":
                state = "//"; i += 2; continue
            if c == "/" and nx == "*":
                state = "/*"; i += 2; continue
            if c in "'\"`":
                state = c
            elif c in "{([":
                if interp:
                    if c == "{": interp[-1] += 1
                else:
                    cnt[c] += 1
            elif c in "})]":
                if interp:
                    if c == "}":
                        if interp[-1] == 0:
                            interp.pop(); state = "`"
                        else:
                            interp[-1] -= 1
                else:
                    cnt[pair[c]] -= 1
        elif state == "//":
            if c == "\n": state = None
        elif state == "/*":
            if c == "*" and nx == "/":
                state = None; i += 2; continue
        else:
            if c == "\\":
                i += 2; continue
            if state == "`" and c == "$" and nx == "{":
                interp.append(0); state = None; i += 2; continue
            if c == state:
                state = None
            elif c == "\n" and state != "`":
                state = None
        i += 1
    return cnt


def _fmt_bal(b):
    return f"{{ {b['{']:+d}, ( {b['(']:+d}, [ {b['[']:+d}"

SCAF = "/*__SCAFFOLD__*/"
SCAF_RX = re.compile(r"/\*__SCAFFOLD__\*/")
SCAF_STRIP_RX = re.compile(r"[ \t]*[{}()\[\]][ \t]*/\*__SCAFFOLD__\*/[ \t]*\n?")


def _scaffold_pair(code):
    """(head_openers, tail_closers) that would make this fragment balanced."""
    opener = {"}": "{", ")": "(", "]": "["}
    closer = {v: k for k, v in opener.items()}
    stack, lead, interp = [], [], []
    st, i, n = None, 0, len(code)
    while i < n:
        c, nx = code[i], (code[i + 1] if i + 1 < n else "")
        if st is None:
            if c == "/" and nx == "/": st = "//"; i += 2; continue
            if c == "/" and nx == "*": st = "/*"; i += 2; continue
            if c in "'\"`": st = c
            elif c in "{([":
                stack.append(c)
                if interp and c == "{": interp[-1] += 1
            elif c in "})]":
                if interp and c == "}":
                    if interp[-1] == 0:
                        interp.pop(); stack.pop(); st = "`"; i += 1; continue
                    interp[-1] -= 1
                if stack and stack[-1] == opener[c]:
                    stack.pop()
                else:
                    lead.append(c)                   # closes something from an earlier part
        elif st == "//":
            if c == "\n": st = None
        elif st == "/*":
            if c == "*" and nx == "/": st = None; i += 2; continue
        else:
            if c == "\\": i += 2; continue
            if st == "`" and c == "$" and nx == "{":
                interp.append(0); stack.append("{"); st = None; i += 2; continue
            if c == st: st = None
            elif c == "\n" and st != "`": st = None
        i += 1
    return [opener[c] for c in reversed(lead)], [closer[o] for o in reversed(stack)]


def _with_scaffold(code):
    head, tail = _scaffold_pair(code)
    return ("".join(f"{c} {SCAF}\n" for c in head)
            + code.rstrip("\n")
            + "".join(f"\n{c} {SCAF}" for c in tail) + "\n")

# ------------------------------------------------------------------ init
def rewrite_init(language, project_root, api_dir, schema_dir,
                 types_alias="@/types", include_all=False):
    """Create config + checklist. Safe to re-run: ticked items stay ticked."""
    language = (language or "").lower().strip()
    if language not in CODE_EXT:
        return "ERROR: language must be 'ts' or 'js'"
    root = Path(project_root).expanduser().resolve()
    if not root.is_dir():
        return f"ERROR: project root is not a directory: {project_root}"

    def sub(p):
        q = Path(p)
        return (q if q.is_absolute() else root / q).resolve()

    api, schema = sub(api_dir), sub(schema_dir)
    for label, p in (("api_dir", api), ("schema_dir", schema)):
        if not p.is_dir():
            return f"ERROR: {label} does not exist: {p}"
        if not _inside(root, p):
            return f"ERROR: {label} must be inside the project root"

    cfg = {"language": language, "api_dir": _rel(root, api), "schema_dir": _rel(root, schema),
           "types_alias": types_alias.rstrip("/")}
    (root / CONFIG_NAME).write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    (root / TYPES_DIR).mkdir(exist_ok=True)
    if not (root / SQL_NAME).exists():
        (root / SQL_NAME).write_text("-- MySQL schema generated from the MongoDB rewrite\n", encoding="utf-8")

    old = {p: d for d, p in _read_checklist(root)}
    exts, found, skipped = CODE_EXT[language], [], 0
    for dp, dn, fn in os.walk(api):
        dn[:] = sorted(d for d in dn if d not in SKIP_DIRS)
        for f in sorted(fn):
            if not f.endswith(exts) or f.endswith(".d.ts") or ".test." in f or ".spec." in f:
                continue
            p = Path(dp) / f
            text = p.read_text(encoding="utf-8", errors="replace")
            if include_all or MONGO_RX.search(text) or _rel(root, p) in old:
                found.append(_rel(root, p))
            else:
                skipped += 1
    items = [(old.get(p, False), p) for p in found]
    _write_checklist(root, items)

    helper = _find_db_helper(root, cfg)
    warn = "" if helper else ("\nWARNING: no lib/db.(ts|js) found. The rewritten files import "
                              "'@/lib/db', so create it before testing.")
    return (f"initialised {root}\n  language={language} api={cfg['api_dir']} schema={cfg['schema_dir']}\n"
            f"  checklist: {len(items)} files ({sum(d for d, _ in items)} already done), "
            f"{skipped} skipped (no MongoDB usage; use include_all to force){warn}")

def _protect(code):
    """Replace big JSX blocks (no MongoDB inside) by /*__KEEP_n__*/. Deterministic.
    Returns (masked_code, blocks)."""
    out, blocks, pos = [], [], 0
    for m in JSX_OPEN_RX.finditer(code):
        if m.start() < pos:
            continue                                   # nested inside a block already hidden
        s, depth, i = m.end(), 1, m.end()
        while i < len(code) and depth:
            depth += (code[i] == "(") - (code[i] == ")")
            i += 1
        if depth:
            continue                                   # unbalanced, leave it alone
        body = code[s:i - 1]
        if len(body) < PROTECT_MIN or MONGO_RX.search(body):
            continue
        blocks.append(body)
        out.append(code[pos:m.start()] + f"(\n/*__KEEP_{len(blocks)}__*/\n)")
        pos = i
    out.append(code[pos:])
    return "".join(out), blocks


def _restore(content, blocks):
    """Put hidden blocks back. Returns (text, list_of_missing_numbers)."""
    used = set()

    def sub(m):
        n = int(m.group(1))
        if 1 <= n <= len(blocks):
            used.add(n)
            return blocks[n - 1]
        return m.group(0)

    text = KEEP_RX.sub(sub, content)
    return text, [n for n in range(1, len(blocks) + 1) if n not in used]


def _masked(root, rel):
    return _protect(_original_text(root, rel))

# ------------------------------------------------------------------ rewrite part
# ------------------------------------------------------------------ chunking
DB_CALL_RX = re.compile(
    r"\.(?:find|findOne|findById|findOneAndUpdate|findByIdAndUpdate|findByIdAndDelete|updateOne|updateMany|"
    r"deleteOne|deleteMany|insertOne|insertMany|aggregate|countDocuments|populate|lean|save|create|distinct|"
    r"bulkWrite|exec)\s*\(|\.startSession\b")


def _model_names(code):
    """Identifiers imported from model/mongo modules (Product, Order, mongoose ...)."""
    names = set()
    src = r"""['"][^'"]*(?:models?|mongo)[^'"]*['"]"""
    for m in re.finditer(rf"import\s+(?:(\w+)|\{{([^}}]*)\}})\s+from\s+{src}", code, re.I):
        names.add(m.group(1) or "")
        names.update(x.split(" as ")[-1].strip() for x in (m.group(2) or "").split(","))
    for m in re.finditer(rf"(?:const|let|var)\s+(?:(\w+)|\{{([^}}]*)\}})\s*=\s*require\(\s*{src}\s*\)", code, re.I):
        names.add(m.group(1) or "")
        names.update(x.split(":")[-1].strip() for x in (m.group(2) or "").split(","))
    return {n for n in names if n}


def _units(code):
    """Split at statement ends. -> [(start, end, depth_start, depth_end, depth_min)]"""
    def stmt_end(o):
        prev = code[:o].rstrip()[-1:]
        nxt = code[o:].lstrip()[:1]
        return bool(prev) and prev in ";{}" and bool(nxt) and nxt not in ".?:&|,)"

    out, start, d0, d, dmin, p = [], 0, 0, 0, 0, 0
    st, i, n = None, 0, len(code)
    while i < n:
        c, nx = code[i], (code[i + 1] if i + 1 < n else "")
        if st is None:
            if c == "/" and nx == "/": st = "//"; i += 2; continue
            if c == "/" and nx == "*": st = "/*"; i += 2; continue
            if c in "'\"`": st = c
            elif c in "{([":
                d += 1
                if c != "{": p += 1
            elif c in "})]":
                d = max(0, d - 1); dmin = min(dmin, d)
                if c != "}": p = max(0, p - 1)
            elif c == "\n" and p == 0 and stmt_end(i + 1):
                out.append((start, i + 1, d0, d, dmin))
                start, d0, dmin = i + 1, d, d
        elif st == "//":
            if c == "\n": st = None
        elif st == "/*":
            if c == "*" and nx == "/": st = None; i += 2; continue
        else:
            if c == "\\": i += 2; continue
            if c == st: st = None
            elif c == "\n" and st != "`": st = None
        i += 1
    if start < n:
        out.append((start, n, d0, d, dmin))
    return out


def _plan(code):
    """-> [(text, auto, start_offset)]. auto=True parts are copied by the tool, the model never sees them."""
    names = _model_names(code)
    nrx = re.compile(r"\b(?:%s)\b" % "|".join(map(re.escape, sorted(names)))) if names else None

    def needs(t):
        return bool(MONGO_RX.search(t) or DB_CALL_RX.search(t) or (nrx and nrx.search(t)))

    segs = []                                   # [kind, start, end, need]
    for s, e, d0, d1, dm in _units(code):
        need = needs(code[s:e])
        if d1 == d0 and dm >= d0:               # flat: opens and closes inside itself
            if segs and segs[-1][0] == "flat" and e - segs[-1][1] <= PART_MAX:
                segs[-1][2] = e
                segs[-1][3] = segs[-1][3] or need
            else:
                segs.append(["flat", s, e, need])
        else:                                   # structural: if (...) {   }   } else {
            segs.append(["single" if need else "auto", s, e, need])

    out = []                                    # [start, end, auto]
    for kind, s, e, need in segs:
        auto = kind == "auto" or (kind == "flat" and not need)
        if auto and out and out[-1][2]:
            out[-1][1] = e
        else:
            out.append([s, e, auto])
    return [(code[s:e], a, s) for s, e, a in out]


def _split_source(code):
    return [t for t, _, _ in _plan(code)]


def _prefill(root, rel, plan):
    """Write the tool-copied parts so the model only has to do the others."""
    d = _parts_dir(root, rel)
    d.mkdir(parents=True, exist_ok=True)
    for i, (t, auto, _) in enumerate(plan, 1):
        f = d / f"{i}.part"
        if auto and not f.is_file():
            f.write_text(t, encoding="utf-8", newline="\n")

def _original_text(root, rel):
    """The ORIGINAL source (the backup once the file has been saved, so parts stay stable)."""
    b = root / BACKUP_DIR / rel
    return (b if b.is_file() else root / rel).read_text(encoding="utf-8", errors="replace")


def _parts_dir(root, rel):
    return root / PARTS_DIR / rel.replace("/", "__")


def _parts_done(root, rel, total):
    d, k = _parts_dir(root, rel), 0
    while k < total and (d / f"{k + 1}.part").is_file():
        k += 1
    return k

def _bracket_problem(code):
    """None if brackets are balanced, else 'line N: message'."""
    pair = {"}": "{", ")": "(", "]": "["}
    stack, st, interp = [], None, []        # stack of (char, line)
    line, i, n = 1, 0, len(code)
    while i < n:
        c, nx = code[i], (code[i + 1] if i + 1 < n else "")
        if c == "\n":
            line += 1
            if st in ("'", '"', "//"):
                st = None
        if st is None:
            if c == "/" and nx == "/": st = "//"; i += 2; continue
            if c == "/" and nx == "*": st = "/*"; i += 2; continue
            if c in "'\"`": st = c
            elif c in "{([":
                stack.append((c, line))
                if interp and c == "{": interp[-1] += 1
            elif c in "})]":
                if interp and c == "}":
                    if interp[-1] == 0:
                        interp.pop(); stack.pop(); st = "`"; i += 1; continue
                    interp[-1] -= 1
                if not stack:
                    return f"line {line}: unexpected '{c}'"
                o, ol = stack.pop()
                if o != pair[c]:
                    return f"line {line}: '{c}' closes '{o}' opened at line {ol}"
        elif st == "//":
            pass
        elif st == "/*":
            if c == "*" and nx == "/": st = None; i += 2; continue
        else:
            if c == "\\": i += 2; continue
            if st == "`" and c == "$" and nx == "{":
                interp.append(0); stack.append(("{", line)); st = None; i += 2; continue
            if c == st: st = None
        i += 1
    if stack:
        o, ol = stack[-1]
        return f"line {ol}: '{o}' is never closed"
    return None

def _open_blocks(code):
    """Blocks still open at the end of a fragment: [(char, line_no, line_text)]. Unmatched closers are ignored."""
    pair = {"}": "{", ")": "(", "]": "["}
    stack, st, interp = [], None, []
    line, i, n = 1, 0, len(code)
    while i < n:
        c, nx = code[i], (code[i + 1] if i + 1 < n else "")
        if c == "\n":
            line += 1
            if st in ("'", '"', "//"):
                st = None
        if st is None:
            if c == "/" and nx == "/": st = "//"; i += 2; continue
            if c == "/" and nx == "*": st = "/*"; i += 2; continue
            if c in "'\"`": st = c
            elif c in "{([":
                stack.append((c, line))
                if interp and c == "{": interp[-1] += 1
            elif c in "})]":
                if interp and c == "}":
                    if interp[-1] == 0:
                        interp.pop()
                        if stack: stack.pop()
                        st = "`"; i += 1; continue
                    interp[-1] -= 1
                if stack and stack[-1][0] == pair[c]:
                    stack.pop()
        elif st == "//":
            pass
        elif st == "/*":
            if c == "*" and nx == "/": st = None; i += 2; continue
        else:
            if c == "\\": i += 2; continue
            if st == "`" and c == "$" and nx == "{":
                interp.append(0); stack.append(("{", line)); st = None; i += 2; continue
            if c == st: st = None
        i += 1
    lines = code.splitlines()
    return [(c, ln, lines[ln - 1].strip()[:90] if ln <= len(lines) else "") for c, ln in stack]


def _open_report(code):
    ob = _open_blocks(code)
    if not ob:
        return "This part is balanced: every block it opens is closed inside it."
    return ("This part ENDS INSIDE these blocks. They are closed in a later part, so do NOT close them:\n"
            + "\n".join(f"  {k}. line {ln}: {txt}" for k, (c, ln, txt) in enumerate(ob, 1)))

def _assemble(root, rel, total):
    d = _parts_dir(root, rel)
    text = "".join((d / f"{i}.part").read_text(encoding="utf-8").rstrip("\n") + "\n"
                   for i in range(1, total + 1))

    orig_parts = _split_source(_masked(root, rel)[0])
    bad = [i for i in range(1, total + 1)
           if _balance((d / f"{i}.part").read_text(encoding="utf-8")) != _balance(orig_parts[i - 1])]
    if bad:
        for i in bad:
            (d / f"{i}.part").unlink(missing_ok=True)
        return (f"ERROR: parts {bad} do not match the source brackets and were discarded.\n\n" + rewrite_next())
    prob = _bracket_problem(text)
    if prob:
        return (f"ERROR: the assembled file has a bracket problem at {prob}. "
                "Resend the part that contains that line.\n\n" + rewrite_next())

    if not DB_IMPORT_RX.search(text):
        text = 'import db from "@/lib/db";\n' + text
    left = [n for n in sorted(_model_names(_masked(root, rel)[0])) if re.search(rf"\b{re.escape(n)}\b", text)]
    msg = rewrite_save(rel, text)
    return (f"all {total} parts received and assembled.\n{msg}\n"
            f'Next: call rewrite_done(file="{rel}").') + (f"\nWARNING: these model names are still used: {', '.join(left)}" if left else "")


def _chunk_prompt(root, cfg, rel, orig, header, route):
    plan = _plan(orig)
    parts = [t for t, _, _ in plan]
    total = len(parts)
    _prefill(root, rel, plan)
    if _state(root).get(rel, {}).get("saved"):
        return f'{header}\nAll {total} parts are already assembled and saved. Call rewrite_done(file="{rel}").'
    done = _parts_done(root, rel, total)
    if done == total:
        return _assemble(root, rel, total)
    k = done + 1
    ob = _open_blocks(orig[:plan[k - 1][2]])
    crumbs = ("\nThis part sits inside these blocks (context only; they are opened and closed outside this part):\n"
              + "\n".join(f"  {'  ' * j}{txt}" for j, (_, _, txt) in enumerate(ob))) if ob else ""
    lang, alias = cfg["language"], cfg["types_alias"]

    schema = []
    for p in _related_schema(root, cfg, parts[k-1]):
        txt = p.read_text(encoding="utf-8", errors="replace")
        schema.append(f"### {_rel(root, p)}\n{_fence(txt[:3000], p.suffix.lstrip('.'))}")
    types_files = sorted(p.name for p in (root / TYPES_DIR).glob("*") if p.is_file())
    first = ""
    if k > 1:
        first = ("\n## Part 1 as already rewritten (imports and shared names; do NOT repeat them)\n"
                 + _fence((_parts_dir(root, rel) / "1.part").read_text(encoding="utf-8")[:3000], lang))

    prev = ""
    if k > 2:   # for k == 2 the previous part IS part 1, already shown above
        tail = (_parts_dir(root, rel) / f"{k - 1}.part").read_text(encoding="utf-8").splitlines()[-15:]
        prev = ("\n## End of the previous part, already rewritten (continue directly after it)\n"
                + _fence("\n".join(tail), lang))

    n_lines = parts[k - 1].count("\n") + 1

    head, _ = _scaffold_pair(parts[k - 1])
    starts = ("\nThe part STARTS inside blocks opened in an earlier part, so its first closing brackets "
              "have no opener here. Keep them exactly." if head else "")
    return f"""{header}
{"ROUTE: " + route if route else ""}
Part {k} of {total}: a short section of about {n_lines} lines. Translate it mechanically.

## Part {k} of {total} - original source
{_fence(parts[k - 1], lang)}

{crumbs}
{_open_report(parts[k - 1])}{starts}
{first}{prev}
## Related MongoDB schema (field types)
{chr(10).join(schema) if schema else "(none matched; call rewrite_schema)"}

## Context
- DB helper: {_find_db_helper(root, cfg) or "NOT FOUND"}
- Existing type files in {TYPES_DIR}/: {", ".join(types_files) or "none"}
- Tables already in {SQL_NAME}: {", ".join(_existing_tables(root)) or "none"}
- Types are imported from "{alias}/<file_name>"

## Rules for this part
1. Rewrite ONLY this part: MongoDB calls -> MySQL queries with `?` placeholders. Keep everything else, including
   logic, HTTP status codes and response shapes, exactly as in the source.
2. Keep every bracket exactly as in the source: do not add, remove or move any. The tool copies all other lines of
   the file itself. Change only the database code in this part.
3. The part may start or end in the middle of a function. Keep braces and structure exactly as in the source so
   the parts join into valid code. Never close or open anything the source does not.
4. Lines like /*__KEEP_n__*/ stand for protected markup. Copy each one unchanged, on its own line, in the same
5. Part 1 holds the imports: remove MongoDB imports, add `import db from "@/lib/db"` and the type imports.
   Later parts contain NO imports.
6. Send the COMPLETE rewritten part, no "..." placeholders.
7. If this part uses a table that is not in {SQL_NAME}, FIRST call rewrite_append_sql. If it needs a new type, call
   rewrite_write_types. Do this before step 7, because the next call replaces your context.
8. Then call rewrite_part(file="{rel}", part={k}, content=<rewritten part>).
9. After the last part the file is assembled and saved automatically. Do NOT call rewrite_save. Then call rewrite_done.
10. Every turn ends with a tool call. Do not write an explanation.
"""


def rewrite_part(file, part, content):
    """Large files: submit the rewritten version of one part."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    rel = "/".join(re.split(r"[\\/]+", file.strip()))
    if rel not in {p for _, p in _read_checklist(root)}:
        return f"ERROR: {rel} is not in the checklist"
    masked = _masked(root, rel)[0]
    plan = _plan(_masked(root, rel)[0])
    parts_all = [t for t, _, _ in plan]
    total = len(plan)
    _prefill(root, rel, plan)
    try:
        part = int(part)
    except (TypeError, ValueError):
        return "ERROR: part must be an integer"
    done = _parts_done(root, rel, total)
    if not 1 <= part <= total:
        return f"ERROR: part must be between 1 and {total}"
    if part > done + 1:
        return f"ERROR: send part {done + 1} first"
    if not content or not content.strip():
        return "ERROR: content is empty"
    if re.search(r"//\s*\.\.\.|/\*\s*\.\.\.", content):
        return "ERROR: content contains a '...' placeholder. Send the COMPLETE part."
    if not re.search(r"^\s*import\s", src_part_text := parts_all[part - 1], re.M) \
            and re.search(r"^\s*import\s.+from\s", content, re.M):
        return "ERROR: this part has no imports in the source. Remove the imports you added."
    if plan[part - 1][1]:
        return f"ERROR: part {part} is copied by the tool. Send part {done + 1}."
    want = sorted(KEEP_RX.findall(parts_all[part - 1]))
    if sorted(KEEP_RX.findall(content)) != want:
        return ("ERROR: this part contains protected markup lines like /*__KEEP_1__*/. "
                "Copy them unchanged, exactly where they appear in the source.")
    src_part = parts_all[part - 1]
    head, tail = _scaffold_pair(src_part)

    # drop every helper line wherever the model put it, then any stray marker
    stripped = SCAF_RX.sub("", SCAF_STRIP_RX.sub("", content))
    stripped = stripped.strip("\n") + "\n"

    src_lines = [l for l in src_part.splitlines() if l.strip()]
    my_lines = [l for l in stripped.splitlines() if l.strip()]
    if len(my_lines) < 0.7 * len(src_lines):
        # find where the model stopped: the source line most similar to its last line
        last = my_lines[-1].strip() if my_lines else ""
        stop = next((i for i, l in enumerate(src_lines) if last and l.strip() == last), None)
        # (an exact match only works for unchanged lines; fall back to a line count)
        resume = src_lines[stop + 1].strip()[:100] if stop is not None and stop + 1 < len(src_lines) else ""
        return (f"ERROR: your part is incomplete. The source part has {len(src_lines)} non-empty lines; yours has "
                f"{len(my_lines)}. Translate the WHOLE part, down to the last line of the source."
                + (f"\nYou stopped before this source line:\n    {resume}" if resume else "")
                + "\nThe source part's last line is:\n    " + src_lines[-1].strip()[:100])

    # re-apply the correct scaffold ourselves and let the scanner find the first bad line
    wrapped = ("".join(f"{c}\n" for c in head) + stripped + "".join(f"{c}\n" for c in tail))
    prob = _bracket_problem(wrapped)
    if prob or _balance(stripped) != _balance(src_part):
        msg = "ERROR: brackets in your part do not match the source."
        m = re.match(r"line (\d+): (.*)", prob or "")
        if m:
            n = int(m.group(1)) - len(head)
            lines = stripped.splitlines()
            if 1 <= n <= len(lines):
                msg += f"\nFirst problem at line {n} of your part ({m.group(2)}):\n    {lines[n - 1].strip()[:120]}"
        msg += ("\nThe source part is a fragment. Do not add or remove any block, function or call. "
                "Only change the database code inside the existing lines.")
        mine, theirs = _open_blocks(stripped), _open_blocks(src_part)
        msg += (f"\nThe source part ends inside {len(theirs)} open block(s); yours ends inside {len(mine)}.")
        if len(mine) < len(theirs):
            msg += (" Either you closed a block the source leaves open, or you left out part of the source "
                    "(code that opens more blocks). Check that your part ends at the same last line as the source.")
        elif len(mine) > len(theirs):
            msg += " You left a block open that the source closes. Add the missing closing bracket(s)."
        else:
            msg += (" The number of open blocks is the same, so a closing bracket was moved, added or removed "
                    "in the middle or at the start of the part. Compare the brackets with the source line by line.")
        msg += "\n" + _open_report(src_part)
        return msg
    content = stripped
    d = _parts_dir(root, rel)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{part}.part").write_text(content, encoding="utf-8", newline="\n")

    warn = ""
    if MONGO_RX.search(_strip_comments(content)):
        warn = "\nWARNING: MongoDB references remain in this part. Send it again with part=%d." % part
    done = _parts_done(root, rel, total)
    if done < total:
        return f"part {part}/{total} accepted.{warn}\n\n" + rewrite_next()
    return _assemble(root, rel, total) + warn

# ------------------------------------------------------------------ next / status
def _related_schema(root, cfg, source):
    out = []
    for dp, dn, fn in os.walk(root / cfg["schema_dir"]):
        dn[:] = sorted(d for d in dn if d not in SKIP_DIRS)
        for f in sorted(fn):
            if not f.endswith(SCHEMA_EXT):
                continue
            stem = Path(f).stem
            if len(stem) > 2 and re.search(rf"\b{re.escape(stem)}\b", source, re.I):
                out.append(Path(dp) / f)
    return out[:MAX_SCHEMA_FILES]


def _fence(code, lang):
    return f"```{lang}\n{code}\n```"

def _pending(root, items):
    return [p for d, p in items if not d], {}
    

def rewrite_next():
    """Return the next unchecked api file with everything needed to rewrite it."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    items = _read_checklist(root)
    st = _state(root)
    todo, skipped = _pending(root, items)
    if not todo:
        tail = ("\nSkipped (manual work needed):\n" + "\n".join(f"- {p}: {r}" for p, r in skipped.items())
                if skipped else "")
        return (f"ALL DONE: {len(items) - len(skipped)}/{len(items)} files rewritten. "
                f"Final step: tell the user to review {SQL_NAME} and the {TYPES_DIR}/ folder.{tail}")

    rel = todo[0]
    src_path = root / rel
    if not src_path.is_file():
        return f"ERROR: checklist file is missing on disk: {rel}"
    source = src_path.read_text(encoding="utf-8", errors="replace")
    source = _protect(source)[0]
    route = _read_meta(root).get(rel, "")
    st["current"] = rel
    _save_state(root, st)

    route = _read_meta(root).get(rel, "")
    orig = _masked(root, rel)[0]
    if len(orig) > CHUNK_THRESHOLD:
        header = f"NEXT FILE ({len(items) - len(todo) + 1}/{len(items)}): {rel}"
        return _chunk_prompt(root, cfg, rel, orig, header, route)

    lang = cfg["language"]
    alias = cfg["types_alias"]
    ext = CODE_EXT[lang][0]
    helper = _find_db_helper(root, cfg)

    schema_blocks = []
    for p in _related_schema(root, cfg, source):
        txt = p.read_text(encoding="utf-8", errors="replace")
        cut = "\n[truncated, use rewrite_schema to read the rest]" if len(txt) > SCHEMA_MAX_CHARS else ""
        schema_blocks.append(f"### {_rel(root, p)}\n{_fence(txt[:SCHEMA_MAX_CHARS] + cut, p.suffix.lstrip('.'))}")
    types_files = sorted(p.name for p in (root / TYPES_DIR).glob("*") if p.is_file())
    tables = _existing_tables(root)

    if lang == "ts":
        type_rule = (f'3. Import the types you need: `import type {{ X }} from "{alias}/<file_name>"`. '
                     f"Reuse existing files in {TYPES_DIR}/ when the entity already has one; "
                     f"otherwise create it with rewrite_write_types (file {TYPES_DIR}/<file_name>.ts, "
                     "export interface/type for every table row and input payload).")
    else:
        type_rule = (f'3. JavaScript has no type imports. Use JSDoc: `/** @typedef {{import("{alias}/<file_name>").X}} X */`. '
                     f"Reuse existing files in {TYPES_DIR}/ when the entity already has one; otherwise create "
                     f"{TYPES_DIR}/<file_name>.js with rewrite_write_types (JSDoc @typedef per row/payload, end with `export {{}};`).")

    n_done = sum(1 for d, _ in items if d)
    return f"""NEXT FILE ({n_done + 1}/{len(items)}): {rel}
{"ROUTE: " + route if route else ""}
{"WARNING: file is large (" + str(len(source)) + " chars). Rewrite it completely, do not abbreviate." if len(source) > SOURCE_WARN_CHARS else ""}
## Source
{_fence(source, lang)}

## Related MongoDB schema (field types)
{chr(10).join(schema_blocks) if schema_blocks else "(none matched by name; call rewrite_schema to browse " + cfg["schema_dir"] + ")"}

## Context
- DB helper: {helper or "NOT FOUND"} (read it first to learn its exports: query/execute/pool)
- Existing type files in {TYPES_DIR}/: {", ".join(types_files) or "none"}
- Tables already in {SQL_NAME}: {", ".join(tables) or "none"}

## Do these steps in order
1. Remove every MongoDB/mongoose caller (imports, connect calls, models, ObjectId).
2. Add `import db from "@/lib/db"`.
{type_rule}
4. Rewrite each data query as MySQL with parameterised `?` placeholders (never string concatenation).
   Keep the HTTP response shape unchanged (alias columns, e.g. `id AS _id`, if clients expect old names).
   Lines like /*__KEEP_n__*/ stand for protected markup. Copy each one unchanged, on its own line, in the same
   place. Never expand, edit or delete them, or rewrite_save will reject the file.
5. Call rewrite_save(file="{rel}", content=<the COMPLETE rewritten file>).
6. Call rewrite_append_sql with CREATE TABLE for every table this file uses that is not in the list above.
   Mapping: _id -> `id` BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY; String -> VARCHAR(255)/TEXT;
   Number -> INT/BIGINT/DECIMAL(18,2); Boolean -> TINYINT(1); Date -> DATETIME;
   ObjectId ref -> BIGINT UNSIGNED; Array/Mixed/nested object -> JSON; enum -> ENUM or VARCHAR;
   timestamps -> created_at/updated_at; ENGINE=InnoDB DEFAULT CHARSET=utf8mb4; snake_case table names.
7. Call rewrite_done(file="{rel}"). It verifies the file and returns the NEXT file. Repeat from step 1.
"""


def rewrite_status():
    root, cfg = _load()
    if not root:
        return NOT_INIT
    items = _read_checklist(root)
    done = sum(d for d, _ in items)
    left = [p for d, p in items if not d]
    return (f"{done}/{len(items)} done. Next: {left[0] if left else 'none'}\n"
            f"tables in {SQL_NAME}: {', '.join(_existing_tables(root)) or 'none'}")


def rewrite_schema(file=""):
    """List the schema folder, or read one schema file."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    base = root / cfg["schema_dir"]
    if not file:
        names = [_rel(root, Path(dp) / f) for dp, dn, fn in os.walk(base)
                 for f in sorted(fn) if f.endswith(SCHEMA_EXT)]
        return "\n".join(names) or "schema folder is empty"
    p = (root / file) if (root / file).is_file() else (base / file)
    if not p.is_file() or not _inside(base, p):
        return f"ERROR: not a file inside the schema folder: {file}"
    return p.read_text(encoding="utf-8", errors="replace")[:20000]


# ------------------------------------------------------------------ write tools
def rewrite_save(file, content):
    """Overwrite a checklist api file with its rewritten version (original is backed up once)."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    rel = "/".join(re.split(r"[\\/]+", file.strip()))
    if rel not in {p for _, p in _read_checklist(root)}:
        return f"ERROR: {rel} is not in the checklist. Use the path given by rewrite_next."
    target = (root / rel).resolve()
    if not _inside(root, target):
        return "ERROR: path escapes the project root"
    if not content or len(content.strip()) < 20:
        return "ERROR: content is empty"
    if "..." in content and re.search(r"//\s*\.\.\.|/\*\s*\.\.\.", content):
        return "ERROR: content contains a '...' placeholder. Send the COMPLETE file."

    backup = root / BACKUP_DIR / rel
    if not backup.exists() and target.is_file():
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(target.read_bytes())

    # check the model's own code while the JSX is still hidden behind markers
    prob = _bracket_problem(content)
    if prob:
        lines = content.splitlines()
        m = re.match(r"line (\d+):", prob)
        ctx = f"\n    {lines[int(m.group(1)) - 1].strip()[:120]}" if m and int(m.group(1)) <= len(lines) else ""
        return f"ERROR: bracket problem at {prob}.{ctx}\nFix it and save again."

    blocks = _masked(root, rel)[1]
    if blocks:
        content, missing = _restore(content, blocks)
        if missing:
            return ("ERROR: protected markup lines are missing: "
                    + ", ".join(f"/*__KEEP_{n}__*/" for n in missing)
                    + ". Keep every such line exactly as in the source and save again.")

    target.write_text(content, encoding="utf-8", newline="\n")

    st = _state(root)
    st.setdefault(rel, {})["saved"] = True
    _save_state(root, st)

    warn = []
    if MONGO_RX.search(_strip_comments(content)):
        warn.append("MongoDB references are still present")
    if not DB_IMPORT_RX.search(content):
        warn.append('missing `import db from "@/lib/db"`')
    return f"saved {rel}" + (f"\nWARNING: {'; '.join(warn)}. Fix and save again before rewrite_done." if warn else "")


def rewrite_write_types(name, content, overwrite=False):
    """Create types/<name>.ts (or .js) with exported types/interfaces."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    name = re.sub(r"\.(ts|js)$", "", (name or "").strip())
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        return "ERROR: name must be letters, digits, _ or - only (no path, no extension)"
    if "export" not in (content or ""):
        return "ERROR: content must export at least one type/interface"
    target = root / TYPES_DIR / f"{name}{CODE_EXT[cfg['language']][0].replace('x', '')}"
    if target.exists() and not overwrite:
        return (f"ERROR: {_rel(root, target)} already exists. Import it instead, "
                "or pass overwrite=true to replace it (keep every existing export).")
    target.parent.mkdir(exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    st = _state(root)
    cur = st.get("current")
    if cur:
        st.setdefault(cur, {}).setdefault("types", []).append(target.name)
        _save_state(root, st)
    return f"wrote {_rel(root, target)}  (import path: {cfg['types_alias']}/{name})"


def rewrite_append_sql(sql):
    """Append CREATE TABLE / CREATE INDEX statements to mysql.sql, skipping ones that already exist."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    clean = re.sub(r"^\s*--.*$", "", sql or "", flags=re.M)
    stmts = [s.strip() for s in clean.split(";") if s.strip()]
    if not stmts:
        return "ERROR: no SQL statements found"

    sql_file = root / SQL_NAME
    existing = sql_file.read_text(encoding="utf-8") if sql_file.is_file() else ""
    have_t = {t.lower() for t in TABLE_RX.findall(existing)}
    have_i = {i.lower() for i in INDEX_RX.findall(existing)}
    cur = _state(root).get("current", "unknown")

    added, skipped, out = [], [], []
    for s in stmts:
        if not ALLOWED_SQL_RX.match(s):
            return f"ERROR: only CREATE TABLE / CREATE INDEX are allowed. Rejected: {s[:60]}"
        mt, mi = TABLE_RX.match(s), INDEX_RX.match(s)
        name = (mt or mi).group(1).lower() if (mt or mi) else None
        if name is None:
            return f"ERROR: cannot read the name from: {s[:60]}"
        seen = have_t if mt else have_i
        if name in seen:
            skipped.append(name)
            continue
        seen.add(name)
        added.append(name)
        out.append(s + ";")

    if out:
        with open(sql_file, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"\n-- from {cur}\n" + "\n\n".join(out) + "\n")
        st = _state(root)
        st.setdefault(cur, {}).setdefault("tables", []).extend(added)
        _save_state(root, st)
    return (f"added: {', '.join(added) or 'none'}" +
            (f"\nalready existed, skipped: {', '.join(skipped)}" if skipped else ""))


def rewrite_done(file):
    """Verify the rewritten file, tick it in the checklist and return the next file."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    rel = "/".join(re.split(r"[\\/]+", file.strip()))
    items = _read_checklist(root)
    if rel not in {p for _, p in items}:
        return f"ERROR: {rel} is not in the checklist"
    if not _state(root).get(rel, {}).get("saved"):
        return (f"ERROR: {rel} is not rewritten yet. rewrite_done only confirms finished work. "
                "Rewrite the file now using the task below.\n\n" + rewrite_next())

    code = (root / rel).read_text(encoding="utf-8", errors="replace")
    problems = []
    if MONGO_RX.search(_strip_comments(code)):
        problems.append("MongoDB references remain (imports, ObjectId, models or connect helpers)")
    if not DB_IMPORT_RX.search(code):
        problems.append('missing `import db from "@/lib/db"`')
    if problems:
        return f"NOT DONE: {rel}\n- " + "\n- ".join(problems) + "\nFix, rewrite_save again, then call rewrite_done."

    _write_checklist(root, [(d or p == rel, p) for d, p in items])
    shutil.rmtree(_parts_dir(root, rel), ignore_errors=True)
    info = _state(root).get(rel, {})
    note = ""
    if not info.get("tables"):
        note = "\n(note: no tables were appended for this file; fine if they were added by an earlier file)"
    return f"checked off {rel}{note}\n\n" + rewrite_next()

def rewrite_skip(file, reason):
    """Defer a file the model cannot rewrite (too large/complex). It is listed at the end."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    rel = "/".join(re.split(r"[\\/]+", file.strip()))
    if rel not in {p for _, p in _read_checklist(root)}:
        return f"ERROR: {rel} is not in the checklist"
    st = _state(root)
    st.setdefault("skipped", {})[rel] = reason[:200]
    _save_state(root, st)
    return f"skipped {rel} (needs manual rewrite)\n\n" + rewrite_next()

# ------------------------------------------------------------------ harmony dispatch
# merge into the TOOLS dict used by handle_harmony():
REWRITE_TOOLS = {
    "rewrite_init": lambda a: rewrite_init(a["language"], a["project_root"], a["api_dir"], a["schema_dir"],
                                           a.get("types_alias", "@/types"), a.get("include_all", False)),
    "rewrite_next": lambda a: rewrite_next(),
    "rewrite_status": lambda a: rewrite_status(),
    "rewrite_schema": lambda a: rewrite_schema(a.get("file", "")),
    "rewrite_save": lambda a: rewrite_save(a["file"], a["content"]),
    "rewrite_write_types": lambda a: rewrite_write_types(a["name"], a["content"], a.get("overwrite", False)),
    "rewrite_append_sql": lambda a: rewrite_append_sql(a["sql"]),
    "rewrite_done": lambda a: rewrite_done(a["file"]),
    "rewrite_skip": lambda a: rewrite_skip(a["file"], a.get("reason", "")),
    "rewrite_part": lambda a: rewrite_part(a["file"], a["part"], a["content"]),
}


# ------------------------------------------------------------------ CLI
def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--language", required=True, choices=["ts", "js"])
    i.add_argument("--root", required=True)
    i.add_argument("--api", required=True, help="e.g. src/app/api")
    i.add_argument("--schema", required=True, help="folder with the MongoDB schemas/models")
    i.add_argument("--types-alias", default="@/types")
    i.add_argument("--include-all", action="store_true", help="list files even without MongoDB usage")
    sub.add_parser("status")
    sub.add_parser("next")
    c = sub.add_parser("check")
    c.add_argument("--root", required=True)
    a = ap.parse_args()
    if a.cmd == "init":
        os.environ["REWRITE_ROOT"] = str(Path(a.root).resolve())
        print(rewrite_init(a.language, a.root, a.api, a.schema, a.types_alias, a.include_all))
    elif a.cmd == "status":
        print(rewrite_status())
    elif a.cmd == "check":
        root = Path(a.root).resolve()
        cfg = json.loads((root / CONFIG_NAME).read_text(encoding="utf-8"))
        bad = 0
        for d, p in _read_checklist(root):
            f = root / p
            if d and f.is_file():
                prob = _bracket_problem(f.read_text(encoding="utf-8", errors="replace"))
                if prob:
                    bad += 1
                    print(f"{p}: {prob}")
        print(f"{bad} file(s) with bracket problems")
    else:
        print(rewrite_next())


if __name__ == "__main__":
    main()
#!/usr/bin/env python3
"""
convert_loop_tool.py - second rewrite job: convert remaining Mongo / old db.query code to MySQL rules.

State in the project root:
  convert_checklist.md   "- [ ] path | server|client"
  .convert_config.json   folders, types dir/alias
  .convert_state.json    progress
  .convert_backup/       original of every file before it is overwritten
  convert_notes.md       assumptions reported by the model (one section per file)

Setup (human, once):
  python -m gpt_oss.tools.convert_loop_tool init --root D:\\eshopadmin2024 --folders "src/app/(root)" "src/components" "src/lib" --exclude src/app/api
Tools for the LLM: convert_next, convert_save, convert_create, convert_done, convert_status.
Root: env CONVERT_ROOT, or the nearest parent of cwd that has .convert_config.json.
"""
import argparse
import json
import os
import re
from pathlib import Path

CONFIG_NAME, CHECKLIST_NAME, STATE_NAME = ".convert_config.json", "convert_checklist.md", ".convert_state.json"
BACKUP_DIR, NOTES_NAME, SQL_NAME = ".convert_backup", "convert_notes.md", "mysql.sql"
CODE_EXT = (".js", ".jsx", ".mjs", ".ts", ".tsx")
SKIP_DIRS = {"node_modules", ".git", ".next", "dist", "build", BACKUP_DIR}
SCHEMA_MAX = 6000

MONGO_RX = re.compile(
    r"mongoose|mongodb|MongoClient|clientPromise|dbConnect|connectDB|connectToDatabase"
    r"|(?-i:\bObjectId\b)|(?-i:\bisValidObjectId\b)"
    r"|new\s+Schema\b|@/models/|sanitizeMongooseObject", re.I)
NEEDS_RX = re.compile(r"\bdb\.query\s*\(|@/lib/db")
CLIENT_RX = re.compile(r"""\s*(?://[^\n]*\n\s*|/\*.*?\*/\s*)*["']use client["']""", re.S)
DB_IMPORT_RX = re.compile(r"""from\s+['"]@/lib/db['"]|require\(\s*['"]@/lib/db['"]\s*\)""")
INTERP_RX = re.compile(r"db\.query\(\s*`[^`]*\$\{")
SELECT_STAR_RX = re.compile(r"SELECT\s+\*", re.I)
CHECK_RX = re.compile(r"^- \[( |x)\] (.+?)(?:\s+\|\s+(.*))?$")


# ------------------------------------------------------------------ plumbing
def _find_root():
    env = os.environ.get("CONVERT_ROOT")
    if env:
        return Path(env).resolve()
    here = Path.cwd().resolve()
    for d in [here, *here.parents]:
        if (d / CONFIG_NAME).is_file():
            return d
    return None


def _load():
    root = _find_root()
    if root and (root / CONFIG_NAME).is_file():
        return root, json.loads((root / CONFIG_NAME).read_text(encoding="utf-8"))
    return None, None


NOT_INIT = "ERROR: not initialised. Ask the user to run the convert init command."


def _rel(root, p):
    return Path(p).resolve().relative_to(root).as_posix()


def _inside(root, p):
    p = Path(p).resolve()
    return p == root or root in p.parents


def _norm(file):
    return "/".join(x for x in re.split(r"[\\/]+", file.strip()) if x)


def _strip_comments(code):
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    return re.sub(r"(^|[^:])//.*", r"\1", code)


def _is_client(code):
    return bool(CLIENT_RX.match(code))


def _read_checklist(root):
    f = root / CHECKLIST_NAME
    items = []
    if f.is_file():
        for line in f.read_text(encoding="utf-8").splitlines():
            m = CHECK_RX.match(line)
            if m:
                items.append((m.group(1) == "x", m.group(2).split(" | ")[0].strip(), m.group(3) or ""))
    return items


def _write_checklist(root, items):
    head = ("# Mongo / db.query -> MySQL conversion checklist\n\nFormat: path | server or client\n"
            "Managed by convert_loop_tool.py. Do not edit by hand.\n\n")
    body = "\n".join(f"- [{'x' if d else ' '}] {p}" + (f" | {k}" if k else "") for d, p, k in items)
    (root / CHECKLIST_NAME).write_text(head + body + "\n", encoding="utf-8")


def _state(root):
    try:
        return json.loads((root / STATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(root, st):
    (root / STATE_NAME).write_text(json.dumps(st, indent=2), encoding="utf-8")


# ------------------------------------------------------------------ context for the model
def _db_shape(root):
    for base in ("src/lib", "lib"):
        for ext in (".js", ".ts"):
            p = root / base / f"db{ext}"
            if p.is_file():
                txt = p.read_text(encoding="utf-8", errors="replace")
                rel = _rel(root, p)
                if re.search(r"query\s*[:=].*\[0\]|\)\s*\)\s*\[0\]", txt):
                    return (f"{rel}: db.query(sql, params) returns the ROWS ARRAY directly. "
                            "Write `const rows = await db.query(...)`, NOT `const [rows] = ...`.")
                return (f"{rel}: check its exports. If db.query returns [rows, fields], use "
                        "`const [rows] = await db.query(...)`.")
    return "src/lib/db.(js|ts) NOT FOUND"


def _types_index(root, cfg):
    out = []
    d = root / cfg["types_dir"]
    if d.is_dir():
        for p in sorted(d.iterdir()):
            if p.suffix in CODE_EXT:
                t = p.read_text(encoding="utf-8", errors="replace")
                names = re.findall(r"@typedef\s+\{[^}]*\}\s+(\w+)", t) + \
                        re.findall(r"export\s+(?:interface|type)\s+(\w+)", t)
                out.append(f'{cfg["types_alias"]}/{p.stem}: {", ".join(names) or "(no types found)"}')
    return out


def _tables(root):
    f, out = root / SQL_NAME, {}
    if not f.is_file():
        return out
    txt = f.read_text(encoding="utf-8", errors="replace")
    skip = {"PRIMARY", "KEY", "UNIQUE", "INDEX", "CONSTRAINT", "FOREIGN", "FULLTEXT"}
    for m in re.finditer(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?(\w+)[`\"]?\s*\((.*?)\n\)[^;]*;",
                         txt, re.I | re.S):
        cols = []
        for line in m.group(2).splitlines():
            mm = re.match(r"\s*[`\"]?(\w+)[`\"]?\s+[A-Za-z]", line)
            if mm and mm.group(1).upper() not in skip:
                cols.append(mm.group(1))
        out[m.group(1)] = cols
    return out


def _tables_block(root, source):
    tables = _tables(root)
    if not tables:
        return "(mysql.sql has no tables yet)"
    low = source.lower().replace("_", "")
    rel = [t for t in tables if t.lower().replace("_", "").rstrip("s") in low]
    lines = [f"- {t}: {', '.join(tables[t])}" for t in rel]
    rest = [t for t in tables if t not in rel]
    return ("\n".join(lines) or "(no obvious match)") + \
           ("\nOther tables: " + ", ".join(rest) if rest else "")


# ------------------------------------------------------------------ checks
def _check(code, client_original):
    """-> (errors, warnings). Cheap deterministic rules from the conversion prompt."""
    bare = _strip_comments(code)
    errors, warns = [], []
    hits = [m.group(0) for m in MONGO_RX.finditer(bare)]
    if hits:
        errors.append("MongoDB leftovers remain: " + ", ".join(sorted(set(hits))[:5])
                      + ". Replace or remove them as the rules say.")
    if INTERP_RX.search(code):
        errors.append("a SQL string is built with ${...}. Use ? placeholders and pass values in the params array.")
    if (client_original or _is_client(code)) and (DB_IMPORT_RX.search(code) or re.search(r"\bdb\.query\b", bare)):
        errors.append('"use client" code must not import @/lib/db or call db.query. Move the query to a server '
                      "action / helper with convert_create and import that instead.")
    if SELECT_STAR_RX.search(code) and "@/mysql_types/" not in code and "mysql_types" not in code:
        warns.append("SELECT * is used without a JSDoc typedef imported from the mysql_types folder")
    if re.search(r"findOne|findById", code) and not re.search(r"LIMIT\s+1", code, re.I):
        warns.append("single-record lookup without LIMIT 1")
    if re.search(r"\bdb\.query\b", bare) and not re.search(r"toClient|AS\s+_id", code):
        warns.append("db.query results are not wrapped with toClient(); client components read _id")
    return errors, warns


# ------------------------------------------------------------------ init
def convert_init(project_root, folders, exclude=(), types_dir="src/mysql_types",
                 types_alias="@/mysql_types", include_all=False):
    root = Path(project_root).expanduser().resolve()
    if not root.is_dir():
        return f"ERROR: not a directory: {project_root}"
    excl = [(root / e).resolve() for e in exclude]
    cfg = {"folders": [f.replace("\\", "/") for f in folders], "exclude": [e.replace("\\", "/") for e in exclude],
           "types_dir": types_dir.replace("\\", "/"), "types_alias": types_alias.rstrip("/")}
    (root / CONFIG_NAME).write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    (root / types_dir).mkdir(parents=True, exist_ok=True)

    old = {p: d for d, p, _ in _read_checklist(root)}
    found = []
    for f in folders:
        base = (root / f).resolve()
        if not base.is_dir() or not _inside(root, base):
            return f"ERROR: folder not found inside root: {f}"
        for dp, dn, fn in os.walk(base):
            dn[:] = sorted(d for d in dn if d not in SKIP_DIRS
                           and not any(_inside(e, Path(dp) / d) for e in excl))
            for name in sorted(fn):
                p = Path(dp) / name
                if not name.endswith(CODE_EXT) or name.endswith(".d.ts") or ".test." in name:
                    continue
                if any(_inside(e, p) for e in excl) or _inside((root / types_dir).resolve(), p):
                    continue
                code = p.read_text(encoding="utf-8", errors="replace")
                rel = _rel(root, p)
                if include_all or MONGO_RX.search(code) or NEEDS_RX.search(code) or rel in old:
                    found.append((old.get(rel, False), rel, "client" if _is_client(code) else "server"))
    found = sorted(set(found), key=lambda x: x[1])
    _write_checklist(root, found)
    clients = sum(1 for _, _, k in found if k == "client")
    return (f"initialised {root}\n  {len(found)} files ({sum(d for d, _, _ in found)} done), "
            f"{clients} are 'use client' files that need their queries moved to the server")


# ------------------------------------------------------------------ loop tools
def convert_next():
    root, cfg = _load()
    if not root:
        return NOT_INIT
    items = _read_checklist(root)
    todo = [(p, k) for d, p, k in items if not d]
    if not todo:
        return f"ALL DONE: {len(items)}/{len(items)} files converted. Tell the user to review {NOTES_NAME}."
    rel, kind = todo[0]
    src = root / rel
    if not src.is_file():
        return f"ERROR: checklist file is missing on disk: {rel}"
    source = src.read_text(encoding="utf-8", errors="replace")
    st = _state(root)
    st["current"] = rel
    _save_state(root, st)

    lang = "tsx" if rel.endswith((".tsx", ".jsx")) else ("ts" if rel.endswith(".ts") else "js")
    n_done = sum(1 for d, _, _ in items if d)
    client_note = ""
    if kind == "client":
        client_note = ('\nThis is a "use client" file. It must NOT import @/lib/db or call db.query. Steps:\n'
                       "  a. Create a server action or helper file with convert_create (start it with "
                       '"use server" for actions) that holds the MySQL query.\n'
                       "  b. Save this file with convert_save, importing and calling that function instead.\n")
    return f"""NEXT FILE ({n_done + 1}/{len(items)}): {rel}  [{kind}]
{client_note}
## Source
```{lang}
{source}
```

## Context
- DB helper: {_db_shape(root)}
- Type files ({cfg["types_alias"]}/<module>): {"; ".join(_types_index(root, cfg)) or "none yet"}
- Relevant tables and columns from {SQL_NAME} (do not invent columns; mark doubts with // TODO: verify column):
{_tables_block(root, source)}

## Steps
1. Apply the conversion rules from the developer message to this file.
2. If a type file or table is missing, create the type file with convert_create (JS typedef files end with
   `export {{}};`) and mention the missing table in the assumptions.
3. Call convert_save(file="{rel}", content=<the COMPLETE converted file>, assumptions=<short bullet list>).
4. Call convert_done(file="{rel}"). It returns the NEXT file.
"""


def convert_save(file, content, assumptions=""):
    root, cfg = _load()
    if not root:
        return NOT_INIT
    rel = _norm(file)
    items = {p: k for _, p, k in _read_checklist(root)}
    if rel not in items:
        return f"ERROR: {rel} is not in the checklist. Use the path given by convert_next."
    target = (root / rel).resolve()
    if not _inside(root, target):
        return "ERROR: path escapes the project root"
    if not content or len(content.strip()) < 20:
        return "ERROR: content is empty"
    if re.search(r"//\s*\.\.\.|/\*\s*\.\.\.", content):
        return "ERROR: content contains a '...' placeholder. Send the COMPLETE file."

    errors, warns = _check(content, items[rel] == "client")
    if errors:
        return "ERROR: not saved.\n- " + "\n- ".join(errors) + "\nFix and call convert_save again."

    backup = root / BACKUP_DIR / rel
    if not backup.exists() and target.is_file():
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(target.read_bytes())
    target.write_text(content, encoding="utf-8", newline="\n")

    if assumptions.strip():
        with open(root / NOTES_NAME, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"\n## {rel}\n{assumptions.strip()}\n")
    st = _state(root)
    st.setdefault(rel, {})["saved"] = True
    _save_state(root, st)
    return f"saved {rel}" + ("\nWARNING: " + "; ".join(warns) if warns else "")


def convert_create(file, content):
    """New server action / helper / type file."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    rel = _norm(file)
    target = (root / rel).resolve()
    if not _inside(root, target) or not rel.startswith("src/") or not rel.endswith(CODE_EXT):
        return "ERROR: new files must be code files under src/ inside the project"
    if target.exists():
        return f"ERROR: {rel} already exists. Import it instead."
    if not content or len(content.strip()) < 10:
        return "ERROR: content is empty"
    is_types = rel.startswith(cfg["types_dir"] + "/")
    if not is_types:
        errors, _ = _check(content, False)
        if errors:
            return "ERROR: not created.\n- " + "\n- ".join(errors)
    elif rel.endswith(".js") and "export {}" not in content:
        return "ERROR: JS typedef files must end with `export {};`"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    st = _state(root)
    st.setdefault(st.get("current", "_"), {}).setdefault("created", []).append(rel)
    _save_state(root, st)
    return f"created {rel}"


def convert_done(file):
    root, cfg = _load()
    if not root:
        return NOT_INIT
    rel = _norm(file)
    items = _read_checklist(root)
    kinds = {p: k for _, p, k in items}
    if rel not in kinds:
        return f"ERROR: {rel} is not in the checklist"
    if not _state(root).get(rel, {}).get("saved"):
        return (f"ERROR: {rel} is not converted yet. Convert it now using the task below.\n\n" + convert_next())
    code = (root / rel).read_text(encoding="utf-8", errors="replace")
    errors, _ = _check(code, kinds[rel] == "client")
    if errors:
        return f"NOT DONE: {rel}\n- " + "\n- ".join(errors) + "\nFix, convert_save again, then convert_done."
    _write_checklist(root, [(d or p == rel, p, k) for d, p, k in items])
    return f"checked off {rel}\n\n" + convert_next()


def convert_status():
    root, cfg = _load()
    if not root:
        return NOT_INIT
    items = _read_checklist(root)
    left = [p for d, p, _ in items if not d]
    return f"{sum(d for d, _, _ in items)}/{len(items)} done. Next: {left[0] if left else 'none'}"


CONVERT_TOOLS = {
    "convert_next": lambda a: convert_next(),
    "convert_save": lambda a: convert_save(a["file"], a["content"], a.get("assumptions", "")),
    "convert_create": lambda a: convert_create(a["file"], a["content"]),
    "convert_done": lambda a: convert_done(a["file"]),
    "convert_status": lambda a: convert_status(),
}


# ------------------------------------------------------------------ CLI
def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--root", required=True)
    i.add_argument("--folders", nargs="+", required=True, help="e.g. src/app src/components src/lib")
    i.add_argument("--exclude", nargs="*", default=["src/app/api"], help="e.g. src/app/api")
    i.add_argument("--types-dir", default="src/mysql_types")
    i.add_argument("--types-alias", default="@/mysql_types")
    i.add_argument("--include-all", action="store_true")
    for name in ("status", "next"):
        s = sub.add_parser(name)
        s.add_argument("--root", required=True)
    a = ap.parse_args()
    os.environ["CONVERT_ROOT"] = str(Path(a.root).resolve())
    if a.cmd == "init":
        print(convert_init(a.root, a.folders, a.exclude, a.types_dir, a.types_alias, a.include_all))
    elif a.cmd == "status":
        print(convert_status())
    else:
        print(convert_next())


if __name__ == "__main__":
    main()
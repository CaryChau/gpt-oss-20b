#!/usr/bin/env python3
"""
rewrite_loop_tool.py - drive a local LLM through a MongoDB -> MySQL API rewrite,
one file at a time. State lives in the project root:

  rewrite_checklist.md   - "- [ ] path" / "- [x] path", one line per api file
  .rewrite_config.json   - language, folders, alias
  .rewrite_state.json    - per-file progress (saved / types / tables)
  .rewrite_backup/       - original copy of every file before it is overwritten
  types/                 - generated row type (JSDoc @typedef in JS projects) files
  mysql.sql              - appended CREATE TABLE statements

Setup (human, once):
  python rewrite_loop_tool.py init --language js --root D:\\admin_echargelink \\
         --api src/app/api --schema src/models
Then the LLM calls the tools below (also usable as CLI: status / next).
Root is found via env REWRITE_ROOT or by searching upward from the cwd.
"""

"""
normalize:
python -m gpt_oss.tools.rewrite_loop_tool normalize --root D:\admin_Echargelink products.productVariants=product_variants:productId productVariants.warehouseInventory=product_warehouse_inventory:productVariantId
python -m gpt_oss.tools.rewrite_loop_tool normalize-build --root D:\admin_Echargelink
python -m gpt_oss.chat --profile normalize --rewrite-root
"""
"""
jsDoc
python -m gpt_oss.tools.rewrite_loop_tool fix-types --root D:\eshopadmin2024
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
STATE_NAME, BACKUP_DIR, SQL_NAME, TYPES_DIR = ".rewrite_state.json", ".rewrite_backup", "mysql.sql", "src/mysql_types"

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

# ------------------------------------------------------------------ type cast
def _type_props(root, cfg, source):
    out = []
    for p in (root / TYPES_DIR).glob("*"):
        if p.is_file() and re.search(rf"\b{re.escape(p.stem)}\b", source, re.I):
            out.append(f"### {p.name}\n{_fence(p.read_text(encoding='utf-8', errors='replace')[:3000], p.suffix.lstrip('.'))}")
    return "\n".join(out) or "(no type file matched; create one with rewrite_write_types first)"

SEL_ASSIGN_RX = re.compile(r"\b(?:const|let)\s+\[\s*(\w+)\s*\]\s*=\s*await\s+db\.query\(\s*[`\"']\s*SELECT\b", re.I)


def _cast_errors(code, is_ts):
    bare = _strip_comments(code)
    errs = []
    for name in SEL_ASSIGN_RX.findall(bare):
        if is_ts:
            ok = re.search(rf"\b{name}\s+as\s+\w+", bare) or re.search(rf"\b{name}\s*\)\s*as\s+\w+", bare)
        else:
            ok = re.search(rf"@type\s*\{{[^}}]*\}}\s*\*/\s*\(\s*{name}\b", code)
        if not ok:
            errs.append(f"`{name}` holds SELECT rows but is never cast to a row type. "
                        + ("Use `const x = " + name + " as Row[];`" if is_ts else
                           "Use `const x = /** @type {Row[]} */ (" + name + ");`") + " and use x afterwards.")
    
    if not is_ts:
        for t, alias in re.findall(r"@typedef\s*\{import\([^)]*\)\.(\w+)\}\s+(\w+)", code):
            if not re.search(rf"@type\s*\{{[^}}]*\b{alias}\b", code):
                errs.append(f"typedef `{alias}` is declared but never used in a cast")
    return errs

# ------------------------------------------------------------------ normalize (second pass)
NORM_CHECKLIST, NORM_BACKUP = "normalize_checklist.md", ".rewrite_backup_norm"

def _top_parent(rules, r):
    fields = {x["field"]: x for x in rules}
    seen = set()
    while r["parent"] in fields and r["parent"] not in seen:
        seen.add(r["parent"])
        r = fields[r["parent"]]
    return r["parent"]


def _spec_path(cfg, top):
    ext = ".ts" if cfg["language"] == "ts" else ".js"
    return f"src/lib/{top}Children{ext}"


def normalize_write_lib(name, content):
    """Save a shared child-spec file in src/lib. Never overwrites."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    if not re.fullmatch(r"[a-z]\w*Children", name or ""):
        return "ERROR: name must look like productsChildren (letters, digits, ending in Children)"
    rel = _spec_path(cfg, name[:-len("Children")])
    target = root / rel
    if target.exists():
        return f"ERROR: {rel} already exists. Import it instead."
    if "export" not in (content or "") or "withChildren" in content:
        return "ERROR: the file must export the spec array only (no withChildren call)"
    bad = [r for r in _rules(cfg) if r["table"] in content and r["fk"] not in content]
    if bad:
        return "ERROR: every spec entry needs its fk. Missing for: " + ", ".join(r["table"] for r in bad)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    return f"created {rel}  (import path: @/lib/{name})"

def _snake(s):
    return re.sub(r"(?<!^)(?=[A-Z])", "_", s).lower()


def _parse_rule(spec):
    """'products.productVariants=product_variants:productId' -> (path, rule)"""
    path, _, rhs = spec.partition("=")
    path, rhs = path.strip(), rhs.strip()
    table, _, fk = rhs.partition(":")
    if not re.fullmatch(r"\w+\.\w+", path) or not re.fullmatch(r"\w+", table) or (fk and not re.fullmatch(r"\w+", fk)):
        raise ValueError(f"bad rule '{spec}'. Use parent.field=child_table[:foreignKey]")
    rule = {"table": table}
    if fk:
        rule["foreignKey"] = fk
    return path, rule


def _set_normalize(root, specs):
    f = root / CONFIG_NAME
    cfg = json.loads(f.read_text(encoding="utf-8"))
    norm = cfg.setdefault("normalize", {})
    try:
        for s in specs:
            path, rule = _parse_rule(s)
            norm[path] = rule
    except ValueError as e:
        return f"ERROR: {e}"
    f.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return f"normalize rules: {len(norm)}"


def _rules(cfg):
    raw = cfg.get("normalize") or {}
    norm = {}
    for path, r in raw.items():
        if isinstance(r, str):                 # old format: "parent.field": "child_table"
            r = {"table": r}
        if not isinstance(r, dict) or "table" not in r or not re.fullmatch(r"\w+\.\w+", path):
            continue                           # ignore malformed entries instead of crashing
        norm[path] = r
    by_field = {p.split(".")[1]: r["table"] for p, r in norm.items()}
    out = []
    for path, r in norm.items():
        parent, field = path.split(".")
        out.append({"path": path, "parent": parent, "field": field, "table": r["table"],
                    "parentTable": r.get("parentTable") or by_field.get(parent) or _snake(parent),
                    "fk": r.get("foreignKey") or (parent[0].lower() + parent[1:]).rstrip("s") + "Id"})
    return out


def _table_block(root, table):
    f = root / SQL_NAME
    if not f.is_file():
        return None
    m = re.search(rf"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?{re.escape(table)}[`\"]?\s*\(.*?\n\)[^;]*;",
                  f.read_text(encoding="utf-8"), re.I | re.S)
    return m.group(0) if m else None


def _has_column(block, col):
    return bool(block and re.search(rf"^\s*[`\"]?{re.escape(col)}[`\"]?\s+[A-Za-z]", block, re.M))


def _read_norm(root):
    f, items = root / NORM_CHECKLIST, []
    if f.is_file():
        for line in f.read_text(encoding="utf-8").splitlines():
            m = CHECK_RX.match(line)
            if m:
                items.append((m.group(1) == "x", m.group(2).split(" | ")[0].strip(), (m.group(3) or "").strip()))
    return items


def _write_norm(root, items):
    head = ("# Normalize checklist (second pass)\n\nFormat: path | rules that apply\n"
            "Managed by rewrite_loop_tool.py. Do not edit by hand.\n\n")
    (root / NORM_CHECKLIST).write_text(
        head + "\n".join(f"- [{'x' if d else ' '}] {p} | {m}" for d, p, m in items) + "\n", encoding="utf-8")


def normalize_build():
    """List finished api files that still use a nested field as JSON instead of its child table."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    rules = _rules(cfg)
    if not rules:
        return "ERROR: no normalize rules in the config. Add them with the 'normalize' command."
    old = {p: d for d, p, _ in _read_norm(root)}
    rows = []
    for done, rel in _read_checklist(root):
        f = root / rel
        if not done or not f.is_file():
            continue
        code = _strip_comments(f.read_text(encoding="utf-8", errors="replace"))
        hit = [r["path"] for r in rules
               if re.search(rf"\b{re.escape(r['field'])}\b", code)
               and not re.search(rf"\b{re.escape(r['table'])}\b", code)]      # already uses the child table
        if hit:
            rows.append((old.get(rel, False), rel, ",".join(hit)))
    _write_norm(root, rows)
    return f"{NORM_CHECKLIST}: {len(rows)} files to normalize ({sum(d for d, _, _ in rows)} already done)"


def normalize_next():
    root, cfg = _load()
    if not root:
        return NOT_INIT
    if not (root / NORM_CHECKLIST).is_file():
        msg = normalize_build()
        if msg.startswith("ERROR"):
            return msg
    items = _read_norm(root)
    todo = [(p, m) for d, p, m in items if not d]
    if not todo:
        return (f"ALL DONE: {len(items)}/{len(items)} files normalized. Tell the user to review {SQL_NAME}; "
                "existing data must still be migrated into the child tables.")
    rel, meta = todo[0]
    src = root / rel
    if not src.is_file():
        return f"ERROR: checklist file is missing on disk: {rel}"
    code = src.read_text(encoding="utf-8", errors="replace")
    st = _state(root)
    st["current"] = rel
    _save_state(root, st)

    rules = {r["path"]: r for r in _rules(cfg)}
    mine = [rules[p] for p in meta.split(",") if p in rules]
    blocks = []
    for r in mine:
        child, parent = _table_block(root, r["table"]), _table_block(root, r["parentTable"])
        blocks.append(
            f"### {r['path']} -> child table `{r['table']}`, foreign key `{r['fk']}` -> `{r['parentTable']}`.`id`\n"
            + (f"- child table exists:\n{_fence(child, 'sql')}\n" if child else
               "- child table `" + r["table"] + "` is NOT CREATED YET (do step 1)\n")
            + (f"- parent table `{r['parentTable']}` still has column `{r['field']}` (do step 2)\n"
               if _has_column(parent, r["field"]) else
               f"- parent table `{r['parentTable']}`: column `{r['field']}` is already dropped\n"
               if parent else f"- parent table `{r['parentTable']}` is not in {SQL_NAME}\n"))

    schema = []
    for p in _related_schema(root, cfg, code):
        txt = p.read_text(encoding="utf-8", errors="replace")
        schema.append(f"### {_rel(root, p)}\n{_fence(txt[:4000], p.suffix.lstrip('.'))}")
    lang = cfg["language"]
    n_done = sum(1 for d, _, _ in items if d)
    allr = _rules(cfg)
    tops = sorted({_top_parent(allr, r) for r in mine})
    spec_lines = []
    for top in tops:
        rel_spec = _spec_path(cfg, top)
        f = root / rel_spec
        if f.is_file():
            spec_lines.append(f"- `{top}Children` EXISTS at @/lib/{top}Children. Import it, do not redefine it:\n"
                              + _fence(f.read_text(encoding='utf-8')[:2500], lang))
        else:
            group = [r for r in allr if _top_parent(allr, r) == top]
            spec_lines.append(f"- `{top}Children` does NOT exist. Create it FIRST with normalize_write_lib "
                              f"(name=\"{top}Children\"). It exports the spec for ALL these rules, nested ones "
                              "inside `children`:\n" + "\n".join(
                                  f"    {r['path']} -> table {r['table']}, fk {r['fk']}" for r in group))
    spec_txt = "\n".join(spec_lines)
    shared = {}
    for r in allr:
        shared.setdefault(r["table"], []).append(r)
    shared_txt = "\n".join(
        f"- `{t}`: " + ", ".join(f"`{x['fk']}` -> `{x['parentTable']}`.`id` ({x['path']})" for x in rs)
        for t, rs in shared.items() if any(x in mine for x in rs)) or "(none)"

    return f"""NORMALIZE ({n_done + 1}/{len(items)}): {rel}
This file was already rewritten to MySQL, but it still keeps these nested fields in a JSON column.
Change it to use the child tables.

## Source
{_fence(code, lang)}

## Rules for this file
{chr(10).join(blocks)}
## Tables shared by several rules
{shared_txt}
## Shared child spec
{spec_txt}
## MongoDB schema (field names and types of the sub-documents)
{chr(10).join(schema) if schema else "(none matched; call rewrite_schema)"}

## Steps
1. For every child table that is NOT CREATED YET, call rewrite_append_sql with its CREATE TABLE:
   - `id` CHAR(24) NOT NULL PRIMARY KEY (the sub-document's _id, or a generated 24-hex id).
   - `position` INT NOT NULL DEFAULT 0. Children are written in array order, position = array index.
   - One foreign key column CHAR(24) per rule listed under "Tables shared by several rules" below, each with an
     INDEX and a FOREIGN KEY to the parent `id` ON DELETE CASCADE. Make them NOT NULL when only one rule uses
     the table, and NULL when several rules share it (a row belongs to one parent only).
   - One column per field of the sub-document with the ORIGINAL names (camelCase stays camelCase), using the
     usual mapping: String VARCHAR(255)/TEXT, Number INT/DECIMAL(18,2), Boolean TINYINT(1), Date DATETIME,
     ObjectId CHAR(24), nested object or array JSON.
   - ENGINE=InnoDB DEFAULT CHARSET=utf8mb4. The parent table must already be in mysql.sql.
2. For every parent column still present, call normalize_drop_column(table, column).
3. Rewrite the queries in this file:
    - reads: do NOT JOIN. Load the parents, then call withChildren(db, <parents>, <top>Children) with the shared spec
     from "@/lib/<top>Children" (see "Shared child spec"). Never write the spec inline in a route.
   - inserts/updates of the parent: stop writing the JSON column; write the children (insert, update by id, or
     delete + insert). Sub-documents without an id get one: crypto.randomBytes(12).toString("hex");
   - deletes of the parent: delete its children too;
   - conditions on the nested field (JSON_CONTAINS, JSON_EXTRACT ...) become normal WHERE/JOIN on the child table.
4. Call normalize_save(file="{rel}", content=<the COMPLETE file>), then normalize_done(file="{rel}").
"""


def normalize_save(file, content):
    root, cfg = _load()
    if not root:
        return NOT_INIT
    rel = "/".join(re.split(r"[\\/]+", file.strip()))
    items = {p: m for _, p, m in _read_norm(root)}
    if rel not in items:
        return f"ERROR: {rel} is not in the normalize checklist. Use the path given by normalize_next."
    target = (root / rel).resolve()
    if not _inside(root, target):
        return "ERROR: path escapes the project root"
    if not content or len(content.strip()) < 20:
        return "ERROR: content is empty"
    if re.search(r"//\s*\.\.\.|/\*\s*\.\.\.", content):
        return "ERROR: content contains a '...' placeholder. Send the COMPLETE file."

    rules = {r["path"]: r for r in _rules(cfg)}
    bare, errors = _strip_comments(content), []
    for p in items[rel].split(","):
        r = rules.get(p)
        if not r:
            continue
        if not re.search(rf"\b{re.escape(r['table'])}\b", bare):
            errors.append(f"never queries the child table `{r['table']}`")
        if re.search(r"JSON_\w+\(\s*[`\"']?" + re.escape(r["field"]) + r"\b", bare):
            errors.append(f"still applies JSON_* functions to the column `{r['field']}`")
    if "withChildren(" in bare:
        for top in {_top_parent(_rules(cfg), rules[p]) for p in items[rel].split(",") if p in rules}:
            if (root / _spec_path(cfg, top)).is_file() and f"{top}Children" not in bare:
                errors.append(f"use the shared spec `{top}Children` from @/lib/{top}Children, not an inline list")
    hits = sorted({m.group(0) for m in MONGO_RX.finditer(bare)})
    if hits:
        errors.append("MongoDB leftovers: " + ", ".join(hits[:5]))
    if errors:
        return "ERROR: not saved.\n- " + "\n- ".join(errors) + "\nFix and call normalize_save again."

    backup = root / NORM_BACKUP / rel
    if not backup.exists() and target.is_file():
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(target.read_bytes())
    target.write_text(content, encoding="utf-8", newline="\n")
    st = _state(root)
    st.setdefault("normalize", {}).setdefault(rel, {})["saved"] = True
    _save_state(root, st)
    return f"saved {rel}"


def normalize_drop_column(table, column):
    """Remove a normalized column from its CREATE TABLE in mysql.sql. Only rule fields are allowed."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    if not any(r["parentTable"].lower() == table.lower() and r["field"] == column for r in _rules(cfg)):
        return "ERROR: only a column that is the field of a normalize rule can be dropped"
    f = root / SQL_NAME
    txt = f.read_text(encoding="utf-8")
    m = re.search(rf"(CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?{re.escape(table)}[`\"]?\s*\()(.*?)(\n\)[^;]*;)",
                  txt, re.I | re.S)
    if not m:
        return f"ERROR: table {table} not found in {SQL_NAME}"
    rx = re.compile(rf"^\s*[`\"]?{re.escape(column)}[`\"]?\s+[A-Za-z]")
    lines = m.group(2).split("\n")
    keep = [l for l in lines if not rx.match(l)]
    if len(keep) == len(lines):
        return f"column {column} is not in {table}; nothing to do"
    last = max(i for i, l in enumerate(keep) if l.strip())
    keep[last] = keep[last].rstrip().rstrip(",")
    f.write_text(txt[:m.start(2)] + "\n".join(keep) + txt[m.end(2):], encoding="utf-8", newline="\n")
    left = re.search(rf"\b{re.escape(column)}\b", "\n".join(keep))
    return f"dropped {table}.{column}" + (f"\nWARNING: `{column}` is still mentioned in {table} (an index?). Check it." if left else "")


def normalize_done(file):
    root, cfg = _load()
    if not root:
        return NOT_INIT
    rel = "/".join(re.split(r"[\\/]+", file.strip()))
    items = _read_norm(root)
    meta = {p: m for _, p, m in items}
    if rel not in meta:
        return f"ERROR: {rel} is not in the normalize checklist"
    if not _state(root).get("normalize", {}).get(rel, {}).get("saved"):
        return f"ERROR: {rel} is not normalized yet. Do it now using the task below.\n\n" + normalize_next()
    rules = {r["path"]: r for r in _rules(cfg)}
    errors = []
    for p in meta[rel].split(","):
        r = rules.get(p)
        if not r:
            continue
        if _table_block(root, r["table"]) is None:
            errors.append(f"child table `{r['table']}` is not in {SQL_NAME}: call rewrite_append_sql")
        if _has_column(_table_block(root, r["parentTable"]), r["field"]):
            errors.append(f"`{r['parentTable']}`.`{r['field']}` is still a column: "
                          f'call normalize_drop_column(table="{r["parentTable"]}", column="{r["field"]}")')
        cb = _table_block(root, r["table"])
        if cb is not None and not _has_column(cb, r["fk"]):
            errors.append(f"child table `{r['table']}` has no column `{r['fk']}`")
        if cb is not None and not _has_column(cb, "position"):
            errors.append(f"child table `{r['table']}` has no column `position`")
    if errors:
        return f"NOT DONE: {rel}\n- " + "\n- ".join(errors)
    _write_norm(root, [(d or p == rel, p, m) for d, p, m in items])
    return f"checked off {rel}\n\n" + normalize_next()


NORMALIZE_TOOLS = {
    "normalize_next": lambda a: normalize_next(),
    "normalize_save": lambda a: normalize_save(a["file"], a["content"]),
    "normalize_drop_column": lambda a: normalize_drop_column(a["table"], a["column"]),
    "normalize_done": lambda a: normalize_done(a["file"]),
    "normalize_write_lib": lambda a: normalize_write_lib(a["name"], a["content"]),
}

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


# ------------------------------------------------------------------ init
def rewrite_init(language, project_root, api_dir, schema_dir, types_alias="@/mysql_types", include_all=False, normalize=()):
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

    try:
        prev = json.loads((root / CONFIG_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prev = {}
    cfg = {"language": language, "api_dir": _rel(root, api), "schema_dir": _rel(root, schema),
           "types_alias": types_alias.rstrip("/"), "normalize": prev.get("normalize", {})}
    (root / CONFIG_NAME).write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    if normalize:
        res = _set_normalize(root, normalize)
        if res.startswith("ERROR"):
            return res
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
def _split_source(code):
    """Split into parts <= PART_MAX chars. Cuts only at line ends outside strings/comments,
    preferring top-level boundaries (bracket depth 0), then depth 1, then depth 2."""
    cands, depth, state = [], 0, None        # cands: (offset after newline, depth)
    i, n = 0, len(code)
    while i < n:
        c, nxt = code[i], (code[i + 1] if i + 1 < n else "")
        if state is None:
            if c == "/" and nxt == "/":
                state = "//"; i += 2; continue
            if c == "/" and nxt == "*":
                state = "/*"; i += 2; continue
            if c in "'\"`":
                state = c
            elif c in "{([":
                depth += 1
            elif c in "})]":
                depth = max(0, depth - 1)
            elif c == "\n":
                cands.append((i + 1, depth))
        elif state == "//":
            if c == "\n":
                state = None; cands.append((i + 1, depth))
        elif state == "/*":
            if c == "*" and nxt == "/":
                state = None; i += 2; continue
        else:                                  # inside a string
            if c == "\\":
                i += 2; continue
            if c == state:
                state = None
            elif c == "\n" and state != "`":
                state = None                   # unterminated quote (regex etc.): recover
        i += 1

    parts, start = [], 0
    while n - start > PART_MAX:
        lo, hi = start + PART_MAX // 3, start + PART_MAX
        window = [(o, d) for o, d in cands if lo < o <= hi]
        pick = None
        for want in (0, 1, 2):
            ds = [o for o, d in window if d == want]
            if ds:
                pick = ds[-1]; break
        if pick is None:
            pick = window[-1][0] if window else hi
        parts.append(code[start:pick]); start = pick
    parts.append(code[start:])
    return [p for p in parts if p.strip()]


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


def _assemble(root, rel, total):
    d = _parts_dir(root, rel)
    text = "".join((d / f"{i}.part").read_text(encoding="utf-8").rstrip("\n") + "\n"
                   for i in range(1, total + 1))
    msg = rewrite_save(rel, text)
    return (f"all {total} parts received and assembled.\n{msg}\n"
            f'Next: call rewrite_done(file="{rel}").')


def _chunk_prompt(root, cfg, rel, orig, header, route):
    parts = _split_source(orig)
    total = len(parts)
    if _state(root).get(rel, {}).get("saved"):
        return f'{header}\nAll {total} parts are already assembled and saved. Call rewrite_done(file="{rel}").'
    done = _parts_done(root, rel, total)
    if done == total:
        return _assemble(root, rel, total)
    k = done + 1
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

    return f"""{header}
{"ROUTE: " + route if route else ""}
Part {k} of {total}: a short section of about {n_lines} lines. Translate it mechanically.

## Part {k} of {total} - original source
{_fence(parts[k - 1], lang)}
{first}{prev}
## Related MongoDB schema (field types)
{chr(10).join(schema) if schema else "(none matched; call rewrite_schema)"}

## Context
- DB helper: {_find_db_helper(root, cfg) or "NOT FOUND"}
- Existing type files in {TYPES_DIR}/: {", ".join(types_files) or "none"}
- Tables already in {SQL_NAME}: {", ".join(_existing_tables(root)) or "none"}
- Types are imported from "{alias}/<file_name>"
{_norm_for_source(root, cfg, orig)}

## Rules for this part
1. Rewrite ONLY this part: MongoDB calls -> MySQL queries with `?` placeholders. Keep everything else, including
   logic, HTTP status codes and response shapes, exactly as in the source.
   Keep field names exactly as in the source (aboutUs stays aboutUs in every query). Wrap column names in backticks.
   Every SELECT result is cast to its row type. Keep the variable name the source already uses (jobs, order ...);
   the raw rows get a temporary name:
     const [jobRows] = await db.query("SELECT * FROM jobs WHERE `client` = ?", [client]);
     const jobs = /** @type {{JobRow[]}} */ (jobRows);
   One row (add LIMIT 1): const order = /** @type {{OrderRow | undefined}} */ (orderRows[0]);
   The typedef lines (/** @typedef {{import("{alias}/<file_name>").JobRow}} JobRow */) belong to part 1 only.
   If this part is not part 1, use the row type names shown in part 1 above and do not repeat the typedef.
   Column names in the SQL must be the property names of the type.
2. The part may start or end in the middle of a function. Keep braces and structure exactly as in the source so
   the parts join into valid code. Never close or open anything the source does not.
3. Lines like /*__KEEP_n__*/ stand for protected markup. Copy each one unchanged, on its own line, in the same
4. Part 1 holds the imports: remove MongoDB imports, add `import db from "@/lib/db"` and the type imports.
   Later parts contain NO imports.
5. Send the COMPLETE rewritten part, no "..." placeholders.
6. If this part uses a table that is not in {SQL_NAME}, FIRST call rewrite_append_sql. If it needs a new type, call
   rewrite_write_types. Do this before step 6, because the next call replaces your context.
7. Then call rewrite_part(file="{rel}", part={k}, content=<rewritten part>).
8. After the last part the file is assembled and saved automatically. Do NOT call rewrite_save. Then call rewrite_done.
9. Every turn ends with a tool call. Do not write an explanation.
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
    parts_all = _split_source(masked)
    total = len(parts_all)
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
    if part > 1 and re.search(r"^\s*import\s.+from\s", content, re.M):
        return "ERROR: only part 1 may contain imports. Remove them from this part."
    want = sorted(KEEP_RX.findall(parts_all[part - 1]))
    if sorted(KEEP_RX.findall(content)) != want:
        return ("ERROR: this part contains protected markup lines like /*__KEEP_1__*/. "
                "Copy them unchanged, exactly where they appear in the source.")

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
    
def _norm_for_source(root, cfg, source):
    rs = [r for r in _rules(cfg) if re.search(rf"\b{re.escape(r['field'])}\b", source)]
    if not rs:
        return ""
    top = sorted({_top_parent(_rules(cfg), r) for r in rs})
    lines = [f"- {r['path']} -> table `{r['table']}`, fk `{r['fk']}` -> `{r['parentTable']}`.`id`" for r in rs]
    lines += [f"- load children with withChildren(db, <parents>, {t}Children) from \"@/lib/{t}Children\" "
              "(no JOIN, no inline spec; if the spec file does not exist yet, create it with normalize_write_lib)"
              for t in top]
    return "\n## Normalized fields used by this file (use child tables, not JSON)\n" + "\n".join(lines) + "\n"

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
                     f"{TYPES_DIR}/<file_name>.js with rewrite_write_types (JSDoc @typedef per row/payload, end with `export {{}};`)."
                     f"""Type file example (JavaScript, JSDoc only, never `export type` or `interface`):
                            /**
                            * @typedef {{Object}} ProductRow
                            * @property {{string}} id
                            * @property {{number}} price
                            * @property {{string | null}} [itemInfo]
                            */
                            export {{}};
                        One typedef per table row (NameRow) and one per input body (NamePayload).""")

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
{_norm_for_source(root, cfg, source)}

## Do these steps in order
1. Remove every MongoDB/mongoose caller (imports, connect calls, models, ObjectId).
2. Add `import db from "@/lib/db"`.
{type_rule}
4. Rewrite each data query as MySQL with parameterised `?` placeholders (never string concatenation).
   Keep the HTTP response shape unchanged (Rows that go into a JSON response or are returned to a component must be wrapped:
   import {{toClient}} from "@/lib/mongoCompat"; NextResponse.json(toClient(<source variable>)). Do not alias id AS _id.).
   Every SELECT result must be cast to its row type from {TYPES_DIR}/<file_name>. Keep the variable name the
   source code already uses (jobs, order, product ...); do not rename it. Shape:
     /** @typedef {{import("{alias}/<file_name>").JobRow}} JobRow */
     const [jobRows] = await db.query("SELECT * FROM jobs WHERE `client` = ?", [client]);
     const jobs = /** @type {{JobRow[]}} */ (jobRows);
   One row (add LIMIT 1):
     const [orderRows] = await db.query("SELECT * FROM orders WHERE `id` = ? LIMIT 1", [id]);
     const order = /** @type {{OrderRow | undefined}} */ (orderRows[0]);
   The raw rows variable gets a temporary name (<name>Rows); everything after uses the source's own name.
   Column names in the SQL must be the property names of the type (read the type file first).
   Lines like /*__KEEP_n__*/ stand for protected markup. Copy each one unchanged, on its own line, in the same
   place. Never expand, edit or delete them, or rewrite_save will reject the file.
5. Call rewrite_save(file="{rel}", content=<the COMPLETE rewritten file>).
6. Call rewrite_append_sql with CREATE TABLE for every table this file uses that is not in the list above.
   Mapping: _id -> `id` CHAR(24) NOT NULL PRIMARY KEY; String -> VARCHAR(255)/TEXT;
   Number -> INT/BIGINT/DECIMAL(18,2); Boolean -> TINYINT(1); Date -> DATETIME;
   ObjectId ref -> CHAR(24); Array/Mixed/nested object -> JSON; enum -> ENUM or VARCHAR;
   timestamps -> created_at/updated_at; ENGINE=InnoDB DEFAULT CHARSET=utf8mb4; snake_case table names.
   Nested data: a small fixed object (name {{english, chinese}}, address) -> JSON column.
   An array of sub-documents that have their own _id, are updated one by one, are filtered or joined,
   or can grow without limit (productVariants, warehouseInventory, order items) -> a CHILD TABLE:
   `id` CHAR(24) PK, `<parent>Id` CHAR(24) NOT NULL (index it), the sub-document fields as columns.
   Use the table names from the "Normalized tables" list below when the entity is listed there.
   When you read a parent that has a child table, load the children (JOIN or a second query with
   WHERE `<parent>Id` = ?) and rebuild the same nested shape the API returned before.
   When you write the parent, write the children too (delete + insert, or update by id).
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
    ce = _cast_errors(content, rel.endswith((".ts", ".tsx")))
    if ce:
        return "ERROR: not saved.\n- " + "\n- ".join(ce) + "\nFix and save again."

    backup = root / BACKUP_DIR / rel
    if not backup.exists() and target.is_file():
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(target.read_bytes())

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

def _ts_to_jsdoc(text):
    """Convert `export type X = {...}` / `export interface X {...}` into JSDoc typedefs. -> (text, ok)"""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"(^|[^:])//[^\n]*", r"\1", text)
    pat = re.compile(r"export\s+(?:type|interface)\s+(\w+)\s*=?\s*\{")
    out, pos = [], 0
    for m in pat.finditer(text):
        if m.start() < pos:
            continue
        depth, j = 1, m.end()
        while j < len(text) and depth:
            depth += (text[j] == "{") - (text[j] == "}")
            j += 1
        if depth:
            return text, False
        pos = j
        props, d, cur = [], 0, ""
        for ch in text[m.end():j - 1]:
            if ch in "{[(<":
                d += 1
            elif ch in "}])>":
                d -= 1
            if ch in ";,\n" and d == 0:
                props.append(cur)
                cur = ""
            else:
                cur += ch
        props.append(cur)
        lines = [f"/**\n * @typedef {{Object}} {m.group(1)}"]
        for p in props:
            if not p.strip():
                continue
            mm = re.match(r"\s*(?:readonly\s+)?(\w+)(\?)?\s*:\s*(.+?)\s*$", p, re.S)
            if not mm:
                return text, False
            typ = re.sub(r"\s+", " ", mm.group(3))
            name = f"[{mm.group(1)}]" if mm.group(2) else mm.group(1)
            lines.append(f" * @property {{{typ}}} {name}")
        out.append("\n".join(lines) + "\n */")
    rest = pat.sub("", text) if not out else text
    if not out or re.search(r"export\s+(?:type|interface)\b", text[pos:]):
        return text, False
    return "\n\n".join(out) + "\n\nexport {};\n", True


def _fix_types_style(content, lang):
    """-> (content, error). JS projects get JSDoc, TS projects get interfaces."""
    ts_style = re.search(r"^\s*export\s+(?:type|interface)\b", content, re.M)
    jsdoc = re.search(r"@typedef|@property", content)
    if lang == "js":
        if ts_style:
            new, ok = _ts_to_jsdoc(content)
            if not ok:
                return content, ("ERROR: this is a JavaScript project. Write JSDoc, not TypeScript: "
                                 "/** @typedef {Object} ProductRow  then one `@property {string} id` line per "
                                 "column */ and end the file with `export {};`")
            content = new
        if "@typedef" not in content:
            return content, "ERROR: a JS type file needs `@typedef {Object} Name` and `@property` lines"
        if not re.search(r"^\s*export\s*\{\s*\}\s*;?\s*$", content, re.M):
            content = content.rstrip() + "\n\nexport {};\n"
    elif jsdoc:
        return content, "ERROR: this is a TypeScript project. Use `export interface Name { field: type; }`"
    return content, None

def rewrite_write_types(name, content, overwrite=False):
    """Create mysql_types/<name>.ts (or .js) with exported mysql_types/interfaces."""
    root, cfg = _load()
    if not root:
        return NOT_INIT
    name = re.sub(r"\.(ts|js)$", "", (name or "").strip())
    content, err = _fix_types_style(content, cfg["language"])
    if err:
        return err
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        return "ERROR: name must be letters, digits, _ or - only (no path, no extension)"
    if "export" not in (content or ""):
        return "ERROR: content must export at least one row type (JSDoc @typedef in JS projects)"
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
                                           a.get("types_alias", "@/mysql_types"), a.get("include_all", False)),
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
    i.add_argument("--types-alias", default="@/mysql_types")
    i.add_argument("--include-all", action="store_true", help="list files even without MongoDB usage")
    sub.add_parser("status")
    sub.add_parser("next")
    i.add_argument("--normalize", nargs="*", default=[], help="parent.field=child_table[:foreignKey]")
    n = sub.add_parser("normalize", help="add or replace rules without re-running init")
    n.add_argument("--root", required=True)
    n.add_argument("rules", nargs="+")
    b = sub.add_parser("normalize-build")
    b.add_argument("--root", required=True)
    f = sub.add_parser("fix-types")
    f.add_argument("--root", required=True)
    a = ap.parse_args()
    if a.cmd == "init":
        os.environ["REWRITE_ROOT"] = str(Path(a.root).resolve())
        print(rewrite_init(a.language, a.root, a.api, a.schema, a.types_alias, a.include_all, a.normalize))
    elif a.cmd == "status":
        print(rewrite_status())
    elif a.cmd in ("normalize", "normalize-build"):
        os.environ["REWRITE_ROOT"] = str(Path(a.root).resolve())
        print(_set_normalize(Path(a.root).resolve(), a.rules) if a.cmd == "normalize" else normalize_build())
    elif a.cmd == "fix-types":
        root = Path(a.root).resolve()
        cfg = json.loads((root / CONFIG_NAME).read_text(encoding="utf-8"))
        n = 0
        for p in sorted((root / _types_dir(cfg)).glob("*.js")):
            txt = p.read_text(encoding="utf-8")
            new, err = _fix_types_style(txt, "js")
            if err:
                print(f"{p.name}: {err}")
            elif new != txt:
                p.write_text(new, encoding="utf-8", newline="\n")
                n += 1
        print(f"fixed {n} file(s)")
    else:
        print(rewrite_next())


if __name__ == "__main__":
    main()
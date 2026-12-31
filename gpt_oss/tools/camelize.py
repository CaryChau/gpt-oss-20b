#!/usr/bin/env python3
"""
camelize.py - rename snake_case columns to camelCase in mysql.sql and in SQL strings of the source.

  python camelize.py D:\\proj                  report only
  python camelize.py D:\\proj --apply          rewrite mysql.sql + SQL strings, write migration_camel.sql
  python camelize.py D:\\proj --apply --props  also rename row.property_name accesses (review the diff!)
Commit to git first. Originals are not backed up by this script.
"""
import argparse
import re
from pathlib import Path

EXT = {".js", ".jsx", ".ts", ".tsx", ".mjs"}
SQL_WORDS = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|FROM|WHERE|ORDER\s+BY|GROUP\s+BY|SET|JOIN|VALUES)\b", re.I)
STRING_RX = re.compile(r"`(?:\\.|[^`\\])*`|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'", re.S)
TABLE_RX = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?\s*\((.*?)\n\)", re.I | re.S)
SKIP_LINE = re.compile(r"^\s*(PRIMARY|KEY|UNIQUE|INDEX|CONSTRAINT|FOREIGN|FULLTEXT)\b", re.I)


def camel(s):
    parts = s.split("_")
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def build_map(sql):
    tables, cols = set(), {}                       # cols: snake -> {table,...}
    for m in TABLE_RX.finditer(sql):
        tables.add(m.group(1))
        for line in m.group(2).splitlines():
            if SKIP_LINE.match(line):
                continue
            mm = re.match(r"\s*`?(\w+)`?\s+[A-Za-z]", line)
            if mm and "_" in mm.group(1).strip("_") and not mm.group(1).startswith("_"):
                cols.setdefault(mm.group(1), set()).add(m.group(1))
    # never touch a name that is also a table name
    return {c: camel(c) for c in cols if c not in tables}, cols, tables


def rename_in_sql_text(text, rx, mp):
    """Replace names in a SQL fragment, skipping ${...} expressions and JSON paths ($.name)."""
    pieces = re.split(r"(\$\{[^}]*\})", text)
    out = []
    for p in pieces:
        if p.startswith("${"):
            out.append(p)
        else:
            out.append(rx.sub(lambda m: mp[m.group(1)], p))
    return "".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--props", action="store_true")
    a = ap.parse_args()
    root = Path(a.root)
    sql_file = root / "mysql.sql"
    sql = sql_file.read_text(encoding="utf-8")
    mp, cols, tables = build_map(sql)
    if not mp:
        raise SystemExit("no snake_case columns found")
    names = sorted(mp, key=len, reverse=True)
    rx = re.compile(r"(?<![\w$])(?<!\$\.)(" + "|".join(map(re.escape, names)) + r")(?!\w)")
    print(f"{len(mp)} columns to rename:")
    for c in sorted(mp):
        print(f"  {c} -> {mp[c]}   ({', '.join(sorted(cols[c]))})")

    # collisions: two snake names mapping to the same camel name, or camel already used as a column
    existing = set(re.findall(r"^\s*`?([a-z]+[A-Z]\w*)`?\s+[A-Za-z]", sql, re.M))
    for c, n in mp.items():
        if n in existing or list(mp.values()).count(n) > 1:
            print(f"WARNING: {c} -> {n} collides with another column")

    # migration
    mig = []
    for m in TABLE_RX.finditer(sql):
        ren = [c for c in cols if m.group(1) in cols[c] and c in mp]
        if ren:
            mig.append(f"ALTER TABLE `{m.group(1)}`\n  " + ",\n  ".join(
                f"RENAME COLUMN `{c}` TO `{mp[c]}`" for c in ren) + ";")
    print(f"\n{len(mig)} tables need ALTER (MySQL 8 RENAME COLUMN)")

    # source files
    changed, props = [], []
    new_files = {}
    for p in sorted((root / "src").rglob("*")):
        if p.suffix not in EXT or "node_modules" in p.parts:
            continue
        code = p.read_text(encoding="utf-8", errors="replace")

        def fix(m):
            s = m.group(0)
            return rename_in_sql_text(s, rx, mp) if SQL_WORDS.search(s) else s
        new = STRING_RX.sub(fix, code)
        if a.props:
            new = re.sub(r"(?<=\w)\.(" + "|".join(map(re.escape, names)) + r")(?!\w)",
                         lambda m: "." + mp[m.group(1)], new)
        else:
            if re.search(r"(?<=\w)\.(" + "|".join(map(re.escape, names)) + r")(?!\w)", new):
                props.append(p.relative_to(root).as_posix())
        if new != code:
            changed.append(p.relative_to(root).as_posix())
            new_files[p] = new
    print(f"{len(changed)} source files change (SQL strings{' + properties' if a.props else ''})")
    if props:
        print(f"{len(props)} files access row properties with snake_case (use --props or fix by hand):")
        for x in props:
            print("  " + x)

    if not a.apply:
        print("\nreport only. Add --apply to write the files.")
        return
    sql_file.write_text(rename_in_sql_text(sql, rx, mp), encoding="utf-8", newline="\n")
    (root / "migration_camel.sql").write_text("\n\n".join(mig) + "\n", encoding="utf-8")
    for p, new in new_files.items():
        p.write_text(new, encoding="utf-8", newline="\n")
    print("done: mysql.sql updated, migration_camel.sql written")


main()
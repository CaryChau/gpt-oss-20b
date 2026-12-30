#!/usr/bin/env python3
"""
build_checklist.py - scan <root>/src/app/api and write rewrite_checklist.md

  python build_checklist.py --root D:\\proj --language ts
  python build_checklist.py --root D:\\proj --language ts --write-config --schema src/models
  python build_checklist.py --root D:\\proj --language ts --include-all --dry-run

Re-running keeps ticked items. Entries whose file no longer exists are dropped.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

CONFIG_NAME, CHECKLIST_NAME = ".rewrite_config.json", "rewrite_checklist.md"
SQL_NAME, TYPES_DIR = "mysql.sql", "types"
CODE_EXT = {"ts": (".ts", ".tsx"), "js": (".js", ".jsx", ".mjs")}
SKIP_DIRS = {"node_modules", ".git", ".next", "dist", "build", ".rewrite_backup"}

MONGO_RX = re.compile(
    r"mongoose|mongodb|MongoClient|clientPromise|dbConnect|connectDB|connectToDatabase"
    r"|ObjectId|new\s+Schema\b|@/models/", re.I)
METHOD_NAMES = "GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS"
METHOD_DECL_RX = re.compile(rf"export\s+(?:async\s+)?(?:function|const)\s+({METHOD_NAMES})\b")
METHOD_LIST_RX = re.compile(r"export\s*\{([^}]*)\}")
CHECK_RX = re.compile(r"^- \[( |x)\] (.+?)(?:\s+\|\s+.*)?$")

CONFIG_TEMPLATE = {
    "language": "js",
    "api_dir": "src/app/api",
    "schema_dir": "models",
    "types_alias": "mysql_types",
}


def methods_of(code: str) -> str:
    found = set(METHOD_DECL_RX.findall(code))
    for block in METHOD_LIST_RX.findall(code):
        for name in re.split(r"[,\s]+", block):
            name = name.split(" as ")[-1].strip()
            if re.fullmatch(METHOD_NAMES, name):
                found.add(name)
    order = METHOD_NAMES.split("|")
    return ",".join(sorted(found, key=order.index)) or "-"


def route_base(api_dir: str) -> str:
    """src/app/api -> /api ; app/api/v1 -> /api/v1"""
    parts = [p for p in re.split(r"[\\/]+", api_dir) if p]
    if "app" in parts:
        parts = parts[parts.index("app") + 1:]
    return "/" + "/".join(parts)


def route_url(base: str, sub_parts: list) -> str:
    keep = [p for p in sub_parts
            if not (p.startswith("(") and p.endswith(")")) and not p.startswith("@")]
    return base + ("/" + "/".join(keep) if keep else "")


def read_old(root: Path) -> dict:
    f = root / CHECKLIST_NAME
    if not f.is_file():
        return {}
    out = {}
    for line in f.read_text(encoding="utf-8").splitlines():
        m = CHECK_RX.match(line)
        if m:
            out[m.group(2)] = m.group(1) == "x"
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="project root")
    ap.add_argument("--language", required=True, choices=["ts", "js"])
    ap.add_argument("--api", default="src/app/api", help="api folder relative to root")
    ap.add_argument("--schema", default="src/models", help="MongoDB schema folder (for --write-config)")
    ap.add_argument("--types-alias", default="@/mysql_types")
    ap.add_argument("--include-all", action="store_true",
                    help="list route files even if they show no MongoDB usage")
    ap.add_argument("--all-files", action="store_true",
                    help="also list non-route files (helpers) inside the api folder")
    ap.add_argument("--write-config", action="store_true",
                    help=f"create {CONFIG_NAME} if it does not exist")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    root = Path(a.root).expanduser().resolve()
    api = (root / a.api).resolve()
    if not root.is_dir():
        sys.exit(f"ERROR: root is not a directory: {root}")
    if not api.is_dir() or (api != root and root not in api.parents):
        sys.exit(f"ERROR: api folder not found inside root: {api}")

    base = route_base(a.api)
    old = read_old(root)
    exts = CODE_EXT[a.language]
    rows, skipped = [], 0

    for dp, dn, fn in os.walk(api):
        dn[:] = sorted(d for d in dn if d not in SKIP_DIRS)
        for f in sorted(fn):
            p = Path(dp) / f
            if not f.endswith(exts) or f.endswith(".d.ts") or ".test." in f or ".spec." in f:
                continue
            is_route = p.stem == "route"
            if not is_route and not a.all_files:
                continue
            rel = p.relative_to(root).as_posix()
            code = p.read_text(encoding="utf-8", errors="replace")
            has_mongo = bool(MONGO_RX.search(code))
            if not (has_mongo or a.include_all or rel in old):
                skipped += 1
                continue
            sub = list(p.parent.relative_to(api).parts)
            url = route_url(base, sub) if is_route else "-"
            rows.append((url, rel, methods_of(code) if is_route else "-", has_mongo))

    rows.sort(key=lambda r: (r[0], r[1]))
    lines = [f"- [{'x' if old.get(rel) else ' '}] {rel} | {url} | {m} | {'mongo' if mg else 'no-mongo'}"
             for url, rel, m, mg in rows]
    text = ("# MongoDB -> MySQL rewrite checklist\n\n"
            "Format: path | route | methods | mongo flag\n"
            "Managed by build_checklist.py / rewrite_loop_tool.py. Do not edit by hand.\n\n"
            + "\n".join(lines) + "\n")

    if a.dry_run:
        print(text)
    else:
        (root / CHECKLIST_NAME).write_text(text, encoding="utf-8")
        (root / TYPES_DIR).mkdir(exist_ok=True)
        if not (root / SQL_NAME).exists():
            (root / SQL_NAME).write_text("-- MySQL schema generated from the MongoDB rewrite\n",
                                         encoding="utf-8")
        cfg_file = root / CONFIG_NAME
        if a.write_config and not cfg_file.exists():
            cfg = dict(CONFIG_TEMPLATE, language=a.language, api_dir=a.api.replace("\\", "/"),
                       schema_dir=a.schema.replace("\\", "/"), types_alias=a.types_alias)
            cfg_file.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            print(f"created {cfg_file}")
        elif not cfg_file.exists():
            print(f"NOTE: {CONFIG_NAME} not found. Re-run with --write-config or copy the template.")

    done = sum(1 for l in lines if l.startswith("- [x]"))
    print(f"{len(rows)} files listed ({done} already done), {skipped} skipped (no MongoDB usage)"
          f"\nroute base: {base}")
    if not a.dry_run:
        print(f"wrote {root / CHECKLIST_NAME}")


if __name__ == "__main__":
    main()
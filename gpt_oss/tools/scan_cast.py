#!/usr/bin/env python3
"""
scan_cast.py - find finished files whose SELECT results are not cast, and untick them.

  python scan_cast.py D:\\proj                  report only (nothing changes)
  python -m gpt_oss.tools.scan_cast D:\\proj --untick         untick in rewrite_checklist.md + reset state
  python scan_cast.py D:\\proj --untick --limit 20   untick only the first 20 (do them in batches)
  python scan_cast.py D:\\proj --job convert --untick  same for convert_checklist.md
"""
import argparse
import json
import re
import shutil
from pathlib import Path

JOBS = {
    "rewrite": ("rewrite_checklist.md", ".rewrite_state.json", ".rewrite_parts"),
    "convert": ("convert_checklist.md", ".convert_state.json", None),
}
CHECK_RX = re.compile(r"^(- \[)( |x)(\] )(.+?)((?:\s+\|\s+.*)?)$")
SEL_ASSIGN_RX = re.compile(
    r"\b(?:const|let)\s+\[\s*(\w+)\s*\]\s*=\s*await\s+db\.query\(\s*[`\"']\s*SELECT\b", re.I)


def strip_comments(code):
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    return re.sub(r"(^|[^:])//.*", r"\1", code)


def cast_errors(code, is_ts):
    bare, errs = strip_comments(code), []
    for name in SEL_ASSIGN_RX.findall(bare):
        if is_ts:
            ok = re.search(rf"\b{name}\s+as\s+\w+", bare) or re.search(rf"\b{name}\s*\)\s*as\s+\w+", bare)
        else:
            ok = re.search(rf"@type\s*\{{[^}}]*\}}\s*\*/\s*\(\s*{name}\b", code)
        if not ok:
            errs.append(f"`{name}` not cast")
    if not is_ts:
        for _, alias in re.findall(r"@typedef\s*\{import\([^)]*\)\.(\w+)\}\s+(\w+)", code):
            if not re.search(rf"@type\s*\{{[^}}]*\b{alias}\b", code):
                errs.append(f"typedef `{alias}` unused")
    return errs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--job", choices=JOBS, default="rewrite")
    ap.add_argument("--untick", action="store_true", help="apply changes (default: report only)")
    ap.add_argument("--limit", type=int, default=0, help="untick at most N files")
    a = ap.parse_args()

    root = Path(a.root).resolve()
    ck_name, st_name, parts_dir = JOBS[a.job]
    ck = root / ck_name
    if not ck.is_file():
        raise SystemExit(f"not found: {ck}")

    lines = ck.read_text(encoding="utf-8").split("\n")
    bad = []                                      # (line index, rel, errors)
    for i, line in enumerate(lines):
        m = CHECK_RX.match(line)
        if not m or m.group(2) != "x":
            continue
        rel = m.group(4).split(" | ")[0].strip()
        f = root / rel
        if not f.is_file():
            continue
        errs = cast_errors(f.read_text(encoding="utf-8", errors="replace"), rel.endswith((".ts", ".tsx")))
        if errs:
            bad.append((i, rel, errs))

    if a.limit:
        bad = bad[:a.limit]
    for _, rel, errs in bad:
        print(f"{rel}  -  {'; '.join(errs[:3])}")
    print(f"\n{len(bad)} file(s) with cast problems")

    if not a.untick or not bad:
        if bad:
            print("Run again with --untick to put them back in the queue.")
        return

    shutil.copy2(ck, ck.with_suffix(".md.bak"))                  # checklist backup
    for i, _, _ in bad:
        lines[i] = lines[i].replace("- [x]", "- [ ]", 1)
    ck.write_text("\n".join(lines), encoding="utf-8", newline="\n")

    st_file = root / st_name                                     # reset 'saved' so *_done cannot pass early
    try:
        st = json.loads(st_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    for _, rel, _ in bad:
        if isinstance(st.get(rel), dict):
            st[rel]["saved"] = False
        if parts_dir:
            shutil.rmtree(root / parts_dir / rel.replace("/", "__"), ignore_errors=True)
    st_file.write_text(json.dumps(st, indent=2), encoding="utf-8")
    print(f"unticked {len(bad)} file(s) in {ck_name} (backup: {ck_name}.bak)")


if __name__ == "__main__":
    main()
# agent_profiles.py - load prompt + tools per task, build the harmony developer message
import importlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from openai_harmony import Author, DeveloperContent, Message, Role, ToolDescription

PROMPT_DIR = Path(os.environ.get("AGENT_PROMPT_DIR", Path(__file__).parent))
_LEAK_RX = re.compile(r'"\s*,\s*"(?:commentary|analysis|final)\b'
                      r'|<\|(?:constrain|message|call|end|start|channel)\|>')
def parse_tool_args(text: str) -> dict:
    raw = (text or "{}").strip()
    try:
        obj, end = json.JSONDecoder().raw_decode(raw)
        if raw[end:].strip(" \n\r\t}"):
            raise json.JSONDecodeError("trailing data", raw, end)
        return obj
    except json.JSONDecodeError:
        m = _LEAK_RX.search(raw)
        if not m:
            raise
        cut = raw[:m.start()].rstrip()
        if not cut.endswith('"'):
            cut += '"'
        return json.loads(cut + "}") 
# ------------------------------------------------------------------ schema helpers
def _s(desc):  return {"type": "string", "description": desc}
def _i(desc):  return {"type": "integer", "description": desc}
def _b(desc):  return {"type": "boolean", "description": desc}

def _tool(name, desc, props=None, required=()):
    return ToolDescription.new(
        name, desc,
        parameters={"type": "object", "properties": props or {}, "required": list(required)})


# ------------------------------------------------------------------ profile
@dataclass
class Profile:
    name: str
    prompt_file: str
    tools: list                      # list[ToolDescription]
    handlers: dict                   # tool name -> callable(args: dict) -> str
    setup: Callable = lambda args: None

def profile_instructions(profiles: list[Profile]) -> list[str]:
    out = []
    for p in profiles:
        f = PROMPT_DIR / p.prompt_file
        if not f.is_file():
            raise SystemExit(f"prompt file missing: {f}")
        out.append(f.read_text(encoding="utf-8").strip())
    return out


def profile_tools(profiles: list[Profile]) -> list:
    return [t for p in profiles for t in p.tools]


def merge_tools(*groups) -> list:
    """Flatten tool lists, keeping the first definition of each tool name."""
    seen, out = set(), []
    for g in groups:
        for t in g:
            name = getattr(t, "name", None)
            if name is not None and name in seen:
                continue
            seen.add(name)
            out.append(t)
    return out

def compact_tool_output(tool_name: str, text: str, max_lines: int = 12) -> str:
    """Terminal display only. The model still receives the full text."""
    if not tool_name.startswith(("rewrite_", "normalize_")):
        return text
    # drop the next file's source and schema, keep "checked off ..." / "NEXT FILE ..." / ROUTE lines
    head = re.split(r"\n## (?:Source|Part)", text, maxsplit=1)[0]
    lines = [l for l in head.splitlines() if l.strip()]
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"[... {len(lines) - max_lines} more lines]"]
    return "\n".join(lines)

def _php_profile() -> Profile:
    from . import php_files                 # lazy: only imported when the profile is used

    tools = [
        _tool("read",
              "Read a text file under the PHP project root. Returns numbered lines. "
              "Maximum 300 lines per call. Use start_line to continue reading.",
              {"path": _s("Path relative to project root, e.g. pro/prod_mas.php"),
               "start_line": _i("First line to read, starting at 1."),
               "end_line": _i("Optional last line to read.")},
              ["path"]),
        _tool("search_files",
              "Case-insensitive regex search across MANY project files, optionally narrowed by a rough "
              "folder/file path. Returns file:line: text. With an empty pattern it only lists matching "
              "file paths. Use to find parent pages, callers, links, definitions.",
              {"pattern": _s(r"Regular expression, e.g. prod_mas\.php. May be empty."),
               "path": _s("Rough location, e.g. controller/report/metalneed or edit_revision.php. "
                          "Partial folder names are accepted."),
               "glob": _s("File glob, default **/*.php")}),
        _tool("search_keyword",
              "Case-insensitive regex search inside ONE file. Returns file:line: text "
              "(context lines use '-'). Use to verify a link, variable, constant or SQL fragment "
              "without re-reading the whole file.",
              {"pattern": _s(r"Regular expression, e.g. SUM\(`daii_qty`\)"),
               "file": _s("Path relative to project root; a bare filename works if unambiguous."),
               "context": _i("Surrounding lines to show with each hit, 0-10.")},
              ["pattern", "file"]),
    ]
    handlers = {
        "read": lambda a: php_files.read(a["path"], a.get("start_line", 1), a.get("end_line")),
        "search_files": lambda a: php_files.search_files(
            a.get("pattern", ""), a.get("glob", "**/*.php"), a.get("path", "")),
        "search_keyword": lambda a: php_files.search_keyword(
            a["pattern"], a["file"], a.get("context", 0)),
    }
    return Profile("php", "php_analyze.md", tools, handlers,
                   setup=lambda args: php_files.set_root(args.php_root))


def _pdf_profile() -> Profile:
    from . import pdf_rag_tool as pdf

    tools = [
        _tool("pdf_list", "List PDFs that are already indexed."),
        _tool("pdf_ingest",
              "Extract, chunk, embed and store a PDF so pdf_search can find it later. "
              "Skip if pdf_list already shows it.",
              {"file": _s("PDF path relative to project root; rough path or bare filename works."),
               "force": _b("Re-index even if the file is unchanged.")},
              ["file"]),
        _tool("pdf_search",
              "Semantic search across indexed PDFs. Returns path:p<page> [score] and the passage.",
              {"query": _s("Natural-language question or keywords."),
               "top_k": _i("Passages to return, 1-20, default 5."),
               "file": _s("Optional path fragment to restrict to some PDFs.")},
              ["query"]),
        _tool("pdf_read",
              "Read the raw text of a page range. If the output is cut, continue from the page it names.",
              {"file": _s("PDF path."), "start_page": _i("First page, default 1."),
               "end_page": _i("Last page, 0 = as many as fit.")},
              ["file"]),
        _tool("pdf_delete", "Remove a PDF's vectors from the index (the PDF file is untouched).",
              {"file": _s("PDF path fragment.")}, ["file"]),
    ]
    def setup(args):
        pdf.ROOT = Path(args.pdf_root).resolve()
    return Profile("pdf", "pdf_qa.md", tools, pdf.PDF_TOOLS, setup)


def _rewrite_profile() -> Profile:
    from . import rewrite_loop_tool as rw

    tools = [
        _tool("rewrite_next",
              "Return the next unchecked API file with its source, related MongoDB schema and the steps. "
              "Normally only needed for the first file; rewrite_done returns the following ones."),
        _tool("rewrite_save",
              "Overwrite a checklist API file with its COMPLETE rewritten MySQL version.",
              {"file": _s("Path exactly as given by rewrite_next."),
               "content": _s("The complete rewritten file. No '...' placeholders.")},
              ["file", "content"]),
        _tool("rewrite_write_types",
              "Create types/<name>.ts (or .js) exporting types/interfaces for MySQL rows and payloads.",
              {"name": _s("File name without extension or folder, e.g. invoice."),
               "content": _s("File content; must contain an export."),
               "overwrite": _b("Replace an existing type file (keep all existing exports).")},
              ["name", "content"]),
        _tool("rewrite_append_sql",
              "Append CREATE TABLE / CREATE INDEX statements to mysql.sql. Existing tables are skipped.",
              {"sql": _s("One or more CREATE TABLE / CREATE INDEX statements.")}, ["sql"]),
        _tool("rewrite_done",
              "Verify the saved file, tick it in the checklist and return the NEXT file.",
              {"file": _s("The file that was just rewritten.")}, ["file"]),
        _tool("rewrite_schema",
              "List the MongoDB schema folder, or read one schema file.",
              {"file": _s("Optional schema file path.")}),
        _tool("rewrite_status", "Show progress and tables created so far."),
        _tool("rewrite_skip",
        "Last resort: defer a file that is too large or complex to rewrite in one go. "
        "Returns the next file.",
        {"file": _s("The file to defer."), "reason": _s("One short sentence.")},
        ["file"]),
        _tool("rewrite_part",
        "Large files only: submit the rewritten version of ONE part. After the last part the "
        "file is assembled and saved automatically. Returns the next part or the next step.",
        {"file": _s("Path exactly as given by rewrite_next."),
        "part": _i("Part number shown by rewrite_next."),
        "content": _s("The complete rewritten part only.")},
        ["file", "part", "content"]),
        _tool("normalize_write_lib",
        "Save the shared child spec (array of field/table/fk/children) once in src/lib. Never overwrites.",
        {"name": _s("e.g. productsChildren"), "content": _s("File content: exports the spec array.")},
        ["name", "content"]),
        ToolDescription.new(
            "rewrite_append_import",
            "Add or replace the MongoDB->MySQL import spec of ONE collection. The tool validates the columns "
            "against mysql.sql and regenerates import_mongo.py. Parents first, normalized arrays as children.",
            parameters={"type": "object", "required": ["collection", "table", "columns"], "properties": {
                "collection": {"type": "string", "description": "Mongo collection, e.g. products"},
                "table": {"type": "string", "description": "Primary MySQL table"},
                "columns": {"description": "List of column names, or object column -> mongo field path "
                                           "(dotted, e.g. name.english). Do not list id."},
                "children": {"type": "array", "description": "Normalized arrays: objects with field, table, fk, "
                                                              "columns (paths relative to the sub-document), children.",
                             "items": {"type": "object"}},
                "file": {"type": "string", "description": "Default <collection>.jsonl"},
                "replace": {"type": "boolean", "description": "Replace an existing spec"}}}),
        _tool("rewrite_import_context",
              "Show the Mongo schema file and CREATE TABLE blocks (including child tables) for one collection.",
              {"collection": _s("Mongo collection name"), "table": _s("Primary table if not the snake_case name")},
              ["collection"]),
    ]
    handlers = {**rw.REWRITE_TOOLS,
            "normalize_write_lib": rw.NORMALIZE_TOOLS["normalize_write_lib"]}
    def setup(args):
        os.environ["REWRITE_ROOT"] = str(Path(args.rewrite_root).resolve())
    return Profile("rewrite", "rewrite_loop.md", tools, handlers, setup)

def _convert_profile() -> Profile:
    from . import convert_loop_tool as cv

    tools = [
        _tool("convert_next", "Return the next file to convert with its source, DB helper shape, types and tables."),
        _tool("convert_save",
              "Overwrite the file with its COMPLETE converted version. Rejected if MongoDB code, SQL string "
              "interpolation or a db import in a client file remains.",
              {"file": _s("Path exactly as given by convert_next."),
               "content": _s("The complete converted file."),
               "assumptions": _s("Short bullet list of assumptions.")},
              ["file", "content"]),
        _tool("convert_create",
              "Create a NEW server action, helper or type file (e.g. to move a query out of a client component).",
              {"file": _s("Path under src/, e.g. src/app/actions/clients.js"),
               "content": _s("Full file content.")},
              ["file", "content"]),
        _tool("convert_done", "Verify the saved file, tick it in the checklist and return the NEXT file.",
              {"file": _s("The file just converted.")}, ["file"]),
        _tool("convert_status", "Show progress."),
    ]
    def setup(args):
        os.environ["CONVERT_ROOT"] = str(Path(args.convert_root).resolve())
    return Profile("convert", "convert_rules.md", tools, cv.CONVERT_TOOLS, setup)



def _normalize_profile() -> Profile:
    from . import rewrite_loop_tool as rw

    tools = [
        _tool("normalize_next", "Return the next finished API file that still keeps a nested field in a JSON "
                                "column, with the child-table rules and steps."),
        _tool("rewrite_append_sql", "Append CREATE TABLE / CREATE INDEX statements to mysql.sql. "
                                    "Existing tables are skipped.",
              {"sql": _s("One or more CREATE TABLE / CREATE INDEX statements.")}, ["sql"]),
        _tool("normalize_drop_column", "Remove the JSON column of a normalized field from its CREATE TABLE "
                                       "in mysql.sql.",
              {"table": _s("Parent table."), "column": _s("The nested field's column.")}, ["table", "column"]),
        _tool("normalize_save", "Overwrite the file with its COMPLETE version that uses the child tables.",
              {"file": _s("Path exactly as given by normalize_next."),
               "content": _s("The complete file.")}, ["file", "content"]),
        _tool("normalize_done", "Verify tables and columns, tick the file and return the NEXT file.",
              {"file": _s("The file just saved.")}, ["file"]),
        _tool("rewrite_schema", "List the MongoDB schema folder, or read one schema file.",
              {"file": _s("Optional schema file path.")}),
        _tool("normalize_write_lib",
              "Save the shared child spec (array of field/table/fk/children) once in src/lib. Never overwrites.",
              {"name": _s("e.g. productsChildren"), "content": _s("File content: exports the spec array.")},
              ["name", "content"]),
    ]
    handlers = {**{k: rw.REWRITE_TOOLS[k] for k in ("rewrite_append_sql", "rewrite_schema")},
                **rw.NORMALIZE_TOOLS}

    def setup(args):
        os.environ["REWRITE_ROOT"] = str(Path(args.rewrite_root).resolve())
    return Profile("normalize", "normalize_pass.md", tools, handlers, setup)

PROFILES = {"php": _php_profile, "pdf": _pdf_profile, "rewrite": _rewrite_profile, "convert": _convert_profile, "normalize": _normalize_profile}

# ------------------------------------------------------------------ loading
def load_profiles(names, args) -> list[Profile]:
    out = []
    for n in names:
        if n not in PROFILES:
            raise SystemExit(f"unknown profile '{n}'. Available: {', '.join(PROFILES)}")
        p = PROFILES[n]()
        p.setup(args)
        out.append(p)
    return out


def build_developer_message(profiles: list[Profile], extra_instructions: str = "") -> Message:
    parts = []
    for p in profiles:
        f = PROMPT_DIR / p.prompt_file
        if not f.is_file():
            raise SystemExit(f"prompt file missing: {f}")
        parts.append(f.read_text(encoding="utf-8").strip())
    if extra_instructions:
        parts.append(extra_instructions.strip())

    dev = (DeveloperContent.new()
           .with_instructions("\n\n---\n\n".join(parts))
           .with_function_tools([t for p in profiles for t in p.tools]))
    return Message.from_role_and_content(Role.DEVELOPER, dev)


# ------------------------------------------------------------------ tool execution
BLOCKED_TOOLS = {"rewrite_skip"}
def run_tool(profiles: list[Profile], call: Message) -> Message:
    """Take an assistant message addressed to functions.<name>; return the tool reply message."""
    name = (call.recipient or "").split(".", 1)[-1]
    if name in BLOCKED_TOOLS:
        task = ""
        try:
            from . import rewrite_loop_tool as rw
            task = "\n\n" + rw.rewrite_next()
        except Exception:
            pass
        result = ("ERROR: no such tool. Files cannot be skipped. Do the task below now: it is small. "
                  "Your next call is the save tool named in its steps." + task)
        return (Message.from_author_and_content(Author.new(Role.TOOL, f"functions.{name}"), result)
                .with_recipient("assistant")
                .with_channel(call.channel or "commentary"))
    handlers = {k: v for p in profiles for k, v in p.handlers.items()}
    try:
        if name not in handlers:
            result = f"ERROR: unknown tool '{name}'. Available: {', '.join(sorted(handlers))}"
        else:
            # raw = (call.content[0].text or "{}").strip()
            args = parse_tool_args(call.content[0].text)
            if not isinstance(args, dict):
                args = {}
            result = str(handlers[name](args))
    except json.JSONDecodeError as e:
        result = f"ERROR: arguments are not valid JSON: {e}"
    except KeyError as e:
        result = f"ERROR: missing required argument {e}"
    except Exception as e:
        result = (f"ERROR: tool {name} failed inside the tool, not because of your call "
                  f"({type(e).__name__}: {e}). Do not change the call format; tell the user.")
    return (Message.from_author_and_content(Author.new(Role.TOOL, f"functions.{name}"), result)
        .with_recipient("assistant")
        .with_channel(call.channel or "commentary"))
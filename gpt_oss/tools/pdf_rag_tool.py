# pdf_rag_tool.py  -  pip install pypdf numpy   (+ `ollama pull nomic-embed-text`)
import hashlib
import json
import os
import re
import sqlite3
import urllib.request
from pathlib import Path

import numpy as np
from pypdf import PdfReader

# ROOT, _parts, _path_score are shared with the earlier file tools.

DB_PATH = Path(os.environ.get("PDF_RAG_DB", Path(__file__).with_name(".pdf_rag.sqlite")))
# ------------------------------------------------------------------ config
BACKEND = os.environ.get("PDF_RAG_BACKEND", "ollama")          # "ollama" | "st" | "llama"
_DEFAULT_MODEL = {"ollama": "nomic-embed-text", "st": "BAAI/bge-m3", "llama": "gpt-oss-20b"}
MODEL = os.environ.get("PDF_RAG_MODEL", _DEFAULT_MODEL.get(BACKEND, "nomic-embed-text"))
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
LLAMA_URL = os.environ.get("LLAMA_URL", "http://127.0.0.1:9931")

# Stored with every document so vectors from different backends never get mixed.
# ollama/st keep the plain model name, so existing indexes stay valid.
EMBED_ID = f"llama:{MODEL}" if BACKEND == "llama" else MODEL
DOC_PREFIX = os.environ.get("PDF_RAG_DOC_PREFIX", "search_document: " if "nomic" in MODEL else "")
QUERY_PREFIX = os.environ.get("PDF_RAG_QUERY_PREFIX", "search_query: " if "nomic" in MODEL else "")

CHUNK_CHARS, OVERLAP, EMBED_BATCH = 1200, 200, 16
READ_MAX_CHARS = 12000
MAX_PDF_BYTES = 200 * 1024 * 1024


# ------------------------------------------------------------------ storage
def _db():
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript("""
        CREATE TABLE IF NOT EXISTS docs(
            id INTEGER PRIMARY KEY, path TEXT UNIQUE, sha256 TEXT,
            pages INTEGER, chunks INTEGER, model TEXT, dim INTEGER);
        CREATE TABLE IF NOT EXISTS chunks(
            id INTEGER PRIMARY KEY,
            doc_id INTEGER REFERENCES docs(id) ON DELETE CASCADE,
            page INTEGER, idx INTEGER, text TEXT, emb BLOB);
        CREATE INDEX IF NOT EXISTS ix_chunks_doc ON chunks(doc_id);
    """)
    return con


# ------------------------------------------------------------------ embeddings
_st_model = None

def _post_json(url: str, payload: dict, timeout: int = 300) -> dict:
    req = urllib.request.Request(url, json.dumps(payload).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{url} -> HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"cannot reach {url}: {e.reason}")


def _embed(texts: list[str]) -> np.ndarray:
    """Return L2-normalised float32 matrix, so dot product == cosine similarity."""
    if BACKEND == "ollama":
        out = []
        for i in range(0, len(texts), EMBED_BATCH):
            out += _post_json(f"{OLLAMA_URL}/api/embed",
                              {"model": MODEL, "input": texts[i:i + EMBED_BATCH]})["embeddings"]
        arr = np.asarray(out, dtype=np.float32)

    elif BACKEND == "llama":
        # llama.cpp server, OpenAI-compatible endpoint
        out = []
        for i in range(0, len(texts), EMBED_BATCH):
            data = _post_json(f"{LLAMA_URL}/v1/embeddings",
                              {"model": MODEL, "input": texts[i:i + EMBED_BATCH]})["data"]
            for d in sorted(data, key=lambda d: d.get("index", 0)):
                e = np.asarray(d["embedding"], dtype=np.float32)
                if e.ndim == 2:              # server returned per-token vectors -> mean pool
                    e = e.mean(axis=0)
                out.append(e)
        arr = np.vstack(out)

    else:
        global _st_model
        if _st_model is None:
            from sentence_transformers import SentenceTransformer
            _st_model = SentenceTransformer(MODEL)
        arr = np.asarray(_st_model.encode(texts, batch_size=EMBED_BATCH), dtype=np.float32)

    return arr / np.clip(np.linalg.norm(arr, axis=1, keepdims=True), 1e-9, None)

# ------------------------------------------------------------------ helpers
def _chunk(text: str) -> list[str]:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    out, i = [], 0
    while i < len(text):
        end = min(i + CHUNK_CHARS, len(text))
        if end < len(text):  # prefer a paragraph / sentence boundary near the end
            cut = max(text.rfind("\n\n", i, end), text.rfind(". ", i, end))
            if cut > i + CHUNK_CHARS * 0.6:
                end = cut + 1
        piece = text[i:end].strip()
        if len(piece) >= 30:
            out.append(piece)
        if end >= len(text):
            break
        i = max(end - OVERLAP, i + 1)
    return out


def _resolve_pdf(file: str):
    """Return (Path, None) or (None, error). Exact path first, then rough match."""
    hint = _parts(file)
    if not hint:
        return None, "ERROR: 'file' is empty"
    cand = Path(file) if Path(file).is_absolute() else ROOT / "/".join(hint)
    found = None
    if cand.is_file():
        found = cand
    else:
        ranked = []
        for p in ROOT.glob("**/*.pdf"):
            score = _path_score([x.lower() for x in p.relative_to(ROOT).parts], hint)
            if score and hint[-1] in p.name.lower():
                ranked.append((score, p))
        if not ranked:
            return None, f"ERROR: pdf not found: {file}"
        ranked.sort(key=lambda t: (-t[0], len(t[1].parts)))
        if len(ranked) > 1 and ranked[0][0] == ranked[1][0]:
            names = "\n".join(p.relative_to(ROOT).as_posix() for _, p in ranked[:10])
            return None, f"ERROR: ambiguous pdf, be more specific. Candidates:\n{names}"
        found = ranked[0][1]

    found = found.resolve()
    if ROOT not in found.parents:
        return None, "ERROR: file is outside the project root"
    if found.suffix.lower() != ".pdf":
        return None, "ERROR: not a .pdf file"
    if found.stat().st_size > MAX_PDF_BYTES:
        return None, f"ERROR: pdf too large (> {MAX_PDF_BYTES // 1024 // 1024} MB)"
    return found, None


def _open_pdf(path: Path):
    reader = PdfReader(str(path))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("pdf is password protected")
    return reader


def _page_texts(reader) -> list[str]:
    texts = []
    for pg in reader.pages:
        try:
            texts.append(pg.extract_text() or "")
        except Exception:
            texts.append("")
    return texts


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ------------------------------------------------------------------ tools
def pdf_ingest(file: str, force: bool = False) -> str:
    """Extract text from a PDF, chunk it, embed it and store the vectors.

    file:  path relative to ROOT (rough path / bare filename also works).
    force: re-index even if the file is unchanged.
    Re-ingesting a changed file replaces its old vectors.
    """
    if not ROOT:
        return "ERROR: root not set. Ask the user for the project root."
    try:
        path, err = _resolve_pdf(file)
        if err:
            return err
        rel, sha = path.relative_to(ROOT).as_posix(), _sha256(path)

        with _db() as con:
            row = con.execute("SELECT sha256, model, pages, chunks FROM docs WHERE path=?",
                              (rel,)).fetchone()
            if row and row[0] == sha and row[1] == EMBED_ID and not force:
                return f"already indexed: {rel} ({row[2]} pages, {row[3]} chunks). Use force=true to rebuild."

            reader = _open_pdf(path)
            pages = _page_texts(reader)
            items = [(pn, c) for pn, t in enumerate(pages, 1) for c in _chunk(t)]
            if not items:
                return (f"ERROR: no extractable text in {rel} ({len(pages)} pages). "
                        "It is probably a scanned PDF; run OCR first (e.g. ocrmypdf).")

            embs = _embed([DOC_PREFIX + c for _, c in items])

            con.execute("DELETE FROM docs WHERE path=?", (rel,))   # cascades to chunks
            doc_id = con.execute(
                "INSERT INTO docs(path, sha256, pages, chunks, model, dim) VALUES(?,?,?,?,?,?)",
                (rel, sha, len(pages), len(items), EMBED_ID, embs.shape[1])).lastrowid
            con.executemany(
                "INSERT INTO chunks(doc_id, page, idx, text, emb) VALUES(?,?,?,?,?)",
                [(doc_id, pn, i, c, embs[i].tobytes()) for i, (pn, c) in enumerate(items)])
        empty = sum(1 for t in pages if not t.strip())
        warn = f" [{empty} pages had no text]" if empty else ""
        return f"indexed {rel}: {len(pages)} pages, {len(items)} chunks, model={EMBED_ID}{warn}"
    except Exception as e:
        return f"ERROR: {e}"


def pdf_search(query: str, top_k: int = 5, file: str = "") -> str:
    """Semantic search over all indexed PDFs.

    query: natural-language question or keywords.
    top_k: number of passages to return (1-20).
    file:  optional path fragment to restrict to some PDFs, e.g. "manuals/casting".
    Output: `path:p<page> [score]` followed by the passage text.
    """
    if not query:
        return "ERROR: 'query' is empty"
    top_k = max(1, min(int(top_k or 5), 20))
    try:
        sql = ("SELECT d.path, c.page, c.text, c.emb FROM chunks c "
               "JOIN docs d ON d.id = c.doc_id WHERE d.model = ?")
        params = [EMBED_ID]
        if file:
            sql += " AND LOWER(d.path) LIKE ?"
            params.append("%" + "/".join(_parts(file)) + "%")
        with _db() as con:
            rows = con.execute(sql, params).fetchall()
            total = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        if not rows:
            return ("no indexed PDFs match; call pdf_ingest first" if not total else
                    f"no indexed PDFs for model '{EMBED_ID}' / file filter; re-ingest with force=true")

        mat = np.vstack([np.frombuffer(r[3], dtype=np.float32) for r in rows])
        q = _embed([QUERY_PREFIX + query])[0]
        scores = mat @ q
        order = np.argsort(-scores)[:top_k]

        out = []
        for i in order:
            path, page, text, _ = rows[i]
            snippet = re.sub(r"\s+", " ", text).strip()[:700]
            out.append(f"{path}:p{page} [{scores[i]:.2f}]\n  {snippet}")
        return "\n".join(out)
    except Exception as e:
        return f"ERROR: {e}"


def pdf_read(file: str, start_page: int = 1, end_page: int = 0) -> str:
    """Read raw text of a page range (no vectors needed).

    end_page=0 means 'as many pages as fit'. If output is cut, the last line
    tells you which page to continue from.
    """
    if not ROOT:
        return "ERROR: root not set. Ask the user for the project root."
    try:
        path, err = _resolve_pdf(file)
        if err:
            return err
        pages = _page_texts(_open_pdf(path))
        n = len(pages)
        start = max(1, int(start_page or 1))
        end = min(n, int(end_page)) if end_page else n
        if start > n:
            return f"ERROR: start_page {start} > total pages {n}"

        name, out, used = path.relative_to(ROOT).as_posix(), [], 0
        for p in range(start, end + 1):
            block = f"--- {name} page {p}/{n} ---\n{pages[p - 1].strip() or '[no text]'}\n"
            if out and used + len(block) > READ_MAX_CHARS:
                out.append(f"[truncated; continue with start_page={p}]")
                break
            out.append(block)
            used += len(block)
        return "\n".join(out)
    except Exception as e:
        return f"ERROR: {e}"


def pdf_list() -> str:
    """List indexed PDFs."""
    with _db() as con:
        rows = con.execute("SELECT path, pages, chunks, model FROM docs ORDER BY path").fetchall()
    return "\n".join(f"{p}  ({pg} pages, {c} chunks, {m})" for p, pg, c, m in rows) or "no PDFs indexed"


def pdf_delete(file: str) -> str:
    """Remove a PDF's vectors from the index (the PDF itself is untouched)."""
    frag = "/".join(_parts(file))
    if not frag:
        return "ERROR: 'file' is empty"
    with _db() as con:
        n = con.execute("DELETE FROM docs WHERE LOWER(path) LIKE ?", (f"%{frag}%",)).rowcount
    return f"removed {n} document(s) from the index"


# ------------------------------------------------------------------ harmony dispatch
# add these to the TOOLS dict used by handle_harmony():
PDF_TOOLS = {
    "pdf_ingest": lambda a: pdf_ingest(a["file"], a.get("force", False)),
    "pdf_search": lambda a: pdf_search(a["query"], a.get("top_k", 5), a.get("file", "")),
    "pdf_read":   lambda a: pdf_read(a["file"], a.get("start_page", 1), a.get("end_page", 0)),
    "pdf_list":   lambda a: pdf_list(),
    "pdf_delete": lambda a: pdf_delete(a["file"]),
}
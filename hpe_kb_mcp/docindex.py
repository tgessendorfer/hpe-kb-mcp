# Copyright 2026 Thomas Gessendorfer.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""A local document library: index document archives, then search them.

The live tools in this package read one HPE document at a time and need a
document id first. An operator who already keeps documentation on disk -
product manuals, release notes, KB articles, API references, field notes - can
index it once and let an agent search all of it by meaning, offline, without a
login and without a web search.

The library is configured by a JSON file that lists *sources*. Each source is a
folder plus the metadata its documents share (product, release, kind)::

    {"sources": [
       {"name": "morpheus-docs-9.1.2", "root": "/data/docs/morph-ent-9.1.2",
        "product": "morpheus-enterprise", "release": "9.1.2",
        "kind": "documentation"},
       {"name": "support-center", "type": "hpesc", "root": "/data/hpesc",
        "product_map": {"Zerto": "zerto", "VME": "vm-essentials"}},
       {"name": "dev-docs", "root": "/data/dev", "default": false}
     ],
     "embedding": {"provider": "onnx", "model_dir": "/models/multilingual-e5-small"}}

Source types:

``markdown`` (default)
    Every file under ``root`` that matches ``include`` (default ``**/*.md``)
    and not ``exclude``. ``.pdf`` and ``.docx`` files are read too when
    ``pdftotext`` or ``pandoc`` is on the path. YAML-style front matter
    (``title``, ``docId``, ``document``, ``release``, ``url``, ``published``)
    overrides the source's defaults per file.
``hpesc``
    A folder of HPE Support Center documents saved as Markdown, described by
    an ``index.json`` (``documents: [{collection, docId, title, doc_type,
    date, url, single_md, tree_index}]``). Multi-topic documents are read
    topic by topic from the folder of ``tree_index``.

A source with ``"default": false`` is searched only when a search names its
release or product explicitly - useful for documentation of a release still in
development, so it does not crowd out the current one.

The index is one SQLite file: documents, chunks of about a screen of text, a
full-text index (FTS5, BM25 ranking) and, optionally, one embedding vector per
chunk. Search runs both and merges the two rankings (reciprocal rank fusion),
so exact terms such as ``morpheus.mcp.allowPrivateDestinations`` and questions
phrased in other words both find their passage.

The index holds document text. Keep it, and the configuration that points at
private folders, out of any public repository.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

SCHEMA_VERSION = "1"

SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS docs(
    path TEXT PRIMARY KEY, source TEXT NOT NULL, mtime REAL, size INTEGER,
    doc_id TEXT, document TEXT, title TEXT, url TEXT,
    product TEXT, release TEXT, kind TEXT, date TEXT,
    searched_by_default INTEGER NOT NULL DEFAULT 1, meta_hash TEXT);
CREATE INDEX IF NOT EXISTS docs_source ON docs(source);
CREATE TABLE IF NOT EXISTS chunks(
    id INTEGER PRIMARY KEY, doc_path TEXT NOT NULL, ord INTEGER NOT NULL,
    title TEXT, section TEXT, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc_path, ord);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    title, section, text, content='chunks', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS vectors(chunk_id INTEGER PRIMARY KEY, vec BLOB NOT NULL);
"""

# Words that carry no meaning for a keyword search, in the two languages the
# agents are asked in most. Vector search still sees them.
STOPWORDS = frozenset("""
a an and are as at be by can do does for from how i in is it of on or the to
what when where which who why with you your my me we our this that these those
there their was were will would should could not no yes if then than into about
der die das ein eine einer eines und oder ist sind wie was wo wann warum wer mit
für von zu im in am an auf aus bei den dem des ich du wir ihr sie es man kann
können muss soll mein meine unser nicht kein keine gibt geht welche welcher
sollte sollten sollen sein seine seiner wird werden wurde hat haben habe auch noch nur so um als
bis nach vor über unter durch ohne dann denn doch schon sehr mehr viel einen einem dass ob bitte
""".split())

HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)
# A release in a document title: "v9.1.2", "v10.0_U1" or a bare three-part "9.1.2". A bare
# "24.04" is more often an operating system than a product release, so it does not count.
VERSION_IN_TITLE = re.compile(
    r"(?<![\d.])(?:v(\d{1,2}\.\d{1,2}(?:\.\d{1,3})?)|(\d{1,2}\.\d{1,2}\.\d{1,3}))(?![\d.]*\d)", re.I)
VERSION_ANYWHERE = re.compile(r"(?<![\d.])\d{1,2}\.\d{1,2}(?:\.\d{1,3})?(?![\d.]*\d)")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

@dataclass
class Source:
    name: str
    root: Path
    type: str = "markdown"
    product: str | None = None
    release: str | None = None
    kind: str | None = None
    include: list[str] = field(default_factory=lambda: ["**/*.md"])
    exclude: list[str] = field(default_factory=list)
    default: bool = True
    product_map: dict[str, str] = field(default_factory=dict)
    kind_map: dict[str, str] = field(default_factory=dict)
    # Markdown sources: a regular expression on the file's path below the root whose first
    # group is the release, e.g. "\\.HTML\\.(\\d+\\.\\d+)_" for "Admin.VC.HTML.10.10_en_us/...".
    release_pattern: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "Source":
        if not d.get("name") or not d.get("root"):
            raise ValueError(f"a source needs 'name' and 'root': {d!r}")
        known = {f for f in cls.__dataclass_fields__}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"source {d['name']!r}: unknown keys {sorted(unknown)}")
        args = dict(d)
        args["root"] = Path(os.path.expanduser(d["root"]))
        return cls(**args)


_CODE = r"(?:US\$|USD|EUR|GBP|CHF|[€£])"
_NUM = r"\d(?:[\d.,']*\d)?(?:\s?(?:[kKmMB]|bn|million|billion)\b)?"
_RANGE = r"(?:\s?(?:-|–|to)\s?[$€£]?" + _NUM + r")?"
AMOUNT = re.compile(
    r"(?<!\w)" + _CODE + r"\s?" + _NUM + _RANGE                      # USD 1,234   €11.00
    # A dollar sign needs two digits, or a unit behind one: "$1" alone is a shell argument, "$6$..." a password hash.
    + r"|(?<![\w$\\])\$\s?(?:(?=\d[\d.,']*\d(?![\w$])|\d[\d.,']*\s?(?:[kKmMB]|bn|million|billion)\b)|(?=\d\s?(?:/|per\b)))"
    + _NUM + _RANGE
    + r"|(?<![\w.,$])" + _NUM + _RANGE + r"\s?(?:US\$|USD|EUR|GBP|CHF|€|£)(?!\w)"            # 1.234 EUR
    # Behind the number, "$" may be a shell prompt: it counts at the end of a cell, a phrase or a line.
    + r"|(?<![\w.,$-])" + _NUM + _RANGE + r"(?:\$(?![\w{(])|\s\$(?=\s*(?:[|,;)]|\n|\Z)))")
# "list price: 12,345.00": the currency is missing, the word before the number says what it is.
PRICE_WORD = re.compile(r"((?:list|reference|net|unit|street)\s?prices?\b[^\n\d]{0,30})(?<![\w.])" + _NUM + _RANGE, re.I)
AMOUNT_REPLACEMENT = "[amount removed]"
# "\\$2,222": Markdown writers escape the dollar sign.
ESCAPED_AMOUNT = re.compile(r"\\\$\s?\d[\d.,']*\d(?![\w\\])")
# "USD $ <line break> 5678 per socket": PDF text puts the number on the next line. And any larger number "per socket".
SPLIT_AMOUNT = re.compile(r"(?<!\w)(?:US\$|USD|EUR|GBP|CHF)\s*[$€£]?\s{1,120}" + _NUM + r"|(?<![\w.,/-])\d[\d.,]*\d\d(?=\s+(?:per|a)[ /-](?:CPU[ -])?socket\b)")
# A line about prices often names more sums without a currency ("Enterprise 5,678, Essentials 321", "44.25 + 32.75").
# Counts and sizes in the same line stay ("3,000+ integrations", "0.25 GB").
PRICE_LINE = re.compile(r"\bprices?\b|\bpricing\b|\b(?:per|a)[ /-]socket\b|/\s?socket\b|" + re.escape(AMOUNT_REPLACEMENT), re.I)
_NOT_A_SUM = r"(?!\w|\.\d|\+(?!\s?\d)|\s?(?:%|[KMGT]i?B\b|(?:sockets?|cores?|VMs?|hosts?|days?|integrations|searches|line items)\b))"
BARE_SUM = re.compile(r"(?<![\w.,/-])(?:\d{1,3}(?:,\d{3})+(?:\.\d\d)?|\d{1,3}(?:\.\d{3})+,\d\d)" + _NOT_A_SUM)
# Only next to a sum that was taken out: decimals ("24.99", not the releases "24.04" and "24.10" or a day "05.10.").
BARE_DECIMAL = re.compile(r"(?<![\w.,/-])(?!2\d\.(?:04|10)\b|[0-3]\d\.(?:0\d|1[0-2])\.|0\.00\b)\d{1,4}\.\d\d" + _NOT_A_SUM)
BARE_HUNDREDS = re.compile(r"(\b(?:VME|Essentials|Advanced|Enterprise|Standard)\s)[1-9]\d\d" + _NOT_A_SUM + r"(?![,-]\d)")


class Redactor:
    """Replaces listed names (customers, people) wherever text leaves the files.

    Terms match whole words, case-insensitively. The list lives in the local
    configuration (``redact`` and/or ``redact_terms_file``, one term per line,
    ``#`` starts a comment), never in the index or the repository.
    ``redact_amounts`` also takes out sums of money.
    """

    def __init__(self, terms: Iterable[str] = (), replacement: str = "[customer]", amounts: bool = False):
        clean = sorted({t.strip() for t in terms if t.strip() and not t.strip().startswith("#")},
                       key=lambda t: (-len(t), t.lower()))
        self.replacement = replacement
        self.terms = clean
        self.amounts = amounts
        rules = clean + [replacement] if clean else []
        if amounts:
            rules += [p.pattern for p in (AMOUNT, PRICE_WORD, ESCAPED_AMOUNT, SPLIT_AMOUNT, PRICE_LINE, BARE_SUM, BARE_DECIMAL,
                                          BARE_HUNDREDS)] + [AMOUNT_REPLACEMENT]
        self.fingerprint = hashlib.sha1("\n".join(rules).encode()).hexdigest()[:16] if rules else ""
        self._re = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(t) for t in clean) + r")(?!\w)",
                              re.I) if clean else None

    def __bool__(self) -> bool:
        return self._re is not None or self.amounts

    def __call__(self, text):
        if not self or not isinstance(text, str) or not text:
            return text
        if self._re is not None:
            text = self._re.sub(self.replacement, text)
        if self.amounts:
            text = AMOUNT.sub(AMOUNT_REPLACEMENT, text)
            text = ESCAPED_AMOUNT.sub(AMOUNT_REPLACEMENT, text)
            text = SPLIT_AMOUNT.sub(AMOUNT_REPLACEMENT, text)
            text = PRICE_WORD.sub(lambda m: m.group(1) + AMOUNT_REPLACEMENT, text)
            if PRICE_LINE.search(text):
                text = "\n".join(map(self._price_line, text.split("\n")))
        return text

    @staticmethod
    def _price_line(line: str) -> str:
        if not PRICE_LINE.search(line):
            return line
        line = BARE_SUM.sub(AMOUNT_REPLACEMENT, line)
        if AMOUNT_REPLACEMENT in line:
            line = BARE_DECIMAL.sub(AMOUNT_REPLACEMENT, line)
            line = BARE_HUNDREDS.sub(lambda m: m.group(1) + AMOUNT_REPLACEMENT, line)
        return line

    def scrub(self, value):
        """The same value with every string in it redacted (dicts and lists too)."""
        if not self:
            return value
        if isinstance(value, str):
            return self(value)
        if isinstance(value, dict):
            return {k: self.scrub(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.scrub(v) for v in value]
        return value

    @classmethod
    def from_config(cls, raw: dict | None) -> "Redactor":
        raw = raw or {}
        terms = list(raw.get("redact") or [])
        path = raw.get("redact_terms_file")
        if path:
            with open(os.path.expanduser(path), encoding="utf-8") as fh:
                terms += fh.read().splitlines()
        return cls(terms, raw.get("redact_replacement") or "[customer]", bool(raw.get("redact_amounts")))


@dataclass
class LibraryConfig:
    sources: list[Source]
    embedding: dict | None = None
    index: Path | None = None
    redactor: Redactor = field(default_factory=Redactor)

    @classmethod
    def load(cls, path: str | os.PathLike) -> "LibraryConfig":
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        sources = [Source.from_dict(s) for s in raw.get("sources", [])]
        names = [s.name for s in sources]
        if len(names) != len(set(names)):
            raise ValueError("source names must be unique")
        index = raw.get("index")
        return cls(sources=sources, embedding=raw.get("embedding"),
                   index=Path(os.path.expanduser(index)) if index else None,
                   redactor=Redactor.from_config(raw))


# --------------------------------------------------------------------------
# Reading files
# --------------------------------------------------------------------------

def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split simple ``key: value`` front matter from a Markdown body."""
    m = FRONTMATTER.match(text)
    if not m:
        return {}, text
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" not in line or line.startswith((" ", "\t", "-")):
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        meta[key.strip()] = value
    return meta, text[m.end():]


def read_text(path: Path) -> str | None:
    """Return a file's text, converting PDF and Word files when a tool exists."""
    suffix = path.suffix.lower()
    try:
        if suffix in (".md", ".markdown", ".txt"):
            return path.read_text(encoding="utf-8", errors="replace")
        if suffix == ".pdf" and shutil.which("pdftotext"):
            out = subprocess.run(["pdftotext", "-enc", "UTF-8", "-layout", str(path), "-"],
                                 capture_output=True, timeout=120)
            return out.stdout.decode("utf-8", errors="replace") if out.returncode == 0 else None
        if suffix == ".docx" and shutil.which("pandoc"):
            out = subprocess.run(["pandoc", "-t", "gfm", "--wrap=none", str(path)],
                                 capture_output=True, timeout=120)
            return out.stdout.decode("utf-8", errors="replace") if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _clean_heading(text: str) -> str:
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)   # [label](link) -> label
    return text.strip(" #*`").strip()


def split_markdown(text: str, target: int = 1200, maximum: int = 2000,
                   minimum: int = 200) -> list[tuple[str, str]]:
    """Cut a Markdown body into ``(section path, text)`` chunks.

    Splits at headings (never inside a fenced code block), splits long sections
    at blank lines, and folds a very short section into the chunk before it.
    """
    sections: list[tuple[str, str]] = []
    stack: list[tuple[int, str]] = []
    buf: list[str] = []
    in_code = False

    def flush() -> None:
        body = "\n".join(buf).strip()
        buf.clear()
        if body:
            sections.append((" > ".join(h for _, h in stack), body))

    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_code = not in_code
        m = None if in_code else HEADING.match(line)
        if m:
            flush()
            level = len(m.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, _clean_heading(m.group(2))))
        else:
            buf.append(line)
    flush()

    chunks: list[tuple[str, str]] = []
    for section, body in sections:
        for piece in _split_long(body, target, maximum):
            if chunks and len(piece) < minimum and len(chunks[-1][1]) + len(piece) < maximum:
                prev_section, prev_text = chunks[-1]
                heading = section.rsplit(" > ", 1)[-1] if section != prev_section else ""
                joined = f"{prev_text}\n\n{heading}\n{piece}" if heading else f"{prev_text}\n\n{piece}"
                chunks[-1] = (prev_section, joined)
            else:
                chunks.append((section, piece))
    return chunks


def _split_long(body: str, target: int, maximum: int) -> list[str]:
    if len(body) <= maximum:
        return [body]
    pieces: list[str] = []
    current = ""
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        if not para:
            continue
        while len(para) > maximum:              # one huge paragraph or table
            cut = para.rfind("\n", 0, target)
            cut = cut if cut > target // 2 else target
            if current:
                pieces.append(current)
                current = ""
            pieces.append(para[:cut].strip())
            para = para[cut:].strip()
        if current and len(current) + len(para) + 2 > target:
            pieces.append(current)
            current = para
        else:
            current = f"{current}\n\n{para}" if current else para
    if current:
        pieces.append(current)
    return pieces


@dataclass
class DocFile:
    path: Path
    meta: dict[str, str | None]


def _matches(rel: str, patterns: Iterable[str]) -> bool:
    for pat in patterns:
        if fnmatch.fnmatch(rel, pat) or (pat.startswith("**/") and fnmatch.fnmatch(rel, pat[3:])):
            return True
    return False


def iter_source_files(source: Source) -> Iterator[DocFile]:
    """Yield every file of a source with the metadata its source gives it."""
    base = {"product": source.product, "release": source.release, "kind": source.kind}
    if source.type == "markdown":
        if not source.root.is_dir():
            return
        pattern = re.compile(source.release_pattern) if source.release_pattern else None
        for dirpath, dirnames, filenames in os.walk(source.root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "_")))
            for name in sorted(filenames):
                path = Path(dirpath) / name
                rel = path.relative_to(source.root).as_posix()
                if _matches(rel, source.include) and not _matches(rel, source.exclude):
                    meta = dict(base)
                    if pattern and (m := pattern.search(rel)):
                        meta["release"] = m.group(1)
                    yield DocFile(path, meta)
    elif source.type == "hpesc":
        index_path = source.root / "index.json"
        if not index_path.is_file():
            return
        with open(index_path, encoding="utf-8") as fh:
            index = json.load(fh)
        for doc in index.get("documents", []):
            if doc.get("missing"):
                continue
            collection = doc.get("collection") or ""
            meta = dict(base)
            meta["product"] = source.product_map.get(collection) or source.product or _slug(collection)
            doc_type = doc.get("doc_type") or ""
            meta["kind"] = source.kind_map.get(doc_type) or source.kind or _slug(doc_type) or None
            meta["date"] = doc.get("date")
            meta["doc_id"] = doc.get("docId")
            meta["document"] = doc.get("title")
            meta["url"] = doc.get("url")
            meta["release"] = release_from_title(doc.get("title")) or source.release
            files: list[Path] = []
            if doc.get("tree_index"):
                tree = (source.root / doc["tree_index"]).parent
                # Chapters are folders of topic files: read them all, in the order of their numbered names.
                files = sorted((p for p in tree.rglob("*.md") if p.name != "index.md"),
                               key=lambda p: p.relative_to(tree).parts)
            if not files and doc.get("single_md"):
                files = [source.root / doc["single_md"]]
            for path in files:
                rel = path.relative_to(source.root).as_posix() if path.is_relative_to(source.root) else str(path)
                if source.exclude and _matches(rel, source.exclude):
                    continue
                yield DocFile(path, dict(meta))
    else:
        raise ValueError(f"source {source.name!r}: unknown type {source.type!r}")


MONTHS = {m: i for i, m in enumerate(
    "january february march april may june july august september october november december".split(), 1)}


def normalise_date(value: str | None) -> str | None:
    """``2026-10-28`` stays, ``December 2026`` becomes ``2026-12``, so dates sort."""
    if not value:
        return None
    value = value.strip()
    if re.match(r"^\d{4}-\d{2}(-\d{2})?", value):
        return value[:10]
    m = re.match(r"^([A-Za-z]+)\s+(\d{4})$", value)
    if m and m.group(1).lower() in MONTHS:
        return f"{m.group(2)}-{MONTHS[m.group(1).lower()]:02d}"
    return value


def release_from_title(title: str | None) -> str | None:
    m = VERSION_IN_TITLE.search(title or "")
    return (m.group(1) or m.group(2)) if m else None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


# --------------------------------------------------------------------------
# The index
# --------------------------------------------------------------------------

def connect(path: str | os.PathLike, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, check_same_thread=False)
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(path), check_same_thread=False, timeout=300)
        con.executescript(SCHEMA)
        if "meta_hash" not in {r[1] for r in con.execute("PRAGMA table_info(docs)")}:
            con.execute("ALTER TABLE docs ADD COLUMN meta_hash TEXT")
        con.execute("INSERT OR IGNORE INTO meta VALUES ('schema', ?)", (SCHEMA_VERSION,))
        con.commit()
    con.row_factory = sqlite3.Row
    return con


def _delete_doc(con: sqlite3.Connection, path: str) -> None:
    rows = con.execute("SELECT id, title, section, text FROM chunks WHERE doc_path = ?", (path,)).fetchall()
    for r in rows:
        con.execute("INSERT INTO chunks_fts(chunks_fts, rowid, title, section, text) "
                    "VALUES ('delete', ?, ?, ?, ?)", (r["id"], r["title"], r["section"], r["text"]))
        con.execute("DELETE FROM vectors WHERE chunk_id = ?", (r["id"],))
    con.execute("DELETE FROM chunks WHERE doc_path = ?", (path,))
    con.execute("DELETE FROM docs WHERE path = ?", (path,))


@dataclass
class BuildStats:
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    removed: int = 0
    skipped: int = 0
    chunks: int = 0

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def _doc_meta(source: Source, doc: DocFile, front: dict, fallback_title: str) -> tuple[dict, str]:
    """A document's metadata: the source's and its index entry's, overridden by front matter."""
    meta = dict(doc.meta)
    for ours, theirs in (("doc_id", "docId"), ("document", "document"), ("url", "url"),
                         ("release", "release"), ("date", "published")):
        if front.get(theirs) and not (ours == "release" and source.type == "markdown" and source.release):
            meta[ours] = front[theirs]
    title = front.get("title") or fallback_title
    meta["document"] = meta.get("document") or title
    return meta, title


def _meta_hash(source: Source, doc: DocFile) -> str:
    """Changes when the configuration or an index entry gives a file other metadata."""
    raw = json.dumps([doc.meta, source.default, source.type], sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _update_doc_meta(con, key: str, meta: dict, source: Source, mhash: str, redact: Redactor,
                     st: os.stat_result | None = None) -> None:
    con.execute(
        "UPDATE docs SET doc_id=?, document=?, url=?, product=?, release=?, kind=?, date=?,"
        " searched_by_default=?, meta_hash=? WHERE path=?",
        (meta.get("doc_id"), redact(meta["document"]), meta.get("url"), meta.get("product"),
         meta.get("release"), meta.get("kind"), normalise_date(meta.get("date")),
         1 if source.default else 0, mhash, key))
    if st is not None:
        con.execute("UPDATE docs SET mtime=?, size=? WHERE path=?", (st.st_mtime, st.st_size, key))


def build_index(con: sqlite3.Connection, sources: list[Source], *,
                only: set[str] | None = None, log=None, redactor: Redactor | None = None) -> BuildStats:
    """Bring the index up to date with the sources.

    Unchanged files keep their passages and vectors. A file whose metadata
    changed (a source's product, release, kind or ``default``, an index entry's
    title or date) is updated in place, without re-reading or re-embedding it.
    A file found by two sources belongs to the first.
    """
    stats = BuildStats()
    redact = redactor or Redactor()
    stored = con.execute("SELECT value FROM meta WHERE key = 'redact_hash'").fetchone()
    # A changed list of names to redact means every file is read again; passages whose
    # text comes out the same keep their vectors.
    reread = (stored[0] if stored else "") != redact.fingerprint
    claimed: set[str] = set()
    for source in sources:
        if only and source.name not in only:
            continue
        seen: set[str] = set()
        known = {r["path"]: (r["mtime"], r["size"], r["meta_hash"], r["title"]) for r in con.execute(
            "SELECT path, mtime, size, meta_hash, title FROM docs WHERE source = ?", (source.name,))}
        pending = 0
        for doc in iter_source_files(source):
            key = str(doc.path)
            if key in seen:
                continue
            if key in claimed:
                stats.skipped += 1
                continue
            seen.add(key)
            try:
                st = doc.path.stat()
            except OSError:
                stats.skipped += 1
                continue
            mhash = _meta_hash(source, doc)
            old = known.get(key)
            if old and (old[0], old[1]) == (st.st_mtime, st.st_size) and not reread:
                if old[2] == mhash:
                    stats.unchanged += 1
                    continue
                front = {}
                if doc.path.suffix.lower() in (".md", ".markdown"):
                    front, _ = parse_frontmatter(read_text(doc.path) or "")
                meta, _ = _doc_meta(source, doc, front, old[3] or doc.path.stem)
                _update_doc_meta(con, key, meta, source, mhash, redact)
                stats.updated += 1
                continue
            text = read_text(doc.path)
            if not text or not text.strip():
                if old:                                # stale text must not stay searchable
                    _delete_doc(con, key)
                    stats.removed += 1
                stats.skipped += 1
                continue
            front, body = parse_frontmatter(text)
            body = redact(body)
            meta, title = _doc_meta(source, doc, front, _first_heading(body) or doc.path.stem)
            title = redact(title)
            meta["document"] = redact(meta["document"])
            chunks = split_markdown(body)
            if old:
                stored_chunks = [(r[0], r[1], r[2]) for r in con.execute(
                    "SELECT title, section, text FROM chunks WHERE doc_path = ? ORDER BY ord", (key,))]
                if stored_chunks == [(title, sec, txt) for sec, txt in chunks]:
                    _update_doc_meta(con, key, meta, source, mhash, redact, st)
                    stats.unchanged += 1
                    continue
            # Passages of a changed file that read the same as before keep their vectors.
            vectors = {(r[0], r[1], r[2]): r[3] for r in con.execute(
                "SELECT c.title, c.section, c.text, v.vec FROM chunks c JOIN vectors v ON v.chunk_id = c.id"
                " WHERE c.doc_path = ?", (key,))} if old else {}
            _delete_doc(con, key)
            con.execute(
                "INSERT INTO docs(path, source, mtime, size, doc_id, document, title, url, product,"
                " release, kind, date, searched_by_default, meta_hash)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, source.name, st.st_mtime, st.st_size, meta.get("doc_id"), meta["document"],
                 title, meta.get("url"), meta.get("product"), meta.get("release"),
                 meta.get("kind"), normalise_date(meta.get("date")), 1 if source.default else 0, mhash))
            for ord_, (section, chunk) in enumerate(chunks):
                cur = con.execute("INSERT INTO chunks(doc_path, ord, title, section, text) VALUES (?,?,?,?,?)",
                                  (key, ord_, title, section, chunk))
                con.execute("INSERT INTO chunks_fts(rowid, title, section, text) VALUES (?,?,?,?)",
                            (cur.lastrowid, title, section, chunk))
                if (title, section, chunk) in vectors:
                    con.execute("INSERT OR REPLACE INTO vectors VALUES (?, ?)",
                                (cur.lastrowid, vectors[(title, section, chunk)]))
                stats.chunks += 1
            stats.added += 1
            pending += 1
            if pending >= 200:
                con.commit()
                pending = 0
                if log:
                    log(f"{source.name}: {stats.added} files indexed")
        claimed |= seen
        for gone in set(known) - seen:
            _delete_doc(con, gone)
            stats.removed += 1
        con.commit()
    if only is None:
        names = {s.name for s in sources}
        for (name,) in con.execute("SELECT DISTINCT source FROM docs").fetchall():
            if name not in names:
                for (path,) in con.execute("SELECT path FROM docs WHERE source = ?", (name,)).fetchall():
                    _delete_doc(con, path)
                    stats.removed += 1
    con.execute("INSERT OR REPLACE INTO meta VALUES ('redact_hash', ?)", (redact.fingerprint,))
    con.execute("INSERT OR REPLACE INTO meta VALUES ('built_at', ?)",
                (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),))
    con.commit()
    return stats


def _first_heading(body: str) -> str | None:
    for line in body.splitlines():
        m = HEADING.match(line)
        if m:
            return _clean_heading(m.group(2))
    return None


# --------------------------------------------------------------------------
# Vectors
# --------------------------------------------------------------------------

def pack_vector(vec) -> bytes:
    """Store a vector as float16 to halve the index size; the precision is plenty."""
    try:
        import numpy as np
        return np.asarray(vec, dtype=np.float16).tobytes()
    except ImportError:
        return struct.pack(f"<{len(vec)}e", *vec)


def unpack_vector(blob: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(blob) // 2}e", blob))


def embed_missing(con: sqlite3.Connection, embedder, *, batch: int = 32, log=None,
                  limit: int | None = None, sources: list[str] | None = None) -> int:
    """Embed every chunk that has no vector yet. Safe to stop and run again.

    ``sources`` gives the order (and, when set, the scope): passages of the
    first source are embedded first, so the documents asked about most become
    searchable by meaning before a long run over a large archive finishes.
    """
    model = getattr(embedder, "name", "unknown")
    stored = con.execute("SELECT value FROM meta WHERE key = 'embedding_model'").fetchone()
    if stored and stored[0] != model:
        con.execute("DELETE FROM vectors")              # a new model invalidates every vector
    con.execute("INSERT OR REPLACE INTO meta VALUES ('embedding_model', ?)", (model,))
    con.commit()
    query = ("SELECT c.id, c.title, c.section, c.text FROM chunks c "
             "JOIN docs d ON d.path = c.doc_path "
             "LEFT JOIN vectors v ON v.chunk_id = c.id WHERE v.chunk_id IS NULL")
    if sources:
        rows = []
        for name in sources:
            rows.extend(con.execute(query + " AND d.source = ? ORDER BY length(c.text)", (name,)).fetchall())
    else:
        rows = con.execute(query + " ORDER BY length(c.text)").fetchall()
    if limit is not None:
        rows = rows[:limit]
    done = 0
    started = time.time()
    for i in range(0, len(rows), batch):
        part = rows[i:i + batch]
        texts = [passage_text(r["title"], r["section"], r["text"]) for r in part]
        vectors = embedder.embed(texts, kind="passage")
        # A build running meanwhile may have replaced a passage (and reused its id):
        # store a vector only while its passage still holds the text it was made from.
        con.executemany(
            "INSERT OR REPLACE INTO vectors SELECT ?, ? WHERE EXISTS "
            "(SELECT 1 FROM chunks WHERE id = ? AND text = ?)",
            [(r["id"], pack_vector(v), r["id"], r["text"]) for r, v in zip(part, vectors)])
        done += len(part)
        if done % (batch * 20) < batch:
            con.commit()
            if log:
                rate = done / max(time.time() - started, 1e-6)
                log(f"embedded {done}/{len(rows)} chunks ({rate:.0f}/s)")
    con.commit()
    return done


def passage_text(title: str | None, section: str | None, text: str) -> str:
    head = " > ".join(p for p in (title, section) if p)
    return f"{head}\n{text}" if head else text


class VectorTable:
    """All vectors in memory, with the per-row attributes searches filter on."""

    BLOCK = 16384

    @classmethod
    def empty(cls) -> "VectorTable":
        table = cls.__new__(cls)
        table.ids, table.attrs, table.size, table._np, table.matrix = [], [], 0, None, []
        return table

    def __init__(self, con: sqlite3.Connection):
        try:
            import numpy as np
        except ImportError:                          # small libraries and tests only
            np = None
        self._np = np
        self.ids, self.attrs, self.matrix, shared = [], [], [], {}
        # The vectors stay as stored (float16) and are read in blocks: a big library
        # needs half the memory of float32, and no second copy while it loads.
        rows = con.execute(
            "SELECT v.chunk_id, v.vec, d.product, d.release, d.kind, d.searched_by_default "
            "FROM vectors v JOIN chunks c ON c.id = v.chunk_id JOIN docs d ON d.path = c.doc_path "
            "ORDER BY v.chunk_id")
        while block := rows.fetchmany(self.BLOCK):
            self.ids += [r[0] for r in block]
            for r in block:
                attrs = (r[2] or "", r[3] or "", r[4] or "", r[5])
                self.attrs.append(shared.setdefault(attrs, attrs))
            if np is None:
                self.matrix += [unpack_vector(r[1]) for r in block]
            else:
                self.matrix.append(np.frombuffer(b"".join(r[1] for r in block), dtype=np.float16)
                                   .reshape(len(block), -1))
        self.size = len(self.ids)

    def search(self, query_vec, allowed, top: int) -> list[tuple[int, float]]:
        if not self.size:
            return []
        if self._np is not None:
            np = self._np
            query_vec = np.asarray(query_vec, dtype=np.float32)
            scores = np.concatenate([block.astype(np.float32) @ query_vec for block in self.matrix])
            verdict = {a: allowed(a) for a in set(self.attrs)}
            mask = np.fromiter((verdict[a] for a in self.attrs), dtype=bool, count=self.size)
            scores = np.where(mask, scores, -np.inf)
            k = min(top, int(mask.sum()))
            if k <= 0:
                return []
            best = np.argpartition(-scores, k - 1)[:k]
            best = best[np.argsort(-scores[best])]
            return [(self.ids[i], float(scores[i])) for i in best]
        scored = []
        for i, vec in enumerate(self.matrix):
            if allowed(self.attrs[i]):
                scored.append((sum(a * b for a, b in zip(vec, query_vec)), i))
        scored.sort(reverse=True)
        return [(self.ids[i], s) for s, i in scored[:top]]


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------

def fts_terms(query: str) -> list[str]:
    """The quoted FTS5 terms of a free-text question, stopwords dropped."""
    terms = []
    for word in re.findall(r"\w[\w.\-/]*\w|\w", query, re.UNICODE):
        if word.lower() in STOPWORDS or len(word) < 2:
            continue
        terms.append('"' + word.replace('"', '') + '"')
    return list(dict.fromkeys(terms))


def fts_query(query: str, operator: str = "OR") -> str | None:
    """Turn free text into an FTS5 query of quoted terms joined by ``operator``."""
    terms = fts_terms(query)
    return f" {operator} ".join(terms) if terms else None


def release_matches(release: str | None, wanted: str) -> bool:
    """Whole version parts: "9.1" matches 9.1.0, 9.1.2 and 9.1-dev; "8.0.1" not 8.0.10."""
    release, wanted = (release or "").lower(), wanted.lower()
    return release == wanted or release.startswith(wanted + ".") or release.startswith(wanted + "-")


def _filter_fn(product: str | None, release: str | None, kind: str | None):
    product = (product or "").lower()
    release = (release or "").lower()
    kind = (kind or "").lower()

    def allowed(attrs) -> bool:
        p, r, k, default = attrs
        if product and product not in p.lower():
            return False
        if release and not release_matches(r, release):
            return False
        if kind and kind not in k.lower():
            return False
        # Sources kept out by default come in when a search names their release,
        # or their product exactly ("lab", not "morpheus").
        if not default and not (release or (product and product == p.lower())):
            return False
        return True
    return allowed


def _filter_sql(product: str | None, release: str | None, kind: str | None) -> tuple[str, list]:
    clauses, args = [], []
    if product:
        clauses.append("lower(d.product) LIKE ?")
        args.append(f"%{product.lower()}%")
    if release:
        clauses.append("(lower(d.release) = ? OR lower(d.release) LIKE ? OR lower(d.release) LIKE ?)")
        args += [release.lower(), f"{release.lower()}.%", f"{release.lower()}-%"]
    if kind:
        clauses.append("lower(d.kind) LIKE ?")
        args.append(f"%{kind.lower()}%")
    if not release:
        if product:
            clauses.append("(d.searched_by_default = 1 OR lower(d.product) = ?)")
            args.append(product.lower())
        else:
            clauses.append("d.searched_by_default = 1")
    return (" AND " + " AND ".join(clauses)) if clauses else "", args


def release_key(release: str | None) -> tuple:
    """Sort key for releases: 9.1.2 > 9.1.0 > 9.1-dev > 8.0.10; unknown last."""
    if not release:
        return ()
    parts = re.findall(r"\d+", release)
    return tuple(int(p) for p in parts[:3])


def _family(text: str | None) -> str:
    """A name with its versions taken out: "Guide v10.0_U1" and "Guide v10.0_U3" match."""
    text = VERSION_ANYWHERE.sub("#", (text or "").lower())
    return re.sub(r"#[_\s-]*u\d+\b", "#", text)


def _version_matches(version: str, row) -> bool:
    """Does a passage belong to the release a question names ("9.1" or "9.1.2")?"""
    if release_matches(row["release"], version):
        return True
    pattern = re.compile(r"(?<![\d.])v?" + re.escape(version) + r"(?![\d]|\.\d)", re.I)
    return bool(pattern.search(row["document"] or "") or pattern.search(row["title"] or ""))


def snippet(text: str, query: str, width: int = 360) -> str:
    """The stretch of ``text`` that holds the most different words of the question."""
    words = list(dict.fromkeys(w.lower() for w in re.findall(r"\w[\w.\-]*", query)
                               if w.lower() not in STOPWORDS and len(w) > 1))
    low = text.lower()
    hits = sorted((m.start(), w) for w in words for m in re.finditer(re.escape(w), low))
    best_at, best_score = 0, 0
    for i, (pos, _) in enumerate(hits):
        inside = {w for p, w in hits[i:] if p < pos + width * 2 // 3}
        score = sum(len(w) for w in inside)      # longer words are the rarer ones
        if score > best_score:
            best_at, best_score = pos, score
    start = max(0, best_at - width // 3)
    piece = re.sub(r"\s+", " ", text[start:start + width].strip())
    return ("… " if start else "") + piece + (" …" if start + width < len(text) else "")



class Library:
    """Search access to one index file, with an optional query embedder.

    Safe to share between threads: one lock serialises the queries. An indexer
    may write to the file meanwhile; new passages show up on the next check
    (at most once a minute), and a replaced file is reopened.
    """

    RECHECK_SECONDS = 60.0

    def __init__(self, index_path: str | os.PathLike, embedder=None, redactor: Redactor | None = None,
                 hide_sources: Iterable[str] = (), opt_in_sources: Iterable[str] = ()):
        self.index_path = Path(index_path)
        # One index can serve several audiences: a hidden source does not exist for this
        # reader; an opt-in source is searched only when the question names its product.
        self.hide_sources = tuple(hide_sources)
        self.opt_in_sources = tuple(opt_in_sources)
        self.embedder = embedder
        # Output is redacted too: an index built elsewhere, or before a name was listed,
        # must not hand the name out.
        self.redactor = redactor or Redactor()
        self.note: str | None = None
        self._lock = threading.RLock()
        self._con: sqlite3.Connection | None = None
        self._file_id: tuple | None = None
        self._checked_at = float("-inf")
        self._vectors: VectorTable | None = None
        self._vector_stamp: tuple | None = None
        self._vectors_checked_at = float("-inf")

    def _file_identity(self) -> tuple | None:
        try:
            st = self.index_path.stat()
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    @property
    def con(self) -> sqlite3.Connection:
        with self._lock:
            now = time.monotonic()
            if self._con is not None and now - self._checked_at < self.RECHECK_SECONDS:
                return self._con
            self._checked_at = now
            file_id = self._file_identity()
            if self._con is None or file_id != self._file_id:
                # A WAL reader sees new commits by itself; only a replaced file needs a
                # new connection. The old one is not closed under a caller still using it.
                con = connect(self.index_path, readonly=True)
                self._restrict(con)
                self._con = con
                self._file_id = file_id
                self._vectors = None
            return self._con

    def _restrict(self, con: sqlite3.Connection) -> None:
        """Put a view named ``docs`` in front of the table, so that every query of this
        connection sees only what this reader may see."""
        if not (self.hide_sources or self.opt_in_sources):
            return

        def names(sources):
            return ", ".join("'" + s.replace("'", "''") + "'" for s in sources)
        columns = [r[1] for r in con.execute("PRAGMA main.table_info(docs)")]
        shown = [f"CASE WHEN source IN ({names(self.opt_in_sources)}) THEN 0 ELSE {c} END AS {c}"
                 if c == "searched_by_default" else c for c in columns]
        con.execute(f"CREATE TEMP VIEW docs AS SELECT {', '.join(shown)} FROM main.docs "
                    f"WHERE source NOT IN ({names(self.hide_sources)})")

    def vectors(self) -> VectorTable:
        with self._lock:
            con = self.con
            now = time.monotonic()
            if self._vectors is not None and now - self._vectors_checked_at < self.RECHECK_SECONDS:
                return self._vectors
            self._vectors_checked_at = now
            stored = con.execute("SELECT value FROM meta WHERE key = 'embedding_model'").fetchone()
            model = getattr(self.embedder, "name", None)
            if stored and model and stored[0] != model:
                self.note = (f"search by meaning is off: the index was embedded with {stored[0]}, "
                             f"this server embeds questions with {model}")
                self._vectors = VectorTable.empty()
                return self._vectors
            stamp = tuple(con.execute("SELECT count(*), max(chunk_id) FROM vectors").fetchone())
            if self._vectors is None or stamp != self._vector_stamp:
                self._vectors = VectorTable(con)
                self._vector_stamp = stamp
            return self._vectors

    def search(self, query: str, **kwargs) -> dict:
        with self._lock:
            result = self.redactor.scrub(self._search(query, **kwargs))
        if self.note:
            result["note"] = self.note
        return result

    def read(self, chunk_id: int, **kwargs) -> dict:
        with self._lock:
            return self.redactor.scrub(self._read(chunk_id, **kwargs))

    def sources(self) -> dict:
        with self._lock:
            result = self._sources()
        if self.note:
            result["note"] = self.note
        return result

    def _search(self, query: str, *, product: str | None = None, release: str | None = None,
               kind: str | None = None, limit: int = 8) -> dict:
        limit = max(1, min(int(limit), 25))
        pool = max(50, limit * 6)
        con = self.con
        where, args = _filter_sql(product, release, kind)

        # Passages holding every term rank first, then those holding some:
        # with OR alone, a word that is everywhere ("Morpheus") drowns the rest.
        keyword: list[int] = []
        for operator in ("AND", "OR"):
            q = fts_query(query, operator)
            if not q or len(keyword) >= pool or (operator == "OR" and len(fts_terms(query)) < 2):
                continue
            try:
                for (cid,) in con.execute(
                        "SELECT c.id FROM chunks_fts f JOIN chunks c ON c.id = f.rowid "
                        "JOIN docs d ON d.path = c.doc_path WHERE chunks_fts MATCH ?" + where +
                        " ORDER BY bm25(chunks_fts, 4.0, 2.0, 1.0) LIMIT ?", [q, *args, pool]):
                    if cid not in keyword:
                        keyword.append(cid)
            except sqlite3.OperationalError:
                pass
        keyword = keyword[:pool]

        semantic: list[int] = []
        mode = "keyword"
        if self.embedder is not None:
            table = self.vectors()
            if table.size:
                qvec = self.embedder.embed([query], kind="query")[0]
                semantic = [cid for cid, _ in table.search(qvec, _filter_fn(product, release, kind), pool)]
                mode = "hybrid"

        fused: dict[int, float] = {}
        for ranking in (keyword, semantic):
            for rank, cid in enumerate(ranking):
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (60 + rank)
        best = sorted(fused, key=fused.get, reverse=True)

        rows = {}
        for cid in best[:pool * 2]:
            row = con.execute(
                "SELECT c.id, c.ord, c.section, c.text, d.* FROM chunks c "
                "JOIN docs d ON d.path = c.doc_path WHERE c.id = ?", (cid,)).fetchone()
            if row is not None:
                rows[cid] = row

        # Several releases of one document say much the same thing. Keep one
        # passage per family (document name without its version, plus section):
        # the release the question names, otherwise the newest.
        wanted = VERSION_ANYWHERE.findall(query)
        families: dict[tuple, tuple] = {}
        for cid, row in rows.items():
            named = bool(wanted) and any(_version_matches(v, row) for v in wanted)
            score = fused[cid] * (1.25 if named else 1.0)
            # A family is one topic in several releases: same product, document name,
            # topic and section once version numbers are taken out.
            family = (row["product"], _family(row["document"]), _family(row["title"]),
                      _family(row["section"]))
            # Within a family: the release the question names, then a release searched by
            # default (current documentation before a development build), then the newest.
            rank = (named, row["searched_by_default"], release_key(row["release"]), row["date"] or "")
            current = families.get(family)
            if current is None or rank > current[1]:
                families[family] = (max(score, current[0]) if current else score, rank, cid)
            else:
                families[family] = (max(score, current[0]), current[1], current[2])
        ordered = [cid for _, _, cid in sorted(families.values(), key=lambda f: f[0], reverse=True)]

        hits, seen_docs, seen_text = [], {}, set()
        for cid in ordered:
            row = rows[cid]
            # At most two passages per document, so one long manual does not fill
            # the page, and never the same text twice (copies of one file).
            fingerprint = hash(row["text"])
            if seen_docs.get(row["path"], 0) >= 2 or fingerprint in seen_text:
                continue
            seen_docs[row["path"]] = seen_docs.get(row["path"], 0) + 1
            seen_text.add(fingerprint)
            hits.append({
                "chunk_id": row["id"],
                "document": row["document"],
                "topic": row["title"] if row["title"] != row["document"] else None,
                "section": row["section"] or None,
                "doc_id": row["doc_id"],
                "url": row["url"],
                "product": row["product"],
                "release": row["release"],
                "kind": row["kind"],
                "date": row["date"],
                "snippet": snippet(row["text"], query),
                "matched": [m for m, ranking in (("keyword", keyword), ("meaning", semantic))
                            if cid in ranking],
            })
            if len(hits) >= limit:
                break
        return {"query": query, "mode": mode, "filters": {k: v for k, v in
                (("product", product), ("release", release), ("kind", kind)) if v},
                "results": hits}

    def _read(self, chunk_id: int, *, neighbours: int = 1, max_chars: int = 16000) -> dict:
        con = self.con
        row = con.execute("SELECT c.doc_path, c.ord FROM chunks c WHERE c.id = ?", (int(chunk_id),)).fetchone()
        if row is None:
            return {"error": "not_found", "detail": f"no passage with chunk_id {chunk_id}"}
        doc = con.execute("SELECT * FROM docs WHERE path = ?", (row["doc_path"],)).fetchone()
        if doc is None:                              # hidden from this reader: same answer as for no passage
            return {"error": "not_found", "detail": f"no passage with chunk_id {chunk_id}"}
        n = max(0, min(int(neighbours), 10))
        parts = con.execute(
            "SELECT id, ord, section, text FROM chunks WHERE doc_path = ? AND ord BETWEEN ? AND ? "
            "ORDER BY ord", (row["doc_path"], row["ord"] - n, row["ord"] + n)).fetchall()
        total = con.execute("SELECT count(*) FROM chunks WHERE doc_path = ?", (row["doc_path"],)).fetchone()[0]
        text, last_section = [], None
        for p in parts:
            if p["section"] and p["section"] != last_section:
                text.append(f"## {p['section']}")
                last_section = p["section"]
            text.append(p["text"])
        body = "\n\n".join(text)
        truncated = len(body) > max_chars
        first, last = parts[0]["ord"], parts[-1]["ord"]
        around = {r["ord"]: r["id"] for r in con.execute(
            "SELECT id, ord FROM chunks WHERE doc_path = ? AND ord IN (?, ?)",
            (row["doc_path"], first - 1, last + 1))}
        return {
            "document": doc["document"], "topic": doc["title"], "doc_id": doc["doc_id"],
            "url": doc["url"], "product": doc["product"], "release": doc["release"],
            "kind": doc["kind"], "date": doc["date"],
            "passages": f"{first + 1}-{last + 1} of {total}",
            "previous_chunk_id": around.get(first - 1), "next_chunk_id": around.get(last + 1),
            "truncated": truncated, "text": body[:max_chars],
        }

    def _sources(self) -> dict:
        con = self.con
        meta = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM meta")}
        out = []
        for r in con.execute(
                "SELECT source, product, count(*) AS docs, max(date) AS newest, "
                "min(searched_by_default) AS by_default FROM docs GROUP BY source, product "
                "ORDER BY source, product"):
            releases = [x[0] for x in con.execute(
                "SELECT DISTINCT release FROM docs WHERE source = ? AND product IS ? AND release IS NOT NULL "
                "ORDER BY release DESC LIMIT 12", (r["source"], r["product"]))]
            kinds = [x[0] for x in con.execute(
                "SELECT kind, count(*) FROM docs WHERE source = ? AND product IS ? AND kind IS NOT NULL "
                "GROUP BY kind ORDER BY count(*) DESC LIMIT 8", (r["source"], r["product"]))]
            out.append({"source": r["source"], "product": r["product"], "documents": r["docs"],
                        "releases": releases, "kinds": kinds, "newest": r["newest"],
                        "searched_by_default": bool(r["by_default"])})
        chunks = con.execute("SELECT count(*) FROM chunks c JOIN docs d ON d.path = c.doc_path").fetchone()[0]
        vectors = con.execute("SELECT count(*) FROM vectors v JOIN chunks c ON c.id = v.chunk_id "
                              "JOIN docs d ON d.path = c.doc_path").fetchone()[0]
        return {"built_at": meta.get("built_at"), "passages": chunks, "embedded_passages": vectors,
                "embedding_model": meta.get("embedding_model"),
                "search_mode": "hybrid" if (vectors and self.embedder) else "keyword",
                "sources": out}


# --------------------------------------------------------------------------
# Command line: build, embed, search, stats
# --------------------------------------------------------------------------

def _index_path(args, config: LibraryConfig | None) -> Path:
    path = args.index or (config.index if config else None) or os.environ.get("HPE_DOCS_INDEX")
    if not path:
        sys.exit("no index path: pass --index, set 'index' in the config or HPE_DOCS_INDEX")
    return Path(os.path.expanduser(str(path)))


def main(argv: list[str] | None = None) -> int:
    from .embed import make_embedder

    parser = argparse.ArgumentParser(prog="python -m hpe_kb_mcp.docindex",
                                     description="Build and query a local document library.")
    parser.add_argument("--config", default=os.environ.get("HPE_DOCS_CONFIG"),
                        help="library configuration (JSON); default $HPE_DOCS_CONFIG")
    parser.add_argument("--index", help="index file; default from the config or $HPE_DOCS_INDEX")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="index new and changed files, drop removed ones")
    b.add_argument("--source", action="append", help="only this source (repeatable)")
    b.add_argument("--embed", action="store_true", help="also embed new passages afterwards")
    e = sub.add_parser("embed", help="embed passages that have no vector yet")
    e.add_argument("--batch", type=int, default=32)
    e.add_argument("--limit", type=int)
    e.add_argument("--source", action="append", help="only this source (repeatable); default: all, in config order")
    s = sub.add_parser("search", help="search the index")
    s.add_argument("query")
    s.add_argument("--product")
    s.add_argument("--release")
    s.add_argument("--kind")
    s.add_argument("--limit", type=int, default=8)
    s.add_argument("--keyword-only", action="store_true")
    sub.add_parser("stats", help="what the index holds")
    args = parser.parse_args(argv)

    config = LibraryConfig.load(args.config) if args.config else None
    index = _index_path(args, config)
    log = lambda msg: print(msg, file=sys.stderr, flush=True)  # noqa: E731

    if args.command in ("build", "embed"):
        if args.command == "build":
            if config is None:
                sys.exit("build needs --config")
            con = connect(index)
            started = time.time()
            stats = build_index(con, config.sources, only=set(args.source) if args.source else None, log=log,
                                redactor=config.redactor)
            print(json.dumps({**stats.as_dict(), "seconds": round(time.time() - started, 1)}))
        else:
            con = connect(index)
        if args.command == "embed" or args.embed:
            embedder = make_embedder(config.embedding if config else None)
            if embedder is None:
                sys.exit("no embedding configured")
            order = getattr(args, "source", None) or ([s.name for s in config.sources] if config else None)
            if order and config and not getattr(args, "source", None):
                listed = set(order)
                order += [r[0] for r in con.execute("SELECT DISTINCT source FROM docs") if r[0] not in listed]
            done = embed_missing(con, embedder, batch=getattr(args, "batch", 32),
                                 limit=getattr(args, "limit", None), sources=order, log=log)
            print(json.dumps({"embedded": done}))
        return 0

    embedder = None
    if args.command == "search" and not args.keyword_only:
        embedder = make_embedder(config.embedding if config else None)
    lib = Library(index, embedder=embedder)
    if args.command == "search":
        result = lib.search(args.query, product=args.product, release=args.release,
                            kind=args.kind, limit=args.limit)
    else:
        result = lib.sources()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

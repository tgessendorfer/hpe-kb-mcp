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

"""Offline tests for the local document library.

Every document here is invented. The fixtures only mimic the *shape* of the
archives the library reads (front matter, heading trees, an HPESC-style
index.json), never their content.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
import unittest
from pathlib import Path

from hpe_kb_mcp import docindex
from hpe_kb_mcp.docindex import (Library, LibraryConfig, Source, build_index, connect,
                                 embed_missing, fts_query, parse_frontmatter, split_markdown)


class FakeEmbedder:
    """Bag-of-words vectors: texts that share words point the same way."""

    name = "fake:bag-of-words"
    dim = 64

    def embed(self, texts, kind="passage"):
        out = []
        for text in texts:
            vec = [0.0] * self.dim
            for word in text.lower().split():
                word = word.strip(".,:;!?()[]`*#>")
                if word:
                    vec[int(hashlib.md5(word.encode()).hexdigest(), 16) % self.dim] += 1.0
            norm = math.sqrt(sum(x * x for x in vec)) or 1.0
            out.append([x / norm for x in vec])
        return out


MANUAL = """---
title: "Widget Pools"
docId: "zz00000001en_us"
release: "4.2.0"
document: "Example Product 4.2 Documentation"
url: "https://docs.example.com/widgets"
published: "December 2026"
---

# Widget Pools

A widget pool groups widgets so they can be scaled together.

## Creating a pool

Open Settings, choose Pools and press Add. Give the pool a name and a size.

```
# this heading-like line sits inside a code block
example-cli pool create --name blue
```

## Deleting a pool

Pools can only be removed when empty. The flag example.pool.forceDelete overrides that.
"""

NOTES = """# Field notes

## Gearbox tuning

Lowering the gearbox ratio makes the conveyor faster but louder.
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class FrontmatterAndChunking(unittest.TestCase):
    def test_frontmatter_is_split_and_unquoted(self):
        meta, body = parse_frontmatter(MANUAL)
        self.assertEqual(meta["docId"], "zz00000001en_us")
        self.assertEqual(meta["release"], "4.2.0")
        self.assertTrue(body.lstrip().startswith("# Widget Pools"))

    def test_no_frontmatter(self):
        meta, body = parse_frontmatter(NOTES)
        self.assertEqual(meta, {})
        self.assertEqual(body, NOTES)

    def test_sections_follow_headings_but_not_code(self):
        _, body = parse_frontmatter(MANUAL)
        chunks = split_markdown(body, minimum=0)
        sections = [s for s, _ in chunks]
        self.assertIn("Widget Pools > Creating a pool", sections)
        self.assertIn("Widget Pools > Deleting a pool", sections)
        self.assertFalse(any("heading-like" in s for s in sections))
        create = dict(chunks)["Widget Pools > Creating a pool"]
        self.assertIn("example-cli pool create", create)

    def test_long_section_is_split_and_short_one_folded(self):
        long = "# Big\n\n" + "\n\n".join(f"Paragraph {i} " + "word " * 60 for i in range(20))
        chunks = split_markdown(long, target=600, maximum=900)
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(t) <= 900 for _, t in chunks))
        tiny = "# A\n\n" + "text " * 100 + "\n\n## B\n\nshort"
        folded = split_markdown(tiny)
        self.assertEqual(len(folded), 1)
        self.assertIn("short", folded[0][1])

    def test_fts_query_drops_stopwords_and_quotes_terms(self):
        self.assertEqual(fts_query("How do I set example.pool.forceDelete?"),
                         '"set" OR "example.pool.forceDelete"')
        self.assertIsNone(fts_query("what is the"))


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.docs = self.root / "docs"
        write(self.docs / "pools.md", MANUAL)
        write(self.docs / "index.md", "# Contents\n\n- pools\n")
        write(self.root / "notes" / "gearbox.md", NOTES)
        write(self.root / "dev" / "next.md", "# Next release\n\n## Widget pools\n\nPools gain autoscaling.\n")
        self.sources = [
            Source(name="manual", root=self.docs, product="example-product", kind="documentation",
                   exclude=["index.md"]),
            Source(name="notes", root=self.root / "notes", product="example-notes", kind="field-notes"),
            Source(name="dev", root=self.root / "dev", product="example-product", release="5.0-dev",
                   default=False),
        ]
        self.index = self.root / "index.sqlite"
        self.con = connect(self.index)
        self.stats = build_index(self.con, self.sources)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def test_build_counts_and_excludes(self):
        self.assertEqual(self.stats.added, 3)
        paths = [r[0] for r in self.con.execute("SELECT path FROM docs")]
        self.assertFalse(any(p.endswith("index.md") for p in paths))

    def test_frontmatter_metadata_wins_over_source(self):
        row = self.con.execute("SELECT * FROM docs WHERE path LIKE '%pools.md'").fetchone()
        self.assertEqual(row["doc_id"], "zz00000001en_us")
        self.assertEqual(row["release"], "4.2.0")
        self.assertEqual(row["document"], "Example Product 4.2 Documentation")
        self.assertEqual(row["product"], "example-product")

    def test_rebuild_skips_unchanged_and_drops_removed(self):
        again = build_index(self.con, self.sources)
        self.assertEqual((again.added, again.unchanged), (0, 3))
        (self.root / "notes" / "gearbox.md").unlink()
        after = build_index(self.con, self.sources)
        self.assertEqual(after.removed, 1)
        lib = Library(self.index)
        self.assertEqual(lib.search("gearbox ratio")["results"], [])

    def test_changed_file_is_reindexed(self):
        path = self.root / "notes" / "gearbox.md"
        write(path, NOTES + "\n## Belt\n\nThe belt is checked weekly.\n")
        os.utime(path, (time.time() + 5, time.time() + 5))
        stats = build_index(self.con, self.sources)
        self.assertEqual(stats.added, 1)
        hits = Library(self.index).search("belt checked weekly")["results"]
        self.assertTrue(hits)

    def test_keyword_search_finds_exact_setting(self):
        result = Library(self.index).search("example.pool.forceDelete")
        self.assertEqual(result["mode"], "keyword")
        top = result["results"][0]
        # Short sections are folded into the passage before them.
        self.assertTrue(top["section"].startswith("Widget Pools"))
        self.assertEqual(top["doc_id"], "zz00000001en_us")
        self.assertEqual(top["url"], "https://docs.example.com/widgets")
        self.assertIn("forceDelete", top["snippet"])

    def test_filters_and_default_sources(self):
        lib = Library(self.index)
        everywhere = lib.search("widget pools autoscaling")["results"]
        self.assertFalse(any(h["release"] == "5.0-dev" for h in everywhere))
        dev = lib.search("widget pools autoscaling", release="5.0")["results"]
        self.assertTrue(dev and all(h["release"] == "5.0-dev" for h in dev))
        notes = lib.search("gearbox", product="notes")["results"]
        self.assertTrue(notes and all(h["product"] == "example-notes" for h in notes))
        self.assertEqual(lib.search("gearbox", kind="documentation")["results"], [])

    def test_read_returns_neighbours_and_links(self):
        lib = Library(self.index)
        hit = lib.search("example.pool.forceDelete")["results"][0]
        page = lib.read(hit["chunk_id"], neighbours=1)
        self.assertIn("forceDelete", page["text"])
        self.assertEqual(page["doc_id"], "zz00000001en_us")
        self.assertIsNotNone(page["previous_chunk_id"] or page["next_chunk_id"] or page["passages"])
        self.assertEqual(lib.read(999999)["error"], "not_found")

    def test_hybrid_search_with_vectors(self):
        embedder = FakeEmbedder()
        done = embed_missing(self.con, embedder)
        total = self.con.execute("SELECT count(*) FROM chunks").fetchone()[0]
        self.assertEqual(done, total)
        self.assertEqual(embed_missing(self.con, embedder), 0)       # nothing left
        lib = Library(self.index, embedder=embedder)
        result = lib.search("conveyor faster louder")
        self.assertEqual(result["mode"], "hybrid")
        self.assertEqual(result["results"][0]["product"], "example-notes")
        self.assertIn("meaning", result["results"][0]["matched"])
        # Default-off sources stay out of vector results too.
        self.assertFalse(any(h["release"] == "5.0-dev" for h in lib.search("autoscaling")["results"]))

    def test_hidden_source_does_not_exist_for_the_reader(self):
        embedder = FakeEmbedder()
        embed_missing(self.con, embedder)
        everyone = Library(self.index, embedder=embedder)
        secret = everyone.search("gearbox")["results"][0]["chunk_id"]
        guest = Library(self.index, embedder=embedder, hide_sources=["notes", "it's-not-there"])
        for question in ({}, {"product": "example-notes"}, {"kind": "field-notes"}):
            for text in ("gearbox", "conveyor faster louder"):       # by keyword and by meaning
                hits = guest.search(text, **question)["results"]
                self.assertFalse(any(h["product"] == "example-notes" for h in hits))
        self.assertEqual(guest.read(secret)["error"], "not_found")
        summary, full = guest.sources(), everyone.sources()
        self.assertEqual({s["source"] for s in summary["sources"]}, {"manual", "dev"})
        self.assertLess(summary["passages"], full["passages"])
        self.assertEqual(summary["passages"], summary["embedded_passages"])
        self.assertTrue(guest.search("example.pool.forceDelete")["results"])

    def test_hidden_source_stays_hidden_when_the_file_is_replaced(self):
        guest = Library(self.index, hide_sources=["notes"])
        guest.RECHECK_SECONDS = 0
        self.assertEqual(guest.search("gearbox")["results"], [])
        new = self.root / "new.sqlite"
        con = connect(new)
        build_index(con, self.sources)
        con.execute("PRAGMA journal_mode=DELETE")
        con.close()
        os.replace(new, self.index)
        self.assertEqual(guest.search("gearbox")["results"], [])
        self.assertTrue(guest.search("example.pool.forceDelete")["results"])

    def test_opt_in_source_needs_its_product(self):
        embedder = FakeEmbedder()
        embed_missing(self.con, embedder)
        guest = Library(self.index, embedder=embedder, opt_in_sources=["notes"])
        self.assertFalse(any(h["product"] == "example-notes" for h in guest.search("gearbox")["results"]))
        self.assertTrue(guest.search("gearbox", product="example-notes")["results"])

    def test_new_model_reembeds_everything(self):
        embed_missing(self.con, FakeEmbedder())
        other = FakeEmbedder()
        other.name = "fake:other"
        total = self.con.execute("SELECT count(*) FROM chunks").fetchone()[0]
        self.assertEqual(embed_missing(self.con, other), total)

    def test_sources_summary(self):
        summary = Library(self.index).sources()
        names = {s["source"] for s in summary["sources"]}
        self.assertEqual(names, {"manual", "notes", "dev"})
        dev = next(s for s in summary["sources"] if s["source"] == "dev")
        self.assertFalse(dev["searched_by_default"])
        self.assertEqual(summary["search_mode"], "keyword")

    def test_config_change_updates_metadata_without_reembedding(self):
        embed_missing(self.con, FakeEmbedder())
        vectors = self.con.execute("SELECT count(*) FROM vectors").fetchone()[0]
        self.sources[1].product = "renamed-notes"
        self.sources[1].default = False
        stats = build_index(self.con, self.sources)
        self.assertEqual((stats.added, stats.updated), (0, 1))
        row = self.con.execute("SELECT * FROM docs WHERE source = 'notes'").fetchone()
        self.assertEqual((row["product"], row["searched_by_default"]), ("renamed-notes", 0))
        self.assertEqual(self.con.execute("SELECT count(*) FROM vectors").fetchone()[0], vectors)

    def test_file_in_two_sources_belongs_to_the_first(self):
        overlapping = self.sources + [Source(name="again", root=self.root / "notes", product="dup")]
        build_index(self.con, overlapping)
        stats = build_index(self.con, overlapping)
        self.assertEqual(stats.added, 0)
        self.assertEqual(self.con.execute("SELECT count(*) FROM docs WHERE source = 'again'").fetchone()[0], 0)

    def test_exact_product_opens_a_source_kept_out_by_default(self):
        lib = Library(self.index)
        self.assertEqual(lib.search("autoscaling", product="example")["results"], [])
        self.assertEqual(lib.search("autoscaling", product="example-product")["results"][0]["release"], "5.0-dev")

    def test_other_embedding_model_falls_back_to_keywords(self):
        embed_missing(self.con, FakeEmbedder())
        other = FakeEmbedder()
        other.name = "fake:other"
        result = Library(self.index, embedder=other).search("gearbox ratio")
        self.assertEqual(result["mode"], "keyword")
        self.assertIn("search by meaning is off", result["note"])
        self.assertTrue(result["results"])

    def test_source_removed_from_config_is_dropped(self):
        stats = build_index(self.con, self.sources[:2])
        self.assertEqual(stats.removed, 1)


class HpescSource(unittest.TestCase):
    def test_reads_topics_and_single_files_from_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root / "Gadgets" / "zz1_manual" / "tree" / "index.md", "# Manual\n")
            write(root / "Gadgets" / "zz1_manual" / "tree" / "01-intro.md",
                  '---\ntitle: "Intro"\nurl: "https://support.example.com/zz1#intro"\n---\n# Intro\n\nGadgets hum.\n')
            write(root / "Gadgets" / "zz1_manual" / "zz1.md", "# whole document, not read\n")
            write(root / "Gadgets" / "zz1_manual" / "tree" / "02-setup" / "00-setup.md",
                  "# Setup\n\nGadgets need a nested chapter.\n")
            write(root / "Gadgets" / "zz1_manual" / "tree" / "02-setup" / "01-cables.md",
                  "# Cables\n\nUse the blue cable.\n")
            write(root / "Gadgets" / "zz2_notice" / "zz2.md", "# Notice\n\nGadget firmware 3.1.4 recalled.\n")
            index = {"documents": [
                {"collection": "Gadgets", "docId": "zz1", "title": "Gadget Manual v3.1",
                 "doc_type": "User Guide", "date": "2026-12-01", "url": "https://support.example.com/zz1",
                 "single_md": "Gadgets/zz1_manual/zz1.md", "tree_index": "Gadgets/zz1_manual/tree/index.md"},
                {"collection": "Gadgets", "docId": "zz2", "title": "Customer Notice: firmware",
                 "doc_type": "Customer Notice", "date": "2026-11-01", "url": "https://support.example.com/zz2",
                 "single_md": "Gadgets/zz2_notice/zz2.md", "tree_index": ""},
                {"collection": "Gadgets", "docId": "zz3", "title": "Gone", "missing": True},
            ]}
            write(root / "index.json", json.dumps(index))
            source = Source(name="hpesc", root=root, type="hpesc", product_map={"Gadgets": "gadget"})
            con = connect(root / "i.sqlite")
            stats = build_index(con, [source])
            self.assertEqual(stats.added, 4)
            rows = {r["doc_id"]: r for r in con.execute("SELECT * FROM docs")}
            self.assertEqual(rows["zz1"]["product"], "gadget")
            self.assertEqual(rows["zz1"]["kind"], "user-guide")
            self.assertEqual(rows["zz1"]["release"], "3.1")
            self.assertEqual(rows["zz1"]["document"], "Gadget Manual v3.1")
            intro = con.execute("SELECT url FROM docs WHERE path LIKE '%01-intro.md'").fetchone()
            self.assertEqual(intro["url"], "https://support.example.com/zz1#intro")
            self.assertEqual(rows["zz2"]["kind"], "customer-notice")
            paths = [r["path"] for r in con.execute("SELECT path FROM docs WHERE doc_id = 'zz1' ORDER BY path")]
            self.assertEqual([Path(p).name for p in paths], ["01-intro.md", "00-setup.md", "01-cables.md"])
            con.close()


class ConfigTests(unittest.TestCase):
    def test_load_and_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            path.write_text(json.dumps({"index": "~/x.sqlite", "sources": [
                {"name": "a", "root": "~/a", "product": "p", "default": False}]}))
            cfg = LibraryConfig.load(path)
            self.assertEqual(cfg.sources[0].root, Path(os.path.expanduser("~/a")))
            self.assertFalse(cfg.sources[0].default)
            self.assertEqual(cfg.index, Path(os.path.expanduser("~/x.sqlite")))
            path.write_text(json.dumps({"sources": [{"name": "a", "root": "/a", "colour": "red"}]}))
            with self.assertRaises(ValueError):
                LibraryConfig.load(path)
            path.write_text(json.dumps({"sources": [{"name": "a", "root": "/a"}, {"name": "a", "root": "/b"}]}))
            with self.assertRaises(ValueError):
                LibraryConfig.load(path)


class Redaction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name) / "notes"
        root.mkdir()
        (root / "visit.md").write_text("# Visit at Acme Widgets\n\nAcme widgets asked about the gearbox. "
                                       "Contact: Jane Roe.\n\n" + "Gearbox ratio notes. " * 20)
        (root / "plain.md").write_text("# Plain\n\n" + "Nothing to hide about the flywheel. " * 20)
        self.sources = [Source(name="notes", root=root, product="lab")]
        self.index = Path(self.tmp.name) / "i.sqlite"
        self.con = docindex.connect(self.index)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def test_names_never_reach_the_index_or_an_answer(self):
        redact = docindex.Redactor(["Acme Widgets", "Jane Roe"])
        build_index(self.con, self.sources, redactor=redact)
        stored = " ".join(r[0] + (r[1] or "") for r in self.con.execute("SELECT text, title FROM chunks"))
        self.assertNotIn("acme", stored.lower())
        self.assertNotIn("Jane", stored)
        self.assertIn("[customer]", stored)
        hit = Library(self.index, redactor=redact).search("gearbox", product="lab")["results"][0]
        self.assertNotIn("acme", json.dumps(hit).lower())

    def test_output_is_redacted_for_an_index_built_without_the_list(self):
        build_index(self.con, self.sources)
        result = Library(self.index, redactor=docindex.Redactor(["Jane Roe"])).search("contact", product="lab")
        self.assertNotIn("Jane Roe", json.dumps(result))

    def test_new_list_rereads_but_keeps_unchanged_vectors(self):
        build_index(self.con, self.sources)
        embed_missing(self.con, FakeEmbedder())
        plain_ids = {r[0] for r in self.con.execute(
            "SELECT c.id FROM chunks c JOIN docs d ON d.path = c.doc_path WHERE d.path LIKE '%plain.md'")}
        build_index(self.con, self.sources, redactor=docindex.Redactor(["Jane Roe"]))
        kept = {r[0] for r in self.con.execute("SELECT chunk_id FROM vectors")}
        self.assertTrue(plain_ids <= kept)
        self.assertNotIn("Jane Roe", " ".join(r[0] for r in self.con.execute("SELECT text FROM chunks")))

    def test_changed_file_keeps_vectors_of_unchanged_passages(self):
        doc = self.sources[0].root / "long.md"
        doc.write_text("# Long\n\n## One\n\n" + "The first part. " * 60 + "\n\n## Two\n\n" + "It costs USD 500. " * 60)
        build_index(self.con, self.sources)
        embed_missing(self.con, FakeEmbedder())
        build_index(self.con, self.sources, redactor=docindex.Redactor(amounts=True))
        rows = self.con.execute("SELECT c.text, v.chunk_id FROM chunks c LEFT JOIN vectors v ON v.chunk_id = c.id"
                                " WHERE c.doc_path = ?", (str(doc),)).fetchall()
        self.assertTrue(any(r[1] for r in rows))
        for text, vector in rows:
            self.assertEqual(vector is None, docindex.AMOUNT_REPLACEMENT in text)

    def test_terms_file_and_comments(self):
        f = Path(self.tmp.name) / "terms.txt"
        f.write_text("# customers\nAcme Widgets\n\n")
        redact = docindex.Redactor.from_config({"redact_terms_file": str(f), "redact": ["Jane Roe"]})
        self.assertEqual(redact("Acme Widgets and jane roe, not acmewidgets"),
                         "[customer] and [customer], not acmewidgets")


    def test_amounts_of_money(self):
        redact = docindex.Redactor.from_config({"redact_amounts": True})
        gone = docindex.AMOUNT_REPLACEMENT
        for text in ("USD 1,234", "$2,222", "$ 100K", "US$ 250", "11.00 EUR", "12.34 €", "€8", "GBP 12", "7700 $", "42$",
                     "$100-150", "$200–2,000", "$1.5M", "$1B", "1,234.00 USD", "$0.12", "$1.2 million"):
            self.assertEqual(redact(f"it is {text}, here"), f"it is {gone}, here", text)
        self.assertEqual(redact("$9/month"), f"{gone}/month")
        self.assertEqual(redact("$2,222/socket/year list"), f"{gone}/socket/year list")
        self.assertEqual(redact("list price 12,345.00 today"), f"list price {gone} today")
        for text in ("10 Gbps NICs", 'echo "$1" "$2"', "awk '{print $3}'", "costs ${PRICE}", "9.1.2 on 3 sockets",
                     "port 8443, 1,024 MB", "EUROPE 2026", r"s/(\d+)/\$1/", "price per socket for 3 years", "passwd $6$rounds=656000$abc", 'ID is "$24f67856-f050"',
                     "bash-5.1$ virsh list", "vault-0 8200 $ kubectl exec"):
            self.assertEqual(redact(text), text)
        # Sums without a currency count only in a line about prices; counts, sizes, dates and releases stay.
        self.assertEqual(redact(r"is \$2,222 per year"), f"is {gone} per year")
        self.assertEqual(redact("Enterprise 5,678 per socket, 3,000+ integrations"), f"Enterprise {gone} per socket, 3,000+ integrations")
        self.assertEqual(redact("$2,345 list (part one 1,234 + part two 1,111; once)"), f"{gone} list (part one {gone} + part two {gone}; once)")
        self.assertEqual(redact("$1,234, Enterprise 5,678, VME 321"), f"{gone}, Enterprise {gone}, VME {gone}")
        self.assertEqual(redact("$77.00 = 44.25 + 32.75, Ubuntu 24.04, 05.10. at 0.25 GB"),
                         f"{gone} = {gone} + {gone}, Ubuntu 24.04, 05.10. at 0.25 GB")
        self.assertEqual(redact("the price is USD $\n        5678 per socket per year"), f"the price is {gone} per socket per year")
        self.assertEqual(redact("64 cores per socket, 2 per socket"), "64 cores per socket, 2 per socket")
        self.assertEqual(redact("5,000 files\nprice list"), "5,000 files\nprice list")
        self.assertNotEqual(redact.fingerprint, "")
        self.assertFalse(docindex.Redactor())


class ReleasePattern(unittest.TestCase):
    def test_release_from_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Guide.HTML.10.10_en_us").mkdir()
            (root / "Guide.HTML.10.10_en_us" / "g.md").write_text("# G\n\ntext")
            (root / "plain.md").write_text("# P\n\ntext")
            src = Source(name="s", root=root, release_pattern=r"\.HTML\.(\d+\.\d+)_", release="1.0")
            got = {f.path.name: f.meta["release"] for f in docindex.iter_source_files(src)}
            self.assertEqual(got, {"g.md": "10.10", "plain.md": "1.0"})


class Versions(unittest.TestCase):
    def test_release_matches_whole_parts(self):
        self.assertTrue(docindex.release_matches("9.1.2", "9.1"))
        self.assertTrue(docindex.release_matches("9.2-dev", "9.2"))
        self.assertFalse(docindex.release_matches("8.0.10", "8.0.1"))
        self.assertFalse(docindex.release_matches(None, "9.1"))

    def test_release_from_title(self):
        self.assertEqual(docindex.release_from_title("Gadget Guide v10.0_U1"), "10.0")
        self.assertEqual(docindex.release_from_title("Gadget Enterprisev9.1.2 Release Notes"), "9.1.2")
        self.assertEqual(docindex.release_from_title("Gadget 4.2.1 notes"), "4.2.1")
        self.assertIsNone(docindex.release_from_title("Install on Ubuntu 24.04"))
        self.assertIsNone(docindex.release_from_title("Address 192.168.0.1"))


class PureVectorFallback(unittest.TestCase):
    """The vector table works without numpy too (small libraries, CI)."""

    def test_pack_roundtrip(self):
        vec = [0.5, -0.25, 0.125]
        self.assertEqual(docindex.unpack_vector(docindex.pack_vector(vec)), vec)


if __name__ == "__main__":
    unittest.main()

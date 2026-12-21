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

"""Offline tests for what the server advertises over MCP. These guard the two
things a Morpheus appliance reads and that nothing else would catch: the tool
annotations, and the version in the `initialize` response."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hpe_kb_mcp import __version__, library as library_module
from hpe_kb_mcp import server
from hpe_kb_mcp.docindex import Source, build_index, connect
from hpe_kb_mcp.server import mcp

EXPECTED_TOOLS = {"get_hpe_document", "list_hpe_document_topics",
                  "search_hpe_kb", "find_hpe_document", "get_latest_morpheus_release",
                  "search_docs", "read_doc_passage", "list_doc_library"}


def tools():
    return asyncio.run(mcp.list_tools())


class ServerSurfaceTests(unittest.TestCase):

    def test_advertises_every_tool(self):
        self.assertEqual({t.name for t in tools()}, EXPECTED_TOOLS)

    def test_every_tool_is_annotated_read_only(self):
        """Morpheus refuses to run an external tool that does not declare this,
        and a tool added without it would fail only on the appliance."""
        for tool in tools():
            with self.subTest(tool=tool.name):
                self.assertIsNotNone(tool.annotations,
                                     f"{tool.name} declares no annotations")
                self.assertIs(tool.annotations.read_only_hint, True)
                self.assertIs(tool.annotations.open_world_hint, True)

    def test_every_tool_has_a_description(self):
        """The description is what an agent picks the tool from - Morpheus shows
        it in `search_external_tools` rather than the prompt."""
        for tool in tools():
            with self.subTest(tool=tool.name):
                self.assertTrue((tool.description or "").strip())

    def test_reports_a_version(self):
        self.assertTrue(__version__)
        self.assertEqual(mcp.version, __version__)


class LibraryToolTests(unittest.TestCase):
    """The library tools answer with data, never an exception, configured or not."""

    def setUp(self):
        library_module.reset()
        self.addCleanup(library_module.reset)

    def test_without_a_library(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HPE_DOCS_INDEX", None)
            self.assertEqual(server.search_docs("anything")["error"], "no_library")
            self.assertEqual(server.list_doc_library()["error"], "no_library")
            self.assertEqual(server.read_doc_passage(1)["error"], "no_library")

    def test_with_a_library(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "a.md").write_text(
                "# Gizmo\n\n## Calibration\n\nTurn the gizmo dial to seven before calibration.\n")
            con = connect(root / "i.sqlite")
            build_index(con, [Source(name="s", root=root / "docs", product="gizmo")])
            con.close()
            with mock.patch.dict(os.environ, {"HPE_DOCS_INDEX": str(root / "i.sqlite")}):
                os.environ.pop("HPE_DOCS_CONFIG", None)
                found = server.search_docs("gizmo dial calibration")
                self.assertEqual(found["mode"], "keyword")
                hit = found["results"][0]
                self.assertEqual(hit["product"], "gizmo")
                page = server.read_doc_passage(hit["chunk_id"])
                self.assertIn("dial to seven", page["text"])
                self.assertEqual(server.list_doc_library()["passages"], 1)
                library_module.reset()


if __name__ == "__main__":
    unittest.main()

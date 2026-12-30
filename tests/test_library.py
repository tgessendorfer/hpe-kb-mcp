"""The server's handle on the library: what one audience may not see stays hidden."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hpe_kb_mcp import library as handle
from hpe_kb_mcp.docindex import Source, build_index, connect


class HiddenSources(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for name, text in (("open", "# Pools\n\nA widget pool."), ("internal", "# Plans\n\nA gearbox plan.")):
            (root / name).mkdir()
            (root / name / "a.md").write_text(text, encoding="utf-8")
        self.index, self.config = root / "index.sqlite", root / "server.json"
        con = connect(self.index)
        build_index(con, [Source(name=n, root=root / n, product=n) for n in ("open", "internal")])
        con.close()
        handle.reset()

    def tearDown(self):
        handle.reset()
        self.tmp.cleanup()

    def serve(self, config):
        self.config.write_text(json.dumps(config), encoding="utf-8")
        with mock.patch.dict(os.environ, HPE_DOCS_INDEX=str(self.index), HPE_DOCS_CONFIG=str(self.config)):
            return handle.library()

    def test_configured_source_is_hidden(self):
        lib = self.serve({"hide_sources": ["internal"]})
        self.assertEqual(lib.search("gearbox plan")["results"], [])
        self.assertTrue(lib.search("widget pool")["results"])

    def test_without_the_setting_everything_is_served(self):
        self.assertTrue(self.serve({}).search("gearbox plan")["results"])

    def test_a_list_that_cannot_be_read_serves_nothing(self):
        for wrong in ("internal", [""], [1], {"internal": True}, None):
            handle.reset()
            self.assertIsNone(self.serve({"hide_sources": wrong}), wrong)
            self.assertEqual(handle.library_status()["error"], "library_config")


if __name__ == "__main__":
    unittest.main()

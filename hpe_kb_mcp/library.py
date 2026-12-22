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

"""The server's handle on the local document library.

Configured by two environment variables:

``HPE_DOCS_INDEX``
    Path of the index file built with ``python -m hpe_kb_mcp.docindex build``.
``HPE_DOCS_CONFIG``
    Optional: the library configuration the index was built from. Only its
    ``embedding`` block is used here, to embed questions with the same model
    as the passages. Without it, or without the ``vector`` extra installed,
    search falls back to keywords and says so.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

from .docindex import Library, Redactor

_lock = threading.Lock()
_library: Library | None = None
_status: dict = {}


def library() -> Library | None:
    """The configured library, created on first use; ``None`` if there is none."""
    global _library, _status
    with _lock:
        if _library is not None:
            return _library
        index = os.environ.get("HPE_DOCS_INDEX")
        if not index:
            _status = {"error": "no_library",
                       "detail": "This server has no local document library (HPE_DOCS_INDEX)."}
            return None
        path = Path(os.path.expanduser(index))
        if not path.is_file():
            _status = {"error": "no_library", "detail": f"Index file not found: {path}"}
            return None
        embedder, note, raw = None, None, {}
        config_path = os.environ.get("HPE_DOCS_CONFIG")
        if config_path:
            # A configured list of names to redact must load, or nothing is served.
            try:
                with open(os.path.expanduser(config_path), encoding="utf-8") as fh:
                    raw = json.load(fh)
                redactor = Redactor.from_config(raw)
            except (OSError, ValueError) as exc:
                _status = {"error": "library_config",
                           "detail": f"Library configuration unreadable: {type(exc).__name__}: {exc}"}
                return None
            try:
                from .embed import make_embedder
                embedder = make_embedder(raw.get("embedding"))
            except Exception as exc:              # noqa: BLE001 - keyword search still works
                note = f"search by meaning unavailable: {type(exc).__name__}: {exc}"
                print(note, file=sys.stderr)
        else:
            redactor = Redactor()
        _library = Library(path, embedder=embedder, redactor=redactor)
        _status = {"note": note} if note else {}
        return _library


def library_status() -> dict:
    return dict(_status) or {"error": "no_library", "detail": "No local document library configured."}


def reset() -> None:
    """Forget the library; tests use this between cases."""
    global _library, _status
    with _lock:
        if _library is not None and _library._con is not None:
            _library._con.close()
        _library = None
        _status = {}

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

"""MCP server exposing the HPE Support Center knowledgebase.

Registered under *Tools > AI Services > MCP Servers* in HPE Morpheus and
attached to an Agent alongside the built-in Morpheus server, this gives the
agent something neither a model's own web search nor its web fetch can do:
read the actual text of an HPE document.
"""

from __future__ import annotations

import argparse
import os

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import __version__
from .catalog import KINDS, PRODUCTS, find_documents, load_catalog
from .client import AuthenticationRequired, HpeKbClient, HpeKbError, normalise_doc_id
from .library import library, library_status
from .releases import latest_release

# Every tool here only reads. Morpheus agents in read-only mode refuse to execute
# an external tool that does not say so - the tool loads, then fails at call time
# with "Write operations are disabled for this agent" - so declare it explicitly.
# `open_world_hint` because these reach support.hpe.com rather than a closed set.
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

mcp = MCPServer(
    name="hpe-kb",
    version=__version__,
    instructions=(
        "Reads documents from the HPE Support Center knowledgebase and, when a "
        "local document library is configured, searches it.\n\n"
        "For any question about how an HPE product works - HPE Morpheus Software "
        "(Enterprise, VM Essentials, HVM, Central), its REST API and CLI, Zerto, "
        "OpsRamp, CloudOps, SDN - start with search_docs: it searches product "
        "documentation, release notes, KB articles, API references and field notes "
        "by meaning and by keyword, in any language. Read more around a hit with "
        "read_doc_passage. Cite the document name, then its doc_id and url.\n\n"
        "Use these tools instead of fetching support.hpe.com URLs directly: the "
        "docDisplay viewer is JavaScript-rendered, so a plain web fetch of one of "
        "those URLs returns an empty page with no document text.\n\n"
        "A good pattern for questions about HPE products: find the document id with "
        "find_hpe_document (a local catalog of HPE documents, if one is configured), "
        "then read it with get_hpe_document. When the catalog has no match or none is "
        "configured, find the docId with one narrow web search on support.hpe.com. For what is actually installed on the appliance, use the "
        "Morpheus tools - this server only knows what HPE has published."
    ),
)

_client: HpeKbClient | None = None


def client() -> HpeKbClient:
    global _client
    if _client is None:
        _client = HpeKbClient(
            session_cookie=os.environ.get("HPE_SESSION_COOKIE") or None,
            cache_ttl_seconds=float(os.environ.get("HPE_KB_CACHE_TTL", "900")),
            min_request_interval_seconds=float(os.environ.get("HPE_KB_MIN_INTERVAL", "0.5")),
        )
    return _client


@mcp.tool(annotations=READ_ONLY)
def get_hpe_document(
    document: str,
    page: str | None = None,
    include_all_topics: bool = False,
    max_chars: int = 40000,
) -> dict:
    """Read the full text of an HPE Support Center document.

    Use this for any support.hpe.com document - release notes, advisories,
    customer notices, product documentation. Fetching a
    `support.hpe.com/hpesc/public/docDisplay?docId=...` URL with a normal web
    fetch returns an empty JavaScript shell with no document text; this tool
    reads the API underneath it and returns the real content.

    `document` accepts either a bare document id (`dp00008463en_us`) or any
    URL containing one, so a link pasted from a browser works as-is.

    Large documents are split into topics. Called without `page`, this returns
    the topic list so you can pick one; call it again with that topic's `page`
    value to read it, or pass `include_all_topics=true` to read the whole
    document at once.
    """
    try:
        doc = client().get_document(document, page=page,
                                    include_all_topics=include_all_topics,
                                    max_chars=max_chars)
    except AuthenticationRequired as exc:
        return {"error": "authentication_required", "detail": str(exc)}
    except (HpeKbError, ValueError) as exc:
        return {"error": "unavailable", "detail": str(exc)}

    result = {
        "doc_id": doc.doc_id,
        "title": doc.title,
        "url": doc.source_url,
        "multi_page": doc.multi_page,
        "truncated": doc.truncated,
        "text": doc.text,
    }
    if doc.multi_page and not doc.text:
        result["topics"] = [t.as_dict() for t in doc.topics]
        result["note"] = ("This document is split into topics and only its front matter "
                          "is on the main page. Call this tool again with one of the "
                          "`page` values above, or include_all_topics=true.")
    return result


@mcp.tool(annotations=READ_ONLY)
def list_hpe_document_topics(document: str) -> dict:
    """List the topics (table of contents) of an HPE document.

    Cheaper than reading a whole document when you only need one section -
    "Fixes" or "New features" of a release notes document, for instance.
    Accepts a document id or a URL containing one.
    """
    try:
        doc_id = normalise_doc_id(document)
        topics = client().get_topics(doc_id)
    except AuthenticationRequired as exc:
        return {"error": "authentication_required", "detail": str(exc)}
    except (HpeKbError, ValueError) as exc:
        return {"error": "unavailable", "detail": str(exc)}
    return {
        "doc_id": doc_id,
        "url": client().viewer_url(doc_id),
        "topics": [t.as_dict() for t in topics],
    }


@mcp.tool(annotations=READ_ONLY)
def search_hpe_kb(query: str, max_results: int = 10) -> dict:
    """Search the HPE Support Center knowledgebase by keyword.

    Requires a signed-in HPE account: HPE serves documents anonymously but
    gates search behind a login. If this returns `authentication_required`,
    run one narrow web search restricted to support.hpe.com only to find the
    `docId=...` (search results carry it), then read the document with
    `get_hpe_document`. Do not web-fetch support.hpe.com pages: the viewer
    returns navigation, not document text. For one section, call
    `list_hpe_document_topics` first and read only that topic.
    """
    try:
        results = client().search(query, max_results=max_results)
    except AuthenticationRequired as exc:
        return {
            "error": "authentication_required",
            "detail": str(exc),
            "suggestion": ("Run one narrow web search restricted to support.hpe.com to find "
                           "the docId, then call get_hpe_document with it. Do not web-fetch "
                           "support.hpe.com pages; they return navigation, not the document."),
        }
    except (HpeKbError, ValueError) as exc:
        return {"error": "unavailable", "detail": str(exc)}
    return {"query": query, "results": results}


@mcp.tool(annotations=READ_ONLY)
def find_hpe_document(
    query: str = "",
    product: str | None = None,
    kind: str | None = None,
    max_results: int = 15,
) -> dict:
    """Find HPE documents by title, without a login or web search.

    Searches the local document catalog this server was configured with -
    typically the HPE Support Center documents for HPE Morpheus Software
    (Enterprise, Advanced, VM Essentials, HVM, Central): release notes,
    documentation sets, reference architectures and guides, advisories,
    notices, security bulletins and knowledge articles. Every word of `query`
    must appear in the title (word prefixes match, so "9.1" finds "9.1.0").
    Newest first.

    `product`: enterprise, advanced, vm-essentials, cloudops (older Morpheus
    knowledge articles). `kind`: release-notes, documentation, guide, advisory,
    notice, bulletin, kb-article.

    Each hit has a `doc_id`; read it with `get_hpe_document`. The catalog is a
    snapshot (see `snapshot`), so a document published after it is missing:
    only then run one narrow web search on support.hpe.com for its docId.
    """
    if product and product not in PRODUCTS:
        return {"error": "invalid_argument",
                "detail": f"product must be one of {', '.join(PRODUCTS)}"}
    if kind and kind not in KINDS:
        return {"error": "invalid_argument",
                "detail": f"kind must be one of {', '.join(KINDS)}"}
    try:
        catalog = load_catalog()
    except (OSError, ValueError) as exc:
        return {"error": "unavailable", "detail": str(exc)}
    if catalog is None:
        return {"error": "no_catalog",
                "detail": "This server has no document catalog configured (HPE_KB_CATALOG).",
                "suggestion": ("Run one narrow web search restricted to support.hpe.com to find "
                               "the docId, then call get_hpe_document with it.")}
    hits = find_documents(catalog, query, product=product, kind=kind,
                          max_results=min(max(max_results, 1), 50))
    return {
        "query": query,
        "snapshot": catalog.get("snapshot"),
        "results": [dict(doc, url=client().viewer_url(doc["doc_id"])) for doc in hits],
        "note": ("Catalog snapshot; read a hit with get_hpe_document. No hit: try fewer "
                 "or other words before a web search."),
    }


@mcp.tool(annotations=READ_ONLY)
def get_latest_morpheus_release(product: str = "morpheus-enterprise") -> dict:
    """Report the newest HPE Morpheus release this server knows about.

    Compares the release-notes documents in the server's configured list and
    returns the highest version, with its publication month and document link.

    Important: this reflects the documents the server has been told about, not
    a live query of everything HPE has published - HPE has no anonymous search
    API. Only if you have a concrete reason to think a newer release exists,
    run one narrow web search restricted to support.hpe.com for its release
    notes `docId` and read them with `get_hpe_document` - do not web-fetch HPE
    pages. The appliance's own build version comes from the Morpheus tools,
    not this one.

    `product` is `morpheus-enterprise`, `morpheus-advanced` or
    `morpheus-vm-essentials`.
    """
    newest, known, problems = latest_release(client(), product)
    if not newest:
        return {
            "error": "unavailable",
            "detail": f"No release notes documents could be read for {product}.",
            "problems": problems,
        }
    return {
        "product": product,
        "latest": newest.as_dict(),
        "known_releases": [r.as_dict() for r in known],
        "problems": problems,
        "caveat": ("Reflects this server's configured document list, not a live search "
                   "of the HPE catalog."),
    }


# --------------------------------------------------------------------------
# Local document library (HPE_DOCS_INDEX)
# --------------------------------------------------------------------------

@mcp.tool(annotations=READ_ONLY)
def search_docs(
    query: str,
    product: str | None = None,
    release: str | None = None,
    kind: str | None = None,
    limit: int = 8,
) -> dict:
    """Search the local HPE documentation library by meaning and by keyword.

    Use this first for questions about HPE Morpheus Software (Enterprise,
    VM Essentials, HVM, Morpheus Central), the Morpheus REST API and CLI,
    Zerto, OpsRamp, CloudOps, SDN and integrations: how a feature works, which
    setting or endpoint to use, what changed in a release, known issues and
    fixes. Ask in plain words, in English or German; exact terms such as a
    setting name, an error message or an API path work too.

    Filters are optional and match loosely: `product` (e.g. morpheus,
    morpheus-api, vm-essentials, hvm, zerto, opsramp, morpheus-central, sdn),
    `release` (a prefix: "9.1" matches 9.1.0 and 9.1.2), `kind` (e.g.
    documentation, release-notes, api-reference, field-notes, advisory).
    Without `release`, documentation for releases still in development and
    older releases is left out; name the release to include it.

    Each result has a snippet and a `chunk_id`; read the full passage and the
    text around it with read_doc_passage. Call list_doc_library to see what
    the library holds. Cite the `document` name first, then `doc_id` and `url`.
    """
    lib = library()
    if lib is None:
        return library_status()
    try:
        return lib.search(query, product=product, release=release, kind=kind, limit=limit)
    except Exception as exc:                      # noqa: BLE001 - errors are data for the model
        return {"error": "unavailable", "detail": f"{type(exc).__name__}: {exc}"}


@mcp.tool(annotations=READ_ONLY)
def read_doc_passage(chunk_id: int, neighbours: int = 1, max_chars: int = 16000) -> dict:
    """Read a passage found by search_docs, with the passages around it.

    `neighbours` passages before and after are included (0-10, default 1);
    follow `previous_chunk_id` / `next_chunk_id` to keep reading the same
    document. The answer names the document, release, doc_id and url to cite.
    """
    lib = library()
    if lib is None:
        return library_status()
    try:
        return lib.read(chunk_id, neighbours=neighbours, max_chars=max_chars)
    except Exception as exc:                      # noqa: BLE001
        return {"error": "unavailable", "detail": f"{type(exc).__name__}: {exc}"}


@mcp.tool(annotations=READ_ONLY)
def list_doc_library() -> dict:
    """List what the local documentation library holds.

    Products, releases, kinds of document and how many documents each source
    has, when the library was last built, and whether search by meaning is
    available. Use it to pick `product` and `release` filters for search_docs.
    """
    lib = library()
    if lib is None:
        return library_status()
    try:
        return lib.sources()
    except Exception as exc:                      # noqa: BLE001
        return {"error": "unavailable", "detail": f"{type(exc).__name__}: {exc}"}


def main() -> None:
    parser = argparse.ArgumentParser(description="HPE knowledgebase MCP server")
    parser.add_argument("--transport", choices=["streamable-http", "sse", "stdio"],
                        default=os.environ.get("HPE_KB_TRANSPORT", "streamable-http"),
                        help="stdio for local testing; streamable-http for Morpheus")
    parser.add_argument("--host", default=os.environ.get("HPE_KB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("HPE_KB_PORT", "8081")))
    parser.add_argument("--path", default=os.environ.get("HPE_KB_PATH", "/mcp"),
                        help="HTTP path the MCP endpoint is served on")
    parser.add_argument("--stateless", action="store_true",
                        help="Serve without server-side sessions. Try this if the "
                             "Morpheus MCP client fails to keep a session.")
    parser.add_argument("--allowed-host", action="append", default=[], metavar="HOST",
                        help="Turn on DNS-rebinding protection and allow this Host "
                             "header (repeatable, e.g. kb.example.com:8081). Off by "
                             "default, which accepts any Host.")
    args = parser.parse_args()

    # Load the library and its embedding model now, so the first question does
    # not pay for it.
    library()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return

    security = None
    if args.allowed_host:
        from mcp.server.transport_security import TransportSecuritySettings
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=args.allowed_host)

    mcp.run(transport=args.transport, host=args.host, port=args.port,
            streamable_http_path=args.path, stateless_http=args.stateless,
            transport_security=security)


if __name__ == "__main__":
    main()

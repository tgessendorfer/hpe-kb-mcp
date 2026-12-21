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

"""Text embeddings for the document library.

Two providers, chosen by the ``embedding`` block of the library configuration:

``onnx``
    A sentence-embedding model exported to ONNX, run in-process with
    ``onnxruntime`` and ``tokenizers`` (install the ``vector`` extra). Nothing
    leaves the machine and nothing is billed. ``model_dir`` holds
    ``tokenizer.json`` and an ``.onnx`` file (``onnx/model_quantized.onnx`` is
    preferred). The E5 family wants ``query: `` / ``passage: `` prefixes, which
    are the defaults; set ``query_prefix`` and ``passage_prefix`` to ``""`` for
    models that do not.

``openai``
    Any OpenAI-compatible ``/embeddings`` endpoint - Ollama, LiteLLM, a hosted
    API. ``url`` is the base URL (``http://ollama:11434/v1``), ``model`` the
    model name, ``api_key_env`` the name of an environment variable that holds
    the key, if one is needed. The key itself never goes in the configuration.

The same provider must embed the passages and the queries: vectors of two
models are not comparable, so the index records the model name and re-embeds
everything when it changes.
"""

from __future__ import annotations

import json
import math
import os
import urllib.request
from pathlib import Path


def make_embedder(config: dict | None):
    """Build the configured embedder, or ``None`` when none is configured."""
    if not config:
        return None
    provider = (config.get("provider") or "").lower()
    if provider == "onnx":
        return OnnxEmbedder(
            model_dir=os.path.expanduser(config["model_dir"]),
            max_tokens=int(config.get("max_tokens", 512)),
            query_prefix=config.get("query_prefix", "query: "),
            passage_prefix=config.get("passage_prefix", "passage: "),
            threads=config.get("threads"),
        )
    if provider == "openai":
        return OpenAiEmbedder(
            url=config["url"], model=config["model"],
            api_key=os.environ.get(config["api_key_env"]) if config.get("api_key_env") else None,
            query_prefix=config.get("query_prefix", ""),
            passage_prefix=config.get("passage_prefix", ""),
            timeout=float(config.get("timeout", 60)),
        )
    raise ValueError(f"unknown embedding provider {provider!r} (use 'onnx' or 'openai')")


def _normalise(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


class OnnxEmbedder:
    def __init__(self, model_dir: str, *, max_tokens: int = 512, query_prefix: str = "query: ",
                 passage_prefix: str = "passage: ", threads: int | None = None):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        root = Path(model_dir)
        candidates = [root / "onnx" / "model_quantized.onnx", root / "model_quantized.onnx",
                      root / "onnx" / "model.onnx", root / "model.onnx"]
        model = next((p for p in candidates if p.is_file()), None) or next(iter(sorted(root.rglob("*.onnx"))), None)
        if model is None:
            raise FileNotFoundError(f"no .onnx model under {root}")
        self.name = f"onnx:{root.name}:{model.name}"
        self._np = np
        self.tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=max_tokens)
        pad_token = "<pad>" if self.tokenizer.token_to_id("<pad>") is not None else "[PAD]"
        pad_id = self.tokenizer.token_to_id(pad_token) or 0
        self.tokenizer.enable_padding(pad_id=pad_id, pad_token=pad_token)
        options = ort.SessionOptions()
        options.intra_op_num_threads = int(threads or os.cpu_count() or 1)
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.session.get_inputs()}
        self.prefix = {"query": query_prefix, "passage": passage_prefix}

    def embed(self, texts: list[str], kind: str = "passage"):
        np = self._np
        encoded = self.tokenizer.encode_batch([self.prefix.get(kind, "") + t for t in texts])
        ids = np.array([e.ids for e in encoded], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        hidden = self.session.run(None, feed)[0]               # (batch, tokens, dim)
        weights = mask[..., None].astype(np.float32)
        pooled = (hidden * weights).sum(axis=1) / np.clip(weights.sum(axis=1), 1e-9, None)
        pooled /= np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12, None)
        return pooled.astype(np.float32)


class OpenAiEmbedder:
    def __init__(self, url: str, model: str, *, api_key: str | None = None, query_prefix: str = "",
                 passage_prefix: str = "", timeout: float = 60.0):
        self.url = url.rstrip("/") + "/embeddings"
        self.model = model
        self.name = f"openai:{model}"
        self.api_key = api_key
        self.timeout = timeout
        self.prefix = {"query": query_prefix, "passage": passage_prefix}

    def embed(self, texts: list[str], kind: str = "passage") -> list[list[float]]:
        body = json.dumps({"model": self.model,
                           "input": [self.prefix.get(kind, "") + t for t in texts]}).encode()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.load(resp)
        rows = sorted(data["data"], key=lambda d: d.get("index", 0))
        return [_normalise(r["embedding"]) for r in rows]

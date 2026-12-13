"""Local multilingual E5. Model downloads are explicit, queries and passages stay local."""
import argparse
import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock

import httpx
import numpy as np

MODEL = "Xenova/multilingual-e5-small"
REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
FILES = {
    "onnx/model_quantized.onnx": "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193",
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
}
MODEL_DIR = Path(__file__).resolve().parents[1] / "runs/models/e5"
CACHE_DIR = MODEL_DIR.parents[1] / "e5"
WINDOW, OVERLAP = 192, 32


def model_files(directory=MODEL_DIR, download=False):
    for remote, sha in FILES.items():
        dest = directory / Path(remote).name
        if dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == sha:
            continue
        if not download:
            raise FileNotFoundError("Run python -m junkie.embeddings --download to install the pinned E5 model")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        url = f"https://huggingface.co/{MODEL}/resolve/{REVISION}/{remote}"
        with httpx.stream("GET", url, follow_redirects=True, timeout=120) as response:
            response.raise_for_status()
            with NamedTemporaryFile(dir=directory, delete=False) as out:
                try:
                    digest = hashlib.sha256()
                    for block in response.iter_bytes():
                        digest.update(block)
                        out.write(block)
                    if digest.hexdigest() != sha:
                        raise ValueError(f"Unexpected checksum for {remote}")
                    out.close()
                    os.replace(out.name, dest)
                finally:
                    Path(out.name).unlink(missing_ok=True)


class Embeddings:
    def __init__(self, cache=CACHE_DIR, directory=MODEL_DIR):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        model_files(directory)
        ort.disable_telemetry_events()
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(os.cpu_count() or 1, 4)
        self.model = ort.InferenceSession(str(directory / "model_quantized.onnx"), options,
                                          providers=["CPUExecutionProvider"])
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.cache = Path(cache)
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._vectors = {}
        self.lock = RLock()

    def warm(self, archive, owner=None):
        return sum(len(self.prepare(doc)[1]) for doc in archive.documents.values()
                   if doc["searchable"] and (owner is None or doc["owner_id"] == owner))

    def _encode(self, sequences):
        vectors = []
        for offset in range(0, len(sequences), 8):
            batch = sequences[offset:offset + 8]
            tokens = np.full((len(batch), max(map(len, batch))), 1, dtype=np.int64)
            mask = np.zeros_like(tokens)
            for i, sequence in enumerate(batch):
                tokens[i, :len(sequence)] = sequence
                mask[i, :len(sequence)] = 1
            hidden, = self.model.run(None, {"input_ids": tokens, "attention_mask": mask,
                                           "token_type_ids": np.zeros_like(tokens)})
            pooled = (hidden * mask[:, :, None].astype(np.float32)).sum(axis=1)
            vectors.append(pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12))
        return np.vstack(vectors)

    def prepare(self, doc):
        identity = (MODEL, REVISION, WINDOW, OVERLAP, doc["owner_id"], doc["doc_id"],
                    doc["sha256"], doc["path"], "v1")
        key = hashlib.sha256(repr(identity).encode()).hexdigest()
        with self.lock:
            if key in self._vectors:
                return self._vectors[key]
            path = self.cache / (key + ".npz")
            if path.exists():
                with np.load(path, allow_pickle=False) as saved:
                    entry = saved["vectors"], saved["starts"]
            else:
                name = Path(doc["path"]).name
                prefix = self.tokenizer.encode("passage: " + name).ids[:-1][:32]
                # Keep the tokenizer's character offsets for verbatim source snippets.
                encoded = self.tokenizer.encode(doc["text"], add_special_tokens=False)
                tokens, offsets = encoded.ids, encoded.offsets
                if not tokens:
                    tokens, offsets = [6], [(0, 0)]
                sequences, starts = [], []
                for i in range(0, len(tokens), WINDOW - OVERLAP):
                    sequences.append([*prefix, *tokens[i:i+WINDOW], 2])
                    starts.append(offsets[i][0])
                    if i + WINDOW >= len(tokens):
                        break
                entry = self._encode(sequences), np.array(starts, dtype=np.int64)
                with NamedTemporaryFile(dir=self.cache, delete=False) as tmp:
                    try:
                        np.savez(tmp, vectors=entry[0], starts=entry[1])
                        tmp.close()
                        os.replace(tmp.name, path)
                    finally:
                        Path(tmp.name).unlink(missing_ok=True)
            self._vectors[key] = entry
            return entry

    def rank(self, query, candidates):
        if not candidates:
            return []
        sequence = self.tokenizer.encode("query: " + query[:8000]).ids
        vector = self._encode([sequence[:511] + [2] if len(sequence) > 512 else sequence])[0]
        ranked = []
        for doc in candidates:
            passages, starts = self.prepare(doc)
            scores = passages @ vector
            best = int(scores.argmax())
            ranked.append((float(scores[best]), doc["doc_id"], int(starts[best])))
        return sorted(ranked, key=lambda x: (-x[0], x[1]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", required=True)
    parser.parse_args()
    model_files(download=True)
    print("E5 ready", REVISION)

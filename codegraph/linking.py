"""Implicit cross-layer linking: embed requirements + code/component summaries, take top-k candidates,
then have a verifier confirm and score each pair before an edge is created."""
from __future__ import annotations
import re, zlib
from dataclasses import dataclass
import numpy as np
from .store.base import GraphStore, Ref


class HashingEmbedder:
    """Dependency-free default. Swap in any object with `embed(text) -> np.ndarray` for real embeddings."""

    def __init__(self, dim: int = 768):
        self.dim = dim

    def embed(self, text: str) -> np.ndarray:
        v = np.zeros(self.dim, dtype=np.float32)
        for tok in re.findall(r"[A-Za-z]{3,}", re.sub(r"([a-z])([A-Z])", r"\1 \2", text)):
            h = zlib.crc32(tok.lower().rstrip("s").encode())
            v[h % self.dim] += 1.0 if (h >> 16) & 1 else -1.0
        n = np.linalg.norm(v)
        return v / n if n else v


@dataclass
class Verdict:
    ok: bool
    confidence: float
    rationale: str = ""


class CosineVerifier:
    name = "embedding"

    def __init__(self, threshold: float = 0.3):
        self.threshold = threshold

    def verify(self, req: dict, cand: dict, score: float) -> Verdict:
        return Verdict(score >= self.threshold, round(min(1.0, max(0.0, score)), 3), f"cosine={score:.2f}")


class LLMVerifier:
    name = "llm"
    SYSTEM = ('Decide whether the code/component implements the requirement. JSON only: '
              '{"implements": bool, "confidence": 0..1, "rationale": str}. Be conservative.')

    def __init__(self, llm):
        self.llm = llm

    def verify(self, req: dict, cand: dict, score: float) -> Verdict:
        r = self.llm.json(self.SYSTEM, f"REQUIREMENT {req['id']}: {req['title']}\n{req.get('description', '')}\n\n"
                                        f"CANDIDATE: {cand.get('summary') or cand.get('name')}")
        return Verdict(bool(r.get("implements")), float(r.get("confidence", 0)), str(r.get("rationale", ""))[:300])


def implicit_link(store: GraphStore, verifier, embedder=None, k: int = 5, min_conf: float = 0.5) -> list[dict]:
    emb = embedder or HashingEmbedder()
    cands = [("Function", n) for n in store.nodes("Function")] + [("Component", n) for n in store.nodes("Component")]
    if not cands:
        return []
    vecs = np.stack([emb.embed(n.get("summary") or f"{n['name']} {n.get('description', '')}") for _, n in cands])
    created = []
    for req in store.nodes("Requirement"):
        if req.get("status") == "unresolved":
            continue
        crit = [n.props["text"] for n in store.neighbors(Ref("Requirement", req["id"]), "HAS_CRITERION")]
        q = emb.embed(" ".join([req["title"], req.get("description", ""), *crit]))
        for i in np.argsort(-(vecs @ q))[:k]:
            label, cand = cands[i]
            key = cand["fqn"] if label == "Function" else cand["id"]
            rel = "IMPLEMENTS_REQ" if label == "Function" else "SATISFIES"
            src, dst = Ref(label, key), Ref("Requirement", req["id"])
            if store.has_edge(src, rel, dst):
                continue                                    # never overwrite an explicit link
            v = verifier.verify(req, cand, float(vecs[i] @ q))
            if v.ok and v.confidence >= min_conf:
                store.upsert_edge(src, rel, dst, {"confidence": v.confidence, "source": f"implicit-{verifier.name}",
                                                  "rationale": v.rationale})
                created.append({"from": key, "rel": rel, "to": req["id"], "confidence": v.confidence})
    return created

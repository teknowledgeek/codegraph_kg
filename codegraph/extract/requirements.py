"""Intent layer: BusinessGoal / Requirement / AcceptanceCriterion / ADR.
Two extractors produce the same intermediate dict, then `load_extraction` writes it to the graph:
  - MarkdownRequirementExtractor: deterministic, for structured docs
  - LLMRequirementExtractor: schema-constrained LLM output for free-form tickets / ADRs / Confluence pages"""
from __future__ import annotations
import re
from ..store.base import GraphStore, Ref
from .architecture import _find

HEADING = re.compile(r"^#{1,4}\s*([A-Z][A-Z0-9]*-\d+)\s*[:\-\u2013]\s*(.+?)\s*$")
META = re.compile(r"^(refines|status|constrains)\s*:\s*(.*)$", re.I)
BULLET = re.compile(r"^[-*]\s+(?:\[[ xX]\]\s*)?(?:AC\s*:\s*)?(.+)$")
IDS = re.compile(r"[A-Za-z][A-Za-z0-9:_\-]*")


class MarkdownRequirementExtractor:
    """Format:  `## REQ-104: Title`, then `Refines: GOAL-1`, `Status: Approved`, prose, and `- AC: ...` bullets.
    IDs starting with GOAL become goals, ADR become ADRs, everything else is a requirement."""

    def extract(self, text: str) -> dict:
        out = {"goals": [], "requirements": [], "adrs": []}
        cur = None

        def flush():
            if cur is None:
                return
            cur["description"] = " ".join(cur.pop("_desc")).strip()
            out[cur.pop("_bucket")].append(cur)

        for line in text.splitlines():
            m = HEADING.match(line)
            if m:
                flush()
                rid, title = m.groups()
                bucket = "goals" if rid.startswith("GOAL") else "adrs" if rid.startswith("ADR") else "requirements"
                cur = {"id": rid, "title": title, "_bucket": bucket, "_desc": [], "status": None,
                       "refines": [], "constrains": [], "criteria": []}
                continue
            if cur is None:
                continue
            s = line.strip()
            mm = META.match(s)
            if mm:
                k, v = mm.group(1).lower(), mm.group(2).strip()
                if k == "status":
                    cur["status"] = v
                else:
                    cur[k] += [x.strip() for x in v.split(",") if x.strip()]
            elif BULLET.match(s) and cur["_bucket"] == "requirements":
                cur["criteria"].append(BULLET.match(s).group(1).strip())
            elif s:
                cur["_desc"].append(s)
        flush()
        return out


class LLMRequirementExtractor:
    SYSTEM = ("Extract software-engineering entities from the document. Respond with JSON only: "
              '{"goals":[{"id","title","description"}],'
              '"requirements":[{"id","title","description","status","refines":[goal ids],"criteria":[str]}],'
              '"adrs":[{"id","title","decision","constrains":[component or service ids]}]}. '
              "Use ids that appear in the document (e.g. REQ-104, ADR-008); never invent ids; use [] when unknown.")

    def __init__(self, llm):
        self.llm = llm

    def extract(self, text: str) -> dict:
        data = self.llm.json(self.SYSTEM, text[:30000])
        return {k: list(data.get(k) or []) for k in ("goals", "requirements", "adrs")}


def load_extraction(store: GraphStore, data: dict) -> dict:
    warnings, n = [], {"goals": 0, "requirements": 0, "criteria": 0, "adrs": 0}
    for g in data.get("goals", []):
        store.upsert_node("BusinessGoal", {"id": g["id"], "title": g["title"], "description": g.get("description", "")})
        n["goals"] += 1
    for r in data.get("requirements", []):
        existing = store.get(Ref("Requirement", r["id"])) or {}
        ref = store.upsert_node("Requirement", {"id": r["id"], "title": r["title"], "description": r.get("description", ""),
                                                "status": r.get("status") or "proposed"})
        n["requirements"] += 1
        for gid in r.get("refines", []):
            if store.get(Ref("BusinessGoal", gid)) is None:
                store.upsert_node("BusinessGoal", {"id": gid, "title": "(unresolved reference)"})
                warnings.append(f"{r['id']} refines unknown goal {gid}")
            store.upsert_edge(ref, "REFINES", Ref("BusinessGoal", gid))
        for i, text in enumerate(r.get("criteria", []), 1):
            ac = store.upsert_node("AcceptanceCriterion", {"id": f"{r['id']}.AC{i}", "text": text, "requirement": r["id"]})
            store.upsert_edge(ref, "HAS_CRITERION", ac)
            n["criteria"] += 1
    for a in data.get("adrs", []):
        aref = store.upsert_node("ADR", {"id": a["id"], "title": a["title"],
                                         "decision": a.get("decision") or a.get("description", ""), "status": a.get("status") or "accepted"})
        n["adrs"] += 1
        for t in a.get("constrains", []):
            tgt = _find(store, t, ("Component", "Service"))
            if tgt:
                store.upsert_edge(aref, "CONSTRAINS", tgt)
            else:
                warnings.append(f"{a['id']} constrains unknown target {t}")
    return {**n, "warnings": warnings}

"""Connectivity check:  python -m codegraph.check   (reads .env)"""
from __future__ import annotations
import sys


def main() -> int:
    import os
    from . import ENV_FILE
    from .store import backend_name
    bad = 0
    print(f".env file : {ENV_FILE or 'NOT FOUND (on Windows make sure it is not named .env.txt; it must be in the project root)'}")
    print(f"backend   : {backend_name()}   NEO4J_URI={os.getenv('NEO4J_URI') or '(unset)'}")
    try:
        from .store.neo4j_store import Neo4jStore
        s = Neo4jStore()
        info = s.ping()
        s.ensure_schema()
        print(f"[ OK ] Neo4j  {info['uri']}  database={info['database']}  (constraints ensured)")
        s._run("MERGE (p:CodegraphProbe {id: 'probe'}) SET p.ts = timestamp()")
        c = s._run("MATCH (p:CodegraphProbe) RETURN count(p) AS c")[0]["c"]
        s._run("MATCH (p:CodegraphProbe) DELETE p")
        print(f"[ OK ] Neo4j  write/read/delete probe round-trip worked (read back {c} node)")
        s.close()
    except Exception as e:
        bad += 1
        print(f"[FAIL] Neo4j  {e}" if type(e).__name__ == "Neo4jConnectionError" else f"[FAIL] Neo4j  {type(e).__name__}: {e}")
        if isinstance(e, ModuleNotFoundError):
            print("       -> pip install neo4j")
    try:
        from .llm import make_llm
        llm = make_llm()
        r = llm.json('Reply with the JSON {"ok": true}', "ping")
        print(f"[ OK ] LLM    {type(llm).__name__}  model={llm.model}  reply={r}")
    except Exception as e:
        bad += 1
        print(f"[FAIL] LLM    {type(e).__name__}: {e}")
        if "GROQ_API_KEY" in str(e):
            print("       -> Put GROQ_API_KEY=... in .env (keys: https://console.groq.com/keys)")
        elif "model" in str(e).lower():
            print("       -> Set GROQ_MODEL to an id listed at https://console.groq.com/docs/models")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

"""Neo4j backend (Cypher over Bolt). Labels/relationship types are interpolated only after being checked
against the ontology whitelist; all values go through query parameters."""
from __future__ import annotations
import os, re
from ..ontology import EDGE_TYPES, NODE_TYPES, cypher_constraints, cypher_indexes
from .base import GraphStore, Neighbor, Ref


def _key(label: str) -> str:
    return NODE_TYPES[label].key


class Neo4jConnectionError(RuntimeError):
    """Connection problem with a human-readable explanation (the raw driver traceback is suppressed)."""


def _walk(e):
    """Yield an exception plus everything nested in ExceptionGroups and __cause__ chains."""
    seen, stack = set(), [e]
    while stack:
        x = stack.pop()
        if x is None or id(x) in seen:
            continue
        seen.add(id(x))
        yield x
        stack.extend(getattr(x, "exceptions", ()) or ())
        stack.append(x.__cause__)


def friendly_error(e: BaseException, uri: str) -> str:
    blob = " | ".join(f"{type(x).__name__}: {x}" for x in _walk(e))
    names = {type(x).__name__ for x in _walk(e)}
    if "SSLCertVerificationError" in names or "CERTIFICATE_VERIFY_FAILED" in blob:
        return (f"TLS certificate verification failed for {uri}.\n"
                "Something between this machine and the server is presenting a certificate Python does not trust: "
                "antivirus HTTPS/web scanning, a corporate proxy or VPN, or a server with a self-signed certificate.\n"
                "Fixes:\n"
                "  1. Quick (development): in .env change the scheme from neo4j+s:// to neo4j+ssc:// "
                "(still encrypted, but the certificate is NOT verified).\n"
                "  2. Proper: export the CA certificate (the proxy/antivirus root, or your server's cert) to a .pem file and set "
                "NEO4J_CA_CERT=C:\\path\\ca.pem (you can keep the neo4j+s:// URI; the app switches modes itself).\n"
                "  3. To confirm it is your network: retry from another network (e.g. a phone hotspot) or pause the antivirus HTTPS scanning.")
    if "AuthError" in names or "Neo.ClientError.Security.Unauthorized" in blob:
        return f"Authentication failed for {uri}: check NEO4J_USER (or NEO4J_USERNAME) and NEO4J_PASSWORD."
    if "ConnectionRefusedError" in names or "actively refused" in blob or "Connection refused" in blob:
        return (f"Nothing is listening at {uri} (connection refused). Start your local Neo4j (Desktop or `docker compose up -d`), "
                "or point NEO4J_URI at your Aura / remote instance.")
    if "gaierror" in names or "getaddrinfo" in blob:
        return f"Could not resolve the host in {uri}. Check the NEO4J_URI spelling and your internet connection."
    return f"{type(e).__name__}: {e}"


class Neo4jStore(GraphStore):
    def __init__(self, uri=None, user=None, password=None, database=None):
        from neo4j import GraphDatabase
        self._uri = uri or os.getenv("NEO4J_URI", "bolt://localhost:7687")
        kw, drv_uri = {}, self._uri
        ca = os.getenv("NEO4J_CA_CERT")                      # PEM file with the CA to trust
        if ca:
            from neo4j import TrustCustomCAs
            # the driver only accepts a custom CA with the plain schemes, so neo4j+s:// -> neo4j:// + encrypted=True
            drv_uri = re.sub(r"^(neo4j|bolt)\+(s|ssc)://", r"\1://", self._uri)
            kw.update(encrypted=True, trusted_certificates=TrustCustomCAs(ca))
        self._driver = GraphDatabase.driver(drv_uri, auth=(user or os.getenv("NEO4J_USER") or os.getenv("NEO4J_USERNAME") or "neo4j",
                                                             password or os.getenv("NEO4J_PASSWORD", "password")), **kw)
        self._db = database or os.getenv("NEO4J_DATABASE") or None

    def ping(self):
        try:
            self._driver.verify_connectivity()
            self._run("RETURN 1 AS ok")
        except Exception as e:
            raise Neo4jConnectionError(friendly_error(e, self._uri)) from None   # short, readable; no 150-line traceback
        return {"backend": "Neo4jStore", "uri": self._uri, "database": self._db or "default"}

    def _run(self, q: str, **params) -> list[dict]:
        with self._driver.session(database=self._db) as s:
            return s.run(q, **params).data()

    def ensure_schema(self):
        for stmt in cypher_constraints() + cypher_indexes():
            self._run(stmt)

    def close(self):
        self._driver.close()

    def clear(self):
        self._run("MATCH (n) DETACH DELETE n")

    def _put_node(self, ref, props):
        self._run(f"MERGE (n:{ref.label} {{{_key(ref.label)}: $key}}) SET n += $props", key=ref.key, props=props)

    def _put_edge(self, src, rel, dst, props):
        self._run(f"MATCH (a:{src.label} {{{_key(src.label)}: $sk}}), (b:{dst.label} {{{_key(dst.label)}: $dk}}) "
                  f"MERGE (a)-[r:{rel}]->(b) SET r += $props", sk=src.key, dk=dst.key, props=props)

    def _get(self, ref):
        rows = self._run(f"MATCH (n:{ref.label} {{{_key(ref.label)}: $key}}) RETURN properties(n) AS p", key=ref.key)
        return rows[0]["p"] if rows else None

    def _nodes(self, label):
        return [r["p"] for r in self._run(f"MATCH (n:{label}) RETURN properties(n) AS p")]

    def _neighbors(self, ref, rel, direction):
        r = f":{rel}" if rel else ""
        pat = f"-[r{r}]->" if direction == "out" else f"<-[r{r}]-"
        rows = self._run(f"MATCH (a:{ref.label} {{{_key(ref.label)}: $key}}){pat}(b) "
                         "RETURN type(r) AS rel, labels(b)[0] AS label, properties(b) AS props, properties(r) AS ep",
                         key=ref.key)
        return [Neighbor(x["rel"], Ref(x["label"], x["props"][_key(x["label"])]), x["props"], x["ep"])
                for x in rows if x["label"] in NODE_TYPES]

    def traverse(self, ref, rel, direction="out", depth=2):
        """Single variable-length-path query instead of one round trip per hop."""
        if rel not in EDGE_TYPES:
            raise ValueError(f"Unknown relationship '{rel}'")
        d = int(depth)
        arrow = f"-[:{rel}*1..{d}]->" if direction == "out" else f"<-[:{rel}*1..{d}]-"
        rows = self._run(f"MATCH p=(a:{ref.label} {{{_key(ref.label)}: $key}}){arrow}(b) "
                         "RETURN labels(b)[0] AS label, properties(b) AS props, min(length(p)) AS d", key=ref.key)
        return {Ref(x["label"], x["props"][_key(x["label"])]): x["d"] for x in rows if x["label"] in NODE_TYPES}

    def stats(self):
        nodes = self._run("MATCH (n) RETURN labels(n)[0] AS k, count(*) AS c")
        edges = self._run("MATCH ()-[r]->() RETURN type(r) AS k, count(*) AS c")
        return {"nodes": {x["k"]: x["c"] for x in nodes}, "edges": {x["k"]: x["c"] for x in edges}}

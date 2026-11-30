// Reference Cypher for large graphs (the Python GraphService implements the same logic backend-agnostically).

// 1. Blast radius: requirements at risk if a function changes (direct, via callers, via component)
MATCH (f:Function {fqn: $fqn})
OPTIONAL MATCH (caller:Function)-[:CALLS*0..3]->(f)
WITH collect(DISTINCT caller) AS affected
UNWIND affected AS a
OPTIONAL MATCH (a)-[:IMPLEMENTS_REQ]->(r1:Requirement)
OPTIONAL MATCH (a)-[:IMPLEMENTS_ARCH]->(:Component)-[:SATISFIES]->(r2:Requirement)
RETURN collect(DISTINCT r1.id) + collect(DISTINCT r2.id) AS requirements_at_risk;

// 2. Architectural drift: calls across components with no DEPENDS_ON / CONSUMES at the design layer
MATCH (a:Function)-[:CALLS]->(b:Function),
      (a)-[:IMPLEMENTS_ARCH]->(ca:Component), (b)-[:IMPLEMENTS_ARCH]->(cb:Component)
WHERE ca <> cb
  AND NOT (ca)-[:DEPENDS_ON]->(cb)
  AND NOT EXISTS {
    MATCH (sa:Service)-[:CONTAINS]->(ca), (sb:Service)-[:CONTAINS]->(cb)
    WHERE sa <> sb AND ((sa)-[:DEPENDS_ON]->(sb) OR (sa)-[:CONSUMES]->(:APIContract)<-[:EXPOSES]-(sb))
  }
RETURN ca.id, cb.id, collect([a.fqn, b.fqn]) AS calls;

// 3. Requirements without tests / undocumented code
MATCH (r:Requirement) WHERE NOT (:TestCase)-[:VERIFIES]->(r) RETURN r.id, r.title;
MATCH (n) WHERE (n:Class OR n:Function)
  AND NOT (n)-[:IMPLEMENTS_ARCH]->() AND NOT (n)-[:IMPLEMENTS_REQ]->() RETURN labels(n)[0], n.fqn;

// 4. GraphRAG: requirement -> ADR constraints -> component -> code -> 2-hop CALLS neighbourhood
MATCH (r:Requirement {id: $id})
OPTIONAL MATCH (adr:ADR)-[:CONSTRAINS]->(c:Component)-[:SATISFIES]->(r)
OPTIONAL MATCH (f:Function)-[:IMPLEMENTS_REQ]->(r)
OPTIONAL MATCH (f)-[:CALLS*1..2]-(near:Function)
RETURN r, collect(DISTINCT adr) AS adrs, collect(DISTINCT c) AS components,
       collect(DISTINCT f) + collect(DISTINCT near) AS code;

// ---------------- Temporal (git history) ----------------
// 5. File history, newest first (follow renames up to 5 hops)
MATCH (f:File {path: $path})
OPTIONAL MATCH (f)-[:RENAMED_FROM*0..5]->(p:File)
WITH collect(DISTINCT p) AS lineage
UNWIND lineage AS file
MATCH (file)-[e:CHANGED_IN]->(c:Commit)
RETURN c.sha, c.committed_at, c.author, c.message, e.change_type, e.additions, e.deletions, file.path AS path_at_commit
ORDER BY c.ts DESC;

// 6. What changed in a window, and which requirements it touches
MATCH (c:Commit) WHERE c.ts >= $since AND c.ts <= $until
MATCH (f:File)-[:CHANGED_IN]->(c)
OPTIONAL MATCH (f)-[:DEFINES*1..2]->(fn:Function)-[:IMPLEMENTS_REQ]->(r:Requirement)
OPTIONAL MATCH (c)-[:REFERENCES]->(r2:Requirement)
RETURN collect(DISTINCT f.path) AS files, collect(DISTINCT r.id) + collect(DISTINCT r2.id) AS requirements;

// 7. Churn hotspots: commit count x complexity
MATCH (f:File)-[e:CHANGED_IN]->(:Commit) WHERE coalesce(f.exists, true)
OPTIONAL MATCH (f)-[:DEFINES*1..2]->(fn:Function)
WITH f, count(DISTINCT e) AS commits, sum(DISTINCT fn.complexity) AS cx
RETURN f.path, commits, cx, commits * CASE WHEN cx > 1 THEN cx ELSE 1 END AS score ORDER BY score DESC LIMIT 10;

// 8. Co-change coupling
MATCH (a:File {path: $path})-[:CHANGED_IN]->(c:Commit)<-[:CHANGED_IN]-(b:File) WHERE b <> a
RETURN b.path, count(c) AS support ORDER BY support DESC;

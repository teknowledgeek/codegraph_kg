# Codebase knowledge graph (GraphRAG) + FastAPI

Unifies **Intent** (goals, requirements, criteria) -> **Design** (systems, services, components, contracts, ADRs) ->
**Implementation** (repo, file, class, function, table, test) in one typed graph, with deterministic AST extraction,
cross-layer linking, and queries for impact analysis, drift, coverage and bounded agent context.

```
requirements.md / Jira ─┐                         ┌─> /traceability/{req}
architecture.yaml/OpenAPI ─┼─> extractors ─> validated graph ─┼─> /impact/function
Python source (ast) ───────┘   (ontology.py)   (Memory | Neo4j) ├─> /audit/drift, /audit/orphans
              explicit markers + path globs + optional implicit linking └─> /graphrag/context
```

## Run and test everything (Windows PowerShell)
```powershell
cd C:\Users\A\Documents\codegraph_kg
python -m venv venv ; .\venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 1. Unit tests, no services needed (53 tests; the temporal ones need `git` on PATH)
pytest -q

# 2. Configure (Neo4j + Groq are optional; without .env everything runs in memory)
copy .env.example .env ; notepad .env
python -m codegraph.check                      # Neo4j connectivity + write probe, Groq call

# 3. Ingest from the command line (writes to Neo4j if configured)
python -m codegraph.cli ingest examples\billing_demo --arch architecture.yaml --req requirements.md --reset

# 4. Start the API (second terminal) and run the end-to-end smoke test
$env:ALLOWED_ROOTS = "$PWD\examples"
uvicorn codegraph.api:app
python -m codegraph.smoke                      # add --llm to test Groq, --history for the temporal graph, --reset to wipe first
```
`codegraph.smoke` ingests the demo repo through the API and asserts traceability, impact, drift, orphans, GraphRAG and
ontology validation (exit code 0 = all passed). Without `--reset` it never deletes existing data.

## RAG: ask a question, get the applicable files
`POST /rag/query {"query": "where do we handle payment retries"}` searches the graph, walks it, and returns ranked files with the evidence.
1. **Search** - TF-IDF over requirements, criteria, components, ADRs, functions, classes, tests, file paths, tables and commit messages
   (ids such as REQ-104 in the question are exact seeds).
2. **Traverse** - each match is followed along typed edges to files: `IMPLEMENTS_REQ`, `SATISFIES`, `IMPLEMENTS_ARCH`, `CONSTRAINS`, `VERIFIES`,
   `DEFINES`, `READS/WRITES`, `CHANGED_IN`, plus `CALLS` neighbours (`hops`, default 1). Empty modules and deleted files are not suggested.
3. **Rank** - best evidence per (file, match) dominates; corroborating paths add a bounded bonus. Below `min_score` (0.3) nothing is returned and, if a
   matching requirement has no code yet, the answer says so instead of guessing.
4. **Answer** - deterministic text, or `"synthesize": true` for an LLM answer that can only cite retrieved files (invented paths are dropped).
Each file carries `score`, `role` (implementation/test/related/change/doc), `symbols`, `reasons` (the graph path), `requirements`, `components`
and, with git history, `last_commit_at` / `last_author`. `trace.seeds` shows what the search matched.

How to test it
```powershell
python -m codegraph.ask "which file handles payment retries" --demo     # one question, in-memory demo graph, shows reasons + traversal seeds
python -m codegraph.ask "which file handles payment retries"            # same, against the graph in Neo4j (.env)
python -m codegraph.rag_eval                                            # score the labeled questions in examples\rag_eval.yaml (Hit@1, Hit@3, MRR)
python -m codegraph.rag_eval --store --cases my_cases.yaml              # score YOUR graph with YOUR labeled questions
pytest tests\test_rag.py -q                                             # behaviour tests: traversal, roles, hops, negatives, LLM grounding
```
Add `--llm` to `ask` (or `synthesize`) to test the Groq answer. The shipped question set is small and was used while tuning,
so write 20-30 real questions for your own repo (`expect: [path]`, or `expect_none: true`) and run `--store`.

## Temporal graph (git history)
Every commit becomes a `Commit` node with timestamps, and every file a commit touched is linked to it with the time on the edge:
```
(Repository)-[:CONTAINS]->(Commit {sha, ts, committed_at, authored_at, author, message, files_changed, additions, deletions})
(File)-[:CHANGED_IN {ts, committed_at, change_type A|M|D|R|C|T, additions, deletions, old_path}]->(Commit)
(Commit)-[:HAS_PARENT]->(Commit)          (Commit)-[:REFERENCES]->(Requirement)      (File)-[:RENAMED_FROM]->(File)
File node: first_commit_at, last_commit_at (+ _ts epoch), commit_count, last_commit_sha, last_author, exists
```
`ts` is epoch seconds (UTC) for range queries (indexed in Neo4j); `committed_at` keeps the author's timezone offset.
Ticket ids in commit messages link to **existing** requirements only; unknown tokens such as `SHA-256` are kept in
`Commit.unresolved_refs` and never create nodes. Deleted/renamed-away paths stay as `File {exists: false}` so history is not lost.
Re-ingesting is incremental (only commits after `Repository.history_head`).
```powershell
python -m codegraph.demo_history                         # builds examples\billing_demo_git: 9 dated commits, a rename, a delete
python -m codegraph.cli ingest examples\billing_demo_git --arch architecture.yaml --req requirements.md --git-history --reset
python -m codegraph.cli ingest C:\path\to\your\repo --git-history --max-commits 2000 --since 2025-01-01   # your own repo
```
| Endpoint | Answers |
|---|---|
| `GET /history/file?path=` | every commit that touched the file (follows renames), with timestamps and +/- lines |
| `GET /history/file/as-of?path=&at=` | which commit defined the file at a past date, and did it exist |
| `GET /history/commit/{sha}` | commit details (short sha ok), parents, files, requirements |
| `GET /history/changes?since=&until=&path_prefix=` | what changed in a window and which requirements it touches |
| `GET /history/hotspots?top=&since=` | churn x complexity ranking |
| `GET /history/cochange?path=&min_support=` | files that keep changing together (hidden coupling) |
| `GET /history/requirement/{id}` | commit timeline for a requirement + tests older than the code they verify |
`POST /ingest` takes `"git_history": true, "max_commits": 1000, "history_since": "2026-01-01"`. Dates are ISO 8601 or epoch seconds.

Limits: file-level granularity (a changed file marks every requirement implemented in it as affected; this is an approximation),
merge commits carry no file changes, only the last `max_commits` are read on the first run, and on Neo4j each commit and file edge
is a separate query, so very large histories ingest slowly (batching with `UNWIND` is the next step).

## Layout
| Path | Purpose |
|---|---|
| `codegraph/ontology.py` | node types (key + required props), allowed edges (source->target), Cypher constraints. Every write is validated |
| `codegraph/store/` | `GraphStore` interface; `MemoryStore` (tested), `Neo4jStore` (Cypher, variable-length traversals) |
| `codegraph/extract/python_ast.py` | File/Class/Function/TestCase, `CALLS` (exact + unique-name heuristic), `READS/WRITES`, complexity, lines, commit |
| `codegraph/extract/architecture.py` | `architecture.yaml` + OpenAPI -> Design layer |
| `codegraph/extract/requirements.py` | Markdown parser **or** schema-constrained LLM extractor -> goals/requirements/criteria/ADRs |
| `codegraph/linking.py` | implicit links: embed -> top-k -> verifier (cosine or LLM) -> edge with `confidence` |
| `codegraph/queries.py` | traceability, blast radius, drift, orphans, GraphRAG context |
| `codegraph/ingest.py` | orchestration + deterministic `IMPLEMENTS_ARCH` (path globs) and inferred test links |
| `codegraph/api.py` | FastAPI app |
| `cypher/` | generated constraints + reference Cypher for the four high-value queries |

## Run
```bash
pip install -r requirements.txt
pytest -q                                              # 14 tests, no external services

export ALLOWED_ROOTS=$PWD/examples                     # /ingest can only read below these dirs (unset = ingest disabled)
uvicorn codegraph.api:app --reload                     # docs at http://localhost:8000/docs

curl -X POST localhost:8000/ingest -H 'content-type: application/json' -d '{
  "repo_path": "'$PWD'/examples/billing_demo", "architecture_file": "architecture.yaml",
  "requirement_files": ["requirements.md"], "reset": true}'
curl localhost:8000/traceability/REQ-104
curl "localhost:8000/impact/function?fqn=billing.payments.processor.PaymentProcessor.chargeWithRetry"
curl localhost:8000/audit/drift ; curl localhost:8000/audit/orphans
curl -X POST localhost:8000/graphrag/context -H 'content-type: application/json' -d '{"requirement_id":"REQ-104","hops":2}'
```
Neo4j: `docker compose up -d`, then `GRAPH_BACKEND=neo4j NEO4J_URI=bolt://localhost:7687 NEO4J_PASSWORD=password uvicorn codegraph.api:app`.
Optional `API_KEY` enables `X-API-Key` auth on everything except `/health`.

## Connect Neo4j and Groq
```powershell
copy .env.example .env          # then edit .env: NEO4J_PASSWORD, GROQ_API_KEY, ALLOWED_ROOTS
pip install -r requirements.txt
python -m codegraph.check       # tests Neo4j + Groq and prints a hint for each failure
uvicorn codegraph.api:app --reload
```
- **Neo4j**: run any of: Neo4j Desktop (`bolt://localhost:7687`), `docker compose up -d` (user `neo4j`, password `password`),
  or a free Aura instance (`neo4j+s://<id>.databases.neo4j.io`; the password is shown once at creation).
  Set `GRAPH_BACKEND=neo4j`; constraints are created automatically on startup. Data now survives restarts.
- **Groq**: create a key at console.groq.com/keys, set `GROQ_API_KEY` and `LLM_PROVIDER=groq`. `GROQ_MODEL` defaults to
  `llama-3.3-70b-versatile`; set it to any id from console.groq.com/docs/models if that one is retired. Groq is only called for
  `"extractor": "llm"` and `"implicit_linking": true, "linker": "llm"` on `/ingest`; everything else is deterministic.
- `GET /health/deps` checks the database; `GET /health/deps?llm=true` also makes one tiny LLM call.
- Secrets live in `.env` (loaded automatically, keep it out of git). Errors never print keys or passwords.

## Endpoints
`GET /ontology` · `GET /stats` · `POST /ingest` · `GET /nodes/{label}` · `GET /nodes/{label}/{key}` · `PUT /nodes/{label}` ·
`POST /edges` · `GET /traceability/{req_id}` · `GET /impact/function?fqn=&depth=` · `GET /audit/drift` · `GET /audit/orphans` ·
`POST /graphrag/context` (returns structured context **and** a ready-to-use `prompt`). Ontology violations return 422, missing nodes 404.

## How links get created (and how much to trust them)
| Edge | Source | `source` / `confidence` on the edge |
|---|---|---|
| `IMPLEMENTS_REQ`, `VERIFIES->Requirement` | `Implements REQ-1` / `Verifies REQ-1` in docstrings or comments | `marker` / 1.0 |
| `IMPLEMENTS_ARCH` | longest matching glob in a component's `paths` | `path-glob` |
| `VERIFIES->Function` | test `CALLS` the function | `static-call` / 0.8 |
| `VERIFIES->Requirement` (inferred) | test verifies a function that implements it | `inferred` / 0.7 |
| `IMPLEMENTS_REQ` / `SATISFIES` (implicit) | `implicit_linking=true`, verifier cosine or LLM | `implicit-*` / verifier score |
| `CALLS` | AST; `exact` for local/imported/self calls, `heuristic` (0.5) when the method name is unique repo-wide | `resolution` |

Unknown requirement ids in markers become `Requirement` stubs with `status="unresolved"` (surfaced in `/audit/orphans`).
Explicit edges are never overwritten by inferred ones.

## Known limits
- Python only (stdlib `ast`). Add Tree-sitter extractors emitting the same nodes/edges for other languages.
- `CALLS` is static: dynamic dispatch, decorators and ambiguous method names are skipped or marked heuristic.
- `READS/WRITES` is a heuristic (model referenced = read, model instantiated = write); `__tablename__` models only.
- `Neo4jStore` and the `cypher/queries.cypher` file were written against Neo4j 5 but **not run in this environment** (no server);
  all tests use `MemoryStore`. The Memgraph constraint syntax differs from `cypher/schema.cypher`.
- Queries in `GraphService` do per-node lookups (fine for thousands of nodes); for very large graphs use the Cypher versions.

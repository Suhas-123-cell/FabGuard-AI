# Reference retrieval

How the investigation agent finds its cited passages, and how that was evaluated. Moved out of the
[README](../README.md).

The agent retrieves from `references/corpus.json`: 58 passages, one chunk each. Four are short
summaries that link to a dataset paper and publisher guides; 54 are original technical notes
written for this project (bearing defect frequencies, envelope analysis, kurtosis and crest
factor, ISO 10816/20816 severity zones, lubrication faults, damage mechanisms, measurement
practice, inspection and maintenance procedure). The notes state their provenance in the file and
are not copied from, and do not cite, a specific standard or vendor document; the ISO zone values
are a paraphrase for orientation. See [references/README.md](../references/README.md).

How a query is ranked in `PostgresRetriever`, in `hybrid` mode:

1. Full-text: `ts_rank_cd` over a generated `tsvector`, with the query's terms OR-ed (the default
   `websearch_to_tsquery` ANDs every term, which rarely matches a natural-language question).
2. Vector: cosine distance over a 384-dimension pgvector column.
3. The two top-50 rankings are fused with Reciprocal Rank Fusion, `score = sum 1 / (60 + rank)`,
   so the two incomparable score scales are never added. `score` on a returned passage is that
   fused value, not a probability.

The other modes are `fts` (step 1 alone, any-term), `fts_and` (every term required) and `vector`
(step 2 alone). The worker picks one with `FABGUARD_RETRIEVAL_MODE`:

| Value | What the worker uses |
|---|---|
| `auto` (default) | `fts` when `FABGUARD_EMBEDDER=hash`, `hybrid` when it is `bge` |
| `hybrid`, `fts`, `fts_and`, `vector` | that mode, whichever embedder is configured |

The worker logs the mode it resolved once at startup (`reference retrieval mode fts
(FABGUARD_RETRIEVAL_MODE=auto, embedder hash)`). The mode is not stored in a report or its trace.
`fts` does not read vectors, so its results are the same whichever embedder built the index; a
`vector` or `hybrid` worker needs an index built with the same embedder. The worker checks the
index against `FABGUARD_EMBEDDER` at startup in every mode.

Each stored vector records which embedder made it (`embedder` column, migration 004); a query is
only compared with vectors from the same backend. Choose the backend with `FABGUARD_EMBEDDER`:

| Value | What it is | Use |
|---|---|---|
| `hash` (default) | Signed hashing of tokens into 384 buckets. It only sees shared tokens, not meaning. | Tests, CI, offline |
| `bge` | `BAAI/bge-small-en-v1.5` (384 dimensions) run locally through fastembed. Downloads the model on first use. | Real semantic search |

```bash
uv sync --extra bge
FABGUARD_EMBEDDER=bge uv run fabguard-index-references    # re-run after changing the backend
FABGUARD_EMBEDDER=bge uv run fabguard-worker              # FABGUARD_RETRIEVAL_MODE=auto resolves to hybrid
```

CI and the Docker image use `hash`; the image does not include the `bge` extra.

## Retrieval evaluation

43 queries written by reading the corpus, each labelled with the passage ids that answer it
([evals/retrieval/queries.json](../evals/retrieval/queries.json)). 13 are `terminology` queries that
use the corpus's own terms and 30 are `descriptive` ones phrased as a symptom or a question. Each
configuration runs the real SQL against PostgreSQL 16 with pgvector. Recall@5 is the share of a
query's relevant passages found in the top 5 (macro-averaged); MRR is the mean reciprocal rank of
the first relevant passage within the top 20; Hit@1 is the share of queries whose first result is
relevant. Raw per-query rankings are in
[evals/retrieval/results.json](../evals/retrieval/results.json).

| Configuration | Recall@5 | MRR | Hit@1 |
|---|---:|---:|---:|
| Full-text, all terms required (`websearch_to_tsquery`) | 0.279 | 0.291 | 0.279 |
| Full-text, any term (`fts`; the ranking used inside hybrid; the worker's `auto` choice with `hash`) | 0.907 | 0.843 | 0.767 |
| `hash` vectors only | 0.651 | 0.627 | 0.535 |
| `hash`, full-text + vector with raw scores added (the previous hybrid, rebuilt for this run) | 0.651 | 0.643 | 0.558 |
| `hash`, full-text + vector with RRF | 0.849 | 0.782 | 0.674 |
| `bge` vectors only | 0.930 | 0.857 | 0.767 |
| `bge`, full-text + vector with raw scores added | 0.930 | 0.845 | 0.744 |
| **`bge`, full-text + vector with RRF (`hybrid`; the worker's `auto` choice with `bge`)** | **0.942** | **0.920** | **0.884** |

**Why `auto` picks different modes.** With the `hash` embedder, hybrid scores 0.849 / 0.782 / 0.674,
below any-term full-text alone at 0.907 / 0.843 / 0.767: on these queries the hashed-vector ranking
adds more noise than signal, and fusing it in costs about four first-place hits out of 43. So with
`hash` (the default, because it needs no model download and no network) the worker uses `fts`. With
`bge`, hybrid scores 0.942 / 0.920 / 0.884 against 0.930 / 0.857 / 0.767 for `bge` vectors alone and
0.907 / 0.843 / 0.767 for full-text, so `auto` uses `hybrid`. These are the two configurations
measured to be best for each embedder; the `bge` rows come from a run that downloaded the model,
the `hash` rows were reproduced offline on 2026-12-18 and matched. Full-text on the `hash` embedder
is still behind `bge` hybrid, so a deployment that wants the best measured retrieval sets
`FABGUARD_EMBEDDER=bge` (and re-runs `fabguard-index-references`).

Read these with care. The queries and the passages have the same author, so vocabulary overlaps
more than it would for a real user, which is why any-term full-text already scores 0.907. With 43
queries, one relevant passage found or missed moves Recall@5 by about 0.01 to 0.02, so the 0.930 versus 0.942
Recall@5 gap between `bge` vectors and `bge` RRF is not meaningful; the MRR and Hit@1 gaps
(0.857 to 0.920, 0.767 to 0.884) are larger but still come from a small set. What the run does
support: hashed vectors are clearly weaker than `bge` vectors, RRF closes much of that gap for
`hash` (0.651 to 0.849, mostly because the full-text ranking supplies what hashed vectors miss)
where adding raw scores did not move Recall@5, and strict AND full-text
fails on natural-language questions. In the best configuration `q29` (regreasing interval at
high temperature) finds nothing, and `q16`, `q18` and `q28` each find one of their two relevant
passages.

Reproduce (needs Docker for a pgvector database and a network connection to fetch the model):

```bash
docker run -d --rm --name fg-eval -e POSTGRES_USER=fabguard -e POSTGRES_PASSWORD=fabguard \
  -e POSTGRES_DB=fabguard_eval -p 127.0.0.1:55433:5432 pgvector/pgvector:pg16
uv sync --extra bge
uv run fabguard-eval-retrieval \
  --database-url postgresql+psycopg://fabguard:fabguard@127.0.0.1:55433/fabguard_eval
docker stop fg-eval    # --rm then removes the container and its data
```

The command applies the migrations to that database, reindexes it with each embedder in turn and
overwrites `evals/retrieval/results.json` and `results.md`; use a scratch database.

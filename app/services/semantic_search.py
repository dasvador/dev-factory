"""Semantic (embedding) search beside BM25 — Chroma + a local multilingual model.

Why: the factory's guide / past-case search was BM25 only, and BM25 falls apart when the same
problem is described in other words. Its tokenizer (`[a-z0-9가-힣]+`) does not even unify
"인증을" / "인증이" / "인증". Measured (2026-10-05, 243 labelled queries = tickets a guide rule
was learned from, 667 guide sections; scratch script, numbers are hit rate @3 / @10):

    query wording            BM25           vector only    0.3·BM25 + 0.7·vector
    the ticket's own text    0.815 / 0.877  0.556 / 0.675  0.745 / 0.864
    rewritten, tech terms    0.416 / 0.601  0.535 / 0.675  0.630 / 0.778   ← closest to a new ticket
    rewritten, no shared     0.012 / 0.049  0.325 / 0.543  0.210 / 0.494

No variant won everywhere; the 0.3/0.7 score mix was the most even (RRF 1:1 and 0.5/0.5 lost
badly on rewritten queries). That table is paraphrase-multilingual-MiniLM-L12-v2 (0.22 GB, 384 d);
potion-multilingual was 20× faster and far worse.

Model since 2026-10-17: **BAAI/bge-m3** (MIT, 1024 d, its own ONNX export — registered below,
fastembed does not list it). MiniLM put unrelated KOREAN sentences 0.555 apart on average (English
0.088, Japanese 0.182; 10 hand-made sentences per language) and with it the mix ranked lessons
BELOW plain BM25. Lesson search, project 70 (alpha's bug tickets; their 486 lessons in the local DB;
the 174 haiku-rewritten tickets whose lesson exists; scratch script; top-1 / top-3):

    BM25 only                0.839 / 0.902
    MiniLM   vector / mix    0.529 / 0.718   0.741 / 0.856
    mpnet    vector / mix    0.655 / 0.799   0.810 / 0.908
    bge-m3   vector / mix    0.885 / 0.948   0.897 / 0.948

Cost: a process that searches holds ≈2.4 GB (MiniLM ≈1.2 GB; fresh process, load + one 32-chunk
batch, peak RSS); a query embedding ≈0.45 s at 300 chars, ≈0.85 s at the QUERY_MAX_CHARS cap; embedding ≈1 s per chunk on 2 threads (2,692 lesson chunks: 44 min), so a first
build is hours, not minutes — searches stay on BM25 until it is ≥ 90 % done. jina-embeddings-v3
measured as well as bge-m3 on sentences but is CC BY-NC (not usable); multilingual-e5-large
squeezes every score into 0.75–0.95, which the similarity floors below cannot use. The guide
search was NOT re-measured with bge-m3 (the 243-query set was not kept); the 0.3 weight stays.

Design:
- **One index, content-addressed.** A unit's id is the sha1 of its body, so the guide-search tool
  (sections), the per-ticket guide selection (rule Parts — same bodies, verified) and the lessons
  share it, and an edited unit is simply a new id: only changed units are re-embedded.
- **Writes only from the sync job** (`sync_all`, a singleton job on the host owner): Chroma's
  SQLite store is not built for several writers. Every process may query; a version file
  tells readers to reopen after a change (`_collection`).
- Search calls are synchronous (embedding + Chroma): async callers run them in a thread.
- **Fail closed to BM25.** Disabled (`FACTORY_SEMANTIC_SEARCH=off`), dependencies missing, index not
  built yet, an error, or under 90 % of the asked-for units indexed → the caller's BM25 ranking,
  unchanged.
- Bodies are chunked (the model reads ~128 tokens); a unit scores by its best chunk.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

logger = logging.getLogger(__name__)

MODEL_NAME = "BAAI/bge-m3"
MODEL_SIZE_GB = 2.3
CHUNK_CHARS = 350
BM25_WEIGHT = 0.3            # the measured mix: 0.3 · BM25 + 0.7 · vector, each min-max normalised
MIN_COVERAGE = 0.9           # fewer of the asked-for units indexed than this → BM25 only
# A unit that shares no word with the query (BM25 0) is a candidate only this close. It only cuts
# the noise — without it the guide tool always returned top_k bodies, even for a topic no guide
# has (review). Set with MiniLM (a relevant rule's median 0.566, the closest IRRELEVANT rule's
# 0.608, nonsense queries up to 0.568) at 0.5. bge-m3 scores higher overall (2026-10-17): 12
# development topics no guide covers (Kubernetes HPA, Kafka lag, Terraform state lock…) reached
# up to 0.545 over 200 sampled guide sections — 4 / 12 got a hit at 0.5, 0 / 12 at 0.55 and 0.6
# (off-domain ones — dinner menus, football — ≤ 0.478). 0.6 because the full guide set is 3.5× the
# sample and the right LESSON stays ≥ 0.6 for 60 / 60 (CASE_MIN_SIMILARITY); how many relevant
# GUIDE hits it keeps was not measured. BM25 hits are candidates regardless.
GUIDE_MIN_SIMILARITY = 0.6
MAX_SYNC_DELETE_SHARE = 0.5  # one sync never deletes more than this share of the units (see sync)
QUERY_CHUNKS = 400           # nearest chunks fetched per query
# bge-m3 reads up to 8,192 tokens (MiniLM stopped at 128) and the callers pass whole ticket
# descriptions (local DB: mean 1,304 chars, max 9,411): 1,300 chars took ≈2 s and 9,400 chars 27.9 s
# with peak memory 1.7 → 3.6 GB (review). 600 chars ≈0.85 s (300: 0.45 s); 193 of the 200 rewritten
# tickets of the lesson measurement are ≤ 600 chars, so the measured gain holds.
QUERY_MAX_CHARS = 600
WRITE_BATCH = 64             # chunks per upsert ≈ 1 min of bge-m3 on 2 threads (see sync)
EMBED_THREADS = 2            # the index build is the heavy part (bge-m3: ≈1 s per chunk on 2 threads)
# 🔴 Bump when `chunks()` changes meaning. A unit's id is only its text's hash, so a new chunker,
# chunk size or model would otherwise never re-embed units that are already complete (review: the
# live index kept 664 heading-twice chunks after the chunker was fixed). The format goes into
# the collection NAME: a change builds a fresh collection and `sync_all` drops the old ones.
CHUNKER_VERSION = 2
def index_format(model: str = MODEL_NAME, size: int = CHUNK_CHARS, version: int = CHUNKER_VERSION) -> str:
    return hashlib.sha1(f"{model}|{size}|{version}".encode()).hexdigest()[:8]


GUIDES = f"guide_units-{index_format()}"
# lessons (lesson_service): the units come from MySQL, so the async scheduler job reads them and
# hands them to `sync_all(extra=...)` — this module stays synchronous and DB-free.
LESSONS = f"lessons-{index_format()}"

_lock = threading.Lock()          # the writer (sync)
_init_lock = threading.Lock()     # model creation: once, whichever thread comes first
_client_cond = threading.Condition()   # the shared Chroma client: users + reopen (see _use)
_client_users = 0
_state: Dict[str, object] = {}
# tests inject a deterministic embedder here instead of downloading a model
_embedder_override: Optional[Callable[[List[str]], List[List[float]]]] = None


def enabled(environ=None) -> bool:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_SEMANTIC_SEARCH") or "on").strip().lower() not in ("0", "off", "false", "no")


def unit_id(body: str) -> str:
    return hashlib.sha1((body or "").encode("utf-8")).hexdigest()[:20]


def _root() -> Path:
    from app.core import workspace_paths
    return Path(os.getenv("FACTORY_SEMANTIC_DIR") or (Path(workspace_paths.WORKSPACES_ROOT) / "semantic_index"))


def chunks(text: str, size: int = CHUNK_CHARS) -> List[str]:
    """~`size`-char chunks of the body, each led by the unit's heading (its first line).

    🔴 No chunk may be (almost) just the heading. The first build on real guides had chunks like
    "## C. 잡 레시피\n## C. 잡 레시피" — the heading twice (the indexed text was heading + a body that
    already starts with it) and nothing else, because a short paragraph was flushed as its own
    chunk. A near-empty text embeds near the centre of the space and matched any query: a date
    question and a login question both got the batch-job recipe first (measured, live). So: the
    heading is stripped from the body once, a chunk is flushed only when it holds at least half a
    chunk, and a tiny tail joins the previous chunk."""
    text = (text or "").strip()
    if not text:
        return []
    if "\n" not in text:
        # one line: a markdown heading alone ("## Title" — hashes then a space) is not indexed
        # (below); any other one-liner — a past case is one line, and may start "#123 …" — is
        # chunked as plain text
        if re.match(r"#{1,6}\s", text):
            return []
        return [text[i:i + size] for i in range(0, len(text), size)]
    head = text.split("\n", 1)[0].strip()[:200]
    body = text
    while body.startswith(head):                       # the heading, once or twice
        body = body[len(head):].lstrip()
    if not body:
        # a heading with no body of its own (its content sits in sub-sections, indexed separately)
        # is not indexed at all: "## C. 잡 레시피" alone was the top hit for unrelated Korean
        # questions (similarity ≈ 0.55, live). BM25 still finds it by its words.
        return []
    out, cur = [], ""
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        if not para:
            continue
        if cur and len(cur) + len(para) > size and len(cur) >= size // 2:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
        while len(cur) > size * 1.5:
            out.append(cur[:size])
            cur = cur[size:]
    if cur:
        if out and len(cur) < size // 4:
            out[-1] = f"{out[-1]}\n\n{cur}"
        else:
            out.append(cur)
    return [f"{head}\n{c}" for c in out]


# ------------------------------------------------------------------ backends ----

# Models fastembed does not list, registered from their repo's own ONNX export. bge-m3's dense
# vector is the CLS token, normalised (verified in review against the export's sentence output).
CUSTOM_MODELS = {
    "BAAI/bge-m3": dict(pooling="CLS", normalization=True, dim=1024, model_file="onnx/model.onnx",
                        additional_files=["onnx/model.onnx_data", "onnx/Constant_7_attr__value"],
                        license="mit", size_in_gb=MODEL_SIZE_GB),
}


def _register_model() -> None:
    """Register MODEL_NAME with fastembed when it is one of CUSTOM_MODELS and not built in.
    Idempotent. A model that is neither fails in TextEmbedding() — logged, BM25 (fail closed)."""
    from fastembed import TextEmbedding
    spec = CUSTOM_MODELS.get(MODEL_NAME)
    if spec is None or any(m["model"] == MODEL_NAME for m in TextEmbedding.list_supported_models()):
        return
    from fastembed.common.model_description import ModelSource, PoolingType
    spec = dict(spec)
    TextEmbedding.add_custom_model(MODEL_NAME, pooling=PoolingType[spec.pop("pooling")],
                                   sources=ModelSource(hf=MODEL_NAME), **spec)


def _embed(texts: List[str]) -> List[List[float]]:
    if _embedder_override is not None:
        return _embedder_override(texts)
    model = _state.get("model")
    if model is None:
        with _init_lock:
            model = _state.get("model")
            if model is None:
                from fastembed import TextEmbedding
                _register_model()
                model = TextEmbedding(MODEL_NAME, threads=EMBED_THREADS, cache_dir=str(_root() / "models"))
                _state["model"] = model
    return [list(map(float, v)) for v in model.embed(texts, batch_size=32)]


def _version_file(collection: str) -> Path:
    return _root() / f"version.{collection}"


def _read_version(collection: str) -> str:
    try:
        return _version_file(collection).read_text().strip()
    except OSError:
        return ""


def _bump_version(collection: str) -> None:
    """Writer: tell every reader process THIS collection changed (atomic replace). Per collection,
    so a finished ticket (a lessons change) does not make every guide search reopen. The
    writer's own client already sees its write — it records the new version as seen, or its next
    query would close the client under another thread (review)."""
    import uuid
    _root().mkdir(parents=True, exist_ok=True)
    version = uuid.uuid4().hex
    tmp = _root() / f".version.{collection}.{os.getpid()}.tmp"
    tmp.write_text(version)
    os.replace(tmp, _version_file(collection))
    with _client_cond:
        _state.setdefault("versions", {})[collection] = version   # type: ignore[index]


@contextmanager
def _use(name: str):
    """The collection, for the duration of one operation. 🔴 A Chroma client caches its view of the
    store: a READER process that opened it before the writer changed the index kept answering
    from the old chunks (measured in review — `count()` was current, the query was not, so the
    coverage guard passed and every unit got the floor score). The writer bumps the collection's
    version file after each change; a reader that sees a new version CLOSES its client and
    reopens — but only when no other thread is inside an operation with it, and without waiting
    for one (review: closing it under a running sync killed the sync mid-write and sent concurrent
    queries to BM25).
    ⚠️ Not `SharedSystemClient.clear_system_cache()`: that only forgets the old client — measured
    128 MB → 392 MB over 30 reopens, and it did not even show the other process's add;
    `close()` + reopen: 128 → 144 MB, and it does (review)."""
    global _client_users
    with _client_cond:
        version = _read_version(name)
        seen: Dict[str, str] = _state.setdefault("versions", {})   # type: ignore[assignment]
        client = _state.get("client")
        if client is not None and name in seen and seen[name] != version:
            if _client_users:
                # someone is mid-operation (a long build, say): never close under them, and
                # never make this query wait for them — answer from the current view now, reopen
                # on a later call when the client is free
                version = seen[name]
            else:
                try:
                    client.close()
                except Exception as e:  # noqa: BLE001
                    logger.debug("[Semantic] closing the old client: %s", e)
                client = None
                seen.clear()
        if client is None:
            import chromadb
            _root().mkdir(parents=True, exist_ok=True)
            client = chromadb.PersistentClient(path=str(_root() / "chroma"))
            _state["client"] = client
        seen[name] = version
        _client_users += 1
    try:
        yield client.get_or_create_collection(name, metadata={"hnsw:space": "cosine",
                                                               "hnsw:num_threads": EMBED_THREADS})
    finally:
        with _client_cond:
            _client_users -= 1
            _client_cond.notify_all()


def _collection(name: str):
    """A collection handle outside an operation — tests and one-off reads only."""
    with _use(name) as col:
        return col


def available() -> bool:
    if not enabled():
        return False
    if _state.get("unavailable"):
        return False
    try:
        if _embedder_override is None:
            import chromadb  # noqa: F401
            import fastembed  # noqa: F401
        return True
    except Exception as e:  # noqa: BLE001
        _state["unavailable"] = True
        logger.warning("[Semantic] unavailable, BM25 only: %s", e)
        return False


# ------------------------------------------------------------------ write side (sync job) ----

def sync(collection: str, units: Dict[str, str]) -> tuple:
    """Make `collection` hold `units` ({unit_id: text}). Upserts by id; only units not yet
    (completely) present are embedded. Returns (added, removed). Writer: the sync job only.

    - A unit's chunk 0 is written LAST and is its commit mark: a unit without it (a build killed
      mid-unit) does not count as indexed and is embedded again — same id, same text, same
      chunking, so the upsert overwrites every chunk it left (review: a crash at a batch boundary
      left 6 of 20 chunks counted as a complete unit).
    - Empty `units` never wipes the collection, and one sync deletes at most
      MAX_SYNC_DELETE_SHARE of the units: a source that failed to read (`_load()` returns [] on
      a broken JSON, an unreadable guide_config) must not cost a full re-embed (review) — hours
      with bge-m3.
    - Written in batches of WRITE_BATCH chunks: units complete as their chunk 0 lands, so a
      stop or a kill (stop.sh SIGKILLs after 25 s) loses at most one batch of a long build.
    """
    with _lock, _use(collection) as col:
        have = col.get(include=[])
        chunk_ids: Dict[str, List[str]] = {}
        for cid in have["ids"]:
            chunk_ids.setdefault(cid.rsplit(":", 1)[0], []).append(cid)
        complete = {u for u, cids in chunk_ids.items() if f"{u}:0" in cids}
        units = {u: t for u, t in units.items() if chunks(t)}      # an empty text has nothing to embed
        if not units:
            if chunk_ids:
                logger.warning("[Semantic] %s: source returned no units — kept the index as is", collection)
            return 0, 0
        gone = [u for u in complete if u not in units]
        if complete and len(gone) > max(20, MAX_SYNC_DELETE_SHARE * len(complete)):
            logger.warning("[Semantic] %s: %d of %d units would be deleted — not deleting (source read "
                           "problem?)", collection, len(gone), len(complete))
            gone = []
        # + leftovers of a half-written unit whose source has since changed (it will never complete)
        orphans = [u for u in chunk_ids if u not in complete and u not in units]
        drop = [cid for u in gone + orphans for cid in chunk_ids[u]]
        for s0 in range(0, len(drop), 2000):
            col.delete(ids=drop[s0:s0 + 2000])
        new = [u for u in units if u not in complete]
        ids, docs, metas = [], [], []
        for u in new:
            parts = chunks(units[u])
            for j in list(range(1, len(parts))) + [0]:          # chunk 0 last = the commit mark
                ids.append(f"{u}:{j}")
                docs.append(parts[j])
                metas.append({"unit": u, "n": len(parts)})
        if len(ids) > WRITE_BATCH:
            logger.info("[Semantic] %s: embedding %d chunks of %d units", collection, len(ids), len(new))
        for n, s0 in enumerate(range(0, len(ids), WRITE_BATCH), 1):
            e = s0 + WRITE_BATCH
            col.upsert(ids=ids[s0:e], embeddings=_embed(docs[s0:e]), documents=docs[s0:e], metadatas=metas[s0:e])
            if n % 10 == 0:
                logger.info("[Semantic] %s: %d / %d chunks", collection, min(e, len(ids)), len(ids))
        if new or gone or orphans:
            _bump_version(collection)
        return len(new), len(gone)


def guide_units() -> Dict[str, str]:
    from app.services import sdk_memory_tools
    return {unit_id(h.body): f"{h.header or ''}\n{h.body}"
            for h in sdk_memory_tools.load_rule_parts(None, include_archive=True, include_core=True)}


# Collections whose source was retired: dropped in every format (the JSON past cases, 2026-10-15).
RETIRED_BASES = frozenset({"ticket_cases"})


def drop_old_formats() -> List[str]:
    """Collections of an earlier chunk/model format (same base name, other suffix), and every
    collection of a retired source (`RETIRED_BASES`)."""
    current = {GUIDES, LESSONS}
    bases = {n.rsplit("-", 1)[0] for n in current} | RETIRED_BASES
    dropped = []
    with _lock, _use(GUIDES):
        client = _state["client"]
        for col in client.list_collections():
            name = getattr(col, "name", col)
            if name not in current and (name in bases or name.rsplit("-", 1)[0] in bases):
                client.delete_collection(name)
                dropped.append(name)
    return dropped


def sync_all(extra: Optional[Dict[str, Dict[str, str]]] = None) -> dict:
    """The scheduler job: guides (+ `extra` collections the caller loaded, e.g. the lessons from
    MySQL). Cheap when nothing changed (a get + a set diff)."""
    if not available():
        return {}
    out = {}
    try:
        dropped = drop_old_formats()
        if dropped:
            logger.info("[Semantic] dropped collections of an older chunk/model format: %s", dropped)
    except Exception as e:  # noqa: BLE001
        logger.warning("[Semantic] could not drop old-format collections: %s", e)
    # the caller's collections (the lessons) first: a first build of the guides takes hours with
    # bge-m3, and the lessons are where the model's gain was measured
    sources = [(name, (lambda u=u: u)) for name, u in (extra or {}).items()]
    sources += [(GUIDES, guide_units)]
    for name, units in sources:
        try:
            added, removed = sync(name, units())
            out[name] = (added, removed)
            if added or removed:
                logger.info("[Semantic] %s: +%d / -%d units", name, added, removed)
        except Exception as e:  # noqa: BLE001 — the next run retries; search falls back to BM25
            logger.warning("[Semantic] sync of %s failed: %s", name, e)
    return out


# ------------------------------------------------------------------ read side ----

def vector_scores(collection: str, query: str, ids: Sequence[str],
                  indexable: Optional[set] = None, restrict: bool = False) -> Optional[Dict[str, float]]:
    """Cosine similarity of `query` to each unit in `ids` (best chunk), or None when semantic
    search cannot answer for these units (see module docstring). A unit outside the nearest
    QUERY_CHUNKS chunks gets the lowest similarity seen — fine for the ranking, but NOT a measured
    similarity: use `close_units` for any threshold (review: comparing that filler with the floor
    made every unit a candidate whenever the 400th chunk was ≥ 0.5)."""
    if not query.strip() or not ids or not available():
        return None
    try:
        with _use(collection) as col:
            return _vector_scores(col, query, ids, indexable, restrict)
    except Exception as e:  # noqa: BLE001
        logger.warning("[Semantic] query failed, BM25 only: %s", e)
        return None


def _vector_scores(col, query: str, ids: Sequence[str], indexable: Optional[set] = None,
                   restrict: bool = False) -> Optional["Scores"]:
    """`restrict`: query only the chunks of `ids` (a metadata filter). For a collection shared by
    callers that may each see only a slice of it — the lessons of every project: unfiltered, the
    nearest QUERY_CHUNKS chunks of the whole fleet's lessons crowd out this project's own once
    there are a few hundred (review repro: a 0.68-close lesson fell outside and was dropped)."""
    total = col.count()
    if not total:
        return None
    # units that cannot be indexed (a heading with no body) are not "missing" (review: four guides
    # fell permanently under the guard and silently used BM25 only)
    wanted = set(ids) if indexable is None else set(ids) & indexable
    if not wanted:
        return None
    # before the query embedding: during an hours-long first build every search would pay for
    # an embedding whose result is then thrown away (review)
    if len(_indexed_units(col, wanted)) < MIN_COVERAGE * len(wanted):
        return None                       # index not (yet) built for these units
    kwargs = {"where": {"unit": {"$in": sorted(set(ids))}}} if restrict and ids else {}
    res = col.query(query_embeddings=_embed([query[:QUERY_MAX_CHARS]]), n_results=min(QUERY_CHUNKS, total),
                    include=["metadatas", "distances"], **kwargs)
    best: Dict[str, float] = {}
    for meta, dist in zip(res["metadatas"][0], res["distances"][0]):
        u = (meta or {}).get("unit")
        if u:
            best[u] = max(best.get(u, -1.0), 1.0 - float(dist))
    floor = min(best.values()) if best else 0.0
    return Scores({u: best.get(u, floor) for u in ids}, retrieved=best)


class Scores(dict):
    """unit → similarity for ranking, carrying the similarities actually retrieved (no filler)."""

    def __init__(self, data, retrieved):
        super().__init__(data)
        self.retrieved = retrieved


def close_units(scores: Dict[str, float], min_similarity: float) -> set:
    """Units whose MEASURED similarity is ≥ `min_similarity` — never the filler a unit outside the
    nearest chunks gets for ranking (review). Carried on the result, so threads cannot mix."""
    got = getattr(scores, "retrieved", {})
    return {u for u in scores if u in got and got[u] >= min_similarity}


def _indexed_units(col, wanted: set) -> set:
    """Units whose chunk 0 — written last, the commit mark — exists."""
    got = set()
    lst = sorted(wanted)
    for s in range(0, len(lst), 500):
        res = col.get(ids=[f"{u}:0" for u in lst[s:s + 500]], include=[])
        got |= {i.rsplit(":", 1)[0] for i in res["ids"]}
    return got


def _norm(values: Sequence[float]) -> List[float]:
    lo, hi = min(values), max(values)
    return [(v - lo) / (hi - lo) if hi > lo else 0.0 for v in values]


def fuse(bm25: Sequence[float], vec: Sequence[float], weight: float = BM25_WEIGHT) -> List[float]:
    """weight·norm(BM25) + (1-weight)·norm(vector) — the measured mix."""
    return [weight * b + (1 - weight) * v for b, v in zip(_norm(bm25), _norm(vec))]


CASE_MIN_SIMILARITY = 0.6     # a lesson with no shared word must be at least this close to be
                               # injected (a prompt section, not a ranking — noise costs). Chosen for the
                               # retired JSON cases (not calibrated); checked with bge-m3 (2026-10-17, 120
                               # project-70 lessons, 60 rewritten tickets): the right lesson's median 0.800
                               # (lowest 10 % ≤ 0.734), 60 / 60 kept at 0.6 (59 at 0.65); 10 off-domain
                               # queries reach at most 0.483, 12 uncovered development topics 0.562 over
                               # 150 lessons → no hit at 0.6 (6 / 12 at 0.5). The nearest WRONG lesson's median is
                               # 0.669 — the floor does not separate right from wrong; the ranking does.


def hybrid_rank(collection: str, query: str, bodies: Sequence[str], bm25: Sequence[float],
                min_similarity: float = GUIDE_MIN_SIMILARITY, restrict: bool = False) -> Optional[List[tuple]]:
    """[(score, index)] best-first over the CANDIDATES — BM25 hits plus units at least
    `min_similarity` close — or None → the caller keeps BM25. Units that are neither are left
    out: a ranking of everything made the guide tool return top_k bodies for any query, and the
    per-ticket selection fill its whole budget (review)."""
    ids = [unit_id(b) for b in bodies]
    vec = vector_scores(collection, query, ids, indexable={u for u, b in zip(ids, bodies) if chunks(b)},
                        restrict=restrict)
    if vec is None:
        return None
    scores = fuse(list(bm25), [vec[i] for i in ids])
    close = close_units(vec, min_similarity)
    keep = [i for i in range(len(bodies)) if bm25[i] > 0 or ids[i] in close]
    return sorted(((scores[i], i) for i in keep), key=lambda x: -x[0])


def reset_for_tests() -> None:
    _state.clear()

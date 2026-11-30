import os
import re
import time
import json
import hashlib
import threading
import warnings
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Any
from cachetools import TTLCache
from pydantic import BaseModel, Field
from qdrant_client import QdrantClient
from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import PromptTemplate
from config import settings

# === CONFIG ===
QDRANT_COLLECTION = getattr(settings, "qdrant_collection", "resume_vectors")
BATCH_SIZE = 10

def resolve_groq_model(api_key: str) -> str:
    env_model = settings.model_name
    if env_model:
        return env_model
    try:
        from groq import Groq
        client = Groq(api_key=api_key)
        available = [m.id for m in client.models.list().data]
        candidates = [
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
            "llama-3.3-70b-versatile",
            "llama-3.1-70b-versatile",
            "llama-3.1-8b-instant",
            "qwen/qwen3.8-27b"
        ]
        for c in candidates:
            if c in available:
                print(f"⚡ Active Groq model resolved: {c}")
                return c
        for m in available:
            if "whisper" not in m and "guard" not in m:
                return m
    except Exception as e:
        print(f"⚠️ Could not query Groq models list ({e}), falling back to default.")
    return "openai/gpt-oss-120b"

GROQ_MODEL = None

# === Pydantic Schema for Output ===
class CandidateScore(BaseModel):
    id: str = Field(description="The document ID of the candidate")
    score: int = Field(ge=1, le=100, description="Match score from 1 to 100")

class CandidateScores(BaseModel):
    results: List[CandidateScore]

parser = PydanticOutputParser(pydantic_object=CandidateScores)

# === Prompt Template for Batch Candidate Ranking ===
prompt = PromptTemplate(
    input_variables=["job_description", "candidates", "format_instructions"],
    template="""You are an expert talent recruitment evaluator. Your goal is to assess candidate profiles against a job description and output objective, reliable match scores from 1 to 100.

---

### Job Description:
{job_description}

---

### Candidate Profiles to Evaluate:
{candidates}

Each candidate record provides:
- id: unique candidate identifier
- skills: array of verified technical competencies and tools
- roles: past job titles and domain responsibilities
- experience: total years of professional career experience

---

### Scoring Calibration Rubric:
- 90 - 100 (Exceptional / Ideal Match): Candidate has strong alignment with core required technologies, relevant job titles, AND satisfies or exceeds any requested experience.
- 75 - 89 (Strong Fit): Strong core competencies and relevant background, with only minor gaps in secondary/nice-to-have tools.
- 50 - 74 (Moderate Fit): Has partial skills or transferable background, but noticeable gaps in core requirements or below requested experience.
- 1 - 49 (Mismatch): Fundamentally different specialization (e.g. frontend developer applying for a cloud DevOps or ML role).

### Evaluation Guidelines:
1. Semantic & Ecosystem Equivalence: Recognize standard tech synonyms and parent ecosystems (e.g., K8s = Kubernetes, Postgres = PostgreSQL, ML/Stats = Data Science, GCP/AWS = Cloud).
2. Experience Requirement is a Minimum (Never a Ceiling):
   - When the JD specifies an experience requirement (e.g., 'N years of experience'):
     * Candidates where experience >= N must receive an experience bonus and score in the high brackets (85-98) if skills align.
     * Candidates where experience < N should receive an experience penalty.
     * NEVER apply an 'over-qualification' penalty when a candidate has more years than requested.
   - When no experience requirement is mentioned, score based strictly on technical competence and role alignment.
3. Holistic Seniority: Senior candidates (10+ years) with strong foundational languages (e.g. Python, SQL, Java) adapt quickly to adjacent libraries; do not disqualify them for missing a single secondary tool.
4. Objectivity: Base scores purely on the provided evidence.

---

Return your result using this exact structure:
{format_instructions}
"""
)

# === Lazy Loaded Clients, Models, and Bounded Search Cache ===
_qdrant_client = None
_embedder = None
_embedder_lock = threading.Lock()
_chain_lock = threading.Lock()
_chain = None
search_cache: TTLCache = TTLCache(maxsize=30, ttl=3600)
_search_cache_lock = threading.Lock()

def clear_search_cache() -> None:
    """Clear bounded search cache when candidates are uploaded or deleted."""
    with _search_cache_lock:
        search_cache.clear()

def get_qdrant_client():
    global _qdrant_client
    if _qdrant_client is None:
        _qdrant_client = QdrantClient(
            url=settings.qdrant_host,
            api_key=settings.qdrant_api_key or None,
            timeout=30.0,
            check_compatibility=False,
        )
    return _qdrant_client

def get_embedder():
    global _embedder
    if _embedder is None:
        with _embedder_lock:
            if _embedder is None:
                from fastembed import TextEmbedding
                _embedder = TextEmbedding(model_name=settings.embedding_model)
    return _embedder

def encode_text(text: str, is_query: bool = False) -> List[float]:
    """Encode a job description or resume text using FastEmbed (ONNX, no PyTorch)."""
    embedder = get_embedder()
    if is_query and hasattr(embedder, "query_embed"):
        vec = next(embedder.query_embed([text]))
        return vec.tolist()
    if hasattr(embedder, "passage_embed"):
        vec = next(embedder.passage_embed([text]))
        return vec.tolist()
    vec = next(embedder.embed([text]))
    return vec.tolist()

_llm = None
_chain = None

def get_llm(model_override: str = None):
    global _llm, GROQ_MODEL
    current_key = settings.search_api_key
    with _chain_lock:
        if model_override:
            GROQ_MODEL = model_override
            from langchain_groq import ChatGroq
            _llm = ChatGroq(
                model=GROQ_MODEL,
                temperature=0,
                max_tokens=4096,
                api_key=current_key
            )
            return _llm

        if _llm is None:
            GROQ_MODEL = resolve_groq_model(current_key)
            from langchain_groq import ChatGroq
            _llm = ChatGroq(
                model=GROQ_MODEL,
                temperature=0,
                max_tokens=4096,
                api_key=current_key
            )
        return _llm

def get_chain(force_refresh: bool = False):
    global _chain
    if _chain is None or force_refresh:
        llm = get_llm()
        with _chain_lock:
            if _chain is None or force_refresh:
                _chain = prompt | llm | parser
    return _chain

def run_search_pipeline(job_description: str, top_k: int = 10) -> List[Dict[str, Any]]:
    """
    Search Qdrant and re-rank with Groq.
    Returns card-ready candidate dicts hydrated directly from Qdrant payloads + Groq scores
    so callers do not need a secondary PostgreSQL SELECT.
    """
    # Respect the top_k requested by recruiter from frontend slider (clamped between 3 and 30)
    target_k = max(3, min(top_k, 30))

    # Budget JD token length to keep prompts well within Groq rate limits
    clean_jd = (job_description or "").strip()[:2000]

    # Check bounded TTLCache for instant repeat searches (<10ms)
    cache_key = hashlib.sha256(f"{clean_jd.lower()}::{target_k}".encode("utf-8")).hexdigest()
    with _search_cache_lock:
        cached = search_cache.get(cache_key)
        if cached is not None:
            return cached

    qdrant = get_qdrant_client()
    chain = get_chain()

    query_vector = encode_text(clean_jd, is_query=True)

    # Step 1: Broad semantic retrieval via Qdrant for target_k candidates
    search_results = qdrant.query_points(
        collection_name=QDRANT_COLLECTION,
        query=query_vector,
        score_threshold=0.35,
        with_payload=True,
        limit=target_k,
    ).points

    if not search_results:
        # Fallback without strict threshold
        search_results = qdrant.query_points(
            collection_name=QDRANT_COLLECTION,
            query=query_vector,
            with_payload=True,
            limit=target_k,
        ).points

    # Map Qdrant vector scores and card payloads for zero-Postgres search rendering
    vector_scores = {}
    payload_cards = {}
    for p in search_results:
        payload = p.payload or {}
        doc_id = payload.get("document_id")
        if doc_id:
            raw_score = getattr(p, "score", 0.65) or 0.65
            scaled = int(min(98, max(45, raw_score * 100)))
            vector_scores[doc_id] = scaled
            payload_cards[doc_id] = {
                "document_id": doc_id,
                "name": payload.get("name") or "Candidate",
                "email": payload.get("email") or "N/A",
                "mobile_number": payload.get("mobile_number") or "N/A",
                "years_experience": float(payload.get("experience") or 0.0),
                "skills": payload.get("skills") or [],
                "prev_roles": payload.get("roles") or [],
                "location": payload.get("location") or "Remote / Hybrid",
            }

    # Step 2: Extract structured candidate payload for LLM evaluation (exactly target_k candidates)
    candidate_payloads = [
        {
            "id": p.payload.get("document_id"),
            "skills": (p.payload.get("skills") or [])[:25],
            "roles": (p.payload.get("roles") or [])[:5],
            "experience": p.payload.get("experience", 0),
        }
        for p in search_results
        if p.payload and p.payload.get("document_id")
    ]

    def _evaluate_batch(batch_idx: int, batch: List[Dict]) -> List[CandidateScore]:
        batch_num = batch_idx + 1
        local_chain = chain
        batch_scores: List[CandidateScore] = []
        batch_seen = set()

        success = False
        for attempt in range(2):
            try:
                result = local_chain.invoke({
                    "job_description": clean_jd,
                    "candidates": json.dumps(batch),
                    "format_instructions": parser.get_format_instructions()
                })
                for r in result.results:
                    if r.id not in batch_seen:
                        batch_scores.append(r)
                        batch_seen.add(r.id)
                success = True
                break
            except Exception as e:
                err_str = str(e).lower()
                # If Groq 429 rate limit is encountered, wait and retry smoothly
                if "rate_limit" in err_str or "429" in err_str or "rate limit" in err_str:
                    wait_time = 3.0
                    match = re.search(r"try again in ([\d\.]+)s", err_str)
                    if match:
                        wait_time = float(match.group(1)) + 0.5
                    print(f"⚠️ Groq 8k TPM rate limit reached on Batch {batch_num}. Pausing for {wait_time:.1f}s before retry...")
                    time.sleep(wait_time)
                    continue
                elif "model_not_found" in err_str or "does not exist" in err_str:
                    print(f"⚠️ Model '{GROQ_MODEL}' unavailable. Switching to 'openai/gpt-oss-120b'...")
                    get_llm(model_override="openai/gpt-oss-120b")
                    local_chain = get_chain(force_refresh=True)
                    continue
                else:
                    # Non-rate-limit parsing error: try regex recovery from raw LLM output
                    print(f"⚠️ Batch {batch_num} parsing warning ({e}). Using resilient recovery...")
                    try:
                        llm = get_llm()
                        raw_response = (prompt | llm).invoke({
                            "job_description": clean_jd,
                            "candidates": json.dumps(batch),
                            "format_instructions": parser.get_format_instructions()
                        })
                        raw_text = raw_response.content if hasattr(raw_response, 'content') else str(raw_response)
                        matches = re.findall(r'\{\s*"id"\s*:\s*"([^"]+)"\s*,\s*"score"\s*:\s*(\d+)\s*\}', raw_text)
                        if matches:
                            for cid, sc in matches:
                                if cid not in batch_seen:
                                    batch_scores.append(CandidateScore(id=cid, score=int(sc)))
                                    batch_seen.add(cid)
                            success = True
                    except Exception as rec_err:
                        print(f"⚠️ Resilient raw recovery failed: {rec_err}")
                    break

        if not success:
            # Fall back to Qdrant semantic vector similarity score if LLM was rate-limited
            for c in batch:
                cid = c["id"]
                if cid not in batch_seen:
                    sc = vector_scores.get(cid, 65)
                    batch_scores.append(CandidateScore(id=cid, score=sc))
                    batch_seen.add(cid)

        return batch_scores

    all_ranked = []
    seen_ids = set()

    # Step 3: Batch evaluation (parallelized across batches when >1 batch)
    batches = [
        candidate_payloads[i:i + BATCH_SIZE]
        for i in range(0, len(candidate_payloads), BATCH_SIZE)
    ]

    if len(batches) == 1:
        batch_outputs = [_evaluate_batch(0, batches[0])]
    elif len(batches) > 1:
        with ThreadPoolExecutor(max_workers=min(3, len(batches))) as executor:
            batch_outputs = list(executor.map(lambda args: _evaluate_batch(*args), enumerate(batches)))
    else:
        batch_outputs = []

    for batch_scores in batch_outputs:
        for r in batch_scores:
            if r.id not in seen_ids:
                all_ranked.append(r)
                seen_ids.add(r.id)

    # Step 4: Include any remaining candidates from Qdrant vector search if needed
    for p in search_results:
        doc_id = p.payload.get("document_id") if p.payload else None
        if doc_id and doc_id not in seen_ids:
            all_ranked.append(CandidateScore(id=doc_id, score=vector_scores.get(doc_id, 55)))
            seen_ids.add(doc_id)

    ranked_scores = sorted(all_ranked, key=lambda x: x.score, reverse=True)[:target_k]
    final_results = []
    for item in ranked_scores:
        card = payload_cards.get(item.id)
        if card:
            final_results.append({**card, "score": round(float(item.score), 2)})
    with _search_cache_lock:
        search_cache[cache_key] = final_results
    return final_results

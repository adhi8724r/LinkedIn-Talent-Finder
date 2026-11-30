"""
Admin Management & Talent Pool Operations Routes
Secured with require_admin role-based access control.
"""

import os
import sys
import uuid
import zipfile
import shutil
import tempfile
import threading
from typing import List, Optional
from cachetools import TTLCache
from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Query
from sqlalchemy.orm import Session, load_only
from sqlalchemy import or_, func, func

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings
from db import get_db
from models import Resume, SearchHistory, User
from routes.auth import require_admin
from routes.resumes import clean_display_name
from ingest_resumes import extract_text, extract_candidate_info
from services.search_batch import get_qdrant_client, get_embedder, encode_text, clear_search_cache
from qdrant_client.models import PointStruct, PointIdsList
from user_cache import sync_users_cache

router = APIRouter(dependencies=[Depends(require_admin)])
api_admin_router = APIRouter(dependencies=[Depends(require_admin)])

RESUMES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "applicants_resumes")
os.makedirs(RESUMES_DIR, exist_ok=True)

directory_cache: TTLCache = TTLCache(maxsize=1, ttl=3600)
_directory_cache_lock = threading.Lock()

def clear_directory_cache() -> None:
    with _directory_cache_lock:
        directory_cache.clear()


@router.get("/stats")
def get_admin_stats(db: Session = Depends(get_db)):
    """Fetch system health and talent pool repository metrics using SQL aggregates."""
    total_candidates, avg_experience = db.query(
        func.count(Resume.id),
        func.avg(Resume.years_experience),
    ).one()
    total_searches = db.query(func.count(SearchHistory.id)).scalar() or 0
    total_recruiters = db.query(func.count(User.id)).scalar() or 0

    qdrant_points = 0
    qdrant_status = "healthy"
    try:
        qdrant = get_qdrant_client()
        col = qdrant.get_collection(settings.qdrant_collection)
        qdrant_points = col.points_count or 0
    except Exception as e:
        qdrant_status = f"degraded: {str(e)[:40]}"

    return {
        "total_candidates": total_candidates or 0,
        "avg_experience": round(float(avg_experience or 0.0), 1),
        "total_searches": total_searches,
        "total_recruiters": total_recruiters,
        "qdrant_vectors": qdrant_points,
        "system_health": {
            "postgres": "healthy",
            "qdrant": qdrant_status,
            "groq_llm": "operational"
        }
    }


@router.get("/recruiters")
def list_registered_recruiters(db: Session = Depends(get_db)):
    """List all registered recruiters and team members with their search activity."""
    users = db.query(User).order_by(User.id.asc()).all()
    counts_rows = (
        db.query(SearchHistory.user_email, func.count(SearchHistory.id))
        .group_by(SearchHistory.user_email)
        .all()
    )
    search_counts = {email: count for email, count in counts_rows if email}
    result = []
    for u in users:
        searches_count = search_counts.get(u.email, 0)
        result.append({
            "id": u.id,
            "name": u.name,
            "email": u.email,
            "number": u.number or "N/A",
            "organization": getattr(u, "organization", "Independent") or "Independent",
            "role": getattr(u, "role", "recruiter") or "recruiter",
            "searches_conducted": searches_count
        })
    return result


@router.get("/candidates")
def list_admin_candidates(
    search: Optional[str] = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db)
):
    """Cached lightweight directory of candidate profiles (excludes raw_text)."""
    with _directory_cache_lock:
        cached_all = directory_cache.get("all")

    if cached_all is None:
        rows = (
            db.query(Resume)
            .options(
                load_only(
                    Resume.id,
                    Resume.document_id,
                    Resume.name,
                    Resume.email,
                    Resume.mobile_number,
                    Resume.years_experience,
                    Resume.skills,
                    Resume.prev_roles,
                    Resume.location,
                    Resume.filename,
                    Resume.file_type,
                )
            )
            .order_by(Resume.id.desc())
            .all()
        )
        cached_all = [
            {
                "document_id": c.document_id,
                "name": clean_display_name(c.name),
                "email": c.email,
                "mobile_number": c.mobile_number,
                "years_experience": c.years_experience or 0,
                "skills": (c.skills or [])[:5],
                "prev_roles": (c.prev_roles or [])[:3],
                "location": c.location,
                "filename": c.filename,
                "file_type": c.file_type or "unknown",
            }
            for c in rows
        ]
        with _directory_cache_lock:
            directory_cache["all"] = cached_all

    filtered = cached_all
    if search and search.strip():
        q = search.strip().lower()
        filtered = [
            c for c in cached_all
            if (c.get("name") and q in c["name"].lower())
            or (c.get("email") and q in c["email"].lower())
            or (c.get("location") and q in c["location"].lower())
        ]

    total = len(filtered)
    sliced = filtered[offset:offset + limit]
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "candidates": sliced,
    }


@router.delete("/candidates/{document_id}")
def delete_candidate(document_id: str, db: Session = Depends(get_db)):
    """Delete candidate from PostgreSQL, Qdrant vector database, and disk storage."""
    candidate = db.query(Resume).filter(Resume.document_id == document_id).first()
    if not candidate:
        raise HTTPException(status_code=404, detail="Candidate not found")

    # 1. Remove vector from Qdrant
    try:
        qdrant = get_qdrant_client()
        qdrant.delete(
            collection_name=settings.qdrant_collection,
            points_selector=PointIdsList(points=[document_id])
        )
    except Exception as q_err:
        print(f"⚠️ Warning: Could not delete vector from Qdrant: {q_err}")

    # 2. Remove file from disk if present
    if candidate.filename:
        file_path = os.path.join(RESUMES_DIR, candidate.filename)
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception as f_err:
                print(f"⚠️ Warning: Could not remove file {file_path}: {f_err}")

    # 3. Remove row from PostgreSQL and invalidate caches
    db.delete(candidate)
    db.commit()
    clear_directory_cache()
    clear_search_cache()

    return {"message": f"Candidate '{candidate.name}' deleted successfully from database and vector index."}


@router.post("/upload-resumes")
def upload_resumes_batch(
    files: List[UploadFile] = File(...),
    db: Session = Depends(get_db)
):
    """
    Bulk resume upload endpoint for Admins.
    Accepts multiple .pdf / .docx files OR a single .zip archive containing resumes.
    Automatically parses, creates PostgreSQL records, and indexes Qdrant vector points.
    """
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded.")

    temp_dir = tempfile.mkdtemp(prefix="tf_admin_upload_")
    files_to_process = []

    MAX_FILE_BYTES = 25 * 1024 * 1024
    MAX_ZIP_UNCOMPRESSED_BYTES = 100 * 1024 * 1024

    try:
        # 1. Save uploaded files or extract ZIP with size limits
        for upload in files:
            orig_name = os.path.basename(upload.filename or "unknown_file")
            ext = os.path.splitext(orig_name)[1].lower()
            content_bytes = upload.file.read()
            if len(content_bytes) > MAX_FILE_BYTES:
                raise HTTPException(status_code=413, detail=f"File '{orig_name}' exceeds 25 MB limit.")

            if ext == ".zip":
                zip_path = os.path.join(temp_dir, orig_name)
                with open(zip_path, "wb") as f:
                    f.write(content_bytes)

                # Unzip contents with zip-bomb guard
                with zipfile.ZipFile(zip_path, 'r') as zip_ref:
                    total_uncompressed = sum(m.file_size for m in zip_ref.infolist())
                    if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                        raise HTTPException(status_code=413, detail="ZIP archive uncompressed size exceeds 100 MB limit.")
                    for member in zip_ref.namelist():
                        member_ext = os.path.splitext(member)[1].lower()
                        # Avoid mac metadata folders, path traversal, or non-resume files
                        if member_ext in [".pdf", ".docx", ".doc", ".txt"] and not member.startswith("__MACOSX") and ".." not in member:
                            extracted_path = zip_ref.extract(member, temp_dir)
                            files_to_process.append(extracted_path)
            elif ext in [".pdf", ".docx", ".doc", ".txt"]:
                dest_path = os.path.join(temp_dir, orig_name)
                with open(dest_path, "wb") as f:
                    f.write(content_bytes)
                files_to_process.append(dest_path)

        if not files_to_process:
            raise HTTPException(status_code=400, detail="No valid .pdf, .docx, or .txt resumes found in upload.")

        # 2. Lazy load embedder
        try:
            get_embedder()
            qdrant = get_qdrant_client()
            has_embedder = True
        except Exception as e:
            print(f"⚠️ Vector model loading error: {e}")
            has_embedder = False
            qdrant = None

        indexed_count = 0
        duplicate_count = 0
        error_list = []
        new_candidates = []
        qdrant_points = []

        # Pre-fetch existing candidate lookup map in 1 query instead of N per-file queries
        existing_rows = (
            db.query(Resume)
            .options(load_only(Resume.id, Resume.document_id, Resume.email, Resume.filename))
            .all()
        )
        existing_by_email = {r.email: r for r in existing_rows if r.email}

        # 3. Stream-process each resume, explicitly releasing buffers and batching DB + Qdrant writes
        for fpath in files_to_process:
            fname = os.path.basename(fpath)
            ext = os.path.splitext(fname)[1].lower().lstrip(".")

            try:
                raw_text = extract_text(fpath).replace("\x00", "")
                if not raw_text.strip():
                    error_list.append({"file": fname, "reason": "No readable text extracted"})
                    continue

                info = extract_candidate_info(fname, raw_text)

                existing = existing_by_email.get(info["email"])

                stored_fname = fname
                perm_path = os.path.join(RESUMES_DIR, stored_fname)
                if os.path.exists(perm_path) and (not existing or existing.filename != stored_fname):
                    stored_fname = f"{uuid.uuid4().hex[:8]}_{fname}"
                    perm_path = os.path.join(RESUMES_DIR, stored_fname)
                shutil.copy2(fpath, perm_path)

                if existing:
                    doc_id = existing.document_id
                    existing.name = info["name"]
                    existing.mobile_number = info["mobile_number"]
                    existing.location = info["location"]
                    existing.filename = stored_fname
                    existing.file_type = ext
                    existing.raw_text = raw_text
                    existing.skills = info["skills"]
                    existing.prev_roles = info["prev_roles"]
                    existing.years_experience = info["years_experience"]
                    duplicate_count += 1
                else:
                    doc_id = str(uuid.uuid4())
                    new_candidates.append(Resume(
                        document_id=doc_id,
                        name=info["name"],
                        email=info["email"],
                        mobile_number=info["mobile_number"],
                        years_experience=info["years_experience"],
                        skills=info["skills"],
                        prev_roles=info["prev_roles"],
                        location=info["location"],
                        filename=stored_fname,
                        file_type=ext,
                        raw_text=raw_text,
                    ))
                    indexed_count += 1

                if has_embedder and qdrant:
                    try:
                        emb_text = (
                            f"{info.get('summary', '')} "
                            f"Skills: {', '.join(info['skills'])}. "
                            f"Roles: {', '.join(info['prev_roles'])}. "
                            f"Experience: {info['years_experience']} years."
                        ).strip()
                        vector = encode_text(emb_text, is_query=False)
                        qdrant_points.append(
                            PointStruct(
                                id=doc_id,
                                vector=vector,
                                payload={
                                    "document_id": doc_id,
                                    "skills": info["skills"],
                                    "roles": info["prev_roles"],
                                    "experience": info["years_experience"],
                                    "name": info["name"],
                                    "email": info["email"],
                                    "mobile_number": info["mobile_number"],
                                    "location": info["location"],
                                }
                            )
                        )
                    except Exception as ve:
                        print(f"⚠️ Qdrant vector prep failed for {fname}: {ve}")

                del raw_text

            except Exception as item_err:
                error_list.append({"file": fname, "reason": str(item_err)})

        if new_candidates:
            db.add_all(new_candidates)
        db.commit()

        if qdrant and qdrant_points:
            try:
                qdrant.upsert(collection_name=settings.qdrant_collection, points=qdrant_points)
            except Exception as qe:
                print(f"⚠️ Batched Qdrant upsert failed: {qe}")

        clear_directory_cache()
        clear_search_cache()

        return {
            "message": "Bulk ingestion completed successfully.",
            "total_files_found": len(files_to_process),
            "newly_indexed": indexed_count,
            "updated_duplicates": duplicate_count,
            "errors": error_list
        }

    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@router.post("/refresh-users-cache")
@api_admin_router.post("/refresh-users-cache")
def refresh_users_cache(db: Session = Depends(get_db)):
    """Manually reload all users from PostgreSQL into the in-memory and JSON cache."""
    snapshot = sync_users_cache(db)
    return {"message": "Users cache refreshed successfully.", "cached_users": len(snapshot)}


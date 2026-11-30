"""
Backfill Migration Script: Re-extracts candidate attributes using Groq LLM
Updates PostgreSQL (resumes_llm) and Qdrant payloads with true experience, skills, roles, and names.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings
from db import SessionLocal
from models import Resume
from ingest_resumes import extract_candidate_info
from services.search_batch import get_qdrant_client

def run_reextraction():
    db = SessionLocal()
    qdrant = get_qdrant_client()
    candidates = db.query(Resume).order_by(Resume.id.asc()).all()

    print(f"🚀 Found {len(candidates)} candidates to re-extract via Groq LLM...")
    updated_count = 0

    for idx, c in enumerate(candidates, 1):
        if not c.raw_text:
            print(f"[{idx}/{len(candidates)}] Skipping {c.name} (No raw text)")
            continue

        print(f"[{idx}/{len(candidates)}] Parsing: {c.filename or c.name} ...")
        old_exp = c.years_experience

        info = extract_candidate_info(c.filename or "resume.pdf", c.raw_text)

        # Update PostgreSQL
        if info.get("name") and info["name"] != "Candidate":
            c.name = info["name"]
        if info.get("email") and "@" in info["email"]:
            c.email = info["email"]
        if info.get("mobile_number") and info["mobile_number"] != "N/A":
            c.mobile_number = info["mobile_number"]

        c.years_experience = info.get("years_experience", old_exp)
        c.skills = info.get("skills", c.skills or [])
        c.prev_roles = info.get("prev_roles", c.prev_roles or [])
        c.location = info.get("location", c.location or "Remote / Hybrid")

        db.commit()

        # Update Qdrant payload if point exists
        if qdrant and c.document_id:
            try:
                qdrant.set_payload(
                    collection_name=settings.qdrant_collection,
                    payload={
                        "experience": c.years_experience,
                        "skills": c.skills,
                        "roles": c.prev_roles,
                        "document_id": c.document_id
                    },
                    points=[c.document_id]
                )
            except Exception as q_err:
                pass

        print(f"   ↳ Result: Name='{c.name}' | Exp: {old_exp} -> {c.years_experience} yrs | Skills: {len(c.skills)}")
        updated_count += 1
        time.sleep(0.15)  # slight pause to respect rate limits

    print(f"\n🎉 Successfully updated {updated_count} candidates using Groq LLM extraction!")

if __name__ == "__main__":
    run_reextraction()


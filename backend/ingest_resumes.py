"""
Resume Ingestion and Vector Indexing Script
Parses resumes from backend/applicants_resumes/ into PostgreSQL and Qdrant.
"""

import os
import sys
import uuid
import json
import re
import time
from collections import deque
from typing import Dict, Any, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import settings
from db import SessionLocal, Base, engine
from models import Resume
from utils.qdrant_client import setup_qdrant, client as qdrant_client
from qdrant_client.models import PointStruct

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz
    except ImportError:
        fitz = None

try:
    import docx
except ImportError:
    docx = None


def extract_text_from_pdf(filepath: str) -> str:
    if not fitz:
        return ""
    text = ""
    with fitz.open(filepath) as doc:
        for page in doc:
            text += page.get_text() + "\n"
    return text.strip()


def extract_text_from_docx(filepath: str) -> str:
    if not docx:
        return ""
    try:
        doc = docx.Document(filepath)
        return "\n".join(p.text for p in doc.paragraphs if p.text).strip()
    except Exception:
        return ""


def extract_text_from_doc(filepath: str) -> str:
    """Extract readable text from legacy .doc files (OLE2 binary or text/RTF fallback)."""
    import subprocess
    try:
        res = subprocess.run(["antiword", filepath], capture_output=True, text=True, timeout=10)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass

    try:
        with open(filepath, "rb") as f:
            data = f.read()
    except Exception:
        return ""

    # If it's actually plain text / HTML / RTF saved as .doc
    if not data.startswith(b"\xd0\xcf\x11\xe0"):
        return data.decode("utf-8", errors="ignore").strip()

    # Pure-Python fallback for OLE2 .doc: extract UTF-16LE and ASCII printable runs
    utf16_runs = re.findall(rb"(?:[\x20-\x7e]\x00){4,}", data)
    ascii_runs = re.findall(rb"[\x20-\x7e\r\n\t]{6,}", data)
    chunks = [r.decode("utf-16le", errors="ignore") for r in utf16_runs]
    if not chunks:
        chunks = [r.decode("ascii", errors="ignore") for r in ascii_runs]
    return "\n".join(c.strip() for c in chunks if c.strip()).strip()


def extract_text(filepath: str) -> str:
    ext = os.path.splitext(filepath)[1].lower()
    text = ""
    if ext == ".pdf":
        text = extract_text_from_pdf(filepath)
    elif ext == ".docx":
        text = extract_text_from_docx(filepath)
    elif ext == ".doc":
        text = extract_text_from_doc(filepath)
    elif ext == ".txt":
        try:
            with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read().strip()
        except Exception:
            text = ""
    return (text or "").replace("\x00", "")


def extract_candidate_info(
    filename: str,
    text: str,
    model_override: Optional[str] = None,
    rpm_tracker: Optional[deque] = None,
    tpm_tracker: Optional[deque] = None,
) -> Dict[str, Any]:
    """
    Extracts structured candidate profile attributes AND a clean semantic summary using Groq LLM.
    Tracks context length (chars / approx tokens), RPM, and TPM with proactive throttling + 429 backoff.
    Falls back gracefully to regex if LLM is unavailable.
    """
    base_name = os.path.splitext(os.path.basename(filename))[0]
    clean_name = re.sub(r"^(Dice_Profile_|Dice_Resume_CV_|Resume[_ -]+|_resume[_ -]+|CV[_ -]+)", "", base_name, flags=re.I)
    clean_name = re.sub(r"\s+20\d\d.*$", "", clean_name).strip()
    clean_name = clean_name.replace("_", " ").replace("+", " ").strip()

    # 1. Primary: Use Groq LLM to analyze and extract structured attributes
    try:
        from groq import Groq
        from services.search_batch import resolve_groq_model

        groq_key = settings.ingest_api_key
        if groq_key:
            model = model_override or resolve_groq_model(groq_key)
            client = Groq(api_key=groq_key)
            context_slice = text[:2800]
            prompt = f"""You are an expert HR talent parser. Analyze the following candidate resume text and extract structured profile attributes.

Resume Text:
\"\"\"{context_slice}\"\"\"

Return ONLY a valid JSON object with these exact keys:
- "name": string (Candidate's real full name. Do not include filename prefixes or extensions. If not clearly stated, return "N/A")
- "email": string (Email address or "N/A")
- "mobile_number": string (Phone number or "N/A")
- "years_experience": float (Total professional work experience in years. If student/intern return 0.5. If fresher return 0.0)
- "skills": list of strings (All relevant technical skills, tools, frameworks, and domain expertise)
- "prev_roles": list of strings (Previous job titles or roles held)
- "location": string (Current city/state/country or "Remote / Hybrid")
- "summary": string (A concise 3-4 sentence semantic profile summarizing the candidate's seniority, core tech stack, domain expertise, and key achievements for vector search matching.)
"""
            approx_prompt_tokens = len(prompt) // 4
            estimated_total_tokens = approx_prompt_tokens + 250

            # Proactive TPM guard (keep safely under 8,000 TPM limit)
            if tpm_tracker is not None:
                while True:
                    now = time.time()
                    while tpm_tracker and now - tpm_tracker[0][0] > 60.0:
                        tpm_tracker.popleft()
                    rolling_tpm = sum(t for _, t in tpm_tracker)
                    if rolling_tpm + estimated_total_tokens <= 7400 or not tpm_tracker:
                        break
                    wait_tpm = 60.5 - (now - tpm_tracker[0][0])
                    if wait_tpm > 0:
                        print(f"   ⏳ TPM guard ({rolling_tpm}/8000 tok/min). Waiting {wait_tpm:.1f}s...")
                        time.sleep(wait_tpm)

            resp = None
            for attempt in range(3):
                try:
                    now = time.time()
                    if rpm_tracker is not None:
                        rpm_tracker.append(now)
                        while rpm_tracker and now - rpm_tracker[0] > 60.0:
                            rpm_tracker.popleft()
                        current_rpm = len(rpm_tracker)
                    else:
                        current_rpm = 1
                    rolling_tpm = sum(t for _, t in tpm_tracker) if tpm_tracker is not None else 0
                    print(
                        f"   ↳ LLM ({model}) | context={len(context_slice)} chars (~{approx_prompt_tokens} tok) | RPM={current_rpm}/30 | TPM={rolling_tpm}/8000"
                    )
                    resp = client.chat.completions.create(
                        model=model,
                        messages=[{"role": "user", "content": prompt}],
                        response_format={"type": "json_object"},
                        temperature=0.0
                    )
                    used_tokens = getattr(getattr(resp, "usage", None), "total_tokens", None) or estimated_total_tokens
                    if tpm_tracker is not None:
                        tpm_tracker.append((time.time(), int(used_tokens)))
                    break
                except Exception as api_err:
                    err_s = str(api_err).lower()
                    if "429" in err_s or "rate_limit" in err_s or "rate limit" in err_s:
                        wait_s = 10.0
                        m = re.search(r"try again in ([\d\.]+)s", err_s)
                        if m:
                            wait_s = float(m.group(1)) + 0.5
                        print(f"   ⏳ Rate limited (429). Waiting {wait_s:.1f}s (attempt {attempt + 1}/3)...")
                        time.sleep(wait_s)
                    else:
                        raise

            if resp is None:
                raise RuntimeError("Groq API retries exhausted")

            raw_json = resp.choices[0].message.content.strip()
            data = json.loads(raw_json)

            name = data.get("name")
            if not name or name.strip().lower() in ["n/a", "candidate", "none", "unknown"]:
                name = clean_name or "Candidate"

            email = data.get("email")
            if not email or "@" not in email or email.strip().lower() in ["n/a", "none"]:
                email_match = re.search(r"[\w\.-]+@[\w\.-]+\.\w+", text)
                email = email_match.group(0) if email_match else f"{name.lower().replace(' ', '.')}@example.com"

            mobile = data.get("mobile_number")
            if not mobile or mobile.strip().lower() in ["n/a", "none"]:
                phone_match = re.search(r"(\+?\d{1,3}[-.\s]?)?(\(?\d{3}\)?[-.\s]?)?\d{3}[-.\s]?\d{4}", text)
                mobile = phone_match.group(0).strip() if phone_match else "N/A"

            try:
                exp = float(data.get("years_experience", 0.0))
            except Exception:
                exp = 1.0

            skills = data.get("skills") or []
            if isinstance(skills, str):
                skills = [s.strip() for s in skills.split(",") if s.strip()]

            roles = data.get("prev_roles") or []
            if isinstance(roles, str):
                roles = [r.strip() for r in roles.split(",") if r.strip()]

            location = data.get("location") or "Remote / Hybrid"
            summary = (data.get("summary") or "").strip()
            if not summary:
                summary = (
                    f"{name.strip()} is a professional with {round(exp, 1)} years of experience "
                    f"in {', '.join(roles[:5]) if roles else 'software engineering'}, "
                    f"skilled in {', '.join(skills[:15]) if skills else 'technology'}."
                )

            return {
                "name": name.strip(),
                "email": email.strip(),
                "mobile_number": mobile.strip(),
                "years_experience": round(exp, 1),
                "skills": skills[:25] if skills else ["Software Engineering"],
                "prev_roles": roles[:10] if roles else ["Professional"],
                "location": location.strip(),
                "summary": summary,
            }
    except Exception as err:
        print(f"⚠️ LLM extraction fallback for {filename}: {err}")

    # 2. Resilient Fallback: Contextual Regex
    email_match = re.search(r"[\w\.-]+@[\w\.-]+\.\w+", text)
    email = email_match.group(0) if email_match else f"{clean_name.lower().replace(' ', '.')}@example.com"

    phone_match = re.search(r"(\+?\d{1,3}[-.\s]?)?(\(?\d{3}\)?[-.\s]?)?\d{3}[-.\s]?\d{4}", text)
    mobile = phone_match.group(0).strip() if phone_match else "N/A"

    exp_match = re.search(r"(\d+(?:\.\d+)?)\+?\s*years?(?:\s+of)?(?:\s+[\w-]+){0,3}\s+experience", text, re.I)
    years_exp = float(exp_match.group(1)) if exp_match else 1.0

    common_skills = [
        "Python", "JavaScript", "TypeScript", "React", "Node.js", "Java", "Spring Boot",
        "SQL", "PostgreSQL", "MySQL", "MongoDB", "AWS", "Azure", "Docker", "Kubernetes",
        "Git", "REST API", "GraphQL", "FastAPI", "Django", "Machine Learning", "NLP",
        "TensorFlow", "PyTorch", "HTML5", "CSS3", "Tailwind CSS", "Linux", "CI/CD"
    ]
    detected_skills = [s for s in common_skills if re.search(r"\b" + re.escape(s) + r"\b", text, re.I)]
    if not detected_skills:
        detected_skills = ["Software Engineering", "Problem Solving"]

    common_roles = [
        "Full Stack Developer", "Frontend Developer", "Backend Developer", "Software Engineer",
        "DevOps Engineer", "Data Scientist", "Data Engineer", "Database Administrator",
        "QA Engineer", "Product Manager", "UI/UX Designer", "Machine Learning Engineer"
    ]
    detected_roles = [r for r in common_roles if re.search(r"\b" + re.escape(r) + r"\b", text, re.I)]
    if not detected_roles:
        detected_roles = ["Software Engineer"]

    return {
        "name": clean_name or "Candidate",
        "email": email,
        "mobile_number": mobile,
        "years_experience": years_exp,
        "skills": detected_skills,
        "prev_roles": detected_roles,
        "location": "Remote / Hybrid",
        "summary": (
            f"{clean_name or 'Candidate'} has {years_exp} years of experience as "
            f"{', '.join(detected_roles)} with skills in {', '.join(detected_skills)}."
        ),
    }


def ingest(
    limit: Optional[int] = None,
    recreate: bool = False,
    delay: float = 8.5,
    pdf_only: bool = False,
    model_override: Optional[str] = None,
):
    print("🚀 Initializing Database and Qdrant...")
    try:
        Base.metadata.create_all(bind=engine)
        setup_qdrant(recreate=recreate)
    except Exception as e:
        print(f"⚠️ Initialization warning: {e}")

    db = SessionLocal()
    resumes_dir = os.path.join(os.path.dirname(__file__), "applicants_resumes")
    if not os.path.exists(resumes_dir):
        print(f"Directory not found: {resumes_dir}")
        return

    allowed_exts = (".pdf",) if pdf_only else (".pdf", ".docx", ".doc", ".txt")
    files = sorted(f for f in os.listdir(resumes_dir) if f.lower().endswith(allowed_exts))
    if limit:
        files = files[:limit]

    print(f"📄 Found {len(files)} resumes to process (pdf_only={pdf_only}, delay={delay}s).")

    # Lazy-load shared embedder
    try:
        from services.search_batch import get_embedder, encode_text
        get_embedder()
        has_embedder = True
    except Exception as e:
        print(f"⚠️ Embedding model error ({e}). Embeddings skipped.")
        has_embedder = False

    rpm_tracker = deque()
    tpm_tracker = deque()
    processed = 0
    for idx, filename in enumerate(files):
        if idx > 0 and delay > 0:
            time.sleep(delay)
        filepath = os.path.join(resumes_dir, filename)
        text = extract_text(filepath)
        if not text:
            continue

        info = extract_candidate_info(
            filename,
            text,
            model_override=model_override,
            rpm_tracker=rpm_tracker,
            tpm_tracker=tpm_tracker,
        )

        ext = os.path.splitext(filename)[1].lower().lstrip(".")

        # Check if already exists in database
        existing = db.query(Resume).filter(Resume.email == info["email"]).first()
        if existing:
            doc_id = existing.document_id
            existing.name = info["name"]
            existing.mobile_number = info["mobile_number"]
            existing.years_experience = info["years_experience"]
            existing.skills = info["skills"]
            existing.prev_roles = info["prev_roles"]
            existing.location = info["location"]
            existing.filename = filename
            existing.file_type = ext
            existing.raw_text = text
            db.commit()
        else:
            doc_id = str(uuid.uuid4())
            resume_record = Resume(
                document_id=doc_id,
                name=info["name"],
                email=info["email"],
                mobile_number=info["mobile_number"],
                years_experience=info["years_experience"],
                skills=info["skills"],
                prev_roles=info["prev_roles"],
                location=info["location"],
                filename=filename,
                file_type=ext,
                raw_text=text,
            )
            db.add(resume_record)
            db.commit()

        # Qdrant vector index using LLM-generated semantic summary (falls back to structured profile)
        if has_embedder:
            try:
                emb_text = (
                    f"{info.get('summary', '')} "
                    f"Skills: {', '.join(info['skills'])}. "
                    f"Roles: {', '.join(info['prev_roles'])}. "
                    f"Experience: {info['years_experience']} years."
                ).strip()
                vector = encode_text(emb_text, is_query=False)

                qdrant_client.upsert(
                    collection_name=settings.qdrant_collection,
                    points=[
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
                                "location": info["location"],
                            }
                        )
                    ]
                )
            except Exception as e:
                print(f"⚠️ Failed to upsert vector for {filename}: {e}")

        processed += 1
        print(f"[{processed}/{len(files)}] Indexed: {info['name']} ({info['email']})")

    db.commit()
    db.close()
    print(f"\n🎉 Successfully ingested {processed} resumes!")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Ingest resumes into Postgres and Qdrant")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of resumes to ingest")
    parser.add_argument("--recreate", action="store_true", help="Recreate Qdrant collection (required after changing embedding_dim)")
    parser.add_argument("--delay", type=float, default=8.5, help="Seconds to wait between LLM calls (default 8.5s for 8K TPM)")
    parser.add_argument("--pdf-only", action="store_true", help="Only ingest .pdf files")
    parser.add_argument("--model", type=str, default=None, help="Override Groq model for ingestion")
    args = parser.parse_args()
    ingest(limit=args.limit, recreate=args.recreate, delay=args.delay, pdf_only=args.pdf_only, model_override=args.model)


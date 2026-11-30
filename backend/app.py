import os
import threading
import warnings
import logging
from contextlib import asynccontextmanager

# Suppress benign third-party library notices
logging.getLogger("huggingface_hub").setLevel(logging.ERROR)
warnings.filterwarnings("ignore", message=".*tokenize.*")
warnings.filterwarnings("ignore", message=".*_target_device.*")

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from db import Base, engine, SessionLocal
from utils.qdrant_client import setup_qdrant
from routes import resumes, admin
from routes.auth import router as auth_router, users_router
from services.search_batch import get_embedder
from user_cache import sync_users_cache

def prewarm_models():
    """Pre-load embedding model in background to avoid search cold-starts."""
    try:
        from config import settings
        print(f"🧠 Pre-warming embedding model ({settings.embedding_model}) into RAM...")
        get_embedder()
        print("✅ Embedding model ready for instant searches!")
    except Exception as e:
        print(f"⚠️ Warning: Could not pre-warm embedder: {e}")

# ✅ Modern Lifespan Handler (replaces deprecated @app.on_event("startup"))
@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        Base.metadata.create_all(bind=engine)
        print("✅ PostgreSQL tables are set up.")
        db = SessionLocal()
        try:
            cached = sync_users_cache(db)
            print(f"✅ Loaded {len(cached)} users into in-memory & JSON cache.")
        finally:
            db.close()
    except Exception as e:
        print(f"⚠️ Warning: PostgreSQL setup skipped on startup: {e}")

    try:
        setup_qdrant()
    except Exception as e:
        print(f"⚠️ Warning: Qdrant setup skipped on startup: {e}")

    # Start pre-warming in a daemon thread so the API opens immediately
    threading.Thread(target=prewarm_models, daemon=True).start()

    yield

app = FastAPI(lifespan=lifespan)

# ✅ Enable CORS for frontend access
from config import settings as app_settings
allowed_origins = (
    ["*"]
    if app_settings.cors_origins.strip() == "*"
    else [o.strip() for o in app_settings.cors_origins.split(",") if o.strip()]
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=("*" not in allowed_origins),
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)

# ✅ Root & Health routes
@app.get("/")
def read_root():
    return {"message": "LinkedIn Talent Finder API is running 🚀"}

@app.get("/health")
def health_check():
    return {"status": "ok"}

app.include_router(auth_router, prefix="/auth")
app.include_router(users_router)
app.include_router(resumes.router)
app.include_router(admin.router, prefix="/admin")
app.include_router(admin.api_admin_router, prefix="/api/admin")

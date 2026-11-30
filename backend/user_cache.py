"""
Write-through in-memory + JSON file cache for the `users` table.
Eliminates per-request PostgreSQL queries on /api/users/me and /auth/me.
"""

import os
import json
import threading
from typing import Dict, Optional
from cachetools import LRUCache
from sqlalchemy.orm import Session
from models import User

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BACKEND_DIR, "cache")
CACHE_FILE = os.path.join(CACHE_DIR, "users_cache.json")

_cache_lock = threading.Lock()
users_cache: LRUCache = LRUCache(maxsize=200)


def _serialize_user(user: User) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "number": user.number,
        "organization": getattr(user, "organization", "Independent") or "Independent",
        "role": getattr(user, "role", "recruiter") or "recruiter",
    }


def _write_cache_file(data: Dict[str, dict]) -> None:
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp_path = f"{CACHE_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, CACHE_FILE)


def _read_cache_file() -> Dict[str, dict]:
    if not os.path.exists(CACHE_FILE):
        return {}
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def sync_users_cache(db: Session) -> Dict[str, dict]:
    """Load all rows from PostgreSQL `users` table into bounded LRUCache and write cache/users_cache.json."""
    users = db.query(User).order_by(User.id.asc()).all()
    snapshot = {u.email.lower(): _serialize_user(u) for u in users if u.email}
    with _cache_lock:
        users_cache.clear()
        for k, v in snapshot.items():
            users_cache[k] = v
        _write_cache_file(snapshot)
    return snapshot


def get_cached_user_by_email(email: str, db: Optional[Session] = None) -> Optional[dict]:
    """Return cached user profile dict by email; falls back to file cache, then DB sync if missing."""
    if not email:
        return None
    key = email.strip().lower()

    with _cache_lock:
        if key in users_cache:
            return dict(users_cache[key])
        if len(users_cache) == 0:
            file_data = _read_cache_file()
            if file_data:
                for k, v in file_data.items():
                    users_cache[k] = v
                if key in users_cache:
                    return dict(users_cache[key])

    if db is not None:
        snapshot = sync_users_cache(db)
        if key in snapshot:
            return dict(snapshot[key])

    return None

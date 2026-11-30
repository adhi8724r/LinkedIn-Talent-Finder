from fastapi import APIRouter, HTTPException, Depends, Request
from sqlalchemy.orm import Session
from schemas import LoginRequest, SignUpRequest
from utils.jwt import create_access_token, verify_token
from models import User
from db import get_db
from user_cache import sync_users_cache, get_cached_user_by_email
import bcrypt

router = APIRouter()
users_router = APIRouter()

def _extract_token_payload(request: Request) -> dict:
    auth_header = request.headers.get("Authorization")
    token = None
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.replace("Bearer ", "", 1).strip()
    elif request.query_params.get("token"):
        token = request.query_params.get("token").strip()

    if not token:
        raise HTTPException(status_code=401, detail="Missing auth token")

    payload = verify_token(token)
    if not payload or "email" not in payload:
        raise HTTPException(status_code=401, detail="Invalid token")
    return payload

def get_current_user_model(request: Request, db: Session = Depends(get_db)) -> User:
    payload = _extract_token_payload(request)
    user = db.query(User).filter(User.email == payload["email"]).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user

def get_current_user_cached(request: Request, db: Session = Depends(get_db)) -> dict:
    payload = _extract_token_payload(request)
    cached = get_cached_user_by_email(payload["email"], db=db)
    if not cached:
        raise HTTPException(status_code=404, detail="User not found")
    return cached

def require_admin(user: User = Depends(get_current_user_model)) -> User:
    role = getattr(user, "role", "recruiter")
    if role.lower() != "admin":
        raise HTTPException(status_code=403, detail="Access denied. Admin role required.")
    return user

@router.post("/signup")
def signup(state: SignUpRequest, db: Session = Depends(get_db)):
    existing_user = db.query(User).filter(User.email == state.email).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")

    hashed_pw = bcrypt.hashpw(state.password.encode(), bcrypt.gensalt()).decode()
    # Never trust client-supplied role on public signup; always assign recruiter
    role = "recruiter"
    organization = (state.organization or "").strip() or "Independent"

    new_user = User(
        name=state.name,
        email=state.email,
        number=state.number,
        password=hashed_pw,
        organization=organization,
        role=role
    )

    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    sync_users_cache(db)

    token = create_access_token({"email": state.email, "role": role})
    return {
        "message": "Signup successful",
        "token": token,
        "role": role,
        "name": new_user.name,
        "email": new_user.email,
        "organization": new_user.organization
    }

@router.post("/login")
def login(state: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == state.email).first()

    if not user or not bcrypt.checkpw(state.password.encode(), user.password.encode()):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    user_role = getattr(user, "role", "recruiter") or "recruiter"
    token = create_access_token({"email": state.email, "role": user_role})
    return {
        "message": "Login successful",
        "token": token,
        "role": user_role,
        "name": user.name,
        "email": user.email,
        "organization": getattr(user, "organization", "Independent") or "Independent",
    }

@router.get("/me")
@users_router.get("/api/users/me")
def get_current_user(request: Request, db: Session = Depends(get_db)):
    return get_current_user_cached(request, db)



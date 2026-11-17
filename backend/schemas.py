from typing import Optional
from pydantic import BaseModel, EmailStr

class SignUpRequest(BaseModel):
    name: str
    email: EmailStr
    number: str
    password: str
    organization: Optional[str] = "Independent"
    role: Optional[str] = "recruiter"

class LoginRequest(BaseModel):
    email: EmailStr
    password: str

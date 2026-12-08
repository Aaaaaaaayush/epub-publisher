import os
import re
import uuid
import shutil
import logging
import io
import base64
from pathlib import Path
from typing import Dict, List, Optional, Any
from datetime import datetime, timedelta
import hashlib
import secrets
import sys
import time
import json
import threading

SERVER_BOOT_TIME = int(time.time())

# Python 3.8 compatibility patch for ReportLab's FIPS hashlib calls
if sys.version_info < (3, 9):
    def patch_hash_func(func):
        def patched(*args, **kwargs):
            kwargs.pop('usedforsecurity', None)
            return func(*args, **kwargs)
        return patched
    hashlib.md5 = patch_hash_func(hashlib.md5)
    hashlib.sha1 = patch_hash_func(hashlib.sha1)
    hashlib.sha256 = patch_hash_func(hashlib.sha256)
    original_new = hashlib.new
    def patched_new(name, *args, **kwargs):
        kwargs.pop('usedforsecurity', None)
        return original_new(name, *args, **kwargs)
    hashlib.new = patched_new

import bcrypt
from fastapi import FastAPI, Form, BackgroundTasks, HTTPException, Depends, UploadFile, File, Header, Query, Request
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import text, inspect
from sqlalchemy.orm import Session
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

# Force separate database for the authoring CMS
from app.config.settings import settings
settings.DATABASE_URL = f"sqlite:///{settings.DATA_DIR}/author_pipeline.db"

from app.database.session import SessionLocal, db_session, init_db
from app.models.document import Document, Section, User, UserPermission, BookAccess, UserSession, SectionCheck
from app.epub.generator import EpubGenerator
from app.docx.generator import DocxGenerator
from app.pdf.generator import PdfGenerator
from app.utils.logger import logger
from app.web.job_runner import submit_job, export_slot, ExportBusy
from app.web import ai_keys, section_check
from app.web.ai_client import AIError, NoKey
from app.web import requirements as reqs
from app.web.syllabus import generate_chapters, basic_outline, read_syllabus_file, SyllabusError, MAX_SYLLABUS_BYTES
from app.web.images import shrink_image, ImageTooLarge, InvalidImage
from starlette.background import BackgroundTask

app = FastAPI(title="Interactive Authoring CMS & Multi-Format Publisher")

# Sits behind the nginx reverse proxy in epub-publisher.conf, which sets
# X-Real-IP -- slowapi's default get_remote_address would otherwise see
# nginx's own address for every request.
def _real_client_ip(request: Request) -> str:
    return request.headers.get("x-real-ip") or get_remote_address(request)

limiter = Limiter(key_func=_real_client_ip)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Other sites that may call the API; the site itself needs no entry
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Serve uploaded media
uploads_dir = settings.DATA_DIR / "uploads"
uploads_dir.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
app.mount("/uploads", StaticFiles(directory=str(uploads_dir)), name="uploads")

ACTIVE_JOBS: Dict[str, Dict] = {}


class CreateTemplatePayload(BaseModel):
    title: str
    author: str
    modules: Optional[int] = 3
    chapters: Optional[int] = 2
    subtopics: Optional[int] = 4
    syllabus_text: Optional[str] = None
    stream: Optional[str] = "BCom"
    year: Optional[str] = "SY"
    university: Optional[str] = "Mumbai University"
    deadline: Optional[str] = None
    uploaded_jsons: Optional[List[Any]] = None
    basic_outline: bool = False  # admin chose to go on without the AI

class AIKeyPayload(BaseModel):
    key: str

class RequirementsUpdate(BaseModel):
    sections: Dict[str, Any] = {}
    status: str

class AddSectionPayload(BaseModel):
    parent_id: Optional[str] = None
    title: str
    level: int
    section_type: str

class RenameSectionPayload(BaseModel):
    title: str

class SectionUpdate(BaseModel):
    validated_markdown: str

class SectionSubmissionToggle(BaseModel):
    is_submitted: bool

class UpdateDeadlinePayload(BaseModel):
    deadline: Optional[str] = None

class UpdateSubmissionStatusPayload(BaseModel):
    submission_status: str
    admin_notes: Optional[str] = None

class AdminUpdateUserPayload(BaseModel):
    username: Optional[str] = None
    is_admin: Optional[bool] = None
    phone_number: Optional[str] = None

def get_db():
    # One private session per request. Do not use the thread-local db_session
    # here: FastAPI runs a dependency's setup, the endpoint and its teardown on
    # different pool threads, so two requests could share one session and
    # remove() could close the wrong one, leaving SQLite write-locked for good.
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

SESSION_TTL_DAYS = int(os.environ.get("SESSION_TTL_DAYS", "30"))

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()

def verify_password(password: str, stored_hash: str) -> bool:
    if stored_hash.startswith(("$2a$", "$2b$", "$2y$")):
        return bcrypt.checkpw(password.encode(), stored_hash.encode())
    # Legacy unsalted-SHA256 hash, predating the bcrypt migration.
    return hashlib.sha256(password.encode()).hexdigest() == stored_hash

class LoginPayload(BaseModel):
    username: str
    password: str

class RegisterPayload(BaseModel):
    username: str
    password: str
    phone_number: Optional[str] = None

def get_current_user(db: Session = Depends(get_db), authorization: Optional[str] = Header(None), token: Optional[str] = Query(None)):
    t = None
    if authorization:
        t = authorization.replace("Bearer ", "").strip()
    elif token:
        t = token.strip()

    if not t:
        raise HTTPException(status_code=401, detail="Unauthorized")

    session = db.query(UserSession).filter(UserSession.token == t).first()
    if not session or session.expires_at < datetime.utcnow():
        raise HTTPException(status_code=401, detail="Invalid session")
    user = db.query(User).filter(User.id == session.user_id).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return user

@app.post("/api/auth/register")
@limiter.limit("5/minute")
def register_user(request: Request, payload: RegisterPayload, db: Session = Depends(get_db)):
    username = payload.username.strip()
    password = payload.password.strip()
    if not username or not password:
        raise HTTPException(status_code=400, detail="Username and password are required")
    # Anyone can register, and admin pages show these values inside HTML
    if re.search(r"[<>\"'`&\\\x00-\x1f]", username + (payload.phone_number or "")) or len(username) > 100 or len(payload.phone_number or "") > 50:
        raise HTTPException(status_code=400, detail="Please use only letters, numbers, spaces and simple punctuation.")

    existing = db.query(User).filter(User.username == username).first()
    if existing:
        raise HTTPException(status_code=400, detail="Username already exists")

    password_hash = hash_password(password)
    phone_number = payload.phone_number.strip() if payload.phone_number else None
    user = User(username=username, password_hash=password_hash, phone_number=phone_number)
    db.add(user)
    db.commit()
    return {"status": "success", "message": "User registered successfully"}

@app.post("/api/auth/login")
@limiter.limit("5/minute")
def login_user(request: Request, payload: LoginPayload, db: Session = Depends(get_db)):
    username = payload.username.strip()
    password = payload.password.strip()

    user = db.query(User).filter(User.username == username).first()
    if not user:
        raise HTTPException(status_code=400, detail="Invalid username or password")

    if not verify_password(password, user.password_hash):
        raise HTTPException(status_code=400, detail="Invalid username or password")

    # Transparently upgrade legacy sha256 hashes to bcrypt on next successful login.
    if not user.password_hash.startswith(("$2a$", "$2b$", "$2y$")):
        user.password_hash = hash_password(password)
        db.add(user)

    # Opportunistic cleanup of this user's expired sessions -- no cron needed.
    db.query(UserSession).filter(UserSession.user_id == user.id, UserSession.expires_at < datetime.utcnow()).delete()

    token = str(uuid.uuid4())
    db.add(UserSession(
        token=token,
        user_id=user.id,
        expires_at=datetime.utcnow() + timedelta(days=SESSION_TTL_DAYS)
    ))
    db.commit()
    return {"token": token, "username": username, "is_admin": user.is_admin}

@app.post("/api/auth/logout")
def logout_user(db: Session = Depends(get_db), authorization: Optional[str] = Header(None), token: Optional[str] = Query(None)):
    t = None
    if authorization:
        t = authorization.replace("Bearer ", "").strip()
    elif token:
        t = token.strip()
    if t:
        db.query(UserSession).filter(UserSession.token == t).delete()
        db.commit()
    return {"status": "success"}

@app.on_event("startup")
def startup_event():
    logger.info("Starting up Authoring CMS FastAPI Server...")
    # Initialize the separate authoring database
    init_db()
    
    # Run dynamic migration check for owner_id, is_collaborative, deadline, etc.
    db = db_session()
    try:
        inspector = inspect(db.bind)
        
        # 1. Update documents table
        columns_docs = [c['name'] for c in inspector.get_columns('documents')]
        if 'owner_id' not in columns_docs:
            logger.info("Adding owner_id column to documents table...")
            db.execute(text("ALTER TABLE documents ADD COLUMN owner_id INTEGER REFERENCES users(id) ON DELETE CASCADE;"))
            db.commit()
        if 'is_collaborative' not in columns_docs:
            logger.info("Adding is_collaborative column to documents table...")
            db.execute(text("ALTER TABLE documents ADD COLUMN is_collaborative BOOLEAN DEFAULT 0;"))
            db.commit()
        if 'deadline' not in columns_docs:
            logger.info("Adding deadline column to documents table...")
            db.execute(text("ALTER TABLE documents ADD COLUMN deadline DATETIME;"))
            db.commit()
        if 'submission_status' not in columns_docs:
            logger.info("Adding submission_status column to documents table...")
            db.execute(text("ALTER TABLE documents ADD COLUMN submission_status VARCHAR(50) DEFAULT 'in_progress';"))
            db.commit()
        if 'submitted_at' not in columns_docs:
            logger.info("Adding submitted_at column to documents table...")
            db.execute(text("ALTER TABLE documents ADD COLUMN submitted_at DATETIME;"))
            db.commit()
        if 'admin_notes' not in columns_docs:
            logger.info("Adding admin_notes column to documents table...")
            db.execute(text("ALTER TABLE documents ADD COLUMN admin_notes TEXT;"))
            db.commit()
        if 'compile_status' not in columns_docs:
            logger.info("Adding compile_status column to documents table...")
            db.execute(text("ALTER TABLE documents ADD COLUMN compile_status VARCHAR(50) DEFAULT 'idle';"))
            db.commit()
        if 'compile_error' not in columns_docs:
            logger.info("Adding compile_error column to documents table...")
            db.execute(text("ALTER TABLE documents ADD COLUMN compile_error TEXT;"))
            db.commit()
        if 'compile_updated_at' not in columns_docs:
            logger.info("Adding compile_updated_at column to documents table...")
            db.execute(text("ALTER TABLE documents ADD COLUMN compile_updated_at DATETIME;"))
            db.commit()

        if 'requirements_status' not in columns_docs:
            logger.info("Adding requirements_status column to documents table...")
            db.execute(text("ALTER TABLE documents ADD COLUMN requirements_status VARCHAR(20);"))
            db.commit()

        # 2. Update users table
        columns_users = [c['name'] for c in inspector.get_columns('users')]
        if 'is_admin' not in columns_users:
            logger.info("Adding is_admin column to users table...")
            db.execute(text("ALTER TABLE users ADD COLUMN is_admin BOOLEAN DEFAULT 0;"))
            db.commit()
        if 'phone_number' not in columns_users:
            logger.info("Adding phone_number column to users table...")
            db.execute(text("ALTER TABLE users ADD COLUMN phone_number VARCHAR(50);"))
            db.commit()
        if 'ai_key_encrypted' not in columns_users:
            logger.info("Adding ai_key_encrypted column to users table...")
            db.execute(text("ALTER TABLE users ADD COLUMN ai_key_encrypted TEXT;"))
            db.commit()
            
        # 3. Create default admin if not exists
        admin_user = db.query(User).filter(User.username == "admin").first()
        if not admin_user:
            first_password = os.environ.get("ADMIN_PASSWORD")
            if not first_password:
                first_password = secrets.token_urlsafe(12)
                logger.warning(f"Created the first admin account. Username: admin, password: {first_password} (change it after signing in)")
            admin_pwd_hash = hash_password(first_password)
            admin = User(username="admin", password_hash=admin_pwd_hash, is_admin=True)
            db.add(admin)
            db.commit()
            
        # 4. Create dummy "All Authors" user if not exists
        all_authors_user = db.query(User).filter(User.id == -1).first()
        if not all_authors_user:
            logger.info("Creating dummy 'All Authors' user in database...")
            db.execute(text("INSERT INTO users (id, username, password_hash, is_admin) VALUES (-1, 'all_authors', 'dummy_hash', 0);"))
            db.commit()

        # 5. Update sections table with submission tracking columns
        columns_sections = [c['name'] for c in inspector.get_columns('sections')]
        if 'is_submitted' not in columns_sections:
            logger.info("Adding is_submitted column to sections table...")
            db.execute(text("ALTER TABLE sections ADD COLUMN is_submitted BOOLEAN DEFAULT 0;"))
            db.commit()
        if 'submitted_at' not in columns_sections:
            logger.info("Adding submitted_at column to sections table...")
            db.execute(text("ALTER TABLE sections ADD COLUMN submitted_at DATETIME;"))
            db.commit()
        if 'submitted_by' not in columns_sections:
            logger.info("Adding submitted_by column to sections table...")
            db.execute(text("ALTER TABLE sections ADD COLUMN submitted_by VARCHAR(100);"))
            db.commit()
        if 'requirements' not in columns_sections:
            logger.info("Adding requirements column to sections table...")
            db.execute(text("ALTER TABLE sections ADD COLUMN requirements TEXT;"))
            db.commit()
            
    except Exception as e:
        logger.warning(f"Migration check failed or not needed: {e}")
    finally:
        db_session.remove()

class UserResponse(BaseModel):
    id: int
    username: str
    is_admin: bool
    phone_number: Optional[str] = None

    class Config:
        from_attributes = True

class AdminCreateUserPayload(BaseModel):
    username: str
    password: str
    is_admin: bool = False
    phone_number: Optional[str] = None

class ResetPasswordPayload(BaseModel):
    new_password: str

class ToggleCollaborativePayload(BaseModel):
    is_collaborative: bool

class SetPermissionPayload(BaseModel):
    document_id: str
    section_id: str
    user_ids: List[int]

class ReorderSectionsPayload(BaseModel):
    section_ids: List[str]

class MoveSectionPayload(BaseModel):
    section_id: str
    target_id: str
    relation: str # 'child', 'sibling', or 'root'

class SetBookAccessPayload(BaseModel):
    user_ids: List[int]

# The key itself is never returned: only whether one is saved
@app.get("/api/me/ai-key")
def get_ai_key_status(current_user: User = Depends(get_current_user)):
    return {"saved": ai_keys.decrypt(current_user.ai_key_encrypted) is not None}

@app.put("/api/me/ai-key")
@limiter.limit("10/minute")
def save_ai_key(request: Request, payload: AIKeyPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    try:
        key = ai_keys.check(payload.key)
    except ai_keys.KeyProblem as e:
        raise HTTPException(status_code=400, detail=str(e))
    current_user.ai_key_encrypted = ai_keys.encrypt(key)
    db.commit()
    return {"saved": True}

@app.delete("/api/me/ai-key")
def delete_ai_key(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    current_user.ai_key_encrypted = None
    db.commit()
    return {"saved": False}

@app.get("/api/admin/users", response_model=List[UserResponse])
def get_admin_users(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    users = db.query(User).filter(User.id != -1).order_by(User.id.asc()).all()
    return users

@app.post("/api/admin/users")
def admin_create_user(payload: AdminCreateUserPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    username = payload.username.strip()
    password = payload.password.strip()
    if not username or not password:
        raise HTTPException(status_code=400, detail="Username and password are required.")
    existing = db.query(User).filter(User.username == username).first()
    if existing:
        raise HTTPException(status_code=400, detail="Username already exists.")
    password_hash = hash_password(password)
    phone_number = payload.phone_number.strip() if payload.phone_number else None
    user = User(username=username, password_hash=password_hash, is_admin=payload.is_admin, phone_number=phone_number)
    db.add(user)
    db.commit()
    return {"status": "success", "message": f"User '{username}' created successfully."}

@app.put("/api/admin/users/{user_id}")
def admin_update_user(user_id: int, payload: AdminUpdateUserPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
        
    if payload.username is not None:
        new_username = payload.username.strip()
        if not new_username:
            raise HTTPException(status_code=400, detail="Username cannot be empty.")
        if new_username != user.username:
            existing = db.query(User).filter(User.username == new_username).first()
            if existing:
                raise HTTPException(status_code=400, detail="Username already in use.")
            user.username = new_username
            
    if payload.is_admin is not None:
        if user_id == current_user.id and not payload.is_admin:
            raise HTTPException(status_code=400, detail="You cannot remove your own admin privileges.")
        user.is_admin = payload.is_admin
        
    if payload.phone_number is not None:
        clean_phone = payload.phone_number.strip()
        user.phone_number = clean_phone if clean_phone else None
        
    db.add(user)
    db.commit()
    return {"status": "success", "message": f"User '{user.username}' updated successfully."}

@app.put("/api/admin/users/{user_id}/reset-password")
def admin_reset_password(user_id: int, payload: ResetPasswordPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    new_password = payload.new_password.strip()
    if not new_password:
        raise HTTPException(status_code=400, detail="Password cannot be empty.")
    user.password_hash = hash_password(new_password)
    if user.id != current_user.id:
        # Whoever knows the new password must not get to spend this user's AI credit
        user.ai_key_encrypted = None
    db.add(user)
    db.commit()
    return {"status": "success", "message": "Password reset successfully."}

@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="You cannot delete yourself.")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    db.delete(user)
    db.commit()
    return {"status": "success", "message": "User deleted successfully."}

@app.get("/api/admin/logs")
def get_server_logs(type: str = "pipeline", current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    
    log_file = "logs/pipeline.log" if type == "pipeline" else "logs/author_server.log"
    
    if not os.path.exists(log_file):
        return {"logs": f"Log file '{log_file}' does not exist on the server."}
        
    try:
        with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
            from collections import deque
            last_lines = deque(f, 500)
            return {"logs": "".join(last_lines)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read log file: {str(e)}")

@app.put("/api/documents/{doc_id}/toggle-collaborative")
def toggle_collaborative(doc_id: str, payload: ToggleCollaborativePayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    doc.is_collaborative = payload.is_collaborative
    db.add(doc)
    db.commit()
    return {"status": "success", "is_collaborative": doc.is_collaborative}

@app.get("/api/admin/permissions/{doc_id}")
def get_document_permissions(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    
    modules = db.query(Section).filter(
        Section.document_id == doc_id,
        Section.level == 1
    ).order_by(Section.position).all()
    
    result = []
    for mod in modules:
        perms = db.query(UserPermission).filter(UserPermission.section_id == mod.id).all()
        result.append({
            "section_id": mod.id,
            "module_title": mod.title,
            "assigned_user_ids": [p.user_id for p in perms]
        })
    return result

@app.post("/api/admin/permissions")
def set_document_permission(payload: SetPermissionPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
        
    db.query(UserPermission).filter(UserPermission.section_id == payload.section_id).delete()
    
    for u_id in payload.user_ids:
        if u_id == -1:
            perm = UserPermission(
                user_id=-1,
                document_id=payload.document_id,
                section_id=payload.section_id
            )
            db.add(perm)
        else:
            user = db.query(User).filter(User.id == u_id).first()
            if user:
                perm = UserPermission(
                    user_id=u_id,
                    document_id=payload.document_id,
                    section_id=payload.section_id
                )
                db.add(perm)
                
    db.commit()
    return {"status": "success", "message": "Permissions saved."}

@app.get("/api/admin/books/{doc_id}/access")
def get_book_access(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    access_list = db.query(BookAccess).filter(BookAccess.document_id == doc_id).all()
    return [acc.user_id for acc in access_list]

@app.post("/api/admin/books/{doc_id}/access")
def set_book_access(doc_id: str, payload: SetBookAccessPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    db.query(BookAccess).filter(BookAccess.document_id == doc_id).delete()
    for u_id in payload.user_ids:
        if u_id != -1:
            user = db.query(User).filter(User.id == u_id).first()
            if user:
                acc = BookAccess(document_id=doc_id, user_id=u_id)
                db.add(acc)
    db.commit()
    return {"status": "success", "message": "Book access updated."}

def compute_doc_status(doc: Document) -> Dict[str, Any]:
    raw_status = (doc.submission_status or "in_progress").strip().lower()
    deadline_dt = doc.deadline
    now = datetime.utcnow()
    
    # Calculate if overdue
    is_overdue = False
    if deadline_dt and now > deadline_dt and raw_status not in ("approved", "under_review"):
        is_overdue = True
        
    if raw_status == "approved":
        color_code = "green"
        status_label = "Approved / Verified"
    elif raw_status == "suggested_edits":
        color_code = "purple"
        status_label = "Suggested Edits"
    elif raw_status == "rejected":
        color_code = "red"
        status_label = "Rejected / Needs Rework"
    elif raw_status == "under_review":
        color_code = "yellow"
        status_label = "Under Review"
    else:
        if is_overdue:
            color_code = "red"
            status_label = "Overdue (Deadline Crossed)"
        else:
            color_code = "grey"
            status_label = "In Progress"
            
    deadline_str = deadline_dt.strftime("%b %d, %Y %I:%M %p") if deadline_dt else None
    deadline_input = deadline_dt.strftime("%Y-%m-%dT%H:%M") if deadline_dt else ""
    submitted_at_str = doc.submitted_at.strftime("%b %d, %Y %I:%M %p") if doc.submitted_at else None
    
    return {
        "submission_status": raw_status,
        "status_label": status_label,
        "color_code": color_code,
        "is_overdue": is_overdue,
        "deadline": deadline_str,
        "deadline_input": deadline_input,
        "deadline_iso": deadline_dt.isoformat() if deadline_dt else None,
        "submitted_at": submitted_at_str,
        "submitted_at_iso": doc.submitted_at.isoformat() if doc.submitted_at else None,
        "admin_notes": doc.admin_notes or ""
    }

@app.get("/api/admin/submissions")
def get_all_admin_submissions(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
        
    docs = db.query(Document).order_by(Document.created_at.desc()).all()
    all_users = {u.id: u.username for u in db.query(User).all()}
    all_users[-1] = "All Authors"
    
    results = []
    for doc in docs:
        status_info = compute_doc_status(doc)
        
        # Determine assigned authors
        owner_name = all_users.get(doc.owner_id, "Unknown")
        assigned_uids = [u[0] for u in db.query(BookAccess.user_id).filter(BookAccess.document_id == doc.id).all()]
        perm_uids = [u[0] for u in db.query(UserPermission.user_id).filter(UserPermission.document_id == doc.id).all()]
        combined_uids = list(set(assigned_uids + perm_uids))
        
        assigned_names = [all_users.get(uid, f"User {uid}") for uid in combined_uids if uid]
        if not assigned_names and owner_name != "Unknown":
            assigned_names = [owner_name]
        elif not assigned_names:
            assigned_names = ["Unassigned"]
            
        results.append({
            "id": doc.id,
            "title": doc.title,
            "author": doc.author or "Unknown",
            "owner": owner_name,
            "is_collaborative": getattr(doc, 'is_collaborative', False),
            "assigned_authors": assigned_names,
            **status_info
        })
        
    return results

@app.get("/api/admin/books/{doc_id}/submissions")
def get_book_submissions(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Book not found.")
        
    modules = db.query(Section).filter(
        Section.document_id == doc_id,
        Section.level == 1
    ).order_by(Section.position).all()
    
    submissions = []
    submitted_count = 0
    all_users = {u.id: u.username for u in db.query(User).all()}
    all_users[-1] = "All Authors"
    
    for mod in modules:
        perms = db.query(UserPermission).filter(UserPermission.section_id == mod.id).all()
        assigned_names = [all_users.get(p.user_id, f"User {p.user_id}") for p in perms]
        if not assigned_names:
            assigned_names = ["Unassigned"]
            
        is_sub = bool(mod.is_submitted)
        if is_sub:
            submitted_count += 1
            
        submissions.append({
            "section_id": mod.id,
            "title": mod.title,
            "is_submitted": is_sub,
            "submitted_at": mod.submitted_at.strftime("%b %d, %Y %I:%M %p") if mod.submitted_at else None,
            "submitted_by": mod.submitted_by,
            "updated_at": mod.updated_at.strftime("%b %d, %Y %I:%M %p") if mod.updated_at else None,
            "assigned_authors": assigned_names
        })
        
    total_modules = len(modules)
    percent = round((submitted_count / total_modules * 100)) if total_modules > 0 else 0
    
    return {
        "document_id": doc.id,
        "title": doc.title,
        "is_collaborative": doc.is_collaborative,
        "total_modules": total_modules,
        "submitted_count": submitted_count,
        "completion_percentage": percent,
        "modules": submissions,
        **compute_doc_status(doc)
    }

@app.put("/api/documents/{doc_id}/deadline")
def update_document_deadline(doc_id: str, payload: UpdateDeadlinePayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
        
    if payload.deadline and payload.deadline.strip():
        try:
            clean_val = payload.deadline.strip().replace('Z', '')
            if 'T' in clean_val:
                doc.deadline = datetime.fromisoformat(clean_val)
            else:
                doc.deadline = datetime.strptime(clean_val, "%Y-%m-%d")
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid date format: {e}")
    else:
        doc.deadline = None
        
    db.add(doc)
    db.commit()
    return {"status": "success", "message": "Deadline updated successfully.", **compute_doc_status(doc)}

@app.put("/api/documents/{doc_id}/submission-status")
def update_document_submission_status(doc_id: str, payload: UpdateSubmissionStatusPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
        
    if not current_user.is_admin:
        is_owner = (doc.owner_id == current_user.id)
        has_access = db.query(BookAccess).filter(BookAccess.document_id == doc_id, BookAccess.user_id == current_user.id).first() is not None
        if not is_owner and not has_access:
            raise HTTPException(status_code=403, detail="You do not have access to this book.")
            
        if payload.submission_status not in ("under_review", "in_progress"):
            raise HTTPException(status_code=403, detail="Authors can only submit for review or set to in progress.")
            
    doc.submission_status = payload.submission_status
    if payload.submission_status == "under_review":
        doc.submitted_at = datetime.utcnow()
        
    if current_user.is_admin:
        if payload.admin_notes is not None:
            doc.admin_notes = payload.admin_notes
        elif payload.submission_status == "approved":
            doc.admin_notes = None
        
    db.add(doc)
    db.commit()
    return {"status": "success", "message": "Book status updated successfully.", **compute_doc_status(doc)}

@app.get("/api/system/status")
def get_system_status():
    return {"boot_time": SERVER_BOOT_TIME, "status": "online"}

@app.get("/", response_class=HTMLResponse)
def read_index():
    template_path = settings.WORKSPACE_DIR / "app" / "web" / "templates" / "author_index.html"
    if not template_path.exists():
        return HTMLResponse("<h1>Templates directory not configured. Please create app/web/templates/author_index.html.</h1>")
    response = HTMLResponse(content=template_path.read_text(encoding="utf-8"))
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.get("/api/documents")
def list_documents(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    try:
        if current_user.is_admin:
            docs = db.query(Document).order_by(Document.created_at.desc()).all()
        else:
            # User sees books they own OR books they are explicitly granted book access for
            accessible_doc_ids = [
                d[0] for d in db.query(BookAccess.document_id).filter(
                    BookAccess.user_id == current_user.id
                ).distinct().all() if d[0]
            ]
            
            if accessible_doc_ids:
                docs = db.query(Document).filter(
                    (Document.owner_id == current_user.id) | 
                    ((Document.is_collaborative == True) & (Document.id.in_(accessible_doc_ids)))
                ).order_by(Document.created_at.desc()).all()
            else:
                docs = db.query(Document).filter(
                    Document.owner_id == current_user.id
                ).order_by(Document.created_at.desc()).all()

        result = []
        all_users_map = {u.id: u.username for u in db.query(User).all()}
        all_users_map[-1] = "All Authors"
        
        for doc in docs:
            try:
                sec_count = db.query(Section).filter(Section.document_id == doc.id).count()
                owner_name = all_users_map.get(doc.owner_id, "Unknown")
                
                # Get assigned authors
                assigned_uids = [u[0] for u in db.query(BookAccess.user_id).filter(BookAccess.document_id == doc.id).all()]
                perm_uids = [u[0] for u in db.query(UserPermission.user_id).filter(UserPermission.document_id == doc.id).all()]
                combined_uids = list(set(assigned_uids + perm_uids))
                
                assigned_names = [all_users_map.get(uid, f"User {uid}") for uid in combined_uids if uid]
                if not assigned_names and owner_name != "Unknown":
                    assigned_names = [owner_name]
                elif not assigned_names:
                    assigned_names = ["Unassigned"]

                status_info = compute_doc_status(doc)
                
                result.append({
                    "id": doc.id,
                    "title": doc.title or "Untitled Book",
                    "author": doc.author or "Unknown",
                    "created_at": doc.created_at.isoformat() + "Z" if doc.created_at else None,
                    "section_count": sec_count,
                    "has_epub": True,
                    "owner": owner_name,
                    "is_collaborative": getattr(doc, 'is_collaborative', False),
                    "assigned_authors": assigned_names,
                    "requirements_status": doc.requirements_status,
                    **status_info
                })
            except Exception as item_err:
                logger.warning(f"Error formatting document {getattr(doc, 'id', 'unknown')}: {item_err}")
                continue
        return result
    except Exception as err:
        logger.exception(f"Unhandled error in list_documents: {err}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch document catalog: {str(err)}")

@app.post("/api/documents/create-template")
def create_document_template(payload: CreateTemplatePayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Only admins can create new books.")
    deadline_dt = None
    if payload.deadline and payload.deadline.strip():
        try:
            clean_val = payload.deadline.strip().replace('Z', '')
            if 'T' in clean_val:
                deadline_dt = datetime.fromisoformat(clean_val)
            else:
                deadline_dt = datetime.strptime(clean_val, "%Y-%m-%d")
        except Exception:
            deadline_dt = None

    doc_id = str(uuid.uuid4())
    # 1. Create Document record
    doc = Document(
        id=doc_id,
        title=payload.title,
        author=payload.author,
        source_file="template",
        owner_id=current_user.id,
        deadline=deadline_dt,
        submission_status="in_progress",
        compile_status="queued",
        compile_updated_at=datetime.utcnow()
    )
    db.add(doc)
    
    # 2. Add standard editable frontmatter sections
    frontmatter_titles = [
        ("Title Page", "book", 1),
        ("Copyright", "book", 1),
        ("About the Book", "book", 1),
        ("About Author 1", "book", 1),
        ("About Author 2", "book", 1),
        ("About Author 3", "book", 1),
        ("About Author 4", "book", 1),
        ("Key Features", "book", 1),
        ("Acknowledgement", "book", 1),
        ("Course Outcomes", "book", 1),
        ("Syllabus", "book", 1)
    ]
    
    position = 10
    for title, sec_type, level in frontmatter_titles:
        placeholder = f"# {title}\n\n[Write {title.lower()} content here...]"
        if title == "Copyright":
            placeholder = f"# Copyright\n\nCopyright © 2026 {payload.author or 'Publisher'}. All rights reserved."
        elif title == "Syllabus":
            placeholder = "# Syllabus\n\n| Module | Topic | Chapters |\n|---|---|---|\n| Module 1 | Intro | Chapter 1, 2 |"
        elif title == "About the Book":
            placeholder = f"""# {title}

<div class="rounded_div">
<p class="syllabus_header">About the Book</p>
<p>&nbsp;</p>
<p style="text-align:center;"><em><strong>Preface</strong></em></p>
<p><em>Write about the book</em></p>
<p><em><strong>Key Words:</strong></em></p>
<p><em>Write important keywords that are applicable for the subject..</em></p>
<p>&nbsp;</p>
</div>
<p>&nbsp;</p>
<p class="chapter_end">**************************</p>
<p>&nbsp;</p>"""
        elif title.startswith("About Author"):
            author_num = title.split()[-1]
            placeholder = f"""# {title}

<div class="rounded_div">
<p class="syllabus_header">Author {author_num} Name</p>
<p class="level_1_bold" style="text-align:center;">Author {author_num} Qualification</p>
<p class="level_1_bold" style="text-align:center;">Author {author_num} College</p>
<p><em><strong>Author’s Profile -</strong></em></p>
<p>Author Profile to be written by author</p>
<br/>
<p>&nbsp;</p>
</div>
<p>&nbsp;</p>
<p class="chapter_end">**************************</p>
<p>&nbsp;</p>"""
            
        sec = Section(
            id=str(uuid.uuid4()),
            document_id=doc_id,
            title=title,
            section_type=sec_type,
            level=level,
            position=position,
            raw_markdown=placeholder,
            formatted_markdown=placeholder,
            validated_markdown=placeholder,
            validation_status="passed",
            processing_status="validated"
        )
        db.add(sec)
        # Seed default assignment to "All Authors" (-1)
        perm = UserPermission(
            user_id=-1,
            document_id=doc_id,
            section_id=sec.id
        )
        db.add(perm)
        position += 10

    # Commit the document + frontmatter immediately so the client gets a
    # usable doc_id right away; the slow part (LLM calls / parsing / building
    # the rest of the outline) runs in the background from here on.
    db.commit()
    submit_job(_run_template_generation_job, doc_id, payload, position)

    return {"document_id": doc_id, "status": "queued"}

@app.post("/api/syllabus/extract")
def extract_syllabus(file: UploadFile = File(...), current_user: User = Depends(get_current_user)):
    """Returns the text of an uploaded syllabus for the admin to check. Nothing is stored."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Only admins can upload a syllabus.")
    data = file.file.read(MAX_SYLLABUS_BYTES + 1)
    if len(data) > MAX_SYLLABUS_BYTES:
        raise HTTPException(status_code=413, detail=f"This file is over {MAX_SYLLABUS_BYTES // (1024 * 1024)} MB. Paste the text instead.")
    try:
        syllabus, warning = read_syllabus_file(file.filename or "", data)
    except SyllabusError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"text": syllabus, "warning": warning}

_EXERCISE_TITLE_RE = re.compile(r"^Chapter \S+ (MCQ|True or False|Fill in the Blanks|Match the Following)$", re.IGNORECASE)

def _visible_requirements(user: User, doc: Document, sec: Section) -> Optional[Dict[str, Any]]:
    if not user.is_admin and doc.requirements_status != "approved":
        return None
    req = reqs.loads(sec.requirements)
    return None if req is None or reqs.is_empty(req) else req

@app.get("/api/documents/{doc_id}/requirements")
def get_book_requirements(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Only admins can review requirements.")
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    # Columns only: the section texts can be large
    rows = db.query(Section.id, Section.parent_id, Section.title, Section.level, Section.requirements)\
        .filter(Section.document_id == doc_id).order_by(Section.position).all()
    titles = {r.id: (r.title, r.parent_id) for r in rows}
    sections = []
    for r in rows:
        if r.requirements is None and (r.level < 3 or _EXERCISE_TITLE_RE.match(r.title or "")):
            continue
        path, parent, seen = [], r.parent_id, set()
        while parent in titles and parent not in seen:
            seen.add(parent)
            path.insert(0, titles[parent][0] or "")
            parent = titles[parent][1]
        sections.append({
            "id": r.id, "title": r.title or "", "group": " / ".join(path),
            "requirements": reqs.loads(r.requirements) or reqs.normalize({})
        })
    return {"title": doc.title, "status": doc.requirements_status, "sections": sections}

@app.put("/api/documents/{doc_id}/requirements")
def update_book_requirements(doc_id: str, payload: RequirementsUpdate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Only admins can change requirements.")
    if payload.status not in ("draft", "approved"):
        raise HTTPException(status_code=400, detail="Unknown status.")
    if not db.query(Document.id).filter(Document.id == doc_id).first():
        raise HTTPException(status_code=404, detail="Document not found.")
    for section_id, data in payload.sections.items():
        db.query(Section).filter(Section.id == section_id, Section.document_id == doc_id)\
            .update({Section.requirements: reqs.dumps(reqs.normalize(data))}, synchronize_session=False)
    db.query(Document).filter(Document.id == doc_id).update({Document.requirements_status: payload.status}, synchronize_session=False)
    db.commit()
    return {"status": payload.status}

def _check_response(check: SectionCheck, outdated: bool) -> Dict[str, Any]:
    return {**json.loads(check.result), "checked_at": check.created_at.isoformat() + "Z", "checked_by": check.username, "outdated": outdated}

def _latest_check(db: Session, user: User, doc: Document, sec: Section) -> Optional[Dict[str, Any]]:
    req = _visible_requirements(user, doc, sec)
    check = req and db.query(SectionCheck).filter(SectionCheck.section_id == sec.id).order_by(SectionCheck.id.desc()).first()
    return _check_response(check, check.fingerprint != section_check.fingerprint(sec.validated_markdown, req)) if check else None

# Checks wait on the AI for up to a minute; this stops them taking every server thread
_check_slots = threading.BoundedSemaphore(8)

@app.post("/api/sections/{section_id}/check")
@limiter.limit("30/minute")
def run_section_check(request: Request, section_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    sec = db.query(Section).filter(Section.id == section_id).first()
    if not sec:
        raise HTTPException(status_code=404, detail="Section not found.")
    doc = db.query(Document).filter(Document.id == sec.document_id).first()
    if not is_section_editable(current_user, doc, sec, db):
        raise HTTPException(status_code=403, detail="You do not have permission to check this section.")
    req = _visible_requirements(current_user, doc, sec)
    if not req:
        raise HTTPException(status_code=400, detail="This section has no requirements to check against.")
    markdown, title, username = sec.validated_markdown or "", sec.title or "", current_user.username
    key = ai_keys.decrypt(current_user.ai_key_encrypted)
    db.close()  # give the database connection back while the AI is thinking

    if not _check_slots.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="Several sections are being checked right now. Try again in a minute.")
    try:
        result = section_check.check_section(markdown, title, req, key)
    except NoKey as e:
        raise HTTPException(status_code=428, detail=str(e))  # the page opens the AI key window
    except AIError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        _check_slots.release()

    if not db.query(Section.id).filter(Section.id == section_id).first():
        raise HTTPException(status_code=404, detail="Section not found.")
    check = SectionCheck(section_id=section_id, username=username, fingerprint=section_check.fingerprint(markdown, req),
                         result=json.dumps(result, ensure_ascii=False))
    db.add(check)
    db.commit()
    return _check_response(check, False)

@app.get("/api/documents/{doc_id}/checks")
def get_book_checks(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Progress of every section that has requirements, for the admin's review."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin authorization required.")
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    from sqlalchemy import func
    newest = db.query(func.max(SectionCheck.id)).join(Section).filter(Section.document_id == doc_id).group_by(SectionCheck.section_id)
    checks = {c.section_id: c for c in db.query(SectionCheck).filter(SectionCheck.id.in_(newest.scalar_subquery()))}
    sections = []
    rows = db.query(Section.id, Section.title, Section.requirements, Section.validated_markdown)\
        .filter(Section.document_id == doc_id, Section.requirements.isnot(None)).order_by(Section.position)
    for row in rows:
        req = reqs.loads(row.requirements)
        if req is None or reqs.is_empty(req):
            continue
        check = checks.get(row.id)
        sections.append({
            "id": row.id, "title": row.title or "", "word_budget": req["word_budget"],
            "words": section_check.count_words(section_check.plain_text(row.validated_markdown)),
            "check": _check_response(check, check.fingerprint != section_check.fingerprint(row.validated_markdown, req)) if check else None
        })
    return {"title": doc.title, "sections": sections}

def _run_template_generation_job(db: Session, doc_id: str, payload: "CreateTemplatePayload", position: int) -> None:
    """Builds the rest of a newly-created document's outline (chapters/
    sections, including any LLM blueprint calls) on a background thread.
    Owns its own DB session (passed in by submit_job)."""
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        return
    try:
        doc.compile_status = "running"
        doc.compile_updated_at = datetime.utcnow()
        db.commit()

        warning = _build_template_structure(db, doc_id, payload, position)

        doc = db.query(Document).filter(Document.id == doc_id).first()
        doc.compile_status = "success"
        doc.compile_error = warning  # the wizard shows it when the outline is ready
        doc.compile_updated_at = datetime.utcnow()
        db.commit()
    except Exception as e:
        logger.exception(f"Template structure generation failed for document {doc_id}")
        db.rollback()
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if doc:
            doc.compile_status = "failed"
            doc.compile_error = str(e)
            doc.compile_updated_at = datetime.utcnow()
            db.commit()

def _build_template_structure(db: Session, doc_id: str, payload: "CreateTemplatePayload", position: int) -> Optional[str]:
    """Returns a warning for the admin if the AI outline may be incomplete."""
    # 3. Add modules, chapters, sections hierarchy
    chapters = []
    warning = None

    if payload.uploaded_jsons:
        logger.info(f"Consuming {len(payload.uploaded_jsons)} uploaded JSON blocks directly.")
        for item in payload.uploaded_jsons:
            if isinstance(item, list):
                for sub_item in item:
                    if isinstance(sub_item, dict) and "chapter_id" in sub_item:
                        ch_id = sub_item["chapter_id"]
                        ch_title = sub_item.get("title", f"Chapter {ch_id}")
                        chapters.append((ch_id, ch_title, sub_item))
            elif isinstance(item, dict):
                if "chapters" in item and isinstance(item["chapters"], list):
                    for sub_item in item["chapters"]:
                        if isinstance(sub_item, dict) and "chapter_id" in sub_item:
                            ch_id = sub_item["chapter_id"]
                            ch_title = sub_item.get("title", f"Chapter {ch_id}")
                            chapters.append((ch_id, ch_title, sub_item))
                elif "chapter_id" in item:
                    ch_id = item["chapter_id"]
                    ch_title = item.get("title", f"Chapter {ch_id}")
                    chapters.append((ch_id, ch_title, item))
                    
        if not chapters:
            raise ValueError(
                "No valid chapter JSON structures found in uploaded files. Please ensure each chapter has a 'chapter_id' and 'sections' field."
            )
            
        output_dir = f"blueprints/{doc_id}"
        os.makedirs(output_dir, exist_ok=True)
        from blueprints.generate_blueprints import save_chapter
        for chapter_id, chapter_title, ch_data in chapters:
            try:
                save_chapter(ch_data, chapter_id, payload.title, output_dir)
            except Exception as ex:
                logger.error(f"Error saving uploaded chapter blueprint: {ex}")
                
    elif payload.syllabus_text and payload.syllabus_text.strip():
        if payload.basic_outline:
            chapters = basic_outline(payload.syllabus_text)
            if not chapters:
                raise ValueError("No \"Module\" or \"Chapter\" headings were found in the syllabus, so a basic outline can't be made from it.")
        else:
            # Read here rather than passed along, so the key never sits in the job queue
            creator = db.query(User).join(Document, Document.owner_id == User.id).filter(Document.id == doc_id).first()
            chapters, warning = generate_chapters(
                payload.syllabus_text, payload.title, payload.stream or "BCom", payload.year or "SY",
                payload.university or "Mumbai University", ai_keys.decrypt(creator.ai_key_encrypted if creator else None)
            )

        from blueprints.generate_blueprints import save_chapter
        for chapter_id, _, ch_data in chapters:
            try:
                save_chapter(ch_data, chapter_id, payload.title, f"blueprints/{doc_id}")
            except Exception as ex:
                logger.error(f"Error saving chapter blueprint: {ex}")

    if not chapters:
        # Legacy loop creation fallback
        logger.info("No chapters parsed/provided. Creating legacy generic outline skeleton.")
        num_mods = payload.modules if payload.modules is not None else 3
        num_chaps = payload.chapters if payload.chapters is not None else 2
        num_subs = payload.subtopics if payload.subtopics is not None else 4
        
        for m in range(1, num_mods + 1):
            for c in range(1, num_chaps + 1):
                chapter_id = f"M{m}C{c}"
                chapter_title = f"[Chapter Title]"
                sections = []
                for s in range(1, num_subs + 1):
                    sections.append({
                        "id": f"{chapter_id}S{s}",
                        "title": "[Subtopic Title]"
                    })
                ch_data = {
                    "chapter_id": chapter_id,
                    "title": chapter_title,
                    "sections": sections
                }
                chapters.append((chapter_id, chapter_title, ch_data))

    # The AI refers to sections by id ("M1C1S2"); authors need titles
    section_titles = {}
    for chapter_id, _, data in chapters:
        match = re.match(r'M\d+C(\d+)', chapter_id, re.IGNORECASE)
        for s_idx, s_data in enumerate([s for s in (data.get("sections") or []) if isinstance(s, dict)], 1):
            section_titles[str(s_data.get("id"))] = f"{match.group(1) if match else '1'}.{s_idx} {s_data.get('title', 'Section')}"

    has_requirements = False

    # Insert chapters/sections from parsed outline
    modules_map = {}
    for chapter_id, chapter_title, data in chapters:
        m = re.match(r'M(\d+)C(\d+)', chapter_id, re.IGNORECASE)
        m_num = m.group(1) if m else "1"
        if m_num not in modules_map:
            modules_map[m_num] = []
        modules_map[m_num].append((chapter_id, chapter_title, data))
        
    for m_num in sorted(modules_map.keys(), key=int):
        m_title = f"Module {m_num}"
        m_id = str(uuid.uuid4())
        m_sec = Section(
            id=m_id,
            document_id=doc_id,
            title=m_title,
            section_type="chapter",
            level=1,
            position=position,
            raw_markdown=f"# {m_title}\n\n[Module introduction here...]",
            formatted_markdown=f"# {m_title}",
            validated_markdown=f"# {m_title}",
            validation_status="passed",
            processing_status="validated"
        )
        db.add(m_sec)
        position += 10
        
        chapters_list = modules_map[m_num]
        def get_ch_num(item):
            ch_id = item[0]
            match = re.match(r'M\d+C(\d+)', ch_id, re.IGNORECASE)
            return int(match.group(1)) if match else 1
        chapters_list.sort(key=get_ch_num)
        
        for chapter_id, chapter_title, data in chapters_list:
            match = re.match(r'M\d+C(\d+)', chapter_id, re.IGNORECASE)
            c_num = match.group(1) if match else "1"
            
            c_id = str(uuid.uuid4())
            c_title = f"Chapter {c_num}: {chapter_title}"
            c_sec = Section(
                id=c_id,
                document_id=doc_id,
                parent_id=m_id,
                title=c_title,
                section_type="chapter",
                level=2,
                position=position,
                raw_markdown=f"## {c_title}\n\n[Chapter introduction here...]",
                formatted_markdown=f"## {c_title}",
                validated_markdown=f"## {c_title}",
                validation_status="passed",
                processing_status="validated"
            )
            db.add(c_sec)
            position += 10
            
            sections = [s for s in (data.get("sections") or []) if isinstance(s, dict)]
            for s_idx, s_data in enumerate(sections, 1):
                s_title = f"{c_num}.{s_idx} {s_data.get('title', 'Section')}"
                
                requirements = reqs.normalize(s_data)
                requirements = reqs.name_sections(requirements, section_titles)
                has_requirements = has_requirements or not reqs.is_empty(requirements)
                section_markdown = f"### {s_title}\n\n{reqs.PLACEHOLDER}"

                s_id = str(uuid.uuid4())
                s_sec = Section(
                    id=s_id,
                    document_id=doc_id,
                    parent_id=c_id,
                    title=s_title,
                    section_type="topic",
                    level=3,
                    position=position,
                    raw_markdown=section_markdown,
                    formatted_markdown=f"### {s_title}",
                    validated_markdown=section_markdown,
                    requirements=reqs.dumps(requirements),
                    validation_status="passed",
                    processing_status="validated"
                )
                db.add(s_sec)
                position += 10
                
            exercise_types = [
                ("MCQ", f"### MCQ\n\nQ1. [Enter question text here]\nA) [Option A]\nB) [Option B]\nC) [Option C]\nD) [Option D]\n<!-- ANSWER: B -->"),
                ("True or False", f"### True or False\n\nQ1. [Enter question text here]\nTrue / False\n<!-- ANSWER: True -->"),
                ("Fill in the Blanks", f"### Fill in the Blanks\n\nQ1. The capital of France is __________.\n<!-- ANSWER: Paris -->"),
                ("Match the Following", f"### Match the Following\n\nQ1. Match the following:\n1. Python | A. Programming Language\n2. HTML | B. Markup Language\n<!-- ANSWER: 1-A, 2-B -->")
            ]
            
            for ex_name, ex_tpl in exercise_types:
                ex_title = f"Chapter {c_num} {ex_name}"
                ex_sec = Section(
                    id=str(uuid.uuid4()),
                    document_id=doc_id,
                    parent_id=c_id,
                    title=ex_title,
                    section_type="topic",
                    level=3,
                    position=position,
                    raw_markdown=ex_tpl,
                    formatted_markdown=ex_tpl,
                    validated_markdown=ex_tpl,
                    validation_status="passed",
                    processing_status="validated"
                )
                db.add(ex_sec)
                position += 10
                
    # 4. Add backmatter sections
    backmatter_titles = [
        ("Practice Questions", "chapter", 1),
        ("Answers to Exercises", "chapter", 1)
    ]
    for title, sec_type, level in backmatter_titles:
        sec = Section(
            id=str(uuid.uuid4()),
            document_id=doc_id,
            title=title,
            section_type=sec_type,
            level=level,
            position=position,
            raw_markdown=f"# {title}\n\n[Answers are dynamically generated here upon final compilation...]",
            formatted_markdown=f"# {title}",
            validated_markdown=f"# {title}",
            validation_status="passed",
            processing_status="validated"
        )
        db.add(sec)
        position += 10

    if has_requirements:
        # Authors see them once an admin has approved them
        db.query(Document).filter(Document.id == doc_id).update({Document.requirements_status: "draft"})
    db.commit()
    return warning

def is_section_editable(user: User, doc: Document, sec: Section, db: Session) -> bool:
    if getattr(doc, "submission_status", None) == "approved" and not user.is_admin:
        return False
    if user.is_admin or doc.owner_id == user.id:
        return True
    if not doc.is_collaborative:
        return doc.owner_id == user.id
        
    has_access = db.query(BookAccess).filter(BookAccess.document_id == doc.id, BookAccess.user_id == user.id).first() is not None
    if not has_access:
        return False
        
    frontmatter_titles = ["Title Page", "Copyright", "About the Book", "About the Author", "Key Features", "Acknowledgement", "Course Outcomes", "Syllabus"]
    
    curr = sec
    visited = set()
    while curr and curr.parent_id and curr.id not in visited:
        visited.add(curr.id)
        curr = db.query(Section).filter(Section.id == curr.parent_id).first()
        
    if not curr:
        return False
        
    perm = db.query(UserPermission).filter(
        (UserPermission.document_id == doc.id) &
        (UserPermission.section_id == curr.id) &
        ((UserPermission.user_id == user.id) | (UserPermission.user_id == -1))
    ).first()
    return perm is not None

def is_section_readable(user: User, doc: Document, sec: Section, db: Session) -> bool:
    if user.is_admin or doc.owner_id == user.id:
        return True
    if not doc.is_collaborative:
        return doc.owner_id == user.id
        
    has_access = db.query(BookAccess).filter(BookAccess.document_id == doc.id, BookAccess.user_id == user.id).first() is not None
    if not has_access:
        return False
        
    frontmatter_titles = ["Title Page", "Copyright", "About the Book", "About the Author", "Key Features", "Acknowledgement", "Course Outcomes", "Syllabus"]
    
    curr = sec
    visited = set()
    while curr and curr.parent_id and curr.id not in visited:
        visited.add(curr.id)
        curr = db.query(Section).filter(Section.id == curr.parent_id).first()
        
    if not curr:
        return False
        
    if curr.title in frontmatter_titles:
        return True
        
    perm = db.query(UserPermission).filter(
        (UserPermission.document_id == doc.id) &
        (UserPermission.section_id == curr.id) &
        ((UserPermission.user_id == user.id) | (UserPermission.user_id == -1))
    ).first()
    return perm is not None

@app.get("/api/documents/{doc_id}/sections")
def list_document_sections(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
        
    if not current_user.is_admin and doc.owner_id != current_user.id:
        if doc.is_collaborative:
            has_access = db.query(BookAccess).filter(BookAccess.document_id == doc_id, BookAccess.user_id == current_user.id).first() is not None
            if not has_access:
                raise HTTPException(status_code=403, detail="Access denied.")
        else:
            raise HTTPException(status_code=403, detail="Access denied.")
            
    sections = db.query(Section)\
        .filter(Section.document_id == doc_id)\
        .order_by(Section.position)\
        .all()
        
    if not sections:
        raise HTTPException(status_code=404, detail="No sections found.")
        
    return [{
        "id": sec.id,
        "parent_id": sec.parent_id,
        "title": sec.title,
        "level": sec.level,
        "position": sec.position,
        "section_type": sec.section_type,
        "is_submitted": bool(sec.is_submitted),
        "submitted_at": sec.submitted_at.isoformat() if sec.submitted_at else None,
        "submitted_by": sec.submitted_by,
        "editable": is_section_editable(current_user, doc, sec, db),
        "readable": is_section_readable(current_user, doc, sec, db)
    } for sec in sections]

@app.put("/api/documents/{doc_id}/sections/reorder")
def reorder_document_sections(doc_id: str, payload: ReorderSectionsPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    if getattr(doc, "submission_status", None) == "approved" and not current_user.is_admin:
        raise HTTPException(status_code=403, detail="This book has been approved and marked complete. It is locked for editing.")
        
    if not current_user.is_admin and doc.owner_id != current_user.id:
        if doc.is_collaborative:
            has_access = db.query(BookAccess).filter(BookAccess.document_id == doc_id, BookAccess.user_id == current_user.id).first() is not None
            if not has_access:
                raise HTTPException(status_code=403, detail="Access denied.")
        else:
            raise HTTPException(status_code=403, detail="Access denied.")
            
    for index, sec_id in enumerate(payload.section_ids):
        db.query(Section).filter(
            Section.document_id == doc_id,
            Section.id == sec_id
        ).update({Section.position: (index + 1) * 10})
        
    db.commit()
    return {"status": "success", "message": "Outline reordered."}

@app.post("/api/documents/{doc_id}/sections/move")
def move_document_section(doc_id: str, payload: MoveSectionPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
        
    sec = db.query(Section).filter(Section.document_id == doc_id, Section.id == payload.section_id).first()
    if not sec:
        raise HTTPException(status_code=404, detail="Section not found.")
        
    if not is_section_editable(current_user, doc, sec, db):
        raise HTTPException(status_code=403, detail="Permission denied.")
        
    old_level = sec.level
    
    if payload.relation == 'root':
        sec.parent_id = None
        sec.level = 1
        target_pos = sec.position
    else:
        target = db.query(Section).filter(Section.document_id == doc_id, Section.id == payload.target_id).first()
        if not target:
            raise HTTPException(status_code=404, detail="Target section not found.")
            
        if payload.relation == 'child':
            sec.parent_id = target.id
            sec.level = target.level + 1
            target_pos = target.position + 1
        elif payload.relation == 'sibling':
            sec.parent_id = target.parent_id
            sec.level = target.level
            target_pos = target.position + 1
        else:
            raise HTTPException(status_code=400, detail="Invalid relation type.")
            
    # Update levels of all descendants recursively
    level_delta = sec.level - old_level
    if level_delta != 0:
        def update_descendants_level(parent_id, delta):
            children = db.query(Section).filter(Section.parent_id == parent_id).all()
            for child in children:
                child.level += delta
                db.add(child)
                update_descendants_level(child.id, delta)
        update_descendants_level(sec.id, level_delta)
        
    # Temporarily set the moved section's position to target_pos
    sec.position = target_pos
    db.add(sec)
    db.commit()
    
    # Re-query all sections of the document, order them by position (handling decimal positions appropriately)
    all_sections = db.query(Section).filter(Section.document_id == doc_id).all()
    
    # Sort them statefully. If positions are equal, the moved one (sec) goes after the target.
    all_sections.sort(key=lambda s: (s.position, 1 if s.id == sec.id else 0))
    
    # Re-assign positions as clean multiples of 10
    for idx, s in enumerate(all_sections):
        s.position = (idx + 1) * 10
        db.add(s)
        
    db.commit()
    return {"status": "success", "message": "Hierarchy and order updated."}

@app.post("/api/documents/{doc_id}/sections")
def add_section_node(doc_id: str, payload: AddSectionPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    if getattr(doc, "submission_status", None) == "approved" and not current_user.is_admin:
        raise HTTPException(status_code=403, detail="This book has been approved and marked complete. It is locked for editing.")
        
    level = payload.level
    position = 10
    parent_id = payload.parent_id
    
    if parent_id:
        parent = db.query(Section).filter(Section.id == parent_id).first()
        if not parent:
            raise HTTPException(status_code=404, detail="Parent section not found.")
        if not is_section_editable(current_user, doc, parent, db):
            raise HTTPException(status_code=403, detail="You do not have permission to edit this module.")
        level = parent.level + 1
        
        db.query(Section).filter(
            Section.document_id == doc_id,
            Section.position > parent.position
        ).update({Section.position: Section.position + 10})
        position = parent.position + 10
    else:
        # Creating a module node or page (level 1). Allow if admin/owner or has any permission on this document.
        if not current_user.is_admin and doc.owner_id != current_user.id:
            has_any_perm = db.query(UserPermission).filter(
                (UserPermission.document_id == doc_id) &
                ((UserPermission.user_id == current_user.id) | (UserPermission.user_id == -1))
            ).first()
            if not has_any_perm:
                raise HTTPException(status_code=403, detail="Only authorized authors can create level-1 pages or modules.")
        from sqlalchemy import func
        max_pos = db.query(func.max(Section.position)).filter(Section.document_id == doc_id).scalar()
        position = (max_pos or 0) + 10
        
    new_sec = Section(
        id=str(uuid.uuid4()),
        document_id=doc_id,
        parent_id=parent_id,
        title=payload.title,
        section_type=payload.section_type,
        level=level,
        position=position,
        raw_markdown=f"# {payload.title}\n\n[Write content here...]",
        formatted_markdown=f"# {payload.title}",
        validated_markdown=f"# {payload.title}",
        validation_status="passed",
        processing_status="validated"
    )
    db.add(new_sec)
    db.commit()
    
    if level == 1 and payload.section_type == 'chapter':
        child_id = str(uuid.uuid4())
        child_title = "Chapter 1: [Chapter Title]"
        child_sec = Section(
            id=child_id,
            document_id=doc_id,
            parent_id=new_sec.id,
            title=child_title,
            section_type="chapter",
            level=2,
            position=position + 1,
            raw_markdown=f"## {child_title}\n\n[Chapter introduction here...]",
            formatted_markdown=f"## {child_title}",
            validated_markdown=f"## {child_title}",
            validation_status="passed",
            processing_status="validated"
        )
        db.add(child_sec)
        db.commit()
        
    return {"status": "success", "section_id": new_sec.id}

@app.put("/api/sections/{section_id}/rename")
def rename_section(section_id: str, payload: RenameSectionPayload, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    sec = db.query(Section).filter(Section.id == section_id).first()
    if not sec:
        raise HTTPException(status_code=404, detail="Section not found.")
    doc = db.query(Document).filter(Document.id == sec.document_id).first()
    if not is_section_editable(current_user, doc, sec, db):
        raise HTTPException(status_code=403, detail="You do not have permission to rename this section.")
    sec.title = payload.title
    db.add(sec)
    db.commit()
    return {"status": "success"}

def _delete_descendants_recursive(db: Session, parent_id: str):
    children = db.query(Section).filter(Section.parent_id == parent_id).all()
    for child in children:
        _delete_descendants_recursive(db, child.id)
        db.delete(child)

@app.delete("/api/sections/{section_id}")
def delete_section(section_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    sec = db.query(Section).filter(Section.id == section_id).first()
    if not sec:
        raise HTTPException(status_code=404, detail="Section not found.")
    doc = db.query(Document).filter(Document.id == sec.document_id).first()
    if not is_section_editable(current_user, doc, sec, db):
        raise HTTPException(status_code=403, detail="You do not have permission to delete this section.")
    
    _delete_descendants_recursive(db, sec.id)
    db.delete(sec)
    db.commit()
    return {"status": "success"}

@app.get("/api/sections/{section_id}")
def get_section(section_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    sec = db.query(Section).filter(Section.id == section_id).first()
    if not sec:
        raise HTTPException(status_code=404, detail="Section not found.")
    doc = db.query(Document).filter(Document.id == sec.document_id).first()
    if not is_section_readable(current_user, doc, sec, db):
        raise HTTPException(status_code=403, detail="You do not have permission to read this section.")
    return {
        "id": sec.id,
        "title": sec.title,
        "level": sec.level,
        "section_type": sec.section_type,
        "is_submitted": bool(sec.is_submitted),
        "submitted_at": sec.submitted_at.isoformat() if sec.submitted_at else None,
        "submitted_by": sec.submitted_by,
        "raw_markdown": sec.raw_markdown or "",
        "validated_markdown": sec.validated_markdown or "",
        "requirements": _visible_requirements(current_user, doc, sec),
        "requirements_status": doc.requirements_status,
        "check": _latest_check(db, current_user, doc, sec),
        "editable": is_section_editable(current_user, doc, sec, db)
    }

@app.put("/api/sections/{section_id}/submission-status")
def toggle_section_submission(section_id: str, payload: SectionSubmissionToggle, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    sec = db.query(Section).filter(Section.id == section_id).first()
    if not sec:
        raise HTTPException(status_code=404, detail="Section not found.")
    doc = db.query(Document).filter(Document.id == sec.document_id).first()
    if not is_section_editable(current_user, doc, sec, db):
        raise HTTPException(status_code=403, detail="You do not have permission to modify this section.")
        
    sec.is_submitted = payload.is_submitted
    if payload.is_submitted:
        sec.submitted_at = datetime.utcnow()
        sec.submitted_by = current_user.username
    else:
        sec.submitted_at = None
        sec.submitted_by = None
        
    db.add(sec)
    db.commit()
    
    return {
        "status": "success",
        "section_id": sec.id,
        "is_submitted": sec.is_submitted,
        "submitted_at": sec.submitted_at.isoformat() if sec.submitted_at else None,
        "submitted_by": sec.submitted_by
    }

_INLINE_IMAGE_RE = re.compile(r"data:image/(png|jpe?g|gif|webp|bmp);base64,([A-Za-z0-9+/]+={0,2})", re.IGNORECASE)


def externalize_inline_images(markdown: str) -> str:
    """Moves base64 images embedded in section text into uploads/ files.

    Embedded images made single sections 10 MB+, re-sent on every autosave.
    The relative "uploads/..." form is what all three exporters understand.
    Anything that can't be decoded is left exactly as it was.
    """
    def _replace(match):
        try:
            data = base64.b64decode(match.group(2), validate=True)
        except ValueError:
            return match.group(0)
        uploads = settings.DATA_DIR / "uploads"
        stem = f"inline_{hashlib.sha256(data).hexdigest()[:32]}"
        # Already stored by an earlier autosave? (shrinking may have changed its type)
        for known in (".png", ".jpg", ".gif", ".webp", ".bmp"):
            if (uploads / f"{stem}{known}").exists():
                return f"uploads/{stem}{known}"
        try:
            data, ext = shrink_image(data)
        except (ImageTooLarge, InvalidImage):
            ext = "." + match.group(1).lower().replace("jpeg", "jpg")
        filename = f"{stem}{ext}"
        dest = uploads / filename
        if not dest.exists():
            tmp = dest.with_name(f"{filename}.{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_bytes(data)
                os.replace(str(tmp), str(dest))
            except OSError as e:
                # Never lose an author's text over an image: keep it embedded
                # unless a parallel save already wrote the same file.
                _remove_file(tmp)
                if not dest.exists():
                    logger.warning(f"Could not store inline image {filename}: {e}")
                    return match.group(0)
        return f"uploads/{filename}"

    return _INLINE_IMAGE_RE.sub(_replace, markdown) if "base64," in markdown else markdown


@app.put("/api/sections/{section_id}")
def update_section(section_id: str, data: SectionUpdate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    sec = db.query(Section).filter(Section.id == section_id).first()
    if not sec:
        raise HTTPException(status_code=404, detail="Section not found.")
    doc = db.query(Document).filter(Document.id == sec.document_id).first()
    if not is_section_editable(current_user, doc, sec, db):
        raise HTTPException(status_code=403, detail="You do not have permission to edit this section.")
        
    markdown = externalize_inline_images(data.validated_markdown)
    sec.raw_markdown = markdown
    sec.validated_markdown = markdown
    sec.formatted_markdown = markdown
    sec.processing_status = "validated"
    sec.validation_status = "passed"
    
    from app.epub.generator import MarkdownToHtmlConverter
    converter = MarkdownToHtmlConverter()
    sec.html_content = converter.convert(markdown)
    
    db.add(sec)
    db.commit()
    
    generator = EpubGenerator(db)
    html_preview = generator.post_process_html(sec.html_content, is_preview=True)
    
    return {
        "status": "success",
        "html_preview": html_preview
    }

def find_epub_file(doc_id: str) -> Optional[Path]:
    epub_dir = settings.DATA_DIR / "epub"
    if not epub_dir.exists():
        return None
    for f in epub_dir.glob("*.epub"):
        if doc_id[:8] in f.name:
            return f
    return None

def _run_epub_compile_job(db: Session, doc_id: str, epub_output_path_str: str) -> None:
    """Runs the actual EPUB build on a background thread. Owns its own DB
    session (passed in by submit_job) and always leaves compile_status in a
    terminal state so the frontend's polling loop can't hang forever."""
    epub_output_path = Path(epub_output_path_str)
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        return
    try:
        doc.compile_status = "running"
        doc.compile_updated_at = datetime.utcnow()
        db.commit()

        with export_slot():
            generator = EpubGenerator(db)
            compiled_epub_path = generator.generate_epub(doc_id, epub_output_path)

        try:
            shutil.copy2(compiled_epub_path, settings.WORKSPACE_DIR / "reproduced.epub")
        except Exception as e:
            logger.warning(f"Could not copy reproduced.epub to workspace root: {e}")

        doc = db.query(Document).filter(Document.id == doc_id).first()
        doc.compile_status = "success"
        doc.compile_error = None
        doc.compile_updated_at = datetime.utcnow()
        db.commit()
    except Exception as e:
        logger.exception(f"EPUB compile failed for document {doc_id}")
        db.rollback()
        doc = db.query(Document).filter(Document.id == doc_id).first()
        if doc:
            doc.compile_status = "failed"
            doc.compile_error = str(e)
            doc.compile_updated_at = datetime.utcnow()
            db.commit()

@app.post("/api/documents/{doc_id}/recompile")
def recompile_book(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")

    if not current_user.is_admin and doc.owner_id != current_user.id:
        has_any_perm = db.query(UserPermission).filter(UserPermission.user_id == current_user.id, UserPermission.document_id == doc_id).first()
        if not has_any_perm:
            raise HTTPException(status_code=403, detail="Access denied.")

    sanitized_title = re.sub(r'[\/:*?"<>|]', '', doc.title)
    sanitized_title = sanitized_title.lower().replace(' ', '_')
    epub_filename = f"{sanitized_title}_{doc.id[:8]}.epub"

    epub_dir = settings.DATA_DIR / "epub"
    epub_dir.mkdir(parents=True, exist_ok=True)
    epub_output_path = epub_dir / epub_filename

    doc.compile_status = "queued"
    doc.compile_error = None
    doc.compile_updated_at = datetime.utcnow()
    db.commit()

    submit_job(_run_epub_compile_job, doc_id, str(epub_output_path))

    return {
        "status": "queued",
        "download_url": f"/api/documents/{doc_id}/download"
    }

@app.get("/api/documents/{doc_id}/compile-status")
def get_compile_status(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    return {
        "status": doc.compile_status or "idle",
        "error": doc.compile_error,
        "updated_at": doc.compile_updated_at.isoformat() if doc.compile_updated_at else None
    }

@app.get("/api/documents/{doc_id}/download")
def download_epub(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
        
    if not current_user.is_admin and doc.owner_id != current_user.id:
        has_any_perm = db.query(UserPermission).filter(UserPermission.user_id == current_user.id, UserPermission.document_id == doc_id).first()
        if not has_any_perm:
            raise HTTPException(status_code=403, detail="Access denied.")
            
    epub_path = find_epub_file(doc_id)
    if not epub_path or not epub_path.exists():
        raise HTTPException(status_code=404, detail="Compiled EPUB not found.")
    return FileResponse(
        path=epub_path,
        filename=epub_path.name,
        media_type="application/epub+zip"
    )

# PDF/DOCX are built on demand inside the request. They share the export slot
# with EPUB compiles so only one whole-book build is in memory at a time, and
# are written to a temp file (deleted after sending) instead of a BytesIO.
EXPORT_WAIT_SECONDS = float(os.environ.get("EXPORT_WAIT_SECONDS", "120"))
_exports_dir = settings.DATA_DIR / "exports"
_exports_dir.mkdir(parents=True, exist_ok=True)


def _new_export_path(suffix: str) -> Path:
    return _exports_dir / f"{uuid.uuid4().hex}{suffix}"


def _remove_file(path: Path) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning(f"Could not remove temp export {path}: {e}")


def _export_busy_response() -> HTMLResponse:
    # Downloads are opened with window.open, so answer with a readable page.
    return HTMLResponse(
        "<!doctype html><meta charset='utf-8'><title>Export busy</title>"
        "<body style='font-family:sans-serif;padding:2em'>"
        "<h2>Another book export is running</h2>"
        "<p>Please close this tab and try the download again in a minute.</p></body>",
        status_code=503,
        headers={"Retry-After": "60"},
    )


@app.get("/api/documents/{doc_id}/download/docx")
def download_docx(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
        
    if not current_user.is_admin and doc.owner_id != current_user.id:
        has_any_perm = db.query(UserPermission).filter(UserPermission.user_id == current_user.id, UserPermission.document_id == doc_id).first()
        if not has_any_perm:
            raise HTTPException(status_code=403, detail="Access denied.")
            
    out_path = _new_export_path(".docx")
    try:
        filter_user = None if (current_user.is_admin or doc.owner_id == current_user.id) else current_user
        with export_slot(timeout=EXPORT_WAIT_SECONDS):
            generator = DocxGenerator(db)
            docx_doc = generator.generate(doc_id, user=filter_user)
            docx_doc.save(str(out_path))
            del docx_doc

        return FileResponse(
            str(out_path),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=f"book_{doc_id[:8]}.docx",
            background=BackgroundTask(_remove_file, out_path),
        )
    except ExportBusy:
        return _export_busy_response()
    except Exception as e:
        _remove_file(out_path)
        logger.exception(f"DOCX download failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/documents/{doc_id}/download/pdf")
def download_pdf(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
        
    if not current_user.is_admin and doc.owner_id != current_user.id:
        has_any_perm = db.query(UserPermission).filter(UserPermission.user_id == current_user.id, UserPermission.document_id == doc_id).first()
        if not has_any_perm:
            raise HTTPException(status_code=403, detail="Access denied.")
            
    out_path = _new_export_path(".pdf")
    try:
        filter_user = None if (current_user.is_admin or doc.owner_id == current_user.id) else current_user
        with export_slot(timeout=EXPORT_WAIT_SECONDS):
            generator = PdfGenerator(db)
            with open(out_path, "wb") as fh:
                success = generator.generate(doc_id, fh, user=filter_user)
        if not success:
            raise Exception("PDF compilation error.")

        return FileResponse(
            str(out_path),
            media_type="application/pdf",
            filename=f"book_{doc_id[:8]}.pdf",
            background=BackgroundTask(_remove_file, out_path),
        )
    except ExportBusy:
        _remove_file(out_path)
        return _export_busy_response()
    except Exception as e:
        _remove_file(out_path)
        logger.exception(f"PDF download failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/documents/{doc_id}")
def delete_document(doc_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if current_user.is_admin:
        doc = db.query(Document).filter(Document.id == doc_id).first()
    else:
        doc = db.query(Document).filter(Document.id == doc_id, Document.owner_id == current_user.id).first()
        
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    
    db.delete(doc)
    db.commit()
    
    # Clean up generated EPUB file
    epub_path = find_epub_file(doc_id)
    if epub_path and epub_path.exists():
        try:
            epub_path.unlink()
        except Exception as e:
            logger.warning(f"Failed to delete EPUB file {epub_path}: {e}")
            
    return {"status": "success"}

ALLOWED_UPLOAD_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
ALLOWED_UPLOAD_CONTENT_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/x-ms-bmp"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10MB, before shrinking
MAX_BOOK_IMAGE_BYTES = int(os.environ.get("MAX_BOOK_IMAGE_MB", "200")) * 1024 * 1024
MIN_FREE_DISK_BYTES = int(os.environ.get("MIN_FREE_DISK_MB", "2048")) * 1024 * 1024
_UPLOAD_REF_RE = re.compile(r"uploads/([\w.\-]+)")


def book_image_bytes(db: Session, doc_id: str) -> int:
    """Total size of the uploaded images a book's saved text refers to.

    Counted from the text, so deleting an image from the book frees its space.
    """
    names = set()
    rows = db.query(Section.validated_markdown).filter(
        Section.document_id == doc_id, Section.validated_markdown.like("%uploads/%"))
    for (markdown,) in rows:
        names.update(_UPLOAD_REF_RE.findall(markdown))
    total = 0
    for name in names:
        try:
            total += (settings.DATA_DIR / "uploads" / name).stat().st_size
        except OSError:
            pass
    return total


# 413 tells the editor to take the rejected image back out of the text;
# 400 leaves it in place.
@app.post("/api/media/upload")
def upload_media(file: UploadFile = File(...), document_id: Optional[str] = Form(None), db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    uploads_dir = settings.DATA_DIR / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTENSIONS or file.content_type not in ALLOWED_UPLOAD_CONTENT_TYPES:
        raise HTTPException(status_code=400, detail="Only image uploads (png, jpg, gif, webp, bmp) are allowed.")

    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"This image is over {MAX_UPLOAD_BYTES // (1024 * 1024)} MB. Please use a smaller one.")
    if shutil.disk_usage(str(uploads_dir)).free < MIN_FREE_DISK_BYTES:
        logger.error("Image upload refused: server disk is nearly full.")
        raise HTTPException(status_code=413, detail="The server is low on space. Please contact the admin.")

    try:
        stored, ext = shrink_image(data)
    except ImageTooLarge:
        raise HTTPException(status_code=413, detail="This image has too many pixels. Please use a smaller one.")
    except InvalidImage:
        raise HTTPException(status_code=400, detail="This file isn't a readable image.")

    if document_id and book_image_bytes(db, document_id) + len(stored) > MAX_BOOK_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail=f"This book has reached its {MAX_BOOK_IMAGE_BYTES // (1024 * 1024)} MB image limit. Remove some images or contact the admin.")

    unique_filename = f"{uuid.uuid4()}{ext}"
    (uploads_dir / unique_filename).write_bytes(stored)
    return {
        "url": f"/uploads/{unique_filename}", "location": f"/uploads/{unique_filename}", "filename": file.filename,
        "original_bytes": len(data), "stored_bytes": len(stored)
    }

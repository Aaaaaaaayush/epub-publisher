from datetime import datetime
from sqlalchemy import Column, String, Integer, DateTime, ForeignKey, Text, Boolean
from sqlalchemy.orm import relationship
from app.database.base import Base

class User(Base):
    __tablename__ = 'users'

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(100), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    is_admin = Column(Boolean, default=False)
    phone_number = Column(String(50), nullable=True)
    ai_key_encrypted = Column(Text, nullable=True)  # see app/web/ai_keys.py

    documents = relationship("Document", back_populates="owner", cascade="all, delete-orphan")


class UserSession(Base):
    __tablename__ = 'user_sessions'

    token = Column(String(36), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=False)

    user = relationship("User")


class Document(Base):
    __tablename__ = 'documents'

    id = Column(String(36), primary_key=True)  # UUID
    title = Column(String(255), nullable=False)
    source_file = Column(String(512), nullable=False)
    author = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    structure_blueprint = Column(Text, nullable=True)  # JSON string representing global structure blueprint
    owner_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=True)
    is_collaborative = Column(Boolean, default=False)
    deadline = Column(DateTime, nullable=True)
    submission_status = Column(String(50), default="in_progress")
    submitted_at = Column(DateTime, nullable=True)
    admin_notes = Column(Text, nullable=True)
    compile_status = Column(String(50), default="idle")  # 'idle', 'queued', 'running', 'success', 'failed'
    compile_error = Column(Text, nullable=True)
    compile_updated_at = Column(DateTime, nullable=True)

    # Relationships
    owner = relationship("User", back_populates="documents")
    requirements_status = Column(String(20), nullable=True)  # None, 'draft' (admin only), 'approved' (authors see them)

    # Relationship to sections: if a document is deleted, cascade delete all its sections
    sections = relationship("Section", back_populates="document", cascade="all, delete-orphan")


class Section(Base):
    __tablename__ = 'sections'

    id = Column(String(36), primary_key=True)  # UUID or stable hierarchy ID
    document_id = Column(String(36), ForeignKey('documents.id', ondelete='CASCADE'), nullable=False)
    parent_id = Column(String(36), ForeignKey('sections.id', ondelete='SET NULL'), nullable=True)
    
    section_type = Column(String(50), nullable=False)  # 'book', 'chapter', 'topic', 'subtopic'
    level = Column(Integer, nullable=False)            # 0=Book, 1=Chapter, 2=Topic, 3=Subtopic
    position = Column(Integer, nullable=False)         # Ordering within parent
    title = Column(String(255), nullable=True)
    
    raw_markdown = Column(Text, nullable=True)
    formatted_markdown = Column(Text, nullable=True)
    validated_markdown = Column(Text, nullable=True)
    html_content = Column(Text, nullable=True)
    
    validation_status = Column(String(50), default="pending")  # 'pending', 'passed', 'failed'
    processing_status = Column(String(50), default="extracted") # 'extracted', 'split', 'formatted', 'validated', 'html_generated'
    
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    is_submitted = Column(Boolean, default=False)
    submitted_at = Column(DateTime, nullable=True)
    submitted_by = Column(String(100), nullable=True)
    requirements = Column(Text, nullable=True)  # JSON, see app/web/requirements.py

    # Relationships
    document = relationship("Document", back_populates="sections")
    checks = relationship("SectionCheck", back_populates="section", cascade="all, delete-orphan", passive_deletes=True)
    
    # Self-referential relationship for parent-child section nesting
    parent = relationship("Section", remote_side=[id], back_populates="children")
    children = relationship("Section", back_populates="parent", cascade="all, delete-orphan")


class SectionCheck(Base):
    """One AI check of a section. All are kept, as the start of each book's AI history."""
    __tablename__ = 'section_checks'

    id = Column(Integer, primary_key=True, autoincrement=True)
    section_id = Column(String(36), ForeignKey('sections.id', ondelete='CASCADE'), nullable=False, index=True)
    username = Column(String(100), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    fingerprint = Column(String(64), nullable=False)  # of the text and requirements that were checked
    result = Column(Text, nullable=False)  # JSON, see app/web/section_check.py

    section = relationship("Section", back_populates="checks")


class UserPermission(Base):
    __tablename__ = 'user_permissions'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    document_id = Column(String(36), ForeignKey('documents.id', ondelete='CASCADE'), nullable=False)
    section_id = Column(String(36), ForeignKey('sections.id', ondelete='CASCADE'), nullable=False)

    user = relationship("User")
    document = relationship("Document")
    section = relationship("Section")

class BookAccess(Base):
    __tablename__ = 'book_access'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    document_id = Column(String(36), ForeignKey('documents.id', ondelete='CASCADE'), nullable=False)

    user = relationship("User")
    document = relationship("Document")

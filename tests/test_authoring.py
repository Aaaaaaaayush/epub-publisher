import pytest
import io
import os
import time
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from fastapi.testclient import TestClient

from app.database.base import Base
from app.models.document import Document, Section, User, UserPermission, UserSession
from app.web.author_server import app, get_db, limiter
from app.web import job_runner
from app.docx.generator import DocxGenerator
from app.pdf.generator import PdfGenerator

# Setup temporary SQLite database for testing
TEST_DATABASE_URL = "sqlite:///test_authoring.db"
engine = create_engine(TEST_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()

app.dependency_overrides[get_db] = override_get_db
client = TestClient(app)

# Background jobs (recompile / template generation) run outside FastAPI's
# request scope, so they can't see app.dependency_overrides -- point them at
# the same test database explicitly.
job_runner.set_session_factory(lambda: TestingSessionLocal(), lambda db: db.close())

def wait_for_compile(doc_id, headers, timeout=10):
    """Poll compile-status until the background job for doc_id finishes."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/api/documents/{doc_id}/compile-status", headers=headers)
        assert resp.status_code == 200
        status = resp.json()["status"]
        if status == "success":
            return
        if status == "failed":
            raise AssertionError(f"Background job for {doc_id} failed: {resp.json().get('error')}")
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for background job on {doc_id}")

@pytest.fixture(autouse=True)
def setup_test_db():
    limiter.reset()  # each test starts with a fresh rate-limit window
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    existing_admin = db.query(User).filter_by(username="admin").first()
    if not existing_admin:
        import hashlib
        # Deliberately a raw legacy sha256 hash (not bcrypt) to exercise the
        # backward-compatible verify_password() fallback and upgrade path.
        admin_pwd_hash = hashlib.sha256(b"admin123").hexdigest()
        admin = User(username="admin", password_hash=admin_pwd_hash, is_admin=True)
        db.add(admin)
        db.commit()
    db.close()

    yield
    Base.metadata.drop_all(bind=engine)  # also clears user_sessions
    engine.dispose()
    if os.path.exists("test_authoring.db"):
        try:
            os.remove("test_authoring.db")
        except Exception:
            pass

@pytest.fixture
def auth_headers():
    # Register a test user
    reg_payload = {"username": "testuser", "password": "testpassword"}
    client.post("/api/auth/register", json=reg_payload)
    
    # Set the test user as admin in the DB so they can create templates in standard tests
    db = TestingSessionLocal()
    user = db.query(User).filter(User.username == "testuser").first()
    if user:
        user.is_admin = True
        db.add(user)
        db.commit()
    db.close()
    
    # Login and get token
    login_resp = client.post("/api/auth/login", json=reg_payload)
    token = login_resp.json()["token"]
    return {"Authorization": f"Bearer {token}"}

def test_user_authentication():
    # 1. Register
    reg_payload = {"username": "newauthor", "password": "securepassword"}
    reg_resp = client.post("/api/auth/register", json=reg_payload)
    assert reg_resp.status_code == 200
    assert reg_resp.json()["status"] == "success"

    # Names and phone numbers can't carry HTML into the admin pages
    for bad in ({"username": "<img src=x>"}, {"username": "a');alert('"}, {"phone_number": "<b>1"}):
        assert client.post("/api/auth/register", json={**reg_payload, "username": "other", **bad}).status_code == 400

    # 2. Register duplicate
    dup_resp = client.post("/api/auth/register", json=reg_payload)
    assert dup_resp.status_code == 400

    # 3. Login
    login_resp = client.post("/api/auth/login", json=reg_payload)
    assert login_resp.status_code == 200
    assert "token" in login_resp.json()
    assert login_resp.json()["username"] == "newauthor"

    # 4. Access without token should fail
    fail_resp = client.get("/api/documents")
    assert fail_resp.status_code == 401

def test_create_template_book(auth_headers):
    payload = {
        "title": "Introduction to Finance",
        "author": "Dr. Krati Sharma",
        "modules": 2,
        "chapters": 2,
        "subtopics": 3
    }
    response = client.post("/api/documents/create-template", json=payload, headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "queued"
    doc_id = data["document_id"]
    wait_for_compile(doc_id, auth_headers)

    # Verify DB state
    db = TestingSessionLocal()
    try:
        doc = db.query(Document).filter(Document.id == doc_id).first()
        assert doc is not None
        assert doc.title == "Introduction to Finance"
        
        # Verify document owner is testuser
        owner = db.query(User).filter(User.username == "testuser").first()
        assert doc.owner_id == owner.id
        
        # Sections verify: 11 frontmatter + 2 modules + (2 * 2 chapters) + (2 * 2 * 3 subtopics) + (2 * 2 * 4 exercises) + 2 backmatter
        # Total = 11 + 2 + 4 + 12 + 16 + 2 = 47 sections
        sections_count = db.query(Section).filter(Section.document_id == doc_id).count()
        assert sections_count == 47
    finally:
        db.close()

def test_create_book_from_syllabus(auth_headers):
    syllabus_text = """
    Module 1: Basic Economics
    Chapter 1: Supply and Demand
    - Introduction to supply and demand
    - Price elasticity
    
    Module 2: Advanced Finance
    Chapter 2: Corporate Valuation
    - Discounted Cash Flow
    - Relative Valuation
    """
    payload = {
        "title": "Economics and Finance",
        "author": "Dr. Smith",
        "syllabus_text": syllabus_text,
        "stream": "BCom",
        "year": "SY",
        "university": "Mumbai University",
        "basic_outline": True
    }
    response = client.post("/api/documents/create-template", json=payload, headers=auth_headers)
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "queued"
    doc_id = data["document_id"]
    wait_for_compile(doc_id, auth_headers)

    # Verify JSON files are created on disk in blueprints/{doc_id}
    blueprint_dir = f"blueprints/{doc_id}"
    assert os.path.exists(blueprint_dir)
    json_files = [f for f in os.listdir(blueprint_dir) if f.endswith(".json")]
    assert len(json_files) == 2  # one per chapter
    
    # Clean up the test blueprint files
    import shutil
    shutil.rmtree(blueprint_dir, ignore_errors=True)

def test_section_management(auth_headers):
    # 1. Create template book
    payload = {
        "title": "Business Communication",
        "author": "Aayush",
        "modules": 1,
        "chapters": 1,
        "subtopics": 1
    }
    response = client.post("/api/documents/create-template", json=payload, headers=auth_headers)
    doc_id = response.json()["document_id"]
    wait_for_compile(doc_id, auth_headers)

    db = TestingSessionLocal()
    try:
        # Find chapter 1
        ch_sec = db.query(Section).filter(Section.document_id == doc_id, Section.title.like("Chapter%")).first()
        assert ch_sec is not None
        
        # 2. Add child section under chapter 1
        add_payload = {
            "parent_id": ch_sec.id,
            "title": "1.2 Case Study of Microsoft",
            "level": 3,
            "section_type": "topic"
        }
        add_resp = client.post(f"/api/documents/{doc_id}/sections", json=add_payload, headers=auth_headers)
        assert add_resp.status_code == 200
        new_sec_id = add_resp.json()["section_id"]
        
        # Verify inserted node
        new_sec = db.query(Section).filter(Section.id == new_sec_id).first()
        assert new_sec is not None
        assert new_sec.parent_id == ch_sec.id
        assert new_sec.level == 3
        
        # 3. Rename section
        rename_resp = client.put(f"/api/sections/{new_sec_id}/rename", json={"title": "1.2 Case Study of Google"}, headers=auth_headers)
        assert rename_resp.status_code == 200
        db.refresh(new_sec)
        assert new_sec.title == "1.2 Case Study of Google"
        
        # 4. Delete section
        del_resp = client.delete(f"/api/sections/{new_sec_id}", headers=auth_headers)
        assert del_resp.status_code == 200
        assert db.query(Section).filter(Section.id == new_sec_id).first() is None
    finally:
        db.close()

def test_docx_and_pdf_compilation(auth_headers):
    payload = {
        "title": "Computational Mathematics",
        "author": "Math Dept",
        "modules": 1,
        "chapters": 1,
        "subtopics": 1
    }
    response = client.post("/api/documents/create-template", json=payload, headers=auth_headers)
    doc_id = response.json()["document_id"]
    wait_for_compile(doc_id, auth_headers)

    # Compile PDF and DOCX generators
    db = TestingSessionLocal()
    try:
        # Add answer tags to test answer key generation
        sec = db.query(Section).filter(Section.document_id == doc_id, Section.title.like("%Exercises")).first()
        assert sec is not None
        sec.raw_markdown += "\n\nQ1. Is math fun?\n<!-- ANSWER: Yes -->"
        sec.formatted_markdown = sec.raw_markdown
        sec.validated_markdown = sec.raw_markdown
        db.add(sec)
        db.commit()
    finally:
        db.close()

    # DocxGenerator/PdfGenerator read from Section.html_content, which is
    # only populated by an actual EPUB compile -- run one (async, like
    # everything else post-fix) before exercising the format generators.
    recompile_resp = client.post(f"/api/documents/{doc_id}/recompile", headers=auth_headers)
    assert recompile_resp.status_code == 200
    wait_for_compile(doc_id, auth_headers, timeout=20)

    db = TestingSessionLocal()
    try:
        # Test DocxGenerator. It embeds the whole book as a single HTML
        # "altChunk" part (Word converts this to native paragraphs only when
        # it opens the file), so python-docx's own `.paragraphs` stays empty
        # here -- verify the embedded content directly instead.
        docx_gen = DocxGenerator(db)
        doc = docx_gen.generate(doc_id)
        assert doc is not None
        altchunk_rels = [r for r in doc.part.rels.values() if r.reltype.endswith("aFChunk")]
        assert len(altchunk_rels) == 1
        embedded_html = altchunk_rels[0].target_part.blob.decode("utf-8")
        assert "Computational Mathematics" in embedded_html
        assert "Is math fun?" in embedded_html
        
        # Test PdfGenerator
        pdf_gen = PdfGenerator(db)
        stream = io.BytesIO()
        success = pdf_gen.generate(doc_id, stream)
        assert success is True
        assert stream.getvalue() != b""
    finally:
        db.close()

def test_delete_document(auth_headers):
    # 1. Create a template book
    payload = {
        "title": "Document to Delete",
        "author": "Test Author",
        "modules": 1,
        "chapters": 1,
        "subtopics": 1
    }
    response = client.post("/api/documents/create-template", json=payload, headers=auth_headers)
    assert response.status_code == 200
    doc_id = response.json()["document_id"]
    wait_for_compile(doc_id, auth_headers)

    # Verify it exists in DB
    db = TestingSessionLocal()
    try:
        doc = db.query(Document).filter(Document.id == doc_id).first()
        assert doc is not None
        sections_count = db.query(Section).filter(Section.document_id == doc_id).count()
        assert sections_count > 0
    finally:
        db.close()

    # 2. Call delete API
    del_resp = client.delete(f"/api/documents/{doc_id}", headers=auth_headers)
    assert del_resp.status_code == 200
    assert del_resp.json()["status"] == "success"
    
    # 3. Verify it is gone from DB
    db = TestingSessionLocal()
    try:
        doc = db.query(Document).filter(Document.id == doc_id).first()
        assert doc is None
        sections_count = db.query(Section).filter(Section.document_id == doc_id).count()
        assert sections_count == 0
    finally:
        db.close()

def make_image(fmt, size, photo=False, mode="RGB", **save):
    from PIL import Image
    im = Image.effect_noise(size, 60).convert(mode) if photo else Image.new(mode, size)
    out = io.BytesIO()
    im.save(out, fmt, **save)
    return out.getvalue()

def test_media_upload(auth_headers):
    # Test uploading an image
    image_data = make_image("PNG", (20, 20))
    response = client.post(
        "/api/media/upload",
        files={"file": ("test_image.png", image_data, "image/png")},
        headers=auth_headers
    )
    assert response.status_code == 200
    data = response.json()
    assert "url" in data
    assert "/uploads/" in data["url"]

    # Verify file was written to disk
    from app.config.settings import settings
    uploads_dir = settings.DATA_DIR / "uploads"
    filename = data["url"].split("/")[-1]
    uploaded_file_path = uploads_dir / filename
    assert uploaded_file_path.exists()
    assert uploaded_file_path.read_bytes() == image_data

    # Clean up
    uploaded_file_path.unlink()

def test_media_upload_requires_auth():
    response = client.post(
        "/api/media/upload",
        files={"file": ("test_image.png", b"fake-image-binary-data", "image/png")}
    )
    assert response.status_code == 401

def test_media_upload_rejects_non_image_type(auth_headers):
    response = client.post(
        "/api/media/upload",
        files={"file": ("payload.exe", b"MZ-fake-exe-bytes", "application/octet-stream")},
        headers=auth_headers
    )
    assert response.status_code == 400

def test_media_upload_rejects_oversized_file(auth_headers):
    from app.web import author_server
    original_cap = author_server.MAX_UPLOAD_BYTES
    author_server.MAX_UPLOAD_BYTES = 10  # shrink the cap so the test file trips it
    try:
        oversized_data = b"x" * 1000
        response = client.post(
            "/api/media/upload",
            files={"file": ("big.png", oversized_data, "image/png")},
            headers=auth_headers
        )
        assert response.status_code == 413
    finally:
        author_server.MAX_UPLOAD_BYTES = original_cap

def test_media_upload_rejects_fake_image(auth_headers):
    response = client.post("/api/media/upload", files={"file": ("a.png", b"not an image", "image/png")}, headers=auth_headers)
    assert response.status_code == 400

def test_shrink_image(monkeypatch):
    from PIL import Image
    from app.web import images

    def result(data):
        stored, ext = images.shrink_image(data)
        im = Image.open(io.BytesIO(stored))
        im.load()
        return stored, ext, im

    small = make_image("JPEG", (300, 200), photo=True, quality=70)
    assert images.shrink_image(small) == (small, ".jpg")

    stored, ext, im = result(make_image("JPEG", (4000, 3000), photo=True))
    assert ext == ".jpg" and abs(im.width / im.height - 4 / 3) < 0.01
    assert 2400000 < im.width * im.height <= 2565000
    # very wide infographics keep more width
    assert result(make_image("JPEG", (6000, 1500), photo=True))[2].size == (2400, 600)
    exif6 = Image.Exif()
    exif6[0x0112] = 6
    assert result(make_image("JPEG", (6000, 1500), exif=exif6))[2].size == (600, 2400)

    # phone photo stored sideways comes out upright
    exif = Image.Exif()
    exif[0x0112] = 6
    assert result(make_image("JPEG", (400, 200), exif=exif))[2].size == (200, 400)

    # photo saved as PNG becomes JPEG; transparent images and flat diagrams stay PNG
    assert result(make_image("PNG", (1800, 1200), photo=True))[1] == ".jpg"
    assert result(make_image("PNG", (1800, 1200), photo=True, mode="RGBA"))[1] == ".jpg"  # alpha unused
    _, ext, im = result(make_image("PNG", (4800, 1000), mode="RGBA"))
    assert (ext, im.mode, im.size) == (".png", "RGBA", (2400, 500))
    assert result(make_image("PNG", (3000, 2000)))[1] == ".png"

    # formats e-readers can't show are converted
    assert result(make_image("WEBP", (50, 50)))[1] == ".png"
    assert result(make_image("BMP", (50, 50)))[1] == ".png"
    assert result(make_image("JPEG", (50, 50), mode="CMYK"))[2].mode in ("RGB", "CMYK")

    frames = [Image.new("P", (9, 9), c) for c in (0, 200)]
    out = io.BytesIO()
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:])
    assert images.shrink_image(out.getvalue()) == (out.getvalue(), ".gif")

    monkeypatch.setattr(images, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(images.ImageTooLarge):
        images.shrink_image(small)

def test_book_image_limit(auth_headers, monkeypatch):
    from app.web import author_server
    payload = {"title": "Limit", "author": "A", "modules": 1, "chapters": 1, "subtopics": 1}
    doc_id = client.post("/api/documents/create-template", json=payload, headers=auth_headers).json()["document_id"]
    wait_for_compile(doc_id, auth_headers)
    sec_id = client.get(f"/api/documents/{doc_id}/sections", headers=auth_headers).json()[0]["id"]
    img = make_image("JPEG", (300, 300), photo=True)

    def upload():
        return client.post("/api/media/upload", files={"file": ("a.jpg", img, "image/jpeg")}, data={"document_id": doc_id}, headers=auth_headers)

    def save(text):
        assert client.put(f"/api/sections/{sec_id}", json={"validated_markdown": text}, headers=auth_headers).status_code == 200

    first = upload().json()
    files = [first["url"]]
    try:
        monkeypatch.setattr(author_server, "MAX_BOOK_IMAGE_BYTES", int(first["stored_bytes"] * 1.5))
        save(f"![]({first['url']})")
        full = upload()
        assert full.status_code == 413 and "image limit" in full.json()["detail"]
        save("image removed")  # frees the space again
        again = upload()
        assert again.status_code == 200
        files.append(again.json()["url"])

        monkeypatch.setattr(author_server, "MIN_FREE_DISK_BYTES", 10 ** 18)
        assert upload().status_code == 413
    finally:
        for url in files:
            (author_server.settings.DATA_DIR / url.lstrip("/")).unlink()

def test_collaborative_book_permissions():
    # 1. Register test users (author1, author2)
    client.post("/api/auth/register", json={"username": "author1", "password": "pwd"})
    client.post("/api/auth/register", json={"username": "author2", "password": "pwd"})
    
    # Login admin (admin is created automatically on startup)
    admin_login = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert admin_login.status_code == 200
    admin_headers = {"Authorization": f"Bearer {admin_login.json()['token']}"}
    
    # Get user records to know user IDs
    db = TestingSessionLocal()
    u1 = db.query(User).filter(User.username == "author1").first()
    u2 = db.query(User).filter(User.username == "author2").first()
    db.close()
    
    # 2. Admin creates a template book
    payload = {
        "title": "Collab Biology",
        "author": "Bio Dept",
        "modules": 2,
        "chapters": 1,
        "subtopics": 1
    }
    response = client.post("/api/documents/create-template", json=payload, headers=admin_headers)
    assert response.status_code == 200
    doc_id = response.json()["document_id"]
    wait_for_compile(doc_id, admin_headers)

    # 3. Toggle collaborative mode ON
    collab_resp = client.put(f"/api/documents/{doc_id}/toggle-collaborative", json={"is_collaborative": True}, headers=admin_headers)
    assert collab_resp.status_code == 200
    
    # 4. Assign Module 1 to author1, Module 2 to author2
    db = TestingSessionLocal()
    modules = db.query(Section).filter(
        Section.document_id == doc_id,
        Section.title.like("Module%")
    ).order_by(Section.position).all()
    assert len(modules) >= 2
    mod1_id = modules[0].id
    mod2_id = modules[1].id
    db.close()
    
    # Assign mod1 to u1
    resp1 = client.post("/api/admin/permissions", json={"document_id": doc_id, "section_id": mod1_id, "user_ids": [u1.id]}, headers=admin_headers)
    assert resp1.status_code == 200
    
    # Assign mod2 to u2
    resp2 = client.post("/api/admin/permissions", json={"document_id": doc_id, "section_id": mod2_id, "user_ids": [u2.id]}, headers=admin_headers)
    assert resp2.status_code == 200
    
    # Grant book access to author1 and author2, but NOT author3
    access_resp = client.post(f"/api/admin/books/{doc_id}/access", json={"user_ids": [u1.id, u2.id]}, headers=admin_headers)
    assert access_resp.status_code == 200
    
    # Register and log in as author3 (dummy user with no book access)
    client.post("/api/auth/register", json={"username": "author3", "password": "pwd"})
    a3_login = client.post("/api/auth/login", json={"username": "author3", "password": "pwd"})
    a3_headers = {"Authorization": f"Bearer {a3_login.json()['token']}"}
    
    # Verify author3 CANNOT read sections list of the document (should return 403)
    sec_list_a3 = client.get(f"/api/documents/{doc_id}/sections", headers=a3_headers)
    assert sec_list_a3.status_code == 403
    
    # 5. Log in as author1
    a1_login = client.post("/api/auth/login", json={"username": "author1", "password": "pwd"})
    a1_headers = {"Authorization": f"Bearer {a1_login.json()['token']}"}
    
    # Verify author1 can read sections list of the document
    sec_list_resp = client.get(f"/api/documents/{doc_id}/sections", headers=a1_headers)
    assert sec_list_resp.status_code == 200
    sections = sec_list_resp.json()
    
    # Verify edit capabilities:
    # Find Module 1, Module 2, and Copyright section
    mod1_node = next(s for s in sections if s["id"] == mod1_id)
    mod2_node = next(s for s in sections if s["id"] == mod2_id)
    copyright_node = next(s for s in sections if s["title"] == "Copyright")
    
    assert mod1_node["editable"] is True
    assert mod2_node["editable"] is False
    # Introductory pages (Copyright) are now editable by any author with access!
    assert copyright_node["editable"] is True
    assert copyright_node["readable"] is True
    
    # Try updating Module 1 (should succeed)
    up_m1 = client.put(f"/api/sections/{mod1_id}", json={"validated_markdown": "# Updated Module 1"}, headers=a1_headers)
    assert up_m1.status_code == 200
    
    # Try updating Module 2 (should fail 403, since it's currently assigned to author2)
    up_m2 = client.put(f"/api/sections/{mod2_id}", json={"validated_markdown": "# Hacked Module 2"}, headers=a1_headers)
    assert up_m2.status_code == 403
    
    # Try updating Copyright (should succeed now!)
    up_copy = client.put(f"/api/sections/{copyright_node['id']}", json={"validated_markdown": "# New Copyright"}, headers=a1_headers)
    assert up_copy.status_code == 200

    # 6. Admin assigns Module 2 to "All Authors" (-1)
    resp_all = client.post("/api/admin/permissions", json={"document_id": doc_id, "section_id": mod2_id, "user_ids": [-1]}, headers=admin_headers)
    assert resp_all.status_code == 200

    # Verify author1 can now edit Module 2!
    sec_list_resp2 = client.get(f"/api/documents/{doc_id}/sections", headers=a1_headers)
    sections2 = sec_list_resp2.json()
    mod2_node_updated = next(s for s in sections2 if s["id"] == mod2_id)
    assert mod2_node_updated["editable"] is True

    up_m2_all = client.put(f"/api/sections/{mod2_id}", json={"validated_markdown": "# Updated Module 2 by author1"}, headers=a1_headers)
    assert up_m2_all.status_code == 200

    # 7. Author1 adds a level-1 page (e.g. "About the Author 2")
    add_l1 = client.post(f"/api/documents/{doc_id}/sections", json={
        "parent_id": None,
        "title": "About the Author 2",
        "level": 1,
        "section_type": "book"
    }, headers=a1_headers)
    assert add_l1.status_code == 200

def test_create_template_with_uploaded_jsons(auth_headers):
    # Prepare dummy uploaded JSON blueprints payload
    uploaded_json = {
        "chapter_id": "M1C1",
        "title": "Introduction to HRM",
        "sections": [
            {
                "title": "Overview of Human Resources",
                "word_budget": 1200,
                "learning_outcomes": ["Outcomes 1"],
                "must_cover": ["Scope of HRM"],
                "keywords": ["HRM", "Scope"]
            },
            {
                "title": "Strategic Importance of HR",
                "word_budget": 800,
                "learning_outcomes": ["Outcomes 2"],
                "must_cover": ["Strategic Alignment"],
                "keywords": ["Strategy"]
            }
        ]
    }
    
    payload = {
        "title": "Manual Blueprint HRM Book",
        "author": "Test Author",
        "uploaded_jsons": [uploaded_json]
    }
    
    response = client.post("/api/documents/create-template", json=payload, headers=auth_headers)
    assert response.status_code == 200
    doc_id = response.json()["document_id"]
    wait_for_compile(doc_id, auth_headers)

    # Query all sections of this document to verify correct structure was created
    sections_resp = client.get(f"/api/documents/{doc_id}/sections", headers=auth_headers)
    assert sections_resp.status_code == 200
    sections = sections_resp.json()
    
    # Verify we have "Module 1", "Chapter 1: Introduction to HRM" and subtopic sections
    titles = [s["title"] for s in sections]
    assert "Module 1" in titles
    assert "Chapter 1: Introduction to HRM" in titles
    assert "1.1 Overview of Human Resources" in titles
    assert "1.2 Strategic Importance of HR" in titles
    
    # Verify exercise sections were also generated automatically
    assert "Chapter 1 MCQ" in titles
    assert "Chapter 1 True or False" in titles
    assert "Chapter 1 Fill in the Blanks" in titles
    assert "Chapter 1 Match the Following" in titles


def test_recompile_book_async(auth_headers):
    # Recompile should return immediately with "queued" (not block on the
    # actual EPUB build), and the build should complete shortly after in
    # the background, verifiable via compile-status and the output file.
    payload = {
        "title": "Recompile Target",
        "author": "Test Author",
        "modules": 1,
        "chapters": 1,
        "subtopics": 1
    }
    response = client.post("/api/documents/create-template", json=payload, headers=auth_headers)
    doc_id = response.json()["document_id"]
    wait_for_compile(doc_id, auth_headers)

    recompile_resp = client.post(f"/api/documents/{doc_id}/recompile", headers=auth_headers)
    assert recompile_resp.status_code == 200
    assert recompile_resp.json()["status"] == "queued"

    wait_for_compile(doc_id, auth_headers, timeout=20)

    from app.config.settings import settings
    epub_dir = settings.DATA_DIR / "epub"
    matches = list(epub_dir.glob(f"*{doc_id[:8]}*.epub"))
    assert len(matches) == 1
    assert matches[0].stat().st_size > 0
    matches[0].unlink()


def test_docx_pdf_exports_use_temp_files_and_single_slot(auth_headers, monkeypatch):
    from app.web import author_server
    payload = {"title": "Export Target", "author": "Test Author", "modules": 1, "chapters": 1, "subtopics": 1}
    doc_id = client.post("/api/documents/create-template", json=payload, headers=auth_headers).json()["document_id"]
    wait_for_compile(doc_id, auth_headers)

    for fmt, magic in (("docx", b"PK"), ("pdf", b"%PDF")):
        resp = client.get(f"/api/documents/{doc_id}/download/{fmt}", headers=auth_headers)
        assert resp.status_code == 200, resp.text
        assert resp.content.startswith(magic)
        assert f"book_{doc_id[:8]}.{fmt}" in resp.headers["content-disposition"]
    # temp files are removed once sent
    assert list(author_server._exports_dir.glob("*")) == []

    # While another export holds the only slot, downloads answer 503 instead of piling up in memory
    monkeypatch.setattr(author_server, "EXPORT_WAIT_SECONDS", 0.1)
    with job_runner.export_slot():
        busy = client.get(f"/api/documents/{doc_id}/download/docx", headers=auth_headers)
    assert busy.status_code == 503
    assert "Another book export is running" in busy.text
    assert client.get(f"/api/documents/{doc_id}/download/docx", headers=auth_headers).status_code == 200


def test_math_to_mathml_conversion():
    from app.epub.generator import MarkdownToHtmlConverter
    converter = MarkdownToHtmlConverter()
    
    # 1. Test display math
    md_display = "$$x = \\frac{-b \\pm \\sqrt{b^2-4ac}}{2a}$$"
    html_display = converter.convert(md_display, convert_math=True)
    assert '<math display="inline" xmlns="http://www.w3.org/1998/Math/MathML" displaystyle="true">' in html_display
    assert '<mfrac>' in html_display or '<math' in html_display
    
    # 2. Test inline math
    md_inline = "This is $E=mc^2$ formula."
    html_inline = converter.convert(md_inline, convert_math=True)
    assert '<math' in html_inline
    assert 'E' in html_inline
    
    # 3. Test convert_math=False preserves raw math
    html_pres = converter.convert(md_display, convert_math=False)
    assert '$$x =' in html_pres
    assert '<math' not in html_pres


def test_query_token_authentication():
    # Setup test DB user session
    client.post("/api/auth/register", json={"username": "downloaduser", "password": "pwd"})
    login_resp = client.post("/api/auth/login", json={"username": "downloaduser", "password": "pwd"})
    token = login_resp.json()["token"]
    
    # 1. Accessing documents list with Query Parameter token instead of Header
    response = client.get(f"/api/documents?token={token}")
    assert response.status_code == 200


def test_legacy_password_hash_upgrades_to_bcrypt_on_login():
    # The autouse fixture seeds "admin" with a raw sha256 hash to simulate a
    # pre-migration account -- login should still succeed via the legacy
    # fallback in verify_password(), and the stored hash should upgrade.
    db = TestingSessionLocal()
    admin_before = db.query(User).filter(User.username == "admin").first()
    assert not admin_before.password_hash.startswith("$2b$")
    db.close()

    login_resp = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login_resp.status_code == 200

    db = TestingSessionLocal()
    admin_after = db.query(User).filter(User.username == "admin").first()
    assert admin_after.password_hash.startswith("$2b$")
    db.close()

    # And the now-bcrypt hash still logs in correctly on a second attempt.
    login_resp2 = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert login_resp2.status_code == 200


def test_logout_invalidates_session():
    client.post("/api/auth/register", json={"username": "logoutuser", "password": "pwd"})
    login_resp = client.post("/api/auth/login", json={"username": "logoutuser", "password": "pwd"})
    headers = {"Authorization": f"Bearer {login_resp.json()['token']}"}

    # Token works before logout
    assert client.get("/api/documents", headers=headers).status_code == 200

    logout_resp = client.post("/api/auth/logout", headers=headers)
    assert logout_resp.status_code == 200

    # Same token is rejected after logout
    assert client.get("/api/documents", headers=headers).status_code == 401


def test_expired_session_is_rejected():
    from datetime import datetime, timedelta
    client.post("/api/auth/register", json={"username": "expireduser", "password": "pwd"})
    login_resp = client.post("/api/auth/login", json={"username": "expireduser", "password": "pwd"})
    token = login_resp.json()["token"]

    # Force the session's expiry into the past, simulating an old token.
    db = TestingSessionLocal()
    session_row = db.query(UserSession).filter(UserSession.token == token).first()
    session_row.expires_at = datetime.utcnow() - timedelta(days=1)
    db.add(session_row)
    db.commit()
    db.close()

    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/documents", headers=headers).status_code == 401


def test_login_is_rate_limited():
    bad_payload = {"username": "admin", "password": "wrong-password"}
    responses = [client.post("/api/auth/login", json=bad_payload) for _ in range(6)]
    statuses = [r.status_code for r in responses]
    # First 5 attempts are evaluated normally (400 for bad creds); the 6th
    # within the same window should be throttled.
    assert statuses[:5] == [400] * 5
    assert statuses[5] == 429


def test_inline_images_are_moved_to_uploads_on_save(auth_headers):
    import base64
    from app.config.settings import settings
    payload = {"title": "Inline Images", "author": "A", "modules": 1, "chapters": 1, "subtopics": 1}
    doc_id = client.post("/api/documents/create-template", json=payload, headers=auth_headers).json()["document_id"]
    wait_for_compile(doc_id, auth_headers)
    sec_id = client.get(f"/api/documents/{doc_id}/sections", headers=auth_headers).json()[0]["id"]

    img = b"\x89PNG\r\n\x1a\n" + os.urandom(64)
    uri = "data:image/png;base64," + base64.b64encode(img).decode()
    broken = "data:image/png;base64,abc"
    text = f'Hi ![a]({uri}) <img src="{uri}"> ![b]({broken})'
    assert client.put(f"/api/sections/{sec_id}", json={"validated_markdown": text}, headers=auth_headers).status_code == 200

    saved = client.get(f"/api/sections/{sec_id}", headers=auth_headers).json()["validated_markdown"]
    name = saved.split("uploads/")[1].split(")")[0]
    path = settings.DATA_DIR / "uploads" / name
    try:
        assert saved == f'Hi ![a](uploads/{name}) <img src="uploads/{name}"> ![b]({broken})'
        assert path.read_bytes() == img
    finally:
        path.unlink()


def test_get_db_gives_each_request_its_own_session():
    # Same thread, two requests in flight: they must never share a session.
    first, second = get_db(), get_db()
    a, b = next(first), next(second)
    try:
        assert a is not b
    finally:
        first.close()
        second.close()


# --- Syllabus and requirements ---

from app.web import ai_keys
from app.web import requirements as reqs
from app.web import ai_client, section_check
from app.web import syllabus as syllabus_module

class FakeAI:
    """Stands in for the AI service: each entry is (status, text, finish_reason)."""
    def __init__(self, monkeypatch, replies):
        self.replies, self.prompts, self.headers = list(replies), [], None
        monkeypatch.setattr(ai_client.requests, "post", self.post)
        monkeypatch.setattr(ai_client.time, "sleep", lambda s: None)

    def post(self, url, json=None, headers=None, timeout=None, allow_redirects=True):
        self.headers = headers
        self.prompts.append(json["messages"][0]["content"])
        status, text, finish = self.replies.pop(0)
        class Response:
            status_code = status
            headers = {}
            def json(self):
                if status != 200:
                    return {"error": {"message": text}}
                return {"choices": [{"message": {"content": text}, "finish_reason": finish}]}
        return Response()

def ai_chapter(chapter_id, title, **section):
    import json
    data = {"chapter_id": chapter_id, "title": title, "sections": [
        {"id": chapter_id + "S1", "title": "First", "word_budget": "900 words", "must_cover": ["Meaning"], "keywords": "supply"},
        {"id": chapter_id + "S2", "title": "Second", "word_budget": 700, "must_cover": ["Types"],
         "must_not_cover": ["Meaning (covered in Section " + chapter_id + "S1)"], "prerequisites": [chapter_id + "S1"],
         "diagram": True, "table": {"required": True, "type": "comparison", "title": "Types"}, "examples": 2, **section}]}
    return f"=== CHAPTER: {chapter_id} — {title} ===\n{json.dumps(data)}\n"

@pytest.fixture(autouse=True)
def ai_key_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_keys, "SECRET_FILE", tmp_path / "secret")

TEST_KEY = "gsk_" + "t" * 40

def save_test_key(headers, monkeypatch, status=200, key=TEST_KEY):
    class Response:
        status_code = status
    monkeypatch.setattr(ai_keys.requests, "get", lambda url, **kw: Response())
    return client.put("/api/me/ai-key", json={"key": key}, headers=headers)

def create_syllabus_book(headers, **extra):
    import shutil
    payload = {"title": "Economics", "author": "A", "syllabus_text": "Module 1: Supply\n- Meaning\n- Types", **extra}
    doc_id = client.post("/api/documents/create-template", json=payload, headers=headers).json()["document_id"]
    deadline = time.time() + 10
    while time.time() < deadline:
        status = client.get(f"/api/documents/{doc_id}/compile-status", headers=headers).json()
        if status["status"] in ("success", "failed"):
            shutil.rmtree(f"blueprints/{doc_id}", ignore_errors=True)
            return doc_id, status
        time.sleep(0.05)
    raise AssertionError("timed out")

def test_requirements_are_stored_beside_the_text_and_need_approval(auth_headers, monkeypatch):
    FakeAI(monkeypatch, [(200, ai_chapter("M1C1", "Supply") + "=== DONE ===", "stop")])
    save_test_key(auth_headers, monkeypatch)
    doc_id, status = create_syllabus_book(auth_headers)
    assert status["status"] == "success" and status["error"] is None

    review = client.get(f"/api/documents/{doc_id}/requirements", headers=auth_headers).json()
    assert review["status"] == "draft"
    assert [s["title"] for s in review["sections"]] == ["1.1 First", "1.2 Second"]  # no exercise pages
    second = review["sections"][1]
    req = second["requirements"]
    assert review["sections"][0]["requirements"]["word_budget"] == 900
    assert req["diagram"]["required"] and req["table"]["title"] == "Types" and req["examples"]["required"] == 2
    assert req["prerequisites"] == ["1.1 First"] and req["must_not_cover"] == ["Meaning (covered in 1.1 First)"]

    # An author with access sees the text, but the requirements only once approved
    client.post("/api/auth/register", json={"username": "writer", "password": "writerpass"})
    token = client.post("/api/auth/login", json={"username": "writer", "password": "writerpass"}).json()["token"]
    writer = {"Authorization": f"Bearer {token}"}
    db = TestingSessionLocal()
    doc = db.query(Document).filter(Document.id == doc_id).first()
    doc.owner_id = db.query(User).filter(User.username == "writer").first().id
    db.commit()
    db.close()
    url = f"/api/sections/{second['id']}"
    section = client.get(url, headers=writer).json()
    assert section["validated_markdown"] == f"### 1.2 Second\n\n{reqs.PLACEHOLDER}"
    assert section["requirements"] is None
    assert client.get(f"/api/documents/{doc_id}/requirements", headers=writer).status_code == 403
    change = {"sections": {second["id"]: {**req, "word_budget": 1200}}, "status": "approved"}
    assert client.put(f"/api/documents/{doc_id}/requirements", json=change, headers=writer).status_code == 403
    assert client.put(f"/api/documents/{doc_id}/requirements", json=change, headers=auth_headers).status_code == 200
    assert client.get(url, headers=writer).json()["requirements"]["word_budget"] == 1200

    # Writing over the section keeps them
    assert client.put(url, json={"validated_markdown": "My own text"}, headers=writer).status_code == 200
    assert client.get(url, headers=writer).json()["requirements"]["word_budget"] == 1200

def test_ai_failure_is_reported_not_hidden(auth_headers, monkeypatch):
    FakeAI(monkeypatch, [(401, "Invalid API Key", None)])
    save_test_key(auth_headers, monkeypatch)
    doc_id, status = create_syllabus_book(auth_headers)
    assert status["status"] == "failed" and "key was rejected" in status["error"]
    # The admin can go on without AI: real headings, no invented requirements
    doc_id, status = create_syllabus_book(auth_headers, basic_outline=True)
    assert status["status"] == "success"
    review = client.get(f"/api/documents/{doc_id}/requirements", headers=auth_headers).json()
    assert review["status"] is None
    assert [s["title"] for s in review["sections"]] == ["1.1 Meaning", "1.2 Types"]
    assert all(reqs.is_empty(s["requirements"]) for s in review["sections"])

def test_long_syllabus_continues_until_done(monkeypatch):
    ask = lambda: syllabus_module.generate_chapters("Some syllabus", "T", "BCom", "SY", "MU", "gsk_test")
    # The full instructions file isn't part of the repository
    monkeypatch.setattr("blueprints.generate_blueprints._load_blueprint_prompt", lambda: "Full instructions. " * 2000)
    # Too large with the full instructions, then continued after being cut off
    ai = FakeAI(monkeypatch, [(413, "Request too large", None), (200, ai_chapter("M1C1", "One") + '=== CHAPTER: M1C2 — Two ===\n{"cha', "length"),
                              (429, "Rate limit", None), (200, ai_chapter("M1C2", "Two") + "=== DONE ===", "stop")])
    chapters, warning = ask()
    assert [c[0] for c in chapters] == ["M1C1", "M1C2"] and warning is None
    assert len(ai.prompts[1]) < len(ai.prompts[0]) / 5 and "M1C1 (One)" in ai.prompts[3]
    # Stopping half-way keeps what there is and says so
    FakeAI(monkeypatch, [(200, ai_chapter("M1C1", "One"), "length"), (500, "down", None)])
    chapters, warning = ask()
    assert len(chapters) == 1 and "may be missing" in warning

def test_syllabus_upload(auth_headers):
    import docx
    from pypdf import PdfWriter
    def upload(name, data):
        return client.post("/api/syllabus/extract", files={"file": (name, data)}, headers=auth_headers)
    doc = docx.Document()
    doc.add_paragraph("Module 1: Supply")
    doc.add_paragraph("Meaning", style="List Bullet")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Unit 2", "Demand"
    out = io.BytesIO()
    doc.save(out)
    assert upload("s.docx", out.getvalue()).json()["text"] == "Module 1: Supply\n- Meaning\nUnit 2 | Demand"
    scan = PdfWriter()
    scan.add_blank_page(200, 200)
    out = io.BytesIO()
    scan.write(out)
    response = upload("s.pdf", out.getvalue())
    assert response.status_code == 400 and "scan" in response.json()["detail"]
    assert upload("s.pdf", b"not a pdf").status_code == 400
    assert upload("s.doc", b"x").status_code == 400
    assert client.post("/api/syllabus/extract", files={"file": ("s.txt", b"x")}).status_code == 401

def test_old_section_text_is_split():
    old = ("### 1.1 Users\n\n**Section Metadata:**\n\n*   Difficulty: Basic\n*   Word Budget: 900 words (~3.2 pages)\n*   Prerequisites: None\n\n"
           "**Learning Outcomes:**\n- Define users\n\n**Keywords:** Users, Audit\n\n**Content Guidance:** Open with a story.\n\n"
           "**Required Diagram (hierarchy):** User groups\n\n**Must Cover Checklist:**\n- [ ] Internal users\n*   \\[ \\]  External users\n\n"
           "**Do Not Cover (Prevents Content Bleed):**\nNone\n\n")
    req, rest = reqs.split_legacy_text(old + "My **own** words.\n\n- my list")
    assert rest == "### 1.1 Users\n\nMy **own** words.\n\n- my list"
    assert req["word_budget"] == 900 and req["must_cover"] == ["Internal users", "External users"]
    assert req["diagram"] == {"required": True, "type": "hierarchy", "title": "User groups"} and req["must_not_cover"] == []
    assert reqs.split_legacy_text("### 1.1\n\n**Keywords:** only the author's") is None

def test_ai_key_is_private_and_encrypted(auth_headers, monkeypatch):
    assert client.get("/api/me/ai-key").status_code == 401
    assert save_test_key(auth_headers, monkeypatch, status=401).status_code == 400  # rejected by Groq
    assert save_test_key(auth_headers, monkeypatch, key="http://evil.example").status_code == 400
    assert client.get("/api/me/ai-key", headers=auth_headers).json() == {"saved": False}

    # A server-wide key is never used for someone without their own
    monkeypatch.setenv("LLM_API_KEY", "gsk_shared")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_shared")
    _, status = create_syllabus_book(auth_headers)
    assert status["status"] == "failed" and "haven't added an AI key" in status["error"]

    assert TEST_KEY not in save_test_key(auth_headers, monkeypatch).text
    db = TestingSessionLocal()
    user = db.query(User).filter(User.username == "testuser").first()
    assert TEST_KEY not in user.ai_key_encrypted and ai_keys.decrypt(user.ai_key_encrypted) == TEST_KEY
    user_id = user.id
    db.close()
    assert client.get("/api/me/ai-key", headers=auth_headers).json() == {"saved": True}
    assert "ai_key" not in client.get("/api/admin/users", headers=auth_headers).text
    ai = FakeAI(monkeypatch, [(200, ai_chapter("M1C1", "Supply") + "=== DONE ===", "stop")])
    create_syllabus_book(auth_headers)
    assert ai.headers["Authorization"] == f"Bearer {TEST_KEY}"
    assert TEST_KEY not in ai_keys.redact(f"Incorrect API key provided: {TEST_KEY}")

    # Another admin resetting the password can't inherit the key
    other = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).json()["token"]
    other = {"Authorization": f"Bearer {other}"}
    assert client.get("/api/me/ai-key", headers=other).json() == {"saved": False}
    client.put(f"/api/admin/users/{user_id}/reset-password", json={"new_password": "changed123"}, headers=other)
    assert client.get("/api/me/ai-key", headers=auth_headers).json() == {"saved": False}

def test_section_check(auth_headers, monkeypatch):
    import json
    FakeAI(monkeypatch, [(200, ai_chapter("M1C1", "Supply", must_cover=["Types", "Causes", "Effects"], keywords=["price", "Markets", "tax"]) + "=== DONE ===", "stop")])
    save_test_key(auth_headers, monkeypatch)
    doc_id, _ = create_syllabus_book(auth_headers)
    section = client.get(f"/api/documents/{doc_id}/requirements", headers=auth_headers).json()["sections"][1]
    url = f"/api/sections/{section['id']}"
    check = lambda: client.post(url + "/check", headers=auth_headers)
    assert check().status_code == 400 and "enough text" in check().json()["detail"]  # nothing written: no AI call

    words = "There are **two types** of supply in a market. Price is the main cause of any change. " + "More words here. " * 10
    client.put(url, json={"validated_markdown": "### 1.2 Second\n\n" + words}, headers=auth_headers)
    answer = {"topics": [{"n": 1, "status": "covered", "quote": "There are two types of supply"},
                         {"n": 2, "status": "covered", "quote": "An invented sentence that the author never wrote"},
                         {"n": 3, "status": "perhaps", "quote": "Price is the main cause"}],
              "outcomes": [], "leave_out": [{"n": 1, "status": "explained", "quote": "not in the text either"}], "examples": 1, "suggestions": ["Add a chart.", 5]}
    ai = FakeAI(monkeypatch, [(200, json.dumps({"topics": answer["topics"][:1]}), "stop"), (200, "Sure! " + json.dumps(answer), "stop")])
    result = check().json()
    assert "two types" in ai.prompts[0] and "**" not in section_check._find_quote("two types of supply", words, list(section_check._WORD_RE.finditer(words)), [w.lower() for w in section_check._WORD_RE.findall(words)])
    assert [t["status"] for t in result["topics"]] == ["covered", "unclear", "unclear"]  # a tick needs a real quote
    assert result["leave_out"] == [] and result["keywords_missing"] == ["tax"] and result["suggestions"] == ["Add a chart."]
    assert client.get(url, headers=auth_headers).json()["check"]["outdated"] is False

    book = client.get(f"/api/documents/{doc_id}/checks", headers=auth_headers).json()["sections"]
    assert book[0]["check"] is None and book[1]["check"]["checked_by"] == "testuser" and book[1]["words"] == 47
    client.put(url, json={"validated_markdown": words + "Changed."}, headers=auth_headers)
    assert client.get(url, headers=auth_headers).json()["check"]["outdated"] is True

    # Someone without access can't run or see it, and a missing key is told apart
    client.post("/api/auth/register", json={"username": "outsider", "password": "outsider1"})
    token = client.post("/api/auth/login", json={"username": "outsider", "password": "outsider1"}).json()["token"]
    outsider = {"Authorization": f"Bearer {token}"}
    assert client.post(url + "/check", headers=outsider).status_code == 403
    assert client.get(f"/api/documents/{doc_id}/checks", headers=outsider).status_code == 403
    client.delete("/api/me/ai-key", headers=auth_headers)
    assert check().status_code == 428
    assert client.delete(f"/api/documents/{doc_id}", headers=auth_headers).status_code == 200


def test_exports_cannot_read_server_files(tmp_path, monkeypatch):
    from app.utils import safe_media
    monkeypatch.setattr(safe_media.settings, "DATA_DIR", tmp_path)
    (tmp_path / "uploads").mkdir()
    (tmp_path / "uploads" / "a b.png").write_bytes(b"picture")
    (tmp_path / "secret.db").write_bytes(b"secret")

    assert safe_media.upload_path("/uploads/a%20b.png?v=1").read_bytes() == b"picture"
    for bad in ("uploads/../secret.db", "uploads/..%2Fsecret.db", "uploads/..%5Csecret.db", "uploads/..", "uploads/", "uploads/C:secret.db"):
        assert safe_media.upload_path(bad) is None, bad

    assert safe_media.pdf_url_fetcher(safe_media.PDF_BASE_URL + "uploads/a%20b.png")["string"] == b"picture"
    for bad in ((tmp_path / "secret.db").as_uri(), safe_media.PDF_BASE_URL + "uploads/..%2Fsecret.db", "http://127.0.0.1:8080/",
                "http://169.254.169.254/opc/v1/instance/", "http://localhost/x.png", "http://[::1]/x.png", "ftp://example.com/x.png"):
        with pytest.raises(Exception):
            safe_media.pdf_url_fetcher(bad)

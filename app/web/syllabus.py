"""Turns a syllabus into a book outline with suggested requirements.

read_syllabus_file() gets the text out of an upload, generate_chapters() asks
the AI, and basic_outline() is the no-AI version the admin can choose instead.
Chapters are (chapter_id, title, data) tuples, e.g. ("M1C1", "Supply", {...}).
"""
import io
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.utils.logger import logger
from app.web.ai_client import AIError, ModelFailed, TooLarge, ask, models_for, require_key
from app.web.ai_keys import OPENROUTER_URL, base_url

Chapter = Tuple[str, str, Dict[str, Any]]

MAX_SYLLABUS_BYTES = 10 * 1024 * 1024
MAX_SYLLABUS_PAGES = 100
MAX_SYLLABUS_CHARS = 60000
MAX_ROUNDS = 12
TIME_LIMIT_SECONDS = 12 * 60  # the browser stops waiting after 20 minutes


class SyllabusError(Exception):
    """The file can't be used; the message is shown to the admin."""


# --- Reading an uploaded file ------------------------------------------------

def _read_pdf(data: bytes) -> Tuple[str, Optional[str]]:
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise SyllabusError("This PDF is password-protected. Remove the password, or paste the text instead.")
        count = len(reader.pages)
        if count > MAX_SYLLABUS_PAGES:
            raise SyllabusError(
                f"This PDF has {count} pages. Upload only the pages for this subject "
                f"(up to {MAX_SYLLABUS_PAGES}), or paste the text."
            )
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
    except SyllabusError:
        raise
    except Exception as e:
        logger.warning(f"Syllabus PDF could not be read: {e}")
        raise SyllabusError("This PDF couldn't be read. Paste the text, or upload a Word file instead.")
    blank = [str(i) for i, p in enumerate(pages, 1) if len(re.sub(r"\s", "", p)) < 20]
    if len(blank) == len(pages):
        raise SyllabusError(
            "This PDF looks like a scan (a picture of the pages), so its text can't be read. "
            "Paste the text, or upload a Word file instead."
        )
    warning = None
    if blank:
        shown = ", ".join(blank[:10]) + ("..." if len(blank) > 10 else "")
        warning = f"No text was found on page {shown}. If that's a scan, add its text yourself."
    return "\n\n".join(p for p in pages if p), warning


def _read_docx(data: bytes) -> str:
    import docx
    from docx.table import Table
    try:
        lines = []
        for block in docx.Document(io.BytesIO(data)).iter_inner_content():
            if isinstance(block, Table):
                for row in block.rows:
                    cells: List[str] = []
                    for cell in row.cells:
                        value = cell.text.strip()
                        if value and (not cells or cells[-1] != value):  # merged cells repeat
                            cells.append(value)
                    lines.append(" | ".join(cells))
            else:
                is_item = block.text.strip() and "list" in (block.style.name or "").lower()
                lines.append(("- " if is_item else "") + block.text.strip())
        return "\n".join(lines)
    except Exception as e:
        logger.warning(f"Syllabus Word file could not be read: {e}")
        raise SyllabusError("This Word file couldn't be read. Save it again as .docx, or paste the text.")


def read_syllabus_file(filename: str, data: bytes) -> Tuple[str, Optional[str]]:
    """Returns (text, warning or None)."""
    ext = Path(filename or "").suffix.lower()
    warning = None
    if ext == ".pdf":
        text, warning = _read_pdf(data)
    elif ext == ".docx":
        text = _read_docx(data)
    elif ext == ".txt":
        text = data.decode("utf-8-sig", errors="replace")
    elif ext == ".doc":
        raise SyllabusError("This is an old Word format. In Word, choose Save As and pick .docx, then upload that.")
    else:
        raise SyllabusError("Upload a PDF, Word (.docx) or text file.")
    text = re.sub(r"\n{3,}", "\n\n", text.replace("\x00", "").replace("\r\n", "\n")).strip()
    if not text:
        raise SyllabusError("No text was found in this file. Paste the syllabus text instead.")
    return text, warning


# --- Asking the AI -----------------------------------------------------------

def generate_chapters(syllabus_text: str, title: str, stream: str, year: str, university: str,
                      key: Optional[str]) -> Tuple[List[Chapter], Optional[str]]:
    """Returns (chapters, warning or None). Raises AIError if nothing usable came back.

    key is the user's own AI key; there is deliberately no shared one to fall back on."""
    from blueprints.generate_blueprints import build_prompt, extract_chapters

    key = require_key(key)
    if len(syllabus_text) > MAX_SYLLABUS_CHARS:
        raise AIError("This syllabus is too long for the AI. Keep only the part for this subject.")

    models = models_for(key)
    full_tokens = 16384 if base_url(key) == OPENROUTER_URL else 8192

    deadline = time.time() + TIME_LIMIT_SECONDS
    chapters: List[Chapter] = []

    def ask_round(model: str, compact: bool) -> Tuple[int, bool, bool]:
        """Returns (new chapters, finished, was_cut_off)."""
        # Each round names what is done instead of resending it, so requests
        # stay small enough for free-tier limits.
        prompt = build_prompt(syllabus_text, title, title, stream, year, university,
                              already_done=[f"{c[0]} ({c[1]})" for c in chapters], compact=compact)
        prompt += (
            "\n\nCover the whole syllabus. After the last chapter of the syllabus, output the line "
            "=== DONE === on its own. If every chapter has already been generated, output only === DONE ===."
        )
        answer, cut_off = ask(key, model, prompt, 5000 if compact else full_tokens, deadline)
        seen = {c[0] for c in chapters}
        added = 0
        for chapter_id, chapter_title, data in extract_chapters(answer):
            sections = data.get("sections") if isinstance(data, dict) else None
            if chapter_id in seen or not isinstance(sections, list) or not any(isinstance(s, dict) for s in sections):
                continue
            seen.add(chapter_id)
            chapters.append((chapter_id, chapter_title, data))
            added += 1
        return added, bool(re.search(r"===\s*DONE\s*===", answer, re.IGNORECASE)), cut_off

    problem = "The AI's answer couldn't be used."
    model, compact, finished, cut_off = "", False, False, False
    for model in models:
        for compact in (False, True):
            if time.time() > deadline:
                raise AIError("The AI took too long.")
            try:
                added, finished, cut_off = ask_round(model, compact)
            except TooLarge:
                problem = "This syllabus is too long for the AI's limits."
                continue
            except ModelFailed as e:
                problem = str(e)
                break
            if added:
                break
        if chapters:
            break
    if not chapters:
        raise AIError(problem)

    stopped = None
    for _ in range(MAX_ROUNDS - 1):
        if finished and not cut_off:
            break
        if time.time() > deadline:
            stopped = "it took too long"
            break
        try:
            added, finished, cut_off = ask_round(model, compact)
        except TooLarge:
            stopped = "it hit a size limit"
            break
        except (ModelFailed, AIError) as e:
            stopped = str(e).rstrip(".")
            break
        if not added:
            # Nothing left to add, unless the answer was cut short
            stopped = "its answer was cut off" if cut_off else None
            break
    else:
        if not finished or cut_off:
            stopped = "the syllabus needed too many steps"
    logger.info(f"AI outline: {len(chapters)} chapters from {model}, compact={compact}, stopped early: {stopped}")
    if not stopped:
        return chapters, None
    return chapters, (
        f"The AI stopped before finishing ({stopped}), so some chapters may be missing. "
        "Compare the outline with your syllabus."
    )


# --- Without AI --------------------------------------------------------------

def basic_outline(syllabus_text: str) -> List[Chapter]:
    """Uses the syllabus's own Module/Chapter headings and bullets. Suggests no requirements."""
    chapters: List[Chapter] = []
    module = 0
    module_title = ""
    per_module: Dict[int, int] = {}

    def add_chapter(title: str) -> None:
        per_module[module] = per_module.get(module, 0) + 1
        chapter_id = f"M{module}C{per_module[module]}"
        chapters.append((chapter_id, title, {"chapter_id": chapter_id, "title": title, "sections": []}))

    def close_module() -> None:
        # A module with nothing listed under it is still part of the syllabus
        if module and not per_module.get(module):
            add_chapter(module_title or "[Chapter Title]")

    for line in (raw.strip() for raw in syllabus_text.split("\n")):
        heading = re.match(r"^(?:Module|Unit|Part)\s*(?:\d+|[IVXLCDM]+)\b[:\-.\s]*(.*)", line, re.IGNORECASE)
        if heading:
            close_module()
            module += 1
            module_title = heading.group(1).strip()
            continue
        heading = re.match(r"^(?:Chapter|Topic|Section)\s*\d+[:\-.\s]*(.*)", line, re.IGNORECASE)
        if heading:
            module = module or 1
            add_chapter(heading.group(1).strip() or "[Chapter Title]")
            continue
        item = re.match(r"^(?:[-*•]|\d+(?:\.\d+)*[.)]?\s)\s*(.+)", line)
        if item and module:
            close_module()
            chapters[-1][2]["sections"].append({"title": item.group(1).strip()[:200]})
    close_module()
    return chapters

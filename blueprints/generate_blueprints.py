#!/usr/bin/env python3
"""
generate_blueprints.py
────────────────────────────────────────────────────────────────────────────
Generate V2 blueprint JSON files from any university syllabus.

Calls Llama 3.3 70B via Groq API, sends the master blueprint prompt +
your syllabus, parses the JSON chapters from the response, validates each
one, and saves them as individual files ready for the V2 pipeline.

SUPPORTS:
  - Any subject, stream, year, university
  - Any number of modules and chapters
  - Multi-turn conversation for large syllabuses that need multiple responses
  - Automatic JSON extraction and validation
  - Resume: skips chapters already saved

USAGE:
  python generate_blueprints.py \
      --syllabus "path/to/syllabus.txt" \
      --book-name "Marketing Management" \
      --subject "Marketing Management" \
      --stream "BCom" \
      --year "SY" \
      --university "Mumbai University" \
      --output-dir "blueprints/"

  # Or with inline syllabus text:
  python generate_blueprints.py \
      --syllabus-text "Module 1: Introduction to Marketing..." \
      --book-name "Marketing Management" \
      --stream "BCom" --year "SY"

  # Dry run — just show the prompt, don't call the API:
  python generate_blueprints.py --syllabus syllabus.txt --book-name "X" --dry-run

REQUIREMENTS:
  pip install groq --break-system-packages

API KEY:
  Set environment variable: GROQ_API_KEY=your_key_here
  Or pass via --api-key argument

OUTPUT:
  One JSON file per chapter, saved as:
  {output_dir}/{BookName}_M{module}Chapter{N}_v2.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# ─────────────────────────────────────────────────────────────────────────────
# Master blueprint prompt (inline — no external file dependency)
# ─────────────────────────────────────────────────────────────────────────────

def _load_blueprint_prompt() -> str:
    """Load the master prompt from BLUEPRINT_GENERATION_PROMPT.md if available,
    otherwise use the embedded version."""
    # Try to load from file first (allows updates without changing this script)
    script_dir = Path(__file__).parent
    prompt_file = script_dir / "BLUEPRINT_GENERATION_PROMPT.md"
    if prompt_file.exists():
        content = prompt_file.read_text(encoding="utf-8")
        # Strip the header comment lines (lines starting with #)
        lines = content.split("\n")
        start = next((i for i, l in enumerate(lines) if not l.startswith("#")), 0)
        return "\n".join(lines[start:]).strip()

    # Embedded minimal version as fallback
    return _EMBEDDED_PROMPT


# Embedded prompt — used if BLUEPRINT_GENERATION_PROMPT.md is not found
_EMBEDDED_PROMPT = """
You are a senior curriculum designer. Convert the university syllabus into
blueprint JSON files — one per chapter — for an AI textbook generation pipeline.

Follow these rules EXACTLY:

SCHEMA (every section must have ALL fields):
{
  "chapter_id": "M1C1",
  "title": "Chapter title from syllabus",
  "estimated_words": 0,
  "estimated_pages": 0,
  "chapter_learning_outcomes": ["4-6 Bloom's verb outcomes"],
  "sections": [
    {
      "id": "M1C1S1",
      "title": "Specific section title",
      "content_type": "concept|process|model|comparison|framework|technique|application|history",
      "difficulty": "basic|intermediate",
      "exam_weight": "high|medium|low",
      "word_budget": 900,
      "estimated_pages": 3.0,
      "learning_outcomes": ["2-4 section-specific outcomes"],
      "must_cover": ["Ordered list of specific items to cover"],
      "must_not_cover": ["Topics explicitly excluded from THIS section"],
      "keywords": ["4-6 key technical terms"],
      "diagram": {"required": true, "type": "mindmap|hierarchy|process|flowchart|timeline|cycle|matrix|classification", "title": "Specific title"},
      "table": {"required": true, "type": "comparison|classification", "title": "Specific title"},
      "examples": {"required": 1, "type": "Indian Organisation", "suggestions": ["Infosys", "TCS"]},
      "prerequisites": ["M1C1S1"],
      "notes": "Specific author guidance for the AI writer"
    }
  ]
}

RULES:
- 2-8 sections per chapter
- word_budget: 500-2200 words, must give ≥65 words per must_cover item (net of visual overhead)
- must_cover: 4-18 items, ordered logically
- must_not_cover: list all topics from other sections of this chapter
- diagram + table both required ONLY if word_budget ≥ 850w
- Use Indian organisations for examples
- Output chapters as: === CHAPTER: M1C1 — Title === then JSON
"""


# ─────────────────────────────────────────────────────────────────────────────
# Prompt builder
# ─────────────────────────────────────────────────────────────────────────────

def build_prompt(
    syllabus_text: str,
    book_name:     str,
    subject:       str,
    stream:        str,
    year:          str,
    university:    str,
    already_done:  List[str] = None,
    compact:       bool = False,
) -> str:
    """Build the full prompt to send to the model. compact uses the short
    embedded instructions, for AI plans with small request limits."""
    master = _EMBEDDED_PROMPT if compact else _load_blueprint_prompt()

    # Replace the placeholder at the end of the master prompt
    # with actual values
    book_block = f"""SYLLABUS TEXT:
{syllabus_text.strip()}

BOOK DETAILS:
- Book name:        {book_name}
- Subject:          {subject}
- Stream:           {stream}
- Year:             {year}
- University:       {university}
- Country context:  India"""

    # Add skip instruction if resuming
    if already_done:
        done_str = ", ".join(already_done)
        book_block += f"\n\nALREADY GENERATED (skip these): {done_str}"
        book_block += "\nGenerate ONLY the remaining chapters."

    # Replace the placeholder blocks at the end of the master prompt
    if "SYLLABUS TEXT:" in master and "[PASTE YOUR SYLLABUS HERE]" in master:
        master = master.replace(
            "SYLLABUS TEXT:\n[PASTE YOUR SYLLABUS HERE]\n\nBOOK DETAILS:\n"
            "- Book name: [BOOK NAME]\n"
            "- Subject: [SUBJECT]\n"
            "- Stream: [BCom / BBA / BMS / MCA / MBA]\n"
            "- Year: [FY / SY / TY / PG]\n"
            "- University: [UNIVERSITY NAME]\n"
            "- Country context: India",
            book_block
        )
    else:
        # Append to end if placeholder not found exactly
        master = master.rstrip() + "\n\n" + book_block

    return master


# ─────────────────────────────────────────────────────────────────────────────
# API caller
# ─────────────────────────────────────────────────────────────────────────────

def call_groq(
    prompt:      str,
    api_key:     str,
    model:       str = "llama-3.3-70b-versatile",
    temperature: float = 0.3,
    max_tokens:  int = 8000,
    timeout:     int = 120,
) -> str:
    """
    Call Groq API and return the response text.
    Uses low temperature (0.3) for structured JSON generation.
    """
    try:
        from groq import Groq
    except ImportError:
        print("ERROR: groq package not installed.")
        print("Run: pip install groq --break-system-packages")
        sys.exit(1)

    client = Groq(api_key=api_key, timeout=timeout)

    print(f"  → Calling {model} (max_tokens={max_tokens}, temp={temperature})...")
    t0 = time.monotonic()

    try:
        response = client.chat.completions.create(
            model       = model,
            messages    = [{"role": "user", "content": prompt}],
            temperature = temperature,
            max_tokens  = max_tokens,
        )
        elapsed = time.monotonic() - t0
        content = response.choices[0].message.content or ""
        usage   = response.usage

        print(f"  ✓ Response received in {elapsed:.1f}s "
              f"({usage.prompt_tokens} in → {usage.completion_tokens} out tokens)")
        return content

    except Exception as e:
        elapsed = time.monotonic() - t0
        print(f"  ✗ API error after {elapsed:.1f}s: {e}")
        raise


def call_groq_continuation(
    original_prompt: str,
    prior_response:  str,
    api_key:         str,
    model:           str = "llama-3.3-70b-versatile",
    temperature:     float = 0.3,
    max_tokens:      int = 8000,
) -> str:
    """
    Continue a truncated response using multi-turn conversation.
    Used when the model stops mid-output due to token limits.
    """
    try:
        from groq import Groq
    except ImportError:
        sys.exit(1)

    client = Groq(api_key=api_key)

    print(f"  → Requesting continuation...")
    t0 = time.monotonic()

    messages = [
        {"role": "user",      "content": original_prompt},
        {"role": "assistant", "content": prior_response},
        {"role": "user",      "content":
            "Continue generating the remaining chapters. "
            "Start exactly where you left off. "
            "Do not repeat any chapters already output. "
            "Output the next chapter JSON immediately, "
            "starting with === CHAPTER: "},
    ]

    try:
        response = client.chat.completions.create(
            model       = model,
            messages    = messages,
            temperature = temperature,
            max_tokens  = max_tokens,
        )
        elapsed  = time.monotonic() - t0
        content  = response.choices[0].message.content or ""
        usage    = response.usage
        print(f"  ✓ Continuation received in {elapsed:.1f}s "
              f"({usage.prompt_tokens} in → {usage.completion_tokens} out tokens)")
        return content

    except Exception as e:
        print(f"  ✗ Continuation error: {e}")
        raise


# ─────────────────────────────────────────────────────────────────────────────
# JSON extractor
# ─────────────────────────────────────────────────────────────────────────────

def extract_chapters(raw_text: str) -> List[Tuple[str, str, Dict]]:
    """
    Extract chapter JSON objects from model response text.

    The model is instructed to output chapters as:
        === CHAPTER: M1C1 — Chapter Title ===
        { ... json ... }

    Returns list of (chapter_id, chapter_title, json_dict) tuples.
    Skips malformed JSON with a warning.
    """
    chapters = []

    # Split on chapter markers
    # Matches: === CHAPTER: M1C1 — Title === OR === CHAPTER: M1C1 - Title ===
    pattern = re.compile(
        r'===\s*CHAPTER:\s*([A-Z]\d+[A-Z]\d+)\s*[—\-–]+\s*([^=\n]+?)\s*===',
        re.IGNORECASE
    )

    parts = pattern.split(raw_text)
    # parts = [pre_text, ch_id, ch_title, json_text, ch_id, ch_title, json_text, ...]

    if len(parts) < 4:
        # Try alternative: look for JSON objects with chapter_id field
        print("  ⚠ Chapter markers not found — trying direct JSON extraction")
        return _extract_json_objects(raw_text)

    for i in range(1, len(parts) - 2, 3):
        chapter_id    = parts[i].strip().upper()
        chapter_title = parts[i + 1].strip()
        json_text     = parts[i + 2]

        parsed = _parse_json_block(json_text, chapter_id)
        if parsed is not None:
            chapters.append((chapter_id, chapter_title, parsed))

    return chapters


def _extract_json_objects(text: str) -> List[Tuple[str, str, Dict]]:
    """Fallback: find all JSON objects with chapter_id field."""
    chapters = []
    # Find all { ... } blocks that contain "chapter_id"
    depth   = 0
    start   = -1
    in_str  = False
    esc     = False

    for i, ch in enumerate(text):
        if esc:
            esc = False
            continue
        if ch == '\\' and in_str:
            esc = True
            continue
        if ch == '"' and not esc:
            in_str = not in_str
        if in_str:
            continue
        if ch == '{':
            if depth == 0:
                start = i
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0 and start != -1:
                block = text[start:i+1]
                if '"chapter_id"' in block:
                    parsed = _parse_json_block(block, "unknown")
                    if parsed:
                        cid   = parsed.get("chapter_id", "unknown")
                        title = parsed.get("title", "")
                        chapters.append((cid, title, parsed))
                start = -1

    return chapters


def _parse_json_block(text: str, chapter_id: str) -> Optional[Dict]:
    """
    Extract and parse a JSON object from a text block.
    Handles: markdown fences, trailing commas, minor formatting issues.
    """
    # Find the JSON object (first { to matching })
    start = text.find('{')
    if start == -1:
        print(f"  ✗ [{chapter_id}] No JSON object found in block")
        return None

    # Find matching closing brace
    depth   = 0
    end     = start
    in_str  = False
    esc     = False

    for i in range(start, len(text)):
        ch = text[i]
        if esc:
            esc = False
            continue
        if ch == '\\' and in_str:
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
        if in_str:
            continue
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                end = i
                break

    json_str = text[start:end+1]

    # Clean up common LLM JSON issues
    # 1. Remove markdown fences
    json_str = re.sub(r'```(?:json)?\s*', '', json_str)
    json_str = re.sub(r'```\s*$', '', json_str, flags=re.MULTILINE)
    # 2. Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # 3. Remove comments (// ...)
    json_str = re.sub(r'//[^\n]*\n', '\n', json_str)

    try:
        data = json.loads(json_str)
        return data
    except json.JSONDecodeError as e:
        print(f"  ✗ [{chapter_id}] JSON parse error: {e}")
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Validator
# ─────────────────────────────────────────────────────────────────────────────

REQUIRED_CHAPTER_FIELDS = [
    "chapter_id", "title", "estimated_words", "estimated_pages",
    "chapter_learning_outcomes", "sections"
]

REQUIRED_SECTION_FIELDS = [
    "id", "title", "content_type", "difficulty", "exam_weight",
    "word_budget", "estimated_pages", "learning_outcomes",
    "must_cover", "must_not_cover", "keywords",
    "diagram", "table", "examples", "prerequisites", "notes"
]

VALID_CONTENT_TYPES = {
    "concept", "process", "model", "comparison",
    "framework", "technique", "application", "history"
}
VALID_DIFFICULTIES  = {"basic", "intermediate"}
VALID_EXAM_WEIGHTS  = {"high", "medium", "low"}
VALID_DIAGRAM_TYPES = {
    "hierarchy", "timeline", "process", "flowchart",
    "mindmap", "cycle", "matrix", "classification"
}
VALID_TABLE_TYPES   = {"comparison", "classification"}


def validate_chapter(data: Dict) -> List[str]:
    """
    Validate a chapter JSON dict.
    Returns list of issue strings. Empty = valid.
    """
    issues = []
    chapter_id = data.get("chapter_id", "?")

    # Chapter-level fields
    for f in REQUIRED_CHAPTER_FIELDS:
        if f not in data:
            issues.append(f"Missing chapter field: {f}")

    sections = data.get("sections", [])
    if not sections:
        issues.append("No sections found")
        return issues

    if len(sections) < 2:
        issues.append(f"Only {len(sections)} section(s) — minimum is 2")
    if len(sections) > 8:
        issues.append(f"{len(sections)} sections — maximum is 8")

    # Section-level validation
    section_ids = set()
    for s in sections:
        sid = s.get("id", "?")

        # Duplicate IDs
        if sid in section_ids:
            issues.append(f"[{sid}] Duplicate section ID")
        section_ids.add(sid)

        # Required fields
        for f in REQUIRED_SECTION_FIELDS:
            if f not in s:
                issues.append(f"[{sid}] Missing field: {f}")

        # Content type
        ct = s.get("content_type", "")
        if ct not in VALID_CONTENT_TYPES:
            issues.append(f"[{sid}] Invalid content_type: '{ct}'")

        # Difficulty
        diff = s.get("difficulty", "")
        if diff not in VALID_DIFFICULTIES:
            issues.append(f"[{sid}] Invalid difficulty: '{diff}'")

        # Exam weight
        ew = s.get("exam_weight", "")
        if ew not in VALID_EXAM_WEIGHTS:
            issues.append(f"[{sid}] Invalid exam_weight: '{ew}'")

        # Word budget
        budget = s.get("word_budget", 0)
        if budget < 500:
            issues.append(f"[{sid}] word_budget {budget} < 500 minimum")
        if budget > 2200:
            issues.append(f"[{sid}] word_budget {budget} > 2200 maximum")

        # Must cover
        mc = s.get("must_cover", [])
        if len(mc) < 4:
            issues.append(f"[{sid}] Only {len(mc)} must_cover items — minimum is 4")
        if len(mc) > 18:
            issues.append(f"[{sid}] {len(mc)} must_cover items — maximum is 18")

        # Words per item check
        if mc:
            d_oh = 50  if (s.get("diagram") or {}).get("required") else 0
            t_oh = 100 if (s.get("table")   or {}).get("required") else 0
            e_oh = 100 * int((s.get("examples") or {}).get("required", 0))
            net  = budget - d_oh - t_oh - e_oh
            wpi  = net // len(mc)
            if wpi < 65:
                issues.append(
                    f"[{sid}] Only {wpi}w per must_cover item "
                    f"({len(mc)} items, {budget}w budget) — increase word_budget"
                )

        # Must not cover
        mnc = s.get("must_not_cover", [])
        if len(mnc) < 1:
            issues.append(f"[{sid}] must_not_cover is empty — add at least 1 item")

        # Diagram validation
        diag = s.get("diagram", {})
        if diag.get("required"):
            if not diag.get("type"):
                issues.append(f"[{sid}] diagram required but type is null")
            elif diag["type"] not in VALID_DIAGRAM_TYPES:
                issues.append(f"[{sid}] Invalid diagram type: '{diag['type']}'")
            if not diag.get("title"):
                issues.append(f"[{sid}] diagram required but title is null")

        # Table validation
        tbl = s.get("table", {})
        if tbl.get("required"):
            if not tbl.get("type"):
                issues.append(f"[{sid}] table required but type is null")
            elif tbl["type"] not in VALID_TABLE_TYPES:
                issues.append(f"[{sid}] Invalid table type: '{tbl['type']}'")
            if not tbl.get("title"):
                issues.append(f"[{sid}] table required but title is null")

        # Both visual check
        both = diag.get("required") and tbl.get("required")
        if both and budget < 850:
            issues.append(
                f"[{sid}] Both diagram+table required but word_budget={budget} < 850 minimum"
            )

        # Examples
        ex = s.get("examples", {})
        ex_count = ex.get("required", 0)
        if ex_count not in (0, 1, 2):
            issues.append(f"[{sid}] examples.required must be 0, 1, or 2")
        if ex_count > 0 and not ex.get("suggestions"):
            issues.append(f"[{sid}] examples required but suggestions list is empty")

        # Keywords
        kw = s.get("keywords", [])
        if len(kw) < 3:
            issues.append(f"[{sid}] Only {len(kw)} keywords — minimum is 3")

        # Prerequisites reference valid IDs
        for prereq in s.get("prerequisites", []):
            if prereq not in section_ids and prereq != sid:
                # May reference a section defined later — only warn, not error
                # (section_ids is built as we go)
                pass

    return issues


# ─────────────────────────────────────────────────────────────────────────────
# File saver
# ─────────────────────────────────────────────────────────────────────────────

def make_filename(book_name: str, chapter_id: str) -> str:
    """
    Generate filename: {BookName}_M{M}Chapter{C}_v2.json
    e.g. M1C3 → M1Chapter3
    """
    # Parse M1C3 → module=1, chapter=3
    m = re.match(r'M(\d+)C(\d+)', chapter_id, re.IGNORECASE)
    if m:
        module  = m.group(1)
        chapter = m.group(2)
    else:
        module  = "1"
        chapter = chapter_id

    # Sanitise book name for filename
    safe_name = re.sub(r'[^\w\s-]', '', book_name).strip()
    safe_name = re.sub(r'\s+', '_', safe_name)

    return f"{safe_name}_M{module}Chapter{chapter}_v2.json"


def save_chapter(
    data:       Dict,
    chapter_id: str,
    book_name:  str,
    output_dir: str,
) -> str:
    """Save chapter JSON to output_dir. Returns saved file path."""
    os.makedirs(output_dir, exist_ok=True)
    filename = make_filename(book_name, chapter_id)
    path     = os.path.join(output_dir, filename)

    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    return path


# ─────────────────────────────────────────────────────────────────────────────
# Response detector — did the model stop mid-output?
# ─────────────────────────────────────────────────────────────────────────────

def response_seems_complete(
    response_text: str,
    expected_chapters: int = 0,
    found_chapters: int = 0,
) -> bool:
    """
    Heuristic check: did the model finish or stop mid-way?
    Returns True if response looks complete.
    """
    text = response_text.strip()

    # Check if last non-empty line looks like end of JSON
    last_lines = [l.strip() for l in text.split('\n') if l.strip()]
    if last_lines:
        last = last_lines[-1]
        # Complete JSON ends with } or ]} or similar
        if last in ('}', '}', ']}', '}]'):
            if expected_chapters > 0 and found_chapters < expected_chapters:
                return False   # JSON closed but not all chapters generated
            return True

    # Check for explicit "continuing" markers
    if re.search(r'continuing in next response|to be continued', text, re.I):
        return False

    # If we got fewer chapters than expected, probably truncated
    if expected_chapters > 0 and found_chapters < expected_chapters:
        return False

    return True


def count_expected_chapters(syllabus_text: str) -> int:
    """
    Rough estimate of how many chapters to expect from the syllabus.
    Counts bullet points at the chapter level.
    """
    lines = syllabus_text.split('\n')
    count = 0
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('•') or stripped.startswith('-'):
            if len(stripped) > 5:
                count += 1
    return max(1, count)


# ─────────────────────────────────────────────────────────────────────────────
# Main generation function
# ─────────────────────────────────────────────────────────────────────────────

def generate_blueprints(
    syllabus_text: str,
    book_name:     str,
    subject:       str,
    stream:        str,
    year:          str,
    university:    str,
    output_dir:    str,
    api_key:       str,
    model:         str  = "llama-3.3-70b-versatile",
    max_rounds:    int  = 5,
    dry_run:       bool = False,
    skip_validation: bool = False,
) -> List[str]:
    """
    Full generation pipeline.

    Returns list of saved file paths.
    """
    print(f"\n{'='*60}")
    print(f"  BLUEPRINT GENERATOR")
    print(f"  Book:       {book_name}")
    print(f"  Subject:    {subject}")
    print(f"  Stream:     {stream} — {year}")
    print(f"  University: {university}")
    print(f"  Output:     {output_dir}")
    print(f"  Model:      {model}")
    print(f"{'='*60}\n")

    expected_ch = count_expected_chapters(syllabus_text)
    print(f"  Estimated chapters from syllabus: ~{expected_ch}")

    # Check for already-saved chapters (resume support)
    already_done = []
    if os.path.exists(output_dir):
        existing = [f for f in os.listdir(output_dir)
                    if f.endswith('_v2.json') and 'Chapter' in f]
        if existing:
            print(f"  Found {len(existing)} existing file(s) — will skip if already generated")
            # Extract chapter IDs from filenames
            for fname in existing:
                m = re.search(r'M(\d+)Chapter(\d+)', fname)
                if m:
                    already_done.append(f"M{m.group(1)}C{m.group(2)}")

    if dry_run:
        print("\n[DRY RUN] Building prompt only — no API call\n")
        prompt = build_prompt(
            syllabus_text, book_name, subject, stream, year, university,
            already_done=already_done
        )
        print(f"Prompt length: {len(prompt.split())} words / {len(prompt)} chars")
        print("\n--- PROMPT PREVIEW (first 1000 chars) ---")
        print(prompt[:1000])
        print("...\n")
        return []

    # Build initial prompt
    prompt       = build_prompt(
        syllabus_text, book_name, subject, stream, year, university,
        already_done=already_done
    )
    saved_files  = []
    all_chapters = []
    full_response = ""

    # Multi-round loop — handles truncated responses
    for round_num in range(1, max_rounds + 1):
        print(f"\n[Round {round_num}/{max_rounds}] Calling API...")

        if round_num == 1:
            response = call_groq(
                prompt      = prompt,
                api_key     = api_key,
                model       = model,
                temperature = 0.25,   # Low temp for structured JSON
                max_tokens  = 8000,
            )
        else:
            # Continuation round
            response = call_groq_continuation(
                original_prompt = prompt,
                prior_response  = full_response,
                api_key         = api_key,
                model           = model,
                temperature     = 0.25,
                max_tokens      = 8000,
            )

        full_response += "\n" + response

        # Extract chapters from this response
        print(f"\n  Extracting chapters from response...")
        new_chapters = extract_chapters(response)
        print(f"  Found {len(new_chapters)} chapter(s) in this response")

        for chapter_id, chapter_title, data in new_chapters:
            # Skip already-done chapters
            if chapter_id in already_done:
                print(f"  ⊘ [{chapter_id}] Already exists — skipping")
                continue

            print(f"\n  [{chapter_id}] {chapter_title}")

            # Validate
            if not skip_validation:
                issues = validate_chapter(data)
                if issues:
                    print(f"  ⚠ {len(issues)} validation issue(s):")
                    for issue in issues[:8]:   # Show max 8 issues
                        print(f"     • {issue}")
                    if len(issues) > 8:
                        print(f"     ... and {len(issues)-8} more")

                    # Save anyway but flag it
                    print(f"  → Saving with validation warnings")
                else:
                    print(f"  ✓ Validation passed")

            # Save to file
            path = save_chapter(data, chapter_id, book_name, output_dir)
            saved_files.append(path)
            all_chapters.append(chapter_id)
            print(f"  ✓ Saved: {path}")

            # Show section summary
            sections = data.get("sections", [])
            total_words = sum(s.get("word_budget", 0) for s in sections)
            print(f"    {len(sections)} sections | {total_words:,} words budgeted | "
                  f"~{round(total_words/280)} pages")

        # Check if we got all chapters
        found_so_far = len(all_chapters) + len(already_done)
        is_complete  = response_seems_complete(
            response, expected_ch, len(all_chapters)
        )

        if is_complete or found_so_far >= expected_ch:
            print(f"\n  ✓ All chapters generated ({found_so_far} total)")
            break

        if round_num < max_rounds:
            remaining = expected_ch - found_so_far
            print(f"\n  Response appears truncated. ~{remaining} chapter(s) remaining.")
            print(f"  Requesting continuation (round {round_num+1})...")
            time.sleep(2)   # Brief pause before continuation call
        else:
            print(f"\n  ⚠ Max rounds ({max_rounds}) reached. "
                  f"Generated {found_so_far}/{expected_ch} expected chapters.")

    # Final summary
    print(f"\n{'='*60}")
    print(f"  GENERATION COMPLETE")
    print(f"  Files saved:  {len(saved_files)}")
    print(f"  Output dir:   {os.path.abspath(output_dir)}")
    if saved_files:
        total_sections = 0
        total_words    = 0
        for fpath in saved_files:
            with open(fpath) as f:
                d = json.load(f)
            secs = d.get("sections", [])
            total_sections += len(secs)
            total_words    += sum(s.get("word_budget", 0) for s in secs)
        print(f"  Total sections: {total_sections}")
        print(f"  Total word budget: {total_words:,}w (~{round(total_words/280)} pages)")
    print(f"{'='*60}\n")

    if saved_files:
        print("Next step — validate the generated files:")
        print(f"  python section_loader.py {output_dir}")
        print()
        print("Then run the pipeline:")
        print(f"  python run_batch_v2.py --excel config/books.xlsx --v2 --json-dir {output_dir}")

    return saved_files


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="generate_blueprints",
        description="Generate V2 blueprint JSONs from a university syllabus using Llama 70B",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # From syllabus file
  python generate_blueprints.py \\
      --syllabus syllabus.txt \\
      --book-name "Marketing Management" \\
      --subject "Marketing Management" \\
      --stream "BCom" --year "SY" \\
      --university "Mumbai University"

  # Inline syllabus text
  python generate_blueprints.py \\
      --syllabus-text "Module 1: Marketing Concepts..." \\
      --book-name "Marketing Management" \\
      --stream "BCom" --year "SY"

  # Dry run (preview prompt only, no API call)
  python generate_blueprints.py --syllabus syllabus.txt \\
      --book-name "X" --dry-run

  # Resume (skip already generated chapters)
  python generate_blueprints.py --syllabus syllabus.txt \\
      --book-name "X" --output-dir blueprints/ --stream "BCom" --year "SY"

  # Use OpenRouter instead of Groq
  python generate_blueprints.py --syllabus syllabus.txt \\
      --book-name "X" --provider openrouter \\
      --model "meta-llama/llama-3.3-70b-instruct"
        """
    )

    # Input
    inp = p.add_mutually_exclusive_group(required=True)
    inp.add_argument("--syllabus", metavar="FILE",
                     help="Path to text file containing the syllabus")
    inp.add_argument("--syllabus-text", metavar="TEXT",
                     help="Syllabus as inline text string")

    # Book metadata
    p.add_argument("--book-name",   required=True, metavar="NAME",
                   help="Book name (e.g. 'Marketing Management')")
    p.add_argument("--subject",     metavar="SUBJECT", default=None,
                   help="Subject name (defaults to book-name)")
    p.add_argument("--stream",      default="BCom",
                   help="Academic stream: BCom, BBA, BMS, MCA, MBA (default: BCom)")
    p.add_argument("--year",        default="SY",
                   help="Academic year: FY, SY, TY, PG (default: SY)")
    p.add_argument("--university",  default="Mumbai University",
                   help="University name (default: Mumbai University)")

    # Output
    p.add_argument("--output-dir",  default="blueprints/",
                   help="Output directory for JSON files (default: blueprints/)")

    # API
    p.add_argument("--api-key",     default=None,
                   help="Groq API key (or set GROQ_API_KEY env var)")
    p.add_argument("--provider",    default="groq",
                   choices=["groq", "openrouter"],
                   help="API provider (default: groq)")
    p.add_argument("--model",       default=None,
                   help="Model name override (default: llama-3.3-70b-versatile for groq)")

    # Options
    p.add_argument("--max-rounds",  type=int, default=5,
                   help="Max continuation rounds for large syllabuses (default: 5)")
    p.add_argument("--dry-run",     action="store_true",
                   help="Build prompt only, no API call")
    p.add_argument("--skip-validation", action="store_true",
                   help="Skip JSON validation (save all output as-is)")

    return p


def main() -> int:
    parser = build_parser()
    args   = parser.parse_args()

    # Load syllabus
    if args.syllabus:
        if not os.path.exists(args.syllabus):
            print(f"ERROR: Syllabus file not found: {args.syllabus}")
            return 1
        with open(args.syllabus, encoding="utf-8") as f:
            syllabus_text = f.read()
    else:
        syllabus_text = args.syllabus_text

    if not syllabus_text.strip():
        print("ERROR: Syllabus is empty")
        return 1

    # Resolve API key
    api_key = args.api_key or os.environ.get("GROQ_API_KEY", "")
    if not api_key and not args.dry_run:
        print("ERROR: No API key provided.")
        print("  Set GROQ_API_KEY environment variable or use --api-key")
        return 1

    # Resolve model
    default_models = {
        "groq":        "llama-3.3-70b-versatile",
        "openrouter":  "meta-llama/llama-3.3-70b-instruct",
    }
    model = args.model or default_models[args.provider]

    subject = args.subject or args.book_name

    # Run
    saved = generate_blueprints(
        syllabus_text   = syllabus_text,
        book_name       = args.book_name,
        subject         = subject,
        stream          = args.stream,
        year            = args.year,
        university      = args.university,
        output_dir      = args.output_dir,
        api_key         = api_key,
        model           = model,
        max_rounds      = args.max_rounds,
        dry_run         = args.dry_run,
        skip_validation = args.skip_validation,
    )

    return 0 if (args.dry_run or saved) else 1


if __name__ == "__main__":
    sys.exit(main())

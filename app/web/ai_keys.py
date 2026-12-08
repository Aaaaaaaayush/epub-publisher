"""Each user's own AI key.

Keys are stored encrypted in the database and never sent back to a browser.
The secret that unlocks them is a separate file outside data/, so a copy of the
database alone reveals nothing. Keys only ever go to the two services below,
and there is no shared fallback key.
"""
import os
import re
import threading
from pathlib import Path
from typing import Optional

import requests
from cryptography.fernet import Fernet, InvalidToken

from app.config.settings import settings
from app.utils.logger import logger

SECRET_FILE = Path(os.environ.get("AI_KEY_SECRET_FILE") or settings.WORKSPACE_DIR / ".ai_key_secret")

GROQ_URL = "https://api.groq.com/openai/v1"
OPENROUTER_URL = "https://openrouter.ai/api/v1"

_KEY_RE = re.compile(r"(?:gsk_|sk-or-)[A-Za-z0-9_-]{16,200}")
_secret_lock = threading.Lock()


class KeyProblem(Exception):
    """The key can't be saved; the message is shown to the user."""


def base_url(key: str) -> str:
    return OPENROUTER_URL if key.startswith("sk-or-") else GROQ_URL


def redact(text: str) -> str:
    """For anything that came back from an AI service and may be logged."""
    return re.sub(r"(?:gsk_|sk-)[A-Za-z0-9_*.-]+", "[key hidden]", text)


def _fernet() -> Fernet:
    with _secret_lock:
        try:
            fd = os.open(str(SECRET_FILE), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
        return Fernet(SECRET_FILE.read_bytes().strip())


def encrypt(key: str) -> str:
    return _fernet().encrypt(key.encode()).decode()


def decrypt(stored: Optional[str]) -> Optional[str]:
    if not stored:
        return None
    try:
        return _fernet().decrypt(stored.encode()).decode()
    except (InvalidToken, ValueError):
        logger.error("A saved AI key can't be unlocked. Was the secret file replaced?")
        return None


def check(key: str) -> str:
    """Returns the cleaned key if the service accepts it, otherwise raises KeyProblem."""
    key = key.strip()
    if not _KEY_RE.fullmatch(key):
        raise KeyProblem("This doesn't look like a Groq key (gsk_...) or an OpenRouter key (sk-or-...).")
    url = base_url(key) + ("/key" if key.startswith("sk-or-") else "/models")
    try:
        status = requests.get(url, headers={"Authorization": f"Bearer {key}"}, timeout=15, allow_redirects=False).status_code
    except requests.RequestException:
        raise KeyProblem("The key couldn't be checked right now. Try again in a minute.")
    if status in (401, 403):
        raise KeyProblem("This key was rejected. Check that you copied all of it.")
    if status != 200:
        raise KeyProblem("The key couldn't be checked right now. Try again in a minute.")
    return key

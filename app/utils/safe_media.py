"""Which files and web images author content may pull into an export.

Author HTML is untrusted: a link such as file:///... or uploads/../x must never
put a server file into a downloaded book.
"""
import ipaddress
import mimetypes
import socket
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import unquote, urljoin, urlsplit

import requests

from app.config.settings import settings

# Relative links in the PDF's HTML resolve against this; nothing is fetched from it
PDF_BASE_URL = "http://uploads.invalid/"
MAX_WEB_IMAGE_BYTES = 15 * 1024 * 1024
WEB_IMAGE_SECONDS = 15


def upload_path(src: str) -> Optional[Path]:
    """The uploaded file a link points to, or None. Only the file name counts."""
    name = unquote(src.split("?")[0].split("#")[0]).replace("\\", "/").split("/")[-1]
    if not name or ":" in name or "\0" in name:
        return None
    path = settings.DATA_DIR / "uploads" / name
    return path if path.is_file() else None


def _check_public(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Not a web address")
    for info in socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ValueError("Not a public web address")


def fetch_web_image(url: str) -> Dict[str, Any]:
    """Downloads a picture from the public web. Anything that isn't a picture is refused."""
    from app.web.images import shrink_image

    deadline = time.time() + WEB_IMAGE_SECONDS
    for _ in range(4):  # each redirect is checked like the first address
        _check_public(url)
        with requests.get(url, timeout=8, stream=True, allow_redirects=False,
                          headers={"User-Agent": "Mozilla/5.0 (book export)"}) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["location"])
                continue
            response.raise_for_status()
            data = b""
            for chunk in response.iter_content(65536):
                data += chunk
                if len(data) > MAX_WEB_IMAGE_BYTES or time.time() > deadline:
                    raise ValueError("Image is too large or too slow")
        data, ext = shrink_image(data)
        return {"string": data, "mime_type": mimetypes.guess_type("x" + ext)[0] or "image/png"}
    raise ValueError("Too many redirects")


def pdf_url_fetcher(url: str, *args, **kwargs) -> Dict[str, Any]:
    """WeasyPrint's loader. Its default one also reads server files and internal addresses."""
    if url.lower().startswith("data:"):
        from weasyprint import default_url_fetcher
        return default_url_fetcher(url, *args, **kwargs)
    if url.startswith(PDF_BASE_URL):
        path = upload_path(url) if "uploads/" in url[len(PDF_BASE_URL):] else None
        if not path:
            raise ValueError("Uploaded image not found")
        return {"string": path.read_bytes(), "mime_type": mimetypes.guess_type(path.name)[0] or "image/png"}
    return fetch_web_image(url)

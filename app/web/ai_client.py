"""Requests to the AI services, always with the user's own key (see ai_keys.py)."""
import json
import time
from typing import Any, Callable, Dict, Optional, Tuple

import requests

from app.utils.logger import logger
from app.web.ai_keys import OPENROUTER_URL, base_url, redact

GROQ_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
OPENROUTER_MODELS = [
    "meta-llama/llama-3.3-70b-instruct:free",
    "nousresearch/hermes-3-llama-3.1-405b:free",
    "meta-llama/llama-3.2-3b-instruct:free",
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "nvidia/nemotron-3-super-120b-a12b:free",
    "tencent/hy3:free",
    "meta-llama/llama-3.3-70b-instruct",
]
# Too unreliable to judge an author's writing
TOO_SMALL_TO_JUDGE = ("meta-llama/llama-3.2-3b-instruct:free",)


class AIError(Exception):
    """The AI could not do the job; the message is shown to the user."""


class NoKey(AIError):
    """The user has no key, or it was rejected."""


class TooLarge(Exception):
    """The request is over this model's size limit."""


class ModelFailed(Exception):
    """This model didn't answer; another one might."""


def models_for(key: str):
    return OPENROUTER_MODELS if base_url(key) == OPENROUTER_URL else GROQ_MODELS


def require_key(key: Optional[str]) -> str:
    if not key:
        raise NoKey("You haven't added an AI key yet. Click \"AI key\" at the top of the page to add yours.")
    return key


def _error_text(response) -> str:
    try:
        error = response.json().get("error", {})
        return str(error.get("message") if isinstance(error, dict) else error)[:300]
    except Exception:
        return ""


def ask(key: str, model: str, prompt: str, max_tokens: int, deadline: float, as_json: bool = False) -> Tuple[str, bool]:
    """One AI request. Returns (text, was_cut_off)."""
    url = base_url(key)
    body: Dict[str, Any] = {"model": model, "messages": [{"role": "user", "content": prompt}],
                            "temperature": 0.1 if as_json else 0.25, "max_tokens": max_tokens}
    if url != OPENROUTER_URL:
        if "gpt-oss" in model:
            body["reasoning_effort"] = "medium" if as_json else "low"  # judging needs more thought
        if as_json:
            body["response_format"] = {"type": "json_object"}
    waits = 0
    while True:
        try:
            response = requests.post(f"{url}/chat/completions", json=body, allow_redirects=False,
                                     timeout=max(5, min(180, deadline - time.time())),
                                     headers={"Authorization": f"Bearer {key}", "X-Title": "Authoring CMS"})
        except requests.Timeout:
            raise ModelFailed("The AI service took too long to answer.")
        except requests.RequestException as e:
            logger.warning(f"AI request failed: {type(e).__name__}")
            raise ModelFailed("The AI service couldn't be reached.")
        status = response.status_code
        if status == 200:
            break
        detail = redact(_error_text(response))
        logger.warning(f"AI model {model} answered {status}: {detail}")
        if status == 401:
            raise NoKey("Your AI key was rejected. Click \"AI key\" at the top of the page and enter a working one.")
        if status == 402:
            raise AIError("The AI account has run out of credit.")
        if status == 413 or "too large" in detail.lower() or "context length" in detail.lower():
            raise TooLarge()
        if status == 429:
            try:
                wait = float(response.headers.get("retry-after", 20))
            except ValueError:
                wait = 20.0
            if waits < 3 and wait <= 65 and time.time() + wait + 5 < deadline:
                waits += 1
                time.sleep(max(1.0, wait))
                continue
            raise ModelFailed("Your AI plan's usage limit has been reached. Wait a minute or two, then try again.")
        raise ModelFailed("The AI service returned an error.")
    try:
        choice = response.json()["choices"][0]
        return choice["message"].get("content") or "", choice.get("finish_reason") == "length"
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise ModelFailed("The AI sent back an empty answer.")


def ask_for_json(key: Optional[str], prompt: str, max_tokens: int, deadline: float,
                 usable: Callable[[Dict[str, Any]], bool]) -> Dict[str, Any]:
    """Tries each model until one returns a JSON object that usable() accepts."""
    key = require_key(key)
    problem = None  # the first one: later models are only backups
    models = [m for m in models_for(key) if m not in TOO_SMALL_TO_JUDGE]
    for model in models + models[:1]:  # the best one gets a second try
        if time.time() + 8 > deadline:
            break
        try:
            text, _ = ask(key, model, prompt, max_tokens, deadline, as_json=True)
        except TooLarge:
            problem = problem or "This section is too long for your AI plan. Free Groq keys handle about 3,000 words. Split it into smaller sections."
            continue
        except ModelFailed as e:
            problem = problem or str(e)
            continue
        try:
            answer = json.loads(text[text.index("{"):text.rindex("}") + 1])
        except ValueError:
            continue
        if isinstance(answer, dict) and usable(answer):
            return answer
    raise AIError(problem or "The AI's answer couldn't be used. Try again.")

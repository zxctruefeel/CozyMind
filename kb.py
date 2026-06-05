"""Knowledge-base retrieval for CozyMind therapy replies.

The bot can optionally load a local CBT/ACT knowledge index and attach
relevant fragments to the model context before each answer.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Optional

from search_text import tokenize_for_search

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
DEFAULT_INDEX_PATH = BASE_DIR / "knowledge" / "index.json"
INDEX_PATH = Path(os.getenv("KNOWLEDGE_INDEX_PATH") or DEFAULT_INDEX_PATH)
TOP_K = int(os.getenv("KNOWLEDGE_TOP_K") or "4")
MAX_CHARS_PER_SNIPPET = int(os.getenv("KNOWLEDGE_MAX_SNIPPET_CHARS") or "1200")

_WHITESPACE_RE = re.compile(r"\s+")
_TITLE_PENALTIES = {
    "приложение": 0.72,
    "шкала": 0.82,
    "опросник": 0.82,
    "список литературы": 0.65,
    "предметный указатель": 0.60,
    "содержание": 0.55,
    "благодарности": 0.60,
    "об авторах": 0.65,
    "предисловие": 0.75,
    "глава": 0.98,
    "интервъю с суицидал": 0.40,
    "интервью с суицидал": 0.40,
}

SOURCE_HINTS = (
    {
        "source_marker": "генерализованное_тревожное",
        "keywords": (
            "тревог",
            "беспокой",
            "неопредел",
            "страх",
            "паник",
            "гтр",
        ),
        "boost": 1.28,
    },
    {
        "source_marker": "когнитивная терапия депрессии",
        "keywords": (
            "депресс",
            "безнадеж",
            "безысход",
            "апат",
            "вины",
            "стыд",
            "ничтожеств",
            "пессимист",
            "утрат",
        ),
        "boost": 1.28,
    },
)

CRISIS_KEYWORDS = (
    "суицид",
    "самоуб",
    "умерет",
    "умру",
    "убить",
    "вскры",
    "самоповреж",
)

MODE_QUERY_HINTS = {
    "panic_now": "паника дыхание заземление тело прямо сейчас",
    "generalized_worry": "тревога беспокойство будущее гипотетические сценарии неопределенность",
    "depressive_hopelessness": "депрессия безнадежность бессилие поведенческая активация удовольствие мастерство",
    "self_criticism": "самокритика стыд вина ярлыки факты сострадание к себе",
    "rumination": "руминация мысли цикл мысль не факт дефузия",
    "avoidance": "избегание откладывание маленький шаг действие активация",
    "medication_question": "лекарства дозировка не назначать препараты психиатр",
    "crisis_support": "кризис безопасность рядом человек заземление короткие шаги не оставаться одному",
}


def is_configured() -> bool:
    return INDEX_PATH.exists()


def clear_cache() -> None:
    _load_index_cached.cache_clear()


def tokenize(text: str) -> list[str]:
    return tokenize_for_search(text)


def _normalize_space(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text or "").strip()


def _title_penalty(title: str) -> float:
    title_lower = (title or "").lower()
    penalty = 1.0
    for marker, factor in _TITLE_PENALTIES.items():
        if marker in title_lower:
            penalty = min(penalty, factor)
    return penalty


def _chunk_fingerprint(chunk: dict) -> str:
    text = _normalize_space(chunk.get("text") or "")
    return text[:320].lower()


def _query_has_keyword(query_tokens: list[str], keywords: tuple[str, ...]) -> bool:
    return any(any(token.startswith(keyword) for keyword in keywords) for token in query_tokens)


def _source_boost(source: str, query_tokens: list[str]) -> float:
    source_lower = (source or "").lower()
    boost = 1.0
    for hint in SOURCE_HINTS:
        if hint["source_marker"] in source_lower and _query_has_keyword(query_tokens, hint["keywords"]):
            boost *= float(hint["boost"])
    return boost


def _crisis_penalty(text: str, query_tokens: list[str]) -> float:
    if _query_has_keyword(query_tokens, CRISIS_KEYWORDS):
        return 1.0
    lower = text.lower()
    if "суицидаль" in lower or "самоубий" in lower:
        return 0.22
    return 1.0


@lru_cache(maxsize=4)
def _load_index_cached(path: str, mtime_ns: int) -> dict:
    target = Path(path)
    if not target.exists():
        return {}
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("Failed to load knowledge index %s: %s", target, exc)
        return {}


def load_index() -> dict:
    if not INDEX_PATH.exists():
        return {}
    try:
        mtime_ns = INDEX_PATH.stat().st_mtime_ns
    except OSError as exc:
        log.warning("Failed to stat knowledge index %s: %s", INDEX_PATH, exc)
        return {}
    return _load_index_cached(str(INDEX_PATH), mtime_ns)


def _query_text(
    user_message: str,
    profile_summary: str = "",
    history: Optional[list[dict[str, str]]] = None,
    long_term_memory: str = "",
    focus_modes: Optional[list[str]] = None,
) -> str:
    parts = [user_message]
    if history:
        recent = history[-4:]
        parts.extend(msg.get("content", "") for msg in recent)
    if profile_summary:
        parts.append(profile_summary)
    if long_term_memory:
        parts.append(long_term_memory[-1200:])
    if focus_modes:
        parts.extend(
            MODE_QUERY_HINTS[mode]
            for mode in focus_modes
            if mode in MODE_QUERY_HINTS
        )
    return "\n".join(p for p in parts if p)


def get_relevant_chunks(
    user_message: str,
    profile_summary: str = "",
    history: Optional[list[dict[str, str]]] = None,
    long_term_memory: str = "",
    focus_modes: Optional[list[str]] = None,
    limit: Optional[int] = None,
) -> list[dict]:
    index = load_index()
    chunks = index.get("chunks") or []
    idf = index.get("idf") or {}
    if not chunks:
        return []

    query_tokens = tokenize(
        _query_text(
            user_message,
            profile_summary,
            history,
            long_term_memory=long_term_memory,
            focus_modes=focus_modes,
        )
    )
    if not query_tokens:
        return []

    query_tf: dict[str, int] = {}
    for token in query_tokens:
        query_tf[token] = query_tf.get(token, 0) + 1

    scored: list[tuple[float, dict]] = []
    for chunk in chunks:
        terms = chunk.get("terms") or {}
        score = 0.0
        overlap = 0
        for token, q_count in query_tf.items():
            d_count = int(terms.get(token) or 0)
            if not d_count:
                continue
            overlap += 1
            weight = float(idf.get(token) or 1.0)
            score += (1.0 + math.log1p(q_count)) * (1.0 + math.log1p(d_count)) * weight
        if overlap == 0:
            continue
        text_len = max(len(chunk.get("text") or ""), 1)
        title = chunk.get("title") or ""
        source = chunk.get("source") or ""
        quality = float(chunk.get("quality") or 1.0)
        normalized = score / (1.0 + math.log1p(text_len))
        normalized *= _title_penalty(title)
        normalized *= quality
        normalized *= _source_boost(source, query_tokens)
        normalized *= _crisis_penalty(f"{title}\n{chunk.get('text') or ''}", query_tokens)
        scored.append((normalized, chunk))

    scored.sort(key=lambda item: item[0], reverse=True)
    top = limit if limit is not None else TOP_K
    selected: list[dict] = []
    seen_fingerprints: set[str] = set()
    for _, chunk in scored:
        fingerprint = _chunk_fingerprint(chunk)
        if fingerprint in seen_fingerprints:
            continue
        seen_fingerprints.add(fingerprint)
        selected.append(chunk)
        if len(selected) >= top:
            break
    return selected


def build_knowledge_context(
    user_message: str,
    profile_summary: str = "",
    history: Optional[list[dict[str, str]]] = None,
    long_term_memory: str = "",
    focus_modes: Optional[list[str]] = None,
    limit: Optional[int] = None,
) -> str:
    chunks = get_relevant_chunks(
        user_message=user_message,
        profile_summary=profile_summary,
        history=history,
        long_term_memory=long_term_memory,
        focus_modes=focus_modes,
        limit=limit,
    )
    if not chunks:
        return ""

    sections = [
        "Ниже — релевантные внутренние материалы из базы знаний по КПТ/ACT.",
        "Используй их как методическую опору, только если они подходят к ситуации пользователя.",
        "Не упоминай книгу, базу знаний или источник без прямой просьбы.",
        "Если есть конфликт с правилами безопасности, кризисными инструкциями или медицинскими ограничениями — правила безопасности важнее.",
    ]

    for idx, chunk in enumerate(chunks, start=1):
        title = (chunk.get("title") or chunk.get("source") or f"Фрагмент {idx}").strip()
        text = (chunk.get("text") or "").strip()
        if len(text) > MAX_CHARS_PER_SNIPPET:
            text = text[: MAX_CHARS_PER_SNIPPET - 1].rstrip() + "…"
        sections.append(f"[Фрагмент {idx}: {title}]\n{text}")

    return "\n\n".join(sections)

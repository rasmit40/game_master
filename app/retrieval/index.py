from __future__ import annotations

from collections import Counter
import math
import re

TASK_RULES_QUESTION = "rules_question"
TASK_CHARACTER_CREATION = "character_creation"
TASK_WORLDBUILDING = "worldbuilding"
TASK_MODULE_RUNNING = "module_running"
TASK_SESSION_PLAY = "session_play"


def tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def chunk_text(text: str, target_words: int = 140) -> list[str]:
    words = text.split()
    if not words:
        return []
    chunks = []
    for index in range(0, len(words), target_words):
        chunks.append(" ".join(words[index : index + target_words]))
    return chunks


def _score(query_tokens: list[str], chunk_text_value: str) -> float:
    chunk_tokens = tokenize(chunk_text_value)
    if not chunk_tokens:
        return 0.0
    query_counts = Counter(query_tokens)
    chunk_counts = Counter(chunk_tokens)
    numerator = sum(query_counts[token] * chunk_counts[token] for token in query_counts)
    denominator = math.sqrt(sum(value * value for value in query_counts.values())) * math.sqrt(
        sum(value * value for value in chunk_counts.values())
    )
    return numerator / denominator if denominator else 0.0


def retrieve(query: str, chunks: list[dict], limit: int = 6) -> list[dict]:
    query_tokens = tokenize(query)
    scored = []
    for chunk in chunks:
        score = _score(query_tokens, chunk.get("text", ""))
        if score > 0:
            scored.append((score, chunk))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [chunk for _, chunk in scored[:limit]]


def detect_task(query: str) -> str:
    lowered = query.lower()
    if any(token in lowered for token in ["character", "pc", "build", "class", "playbook", "background", "ancestry"]):
        return TASK_CHARACTER_CREATION
    if any(token in lowered for token in ["world", "lore", "faction", "settlement", "location", "kingdom", "history"]):
        return TASK_WORLDBUILDING
    if any(token in lowered for token in ["module", "adventure", "room", "encounter", "dungeon", "keyed area", "scene key"]):
        return TASK_MODULE_RUNNING
    if any(token in lowered for token in ["rule", "rules", "mechanic", "roll", "dc", "difficulty", "how does", "can i"]):
        return TASK_RULES_QUESTION
    return TASK_SESSION_PLAY

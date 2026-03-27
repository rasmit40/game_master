from app.retrieval.index import (
    TASK_CHARACTER_CREATION,
    TASK_MODULE_RUNNING,
    TASK_RULES_QUESTION,
    TASK_SESSION_PLAY,
    TASK_WORLDBUILDING,
    detect_task,
    retrieve,
)


def test_retrieval_prefers_matching_chunks() -> None:
    chunks = [
        {"id": "1", "text": "combat uses 2d6 plus might", "source_type": "rulebook", "title": "rules"},
        {"id": "2", "text": "the observatory relic calls predators", "source_type": "module", "title": "module"},
    ]
    results = retrieve("How does combat work?", chunks, limit=1)
    assert results[0]["id"] == "1"


def test_retrieval_handles_active_rule_chunks() -> None:
    chunks = [
        {"id": "active-1", "text": "house rules say torches burn for two turns", "source_type": "active_rules", "title": "merged"},
        {"id": "active-2", "text": "the relic calls predators from the marsh", "source_type": "module_hidden", "title": "observatory"},
    ]
    results = retrieve("How long does a torch burn?", chunks, limit=1)
    assert results[0]["id"] == "active-1"


def test_detect_task_routing() -> None:
    assert detect_task("How does this rule resolve a contested roll?") == TASK_RULES_QUESTION
    assert detect_task("Help me build a character with a strong background.") == TASK_CHARACTER_CREATION
    assert detect_task("Let's expand world lore for this faction capital.") == TASK_WORLDBUILDING
    assert detect_task("Run this module room key and encounter flow.") == TASK_MODULE_RUNNING
    assert detect_task("I open the door and move forward carefully.") == TASK_SESSION_PLAY

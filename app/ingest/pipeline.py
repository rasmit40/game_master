from __future__ import annotations

from pathlib import Path
import re
import zipfile
from xml.etree import ElementTree

from app.retrieval.index import chunk_text


def _read_txt_or_md(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _read_docx(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        xml_bytes = archive.read("word/document.xml")
    root = ElementTree.fromstring(xml_bytes)
    texts = []
    for node in root.iter():
        if node.tag.endswith("}t") and node.text:
            texts.append(node.text)
    return "\n".join(texts)


def _read_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("PDF ingestion requires the optional 'pypdf' dependency. Install with: pip install -e .[pdf]") from exc
    reader = PdfReader(str(path))
    pages: list[str] = []
    for page in reader.pages:
        text = page.extract_text() or ""
        if text.strip():
            pages.append(text.strip())
    return "\n\n".join(pages)


def read_source(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md"}:
        return _read_txt_or_md(path)
    if suffix == ".docx":
        return _read_docx(path)
    if suffix == ".pdf":
        return _read_pdf(path)
    raise ValueError(f"Unsupported file type: {path.suffix}")


def summarize_rules(text: str, title: str) -> str:
    paragraphs = [chunk.strip() for chunk in text.split("\n\n") if chunk.strip()]
    key_points = []
    for paragraph in paragraphs[:12]:
        sentence = paragraph.replace("\n", " ").strip()
        if sentence:
            key_points.append(f"- {sentence[:220]}")

    procedures = _extract_procedure_points(text, limit=10)
    classes = _extract_rule_options(
        text,
        label_tokens=["class", "classes", "job", "jobs", "role", "roles", "archetype", "playbook"],
        exclude_tokens=["species", "race", "ancestry", "lineage", "heritage"],
        limit=40,
    )
    ancestries = _extract_rule_options(
        text,
        label_tokens=["species", "race", "ancestry", "lineage", "heritage"],
        exclude_tokens=["class", "classes", "job", "jobs", "role", "roles", "archetype", "playbook"],
        limit=40,
    )

    lines = [f"# Structured Rules Summary: {title}", "", "## Key Points"]
    lines.extend(key_points or ["- No rules extracted."])
    lines.append("")
    lines.append("## Core Procedures")
    lines.extend(procedures or ["- No core procedure cues extracted yet."])
    lines.append("")
    lines.append("## Character Options")
    lines.append("### Classes Or Jobs")
    lines.extend([f"- {item}" for item in classes] or ["- No explicit classes/jobs extracted."])
    lines.append("")
    lines.append("### Species Or Ancestries")
    lines.extend([f"- {item}" for item in ancestries] or ["- No explicit species/ancestries extracted."])
    lines.append("")
    lines.append("## Edge Cases")
    edge_cases = _extract_edge_cases(text, limit=10)
    lines.extend(edge_cases or ["- No explicit edge-case language extracted."])
    return "\n".join(lines).strip() + "\n"


def enrich_rules_summary(summary: str, source_text: str, title: str) -> str:
    body = summary.strip()
    if not body:
        return summarize_rules(source_text, title)
    if "# Structured Rules Summary:" not in body:
        body = f"# Structured Rules Summary: {title}\n\n{body}"

    classes = _extract_rule_options(
        source_text,
        label_tokens=["class", "classes", "job", "jobs", "role", "roles", "archetype", "playbook"],
        exclude_tokens=["species", "race", "ancestry", "lineage", "heritage"],
        limit=40,
    )
    ancestries = _extract_rule_options(
        source_text,
        label_tokens=["species", "race", "ancestry", "lineage", "heritage"],
        exclude_tokens=["class", "classes", "job", "jobs", "role", "roles", "archetype", "playbook"],
        limit=40,
    )

    if classes and "### Classes Or Jobs" not in body:
        body += "\n\n## Character Options\n### Classes Or Jobs\n" + "\n".join(f"- {item}" for item in classes)
    if ancestries and "### Species Or Ancestries" not in body:
        if "## Character Options" not in body:
            body += "\n\n## Character Options"
        body += "\n### Species Or Ancestries\n" + "\n".join(f"- {item}" for item in ancestries)
    if "## Core Procedures" not in body:
        procedures = _extract_procedure_points(source_text, limit=10)
        body += "\n\n## Core Procedures\n" + "\n".join(procedures or ["- No core procedure cues extracted yet."])
    if "## Edge Cases" not in body:
        edge_cases = _extract_edge_cases(source_text, limit=10)
        body += "\n\n## Edge Cases\n" + "\n".join(edge_cases or ["- No explicit edge-case language extracted."])
    return body.strip() + "\n"


def _extract_rule_options(text: str, label_tokens: list[str], exclude_tokens: list[str], limit: int = 24) -> list[str]:
    heading_items = _extract_heading_options(text, heading_tokens=label_tokens, limit=limit)
    if heading_items:
        return heading_items
    return _extract_inline_options(text, label_tokens=label_tokens, exclude_tokens=exclude_tokens, limit=limit)


def _extract_heading_options(text: str, heading_tokens: list[str], limit: int = 24) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    collecting = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            heading = line.lstrip("#").strip().lower()
            collecting = any(token in heading for token in heading_tokens)
            continue
        if not collecting:
            continue
        candidate = _parse_option_line(line)
        if not candidate:
            continue
        candidate = re.split(r"\s[-:]\s", candidate, maxsplit=1)[0].strip()
        if len(candidate.split()) > 8:
            continue
        key = candidate.lower()
        if key in seen:
            continue
        seen.add(key)
        output.append(candidate)
        if len(output) >= limit:
            break
    return output


def _extract_inline_options(text: str, label_tokens: list[str], exclude_tokens: list[str], limit: int = 24) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    required = {token.lower() for token in label_tokens}
    excluded = {token.lower() for token in exclude_tokens}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        normalized = _parse_option_line(line)
        if not normalized:
            continue
        lowered = normalized.lower()
        if not any(token in lowered for token in required):
            continue
        if any(token in lowered for token in excluded):
            continue
        _, _, right = normalized.partition(":")
        source = right.strip() if right.strip() else normalized
        for piece in re.split(r"[,/;|]", source):
            candidate = re.sub(r"\(.*?\)", "", piece).strip(" -:.;\t")
            candidate = re.sub(r"\s{2,}", " ", candidate)
            if not candidate or len(candidate.split()) > 8:
                continue
            if candidate.lower() in required:
                continue
            key = candidate.lower()
            if key in seen:
                continue
            seen.add(key)
            output.append(candidate)
            if len(output) >= limit:
                return output
    return output


def _parse_option_line(line: str) -> str:
    candidate = line.strip()
    candidate = re.sub(r"^[-*\u2022]\s*", "", candidate)
    candidate = re.sub(r"^\d+[.)]\s*", "", candidate)
    candidate = candidate.strip("`*_ ").strip()
    if not candidate or candidate.startswith("#"):
        return ""
    return candidate


def _extract_procedure_points(text: str, limit: int = 8) -> list[str]:
    procedure_tokens = [
        "roll",
        "check",
        "test",
        "difficulty",
        "dc",
        "success",
        "failure",
        "action",
        "turn",
        "initiative",
        "damage",
        "healing",
    ]
    lines: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lowered = line.lower()
        if not any(token in lowered for token in procedure_tokens):
            continue
        normalized = _parse_option_line(line)
        if not normalized:
            continue
        key = normalized.lower()
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"- {normalized[:220]}")
        if len(lines) >= limit:
            break
    return lines


def _extract_edge_cases(text: str, limit: int = 8) -> list[str]:
    edge_tokens = [
        "unless",
        "except",
        "cannot",
        "can't",
        "only if",
        "must",
        "at least",
        "at most",
        "restriction",
        "edge case",
    ]
    lines: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lowered = line.lower()
        if not any(token in lowered for token in edge_tokens):
            continue
        normalized = _parse_option_line(line)
        if not normalized:
            continue
        key = normalized.lower()
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"- {normalized[:220]}")
        if len(lines) >= limit:
            break
    return lines


def summarize_module(text: str, title: str) -> str:
    paragraphs = [chunk.strip() for chunk in text.split("\n\n") if chunk.strip()]
    hooks = [f"- {paragraph.replace(chr(10), ' ')[:220]}" for paragraph in paragraphs[:8]]
    hook_text = "\n".join(hooks) if hooks else "- No module content extracted."
    return f"# Module Summary: {title}\n\n## Hooks And Excerpts\n{hook_text}\n"


def split_module_visibility(text: str) -> tuple[str, str]:
    public_paragraphs: list[str] = []
    gm_paragraphs: list[str] = []
    for paragraph in [chunk.strip() for chunk in text.split("\n\n") if chunk.strip()]:
        lowered = paragraph.lower()
        if any(token in lowered for token in ["hidden information", "secret", "gm only"]):
            gm_paragraphs.append(paragraph)
        else:
            public_paragraphs.append(paragraph)
    if not public_paragraphs:
        public_paragraphs = gm_paragraphs[:]
    return "\n\n".join(public_paragraphs), "\n\n".join(gm_paragraphs)


def extract_module_manifest(text: str, title: str) -> dict[str, object]:
    paragraphs = [chunk.strip() for chunk in text.split("\n\n") if chunk.strip()]
    manifest: dict[str, object] = {
        "title": title,
        "hooks": [],
        "locations": [],
        "room_keys": [],
        "npcs": [],
        "encounters": [],
        "treasures": [],
        "secrets": [],
        "revealables": [],
    }
    location_pattern = re.compile(r"\b(the|a|an)\s+([A-Z][A-Za-z' -]+)")
    room_key_pattern = re.compile(r"\b([A-Z]{1,2}\d{1,3}|[A-Z]-\d{1,3}|Room\s+\d+[A-Z]?)\b")
    for paragraph in paragraphs:
        lowered = paragraph.lower()
        summary = paragraph.replace("\n", " ")[:220]
        if any(term in lowered for term in ["hook", "seek", "wants", "must", "goal", "patron"]):
            manifest["hooks"].append(summary)
        if any(term in lowered for term in ["location", "chamber", "gallery", "cellar", "ridge", "observatory", "room"]):
            manifest["locations"].append(summary)
        if "npc" in lowered or any(term in lowered for term in ["captain", "brother", "guide", "smuggler", "patron"]):
            manifest["npcs"].append(summary)
        if any(term in lowered for term in ["encounter", "combat", "fight", "battle", "ambush", "trap", "boss"]):
            manifest["encounters"].append(summary)
        if any(term in lowered for term in ["treasure", "relic", "loot", "journal", "orrery"]):
            manifest["treasures"].append(summary)
        if any(term in lowered for term in ["hidden information", "secret", "quietly", "unrevealed", "gm only"]):
            manifest["secrets"].append(summary)
            manifest["revealables"].append(
                {
                    "kind": "secret",
                    "text": summary,
                    "triggers": [token for token in ["inspect", "search", "study", "relic", "journal", "light", "listen"] if token in lowered or token in summary.lower()],
                }
            )
        if any(term in lowered for term in ["gallery", "chamber", "cellar", "ridge", "observatory", "room"]):
            manifest["revealables"].append(
                {
                    "kind": "location",
                    "text": summary,
                    "triggers": [token for token in ["enter", "travel", "go", "search", "explore", "gallery", "chamber", "cellar", "observatory"] if token in lowered or token in summary.lower()],
                }
            )
        if any(term in lowered for term in ["captain", "brother", "guide", "smuggler", "patron"]):
            manifest["revealables"].append(
                {
                    "kind": "npc",
                    "text": summary,
                    "triggers": [token for token in ["talk", "ask", "parley", "captain", "brother", "smuggler"] if token in lowered or token in summary.lower()],
                }
            )
        if any(term in lowered for term in ["treasure", "relic", "loot", "journal", "orrery"]):
            manifest["revealables"].append(
                {
                    "kind": "treasure",
                    "text": summary,
                    "triggers": [token for token in ["relic", "journal", "take", "recover", "loot", "orrery", "search"] if token in lowered or token in summary.lower()],
                }
            )
        for _, candidate in location_pattern.findall(paragraph):
            if any(token in candidate.lower() for token in ["saint", "gallery", "chamber", "cellar", "observatory", "marsh"]):
                if candidate not in manifest["locations"]:
                    manifest["locations"].append(candidate)
        for room_key in room_key_pattern.findall(paragraph):
            normalized = room_key.strip()
            if normalized and normalized not in manifest["room_keys"]:
                manifest["room_keys"].append(normalized)
    for key in ["hooks", "locations", "room_keys", "npcs", "encounters", "treasures", "secrets"]:
        manifest[key] = list(dict.fromkeys(manifest[key]))[:8]
    unique_revealables = []
    seen_text = set()
    for item in manifest["revealables"]:
        text_value = item["text"]
        if text_value not in seen_text:
            unique_revealables.append(item)
            seen_text.add(text_value)
    manifest["revealables"] = unique_revealables[:12]
    return manifest


def build_chunks(text: str, source_type: str, title: str) -> list[dict[str, str | int]]:
    output = []
    visibility = "hidden" if source_type == "module_hidden" else "public"
    for idx, chunk in enumerate(chunk_text(text)):
        output.append(
            {
                "id": f"{source_type}:{title}:{idx}",
                "source_type": source_type,
                "title": title,
                "chunk_index": idx,
                "visibility": visibility,
                "text": chunk,
            }
        )
    return output

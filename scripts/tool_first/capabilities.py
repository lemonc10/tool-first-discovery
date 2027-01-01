from __future__ import annotations

import json
from pathlib import Path
import re

REGISTRY_PATH = Path(__file__).resolve().parent.parent / "registry.json"


def load_registry():
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8-sig"))


def normalize_available(raw):
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError("Available capabilities must be a JSON list")
    available = set()
    for item in raw:
        if isinstance(item, str):
            available.add(item)
        elif isinstance(item, dict):
            if item.get("capabilities"):
                available.update(item["capabilities"])
            elif item.get("id"):
                available.add(item["id"])
    return available


def detect(task, available=None, attachments=(), urls=(), context="", required=()):
    registry = load_registry()
    text = " ".join((task, context, *map(str, attachments), *urls)).casefold()
    scores = {}
    reasons = {}
    for category in registry["categories"]:
        signals = [word for word in category["signals"] if word.casefold() in text]
        if signals:
            scores[category["id"]] = len(signals)
            reasons[category["id"]] = signals
    if urls or re.search(r"https?://[^\s<>]+", text):
        scores["page_read"] = max(1, scores.get("page_read", 0))
        reasons.setdefault("page_read", []).append("url_input")
    if attachments:
        scores["local_files"] = max(1, scores.get("local_files", 0))
        reasons.setdefault("local_files", []).append("attachment_input")
    for capability in required:
        scores[capability] = max(1, scores.get(capability, 0))
        reasons.setdefault(capability, []).append("explicit_requirement")
    categories = {category["id"]: category for category in registry["categories"]}
    rows = []
    for capability in sorted(scores, key=lambda item: (-scores[item], item)):
        category = categories.get(capability, {})
        state = "待确认" if available is None else "已具备" if capability in available else "缺口"
        rows.append({"id": capability, "label": category.get("label", capability), "state": state,
                     "score": scores[capability], "evidence": reasons[capability],
                     "discover": category.get("discover", [])})
    gaps = [row for row in rows if row["state"] == "缺口"]
    pending = [row for row in rows if row["state"] == "待确认"]
    decision = "NEEDS_ASSESSMENT" if not rows else "DISCOVER_AND_LOAD" if gaps or pending else "READY"
    return {"task": task, "required_capabilities": rows, "gaps": gaps,
            "pending_confirmation": pending, "decision": decision}

"""
JSON Utilities
===============

Robust JSON parsing for LLM responses, supporting nested braces
and various formatting styles.
"""

import re
import json
import logging
from typing import Dict, Optional, Any, List

logger = logging.getLogger(__name__)


def extract_json_from_text(text: str) -> Optional[Dict[str, Any]]:
    """
    Extract a JSON object from text.

    Supports:
    - Direct JSON
    - JSON inside code blocks (```json ... ```)
    - Nested brace JSON
    - Multiple JSON objects (returns first)

    Returns:
        Parsed dict, or None on failure.
    """
    if not text:
        return None

    # Strategy 1: direct parse
    try:
        result = json.loads(text.strip())
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass

    # Strategy 2: code block extraction
    match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text)
    if match:
        try:
            result = json.loads(match.group(1))
            if isinstance(result, dict):
                return result
        except json.JSONDecodeError:
            pass

    # Strategy 3: bracket-matching nested JSON
    result = _extract_nested_json(text)
    if result:
        return result

    # Strategy 4: first { ... last }
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            result = json.loads(text[start: end + 1])
            if isinstance(result, dict):
                return result
        except json.JSONDecodeError:
            pass

    # Strategy 5: regex flat JSON
    result = _find_json_by_regex(text)
    if result:
        return result

    logger.warning("Could not extract JSON from text")
    return None


def _extract_nested_json(text: str) -> Optional[Dict[str, Any]]:
    """Use bracket matching to extract nested JSON."""
    for start, char in enumerate(text):
        if char != "{":
            continue

        depth = 0
        end = -1
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break

        if end != -1:
            try:
                result = json.loads(text[start: end + 1])
                if isinstance(result, dict):
                    return result
            except json.JSONDecodeError:
                continue

    return None


def _find_json_by_regex(text: str) -> Optional[Dict[str, Any]]:
    """Find flat JSON objects via regex (no nesting)."""
    pattern = r"\{[^{}]*\}"
    for match in re.findall(pattern, text):
        try:
            result = json.loads(match)
            if isinstance(result, dict) and result:
                return result
        except json.JSONDecodeError:
            continue
    return None


def parse_evaluation_response(response: str) -> Dict[str, Any]:
    """Parse model scores without turning invalid replies into usable grades."""
    result = extract_json_from_text(response)
    if not result or "overall_score" not in result or result.get("error"):
        raise ValueError("No overall score in evaluation response")

    for field in ("overall_score", "technical_score", "relevance_score",
                  "aesthetic_score", "utility_score"):
        if field not in result:
            continue
        score = result[field]
        if isinstance(score, str):
            score = float(score)
        if type(score) not in (int, float) or not 0 <= score <= 10:
            raise ValueError(f"Invalid {field} in evaluation response")
        result[field] = score
    result.setdefault("comments", "")
    result.setdefault("image_content", "")
    return result


def parse_keywords_response(response: str) -> List[str]:
    """
    Parse keyword list from an LLM response.

    Handles JSON arrays, numbered lists, and bullet lists.
    """
    # Try JSON array
    try:
        result = json.loads(response.strip())
        if isinstance(result, list):
            return [str(kw).strip() for kw in result if kw]
    except json.JSONDecodeError:
        pass

    # Line-by-line extraction
    keywords: List[str] = []
    for line in response.strip().split("\n"):
        line = line.strip()
        if not line or line.startswith("Here") or line.startswith("Based"):
            continue
        # Remove numbering
        line = re.sub(r"^\d+[.)]\s*", "", line)
        # Remove bullet markers
        line = line.strip("- *•")
        # Remove quotes
        line = line.strip("\"'")
        if line and len(line) > 1:
            keywords.append(line)

    return keywords


def safe_json_loads(json_str: str, default: Any = None) -> Any:
    """Parse JSON, returning default on failure."""
    try:
        return json.loads(json_str)
    except (json.JSONDecodeError, TypeError, ValueError):
        return default


def safe_json_dumps(
    obj: Any, ensure_ascii: bool = False, indent: int = None,
) -> str:
    """Serialise to JSON, returning '{}' on failure."""
    try:
        return json.dumps(obj, ensure_ascii=ensure_ascii, indent=indent)
    except (TypeError, ValueError):
        return "{}"

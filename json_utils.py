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


def parse_evaluation_response(
    response: str, default_scores: Dict = None,
) -> Dict[str, Any]:
    """
    Parse an LLM evaluation response into a structured dict.

    Args:
        response: Raw LLM text response.
        default_scores: Default score values if parsing fails.

    Returns:
        Dict with score fields, comments, and image_content.
    """
    if default_scores is None:
        default_scores = {
            "technical_score": 5.0,
            "relevance_score": 5.0,
            "aesthetic_score": 5.0,
            "utility_score": 5.0,
            "overall_score": 5.0,
        }

    result = extract_json_from_text(response)
    if result is None:
        logger.warning("Cannot parse evaluation response, using defaults")
        return {
            **default_scores,
            "comments": "Cannot parse JSON response",
            "image_content": "Unable to identify",
        }

    # Ensure all score fields exist and are numeric
    for field, default_val in default_scores.items():
        if field not in result:
            result[field] = default_val
        elif not isinstance(result[field], (int, float)):
            try:
                result[field] = float(result[field])
            except (ValueError, TypeError):
                result[field] = default_val

    # Clamp scores to [0, 10]
    for field in default_scores:
        if field in result:
            result[field] = max(0, min(10, result[field]))

    # Compute overall if missing or zero
    if result.get("overall_score", 0) == 0:
        scores = [
            result.get("technical_score", 5.0),
            result.get("relevance_score", 5.0),
            result.get("aesthetic_score", 5.0),
            result.get("utility_score", 5.0),
        ]
        result["overall_score"] = sum(scores) / len(scores)

    # Ensure string fields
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

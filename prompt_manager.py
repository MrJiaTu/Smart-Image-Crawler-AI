"""
Prompt Manager
==============

Central store for all LLM prompt templates.

On first run the program auto-generates `prompts.json` (project root)
from the built-in defaults below, so every prompt is visible and
editable in one place.  User edits are preserved; newly added built-in
templates are merged into the existing file automatically.

Template placeholders use `$variable` syntax (string.Template), which
is safe for prompts containing JSON braces.  Render via:

    from prompt_manager import prompt_manager
    text = prompt_manager.render("image_evaluation_vision", filename=...)
"""

import json
import logging
import re
from pathlib import Path
from string import Template
from typing import Dict

logger = logging.getLogger(__name__)

PROMPTS_FILE = Path("prompts.json")


# ------------------------------------------------------------------ #
#  Built-in default templates                                          #
# ------------------------------------------------------------------ #
# Each entry: {"description": what/when it is used,
#              "template": prompt text with $placeholders}

DEFAULT_PROMPTS: Dict[str, Dict[str, str]] = {
    "image_evaluation_vision": {
        "description": (
            "Vision model image quality review. Placeholders: $filename, "
            "$file_size_kb, $size_info, $search_keyword_display, "
            "$category_info, $requirement_info, $ref_note, $category_label"
        ),
        "template": (
            "Please carefully examine this image and "
            "provide a quality assessment.\n\n"
            "Filename: $filename\n"
            "File size: $file_size_kb KB\n"
            "$size_info\n"
            "Search keyword: $search_keyword_display"
            "$category_info$requirement_info$ref_note\n\n"
            "Rate each dimension 0-10:\n"
            "1. Technical quality: sharpness, resolution, "
            "exposure, composition\n"
            "2. Content relevance: does the image satisfy the "
            "requirement standard above, and match keyword "
            "'$search_keyword_display' and category "
            "'$category_label'?\n"
            "3. Aesthetics: visual appeal, color harmony, "
            "artistry\n"
            "4. Utility: usable for commercial, design, "
            "or presentation purposes\n\n"
            "Return strictly this JSON format:\n"
            "```json\n"
            "{\n"
            '  "technical_score": score,\n'
            '  "relevance_score": score,\n'
            '  "aesthetic_score": score,\n'
            '  "utility_score": score,\n'
            '  "overall_score": total,\n'
            '  "comments": "brief comment",\n'
            '  "image_content": "describe what you see",\n'
            '  "category_match": "yes/no/partial"\n'
            "}\n"
            "```"
        ),
    },
    "image_evaluation_text": {
        "description": (
            "Text-only model image evaluation (metadata based). "
            "Placeholders: $filename, $file_size_kb, "
            "$search_keyword_display, $category_info, $requirement_info, "
            "$category_label"
        ),
        "template": (
            "Please evaluate image quality based on the following info:\n\n"
            "Filename: $filename\n"
            "File size: $file_size_kb KB\n"
            "Search keyword: $search_keyword_display"
            "$category_info$requirement_info\n\n"
            "Rate each dimension 0-10:\n"
            "1. Technical quality: estimate from file size\n"
            "2. Content relevance: does the filename suggest a match?\n"
            "3. Aesthetics: cannot assess directly, give medium score\n"
            "4. Utility: cannot assess directly, give medium score\n\n"
            "Return strictly this JSON format:\n"
            "```json\n"
            "{\n"
            '  "technical_score": score,\n'
            '  "relevance_score": score,\n'
            '  "aesthetic_score": score,\n'
            '  "utility_score": score,\n'
            '  "overall_score": total,\n'
            '  "comments": "comment"\n'
            "}\n"
            "```"
        ),
    },
    "keyword_expansion": {
        "description": (
            "LLM keyword expansion from seed keywords. Placeholders: "
            "$num_keywords, $keywords_str, $context_text"
        ),
        "template": (
            "You are an image search keyword expert. Based on the following "
            "seed keywords and context, generate $num_keywords relevant "
            "search keywords.\n\n"
            "Seed keywords: $keywords_str\n\n"
            "Context: $context_text\n\n"
            "Requirements:\n"
            "1. Keywords should be related but more specific or diverse\n"
            "2. Consider different angles, scenes, styles, emotions\n"
            "3. Keywords should be English, suitable for image search engines\n"
            "4. Each keyword should be concise and clear\n\n"
            "Return one keyword per line, no extra text.\n\n"
            "Expanded keywords:"
        ),
    },
    "reference_image_analysis": {
        "description": (
            "Vision analysis of requirement-doc reference images "
            "(docs directory). No placeholders."
        ),
        "template": (
            "You are a professional image search requirement analyst. "
            "Carefully examine this reference image and produce an analysis "
            "that will be used to search for similar stock images.\n\n"
            "Describe:\n"
            "1. Main subjects and objects\n"
            "2. Scene / environment\n"
            "3. Style, lighting, color tone, composition\n"
            "4. Mood / atmosphere\n\n"
            "Then list 5-8 concise English search keywords suitable for "
            "Unsplash and Pexels.\n\n"
            "Return strictly this JSON format:\n"
            "```json\n"
            "{\n"
            '  "description": "what the image shows",\n'
            '  "style": "visual style, lighting, color tone, composition",\n'
            '  "keywords": ["keyword1", "keyword2"]\n'
            "}\n"
            "```"
        ),
    },
    "document_requirements_parsing": {
        "description": (
            "Extract categories/keywords and a review-standard description "
            "from requirement documents. "
            "Placeholders: $document_content, $image_note"
        ),
        "template": (
            "You are a professional image search requirements analyst. "
            "Read the requirement document below and extract keywords for "
            "image search.\n\n"
            "## Document content:\n$document_content\n\n"
            "## Tasks:\n"
            "1. Identify the specific categories mentioned in the document requirements\n"
            "2. Extract the exact category names as they appear in the document\n"
            "3. Convert category names to underscore format for directory names (e.g., 'Portrait Photography' -> 'Portrait_Photography')\n"
            "4. Extract English keywords suitable for Unsplash and Pexels search\n"
            "5. Translate Chinese requirements into English search keywords\n"
            "6. Generate multiple related keywords per category for diverse results\n"
            "7. Combine the document text and the reference-image visual analysis to summarise "
            "the image review standard of this requirement in natural language "
            "(the requirement_description field)\n\n"
            "## Output format (strict JSON):\n"
            "```json\n"
            "{\n"
            '  "keywords": ["keyword1", "keyword2", ...],\n'
            '  "categories": {\n'
            '    "Portrait_Photography": ["portrait", "people", "face", "headshot", "personal"],\n'
            '    "Landscape_Photography": ["landscape", "scenery", "outdoor", "environment", "natural_view"],\n'
            '    "Nature_Photography": ["nature", "wildlife", "plants", "animals", "natural"]\n'
            "  },\n"
            '  "requirements": {\n'
            '    "total_images": null,\n'
            '    "per_category": null,\n'
            '    "min_resolution": "1920x1080"\n'
            "  },\n"
            '  "requirement_description": "natural-language description of the core image requirements, usable directly as the image review standard"\n'
            "}\n"
            "```\n\n"
            "## Important:\n"
            "- Category keys MUST match the exact names mentioned in the document requirements but converted to underscore format\n"
            "- Category keys will be used as directory names, so convert spaces to underscores (e.g., 'Portrait Photography' -> 'Portrait_Photography')\n"
            "- Keywords must be English, suitable for image search engines\n"
            "- Each keyword should be specific and clear\n"
            "- Generate 5-10 keywords per category\n"
            "- Keywords should be diverse, covering different angles\n"
            "- Only extract explicit positive integer counts into 'requirements'. Use null for missing counts and never guess\n"
            "- requirement_description MUST be a complete natural-language description: per category, summarise subjects, scene, "
            "people position relations, subject prominence, style and other core requirements, plus global constraints "
            "(e.g. resolution); it is used directly as the review standard for downloaded images, "
            "so do NOT write it as a keyword-extraction instruction\n"
            "$image_note\n"
            "Analyse and return JSON:"
        ),
    },
    "directive_parsing": {
        "description": (
            "Convert live-console natural-language instructions into "
            "structured actions. Placeholders: $cat_lines, $current_kws, "
            "$criteria, $user_instruction"
        ),
        "template": (
            "You are the control interpreter of an image crawling system. "
            "Convert the user's natural-language instruction into structured "
            "actions.\n\n"
            "Current system state:\n"
            "Categories and their keywords:\n$cat_lines\n"
            "Current keywords: $current_kws\n"
            "Current review criteria: $criteria\n\n"
            "Available action types:\n"
            '- {"type": "add_keywords", "category": "<existing or new category>", '
            '"keywords": ["kw1", "kw2"]}\n'
            '- {"type": "remove_keywords", "keywords": ["kw1"]}\n'
            '- {"type": "add_category", "name": "<category>", '
            '"keywords": ["kw1", "kw2"]}\n'
            '- {"type": "remove_category", "name": "<category>"}\n'
            '- {"type": "update_criteria", "criteria": "<full new review '
            'criteria text>"}\n'
            '- {"type": "set_target", "category": "<category>", "count": 100}\n'
            '- {"type": "mark_as_references", "filenames": ["12345.jpg"]} '
            '(mark downloaded images as approved references for evaluation)\n'
            '- {"type": "set_review_scope", "scope": "all"} '
            '(one-shot full review of ALL downloaded images)\n'
            '- {"type": "set_review_scope", "scope": "sample"} '
            '(back to sampling review by config SAMPLE_RATIO)\n'
            '- {"type": "pause_review_category", "name": "<category>"} '
            '(pause quality review for a category: skip its images during '
            'review, downloads are not affected)\n'
            '- {"type": "resume_review_category", "name": "<category>"} '
            '(resume quality review for a category)\n'
            '- {"type": "stop"} / {"type": "pause"} / {"type": "resume"}\n\n'
            "Rules:\n"
            "1. Search keywords MUST be English (image platforms are English).\n"
            "2. For update_criteria, rewrite the FULL criteria text by merging "
            "the user's change into the current criteria.\n"
            "3. If the instruction matches no action type, return an empty actions list.\n"
            "4. Requests like 全部审核/全量审核/审核所有图片 map to "
            'set_review_scope scope="all"; 恢复抽样/按占比审核 maps to '
            'scope="sample".\n'
            "5. Output ONLY a JSON object, no extra text:\n"
            '{"actions": [...], "summary": "<one-line Chinese summary>"}\n\n'
            "User instruction: $user_instruction"
        ),
    },
}


# ------------------------------------------------------------------ #
#  Manager                                                             #
# ------------------------------------------------------------------ #

class PromptManager:
    """Loads prompt templates from prompts.json; auto-generates the file."""

    def __init__(self, prompts_file: Path = PROMPTS_FILE):
        self.prompts_file = prompts_file
        self._templates: Dict[str, Dict[str, str]] = {}
        self._load()

    # ---- persistence ------------------------------------------------ #

    def _load(self):
        """Load templates; generate or merge the file when needed."""
        if not self.prompts_file.exists():
            self._templates = dict(DEFAULT_PROMPTS)
            self._write_file()
            logger.info("Generated prompt template file: %s",
                        self.prompts_file)
            return

        try:
            with open(self.prompts_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            logger.error(
                "Prompt file %s is unreadable (%s), using built-in "
                "defaults (file NOT overwritten)", self.prompts_file, e
            )
            self._templates = dict(DEFAULT_PROMPTS)
            return

        if not isinstance(data, dict):
            logger.error("Prompt file %s has invalid structure, using "
                         "built-in defaults", self.prompts_file)
            self._templates = dict(DEFAULT_PROMPTS)
            return

        self._templates = data

        # Merge new built-in templates into an existing user-edited file
        missing = [
            name for name in DEFAULT_PROMPTS if name not in self._templates
        ]
        if missing:
            for name in missing:
                self._templates[name] = DEFAULT_PROMPTS[name]
            self._write_file()
            logger.info("Added %d new prompt template(s) to %s: %s",
                        len(missing), self.prompts_file, ", ".join(missing))

    def _write_file(self):
        """Write current templates to disk (atomic replace)."""
        try:
            tmp_file = self.prompts_file.with_suffix(".tmp")
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(self._templates, f, ensure_ascii=False, indent=2)
            tmp_file.replace(self.prompts_file)
        except Exception as e:
            logger.error("Failed to write prompt file %s: %s",
                         self.prompts_file, e)

    # ---- rendering --------------------------------------------------- #

    def get_template(self, name: str) -> str:
        """Return the raw template text for a prompt name."""
        entry = self._templates.get(name)
        if isinstance(entry, dict) and entry.get("template"):
            return entry["template"]
        # Unknown/corrupted entry: fall back to built-in default
        fallback = DEFAULT_PROMPTS.get(name, {}).get("template", "")
        if not fallback:
            logger.error("Prompt template not found: %s", name)
        return fallback

    def render(self, name: str, **variables) -> str:
        """Render a prompt template by substituting $placeholders."""
        template_text = self.get_template(name)
        rendered = Template(template_text).safe_substitute(**variables)

        leftover = re.findall(r"\$(\w+)", rendered)
        leftover = [v for v in leftover if v not in variables]
        if leftover:
            logger.warning("Prompt '%s' has unfilled placeholders: %s",
                           name, ", ".join(sorted(set(leftover))))
        return rendered


# Module-level singleton
prompt_manager = PromptManager()

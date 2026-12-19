"""
Live Directive
===============

Parses natural-language human instructions into structured actions via
LLM, and applies those actions to the running crawler state.

Action types:
    add_keywords      {category, keywords[]}
    remove_keywords   {keywords[]}
    add_category      {name, keywords[]}
    remove_category   {name}
    update_criteria   {criteria}
    set_target        {category, count}
    mark_as_references {filenames[]}  (downloaded images -> reference pool)
    set_review_scope  {scope}  ("all" = one-shot full review / "sample" = ratio sampling)
    set_review_category {category}  (one-shot review of that category directory only)
    pause_category    {name}  (pause downloads for a category, takes effect immediately)
    resume_category   {name}  (resume downloads for a category)
    pause_review_category  {name}  (pause quality review for a category)
    resume_review_category {name}  (resume quality review for a category)
    stop / pause / resume
"""

import logging
from datetime import datetime
from typing import Dict, List, Tuple

from config import CONFIG
from llm_client import model_router
from json_utils import extract_json_from_text
from prompt_manager import prompt_manager

logger = logging.getLogger(__name__)


# Actions that can be applied instantly between keywords (cheap & safe);
# the rest are deferred to the next iteration boundary.
FAST_ACTION_TYPES = {
    "update_criteria", "stop", "pause", "resume", "set_review_scope",
    "set_review_category", "pause_category", "resume_category",
    "pause_review_category", "resume_review_category",
}

VALID_ACTION_TYPES = FAST_ACTION_TYPES | {
    "add_keywords", "remove_keywords",
    "add_category", "remove_category", "set_target",
    "mark_as_references",
}

VALID_REVIEW_SCOPES = {"all", "sample"}


# ------------------------------------------------------------------ #
#  Parsing                                                             #
# ------------------------------------------------------------------ #

def _build_directive_prompt(text: str, context: Dict) -> str:
    """Build the LLM prompt that converts text into structured actions."""
    categories = context.get("categories", {})
    paused = set(context.get("paused_categories", []))
    review_paused = set(context.get("paused_review_categories", []))
    cat_lines = "\n".join(
        f"- {cat}"
        f"{' (download paused)' if cat in paused else ''}"
        f"{' (review paused)' if cat in review_paused else ''}: "
        f"{', '.join(kws[:5])}"
        for cat, kws in list(categories.items())[:20]
    ) or "(none)"
    current_kws = ", ".join(context.get("current_keywords", [])[:15]) or "(none)"
    criteria = (context.get("criteria") or "(none)")[:300]

    return prompt_manager.render(
        "directive_parsing",
        cat_lines=cat_lines,
        current_kws=current_kws,
        criteria=criteria,
        user_instruction=text,
    )


def _validate_actions(parsed: Dict) -> List[Dict]:
    """Filter parsed actions down to well-formed valid ones."""
    if not isinstance(parsed, dict):
        return []

    actions = parsed.get("actions")
    if not isinstance(actions, list):
        return []

    valid: List[Dict] = []
    for action in actions:
        if not isinstance(action, dict):
            continue
        action_type = action.get("type")
        if action_type not in VALID_ACTION_TYPES:
            continue

        if action_type in ("add_keywords", "add_category"):
            keywords = action.get("keywords")
            name = action.get("category") or action.get("name")
            if not name or not isinstance(keywords, list) or not keywords:
                continue
            action["keywords"] = [str(k).strip() for k in keywords if str(k).strip()]
            if not action["keywords"]:
                continue
        elif action_type == "remove_keywords":
            keywords = action.get("keywords")
            if not isinstance(keywords, list) or not keywords:
                continue
            action["keywords"] = [str(k).strip() for k in keywords if str(k).strip()]
        elif action_type in ("remove_category", "pause_category",
                              "resume_category", "pause_review_category",
                              "resume_review_category"):
            if not action.get("name"):
                continue
        elif action_type == "set_review_category":
            if not str(action.get("category", "")).strip():
                continue
        elif action_type == "update_criteria":
            if not str(action.get("criteria", "")).strip():
                continue
        elif action_type == "set_target":
            try:
                action["count"] = int(action.get("count", 0))
            except (TypeError, ValueError):
                continue
            if not action.get("category") or action["count"] <= 0:
                continue
        elif action_type == "mark_as_references":
            filenames = action.get("filenames")
            if not isinstance(filenames, list) or not filenames:
                continue
            action["filenames"] = [
                str(f).strip() for f in filenames if str(f).strip()
            ]
            if not action["filenames"]:
                continue
        elif action_type == "set_review_scope":
            if action.get("scope") not in VALID_REVIEW_SCOPES:
                continue

        valid.append(action)

    return valid


def control_action(text: str) -> str | None:
    """Recognise exact control commands without requiring a model."""
    command = text.strip().casefold().rstrip("。.!！")
    controls = {
        "暂停": "pause", "暂停下载": "pause", "pause": "pause",
        "恢复": "resume", "恢复下载": "resume", "继续": "resume", "resume": "resume",
        "停止": "stop", "停止下载": "stop", "停止任务": "stop", "stop": "stop",
    }
    return controls.get(command)


def parse_directive(text: str, context: Dict) -> Dict:
    """Handle task controls locally and never turn a failed parse into a rule."""
    command = control_action(text)
    if command:
        return {"actions": [{"type": command}], "summary": command}

    fallback = {"actions": [], "summary": "无法解析指令，未修改任务"}
    try:
        clients = model_router.route_text()
        if not clients:
            logger.warning("[LiveDirective] No text model available, ignoring instruction")
            return fallback
        prompt = _build_directive_prompt(text, context)
        response = clients[0].generate_text(prompt)
        parsed = extract_json_from_text(response)
        actions = _validate_actions(parsed or {})
        if not actions:
            logger.warning("[LiveDirective] No valid actions parsed, "
                           "using fallback")
            return fallback

        summary = (parsed or {}).get("summary") or f"已解析 {len(actions)} 个动作"
        return {"actions": actions, "summary": str(summary)}

    except Exception as e:
        logger.warning("[LiveDirective] Parse failed: %s, using fallback", e)
        return fallback


# ------------------------------------------------------------------ #
#  Applying                                                            #
# ------------------------------------------------------------------ #

class DirectiveApplier:
    """Applies structured actions to the running crawler state."""

    def __init__(self, crawler):
        """
        Args:
            crawler: SmartImageCrawler instance (duck-typed to avoid
                circular imports).
        """
        self.crawler = crawler

    def apply(
        self, actions: List[Dict], fast_only: bool = False,
    ) -> Tuple[List[str], List[Dict]]:
        """
        Apply actions to crawler state.

        Args:
            actions: Structured action list.
            fast_only: When True (keyword-gap checkpoint), only cheap
                actions are applied; the rest are returned as deferred.

        Returns:
            (applied_descriptions, deferred_actions)
        """
        applied: List[str] = []
        deferred: List[Dict] = []

        for action in actions:
            action_type = action.get("type")

            if fast_only and action_type not in FAST_ACTION_TYPES:
                deferred.append(action)
                continue

            handler = getattr(self, f"_apply_{action_type}", None)
            if handler is None:
                continue
            try:
                desc = handler(action)
                if desc:
                    applied.append(desc)
            except Exception as e:
                logger.error("[LiveDirective] Failed to apply %s: %s",
                             action_type, e)

        if applied:
            log = getattr(self.crawler, "live_directive_log", None)
            if isinstance(log, list):
                log.append({
                    "applied_at": datetime.now().isoformat(),
                    "actions": applied,
                })
            logger.info("[LiveDirective] Applied %d action(s): %s",
                        len(applied), "; ".join(applied))

        return applied, deferred

    # ---- individual action handlers ------------------------------- #

    def _apply_add_keywords(self, action: Dict) -> str:
        crawler = self.crawler
        category = action["category"]
        keywords = action["keywords"]

        crawler.categories.setdefault(category, [])
        for kw in keywords:
            if kw not in crawler.categories[category]:
                crawler.categories[category].append(kw)
            crawler.keyword_manager.keyword_to_category[kw.lower()] = category
            # Re-enabling: clear any poor mark the keyword may have in the knowledge base
            crawler.knowledge_base.remove_keyword(kw)
            if kw not in crawler._current_keywords:
                crawler._current_keywords.append(kw)

        if hasattr(crawler.keyword_manager, "categories"):
            crawler.keyword_manager.categories = crawler.categories
        if category not in crawler.progress_manager.category_download_counts:
            crawler.progress_manager.category_download_counts[category] = {
                "total": 0, "keywords": {},
            }
        return f"新增关键词 {keywords} -> {category}"

    def _apply_remove_keywords(self, action: Dict) -> str:
        crawler = self.crawler
        keywords = action["keywords"]
        for kw in keywords:
            crawler.knowledge_base.mark_keyword_effectiveness(kw, "poor")
            if kw in crawler._current_keywords:
                crawler._current_keywords.remove(kw)
        return f"移除关键词(标记poor) {keywords}"

    def _apply_add_category(self, action: Dict) -> str:
        return self._apply_add_keywords({
            "category": action["name"], "keywords": action["keywords"],
        })

    def _resolve_category_name(self, name: str) -> str:
        """Map a user-supplied category name to the canonical one."""
        for cat in self.crawler.categories:
            if cat.lower() == str(name).lower():
                return cat
        return name

    def _apply_remove_category(self, action: Dict) -> str:
        crawler = self.crawler
        name = action["name"]
        removed_kws = crawler.categories.pop(name, [])
        crawler.progress_manager.category_download_counts.pop(name, None)
        crawler.progress_manager.target_overrides.pop(name, None)
        crawler.progress_manager.paused_categories.discard(name)
        crawler.progress_manager.paused_review_categories.discard(name)
        for kw in removed_kws:
            crawler.knowledge_base.mark_keyword_effectiveness(kw, "poor")
            if kw in crawler._current_keywords:
                crawler._current_keywords.remove(kw)
        if hasattr(crawler.keyword_manager, "categories"):
            crawler.keyword_manager.categories = crawler.categories
        return f"删除分类 {name} (含 {len(removed_kws)} 个关键词)"

    def _apply_update_criteria(self, action: Dict) -> str:
        self.crawler.evaluator.set_requirement_criteria(
            action["criteria"], source="live_console"
        )
        preview = action["criteria"].strip()[:60]
        return f"更新审核标准: {preview}..."

    def _apply_set_target(self, action: Dict) -> str:
        category = self._resolve_category_name(action["category"])
        if category not in self.crawler.categories:
            return f"未找到分类 {category}，目标未修改"
        count = action["count"]
        self.crawler.progress_manager.target_overrides[category] = count
        return f"设置分类目标 {category} = {count}"

    def _apply_mark_as_references(self, action: Dict) -> str:
        crawler = self.crawler
        pool = getattr(crawler, "reference_pool", None)
        if pool is None:
            logger.warning("[LiveDirective] Reference pool not available")
            return ""

        # Locate downloaded images by filename (case-insensitive)
        images = crawler.evaluator.get_downloaded_images()
        by_name = {p.name.lower(): p for p in images}

        added = 0
        for filename in action["filenames"]:
            image_path = by_name.get(filename.lower())
            if image_path is None:
                logger.warning("[LiveDirective] Image not found: %s", filename)
                continue
            category = crawler.keyword_manager.keyword_to_category.get(
                image_path.parent.name.lower(), image_path.parent.name
            )
            if pool.add_reference(str(image_path), category=category):
                added += 1

        return f"已标记 {added} 张参考图" if added else ""

    def _apply_set_review_scope(self, action: Dict) -> str:
        scope = action["scope"]
        if scope == "all" and not CONFIG.enable_full_review:
            return ("全量审核已拒绝：config.env 中 ENABLE_FULL_REVIEW=false，"
                    "仅允许按 SAMPLE_RATIO 抽样审核")
        self.crawler.review_scope = scope
        if scope == "all":
            return "已切换为全部审核：将一次性审核所有已下载图片（完成后自动恢复抽样）"
        return "已切换为抽样审核：按 config.env SAMPLE_RATIO 占比审核"

    def _apply_set_review_category(self, action: Dict) -> str:
        # Targeted category review reuses the "one-shot full review" path,
        # so it is gated by the same ENABLE_FULL_REVIEW switch
        if not CONFIG.enable_full_review:
            return ("分类全量审核已拒绝：config.env 中 ENABLE_FULL_REVIEW=false，"
                    "仅允许按 SAMPLE_RATIO 抽样审核")
        category = self._resolve_category_name(action["category"])
        # Targeted category review reuses the "one-shot full review" path,
        # narrowing the scope to that category directory only
        self.crawler.review_category = category
        self.crawler.review_scope = "all"
        return (f"已切换为仅审核分类 {category}：将一次性审核该目录下所有图片"
                f"（完成后自动恢复抽样）")

    def _apply_pause_category(self, action: Dict) -> str:
        name = self._resolve_category_name(action["name"])
        self.crawler.progress_manager.paused_categories.add(name)
        return f"已暂停分类 {name} 的下载（逐关键词即时生效，可随时恢复）"

    def _apply_resume_category(self, action: Dict) -> str:
        name = self._resolve_category_name(action["name"])
        self.crawler.progress_manager.paused_categories.discard(name)
        return f"已恢复分类 {name} 的下载"

    def _apply_pause_review_category(self, action: Dict) -> str:
        name = self._resolve_category_name(action["name"])
        self.crawler.progress_manager.paused_review_categories.add(name)
        return (f"已暂停分类 {name} 的审核（抽样与全量审核均跳过该分类，"
                f"可随时恢复）")

    def _apply_resume_review_category(self, action: Dict) -> str:
        name = self._resolve_category_name(action["name"])
        self.crawler.progress_manager.paused_review_categories.discard(name)
        return f"已恢复分类 {name} 的审核"

    def _apply_stop(self, action: Dict) -> str:
        self.crawler._stop_requested = True
        self.crawler._pause_event.set()
        return "已请求停止"

    def _apply_pause(self, action: Dict) -> str:
        self.crawler._pause_event.clear()
        return "已暂停下载循环"

    def _apply_resume(self, action: Dict) -> str:
        self.crawler._pause_event.set()
        return "已恢复下载循环"


def create_directive_applier(crawler) -> DirectiveApplier:
    return DirectiveApplier(crawler)

"""
Document Parser (LLM-powered)
===============================

Uses an LLM to understand natural-language requirement documents
and intelligently extract image search keywords.

Supports two requirement sources in the docs directory:
1. Text documents (.txt / .md / .doc / .docx, docx via python-docx)
2. Reference images (.jpg/.jpeg/.png/.webp/.bmp/.gif) which are analysed
   by a vision model to derive visual requirements
   (reference-image driven mode).

Images embedded inside .docx documents are automatically extracted
into the docs directory and treated as reference images.
"""

import io
import json
import re
import base64
import logging
from datetime import datetime
from typing import List, Dict, Optional
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import CONFIG, LLM_CONFIG
from llm_client import LLMClientFactory, model_router
from prompt_manager import prompt_manager

logger = logging.getLogger(__name__)

# Max context length (characters), chosen based on common API limits
MAX_CONTEXT_LENGTH = 80000  # adjust as needed

# Max number of reference images processed per parse, keeping vision-call costs in check
MAX_REFERENCE_IMAGES = 10


class DocumentParser:
    """Parses requirement documents using an LLM for keyword extraction."""

    def __init__(self, docs_dir: str = "./docs"):
        self.docs_dir = Path(docs_dir)
        self.supported_text_extensions = {".txt", ".md"}
        self.supported_doc_extensions = {".doc", ".docx"}
        self.supported_extensions = (
            self.supported_text_extensions | self.supported_doc_extensions
        )
        self.supported_image_extensions = {
            ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif",
        }
        # Path of the latest requirement-understanding report, used by the external review gate
        self.last_report_path: Optional[Path] = None
        # Human requirement-understanding summary and vision analysis prefilled into the report,
        # used by the review gate for comparison / re-parsing
        self._last_understanding_summary: Optional[str] = None
        self._last_image_insights: str = ""
        # Review criteria prefilled into the report's "二、审核标准" section,
        # used to detect human edits of that section on review submission
        self._last_review_criteria: Optional[str] = None
        # Latest requirement-understanding description, used as the image review standard
        self.last_requirement_description: str = ""

    @property
    def llm_client(self):
        """Default parsing client (text-only routing, backward compatible)."""
        return self._get_parser_client(has_images=False)

    def _get_parser_client(self, has_images: bool):
        """Route parsing client: multimodal only when images are involved."""
        client = model_router.route_document_parsing(has_images)
        logger.info("Document parser using: %s",
                    client.__class__.__name__)
        return client

    # ------------------------------------------------------------------ #
    #  File reading                                                        #
    # ------------------------------------------------------------------ #

    def _read_text_file(self, file_path: Path) -> str:
        """Read plain text file content with encoding fallback."""
        for encoding in ("utf-8", "gbk", "latin-1"):
            try:
                with open(file_path, "r", encoding=encoding) as f:
                    return f.read()
            except (UnicodeDecodeError, Exception):
                continue
        raise ValueError(f"Cannot read file with any encoding: {file_path}")

    def _read_docx(self, file_path: Path) -> str:
        """Read .docx content (paragraphs + tables) via python-docx."""
        try:
            from docx import Document
        except ImportError:
            logger.warning(
                "python-docx not installed, cannot parse %s. "
                "Install: pip install python-docx", file_path.name
            )
            return ""

        try:
            document = Document(str(file_path))
            # First extract images embedded in the document into the same directory,
            # so the reference-image vision analysis can use them
            self._extract_docx_images(file_path, document)
            parts: List[str] = []
            for paragraph in document.paragraphs:
                text = paragraph.text.strip()
                if text:
                    parts.append(text)
            for table in document.tables:
                for row in table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    row_text = " | ".join(c for c in cells if c)
                    if row_text:
                        parts.append(row_text)
            return "\n".join(parts)
        except Exception as e:
            logger.warning("Failed to parse docx %s: %s", file_path.name, e)
            return ""

    def _extract_docx_images(self, file_path: Path, document) -> List[Path]:
        """
        Extract images embedded in a .docx into the docs directory.

        Saved as '<docx_stem>_img_<n><ext>' next to the document; already
        extracted files are skipped, so re-runs are idempotent.

        Returns:
            List of saved image paths.
        """
        saved: List[Path] = []
        try:
            image_parts = sorted(
                (
                    part for part in document.part.related_parts.values()
                    if part.content_type.startswith("image/")
                ),
                key=lambda p: str(p.partname),
            )
        except Exception as e:
            logger.warning("Cannot inspect embedded images in %s: %s",
                           file_path.name, e)
            return saved

        for idx, part in enumerate(image_parts, 1):
            ext = Path(str(part.partname)).suffix.lower()
            if ext not in self.supported_image_extensions:
                logger.info("Skip embedded image %s (unsupported format '%s')",
                            part.partname, ext)
                continue
            target = self.docs_dir / f"{file_path.stem}_img_{idx}{ext}"
            try:
                if not target.exists():
                    target.write_bytes(part.blob)
                    logger.info("Extracted embedded image from %s: %s",
                                file_path.name, target.name)
                saved.append(target)
            except Exception as e:
                logger.warning("Failed to save embedded image %s: %s",
                               part.partname, e)

        if saved:
            logger.info("Extracted %d embedded image(s) from %s",
                        len(saved), file_path.name)
        return saved

    def _read_file(self, file_path: Path) -> str:
        """Read file content, dispatching by extension."""
        suffix = file_path.suffix.lower()
        if suffix == ".docx":
            return self._read_docx(file_path)
        if suffix == ".doc":
            # Legacy .doc is an OLE binary format; only text-mode reading is attempted,
            # and its embedded images cannot be extracted automatically; convert to .docx instead
            logger.info("Legacy .doc format: embedded images cannot be "
                        "extracted, consider converting %s to .docx",
                        file_path.name)
        # .doc (legacy binary) and plain text files use text-mode reading
        return self._read_text_file(file_path)

    def _read_all_documents(self) -> str:
        """Read and concatenate all document contents."""
        all_content: List[str] = []
        for fp in sorted(self.docs_dir.iterdir()):
            if fp.is_file() and fp.suffix.lower() in self.supported_extensions:
                try:
                    content = self._read_file(fp)
                    if content.strip():
                        all_content.append(f"=== File: {fp.name} ===\n{content}")
                        logger.info("Read document: %s", fp.name)
                except Exception as e:
                    logger.warning("Failed to read %s: %s", fp.name, e)
        return "\n\n".join(all_content)

    def _collect_reference_images(self) -> List[Path]:
        """Collect reference image files from the docs directory."""
        images = [
            fp for fp in sorted(self.docs_dir.iterdir())
            if fp.is_file() and fp.suffix.lower() in self.supported_image_extensions
        ]
        if len(images) > MAX_REFERENCE_IMAGES:
            logger.warning(
                "Found %d reference images, only the first %d will be analysed",
                len(images), MAX_REFERENCE_IMAGES,
            )
            images = images[:MAX_REFERENCE_IMAGES]
        return images

    # ------------------------------------------------------------------ #
    #  Main parsing entry                                                  #
    # ------------------------------------------------------------------ #

    def parse_all_documents(self) -> Dict:
        """
        Parse all documents using the LLM.

        Text documents are read directly; reference images are analysed by
        a vision model and their insights are merged into the document
        content before LLM parsing.

        Returns:
            Dict with keys: 'keywords', 'categories', 'requirements'.
        """
        content = self._read_all_documents()
        image_insights = self._gather_image_insights()

        if image_insights:
            content = (
                f"{content}\n\n{image_insights}"
                if content.strip() else image_insights
            )

        if not content.strip():
            logger.warning("No document content found.")
            return {"keywords": [], "categories": {}, "requirements": {}}

        logger.info("Using LLM to understand document requirements...")
        result = self._parse_with_llm(
            content, has_image_analysis=bool(image_insights)
        )
        self._write_understanding_report(result, content, image_insights)
        return result

    # ------------------------------------------------------------------ #
    #  Reference image analysis (vision)                                   #
    # ------------------------------------------------------------------ #

    def _gather_image_insights(self) -> str:
        """Collect and analyse reference images, return merged insights."""
        images = self._collect_reference_images()
        if not images:
            return ""
        return self._analyze_reference_images(images)

    def _get_vision_candidates(self) -> List:
        """Return available multimodal clients via the model router."""
        return [
            client for client in model_router.route_vision()
            if hasattr(client, "chat_completion_with_image")
        ]

    @staticmethod
    def _get_image_media_type(image_path: Path) -> str:
        """Determine MIME type from file extension."""
        media_types = {
            ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".png": "image/png", ".gif": "image/gif",
            ".webp": "image/webp", ".bmp": "image/bmp",
        }
        return media_types.get(image_path.suffix.lower(), "image/jpeg")

    def _image_to_data_url(self, image_path: Path) -> str:
        """Convert image to a base64 data URL, resizing if needed."""
        max_pixels = CONFIG.ref_image_max_pixels
        try:
            from PIL import Image
            with Image.open(image_path) as img:
                width, height = img.size
                if max_pixels > 0 and max(width, height) > max_pixels:
                    ratio = max_pixels / max(width, height)
                    img = img.resize(
                        (int(width * ratio), int(height * ratio)),
                        Image.Resampling.LANCZOS,
                    )
                buffer = io.BytesIO()
                img.convert("RGB").save(buffer, format="JPEG", quality=85)
                image_data = buffer.getvalue()
        except ImportError:
            image_data = image_path.read_bytes()
        except Exception as e:
            logger.warning("Cannot preprocess %s: %s, using raw bytes",
                           image_path.name, e)
            image_data = image_path.read_bytes()

        encoded = base64.b64encode(image_data).decode("utf-8")
        return f"data:{self._get_image_media_type(image_path)};base64,{encoded}"

    def _analyze_reference_images(self, images: List[Path]) -> str:
        """Analyse reference images with a vision model, return text insights."""
        candidates = self._get_vision_candidates()
        if not candidates:
            logger.warning(
                "%d reference image(s) found but no multimodal model is "
                "available (start LM Studio with a vision model or configure "
                "a multimodal Doubao model), skipping image analysis",
                len(images)
            )
            return ""

        logger.info("Analysing %d reference image(s) with vision model...",
                    len(images))
        prompt = prompt_manager.render("reference_image_analysis")

        # Analyse reference images concurrently, reporting per-image progress
        # to avoid the appearance of a long unresponsive hang
        total = len(images)
        max_workers = max(1, CONFIG.ref_image_max_concurrent)
        logger.info("Concurrent vision analysis: max %d worker(s)", max_workers)

        insights: Dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    self._analyze_single_image, image_path, prompt, candidates
                ): image_path
                for image_path in images
            }
            done_count = 0
            for future in as_completed(futures):
                image_path = futures[future]
                done_count += 1
                try:
                    insights[str(image_path)] = future.result() or ""
                except Exception as e:
                    logger.warning("Vision analysis of %s crashed: %s",
                                   image_path.name, e)
                    insights[str(image_path)] = ""
                logger.info("[%d/%d] Reference image analysed: %s",
                            done_count, total, image_path.name)

        sections: List[str] = []
        for image_path in images:
            insight = insights.get(str(image_path), "")
            if insight:
                sections.append(f"=== Reference Image: {image_path.name} ===\n{insight}")

        if not sections:
            logger.warning("No reference image could be analysed")
            return ""

        logger.info("Reference image analysis done: %d/%d images",
                    len(sections), len(images))
        return (
            "=== Reference Image Analysis (from vision model) ===\n"
            + "\n\n".join(sections)
        )

    def _analyze_single_image(
        self, image_path: Path, prompt: str, candidates: List,
    ) -> str:
        """Analyse one reference image, trying each vision candidate."""
        try:
            data_url = self._image_to_data_url(image_path)
        except Exception as e:
            logger.warning("Cannot encode %s: %s", image_path.name, e)
            return ""

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ]

        for client in candidates:
            try:
                # The output is only a small JSON (description/style/keywords); cap tokens
                # to avoid long generation by reasoning models; on truncation
                # _format_image_insight falls back to the raw text
                response = client.chat_completion_with_image(
                    messages, temperature=0.3, max_tokens=800,
                )
                return self._format_image_insight(image_path, response)
            except Exception as e:
                logger.warning(
                    "Vision analysis of %s failed with %s: %s",
                    image_path.name, client.__class__.__name__, e,
                )
        return ""

    def _format_image_insight(self, image_path: Path, response: str) -> str:
        """Format a vision model response as a readable insight block."""
        try:
            data = self._parse_json_response(response)
            description = data.get("description", "").strip()
            style = data.get("style", "").strip()
            keywords = [
                kw.strip() for kw in data.get("keywords", [])
                if isinstance(kw, str) and kw.strip()
            ]
        except Exception:
            # When the model does not return JSON, use the raw text as-is
            return response.strip()

        lines = []
        if description:
            lines.append(f"Description: {description}")
        if style:
            lines.append(f"Style: {style}")
        if keywords:
            lines.append(f"Suggested keywords: {', '.join(keywords)}")
        return "\n".join(lines) if lines else response.strip()

    # ------------------------------------------------------------------ #
    #  LLM parsing                                                         #
    # ------------------------------------------------------------------ #

    def _truncate_content(self, content: str, max_length: int = MAX_CONTEXT_LENGTH) -> str:
        """Truncate content to fit within max_length, attempting to preserve semantic units."""
        if len(content) <= max_length:
            return content
        
        # If the content exceeds the limit, try truncating by paragraph
        paragraphs = content.split('\n\n')
        truncated = []
        current_length = 0
        
        for paragraph in paragraphs:
            if current_length + len(paragraph) <= max_length:
                truncated.append(paragraph)
                current_length += len(paragraph) + 2  # +2 for '\n\n'
            else:
                # If a single paragraph alone exceeds the limit, truncate that paragraph
                if len(truncated) == 0:  # if this is the first paragraph
                    truncated.append(paragraph[:max_length])
                    break
                else:
                    # Compute the remaining space
                    remaining = max_length - current_length
                    if remaining > 0:
                        truncated.append(paragraph[:remaining])
                    break
        
        return '\n\n'.join(truncated)

    def _parse_with_llm(
        self, document_content: str, has_image_analysis: bool = False,
        client=None,
    ) -> Dict:
        """Send document to LLM for structured extraction.

        The client is routed by the model router: multimodal models only
        when image analysis is involved, any available model otherwise.
        """
        if client is None:
            client = self._get_parser_client(has_image_analysis)

        # Check and possibly truncate content to fit API limits
        truncated_content = self._truncate_content(document_content)
        
        if len(truncated_content) < len(document_content):
            logger.warning(
                "Document content was truncated from %d to %d characters to fit API limits", 
                len(document_content), 
                len(truncated_content)
            )

        image_note = (
            "\n- The document may contain a 'Reference Image Analysis' "
            "section produced by a vision model from reference images. "
            "Treat it as visual requirements: derive categories and "
            "keywords from the described subjects and styles as well.\n"
            if has_image_analysis else ""
        )
        
        prompt = prompt_manager.render(
            "document_requirements_parsing",
            document_content=truncated_content,
            image_note=image_note,
        )

        try:
            response = client.generate_text(prompt)
            result = self._parse_json_response(response)
            logger.info(
                "LLM parsing done: %d keywords, %d categories",
                len(result.get("keywords", [])),
                len(result.get("categories", {})),
            )
            return result

        except Exception as e:
            logger.error("LLM parsing failed: %s", e)
            logger.info("Falling back to simple keyword extraction...")
            # Even on failure, try fallback processing with the truncated content
            return self._fallback_parse(truncated_content)

    def _parse_json_response(self, response: str) -> Dict:
        """Parse LLM JSON response with multiple fallback strategies."""
        try:
            return json.loads(response)
        except json.JSONDecodeError:
            pass

        # Try extracting from code block
        match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", response)
        if match:
            try:
                return json.loads(match.group(1))
            except json.JSONDecodeError:
                pass

        # Try first { ... last }
        start = response.find("{")
        end = response.rfind("}")
        if start != -1 and end != -1:
            try:
                return json.loads(response[start: end + 1])
            except json.JSONDecodeError:
                pass

        raise ValueError("Cannot parse JSON from LLM response")

    @staticmethod
    def _fallback_parse(content: str) -> Dict:
        """Simple heuristic keyword extraction (no LLM)."""
        # Detect categories from document content
        categories: Dict[str, List[str]] = {}
        
        # Look for specific category patterns in the document
        content_lower = content.lower()
        
        # Check for Portrait Photography
        if 'portrait' in content_lower and 'photography' in content_lower:
            categories["Portrait_Photography"] = ["portrait", "people", "face", "headshot", "personal"]
        
        # Check for Landscape Photography
        if 'landscape' in content_lower and 'photography' in content_lower:
            categories["Landscape_Photography"] = ["landscape", "scenery", "outdoor", "environment", "natural_view"]
        
        # Check for Nature Photography
        if 'nature' in content_lower and 'photography' in content_lower:
            categories["Nature_Photography"] = ["nature", "wildlife", "plants", "animals", "natural"]
        
        # Fallback if no specific categories found
        if not categories:
            categories["Portrait_Photography"] = ["portrait", "people", "face", "headshot", "personal"]
            categories["Landscape_Photography"] = ["landscape", "scenery", "outdoor", "environment", "natural_view"]
            categories["Nature_Photography"] = ["nature", "wildlife", "plants", "animals", "natural"]

        keywords: List[str] = []
        for keyword_list in categories.values():
            keywords.extend(keyword_list)

        return {
            "keywords": keywords,
            "categories": categories,
            "requirements": {"total_images": 100000},
        }

    # ------------------------------------------------------------------ #
    #  Chunked parsing for large documents                                 #
    # ------------------------------------------------------------------ #

    def _chunk_document(self, content: str, chunk_size: int = MAX_CONTEXT_LENGTH) -> List[str]:
        """Split document content into chunks of specified size."""
        chunks = []
        paragraphs = content.split('\n\n')
        current_chunk = ""
        
        for paragraph in paragraphs:
            if len(current_chunk) + len(paragraph) <= chunk_size:
                current_chunk += paragraph + "\n\n"
            else:
                if current_chunk:
                    chunks.append(current_chunk.strip())
                if len(paragraph) <= chunk_size:
                    current_chunk = paragraph + "\n\n"
                else:
                    # If a single paragraph is too long, split it by sentence
                    sentences = re.split(r'[.!?]+', paragraph)
                    temp_chunk = ""
                    for sentence in sentences:
                        sentence = sentence.strip()
                        if not sentence:
                            continue
                        if len(temp_chunk) + len(sentence) <= chunk_size:
                            temp_chunk += sentence + ". "
                        else:
                            if temp_chunk:
                                chunks.append(temp_chunk.strip())
                            temp_chunk = sentence + ". "
                    if temp_chunk:
                        chunks.append(temp_chunk.strip())
                    current_chunk = ""
        
        if current_chunk.strip():
            chunks.append(current_chunk.strip())
        
        return chunks

    def parse_all_documents_chunked(self) -> Dict:
        """
        Parse all documents using the LLM with chunked processing for large documents.
        This method processes documents in chunks and merges the results.
        """
        content = self._read_all_documents()
        image_insights = self._gather_image_insights()
        has_image_analysis = bool(image_insights)

        if image_insights:
            content = (
                f"{content}\n\n{image_insights}"
                if content.strip() else image_insights
            )

        if not content.strip():
            logger.warning("No document content found.")
            return {"keywords": [], "categories": {}, "requirements": {}}

        logger.info("Using LLM to understand document requirements with chunked processing...")

        # Route the parsing client once; all chunks reuse it
        parsing_client = self._get_parser_client(has_image_analysis)

        # Split content into chunks if it's too large
        chunks = self._chunk_document(content)
        
        if len(chunks) == 1:
            # If only one chunk, process normally
            return self._parse_with_llm(
                content, has_image_analysis=has_image_analysis,
                client=parsing_client,
            )
        else:
            logger.info(f"Document split into {len(chunks)} chunks for processing")
            
            # Process each chunk separately
            all_results = []
            for i, chunk in enumerate(chunks):
                logger.info(f"Processing chunk {i+1}/{len(chunks)}")
                try:
                    result = self._parse_with_llm(
                        chunk, has_image_analysis=has_image_analysis,
                        client=parsing_client,
                    )
                    all_results.append(result)
                except Exception as e:
                    logger.warning(f"Failed to process chunk {i+1}: {e}")
                    # Add fallback result for this chunk
                    all_results.append(self._fallback_parse(chunk))
            
            # Merge results from all chunks
            merged_result = self._merge_results(all_results)
            logger.info(
                "Chunked LLM parsing done: %d keywords, %d categories",
                len(merged_result.get("keywords", [])),
                len(merged_result.get("categories", {})),
            )
            self._write_understanding_report(merged_result, content, image_insights)
            return merged_result

    def _merge_results(self, results: List[Dict]) -> Dict:
        """Merge results from multiple document chunks."""
        if not results:
            return {"keywords": [], "categories": {}, "requirements": {}}
        
        # Merge keywords
        all_keywords = []
        for result in results:
            all_keywords.extend(result.get("keywords", []))
        
        # Deduplicate while preserving order
        unique_keywords = list(dict.fromkeys(all_keywords))
        
        # Merge categories: collect all distinct categories and merge their keywords
        all_categories = {}
        for result in results:
            for cat_name, cat_keywords in result.get("categories", {}).items():
                if cat_name in all_categories:
                    all_categories[cat_name].extend(cat_keywords)
                    # Deduplicate
                    all_categories[cat_name] = list(dict.fromkeys(all_categories[cat_name]))
                else:
                    all_categories[cat_name] = list(dict.fromkeys(cat_keywords))
        
        # For requirements, keep the maximum value
        all_requirements = {}
        for result in results:
            reqs = result.get("requirements", {})
            for key, value in reqs.items():
                if key not in all_requirements:
                    all_requirements[key] = value
                elif isinstance(value, (int, float)) and isinstance(all_requirements[key], (int, float)):
                    all_requirements[key] = max(all_requirements[key], value)
                else:
                    all_requirements[key] = value
        
        return {
            "keywords": unique_keywords,
            "categories": all_categories,
            "requirements": all_requirements
        }

    # ------------------------------------------------------------------ #
    #  Understanding report (human review)                                 #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _report_result_dir(report_dir: Optional[str] = None) -> Path:
        """Directory for understanding reports (defaults to ./log)."""
        return Path(report_dir or "log")

    def _write_understanding_report(
        self, parsed_data: Dict, document_content: str,
        image_insights: str, report_dir: Optional[str] = None,
    ) -> Path:
        """
        Write the LLM's understanding of the requirement documents to a
        timestamped text file for human review and manual correction.

        Returns:
            Path of the generated report file.
        """
        out_dir = self._report_result_dir(report_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_path = out_dir / f"requirement_understanding_{timestamp}.txt"

        # Prefilled human requirement-understanding summary (after the user
        # rewrites it and presses Enter, it re-parses with the new requirement)
        summary = self._build_understanding_summary(parsed_data)
        self._last_understanding_summary = summary
        self._last_image_insights = image_insights or ""
        # Review standard: prefer the LLM requirement description (natural
        # language derived from the document + reference-image analysis);
        # fall back to the structured summary when it is absent
        criteria_text = (
            self._extract_requirement_description(parsed_data) or summary
        )
        self.last_requirement_description = criteria_text
        # The review-criteria section is prefilled with the criteria text and
        # can be edited independently before submission
        self._last_review_criteria = criteria_text

        lines: List[str] = [
            "需求理解报告 (Requirement Understanding Report)",
            "=" * 60,
            f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"文档目录: {self.docs_dir}",
            "",
            "说明: 以下是大模型对需求文档的理解结果，请人工审核。",
            "三种纠正方式（可同时使用）:",
            "  1. 改写下方 '零、人工需求理解' 的自然语言描述，",
            "     回车后程序将按新需求理解重新解析关键词和分类",
            "  2. 直接编辑 '一、LLM 理解结果' 内的 JSON",
            "     （保持 JSON 语法合法），回车后直接采用",
            "  3. 编辑 '二、审核标准'，提交后作为后续图片审核标准生效",
            "其余部分仅供阅读参考，修改不会生效。",
            "",
            "=" * 60,
            "零、人工需求理解 (可编辑：改写后回车将按新需求重新解析)",
            "=" * 60,
            summary,
            "",
            "=" * 60,
            "一、LLM 理解结果 (可编辑)",
            "=" * 60,
            json.dumps(parsed_data, ensure_ascii=False, indent=2),
            "",
            "=" * 60,
            "二、审核标准 (可编辑：提交后作为图片审核标准生效)",
            "=" * 60,
            criteria_text,
            "",
        ]

        if image_insights.strip():
            lines += [
                "=" * 60,
                "三、参考图视觉分析 (Vision Model Insights)",
                "=" * 60,
                image_insights.strip(),
                "",
            ]

        lines += [
            "=" * 60,
            "四、需求文档原文 (Document Content)",
            "=" * 60,
            document_content.strip() or "(无文档文本内容)",
            "",
        ]

        report_path.write_text("\n".join(lines), encoding="utf-8")
        self.last_report_path = report_path
        logger.info("Understanding report saved to: %s", report_path)
        return report_path

    @staticmethod
    def _extract_requirement_description(parsed_data: Dict) -> str:
        """Return the LLM requirement description usable as review standard."""
        desc = parsed_data.get("requirement_description")
        if isinstance(desc, str) and desc.strip():
            return desc.strip()
        return ""

    @staticmethod
    def _build_understanding_summary(parsed_data: Dict) -> str:
        """Generate a natural-language summary from the parsed result."""
        reqs = parsed_data.get("requirements", {})
        lines = [
            "请根据以下需求理解，提取适合 Unsplash / Pexels 图片搜索的"
            "英文关键词，并给出分类。"
        ]
        if reqs.get("total_images"):
            lines.append(f"目标图片总数: {reqs['total_images']} 张")
        if reqs.get("per_category"):
            lines.append(f"每个分类目标: {reqs['per_category']} 张")
        if reqs.get("min_resolution"):
            lines.append(f"最低分辨率: {reqs['min_resolution']}")
        categories = parsed_data.get("categories", {})
        if categories:
            lines.append("分类:")
            for cat, kws in categories.items():
                kw_str = ", ".join(kws) if kws else "(暂无关键词)"
                lines.append(f"- {cat}: {kw_str}")
        return "\n".join(lines)

    def load_edited_understanding(self, report_path: Path) -> Dict:
        """
        Re-read a (possibly human-edited) understanding report and return
        the parsed result dict.

        Only the JSON block is re-parsed; other sections are ignored.
        Raises ValueError if no valid JSON can be extracted.
        """
        text = report_path.read_text(encoding="utf-8")
        candidates: List[str] = []
        # Prefer extracting JSON only from the "一、LLM 理解结果" section,
        # avoiding interference from braces in the document body / vision analysis
        section_match = re.search(
            r"一、LLM 理解结果[^\n]*\n={10,}\n([\s\S]*?)(?=\n={10,}|\Z)", text
        )
        section = section_match.group(1) if section_match else text
        start, end = section.find("{"), section.rfind("}")
        if start != -1 and end > start:
            candidates.append(section[start: end + 1])
        # Fallback strategy: match JSON wrapped in a code block
        match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text)
        if match:
            candidates.append(match.group(1))

        for candidate in candidates:
            try:
                data = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and (
                "keywords" in data or "categories" in data
            ):
                logger.info("Loaded edited understanding from: %s", report_path)
                return data

        raise ValueError(
            f"Cannot parse valid JSON result from {report_path}; "
            "请确认编辑后的 JSON 语法合法且包含 keywords/categories 字段"
        )

    def extract_review_criteria(self, report_path: Path) -> Optional[str]:
        """
        Return the edited review-criteria section from the report.

        Returns None when the section is missing, emptied, or unchanged
        from the pre-filled criteria (i.e. the user did not edit it).
        """
        text = report_path.read_text(encoding="utf-8")
        section_match = re.search(
            r"二、审核标准[^\n]*\n={10,}\n([\s\S]*?)(?=\n={10,}|\Z)", text
        )
        if not section_match:
            return None
        edited = section_match.group(1).strip()
        if not edited:
            return None
        if edited == (self._last_review_criteria or "").strip():
            return None
        return edited

    def extract_human_understanding(self, report_path: Path) -> Optional[str]:
        """
        Return the edited human-understanding section from the report.

        Returns None when the section is missing, emptied, or unchanged
        from the pre-filled summary (i.e. the user did not rewrite it).
        """
        text = report_path.read_text(encoding="utf-8")
        section_match = re.search(
            r"零、人工需求理解[^\n]*\n={10,}\n([\s\S]*?)(?=\n={10,}|\Z)", text
        )
        if not section_match:
            return None
        edited = section_match.group(1).strip()
        if not edited:
            return None
        if edited == (self._last_understanding_summary or "").strip():
            return None
        return edited

    def _select_text_understanding_client(self):
        """
        Route pure-text requirement understanding to a text-specialised model.

        Prefers DEFAULT_KEYWORD_MODEL (e.g. DeepSeek); falls back to any
        available text model from the router.
        """
        preferred = LLM_CONFIG.default_keyword_model
        try:
            client = LLMClientFactory.get_client(preferred)
            if client.is_available():
                logger.info("Text understanding using %s", client.__class__.__name__)
                return client
        except Exception:
            pass
        candidates = model_router.route_text()
        if candidates:
            logger.info("Text understanding using %s",
                        candidates[0].__class__.__name__)
            return candidates[0]
        raise RuntimeError(
            "No available text model for requirement understanding, "
            "please configure DEEPSEEK_API_KEY or DOUBAO_API_KEY"
        )

    def reparse_from_human_understanding(
        self, human_understanding: str,
    ) -> Dict:
        """
        Re-parse requirements using the human-edited understanding text.

        The rewritten understanding is pure text, so it is routed to a
        text-specialised model (e.g. DeepSeek) instead of a vision model,
        and reference-image insights are not re-appended (the user has
        already restated the requirement in their own words).
        """
        content = human_understanding.strip()
        # The human-rewritten understanding serves as the image review standard going forward
        self.last_requirement_description = content
        client = self._select_text_understanding_client()
        logger.info("Re-parse human understanding routed to %s",
                    client.__class__.__name__)
        return self._parse_with_llm(
            content, has_image_analysis=False, client=client
        )

    # ------------------------------------------------------------------ #
    #  Public helpers                                                      #
    # ------------------------------------------------------------------ #

    def generate_initial_keywords(self, parsed_data: Dict) -> List[str]:
        """Extract deduplicated keywords from parsed data."""
        keywords = list(parsed_data.get("keywords", []))
        for items in parsed_data.get("categories", {}).values():
            keywords.extend(items)
        return list(dict.fromkeys(keywords))

    def get_keyword_categories(self, parsed_data: Dict) -> Dict[str, List[str]]:
        """Return the categories dict from parsed data."""
        return parsed_data.get("categories", {})


# ------------------------------------------------------------------ #
#  Convenience functions                                               #
# ------------------------------------------------------------------ #

def parse_documents(docs_dir: str = "./docs") -> Dict:
    parser = DocumentParser(docs_dir)
    return parser.parse_all_documents()


def get_initial_keywords(docs_dir: str = "./docs") -> List[str]:
    parser = DocumentParser(docs_dir)
    parsed = parser.parse_all_documents()
    return parser.generate_initial_keywords(parsed)

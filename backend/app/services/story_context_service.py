"""章节写作上下文构造器。

这是「直接写作」与「小墨批量写作」共用的唯一章节上下文入口：

- 只写当前章需要的设定，不把整本书的正文灌进 prompt；
- 记忆字段按条目裁剪，不把 JSON 截断在半截；
- 统一注入文风智能体（没有则回退 legacy writing_style）；
- 有上一章文档时，附加上一章真正的结尾，而不是开头。

状态账本（章节摘要/人物当前状态）是后续 PR 的事；这里预留了 previous_tail
参数，调用方可以把摘要注入；不传时按大纲标题在数据库里找上一章文档。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models.models import AIMemory, Document
from app.services.memory_normalize import normalize_memory_fields

MEMORY_FIELDS = (
    "outline",
    "storyline",
    "characters",
    "world_building",
    "writing_style",
    "key_points",
    "notes",
)

DEFAULT_CONTEXT_CHARS = 8000
DEFAULT_PREVIOUS_TAIL_CHARS = 600

# outline item 上可选的「章卡」字段。旧项目没有这些字段时完全不受影响。
_CARD_FIELD_LABELS: Tuple[Tuple[str, str], ...] = (
    ("pov", "视角"),
    ("goal", "本章目标"),
    ("obstacle", "阻力"),
    ("turn", "转折"),
    ("payoff", "收获/爽点"),
    ("cost", "代价/隐患"),
    ("hook", "章末钩子"),
    ("threads", "涉及伏笔/线索"),
    ("forbidden", "禁止提前透露"),
    ("target_words", "目标字数"),
)


def _clip(text: Any, limit: int) -> str:
    text = str(text or "").strip()
    if limit <= 0 or not text:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


def _stringify(value: Any) -> str:
    if isinstance(value, (list, tuple, set)):
        return "、".join(str(item) for item in value if str(item).strip())
    if isinstance(value, dict):
        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:
            return str(value)
    return str(value or "").strip()


class _ContextWriter:
    """按块追加并控制总长度，避免把一个字段截成半截 JSON。"""

    def __init__(self, max_chars: int):
        self.max_chars = max(500, int(max_chars or DEFAULT_CONTEXT_CHARS))
        self.parts: List[str] = []
        self.used = 0

    def add(self, header: str, text: Any = "", cap: Optional[int] = None) -> bool:
        body = str(text or "").strip()
        if not body:
            return False
        if cap is not None:
            body = _clip(body, cap)
        header = (header or "").strip()
        overhead = (len(header) + 2 if header else 0) + (1 if self.parts else 0)
        remaining = self.max_chars - self.used - overhead
        if remaining <= 0:
            return False
        if len(body) > remaining:
            body = _clip(body, remaining)
        if not body:
            return False
        block = f"{header}\n{body}" if header else body
        self.parts.append(block)
        self.used += len(block) + 1
        return True

    def text(self) -> str:
        return "\n".join(self.parts)


class StoryContextService:
    """构建章节级项目上下文。"""

    # ------------------------------------------------------------------
    # 记忆读取
    # ------------------------------------------------------------------
    @staticmethod
    def _load_memory(
        db: Optional[Session],
        project_id: Optional[int],
        staged_memory: Optional[dict] = None,
    ) -> Dict[str, Any]:
        staged = staged_memory if isinstance(staged_memory, dict) else {}
        if any(staged.get(field) not in (None, "", [], {}) for field in MEMORY_FIELDS):
            source: Dict[str, Any] = staged
        elif db is not None and project_id:
            row = (
                db.query(AIMemory)
                .filter(AIMemory.project_id == project_id)
                .first()
            )
            source = (
                {field: getattr(row, field, None) for field in MEMORY_FIELDS}
                if row is not None
                else {}
            )
        else:
            source = {}
        return normalize_memory_fields(**{field: source.get(field) for field in MEMORY_FIELDS})

    @staticmethod
    def _style_block(
        db: Optional[Session],
        project_id: Optional[int],
        style_agent_id: Optional[int] = None,
    ) -> str:
        if db is None or not project_id:
            return ""
        try:
            from app.services.style_agent_service import StyleAgentService

            return StyleAgentService.resolve_style_block(db, project_id, style_agent_id) or ""
        except Exception:
            # 风格解析失败不能阻断章节生成；回退 legacy writing_style。
            return ""

    @staticmethod
    def has_context(
        db: Optional[Session],
        project_id: Optional[int],
        style_agent_id: Optional[int] = None,
    ) -> bool:
        """是否具备可用的项目设定。保持直接写作路径原有的「无设定报错」行为。"""
        if db is None or not project_id:
            return False
        row = db.query(AIMemory).filter(AIMemory.project_id == project_id).first()
        if row is not None:
            data = normalize_memory_fields(
                outline=row.outline,
                storyline=row.storyline,
                characters=row.characters,
                world_building=row.world_building,
                writing_style=row.writing_style,
                key_points=row.key_points,
                notes=row.notes,
            )
            if any(data.get(field) not in (None, "", [], {}) for field in MEMORY_FIELDS):
                return True
        return bool(StoryContextService._style_block(db, project_id, style_agent_id))

    # ------------------------------------------------------------------
    # 上一章
    # ------------------------------------------------------------------
    @staticmethod
    def _document_text(document: Any) -> str:
        parts: List[str] = []
        for block in getattr(document, "content", None) or []:
            if isinstance(block, dict):
                content = block.get("content")
                if isinstance(content, str) and content.strip():
                    parts.append(content.strip())
        return "\n".join(parts)

    @staticmethod
    def previous_chapter_tail(
        db: Optional[Session],
        project_id: Optional[int],
        outline_nodes: Optional[List[dict]],
        index: Optional[int],
        limit: int = DEFAULT_PREVIOUS_TAIL_CHARS,
    ) -> str:
        """返回上一章文档真正的结尾（压缩空白后取尾部）。找不到则返回空串。"""
        if db is None or not project_id or not outline_nodes or index is None or index <= 0:
            return ""
        if index - 1 >= len(outline_nodes):
            return ""
        previous = outline_nodes[index - 1]
        title = str(previous.get("title") or "").strip() if isinstance(previous, dict) else ""
        if not title:
            return ""
        try:
            document = (
                db.query(Document)
                .filter(Document.project_id == project_id, Document.title == title)
                .order_by(Document.id.desc())
                .first()
            )
        except Exception:
            return ""
        if document is None:
            return ""
        flat = re.sub(r"\s+", " ", StoryContextService._document_text(document)).strip()
        if not flat:
            return ""
        return flat[-max(1, int(limit)):]

    # ------------------------------------------------------------------
    # 格式化
    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_index(nodes: List[dict], node: dict, index: Optional[int]) -> int:
        if not nodes:
            return 0
        title = str((node or {}).get("title") or "").strip().lower()
        if title:
            matches = [
                i for i, item in enumerate(nodes)
                if isinstance(item, dict)
                and str(item.get("title") or "").strip().lower() == title
            ]
            if len(matches) == 1:
                return matches[0]
            if (
                isinstance(index, int)
                and 0 <= index < len(nodes)
                and str(nodes[index].get("title") or "").strip().lower() == title
            ):
                return index
        if isinstance(index, int) and 0 <= index < len(nodes):
            return index
        return 0

    @staticmethod
    def _format_outline_titles(nodes: List[dict], index: int, cap: int = 800) -> str:
        lines: List[str] = []
        for i, item in enumerate(nodes):
            title = str((item or {}).get("title") or "未命名").strip() if isinstance(item, dict) else "未命名"
            lines.append(f"{i + 1}. {title}" + (" ← 当前" if i == index else ""))
        text = "\n".join(lines)
        if len(text) <= cap or len(nodes) <= 5:
            return _clip(text, cap)
        start = max(0, index - 2)
        end = min(len(nodes), index + 3)
        window: List[str] = []
        for i in range(start, end):
            title = str((nodes[i] or {}).get("title") or "未命名").strip() if isinstance(nodes[i], dict) else "未命名"
            window.append(f"{i + 1}. {title}" + (" ← 当前" if i == index else ""))
        return _clip(f"共 {len(nodes)} 章，仅显示邻近标题：\n" + "\n".join(window), cap)

    @staticmethod
    def _format_card_fields(node: dict) -> str:
        lines: List[str] = []
        for key, label in _CARD_FIELD_LABELS:
            value = (node or {}).get(key)
            if value in (None, "", [], {}):
                continue
            lines.append(f"{label}：{_clip(_stringify(value), 400)}")
        return "\n".join(lines)

    @staticmethod
    def _format_characters(characters: List[dict], chapter_text: str, cap: int = 2200) -> str:
        if not characters:
            return ""
        haystack = (chapter_text or "").lower()

        def priority(pair: Tuple[int, dict]) -> Tuple[int, int]:
            idx, char = pair
            name = str((char or {}).get("name") or "")
            role = str((char or {}).get("role") or "")
            score = 0
            if name and name.lower() in haystack:
                score -= 4
            if role in ("主角", "反派"):
                score -= 2
            elif role == "重要配角":
                score -= 1
            return (score, idx)

        ordered = sorted(enumerate(characters), key=priority)
        blocks: List[str] = []
        omitted: List[str] = []
        used = 0
        for _, char in ordered:
            if not isinstance(char, dict):
                continue
            name = str(char.get("name") or "").strip() or "未命名"
            role = str(char.get("role") or "").strip()
            header = f"- {name}" + (f"（{role}）" if role else "") + "："
            fields: List[str] = []
            for label, key in (
                ("描述", "description"),
                ("性格", "personality"),
                ("背景", "background"),
                ("目标", "goals"),
            ):
                value = str(char.get(key) or "").strip()
                if value:
                    fields.append(f"  {label}：{_clip(value, 350)}")
            block = header + ("\n" + "\n".join(fields) if fields else "")
            if used + len(block) + 1 > cap:
                omitted.append(name)
                continue
            blocks.append(block)
            used += len(block) + 1
        if omitted:
            tail = "（其余角色未展开：" + "、".join(omitted[:12]) + ("等" if len(omitted) > 12 else "") + "）"
            if used + len(tail) <= cap:
                blocks.append(tail)
        return "\n".join(blocks)

    @staticmethod
    def _format_storyline(storyline: Dict[str, Any]) -> str:
        lines: List[str] = []
        if storyline.get("summary"):
            lines.append(str(storyline["summary"]).strip())
        for i, stage in enumerate(storyline.get("stages") or [], 1):
            if not isinstance(stage, dict):
                continue
            title = str(stage.get("title") or f"阶段{i}").strip()
            summary = str(stage.get("summary") or "").strip()
            lines.append(f"{i}. {title}" + (f"：{summary}" if summary else ""))
        return "\n".join(lines)

    @staticmethod
    def _format_world(world: Dict[str, Any]) -> str:
        lines: List[str] = []
        for category in world.get("categories") or []:
            if not isinstance(category, dict):
                continue
            items = category.get("items") or []
            if not items:
                continue
            lines.append(f"· {category.get('name') or '未命名'}")
            for item in items:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or "条目").strip()
                content = _clip(str(item.get("content") or "").strip(), 300)
                lines.append(f"  - {title}：{content}" if content else f"  - {title}")
        return "\n".join(lines)

    @staticmethod
    def _format_key_points(key_points: List[dict]) -> str:
        lines: List[str] = []
        for point in key_points or []:
            if not isinstance(point, dict):
                if str(point).strip():
                    lines.append(f"- {str(point).strip()}")
                continue
            title = str(point.get("title") or "").strip()
            summary = str(point.get("summary") or "").strip()
            if title and summary:
                lines.append(f"- {title}：{summary}")
            elif title or summary:
                lines.append(f"- {title or summary}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 主入口
    # ------------------------------------------------------------------
    @classmethod
    def build_chapter_context(
        cls,
        db: Optional[Session],
        project_id: Optional[int],
        *,
        node: dict,
        outline_nodes: Optional[List[dict]] = None,
        index: Optional[int] = None,
        staged_memory: Optional[dict] = None,
        style_agent_id: Optional[int] = None,
        previous_tail: Optional[str] = None,
        max_chars: int = DEFAULT_CONTEXT_CHARS,
    ) -> str:
        memory = cls._load_memory(db, project_id, staged_memory)
        memory_nodes = memory.get("outline") or []
        provided_nodes = [item for item in (outline_nodes or []) if isinstance(item, dict)]
        current_title = str((node or {}).get("title") or "").strip().lower()
        mem_has_current = any(
            str(item.get("title") or "").strip().lower() == current_title
            for item in memory_nodes
            if isinstance(item, dict)
        ) if current_title else False
        # 正常情况用项目大纲定位当前章；如果调用方给的节点不在项目大纲里
        # （单章生成时用户自定标题），以调用方传入的节点列表为准，避免定位到第 1 章。
        if current_title and not mem_has_current:
            all_nodes = provided_nodes or (
                [node] if isinstance(node, dict) and node.get("title") else memory_nodes
            )
        elif memory_nodes:
            all_nodes = memory_nodes
        else:
            all_nodes = provided_nodes
            if not all_nodes and isinstance(node, dict):
                all_nodes = [node]
        if not all_nodes:
            all_nodes = [{"title": "未命名章节"}]
        idx = cls._resolve_index(all_nodes, node, index)

        memory_current = all_nodes[idx] if 0 <= idx < len(all_nodes) else {}
        effective_node = dict(memory_current) if isinstance(memory_current, dict) else {}
        for key, value in (node or {}).items():
            if value not in (None, "", [], {}):
                effective_node[key] = value

        title = str(effective_node.get("title") or "未命名章节").strip()
        chapter_text = " ".join(
            str(value)
            for value in (
                title,
                effective_node.get("description"),
                effective_node.get("goal"),
                effective_node.get("obstacle"),
                effective_node.get("turn"),
                effective_node.get("payoff"),
                effective_node.get("cost"),
                effective_node.get("hook"),
                effective_node.get("pov"),
            )
            if value not in (None, "", [], {})
        )

        writer = _ContextWriter(max_chars)
        writer.add("=== 项目设定（章节版，只写当前这一章）===", "")
        writer.add(
            "【当前章节】",
            f"第 {idx + 1}/{len(all_nodes)} 章：{title}",
            cap=200,
        )
        writer.add("【文章大纲】", cls._format_outline_titles(all_nodes, idx), cap=800)
        description = str(effective_node.get("description") or "").strip()
        if description:
            writer.add("【本章要写】", description, cap=900)
        card = cls._format_card_fields(effective_node)
        if card:
            writer.add("【本章卡】", card, cap=800)

        if previous_tail is None:
            previous_tail = cls.previous_chapter_tail(
                db, project_id, all_nodes, idx
            )
        if previous_tail:
            writer.add(
                "【上一章结尾（用于衔接，不要重写上一章）】",
                previous_tail,
                cap=DEFAULT_PREVIOUS_TAIL_CHARS,
            )

        # 文风智能体优先；没有时回退项目旧 writing_style。
        style_block = cls._style_block(db, project_id, style_agent_id)
        if style_block:
            writer.add("【文风】", style_block, cap=1500)
        elif memory.get("writing_style"):
            writer.add("【写作风格】", memory["writing_style"], cap=1000)

        characters = cls._format_characters(memory.get("characters") or [], chapter_text)
        if characters:
            writer.add("【角色设定】", characters, cap=2200)

        storyline = cls._format_storyline(memory.get("storyline") or {})
        if storyline:
            writer.add("【故事线】", storyline, cap=800)

        key_points = cls._format_key_points(memory.get("key_points") or [])
        if key_points:
            writer.add("【关键情节点】", key_points, cap=800)

        world = cls._format_world(memory.get("world_building") or {})
        if world:
            writer.add("【世界观设定】", world, cap=1000)

        if memory.get("notes"):
            writer.add("【备注】", memory["notes"], cap=400)

        return writer.text()

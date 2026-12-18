"""StoryContextService regression tests (no external model)."""
import asyncio
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.models import AIMemory, Document, Project, User, WritingStyleAgent


@pytest.fixture
def store():
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        db.add(User(id=1, username="owner", is_active=True))
        db.add(Project(id=1, owner_id=1, title="Novel"))
        db.add(
            AIMemory(
                project_id=1,
                outline=[
                    {"title": "第1章 雨夜", "description": "开头标记；主角甲在旧宅等人。"},
                    {"title": "第2章 来客", "description": "李默在雨夜敲开了门。"},
                ],
                characters=[
                    {"name": "主角甲", "role": "主角", "description": "退役的刑警。"},
                    {"name": "李默", "role": "配角", "description": "本章相关人物，带着旧照片。"},
                ],
                writing_style="旧文风不应在有文风智能体时重复出现",
                notes="保持冷色氛围。",
            )
        )
        db.commit()
        yield factory
    engine.dispose()


def _add_style_agent(db):
    db.add(
        WritingStyleAgent(
            user_id=1,
            name="冷硬短句",
            description="克制的第三人称",
            config={
                "tone": "冷硬克制",
                "pov": "第三人称有限",
                "samples": ["雨点敲在铁皮上，像有人用指甲轻轻叩门。"],
            },
            is_default=True,
            source="manual",
        )
    )
    db.commit()


def test_agent_chapter_context_injects_style_agent_and_skips_legacy_style(store):
    from app.services.project_agent_tools import (
        ProjectAgentContext,
        _chapter_memory_context,
    )

    with store() as db:
        _add_style_agent(db)
        ctx = ProjectAgentContext(1, 1)
        nodes = [dict(item) for item in db.query(AIMemory).filter_by(project_id=1).one().outline]
        text = _chapter_memory_context(ctx, db, nodes, 1)

    assert "【文风智能体：冷硬短句】" in text
    assert "雨点敲在铁皮上" in text
    assert "旧文风不应在有文风智能体时重复出现" not in text


def test_chapter_context_uses_previous_document_tail_not_head(store):
    from app.services.story_context_service import StoryContextService

    with store() as db:
        db.add(
            Document(
                project_id=1,
                title="第1章 雨夜",
                order_index=0,
                content=[
                    {"id": "b1", "type": "paragraph", "content": "开头标记" + ("甲" * 900)},
                    {"id": "b2", "type": "paragraph", "content": "结尾标记：乙站在门口，手里捏着那张旧照片。"},
                ],
            )
        )
        db.commit()
        text = StoryContextService.build_chapter_context(
            db,
            1,
            node={"title": "第2章 来客", "description": "李默在雨夜敲开了门。"},
            index=1,
        )

    assert "结尾标记" in text
    assert "开头标记" not in text
    assert "【上一章结尾（用于衔接，不要重写上一章）】" in text


def test_chapter_context_selects_relevant_character_from_large_cast(store):
    from app.services.story_context_service import StoryContextService

    with store() as db:
        memory = db.query(AIMemory).filter_by(project_id=1).one()
        memory.characters = [
            {"name": f"路人{index}", "role": "配角", "description": "无关设定" + ("细" * 300)}
            for index in range(30)
        ] + [
            {"name": "李默", "role": "配角", "description": "本章相关人物，带着旧照片。"},
        ]
        db.commit()
        text = StoryContextService.build_chapter_context(
            db,
            1,
            node={"title": "第2章 来客", "description": "李默在雨夜敲开了门。"},
            index=1,
            max_chars=3000,
        )

    assert "李默" in text
    assert "本章相关人物" in text
    assert len(text) <= 3200  # bounded context, not the whole cast JSON
    assert "未展开" in text


def test_chapter_prompt_contains_craft_rules_and_protects_ending_hook():
    from app.services.ai_writing_service import AIWritingService

    prompt = AIWritingService._build_system_prompt(
        "项目设定",
        {"title": "第1章", "description": "雨夜有人敲门。"},
        "",
        None,
        2000,
    )
    assert "【章节写作规则】" in prompt
    assert "章末停在动作、台词或新问题上" in prompt
    assert "章末的悬念" in AIWritingService.HUMANIZE_PROMPT
    assert "不得把结尾改成总结、点题或封闭式收束" in AIWritingService.HUMANIZE_PROMPT


def test_direct_batch_generate_uses_story_context_style_and_previous_tail(store, monkeypatch):
    from app.services import ai_writing_service as module
    from app.services.ai_writing_service import AIWritingService

    with store() as db:
        _add_style_agent(db)
        db.add(
            Document(
                id=1,
                project_id=1,
                title="第1章 雨夜",
                order_index=0,
                content=[
                    {"id": "b1", "type": "paragraph", "content": "开头标记" + ("甲" * 900)},
                    {"id": "b2", "type": "paragraph", "content": "结尾标记：旧照片在桌角。"},
                ],
            )
        )
        db.add(
            Document(
                id=2,
                project_id=1,
                title="第2章 来客",
                order_index=1,
                content=[],
            )
        )
        db.commit()
        seen = []

        async def fake_stream(messages, max_tokens=None, **kwargs):
            seen.append(messages)
            yield "第2章正文。"

        async def fake_humanize(text, max_chars=12000):
            return text

        monkeypatch.setattr(module.ai_client, "stream_completion", fake_stream)
        monkeypatch.setattr(AIWritingService, "humanize_prose", staticmethod(fake_humanize))

        async def run():
            events = []
            async for raw in AIWritingService.batch_generate(
                db,
                project_id=1,
                document_id=2,
                outline_nodes=[{"title": "第2章 来客", "description": "李默在雨夜敲开了门。"}],
                max_tokens_per_chapter=800,
                continue_on_complete=False,
                style_agent_id=None,
            ):
                events.append(json.loads(raw))
            return events

        events = asyncio.run(run())

    prompt_text = "\n".join(str(message.get("content", "")) for message in seen[0])
    assert any(event.get("type") == "chapter_complete" for event in events)
    assert "【文风智能体：冷硬短句】" in prompt_text
    assert "结尾标记：旧照片在桌角。" in prompt_text
    assert "开头标记" not in prompt_text
    assert "【章节写作规则】" in prompt_text


def test_custom_chapter_title_not_in_outline_is_current_itself(store):
    from app.services.story_context_service import StoryContextService

    with store() as db:
        text = StoryContextService.build_chapter_context(
            db,
            1,
            node={"title": "番外篇", "description": "主角独自回到旧宅。"},
            outline_nodes=[{"title": "番外篇", "description": "主角独自回到旧宅。"}],
            index=0,
        )
    assert "第 1/1 章：番外篇" in text
    assert "【本章要写】\n主角独自回到旧宅。" in text
    assert "主角甲" in text  # 角色不能因为章节不在大纲里就消失


def test_optional_chapter_card_fields_are_rendered_into_context(store):
    from app.services.story_context_service import StoryContextService

    with store() as db:
        memory = db.query(AIMemory).filter_by(project_id=1).one()
        memory.outline = memory.outline + [
            {
                "title": "第3章 照片",
                "description": "来客拿出一张旧照片。",
                "goal": "确认来客身份",
                "obstacle": "来客知道只有父亲知道的细节",
                "turn": "来客拿出主角儿时的照片",
                "hook": "照片背面写着明天的日期",
            }
        ]
        db.commit()
        text = StoryContextService.build_chapter_context(
            db,
            1,
            node={"title": "第3章 照片", "description": "来客拿出一张旧照片。"},
            index=2,
        )
    assert "【本章卡】" in text
    assert "本章目标：确认来客身份" in text
    assert "阻力：来客知道只有父亲知道的细节" in text
    assert "章末钩子：照片背面写着明天的日期" in text

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.datastructures import MutableHeaders
import logging
import os
import time
import json as _json
from app.database import engine, Base
from app.core.config import configure_huggingface_env

# 确保 HuggingFace 走镜像（须在可能加载 embedding 的路由 import 之前）
configure_huggingface_env()

from app.api import projects, ai, auth, search, export, templates, versions, extract, system, dashboard, hot_topics, publish, ai_story_generator, long_article, import_project, brainstorm, auto_write
from app.api import hot_topics_compat, brainstorm_compat
from app.api import copywriting_compat
from app.api import style_agents
from app.api import project_agent
from sqlalchemy import text

logger = logging.getLogger(__name__)


def _init_database(max_retries: int = 10, delay: float = 2.0) -> bool:
    """创建表结构；数据库未就绪时重试，避免启动直接崩溃。"""
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            Base.metadata.create_all(bind=engine)
            from app.services.agent_schema import ensure_agent_messages, ensure_agent_run_list_indexes
            ensure_agent_messages(engine)
            ensure_agent_run_list_indexes(engine)
            return True
        except Exception as e:
            last_err = e
            logger.warning(
                "数据库初始化失败 (%s/%s): %s",
                attempt,
                max_retries,
                e,
            )
            if attempt < max_retries:
                time.sleep(delay)
    logger.error("数据库初始化最终失败: %s", last_err)
    return False


def _ensure_avatar_column():
    """若 users 表缺少 avatar_url 列则自动添加，避免登录 500"""
    try:
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE users ADD COLUMN avatar_url VARCHAR(512) DEFAULT NULL"))
            conn.commit()
    except Exception as e:
        msg = str(e).lower()
        if "duplicate" in msg or "already exists" in msg or "1060" in msg or "exist" in msg:
            pass  # 列已存在，忽略
        else:
            raise


def _ensure_agent_runs_columns():
    """agent_runs 缺列时自动补齐（幂等）：旧库只有 create_all 初版字段。"""
    with engine.connect() as conn:
        try:
            cols = conn.execute(text("SHOW COLUMNS FROM agent_runs")).fetchall()
        except Exception:
            return  # 表不存在则交给 create_all
        col_names = {row[0] for row in cols}
        if "messages" not in col_names:
            conn.execute(text(
                "ALTER TABLE agent_runs "
                "ADD COLUMN messages JSON NULL COMMENT '对话记录 [{role,content,step}]'"
            ))
            conn.commit()


def _ensure_style_agents_user_scoped():
    """
    将 writing_style_agents 从 project_id 迁到 user_id（幂等）。
    旧数据：按项目 owner 回填 user_id；同用户同名去重保留最小 id。
    """
    with engine.connect() as conn:
        # 表不存在则交给 create_all
        try:
            cols = conn.execute(text("SHOW COLUMNS FROM writing_style_agents")).fetchall()
        except Exception:
            return
        col_names = {row[0] for row in cols}

        if "user_id" not in col_names:
            conn.execute(text(
                "ALTER TABLE writing_style_agents "
                "ADD COLUMN user_id INT NULL COMMENT '所属用户' AFTER id"
            ))
            conn.commit()

        if "source" not in col_names:
            try:
                conn.execute(text(
                    "ALTER TABLE writing_style_agents "
                    "ADD COLUMN source VARCHAR(32) NULL DEFAULT 'manual' "
                    "COMMENT 'preset|manual|extract' AFTER is_default"
                ))
                conn.commit()
            except Exception:
                pass

        # 回填 user_id（仅当仍有 project_id 列）
        cols2 = {row[0] for row in conn.execute(text("SHOW COLUMNS FROM writing_style_agents")).fetchall()}
        if "project_id" in cols2:
            conn.execute(text("""
                UPDATE writing_style_agents w
                JOIN projects p ON w.project_id = p.id
                SET w.user_id = p.owner_id
                WHERE w.user_id IS NULL
            """))
            conn.commit()
            # 无法关联项目的孤儿行：删掉
            conn.execute(text("DELETE FROM writing_style_agents WHERE user_id IS NULL"))
            conn.commit()

            # 同用户同名去重：保留最小 id
            conn.execute(text("""
                DELETE w1 FROM writing_style_agents w1
                INNER JOIN writing_style_agents w2
                  ON w1.user_id = w2.user_id
                 AND w1.name = w2.name
                 AND w1.id > w2.id
            """))
            conn.commit()

            # 每用户恰好一条 is_default：先清再设最小 id
            conn.execute(text("""
                UPDATE writing_style_agents SET is_default = 0
            """))
            conn.commit()
            conn.execute(text("""
                UPDATE writing_style_agents w
                JOIN (
                  SELECT user_id, MIN(id) AS mid FROM writing_style_agents GROUP BY user_id
                ) t ON w.user_id = t.user_id AND w.id = t.mid
                SET w.is_default = 1
            """))
            conn.commit()

            # 尝试删旧列与索引（失败则保留，ORM 已不用 project_id）
            try:
                conn.execute(text("ALTER TABLE writing_style_agents DROP FOREIGN KEY writing_style_agents_ibfk_1"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE writing_style_agents DROP INDEX idx_style_agent_project"))
                conn.commit()
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE writing_style_agents DROP COLUMN project_id"))
                conn.commit()
            except Exception:
                pass

        # 确保 user_id 非空 + 索引
        try:
            conn.execute(text(
                "ALTER TABLE writing_style_agents "
                "MODIFY COLUMN user_id INT NOT NULL"
            ))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text(
                "ALTER TABLE writing_style_agents "
                "ADD INDEX idx_style_agent_user (user_id)"
            ))
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute(text(
                "ALTER TABLE writing_style_agents "
                "ADD CONSTRAINT fk_style_agent_user "
                "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE"
            ))
            conn.commit()
        except Exception:
            pass

        # 幂等：若同用户多条 is_default，只保留其中 id 最小的一条；无默认则补一条
        try:
            conn.execute(text("""
                UPDATE writing_style_agents w
                SET is_default = 0
                WHERE w.is_default = 1
                  AND w.id NOT IN (
                    SELECT mid FROM (
                      SELECT MIN(id) AS mid
                      FROM writing_style_agents
                      WHERE is_default = 1
                      GROUP BY user_id
                    ) t
                  )
            """))
            conn.commit()
            conn.execute(text("""
                UPDATE writing_style_agents w
                JOIN (
                  SELECT user_id, MIN(id) AS mid FROM writing_style_agents GROUP BY user_id
                ) t ON w.user_id = t.user_id AND w.id = t.mid
                SET w.is_default = 1
                WHERE NOT EXISTS (
                  SELECT 1 FROM writing_style_agents x
                  WHERE x.user_id = w.user_id AND x.is_default = 1
                )
            """))
            conn.commit()
        except Exception:
            pass

# 静态文件目录（头像等）
static_dir = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(os.path.join(static_dir, "avatars"), exist_ok=True)

app = FastAPI(
    title="墨心 API（AI 辅助写作）",
    description="AI-powered writing assistant with memory",
    version="2.0.0"
)


_agent_worker_task = None


def _start_agent_worker():
    """启动 in-process 智能体工作器：认领并执行排队任务（大任务由独立 worker 承担，SSE 只传进度）。"""
    global _agent_worker_task
    import asyncio

    from app.services.project_agent_service import agent_worker_loop

    loop = asyncio.get_event_loop()
    _agent_worker_task = loop.create_task(agent_worker_loop())


@app.on_event("shutdown")
def shutdown():
    global _agent_worker_task
    if _agent_worker_task is not None:
        _agent_worker_task.cancel()
        _agent_worker_task = None


@app.on_event("startup")
def startup():
    if not _init_database():
        logger.error(
            "无法连接数据库，请检查 DATABASE_URL；"
            "请确认本机 MySQL 已启动（默认 localhost:3306）"
        )
    try:
        _ensure_avatar_column()
    except Exception:
        pass  # 非致命，仅个人中心头像功能受影响
    try:
        _ensure_style_agents_user_scoped()
    except Exception as e:
        logger.warning("文风表用户级迁移跳过/失败: %s", e)
    try:
        _ensure_agent_runs_columns()
    except Exception as e:
        logger.warning("agent_runs 列补齐跳过/失败: %s", e)
    try:
        _start_agent_worker()
    except Exception as e:
        logger.warning("智能体工作器启动失败: %s", e)

# 允许的前端来源
_frontend_origins = [
    "http://localhost:5173",
    "http://localhost:5174",
    "http://localhost:3000",
    "http://localhost:8080",  # Docker 运行端口
    "http://127.0.0.1:5173",
    "http://127.0.0.1:5174",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:8080",  # Docker 运行端口
]


def _add_cors_to_response(response, origin: str | None):
    if origin and origin in _frontend_origins:
        response.headers.setdefault("Access-Control-Allow-Origin", origin)
        response.headers.setdefault("Access-Control-Allow-Credentials", "true")


class EnsureCORSHeadersMiddleware:
    """纯 ASGI 中间件：给响应补 CORS，且不缓冲 StreamingResponse（避免 SSE 被截断）。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        origin = None
        for key, value in scope.get("headers") or []:
            if key == b"origin":
                origin = value.decode("latin-1")
                break

        response_started = False

        async def send_with_cors(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                if origin and origin in _frontend_origins:
                    headers = MutableHeaders(scope=message)
                    headers.setdefault("access-control-allow-origin", origin)
                    headers.setdefault("access-control-allow-credentials", "true")
            await send(message)

        try:
            await self.app(scope, receive, send_with_cors)
        except Exception as e:
            logger.exception("未捕获异常: %s", e)
            # 流式响应头已发出时不能再发新的 response.start，否则浏览器会报
            # net::ERR_INCOMPLETE_CHUNKED_ENCODING
            if response_started:
                try:
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                except Exception:
                    pass
                return
            body = _json.dumps(
                {"detail": "Internal server error", "error": str(e)},
                ensure_ascii=False,
            ).encode("utf-8")
            headers = [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
            ]
            if origin and origin in _frontend_origins:
                headers.append((b"access-control-allow-origin", origin.encode("latin-1")))
                headers.append((b"access-control-allow-credentials", b"true"))
            await send({"type": "http.response.start", "status": 500, "headers": headers})
            await send({"type": "http.response.body", "body": body})


app.add_middleware(EnsureCORSHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_frontend_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# 注册路由
app.include_router(auth.router)
app.include_router(projects.router)
app.include_router(ai.router)
app.include_router(search.router)
app.include_router(export.router)
app.include_router(import_project.router)
app.include_router(templates.router)
app.include_router(versions.router)
app.include_router(extract.router)
app.include_router(system.router)
# app.include_router(rag.router)  # RAG 功能已移除
app.include_router(dashboard.router)
app.include_router(hot_topics.router)
app.include_router(brainstorm.router)
app.include_router(hot_topics_compat.router)
app.include_router(brainstorm_compat.router)
app.include_router(copywriting_compat.router)
app.include_router(publish.router)
app.include_router(ai_story_generator.router)
app.include_router(long_article.router)
app.include_router(auto_write.router)
app.include_router(style_agents.router)
app.include_router(project_agent.router)

app.mount("/static", StaticFiles(directory=static_dir), name="static")

@app.get("/")
def root():
    return {"message": "墨心 API · AI 辅助写作", "version": "2.0.0"}

@app.api_route("/auth/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def auth_compat_redirect(path: str):
    """
    兼容旧地址：/auth/* -> /api/auth/*
    使用 307 以保留方法（尤其是 POST /auth/login）。
    """
    return RedirectResponse(url=f"/api/auth/{path}", status_code=307)

@app.get("/health")
@app.get("/api/health")
def health():
    return {"status": "ok"}

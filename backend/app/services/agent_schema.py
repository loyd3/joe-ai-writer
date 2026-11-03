"""Additive upgrade for deployments created before conversational messages.

Only adds a nullable column; existing records remain untouched. Rollback of
application code does not require dropping the column.
"""
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError


_LIST_INDEXES = {
    "ix_agent_runs_project_user_created": ("project_id", "user_id", "created_at"),
    "ix_agent_runs_user_scope_created": ("user_id", "scope", "created_at"),
    "ix_agent_runs_conversation_created": ("conversation_id", "created_at"),
}


def ensure_agent_run_list_indexes(engine):
    """旧库补上列表/会话排序索引。create_all 不会给已存在的表加索引。"""
    inspector = inspect(engine)
    if not inspector.has_table("agent_runs"):
        return
    columns = {column["name"] for column in inspector.get_columns("agent_runs")}
    existing = {index["name"] for index in inspector.get_indexes("agent_runs")}
    with engine.begin() as connection:
        for name, index_columns in _LIST_INDEXES.items():
            if name in existing or not set(index_columns).issubset(columns):
                continue
            quoted = ", ".join(index_columns)
            connection.execute(text(f"CREATE INDEX {name} ON agent_runs ({quoted})"))
            existing.add(name)


def ensure_agent_messages(engine):
    """Run before API/standalone workers access the AgentRun ORM model."""
    inspector = inspect(engine)
    if not inspector.has_table('agent_runs'):
        return
    if 'messages' in {column['name'] for column in inspector.get_columns('agent_runs')}:
        return
    try:
        with engine.begin() as connection:
            connection.execute(text('ALTER TABLE agent_runs ADD COLUMN messages JSON NULL'))
    except DBAPIError:
        # Concurrent application startups may both observe the missing column.
        # Suppress only the expected duplicate-column race, never permissions or
        # other DDL failures: callers must not start the worker on a bad schema.
        if 'messages' not in {column['name'] for column in inspect(engine).get_columns('agent_runs')}:
            raise

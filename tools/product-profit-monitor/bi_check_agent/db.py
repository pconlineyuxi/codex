from __future__ import annotations

import os
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from time import monotonic
from typing import Any

import pandas as pd
from dotenv import load_dotenv

load_dotenv()
_query_timezone=ContextVar('profit_query_timezone',default='America/New_York')
_statement_deadline=ContextVar('profit_statement_deadline',default=None)
_read_snapshot=ContextVar('profit_read_snapshot',default=None)


class QueryTimeout(RuntimeError):
    """PostgreSQL ended the read at its statement time limit."""


@contextmanager
def source_timezone():
    """Odoo's live view casts naive UTC through the session timezone.

    Evaluate that source in UTC, matching its materialization semantics; its
    explicit US/Eastern expression still returns New York business timestamps.
    The exact materialized timestamp must also match before any verification.
    """
    token=_query_timezone.set('UTC')
    try:yield
    finally:_query_timezone.reset(token)


@contextmanager
def statement_deadline(seconds):
    existing=_statement_deadline.get()
    deadline=monotonic()+seconds
    token=_statement_deadline.set(min(existing,deadline) if existing is not None else deadline)
    try: yield
    finally: _statement_deadline.reset(token)


@contextmanager
def read_snapshot():
    """Keep multiple evidence statements in one repeatable-read transaction."""
    with ExitStack() as stack:
        token=_read_snapshot.set({'stack':stack,'connection':None})
        try:
            yield
        finally:
            _read_snapshot.reset(token)


def get_engine():
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        return None
    from sqlalchemy import create_engine
    return create_engine(database_url,pool_pre_ping=True,connect_args={
        'connect_timeout':int(os.getenv('QUERY_CONNECT_TIMEOUT_SECONDS','10')),
    })


def run_query(sql: str, params: dict[str, Any]) -> pd.DataFrame:
    from sqlalchemy import text
    if not os.getenv('DATABASE_URL','').strip():
        raise RuntimeError("未配置 DATABASE_URL，真实查询未执行。请配置只读连接或选择演示模式。")
    context=_read_snapshot.get()
    resources=nullcontext(context['stack']) if context is not None else ExitStack()
    try:
        with resources as stack:
            conn=context['connection'] if context is not None else None
            if conn is None:
                engine=get_engine()
                stack.callback(engine.dispose)
                conn=stack.enter_context(engine.connect()).execution_options(isolation_level="REPEATABLE READ")
                stack.enter_context(conn.begin())
                conn.execute(text("SET TRANSACTION READ ONLY"))
                if context is not None:
                    context['connection']=conn
                conn.execute(text("SET LOCAL TIME ZONE 'UTC'" if _query_timezone.get()=='UTC' else "SET LOCAL TIME ZONE 'America/New_York'"))
            timeout = int(os.getenv('QUERY_TIMEOUT_SECONDS','60'))
            if timeout < 1:
                raise ValueError('QUERY_TIMEOUT_SECONDS 必须为正数')
            deadline=_statement_deadline.get()
            if deadline is not None:
                timeout=min(timeout,deadline-monotonic())
                if timeout<=0:
                    raise QueryTimeout('数据库读取超过语句时限。')
            conn.execute(text("SELECT set_config('statement_timeout', :timeout, true)"),
                         {'timeout':f'{max(1,int(timeout*1000))}ms'})
            return pd.read_sql(text(sql), conn, params=params)
    except QueryTimeout:
        raise
    except Exception as exc:
        cause=exc
        while cause is not None:
            driver_error=getattr(cause,'orig',cause)
            if getattr(driver_error,'pgcode',None)=='57014':
                raise QueryTimeout('数据库读取超过语句时限。') from None
            cause=cause.__cause__
        raise RuntimeError("数据库查询未完成，请检查连接、只读权限、字段和查询时限。") from None

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import pandas as pd
from dotenv import load_dotenv

load_dotenv()
_query_timezone=ContextVar('profit_query_timezone',default='America/New_York')
_statement_deadline=ContextVar('profit_statement_deadline',default=None)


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
    token=_statement_deadline.set(seconds)
    try: yield
    finally: _statement_deadline.reset(token)


def get_engine():
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        return None
    from sqlalchemy import create_engine
    return create_engine(database_url,pool_pre_ping=True,connect_args={
        'connect_timeout':int(os.getenv('QUERY_CONNECT_TIMEOUT_SECONDS','10')),
    })


def run_query(sql: str, params: dict[str, Any]) -> pd.DataFrame:
    engine = get_engine()
    if engine is None:
        raise RuntimeError("未配置 DATABASE_URL，真实查询未执行。请配置只读连接或选择演示模式。")
    from sqlalchemy import text
    try:
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                conn.execute(text("SET TRANSACTION READ ONLY"))
                timeout = int(os.getenv('QUERY_TIMEOUT_SECONDS','60'))
                if timeout < 1:
                    raise ValueError('QUERY_TIMEOUT_SECONDS 必须为正数')
                if _statement_deadline.get() is not None:
                    timeout=min(timeout,_statement_deadline.get())
                conn.execute(text("SELECT set_config('statement_timeout', :timeout, true)"),
                             {'timeout':f'{max(1,int(timeout*1000))}ms'})
                conn.execute(text("SET LOCAL TIME ZONE 'UTC'" if _query_timezone.get()=='UTC' else "SET LOCAL TIME ZONE 'America/New_York'"))
                return pd.read_sql(text(sql), conn, params=params)
    except Exception as exc:
        cause=exc
        while cause is not None:
            driver_error=getattr(cause,'orig',cause)
            if getattr(driver_error,'pgcode',None)=='57014':
                raise QueryTimeout('数据库读取超过语句时限。') from None
            cause=cause.__cause__
        raise RuntimeError("数据库查询未完成，请检查连接、只读权限、字段和查询时限。") from None
    finally:
        engine.dispose()

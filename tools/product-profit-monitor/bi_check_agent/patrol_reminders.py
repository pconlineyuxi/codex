"""Operator decisions shared by the browser and the Codex patrol.

The audit log has its own short transaction. A long source read must never
prevent an operator from changing a reminder or overwrite their decision.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
import re
import sqlite3

CASE_ID = re.compile(r'[a-f0-9]{64}')


def _path(mode_dir):
    return mode_dir / 'reminder-actions.sqlite3'


@contextmanager
def _connect(path, *, writable=False):
    if writable:
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
    uri = path.resolve().as_uri() + ('?mode=rw' if writable else '?mode=ro')
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            yield connection


def _read(mode_dir, sql, params=()):
    path = _path(mode_dir)
    if not path.exists():
        return []
    with _connect(path) as connection:
        # The file may have been created while the first action is committing.
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='actions' AND type='table'").fetchone():
            return []
        return [dict(row) for row in connection.execute(sql, params)]


def decisions(mode_dir):
    return {row['case_id']: row for row in _read(mode_dir, """
        SELECT a.*
        FROM actions a
        JOIN (SELECT MAX(seq) AS seq FROM actions GROUP BY case_id) latest USING (seq)
    """)}


def audit(mode_dir, case_id):
    return _read(mode_dir, 'SELECT ignored, reason, actor, at FROM actions WHERE case_id=? ORDER BY seq DESC', (case_id,))


def change(mode_dir, case_id, *, ignore, actor, reason='', expected_seq=None):
    from bi_check_agent.patrol_tracking import load_state

    case = load_state(mode_dir)['cases'].get(case_id) if CASE_ID.fullmatch(case_id) else None
    if case is None:
        raise ValueError('这条历史问题不存在，请重新打开巡检记录。')
    reason, actor = reason.strip(), actor.strip()
    if not actor or (ignore and not reason) or len(reason) > 500:
        raise ValueError('请填写忽略原因（1–500 字）。')
    with _connect(_path(mode_dir), writable=True) as connection:
        connection.execute('BEGIN IMMEDIATE')
        connection.execute("""
            CREATE TABLE IF NOT EXISTS actions (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id TEXT NOT NULL, ignored INTEGER NOT NULL CHECK(ignored IN (0,1)),
                reason TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL, member_keys TEXT NOT NULL,
                legacy_references TEXT NOT NULL DEFAULT '[]'
            )
        """)
        columns = {row['name'] for row in connection.execute('PRAGMA table_info(actions)')}
        if 'legacy_references' not in columns:
            connection.execute("ALTER TABLE actions ADD COLUMN legacy_references TEXT NOT NULL DEFAULT '[]'")
        connection.execute('CREATE INDEX IF NOT EXISTS actions_case_seq ON actions(case_id, seq)')
        previous = connection.execute(
            'SELECT seq, ignored FROM actions WHERE case_id=? ORDER BY seq DESC LIMIT 1', (case_id,),
        ).fetchone()
        if bool(previous and previous['ignored']) == ignore:
            return False
        if (previous['seq'] if previous else None) != expected_seq:
            raise ValueError('另一会话已更新这条问题，请刷新后再操作。')
        has_old_identity = case['identity_kind']=='legacy_group' and 'legacy_member_keys' not in case
        references = (case.get('order_numbers') or []) if ignore and has_old_identity else []
        connection.execute('INSERT INTO actions(case_id,ignored,reason,actor,at,member_keys,legacy_references) VALUES (?,?,?,?,?,?,?)',
            (case_id, int(ignore), reason if ignore else '', actor, datetime.now(timezone.utc).isoformat(),
             json.dumps(case.get('legacy_member_keys', []) if ignore else []), json.dumps(references)))
        return True


def current_notification(notification, latest_decisions):
    """Reapply decisions even to an older run, including ignores after that run."""
    items = [
        item for item in notification.get('items', [])
        if not (decision := latest_decisions.get(item.get('case_id'))) or (
            not decision['ignored'] and decision['seq'] == item.get('reminder_action_seq')
        )
    ]
    health = notification.get('health_changes', {})
    return {**notification, 'should_notify': bool(items or health), 'items': items}

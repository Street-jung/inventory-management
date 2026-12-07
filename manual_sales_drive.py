"""Drive persistence for the existing transactional sales ledger."""
import json
import os
import sqlite3
from contextlib import contextmanager
from urllib.request import Request, urlopen

try:
    from .manual_sales_store import SQLiteManualSalesStore, ManualSalesError
except ImportError:
    from manual_sales_store import SQLiteManualSalesStore, ManualSalesError


TABLES = dict(sales=7, events=9, idempotency=7, online_links=5,
              reflection_queue=4, idempotency_abandonments=3)


def configured():
    return all(os.getenv(key, '').strip() for key in
               ('GOOGLE_APPS_SCRIPT_URL', 'GOOGLE_APPS_SCRIPT_TOKEN'))


def request_drive(action, payload=None):
    request = Request(os.environ['GOOGLE_APPS_SCRIPT_URL'],
                      json.dumps(dict(action=action, payload=payload or {},
                                      token=os.environ['GOOGLE_APPS_SCRIPT_TOKEN'])).encode(),
                      {'Content-Type': 'application/json'})
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def validate_snapshot(result):
    if not isinstance(result, dict) or result.get('success') is not True or not isinstance(result.get('version'), str):
        raise ValueError('invalid Drive ledger response')
    tables = result.get('tables')
    if not isinstance(tables, dict) or set(tables) != set(TABLES):
        raise ValueError('invalid Drive ledger tables')
    for name, width in TABLES.items():
        rows = tables[name]
        if not isinstance(rows, list) or any(not isinstance(row, list) or len(row) != width for row in rows):
            raise ValueError('invalid Drive ledger rows')
    return tables


class DriveManualSalesStore(SQLiteManualSalesStore):
    """Run shared ledger operations in memory, then commit with Drive version checking."""

    def __init__(self, transport=None):
        self.transport = transport or request_drive

    @contextmanager
    def transaction(self):
        conn = sqlite3.connect(':memory:')
        conn.row_factory = sqlite3.Row
        try:
            snapshot = self.transport('manual_sales_load')
            tables = validate_snapshot(snapshot)
            conn.execute('PRAGMA foreign_keys=ON')
            for statement in (*self.SCHEMA, *self.RESOLUTION_SCHEMA):
                conn.execute(statement)
            for name, width in TABLES.items():
                conn.executemany(f"INSERT INTO {name} VALUES ({','.join('?' * width)})", tables[name])
            before = conn.total_changes
            yield conn
            if conn.total_changes == before:
                return
            updated = {name: [list(row) for row in conn.execute(f'SELECT * FROM {name}')]
                       for name in TABLES}
            result = self.transport('manual_sales_save', dict(version=snapshot['version'], tables=updated))
            if isinstance(result, dict) and result.get('code') == 'MANUAL_SALES_DRIVE_CONFLICT':
                raise ManualSalesError(409, 'MANUAL_SALES_DRIVE_CONFLICT', '다른 저장이 먼저 완료되었습니다. 같은 요청 키로 다시 확인하세요.')
            validate_snapshot(result)
            if result['version'] == snapshot['version'] or result['tables'] != updated:
                raise ValueError('invalid Drive commit receipt')
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError):
            raise ManualSalesError(503, 'STORAGE_UNAVAILABLE', '수기 매출 저장 결과를 확인할 수 없습니다. 같은 요청 키로 확인하세요.') from None
        finally:
            conn.close()

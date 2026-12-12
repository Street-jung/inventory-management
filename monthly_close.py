"""Immutable monthly P&L close journal. No network calls in this module.

The archive stores one JSON envelope per event, including the original XLSX bytes.
An event is visible only after the whole envelope has been committed.
"""
from __future__ import annotations

import base64
import calendar
import hashlib
import json
import os
import re
import uuid
import urllib.request
import zipfile
from io import BytesIO
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

ROOT = Path(__file__).resolve().parents[1]


MAX_REQUEST_BYTES = 4 * 1024 * 1024  # conservative GAS POST budget, including base64 and JSON
MAX_XLSX_BYTES = 2 * 1024 * 1024
MONTH_RE = re.compile(r'^\d{4}-(0[1-9]|1[0-2])$')
KST = timezone(timedelta(hours=9))
REASONS_KO = {
    'AGENCY_EXTRA_SETTLEMENT_MISSING': '플랜디에이 추가 정산서 대기',
    'AGENCY_SETTLEMENT_MISSING': '쿠팡 대행 정산 자료 없음',
    'GAEMI_FILE_MISSING': '개미창고 정산 파일 없음',
    'BANK_MONTH_END_MISSING': '은행 자료가 월말까지 없음',
    'HOMETAX_SALES_MONTH_END_MISSING': '홈택스 매출 자료가 월말까지 없음',
    'HOMETAX_PURCHASE_MONTH_END_MISSING': '홈택스 매입 자료가 월말까지 없음',
    'MONTH_NOT_COMPLETE': '월 손익 계산이 완료되지 않음',
    'AGENCY_STATEMENT_MISSING': '플랜디에이 정산서 없음',
    'PNL_XLSX_MISSING': '손익결산서 xlsx 없음',
    'PRODUCT_LOGISTICS_MISSING': '미입력 물류비 확인 필요',
    'PNL_XLSX_MISMATCH': '손익결산서 금액 또는 산정 기준 불일치',
    'CLOSE_ARCHIVE_UNAVAILABLE': '확정 보관소를 읽을 수 없음',
    'CLOSE_CANDIDATE_STALE': '확정 해제 후 새 결산 후보 생성 필요',
}


class CloseError(RuntimeError):
    pass


def sha(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def canonical(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def month_end(month: str) -> str:
    if not MONTH_RE.fullmatch(month):
        raise CloseError('invalid_month')
    year, mm = map(int, month.split('-'))
    return f'{month}-{calendar.monthrange(year, mm)[1]:02d}'


def eligibility(row: dict, metadata: dict, statement_exists: bool) -> list[str]:
    month = row.get('month', '')
    end = month_end(month)
    reasons = list(row.get('expense_policy_reason_codes') or [])
    if row.get('close_status') == 'confirmed':
        reasons.append('CLOSE_CANDIDATE_STALE')
    if not statement_exists:
        reasons.append('AGENCY_STATEMENT_MISSING')
    if (row.get('expense_policy_status') != 'complete' or row.get('data_status') != 'settled'
            or row.get('provisional') or row.get('contribution_profit') is None):
        reasons.append('MONTH_NOT_COMPLETE')
    if row.get('logistics_missing_count'):
        reasons.append('PRODUCT_LOGISTICS_MISSING')
    coverage = metadata.get('upload_status') or {}
    for kind, code in (('bank', 'BANK_MONTH_END_MISSING'),
                       ('hometax_sales', 'HOMETAX_SALES_MONTH_END_MISSING'),
                       ('hometax_purchase', 'HOMETAX_PURCHASE_MONTH_END_MISSING')):
        if str((coverage.get(kind) or {}).get('as_of') or '') < end:
            reasons.append(code)
    return sorted(set(reasons))


def statement_path(month: str, root: Path = ROOT) -> Path | None:
    year, mm = map(int, month.split('-'))
    folder = root / 'raw_data' / 'sales' / 'coupang'
    files = sorted(p for p in folder.glob('*정산*.xlsx')
                   if re.match(rf'^(?:{year}년\s*0?{mm}월|{month})(?:\D|$)', p.stem))
    return files[0] if files else None


def evidence_hashes(row: dict, metadata: dict, root: Path = ROOT) -> tuple[dict, str]:
    master = root / 'master_data' / '오키드상품정보.xlsx'
    evidence = row.get('close_evidence') or {}
    if os.environ.get('RENDER') or not master.is_file():
        if re.fullmatch('[0-9a-f]{64}', str(evidence.get('master_sha256', ''))) and isinstance(evidence.get('source_sha256'), dict):
            return evidence['source_sha256'], evidence['master_sha256']
        raise CloseError('master_missing')
    candidates = set(row.get('sources') or [])
    candidates.update(str(p) for folder in ('raw_data/bank', 'raw_data/hometax', 'raw_data/costs/gaemi')
                      for p in (root / folder).glob('*') if p.is_file())
    candidates.update(str(root / name) for name in ('master_data/손익_비용반영정책.xlsx',
                                                   'raw_data/costs/monthly_expense/월비용.xlsx'))
    statement = statement_path(row['month'], root)
    if statement:
        candidates.add(str(statement))
    hashes = {}
    for name in candidates:
        path = Path(name)
        if not path.is_absolute():
            path = root / path
        if path.is_file():
            hashes[str(path)] = sha(path.read_bytes())
    return dict(sorted(hashes.items())), sha(master.read_bytes())


def _seal(body: dict) -> dict:
    summary = {k: v for k, v in body.items() if k != 'xlsx_base64'}
    body = dict(body, view_sha256=sha(canonical(summary)))
    return dict(body, event_sha256=sha(canonical(body)))


def _verify_view(event: dict, month: str) -> None:
    if event.get('month') != month or event.get('kind') not in ('confirm', 'release'):
        raise CloseError('archive_invalid')
    summary = {k: v for k, v in event.items()
               if k not in ('xlsx_base64', 'event_sha256', 'view_sha256')}
    if event.get('view_sha256') != sha(canonical(summary)):
        raise CloseError('archive_view_hash_mismatch')
    if event['kind'] == 'confirm' and (not isinstance(event.get('row'), dict)
                                     or event['row'].get('month') != month
                                     or not re.fullmatch('[0-9a-f]{64}', str(event.get('xlsx_sha256', '')))):
        raise CloseError('archive_invalid')


def _verify(event: dict, month: str) -> None:
    _verify_view(event, month)
    body = {k: v for k, v in event.items() if k != 'event_sha256'}
    if event.get('event_sha256') != sha(canonical(body)):
        raise CloseError('archive_hash_mismatch')
    if event['kind'] == 'confirm':
        try:
            blob = base64.b64decode(event['xlsx_base64'], validate=True)
            if sha(blob) != event['xlsx_sha256'] or event['row']['month'] != month or not zipfile.is_zipfile(BytesIO(blob)):
                raise ValueError
        except (KeyError, ValueError, TypeError) as exc:
            raise CloseError('archive_xlsx_invalid') from exc


class CloseStore(Protocol):
    def events(self, month: str) -> list[dict]: ...
    def append(self, event: dict, expected_head: str | None) -> None: ...
    def overview(self, months: list[str]) -> dict[str, list[dict]]: ...
    def record(self, month: str, event_id: str) -> dict: ...


class LocalCloseStore:
    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def events(self, month: str) -> list[dict]:
        month_end(month)
        folder = self.directory / month
        try:
            events = [json.loads(p.read_text(encoding='utf-8')) for p in sorted(folder.glob('*.json'))]
        except (OSError, ValueError) as exc:
            raise CloseError('archive_read_failed') from exc
        return events

    def overview(self, months: list[str]) -> dict[str, list[dict]]:
        return {month: [{k: v for k, v in event.items() if k != 'xlsx_base64'}
                        for event in self.events(month)] for month in months}

    def record(self, month: str, event_id: str) -> dict:
        month_end(month)
        if not re.fullmatch(r'[0-9A-Za-z_.+]{20,90}', event_id):
            raise CloseError('archive_invalid')
        try:
            return json.loads((self.directory / month / (event_id + '.json')).read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise CloseError('archive_read_failed') from exc

    def append(self, event: dict, expected_head: str | None) -> None:
        month = event['month']
        folder = self.directory / month
        folder.mkdir(parents=True, exist_ok=True)
        present = self.events(month)
        if (present[-1]['id'] if present else None) != expected_head:
            raise CloseError('archive_conflict')
        target = folder / (event['id'] + '.json')
        staging = folder / (event['id'] + '.tmp')
        try:
            with staging.open('x', encoding='utf-8') as stream:
                json.dump(event, stream, ensure_ascii=False, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            if target.exists():
                raise CloseError('archive_conflict')
            staging.rename(target)
        except FileExistsError as exc:
            raise CloseError('archive_conflict') from exc


class GasCloseStore:
    def __init__(self, caller):
        self.caller = caller

    def events(self, month: str) -> list[dict]:
        result = self.caller('pnl_close_load', {'month': month})
        if not result.get('success') or not isinstance(result.get('records'), list):
            raise CloseError('archive_read_failed')
        return [self._full(record) for record in result['records']]

    def overview(self, months: list[str]) -> dict[str, list[dict]]:
        result = self.caller('pnl_close_overview', {'months': months})
        if not result.get('success') or not isinstance(result.get('records'), dict):
            raise CloseError('archive_read_failed')
        return {month: [self._summary(record) for record in records]
                for month, records in result['records'].items()}

    def record(self, month: str, event_id: str) -> dict:
        result = self.caller('pnl_close_get', {'month': month, 'id': event_id})
        if not result.get('success') or not isinstance(result.get('record'), dict):
            raise CloseError('archive_read_failed')
        return self._full(result['record'])

    @staticmethod
    def _summary(record: dict) -> dict:
        try:
            raw = record['view_json']
            digest = record['view_sha256']
            if not isinstance(raw, str) or sha(raw.encode('utf-8')) != digest:
                raise ValueError
            summary = json.loads(raw)
            if not isinstance(summary, dict):
                raise ValueError
            return dict(summary, view_sha256=digest, event_sha256=record['event_sha256'])
        except (KeyError, TypeError, ValueError) as exc:
            raise CloseError('archive_read_failed') from exc

    @classmethod
    def _full(cls, record: dict) -> dict:
        try:
            raw = record['body_json']
            if not isinstance(raw, str) or sha(raw.encode('utf-8')) != record['event_sha256']:
                raise ValueError
            body = json.loads(raw)
            if not isinstance(body, dict) or body.get('view_sha256') != record['view_sha256']:
                raise ValueError
            if cls._summary(record) != dict(
                    {k: v for k, v in body.items() if k not in ('xlsx_base64', 'view_sha256')},
                    view_sha256=record['view_sha256'], event_sha256=record['event_sha256']):
                raise ValueError
            return dict(body, event_sha256=record['event_sha256'])
        except (KeyError, TypeError, ValueError) as exc:
            raise CloseError('archive_read_failed') from exc

    def append(self, event: dict, expected_head: str | None) -> None:
        view = {k: v for k, v in event.items()
                if k not in ('xlsx_base64', 'view_sha256', 'event_sha256')}
        body = {k: v for k, v in event.items() if k != 'event_sha256'}
        payload = {'body_json': canonical(body).decode('utf-8'),
                   'view_json': canonical(view).decode('utf-8'),
                   'view_sha256': event['view_sha256'],
                   'event_sha256': event['event_sha256'],
                   'expected_head': expected_head}
        if len(canonical(payload)) > MAX_REQUEST_BYTES:
            raise CloseError('archive_request_too_large')
        result = self.caller('pnl_close_append', payload)
        if not result.get('success') or result.get('id') != event['id']:
            raise CloseError('archive_write_failed')


def store_from_environment() -> CloseStore:
    """Operational generators and the web app use the same durable authority."""
    local = os.environ.get('PNL_CLOSE_LOCAL_DIR')
    if local:
        return LocalCloseStore(Path(local))
    url = os.environ.get('GOOGLE_APPS_SCRIPT_URL')
    token = os.environ.get('GOOGLE_APPS_SCRIPT_TOKEN')
    if url and token:
        def call(action, payload):
            body = canonical({'action': action, 'payload': payload, 'token': token})
            if len(body) > MAX_REQUEST_BYTES:
                raise CloseError('archive_request_too_large')
            req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'}, method='POST')
            with urllib.request.urlopen(req, timeout=20) as response:
                return json.load(response)
        return GasCloseStore(call)
    if os.environ.get('RENDER'):
        raise CloseError('archive_not_configured')
    return LocalCloseStore(ROOT / 'private' / 'automation' / 'pnl_close')


def load_state(store: CloseStore, month: str) -> dict:
    events = store.events(month)
    previous = None
    active = None
    for event in events:
        _verify(event, month)
        if event.get('previous_id') != previous:
            raise CloseError('archive_chain_invalid')
        if event['kind'] == 'confirm':
            if active is not None:
                raise CloseError('archive_chain_invalid')
            active = event
        else:
            if active is None or not event.get('reason'):
                raise CloseError('archive_chain_invalid')
            active = None
        previous = event['id']
    return {'head': previous, 'active': active, 'count': len(events)}


def overview_states(store: CloseStore, months: list[str]) -> dict[str, dict]:
    """One store read for every requested month; XLSX bytes never enter this result."""
    if len(months) != len(set(months)) or len(months) > 48:
        raise CloseError('archive_invalid_months')
    for month in months:
        month_end(month)
    grouped = store.overview(months)
    if not isinstance(grouped, dict) or set(grouped) != set(months):
        raise CloseError('archive_read_failed')
    states = {}
    for month in months:
        events = grouped[month]
        if not isinstance(events, list):
            raise CloseError('archive_read_failed')
        previous = None
        active = None
        for event in events:
            if not isinstance(event, dict) or 'xlsx_base64' in event:
                raise CloseError('archive_overview_invalid')
            _verify_view(event, month)
            if event.get('previous_id') != previous:
                raise CloseError('archive_chain_invalid')
            if event['kind'] == 'confirm':
                if active is not None:
                    raise CloseError('archive_chain_invalid')
                active = event
            else:
                if active is None or not event.get('reason'):
                    raise CloseError('archive_chain_invalid')
                active = None
            previous = event['id']
        states[month] = dict(head=previous, active=active, count=len(events))
    return states


def confirmed_workbook(store: CloseStore, month: str, active: dict) -> bytes:
    event = store.record(month, active['id'])
    _verify(event, month)
    if event['id'] != active['id'] or event['event_sha256'] != active['event_sha256']:
        raise CloseError('archive_record_mismatch')
    return base64.b64decode(event['xlsx_base64'], validate=True)


def hidden_row(month: str, code: str) -> dict:
    """Do not retain any computed monthly P&L amount after an archive error."""
    if code not in ('CLOSE_ARCHIVE_UNAVAILABLE', 'CLOSE_CANDIDATE_STALE'):
        raise CloseError('invalid_close_code')
    return dict(month=month, revenue=None, cost=None, fees=None, contribution_profit=None,
                profit=None, margin_pct=None, mom_growth_pct=None,
                estimated_real_profit=None, estimated_real_margin_pct=None,
                total_quantity=None, active_sku_count=None,
                b2b_deposit_total=None, food_sga_withdrawal_total=None,
                expense_policy=None, data_status='unavailable', provisional=True,
                close_status='unavailable' if code == 'CLOSE_ARCHIVE_UNAVAILABLE' else 'rebuild_required',
                close_error_code=code, close_reason_codes=[code], message=REASONS_KO[code])


def _verify_reclassified_workbook(workbook: bytes, row: dict) -> None:
    from openpyxl import load_workbook

    try:
        book = load_workbook(BytesIO(workbook), read_only=True, data_only=True)
        try:
            summary = book['월간손익']
            totals = next(values for values in summary.values if values[0] == '전체 합계')
            actual = (totals[1], totals[2], totals[4], totals[5])
            expected = tuple(row.get(key) for key in ('revenue', 'cost', 'fees', 'contribution_profit'))
            if (book['비용정책']['B3'].value == row['pnl_basis']
                    and str(summary['A1'].value).startswith(row['month'] + ' ') and actual == expected):
                return
        finally:
            book.close()
    except (OSError, ValueError, KeyError, IndexError, StopIteration, zipfile.BadZipFile):
        pass
    raise CloseError('PNL_XLSX_MISMATCH')


def confirm(store: CloseStore, row: dict, metadata: dict, workbook: bytes, *, root: Path = ROOT,
            now: datetime | None = None) -> dict:
    month = row['month']
    if load_state(store, month)['active'] is not None:
        raise CloseError('already_confirmed')
    statement_present = statement_path(month, root) is not None or bool((row.get('close_evidence') or {}).get('statement_sha256'))
    reasons = eligibility(row, metadata, statement_present)
    if reasons:
        raise CloseError(','.join(reasons))
    if not workbook:
        raise CloseError('PNL_XLSX_MISSING')
    if len(workbook) > MAX_XLSX_BYTES:
        raise CloseError('archive_xlsx_too_large')
    if not zipfile.is_zipfile(BytesIO(workbook)):
        raise CloseError('archive_xlsx_invalid')
    if row.get('pnl_basis') == 'purchase_logistics_v1':
        _verify_reclassified_workbook(workbook, row)
    state = load_state(store, month)
    at = (now or datetime.now(timezone.utc)).astimezone(KST).isoformat()
    hashes, master_sha = evidence_hashes(row, metadata, root)
    supplied = row.get('close_evidence') or {}
    if supplied and (supplied.get('master_sha256') != master_sha or
                     supplied.get('source_sha256') != hashes):
        raise CloseError('evidence_changed_since_calculation')
    event = _seal(dict(id=f"{state['count']:06d}_" + at.replace(':', '').replace('-', '').replace('+', '') + '_' + uuid.uuid4().hex[:12],
                       month=month, kind='confirm', at=at, previous_id=state['head'],
                       row=row, master_sha256=master_sha,
                       source_sha256=hashes,
                       xlsx_sha256=sha(workbook), xlsx_base64=base64.b64encode(workbook).decode('ascii')))
    if len(canonical({'event': event, 'expected_head': state['head']})) > MAX_REQUEST_BYTES:
        raise CloseError('archive_request_too_large')
    store.append(event, state['head'])
    verified = load_state(store, month)['active']
    if verified is None or verified['id'] != event['id']:
        raise CloseError('archive_verify_failed')
    return verified


def release(store: CloseStore, month: str, reason: str, *, now: datetime | None = None) -> dict:
    state = load_state(store, month)
    if state['active'] is None or not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise CloseError('release_invalid')
    at = (now or datetime.now(timezone.utc)).astimezone(KST).isoformat()
    event = _seal(dict(id=f"{state['count']:06d}_" + at.replace(':', '').replace('-', '').replace('+', '') + '_' + uuid.uuid4().hex[:12],
                       month=month, kind='release', at=at, previous_id=state['head'], reason=reason.strip()))
    store.append(event, state['head'])
    if load_state(store, month)['active'] is not None:
        raise CloseError('archive_verify_failed')
    return event


def overlay(data: dict, store: CloseStore) -> dict:
    """Candidate path: preserve verified closes and mark a released stale row for rebuild."""
    out = json.loads(json.dumps(data, ensure_ascii=False))
    for row in out.get('monthly_series') or []:
        state = load_state(store, row['month'])
        active = state['active']
        if active:
            row.clear()
            row.update(active['row'])
            row['close_status'] = 'confirmed'
            row['closed_at'] = active['at']
        elif row.get('close_status') == 'confirmed':
            stale_month = row['month']
            row.clear()
            row.update(hidden_row(stale_month, 'CLOSE_CANDIDATE_STALE'))
    if isinstance(out.get('sales_profit'), dict):
        out['sales_profit']['monthly_series'] = out.get('monthly_series')
    return out


def profit_rollup(months: list[dict]) -> dict:
    valid = [row for row in months if row['profit'] is not None]
    settled = [row for row in valid if row['data_status'] == 'settled']
    return dict(profit=sum(row['profit'] for row in valid) if len(valid) == len(months) and months else None,
                included_months=[row['month'] for row in months],
                unavailable_months=[row['month'] for row in months if row['profit'] is None],
                confirmed_partial_profit=sum(row['profit'] for row in settled) if settled else None,
                confirmed_months=[row['month'] for row in settled],
                period=dict(start=months[0]['month'], end=months[-1]['month']) if months else None)

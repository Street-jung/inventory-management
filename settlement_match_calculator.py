"""Shared, dependency-free settlement calculation for PC and flat web deployments."""
import calendar
import hashlib
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

KST = timezone(timedelta(hours=9))


def money(value):
    if value is None or str(value).strip() in ('', '-', '—'):
        raise ValueError('금액 또는 수량이 비어 있습니다')
    try:
        result = Decimal(str(value).replace(',', '').replace('원', '').strip())
        if not result.is_finite():
            raise ValueError('유효하지 않은 숫자')
        return result
    except InvalidOperation as exc:
        raise ValueError(f'숫자 변환 실패: {value!r}') from exc

def as_date(value):
    if isinstance(value, datetime):
        return (value.astimezone(KST) if value.tzinfo else value).date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    # '.' and '/' are date separators ONLY in a leading Y.M.D / YY/M/D date; the fractional-seconds dot of an ISO timestamp is left alone.
    dotted = re.match(r'(\d{2,4})[./](\d{1,2})[./](\d{1,2})(?!\d)(.*)$', text, re.S)
    if dotted:
        year = int(dotted[1]) + (2000 if len(dotted[1]) == 2 else 0)
        text = f'{year:04d}-{int(dotted[2]):02d}-{int(dotted[3]):02d}' + dotted[4]
    if re.fullmatch(r'\d{8}', text):
        return datetime.strptime(text, '%Y%m%d').date()
    parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    return (parsed.astimezone(KST) if parsed.tzinfo else parsed).date()


def normalized_party(name):
    return re.sub(r'\s+|주식회사|\(주\)|㈜', '', str(name)).casefold()

def admin_decision(customer, rules, transaction_id=None):
    decisions = rules.get('_admin_decisions', {})
    if transaction_id and 'bank:' + transaction_id in decisions:
        return decisions['bank:' + transaction_id]
    return decisions.get('party:' + normalized_party(customer))

def invoice_classification(customer, rules):
    decision = admin_decision(customer, rules)
    return decision['food_status'] if decision else classify(customer, rules)[0]

def classify(text, rules):
    text = str(text).casefold()
    include = [k for k in rules['include_keywords'] if k.casefold() in text]
    exclude = [k for k in rules['exclude_keywords'] if k.casefold() in text]
    if include and exclude:
        return '미분류(확인필요)', '포함·제외 충돌: ' + ', '.join(include + exclude)
    if exclude:
        return '식품부문 제외', ', '.join(exclude)
    if include:
        return '식품부문 포함', ', '.join(include)
    return '미분류(확인필요)', '키워드 미일치'

def party_key(name, rules):
    # Exact normalized names only: no substring matching of unrelated customers.
    normalize = lambda value: re.sub(r'\s+|주식회사|\(주\)|㈜', '', str(value)).casefold()
    clean = normalize(name)
    aliases = {normalize(k): normalize(v)
               for k, v in rules.get('customer_aliases', {}).items()}
    return aliases.get(clean, clean)

def end_of_next_month(issued):
    year, month = (issued.year + 1, 1) if issued.month == 12 else (issued.year, issued.month + 1)
    return date(year, month, calendar.monthrange(year, month)[1])

def invoice_ledger(bank, sales, purchases, rules, as_of, due_dates=None, bundle_confirmations=None,
                   manual_matches=None):
    """Show food-scope tax invoices with FIFO bank allocations, without altering netting totals."""
    due_dates = due_dates or {}
    def select(invoices, amount_key):
        evidence = {normalized_party(row['customer']) for row in bank
                    if row.get('food_status') == '식품부문 포함' and money(row[amount_key]) > 0
                    and as_date(row['transaction_date']) <= as_of}
        selected = []
        for row in invoices:
            status = invoice_classification(row['customer'], rules)
            name = normalized_party(row['customer'])
            if status == '식품부문 포함':
                selected.append(row)
            elif status == '미분류(확인필요)' and name and name in evidence:
                selected.append(dict(row, inclusion_reason='같은 이름의 식품 포함 통장 거래'))
        return selected

    sales = select(sales, 'deposit_amount')
    purchases = select(purchases, 'withdrawal_amount')
    prepaid_parties = {party_key(name, rules) for name in rules.get('prepaid_topup_vendors', [])}
    prepaid_invoices = {row['invoice_id'] for row in purchases if party_key(row['customer'], rules) in prepaid_parties}
    topups = {row['transaction_id'] for row in bank if party_key(row['customer'], rules) in prepaid_parties}
    offsets = {}
    for customer, policy in rules.get('settlement_rules', {}).items():
        months = sorted({row['issue_date'][:7] for row in sales + purchases
                         if party_key(row['customer'], rules) == party_key(customer, rules)
                         and row['issue_date'][:7] >= policy['netting_start_month']})
        for month in months:
            by_kind = [[row for row in invoices if row['issue_date'][:7] == month
                        and party_key(row['customer'], rules) == party_key(customer, rules)
                        and row['invoice_id'] not in prepaid_invoices]
                       for invoices in (sales, purchases)]
            available = min(*(sum((max(money(row['total_amount']), Decimal(0)) for row in group), Decimal(0))
                              for group in by_kind))
            for group in by_kind:
                remaining_offset = available
                for row in sorted(group, key=lambda item: (item['issue_date'], item['invoice_id'])):
                    used = min(max(money(row['total_amount']), Decimal(0)), remaining_offset)
                    offsets[row['invoice_id']] = used
                    remaining_offset -= used
    result = []
    terms = rules['b2b_payment_terms_days']
    payout_vendors = {party_key(name, rules) for name in rules.get('payout_deducted_fee_vendors', [])}
    manual_matches = manual_matches or {}
    for kind, invoices, amount_key in (('매출', sales, 'deposit_amount'),
                                       ('매입', purchases, 'withdrawal_amount')):
        pool = [dict(row, remaining=money(row[amount_key])) for row in bank
                if as_date(row['transaction_date']) <= as_of and money(row[amount_key]) > 0
                and (kind != '매입' or row['transaction_id'] not in topups)]
        pool.sort(key=lambda row: (row['transaction_date'], row['transaction_id']))
        by_id = {tx['transaction_id']: tx for tx in pool}
        manual_by_invoice = {}
        for inv in invoices:
            invoice_id = inv['invoice_id']
            if inv['issue_date'] > str(as_of) or invoice_id in prepaid_invoices:
                continue
            balance = money(inv['total_amount']) - offsets.get(invoice_id, Decimal(0))
            if kind == '매입' and party_key(inv['customer'], rules) in payout_vendors:
                balance = Decimal(0)
            for tx_id, allocated in manual_matches.get(invoice_id, {}).items():
                tx = by_id.get(tx_id)
                if (tx is None or type(allocated) is not int or allocated <= 0
                        or allocated > min(balance, tx['remaining'])):
                    raise ValueError('SETTLEMENT_MATCH_INVALID_ALLOCATION')
                balance -= allocated
                tx['remaining'] -= allocated
                manual_by_invoice.setdefault(invoice_id, []).append(dict(
                    transaction_id=tx_id, transaction_date=tx['transaction_date'], amount=allocated,
                    manual=True, non_food=tx.get('food_status') != '식품부문 포함'))
        for inv in sorted(invoices, key=lambda row: (bool(row.get('inclusion_reason')), row['issue_date'], row['invoice_id'])):
            issued = as_date(inv['issue_date'])
            if issued > as_of:
                continue
            amount = money(inv['total_amount'])
            default_due = (as_date(inv['explicit_due']) if inv.get('explicit_due') else
                           end_of_next_month(issued) if kind == '매입' and
                           rules.get('purchase_invoice_due_rule', {}).get('default', 'end_of_next_month') == 'end_of_next_month' else
                           end_of_next_month(issued) if kind == '매출' and any(
                               party_key(inv['customer'], rules) == party_key(c, rules)
                               for c in rules.get('settlement_rules', {})) else
                           issued + timedelta(days=terms.get(inv['customer'], terms['기본거래처'])))
            due = as_date(due_dates[inv['invoice_id']]) if inv['invoice_id'] in due_dates else default_due
            offset = offsets.get(inv['invoice_id'], Decimal(0))
            matches = list(manual_by_invoice.get(inv['invoice_id'], []))
            remaining = amount - offset - sum(match['amount'] for match in matches)
            prepaid = kind == '매입' and inv['invoice_id'] in prepaid_invoices
            payout_deducted = (amount - offset if kind == '매입' and not prepaid and amount > 0 and
                               party_key(inv['customer'], rules) in payout_vendors else Decimal(0))
            if payout_deducted or prepaid:
                remaining = Decimal(0)
            outside = rules.get('outside_bank_payments', {}).get(inv['invoice_id']) if kind == '매입' else None
            if outside and as_date(outside['payment_date']) > as_of:
                outside = None
            if remaining > 0:
                for tx in pool:
                    if inv.get('inclusion_reason') and (
                            tx['food_status'] != '식품부문 포함' or
                            normalized_party(tx['customer']) != normalized_party(inv['customer'])):
                        continue
                    if (tx['remaining'] <= 0 or tx['transaction_date'] < inv['issue_date'] or
                            party_key(tx['customer'], rules) != party_key(inv['customer'], rules)):
                        continue
                    allocated = min(remaining, tx['remaining'])
                    tx['remaining'] -= allocated
                    remaining -= allocated
                    matches.append(dict(transaction_date=tx['transaction_date'],
                                        amount=int(allocated), transaction_id=tx['transaction_id']))
                    if not remaining:
                        break
            outside_conflict = bool(outside and outside['amount'] > remaining)
            outside_paid = outside['amount'] if outside and not outside_conflict else 0
            remaining -= outside_paid
            status = ('확인필요' if outside_conflict else '정산완료(선불 충전)' if prepaid else '확인필요' if amount <= 0 else '정산완료(정산금 차감)' if payout_deducted else
                      '정산완료' if not remaining else
                      '일부' if remaining < amount else
                      '미정산-기한 지남' if due < as_of else '미정산-기한 전')
            result.append(dict(invoice_id=inv['invoice_id'], invoice_type=kind,
                               issue_date=inv['issue_date'], customer=inv['customer'],
                               total_amount=int(amount), paid_amount=int(amount - remaining),
                               offset_amount=int(offset), payout_deducted_amount=int(payout_deducted),
                               bank_paid_amount=0 if prepaid else int(amount - offset - payout_deducted - outside_paid - remaining),
                               outstanding_amount=int(remaining), due_date=str(due),
                               status=status, matches=matches,
                               inclusion_reason=inv.get('inclusion_reason', '')))
            if outside:
                result[-1]['outside_bank_payment'] = dict(outside, applied=not outside_conflict)
    # A customs statement can contain amounts without tax invoices. Keep its
    # withdrawal out of ordinary FIFO allocation until a user confirms the group.
    used_withdrawals = {match['transaction_id'] for row in result if row['invoice_type'] == '매입'
                        for match in row['matches']}
    reserved = set()
    confirmations = bundle_confirmations or {}
    groups = {}
    for row in result:
        if (row['invoice_type'] == '매입'
                and party_key(row['customer'], rules) == party_key('지유관세사무소', rules)):
            groups.setdefault(row['issue_date'], []).append(row)
    for issue_date, group in sorted(groups.items()):
        if not all(row['status'].startswith('미정산') for row in group):
            continue
        ids = sorted(row['invoice_id'] for row in group)
        group_id = hashlib.sha256('|'.join(ids).encode('utf-8')).hexdigest()[:24]
        total = sum(row['outstanding_amount'] for row in group)
        issued = as_date(issue_date)
        candidates = sorted((row for row in bank
                             if row['transaction_id'] not in used_withdrawals | reserved | topups
                             and as_date(row['transaction_date']) <= as_of
                             and abs((as_date(row['transaction_date']) - issued).days) <= 3
                             and money(row['withdrawal_amount']) >= total
                             and any(name in (row['customer'] + ' ' + row.get('description', ''))
                                     for name in ('지유관세사무소', '류지훈'))),
                            key=lambda row: (abs((as_date(row['transaction_date']) - issued).days),
                                             row.get('transaction_datetime', row['transaction_date']),
                                             row['transaction_id']))
        if not candidates:
            continue
        tx = candidates[0]
        reserved.add(tx['transaction_id'])
        recommendation = dict(group_id=group_id, invoice_ids=ids, transaction_id=tx['transaction_id'],
                              transaction_date=tx['transaction_date'],
                              transaction_datetime=tx.get('transaction_datetime', tx['transaction_date']),
                              withdrawal_amount=int(money(tx['withdrawal_amount'])),
                              invoice_total=int(total), bundle_difference=int(money(tx['withdrawal_amount']) - total))
        confirmed = confirmations.get(group_id) == tx['transaction_id']
        for row in group:
            row['bundle_recommendation'] = recommendation
            row['bundle_confirmed'] = confirmed
            row['bundle_original_outstanding'] = row['outstanding_amount']
            if confirmed:
                row['status'] = '정산완료'
                row['paid_amount'] = row['total_amount']
                row['outstanding_amount'] = 0
    return sorted(result, key=lambda row: (row['issue_date'], row['invoice_type'], row['invoice_id']), reverse=True)

def settlement_match_context(bank, sales, purchases, rules, as_of, ledger, matches, due_dates, bundles):
    """Keep only inputs needed to replay FIFO and offer relevant manual choices."""
    visible = {row['invoice_id'] for row in ledger}
    netting_parties = {party_key(name, rules) for name in rules.get('settlement_rules', {})}

    def inputs(rows):
        for row in rows:
            if row['invoice_id'] not in visible and not (
                    row['issue_date'] > str(as_of) and party_key(row['customer'], rules) in netting_parties):
                continue
            item = {k: row[k] for k in ('invoice_id', 'customer', 'issue_date', 'total_amount')}
            if row.get('explicit_due'):
                item['explicit_due'] = str(as_date(row['explicit_due']))
            yield item

    source = {
        kind: list(inputs(rows))
        for kind, rows in (('sales', sales), ('purchases', purchases))
    }
    candidates = {}
    needed = {tid for allocations in matches.values() for tid in allocations}
    prepaid_parties = {party_key(name, rules) for name in rules.get('prepaid_topup_vendors', [])}
    topups = {tx['transaction_id'] for tx in bank if party_key(tx['customer'], rules) in prepaid_parties}
    for row in ledger:
        if row['status'] == '정산완료(선불 충전)':
            continue
        key = 'deposit_amount' if row['invoice_type'] == '매출' else 'withdrawal_amount'
        party = party_key(row['customer'], rules)
        exact = normalized_party(row['customer'])
        choices = {}
        for tx in bank:
            amount = money(tx[key])
            if amount <= 0:
                continue
            tid = tx['transaction_id']
            if key == 'withdrawal_amount' and tid in topups:
                continue
            same = bool(exact) and exact == normalized_party(tx['customer'])
            if party_key(tx['customer'], rules) == party or same:
                needed.add(tid)
            if same:
                choices[tid] = '같은 이름 선입금·선출금' if tx['transaction_date'] < row['issue_date'] else '같은 이름'
            elif amount in (row['total_amount'], row['outstanding_amount']):
                choices[tid] = '다른 이름·같은 금액'
        choices.update({tid: choices.get(tid, '저장된 매칭') for tid in matches.get(row['invoice_id'], {})
                        if key != 'withdrawal_amount' or tid not in topups})
        candidates[row['invoice_id']] = choices
        needed.update(choices)
    fields = ('transaction_id', 'transaction_date', 'transaction_datetime', 'customer',
              'deposit_amount', 'withdrawal_amount', 'food_status')
    bank_rows = []
    for tx in bank:
        customs = any(name in (tx['customer'] + ' ' + tx.get('description', ''))
                      for name in ('지유관세사무소', '류지훈'))
        if (tx['transaction_id'] in needed or customs) and (
                tx['transaction_id'] not in topups or money(tx['deposit_amount']) > 0):
            item = {k: tx[k] for k in fields if k in tx}
            if customs and not any(name in tx['customer'] for name in ('지유관세사무소', '류지훈')):
                item['description'] = '지유관세사무소'
            bank_rows.append(item)
    invoice_parties = {'party:' + normalized_party(row['customer']) for rows in source.values() for row in rows}
    replay_rules = {k: rules[k] for k in ('include_keywords', 'exclude_keywords', 'customer_aliases',
                    'settlement_rules', 'b2b_payment_terms_days', 'purchase_invoice_due_rule',
                    'payout_deducted_fee_vendors', 'prepaid_topup_vendors', 'outside_bank_payments') if k in rules}
    replay_rules['_admin_decisions'] = {k: v for k, v in rules.get('_admin_decisions', {}).items() if k in invoice_parties}
    return dict(**source, as_of=str(as_of), due_dates=due_dates or {}, bundles=bundles or {}, candidates=candidates,
                rules=replay_rules, bank=bank_rows)

def replay_settlement_matches(context, matches, due_dates=None, bundles=None):
    return invoice_ledger(context['bank'], context['sales'], context['purchases'], context['rules'],
                          as_date(context['as_of']), context['due_dates'] if due_dates is None else due_dates,
                          context['bundles'] if bundles is None else bundles, matches)


def validate(matches):
    if not isinstance(matches, dict):
        raise ValueError('SETTLEMENT_MATCH_INVALID')
    for invoice, allocations in matches.items():
        if (not isinstance(invoice, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,64}', invoice)
                or not isinstance(allocations, dict) or not allocations):
            raise ValueError('SETTLEMENT_MATCH_INVALID')
        for tx, amount in allocations.items():
            if (not isinstance(tx, str) or not re.fullmatch(r'[0-9a-f]{24}', tx)
                    or type(amount) is not int or not 0 < amount <= 2**53 - 1):
                raise ValueError('SETTLEMENT_MATCH_INVALID')
    return matches

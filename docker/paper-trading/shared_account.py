"""Transactional cash and reservations for an authorized group of paper trials."""

import argparse
from contextlib import closing
from datetime import date, datetime, time
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from market import KST, NEW_YORK, now
from reports import coverage, gap_duration, marked_value, money
from strategy import Costs, D, ZERO, day_state, finish_order, initial_state


DB_NAME = 'shared-account.sqlite3'
DEPOSIT_SCHEMA = ('CREATE TABLE IF NOT EXISTS deposits '
                  '(request_id TEXT PRIMARY KEY, amount TEXT NOT NULL, deposited_at TEXT NOT NULL)')
CONTROL_SCHEMA = ('CREATE TABLE IF NOT EXISTS run_controls '
                  '(run TEXT PRIMARY KEY, enabled INTEGER NOT NULL, revision INTEGER NOT NULL)')


class RunChanged(Exception):
    """The running worker must reload state after a control change."""


def fingerprint(raw):
    return hashlib.sha256(raw.replace(b'\r\n', b'\n')).hexdigest()


def reservation(state):
    order = state['pending']
    if order is not None and order['side'] == 'BUY':
        return D(order['budget']) - D(order['spent'])
    seed = state.get('seed_order')
    return D(seed['budget']) if seed and seed['status'] == 'QUEUED' else ZERO


def cash_totals(capital, members):
    cash = capital + sum((D(state['cash']) - D(config['cash']) for config, state in members.values()), ZERO)
    reserved = sum((reservation(state) for _, state in members.values()), ZERO)
    return cash, reserved


def paid_in(initial, deposits, cutoff=None):
    return initial + sum((amount for at, amount in deposits if cutoff is None or at <= cutoff), ZERO)


def last_price(state):
    if state['hold']:
        return None
    for day in reversed(sorted(state['days'])):
        daily = state['days'][day]
        price = (daily['close'] or {}).get('price') or daily.get('last_price')
        if price is not None:
            return D(price)
    return None


def seed_fills(state):
    order = state.get('seed_order')
    if not order:
        return None
    return [(day, D(fill['quantity']), D(fill['gross']) + D(fill['fee']))
            for day, daily in state['days'].items() for fill in daily['events']
            if fill['kind'] == '체결' and fill['side'] == 'BUY' and fill['id'] == order['id']]


def closing_drawdown(start, closes):
    index = peak = D(1)
    drawdown = ZERO
    previous = start
    for equity, deposit in closes:
        if equity is None or previous <= 0:
            return '미확정'
        index *= (equity - deposit) / previous
        peak = max(peak, index)
        drawdown = max(drawdown, (peak - index) / peak)
        previous = equity
    return f'{drawdown:.2%}'


class SharedAccount:
    def __init__(self, storage):
        self.path = storage / DB_NAME

    def connect(self):
        return sqlite3.connect(self.path, timeout=15)

    @staticmethod
    def read(connection):
        metadata = json.loads(connection.execute('SELECT value FROM account').fetchone()[0])
        members = {run: (json.loads(config), json.loads(state)) for run, config, state in
                   connection.execute('SELECT run, config, state FROM members')}
        return metadata, members

    @staticmethod
    def deposits(connection):
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deposits'").fetchone() is None:
            return []
        return [(datetime.fromisoformat(at), D(amount)) for at, amount in
                connection.execute('SELECT deposited_at, amount FROM deposits')]

    def deposit(self, request_id, amount, clock=now):
        if not request_id.strip() or not amount.is_finite() or amount <= ZERO or amount.as_tuple().exponent < -2:
            raise ValueError('입금 요청 번호와 양수 원화 금액이 필요합니다.')
        if not self.path.is_file():
            raise ValueError('공유 원장이 아직 등록되지 않았습니다.')
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            self.read(conn)
            conn.execute(DEPOSIT_SCHEMA)
            existing = conn.execute('SELECT amount FROM deposits WHERE request_id=?', (request_id,)).fetchone()
            if existing is not None:
                if D(existing[0]) != amount:
                    raise ValueError('이미 등록된 입금 요청 번호의 금액과 다릅니다.')
                return False
            conn.execute('INSERT INTO deposits VALUES (?, ?, ?)', (request_id, str(amount), clock().isoformat()))
            return True

    def load(self, run):
        if not self.path.exists():
            return None
        with closing(self.connect()) as conn:
            result = conn.execute('SELECT state FROM members WHERE run=?', (run,)).fetchone()
            return json.loads(result[0]) if result is not None else None

    def save(self, run, state, change=None, revision=None):
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            if revision is not None:
                enabled, current = self.control(conn, run)
                if revision != current or (change is not None and not enabled):
                    raise RunChanged(run)
            metadata, members = self.read(conn)
            members[run] = (members[run][0], state)
            capital = paid_in(D(metadata['cash']), self.deposits(conn))
            counts = {day: len(row['events']) for day, row in state['days'].items()}
            if change is not None:
                cash, reserved = cash_totals(capital, members)
                change(cash - reserved)
            cash, reserved = cash_totals(capital, members)
            if cash < 0 or reserved > cash:
                raise ValueError('공유 원장의 현금 또는 예약금이 부족합니다.')
            for day, daily in state['days'].items():
                for event in daily['events'][counts.get(day, 0):]:
                    if event['kind'] == '체결':
                        event['cash'] = str(cash)
            conn.execute('UPDATE members SET state=? WHERE run=?', (json.dumps(state, ensure_ascii=False), run))

    @staticmethod
    def control(conn, run):
        row = conn.execute('SELECT enabled, revision FROM run_controls WHERE run=?', (run,)).fetchone()
        return (bool(row[0]), row[1]) if row is not None else (True, 0)

    def configure_runtime(self):
        with closing(self.connect()) as conn, conn:
            conn.execute(CONTROL_SCHEMA)

    def runs(self, *, include_state=False):
        with closing(self.connect()) as conn:
            return [(run, json.loads(config), bool(enabled), revision, json.loads(state) if state else None)
                    for run, config, enabled, revision, state in
                    conn.execute('SELECT m.run, m.config, COALESCE(c.enabled, 1), COALESCE(c.revision, 0), '
                                 'CASE WHEN ? THEN m.state END '
                                 'FROM members m LEFT JOIN run_controls c ON m.run=c.run ORDER BY m.rowid',
                                 (include_state,))]

    def register(self, profile, at, limit):
        run = profile['id']
        raw = json.dumps(profile, ensure_ascii=False)
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            existing_runs = conn.execute('SELECT run, config FROM members ORDER BY rowid').fetchall()
            for existing, config in existing_runs:
                candidate = json.loads(config)
                if (candidate.get('market', 'KRX'), candidate['symbol']) == (profile['market'], profile['symbol']):
                    return existing
            if len(existing_runs) >= limit:
                raise ValueError('기존 실행을 포함한 시험 등록 한도에 도달했습니다.')
            state = initial_state(D(profile['cash']), at)
            state['config_sha256'] = fingerprint(raw.encode('utf-8'))
            state['orders_enabled_at'] = at.isoformat()
            conn.execute('INSERT INTO members VALUES (?, ?, ?)', (run, raw, json.dumps(state, ensure_ascii=False)))
            return run

    def set_enabled(self, run, enabled, at):
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT config, state FROM members WHERE run=?', (run,)).fetchone()
            if row is None:
                raise KeyError(run)
            current, revision = self.control(conn, run)
            if current == enabled:
                return
            config, state = map(json.loads, row)
            if enabled:
                state['orders_enabled_at'] = at.isoformat()
            else:
                zone = NEW_YORK if config.get('market') == 'NASDAQ' else KST
                if state['pending'] is not None:
                    finish_order(state, day_state(state, at.astimezone(zone).date()), at, '앱에서 모의매매 중지')
                seed = state.get('seed_order')
                if seed and seed['status'] == 'QUEUED':
                    seed['status'] = 'CANCELED'
            conn.execute('UPDATE members SET state=? WHERE run=?', (json.dumps(state, ensure_ascii=False), run))
            conn.execute('INSERT INTO run_controls VALUES (?, ?, ?) ON CONFLICT(run) DO UPDATE SET '
                         'enabled=excluded.enabled, revision=excluded.revision', (run, enabled, revision + 1))

    def set_order_sizing(self, run, sizing):
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT state FROM members WHERE run=?', (run,)).fetchone()
            if row is None:
                raise KeyError(run)
            state = json.loads(row[0])
            if state.get('orderSizing', dict(buy=None, sell=None)) == sizing:
                return
            enabled, revision = self.control(conn, run)
            state['orderSizing'] = sizing
            conn.execute('UPDATE members SET state=? WHERE run=?', (json.dumps(state, ensure_ascii=False), run))
            conn.execute('INSERT INTO run_controls VALUES (?, ?, ?) ON CONFLICT(run) DO UPDATE SET '
                         'revision=excluded.revision', (run, enabled, revision + 1))

    def summary(self, run):
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN')
            metadata, members = self.read(conn)
            deposits = self.deposits(conn)
        initial = D(metadata['cash'])
        capital = paid_in(initial, deposits)
        cash, reserved = cash_totals(capital, members)
        asset = cash
        for config, state in members.values():
            quantity = D(state['quantity'])
            if quantity == 0:
                continue
            price = last_price(state)
            if price is None:
                asset = None
                break
            costs = Costs(D(config['fee_bps']), D(config['sell_tax_bps']))
            asset += costs.proceeds(quantity * price)
        state = members[run][1]
        pending = state['pending']
        seed = state.get('seed_order')
        order = None if seed is None else dict(
            id=seed['id'], requestedAt=seed['requested_at'], status=seed['status'], budget=seed['budget'],
            filled=pending['filled'] if pending and pending.get('seed') else seed.get('filled', '0'),
            spent=pending['spent'] if pending and pending.get('seed') else seed.get('spent', '0'))
        return dict(initialCash=str(initial), paidInCapital=str(capital), depositedCash=str(capital - initial),
                    cash=str(cash), reservedCash=str(reserved),
                    availableCash=str(cash - reserved), netAsset=None if asset is None else str(asset),
                    seedOrder=order)

    def publish_reports(self, run, root, write):
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN')
            metadata, members = self.read(conn)
            deposits = self.deposits(conn)
        if metadata['runs'][0] != run:
            return
        members = {member: members[member] for member in metadata['runs']}

        start = members[run][1].get('shared_from')
        if start is None:
            return
        folder = root / f'shared-{start}'
        dates = sorted(set.intersection(*(set(config['sessions']) for config, _ in members.values())))
        dates = [day for day in dates if day >= start]
        initial = previous = previous_paid = D(metadata['cash'])
        summaries = []
        baseline_fills = [seed_fills(state) for _, state in members.values()]
        compare_hold = all(fills is not None for fills in baseline_fills) and any(baseline_fills)
        for day in dates:
            sessions = [(config, state['days'].get(day, {}), state['hold']) for config, state in members.values()]
            if any(daily.get('close') is None for _, daily, _ in sessions):
                break
            session = date.fromisoformat(day)
            cutoff = max(datetime.combine(session, time.fromisoformat(config['sessions'][day][1]),
                                          NEW_YORK if config.get('market') == 'NASDAQ' else KST)
                         for config, _, _ in sessions)
            capital = paid_in(initial, deposits, cutoff)
            daily_deposit = capital - previous_paid
            cash = capital + sum((D(daily['close']['cash']) - D(config['cash'])
                                  for config, daily, _ in sessions), ZERO)
            realized = sum((D(daily['close']['realized']) for _, daily, _ in sessions), ZERO)
            values = []
            held_values = []
            held_spent = ZERO
            for index, (config, daily, hold) in enumerate(sessions):
                mark = daily['close']
                quantity = D(mark['quantity'])
                costs = Costs(D(config['fee_bps']), D(config['sell_tax_bps']))
                values.append((config['name'], quantity, marked_value(day, mark, hold, quantity, costs)))
                if compare_hold:
                    lots = [(filled, spent) for filled_day, filled, spent in baseline_fills[index] if filled_day <= day]
                    held_spent += sum((spent for _, spent in lots), ZERO)
                    held_quantity = sum((filled for filled, _ in lots), ZERO)
                    held_values.append(marked_value(day, mark, hold, held_quantity, costs))
            equity = None if any(value is None for _, _, value in values) else cash + sum(
                (value for _, _, value in values), ZERO)
            held_equity = (capital - held_spent + sum(held_values, ZERO)
                           if compare_hold and all(value is not None for value in held_values) else None)
            excess = None if equity is None or held_equity is None else equity - held_equity
            change = None if equity is None or previous is None else equity - previous - daily_deposit
            total = None if equity is None else equity - capital
            body = [f'# 공유 모의매매 계좌 {day}', '', f'- 납입 자본금 {money(capital)} · 당일 추가 입금 {money(daily_deposit)}',
                    f'- 공유 마감 현금 {money(cash)} · 예상 순자산 {money(equity)}',
                    f'- **일일 순손익 {money(change)}** · 누적 순손익 {money(total)} · 누적 실현손익 {money(realized)}',
                    '', '각 거래소의 해당 거래일 마감 평가를 합산합니다. 당일 추가 입금은 일일 순손익에서 차감합니다. 미국 종목은 현지 거래일로 묶고 원화로 환산합니다.',
                    '', '| 종목 | 보유 수량 | 매도 비용 차감 후 평가액 |', '| --- | ---: | ---: |']
            body.extend(f'| {name} | {quantity:f}주 | {money(value)} |' for name, quantity, value in values)
            if compare_hold:
                body += ['', f'- 초기 체결 단순 보유 순자산 {money(held_equity)} · 자동매매와의 차이 {money(excess)}']
            body += ['', '## 장중 전략 검증', '',
                     '| 종목 | 관측 상태 | 시세 관측 | 최장 기록 공백 | 보류 사유 |',
                     '| --- | --- | ---: | ---: | --- |']
            for config, daily, _ in sessions:
                status, longest, held_basis, _ = coverage(daily)
                reason = '기준가 불일치' if held_basis else '—'
                body.append(f"| {config['name']} | {status} | {daily['observations']:,} | {gap_duration(longest)} | {reason} |")
            self.write_report(folder / 'daily' / f'{day}.md', body, write)
            summaries.append((day, equity, change, total, held_equity, daily_deposit))
            previous = equity
            previous_paid = capital
        if not dates or len(summaries) != len(dates):
            return summaries
        last_day, equity, _, total, held_equity, _ = summaries[-1]
        returns = '미확정' if total is None else f'{total / previous_paid:.2%}'
        final = ['# 공유 모의매매 계좌 최종 보고서', '', f'- 시험 거래일 {dates[0]} ~ {last_day}',
                 f'- 시작 현금 {money(initial)} · 총 납입 자본금 {money(previous_paid)} · 마감 순자산 {money(equity)}',
                 f'- **최종 순손익 {money(total)} · 납입자본 대비 순손익률 {returns}**']
        if compare_hold:
            held_profit = None if held_equity is None else held_equity - previous_paid
            excess = None if total is None or held_profit is None else total - held_profit
            held_return = '미확정' if held_profit is None else f'{held_profit / previous_paid:.2%}'
            actual_dd = closing_drawdown(initial, [(value, deposit) for _, value, _, _, _, deposit in summaries])
            held_dd = closing_drawdown(initial, [(value, deposit) for _, _, _, _, value, deposit in summaries])
            final += [f'- 초기 체결 단순 보유 순손익 {money(held_profit)} · 수익률 {held_return} · 자동매매 초과 손익 {money(excess)}',
                      f'- 일별 마감 최대 낙폭 · 자동매매 {actual_dd} · 단순 보유 {held_dd}',
                      '', '단순 보유는 실제 초기 주문의 체결량·매수가·매수 비용과 동일한 납입 현금을 적용합니다. '
                      '두 방식 모두 같은 종가와 예상 매도 비용으로 평가하고, 마감 낙폭에서는 추가 납입의 영향을 제외합니다.']
        else:
            final += ['- 초기 체결 단순 보유 비교 대기 · 공유 계좌 구성 종목의 초기 주문 기록과 실제 체결이 필요합니다.']
        final += ['', '## 장중 전략 검증', '',
                  '| 종목 | 시세 관측일 / 개장일 | 최장 기록 공백 | 기준가 보류일 |',
                  '| --- | ---: | ---: | ---: |']
        for config, state in members.values():
            days = [state['days'][day] for day in dates if state['days'][day]['open'] is True]
            rows = [coverage(daily) for daily in days]
            observed = sum(daily['observations'] > 0 for daily in days)
            longest = max((row[1] for row in rows), default=0)
            held_days = sum(row[2] for row in rows)
            final.append(f"| {config['name']} | {observed}/{len(days)} | {gap_duration(longest)} | {held_days} |")
        final += ['', '## 일별 손익', '',
                  '| 거래일 | 일일 순손익 | 마감 순자산 | 초기 체결 단순 보유 순자산 |',
                  '| --- | ---: | ---: | ---: |']
        final.extend(f'| [{day}](daily/{day}.md) | {money(change)} | {money(value)} | {money(held_value)} |'
                     for day, value, change, _, held_value, _ in summaries)
        self.write_report(folder / 'final.md', final, write)
        return summaries

    @staticmethod
    def write_report(path, lines, write):
        body = '\n'.join(lines) + '\n'
        if not path.exists() or path.read_text(encoding='utf-8') != body:
            write(path, body)

    def initialize(self, config_path, storage, clock=now, *, seed_orders=True, fresh=False):
        with self.path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._initialize(config_path, storage, clock, seed_orders, fresh)

    def _initialize(self, config_path, storage, clock, seed_orders, fresh):
        config = json.loads(config_path.read_text(encoding='utf-8'))
        capital, budget = D(config['cash']), D(config['order_amount'])
        ids = config['runs']
        if not ids or len(set(ids)) != len(ids) or budget <= 0 or capital < budget * len(ids):
            raise ValueError('공유 계좌 초기 주문 예산이 잘못되었습니다.')
        if self.path.exists():
            with closing(self.connect()) as conn:
                metadata, _ = self.read(conn)
            if metadata != config:
                raise ValueError('다른 공유 계좌가 이미 있습니다.')
            return False

        requested = clock()
        members = {}
        for run in ids:
            raw = config_path.with_name(run + '.json').read_bytes()
            profile = json.loads(raw)
            ledger = storage / run / 'ledger.json'
            if fresh and ledger.is_file():
                raise ValueError('새 시험 원장 위치에 기존 종목 원장이 있습니다.')
            if not fresh and (seed_orders or ledger.is_file()):
                state = json.loads(ledger.read_text(encoding='utf-8'))
            else:
                state = initial_state(D(profile['cash']), requested)
                state['config_sha256'] = fingerprint(raw)
            if profile['id'] != run or state['pending'] is not None:
                raise ValueError('기존 원장의 미체결 주문과 종목을 확인해야 합니다.')
            state['shared_from'] = requested.date().isoformat()
            if seed_orders:
                state['seed_order'] = dict(id=state['next_id'], requested_at=requested.isoformat(),
                                           status='QUEUED', budget=str(budget), filled='0', spent='0')
                state['next_id'] += 1
            members[run] = (profile, state)
        cash, reserved = cash_totals(capital, members)
        if reserved > cash:
            raise ValueError('6개 주문을 동시에 예약할 공유 현금이 부족합니다.')

        with TemporaryDirectory(dir=storage) as folder:
            staged = Path(folder) / DB_NAME
            with closing(sqlite3.connect(staged)) as conn, conn:
                conn.execute('CREATE TABLE account (value TEXT NOT NULL)')
                conn.execute('CREATE TABLE members (run TEXT PRIMARY KEY, config TEXT NOT NULL, state TEXT NOT NULL)')
                conn.execute(DEPOSIT_SCHEMA)
                conn.execute('INSERT INTO account VALUES (?)', (json.dumps(config),))
                conn.executemany('INSERT INTO members VALUES (?, ?, ?)', (
                    (run, json.dumps(profile, ensure_ascii=False), json.dumps(state, ensure_ascii=False))
                    for run, (profile, state) in members.items()))
            staged.replace(self.path)
        return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--config', type=Path)
    action.add_argument('--deposit', type=D)
    parser.add_argument('--deposit-id')
    parser.add_argument('--storage', type=Path, default=Path('/state'))
    args = parser.parse_args()
    account = SharedAccount(args.storage)
    if args.deposit is not None:
        if args.deposit_id is None:
            parser.error('--deposit에는 --deposit-id가 필요합니다.')
        created = account.deposit(args.deposit_id, args.deposit)
        print('가상 현금 입금 등록' if created else '기존 입금 기록 사용')
    else:
        created = account.initialize(args.config, args.storage)
        print('공유 테스트 원장과 주문 예약 등록' if created else '이미 등록된 공유 테스트 원장과 주문 예약 사용')

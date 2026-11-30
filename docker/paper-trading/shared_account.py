"""Transactional cash and reservations for an authorized group of paper trials."""

import argparse
from contextlib import closing
import fcntl
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from market import now
from reports import money
from strategy import Costs, D, ZERO


DB_NAME = 'shared-account.sqlite3'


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


def last_price(state):
    if state['hold']:
        return None
    for day in reversed(sorted(state['days'])):
        daily = state['days'][day]
        price = (daily['close'] or {}).get('price') or daily.get('last_price')
        if price is not None:
            return D(price)
    return None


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

    def load(self, run):
        if not self.path.exists():
            return None
        with closing(self.connect()) as conn:
            result = conn.execute('SELECT state FROM members WHERE run=?', (run,)).fetchone()
            return json.loads(result[0]) if result is not None else None

    def save(self, run, state, change=None):
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            metadata, members = self.read(conn)
            members[run] = (members[run][0], state)
            capital = D(metadata['cash'])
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

    def summary(self, run):
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN')
            metadata, members = self.read(conn)
        capital = D(metadata['cash'])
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
        seed = state['seed_order']
        pending = state['pending']
        filled = pending['filled'] if pending and pending.get('seed') else seed.get('filled', '0')
        spent = pending['spent'] if pending and pending.get('seed') else seed.get('spent', '0')
        return dict(initialCash=str(capital), cash=str(cash), reservedCash=str(reserved),
                    availableCash=str(cash - reserved), netAsset=None if asset is None else str(asset),
                    seedOrder=dict(id=seed['id'], requestedAt=seed['requested_at'], status=seed['status'],
                                   budget=seed['budget'], filled=filled, spent=spent))

    def publish_reports(self, run, root, write):
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN')
            metadata, members = self.read(conn)
        if metadata['runs'][0] != run:
            return

        start = members[run][1]['shared_from']
        folder = root / f'shared-{start}'
        dates = sorted(set.intersection(*(set(config['sessions']) for config, _ in members.values())))
        dates = [day for day in dates if day >= start]
        capital = previous = D(metadata['cash'])
        summaries = []
        for day in dates:
            marks = [(config, state['days'].get(day, {}).get('close'), state['hold'])
                     for config, state in members.values()]
            if any(mark is None for _, mark, _ in marks):
                break
            cash = capital + sum((D(mark['cash']) - D(config['cash']) for config, mark, _ in marks), ZERO)
            realized = sum((D(mark['realized']) for _, mark, _ in marks), ZERO)
            values = []
            for config, mark, hold in marks:
                quantity = D(mark['quantity'])
                costs = Costs(D(config['fee_bps']), D(config['sell_tax_bps']))
                value = ZERO if not quantity else (costs.proceeds(quantity * D(mark['price']))
                    if mark['price'] is not None and not (hold and day >= hold['day']) else None)
                values.append((config['name'], quantity, value))
            equity = None if any(value is None for _, _, value in values) else cash + sum(
                (value for _, _, value in values), ZERO)
            change = None if equity is None or previous is None else equity - previous
            total = None if equity is None else equity - capital
            body = [f'# 공유 모의매매 계좌 {day}', '', f'- 공유 시작 현금 {money(capital)}',
                    f'- 공유 마감 현금 {money(cash)} · 예상 순자산 {money(equity)}',
                    f'- **일일 순손익 {money(change)}** · 누적 순손익 {money(total)} · 누적 실현손익 {money(realized)}',
                    '', '각 거래소의 해당 거래일 마감 평가를 합산합니다. 미국 종목은 현지 거래일로 묶고 원화로 환산합니다.',
                    '', '| 종목 | 보유 수량 | 매도 비용 차감 후 평가액 |', '| --- | ---: | ---: |']
            body.extend(f'| {name} | {quantity:f}주 | {money(value)} |' for name, quantity, value in values)
            self.write_report(folder / 'daily' / f'{day}.md', body, write)
            summaries.append((day, equity, change, total))
            previous = equity
        if not dates or len(summaries) != len(dates):
            return
        last_day, equity, _, total = summaries[-1]
        returns = '미확정' if total is None else f'{total / capital:.2%}'
        final = ['# 공유 모의매매 계좌 최종 보고서', '', f'- 시험 거래일 {dates[0]} ~ {last_day}',
                 f'- 공유 시작 현금 {money(capital)} · 마감 순자산 {money(equity)}',
                 f'- **최종 순손익 {money(total)} · 수익률 {returns}**', '',
                 '| 거래일 | 일일 순손익 | 마감 순자산 |', '| --- | ---: | ---: |']
        final.extend(f'| [{day}](daily/{day}.md) | {money(change)} | {money(value)} |'
                     for day, value, change, _ in summaries)
        self.write_report(folder / 'final.md', final, write)

    @staticmethod
    def write_report(path, lines, write):
        body = '\n'.join(lines) + '\n'
        if not path.exists() or path.read_text(encoding='utf-8') != body:
            write(path, body)

    def initialize(self, config_path, storage, clock=now):
        with self.path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._initialize(config_path, storage, clock)

    def _initialize(self, config_path, storage, clock):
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
            profile = json.loads(config_path.with_name(run + '.json').read_text(encoding='utf-8'))
            state = json.loads((storage / run / 'ledger.json').read_text(encoding='utf-8'))
            if profile['id'] != run or state['pending'] is not None:
                raise ValueError('기존 원장의 미체결 주문과 종목을 확인해야 합니다.')
            state['shared_from'] = requested.date().isoformat()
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
                conn.execute('INSERT INTO account VALUES (?)', (json.dumps(config),))
                conn.executemany('INSERT INTO members VALUES (?, ?, ?)', (
                    (run, json.dumps(profile, ensure_ascii=False), json.dumps(state, ensure_ascii=False))
                    for run, (profile, state) in members.items()))
            staged.replace(self.path)
        return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--storage', type=Path, default=Path('/state'))
    args = parser.parse_args()
    created = SharedAccount(args.storage).initialize(args.config, args.storage)
    print('공유 테스트 원장과 주문 예약 등록' if created else '이미 등록된 공유 테스트 원장과 주문 예약 사용')

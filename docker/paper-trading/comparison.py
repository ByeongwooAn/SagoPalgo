"""Run two paper ledgers using the same market responses for each symbol and poll."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time
import fcntl
import json
import logging
from pathlib import Path
from time import sleep

from market import DataError, KST, KisMarket, KisNasdaqMarket, now
from reports import money
from shared_account import SharedAccount, closing_drawdown
from strategy import D, REENTRY_RULE
from worker import POLL_SECONDS, Trial, atomic_write


ARMS = ('current', 'next-session')
TITLES = ('현행', '다음 정규장 대기')


class PairedMarket:
    def __init__(self, market):
        self.market = market
        self.responses = {}

    def __getattr__(self, name):
        fetch = getattr(self.market, name)

        def shared(*args):
            key = (name, args)
            if key not in self.responses:
                try:
                    self.responses[key] = fetch(*args)
                except DataError as error:
                    self.responses[key] = error
            result = self.responses[key]
            if isinstance(result, DataError):
                raise result
            return result

        return shared


def write_config(path, value):
    body = json.dumps(value, ensure_ascii=False, indent=2) + '\n'
    if path.exists():
        if path.read_text(encoding='utf-8') != body:
            raise ValueError(f'이미 등록된 비교시험의 설정이 달라졌습니다: {path.name}')
    else:
        atomic_write(path, body, durable=True)


def market_for(profile, token_path):
    if profile.get('market') == 'NASDAQ':
        return KisNasdaqMarket(profile['symbol'], token_path, profile['krw_per_usd'])
    return KisMarket(profile['symbol'], token_path)


class Comparison:
    def __init__(self, plan_path, storage, reports, clock=now, market_factory=market_for):
        plan = json.loads(plan_path.read_bytes())
        self.clock = clock
        self.days = [date.fromisoformat(value) for value in plan['days']]
        if not self.days or self.days != sorted(set(self.days)) or any(day.weekday() >= 5 for day in self.days):
            raise ValueError('비교시험의 평일 거래 날짜를 확인하세요.')
        self.capital = D(plan['cash'])
        self.order_amount = D(plan['order_amount'])
        self.start_at = datetime.combine(self.days[0], time(9), KST)
        trial_id = f'reentry-{self.days[0]}'
        self.root = storage / trial_id
        self.report = reports / trial_id
        symbols = []
        for source in plan['profiles']:
            profile = json.loads((plan_path.parent / f'{source}.json').read_bytes())
            hours = next(iter(profile['sessions'].values()))
            symbols.append(dict(profile, id=f"{self.days[0]}-{profile['symbol'].lower()}",
                                cash=plan['cash'], order_amount=plan['order_amount'],
                                sessions={day.isoformat(): hours for day in self.days}))
        if not symbols or len({profile['symbol'] for profile in symbols}) != len(symbols):
            raise ValueError('비교시험의 종목 구성을 확인하세요.')
        self.run_ids = [profile['id'] for profile in symbols]
        self.pairs = [(profile, PairedMarket(market_factory(profile, storage / 'kis-token.json')), [])
                      for profile in symbols]
        self.accounts = []
        for arm in ARMS:
            directory = self.root / arm
            directory.mkdir(parents=True, exist_ok=True)
            group = directory / 'shared.json'
            write_config(group, dict(cash=plan['cash'], order_amount=plan['order_amount'], runs=self.run_ids))
            for profile, _, _ in self.pairs:
                write_config(directory / f"{profile['id']}.json",
                             dict(profile, wait_until_next_session=arm == 'next-session'))
            account = SharedAccount(directory)
            account.initialize(group, directory, lambda: self.start_at, fresh=True)
            account.configure_runtime()
            self.accounts.append(account)
            for profile, market, pair in self.pairs:
                pair.append(Trial(directory / f"{profile['id']}.json", directory, self.report / arm,
                                  lambda *_: market, clock, sma_start=self.days[0]))
        self.finish_at = max(trial.finish_at for _, _, pair in self.pairs for trial in pair)

    def poll_pair(self, item, at):
        _, market, pair = item
        market.responses.clear()
        return [trial.step(publish_shared=False, at=at) for trial in pair]

    def step(self, pool):
        at = self.clock()
        results = list(pool.map(lambda pair: self.poll_pair(pair, at), self.pairs))
        histories = [account.publish_reports(self.run_ids[0], self.report / arm, atomic_write)
                     for account, arm in zip(self.accounts, ARMS)]
        finished = at >= self.finish_at
        self.publish(at, results, histories, finished)
        return finished

    def publish(self, at, results, histories, finished):
        status = '종료' if finished else '개장 대기' if at < self.start_at else '진행 중'
        current = dict(status=status, publishedAt=at.isoformat(), lastReportAt=self.finish_at.astimezone(KST).isoformat(),
                       symbols={profile['symbol']: dict(zip(ARMS, statuses))
                                for (profile, _, _), statuses in zip(self.pairs, results)})
        atomic_write(self.report / 'status.json', json.dumps(current, ensure_ascii=False, indent=2) + '\n')
        lines = ['# 재진입 대기 모의매매 비교', '', f'- 거래소 현지 거래일 {self.days[0]} ~ {self.days[-1]} · {status}',
                 f'- 비교군별 가상 자본금 {money(self.capital)} · 종목별 초기 매수 예산 {money(self.order_amount)}',
                 '- 두 비교군의 종목, 시세 조회 응답, 주문 예산, 수수료와 환율 조건을 동일하게 사용합니다.',
                 '- 대기 규칙은 전량 매도한 거래일의 재매수만 보류합니다.', '',
                 '| 거래일 | 현행 누적 순손익 | 대기 누적 순손익 | 대기 − 현행 |',
                 '| --- | ---: | ---: | ---: |']
        for original, delayed in zip(*histories):
            day, _, _, original_profit, _, _ = original
            _, _, _, delayed_profit, _, _ = delayed
            difference = None if original_profit is None or delayed_profit is None else delayed_profit - original_profit
            lines.append(f'| {day} | {money(original_profit)} | {money(delayed_profit)} | {money(difference)} |')

        lines += ['', '## 장중 관측 및 재진입', '',
                  '| 종목 | 현행 관측 | 대기 관측 | 현행 재진입 체결 | 대기 재진입 체결 | 대기 규칙으로 보류한 시세 관측 |',
                  '| --- | ---: | ---: | ---: | ---: | ---: |']
        for profile, _, pair in self.pairs:
            observed = [sum(daily['observations'] for daily in trial.state['days'].values()) for trial in pair]
            reentries = [sum(event['kind'] == '체결' and event.get('rule') == REENTRY_RULE
                             for daily in trial.state['days'].values() for event in daily['events']) for trial in pair]
            blocked = sum(daily.get('reentry_wait_observations', 0) for daily in pair[1].state['days'].values())
            lines.append(f"| {profile['name']} | {observed[0]:,} | {observed[1]:,} | "
                         f"{reentries[0]:,} | {reentries[1]:,} | {blocked:,} |")
        if finished:
            drawdowns = [closing_drawdown(self.capital, [(row[1], row[5]) for row in history])
                         for history in histories]
            lines += ['', f'- 일별 마감 최대 낙폭 · 현행 {drawdowns[0]} · 대기 {drawdowns[1]}']
        lines += ['', '같은 시세에서 반복해 조건이 맞으면 보류 관측은 여러 건으로 기록될 수 있습니다. '
                  '실제 체결과 종목별 관측 공백은 각 비교군의 일별 보고서에서 확인합니다.']
        for arm, title, history in zip(ARMS, TITLES, histories):
            if len(history) == len(self.days):
                lines.append(f"- [{title} 공유 계좌 최종 보고서]({arm}/shared-{self.days[0]}/final.md)")
        body = '\n'.join(lines) + '\n'
        for name in ('comparison.md', 'final.md') if finished else ('comparison.md',):
            path = self.report / name
            if not path.exists() or path.read_text(encoding='utf-8') != body:
                atomic_write(path, body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--storage', type=Path, default=Path('/state'))
    parser.add_argument('--reports', type=Path, default=Path('/reports'))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    args.storage.mkdir(parents=True, exist_ok=True)
    with (args.storage / 'comparison.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        comparison = Comparison(args.plan, args.storage, args.reports)
        with ThreadPoolExecutor(max_workers=len(comparison.pairs)) as pool:
            while True:
                finished = comparison.step(pool)
                seconds_until_start = (comparison.start_at - comparison.clock()).total_seconds()
                sleep(60 if finished or seconds_until_start > 120 else POLL_SECONDS)


if __name__ == '__main__':
    main()

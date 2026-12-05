from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from comparison import Comparison
from market import KST, NEW_YORK
from strategy import Costs, D, Tick, initial_state
from worker import Trial


class ReplayMarket:
    def __init__(self, clock):
        self.clock = clock
        self.price = D(100000)
        self.live_calls = 0

    def is_open(self, day):
        return True

    def close(self, day):
        return D(100000)

    def previous_close(self, day):
        return day - timedelta(days=1), self.close(day)

    def live(self, day, opening, closing):
        self.live_calls += 1
        return self.close(day), Tick(self.clock(), self.price, D(10))


class ComparisonTest(unittest.TestCase):
    def test_nasdaq_reentry_session_does_not_change_at_korean_midnight(self):
        tick = Tick(datetime(2026, 12, 8, 0, 30, tzinfo=KST), D(100000), D(10))
        trial = object.__new__(Trial)
        trial.zone = NEW_YORK
        trial.wait_until_next_session = True
        trial.costs = Costs(D(5), D(20))
        trial.order_amount = D(100000)
        trial.state = initial_state(D(2000000), tick.at)
        with patch('worker.apply_tick') as apply:
            trial.trade({}, tick, D(2000000))
        self.assertEqual(apply.call_args.kwargs['reentry_session'], '2026-12-07')

    def test_same_observation_drives_separate_ledgers_until_weekly_close(self):
        with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as pool:
            root = Path(folder)
            plan = root / 'plan.json'
            plan.write_text(json.dumps(dict(cash='2000000', order_amount='100000',
                days=['2026-12-07', '2026-12-08'], profiles=['trial'])), encoding='utf-8')
            (root / 'trial.json').write_text(json.dumps(dict(symbol='000660', name='SK하이닉스',
                fee_bps='5', sell_tax_bps='20', sessions={'2026-12-04': ['09:00', '15:30']})), encoding='utf-8')
            clock = [datetime(2026, 12, 7, 8, 59, tzinfo=KST)]
            market = ReplayMarket(lambda: clock[0])
            arguments = (plan, root / 'state', root / 'reports', lambda: clock[0], lambda *_: market)
            comparison = Comparison(*arguments)
            pair = comparison.pairs[0][2]
            for trial in pair:
                self.addCleanup(trial.lock.close)
            self.assertFalse(comparison.step(pool))
            self.assertEqual(market.live_calls, 0)
            self.assertIn('개장 대기', (comparison.report / 'comparison.md').read_text(encoding='utf-8'))
            first, second = pair
            self.assertEqual(first.state['seed_order']['budget'], second.state['seed_order']['budget'])
            self.assertEqual(first.state['seed_order']['requested_at'], second.state['seed_order']['requested_at'])

            clock[0] = datetime(2026, 12, 7, 9, 1, tzinfo=KST)
            for price in (100000, 110000, 110000, 104000, 104000):
                market.price = D(price)
                comparison.step(pool)
                clock[0] += timedelta(seconds=10)
            self.assertEqual(market.live_calls, 5)
            self.assertGreater(D(first.state['quantity']), 0)
            self.assertEqual(D(second.state['quantity']), 0)
            self.assertEqual(second.state['days']['2026-12-07']['reentry_wait_observations'], 2)
            self.assertEqual(second.state['last_sale_session'], '2026-12-07')
            for trial in pair:
                trial.lock.close()

            comparison = Comparison(*arguments)
            pair = comparison.pairs[0][2]
            for trial in pair:
                self.addCleanup(trial.lock.close)
            clock[0] = datetime(2026, 12, 8, 9, 1, tzinfo=KST)
            comparison.step(pool)
            clock[0] += timedelta(seconds=10)
            comparison.step(pool)
            self.assertGreater(D(pair[1].state['quantity']), 0)
            self.assertEqual(market.live_calls, 7)
            clock[0] = datetime(2026, 12, 8, 15, 32, tzinfo=KST)
            self.assertTrue(comparison.step(pool))
            report = (comparison.report / 'final.md').read_text(encoding='utf-8')
            self.assertIn('2026-12-07 |', report)
            self.assertIn('2026-12-08 |', report)
            self.assertIn('대기 규칙으로 보류한 시세 관측', report)
            self.assertIn('현행 재진입 체결', report)
            self.assertIn('일별 마감 최대 낙폭', report)
            self.assertIn('현행 공유 계좌 최종 보고서', report)
            self.assertNotEqual(comparison.accounts[0].path, comparison.accounts[1].path)

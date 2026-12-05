from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from market import KST
from shared_account import SharedAccount, closing_drawdown
from reports import coverage
from strategy import Costs, D, Tick, apply_tick, day_state, initial_state


class SharedAccountTest(unittest.TestCase):
    def test_reserves_the_batch_once_and_applies_each_shared_debit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            account = SharedAccount(root)
            session = datetime(2026, 11, 30, 15, 0, tzinfo=KST)
            costs = Costs(D('5'), D('20'))
            members = ('first-run', 'second-run')
            config = root / 'shared.json'
            config.write_text(json.dumps(dict(cash='200000', order_amount='100000', runs=members)))
            for run in members:
                directory = root / run
                directory.mkdir()
                (root / f'{run}.json').write_text(json.dumps(dict(id=run, name=run, cash='1000000',
                    fee_bps='5', sell_tax_bps='20', sessions={'2026-11-30': ['09:00', '15:30']})))
                (directory / 'ledger.json').write_text(json.dumps(initial_state(D('1000000'), session)))

            self.assertTrue(account.initialize(config, root, lambda: session))
            self.assertFalse(account.initialize(config, root, lambda: session + timedelta(minutes=1)))
            self.assertEqual(account.summary(members[0])['reservedCash'], '200000')
            self.assertEqual(account.summary(members[1])['availableCash'], '0')

            for index, run in enumerate(members):
                state = account.load(run)
                day = day_state(state, session.date())
                day.update(prior='200000', last_price='200000')
                tick = Tick(session + timedelta(seconds=1 + index), D(200000), D(1))
                account.save(run, state, lambda free: apply_tick(state, day, tick, costs, D(100000), free))
                self.assertEqual(state['seed_order']['status'], 'FILLED')
                self.assertEqual(state['last_buy'], '200000')
                self.assertEqual(sum(event['kind'] == '체결' for event in day['events']), 1)
                if index == 0:
                    summary = account.summary(members[1])
                    self.assertEqual(summary['reservedCash'], '100000')
                    self.assertEqual(summary['seedOrder']['status'], 'QUEUED')
            summary = account.summary(members[0])
            self.assertEqual(D(summary['cash']), D('20'))
            self.assertEqual(D(summary['reservedCash']), D(0))
            self.assertEqual(D(account.summary(members[1])['cash']), D('20'))
            self.assertLess(D(summary['netAsset']), D('200000'))

            tick = Tick(session + timedelta(seconds=15), D('180000'), D(1))
            for run in members:
                state = account.load(run)
                day = day_state(state, session.date())
                account.save(run, state, lambda free: apply_tick(state, day, tick, costs, D(100000), free))
            self.assertEqual(D(account.load(members[0])['pending']['budget']), D('20'))
            self.assertIsNone(account.load(members[1])['pending'])

            topup = session + timedelta(minutes=5)
            self.assertTrue(account.deposit('first-topup', D('1000000'), lambda: topup))
            self.assertFalse(account.deposit('first-topup', D('1000000'), lambda: topup))
            with self.assertRaises(ValueError):
                account.deposit('first-topup', D('10'), lambda: topup)
            funded = account.summary(members[1])
            self.assertEqual(D(funded['initialCash']), D('200000'))
            self.assertEqual(D(funded['paidInCapital']), D('1200000'))
            self.assertEqual(D(funded['availableCash']), D('1000000'))
            self.assertTrue(account.deposit('after-close', D(7), lambda: topup + timedelta(hours=1)))
            self.assertEqual(D(account.summary(members[1])['paidInCapital']), D('1200007'))

            reports = {}
            for run in members:
                state = account.load(run)
                day_state(state, session.date())['close'] = {
                    **{key: state[key] for key in ('cash', 'quantity', 'realized')}, 'price': '200000'}
                account.save(run, state)
                account.publish_reports(members[0], root, lambda path, body: reports.update({path.name: body}))
                if run == members[0]:
                    self.assertFalse(reports)
            self.assertIn('최종 순손익 -600.00원', reports['final.md'])
            self.assertIn('일일 순손익 -600.00원', reports['2026-11-30.md'])
            self.assertIn('공유 마감 현금 1,000,020.00원', reports['2026-11-30.md'])
            self.assertIn('납입 자본금 1,200,000.00원', reports['2026-11-30.md'])
            self.assertIn('초기 체결 단순 보유 순손익 -600.00원', reports['final.md'])
            self.assertIn('자동매매 초과 손익 0.00원', reports['final.md'])
            self.assertIn('자동매매 0.30% · 단순 보유 0.30%', reports['final.md'])

    def test_drawdown_excludes_cash_injections_and_rejects_missing_closes(self):
        self.assertEqual(closing_drawdown(D(100), [(D(200), D(100)), (D(180), D(0))]), '10.00%')
        self.assertEqual(closing_drawdown(D(100), [(None, D(0))]), '미확정')

    def test_coverage_keeps_missing_decision_counts_and_historical_holds(self):
        daily = dict(open=True, observations=5, gaps=[['2026-12-04T09:30:00-05:00', '2026-12-04T10:00:00-05:00']],
                     issues={'기준가 변경 확인 필요로 전략 중지': 7})
        self.assertEqual(coverage(daily), ('일부 관측', 1800, True, None))
        daily.update(observations=0)
        self.assertEqual(coverage(daily), ('미관측', 1800, True, 0))

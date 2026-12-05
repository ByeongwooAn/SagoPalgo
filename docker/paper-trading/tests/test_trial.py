from datetime import date, datetime, timedelta
from decimal import Decimal as D
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from market import DataError, KST, NEW_YORK, KisMarket, KisNasdaqMarket
from strategy import Costs, Tick, apply_tick, day_state, initial_state
from worker import Trial


DAY = date(2026, 11, 27)
START = datetime(2026, 11, 27, 9, tzinfo=KST)
COSTS = Costs(D(5), D(20))
AMOUNT = D(100000)


class Strategy(unittest.TestCase):
    def setUp(self):
        self.state = initial_state(D(1000000), START)
        self.day = day_state(self.state, DAY)
        self.day['prior'] = '1000000'
        self.clock = START

    def tick(self, price, volume='100'):
        self.clock += timedelta(seconds=10)
        apply_tick(self.state, self.day, Tick(self.clock, D(price), D(volume)), COSTS, AMOUNT)

    def fills(self):
        return [event for event in self.day['events'] if event['kind'] == '체결']

    def test_threshold_and_gap_use_a_new_observation_and_one_order(self):
        self.tick('950001')
        self.assertFalse(self.day['events'])
        self.tick('950000')
        self.assertIsNotNone(self.state['pending'])
        apply_tick(self.state, self.day, Tick(self.clock, D(880000), D(1)), COSTS, AMOUNT)
        self.assertFalse(self.fills())
        self.tick('880000')
        self.assertEqual(self.state['last_buy'], '880000')
        self.assertEqual(len(self.fills()), 1)
        self.tick('836001')
        self.assertIsNone(self.state['pending'])
        self.tick('836000')
        self.tick('810000')
        self.assertEqual(len(self.fills()), 2)
        self.assertEqual(self.state['last_buy'], '810000')

    def test_cash_is_the_only_limit_and_residual_cash_participates(self):
        self.state['cash'] = '163000'
        self.tick('940000')
        self.tick('940000')
        self.tick('880000')
        self.tick('880000')
        self.assertEqual(len(self.fills()), 2)
        self.assertLess(D(self.state['cash']), D(100))
        self.assertGreaterEqual(D(self.state['cash']), D(0))
        self.state = initial_state(D(1000000), START)
        self.day = day_state(self.state, DAY)
        self.day['prior'] = '1000000'
        price = D(940000)
        for _ in range(12):
            self.tick(price)
            self.tick(price)
            price = (price * D('.94')).to_integral_value()
        self.assertGreater(len(self.fills()), 5)
        self.assertGreaterEqual(D(self.state['cash']), D(0))
        self.assertGreater(D(self.state['max_invested']), D(950000))

    def test_sma_entry_requires_both_bounds_and_does_not_change_add_on(self):
        self.day.update(prior='1053000', entry_average='1087800')
        self.tick('1053001')
        self.assertIsNone(self.state['pending'])
        self.tick('1053000')
        self.assertEqual(D(self.state['pending']['threshold']), D('1053000'))
        self.tick('1053001')
        self.assertFalse(self.fills())
        self.day['entry_average'] = '1000000'
        self.tick('980001')
        self.assertIsNone(self.state['pending'])
        self.tick('980000')
        self.tick('980000')
        self.tick('931001')
        self.assertIsNone(self.state['pending'])
        self.tick('931000')
        self.assertEqual(D(self.state['pending']['threshold']), D('931000'))

    def test_partial_buy_preserves_order_basis_and_budget(self):
        self.tick('900000')
        self.tick('880000', '.05')
        self.assertEqual(D(self.state['quantity']), D('.05'))
        self.tick('880000')
        self.assertIsNone(self.state['pending'])
        self.assertEqual(self.state['last_buy'], '880000')
        self.assertGreaterEqual(D(self.state['cash']), D(900000))
        self.assertEqual({event['id'] for event in self.fills()}, {1})

    def test_partial_sale_then_reentry_uses_entire_liquidation(self):
        self.tick('90000')
        self.tick('90000')
        held = D(self.state['quantity'])
        self.tick('100000')
        self.tick('100000', '.4')
        self.tick('80000')
        self.tick('80000')
        self.assertIsNotNone(self.state['liquidation'])
        self.assertIsNone(self.state['pending'])
        self.tick('101000')
        self.tick('101000')
        average = (D(100000) * D('.4') + D(101000) * (held - D('.4'))) / held
        self.assertEqual(D(self.state['last_sale']), average)
        self.assertEqual(D(self.state['quantity']), D(0))
        self.tick(average * D('.95'))
        self.assertEqual(self.state['pending']['rule'], '직전 청산 평균 체결가 × 0.95')

    def test_profit_target_applies_costs_before_emitting_sell_signal(self):
        self.tick('90000')
        self.tick('90000')
        self.tick('94500')
        self.assertIsNone(self.state['pending'])
        self.tick('94850')
        self.assertEqual(self.state['pending']['side'], 'SELL')
        self.tick('94500')
        self.assertIsNone(self.state['pending'])
        self.assertEqual(len(self.fills()), 1)

    def test_whole_orders_stay_whole_and_keep_their_size_across_partial_fills(self):
        self.day['prior'] = '100000'
        self.state['orderSizing'] = dict(buy=dict(mode='SHARES', value='3'),
                                         sell=dict(mode='SHARES', value='2'))
        self.tick('90000')
        self.tick('90000', '.9')
        self.assertFalse(self.fills())
        self.tick('90000', '1.9')
        self.state['orderSizing']['buy'] = dict(mode='KRW', value='1')
        self.tick('90000')
        self.assertEqual([D(fill['quantity']) for fill in self.fills()], [D(1), D(2)])
        self.assertEqual(D(self.state['quantity']), D(3))

        self.tick('100000')
        self.tick('100000', '1.8')
        self.state['orderSizing']['sell'] = dict(mode='SHARES', value='3')
        self.tick('100000')
        self.assertEqual([D(fill['quantity']) for fill in self.fills()[2:]], [D(1), D(1)])
        self.assertEqual(D(self.state['quantity']), D(1))
        self.assertIsNone(self.state['pending'])
        self.assertIsNone(self.state['liquidation'])

    def test_whole_buy_requires_enough_available_cash_for_the_requested_shares(self):
        self.state['orderSizing'] = dict(buy=dict(mode='SHARES', value='2'), sell=None)
        tick = Tick(self.clock, D(90000), D(100))
        apply_tick(self.state, self.day, tick, COSTS, AMOUNT, buying_power=D(180089))
        self.assertIsNone(self.state['pending'])
        apply_tick(self.state, self.day, tick, COSTS, AMOUNT, buying_power=D(180090))
        self.assertEqual(D(self.state['pending']['remaining']), 2)
        self.assertEqual(D(self.state['pending']['budget']), 180090)

    def test_fractional_buy_budget_and_sell_gross_limit_apply_across_prices(self):
        self.state['orderSizing'] = dict(buy=dict(mode='KRW', value='250000'),
                                         sell=dict(mode='KRW', value='55000'))
        self.tick('100000')
        self.tick('100000', '1')
        self.tick('100000')
        buys = self.fills()
        self.assertEqual(sum(D(fill['quantity']) for fill in buys), D('2.4987'))
        self.assertLessEqual(sum(D(fill['gross']) + D(fill['fee']) for fill in buys), D(250000))

        self.tick('110000')
        self.tick('110000', '.1')
        self.tick('120000')
        sells = self.fills()[2:]
        self.assertEqual([D(fill['quantity']) for fill in sells], [D('.1'), D('.3666')])
        self.assertEqual(sum(D(fill['gross']) for fill in sells), D('54992'))
        self.assertEqual(D(self.state['quantity']), D('2.0321'))
        self.assertIsNone(self.state['pending'])


class FakeMarket:
    def __init__(self, clock):
        self.clock = clock
        self.base = D(1000000)
        self.price = D(900000)
        self.close_price = None
        self.adjusted_price = None
        self.close_evidence = None

    def is_open(self, day):
        return True

    def previous_close(self, day):
        return day - timedelta(days=1), D(1000000)

    def recent_closes(self, day, count):
        return [(day - timedelta(days=offset), D(1000000)) for offset in range(count, 0, -1)]

    def live(self, day, opening, closing):
        return self.base, Tick(self.clock[0], self.price, D(10))

    def close(self, day):
        return self.close_price

    def adjusted_close(self, day):
        return self.adjusted_price

    def corroborate_prior_close(self, prior_close, hold_day, base):
        return self.close_evidence


class Integration(unittest.TestCase):
    def test_quote_only_invalidates_http_500_with_expired_token_code(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.dict('os.environ', {'SAGOPALGO_KIS_APP_KEY': 'test', 'SAGOPALGO_KIS_APP_SECRET': 'test',
                                           'SAGOPALGO_KIS_BASE_URL': 'https://openapi.koreainvestment.com:9443'}):
                market = KisNasdaqMarket('AAPL', root / 'token.json', '1500')

            errors = [
                HTTPError('https://example.com', 500, 'test', {}, BytesIO(b'{"msg_cd":"OTHER"}')),
                HTTPError('https://example.com', 500, 'test', {}, BytesIO(b'{"msg_cd":"EGW00123"}')),
            ]
            with (patch.object(market, 'authenticate', return_value='test-token'),
                  patch.object(market.opener, 'open', side_effect=errors),
                  patch.object(market, 'invalidate_token') as invalidate):
                with self.assertRaisesRegex(DataError, 'KIS HTTP 500'):
                    market.overseas('price', 'HHDFS00000300')
                invalidate.assert_not_called()
                with self.assertRaisesRegex(DataError, 'KIS 시세 토큰 만료'):
                    market.overseas('price', 'HHDFS00000300')
                invalidate.assert_called_once_with('test-token')

    def test_rechecks_a_persisted_krx_hold_and_waits_for_a_new_tick(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            next_day = DAY + timedelta(days=1)
            cfg = root / 'test.json'
            cfg.write_text(json.dumps(dict(id='test-trial', symbol='000660', name='SK하이닉스',
                cash='1000000', order_amount='100000', fee_bps='5', sell_tax_bps='20',
                sessions={str(day): ['09:00', '15:30'] for day in (DAY, next_day)})), encoding='utf-8')
            clock = [START]
            market = FakeMarket(clock)
            args = (cfg, root / 'state', root / 'reports', lambda *_: market, lambda: clock[0])
            first = Trial(*args)
            self.addCleanup(first.lock.close)
            first.step()
            clock[0] += timedelta(seconds=10)
            first.step()
            clock[0] = START.replace(hour=15, minute=32)
            market.close_price = D(1000000)
            first.step()
            report = root / 'reports/test-trial/daily' / f'{DAY}.md'
            original_report = report.read_text(encoding='utf-8')
            orig_events = list(first.state['days'][str(DAY)]['events'])
            self.assertEqual(sum(event['kind'] == '체결' for event in orig_events), 1)
            market.base = D(1037000)
            market.price = D(850000)
            clock[0] = START + timedelta(days=1)
            self.assertEqual(first.step(), '기준가 확인 필요')
            self.assertIsNotNone(first.state['hold'])
            first.lock.close()

            trial = Trial(*args)
            self.addCleanup(trial.lock.close)
            with patch.object(market, 'corroborate_prior_close', wraps=market.corroborate_prior_close) as verify:
                self.assertEqual(trial.step(), '기준가 확인 필요')
                clock[0] += timedelta(seconds=10)
                self.assertEqual(trial.step(), '기준가 확인 필요')
                self.assertEqual(verify.call_count, 1)
            market.close_evidence = START.replace(hour=15, minute=32)
            clock[0] += timedelta(minutes=5)
            self.assertEqual(trial.step(), '정규장 관측')
            self.assertIsNone(trial.state['hold'])
            self.assertEqual(trial.state['days'][str(next_day)]['observations'], 0)
            self.assertEqual(trial.state['days'][str(next_day)]['prior'], '1037000')
            self.assertEqual(trial.state['days'][str(DAY)]['events'], orig_events)
            revised = report.read_text(encoding='utf-8')
            self.assertIn('종가 1,000,000.00원 → 1,037,000.00원', revised)
            self.assertNotEqual(
                next(line for line in original_report.splitlines() if line.startswith('- **일일 순손익')),
                next(line for line in revised.splitlines() if line.startswith('- **일일 순손익')))
            trial.lock.close()

            restarted = Trial(*args)
            self.addCleanup(restarted.lock.close)
            restarted.step()
            self.assertEqual(restarted.state['days'][str(next_day)]['observations'], 0)
            clock[0] += timedelta(seconds=10)
            restarted.step()
            self.assertEqual(restarted.state['days'][str(next_day)]['observations'], 1)
            self.assertEqual(restarted.state['pending']['side'], 'BUY')
            self.assertEqual(len(restarted.state['basis_recoveries']), 1)

    def test_corroboration_requires_the_unadjusted_daily_basis_and_one_closing_bar(self):
        market = object.__new__(KisMarket)
        hold_day = DAY + timedelta(days=3)
        close = START.replace(hour=15, minute=30)
        daily = {'stck_clpr': '1260000', 'prdy_vrss': '23000', 'flng_cls_code': '00',
                 'prtt_rate': '0.00', 'mod_yn': 'N', 'revl_issu_reas': ''}
        rows = {DAY: {'stck_clpr': '1237000'}, hold_day: daily}
        minutes = [
            {'stck_bsop_date': '20261127', 'stck_cntg_hour': '151900', 'stck_prpr': '1201000', 'cntg_vol': '10'},
            {'stck_bsop_date': '20261127', 'stck_cntg_hour': '153200', 'stck_prpr': '1237000', 'cntg_vol': '100'},
        ]
        market.daily_rows = lambda *_: rows
        market.domestic = lambda *_args, **_kwargs: {'output2': minutes}
        base = D(1237000)
        self.assertEqual(market.corroborate_prior_close(close, hold_day, base), close + timedelta(minutes=2))
        for field, value in [('flng_cls_code', '01'), ('prtt_rate', '0.50'), ('mod_yn', 'Y'),
                             ('prdy_vrss', '24000'), ('revl_issu_reas', '조정')]:
            with self.subTest(field=field), patch.dict(daily, {field: value}):
                self.assertIsNone(market.corroborate_prior_close(close, hold_day, base))
        minutes.append(dict(minutes[-1], stck_cntg_hour='153000', stck_prpr='1235000'))
        self.assertIsNone(market.corroborate_prior_close(close, hold_day, base))
        minutes.pop()
        minutes[-1]['stck_cntg_hour'] = '154000'
        self.assertIsNone(market.corroborate_prior_close(close, hold_day, base))

    def test_nasdaq_trades_keep_the_same_session_across_korea_midnight(self):
        market = object.__new__(KisNasdaqMarket)
        market.krw_per_usd, market.identity = D(1500), 'DNASNVDA'
        market.overseas = lambda endpoint, *_args, **_kwargs: (
            {'output': {'rsym': 'DNASNVDA', 'base': '120.50'}} if endpoint == 'price' else {
                'output1': {'rsym': 'DNASNVDA'},
                'output2': [{'khms': '235959', 'last': '118.25', 'evol': '3'}]})
        day = date(2026, 11, 30)
        opening = datetime(2026, 11, 30, 9, 30, tzinfo=NEW_YORK)
        closing = opening.replace(hour=16, minute=0)
        with patch('market.now', return_value=datetime(2026, 12, 1, 0, 0, 3, tzinfo=KST)):
            base, tick = market.live(day, opening, closing)
        self.assertEqual(tick.at, datetime(2026, 11, 30, 23, 59, 59, tzinfo=KST))
        self.assertEqual(tick.price, D('177375'))
        self.assertEqual(base, D('180750'))
        self.assertFalse(market.is_open(date(2026, 11, 26)))
        self.assertTrue(market.is_open(date(2026, 11, 27)))

    def test_nasdaq_worker_uses_exchange_dates_and_separate_krw_ledger(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = date(2026, 11, 30)
            cfg = root / 'test.json'
            cfg.write_text(json.dumps(dict(id='test-nvda', symbol='NVDA', name='엔비디아',
                market='NASDAQ', krw_per_usd='1500', cash='1000000', order_amount='100000',
                fee_bps='5', sell_tax_bps='20', sessions={str(target): ['09:30', '16:00']})), encoding='utf-8')
            clock = [datetime(2026, 11, 30, 23, 29, tzinfo=KST)]
            market = FakeMarket(clock)
            run = Trial(cfg, root / 'state', root / 'reports', lambda *_: market,
                        lambda: clock[0], sma_start=target)
            self.addCleanup(run.lock.close)
            self.assertEqual(run.step(), '대기')
            clock[0] = datetime(2026, 12, 1, 0, 1, tzinfo=KST)
            self.assertEqual(run.step(), '정규장 관측')
            self.assertIn(str(target), run.state['days'])
            self.assertNotIn('2026-12-01', run.state['days'])
            market.base += D('0.15')
            clock[0] += timedelta(seconds=10)
            self.assertEqual(run.step(), '정규장 관측')
            market.base -= D('0.30')
            clock[0] += timedelta(seconds=10)
            self.assertEqual(run.step(), '정규장 관측')
            market.base += D('0.45')
            clock[0] += timedelta(seconds=10)
            self.assertEqual(run.step(), '기준가 확인 필요')
            market.adjusted_price = market.base
            with patch.object(market, 'previous_close', wraps=market.previous_close) as verify:
                clock[0] += timedelta(minutes=5)
                self.assertEqual(run.step(), '기준가 확인 필요')
                verify.assert_called_once_with(target)
                clock[0] += timedelta(seconds=10)
                run.step()
                verify.assert_called_once()
                daily = run.state['days'][str(target)]
                self.assertEqual(D(daily['nasdaq_basis']['adjusted_close']), market.base)
                self.assertEqual(D(daily['nasdaq_basis']['raw_close']), D(1000000))
                self.assertEqual(D(daily['prior']), D(1000000))
            clock[0] = datetime(2026, 12, 1, 6, 2, tzinfo=KST)
            market.close_price = D('940000')
            self.assertEqual(run.step(), '종료')
            report = root / 'reports/test-nvda/daily/2026-11-30.md'
            self.assertIn('고정 환율 1 USD = 1,500.00원', report.read_text(encoding='utf-8'))
            self.assertIn('NASDAQ 기준가', report.read_text(encoding='utf-8'))

    def test_nasdaq_preopen_uses_rechecked_raw_close_and_confirms_before_rewriting(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            day = date(2026, 12, 4)
            cfg = root / 'test.json'
            cfg.write_text(json.dumps(dict(id='test-aapl', symbol='AAPL', name='애플',
                market='NASDAQ', krw_per_usd='1500', cash='1000000', order_amount='100000',
                fee_bps='5', sell_tax_bps='20', sessions={str(day): ['09:30', '16:00']})), encoding='utf-8')
            clock = [datetime(2026, 12, 4, 23, 26, tzinfo=KST)]
            market = FakeMarket(clock)
            market.base = D('520275')
            with patch.object(market, 'previous_close', return_value=(day - timedelta(days=1), market.base)) as fetch:
                run = Trial(cfg, root / 'state', root / 'reports', lambda *_: market, lambda: clock[0])
                self.addCleanup(run.lock.close)
                previous = day_state(run.state, day - timedelta(days=1))
                previous['close'] = dict(price='520350', asof='2026-12-04T06:02:00+09:00',
                                         cash='1000000', cost='0', quantity='0', realized='0')
                run.step()
                run.step()
                fetch.assert_called_once_with(day)
                self.assertEqual(previous['close']['price'], '520350')
                self.assertFalse(run.state['days'][str(day)]['events'])
                clock[0] = datetime(2026, 12, 4, 23, 30, 1, tzinfo=KST)
                self.assertEqual(run.step(allow_orders=False), '중지')
                fetch.assert_called_once()
                self.assertEqual(previous['close']['price'], '520275')
                self.assertEqual(run.state['nasdaq_close_checks'][0]['old_price'], '520350')
                self.assertEqual(run.state['days'][str(day)]['decision_observations'], 0)
                clock[0] += timedelta(seconds=10)
                self.assertEqual(run.step(), '정규장 관측')
                self.assertEqual(run.state['days'][str(day)]['decision_observations'], 1)

    def test_nasdaq_releases_persisted_rounding_hold_after_confirming_saved_close(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            day, previous = date(2026, 11, 30), date(2026, 11, 27)
            cfg = root / 'test.json'
            cfg.write_text(json.dumps(dict(id='test-aapl', symbol='AAPL', name='애플',
                market='NASDAQ', krw_per_usd='1500', cash='1000000', order_amount='100000',
                fee_bps='5', sell_tax_bps='20', sessions={str(day): ['09:30', '16:00']})), encoding='utf-8')
            clock = [datetime(2026, 11, 30, 23, 45, tzinfo=KST)]
            market = FakeMarket(clock)
            market.base = D('537810.15')
            args = (cfg, root / 'state', root / 'reports', lambda *_: market, lambda: clock[0])
            old = Trial(*args)
            self.addCleanup(old.lock.close)
            day_state(old.state, day).update(prior='537810.00', prior_date=str(previous))
            old.state['hold'] = dict(day=str(day), prior='537810.00', base='537810.15')
            old.save()
            old.lock.close()

            run = Trial(*args)
            self.addCleanup(run.lock.close)
            with patch.object(market, 'previous_close', side_effect=[
                (previous - timedelta(days=1), D('537810.00')),
                (previous, D('537810.15')),
                (previous, D('537810.00')),
            ]) as verify:
                for _ in range(2):
                    self.assertEqual(run.step(), '기준가 확인 필요')
                    clock[0] += timedelta(minutes=5)
                self.assertEqual(run.step(), '정규장 관측')
                self.assertEqual(verify.call_args.args, (day,))

            self.assertIsNone(run.state['hold'])
            self.assertEqual(run.state['basis_recoveries'][0]['method'], 'nasdaq-tolerance')
            self.assertEqual(run.state['days'][str(day)]['prior'], '537810.00')
            self.assertEqual(run.state['days'][str(day)]['observations'], 0)
            clock[0] += timedelta(seconds=10)
            run.step()
            self.assertEqual(run.state['days'][str(day)]['observations'], 1)
            clock[0] = datetime(2026, 12, 1, 6, 2, tzinfo=KST)
            market.close_price = D('531000')
            run.step()
            report = root / 'reports/test-aapl/daily/2026-11-30.md'
            self.assertIn('허용 오차 확인 후 보류 해제', report.read_text(encoding='utf-8'))

    def test_nasdaq_rechecks_out_of_tolerance_hold_and_waits_for_the_next_tick(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            day, previous = date(2026, 12, 4), date(2026, 12, 3)
            cfg = root / 'test.json'
            cfg.write_text(json.dumps(dict(id='test-nvda', symbol='NVDA', name='엔비디아',
                market='NASDAQ', krw_per_usd='1500', cash='1000000', order_amount='100000',
                fee_bps='5', sell_tax_bps='20', sessions={str(day): ['09:30', '16:00']})), encoding='utf-8')
            clock = [datetime(2026, 12, 4, 23, 31, tzinfo=KST)]
            market = FakeMarket(clock)
            market.base = D('225855')
            run = Trial(cfg, root / 'state', root / 'reports', lambda *_: market, lambda: clock[0])
            self.addCleanup(run.lock.close)
            daily = day_state(run.state, day)
            daily.update(prior='225894.9', prior_date=str(previous))
            run.state['hold'] = dict(day=str(day), prior='225894.9', base='225855')
            with patch.object(market, 'previous_close', return_value=(previous, market.base)):
                self.assertEqual(run.step(), '정규장 관측')
            self.assertIsNone(run.state['hold'])
            self.assertEqual(D(daily['prior']), market.base)
            self.assertEqual(daily['observations'], 0)
            clock[0] += timedelta(seconds=10)
            run.step()
            self.assertEqual(daily['observations'], 1)

    def test_restart_retains_pending_and_emits_daily_and_final_reports(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / 'test.json'
            config.write_text(json.dumps(dict(id='test-trial', symbol='000660', name='SK하이닉스',
                cash='1000000', order_amount='100000', fee_bps='5', sell_tax_bps='20',
                sessions={str(DAY): ['09:00', '15:30']}), indent=2), encoding='utf-8')
            clock = [START]
            market = FakeMarket(clock)
            arguments = (config, root / 'state', root / 'reports', lambda *_: market, lambda: clock[0])
            first = Trial(*arguments)
            self.assertEqual(first.step(), '정규장 관측')
            self.assertTrue(first.state['pending'])
            first.lock.close()
            config.write_bytes(config.read_bytes().replace(b'\n', b'\r\n'))

            trial = Trial(*arguments)
            self.addCleanup(trial.lock.close)
            trial.step()
            self.assertEqual(trial.state['cash'], '1000000')
            clock[0] += timedelta(minutes=2)
            trial.step()
            self.assertLess(D(trial.state['cash']), D(1000000))
            clock[0] = START.replace(hour=15, minute=32)
            self.assertEqual(trial.step(), '종료')
            daily = root / 'reports/test-trial/daily/2026-11-27.md'
            final = root / 'reports/test-trial/final.md'
            self.assertIn('종가 자료 대기', final.read_text(encoding='utf-8'))
            self.assertIn('일일 순손익 미확정', daily.read_text(encoding='utf-8'))
            market.close_price = D(920000)
            clock[0] += timedelta(minutes=1)
            trial.step()
            report = daily.read_text(encoding='utf-8')
            self.assertIn('최초', report)
            self.assertIn('순손익 1,913.00원', report)
            self.assertEqual(report.count('매수 체결\n'), 1)
            self.assertIn('관측 공백 2건', report)
            self.assertIn('최종 순손익 1,913.00원', final.read_text(encoding='utf-8'))
            dashboard = json.loads((root / 'reports/test-trial/dashboard.json').read_text(encoding='utf-8'))
            self.assertEqual(dashboard['fillCount'], 1)
            self.assertEqual(D(dashboard['portfolio']['netAsset']), D('1001913'))
            self.assertEqual(D(dashboard['closedDays'][0]['profit']), D('1913'))
            self.assertIsNone(trial.state['pending'])
            trial.lock.close()

    def test_new_rule_waits_for_complete_history_and_publishes_basis(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / 'test.json'
            config.write_text(json.dumps(dict(id='test-trial', symbol='000660', name='SK하이닉스',
                cash='1000000', order_amount='100000', fee_bps='5', sell_tax_bps='20',
                sessions={str(DAY): ['09:00', '15:30']})), encoding='utf-8')
            clock = [START]
            market = FakeMarket(clock)
            market.price = D(970000)
            trial = Trial(config, root / 'state', root / 'reports', lambda *_: market,
                          lambda: clock[0], sma_start=DAY)
            self.addCleanup(trial.lock.close)
            with patch.object(market, 'recent_closes', side_effect=DataError('종가 누락')):
                self.assertEqual(trial.step(), '시세 확인 대기')
            self.assertIsNone(trial.state['pending'])
            clock[0] += timedelta(seconds=10)
            self.assertEqual(trial.step(), '정규장 관측')
            self.assertIsNotNone(trial.state['pending'])
            data = root / 'reports/test-trial/dashboard.json'
            entry = json.loads(data.read_text(encoding='utf-8'))['entry']
            self.assertEqual(D(entry['averageClose']), D(1000000))
            self.assertEqual(D(entry['threshold']), D(980000))
            self.assertEqual(entry['effectiveFrom'], str(DAY))

    def test_rejects_stale_and_halted_quotes(self):
        market = object.__new__(KisMarket)
        fresh = {'stck_cntg_hour': '090003', 'stck_prpr': '930000', 'cnqn': '4'}
        market.domestic = lambda endpoint, *_args, **_kwargs: (
            {'output': {'stck_sdpr': '1000000', 'temp_stop_yn': 'N'}}
            if endpoint == 'inquire-price' else {'output2': [fresh]})
        with patch('market.now', return_value=START + timedelta(seconds=10)):
            self.assertEqual(market.live(DAY, START, START.replace(hour=15))[1].price, D(930000))
        with patch('market.now', return_value=START + timedelta(seconds=19)):
            with self.assertRaises(DataError):
                market.live(DAY, START, START.replace(hour=15))
        market.domestic = lambda *_args, **_kwargs: {'output': {'stck_sdpr': '1000000', 'temp_stop_yn': 'Y'}}
        with self.assertRaisesRegex(DataError, '거래정지'):
            market.live(DAY, START, START.replace(hour=15))

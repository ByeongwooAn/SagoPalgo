from datetime import date, datetime, timedelta
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from market import KST
from runtime import Runtime, handler
from shared_account import RunChanged
from strategy import D


GROUP = Path(__file__).resolve().parents[1] / 'trials/shared-2026-11-30.json'
AT = datetime(2026, 12, 1, 10, tzinfo=KST)
LEGACY = '2026-11-27-000660'


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.clock = lambda: AT
        self.runtime = self.restore()
        self.account = self.runtime.account

    def restore(self):
        return Runtime(self.root, self.root / 'reports', GROUP, date(2026, 11, 30), self.clock)

    def test_registration_joins_original_cash_and_restores_without_seed_or_repeat(self):
        self.account.deposit('deposit', D(1000000), self.clock)
        legacy = self.account.load(LEGACY)
        self.assertEqual(self.runtime.register('KRX', '000660')['runId'], LEGACY)
        row = self.runtime.register('NASDAQ', 'MSFT')
        run = row['runId']
        self.assertEqual(run, 'auto-nasdaq-msft')
        self.assertEqual(self.account.summary(run)['paidInCapital'], '2000000')
        self.assertIsNone(self.account.summary(run)['seedOrder'])
        self.assertEqual(self.account.load(LEGACY), legacy)
        self.assertEqual(len(self.runtime.list_runs()), 7)
        self.assertEqual(self.restore().register('NASDAQ', 'MSFT'), row)
        self.assertEqual(len(self.restore().list_runs()), 7)

    def test_pause_releases_reservation_and_rejects_work_started_before_pause(self):
        run = self.runtime.register('KRX', '035420')['runId']
        state = self.account.load(run)
        state['pending'] = dict(id=1, side='BUY', budget='100000', spent='20000', filled='1',
                                gross='19990', remaining='80000')
        state.update(quantity='1', cash='980000', cost='20000')
        self.account.save(run, state, revision=0)
        self.assertEqual(self.account.summary(run)['reservedCash'], '80000')

        self.assertFalse(self.runtime.set_enabled(run, False)['enabled'])
        self.assertFalse(self.restore().register('KRX', '035420')['enabled'])
        self.assertEqual(self.account.summary(run)['reservedCash'], '0')
        self.assertEqual(self.account.load(run)['quantity'], '1')
        self.assertIsNone(self.account.load(run)['pending'])
        with self.assertRaises(RunChanged):
            self.account.save(run, state, lambda _: self.fail('stale worker executed'), revision=0)
        with self.assertRaises(RunChanged):
            self.account.save(run, self.account.load(run), lambda _: self.fail('paused worker executed'), revision=1)

        self.clock = lambda: AT + timedelta(minutes=1)
        self.assertTrue(self.restore().set_enabled(run, True)['enabled'])
        self.assertEqual(self.account.load(run)['orders_enabled_at'], self.clock().isoformat())
        self.assertTrue(self.restore().set_enabled(run, True)['enabled'])
        self.assertEqual(next(row[3] for row in self.account.runs() if row[0] == run), 2)

    def test_internal_api_does_not_accept_invalid_or_expired_registrations(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler(self.runtime))
        self.addCleanup(server.server_close)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}/runs'

        def send(path='', method='GET', data=None):
            request = Request(base + path, data=data, method=method,
                              headers={'Content-Type': 'application/json'})
            with urlopen(request, timeout=3) as response:
                return json.load(response)

        self.assertEqual(len(send()), 6)
        run = send('/KRX/035420', 'PUT')['runId']
        self.assertFalse(send(f'/{run}/state', 'PUT', b'{"enabled":false}')['enabled'])
        with self.assertRaises(HTTPError) as invalid:
            send(f'/{run}/state', 'PUT', b'{"enabled":"true"}')
        self.assertEqual(invalid.exception.code, 400)
        with self.assertRaises(HTTPError) as unknown:
            send('/missing/state', 'PUT', b'{"enabled":false}')
        self.assertEqual(unknown.exception.code, 404)
        with self.assertRaises(HTTPError) as mismatch:
            send('/KRX/GOOG', 'PUT')
        self.assertEqual(mismatch.exception.code, 400)
        self.runtime.clock = lambda: AT + timedelta(days=10)
        with self.assertRaises(HTTPError) as expired:
            send('/NASDAQ/MSFT', 'PUT')
        self.assertEqual(expired.exception.code, 400)

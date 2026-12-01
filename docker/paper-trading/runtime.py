"""One paper service for all explicitly registered trials."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import re
import sqlite3
from threading import Thread
from time import monotonic, sleep

from market import KST, NEW_YORK, now
from shared_account import RunChanged, SharedAccount, last_price
from worker import POLL_SECONDS, Trial


LOG = logging.getLogger('paper-runtime')
MARKETS = {'KRX': (KST, r'[0-9]{6}'), 'NASDAQ': (NEW_YORK, r'[A-Z]{1,5}')}
TRIAL_LIMIT = 24


def market_sessions(profile, at):
    zone = MARKETS[profile.get('market', 'KRX')][0]
    return {day: hours for day, hours in profile['sessions'].items()
            if datetime.combine(date.fromisoformat(day), time.fromisoformat(hours[1]), zone) > at}


def order_sizing(body):
    if not isinstance(body, dict) or body.keys() != {'buy', 'sell'}:
        raise ValueError('매수·매도 거래 설정을 각각 지정하세요.')
    for setting in body.values():
        if setting is None:
            continue
        if (not isinstance(setting, dict) or setting.keys() != {'mode', 'value'}
                or setting['mode'] not in ('SHARES', 'KRW')
                or not isinstance(setting['value'], str) or not re.fullmatch(r'[1-9][0-9]{0,11}', setting['value'])):
            raise ValueError('거래 방식과 1 이상 12자리 이하의 정수 수량 또는 원화 금액을 입력하세요.')
    return body


class Runtime:
    def __init__(self, storage, reports, group, sma_start, clock=now):
        self.storage, self.reports = storage, reports
        self.profiles = group.parent
        self.sma_start, self.clock = sma_start, clock
        self.account = SharedAccount(storage)
        if not self.account.path.is_file():
            self.account.initialize(group, storage, clock, seed_orders=False)
        self.account.configure_runtime()
        self.templates = {}
        for run in json.loads(group.read_text(encoding='utf-8'))['runs']:
            profile = json.loads((self.profiles / f'{run}.json').read_bytes())
            market = profile.get('market', 'KRX')
            if market not in self.templates or min(profile['sessions']) > min(self.templates[market]['sessions']):
                self.templates[market] = profile

    def list_runs(self):
        at = self.clock()
        rows = []
        for run, profile, enabled, _, state in self.account.runs(include_state=True):
            price = last_price(state)
            rows.append(dict(runId=run, market=profile.get('market', 'KRX'), stockCode=profile['symbol'],
                             stockName=profile['name'], enabled=enabled, expired=not market_sessions(profile, at),
                             orderSizing=state.get('orderSizing', dict(buy=None, sell=None)),
                             referencePriceKrw=None if price is None else format(price, 'f')))
        return rows

    def register(self, market, symbol):
        if market not in MARKETS or not re.fullmatch(MARKETS[market][1], symbol):
            raise ValueError('시장과 종목코드 형식을 확인하세요.')
        for row in self.list_runs():
            if (row['market'], row['stockCode']) == (market, symbol):
                return row
        profile = self.templates[market]
        at = self.clock()
        sessions = market_sessions(profile, at)
        if not sessions:
            raise ValueError('등록 가능한 시험 거래일이 없습니다.')
        run = f'auto-{market.lower()}-{symbol.lower()}'
        actual = self.account.register(dict(profile, id=run, market=market, symbol=symbol,
                                            name=symbol, sessions=sessions), at, TRIAL_LIMIT)
        return next(row for row in self.list_runs() if row['runId'] == actual)

    def set_enabled(self, run, enabled):
        row = next((row for row in self.list_runs() if row['runId'] == run), None)
        if row is None:
            raise KeyError(run)
        if enabled and row['expired']:
            raise ValueError('시험 거래 기간이 종료된 종목입니다.')
        self.account.set_enabled(run, enabled, self.clock())
        return next(row for row in self.list_runs() if row['runId'] == run)

    def set_order_sizing(self, run, body):
        self.account.set_order_sizing(run, order_sizing(body))
        return next(row for row in self.list_runs() if row['runId'] == run)

    def run(self):
        trials, jobs, due = {}, {}, {}
        with ThreadPoolExecutor(max_workers=6, thread_name_prefix='paper') as pool:
            while True:
                for run, future in list(jobs.items()):
                    if not future.done():
                        continue
                    del jobs[run]
                    try:
                        status = future.result()
                        due[run] = monotonic() + (60 if status == '종료' else POLL_SECONDS)
                    except RunChanged:
                        trials.pop(run).lock.close()
                        due[run] = 0
                    except Exception:
                        trials.pop(run).lock.close()
                        LOG.exception('%s 처리 실패. 저장된 원장에서 복구합니다.', run)
                        due[run] = monotonic() + POLL_SECONDS
                for run, profile, enabled, revision, _ in sorted(self.account.runs(), key=lambda row: due.get(row[0], 0)):
                    if run in jobs:
                        continue
                    trial = trials.get(run)
                    if trial is not None and trial.revision != revision:
                        trials.pop(run).lock.close()
                        trial = None
                        due[run] = 0
                    if monotonic() < due.get(run, 0) or len(jobs) >= 6:
                        continue
                    if trial is None:
                        try:
                            source = self.profiles / f'{run}.json'
                            if not source.is_file():
                                source = json.dumps(profile, ensure_ascii=False).encode('utf-8')
                            trial = Trial(source, self.storage, self.reports, clock=self.clock,
                                          sma_start=self.sma_start, revision=revision)
                        except (OSError, ValueError, sqlite3.Error):
                            LOG.exception('%s 원장 복원 대기', run)
                            due[run] = monotonic() + POLL_SECONDS
                            continue
                        trials[run] = trial
                    jobs[run] = pool.submit(trial.step, allow_orders=enabled)
                sleep(1)


def handler(runtime):
    class RegistrationHandler(BaseHTTPRequestHandler):
        def respond(self, status, data):
            content = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            if self.path != '/runs':
                self.respond(404, {'message': '경로를 찾을 수 없습니다.'})
                return
            try:
                rows = runtime.list_runs()
                self.respond(200, rows)
            except sqlite3.Error:
                self.respond(503, {'message': '모의매매 원장을 읽을 수 없습니다.'})

        def do_PUT(self):
            add = re.fullmatch(r'/runs/(KRX|NASDAQ)/([A-Z0-9]{1,6})', self.path)
            update = re.fullmatch(r'/runs/([a-z0-9-]{1,64})/(state|order-sizing)', self.path)
            try:
                if add:
                    self.respond(200, runtime.register(*add.groups()))
                elif update:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 256 or self.headers.get_content_type() != 'application/json':
                        raise ValueError('종목 설정 요청 형식이 잘못되었습니다.')
                    body = json.loads(self.rfile.read(size))
                    if update[2] == 'order-sizing':
                        self.respond(200, runtime.set_order_sizing(update[1], body))
                    elif not isinstance(body, dict) or type(body.get('enabled')) is not bool:
                        raise ValueError('중지·재개 상태를 지정하세요.')
                    else:
                        self.respond(200, runtime.set_enabled(update[1], body['enabled']))
                else:
                    self.respond(404, {'message': '경로를 찾을 수 없습니다.'})
            except KeyError:
                self.respond(404, {'message': '등록된 모의매매 종목이 없습니다.'})
            except json.JSONDecodeError:
                self.respond(400, {'message': '종목 설정 요청 형식이 잘못되었습니다.'})
            except ValueError as error:
                self.respond(400, {'message': str(error)})
            except sqlite3.Error:
                self.respond(503, {'message': '모의매매 원장을 갱신할 수 없습니다.'})

        def log_message(self, format, *args):
            if self.command != 'GET':
                LOG.info(format, *args)

    return RegistrationHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage', type=Path, default=Path('/state'))
    parser.add_argument('--reports', type=Path, default=Path('/reports'))
    parser.add_argument('--group', type=Path, default=Path('trials/shared-2026-11-30.json'))
    parser.add_argument('--sma-start', type=date.fromisoformat, default=date(2026, 11, 30))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    args.storage.mkdir(parents=True, exist_ok=True)
    with (args.storage / 'runtime.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        runtime = Runtime(args.storage, args.reports, args.group, args.sma_start)
        with ThreadingHTTPServer(('0.0.0.0', 8093), handler(runtime)) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            runtime.run()


if __name__ == '__main__':
    main()

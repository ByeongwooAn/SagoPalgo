"""Run one paper trial and publish crash-recoverable local reports."""

import argparse
from datetime import date, datetime, time, timedelta
import fcntl
import json
import logging
import os
from pathlib import Path
import re
from time import sleep

from market import DataError, KST, NEW_YORK, KisMarket, KisNasdaqMarket, now
from reports import dashboard, publish
from shared_account import SharedAccount, fingerprint
from strategy import (Costs, D, PREVIOUS_CLOSE_RULE, SMA_RULE, apply_tick, day_state,
                      finish_order, initial_state, mark_risk)


POLL_SECONDS = 10
GAP_SECONDS = 30
BASIS_RECHECK_INTERVAL = timedelta(minutes=5)
PREOPEN_REFERENCE_WINDOW = timedelta(minutes=5)
PREOPEN_RETRY_INTERVAL = timedelta(minutes=1)
NASDAQ_BASIS_TOLERANCE_USD = D('0.0001')
LOG = logging.getLogger('paper-trial')


def atomic_write(path, string, durable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    with temp.open('w', encoding='utf-8', newline='\n') as file:
        file.write(string)
        file.flush()
        os.fsync(file.fileno())
    temp.replace(path)
    if durable:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


class Trial:
    def __init__(self, config_path, storage, reports, market_factory=None, clock=now, sma_start=None,
                 revision=None):
        raw = config_path if isinstance(config_path, bytes) else config_path.read_bytes()
        self.config = json.loads(raw)
        cfg = self.config
        trial_id = cfg['id']
        if not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', trial_id):
            raise ValueError('잘못된 모의실험 식별자입니다.')
        self.fingerprint = fingerprint(raw)
        self.revision = revision
        self.start_cash = D(cfg['cash'])
        self.order_amount = D(cfg['order_amount'])
        self.costs = Costs(D(cfg['fee_bps']), D(cfg['sell_tax_bps']))
        self.market_name = cfg.get('market', 'KRX')
        self.wait_until_next_session = cfg.get('wait_until_next_session', False)
        if self.market_name not in {'KRX', 'NASDAQ'}:
            raise ValueError('지원하지 않는 모의매매 시장입니다.')
        self.zone = NEW_YORK if self.market_name == 'NASDAQ' else KST
        self.sessions = {}
        for key, times in cfg['sessions'].items():
            day = date.fromisoformat(key)
            opening, closing = (datetime.combine(day, time.fromisoformat(t), self.zone) for t in times)
            if opening >= closing:
                raise ValueError('잘못된 모의실험 세션입니다.')
            self.sessions[day] = (opening, closing)
        if not self.sessions or min(self.start_cash, self.order_amount) <= 0 or min(
                self.costs.fee_bps, self.costs.sell_tax_bps) < 0 or self.costs.fee_bps + self.costs.sell_tax_bps >= 10000:
            raise ValueError('잘못된 모의실험 비용 또는 세션 설정입니다.')
        self.finish_at = self.sessions[max(self.sessions)][1] + timedelta(minutes=2)
        self.sma_start = sma_start
        self.clock = clock
        self.folder = storage / trial_id
        self.folder.mkdir(parents=True, exist_ok=True)
        self.report_path = reports / trial_id
        self.state_path = self.folder / 'ledger.json'
        self.lock = (self.folder / 'worker.lock').open('a')
        try:
            self.restore(storage, cfg, trial_id, market_factory)
        except Exception:
            self.lock.close()
            raise
        self.last_close_attempt = {}
        self.last_basis_check = None
        self.last_preopen_check = None
        self.last_issue = None
        self.last_status = None

    def restore(self, storage, cfg, trial_id, market_factory):
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        account = SharedAccount(storage)
        shared_state = account.load(trial_id)
        self.account = account if shared_state is not None else None
        if shared_state is not None:
            self.state = shared_state
        elif self.state_path.exists():
            self.state = json.loads(self.state_path.read_text(encoding='utf-8'))
        else:
            self.state = initial_state(self.start_cash, self.clock())
            self.state['config_sha256'] = self.fingerprint
            self.save()
        if self.state.get('config_sha256') != self.fingerprint:
            raise ValueError('기존 가상 원장의 실행 설정이 다릅니다. 새 실행 식별자가 필요합니다.')
        token_path = storage / 'kis-token.json'
        if market_factory is not None:
            self.market = market_factory(cfg['symbol'], token_path)
        elif self.market_name == 'NASDAQ':
            self.market = KisNasdaqMarket(cfg['symbol'], token_path, cfg['krw_per_usd'])
        else:
            self.market = KisMarket(cfg['symbol'], token_path)

    def save(self, change=None):
        if self.account is not None:
            self.account.save(self.config['id'], self.state, change, self.revision)
        elif change is not None:
            change(None)
        atomic_write(self.state_path, json.dumps(self.state, ensure_ascii=False, indent=2) + '\n', durable=True)

    def add_issue(self, daily, issue):
        daily['issues'][issue] = daily['issues'].get(issue, 0) + 1
        if issue != self.last_issue:
            LOG.warning('%s', issue)
            self.last_issue = issue

    def verify_session(self, day, daily):
        if daily['open'] is None:
            daily['open'] = self.market.is_open(day)
        return daily['open']

    def sma_applies(self, day):
        return self.sma_start is not None and day >= self.sma_start

    def prepare_reference(self, day, daily, *, refresh=False):
        first_entry = not D(self.state['quantity']) and self.state['last_sale'] is None
        seed = self.state.get('seed_order')
        seed_waiting = seed and seed['status'] in {'QUEUED', 'ACTIVE'}
        need_sma = self.sma_applies(day) and first_entry and not seed_waiting
        rule = SMA_RULE if self.sma_applies(day) else PREVIOUS_CLOSE_RULE
        if daily.get('entry_rule', rule) != rule and daily['observations']:
            raise DataError('장중 최초 매수 규칙 변경 확인 필요')
        saved_reference = self.market_name != 'NASDAQ' or daily.get('nasdaq_reference_checked_at') or daily['observations']
        if not refresh and saved_reference and daily['prior'] is not None and (
                not need_sma or daily.get('entry_average') is not None):
            return
        rows = self.market.recent_closes(day, 5) if need_sma else [self.market.previous_close(day)]
        closes = []
        for session, price in rows:
            recorded = self.state['days'].get(str(session), {}).get('close')
            # A same-session KRX close already observed by this trial takes priority over later daily lookups.
            if self.market_name == 'KRX' and recorded and recorded['price']:
                price = D(recorded['price'])
            closes.append((session, price))
        prior_date, prior = closes[-1]
        daily.update(prior=str(prior), prior_date=prior_date.isoformat(), entry_rule=rule)
        if need_sma:
            daily['entry_average'] = str(sum(price for _, price in closes) / 5)
            daily['entry_closes'] = [[session.isoformat(), str(price)] for session, price in closes]
        if self.market_name == 'NASDAQ':
            daily['nasdaq_reference_checked_at'] = self.clock().isoformat()

    def precheck_nasdaq_reference(self, at, opening):
        if self.state['hold'] or not opening - PREOPEN_REFERENCE_WINDOW <= at < opening:
            return
        daily = day_state(self.state, at.date())
        if daily.get('nasdaq_reference_checked_at'):
            return
        if self.last_preopen_check is not None and at - self.last_preopen_check < PREOPEN_RETRY_INTERVAL:
            return
        self.last_preopen_check = at
        try:
            if self.verify_session(at.date(), daily):
                self.prepare_reference(at.date(), daily, refresh=True)
        except DataError as exc:
            self.add_issue(daily, str(exc))
        self.save()

    def basis_matches(self, prior, base):
        if self.market_name == 'NASDAQ':
            return abs(prior - base) <= NASDAQ_BASIS_TOLERANCE_USD * D(self.config['krw_per_usd'])
        return prior == base

    def recheck_basis(self, at):
        hold = self.state['hold']
        if hold is None:
            return
        base = D(hold['base'])
        if self.last_basis_check is not None and at - self.last_basis_check < BASIS_RECHECK_INTERVAL:
            return
        self.last_basis_check = at
        held_day = self.state['days'].get(hold['day'], {})
        prior = held_day.get('prior_date')
        if prior is None or held_day.get('prior') != hold['prior']:
            return
        previous_day = date.fromisoformat(prior)
        hold_day = date.fromisoformat(hold['day'])
        if previous_day >= hold_day:
            return
        if self.market_name == 'NASDAQ':
            self.recheck_nasdaq_basis(at, hold, previous_day, hold_day)
            return
        if previous_day not in self.sessions:
            return
        mark = self.state['days'].get(prior, {}).get('close')
        if not mark or mark['price'] is None or D(mark['price']) != D(hold['prior']):
            return
        try:
            close_bar = self.market.corroborate_prior_close(self.sessions[previous_day][1], hold_day, base)
        except DataError as exc:
            LOG.warning('%s', exc)
            return
        if close_bar is None:
            return

        resolved = self.clock().astimezone(KST)
        self.state.setdefault('basis_recoveries', []).append(dict(
            hold_day=hold['day'], close_day=prior, old_price=mark['price'], new_price=str(base),
            old_close_asof=mark['asof'], close_bar_at=close_bar.isoformat(), resolved_at=resolved.isoformat()))
        mark.update(price=str(base), asof=resolved.isoformat())
        held_day['prior'] = str(base)
        if held_day.get('entry_average') is not None:
            rows = held_day['entry_closes']
            for row in rows:
                if row[0] == prior:
                    row[1] = str(base)
            held_day['entry_average'] = str(sum(D(row[1]) for row in rows) / len(rows))
        self.resume_after_basis_check(at, resolved, '기준가 정정으로 잔량 취소')
        LOG.info('%s 종가 %s원 → %s원 정정, 기준가 보류 해제', prior, hold['prior'], base)

    def recheck_nasdaq_basis(self, at, hold, previous_day, hold_day):
        try:
            confirmed_day, confirmed_price = self.market.previous_close(hold_day)
        except DataError as exc:
            LOG.warning('%s %s', self.config['id'], exc)
            return
        if confirmed_day != previous_day:
            return

        daily = self.state['days'][hold['day']]
        base, previous = D(hold['base']), D(hold['prior'])
        if not self.basis_matches(confirmed_price, base):
            try:
                adjusted = self.market.adjusted_close(previous_day)
            except DataError as exc:
                LOG.warning('%s %s', self.config['id'], exc)
                return
            if adjusted is not None and self.basis_matches(adjusted, base):
                daily['nasdaq_basis'] = dict(raw_close=str(confirmed_price), quote_base=str(base),
                                            adjusted_close=str(adjusted))
                self.save()
            return
        if self.basis_matches(previous, base) and confirmed_price != previous:
            return

        resolved = self.clock().astimezone(KST)
        daily['nasdaq_basis'] = dict(raw_close=str(confirmed_price), quote_base=str(base))
        daily['nasdaq_reference_checked_at'] = resolved.isoformat()
        self.reconcile_nasdaq_close(daily, confirmed_price, base, resolved)
        self.state.setdefault('basis_recoveries', []).append(dict(
            method='nasdaq-tolerance', hold_day=hold['day'], close_day=previous_day.isoformat(),
            prior=str(confirmed_price), old_prior=hold['prior'], base=hold['base'], resolved_at=resolved.isoformat()))
        self.resume_after_basis_check(at, resolved, '기준가 재검증으로 잔량 취소')

    def reconcile_nasdaq_close(self, daily, confirmed, base, at):
        previous_day = daily['prior_date']
        mark = self.state['days'].get(previous_day, {}).get('close')
        if mark and (mark['price'] is None or D(mark['price']) != confirmed):
            self.state.setdefault('nasdaq_close_checks', []).append(dict(
                day=previous_day, old_price=mark['price'], old_asof=mark['asof'], raw_close=str(confirmed),
                quote_base=str(base), checked_at=at.isoformat()))
            mark.update(price=str(confirmed), asof=at.isoformat())
        daily['prior'] = str(confirmed)
        if daily.get('entry_closes'):
            daily['entry_closes'][-1][1] = str(confirmed)
            daily['entry_average'] = str(sum(D(price) for _, price in daily['entry_closes']) / 5)

    def resume_after_basis_check(self, at, resolved, reason):
        hold = self.state['hold']
        pending = self.state['pending']
        if pending is not None and not pending.get('seed'):
            finish_order(self.state, day_state(self.state, at.date()), resolved, reason)
        self.state['hold'] = None
        self.last_issue = None
        self.state['days'][hold['day']]['basis_resolved_at'] = resolved.isoformat()
        self.save()
        LOG.info('%s %s 기준가 보류 해제 · %s', self.config['id'], hold['day'], reason)

    def monitor(self, day, opening, closing, allow_orders=True):
        daily = day_state(self.state, day)
        try:
            if not self.verify_session(day, daily):
                return
            if self.state['hold']:
                raise DataError('기준가 변경 확인 필요로 전략 중지')
            self.prepare_reference(day, daily)
            base, tick = self.market.live(day, opening, closing)
            if not self.basis_matches(D(daily['prior']), base):
                self.state['hold'] = dict(day=str(day), prior=daily['prior'], base=str(base))
                daily['basis_hold'] = dict(self.state['hold'], at=self.clock().isoformat())
                self.last_basis_check = None
                LOG.warning('%s %s 기준가 보류 발생 · 전일 종가 %s · 장중 기준가 %s',
                            self.config['id'], day, daily['prior'], base)
                raise DataError('기준가 변경 확인 필요로 전략 중지')
        except DataError as exc:
            self.add_issue(daily, str(exc))
            self.save()
            return

        if daily['last'] is not None and tick.at <= datetime.fromisoformat(daily['last']):
            return
        start = datetime.fromisoformat(self.state['started']).replace(microsecond=0)
        if tick.at < start:
            return
        recoveries = self.state.get('basis_recoveries')
        if recoveries and tick.at <= datetime.fromisoformat(recoveries[-1]['resolved_at']):
            return
        if self.market_name == 'NASDAQ' and not daily.get('nasdaq_basis'):
            prior = D(daily['prior'])
            daily['nasdaq_basis'] = dict(raw_close=str(prior), quote_base=str(base))
            self.reconcile_nasdaq_close(daily, prior, base, self.clock())
        previous = datetime.fromisoformat(daily['last']) if daily['last'] else max(start, opening)
        if tick.at - previous > timedelta(seconds=GAP_SECONDS):
            daily['gaps'].append([previous.isoformat(), tick.at.isoformat()])
        if daily['first'] is None:
            daily['first'] = tick.at.isoformat()
            LOG.info('%s 첫 시세 확인 KIS %s %s원 공급자 %s', day, self.market_name, tick.price, tick.at.isoformat())
        if self.last_issue:
            LOG.info('%s 정규장 시세 수신 재개', self.market_name)
            self.last_issue = None
        daily['last'] = tick.at.astimezone(KST).isoformat()
        daily['last_price'] = str(tick.price)
        if not daily['observations']:
            daily.setdefault('decision_observations', 0)
        daily['observations'] += 1
        before = len(daily['events'])
        threshold = self.state.get('orders_enabled_at')
        if allow_orders and (threshold is None or tick.at >= datetime.fromisoformat(threshold)):
            if 'decision_observations' in daily:
                daily['decision_observations'] += 1
            self.save(lambda available: self.trade(daily, tick, available))
        else:
            mark_risk(self.state, tick.price, self.costs)
            self.save()
        for event in daily['events'][before:]:
            LOG.info('%s 주문 %s %s %s', day, event['id'], event['side'], event['kind'])

    def trade(self, daily, tick, available):
        mark_risk(self.state, tick.price, self.costs)
        session = tick.at.astimezone(self.zone).date().isoformat() if self.wait_until_next_session else None
        apply_tick(self.state, daily, tick, self.costs, self.order_amount, available, reentry_session=session)
        mark_risk(self.state, tick.price, self.costs)

    def capture_close(self, day, opening, closing, at):
        daily = day_state(self.state, day)
        if daily['close'] is None:
            finish_order(self.state, daily, closing.astimezone(KST), '정규장 종료로 잔량 취소')
            start = datetime.fromisoformat(self.state['started'])
            last = datetime.fromisoformat(daily['last']) if daily['last'] else max(start, opening)
            if closing - last > timedelta(seconds=GAP_SECONDS):
                daily['gaps'].append([last.astimezone(KST).isoformat(), closing.astimezone(KST).isoformat()])
            daily['close'] = {key: self.state[key] for key in ('cash', 'quantity', 'cost', 'realized')}
            daily['close'].update(price=None, asof=None)
            self.save()
        mark = daily['close']
        if daily['open'] is False or mark['price'] is not None:
            return
        if day in self.last_close_attempt and at - self.last_close_attempt[day] < timedelta(minutes=1):
            return
        self.last_close_attempt[day] = at
        try:
            if self.verify_session(day, daily):
                price = self.market.close(day)
                if price is None:
                    raise DataError(f'날짜가 일치하는 {self.market_name} 일봉 종가 미수신')
                mark.update(price=str(price), asof=self.clock().isoformat())
                if day == at.date() and not self.state['hold']:
                    mark_risk(self.state, price, self.costs)
                LOG.info('%s 정규장 종가 확인 %s원', day, price)
        except DataError as exc:
            self.add_issue(daily, str(exc))
        self.save()

    def step(self, allow_orders=True, *, publish_shared=True, at=None):
        at = (at or self.clock()).astimezone(self.zone)
        for day, (opening, closing) in sorted(self.sessions.items()):
            if at >= closing + timedelta(minutes=2):
                self.capture_close(day, opening, closing, at)
        if at < self.finish_at:
            self.recheck_basis(at)
        status = '기준가 확인 필요' if self.state['hold'] else '대기'
        if at >= self.finish_at:
            status = '종료'
            seed = self.state.get('seed_order')
            if seed and seed['status'] == 'QUEUED':
                seed['status'] = 'CANCELED'
                self.save()
        elif at.date() in self.sessions:
            opening, closing = self.sessions[at.date()]
            if self.market_name == 'NASDAQ' and at < opening:
                self.precheck_nasdaq_reference(at, opening)
            if opening <= at < closing:
                self.monitor(at.date(), opening, closing, allow_orders)
                if self.state['hold']:
                    status = '기준가 확인 필요'
                else:
                    status = '시세 확인 대기' if self.last_issue else '정규장 관측'
            elif closing <= at < closing + timedelta(minutes=2):
                status = '장 마감 자료 대기'
        if not allow_orders and status != '종료':
            status = '중지'
        day = self.state['days'].get(str(at.date()), {})
        current = dict(status=status, asof=at.astimezone(KST).isoformat(), last_market_at=day.get('last'),
                       observed=day.get('observations', 0), last_issue=self.last_issue,
                       pending=self.state['pending'] is not None, hold=self.state['hold'])
        atomic_write(self.report_path / 'status.json', json.dumps(current, ensure_ascii=False, indent=2) + '\n')
        reference_day = next((session for session in sorted(self.sessions) if at < self.sessions[session][1]),
                             max(self.sessions))
        snapshot = dashboard(self.state, self.config, self.costs, current, reference_day,
                             self.sma_start, self.sma_applies(reference_day))
        if self.account is not None:
            shared = self.account.summary(self.config['id'])
            snapshot['sharedAccount'] = shared
            snapshot['portfolio'].update({key: shared[key] for key in ('initialCash', 'cash', 'netAsset')})
        atomic_write(self.report_path / 'dashboard.json', json.dumps(snapshot, ensure_ascii=False) + '\n')
        self.last_status = status
        publish(self.report_path, self.state, self.config, self.costs, at >= self.finish_at, atomic_write)
        if publish_shared and self.account is not None:
            self.account.publish_reports(self.config['id'], self.report_path.parent, atomic_write)
        return status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--storage', type=Path, default=Path('/state'))
    parser.add_argument('--reports', type=Path, default=Path('/reports'))
    parser.add_argument('--sma-start', type=date.fromisoformat)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    trial = Trial(args.config, args.storage, args.reports, sma_start=args.sma_start)
    LOG.info('%s 가상 원장 준비 (최초 기동 %s, 종료 %s)',
             trial.config['id'], trial.state['started'], trial.finish_at.isoformat())
    while True:
        try:
            prior = trial.last_status
            status = trial.step()
            if status != prior:
                LOG.info('실행 상태 %s', status)
        except OSError as exc:
            LOG.error('원장 또는 보고서 저장 실패 (errno=%s). 재시작하여 원장을 복구합니다.', exc.errno)
            raise SystemExit(1) from None
        if trial.last_status == '종료':
            sleep(60)
        else:
            sleep(POLL_SECONDS if trial.last_status in {'정규장 관측', '시세 확인 대기'} else 20)


if __name__ == '__main__':
    main()

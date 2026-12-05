"""Allowlisted, read-only KIS KRX data for the paper-trading worker."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import fcntl
import json
import os
from pathlib import Path
from urllib import error, parse, request
from zoneinfo import ZoneInfo

from strategy import Tick


KST = timezone(timedelta(hours=9), 'KST')
BASE_URL = 'https://openapi.koreainvestment.com:9443'
QUOTATIONS = '/uapi/domestic-stock/v1/quotations/'
OVERSEAS_QUOTATIONS = '/uapi/overseas-price/v1/quotations/'
NEW_YORK = ZoneInfo('America/New_York')
NASDAQ_2026_HOLIDAYS = frozenset(date.fromisoformat(f'2026-{day}') for day in (
    '01-01', '01-19', '02-16', '04-03', '05-25', '06-19', '07-03', '09-07', '11-26', '12-25'))
LIMIT = 1024 * 1024


class DataError(Exception):
    pass


class QuoteTokenExpired(DataError):
    pass


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def now():
    return datetime.now(KST)


def positive(value):
    number = Decimal(value)
    if not number.is_finite() or number <= 0:
        raise ValueError('invalid positive market value')
    return number


class KisMarket:
    def __init__(self, symbol, token_path):
        self.symbol = symbol
        self.token_path = Path(token_path)
        self.token = None
        self.key = os.environ['SAGOPALGO_KIS_APP_KEY']
        self.secret = os.environ['SAGOPALGO_KIS_APP_SECRET']
        self.base = os.environ['SAGOPALGO_KIS_BASE_URL'].rstrip('/')
        if self.base != BASE_URL or not self.key or not self.secret:
            raise ValueError('KIS 시세용 환경 설정이 필요합니다.')
        self.opener = request.build_opener(NoRedirect())

    def read(self, route, headers, data=None):
        req = request.Request(self.base + route, headers=headers, data=data)
        try:
            with self.opener.open(req, timeout=5) as response:
                body = response.read(LIMIT + 1)
            if len(body) > LIMIT:
                raise DataError('KIS 응답 크기 초과')
            value = json.loads(body)
            if not isinstance(value, dict):
                raise DataError('KIS 응답 형식 오류')
            return value
        except error.HTTPError as exc:
            with exc:
                if exc.code == 500 and data is None:
                    try:
                        payload = json.loads(exc.read(4096))
                    except (OSError, ValueError):
                        payload = None
                    if isinstance(payload, dict) and payload.get('msg_cd') == 'EGW00123':
                        raise QuoteTokenExpired('KIS 시세 토큰 만료') from None
            raise DataError(f'KIS HTTP {exc.code}') from None
        except (OSError, ValueError):
            raise DataError('KIS 통신 또는 응답 형식 오류') from None

    def cached_token(self):
        try:
            cached = json.loads(self.token_path.read_text(encoding='utf-8'))
            token, expiry = cached['token'], datetime.fromisoformat(cached['expires'])
            if isinstance(token, str) and token and expiry.utcoffset() is not None:
                return token, expiry
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def authenticate(self):
        current = now()
        if self.token and current < self.token[1]:
            return self.token[0]
        with self.token_path.with_suffix('.lock').open('a+', encoding='utf-8') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = now()
            self.token = self.cached_token()
            if self.token and current < self.token[1]:
                return self.token[0]
            lock.seek(0)
            if current.timestamp() < float(lock.read() or 0):
                raise DataError('KIS 시세 토큰 발급 재시도 대기')
            lock.seek(0)
            lock.truncate()
            lock.write(str(current.timestamp() + 65))
            lock.flush()
            return self.issue_token(current)

    def issue_token(self, current):
        value = self.read('/oauth2/tokenP', {'Content-Type': 'application/json'}, json.dumps(dict(
            grant_type='client_credentials', appkey=self.key, appsecret=self.secret)).encode())
        token = value.get('access_token')
        if not isinstance(token, str) or not token or any(c in token for c in '\r\n'):
            raise DataError('KIS 시세 토큰 발급 실패')
        expires = current + timedelta(seconds=int(value.get('expires_in', 82800)) - 120)
        self.token = (token, expires)
        temp = self.token_path.with_suffix('.tmp')
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as file:
            json.dump(dict(token=token, expires=expires.isoformat()), file)
        temp.replace(self.token_path)
        return token

    def invalidate_token(self, token):
        self.token = None
        with self.token_path.with_suffix('.lock').open('a', encoding='utf-8') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            cached = self.cached_token()
            if cached and cached[0] == token:
                self.token_path.unlink(missing_ok=True)

    def quotes(self, endpoint, tr_id, params, prefix=QUOTATIONS):
        token = self.authenticate()
        try:
            payload = self.read(prefix + endpoint + '?' + parse.urlencode(params), {
                'Authorization': 'Bearer ' + token, 'appkey': self.key, 'appsecret': self.secret,
                'tr_id': tr_id, 'custtype': 'P', 'Accept': 'application/json'})
        except DataError as exc:
            if isinstance(exc, QuoteTokenExpired) or str(exc) == 'KIS HTTP 401':
                self.invalidate_token(token)
            raise
        if payload.get('rt_cd') != '0':
            if payload.get('msg_cd') in {'EGW00123', 'EGW00121'}:
                self.invalidate_token(token)
            raise DataError('KIS 시세 요청 거부')
        return payload

    def domestic(self, endpoint, tr_id, **params):
        return self.quotes(endpoint, tr_id,
                           dict(FID_COND_MRKT_DIV_CODE='J', FID_INPUT_ISCD=self.symbol, **params))

    def calendar(self, day):
        key = day.strftime('%Y%m%d')
        payload = self.quotes('chk-holiday', 'CTCA0903R', dict(BASS_DT=key, CTX_AREA_NK='', CTX_AREA_FK=''))
        output = payload.get('output')
        if not isinstance(output, list):
            raise DataError('KIS 개장 응답 형식 오류')
        days = {}
        try:
            for row in output:
                day = datetime.strptime(row['bass_dt'], '%Y%m%d').date()
                flag = row['opnd_yn']
                if day in days or flag not in {'Y', 'N'}:
                    raise ValueError('invalid calendar row')
                days[day] = flag == 'Y'
        except (KeyError, TypeError, ValueError):
            raise DataError('KIS 개장 응답 형식 오류') from None
        return days

    def is_open(self, day):
        result = self.calendar(day).get(day)
        if result is None:
            raise DataError('KIS 개장 날짜 미확인')
        return result

    def daily_rows(self, start, end):
        payload = self.domestic('inquire-daily-itemchartprice', 'FHKST03010100',
            FID_INPUT_DATE_1=start.strftime('%Y%m%d'), FID_INPUT_DATE_2=end.strftime('%Y%m%d'),
            FID_PERIOD_DIV_CODE='D', FID_ORG_ADJ_PRC='1')
        rows = {}
        try:
            for row in payload['output2']:
                if not isinstance(row, dict):
                    raise ValueError('invalid historical row')
                if Decimal(row.get('acml_vol') or '0') <= 0:
                    continue
                day = datetime.strptime(row['stck_bsop_date'], '%Y%m%d').date()
                if start <= day <= end:
                    if day in rows:
                        raise ValueError('duplicate daily row')
                    rows[day] = row
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise DataError('KIS KRX 종가 응답 형식 오류') from None
        return rows

    def bars(self, start, end):
        try:
            return {day: positive(row['stck_clpr']) for day, row in self.daily_rows(start, end).items()}
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise DataError('KIS KRX 종가 응답 형식 오류') from None

    def corroborate_prior_close(self, prior_close, hold_day, base):
        """Return the KRX closing bar time when the three prices agree."""
        prior_day = prior_close.date()
        rows = self.daily_rows(prior_day, hold_day)
        try:
            previous, current = rows[prior_day], rows[hold_day]
            if positive(previous['stck_clpr']) != base:
                return None
            if (current['flng_cls_code'] != '00' or current['mod_yn'] != 'N'
                or Decimal(current['prtt_rate']) != 0 or str(current.get('revl_issu_reas') or '').strip()):
                return None
            if positive(current['stck_clpr']) - Decimal(current['prdy_vrss']) != base:
                return None
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise DataError('KIS KRX 기준가 재검증 일봉 미확인') from None

        # Query the scheduled close and delayed closing bars before the after-hours session.
        until = prior_close + timedelta(minutes=5)
        payload = self.domestic('inquire-time-dailychartprice', 'FHKST03010230',
                                FID_INPUT_HOUR_1=until.strftime('%H%M%S'),
                                FID_INPUT_DATE_1=prior_day.strftime('%Y%m%d'),
                                FID_PW_DATA_INCU_YN='N', FID_FAKE_TICK_INCU_YN='N')
        try:
            bars = []
            for row in payload['output2']:
                if row['stck_bsop_date'] != prior_day.strftime('%Y%m%d'):
                    continue
                stamp = datetime.strptime(row['stck_cntg_hour'], '%H%M%S').time()
                at = datetime.combine(prior_day, stamp, prior_close.tzinfo)
                if prior_close <= at <= until and Decimal(row['cntg_vol']) > 0:
                    bars.append((at, positive(row['stck_prpr'])))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise DataError('KIS KRX 기준가 재검증 마감 분봉 미확인') from None
        return bars[0][0] if len(bars) == 1 and bars[0][1] == base else None

    def previous_close(self, day):
        return self.recent_closes(day, 1)[0]

    def recent_closes(self, day, count):
        start = day - timedelta(days=14)
        calendar = self.calendar(start)
        candidate_days = [start + timedelta(days=offset) for offset in range(14)]
        if any(candidate not in calendar for candidate in candidate_days):
            raise DataError('KIS 이전 거래일 달력 범위 미확인')
        sessions = [candidate for candidate in candidate_days if calendar[candidate]][-count:]
        if len(sessions) != count:
            raise DataError('KIS 이전 거래일 수 부족')
        rows = self.bars(sessions[0], sessions[-1])
        if any(session not in rows for session in sessions):
            raise DataError('KIS 이전 정규장 종가 미확인')
        return [(session, rows[session]) for session in sessions]

    def close(self, day):
        return self.bars(day, day).get(day)

    def live(self, day, start, end):
        payload = self.domestic('inquire-price', 'FHKST01010100')
        quote = payload.get('output')
        try:
            base = positive(quote['stck_sdpr'])
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise DataError('KIS 당일 기준가 미확인') from None
        if quote.get('temp_stop_yn') != 'N':
            raise DataError('거래정지 또는 거래 가능 상태 미확인')
        queried = now()
        payload = self.domestic('inquire-time-itemconclusion', 'FHPST01060000',
                                FID_INPUT_HOUR_1=queried.strftime('%H%M%S'))
        received = now()
        candidates = []
        output = payload.get('output2')
        if not isinstance(output, list):
            raise DataError('KIS 당일 체결 응답 형식 오류')
        for row in output:
            if not isinstance(row, dict):
                continue
            try:
                market_time = time.fromisoformat(row['stck_cntg_hour'])
                at = datetime.combine(day, market_time, KST)
                if start <= at < end and timedelta(0) <= received - at <= timedelta(seconds=15):
                    candidates.append(Tick(at, positive(row.get('stck_prpr') or row['stck_pbpr']),
                                           positive(row['cnqn'])))
            except (KeyError, TypeError, ValueError, InvalidOperation):
                continue
        if not candidates or received >= end:
            raise DataError('15초 이내 KRX 정규장 체결 시세 없음')
        return base, max(candidates, key=lambda tick: tick.at)


class KisNasdaqMarket(KisMarket):
    def __init__(self, symbol, token_path, krw_per_usd):
        super().__init__(symbol, token_path)
        self.krw_per_usd = positive(krw_per_usd)
        self.identity = 'DNAS' + symbol

    def overseas(self, endpoint, tr_id, **params):
        query = dict(AUTH='', EXCD='NAS', SYMB=self.symbol, **params)
        return self.quotes(endpoint, tr_id, query, prefix=OVERSEAS_QUOTATIONS)

    def calendar(self, day):
        window = (day + timedelta(days=offset) for offset in range(14))
        return {session: session.weekday() < 5 and session not in NASDAQ_2026_HOLIDAYS
                for session in window if session.year == 2026}

    def bars(self, start, end, *, adjusted=False):
        payload = self.overseas('dailyprice', 'HHDFS76240000', GUBN='0',
                                BYMD=end.strftime('%Y%m%d'), MODP='1' if adjusted else '0')
        if (payload.get('output1') or {}).get('rsym') != self.identity:
            raise DataError('KIS NASDAQ 일봉 종목 미확인')
        rows = {}
        try:
            for row in payload['output2']:
                session = datetime.strptime(row['xymd'], '%Y%m%d').date()
                if not start <= session <= end or Decimal(row.get('tvol') or '0') <= 0:
                    continue
                if session in rows:
                    raise ValueError('duplicate daily row')
                rows[session] = positive(row['clos']) * self.krw_per_usd
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise DataError('KIS NASDAQ 종가 응답 형식 오류') from None
        return rows

    def adjusted_close(self, day):
        return self.bars(day, day, adjusted=True).get(day)

    def live(self, day, start, end):
        quote = self.overseas('price', 'HHDFS00000300')
        try:
            output = quote['output']
            if output['rsym'] != self.identity:
                raise ValueError('incorrect quote symbol')
            base = positive(output['base']) * self.krw_per_usd
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise DataError('KIS NASDAQ 전일 기준가 미확인') from None
        trades = self.overseas('inquire-ccnl', 'HHDFS76200300', TDAY='1', KEYB='')
        if (trades.get('output1') or {}).get('rsym') != self.identity or not isinstance(trades.get('output2'), list):
            raise DataError('KIS NASDAQ 체결 응답 종목 또는 형식 오류')
        received = now()
        candidates = []
        for row in trades['output2']:
            try:
                at = datetime.combine(received.date(), time.fromisoformat(row['khms']), KST)
                if at > received:
                    at -= timedelta(days=1)
                if start <= at < end and received - at <= timedelta(seconds=15):
                    candidates.append(Tick(at, positive(row['last']) * self.krw_per_usd, positive(row['evol'])))
            except (KeyError, TypeError, ValueError, InvalidOperation):
                continue
        if not candidates or received >= end:
            raise DataError('15초 이내 NASDAQ 정규장 체결 시세 없음')
        return base, max(candidates, key=lambda tick: tick.at)

"""Publish reports from the committed paper ledger, including data coverage."""

from datetime import datetime
from decimal import Decimal as D

from strategy import CUT, PREVIOUS_CLOSE_RULE, SMA_CUT, SMA_RULE


def money(value):
    return '미확정' if value is None else f'{D(value):,.2f}원'


def number(value):
    return '—' if value is None else f'{D(value).normalize():f}'


def marked_value(day, mark, hold, quantity, costs):
    if not quantity:
        return D(0)
    if mark['price'] is None or (hold and day >= hold['day']):
        return None
    return costs.proceeds(quantity * D(mark['price']))


def coverage(daily):
    observed = daily['observations']
    longest = max((int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
                   for start, end in daily['gaps']), default=0) if daily['open'] is True else 0
    hold = daily.get('basis_hold') or '기준가 변경 확인 필요로 전략 중지' in daily['issues']
    if daily['open'] is not True:
        status = '휴장' if daily['open'] is False else '개장 미확인'
    elif not observed:
        status = '미관측'
    else:
        status = '일부 관측' if longest else '관측'
    return status, longest, bool(hold), daily.get('decision_observations') if observed else 0


def gap_duration(seconds):
    return f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}'


def stats(day, daily, state, costs):
    mark = daily['close']
    held, cash, basis = (D(mark[key]) for key in ('quantity', 'cash', 'cost'))
    value = marked_value(day, mark, state['hold'], held, costs)
    fills = [event for event in daily['events'] if event['kind'] == '체결']
    return dict(equity=None if value is None else cash + value,
                unrealized=None if value is None else value - basis,
                realized=sum((D(event['realized']) for event in fills), D(0)),
                buy=sum(event['side'] == 'BUY' for event in fills),
                sell=sum(event['side'] == 'SELL' for event in fills))


def daily_report(config, day, daily, totals, change, state):
    mark = daily['close']
    status = {True: '정규장', False: '휴장', None: '개장 확인 대기'}[daily['open']]
    info = [f"# {config['name']} 모의매매 {day}", '',
        f"- 실행 `{config['id']}` · KST · {status}",
        f"- 최초 기동 `{state['started']}` · 직전 정규장 종가 {money(daily['prior'])}",
        f"- 장중 수신 {daily['observations']:,}건 · 최초 `{daily['first'] or '없음'}` · 마지막 `{daily['last'] or '없음'}`",
        f"- 정규장 종가 {money(mark['price'])} · 수신 `{mark['asof'] or '대기'}`",
        f"- 체결 매수 {totals['buy']}건 · 매도 {totals['sell']}건",
        f"- 마감 현금 {money(mark['cash'])} · 보유 {number(mark['quantity'])}주 · 남은 매입원가 {money(mark['cost'])}",
        f"- **일일 순손익 {money(change)}** · 당일 실현손익 {money(totals['realized'])} · 마감 미실현손익 {money(totals['unrealized'])}",
        f"- 마감 순자산 {money(totals['equity'])} · 누적 실현손익 {money(mark['realized'])}",
        '', '일일 순손익은 이전 마감 순자산 대비 증감입니다. 첫날은 가상 시작 현금과 비교합니다. '
        '마감 순자산은 가상 현금과 보유분 예상 순매도대금의 합입니다.', '']
    if config.get('market') == 'NASDAQ':
        info[2] = f"- 실행 `{config['id']}` · NASDAQ 현지 거래일 · 체결 시각 KST · {status}"
        info.insert(3, f"- 원화 환산 모의 원장 · 고정 환율 1 USD = {money(config['krw_per_usd'])}")
    if state.get('shared_from') and day >= state['shared_from']:
        for index, line in enumerate(info):
            if line.startswith('- 마감 현금 '):
                flow = D(mark['cash']) - D(config['cash'])
                info[index] = f"- 종목 누적 거래 현금흐름 {money(flow)} · 보유 {number(mark['quantity'])}주 · 남은 매입원가 {money(mark['cost'])}"
            elif line.startswith('- 마감 순자산 '):
                contribution = None if totals['equity'] is None else totals['equity'] - D(config['cash'])
                info[index] = f"- 종목 누적 순손익 기여 {money(contribution)} · 누적 실현손익 {money(mark['realized'])}"
            elif line.startswith('일일 순손익'):
                info[index] = '일일 순손익은 해당 종목의 현금흐름과 보유분 평가를 합한 순손익 기여의 변화입니다. 공유 계좌 현금은 앱 또는 공유 계좌 요약에서 확인합니다.'
    if daily.get('entry_average') is not None:
        average = D(daily['entry_average'])
        threshold = min(average * SMA_CUT, D(daily['prior']))
        evidence = ', '.join(f'{date} {money(price)}' for date, price in daily['entry_closes'])
        info[4:4] = [f'- 최초 매수 기준 {money(threshold)} · 5거래일 종가 평균 {money(average)}',
                     f'- 평균 입력 {evidence}']
    status, longest, held_basis, decisions = coverage(daily)
    info += [
        '## 장중 전략 검증', '',
        f'- 시세 범위 {status} · 최장 기록 공백 {gap_duration(longest)} · '
        f'주문 판단에 사용한 관측 {"미기록" if decisions is None else f"{decisions:,}건"}',
        f'- 기준가 보류 {"발생" if held_basis else "기록 없음"}', '', '## 주문과 체결', '']
    if config.get('wait_until_next_session'):
        info.insert(-2, f"- 다음 정규장 대기로 재진입을 보류한 시세 {daily.get('reentry_wait_observations', 0):,}건")
    if not daily['events']:
        info += ['기록된 주문과 체결이 없습니다.', '']
    for event in daily['events']:
        side = '매수' if event['side'] == 'BUY' else '매도'
        info += [f"### 주문 {event['id']} {side} {event['kind']}", '', f"- KIS 체결 관측 또는 상태 변경 시각 `{event['at']}`"]
        if event['kind'] in {'신호', '체결', '주문 등록'}:
            boundary = f" · 조건 경계 {money(event['threshold'])}" if event['threshold'] is not None else ''
            info += [f"- 근거 {event['rule']} · 기준 {money(event['basis'])}{boundary} · 관측값 {money(event['observed'])}"]
        if event['kind'] == '체결':
            info += [f"- 결과 {money(event['price'])} × {number(event['quantity'])}주 · 총거래대금 {money(event['gross'])} · 수수료 {money(event['fee'])} · 매도 비용 {money(event['tax'])}",
                f"- 원장 반영 {money(event['change'])} · 실현손익 {money(event['realized'])} · 잔고 {money(event['cash'])} 및 {number(event['held'])}주"]
        if event['remaining'] is not None:
            info += [f"- 미체결 잔량 {number(event['remaining'])}주"]
        info += ['']
    info += ['## 시세 공백과 보류', '']
    if daily['open'] is not False:
        info += [f'- 30초 초과 관측 공백 {len(daily["gaps"])}건']
        info += [f'- `{start}` ~ `{end}`' for start, end in daily['gaps']]
    info += [f'- {issue} ({count}회)' for issue, count in daily['issues'].items()]
    if state['hold'] and day >= state['hold']['day']:
        hold = state['hold']
        market = config.get('market', 'KRX')
        info += [f"- 기준가 대조 중지 · {hold['day']} 직전 종가 {money(hold['prior'])}, {market} 기준가 {money(hold['base'])}"]
    if daily.get('basis_hold'):
        hold = daily['basis_hold']
        info.append(f"- 기준가 보류 발생 `{hold['at']}` · 당시 전일 종가 {money(hold['prior'])}, 장중 기준가 {money(hold['base'])}")
    if daily.get('basis_resolved_at'):
        info.append(f"- 기준가 보류 해제 `{daily['basis_resolved_at']}`")
    if basis := daily.get('nasdaq_basis'):
        info.append(f"- NASDAQ 전일 원주가 종가 {money(basis['raw_close'])} · 장중 기준가 {money(basis['quote_base'])}")
        if basis.get('adjusted_close') is not None:
            info.append(f"- KIS 수정주가 {money(basis['adjusted_close'])} · 원주가와 구분하여 기록")
    for check in state.get('nasdaq_close_checks', ()):
        if check['day'] == day:
            info.append(f"- NASDAQ 일봉 재조회 및 다음 장 기준가 대조로 종가 {money(check['old_price'])} → "
                        f"{money(check['raw_close'])} 정정 `{check['checked_at']}`")
    for recovery in state.get('basis_recoveries', ()):
        if day in {recovery['close_day'], recovery['hold_day']}:
            if recovery.get('method') == 'nasdaq-tolerance':
                info.append(
                    f"- NASDAQ 기준가 재검증 · {recovery['close_day']} KIS 일봉 종가 {money(recovery['prior'])}, "
                    f"장중 기준가 {money(recovery['base'])} · 허용 오차 확인 후 보류 해제 "
                    f"`{recovery['resolved_at']}`"
                )
                continue
            info += [
                f"- 기준가 재검증 · {recovery['close_day']} 종가 {money(recovery['old_price'])} → "
                f"{money(recovery['new_price'])} · 보류 해제 `{recovery['resolved_at']}`",
                f"- 근거 KIS KRX 원주가 일봉, 기준가 대조 및 마감 분봉 `{recovery['close_bar_at']}` · "
                f"기존 종가 수신 `{recovery['old_close_asof'] or '없음'}`",
            ]
    return '\n'.join(info).rstrip() + '\n'


def publish(folder, state, config, costs, finished, write):
    def update(path, body):
        if not path.exists() or path.read_text(encoding='utf-8') != body:
            write(path, body)

    start = D(config['cash'])
    previous = start
    summaries = []
    for day, daily in sorted(state['days'].items()):
        if daily['close'] is None:
            continue
        totals = stats(day, daily, state, costs)
        value = totals['equity']
        change = None if previous is None or value is None else value - previous
        update(folder / 'daily' / f'{day}.md', daily_report(config, day, daily, totals, change, state))
        previous = value
        summaries.append((day, daily, totals, change))
    if not finished:
        return

    last_day, last, totals, _ = summaries[-1]
    profit = None if previous is None else previous - start
    returns = '미확정' if profit is None else f'{profit / start:.2%}'
    coverage_count = sum(daily['observations'] > 0 for _, daily, _, _ in summaries)
    open_days = [daily for _, daily, _, _ in summaries if daily['open'] is True]
    coverage_rows = [coverage(daily) for daily in open_days]
    longest = max((row[1] for row in coverage_rows), default=0)
    held_days = sum(row[2] for row in coverage_rows)
    buy_count = sum(values['buy'] for _, _, values, _ in summaries)
    sell_count = sum(values['sell'] for _, _, values, _ in summaries)
    total_cost = sum((D(event['fee']) + D(event['tax']) for _, daily, _, _ in summaries
                      for event in daily['events'] if event['kind'] == '체결'), D(0))
    missing_mark = any(daily['open'] is not False and daily['close']['price'] is None
                       for _, daily, _, _ in summaries)
    status = '종가 자료 대기' if missing_mark else '마감 집계'
    if state['hold']:
        status += ' · 기준가 확인 필요'
    trading_dates = 'NASDAQ 현지 거래일' if config.get('market') == 'NASDAQ' else 'KST'
    lines = [f"# {config['name']} 모의매매 최종 보고서", '',
        f"- 실행 `{config['id']}` · {summaries[0][0]} ~ {last_day} {trading_dates} · {status}",
        f"- 가상 시작 현금 {money(start)}",
        f"- **최종 순손익 {money(profit)} · 수익률 {returns}** · 마감 순자산 {money(previous)}",
        f"- 누적 실현손익 {money(last['close']['realized'])} · 마감 미실현손익 {money(totals['unrealized'])}",
        f"- 누적 매수 체결 {buy_count}건 · 매도 체결 {sell_count}건 · 체결 비용 {money(total_cost)}",
        f"- 마감 현금 {money(last['close']['cash'])} · 잔여 {number(last['close']['quantity'])}주",
        f"- 최대 보유 매입원가 {money(state['max_invested'])} · 관측 기준 최대 낙폭 {D(state['drawdown']):.2%}",
        f"- 비용 가정 편도 수수료 {config['fee_bps']}bps · 매도 추가 비용 {config['sell_tax_bps']}bps", '',
        '최대 낙폭은 확인된 장중 시세와 마감 평가에서 구한 값입니다. 관측 공백과 체결 모형은 일별 보고서와 전략 문서에서 확인할 수 있습니다.', '',
        '## 장중 전략 검증', '',
        f'- 시세 관측일 {coverage_count}/{len(open_days)}개장일 · 최장 기록 공백 {gap_duration(longest)} · 기준가 보류 {held_days}일',
        '- 시세 1건 이상을 관측일로 집계합니다. 주문 판단 건수와 공백은 아래 거래일 링크에서 확인할 수 있습니다.', '',
        '## 일별 결과', '', '| 거래일 | 장중 상태 | 시세 관측 | 매수 체결 | 매도 체결 | 일일 순손익 | 마감 순자산 |',
        '| --- | --- | ---: | ---: | ---: | ---: | ---: |']
    if config.get('market') == 'NASDAQ':
        lines.insert(3, f"- 원화 환산 모의 원장 · 고정 환율 1 USD = {money(config['krw_per_usd'])}")
    if state.get('shared_from'):
        lines = [line.replace('가상 시작 현금', '종목 비교 기준 자본').replace('마감 순자산', '종목 비교 기준 마감 자산')
                 .replace('마감 현금', '종목 비교 기준 마감 현금') for line in lines]
    for day, daily, values, change in summaries:
        status, _, held_basis, _ = coverage(daily)
        if held_basis:
            status += ' · 기준가 보류'
        lines += [f"| [{day}](daily/{day}.md) | {status} | {daily['observations']:,} | {values['buy']} | {values['sell']} | {money(change)} | {money(values['equity'])} |"]
    update(folder / 'final.md', '\n'.join(lines) + '\n')


def dashboard(state, config, costs, current, reference_day, sma_start, sma_applies):
    days = sorted(state['days'].items())
    fills = []
    closes = []
    previous = D(config['cash'])
    mark_price, mark_source = None, None
    for day, daily in days:
        for event in daily['events']:
            if event['kind'] == '체결':
                fields = ('id', 'at', 'side', 'rule', 'threshold', 'price', 'quantity', 'gross',
                          'fee', 'tax', 'realized', 'cash', 'held')
                fills.append({key: event[key] for key in fields})
        if daily.get('last_price') is not None:
            mark_price, mark_source = D(daily['last_price']), '장중 관측가'
        if daily['close'] is not None:
            if daily['close']['price'] is not None:
                mark_price, mark_source = D(daily['close']['price']), '정규장 종가'
            totals = stats(day, daily, state, costs)
            value = totals['equity']
            change = value - previous if value is not None and previous is not None else None
            closes.append(dict(date=day, closePrice=daily['close']['price'],
                               profit=None if change is None else str(change),
                               buyCount=totals['buy'], sellCount=totals['sell']))
            previous = value
    held, cash, basis = (D(state[key]) for key in ('quantity', 'cash', 'cost'))
    liquidation = D(0) if not held else None
    if held and mark_price is not None and not state['hold']:
        liquidation = costs.proceeds(held * mark_price)
    daily = state['days'].get(str(reference_day), {})
    average, prior = daily.get('entry_average'), daily.get('prior')
    threshold = None
    if sma_applies and average is not None and prior is not None:
        threshold = min(D(average) * SMA_CUT, D(prior))
    elif not sma_applies and prior is not None:
        threshold = D(prior) * CUT
    return dict(schemaVersion=1, runId=config['id'], stockCode=config['symbol'], stockName=config['name'],
        market=config.get('market', 'KRX'), krwPerUsd=config.get('krw_per_usd'),
        status=current['status'], publishedAt=current['asof'], startedAt=state['started'],
        endDate=max(config['sessions']), lastMarketAt=current['last_market_at'],
        entry=dict(rule=SMA_RULE if sma_applies else PREVIOUS_CLOSE_RULE, appliesOn=str(reference_day),
                   effectiveFrom=None if sma_start is None else str(sma_start),
                   eligible=not held and state['last_sale'] is None, previousClose=prior,
                   averageClose=average, threshold=None if threshold is None else str(threshold)),
        portfolio=dict(initialCash=config['cash'], cash=str(cash), quantity=str(held),
                       realizedProfit=state['realized'], markPrice=None if mark_price is None else str(mark_price),
                       markSource=mark_source, unrealizedProfit=None if liquidation is None else str(liquidation - basis),
                       netAsset=None if liquidation is None else str(cash + liquidation)),
        fillCount=len(fills), fills=list(reversed(fills[-100:])), closedDays=list(reversed(closes[-30:])))

"""Deterministic, cash-only strategy evaluated against sampled KRX trades."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN


D = Decimal
ZERO = D(0)
UNIT = D('0.0001')
CUT = D('0.95')
TARGET = D('1.05')
SMA_CUT = D('0.98')
SMA_RULE = '직전 5거래일 종가 평균의 98%와 전일 종가 중 낮은 가격 이하'
PREVIOUS_CLOSE_RULE = '직전 정규장 종가 × 0.95'
REENTRY_RULE = '직전 청산 평균 체결가 × 0.95'


@dataclass(frozen=True)
class Tick:
    at: datetime
    price: Decimal
    volume: Decimal


@dataclass(frozen=True)
class Costs:
    fee_bps: Decimal
    sell_tax_bps: Decimal

    def fee(self, gross):
        return (gross * self.fee_bps / 10000).to_integral_value(rounding=ROUND_CEILING)

    def tax(self, gross):
        return (gross * self.sell_tax_bps / 10000).to_integral_value(rounding=ROUND_CEILING)

    def proceeds(self, gross):
        return gross - self.fee(gross) - self.tax(gross)

    def affordable(self, budget, price, unit=UNIT):
        # Find the largest lot whose rounded fee fits the cash budget.
        low, high = 0, int(budget / (price * unit))
        while low < high:
            middle = (low + high + 1) // 2
            gross = middle * unit * price
            if gross + self.fee(gross) <= budget:
                low = middle
            else:
                high = middle - 1
        return low * unit


def initial_state(cash, started):
    return dict(started=started.isoformat(), cash=str(cash), quantity='0', cost='0',
                realized='0', last_buy=None, last_sale=None, liquidation=None, pending=None,
                next_id=1, peak=str(cash), drawdown='0', max_invested='0', days={}, hold=None)


def day_state(state, day):
    return state['days'].setdefault(str(day), dict(open=None, prior=None, first=None, last=None,
        observations=0, gaps=[], issues={}, events=[], close=None))


def equity(state, price, costs):
    return D(state['cash']) + costs.proceeds(D(state['quantity']) * price)


def mark_risk(state, price, costs):
    value = equity(state, price, costs)
    peak = max(D(state['peak']), value)
    state['peak'] = str(peak)
    state['drawdown'] = str(max(D(state['drawdown']), (peak - value) / peak))


def condition(state, prior, tick, costs, entry_average=None):
    held = D(state['quantity'])
    if held:
        selling = state['liquidation']
        base = D(selling['cost'] if selling else state['cost'])
        estimate = costs.proceeds(held * tick.price) + (D(selling['net']) if selling else ZERO)
        if estimate >= base * TARGET:
            return dict(side='SELL', rule='청산 순수령액 ≥ 총매입원가 × 1.05',
                        basis=str(base), threshold=str(base * TARGET), observed=str(estimate))
        if selling:
            return None
        rule, base = '직전 매수 평균 체결가 × 0.95', D(state['last_buy'])
    elif state['last_sale'] is not None:
        rule, base = REENTRY_RULE, D(state['last_sale'])
    elif entry_average is not None:
        threshold = min(entry_average * SMA_CUT, prior)
        if tick.price <= threshold:
            return dict(side='BUY', rule=SMA_RULE, basis=str(entry_average),
                        threshold=str(threshold), observed=str(tick.price))
        return None
    else:
        rule, base = PREVIOUS_CLOSE_RULE, prior
    if tick.price <= base * CUT:
        return dict(side='BUY', rule=rule, basis=str(base), threshold=str(base * CUT),
                    observed=str(tick.price))
    return None


def finish_order(state, day, at, reason):
    order = state['pending']
    if order is None:
        return
    if order['side'] == 'BUY' and D(order['filled']) > 0:
        state['last_buy'] = str(D(order['gross']) / D(order['filled']))
    if order['side'] == 'SELL' and order.get('sizing'):
        # A size-limited sale can end while the position remains open.
        state['liquidation'] = None
    if order.get('seed'):
        seed = state['seed_order']
        if D(order['filled']) > 0:
            seed['status'] = 'FILLED' if reason == '주문 완료' else 'PARTIAL'
        else:
            seed['status'] = 'QUEUED' if reason == '정규장 종료로 잔량 취소' else 'CANCELED'
        seed.update(filled=order['filled'], spent=order['spent'])
    day['events'].append(dict(kind=reason, id=order['id'], at=at.isoformat(), side=order['side'],
                              remaining=order['remaining']))
    state['pending'] = None


def order_limits(state, evidence, tick, costs, amount, buying_power, sizing):
    available = D(state['cash']) if buying_power is None else buying_power
    if evidence['side'] == 'SELL':
        held = D(state['quantity'])
        if sizing is None:
            return min(amount, available), None
        value = D(sizing['value'])
        if sizing['mode'] == 'SHARES':
            qty = min(value, held.to_integral_value(rounding=ROUND_DOWN))
        else:
            qty = min(held, (value / tick.price).quantize(UNIT, rounding=ROUND_DOWN))
        return (ZERO, qty) if qty else None

    if sizing and sizing['mode'] == 'SHARES':
        qty = D(sizing['value'])
        gross = qty * tick.price
        if gross + costs.fee(gross) > available:
            return None
        limit = D(evidence['threshold'])
        # Allow for one rounded fee per share across partial fills.
        return min(available, qty * (limit + costs.fee(limit))), qty
    budget = min(amount if sizing is None else D(sizing['value']), available)
    return (budget, None) if costs.affordable(budget, tick.price) else None


def apply_tick(state, day, tick, costs, amount, buying_power=None, *, reentry_session=None):
    order = state['pending']
    seed = state.get('seed_order')
    if order is None and seed and seed['status'] == 'QUEUED':
        if tick.at < datetime.fromisoformat(seed['requested_at']):
            return
        price = str(tick.price)
        order = dict(side='BUY', rule='요청에 따른 최초 모의매수', basis=price, threshold=None,
                     observed=price, id=seed['id'], at=seed['requested_at'], price=price,
                     budget=seed['budget'], remaining=None, filled='0', gross='0', spent='0', seed=True)
        seed['status'] = 'ACTIVE'
        state['pending'] = order
        day['events'].append(dict(order, kind='주문 등록', at=tick.at.isoformat()))

    if order is not None and order.get('seed'):
        evidence = {key: order[key] for key in ('side', 'rule', 'basis', 'threshold')}
        evidence['observed'] = str(tick.price)
    elif order is not None and order['side'] == 'BUY':
        evidence = None
        if tick.price <= D(order['threshold']):
            evidence = {key: order[key] for key in ('side', 'rule', 'basis', 'threshold')}
            evidence['observed'] = str(tick.price)
    else:
        average = day.get('entry_average')
        evidence = condition(state, D(day['prior']), tick, costs, D(average) if average is not None else None)
    if order is None:
        if evidence is None:
            return
        if (reentry_session is not None and evidence['side'] == 'BUY' and not D(state['quantity'])
                and state.get('last_sale_session') == reentry_session):
            day['reentry_wait_observations'] = day.get('reentry_wait_observations', 0) + 1
            return
        sizing = state.get('orderSizing', {}).get(evidence['side'].lower())
        limits = order_limits(state, evidence, tick, costs, amount, buying_power, sizing)
        if limits is None:
            if evidence['side'] == 'BUY':
                reason = ('가상 현금으로 주문 수량 매수 불가' if sizing and sizing['mode'] == 'SHARES'
                          else '가상 현금으로 최소 수량 매수 불가')
            else:
                reason = '설정 금액 또는 보유 수량으로 최소 수량 매도 불가'
            day['issues'][reason] = 1
            return
        budget, remaining = limits
        order = dict(**evidence, id=state['next_id'], at=tick.at.isoformat(),
                     price=str(tick.price), budget=str(budget),
                     remaining=None if remaining is None else str(remaining),
                     filled='0', gross='0', spent='0')
        if sizing is not None:
            order['sizing'] = sizing
        state['next_id'] += 1
        state['pending'] = order
        day['events'].append(dict(kind='신호', **order))
        return

    if not order.get('seed') and tick.at <= datetime.fromisoformat(order['at']):
        return
    if evidence is None or evidence['side'] != order['side']:
        finish_order(state, day, tick.at, '조건 이탈로 잔량 취소')
        return

    buying = order['side'] == 'BUY'
    sizing = order.get('sizing')
    whole = sizing is not None and sizing['mode'] == 'SHARES'
    unit = D(1) if whole else UNIT
    if buying:
        available = D(order['budget']) - D(order['spent'])
        affordable = costs.affordable(available, tick.price, unit)
        remaining = affordable if order['remaining'] is None else D(order['remaining'])
        if not whole:
            remaining = min(remaining, affordable)
        executable = min(remaining, affordable)
    else:
        remaining = D(state['quantity'])
        if whole:
            remaining = min(D(order['remaining']), remaining.to_integral_value(rounding=ROUND_DOWN))
        elif sizing is not None:
            amount_left = D(sizing['value']) - D(order['gross'])
            remaining = min(remaining, (amount_left / tick.price).quantize(UNIT, rounding=ROUND_DOWN))
        executable = remaining
    volume = tick.volume.quantize(unit, rounding=ROUND_DOWN)
    if not executable or (not volume and not whole):
        finish_order(state, day, tick.at, '수량 또는 가상 현금 부족으로 잔량 취소')
        return
    if not volume:
        return

    qty = min(executable, volume)
    gross = qty * tick.price
    fee = costs.fee(gross)
    tax = ZERO if buying else costs.tax(gross)
    if not buying and sizing is not None and gross <= fee + tax:
        return
    cash, held, cost = (D(state[key]) for key in ('cash', 'quantity', 'cost'))
    realized = ZERO
    if buying:
        change = -(gross + fee)
        held += qty
        cost -= change
        order['spent'] = str(D(order['spent']) - change)
        state['max_invested'] = str(max(D(state['max_invested']), cost))
    else:
        change = gross - fee - tax
        liquidation = state['liquidation'] or dict(cost=str(cost), qty='0', gross='0', net='0')
        for key, value in [('qty', qty), ('gross', gross), ('net', change)]:
            liquidation[key] = str(D(liquidation[key]) + value)
        allocated = cost if qty == held else cost * qty / held
        realized = change - allocated
        cost -= allocated
        held -= qty
        state['realized'] = str(D(state['realized']) + realized)
        state['liquidation'] = liquidation if held else None
        if not held:
            state['last_sale'] = str(D(liquidation['gross']) / D(liquidation['qty']))
            if reentry_session is not None:
                state['last_sale_session'] = reentry_session

    state.update(cash=str(cash + change), quantity=str(held), cost=str(cost))
    order['remaining'] = str(remaining - qty)
    order['filled'] = str(D(order['filled']) + qty)
    order['gross'] = str(D(order['gross']) + gross)
    day['events'].append(dict(kind='체결', **evidence, id=order['id'], at=tick.at.isoformat(),
        price=str(tick.price), quantity=str(qty), gross=str(gross), fee=str(fee), tax=str(tax),
        change=str(change), realized=str(realized), cash=state['cash'], held=state['quantity'],
        remaining=order['remaining']))
    if qty == remaining:
        finish_order(state, day, tick.at, '주문 완료')

"""Join the two KRX point-in-time flow samples and fit the first local overlay."""

import argparse
from collections import Counter
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from math import exp, fsum, log, log1p
from pathlib import Path
import sys

from ..daily_features import LOOKBACK_SESSIONS
from ..daily_inference import DailyInferenceRequest, DailyModelUnavailable, infer_daily
from .dataset import digest, read_json
from .history import KST, atomic_json, parse_page
from .krx_investor_flow_capture import ARTIFACTS, TICKERS, available
from .models import ResearchError


FIRST_DAYS = 5
L2 = 0.01  # Penalty on the unscaled ratio, with mean logistic loss.
PRICE_FIELDS = ("open", "high", "low", "close", "volume")
REFERENCE_FIELDS = ("stck_oprc", "stck_hgpr", "stck_lwpr", "stck_clpr", "acml_vol")
CSAT_SESSION_2026 = date(2026, 11, 19)


def read_prices(folder, ticker):
    receipt = read_json((folder / f"{ticker}-receipt.json").read_bytes())
    period = (folder / f"{ticker}-period.json").read_bytes()
    reference = (folder / f"{ticker}-reference.json").read_bytes()
    if digest(period) != receipt["periodSha256"] or digest(reference) != receipt["referenceSha256"]:
        raise ResearchError("FLOW_TRAIN_PRICE_HASH_MISMATCH")
    params = receipt["parameters"]
    required = {"FID_INPUT_ISCD": ticker, "FID_COND_MRKT_DIV_CODE": "J", "FID_PERIOD_DIV_CODE": "D",
                "FID_ORG_ADJ_PRC": "1"}
    if any(params.get(key) != value for key, value in required.items()):
        raise ResearchError("FLOW_TRAIN_PRICE_SCOPE_MISMATCH")
    rows, _ = parse_page(period, params, receipt["retrievedAt"])
    confirmed = read_json(reference)
    if confirmed.get("rt_cd") != "0" or not isinstance(confirmed.get("output"), list):
        raise ResearchError("FLOW_TRAIN_REFERENCE_REJECTED")
    counts = Counter(bar["stck_bsop_date"] for bar in confirmed["output"] if bar.get("stck_bsop_date"))
    checks = {bar["stck_bsop_date"]: tuple(str(bar[key]) for key in REFERENCE_FIELDS)
              for bar in confirmed["output"] if counts[bar.get("stck_bsop_date")] == 1}
    checked_at = min(datetime.fromisoformat(receipt[key]) for key in ("retrievedAt", "referenceRetrievedAt"))
    evidence = {key: receipt[key] for key in ("periodSha256", "referenceSha256", "retrievedAt", "referenceRetrievedAt")}
    return rows, checks, checked_at, evidence


def clean_bar(row):
    if not row or row["status"] != "OBSERVED_PRICE" or int(row["volume"]) <= 0:
        return False
    flags = row["providerFlags"]
    try:
        return (flags["mod_yn"] == "N" and Decimal(str(flags["prtt_rate"])) == 0
                and flags["revl_issu_reas"] == "")
    except InvalidOperation:
        return False


def verified_bar(prices, day):
    rows, reference, _, _ = prices
    row = rows.get(day.isoformat())
    if clean_bar(row) and reference.get(day.strftime("%Y%m%d")) == tuple(row[key] for key in PRICE_FIELDS):
        return row
    return None


def price_inference(ticker, window, bars):
    inputs = [{"businessDate": day.isoformat(), "opened": row["open"], "high": row["high"],
               "low": row["low"], "closed": row["close"], "volume": row["volume"]}
              for day, row in zip(window, bars, strict=True)]
    request = DailyInferenceRequest(stockCode=ticker, market="KOSPI", provider="KIS", priceBasis="RAW",
                                    signalDate=window[-1], bars=inputs)
    return infer_daily(request)


def link_prices(prices, ticker, window, target, flow):
    rows, _, checked_at, _ = prices
    if target is None:
        return None
    close = time(16, 30) if target == CSAT_SESSION_2026 else time(15, 30)
    if checked_at < datetime.combine(target, close, KST):
        return None
    bars = [rows.get(day.isoformat()) for day in window]
    answer = verified_bar(prices, target)
    if not answer or not verified_bar(prices, window[-1]) or not all(clean_bar(row) for row in bars):
        return None
    baseline = price_inference(ticker, window, bars)
    fields = flow[3]
    return {"priceProbability": baseline.probability, "priceModelSha256": baseline.model_sha256,
            "threshold": baseline.threshold, "foreignNetBuyRatio": fields["frgn_ntby_qty"] / fields["acml_vol"],
            "targetUp": int(answer["close"]) > int(answer["open"]), "flowBodySha256": flow[2]["bodySha256"]}


def first_weight(rows):
    points = [(row["foreignNetBuyRatio"], log(row["priceProbability"]) - log1p(-row["priceProbability"]),
               row["targetUp"]) for row in rows]
    bound = fsum(abs(ratio) for ratio, _, _ in points) / (len(points) * L2)
    lower, upper = -bound, bound
    for _ in range(60):
        middle = (lower + upper) / 2
        gradients = []
        for ratio, baseline, target in points:
            score = baseline + middle * ratio
            probability = 1 / (1 + exp(-score)) if score >= 0 else exp(score) / (1 + exp(score))
            gradients.append(ratio * (probability - target))
        if fsum(gradients) / len(points) + L2 * middle < 0:
            lower = middle
        else:
            upper = middle
    return (lower + upper) / 2


def run(prices_folder, flow_root):
    calendar_raw = (prices_folder / "sessions.json").read_bytes()
    dates = [date.fromisoformat(value) for value in read_json(calendar_raw)["dates"]]
    if dates != sorted(set(dates)) or len(dates) <= LOOKBACK_SESSIONS:
        raise ResearchError("FLOW_TRAIN_CALENDAR_INVALID")
    prices = {ticker: read_prices(prices_folder, ticker) for ticker in TICKERS}
    candidates, eligible = [], []
    for i, signal in enumerate(dates):
        folder = flow_root / signal.isoformat()
        flows = {ticker: available(folder, "close", signal, ticker) for ticker in TICKERS}
        if not all(flows.values()):
            continue
        target = dates[i + 1] if i + 1 < len(dates) else None
        window = dates[max(0, i - LOOKBACK_SESSIONS):i + 1]
        stocks = {ticker: link_prices(prices[ticker], ticker, window, target, flows[ticker])
                  if len(window) == LOOKBACK_SESSIONS + 1 else None for ticker in TICKERS}
        included = all(stocks.values())
        entry = {"signalDate": signal.isoformat(), "targetDate": target.isoformat() if target else None,
                 "status": "ELIGIBLE" if included else "PRICE_OR_TARGET_UNVERIFIED", "stocks": stocks}
        candidates.append(entry)
        if included:
            eligible.append(entry)
    result = {"status": "WAITING_FOR_COMMON_SAMPLES", "requiredDays": FIRST_DAYS, "eligibleDays": len(eligible),
              "calendarSha256": digest(calendar_raw), "priceEvidence": {ticker: prices[ticker][3] for ticker in TICKERS},
              "candidates": candidates}
    if len(eligible) >= FIRST_DAYS:
        training = eligible[:FIRST_DAYS]
        result.update(status="TRAINED", trainedSignalDates=[entry["signalDate"] for entry in training],
                      lastTrainingTargetDate=training[-1]["targetDate"], l2MeanLoss=L2,
                      weights={ticker: first_weight([entry["stocks"][ticker] for entry in training])
                               for ticker in TICKERS})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prices", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = run(args.prices, ARTIFACTS / "kis-investor-flow-live")
        atomic_json(args.output, result)
    except ResearchError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (DailyModelUnavailable, OSError, ValueError, TypeError, KeyError, ArithmeticError):
        print("FLOW_TRAIN_INPUT_FAILED", file=sys.stderr)
        return 1
    print(f"{result['status']} {result['eligibleDays']}/{result['requiredDays']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

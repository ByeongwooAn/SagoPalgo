"""Record prospective KRX signals and evaluate the first five common dates."""

import argparse
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
import json
from math import exp, isfinite, log, log1p
from pathlib import Path
import sys
from tempfile import mkdtemp
from time import sleep
from urllib import parse, request

from ..daily_features import LOOKBACK_SESSIONS
from ..daily_inference import DailyModelUnavailable
from .calendar_fetch import audit_cached_calendar
from .daily_learning import COSTS, Sample, entries_for, performance, prediction_metrics
from .dataset import digest, read_json
from .history import BASE, KST, atomic_json, job_lock
from .krx_flow_first_training import FIRST_DAYS, clean_bar, price_inference, read_prices, verified_bar
from .krx_investor_flow_capture import ARTIFACTS, TICKERS, audit, available, connection, now, window
from .models import ResearchError


REFERENCE_PATH = "/uapi/domestic-stock/v1/quotations/inquire-daily-price"
CUT_OFF = time(20, 15)


def load_training(training_path, expected_sha, seed_path):
    raw, seed = training_path.read_bytes(), seed_path.read_bytes()
    result = read_json(raw)
    if (digest(raw) != expected_sha or result["status"] != "TRAINED"
            or len(result["trainedSignalDates"]) != FIRST_DAYS or digest(seed) != result["calendarSha256"]):
        raise ResearchError("FORWARD_FROZEN_INPUT_MISMATCH")
    last_target = date.fromisoformat(result["lastTrainingTargetDate"])
    days = [date.fromisoformat(text) for text in read_json(seed)["dates"]]
    training_days = set(result["trainedSignalDates"])
    models = {}
    for ticker in TICKERS:
        rows = [r["stocks"][ticker] for r in result["candidates"] if r["signalDate"] in training_days]
        pins = {(r["priceModelSha256"], r["threshold"]) for r in rows}
        weight = result["weights"][ticker]
        if len(rows) != FIRST_DAYS or len(pins) != 1 or not isfinite(weight):
            raise ResearchError("FORWARD_FROZEN_MODEL_INCONSISTENT")
        sha, threshold = pins.pop()
        models[ticker] = (sha, threshold, weight)
    if days != sorted(set(days)) or len(days) <= LOOKBACK_SESSIONS or days[-1] != last_target:
        raise ResearchError("FORWARD_SEED_CALENDAR_INVALID")
    return last_target, days, models


def session_dates(seed, cache, today):
    """Verify a continuous calendar through the next open day."""
    end_of_seed = seed[-1]
    opened = {value: True for value in seed}
    day = seed[0]
    while day <= end_of_seed:
        opened.setdefault(day, False)
        day += timedelta(days=1)
    sources = {}
    for folder in sorted(cache.glob("20??-??-??")):
        if date.fromisoformat(folder.name) < end_of_seed - timedelta(days=23):
            continue
        if not (folder / "receipt.json").is_file():
            continue
        saved = read_json((folder / "receipt.json").read_bytes())
        if saved["status"] != "COMPLETE":
            continue
        pack, receipt = audit_cached_calendar(folder, saved)
        for row in pack.calendar:
            day = date.fromisoformat(row.businessDate)
            if day in opened and opened[day] != row.openDay:
                raise ResearchError("FORWARD_CALENDAR_CONFLICT")
            opened[day] = row.openDay
        sources[folder.name] = receipt["bodySha256"]
    day = end_of_seed + timedelta(days=1)
    while day <= today or opened.get(day) is False:
        if day not in opened:
            raise ResearchError("FORWARD_CALENDAR_GAP")
        day += timedelta(days=1)
    if opened.get(day) is not True:
        raise ResearchError("FORWARD_NEXT_SESSION_UNVERIFIED")
    return sorted(value for value in opened if opened[value] and value <= day), sources


def capture_prices(folder, first, last, factory):
    transport = factory()
    transport.authenticate()
    prices = {}
    for ticker in TICKERS:
        common = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker, "FID_PERIOD_DIV_CODE": "D"}
        params = {**common, "FID_ORG_ADJ_PRC": "1",
                  "FID_INPUT_DATE_1": first.strftime("%Y%m%d"), "FID_INPUT_DATE_2": last.strftime("%Y%m%d")}
        sleep(0.4)
        period = transport.fetch(params)
        period_at = now().isoformat()
        ref_params = {**common, "FID_ORG_ADJ_PRC": "0"}
        sleep(0.4)
        req = request.Request(BASE + REFERENCE_PATH + "?" + parse.urlencode(ref_params), headers={
            "Authorization": "Bearer " + transport.token, "appkey": transport.key, "appsecret": transport.secret,
            "tr_id": "FHKST01010400", "custtype": "P", "Accept": "application/json"})
        reference = transport.read(req)
        reference_at = now().isoformat()
        if any(value.encode() in reference for value in (transport.key, transport.secret, transport.token)):
            raise ResearchError("FORWARD_PRICE_RESPONSE_UNSAFE")
        (folder / f"{ticker}-period.json").write_bytes(period)
        (folder / f"{ticker}-reference.json").write_bytes(reference)
        atomic_json(folder / f"{ticker}-receipt.json", {
            "parameters": params, "referenceParameters": ref_params,
            "retrievedAt": period_at, "referenceRetrievedAt": reference_at,
            "periodSha256": digest(period), "referenceSha256": digest(reference)})
        prices[ticker] = read_prices(folder, ticker)
    return prices


def predict(prices, flows, dates, target, models):
    stocks = {}
    for ticker in TICKERS:
        rows, _, checked_at, evidence = prices[ticker]
        bars = [rows.get(day.isoformat()) for day in dates]
        if (checked_at < datetime.combine(dates[-1], CUT_OFF, KST)
                or not verified_bar(prices[ticker], dates[-1]) or not all(clean_bar(bar) for bar in bars)):
            raise ResearchError("FORWARD_SIGNAL_PRICE_UNVERIFIED")
        if target.isoformat() in rows:
            raise ResearchError("FORWARD_TARGET_IN_PREDICTION_INPUT")
        baseline = price_inference(ticker, dates, bars)
        sha, threshold, weight = models[ticker]
        if (baseline.model_sha256, baseline.threshold) != (sha, threshold):
            raise ResearchError("FORWARD_MODEL_CHANGED")
        raw_flow = flows[ticker][3]
        ratio = raw_flow["frgn_ntby_qty"] / raw_flow["acml_vol"]
        p = baseline.probability
        q = p
        if 0 < p < 1:
            logit = log(p) - log1p(-p) + weight * ratio
            q = 1 / (1 + exp(-logit)) if logit >= 0 else exp(logit) / (1 + exp(logit))
        stocks[ticker] = {"priceProbability": p, "flowProbability": q, "threshold": threshold,
                          "priceEntry": entries_for([p], threshold)[0], "flowEntry": entries_for([q], threshold)[0],
                          "modelSha256": sha, "flowBodySha256": flows[ticker][2]["bodySha256"],
                          "foreignNetBuyRatio": ratio, "priceEvidence": evidence}
    return stocks


def grade(record, prediction_sha, current, root, prices, dates):
    signal, target = (date.fromisoformat(record[key]) for key in ("signalDate", "targetDate"))
    if current.date() < target:
        return None
    saved = datetime.fromisoformat(record["savedAt"]).astimezone(KST)
    if saved.date() != signal or saved.time() < CUT_OFF or signal >= target:
        raise ResearchError("FORWARD_PREDICTION_TIME_INVALID")
    value = {"signalDate": signal.isoformat(), "targetDate": target.isoformat(),
             "predictionSha256": prediction_sha, "gradedAt": current.isoformat()}
    if signal not in dates or dates[dates.index(signal) + 1] != target:
        return {**value, "status": "EXCLUDED", "reason": "CALENDAR_CHANGED"}
    flow_audit = audit(root / signal.isoformat(), signal)
    for ticker, item in flow_audit["tickers"].items():
        if not item["close"] or item["close"]["bodySha256"] != record["stocks"][ticker]["flowBodySha256"]:
            return {**value, "status": "EXCLUDED", "reason": "FLOW_SOURCE_CHANGED"}
        if not item["nextDay"] and current >= window("next-day", signal)[2]:
            return {**value, "status": "EXCLUDED", "reason": "NEXT_DAY_FLOW_MISSING"}
        if item["changedFields"]:
            return {**value, "status": "EXCLUDED", "reason": "FLOW_FIELDS_CORRECTED"}
        if not item["nextDay"]:
            return None
    stocks = {}
    for ticker in TICKERS:
        _, _, checked_at, evidence = prices[ticker]
        row = verified_bar(prices[ticker], target)
        if not row or checked_at < datetime.combine(target, time(16, 30), KST):
            return None
        if checked_at <= saved:
            raise ResearchError("FORWARD_OUTCOME_PRECEDES_PREDICTION")
        stocks[ticker] = {"open": int(row["open"]), "close": int(row["close"]), "priceEvidence": evidence,
                          "nextDayFlow": flow_audit["tickers"][ticker]["nextDay"]}
    return {**value, "status": "ELIGIBLE", "stocks": stocks}


def metrics(pairs):
    result = {}
    for ticker in TICKERS:
        samples = [Sample(outcome["signalDate"], outcome["targetDate"], (),
                          outcome["stocks"][ticker]["close"] / outcome["stocks"][ticker]["open"] - 1)
                   for _, outcome in pairs]
        predictions = [record["stocks"][ticker] for record, _ in pairs]
        result[ticker] = {
            model: {**prediction_metrics(samples, [row[model + "Probability"] for row in predictions]),
                    "strategies": {scenario: performance(samples, [row[model + "Entry"] for row in predictions], cost)
                                   for scenario, cost in COSTS.items()}}
            for model in ("price", "flow")}
    return result


def load_records(folder, last_target, training_sha):
    records = []
    for path in sorted(folder.glob("20??-??-??.prediction.json")):
        raw = path.read_bytes()
        prediction = read_json(raw)
        name = path.name.removesuffix(".prediction.json")
        if (prediction["signalDate"] != name or date.fromisoformat(name) <= last_target
                or prediction["trainingSha256"] != training_sha):
            raise ResearchError("FORWARD_PREDICTION_SCOPE_MISMATCH")
        records.append((prediction, digest(raw)))
    return records


def run(training_path, training_sha, seed_path, folder, artifacts=ARTIFACTS, factory=connection, clock=now):
    last_target, seed, models = load_training(training_path, training_sha, seed_path)
    current = clock().astimezone(KST)
    today = current.date()
    if today <= last_target or current.time() < CUT_OFF:
        return {"status": "OUTSIDE_RUN_WINDOW", "date": today.isoformat()}
    folder.mkdir(parents=True, exist_ok=True)
    with job_lock(folder):
        completed = folder / "evaluation.json"
        if completed.is_file():
            result = read_json(completed.read_bytes())
            if result["trainingSha256"] != training_sha:
                raise ResearchError("FORWARD_EVALUATION_SCOPE_MISMATCH")
            return {"status": "COMPLETE", "eligibleDays": len(result["days"])}
        dates, sources = session_dates(seed, artifacts / "kis-calendar-cache", today)
        root = artifacts / "kis-investor-flow-live"
        records = load_records(folder, last_target, training_sha)
        pending = [date.fromisoformat(record["targetDate"]) for record, _ in records
                   if not (folder / (record["signalDate"] + ".outcome.json")).is_file()]
        signal_path = folder / (today.isoformat() + ".prediction.json")
        flows = {}
        status = "MARKET_CLOSED"
        if today in dates:
            status = "ALREADY_SAVED" if signal_path.is_file() else "FLOW_INCOMPLETE"
            if not signal_path.is_file():
                flows = {ticker: available(root / today.isoformat(), "close", today, ticker) for ticker in TICKERS}
        make_prediction = bool(flows) and all(flows.values())
        prices = {}
        if make_prediction or any(target <= today for target in pending):
            recent = [day for day in dates if day <= today]
            query_folder = Path(mkdtemp(prefix=f"{today}-prices-", dir=folder))
            recent_start = recent[-(LOOKBACK_SESSIONS + 1)]
            oldest_pending = min((day for day in pending if recent[-1] - timedelta(days=45) <= day <= today),
                                 default=recent_start)
            prices = capture_prices(query_folder, min(recent_start, oldest_pending), recent[-1], factory)
        if make_prediction:
            index = dates.index(today)
            dates_for_prediction, target = dates[index - LOOKBACK_SESSIONS:index + 1], dates[index + 1]
            try:
                stocks = predict(prices, flows, dates_for_prediction, target, models)
            except ResearchError as exc:
                if str(exc) != "FORWARD_SIGNAL_PRICE_UNVERIFIED":
                    raise
                status = str(exc)
            else:
                saved = clock().astimezone(KST)
                if saved.date() != today:
                    raise ResearchError("FORWARD_PREDICTION_WINDOW_EXPIRED")
                prediction = {"signalDate": today.isoformat(), "targetDate": target.isoformat(),
                              "savedAt": saved.isoformat(), "trainingSha256": training_sha,
                              "featureDates": [value.isoformat() for value in dates_for_prediction],
                              "calendarPages": sources, "pricesFolder": query_folder.name, "stocks": stocks}
                atomic_json(signal_path, prediction)
                records.append((prediction, digest(signal_path.read_bytes())))
                status = "PREDICTION_SAVED"
        eligible, waiting, excluded = [], [], []
        for record, prediction_sha in records:
            signal = record["signalDate"]
            path = folder / (signal + ".outcome.json")
            if path.is_file():
                outcome = read_json(path.read_bytes())
            else:
                outcome = (grade(record, prediction_sha, clock().astimezone(KST), root, prices, dates)
                           if prices else None)
                if outcome:
                    outcome["pricesFolder"] = query_folder.name
                    atomic_json(path, outcome)
            if outcome is None:
                waiting.append(signal)
                continue
            if (outcome["predictionSha256"] != prediction_sha or outcome["signalDate"] != signal
                    or outcome["targetDate"] != record["targetDate"]):
                raise ResearchError("FORWARD_PREDICTION_CHANGED_AFTER_GRADING")
            if outcome["status"] == "ELIGIBLE":
                eligible.append((record, outcome))
            else:
                excluded.append({"signalDate": signal, "reason": outcome["reason"]})
        summary = {"status": status, "date": today.isoformat(), "eligibleDays": len(eligible),
                   "requiredDays": FIRST_DAYS,
                   "ungradedSignals": waiting, "excludedSignals": excluded}
        if len(eligible) >= FIRST_DAYS and not any(day < eligible[FIRST_DAYS - 1][0]["signalDate"] for day in waiting):
            pairs = eligible[:FIRST_DAYS]
            result = {"trainingSha256": training_sha, "lastTrainingTargetDate": last_target.isoformat(),
                      "costs": {name: asdict(cost) for name, cost in COSTS.items()},
                      "days": [{"signalDate": rec["signalDate"], "targetDate": rec["targetDate"],
                                "predictionSha256": outcome["predictionSha256"],
                                "outcomeSha256": digest((folder / (rec["signalDate"] + ".outcome.json")).read_bytes())}
                               for rec, outcome in pairs],
                      "metrics": metrics(pairs), "excludedSignals": excluded}
            atomic_json(completed, result)
            summary["status"] = "COMPLETE"
        atomic_json(folder / "status.json", summary)
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--training", type=Path, required=True)
    parser.add_argument("--training-sha256", required=True)
    parser.add_argument("--calendar", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        summary = run(args.training, args.training_sha256, args.calendar, args.output)
    except (DailyModelUnavailable, OSError, ValueError, TypeError, KeyError, ArithmeticError, ResearchError) as exc:
        print(str(exc) if isinstance(exc, ResearchError) else "FORWARD_EVALUATION_INPUT_FAILED", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

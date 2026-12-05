from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pytest

from app.replay import krx_flow_forward_evaluation as evaluation
from app.replay.history import KST
from app.replay.krx_flow_first_training import PRICE_FIELDS
from app.replay.models import ResearchError


def test_first_five_common_signals_are_saved_before_outcomes(monkeypatch, tmp_path):
    dates = [date(2026, 11, 2) + timedelta(days=i) for i in range(55)]
    boundary = dates[20]
    today = dates[21]
    models = {ticker: ("fixed", 0.5, 1.0) for ticker in evaluation.TICKERS}
    flow = None, None, {"bodySha256": "close-hash"}, {"frgn_ntby_qty": 50, "acml_vol": 100}
    bar = {"open": "100", "high": "102", "low": "98", "close": "101", "volume": "500",
           "status": "OBSERVED_PRICE", "providerFlags": {"mod_yn": "N", "prtt_rate": "0", "revl_issu_reas": ""}}
    common_flow = {"close": {"bodySha256": "close-hash"}, "nextDay": {"bodySha256": "next-hash"}, "changedFields": []}

    def clock():
        return datetime.combine(today, time(20, 30), KST)

    def capture(_folder, first, last, _factory):
        assert last == today
        rows = {d.isoformat(): bar for d in dates if first <= d <= last}
        ref = {d.strftime("%Y%m%d"): tuple(bar[key] for key in PRICE_FIELDS) for d in dates if first <= d <= last}
        return {ticker: (rows, ref, clock(), {}) for ticker in evaluation.TICKERS}

    def audit(_folder, signal):
        assert signal < today
        return {"tickers": {ticker: ({**common_flow, "changedFields": ["acml_vol"]}
                                    if signal == dates[22] else common_flow) for ticker in evaluation.TICKERS}}

    def baseline(_ticker, history, _bars):
        assert len(history) == 21 and history[-1] == today
        return SimpleNamespace(model_sha256="fixed", threshold=0.5, probability=0.45)

    monkeypatch.setattr(evaluation, "load_training", lambda *_: (boundary, dates[:21], models))
    monkeypatch.setattr(evaluation, "session_dates", lambda *_: (dates, {}))
    monkeypatch.setattr(evaluation, "available", lambda _folder, _phase, signal, ticker:
                        None if signal == dates[23] and ticker == "005930" else flow)
    monkeypatch.setattr(evaluation, "capture_prices", capture)
    monkeypatch.setattr(evaluation, "price_inference", baseline)
    monkeypatch.setattr(evaluation, "audit", audit)
    out = tmp_path / "evaluation"

    def run():
        return evaluation.run(None, "training-hash", None, out, artifacts=tmp_path, clock=clock)

    first = run()
    prediction = out / f"{today}.prediction.json"
    saved = prediction.read_bytes()
    assert first["status"] == "PREDICTION_SAVED" and first["eligibleDays"] == 0
    assert not (out / f"{today}.outcome.json").exists()
    assert run()["status"] == "ALREADY_SAVED"
    assert prediction.read_bytes() == saved
    for today in dates[22:28]:
        summary = run()
        assert summary["status"] != "COMPLETE"
    assert not (out / f"{dates[23]}.prediction.json").exists()
    today = dates[28]
    assert run()["status"] == "COMPLETE"
    result = evaluation.read_json((out / "evaluation.json").read_bytes())
    assert [row["signalDate"] for row in result["days"]] == [d.isoformat() for d in (dates[21], *dates[24:28])]
    assert result["excludedSignals"] == [{"signalDate": dates[22].isoformat(), "reason": "FLOW_FIELDS_CORRECTED"}]
    for stock in result["metrics"].values():
        assert stock["price"]["strategies"]["base"]["trades"] == 0
        assert stock["flow"]["strategies"]["base"]["trades"] == 5
        assert stock["flow"]["logLoss"] < stock["price"]["logLoss"]
    assert run() == {"status": "COMPLETE", "eligibleDays": 5}


def test_target_in_prediction_input_is_rejected():
    dates = [date(2026, 12, 1), date(2026, 12, 2)]
    bar = {"open": "100", "high": "102", "low": "98", "close": "101", "volume": "500",
           "status": "OBSERVED_PRICE", "providerFlags": {"mod_yn": "N", "prtt_rate": "0", "revl_issu_reas": ""}}
    prices = (dict.fromkeys(map(str, dates), bar), {"20261201": tuple(bar[key] for key in PRICE_FIELDS)},
              datetime.combine(dates[0], time(20, 30), KST), {})
    with pytest.raises(ResearchError, match="FORWARD_TARGET_IN_PREDICTION_INPUT"):
        evaluation.predict(dict.fromkeys(evaluation.TICKERS, prices), {}, dates[:1], dates[1], {})


def test_grade_rejects_prediction_saved_after_signal():
    signal = date(2026, 12, 4)
    target = date(2026, 12, 7)
    saved = datetime.combine(target, time(9), KST)
    record = {"signalDate": str(signal), "targetDate": str(target), "savedAt": saved.isoformat()}
    with pytest.raises(ResearchError, match="FORWARD_PREDICTION_TIME_INVALID"):
        evaluation.grade(record, "hash", saved, None, {}, [signal, target])

from datetime import date, datetime, timedelta
from types import SimpleNamespace

from app.replay import krx_flow_first_training as training
from app.replay.history import KST, atomic_json


def test_first_fit_waits_for_five_common_dates(monkeypatch, tmp_path):
    dates = [date(2026, 11, 2) + timedelta(days=i) for i in range(28)]
    atomic_json(tmp_path / "sessions.json", {"dates": [day.isoformat() for day in dates]})
    monkeypatch.setattr(training, "read_prices", lambda *_: ({}, {}, None, {}))
    captured_through = dates[25]

    def flow(_folder, _phase, day, ticker):
        if dates[20] <= day <= captured_through and (day != dates[21] or ticker != "000660"):
            return object()
        return None

    def prices(_prices, ticker, window, target, _flow):
        assert len(window) == 21 and target == window[-1] + timedelta(days=1)
        if window[-1] == dates[22] and ticker == "005930":
            return None
        return {"foreignNetBuyRatio": 0.05, "priceProbability": 0.5, "targetUp": ticker == "005930"}

    monkeypatch.setattr(training, "available", flow)
    monkeypatch.setattr(training, "link_prices", prices)
    waiting = training.run(tmp_path, tmp_path)
    assert waiting["status"] == "WAITING_FOR_COMMON_SAMPLES"
    assert waiting["eligibleDays"] == 4
    assert "weights" not in waiting

    captured_through = dates[26]
    trained = training.run(tmp_path, tmp_path)
    assert trained["status"] == "TRAINED"
    assert trained["trainedSignalDates"] == [dates[i].isoformat() for i in (20, 23, 24, 25, 26)]
    assert trained["lastTrainingTargetDate"] == dates[27].isoformat()
    assert trained["weights"]["005930"] > 0 > trained["weights"]["000660"]


def test_features_stop_at_signal_and_label_requires_confirmed_next_close(monkeypatch):
    window = [date(2026, 11, 2) + timedelta(days=i) for i in range(21)]
    target = window[-1] + timedelta(days=1)
    window_row = {"open": "100", "high": "102", "low": "98", "close": "99", "volume": "500",
                  "status": "OBSERVED_PRICE", "providerFlags": {"mod_yn": "N", "prtt_rate": "0.00", "revl_issu_reas": ""}}
    answer = {**window_row, "close": "101"}
    rows = {day.isoformat(): window_row for day in window} | {target.isoformat(): answer}
    ref = {day.strftime("%Y%m%d"): tuple(row[key] for key in training.PRICE_FIELDS)
           for day, row in ((window[-1], window_row), (target, answer))}
    flow = None, None, {"bodySha256": "a"}, {"frgn_ntby_qty": -25, "acml_vol": 500}
    early = datetime(2026, 11, 23, 15, 29, tzinfo=KST)
    assert training.link_prices((rows, ref, early, {}), "005930", window, target, flow) is None

    def baseline(request):
        assert request.bars[-1].business_date == window[-1]
        assert request.bars[-1].closed == 99
        return SimpleNamespace(probability=0.4, threshold=0.525, model_sha256="b")

    monkeypatch.setattr(training, "infer_daily", baseline)
    close = early + timedelta(minutes=1)
    entry = training.link_prices((rows, ref, close, {}), "005930", window, target, flow)
    assert entry["targetUp"] is True
    assert entry["foreignNetBuyRatio"] == -0.05
    ref[target.strftime("%Y%m%d")] = ("100", "102", "98", "100", "500")
    assert training.link_prices((rows, ref, close, {}), "005930", window, target, flow) is None

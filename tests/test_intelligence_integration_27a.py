"""TASK-27A-F: intelligence contract + read-only strategy annotation data flow."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from app.intelligence.annotation import IntelligenceAnnotation, IntelligenceAnnotator, annotate_setup
from app.intelligence.schemas import IntelligenceReport, IntelligenceScores
from app.intelligence.service import build_report
from tests._market_stubs import ticker_at
from tests.test_db_outage_handling_27a import Harness, T0, _candle


def _report(bias="bullish", ok=True, **kw):
    return IntelligenceReport(
        instrument="BTCUSD", primary_timeframe="15m", generated_at=T0, regime="bullish",
        directional_bias=bias, data_quality_ok=ok, scores=IntelligenceScores(
            directional_score=0.0, evidence_strength=0.0, conflict_ratio=0.0, methodology="t"), **kw)


@pytest.mark.parametrize("direction,bias,ok,expected", [
    ("LONG", "bullish", True, "supports"), ("SHORT", "bearish", True, "supports"),
    ("LONG", "bearish", True, "conflicts"), ("SHORT", "bullish", True, "conflicts"),
    ("LONG", "mixed", True, "neutral"), ("NO_TRADE", "bullish", True, "neutral"),
    ("LONG", "bullish", False, "unavailable"),
])
def test_alignment_matrix(direction, bias, ok, expected):
    a = annotate_setup("BTCUSD", "15m", direction, _report(bias, ok))
    assert a.alignment == expected and a.advisory_only is True and "does not influence" in a.note


def test_annotator_never_raises_and_reports_unavailable():
    class Boom:
        def get_confirmed_candles(self, *a):
            raise RuntimeError("x")

    a = IntelligenceAnnotator(lambda: Boom()).annotate("BTCUSD", "15m", "LONG")
    assert a.alignment == "unavailable" and a.error == "CandleFetchError"


def test_service_build_report_is_pure_read_of_stream():
    class S:
        def get_confirmed_candles(self, sym, tf):
            return []

    r = build_report(S(), None, "BTCUSD", "15m")
    assert r.data_quality_ok is False and r.order_flow == {}


async def _run(h, annotator) -> dict[str, Any]:
    h.monitor.intelligence_annotator = annotator
    setup = (await h.md.evaluate_strategy())  # fake from harness
    assert setup.entry_zone is not None

    async def fake_ticker(symbol: str):
        return ticker_at(symbol, setup.entry_zone.midpoint)

    h.md.rest_client.get_ticker = fake_ticker  # type: ignore[assignment]
    res = await h.monitor.evaluate_once(symbol="BTCUSD", resolution="15m")
    st = h.monitor.get_status()
    return {"res": res, "accepted": st.accepted_signals_total, "rejected": st.rejected_signals_total,
            "execs": h.monitor._paper_executions_total, "paper_rej": h.monitor._paper_rejections_total,
            "positions": h.paper.list_positions()[1], "annotations": st.intelligence_annotations}


class _Conflicting:
    def annotate(self, symbol, tf, direction):
        return annotate_setup(symbol, tf, direction, _report("bearish" if direction == "LONG" else "bullish"))


class _Exploding:
    def annotate(self, *a):
        raise RuntimeError("annotator bug")


@pytest.mark.asyncio
async def test_annotation_flows_to_status_and_does_not_change_decisions(tmp_path, monkeypatch):
    results = {}
    for name, ann in (("none", None), ("conflicting", _Conflicting()), ("exploding", _Exploding())):
        (tmp_path / name).mkdir()
        hh = Harness(tmp_path / name, monkeypatch, auto_execute=True)
        try:
            results[name] = await _run(hh, ann)
        finally:
            hh.db.close()
    base = results["none"]
    assert base["accepted"] == 1 and base["execs"] == 1 and base["positions"] == 1, base  # real trade path ran
    for name in ("conflicting", "exploding"):
        r = results[name]
        # identical trading outcome whatever the annotation says (or if the annotator crashes)
        assert (r["accepted"], r["rejected"], r["execs"], r["paper_rej"], r["positions"]) == (
            base["accepted"], base["rejected"], base["execs"], base["paper_rej"], base["positions"])
    assert base["annotations"] == {}
    ann = results["conflicting"]["annotations"]["BTCUSD:15m"]
    assert isinstance(ann, IntelligenceAnnotation) and ann.alignment == "conflicts"
    assert results["exploding"]["annotations"] == {}


def test_annotations_are_only_touched_by_observer_code_paths():
    """Static guard: decision code must never read annotations."""
    src = Path("app/services/strategy_monitor.py").read_text()
    funcs = re.split(r"\n    (?:async )?def ", src)
    touching = [f.split("(")[0] for f in funcs[1:] if "_annotations" in f or "intelligence_annotator" in f]
    assert sorted(touching) == sorted(["__init__", "_annotate_readonly", "get_status"]), touching
    for banned in ("app/paper_trading", "app/risk"):
        for p in Path(banned).rglob("*.py"):
            assert "intelligence" not in p.read_text().lower().replace("intelligence-", ""), p


def test_openapi_contract_for_intelligence_report():
    from app.main import create_app

    o = create_app().openapi()
    get = o["paths"]["/intelligence/report"]["get"]
    assert set(get["responses"]) >= {"200", "400", "422", "502", "503"}
    params = {p["name"]: p for p in get["parameters"]}
    assert params["symbol"]["required"] is True and params["primary_timeframe"]["schema"]["enum"] == ["5m", "15m", "1h", "4h"]
    sc = o["components"]["schemas"]["IntelligenceReport"]
    assert set(sc["required"]) == {"instrument", "primary_timeframe", "generated_at", "regime",
                                   "directional_bias", "data_quality_ok", "scores"}

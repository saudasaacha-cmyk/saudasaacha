""""I cannot price this position" must not read as "this position has no loss".

22-Dec-2026, CL02250047. Short BTCUSD 300 from 45,440.46 against a balance of
14,825.75 with stop-out at 100 % — a 49-point line. The feed could not price
CRYPTO_BTCUSD (`risk_ltp_fetch_failed` at 10:00:20, 10:18:27, 10:32:21; the
warning is throttled to one per token per 5 min, so it failed continuously
between them). `_enforce_for_user` skipped the mark and STILL added that
position's stale `unrealized_pnl` — 0.00, because the field is only ever
written when this loop marks a position — to `total_unrealised`. The book read
flat, `stop_out_triggered` never fired, and at 10:36:56 the client's own
bracket SL fired 273 points out: -81,930 realised, of which the house wrote
off 67,789.24.

Two rules are pinned here, and they pull in opposite directions:
  1. An unpriced position must NOT be measured as zero loss.
  2. A stale price may MEASURE but never FILL (2026-11-30: a stale mark that
     became a real fill booked a Rs 3.22 lakh invented loss; 2026-06-09: a
     BTCUSD squareoff storm at ~1/sec with the feed at 0).

    pytest -q backend/tests/test_unpriced_position_is_not_flat.py
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from bson import Decimal128, ObjectId

import app.utils.time_utils as tu
from app.models._base import Exchange, ProductType
from app.models.order import InstrumentRef
from app.models.position import Position, PositionStatus
from app.services import risk_enforcer as re_

# ── The 22-Dec book ──────────────────────────────────────────────────
BTC = "CRYPTO_BTCUSD"
BTC_ENTRY = "45440.46"
BTC_QTY = -300.0           # short
BTC_LAST_GOOD = 45713.56   # where the client's own SL eventually fired
# available 5,825.75 + used_margin 9,000 = 14,825.75, stop-out 100 %
AVAILABLE = "5825.75"
USED_MARGIN = "9000"


def _instrument(token: str, symbol: str, segment: str, exchange: Exchange) -> InstrumentRef:
    return InstrumentRef(
        token=token,
        symbol=symbol,
        trading_symbol=symbol,
        exchange=exchange,
        segment=segment,
        lot_size=1,
        tick_size=Decimal128("0.01"),
    )


def _position(
    user_id: ObjectId,
    *,
    token: str,
    symbol: str,
    qty: float,
    avg: str,
    segment: str = "CRYPTO",
    exchange: Exchange = Exchange.CRYPTO,
) -> Position:
    """An in-memory open Position. `model_construct` skips Beanie's
    collection binding, so no database is needed: `_enforce_for_user` only
    touches Mongo for bracket claims, and none of these carry SL/TP."""
    return Position.model_construct(
        id=ObjectId(),
        user_id=user_id,
        instrument=_instrument(token, symbol, segment, exchange),
        segment_type=segment,
        product_type=ProductType.MIS,
        quantity=qty,
        opening_quantity=abs(qty),
        avg_price=Decimal128(avg),
        status=PositionStatus.OPEN,
        opened_at=datetime.now(UTC),
    )


def _wallet(available: str = AVAILABLE, used_margin: str = USED_MARGIN):
    return SimpleNamespace(
        available_balance=Decimal128(available),
        used_margin=Decimal128(used_margin),
        credit_limit=Decimal128("0"),
        credit=Decimal128("0"),
        settlement_outstanding=Decimal128("0"),
    )


@pytest.fixture
def enforcer(monkeypatch):
    """Isolate the module's per-process state and stub everything the sweep
    reaches for outside itself. Returns the list of (symbol, reason, fill_at)
    the enforcer tried to FILL."""
    for d in (re_._last_good_ltp, re_._last_good_ts, re_._outlier_pending,
              re_._warning_armed, re_._unmeasurable_warn_last, re_._ltp_warn_last):
        d.clear()

    filled: list[tuple[str, str, object]] = []

    async def _fake_squareoff(user, p, reason, fill_at=None):
        filled.append((p.instrument.symbol, reason, fill_at))

    monkeypatch.setattr(re_, "_squareoff_position", _fake_squareoff)

    async def _risk(_uid):
        return {"settings": {"stopOutPercent": 100, "stopOutWarningPercent": 0}}

    monkeypatch.setattr(re_.netting_service, "get_effective_risk", _risk)

    async def _net_phantom(_uid, _before):
        return None

    monkeypatch.setattr(re_.wallet_service, "net_phantom_settlement", _net_phantom)

    # Every segment open, whatever day the suite runs on — the market-closed
    # branch has its own (legitimate) stale-P&L handling and would mask this.
    monkeypatch.setattr(tu, "is_weekend", lambda *_a, **_k: False)
    monkeypatch.setattr(tu, "is_after_close", lambda *_a, **_k: False)
    monkeypatch.setattr(tu, "is_before_open", lambda *_a, **_k: False)
    monkeypatch.setattr(tu, "is_within_open_grace", lambda *_a, **_k: False)
    monkeypatch.setattr(tu, "muhurat_window", lambda *_a, **_k: None)

    yield filled

    for d in (re_._last_good_ltp, re_._last_good_ts, re_._outlier_pending,
              re_._warning_armed, re_._unmeasurable_warn_last, re_._ltp_warn_last):
        d.clear()


def _dec_book(uid: ObjectId) -> list[Position]:
    """The 22-Dec shape: two priced MCX legs sitting flat, one unpriced
    crypto short deep underwater."""
    return [
        _position(uid, token="148918791", symbol="COPPER26DECFUT", qty=-1.0,
                  avg="1160.00", segment="MCX_FUTURE", exchange=Exchange.MCX),
        _position(uid, token="148920071", symbol="ZINC26DECFUT", qty=-1.0,
                  avg="368.00", segment="MCX_FUTURE", exchange=Exchange.MCX),
        _position(uid, token=BTC, symbol="BTCUSD", qty=BTC_QTY, avg=BTC_ENTRY),
    ]


def _ltp_map_with_btc_dark() -> dict[str, object]:
    """Live prices for the MCX legs at their own entry (flat), nothing at all
    for BTCUSD — exactly what `mdlive` returned on 22-Dec."""
    return {"148918791": "1160.00", "148920071": "368.00", BTC: None}


async def test_the_22_dec_book_is_not_read_as_safe(enforcer):
    """The whole defect: priced legs flat, one unpriced leg 81,930 down, and
    the stop-out has to fire. Before the fix total_unrealised was 0.00 and
    `loss_pct` 0 % against a 100 % threshold."""
    uid = ObjectId()
    user = SimpleNamespace(id=uid)
    book = _dec_book(uid)
    # The last price the feed DID accept for BTCUSD, moments before it went
    # dark. Short from 45,440.46 → (45713.56 - 45440.46) × -300 = -81,930.
    re_._remember_good_ltp(BTC, BTC_LAST_GOOD)

    await re_._enforce_for_user(user, book, _ltp_map_with_btc_dark(), _wallet())

    reasons = {sym: reason for sym, reason, _ in enforcer}
    assert reasons, "stop-out did not fire: the unpriced leg still reads as flat"
    assert all("stop_out" in r for r in reasons.values())


async def test_the_unpriced_leg_is_never_filled(enforcer):
    """Rule 2. The stale mark measured the breach; it must not become a fill.
    Only the legs with a LIVE tick are squared off — BTCUSD flattens on the
    first tick the feed returns."""
    uid = ObjectId()
    book = _dec_book(uid)
    re_._remember_good_ltp(BTC, BTC_LAST_GOOD)

    await re_._enforce_for_user(
        SimpleNamespace(id=uid), book, _ltp_map_with_btc_dark(), _wallet()
    )

    assert "BTCUSD" not in {sym for sym, _, _ in enforcer}
    assert {sym for sym, _, _ in enforcer} == {"COPPER26DECFUT", "ZINC26DECFUT"}
    # And nothing was filled at the stale price.
    assert all(str(fill_at) != str(BTC_LAST_GOOD) for _, _, fill_at in enforcer)


async def test_a_lone_unpriced_leg_cannot_be_closed_at_a_stale_mark(enforcer):
    """Rule 2 again, with nothing else in the book: the breach is measured,
    logged, and NOT acted on — there is no live price to fill against. This is
    the 2026-06-09 squareoff storm (~1 order/sec against a feed at 0)."""
    uid = ObjectId()
    pos = _position(uid, token=BTC, symbol="BTCUSD", qty=BTC_QTY, avg=BTC_ENTRY)
    re_._remember_good_ltp(BTC, BTC_LAST_GOOD)

    await re_._enforce_for_user(SimpleNamespace(id=uid), [pos], {BTC: None}, _wallet())

    assert enforcer == []


async def test_a_price_too_old_to_measure_is_reported_not_assumed(enforcer, caplog):
    """A very old price is its own hazard, so it is not used. What must NOT
    happen is the leg quietly reading as flat again."""
    uid = ObjectId()
    book = _dec_book(uid)
    re_._remember_good_ltp(BTC, BTC_LAST_GOOD)
    # Age it past the bound.
    re_._last_good_ts[BTC] = time.monotonic() - re_._STALE_MARK_MAX_AGE_SEC - 1

    with caplog.at_level(logging.WARNING, logger=re_.logger.name):
        await re_._enforce_for_user(
            SimpleNamespace(id=uid), book, _ltp_map_with_btc_dark(), _wallet()
        )

    assert enforcer == [], "nothing can be filled while the feed is dark"
    unmeasurable = [r for r in caplog.records if r.message == "risk_book_unmeasurable"]
    assert len(unmeasurable) == 1, "an unmeasurable book must not be silent"
    rec = unmeasurable[0]
    assert rec.symbols == ["BTCUSD"]
    # The operator needs the size of what the stop-out is blind to.
    assert rec.unpriced_notional == pytest.approx(300 * 45440.46)


async def test_the_alarm_is_throttled_per_user(enforcer, caplog):
    """4 sweeps/second × every unpriced leg would drown the log — the same
    reason `risk_ltp_fetch_failed` is throttled."""
    uid = ObjectId()
    user = SimpleNamespace(id=uid)
    with caplog.at_level(logging.WARNING, logger=re_.logger.name):
        for _ in range(3):
            await re_._enforce_for_user(
                user,
                [_position(uid, token=BTC, symbol="BTCUSD", qty=BTC_QTY, avg=BTC_ENTRY)],
                {BTC: None},
                _wallet(),
            )
    assert len([r for r in caplog.records if r.message == "risk_book_unmeasurable"]) == 1


async def test_the_pool_is_still_a_net_and_profit_still_masks(enforcer):
    """Pool semantics are deliberately UNCHANGED: the admin UI promises
    "force-close every open position when floating loss reaches this % of
    total wallet balance", one ratio over the whole book. On 22-Dec COPPER
    (+31,750) and ZINC (+7,500) were open alongside the bleeding BTCUSD, so
    the line moves from 49 points to ~180 — late, but it DOES arrive, where
    before it never did. A per-position stop-out is a separate knob, not a
    quiet redefinition of this one.
    """
    uid = ObjectId()
    # Profitable priced legs, exactly as they closed that day.
    book = [
        _position(uid, token="148918791", symbol="COPPER26DECFUT", qty=-1250.0,
                  avg="1185.40", segment="MCX_FUTURE", exchange=Exchange.MCX),
        _position(uid, token=BTC, symbol="BTCUSD", qty=BTC_QTY, avg=BTC_ENTRY),
    ]
    ltp = {"148918791": "1160.00", BTC: None}  # COPPER short +31,750

    # 90 points against the BTCUSD short = -27,000, still masked by +31,750.
    re_._remember_good_ltp(BTC, float(BTC_ENTRY) + 90)
    await re_._enforce_for_user(SimpleNamespace(id=uid), book, ltp, _wallet())
    assert enforcer == []

    # 200 points = -60,000: net -28,250 on a 14,825.75 pool → the pool breaks.
    re_._remember_good_ltp(BTC, float(BTC_ENTRY) + 200)
    await re_._enforce_for_user(SimpleNamespace(id=uid), book, ltp, _wallet())
    assert {sym for sym, _, _ in enforcer} == {"COPPER26DECFUT"}


async def test_a_priced_book_is_untouched(enforcer):
    """No regression for the 99 % case: every leg priced and flat → no mark
    from memory, no alarm, no stop-out."""
    uid = ObjectId()
    book = _dec_book(uid)
    ltp = _ltp_map_with_btc_dark() | {BTC: BTC_ENTRY}  # flat at its own entry

    await re_._enforce_for_user(SimpleNamespace(id=uid), book, ltp, _wallet())

    assert enforcer == []


async def test_stale_mark_tracks_the_last_accepted_price_only(enforcer):
    """`_stale_mark` is fed by the outlier guard's accepted prices, so a
    rejected glitch tick can never become the measurement baseline."""
    assert re_._stale_mark(BTC) is None          # nothing seen yet
    re_._remember_good_ltp(BTC, BTC_LAST_GOOD)
    assert float(re_._stale_mark(BTC)) == BTC_LAST_GOOD
    re_._last_good_ts[BTC] = time.monotonic() - re_._STALE_MARK_MAX_AGE_SEC - 1
    assert re_._stale_mark(BTC) is None          # too old to mean anything

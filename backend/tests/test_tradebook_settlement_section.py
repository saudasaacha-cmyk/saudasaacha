"""The trade book must show the shortfall the wallet could not pay.

A client closed Rs 81,930 of BTCUSD loss against Rs 14,140.76 of balance.
The wallet floored at zero and Rs 67,789.24 was settled by the house. The
statement showed neither the shortfall nor any hint of it, so the client
read the balance movement, read the P&L, found a gap exactly that size and
concluded the figures were invented. These tests pin the row, the tile and
the arithmetic that closes that gap.
"""

import re
from datetime import UTC, datetime

import pytest
from bson import ObjectId

import app.models.order as order_mod
import app.models.transaction as tx_mod
from app.services import report_pdf_service
from app.services.tradebook_builder import (
    SETTLED_REMARK,
    mark_settled_blotter,
    mark_settled_rows,
    settlement_rows,
)


class _User:
    user_code = "CL02250047"
    full_name = "Shri Ganesh"
    email = "x@example.com"
    phone = None


class _Tx:
    """A wallet transaction with no ORDER reference, so no database is touched."""

    def __init__(self, kind, amount, when=None, ref=None, ref_type="POSITION"):
        self.transaction_type = kind
        self.amount = amount
        self.created_at = when or datetime(2026, 12, 22, 16, 6, tzinfo=UTC)
        self.reference_type = ref_type
        self.reference_id = ref


def _payload(closed, settlements, absorbed, brokerage=2_22_883.07):
    return {
        "closed_transactions": closed,
        "opened_deals": [], "pending_orders": [], "money_totals": {},
        "financial": {
            "balance": 15_29_367.60, "credit": 0.0, "equity": 15_29_367.60,
            "total_pnl": 0.0, "used_margin": 0.0, "holding_margin": 0.0,
            "free_margin": 15_29_367.60, "margin_level": "0.00%",
        },
        "total_brokerage": brokerage,
        "settlements": settlements,
        "settlement_absorbed": absorbed,
        "generated_on": "27 Dec 2026, 15:42 IST", "brand_name": "KUBER",
    }


def _cells(monkeypatch, payload) -> list[str]:
    seen: list[str] = []
    real = report_pdf_service.Paragraph

    def _spy(text, *a, **kw):
        seen.append(str(text))
        return real(text, *a, **kw)

    monkeypatch.setattr(report_pdf_service, "Paragraph", _spy)
    assert report_pdf_service.build_full_tradebook_pdf(_User(), payload)[:4] == b"%PDF"
    return seen


def _tile(cells: list[str], label: str) -> float:
    for c in cells:
        if f"<b>{label}</b>" in c:
            m = re.search(r"size='10'>\s*(?:\u20b9|Rs\.?)?\s*([-\d,\.]+)", c)
            assert m, f"no value in {label!r}: {c}"
            return float(m.group(1).replace(",", ""))
    raise AssertionError(f"no Financial Standings tile labelled {label!r}")


_WEEK_CLOSES = [
    {"time": "22-Dec", "brokerage": 2_22_883.07, "total_pnl": 11_67_276.00},
]
_WEEK_SETTLE = [
    {"time": "21-Dec 16:31", "kind": "House paid", "script": "XAUUSD",
     "ticket_id": "0706efcc", "amount": 13_359.92},
    {"time": "22-Dec 16:06", "kind": "House paid", "script": "BTCUSD",
     "ticket_id": "52c8f63d", "amount": 67_789.24},
]


# ── the helper ───────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_writeoffs_are_summed_and_dues_are_listed_but_not_charged_to_the_house():
    rows, absorbed = await settlement_rows([
        _Tx("SETTLEMENT_WRITEOFF", "-67789.24"),
        _Tx("SETTLEMENT_OUTSTANDING_BOOKED", "-16475.00"),
        _Tx("PNL", "-14140.76"),
    ])
    assert [r["kind"] for r in rows] == ["House paid", "Carried as dues"]
    # The dues row is the client's debt, not money the house is out of pocket.
    assert absorbed == 67_789.24


@pytest.mark.asyncio
async def test_a_phantom_the_house_never_ate_is_netted_off():
    """A close-ordering phantom is booked while a sibling still holds the
    covering margin, then reversed the moment that margin frees. The house
    was never out of pocket, so it must not be reported as absorbed."""
    rows, absorbed = await settlement_rows([
        _Tx("SETTLEMENT_WRITEOFF", "-10000.00"),
        _Tx("SETTLEMENT_OUTSTANDING_RECOVERY", "4000.00", ref_type="CLOSE"),
    ])
    assert absorbed == 6_000.00
    # Netted or not, the client still sees both lines.
    assert [r["kind"] for r in rows] == ["House paid", "Recovered"]


@pytest.mark.asyncio
async def test_money_collected_back_later_does_not_erase_the_shortfall():
    """The bug this pins cost a real client's report its reconciliation.

    A MANUAL recovery is money collected back afterwards; the house DID
    absorb it at the time. Netting it off cut the shortfall out of whichever
    period the recovery happened to land in, so `Settlement (house paid)`
    printed 0.00 beside four write-off rows and `Net Realized` stopped
    matching the balance movement the client checks it against.
    """
    rows, absorbed = await settlement_rows([
        _Tx("SETTLEMENT_WRITEOFF", "-84935.67"),
        _Tx("SETTLEMENT_OUTSTANDING_RECOVERY", "84935.67", ref_type="MANUAL"),
    ])
    assert absorbed == 84_935.67
    assert [r["kind"] for r in rows] == ["House paid", "Recovered"]


@pytest.mark.asyncio
async def test_a_phantom_booked_before_the_window_cannot_go_negative():
    """Its write-off sits in an earlier period, only the reversal is here.
    A negative "house paid" on a client's statement is nonsense."""
    _, absorbed = await settlement_rows([
        _Tx("SETTLEMENT_OUTSTANDING_RECOVERY", "4000.00", ref_type="CLOSE"),
    ])
    assert absorbed == 0.0


@pytest.mark.asyncio
async def test_the_script_lookup_queries_by_objectid_not_string(monkeypatch):
    """`reference_id` is a str; `Order._id` is an ObjectId.

    Passing the raw string matches nothing and every Script cell renders
    blank, with no error anywhere to say so.
    """
    oid = ObjectId()
    captured = {}

    class _Res:
        async def to_list(self):
            return []

    monkeypatch.setattr(order_mod.Order, "find",
                        classmethod(lambda cls, q: captured.update(q) or _Res()))

    tx = _Tx("SETTLEMENT_WRITEOFF", "-100.00", ref=str(oid))
    tx.reference_type = "ORDER"
    await settlement_rows([tx])

    sent = captured["_id"]["$in"]
    assert sent == [oid], f"queried with {type(sent[0]).__name__}, not ObjectId"


@pytest.mark.asyncio
async def test_a_malformed_reference_is_skipped_not_fatal(monkeypatch):
    """A legacy row whose reference is not an id must not break the download."""
    tx = _Tx("SETTLEMENT_WRITEOFF", "-100.00", ref="MANUAL-MIGRATION")
    tx.reference_type = "ORDER"
    rows, absorbed = await settlement_rows([tx])
    assert absorbed == 100.00
    assert rows[0]["script"] == ""


@pytest.mark.asyncio
async def test_a_clean_account_produces_nothing():
    assert await settlement_rows([_Tx("PNL", "500"), _Tx("CHARGES", "-10")]) == ([], 0.0)


# ── the rendered statement ───────────────────────────────────────────
def test_the_shortfall_is_named_in_the_statement(monkeypatch):
    cells = _cells(monkeypatch, _payload(_WEEK_CLOSES, _WEEK_SETTLE, 81_149.16))
    joined = "\n".join(cells)
    assert "Short Margin" in joined
    assert "never goes negative" in joined, (
        "the client's first question was whether the balance went minus; the "
        "statement has to answer it on the page"
    )
    assert _tile(cells, "Settlement (house paid)") == 81_149.16


def test_net_realized_is_gross_minus_brokerage(monkeypatch):
    cells = _cells(monkeypatch, _payload(_WEEK_CLOSES, [], 0.0))
    gross, brok = _tile(cells, "Realized PnL"), _tile(cells, "Brokerage Paid")
    assert gross == 11_67_276.00
    assert brok == 2_22_883.07
    assert _tile(cells, "Net Realized") == round(gross - brok, 2)


def test_net_realized_is_the_balance_movement_the_client_can_check(monkeypatch):
    """The sum a client does by hand: closing balance minus what they funded.

    This is the figure reported everywhere now, so it has to be the one that
    reconciles, or the report reads as invented all over again.
    """
    cells = _cells(monkeypatch, _payload(_WEEK_CLOSES, _WEEK_SETTLE, 84_935.67))
    # gross 11,67,276.00 + shortfall 84,935.67 = what the wallet was credited
    assert _tile(cells, "Realized PnL") == 12_52_211.67
    assert _tile(cells, "Net Realized") == 10_29_328.60


def test_actual_pnl_takes_the_uncollected_part_back_out(monkeypatch):
    """`Net Realized` says what the money did; `Actual PnL` says what the
    client truly earned. The gap between them is the settlement, exactly."""
    cells = _cells(monkeypatch, _payload(_WEEK_CLOSES, _WEEK_SETTLE, 84_935.67))
    net = _tile(cells, "Net Realized")
    settle = _tile(cells, "Settlement (house paid)")
    assert _tile(cells, "Actual PnL") == round(net - settle, 2)
    assert _tile(cells, "Actual PnL") == 9_44_392.93


def test_with_no_shortfall_the_two_pnl_figures_agree(monkeypatch):
    """A clean week must not show two different numbers for the same thing."""
    cells = _cells(monkeypatch, _payload(_WEEK_CLOSES, [], 0.0))
    assert _tile(cells, "Actual PnL") == _tile(cells, "Net Realized")


def test_holding_margin_is_gone(monkeypatch):
    """It printed `Used Margin` a second time under a different name."""
    joined = "\n".join(_cells(monkeypatch, _payload(_WEEK_CLOSES, [], 0.0)))
    assert "<b>Holding Margin</b>" not in joined


def test_a_clean_account_gets_no_settlement_section(monkeypatch):
    joined = "\n".join(_cells(monkeypatch, _payload(_WEEK_CLOSES, [], 0.0)))
    assert "Short Margin" not in joined
    assert "never goes negative" not in joined


def test_every_settled_trade_is_listed_by_script(monkeypatch):
    joined = "\n".join(_cells(monkeypatch, _payload(_WEEK_CLOSES, _WEEK_SETTLE, 81_149.16)))
    for frag in ("BTCUSD", "XAUUSD", "67,789.24", "13,359.92", "Absorbed by house"):
        assert frag in joined, f"{frag!r} missing from the settlement section"


# ── the remark on the trade row itself ───────────────────────────────
def _close_row(time: str, script: str, comment: str = "") -> dict:
    return {"time": time, "type": "Close", "script": script,
            "brokerage": 0.0, "total_pnl": -1000.0, "comment": comment}


def _settle(at: datetime, script: str) -> dict:
    return {"time": at.strftime("%Y-%m-%d %H:%M:%S"), "_at": at,
            "kind": "House paid", "script": script,
            "ticket_id": "x", "amount": 100.0}


def test_every_leg_of_a_short_margin_close_is_remarked():
    """The 22-Dec close split into three FIFO legs against one settlement."""
    rows = [_close_row("2026-12-22 10:36:56", "BTCUSD") for _ in range(3)]
    n = mark_settled_rows(rows, [_settle(datetime(2026, 12, 22, 10, 36, 57), "BTCUSD")])
    assert n == 3
    assert all(r["comment"] == SETTLED_REMARK for r in rows)


def test_an_unrelated_trade_at_the_same_moment_is_not_remarked():
    """The time window is wide; the script is what keeps it honest."""
    rows = [_close_row("2026-12-22 10:36:56", "XAUUSD")]
    assert mark_settled_rows(rows, [_settle(datetime(2026, 12, 22, 10, 36, 57), "BTCUSD")]) == 0
    assert rows[0]["comment"] == ""


def test_the_same_script_hours_later_is_not_remarked():
    rows = [_close_row("2026-12-22 14:36:56", "BTCUSD")]
    assert mark_settled_rows(rows, [_settle(datetime(2026, 12, 22, 10, 36, 57), "BTCUSD")]) == 0


def test_an_existing_remark_is_not_overwritten():
    """`Weekly settlement` is a different thing and must survive."""
    rows = [_close_row("2026-12-22 10:36:56", "BTCUSD", "Weekly settlement")]
    mark_settled_rows(rows, [_settle(datetime(2026, 12, 22, 10, 36, 57), "BTCUSD")])
    assert rows[0]["comment"] == "Weekly settlement"


def test_money_rows_are_left_alone():
    rows = [{"time": "2026-12-22 10:36:56", "type": "Money", "script": "",
             "brokerage": 0.0, "total_pnl": 0, "comment": ""}]
    assert mark_settled_rows(rows, [_settle(datetime(2026, 12, 22, 10, 36, 57), "")]) == 0


def test_nothing_to_match_is_a_cheap_no_op():
    rows = [_close_row("2026-12-22 10:36:56", "BTCUSD")]
    assert mark_settled_rows(rows, []) == 0
    assert rows[0]["comment"] == ""


def test_the_remark_reaches_the_printed_statement(monkeypatch):
    """A Remark column exists and carries the row's comment through."""
    closed = [{"time": "2026-12-22 10:36:56", "type": "Close", "script": "BTCUSD",
               "brokerage": 455.29, "total_pnl": -27_341.00,
               "comment": SETTLED_REMARK}]
    joined = "\n".join(_cells(monkeypatch, _payload(closed, _WEEK_SETTLE, 84_935.67)))
    assert "Remark" in joined
    assert SETTLED_REMARK in joined


# ── the web Closed tab (user + admin read the same rows) ─────────────
def _blotter(monkeypatch, txs, symbol="BTCUSD"):
    """Wire both lookups `mark_settled_blotter` makes, and capture its query."""
    captured: dict = {}

    class _Res:
        def __init__(self, items):
            self._items = items

        async def to_list(self):
            return self._items

    class _Order:
        def __init__(self, oid):
            self.id = oid
            self.instrument = type("I", (), {"symbol": symbol})()

    monkeypatch.setattr(
        tx_mod.WalletTransaction, "find",
        classmethod(lambda cls, q: captured.update(q) or _Res(txs)),
    )
    monkeypatch.setattr(
        order_mod.Order, "find",
        classmethod(lambda cls, q: _Res([_Order(o) for o in q["_id"]["$in"]])),
    )
    return captured


def _leg(symbol, when, rid="x"):
    return {"id": rid, "symbol": symbol, "closed_at": when.isoformat(),
            "status": "CLOSED", "realized_pnl": "-27341.00"}


@pytest.mark.asyncio
async def test_every_leg_shows_settled_on_the_closed_tab(monkeypatch):
    """The 22-Dec close: one order, three FIFO legs, one settlement row.

    This is the surface the client and the desk actually open — the PDF
    carried the remark first and the tab did not, which is the worst split,
    because the argument happens on the screen.
    """
    close = datetime(2026, 12, 22, 10, 36, 56, tzinfo=UTC)
    ledger = close.replace(second=57)
    _blotter(monkeypatch, [
        _Tx("SETTLEMENT_WRITEOFF", "-67789.24", when=ledger,
            ref=str(ObjectId()), ref_type="ORDER"),
    ])
    rows = [_leg("BTCUSD", close, f"leg{i}") for i in range(3)]

    marked = await mark_settled_blotter(str(ObjectId()), rows)

    assert marked == 3
    assert all(r["settled"] for r in rows)


@pytest.mark.asyncio
async def test_another_script_closing_in_the_same_second_is_untouched(monkeypatch):
    close = datetime(2026, 12, 22, 10, 36, 56, tzinfo=UTC)
    _blotter(monkeypatch, [
        _Tx("SETTLEMENT_WRITEOFF", "-67789.24", when=close.replace(second=57),
            ref=str(ObjectId()), ref_type="ORDER"),
    ], symbol="BTCUSD")
    rows = [_leg("BTCUSD", close), _leg("NIFTY", close, "other")]

    await mark_settled_blotter(str(ObjectId()), rows)

    assert rows[0]["settled"] is True
    assert "settled" not in rows[1]


@pytest.mark.asyncio
async def test_a_clean_page_is_not_marked(monkeypatch):
    close = datetime(2026, 12, 22, 10, 36, 56, tzinfo=UTC)
    _blotter(monkeypatch, [])
    rows = [_leg("BTCUSD", close)]
    assert await mark_settled_blotter(str(ObjectId()), rows) == 0
    assert "settled" not in rows[0]


@pytest.mark.asyncio
async def test_the_query_is_bounded_to_the_page_not_the_whole_ledger(monkeypatch):
    """Paging a long history must not drag every settlement row along."""
    first = datetime(2026, 12, 21, 11, 1, 26, tzinfo=UTC)
    last = datetime(2026, 12, 22, 10, 36, 56, tzinfo=UTC)
    captured = _blotter(monkeypatch, [])

    await mark_settled_blotter(str(ObjectId()), [_leg("BTCUSD", first), _leg("BTCUSD", last)])

    span = captured["created_at"]
    assert span["$gte"] < first.replace(tzinfo=None)
    assert span["$lte"] > last.replace(tzinfo=None)
    assert (span["$lte"] - span["$gte"]).days == 0, "widened past the page"


@pytest.mark.asyncio
async def test_an_empty_page_costs_no_query(monkeypatch):
    def _boom(cls, q):
        raise AssertionError("queried the ledger for an empty page")

    monkeypatch.setattr(tx_mod.WalletTransaction, "find", classmethod(_boom))
    assert await mark_settled_blotter(str(ObjectId()), []) == 0

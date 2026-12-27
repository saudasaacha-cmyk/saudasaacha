"""The trade book's Financial Standings box must not call floating P&L "Total".

A client with a flat book saw `Total PnL Rs 0.00` under thirteen pages of
closed trades and Rs 2.2 lakh of brokerage, and read it as a broken report.
The number was right -- it is the FLOATING P&L of still-open positions, and
the book was flat -- but the label was not. These tests pin the label and,
more importantly, pin the new `Realized PnL` row to the SAME total already
printed in the Closed Transactions table, so the two can never drift apart
the way the Users-list and dashboard weekly figures did (commit b60f895).
"""

import re

import pytest

from app.services import report_pdf_service


class _User:
    user_code = "CL02250047"
    full_name = "Shri Ganesh"
    email = "x@example.com"
    phone = None


def _payload(closed, financial):
    return {
        "closed_transactions": closed,
        "opened_deals": [],
        "pending_orders": [],
        "money_totals": {},
        "financial": financial,
        "total_brokerage": 2_22_883.07,
        "generated_on": "27 Dec 2026, 15:42 IST",
        "brand_name": "KUBER",
    }


def _render_cells(monkeypatch, payload) -> list[str]:
    """Build the PDF, capturing the text of every Paragraph it lays out."""
    seen: list[str] = []
    real = report_pdf_service.Paragraph

    def _spy(text, *a, **kw):
        seen.append(str(text))
        return real(text, *a, **kw)

    monkeypatch.setattr(report_pdf_service, "Paragraph", _spy)
    out = report_pdf_service.build_full_tradebook_pdf(_User(), payload)
    assert out[:4] == b"%PDF"
    return seen


def _standings(cells: list[str], label: str) -> str:
    """The value rendered in the Financial Standings cell titled `label`."""
    for c in cells:
        if f"<b>{label}</b>" in c:
            m = re.search(r"size='10'>\s*(?:\u20b9|Rs\.?)?\s*([-\d,\.]+)", c)
            assert m, f"no value parsed out of {label!r} cell: {c}"
            return m.group(1).replace(",", "")
    raise AssertionError(f"no Financial Standings cell labelled {label!r}")


_FLAT_BOOK = {
    "balance": 15_29_367.60, "credit": 0.0, "equity": 15_29_367.60,
    "total_pnl": 0.0, "used_margin": 0.0, "holding_margin": 0.0,
    "free_margin": 15_29_367.60, "margin_level": "0.00%",
}


def test_the_flat_book_reports_open_pnl_zero_but_realised_profit_intact(monkeypatch):
    """The 27-Dec report: no open deals, but 9.4 lakh realised in the period."""
    closed = [
        {"time": "a", "brokerage": 1_000.0, "total_pnl": 6_00_000.00},
        {"time": "b", "brokerage": 500.0, "total_pnl": 3_44_431.93},
    ]
    cells = _render_cells(monkeypatch, _payload(closed, _FLAT_BOOK))

    # Floating P&L really is zero -- the book is flat. That part was never wrong.
    assert _standings(cells, "Open PnL") == "0.00"
    # ...and the period's realised profit is now visible in the same box,
    # which is the number the operator went looking for and could not find.
    assert _standings(cells, "Realized PnL") == "944431.93"


def test_realised_row_equals_the_closed_table_total(monkeypatch):
    """The two printed totals come from one variable and cannot disagree."""
    closed = [
        {"time": "a", "brokerage": 10.0, "total_pnl": 1_234.50},
        {"time": "b", "brokerage": 10.0, "total_pnl": -2_000.25},
        {"time": "c", "brokerage": 10.0, "total_pnl": 765.75},
    ]
    cells = _render_cells(monkeypatch, _payload(closed, _FLAT_BOOK))
    assert _standings(cells, "Realized PnL") == "0.00"  # 1234.50 - 2000.25 + 765.75


def test_a_loss_making_period_is_not_shown_as_a_profit(monkeypatch):
    cells = _render_cells(
        monkeypatch,
        _payload([{"time": "a", "brokerage": 0.0, "total_pnl": -84_935.67}], _FLAT_BOOK),
    )
    assert _standings(cells, "Realized PnL") == "-84935.67"


def test_the_misleading_total_pnl_label_is_gone_from_the_standings(monkeypatch):
    """`Total PnL` survives as a COLUMN HEADER; it must not title a standings cell."""
    cells = _render_cells(monkeypatch, _payload([], _FLAT_BOOK))
    assert not [c for c in cells if "<b>Total PnL</b>" in c], (
        "the floating-P&L cell is titled 'Total PnL' again -- that is the label "
        "that made a flat book look like a broken report"
    )


def test_open_pnl_still_shows_floating_profit_when_the_book_is_not_flat(monkeypatch):
    """Renaming the row must not stop it reporting."""
    live = dict(_FLAT_BOOK, total_pnl=12_500.25, used_margin=50_000.0)
    cells = _render_cells(monkeypatch, _payload([], live))
    assert _standings(cells, "Open PnL") == "12500.25"
    assert _standings(cells, "Realized PnL") == "0.00"  # nothing closed in period


@pytest.mark.parametrize("label", ["Balance", "Equity", "Used Margin", "Brokerage Paid"])
def test_the_other_standings_rows_are_untouched(monkeypatch, label):
    cells = _render_cells(monkeypatch, _payload([], _FLAT_BOOK))
    assert _standings(cells, label)

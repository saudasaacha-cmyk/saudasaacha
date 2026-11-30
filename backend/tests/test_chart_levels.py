"""Checks for the chart-lines Excel round-trip.

The parser is the part worth pinning: a colour that silently falls through to
something invalid reaches TradingView as a black or invisible line with no
error anywhere, and a price column read at the wrong offset would attach a
level to the wrong colour.

    pytest -q backend/tests/test_chart_levels.py
"""

from __future__ import annotations

import inspect
from decimal import Decimal

import pytest
from bson import Decimal128

from app.models.chart_level import ChartLevelEntry
from app.services.chart_level_service import (
    DEFAULT_COLORS,
    DEFAULT_LEVELS,
    FIXED_HEADERS,
    _column_map,
    _format_decimals,
    _legacy_entries,
    _line_entries,
    _new_layout,
    _parse_price,
    _price_text,
    _round_like_tick,
    import_workbook,
    normalize_color,
    normalize_trend,
    to_dict,
)


def test_hex_colors_pass_through_uppercased():
    assert normalize_color("#e31e24", "#000000") == "#E31E24"
    assert normalize_color("#FFF", "#000000") == "#FFF"
    # Bare hex, no leading '#': the operator typed it out of a colour picker.
    assert normalize_color("16A34A", "#000000") == "#16A34A"


def test_color_names_map():
    assert normalize_color("red", "#000000") == "#E31E24"
    assert normalize_color("  Green ", "#000000") == "#16A34A"
    assert normalize_color("BLUE", "#000000") == "#2563EB"


def test_unknown_and_blank_fall_back():
    # Never pass an unrecognised value through — an invalid CSS colour draws a
    # black/invisible line and looks like the feature is broken.
    assert normalize_color("chartreuse-ish", "#123456") == "#123456"
    assert normalize_color("", "#123456") == "#123456"
    assert normalize_color(None, "#123456") == "#123456"
    assert normalize_color("#12345", "#123456") == "#123456"  # 5 digits


def test_header_layout():
    """Token, Symbol, Segment, Trend — then the line columns."""
    assert FIXED_HEADERS == ["Token", "Symbol", "Segment", "Trend"]


def test_default_colors_are_distinct():
    """A sheet filled in without touching the colour row must still give
    lines that can be told apart."""
    assert len(DEFAULT_COLORS) == DEFAULT_LEVELS
    assert len(set(DEFAULT_COLORS)) == DEFAULT_LEVELS


def test_trend_words_operators_actually_type():
    assert normalize_trend("down") == "Downtrend"
    assert normalize_trend("  DOWNTREND ") == "Downtrend"
    assert normalize_trend("Bullish") == "Uptrend"
    assert normalize_trend("side ways") == "Sideways"
    # Unknown is dropped, never stored — the chart chip can't read as garbage.
    assert normalize_trend("dwn") is None
    assert normalize_trend("") is None
    assert normalize_trend(None) is None


# ── the current layout: colour and label set ONCE at the top ─────────
def _sheet(lines=("Line 1", "Line 2", "Line N")):
    """Header + colour row + label row, exactly as the template writes them."""
    return [
        tuple(FIXED_HEADERS) + lines,
        ("Color", None, None, None, "#E31E24", "sky", "#F59E0B"),
        ("Label", None, None, None, "MF", "D1", "DN"),
        ("NATGAS", "NATGAS", "Commodities", "Downtrend", 1, 1.1, 88),
    ]


def test_new_layout_reads_one_colour_and_label_per_column():
    got = _new_layout(_sheet())
    assert got["line_cols"] == [4, 5, 6]
    # "sky" is a name, not hex — it still has to resolve.
    assert got["colors"] == ["#E31E24", "#0EA5E9", "#F59E0B"]
    assert got["labels"] == ["MF", "D1", "DN"]
    assert got["trend_idx"] == 3
    assert got["body_start"] == 3  # data starts at sheet row 4


def test_line_columns_are_positional_not_numbered():
    """'Line N' is the operator's own wording, and the numbering skips — the
    parser must key off POSITION, never the heading text."""
    got = _new_layout(_sheet(lines=("Line 1", "Line 4", "Line N")))
    assert got["line_cols"] == [4, 5, 6]
    assert got["labels"] == ["MF", "D1", "DN"]


def test_colour_and_label_rows_can_be_in_either_order():
    rows = _sheet()
    rows[1], rows[2] = rows[2], rows[1]
    got = _new_layout(rows)
    assert got["colors"] == ["#E31E24", "#0EA5E9", "#F59E0B"]
    assert got["labels"] == ["MF", "D1", "DN"]


def test_setting_rows_may_have_a_blank_token_cell():
    """The operator's own sheet leaves A2 and A3 empty rather than writing
    'Color' / 'Label' in them."""
    rows = _sheet()
    rows[1] = (None,) + rows[1][1:]
    rows[2] = (None,) + rows[2][1:]
    got = _new_layout(rows)
    assert got["body_start"] == 3
    assert got["colors"][0] == "#E31E24"


def test_unfilled_columns_fall_back_to_distinct_defaults():
    """Add a Line column and type nothing in the colour row — the line still
    has to be a different colour from its neighbours."""
    rows = [
        tuple(FIXED_HEADERS) + ("Line 1", "Line 2"),
        ("Color", None, None, None, None, None),
        ("Label", None, None, None, None, None),
    ]
    got = _new_layout(rows)
    assert got["colors"] == DEFAULT_COLORS[:2]
    assert got["labels"] == [None, None]


def test_trailing_spreadsheet_padding_is_not_a_line():
    """Numbers/Excel pad rows out to the sheet width with None. Those columns
    have no heading, no colour and no label — they are not lines."""
    rows = [
        tuple(FIXED_HEADERS) + ("Line 1", None, None),
        ("Color", None, None, None, "#E31E24", None, None),
        ("Label", None, None, None, "MF", None, None),
    ]
    assert _new_layout(rows)["line_cols"] == [4]


def test_the_current_sheet_is_not_mistaken_for_the_old_one():
    """`_column_map` returning {} is what selects the new parser — a sheet
    with no 'Price 1' column must not fall into the legacy path."""
    assert _column_map(tuple(FIXED_HEADERS) + ("Line 1", "Line 2")) == {}


def test_column_map_still_reads_the_old_four_column_sheet():
    """Sheets downloaded before the reorder had Price / Color / Label and only
    four levels. An operator re-uploading one must not have every price land
    in the label."""
    old = ["Token", "Symbol", "Segment"]
    for i in range(1, 5):
        old += [f"Price {i}", f"Color {i}", f"Label {i}"]
    cols = _column_map(tuple(old))
    assert len(cols) == 4
    assert cols[0] == {"price": 3, "color": 4, "label": 5}
    assert cols[3]["price"] == 12


def test_column_map_ignores_a_sheet_that_is_not_ours():
    assert _column_map(("Name", "Qty", "Rate")) == {}
    # A colour column with no matching price is not a level.
    assert _column_map(("Token", "Colour 1")) == {}


def test_price_is_trimmed_to_the_tick_precision_not_snapped_to_a_tick():
    """Excel hands back a formula's cached float, so 4249.17 arrives as
    4249.17065447777. Trim the tail — but never move the operator's price to
    the nearest tick multiple."""
    assert _round_like_tick(Decimal("4249.17065447777"), Decimal("0.05")) == Decimal("4249.17")
    assert _round_like_tick(Decimal("65.69661920027963"), Decimal("0.01")) == Decimal("65.7")
    # Crypto keeps its precision.
    assert _round_like_tick(
        Decimal("0.000012345678901"), Decimal("0.00000001")
    ) == Decimal("0.00001235")
    # Whole numbers stay whole (normalize() would give 1E+2).
    assert str(_round_like_tick(Decimal("100.00"), Decimal("0.05"))) == "100"
    # No tick on the instrument: fall back to paise.
    assert _round_like_tick(Decimal("1253.4567"), None) == Decimal("1253.46")


# ── one row for every expiry of the same underlying ──────────────────
from datetime import UTC, datetime, timedelta  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from app.services.chart_level_service import (  # noqa: E402
    _nearest_contract,
    group_by_root,
    is_root_token,
    root_display,
    root_token_for,
    symbol_root,
)


def _inst(symbol: str, exchange: str = "MCX", expiry=None):
    return SimpleNamespace(token=symbol, symbol=symbol, exchange=exchange, expiry=expiry)


def test_every_expiry_of_a_future_shares_one_root():
    assert symbol_root("GOLD26OCTFUT") == "GOLD"
    assert symbol_root("GOLD26DECFUT") == "GOLD"
    assert symbol_root("GOLD27FEBFUT") == "GOLD"
    # A different contract family is a different root.
    assert symbol_root("GOLDM26OCTFUT") == "GOLDM"
    assert symbol_root("SILVER26DECFUT") == "SILVER"
    # Punctuated underlyings survive.
    assert symbol_root("M&MFIN26OCTFUT") == "M&MFIN"


def test_options_and_cash_have_no_root():
    """A strike is part of an option's identity — 22600 CE and 23000 PE share
    an underlying but not a price range, so one set of lines across them
    would be meaningless."""
    assert symbol_root("NIFTY2691522600CE") is None
    assert symbol_root("SENSEX2691773400PE") is None
    assert symbol_root("RELIANCE") is None
    assert symbol_root("BTCUSD") is None
    assert symbol_root("MCXGOLD") is None  # placeholder, no expiry in the name


def test_root_token_is_scoped_by_exchange():
    assert root_token_for(_inst("GOLD26OCTFUT")) == "ROOT:MCX:GOLD"
    assert root_token_for(_inst("NIFTY26OCTFUT", "NFO")) == "ROOT:NFO:NIFTY"
    assert root_token_for(_inst("RELIANCE", "NSE")) is None
    assert is_root_token("ROOT:MCX:GOLD")
    assert not is_root_token("123668231")
    assert root_display("ROOT:MCX:GOLD").startswith("GOLD")


def test_group_by_root_collects_the_whole_family():
    rows = [_inst("GOLD26OCTFUT"), _inst("GOLD26DECFUT"), _inst("SILVER26DECFUT")]
    groups = group_by_root(rows)
    assert sorted(groups) == ["ROOT:MCX:GOLD", "ROOT:MCX:SILVER"]
    assert len(groups["ROOT:MCX:GOLD"]) == 2


def test_nearest_contract_is_the_front_month():
    """The root row borrows this contract's tick size and live price."""
    now = datetime.now(UTC).replace(tzinfo=None)
    past = _inst("GOLD26SEPFUT", expiry=now - timedelta(days=5))
    near = _inst("GOLD26OCTFUT", expiry=now + timedelta(days=20))
    far = _inst("GOLD27FEBFUT", expiry=now + timedelta(days=140))
    assert _nearest_contract([far, past, near]).symbol == "GOLD26OCTFUT"
    # All expired → the last one, never a crash.
    assert _nearest_contract([past]).symbol == "GOLD26SEPFUT"
    # No expiry dates at all (MCX placeholders) → still returns something.
    assert _nearest_contract([_inst("GOLD26OCTFUT")]).symbol == "GOLD26OCTFUT"
    # Some rows carry a plain `date`, others an aware datetime — both sort.
    from datetime import date, timezone

    mixed = [
        _inst("GOLD26OCTFUT", expiry=date(now.year + 1, 1, 5)),
        _inst("GOLD26DECFUT", expiry=(now + timedelta(days=2)).replace(tzinfo=timezone.utc)),
    ]
    assert _nearest_contract(mixed).symbol == "GOLD26DECFUT"


# ── What the operator SAW is what the chart must draw ────────────────
# openpyxl reads a formula's cached value, so a cell displaying 129,129 can
# arrive as 129129.4799999. Rounding that to the instrument's tick put
# 129,129.48 on the chart — two digits nobody typed. The cell's own number
# format is what Excel used to decide the display, so it decides here too.
@pytest.mark.parametrize(
    ("fmt", "places"),
    [
        ("0", 0),
        ("#,##0", 0),
        ("0.00", 2),
        ("#,##0.000", 3),
        ('"$"#,##0.00', 2),        # quoted literal must not be counted
        ('"Rs."0.00', 2),          # ...and a literal may itself contain a dot
        ('"Rs."#,##0', 0),         # which must not be read as the decimal point
        ("[$-4009]#,##0.00", 2),   # locale/currency condition is not a number
        ("0.00;[Red]-0.00", 2),    # only the positive section decides
        ("0.00_);(0.00)", 2),      # alignment padding is not a placeholder
        ("0.0%", 1),
    ],
)
def test_a_stated_format_gives_the_decimals_it_shows(fmt, places):
    assert _format_decimals(fmt) == places


@pytest.mark.parametrize("fmt", ["General", "@", "dd-mm-yyyy", None, 0, ""])
def test_a_format_that_states_nothing_defers_to_the_tick(fmt):
    """General shows the number as-is and a date or text format shows no
    price at all — none of them is a display the operator chose a precision
    in, so the instrument's tick decides instead."""
    assert _format_decimals(fmt) is None


def _priced_inst(tick="0.01"):
    """Only the two fields `_parse_price` reads. `_inst` above is a different
    stub for the root-grouping tests and takes a symbol, not a tick."""
    return SimpleNamespace(symbol="GOLD", tick_size=Decimal(tick))


def test_the_cached_value_of_a_formula_is_shown_as_the_cell_showed_it():
    """THE bug, in one line: Excel displayed 129,129 and the chart drew
    129,129.48."""
    errors: list[str] = []
    assert _parse_price(129129.4799999, _priced_inst(), 1, errors, "#,##0") == Decimal("129129")
    assert errors == []


def test_a_general_cell_still_falls_back_to_the_tick():
    """The fourteen-digit fix has to survive this change — a General cell
    states no precision, so the tick is still what stops 4249.17065447777
    reaching the chart whole."""
    errors: list[str] = []
    assert _parse_price(4249.17065447777, _priced_inst(), 1, errors, "General") == Decimal("4249.17")
    assert _parse_price(4249.17065447777, _priced_inst(), 1, errors, None) == Decimal("4249.17")
    assert errors == []


def test_a_stated_format_is_obeyed_even_when_it_is_finer_than_the_tick():
    """The operator's display wins outright. A sheet that shows three
    decimals on a two-decimal tick meant three."""
    errors: list[str] = []
    assert _parse_price(1.23456, _priced_inst("0.01"), 1, errors, "0.000") == Decimal("1.235")


def test_places_beats_the_tick_in_the_rounder_itself():
    assert _round_like_tick(Decimal("129129.4799999"), Decimal("0.01"), 0) == Decimal("129129")
    # None = "nothing said", which is the old tick path unchanged.
    assert _round_like_tick(Decimal("129129.4799999"), Decimal("0.01"), None) == Decimal("129129.48")


def test_the_import_reads_number_formats_rather_than_values_only():
    """The parser can only honour a format the reader kept. `values_only`
    throws it away, which is why this is pinned against the source."""
    src = inspect.getsource(import_workbook)
    assert "number_format" in src
    assert "values_only=True" not in src


# ── The chart draws the sheet's own number, not the tick's ───────────
# TradingView formats its axis label from the chart's price scale, which is
# the instrument's tick, so a level the sheet showed as 129,129 was drawn
# 129,129.00. The server now sends the text and the chart prints that.
@pytest.mark.parametrize(
    ("price", "decimals", "text"),
    [
        ("129129", 0, "129,129"),       # sheet said #,##0 — no decimals at all
        ("4249.1", 2, "4,249.10"),      # sheet said 0.00 — the zero is kept
        ("1.235", 3, "1.235"),
        ("129129", None, "129,129"),    # nothing stated: the tick decides
        ("4249.17065447777", None, "4,249.17"),
    ],
)
def test_the_label_text_is_the_price_as_the_cell_showed_it(price, decimals, text):
    entry = ChartLevelEntry(price=Decimal128(price), decimals=decimals)
    assert _price_text(entry, Decimal("0.01")) == text


def test_a_trailing_zero_survives_only_because_decimals_is_stored():
    """The stored Decimal is normalised, so 4249.10 comes back as 4249.1 and
    the scale alone cannot say the sheet showed two places. `decimals` is
    what carries that, which is why it is a field and not a guess."""
    entry = ChartLevelEntry(price=Decimal128("4249.1"), decimals=2)
    assert str(entry.price.to_decimal()) == "4249.1"
    assert _price_text(entry, Decimal("0.01")) == "4,249.10"


def test_the_line_still_sits_at_the_full_price_it_is_labelled_with():
    """The label is cosmetic; the geometry must not move with it. A level
    drawn at a rounded price would mark the wrong spot on the chart."""
    doc = SimpleNamespace(
        token="1", symbol="GOLD", segment="MCX_FUT", trend=None,
        levels=[ChartLevelEntry(price=Decimal128("129129"), decimals=0)],
    )
    out = to_dict(doc, Decimal("0.01"))["levels"][0]
    assert out["price"] == 129129.0
    assert out["price_text"] == "129,129"


def test_every_level_carries_a_text_so_the_chart_never_half_switches():
    """The chart turns TradingView's own label off per level, keyed on this
    field being present. A level without one would silently lose its price."""
    doc = SimpleNamespace(
        token="1", symbol="GOLD", segment="MCX_FUT", trend=None,
        levels=[
            ChartLevelEntry(price=Decimal128("129129"), decimals=0),
            ChartLevelEntry(price=Decimal128("4249.17065447777")),
        ],
    )
    for lv in to_dict(doc, Decimal("0.01"))["levels"]:
        assert isinstance(lv["price_text"], str) and lv["price_text"]


def test_the_import_path_carries_both_the_price_and_the_cells_decimals():
    """The real builder, with the formats beside the values. Everything above
    constructs entries by hand; this is the only test that proves the two
    actually travel together out of a sheet."""
    layout = _new_layout(_sheet())
    row = (
        "NATGAS", "NATGAS", "Commodities", "Downtrend",
        129129.4799999,     # cell displayed 129,129
        4249.17065447777,   # cell displayed whatever General shows
        88,                 # cell displayed 88.00
    )
    fmt_row = (None, None, None, None, "#,##0", "General", "0.00")
    errors: list[str] = []
    entries = _line_entries(row, layout, _priced_inst("0.01"), errors, fmt_row)
    assert errors == []
    assert [e.decimals for e in entries] == [0, None, 2]
    assert [_price_text(e, Decimal("0.01")) for e in entries] == [
        "129,129",
        "4,249.17",
        "88.00",
    ]


def test_the_old_sheet_layout_carries_the_cells_decimals_too():
    """The legacy parser is a live path — operators still re-upload sheets
    downloaded before the reorder — and it builds its entries separately. A
    fix applied to only one of the two builders leaves half the uploads
    still showing digits nobody typed."""
    old = ["Token", "Symbol", "Segment"]
    for i in range(1, 3):
        old += [f"Price {i}", f"Color {i}", f"Label {i}"]
    cols = _column_map(tuple(old))
    row = ("NATGAS", "NATGAS", "Commodities",
           129129.4799999, "#E31E24", "MF",
           4249.17065447777, "sky", "D1")
    fmt_row = (None, None, None, "#,##0", None, None, "General", None, None)
    errors: list[str] = []
    entries = _legacy_entries(row, cols, _priced_inst("0.01"), errors, fmt_row)
    assert errors == []
    assert [e.decimals for e in entries] == [0, None]
    assert [_price_text(e, Decimal("0.01")) for e in entries] == ["129,129", "4,249.17"]

"""A close-ordering phantom must land in the cash P&L, not in the shortfall.

An account closed Rs 10,00,000.00 of loss across one settlement window. Two
of those closes could not be debited at the instant they settled, because a
sibling position still held the covering margin, so each was booked as a
WRITEOFF and netted back minutes later as a `reference_type=CLOSE` recovery
once that margin freed. Those recoveries DO move cash. The ledger counted
them as neither P&L nor a credit against the shortfall, so the same
Rs 69,218.62 went missing from the P&L total (leaving 9,30,781.38) and stayed
double-counted in the settlement card (73,234.58 instead of 4,015.96). The
figure read off the screen was 69k short of the money that actually left the
wallet.

Pins `P&L + settlement = balance movement`, the identity
`tradebook_builder.settlement_rows` and
`accounts_dashboard_service._written_off_in_window` already hold to.
"""

from decimal import Decimal

import pytest
from bson import Decimal128

import app.api.v1.user.ledger as ledger_mod
from app.api.v1.user.ledger import _window_totals


class _Cursor:
    """Stands in for the Beanie aggregation cursor, so no database is touched."""

    def __init__(self, rows):
        self._rows = rows

    async def to_list(self):
        return self._rows


def _grouped(*triples):
    return [
        {"_id": {"t": kind, "r": ref}, "amount": Decimal128(str(amount))}
        for kind, ref, amount in triples
    ]


@pytest.fixture
def stub(monkeypatch):
    def _install(rows):
        monkeypatch.setattr(
            ledger_mod.WalletTransaction,
            "aggregate",
            staticmethod(lambda _pipeline: _Cursor(rows)),
        )

    return _install


@pytest.mark.asyncio
async def test_phantom_recovery_completes_the_cash_view(stub):
    """The window that prompted this: 9,30,781.38 on the screen was 10,00,000 of cash."""
    stub(_grouped(
        ("PNL", "POSITION", "-789929.88"),
        ("CHARGES", "ORDER", "-140851.50"),
        ("SETTLEMENT_WRITEOFF", "POSITION", "-73234.58"),
        ("SETTLEMENT_OUTSTANDING_RECOVERY", "CLOSE", "-57085.26"),
        ("SETTLEMENT_OUTSTANDING_RECOVERY", "CLOSE", "-12133.36"),
    ))
    pnl, booked = await _window_totals("uid", None)

    assert pnl == Decimal("-1000000.00"), "cash view owes the netted phantoms"
    assert booked == Decimal("4015.96"), "only the un-netted writeoff is a shortfall"
    # The identity every surface leans on: nothing is lost and nothing is
    # counted twice between the two figures.
    assert pnl - booked == Decimal("-1004015.96")


@pytest.mark.asyncio
async def test_manual_recovery_is_left_alone(stub):
    """Money collected back later is NOT a phantom: the house did absorb it."""
    stub(_grouped(
        ("PNL", "POSITION", "-100000.00"),
        ("SETTLEMENT_WRITEOFF", "POSITION", "-80000.00"),
        ("SETTLEMENT_OUTSTANDING_RECOVERY", "MANUAL", "-84935.67"),
    ))
    pnl, booked = await _window_totals("uid", None)

    assert pnl == Decimal("-100000.00"), "a MANUAL recovery is not a trade result"
    assert booked == Decimal("80000.00"), "netting it would move the shortfall periods"


@pytest.mark.asyncio
async def test_shortfall_never_renders_negative(stub):
    """A phantom netted here whose booking fell in an earlier window."""
    stub(_grouped(
        ("PNL", "POSITION", "-5000.00"),
        ("SETTLEMENT_OUTSTANDING_RECOVERY", "CLOSE", "-9000.00"),
    ))
    pnl, booked = await _window_totals("uid", None)

    assert pnl == Decimal("-14000.00"), "the recovery still debited the wallet"
    assert booked == Decimal("0"), "clamped, not a negative 'house paid'"


@pytest.mark.asyncio
async def test_booked_due_still_counts_as_shortfall(stub):
    """Protection OFF parks the shortfall on the user as a due, not on the house."""
    stub(_grouped(("SETTLEMENT_OUTSTANDING_BOOKED", "POSITION", "-7237.16")))
    pnl, booked = await _window_totals("uid", None)

    assert pnl == Decimal("0")
    assert booked == Decimal("7237.16")

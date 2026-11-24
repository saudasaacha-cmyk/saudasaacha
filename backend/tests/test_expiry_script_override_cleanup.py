"""The expiry sweep clears dead per-contract script rows — and only those.

Nothing else ever deletes a `NettingScriptOverride`: the only paths are the
admin UI's trash icon and "Clear all shown". So a row naming one contract
(`GOLD26DECFUT`) outlives the contract forever, and a per-expiry habit grows
the table by a row a month.

The whole safety of clearing them rests on ONE property: a pattern row
(`GOLDFUT`) carries no expiry, so it can never equal a real contract symbol
and an exact-symbol delete can never reach it. A pattern row is live
configuration an admin set once and expects to keep matching whatever the
front month is — wiping one silently would be a far worse bug than the
clutter this clears. That property is what these tests pin.

    pytest -q backend/tests/test_expiry_script_override_cleanup.py
"""

from __future__ import annotations

import inspect

import pytest

from app.services.expiry_cleanup import cleanup_expired_once, parse_symbol_expiry

# Every shape the Script tab can produce for a derivative segment: the
# underlying picker writes `<UND>FUT`, and the option picker `<UND>CE` /
# `<UND>PE`. These are the rows that must survive the sweep.
PATTERN_SYMBOLS = [
    "GOLDFUT",
    "SILVERFUT",
    "CRUDEOILFUT",
    "NATURALGASFUT",
    "NIFTYCE",
    "NIFTYPE",
    "BANKNIFTYCE",
]

# Real contracts, as the Zerodha catalogue spells them. These are the rows
# that SHOULD go once the contract is gone.
CONTRACT_SYMBOLS = [
    "GOLD26DECFUT",
    "GOLDM26DECFUT",
    "SILVERM26NOVFUT",
    "NATURALGAS26NOVFUT",
    "GOLD26NOV133000CE",
]


@pytest.mark.parametrize("sym", PATTERN_SYMBOLS)
def test_a_pattern_row_carries_no_expiry(sym):
    """So it is structurally incapable of matching an expired contract."""
    assert parse_symbol_expiry(sym) is None


@pytest.mark.parametrize("sym", CONTRACT_SYMBOLS)
def test_a_real_contract_carries_one(sym):
    """The other half of the same property — if contracts stopped parsing,
    the sweep would quietly clear nothing and the rows would pile up again."""
    assert parse_symbol_expiry(sym) is not None


def test_no_pattern_row_collides_with_any_contract_symbol():
    """The delete is `symbol IN (expired contract symbols)`. This is that
    membership test, stated directly: whatever expires, no pattern row is in
    the set."""
    expired = set(CONTRACT_SYMBOLS)
    for sym in PATTERN_SYMBOLS:
        assert sym not in expired


def test_a_pattern_is_not_merely_a_prefix_away_from_a_contract():
    """Guards the shape of the match, not just today's data. `GOLDFUT` IS a
    prefix-ish relative of `GOLD26DECFUT` — which is exactly why the resolver
    pairs them — so a delete written as a prefix or regex instead of an exact
    `$in` would take the pattern row out with the contract."""
    underlying, pattern, contract = "GOLD", "GOLDFUT", "GOLD26DECFUT"
    # Both grow from the same underlying — that is the trap a loose match
    # falls into.
    assert pattern.startswith(underlying)
    assert contract.startswith(underlying)
    # Neither is a prefix of the other, which is what lets an exact match
    # separate them where a prefix one could not.
    assert not contract.startswith(pattern)
    assert not pattern.startswith(contract)
    assert pattern != contract


# ── the sweep actually does it, and does it exactly ──────────────────
def test_the_sweep_deletes_script_overrides_by_exact_symbol():
    """Asserted against the source because the delete sits inline in a long
    async sweep between a Mongo write and a Zerodha call. What matters is the
    SHAPE of the filter: an exact `$in` on `symbol`, never a regex or prefix."""
    src = inspect.getsource(cleanup_expired_once)
    assert "NettingScriptOverride" in src
    assert '{"symbol": {"$in": [s.upper() for s in expired_symbols]}}' in src
    # Scoped to this step: the sweep legitimately regex-matches `segment`
    # elsewhere to pick out F&O rows. What must never be regex-matched is the
    # symbol a script override is keyed on.
    assert "$regex" not in src[src.index("NettingScriptOverride") :]


def test_the_sweep_wipes_the_resolved_settings_cache_after_deleting():
    """Resolved settings are cached per (user, segment, symbol). Without the
    wipe a deleted row keeps resolving until the TTL lapses, so the cleanup
    would look done and not be."""
    src = inspect.getsource(cleanup_expired_once)
    assert "_wipe_eff_cache_debounced" in src


def test_the_sweep_reports_what_it_removed():
    """This deletes configuration somebody typed. A silent count is not
    enough to answer 'where did my row go' a week later."""
    src = inspect.getsource(cleanup_expired_once)
    assert '"script_overrides_removed": script_rows_removed' in src
    assert '"script_overrides": script_rows_removed' in src


def test_a_failed_delete_cannot_abort_the_rest_of_the_sweep():
    """Settling positions and clearing watchlists matter more than tidying a
    config table; this step must never be the reason they are skipped."""
    src = inspect.getsource(cleanup_expired_once)
    deleted_at = src.index("NettingScriptOverride")
    tail = src[deleted_at:]
    assert "except Exception:" in tail
    assert "expiry_cleanup_script_override_delete_failed" in tail

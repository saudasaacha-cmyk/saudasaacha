"""A payment reference may be claimed once.

A deposit is credited on a reference nobody verifies — the UTR is typed in,
and the crypto tx hash is free text with no on-chain check anywhere in the
codebase. The index is therefore the only thing standing between "the admin
approved this reference" and "the admin approved this reference four times".

The trap this file exists to hold: every one of the 188 rows in production
carries `utr_number` and `crypto_tx_hash` as an EXPLICIT null, and a sparse
index skips only a MISSING field — an explicit null is indexed. unique+sparse
would therefore have rejected the second row ever written. It has to be a
PARTIAL index on {$type: "string"}.

    pytest -q backend/tests/test_deposit_reference_unique.py
"""

from __future__ import annotations

from app.models.transaction import DepositRequest

REF_FIELDS = ("utr_number", "crypto_tx_hash")


def _index_for(field: str):
    for ix in DepositRequest.Settings.indexes:
        doc = ix.document
        if list(dict(doc["key"]).keys()) == [field]:
            return doc
    raise AssertionError(f"no index declared on {field}")


def test_both_payment_references_are_unique():
    for f in REF_FIELDS:
        assert _index_for(f).get("unique") is True, f"{f} must be unique"


def test_they_are_partial_not_sparse():
    """sparse would index the explicit nulls and reject the second deposit
    ever created. This is the bug that would have taken deposits down."""
    for f in REF_FIELDS:
        doc = _index_for(f)
        assert not doc.get("sparse"), f"{f}: sparse indexes an explicit null — use partial"
        assert doc.get("partialFilterExpression") == {f: {"$type": "string"}}, (
            f"{f}: the filter must exclude nulls by type, not by presence"
        )


def test_a_blank_reference_is_stored_as_null_not_empty_string():
    """"" is a string, so two blank references would collide on the unique
    index and the second deposit would be refused. The route normalises."""
    import inspect

    from app.api.v1.user import wallet

    src = inspect.getsource(wallet.create_deposit)
    assert '(payload.utr_number or "").strip() or None' in src
    assert '(payload.crypto_tx_hash or "").strip() or None' in src


def test_a_reused_reference_is_refused_with_a_clear_message():
    import inspect

    from app.api.v1.user import wallet

    src = inspect.getsource(wallet.create_deposit)
    assert "DuplicateKeyError" in src, "a reused reference must not surface as a 500"
    assert "already been submitted" in src

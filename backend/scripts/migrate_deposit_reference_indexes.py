"""Run once per environment: python -m scripts.migrate_deposit_reference_indexes --apply

One payment reference, one credit. Drop the old non-unique utr index and
build unique PARTIAL indexes on the deposit payment references.

partial, not sparse: every row carries utr_number/crypto_tx_hash as an
explicit null (188 of them), and a sparse index skips only MISSING fields —
an explicit null IS indexed, so unique+sparse would reject the second row
instantly. {$type: "string"} indexes only rows that actually carry a
reference.
"""
import asyncio
import sys

from motor.motor_asyncio import AsyncIOMotorClient

from app.core.config import settings

APPLY = "--apply" in sys.argv

SPECS = [
    ("utr_number", "utr_number_1"),
    ("crypto_tx_hash", "crypto_tx_hash_1"),
]

async def main():
    c = AsyncIOMotorClient(settings.MONGODB_URL)
    db = c[settings.MONGODB_DB_NAME]
    col = db.deposit_requests

    for field, _name in SPECS:
        dups = await col.aggregate([
            {"$match": {field: {"$type": "string"}}},
            {"$group": {"_id": f"${field}", "n": {"$sum": 1}}},
            {"$match": {"n": {"$gt": 1}}},
        ]).to_list(length=100)
        if dups:
            print(f"!! REFUSED: {field} already has duplicates — fix the data first:")
            for d in dups[:10]:
                print("   ", d)
            return 1

    before = await col.index_information()
    print("before:", sorted(before))
    if not APPLY:
        for field, name in SPECS:
            print(f"  would ensure {name}: unique on {field} where it is a string"
                  f"{'  (dropping the old non-unique one first)' if name in before else ''}")
        print("\nDRY RUN — nothing written. Re-run with --apply.")
        return 0

    for field, name in SPECS:
        existing = before.get(name)
        if existing and not existing.get("unique"):
            await col.drop_index(name)
            print(f"  dropped old {name}")
        await col.create_index(
            [(field, 1)], name=name, unique=True,
            partialFilterExpression={field: {"$type": "string"}},
        )
        print(f"  created {name} (unique, partial on $type:string)")

    after = await col.index_information()
    print("\nafter:")
    for n, s in after.items():
        print(f"   {n:24} key={s.get('key')} unique={s.get('unique')}")
        if s.get("partialFilterExpression"):
            print(f"   {'':24} partial={s['partialFilterExpression']}")
    return 0

raise SystemExit(asyncio.run(main()))

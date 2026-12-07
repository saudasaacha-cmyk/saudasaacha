"""IST-aware time helpers and market-hours predicates."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.core.config import settings

IST: ZoneInfo = ZoneInfo(settings.DEFAULT_TIMEZONE)
UTC: timezone = timezone.utc


def now_utc() -> datetime:
    return datetime.now(UTC)


def now_ist() -> datetime:
    return datetime.now(IST)


def to_ist(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(IST)


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(UTC)


def parse_hhmm(value: str) -> time:
    h, m = value.split(":", 1)
    return time(int(h), int(m))


def market_open_time() -> time:
    return parse_hhmm(settings.MARKET_OPEN_TIME)


def market_close_time() -> time:
    return parse_hhmm(settings.MARKET_CLOSE_TIME)


# ── Special (muhurat) sessions ───────────────────────────────────────
# A date the Indian exchanges open for a SHORT window on a day they would
# otherwise be shut — Diwali muhurat trading falls on a Sunday. Every
# market-hours gate short-circuits on `is_weekend()` before it looks at any
# calendar, so without an override the session is rejected outright.
#
# The window REPLACES the normal hours for that date: inside it the Indian
# segments are open, outside it they are closed, whatever the weekday or the
# usual bell would say. Forex (24×5) and crypto (24×7) are untouched.
MUHURAT_SESSIONS: dict[date, tuple[time, time]] = {
    # Diwali Muhurat 2026 — Sunday. Close extended 15:30 → 15:40 by the
    # operator on the day itself.
    date(2026, 11, 8): (time(14, 20), time(15, 40)),
}


def muhurat_window(d: date) -> tuple[time, time] | None:
    """The special session on `d`, or None for an ordinary date."""
    return MUHURAT_SESSIONS.get(d)


def is_muhurat_open(at: datetime | None = None) -> bool:
    """True while a special session is RUNNING. False both outside the
    window and on every ordinary day — callers must check
    `muhurat_window()` first to tell "closed because the session hasn't
    started" from "no session today"."""
    now = at or now_ist()
    w = MUHURAT_SESSIONS.get(now.date())
    if w is None:
        return False
    return w[0] <= now.time() <= w[1]


def is_weekend(d: date) -> bool:
    return d.weekday() >= 5  # Sat=5, Sun=6


def is_market_open(at: datetime | None = None) -> bool:
    """Naive check — does NOT consider holidays. The HolidayService overlays that."""
    now = to_ist(at or now_ist())
    if is_weekend(now.date()):
        return False
    return market_open_time() <= now.time() <= market_close_time()


def start_of_day_ist(d: date | None = None) -> datetime:
    d = d or now_ist().date()
    return datetime.combine(d, time.min, tzinfo=IST)


def end_of_day_ist(d: date | None = None) -> datetime:
    d = d or now_ist().date()
    return datetime.combine(d, time.max, tzinfo=IST)


def add_business_days(d: date, n: int) -> date:
    """Naive — does not consider holidays. For T+1/T+2 settlement."""
    out = d
    added = 0
    while added < n:
        out += timedelta(days=1)
        if not is_weekend(out):
            added += 1
    return out


# ── Segment-aware market-close helpers ───────────────────────────────
# Drives the auto MIS→NRML / carry-forward rollover loop (the minute the
# per-position Carry-Forward decision runs: ON → carry, OFF → square off).
# Operator-set rollover times for this platform. Forex (CDS) is 24/5 and
# crypto 24/7 — no daily rollover, so those segments are excluded from the
# loop entirely.
# NOTE: these ONLY affect the rollover + `is_after_close` (pending-order
# firing / risk-EOD) — NEW order acceptance is gated by live-feed staleness,
# so moving these does not open a stale-price trading window.

# MCX's non-agri evening session tracks US daylight saving: it ends 23:30 IST
# while US DST is in effect and 23:55 IST the rest of the year, flipping on
# the first trading day after each US changeover. So this is DERIVED from the
# tz database rather than hand-edited twice a year — which is how the stored
# value came to read 23:40 against a 23:55 close, shutting MCX order entry and
# risk enforcement fifteen minutes early every evening with nothing in the log
# to say so.
#
# Checked against every circular on hand, probing each date's own session:
#   2026-03-06 Fri → 23:55   2026-03-09 Mon → 23:30  (US DST began Sun 03-08)
#   2026-10-30 Fri → 23:30   2026-11-02 Mon → 23:55  (US DST ended Sun 11-01)
#   2027-03-12 Fri → 23:55   2027-03-15 Mon → 23:30  (US DST begins Sun 03-14)
# Every US changeover falls on a Sunday, so "US DST in effect" and "the first
# trading day the circular names" cannot disagree. A future change to US DST
# law then arrives as a tzdata update instead of a code change.
#
# Agri commodities (17:00 IST, or 21:00 for cotton / kapas) are not modelled —
# this platform does not list them.
MCX_END_US_DST: time = time(23, 30)
MCX_END_US_STANDARD: time = time(23, 55)
_US_EASTERN: ZoneInfo = ZoneInfo("America/New_York")


def mcx_session_end(at: datetime | None = None) -> time:
    """MCX non-agri trade-end, in IST, for the IST date of ``at`` (default now).

    This is a FUNCTION on purpose. The backend master process routinely runs
    for days — it had five days of uptime when this was written — so a value
    resolved at import time would keep serving the pre-changeover close until
    somebody happened to restart, which is the failure it replaces.

    Precedence, highest first:

      1. ``settings.MCX_CLOSE_TIME`` ("HH:MM") — the break-glass escape hatch,
         set on the box by someone with SSH when the admin panel is wrong or
         unreachable. Highest on purpose, for exactly that case.
      2. The admin's `MarketSession` override, when `auto_dst` is turned off.
         Turning it off freezes the twice-yearly flip, which is why the panel
         says so where it is set.
      3. Derived from US daylight saving — the default, and what the
         exchange's circulars track.
    """
    env_override = (settings.MCX_CLOSE_TIME or "").strip()
    if env_override:
        try:
            return parse_hhmm(env_override)
        except Exception:  # noqa: BLE001 - a typo must not shut the session
            pass
    if not _auto_dst_enabled():
        pinned = _override_time("MCX", "entry_close")
        if pinned is not None:
            return pinned
    moment = to_ist(at) if at else now_ist()
    # Probe that IST date's OWN evening session rather than the caller's
    # instant, so a 00:30 IST call still answers for the session that date
    # will have. (Both agree except within hours of a changeover, and those
    # all land on a Sunday — but saying it costs one line.)
    probe = moment.replace(hour=23, minute=0, second=0, microsecond=0)
    in_us_dst = bool(probe.astimezone(_US_EASTERN).dst())
    return MCX_END_US_DST if in_us_dst else MCX_END_US_STANDARD


NSE_BSE_CLOSE: time = time(16, 0)
# Session OPEN times — symmetric to the close times above. Needed so the
# risk enforcer recognises the PRE-OPEN window (weekday midnight → open)
# as "market closed". Without these, is_after_close() alone returns False
# before 15:30, so 08:00 IST on a weekday looked "open" and the enforcer
# fired SL/TP/stop-out against yesterday's STALE closing tick — the
# "market band hai phir bhi trade close ho gaya" phantom-close bug that
# hit weekday mornings (most visibly Monday) between 00:00 and 09:15 IST.
NSE_BSE_OPEN: time = time(9, 15)

# NSE moved the derivatives bell to 15:45 from 7-Dec-2026 (circular
# NSE/FAOP/77356) and left equity CASH at 15:30, so one close no longer
# describes the group. Three rules now share it:
#   • cash equity        → 15:30, unchanged (`settings.MARKET_CLOSE_TIME`)
#   • stock + index F&O  → 15:45
#   • an INDEX contract on its OWN expiry day → 15:30
# Both ends matter on a B-Book: stopping fifteen minutes early turns traders
# away from a live session, and running fifteen minutes late fills them
# against a feed the exchange stopped printing.
NSE_BSE_FNO_ENTRY_CLOSE: time = time(15, 45)

# The cash half of INDIAN_EQUITY_FNO_SEGMENTS. Everything else in that set is
# a future or an option, which is why this is the list spelled out — it is
# short and closed, and adding a derivative segment should not need a second
# edit here to keep its close right.
NSE_BSE_CASH_SEGMENTS: frozenset[str] = frozenset({
    "NSE_EQUITY", "NSE_EQ", "BSE_EQUITY", "BSE_EQ",
})
MCX_OPEN: time = time(9, 0)

INDIAN_EQUITY_FNO_SEGMENTS: frozenset[str] = frozenset({
    # Names that show up as `instrument.segment` in actual Position
    # docs — these are what the matching engine writes (driven by the
    # Zerodha CSV / Infoway mapping). Operator-flagged 22-May: NIFTY +
    # BHARTIARTL etc. positions never auto-closed at 15:31 IST
    # rollover even when the user couldn't cover overnight, because
    # this set only had the "NSE_*" names; positions on NFO / BFO
    # (which is where futures + options actually live) were silently
    # invisible to the convert_intraday_to_carry loop.
    "NSE_EQUITY", "NSE_EQ",
    "NSE_FUTURE", "NSE_INDEX_FUTURE",
    # Abbreviated variants from _LAST_THURSDAY_SEGMENTS / older instrument seeds
    "NSE_FUT", "NSE_OPT",
    "NSE_STOCK_OPTION_BUY", "NSE_STOCK_OPTION_SELL",
    "NSE_INDEX_OPTION_BUY", "NSE_INDEX_OPTION_SELL",
    # NFO is the segment NSE futures / options trade ON — every
    # NIFTY / BANKNIFTY / FUT / CE / PE position has
    # instrument.segment == "NFO_FUTURE" or "NFO_OPTION".
    "NFO_FUTURE", "NFO_OPTION",
    # Abbreviated / plain variants that appear when instruments are seeded via
    # admin panel or older import paths ("NFO_FUT", "NFO_OPT", bare "NFO").
    # Without these, market_close_time_for_segment returns None → is_after_close
    # returns False → risk enforcer fires SL/TP/stop-out at stale post-market
    # prices (root cause of the 15-Jun 18:03 phantom NFO close bug).
    "NFO_FUT", "NFO_OPT", "NFO",
    "BSE_EQUITY", "BSE_EQ",
    "BSE_FUTURE", "BSE_INDEX_FUTURE",
    "BSE_FUT", "BSE_OPT",
    "BSE_OPTION_BUY", "BSE_OPTION_SELL",
    # BFO is the analogous BSE futures/options segment.
    "BFO_FUTURE", "BFO_OPTION",
    "BFO_FUT", "BFO_OPT",
})
MCX_SEGMENTS: frozenset[str] = frozenset({
    "MCX_FUTURE", "MCX_OPTION_BUY", "MCX_OPTION_SELL",
    # Same Zerodha-CSV-driven shape — actual MCX position docs use
    # "MCX_FUT" / "MCX_OPT" in `instrument.segment`. Operator's
    # CRUDEOIL / SILVERMIC positions are stored with these names.
    "MCX_FUT", "MCX_OPT",
    # Standalone MCX_OPTION variant covers a few rows that the
    # CSV-import normaliser produced under that single name.
    "MCX_OPTION",
})
ROLLOVER_EXEMPT_SEGMENTS: frozenset[str] = frozenset({
    # Forex: 24/5 — no intraday close, MIS stays MIS across days until weekend.
    "CDS_FUTURE", "CDS_OPTION_BUY", "CDS_OPTION_SELL",
    # Crypto: 24/7 — never converts.
    "CRYPTO_SPOT", "CRYPTO_FUTURE", "CRYPTO_PERPETUAL",
})


# ── Operator session overrides ───────────────────────────────────────
# `MarketSession` rows override the times above. They are PUSHED in here by a
# per-worker refresher rather than read on demand, because every reader below
# is sync and sits in a one-second loop — `is_after_close` is called by the
# risk enforcer on every tick, and a DB or even a Redis round trip per call is
# not available to it.
#
# Empty is both the starting state and the safe state: every getter falls back
# to the code default, so a worker that has never refreshed, or cannot reach
# Mongo at all, behaves exactly as the platform did before overrides existed.
# The dangerous direction would be resolving to None and letting
# `is_after_close` conclude that the market never shuts.
_session_overrides: dict[str, dict[str, Any]] = {}


def set_session_overrides(rows: dict[str, dict[str, Any]] | None) -> None:
    """Replace the override snapshot. Called by the refresher on every worker.

    Rebinds rather than mutating in place, and the rebind is the point: a
    reader sees either the whole old snapshot or the whole new one. A
    `clear()` followed by `update()` has a window where a gate resolves
    against an empty dict and silently falls back to the code default.
    """
    global _session_overrides  # noqa: PLW0603 - the atomic rebind IS the design
    _session_overrides = rows or {}


def get_session_overrides() -> dict[str, dict[str, Any]]:
    """The snapshot this worker is currently resolving against."""
    return dict(_session_overrides)


def _override_time(group: str | None, field: str) -> time | None:
    """An override as a `time`, or None to mean "use the default".

    A malformed row resolves to None rather than raising: a typo saved into the
    collection must not be able to take a session gate down.
    """
    if not group:
        return None
    raw = (_session_overrides.get(group) or {}).get(field)
    if not raw:
        return None
    try:
        return parse_hhmm(str(raw))
    except Exception:  # noqa: BLE001
        return None


def _auto_dst_enabled() -> bool:
    """Whether MCX still tracks US daylight saving. Default (and absent-row)
    is True — the twice-yearly flip keeps happening unless an admin
    deliberately pins the close."""
    v = (_session_overrides.get("MCX") or {}).get("auto_dst")
    return True if v is None else bool(v)


def session_group_for_segment(segment: str | None) -> str | None:
    """"NSE_BSE", "MCX", or None for a segment with no daily session.

    The single place the grouping is decided. It used to be written out twice —
    once for the close and once for the open — which is one edit away from a
    segment whose session opens on NSE's clock and closes on MCX's.

    Forex (CDS_*) and crypto (CRYPTO_*) match none of the prefixes and so
    return None, which is exactly what marks them rollover-exempt.
    """
    if not segment:
        return None
    if segment in INDIAN_EQUITY_FNO_SEGMENTS:
        return "NSE_BSE"
    if segment in MCX_SEGMENTS:
        return "MCX"
    # Prefix fallback: handles any future variant not yet in the sets above.
    seg_up = segment.upper()
    if seg_up.startswith(("NSE", "BSE", "NFO", "BFO")):
        return "NSE_BSE"
    if seg_up.startswith("MCX"):
        return "MCX"
    return None


def order_entry_close_for_segment(
    segment: str | None,
    at: datetime | None = None,
    *,
    expiring_index: bool = False,
) -> time | None:
    """The time the validator stops accepting NEW orders for this segment.

    Distinct from `market_close_time_for_segment`, which is when the risk and
    rollover gate treats the session as over. For NSE/BSE those differ on
    purpose (the bell vs a 16:00 gate); for MCX they coincide. Treating them
    as one number is how they drifted fifteen minutes apart and turned traders
    away over a live MCX session.
    """
    group = session_group_for_segment(segment)
    if group is None:
        return None
    override = _override_time(group, "entry_close")
    if group == "MCX":
        # `mcx_session_end` already folds in both the env escape hatch and the
        # admin override, so defer to it rather than re-deciding here.
        return mcx_session_end(at)
    if override is not None:
        # One override for the whole group, deliberately blunt: an operator
        # reaching for it is overriding the exchange, and splitting it per
        # segment would leave them unable to say "everything stops now".
        return override
    try:
        cash_close = parse_hhmm(settings.MARKET_CLOSE_TIME)
    except Exception:  # noqa: BLE001
        return None
    if (segment or "").strip().upper() in NSE_BSE_CASH_SEGMENTS:
        return cash_close
    # An index contract trades its LAST day on the cash clock while its
    # unexpired siblings run to 15:45. The caller decides this, because
    # whether a contract is an index one and whether today is its expiry are
    # facts about the instrument, not about the segment string.
    if expiring_index:
        return cash_close
    return NSE_BSE_FNO_ENTRY_CLOSE


def market_close_time_for_segment(
    segment: str | None, at: datetime | None = None
) -> time | None:
    """The RISK / ROLLOVER gate for the segment's group, or None when it has no
    daily close (forex / crypto). This is what `is_after_close` compares
    against, so it decides when the pending-order poller stops firing, when the
    risk enforcer stops acting, and when the EOD rollover sweeps.

    ``at`` matters for MCX, whose close moves with US daylight saving — pass the
    instant being judged so a caller reasoning about another date gets that
    date's close. NSE/BSE sits 30 min past its 15:30 bell so late prints settle
    first; MCX cannot take that buffer, because the rollover loop fires the
    minute AFTER this value and anything from 23:59 builds a minute the wall
    clock never shows, disabling that group's rollover for good.
    """
    group = session_group_for_segment(segment)
    if group is None:
        return None
    override = _override_time(group, "gate_close")
    if override is not None:
        return override
    return NSE_BSE_CLOSE if group == "NSE_BSE" else mcx_session_end(at)


def is_after_close(segment: str, at: datetime | None = None) -> bool:
    """True if the given IST instant is at or past the segment's close.
    Returns False for rollover-exempt segments (forex / crypto)."""
    close_t = market_close_time_for_segment(segment, at)
    if close_t is None:
        return False
    now = to_ist(at) if at else now_ist()
    return now.time() >= close_t


def market_open_time_for_segment(segment: str | None) -> time | None:
    """IST open time for the segment's group, or None when it has no daily open
    (forex / crypto = 24×5 / 24×7). Resolved through the same
    `session_group_for_segment` the close uses, so both ends of the window can
    never fall out of lockstep."""
    group = session_group_for_segment(segment)
    if group is None:
        return None
    override = _override_time(group, "open_time")
    if override is not None:
        return override
    return NSE_BSE_OPEN if group == "NSE_BSE" else MCX_OPEN


def is_before_open(segment: str, at: datetime | None = None) -> bool:
    """True if the given IST instant is before the segment's daily open.
    Returns False for 24×5 / 24×7 segments (forex / crypto).

    Together with ``is_after_close`` this brackets the FULL out-of-session
    window. The risk enforcer needs both: ``is_after_close`` covers
    15:30→midnight, ``is_before_open`` covers midnight→09:15. Before this
    helper existed the pre-open morning gap was treated as "open", letting
    the enforcer phantom-close positions against yesterday's stale tick."""
    open_t = market_open_time_for_segment(segment)
    if open_t is None:
        return False
    now = to_ist(at) if at else now_ist()
    return now.time() < open_t


def is_within_open_grace(
    segment: str, grace_seconds: int, at: datetime | None = None
) -> bool:
    """True if the IST instant is inside the first ``grace_seconds`` AFTER the
    segment's daily open.

    At the exact open bell the live feed has often not delivered a fresh tick
    yet (WS reconnect / on-demand resubscribe lag). Marking a position against
    the LAST cached tick in that gap uses an overnight/stale price the new
    session never traded — which fired phantom stop-outs at market open
    (2026-07-01 09:00 MCX: CRUDEOIL long stopped out at a stale 6523 while the
    session low was 6631). Callers treat this like ``is_before_open`` — skip
    actioning stop-out / SL / TP and re-evaluate once real prices flow.
    Returns False for 24×5 / 24×7 segments (forex / crypto)."""
    if grace_seconds <= 0:
        return False
    open_t = market_open_time_for_segment(segment)
    if open_t is None:
        return False
    now = to_ist(at) if at else now_ist()
    open_dt = now.replace(
        hour=open_t.hour, minute=open_t.minute, second=open_t.second, microsecond=0
    )
    return open_dt <= now < open_dt + timedelta(seconds=grace_seconds)


def iso_week_key(at: datetime | None = None) -> str:
    """Stable per-week identifier in IST, e.g. ``"2026-W24"``.

    Used by the weekly-settlement engine as the unique batch key so at most
    ONE settlement batch can exist per calendar week regardless of how many
    workers / restarts try to start one."""
    now = to_ist(at) if at else now_ist()
    iso = now.isocalendar()  # (year, week, weekday)
    return f"{iso[0]}-W{iso[1]:02d}"


def is_saturday_settlement_window(at: datetime | None = None) -> bool:
    """True during the weekly-settlement firing window: Saturday 11:00–11:59
    IST (Saturday 11 AM — operator-chosen). The settlement loop wakes every
    minute, so a one-hour window gives ample slack for the leader to pick up
    and fire exactly once per week (the unique ``week_key`` batch guards
    against a double fire). Saturday is weekday() == 5."""
    now = to_ist(at) if at else now_ist()
    return now.weekday() == 5 and now.hour == 11

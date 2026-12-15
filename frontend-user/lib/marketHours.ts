/**
 * Frontend market-hours guard — used so the UI doesn't fire close / new
 * orders when the backend will obviously reject them with MARKET_CLOSED.
 *
 * Why: previously, clicking "Close" on a position outside market hours
 * triggered the same optimistic-remove pipeline as any other close — the
 * row disappeared for ~1 s, then the backend rejected and the row came
 * back with a tiny error toast. Traders kept thinking the close worked
 * for a moment and then "got reversed." Pre-checking here means we show
 * one clear "Market is closed" message and the position stays put.
 *
 * Segment hours mirror the backend's `app/utils/time_utils.py` schedule.
 * If the backend ever queues after-hours closes as AMO orders, flip the
 * relevant branch to `true` here.
 */

/** Minutes since IST midnight for the given JS Date (no tz library needed). */
function _istMinutes(date: Date): number {
  // toLocaleString → "Asia/Kolkata" gives us H:M without DST headaches.
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).formatToParts(date);
  const h = Number(parts.find((p) => p.type === "hour")?.value ?? "0");
  const m = Number(parts.find((p) => p.type === "minute")?.value ?? "0");
  return h * 60 + m;
}

/**
 * Minutes since IST midnight of MCX's non-agri evening trade-end.
 *
 * MCX follows US daylight saving: the session ends 23:30 IST while US DST is
 * in effect and 23:55 IST the rest of the year, flipping on the first trading
 * day after each US changeover (which always falls on a Sunday, so the rule
 * and the exchange's circular dates cannot disagree). `timeZoneName: "short"`
 * returns "EDT" or "EST", which is the cheapest reliable DST read in the
 * browser and needs no tz library. Mirrors
 * `backend/app/utils/time_utils.mcx_session_end`.
 */
function _mcxSessionEndMinutes(date: Date): number {
  try {
    const zone = new Intl.DateTimeFormat("en-US", {
      timeZone: "America/New_York",
      timeZoneName: "short",
    })
      .formatToParts(date)
      .find((p) => p.type === "timeZoneName")?.value;
    // Anything other than a clear "EDT" falls through to the later close,
    // which is the forgiving direction: the UI stays open and the backend
    // remains the authority on a rejection.
    return zone === "EDT" ? 23 * 60 + 30 : 23 * 60 + 55;
  } catch {
    return 23 * 60 + 55;
  }
}

/**
 * TradingView session string for an Indian-exchange symbol.
 *
 * TradingView DISCARDS bars outside the declared session — it does not just
 * relabel the axis — so a literal here silently truncates the chart. A
 * hard-coded "0900-2330" ate MCX's last five candles every day from the
 * November US-DST changeover to the March one (reported as "last candle
 * 23:25 but market ran to 23:55"), and "0915-1530" ate NSE F&O's last three
 * from 7-Dec-2026. Derived from the same rule the rest of the app uses, so
 * the changeovers cannot drift apart again.
 *
 * ":23456" = Mon-Fri only, so the library draws no weekend gaps.
 */
export function indianChartSession(
  exchange?: string | null,
  instrumentType?: string | null,
  at: Date = new Date(),
): string {
  if ((exchange || "").toUpperCase() === "MCX") {
    const end = _mcxSessionEndMinutes(at);
    const hhmm = `${String(Math.floor(end / 60)).padStart(2, "0")}${String(end % 60).padStart(2, "0")}`;
    return `0900-${hhmm}:23456`;
  }
  // NSE / BSE: cash equity still rings at 15:30, but everything else on these
  // exchanges is a future or an option and rings at 15:45 (NSE circular
  // NSE/FAOP/77356, effective 7-Dec-2026). Mirrors NSE_BSE_FNO_ENTRY_CLOSE
  // and NSE_BSE_CASH_SEGMENTS in backend/app/utils/time_utils.py.
  const isCash = (instrumentType || "").toUpperCase() === "EQ";
  return isCash ? "0915-1530:23456" : "0915-1545:23456";
}

/** IST day-of-week (0 = Sun, 6 = Sat). */
/**
 * Special (muhurat) sessions — mirror of MUHURAT_SESSIONS in
 * backend/app/utils/time_utils.py. Minutes since IST midnight.
 *
 * The window REPLACES the day's normal hours for the Indian segments: a
 * Sunday the exchanges open for ninety minutes. Both copies have to be
 * edited together; the backend is the one that decides, this one only keeps
 * the buy / sell / exit buttons from saying "Market is closed" over a live
 * session.
 */
const MUHURAT_SESSIONS: Record<string, { open: number; close: number }> = {
  // Diwali Muhurat 2026 — Sunday 14:20–15:40 IST (close extended on the day).
  "2026-11-08": { open: 14 * 60 + 20, close: 15 * 60 + 40 },
};

/** The IST calendar date as "YYYY-MM-DD", whatever the device's timezone. */
function _istDateKey(date: Date): string {
  const p = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Kolkata",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(date);
  const g = (t: string) => p.find((x) => x.type === t)?.value ?? "";
  return `${g("year")}-${g("month")}-${g("day")}`;
}

function _istDay(date: Date): number {
  // `getDay()` on a UTC date returns UTC weekday — for IST we shift the
  // epoch forward by 5h30m, then read it back as a UTC weekday. Avoids
  // tz-aware Date construction.
  const ist = new Date(date.getTime() + (5 * 60 + 30) * 60_000);
  return ist.getUTCDay();
}

/**
 * Returns true when the segment's exchange is currently accepting trades.
 *
 * `segment_type` is the canonical Position.segment_type value the backend
 * sends; `exchange` is a fallback when segment_type is empty (legacy
 * positions). Both are uppercased before matching.
 */
export function isInstrumentMarketOpen(
  segmentType?: string | null,
  exchange?: string | null,
  now: Date = new Date(),
): boolean {
  const seg = (segmentType || "").toUpperCase();
  const exch = (exchange || "").toUpperCase();
  const min = _istMinutes(now);
  const day = _istDay(now);
  const weekday = day !== 0 && day !== 6;

  // Crypto trades 24/7. AllTick/Infoway feed never closes, the matching
  // engine accepts orders at any time.
  if (seg.includes("CRYPTO") || exch === "CRYPTO" || exch === "BINANCE") return true;

  // International FX / spot metals (XAUUSD, XAGUSD…) / energy / global
  // equities / indices — all Infoway-mirrored and trade on the OTC forex
  // clock, which is anchored to New York time and DST-aware: the market
  // runs Sun 17:00 ET → Fri 17:00 ET with a daily 17:00–18:00 ET
  // maintenance break. We compute ET DIRECTLY (not a hard-coded IST
  // offset) so summer/winter DST never drifts. In IST this lands as
  // ~Mon 03:30 → Sat 02:30 with a ~02:30–03:30 daily break in summer,
  // shifting +1h in winter — handled automatically.
  //
  // Prior bug this replaces: the WHOLE of Saturday (IST) was treated as
  // closed from midnight, but Friday's session actually runs until
  // ~02:30 IST Saturday — so a trader holding XAUUSD at ~01:00 IST
  // Saturday could NOT close a live, in-profit position (the market was
  // still open). The ET clock fixes that exactly, and also stops the old
  // wrong "open" it showed on Sunday evenings IST.
  if (
    seg === "FOREX" ||
    seg === "STOCKS" ||
    seg === "INDICES" ||
    seg === "COMMODITIES" ||
    seg.includes("FOREX") ||
    seg.includes("FX") ||
    exch === "CDS"
  ) {
    const etParts = new Intl.DateTimeFormat("en-GB", {
      timeZone: "America/New_York",
      weekday: "short",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).formatToParts(now);
    const etDay = etParts.find((p) => p.type === "weekday")?.value ?? "";
    // en-GB can render midnight as "24" — normalise to 0 so 00:00–00:59 ET
    // isn't mis-bucketed.
    const etH = Number(etParts.find((p) => p.type === "hour")?.value ?? "0") % 24;
    const etM = Number(etParts.find((p) => p.type === "minute")?.value ?? "0");
    const etMin = etH * 60 + etM;
    const CLOSE = 17 * 60; // 17:00 ET — daily close + Friday weekly close
    const REOPEN = 18 * 60; // 18:00 ET — daily reopen (also Sunday open)
    if (etDay === "Sat") return false; // weekend — fully closed
    if (etDay === "Sun") return etMin >= CLOSE; // reopens Sun 17:00 ET
    if (etDay === "Fri") return etMin < CLOSE; // weekly close Fri 17:00 ET
    // Mon–Thu: open except the 17:00–18:00 ET daily maintenance break.
    return !(etMin >= CLOSE && etMin < REOPEN);
  }

  // A special session decides the day for every Indian segment — checked
  // before the MCX / NSE branches below, which would both call a Sunday
  // closed. Crypto and forex have already returned above.
  const _mu = MUHURAT_SESSIONS[_istDateKey(now)];
  if (_mu) return min >= _mu.open && min <= _mu.close;

  // MCX commodities: Mon-Fri 09:00 IST to the evening trade-end (sessions
  // merged). That end tracks US daylight saving — 23:30 IST while US DST is
  // in effect, 23:55 IST otherwise — so it is derived here the same way the
  // backend derives it, rather than hard-coded and hand-edited every March
  // and November. A stale literal here shows "Market is closed" over a live
  // session; a backend test asserts both sides still use the same rule.
  if (seg.startsWith("MCX") || exch === "MCX") {
    if (!weekday) return false;
    return min >= 9 * 60 && min <= _mcxSessionEndMinutes(now);
  }

  // NSE / BSE equity, F&O — Mon-Fri 09:15-15:30 IST.
  // Catch-all: anything we couldn't classify falls into this bucket,
  // which is safer than defaulting to "open" because Indian equity is
  // the dominant segment and a wrong "closed" is better than a wrong
  // "open" (the backend rejects either way; we just avoid the flicker).
  if (!weekday) return false;
  return min >= 9 * 60 + 15 && min <= 15 * 60 + 30;
}

/** Friendly label used in the "Market is closed" toast. */
export function marketLabel(segmentType?: string | null, exchange?: string | null): string {
  const seg = (segmentType || "").toUpperCase();
  const exch = (exchange || "").toUpperCase();
  if (seg.includes("CRYPTO") || exch === "CRYPTO") return "Crypto";
  if (seg === "FOREX" || seg.includes("FOREX") || seg.includes("FX") || exch === "CDS") return "Forex";
  if (seg === "COMMODITIES") return "Commodities";
  if (seg === "STOCKS") return "Global stocks";
  if (seg === "INDICES") return "Global indices";
  if (seg.startsWith("MCX") || exch === "MCX") return "MCX";
  if (seg.startsWith("BSE") || exch === "BSE") return "BSE";
  return "NSE";
}

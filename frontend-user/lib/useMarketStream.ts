"use client";

import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { ensureFreshAccessToken, getAccessToken } from "@/lib/api";
import { WS_URL } from "@/lib/constants";

/**
 * Cap on live token subscriptions for the tab's ONE socket. Mirrors the
 * backend `WS_MAX_SUBSCRIPTIONS_PER_CONN` (app/core/config.py) — the two
 * MUST agree, or the user is told to prune a watchlist that the server
 * would have accepted. When a caller passes more we trim to the first N,
 * toast, and never put the overflow on the wire: the server rejects the
 * whole batch, so the panel would show no quotes at all until the user
 * trimmed by hand.
 *
 * It is a per-CONNECTION cap, and since the connection became shared it now
 * has to hold the union of every mounted panel rather than one panel's list
 * — which is why it is well above what any single panel asks for.
 */
const MAX_SUBSCRIPTIONS = 500;

export type MarketQuote = {
  token: string;
  ltp?: number;
  bid?: number;
  ask?: number;
  change?: number;
  change_pct?: number;
  [key: string]: any;
};

/**
 * Live market-data stream. Every consumer shares ONE WebSocket to
 * `/ws/marketdata` for the lifetime of the tab; the hook returns a
 * `{token → quote}` map that updates as ticks arrive.
 *
 * Throttling — display refresh is coalesced to 100 ms (10 Hz) to line up
 * with the backend tick pump (MARKET_TICK_SEC = 0.1s) — every upstream
 * tick paints on the next render cycle without piling up between flushes.
 * Still visibly tick-by-tick on web + APK. The WS itself still receives
 * every upstream tick at full rate so data freshness is preserved; the
 * coalesce only bounds how often React re-renders, not what data arrives.
 */
const DISPLAY_THROTTLE_MS = 100;

// Server's close code for "the token you sent didn't decode" — mirrors
// WS_AUTH_FAILED in app/api/ws/market_ws.py.
const WS_AUTH_FAILED = 4401;

// Heartbeat: send a ping this often. The server replies {type:"pong"},
// which also resets the staleness watchdog below.
const HEARTBEAT_MS = 15_000;
// If no inbound message arrives within this window the socket is treated
// as a zombie — iOS Safari PWAs keep a connection in readyState OPEN
// after a suspend while it silently stops delivering data. Force-close +
// reconnect instead of trusting it.
const STALE_TIMEOUT_MS = 35_000;

/**
 * How long the shared socket stays open after the last consumer unmounts.
 *
 * Without it every navigation closes the socket and the next page opens a
 * new one, which is most of the churn this file was rewritten to stop: a
 * reconnect costs a JWT decode, a user row read and a fresh subscribe +
 * snapshot on the server. React's development StrictMode also mounts,
 * unmounts and remounts every effect once, which alone would double the
 * handshakes in dev.
 */
const IDLE_CLOSE_MS = 5_000;

/**
 * MODULE-LEVEL last-known-good quote cache, shared by every hook instance for
 * the lifetime of the tab.
 *
 * The per-instance sticky map this replaced only survived while ONE component
 * stayed mounted. Navigating (Positions -> Market) unmounts the consumer and
 * mounts a brand-new hook whose state starts EMPTY — so the first frame after
 * every navigation had no price at all, and the backend's zero-valued
 * `_empty_quote` skeleton (sent for a freshly re-subscribed token before the
 * real Zerodha/Infoway overlay lands on the next tick) was the only thing on
 * screen for ~1 s. That is the "market page par 1 second ke liye 0 dikhta hai"
 * report.
 *
 * Hoisting the cache to module scope makes the last real price survive across
 * unmounts, so a remount paints the previous price on the FIRST frame and the
 * WS simply refreshes it. Bounded by the number of tokens the user actually
 * looks at in a session, and never persisted — a reload starts clean.
 *
 * It IS dropped when the socket's identity changes. Prices are per-user —
 * the server applies that user's spread cascade to bid/ask — so a quote
 * cached under one session is simply the wrong number under the next one,
 * and `mergeSticky` below would keep it alive indefinitely because a sticky
 * field is only replaced by a POSITIVE new value.
 */
const lastKnownQuotes = new Map<string, MarketQuote>();

/** JWT subject the cached quotes were priced for. */
let quoteCacheOwner: string | null = null;

/** `sub` out of a JWT, without verifying it — this only decides whose
 *  prices are in the cache, never whether to trust the token. */
function tokenSubject(jwt: string | null): string | null {
  if (!jwt) return null;
  try {
    const body = jwt.split(".")[1];
    if (!body) return null;
    const json = atob(body.replace(/-/g, "+").replace(/_/g, "/"));
    return String(JSON.parse(json)?.sub ?? "") || null;
  } catch {
    return null;
  }
}

/** Drop every cached price when the session behind them changes. */
function syncQuoteCacheOwner(jwt: string | null): void {
  const sub = tokenSubject(jwt);
  if (sub === quoteCacheOwner) return;
  lastKnownQuotes.clear();
  quoteCacheOwner = sub;
}

// ── The tab's one connection ─────────────────────────────────────────
// Everything below is module state: a single socket, a single heartbeat, a
// single reconnect ladder, shared by every mounted consumer.
//
// It used to be per hook instance, and the hook has ten-odd callers — the
// terminal alone mounts MarketOverview, InstrumentsPanel, PositionsTabs and
// MobileInstrumentsBar together. One user therefore held one socket per
// mounted component, each with its own handshake, heartbeat and subscribe
// set, and every sheet that opened or closed tore some down and built
// others. Measured on production: 2163 `/ws/marketdata` handshakes in ten
// minutes against 68 live connections — an average socket life of about
// nineteen seconds, one session opening a new one every 2.3 s, and the
// backend doing a JWT decode plus a user read for each.

type Snapshot = Map<string, MarketQuote>;
type Listener = (snap: Snapshot) => void;

const listeners = new Set<Listener>();

/**
 * token → how many mounted consumers want it.
 *
 * The socket carries the UNION. A token reaches the wire when the first
 * consumer asks for it and leaves only when the last one drops it, so two
 * panels watching NIFTY cost one subscription rather than two sockets'
 * worth, and one of them unmounting does not cut the other's prices.
 */
const wanted = new Map<string, number>();
/** What the server currently believes we are subscribed to. */
const onWire = new Set<string>();

let ws: WebSocket | null = null;
let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
let heartbeatTimer: ReturnType<typeof setInterval> | null = null;
let idleCloseTimer: ReturnType<typeof setTimeout> | null = null;
let flushTimer: ReturnType<typeof setTimeout> | null = null;
let lastMsgAt = Date.now();
let attempt = 0;
// Consecutive 4401s. The server only refuses a token it was GIVEN, so one
// rejection means "refresh and retry". A second one means the refresh isn't
// producing a usable token (signed out, clock skew) — connect anonymously
// from then on rather than hammering the handshake once a second. The axios
// interceptor is what redirects to /login; the feed just degrades to the
// public prices until it does.
let authFailures = 0;
let overCapWarned = false;
let browserHooksBound = false;
/**
 * A handshake is in flight.
 *
 * `connect` awaits a token refresh before it can assign `ws`, and during
 * that await `ws` is still null — so two panels mounting together both got
 * past the "already connected?" check and opened a socket each. That is the
 * very duplication this rewrite exists to remove, reintroduced by its own
 * async gap.
 */
let connecting = false;

/** The map handed to consumers. One new identity per flush, shared by all of
 *  them, so a tick costs one copy for the tab rather than one per panel. */
let snapshot: Snapshot = new Map(lastKnownQuotes);

const dirty = new Set<string>();

function isPositive(x: any): boolean {
  const n = Number(x);
  return Number.isFinite(n) && n > 0;
}

// Per-token sticky cache. Every incoming tick is merged INTO the previous
// cached entry instead of replacing it wholesale, with one crucial rule: if
// a numeric quote field (bid / ask / ltp) arrives as 0 / null / undefined /
// NaN, KEEP the previous non-zero value for that field. Upstream Zerodha /
// Infoway ticks legitimately skip bid or ask on illiquid options + the
// millisecond between a depth refresh and a trade — without the sticky
// merge, the position page's `(isLong ? bid : ask) || liveLtp` chain falls
// through to LTP for that single tick, and on a wide-spread instrument the
// PnL jumps several hundred / thousand rupees only to snap back on the next
// tick. User-reported symptom: "bid/ask ek millisecond ke liye band hoti
// hai, position LTP par shift ho jata hai, PnL 2000 se 5000 ho jata hai".
// Sticky preservation makes the display continuous — the LAST KNOWN good
// bid/ask stays until a new non-zero value arrives.
function mergeSticky(prev: MarketQuote | undefined, next: MarketQuote): MarketQuote {
  // Start from the previous quote so unrelated fields (volume, OHLC,
  // change_pct, etc.) are preserved when the new tick only carries
  // a subset of fields.
  const merged: MarketQuote = { ...(prev ?? {}), ...next };
  // Sticky overrides — keep prior value when the incoming field is
  // missing or non-positive. Zero is treated as "no data" for
  // bid / ask / ltp because exchanges never quote them as 0 for a
  // live tradable instrument.
  if (!isPositive(next.bid) && isPositive(prev?.bid)) merged.bid = prev!.bid;
  if (!isPositive(next.ask) && isPositive(prev?.ask)) merged.ask = prev!.ask;
  if (!isPositive(next.ltp) && isPositive(prev?.ltp)) merged.ltp = prev!.ltp;
  // The traded price is only present on a tick that FOLLOWED a trade;
  // every other tick carries null and would otherwise wipe it, handing
  // the chart back to the mid between prints.
  if (!isPositive(next.last_trade) && isPositive(prev?.last_trade)) {
    merged.last_trade = prev!.last_trade;
  }
  return merged;
}

function flushPending() {
  flushTimer = null;
  if (dirty.size === 0) return;
  dirty.clear();
  snapshot = new Map(lastKnownQuotes);
  for (const notify of listeners) notify(snapshot);
}

function applyTicks(snaps: any[]) {
  for (const q of snaps) {
    const tok = String(q?.token ?? "");
    if (!tok) continue;
    const prev = lastKnownQuotes.get(tok);
    lastKnownQuotes.set(tok, mergeSticky(prev, q as MarketQuote));
    dirty.add(tok);
  }
  if (flushTimer === null) {
    flushTimer = setTimeout(flushPending, DISPLAY_THROTTLE_MS);
  }
}

function send(payload: unknown): boolean {
  if (!ws || ws.readyState !== WebSocket.OPEN) return false;
  try {
    ws.send(JSON.stringify(payload));
    return true;
  } catch {
    return false;
  }
}

/** The union, trimmed to what one connection may carry. Insertion order, so
 *  the panels that asked first keep their prices when a tab is over the cap
 *  rather than the set churning arbitrarily on every mount. */
function wireSet(): string[] {
  const want = [...wanted.keys()];
  if (want.length <= MAX_SUBSCRIPTIONS) return want;
  if (!overCapWarned) {
    overCapWarned = true;
    toast.error(
      `Subscription limit reached (${MAX_SUBSCRIPTIONS}). ${want.length - MAX_SUBSCRIPTIONS} symbol(s) will not stream — close a panel or trim your watchlist.`,
      { duration: 5000 },
    );
  }
  return want.slice(0, MAX_SUBSCRIPTIONS);
}

/** Push the union to the server as a diff against what it already holds. */
function syncWire() {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  const want = wireSet();
  const next = new Set(want);
  const toAdd = want.filter((t) => !onWire.has(t));
  const toRemove = [...onWire].filter((t) => !next.has(t));
  if (toAdd.length > 0 && !send({ type: "subscribe", tokens: toAdd })) return;
  if (toRemove.length > 0 && !send({ type: "unsubscribe", tokens: toRemove })) return;
  onWire.clear();
  for (const t of next) onWire.add(t);
}

function retain(toks: string[]) {
  for (const t of toks) wanted.set(t, (wanted.get(t) ?? 0) + 1);
}

function release(toks: string[]) {
  for (const t of toks) {
    const n = (wanted.get(t) ?? 0) - 1;
    if (n > 0) wanted.set(t, n);
    else wanted.delete(t);
  }
}

function stopHeartbeat() {
  if (heartbeatTimer) {
    clearInterval(heartbeatTimer);
    heartbeatTimer = null;
  }
}

function startHeartbeat() {
  stopHeartbeat();
  lastMsgAt = Date.now();
  heartbeatTimer = setInterval(() => {
    if (!ws) return;
    // Zombie detection — no inbound data for too long despite an "open"
    // socket. Drop it; onclose schedules the reconnect.
    if (Date.now() - lastMsgAt > STALE_TIMEOUT_MS) {
      try {
        ws.close();
      } catch {
        /* noop */
      }
      return;
    }
    send({ type: "ping" });
  }, HEARTBEAT_MS);
}

async function connect() {
  if (connecting) return;
  if (listeners.size === 0) return; // nobody is watching any more
  connecting = true;
  try {
    await openSocket();
  } finally {
    connecting = false;
  }
}

async function openSocket() {
  // iOS Safari PWA: close any existing socket before opening a new one to
  // avoid leaking a frozen connection after the app was backgrounded.
  try {
    ws?.close();
  } catch {
    /* noop */
  }
  onWire.clear();
  const base = `${WS_URL.replace(/\/$/, "")}/ws/marketdata`;
  // Rotate the access token BEFORE connecting. The socket is authenticated
  // once, at the handshake, and the server reads the per-user spread from
  // that one decode — so connecting with a token that expired while the tab
  // sat in the background used to hand back a socket priced for nobody. A
  // tab left open for days reconnects often (zombie watchdog, wake from
  // suspend, network blips), which is why this surfaced as a price that kept
  // changing its mind.
  const jwt =
    authFailures >= 2 ? null : ((await ensureFreshAccessToken()) ?? getAccessToken());
  if (listeners.size === 0) return;
  syncQuoteCacheOwner(jwt);
  const url = jwt ? `${base}?token=${encodeURIComponent(jwt)}` : base;
  // Production-debugging breadcrumb: log the resolved WS origin once per
  // connect attempt. If the panel shows "—" everywhere in prod, this is the
  // first thing to check in DevTools console — if it prints
  // `ws://localhost:8000` from rizingbull.in, NEXT_PUBLIC_WS_URL wasn't set
  // at build time (or the build wasn't redeployed after fixing the env).
  // eslint-disable-next-line no-console
  console.info("[market-ws] connecting", url);
  const sock = new WebSocket(url);
  ws = sock;

  sock.onopen = () => {
    if (ws !== sock) return; // superseded while the handshake was in flight
    attempt = 0;
    authFailures = 0;
    startHeartbeat();
    // eslint-disable-next-line no-console
    console.info("[market-ws] open", url);
    // Re-establish the whole union: the server knows nothing about the set
    // this tab held on the socket that just died.
    onWire.clear();
    syncWire();
  };

  sock.onmessage = (ev) => {
    if (ws !== sock) return;
    // Any inbound frame (tick / snapshot / pong / hello) means the
    // connection is alive — reset the staleness watchdog.
    lastMsgAt = Date.now();
    let msg: any;
    try {
      msg = JSON.parse(ev.data);
    } catch {
      return;
    }
    if ((msg?.type === "tick" || msg?.type === "snapshot") && Array.isArray(msg.payload)) {
      applyTicks(msg.payload);
    } else if (msg?.type === "error" && msg?.code === "subscription_limit") {
      // Safety net — `wireSet` should keep us off this path, but if a race
      // ever sends an over-limit batch (panels mounting together) the server
      // rejects and we surface the same toast as the client-side cap.
      toast.error(
        msg.message ||
          `Subscription limit reached (${MAX_SUBSCRIPTIONS}). Unsubscribe some symbols before adding new ones.`,
        { duration: 5000 },
      );
    }
  };

  sock.onclose = (ev) => {
    if (ws !== sock) return;
    stopHeartbeat();
    onWire.clear();
    if (listeners.size === 0) {
      ws = null;
      return;
    }
    if (ev.code === WS_AUTH_FAILED) {
      // The server refused our token. Whatever this socket delivered was
      // never priced for this user, so the cache goes with it — keeping it
      // would let a wrong bid/ask stick through the sticky merge. Retry
      // promptly: `connect` refreshes the token first.
      authFailures += 1;
      lastKnownQuotes.clear();
      quoteCacheOwner = null;
      // eslint-disable-next-line no-console
      console.warn("[market-ws] auth rejected", { authFailures });
      reconnectTimer = setTimeout(() => void connect(), 1_000);
      return;
    }
    attempt += 1;
    const delay = Math.min(15_000, 1_000 * 2 ** Math.min(attempt, 4));
    // eslint-disable-next-line no-console
    console.warn("[market-ws] closed", { code: ev.code, reason: ev.reason, retryInMs: delay });
    reconnectTimer = setTimeout(() => void connect(), delay);
  };

  sock.onerror = (ev) => {
    if (ws !== sock) return;
    // eslint-disable-next-line no-console
    console.error("[market-ws] error", ev);
    try {
      sock.close();
    } catch {
      /* onclose still runs */
    }
  };
}

// iOS Safari PWA: the system suspends WebSockets when the app is
// backgrounded or the phone is locked. Reconnect / re-subscribe on return.
function onVisible() {
  if (document.visibilityState !== "visible") return;
  if (listeners.size === 0) return;
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    attempt = 0;
    void connect();
    return;
  }
  // Re-assert the set rather than trusting a socket that slept.
  const list = [...onWire];
  onWire.clear();
  if (list.length > 0 && !send({ type: "unsubscribe", tokens: list })) {
    void connect();
    return;
  }
  syncWire();
}

function onOnline() {
  if (listeners.size === 0) return;
  attempt = 0;
  void connect();
}

function bindBrowserHooks() {
  if (browserHooksBound || typeof document === "undefined") return;
  browserHooksBound = true;
  document.addEventListener("visibilitychange", onVisible);
  window.addEventListener("online", onOnline);
}

function ensureConnected() {
  if (idleCloseTimer) {
    clearTimeout(idleCloseTimer);
    idleCloseTimer = null;
  }
  bindBrowserHooks();
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return;
  }
  attempt = 0;
  void connect();
}

/** Close only once the last consumer has been gone for `IDLE_CLOSE_MS`, so a
 *  navigation — or StrictMode's double mount — reuses the open socket. */
function scheduleIdleClose() {
  if (listeners.size > 0 || idleCloseTimer) return;
  idleCloseTimer = setTimeout(() => {
    idleCloseTimer = null;
    if (listeners.size > 0) return;
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (flushTimer) {
      clearTimeout(flushTimer);
      flushTimer = null;
    }
    stopHeartbeat();
    dirty.clear();
    onWire.clear();
    const sock = ws;
    ws = null;
    try {
      sock?.close();
    } catch {
      /* noop */
    }
  }, IDLE_CLOSE_MS);
}

export function useMarketStream(tokens: string[]): Map<string, MarketQuote> {
  // Seed from the shared snapshot so a navigation never shows a blank /
  // zero price for tokens we already have a real price for.
  const [quotes, setQuotes] = useState<Snapshot>(() => snapshot);
  // What THIS consumer currently holds a reference on.
  const mineRef = useRef<string[]>([]);
  // Last requested-list length we saw, so we only toast on the EDGE —
  // re-renders that pass the same over-limit list don't spam the user.
  const lastRequestedLenRef = useRef(0);
  const tokensKey = tokens.join(",");

  // Join the shared connection for as long as this component is mounted.
  useEffect(() => {
    const notify: Listener = (snap) => setQuotes(snap);
    listeners.add(notify);
    ensureConnected();
    // Paint whatever the tab already knows, in case the last flush happened
    // before this consumer existed.
    setQuotes(snapshot);
    return () => {
      listeners.delete(notify);
      release(mineRef.current);
      mineRef.current = [];
      syncWire();
      scheduleIdleClose();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Diff this consumer's tokens into the shared refcount whenever they change.
  useEffect(() => {
    const requested = tokens.filter(Boolean);
    // Pre-trim to the cap. We keep the FIRST N tokens (callers pass
    // watchlist order so the user's most-recently-arranged items win) and
    // drop the rest. The dropped tokens never hit the wire — the backend
    // would reject the whole batch otherwise.
    const trimmed = requested.slice(0, MAX_SUBSCRIPTIONS);
    const droppedCount = requested.length - trimmed.length;
    if (droppedCount > 0 && requested.length > lastRequestedLenRef.current) {
      // Only toast when the requested list GREW past the cap, so a
      // steady-state over-limit watchlist toasts once on initial mount
      // and once per additional add — not on every unrelated re-render.
      toast.error(
        `Subscription limit reached (${MAX_SUBSCRIPTIONS}). ${droppedCount} symbol${droppedCount > 1 ? "s" : ""} will not stream — remove some from your watchlist to add new ones.`,
        { duration: 5000 },
      );
    }
    lastRequestedLenRef.current = requested.length;

    const prev = mineRef.current;
    mineRef.current = trimmed;
    // Retain BEFORE releasing: a token this consumer keeps across the change
    // must never touch zero in between, or the diff would unsubscribe it and
    // the next tick for it would never arrive.
    retain(trimmed);
    release(prev);
    syncWire();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tokensKey]);

  return quotes;
}

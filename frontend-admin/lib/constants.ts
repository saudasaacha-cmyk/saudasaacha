export const APP_NAME = process.env.NEXT_PUBLIC_APP_NAME ?? "RIZING BULL Admin";
export const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

/** Derive WS origin from `API_URL` when `NEXT_PUBLIC_WS_URL` is unset —
 *  see the matching helper in `frontend-user/lib/constants.ts` for the
 *  full rationale. Short version: ops keeps forgetting to set
 *  `NEXT_PUBLIC_WS_URL` on the EC2, the build embeds `ws://localhost:8000`,
 *  the admin's live admin-event stream fails silently in production. */
function _deriveWsFromApi(api: string): string {
  if (api.startsWith("https://")) return "wss://" + api.slice("https://".length);
  if (api.startsWith("http://")) return "ws://" + api.slice("http://".length);
  return "ws://localhost:8000";
}
export const WS_URL = process.env.NEXT_PUBLIC_WS_URL ?? _deriveWsFromApi(API_URL);
/**
 * The admin API key — the header that feeds the first of the backend's three
 * admin gates.
 *
 * It used to be `NEXT_PUBLIC_ADMIN_KEY`, which Next inlines into a JS chunk
 * that anyone could download WITHOUT logging in, so the gate was public
 * knowledge and stopped nobody. The backend now hands the key out in the
 * login / refresh response — both of which are keyless by design, so this
 * bootstraps cleanly — and we keep it beside the tokens it travels with.
 *
 * This is a wall against a LEAKED ACCESS TOKEN, which is the common case.
 * It is NOT a wall against a compromised browser: anything that can read the
 * token can read this too. 2FA and the IP allow-list are the controls for
 * that, and neither is on yet.
 *
 * The env var is still read as a fallback so the old behaviour can be
 * restored by putting it back in `.env.local` and rebuilding.
 */
export function adminApiKey(): string {
  if (typeof window === "undefined") return process.env.NEXT_PUBLIC_ADMIN_KEY ?? "";
  return (
    window.localStorage.getItem(STORAGE_KEYS.adminApiKey) ||
    process.env.NEXT_PUBLIC_ADMIN_KEY ||
    ""
  );
}
export function setAdminApiKey(key: string | null | undefined) {
  if (typeof window === "undefined" || !key) return;
  window.localStorage.setItem(STORAGE_KEYS.adminApiKey, key);
}
export function clearAdminApiKey() {
  if (typeof window === "undefined") return;
  window.localStorage.removeItem(STORAGE_KEYS.adminApiKey);
}

export const STORAGE_KEYS = {
  accessToken: "nb.admin.accessToken",
  adminApiKey: "nb.admin.apiKey",
  refreshToken: "nb.admin.refreshToken",
  user: "nb.admin.user",
  // Which of the two sign-in screens this browser last used — see
  // lib/signin-path.ts. Survives logout on purpose: it is what sends a
  // signed-out employee back to /employee-login instead of /login.
  lastPortal: "nb.admin.lastPortal",
} as const;

/**
 * localStorage key for the persisted React Query cache (see
 * `app/providers.tsx`). Lives here rather than next to the provider so
 * the auth store can wipe it without importing a component module —
 * that import would close a cycle (providers → AdminBrandingChrome →
 * authStore). Bump the version to bust every client's cache after a
 * breaking schema change.
 *
 * Anything identity-scoped must be cleared from it when the signed-in
 * admin changes: it survives a browser close, so otherwise one admin's
 * cached lists get rehydrated into the next admin's panel.
 */
export const ADMIN_RQ_CACHE_KEY = "mp-admin-rq-cache-v1";

export const ADMIN_ROUTES = {
  login: "/login",
  dashboard: "/dashboard",
  users: "/users",
  segmentSettings: "/segment-settings/global",
  orders: "/orders",
  positions: "/positions",
  trades: "/trades",
  payinDeposits: "/payin-out/deposits",
  payinWithdrawals: "/payin-out/withdrawals",
  ledger: "/ledger",
  reports: "/reports/users",
  settingsPlatform: "/settings/platform",
  audit: "/audit",
  backup: "/backup",
} as const;

"use client";

import { create } from "zustand";
import { persist } from "zustand/middleware";
import { AdminAuthAPI, clearTokens, setTokens } from "@/lib/api";
import { ADMIN_RQ_CACHE_KEY, STORAGE_KEYS } from "@/lib/constants";
import { clearDashboardSnapshot } from "@/lib/dashboardSnapshot";
import { rememberPortal } from "@/lib/signin-path";
import type { AdminTokenPair, AdminUser } from "@/types";

interface AdminAuthState {
  admin: AdminUser | null;
  hydrated: boolean;
  loading: boolean;
  setHydrated: (v: boolean) => void;
  setSession: (pair: AdminTokenPair) => void;
  login: (identifier: string, password: string, two_fa_code?: string) => Promise<AdminTokenPair>;
  employeeLogin: (identifier: string, password: string, two_fa_code?: string) => Promise<AdminTokenPair>;
  logout: () => Promise<void>;
  // Refresh the persisted `admin` object from GET /admin/auth/me. Run on
  // app boot whenever a valid access token exists in localStorage so the
  // sidebar reflects the latest permissions (e.g. super-admin granted a
  // new perm after the user's last login). Errors are swallowed silently
  // — a 401 means the token is invalid and the next API call will
  // trigger the standard refresh / re-login path.
  refreshMe: () => Promise<void>;
}

export const useAdminAuthStore = create<AdminAuthState>()(
  persist(
    (set, get) => ({
      admin: null,
      hydrated: false,
      loading: false,
      setHydrated: (v) => set({ hydrated: v }),
      setSession: (pair) => {
        // Signing in as a DIFFERENT admin must not inherit the previous
        // one's data. The whole query cache is persisted to localStorage
        // (ADMIN_RQ_CACHE_KEY, 12 h) and rehydrates on load, so without
        // this a sub-admin who signed in after the super admin — on the
        // same browser, without logging out — had the super admin's
        // cached lists painted into their panel until each refetch
        // landed. That is how the super admin's Employees row showed up
        // in a sub-admin's Employee Management.
        //
        // Every identity swap routes through here — the login pages and
        // the four "Login as" flows alike — so this clearing happens once
        // instead of in each caller. The in-memory cache of THIS tab is
        // still the caller's job (`qc.clear()`), since the store has no
        // QueryClient.
        const prevId = get().admin?.id;
        if (prevId && prevId !== pair.admin.id) {
          clearDashboardSnapshot();
          try {
            if (typeof window !== "undefined") {
              window.localStorage.removeItem(ADMIN_RQ_CACHE_KEY);
            }
          } catch {
            // ignore — best-effort cleanup
          }
        }
        setTokens(pair.access_token, pair.refresh_token, pair.admin_api_key);
        // Remember which portal this browser belongs to so a sign-out or
        // an expired session sends them back to the form their
        // credentials actually work on.
        rememberPortal(pair.admin.role === "EMPLOYEE" ? "employee" : "admin");
        set({ admin: pair.admin });
      },
      login: async (identifier, password, two_fa_code) => {
        set({ loading: true });
        try {
          const pair = await AdminAuthAPI.login({ identifier, password, two_fa_code });
          get().setSession(pair);
          return pair;
        } finally {
          set({ loading: false });
        }
      },
      employeeLogin: async (identifier, password, two_fa_code) => {
        set({ loading: true });
        try {
          const pair = await AdminAuthAPI.employeeLogin({ identifier, password, two_fa_code });
          get().setSession(pair);
          return pair;
        } finally {
          set({ loading: false });
        }
      },
      refreshMe: async () => {
        if (typeof window === "undefined") return;
        const tok = window.localStorage.getItem(STORAGE_KEYS.accessToken);
        if (!tok) return;
        try {
          const me = await AdminAuthAPI.me();
          // /me returns the AdminUserOut shape — drop it straight into
          // the admin slot. last_login_at is already iso-string here.
          if (me) {
            set({
              admin: {
                id: me.id,
                user_code: me.user_code,
                email: me.email,
                full_name: me.full_name,
                role: me.role,
                last_login_at: me.last_login_at ?? null,
                admin_permissions: me.admin_permissions ?? null,
                broker_permissions: me.broker_permissions ?? null,
                pnl_share_pct: me.pnl_share_pct ?? null,
                assigned_broker_id: (me as any).assigned_broker_id ?? null,
                brand_name: (me as any).brand_name ?? null,
                logo_url: (me as any).logo_url ?? null,
                custom_domain: (me as any).custom_domain ?? null,
                custom_domain_status: (me as any).custom_domain_status ?? null,
              },
            });
          }
        } catch {
          // Silent — interceptor handles 401s, anything else can wait
          // for the next API call to surface.
        }
      },
      logout: async () => {
        // INSTANT local logout — clear tokens + admin state synchronously
        // so the UI redirects right away. The server-side session
        // invalidation is fired-and-forget so a flaky mobile network
        // never makes the "Sign out" button feel frozen (operator
        // complaint: 3-5 s wait on mobile before the page changed).
        const refresh =
          typeof window !== "undefined"
            ? window.localStorage.getItem(STORAGE_KEYS.refreshToken) ?? undefined
            : undefined;
        clearTokens();
        clearDashboardSnapshot();
        // Wipe the persisted React Query cache so the next admin on this
        // device doesn't see the previous admin's cached user lists /
        // financials restored on load.
        try {
          if (typeof window !== "undefined")
            window.localStorage.removeItem(ADMIN_RQ_CACHE_KEY);
        } catch {
          // ignore — best-effort cleanup
        }
        set({ admin: null });
        // Fire-and-forget — server will also reject the refresh token
        // on its next use thanks to standard rotation, so worst-case
        // we end up with one orphaned refresh row that the cleanup
        // job sweeps away.
        if (refresh) {
          AdminAuthAPI.logout(refresh).catch(() => {
            // Swallow — local logout already completed.
          });
        }
      },
    }),
    {
      name: "nb.admin.auth",
      storage: {
        getItem: (k) => {
          if (typeof window === "undefined") return null;
          const raw = window.localStorage.getItem(k);
          return raw ? JSON.parse(raw) : null;
        },
        setItem: (k, v) => {
          if (typeof window !== "undefined") window.localStorage.setItem(k, JSON.stringify(v));
        },
        removeItem: (k) => {
          if (typeof window !== "undefined") window.localStorage.removeItem(k);
        },
      },
      partialize: (s) => ({ admin: s.admin }) as AdminAuthState,
      onRehydrateStorage: () => (s) => s?.setHydrated(true),
    }
  )
);

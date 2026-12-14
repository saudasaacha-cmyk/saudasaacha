/** User-Agent → something a human can read at a glance.
 *
 * Moved here from `app/(admin)/audit/page.tsx` when the Users table needed the
 * same answer: one copy, so the Audit log and the Users list can never
 * disagree about what a device is. The backend deliberately stores the RAW
 * User-Agent (`User.last_login_user_agent`) and leaves the classifying to
 * this file — a second copy of these patterns in Python would drift the first
 * time the mobile build changes its UA.
 */

/** Lightweight UA → "Chrome on macOS" style summariser. A Device column just
 *  needs a glance-readable hint, not a perfect parse — so no `ua-parser-js`
 *  dep. Picks "iOS app" / "Android app" for our mobile bundle, otherwise
 *  browser-on-OS. */
export function shortDevice(ua: string | null | undefined): string {
  if (!ua) return "—";
  const s = ua;
  // One brand only. The retired token was kept while it was unclear
  // whether APKs built under the old name were in the wild; they are
  // not — no mobile build has shipped yet. The FIRST one must send a
  // user-agent matching this, or every install here reads as "browser".
  if (
    /RizingBull[-\s]?Mobile/i.test(s) ||
    /rizingbull.+(Capacitor|Cordova)/i.test(s)
  ) {
    if (/iPhone|iPad|iOS/i.test(s)) return "iOS app";
    if (/Android/i.test(s)) return "Android app";
    return "Mobile app";
  }
  const browser =
    /Edg\//.test(s) ? "Edge" :
    /Chrome\//.test(s) && !/Chromium/.test(s) ? "Chrome" :
    /Firefox\//.test(s) ? "Firefox" :
    /Safari\//.test(s) ? "Safari" :
    /OPR\//.test(s) ? "Opera" :
    "Browser";
  const os =
    /iPhone|iPad/.test(s) ? "iOS" :
    /Android/.test(s) ? "Android" :
    /Mac OS X|Macintosh/.test(s) ? "macOS" :
    /Windows/.test(s) ? "Windows" :
    /Linux/.test(s) ? "Linux" :
    "";
  return os ? `${browser} on ${os}` : browser;
}

export type DeviceKind = "ios" | "android" | "desktop";

/** Which platform someone logged in FROM, for an at-a-glance icon.
 *
 * Coarser than `shortDevice` on purpose: an iPhone is an iPhone whether they
 * opened the app or Safari, which is the question the Users table asks. The
 * precise string still goes in the tooltip.
 *
 * `null` means we have never seen a login from this account — not "desktop".
 * Treating the two the same would quietly show a browser icon for every user
 * who has not logged in since this field was added.
 */
export function deviceKind(ua: string | null | undefined): DeviceKind | null {
  if (!ua) return null;
  if (/iPhone|iPad|iPod|iOS/i.test(ua)) return "ios";
  if (/Android/i.test(ua)) return "android";
  return "desktop";
}

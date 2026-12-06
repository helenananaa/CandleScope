import type {} from "./desktopWindowManager.js";

/**
 * The desktop app's own session for a protected local-service route, or null outside the
 * desktop app. Its tokens only ever go to the loopback service the app started.
 */
export function managementSession(route: string) {
  const session = typeof window === "undefined" ? null : window.candlescopeDesktop?.getPluginManagementSession?.();
  if (!session || session.sessionToken === session.csrfToken
    || ![session.sessionToken, session.csrfToken].every((value) => typeof value === "string" && value.length >= 32 && value.length <= 256)) return null;
  try {
    const url = new URL(session.apiBase);
    if (!/^(localhost|127\.0\.0\.1|\[::1\])$/.test(url.hostname)
      || !["http:", "https:"].includes(url.protocol) || url.username || url.password
      || url.pathname !== "/api/v2/plugins" || url.search || url.hash) return null;
    return { ...session, base: `${url.origin}${route}` };
  } catch {
    return null;
  }
}

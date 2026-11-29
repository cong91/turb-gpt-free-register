"""Capture, clear, and apply ChatGPT/OpenAI browser session cookies."""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

_ALLOWED_COOKIE_DOMAINS = (
    "chatgpt.com",
    ".chatgpt.com",
    "auth.openai.com",
    ".auth.openai.com",
    "openai.com",
    ".openai.com",
)
_COOKIE_URLS = ["https://chatgpt.com", "https://auth.openai.com"]


def _is_official_cookie_domain(domain: object) -> bool:
    host = str(domain or "").strip().lower()
    if not host:
        return False
    return host in _ALLOWED_COOKIE_DOMAINS or host.endswith((".chatgpt.com", ".openai.com"))


def _normalize_cookie(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    value = str(raw.get("value") or "")
    domain = str(raw.get("domain") or "").strip()
    if not name or not value or not _is_official_cookie_domain(domain):
        return None
    entry: dict[str, object] = {
        "name": name,
        "value": value,
        "domain": domain,
        "path": str(raw.get("path") or "/") or "/",
        "secure": bool(raw.get("secure", False)),
        "httpOnly": bool(raw.get("httpOnly", False)),
    }
    same_site = raw.get("sameSite")
    if isinstance(same_site, str) and same_site.strip():
        entry["sameSite"] = same_site.strip()
    expires = raw.get("expires") if "expires" in raw else raw.get("expiry")
    if isinstance(expires, (int, float)) and expires > 0:
        entry["expires"] = float(expires)
    return entry


def _dedupe_cookies(raw_cookies: list[object]) -> list[dict[str, object]]:
    seen: dict[tuple[str, str, str], dict[str, object]] = {}
    for item in raw_cookies:
        normalized = _normalize_cookie(item)
        if normalized is None:
            continue
        key = (
            str(normalized["domain"]).lower(),
            str(normalized["path"]),
            str(normalized["name"]),
        )
        seen[key] = normalized
    return list(seen.values())


def capture_browser_cookies(driver: Any) -> list[dict[str, object]]:
    """Capture normalized ChatGPT/OpenAI cookies from Playwright or Selenium drivers."""
    if driver is None:
        return []

    # 1. Playwright / CloakBrowser / Roxy Playwright context
    context = getattr(driver, "context", None)
    context_cookies = getattr(context, "cookies", None)
    if callable(context_cookies):
        try:
            raw = context_cookies(_COOKIE_URLS)
            if isinstance(raw, list):
                return _dedupe_cookies(raw)
        except Exception:  # noqa: BLE001 - fall through to Selenium APIs.
            logger.debug("Không đọc được cookies từ Playwright context")

    # 2. Selenium CDP Network.getAllCookies (includes httpOnly across auth.openai.com & chatgpt.com)
    cdp_cmd = getattr(driver, "execute_cdp_cmd", None)
    if callable(cdp_cmd):
        try:
            payload = cdp_cmd("Network.getAllCookies", {})
            raw = payload.get("cookies") if isinstance(payload, dict) else None
            if isinstance(raw, list):
                return _dedupe_cookies(raw)
        except Exception:  # noqa: BLE001 - fall back to driver.get_cookies().
            logger.debug("Không đọc được cookies qua CDP Network.getAllCookies")

    # 3. Standard Selenium get_cookies()
    get_cookies = getattr(driver, "get_cookies", None)
    if callable(get_cookies):
        try:
            raw = get_cookies()
            if isinstance(raw, list):
                return _dedupe_cookies(raw)
        except Exception:  # noqa: BLE001 - cookie capture is best-effort.
            logger.debug("Không đọc được cookies từ Selenium driver")

    return []


def clear_browser_cookies(driver: Any) -> None:
    """Clear browser cookies cleanly across Selenium and Playwright adapters."""
    if driver is None:
        return
    context = getattr(driver, "context", None)
    ctx_clear = getattr(context, "clear_cookies", None)
    if callable(ctx_clear):
        try:
            ctx_clear()
            return
        except Exception:  # noqa: BLE001
            logger.debug("context.clear_cookies() thất bại")
    cdp_cmd = getattr(driver, "execute_cdp_cmd", None)
    if callable(cdp_cmd):
        try:
            cdp_cmd("Network.clearBrowserCookies", {})
            return
        except Exception:  # noqa: BLE001 - fall back to driver.clear_cookies().
            logger.debug("CDP Network.clearBrowserCookies thất bại")
    clear_fn = getattr(driver, "clear_cookies", None)
    if callable(clear_fn):
        try:
            clear_fn()
            return
        except Exception:  # noqa: BLE001
            logger.debug("driver.clear_cookies() thất bại")
    delete_fn = getattr(driver, "delete_all_cookies", None)
    if callable(delete_fn):
        try:
            delete_fn()
        except Exception:  # noqa: BLE001
            logger.debug("driver.delete_all_cookies() thất bại")


def _normalize_same_site(value: object) -> str | None:
    raw = str(value or "").strip().lower()
    if raw == "strict":
        return "Strict"
    if raw == "lax":
        return "Lax"
    if raw in {"none", "no_restriction"}:
        return "None"
    return None


def _to_browser_cookie_payload(cookie: dict[str, object]) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": str(cookie["name"]),
        "value": str(cookie["value"]),
        "domain": str(cookie["domain"]),
        "path": str(cookie.get("path") or "/") or "/",
        "secure": bool(cookie.get("secure", False)),
        "httpOnly": bool(cookie.get("httpOnly", False)),
    }
    same_site = _normalize_same_site(cookie.get("sameSite"))
    if same_site is not None:
        payload["sameSite"] = same_site
        if same_site == "None":
            payload["secure"] = True
    expires = cookie.get("expires")
    if isinstance(expires, (int, float)) and expires > 0:
        payload["expires"] = float(expires)
    return payload


def apply_browser_cookies(driver: Any, cookies: object) -> int:
    """Inject saved ChatGPT/OpenAI cookies into a Playwright or Selenium browser."""
    if driver is None or not isinstance(cookies, list) or not cookies:
        return 0
    normalized = _dedupe_cookies(cookies)
    if not normalized:
        return 0
    payloads = [_to_browser_cookie_payload(item) for item in normalized]

    # 1. Playwright / CloakBrowser / Browser Use / Skyvern context
    context = getattr(driver, "context", None)
    add_cookies = getattr(context, "add_cookies", None)
    if callable(add_cookies):
        try:
            add_cookies(payloads)
            return len(payloads)
        except Exception:  # noqa: BLE001 - fall back to per-cookie insertion.
            applied = 0
            for item in payloads:
                try:
                    add_cookies([item])
                    applied += 1
                except Exception:  # noqa: BLE001
                    logger.debug("Bỏ qua cookie Playwright không hợp lệ: %s", item.get("name"))
            return applied

    # 2. Selenium CDP Network.setCookies (works before navigation across all domains + httpOnly)
    cdp_cmd = getattr(driver, "execute_cdp_cmd", None)
    if callable(cdp_cmd):
        try:
            cdp_cmd("Network.setCookies", {"cookies": payloads})
            return len(payloads)
        except Exception:  # noqa: BLE001 - fall back to per-cookie CDP call.
            applied = 0
            for item in payloads:
                try:
                    result = cdp_cmd("Network.setCookie", item)
                    if not isinstance(result, dict) or result.get("success", True):
                        applied += 1
                except Exception:  # noqa: BLE001
                    logger.debug("Bỏ qua cookie CDP không hợp lệ: %s", item.get("name"))
            if applied:
                return applied

    # 3. Standard Selenium driver.add_cookie() fallback
    add_cookie = getattr(driver, "add_cookie", None)
    if callable(add_cookie):
        applied = 0
        for item in payloads:
            sel_cookie: dict[str, object] = {
                "name": item["name"],
                "value": item["value"],
                "domain": item["domain"],
                "path": item["path"],
                "secure": item["secure"],
                "httpOnly": item["httpOnly"],
            }
            if "sameSite" in item:
                sel_cookie["sameSite"] = item["sameSite"]
            if "expires" in item:
                sel_cookie["expiry"] = int(float(item["expires"]))
            try:
                add_cookie(sel_cookie)
                applied += 1
            except Exception:  # noqa: BLE001
                logger.debug("Bỏ qua cookie Selenium không hợp lệ: %s", item.get("name"))
        return applied

    return 0


def apply_session_cookies(http_session: Any, cookies: object) -> int:
    """Seed a BrowserSession (or curl_cffi Session) with saved ChatGPT/OpenAI cookies."""
    if not isinstance(cookies, list) or not cookies:
        return 0
    target = getattr(http_session, "session", http_session)
    jar = getattr(target, "cookies", None)
    if jar is None:
        return 0
    setter = getattr(jar, "set", None)
    applied = 0
    for item in cookies:
        normalized = _normalize_cookie(item)
        if normalized is None:
            continue
        name = str(normalized["name"])
        value = str(normalized["value"])
        domain = str(normalized["domain"])
        path = str(normalized["path"])
        try:
            if callable(setter):
                setter(name, value, domain=domain, path=path)
                applied += 1
            elif isinstance(jar, dict):
                jar[name] = value
                applied += 1
        except Exception:  # noqa: BLE001
            logger.debug("Bỏ qua cookie không hợp lệ: %s", name)
            continue
    return applied

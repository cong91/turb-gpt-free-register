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
            return
        except Exception:  # noqa: BLE001
            logger.debug("driver.delete_all_cookies() thất bại")
    context = getattr(driver, "context", None)
    ctx_clear = getattr(context, "clear_cookies", None)
    if callable(ctx_clear):
        try:
            ctx_clear()
        except Exception:  # noqa: BLE001
            logger.debug("context.clear_cookies() thất bại")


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

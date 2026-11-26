"""Browser-backed HTTP transports that reuse an authenticated browser session."""
import json
from typing import Any, Protocol
from urllib.parse import urlparse


class _BrowserResponse:
    def __init__(self, response):
        self.status_code = int(getattr(response, "status", 0) or 0)
        text = getattr(response, "text", "")
        self.text = text() if callable(text) else str(text or "")
        self._response = response
        self.url = str(getattr(response, "url", "") or "")

    def json(self):
        return self._response.json()

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text[:500]}")


class _ScriptResponse:
    def __init__(self, payload: dict):
        self.status_code = int(payload.get("status") or 0)
        self.text = str(payload.get("text") or "")
        self.url = str(payload.get("url") or "")
        self._data = payload.get("json")

    def json(self):
        if self._data is not None:
            return self._data
        return json.loads(self.text or "{}")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text[:500]}")


def _json_object_response(response, *, action: str) -> dict:
    """Decode a browser API response without exposing its body in errors."""
    try:
        payload = response.json()
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            f"{action} response is not JSON: "
            f"status={getattr(response, 'status_code', 0)} "
            f"url={str(getattr(response, 'url', '') or '').split('?', 1)[0].split('#', 1)[0][:160]}"
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeError(  # noqa: TRY004 - public transport errors preserve the existing API contract.
            f"{action} response is not a JSON object: "
            f"status={getattr(response, 'status_code', 0)}"
        )
    return payload


def _browser_script_timeout(driver) -> int:
    """取浏览器脚本超时预算；Selenium 4 WebDriver 没有 script_timeout 属性时回退到配置值。"""
    value = getattr(driver, "script_timeout", None)
    try:
        timeout = int(value) if value else 0
    except (TypeError, ValueError):
        timeout = 0
    if timeout > 0:
        return timeout
    from config import roxybrowser as _roxy_cfg

    return max(1, int(getattr(_roxy_cfg, "ROXY_SCRIPT_TIMEOUT", _roxy_cfg.ROXY_SELENIUM_TIMEOUT)))


class BrowserPageTransport:
    """用 Selenium 页面 fetch 执行同源 API 请求，保持当前浏览器登录态。"""

    def __init__(self, driver):
        self.driver = driver
        self.device_id = ""
        try:
            cookie = self.driver.get_cookie("oai-did") or {}
            self.device_id = str(cookie.get("value") or "")
        except Exception:  # noqa: BLE001, S110
            pass

    def navigator_language(self) -> str:
        try:
            return str(self.driver.execute_script("return navigator.language") or "en-US")
        except Exception:  # noqa: BLE001
            return "en-US"

    def js_timezone_offset_min(self) -> int:
        try:
            return int(self.driver.execute_script("return new Date().getTimezoneOffset()") or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _request(
        self,
        method: str,
        url: str,
        headers: dict | None = None,
        data: str | None = None,
        *,
        allow_redirects: bool = True,
    ):
        current_url = str(getattr(self.driver, "current_url", "") or "")
        if current_url and urlparse(current_url).netloc != urlparse(url).netloc:
            self.driver.get(url)
        timeout = _browser_script_timeout(self.driver)
        script = f"""
        const done = arguments[arguments.length - 1];
        const method = arguments[0];
        const url = arguments[1];
        const headers = arguments[2] || {{}};
        const body = arguments[3];
        const controller = typeof AbortController === 'function' ? new AbortController() : null;
        const options = {{method, headers, body, credentials: 'include', redirect: arguments[4]}};
        if (controller) options.signal = controller.signal;
        let settled = false;
        const finish = value => {{
          if (settled) return;
          settled = true;
          done(value);
        }};
        const timer = setTimeout(() => {{
          try {{ if (controller) controller.abort(); }} catch (_) {{}}
          finish({{status: 0, url: url, text: 'browser fetch timeout', json: null}});
        }}, {max(1, timeout - 1) * 1000});
        fetch(url, options)
          .then(async response => {{
            const text = await response.text();
            let json = null;
            try {{ json = text ? JSON.parse(text) : null; }} catch (_) {{}}
            finish({{status: response.status, url: response.url, text, json}});
          }})
          .catch(error => finish({{status: 0, url: url, text: String(error), json: null}}))
          .finally(() => {{ try {{ clearTimeout(timer); }} catch (_) {{}} }});
        """
        set_timeout = getattr(self.driver, "set_script_timeout", None)
        previous_timeout = None
        if callable(set_timeout):
            try:
                previous_timeout = getattr(self.driver, "script_timeout", None)
                set_timeout(timeout)
            except Exception:  # noqa: BLE001
                previous_timeout = None
        try:
            payload = self.driver.execute_async_script(
                script, method, url, headers or {}, data, "follow" if allow_redirects else "error",
            )
        finally:
            if callable(set_timeout) and previous_timeout is not None:
                try:
                    set_timeout(previous_timeout)
                except Exception:  # noqa: BLE001, S110
                    pass
        return _ScriptResponse(payload or {"status": 0, "text": "browser request returned no response"})

    def get(self, url: str, headers: dict | None = None, **kwargs):
        return self._request("GET", url, headers=headers)

    def post(self, url: str, headers: dict | None = None, **kwargs):
        return self._request(
            "POST", url, headers=headers, data=kwargs.get("data"),
            allow_redirects=kwargs.get("allow_redirects", True),
        )

    def get_nextauth_headers(self, referer: str = "https://chatgpt.com/") -> dict:
        return {"accept": "*/*", "content-type": "application/json", "referer": referer}

    def get_chatgpt_headers(self, referer: str = "https://chatgpt.com/login") -> dict:
        return {"accept": "*/*", "content-type": "application/json", "referer": referer}

    def get_auth_headers(self, referer: str = "https://auth.openai.com/create-account/password") -> dict:
        return {"accept": "application/json", "content-type": "application/json", "origin": "https://auth.openai.com", "referer": referer}

    def get_auth_navigate_headers(self, referer: str = "https://chatgpt.com/") -> dict:
        return {"accept": "text/html,application/xhtml+xml", "referer": referer}

    def get_chatgpt_navigate_headers(self, referer: str = "https://chatgpt.com/") -> dict:
        return {"accept": "text/html,application/xhtml+xml", "referer": referer}

    def navigate(self, url: str, referer: str | None = None) -> None:
        self.driver.get(url)


class BrowserSessionTransport(Protocol):
    """Minimal transport contract shared by Selenium and Playwright adapters."""

    def get_nextauth_headers(self, referer: str = "https://chatgpt.com/") -> dict: ...

    def get(self, url: str, headers: Any = None, **kwargs): ...


class BrowserContextTransport:
    """用已登录 Playwright context 执行同源 API 请求，保持原浏览器 Cookie。"""

    def __init__(self, context, page):
        self.context = context
        self.page = page
        self.device_id = self._read_cookie("oai-did") or ""

    def _read_cookie(self, name: str) -> str:
        try:
            cookies = self.context.cookies(["https://chatgpt.com", "https://auth.openai.com"])
            for cookie in cookies:
                if cookie.get("name") == name:
                    return str(cookie.get("value") or "")
        except Exception:  # noqa: BLE001, S110
            pass
        return ""

    def navigator_language(self) -> str:
        try:
            return str(self.page.evaluate("() => navigator.language") or "en-US")
        except Exception:  # noqa: BLE001
            return "en-US"

    def js_timezone_offset_min(self) -> int:
        try:
            return int(self.page.evaluate("() => new Date().getTimezoneOffset()") or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _headers(self, headers: dict | None) -> dict:
        out = dict(headers or {})
        out.setdefault("accept", "*/*")
        out.setdefault("origin", "https://chatgpt.com")
        out.setdefault("user-agent", "Mozilla/5.0")
        if self.device_id:
            out.setdefault("oai-device-id", self.device_id)
        return out

    def get(self, url: str, headers: dict | None = None, **kwargs):
        response = self.context.request.get(
            url,
            headers=self._headers(headers),
            timeout=int(float(kwargs.get("timeout", 30)) * 1000),
            fail_on_status_code=False,
        )
        return _BrowserResponse(response)

    def post(self, url: str, headers: dict | None = None, **kwargs):
        redirect_options = {"max_redirects": 0} if kwargs.get("allow_redirects") is False else {}
        response = self.context.request.post(
            url,
            headers=self._headers(headers),
            data=kwargs.get("data"),
            timeout=int(float(kwargs.get("timeout", 30)) * 1000),
            fail_on_status_code=False,
            **redirect_options,
        )
        return _BrowserResponse(response)

    def get_nextauth_headers(self, referer: str = "https://chatgpt.com/") -> dict:
        return {"accept": "*/*", "content-type": "application/json", "referer": referer}

    def get_chatgpt_headers(self, referer: str = "https://chatgpt.com/login") -> dict:
        return {"accept": "*/*", "content-type": "application/json", "referer": referer}

    def get_auth_headers(self, referer: str = "https://auth.openai.com/create-account/password") -> dict:
        return {"accept": "application/json", "content-type": "application/json", "origin": "https://auth.openai.com", "referer": referer}

    def get_auth_navigate_headers(self, referer: str = "https://chatgpt.com/") -> dict:
        return {"accept": "text/html,application/xhtml+xml", "referer": referer}

    def get_chatgpt_navigate_headers(self, referer: str = "https://chatgpt.com/") -> dict:
        return {"accept": "text/html,application/xhtml+xml", "referer": referer}

    def navigate(self, url: str, referer: str | None = None) -> None:
        self.page.goto(url, wait_until="domcontentloaded")

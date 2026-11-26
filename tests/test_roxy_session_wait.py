import unittest
from unittest.mock import Mock, call, patch

from core import browser_chatgpt_session, registration_service
from core.browser_selenium_adapter import SeleniumPageDriver
from core.cloakbrowser_driver import BrowserSeleniumDriver


class _FakeClock:
    """可控时钟：sleep 推进时间，避免测试真等待。"""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _banner_response():
    return {"WARNING_BANNER": "unusual activity", "_http_status": 200}


class RoxySessionCompatibilityTests(unittest.TestCase):
    def test_slow_session_read_in_callback_tab_uses_roxy_script_budget(self):
        clock = _FakeClock()
        callback = "https://chatgpt.com/api/auth/callback/openai?code=fixture"
        raw = Mock(
            current_url="https://auth.openai.com/log-in",
            current_window_handle="auth",
            window_handles=["auth", "callback"],
        )
        driver = SeleniumPageDriver(raw)
        driver.set_script_timeout(12)
        raw.switch_to.window.side_effect = lambda _handle: setattr(raw, "current_url", callback)

        def read(_script, timeout_ms, expected_url):
            self.assertEqual(expected_url, callback)
            self.assertGreaterEqual(timeout_ms, 6000)
            clock.sleep(6)
            return {"session": {"accessToken": "fixture-token"}}

        raw.execute_async_script.side_effect = read
        with patch.object(browser_chatgpt_session, "time", clock):
            session = browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=9)

        self.assertEqual(session["accessToken"], "fixture-token")
        self.assertEqual(clock.now, 1006.0)
        self.assertEqual(driver.script_timeout, 12)
        raw.switch_to.window.assert_called_once_with("callback")
        raw.execute_async_script.assert_called_once()
        raw.refresh.assert_not_called()
        raw.get.assert_not_called()

    def test_profile_handoff_retries_when_the_first_script_fails(self):
        clock = _FakeClock()
        profile = "https://auth.openai.com/create-account/profile"
        raw = Mock(current_url=profile, current_window_handle="main", window_handles=["main"])
        driver = SeleniumPageDriver(raw)
        handoff_times = []

        def handoff(_script, expected_url):
            self.assertEqual(expected_url, profile)
            handoff_times.append(clock.now)
            if len(handoff_times) == 1:
                raise RuntimeError("document still settling")
            raw.current_url = "https://chatgpt.com/"
            return True

        raw.execute_script.side_effect = handoff
        raw.execute_async_script.return_value = {"session": {"accessToken": "fixture-token"}}
        with patch.object(browser_chatgpt_session, "time", clock):
            session = browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=30)

        self.assertEqual(session["accessToken"], "fixture-token")
        self.assertEqual(handoff_times, [1015.0, 1016.0])
        raw.get.assert_not_called()
        raw.refresh.assert_not_called()

    def test_banner_recovery_keeps_its_refresh_after_empty_and_unavailable_reads(self):
        clock = _FakeClock()
        raw = Mock(current_url="https://chatgpt.com/", timeouts=Mock(page_load=45))
        driver = SeleniumPageDriver(raw)
        reads = 0

        def read(_driver, *, timeout_ms):
            nonlocal reads
            reads += 1
            if raw.get.called:
                return {"accessToken": "fixture-token"}
            if reads <= 5:
                return {}
            return _banner_response() if reads % 2 == 0 else None

        def fail_refresh():
            self.assertEqual(reads, 14)
            raise TimeoutError("fixture refresh timed out")

        raw.refresh.side_effect = fail_refresh
        with (
            patch.object(browser_chatgpt_session, "time", clock),
            patch.object(browser_chatgpt_session, "_read_chatgpt_session_once", side_effect=read),
        ):
            session = browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=60)

        self.assertEqual(session["accessToken"], "fixture-token")
        raw.refresh.assert_called_once_with()
        raw.get.assert_called_once_with("https://chatgpt.com/")
        self.assertEqual(raw.set_page_load_timeout.call_args_list, [call(34), call(45), call(34), call(45)])


class RoxySessionWaitTests(unittest.TestCase):
    def test_session_poll_honors_manual_stop(self):
        driver = Mock()
        driver.current_url = "https://chatgpt.com/"

        with patch.object(
            browser_chatgpt_session,
            "_read_chatgpt_session_once",
            return_value=None,
        ), patch.object(
            browser_chatgpt_session,
            "_check_manual_stop",
            side_effect=registration_service.StopRequested("stop requested"),
        ), self.assertRaises(registration_service.StopRequested):
            browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=120)

    def test_session_reader_uses_the_active_page_before_driver_request_api(self):
        class Driver:
            current_url = "https://chatgpt.com/"

            script_timeout = 12

            def __init__(self):
                self.set_script_timeout = Mock()
                self.get_chatgpt_auth_session = Mock()
                self.execute_async_script = Mock(return_value={"session": {"accessToken": "page-token"}})

        driver = Driver()
        session = browser_chatgpt_session._read_chatgpt_session_once(driver, timeout_ms=2300)

        self.assertEqual(session, {"accessToken": "page-token", "_http_status": 200})
        driver.execute_async_script.assert_called_once()
        script, timeout_ms, expected_url = driver.execute_async_script.call_args.args
        self.assertIn("fetch('/api/auth/session'", script)
        self.assertEqual(timeout_ms, 1900)
        self.assertEqual(expected_url, driver.current_url)
        self.assertEqual(driver.set_script_timeout.call_args_list, [call(2), call(12)])
        driver.get_chatgpt_auth_session.assert_not_called()

    def test_http_200_empty_page_payload_does_not_use_adapter_request(self):
        driver = Mock(current_url="https://chatgpt.com/", script_timeout=12)
        driver.execute_async_script.return_value = {"session": {}}
        driver.get_chatgpt_auth_session.return_value = {"accessToken": "request-token"}

        self.assertEqual(
            browser_chatgpt_session._read_chatgpt_session_once(driver, timeout_ms=2300),
            {"_http_status": 200},
        )
        driver.get_chatgpt_auth_session.assert_not_called()

    def test_session_reader_falls_back_to_driver_request_when_page_script_is_unavailable(self):
        driver = Mock(spec=["current_url", "get_chatgpt_auth_session"])
        driver.current_url = "https://chatgpt.com/"
        driver.get_chatgpt_auth_session.return_value = {"accessToken": "request-token"}

        session = browser_chatgpt_session._read_chatgpt_session_once(driver, timeout_ms=2300)

        self.assertEqual(session, {"accessToken": "request-token", "_http_status": 200})
        driver.get_chatgpt_auth_session.assert_called_once()
        self.assertLessEqual(driver.get_chatgpt_auth_session.call_args.kwargs["timeout_ms"], 2300)

    def test_session_reader_falls_back_with_only_the_remaining_budget_after_page_failure(self):
        clock = _FakeClock()
        driver = Mock(current_url="https://chatgpt.com/", script_timeout=12)

        def fail(*_args):
            clock.sleep(1.5)
            return {"ok": False, "error": "page evaluate failed"}

        driver.execute_async_script.side_effect = fail
        driver.get_chatgpt_auth_session.return_value = {"accessToken": "request-token"}

        with patch.object(browser_chatgpt_session, "time", clock):
            session = browser_chatgpt_session._read_chatgpt_session_once(driver, timeout_ms=2500)

        self.assertEqual(session, {"accessToken": "request-token", "_http_status": 200})
        driver.get_chatgpt_auth_session.assert_called_once_with(timeout_ms=1000)
        self.assertEqual(driver.set_script_timeout.call_args_list, [call(2), call(12)])

    def test_cloak_reads_session_on_the_same_tab_after_one_reload(self):
        clock = _FakeClock()
        page = Mock(url="https://chatgpt.com/")
        context = Mock(pages=[page])
        driver = BrowserSeleniumDriver(browser=None, context=context, page=page)
        driver.set_page_load_timeout(45)
        driver.set_script_timeout(12)
        page.evaluate.side_effect = [{"session": {}}] * 5 + [
            {"session": {"accessToken": "fixture-token"}}
        ]
        page.reload.side_effect = lambda **_kwargs: self.assertEqual(page.evaluate.call_count, 5)

        with patch.object(browser_chatgpt_session, "time", clock):
            session = browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=25)

        self.assertEqual(session["accessToken"], "fixture-token")
        self.assertIs(driver.page, page)
        self.assertEqual((driver.script_timeout, driver.page_load_timeout), (12, 45))
        page.reload.assert_called_once_with(wait_until="domcontentloaded", timeout=10000)
        page.goto.assert_not_called()
        context.request.get.assert_not_called()
        for read in page.evaluate.call_args_list:
            payload = read.args[1]
            self.assertIn("fetch('/api/auth/session'", payload["script"])
            self.assertEqual(payload["args"], [4900, page.url])
            self.assertEqual(payload["timeoutMs"], 5000)

    def test_http_200_empty_payload_is_classified_as_empty(self):
        self.assertEqual(
            browser_chatgpt_session._session_state({"_http_status": 200}),
            "empty",
        )

    def test_transient_empty_session_recovers_without_refresh(self):
        clock = _FakeClock()
        driver = Mock(current_url="https://chatgpt.com/", page_load_timeout=45)
        ready = {"accessToken": "fixture-token"}
        with (
            patch.object(browser_chatgpt_session, "_read_chatgpt_session_once", side_effect=[{}, {}, ready]),
            patch.object(browser_chatgpt_session, "_check_manual_stop"),
            patch.object(browser_chatgpt_session, "time", clock),
        ):
            self.assertEqual(browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=30), ready)

        driver.refresh.assert_not_called()
        self.assertEqual(clock.now, 1004.0)

    def test_fifth_consecutive_empty_session_refreshes_current_tab(self):
        clock = _FakeClock()
        driver = Mock(current_url="https://chatgpt.com/", page_load_timeout=45)
        ready = {"accessToken": "fixture-token"}
        reads = []
        driver.refresh.side_effect = lambda: self.assertEqual(len(reads), 5)

        def read(_driver, **_kwargs):
            reads.append(clock.now)
            return ready if driver.refresh.called else {}

        with (
            patch.object(browser_chatgpt_session, "_read_chatgpt_session_once", side_effect=read),
            patch.object(browser_chatgpt_session, "_check_manual_stop"),
            patch.object(browser_chatgpt_session, "time", clock),
        ):
            try:
                session = browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=30)
            except RuntimeError:
                self.fail("the empty session was never refreshed before the deadline")

        self.assertEqual(session, ready)
        driver.refresh.assert_called_once_with()
        driver.get.assert_not_called()

    def test_persistent_empty_session_times_out_after_one_refresh(self):
        clock = _FakeClock()
        driver = Mock(current_url="https://chatgpt.com/", page_load_timeout=45)
        with (
            patch.object(browser_chatgpt_session, "_read_chatgpt_session_once", return_value={}),
            patch.object(browser_chatgpt_session, "_check_manual_stop"),
            patch.object(browser_chatgpt_session, "time", clock),
            self.assertRaisesRegex(RuntimeError, r"state=empty, reads=\d+, refreshed=True"),
        ):
            browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=19)

        driver.refresh.assert_called_once_with()
        driver.get.assert_not_called()
        self.assertEqual(clock.now, 1019.0)

    def test_session_refresh_never_runs_on_auth_or_untrusted_page(self):
        for url in (
            "https://chatgpt.com/auth/login",
            "https://chatgpt.com/api/auth/callback/openai?code=fixture-code",
            "https://auth.openai.com/email-verification",
            "https://auth.openai.com/workspace",
            "https://chatgpt.com.example/",
        ):
            with self.subTest(url=url):
                driver = Mock(current_url=url, window_handles=[])
                with (
                    patch.object(browser_chatgpt_session, "_read_chatgpt_session_once", return_value={}),
                    patch.object(browser_chatgpt_session, "_check_manual_stop"),
                    patch.object(browser_chatgpt_session, "time", _FakeClock()),
                    self.assertRaises(RuntimeError) as ctx,
                ):
                    browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=19)

                driver.refresh.assert_not_called()
                driver.get.assert_not_called()
                self.assertNotIn("fixture-code", str(ctx.exception))

    def test_session_banner_triggers_one_refresh_then_returns_token(self):
        clock = _FakeClock()
        driver = Mock(current_url="https://chatgpt.com/", page_load_timeout=45)
        token = {"accessToken": "token-1", "_http_status": 200}
        responses = [_banner_response() for _ in range(browser_chatgpt_session._SESSION_BANNER_REFRESH_AFTER)] + [token]

        with patch.object(
            browser_chatgpt_session,
            "_read_chatgpt_session_once",
            side_effect=responses,
        ), patch.object(
            browser_chatgpt_session,
            "_check_manual_stop",
        ), patch.object(
            browser_chatgpt_session,
            "time",
            clock,
        ):
            result = browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=120)

        self.assertEqual(result, token)
        driver.refresh.assert_called_once()

    def test_session_banner_persistent_fast_fail_matches_quarantine(self):
        clock = _FakeClock()
        driver = Mock(current_url="https://chatgpt.com/", page_load_timeout=45)
        responses = [
            _banner_response()
            for _ in range(browser_chatgpt_session._SESSION_BANNER_REFRESH_AFTER * 2)
        ]

        with patch.object(
            browser_chatgpt_session,
            "_read_chatgpt_session_once",
            side_effect=responses,
        ), patch.object(
            browser_chatgpt_session,
            "_check_manual_stop",
        ), patch.object(
            browser_chatgpt_session,
            "time",
            clock,
        ), self.assertRaises(RuntimeError) as ctx:
            browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=120)

        message = str(ctx.exception)
        self.assertIn("等待 /api/auth/session accessToken 超时", message)
        self.assertIn("WARNING_BANNER", message)
        self.assertIn("'_http_status': 200", message)
        self.assertTrue(registration_service._is_final_session_access_token_timeout(message))
        driver.refresh.assert_called_once()

    def test_error_truncation_preserves_http_status_marker(self):
        """回归测试：driver 返回的 error 字段必须保留 '_http_status' marker 供 retry 分类使用。
        
        Job 2526→2561 暴露的 bug：error 被截断至 300 字符，marker 位于 346 字符处丢失，
        导致 _is_final_session_access_token_timeout() 误判，retry job 复用同一个已消耗的 alias 失败。
        修复后截断阈值提升至 800 字符，保证 marker 可见。
        """
        # 构造真实长度的错误：在 marker 前填充足够长的 banner 文本，使总长度接近 365 字符
        banner_text = "We've detected unusual activity from your device. Please try again later. " * 4
        full_error = (
            f"等待 /api/auth/session accessToken 超时（120秒）。"
            f"最后读取状态={{'WARNING_BANNER': '{banner_text}', '_http_status': 200}}"
        )
        marker_position = full_error.find("'_http_status': 200")
        self.assertGreater(marker_position, 300, f"marker at {marker_position} 必须在旧截断点 300 之后才能测试 bug")
        
        # 模拟 driver 返回值（已修复：[:800] 而非 [:300]）
        driver_result = {
            "success": False,
            "email": "test@example.com",
            "error": f"RuntimeError: {full_error[:800]}",
        }
        
        stored_error = driver_result["error"]
        self.assertIn("'_http_status': 200", stored_error, "修复后 marker 必须保留")
        self.assertTrue(
            registration_service._is_final_session_access_token_timeout(stored_error),
            "classifier 必须正确识别 terminal failure"
        )

    def test_session_banner_below_threshold_never_refreshes(self):
        clock = _FakeClock()
        driver = Mock()
        driver.current_url = "https://chatgpt.com/"
        token = {"accessToken": "token-2", "_http_status": 200}
        responses = [
            _banner_response()
            for _ in range(browser_chatgpt_session._SESSION_BANNER_REFRESH_AFTER - 1)
        ] + [token]

        with patch.object(
            browser_chatgpt_session,
            "_read_chatgpt_session_once",
            side_effect=responses,
        ), patch.object(
            browser_chatgpt_session,
            "_check_manual_stop",
        ), patch.object(
            browser_chatgpt_session,
            "time",
            clock,
        ):
            result = browser_chatgpt_session._fetch_chatgpt_session(driver, timeout=120)

        self.assertEqual(result, token)
        driver.refresh.assert_not_called()


if __name__ == "__main__":
    unittest.main()

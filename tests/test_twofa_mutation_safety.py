import traceback
import unittest
from unittest.mock import Mock, call, patch

from core.account_security import TwofaChangeInput, change_twofa_in_browser
from core.browser_transport import (
    BrowserContextTransport,
    BrowserPageTransport,
    _ScriptResponse,
)
from core.twofa_setup import _activate_totp, setup_2fa

INFO_URL = "https://chatgpt.com/backend-api/accounts/mfa_info"
DISABLE_URL = "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house"
SECRET = "AAAAAAAAAAAAAAAAAAAAAAAA"


def _response(status, url, payload=None, text=""):
    return _ScriptResponse({"status": status, "url": url, "json": payload, "text": text})


def _transport():
    transport = Mock()
    transport.device_id = "device"
    transport.navigator_language.return_value = "en-US"
    transport.get_chatgpt_headers.side_effect = lambda **_kwargs: {}
    return transport


class TwofaDisableMutationSafetyTests(unittest.TestCase):
    def setUp(self):
        identity = patch("core.account_security._require_browser_token_identity", return_value="stored-token")
        self.identity = identity.start()
        self.addCleanup(identity.stop)
        self.driver = Mock(current_url="https://chatgpt.com/")
        self.item = TwofaChangeInput("user@example.com", "password", SECRET)
        self.transport = _transport()
        self.info = _response(200, INFO_URL, {"factors": {"totp": [{"id": "factor"}]}})
        self.disabled = _response(200, DISABLE_URL, {})

    def _change(self):
        return change_twofa_in_browser(
            self.driver, self.item, access_token="stored-token", allow_oauth_fallback=False,
        )

    def test_lookup_401_reauthenticates_before_first_disable(self):
        self.identity.side_effect = ["stored-token", "fresh-token", "fresh-token"]
        self.transport.get.side_effect = [
            _response(401, INFO_URL, {}, text="expired"), self.info,
        ]
        self.transport.post.return_value = self.disabled
        with (
            patch("core.account_security.BrowserPageTransport", return_value=self.transport),
            patch("core.account_security._login_and_get_access_token", return_value="fresh-token") as login,
            patch("core.account_security.setup_2fa_in_page", return_value="NEWSECRET") as setup,
        ):
            result = self._change()

        self.assertTrue(result["ok"])
        self.assertEqual(result["access_token"], "fresh-token")
        login.assert_called_once_with(self.driver, self.item)
        self.assertEqual(self.identity.call_args_list, [
            call(self.driver, self.item, allow_empty=True),
            call(self.driver, self.item, None),
            call(self.driver, self.item),
        ])
        self.assertEqual(
            [request.kwargs["headers"]["authorization"] for request in self.transport.get.call_args_list],
            ["Bearer stored-token", "Bearer fresh-token"],
        )
        self.transport.post.assert_called_once()
        self.assertEqual(self.transport.post.call_args.kwargs["headers"]["authorization"], "Bearer fresh-token")
        setup.assert_called_once_with(
            self.driver, self.item.email, access_token="fresh-token", retry_enroll=False,
        )

    def test_disable_401_does_not_retry_or_start_another_mutation(self):
        self.transport.get.return_value = self.info
        self.transport.post.return_value = _response(
            401, DISABLE_URL, {}, text="stored-token password AAAAAAAAAAAAAAAAAAAAAAAA 654321",
        )
        with (
            patch("core.account_security.BrowserPageTransport", return_value=self.transport),
            patch("core.account_security._login_and_get_access_token") as login,
            patch("core.account_security._oauth_login_and_get_access_token") as oauth,
            patch("core.account_security.setup_2fa_in_page") as setup,
            self.assertLogs("core.account_security", level="INFO") as logged,
        ):
            result = self._change()

        self.assertFalse(result["ok"])
        self.assertFalse(result["remote_disabled"])
        self.assertIsNot(result.get("remote_change_not_started"), True)
        self.assertIsNot(result.get("activation_not_submitted"), True)
        self.assertNotIn("access_token", result)
        self.identity.assert_called_once_with(self.driver, self.item, allow_empty=True)
        self.transport.post.assert_called_once()
        self.assertFalse(self.transport.post.call_args.kwargs["allow_redirects"])
        login.assert_not_called()
        oauth.assert_not_called()
        setup.assert_not_called()
        for secret in ("stored-token", self.item.password, SECRET, "654321"):
            self.assertNotIn(secret, repr(result) + " ".join(logged.output))

    def test_ambiguous_disable_is_not_repeated_or_followed_by_login(self):
        failures = (
            TimeoutError("timed out after sending"),
            ConnectionError("connection reset"),
            RuntimeError("HTTP 401 from an unknown source"),
            _response(0, DISABLE_URL, {}, text="browser fetch timeout"),
            _response(503, DISABLE_URL, {}, text="service unavailable"),
            _response(401, "https://chatgpt.com/login", {}, text="redirected"),
            _response(403, DISABLE_URL, {}, text="forbidden"),
        )
        for failure in failures:
            with self.subTest(failure=failure):
                transport = _transport()
                transport.get.return_value = self.info
                if isinstance(failure, Exception):
                    transport.post.side_effect = failure
                else:
                    transport.post.return_value = failure
                with (
                    patch("core.account_security.BrowserPageTransport", return_value=transport),
                    patch("core.account_security._login_and_get_access_token") as login,
                    patch("core.account_security._oauth_login_and_get_access_token") as oauth,
                    patch("core.account_security.setup_2fa_in_page") as setup,
                ):
                    result = self._change()

                self.assertFalse(result["ok"])
                self.assertFalse(result["remote_disabled"])
                self.assertIsNot(result.get("remote_change_not_started"), True)
                self.assertIsNot(result.get("activation_not_submitted"), True)
                transport.post.assert_called_once()
                login.assert_not_called()
                oauth.assert_not_called()
                setup.assert_not_called()

    def test_pre_disable_failure_marks_remote_change_not_started(self):
        failures = (
            TimeoutError("lookup timed out"),
            _response(503, INFO_URL, {}, text="service unavailable"),
            _response(200, INFO_URL, {"factors": []}),
        )
        for failure in failures:
            with self.subTest(failure=failure):
                transport = _transport()
                if isinstance(failure, Exception):
                    transport.get.side_effect = failure
                else:
                    transport.get.return_value = failure
                with (
                    patch("core.account_security.BrowserPageTransport", return_value=transport),
                    patch("core.account_security._login_and_get_access_token") as login,
                    patch("core.account_security.setup_2fa_in_page") as setup,
                ):
                    result = self._change()

                self.assertFalse(result["ok"])
                self.assertIs(result.get("remote_change_not_started"), True)
                transport.post.assert_not_called()
                login.assert_not_called()
                setup.assert_not_called()

    def test_login_failure_before_any_mutation_marks_remote_change_not_started(self):
        self.identity.return_value = None
        with (
            patch("core.account_security._login_and_get_access_token", side_effect=RuntimeError("login failed")),
            patch("core.account_security.deactivate_2fa_in_page") as disable,
            patch("core.account_security.setup_2fa_in_page") as setup,
        ):
            result = change_twofa_in_browser(self.driver, self.item, allow_oauth_fallback=False)

        self.assertFalse(result["ok"])
        self.assertIs(result.get("remote_change_not_started"), True)
        disable.assert_not_called()
        setup.assert_not_called()

    def test_lookup_401_then_disable_401_does_not_start_a_second_login(self):
        self.identity.side_effect = ["stored-token", "fresh-token"]
        self.transport.get.side_effect = [_response(401, INFO_URL, {}), self.info]
        self.transport.post.return_value = _response(401, DISABLE_URL, {})
        with (
            patch("core.account_security.BrowserPageTransport", return_value=self.transport),
            patch("core.account_security._login_and_get_access_token", return_value="fresh-token") as login,
            patch("core.account_security._oauth_login_and_get_access_token") as oauth,
            patch("core.account_security.setup_2fa_in_page") as setup,
        ):
            result = self._change()

        self.assertFalse(result["ok"])
        self.assertFalse(result["remote_disabled"])
        self.assertIsNot(result.get("remote_change_not_started"), True)
        self.assertNotIn("access_token", result)
        login.assert_called_once_with(self.driver, self.item)
        self.transport.post.assert_called_once()
        oauth.assert_not_called()
        setup.assert_not_called()

    def test_resume_login_failure_proves_no_new_activation(self):
        self.identity.return_value = None
        with (
            patch("core.account_security._login_and_get_access_token", side_effect=RuntimeError("login failed")),
            patch("core.account_security.deactivate_2fa_in_page") as disable,
            patch("core.account_security.setup_2fa_in_page") as setup,
        ):
            result = change_twofa_in_browser(
                self.driver, self.item, resume_after_remote_disable=True, allow_oauth_fallback=False,
            )

        self.assertFalse(result["ok"])
        self.assertTrue(result["remote_disabled"])
        self.assertIs(result.get("activation_not_submitted"), True)
        self.assertIsNot(result.get("remote_change_not_started"), True)
        disable.assert_not_called()
        setup.assert_not_called()

    def test_pre_enrollment_failure_after_disable_is_safe_to_resume(self):
        with (
            patch("core.account_security.deactivate_2fa_in_page") as disable,
            patch("core.twofa_setup.BrowserPageTransport", return_value=_transport()),
            patch("core.twofa_setup._open_twofa_action", side_effect=RuntimeError("navigation failed")),
            patch("core.chatgpt_bootstrap.authenticated_bootstrap"),
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup._enroll_totp") as enroll,
            patch("core.twofa_setup._activate_totp") as activate,
            patch("core.account_security._login_and_get_access_token") as login,
        ):
            result = self._change()

        self.assertFalse(result["ok"])
        self.assertTrue(result["remote_disabled"])
        self.assertIs(result.get("activation_not_submitted"), True)
        self.assertIsNot(result.get("remote_change_not_started"), True)
        disable.assert_called_once()
        login.assert_not_called()
        enroll.assert_not_called()
        activate.assert_not_called()

    def test_ambiguous_enrollment_after_disable_is_not_marked_safe_to_resume(self):
        with (
            patch("core.account_security.deactivate_2fa_in_page") as disable,
            patch("core.twofa_setup.BrowserPageTransport", return_value=_transport()),
            patch("core.twofa_setup._open_twofa_action"),
            patch("core.chatgpt_bootstrap.authenticated_bootstrap"),
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup._enroll_totp", side_effect=TimeoutError("timeout")) as enroll,
            patch("core.twofa_setup._activate_totp") as activate,
            patch("core.account_security._login_and_get_access_token") as login,
        ):
            result = self._change()

        self.assertFalse(result["ok"])
        self.assertTrue(result["remote_disabled"])
        self.assertIsNot(result.get("activation_not_submitted"), True)
        self.assertIsNot(result.get("remote_change_not_started"), True)
        disable.assert_called_once()
        login.assert_not_called()
        enroll.assert_called_once()
        activate.assert_not_called()

    def test_failed_setup_after_prior_disable_never_falls_back_to_login(self):
        for resume in (False, True):
            with self.subTest(resume=resume):
                with (
                    patch("core.account_security.deactivate_2fa_in_page") as disable,
                    patch("core.account_security.setup_2fa_in_page", side_effect=TimeoutError("activation timeout")) as setup,
                    patch("core.account_security._login_and_get_access_token") as login,
                ):
                    result = change_twofa_in_browser(
                        self.driver, self.item, access_token="stored-token",
                        allow_oauth_fallback=False, resume_after_remote_disable=resume,
                    )

                self.assertFalse(result["ok"])
                self.assertTrue(result["remote_disabled"])
                self.assertIsNot(result.get("remote_change_not_started"), True)
                self.assertIsNot(result.get("activation_not_submitted"), True)
                self.assertEqual(disable.call_count, 0 if resume else 1)
                setup.assert_called_once()
                login.assert_not_called()


class TwofaActivationMutationSafetyTests(unittest.TestCase):
    def test_setup_never_retries_activation_after_transient_errors(self):
        for failure in (TimeoutError("timed out"), RuntimeError("HTTP 503: unavailable"), ConnectionError("reset")):
            with self.subTest(failure=failure):
                with (
                    patch("core.twofa_setup.human_delay"),
                    patch("core.twofa_setup._open_twofa_action"),
                    patch("core.twofa_setup.fetch_session", return_value={"accessToken": "token"}),
                    patch("core.twofa_setup._enroll_totp", return_value=(SECRET, "session")) as enroll,
                    patch("core.twofa_setup._activate_totp", side_effect=failure) as activate,
                    self.assertRaises(RuntimeError),
                ):
                    setup_2fa(Mock(), "user@example.com")

                enroll.assert_called_once()
                activate.assert_called_once()

    def test_change_flow_never_retries_ambiguous_enrollment(self):
        for failure in (TimeoutError("timed out"), RuntimeError("HTTP 500: unavailable")):
            with self.subTest(failure=failure):
                with (
                    patch("core.twofa_setup.human_delay"),
                    patch("core.twofa_setup._open_twofa_action"),
                    patch("core.twofa_setup.fetch_session", return_value={"accessToken": "token"}),
                    patch("core.twofa_setup._enroll_totp", side_effect=failure) as enroll,
                    patch("core.twofa_setup._activate_totp") as activate,
                    self.assertRaises(RuntimeError),
                ):
                    setup_2fa(Mock(), "user@example.com", retry_enroll=False)

                enroll.assert_called_once()
                activate.assert_not_called()

    def test_activation_failure_in_change_does_not_leak_secret_or_mark_safe(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "password", SECRET)
        with (
            patch("core.account_security._require_browser_token_identity", return_value="stored-token"),
            patch("core.account_security.deactivate_2fa_in_page"),
            patch("core.twofa_setup.BrowserPageTransport", return_value=_transport()),
            patch("core.twofa_setup._open_twofa_action"),
            patch("core.chatgpt_bootstrap.authenticated_bootstrap"),
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup._enroll_totp", return_value=("new-sensitive-secret", "session")) as enroll,
            patch(
                "core.twofa_setup._activate_totp",
                side_effect=TimeoutError("new-sensitive-secret code 654321 token stored-token"),
            ) as activate,
            patch("core.account_security._login_and_get_access_token") as login,
        ):
            result = change_twofa_in_browser(
                driver, item, access_token="stored-token", allow_oauth_fallback=False,
            )

        self.assertFalse(result["ok"])
        self.assertTrue(result["remote_disabled"])
        self.assertIsNot(result.get("activation_not_submitted"), True)
        self.assertNotIn("new-sensitive-secret", result["error"])
        self.assertNotIn("654321", result["error"])
        self.assertNotIn("stored-token", result["error"])
        enroll.assert_called_once()
        activate.assert_called_once()
        login.assert_not_called()

    def test_actual_activation_transport_is_called_once_for_uncertain_results(self):
        activation_url = "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment"
        cases = (
            TimeoutError("connection lost with new-sensitive-secret 654321"),
            _response(0, activation_url, {}, text="browser fetch timeout"),
            _response(503, activation_url, {}, text="unavailable"),
        )
        for failure in cases:
            with self.subTest(failure=failure):
                session = _transport()
                if isinstance(failure, Exception):
                    session.post.side_effect = failure
                else:
                    session.post.return_value = failure
                with (
                    patch("core.twofa_setup._open_twofa_action"),
                    patch("core.twofa_setup.fetch_session", return_value={"accessToken": "token"}),
                    patch("core.twofa_setup._enroll_totp", return_value=(SECRET, "session")),
                    patch("core.twofa_setup.human_delay"),
                    self.assertRaises(RuntimeError) as raised,
                ):
                    setup_2fa(session, "user@example.com", retry_enroll=False)

                self.assertNotIn("new-sensitive-secret", "".join(traceback.format_exception(raised.exception)))
                self.assertNotIn("654321", "".join(traceback.format_exception(raised.exception)))
                session.post.assert_called_once()
                self.assertEqual(session.post.call_args.args[0], activation_url)
                self.assertIs(session.post.call_args.kwargs["allow_redirects"], False)

    def test_success_logs_no_totp_secret_or_code(self):
        session = _transport()
        session.post.side_effect = [
            _response(200, "https://chatgpt.com/backend-api/accounts/mfa/enroll", {
                "secret": SECRET, "session_id": "session",
            }),
            _response(200, "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment", {
                "success": True,
            }),
        ]
        with (
            patch("core.twofa_setup._open_twofa_action"),
            patch("core.twofa_setup.fetch_session", return_value={"accessToken": "token"}),
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup.pyotp.TOTP") as totp,
            self.assertLogs("core.twofa_setup", level="INFO") as logged,
        ):
            totp.return_value.now.return_value = "654321"
            result = setup_2fa(session, "user@example.com", retry_enroll=False)

        output = " ".join(logged.output)
        self.assertEqual(result, SECRET)
        self.assertEqual(session.post.call_count, 2)
        self.assertTrue(all(not request.kwargs["allow_redirects"] for request in session.post.call_args_list))
        self.assertNotIn(SECRET, output)
        self.assertNotIn(SECRET[:4], output)
        self.assertNotIn(SECRET[-4:], output)
        self.assertNotIn("654321", output)

    def test_activation_rejects_non_boolean_success_values(self):
        for success in ("false", "failed", 1):
            with self.subTest(success=success):
                session = _transport()
                session.post.return_value = _response(
                    200, "https://chatgpt.com/", {"success": success},
                )
                with self.assertRaisesRegex(RuntimeError, "success=false"):
                    _activate_totp(session, "token", SECRET, "session")
                session.post.assert_called_once()

    def test_status_zero_cannot_be_reported_as_activation_success(self):
        session = _transport()
        session.post.return_value = _response(0, "https://chatgpt.com/", {"success": True})
        with self.assertRaisesRegex(RuntimeError, "0"):
            _activate_totp(session, "token", SECRET, "session")
        session.post.assert_called_once()

    def test_activation_does_not_log_or_return_code_secret_or_response_body(self):
        session = _transport()
        response = _response(500, "https://chatgpt.com/", {}, text=f"{SECRET} 654321 private-body")
        session.post.return_value = response
        with (
            patch("core.twofa_setup.pyotp.TOTP") as totp,
            self.assertLogs("core.twofa_setup", level="INFO") as logged,
            self.assertRaises(RuntimeError) as raised,
        ):
            totp.return_value.now.return_value = "654321"
            _activate_totp(session, "token", SECRET, "session")

        output = " ".join(logged.output) + str(raised.exception)
        self.assertNotIn(SECRET, output)
        self.assertNotIn("654321", output)
        self.assertNotIn("private-body", output)
        totp.return_value.now.assert_called_once_with()
        session.post.assert_called_once()


class TwofaMutationRedirectTests(unittest.TestCase):
    def test_page_transport_disables_fetch_redirects_only_on_request(self):
        driver = Mock(current_url="https://chatgpt.com/", script_timeout=30)
        driver.execute_async_script.return_value = {"status": 0, "text": "redirect blocked"}
        transport = BrowserPageTransport(driver)

        transport.post(DISABLE_URL, data="{}", allow_redirects=False)
        strict_args = driver.execute_async_script.call_args.args
        transport.post(DISABLE_URL, data="{}")
        default_args = driver.execute_async_script.call_args.args

        self.assertIn("redirect: arguments[4]", strict_args[0])
        self.assertEqual(strict_args[5], "error")
        self.assertEqual(default_args[5], "follow")

    def test_context_transport_disables_redirects_only_on_request(self):
        context = Mock()
        context.cookies.return_value = []
        response = Mock(status=200, text="{}", url=DISABLE_URL)
        context.request.post.return_value = response
        transport = BrowserContextTransport(context, Mock())

        transport.post(DISABLE_URL, data="{}", allow_redirects=False)
        strict = context.request.post.call_args.kwargs
        transport.post(DISABLE_URL, data="{}")
        default = context.request.post.call_args.kwargs

        self.assertEqual(strict["max_redirects"], 0)
        self.assertNotIn("max_redirects", default)


if __name__ == "__main__":
    unittest.main()

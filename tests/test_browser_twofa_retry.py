import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

_TEST_FILE = Path(__file__).resolve()
_TEST_DIR = str(_TEST_FILE.parent)
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

import twofa_concurrency_sandbox as sandbox

_IS_CHILD = len(sys.argv) > 1 and sys.argv[1] == "--contract"
if _IS_CHILD:
    _db, _app_state_db, _violations = sandbox.bootstrap(_TEST_FILE)
    from core import browser_twofa_retry
    from core.browser_chatgpt_session import EmptyChatGPTSessionError
    from core.browser_twofa_login import LoginEmailOtpRequiredError


class _BrowserTwofaRetryContracts(unittest.TestCase if _IS_CHILD else object):
    def setUp(self):
        for target in (
            "socket.socket.connect",
            "socket.socket.connect_ex",
            "socket.socket.sendto",
            "socket.create_connection",
            "socket.getaddrinfo",
            "requests.sessions.Session.request",
            "curl_cffi.requests.Session.request",
            "curl_cffi.requests.AsyncSession.request",
            "curl_cffi.Curl.perform",
            "curl_cffi.AsyncCurl.add_handle",
            "subprocess.Popen",
        ):
            patcher = patch(target, side_effect=AssertionError(f"Unexpected I/O: {target}"))
            blocked = patcher.start()
            self.addCleanup(patcher.stop)
            self.addCleanup(blocked.assert_not_called)

        # Optional orchestration imports can reload WebUI runtime settings.
        settings = patch("config.env_loader.read_runtime_settings", return_value={})
        settings.start()
        self.addCleanup(settings.stop)

        for target, side_effect in (
            ("core.browser_twofa_retry.db.get_account", _account_snapshot),
            ("core.browser_twofa_retry.db.claim_twofa_change", _account_claim),
            ("core.browser_twofa_retry.db.release_twofa_change", lambda *_a, **_k: True),
            ("core.browser_twofa_retry.db.finish_twofa_setup", lambda *_a, **_k: True),
            ("core.browser_twofa_retry.db.finalize_twofa_setup", lambda *_a, **_k: True),
            ("core.browser_twofa_retry.prepare_account_save_metadata", _metadata),
            ("core.browser_twofa_retry.mark_email_consumed", lambda *_a, **_k: True),
            ("core.browser_twofa_retry._append_batch_archive", lambda *_a, **_k: None),
        ):
            patcher = patch(target, side_effect=side_effect)
            patcher.start()
            self.addCleanup(patcher.stop)

        for target in (
            "config.register.AUTO_PLAN_CHECK_AFTER_REGISTER",
            "config.register.AUTO_CODEX_FOR_FREE_AFTER_REGISTER",
            "config.register.AUTO_PAY153_FOR_FREE_TRIAL_AFTER_REGISTER",
            "config.codex.ENABLE_CODEX_AUTO",
        ):
            patcher = patch(target, False)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_unconfirmed_session_or_email_challenge_does_not_restart_login(self):
        account = {
            "id": 7,
            "email": "user@example.com",
            "registration_password": "password",
            "twofa_status": "failed",
        }
        for error in (
            EmptyChatGPTSessionError("session timeout: state=empty"),
            LoginEmailOtpRequiredError(),
        ):
            with self.subTest(error=type(error).__name__):
                driver = Mock()
                profile = Mock(driver=driver, provider="cloak", timeout=90, keep_open=False)
                with (
                    patch.object(browser_twofa_retry, "preferred_account_proxy", side_effect=_offline_proxy_context),
                    patch.object(browser_twofa_retry, "open_browser_profile", return_value=profile) as open_profile,
                    patch.object(browser_twofa_retry, "_login_existing_account", side_effect=error) as login,
                    patch.object(browser_twofa_retry, "setup_2fa_in_page") as setup,
                    patch.object(browser_twofa_retry.db, "update_account_2fa") as write_factor,
                ):
                    result = browser_twofa_retry.run_twofa_retry(account, max_attempts=3, browser_restart_attempts=3)

                self.assertFalse(result["ok"])
                self.assertIs(result["retryable"], False)
                self.assertIn(type(error).__name__, result["message"])
                open_profile.assert_called_once_with(proxy=None)
                login.assert_called_once()
                profile.close.assert_called_once_with()
                profile.cleanup.assert_called_once_with()
                driver.get.assert_not_called()
                setup.assert_not_called()
                write_factor.assert_not_called()

    def test_default_retry_bounds_are_two_restarts_times_two_logins(self):
        import inspect

        self.assertEqual(browser_twofa_retry._TWOFA_BROWSER_RESTART_ATTEMPTS, 2)
        self.assertEqual(browser_twofa_retry._TWOFA_LOGIN_ATTEMPTS, 2)
        defaults = inspect.signature(browser_twofa_retry.run_twofa_retry).parameters
        self.assertEqual(defaults["max_attempts"].default, 2)
        self.assertEqual(defaults["browser_restart_attempts"].default, 2)

    def test_retry_uses_generic_browser_session_and_persists_provider(self):
        driver = Mock()
        profile = Mock(driver=driver, provider="cloak", timeout=90)
        account = {
            "id": 7,
            "email": "user@example.com",
            "registration_password": "password",
            "access_token": "old-token",
            "twofa_status": "failed",
        }

        with (
            patch("core.browser_twofa_retry.preferred_account_proxy", side_effect=_offline_proxy_context),
            patch("core.browser_twofa_retry.open_browser_profile", return_value=profile),
            patch(
                "core.browser_twofa_retry._login_existing_account",
                return_value={"accessToken": "new-token", "user": {"email": "user@example.com"}, "account": {}},
            ) as login,
            patch("core.browser_twofa_retry.setup_2fa_in_page", return_value="SECRET") as setup_2fa,
            patch("core.browser_twofa_retry.db.finish_twofa_setup", return_value=True) as save_account,
            patch("core.browser_twofa_retry.resolve_email_source", return_value="paymesh"),
        ):
            result = browser_twofa_retry.run_twofa_retry(account, proxy="http://proxy")

        self.assertTrue(result["ok"])
        self.assertEqual(result["account_id"], 7)
        self.assertEqual(result["browser_provider"], "cloak")
        self.assertEqual(result["codex"]["status"], "skipped")
        login.assert_called_once_with(
            driver,
            "user@example.com",
            "password",
            timeout=90,
            totp_secret=None,
            profile=login.call_args.kwargs["profile"],
        )
        # Profile fallback luôn hợp lệ (name + birthday) để điền lại about-you.
        self.assertEqual(len(login.call_args.kwargs["profile"]), 2)
        self.assertTrue(all(login.call_args.kwargs["profile"]))
        self.assertEqual(save_account.call_args.kwargs["proxy_used"], "http://proxy")
        self.assertEqual(save_account.call_args.kwargs["extra"]["registration_driver"], "cloak")
        setup_2fa.assert_called_once_with(
            driver,
            "user@example.com",
            reauth=True,
            retry_enroll=False,
        )
        self.assertNotIn("access_token", result)
        self.assertNotIn("totp_secret", result)
        profile.close.assert_called_once_with()
        profile.cleanup.assert_called_once_with()

    def test_retry_uses_wireguard_lease_when_proxy_is_not_explicit(self):
        driver = Mock()
        profile = Mock(driver=driver, provider="cloak", timeout=90)
        account = {
            "id": 7,
            "email": "user@example.com",
            "registration_password": "password",
        }

        @contextmanager
        def wireguard_context():
            yield "socks5://127.0.0.1:25000"

        with (
            patch("core.browser_twofa_retry.open_browser_profile", return_value=profile) as open_profile,
            patch(
                "core.browser_twofa_retry._login_existing_account",
                return_value={"accessToken": "new-token", "user": {"email": "user@example.com"}},
            ),
            patch("core.browser_twofa_retry.setup_2fa_in_page", return_value="SECRET"),
            patch("core.browser_twofa_retry.db.finish_twofa_setup", return_value=True),
            patch("core.browser_twofa_retry.resolve_email_source", return_value="gmail_api_url"),
            patch("core.nordvpn_wireguard.is_per_profile_proxy_enabled", return_value=True),
            patch("core.account_network.resolve_rotating_proxy", return_value=None) as resolve_proxy,
            patch("core.account_network.release_rotating_proxy") as release_proxy,
            patch(
                "core.nordvpn_wireguard.proxy_for_registration",
                side_effect=wireguard_context,
            ) as wireguard,
        ):
            result = browser_twofa_retry.run_twofa_retry(account)

        self.assertTrue(result["ok"])
        wireguard.assert_called_once_with()
        resolve_proxy.assert_not_called()
        release_proxy.assert_not_called()
        open_profile.assert_called_once_with(proxy="socks5://127.0.0.1:25000")

    def test_retry_prefers_wireguard_when_rotating_proxy_is_also_available(self):
        driver = Mock()
        profile = Mock(driver=driver, provider="cloak", timeout=90)
        account = {
            "id": 7,
            "email": "user@example.com",
            "registration_password": "password",
        }

        @contextmanager
        def wireguard_context():
            yield "socks5://127.0.0.1:25000"

        with (
            patch("core.browser_twofa_retry.open_browser_profile", return_value=profile) as open_profile,
            patch(
                "core.browser_twofa_retry._login_existing_account",
                return_value={"accessToken": "new-token", "user": {"email": "user@example.com"}},
            ),
            patch("core.browser_twofa_retry.setup_2fa_in_page", return_value="SECRET"),
            patch("core.browser_twofa_retry.db.finish_twofa_setup", return_value=True),
            patch("core.browser_twofa_retry.resolve_email_source", return_value="gmail_api_url"),
            patch("core.nordvpn_wireguard.is_per_profile_proxy_enabled", return_value=True),
            patch(
                "core.nordvpn_wireguard.proxy_for_registration",
                side_effect=wireguard_context,
            ) as wireguard,
            patch(
                "core.account_network.resolve_rotating_proxy",
                return_value="http://rotating",
            ) as resolve_proxy,
            patch("core.account_network.release_rotating_proxy") as release_proxy,
        ):
            result = browser_twofa_retry.run_twofa_retry(account)

        self.assertTrue(result["ok"])
        resolve_proxy.assert_not_called()
        release_proxy.assert_not_called()
        wireguard.assert_called_once_with()
        open_profile.assert_called_once_with(proxy="socks5://127.0.0.1:25000")

    def test_retry_falls_back_to_rotating_proxy_when_wireguard_is_unavailable(self):
        driver = Mock()
        profile = Mock(driver=driver, provider="cloak", timeout=90)
        account = {
            "id": 7,
            "email": "user@example.com",
            "registration_password": "password",
        }

        @contextmanager
        def unavailable_wireguard():
            raise RuntimeError("wireguard unavailable")
            yield None

        with (
            patch("core.browser_twofa_retry.open_browser_profile", return_value=profile) as open_profile,
            patch(
                "core.browser_twofa_retry._login_existing_account",
                return_value={"accessToken": "new-token", "user": {"email": "user@example.com"}},
            ),
            patch("core.browser_twofa_retry.setup_2fa_in_page", return_value="SECRET"),
            patch("core.browser_twofa_retry.db.finish_twofa_setup", return_value=True),
            patch("core.browser_twofa_retry.resolve_email_source", return_value="gmail_api_url"),
            patch("core.nordvpn_wireguard.is_per_profile_proxy_enabled", return_value=True),
            patch(
                "core.nordvpn_wireguard.proxy_for_registration",
                side_effect=unavailable_wireguard,
            ) as wireguard,
            patch(
                "core.account_network.resolve_rotating_proxy",
                return_value="http://rotating",
            ) as resolve_proxy,
            patch("core.account_network.release_rotating_proxy") as release_proxy,
        ):
            result = browser_twofa_retry.run_twofa_retry(account)

        self.assertTrue(result["ok"])
        wireguard.assert_called_once_with()
        resolve_proxy.assert_called_once_with(
            None,
            scope="twofa_retry",
            lane_id=None,
        )
        open_profile.assert_called_once_with(proxy="http://rotating")
        release_proxy.assert_called_once_with(
            scope="twofa_retry",
            lane_id=None,
            proxy_url="http://rotating",
        )

    def test_retry_runs_serialized_plan_and_codex_before_saving(self):
        driver = Mock()
        profile = Mock(driver=driver, provider="cloak", timeout=90)
        account = {
            "id": 7,
            "email": "user@example.com",
            "registration_password": "password",
            "access_token": "old-token",
        }
        auto_result = {
            "plan": {"ok": True, "current_plan_type": "free", "plus_trial_eligible": False},
            "codex": {"ok": True, "status": "success"},
        }

        with (
            patch("core.browser_twofa_retry.preferred_account_proxy", side_effect=_offline_proxy_context),
            patch("core.browser_twofa_retry.open_browser_profile", return_value=profile),
            patch(
                "core.browser_twofa_retry._login_existing_account",
                return_value={"accessToken": "new-token", "user": {"email": "user@example.com"}, "account": {}},
            ),
            patch("core.browser_twofa_retry.setup_2fa_in_page", return_value="SECRET"),
            patch("core.browser_twofa_retry.db.finish_twofa_setup", return_value=True) as save_account,
            patch("core.browser_twofa_retry.resolve_email_source", return_value="gmail_api_url"),
            patch("core.registration_auto_codex.run_registration_auto_codex", return_value=auto_result) as run_auto,
            patch("config.register.AUTO_PLAN_CHECK_AFTER_REGISTER", True),
            patch("config.register.AUTO_CODEX_FOR_FREE_AFTER_REGISTER", True),
            patch("config.codex.ENABLE_CODEX_AUTO", False),
        ):
            result = browser_twofa_retry.run_twofa_retry(account, proxy="socks5://127.0.0.1:25000")

        self.assertTrue(result["ok"])
        run_auto.assert_called_once()
        auto_kwargs = run_auto.call_args.kwargs
        self.assertEqual(auto_kwargs["account_id"], 7)
        self.assertEqual(auto_kwargs["email"], "user@example.com")
        self.assertEqual(auto_kwargs["access_token"], "new-token")
        self.assertEqual(auto_kwargs["proxy"], "socks5://127.0.0.1:25000")
        self.assertEqual(auto_kwargs["twofa_status"], "active")
        self.assertIsNotNone(auto_kwargs["browser_transport"])
        self.assertEqual(save_account.call_args.kwargs["extra"]["codex"]["status"], "success")

    def test_retry_succeeds_when_post_auth_codex_fails(self):
        driver = Mock()
        profile = Mock(driver=driver, provider="cloak", timeout=90)
        account = {
            "id": 7,
            "email": "user@example.com",
            "registration_password": "password",
            "access_token": "old-token",
        }
        auto_result = {
            "plan": {"ok": True, "current_plan_type": "free", "plus_trial_eligible": False},
            "codex": {
                "ok": False,
                "status": "failed",
                "message": "phone verification failed",
            },
        }

        with (
            patch("core.browser_twofa_retry.preferred_account_proxy", side_effect=_offline_proxy_context),
            patch("core.browser_twofa_retry.open_browser_profile", return_value=profile),
            patch(
                "core.browser_twofa_retry._login_existing_account",
                return_value={"accessToken": "new-token", "user": {"email": "user@example.com"}, "account": {}},
            ),
            patch("core.browser_twofa_retry.setup_2fa_in_page", return_value="SECRET"),
            patch("core.browser_twofa_retry.db.finish_twofa_setup", return_value=True) as save_account,
            patch("core.browser_twofa_retry.resolve_email_source", return_value="gmail_api_url"),
            patch("core.registration_auto_codex.run_registration_auto_codex", return_value=auto_result),
            patch("config.register.AUTO_PLAN_CHECK_AFTER_REGISTER", True),
            patch("config.register.AUTO_CODEX_FOR_FREE_AFTER_REGISTER", True),
            patch("config.codex.ENABLE_CODEX_AUTO", False),
        ):
            result = browser_twofa_retry.run_twofa_retry(
                account,
                proxy="socks5://127.0.0.1:25000",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["codex"]["status"], "failed")
        self.assertEqual(save_account.call_args.kwargs["extra"]["twofa_status"], "active")
        self.assertEqual(save_account.call_args.kwargs["extra"]["codex"], result["codex"])

    def test_retry_passes_existing_cloud_session_to_codex_oauth(self):
        browser = Mock()
        context = Mock()
        page = Mock()
        session_info = SimpleNamespace(
            connect_url="http://browser-use/session",
            profile_id="cloud-profile",
            session_id="cloud-session",
            proxy_country_code="vn",
        )
        driver = SimpleNamespace(browser=browser, context=context, page=page)
        profile = SimpleNamespace(
            driver=driver,
            provider="browser_use",
            timeout=90,
            session_info=session_info,
            close=Mock(),
            cleanup=Mock(),
        )
        account = {
            "id": 7,
            "email": "user@example.com",
            "registration_password": "password",
        }
        codex_result = {"status": "success", "ok": True}

        def run_auto(**kwargs):
            return {
                "plan": {"ok": True, "current_plan_type": "free", "plus_trial_eligible": False},
                "codex": kwargs["run_codex"](),
            }

        with (
            patch("core.browser_twofa_retry.preferred_account_proxy", side_effect=_offline_proxy_context),
            patch("core.browser_twofa_retry.open_browser_profile", return_value=profile),
            patch(
                "core.browser_twofa_retry._login_existing_account",
                return_value={"accessToken": "new-token", "user": {"email": "user@example.com"}},
            ),
            patch("core.browser_twofa_retry.setup_2fa_in_page", return_value="SECRET"),
            patch("core.browser_twofa_retry.db.finish_twofa_setup", return_value=True),
            patch("core.browser_twofa_retry.resolve_email_source", return_value="gmail_api_url"),
            patch("core.registration_auto_codex.run_registration_auto_codex", side_effect=run_auto),
            patch("core.codex_oauth.run_codex_oauth", return_value=codex_result) as run_codex,
            patch("config.register.AUTO_PLAN_CHECK_AFTER_REGISTER", True),
            patch("config.register.AUTO_CODEX_FOR_FREE_AFTER_REGISTER", True),
            patch("config.codex.ENABLE_CODEX_AUTO", False),
        ):
            result = browser_twofa_retry.run_twofa_retry(account, proxy="socks5://127.0.0.1:25000")

        self.assertTrue(result["ok"])
        run_codex.assert_called_once_with(
            "user@example.com",
            oauth_driver="browser_use",
            force=True,
            credentials=unittest.mock.ANY,
            existing_driver=None,
            existing_opened=None,
            existing_browser=browser,
            existing_context=context,
            existing_page=page,
            existing_session_info=session_info,
        )

    def test_retry_reauthenticates_after_a_failed_attempt(self):
        driver = Mock()
        profile = Mock(driver=driver, provider="roxy", timeout=120)
        account = {"id": 7, "email": "user@example.com", "registration_password": "password"}

        with (
            patch("core.browser_twofa_retry.preferred_account_proxy", side_effect=_offline_proxy_context),
            patch("core.browser_twofa_retry.open_browser_profile", return_value=profile),
            patch(
                "core.browser_twofa_retry._login_existing_account",
                side_effect=[RuntimeError("first login failed"), {"accessToken": "token", "user": {"email": "user@example.com"}}],
            ) as login,
            patch("core.browser_twofa_retry.setup_2fa_in_page", return_value="SECRET"),
            patch("core.browser_twofa_retry.db.finish_twofa_setup", return_value=True),
            patch("core.browser_twofa_retry.resolve_email_source", return_value="paymesh"),
            patch("core.browser_twofa_retry.human_delay"),
        ):
            result = browser_twofa_retry.run_twofa_retry(account, max_attempts=2)

        self.assertTrue(result["ok"])
        self.assertEqual(login.call_count, 2)
        driver.get.assert_called_once_with("https://chatgpt.com/auth/login")

    def test_retry_restarts_browser_after_in_profile_attempts_are_exhausted(self):
        profiles = [
            Mock(driver=Mock(), provider="cloak", timeout=90),
            Mock(driver=Mock(), provider="cloak", timeout=90),
        ]
        account = {
            "id": 7,
            "email": "user@example.com",
            "registration_password": "password",
        }

        with (
            patch("core.browser_twofa_retry.preferred_account_proxy", side_effect=_offline_proxy_context),
            patch("core.browser_twofa_retry.open_browser_profile", side_effect=profiles) as open_profile,
            patch(
                "core.browser_twofa_retry._login_existing_account",
                return_value={"accessToken": "token", "user": {"email": "user@example.com"}},
            ) as login,
            patch(
                "core.browser_twofa_retry.setup_2fa_in_page",
                side_effect=browser_twofa_retry.TwofaSetupNotStartedError("re-auth retry exhausted"),
            ),
            patch("core.browser_twofa_retry.db.update_account_2fa"),
            patch("core.browser_twofa_retry.human_delay"),
        ):
            result = browser_twofa_retry.run_twofa_retry(account, proxy="http://proxy")

        self.assertFalse(result["ok"])
        self.assertEqual(open_profile.call_count, 2)
        self.assertEqual(login.call_count, 4)
        self.assertEqual(
            [call.kwargs["proxy"] for call in open_profile.call_args_list],
            ["http://proxy", "http://proxy"],
        )
        for profile in profiles:
            profile.close.assert_called_once_with()
            profile.cleanup.assert_called_once_with()

    def test_retry_forces_browser_close_when_profile_is_configured_to_keep_open(self):
        drivers = [Mock(), Mock()]
        profiles = [
            Mock(driver=driver, provider="cloak", timeout=90, keep_open=True)
            for driver in drivers
        ]
        account = {
            "id": 7,
            "email": "user@example.com",
            "registration_password": "password",
        }

        with (
            patch("core.browser_twofa_retry.preferred_account_proxy", side_effect=_offline_proxy_context),
            patch("core.browser_twofa_retry.open_browser_profile", side_effect=profiles) as open_profile,
            patch(
                "core.browser_twofa_retry._login_existing_account",
                return_value={"accessToken": "token", "user": {"email": "user@example.com"}},
            ),
            patch(
                "core.browser_twofa_retry.setup_2fa_in_page",
                side_effect=browser_twofa_retry.TwofaSetupNotStartedError("re-auth retry exhausted"),
            ),
            patch("core.browser_twofa_retry.db.update_account_2fa"),
            patch("core.browser_twofa_retry.human_delay"),
        ):
            result = browser_twofa_retry.run_twofa_retry(account)

        self.assertFalse(result["ok"])
        self.assertEqual(open_profile.call_count, 2)
        for profile in profiles:
            profile.close.assert_called_once_with()
            profile.cleanup.assert_called_once_with()
        for driver in drivers:
            driver.quit.assert_called_once_with()


class BrowserTwofaRetryTests(unittest.TestCase):
    """Launch retry cases in children that install I/O guards before project imports."""

    def _run_contract(self, method: str) -> None:
        _run_contract(method)


def _account_snapshot(account_id):
    return {
        "id": account_id,
        "email": "user@example.com",
        "registration_password": "password",
        "twofa_status": "failed",
        "totp_secret": None,
        "twofa_generation": "claimed-generation",
        "credential_generation": "credential-generation",
    }


def _metadata(_email, _source, extra):
    return {"extra": extra, "source_cdk": None, "account_locale": "", "account_country": "", "account_locale_source": ""}


def _account_claim(**kwargs):
    return {
        "account_id": kwargs["expected_account_id"],
        "generation": "claimed-generation",
        "created": False,
        "access_token": "old-token",
    }


def _offline_proxy_context(proxy, **_kwargs):
    return nullcontext((proxy, "explicit" if proxy is not None else "direct"))


def _isolated_contract(method: str):
    def run(self):
        self._run_contract(method)
    run.__name__ = method
    return run


for _name in dir(_BrowserTwofaRetryContracts):
    if _name.startswith("test_"):
        setattr(BrowserTwofaRetryTests, _name, _isolated_contract(_name))


def _run_contract(method: str) -> None:
    with tempfile.TemporaryDirectory(prefix="browser-twofa-retry-") as directory:
        root = Path(directory).resolve()
        (root / "empty.env").write_text("", encoding="utf-8")
        process = sandbox.launch(_TEST_FILE, root, "--contract", method)
        try:
            stdout, stderr = process.communicate(timeout=3 * sandbox.WORKER_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
            raise AssertionError(f"isolated browser retry test timed out: {method}\\n{stdout}\\n{stderr}")
        if process.returncode != 0:
            raise AssertionError(f"{method}\\n{stdout}\\n{stderr}")


if __name__ == "__main__":
    if _IS_CHILD:
        suite = unittest.TestSuite([_BrowserTwofaRetryContracts(sys.argv[2])])
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(0 if result.wasSuccessful() else 1)
    unittest.main()

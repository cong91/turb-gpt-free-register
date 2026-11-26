import unittest
from unittest.mock import Mock, patch

from core.chatgpt_bootstrap import authenticated_bootstrap


class _Response:
    status_code = 200

    def __init__(self, *, fail_json=False):
        self.fail_json = fail_json

    def json(self):
        if self.fail_json:
            raise ValueError("sensitive-fixture-marker")
        return {}


class ChatgptBootstrapTests(unittest.TestCase):
    def test_plan_parse_failure_logs_only_exception_type(self):
        session = Mock()
        session.js_timezone_offset_min.return_value = 0
        session.get_chatgpt_headers.return_value = {}
        session.log_cookie_names = None
        session.get.side_effect = lambda url, **_kwargs: _Response(
            fail_json="/accounts/check/" in url
        )

        with (
            patch("core.chatgpt_bootstrap._chat_requirements_prepare", return_value=None),
            patch("core.chatgpt_bootstrap._maybe_chat_requirements_finalize"),
            self.assertLogs("core.chatgpt_bootstrap", level="DEBUG") as captured,
        ):
            result = authenticated_bootstrap(session, access_token="fixture-token")

        self.assertEqual(result, {})
        log_output = "\n".join(captured.output)
        self.assertIn("ValueError", log_output)
        self.assertNotIn("sensitive-fixture-marker", log_output)
        self.assertNotIn("fixture-token", log_output)


if __name__ == "__main__":
    unittest.main()

"""Access-log filtering contracts for 2FA status polling."""
import logging
import unittest

from webui.twofa_access_logging import TwofaStatusPollFilter, install_twofa_status_poll_filter


class TwofaStatusPollFilterTests(unittest.TestCase):
    def test_only_duplicate_successful_polls_for_same_batch_are_suppressed(self):
        filter_ = TwofaStatusPollFilter()
        prefix = '127.0.0.1 - - [25/Nov/2026:12:00:00 +0000] '
        messages = [
            f'{prefix}"GET /api/accounts/change-twofa-status?batch_id=abc123 HTTP/1.1" 200 -',
            f'{prefix}"GET /api/accounts/change-twofa-status?batch_id=abc123 HTTP/1.1" 200 -',
            f'{prefix}"GET /api/accounts/change-twofa-status?batch_id=abc123 HTTP/1.1" 500 -',
            f'{prefix}"GET /api/accounts/change-twofa-status?batch_id=def456 HTTP/1.1" 200 -',
            f'{prefix}"POST /api/accounts/change-twofa HTTP/1.1" 200 -',
            f'{prefix}"GET /api/accounts/change-twofa-status?batch_id=abc123 HTTP/1.1" 404 -',
            f'{prefix}"POST /api/accounts/change-twofa HTTP/1.1" 500 "/api/accounts/change-twofa-status?batch_id=abc123"',
            f'{prefix}"GET /api/accounts/change-twofa-status?not_batch_id=abc123 HTTP/1.1" 200 -',
        ]

        self.assertEqual([filter_.filter(logging.LogRecord(
            "werkzeug", logging.INFO, "", 0, message, (), None,
        )) for message in messages], [True, False, True, True, True, True, True, True])

    def test_filter_installation_is_idempotent(self):
        logger = logging.Logger("test.access")
        first = install_twofa_status_poll_filter(logger)
        second = install_twofa_status_poll_filter(logger)

        self.assertIs(first, second)
        self.assertEqual(sum(isinstance(item, TwofaStatusPollFilter) for item in logger.filters), 1)


if __name__ == "__main__":
    unittest.main()

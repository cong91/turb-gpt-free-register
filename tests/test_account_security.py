import unittest

from core.account_security import TwofaChangeInput, parse_twofa_change_inputs


class TwofaChangeInputTests(unittest.TestCase):
    def test_parses_and_trims_whitespace_around_fields(self):
        result = parse_twofa_change_inputs(
            "  user@example.com  |  password  |  JBSWY3DPEHPK3PXP  \n"
        )

        self.assertEqual(
            result,
            [
                TwofaChangeInput(
                    email="user@example.com",
                    password="password",
                    current_totp_secret="JBSWY3DPEHPK3PXP",
                )
            ],
        )

    def test_parses_credential_lines_with_pipe_in_password(self):
        result = parse_twofa_change_inputs(
            "old@example.com|pa|ss|JBSWY3DPEHPK3PXP\n"
        )

        self.assertEqual(
            result,
            [
                TwofaChangeInput(
                    email="old@example.com",
                    password="pa|ss",
                    current_totp_secret="JBSWY3DPEHPK3PXP",
                )
            ],
        )

    def test_parses_credential_lines_with_dash_delimiter(self):
        result = parse_twofa_change_inputs(
            "backend_export.3a@icloud.com----B5H6!!a$ul5Wgv----ATY3FIMESST7OQTCQI7OLYNT7X62UEFH\n"
        )

        self.assertEqual(result[0].email, "backend_export.3a@icloud.com")
        self.assertEqual(result[0].password, "B5H6!!a$ul5Wgv")
        self.assertEqual(result[0].current_totp_secret, "ATY3FIMESST7OQTCQI7OLYNT7X62UEFH")

    def test_rejects_duplicate_emails_and_empty_input(self):
        with self.assertRaisesRegex(ValueError, "required"):
            parse_twofa_change_inputs("")
        with self.assertRaisesRegex(ValueError, "unique"):
            parse_twofa_change_inputs(
                "old@example.com|secret|JBSWY3DPEHPK3PXP\n"
                "OLD@example.com|secret|JBSWY3DPEHPK3PXP"
            )

    def test_reports_the_invalid_input_line_and_expected_format(self):
        with self.assertRaisesRegex(ValueError, r"Dòng 2.*email\|password\|2FA"):
            parse_twofa_change_inputs(
                "valid@example.com|password|JBSWY3DPEHPK3PXP\n"
                "broken@example.com|password"
            )


if __name__ == "__main__":
    unittest.main()

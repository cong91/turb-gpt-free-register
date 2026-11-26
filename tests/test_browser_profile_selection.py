import unittest
from unittest.mock import patch

from core.browser_profile import open_browser_profile


class BrowserProfileSelectionTests(unittest.TestCase):
    def test_personal_info_uses_the_configured_browser_provider(self):
        with (
            patch("config.roxybrowser.REGISTRATION_DRIVER", "cloak"),
            patch("core.browser_registry.open_registered_profile") as open_profile,
        ):
            expected = object()
            open_profile.return_value = expected

            result = open_browser_profile()

        self.assertIs(result, expected)
        open_profile.assert_called_once_with("cloak", proxy=None)

    def test_personal_info_routes_cloud_browser_aliases_to_registry_openers(self):
        with patch("core.browser_registry.open_registered_profile") as open_profile:
            expected = object()
            open_profile.return_value = expected
            for configured in ("browser_use", "skyvern"):
                with self.subTest(configured=configured), patch(
                    "config.roxybrowser.REGISTRATION_DRIVER", configured
                ):
                    self.assertIs(open_browser_profile(), expected)

            self.assertEqual(
                [call.args[0] for call in open_profile.call_args_list],
                ["browser_use", "skyvern"],
            )

    def test_personal_info_does_not_silently_fallback_for_unknown_provider(self):
        with (
            patch("config.roxybrowser.REGISTRATION_DRIVER", "unknown-browser"),
            self.assertRaisesRegex(RuntimeError, "unknown-browser"),
        ):
            open_browser_profile()


if __name__ == "__main__":
    unittest.main()

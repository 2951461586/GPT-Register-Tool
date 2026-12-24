import pytest

from sms_tool import cli


class TestRegistrationDriverCliChoicesTests:
    def _driver_choices(self):
        # Read the real choices straight off the production parser so the test
        # cannot silently drift if the help string is edited.
        parser = cli.build_parser()
        action = parser._option_string_actions["--registration-driver"]
        return list(action.choices or ())

    def test_all_expected_drivers_are_present(self):
        choices = self._driver_choices()
        for expected in ["protocol", "playwright", "roxy", "cloak", "camoucat", "browser302"]:
            assert expected in choices

    def test_unknown_driver_is_rejected(self):
        parser = cli.build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["--registration-driver", "not-a-driver"])


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))

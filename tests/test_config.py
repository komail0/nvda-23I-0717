import pytest

from nvda.config import POLICY, ConfigError, Settings

REPLAY = {"DATA_MODE": "replay", "ROLL_NO": "023I-0717", "MARKET_API_URL": "https://x.test/v1/",
          "MARKET_API_TOKEN": "secret-token", "SESSION_ID": "s1"}


def test_offline_starts_without_credentials():
    s = Settings.from_env({"DATA_MODE": "offline"})
    assert s.data_mode == "offline" and s.market_api_url is None and s.market_api_token is None
    assert (s.poll_seconds, s.bars_limit, s.evidence_path) == (5, 750, "/evidence")


def test_offline_never_keeps_central_url_or_token():
    s = Settings.from_env({**REPLAY, "DATA_MODE": "offline"})
    assert s.market_api_url is None and s.market_api_token is None


@pytest.mark.parametrize("key", ["ROLL_NO", "MARKET_API_URL", "MARKET_API_TOKEN", "SESSION_ID"])
def test_replay_rejects_missing_credentials_clearly(key):
    with pytest.raises(ConfigError, match=key):
        Settings.from_env({**REPLAY, key: ""})


def test_replay_settings_and_roll_no_kept_as_string():
    s = Settings.from_env(REPLAY)
    assert s.roll_no == "023I-0717"
    assert s.market_api_url == "https://x.test"  # trailing /v1 and slash removed
    assert "secret-token" not in repr(s)


def test_replay_ignores_drift_overrides_offline_accepts_them():
    assert Settings.from_env({**REPLAY, "DRIFT_KS_PVALUE": "0.5"}).policy == POLICY
    assert Settings.from_env({"DRIFT_KS_PVALUE": "0.5"}).policy.drift_ks_pvalue == 0.5


@pytest.mark.parametrize("env", [{"BARS_LIMIT": "0"}, {"BARS_LIMIT": "1501"}, {"POLL_SECONDS": "0"},
                                 {"POLL_SECONDS": "x"}, {"DATA_MODE": "live"}])
def test_invalid_values_rejected(env):
    with pytest.raises(ConfigError):
        Settings.from_env(env)

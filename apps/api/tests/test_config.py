from app.core.config import Settings


def test_preflight_token_defaults_to_none():
    assert Settings(_env_file=None).github_preflight_token is None


def test_blank_preflight_token_is_none():
    assert Settings(_env_file=None, github_preflight_token="  ").github_preflight_token is None


def test_preflight_token_is_secret():
    s = Settings(_env_file=None, github_preflight_token="ghp_example")
    assert s.github_preflight_token.get_secret_value() == "ghp_example"
    assert "ghp_example" not in repr(s)

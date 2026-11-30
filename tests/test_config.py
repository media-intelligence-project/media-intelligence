import pytest
from pydantic import ValidationError
from media_intelligence.config import Settings

KEY = "k" * 64


def settings(**subscriptions):
    return Settings(organization="org-a", local_token="a"*32, database_url="unused", subscriptions=subscriptions)


def sub(key=KEY, url="https://b.example"):
    return {"url": url, "key": key}


def test_no_self_subscription():
    with pytest.raises(ValidationError):
        settings(**{"org-a": sub()})


def test_do_not_reuse_local_credential():
    with pytest.raises(ValidationError):
        settings(**{"org-b": sub(key="a"*32)})


def test_unique_subscription_keys():
    with pytest.raises(ValidationError):
        settings(**{"org-b": sub(), "org-c": sub()})


def test_provider_names_match_identifier_namespaces():
    with pytest.raises(ValidationError):
        settings(**{"NOT A NAMESPACE": sub()})


@pytest.mark.parametrize("url", ["ftp://b.example", "https://user:pw@b.example", "https://b.example?x=1", "b.example"])
def test_subscription_url_is_restricted(url):
    with pytest.raises(ValidationError):
        settings(**{"org-b": sub(url=url)})


def test_disabled_subscription_is_not_a_provider():
    cfg = settings(**{"org-b": {**sub(), "enabled": False}, "org-c": sub(key="c"*64, url="https://c.example/api/")})
    assert cfg.providers == {"org-c"} and cfg.subscriptions["org-c"].url == "https://c.example/api"


def test_short_keys_are_rejected():
    with pytest.raises(ValidationError):
        settings(**{"org-b": sub(key="short")})

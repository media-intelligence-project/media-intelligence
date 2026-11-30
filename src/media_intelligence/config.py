import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from pydantic import Field, field_validator, model_validator
from .models import Model, Org


class Subscription(Model):
    url: str
    key: str = Field(min_length=32, max_length=256)
    enabled: bool = True

    @field_validator("url")
    @classmethod
    def absolute_url(cls, value):
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.query or parts.fragment:
            raise ValueError("url must be an absolute HTTP(S) URL without credentials, query and fragment")
        return value.rstrip("/")


class Settings(Model):
    organization: Org
    local_token: str = Field(min_length=32)
    database_url: str
    subscriptions: dict[str, Subscription] = Field(default_factory=dict)

    @model_validator(mode="after")
    def directory(self):
        from pydantic import TypeAdapter
        adapter = TypeAdapter(Org)
        for provider in self.subscriptions:
            adapter.validate_python(provider)
        if self.organization in self.subscriptions:
            raise ValueError("Do not subscribe to this organization")
        keys = [x.key for x in self.subscriptions.values()]
        if len(keys) != len(set(keys)):
            raise ValueError("Each subscription needs its own key")
        if self.local_token in keys:
            raise ValueError("Local token and subscription keys must differ")
        return self

    @property
    def providers(self):
        return {name for name, sub in self.subscriptions.items() if sub.enabled}


def load_settings():
    directory = json.loads(Path(os.environ.get("DIRECTORY_FILE", "/config/directory.json")).read_text())
    return Settings(organization=os.environ["ORGANIZATION_ID"], local_token=os.environ["LOCAL_API_TOKEN"],
                    database_url=os.environ["DATABASE_URL"], **directory)

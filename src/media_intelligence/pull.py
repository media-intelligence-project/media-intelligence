from http.client import HTTPConnection, HTTPSConnection
import json
from urllib.parse import urlsplit

from pydantic import ValidationError

from .models import Package

MAX_PACKAGE_BYTES = 16 * 1024 * 1024


class PullError(Exception):
    pass


def fetch_public(url: str, key: str, timeout: float = 30) -> Package:
    parts = urlsplit(url)
    connection = (HTTPSConnection if parts.scheme == "https" else HTTPConnection)(parts.hostname, parts.port, timeout=timeout)
    try:
        try:
            connection.request("GET", parts.path.rstrip("/") + "/exchange/public",
                               headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
            response = connection.getresponse()
            raw = response.read(MAX_PACKAGE_BYTES + 1)
        except (OSError, ValueError) as error:
            raise PullError(f"Provider is not reachable: {type(error).__name__}") from None
        if len(raw) > MAX_PACKAGE_BYTES:
            raise PullError("Provider response exceeds the package size limit")
        if response.status != 200:
            try:
                detail = json.loads(raw).get("detail", "")
            except (ValueError, AttributeError):
                detail = ""
            raise PullError(f"Provider answered HTTP {response.status}: {detail}")
        try:
            return Package.model_validate_json(raw)
        except ValidationError:
            raise PullError("Provider response does not satisfy the profile") from None
    finally:
        connection.close()

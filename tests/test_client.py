import json
from unittest.mock import patch

from media_intelligence.client import MediaIntelligenceClient


def call(method, *args, status=200, payload=None, **kwargs):
    with patch("media_intelligence.client.HTTPSConnection", autospec=True) as transport:
        connection = transport.return_value
        response = connection.getresponse.return_value
        response.status = status
        response.read.return_value = json.dumps(payload or {}).encode()
        client = MediaIntelligenceClient("https://media.example/api/", token="test-token")
        result = getattr(client, method)(*args, **kwargs)
    connection.request.assert_called_once()
    args_, kwargs_ = connection.request.call_args
    return result, args_, kwargs_


def test_create_object_sends_authenticated_idempotent_request_and_decodes_response():
    data = {"algorithm": "sha256", "value": "a" * 64, "calculated_at": "2026-01-01T00:00:00Z"}
    created = {"id": "artifact-1", "type": "HashArtifact", **data}
    result, args, kwargs = call("create_object", "HashArtifact", data, visibility="public",
                                idempotency_key="submission-1", status=201, payload=created)
    assert args == ("POST", "/api/objects")
    assert kwargs["headers"]["Authorization"] == "Bearer test-token"
    assert kwargs["headers"]["Idempotency-Key"] == "submission-1"
    assert kwargs["headers"]["Content-Type"] == "application/json"
    assert json.loads(kwargs["body"]) == {"type": "HashArtifact", "data": data, "visibility": "public"}
    assert result == created


def test_default_creation_omits_visibility():
    _, _, kwargs = call("create_object", "Case", {"name": "C"}, status=201)
    assert json.loads(kwargs["body"]) == {"type": "Case", "data": {"name": "C"}}


def test_set_visibility_and_pull():
    _, args, kwargs = call("set_visibility", "Case:org-a:x", "private")
    assert args == ("PUT", "/api/objects/Case%3Aorg-a%3Ax/visibility")
    assert json.loads(kwargs["body"]) == {"visibility": "private"}
    _, args, _ = call("pull", "org-b")
    assert args == ("POST", "/api/subscriptions/org-b/pull")


def test_subscriber_key_management():
    _, args, kwargs = call("issue_subscriber_key", "org-b", status=201)
    assert args == ("POST", "/api/subscribers") and json.loads(kwargs["body"]) == {"recipient": "org-b"}
    _, args, _ = call("revoke_subscriber_key", "org-b")
    assert args == ("DELETE", "/api/subscribers/org-b")

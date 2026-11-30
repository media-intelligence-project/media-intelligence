from contextlib import asynccontextmanager
import hashlib
import hmac
import secrets
import json
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from sqlalchemy import text

from .config import load_settings
from .core import (Rejected, correlation_page, create, effective_public,
                   latest, matches_endpoints, merge, pending_import, new_version, public_package, visible)
from .models import (BatchRequest, CreateRequest, Package, SubscriberRequest,
                     VersionRequest, VisibilityRequest)
from .pull import MAX_PACKAGE_BYTES, PullError, fetch_public
from .storage import Store

MAX_BODY_BYTES = 2 * 1024 * 1024
security = HTTPBearer(auto_error=False)


class BodyLimit:
    """Count incoming bytes even when the client omits Content-Length."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            size += len(body)
            if size > MAX_BODY_BYTES:
                return await JSONResponse({"detail": "Request exceeds 2 MiB"}, status_code=413)(scope, receive, send)
            chunks.append(body)
            if not message.get("more_body", False):
                break
        delivered = False

        async def bounded_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, bounded_receive, send)


def create_app(settings=None, store=None, fetch=fetch_public):
    settings = settings or load_settings()
    store = store or Store(settings.database_url)
    org = settings.organization

    app = FastAPI(title="media-intelligence", version="0.2.0")
    app.add_middleware(BodyLimit)

    def local(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)]):
        if credentials is None:
            raise HTTPException(401, "Bearer authentication required", headers={"WWW-Authenticate": "Bearer"})
        if not hmac.compare_digest(credentials.credentials.encode(), settings.local_token.encode()):
            raise HTTPException(401, "Invalid credential", headers={"WWW-Authenticate": "Bearer"})
        return org

    def subscriber(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)]):
        if credentials is None:
            raise HTTPException(401, "Bearer authentication required", headers={"WWW-Authenticate": "Bearer"})
        digest = hashlib.sha256(credentials.credentials.encode()).hexdigest()
        with store.transaction() as tx:
            recipient = tx.subscriber_for(digest)
        if recipient is None:
            raise HTTPException(401, "Invalid or revoked subscription key", headers={"WWW-Authenticate": "Bearer"})
        return recipient

    @app.exception_handler(Rejected)
    async def rejected(request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ValidationError)
    async def invalid_model(request, exc):
        return JSONResponse(status_code=422, content={"detail": "Publication does not satisfy the profile"})

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        errors = [{"location": list(x["loc"]), "type": x["type"]} for x in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})

    def accepted(objects):
        return [obj for obj in objects if obj.created_by == org or obj.created_by in settings.providers]

    def allowed_view(objects):
        return visible(accepted(objects), org)

    def write_created(requests, retry_key=None, scope="objects"):
        if retry_key is not None and not 1 <= len(retry_key) <= 128:
            raise Rejected("Idempotency-Key must contain 1 to 128 characters")
        fingerprint = hashlib.sha256(json.dumps([r.model_dump(mode="json") for r in requests], sort_keys=True).encode()).hexdigest()
        with store.transaction(write=True) as tx:
            cache_key = f"{scope}:{retry_key}" if retry_key else None
            if cache_key:
                cached = tx.retry(cache_key)
                if cached:
                    if cached[0] != fingerprint:
                        raise Rejected("Idempotency-Key was used with a different request")
                    return cached[1]
            objects = tx.objects()
            created = []
            for index, request in enumerate(requests):
                try:
                    created.append(create(request, org))
                except (ValidationError, Rejected):
                    raise HTTPException(422, {"index": index, "detail": "Invalid publication"}) from None
            combined, _ = merge(objects, created)
            view = allowed_view(combined)
            if any(x.id not in view for x in created):
                raise Rejected("Creation references information unavailable to this organization")
            tx.insert(created)
            for obj, request in zip(created, requests):
                tx.set_visibility(obj.id, request.visibility, initial=True)
            response = [obj.model_dump(mode="json") for obj in created]
            if cache_key:
                tx.remember(cache_key, fingerprint, response)
            return response

    def own_object(objects, object_id):
        obj = latest(objects).get(object_id)
        if obj is None:
            raise HTTPException(404, "Object unavailable")
        if obj.created_by != org:
            raise Rejected("Imported publications have no visibility status and are never shared")
        return obj

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        with store.transaction() as tx:
            tx.connection.execute(text("SELECT 1 FROM publications LIMIT 1"))
        return {"status": "ready"}

    @app.get("/profile")
    def profile(who: Annotated[str, Depends(local)]):
        return {"profile": "media-intelligence", "schema_version": "2.0", "organization": org,
                "visibility": ["public", "private"], "default_visibility": "private",
                "robust_comparison": False}

    @app.get("/schema/package")
    def schema():
        return Package.model_json_schema()

    @app.post("/objects", status_code=201)
    def create_object(body: CreateRequest, who: Annotated[str, Depends(local)],
                      idempotency_key: Annotated[str | None, Header()] = None):
        return write_created([body], idempotency_key)[0]

    def convenience(kind, scope):
        def endpoint(body: dict, who: Annotated[str, Depends(local)],
                     idempotency_key: Annotated[str | None, Header()] = None):
            fields = dict(body)
            options = {}
            if "visibility" in fields:
                options["visibility"] = fields.pop("visibility")
            return write_created([CreateRequest(type=kind, data=fields, **options)], idempotency_key, scope)[0]
        return endpoint

    routes = {"artifacts/hashes": "HashArtifact", "artifacts/metadata": "MetadataArtifact",
              "artifacts/keywords": "KeywordArtifact", "artifacts/hosting-references": "HostingReference",
              "media-instances": "MediaInstance", "cases": "Case", "series": "Series",
              "infrastructures": "Infrastructure", "relations": "Relation"}
    for path, kind in routes.items():
        endpoint = convenience(kind, path)
        endpoint.__name__ = "create_" + kind
        app.add_api_route("/" + path, endpoint, methods=["POST"], status_code=201, name=endpoint.__name__)

    @app.post("/artifacts/batch", status_code=201)
    def batch(body: BatchRequest, who: Annotated[str, Depends(local)],
              idempotency_key: Annotated[str | None, Header()] = None):
        requests = [item if body.visibility is None or "visibility" in item.model_fields_set
                    else item.model_copy(update={"visibility": body.visibility}) for item in body.items]
        return write_created(requests, idempotency_key, "batch")

    @app.get("/objects")
    def list_objects(who: Annotated[str, Depends(local)], type: str | None = None,
                     created_by: str | None = None, algorithm: str | None = None, value: str | None = None,
                     visibility: str | None = Query(None, pattern="^(public|private)$"),
                     offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
        with store.transaction() as tx:
            objects = sorted(allowed_view(tx.objects()).values(), key=lambda x: x.id)
            status = tx.visibility()
        filtered = [x for x in objects if (type is None or x.type == type) and
                    (created_by is None or x.created_by == created_by) and
                    (algorithm is None or getattr(x, "algorithm", None) == algorithm) and
                    (value is None or getattr(x, "value", None) == value) and
                    (visibility is None or (x.created_by == org and status.get(x.id) == visibility))]
        return {"items": filtered[offset:offset+limit], "total": len(filtered), "offset": offset, "limit": limit}

    @app.get("/objects/{object_id}")
    def get_object(object_id: str, who: Annotated[str, Depends(local)]):
        with store.transaction() as tx:
            obj = allowed_view(tx.objects()).get(object_id)
        if obj is None:
            raise HTTPException(404, "Object unavailable")
        return obj

    @app.get("/objects/{object_id}/versions")
    def history(object_id: str, who: Annotated[str, Depends(local)],
                offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
        with store.transaction() as tx:
            objects = tx.objects()
        if object_id not in allowed_view(objects):
            raise HTTPException(404, "Object unavailable")
        items = sorted((x for x in objects if x.id == object_id), key=lambda x: getattr(x, "version", 0))
        return {"items": items[offset:offset+limit], "total": len(items)}

    @app.post("/objects/{object_id}/versions", status_code=201)
    def version(object_id: str, body: VersionRequest, who: Annotated[str, Depends(local)]):
        with store.transaction(write=True) as tx:
            objects = tx.objects()
            obj = new_version(objects, object_id, body, org)
            combined, _ = merge(objects, [obj])
            if obj.id not in allowed_view(combined):
                raise Rejected("Version references unavailable information")
            tx.insert([obj])
        return obj

    @app.get("/objects/{object_id}/visibility")
    def get_visibility(object_id: str, who: Annotated[str, Depends(local)]):
        with store.transaction() as tx:
            objects = tx.objects()
            own_object(objects, object_id)
            status = tx.visibility()
        return {"id": object_id, "visibility": status.get(object_id, "private"),
                "effective_public": object_id in effective_public(objects, status, org)}

    @app.put("/objects/{object_id}/visibility")
    def set_visibility(object_id: str, body: VisibilityRequest, who: Annotated[str, Depends(local)]):
        with store.transaction(write=True) as tx:
            objects = tx.objects()
            own_object(objects, object_id)
            changed = tx.set_visibility(object_id, body.visibility)
            status = tx.visibility()
        return {"id": object_id, "visibility": body.visibility, "changed": changed,
                "effective_public": object_id in effective_public(objects, status, org)}

    @app.get("/relations")
    def relations(who: Annotated[str, Depends(local)], source_id: str | None = None,
                  target_id: str | None = None, include_inactive: bool = False,
                  offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
        with store.transaction() as tx:
            objects = allowed_view(tx.objects())
        matches = [x for x in objects.values() if x.type == "Relation" and
                   (include_inactive or x.status == "active") and
                   matches_endpoints(x, source_id, target_id)]
        matches.sort(key=lambda x: x.id)
        return {"items": matches[offset:offset+limit], "total": len(matches)}

    @app.get("/correlations")
    def matches(who: Annotated[str, Depends(local)], offset: int = Query(0, ge=0),
                limit: int = Query(100, ge=1, le=500)):
        with store.transaction() as tx:
            objects = accepted(tx.objects())
        return correlation_page(objects, org, offset, limit)

    @app.post("/subscribers", status_code=201)
    def issue_key(body: SubscriberRequest, who: Annotated[str, Depends(local)]):
        if body.recipient == org:
            raise Rejected("Select a remote recipient")
        new_key = secrets.token_hex(32)
        with store.transaction(write=True) as tx:
            tx.issue_key(body.recipient, hashlib.sha256(new_key.encode()).hexdigest())
        return {"recipient": body.recipient, "key": new_key}

    @app.get("/subscribers")
    def list_subscribers(who: Annotated[str, Depends(local)]):
        with store.transaction() as tx:
            return {"items": tx.subscribers()}

    @app.delete("/subscribers/{recipient}")
    def revoke_key(recipient: str, who: Annotated[str, Depends(local)]):
        with store.transaction(write=True) as tx:
            if not tx.revoke_key(recipient):
                raise HTTPException(404, "No active key for this recipient")
        return {"recipient": recipient, "status": "revoked"}

    @app.get("/exchange/public")
    def public(recipient: Annotated[str, Depends(subscriber)]):
        with store.transaction(write=True) as tx:
            package = public_package(tx.objects(), tx.visibility(), org, recipient)
            if len(package.model_dump_json().encode()) > MAX_PACKAGE_BYTES:
                raise Rejected("Public set exceeds the package size limit; make fewer objects public")
            tx.log_pull(recipient, len(package.objects))
        return package

    @app.get("/subscriptions")
    def list_subscriptions(who: Annotated[str, Depends(local)]):
        return {"items": [{"provider": name, "url": sub.url, "enabled": sub.enabled}
                          for name, sub in sorted(settings.subscriptions.items())]}

    @app.post("/subscriptions/{provider}/pull")
    def pull(provider: str, who: Annotated[str, Depends(local)]):
        subscription = settings.subscriptions.get(provider)
        if subscription is None or not subscription.enabled:
            raise HTTPException(404, "Unknown or disabled subscription")
        try:
            package = fetch(subscription.url, subscription.key)
        except PullError as error:
            raise HTTPException(502, str(error)) from None
        with store.transaction(write=True) as tx:
            existing = tx.objects_for_ids({obj.id for obj in package.objects})
            additions = pending_import(existing, package, provider, org, settings.providers)
            tx.insert(additions)
            count = len(additions)
            tx.log_import(package.package_id, provider, count)
        return {"status": "accepted" if count else "already-present", "inserted": count,
                "package_id": str(package.package_id)}

    return app

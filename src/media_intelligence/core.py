from collections import defaultdict
from datetime import datetime, timezone
from functools import cache
from math import comb
import json

from pydantic import TypeAdapter

from .models import (
    MAX_PACKAGE_OBJECTS, VERSIONED, CreateRequest, HashArtifact, MetadataArtifact,
    KeywordArtifact, HostingReference, PublicationType, Relation,
    identifier, now, build_package,
)

ADAPTER = TypeAdapter(PublicationType)


class Rejected(ValueError):
    pass


def parse(data):
    return ADAPTER.validate_python(data)


def key(obj):
    return obj.id, getattr(obj, "version", 0)


def canonical(obj):
    return json.dumps(obj.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def create(request: CreateRequest, organization: str):
    data = dict(request.data)
    reserved = {"id", "type", "created_by", "created_at", "version", "previous_version", "modified_at"}
    if reserved & data.keys():
        raise Rejected("Creation data contains server-managed fields")
    timestamp = now()
    data.update(id=identifier(request.type, organization), type=request.type,
                created_by=organization, created_at=timestamp)
    if request.type in VERSIONED:
        data.update(version=1, previous_version=None, modified_at=timestamp)
    return parse(data)


def latest(objects):
    selected = {}
    for obj in objects:
        if obj.id not in selected or key(obj)[1] > key(selected[obj.id])[1]:
            selected[obj.id] = obj
    return selected


def visible(objects, organization):
    """Omit a relation if either endpoint is missing from this view."""
    current = latest(objects)
    by_key = {key(x): x for x in objects}
    result = dict(current)
    for i, obj in list(result.items()):
        if isinstance(obj, Relation):
            for ref in (obj.source, obj.target):
                present = (ref.id, ref.version) in by_key if ref.version else ref.id in current
                if not present:
                    result.pop(i, None)
                    break
    return result


def effective_public(objects, visibility, organization):
    """Include a public relation only when both endpoints can be shared with the subscriber."""
    current = latest(objects)
    own = {i for i, obj in current.items() if obj.created_by == organization and visibility.get(i) == "public"}
    result = set()
    for i in own:
        obj = current[i]
        if isinstance(obj, Relation):
            if not all(ref.id in own and current[ref.id].created_by == organization for ref in (obj.source, obj.target)):
                continue
        result.add(i)
    return result


def validate_set(objects):
    """Validate identity, version continuity, references and immutable fields."""
    by_key = {}
    groups = defaultdict(list)
    for obj in objects:
        previous = by_key.get(key(obj))
        if previous:
            if canonical(previous) != canonical(obj):
                raise Rejected("Conflicting publication under the same import key")
            continue
        by_key[key(obj)] = obj
        groups[obj.id].append(obj)
    current = latest(by_key.values())
    for obj in by_key.values():
        if obj.type in VERSIONED:
            chain = sorted(groups[obj.id], key=lambda x: x.version)
            if [x.version for x in chain] != list(range(1, chain[-1].version + 1)):
                raise Rejected("Required predecessor is missing")
            first = chain[0]
            for before, after in zip(chain, chain[1:]):
                if after.created_at != first.created_at or after.created_by != first.created_by or after.type != first.type:
                    raise Rejected("Version changes immutable identity properties")
                if after.modified_at < before.modified_at:
                    raise Rejected("Modification time moves backwards")
                if isinstance(after, Relation) and (
                    after.relation_type != first.relation_type or after.source.id != first.source.id or after.target.id != first.target.id
                ):
                    raise Rejected("Relation endpoint identities and type are immutable")
        if isinstance(obj, Relation):
            for ref in (obj.source, obj.target):
                endpoint = current.get(ref.id)
                if ref.version is not None:
                    endpoint = by_key.get((ref.id, ref.version))
                if endpoint is None:
                    raise Rejected("Required endpoint or endpoint version is missing")
                if ref.version is not None and endpoint.type not in VERSIONED:
                    raise Rejected("Immutable artifacts do not have version references")
    return list(by_key.values())


def merge(existing, incoming):
    combined = validate_set([*existing, *incoming])
    count = len(combined) - len({key(x) for x in existing})
    return combined, count


def new_version(objects, object_id, request, organization):
    current = latest(objects).get(object_id)
    if current is None or current.created_by != organization:
        raise Rejected("Object is not locally editable")
    if current.type not in VERSIONED:
        raise Rejected("This publication is immutable")
    if current.version != request.expected_version:
        raise Rejected("Expected predecessor is no longer current")
    immutable = {"id", "type", "created_by", "created_at", "version", "previous_version", "modified_at"}
    if isinstance(current, Relation):
        immutable |= {"source", "target", "relation_type"}
    if immutable & request.changes.keys():
        raise Rejected("Changes contain immutable fields")
    data = current.model_dump()
    data.update(request.changes)
    data.update(version=current.version + 1, previous_version=current.version, modified_at=now())
    return parse(data)


def public_package(objects, visibility, organization, recipient):
    """All effectively public own objects with complete version chains, for one subscriber."""
    if recipient == organization:
        raise Rejected("Select a known remote recipient")
    ids = effective_public(objects, visibility, organization)
    chosen = sorted((x for x in objects if x.id in ids), key=key)
    if len(chosen) > MAX_PACKAGE_OBJECTS:
        raise Rejected(f"More than {MAX_PACKAGE_OBJECTS} public publications; make fewer objects public")
    validate_set(chosen)
    return build_package(sender=organization, recipient=recipient, objects=chosen)


def pending_import(existing, package, provider, organization, subscribed):
    if provider not in subscribed or provider == organization:
        raise Rejected("Unknown provider")
    if package.sender != provider or package.recipient != organization:
        raise Rejected("Sender or recipient does not match the subscription")
    if any(obj.created_by != provider for obj in package.objects):
        raise Rejected("Redistribution of third-party publications is not supported")
    incoming = validate_set(package.objects)
    stored = {key(obj): obj for obj in existing}
    additions = []
    for obj in incoming:
        previous = stored.get(key(obj))
        if previous is None:
            additions.append(obj)
        elif canonical(previous) != canonical(obj):
            raise Rejected("Conflicting publication under the same import key")
    return additions


def import_package(existing, package, provider, organization, subscribed):
    additions = pending_import(existing, package, provider, organization, subscribed)
    return [*existing, *additions], len(additions)


def comparison_key(obj):
    if isinstance(obj, HashArtifact):
        if obj.algorithm not in {"md5", "sha1", "sha256", "sha512"}:
            return None
        return ("exact-hash", obj.algorithm, obj.value)
    if isinstance(obj, MetadataArtifact):
        value = obj.value
        if obj.key == "created_at":
            value = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
        # A duration of 1 second must match 1.0 seconds.
        value_type = "number" if obj.key == "duration_seconds" else type(value).__name__
        return ("exact-metadata", obj.metadata_type, obj.key, value_type, value)
    if isinstance(obj, KeywordArtifact):
        return ("exact-keyword", obj.source, obj.value)
    if isinstance(obj, HostingReference):
        return ("exact-resource", obj.resource)
    return None


def context_paths(object_id, view):
    describes = [x for x in view.values() if isinstance(x, Relation) and x.status == "active" and x.relation_type == "describes" and x.source.id == object_id]
    paths = []
    for edge in describes:
        paths.append({"media_instance_id": edge.target.id, "relation_ids": [edge.id]})
        for membership in view.values():
            if isinstance(membership, Relation) and membership.status == "active" and membership.source.id == edge.target.id and membership.relation_type in {"belongs-to", "instance-of"}:
                paths.append({"media_instance_id": edge.target.id, "context_id": membership.target.id,
                              "relation_ids": [edge.id, membership.id]})
    return paths


def matches_endpoints(relation, source_id, target_id):
    source, target = relation.source.id, relation.target.id

    def matches(left, right):
        return (source_id is None or source_id == left) and (target_id is None or target_id == right)

    return matches(source, target) or (relation.relation_type == "related-to" and matches(target, source))


def correlation_groups(view):
    groups = defaultdict(list)
    for obj in view.values():
        match = comparison_key(obj)
        if match is not None:
            groups[match].append(obj.id)
    return groups


def correlation_items(view, groups, offset=0, limit=None):
    @cache
    def contexts(object_id):
        return context_paths(object_id, view)

    for match in sorted(groups, key=str):
        group = groups[match]
        pair_count = comb(len(group), 2)
        if offset >= pair_count:
            offset -= pair_count
            continue
        ids = sorted(group)
        for left_index, left in enumerate(ids):
            # Each left ID pairs with every ID after it in this group.
            row_size = len(ids) - left_index - 1
            if offset >= row_size:
                offset -= row_size
                continue
            for right_index in range(left_index + 1 + offset, len(ids)):
                right = ids[right_index]
                yield {"left_id": left, "right_id": right, "rule": match[0], "rule_version": "1",
                       "match_type": "exact-value", "left_contexts": contexts(left),
                       "right_contexts": contexts(right)}
                if limit is not None:
                    limit -= 1
                    if limit == 0:
                        return
            offset = 0


def correlations(objects, organization):
    view = visible(objects, organization)
    yield from correlation_items(view, correlation_groups(view))


def correlation_page(objects, organization, offset, limit):
    view = visible(objects, organization)
    groups = correlation_groups(view)
    unsupported = sorted(obj.id for obj in view.values()
                         if isinstance(obj, HashArtifact) and comparison_key(obj) is None)
    return {"items": list(correlation_items(view, groups, offset, limit)),
            "total": sum(comb(len(group), 2) for group in groups.values()),
            "unsupported_observations": unsupported[offset:offset + limit],
            "unsupported_total": len(unsupported), "unsupported_reason": "Robust hash comparison is not implemented"}

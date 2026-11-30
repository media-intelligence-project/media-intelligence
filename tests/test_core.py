from datetime import timedelta
import pytest
from pydantic import ValidationError
from media_intelligence.models import *
from media_intelligence.core import *


def make(kind, organization="org-a", **data):
    return create(CreateRequest(type=kind, data=data), organization)


def hash_object(org="org-a", **changes):
    data = dict(algorithm="sha256", value="a"*64, calculated_at=now())
    data.update(changes)
    return make("HashArtifact", org, **data)


def public(*objects):
    return {obj.id: "public" for obj in objects}


def pull(objects, vis, recipient="org-b", provider="org-a"):
    return public_package(objects, vis, provider, recipient)


def test_normalized_hash_and_time():
    obj = hash_object(value="A"*64)
    assert obj.value == "a"*64
    assert obj.calculated_at.tzinfo is not None


@pytest.mark.parametrize("changes", [
    {"value": "short"}, {"value": "z"*64}, {"calculated_at": "2026-01-01T00:00:00"},
    {"surprise": True}, {"encoding": "base64"}, {"value": 42},
])
def test_invalid_hash(changes):
    with pytest.raises((ValidationError, Rejected)):
        hash_object(**changes)


def test_visibility_is_not_part_of_a_publication():
    with pytest.raises(ValidationError):
        hash_object(visibility="public")
    assert "visibility" not in hash_object().model_dump()


def test_identity_is_validated():
    obj = hash_object().model_dump()
    obj["created_by"] = "org-b"
    with pytest.raises(ValidationError):
        parse(obj)


def test_unknown_type_is_rejected():
    with pytest.raises(ValidationError):
        parse({"type": "Actor"})


def test_robust_is_stored_but_never_compared():
    a = hash_object(algorithm="pdq", value="opaque", algorithm_version="1", encoding="opaque")
    b = hash_object(algorithm="pdq", value="opaque", algorithm_version="1", encoding="opaque")
    assert comparison_key(a) is None
    assert list(correlations([a, b], "org-a")) == []


def test_robust_version_required():
    with pytest.raises(ValidationError):
        hash_object(algorithm="pdq", value="opaque", encoding="opaque")


def test_new_objects_are_private_by_default():
    assert CreateRequest(type="Case", data={"name": "C"}).visibility == "private"
    a = hash_object()
    assert pull([a], {}).objects == []
    assert pull([a], {a.id: "private"}).objects == []


def test_pull_contains_exactly_the_public_objects():
    a, b = hash_object(), hash_object(value="b"*64)
    package = pull([a, b], public(a))
    assert [x.id for x in package.objects] == [a.id]
    assert package.sender == "org-a" and package.recipient == "org-b"
    assert Package.model_validate_json(package.model_dump_json()) == package


def test_empty_pull_is_a_valid_package():
    package = pull([], {})
    assert package.objects == []
    assert Package.model_validate_json(package.model_dump_json()) == package


def test_visibility_change_does_not_touch_the_object():
    a = hash_object()
    before = canonical(a)
    private_pull = pull([a], {a.id: "private"})
    public_pull = pull([a], {a.id: "public"})
    assert canonical(a) == before
    assert private_pull.objects == [] and [canonical(x) for x in public_pull.objects] == [before]


def test_relation_needs_two_public_own_endpoints():
    h = hash_object(); media = make("MediaInstance", media_type="image")
    edge = make("Relation", relation_type="describes", source={"id": h.id}, target={"id": media.id})
    objects = [h, media, edge]
    assert {x.id for x in pull(objects, public(h, edge)).objects} == {h.id}
    assert {x.id for x in pull(objects, public(h, media, edge)).objects} == {h.id, media.id, edge.id}
    assert {x.id for x in pull(objects, public(h, media)).objects} == {h.id, media.id}


def test_public_package_is_complete_and_order_independent():
    h = hash_object(); media = make("MediaInstance", media_type="image"); case = make("Case", name="C")
    d = make("Relation", relation_type="describes", source={"id": h.id}, target={"id": media.id})
    b = make("Relation", relation_type="belongs-to", source={"id": media.id}, target={"id": case.id})
    objects = [h, media, case, d, b]
    package = pull(objects, public(*objects))
    assert len(package.objects) == 5
    assert len(validate_set(list(reversed(package.objects)))) == 5


def test_all_versions_of_a_public_object_are_delivered():
    case = make("Case", name="C1")
    v2 = new_version([case], case.id, VersionRequest(expected_version=1, changes={"name": "C2"}), "org-a")
    package = pull([case, v2], public(case))
    assert [x.version for x in package.objects] == [1, 2]
    with pytest.raises(Rejected):
        validate_set([v2])


def test_going_private_removes_object_from_later_pulls_but_not_from_receiver():
    a = hash_object()
    first = pull([a], public(a))
    receiver, count = import_package([], first, "org-a", "org-b", {"org-a"})
    assert count == 1
    later = pull([a], {a.id: "private"})
    assert later.objects == []
    again, count = import_package(receiver, later, "org-a", "org-b", {"org-a"})
    assert count == 0 and [x.id for x in again] == [a.id]


def test_going_public_again_delivers_it_unchanged():
    a = hash_object()
    receiver, _ = import_package([], pull([a], public(a)), "org-a", "org-b", {"org-a"})
    again, count = import_package(receiver, pull([a], public(a)), "org-a", "org-b", {"org-a"})
    assert count == 0


def test_imported_objects_are_never_redistributed():
    foreign = hash_object("org-c")
    mine = hash_object()
    objects = [foreign, mine]
    vis = public(foreign, mine)
    assert [x.id for x in pull(objects, vis).objects] == [mine.id]
    assert effective_public(objects, vis, "org-a") == {mine.id}


def test_relation_to_imported_endpoint_is_not_delivered():
    foreign = make("MediaInstance", "org-c", media_type="image")
    h = hash_object()
    edge = make("Relation", relation_type="describes", source={"id": h.id}, target={"id": foreign.id})
    package = pull([foreign, h, edge], public(foreign, h, edge))
    assert [x.id for x in package.objects] == [h.id]


def test_pull_to_self_is_rejected():
    with pytest.raises(Rejected):
        pull([], {}, recipient="org-a")


def test_repeated_import_is_idempotent_and_correlates():
    a = hash_object()
    package = pull([a], public(a))
    b = hash_object("org-b")
    imported, count = import_package([b], package, "org-a", "org-b", {"org-a"})
    assert count == 1
    again, count = import_package(imported, package, "org-a", "org-b", {"org-a"})
    assert count == 0 and len(again) == 2
    hits = list(correlations(again, "org-b"))
    assert len(hits) == 1 and {hits[0]["left_id"], hits[0]["right_id"]} == {a.id, b.id}


def test_package_round_trip():
    a = hash_object()
    package = pull([a], public(a))
    assert Package.model_validate_json(package.model_dump_json()) == package


@pytest.mark.parametrize("sender,recipient,provider", [
    ("org-a", "org-c", "org-a"), ("org-a", "org-b", "org-c"), ("org-c", "org-b", "org-a")
])
def test_wrong_exchange_identity(sender, recipient, provider):
    package = build_package(sender=sender, recipient=recipient, objects=[hash_object()])
    with pytest.raises(Rejected):
        import_package([], package, provider, "org-b", {"org-a"})


def test_unsubscribed_or_own_provider_is_rejected():
    package = build_package(sender="org-a", recipient="org-b", objects=[])
    with pytest.raises(Rejected):
        import_package([], package, "org-a", "org-b", set())
    with pytest.raises(Rejected):
        import_package([], package, "org-b", "org-b", {"org-b"})


def test_third_party_publication_in_package_is_rejected():
    package = build_package(sender="org-a", recipient="org-b", objects=[hash_object("org-c")])
    with pytest.raises(Rejected):
        import_package([], package, "org-a", "org-b", {"org-a"})


def test_incomplete_package_is_rejected_completely():
    h = hash_object(); media = make("MediaInstance", media_type="image")
    edge = make("Relation", relation_type="describes", source={"id": h.id}, target={"id": media.id})
    package = build_package(sender="org-a", recipient="org-b", objects=[h, edge])
    with pytest.raises(Rejected):
        import_package([], package, "org-a", "org-b", {"org-a"})


def test_conflict_does_not_overwrite():
    a = hash_object()
    b = parse({**a.model_dump(), "value": "b"*64})
    existing = [a]
    with pytest.raises(Rejected):
        merge(existing, [b])
    assert existing[-1].value == "a"*64


def test_equal_values_are_independent_observations():
    a, b = hash_object(), hash_object()
    merged, count = merge([a], [b])
    assert count == 1 and len(list(correlations(merged, "org-a"))) == 1


def test_different_algorithms_never_match():
    a = hash_object(algorithm="md5", value="a"*32)
    b = hash_object(algorithm="sha256", value="a"*64)
    assert list(correlations([a, b], "org-a")) == []


def test_no_self_correlation():
    assert list(correlations([hash_object()], "org-a")) == []


def test_foreign_and_stale_versions_rejected():
    case = make("Case", name="C1")
    for org, expected in [("org-b", 1), ("org-a", 2)]:
        with pytest.raises(Rejected):
            new_version([case], case.id, VersionRequest(expected_version=expected, changes={"name": "C2"}), org)


def test_artifact_cannot_be_versioned():
    a = hash_object()
    with pytest.raises(Rejected):
        new_version([a], a.id, VersionRequest(expected_version=1, changes={}), "org-a")


def test_modified_time_cannot_move_backwards():
    case = make("Case", name="C")
    data = case.model_dump()
    data.update(version=2, previous_version=1, modified_at=case.created_at-timedelta(seconds=1))
    with pytest.raises(ValidationError):
        parse(data)


def graph():
    h = hash_object()
    media = make("MediaInstance", media_type="image")
    case = make("Case", name="Synthetic case")
    describes = make("Relation", relation_type="describes", source={"id": h.id}, target={"id": media.id})
    belongs = make("Relation", relation_type="belongs-to", source={"id": media.id}, target={"id": case.id})
    return [h, media, case, describes, belongs]


def test_context_navigation_and_deactivation():
    objects = graph()
    case, edge = objects[2], objects[-1]
    assert any(x.get("context_id") == case.id for x in context_paths(objects[0].id, visible(objects, "org-a")))
    inactive = new_version(objects, edge.id, VersionRequest(expected_version=1, changes={"status": "inactive"}), "org-a")
    merged, _ = merge(objects, [inactive])
    assert not any("context_id" in x for x in context_paths(objects[0].id, visible(merged, "org-a")))


def test_endpoint_identity_is_immutable():
    objects = graph()
    with pytest.raises(Rejected):
        new_version(objects, objects[-1].id, VersionRequest(expected_version=1, changes={"target": {"id": objects[2].id}}), "org-a")


def test_relation_type_constraints():
    objects = graph()
    with pytest.raises(ValidationError):
        make("Relation", relation_type="belongs-to", source={"id": objects[0].id}, target={"id": objects[2].id})


def test_receiver_without_context_still_navigates_what_it_has():
    objects = graph()
    h, media, case, describes, belongs = objects
    package = pull(objects, public(h, media, describes))
    received, _ = import_package([], package, "org-a", "org-b", {"org-a"})
    view = visible(received, "org-b")
    assert case.id not in view and belongs.id not in view
    assert not any("context_id" in x for x in context_paths(h.id, view))
    assert any(x["media_instance_id"] == media.id for x in context_paths(h.id, view))


@pytest.mark.parametrize("kind,data", [
    ("MetadataArtifact", {"metadata_type": "image", "key": "width", "value": 640, "reliability": "checked"}),
    ("KeywordArtifact", {"value": "synthetic.png", "source": "filename"}),
    ("HostingReference", {"resource": "https://example.invalid/synthetic.png", "observed_at": "2026-01-01T00:00:00Z"}),
])
def test_other_artifacts_compare_exactly(kind, data):
    a, b = make(kind, **data), make(kind, **data)
    assert comparison_key(a) == comparison_key(b)
    assert len(list(correlations([a, b], "org-a"))) == 1


@pytest.mark.parametrize("key,value", [("local_path", "/tmp/x"), ("width", True), ("height", "640"), ("created_at", "2026-01-01")])
def test_metadata_allowlist_and_types(key, value):
    with pytest.raises(ValidationError):
        make("MetadataArtifact", metadata_type="file", key=key, value=value, reliability="unchecked")


def test_timestamp_metadata_normalization():
    a = make("MetadataArtifact", metadata_type="image", key="created_at", value="2026-01-01T01:00:00+01:00", reliability="unknown")
    b = make("MetadataArtifact", metadata_type="image", key="created_at", value="2026-01-01T00:00:00Z", reliability="checked")
    assert comparison_key(a) == comparison_key(b)


def test_strict_version_numbers():
    case = make("Case", name="C").model_dump()
    case["version"] = "1"
    with pytest.raises(ValidationError):
        parse(case)


def test_batch_only_accepts_artifacts():
    with pytest.raises(ValidationError):
        BatchRequest(items=[CreateRequest(type="Case", data={"name": "C"})])


def test_visibility_values_are_binary():
    assert VisibilityRequest(visibility="public").visibility == "public"
    with pytest.raises(ValidationError):
        VisibilityRequest(visibility="internal")


def test_package_schema_validates_example_and_rejects_old_version():
    jsonschema = pytest.importorskip("jsonschema")
    a = hash_object()
    package = pull([a], public(a))
    validator = jsonschema.Draft202012Validator(Package.model_json_schema())
    validator.validate(package.model_dump(mode="json"))
    old = {**package.model_dump(mode="json"), "schema_version": "1.0"}
    with pytest.raises(jsonschema.ValidationError):
        validator.validate(old)


def test_numeric_timestamps_are_not_silently_coerced():
    with pytest.raises(ValidationError):
        hash_object(calculated_at=0)


def test_package_metadata_is_required():
    with pytest.raises(ValidationError):
        Package.model_validate({"sender": "org-a", "recipient": "org-b", "objects": []})


@pytest.mark.parametrize("encoding,value", [("hex", "not-hex"), ("base64", "!invalid!")])
def test_robust_encoding_is_validated_without_comparison(encoding, value):
    with pytest.raises(ValidationError):
        hash_object(algorithm="other-robust", algorithm_version="1", encoding=encoding, value=value)


def test_relation_filters_match_both_endpoints_in_one_direction():
    a, b = make("Case", name="A"), make("Case", name="B")
    relation = make("Relation", relation_type="related-to", source={"id": a.id}, target={"id": b.id})
    assert matches_endpoints(relation, a.id, b.id)
    assert matches_endpoints(relation, b.id, a.id)
    assert matches_endpoints(relation, b.id, None)
    assert matches_endpoints(relation, None, a.id)
    assert not matches_endpoints(relation, a.id, a.id)
    directed = graph()[-1]
    assert matches_endpoints(directed, directed.source.id, directed.target.id)
    assert not matches_endpoints(directed, directed.target.id, directed.source.id)


def test_correlation_page_skips_pairs_and_only_resolves_returned_context(monkeypatch):
    from itertools import combinations
    from unittest.mock import Mock
    from media_intelligence import core

    groups = [[hash_object(value=digest * 64) for _ in range(size)]
              for digest, size in [("a", 5), ("b", 3)]]
    robust = hash_object(algorithm="pdq", value="opaque", algorithm_version="1", encoding="opaque")
    objects = [robust, *groups[1], *groups[0]]
    pairs = [pair for group in groups for pair in combinations(sorted(obj.id for obj in group), 2)]
    contexts = Mock(wraps=core.context_paths)
    monkeypatch.setattr(core, "context_paths", contexts)
    for offset in (0, 3, 9, 10, 12, 13, 100):
        contexts.reset_mock()
        page = correlation_page(objects, "org-a", offset, 3)
        expected = pairs[offset:offset + 3]
        assert page["total"] == len(pairs)
        assert [(hit["left_id"], hit["right_id"]) for hit in page["items"]] == expected
        assert contexts.call_count == len({endpoint for pair in expected for endpoint in pair})
        assert page["unsupported_total"] == 1
        assert page["unsupported_observations"] == ([robust.id] if offset == 0 else [])


def test_pending_import_returns_only_new_versions_and_checks_conflicts():
    original = make("Case", name="First")
    updated = new_version([original], original.id, VersionRequest(expected_version=1, changes={"name": "Second"}), "org-a")
    package = pull([original, updated], public(original))
    assert pending_import([original], package, "org-a", "org-b", {"org-a"}) == [updated]
    assert pending_import([original, updated], package, "org-a", "org-b", {"org-a"}) == []
    conflicting = original.model_copy(update={"name": "Different"})
    with pytest.raises(Rejected, match="Conflicting publication"):
        pending_import([conflicting], package, "org-a", "org-b", {"org-a"})

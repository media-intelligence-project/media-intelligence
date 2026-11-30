# Data profile 2.0

Use the four artifact types to record what you observed. Use media instances, cases, series, and infrastructure to give those observations context. The API accepts structured data. Keep original files, local paths, credentials, and personal identifiers out of submissions, and check free text before sharing it.

## Create an object

For a case, send `{"name":"Example case"}` to `POST /cases`. The generic route, `POST /objects`, accepts the same fields inside `{"type":"Case","data":{"name":"Example case"}}`. Either route accepts a top-level `visibility` field, which defaults to `private`.

| Type | POST route | Fields you supply |
|---|---|---|
| HashArtifact | `/artifacts/hashes` | `algorithm`, `value`, `calculated_at`, optional `algorithm_version` and `encoding` |
| MetadataArtifact | `/artifacts/metadata` | `metadata_type`, `key`, `value`, `reliability` |
| KeywordArtifact | `/artifacts/keywords` | `source`, `value` |
| HostingReference | `/artifacts/hosting-references` | `resource`, `observed_at` |
| MediaInstance | `/media-instances` | `media_type` |
| Case | `/cases` | `name` |
| Series | `/series` | `name`, `description` |
| Infrastructure | `/infrastructures` | `channel`, `name`, optional `external_id` |
| Relation | `/relations` | `relation_type`, `source`, `target`, optional `status` and `reason` |

The service assigns `id`, `type`, `created_by`, and `created_at`. IDs have the form `Type:organization:uuid`, with a canonical lowercase UUID. Organization IDs match `[a-z][a-z0-9-]{0,47}`. Include a timezone in timestamps. The service normalizes publication timestamps to UTC.

For allowed values and field lengths, see the [models](../src/media_intelligence/models.py). The [package schema](../schemas/package.schema.json) is also available at `GET /schema/package`. Unknown fields, object types, and profile versions fail validation.

### Batches and retries

Use `POST /artifacts/batch` for 1–500 artifacts. Pass an `items` array using the generic creation format. Set `visibility` on the batch for a common default or on an item to override it. A failed item rolls back the batch. For an invalid publication, the error identifies the item's index.

Send an `Idempotency-Key` header (1–128 characters) when retrying a create or batch request. Repeating the same request on the same endpoint returns the original result. Reusing its key for different data returns a conflict. Use a fresh key for a separate observation, even when its value is identical. Retry records persist until removed during database maintenance.

## Link observations to context

Each relation has a source and target. Use IDs returned by the API. Both endpoints must already exist when you create the relation.

| Relation | Source | Target |
|---|---|---|
| `describes` | Any artifact | MediaInstance |
| `belongs-to` | MediaInstance | Case |
| `instance-of` | MediaInstance | Series |
| `refers-to` | HostingReference | Infrastructure |
| `related-to` | Case | A different Case |

For example, post this shape to `/relations` after substituting your hash and media instance IDs. For a hosting reference to describe a media instance, its resource should identify that specific media.

```json
{
  "relation_type": "describes",
  "source": {"id": "<hash ID>"},
  "target": {"id": "<media instance ID>"}
}
```

An endpoint with just an ID follows the current available object. Add `version` to pin an endpoint to a specific version. Artifact references take only an ID. Queries for `related-to` match either direction and preserve the source and target as recorded.

## Correct a record

Artifacts are immutable. If you discover an incorrect digest, submit a new observation. For a case, media instance, series, infrastructure record, or relation, publish a new version under the same ID. For example, to rename a case currently at version 1, send this body to `POST /objects/{id}/versions`.

```json
{"expected_version": 1, "changes": {"name": "Corrected case name"}}
```

Only the owning organization can publish versions. If another writer updated the object first, read the current version before retrying. The service maintains `version`, `previous_version`, and `modified_at`. To correct a relation's type or endpoints, mark the old relation inactive in a new version and create the replacement. To change who can pull a record, update its [visibility](exchange.md) separately.

## Query records

The local bearer token gives an organization-wide view of local objects and imports from enabled providers. An unavailable ID returns 404. Subscriber keys grant access only to `GET /exchange/public`.

| GET route | What it returns |
|---|---|
| `/objects` | Current objects. Filter by `type`, `created_by`, `algorithm`, `value`, or local `visibility`. |
| `/objects/{id}` | Current publication. |
| `/objects/{id}/versions` | Version history, oldest first. |
| `/objects/{id}/visibility` | Sharing setting and effective public status for a locally owned object. |
| `/relations` | Active relations. Filter by `source_id` or `target_id`. Set `include_inactive=true` to inspect retired links. |
| `/correlations` | Matching observation pairs and the active relations leading to their media and case or series context. |

List, history, relation, and correlation queries accept `offset` and `limit`. The default page size is 100 and the maximum is 500.

## Comparison rules (version 1)

| Observation | How two records match |
|---|---|
| MD5, SHA-1, SHA-256, SHA-512 | Same algorithm and digest. Input is hexadecimal, normalized to lowercase, with 32, 40, 64, or 128 digits respectively. |
| Metadata | Same media metadata type, key, and typed value. Timestamps compare in UTC. Durations of `1` and `1.0` match. |
| Keyword | Same source and exact text, including case and whitespace. |
| Hosting reference | Identical resource string. The service does not fetch the resource. |

For metadata, use nonnegative integers for `width`, `height`, and `file_size`, a nonnegative number for `duration_seconds`, text for `mime_type`, `camera_model`, and `software`, and a timestamp with a timezone for `created_at`. Record reliability as `unknown`, `unchecked`, or `checked`.

PDQ, PhotoDNA, and other robust hashes can be stored and shared. Supply `algorithm_version` and use the encoding that matches the representation (hex is the default). The correlation endpoint lists their IDs in `unsupported_observations` because it has no comparison rule for them.

Each match reports both observation IDs, the rule and its version, and the match type `exact-value`. Linking media, cases, or series is a separate decision that requires an explicit relation.

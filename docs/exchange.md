# Share observations between two instances

Exchange lets a partner agency check whether media from its investigation matches an observation your agency has recorded. Your agency marks the observations and case links it wants to share as public and gives the partner a subscriber key. When the partner requests an update, its instance uses that key to pull your public records into its own database. Investigators can then check for matches locally while the original media files stay with each agency.

In this walkthrough, `org-a` shares a record and `org-b` pulls it. Run each command on the indicated instance using its own `API_URL` and `LOCAL_API_TOKEN` from the [local setup](../README.md#start-a-local-instance).

## On org-a, publish the observation

Set `ID` to the object ID returned when you created the observation.

```sh
curl -fsS -X PUT "$API_URL/objects/$ID/visibility" \
  -H "Authorization: Bearer $LOCAL_API_TOKEN" \
  -H 'Content-Type: application/json' -d '{"visibility":"public"}'
```

Check `effective_public` in the response. If a relation has `visibility: public` but `effective_public: false`, check both endpoints. The relation and both endpoints must belong to org-a and all three must be public. Sharing a hash alone gives subscribers the observation. To give it case context, also publish the media instance, the case, and the relations that connect them.

Visibility applies to every version of an object. The owner's database keeps the current setting in `object_visibility` and the change history in `visibility_changes`. Changing the setting leaves the published content and version intact.

## On org-a, issue a key for org-b

```sh
curl -fsS "$API_URL/subscribers" -H "Authorization: Bearer $LOCAL_API_TOKEN" \
  -H 'Content-Type: application/json' -d '{"recipient":"org-b"}'
```

Give org-b the returned `key` over a private channel. This is the only time the raw key is available. Issuing another key for org-b replaces the first. Each subscriber gets the same public objects, but its key identifies it in the provider's pull log, alongside the time and object count.

## On org-b, configure the provider and pull

Add an entry for org-a under `subscriptions` in `config/directory.json`. Use a URL reachable from org-b's API container and the key org-a just issued.

```json
{
  "subscriptions": {
    "org-a": {"url": "https://a.example", "key": "<key issued by org-a>"}
  }
}
```

```sh
docker compose up -d --force-recreate api
curl -fsS -X POST "$API_URL/subscriptions/org-a/pull" \
  -H "Authorization: Bearer $LOCAL_API_TOKEN"
```

Pulls run on demand. Org-b calls org-a's `GET /exchange/public` with its subscriber key and imports the response in one transaction. A successful pull returns `status: accepted` and the number of publications inserted. Run it again against the same data and you'll get `already-present`, even if the package ID changed. Use `GET /correlations` on org-b to find matches that include imported observations.

Each package contains the provider's own shareable objects and their version history, up to 5,000 publications and 16 MiB. The receiver checks the sender, recipient, referenced objects, and version chains before committing. If an existing ID and version arrive with different content, the whole import fails. An older package cannot roll an object back. Imported records stay out of the recipient's outgoing packages.

## Stop sharing

To withdraw an object from future pulls, repeat the visibility request with `{"visibility":"private"}`. To revoke org-b's access to the entire feed, run this on org-a.

```sh
curl -fsS -X DELETE "$API_URL/subscribers/org-b" -H "Authorization: Bearer $LOCAL_API_TOKEN"
```

Org-b keeps anything it already pulled. A missing object in a later package does not delete the local copy. Once a subscriber has received data, the provider cannot recall it or control how it is used outside the exchange.

# media-intelligence

Media Intelligence helps law enforcement teams check whether a photo or video recovered in one investigation has surfaced in another. Investigators can compare its file hash against observations from their own agency and participating partners, then follow a match to its source and any linked cases. The API also finds exact matches on metadata, keywords, and hosting references. Each agency controls which observations and case links it shares, and the original media files stay with the agency.

## Start a local instance

From the repository root, copy `.env.example` to `.env`. Set `ORGANIZATION_ID` (the examples use `org-a`). Run the following command twice, using one value for `POSTGRES_PASSWORD` and the other for `LOCAL_API_TOKEN`.

```sh
python3 -c 'import secrets; print(secrets.token_hex(32))'
```

```sh
docker compose up --build -d
. ./.env
export LOCAL_API_TOKEN
export API_URL="http://localhost:${API_PORT:-8000}"
curl -fsS "$API_URL/health/ready"
```

Compose runs the migrations before starting the API. Once the readiness check returns `{"status":"ready"}`, try the example below in the same shell. The [interactive API docs](http://localhost:8000/docs) use port 8000 by default.

## Record two observations and find their match

This example submits the same synthetic SHA-256 digest twice with different observation times. Each submission gets its own retry key so you can rerun the example without adding more records.

```sh
for day in 01 02; do
  curl -fsS "$API_URL/artifacts/hashes" \
    -H "Authorization: Bearer $LOCAL_API_TOKEN" \
    -H "Idempotency-Key: readme-hash-$day" \
    --json "{\"algorithm\":\"sha256\",\"value\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\",\"calculated_at\":\"2026-01-${day}T00:00:00Z\"}"
  echo
done

curl -fsS "$API_URL/correlations" -H "Authorization: Bearer $LOCAL_API_TOKEN" | python3 -m json.tool
```

On a fresh database you'll see one pair in `items`. Its `left_id` and `right_id` are the IDs from the two submissions. The rule is `exact-hash` because both records have the same algorithm and digest. The context lists are empty until you link the observations to media instances.

## Use the Python client

Install the package in a Python 3.12+ environment with `python -m pip install -e .`. To read the same match from Python, use the variables exported above.

```python
import os
from media_intelligence.client import MediaIntelligenceClient

api = MediaIntelligenceClient(os.environ["API_URL"], os.environ["LOCAL_API_TOKEN"])
for match in api.correlations()["items"]:
    print(match["rule"], match["left_id"], match["right_id"])
```

Both observations start private. To let another organization pull one of them, follow the [exchange walkthrough](docs/exchange.md). For other artifact types, versioning, and matching rules, see the [data profile](docs/profile.md).

Run `docker compose down` to stop the instance and keep its data. See [deployment and development](docs/deployment.md) for updates, backups, and tests.

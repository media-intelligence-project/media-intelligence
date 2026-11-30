# Deployment and development

Deploy one instance on infrastructure your agency controls. Investigators use its API to record observations and check for matches across cases. Docker Compose runs the API and a PostgreSQL database that keeps those records between restarts. You can use the instance within your agency and enable partner access when you’re ready to share selected records.

## Run the service

Follow the [README setup](../README.md#start-a-local-instance) for a first install. Compose starts PostgreSQL, runs Alembic in the one-shot `migrate` service, then starts the API. PostgreSQL is reachable inside the Compose network. The API binds to localhost on the host and runs as a non-root user with a read-only container filesystem.

Check the database connection with `GET /health/ready`. To verify which organization you're using, call `/profile` with the local token.

```sh
curl -fsS "$API_URL/profile" -H "Authorization: Bearer $LOCAL_API_TOKEN"
```

For remote subscribers, put a TLS reverse proxy or private tunnel in front of the localhost listener. Set connection and request limits there. The API accepts request bodies up to 2 MiB and the container runs Uvicorn with a concurrency limit of 32 and access logging disabled. Health checks, the package schema, and interactive docs are public.

Keep bearer tokens in authorization headers. Restrict access to the Docker host, `.env`, and `config/directory.json`, which holds inbound subscription configuration and the keys used to pull from providers. Keep secrets and package captures out of version control. Protect database volumes and backups with host permissions and disk encryption.

To rotate the local token, change `LOCAL_API_TOKEN` in `.env` and run `docker compose up -d --force-recreate api` so the container receives the new value. For subscriber keys and provider configuration, see [exchange](exchange.md).

## Back up and restore

A database dump includes publications, visibility settings and history, subscriber key digests, retry records, and exchange logs. Back up `.env` and the subscription directory separately so you can reconnect the restored instance.

```sh
mkdir -p backups
chmod 700 backups
docker compose exec -T db pg_dump -U media_intelligence -d media_intelligence -Fc > backups/database.dump
```

Test the restore on a separate deployment first. The following commands replace the backed-up database objects on the target. Stop writers before restoring and bring the API back after `pg_restore` succeeds.

```sh
docker compose stop api
docker compose exec -T db pg_restore -U media_intelligence -d media_intelligence \
  --clean --if-exists --no-owner --exit-on-error < backups/database.dump
docker compose up -d api
```

For a routine shutdown, `docker compose down` keeps the database volume. Adding `-v` deletes it.

## Update an instance

Take a backup, then stop the API while you build and migrate.

```sh
docker compose stop api
docker compose build
docker compose run --rm migrate
docker compose up -d api
```

Check `/health/ready` after startup. Pydantic is pinned for schema generation. Other dependencies use version ranges and container images use tags. For a reproducible release, record the resolved versions and image digests alongside the test results.

## Run from a checkout

Use Python 3.12+ and install the project in a virtual environment.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
```

For a local API process, export `DATABASE_URL` for a reachable PostgreSQL database, `ORGANIZATION_ID`, and `LOCAL_API_TOKEN`. Point `DIRECTORY_FILE` at your subscription configuration.

```sh
export DIRECTORY_FILE="$PWD/config/directory.json"
alembic upgrade head
uvicorn media_intelligence.main:app
```

Run `pytest -q` in the virtual environment. To include the PostgreSQL integration tests, set `TEST_DATABASE_URL` to a dedicated test database. The fixtures create and drop temporary schemas.

To run the suite in Compose, start from a configured `.env` and use a separate Compose project so tests get their own database volume.

```sh
docker compose -p media-intelligence-test -f compose.yaml -f compose.test.yaml run --build --rm tests
```

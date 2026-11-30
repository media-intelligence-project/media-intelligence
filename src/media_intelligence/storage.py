from contextlib import contextmanager
import json
from sqlalchemy import create_engine, text
from .core import canonical, key, parse


class Store:
    def __init__(self, database_url):
        self.engine = create_engine(database_url, pool_pre_ping=True)

    @contextmanager
    def transaction(self, write=False):
        with self.engine.begin() as connection:
            if write:
                # Lock before reading so two writers cannot both pass the same version or retry check.
                connection.execute(text("SELECT pg_advisory_xact_lock(73649218)"))
            yield Transaction(connection)


class Transaction:
    def __init__(self, connection):
        self.connection = connection

    def objects(self):
        rows = self.connection.execute(text("SELECT body FROM publications ORDER BY object_id, version"))
        return [parse(row[0]) for row in rows]

    def objects_for_ids(self, object_ids):
        rows = self.connection.execute(text("""
            SELECT body FROM publications WHERE object_id = ANY(CAST(:ids AS text[]))
        """), {"ids": list(object_ids)})
        return [parse(row[0]) for row in rows]

    def insert(self, objects):
        for obj in objects:
            self.connection.execute(text("""
                INSERT INTO publications (object_id, version, object_type, created_by, body)
                VALUES (:id, :version, :type, :org, CAST(:body AS jsonb))
                ON CONFLICT (object_id, version) DO NOTHING
            """), {"id": obj.id, "version": key(obj)[1], "type": obj.type,
                   "org": obj.created_by, "body": canonical(obj)})

    def visibility(self):
        rows = self.connection.execute(text("SELECT object_id, visibility FROM object_visibility"))
        return {row[0]: row[1] for row in rows}

    def set_visibility(self, object_id, visibility, initial=False):
        """Visibility covers all versions. Return False if the object already has this setting."""
        previous = self.connection.execute(text("SELECT visibility FROM object_visibility WHERE object_id=:id"),
                                           {"id": object_id}).scalar()
        if previous == visibility:
            return False
        self.connection.execute(text("""
            INSERT INTO object_visibility (object_id, visibility) VALUES (:id, :visibility)
            ON CONFLICT (object_id) DO UPDATE SET visibility = EXCLUDED.visibility, changed_at = now()
        """), {"id": object_id, "visibility": visibility})
        self.connection.execute(text("""INSERT INTO visibility_changes (object_id, previous, visibility)
            VALUES (:id, :previous, :visibility)"""),
            {"id": object_id, "previous": None if initial else previous, "visibility": visibility})
        return True

    def issue_key(self, recipient, key_sha256):
        """One key per recipient instance. Issuing again replaces the old key."""
        self.connection.execute(text("""
            INSERT INTO subscribers (recipient, key_sha256) VALUES (:recipient, :digest)
            ON CONFLICT (recipient) DO UPDATE
            SET key_sha256 = EXCLUDED.key_sha256, issued_at = now(), revoked_at = NULL
        """), {"recipient": recipient, "digest": key_sha256})

    def revoke_key(self, recipient):
        result = self.connection.execute(text("""UPDATE subscribers SET revoked_at = now()
            WHERE recipient=:recipient AND revoked_at IS NULL"""), {"recipient": recipient})
        return result.rowcount > 0

    def subscriber_for(self, key_sha256):
        return self.connection.execute(text("""SELECT recipient FROM subscribers
            WHERE key_sha256=:digest AND revoked_at IS NULL"""), {"digest": key_sha256}).scalar()

    def subscribers(self):
        rows = self.connection.execute(text("SELECT recipient, issued_at, revoked_at FROM subscribers ORDER BY recipient"))
        return [{"recipient": r[0], "issued_at": r[1].isoformat(), "revoked_at": r[2].isoformat() if r[2] else None} for r in rows]

    def log_pull(self, recipient, objects):
        self.connection.execute(text("INSERT INTO pull_records (recipient, objects) VALUES (:recipient, :objects)"),
                                {"recipient": recipient, "objects": objects})

    def retry(self, request_key):
        row = self.connection.execute(text("SELECT fingerprint, response FROM request_retries WHERE request_key=:key"), {"key": request_key}).first()
        return row

    def remember(self, request_key, fingerprint, response):
        self.connection.execute(text("""INSERT INTO request_retries (request_key, fingerprint, response)
            VALUES (:key, :fingerprint, CAST(:response AS jsonb))"""),
            {"key": request_key, "fingerprint": fingerprint, "response": json.dumps(response)})

    def log_import(self, package_id, sender, inserted):
        self.connection.execute(text("""INSERT INTO import_records (package_id, sender, inserted)
            VALUES (:id, :sender, :inserted)"""), {"id": str(package_id), "sender": sender, "inserted": inserted})

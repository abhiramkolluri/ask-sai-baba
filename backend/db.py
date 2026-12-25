"""ASV's database: Postgres, behind the small set of calls the app already makes.

    get_client().collections.get("SavedDiscourse").query.fetch_objects(filters=…, sort=…)
    get_client().collections.get("ChatThread").data.insert(properties={…})

App records (accounts, chats, saved discourses, groups, feedback) live in `records`,
one JSON row each. "Article" and "Passage" read the Sai Rhythms library tables, which
only ingestion/load_postgres.py writes; see search/pg_library.py for passage search.

DATABASE_URL is the server. Its certificate must be given too, as DATABASE_CA (a file)
or DATABASE_CA_PEM (its text); a connection that is not encrypted, or that reaches a
server without that certificate, is refused.
"""

import json
import os
import re
import tempfile
import threading
import uuid as uuid_mod
from datetime import datetime, timezone
from types import SimpleNamespace

# Every field an app record can have, so a missing one reads as None, and which are dates.
RECORDS = {
    "UserAccount": "first_name last_name email password_hash auth_provider created_at@ username",
    "PasswordResetToken": "user_email token_hash created_at@ expires_at@ used used_at@",
    "SavedDiscourse": "user_email article_uuid title content_preview link collection_name saved_at@ "
                      "highlights_json question_context bookmarked",
    "ChatThread": "user_email title created_at@ last_updated@ messages_json",
    "Conversation": "session_id user_id messages_json last_updated@ created_at@",
    "UserQuery": "query_text response score citation user_email created_at@",
    "Feedback": "question answer feedback_type reason additional_comments created_at@ discourse_title "
                "discourse_id discourse_source",
    "ApiKey": "name key_hash key_prefix created_at@ revoked rate_per_minute",
    "StudyGroup": "name description owner_email created_at@ last_activity_at@",
    "GroupMember": "group_id user_email username display_name role status invited_by created_at@",
    "GroupDiscourse": "group_id article_uuid title content_preview link collection_name added_by added_by_name added_at@",
    "GroupAnnotation": "group_id group_discourse_id text comment author_email author_name created_at@ updated_at@ "
                       "edited_by edited_by_name",
    "GroupThread": "group_id title messages_json added_by added_by_name added_at@",
    "GroupFolder": "group_id parent_id name created_by created_at@",
    "GroupFile": "group_id folder_id name size storage_key status uploaded_by uploaded_by_name uploaded_at@",
    "GroupActivity": "group_id actor_email actor_name action target_type target_id summary created_at@",
}
FIELDS = {c: [f.rstrip("@") for f in s.split()] for c, s in RECORDS.items()}
DATES = {c: {f[:-1] for f in s.split() if f.endswith("@")} for c, s in RECORDS.items()}

RECORD_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    collection text NOT NULL, id uuid NOT NULL, props jsonb NOT NULL, PRIMARY KEY (collection, id));
CREATE INDEX IF NOT EXISTS records_email ON records (collection, lower(props->>'email')) WHERE props ? 'email';
CREATE INDEX IF NOT EXISTS records_user ON records (collection, lower(props->>'user_email')) WHERE props ? 'user_email';
CREATE INDEX IF NOT EXISTS records_group ON records (collection, lower(props->>'group_id')) WHERE props ? 'group_id';
"""

ARTICLE_FIELDS = ("title content link location occasion collection_name book volume chapter_index year date "
                  "tags search_titles").split()
_NUMBERS = {"volume", "chapter_index", "year", "chunk_index"}


# ---------------------------------------------------------------- connection

_pool, _lock = None, threading.Lock()


def connect_args():
    path = os.getenv("DATABASE_CA")
    if not path:
        path = os.path.join(tempfile.gettempdir(), "asv-database-ca.crt")
        with open(path, "w") as f:
            f.write(os.environ["DATABASE_CA_PEM"].replace("\\n", "\n"))
    return {"sslmode": "verify-ca", "sslrootcert": path, "connect_timeout": 10}


def pool():
    global _pool
    with _lock:
        if _pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            _pool = ConnectionPool(os.environ["DATABASE_URL"], min_size=2, max_size=8, timeout=10, open=True,
                                   check=ConnectionPool.check_connection, max_idle=300,
                                   kwargs={"row_factory": dict_row, **connect_args()})
        return _pool


def run(sql, args=None):
    with pool().connection() as c:
        cur = c.execute(sql, args)
        return cur.fetchall() if cur.description else cur.rowcount


# ---------------------------------------------------------------- filters

class Filter:
    """Conditions: Filter.by_property("year").equal(1972) & Filter.by_property(…)…"""

    def __init__(self, op, parts):
        self.op, self.parts = op, parts

    def __and__(self, other): return Filter("and", [self, other])
    def __or__(self, other): return Filter("or", [self, other])

    @staticmethod
    def any_of(filters): return Filter("or", list(filters))
    @staticmethod
    def all_of(filters): return Filter("and", list(filters))
    @staticmethod
    def by_property(name): return _Property(name)
    @staticmethod
    def by_id(): return _Property(None)


class _Property:
    def __init__(self, name): self.name = name
    def _f(self, op, value): return Filter(op, (self.name, value))
    def equal(self, v): return self._f("=", v)
    def not_equal(self, v): return self._f("<>", v)
    def greater_or_equal(self, v): return self._f(">=", v)
    def less_or_equal(self, v): return self._f("<=", v)
    def like(self, v): return self._f("like", v)
    def contains_any(self, v): return self._f("any", list(v))
    def contains_all(self, v): return self._f("all", list(v))
    def has(self, v): return self._f("has", v)   # a list field, such as tags, holds this value


class Sort:
    def __init__(self, name, ascending): self.name, self.ascending = name, ascending
    @staticmethod
    def by_property(name, ascending=True): return Sort(name, ascending)


class MetadataQuery:
    def __init__(self, **_): pass


def condition(f, column, id_column, args):
    """SQL for a Filter. `column(name, value)` gives a field's expression; values only
    ever travel as query arguments."""
    if f is None: return "true"
    if f.op in ("and", "or"):
        if not f.parts: return "true" if f.op == "and" else "false"
        return "(" + f" {f.op} ".join(condition(p, column, id_column, args) for p in f.parts) + ")"
    name, value = f.parts
    def arg(v):
        args[f"f{len(args)}"] = v
        return f"%(f{len(args) - 1})s"
    if name is None:
        return f"{id_column} = ANY({arg([str(v) for v in value])}::uuid[])"
    col = column(name, value)
    if f.op == "has": return f"{arg(value)} = ANY({col})"
    if f.op == "like":
        text = re.sub(r"([\\%_])", r"\\\1", value).replace("*", "%")
        return f"{col} ILIKE {arg(text)}"
    if f.op in ("any", "all"):   # each value as a whole word or phrase
        phrases = [re.findall(r"\w+", str(v)) for v in value]
        hits = [f"{col} ~* {arg(chr(92) + 'm' + (chr(92) + 'W+').join(p) + chr(92) + 'M')}" for p in phrases if p]
        return "(" + (" or " if f.op == "any" else " and ").join(hits) + ")" if hits else "true"
    if isinstance(value, str) and f.op in ("=", "<>"):
        return f"lower({col}) {'=' if f.op == '=' else 'IS DISTINCT FROM'} lower({arg(value)})"
    return f"{col} {f.op} {arg(value)}"


def article_column(name, value=None):
    if name not in ARTICLE_FIELDS: raise ValueError(f"unknown article field {name!r}")
    return f"a.{name}"


# ---------------------------------------------------------------- collections

def _object(uid, props, score=None):
    return SimpleNamespace(uuid=uuid_mod.UUID(str(uid)), properties=props, metadata=SimpleNamespace(score=score))


class _Records:
    """One kind of app record."""

    def __init__(self, name):
        self.name = name
        self.query = self.data = self

    def _column(self, field, value):
        if field not in FIELDS[self.name]: raise ValueError(f"unknown {self.name} field {field!r}")
        text = f"(props->>'{field}')"
        if field in DATES[self.name]: return f"{text}::timestamptz"
        if isinstance(value, bool): return f"{text}::boolean"
        return f"{text}::numeric" if isinstance(value, (int, float)) else text

    def _encode(self, props):
        out = {}
        for k, v in props.items():
            if k not in FIELDS[self.name]: raise ValueError(f"unknown {self.name} field {k!r}")
            if isinstance(v, datetime):   # a date without a zone is the server's own clock, UTC
                v = (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
            # Postgres text cannot hold a NUL character.
            out[k] = v.replace("\x00", "") if isinstance(v, str) else v
        return json.dumps(out)

    def _decode(self, row):
        props = {f: row["props"].get(f) for f in FIELDS[self.name]}
        for f in DATES[self.name]:
            if isinstance(props[f], str): props[f] = datetime.fromisoformat(props[f].replace("Z", "+00:00"))
        return _object(row["id"], props)

    def fetch_objects(self, filters=None, limit=None, sort=None, return_properties=None):
        args = {"collection": self.name}
        sql = f"SELECT id, props FROM records WHERE collection = %(collection)s AND {condition(filters, self._column, 'id', args)}"
        if sort: sql += f" ORDER BY {self._column(sort.name, None)} {'ASC' if sort.ascending else 'DESC'} NULLS LAST"
        if limit is not None:
            args["limit"] = limit; sql += " LIMIT %(limit)s"
        return SimpleNamespace(objects=[self._decode(r) for r in run(sql, args)])

    def fetch_object_by_id(self, uid):
        rows = run("SELECT id, props FROM records WHERE collection = %s AND id = %s", (self.name, str(uid)))
        return self._decode(rows[0]) if rows else None

    def iterator(self, return_properties=None):
        return iter(self.fetch_objects().objects)

    def insert(self, properties, uuid=None):
        uid = uuid_mod.UUID(str(uuid)) if uuid else uuid_mod.uuid4()
        run("INSERT INTO records (collection, id, props) VALUES (%s, %s, %s::jsonb)", (self.name, uid, self._encode(properties)))
        return uid

    def update(self, uuid, properties):
        if not run("UPDATE records SET props = props || %s::jsonb WHERE collection = %s AND id = %s",
                   (self._encode(properties), self.name, str(uuid))):
            raise LookupError(f"no {self.name} {uuid}")

    def delete_by_id(self, uuid):
        return run("DELETE FROM records WHERE collection = %s AND id = %s", (self.name, str(uuid))) > 0

    def delete_many(self, where):
        args = {"collection": self.name}
        return run(f"DELETE FROM records WHERE collection = %(collection)s AND {condition(where, self._column, 'id', args)}", args)


class _Articles:
    """The library's talks and chapters, read only."""

    def __init__(self):
        self.query = self

    def fetch_objects(self, filters=None, limit=None, sort=None, return_properties=None):
        args, fields = {}, return_properties or ARTICLE_FIELDS
        columns = ", ".join(article_column(f) for f in fields)
        sql = f"SELECT a.id, {columns} FROM articles a WHERE {condition(filters, article_column, 'a.id', args)}"
        if sort: sql += f" ORDER BY {article_column(sort.name)} {'ASC' if sort.ascending else 'DESC'} NULLS LAST, a.id"
        if limit is not None:
            args["limit"] = limit; sql += " LIMIT %(limit)s"
        return SimpleNamespace(objects=[_object(r.pop("id"), r) for r in run(sql, args)])

    def fetch_object_by_id(self, uid):
        """By id, or by the id the talk had in the old library. A few talks that people
        saved are not on Sai Rhythms; they open from `kept_articles` and are not searched."""
        columns = ", ".join(article_column(f) for f in ARTICLE_FIELDS)
        rows = run(f"SELECT a.id, {columns} FROM articles a WHERE a.id = %(id)s OR a.old_ids @> ARRAY[%(id)s]::uuid[] "
                   "ORDER BY a.id = %(id)s DESC LIMIT 1", {"id": str(uid)})
        rows = rows or run("SELECT id, props FROM kept_articles WHERE id = %s", (str(uid),))
        if not rows: return None
        row = rows[0]
        return _object(row["id"], row["props"] if "props" in row else {k: v for k, v in row.items() if k != "id"})

    def iterator(self, return_properties=None):
        return iter(self.fetch_objects(return_properties=return_properties).objects)


class _Client:
    def __init__(self):
        self.collections = self

    def get(self, name):
        if name == "Article": return _Articles()
        if name in RECORDS: return _Records(name)
        raise ValueError(f"unknown collection {name!r}")

    def exists(self, name): return name == "Article" or name in RECORDS
    def is_live(self): return bool(run("SELECT 1"))


_client = _Client()


def get_client():
    return _client


def init_schema():
    """Fail at start-up, not on the first request, if the database is not ready."""
    n = run("SELECT count(*) AS n FROM articles")[0]["n"]
    run("SELECT 1 FROM records LIMIT 1")
    if not n: raise RuntimeError("the library is empty; run ingestion/load_postgres.py")
    print(f"Database ready: {n} discourses")

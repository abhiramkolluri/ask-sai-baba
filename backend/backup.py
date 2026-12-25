"""Daily backup of ASV's accounts, chats, saved discourses, groups and feedback.

Writes every row of `records` to a private storage bucket, reads the file back and
checks it, then removes copies older than KEEP_DAYS. The library is not included: it
only changes when it is reloaded, and its source files are in the bucket's library/.

  python backup.py                    back up (Railway runs this daily)
  python backup.py restore <file>     put one backup back, replacing `records`

Needs DATABASE_* and BACKUP_S3_{BUCKET,ENDPOINT,REGION,ACCESS_KEY_ID,SECRET_ACCESS_KEY}.
"""

import gzip, hashlib, json, os, sys
from datetime import datetime, timedelta, timezone

import boto3

import db

KEEP_DAYS = 30
BUCKET = os.environ["BACKUP_S3_BUCKET"]
s3 = boto3.client("s3", endpoint_url=os.environ["BACKUP_S3_ENDPOINT"], region_name=os.getenv("BACKUP_S3_REGION", "auto"),
                  aws_access_key_id=os.environ["BACKUP_S3_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["BACKUP_S3_SECRET_ACCESS_KEY"])


def read(name):
    body = gzip.decompress(s3.get_object(Bucket=BUCKET, Key=name)["Body"].read())
    return body, [json.loads(line) for line in body.splitlines()]


def backup():
    rows = db.run("SELECT collection, id::text, props FROM records ORDER BY collection, id")
    if not any(r["collection"] == "UserAccount" for r in rows):
        sys.exit("no accounts found; not saving an empty backup")
    body = "\n".join(json.dumps([r["collection"], r["id"], r["props"]], ensure_ascii=False) for r in rows).encode()
    name = f"records/{datetime.now(timezone.utc):%Y-%m-%dT%H%M}.jsonl.gz"
    s3.put_object(Bucket=BUCKET, Key=name, Body=gzip.compress(body))
    saved, parsed = read(name)
    if hashlib.sha256(saved).digest() != hashlib.sha256(body).digest() or len(parsed) != len(rows):
        sys.exit(f"{name} does not match the database")
    cutoff, removed = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS), 0
    for o in s3.list_objects_v2(Bucket=BUCKET, Prefix="records/").get("Contents", []):
        if o["LastModified"] < cutoff:
            s3.delete_object(Bucket=BUCKET, Key=o["Key"]); removed += 1
    print(f"backed up {len(rows)} records to {name}; removed {removed} old copies")


def restore(name, table="records"):
    _, rows = read(name)
    with db.pool().connection() as c, c.cursor() as cur:   # all or nothing
        cur.execute(f"DELETE FROM {table}")
        cur.executemany(f"INSERT INTO {table} (collection, id, props) VALUES (%s, %s, %s::jsonb)",
                        [(c_, i, json.dumps(p)) for c_, i, p in rows])
    print(f"restored {len(rows)} records from {name} to {table}")


if __name__ == "__main__":
    restore(sys.argv[2]) if sys.argv[1:2] == ["restore"] else backup()
    db.pool().close()

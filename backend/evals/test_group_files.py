"""Study-group slides (group_files.py) with an in-memory repo and store. No network.

    venv/bin/python evals/test_group_files.py
"""
import os
import sys
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

import group_files as gf  # noqa: E402
from groups import Groups, GroupError, _now  # noqa: E402
from fake_repo import FakeRepo  # noqa: E402

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def status(fn):
    try:
        fn()
    except GroupError as e:
        return e.status
    return None


class FakeStore:
    def __init__(self):
        self.objects = {}

    def upload_url(self, key, content_type, size):
        return key

    def download_url(self, key, name, content_type, inline):
        return f"{key}|{name}|{inline}"

    def size(self, key):
        return self.objects.get(key)

    def delete(self, key):
        self.objects.pop(key, None)


A, B, C, X = "owner@x.com", "bob@x.com", "cara@x.com", "outsider@x.com"
repo, store = FakeRepo(), FakeStore()
g = Groups(repo)
files = gf.GroupFiles(g, store)
for e in (A, B, C, X):
    g.ensure_user(e, e.split("@")[0])
gid = g.create(A, "Gita")["id"]
other = g.create(X, "Other")["id"]
for e in (B, C):
    g.invite(gid, A, e)
    g.respond(gid, e, True)


def upload(email, name, size=100, folder=None, group=gid):
    up = files.start_upload(group, email, name, size, folder)
    store.objects[up["upload_url"]] = size
    return files.finish_upload(group, up["file"]["id"], email)


# folders
s1 = files.create_folder(gid, A, "  Session 1 ")
check("folder name is tidied", s1["name"] == "Session 1" and s1["parent_id"] is None)
check("duplicate folder name rejected", status(lambda: files.create_folder(gid, B, "session 1")) == 409)
sub = files.create_folder(gid, B, "Handouts", s1["id"])
check("folders nest", sub["parent_id"] == s1["id"])
deep = files.create_folder(gid, A, "d4", files.create_folder(gid, A, "d3", sub["id"])["id"])
check("nesting is limited", status(lambda: files.create_folder(gid, A, "d5", deep["id"])) == 400)
check("empty folder name rejected", status(lambda: files.create_folder(gid, A, "  ")) == 400)
theirs = files.create_folder(other, X, "Theirs")["id"]
check("another group's folder can't be used", status(lambda: files.start_upload(gid, A, "a.pdf", 1, theirs)) == 404)

# uploads
up = files.start_upload(gid, A, "Week 1.pptx", 100, s1["id"])
fid = up["file"]["id"]
check("not listed until uploaded", files.list(gid, A)["files"] == [])
check("can't finish before the file arrives", status(lambda: files.finish_upload(gid, fid, A)) == 409)
store.objects[up["upload_url"]] = 99
check("can't finish with the wrong size", status(lambda: files.finish_upload(gid, fid, A)) == 409)
store.objects[up["upload_url"]] = 100
check("only the uploader can finish", status(lambda: files.finish_upload(gid, fid, B)) == 404)
files.finish_upload(gid, fid, A)
files.finish_upload(gid, fid, A)
listed = files.list(gid, B)["files"]
check("members see it in its folder", [(f["name"], f["folder_id"]) for f in listed] == [("Week 1.pptx", s1["id"])])
check("storage key is never exposed", "storage_key" not in listed[0])
check("finishing twice logs once", sum(a["action"] == "added_file" for a in g.activity(gid, A)["activity"]) == 1)
check("duplicate file name rejected", status(lambda: files.start_upload(gid, B, "week 1.PPTX", 5, s1["id"])) == 409)
check("same name is fine in another folder", files.start_upload(gid, B, "Week 1.pptx", 5)["file"]["folder_id"] is None)
check("web pages and unknown types rejected",
      all(status(lambda n=n: files.start_upload(gid, A, n, 5)) == 400 for n in ("x.html", "x.svg", "pdf", "x.pdf.exe")))
check("too-large file rejected", status(lambda: files.start_upload(gid, A, "b.pdf", gf.MAX_FILE_BYTES + 1)) == 413)
check("bad sizes rejected", all(status(lambda s=s: files.start_upload(gid, A, "b.pdf", s)) == 400
                                for s in (0, -1, "5", None, True)))

# access
check("non-members get 404 everywhere", all(status(fn) == 404 for fn in (
    lambda: files.list(gid, X), lambda: files.link(gid, fid, X), lambda: files.start_upload(gid, X, "a.pdf", 1),
    lambda: files.create_folder(gid, X, "a"), lambda: files.delete_file(gid, fid, X),
    lambda: files.update_file(gid, fid, X, {"name": "a"}))))
check("a file can't be reached through another group", status(lambda: files.link(other, fid, X)) == 404)
check("PowerPoint downloads", files.link(gid, fid, B)["url"].endswith("|False"))
pdf = upload(B, "Questions.pdf")
check("PDF opens in the browser", files.link(gid, pdf["id"], C)["url"].endswith("|True"))
check("PDF can be downloaded", files.link(gid, pdf["id"], C, download=True)["url"].endswith("|False"))

# changing things
check("other members can't rename or delete", status(lambda: files.update_file(gid, pdf["id"], C, {"name": "z"})) == 403
      and status(lambda: files.delete_file(gid, pdf["id"], C)) == 403)
moved = files.update_file(gid, pdf["id"], B, {"name": "Session questions", "folder_id": s1["id"]})
check("uploader renames and moves; type is kept", (moved["name"], moved["folder_id"]) == ("Session questions.pdf", s1["id"]))
check("renaming alone doesn't move", files.update_file(gid, pdf["id"], A, {"name": "Q.pdf"})["folder_id"] == s1["id"])
check("move to top level", files.update_file(gid, pdf["id"], A, {"folder_id": None})["folder_id"] is None)
check("non-empty folder can't be deleted", status(lambda: files.delete_folder(gid, s1["id"], A)) == 409)
check("only creator or owner deletes a folder", status(lambda: files.delete_folder(gid, deep["id"], C)) == 403)
files.delete_folder(gid, deep["id"], A)
check("empty folder is deleted", deep["id"] not in [f["id"] for f in files.list(gid, A)["folders"]])
key = repo.get("GroupFile", pdf["id"])["storage_key"]
files.delete_file(gid, pdf["id"], B)
check("deleting removes the stored file too", key not in store.objects and not repo.get("GroupFile", pdf["id"]))

# limits and cleanup
stale = files.start_upload(gid, A, "stale.pdf", 5)
store.objects[stale["upload_url"]] = 5
repo.update("GroupFile", stale["file"]["id"], {"uploaded_at": _now() - timedelta(hours=2)})
files.start_upload(gid, A, "next.pdf", 5)
check("abandoned uploads are cleared", stale["upload_url"] not in store.objects
      and not repo.get("GroupFile", stale["file"]["id"]))
big = g.create(A, "Big")["id"]
for i in range(gf.MAX_GROUP_BYTES // gf.MAX_FILE_BYTES):
    upload(A, f"{i}.pdf", gf.MAX_FILE_BYTES, group=big)
check("group space limit", status(lambda: files.start_upload(big, A, "more.pdf", 1)) == 409)
kept = len(store.objects)
g.delete(big, A)
files.purge(big)
check("deleting a group removes only its files", len(store.objects) == kept - 20
      and repo.find("GroupFile", group_id=big) == [] and len(files.list(gid, A)["files"]) == 1)

# signed links (made offline)
os.environ.pop("FILES_S3_BUCKET", None)
check("unconfigured storage says so", status(lambda: gf.FileStore().upload_url("k", "t", 1)) == 503)
os.environ.update(FILES_S3_BUCKET="test-bucket", FILES_S3_ACCESS_KEY_ID="AKIAEXAMPLE", FILES_S3_SECRET_ACCESS_KEY="x")
put = urlparse(gf.FileStore().upload_url("groups/1/a.pdf", "application/pdf", 7))
q = parse_qs(put.query)
check("upload link is private-bucket S3 over https", put.scheme == "https" and put.netloc == "test-bucket.s3.amazonaws.com")
check("upload link fixes size and type", q["X-Amz-SignedHeaders"] == ["content-length;content-type;host"])
check("upload link has no checksum the browser can't send", "checksum" not in put.query.lower())
get = parse_qs(urlparse(gf.FileStore().download_url("k", 'Gītā "1".pdf', "application/pdf", True)).query)
check("file names are safely encoded", get["response-content-disposition"]
      == ["inline; filename=\"G_t_ _1_.pdf\"; filename*=UTF-8''G%C4%ABt%C4%81%20%221%22.pdf"])
os.environ.update(FILES_S3_ENDPOINT="https://acct.r2.cloudflarestorage.com", FILES_S3_REGION="auto")
check("another provider needs only settings",
      "acct.r2.cloudflarestorage.com" in gf.FileStore().upload_url("k", "application/pdf", 1))

print(f"\n{len(fails)} failure(s)")
sys.exit(1 if fails else 0)

"""Slides shared in a study group, organised in folders.

Folders and file details are rows (``GroupFolder``, ``GroupFile``). The files
themselves are in a private S3 bucket, and browsers upload and download them
directly with short-lived signed links: nothing large passes through API Gateway
(10 MB limit) or the one small app server. Membership is checked each time a
link is issued.

Nothing here is specific to AWS. ``FileStore`` uses only signed PUT/GET, HEAD and
DELETE, which S3-compatible services (Cloudflare R2, Backblaze B2, ...) also
support, and rows hold a storage key rather than a URL. To move, copy the objects
and change the ``FILES_S3_*`` settings.
"""

import logging
import os
import uuid
from datetime import timedelta
from urllib.parse import quote

from groups import GroupError, _iso, _now, _parse_iso

log = logging.getLogger(__name__)

# Extension -> content type. Ours, never the browser's: it decides how the file
# is served back, so nothing uploaded can be served as a web page.
FILE_TYPES = {
    "pdf": "application/pdf",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "ppt": "application/vnd.ms-powerpoint",
    "odp": "application/vnd.oasis.opendocument.presentation",
    "key": "application/vnd.apple.keynote",
}
MB = 1024 * 1024
MAX_FILE_BYTES = 25 * MB
MAX_GROUP_BYTES = 500 * MB
MAX_FILES = 500
MAX_FOLDERS = 200
MAX_DEPTH = 4
LINK_SECONDS = 600
# An upload that was started but never finished is cleared after this long.
ABANDONED_AFTER = timedelta(hours=1)


class FileStore:
    """A private bucket. Settings are read on first use, so the app runs without
    them and only this feature is unavailable."""

    def __init__(self):
        self._client = None

    @property
    def bucket(self):
        name = os.getenv("FILES_S3_BUCKET")
        if not name:
            raise GroupError(503, "File sharing isn't set up yet.")
        return name

    def _s3(self):
        if self._client is None:
            import boto3
            from botocore.config import Config
            # Without explicit keys, boto3 uses the AWS server's own role.
            self._client = boto3.client(
                "s3",
                endpoint_url=os.getenv("FILES_S3_ENDPOINT") or None,
                region_name=os.getenv("FILES_S3_REGION") or "us-east-1",
                aws_access_key_id=os.getenv("FILES_S3_ACCESS_KEY_ID") or None,
                aws_secret_access_key=os.getenv("FILES_S3_SECRET_ACCESS_KEY") or None,
                # "when_required": otherwise boto3 signs a checksum header that
                # browsers don't send and some S3-compatible services reject.
                config=Config(signature_version="s3v4",
                              request_checksum_calculation="when_required",
                              response_checksum_validation="when_required"),
            )
        return self._client

    def upload_url(self, key, content_type, size):
        # Type and size are signed, so the link accepts only the declared file.
        return self._s3().generate_presigned_url("put_object", ExpiresIn=LINK_SECONDS, Params={
            "Bucket": self.bucket, "Key": key, "ContentType": content_type, "ContentLength": size})

    def download_url(self, key, name, content_type, inline):
        ascii_name = "".join(c if c.isascii() and c.isprintable() and c not in '"\\' else "_" for c in name)
        disposition = (f'{"inline" if inline else "attachment"}; filename="{ascii_name}"; '
                       f"filename*=UTF-8''{quote(name, safe='')}")
        return self._s3().generate_presigned_url("get_object", ExpiresIn=LINK_SECONDS, Params={
            "Bucket": self.bucket, "Key": key, "ResponseContentType": content_type,
            "ResponseContentDisposition": disposition})

    def size(self, key):
        """Stored size in bytes, or None if there is no such object."""
        from botocore.exceptions import ClientError
        try:
            return self._s3().head_object(Bucket=self.bucket, Key=key)["ContentLength"]
        except ClientError as e:
            # S3 answers 403 for a missing object when the caller can't list.
            if e.response["ResponseMetadata"]["HTTPStatusCode"] in (403, 404):
                return None
            raise

    def delete(self, key):
        self._s3().delete_object(Bucket=self.bucket, Key=key)


def _clean_name(value, what):
    name = " ".join("".join(c if c.isprintable() else " " for c in str(value or "")).split())
    if not name:
        raise GroupError(400, f"{what} name is required")
    if len(name) > 120:
        raise GroupError(400, f"{what} name must be 120 characters or fewer")
    return name


def _extension(name):
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


class GroupFiles:
    def __init__(self, groups, store):
        self.groups = groups
        self.repo = groups.repo
        self.store = store

    # ---- helpers -----------------------------------------------------------

    @staticmethod
    def _folder_out(f):
        return {
            "id": f["id"],
            "name": f.get("name") or "",
            "parent_id": f.get("parent_id") or None,
            "created_by": f.get("created_by"),
            "created_at": _iso(f.get("created_at")),
        }

    @staticmethod
    def _file_out(f):
        return {
            "id": f["id"],
            "name": f.get("name") or "",
            "folder_id": f.get("folder_id") or None,
            "size": int(f.get("size") or 0),
            "uploaded_by": f.get("uploaded_by"),
            "uploaded_by_name": f.get("uploaded_by_name") or "",
            "uploaded_at": _iso(f.get("uploaded_at")),
        }

    def _row(self, coll, group_id, row_id, what):
        row = self.repo.get(coll, row_id) if row_id else None
        if not row or row.get("group_id") != group_id:
            raise GroupError(404, f"{what} not found in this group")
        return row

    def _folder(self, group_id, folder_id):
        return self._row("GroupFolder", group_id, folder_id, "Folder")

    def _file(self, group_id, file_id, status="ready"):
        row = self._row("GroupFile", group_id, file_id, "File")
        if status and row.get("status") != status:
            raise GroupError(404, "File not found in this group")
        return row

    def _parent(self, group_id, folder_id):
        """Validate an optional folder id. "" is the top level."""
        return self._folder(group_id, folder_id)["id"] if folder_id else ""

    @staticmethod
    def _require_manager(member, email, owner_field, row):
        if member.get("role") != "owner" and row.get(owner_field) != email:
            raise GroupError(403, "Only the person who added this, or the group's owner, can change it")

    @staticmethod
    def _require_unique(rows, parent_field, parent_id, name, what, ignore_id=None):
        for r in rows:
            if (r["id"] != ignore_id and (r.get(parent_field) or "") == parent_id
                    and (r.get("name") or "").lower() == name.lower()):
                raise GroupError(409, f'There\'s already a {what} called "{name}" here.')

    def _ready_files(self, group_id):
        return [f for f in self.repo.find("GroupFile", group_id=group_id) if f.get("status") == "ready"]

    # ---- reading -----------------------------------------------------------

    def list(self, group_id, email):
        self.groups.require_active_member(group_id, email)
        return {
            "folders": [self._folder_out(f) for f in self.repo.find("GroupFolder", group_id=group_id)],
            "files": [self._file_out(f) for f in self._ready_files(group_id)],
        }

    def link(self, group_id, file_id, email, download=False):
        self.groups.require_active_member(group_id, email)
        f = self._file(group_id, file_id)
        ext = _extension(f["name"])
        inline = ext == "pdf" and not download  # browsers can show PDFs only
        return {"url": self.store.download_url(f["storage_key"], f["name"], FILE_TYPES[ext], inline)}

    # ---- folders -----------------------------------------------------------

    def create_folder(self, group_id, email, name, parent_id=None):
        self.groups.require_active_member(group_id, email)
        name = _clean_name(name, "Folder")
        parent = self._parent(group_id, parent_id)
        folders = self.repo.find("GroupFolder", group_id=group_id)
        if len(folders) >= MAX_FOLDERS:
            raise GroupError(409, f"A group can have up to {MAX_FOLDERS} folders.")
        parents = {f["id"]: f.get("parent_id") or "" for f in folders}
        depth, above = 1, parent
        while above:
            depth, above = depth + 1, parents.get(above, "")
        if depth > MAX_DEPTH:
            raise GroupError(400, f"Folders can be nested up to {MAX_DEPTH} levels deep.")
        self._require_unique(folders, "parent_id", parent, name, "folder")
        row = {"group_id": group_id, "parent_id": parent, "name": name,
               "created_by": email, "created_at": _now()}
        row["id"] = self.repo.insert("GroupFolder", row)
        self.groups._log(group_id, email, "created_folder", "folder", row["id"], name)
        return self._folder_out(row)

    def rename_folder(self, group_id, folder_id, email, name):
        _, member = self.groups.require_active_member(group_id, email)
        row = self._folder(group_id, folder_id)
        self._require_manager(member, email, "created_by", row)
        name = _clean_name(name, "Folder")
        self._require_unique(self.repo.find("GroupFolder", group_id=group_id), "parent_id",
                             row.get("parent_id") or "", name, "folder", ignore_id=row["id"])
        self.repo.update("GroupFolder", row["id"], {"name": name})
        return self._folder_out({**row, "name": name})

    def delete_folder(self, group_id, folder_id, email):
        """Only an empty folder, so one click can't remove other people's slides."""
        _, member = self.groups.require_active_member(group_id, email)
        row = self._folder(group_id, folder_id)
        self._require_manager(member, email, "created_by", row)
        if (any(f.get("parent_id") == row["id"] for f in self.repo.find("GroupFolder", group_id=group_id))
                or any(f.get("folder_id") == row["id"] for f in self._ready_files(group_id))):
            raise GroupError(409, "This folder isn't empty. Move or delete what's in it first.")
        self.repo.delete("GroupFolder", row["id"])

    # ---- files -------------------------------------------------------------

    def start_upload(self, group_id, email, name, size, folder_id=None):
        """Reserve a file and return a link to upload it to. It isn't visible to
        the group until ``finish_upload``."""
        self.groups.require_active_member(group_id, email)
        name = _clean_name(name, "File")
        ext = _extension(name)
        if ext not in FILE_TYPES:
            raise GroupError(400, "Please upload slides as PDF, PowerPoint, Keynote or OpenDocument.")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise GroupError(400, "This file is empty.")
        if size > MAX_FILE_BYTES:
            raise GroupError(413, f"Files can be up to {MAX_FILE_BYTES // MB} MB. "
                                  "Saving the deck as a PDF usually makes it much smaller.")
        folder = self._parent(group_id, folder_id)
        rows = []
        for f in self.repo.find("GroupFile", group_id=group_id):
            started = _parse_iso(f.get("uploaded_at"))
            if f.get("status") != "ready" and started and started < _now() - ABANDONED_AFTER:
                self._remove(f)
            else:
                rows.append(f)
        if len(rows) >= MAX_FILES:
            raise GroupError(409, f"A group can have up to {MAX_FILES} files.")
        # Unfinished uploads count, so parallel uploads can't exceed the limit.
        if sum(int(f.get("size") or 0) for f in rows) + size > MAX_GROUP_BYTES:
            raise GroupError(409, f"This group has used its {MAX_GROUP_BYTES // MB} MB of space. "
                                  "Delete some files to make room.")
        self._require_unique([f for f in rows if f.get("status") == "ready"], "folder_id", folder, name, "file")
        row = {
            "group_id": group_id,
            "folder_id": folder,
            "name": name,
            "size": size,
            "storage_key": f"groups/{group_id}/{uuid.uuid4()}.{ext}",
            "status": "uploading",
            "uploaded_by": email,
            "uploaded_by_name": self.groups._actor(email),
            "uploaded_at": _now(),
        }
        url = self.store.upload_url(row["storage_key"], FILE_TYPES[ext], size)
        row["id"] = self.repo.insert("GroupFile", row)
        return {"file": self._file_out(row), "upload_url": url, "content_type": FILE_TYPES[ext]}

    def finish_upload(self, group_id, file_id, email):
        self.groups.require_active_member(group_id, email)
        row = self._file(group_id, file_id, status=None)
        if row.get("uploaded_by") != email:
            raise GroupError(404, "File not found in this group")
        if row.get("status") != "ready":
            if self.store.size(row["storage_key"]) != int(row["size"]):
                raise GroupError(409, "The upload didn't finish. Please try again.")
            self.repo.update("GroupFile", row["id"], {"status": "ready"})
            self.groups._log(group_id, email, "added_file", "file", row["id"], row["name"])
        return self._file_out(row)

    def update_file(self, group_id, file_id, email, data):
        """Rename (``name``) and/or move (``folder_id``, null for the top level)."""
        _, member = self.groups.require_active_member(group_id, email)
        row = self._file(group_id, file_id)
        self._require_manager(member, email, "uploaded_by", row)
        name, folder = row["name"], row.get("folder_id") or ""
        if "name" in data:
            name = _clean_name(data["name"], "File")
            ext = _extension(row["name"])
            if _extension(name) != ext:  # keep the type: it decides how it opens
                name = f"{name}.{ext}"
        if "folder_id" in data:
            folder = self._parent(group_id, data["folder_id"])
        self._require_unique(self._ready_files(group_id), "folder_id", folder, name, "file", ignore_id=row["id"])
        patch = {"name": name, "folder_id": folder}
        self.repo.update("GroupFile", row["id"], patch)
        return self._file_out({**row, **patch})

    def _remove(self, row):
        # Object first: if that fails the row remains, so it can be retried.
        self.store.delete(row["storage_key"])
        self.repo.delete("GroupFile", row["id"])

    def delete_file(self, group_id, file_id, email):
        _, member = self.groups.require_active_member(group_id, email)
        row = self._file(group_id, file_id)
        self._require_manager(member, email, "uploaded_by", row)
        self._remove(row)
        self.groups._log(group_id, email, "removed_file", "file", row["id"], row["name"])

    def purge(self, group_id):
        """Clear a group that has just been deleted. The caller has already
        checked ownership (``Groups.delete``). Never raises: the group is gone,
        so a leftover file is only worth a log line."""
        for f in self.repo.find("GroupFile", group_id=group_id):
            try:
                self._remove(f)
            except Exception:  # noqa: BLE001
                log.exception("could not delete stored file %s", f.get("storage_key"))
        for f in self.repo.find("GroupFolder", group_id=group_id):
            self.repo.delete("GroupFolder", f["id"])

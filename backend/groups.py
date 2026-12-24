"""Study groups: shared discourses, annotations and threads, plus usernames.

A study group is a small set of members who share copies of saved discourses
(with their highlights and comments), copies of chat threads, and an activity
feed. Content is *copied* into a group — the member's personal saved discourse
or thread is never moved or changed, so leaving a group never loses anyone's
own notes.

Annotations are one row per highlight/comment (``GroupAnnotation``), not a JSON
array on the discourse like ``SavedDiscourse.highlights_json``. That array is
saved by replacing it whole, which is last-write-wins: fine for one person,
but two members editing at once would silently overwrite each other.

Logic lives here behind a tiny storage interface (``WeaviateRepo``) so it can
be tested against an in-memory fake (``evals/test_groups.py``) without touching
the shared Weaviate instance. ``app.py`` only adapts HTTP to these methods.
"""

import logging
import json
import re
from datetime import datetime, timedelta, timezone

USERNAME_RE = re.compile(r"^[a-z0-9_.]{3,20}$")

ACTIVITY_LIMIT = 50
FIND_LIMIT = 1000


class GroupError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _now():
    return datetime.now(timezone.utc)


def _iso(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return value


def _parse_iso(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


EMAIL_RE = re.compile(r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\".]{2,}$")

# Invitations one person can send per day to addresses without an account. Each
# one emails a stranger, so this keeps the site from being used to send spam.
MAX_NEW_EMAIL_INVITES_PER_DAY = 30


def normalise_username(value):
    return (value or "").strip().lstrip("@").lower()


class WeaviateRepo:
    """The five storage operations groups need, over Weaviate collections.

    ``find`` re-checks equality in Python: several existing collections
    (``UserAccount.email`` among them) use word tokenization, where
    ``equal("a@b.com")`` is a token-bag match that can also hit "b@a.com".
    """

    def __init__(self, get_client):
        self._get_client = get_client

    def _col(self, name):
        return self._get_client().collections.get(name)

    def insert(self, coll, props):
        return str(self._col(coll).data.insert(properties=props))

    def update(self, coll, obj_id, props):
        self._col(coll).data.update(uuid=obj_id, properties=props)

    def delete(self, coll, obj_id):
        self._col(coll).data.delete_by_id(uuid=obj_id)

    def get(self, coll, obj_id):
        import uuid as uuid_mod
        try:
            uuid_mod.UUID(str(obj_id))
        except ValueError:
            return None
        obj = self._col(coll).query.fetch_object_by_id(obj_id)
        if not obj:
            return None
        return {"id": str(obj.uuid), **obj.properties}

    def find(self, coll, sort_desc=None, limit=FIND_LIMIT, **equals):
        from weaviate.classes.query import Filter, Sort
        filters = None
        for key, value in equals.items():
            f = Filter.by_property(key).equal(value)
            filters = f if filters is None else filters & f
        kwargs = {"filters": filters, "limit": limit}
        if sort_desc:
            kwargs["sort"] = Sort.by_property(sort_desc, ascending=False)
        res = self._col(coll).query.fetch_objects(**kwargs)
        rows = [{"id": str(o.uuid), **o.properties} for o in res.objects]
        return [r for r in rows if all(r.get(k) == v for k, v in equals.items())]


class Groups:
    def __init__(self, repo, on_invite=None):
        """`on_invite(to_email, group, inviter, invitee)` is called after an
        invitation is stored (app.py sends the invite email). It must not raise
        into the request: a failed notification never undoes the invite."""
        self.repo = repo
        self.on_invite = on_invite

    # ---- users -----------------------------------------------------------

    def get_user(self, email):
        rows = self.repo.find("UserAccount", email=email, limit=5)
        return rows[0] if rows else None

    def ensure_user(self, email, first_name="", last_name="", provider="google"):
        """Create a UserAccount row for a signed-in user if there isn't one.

        Google sign-in never wrote one, so Google users could not be found by
        email or username. Names fill in blanks but never overwrite."""
        user = self.get_user(email)
        if user:
            patch = {}
            if first_name and not user.get("first_name"):
                patch["first_name"] = first_name
            if last_name and not user.get("last_name"):
                patch["last_name"] = last_name
            if patch:
                self.repo.update("UserAccount", user["id"], patch)
                user.update(patch)
            return user
        props = {
            "email": email,
            "first_name": first_name or "",
            "last_name": last_name or "",
            "auth_provider": provider,
            "created_at": _now(),
        }
        props["id"] = self.repo.insert("UserAccount", props)
        return props

    def public_profile(self, user, include_email=False):
        out = {
            "username": user.get("username") or None,
            "display_name": self.display_name(user),
        }
        if include_email:
            out.update({
                "email": user.get("email"),
                "first_name": user.get("first_name") or "",
                "last_name": user.get("last_name") or "",
            })
        return out

    @staticmethod
    def display_name(user):
        name = f"{user.get('first_name') or ''} {user.get('last_name') or ''}".strip()
        if name:
            return name
        if user.get("username"):
            return user["username"]
        return (user.get("email") or "").split("@")[0]

    def username_taken(self, username, by_email=None):
        rows = self.repo.find("UserAccount", username=username, limit=5)
        return any(r.get("email") != by_email for r in rows)

    def set_username(self, email, username, first_name="", last_name=""):
        username = normalise_username(username)
        if not USERNAME_RE.match(username):
            raise GroupError(400, "Usernames are 3-20 characters: lowercase letters, numbers, '_' and '.'.")
        user = self.ensure_user(email, first_name, last_name)
        if user.get("username") == username:
            return user
        if self.username_taken(username, by_email=email):
            raise GroupError(409, "That username is taken.")
        self.repo.update("UserAccount", user["id"], {"username": username})
        user["username"] = username
        # Keep member rows' cached username in step.
        for m in self.repo.find("GroupMember", user_email=email):
            self.repo.update("GroupMember", m["id"], {"username": username})
        return user

    def lookup_user(self, query):
        """Resolve an exact username or email to one user. Never lists."""
        q = (query or "").strip()
        if not q:
            return None
        if "@" in q and not q.startswith("@"):
            return self.get_user(q) or self.get_user(q.lower())
        rows = self.repo.find("UserAccount", username=normalise_username(q), limit=5)
        return rows[0] if rows else None

    # ---- membership --------------------------------------------------------

    def _claim_invites(self, email):
        """Attach invitations sent before this account existed.

        Those are stored under the lowercased address, but an account keeps the
        capitalisation it was registered with."""
        lower = email.lower()
        if lower == email or self.get_user(lower):
            return
        for m in self.repo.find("GroupMember", user_email=lower):
            if m.get("status") == "invited" and not self._member(m["group_id"], email):
                self.repo.update("GroupMember", m["id"], {"user_email": email})

    def _email_target(self, inviter, query):
        """Someone to invite by email who has no account yet."""
        address = (query or "").strip().lower()
        if "@" not in address or address.startswith("@"):
            raise GroupError(404, "There's no Ask Sai Vidya user with that username. "
                                  "To invite someone new, enter their email address.")
        if len(address) > 254 or not EMAIL_RE.match(address):
            raise GroupError(400, "That doesn't look like a valid email address.")
        since = _now() - timedelta(days=1)
        recent = 0
        for m in self.repo.find("GroupMember", invited_by=inviter):
            sent_at = _parse_iso(m.get("created_at"))
            if sent_at and sent_at > since and not self.get_user(m["user_email"]):
                recent += 1
        if recent >= MAX_NEW_EMAIL_INVITES_PER_DAY:
            raise GroupError(429, "You've invited a lot of new people today. Please try again tomorrow.")
        return {"email": address}

    def _member(self, group_id, email):
        rows = self.repo.find("GroupMember", group_id=group_id, user_email=email, limit=5)
        return rows[0] if rows else None

    def _require_group(self, group_id):
        group = self.repo.get("StudyGroup", group_id)
        if not group:
            raise GroupError(404, "Study group not found")
        return group

    def require_active_member(self, group_id, email):
        """Return (group, member). Non-members get the same 404 as a missing
        group, so group ids can't be probed."""
        group = self._require_group(group_id)
        member = self._member(group_id, email)
        if not member or member.get("status") != "active":
            raise GroupError(404, "Study group not found")
        return group, member

    def _actor(self, email):
        user = self.get_user(email) or {"email": email}
        return self.display_name(user)

    def _log(self, group_id, email, action, target_type="", target_id="", summary=""):
        now = _now()
        self.repo.insert("GroupActivity", {
            "group_id": group_id,
            "actor_email": email,
            "actor_name": self._actor(email),
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "summary": summary,
            "created_at": now,
        })
        self.repo.update("StudyGroup", group_id, {"last_activity_at": now})

    @staticmethod
    def _group_out(group, member=None):
        out = {
            "id": group["id"],
            "name": group.get("name", ""),
            "description": group.get("description", ""),
            "owner_email": group.get("owner_email"),
            "created_at": _iso(group.get("created_at")),
            "last_activity_at": _iso(group.get("last_activity_at")),
        }
        if member:
            out["role"] = member.get("role")
            out["status"] = member.get("status")
            out["member_id"] = member["id"]
        return out

    @staticmethod
    def _member_out(m):
        return {
            "id": m["id"],
            "username": m.get("username") or None,
            "display_name": m.get("display_name") or "",
            "email": m.get("user_email"),
            "role": m.get("role"),
            "status": m.get("status"),
            "invited_by": m.get("invited_by"),
            "created_at": _iso(m.get("created_at")),
        }

    # ---- groups ------------------------------------------------------------

    def list_for(self, email):
        self._claim_invites(email)
        groups, invites = [], []
        for m in self.repo.find("GroupMember", user_email=email):
            group = self.repo.get("StudyGroup", m["group_id"])
            if not group:
                continue
            out = self._group_out(group, m)
            if m.get("status") == "active":
                groups.append(out)
            elif m.get("status") == "invited":
                out["invited_by_name"] = self._actor(m.get("invited_by") or "")
                invites.append(out)
        groups.sort(key=lambda g: g.get("last_activity_at") or "", reverse=True)
        return {"groups": groups, "invites": invites}

    def create(self, email, name, description=""):
        name = (name or "").strip()
        if not name:
            raise GroupError(400, "Group name is required")
        if len(name) > 80:
            raise GroupError(400, "Group name must be 80 characters or fewer")
        user = self.ensure_user(email)
        now = _now()
        group = {
            "name": name,
            "description": (description or "").strip()[:500],
            "owner_email": email,
            "created_at": now,
            "last_activity_at": now,
        }
        group["id"] = self.repo.insert("StudyGroup", group)
        member = {
            "group_id": group["id"],
            "user_email": email,
            "username": user.get("username") or "",
            "display_name": self.display_name(user),
            "role": "owner",
            "status": "active",
            "invited_by": "",
            "created_at": now,
        }
        member["id"] = self.repo.insert("GroupMember", member)
        self._log(group["id"], email, "created_group", "group", group["id"], name)
        return self._group_out(group, member)

    def detail(self, group_id, email):
        group, member = self.require_active_member(group_id, email)
        members = [self._member_out(m) for m in self.repo.find("GroupMember", group_id=group_id)
                   if m.get("status") in ("active", "invited")]
        members.sort(key=lambda m: (m["role"] != "owner", m["status"] != "active", m["display_name"].lower()))
        out = self._group_out(group, member)
        out["members"] = members
        return out

    def update(self, group_id, email, name=None, description=None):
        group, member = self.require_active_member(group_id, email)
        if member.get("role") != "owner":
            raise GroupError(403, "Only the group's owner can rename it")
        patch = {}
        if name is not None:
            name = name.strip()
            if not name or len(name) > 80:
                raise GroupError(400, "Group name must be 1-80 characters")
            patch["name"] = name
        if description is not None:
            patch["description"] = description.strip()[:500]
        if patch:
            self.repo.update("StudyGroup", group_id, patch)
            group.update(patch)
            if "name" in patch:
                self._log(group_id, email, "renamed_group", "group", group_id, patch["name"])
        return self._group_out(group, member)

    def delete(self, group_id, email):
        _, member = self.require_active_member(group_id, email)
        if member.get("role") != "owner":
            raise GroupError(403, "Only the group's owner can delete it")
        for coll in ("GroupAnnotation", "GroupDiscourse", "GroupThread", "GroupActivity", "GroupMember"):
            for row in self.repo.find(coll, group_id=group_id):
                self.repo.delete(coll, row["id"])
        self.repo.delete("StudyGroup", group_id)

    def invite(self, group_id, email, query):
        group, _ = self.require_active_member(group_id, email)
        # No account needed: they're asked to sign in when they open the link,
        # and the invitation is waiting under their email address.
        target = self.lookup_user(query) or self._email_target(email, query)
        target_email = target["email"]
        existing = self._member(group_id, target_email)
        if existing and existing.get("status") == "active":
            raise GroupError(409, f"{self.display_name(target)} is already in this group.")
        if existing and existing.get("status") == "invited":
            raise GroupError(409, f"{self.display_name(target)} has already been invited.")
        props = {
            "group_id": group_id,
            "user_email": target_email,
            "username": target.get("username") or "",
            "display_name": self.display_name(target) if target.get("id") else target_email,
            "role": "member",
            "status": "invited",
            "invited_by": email,
            "created_at": _now(),
        }
        if existing:  # previously declined or left: re-invite the same row
            self.repo.update("GroupMember", existing["id"], props)
            props["id"] = existing["id"]
        else:
            props["id"] = self.repo.insert("GroupMember", props)
        self._log(group_id, email, "invited", "member", props["id"], props["display_name"])
        if self.on_invite:
            try:
                self.on_invite(target_email, group, self.get_user(email) or {"email": email}, target)
            except Exception:  # noqa: BLE001 — notification is best-effort
                logging.getLogger(__name__).exception("invite notification failed")
        return self._member_out(props)

    def respond(self, group_id, email, accept):
        self._claim_invites(email)
        group = self._require_group(group_id)
        member = self._member(group_id, email)
        if not member or member.get("status") != "invited":
            raise GroupError(404, "No pending invitation to this group")
        if accept:
            user = self.get_user(email) or {"email": email}
            self.repo.update("GroupMember", member["id"], {
                "status": "active",
                "username": user.get("username") or "",
                "display_name": self.display_name(user),
            })
            member["status"] = "active"
            self._log(group_id, email, "joined", "member", member["id"])
            return self._group_out(group, member)
        self.repo.update("GroupMember", member["id"], {"status": "declined"})
        self._log(group_id, email, "declined", "member", member["id"])
        return None

    def remove_member(self, group_id, email, member_id):
        _, me = self.require_active_member(group_id, email)
        target = self.repo.get("GroupMember", member_id)
        if not target or target.get("group_id") != group_id:
            raise GroupError(404, "Member not found")
        leaving = target["id"] == me["id"]
        if leaving and me.get("role") == "owner":
            raise GroupError(409, "The owner can't leave their own group. Delete the group instead.")
        if not leaving and me.get("role") != "owner":
            raise GroupError(403, "Only the group's owner can remove members")
        self.repo.update("GroupMember", target["id"], {"status": "left" if leaving else "removed"})
        self._log(group_id, email, "left" if leaving else "removed_member", "member",
                  target["id"], "" if leaving else (target.get("display_name") or ""))

    # ---- discourses & annotations -----------------------------------------

    @staticmethod
    def _discourse_out(d, annotation_count=0):
        return {
            "id": d["id"],
            "group_id": d.get("group_id"),
            "article_uuid": d.get("article_uuid"),
            "title": d.get("title", ""),
            "content_preview": d.get("content_preview", ""),
            "link": d.get("link", ""),
            "collection_name": d.get("collection_name", ""),
            "added_by": d.get("added_by"),
            "added_by_name": d.get("added_by_name", ""),
            "added_at": _iso(d.get("added_at")),
            "annotation_count": annotation_count,
        }

    @staticmethod
    def _annotation_out(a):
        return {
            "id": a["id"],
            "group_discourse_id": a.get("group_discourse_id"),
            "text": a.get("text", ""),
            "comment": a.get("comment") or None,
            "author_email": a.get("author_email"),
            "author_name": a.get("author_name", ""),
            "created_at": _iso(a.get("created_at")),
            "updated_at": _iso(a.get("updated_at")),
            "edited_by_name": a.get("edited_by_name") or None,
        }

    def list_discourses(self, group_id, email):
        """Each discourse with its annotations, newest first (the Annotations tab
        lists them across the whole group)."""
        self.require_active_member(group_id, email)
        by_discourse = {}
        for a in self.repo.find("GroupAnnotation", group_id=group_id):
            by_discourse.setdefault(a.get("group_discourse_id"), []).append(self._annotation_out(a))
        for anns in by_discourse.values():
            anns.sort(key=lambda a: a["created_at"] or "", reverse=True)
        rows = self.repo.find("GroupDiscourse", group_id=group_id)
        rows.sort(key=lambda d: _iso(d.get("added_at")) or "", reverse=True)
        out = []
        for d in rows:
            anns = by_discourse.get(d["id"], [])
            out.append({**self._discourse_out(d, len(anns)), "annotations": anns})
        return out

    def _require_discourse(self, group_id, gd_id):
        d = self.repo.get("GroupDiscourse", gd_id)
        if not d or d.get("group_id") != group_id:
            raise GroupError(404, "Discourse not found in this group")
        return d

    def get_discourse(self, group_id, gd_id, email):
        self.require_active_member(group_id, email)
        d = self._require_discourse(group_id, gd_id)
        anns = self.list_annotations(group_id, gd_id, email)
        out = self._discourse_out(d, len(anns))
        out["annotations"] = anns
        return out

    def add_discourse(self, group_id, email, payload):
        """Copy a discourse into the group.

        ``payload`` is either ``{saved_discourse_id}`` — the member's own saved
        discourse; their highlights and comments on it are private and are
        copied only with ``include_annotations: true`` — or the discourse fields
        directly (``article_uuid``, ``title``, ``link``, …) with optional
        ``annotations`` ([{text, comment}]), used for a single highlight. If the
        group already has this discourse, annotations are added to that copy
        instead of creating a duplicate."""
        self.require_active_member(group_id, email)
        payload = payload or {}
        annotations = payload.get("annotations") or []
        if payload.get("saved_discourse_id"):
            saved = self.repo.get("SavedDiscourse", payload["saved_discourse_id"])
            if not saved or saved.get("user_email") != email:
                raise GroupError(404, "Saved discourse not found")
            fields = {k: saved.get(k, "") for k in
                      ("article_uuid", "title", "content_preview", "link", "collection_name")}
            annotations = []
            if payload.get("include_annotations") is True:
                try:
                    annotations = json.loads(saved.get("highlights_json") or "[]")
                except (TypeError, ValueError):
                    pass
        else:
            fields = {k: (payload.get(k) or "") for k in
                      ("article_uuid", "title", "content_preview", "link", "collection_name")}
        if not fields["title"] or not (fields["link"] or fields["article_uuid"]):
            raise GroupError(400, "A discourse needs a title and a link")
        fields["content_preview"] = (fields["content_preview"] or "")[:2000]

        existing = None
        for d in self.repo.find("GroupDiscourse", group_id=group_id):
            if (fields["link"] and d.get("link") == fields["link"]) or \
               (fields["article_uuid"] and d.get("article_uuid") == fields["article_uuid"]):
                existing = d
                break
        actor = self._actor(email)
        if existing:
            discourse = existing
        else:
            discourse = {**fields, "group_id": group_id, "added_by": email,
                         "added_by_name": actor, "added_at": _now()}
            discourse["id"] = self.repo.insert("GroupDiscourse", discourse)

        current = {(a.get("text"), a.get("comment") or None)
                   for a in self.repo.find("GroupAnnotation", group_id=group_id,
                                           group_discourse_id=discourse["id"])}
        added = 0
        for h in annotations:
            text = (h.get("text") or "").strip()
            comment = (h.get("comment") or "").strip() or None
            if not text or (text, comment) in current:
                continue
            self._insert_annotation(group_id, discourse["id"], email, actor, text, comment)
            current.add((text, comment))
            added += 1

        if existing:
            if added:
                self._log(group_id, email, "added_annotations", "discourse", discourse["id"],
                          f"{discourse.get('title', '')} ({added})")
        else:
            self._log(group_id, email, "added_discourse", "discourse", discourse["id"],
                      discourse.get("title", ""))
        out = self._discourse_out(discourse, len(current))
        out["already_in_group"] = bool(existing)
        out["annotations_added"] = added
        return out

    def delete_discourse(self, group_id, gd_id, email):
        _, member = self.require_active_member(group_id, email)
        d = self._require_discourse(group_id, gd_id)
        # Owner only: this also deletes every member's annotations on it.
        if member.get("role") != "owner":
            raise GroupError(403, "Only the group's owner can remove a discourse")
        for a in self.repo.find("GroupAnnotation", group_id=group_id, group_discourse_id=gd_id):
            self.repo.delete("GroupAnnotation", a["id"])
        self.repo.delete("GroupDiscourse", gd_id)
        self._log(group_id, email, "removed_discourse", "discourse", gd_id, d.get("title", ""))

    def list_annotations(self, group_id, gd_id, email):
        self.require_active_member(group_id, email)
        self._require_discourse(group_id, gd_id)
        rows = self.repo.find("GroupAnnotation", group_id=group_id, group_discourse_id=gd_id)
        rows.sort(key=lambda a: _iso(a.get("created_at")) or "")
        return [self._annotation_out(a) for a in rows]

    def _insert_annotation(self, group_id, gd_id, email, actor, text, comment):
        now = _now()
        props = {
            "group_id": group_id,
            "group_discourse_id": gd_id,
            "text": text,
            "comment": comment or "",
            "author_email": email,
            "author_name": actor,
            "created_at": now,
            "updated_at": now,
            "edited_by": "",
            "edited_by_name": "",
        }
        props["id"] = self.repo.insert("GroupAnnotation", props)
        return props

    def add_annotation(self, group_id, gd_id, email, text, comment=None):
        self.require_active_member(group_id, email)
        d = self._require_discourse(group_id, gd_id)
        text = (text or "").strip()
        if not text:
            raise GroupError(400, "Highlighted text is required")
        comment = (comment or "").strip() or None
        a = self._insert_annotation(group_id, gd_id, email, self._actor(email), text, comment)
        self._log(group_id, email, "added_comment" if comment else "added_highlight",
                  "annotation", a["id"], d.get("title", ""))
        return self._annotation_out(a)

    def _require_annotation(self, group_id, ann_id):
        a = self.repo.get("GroupAnnotation", ann_id)
        if not a or a.get("group_id") != group_id:
            raise GroupError(404, "Annotation not found")
        return a

    def update_annotation(self, group_id, ann_id, email, comment):
        """Only its author: a comment is shown under their name."""
        self.require_active_member(group_id, email)
        a = self._require_annotation(group_id, ann_id)
        if a.get("author_email") != email:
            raise GroupError(403, "Only the person who wrote this can edit it")
        patch = {"comment": (comment or "").strip(), "updated_at": _now()}
        self.repo.update("GroupAnnotation", ann_id, patch)
        a.update(patch)
        d = self.repo.get("GroupDiscourse", a.get("group_discourse_id")) or {}
        self._log(group_id, email, "edited_comment", "annotation", ann_id, d.get("title", ""))
        return self._annotation_out(a)

    def delete_annotation(self, group_id, ann_id, email):
        _, member = self.require_active_member(group_id, email)
        a = self._require_annotation(group_id, ann_id)
        if a.get("author_email") != email and member.get("role") != "owner":
            raise GroupError(403, "Only the person who wrote this, or the group's owner, can delete it")
        self.repo.delete("GroupAnnotation", ann_id)
        d = self.repo.get("GroupDiscourse", a.get("group_discourse_id")) or {}
        self._log(group_id, email, "deleted_annotation", "annotation", ann_id, d.get("title", ""))

    # ---- threads -------------------------------------------------------------

    @staticmethod
    def _thread_out(t, with_messages=False):
        out = {
            "id": t["id"],
            "group_id": t.get("group_id"),
            "title": t.get("title", ""),
            "added_by": t.get("added_by"),
            "added_by_name": t.get("added_by_name", ""),
            "added_at": _iso(t.get("added_at")),
        }
        try:
            messages = json.loads(t.get("messages_json") or "[]")
        except (TypeError, ValueError):
            messages = []
        out["message_count"] = len(messages)
        if with_messages:
            out["messages"] = messages
        return out

    def list_threads(self, group_id, email):
        self.require_active_member(group_id, email)
        rows = self.repo.find("GroupThread", group_id=group_id)
        rows.sort(key=lambda t: _iso(t.get("added_at")) or "", reverse=True)
        return [self._thread_out(t) for t in rows]

    def add_thread(self, group_id, email, thread_id):
        self.require_active_member(group_id, email)
        thread = self.repo.get("ChatThread", thread_id) if thread_id else None
        if not thread or thread.get("user_email") != email:
            raise GroupError(404, "Chat thread not found")
        props = {
            "group_id": group_id,
            "title": thread.get("title", "") or "Untitled thread",
            "messages_json": thread.get("messages_json") or "[]",
            "added_by": email,
            "added_by_name": self._actor(email),
            "added_at": _now(),
        }
        props["id"] = self.repo.insert("GroupThread", props)
        self._log(group_id, email, "added_thread", "thread", props["id"], props["title"])
        return self._thread_out(props)

    def _require_thread(self, group_id, gt_id):
        t = self.repo.get("GroupThread", gt_id)
        if not t or t.get("group_id") != group_id:
            raise GroupError(404, "Thread not found in this group")
        return t

    def get_thread(self, group_id, gt_id, email):
        self.require_active_member(group_id, email)
        return self._thread_out(self._require_thread(group_id, gt_id), with_messages=True)

    def delete_thread(self, group_id, gt_id, email):
        _, member = self.require_active_member(group_id, email)
        t = self._require_thread(group_id, gt_id)
        if t.get("added_by") != email and member.get("role") != "owner":
            raise GroupError(403, "Only whoever added it, or the group's owner, can remove it")
        self.repo.delete("GroupThread", gt_id)
        self._log(group_id, email, "removed_thread", "thread", gt_id, t.get("title", ""))

    # ---- activity ------------------------------------------------------------

    def activity(self, group_id, email, since=None):
        group, _ = self.require_active_member(group_id, email)
        rows = self.repo.find("GroupActivity", group_id=group_id, sort_desc="created_at",
                              limit=ACTIVITY_LIMIT)
        since_dt = _parse_iso(since)
        out = []
        for r in rows:
            created = _parse_iso(r.get("created_at"))
            if since_dt and created and created <= since_dt:
                continue
            out.append({
                "id": r["id"],
                "actor_email": r.get("actor_email"),
                "actor_name": r.get("actor_name", ""),
                "action": r.get("action"),
                "target_type": r.get("target_type") or None,
                "target_id": r.get("target_id") or None,
                "summary": r.get("summary") or "",
                "created_at": _iso(r.get("created_at")),
            })
        return {"last_activity_at": _iso(group.get("last_activity_at")), "activity": out}

"""Study groups logic (groups.py) against an in-memory repo. No network.

    venv/bin/python evals/test_groups.py
"""
import json
import os
import sys

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                os.path.dirname(os.path.abspath(__file__))]

import groups as groups_module  # noqa: E402
from groups import Groups, GroupError  # noqa: E402
from fake_repo import FakeRepo  # noqa: E402

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def raises(fn, status):
    try:
        fn()
    except GroupError as e:
        return e.status == status
    return False


repo = FakeRepo()
sent = []  # (to_email, group name, inviter email, invitee email) per invite notification
g = Groups(repo, on_invite=lambda to, grp, inviter, invitee: sent.append(
    (to, grp.get("name"), inviter.get("email"), invitee.get("email"))))
A, B, C = "alice@example.com", "bob@example.com", "carol@example.com"
for email, first in ((A, "Alice"), (B, "Bob"), (C, "Carol")):
    g.ensure_user(email, first, "Test", provider="manual")

# --- usernames ---------------------------------------------------------------
g.set_username(A, "Alice_1")
check("username is normalised to lowercase", g.get_user(A)["username"] == "alice_1")
check("invalid username rejected", raises(lambda: g.set_username(B, "x"), 400))
check("taken username rejected", raises(lambda: g.set_username(B, "alice_1"), 409))
g.set_username(B, "bob")
check("lookup by username", g.lookup_user("@bob")["email"] == B)
check("lookup by email", g.lookup_user(C)["email"] == C)
check("lookup miss", g.lookup_user("nobody") is None)
before = len(repo.data["UserAccount"])
g.ensure_user("dave@example.com", "Dave", "", provider="google")
g.ensure_user("dave@example.com", "Dave", "", provider="google")
check("ensure_user creates once (Google users become findable)",
      len(repo.data["UserAccount"]) == before + 1)

# --- groups & membership -----------------------------------------------------
grp = g.create(A, "Gita study")
gid = grp["id"]
check("creator is active owner", grp["role"] == "owner" and grp["status"] == "active")
check("empty name rejected", raises(lambda: g.create(A, "  "), 400))
check("non-member gets 404 on detail", raises(lambda: g.detail(gid, B), 404))
check("non-member can't invite", raises(lambda: g.invite(gid, B, C), 404))

inv = g.invite(gid, A, "bob")
check("invite by username", inv["status"] == "invited" and inv["email"] == B)
check("duplicate invite rejected", raises(lambda: g.invite(gid, A, "bob"), 409))
check("invite unknown username is 404", raises(lambda: g.invite(gid, A, "ghost"), 404))
check("invitee sees pending invite", [i["id"] for i in g.list_for(B)["invites"]] == [gid])
check("invitee can't read before accepting", raises(lambda: g.list_discourses(gid, B), 404))
g.respond(gid, B, accept=True)
check("accepted invite makes member", g.list_for(B)["groups"][0]["id"] == gid)

g.invite(gid, A, C)  # by email
g.respond(gid, C, accept=False)
check("declined invite isn't a member", raises(lambda: g.list_discourses(gid, C), 404))
check("declined user can be re-invited", g.invite(gid, A, C)["status"] == "invited")
check("each invite notifies the invitee by their account email",
      [x[0] for x in sent] == [B, C, C] and all(x[2] == A for x in sent) and sent[0][3] == B)
check("rejected invites send nothing", len(sent) == 3)

def _boom(*a):
    raise RuntimeError("smtp down")
g_fail = Groups(repo, on_invite=_boom)
check("a failing notification doesn't fail the invite",
      g_fail.invite(gid, A, "dave@example.com")["status"] == "invited")

check("member can't rename", raises(lambda: g.update(gid, B, name="x"), 403))
check("member can't delete group", raises(lambda: g.delete(gid, B), 403))

# --- discourses & annotations -----------------------------------------------
saved_id = repo.insert("SavedDiscourse", {
    "user_email": A, "article_uuid": "art-1", "title": 'Love "Prema Vahini"',
    "content_preview": "...", "link": "/blog/art-1", "collection_name": "Prema Vahini",
    "highlights_json": json.dumps([
        {"id": "1", "text": "Love is God", "comment": None, "timestamp": "t"},
        {"id": "2", "text": "Live in love", "comment": "key line", "timestamp": "t"},
    ]),
})
check("can't copy someone else's saved discourse",
      raises(lambda: g.add_discourse(gid, B, {"saved_discourse_id": saved_id}), 404))
gd = g.add_discourse(gid, A, {"saved_discourse_id": saved_id})
check("private notes are not shared unless asked", gd["annotation_count"] == 0 and g.list_annotations(gid, gd["id"], B) == [])
check("only an explicit true shares them",
      g.add_discourse(gid, A, {"saved_discourse_id": saved_id, "include_annotations": "false"})["annotations_added"] == 0)
gd = g.add_discourse(gid, A, {"saved_discourse_id": saved_id, "include_annotations": True})
check("they are copied when the member chooses to", gd["annotation_count"] == 2 and gd["already_in_group"])
check("personal saved discourse untouched",
      len(json.loads(repo.get("SavedDiscourse", saved_id)["highlights_json"])) == 2)
again = g.add_discourse(gid, B, {"article_uuid": "art-1", "title": "Love", "link": "/blog/art-1",
                                 "annotations": [{"text": "Love is God"},
                                                 {"text": "Serve all", "comment": "Bob's note"}]})
check("same discourse isn't duplicated", again["already_in_group"] and again["id"] == gd["id"])
check("only new annotations added", again["annotations_added"] == 1)
check("one discourse listed", len(g.list_discourses(gid, A)) == 1)

anns = g.list_annotations(gid, gd["id"], B)
alice_comment = next(a for a in anns if a["comment"] == "key line")
check("another member can't edit someone's comment",
      raises(lambda: g.update_annotation(gid, alice_comment["id"], B, "changed"), 403))
check("another member can't delete someone's comment",
      raises(lambda: g.delete_annotation(gid, alice_comment["id"], B), 403))
edited = g.update_annotation(gid, alice_comment["id"], A, "key line, revised")
check("the author can edit their comment", edited["comment"] == "key line, revised")
check("editing the group's copy leaves the personal note alone",
      "key line, revised" not in repo.get("SavedDiscourse", saved_id)["highlights_json"])
own = g.add_annotation(gid, gd["id"], B, "Bob's own", "")
g.delete_annotation(gid, own["id"], B)
check("a member can delete their own", own["id"] not in [a["id"] for a in g.list_annotations(gid, gd["id"], B)])
new = g.add_annotation(gid, gd["id"], B, "Duty is God", "")
check("plain highlight has no comment", new["comment"] is None)
cmt = g.add_annotation(gid, gd["id"], A, "Truth is God", "discuss Sunday")
check("comment annotation keeps its comment", cmt["comment"] == "discuss Sunday")
listed = [d for d in g.list_discourses(gid, B) if d["id"] == gd["id"]][0]
check("the discourse list carries its annotations, newest first",
      listed["annotations"][0]["comment"] == "discuss Sunday" and listed["annotation_count"] == len(listed["annotations"]) == 5)
g.delete_annotation(gid, cmt["id"], A)
g.delete_annotation(gid, new["id"], A)
check("the group's owner can delete any annotation", len(g.list_annotations(gid, gd["id"], A)) == 3)
check("annotation from another group is 404",
      raises(lambda: g.update_annotation(g.create(B, "Other")["id"], alice_comment["id"], B, "x"), 404))
bobs = g.add_discourse(gid, B, {"article_uuid": "art-9", "title": "Bob's", "link": "/blog/art-9"})
check("even whoever added a discourse can't remove it (it holds others' notes)",
      raises(lambda: g.delete_discourse(gid, bobs["id"], B), 403))
g.delete_discourse(gid, bobs["id"], A)
check("member can't remove a discourse someone else added",
      raises(lambda: g.delete_discourse(gid, gd["id"], B), 403))

# --- threads -------------------------------------------------------------------
tid = repo.insert("ChatThread", {"user_email": A, "title": "What is dharma?",
                                 "messages_json": json.dumps([{"question": "q", "reply": "r"}])})
check("can't copy someone else's thread", raises(lambda: g.add_thread(gid, B, tid), 404))
gt = g.add_thread(gid, A, tid)
check("thread copied", gt["message_count"] == 1)
check("member reads copied thread", g.get_thread(gid, gt["id"], B)["messages"][0]["question"] == "q")

# --- activity --------------------------------------------------------------------
acts = g.activity(gid, B)["activity"]
actions = {a["action"] for a in acts}
# --- inviting someone who has no account yet
new_repo, new_sent = FakeRepo(), []
n = Groups(new_repo, on_invite=lambda to, grp, inviter, invitee: new_sent.append((to, invitee.get("id"))))
n.ensure_user(A, "Asha")
ng = n.create(A, "Newcomers")["id"]
pending = n.invite(ng, A, " New.Person@Example.com ")
check("can invite an email with no account", pending["status"] == "invited"
      and pending["email"] == pending["display_name"] == "new.person@example.com")
check("they are emailed, marked as having no account", new_sent == [("new.person@example.com", None)])
check("inviting doesn't create an account", n.get_user("new.person@example.com") is None)
check("inviting them twice is rejected", raises(lambda: n.invite(ng, A, "new.person@example.com"), 409))
check("a malformed email is rejected", all(raises(lambda q=q: n.invite(ng, A, q), 400)
                                           for q in ("a@b", "a b@c.com", "a@b.com,c@d.com")))
check("someone else can't accept it", raises(lambda: n.respond(ng, "other@example.com", True), 404))
n.ensure_user("new.person@example.com", "Nila")
check("invitation is waiting after they sign in", [i["id"] for i in n.list_for("new.person@example.com")["invites"]] == [ng])
n.respond(ng, "new.person@example.com", True)
joined = [m for m in n.detail(ng, A)["members"] if m["email"] == "new.person@example.com"][0]
check("joining fills in their name", joined["status"] == "active" and joined["display_name"] == "Nila")
n.invite(ng, A, "caps@example.com")
n.ensure_user("Caps@Example.com", "Caps")
check("found when the account is capitalised differently", len(n.list_for("Caps@Example.com")["invites"]) == 1)
check("and can be accepted", n.respond(ng, "Caps@Example.com", True)["status"] == "active")
for i in range(groups_module.MAX_NEW_EMAIL_INVITES_PER_DAY):
    n.invite(ng, A, f"p{i}@example.com")
check("daily limit on emailing strangers", raises(lambda: n.invite(ng, A, "one.more@example.com"), 429))
n.ensure_user("member@example.com", "Member")
check("limit doesn't block inviting existing users", n.invite(ng, A, "member@example.com")["status"] == "invited")

for expected in ("created_group", "invited", "joined", "declined", "added_discourse",
                 "added_annotations", "edited_comment", "added_comment", "added_highlight", "deleted_annotation",
                 "added_thread"):
    check(f"activity logged: {expected}", expected in actions)
latest = acts[0]["created_at"]
check("activity since filter", g.activity(gid, B, since=latest)["activity"] == [])
check("activity bumps last_activity_at", g.list_for(A)["groups"][0]["last_activity_at"] >= latest)

# --- leaving & deleting ------------------------------------------------------------
owner_member = g.detail(gid, A)["member_id"]
check("owner can't leave", raises(lambda: g.remove_member(gid, A, owner_member), 409))
bob_member = g.detail(gid, B)["member_id"]
check("member can't remove others", raises(lambda: g.remove_member(gid, B, owner_member), 403))
g.remove_member(gid, B, bob_member)
check("member can leave", raises(lambda: g.detail(gid, B), 404))
g.delete(gid, A)
check("delete cascades", all(not any(r.get("group_id") == gid for r in repo.data.get(c, {}).values())
                             for c in ("GroupMember", "GroupDiscourse", "GroupAnnotation",
                                       "GroupThread", "GroupActivity")))
check("deleted group is 404", raises(lambda: g.detail(gid, A), 404))

print(f"\n{len(fails)} failure(s)")
sys.exit(1 if fails else 0)

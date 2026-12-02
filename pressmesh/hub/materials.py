"""独立批准的现场资料版本，以及简报引用资格的发放与取消。

资料版本与简报一样经过编辑送审、复核批准和定时激活；简报正文通过
``references`` 固定到具体资料版本与用途。引用授权是独立于简报批准的
一道复核动作，按接收组和有效期发放，可逐条取消且不影响其他简报。
"""

from .. import packet
from ..format import (
    boolean, canonical, fail, fields, hash_of, hidden, ident,
    number, page, parse, text,
)
from . import citations as cite_domain
from .registry import require

MAX_DELAY = 30 * 86400


def asset(db, code):
    row = db.execute("SELECT * FROM assets WHERE code=?", (ident(code, "资料编号"),)).fetchone()
    if not row:
        hidden()
    return row


def version(db, code, revision):
    return db.execute("SELECT * FROM asset_versions WHERE asset=? AND revision=?",
                      (code, number(revision, "资料版本", 1))).fetchone()


def draft(db, person, at, raw, audit):
    require(person, "editor")
    value = dict(raw)
    if "asset" not in value and "material" in value:
        value["asset"] = value["material"]
    fields(value, ("asset", "title", "content", "embargo"), ("base",))
    code = ident(value["asset"], "资料编号")
    title = text(value["title"], "资料标题", 120)
    content = text(value["content"], "资料内容", packet.ASSET_CONTENT_MAX)
    embargo = number(value["embargo"], "可发布时刻", at, at + MAX_DELAY)
    previous = db.execute("SELECT * FROM assets WHERE code=?", (code,)).fetchone()
    if previous:
        if previous["author"] != person.code:
            hidden()
        if previous["state"] == "retracted":
            fail("asset_retracted", "已撤回的资料须另起新编号")
        if number(value.get("base"), "底稿版本", 1) != previous["revision"]:
            fail("stale_draft", "资料底稿已经变更")
        old_revision = version(db, code, previous["revision"])
        if old_revision["state"] == "pending":
            fail("review_pending", "上次资料送审稿仍待审")
        latest = previous["revision"] + 1
        db.execute("UPDATE assets SET revision=? WHERE code=?", (latest, code))
    else:
        if "base" in value:
            fail("stale_draft", "新资料没有可引用底稿")
        latest = 1
        db.execute("INSERT INTO assets VALUES(?,?,?,?,NULL,'working')",
                   (code, title, person.code, latest))
    db.execute(
        """INSERT INTO asset_versions(asset,revision,title,content,embargo,created,state)
           VALUES(?,?,?,?,?,?,'pending')""",
        (code, latest, title, content, embargo, at),
    )
    audit.append(db, at, person.code, "asset_draft_submitted", code,
                 {"revision": latest, "embargo": embargo,
                  "digest": hash_of({"title": title, "content": content, "embargo": embargo})})
    return {"asset": code, "revision": latest, "state": "pending"}


def review(db, person, at, raw, audit):
    require(person, "reviewer")
    value = dict(raw)
    if "asset" not in value and "material" in value:
        value["asset"] = value["material"]
    fields(value, ("asset", "revision", "accept"), ("reason",))
    code = ident(value["asset"], "资料编号")
    row = asset(db, code)
    count = number(value["revision"], "资料版本", 1)
    accepted = boolean(value["accept"])
    if accepted and "reason" in value or not accepted and "reason" not in value:
        fail("fields", "驳回须含原因，批准不填写原因")
    item = version(db, code, count)
    if row["state"] == "retracted" or row["revision"] != count or item is None or item["state"] != "pending":
        fail("review_state", "只能复核当前待审的资料版本")
    cause = None if accepted else text(value["reason"], "驳回原因")
    state = "approved" if accepted else "declined"
    db.execute(
        "UPDATE asset_versions SET state=?,reviewer=?,approved=?,reason=? WHERE asset=? AND revision=?",
        (state, person.code, at, cause, code, count),
    )
    audit.append(db, at, person.code, "asset_reviewed", code, {"revision": count, "state": state})
    return {"asset": code, "revision": count, "state": state}


def activate(db, at, audit):
    due = db.execute(
        """SELECT a.code,v.revision FROM assets a JOIN asset_versions v ON v.asset=a.code
           WHERE a.state!='retracted' AND v.state='approved' AND v.embargo<=?
             AND v.revision>COALESCE(a.live,0)
             AND v.revision=(SELECT max(t.revision) FROM asset_versions t
                             WHERE t.asset=a.code AND t.state='approved' AND t.embargo<=?)
           ORDER BY a.code""", (at, at),
    ).fetchall()
    for item in due:
        db.execute("UPDATE assets SET state='live',live=? WHERE code=?", (item["revision"], item["code"]))
        audit.append(db, at, "scheduler", "asset_live", item["code"], {"revision": item["revision"]})
    return len(due)


def retract(db, person, at, raw, audit):
    require(person, "reviewer")
    value = dict(raw)
    if "asset" not in value and "material" in value:
        value["asset"] = value["material"]
    fields(value, ("asset", "reason"))
    row = asset(db, value["asset"])
    why = text(value["reason"], "撤回原因")
    if row["state"] != "retracted":
        db.execute("UPDATE assets SET state='retracted' WHERE code=?", (row["code"],))
        audit.append(db, at, person.code, "asset_retracted", row["code"],
                     {"reason": why, "revision": row["live"]})
    return {"asset": row["code"], "changed": row["state"] != "retracted"}


def listing(db, person, at, raw, audit):
    fields(raw, optional=("after", "limit", "state"))
    after, size = page(raw)
    query = "SELECT * FROM assets WHERE code>?"
    args = [after]
    if "state" in raw:
        state = choose_state(raw["state"])
        query += " AND state=?"
        args.append(state)
    if person.role == "editor":
        query += " AND author=?"
        args.append(person.code)
    rows = db.execute(query + " ORDER BY code LIMIT ?", (*args, size + 1)).fetchall()
    return {"items": [dict(row) for row in rows[:size]],
            "next": rows[size - 1]["code"] if len(rows) > size else None}


def choose_state(value):
    from ..format import choose
    return choose(value, {"working", "live", "retracted"}, "资料状态")


def view(db, person, at, raw, audit):
    value = dict(raw)
    if "asset" not in value and "material" in value:
        value["asset"] = value["material"]
    fields(value, ("asset",), ("during",))
    row = asset(db, value["asset"])
    if person.role == "editor" and row["author"] != person.code:
        hidden()
    selected = number(value.get("during", row["revision"]), "资料版本", 1)
    item = version(db, row["code"], selected)
    if not item:
        hidden()
    return {"asset": dict(row), "revision": dict(item)}


def grant_citation(db, person, at, raw, audit):
    require(person, "reviewer")
    body = cite_domain.grant_body(raw, at)
    citation = cite_domain.find_citation(db, body)
    db.execute(
        """INSERT INTO citation_grants(story,revision,asset,version,use,audiences,starts,ends,
                                      granted_by,granted_at,revoked,reason)
           VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL)
           ON CONFLICT(story,revision,asset,version,use) DO UPDATE SET
             audiences=excluded.audiences,starts=excluded.starts,ends=excluded.ends,
             granted_by=excluded.granted_by,granted_at=excluded.granted_at,
             revoked=NULL,reason=NULL""",
        (body["story"], body["revision"], body["asset"], body["version"], body["use"],
         canonical(body["audiences"]), body["starts"], body["ends"], person.code, at),
    )
    audit.append(db, at, person.code, "citation_granted", body["story"],
                 {"revision": body["revision"], "asset": body["asset"], "version": body["version"],
                  "use": body["use"], "audiences": body["audiences"],
                  "starts": body["starts"], "ends": body["ends"]})
    return {"story": body["story"], "citation": {k: body[k] for k in
            ("revision", "asset", "version", "use", "audiences", "starts", "ends")}, "granted": True}


def revoke_citation(db, person, at, raw, audit):
    require(person, "reviewer")
    body = cite_domain.revoke_body(raw)
    citation = cite_domain.find_citation(db, body)
    grant = cite_domain.grant_row(db, citation)
    if grant is None:
        hidden()
    if grant["revoked"] is not None:
        return {"story": body["story"], "citation": {k: body[k] for k in
                ("revision", "asset", "version", "use")}, "changed": False}
    db.execute(
        "UPDATE citation_grants SET revoked=?,reason=? WHERE story=? AND revision=? AND asset=? AND version=? AND use=?",
        (at, body["reason"], body["story"], body["revision"], body["asset"],
         body["version"], body["use"]),
    )
    audit.append(db, at, person.code, "citation_revoked", body["story"],
                 {"revision": body["revision"], "asset": body["asset"], "version": body["version"],
                  "use": body["use"], "reason": body["reason"]})
    return {"story": body["story"], "citation": {k: body[k] for k in
            ("revision", "asset", "version", "use")}, "changed": True}


def citation_state(db, person, at, raw, audit):
    require(person, "reviewer", "auditor")
    fields(raw, ("story",), ("desk",))
    code = ident(raw["story"], "简报编号")
    story = db.execute("SELECT * FROM stories WHERE code=?", (code,)).fetchone()
    if not story:
        hidden()
    desk_code = ident(raw["desk"], "记者站") if "desk" in raw else None
    node = None
    if desk_code is not None:
        from .registry import desk as desk_row
        node = desk_row(db, desk_code)
        if node is None:
            hidden()
    revisions = db.execute(
        "SELECT revision,state FROM revisions WHERE story=? ORDER BY revision", (code,),
    ).fetchall()
    references = []
    for rev in revisions:
        for ref in cite_domain.refs_for(db, code, rev["revision"]):
            citation = db.execute(
                """SELECT * FROM citations WHERE story=? AND revision=? AND asset=? AND version=? AND use=?""",
                (code, rev["revision"], ref["asset"], ref["version"], ref["use"]),
            ).fetchone()
            grant = cite_domain.grant_row(db, citation)
            asset_row = db.execute("SELECT state FROM assets WHERE code=?", (ref["asset"],)).fetchone()
            version_row = cite_domain.asset_version(db, ref["asset"], ref["version"])
            item = {"revision": rev["revision"], "briefing_state": rev["state"],
                    "asset": ref["asset"], "version": ref["version"], "use": ref["use"],
                    "asset_state": asset_row["state"] if asset_row else None,
                    "version_state": version_row["state"] if version_row else None,
                    "grant": ({"audiences": parse(grant["audiences"]), "starts": grant["starts"],
                               "ends": grant["ends"], "revoked": grant["revoked"], "reason": grant["reason"],
                               "granted_at": grant["granted_at"], "granted_by": grant["granted_by"]}
                              if grant else None)}
            if node is not None:
                projection = db.execute(
                    """SELECT mode,event,until,reason FROM cite_projection
                       WHERE desk=? AND story=? AND revision=? AND asset=? AND version=? AND use=?""",
                    (node["code"], code, rev["revision"], ref["asset"], ref["version"], ref["use"]),
                ).fetchone()
                item["desk_state"] = projection["mode"] if projection else "waiting"
                item["desk_projection"] = dict(projection) if projection else None
            references.append(item)
    return {"story": code, "state": story["state"], "live": story["live"],
            "desk": desk_code, "references": references}

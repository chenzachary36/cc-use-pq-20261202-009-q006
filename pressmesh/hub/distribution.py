"""把当前授权投影为记者站专属的有序变更。"""

from ..format import ZERO, canonical, hash_of, parse
from . import citations as cite_domain
from . import editorial, materials, registry


def live_map(db, node, at):
    rows = db.execute(
        """SELECT s.code,s.session,s.live,v.title,v.body,v.embargo,v.audiences,p.ends
           FROM subscriptions p JOIN sessions e ON e.code=p.session
           JOIN stories s ON s.session=e.code JOIN revisions v ON v.story=s.code AND v.revision=s.live
           WHERE p.desk=? AND p.starts<=? AND p.ends>? AND p.withdrawn IS NULL
             AND e.state='open' AND s.state='live' ORDER BY s.code""", (node["code"], at, at),
    )
    return {row["code"]: row for row in rows if node["audience"] in parse(row["audiences"])}


def append_event(db, at, node, payload):
    code, epoch = node["code"], node["epoch"]
    stream = registry.channel(db, code, epoch)
    sequence = stream["tip"] + 1
    packet = {"sequence": sequence, "previous": stream["head"], "content": hash_of(payload)}
    checksum = hash_of(packet)
    db.execute("INSERT INTO queue VALUES(?,?,?,?,?)", (code, epoch, sequence, checksum,
                                                        canonical({"link": packet, "item": payload})))
    db.execute("UPDATE channels SET tip=?,head=? WHERE desk=? AND epoch=?", (sequence, checksum, code, epoch))
    return sequence


def _cite_key(row):
    return (row["story"], row["revision"], row["asset"], row["version"], row["use"])


def _projection_map(db, code, story):
    rows = db.execute("SELECT * FROM cite_projection WHERE desk=? AND story=?", (code, story)).fetchall()
    return {_cite_key(row): row for row in rows}


def _upsert_cite_projection(db, node, key, mode, event, until, reason):
    story, revision, asset, version, use = key
    db.execute(
        """INSERT INTO cite_projection(desk,story,revision,asset,version,use,mode,event,until,reason)
           VALUES(?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(desk,story,revision,asset,version,use) DO UPDATE SET
             mode=excluded.mode,event=excluded.event,until=excluded.until,reason=excluded.reason""",
        (node["code"], story, revision, asset, version, use, mode, event, until, reason),
    )


def sync_citations(db, at, node, code, body_row):
    """把一条简报当前版本的全部引用授权投影成该站的有序引用事件。"""
    saved = _projection_map(db, node["code"], code)
    desired = {}
    if body_row is not None:
        for ref in cite_domain.refs_for(db, code, body_row["live"]):
            citation = db.execute(
                """SELECT * FROM citations WHERE story=? AND revision=? AND asset=? AND version=? AND use=?""",
                (code, body_row["live"], ref["asset"], ref["version"], ref["use"]),
            ).fetchone()
            key = _cite_key(citation)
            status, extra = cite_domain.decision(db, at, node, citation, body_row["ends"])
            desired[key] = (citation, status, extra)
    for key, (citation, status, extra) in desired.items():
        old = saved.get(key)
        if status == "active":
            until = extra
            if old is None or old["mode"] != "active" or old["until"] != until:
                version_row = cite_domain.asset_version(db, citation["asset"], citation["version"])
                payload = {"kind": "ref-show", "story": code, "revision": citation["revision"],
                           "asset": citation["asset"], "version": citation["version"], "use": citation["use"],
                           "title": version_row["title"], "content": version_row["content"],
                           "released": version_row["embargo"], "until": until}
                position = append_event(db, at, node, payload)
                _upsert_cite_projection(db, node, key, "active", position, until, None)
            continue
        if status == "waiting":
            # 授权或资料版本尚未就绪：不产生事件，站点据简报引用显示“等待领取”。
            continue
        reason = extra
        if old is not None and old["mode"] == "active":
            payload = {"kind": "ref-hide", "story": code, "revision": citation["revision"],
                       "asset": citation["asset"], "version": citation["version"], "use": citation["use"],
                       "reason": cite_domain.hide_reason(reason)}
            position = append_event(db, at, node, payload)
            _upsert_cite_projection(db, node, key, "closed", position, None, payload["reason"])
        elif old is None:
            # 首次形成明确的无权判定：发出拒绝标记，站点据此显示“已发布但本站无权”。
            payload = {"kind": "ref-deny", "story": code, "revision": citation["revision"],
                       "asset": citation["asset"], "version": citation["version"], "use": citation["use"],
                       "reason": reason}
            position = append_event(db, at, node, payload)
            _upsert_cite_projection(db, node, key, "denied", position, None, reason)
        elif old["mode"] == "denied" and old["reason"] != reason:
            payload = {"kind": "ref-deny", "story": code, "revision": citation["revision"],
                       "asset": citation["asset"], "version": citation["version"], "use": citation["use"],
                       "reason": reason}
            position = append_event(db, at, node, payload)
            _upsert_cite_projection(db, node, key, "denied", position, None, reason)
        # old.mode == "closed" 表示已经发出 ref-hide，站点处于失效态，不再回退为拒绝。
    # 不再属于当前 live 版本的旧引用坐标：撤回仍在生效的引用事件。
    if body_row is not None:
        for key, old in saved.items():
            if key in desired or old["mode"] != "active":
                continue
            payload = {"kind": "ref-hide", "story": key[0], "revision": key[1],
                       "asset": key[2], "version": key[3], "use": key[4],
                       "reason": "revision_superseded"}
            position = append_event(db, at, node, payload)
            _upsert_cite_projection(db, node, key, "closed", position, None, "revision_superseded")
    # 简报正文本身已对该站不可见时，关闭所有仍生效的引用。
    else:
        for key, old in saved.items():
            if old["mode"] != "active":
                continue
            payload = {"kind": "ref-hide", "story": key[0], "revision": key[1],
                       "asset": key[2], "version": key[3], "use": key[4],
                       "reason": "body_unavailable"}
            position = append_event(db, at, node, payload)
            _upsert_cite_projection(db, node, key, "closed", position, None, "body_unavailable")


def diff(db, at, node):
    target = live_map(db, node, at) if node["active"] else {}
    saved = {row["story"]: row for row in db.execute("SELECT * FROM projection WHERE desk=?", (node["code"],))}
    updates = 0
    for code in sorted(target.keys() | saved.keys()):
        old, item = saved.get(code), target.get(code)
        if item and (not old or not old["visible"] or old["revision"] != item["live"] or old["until"] != item["ends"]):
            refs = cite_domain.refs_for(db, code, item["live"])
            payload = {"kind": "show", "story": code, "revision": item["live"], "session": item["session"],
                       "title": item["title"], "body": item["body"], "released": item["embargo"],
                       "until": item["ends"], "refs": refs}
            position = append_event(db, at, node, payload)
            db.execute(
                """INSERT INTO projection VALUES(?,?,?,?,?,?) ON CONFLICT(desk,story) DO UPDATE SET
                   revision=excluded.revision,visible=excluded.visible,event=excluded.event,until=excluded.until""",
                (node["code"], code, payload["revision"], 1, position, item["ends"]),
            )
            updates += 1
        elif old and old["visible"] and not item:
            payload = {"kind": "hide", "story": code, "revision": old["revision"]}
            position = append_event(db, at, node, payload)
            db.execute(
                """INSERT INTO projection VALUES(?,?,?,?,?,?) ON CONFLICT(desk,story) DO UPDATE SET
                   revision=excluded.revision,visible=excluded.visible,event=excluded.event,until=excluded.until""",
                (node["code"], code, old["revision"], 0, position, None),
            )
            updates += 1
        sync_citations(db, at, node, code, item)
    return updates


def advance(db, at, audit, desk=None):
    activated = editorial.activate(db, at, audit)
    asset_activated = materials.activate(db, at, audit)
    total = 0
    query, args = ("SELECT * FROM desks ORDER BY code", ()) if desk is None else ("SELECT * FROM desks WHERE code=?", (desk,))
    for row in db.execute(query, args):
        count = diff(db, at, row)
        if count:
            total += count
            audit.append(db, at, "scheduler", "stream_advanced", row["code"], {"events": count, "epoch": row["epoch"]})
    return {"revisions": activated, "assets": asset_activated, "events": total}


def visible_event(db, node, item, sequence):
    kind = item["kind"]
    if kind == "hide" or kind in ("ref-hide", "ref-deny"):
        return item
    if kind == "ref-show":
        row = db.execute(
            """SELECT mode,event FROM cite_projection
               WHERE desk=? AND story=? AND revision=? AND asset=? AND version=? AND use=?""",
            (node["code"], item["story"], item["revision"], item["asset"],
             item["version"], item["use"]),
        ).fetchone()
        if row and row["mode"] == "active" and row["event"] == sequence:
            return item
        return None
    latest = db.execute("SELECT visible,event FROM projection WHERE desk=? AND story=?",
                        (node["code"], item["story"])).fetchone()
    if latest and latest["visible"] and latest["event"] == sequence:
        return item
    return None

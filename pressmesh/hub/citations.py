"""简报对独立批准资料版本的引用、授权判定与引用投影。

引用固定到具体资料版本与用途；授权按“简报版本 × 引用”独立发放，
因此同一份资料被多条简报共享时，单条引用的资格变化不会影响其他简报。
"""

from ..format import audience_list, fail, fields, ident, number, parse, text
from .. import packet

GRANT_WINDOW = 900
GRANT_MAX_DAYS = 30 * 86400


def normalize_refs(raw):
    """校验编辑稿中的引用清单，返回规范化的固定版本引用。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        fail("fields", "references 必须是引用列表")
    result = []
    for item in raw:
        if not isinstance(item, dict):
            fail("fields", "引用须为对象")
        # 兼容 material 作为资料编号键名的办理正文。
        value = dict(item)
        if "asset" not in value and "material" in value:
            value["asset"] = value["material"]
        fields(value, ("asset", "version", "use"))
        result.append(packet.ref_descriptor(value))
    if len(result) > packet.MAX_REFS:
        fail("fields", "每条简报最多引用 %d 个资料版本" % packet.MAX_REFS)
    if len({(r["asset"], r["version"], r["use"]) for r in result}) != len(result):
        fail("fields", "同一简报版本不得重复引用同一资料版本及用途")
    return result


def save_refs(db, story, revision, refs, at):
    for ordinal, ref in enumerate(refs, 1):
        db.execute(
            """INSERT INTO citations(story,revision,ordinal,asset,version,use,created)
               VALUES(?,?,?,?,?,?,?)""",
            (story, revision, ordinal, ref["asset"], ref["version"], ref["use"], at),
        )


def ensure_targets(db, refs):
    for ref in refs:
        row = asset_version(db, ref["asset"], ref["version"])
        if row is None:
            fail("citation_missing", "引用的资料版本尚未登记：%s@%d" % (ref["asset"], ref["version"]))


def refs_for(db, story, revision):
    rows = db.execute(
        """SELECT asset,version,use FROM citations
           WHERE story=? AND revision=? ORDER BY ordinal""", (story, revision),
    ).fetchall()
    return [{"asset": row["asset"], "version": row["version"], "use": row["use"]} for row in rows]


def find_citation(db, raw):
    """按完整坐标定位一条已提交的引用。"""
    value = dict(raw)
    if "asset" not in value and "material" in value:
        value["asset"] = value["material"]
    fields(value, ("story", "revision", "asset", "version", "use"),
           ("audiences", "starts", "ends", "reason"))
    story = ident(value["story"], "简报编号")
    revision = number(value["revision"], "简报版本", 1)
    asset = ident(value["asset"], "资料编号")
    version = number(value["version"], "资料版本", 1)
    use = text(value["use"], "资料用途", packet.REF_USE_MAX)
    row = db.execute(
        """SELECT * FROM citations WHERE story=? AND revision=? AND asset=? AND version=? AND use=?""",
        (story, revision, asset, version, use),
    ).fetchone()
    if row is None:
        fail("citation_missing", "该简报版本没有这样的资料引用")
    return row


def grant_body(raw, at):
    """校验发放引用授权的办理正文。"""
    value = dict(raw)
    if "asset" not in value and "material" in value:
        value["asset"] = value["material"]
    fields(value, ("story", "revision", "asset", "version", "use", "audiences"),
           ("starts", "ends"))
    story = ident(value["story"], "简报编号")
    revision = number(value["revision"], "简报版本", 1)
    asset = ident(value["asset"], "资料编号")
    version = number(value["version"], "资料版本", 1)
    use = text(value["use"], "资料用途", packet.REF_USE_MAX)
    audiences = audience_list(value["audiences"], "资料接收组")
    starts = number(value.get("starts", at), "授权开始", 0, at + GRANT_MAX_DAYS)
    ends = number(value.get("ends", at + GRANT_WINDOW), "授权结束", starts + 1,
                  starts + GRANT_MAX_DAYS)
    return {"story": story, "revision": revision, "asset": asset, "version": version,
            "use": use, "audiences": audiences, "starts": starts, "ends": ends}


def revoke_body(raw):
    value = dict(raw)
    if "asset" not in value and "material" in value:
        value["asset"] = value["material"]
    fields(value, ("story", "revision", "asset", "version", "use", "reason"))
    return {
        "story": ident(value["story"], "简报编号"),
        "revision": number(value["revision"], "简报版本", 1),
        "asset": ident(value["asset"], "资料编号"),
        "version": number(value["version"], "资料版本", 1),
        "use": text(value["use"], "资料用途", packet.REF_USE_MAX),
        "reason": text(value["reason"], "取消原因"),
    }


def asset_version(db, asset, version):
    return db.execute(
        "SELECT * FROM asset_versions WHERE asset=? AND revision=?", (asset, version),
    ).fetchone()


def grant_row(db, citation):
    return db.execute(
        """SELECT * FROM citation_grants
           WHERE story=? AND revision=? AND asset=? AND version=? AND use=?""",
        (citation["story"], citation["revision"], citation["asset"],
         citation["version"], citation["use"]),
    ).fetchone()


def decision(db, at, node, citation, body_until):
    """返回某记者站对一条当前引用的授权判定。

    成功返回 ("active", until)；否则返回 ("denied", reason)。
    """
    asset = db.execute("SELECT * FROM assets WHERE code=?", (citation["asset"],)).fetchone()
    version_row = asset_version(db, citation["asset"], citation["version"])
    if asset is None or version_row is None:
        return "denied", "asset_unavailable"
    if asset["state"] == "retracted":
        return "denied", "asset_retracted"
    if version_row["state"] != "approved" or version_row["embargo"] > at or asset["state"] != "live":
        return "denied", "asset_pending"
    grant = grant_row(db, citation)
    if grant is None:
        # 尚未办理引用授权：站点把引用视为等待领取，而不是已发布但无权。
        return "waiting", "no_grant"
    if grant["revoked"] is not None:
        return "denied", "grant_revoked"
    if node["audience"] not in parse(grant["audiences"]):
        return "denied", "audience"
    if at < grant["starts"]:
        return "denied", "grant_future"
    if at >= grant["ends"]:
        return "denied", "grant_expired"
    until = min(grant["ends"], body_until) if body_until is not None else grant["ends"]
    if at >= until:
        return "denied", "grant_expired"
    return "active", until


def hide_reason(reason):
    return {
        "grant_revoked": "grant_revoked",
        "grant_expired": "window_ended",
        "asset_retracted": "asset_retracted",
        "asset_unavailable": "asset_retracted",
        "audience": "grant_revoked",
        "grant_future": "window_ended",
        "asset_pending": "revision_superseded",
        "no_grant": "revision_superseded",
    }.get(reason, "grant_revoked")

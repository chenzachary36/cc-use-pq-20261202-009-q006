"""核对记者站本机已落盘位置、可读租期、简报正文与资料引用权限。"""

from .. import packet
from ..format import ZERO, canonical, fail, fields, hash_of, hidden, ident, number, page, parse
from ..packet import REF_USE_MAX


def endpoint(db):
    return db.execute("SELECT * FROM endpoint").fetchone()


def apply(db, at, config, raw):
    code, epoch, key = packet.credential(config)
    value = packet.batch(key, raw, at)
    if value["desk"] != code or value["epoch"] != epoch:
        fail("destination", "投递件与本机登记不相符")
    state = endpoint(db)
    checksum = hash_of(raw)
    if state and (state["code"] != code or epoch < state["epoch"]):
        fail("destination", "不能用其他记者站或较旧代次接管本机")
    if not state or state["epoch"] < epoch:
        if value["from_seq"] != 0:
            fail("bootstrap", "新代次须从完整的起点开始接收")
        db.execute("DELETE FROM endpoint")
        db.execute("DELETE FROM seen")
        db.execute("DELETE FROM shelf")
        db.execute("DELETE FROM cite_shelf")
        db.execute("DELETE FROM packet_receipts")
        db.execute("INSERT INTO endpoint VALUES(?,?,0,?,?,0,0,0)", (code, epoch, ZERO, ZERO))
        state = endpoint(db)
    saved = db.execute("SELECT result FROM packet_receipts WHERE checksum=?", (checksum,)).fetchone()
    if saved:
        return parse(saved["result"])
    if value["serial"] <= state["serial"] or value["at"] < state["refreshed"]:
        fail("packet_order", "不可用迟到批次续期或变更记者台")
    if value["from_seq"] > state["high"] or value["through"] < state["high"]:
        fail("packet_gap", "该件没有覆盖本机已确认的连续位置")
    expected = point(db, value["from_seq"])
    if expected != value["base"]:
        fail("packet_fork", "央站与本机的链路起点不一致")
    high = state["high"]
    for one in value["frames"]:
        number = one["link"]["sequence"]
        proof = hash_of(one["link"])
        if number <= high:
            if point(db, number) != proof:
                fail("packet_fork", "重复范围未保持原确认链")
            continue
        material = one["item"]
        db.execute("INSERT INTO seen VALUES(?,?,?)", (number, proof, canonical(one)))
        if material is not None:
            project(db, material, number)
    until = value["until"] if value["through"] == value["tip"] else 0
    db.execute("UPDATE endpoint SET high=?,head=?,last_packet=?,serial=?,refreshed=?,read_until=? WHERE code=?",
               (value["through"], value["head"], checksum, value["serial"], value["at"], until, code))
    manifest = packet.build_manifest(value["frames"], high)
    result = packet.acknowledgement(key, code, epoch, at, checksum, value["through"], value["head"], high, manifest)
    db.execute("INSERT INTO packet_receipts(checksum,through,packet_at,result,dispatched) VALUES(?,?,?,?,?)",
               (checksum, value["through"], value["at"], canonical(result), canonical(raw)))
    return result


def point(db, value):
    if not value:
        return ZERO
    record = db.execute("SELECT digest FROM seen WHERE seq=?", (value,)).fetchone()
    return record["digest"] if record else None


def project(db, item, seq):
    kind = item["kind"]
    if kind == "hide":
        db.execute("DELETE FROM shelf WHERE story=?", (item["story"],))
        return
    if kind == "show":
        refs = canonical(item.get("refs", []))
        db.execute(
            """INSERT INTO shelf VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(story) DO UPDATE SET session=excluded.session,revision=excluded.revision,event=excluded.event,
               title=excluded.title,body=excluded.body,released=excluded.released,until=excluded.until,refs=excluded.refs""",
            (item["story"], item["session"], item["revision"], seq, item["title"], item["body"],
             item["released"], item["until"], refs),
        )
        return
    key_args = (item["story"], item["revision"], item["asset"], item["version"], item["use"])
    if kind == "ref-show":
        db.execute(
            """INSERT INTO cite_shelf(story,story_revision,asset,version,use,title,content,state,reason,
                                      event,released,until)
               VALUES(?,?,?,?,?,?,?, 'ready',NULL,?,?,?)
               ON CONFLICT(story,story_revision,asset,version,use) DO UPDATE SET
                 title=excluded.title,content=excluded.content,state='ready',reason=NULL,event=excluded.event,
                 released=excluded.released,until=excluded.until""",
            (*key_args, item["title"], item["content"], seq, item["released"], item["until"]),
        )
    elif kind == "ref-deny":
        db.execute(
            """INSERT INTO cite_shelf(story,story_revision,asset,version,use,state,reason,event)
               VALUES(?,?,?,?,?, 'denied',?,?)
               ON CONFLICT(story,story_revision,asset,version,use) DO UPDATE SET
                 state='denied',reason=excluded.reason,event=excluded.event""",
            (*key_args, item["reason"], seq),
        )
    elif kind == "ref-hide":
        db.execute(
            """INSERT INTO cite_shelf(story,story_revision,asset,version,use,state,reason,event)
               VALUES(?,?,?,?,?, 'revoked',?,?)
               ON CONFLICT(story,story_revision,asset,version,use) DO UPDATE SET
                 state='revoked',reason=excluded.reason,event=excluded.event""",
            (*key_args, item["reason"], seq),
        )


def status(db, at):
    current = endpoint(db)
    if not current:
        return {"state": "uninitialised", "readable": False}
    state = "ready" if current["read_until"] > at >= current["refreshed"] - packet.SKEW else "paused"
    return {name: current[name] for name in ("code", "epoch", "high", "head", "serial", "refreshed", "read_until")} | {
        "state": state, "readable": state == "ready",
    }


def check_config(db, config):
    code, epoch, _ = packet.credential(config)
    row = endpoint(db)
    if row and (row["code"] != code or row["epoch"] != epoch):
        fail("destination", "已存记者台与当前配置的代次不同")


def listing(db, at, config, raw):
    check_config(db, config)
    fields(raw, optional=("session", "after", "limit"))
    state = status(db, at)
    if not state["readable"]:
        fail("read_paused", "请获取最新已完整同步的投递批次")
    cursor, size = page(raw)
    conditions, args = ["story>?", "released<=?", "until>?"], [cursor, at, at]
    if "session" in raw:
        conditions.append("session=?")
        args.append(ident(raw["session"]))
    rows = db.execute(f"SELECT * FROM shelf WHERE {' AND '.join(conditions)} ORDER BY story LIMIT ?", (*args, size + 1)).fetchall()
    return {"items": [{k: r[k] for k in ("story", "session", "title", "revision", "released")} for r in rows[:size]],
            "next": rows[size - 1]["story"] if len(rows) > size else None}


def view(db, at, config, raw):
    check_config(db, config)
    fields(raw, ("story",))
    if not status(db, at)["readable"]:
        fail("read_paused", "请获取最新已完整同步的投递批次")
    row = db.execute("SELECT * FROM shelf WHERE story=? AND released<=? AND until>?", (ident(raw["story"]), at, at)).fetchone()
    if row is None:
        hidden()
    result = dict(row)
    result["refs"] = parse(row["refs"])
    return result


def citation_effective(row, at):
    """把本机引用记录折算成站点可分辨的三种等待/无权/失效状态。"""
    if row is None:
        return "waiting", None
    if row["state"] == "ready":
        if row["released"] <= at < (row["until"] or 0):
            return "ready", None
        return "revoked", row["reason"] or "window_ended"
    if row["state"] == "revoked":
        return "revoked", row["reason"]
    if row["state"] == "denied":
        if row["reason"] in ("asset_pending", "grant_future"):
            return "waiting", row["reason"]
        return "denied", row["reason"]
    return "waiting", row["reason"]


def citation_states(db, at, story=None):
    """汇总当前在手正文中声明的全部引用及其本机状态。"""
    conditions = ["released<=?", "until>?"]
    args = [at, at]
    if story is not None:
        conditions.append("story=?")
        args.append(ident(story, "简报编号"))
    rows = db.execute(
        f"SELECT * FROM shelf WHERE {' AND '.join(conditions)} ORDER BY story,rowid", args,
    ).fetchall()
    items = []
    summary = {"ready": 0, "waiting": 0, "denied": 0, "revoked": 0}
    for shelf_row in rows:
        for ref in parse(shelf_row["refs"]):
            local = db.execute(
                """SELECT * FROM cite_shelf WHERE story=? AND story_revision=? AND asset=? AND version=? AND use=?""",
                (shelf_row["story"], shelf_row["revision"], ref["asset"], ref["version"], ref["use"]),
            ).fetchone()
            state, reason = citation_effective(local, at)
            summary[state] += 1
            items.append({"story": shelf_row["story"], "revision": shelf_row["revision"],
                          "asset": ref["asset"], "version": ref["version"], "use": ref["use"],
                          "state": state, "reason": reason,
                          "title": local["title"] if local and local["title"] else None,
                          "until": local["until"] if local else None})
    return items, summary


def citation_listing(db, at, config, raw):
    check_config(db, config)
    fields(raw, optional=("story", "limit"))
    if not status(db, at)["readable"]:
        fail("read_paused", "请获取最新已完整同步的投递批次")
    size = number(raw.get("limit", 25), "引用条数", 1, 100)
    items, summary = citation_states(db, at, raw.get("story"))
    return {"items": items[:size], "count": len(items), "summary": summary}


def material_view(db, at, config, raw):
    check_config(db, config)
    fields(raw, ("story", "asset"), ("version", "use"))
    if not status(db, at)["readable"]:
        fail("read_paused", "请获取最新已完整同步的投递批次")
    story_code = ident(raw["story"], "简报编号")
    asset_code = ident(raw["asset"], "资料编号")
    wanted_version = number(raw["version"], "资料版本", 1) if raw.get("version") is not None else None
    wanted_use = text_use(raw["use"]) if raw.get("use") else None
    shelf_row = db.execute(
        "SELECT * FROM shelf WHERE story=? AND released<=? AND until>?", (story_code, at, at),
    ).fetchone()
    if shelf_row is None:
        hidden()
    refs = parse(shelf_row["refs"])
    candidates = [ref for ref in refs if ref["asset"] == asset_code
                  and (wanted_version is None or wanted_version == ref["version"])
                  and (wanted_use is None or wanted_use == ref["use"])]
    if not candidates:
        hidden()
    if len(candidates) > 1:
        fail("reference_ambiguous", "该简报引用了多个同名资料版本或用途，请指定 version 与 use")
    ref = candidates[0]
    local = db.execute(
        """SELECT * FROM cite_shelf WHERE story=? AND story_revision=? AND asset=? AND version=? AND use=?""",
        (story_code, shelf_row["revision"], ref["asset"], ref["version"], ref["use"]),
    ).fetchone()
    state, reason = citation_effective(local, at)
    if state != "ready":
        codes = {"waiting": ("material_waiting", "资料尚未到达或引用授权尚未生效，可继续查阅简报正文"),
                 "denied": ("material_denied", "资料已发布，但本站未获得该条引用的使用许可"),
                 "revoked": ("material_revoked", "该条引用的资料权限已取消或到期，不能从本简报导出")}
        code, message = codes[state]
        fail(code, message + (("（%s）" % reason) if reason else ""))
    return {"story": story_code, "revision": shelf_row["revision"],
            "asset": ref["asset"], "version": ref["version"], "use": ref["use"],
            "title": local["title"], "content": local["content"],
            "released": local["released"], "until": local["until"], "state": "ready"}


def text_use(value):
    from ..format import text as text_value
    return text_value(value, "资料用途", REF_USE_MAX)

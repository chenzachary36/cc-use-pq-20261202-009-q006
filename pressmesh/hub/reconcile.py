"""由留存链路和权限决定还原中心业务状态。"""

from .. import packet
from ..format import ZERO, Problem, canonical, hash_of, match, parse, sign
from . import editorial, ledger_links, queue_checks


def issue(kind, record, reason, **extra):
    return {"kind": kind, "record": record, "reason": reason} | extra


def inspect(db, journal):
    sqlite = db.execute("PRAGMA integrity_check(1)").fetchone()[0] == "ok"
    references = db.execute("PRAGMA foreign_key_check").fetchone() is None
    try:
        history = journal.check(db)
    except (Problem, TypeError):
        history = {"valid": False, "reason": "payload"}
    findings = []
    if sqlite and references:
        proofs = (ledger_links.record_events(db),) if history["valid"] else ()
        for checker in (revisions(db), transfers(db), projections(db), cite_projections(db),
                        materials(db), citation_audits(db), audited(db),
                        queue_checks.reviews(db), queue_checks.offers(db), queue_checks.request_bindings(db),
                        queue_checks.reference_frames(db)) + proofs:
            try:
                for finding in checker:
                    if len(findings) == 70:
                        break
                    findings.append(finding)
            except (Problem, KeyError, TypeError, ValueError) as err:
                findings.append(issue("storage", "internal", "payload", detail=type(err).__name__))
            if len(findings) >= 70:
                break
    counts = {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
              for name in ("desks", "stories", "queue", "offers", "acknowledgements", "sessions",
                           "assets", "asset_versions", "citations", "citation_grants")}
    return {"ok": sqlite and references and not findings and history["valid"],
            "sqlite": sqlite, "references": references, "history": history, "findings": findings, "counts": counts}


def revisions(db):
    for story in db.execute("SELECT * FROM stories ORDER BY code"):
        choices = db.execute(
            """SELECT r.*,p.role FROM revisions r LEFT JOIN people p ON p.code=r.reviewer
               WHERE r.story=? ORDER BY r.revision""", (story["code"],),
        ).fetchall()
        if not choices or choices[-1]["revision"] != story["revision"] or any(
            number != row["revision"] for number, row in enumerate(choices, 1)
        ):
            yield issue("story", story["code"], "revisions")
        if story["state"] not in {"working", "live", "retracted"}:
            yield issue("story", story["code"], "state")
        if story["live"] is not None:
            selected = editorial.revision(db, story["code"], story["live"])
            if not selected or selected["state"] != "approved" or story["state"] == "working":
                yield issue("story", story["code"], "live")
        elif story["state"] == "live":
            yield issue("story", story["code"], "live")
        for row in choices:
            if row["state"] == "pending":
                valid = row["revision"] == story["revision"] and all(row[k] is None for k in ("reviewer", "approved", "reason"))
            else:
                valid = (row["state"] in {"approved", "declined"} and row["role"] == "reviewer"
                         and row["approved"] is not None and row["approved"] >= row["created"]
                         and (row["reason"] is None) == (row["state"] == "approved"))
            if not valid:
                yield issue("revision", story["code"], "review", revision=row["revision"])


def transfers(db):
    for row in db.execute(
        """SELECT c.*,s.material,s.opened,s.closed FROM channels c
           JOIN secrets s ON s.desk=c.desk AND s.epoch=c.epoch ORDER BY c.desk,c.epoch"""
    ):
        code, epoch, key = row["desk"], row["epoch"], row["material"]
        last, head = 0, ZERO
        links = {0: ZERO}
        for event in db.execute("SELECT * FROM queue WHERE desk=? AND epoch=? ORDER BY seq", (code, epoch)):
            item = parse(event["event"])
            actual = packet.frame(item)
            if (event["seq"] != last + 1 or item["link"]["sequence"] != event["seq"]
                    or item["item"] is None or item["link"]["previous"] != head or actual != event["digest"]):
                yield issue("queue", code, "link", epoch=epoch, sequence=event["seq"])
            last, head = event["seq"], event["digest"]
            links[last] = head
        if (row["tip"], row["head"]) != (last, head) or links.get(row["ack"]) != row["ack_hash"]:
            yield issue("channel", code, "watermark", epoch=epoch)
        issued, serials = {}, []
        for sent in db.execute("SELECT * FROM offers WHERE desk=? AND epoch=?", (code, epoch)):
            payload = parse(sent["payload"])
            envelope = {"value": payload, "proof": sent["signature"]}
            checked = packet.batch(key, envelope, payload["at"])
            if (hash_of(envelope) != sent["packet_hash"] or payload["desk"] != code or payload["epoch"] != epoch
                    or checked["from_seq"] != sent["from_seq"] or checked["through"] != sent["through"]
                    or links.get(checked["from_seq"]) != checked["base"] or links.get(checked["through"]) != checked["head"]):
                yield issue("offer", code, "evidence", epoch=epoch)
            issued[sent["packet_hash"]] = checked
            serials.append(checked["serial"])
        if sorted(serials) != list(range(1, row["serial"] + 1)):
            yield issue("offer", code, "serial", epoch=epoch)
        confirmed = 0
        for receipt in db.execute("SELECT * FROM acknowledgements WHERE desk=? AND epoch=? ORDER BY through", (code, epoch)):
            payload = parse(receipt["payload"])
            value = packet.ack_value(key, {"value": payload, "proof": receipt["signature"]})
            event = issued.get(value["packet"])
            if (not event or (code, epoch) != (value["desk"], value["epoch"])
                    or value["through"] != receipt["through"] or value["packet"] != receipt["packet_hash"]
                    or event["from_seq"] > value["applied_from"] or event["head"] != value["head"]
                    or event["through"] != value["through"]):
                yield issue("ack", code, "evidence", epoch=epoch)
            elif "manifest" in value and value["manifest"] != packet.build_manifest(
                    event["frames"], value["applied_from"]):
                yield issue("ack", code, "manifest", epoch=epoch)
            confirmed = receipt["through"]
        if row["ack"] != confirmed:
            yield issue("ack", code, "watermark", epoch=epoch)


def projections(db):
    for node in db.execute("SELECT * FROM desks ORDER BY code"):
        code = node["code"]
        secret = db.execute("SELECT * FROM secrets WHERE desk=? ORDER BY epoch DESC LIMIT 1", (code,)).fetchone()
        if (not secret or (secret["epoch"], secret["material"]) != (node["epoch"], node["material"])
                or (secret["closed"] is None) != bool(node["active"])):
            yield issue("desk", code, "epoch")
        expected = {}
        for row in db.execute("SELECT * FROM queue WHERE desk=? AND epoch=? ORDER BY seq", (code, node["epoch"])):
            item = parse(row["event"])["item"]
            if item is None or item["kind"] not in ("show", "hide"):
                continue
            expected[item["story"]] = (item["revision"], int(item["kind"] == "show"), row["seq"], item.get("until"))
        present = {row["story"]: (row["revision"], row["visible"], row["event"], row["until"])
                   for row in db.execute("SELECT * FROM projection WHERE desk=?", (code,))}
        if expected != present:
            yield issue("desk", code, "projection")


def cite_projections(db):
    for node in db.execute("SELECT * FROM desks ORDER BY code"):
        code = node["code"]
        expected = {}
        for row in db.execute(
            "SELECT * FROM queue WHERE desk=? AND epoch=? ORDER BY seq", (code, node["epoch"]),
        ):
            item = parse(row["event"])["item"]
            if item is None or item["kind"] not in ("ref-show", "ref-deny", "ref-hide"):
                continue
            key = (code, item["story"], item["revision"], item["asset"], item["version"], item["use"])
            if item["kind"] == "ref-show":
                expected[key] = ("active", row["seq"], item["until"], None)
            elif item["kind"] == "ref-deny":
                expected[key] = ("denied", row["seq"], None, item["reason"])
            else:
                expected[key] = ("closed", row["seq"], None, item["reason"])
        present = {}
        for row in db.execute("SELECT * FROM cite_projection WHERE desk=?", (code,)):
            key = (row["desk"], row["story"], row["revision"], row["asset"], row["version"], row["use"])
            present[key] = (row["mode"], row["event"], row["until"], row["reason"])
        if expected != present:
            yield issue("desk", code, "cite_projection")


def materials(db):
    for asset_row in db.execute("SELECT * FROM assets ORDER BY code"):
        code = asset_row["code"]
        versions = db.execute("SELECT * FROM asset_versions WHERE asset=? ORDER BY revision", (code,)).fetchall()
        if (not versions or versions[-1]["revision"] != asset_row["revision"]
                or any(number != row["revision"] for number, row in enumerate(versions, 1))):
            yield issue("asset", code, "revisions")
        if asset_row["state"] not in {"working", "live", "retracted"}:
            yield issue("asset", code, "state")
        if asset_row["live"] is not None:
            selected = db.execute(
                "SELECT * FROM asset_versions WHERE asset=? AND revision=?", (code, asset_row["live"]),
            ).fetchone()
            if not selected or selected["state"] != "approved" or asset_row["state"] == "working":
                yield issue("asset", code, "live")
        elif asset_row["state"] == "live":
            yield issue("asset", code, "live")
        for row in versions:
            if row["state"] == "pending":
                valid = row["revision"] == asset_row["revision"] and all(
                    row[k] is None for k in ("reviewer", "approved", "reason"))
            else:
                valid = (row["state"] in {"approved", "declined"} and row["reviewer"]
                         and db.execute("SELECT 1 FROM people WHERE code=? AND role='reviewer'",
                                        (row["reviewer"],)).fetchone()
                         and row["approved"] is not None and row["approved"] >= row["created"]
                         and (row["reason"] is None) == (row["state"] == "approved"))
            if not valid:
                yield issue("asset", code, "review", revision=row["revision"])
    for row in db.execute("SELECT * FROM citations ORDER BY story,revision,ordinal"):
        revision = db.execute(
            "SELECT 1 FROM revisions WHERE story=? AND revision=?", (row["story"], row["revision"]),
        ).fetchone()
        asset = db.execute(
            "SELECT 1 FROM asset_versions WHERE asset=? AND revision=?", (row["asset"], row["version"]),
        ).fetchone()
        if revision is None or asset is None:
            yield issue("citation", row["story"], "reference_target")


def citation_audits(db):
    """授权行的当前状态必须能在只增日志中找到对应的发放/取消事件。"""
    granted, revoked = {}, {}
    for row in db.execute("SELECT * FROM logs WHERE kind='citation_granted' ORDER BY seq"):
        detail = parse(row["detail"])
        key = (row["subject"], detail["revision"], detail["asset"], detail["version"], detail["use"])
        granted[key] = (row, detail)
    for row in db.execute("SELECT * FROM logs WHERE kind='citation_revoked' ORDER BY seq"):
        detail = parse(row["detail"])
        key = (row["subject"], detail["revision"], detail["asset"], detail["version"], detail["use"])
        revoked[key] = row
    for grant in db.execute("SELECT * FROM citation_grants"):
        key = (grant["story"], grant["revision"], grant["asset"], grant["version"], grant["use"])
        event = granted.get(key)
        if event is None:
            yield issue("citation", grant["story"], "grant_audit")
            continue
        log_row, detail = event
        if (log_row["at"] != grant["granted_at"] or log_row["actor"] != grant["granted_by"]
                or detail["audiences"] != parse(grant["audiences"])
                or detail["starts"] != grant["starts"] or detail["ends"] != grant["ends"]):
            yield issue("citation", grant["story"], "grant_audit")
        if grant["revoked"] is not None:
            log_row = revoked.get(key)
            if log_row is None or log_row["at"] != grant["revoked"]:
                yield issue("citation", grant["story"], "revoke_audit")
        if grant["starts"] >= grant["ends"]:
            yield issue("citation", grant["story"], "grant_window")


def audited(db):
    reviews = {}
    for row in db.execute("SELECT * FROM logs WHERE kind='revision_reviewed'"):
        item = parse(row["detail"])
        reviews[(row["subject"], item["revision"])] = (row["actor"], row["at"], item["state"])
    for row in db.execute("SELECT * FROM revisions WHERE state!='pending'"):
        current = (row["reviewer"], row["approved"], row["state"])
        if reviews.get((row["story"], row["revision"])) != current:
            yield issue("revision", row["story"], "review_audit", revision=row["revision"])

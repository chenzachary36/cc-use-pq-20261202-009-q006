"""检查每次中心投影与待发信封对同一流的事实约束。"""

from ..format import hash_of, parse
from . import editorial


def issue(code, reason, epoch, sequence):
    return {"kind": "distribution", "record": code, "reason": reason, "epoch": epoch, "sequence": sequence}


def reviews(db):
    entries = db.execute(
        """SELECT q.*,d.audience FROM queue q JOIN desks d ON q.desk=d.code
           JOIN secrets s0 ON s0.desk=q.desk AND s0.epoch=q.epoch
           ORDER BY q.desk,q.epoch,q.seq"""
    )
    for row in entries:
        entire = parse(row["event"])
        payload = entire["item"]
        if payload["kind"] != "show":
            continue
        story = db.execute("SELECT session FROM stories WHERE code=?", (payload["story"],)).fetchone()
        source = editorial.revision(db, payload["story"], payload["revision"])
        if (not source or source["state"] != "approved" or row["audience"] not in parse(source["audiences"])
                or not story or story["session"] != payload["session"] or
                (source["title"], source["body"], source["embargo"]) != (payload["title"], payload["body"], payload["released"])):
            yield issue(row["desk"], "source_revision", row["epoch"], row["seq"])
        for ref in payload.get("refs", []):
            saved = db.execute(
                """SELECT 1 FROM citations WHERE story=? AND revision=? AND asset=? AND version=? AND use=?""",
                (payload["story"], payload["revision"], ref["asset"], ref["version"], ref["use"]),
            ).fetchone()
            if saved is None:
                yield issue(row["desk"], "citation_descriptor", row["epoch"], row["seq"])


def reference_frames(db):
    entries = db.execute(
        """SELECT q.* FROM queue q
           JOIN secrets s0 ON s0.desk=q.desk AND s0.epoch=q.epoch
           ORDER BY q.desk,q.epoch,q.seq"""
    )
    for row in entries:
        payload = parse(row["event"])["item"]
        if payload is None or payload["kind"] not in ("ref-show", "ref-deny", "ref-hide"):
            continue
        citation = db.execute(
            """SELECT 1 FROM citations WHERE story=? AND revision=? AND asset=? AND version=? AND use=?""",
            (payload["story"], payload["revision"], payload["asset"],
             payload["version"], payload["use"]),
        ).fetchone()
        if citation is None:
            yield issue(row["desk"], "reference_citation", row["epoch"], row["seq"])
            continue
        if payload["kind"] == "ref-show":
            source = db.execute(
                "SELECT state,title,content,embargo FROM asset_versions WHERE asset=? AND revision=?",
                (payload["asset"], payload["version"]),
            ).fetchone()
            if (not source or source["state"] != "approved"
                    or (source["title"], source["content"], source["embargo"])
                    != (payload["title"], payload["content"], payload["released"])):
                yield issue(row["desk"], "reference_version", row["epoch"], row["seq"])


def offers(db):
    records = db.execute("SELECT * FROM offers ORDER BY desk,epoch,from_seq")
    for row in records:
        value = parse(row["payload"])
        for frame in value["frames"]:
            number = frame["link"]["sequence"]
            original = db.execute("SELECT digest,event FROM queue WHERE desk=? AND epoch=? AND seq=?",
                                  (row["desk"], row["epoch"], number)).fetchone()
            if original is None or hash_of(frame["link"]) != original["digest"]:
                yield issue(row["desk"], "offer_chain", row["epoch"], number)
            elif frame["item"] is not None and parse(original["event"])["item"] != frame["item"]:
                yield issue(row["desk"], "offer_content", row["epoch"], number)


def request_bindings(db):
    rows = db.execute(
        """SELECT o.desk,o.epoch,o.through,count(r.reference) AS total FROM offers o
           LEFT JOIN dispatch_recovery r ON o.desk=r.desk AND o.epoch=r.epoch AND o.packet_hash=r.packet_hash
           GROUP BY o.desk,o.epoch,o.packet_hash ORDER BY o.desk,o.epoch,o.through"""
    )
    for row in rows:
        if row["total"] != 1:
            yield issue(row["desk"], "recovery_binding", row["epoch"], row["through"])

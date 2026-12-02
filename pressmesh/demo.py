"""演示流动采访站的延迟时序与中心确认链。"""

from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import time

from .edge.reader import Edge
from .format import Problem, encode_key
from .hub.console import Hub
from .hub.registry import make
from .storage import EDGE, HUB, Store


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Session:
    def __init__(self, folder, now):
        self.clock, self.folder = Clock(now), Path(folder)
        storage = Store(self.folder / "dispatch.sqlite", HUB)
        storage.initialise()
        self.hub = Hub(storage, secrets.token_bytes(32), self.clock)
        self.people = {}
        for role in ("editor", "reviewer", "auditor"):
            material = secrets.token_bytes(32)
            self.people[role] = material
            self.hub.manage("add-actor", {"actor": role, "role": role, "material": encode_key(material)})

    def add(self, code, audience):
        material = encode_key(secrets.token_bytes(32))
        self.hub.manage("add-desk", {"desk": code, "label": code, "audience": audience, "material": material})
        store = Store(self.folder / (code + ".sqlite"), EDGE)
        store.initialise()
        return Edge(store, {"desk": code, "material": material, "epoch": 1}, self.clock)

    def ask(self, role, action, body, request=None):
        envelope = make(self.people[role], role, self.clock.now, action, request or ("req-" + secrets.token_hex(12)), body)
        return self.hub.operation(envelope)

    def draft(self, code, content, audiences, embargo, base=None, references=None):
        value = {"story": code, "session": "field-visit", "title": "走访合成简报",
                 "body": content, "audiences": audiences, "embargo": embargo}
        if base:
            value["base"] = base
        if references is not None:
            value["references"] = references
        self.ask("editor", "draft", value)
        return self.ask("reviewer", "review", {"story": code, "revision": (base or 0) + 1, "accept": True})

    def asset(self, code, content, title="合成现场资料", embargo=None, base=None):
        value = {"asset": code, "title": title, "content": content,
                 "embargo": self.clock.now if embargo is None else embargo}
        if base:
            value["base"] = base
        draft = self.ask("editor", "asset-draft", value)
        self.ask("reviewer", "asset-review",
                 {"asset": code, "revision": draft["revision"], "accept": True})
        return draft

    def cite(self, story, asset, version=1, use="采访动线图注", revision=1):
        return {"story": story, "revision": revision, "asset": asset,
                "version": version, "use": use}

    def grant_citation(self, citation, audiences=("press",), starts=None, ends=None):
        body = dict(citation)
        body["audiences"] = list(audiences)
        if starts is not None:
            body["starts"] = starts
        if ends is not None:
            body["ends"] = ends
        return self.ask("reviewer", "grant-citation", body)

    def revoke_citation(self, citation, reason="该简报的引用资格取消"):
        return self.ask("reviewer", "revoke-citation", dict(citation, reason=reason))

    def setup(self, *nodes):
        self.ask("editor", "create-session", {"session": "field-visit", "title": "合成交流场次"})
        for edge in nodes:
            self.ask("reviewer", "subscribe", {"desk": edge.code, "session": "field-visit",
                                             "starts": self.clock.now, "ends": self.clock.now + 900})

    def pull(self, edge, limit=18):
        value = self.hub.send(edge.request(limit))
        ack = edge.apply(value)
        return value, self.hub.confirm(ack)


def assertion(value, message):
    if not value:
        raise RuntimeError(message)


def scenario(flow, media, guests):
    start = flow.clock.now
    flow.setup(media, guests)
    flow.draft("field-note", "原定采访集合地点", ["press", "guests"], start + 10)
    waiting, _ = flow.pull(media)
    assertion(waiting["value"]["frames"] == [] and media.list({})["items"] == [], "解禁前出现了简报")
    flow.clock.now += 11
    flow.pull(media)
    assertion(media.read({"story": "field-note"})["revision"] == 1, "首次投递未保存")
    flow.draft("field-note", "记者站更正集合地点", ["press"], flow.clock.now, 1)
    outdated, _ = flow.pull(guests)
    assertion(all(row["item"] is None or row["item"]["kind"] == "hide" for row in outdated["value"]["frames"]),
              "延迟收件仍取得了无权材料")
    sent, acked = flow.pull(media)
    assertion(acked["advanced"] and media.read({"story": "field-note"})["revision"] == 2, "更正未取得实收")
    flow.ask("reviewer", "retract", {"story": "field-note", "reason": "合成场次取消"})
    flow.pull(media)
    report = flow.hub.check()
    assertion(report["ok"] and media.check()["ok"] and guests.check()["ok"], "中继账本未通过核验")
    try:
        media.read({"story": "field-note"})
    except Problem as error:
        assertion(error.code == "not_visible", "撤回失败")
    else:
        raise RuntimeError("已撤回简报仍在可读架")
    return {"embargo_held": True, "corrected_revision": 2, "guest_redacted": True,
            "withdrawn": True, "through": sent["value"]["through"], "counts": report["counts"]}


def material_scenario(flow, press, guests):
    """分开到达、共享资料版本与局部撤下相遇时的办事结果。"""
    # 场次与分站订阅已由同一演示流程的 setup 建立；这里只办理资料与引用变化。
    # 一份独立批准的资料版本：说明采访动线的合成图注。
    flow.asset("route-map", "图注：集合后沿东侧步道前行，经三号安检门进入动线，沿途三个观察点。",
               title="采访动线图注")
    map_ref = {"asset": "route-map", "version": 1}
    shared_ref = dict(map_ref, use="路线说明用途")
    second_ref = dict(map_ref, use="动线核对用途")
    guest_ref = dict(map_ref, use="来宾动线用途")
    shared = {"story": "route-a", "revision": 1, **shared_ref}
    second = {"story": "route-b", "revision": 1, **second_ref}
    guest_link = {"story": "guest-route", "revision": 1, **guest_ref}
    # 两条简报共享同一资料版本；第三条面向来宾组但暂不发放资料授权。
    flow.draft("route-a", "甲组简报正文：按附图注动线采访。", ["press"], flow.clock.now,
               references=[shared_ref])
    flow.draft("route-b", "乙组简报正文：同一图注供另一组核对。", ["press", "guests"], flow.clock.now,
               references=[second_ref])
    flow.draft("guest-route", "来宾简报正文：动线以现场图注为准。", ["guests"], flow.clock.now,
               references=[guest_ref])
    # 正文先到、资料尚未授权：正文可读，引用状态为等待领取。
    flow.pull(press)
    flow.pull(guests)
    assertion(press.read({"story": "route-a"})["body"].startswith("甲组"), "正文在资料到达前不可读")
    waiting = press.citations({})["summary"]
    assertion(waiting["waiting"] >= 2, "应显示资料等待领取：%r" % waiting)
    try:
        press.material({"story": "route-a", "asset": "route-map"})
    except Problem as error:
        assertion(error.code == "material_waiting", "等待状态导出应被拒绝：%s" % error.code)
    else:
        raise RuntimeError("资料未到达时竟可导出")
    # 授权发放：route-a 给 press；route-b 只给 press（来宾站对该引用无权）。
    flow.grant_citation(shared, ["press"])
    flow.grant_citation(second, ["press"])
    flow.grant_citation(guest_link, ["guests"])
    flow.pull(press)
    flow.pull(guests)
    material_a = press.material({"story": "route-a", "asset": "route-map"})
    assertion("三号安检门" in material_a["content"], "共享资料版本内容不符")
    guest_state = guests.citations({"story": "route-b"})["items"][0]["state"]
    assertion(guest_state == "denied", "来宾站应看到已发布但无权：%s" % guest_state)
    try:
        guests.material({"story": "route-b", "asset": "route-map"})
    except Problem as error:
        assertion(error.code == "material_denied", "无权导出应被拒绝：%s" % error.code)
    else:
        raise RuntimeError("无权站竟导出了资料")
    guest_material = guests.material({"story": "guest-route", "asset": "route-map"})
    assertion("三号安检门" in guest_material["content"], "来宾自有引用的资料未到达")
    # 局部撤下：只取消 route-b 的引用资格；route-a 仍有权使用同一原版本。
    flow.revoke_citation(second, "乙组引用资格取消")
    flow.pull(press)
    flow.pull(guests)
    kept = press.material({"story": "route-a", "asset": "route-map"})
    assertion(kept["version"] == 1 and "三号安检门" in kept["content"], "另一条简报的原版本引用被连带破坏")
    revoked_items = press.citations({"story": "route-b"})["items"]
    assertion(revoked_items[0]["state"] == "revoked", "取消资格后状态应为失效：%r" % revoked_items)
    try:
        press.material({"story": "route-b", "asset": "route-map"})
    except Problem as error:
        assertion(error.code == "material_revoked", "失权简报不得凭本机副本导出：%s" % error.code)
    else:
        raise RuntimeError("已取消引用仍可导出资料")
    # 签收证据应能说明正文与具体资料版本、用途。
    evidence = flow.ask("auditor", "desk-delivery", {"story": "route-b", "desk": press.code})
    ref_events = [item for item in evidence["items"] if item["kind"] == "ref-show"]
    assertion(ref_events and ref_events[0]["reference"]["version"] == 1
              and ref_events[0]["confirmed_payload"]["manifest"], "签收未记录资料版本与用途")
    assertion(flow.hub.check()["ok"] and press.check()["ok"] and guests.check()["ok"],
              "资料场景后账本核验失败")
    return {"waiting_before_grant": waiting, "shared_version": "route-map@1",
            "guest_denied": guest_state, "partial_revocation": "route-b",
            "kept_reference": "route-a", "press_revoked_state": revoked_items[0]["state"]}


def demo():
    with TemporaryDirectory(prefix="pressmesh-demo-") as name:
        flow = Session(name, int(time.time()))
        media = flow.add("media-room", "press")
        guests = flow.add("guest-room", "guests")
        result = scenario(flow, media, guests)
        result["field_materials"] = material_scenario(flow, media, guests)
        return result

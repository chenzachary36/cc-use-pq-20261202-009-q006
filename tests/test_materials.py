"""独立资料版本引用、按引用授权与三态站点边界的端到端核验。

覆盖任务要求的合成检验：分开到达、共享版本、局部撤下相遇，
以及正常阅读、命令行与文件交接（courier）两条出口的限制。
"""

import json
import subprocess
import sys
import time
from pathlib import Path

from pressmesh import courier, files

from support import RelayCase


class MaterialReferenceTests(RelayCase):
    def setUp(self):
        super().setUp()
        self.flow.setup(self.press, self.guests)

    # -- 本模块专用的合成资料办理辅助（不依赖对共享 support 的扩展） --------

    def asset(self, code="route-map", content="合成资料：沿东侧步道经三号安检门的采访动线图注。", **kw):
        return self.flow.asset(code, content, **kw)

    def ref(self, asset="route-map", version=1, use="采访动线用途"):
        return {"asset": asset, "version": version, "use": use}

    def cite(self, story, asset="route-map", version=1, use="采访动线用途", revision=1):
        return self.flow.cite(story, asset, version, use, revision)

    def briefing(self, story, references=(), audience=("press",), body="简报正文", **changes):
        value = self.raw_draft(story, body=body, audiences=list(audience),
                               references=list(references), **changes)
        self.flow.ask("editor", "draft", value)
        return self.flow.ask("reviewer", "review",
                             {"story": story, "revision": changes.get("base", 0) + 1, "accept": True})

    def grant(self, citation, audiences=("press",), **window):
        return self.flow.grant_citation(citation, audiences, **window)

    def revoke_citation(self, citation, reason="该条简报的引用资格取消"):
        return self.flow.revoke_citation(citation, reason)

    def material(self, story="briefing", asset="route-map", edge=None, **selector):
        return (edge or self.press).material({"story": story, "asset": asset, **selector})

    def citations(self, edge=None, **raw):
        return (edge or self.press).citations(raw)

    # -- 资料版本的独立批准 -------------------------------------------------

    def test_asset_versions_are_independently_reviewed_and_pinned(self):
        self.asset("route-map", "资料第一版：旧动线", title="动线图注")
        with self.error("forbidden"):
            self.flow.ask("editor", "asset-review",
                          {"asset": "route-map", "revision": 1, "accept": True})
        second = self.asset("route-map", "资料第二版：新动线", base=1)
        self.assertEqual(second["revision"], 2)
        old = self.flow.ask("auditor", "view-asset", {"asset": "route-map", "during": 1})
        new = self.flow.ask("auditor", "view-asset", {"asset": "route-map", "during": 2})
        self.assertEqual(old["revision"]["content"], "资料第一版：旧动线")
        self.assertEqual(new["revision"]["content"], "资料第二版：新动线")
        listing = self.flow.ask("editor", "list-assets", {})
        self.assertEqual([item["code"] for item in listing["items"]], ["route-map"])
        self.assertEqual(listing["items"][0]["live"], 2)
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_unknown_reference_target_and_duplicate_reference_are_rejected(self):
        value = self.raw_draft("bad-ref", references=[{"asset": "ghost", "version": 1, "use": "X"}])
        with self.error("citation_missing"):
            self.flow.ask("editor", "draft", value)
        self.asset("route-map")
        value = self.raw_draft("dup-ref", references=[
            {"asset": "route-map", "version": 1, "use": "同用途"},
            {"asset": "route-map", "version": 1, "use": "同用途"},
        ])
        with self.error("fields"):
            self.flow.ask("editor", "draft", value)
        with self.error("forbidden"):
            self.flow.ask("editor", "grant-citation", {
                "story": "briefing", "revision": 1, "asset": "route-map",
                "version": 1, "use": "x", "audiences": ["press"]})
        with self.error("citation_missing"):
            self.grant(self.cite("never", use="不存在"), ["press"])

    # -- 三态：等待领取 / 已发布但无权 / 之前能用现在失效 --------------------

    def test_body_readable_while_material_waiting(self):
        self.asset("route-map", "三号安检门动线")
        ref = self.ref(use="动线图注用途")
        citation = self.cite("route-a", use="动线图注用途")
        self.briefing("route-a", references=[ref])
        self.flow.pull(self.press)
        body = self.read("route-a")
        self.assertEqual(body["body"], "简报正文")
        self.assertEqual(body["refs"], [ref])
        with self.error("material_waiting"):
            self.material("route-a")
        listing = self.citations(story="route-a")
        self.assertEqual(listing["summary"], {"ready": 0, "waiting": 1, "denied": 0, "revoked": 0})
        self.assertEqual(listing["items"][0]["state"], "waiting")
        diagnosis = self.press.diagnose({})
        self.assertEqual(diagnosis["citations"]["summary"]["waiting"], 1)
        self.assertEqual(diagnosis["read_reason"], "current")

    def test_grant_arrives_separately_and_signoff_names_body_version_use(self):
        marker = "MARKER-三号安检门-77"
        self.asset("route-map", marker)
        ref = self.ref(use="路线说明用途")
        citation = self.cite("route-a", use="路线说明用途")
        self.briefing("route-a", body="甲组正文", references=[ref])
        self.flow.pull(self.press)
        self.assertEqual(self.citations(story="route-a")["items"][0]["state"], "waiting")
        self.grant(citation, ["press"])
        # 正文批次与资料批次分开领取：这次只取新到的引用事件。
        offered = self.flow.hub.send(self.press.request())
        ack = self.press.apply(offered)
        confirmed = self.flow.hub.confirm(ack)
        self.assertTrue(confirmed["advanced"])
        material = self.material("route-a")
        self.assertIn(marker, material["content"])
        self.assertEqual((material["asset"], material["version"], material["use"]),
                         ("route-map", 1, "路线说明用途"))
        self.assertEqual(self.citations(story="route-a")["summary"]["ready"], 1)
        evidence = self.desk_evidence("route-a")
        body_events = [item for item in evidence["items"] if item["kind"] == "show"]
        ref_events = [item for item in evidence["items"] if item["kind"] == "ref-show"]
        self.assertTrue(body_events and body_events[0]["confirmed_payload"]["manifest"])
        manifest = ref_events[0]["confirmed_payload"]["manifest"]
        self.assertEqual(manifest["kind"], "asset")
        self.assertEqual((manifest["asset"], manifest["version"], manifest["use"]),
                         ("route-map", 1, "路线说明用途"))
        self.assertTrue(self.press.check()["ok"])
        self.assertTrue(self.flow.hub.check()["ok"])
        exported = self.flow.ask("auditor", "export-receipts", {"desk": self.press.code})
        self.assertTrue(self.flow.hub.verify(exported)["valid"])

    def test_audience_scoped_grant_leaves_other_station_denied_but_body_open(self):
        self.asset("route-map", "共享图注内容")
        ref = self.ref(use="联合采访用途")
        citation = self.cite("joint", use="联合采访用途")
        self.briefing("joint", references=[ref], audience=("press", "guests"), body="联合简报正文")
        self.flow.pull(self.press)
        self.flow.pull(self.guests)
        self.grant(citation, ["press"])
        self.flow.pull(self.press)
        self.flow.pull(self.guests)
        self.assertIn("共享图注内容", self.material("joint")["content"])
        guest_items = self.citations(edge=self.guests, story="joint")["items"]
        self.assertEqual(guest_items[0]["state"], "denied")
        self.assertEqual(guest_items[0]["reason"], "audience")
        with self.error("material_denied"):
            self.material("joint", edge=self.guests)
        # 正文权不受资料授权影响。
        self.assertEqual(self.read("joint", edge=self.guests)["body"], "联合简报正文")
        self.assertEqual(self.guests.diagnose({})["citations"]["summary"]["denied"], 1)

    # -- 共享版本与局部撤下 -------------------------------------------------

    def test_shared_version_partial_revocation_keeps_other_briefing_and_blocks_copy(self):
        self.asset("route-map", "SHARED-MAP-CONTENT-9")
        keep_ref = self.ref(use="保留用途")
        drop_ref = self.ref(use="取消用途")
        keep_cite = self.cite("keep-note", use="保留用途")
        drop_cite = self.cite("drop-note", use="取消用途")
        self.briefing("keep-note", references=[keep_ref], body="保留简报")
        self.briefing("drop-note", references=[drop_ref], body="取消简报")
        self.flow.pull(self.press)
        self.grant(keep_cite, ["press"])
        self.grant(drop_cite, ["press"])
        self.flow.pull(self.press)
        kept = self.material("keep-note")
        dropped = self.material("drop-note")
        self.assertIn("SHARED-MAP-CONTENT-9", kept["content"])
        self.assertIn("SHARED-MAP-CONTENT-9", dropped["content"])
        # 本机确实留有两条引用各自的资料副本。
        with self.press.store.transaction() as db:
            rows = db.execute("SELECT story,state,content FROM cite_shelf ORDER BY story").fetchall()
            self.assertEqual([r["story"] for r in rows], ["drop-note", "keep-note"])
            self.assertTrue(all("SHARED-MAP-CONTENT-9" in (r["content"] or "") for r in rows))
        # 只取消 drop-note 这一条简报的引用资格。
        self.revoke_citation(drop_cite)
        self.flow.pull(self.press)
        # 资料许可先结束不再连带抹掉简报正文：失权简报的纯正文仍可查阅。
        self.assertEqual(self.read("drop-note")["body"], "取消简报")
        # 仍有权的另一份简报保留原版本与正确用途。
        still = self.material("keep-note")
        self.assertEqual(still["version"], 1)
        self.assertEqual(still["use"], "保留用途")
        self.assertIn("SHARED-MAP-CONTENT-9", still["content"])
        # 失权链接即使本机有同一资料副本也不能导出。
        with self.error("material_revoked"):
            self.material("drop-note")
        drop_state = self.citations(story="drop-note")["items"][0]
        self.assertEqual(drop_state["state"], "revoked")
        keep_state = self.citations(story="keep-note")["items"][0]
        self.assertEqual(keep_state["state"], "ready")
        with self.press.store.transaction() as db:
            row = db.execute("SELECT state,content FROM cite_shelf WHERE story='drop-note'").fetchone()
            self.assertEqual(row["state"], "revoked")
            self.assertIn("SHARED-MAP-CONTENT-9", row["content"])
        evidence = self.desk_evidence("drop-note")
        kinds = [(item["kind"], item["reference"]["use"]) for item in evidence["items"]
                 if item["kind"].startswith("ref-")]
        self.assertIn(("ref-show", "取消用途"), kinds)
        self.assertIn(("ref-hide", "取消用途"), kinds)
        self.assertTrue(self.press.check()["ok"])
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_new_material_version_replacement_keeps_pinned_old_reference(self):
        self.asset("route-map", "V1-OLD-ROUTE-CODE")
        old_ref = self.ref(version=1, use="旧动线用途")
        old_cite = self.cite("old-brief", version=1, use="旧动线用途")
        self.briefing("old-brief", references=[old_ref])
        self.flow.pull(self.press)
        self.grant(old_cite, ["press"])
        self.flow.pull(self.press)
        self.assertIn("V1-OLD-ROUTE-CODE", self.material("old-brief")["content"])
        # 资料出新版本；另一条简报引用新版本。
        self.asset("route-map", "V2-NEW-ROUTE-CODE", base=1)
        new_ref = self.ref(version=2, use="新动线用途")
        new_cite = self.cite("new-brief", version=2, use="新动线用途")
        self.briefing("new-brief", references=[new_ref])
        self.flow.pull(self.press)
        self.grant(new_cite, ["press"])
        self.flow.pull(self.press)
        old = self.material("old-brief")
        new = self.material("new-brief")
        self.assertEqual((old["version"], old["use"]), (1, "旧动线用途"))
        self.assertIn("V1-OLD-ROUTE-CODE", old["content"])
        self.assertEqual((new["version"], new["use"]), (2, "新动线用途"))
        self.assertIn("V2-NEW-ROUTE-CODE", new["content"])
        state = self.flow.ask("reviewer", "citation-state",
                               {"story": "old-brief", "desk": self.press.code})
        ref = state["references"][0]
        self.assertEqual((ref["asset"], ref["version"]), ("route-map", 1))
        self.assertEqual(ref["desk_state"], "active")
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(self.press.check()["ok"])

    def test_revoked_citation_can_be_reauthorised_through_new_operation(self):
        self.asset("route-map", "重授权资料")
        ref = self.ref(use="反复办理用途")
        citation = self.cite("repeat-brief", use="反复办理用途")
        self.briefing("repeat-brief", references=[ref])
        self.flow.pull(self.press)
        self.grant(citation, ["press"])
        self.flow.pull(self.press)
        self.assertEqual(self.material("repeat-brief")["state"], "ready")
        self.revoke_citation(citation)
        self.flow.pull(self.press)
        with self.error("material_revoked"):
            self.material("repeat-brief")
        # 同一引用坐标重新发放（新的办理号），站点恢复领取。
        self.grant(citation, ["press"])
        self.flow.pull(self.press)
        self.assertEqual(self.material("repeat-brief")["state"], "ready")
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(self.press.check()["ok"])

    # -- 文件交接（courier）同样受引用权限限制 -----------------------------

    def test_courier_handoff_carries_material_and_enforces_revocation(self):
        self.asset("route-map", "COURIER-MAP-CONTENT")
        ref = self.ref(use="交接用途")
        citation = self.cite("courier-brief", use="交接用途")
        self.briefing("courier-brief", references=[ref])
        self.grant(citation, ["press"])
        folder = self.directory / "courier-mat"
        folder.mkdir(mode=0o700)
        ticket = "mat-ok"
        prepared = courier.edge_prepare(self.press, folder, ticket, 18)
        self.assertEqual(prepared["state"], "prepared")
        self.assertEqual(courier.hub_dispatch(self.flow.hub, folder, ticket)["state"], "prepared")
        accepted = courier.edge_accept(self.press, folder, ticket)
        self.assertEqual(accepted["through"], 2)
        self.assertTrue(courier.hub_accept(self.flow.hub, folder, ticket)["advanced"])
        self.assertIn("COURIER-MAP-CONTENT", self.material("courier-brief")["content"])
        # 局部撤下后用新交接号办理，失权链接导出被拒。
        self.revoke_citation(citation)
        ticket2 = "mat-off"
        courier.edge_prepare(self.press, folder, ticket2, 18)
        courier.hub_dispatch(self.flow.hub, folder, ticket2)
        courier.edge_accept(self.press, folder, ticket2)
        courier.hub_accept(self.flow.hub, folder, ticket2)
        with self.error("material_revoked"):
            self.material("courier-brief")
        self.assertTrue(self.press.check()["ok"])
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_courier_dispatch_redacts_undelivered_reference_after_revocation(self):
        self.asset("route-map", "LATE-COURIER-CONTENT")
        ref = self.ref(use="迟到交接用途")
        citation = self.cite("late-brief", use="迟到交接用途")
        self.briefing("late-brief", references=[ref])
        self.grant(citation, ["press"])
        # 授权后立即取消，站点从未领取过资料。
        self.revoke_citation(citation)
        folder = self.directory / "late-courier"
        folder.mkdir(mode=0o700)
        ticket = "late"
        courier.edge_prepare(self.press, folder, ticket, 18)
        courier.hub_dispatch(self.flow.hub, folder, ticket)
        dispatched = files.load(folder / (ticket + ".dispatch.local.json"))["message"]
        frames = dispatched["value"]["frames"]
        kinds = [(f["link"]["sequence"], f["item"]["kind"] if f["item"] else None) for f in frames]
        self.assertIn((2, None), kinds)  # 已失权的 ref-show 只剩链路承诺占位
        self.assertIn((3, "ref-hide"), kinds)
        courier.edge_accept(self.press, folder, ticket)
        courier.hub_accept(self.flow.hub, folder, ticket)
        self.assertEqual(self.citations(story="late-brief")["items"][0]["state"], "revoked")
        with self.error("material_revoked"):
            self.material("late-brief")
        self.assertTrue(self.press.check()["ok"])
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_subscription_withdrawal_closes_reference_and_resubscribe_restores(self):
        self.asset("route-map", "SUB-CYCLE-CONTENT")
        ref = self.ref(use="订阅周期用途")
        citation = self.cite("sub-brief", use="订阅周期用途")
        self.briefing("sub-brief", references=[ref])
        self.flow.pull(self.press)
        self.grant(citation, ["press"])
        self.flow.pull(self.press)
        self.assertEqual(self.material("sub-brief")["state"], "ready")
        self.flow.ask("reviewer", "unsubscribe",
                      {"desk": self.press.code, "session": "field-visit", "reason": "分站暂停采访"})
        self.flow.pull(self.press)
        with self.error("not_visible"):
            self.read("sub-brief")
        with self.press.store.transaction() as db:
            row = db.execute("SELECT state,reason FROM cite_shelf WHERE story='sub-brief'").fetchone()
            self.assertEqual(row["state"], "revoked")
            self.assertEqual(row["reason"], "body_unavailable")
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(self.press.check()["ok"])
        # 重新订阅后同一简报链接恢复，引用授权仍有效，资料随新批次重新到达。
        self.subscribe(ends=self.clock.now + 600)
        self.flow.pull(self.press)
        self.assertEqual(self.read("sub-brief")["body"], "简报正文")
        self.assertEqual(self.material("sub-brief")["state"], "ready")
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(self.press.check()["ok"])

    # -- 命令行全流程（签名办理 + edge 导出） -------------------------------

    def test_cli_signed_workflow_delivers_reference_and_exports_file(self):
        root = Path(__file__).resolve().parents[1]
        d = self.directory / "cli"
        d.mkdir()
        hub_db, hub_key = d / "hub.sqlite", d / "hub.key"
        edge_db, desk_cfg = d / "edge.sqlite", d / "desk.json"
        editor_cfg, reviewer_cfg = d / "editor.json", d / "reviewer.json"

        def run(*args):
            result = subprocess.run([sys.executable, "-m", "pressmesh", *args], cwd=root,
                                    capture_output=True, text=True, encoding="utf-8")
            if result.returncode != 0:
                raise AssertionError("命令失败: %s\nSTDOUT:%s\nSTDERR:%s" % (args, result.stdout, result.stderr))
            return json.loads(result.stdout) if result.stdout.strip() else {}

        def write_json(name, value, mode=0o600):
            path = d / name
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False)
            path.chmod(mode)
            return path

        run("init", "hub", hub_db)
        run("new-secret", hub_key)
        run("new-config", "actor", "editor", editor_cfg)
        run("new-config", "actor", "reviewer", reviewer_cfg)
        run("new-config", "desk", "cli-press", desk_cfg, "--epoch", "1")
        editor = json.loads(editor_cfg.read_text(encoding="utf-8"))
        reviewer = json.loads(reviewer_cfg.read_text(encoding="utf-8"))
        desk = json.loads(desk_cfg.read_text(encoding="utf-8"))
        run("hub", "--db", hub_db, "--key", hub_key, "add-actor",
            write_json("add-editor.json", {"actor": "editor", "role": "editor", "material": editor["material"]}))
        run("hub", "--db", hub_db, "--key", hub_key, "add-actor",
            write_json("add-reviewer.json", {"actor": "reviewer", "role": "reviewer", "material": reviewer["material"]}))
        run("hub", "--db", hub_db, "--key", hub_key, "add-desk",
            write_json("add-desk.json", {"desk": "cli-press", "label": "CLI记者站", "audience": "press",
                                         "material": desk["material"]}))
        soon = int(time.time()) + 2

        def signed(role_cfg, action, request, body_name, body):
            body_path = write_json(body_name, body)
            signed_path = d / (request + ".signed.json")
            run("sign", role_cfg, action, request, body_path, signed_path)
            return signed_path

        session_body = {"session": "field-visit", "title": "CLI合成场次"}
        run("hub", "--db", hub_db, "--key", hub_key, "operate",
            signed(editor_cfg, "create-session", "req-session", "session.json", session_body))
        sub_body = {"desk": "cli-press", "session": "field-visit", "starts": soon, "ends": soon + 900}
        run("hub", "--db", hub_db, "--key", hub_key, "operate",
            signed(reviewer_cfg, "subscribe", "req-sub", "sub.json", sub_body))
        asset_body = {"asset": "cli-map", "title": "CLI图注",
                      "content": "CLI合成资料：三号门动线标记 CLI-MAP-OK", "embargo": soon}
        run("hub", "--db", hub_db, "--key", hub_key, "operate",
            signed(editor_cfg, "asset-draft", "req-asset-draft", "asset.json", asset_body))
        run("hub", "--db", hub_db, "--key", hub_key, "operate",
            signed(reviewer_cfg, "asset-review", "req-asset-review", "asset-review.json",
                   {"asset": "cli-map", "revision": 1, "accept": True}))
        brief_body = {"story": "cli-brief", "session": "field-visit", "title": "CLI简报",
                      "body": "CLI纯正文稿", "audiences": ["press"], "embargo": soon,
                      "references": [{"asset": "cli-map", "version": 1, "use": "CLI用途"}]}
        run("hub", "--db", hub_db, "--key", hub_key, "operate",
            signed(editor_cfg, "draft", "req-brief-draft", "brief.json", brief_body))
        run("hub", "--db", hub_db, "--key", hub_key, "operate",
            signed(reviewer_cfg, "review", "req-brief-review", "brief-review.json",
                   {"story": "cli-brief", "revision": 1, "accept": True}))
        grant_body = {"story": "cli-brief", "revision": 1, "asset": "cli-map", "version": 1,
                      "use": "CLI用途", "audiences": ["press"]}
        run("hub", "--db", hub_db, "--key", hub_key, "operate",
            signed(reviewer_cfg, "grant-citation", "req-grant", "grant.json", grant_body))
        # 等过定时刊发时刻，再用现有 refresh 流程激活简报与资料版本并投影引用。
        time.sleep(3)
        refreshed = run("hub", "--db", hub_db, "--key", hub_key, "refresh")
        self.assertGreaterEqual(refreshed.get("revisions", 0) + refreshed.get("assets", 0), 2)
        run("init", "edge", edge_db)
        pull_file, dispatch_file, ack_file = d / "pull.json", d / "dispatch.json", d / "ack.json"
        run("edge", "--db", edge_db, "--config", desk_cfg, "request", pull_file)
        run("hub", "--db", hub_db, "--key", hub_key, "dispatch", pull_file, "--output", dispatch_file)
        run("edge", "--db", edge_db, "--config", desk_cfg, "apply", dispatch_file, ack_file)
        confirmed = run("hub", "--db", hub_db, "--key", hub_key, "confirm", ack_file)
        self.assertGreaterEqual(confirmed["through"], 2)
        body_out = d / "body.out.json"
        run("edge", "--db", edge_db, "--config", desk_cfg, "read", "cli-brief", body_out)
        body_record = json.loads(body_out.read_text(encoding="utf-8"))
        self.assertEqual(body_record["body"], "CLI纯正文稿")
        self.assertEqual(body_record["refs"][0]["use"], "CLI用途")
        citations = run("edge", "--db", edge_db, "--config", desk_cfg, "citations", "--story", "cli-brief")
        self.assertEqual(citations["summary"]["ready"], 1)
        material_out = d / "material.out.json"
        run("edge", "--db", edge_db, "--config", desk_cfg, "asset", "cli-brief", "cli-map",
            material_out, "--version", "1", "--use", "CLI用途")
        material_record = json.loads(material_out.read_text(encoding="utf-8"))
        self.assertIn("CLI-MAP-OK", material_record["content"])
        self.assertEqual(material_record["use"], "CLI用途")
        inspect = run("edge", "--db", edge_db, "--config", desk_cfg, "inspect")
        self.assertTrue(inspect["ok"])

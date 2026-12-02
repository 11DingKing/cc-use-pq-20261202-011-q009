from concurrent.futures import ThreadPoolExecutor

from jointgate.execution import models, worker
from jointgate.values import Refusal

from support import Case


class ParkCase(Case):
    def setUp(self):
        super().setUp()
        self.gate.local("add-org", {"org": "campus", "label": "第二合成园区"})
        self.gate.local("add-org", {"org": "mill", "label": "第二合作企业"})
        self.trial.add("campus-keeper", "campus", "steward")
        self.trial.add("mill-pilot", "mill", "partner")
        self.gate.local("add-bench", {"bench": "sample-two", "org": "campus", "adapter": "sample-cell",
                                      "title": "二园区试验台", "parallel": 2})
        self.trial.add_worker("park-worker-1", "campus", ["sample-two"])
        self.trial.add_worker("park-worker-2", "campus", ["sample-two"])

    def prepare_campus(self, grant="campus-trial", quota=4):
        now = self.now
        self.call("open-window", {"window": "campus-morning", "bench": "sample-two", "starts": now,
                  "ends": now + 300, "operations": ["read-sensors", "compare-batch"], "quota": 6},
                  actor="campus-keeper")
        self.call("request-grant", {"grant": grant, "window": "campus-morning", "operation": "read-sensors",
                  "starts": now, "ends": now + 200, "quota": quota, "purpose": "跨园区采样"},
                  actor="mill-pilot")
        self.call("review-grant", {"grant": grant, "approved": True, "note": "资源方同意"},
                  actor="campus-keeper")
        self.call("review-grant", {"grant": grant, "approved": True, "note": "安全方同意"},
                  actor="reviewer")
        return self.call("issue-ticket", {"grant": grant}, actor="mill-pilot")

    def reserve(self, ticket, call, args=None):
        args = args or {"channels": ["temperature"], "samples": 3}
        return self.call("reserve-job", {"capability": ticket, "call": call, "args": args},
                         actor="mill-pilot")

    def wcall(self, who, action, body=None, reference=None):
        return self.trial.worker_call(who, action, body or {}, reference)

    def finish(self, who, claim):
        output = models.evaluate(claim["adapter"], claim["operation"], claim["args"])
        return self.wcall(who, "worker-complete",
                          {"job": claim["job"], "generation": claim["generation"],
                           "fence": claim["fence"], "result": output})

    def inspect_ok(self):
        self.assertTrue(self.gate.local("inspect", {})["ok"])


class EntrustedWorkers(ParkCase):
    def test_worker_claims_over_mtls_within_registered_scope_and_submits_result(self):
        ticket = self.prepare_campus()
        job = self.reserve(ticket, "campus-1")
        claim = self.wcall("park-worker-1", "worker-claim")["claim"]
        self.assertEqual((claim["job"], claim["worker"], claim["generation"]),
                         (job["number"], "park-worker-1", 1))
        self.assertEqual(set(claim), {"job", "generation", "worker", "fence", "claim_until",
                                      "adapter", "operation", "args"})
        done = self.finish("park-worker-1", claim)
        self.assertEqual(done, {"job": job["number"], "state": "done",
                                "result_hash": done["result_hash"]})
        data = self.call("job-result", {"job": job["number"]}, actor="mill-pilot")
        self.assertEqual(data["data"]["output"]["series"][0]["samples"], [231, 235, 234])
        self.inspect_ok()

    def test_worker_cannot_browse_other_benches_or_use_business_actions(self):
        ticket = self.prepare_campus()
        self.reserve(ticket, "campus-x")
        # lab 园区另有工作，campus 工作器领取时看不到。
        local_ticket = self.prepare()
        other = self.trial.reserve(local_ticket, "lab-x")
        claim = self.wcall("park-worker-1", "worker-claim")["claim"]
        self.assertNotEqual(claim["job"], other["number"])
        for action, body in (("windows", {}), ("grants", {}), ("job-state", {"job": other["number"]}),
                             ("job-list", {}), ("issue-ticket", {"grant": "trial-one"}),
                             ("reserve-job", {}), ("alerts", {})):
            with self.rejected("role"):
                self.wcall("park-worker-1", action, body)
        # 工单号不能用来查别的联调台。
        with self.rejected("role"):
            self.wcall("park-worker-1", "job-state", {"job": claim["job"]})
        self.inspect_ok()

    def test_unregistered_certificate_is_rejected_at_admission(self):
        details = self.trial.certificates.issue("stranger-worker")
        self.trial.people["stranger-worker"] = details
        with self.rejected("identity"):
            self.trial.worker_call("stranger-worker", "worker-claim", {})
        self.inspect_ok()

    def test_only_current_fence_holder_can_report_and_complete(self):
        ticket = self.prepare_campus()
        number = self.reserve(ticket, "handoff")["number"]
        first = self.wcall("park-worker-1", "worker-claim")["claim"]
        yielded = self.wcall("park-worker-1", "worker-release",
                             {"job": first["job"], "generation": first["generation"], "fence": first["fence"]})
        self.assertEqual(yielded["state"], "reserved")
        second = self.wcall("park-worker-2", "worker-claim")["claim"]
        self.assertEqual((second["job"], second["generation"], second["worker"]),
                         (number, 2, "park-worker-2"))
        # 旧围栏既不能报完成也不能再释放。
        with self.rejected("claim_stale"):
            self.finish("park-worker-1", first)
        with self.rejected("claim_stale"):
            self.wcall("park-worker-1", "worker-release",
                       {"job": first["job"], "generation": first["generation"], "fence": first["fence"]})
        # 正身也不能用别人的围栏。
        with self.rejected("claim_stale"):
            self.wcall("park-worker-1", "worker-complete",
                       {"job": second["job"], "generation": second["generation"],
                        "fence": second["fence"], "result": {"made-up": True}})
        # 伪造结果同样拒收。
        with self.rejected("result"):
            self.wcall("park-worker-2", "worker-complete",
                       {"job": second["job"], "generation": second["generation"],
                        "fence": second["fence"], "result": {"made-up": True}})
        self.finish("park-worker-2", second)
        trace = self.gate.local("trace-job", {"job": number})
        self.assertEqual([row["worker"] for row in trace["attempts"]],
                         ["park-worker-1", "park-worker-2"])
        self.assertEqual([row["outcome"] for row in trace["attempts"]], ["worker_yield", "done"])
        self.assertTrue(all(row["kind"] == "entrusted" for row in trace["attempts"]))
        self.inspect_ok()

    def test_revoked_worker_requeues_and_late_report_cannot_take_successors_slot(self):
        ticket = self.prepare_campus()
        number = self.reserve(ticket, "revoke-me")["number"]
        old = self.wcall("park-worker-1", "worker-claim")["claim"]
        result = self.gate.local("stop-worker", {"worker": "park-worker-1", "reason": "园区撤权"})
        self.assertEqual(result, {"worker": "park-worker-1", "changed": True, "held": 1})
        # 证书即刻失效，旧工作器的晚到报告在接入层即被拒绝。
        with self.rejected("identity"):
            self.finish("park-worker-1", old)
        with self.rejected("identity"):
            self.wcall("park-worker-1", "worker-claim")
        # 原授权仍有效，另一合格工作器接续，代次增加但任务号不变。
        new = self.wcall("park-worker-2", "worker-claim")["claim"]
        self.assertEqual((new["job"], new["generation"]), (number, 2))
        self.finish("park-worker-2", new)
        self.assertEqual(self.call("job-state", {"job": number}, actor="mill-pilot")["state"], "done")
        trace = self.gate.local("trace-job", {"job": number})
        self.assertEqual([row["outcome"] for row in trace["attempts"]], ["worker_revoked", "done"])
        self.assertEqual([row["worker"] for row in trace["attempts"]],
                         ["park-worker-1", "park-worker-2"])
        # 撤权留痕与登记状态可查。
        page = self.gate.local("worker-list", {"org": "campus", "state": "closed"})
        self.assertEqual([item["code"] for item in page["items"]], ["park-worker-1"])
        self.assertFalse(page["items"][0]["active"])
        self.inspect_ok()

    def test_revocation_on_final_generation_fails_job_and_opens_alert(self):
        ticket = self.prepare_campus(quota=1)
        number = self.reserve(ticket, "final-gen")["number"]
        for generation in range(1, 4):
            claim = self.wcall("park-worker-1", "worker-claim")["claim"]
            self.assertEqual(claim["generation"], generation)
            if generation < 3:
                self.advance(16)
                self.gate.local("sweep", {})
        result = self.gate.local("stop-worker", {"worker": "park-worker-1", "reason": "末代次撤权"})
        self.assertEqual(result["held"], 1)
        slot = self.call("job-state", {"job": number}, actor="mill-pilot")
        self.assertEqual((slot["state"], slot["failure"]), ("failed", "worker_revoked"))
        self.assertIsNone(self.wcall("park-worker-2", "worker-claim")["claim"])
        trace = self.gate.local("trace-job", {"job": number})
        self.assertEqual([row["outcome"] for row in trace["attempts"]],
                         ["claim_expired", "claim_expired", "worker_revoked"])
        alert = self.call("alerts", {}, actor="reviewer")["items"][0]
        self.assertEqual(alert["job"], number)
        self.inspect_ok()

    def test_dead_cooperation_terminates_work_and_workers_cannot_claim_it(self):
        ticket = self.prepare_campus()
        running = self.reserve(ticket, "stop-1")
        queued = self.reserve(ticket, "stop-2")
        claim = self.wcall("park-worker-1", "worker-claim")["claim"]
        self.assertEqual(claim["job"], running["number"])
        self.call("stop-grant", {"grant": "campus-trial", "reason": "合作终止"}, actor="campus-keeper")
        self.assertIsNone(self.wcall("park-worker-2", "worker-claim")["claim"])
        for number in (running["number"], queued["number"]):
            self.assertIn(self.call("job-state", {"job": number}, actor="mill-pilot")["state"],
                          ("stopped", "expired"))
        # 已撤围栏的完成不能复活工作。
        with self.rejected("claim_stale"):
            self.finish("park-worker-1", claim)
        self.inspect_ok()

    def test_scope_change_controls_future_claims_but_keeps_held_work(self):
        ticket = self.prepare_campus()
        self.reserve(ticket, "scope-1")
        claim = self.wcall("park-worker-1", "worker-claim")["claim"]
        self.gate.local("set-worker-scope", {"worker": "park-worker-2", "benches": [], "reason": "暂停接单"})
        self.assertIsNone(self.wcall("park-worker-2", "worker-claim")["claim"])
        # 已持围栏的工作器不受范围变更影响，可正常交结果。
        self.finish("park-worker-1", claim)
        self.reserve(ticket, "scope-2")
        self.assertIsNone(self.wcall("park-worker-2", "worker-claim")["claim"])
        self.gate.local("set-worker-scope", {"worker": "park-worker-2",
                                             "benches": ["sample-two"], "reason": "恢复接单"})
        again = self.wcall("park-worker-2", "worker-claim")["claim"]
        self.assertIsNotNone(again)
        self.finish("park-worker-2", again)
        page = self.gate.local("worker-list", {})
        target = next(item for item in page["items"] if item["code"] == "park-worker-2")
        self.assertEqual(target["benches"], ["sample-two"])
        self.inspect_ok()

    def test_two_parks_claim_concurrently_without_seeing_each_others_queue(self):
        self.gate.local("add-org", {"org": "harbor", "label": "第三合成园区"})
        self.trial.add("harbor-keeper", "harbor", "steward")
        self.gate.local("add-bench", {"bench": "sample-three", "org": "harbor", "adapter": "sample-cell",
                                      "title": "三园区试验台", "parallel": 1})
        self.trial.add_worker("harbor-worker", "harbor", ["sample-three"])
        first_ticket = self.prepare_campus()
        now = self.now
        self.call("open-window", {"window": "harbor-morning", "bench": "sample-three", "starts": now,
                  "ends": now + 300, "operations": ["read-sensors"], "quota": 3}, actor="harbor-keeper")
        self.call("request-grant", {"grant": "harbor-trial", "window": "harbor-morning",
                  "operation": "read-sensors", "starts": now, "ends": now + 200,
                  "quota": 2, "purpose": "三园区采样"}, actor="mill-pilot")
        self.call("review-grant", {"grant": "harbor-trial", "approved": True, "note": "资源方"},
                  actor="harbor-keeper")
        self.call("review-grant", {"grant": "harbor-trial", "approved": True, "note": "安全方"},
                  actor="reviewer")
        harbor_ticket = self.call("issue-ticket", {"grant": "harbor-trial"}, actor="mill-pilot")
        campus_job = self.reserve(first_ticket, "parallel-campus")
        harbor_job = self.call("reserve-job",
                               {"capability": harbor_ticket, "call": "parallel-harbor",
                                "args": {"channels": ["voltage"], "samples": 2}}, actor="mill-pilot")

        def grab(who):
            try:
                claim = self.trial.worker_call(who, "worker-claim", {})["claim"]
                return claim["job"] if claim else None
            except Refusal as error:
                return error.code
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(grab, ["park-worker-1", "park-worker-2", "harbor-worker",
                                           "park-worker-1"]))
        self.assertIn(campus_job["number"], results)
        self.assertEqual(results[2], harbor_job["number"])
        # 每项工作只被一个围栏领取；两个园区工作器都看不到对方的队列。
        self.assertEqual(results.count(harbor_job["number"]), 1)
        self.assertTrue(all(pick in (campus_job["number"], None) for pick in results[:2]))
        self.inspect_ok()

    def test_replay_retry_returns_same_claim_without_a_new_generation(self):
        ticket = self.prepare_campus()
        number = self.reserve(ticket, "retry")["number"]
        body = {}
        first = self.wcall("park-worker-1", "worker-claim", body, reference="stable-claim")
        repeated = self.wcall("park-worker-1", "worker-claim", body, reference="stable-claim")
        self.assertEqual(first, repeated)
        with self.rejected("reference_conflict"):
            self.wcall("park-worker-1", "worker-claim", {"bench": "sample-two"}, reference="stable-claim")
        trace = self.gate.local("trace-job", {"job": number})
        self.assertEqual(len(trace["attempts"]), 1)
        self.inspect_ok()


class LocalWorkersKept(ParkCase):
    def test_legacy_local_labels_still_work_for_small_trials(self):
        ticket = self.prepare_campus()
        number = self.reserve(ticket, "local-legacy")["number"]
        run = worker.once(self.gate, "standalone-label")
        self.assertTrue(run["worked"])
        self.assertEqual(run["job"], number)
        self.assertEqual(self.call("job-state", {"job": number}, actor="mill-pilot")["state"], "done")
        self.inspect_ok()

    def test_registered_local_worker_is_scope_bound_and_cannot_use_mtls_channel(self):
        self.gate.local("add-worker", {"worker": "campus-local", "org": "campus", "kind": "local",
                                       "benches": ["sample-two"]})
        ticket = self.prepare_campus()
        number = self.reserve(ticket, "local-registered")["number"]
        run = worker.once(self.gate, "campus-local")
        self.assertEqual(run["job"], number)
        # 登记为 local 的工作器不能走受托网络通道（它没有证书）。
        details = self.trial.certificates.issue("campus-local-net")
        self.trial.people["campus-local-net"] = details
        with self.rejected("identity"):
            self.trial.worker_call("campus-local-net", "worker-claim", {})
        # local 登记不能冒用网络通道动作。
        with self.rejected("role"):
            self.gate.local("claim", {"worker": "park-worker-1"})
        self.inspect_ok()

    def test_worker_registration_rejects_cross_org_bench_and_duplicate_certificate(self):
        with self.rejected("unknown"):
            self.gate.local("add-worker", {"worker": "wrong-park", "org": "campus", "kind": "local",
                                           "benches": ["sample-one"]})
        cert = self.trial.people["park-worker-1"]["fingerprint"]
        with self.rejected("exists"):
            self.gate.local("add-worker", {"worker": "copy-cat", "org": "campus", "kind": "entrusted",
                                           "benches": ["sample-two"], "fingerprint": cert})
        with self.rejected("exists"):
            self.gate.local("add-worker", {"worker": "park-worker-1", "org": "campus", "kind": "local",
                                           "benches": ["sample-two"]})
        self.inspect_ok()

    def test_worker_listing_filters_and_distinguishes_two_kinds(self):
        self.gate.local("add-worker", {"worker": "campus-local", "org": "campus", "kind": "local",
                                       "benches": ["sample-two"]})
        page = self.gate.local("worker-list", {"org": "campus"})
        codes = {item["code"]: item for item in page["items"]}
        self.assertEqual(set(codes), {"park-worker-1", "park-worker-2", "campus-local"})
        self.assertIsNone(codes["campus-local"]["fingerprint"])
        self.assertEqual(codes["park-worker-1"]["kind"], "entrusted")
        self.assertEqual(codes["park-worker-1"]["benches"], ["sample-two"])
        active = self.gate.local("worker-list", {"state": "active", "kind": "entrusted"})
        self.assertEqual({item["code"] for item in active["items"]}, {"park-worker-1", "park-worker-2"})
        self.inspect_ok()

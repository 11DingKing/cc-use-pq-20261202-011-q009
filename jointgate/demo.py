"""用三个独立机构和真实双向 TLS 办理、停机接力与撤回。"""

from contextlib import contextmanager
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Thread
import time

from .demo_certs import TestCertificates
from .execution import models, worker
from .gateway import Gateway
from .network.service import Connection, GatewayServer
from .network import trust
from .store import Database
from .values import Refusal


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Trial:
    def __init__(self, parent, now):
        self.folder = Path(parent)
        self.clock = Clock(now)
        self.database = Database(self.folder / "joint.sqlite")
        self.database.initialize()
        self.gateway = Gateway(self.database, secrets.token_bytes(32), self.clock)
        self.certificates = TestCertificates(self.folder)
        self.service_pem = self.certificates.issue("gateway", "server")
        self.people = {}
        for org, name in (("factory", "合成试用企业"), ("lab", "合成资源院校"), ("safety-office", "合成安全复核方")):
            self.gateway.local("add-org", {"org": org, "label": name})
        self.add("pilot", "factory", "partner")
        self.add("keeper", "lab", "steward")
        self.add("reviewer", "safety-office", "safety")
        self.gateway.local("add-bench", {"bench": "sample-one","org": "lab", "adapter": "sample-cell",
                                        "title": "园区样本试验台", "parallel": 2})
        self.port = None

    def add(self, code, org, role):
        details = self.certificates.issue(code)
        self.gateway.local("add-peer", {"peer": code, "org": org, "role": role, "fingerprint": details["fingerprint"]})
        self.people[code] = details
        return details

    def add_worker(self, code, org, benches, kind="entrusted"):
        details = self.certificates.issue(code)
        body = {"worker": code, "org": org, "kind": kind, "benches": list(benches)}
        if kind == "entrusted":
            body["fingerprint"] = details["fingerprint"]
        self.gateway.local("add-worker", body)
        self.people[code] = details
        return details

    def worker_call(self, worker_code, action, body, reference=None):
        reference = reference or "ref-" + secrets.token_hex(8)
        return self.connection(worker_code).call(action, reference, body)

    @contextmanager
    def listener(self):
        config = trust.server(self.certificates.ca, self.service_pem["cert"], self.service_pem["key"])
        with GatewayServer(self.gateway, config) as server:
            self.port = server.port
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            try:
                yield server
            finally:
                server.shutdown()
                thread.join()
                self.port = None

    def connection(self, actor, hostname="localhost"):
        details = self.people[actor]
        context = trust.client(self.certificates.ca, details["cert"], details["key"])
        return Connection(context, self.port, hostname)

    def call(self, actor, action, body, reference=None):
        reference = reference or "ref-" + secrets.token_hex(8)
        return self.connection(actor).call(action, reference, body)

    def window(self, code="morning", **change):
        now = self.clock.now
        raw = {"window": code, "bench": "sample-one", "starts": now, "ends": now+360,
               "operations": ["read-sensors", "compare-batch"], "quota": 7}
        return self.call("keeper", "open-window", raw | change)

    def request(self, grant="trial-one", **change):
        now = self.clock.now
        raw = {"grant": grant, "window": "morning", "operation": "read-sensors", "starts": now,
               "ends": now+180, "quota": 4, "purpose": "核对合成温湿度采样"}
        return self.call("pilot", "request-grant", raw | change)

    def approve(self, grant="trial-one"):
        body = {"grant": grant, "approved": True, "note": "同意原申请范围"}
        return [self.call(actor, "review-grant", body) for actor in ("keeper", "reviewer")]

    def ticket(self, grant="trial-one", **options):
        return self.call("pilot", "issue-ticket", {"grant": grant} | options)

    def reserve(self, capability, call, args=None, ref=None, peer="pilot"):
        if args is None:
            args = {"channels": ["temperature"], "samples": 3}
        return self.call(peer, "reserve-job", {"capability": capability, "call": call, "args": args}, ref)


def ensure(condition, error):
    if not condition:
        raise RuntimeError(error)


def deny(method, expected):
    try:
        method()
    except Refusal as error:
        allowed = expected if isinstance(expected, (set, tuple, frozenset)) else (expected,)
        ensure(error.code in allowed, "办理拒绝原因不符")
    else:
        raise RuntimeError("预期拒绝的操作已通过")


def scenario(trial):
    trial.window()
    trial.request()
    trial.call("keeper", "review-grant", {"grant":"trial-one", "approved":True, "note":"确认使用范围"})
    deny(trial.ticket, "grant_closed")
    trial.call("reviewer", "review-grant", {"grant":"trial-one", "approved":True, "note":"独立批准"})
    capability = trial.ticket()
    first = trial.reserve(capability, "bench-sample")
    repeated = trial.reserve(capability, "bench-sample")
    ensure(first["number"] == repeated["number"] and repeated["repeated"], "重复丢包消耗了新额度")
    early = trial.gateway.local("claim", {"worker": "early-worker"})["claim"]
    trial.clock.now += 16
    done = worker.once(trial.gateway, "rescue-worker")
    ensure(done["job"] == first["number"], "未找回中断的工作")
    old = {key: early[key] for key in ("job","generation","worker","fence")} | {
        "result": models.evaluate(early["adapter"], early["operation"], early["args"])
    }
    deny(lambda: trial.gateway.local("complete", old), "claim_stale")
    sample = trial.call("pilot", "job-result", {"job": first["number"]})["data"]["output"]["series"][0]
    ensure(sample["samples"] == [231,235,234], "合成联调返回了错误数据")
    stopped = trial.reserve(capability, "closing-sample")
    trial.call("keeper", "cancel-window", {"window": "morning", "reason": "合成试验结束"})
    ensure(trial.call("pilot", "job-state", {"job": stopped["number"]})["state"] == "stopped", "关闭未停止在办工作")
    deny(lambda: trial.call("pilot", "job-result", {"job": first["number"]}), "window_closed")
    final = trial.gateway.local("inspect", {})
    ensure(final["ok"], "账本独立检查失败")
    return {"mtls": True, "approval": True, "recovered": done["job"], "canceled": stopped["number"],
            "counts": final["counts"], "snapshot": final["history"]["head"]}


def demo():
    with TemporaryDirectory(prefix="jointgate-demo-") as directory:
        trial = Trial(directory, int(time.time()))
        with trial.listener():
            summary = scenario(trial)
            entrusted = entrusted_scenario(trial)
            return summary | {"entrusted": entrusted}


def entrusted_scenario(trial):
    """两家园区各自登记受托工作器，凭自己的双向 TLS 证书在本园区范围接单。"""
    for org, name in (("campus", "第二合成园区"), ("mill", "第二合作企业")):
        trial.gateway.local("add-org", {"org": org, "label": name})
    trial.add("campus-keeper", "campus", "steward")
    trial.add("mill-pilot", "mill", "partner")
    trial.gateway.local("add-bench", {"bench": "sample-two", "org": "campus", "adapter": "sample-cell",
                                      "title": "二园区样本试验台", "parallel": 2})
    trial.add_worker("campus-worker-1", "campus", ["sample-two"])
    trial.add_worker("campus-worker-2", "campus", ["sample-two"])
    trial.gateway.local("add-worker", {"worker": "campus-local", "org": "campus", "kind": "local",
                                       "benches": ["sample-two"]})
    now = trial.clock.now
    trial.call("campus-keeper", "open-window", {"window": "campus-morning", "bench": "sample-two",
               "starts": now, "ends": now + 360, "operations": ["read-sensors", "compare-batch"], "quota": 6})
    grant_body = {"grant": "campus-trial", "window": "campus-morning", "operation": "read-sensors",
                  "starts": now, "ends": now + 180, "quota": 4, "purpose": "二园区跨机构温湿度采样"}
    trial.call("mill-pilot", "request-grant", grant_body)
    trial.call("campus-keeper", "review-grant", {"grant": "campus-trial", "approved": True, "note": "园区资源方同意"})
    trial.call("reviewer", "review-grant", {"grant": "campus-trial", "approved": True, "note": "独立安全方同意"})
    ticket = trial.call("mill-pilot", "issue-ticket", {"grant": "campus-trial"})
    first = trial.call("mill-pilot", "reserve-job",
                       {"capability": ticket, "call": "campus-read-1",
                        "args": {"channels": ["temperature"], "samples": 3}})
    second = trial.call("mill-pilot", "reserve-job",
                        {"capability": ticket, "call": "campus-read-2",
                         "args": {"channels": ["humidity"], "samples": 2}})

    # 另一园区（lab/sample-one）也有排队工作，二园区工作器看不到它。
    trial.call("keeper", "open-window", {"window": "lab-afternoon", "bench": "sample-one",
               "starts": now, "ends": now + 360, "operations": ["read-sensors"], "quota": 4})
    trial.call("pilot", "request-grant", {"grant": "trial-two", "window": "lab-afternoon",
               "operation": "read-sensors", "starts": now, "ends": now + 180,
               "quota": 2, "purpose": "一园区后续采样"})
    trial.approve("trial-two")
    other = trial.reserve(trial.ticket("trial-two"), "other-park-read")
    cross = trial.worker_call("campus-worker-1", "worker-claim", {})["claim"]
    ensure(cross["job"] == first["number"], "受托工作器越过园区范围领取了工作")
    ensure(cross["worker"] == "campus-worker-1", "领取身份没有取自握手证书")
    deny(lambda: trial.worker_call("campus-worker-1", "job-state", {"job": first["number"]}), "role")
    deny(lambda: trial.worker_call("campus-worker-1", "windows", {}), "role")
    stray = trial.certificates.issue("stranger-worker")
    trial.people["stranger-worker"] = stray
    deny(lambda: trial.worker_call("stranger-worker", "worker-claim", {}), "identity")

    # 撤权：在办工作立即回到排队，旧围栏晚到的完成报告不能占用新工作器的位置。
    late = {key: cross[key] for key in ("job", "generation", "fence")}
    revocation = trial.gateway.local("stop-worker", {"worker": "campus-worker-1", "reason": "园区收回受托资格"})
    ensure(revocation["held"] == 1, "撤权没有立即交回在办工作")
    deny(lambda: trial.worker_call("campus-worker-1", "worker-complete",
                                   late | {"result": models.evaluate(cross["adapter"], cross["operation"], cross["args"])}),
         {"identity", "claim_stale"})
    deny(lambda: trial.worker_call("campus-worker-1", "worker-claim", {}), "identity")
    resumed = trial.worker_call("campus-worker-2", "worker-claim", {})["claim"]
    ensure(resumed["job"] == first["number"] and resumed["generation"] == 2, "合格工作器未能接续撤权工作")
    output = models.evaluate(resumed["adapter"], resumed["operation"], resumed["args"])
    done = trial.worker_call("campus-worker-2", "worker-complete",
                             {"job": resumed["job"], "generation": resumed["generation"],
                              "fence": resumed["fence"], "result": output})
    ensure(done["state"] == "done", "受托工作器未能提交实际结果")
    handed = trial.call("mill-pilot", "job-result", {"job": first["number"]})
    ensure(handed["data"]["output"]["series"][0]["samples"] == [231, 235, 234], "接续结果内容不符")
    trace = trial.gateway.local("trace-job", {"job": first["number"]})
    ensure([row["outcome"] for row in trace["attempts"]] == ["worker_revoked", "done"], "移交原因没有据实留痕")
    ensure([row["worker"] for row in trace["attempts"]] == ["campus-worker-1", "campus-worker-2"], "办理来源不清")

    # 同机工作器保留，继续处理本园区小型试用。
    local_run = worker.once(trial.gateway, "campus-local")
    ensure(local_run["worked"] and local_run["job"] == second["number"], "同机工作器没有按登记范围接单")

    # 范围变更：移出唯一联调台后无单可接，恢复后重新可见。
    trial.gateway.local("set-worker-scope", {"worker": "campus-worker-2", "benches": [], "reason": "临时调整接单范围"})
    ensure(trial.worker_call("campus-worker-2", "worker-claim", {})["claim"] is None, "范围收窄后仍能看见工作")
    trial.gateway.local("set-worker-scope", {"worker": "campus-worker-2", "benches": ["sample-two"], "reason": "恢复接单范围"})

    # 合作本身停止后，未完成工作终止，工作器不再接单。
    trial.call("mill-pilot", "reserve-job",
               {"capability": ticket, "call": "campus-read-3",
                "args": {"channels": ["temperature"], "samples": 1}})
    trial.call("campus-keeper", "stop-grant", {"grant": "campus-trial", "reason": "合作提前结束"})
    ensure(trial.worker_call("campus-worker-2", "worker-claim", {})["claim"] is None, "已停止合作仍被领取")
    states = [trial.call("mill-pilot", "job-state", {"job": number})["state"]
              for number in (first["number"], second["number"])]
    ensure(states == ["done", "done"], "已实际办理的结果被合作终止覆盖")
    ensure(trial.gateway.local("inspect", {})["ok"], "受托流程后的账本独立检查失败")
    return {"parks": 2, "revoked": "campus-worker-1", "succeeded_by": "campus-worker-2",
            "job": first["number"], "other_park_job": other["number"]}

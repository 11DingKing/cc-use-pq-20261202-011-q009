"""受托工作器的双向 TLS 通道：身份取自实握手证书，范围取自登记。

工作器不是企业试用账户：除本模块三个动作外不能办理任何联调业务，也不能凭
工单号浏览其他联调台；领取答复只含本园区登记范围内、该操作实际需要的参数。
"""

from ..control import workers
from ..values import object_value
from . import lifecycle


class WorkerIdentity:
    def __init__(self, details):
        self.code = details["code"]
        self.org = details["org"]
        self.kind = details["kind"]
        self.fingerprint = details["fingerprint"]


def authenticate(db, fingerprint):
    return WorkerIdentity(workers.trusted_identity(db, fingerprint))


def claim(db, peer, now, raw, journal):
    object_value(raw)
    benches = workers.scope_benches(db, peer.code)
    return lifecycle.claim(db, now, {}, journal, identity=peer.code, benches=benches)


def release(db, peer, now, raw, journal):
    object_value(raw, ("job", "generation", "fence"))
    return lifecycle.release_claim(db, now, raw, journal, identity=peer.code)


def complete(db, peer, now, raw, journal):
    object_value(raw, ("job", "generation", "fence", "result"))
    return lifecycle.complete(db, now, raw, journal, identity=peer.code)


ACTIONS = {"worker-claim": claim, "worker-release": release, "worker-complete": complete}

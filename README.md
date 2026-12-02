# 产业协作联调网关

园区开放本地合成试验台给合作单位短期试用。资源复核员发布可申请的开放窗，合作单位选择操作并在允许范围内缩小参数。资源方和独立安全方各批准一次以后，合作单位才可用自己的 TLS 证书领取短时凭据。网关只在回环地址运行，模拟器只计算内置样本和工序。

## 运行

需要支持 TLS 1.3 的 Python 3.11 和系统 OpenSSL。项目使用 SQLite 等标准库。OpenSSL 命令只用于为合成演示和测试生成临时证书，日常入口用已经登记的证书。

```sh
python3 -m jointgate demo
python3 -m unittest discover -s tests -v
python3 -m compileall -q jointgate tests
```

演示用真实双向 TLS 从三家合成单位完成独立审批、限时领证和并发额度约束。工作领取在断开后回到排队，由新执行代次提交结果。旧代次拒绝提交。开放窗关闭后在办项目停止，原有效结果也不能继续读取。`demo` 还包含两家园区各自登记受托工作器的场景：工作器凭自己的证书在本园区登记联调台范围内真实领取与提交，撤权立即交回在办工作并由合格工作器接续，旧工作器晚到的报告被拒绝，已办理记录仍可逐代复核。

## 工作器登记与接单范围

工作器分两类，值班员用 `local add-worker` 登记，正文含 `worker`、`org`、`kind`、`benches`：

- `local`：网关同机工作器，沿用 `work` 以及本机 `claim`、`complete`、`release-claim`，用于小型试用。未登记的同机工作器名仍按原方式运行；登记后的同机工作器只能领取 `benches` 中的联调台，且不能使用网络通道。
- `entrusted`：园区受托工作器，必须再提供叶证书 `fingerprint`。它不是合作单位试用账户，网络上只能办理 `worker-claim`、`worker-complete`、`worker-release` 三个动作；其他业务动作（浏览开放窗、申请、工单查询等）一律以 `role` 拒绝。身份只取自真实 mTLS 握手的叶证书，正文不能指定身份。

`benches` 是该工作器的接单范围，只能包含本园区已登记且在役的联调台；空列表表示暂停接单。值班员用 `local set-worker-scope`（正文 `worker`、`benches`、`reason`）调整范围，范围变更只影响之后的领取，已持接力围栏的工作不受影响；用 `local stop-worker`（正文 `worker`、`reason`）撤权。撤权立即停用证书并裁定其在办工作：仍有恢复代次时回到排队，由另一台范围合格的工作器接续；已到恢复上限时进入 `failed` 并开立安全席告警。合作本身停止（开放窗取消、申请停用、机构或联调台停用）的工作按原规则终止，不交给任何工作器。

接力围栏（fence）只对当前持有工作器有效：领取返回的 `fence` 是提交 `worker-complete` 或 `worker-release` 的凭据，代次更替或撤权后旧围栏一律以 `claim_stale`（证书已撤时在接入层以 `identity`）拒绝，因此原工作器较晚传来的完成报告不能占用新工作器的结果位置。每次领取、移交原因（`claim_expired`、`worker_yield`、`worker_revoked` 等）和实际办理工作器都留在 `attempts` 与事件链中，`local trace-job` 可逐代查明谁领了、为什么移交、结果来自谁；`local worker-list` 可按 `org`、`kind`、`state` 分页查登记与范围。不同园区的工作器同时领取时只看到各自范围内的排队，申请人无需知道其他园区是否还有空位。工作器网络办理的重试关联号在独立的 `worker_idempotence` 表中归并。

## 日常办理

- 系统管理员在受控工作目录中用 `init` 建立私有 SQLite 账本，用 `create-key` 建立中心签章密钥。把现有 CA 及不同角色的证书通过私有路径配置给服务与客户端，客户端证书用途为 clientAuth，服务端证书须可核验 localhost。
- `fingerprint` 计算叶证书 DER 的 SHA-256。管理员用 `local add-org`、`local add-peer` 和 `local add-bench` 分别登记单位、客户端和合成联调台。资源复核角色为 `steward`，安全复核角色为 `safety`，合作方角色为 `partner`。一份申请的安全角色来自资源机构和申请机构以外的独立机构。
- 受托工作器由值班员用 `local add-worker`（`kind` 为 `entrusted`，附证书摘要与本园区 `benches` 范围）登记，用 `local set-worker-scope` 改范围、`local stop-worker` 撤权，用 `local worker-list` 查登记。受托工作器用 `call worker-claim`、`call worker-complete`、`call worker-release` 凭自己的证书办理；同机小型试用继续用 `work` 或本机 `claim`/`complete`/`release-claim`。
- `serve` 使用本机账本和 TLS 配置提供网络服务。客户端用 `call` 指定操作、请求关联号和办理正文文件，可用 `--output` 写出私有结果。常用次序为资源方 `open-window`，合作方 `request-grant`，两方分别 `review-grant`，合作方 `issue-ticket` 和 `reserve-job`。改动请求使用已有的同一关联号和同一正文安全重试。
- 合作方可以看 `windows`、`grants`、`grant-state`、`job-state` 和 `job-list`。工作由本机 `work` 执行。已经产生的结果通过 `job-result` 在原许可中领取。现有合成操作包括读样本、比较批次、估算工序和核对容量。
- 办理重试按合作方和操作编号归并。一个项目受理后消耗一份操作额度，取消和工作失败不会恢复额度。排队与正在执行的项目共同占用联调台的并行位置，终态释放位置。短时凭据最长 90 秒，已有工作时限不会因重新领证而延长。工作器持交接围栏至多 15 秒，失联后可在工作许可未到期时重新排队，最多领取三次。
- `local console` 可看活跃位置和预计回收情况，`local trace-job` 可追操作以及各执行代次。恢复耗尽进入安全席的 `alerts` 待办。办理回执用 `job-receipt`，不包含输入正文和结果内容。管理员可核查事件、回执和签章截点。SQLite 备份用 `freeze`，验证用 `verify-copy`，原清单丢失且复制件仍完整时可用 `attest-copy` 重新核查出具。各命令用 `--help` 查参数。

开放窗的正文包括 `window`、`bench`、`starts`、`ends`、`operations`、`quota`，可在 `limits` 中按操作约定最大值与允许项。申请正文包括 `grant`、`window`、`operation`、`starts`、`ends`、`quota`、`purpose`，可再用 `limits` 收窄。时间统一用 Unix 秒，起点包含，截止不包含。双向 TLS 中的证书是办理身份。业务正文不能指定代替证书的身份。

## 数据与信任边界

服务只认配置的信任锚和已登记叶证书，轮换生成新登记并停用旧登记，旧批件不转给新身份。受托工作器证书在独立的工作器登记中核验，撤权或机构停用后其 mTLS 会话在身份层即被拒绝；撤回或证书停用会在权威事务中重新裁定未完成工作。客户端曾经导出的内容由持有者保管。SQLite、签章材料、输出和备份应由当前系统账号及其私有目录保护，应独立保存重要签章截点以核对已封存事件范围。

# 非急救转运身份交接台

出发机构登记转运区间、目的地、指定接收人和一次行程使用的患者代号。承运方安排具备资格的司机、随车照护人员和车辆。乘务人员须分别用自己的设备凭据确认，病区和随车人员共同完成起运签认，随车人员和指定接收人共同完成到达签认。每次接收都将当前责任、实际签认人、所用资格和办理版本写入冻结回执。系统处理合成的非急救转运和身份交接，不判断医疗需求，也不发送急救调度指令。

## 运行与操作

需要 Python 3.11 及其 SQLite 3.35 以上版本，无第三方依赖。从项目目录运行：

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q transferdesk tests
python3 -m transferdesk demo
python3 -m transferdesk initialize
python3 -m transferdesk create-master
python3 -m transferdesk serve
```

演示启动回环服务，登记合成机构、人员与车辆，完成起运签认、在途资格暂停及复核，再在指定照护点确认到达。临时目录随演示结束清理。日常实例默认定位本机回环端口 8061。`--db` 和 `--master` 可为不同实例选择独立路径。服务信任本机管理员、系统时钟与文件权限，设备凭据只交付登记的设备持有人。数据库结构版本为 2，既有版本 1 的实例重新运行 `initialize` 即可就地迁移，业务数据保留。

登记员使用 `import-roster` 导入权限为 `0600` 的 UTF-8 JSON。顶层是对象，可含下列表中的数组。每个数组最多 100 项，按名册依赖顺序处理，一项失败则整批回滚。

| 数组 | 每项字段 |
| --- | --- |
| `employers` | `code`、`label`、`kind`、`region` |
| `workers` | `code`、`employer`、`display`、`role` |
| `vehicles` | `code`、`carrier`、`label`、`capabilities` |
| `worker_certificates` | `code`、`worker`、`start`、`finish` |
| `vehicle_certificates` | `code`、`vehicle`、`start`、`finish` |

机构类型包括出发医院等服务机构 `facility`、承运机构 `carrier` 和家庭照护点 `household`。医院岗位有预约人 `planner`、病区交接人 `ward`、接收人 `receiver` 和审计员 `auditor`。承运机构可登记调度员 `dispatcher`、司机 `driver`、随车照护员 `escort` 和审计员。家庭照护点只登记接收人。车辆装备支持 `wheelchair`、`stretcher`、`lift`。

时间都是 UTC Unix 秒，以半开区间计算。预约窗口最长 12 小时，最晚可安排在当前时间之后 14 天。窗口重叠的转运不可占用同一位司机、随车照护员或车辆。已经承接但尚未交付的转运继续占用资源，哪怕原计划窗口已过。人员和车辆资格须覆盖派遣时核定的剩余计划区间，签认当下也需要有效。重新签认时会以当时登记的资格和照护事实为准。

## 设备与终端

登记员使用 `issue-badge` 为指定人员签发有到期时间的独占设备文件，命令只显示保存的位置。服务将设备与人员和登记代次关联，数据库中只保存关联元数据。停用人员、停用机构或登记设备退出会使旧凭据无效。主密钥单独保存，机构编号、患者代号和设备密钥不写入服务访问日志。

设备操作可用 `python3 -m transferdesk.client --help` 查看。终端的 `submit` 从文件或标准输入读取一项操作的 JSON。加上 `--badge` 指定经办人自己的凭据；`work` 列出本人可见转运，`pending` 列出本人参与的待签认交接。命令结果以 UTF-8 JSON 返回。

在网络暂时不可用时，`python3 -m transferdesk.terminal_queue --help` 中的 `prepare` 只在独占本机文件内暂存请求。恢复连接后由操作者运行 `send`，这时才取得服务挑战并签认。应用成功或明确业务拒绝后可通过 `status` 查看返回，连接或认证暂时失败会保留待发状态。重试原内容应沿用其请求编号。

## 回环 API

客户端先把 `badge`、`request`、`action` 和 `body` 作为 JSON 发送到 POST `/v1/challenges`。验证服务下发的操作、期限和正文摘要后，客户端针对一次性挑战和本次操作计算设备证明。它将同一请求加上 `challenge` 和 `response` 后发送到 POST `/v1/commands`。成功响应位于 `data`，拒绝位于带稳定代码的 `error`。命令用有效的新设备挑战重试，已成功的写操作按同一人员、请求编号和正文返回原结果。

| 操作 | 正文与条件 |
| --- | --- |
| `request-trip` | `code`、`destination`、`receiver`、`patient_alias`、`carrier`、`window_start`、`window_end`、`equipment` |
| `amend-trip` | 起运前提交 `trip`、`version`、`carrier`、`receiver`、`window_start`、`window_end` 和 `equipment` |
| `cancel-trip` | 本机构的预约人用 `trip`、`version` 和 `reason` 取消尚未起运的转运 |
| `assign-crew` | `trip`、`version`、新 `plan`、`driver`、`escort`、`vehicle` |
| `release-crew` | 调度员用 `trip`、`version`、`plan` 和撤回原因，释放起运前派遣。原因可选 `crew_unavailable`、`vehicle_not_present`、`schedule_conflict` |
| `acknowledge` | 两名乘务人员分别提交 `trip` 和 `plan` |
| `refresh-crew` | 在途中由调度员用 `trip`、`version` 和新 `plan` 重新核对同一组资源，之后再次确认两位乘务人员 |
| `open-custody` | `trip`、`version`、新 `ceremony`、`kind` 和 `patient_alias` |
| `confirm-custody` | 指定经办人提交 `ceremony` 和同一 `patient_alias` |
| `abort-custody` | 发起人员使用 `ceremony` 取消自己未完成的签认 |
| `propose-receiver-change` | 在途行程的当前接收人用 `trip`、`change`、`candidate` 提出接收改约 |
| `confirm-receiver-change` | 出发机构预约人用 `trip`、`change`、`candidate` 确认同一改约 |
| `accept-receiver-change` | 候选接收人用 `trip`、`change`、`candidate` 接受，改约随即生效 |
| `withdraw-receiver-change` | 发起人用 `change` 在生效前撤回改约 |
| `review-trip` | 调度员或预约人用 `trip`、`version` 复核预约风险或在途资格 |
| `view-trip`、`list-trips` | 按 `trip` 查阅，或用可选的 `after`、`limit`、`stage` 查询 |
| `list-receipts` | `trip` 必填，可按回执序号 `after` 和 `limit` 查询 |
| `pending-stamps`、`view-audit` | 可选 `after` 和 `limit`，审计记录限定本方机构 |
| `view-receiver-change`、`list-receiver-changes` | 按 `change` 查阅改约，或用可选的 `trip`、`after`、`limit` 查询 |

交接种类包括起运 `pickup` 和到达 `arrival`。病区只能把起运签认发给现任随车照护员。到达签认由现任随车照护员发给预先指定的接收人。两个阶段都要核对患者代号；系统仅在最相关环节向有权交接的人显示代号。签认发起后仍要在接收时重新核验原发起人的设备与资格。接收一经确认，责任、版本、回执和事件统一提交。

## 在途接收改约

车辆出发后（`in_care`），当前指定接收人可以本人设备提出接收改约，由出发机构预约人确认、同一目的机构的候选接收人接受后生效。三方操作必须针对同一行程与同一候选，每条行程同一时间至多一项进行中的改约。生效前原接收人保留全部办理权限；候选接收人只能查阅改约邀请中的目的机构与确认期限，看不到患者代号。发起人可在生效前撤回；改约超过确认期限或候选接收人资格不符时，原接收人权限不受影响。改约生效时，已发出的到达签认作废而不转交他人，随车照护员须按新接收关系重新发出到达签认；原接收人此后无法查询该行程的当前代号或待签认事项。行程交付后不再接受改约，已冻结的到达回执保持原接收人，原人按原操作编号重试仍取得同一份回执。改约不改变乘务派遣与在途责任，也不影响其他行程的接收关系。

## 暂缓与对账

登记员用 `status`、`withdraw-cert` 和 `retire-badge` 停止对象的资格。起运前受影响的资源可释放并重新派遣。在途资格变动只暂缓进一步签认，当前责任和独占资源继续归原承运方。重新启用后由调度员重新核对原人员与车辆及目的地资格，乘务人员分别确认新派遣代次。先前的照护事实仍然存在。

`roster-report`、`qualification-history` 和 `review-active` 均接收独占 JSON 文件，分页上限为 80。名册报告需要 `employer` 和 `type`（`worker` 或 `vehicle`），可传 `at` 和标识游标 `after`。资格历史需要 `type` 和 `code`。派遣复核可按 `after` 继续处理下一页。时钟导致的资格过期即使尚未复核也会阻止新的窗口签认。`inspect` 在本机检查冻结回执、当前照护事实、内部引用和审计链。

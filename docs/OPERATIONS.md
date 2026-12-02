# 园区余热接入目录发布运行手册

## 重放和核对

初次投入时运行 `seed`，随后查看 `status`。运行 `demo` 会自动重复这两个环节并另外处理一次更新。
如果需要按步骤交接，将样本事件文件中 `seed`、`change`、`restore` 分别提取为 JSON，供 `publish` 使用。
依次核对第一次检索、`change.rejected`、第二次检索、回滚版本和复查结果。完整样本位于 `sample_data/heat_interchange_register.json`。

## 值守动作

在 `status` 确认待回退版本，再用单独的发布请求写入 `restore` 及当前 `expected`。命令失败时先读回状态，确认原因码，再决定重试原请求或登记一条新的发布。
文件库使用 WAL。拷贝正在运行的数据库时使用 SQLite 的备份接口，备份内带发布记录、撤回状态与曝光回执。
`docker compose down` 会保留数据卷，下次启动可继续查询；临时重放库由 `demo` 管理。

## 主备切换

调度给出预计切换时刻时用配对口径查询：响应只给一对主备（`result` 两行，`role` 为 `primary`/`standby`），交接说明在 `context.pairing`。备站接不下来或与主站同走一段回水管时，`result` 为空、`decision` 为 `find-junction_pair_no_action`，按 `reasons` 里的原因码处理：补备站容量、换一条独立回水管，或调整切换时刻/供热窗口后重新查询。`supply_until` 是备站要接到的原定完工时刻，核对时与主站原档期一致。

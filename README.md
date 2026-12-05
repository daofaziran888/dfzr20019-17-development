# 桥梁结构监测数据总线服务

接收各桥址传感器上报的位移、应变与振动数据，按桥梁分段和采集周期归集，将分析批次结果推送至第三方评估平台。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 统计交接包（可复查导出）

分析员选中统计时段后，`POST /api/handover/packages`（`{"snapshot_ids": [..], "exported_by": ".."}`）导出交接包：冻结该轮计数口径与异常事件证据，计数与已确认事件清单不对应同次确认时返回 HTTP 409。时段分为「无异常 / 已确认 / 部分待补证 / 待补证」，待补证时段异常计数为空而非 0。同一统计序列再次导出自动升版本，事实差异记为有效更正，旧包内容不被覆盖、可回读原口径（`GET /api/handover/packages/{包号}`，下载用 `.../export`）。

下一班复查走 `GET /api/handover/packages/{包号}/events/{异常编号}` 入口：返回包内当时证据与原口径，并标明 `review_path` 为「原案复查」还是「对照更正申请」。`POST .../reviews` 只受理包内事件，重复提交同一事件和包号返回原复查号，同一事件在另一时段包中独立受理；旧包事件已有有效更正时返回 HTTP 409 并附旧包证据，须先 `POST .../correction-requests` 办对照更正申请（原案证据与更正证据一并留存、互不覆盖）。

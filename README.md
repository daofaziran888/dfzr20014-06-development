# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 中转停留超限

`transit`（中转预计单）按线路和节点结算实际停留：每个节点按**到达时间**取当时生效的停留上限版本，同一次停留只对应一个标准和一次异常；补报同一离站（同运单、同节点、同到达时间）合并到原单，不重复累计。没有离站时间时视为停留未结束，不判定超限。

```sh
# 线路发布新上限（旧版本保留，已发生停留仍按到达时版本复核）
curl -X POST http://127.0.0.1:8000/api/route/1/stay-limit -H 'Content-Type: application/json' -d '{"minutes":90,"effective_at":"2026-12-02 08:45"}'
# 登记中转：超限时给出候补卸货时段（原预约 +10 分钟核验 +5 分钟入位缓冲）
curl -X POST http://127.0.0.1:8000/api/intake/transit -H 'Content-Type: application/json' -d '{"关联运单":"1","节点":"中转站","到达时间":"2026-12-02 08:00","离站时间":"2026-12-02 09:20","卸货预约":"2026-12-03 10:00","下一站到达":"2026-12-02 09:55"}'
curl -X POST http://127.0.0.1:8000/api/transit/5/actions -H 'Content-Type: application/json' -d '{"action":"确认改约卸货时间"}'
```

超限判定会写入电子运单的 `承诺到货`、`承诺规则`（适用版本）和 `承诺变更`（原/新卸货预约、是否需要重新通知货主、调度是否已确认）；原已确认承诺保留供凭原编号复核，改约须调度另行确认。


# 矿产资源开采审批调度服务

接收矿区登记、开采方案与安全核查请求，分配可过期的审批租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 附条件审核与环保补件

开采方案的状态主线：`受理 → 待补件 → 可提交确认 → 已确认`（或无附条件直接 `已确认`）。

```sh
# 受理方案，再登记附条件审核结果；补件单随即移交环保审查
curl -X POST http://127.0.0.1:8000/api/plans/4/accept
curl -X POST http://127.0.0.1:8000/api/plans/4/conditional-decision \
  -H 'Content-Type: application/json' \
  -d '{"decision_no":"DEC-ENV-001","deadline":"2026-12-31",
       "conditions":[{"code":"DRAIN","name":"排水验收","requirement":"提交排水验收报告"}]}'

# 环保经办凭补件单提交材料（covers 声明真实覆盖的补件项）
curl -X POST http://127.0.0.1:8000/api/supplements/{slip_id}/materials \
  -H 'Content-Type: application/json' \
  -d '{"material_no":"MAT-001","covers":[{"code":"DRAIN","complete":true}],
       "conclusion":"排水验收通过","timepoint":"2026-11-20","confirmed":true}'

# 审核员只提交原方案 + 原补件单继续办理
curl -X POST http://127.0.0.1:8000/api/plans/4/continue -H 'Content-Type: application/json' -d '{"slip_id":1}'
```

规则要点：

* 重发同一 `decision_no` 会取回同一份补件单，不会新建第二份。
* 每份材料只结清它真实、完整覆盖且已由审查机构确认的补件项；只覆盖一部分的承诺保持“部分覆盖”。
* 同一补件项在同一时点出现相反结论即为争议；未形成有效裁定依据前，`/api/plans/{id}/confirm` 返回 409 并说明仍缺哪项。
* 争议自动生成核验工单（`GET /api/verification-orders`）。`POST /api/verification-orders/claim-next` 供下一位有资格人员领取，响应写明应按原材料做证据复核还是先安排现场核验；已结清的独立项不派单。
* `POST /api/verification-orders/{id}/complete` 形成裁定依据：通过才结清争议项；材料提交人不能核验自己的材料。
* `POST /api/env/materials` 收取材料，`POST /api/env/materials/{id}/confirm` 确认已有材料，`POST /api/env/reviews/{slip_id}/items/{code}/close` 凭已确认材料办结具体事项。


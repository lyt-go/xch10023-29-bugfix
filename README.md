# 流转 · 投递中心

接收投递请求，分配可过期的执行租约并核对完成回执；转送规则发布后绑定到具体发布编号，撤回后旧发布不再接单。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送受理回执。受理只表示“已受理、尚未交付”，交付结果用 `POST /api/dispatch/jobs/{id}/settle` 登记办结或中止。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 规则发布与撤回

投递可以带上 `publication`（发布编号），把每个业务编号绑定到具体那一次规则申请。

- 发布：`POST /api/route/{id}/actions` `{"action":"发布规则"}`，返回发布编号 `PUBL-*` 与申请编号 `REQA-*`。
- 撤回：同一端点 `{"action":"撤回记录"}`，生成撤回凭证 `REVK-*`，并让目的端点的接单资格变为“已失效”。
- 撤回生效后，旧发布编号不能再投递新编号、不能领取、不能确认受理；已受理的业务编号保留在“已受理待办结”，只能用 `settle` 登记中止或转后续办理。
- 同一申请的重试是幂等的：重复撤回读回原撤回凭证，重复发布读回原发布编号或直接返回 409，不会把已撤回的规则推回已确认。
- 管理员确需重开：`POST /api/route/{id}/reopen`，body `{"values":{...}}`，生成新的申请与发布编号；端点尚未恢复接单资格时新申请先处于“待发布”，需先重新核验接收端再对这份新申请执行发布。
- 历史投递：`GET /api/dispatch/jobs/{reference}/history`，保留当时的发布编号、撤回凭证与真实送达端点。


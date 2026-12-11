# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

校表收费流水线（履历修复、公单改票、组合报价、整数分摊、盖章收据、收款、互助金、
结账）的动作与字段见 [CALIBRATION.md](CALIBRATION.md)，端到端样例见
`fixtures/calibration.json` 与 `examples/actions.http`。收款与盖章另有业务幂等键
（`payment_id`、`receipt_no`），重试同一笔不会重复扣钱；`read-stall-receipt` 等
读动作同样通过 `POST /v1/actions/<name>` 调用。

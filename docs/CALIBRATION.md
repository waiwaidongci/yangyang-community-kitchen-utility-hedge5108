# 共用炉校表：异常履历修复、合请报价分摊、盖章收据与互助金结账

三个摊位共用一口额定 10 kW 的炉。本模块在既有测量帧与异常履历之上，提供一条
可重放、可并发、金额与承诺同次盖章的校表收费流水线。纯规则在
`service/domain/calibration_core.py`，持久化与动作在
`service/domain/calibration.py`（同时从 `service/calibration.py` 与
`service/domain/settlement.py`  re-export）。

端到端演示：

```sh
python3 -m service --db /tmp/cal-demo.sqlite3 demo --scenario fixtures/calibration.json
```

## 1. 修复异常履历

- 用时间端点扫描重建同炉逐段功率，越限残量为 `Σ 秒数 × max(0, 功率−额定)`，
  单位千瓦秒。
- 规范轮廓把**相邻且超额相同**的尖峰段合并。一台没开火的锅接电 20 秒、读数为
  0，只增加端点与一条零功率记录，不改变逐秒超额，因此不会把一次超载切成多段、
  也不会多记一次 `update`。`repair-calibration-history` 把已存履历逐条比对规范
  轮廓，给出 `confirmed_open` / `redundant_change` / `confirmed_change` /
  `missing_recorded_change` 等处置，并返回修复后的台账。
- 中间 20 秒真的多 1 kW：轮廓变为超额 2/3/2，残量 120 → 140（新增 20 千瓦秒），
  分类 `increased`，进入 `electrician_review`，电工看到新情况。
- 同样 120 千瓦秒挪到另一时段：分类 `relocated`，给出删除/新增的时段差，电工
  按新时段查看。
- 修复动作本身**不开票、不收费**；只补一笔零耗电登记也不另开校表费。会计随后
  用 `issue-calibration-bill` 开一张整元公单。

也可以直接从既有测量流办理：`repair-calibration-history` 传 `stream` 与
`bench`，服务读取 `measurement_frames` 与 `incident_events`（额定功率取自已发布
目录的 `peak_kw`，可用 `rating_kw` 覆盖）。

## 2. 合请报价下的整数最小最大超付分摊

`allocate-calibration`（或纯函数 `minimax_allocation`）输入摊位列表、整元公单
`bill_amount` 与报价列表 `quotes: [{combination: [摊位…], price: 整数元}]`。
只有登记过报价的组合有议价资格；同一摊位可出现在多张报价上。

求非负整数向量 `x_i`，`Σ x_i = 公单金额`，最小化

`t = max over 报价组合 C (x(C) − q_C)`。

- 求解用二分 + 精确整数可行 DFS（子集和上界、固定总额、动态最紧变量排序），
  最优 `t` 下再以最小平方和、字典序确定一份“最均摊、可照收”的名单。
- 返回 `allocations`、`min_max_excess`（有符号 t）、`max_overcharge = max(0,t)`
  （没有一家或一伙多付就报 0），以及每张报价的 `paid/difference/overcharge/
  exceeded` 与 `binding_quotes`，即哪份报价被超出多少。
- 例：公单 12 元，甲乙/乙丙/甲丙报价各 6 元 → 各摊 4 元；任意两家合付 8 元，
  每张报价被超出 2 元，`max_overcharge=2`。
- 公单凭新测量改为 18 元、报价照旧 → 各摊 6 元，每张对报价超出 6 元。

随机小例已与穷举组合对拍（`tests/test_calibration_acceptance.py`）。

## 3. 盖章收据的承诺

`issue-stall-receipt` 写收据号、摊位、种类、盖章实收（固定 4 元的现场金额由输入
给出），并在**同一个事务、同一行快照**里冻结盖章当时的公单
（`bill_at_stamp: {bill_id, version, amount}`）、实收与书面承诺：

- `kind="settled"` 结清收据：承诺当场结清，以后电工改票/加价**不再向该摊位追
  收**；最终分摊高于已收的差额由互助金承担；多收照退。结构化字段
  `settled=true, collectible_after_stamp=false,
  price_increase_bearer=mutual_aid_fund`。
- `kind="prepaid"` 预付款收据：已收款计入最终分摊，结账多退少补；少收部分可
  凭收据号向摊主追收；摊位离场期间互助金可垫款，垫款在摊位回来补款时收回。
  `settled=false, collectible_after_stamp=true`。

盖章只确定“谁已经付了多少、按什么承诺付”，不把摊位排除在议价之外：开过收据的
摊位仍是 `allocations` 的一等成员。收据号主键 + 收据快照使重复盖章返回同一回执
或 `receipt_conflict`。

`read-stall-receipt` 凭收据号回读盖章时公单、实收与承诺（外加当前公单/分摊/
未收回垫款的实时附注，但不覆盖盖章事实）。

## 4. 改票、收款与互助金结账

- `amend-calibration-bill` 凭新测量开新版本公单（旧票保留为 superseded；已结账
  的票保留 closed）。收据永久指向盖章时那版公单。每次改票后重新
  `allocate-calibration`，得到符合新票款与旧报价的分法。
- `collect-stall-payment` 记收款；`payment_id`（或业务确定性键）保证重试不重复
  扣钱，重复请求返回原记录与 `replayed=true`。
- `topup-mutual-fund` 给互助金充值（`request_id` 幂等）。
- `checkout-calibration` 用当前公单与最新分法生成结账表，逐摊位列出最终应摊
  `share`、已收 `collected`、应退 `refund_due`、摊位欠款 `stall_receivable`、
  互助金承担 `fund_grant`（结清收据的涨价）与可收回垫款 `fund_advance`（预付
  收据的短款）。
  - 结清例（票 18、三家各 6；甲持 4 元结清收据）：甲少的 2 元记
    `fund_grant=2`，乙丙各收 6，公单收齐。
  - 预付例：甲少的 2 元记 `fund_advance=2`（互助金余额减少、台账挂
    `outstanding`）；甲回来用 `purpose="advance_recovery"` 付 2 元，互助金余额
    回补、垫款标记 recovered；重试不重复。
  - 垫款一旦付出即从基金可用余额扣除，在收回前不得用于另一张公单；结账表的
    `fund.balance/required/shortfall` 与 `read-mutual-fund` 的
    `outstanding_advances/free_for_new_bills` 可查。
  - 基金余额不足以覆盖本期应承担/垫款时，结账不落任何资金移动，返回
    `status="awaiting_funds"` 与 `shortfall`（还差几元），原收据保留；充值或
    欠款收回后重试即 `closed`。有未收齐的无收据摊位款时返回
    `awaiting_collections`。
  - 多收（如下调票款后最终分摊低于已收）生成 `direction="refund"` 台账行。
  - 同一公单重复结账直接返回已关闭的结账记录（`replayed=true`），不会二次记账。
- `inspect-calibration-checkout` / `read-calibration-case` 回读最近或指定结账
  明细与全部案件状态。

## 5. 并发与性能

所有写动作经 `Application.dispatch` 在 `BEGIN IMMEDIATE` 事务内提交，SQLite
WAL 下读写不互相阻塞，写串行化；收款另有业务幂等键。收据回读是主键单行 + 一次
JSON 解析与少量索引查询。`tests/test_calibration_acceptance.py` 中两名会计各
回读 20 次（共 40 次，线程并发），要求至少 38 次在 80 ms 以内，且每次返回的钱数
与承诺都等于同一次盖章写入的快照；另有迟到改票与并发收款/回读的一致性测试。

## 动作清单（HTTP：`POST /v1/actions/<name>`，CLI：`python3 -m service <name>`）

| 动作 | 用途 |
| --- | --- |
| `open-calibration-case` | 建档（摊位、额定功率、炉） |
| `repair-calibration-history` | 修复/核对异常履历（内联帧或 `stream`） |
| `read-calibration-case` | 案件全貌：修复台账、票、报价、收据、分法、结账、基金 |
| `issue-calibration-bill` / `amend-calibration-bill` | 开整元公单 / 凭新测量改票新版本 |
| `record-calibration-quotes` / `add-calibration-quote` | 登记组合整元报价 |
| `allocate-calibration` | 最小最大超付整数分摊（也支持纯内联输入） |
| `issue-stall-receipt` | 盖章开结清/预付收据，原子冻结公单、实收、承诺 |
| `read-stall-receipt` | 凭收据号回读盖章事实 |
| `collect-stall-payment` | 摊位收款（`payment_id` 幂等；`advance_recovery` 收回垫款） |
| `topup-mutual-fund` / `read-mutual-fund` | 互助金充值与余额/垫款台账 |
| `checkout-calibration` | 结账试算并在钱齐时原子入账关闭 |
| `inspect-calibration-checkout` | 回读结账记录 |

表：`calibration_cases`、`calibration_repair_log`、`calibration_bills`、
`coalition_quotes`、`calibration_allocations`、`stall_receipts`、
`payment_ledger`、`fund_account`、`fund_ledger`、`checkout_records`。

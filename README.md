# 匿名影像上报站接入层（本地文件 / 进程重开演示）

影像在这里只是数段短字符串。系统由两部分组成：

- **网关 CLI**：核对本地模拟无线通道给出的 HMAC 往返见证，受理首问、换线迁移、幂等写段和最终签收。
- **上传柜状态文件**：固定数量的暂存格，用带文件锁的原子 JSON 写入保存；每条 CLI 命令都是一个全新进程，关掉终端或重启网关后状态仍在。

仅使用 Python 3 标准库。

## 一句话回答：席位在谁手里？

在默认的 **有期限预约模式（`reservation`）** 下，首问成功后席位属于上传柜中的那一单，由终端**私下保存的领位条（ticket）**代表；它不属于无线线路、通道回报或出口名称。

- 换了无线线路：持原领位条 + 新通道的有效当前见证执行 `migrate`，即可把同一单迁到新通道，原格不变。
- 只把往返回报上的通道名改成另一条通道、却没有有效签名或没有办理迁移：正文会被拒绝。
- 两台终端即使使用同一个 `--egress` 出口名，也仍然靠各自不同的领位条区分；出口名从不参与授权。
- 已受理的预约在 TTL 内必须占格；超时且执行 `reap` 后才可释放。
- 写了一半的件仍是 `writing` 状态并占格；换线、进程重开、重复回报都不会把它变成“已释放”。
- 重复首段按“同一领位条/同一幂等键 + 同一内容”做幂等确认；同序号但内容不同会报 `SEGMENT_CONFLICT`。不同终端即使首段内容相同，也不会互相合并。
- 最终签收后状态为 `delivered`，成件写入 `deliveries/`；持有关系释放、格子可被新单循环使用，但检查时仍能看到“已交付成件”，也可用 `clear-slot` 显式清格。

系统也实现了对照的 **无逐人状态模式（`onwrite`）**：首问只返回签名凭单，`seat_held=false`；直到“有效当前见证 + 首段正文”在文件锁内原子抢到格子，才产生席位。早拿到凭单的人也可能在首段写入时收到 `FULL_AT_FIRST_SEGMENT`。因此 `retry_allowed=true` 只表示“允许再来试”，绝不表示保住了席位。

## 运行完整情景演示

```bash
python3 demo.py
# 或
./demo.sh
```

演示全部通过子进程执行 `python -m anon_station ...`，覆盖：

1. 两个终端共用同一出口；A 首问后、写入前离开，再从新线回来；未迁移前拒绝，迁移后写同一格；重复/冲突首段、B 与 A 的完整交付。
2. 只有一个暂存格的班次：空格新单 → 当前见证 → 篡改回报通道被拒 → 有效异通道见证但未迁移被拒 → 还原回报后写入 → 迁移后续段 → 正常交付。
3. 新单首问前已有一件欠最后一段：它保持 `writing` 并阻塞新预约；不能清格，也不能算作已释放；只有超过明确的半件期限后 `reap` 才释放。
4. `onwrite` 对照：空问不占格，两个凭单持有者竞争唯一格，后到首段收到客满错误。
5. 8 个进程并发争抢 1 个格时，恰好 1 个成功、7 个得到 `CABINET_FULL`。

演示后的本地状态保留在：

```text
demo-run/
├── two-terminals/
├── single-slot/
├── partial-blocks/
└── onwrite/
```

可反复查看，例如：

```bash
python3 -m anon_station inspect --state demo-run/two-terminals
python3 -m anon_station inspect --state demo-run/partial-blocks --json
```

## 手动走一遍

### 1. 初始化两格预约柜

```bash
STATE=/tmp/anon-manual
rm -rf "$STATE"
python3 -m anon_station init \
  --state "$STATE" \
  --slots 2 \
  --policy reservation \
  --reservation-ttl 3600 \
  --partial-ttl 7200
```

### 2. 本地模拟通道往返并首问

```bash
python3 -m anon_station roundtrip \
  --state "$STATE" --channel line-A --out "$STATE/witness-a.json"

python3 -m anon_station ask \
  --state "$STATE" \
  --witness "$STATE/witness-a.json" \
  --segments 3 \
  --egress shared-exit.example \
  --ticket-out "$STATE/ticket-a.json"
```

领位条文件权限为 `0600`。网关状态中只保存它的 SHA-256 指纹。

### 3. 关机/换线后，新通道见证不能直接写

```bash
python3 -m anon_station roundtrip \
  --state "$STATE" --channel line-A-new --out "$STATE/witness-a-new.json"

# 未迁移：退出码 7，CHANNEL_MIGRATION_REQUIRED
python3 -m anon_station write \
  --state "$STATE" \
  --ticket-file "$STATE/ticket-a.json" \
  --witness "$STATE/witness-a-new.json" \
  --index 0 --data 'seg-0;'
```

### 4. 持私下领位条办理迁移，然后续办

```bash
python3 -m anon_station migrate \
  --state "$STATE" \
  --ticket-file "$STATE/ticket-a.json" \
  --witness "$STATE/witness-a-new.json"

python3 -m anon_station write \
  --state "$STATE" \
  --ticket-file "$STATE/ticket-a.json" \
  --witness "$STATE/witness-a-new.json" \
  --index 0 --data 'seg-0;'
```

重复同一命令会返回 `"duplicate": true`，段数仍为 1；把 `--data` 改掉则返回 `SEGMENT_CONFLICT`。

继续写入并签收：

```bash
python3 -m anon_station write --state "$STATE" \
  --ticket-file "$STATE/ticket-a.json" --witness "$STATE/witness-a-new.json" \
  --index 1 --data 'seg-1;'

python3 -m anon_station write --state "$STATE" \
  --ticket-file "$STATE/ticket-a.json" --witness "$STATE/witness-a-new.json" \
  --index 2 --data 'seg-2'

python3 -m anon_station deliver --state "$STATE" \
  --ticket-file "$STATE/ticket-a.json" --signoff '值班签收人'

python3 -m anon_station inspect --state "$STATE"
```

## 暂存格状态

`inspect` / `status` 会明确区分：

| 状态 | 含义 | 是否占席位 |
| --- | --- | --- |
| `empty` | 空格 | 否 |
| `reserved` | 已受理的有期限占位，尚无正文 | 是 |
| `writing` | 已写入若干段，仍缺段，可能是半件 | 是 |
| `complete` | 片段齐全，等待最终签收 | 是 |
| `delivered` | 已最终签收并交出成件 | 持有关系已释放，记录仍可见，格子可循环或显式清理 |
| `expired` / `abandoned` | 预约或半件超过明确期限，`reap` 后释放 | 清理后否 |

关键错误码：

- `CABINET_FULL`（退出码 3）：预约模式首问时已满，或无状态模式首段原子分格时已满。
- `REPORT_CHANNEL_MISMATCH`（退出码 4）：回报外层通道名与签名见证不一致。
- `INVALID_TOKEN`（退出码 4）：领位条/凭单/见证伪造或过期。
- `CONFLICT` / `SEGMENT_CONFLICT` / `SLOT_NOT_RELEASABLE`（退出码 5）。
- `CHANNEL_MIGRATION_REQUIRED`（退出码 7）：见证来自另一通道且本单未迁移。

## 无逐人状态模式

```bash
STATE=/tmp/anon-onwrite
rm -rf "$STATE"
python3 -m anon_station init --state "$STATE" --slots 1 --policy onwrite

python3 -m anon_station roundtrip --state "$STATE" --channel cafe --out w.json
python3 -m anon_station ask --state "$STATE" --witness w.json \
  --segments 2 --voucher-out v.json
# 响应中 seat_held=false

python3 -m anon_station write --state "$STATE" \
  --voucher-file v.json --witness w.json \
  --index 0 --data first --ticket-out t.json
```

如果另一个请求已在文件锁内先占了唯一格，这里会返回 `FULL_AT_FIRST_SEGMENT`；此前的凭单不是席位。

## 截止复核席（送件期限异议）

复核席与网关流程相互独立，解决“快关门时送到的匿名图稿，哪一件有资格进入截止复核”。

```bash
python3 deadline_review_demo.py
```

该演示全部通过真实子进程执行，固定时钟（`ANON_STATION_NOW`），含 43 项断言，覆盖：
正常接续基线、甲案（截止前全到、次日组合）、R2 封存追认、乙案（截止前只到一半）、
未授权旁观者、只挪动最后一段到柜时刻的控制对照，以及 Git 旁树核验。

### 席位与证据边界

- **独立密钥**：复核席使用 `review.key`，网关领位条（ticket）与复核委托（commission）互不通用；伪造的同格式 token 返回 `INVALID_TOKEN`。
- **独立掌握规则**：`review-notice` 发布截止时刻、停柜（断线）窗口和获准提异议的窗口，公告带 HMAC；异议只能在窗口内由该单 ticket 持有人立案。
- **案内委托**：`review-commission` 绑定且仅绑定一个 `rid`；对没有立案异议的 rid 发委托返回 `REVIEW_UNAUTHORIZED`（退出码 9）；A 案委托读不到 B 案任何字段。
- **脱敏证据包**：`review-bundle` 只含委托的这一案；图稿正文不出现（仅 sha256），无线路名/出口名（仅路由指纹），相邻人的候领格不出现。
- **四级时序**：占格（`slot_occupancy`）、逐段到柜（`segment_arrivals`）、新线衔接（`line_handoffs`）、最终交齐（`completion`）与次日签字（`final_signoff`）严格分开；**签字时间从不代替到柜时间**。

### 封存点与 Git 旁树

`review-seal` 生成只含哈希与时序的封存清单（HMAC 签名），并把同一份脱敏清单
提交到该案专属的 bare 仓库旁树 `refs/cases/<rid>/seal`（位于 `<state>/review/evidence.git`）。
同案多次封存沿该 ref 追加，blob 可重新取出与本地封存文件双向核验。旁树里没有图稿明文或路由。

### 规则引擎（`review-decide`）

| 规则 | 适用事实 | 结论 |
| --- | --- | --- |
| `R1_REALTIME_COMPLETE` | 实时到段日志证明全部段在截止前到柜；次日才组合/签收不改变该事实 | 受理 |
| `R2_SEALED_RETROACTIVE` | 实时日志复联后才补登（带 `reregistered_after_outage` 标记），而停柜窗口内的有效封存点证明截止前已成完整件 | 受理 |
| 无规则 | 截止时只到一半；封存点不能造出缺段 | 拒绝 |
| 无规则 | 某段真实到柜晚于截止且无补登标记；旧封存点不能把到柜时刻往回改 | 拒绝 |

### 柜面还原

`review-restore` 仅对已获受理（granted）的案件生效，把原单还原回原格的 `complete` 席位；
重复执行幂等，不产生第二件或第二格。被拒案件还原返回 `REVIEW_RULE_CONFLICT`（退出码 10）。
最终 `deliver` 的交付回条新增 `review_admission` 字段，载明受理依据与决定 HMAC。

复核命令一览：

```bash
python3 -m anon_station review-notice     # 发布截止/停柜/异议窗口公告
python3 -m anon_station review-object     # ticket 持有人在窗口内立案
python3 -m anon_station review-seal       # 在馆封存点 + Git 旁树
python3 -m anon_station review-commission # 发案内委托（单一 rid）
python3 -m anon_station review-bundle     # 脱敏证据包
python3 -m anon_station review-timeline   # 四级时序
python3 -m anon_station review-decide     # 规则引擎出受理/拒绝结论（幂等）
python3 -m anon_station review-restore    # 幂等还原柜面席位
```

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试全部使用临时目录，并包含真实子进程并发争抢单格的用例；`tests/test_review.py`
覆盖 R1/R2、半件拒绝、封存点冲突、委托越权、脱敏与 Git 旁树。

## 文件

```text
anon_station/
├── cli.py          # argparse JSON/人类可读命令层
├── channels.py     # 本地模拟通道往返见证与核对
├── service.py      # 预约、迁移、幂等写段、交付、清格、TTL
├── review.py       # 复核席：公告、封存点、Git 旁树、案内委托、R1/R2 规则、幂等还原
├── store.py        # 文件锁、原子 JSON、本地状态初始化
├── security.py     # HMAC token、指纹、0600 私钥/领位条
└── errors.py
demo.py             # 题目情景的端到端断言演示
deadline_review_demo.py  # 截止复核异议的端到端断言演示（甲/乙/旁观者/控制对照）
tests/              # unittest 行为、并发与复核席测试
```

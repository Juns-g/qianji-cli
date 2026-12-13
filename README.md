# qianji-cli

钱迹（Qianji）**非官方**命令行工具，附一个**只读** MCP 服务器。纯 Python 标准库、零第三方运行时依赖（Python ≥ 3.9）。

定位：给自己（以及愿意自担风险的人）一个可脚本化、可审计、默认不会误写的钱迹记账入口——
在 Mac 上直接复用官方钱迹 App 的登录态，所有写操作先 dry-run、确认后才提交，提交后回拉逐字段核验并记录审计日志。

本项目派生自 [BerBai/qianji-mcp](https://github.com/BerBai/qianji-mcp) v1.1.1（MIT），在其查账/统计/写入/只读 MCP 能力之上增加了：

- **凭证来源链**：环境变量 → Mac 官方 App 登录态实时解密（token 不落盘）→ `qianji login` 的 session.json；
- **写操作默认 dry-run**：不加 `--confirm` 绝不发写请求；
- **普通收支关联资产账户**（`--asset`），写后核验资产余额变化；
- **改账支持关联资产的账单**，并核验新旧资产余额；
- **本机审计日志**（`qianji audit`）、**写前去重拦截**、**`bills --cache` 增量缓存**；
- 默认设备画像改为作者账号实测可用的安卓画像（可回退上游画像）。

> ⚠️ **风险声明（请务必阅读）**
>
> - 本项目与钱迹官方无关联，未获授权或背书。钱迹没有公开 API，本项目调用的是**私有接口**，
>   需要模拟客户端画像与请求签名，接口随时可能变更或失效。
> - 使用本项目**可能违反**[钱迹用户协议](https://docs.qianjiapp.com/user_agreement.html)中关于
>   反向工程与未经授权第三方工具的条款。官方发布过[破解行为封禁说明](https://docs.qianjiapp.com/blogs/about_crack.html)，
>   服务端可能识别非官方调用，导致**限流、功能受限、同步异常乃至永久封号**。
> - 写操作会直接改动云端账本（并联动资产余额）。请先备份、先在测试账本验证、保持低频调用。
> - **一切后果由使用者自行承担。** 本软件按 MIT 许可“按原样”提供，不作任何担保。

## 安装

```bash
uv tool install git+https://github.com/Juns-g/qianji-cli
# 或
pipx install git+https://github.com/Juns-g/qianji-cli
```

安装后得到两个命令：`qianji`（CLI）与 `qianji-mcp`（只读 MCP 服务器）。

## 凭证来源

`qianji status` 会显示当前使用的来源（`env` / `plist` / `session`），**从不打印 token**。按以下优先级取第一个可用来源：

1. **环境变量**：`QIANJI_UID` + `QIANJI_TOKEN`（可选 `QIANJI_DEVID`；未给时使用本机 device.json 中的设备 ID）。
   两者必须同时设置，只设一个会直接报错。
2. **Mac 官方钱迹 App 登录态**（仅 macOS，且 App 已登录）：每次调用时从
   `~/Library/Containers/com.mutangtech.qianji.fltios/Data/Library/Preferences/com.mutangtech.qianji.fltios.plist`
   读取加密字段并在内存中解密（AES-256-CTR，纯 Python 实现）。**不写任何文件**；
   解密后的填充校验失败会明确报错（`CREDENTIAL_PLIST`），不会硬解。App 登出后此来源失效。
3. **session.json**：没有上面两者时，运行 `qianji login`（邮箱/手机号 + 隐藏输入密码，只发送 MD5）保存到
   `~/.config/qianji-cli/session.json`（0600；可用 `QIANJI_CONFIG_DIR` 改目录）。`qianji logout` 删除本机会话文件。

可用 `QIANJI_CREDENTIAL_SOURCE=env|plist|session` 强制只用某一来源。

### 设备画像

默认使用作者账号 2026-12 实测可用的安卓画像（`vs=1234`、`vsn=4.5.4`，全部请求头小写、带 `htoken: 1`）。

- `QIANJI_PROFILE=berbai`：回退到上游 BerBai/qianji-mcp v1.1.1 的原画像；
- `QIANJI_PROFILE_<字段>`：单字段覆盖，如 `QIANJI_PROFILE_VSN=4.6.0`、`QIANJI_PROFILE_DEVBRAND=...`
  （可覆盖 pkg/vs/vsn/os/osvs/clang/cregion/timezoneoffset/mk/devbrand/devname）。

## dry-run 与 --confirm

**所有会向服务端写入的命令默认都是 dry-run**：

- 不加 `--confirm`：只打印将提交的载荷摘要与原样 changelist JSON，退出码 0，**不发任何写请求**
  （读请求照常发送，用于解析分类、资产、原账单）。
- 加 `--confirm`：真正提交，随后回拉逐字段核验。
- 危险命令（删除、批量改删、导入、结清等）在 `--confirm` 时还需要 `--yes` 或在交互终端输入 `y`；
  dry-run 时不需要。`--yes` 是“自动化授权”，不是人工确认。
- 每次 `--confirm` 真正发出写请求后，都会向 `~/.local/state/qianji-cli/audit.jsonl`（`QIANJI_STATE_DIR` 可覆盖）
  追加一行：时间、命令、目标 ID、改/删前的原账单、提交载荷、服务端返回的 ID 列表、核验结论。
  日志不含 token/密码/卡号等凭证类字段（uid 会记录）。用 `qianji audit [--limit N] [--json]` 查看。

```bash
qianji add --money 0.01 --category 其它 --asset 示例银行卡 --remark 测试        # 先看载荷
qianji add --money 0.01 --category 其它 --asset 示例银行卡 --remark 测试 --confirm
```

### 资产账户与余额核验

- `add` / `import` 支持 `--asset <名称或ID>`（缺省 `-1` = 不关联资产，与上游行为一致；`import` 也支持行内 `asset` 列）。
- `--confirm` 写入前读取该资产余额，写入并回拉核验账单（含 `assetid`）后再读一次：支出应减少、收入应增加恰好等于金额。
  普通资金账户不符时报 `WRITE_UNCONFIRMED`（账单已落账，**不要重试**，请核查）；外币资产、信用卡/借贷类资产、
  待报销账单等口径无法精确判断时，只报 `balance_verified=false` 并说明原因，不当失败。
- `edit` 支持关联资产的账单（上游会拒绝），可用 `--asset` 改到另一资产或 `-1` 取消关联；
  金额/资产/类型变化时核验旧资产回滚、新资产扣/加。已关联退款/报销的账单仍拒绝编辑；外币账单与带图片的账单可编辑（见「多币种」，原图片默认保留）。

### 多币种

账单 `extra.curr = {ss, sv, bs, bv, ts, tv}`（由作者账号的真实账单只读反推、并用资产余额重算验证）：

| 字段 | 含义 |
|---|---|
| `ss` / `sv` | 来源币种 / 金额（实际输入或商户标价；转账时为转出资产币种与金额） |
| `bs` / `bv` | 写入时的本位币及折算金额（历史统计口径，不随汇率重算） |
| `ts` / `tv` | 资金实际进出资产的币种 / 金额（转账为转入资产；老账单可能没有） |

账单 `money` 的含义：

- **普通收支**（支出/收入/待报销）：`money` = **资产币种金额**。资产币种 = `ss` 时 `money = sv`
  （此时 `ts/tv` 记本位币口径，与官方 App 一致）；否则 `money = tv`（`ts` = 资产币种）。不关联资产时沿用上游：`money = bv`。
- **转账/还款**：`ss/sv` 转出、`ts/tv` 转入；转出资产 −金额（手续费口径同前），转入资产 +`tv`。同币种转账不写 curr。
- **退款**：`sv` 为原消费币种退款额（累计可退按原币判断），`money` 为到账资产币种金额。
- 换算缺省值用 `/currency/listv2` 的 baseprice：汇率 = 两币种 baseprice 之比（HALF_UP 10 位），金额 HALF_EVEN 2 位。
  估算出来的金额会在输出里标 `estimated=true`。
- 余额核验一律按资产币种精确比较，外币资产同样给出 `balance_verified=true/false`。
- 服务端给资产记账时用的是 `curr.tv`（`ts` = 资产币种时），不是 `money`：作者账号实测提交 `money=0.01、tv=0.08`
  的跨币种退款，到账人民币账户 +0.08。本工具始终让两者一致；历史账单里两者不一致的行，`fx-audit` 会单独标出。

真实账号验收（作者账号的测试资产，0.01 级金额，验完已删除并核对余额回到基线）：USD 账户收入/支出、人民币卡刷 USD、
USD→HKD 换汇、CNY→HKD 跨币转账、同币种转账的优惠与手续费口径、外币消费退款到同币种与跨币种账户、外币账单改金额（按历史汇率缩放）。

场景示例（先不带 `--confirm` 看载荷，确认后再加）：

```bash
# 外币账户消费：金额就是 USD，不用 --currency；--base-money 可指定本位币折算
qianji add --money 16.62 --category 餐饮 --asset 美元账户
# 人民币卡刷外币：--money 是 USD 标价，--account-amount 是卡上实际扣的人民币（不给则按汇率估算）
qianji add --money 16.90 --currency USD --category 餐饮 --asset 人民币卡 --account-amount 112.89
# 换汇 / 跨境转账：必须给转入端实际到账（或 --estimate）
qianji transfer --from 港币账户 --to 美元账户 --money 1579.66 --to-amount 200.30 --base-money 1351.06
qianji transfer --from 人民币卡 --to 美元账户 --money 1000 --to-amount 140.12
# 外币退款：--money 按原消费币种，--account-amount 是到账资产币种实际金额
qianji refund --id <原支出ID> --money 45 --account-amount 6.75
qianji refund --id <原支出ID> --money 16.62 --to-asset 人民币卡 --account-amount 111.50
# 改外币账单：只改 --money（原币）时按账单历史汇率等比缩放 tv/bv；也可显式 --account-amount/--base-money
qianji edit --id <账单ID> --money 33.80
qianji edit --id <账单ID> --asset 港币账户 --account-amount 130.00   # 改到不同币种资产需给新资产金额或 --estimate
# 只读视图
qianji assets --fx                 # 原币余额、折本位币、按币种合计、总计（区分不计入总资产/负债）
qianji fx-audit [--asset 美元账户]  # 按账单重算余额 vs 实际余额（全量拉账单）
```

外币账户余额校准建议：先 `fx-audit` 找出差额非 0 的资产；差额可能来自不生成账单的余额校准、含义未确认的账单类型
或历史录入口径（例如早期跨币种退款 `money` 记成了原币金额），本工具不下结论。确需校准时在官方 App 里直接改余额，
或用 `asset-edit --money`，不要用记账去“凑”余额。

### 对账写回：平账、批量计划、关联账单

**平账 `balance-set`**：把资产调到目标余额（资产币种）。

```bash
qianji balance-set --asset 人民币卡 --to 1012.50                  # 默认 bill 模式：生成平账账单
qianji balance-set --asset 美元账户 --to 480 --remark 对账单        # 外币资产按资产币种记
qianji balance-set --asset 现金 --to 200 --mode silent             # 只改余额，不生成账单
```

- `--mode bill`（默认，同官方 App「改余额并生成账单」）：差额 >0 记收入、<0 记支出，`extra.flag=1`（不计收支），
  备注 `平账(旧 ~ 新)` + `--remark`；外币资产按资产币种写；写后核验余额恰为目标值。`--category` 可指定分类。
- `--mode silent`：`/asset/submit` 直接改余额，不生成账单；输出如实报告 `extra.initmoney` 是否被服务端改动。
- 差额为 0 时什么都不做；dry-run 显示 旧余额 → 目标 / 差额 / 将提交的载荷。
- `add`/`import` 新增 `--flag`（1 不计收支、2 不计预算、3 两者；import 也支持行内 `flag` 列）。

**批量计划 `apply`**：每行一个 JSON 操作，字段名同 CLI 参数（`account_amount` 与 `account-amount` 均可）：

```jsonl
{"op": "add", "key": "2026-12-01-coffee", "money": "28.00", "category": "餐饮", "asset": "人民币卡", "remark": "咖啡"}
{"op": "refund", "key": "r-123", "id": "<原支出ID>", "money": "45", "account_amount": "6.75"}
{"op": "balance-set", "key": "bal-usd", "asset": "美元账户", "to": "480"}
```

```bash
qianji apply plan.jsonl                       # 整份 dry-run：逐行载荷 + 预期余额变化 + 按资产汇总
qianji apply plan.jsonl --confirm             # 串行执行，每笔复用各命令自身核验，结果写 journal
qianji apply plan.jsonl --confirm --yes       # 计划里有 delete/refund-delete 时必须另加 --yes
```

- 支持的 op：`add edit delete refund refund-edit refund-delete transfer repay balance-set`。
- journal 缺省在 state 目录 `apply-<计划名>.journal.jsonl`（`--journal` 可改）；重跑同一计划时跳过已成功的 key，
  上次结果为 `unconfirmed`（已发写请求但未确认）或 `mismatch`（核验/余额不符）的 key 会停下要求人工处理，**绝不自动重试**；
  人工确认后把该行 `status` 改为 `ok` 或删除该行再运行。
- 任一笔失败或余额不符即停止（默认），并列出已完成/未执行清单；`--keep-going` 只对“未发出写请求就失败”的行继续。
- 每笔 add 照常做 7 天同额同备注同日去重；每笔 `--confirm` 写入照常写审计日志。
- dry-run 的预期余额变化是各行独立估算，不叠加前序操作（例如先 add 再 balance-set 时，后者的差额按当前余额算）。

**已关联退款/报销的账单**：`edit` 现在允许只改 `--remark/--category/--date/--tags/--flag`（不改金额、资产、类型、币种、图片）。
提交时实时回拉原账单并把 `extra` 中的 `rfds/bxs/refundsid/curr` 等关系字段**原样（含数字类型）**回写，回拉核验关系字段、
金额、资产、类型不变，并对比写前写后全部资产余额不变。改金额/资产/类型仍报 `RELATED_BILL`。暂不支持改账本。

**退款修改与删除**：

```bash
qianji refund-edit --id <退款ID> --money 35          # 改原币退款额；到账额按原退款比例缩放（或 --account-amount）
qianji refund-edit --id <退款ID> --to-asset 现金 --account-amount 5.00 --remark 改到现金
qianji refund-delete --id <退款ID> --confirm --yes   # 危险命令
```

- `refund-edit` 走 `/bill/refund2` 并在 `v` 里带 `billid`；累计可退按原币校验并排除本退款自身；核验退款行、父账 `rfds`、新旧到账资产余额。
- `refund-delete` 用 `bill/syncall` dellist 删退款行，核验退款消失、到账资产余额回滚，并报告父账 `rfds` 是否由服务端同步移除
  （`parent_rfds_cleaned`；作者账号实测服务端会同步移除，其他退款保留）。
- `refund` 总是显式提交到账资产（缺省为原账资产）：服务端在 `refund2` 不带 `assetid` 时，退款不入任何资产（`assetid=-1`），
  不会自动回到原账户。

真实账号验收（v0.3.0，测试资产，验完全部删除）：`balance-set` bill 模式（CNY 收入/USD 支出）与 silent 模式（initmoney 不变）、
已退款账单改备注（三笔退款关系与金额不变）、`refund-edit` 改到账资产与金额、`refund-delete`（父账 rfds 被服务端清理）、
`apply` 失败即停 → 修计划重跑跳过已成功 key。

### 账单图片

- `add --image PATH`（可重复，最多 6 张）；`edit --image PATH` 追加、`edit --clear-images` 清空（可同用：先清空再追加），
  原有图片默认保留。只接受 JPEG/PNG/WEBP（按文件头识别），单张 ≤ 10MB，不缩放不压缩。
- dry-run 不申请上传凭证、不上传，只列出将上传的文件名/大小/类型，账单载荷里用 `<待上传:文件名>` 占位。
- `--confirm` 时先 `/common/uploadtoken`（dt=1，桶 `qianjibillimage`，华南 z2）取凭证、逐张上传七牛（默认 `https://up-z2.qiniup.com`，
  `QIANJI_QINIU_UPLOAD_URL` 可改为允许列表内的其他七牛 z2 上传域名），key 与官方 App 一致为 32 位 hex，拿到全部 key 后再提交账单，回拉核验 `images`。
  上传或提交失败时报错里列出已上传的 key，不自动重试（已上传的图片不会自动清理）。
- `qianji bill-image <账单ID> [--size origin|md|small]`（只读）：输出 `https://billimg.qianjiapp.com/<key>!<样式>`，
  样式 origin/md/small 对应 `webporigin`/`webpmd640`/`webpsmall240`（实测均返回 webp）；`QIANJI_IMAGE_URL_TEMPLATE`
  （占位符 `{key}`/`{size}`/`{style}`）可覆盖。

### 写前去重

`add` 带 `--remark` 时，提交前会在近 7 天（按服务端变更水位）的账单里查找同金额、同备注、同日的记录：
`--confirm` 时若存在则拒绝写入（`DUPLICATE_SUSPECT`），确认不是重复请加 `--allow-duplicate`；dry-run 时只警告。

### 增量缓存（只读）

`qianji bills --cache` 在 state 目录保存 `syncv2/pull` 的原始账单与服务端下发的 `lasttimes` 水位，
下次只拉增量（翻页游标与水位一律原样回传服务端值，不在本地自增）；`--cache-rebuild` 丢弃旧缓存全量重建。
缓存只用于读，写入核验永远实时回拉。

## 命令总览

> 下面除个别示例外省略了 `--confirm`：写命令不加 `--confirm` 时都只 dry-run。

```bash
qianji status                                   # 凭证来源、登录态与账本
qianji books                                    # 账本列表
qianji bills --month 2026-11                    # 某月账单
qianji stats --month 2026-11                    # 某月收支统计
qianji stats --from 2026-01-01 --to 2026-03-31  # 区间统计
qianji budget --month 2026-11                   # 预算与剩余
qianji categories                               # 分类层级
qianji add --money 12.50 --category 餐饮 --asset 示例银行卡          # dry-run：只打印载荷（含 assetid）
qianji add --money 12.50 --category 餐饮 --asset 示例银行卡 --confirm  # 真正写入，回拉核验 + 资产余额核验
qianji add --money 8000 --category 工资 --income --book 日常收支
qianji add --money 99 --category 交通 --reimbursable   # 记一笔待报销支出
qianji edit --id <账单ID> --money 15.00 --confirm         # 改账（支持关联资产的账单）
qianji edit --id <账单ID> --asset 现金 --confirm           # 改关联资产（-1 取消关联），核验新旧资产余额
qianji delete --id <账单ID> --confirm --yes     # 删账（不可恢复；危险命令需 --yes 或交互 y）
qianji refund --id <支出ID> --money 4.00        # 退款（可部分退）
qianji reimburse --id <待报销ID> --money 99     # 报销
qianji add --money 100 --currency USD --asset 美元账户 --category 餐饮   # 外币账户直接记 100 美元（见「多币种」）
qianji add --money 100 --currency USD --base-money 668 --category 餐饮  # 以实际结算额为准
qianji currencies                               # 币种表与汇率
qianji import --file bills.csv --asset 现金     # CSV 批量导入（见下；先 dry-run，再 --confirm）
qianji bills --cache --month 2026-12            # 本地增量缓存读账单
qianji audit --limit 10                         # 查看本机审计日志
qianji balance-set --asset 现金 --to 200         # 平账（见下）
qianji apply plan.jsonl                         # 批量计划（见下）
qianji assets                                   # 资产账户与余额
qianji asset-add --name 现金钱包 --money 100    # 新建资产（写入后自动核验）
qianji asset-edit --id <资产ID> --money 250     # 改资产余额/名称等
qianji asset-delete --id <资产ID>               # 删资产
qianji asset-hide --id <资产ID>                 # 隐藏资产（asset-show 恢复）
qianji batch-modify --ids <ID1,ID2> --category <分类ID>   # 批量改账（仅本人账单）
qianji batch-delete --ids <ID1,ID2>             # 批量删账（仅本人账单）
qianji savings                                  # 存钱计划（只读）
qianji repeats                                  # 周期记账任务（只读）
qianji installments                             # 分期计划（只读）
qianji transfer --from <转出资产ID> --to <转入资产ID> --money 100   # 转账（--fee/--discount 可选）
qianji repay --from <还款资产ID> --to <信用卡资产ID> --money 500        # 信用卡还款
qianji category-add --name 宠物                 # 新建支出一级分类
qianji category-add --name 猫粮 --parent 宠物   # 新建子分类
qianji category-edit --id <分类ID> --name 宠物用品        # 改分类
qianji category-delete --id <分类ID>            # 删分类
qianji tags                                     # 标签组与标签
qianji tag-group-add --name 场景                # 新建标签组
qianji tag-add --name 出差 --group 场景 --color "#FF0000" # 新建标签
qianji debts                                    # 借入/借出
qianji loan-add --name 张三 --money 1000 --direction borrow --start 2026-12-01 --end 2027-03-01  # 新建借入
qianji loan-finish --id <借贷ID>                # 借贷结清
qianji search --keyword 拉面                    # 关键词搜索账单（本地）
qianji export --file bills-out.csv              # 导出账单 CSV（本地，文件权限 0600）
qianji duplicates                               # 重复账单检测（本地）
qianji category-add-multiple --names 宠物,旅行,数码   # 批量建分类
qianji category-move --id <子分类ID> --parent <父分类ID>  # 子分类迁移
qianji category-level --id <分类ID>             # 子分类升为一级（--parent 则降级）
qianji category-delete-check --id <分类ID>      # 删分类前检查
qianji asset-info --id <资产ID>                 # 资产详情
qianji asset-reorder --ids <资产ID1>,<资产ID2>  # 资产排序
qianji book-hide --book <账本ID>                # 隐藏账本（book-show 恢复）
qianji book-members --book 日常收支             # 共享账本成员
qianji saving-create --name 旅行基金 --total 3000   # 新建存钱计划（--mode fixedAmount 为定额周期型）
qianji saving-deposit --id <计划ID> --money 100 # 存钱计划存入
qianji repeat-create --money 9.99 --category 餐饮 --type month --values 1 --start 2027-01-01  # 新建周期记账任务（会员功能）
qianji repeat-toggle --id <任务ID>              # 周期任务开关
qianji installment-create --asset <信用卡资产ID> --money 1200 --category 餐饮 --count 12 --start 2027-01-01  # 新建分期计划
qianji installment-delete --id <分期ID>         # 删除分期计划
qianji budget-set --money 3000 --month 2026-11  # 设置总预算（会员功能；--category 分类名 = 分类预算）
qianji budget-delete --category <分类ID> --month 2026-11  # 删除一条分类预算
qianji cards                                    # 用户卡片（只读；cards/card-add/card-edit 默认脱敏）
qianji cards --show-sensitive                   # 显示完整卡号（仅 TTY + 二次确认）
qianji advanced import-platforms                # 第三方导入平台全表（只读，服务端下发）
qianji advanced import-template --out tpl.csv   # 获取官方 13 列导入模板（推荐写文件）
qianji advanced import-template --raw > tpl.csv # 非 TTY stdout 必须显式 --raw
qianji advanced import-file --file tpl.csv --pt 模板导入  # 第三方导入（--confirm 时会显示文件/资产/平台和七牛上传提示）
qianji advanced import-delete-pack --id <包ID>  # ⚠ 删包会连带删除该包全部账单，不可恢复
qianji login-records                            # 登录记录（只读）
qianji profile                                  # 个人资料（只读）
```

- 不带 `--book` = 全部账本合计；`--book 账本名或 bookid` 只看单个账本。
- 除 `login` / `logout` 外，所有命令支持 `--json`。
- 写目标优先用 ID；名称命中多个账本/资产/分类时会拒绝执行并要求改用 ID。
- 高级/维护命令可用 `qianji advanced <command>` 访问（只是命名空间别名，不是权限边界）。

CSV 导入格式（首行表头，除 date/money/category 外均可留空）：

```csv
date,type,money,category,remark,currency,base_money,book,asset
2026-12-01,支出,12.50,餐饮,午饭,,,,示例银行卡
2026-12-02,支出,100,餐饮,美元餐,USD,,,
2026-12-03,收入,8000,工资,,,,,
```

type 可填 支出/收入/待报销；currency 给出时 money 为原币金额；book/asset 列可逐行指定。全部行校验通过才提交，任一行有误整体放弃并逐行报因。

## MCP（永久只读）

`qianji-mcp` 是 stdio MCP 服务器，凭证来源链与 CLI 相同。客户端以只读模式构造：任何非只读接口在发送前即被拒绝，
MCP 不列出、不执行任何写工具。默认 `core` 工具集（status、books、bills、categories、budget、stats、assets、tags、
currencies、search_bills、find_duplicates），设置 `QIANJI_MCP_TOOLSET=full` 额外暴露 debts、saving_plans、
repeat_tasks、installments、asset_info。

```json
{
  "mcpServers": {
    "qianji": { "command": "qianji-mcp" }
  }
}
```

MCP 返回的账单/资产等数据会进入 MCP 客户端与模型上下文，请只在可信客户端中使用。

## 随包 skill

`qianji skill install` 把随包的 agent 使用手册安装到 `$CODEX_HOME/skills/qianji`（缺省 `~/.codex/skills`；Claude Code 可用 `--target ~/.claude/skills`），
`qianji skill status|path|print|uninstall` 管理。

## 已知限制

- 普通收支之外的复杂账务（转账/还款/退款/报销/分期/存钱/周期记账等）沿用上游实现与其核验逻辑；
  其中只有部分在作者账号上验证过，余额口径详见各命令输出。
- 不支持账本创建、改密码。
- 外币报销（type 21）沿用上游实现，未按多币种建模；账单类型 4/7/11 的余额含义未确认，`fx-audit` 不计入。
- `batch-modify` 不支持改资产。
- 性能：分类解析只读 `/category/listv2`；改/删账查原账单依次用本机 `bills --cache` 缓存（增量刷新）→ 近 14 天变更窗口 → 全量；
  写后核验先拉近 1 小时变更窗口，缺失才按账本全量回拉。
- 会员功能（预算、多账本、共享账本、周期记账等）由服务端判定，客户端对普通用户会提前拦截。
- 协议细节：带 `utoken` 的请求，服务端按**全小写**头名校验，大小写不符会被误报为 `ec=8888`「版本太旧」。

## 开发与测试

```bash
uv run --python 3.13 --with pytest python -m pytest -q
uv run --python 3.9  --with pytest python -m pytest -q
```

测试全部离线（假传输层），不连真实钱迹、不碰真实账号。

## 致谢与来源

- 感谢 [BerBai/qianji-mcp](https://github.com/BerBai/qianji-mcp)：本项目以其 v1.1.1 为起点（MIT），
  原版权与许可保留在 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 外币退款模型参考 [Nevery-qiao/qianji-agent](https://github.com/Nevery-qiao/qianji-agent)（MIT），换算规则参考 fangzhengjin/qianji-mcp（MIT）。
- 账单图片上传流程改编自 [ljq29/MCP_qianji](https://github.com/ljq29/MCP_qianji)（MIT），声明见 THIRD_PARTY_NOTICES.md。
- 上游声明的 `fangzhengjin/qianji-mcp`（MIT）行为参考声明一并保留。
- 来源边界（不含 APK、反编译产物、官方客户端源码或无许可证仓库代码）见 [PROVENANCE.md](PROVENANCE.md)。

## License

[MIT](LICENSE)。MIT 只覆盖维护者有权授权的代码，不授予钱迹服务、账号、接口、商标或官方素材的任何权利。

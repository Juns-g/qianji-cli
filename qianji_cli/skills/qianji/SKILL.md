---
name: qianji
description: >-
  钱迹（Qianji）记账 CLI 操作手册。当用户要用 qianji 命令查询账本/账单/分类/预算/资产，
  或需要记账、改账、删账、退款、报销、转账、批量导入、设置预算时使用。
  也用于判断某个需求该走只读 MCP 还是写入 CLI。不适用于：调用钱迹官方 API、
  开发 qianji-cli 源码（那是仓库开发任务，不是使用任务）、一般理财建议、
  非钱迹账本，或未安装本 CLI 的纯咨询场景。
metadata:
  author: "Juns-g（派生自 BerBai/qianji-mcp 的 skill）"
  version: "0.3.0"
---

# qianji CLI 使用手册

本 skill 只讲"跨命令的使用知识与安全规则"。每个命令的具体参数以 `qianji <cmd> --help` 为准，不要凭记忆拼参数。

## 1. 先选通道：MCP 还是 CLI

- **只读查询**：如果当前会话已经暴露了 `qianji-mcp` 的只读工具，优先调用这些工具；
  MCP 工具不可用时，再用 `qianji` 的只读子命令。**不要为了查账直接启动 `qianji-mcp` 服务器**
  （它是长驻进程，前台运行会挂住）。
- **任何写入**（记账、改账、删账、退款、转账、预算、分类/资产/标签变更）→ 只能走 CLI，MCP 永久只读。
- 用户只说"查一下"时不要顺手写库；写操作必须来自用户的明确意图。

## 2. 前置条件：登录态

1. 先跑 `qianji status` 确认登录态与**凭证来源**（`env` / `plist` / `session`），顺带拿到账本列表。
   凭证优先级：`QIANJI_UID`+`QIANJI_TOKEN` 环境变量 → macOS 上官方钱迹 App 的登录态
   （每次实时解密，不落盘）→ `qianji login` 保存的 session.json。
2. 都没有时，**让用户自己在 Mac 钱迹 App 登录，或在终端运行 `qianji login`**。`login` 用 `getpass` 隐藏输入密码，
   项目纪律：agent 不代输密码、不把密码写进命令行/环境变量/日志。
3. **登录失效**：不要把写操作反复重试。提示用户先 `qianji logout`（只删本机会话，不撤销上游 token），
   再由用户 `qianji login` 重新登录。
4. **多账本**：读命令不传 `--book` 可能覆盖全部账本；写命令不传 `--book` 会落到默认账本语义。
   账号有多个账本且用户未指定时，必须询问目标账本并显式传 `--book`，不得自行推断。

## 3. 安全铁律

**所有写命令默认 dry-run**：不加 `--confirm` 时只打印将提交的载荷（含 changelist JSON），
不发任何写请求、退出码 0（读请求照常，用于解析分类/资产/原账单）。先 dry-run 给用户看，
用户确认后再加 `--confirm` 执行。每次 `--confirm` 写入会追加到本机审计日志（`qianji audit`）。

`--confirm` 真正提交时还需要交互确认（或 `--yes`）的危险命令（与 CLI 的 `_DANGEROUS_COMMANDS` 一致）：

- **破坏性/不可逆写入**：`delete`、`batch-modify`、`batch-delete`、`budget-delete`、
  `category-delete`、`asset-delete`、`tag-delete`、`tag-group-delete`、`tag-archive`、
  `upgrade-reimbursement`、`cancel-reimburse`、`saving-delete`、`saving-cancel-deposit`、
  `repeat-delete`、`repeat-reset`、`installment-delete`、`installment-prepay`、`card-delete`、
  `import-delete-pack`、`import`、`import-file`、`loan-finish`
- **账号级/敏感操作**：`book-invite-code`、`book-info-by-code`

规则：

- 危险命令带 `--confirm` 但非交互且不加 `--yes` 会直接失败并输出 `[CONFIRM_REQUIRED]`；
  `book-info-by-code` 等非写入敏感命令始终需要确认。
- `--yes` 是"自动化授权"，**不是人工确认**；只有用户明确授权本次自动化操作时才加，
  否则先把要执行的内容列给用户确认。
- 删除类操作不可恢复。执行前先用 `--json` 查询并回显目标（ID、金额、备注、日期），确认无误再删。
- `import-file` 会先把文件上传到第三方存储再提交导入；`saving-delete --delete-bills`
  会连带删除关联账单。
- **敏感值**（密码、验证码、银行卡号、邀请码）只允许 stdin/TTY 隐藏输入
  （如 `--cardno-stdin`/`--code-stdin`），不写进命令行参数、脚本、日志或聊天记录；
  除非用户明确要求且环境安全，不要使用 `--show-sensitive`。

## 4. 标准写入流程

1. **查语境**：`qianji books`、`qianji categories`（写账前确认分类与账本），必要时 `qianji bills --json` 找目标 ID。
2. **预演**：先不带 `--confirm` 跑一次，把 dry-run 载荷（金额、分类、`assetid`、账本、备注）给用户确认。
3. **执行**：加 `--confirm`（危险命令再加 `--yes` 或交互 y），尽量加 `--json`。
   `add` 带 `--remark` 时，近 7 天已有同金额同备注同日账单会被拒绝（dry-run 只警告），
   确认不是重复再加 `--allow-duplicate`。
4. **核验**：以输出中的结构化字段为准（`verified`/`balance_verified`/`status`/`confirmed` 等），**退出码只是辅助**。
   关联资产（`--asset`）的记账/改账会额外核验资产余额；`balance_verified=false` 时要如实转告原因
   （外币/信用卡口径未知等），普通资金账户余额不符会以 `WRITE_UNCONFIRMED` 报错。
   退出码 0 只表示命令流程完成——部分命令（如 `import-file`、`saving-*`、`installment-*`、
   `import-delete-pack`）在未能回拉核验时仍可能返回 0。
5. **如实报告**：`verified` 不为 true 时，报"已提交但未确认/待核对"，绝不谎称成功。
6. **结果不明时**：遇到 `WRITE_UNCONFIRMED`、超时、连接中断或上游结果不明，不要直接重试写操作；
   先用 `bills --json` 等只读命令确认是否已经落账，再决定下一步。

## 5. 输出与解析

- 需要程序解析时加 `--json`；业务错误（`QianjiError`）在 `--json` 下通常以 JSON 输出到 stderr，
  参数解析错误等仍可能是普通文本。
- 金额输入、校验与核验优先使用字符串/Decimal；部分历史接口载荷仍使用 JSON 数字（float），
  不要据此自行做浮点金额运算或四舍五入。
- `bills --limit` 控制条数（`--limit 0` 为全部，默认 50）；`search --limit` 同样生效
  （`0` 表示全部）。`search --json` 中 `count`/`total` 是总命中数，`returned` 是实际返回条数，
  `truncated` 表示结果是否被截断。

## 6. 批量导入

- **`import`**：本地解析 CSV 后直接写账单，默认使用这一条。
- **`import-file`**：先把文件上传到七牛/钱迹第三方存储，再提交导入包；
  只有用户明确要求平台导入并确认上传时才使用。
- CSV 必需列：`date,type,money,category`；可选列：`remark,currency,base_money,book,asset`；
  行内 `book`/`asset` 优先于 `--book`/`--asset`。
- 不加 `--confirm` 时 `import` 只预演整批载荷；加 `--confirm` 才真实创建账单。
- `import` 会在写入前做整表校验，校验不通过则整体放弃（不会进入写入阶段）。

## 6.5 对账写回

- **平账**：`balance-set --asset X --to <目标余额>`；默认生成 `flag=1` 平账账单（备注 `平账(旧 ~ 新)`），
  `--mode silent` 只改余额不记账。先 dry-run 把“旧余额 → 目标 / 差额”给用户确认。
- **批量**：多笔写入优先写成 JSONL 计划用 `apply plan.jsonl` 先整份 dry-run，用户确认后 `--confirm`；
  含删除时另加 `--yes`。遇到 `blocked`/`unconfirmed`/`mismatch` 不要改 journal 绕过，先让用户核查。
- **已退款/报销的账单**：只能改备注/分类/日期/标签/flag；改金额请改退款本身（`refund-edit`），
  删退款用 `refund-delete`（危险命令），并把输出里的 `parent_rfds_cleaned` 如实告诉用户。

## 7. 常见语义坑

- **`budget-set`**：底层 `/budget/submitv2` 是全量替换接口，但 `qianji budget-set` 会自动先拉取
  当前预算集合、合并本次修改后整集提交——只改目标总预算/分类预算，其他预算不会被清空。
  删除单条预算用 `budget-delete`；可先 `qianji budget --month <YYYY-MM> --json` 查看现状。
- **`--tags`**：完全不传表示保留原标签；传不含标签 ID 的值（通常写成 `--tags ""`）表示清空。
- **分类/账本参数接受"名称或 ID"**：名称有歧义时先查 `categories`/`books` 用 ID。
- **`--flag` 是位掩码**：1 = 不计收支，2 = 不计预算，可叠加（如 3）。
- **多币种**（README「多币种」有完整模型）：关联资产的账单 `money` = 资产币种金额。
  - 外币账户消费：`add --asset 美元账户 --money 16.62`（不给 `--currency`，金额就是资产币种）。
  - 人民币卡刷外币：`--currency USD --money <标价> --account-amount <卡上实际扣款>`；不给 account-amount 会按汇率估算并标 `estimated=true`，应告诉用户。
  - 跨币种 `transfer`/`repay` 必须给 `--to-amount`（转入实际到账）或 `--estimate`。
  - 外币 `refund`：`--money` 按原消费币种；到账资产币种不同时必须给 `--account-amount` 或 `--estimate`；`--to-asset` 可换到账资产。
  - `edit` 外币账单：`--money` 是原币金额，tv/bv 按历史汇率缩放；改到不同币种资产需 `--account-amount` 或 `--estimate`。
  - 只读：`assets --fx` 看折算汇总，`fx-audit` 看按账单重算余额的差额（只提示，不下结论）。
- **`edit` 未提供的字段保持原值**；`--income`/`--expense` 切换类型时必须同时给 `--category`。
  `edit --asset <名称或ID|-1>` 可改关联资产；外币、已关联退款/报销的账单仍拒绝编辑。
- **图片**：`add --image PATH`（可重复，≤6）、`edit --image PATH`（追加）/`--clear-images`；
  只收 JPEG/PNG/WEBP ≤10MB。dry-run 不上传；`--confirm` 先上传再提交，失败时报错里的已上传 key 不要拿去重试。
  `bill-image <ID>` 只读列出图片 key。
- **金额**：账单 `add`/`edit` 最多两位小数且必须大于 0；资产金额允许 0，
  信用卡类资产允许负数——不要把账单规则套到所有命令。

## 8. 命令索引

- 命令全集以 `qianji --help` 为准；高级/维护命令以 `qianji advanced --help` 为准。
- 常用入口：`status` `books` `bills` `categories` `budget` `add` `import` `edit` `delete` `stats` `audit` `balance-set` `apply` `refund-edit` `refund-delete`。
- skill 自身管理：
  - `skill path` / `skill print`：查看随包路径 / 输出内容。
  - `skill install [--method auto|link|copy] [--force] [--target DIR]`：
    默认 `auto`（macOS/Linux 软链到包内目录，随 CLI 升级自动更新；Windows 或软链失败时复制）。
    `--force` 安全替换，真实目录会先备份；非 qianji 管理的外部软链拒绝覆盖。
  - `skill status [--json]`：查看安装方式、来源、版本、哈希一致性与是否悬空。
  - `skill uninstall`：只卸载 qianji 管理的安装。
  - 生命周期：卸载 CLI 前先 `qianji skill uninstall`；换 Python / 重建环境后用 `skill status` 检查，
    必要时 `skill install --force` 修复。

## 9. 禁止事项

- 不代用户输入密码/验证码；不把敏感值写进命令、脚本或日志。
- 不用 `--yes` 替代用户确认；不跳过 dry-run 直接 `--confirm`。
- 不以退出码 0 当作"写入已核验"；以 `verified` 等结构化字段为准。
- 不在生产账本上"试跑"导入。
- 不为查账直接启动 `qianji-mcp` 服务器。
- 不在一次调用里混合多个不相关写操作；拆开执行、逐条核验，便于定位失败。

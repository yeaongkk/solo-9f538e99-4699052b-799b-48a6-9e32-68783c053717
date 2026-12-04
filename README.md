# 共享制品盘 · 目录移交台

同一数据卷上的多个制品项目通过**硬链接**共用文件。本服务提供 Flask 网页，
查看各项目配额/用量，并把制品目录在项目之间移交。

## 计费模型

- 项目用量 = 项目目录下所有可达**常规文件**按 `(st_dev, st_ino)` 去重后的
  `st_size` 之和。同一 inode 在一个项目内无论有多少个硬链接，只计一次逻辑字节。
- 跨项目的硬链接各自独立计费（两个项目都看得到这份文件），但磁盘只占一份。
- 符号链接不计入（不拥有本卷字节）。

### 小文件多场景下的有界内存核算

制品盘上小文件数量很大，刷新用量（`GET /api/projects` 会遍历每个项目根目录
及其每个子目录）和移交（一次请求最多 6 次遍历）都不能把全部 inode 明细留在
内存里。核算层 `app/billing.py` 把文件分成两类：

- **单链接文件（`st_nlink == 1`）**：全文件系统中只有一个目录条目，不可能
  重复计费，因此不需要去重表。其 inode 计费明细（dev/ino/size/path）在内存中
  按批保留，**每次核算遍历同时保留的明细最多 1024 条**；攒满 1024 条就把该批
  以 JSON Lines 追加写入**计费临时文件**，随后清空内存窗口。
- **多链接文件（`st_nlink > 1`，即硬链接）**：数量通常很少，去重映射
  `(dev, ino) -> size` 保留在内存中；移交时用它求目标项目已持有 inode 的交集，
  完成共享免计与来源残留链接计费。

计费临时文件默认放在 `/tmp/artifact-billing`（容器可写层，**在制品卷
`/data` 之外**），每个核算遍历一个独立的 `billing-*.jsonl`，遍历结束（成功或
异常）即在 `finally` 中删除；进程启动时还会清理上一次运行可能残留的
`billing-*.jsonl`。

每次请求通过 `BillingMeter` 汇总所有遍历的峰值，网页移交回执与 `/api/projects`
每个项目的 `accounting` 字段都给出：

| 字段 | 含义 |
| --- | --- |
| `single_link_detail_peak` | 本次请求/项目核算中，内存同时保留的单链接明细**峰值条数**（上限 1024） |
| `billing_temp_peak_bytes` | 本次请求/项目核算中，计费临时文件的**峰值总字节数** |
| `mem_detail_limit` | 实际生效的内存明细上限（默认 1024） |
| `single_link_details_total` / `spill_records_total` | 单链接明细总数 / 溢出到临时文件的条数 |
| `accounting_walks` | 本次汇总的核算遍历次数 |
| `billing_tmp_dir` / `billing_tmp_outside_volume` | 临时目录及其是否位于制品卷外 |

移交响应顶层同时提供 `single_link_detail_peak`、`billing_temp_peak_bytes`
（以及 `single_link_mem_peak`、`temp_file_peak_bytes` 等别名），网页成功回执
末尾直接显示这两个峰值。

### 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ARTIFACT_ROOT` | `/data` | 制品根目录，其下为 `projects/` 与 `config/quotas.json` |
| `QUOTA_FILE` | `$ARTIFACT_ROOT/config/quotas.json` | 配额文件 |
| `BILLING_TMP_DIR` | `/tmp/artifact-billing` | 计费临时文件目录，必须在制品卷外；若被配到 `ARTIFACT_ROOT` 内会自动改回系统临时目录 |
| `BILLING_MEM_DETAIL_LIMIT` | `1024` | 每次遍历内存中单链接明细条数硬上限（可用别名 `BILLING_DETAIL_MEM_LIMIT`） |
| `BILLING_TMP_MAX_BYTES` | 未设置 | 每次遍历溢出字节的逻辑预算上限；超过即中止并报 `billing_temp_space`，用于演练临时空间不足（也可用 `BILLING_TEMP_MAX_BYTES` 等别名） |

真实文件系统写满（`ENOSPC`/`EDQUOT`/`EROFS`）同样被映射为 `billing_temp_space`。

## 移交语义

1. **核算阶段不持锁**：流式遍历来源目录统计 inode/字节（明细有界、溢出落盘），
   期间其他项目（甚至同一目标项目）的小目录移交可以正常完成。
2. **提交阶段**取短临界区（全局提交锁 + 按项目名排序的项目锁，杜绝死锁），
   并按**提交时的实际盘面状态**重新核算，而不是沿用核算时的结果：
   - 目标已存在同名目录 → `name_conflict`（HTTP 409），原目录留在来源项目；
   - 移交后预计用量 > 目标配额 → `quota_exceeded`（HTTP 409），原目录留在来源项目；
   - 计费临时空间不足 → `billing_temp_space`（移交接口 HTTP 409；刷新接口
     HTTP 507），在 rename 之前中止，原目录留在来源项目；
   - 目标已持有的 inode（硬链接共享）自动从增量中剔除（`shared_bytes`）。
3. 检查通过后用同卷 `rename(2)` 移动目录——硬链接全部保留；移动后再次独立遍历
   目标项目核对用量：不一致或复核核算本身失败时，**自动 rename 回来源目录**
   （`details.rolled_back=true`）并返回 `verification_failed` /
   `billing_temp_space`。
4. 移动后若来源项目仍持有被移动 inode 的硬链接（例如 `source/keep/` 里的
   链接），来源重新遍历后这些 inode 仍计入来源用量；回执新增
   `source_residual_inodes` / `source_residual_bytes` 明确这部分继续计费的量。

原接口的既有字段（`usage_bytes`、`unique_inodes`、`file_entries`、
`delta_bytes`、`shared_inodes`、`shared_bytes`、`before`、`after`、事件结构等）
含义与名称保持不变，新增字段均为附加。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 命名卷 `artifact-data` 挂载到容器 `/data`，三个样例项目和它们共享的硬链接
  都在这一个卷上，保证移交是同文件系统 rename。
- 计费临时目录 `/tmp/artifact-billing` 在容器可写层，不在该命名卷上；临时
  文件用后即删。
- 容器启动时 `entrypoint.sh` 幂等执行 `scripts/init_data.py` 预置样例数据，
  然后用 gunicorn（1 worker / 8 线程）启动服务。单进程保证进程内锁即为权威
  锁，线程提供真实并发。
- `entrypoint.sh` 在带参数时直接执行该命令，因此也可以在容器内跑测试：

```bash
docker compose run --rm artifact-console python /app/scripts/selftest.py
docker compose run --rm artifact-console python /app/scripts/scale_check.py --files 50000
```

样例项目（配额可在 `scripts/init_data.py` 调整，写入 `/data/config/quotas.json`）：

| 项目 | 配额 | 预置内容 |
| --- | --- | --- |
| project-a | 8 MiB | blueprints/、shared-assets/（logo、font） |
| project-b | 6 MiB | builds/、shared-assets/（与 a 共享 logo/font 的硬链接） |
| project-c | 3 MiB | releases/（含指向同一 logo inode 的第三个硬链接） |

启动后在原网页上：刷新卡片可看到每个项目“本次刷新核算”的峰值条数/临时字节；
对任意目录点“选择移交”并提交，成功回执会显示增量、共享免计、移交后双方用量，
以及本次内存单链接明细峰值条数与计费临时文件峰值总字节数。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 移交台页面 |
| GET | `/api/projects` | 全部项目的配额、用量、目录清单与 `accounting` 核算峰值 |
| POST | `/api/handover` | 入参 `{source,target,directory}`，执行移交；成功回执含核算峰值 |
| GET | `/api/events` | 最近 100 条移交事件（成功/失败，成功事件带峰值字段） |

失败返回 JSON 含 `code`（`quota_exceeded` / `name_conflict` /
`billing_temp_space` / `verification_failed` / `directory_not_found` /
`invalid_name` / `unknown_project` / `rename_failed` 等）与 `details`；
移交类拒绝为 HTTP 409，其余多为 400，刷新遇到 `billing_temp_space` 为 507。

## 自测与大规模演练

```bash
# 容器内（推荐，等价于 Compose 环境）
docker compose run --rm artifact-console python /app/scripts/selftest.py

# 或本地（仅需 Python 3.11，自测只用标准库）
python scripts/selftest.py

# 大量单链接文件 + 跨项目硬链接的规模演练（默认 20000 个文件）
python scripts/scale_check.py --files 100000 --file-size 256
```

`selftest.py` 使用独立临时目录，不触碰演示数据，共 15 组用例 / 98 项断言，
覆盖：inode 去重、跨项目硬链接、rename 后硬链接保留、超额/重名拒绝且来源不动、
共享 inode 增量剔除、大目录核算期间小目录并发先入同一目标、同来源竞争一成一败、
非法路径拒绝、核算期间改动按提交时状态重算；以及新增的：

- 5000 个单链接文件下内存明细峰值恰好 1024、溢出临时文件在卷外且用后清理；
  小窗口（7）下峰值与溢出计数正确；
- 移交回执两个峰值字段、跨项目共享免计、来源残留硬链接继续计费；
- `BILLING_TMP_MAX_BYTES` 逻辑上限与中途写失败都抛 `billing_temp_space`，
  来源 3000 文件原样保留、临时文件无残留、失败事件落库；
- 注入“移动后复核用量不一致”和“移动后复核临时空间失败”，验证自动回滚、
  目录回到来源、目标无目录。

`scale_check.py` 会创建 N 个单链接文件 + 一个三方硬链接 logo（移动目录内、
目标已持有、来源残留各一个链接），通过真实 `Store` 校验全部计费数字、峰值上限、
临时清理、链接计数，并打印耗时与 RSS。实测（本机，100000 个 256 B 单链接文件）：
刷新约 2.3 s、移交约 4.6 s，进程峰值 RSS 约 28 MiB，内存明细峰值恒为 1024，
临时文件峰值约 10.0 MB（约 9.9 万条溢出明细），全部断言通过。

## 目录结构

```
app/billing.py            有界核算：明细内存窗口 + JSONL 溢出临时文件 + 峰值计量
app/storage.py            存储层：遍历计费、锁、提交时核定、移交、复核与回滚
app/web.py                Flask API（兼容 gunicorn 包导入与脚本直跑）
app/__init__.py           app 包标记
app/templates/index.html  移交台页面（原生 JS，回执显示两个峰值）
scripts/init_data.py      幂等预置三个样例项目与硬链接
scripts/selftest.py       自测套件（15 组 / 98 断言）
scripts/scale_check.py    大量单链接文件规模演练
Dockerfile / docker-compose.yml / entrypoint.sh
```

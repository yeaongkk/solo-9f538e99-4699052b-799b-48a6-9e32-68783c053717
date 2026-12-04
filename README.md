# 共享制品盘 · 目录移交台

同一数据卷上的多个制品项目通过**硬链接**共用文件。本服务提供 Flask 网页，
查看各项目配额/用量，并把制品目录在项目之间移交。

## 计费模型

- 项目用量 = 项目目录下所有可达**常规文件**按 `(st_dev, st_ino)` 去重后的
  `st_size` 之和。同一 inode 在一个项目内无论有多少个硬链接，只计一次逻辑字节。
- 跨项目的硬链接各自独立计费（两个项目都看得到这份文件），但磁盘只占一份。
- 符号链接不计入（不拥有本卷字节）。

## 移交语义

1. **核算阶段不持锁**：遍历来源目录统计 inode/字节，期间其他项目（甚至同一目标
   项目）的小目录移交可以正常完成。
2. **提交阶段**取短临界区（全局提交锁 + 按项目名排序的项目锁，杜绝死锁），
   并按**提交时的实际状态**重新核算：
   - 目标已存在同名目录 → `name_conflict`，原目录留在来源项目；
   - 移交后预计用量 > 目标配额 → `quota_exceeded`，原目录留在来源项目；
   - 目标已持有的 inode（硬链接共享）自动从增量中剔除（`shared_bytes`）。
3. 检查通过后用同卷 `rename(2)` 移动目录——硬链接全部保留；移动后再次独立遍历
   目标项目，与预计值核对，不一致则回滚。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 命名卷 `artifact-data` 挂载到容器 `/data`，三个样例项目和它们共享的硬链接
  都在这一个卷上，保证移交是同文件系统 rename。
- 容器启动时 `entrypoint.sh` 幂等执行 `scripts/init_data.py` 预置样例数据，
  然后用 gunicorn（1 worker / 8 线程）启动服务。单进程保证进程内锁即为权威锁，
  线程提供真实并发。

样例项目（配额可在 `scripts/init_data.py` 调整，写入 `/data/config/quotas.json`）：

| 项目 | 配额 | 预置内容 |
| --- | --- | --- |
| project-a | 8 MiB | blueprints/、shared-assets/（logo、font） |
| project-b | 6 MiB | builds/、shared-assets/（与 a 共享 logo/font 的硬链接） |
| project-c | 3 MiB | releases/（含指向同一 logo inode 的第三个硬链接） |

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 移交台页面 |
| GET | `/api/projects` | 全部项目的配额、用量、目录清单 |
| POST | `/api/handover` | 入参 `{source,target,directory}`，执行移交 |
| GET | `/api/events` | 最近 100 条移交事件（成功/失败） |

失败返回 HTTP 400/409，JSON 含 `code`（`quota_exceeded` / `name_conflict` /
`directory_not_found` / `invalid_name` / `unknown_project` 等）。

## 自测

```bash
# 容器内（推荐，等价于 Compose 环境）
docker compose run --rm artifact-console python /app/scripts/selftest.py

# 或本地（仅需 Python 3.11，自测只用标准库）
python scripts/selftest.py
```

自测使用独立临时目录，不触碰演示数据，覆盖：inode 去重、跨项目硬链接、
rename 后硬链接保留、超额/重名拒绝且来源不动、共享 inode 增量剔除、
大目录核算期间小目录并发先入同一目标、同来源竞争一成一败、非法路径拒绝。

## 目录结构

```
app/storage.py            存储层：遍历计费、锁、移交与核对
app/web.py                Flask API
app/templates/index.html  移交台页面（原生 JS）
scripts/init_data.py      幂等预置三个样例项目与硬链接
scripts/selftest.py       自测套件
Dockerfile / docker-compose.yml / entrypoint.sh
```

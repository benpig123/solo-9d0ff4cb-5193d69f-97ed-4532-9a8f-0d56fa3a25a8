# 大小写不敏感的 Linux TAR 备份恢复台 + 共享盘目录迁移（Flask + Docker Compose）

把 Linux TAR 备份还原到一块“**不区分大小写的共享盘**”（用本地演示目录模拟，
判重由本应用完成，而不是依赖底层 Linux 文件系统），并支持在**目录树**上把目录
整体搬迁到新父目录、旧路径用相对符号链接接续。核心目标：

- 同名文件（仅大小写不同，如 `Report.txt` / `report.txt` / `REPORT.TXT`）
  **互不覆盖、全部保留**；目标盘里的旧文件原样不动；
- **同名目录自动合用**，子项路径前缀跟随目录的实际落盘路径；
- 其余路径撞名时，给新条目在同目录下另找 `原名.restored-<n>扩展名` 的空闲位置；
- 支持目录、普通文件、以及**指向归档内普通文件的相对符号链接**；
  链接会按目标文件的**实际新路径**重写相对指向（目录合并 / 撞名改位后依然指对）；
- **目录迁移**：在目录树选待迁移目录与新父目录，同名占位按不区分大小写拒绝；
  搬完旧路径放**相对符号链接**接新目录；随迁相对链接若指向子树外的盘内普通文件，
  自动重写仍读原目标；中途失败按日志复原；
- 迁移后上传含**旧目录名**的 TAR 时，旧入口（现为兼容链接）被当作已占用路径，
  新条目另找落点，**绝不沿链接写进新目录**；
- 迁移与恢复共用同一把跨进程盘锁，判重只基于“迁移前”或“迁移完成后”的盘面；
- 网页表格列出每条归档路径与实际落盘路径（含链接的旧/新指向）与迁移步骤；
- **链接目标不明或写入失败时整批不生效**：先零写入规划，再带日志写入、逐文件校验，
  失败即逆序回滚本批全部新建内容。

## 目录结构

```
app/
  config.py       环境变量配置（DATA_DIR / RESTORE_ROOT / 报告目录 / 上传上限等）
  tararchive.py   安全读取 TAR：路径规范化、防逃逸、大小/数量上限、类型白名单
  engine.py       CI 判重索引、撞名让位、目录合用、链接重写、事务应用+回滚、跨进程锁
  migration.py    目录迁移：规划校验、兼容链接、随迁链接重写、失败复原（复用同一把盘锁）
  seed.py         演示旧文件/迁移演示树种子 / 目录树浏览 / 真实目录枚举 / 重置
  web.py          Flask 路由（上传、迁移、结果页、报告回看、种子、重置、健康检查）
  cli.py          命令行 seed / seed-migration / reset / restore / migrate（--json）
  wsgi.py         gunicorn 入口（app.wsgi:application）
  templates/      base / index / result / error / migration_result 中文页面
  static/styles.css
samples/
  make_samples.py            确定性生成样包
  packages/case-collision.tar   主样包：撞名 + 目录合用 + 跨目录链接
  packages/crossdir-links.tar   纯跨目录/深层相对链接
  packages/bad-link.tar         坏链接（目标缺失/绝对/逃逸），用于失败演示
  packages/old-name-upload.tar  含迁移旧目录名的上传包，验证旧入口改位不写穿
scripts/selftest.py            116 项断言的恢复端到端自测（引擎 + HTTP + CLI）
scripts/selftest_migration.py  88 项断言的目录迁移专项自测（引擎 + HTTP + CLI）
data/                         运行期数据（demo_target 演示盘、uploads、reports、migration_reports）
Dockerfile / docker-compose.yml / docker-entrypoint.sh
```

## 方式一：Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器启动时入口脚本会幂等写入 4 个演示旧文件与目录迁移演示树（`MigrateMe/`、
`shared/`、落点父目录 `archive/2026/`）到 `/app/data/demo_target`
（即宿主机 `./data/demo_target`，bind mount），因此打开页面后既能直接上传
`samples/packages/case-collision.tar` 看撞名/合用/链接重写，也能在“目录迁移”
卡片把 `MigrateMe` 搬到 `archive/2026` 之下。

常用命令：

```bash
# 查看日志
docker compose logs -f web
# 跑完端到端自测（不随 up 启动的 test profile；恢复 116 项 + 迁移 88 项）
docker compose run --rm selftest
# 停止
docker compose down
```

Compose 服务：

| 服务 | 说明 |
| --- | --- |
| `web` | gunicorn 2 worker 运行 Flask，端口 `8000`，带 `/healthz` 健康检查 |
| `selftest` | `profiles: ["test"]`，一次性顺序运行 `selftest.py` 与 `selftest_migration.py` |

> 数据卷 `./data:/app/data`：还原产物、迁移结果、上传暂存、JSON 报告都落在宿主机
> `data/` 下，可直接用 `find data/demo_target` 或 `readlink` 核对。

## 方式二：本地直接运行

需要 Python 3.11+（引擎本身只用标准库；网页需要 Flask）。

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 1) 生成样包（仓库已附带生成好的 tar，这一步仅在想重新生成时需要）
python samples/make_samples.py

# 2) 写入演示旧文件 + 目录迁移演示树（制造撞名与迁移场景；幂等）
python -m app.cli seed --target data/demo_target

# 3) 启动网页
python -m app.wsgi
# 或：gunicorn -w 2 -b 0.0.0.0:8000 app.wsgi:application
# 打开 http://127.0.0.1:8000
```

也可以不启动网页，直接用 CLI 验证引擎：

```bash
python -m app.cli restore \
  --tar samples/packages/case-collision.tar \
  --target data/demo_target --tree
python -m app.cli restore --tar samples/packages/bad-link.tar \
  --target data/demo_target          # 退出码 2，且目标目录无本批残留

# 目录迁移：把 MigrateMe 搬到 archive/2026 之下（旧路径自动放相对兼容链接）
python -m app.cli migrate --source MigrateMe --new-parent archive/2026 \
  --target data/demo_target --tree
# 迁移后再上传含旧目录名的包，旧入口会改位而不是写进新目录
python -m app.cli restore --tar samples/packages/old-name-upload.tar \
  --target data/demo_target --tree
```

## 网页操作流程

1. 打开首页，右侧“演示目标盘”会显示当前 `data/demo_target` 的内容；
   首次使用点 **“写入演示旧文件”**（Docker 启动时已自动执行），同时生成
   恢复旧文件与目录迁移演示树（`MigrateMe/`、`shared/`、`archive/2026/`）。
2. 在左侧上传 `samples/packages/case-collision.tar`（支持点击或拖拽），点 **开始还原**。
3. 结果页顶部是统计卡片；主表逐行列出：
   - **备份中的路径**（TAR 内原始路径与类型）；
   - **处置**：直接落盘 / 同名目录合用 / 撞名改位 / 链接已重指；
   - **实际落盘路径**，符号链接还显示 `原目标 → 新指向`；
   - 撞名对象与说明。
4. 页面下方是还原后的目标盘目录树；报告同时持久化到 `data/reports/<id>.json`，
   可通过“报告固定链接”或首页“最近还原报告”回看。
5. 上传 `bad-link.tar` 会得到 422 错误页，说明失败阶段与原因，并保证整批未生效；
   首页目标树可核对旧文件仍在、包内条目一个都没落地。
6. **目录迁移**：在首页“目录迁移”卡片的两个下拉里，待迁移目录选
   `MigrateMe`、新父目录选 `archive/2026`，点 **执行迁移**。结果页列出
   目录移动、旧路径兼容链接、随迁链接的保持/重写；首页目录树可见旧路径
   `MigrateMe` 变成 🔗 相对链接，仍可点开 `MigrateMe/readme.txt` 读取。
7. 迁移后上传 `samples/packages/old-name-upload.tar`（含 `MigrateMe/...` 旧入口）：
   恢复器把旧入口当已占用路径，整体改位到 `MigrateMe.restored-1/...`，
   迁移后的真实新目录内容不变（无写穿）。
8. “清空演示目录”仅清空 `data/demo_target`（带确认与危险路径护栏），便于反复演示。

## 判重与落盘规则（实现要点）

- **CI 键**：相对 POSIX 路径 `.casefold()`。判重索引在规划前扫描目标盘现有全部
  条目（含已有符号链接，不跟随），规划中每放置一个条目立即登记。
- **规划与写入分离**：`build_plan()` 只计算映射，不触碰磁盘；所有条目按
  `(路径深度, 路径字典序)` 排序，祖先目录先于子项，结果与 TAR 内成员顺序无关、可复现。
- **目录合用**：CI 命中双方均为目录时，归档目录映射到已存在目录的实际路径，
  其子项用“已映射父目录实际路径 + 自身原名”重新拼接，因此 `docs/notes.txt`
  在目标已有 `Docs/` 时落到 `Docs/notes.txt`。
- **撞名改位**：候选名 `<主干>.restored-<n><扩展名>`，从 1 递增到 CI 命名空间空闲；
  候选编号同时考虑目标旧文件与本批已规划条目（含同批大小写变体互相占位）。
- **链接重写**：`resolve_link_target(链接所在归档目录, linkname)` 做词法规范化，
  拒绝绝对路径、盘符与 `..` 逃逸；解析目标必须是归档内 `kind=file` 的条目；
  新链接串为 `os.path.relpath(目标实际路径, 链接实际所在目录)`。
- **事务**：应用阶段按规划顺序创建目录 / 临时文件 `fsync` + 同盘 `rename` 落盘 /
  `os.symlink`，每步记入日志；成功后逐文件比对字节、逐链接比对 `readlink`。
  任何失败执行逆序回滚（删链接/文件、空目录 `rmdir`），回滚错误会升级为
  `RollbackError`。同一目标目录用 `fcntl.flock` 跨进程串行化（gunicorn 多 worker
  或重复请求也不会交错）。
- **TAR 安全**：拒绝绝对路径、`..` 逃逸、NUL、盘符、硬链接、设备/FIFO；
  单文件 32 MiB、总量 128 MiB、成员 10000 上限；全程不使用 `extractall`。

## 目录迁移规则（实现要点）

- **零写入规划**（`app/migration.py` 的 `build_migration_plan`）：先词法校验
  源目录与新父目录（相对盘根、拒绝 `..`/绝对/NUL、各级不得是符号链接），
  再枚举随迁符号链接，任何不满足规则的情形直接 `PlanError`，盘面零改动。
- **同名占位按 CI 拒绝**：新位置 = 新父目录 + 源目录原名；若该路径已存在
  （任意类型，含符号链接），或与盘内任何路径仅大小写不同（`casefold()` 命中），
  拒绝迁移而不是改名让位。
- **关系约束**：新父目录不能等于源当前父目录（无位置变化）、不能位于源子树内；
  源必须是真实目录而不是文件/链接。
- **旧路径相对兼容链接**：迁移用同盘 `rename` 原子移动，随后在旧路径
  `os.symlink(os.path.relpath(新目录, 旧父目录), 旧路径)`，链接串始终是相对路径；
  使用方经旧路径仍读到新目录内容。
- **随迁相对链接分类处理**：
  - 词法目标仍在被搬走的子树内 → 相对位置不变，链接串保持；
  - 词法目标落到子树外且解析为盘内**普通文件** → 按链接新位置用
    `os.path.relpath` 重写相对串（目录变深/变浅都能补正 `..`），仍读到原文件；
  - 绝对链接、逃逸盘根、外部目标是目录/断链/非普通文件 → 规划阶段拒绝。
- **事务与复原**：应用按“改写随迁链接（临时链接 + 原子改名替换）→ 移动目录 →
  建兼容链接”顺序执行并记录操作日志；任一步失败逆序复原（删兼容链接、还原旧链接串、
  目录移回原位），回滚错误升级为 `ApplyError`。提交前 `_verify_migration`
  校验新目录、兼容链接可跟随、随迁链接串与可读性。
- **互斥判重**：迁移与 TAR 恢复共用 `app.engine.restore_lock` 同一把
  `fcntl.flock` 跨进程盘锁，因此判重索引只可能在迁移前或迁移完成后建立，
  绝不会读到迁移中间态。
- **防写穿纵深防御**：恢复引擎 `_ensure_dir` 新增从盘根到目标的全路径符号链接
  检查；即使旧入口是兼容链接，任何恢复写入都不得穿过该链接落到新目录。

## 自测

```bash
# 纯标准库 + Flask（HTTP 用例需要 Flask；未装 Flask 时自动跳过 HTTP 段）
pip install -r requirements.txt
python scripts/selftest.py             # 恢复台 116 项
python scripts/selftest_migration.py   # 目录迁移 88 项
# 推荐用隔离环境并以 -I 运行（与 Docker selftest 服务一致）：
/tmp/ci-venv/bin/python -I scripts/selftest.py
/tmp/ci-venv/bin/python -I scripts/selftest_migration.py
# Docker（顺序跑两套）：
docker compose run --rm selftest
```

当前版本：**恢复 116 项 + 迁移 88 项断言全部通过（共 204 项）**。迁移专项覆盖
旧路径读取、随迁内/外部链接处理与深度变浅重写、CI 同名占位与危险链接拒绝、
三个故障注入点的精确复原、迁移后旧名 TAR 上传改位不写穿、并发交错不变量、
Flask 全路由与 CLI。实测记录与未完成项见 [`REPORT.md`](./REPORT.md)。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `<仓库>/data` | 数据根（报告/上传/演示盘的父目录） |
| `RESTORE_ROOT` | `$DATA_DIR/demo_target` | 本地演示还原目录（模拟共享盘） |
| `UPLOAD_DIR` | `$DATA_DIR/uploads` | 上传暂存（处理后即删） |
| `REPORT_DIR` | `$DATA_DIR/reports` | 还原 JSON 报告 |
| `MIGRATION_REPORT_DIR` | `$DATA_DIR/migration_reports` | 目录迁移 JSON 报告 |
| `MAX_UPLOAD_BYTES` | `268435456` (256 MiB) | Flask 上传上限 |
| `SECRET_KEY` | 内置开发值 | Flask flash/session 密钥，部署请覆盖 |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | `python -m app.wsgi` 监听地址 |

## 局限与安全说明

- 本演示模拟的是“大小写不敏感 + 保留全部撞名”的语义，并没有真正挂载
  大小写不敏感文件系统；判重完全在应用层。替代命名采用 `.restored-<n>` 后缀，
  与某些真实共享盘（Windows/macOS）的 `(1)` 风格不同，但保证唯一、可追溯。
- 未做 Unicode 规范化（NFC/NFD）与更复杂的 CI 规则（如某些文件系统的
  保留字符/保留名）；判重键为 `casefold()`。
- 仅支持普通文件、目录、相对符号链接三类归档成员；硬链接、设备、FIFO 等会令整批失败。
- 页面无登录认证 / CSRF 防护，仅供本地或可信网络演示；不要直接暴露公网。

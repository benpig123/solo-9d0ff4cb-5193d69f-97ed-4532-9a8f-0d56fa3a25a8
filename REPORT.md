# 完工报告：大小写不敏感共享盘的 Linux TAR 恢复台 + 目录迁移

> 对应需求（本期在既有恢复台之上新增**目录迁移**能力）：共享盘目录换位置后
> 使用方仍能按旧路径读文件；在目录树选待迁移目录与新父目录，同名占位按不区分
> 大小写拒绝；搬完用相对符号链接把旧路径接到新目录；随目录搬走的相对链接若
> 原本指向目录外的盘内普通文件仍须读到原目标；之后上传含旧目录名的 TAR 时，
> 恢复器把旧入口当已占用路径另找落点，不能借链接写进新目录；迁移中途失败且盘
> 仍可写时目录与改过的链接复原；上传恢复与迁移交错时判重只依据迁移前或迁移处理
> 完毕后的盘面；Docker Compose 启动并从目录树演示。

## 〇、本期改动一览

| 文件 | 改动 |
| --- | --- |
| `app/migration.py`（新增，约 470 行） | 目录迁移规划/应用/复原/报告，纯标准库，复用引擎的盘锁与错误体系 |
| `app/engine.py` | `_ensure_dir` 增加全路径符号链接检查（防借兼容链接写穿的纵深防御） |
| `app/seed.py` | 新增迁移演示树 `MIGRATION_FILES/MIGRATION_SYMLINKS`、`seed_migration_demo()`、`list_directories()` |
| `app/web.py` | 新增 `POST /migrate`、`GET /migrations/<id>`、迁移报告存取与首页目录下拉数据 |
| `app/config.py` | 新增 `MIGRATION_REPORT_DIR` 配置与建目录 |
| `app/cli.py` | 新增 `migrate`、`seed-migration` 子命令；`seed` 同时写迁移演示树 |
| `app/templates/migration_result.html`（新增） | 迁移成功/失败结果页 |
| `app/templates/index.html`、`static/styles.css` | 目录迁移卡片（两个目录下拉）、最近迁移、规则与前端校验、样式 |
| `samples/make_samples.py`、`packages/old-name-upload.tar`（新增样包） | 含旧目录名 `MigrateMe/...` 的上传包 |
| `scripts/selftest_migration.py`（新增，88 项断言） | 迁移专项端到端自测 |
| `docker-compose.yml` / `Dockerfile` / `docker-entrypoint.sh` / `Makefile` / `.gitignore` | selftest 串联两套、入口幂等补迁移树、新报告目录忽略 |

---

## 一、目录迁移实现内容

### 1. 迁移引擎 `app/migration.py`（纯标准库）

- **两阶段、与恢复台一致的事务风格**：`build_migration_plan()` 纯规划零写入，
  `apply_migration()` 带操作日志执行并 `_verify_migration()` 提交前校验，失败逆序复原。
- **路径与关系校验（规划期，`PlanError`）**：
  - 源与新父目录必须是相对盘根的安全路径（拒绝绝对、`..`、NUL、超长组件），
    从盘根到该路径的每一级都不能是符号链接（防沿链接操作/写穿）；
  - 源必须是真实目录、新父必须是真实目录；
  - 新父不得等于源当前父目录（无位置变化）、不得位于源子树内；
  - 新位置（新父 + 源原名）若已存在任意类型占位，或与盘内某路径仅大小写不同
    （`casefold()` 命中），按**不区分大小写拒绝**，不做改名让位。
- **旧路径相对兼容链接**：目录用同文件系统 `os.rename` 原子移动后，在旧路径
  `os.symlink(os.path.relpath(目标, 旧父目录), 旧路径)`，链接串恒为相对路径，
  校验其可跟随到新目录；使用方按旧路径读取不受影响。
- **随迁相对链接三分类**（枚举子树内全部符号链接，不跟随）：
  1. 词法目标仍在迁移子树内 → 相对位置不变，链接串**保持**；
  2. 词法目标落到子树外且解析为盘内**普通文件**（`is_file()` 且自身非链接）→
     按链接迁移后的新目录用 `os.path.relpath` **重写**相对串，目录变深补
     `..`、变浅减 `..`，仍读到同一原目标文件；
  3. 绝对链接、逃逸盘根、外部目标为目录/断链/非普通文件 → **规划期拒绝**。
- **应用顺序与日志**：① 改写随迁链接（先建临时符号链接再同盘原子改名替换，
  日志记 `rewrite(链接, 旧串, 新串)`）→ ② `rename` 移动目录（日志 `move`）→
  ③ 旧路径建兼容链接（日志 `compat`）。
- **失败复原**：任一阶段抛错即按日志逆序——删兼容链接、把被改写的链接
  `unlink` 后用旧串重建、目录 `rename` 移回原位；复原本身出错则在错误信息中
  附带回滚错误。三个注入点（rewrite/move/compat）均有自测覆盖精确复原。
- **互斥**：顶层 `migrate_directory()` 与 `restore_tar()` 共用
  `app.engine.restore_lock`（同一目标目录的 `fcntl.flock` 文件锁），gunicorn
  多 worker 或并发请求下迁移与恢复严格串行，判重索引只在持锁后的稳定盘面上建立。

### 2. 恢复引擎防写穿加固 `app/engine.py`

迁移后旧路径是指向新目录的符号链接。为杜绝“借旧入口链接把数据写进新目录”，
除规划期 CI 判重已把该链接当占位、令上传条目改位外，`_ensure_dir()` 新增
`_assert_no_symlink_in_chain()`：从盘根到写入目标逐级检查，任何一级是符号链接
即 `ApplyError` 拒绝落盘。文件写入与符号链接创建都会先经过父目录的该检查，
形成纵深防御。

### 3. 演示数据、网页与 CLI

- `seed_migration_demo()` 幂等构造：待迁移目录 `MigrateMe/`（含普通文件、
  子树内链接 `links/inside_link -> ../inner/inside.txt`、子树外链盘内普通文件的
  `links/ext_note -> ../../shared/outside-note.txt`）、子树外目标 `shared/`、
  落点父目录 `archive/2026/`。
- 首页“目录迁移”卡片用 `list_directories()` 渲染两个下拉（待迁移目录 / 新父目录，
  新父含“盘根”选项），前端禁止两者相同并在提交时禁用按钮；另列最近迁移记录。
- `POST /migrate` 成功渲染 `migration_result.html`（步骤表、链接旧→新、迁移后目录树），
  失败渲染同页 422（阶段/原因/复原说明）；报告 JSON 落 `data/migration_reports/`，
  `GET /migrations/<id>` 回看（失败报告回看为 422，与恢复报告一致）。
- CLI：`python -m app.cli migrate --source ... --new-parent ... [--json] [--tree]`，
  失败退出码 2；`seed-migration` 单独补迁移树，`seed` 同时写两类演示数据。

### 4. 样包与自测

- 新增 `samples/packages/old-name-upload.tar`：含 `MigrateMe/old-entry.txt`、
  `MigrateMe/notes/note.txt` 与归档内相对链接，专测迁移后旧名上传的改位/不写穿。
- `scripts/selftest_migration.py` 共 **88 项断言**，8 个测试组：
  基本迁移（旧路径读取、内/外链处理）、深度变浅重写、规划拒绝（CI 同名占位、
  文件占位、非法关系、逃逸/绝对、绝对随迁链接、外部目录/断链）、三注入点复原、
  旧名 TAR 上传改位不写穿（含二次上传编号递增）、并发交错不变量、Flask 全路由、CLI。
- 原 `scripts/selftest.py` 的 **116 项断言保持全绿**（新增的防写穿检查未破坏既有恢复语义）。

---

## 二、原有恢复台实现内容（沿用，摘要）

### 1. 核心引擎 `app/engine.py`（纯标准库）

- **CI 判重索引**：以相对 POSIX 路径的 `casefold()` 为判重键。规划前
  `scan_target()` 递归扫描演示目录现有内容（符号链接按链接本身登记、不跟随），
  建立 `CI键 -> 实际路径/类型/来源(target|batch)` 索引。
- **两阶段还原**：`build_plan()` 纯规划、零写入，按 `(路径深度, 路径字典序)`
  排序（祖先先行、与 TAR 成员顺序无关、可复现）；`apply_plan()` 带日志写入并
  `_verify()` 逐文件比对字节、逐链接比对 `readlink`；失败逆序回滚。
- **撞名规则**：CI 未命中直接落盘；双方都是目录则 `merge-dir` 合用并把子项前缀
  重拼到实际目录；其余撞名 `relocate` 到 `主干.restored-<n>扩展名`，编号在 CI
  命名空间内递增并同时避开目标旧文件与本批条目。
- **链接重写**：相对链接词法解析（拒绝绝对/盘符/`..` 逃逸），目标必须是归档内
  普通文件，新链接串按目标实际落盘路径 `os.path.relpath` 重算。
- **事务/并发**：临时文件 + fsync + 同盘 `rename` 原子落盘、防覆盖闸门、
  逆序回滚（`RollbackError` 升级）；同一目标 `fcntl.flock` 跨进程串行化。

### 2. TAR 安全 `app/tararchive.py`

`tarfile.open(mode="r:*")` 不用 `extractall`；拒绝绝对/`..`/NUL/盘符/硬链接/
设备/FIFO；单文件 32 MiB、总量 128 MiB、成员 10000 上限；同路径重复成员以后者为准。

### 3. Flask / 部署 / 样包

`GET /`、`POST /restore`、`GET /reports/<id>`、种子/重置/`/healthz`，报告 JSON
持久化；`Dockerfile`（python:3.11-slim + 固定 Flask 3.0.3/gunicorn 23.0.0）、
`docker-compose.yml`（web + test profile 的 selftest，`./data:/app/data` bind mount）、
入口脚本幂等播种；样包 `case-collision.tar`（14 条撞名/合用/跨目录链接）、
`crossdir-links.tar`（4 条跨目录链接）、`bad-link.tar`（坏链接失败演示）。

---

## 三、实测结果（本环境真实执行）

> 本沙箱**没有 docker / docker-compose / podman，也没有 `/var/run/docker.sock`**，
> 无法实跑 `docker compose up`。系统 Python 3.11.2 既无 pip 也无 venv/ensurepip，
> 因此先用 `get-pip.py --target=/tmp/pylibs` 引导出独立依赖目录，再以
> `PYTHONPATH=/tmp/pylibs` + `python3 -I`（隔离模式，不读 cwd 注入模块）运行，
> 依赖版本与 `requirements.txt`/Dockerfile 完全一致（Flask 3.0.3、gunicorn 23.0.0、
> Werkzeug 3.1.9）。Docker 侧做了 compose YAML 解析、入口脚本等价执行、
> `bash -n` 与 `compileall` 校验。

### 1. 自动化自测（退出码均 0）

```
$ python3 -I scripts/selftest.py             → 自测结果：通过 116 项，失败 0 项
$ python3 -I scripts/selftest_migration.py   → 迁移自测结果：通过 88 项，失败 0 项
合计 204 项断言全部通过。
```

关键迁移断言实测通过，例如：

- **旧路径读取**：迁移 `MigrateMe -> archive/2026/MigrateMe` 后，旧路径
  `MigrateMe` 为相对符号链接 `archive/2026/MigrateMe`，经
  `MigrateMe/readme.txt`、`MigrateMe/inner/inside.txt` 读到的内容与新目录完全一致。
- **随迁链接**：子树外的 `links/ext_note` 链接串由 `../../shared/outside-note.txt`
  重写为 `../../../../shared/outside-note.txt`，跟随仍读到
  `MIGRATION-MARKER: shared/outside-note.txt`；子树内 `inside_link` 串保持
  `../inner/inside.txt` 且可读。
- **深度变浅**：把 `a/b/c/Proj` 搬到 `top/Proj`，外部链接由 5 个 `..` 自动减为
  3 个 `..`（`../../../shared.txt`），仍读到盘根原文件。
- **CI 同名拒绝**：新父下预置小写 `migrateme/` 或同名文件时迁移被拒；
  新父=当前父、新父在源子树内、源不存在/是文件、`..`/绝对路径、绝对随迁链接、
  外部目录目标、外部断链全部 `PlanError`，且拒绝后盘面逐项快照零变化。
- **中途失败复原**：在 rewrite / move / compat 三点分别注入 `RuntimeError`，
  均抛 `ApplyError` 且失败后盘面与迁移前快照**逐项一致**（含被改写链接还原为旧串、
  目录移回、新位置无残留）。
- **旧名上传不写穿**：迁移后上传 `old-name-upload.tar`，`MigrateMe` 目录条目
  `relocate` 到 `MigrateMe.restored-1/...`，深层 `notes/note.txt` 整体改位；
  迁移后真实新目录快照前后完全相同（无写穿），旧路径兼容链接指向不变，经旧路径
  读到的仍是迁移原文件；二次上传改位到 `MigrateMe.restored-2`，仍无写穿。
- **并发交错**：两线程并发执行迁移与恢复，均成功；结束后兼容链接指向正确、
  新目录 `readme.txt` 仍是迁移原文件（未被上传内容污染），证明盘锁令判重只基于
  迁移前/完成后的稳定盘面。

### 2. 真实 HTTP + gunicorn（与 Docker CMD 同款，2 worker）

用 `python -m gunicorn -w 2 -b 127.0.0.1:8000 app.wsgi:application` 启动后 `curl` 实测：

```
GET  /healthz                                  -> 200 {"ok":true,...}
GET  /                                         -> 200，含 name="source"/"new_parent" 两个下拉与 MigrateMe、archive/2026
POST /demo/seed                                -> 302（幂等播种恢复旧文件 + 迁移演示树）
POST /migrate (MigrateMe -> archive/2026)      -> 200，页面含“目录迁移完成”、archive/2026/MigrateMe、
                                                  “旧路径兼容链接”、../../../../shared/outside-note.txt
readlink MigrateMe                             -> archive/2026/MigrateMe（相对链接，旧路径可读）
POST /restore (old-name-upload.tar)            -> 200，页面含 MigrateMe.restored-1；
                                                  改位文件落盘，新目录无 old-entry.txt（无写穿）
POST /migrate (CI 同名 Other/collide/other)    -> 422，页面含“目录迁移失败，盘面已复原/不区分大小写”，
                                                  Other 仍在原位、collide 下无 Other
GET  /migrations/<committed-id>                -> 200 迁移完成页
GET  /migrations/<failed-id>                   -> 422 迁移失败页
POST /restore (case-collision.tar)             -> 200，含“撞名改位/同名目录合用/链接已重指”（原功能无回归）
POST /restore (bad-link.tar)                   -> 422，含“整批未生效”
GET  /static/styles.css                        -> 200, 13008 B
```

`data/migration_reports/` 留下成功/失败两份 JSON，`data/reports/` 留下恢复 JSON。
**实测后已停止服务器并清空 `data/` 运行期内容（保留各目录 `.gitkeep`），恢复干净交付状态。**

### 3. 部署相关静态/等价验证

- `docker-compose.yml` 经 PyYAML 解析成功：服务 `web`、`selftest`（profiles
  `['test']`，命令为顺序执行两套自测），healthcheck 结构正确。
- `docker-entrypoint.sh` 通过 `bash -n`；用模拟 `python` 包装实际执行：
  入口先 `seed`（4 个恢复旧文件 + 迁移演示树 5 条目 + `archive/2026`）再
  `seed-migration`（幂等无改动），最后 `exec` 业务命令输出 `ENTRYPOINT_EXEC_OK`，退出码 0。
- 全部 Python 模块 `compileall` 通过，`import app.web/app.cli/app.engine/
  app.migration/app.seed/app.tararchive/app.wsgi` 成功；样包由
  `samples/make_samples.py` 重新生成（4 个 tar），`old-name-upload.tar` 成员类型正确。

## 四、复现方式

```bash
# 方式 A：Docker Compose（有 Docker 的环境）
docker compose up --build          # http://localhost:8000
# 首页：先“写入演示旧文件”（入口已自动执行），在“目录迁移”卡片把
#       MigrateMe 搬到 archive/2026；再上传 old-name-upload.tar 看改位不写穿；
#       上传 case-collision.tar / bad-link.tar 看恢复成功与失败。
docker compose run --rm selftest   # 容器内顺序跑 116 + 88 项自测

# 方式 B：本地（无 venv 时可用 PYTHONPATH 指向隔离依赖目录，并用 -I）
pip install -r requirements.txt
python samples/make_samples.py
python -m app.cli seed --target data/demo_target
python -m app.cli migrate --source MigrateMe --new-parent archive/2026 \
    --target data/demo_target --tree
python -m app.cli restore --tar samples/packages/old-name-upload.tar \
    --target data/demo_target --tree
python scripts/selftest.py && python scripts/selftest_migration.py
```

## 五、未完成项 / 已知局限（如实说明）

1. **Docker Compose 未在本沙箱实跑**：环境无 docker 客户端/守护进程与容器能力。
   已用与 Dockerfile 相同版本的依赖、同款 gunicorn 命令完成真实 HTTP 实测，并校验
   compose YAML、Dockerfile、入口脚本逻辑；有 Docker 的环境首次构建会拉取
   `python:3.11-slim` 并安装固定版本依赖（本环境已验证这些包可从 PyPI 安装）。
2. **无真实浏览器视觉回归/截图**：页面经 Flask test-client、真实 gunicorn + curl
   验证状态码与全部关键文案/数据，CSS 可正常加载；未做无头浏览器像素级检查。
3. **CI 语义是应用层 `casefold()`**：未模拟 Windows/macOS 的 Unicode NFC/NFD
   规范化、保留设备名、尾部点/空格裁剪；替代命名统一 `.restored-<n>` 后缀。
4. **迁移随迁链接的语义收敛**：仅保证“子树内链接保持”与“子树外盘内普通文件
   相对链接重写”；绝对链接、指向目录/盘外/断链的随迁链接一律规划期拒绝（刻意的
   安全约束），不做静默保留，避免迁移后产生不可预期的断链或写穿。
5. **迁移为同盘 `rename` 语义**：演示目标在同一文件系统内；跨文件系统/跨设备移动
   （需要 copy+delete）未实现，跨设备时 `os.rename` 会报错并被事务捕获、复原。
6. **归档类型范围**：恢复仅支持目录、普通文件、指向归档内普通文件的相对符号链接；
   硬链接、设备、FIFO、绝对/逃逸链接令整批失败。
7. **无认证与 CSRF**：定位本地/可信网络演示；compose 默认发布 8000 到所有接口，
   公网使用前应加反向代理、鉴权并覆盖 `SECRET_KEY`。
8. **大归档内存读取**：设 128 MiB 总量上限适配演示；超大备份应改流式暂存+规划。
9. 工作区改动按要求**未提交 git**（遵循“仅在用户要求时提交”）；所有新增/修改文件
   均在 `/workspace` 工作树，运行期数据已清理。

#!/usr/bin/env python3
"""目录迁移专项端到端自测（纯标准库 + Flask）。

覆盖需求：
1. 目录迁移后旧路径相对符号链接仍可读（旧路径读取）；
2. 随迁相对链接：子树内保持、子树外盘内普通文件重写后仍读原目标；
3. 同名占位（不区分大小写）拒绝；绝对/逃逸/外部非普通目标链接拒绝；
4. 迁移后上传含旧目录名的 TAR：旧入口按已占用路径改位，不借链接写进新目录；
5. 迁移中途失败（rewrite/move/compat 三注入点）盘面精确复原；
6. 迁移与恢复共用盘锁：并发交错后不变量成立（判重只基于迁移前/完成后盘面）；
7. Flask 路由 / 报告持久化 / CLI。

用法（仓库根目录）：
    python scripts/selftest_migration.py
退出码 0 表示全部通过。只在系统临时目录操作，不触碰 data/demo_target。
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import traceback
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from app.engine import ApplyError, PlanError, RestoreError, ci_key, restore_tar  # noqa: E402
from app.migration import (  # noqa: E402
    MigrationReport,
    build_migration_plan,
    migrate_directory,
    migration_failure_report,
)
from app.seed import (  # noqa: E402
    list_directories,
    seed_demo,
    seed_migration_demo,
)
from samples.make_samples import TarBuilder  # noqa: E402

PACKAGES = REPO / "samples" / "packages"
OLD_NAME_TAR = PACKAGES / "old-name-upload.tar"

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {msg}")
    else:
        FAIL += 1
        FAILURES.append(msg)
        print(f"  ❌ {msg}")


def snapshot(root: Path) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            tag = "L:" + os.readlink(p)
        elif p.is_dir():
            tag = "D"
        else:
            tag = "F"
        out.append((rel, tag))
    return out


def fresh_drive(td: Path, *, make_parent: bool = True) -> Path:
    root = td / "drive"
    seed_migration_demo(root)  # 已幂等创建 archive/2026 落点父目录
    if make_parent:
        (root / "archive/2026").mkdir(parents=True, exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# 1. 基本迁移：旧路径读取 + 随迁链接处理
# ---------------------------------------------------------------------------

def test_basic_migration() -> None:
    with tempfile.TemporaryDirectory(prefix="mig-basic-") as td:
        root = fresh_drive(Path(td))
        report = migrate_directory(root, "MigrateMe", "archive/2026")
        check(report.status == "committed", "迁移提交成功")
        check(report.destination_rel == "archive/2026/MigrateMe",
              "目标路径 = 新父目录 + 原目录名")
        check(report.counts["moved"] == 1 and report.counts["compat_links"] == 1,
              "包含 1 次移动与 1 个兼容链接")
        check(report.counts["links_rewritten"] == 1, "1 条子树外链接被重写")
        check(report.counts["links_kept"] == 1, "1 条子树内链接保持")

        old_link = root / "MigrateMe"
        check(old_link.is_symlink(), "旧路径 MigrateMe 现在是符号链接")
        check(os.readlink(old_link) == "archive/2026/MigrateMe",
              f"旧路径是相对链接（实际 {os.readlink(old_link)}）")
        check(not os.readlink(old_link).startswith("/"), "兼容链接为相对链接而非绝对链接")
        check(old_link.is_dir(), "兼容链接可跟随到迁移后的真实目录")

        # 旧路径读取：使用方仍按旧路径读文件
        readme_via_old = (root / "MigrateMe/readme.txt").read_text(encoding="utf-8")
        readme_via_new = (root / "archive/2026/MigrateMe/readme.txt").read_text(encoding="utf-8")
        check(readme_via_old == readme_via_new and "MIGRATION-MARKER" in readme_via_old,
              "通过旧路径兼容链接读到的内容与新目录一致")
        check((root / "MigrateMe/inner/inside.txt").is_file(),
              "旧路径深层文件仍可读")

        # 随迁外部链接：重写后仍读原目标文件
        ext = root / "archive/2026/MigrateMe/links/ext_note"
        check(ext.is_symlink(), "外部随迁链接仍是符号链接")
        check(os.readlink(ext) == "../../../../shared/outside-note.txt",
              f"外部链接已按新深度重写（实际 {os.readlink(ext)}）")
        ext_content = ext.read_text(encoding="utf-8")
        check("MIGRATION-MARKER: shared/outside-note.txt" in ext_content,
              "重写后的外部链接仍读到原目标文件 shared/outside-note.txt")

        # 随迁内部链接：保持原串且可读
        inside = root / "archive/2026/MigrateMe/links/inside_link"
        check(os.readlink(inside) == "../inner/inside.txt",
              "子树内链接串保持不变")
        check("MIGRATION-MARKER: inside.txt" in inside.read_text(encoding="utf-8"),
              "子树内链接跟随读到原文件")

        # 原外部文件没有被移动/复制
        check((root / "shared/outside-note.txt").is_file(),
              "子树外目标文件仍在原位")


# ---------------------------------------------------------------------------
# 2. 深度变浅的迁移：外部链接反向重写（../ 减少）
# ---------------------------------------------------------------------------

def test_migration_shallower() -> None:
    with tempfile.TemporaryDirectory(prefix="mig-shallow-") as td:
        root = Path(td) / "drive"
        root.mkdir()
        # 源在深层 a/b/c/Proj，外部目标在盘根 shared.txt
        (root / "a/b/c/Proj/sub").mkdir(parents=True)
        (root / "shared.txt").write_text("SHARED", encoding="utf-8")
        (root / "top").mkdir()
        # 链接位于 a/b/c/Proj/sub（该目录距盘根 5 级），用 5 个 .. 回到盘根
        os.symlink("../../../../../shared.txt", root / "a/b/c/Proj/sub/ln")
        report = migrate_directory(root, "a/b/c/Proj", "top")
        check(report.destination_rel == "top/Proj", "深层目录搬到较浅父目录")
        ln = root / "top/Proj/sub/ln"
        check(ln.is_symlink(), "链接随目录搬到新位置")
        # 新位置 top/Proj/sub 距盘根 3 级，只需 3 个 .. 回到盘根
        check(os.readlink(ln) == "../../../shared.txt",
              f"深度变浅后链接串减少 ../（实际 {os.readlink(ln)}）")
        check(ln.read_text(encoding="utf-8") == "SHARED",
              "变浅迁移后链接仍读到原目标")


# ---------------------------------------------------------------------------
# 3. 规划拒绝：同名占位 / 非法关系 / 危险链接
# ---------------------------------------------------------------------------

def test_plan_rejections() -> None:
    with tempfile.TemporaryDirectory(prefix="mig-reject-") as td:
        root = fresh_drive(Path(td))
        before = snapshot(root)

        def expect_plan_error(src: str, parent: str, needle: str, label: str) -> None:
            try:
                migrate_directory(root, src, parent)
                check(False, f"{label} 应当被拒绝")
            except PlanError as exc:
                check(needle in str(exc), f"{label} 被拒绝且原因正确：{str(exc)[:60]}")
            except RestoreError as exc:  # noqa: BLE001
                check(False, f"{label} 期望 PlanError，实际 {type(exc).__name__}")

        # CI 同名占位（小写目录）
        (root / "archive/2026/migrateme").mkdir()
        expect_plan_error("MigrateMe", "archive/2026", "不区分大小写", "CI 同名占位")
        (root / "archive/2026/migrateme").rmdir()

        # 同名文件占位（任意类型也拒绝）
        (root / "archive/2026/MigrateMe").write_text("x", encoding="utf-8")
        expect_plan_error("MigrateMe", "archive/2026", "占位", "同名文件占位")
        (root / "archive/2026/MigrateMe").unlink()

        # 新父 = 当前父（盘根）
        expect_plan_error("MigrateMe", ".", "位置没有变化", "搬到当前父目录")
        # 新父在源子树内
        expect_plan_error("MigrateMe", "MigrateMe/inner", "之内", "新父位于源子树")
        # 源不存在 / 是文件
        expect_plan_error("Missing", "archive/2026", "不存在", "源目录不存在")
        expect_plan_error("shared/outside-note.txt", "archive/2026", "不是真实目录", "源是文件")
        # 逃逸 / 绝对路径
        expect_plan_error("../etc", "archive/2026", "逃逸", ".. 逃逸源路径")
        expect_plan_error("MigrateMe", "/tmp", "绝对路径", "绝对新父路径")

        # 危险随迁链接：绝对链接
        os.symlink("/etc/hostname", root / "MigrateMe/abs_link")
        expect_plan_error("MigrateMe", "archive/2026", "绝对链接", "绝对随迁链接")
        os.unlink(root / "MigrateMe/abs_link")

        # 危险随迁链接：子树外目录目标
        os.symlink("../../shared", root / "MigrateMe/links/shared_dir")
        expect_plan_error("MigrateMe", "archive/2026", "不是盘内普通文件", "外部目录目标")
        os.unlink(root / "MigrateMe/links/shared_dir")

        # 危险随迁链接：子树外断链
        os.symlink("../../nope.txt", root / "MigrateMe/links/gone")
        expect_plan_error("MigrateMe", "archive/2026", "不是盘内普通文件", "外部断链")
        os.unlink(root / "MigrateMe/links/gone")

        # 全部拒绝都发生在规划阶段（零写入），盘面与开始时逐项一致
        check(snapshot(root) == before, "所有拒绝用例后盘面零改动（规划阶段不写盘）")


# ---------------------------------------------------------------------------
# 4. 迁移中途失败：三注入点精确复原
# ---------------------------------------------------------------------------

def test_rollback() -> None:
    for fail_at in ("rewrite", "move", "compat"):
        with tempfile.TemporaryDirectory(prefix=f"mig-rb-{fail_at}-") as td:
            root = fresh_drive(Path(td))
            before = snapshot(root)

            def fault(stage: str, rel: str, _fail=fail_at) -> None:
                if stage == _fail:
                    raise RuntimeError(f"injected {_fail} failure")

            try:
                migrate_directory(root, "MigrateMe", "archive/2026", fault=fault)
                check(False, f"[{fail_at}] 注入故障后应抛 ApplyError")
            except ApplyError as exc:
                check("injected" in str(exc), f"[{fail_at}] 异常包含注入原因")
            except RestoreError as exc:  # noqa: BLE001
                check(False, f"[{fail_at}] 期望 ApplyError，实际 {type(exc).__name__}")

            after = snapshot(root)
            check(before == after, f"[{fail_at}] 失败后盘面与迁移前逐项一致（含链接串）")
            check((root / "MigrateMe").is_dir() and not (root / "MigrateMe").is_symlink(),
                  f"[{fail_at}] 源目录已移回且不是兼容链接")
            check(os.readlink(root / "MigrateMe/links/ext_note")
                  == "../../shared/outside-note.txt",
                  f"[{fail_at}] 被改写的链接已还原为旧串")
            check(not (root / "archive/2026/MigrateMe").exists(),
                  f"[{fail_at}] 新位置无残留目录")


# ---------------------------------------------------------------------------
# 5. 迁移后上传含旧目录名的 TAR：改位，不写穿
# ---------------------------------------------------------------------------

def test_old_name_upload() -> None:
    with tempfile.TemporaryDirectory(prefix="mig-oldname-") as td:
        root = fresh_drive(Path(td))
        migrate_directory(root, "MigrateMe", "archive/2026")
        new_dir = root / "archive/2026/MigrateMe"
        new_before = snapshot(new_dir)
        old_target = os.readlink(root / "MigrateMe")

        report = restore_tar(OLD_NAME_TAR, root, tar_name=OLD_NAME_TAR.name)
        rows = {r["archive_path"]: r for r in report.rows}
        check(report.status == "committed", "旧目录名 TAR 还原提交成功")
        check(rows["MigrateMe"]["disposition"] == "relocate",
              "旧入口目录 MigrateMe 被判为已占用并改位")
        relocated = rows["MigrateMe"]["actual_rel"]
        check(relocated.startswith("MigrateMe.restored-"),
              f"改位目录形态正确：{relocated}")
        check((root / relocated).is_dir(), "改位目录真实落盘")
        check((root / relocated / "old-entry.txt").is_file(),
              "旧入口下文件落到改位目录而非新目录")
        check((root / relocated / "notes/note.txt").is_file(),
              "深层旧入口整体改位")

        # 新目录（兼容链接目标）内容完全没变 → 没有写穿
        check(snapshot(new_dir) == new_before, "迁移后的真实新目录内容未被写入（无写穿）")
        # 旧路径仍是兼容链接，指向不变
        check(root.joinpath("MigrateMe").is_symlink()
              and os.readlink(root / "MigrateMe") == old_target,
              "旧路径兼容链接未被替换或覆盖")
        # 通过旧路径读到的仍是迁移目录内容，而不是上传内容
        via_old = (root / "MigrateMe/readme.txt").read_text(encoding="utf-8")
        check("MIGRATION-MARKER: MigrateMe/readme.txt" in via_old,
              "旧路径仍读到迁移目录原文件，未被上传内容污染")

        # 二次上传：编号继续递增，仍不写穿
        report2 = restore_tar(OLD_NAME_TAR, root, tar_name=OLD_NAME_TAR.name)
        relocated2 = {r["archive_path"]: r for r in report2.rows}["MigrateMe"]["actual_rel"]
        check(relocated2 != relocated and relocated2.startswith("MigrateMe.restored-"),
              f"二次上传改位到新空闲名：{relocated2}")
        check(snapshot(new_dir) == new_before, "二次上传后新目录依然无写穿")


# ---------------------------------------------------------------------------
# 6. 并发交错：迁移与恢复共用盘锁，不变量成立
# ---------------------------------------------------------------------------

def test_concurrent_interleave() -> None:
    with tempfile.TemporaryDirectory(prefix="mig-conc-") as td:
        root = fresh_drive(Path(td))
        errors: list[str] = []

        def do_migrate() -> None:
            try:
                migrate_directory(root, "MigrateMe", "archive/2026")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"migrate: {exc}")

        def do_restore() -> None:
            try:
                restore_tar(OLD_NAME_TAR, root, tar_name=OLD_NAME_TAR.name)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"restore: {exc}")

        t1 = threading.Thread(target=do_migrate)
        t2 = threading.Thread(target=do_restore)
        t1.start(); t2.start(); t1.join(); t2.join()
        check(not errors, f"并发迁移+恢复均成功（错误：{errors}）")

        # 不变量：要么恢复先于迁移（旧入口直接落盘，随后迁移把它一起搬走），
        # 要么迁移先于恢复（旧入口改位）。任何一种串行结果都必须满足：
        # 1) 旧路径若是链接则只指向新目录；2) 新目录内文件不被外部改位内容写穿。
        old_path = root / "MigrateMe"
        if old_path.is_symlink():
            check(os.readlink(old_path) == "archive/2026/MigrateMe",
                  "并发后旧路径兼容链接指向正确")
        # 迁移若已发生，新目录的 readme 必须是迁移原文件，绝不被上传内容写穿
        new_readme = root / "archive/2026/MigrateMe/readme.txt"
        if new_readme.exists():
            check("MIGRATION-MARKER: MigrateMe/readme.txt"
                  in new_readme.read_text(encoding="utf-8"),
                  "新目录原文件未被并发上传写穿")
        # 两个操作都留下了可观察结果：迁移目录或改位落点至少其一
        check(new_readme.exists()
              or any(p.name.startswith("MigrateMe.restored-") for p in root.iterdir()),
              "两个并发操作都产生了可观察的串行结果")


# ---------------------------------------------------------------------------
# 7. Flask 网页端到端
# ---------------------------------------------------------------------------

def test_flask_migration() -> None:
    try:
        from app.web import create_app
    except ImportError as exc:
        print(f"  ⏭️  未安装 Flask（{exc}），跳过 HTTP 用例")
        return

    with tempfile.TemporaryDirectory(prefix="mig-http-") as td:
        td = Path(td)
        root = td / "web-target"
        data_dir = td / "data"
        app = create_app({
            "DATA_DIR": str(data_dir),
            "RESTORE_ROOT": str(root),
            "SECRET_KEY": "selftest-secret",
        })
        app.testing = True
        client = app.test_client()

        client.post("/demo/seed")  # 含迁移演示树
        resp = client.get("/")
        text = resp.get_data(as_text=True)
        check(resp.status_code == 200 and "MigrateMe" in text,
              "首页目录树/下拉包含 MigrateMe")
        check('name="source"' in text and 'name="new_parent"' in text,
              "首页渲染迁移表单的两个目录选择框")
        check("archive/2026" in text, "新父目录下拉包含 archive/2026")

        # 成功迁移
        resp = client.post("/migrate", data={"source": "MigrateMe",
                                             "new_parent": "archive/2026"})
        text = resp.get_data(as_text=True)
        check(resp.status_code == 200, f"POST /migrate 成功（状态 {resp.status_code}）")
        for needle in ("目录迁移完成", "archive/2026/MigrateMe", "旧路径兼容链接",
                       "../../../../shared/outside-note.txt"):
            check(needle in text, f"迁移结果页包含：{needle}")

        mig_files = list((data_dir / "migration_reports").glob("*.json"))
        check(len(mig_files) == 1, "迁移报告已持久化为 JSON")
        rid = mig_files[0].stem
        resp = client.get(f"/migrations/{rid}")
        check(resp.status_code == 200 and "目录迁移完成" in resp.get_data(as_text=True),
              "GET /migrations/<id> 可回看迁移报告")

        # 旧路径读取（HTTP 侧落盘事实）
        check((root / "MigrateMe").is_symlink(), "迁移后旧路径为兼容链接")
        check("MIGRATION-MARKER" in (root / "MigrateMe/readme.txt").read_text(encoding="utf-8"),
              "网页迁移后旧路径可读取原文件")

        # 迁移后上传旧目录名 TAR
        with open(OLD_NAME_TAR, "rb") as fh:
            resp = client.post("/restore",
                               data={"tar": (fh, "old-name-upload.tar")},
                               content_type="multipart/form-data")
        check(resp.status_code == 200, "迁移后旧名 TAR 上传成功")
        check("MigrateMe.restored-1" in resp.get_data(as_text=True),
              "结果页显示旧入口改位到 MigrateMe.restored-1")
        check((root / "MigrateMe.restored-1/old-entry.txt").is_file(),
              "改位文件落盘，新目录未被写穿")

        # 失败迁移（CI 同名占位）→ 422 + 失败报告，盘面不变
        (root / "archive/2026/Other/child").mkdir(parents=True)
        (root / "collide/other").mkdir(parents=True)  # 小写 other 占位
        before = snapshot(root)
        resp = client.post("/migrate", data={"source": "archive/2026/Other",
                                             "new_parent": "collide"})
        check(resp.status_code == 422, f"同名占位迁移返回 422（实际 {resp.status_code}）")
        check("不区分大小写" in resp.get_data(as_text=True),
              "失败页说明 CI 同名拒绝且已复原/未写入")
        check(snapshot(root) == before, "失败迁移未改动盘面")
        failed = list((data_dir / "migration_reports").glob("*.json"))
        check(len(failed) == 2, "失败迁移报告也持久化（共 2 份）")

        # 缺字段
        resp = client.post("/migrate", data={"source": "MigrateMe"})
        check(resp.status_code == 422, "缺少新父目录字段返回 422")


# ---------------------------------------------------------------------------
# 8. CLI 入口
# ---------------------------------------------------------------------------

def test_cli_migration() -> None:
    from app.cli import main

    with tempfile.TemporaryDirectory(prefix="mig-cli-") as td:
        root = Path(td) / "target"
        seed_migration_demo(root)
        (root / "archive/2026").mkdir(parents=True, exist_ok=True)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["migrate", "--source", "MigrateMe", "--new-parent",
                       "archive/2026", "--target", str(root), "--json"])
        out = buf.getvalue()
        check(rc == 0, f"CLI migrate 退出码 0（实际 {rc}）")
        data = json.loads(out)
        check(data["status"] == "committed"
              and data["destination_rel"] == "archive/2026/MigrateMe",
              "CLI --json 输出合法迁移报告")
        check((root / "MigrateMe").is_symlink(), "CLI 迁移后旧路径为兼容链接")

        # CLI 失败退出码 2
        rc2 = main(["migrate", "--source", "MigrateMe", "--new-parent",
                    "archive/2026", "--target", str(root)])
        check(rc2 == 2, "重复迁移（旧路径已是链接/源非真实目录）退出码 2")

        # seed-migration 幂等
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc3 = main(["seed-migration", "--target", str(root)])
        check(rc3 == 0 and "迁移演示树" in buf2.getvalue(), "CLI seed-migration 可运行")


def main_run() -> int:
    tests = [
        ("基本迁移：旧路径读取+随迁链接", test_basic_migration),
        ("深度变浅迁移：外部链接反向重写", test_migration_shallower),
        ("规划拒绝：同名占位/非法关系/危险链接", test_plan_rejections),
        ("迁移中途失败：三注入点精确复原", test_rollback),
        ("迁移后旧名 TAR 上传：改位不写穿", test_old_name_upload),
        ("并发交错：共用盘锁不变量", test_concurrent_interleave),
        ("Flask 网页端到端", test_flask_migration),
        ("CLI 入口", test_cli_migration),
    ]
    for name, fn in tests:
        print(f"\n--- {name} ---")
        try:
            fn()
        except Exception:  # noqa: BLE001
            global FAIL
            FAIL += 1
            FAILURES.append(f"{name} 抛出异常")
            print(f"  💥 {name} 抛出异常：")
            traceback.print_exc()

    print("\n" + "=" * 64)
    print(f"迁移自测结果：通过 {PASS} 项，失败 {FAIL} 项")
    if FAILURES:
        print("失败项：")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("🎉 迁移专项自测全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_run())

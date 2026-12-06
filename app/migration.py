"""共享盘目录迁移引擎（纯标准库）。

业务规则（与 TAR 恢复台共用同一块“不区分大小写的共享盘”，判重键同样是
相对 POSIX 路径的 ``casefold()``）：

1. 在目录树中选择一个**现有目录**（源）与一个**现有父目录**（新父目录），
   把源整体移动到新父目录之下（目录名保持不变）。
2. 新父目录下若已存在仅大小写不同的同名占位（任意类型），按不区分大小写
   **拒绝迁移**（规划阶段失败，零写入），不做改名让位。
3. 迁移完成后，在源的旧路径放一个**相对符号链接**，指向移动后的新目录，
   让使用方仍能通过旧路径读取文件。
4. 随目录一起搬走的**相对符号链接**：
   - 词法目标仍落在被搬走的子树内 → 链接串不变（相对位置未变）；
   - 词法目标落到子树外、且解析为盘内**普通文件** → 重写相对链接串，
     使其仍读到原目标文件（目录深度变化时用 ``..`` 补正）；
   - 其余情形（绝对链接、目标在盘外、目标不是普通文件等）→ 规划阶段拒绝，
     避免迁移后出现静默断链或写穿。
5. 迁移中途失败且盘仍可写时，按操作日志逆序复原：删掉旧路径兼容链接、
   还原被改写的链接串、把目录移回旧位置，恢复到迁移前的盘面。
6. 迁移与 TAR 恢复共用同一把跨进程文件锁（见 :func:`app.engine.restore_lock`），
   因此任何判重都只可能基于“迁移前”或“迁移处理完毕后”的盘面，绝不会在
   迁移的中间态上交错判重。
"""
from __future__ import annotations

import dataclasses
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .engine import ApplyError, PlanError, RestoreError, ci_key, restore_lock

# 处置方式常量（迁移报告行）
STEP_MOVE = "move"                    # 目录整体移动
STEP_COMPAT_LINK = "compat-link"      # 旧路径放兼容符号链接
STEP_LINK_REWRITTEN = "link-rewritten"  # 随迁相对链接被重写
STEP_LINK_KEPT = "link-kept"          # 随迁相对链接无需改动

STEP_LABEL = {
    STEP_MOVE: "目录移动",
    STEP_COMPAT_LINK: "旧路径兼容链接",
    STEP_LINK_REWRITTEN: "随迁链接重写",
    STEP_LINK_KEPT: "随迁链接保持不变",
}


@dataclasses.dataclass
class MigrationStep:
    """迁移计划中的一步（也作为报告的一行）。"""

    kind: str
    path: str                       # 该步骤涉及的相对路径（相对盘根）
    detail: str = ""                # 人类可读说明
    old_link_target: str | None = None
    new_link_target: str | None = None

    def to_row(self) -> dict:
        return {
            "kind": self.kind,
            "kind_label": STEP_LABEL.get(self.kind, self.kind),
            "path": self.path,
            "detail": self.detail,
            "old_link_target": self.old_link_target or "",
            "new_link_target": self.new_link_target or "",
        }


@dataclasses.dataclass
class MigrationReport:
    id: str
    created_at: str
    target_root: str
    status: str                      # 'committed' | 'failed'
    source_rel: str
    new_parent_rel: str
    destination_rel: str
    steps: list[dict]
    counts: dict[str, int]
    error: dict | None = None
    rollback_detail: str | None = None

    def to_json(self) -> dict:
        return dataclasses.asdict(self)


# ---------------------------------------------------------------------------
# 路径校验（词法，先于任何写操作）
# ---------------------------------------------------------------------------

def _validate_rel(rel: str, label: str) -> str:
    """把表单/CLI 传入的相对路径规范化并做安全校验，返回 POSIX 相对路径。"""
    if not isinstance(rel, str) or not rel.strip():
        raise PlanError(f"{label}不能为空")
    rel = rel.strip().replace("\\", "/")
    if rel.startswith("/"):
        raise PlanError(f"{label}必须是相对盘根的路径，收到绝对路径: {rel!r}")
    if "\x00" in rel:
        raise PlanError(f"{label}包含 NUL 字符")
    parts: list[str] = []
    for part in rel.split("/"):
        if part == "" or part == ".":
            continue
        if part == "..":
            raise PlanError(f"{label}包含 '..' 逃逸段: {rel!r}")
        if len(part) > 255:
            raise PlanError(f"{label}组件过长: {part[:32]}...")
        parts.append(part)
    if not parts:
        if rel.strip() in (".", "./", ""):
            return ""  # 盘根
        raise PlanError(f"{label}规范化后为空: {rel!r}")
    return "/".join(parts)


def _real_rel(root: Path, rel: str, label: str) -> str:
    """校验该相对路径在盘内真实存在，且任何一级都不是符号链接（防写穿/防逃逸）。"""
    cur = root
    accumulated: list[str] = []
    for part in rel.split("/"):
        if cur.is_symlink():
            raise PlanError(
                f"{label}的父级 {('/'.join(accumulated) or '盘根')!r} 是符号链接，"
                "拒绝沿链接操作（防止写穿到迁移目录之外）"
            )
        cur = cur / part
        accumulated.append(part)
        if not cur.exists() and not cur.is_symlink():
            raise PlanError(f"{label}不存在: {rel!r}")
    return rel


# ---------------------------------------------------------------------------
# 规划（零写入）
# ---------------------------------------------------------------------------

def _lexical_resolve(link_dir_rel: str, linkname: str) -> str | None:
    """词法解析相对链接目标，返回相对盘根的 POSIX 路径；逃逸盘根返回 None。"""
    if not linkname or linkname.startswith("/") or "\x00" in linkname:
        return None
    base = link_dir_rel.split("/") if link_dir_rel else []
    out: list[str] = []
    for part in base + linkname.split("/"):
        if part == "" or part == ".":
            continue
        if part == "..":
            if not out:
                return None
            out.pop()
        else:
            out.append(part)
    return "/".join(out) if out else None


def _is_within(child_rel: str, ancestor_rel: str) -> bool:
    """child_rel 是否就是 ancestor_rel 或位于其子树内（词法、CI 无关）。"""
    if child_rel == ancestor_rel:
        return True
    prefix = ancestor_rel + "/"
    return child_rel.startswith(prefix)


def _list_symlinks_under(root: Path, source_abs: Path, source_rel: str) -> list[tuple[str, str]]:
    """枚举被搬走子树内的全部符号链接（不跟随），返回 (相对盘根路径, 链接串)。"""
    found: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(source_abs, followlinks=False):
        dp = Path(dirpath)
        # os.walk 会把符号链接目录放进 dirnames；两类名字都要检查并阻止下钻
        kept: list[str] = []
        for d in dirnames:
            p = dp / d
            if p.is_symlink():
                rel = p.relative_to(root).as_posix()
                found.append((rel, os.readlink(p)))
            else:
                kept.append(d)
        dirnames[:] = kept
        for f in filenames:
            p = dp / f
            if p.is_symlink():
                rel = p.relative_to(root).as_posix()
                found.append((rel, os.readlink(p)))
    found.sort(key=lambda x: x[0])
    return found


def build_migration_plan(root: Path, source_rel: str, new_parent_rel: str) -> dict:
    """纯规划：校验并计算迁移目标、兼容链接与随迁链接重写，不触碰磁盘。

    返回 dict：destination_rel / steps / link_rewrites。
    任何不满足规则的情形抛 :class:`PlanError`（尚未写盘）。
    """
    root = Path(root)
    source_rel = _validate_rel(source_rel, "待迁移目录")
    new_parent_rel = _validate_rel(new_parent_rel, "新父目录")

    # 真实存在性 + 全程不得经过符号链接
    _real_rel(root, source_rel, "待迁移目录")
    _real_rel(root, new_parent_rel, "新父目录")

    source_abs = root / source_rel
    new_parent_abs = root / new_parent_rel

    if source_abs.is_symlink() or not source_abs.is_dir():
        raise PlanError(f"待迁移路径不是真实目录: {source_rel!r}")
    if new_parent_abs.is_symlink() or not new_parent_abs.is_dir():
        raise PlanError(f"新父目录不是真实目录: {new_parent_rel!r}")

    source_parts = source_rel.split("/")
    name = source_parts[-1]
    source_parent_rel = "/".join(source_parts[:-1])  # 可能为空串（盘根）

    # 新父目录不能就是源当前父目录（没有位置变化）
    if ci_key(new_parent_rel) == ci_key(source_parent_rel):
        raise PlanError(
            f"新父目录 {new_parent_rel!r} 与源当前所在目录相同，迁移后位置没有变化"
        )
    # 新父目录不能位于源子树内（无法把目录移动到自己的子孙之下）
    if _is_within(new_parent_rel, source_rel):
        raise PlanError(
            f"新父目录 {new_parent_rel!r} 位于待迁移目录 {source_rel!r} 之内，拒绝该移动"
        )

    destination_rel = f"{new_parent_rel}/{name}" if new_parent_rel else name
    destination_abs = root / destination_rel

    # 同名占位（不区分大小写、任意类型，含符号链接本身）→ 拒绝，不做让位
    if destination_abs.is_symlink() or destination_abs.exists():
        raise PlanError(
            f"新位置 {destination_rel!r} 已被同名（不区分大小写）占位占用，"
            "按规则拒绝迁移；请先处理占位后再试"
        )
    # 再用 CI 索引兜底（防止大小写变体在词法拼接名之外漏判）
    for existing in root.rglob("*"):
        try:
            existing_rel = existing.relative_to(root).as_posix()
        except ValueError:
            continue
        if ci_key(existing_rel) == ci_key(destination_rel):
            raise PlanError(
                f"新位置 {destination_rel!r} 与盘内已有路径 {existing_rel!r} "
                "仅大小写不同，按不区分大小写规则拒绝迁移"
            )

    steps: list[MigrationStep] = [
        MigrationStep(
            kind=STEP_MOVE,
            path=destination_rel,
            detail=f"目录 {source_rel} 整体移动到 {destination_rel}",
        )
    ]

    # 旧路径兼容符号链接：相对链接，指向移动后的新目录
    compat_link = os.path.relpath(destination_rel, start=source_parent_rel or ".")
    compat_link = compat_link.replace(os.sep, "/")
    steps.append(
        MigrationStep(
            kind=STEP_COMPAT_LINK,
            path=source_rel,
            detail=f"旧路径 {source_rel} 放置相对符号链接，指向 {destination_rel}",
            old_link_target=None,
            new_link_target=compat_link,
        )
    )

    # 随迁符号链接处理
    link_rewrites: list[tuple[str, str, str]] = []  # (link_rel, old_target, new_target)
    symlinks = _list_symlinks_under(root, source_abs, source_rel)
    for link_rel, linkname in symlinks:
        link_dir_rel = link_rel.rsplit("/", 1)[0] if "/" in link_rel else ""
        if linkname.startswith("/"):
            raise PlanError(
                f"随迁符号链接 {link_rel!r} 是绝对链接 {linkname!r}，"
                "迁移后无法保证语义，按规则拒绝迁移"
            )
        target_rel = _lexical_resolve(link_dir_rel, linkname)
        if target_rel is None:
            raise PlanError(
                f"随迁符号链接 {link_rel!r} 的目标 {linkname!r} 逃出盘根，拒绝迁移"
            )
        target_abs = root / target_rel
        if _is_within(target_rel, source_rel):
            # 目标随源一起搬走，相对位置不变，链接串保持
            steps.append(
                MigrationStep(
                    kind=STEP_LINK_KEPT,
                    path=link_rel,
                    detail=f"链接目标在迁移子树内，相对位置不变，保持 {linkname!r}",
                    old_link_target=linkname,
                    new_link_target=linkname,
                )
            )
            continue
        # 目标在子树外：必须仍是盘内普通文件（不跟随到目录/其他链接）
        if target_abs.is_symlink() or not target_abs.is_file():
            raise PlanError(
                f"随迁符号链接 {link_rel!r} 的目标 {linkname!r}（解析为 {target_rel!r}）"
                "位于迁移子树外且不是盘内普通文件，按规则拒绝迁移"
            )
        # 迁移后链接所在目录：destination_rel + 链接目录相对源根的后缀
        suffix = os.path.relpath(link_dir_rel, start=source_rel).replace(os.sep, "/")
        if suffix == ".":
            new_link_dir_rel = destination_rel
        else:
            new_link_dir_rel = f"{destination_rel}/{suffix}"
        # 以 POSIX 语义重算相对链接串（目标本身不移动）
        new_target = os.path.relpath("/" + target_rel, start="/" + new_link_dir_rel)
        new_target = new_target.replace(os.sep, "/")
        link_rewrites.append((link_rel, linkname, new_target))
        steps.append(
            MigrationStep(
                kind=STEP_LINK_REWRITTEN,
                path=link_rel,
                detail=(
                    f"链接目标 {target_rel!r} 在迁移子树外的盘内普通文件，"
                    f"重写相对指向以继续读到原目标：{linkname} -> {new_target}"
                ),
                old_link_target=linkname,
                new_link_target=new_target,
            )
        )

    return {
        "source_rel": source_rel,
        "new_parent_rel": new_parent_rel,
        "source_parent_rel": source_parent_rel,
        "destination_rel": destination_rel,
        "compat_link": compat_link,
        "steps": steps,
        "link_rewrites": link_rewrites,
    }


# ---------------------------------------------------------------------------
# 应用 + 回滚（带操作日志）
# ---------------------------------------------------------------------------

def apply_migration(root: Path, plan: dict, fault=None) -> list[tuple]:
    """按计划执行迁移；任何失败都逆序复原，抛出 :class:`ApplyError`。

    操作日志项 (op, payload)：
      ("move", (old_rel, new_rel))
      ("rewrite", (link_rel, old_target, new_target))
      ("compat", (link_rel, target))
    """
    root = Path(root)
    source_rel = plan["source_rel"]
    destination_rel = plan["destination_rel"]
    source_abs = root / source_rel
    destination_abs = root / destination_rel
    journal: list[tuple] = []

    def _rollback() -> list[str]:
        errors: list[str] = []
        for op, payload in reversed(journal):
            try:
                if op == "compat":
                    link_rel, _target = payload
                    p = root / link_rel
                    if p.is_symlink():
                        p.unlink()
                elif op == "rewrite":
                    link_rel, old_target, _new_target = payload
                    p = root / link_rel
                    if p.is_symlink() and os.readlink(p) == _new_target:
                        p.unlink()
                        os.symlink(old_target, p)
                elif op == "move":
                    old_rel, new_rel = payload
                    src_now = root / new_rel
                    dst_old = root / old_rel
                    if src_now.exists() and not dst_old.exists():
                        src_now.rename(dst_old)
            except OSError as exc:  # pragma: no cover - 极端环境
                errors.append(f"回滚 {op} {payload} 失败: {exc}")
        return errors

    try:
        # 1) 先改写随迁链接（目录尚未移动，原链接串仍可读，便于失败时还原）
        for link_rel, old_target, new_target in plan["link_rewrites"]:
            if fault is not None:
                fault("rewrite", link_rel)
            link_abs = root / link_rel
            if not link_abs.is_symlink():
                raise ApplyError(f"随迁链接在应用阶段消失或不再是链接: {link_rel}")
            if os.readlink(link_abs) != old_target:
                raise ApplyError(
                    f"随迁链接 {link_rel} 的实际指向与规划不一致，拒绝迁移"
                )
            tmp_abs = link_abs.parent / f".{link_abs.name}.migrate-tmp-{uuid.uuid4().hex[:8]}"
            os.symlink(new_target, tmp_abs)
            os.rename(tmp_abs, link_abs)  # 同盘原子改名替换
            journal.append(("rewrite", (link_rel, old_target, new_target)))

        # 2) 整体移动目录（同文件系统 rename，原子改名）
        if fault is not None:
            fault("move", source_rel)
        if destination_abs.exists() or destination_abs.is_symlink():
            raise ApplyError(f"迁移目标位置在应用阶段被占用: {destination_rel}")
        if not source_abs.is_dir() or source_abs.is_symlink():
            raise ApplyError(f"待迁移目录在应用阶段不再是真实目录: {source_rel}")
        source_abs.rename(destination_abs)
        journal.append(("move", (source_rel, destination_rel)))

        # 3) 旧路径放相对兼容符号链接
        if fault is not None:
            fault("compat", source_rel)
        if source_abs.exists() or source_abs.is_symlink():
            raise ApplyError(f"旧路径在放置兼容链接前被占用: {source_rel}")
        os.symlink(plan["compat_link"], source_abs)
        journal.append(("compat", (source_rel, plan["compat_link"])))

        _verify_migration(root, plan)
    except ApplyError as exc:
        errors = _rollback()
        if errors:
            raise ApplyError(str(exc) + "；回滚亦有错误: " + " | ".join(errors)) from exc
        raise
    except Exception as exc:  # 防御：任何意外都触发复原
        errors = _rollback()
        if errors:
            raise ApplyError(
                f"迁移出现意外错误: {exc}；回滚错误: {' | '.join(errors)}"
            ) from exc
        raise ApplyError(f"迁移出现意外错误（已复原）: {exc}") from exc
    return journal


def _verify_migration(root: Path, plan: dict) -> None:
    """提交前校验：新目录、兼容链接、随迁链接串、旧路径可读性。"""
    source_rel = plan["source_rel"]
    destination_rel = plan["destination_rel"]
    destination_abs = root / destination_rel
    source_abs = root / source_rel

    if not destination_abs.is_dir() or destination_abs.is_symlink():
        raise ApplyError(f"校验失败：目录未移动到新位置 {destination_rel}")
    if not source_abs.is_symlink():
        raise ApplyError(f"校验失败：旧路径兼容符号链接未建立 {source_rel}")
    if os.readlink(source_abs) != plan["compat_link"]:
        raise ApplyError("校验失败：旧路径兼容链接指向与规划不一致")
    # 旧路径必须能跟随读到新目录（使用方仍按旧路径访问）
    if not source_abs.is_dir():
        raise ApplyError("校验失败：旧路径兼容链接无法跟随到迁移后的目录")

    for link_rel, _old_target, new_target in plan["link_rewrites"]:
        # 链接已随目录搬到新位置：destination_rel + 相对源根的后缀
        suffix = os.path.relpath(link_rel, start=source_rel).replace(os.sep, "/")
        moved_rel = destination_rel if suffix == "." else f"{destination_rel}/{suffix}"
        p = root / moved_rel
        if not p.is_symlink():
            raise ApplyError(f"校验失败：随迁链接未随目录移动 {moved_rel}")
        if os.readlink(p) != new_target:
            raise ApplyError(
                f"校验失败：随迁链接 {moved_rel} 指向 {os.readlink(p)!r}，"
                f"期望 {new_target!r}"
            )
        if not os.path.exists(p):
            raise ApplyError(f"校验失败：重写后的随迁链接无法跟随到原目标 {moved_rel}")


# ---------------------------------------------------------------------------
# 顶层入口
# ---------------------------------------------------------------------------

def _counts(plan: dict) -> dict[str, int]:
    kinds = [s.kind for s in plan["steps"]]
    return {
        "steps": len(kinds),
        "moved": kinds.count(STEP_MOVE),
        "compat_links": kinds.count(STEP_COMPAT_LINK),
        "links_rewritten": kinds.count(STEP_LINK_REWRITTEN),
        "links_kept": kinds.count(STEP_LINK_KEPT),
    }


def migrate_directory(
    target_root: str | os.PathLike[str],
    source_rel: str,
    new_parent_rel: str,
    fault=None,
) -> MigrationReport:
    """迁移一个目录并返回可序列化报告；失败抛 :class:`RestoreError` 子类并复原。"""
    root = Path(target_root)
    started = time.time()
    with restore_lock(root):
        plan = build_migration_plan(root, source_rel, new_parent_rel)  # PlanError：零写入
        apply_migration(root, plan, fault=fault)                      # ApplyError：已复原

    report = MigrationReport(
        id=uuid.uuid4().hex[:12],
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        target_root=str(root.resolve()),
        status="committed",
        source_rel=plan["source_rel"],
        new_parent_rel=plan["new_parent_rel"],
        destination_rel=plan["destination_rel"],
        steps=[s.to_row() for s in plan["steps"]],
        counts=_counts(plan),
    )
    report.counts["elapsed_ms"] = int((time.time() - started) * 1000)
    return report


def migration_failure_report(
    target_root: str | os.PathLike[str],
    source_rel: str,
    new_parent_rel: str,
    exc: RestoreError,
) -> MigrationReport:
    """把迁移失败整理成报告对象（供网页持久化/展示）。"""
    return MigrationReport(
        id=uuid.uuid4().hex[:12],
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        target_root=str(Path(target_root).resolve()),
        status="failed",
        source_rel=source_rel or "",
        new_parent_rel=new_parent_rel or "",
        destination_rel="",
        steps=[],
        counts={},
        error={"stage": exc.stage, "type": type(exc).__name__, "message": str(exc)},
        rollback_detail=getattr(exc, "rollback_detail", None),
    )

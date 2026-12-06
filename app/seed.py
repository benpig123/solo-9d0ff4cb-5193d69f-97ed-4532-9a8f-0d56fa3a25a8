"""演示目标盘的“旧文件”种子、目录浏览与重置。

种子文件模拟共享盘上在还原之前就存在的内容，专门用来验证：
- 目标旧文件在大小写撞名时原样保留；
- 同名目录可以合用；
- 归档链接重写后指向旧目录/新路径。
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

# 固定的历史遗留文件：rel(posix) -> 文本内容
LEGACY_FILES: dict[str, str] = {
    "REPORT.TXT": (
        "【目标盘旧文件】季度报告（大写文件名 REPORT.TXT）\n"
        "这份文件在备份还原之前就存在于演示共享盘。\n"
        "备份包里的 Report.txt / report.txt 与它仅大小写不同，\n"
        "应用必须按不区分大小写判重，且绝不能覆盖本文件。\n"
        "LEGACY-MARKER: REPORT.TXT\n"
    ),
    "Docs/old-note.txt": (
        "【目标盘旧文件】Docs 目录里的遗留笔记。\n"
        "备份中的 Docs/ 与 docs/ 是同名目录，应当与本目录合用，\n"
        "新文件落到同一个实际目录中。\n"
        "LEGACY-MARKER: Docs/old-note.txt\n"
    ),
    "DATA/legacy.txt": (
        "【目标盘旧文件】大写 DATA 目录中的遗留文件。\n"
        "备份中的 data/ 目录按 CI 判重应合入已存在的 DATA/，\n"
        "因此 data/config.json 的实际落盘路径是 DATA/config.json，\n"
        "指向 data/config.json 的符号链接必须改写为 ../DATA/config.json。\n"
        "LEGACY-MARKER: DATA/legacy.txt\n"
    ),
    "OLD-README.md": (
        "# 演示共享盘（还原前）\n\n"
        "这里是 Linux 备份将要还原到的本地演示目录。\n"
        "底层文件系统区分大小写，但本应用按不区分大小写规则判重。\n"
        "LEGACY-MARKER: OLD-README.md\n"
    ),
}


@dataclass
class TreeEntry:
    rel: str
    kind: str  # dir / file / symlink / other
    size: int
    depth: int


# ---------------------------------------------------------------------------
# 目录迁移演示种子
# ---------------------------------------------------------------------------

# 迁移演示树的普通文件（rel -> 内容）。设计要点：
# - MigrateMe/ 是待迁移目录，内部既有普通文件，也有相对符号链接；
# - shared/outside-note.txt 位于 MigrateMe 子树之外（盘内普通文件），
#   MigrateMe/links/ext_note 以相对路径指向它，迁移后该链接必须被重写、
#   仍读到原文件；
# - MigrateMe/inner/inside.txt 位于子树内，MigrateMe/links/inside_link
#   指向它，迁移后相对位置不变、链接串保持。
MIGRATION_FILES: dict[str, str] = {
    "MigrateMe/inner/inside.txt": (
        "【迁移演示】位于待迁移目录子树内的普通文件。\n"
        "随目录一起搬走；指向它的相对链接相对位置不变，链接串保持。\n"
        "MIGRATION-MARKER: inside.txt\n"
    ),
    "MigrateMe/readme.txt": (
        "【迁移演示】MigrateMe 目录将被搬到 archive/2026/ 之下，\n"
        "旧路径 MigrateMe 会变成相对符号链接，使用方仍可按旧路径读取本文件。\n"
        "MIGRATION-MARKER: MigrateMe/readme.txt\n"
    ),
    "shared/outside-note.txt": (
        "【迁移演示】位于待迁移目录子树之外的盘内普通文件。\n"
        "MigrateMe/links/ext_note 以相对链接指向我；目录搬走后，\n"
        "该链接必须重写相对指向，仍读到这份原文件而不是断链。\n"
        "MIGRATION-MARKER: shared/outside-note.txt\n"
    ),
}

# 迁移演示树的相对符号链接：rel -> link target（相对该链接所在目录）
MIGRATION_SYMLINKS: dict[str, str] = {
    "MigrateMe/links/inside_link": "../inner/inside.txt",
    "MigrateMe/links/ext_note": "../../shared/outside-note.txt",
}


def seed_migration_demo(root: str | Path) -> list[str]:
    """幂等写入目录迁移演示树，返回本次新建的相对路径（含符号链接）。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    # 预置的迁移落点父目录（网页下拉中直接可选）
    archive_parent = root / "archive/2026"
    if not archive_parent.exists():
        archive_parent.mkdir(parents=True, exist_ok=True)
        created.append("archive/2026")
    for rel, content in MIGRATION_FILES.items():
        dest = root / rel
        if dest.exists() or dest.is_symlink():
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        created.append(rel)
    for rel, target in MIGRATION_SYMLINKS.items():
        link = root / rel
        if link.exists() or link.is_symlink():
            continue
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, link)
        created.append(rel)
    return created


def list_directories(root: str | Path, limit: int = 500) -> list[str]:
    """列出盘内全部真实目录（不跟随符号链接）的相对 POSIX 路径，供网页下拉选择。"""
    root = Path(root)
    if not root.exists():
        return []
    dirs: list[str] = []
    for dirpath, dirnames, _filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        kept: list[str] = []
        for d in dirnames:
            p = dp / d
            if p.is_symlink():
                continue  # 兼容链接目录不参与“真实目录”选择
            kept.append(d)
            dirs.append(p.relative_to(root).as_posix())
        dirnames[:] = kept
    dirs.sort()
    return dirs[:limit]



def seed_demo(root: str | Path, *, overwrite: bool = False) -> list[str]:
    """写入遗留演示文件。已存在的路径默认保留不动，返回本次新建的相对路径。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    for rel, content in LEGACY_FILES.items():
        dest = root / rel
        if dest.exists() or dest.is_symlink():
            if not overwrite:
                continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        created.append(rel)
    return created


def reset_demo(root: str | Path) -> list[str]:
    """清空演示目录中的全部内容（目录本身保留）。

    仅用于本地反复自测；带基础安全护栏，拒绝清空根目录/家目录。
    返回被删除的顶层条目名。
    """
    root = Path(root).resolve()
    if root == Path("/").resolve() or root == Path.home().resolve():
        raise ValueError(f"拒绝重置危险路径: {root}")
    root.mkdir(parents=True, exist_ok=True)
    removed: list[str] = []
    for child in list(root.iterdir()):
        removed.append(child.name)
        if child.is_symlink() or child.is_file():
            child.unlink()
        elif child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    return removed


def list_tree(root: str | Path, limit: int = 500) -> list[TreeEntry]:
    """列出目标盘当前内容（不跟随符号链接），按路径排序、带深度。"""
    root = Path(root)
    if not root.exists():
        return []
    entries: list[TreeEntry] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        if dp != root:
            rel = dp.relative_to(root).as_posix()
            entries.append(
                TreeEntry(rel=rel, kind="dir", size=0, depth=rel.count("/") + 1)
            )
        for d in list(dirnames):
            p = dp / d
            if p.is_symlink():
                rel = p.relative_to(root).as_posix()
                entries.append(
                    TreeEntry(rel=rel, kind="symlink", size=0, depth=rel.count("/") + 1)
                )
                dirnames.remove(d)
        for f in filenames:
            p = dp / f
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                kind = "symlink"
                size = 0
            elif p.is_file():
                kind = "file"
                size = p.stat().st_size
            else:
                kind = "other"
                size = 0
            entries.append(
                TreeEntry(rel=rel, kind=kind, size=size, depth=rel.count("/") + 1)
            )
    entries.sort(key=lambda e: e.rel)
    return entries[:limit]

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分组（spaces）通用纯函数与索引：三个迁移脚本共享的单一事实源

为什么单独一个模块（评审 S-D#4）：
  此前 `_norm_fs_path` / `_has_space_table` / `_space_table_cols` / `_space_alive` /
  `SpaceIndex` / `_resolve_local_device_id` 在 migrate.py、migrate_session.py、
  migrate_project.py 各有一份平行实现，容易「改一处忘改另外两处」导致口径漂移。
  本模块只依赖 Python 标准库（不反向 import 任何迁移脚本，杜绝循环依赖），
  三个脚本统一从这里 import。

约定：
  - spaces.deleted_at 存活哨兵：-1 或 NULL（老库可能为 NULL）；毫秒时间戳 = 已软删
  - 路径比较键统一分隔符与盘符；仅 Windows 平台忽略大小写，POSIX 保留大小写
  - 本模块由 git clone / tarball 整目录分发，随 scripts/ 其他脚本一起存在
"""

import os
import stat
import platform
import posixpath
import re
import sqlite3
import uuid
from pathlib import Path

SPACE_ALIVE_SQL = "(deleted_at IS NULL OR deleted_at = -1)"

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def is_link_or_reparse(p: Path) -> bool:
    """包括 Windows 目录联接和已断开的符号链接。"""
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def ensure_writable(p: Path) -> None:
    """只处理本目录树的普通文件和目录。无法确认类型时也不跟随链接。"""
    pending = [p]
    while pending:
        item = pending.pop()
        try:
            if is_link_or_reparse(item):
                continue
            mode = item.lstat().st_mode
            if stat.S_ISDIR(mode):
                pending.extend(item.iterdir())
            if not mode & stat.S_IWRITE:
                os.chmod(item, mode | stat.S_IWRITE)
        except OSError:
            continue


def guard_test_home(root) -> None:
    """测试结构性防呆（评审 S-D#1 / K18，三脚本共用）：

    当 WORKBUDDY_MIGRATE_TEST_GUARD == "1" 时（测试 runner 在 import 时开启并被子进程
    继承），任何解析/绑定结果落在真实用户 `~/.workbuddy` 或 `~/.workbuddy-ai` 内部都
    直接抛 RuntimeError —— 从底层结构上杜绝测试误写真实生产库，不依赖人工记 assert。
    """
    import os
    if os.environ.get("WORKBUDDY_MIGRATE_TEST_GUARD") != "1":
        return
    rp = Path(root).resolve()
    real_bases = {Path.home().resolve()}
    for env_k in ("USERPROFILE", "HOME"):
        if os.environ.get(env_k):
            try:
                real_bases.add(Path(os.environ[env_k]).resolve())
            except OSError:
                pass
    for hb in real_bases:
        for dname in (".workbuddy", ".workbuddy-ai"):
            real_data = (hb / dname).resolve()
            if rp == real_data or real_data in rp.parents:
                raise RuntimeError(
                    f"[测试保护] 检测到测试模式（WORKBUDDY_MIGRATE_TEST_GUARD=1）解析到真实用户数据目录：{rp}，"
                    "已拒绝！请设置 WORKBUDDY_MIGRATE_HOME 或显式 home 指向临时目录。")


def to_int(v, default=0) -> int:
    """宽松转 int（独立实现，避免 import 业务脚本产生循环依赖）"""
    if v in (None, ""):
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def norm_fs_raw(p) -> str:
    """仅统一分隔符与盘符小写、折叠路径段、去尾斜杠，不改字母大小写（供相对段截取）"""
    if not p:
        return ""
    s = str(p).strip().replace("\\", "/")
    s = posixpath.normpath(s)
    s = re.sub(r"^([A-Za-z]):", lambda m: m.group(1).lower(), s)
    if s != "/" and s.endswith("/"):
        s = s.rstrip("/") or "/"
    return s


def norm_fs_path(p) -> str:
    """跨平台路径比较键：统一分隔符与盘符；仅 Windows 平台忽略大小写，POSIX 保留大小写"""
    s = norm_fs_raw(p)
    if s and platform.system() == "Windows":
        s = s.lower()
    return s


def path_key(p) -> str:
    """路径比较键（与 norm_fs_path 同口径）"""
    return norm_fs_path(p)


def is_win_style_path(p) -> bool:
    """按【源路径形态】判断是否为 Windows 风格路径（盘符 X:/ 或 X:\\，或 UNC //、\\\\）

    用于跨设备导入分组时判断【源机】路径比较是否忽略大小写——不能按目标机 OS 判，
    否则 Windows 包导入 macOS/Linux 时 `c:/work/proj` 与 `C:/Work/Proj` 被判成两个目录。
    """
    s = str(p or "").strip()
    return bool(re.match(r"^[A-Za-z]:[\\/]", s)) or s.startswith(("//", "\\\\"))


def is_clean_fs_path(p) -> bool:
    """来自不可信包的目录路径：拒绝含 '..' 段与非绝对路径形态"""
    if not isinstance(p, str) or not p.strip():
        return False
    s = p.strip().replace("\\", "/")
    if any(seg == ".." for seg in s.split("/")):
        return False
    return bool(re.match(r"^([A-Za-z]:/|/)", s))


def space_alive(row: dict) -> bool:
    """分组是否未被软删（-1 / NULL = 未删除，毫秒时间戳 = 已删除）"""
    v = (row or {}).get("deleted_at")
    return v is None or to_int(v, -1) == -1


def has_space_table(conn, name: str) -> bool:
    """库里是否有 spaces / space_folders 表（conn 或 cursor 均可传入）

    查询失败（如库文件损坏）抛 sqlite3.Error 由调用方处理 —— 不能吞成 False，
    否则「库损坏读不出」会被误判成「旧版没有 spaces 表」而跳过报成功。
    """
    if name not in ("spaces", "space_folders"):
        raise ValueError(f"非预期的表名：{name!r}（只允许 spaces / space_folders）")
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def space_table_cols(conn, table: str) -> list:
    """spaces / space_folders 的列名（白名单表名，防拼进 PRAGMA 的表名注入）"""
    if table not in ("spaces", "space_folders"):
        raise ValueError(f"非预期的表名：{table!r}（只允许 spaces / space_folders）")
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def best_space(cands: list) -> dict:
    """候选分组排序取最优：last_activity_at DESC、created_at DESC、id ASC（确定性）"""
    return sorted(
        cands,
        key=lambda sp: (-to_int(sp.get("last_activity_at")),
                        -to_int(sp.get("created_at")),
                        str(sp.get("id") or "")),
    )[0]


def _sp_sort_key_desc(sp: dict):
    return (-to_int(sp.get("last_activity_at")),
            -to_int(sp.get("created_at")),
            str(sp.get("id") or ""))


def resolve_local_device_id(conn, target_uid: str) -> str:
    """解析目标库本机的 device_id（非空 36 位 UUID，确定性；绝不返回空串）

    优先级：
      ① 目标数据根目录下客户端持久化的 `device-id` / `device-id.machine` 文件
         （已在真实客户端实测验证：国内版与国际版根目录均存在这两个文件，值为 36 位
          UUID，且与同库 spaces.device_id 全部行完全一致）；
      ② 目标 `spaces` 表中非空且格式合法的 device_id（按出现次数 DESC、字典序 ASC 取第一条）；
      ③ 全新空库时基于目标库路径与账号生成稳定的 UUID5。
    """
    db_file = ""
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main" and row[2]:
                db_file = row[2]
                break
    except sqlite3.Error:
        pass
    if db_file:
        root_dir = Path(db_file).resolve().parent
        for fn in ("device-id", "device-id.machine"):
            f = root_dir / fn
            try:
                if f.is_file():
                    val = f.read_text(encoding="utf-8", errors="ignore").strip()
                    if _UUID_RE.match(val):
                        return val
            except OSError:
                continue
    # 遍历排序后的非空值，取第一个格式合法的（避免脏字符串挤掉后面的合法 UUID）
    for r in conn.execute(
            "SELECT device_id FROM spaces WHERE device_id IS NOT NULL AND device_id != '' "
            "GROUP BY device_id ORDER BY COUNT(*) DESC, device_id ASC").fetchall():
        if r and r[0]:
            val = str(r[0]).strip()
            if _UUID_RE.match(val):
                return val
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"workbuddy-device:{target_uid}:{db_file or 'local'}"))


class SpaceIndex:
    """目标账号存活分组的内存索引（migrate / migrate_session / migrate_project 共用）

    所有读取限定 `user_id = target_uid` 且未软删；一次查询复用，复制新分组后调
    `add_copied()` 并入索引。构造参数既接受 sqlite3.Connection 也接受 Cursor。
    同一路径被多个存活组关联时，活跃度更高（created_at 更晚）的分组优先占用 path_map。
    """

    def __init__(self, conn, target_uid):
        self.conn = self.cur = conn
        self.target_uid = target_uid
        self.has_spaces = has_space_table(conn, "spaces")
        self.has_folders = self.has_spaces and has_space_table(conn, "space_folders")
        self.rows = []
        self.by_id = {}
        self.path_map = {}     # norm path -> space_id
        self.folder_norm = {}  # space_id -> [norm path, ...]（session 侧惯用名）
        self.sp_paths = {}     # space_id -> set(norm path)（project 侧惯用名，与上面同步）
        self._load()

    def _load(self):
        self.rows, self.by_id, self.path_map, self.folder_norm, self.sp_paths = [], {}, {}, {}, {}
        if not self.has_spaces:
            return
        cols = space_table_cols(self.conn, "spaces")
        self.rows = [dict(zip(cols, r)) for r in self.conn.execute(
            f"SELECT * FROM spaces WHERE user_id = ? AND {SPACE_ALIVE_SQL}", (self.target_uid,))]
        self.by_id = {sp["id"]: sp for sp in self.rows}
        fmap = {}
        if self.has_folders:
            for r in self.conn.execute(
                    "SELECT sf.space_id, sf.path FROM space_folders sf"
                    " JOIN spaces sp ON sp.id = sf.space_id"
                    " WHERE sp.user_id = ? AND (sp.deleted_at IS NULL OR sp.deleted_at = -1)",
                    (self.target_uid,)):
                fmap.setdefault(r[0], []).append(r[1])
        for sp in sorted(self.rows, key=_sp_sort_key_desc):
            self._index_row(sp, fmap.get(sp["id"], []))

    def _index_row(self, sp: dict, folder_list: list):
        spid = sp["id"]
        keys = []
        items = [sp.get("primary_folder_path"), sp.get("create_folder_path")] + list(folder_list or [])
        for p in items:
            np = norm_fs_path(p)
            if np and np not in keys:
                keys.append(np)
        self.folder_norm[spid] = keys
        self.sp_paths[spid] = set(keys)
        # 更活跃的组先入（_load 按活跃度降序遍历），已占用的路径不覆盖
        for np in keys:
            if np not in self.path_map:
                self.path_map[np] = spid

    def add_copied(self, row: dict, folders: list):
        """复制进库的分组并入索引（不抢占已有更活跃组的同路径映射）"""
        if not self.has_spaces:
            return
        self.rows.append(row)
        self.by_id[row["id"]] = row
        self._index_row(row, [f.get("path") for f in (folders or []) if isinstance(f, dict)])

    def find_by_paths(self, paths, name=None):
        """按 paths 传入顺序逐路径匹配；都不匹配且满足安全条件时才走名称兜底

        名称兜底规则（防误挂同名无关组）：
          - 请求方必须至少有一个有效路径（nkeys 非空）——零路径信息时仅凭「默认」之类
            同名挂组极易挂错，宁可返回 None 落未分组（保证可见）也不盲挂（S-D#3）；
          - 候选同名组必须【自身没有任何已知路径】（sp_keys 为空）：若候选组有已知路径，
            那些路径已进 path_map 并在上面试过且未命中，说明不是同一目录，不能再按名字
            把它强行挂上；只有候选组是「无目录路径记录的空名组」时才允许按名称认领。
        """
        if not self.has_spaces:
            return None
        for p in paths or []:
            np = norm_fs_path(p)
            if np and np in self.path_map:
                sp = self.by_id.get(self.path_map[np])
                if sp is not None:
                    return sp
        if name:
            nkeys = {norm_fs_path(p) for p in (paths or []) if norm_fs_path(p)}
            if not nkeys:
                return None
            cands = []
            for sp in self.rows:
                if (sp.get("name") or "") != name:
                    continue
                sp_keys = set(self.sp_paths.get(sp["id"]) or ())
                if sp_keys:
                    continue
                cands.append(sp)
            if cands:
                return best_space(cands)
        return None

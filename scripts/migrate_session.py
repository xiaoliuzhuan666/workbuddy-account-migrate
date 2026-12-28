#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 单对话跨版本迁移工具（国内版 ⇄ 国际版）

与 migrate.py 的区别：
  - migrate.py        : 整个账号的数据合并（Session/Memory/Connector），同一版本内
  - migrate_session.py: 只迁移「一个对话」，且支持跨版本（国内 ⇄ 国际）

设计要点：
  1. 不修改 migrate.py，通过 import 复用它的函数与路径常量
  2. 默认 move（迁移后删除源），可选 copy
  3. 目标已存在时分级询问：
     - 硬冲突（ID 相同）   → 覆盖 / 不操作
     - 软冲突（标题相同）  → 覆盖 / 不覆盖（跳过）/ 不操作
     询问时展示最后活动时间、消息数、对话大小等差异，并给出建议
  4. 迁移前要求两个版本的客户端都已关闭（否则 WAL 未落盘 + 内存缓存会覆盖写入）

用法:
  python3 scripts/migrate_session.py                                  # 交互式向导
  python3 scripts/migrate_session.py --list                           # 列出国内版对话
  python3 scripts/migrate_session.py --list --from intl               # 列出国际版对话
  python3 scripts/migrate_session.py --from domestic --to intl \\
          --session-id <SESSION_ID>                                   # 迁移指定对话（默认 move，支持前缀）
  python3 scripts/migrate_session.py --from domestic --to intl --session-id <ID> --mode copy
  python3 scripts/migrate_session.py --from domestic --to intl --session-id <ID> --dry-run
  python3 scripts/migrate_session.py --backups                        # 列出备份
  python3 scripts/migrate_session.py --rollback <TAG>                 # 回滚
  python3 scripts/migrate_session.py --repair-spaces                  # 修复旧版迁移遗留的
                                                                      # 悬空分组引用（对话能搜到
                                                                      # 但分组/最近里不显示）

环境变量:
  WORKBUDDY_MIGRATE_HOME   覆盖 home 目录（测试用，指向临时 fixture）

平台兼容性:
  仅 Windows 实测通过（Windows 11 + Python 3.13）。
  macOS / Linux 的路径逻辑沿用 migrate.py 的跨平台实现（路径走 pathlib、
  进程检测在 Windows 用 tasklist、其他平台用 ps），但未经实测，欢迎反馈。
"""

import argparse
import base64
import io
import json
import ntpath
import os
import tempfile
import platform
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

# 复用原脚本：把 scripts/ 目录加入模块搜索路径
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    import migrate as legacy  # 原迁移脚本，复用其函数避免重复实现
except ImportError:
    legacy = None

# Windows 终端可能使用 GBK/CP936 编码，强制 UTF-8 避免 emoji 崩溃。
# 注意：migrate.py 顶层已经做过同样的包装，这里必须先判断编码再包装，
# 否则二次包装会让上一个 wrapper 被 GC 时关闭共享 buffer，导致输出全部失效。
if platform.system() == "Windows":
    for _name in ("stdout", "stderr"):
        _stream = getattr(sys, _name)
        _enc = (getattr(_stream, "encoding", "") or "").lower().replace("-", "")
        if _enc != "utf8":
            try:
                _stream.flush()
                setattr(
                    sys, _name,
                    io.TextIOWrapper(_stream.buffer, encoding="utf-8", errors="replace", line_buffering=True),
                )
            except Exception:
                pass

# ---------------------------------------------------------------- 常量

# 备份 meta 布局版本：v3 起正文按 {slug}/{name} 存（v2 及更早是平铺 name）
BACKUP_META_VERSION = 3

EDITIONS = {"domestic": "国内版", "intl": "国际版"}
EDITION_DIR = {"domestic": ".workbuddy", "intl": ".workbuddy-ai"}

# 客户端进程检测（PROC_KEYWORDS / _is_self_process / _client_display_name /
# find_running_clients / require_clients_closed）只有 migrate.py 一份实现，
# 本脚本通过 import 复用 —— 见下方「进程检测」段落。

# 原脚本中依赖全局路径的变量，绑定 edition 时需要临时替换
# 说明：新版 migrate.py（国际版适配后）新增了 STORAGE_JSON / ACCOUNT_SNAPSHOT 两个
# 登录态相关的全局变量，它们同样指向"当前生效的数据目录"，必须一起绑定，
# 否则复用 legacy.get_current_user_id() 时会读到真实机器的登录态。
_LEGACY_PATH_VARS = (
    "WORKBUDDY_DIR",
    "DB_PATH",
    "MEMORY_DIR",
    "CONNECTORS_DIR",
    "TASKS_DIR",
    "BACKUP_DIR",
    "ACCOUNT_SNAPSHOT",
    "STORAGE_JSON",
)

# 用户取消标记：各取消点只 print 就 return，main() 无法区分「取消」与「成功」。
# 用可变容器记一笔（不需要每处 global），__main__ 据此以非零退出。
_STATE = {"cancelled": False}

# ---------------------------------------------------------------- 通用工具


def resolve_home() -> Path:
    """home 目录，支持环境变量覆盖（测试时指向临时 fixture）"""
    env = os.environ.get("WORKBUDDY_MIGRATE_HOME")
    return Path(env).expanduser().resolve() if env else Path.home().resolve()


def _to_int(v, default=0) -> int:
    """宽松转 int：DB 里的时间/用量字段偶尔不是数字（写成了 ISO 串或空串），
    直接 int() 会 ValueError，在 --list 的循环里等于一条脏数据让整个命令崩掉。"""
    if v in (None, ""):
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def fmt_size(n) -> str:
    """字节数格式化"""
    n = int(n or 0)
    if n <= 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def fmt_time(ms) -> str:
    """毫秒时间戳 → MM-DD HH:MM"""
    if not ms:
        return "-"
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%m-%d %H:%M")
    except Exception:
        return "-"


def fmt_delta(ms) -> str:
    """毫秒差 → 人类可读"""
    ms = abs(int(ms or 0))
    sec = ms // 1000
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        return f"{sec // 60} 分钟"
    if sec < 86400:
        h, m = divmod(sec // 60, 60)
        return f"{h} 小时 {m} 分钟"
    d, h = divmod(sec // 3600, 24)
    return f"{d} 天 {h} 小时"


def ask_yes_no(prompt: str) -> bool:
    """统一的 y/N 确认，管道输入耗尽时视为取消而非抛异常"""
    try:
        ans = input(prompt).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return ans == "y"


def dw(s) -> int:
    """字符串的显示宽度（中文等宽字符占 2 列）"""
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in str(s))


def pad(s, width, align="left") -> str:
    """按显示宽度补齐，保证中文表格对齐"""
    s = str(s)
    gap = max(0, width - dw(s))
    return s + " " * gap if align == "left" else " " * gap + s


def clip(s, width) -> str:
    """按显示宽度截断，超出部分用 … 表示"""
    s = str(s)
    if dw(s) <= width:
        return s
    out, acc = "", 0
    for ch in s:
        w = dw(ch)
        if acc + w > width - 1:
            break
        out += ch
        acc += w
    return out + "…"


def text_of(content) -> str:
    """从消息 content 中取出纯文本（content 可能是字符串或块数组）"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                # 正文块类型可能是 text / input_text / output_text，只要带 text 字段就取
                if "text" in c:
                    parts.append(str(c.get("text", "")))
                elif "content" in c:
                    parts.append(text_of(c.get("content")))
                elif c.get("type") in ("tool_use", "server_tool_use", "tool_result"):
                    # 工具调用块没有 text：取工具名 + 关键入参，否则"最后提问"会空白
                    name = c.get("name") or c.get("tool_name") or "工具调用"
                    detail = c.get("input")
                    if isinstance(detail, dict):
                        keys = ("command", "path", "file_path", "query", "url", "pattern")
                        hint = next(
                            (str(detail[k]) for k in keys if detail.get(k)), ""
                        )
                        detail = hint
                    tail = f"（{detail}）" if detail else ""
                    parts.append(f"{name}{tail}")
        return " ".join(p for p in parts if p)
    return ""


# ---------------------------------------------------------------- 进程检测
#
# 复用 migrate.py 的实现（见文件头「不修改 migrate.py，通过 import 复用它的函数」）。
# 这里以前抄了一份几乎逐行相同的 _is_self_process / _client_display_name /
# find_running_clients / require_clients_closed —— 两份实现各自漂移
# （连 require_clients_closed 的签名都长得不一样），而且后抄的那份没有测试覆盖。
# 现在只保留一层薄委托，进程检测逻辑只有 migrate.py 一份。


def require_clients_closed(force=False, assume_closed=False) -> bool:
    """确认客户端已关闭；检测不可信、或检测到客户端时返回 False

    与 migrate.py 的签名保持一致（多一个 assume_closed）：
    - `assume_closed=True`：进程检测**失败**（拿不到结果）时按「客户端已全部退出」
      谨慎继续；**真检测到**客户端仍在运行照样拦截
    - `force=True`：一把关掉整项检查（连真检测到也放行），风险更大
    """
    if legacy is None or not hasattr(legacy, "require_clients_closed"):
        # 拿不到 migrate.py =「完全没有检测手段」，比「检测失败」更严重：
        # 不能因为给了 --force 就直接改库删文件，至少要一次显式确认。
        print("⚠️  未找到 scripts/migrate.py，无法确认客户端是否已关闭")
        print("   这种情况下继续 = 在客户端可能持锁、WAL 未落盘的状态下改库删文件。")
        if not (force or assume_closed):
            print("   若已确认两个版本的客户端都已退出，"
                  "可用 --assume-clients-closed（或风险更大的 --force）继续。")
            return False
        # 以前这里只认 --force，却提示了 --assume-clients-closed：照提示做了照样被拦。
        # 两者语义在这个分支里其实一样（都表示"我已确认客户端退出"），
        # 但连检测手段都没有，所以仍要再确认一次。
        print(f"   已给 {'--force' if force else '--assume-clients-closed'}，"
              f"但这里连检测手段都没有，需要你再确认一次。")
        return ask_yes_no("   确认两个版本的 WorkBuddy 都已完全退出？(y/N): ")
    return legacy.require_clients_closed(force=force, assume_closed=assume_closed)


# ---------------------------------------------------------------- 版本路径


@dataclass
class EditionPaths:
    """一个 WorkBuddy 版本的数据目录布局"""

    name: str
    root: Path
    db: Path
    memory_dir: Path
    connectors_dir: Path
    tasks_dir: Path
    projects_dir: Path
    sessions_dir: Path
    backup_dir: Path
    account_snapshot: Path

    @property
    def label(self) -> str:
        return EDITIONS.get(self.name, self.name)

    def exists(self) -> bool:
        return self.db.exists()

    @contextmanager
    def bind_legacy(self):
        """把本 edition 的路径写入原脚本的全局变量，从而复用它的函数

        原脚本（migrate.py）用模块级全局变量保存路径，这里临时替换后调用
        legacy.get_session_counts() 等函数即可作用于指定版本，退出时恢复。
        """
        if legacy is None:
            yield
            return
        saved = {k: getattr(legacy, k, None) for k in _LEGACY_PATH_VARS}
        try:
            legacy.WORKBUDDY_DIR = self.root
            legacy.DB_PATH = self.db
            legacy.MEMORY_DIR = self.memory_dir
            legacy.CONNECTORS_DIR = self.connectors_dir
            legacy.TASKS_DIR = self.tasks_dir
            legacy.BACKUP_DIR = self.backup_dir
            legacy.ACCOUNT_SNAPSHOT = self.account_snapshot
            # 登录态来源必须跟着本次绑定的版本走，不能沿用 import 时算好的平台路径：
            # 国际版若仍读国内版 storage.json，兜底分支会把国内 uid 当国际版当前账号写进
            # intl 库 → "迁移成功但对话消失"（正是 migrate.py 里 _storage_json_for 修的那个坑）。
            try:
                legacy.STORAGE_JSON = legacy._storage_json_for(self.root)
            except AttributeError:
                # 老版本 migrate.py 没有这个 helper：至少按目录名切断国际版
                legacy.STORAGE_JSON = (
                    None if self.root.name == ".workbuddy-ai" else legacy.STORAGE_JSON
                )
            yield
        finally:
            for k, v in saved.items():
                setattr(legacy, k, v)


def _guard_test_home(root: Path) -> None:
    """委托 spaces_common.guard_test_home（测试结构性 home 防呆，三脚本共用）"""
    from spaces_common import guard_test_home
    guard_test_home(root)


def resolve_edition(name: str, home: Optional[Path] = None) -> EditionPaths:
    """解析某个版本的数据目录"""
    home = Path(home).expanduser().resolve() if home is not None else resolve_home()
    root = home / EDITION_DIR[name]
    _guard_test_home(root)
    return EditionPaths(
        name=name,
        root=root,
        db=root / "workbuddy.db",
        memory_dir=root / "memory",
        connectors_dir=root / "connectors",
        tasks_dir=root / "tasks",
        projects_dir=root / "projects",
        sessions_dir=root / "sessions",
        backup_dir=root / "migrate_backups",
        account_snapshot=root / "storage" / "skeleton" / "account-snapshot.json",
    )


def cwd_to_slug(cwd: str) -> str:
    """工作目录 → projects 子目录名

    C:\\Users\\alice\\WorkBuddy\\2026-09-10-14-49-02
      → c-Users-alice-WorkBuddy-2026-09-10-14-49-02
    \\\\server\\share\\proj
      → unc-server-share-proj        （UNC 网络盘，前缀 unc- 以免与本地目录混淆）
    """
    if not cwd:
        return ""
    s = str(cwd)
    unc = s.startswith("\\\\") or s.startswith("//")
    s = re.sub(r"^([A-Za-z]):", lambda m: m.group(1).lower(), s)
    s = s.replace("\\", "-").replace("/", "-")
    s = re.sub(r"-{2,}", "-", s).strip("-")
    if unc and s:
        # 去掉 UNC 前导分隔符后得到的片段，加前缀标识来源
        s = "unc-" + s
    return s


# ---------------------------------------------------------------- 数据库访问


def connect_ro(db: Path):
    """只读连接（URI 模式，能正确读到尚未 checkpoint 的 WAL 内容）"""
    if not db or not db.exists():
        return None
    try:
        return sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
    except Exception:
        return None


def connect_rw(db: Path):
    """读写连接

    ⚠️  sqlite3.connect() 对不存在的路径会**凭空创建一个空库**：目标库缺失时
    以前会建出一个空 workbuddy.db，接着报 "no such table: sessions"，被顶层
    包装成「目标库结构比源版本新」——提示完全误导，还留下一个垃圾库文件。
    精确回滚 / --full / 源侧插回都可能踩到。
    """
    if not db or not Path(db).exists():
        raise RuntimeError(
            f"数据库不存在：{db}（不会自动创建空库，请确认版本 / 数据目录选对了）"
        )
    return sqlite3.connect(str(db))



def table_columns(conn, table):
    """读取表列名

    表名会被拼进 `PRAGMA table_info(...)`（标识符没法参数化），所以这里用
    **白名单**兜住：将来若有人误把外部输入传进来，宁可报错也不要把它拼进 SQL。

    ⚠️ 用 `raise` 而不是 `assert`：`python -O` 会把 assert 整段剥掉，防护静默
    消失；而且 AssertionError 顶层不捕（只捕 RuntimeError / sqlite3.Error），
    触发时是一段 traceback 而不是可操作提示。
    """
    if table not in ("sessions", "session_usage"):
        raise ValueError(f"非预期的表名：{table!r}（只允许 sessions / session_usage）")
    try:
        return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    except Exception:
        return []


def _report_verify(ok_text: str, n: int, expect: int = 1) -> bool:
    """打印写入验证结果，返回是否通过

    以前这几处只把 COUNT(*) 打印出来（"验证命中 n 行"），不做任何断言：
    写入实际没生效时照样显示 ✅，用户会被误导。
    """
    if n == expect:
        print(f"  ✅ {ok_text}（验证命中 {n} 行）")
        return True
    print(f"  ⚠️  验证异常：{ok_text} —— 预期 {expect} 行，实际 {n} 行，请人工确认")
    return False


def _warn_db_unreadable(ep: "EditionPaths"):
    """只读连接打不开时，区分「库不存在」与「库存在但读不到」

    以前两种情况都返回空/None，调用方无法区分"没有对话"和"读不到库"，
    会把「客户端还开着、库被独占」误报成「这个版本没有对话」。
    """
    if ep.db.exists():
        print(f"⚠️  无法以只读方式打开 {ep.label} 数据库：{ep.db}")
        print("     可能被其他进程独占（客户端未关闭？）。下面的结果可能不完整。")
    else:
        print(f"⚠️  {ep.label} 数据库不存在：{ep.db}")


def fetch_session_row(ep: EditionPaths, session_id: str):
    """按 id（或 id 前缀）取一行 session，返回 dict；找不到返回 None"""
    conn = connect_ro(ep.db)
    if conn is None:
        _warn_db_unreadable(ep)
        return None
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None and len(session_id) >= 4:
            # 支持前缀匹配。ESCAPE 是必须的：用户粘贴的 id 里若含 % 或 _ ，
            # 不加转义会被当成通配符（不是注入风险，但会误匹配到别的对话）
            esc = session_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            rows = conn.execute(
                "SELECT * FROM sessions WHERE id LIKE ? ESCAPE '\\' "
                "ORDER BY last_activity_at DESC",
                (esc + "%",),
            ).fetchall()
            if len(rows) == 1:
                row = rows[0]
            elif len(rows) > 1:
                print(f"❌ 前缀 {session_id} 匹配到多个对话：")
                for r in rows:
                    print(f"   {r['id']}  {str(r['title'])[:40]}")
                return None
        return dict(row) if row else None
    finally:
        conn.close()


def list_sessions(ep: EditionPaths, query=None):
    """列出某版本的全部对话（按最后活动时间倒序）"""
    conn = connect_ro(ep.db)
    if conn is None:
        _warn_db_unreadable(ep)
        return []
    try:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM sessions ORDER BY last_activity_at DESC")]
    finally:
        conn.close()

    if query:
        q = query.lower()
        rows = [
            r for r in rows
            if q in str(r.get("title") or "").lower()
            or q in str(r.get("cwd") or "").lower()
            or q in str(r.get("id") or "").lower()
        ]
    return rows


def _uid_src_text(how: str) -> str:
    """uid 来源的**用户可见**说明

    内部标签（`account-snapshot` / `db-majority` 之类）不该直接打印给用户看；
    拿得到 migrate.py 时优先用它的映射表，保证两个脚本说法一致。
    """
    if legacy is not None and hasattr(legacy, "uid_source_label"):
        return legacy.uid_source_label(how)
    # 拿不到 migrate.py 时不要把「找不到 migrate.py」当成来源说明 —— 那是在描述
    # 环境而不是账号来源，用户会被引去修一个其实没坏的环境。
    return f"未知来源（{how}）"


def _warn_weak_target_uid(how: str):
    """目标账号是「猜」出来的时候说清楚风险

    登录态文件（account-snapshot / 平台 storage.json）都读不到时只剩 DB 推断，
    而典型机器恰恰是**旧账号的 session 更多** —— 拿它当目标账号，对话会被挂到
    旧账号名下，UI 里就"消失"了（H1 描述的正是这条路径）。

    ⚠️ 判据必须跟 `get_current_uid()` 返回的标签一致：以前 `how` 恒为
    "legacy(...)"（DB 推断在 migrate.py 内部就返回了），这个告警一次都没触发过。
    """
    if how != "db-majority":
        return
    print("  ⚠️  目标账号是**从 DB 里 session 数最多反推**的（登录态文件都没读到）。")
    print("     这种推断最容易落到旧账号上：迁移后对话挂在它名下，客户端里就看不见了。")
    print("     建议加 --target-uid <USER_ID> 显式钉住目标账号；或先确认该版本已登录过。")


def get_current_uid(ep: EditionPaths):
    """推断某版本当前登录的 user_id

    优先级（与 migrate.py:get_current_user_id() **同一套顺序**，别再各自一套）：
      1. {root}/storage/skeleton/account-snapshot.json → primary.uid（数据目录内，天然区分版本）
      2. 平台 storage.json → genie.userId（仅国内版兜底；国际版目录不读它）
      3. 数据库中 session 数最多的 user_id（最后手段，会打印告警提示用 --target-uid 钉住）

    ⚠️ 以前这里把「DB session 数最多」排在平台 storage.json **前面**，而典型机器
    恰恰是旧账号的 session 更多 —— 跨版本迁移会直接拿它当 --target-uid，
    把对话迁到旧账号下（表现就是"迁移成功但对话消失"，即 H1 那条路径）。

    命名备注：migrate.py 里的同义函数叫 `get_current_user_id()`（无参，
    作用于模块全局路径）。两者现在共用同一套优先级，函数形态不同是按 edition
    绑定路径导致的（本脚本要同时处理两个版本）。
    """
    # 1. account-snapshot
    try:
        if ep.account_snapshot.exists():
            data = json.loads(ep.account_snapshot.read_text(encoding="utf-8"))
            uid = (data.get("primary") or {}).get("uid", "")
            if uid:
                return uid, "account-snapshot"
    except Exception:
        pass

    # 2. 平台 storage.json（仅国内版兜底）→ 3. DB 反推，整条链交给 migrate.py 的
    #    resolve_current_uid()：它连来源一起返回，两脚本共用同一套顺序。
    #    ⚠️ 以前这里调的是 `_resolve_current_uid` —— 该函数从未在 migrate.py 里存在过，
    #    hasattr 恒假 → 国内版的 storage.json 兜底整档失效，直接落到「DB 里 session
    #    最多」（典型机器上正是旧账号），也就是 H1 那条「迁移成功但对话消失」的路径。
    if legacy is not None and hasattr(legacy, "resolve_current_uid"):
        try:
            with ep.bind_legacy():
                uid, src = legacy.resolve_current_uid()
            if uid:
                return uid, src
        except Exception:
            pass

    # 3. 最后手段：拿不到 migrate.py（或它没这套解析）时自己按 DB 反推
    #    这是最容易踩坑的一路（旧账号的 session 往往更多），必须如实打上来源标签，
    #    让调用方提示用户用 --target-uid 钉住目标账号。
    conn = connect_ro(ep.db)
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT user_id, COUNT(*) c FROM sessions WHERE user_id IS NOT NULL "
                "GROUP BY user_id ORDER BY c DESC LIMIT 1"
            ).fetchone()
            if row and row[0]:
                return row[0], "db-majority"
        except Exception as e:
            # 这只是「从 DB 反推当前账号」的兜底查询，失败不该带崩整个推断流程
            print(f"  ⚠️  从 DB 推断当前账号失败：{e}")
        finally:
            conn.close()

    return "", "unknown"


# ---------------------------------------------------------------- 对话统计


@dataclass
class SessionInfo:
    """一个对话的完整画像（用于展示与对比）"""

    session_id: str = ""
    edition: str = ""
    title: str = ""
    status: str = ""
    model: str = ""
    mode: str = ""
    cwd: str = ""
    user_id: str = ""
    created_at: int = 0
    updated_at: int = 0
    last_activity_at: int = 0
    # 文件相关
    files: list = field(default_factory=list)      # Path 列表
    file_size: int = 0
    line_count: int = 0
    # jsonl 内容统计（deep 模式）
    messages: int = 0
    user_messages: int = 0
    assistant_messages: int = 0
    tool_calls: int = 0
    first_ts: int = 0
    last_ts: int = 0
    last_user_msg: str = ""
    # usage
    usage_used: int = 0
    usage_size: int = 0
    has_tasks: bool = False

    @property
    def effective_last_ts(self) -> int:
        """最后活动时间：DB 字段与 jsonl 末条时间取较大者"""
        return max(int(self.last_activity_at or 0), int(self.last_ts or 0))

    @property
    def display_title(self) -> str:
        return self.title or "(无标题)"


def find_project_files(ep: EditionPaths, session_id: str):
    """定位对话正文文件：projects/{slug}/{sid}.jsonl 及其附属文件

    注意：这里的“文件”可能包含【目录】。WorkBuddy 会把体积较大的工具调用结果
    外溢到 projects/{slug}/{sid}/tool-results/*.txt，即与会话同名的目录。
    因此所有对返回值的拷贝 / 删除都必须走 copy_path() / remove_path()，
    不能直接用 shutil.copy2() 或 Path.unlink()，否则在 Windows 上会抛
    PermissionError / IsADirectoryError。
    """
    if not ep.projects_dir.exists():
        return []
    # 不能只 glob "*/{sid}*"：id 较短或互相包含时会把别的会话文件一起带进来。
    # 会话产物只有两种形态：<sid>（tool-results 目录）与 <sid>.xxx（正文/元数据）
    hits = []
    for p in ep.projects_dir.glob(f"*/{session_id}*"):
        if p.name == session_id or p.name.startswith(session_id + "."):
            hits.append(p)
    return sorted(hits)


def path_size(p: Path) -> int:
    """统计占用空间：目录需递归累加内部文件，否则 tool-results 会被算成 0"""
    try:
        if p.is_dir():
            return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        return p.stat().st_size
    except OSError:
        return 0


def copy_path(src: Path, dst: Path):
    """复制文件或目录（目录走 copytree，目标已存在则先整体删除）

    复制完会把目标的写权限补上：`copy2` / `copytree` 会连属性一起复制，源若只读，
    产物就也是只读。备份里的只读文件在 Windows 上**删不掉**（unlink 直接
    PermissionError）——既让整个临时 fixture 无法清理（下一次跑测试卡在"旧 fixture
    删不掉"），也会让后续回滚覆盖失败。我们生成的东西从来不该是只读的。
    """
    if src.is_dir():
        if dst.exists():
            remove_path(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(str(src), str(dst))
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            # 覆盖只读目标前先补写权限：copy2 写只读文件会 PermissionError
            # （回滚"还原被覆盖的文件"正好会撞上）
            _ensure_writable(dst)
        shutil.copy2(str(src), str(dst))
    _ensure_writable(dst)


def copy_tree(src: Path, dst: Path) -> bool:
    """复制目录树（copytree + 补齐写权限）；返回是否成功

    copytree 会把源的只读属性一起复制到产物上。只读的任务文件会一路传染：
    备份副本删不掉、回滚覆盖失败、整个临时 fixture 清不掉（Windows 不能删除
    只读文件）。与 copy_path 同一处理。

    返回 bool 而不是抛异常：调用方是回滚 / 备份这类「已经做了一半」的路径，
    崩栈只会让状态更乱，能不能续做要由调用方决定。
    """
    try:
        shutil.copytree(str(src), str(dst))
        _ensure_writable(dst)
        return True
    except (OSError, shutil.Error) as e:
        print(f"  ⚠️  复制目录 {src.name} 失败：{e}")
        return False


def remove_path(p: Path, quiet: bool = False) -> bool:
    """删除文件或目录；不存在返回 True；被占用等 OSError 返回 False

    quiet：不打印自带的失败提示 —— 调用方要打印**更贴合上下文**的说明时用，
    否则失败信息会重复两遍（这里一段、调用方一段）。

    以前只吞 FileNotFoundError：Windows 上文件被 WorkBuddy / 索引服务占用时会抛
    PermissionError 直接冒到顶层，回滚进行到一半就断了（半回滚态），
    而调用方还照样打印 ✅。现在失败会如实上报，由调用方决定是否只提示。
    """
    def _unlink():
        # 先判链接/reparse point：只删链接本身（junction 用 rmdir 仅移除目录项），
        # 绝不 shutil.rmtree 进入目标目录删外部内容（评审 K04 纵深防御）
        if _is_link_or_reparse(p):
            if os.path.islink(str(p)):
                os.unlink(str(p))
            else:
                os.rmdir(str(p))
        elif p.is_dir():
            shutil.rmtree(str(p))
        elif p.exists():
            p.unlink()

    try:
        _unlink()
        return True
    except FileNotFoundError:
        return True
    except OSError as first:
        # 只读文件在 Windows 上删不掉（unlink / rmtree 直接 PermissionError）。
        # 只读位可能来自我们自己的复制产物（见 copy_path / copy_tree），
        # 也可能是客户端写出来的 —— 抹掉再试一次，能自愈就别让用户手动处理。
        err = first
        try:
            _ensure_writable(p)
            _unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError as second:
            err = second
        if not quiet:
            print(f"  ⚠️  删除 {p.name} 失败：{err}")
            print("     通常是文件仍被 WorkBuddy 客户端 / 索引服务占用，"
                  "关闭后重跑同一条命令即可续做")
        return False



def _abort_backup(bp: Path, msg: str):
    """备份中途失败：删掉半成品目录后再中止

    半截备份没有 meta.json，既不能回滚又会在 --backups 里留下一条找不到的记录。
    """
    shutil.rmtree(str(bp), ignore_errors=True)
    raise RuntimeError(msg)


def _strip_sandbox_shim():
    """WorkBuddy 会话内运行时剥离注入的 PYTHONPATH 并 re-exec 自身

    与 migrate.py 同一处理：注入的 sitecustomize.py 会劫持 Path.mkdir，
    即使 exist_ok=True，目录已存在也抛 EEXIST。本脚本有大量 mkdir，
    以前只有整账号脚本会剥离，单对话脚本在会话内运行仍会崩。

    只在 `__main__` 里调用（不是 main() 内部）：测试会进程内直接调 main()，
    在这里重开会把整个测试进程换掉。
    Windows 下用 subprocess.call 透传退出码（execv 拆散含空格路径且吞退出码），POSIX 用 execv。
    """
    if os.environ.pop("PYTHONPATH", None) is not None:
        args = [sys.executable] + sys.argv
        if os.name == "nt":
            sys.exit(subprocess.call(args))
        os.execv(sys.executable, args)


def safe_copy(src: Path, dst: Path) -> bool:
    """复制文件或目录，成功返回 True；失败只打印可操作的提示，不抛原始 traceback"""
    try:
        copy_path(src, dst)
        return True
    except OSError as e:
        kind = "目录" if src.is_dir() else "文件"
        print(f"  ⚠️  无法复制{kind} {src.name}：{e}")
        print("     常见原因：WorkBuddy 客户端未完全退出、文件被其他进程占用，或权限不足。")
        return False


def scan_jsonl(path: Path):
    """扫描对话正文，统计消息数 / 工具调用数 / 首末时间 / 最后一条用户消息"""
    stats = {
        "lines": 0, "messages": 0, "user_messages": 0,
        "assistant_messages": 0, "tool_calls": 0,
        "first_ts": 0, "last_ts": 0, "last_user_msg": "",
    }
    if not path or not path.exists():
        return stats
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                stats["lines"] += 1
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                ts = obj.get("timestamp")
                if isinstance(ts, (int, float)):
                    ts = int(ts)
                    if not stats["first_ts"] or ts < stats["first_ts"]:
                        stats["first_ts"] = ts
                    if ts > stats["last_ts"]:
                        stats["last_ts"] = ts
                t = obj.get("type")
                if t == "message":
                    stats["messages"] += 1
                    role = obj.get("role")
                    if role == "user":
                        stats["user_messages"] += 1
                        txt = text_of(obj.get("content")).strip()
                        if txt:
                            stats["last_user_msg"] = txt
                    elif role == "assistant":
                        stats["assistant_messages"] += 1
                elif t == "function_call":
                    stats["tool_calls"] += 1
    except Exception:
        pass
    return stats


def count_lines_fast(path: Path) -> int:
    """只数行数，不解析 JSON（列表展示用，快）"""
    if not path or not path.exists():
        return 0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return sum(1 for line in f if line.strip())
    except Exception:
        return 0


def collect_info(ep: EditionPaths, row: dict, deep=True) -> SessionInfo:
    """把 DB 行 + 文件统计组装成 SessionInfo"""
    sid = row.get("id", "")
    files = find_project_files(ep, sid)
    jsonl = next((f for f in files if f.suffix == ".jsonl"), None)

    info = SessionInfo(
        session_id=sid,
        edition=ep.name,
        title=(row.get("custom_title") or row.get("title") or "").strip(),
        status=row.get("status") or "",
        model=row.get("model") or "",
        mode=row.get("mode") or "",
        cwd=row.get("cwd") or "",
        user_id=row.get("user_id") or "",
        # 直接用 int() 会在值不是数字（例如某次导出把时间戳写成了 ISO 字符串）
        # 时抛 ValueError，而 collect_info() 在 `--list` 的循环里被调用 ——
        # 一条脏数据会让整个列表命令崩掉。这里统一容错成 0。
        created_at=_to_int(row.get("created_at")),
        updated_at=_to_int(row.get("updated_at")),
        last_activity_at=_to_int(row.get("last_activity_at")),
        files=files,
        file_size=sum(path_size(f) for f in files if f.exists()),
        # tasks_dir 是必填字段、恒为真，原来的 `if ep.tasks_dir else False`
        # 里的 else 分支永远走不到（纯噪音），直接判目录在不在即可
        has_tasks=(_safe_task_path(ep.tasks_dir, sid).is_dir()
                   if _is_safe_id_component(sid) else False),
    )

    # usage
    conn = connect_ro(ep.db)
    if conn is not None:
        try:
            r = conn.execute(
                "SELECT used, size FROM session_usage WHERE session_id = ?", (sid,)
            ).fetchone()
            if r:
                info.usage_used = _to_int(r[0])
                info.usage_size = _to_int(r[1])
        except Exception:
            pass
        finally:
            conn.close()

    if deep and jsonl:
        st = scan_jsonl(jsonl)
        info.messages = st["messages"]
        info.user_messages = st["user_messages"]
        info.assistant_messages = st["assistant_messages"]
        info.tool_calls = st["tool_calls"]
        info.first_ts = st["first_ts"]
        info.last_ts = st["last_ts"]
        info.last_user_msg = st["last_user_msg"]
        info.line_count = st["lines"]
    elif jsonl:
        info.line_count = count_lines_fast(jsonl)

    return info


# ---------------------------------------------------------------- 差异对比


def build_diff_rows(src: SessionInfo, dst: SessionInfo):
    """构造对比表的行数据：(标签, 目标值, 源值, 是否重点)"""
    rows = [
        ("标题", clip(dst.display_title, 30), clip(src.display_title, 30), False),
        ("状态", dst.status or "-", src.status or "-", False),
        ("模型", dst.model or "-", src.model or "-", False),
        ("创建时间", fmt_time(dst.created_at), fmt_time(src.created_at), False),
        ("★ 最后活动", fmt_time(dst.effective_last_ts), fmt_time(src.effective_last_ts), True),
        (
            "★ 消息数",
            f"{dst.messages} 条（我 {dst.user_messages} / AI {dst.assistant_messages}）"
            if dst.messages else "-",
            f"{src.messages} 条（我 {src.user_messages} / AI {src.assistant_messages}）"
            if src.messages else "-",
            True,
        ),
        (
            "★ 对话大小",
            f"{fmt_size(dst.file_size)} · {dst.line_count} 行" if dst.file_size else "-",
            f"{fmt_size(src.file_size)} · {src.line_count} 行" if src.file_size else "-",
            True,
        ),
        ("工具调用", f"{dst.tool_calls} 次" if dst.tool_calls else "-",
                    f"{src.tool_calls} 次" if src.tool_calls else "-", False),
        ("token 用量", f"{dst.usage_used:,}" if dst.usage_used else "-",
                     f"{src.usage_used:,}" if src.usage_used else "-", False),
        ("工作目录", clip(dst.cwd, 30) or "-", clip(src.cwd, 30) or "-", False),
    ]

    # 最后一条用户消息（帮助识别对话内容）
    if src.last_user_msg or dst.last_user_msg:
        rows.append((
            "最后提问",
            clip(dst.last_user_msg.replace("\n", " "), 40) or "-",
            clip(src.last_user_msg.replace("\n", " "), 40) or "-",
            False,
        ))
    return rows


def build_verdict(src: SessionInfo, dst: SessionInfo):
    """根据差异生成结论与建议"""
    parts = []
    newer_src = None

    dts, sts = dst.effective_last_ts, src.effective_last_ts
    if dts and sts:
        delta = sts - dts
        if abs(delta) < 60_000:
            parts.append("两者最后活动时间几乎相同")
        elif delta > 0:
            parts.append(f"源比目标新 {fmt_delta(delta)}")
            newer_src = True
        else:
            parts.append(f"目标比源新 {fmt_delta(delta)}")
            newer_src = False

    md = src.messages - dst.messages
    if md:
        parts.append(f"消息{'多' if md > 0 else '少'} {abs(md)} 条")

    if dst.file_size and src.file_size:
        ratio = src.file_size / dst.file_size
        if ratio >= 100:
            parts.append(f"内容远超目标（约 {ratio:.0f} 倍）")
        elif ratio >= 1.2 or ratio <= 0.8:
            parts.append(f"内容约为目标的 {ratio:.1f} 倍")

    if newer_src is True and md > 0:
        advice = "建议：覆盖（源更新且更完整）"
    elif newer_src is False:
        advice = "⚠️ 目标比源新，覆盖会丢失目标中更新的内容"
    elif newer_src is None:
        advice = "两者接近，请自行判断"
    else:
        advice = "请自行判断"

    return ("，".join(parts) if parts else "无显著差异"), advice


def render_diff(src: SessionInfo, dst: SessionInfo, kind: str) -> str:
    """渲染对比表

    kind: "id"（硬冲突：ID 相同）/ "title"（软冲突：标题相同、ID 不同），
    不同冲突类型的处理后果不同，表头要写清楚。
    """
    rows = build_diff_rows(src, dst)
    verdict, advice = build_verdict(src, dst)

    w1, w2, w3 = 14, 34, 34
    lines = []
    if kind == "title":
        # 软冲突：目标是另一条 id，覆盖等于把那条删掉
        header_dst = "目标现有（将被删除）"
    else:
        header_dst = "目标现有（将被覆盖）"
    lines.append(f"  {pad('指标', w1)}{pad(header_dst, w2)}{pad('源（将写入）', w3)}")
    lines.append("  " + "─" * (w1 + w2 + w3))
    for label, d, s, _hot in rows:
        lines.append(f"  {pad(label, w1)}{pad(d, w2)}{pad(s, w3)}")
    lines.append("  " + "─" * (w1 + w2 + w3))
    if verdict != "无显著差异":
        lines.append(f"  → {verdict}")
    lines.append(f"  → {advice}")
    return "\n".join(lines)


def _files_desc(files) -> str:
    """正文文件描述：区分普通文件与 tool-results 目录，避免用户误以为多出异常项"""
    if not files:
        return "-"
    dirs = [f for f in files if f.is_dir()]
    n = len(files) - len(dirs)
    parts = []
    if n:
        parts.append(f"{n} 个文件")
    if dirs:
        parts.append(f"{len(dirs)} 个目录（tool-results）")
    return " + ".join(parts)


def render_single(info: SessionInfo) -> str:
    """渲染单个对话的摘要（无冲突时使用）"""
    w1 = 14
    lines = [
        f"  {pad('标题', w1)}{clip(info.display_title, 50)}",
        f"  {pad('状态', w1)}{info.status or '-'}",
        f"  {pad('创建时间', w1)}{fmt_time(info.created_at)}",
        f"  {pad('最后活动', w1)}{fmt_time(info.effective_last_ts)}",
        f"  {pad('消息数', w1)}{info.messages} 条（我 {info.user_messages} / AI {info.assistant_messages}）"
        if info.messages else f"  {pad('消息数', w1)}-",
        f"  {pad('对话大小', w1)}{fmt_size(info.file_size)} · {info.line_count} 行",
        f"  {pad('工具调用', w1)}{info.tool_calls} 次",
        f"  {pad('工作目录', w1)}{clip(info.cwd, 50)}",
        f"  {pad('正文文件', w1)}{_files_desc(info.files)}",
    ]
    if info.last_user_msg:
        lines.append(f"  {pad('最后提问', w1)}{clip(info.last_user_msg.replace(chr(10), ' '), 50)}")
    if info.has_tasks:
        lines.append(f"  {pad('任务数据', w1)}有（tasks/{info.session_id[:8]}…）")
    return "\n".join(lines)


# ---------------------------------------------------------------- 备份 / 回滚


def snapshot_db(src: Path, dst: Path):
    """用 sqlite3 backup API 复制数据库（能正确包含 WAL 中未落盘的数据）

    源库以只读方式打开：快照不该对源库产生任何写入（也不会顺手创建 -wal）。
    """
    s = None
    d = None
    try:
        s = sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)
        d = sqlite3.connect(str(dst))
        with d:
            s.backup(d)
        # 保持与源库一致：源库是 WAL 而备份产物默认 DELETE 模式，
        # 恢复/直接用别的工具打开时行为可能不一致（与 migrate.py:_backup_db 对齐）
        try:
            mode = s.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() == "wal":
                d.execute("PRAGMA journal_mode=WAL")
        except Exception:
            pass
        return True
    except Exception as e:
        print(f"  ⚠️  数据库快照失败（不影响精确回滚）: {e}")
        return False
    finally:
        # 异常时也要关，否则连接泄漏会一直占着源库
        if s is not None:
            s.close()
        if d is not None:
            d.close()


def _json_default(o):
    """备份 JSON 里的 BLOB 用 base64 + 标记，别用 default=str 变成 repr 文本"""
    if isinstance(o, (bytes, bytearray, memoryview)):
        return {"__b64__": base64.b64encode(bytes(o)).decode("ascii")}
    return str(o)


def _revive_blobs(row: dict) -> dict:
    for k, v in list(row.items()):
        if isinstance(v, dict) and set(v) == {"__b64__"}:
            try:
                row[k] = base64.b64decode(v["__b64__"], validate=True)
            except (ValueError, TypeError):
                print(f"  ⚠️  {k} 的 base64 无法解码，已置空")
                row[k] = b""
    return row


def _atomic_write_text(path: Path, text: str, encoding: str = "utf-8"):
    """原子写：先写同名 .tmp 再 os.replace

    meta.json 是回滚判断的唯一依据，写到一半断电就成了损坏文件（没有 meta 的备份
    等于不可用）。直接 write_text 覆盖不满足这一点。

    这里**刻意保留本地实现**、不复用 migrate.py 的同名函数（两处逐行相同）：
    meta.json 的原子写是回滚的最后一道保险，不该依赖可选的 migrate.py ——
    本脚本拿不到 migrate.py 时仍要能写出完好的备份。进程检测与 -wal/-shm
    边车清理那两处已改为委托（逻辑更复杂，且已经出现过双份漂移）。

    与 migrate.py 的同名函数一样：失败要清理 .tmp 并原样向上抛。os.replace 抛
    OSError 时以前是静默的，meta.json 会停在旧内容上、回滚失去唯一依据。
    """
    tmp = Path(str(path) + ".tmp")
    try:
        # surrogateescape：与 migrate.py 的同名实现保持一致。strict 会让含非 UTF-8
        # 字节的路径/正文在写 meta 时抛 UnicodeEncodeError（两份实现已实际漂移过）
        with open(tmp, "w", encoding=encoding, errors="surrogateescape") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _write_meta(bp: Path, meta: dict):
    """把备份 meta 立即落盘

    每个破坏性步骤（软冲突覆盖删旧对话、move 删源行、删源文件、复制正文）
    之后都要增量写一次。只在最后写一次的话，中途失败（RuntimeError / Ctrl-C）
    会让磁盘上的 meta 缺 override_deleted / source_deleted / copied_to，
    精确回滚正是靠这些字段判断，会静默漏项。
    """
    _atomic_write_text(
        bp / "meta.json", json.dumps(meta, ensure_ascii=False, indent=2)
    )


def _reject_duplicate_names(bp, files, label):
    """同一会话的正文散落在多个 projects/<slug>/ 下时，复制到目标会互相覆盖。

    备份键已改为 `{slug}/{name}`（不会覆盖），但复制侧仍是 `dst_dir / f.name`：
    两个 slug 下的同名正文会先后写进同一个目标目录，后者覆盖前者。既然无从判断
    客户端真正在用的是哪一份，就在备份阶段提前拒绝，宁可不动数据。
    """
    names = [f.name for f in files if f.exists()]
    if len(set(names)) != len(names):
        dups = sorted({x for x in names if names.count(x) > 1})
        paths = [str(f) for f in files if f.exists() and f.name in dups]
        _abort_backup(
            bp,
            f"{label} 里同一会话的正文在多个 slug 目录下重名"
            f"（{', '.join(dups[:3])}{' …' if len(dups) > 3 else ''}）：\n"
            + "\n".join(f"       {x}" for x in paths[:6])
            + (f"\n       （共 {len(paths)} 项）" if len(paths) > 6 else "")
            + "\n     复制到目标时这些同名正文会写到同一路径、互相覆盖；"
              "无法判断客户端在用哪一份，已中止（未改动任何数据）。"
              "请只保留正在使用的那份目录后重试")


def create_backup(src_ep, dst_ep, src_row, dst_row, session_id, mode,
                  backup_root=None, extra_row=None, kind="session",
                  extra_meta=None) -> Path:
    """创建单对话迁移的备份（精确到行 + 文件，另附整库快照兜底）

    extra_row: 软冲突时被覆盖掉的那条目标记录（id 与源不同），单独备份以便回滚
    kind: 备份种类（session / session_intra / session_clone），**必须在创建时一次写定**。
          以前是建完再读回来改 kind，两次写之间中断的话回滚会走通用分支，
          同库场景下反而把没动过的原对话行删掉。
    extra_meta: 需要一并写入 meta 的额外字段
    """
    global _LAST_CREATED_BP
    _LAST_CREATED_BP = ""
    # 先校验再拼路径建目录（评审 K13 / S-B#2）：以前先 bp.mkdir 后校验，未校验的
    # session_id[:8] 含 ../ 时会在备份根外建目录，校验失败后还留下空目录。
    if not _is_safe_id_component(session_id):
        raise RuntimeError(f"备份会话 id 含非法路径成分，拒绝创建备份：{session_id!r}")
    # 单对话备份统一放 migrate_backups/session/，与 migrate.py 的整账号备份分开
    # （两者 meta.json 格式不同，混在一起会让 --backups 列出、--rollback 撞 KeyError）。
    # ⚠️ 给了 --backup-dir 也要套一层 session/：以前自定义目录是平铺写入的，
    # 若用户把它指向 migrate_backups，单对话备份就和整账号备份挤在同一个目录下，
    # 前缀模糊匹配还可能同时命中两边。查找侧同时扫「根」和「根/session」。
    root = (Path(backup_root) if backup_root else dst_ep.backup_dir) / "session"
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    base_tag = f"{ts}_{src_ep.name}2{dst_ep.name}_{session_id[:8]}"
    # 标签精度只到秒，同一秒内迁两条 session_id 前缀相同的对话会撞名。
    # 复用同一目录会让 meta.json 被后一次覆盖，前一份备份失去回滚依据。
    bp = root / base_tag
    seq = 2
    while bp.exists() and any(bp.iterdir()):
        bp = root / f"{base_tag}_{seq}"
        seq += 1
    tag = bp.name
    try:
        bp.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        _abort_backup(bp, f"无法创建备份目录：{e}")

    meta = {
        # v3：正文备份键改为 {slug}/{name} 相对路径（v2 及更早是平铺 name）
        "version": BACKUP_META_VERSION,
        "kind": kind,
        "created_at": datetime.now().isoformat(),
        "tag": tag,
        "mode": mode,
        "from_edition": src_ep.name,
        "to_edition": dst_ep.name,
        "session_id": session_id,
        "source_user_id": src_row.get("user_id", "") if src_row else "",
        "target_user_id": "",
        "source_deleted": False,
        "target_existed": dst_row is not None,
        "target_overwritten": False,
        "src_files": [],
        "dst_files": [],
        "copied_to": [],
        "tasks_copied": False,
    }

    # 源行 + 源文件
    (bp / "src_session.json").write_text(
        json.dumps(src_row, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8"
    )
    src_files = find_project_files(src_ep, session_id)
    if src_files:
        _reject_duplicate_names(bp, src_files, "源侧正文")
        try:
            (bp / "files").mkdir(parents=True, exist_ok=True)
        except Exception as e:
            _abort_backup(bp, f"无法创建备份子目录 files/：{e}")
        for f in src_files:
            if not f.exists():
                continue
            # 按 <slug>/<name> 存：同一 sid 散落在多个 projects/*/ 时不会互相覆盖
            rel = f.relative_to(src_ep.projects_dir).as_posix()
            dst = bp / "files" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not safe_copy(f, dst):
                _abort_backup(bp, "备份不完整，已中止迁移（未改动任何数据）")
            meta["src_files"].append({"name": f.name, "rel": rel, "path": str(f), "is_dir": f.is_dir()})

    # 目标原有行 + 原文件（覆盖场景）
    # 注意：文件备份必须在 dst_row 判据【之外】——目标侧的附属文件可能根本没有
    # 对应的库行（上次迁移半途而废留下的孤儿），那种文件本次也要清掉，
    # 挂在 if dst_row 里就等于"想删又没备份"，只能不删 → 孤儿永远留着。
    if dst_row:
        (bp / "dst_session.json").write_text(
            json.dumps(dst_row, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8"
        )
    dst_files = find_project_files(dst_ep, session_id)
    if dst_files:
        _reject_duplicate_names(bp, dst_files, "目标侧原有正文")
        # 没有目标行却有一堆附属文件 = 上一次迁移留下的孤儿。
        # 这个标记刻意只写不读：清理由上面的 always 分支负责，读它反而会引入
        # 第二个事实来源。留在 meta.json 里是给用户求助时看的现场证据
        # （备份 meta.json 是排查迁移问题时唯一能拿到的完整快照）。
        meta["orphan_dst_files"] = dst_row is None
        try:
            (bp / "dst_files").mkdir(parents=True, exist_ok=True)
        except Exception as e:
            _abort_backup(bp, f"无法创建备份子目录 dst_files/：{e}")
        for f in dst_files:
            if not f.exists():
                continue
            # 按 <slug>/<name> 存：同一 sid 散落在多个 projects/*/ 时不会互相覆盖
            rel = f.relative_to(dst_ep.projects_dir).as_posix()
            dst = bp / "dst_files" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not safe_copy(f, dst):
                _abort_backup(bp, "备份不完整，已中止迁移（未改动任何数据）")
            meta["dst_files"].append({"name": f.name, "rel": rel, "path": str(f), "is_dir": f.is_dir()})

    # 软冲突：被覆盖的那条目标记录（id 与源不同）
    if extra_row:
        (bp / "override_session.json").write_text(
            json.dumps(extra_row, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8"
        )
        ov_files = find_project_files(dst_ep, extra_row.get("id", ""))
        if ov_files:
            _reject_duplicate_names(bp, ov_files, "被覆盖的目标旧对话正文")
            try:
                (bp / "override_files").mkdir(parents=True, exist_ok=True)
            except Exception as e:
                _abort_backup(bp, f"无法创建备份子目录 override_files/：{e}")
            for f in ov_files:
                if not f.exists():
                    continue
                rel = f.relative_to(dst_ep.projects_dir).as_posix()
                dst = bp / "override_files" / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not safe_copy(f, dst):
                    _abort_backup(bp, "备份不完整，已中止迁移（未改动任何数据）")
                meta.setdefault("override_files", []).append(
                    {"name": f.name, "rel": rel, "path": str(f), "is_dir": f.is_dir()}
                )
        meta["override_id"] = extra_row.get("id", "")

    # usage 行
    # 软冲突覆盖时还会删掉目标旧对话的 usage，必须一并备份，否则回滚后丢失
    usage_targets = [("src_usage.json", src_ep, session_id), ("dst_usage.json", dst_ep, session_id)]
    if extra_row and extra_row.get("id"):
        usage_targets.append(("override_usage.json", dst_ep, extra_row["id"]))
    for tag_, ep, uid_sid in usage_targets:
        conn = connect_ro(ep.db)
        if conn is None:
            # 精确回滚会无条件 DELETE session_usage，缺了这份备份就永久丢记录
            _abort_backup(bp, f"无法读取 {ep.db.name} 备份用量记录（{tag_}），未改动任何数据")
        try:
            if not table_columns(conn, "session_usage"):
                # 缺表与「写盘失败」性质不同：前者本来就没有用量记录可丢，
                # 与 collect_info / migrate_project 同口径容忍，不能整条迁移中止
                print(f"  ℹ️  {ep.label} 没有 session_usage 表，跳过 {tag_} 备份")
                continue
            r = conn.execute("SELECT * FROM session_usage WHERE session_id = ?", (uid_sid,)).fetchone()
            if r:
                cols = table_columns(conn, "session_usage")
                (bp / tag_).write_text(
                    json.dumps(dict(zip(cols, r)), ensure_ascii=False, indent=2,
                               default=_json_default),
                    encoding="utf-8",
                )
        except Exception as e:
            # 只告警不够：备份没写全就继续，回滚时仍然补不回来
            _abort_backup(bp, f"备份 {tag_} 失败：{e}（精确回滚需要它恢复用量记录）")
        finally:
            conn.close()

    # 任务数据：源侧（move 会删）、目标侧（硬冲突覆盖会删，同版本时与源同目录）都要备份
    # 以前完全不备份 tasks/，move 后回滚 = 任务数据永久丢失
    seen_task_dirs = []
    for tag_, ep in (("src_tasks", src_ep), ("dst_tasks", dst_ep)):
        tdir = _safe_task_path(ep.tasks_dir, session_id)
        if not tdir.is_dir():
            continue
        if any(tdir == d for d in seen_task_dirs):   # 同版本：源目标同一个目录，只备一次
            continue
        seen_task_dirs.append(tdir)
        if copy_tree(tdir, bp / tag_):
            meta[tag_] = True
        else:
            _abort_backup(bp, f"备份任务数据 {tdir.name} 失败（未改动任何数据）")

    # 整库快照（兜底）；同版本迁移时两库是同一个，只快照一次。
    # 快照失败必须中止：没有整库快照的备份在 --full 时救不了任何东西，
    # 用户却以为有安全网。
    if src_ep.db.exists() and not snapshot_db(src_ep.db, bp / "snapshot_src.db"):
        _abort_backup(bp, "整库快照失败（源库），未改动任何数据")
    if dst_ep.db.exists() and dst_ep.db != src_ep.db:
        if not snapshot_db(dst_ep.db, bp / "snapshot_dst.db"):
            _abort_backup(bp, "整库快照失败（目标库），未改动任何数据")

    if extra_meta:
        meta.update(extra_meta)
    _write_meta(bp, meta)
    _LAST_CREATED_BP = bp.name
    return bp


def _backup_roots(backup_root=None):
    """单对话迁移备份的候选根目录

    新备份放在 `migrate_backups/session/`，与 migrate.py 的整账号备份分开
    （两者格式不同，混在一个目录里会让 --backups 列出、--rollback 撞上 KeyError）。
    旧位置的备份仍要能找到，所以两个目录都扫。

    backup_root（--backup-dir）的语义是「**额外**加入一个搜索根」，不是「限定只搜它」：
    显式指定后仍会回退扫描两个版本的标准目录，否则在自定义目录里找标准位置的
    备份会全部落空。新建备份时则**只用** backup_root（见 create_backup）。
    """
    roots = []
    if backup_root:
        # 自定义根也按 session/ 命名空间找（create_backup 现在一律写进 session/），
        # 同时保留"平铺"的旧布局作为兼容，两种都能找到
        roots.append(Path(backup_root) / "session")
        roots.append(Path(backup_root))
    if backup_root:
        roots.append(Path(backup_root) / "repair_spaces")
    for name in ("domestic", "intl"):
        ep = resolve_edition(name)
        roots.append(ep.backup_dir / "session")
        roots.append(ep.backup_dir)
        roots.append(ep.backup_dir / "repair_spaces")
    uniq = []
    seen_r = set()
    for r in roots:
        try:
            kr = str(r.resolve())
        except OSError:
            kr = str(r)
        if kr not in seen_r:
            seen_r.add(kr)
            uniq.append(r)
    return uniq


def _has_usage_table(conn) -> bool:
    """目标/源库是否真有 session_usage 表。

    查不出来时按「有表」处理：宁可后面报数据库错误，也不能静默跳过用量记录。
    """
    try:
        return bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_usage'"
        ).fetchone())
    except sqlite3.Error:
        return True


def _validate_backup_tag(tag):
    """备份标签合法性检查：只能是备份目录名，不能有路径成分

    标签来自命令行，会被直接拼进候选备份根目录；命中后还用于删文件 / 覆盖库的
    目标推导。`../../xxx` 这类标签能让操作落到备份目录之外。
    与 migrate.py 的 rollback() 同一套校验。

    只做判断、不打印：细节由调用方决定怎么说（"不合法"和"找不到"是两件事）。
    """
    return not (not tag
                or "/" in tag or "\\" in tag
                or os.path.isabs(tag)
                or re.match(r"^[A-Za-z]:", tag)   # Windows 盘符相对路径（C:xxx）
                or ".." in Path(tag).parts)


def _is_safe_id_component(v) -> bool:
    """v 作为单级目录名（session_id / new_session_id 拼进 tasks/<id>）是否安全"""
    if not isinstance(v, str) or not v or v in (".", ".."):
        return False
    if "/" in v or "\\" in v or ":" in v or "\x00" in v:
        return False
    if v != v.strip() or v.endswith("."):
        return False
    return True


_LAST_CREATED_BP = ""



def _safe_task_path(tasks_dir: Path, sid: str) -> Path:
    """返回 tasks_dir 下该会话【直接子目录】的安全路径；非法或链接跳转直接抛 RuntimeError。

    评审 K04 / S-A#4：
      - 末级目录本身若是 symlink / junction 一律拒绝（绝不跟随到外部或别的会话目录去 rmtree）；
      - resolve 后的【直接父目录】必须严格等于 tasks 根目录（不能跨子目录或越出根）。
    """
    if not _is_safe_id_component(sid):
        raise RuntimeError(f"任务目录会话 id 含非法路径成分：{sid!r}")
    base = Path(tasks_dir).resolve()
    raw_target = base / str(sid)
    if _is_link_or_reparse(raw_target):
        raise RuntimeError(f"任务目录是符号链接/目录联接，拒绝跟随操作：{raw_target}")
    cand = raw_target.resolve()
    if cand == base or cand.parent != base:
        raise RuntimeError(f"任务目录解析后越出 tasks 根目录直接子级：{cand}")
    return raw_target


def find_backup(tag, backup_root=None):
    """按 tag 查找备份；返回 `(路径或 None, 失败原因)`

    reason 是 `None` / `"invalid"` / `"notfound"`：
    「标签不合法」和「合法但没找到」是两个不同的事实，混成一句会既重复又误导
    （曾经先打「❌ 标签不合法」紧接着又打「❌ 找不到备份: ../../etc」）。

    给了 --backup-dir 时它只是**额外**搜索根（见 _backup_roots）：写错或给了个空
    目录时仍会回退扫标准目录，可能匹配到同前缀的旧备份而去回滚完全不相干的东西。
    所以命中来源不是 backup_root 时必须显式警告。
    """
    # 校验下沉到这里：以前只写在 rollback() 里，任何绕过 rollback 直接调
    # load_backup() 的路径（以及将来新增的调用点）都能拼出备份目录之外。
    # ⚠️ 但一个叫 "load"/"find" 的函数不该直接终止进程（未来若有「查不到就
    # 返回 None」的调用者会踩坑），所以这里只返回结果，由调用方决定怎么退出。
    if not _validate_backup_tag(tag):
        return None, "invalid"
    roots = _backup_roots(backup_root)
    for r in roots:
        p = r / tag
        if (p / "meta.json").exists():
            _warn_backup_root_mismatch(backup_root, r)
            return p, None
    # 前缀模糊匹配
    hits = []
    hit_root = {}
    for r in roots:
        if not r.exists():
            continue
        for d in r.iterdir():
            if d.is_dir() and d.name.startswith(tag) and (d / "meta.json").exists():
                if d.name not in [h.name for h in hits]:
                    hits.append(d)
                    hit_root[d.name] = r
    if len(hits) == 1:
        _warn_backup_root_mismatch(backup_root, hit_root[hits[0].name])
        return hits[0], None
    if len(hits) > 1:
        # 以前是直接 return None，用户只看到"找不到备份"，实际是前缀歧义。
        # 这里也不该 sys.exit：一个叫 find/load 的函数不终止进程，由调用方决定怎么处理
        # （本函数 docstring 与 load_backup() 的契约都是这个口径）。
        print(f"❌ 前缀 {tag} 匹配到多个备份，请写得更具体：")
        for h in hits:
            print(f"   {h.name}")
        return None, "ambiguous"
    return None, "notfound"


def load_backup(tag, backup_root=None):
    """按 tag 查找备份目录，找不到返回 None（不终止进程）

    需要区分「标签不合法」和「合法但没找到」的调用方请用 `find_backup()`
    —— 它额外返回 reason。
    """
    bp, _reason = find_backup(tag, backup_root)
    return bp


def _warn_backup_root_mismatch(backup_root, matched_root):
    """--backup-dir 指定的目录里没找到、却在标准目录里命中时必须说清楚"""
    if not backup_root:
        return
    want = Path(backup_root).resolve()
    try:
        got = Path(matched_root).resolve()
    except OSError:
        got = Path(matched_root)
    if want == got or want in got.parents:
        return
    print(f"⚠️  --backup-dir 指定的是 {want}，但这份备份实际来自 {got}")
    print("   如果这不是你想回滚的那份，请中止并用 --backups 确认标签。")
    print("   （--backup-dir 是【额外】搜索根，找不到时仍会回退扫描两个版本的标准目录）")



def _backup_file_path(bp: Path, group: str, entry: dict):
    """备份里某个正文文件的实际路径（6 个还原点 + 缺件检查 + 单测共用这一个判据）。

    v3 布局按 `{slug}/{name}` 存（meta 记 `rel`）；v2 及更早是平铺 `name`。
    返回 `None` 表示这条 meta 记录不可用，调用方必须跳过并记账：
      · 既无 `rel` 也无 `name`（手改 meta / 半截备份）
      · `rel` 是绝对路径、带盘符、或含 `..`（会越出备份目录）
      · `rel` 解析出来是目录：`.` / `./` / `slug/` / 单段 `slug`
    ⚠️ 绝不能退化成 `bp / group`（组目录）或 `bp / group / <slug>`：
    它们 `.exists()` 为真且是目录，safe_copy 会**先删 `f["path"]` 再 copytree**，
    把整个备份目录覆盖过去。空 rel 与「rel 解析成目录」是同一族缺陷；
    缺件检查看到目录存在不会报警，所以尤其静默。

    判据来自备份侧的形状：v3 的 `rel` 由 `f.relative_to(projects_dir).as_posix()`
    生成，必然是规范化的**多段**路径；v2 的 `name` 必然是**单段**文件名。
    `is_dir=True` 的合法目录条目（tool-results）是两段式 `slug/sid`，不受影响——
    本来就要把整个目录还原回去。
    写侧由 `_sanitize_restore_paths()` 管 `path` / `copied_to`，这里管读侧 `rel`，两者互补。
    """
    if not isinstance(entry, dict):
        return None
    rel = entry.get("rel") or entry.get("name")
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    rp = Path(rel)
    norm = rel.replace("\\", "/")
    if (rp.is_absolute() or rp.drive or rp.root
            or ntpath.isabs(rel) or posixpath.isabs(rel)
            or ".." in norm.split("/")):
        return None
    # 规范化检查：'.' / './' / 尾斜杠 / './x' / 双斜杠 都不是 as_posix() 的形态
    if rp.name in ("", ".", "..") or rp.as_posix() != norm:
        return None
    parts = norm.split("/")
    if entry.get("rel"):
        if len(parts) < 2:          # v3 的 rel 必须带 slug 目录，单段只会指向整个 slug 目录
            return None
    elif len(parts) != 1:           # v2 平铺的 name 只能是单段文件名
        return None
    return bp / group / rel


def _backup_entry_invalid_msg(entry) -> str:
    """6 个还原循环与缺件检查共用同一条文案，避免同一条目被记两遍。"""
    return (f"备份条目不可用（缺 name/rel / 缺还原目标，"
            f"或 rel 越界 / 形状不合法），已跳过：{entry}")


def _sanitize_restore_paths(meta: dict, roots, problems: list,
                            allowed_ids=None, override_id=None, field_policies=None):
    """把 meta 里越界/越权的还原与删除路径剔除并记账（写侧护栏，生产 rollback 必传严格参数）。

    护栏分层：
      1. 字段类型：非列表（非 None）记 problems 再置空，绝不静默吞掉后仍报回滚完成；
      2. 目录边界与归属：
         - 传入 field_policies 时（生产 rollback 使用，评审 K02 / S-A#2）：
           按字段独立指定 (field_roots, field_ids)，例如 src_files 只准还原回 src_ep.projects_dir
           且属 sid；dst_files/copied_to 只准在 dst_ep.projects_dir；copied_to 在 clone 时只准属
           new_session_id、非 clone 只准属 sid（绝不含未克隆备份塞入的 new_session_id），且
           copied_to 不得命中 protected_src_paths（源文件备份原始路径），防止误删源正文；
         - 未传 field_policies 时（兼容直接单元测试）：用 roots + allowed_ids + override_id。
    """
    resolved_default = []
    for r in roots:
        try:
            resolved_default.append(Path(r).resolve())
        except (OSError, ValueError, TypeError):
            continue

    protected_paths = set()
    if field_policies:
        for raw_p in field_policies.get("protected_src_paths") or []:
            try:
                protected_paths.add(str(Path(raw_p).resolve()).lower()
                                    if platform.system() == "Windows" else str(Path(raw_p).resolve()))
            except (OSError, ValueError, TypeError):
                continue

    def _norm_key(p):
        s = str(p)
        return s.lower() if platform.system() == "Windows" else s

    def _path_reason(raw_path, ids, field_roots):
        try:
            cand = Path(raw_path).resolve()
        except (OSError, ValueError, TypeError):
            return "不在数据目录内"
        use_roots = resolved_default
        if field_roots is not None:
            use_roots = []
            for r in field_roots:
                try:
                    use_roots.append(Path(r).resolve())
                except (OSError, ValueError, TypeError):
                    continue
        in_root = False
        for r in use_roots:
            if cand != r and r in cand.parents:
                in_root = True
                if ids is not None:
                    parts = cand.relative_to(r).parts
                    if len(parts) < 2:
                        return "不属于本次会话"
                    top_name = parts[1]
                    if not any(aid and (top_name == aid or top_name.startswith(aid + "."))
                               for aid in ids):
                        return "不属于本次会话"
                break
        return None if in_root else "不在数据目录内"

    for key in ("src_files", "dst_files", "override_files"):
        raw_items = meta.get(key)
        if raw_items is None:
            meta[key] = []
            continue
        if not isinstance(raw_items, list):
            problems.append(f"备份字段 {key} 类型异常（应为列表，实为 {type(raw_items).__name__}），文件恢复/清理未执行")
            meta[key] = []
            continue
        if field_policies and key in field_policies:
            f_roots, ids = field_policies[key]
        else:
            f_roots = None
            ids = (override_id and [override_id]) if key == "override_files" else allowed_ids
        if key == "override_files" and raw_items and not any(ids or ()):
            problems.append("备份缺少合法的 override_id，无法确认覆盖文件归属，已跳过其还原")
            meta[key] = []
            continue
        kept = []
        for f in raw_items:
            if not isinstance(f, dict) or not f.get("path"):
                problems.append(f"备份条目形状不合法（缺 path 或非对象），已跳过：{str(f)[:80]}")
                continue
            why = _path_reason(f["path"], ids, f_roots)
            if why:
                problems.append(f"还原路径{why}，已跳过：{f['path']}")
                continue
            kept.append(f)
        meta[key] = kept

    raw_copied = meta.get("copied_to")
    if raw_copied is None:
        meta["copied_to"] = []
        return
    if not isinstance(raw_copied, list):
        problems.append(f"备份字段 copied_to 类型异常（应为列表，实为 {type(raw_copied).__name__}），清理未执行")
        meta["copied_to"] = []
        return
    if field_policies and "copied_to" in field_policies:
        c_roots, c_ids = field_policies["copied_to"]
    else:
        c_roots, c_ids = None, allowed_ids
    kept = []
    for rel in raw_copied:
        if not isinstance(rel, str) or not rel:
            problems.append(f"清理路径不是有效字符串，已跳过：{rel!r}")
            continue
        why = _path_reason(rel, c_ids, c_roots)
        if why:
            problems.append(f"清理路径{why}，已跳过：{rel}")
            continue
        try:
            ck = _norm_key(Path(rel).resolve())
        except (OSError, ValueError, TypeError):
            ck = None
        if ck is not None and ck in protected_paths:
            problems.append(f"清理路径指向源会话原始正文文件（拒绝删除源侧文件），已跳过：{rel}")
            continue
        kept.append(rel)
    meta["copied_to"] = kept


def _check_backup_files_present(bp: Path, meta: dict, problems: list):
    """三组正文备份是否齐全；缺件与不可用条目都要记账。

    full 与 precise 两条回滚都要调：full 在更早的地方就 return 了，
    漏掉它就会出现「整库回滚完成 ✅」但目标侧正文没回来。
    两条分支都在各自还原循环**之后**调用，所以循环里仍要有 None 守卫；
    这里用同一条文案去重，用户只会看到一条告警。
    """
    for _grp, _key in (("files", "src_files"),
                       ("dst_files", "dst_files"),
                       ("override_files", "override_files")):
        for _f in (meta.get(_key) or []):
            srcf = _backup_file_path(bp, _grp, _f)
            if srcf is None:
                _msg = _backup_entry_invalid_msg(_f)
                if _msg not in problems:
                    problems.append(_msg)
                continue
            if not srcf.exists():
                problems.append(f"备份缺少 {srcf.relative_to(bp)}")


def _report_rollback(problems, ok_text: str) -> bool:
    """回滚收尾：没做到的步骤如实列出，返回是否全部完成

    半回滚是最难排查的状态 —— 用户以为已经干净了，然后在这个基础上继续操作。
    调用方拿到 False 必须以非零退出，否则自动化会把半回滚当成功。
    """
    if not problems:
        print(f"\n  ✅ {ok_text}")
        return True
    print(f"\n  ⚠️  回滚未完全完成，以下步骤没做到：")
    for i, p in enumerate(problems, 1):
        print(f"     {i}. {p}")
    print("     常见原因是文件仍被 WorkBuddy 客户端 / 索引服务占用，")
    print("     或目标路径被设为只读。关掉客户端后重跑同一条 --rollback 命令即可续做（幂等）。")
    return False


def _load_backup_json(path: Path, problems, what: str):
    """读备份里的 json 行；损坏时记一笔并跳过，不要抛 traceback

    回滚路径里这些 JSON 以前都是裸 `json.loads(...read_text())`：备份写到一半
    断电就会损坏，回滚进行到一半直接崩栈，用户既看不到"哪一步没做"，也拿不到
    "还能怎么办"。损坏时把这一步记为未完成，由收尾汇总统一告知。
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        # 备份侧用 __b64__ 存 BLOB；不解码就把 dict 交给 sqlite 会 InterfaceError。
        # 非 dict 不能原样返回：6 个调用点一律 .keys()，会在回滚中途抛 AttributeError
        if not isinstance(data, dict):
            print(f"  ⚠️  备份文件 {path.name} 顶层不是对象，已跳过")
            problems.append(f"{what}（{path.name} 顶层不是对象）")
            return None
        return _revive_blobs(data)
    except (OSError, ValueError) as e:
        print(f"  ⚠️  备份文件 {path.name} 无法读取（{e}）")
        problems.append(f"{what}（{path.name} 无法读取）")
        return None


def _session_exists_in_db(db_path, sid):
    """只读查询会话 id 当前是否在该库 sessions 表中：True 在 / False 不在 / None 库不可读。"""
    conn = None
    try:
        conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
        r = conn.execute("SELECT 1 FROM sessions WHERE id = ? LIMIT 1", (sid,)).fetchone()
        return r is not None
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _unique_prefull_path(bp: Path, base_name: str = "prefull_rollback") -> Path:
    """返回备份目录内唯一不存在的保护快照路径（绝不覆盖/删除历史保护快照）"""
    cand = Path(bp) / f"{base_name}.db"
    seq = 2
    while cand.exists():
        cand = Path(bp) / f"{base_name}_{seq}.db"
        seq += 1
    return cand


def _restore_missing_path(backup: Path, dest: Path, *, task=False) -> bool:
    """在同卷临时目录完成复制后再发布，失败的半份文件不会被重试误认成完整副本。"""
    if _is_link_or_reparse(dest):
        raise RuntimeError(f"源路径是链接，已拒绝恢复：{dest}")
    if dest.exists():
        if task:
            return dest.is_dir()
        return not backup.exists() or dest.is_dir() == backup.is_dir()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(dest.parent), prefix=".restore-") as tmp:
        staged = Path(tmp) / dest.name
        if not (copy_tree if task else safe_copy)(backup, staged):
            return False
        if dest.exists() or _is_link_or_reparse(dest):
            return False
        staged.rename(dest)
    return dest.exists()


def _ensure_src_files_present(bp: Path, meta: dict, problems: list) -> list:
    """从备份补齐【缺失】的源正文文件（已存在的不覆盖），返回补齐后仍缺失的路径列表。

    与「库行是否覆盖」解耦（评审 K01 / S-A#1 / S-C#1）：
      - 重试回滚：源行已恢复但正文上次恢复失败 → 源行不动，缺失正文照样补齐；
      - 源行因云同步重现但正文已删 → 源行不动，补齐缺失源正文后源侧重新完整；
      - 已存在的源文件（可能是用户新改动）不覆盖，只确认路径存在。
    """
    still_missing = []
    for f in (meta.get("src_files") or []):
        if not isinstance(f, dict) or not f.get("path"):
            msg = _backup_entry_invalid_msg(f)
            if msg not in problems:
                problems.append(msg)
            continue
        dst_p = Path(f["path"])
        srcf = _backup_file_path(bp, "files", f)
        if dst_p.exists() and not _is_link_or_reparse(dst_p):
            if dst_p.is_dir() == f.get("is_dir", dst_p.is_dir()):
                continue
            problems.append(f"源路径类型不符：{dst_p}")
            still_missing.append(str(dst_p))
            continue
        if srcf is None or not srcf.exists():
            msg = (f"备份缺少 {srcf.relative_to(bp)}，源目录也无此文件"
                   if srcf is not None else _backup_entry_invalid_msg(f))
            if msg not in problems:
                problems.append(msg)
            if str(dst_p) not in still_missing:
                still_missing.append(str(dst_p))
            continue
        if _restore_missing_path(srcf, dst_p):
            print(f"  ✅ 已补齐缺失的源文件 {f.get('name') or dst_p.name}")
        else:
            problems.append(f"补齐源文件 {f.get('name') or dst_p.name}")
            if str(dst_p) not in still_missing:
                still_missing.append(str(dst_p))
    return still_missing


def _require_source_files(bp, meta, ep, sid, problems):
    """精确和整库回滚共享同一门控。失败时禁止替换目标库或清理其文件。"""
    try:
        missing = _ensure_src_files_present(bp, meta, problems)
        if missing:
            problems.append(f"仍有 {len(missing)} 个源文件未恢复")
        tasks = bp / "src_tasks"
        if not problems and (meta.get("src_tasks") or meta.get("tasks_copied") or tasks.exists()):
            dest = _safe_task_path(ep.tasks_dir, sid)
            if not _restore_missing_path(tasks, dest, task=True):
                problems.append("还原源侧任务数据失败")
    except (OSError, RuntimeError) as e:
        problems.append(f"源文件或任务恢复失败：{e}")
    if problems:
        problems.append("源侧数据尚未恢复完整，已保留目标侧完整副本未清理（可重跑回滚续做）")
        _report_rollback(problems, "")
        sys.exit(1)


def rollback(tag, backup_root=None, full=False, assume_yes=False):
    """回滚单对话迁移"""
    # 标签来自命令行，可能是相对/绝对路径（如 ../../etc）——会被拼进候选备份根目录，
    # 命中后还用于删文件 / 覆盖库的目标推导。校验已在 load_backup() 内部完成
    # （下沉是为了让任何直接调用 load_backup() 的路径都受同一约束）；
    # 标签不合法时它返回 None，退出码由这里决定。
    bp, reason = find_backup(tag, backup_root)
    if bp is None:
        if reason == "invalid":
            print(f"❌ 备份标签不合法：{tag!r}")
            print("   标签只能是备份目录名（如 20260921153000_domestic2intl_12345678），"
                  "不能包含路径分隔符")
        elif reason == "ambiguous":
            # 候选列表 find_backup 已经打印过了，这里只收尾 ——
            # 再说一句「找不到备份」会自相矛盾
            print(f"❌ 备份标签 {tag} 有歧义（匹配到多个备份），请写得更具体")
        else:
            print(f"❌ 找不到备份: {tag}")
            print("   可用 --backups 查看")
        sys.exit(1)

    # meta.json 是回滚的唯一依据：from_edition / to_edition / session_id / kind
    # 全部从它取。它可能是半截损坏的（写到一半断电），必须给可操作提示而不是
    # traceback —— 而且这段发生在"要不要回滚"的确认询问之前，崩在这里用户连
    # 提示都看不到。（migrate.py 的 rollback() 已补同类兜底，这里是另一半。）
    meta_file = bp / "meta.json"
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            print(f"❌ 备份 {bp.name} 的 meta.json 顶层不是对象，无法回滚")
            sys.exit(1)
        # 只对「比自己新」的布局提示：本版自己产的 v3 备份不该每次回滚都刷这句
        if isinstance(meta.get("version"), int) and meta["version"] > BACKUP_META_VERSION:
            print(f"  ⚠️  备份布局版本 {meta['version']} 高于本工具支持的 {BACKUP_META_VERSION}；"
                  "请升级工具后再回滚，否则正文可能找不到")
    except (OSError, ValueError) as e:
        print(f"❌ 备份 {bp.name} 的 meta.json 无法解析：{e}")
        print("   回滚必须知道「从哪个版本迁到哪个版本、迁的是哪条对话」，这些都存在 meta.json 里，")
        print("   损坏后无法精确回滚。可选处理：")
        print("     · 用 --backups 挑一个 meta.json 完好的备份")
        print(f"     · 手动检查 {meta_file}")
        print("     · 备份里的 snapshot_src.db / snapshot_dst.db 是迁移前的整库快照，")
        print("       可手动复制回对应版本的 workbuddy.db 兜底（先关闭客户端并删掉 -wal/-shm）")
        sys.exit(1)
    # 两个工具的备份格式不同：migrate.py 的整账号备份没有 from_edition / kind，
    # 拿来跑单对话回滚会直接 KeyError traceback
    _kind = str(meta.get("kind", ""))
    if _kind == "repair_spaces":
        return _rollback_repair(bp, meta, assume_yes=assume_yes)
    if _kind == "project_import":
        print(f"❌ {bp.name} 是跨设备项目导入的备份，不是单对话迁移的备份")
        print("   回滚请用：python3 scripts/migrate_project.py --rollback <TAG>")
        sys.exit(1)
    if not meta.get("from_edition") or not _kind.startswith("session"):
        print(f"❌ {bp.name} 不是单对话迁移的备份（很可能是 migrate.py 的整账号备份）")
        print("   整账号回滚请用：python3 scripts/migrate.py --rollback <TAG>")
        print("   单对话备份请用：python3 scripts/migrate_session.py --backups 查看")
        sys.exit(1)
    # meta 里的 id 会拼进 tasks/<id> 做 rmtree / copytree：必须先做严格路径成分校验，
    # 否则篡改的 session_id / new_session_id（绝对路径或 ../）会把数据目录外任意目录删掉。
    if not _is_safe_id_component(meta.get("session_id")):
        print(f"❌ 备份 meta.json 的 session_id 含非法路径成分，拒绝回滚：{meta.get('session_id')!r}")
        sys.exit(1)
    if _kind == "session_clone" and not _is_safe_id_component(meta.get("new_session_id")):
        print(f"❌ 备份 meta.json 的 new_session_id 含非法路径成分，拒绝回滚：{meta.get('new_session_id')!r}")
        sys.exit(1)
    src_ep = resolve_edition(meta["from_edition"])
    dst_ep = resolve_edition(meta["to_edition"])
    sid = meta["session_id"]

    print("=" * 70)
    print("单对话迁移回滚")
    print("=" * 70)
    print(f"\n  备份标签:   {meta.get('tag', tag)}")
    print(f"  对话:       {sid}")
    print(f"  方向:       {src_ep.label} → {dst_ep.label}")
    print(f"  模式:       {meta.get('mode')}")
    _same_root_db = src_ep.db == dst_ep.db
    _src_deleted_flag = bool(meta.get("source_deleted"))
    _src_row_present_now = None
    _src_db_readable = True
    if _src_deleted_flag and not _same_root_db:
        # 实查源库行当前是否已存在（只读）：仅用来决定【是否插回/覆盖源库行】，
        # 绝不用来决定【是否恢复源正文/任务】（评审 K01：二者必须解耦）。
        _ex_now = _session_exists_in_db(src_ep.db, sid)
        if _ex_now is None:
            _src_db_readable = False
        else:
            _src_row_present_now = _ex_now
    print(f"  源已删除:   {'是' if meta.get('source_deleted') else '否'}"
          f"{'（实查源库当前该行仍存在：不覆盖该库行，但会补齐缺失源正文/任务后再清理目标）' if _src_row_present_now is True else ''}")
    # 「目标被覆盖」只反映同 id 的那条；软冲突时被删掉的是另一条同名旧对话，
    # 只打「否」会让用户以为目标什么都没动过
    print(f"  目标被覆盖: {'是' if meta.get('target_overwritten') else '否'}"
          f"{'，另有同名旧对话被删除（回滚会整条还原）' if meta.get('override_deleted') else ''}")
    print()

    # copy 模式（源未被删除）时迁移根本没动过源侧的数据 —— 精确回滚也是按
    # meta["source_deleted"] 来判断要不要把源插回去的。整库快照若不加这个判断就把
    # 源库一并覆盖，会把源版本迁移之后新增的对话 / 消息一起抹掉，而用户选 copy
    # 恰恰是为了保住源；正文文件同样会被还原成备份里的旧内容。
    # 例外：同版本迁移（同属一个库，备份里只会有 snapshot_src.db），那一份必须照还原。
    _restore_src_side = _src_deleted_flag or _same_root_db

    if full:
        print("  ⚠️  整库恢复模式：会把迁移波及到的数据库整体还原到迁移前，")
        print("      迁移之后产生的新对话/新数据会一并丢失！")
        if not _restore_src_side:
            print(f"      本次是 copy 模式（{src_ep.label} 源数据未被删除），"
                  f"{src_ep.label} 不在还原范围内。")
    if not assume_yes and not ask_yes_no("  确认回滚？(y/N): "):
        print("已取消")
        _STATE["cancelled"] = True
        # 返回 False：main() 据此以非零退出，自动化才能区分「取消」与「回滚成功」
        return False

    # 源库打不开时直接中止回滚（在任何目标侧删改之前）：否则会先 commit 删目标行，
    # 随后连源库插回失败，形成「目标已删、源未恢复」的半回滚（S-C#1 附带隐患）。
    if not _src_db_readable:
        print(f"  ❌ 源数据库当前无法只读连接（被占用/锁定或损坏）：{src_ep.db}")
        print("     为避免「目标已清理、源未恢复」的半回滚，已在改动任何数据前中止。")
        print("     请关闭占用源库的客户端后重新执行同一回滚命令。")
        sys.exit(1)

    # 回滚里凡是「可能失败但不能崩栈」的步骤都往这里记一笔，由收尾汇总统一告知。
    rollback_problems = []

    # 写侧护栏：meta 里的 path / copied_to 都是绝对路径，备份被搬运或手改后
    # 不能让回滚写到任意位置。只允许落在两侧 edition 的 projects/ 内（正文产物的
    # 真实位置）：edition 根本身、storage/security、备份目录都因此不可能被 rmtree。
    # 跨版本迁移的两侧 path 分属不同 edition，所以两个 projects_dir 都要给。
    # 按 kind 与字段区分允许根目录与 ID（评审 K02 / S-A#2）：clone 的删除目标只属于 new_sid，
    # 绝不能包含原始 sid；非 clone 备份额外出现的 new_session_id 一律不加入允许列表。
    _ids_main = [meta.get("new_session_id")] if (
        _kind == "session_clone" and meta.get("new_session_id")) else [sid]
    _ov_id = meta.get("override_id") if _is_safe_id_component(meta.get("override_id")) else None
    src_entries = meta.get("src_files")
    _field_policies = {
        "src_files": ((src_ep.projects_dir,), [sid]),
        "dst_files": ((dst_ep.projects_dir,), [sid]),
        "override_files": ((dst_ep.projects_dir,), [_ov_id] if _ov_id else []),
        "copied_to": ((dst_ep.projects_dir,), _ids_main),
        "protected_src_paths": [
            f.get("path") for f in (src_entries if isinstance(src_entries, list) else [])
            if isinstance(f, dict) and f.get("path")
        ],
    }
    _sanitize_restore_paths(meta, (src_ep.projects_dir, dst_ep.projects_dir), rollback_problems,
                            allowed_ids=_ids_main, override_id=_ov_id,
                            field_policies=_field_policies)
    if _src_deleted_flag and not src_entries and (meta["copied_to"] or (bp / "files").exists()):
        rollback_problems.append("源正文清单缺失，无法确认源侧完整性")
    if rollback_problems:
        _report_rollback(rollback_problems, "")
        sys.exit(1)

    if full:
        # 先校验全部需要的快照，避免源库已替换后才发现目标备份损坏。
        restore_source = _restore_src_side and _src_row_present_now is not True
        needed = []
        if restore_source:
            needed.append((bp / "snapshot_src.db", src_ep))
        if not _same_root_db:
            needed.append((bp / "snapshot_dst.db", dst_ep))
        for snap, ep in needed:
            valid, why = _check_db_file_valid(snap, sid if ep is src_ep else None)
            if not valid:
                print(f"  ❌ 整库快照无效（{why}）：{snap}，未开始回滚。")
                sys.exit(1)

        if _restore_src_side:
            _require_source_files(bp, meta, src_ep, sid, rollback_problems)
        else:
            print("  ⏭️  copy 模式：跳过源库和源文件还原")
        for snap, ep in needed:
            if ep.db != src_ep.db and _src_deleted_flag and _session_exists_in_db(src_ep.db, sid) is not True:
                print("  ❌ 未能确认源会话已恢复，已保留目标侧副本。")
                sys.exit(1)
            if not _restore_db_snapshot(bp, snap, ep, "prefull_" + ep.name):
                sys.exit(1)
            print(f"  ✅ 已整库恢复 {ep.label}")

        for rel in meta["copied_to"]:
            p = Path(rel)
            if p.exists():
                if remove_path(p):
                    print(f"  ✅ 已删除 {p.name}")
                else:
                    rollback_problems.append(f"删除 {p.name}")
        for group in ("dst_files", "override_files"):
            for f in meta[group]:
                srcf = _backup_file_path(bp, group, f)
                if srcf is None or not f.get("name") or not f.get("path"):
                    rollback_problems.append(_backup_entry_invalid_msg(f))
                    continue
                if srcf.exists():
                    if safe_copy(srcf, Path(f["path"])):
                        print(f"  ✅ 已还原目标原有文件 {f['name']}")
                    else:
                        rollback_problems.append(f"还原目标原有文件 {f['name']}")

        if not _same_root_db:
            try:
                dst_tasks = _safe_task_path(dst_ep.tasks_dir, sid)
                if meta.get("tasks_copied") and not remove_path(dst_tasks):
                    rollback_problems.append("删除目标侧迁移任务数据")
                if (bp / "dst_tasks").exists() and not dst_tasks.exists():
                    dst_tasks.parent.mkdir(parents=True, exist_ok=True)
                    if not copy_tree(bp / "dst_tasks", dst_tasks):
                        rollback_problems.append("还原目标侧任务数据")
            except (RuntimeError, OSError) as e:
                rollback_problems.append(f"还原目标任务目录（{e}）")
        if meta.get("kind") == "session_clone" and meta.get("new_session_id"):
            try:
                _nt = _safe_task_path(dst_ep.tasks_dir, meta["new_session_id"])
                if meta.get("cloned_tasks") and not remove_path(_nt):
                    rollback_problems.append("清理克隆任务目录失败")
            except RuntimeError as e:
                rollback_problems.append(f"清理克隆任务目录（{e}）")

        _check_backup_files_present(bp, meta, rollback_problems)
        if not _report_rollback(rollback_problems, "整库回滚完成（库 + 正文 + 任务数据）"):
            sys.exit(1)
        return True

    # 同版本迁移：回滚把 user_id 改回去；若迁移重映射过分组则一并恢复原 space_id
    if meta.get("kind") == "session_intra":
        conn = connect_rw(dst_ep.db)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            sf = bp / "src_session.json"
            orig_row = _load_backup_json(sf, rollback_problems,
                                         "读取同版本迁移前 session 快照") if sf.exists() else None
            has_sp_col = "space_id" in table_columns(conn, "sessions")
            if has_sp_col and isinstance(orig_row, dict) and "space_id" in orig_row:
                conn.execute(
                    "UPDATE sessions SET user_id = ?, space_id = ? WHERE id = ?",
                    (meta.get("source_user_id", ""), orig_row.get("space_id"), sid),
                )
            elif has_sp_col and meta.get("space_remap"):
                # 原 space_id 快照缺失/损坏：恢复 user_id 并把 space_id 置为安全 NULL 再清理复制组，
                # 绝不能保留指向 copied_id 的 space_id 然后把 copied_id 删掉造悬空！
                conn.execute("UPDATE sessions SET user_id = ?, space_id = NULL WHERE id = ?",
                             (meta.get("source_user_id", ""), sid))
                rollback_problems.append(
                    "同版本原 space_id 快照不可用，已兜底置空未分组并清理复制组（避免悬空）")
            else:
                conn.execute(
                    "UPDATE sessions SET user_id = ? WHERE id = ?",
                    (meta.get("source_user_id", ""), sid),
                )
            # 三条分支统一调用一次：正常恢复分组后也要清理复制组/还原复用组的拨快活动时间
            _undo_space_remap(conn, meta, sid, rollback_problems)
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            n = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE id = ? AND user_id = ?",
                (sid, meta.get("source_user_id", "")),
            ).fetchone()[0]
        finally:
            conn.close()
        _report_verify(
            f"已把 user_id 改回 {str(meta.get('source_user_id', ''))[:12]}…", n
        )
        # 校验失败也得进汇总：这一支以前是裸 print("✅ 回滚完成")，
        # 而 _report_verify 只打印不记账 —— 命中 0 行时照样报成功
        if n != 1:
            rollback_problems.append(
                f"把 {sid[:8]}… 的 user_id 改回 {str(meta.get('source_user_id', ''))[:12]}…")
        if not _report_rollback(rollback_problems, "回滚完成"):
            sys.exit(1)
        return True

    # 同版本克隆：只删掉克隆出来的那条新对话，绝对不能碰原始对话
    # （通用回滚会按 session_id 删行，而这里的 session_id 就是原始对话的 id，
    #   走通用分支会把原对话一起删掉，所以必须单独处理）
    if meta.get("kind") == "session_clone":
        new_sid = meta.get("new_session_id", "")
        if not new_sid:
            print("  ❌ 备份缺少 new_session_id，无法定位克隆产物；"
                  "请手动检查该备份的 meta.json")
            return False
        conn = connect_rw(dst_ep.db)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("DELETE FROM sessions WHERE id = ?", (new_sid,))
            if _has_usage_table(conn):
                conn.execute("DELETE FROM session_usage WHERE session_id = ?", (new_sid,))
            # 克隆产生的分组复制要先删副本行再清理复制组（逆操作本身同事务）
            _undo_space_remap(conn, meta, new_sid, rollback_problems)
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            print(f"  ✅ 已删除克隆出的对话 {new_sid[:8]}…")
        finally:
            conn.close()
        for rel in meta.get("copied_to", []):
            p = Path(rel)
            if p.exists():
                if remove_path(p):
                    print(f"  ✅ 已删除 {p.name}")
                else:
                    rollback_problems.append(f"删除克隆出的文件 {p.name}")
        if meta.get("cloned_tasks"):
            td = _safe_task_path(dst_ep.tasks_dir, new_sid)
            if td.exists():
                if remove_path(td):
                    print("  ✅ 已删除克隆的任务数据")
                else:
                    rollback_problems.append("删除克隆的任务数据")
        if not _report_rollback(rollback_problems, "回滚完成（原始对话未受影响）"):
            sys.exit(1)
        return True

    # 精确回滚（跨版本 move / copy）：先恢复源侧并确认源正文就位，再清理目标侧（评审 K01）
    # 1) 源侧先行恢复：
    #    - 源库行仅「当前不存在」时插回（已存在则保留该行不覆盖，保护重试与用户新改动）；
    #    - 源正文按「缺失必补齐、已存在不覆盖」恢复并验证路径存在；
    #    - 源 tasks 仅在缺失时恢复（不覆盖已有任务）。
    #    只有源侧完整就绪后才动目标侧；否则保留目标侧完整副本不删，返回非零供重跑续做。
    if _restore_src_side:
        try:
            sconn = connect_rw(src_ep.db)
            try:
                # 在同一写事务内检查和插入，避免预检后重现的行被 REPLACE 覆盖。
                sconn.execute("BEGIN IMMEDIATE")
                exists = sconn.execute("SELECT 1 FROM sessions WHERE id = ?", (sid,)).fetchone()
                if not exists:
                    row = _load_backup_json(bp / "src_session.json", rollback_problems,
                                            "把 session 行插回源版本")
                    if not row or row.get("id") != sid:
                        raise RuntimeError("源会话备份缺失、损坏或 id 不匹配")
                    cols = [c for c in table_columns(sconn, "sessions") if c in row]
                    sconn.execute(
                        f"INSERT INTO sessions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [row[c] for c in cols],
                    )
                    if (bp / "src_usage.json").exists() and _has_usage_table(sconn):
                        u = _load_backup_json(bp / "src_usage.json", rollback_problems,
                                              "恢复源侧 session_usage")
                        if not u or u.get("session_id") != sid:
                            raise RuntimeError("源用量备份损坏或 session_id 不匹配")
                        ucols = [c for c in table_columns(sconn, "session_usage") if c in u]
                        if ucols:
                            sconn.execute(
                                f"INSERT OR REPLACE INTO session_usage ({','.join(ucols)}) VALUES ({','.join('?' * len(ucols))})",
                                [u[c] for c in ucols],
                            )
                    if not sconn.execute("SELECT 1 FROM sessions WHERE id = ?", (sid,)).fetchone():
                        raise RuntimeError("源会话写入未生效")
                    sconn.commit()
                    print("  ✅ 已把 session 行插回源版本")
                else:
                    sconn.rollback()
                    print("  ⏭️  源库该会话行已存在：保留现有源行与用量不覆盖（仅补齐缺失文件）")
            finally:
                sconn.close()
        except (sqlite3.Error, RuntimeError, OSError, OverflowError) as e:
            rollback_problems.append(f"源库恢复异常：{type(e).__name__}: {e}，已保留目标侧完整副本")
            _report_rollback(rollback_problems, "")
            sys.exit(1)
        _require_source_files(bp, meta, src_ep, sid, rollback_problems)
        if _session_exists_in_db(src_ep.db, sid) is not True:
            print("  ❌ 未能确认源会话已恢复，已保留目标侧完整副本。")
            sys.exit(1)

    # 2) 目标侧：删除写入的行与文件，恢复被覆盖的原行/原文件（源侧已就绪或无需恢复源）
    conn = connect_rw(dst_ep.db)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _target_row_restored = False
        if meta.get("target_existed"):
            if (bp / "dst_session.json").exists():
                row = _load_backup_json(bp / "dst_session.json", rollback_problems,
                                        "恢复目标原有 session 行")
                if row:
                    cols = [c for c in row.keys() if c in table_columns(conn, "sessions")]
                    conn.execute(
                        f"INSERT OR REPLACE INTO sessions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [row[c] for c in cols],
                    )
                    _target_row_restored = True
                    print("  ✅ 已恢复目标原有 session 行")
                else:
                    rollback_problems.append("恢复目标原有 session 行（备份损坏，已保留迁移后的行）")
                    print("  ⚠️  目标原有 session 行未能恢复（备份不可用，已保留迁移后的行）")
            else:
                rollback_problems.append("恢复目标原有 session 行（备份缺失，已保留迁移后的行）")
                print("  ⚠️  备份里缺少 dst_session.json，无法还原目标原有行；")
                print("     已保留迁移后的行（删掉它等于把目标侧清空）。可改用 --full 回滚。")
        else:
            conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
            print("  ✅ 已删除目标侧的 session 行")

        # 保留目标行时不能删/覆盖 usage，否则留下「行与用量来自不同版本」的不一致（K05）
        _keep_target = bool(meta.get("target_existed")) and not _target_row_restored
        if _has_usage_table(conn) and not _keep_target:
            conn.execute("DELETE FROM session_usage WHERE session_id = ?", (sid,))
        elif _keep_target:
            rollback_problems.append("目标行已保留，其 session_usage 未删除（避免孤儿）也未用旧用量覆盖（保持迁移后状态一致）")
            print("  ⏭️  已保留目标当前 session_usage（与保留的迁移会话行一致，未用旧用量覆盖）")
        if (bp / "dst_usage.json").exists() and not _keep_target:
            u = _load_backup_json(bp / "dst_usage.json", rollback_problems,
                                  "恢复目标原有 session_usage")
            if u:
                if not _has_usage_table(conn):
                    print("  ℹ️  目标库没有 session_usage 表，用量记录未恢复")
                    rollback_problems.append("目标库没有 session_usage 表，用量记录未恢复")
                else:
                    cols = [c for c in u.keys() if c in table_columns(conn, "session_usage")]
                    if cols:
                        conn.execute(
                            f"INSERT OR REPLACE INTO session_usage ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                            [u[c] for c in cols],
                        )
                    else:
                        print("  ℹ️  备份的用量列与目标表无交集，用量记录未恢复")
                        rollback_problems.append("用量列与目标表无交集，未恢复")
        if not _keep_target:
            _undo_space_remap(conn, meta, sid, rollback_problems)
        elif meta.get("space_remap"):
            rollback_problems.append(
                "目标原行未还原、已保留迁移后的会话行：分组逆操作已跳过以避免悬空引用")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    # 软冲突中被删掉的旧对话：整条恢复（行 + 文件）
    if meta.get("override_deleted") and (bp / "override_session.json").exists():
        conn = connect_rw(dst_ep.db)
        try:
            row = _load_backup_json(bp / "override_session.json", rollback_problems,
                                    "恢复被覆盖的旧对话")
            if row:
                cols = [c for c in row.keys() if c in table_columns(conn, "sessions")]
                conn.execute(
                    f"INSERT OR REPLACE INTO sessions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                    [row[c] for c in cols],
                )
                conn.commit()
                print(f"  ✅ 已恢复目标中被覆盖的旧对话 {str(row.get('id'))[:8]}…")
            uf = bp / "override_usage.json"
            if uf.exists():
                u = _load_backup_json(uf, rollback_problems, "恢复其 session_usage")
                if u:
                    if not _has_usage_table(conn):
                        print("  ℹ️  目标库没有 session_usage 表，用量记录未恢复")
                        rollback_problems.append("目标库没有 session_usage 表，用量记录未恢复")
                    else:
                        ucols = [c for c in u.keys() if c in table_columns(conn, "session_usage")]
                        if ucols:
                            conn.execute(
                                f"INSERT OR REPLACE INTO session_usage ({','.join(ucols)}) "
                                f"VALUES ({','.join('?' * len(ucols))})",
                                [u[c] for c in ucols],
                            )
                            conn.commit()
                            print(f"  ✅ 已恢复其 session_usage")
        finally:
            conn.close()
        for f in meta.get("override_files", []):
            srcf = _backup_file_path(bp, "override_files", f)
            if srcf is None or not f.get("name") or not f.get("path"):
                _msg = _backup_entry_invalid_msg(f)
                if _msg not in rollback_problems:
                    rollback_problems.append(_msg)
                continue
            if srcf.exists():
                if safe_copy(srcf, Path(f["path"])):
                    print(f"  ✅ 已还原 {f['name']}")
                else:
                    rollback_problems.append(f"还原被覆盖的旧文件 {f['name']}")

    if _keep_target and (meta.get("copied_to") or meta.get("dst_files")):
        print("  ⏭️  已保留迁移后的目标正文文件（与保留的迁移会话行保持一致，未删未覆盖）")
    for rel in ([] if _keep_target else meta.get("copied_to", [])):
        p = Path(rel)
        if p.exists():
            if remove_path(p):
                print(f"  ✅ 已删除 {p.name}")
            else:
                rollback_problems.append(f"删除目标侧残留文件 {p.name}")
    for f in ([] if _keep_target else meta.get("dst_files", [])):
        srcf = _backup_file_path(bp, "dst_files", f)
        if srcf is None or not f.get("name") or not f.get("path"):
            _msg = _backup_entry_invalid_msg(f)
            if _msg not in rollback_problems:
                rollback_problems.append(_msg)
            continue
        if srcf.exists():
            if safe_copy(srcf, Path(f["path"])):
                print(f"  ✅ 已还原 {f['name']}")
            else:
                rollback_problems.append(f"还原目标原有文件 {f['name']}")

    try:
        dst_tasks = _safe_task_path(dst_ep.tasks_dir, sid)
        if _keep_target:
            if meta.get("tasks_copied") or (bp / "dst_tasks").exists():
                print("  ⏭️  已保留目标侧当前任务目录（与保留的迁移会话行保持一致）")
        if not _keep_target and meta.get("tasks_copied") and dst_tasks.exists():
            if remove_path(dst_tasks):
                print(f"  ✅ 已删除目标侧任务数据 {sid[:8]}…")
            else:
                rollback_problems.append(f"删除目标侧任务数据 {sid[:8]}…")
        if not _keep_target and (bp / "dst_tasks").exists() and not dst_tasks.exists():
            dst_tasks.parent.mkdir(parents=True, exist_ok=True)
            if copy_tree(bp / "dst_tasks", dst_tasks):
                print("  ✅ 已还原目标侧原有任务数据")
            else:
                rollback_problems.append("还原目标侧原有任务数据")
    except RuntimeError as e:
        rollback_problems.append(f"目标侧任务数据回滚路径异常（{e}）")

    _check_backup_files_present(bp, meta, rollback_problems)

    if not _report_rollback(rollback_problems, "精确回滚完成（未影响其他对话）"):
        sys.exit(1)
    return True


def list_backups(backup_root=None):
    """列出所有单对话迁移备份"""
    found = []
    broken = []
    foreign = []
    repairs = []
    roots = _backup_roots(backup_root)
    seen_dirs = set()
    for r in roots:
        if not r.exists():
            continue
        for d in sorted(r.iterdir(), reverse=True):
            mf = d / "meta.json"
            if not (d.is_dir() and mf.exists()):
                continue
            try:
                kd = str(d.resolve())
            except OSError:
                kd = str(d)
            if kd in seen_dirs:
                continue
            seen_dirs.add(kd)
            try:
                meta = json.loads(mf.read_text(encoding="utf-8"))
            except Exception as e:
                # 以前 except: continue 静默跳过坏 meta，--backups 里根本看不到它，
                # 而 --rollback 又会提示「meta.json 无法解析」，两边说法对不上
                broken.append((d.name, f"{type(e).__name__}: {e}"))
                continue
            if not isinstance(meta, dict):
                broken.append((d.name, "meta.json 顶层不是 JSON 对象"))
                continue
            _kind = str(meta.get("kind", ""))
            if _kind == "repair_spaces":
                repairs.append((d.name, meta))
                continue
            if _kind == "project_import":
                # 跨设备项目导入的备份：也不是本脚本的格式，别把它说成整账号备份
                print(f"  ℹ️  {d.name} 是跨设备项目导入的备份，回滚请用："
                      f"python3 scripts/migrate_project.py --rollback {d.name}")
                continue
            if not _kind.startswith("session"):
                # migrate.py 的整账号备份：格式不同，回滚要走另一个脚本
                foreign.append(d.name)
                continue
            found.append((d.name, meta))

    for _name, _err in broken:
        print(f"  ⚠️  备份 {_name} 的 meta.json 无法解析（{_err}），无法精确回滚")
    for _name in foreign:
        print(f"  ℹ️  {_name} 是整账号备份，回滚请用：python3 scripts/migrate.py --rollback {_name}")

    # 不同根下可能存在同名 tag（同名 tag 用 --rollback 会判歧义）：展示时按 tag 去重并提示
    def _dedupe_by_tag(pairs):
        seen_t, out, dup_t = set(), [], set()
        for t_, m_ in pairs:
            if t_ in seen_t:
                dup_t.add(t_)
                continue
            seen_t.add(t_)
            out.append((t_, m_))
        return out, dup_t

    found, dup_f = _dedupe_by_tag(found)
    repairs, dup_r = _dedupe_by_tag(repairs)
    for _dt in sorted(dup_f | dup_r):
        print(f"  ℹ️  多个备份目录下存在同名标签 {_dt}，列表已去重只显示一条"
              "（回滚该标签会报歧义，请只保留一份同名备份后重试）")
    if repairs:
        print("分组引用修复备份（--repair-spaces）：")
        for tag, meta in sorted(repairs, key=lambda kv: kv[0], reverse=True):
            print(f"  {tag}  {EDITIONS.get(meta.get('edition'), meta.get('edition'))}  "
                  f"修复 {meta.get('fixed_count', '?')} 条  "
                  f"回滚: python3 scripts/migrate_session.py --rollback {tag}")
        print()
    if not found:
        if not repairs:
            print("（暂无单对话迁移备份）")
        return
    print("=" * 70)
    print("单对话迁移备份")
    print("=" * 70)
    for tag, meta in sorted(found, key=lambda kv: kv[0], reverse=True):
        print(f"\n  📦 {tag}")
        print(f"     {EDITIONS.get(meta.get('from_edition'), '?')} → "
              f"{EDITIONS.get(meta.get('to_edition'), '?')}  "
              f"{meta.get('mode', '?')}  session={str(meta.get('session_id'))[:8]}…")
        print(f"     回滚: python3 scripts/migrate_session.py --rollback {tag}")


# ---------------------------------------------------------------- 冲突询问


def ask_conflict(src: SessionInfo, dst: SessionInfo, kind: str, assume_yes=False, default="ask"):
    """冲突询问

    kind = "id"    硬冲突：ID 相同 → 覆盖 / 不操作
    kind = "title" 软冲突：标题相同、ID 不同 → 覆盖 / 不覆盖 / 不操作

    返回 "overwrite" | "skip" | "cancel"
    """
    if kind == "id":
        title = "⚠️  目标版本已存在【相同 ID】的对话"
        reason = "原因：两个版本中存在完全相同的 session id（通常是之前迁移过一次）。"
    else:
        title = "⚠️  目标版本已存在【标题相同】但 ID 不同的对话"
        reason = ("原因：标题一致但 id 不同，很可能是同一段对话被迁移过一次，\n"
                  "       再次迁移会在客户端里出现两条看起来一样的对话。")

    print()
    print("=" * 70)
    print(title)
    print("=" * 70)
    print(f"\n  {reason}\n")
    print(render_diff(src, dst, kind))
    print()

    # 显式策略优先，但要区分两种冲突的后果：
    #   · id 冲突：覆盖的是同一行，无歧义，直接按策略走
    #   · title 冲突：overwrite/newer 会 **删掉本机另一条同标题对话**（数据丢失），
    #     不能只凭 --on-conflict 就跳过确认 —— 必须 --yes 明确授权，否则逐条询问
    if default == "overwrite" and (kind == "id" or assume_yes):
        print("  → --on-conflict=overwrite，直接覆盖")
        return "overwrite"
    if default == "newer" and (kind == "id" or assume_yes):
        # 严格大于才算「源更新」：秒级时间戳相同时按 overwrite 处理会误覆盖
        _newer = src.effective_last_ts > dst.effective_last_ts
        # 决策必须可见：move 模式下「覆盖」会删源，用户需要看到依据
        print(f"  → --on-conflict=newer：源 {'较新' if _newer else '非较新'}"
              f"（{src.effective_last_ts} vs {dst.effective_last_ts}），"
              f"{'覆盖' if _newer else '跳过'}")
        return "overwrite" if _newer else "skip"
    if default == "skip":
        print("  → --on-conflict=skip，跳过该对话")
        return "skip"
    if assume_yes:
        print("  → 已指定 --yes，按跳过处理")
        return "skip"
    if default == "overwrite":
        print("  → --on-conflict=overwrite 会删除本机这条同标题对话，需逐条确认")
    elif default == "newer":
        print("  → --on-conflict=newer 会删除本机这条同标题对话，需逐条确认")

    if kind == "id":
        prompt = "  请确认 [y] 覆盖 / [n] 不操作（取消）: "
        opts = {"y": "overwrite", "n": "cancel", "": "cancel"}
    else:
        prompt = "  请确认 [y] 覆盖 / [s] 不覆盖（跳过该对话） / [n] 不操作（取消）: "
        opts = {"y": "overwrite", "s": "skip", "n": "cancel", "": "skip"}

    while True:
        try:
            ans = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return "cancel"
        if ans in opts:
            return opts[ans]
        print("  请输入 y / s / n")


# ---------------------------------------------------------------- 分组（spaces）处理
#
# 客户端侧栏按分组（spaces）渲染会话列表：sessions.space_id → spaces.id。
# 两个版本的 spaces 表各自独立（同一项目在两版是两条不同 id 的记录）；跨机器导入同理。
# space_id 悬空时：搜索/打开/继续对话正常（按 session id 直查），但分组/最近都不显示。

# spaces.deleted_at 的「未删除」哨兵是 -1（或老库 NULL），写入毫秒时间戳表示软删
_SPACE_ALIVE = "(deleted_at IS NULL OR deleted_at = -1)"
# sessions.deleted_at 同样存在 -1 未删哨兵（实测两库都有），不能只查 IS NULL
_SESSION_ALIVE = "(deleted_at IS NULL OR deleted_at = -1)"


import sys as _sys_sc
from pathlib import Path as _Path_sc
_sc_dir = str(_Path_sc(__file__).resolve().parent)
if _sc_dir not in _sys_sc.path:
    _sys_sc.path.insert(0, _sc_dir)

from spaces_common import (
    ensure_writable as _ensure_writable,
    is_link_or_reparse as _is_link_or_reparse,
    norm_fs_path as _norm_fs_path,
    has_space_table as _has_space_table,
    space_table_cols as _space_table_cols,
    space_alive as _space_alive,
    resolve_local_device_id as _resolve_local_device_id,
    SpaceIndex,
)  # 单一事实源（K21）




def _read_space_row(conn, space_id):
    """按 id 读 spaces 行 → dict；表/行不存在返回 None（不改 conn.row_factory）"""
    if not space_id or not _has_space_table(conn, "spaces"):
        return None
    cols = _space_table_cols(conn, "spaces")
    r = conn.execute("SELECT * FROM spaces WHERE id = ?", (space_id,)).fetchone()
    return dict(zip(cols, r)) if r else None


def _read_space_folders(conn, space_id) -> list:
    """读某分组的 space_folders 行 → [dict]；表不存在返回 []"""
    if not space_id or not _has_space_table(conn, "space_folders"):
        return []
    cols = _space_table_cols(conn, "space_folders")
    return [dict(zip(cols, r)) for r in conn.execute(
        "SELECT * FROM space_folders WHERE space_id = ?", (space_id,))]




def _find_target_space(conn, target_uid, cwd, name=None, index=None):
    """按 cwd 路径 → space_folders 路径 → 同名（非无关项目）在目标库找存活分组"""
    idx = index or SpaceIndex(conn, target_uid)
    return idx.find_by_paths([cwd], name)


def _copy_space_row(conn, src_space: dict, src_folders: list, target_uid: str, index=None):
    """把源分组复制进目标库（在调用方事务内写，不 commit），返回 (new_id, row, folders)

    - user_id 改写为 target_uid；**deleted_at 强制 -1（存活）**：源分组即使已软删，
      复制出来的也是可用的新分组，否则复制完会话照样隐身、重复修复不断累积；
    - 先构建完整字段再统一按目标 `cols` / `fcols` 交集过滤（旧写法先过滤再赋值会把
      目标表不存在的列塞回 INSERT），空列直接抛错由调用方降级，不生成非法 SQL。
    """
    cols = _space_table_cols(conn, "spaces")
    # 只带源里存在且非 None 的值：缺列交给目标列自己的 DEFAULT，显式塞 NULL 会
    # 覆盖 DEFAULT 触发 NOT NULL 失败（如 pinned INTEGER NOT NULL DEFAULT 0）
    fields = {c: src_space[c] for c in cols if c in src_space and src_space[c] is not None}
    now_ms = int(datetime.now().timestamp() * 1000)
    fields["user_id"] = target_uid
    fields["deleted_at"] = -1
    if not fields.get("name"):
        fields["name"] = "(未命名分组)"
    if "device_id" in cols:
        fields["device_id"] = _resolve_local_device_id(conn, target_uid)
    if "created_at" in cols and fields.get("created_at") is None:
        fields["created_at"] = now_ms
    if "updated_at" in cols and fields.get("updated_at") is None:
        fields["updated_at"] = now_ms
    new_id = str(src_space.get("id") or uuid.uuid4())
    if conn.execute("SELECT 1 FROM spaces WHERE id = ?", (new_id,)).fetchone():
        new_id = str(uuid.uuid4())
    fields["id"] = new_id
    row = {k: v for k, v in fields.items() if k in cols}
    if not row or "id" not in row:
        raise RuntimeError("目标 spaces 表结构与预期不兼容（缺少 id 列）")
    conn.execute(
        f"INSERT INTO spaces ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
        list(row.values()),
    )
    folders = []
    if _has_space_table(conn, "space_folders"):
        fcols = _space_table_cols(conn, "space_folders")
        seen_fp = set()
        for f in src_folders:
            if not isinstance(f, dict):
                continue
            # 只取源里存在且非 None 的键（如源缺 sort_order/type 时交给目标 DEFAULT），
            # 不能 .get(c) 把 NULL 显式塞进目标 NOT NULL DEFAULT 列触发 IntegrityError
            raw_f = {c: f[c] for c in fcols if c in f and f[c] is not None}
            raw_f["space_id"] = new_id
            fp = raw_f.get("path")
            if not fp or "space_id" not in fcols:
                continue
            key = _norm_fs_path(fp)
            if key in seen_fp:
                continue
            seen_fp.add(key)
            fr = {k: v for k, v in raw_f.items() if k in fcols}
            conn.execute(
                f"INSERT INTO space_folders ({','.join(fr)}) VALUES ({','.join('?' * len(fr))})",
                list(fr.values()),
            )
            folders.append(fr)
    if index is not None:
        index.add_copied(row, folders)
    return new_id, row, folders


def _bump_space_activity(conn, space_row, activity):
    if (activity and space_row and "last_activity_at" in space_row
            and _to_int(space_row.get("last_activity_at")) < activity):
        prev = space_row.get("last_activity_at")
        conn.execute("UPDATE spaces SET last_activity_at = ? WHERE id = ?",
                     (activity, space_row["id"]))
        space_row["last_activity_at"] = activity
        return prev, activity
    return None


def _remap_space_for_migrate(conn, src_ep, src_row, target_uid, bp, meta, index=None):
    """迁移（跨版本或同版本归属转移/克隆）：把 session 的 space_id 重映射到目标账号分组

    所有 DB 写入都在 conn 当前事务内（调用方已先执行 session 写入以打开隐式事务，
    并用 SAVEPOINT 包住）；源分组快照与 meta 由本函数落盘。
    """
    original = src_row.get("space_id")
    if not original:
        meta["space_remap"] = {"action": "cleared", "original": original, "final": None}
        return None
    if not _has_space_table(conn, "spaces"):
        meta["space_remap"] = {"action": "kept", "original": original, "final": original}
        return original
    idx = index or SpaceIndex(conn, target_uid)
    # 读源版本/源分组行（用于复制名称与目录快照；复制出来一律存活）
    src_space, src_folders = None, []
    sconn = connect_ro(src_ep.db)
    if sconn is not None:
        try:
            src_space = _read_space_row(sconn, original)
            src_folders = _read_space_folders(sconn, original)
        finally:
            sconn.close()
    # 跨账号隔离（评审 N14）：源会话若历史错挂了不属于其属主的分组，绝不复制该他人
    # 分组的名称/目录，也不拿他人组名做同名匹配；只按会话自身 cwd 匹配目标分组。
    src_owner = src_row.get("user_id") or ""
    if src_space and src_space.get("user_id") != src_owner:
        print("  ⚠️  源会话引用的分组属于其他账号，不复制其分组信息，仅按会话目录匹配目标分组")
        src_space, src_folders = None, []
    if src_space:
        _atomic_write_text(bp / "src_space.json",
                           json.dumps(src_space, ensure_ascii=False, indent=2,
                                      default=_json_default))
        _atomic_write_text(bp / "src_space_folders.json",
                           json.dumps(src_folders, ensure_ascii=False, indent=2,
                                      default=_json_default))

    activity = _to_int(src_row.get("last_activity_at"))
    cur = _read_space_row(conn, original)
    if cur and cur.get("user_id") == target_uid and _space_alive(cur):
        meta["space_remap"] = {"action": "kept", "original": original, "final": original}
        return original

    paths = [src_row.get("cwd")]
    if src_space:
        paths += [src_space.get("primary_folder_path"), src_space.get("create_folder_path")]
        paths += [f.get("path") for f in src_folders]
    match = idx.find_by_paths(paths, (src_space or {}).get("name"))
    if match:
        final = match["id"]
        frag = {"action": "reused", "original": original, "final": final,
                "name": match.get("name")}
        bumped = _bump_space_activity(conn, match, activity)
        if bumped:
            frag["activity_prev"], frag["activity_set"] = bumped
        meta["space_remap"] = frag
        print(f"  🔀 分组归属：复用目标已有分组「{match.get('name')}」"
              f"（{str(original)[:8]}… → {str(final)[:8]}…）")
        return final
    if src_space:
        new_id, row, _ = _copy_space_row(conn, src_space, src_folders, target_uid, idx)
        _bump_space_activity(conn, row, activity)
        meta["space_remap"] = {"action": "copied", "original": original,
                               "final": new_id, "copied_id": new_id,
                               "name": row.get("name"), "owner": target_uid}
        print(f"  📦 目标侧没有对应分组，已复制分组「{row.get('name')}」"
              f"（{str(new_id)[:8]}…，归属目标账号）")
        return new_id
    meta["space_remap"] = {"action": "cleared", "original": original, "final": None}
    print("  ⚠️  源分组在源库中已不存在且无法按路径匹配，space_id 置空"
          "（对话将显示在未分组/最近列表）")
    return None


def _undo_space_remap(conn, meta, sid, rollback_problems):
    """精确回滚的分组逆操作（在目标库事务内调用，不 commit）

    调用方必须保证回滚当前会话行（sid / new_sid）已从复制组上摘除（删除或恢复原行），
    否则保留的会话会悬空。
    """
    frag = meta.get("space_remap") or {}
    action = frag.get("action")
    if action == "copied" and frag.get("copied_id"):
        if not _has_space_table(conn, "spaces"):
            return
        copied_id = frag["copied_id"]
        others = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE space_id = ? AND id != ?",
            (copied_id, sid),
        ).fetchone()[0]
        if others:
            rollback_problems.append(
                f"分组 {str(copied_id)[:8]}… 仍有 {others} 条其他会话引用，未删除（避免悬空）")
            return
        owner = frag.get("owner") or meta.get("target_user_id", "")
        if owner:
            cur = conn.execute("DELETE FROM spaces WHERE id = ? AND user_id = ?",
                               (copied_id, owner))
        else:
            cur = conn.execute("DELETE FROM spaces WHERE id = ?", (copied_id,))
        if cur.rowcount == 1:
            if _has_space_table(conn, "space_folders"):
                conn.execute("DELETE FROM space_folders WHERE space_id = ?", (copied_id,))
            print(f"  ✅ 已删除迁移时复制的分组 {str(copied_id)[:8]}…")
        else:
            # spaces 主行没删成（已易主或已被删）：绝不能顺手删掉它的目录关联
            still_there = conn.execute("SELECT 1 FROM spaces WHERE id = ?",
                                       (copied_id,)).fetchone()
            if still_there:
                print(f"  ℹ️  分组 {str(copied_id)[:8]}… 归属已变更，保留分组及其目录关联未删")
    elif action == "reused" and frag.get("final") and "activity_set" in frag:
        if not _has_space_table(conn, "spaces"):
            return
        cur = conn.execute(
            "UPDATE spaces SET last_activity_at = ? WHERE id = ? AND last_activity_at = ?",
            (frag.get("activity_prev"), frag["final"], frag["activity_set"]))
        if cur.rowcount:
            print(f"  ✅ 已还原分组 {str(frag['final'])[:8]}… 的 last_activity_at")


def repair_spaces(edition="both", assume_yes=False, dry_run=False, backup_root=None) -> bool:
    """修复历史迁移遗留的失效分组引用（--repair-spaces），返回是否全部成功（供退出码）

    每个版本修复前做整库快照（不覆盖已有备份目录）+ meta.json + 变更日志，落在
    migrate_backups/repair_spaces/<tag>/，可直接用 `--rollback <tag>` 回滚。
    """
    names = ["domestic", "intl"] if edition == "both" else [edition]
    other = {"domestic": "intl", "intl": "domestic"}
    total_fixed = 0
    total_found = 0
    had_error = False
    created_tags = []

    for name in names:
        ep = resolve_edition(name)
        print()
        print("=" * 70)
        print(f"分组引用修复 —— {ep.label}")
        print("=" * 70)
        # 跳过判据看【数据库文件】是否存在（评审 N12）：只装了客户端或残留空目录但从未
        # 登录生成 DB 时，默认 both 模式应视为「无需修复」跳过而非失败；显式点名某版本
        # 却无库则明确报错非零退出，避免用户以为修过了该版本。
        if not ep.db.exists():
            if edition == "both":
                print(f"  ⏭️  {ep.label} 无数据库（未安装或未登录，{ep.db}），无需修复，跳过")
                continue
            print(f"  ❌ 指定修复的版本 {ep.label} 数据库不存在：{ep.db}，未做任何修复")
            had_error = True
            continue
        ro = connect_ro(ep.db)
        if ro is None:
            _warn_db_unreadable(ep)
            print("  ❌ 无法以只读方式打开数据库，该版本未修复")
            had_error = True
            continue
        spaces = {}
        try:
            # K06 / S-A#6：【先查 sessions 表】再判 spaces 表——空 SQLite 文件或误指向
            # 其它非 WorkBuddy SQLite 文件时 sessions 也不存在，必须报错非零退出，
            # 绝不能因「也没有 spaces 表」被当成旧客户端跳过报成功。
            if not ro.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone():
                print(f"  ❌ {ep.label} 数据库缺少 sessions 表（空库或非 WorkBuddy 库结构异常），该版本未修复")
                had_error = True
                continue
            if not _has_space_table(ro, "spaces"):
                print("  ⏭️  该版本没有 spaces 表（旧客户端），跳过")
                continue
            cols = [r[1] for r in ro.execute("PRAGMA table_info(sessions)").fetchall()]
            if not cols:
                print(f"  ❌ {ep.label} sessions 表列信息为空（读取异常），该版本未修复")
                had_error = True
                continue
            if "space_id" not in cols:
                print("  ⏭️  sessions 表没有 space_id 列（旧客户端），跳过")
                continue
            rows = [dict(zip(cols, r)) for r in ro.execute(
                f"SELECT * FROM sessions WHERE space_id IS NOT NULL AND {_SESSION_ALIVE}")]
            spcols = _space_table_cols(ro, "spaces")
            for r in ro.execute("SELECT * FROM spaces"):
                d = dict(zip(spcols, r))
                spaces[d["id"]] = d
            bad = []
            for s in rows:
                sp = spaces.get(s["space_id"])
                if sp is None or sp.get("user_id") != s.get("user_id") or not _space_alive(sp):
                    bad.append(s)
        except sqlite3.Error as e:
            print(f"  ❌ 读取会话/分组失败：{e}，该版本未修复")
            had_error = True
            continue
        finally:
            ro.close()
        if not bad:
            print("  ✅ 没有悬空/错挂/软删分组引用，无需修复")
            continue
        total_found += len(bad)
        print(f"  发现 {len(bad)} 条对话的分组引用有问题：")
        for s in bad:
            sp = spaces.get(s["space_id"])
            why = ("分组不存在" if sp is None
                   else "分组属于其他账号" if sp.get("user_id") != s.get("user_id")
                   else "分组已软删")
            print(f"   {s['id'][:8]}…  {clip(str(s.get('title') or ''), 30)}  [{why}]")
        if dry_run:
            print("  [dry-run] 未做任何改动")
            continue
        if not assume_yes and not ask_yes_no(
                f"\n  确认修复 {ep.label} 的 {len(bad)} 条对话？(y/N): "):
            print("  已取消，未做任何改动")
            _STATE["cancelled"] = True
            return False

        # 目录加序号循环且 exist_ok=False：同一秒重复执行也不覆盖上一份快照
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        base_root = (Path(backup_root) if backup_root else ep.backup_dir) / "repair_spaces"
        root = base_root / f"{ts}_{name}"
        seq = 2
        try:
            while True:
                try:
                    root.mkdir(parents=True, exist_ok=False)
                    break
                except FileExistsError:
                    root = base_root / f"{ts}_{name}_{seq}"
                    seq += 1
        except OSError as e:
            print(f"  ❌ 无法创建备份目录：{e}，未做任何改动")
            had_error = True
            continue
        if not snapshot_db(ep.db, root / "snapshot.db"):
            print("  ❌ 整库快照失败，未做任何改动")
            try:
                _atomic_write_text(root / "changes.json", json.dumps(
                    {"edition": name, "status": "failed", "error": "snapshot_failed",
                     "changes": []}, ensure_ascii=False, indent=2))
            except OSError as e:
                print(f"  ⚠️  快照失败日志 changes.json 写入失败（忽略，继续）：{e}")
            had_error = True
            continue
        # 立即写可回滚 meta.json（kind=repair_spaces），即使后续写库中途崩掉也能回滚
        tag = root.name
        meta = {"version": 1, "kind": "repair_spaces", "tag": tag, "edition": name,
                "created_at": datetime.now().isoformat(), "snapshot": "snapshot.db",
                "fixed_count": 0}
        # K17 / S-C#5(a)：首次写 meta 在写库 try 之外，必须单独捕获 OSError：
        # 写失败时尚未写库，清理本次未生效快照（清不掉则留快照告警），记 had_error 后继续下一版本，
        # 绝不异常逃逸中断 both 模式下后续版本的检查与汇总。
        try:
            _write_meta(root, meta)
        except OSError as e:
            print(f"  ❌ 无法写入备份 meta.json（{type(e).__name__}: {e}），未做任何数据库改动")
            had_error = True
            try:
                shutil.rmtree(str(root))
            except OSError as ce:
                print(f"  ⚠️  未生效快照目录清理失败（保留供检查）：{root}（{ce}）")
            continue
        created_tags.append(tag)
        # 写库前就把备份标签打到终端：即使后续发生未预期异常中断，用户手里也有快照标签可回滚
        print(f"  📦 修复前快照已保存，备份标签：{tag}（可用 --rollback {tag} 回滚）")

        oconn = None
        conn = None
        changes = []
        committed = False
        err_msg = None
        post_err = None
        ckpt_ok = True
        left = 0
        # ① 提交前写库 + commit：只有这一段失败才回滚事务（此时一定未生效）
        try:
            oconn = connect_ro(resolve_edition(other[name]).db)
            conn = connect_rw(ep.db)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            idx_by_uid = {}   # 不同会话归属不同账号，按账号缓存 SpaceIndex
            for s in bad:
                sid, uid, old = s["id"], s["user_id"], s["space_id"]
                lsp = spaces.get(old)
                src_space, src_folders = None, []
                if lsp is not None and lsp.get("user_id") == uid:
                    src_space = lsp
                    src_folders = _read_space_folders(conn, old)
                elif lsp is None and oconn is not None:
                    _cand_sp = _read_space_row(oconn, old)
                    if _cand_sp is not None and _cand_sp.get("user_id") == uid:
                        # 同账号跨版本：来源属主一致，可信
                        src_space = _cand_sp
                        src_folders = _read_space_folders(oconn, old)
                    elif _cand_sp is not None:
                        # 属主不同（评审 K07 / S-A#7）：正常跨版本换账号迁移属主确实会不同，
                        # 不能一刀切禁止；但必须验证来源可信——分组已知目录路径与会话 cwd
                        # 有目录相关性（相同或父子包含）才认定是随迁移携带的源分组，否则
                        # 忽略他人分组名称与目录，只按 cwd 匹配本人组或置空。
                        _cand_folders = _read_space_folders(oconn, old)
                        _cwd_k = _norm_fs_path(s.get("cwd"))
                        _cand_keys = {
                            _norm_fs_path(p)
                            for p in ([_cand_sp.get("primary_folder_path"), _cand_sp.get("create_folder_path")]
                                      + [f.get("path") for f in _cand_folders])
                            if _norm_fs_path(p)
                        }
                        def _related(k):
                            return bool(_cwd_k and k) and (
                                k == _cwd_k or k.startswith(_cwd_k + "/") or _cwd_k.startswith(k + "/"))
                        if any(_related(k) for k in _cand_keys):
                            src_space = _cand_sp
                            src_folders = _cand_folders
                        else:
                            print(f"  ⚠️  {sid[:8]}… 在另一版本匹配到的同 id 分组属于其他账号且目录与当前会话无关，"
                                  "已忽略其分组名称与目录，仅按会话路径匹配本人分组或置空")
                idx = idx_by_uid.get(uid)
                if idx is None:
                    idx = SpaceIndex(conn, uid)
                    idx_by_uid[uid] = idx
                paths = [s.get("cwd")]
                if src_space:
                    paths += [src_space.get("primary_folder_path"), src_space.get("create_folder_path")]
                    paths += [f.get("path") for f in src_folders]
                match = idx.find_by_paths(paths, (src_space or {}).get("name"))
                if match:
                    final, action = match["id"], "reused"
                    _bump_space_activity(conn, match, _to_int(s.get("last_activity_at")))
                    sp_name = match.get("name")
                elif src_space:
                    final, row, folders = _copy_space_row(conn, src_space, src_folders, uid, index=idx)
                    action = "copied"
                    _bump_space_activity(conn, row, _to_int(s.get("last_activity_at")))
                    sp_name = row.get("name")
                else:
                    final, action, sp_name = None, "cleared", None
                conn.execute("UPDATE sessions SET space_id = ? WHERE id = ?", (final, sid))
                changes.append({"session_id": sid, "title": s.get("title"),
                                "old_space_id": old, "new_space_id": final,
                                "action": action, "space_name": sp_name})
            conn.commit()
            committed = True
        except (sqlite3.Error, RuntimeError, OSError) as e:
            err_msg = f"{type(e).__name__}: {e}"
            try:
                if conn is not None and not committed:
                    conn.rollback()
            except sqlite3.Error:
                pass
        finally:
            if oconn is not None:
                try:
                    oconn.close()
                except sqlite3.Error:
                    pass
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

        # ② commit 成功后的收尾（checkpoint、只读复核、写 meta）：失败绝不能说「已回滚」，
        #    也绝不能用 rollback() 假装撤销，meta.fixed_count 如实写已提交条数（N11）。
        if committed:
            meta["fixed_count"] = len(changes)
            try:
                _write_meta(root, meta)
            except OSError as e:
                post_err = f"更新 meta 失败（修改已提交生效）：{type(e).__name__}: {e}"
            try:
                _cc = connect_rw(ep.db)
                try:
                    ck_row = _cc.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if ck_row and len(ck_row) > 0 and ck_row[0] not in (0, -1):
                        ckpt_ok = False
                finally:
                    _cc.close()
            except sqlite3.Error as e:
                ckpt_ok = False
                post_err = post_err or f"提交后 checkpoint 异常：{type(e).__name__}: {e}"
            ro2 = None
            try:
                ro2 = connect_ro(ep.db)
                if ro2 is not None:
                    left = ro2.execute(
                        "SELECT COUNT(*) FROM sessions s LEFT JOIN spaces sp ON s.space_id = sp.id "
                        f"WHERE s.space_id IS NOT NULL AND (s.deleted_at IS NULL OR s.deleted_at = -1) "
                        "AND (sp.id IS NULL OR sp.user_id IS NULL OR sp.user_id != s.user_id "
                        "     OR (sp.deleted_at IS NOT NULL AND sp.deleted_at != -1))"
                    ).fetchone()[0]
                else:
                    left = -1
            except sqlite3.Error as e:
                left = -1
                post_err = post_err or f"提交后复核查询异常：{type(e).__name__}: {e}"
            finally:
                if ro2 is not None:
                    ro2.close()
            if left != 0 or not ckpt_ok:
                post_err = post_err or f"提交后复核未通过（剩余无效引用 {left}，checkpoint_ok={ckpt_ok}）"

        # 变更日志如实反映「是否已提交」：未提交回滚的 changes 写空列表，不误导排查。
        # 写 changes.json 本身也必须在保护内：若提交后写盘 OSError 逃逸，会丢失
        # 「已提交生效 / 回滚 tag」提示（复核问题 4）。
        try:
            _atomic_write_text(root / "changes.json", json.dumps(
                {"edition": name, "tag": tag,
                 "created_at": datetime.now().isoformat(),
                 "status": ("ok" if (committed and not err_msg and post_err is None
                                     and left == 0 and ckpt_ok) else "failed"),
                 "committed": bool(committed),
                 "rolled_back": bool(not committed),
                 "error": err_msg or post_err,
                 "changes": changes if committed else []}, ensure_ascii=False, indent=2))
        except OSError as e:
            if committed:
                post_err = post_err or f"写 changes.json 失败（修改已提交生效）：{type(e).__name__}: {e}"
            else:
                print(f"  ⚠️  写 changes.json 失败（{e}）；事务已回滚未生效，快照标签：{tag}")

        if not committed:
            print(f"  ❌ 写库失败，未提交事务已回滚（{err_msg}），数据库未发生变更；快照保留：{tag}")
            had_error = True
            continue
        if post_err:
            had_error = True
            print(f"  ❌ 数据库修改已提交生效（{len(changes)} 条），但收尾校验/元数据步骤异常：{post_err}")
            print(f"     注意：修改并未回滚！如需撤销请执行：--rollback {tag}（快照位于 {root}）")
            total_fixed += len(changes)
            continue
        # commit 成功后才打印每条 ✅
        for ch in changes:
            desc = {"reused": f"改挂到已有分组「{ch.get('space_name') or ''}」",
                    "copied": f"复活/复制分组「{ch.get('space_name') or ''}」",
                    "cleared": "置空（落在未分组）"}[ch["action"]]
            print(f"  ✅ {ch['session_id'][:8]}… {clip(str(ch.get('title') or ''), 24)} → {desc}")
        total_fixed += len(changes)
        if left != 0 or not ckpt_ok:
            had_error = True
            print(f"  ❌ 修复后复核未通过（剩余无效引用 {left} 条，checkpoint_ok={ckpt_ok}）")
        else:
            print("  ✅ 验证通过：已无人引用的悬空/软删/他人分组引用")
            print(f"  📦 快照与变更日志: {root}")
            print(f"  回滚: python3 scripts/migrate_session.py --rollback {tag}")

    print()
    # had_error 优先于 dry_run 汇总：任一版本检查/修复失败都不能返回成功（评审 N12）
    if had_error:
        snap_tip = (f"已创建的备份快照标签：{', '.join(created_tags)}（可用 --rollback 回滚）"
                    if created_tags else "本次未创建任何备份快照（未进入修复写入阶段或快照未建立）")
        print(f"❌ 分组引用修复未全部完成：发现 {total_found} 条，已处理 {total_fixed} 条；"
              f"详见上方 ❌/⚠️ 说明（{snap_tip}）")
        return False
    if dry_run and total_found:
        print(f"🔎 共发现 {total_found} 条对话的分组引用待修复（dry-run 未做任何改动）；"
              "去掉 --dry-run 执行修复")
        return True
    elif total_fixed:
        print(f"✅ 共修复 {total_fixed} 条对话的分组引用；"
              "重新打开客户端即可在分组/最近里看到它们")
        return True
    else:
        print("✅ 没有需要修复的对话")
        return True


def _check_db_file_valid(db_file: Path, required_sid=None) -> tuple:
    """校验数据库文件有效且含 sessions 表（只读 quick_check；finally 确保关闭连接）"""
    try:
        if not db_file.exists() or db_file.stat().st_size == 0:
            return False, "文件不存在或为空"
    except OSError as e:
        return False, str(e)
    conn = None
    try:
        # 被校验的都是独立快照/临时副本（不依赖外部热 WAL），immutable=1 保证只读
        # 且不生成 -shm/-wal 边车文件，杜绝正式目录残留临时边车（复核问题 1）。
        conn = sqlite3.connect(db_file.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        row = conn.execute("PRAGMA quick_check").fetchone()
        if not row or row[0] != "ok":
            return False, f"PRAGMA quick_check 返回 {row!r}"
        has_sess = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone()
        if not has_sess:
            return False, "数据库中没有 sessions 表（不是有效的 WorkBuddy 库快照）"
        if required_sid is not None and not conn.execute(
                "SELECT 1 FROM sessions WHERE id = ?", (required_sid,)).fetchone():
            return False, "快照缺少待恢复的源会话"
        return True, "ok"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _rollback_repair(bp: Path, meta: dict, assume_yes=False) -> bool:
    """回滚一次 --repair-spaces（用修复前的整库快照原子还原该版本 DB）

    中断安全顺序（评审 K03 / S-A#3）：
      1. 覆盖前先只读校验 snapshot.db（immutable=1 不产生边车），无效直接拒绝；
      2. 为当前库创建【唯一递增命名】保护快照 prefull_rollback[_N].db（绝不覆盖上次保护快照）；
      3. 先把快照复制到目标同目录临时文件并校验；
      4. 【关键】移动边车之前先对当前正式库执行 wal_checkpoint(TRUNCATE)（busy 则拒绝回滚），
         把所有已提交 WAL 数据落盘进正式主库：此后即使在移走边车与 os.replace 之间发生
         强杀/断电（不经 except），正式库主文件本身也已包含全部已提交数据，绝不丢 WAL；
      5. 边车移到带 PID 的唯一名（启动时先恢复上次可能遗留的未归位边车），异常捕获覆盖
         BaseException（含 KeyboardInterrupt/SystemExit）把边车移回原位；仅 replace 成功后删旧边车。
    """
    name = meta.get("edition")
    if name not in ("domestic", "intl"):
        print("❌ 修复备份 meta 缺少有效的 edition 字段，无法回滚")
        sys.exit(1)
    ep = resolve_edition(name)
    snap = bp / "snapshot.db"
    print("=" * 70)
    print("分组引用修复回滚")
    print("=" * 70)
    print(f"  备份标签: {bp.name}   版本: {ep.label}")
    print("  ⚠️  会用修复前的整库快照还原该版本 workbuddy.db："
          "修复之后产生的其他新数据会一并丢失（当前库会先自动另存保护快照）。")

    ok_snap, why_snap = _check_db_file_valid(snap)
    if not ok_snap:
        print(f"❌ 快照文件无效（{why_snap}）：{snap}")
        print("   已拒绝回滚，当前正式数据库未做任何改动。")
        sys.exit(1)
    if not assume_yes and not ask_yes_no("  确认回滚？(y/N): "):
        print("已取消")
        _STATE["cancelled"] = True
        return False

    if not _restore_db_snapshot(bp, snap, ep, "prefull_rollback"):
        return False
    print(f"✅ 已把 {ep.label} 数据库还原到修复前快照")
    return True


def _restore_db_snapshot(bp, snap, ep, pre_name):
    """调用者已校验快照。保护当前库并在同一文件系统原子替换，两版边车分开管理。"""
    side_prefix = f"rollback-{ep.name}-sidecar" if pre_name != "prefull_rollback" else "rollback-repair-sidecar"
    for suffix in ("-wal", "-shm"):
        live_side = Path(str(ep.db) + suffix)
        for leftover in bp.glob(f"{side_prefix}*{suffix}"):
            try:
                if leftover.exists() and not live_side.exists():
                    shutil.move(str(leftover), str(live_side))
                    print(f"  🔧 已把上次中断遗留的 {leftover.name} 移回原位")
            except OSError as e:
                print(f"  ⚠️  上次遗留边车移回失败（{e}），请检查 {bp}")

    # 给当前正式库建【唯一命名】保护快照（不删除/覆盖任何旧保护快照）
    pre_snap = None
    if ep.db.exists():
        pre_snap = _unique_prefull_path(bp, pre_name)
        if not snapshot_db(ep.db, pre_snap):
            print(f"❌ 无法为当前 {ep.label} 正式库创建保护快照，已中止回滚（正式库未改动）。")
            return False
        ok_pre, why_pre = _check_db_file_valid(pre_snap)
        if not ok_pre:
            print(f"❌ 当前库保护快照校验失败（{why_pre}），已中止回滚（正式库未改动）。")
            return False
        print(f"  ✅ 当前库保护快照已保存：{pre_snap.name}")

    tmp_db = ep.db.parent / (ep.db.name + f".restore-tmp-{os.getpid()}")
    sidecars_moved = []
    _side_tag = f"{os.getpid()}-{datetime.now().strftime('%H%M%S%f')}"

    def _restore_sidecars():
        bad_back = []
        for tmp_side, orig_side in reversed(sidecars_moved):
            if not tmp_side.exists():
                continue
            try:
                # 若目标位置已有同名文件（罕见），不覆盖已有数据
                if orig_side.exists():
                    shutil.move(str(tmp_side), str(bp / (orig_side.name + f".orphan-{_side_tag}")))
                else:
                    shutil.move(str(tmp_side), str(orig_side))
            except OSError as be:
                bad_back.append(f"{orig_side.name}：{be}")
        sidecars_moved.clear()
        return bad_back

    replace_ok = False
    try:
        for tmp_side_path in (tmp_db, Path(str(tmp_db) + "-wal"), Path(str(tmp_db) + "-shm")):
            if tmp_side_path.exists():
                tmp_side_path.unlink()
        shutil.copy2(str(snap), str(tmp_db))
        ok_tmp, why_tmp = _check_db_file_valid(tmp_db)
        if not ok_tmp:
            raise RuntimeError(f"临时还原库校验失败：{why_tmp}")

        # 【核心】先把当前正式库已提交的 WAL checkpoint 落盘进主文件！
        # busy（客户端持锁）时绝不继续移边车，直接中止回滚，保证主库独立完整。
        if ep.db.exists():
            _ck_conn = connect_rw(ep.db)
            try:
                _ck_row = _ck_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if _ck_row and int(_ck_row[0] or 0) != 0:
                    raise RuntimeError("当前库 WAL checkpoint 被占用（busy），请先关闭客户端再回滚")
            finally:
                _ck_conn.close()

        # checkpoint 后 WAL 已为空（0 字节），移走边车仅防新库重放旧日志：
        # 即便在下一步前被强杀/断电，正式库主文件也已包含全部已提交数据。
        for suffix in ("-wal", "-shm"):
            side_src = Path(str(ep.db) + suffix)
            if not side_src.exists():
                continue
            side_tmp = bp / f"{side_prefix}-{_side_tag}{suffix}"
            shutil.move(str(side_src), str(side_tmp))
            sidecars_moved.append((side_tmp, side_src))
        os.replace(str(tmp_db), str(ep.db))
        replace_ok = True
    except BaseException as e:
        bad_back = _restore_sidecars()
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            print(f"\n⚠️  回滚被中断（{type(e).__name__}）：正在恢复原库边车状态…")
            raise
        print(f"❌ 还原快照失败：{type(e).__name__}: {e}")
        if bad_back:
            print("   ⚠️  部分边车未能移回原位（已尝试保留到备份目录）：")
            for fb in bad_back:
                print(f"      · {fb}")
            if pre_snap is not None:
                print(f"   当前库保护快照：{pre_snap}")
        else:
            print("   原库状态已恢复完整（未替换主文件或边车已归位）。")
        return False
    finally:
        for leftover in (tmp_db, Path(str(tmp_db) + "-wal"), Path(str(tmp_db) + "-shm")):
            try:
                if leftover.exists():
                    leftover.unlink()
            except OSError:
                pass
        if replace_ok:
            # 替换成功后才删除已移走的旧 -wal/-shm（它们属于旧库，绝不能重放到新快照上）
            for side_tmp, _orig in sidecars_moved:
                try:
                    if side_tmp.exists():
                        side_tmp.unlink()
                except OSError as e:
                    print(f"  ⚠️  旧边车备份文件清理失败（在备份目录内，不影响新库）：{side_tmp}（{e}）")
            sidecars_moved.clear()

    ro = None
    try:
        # 刚替换的独立主库不依赖 WAL，复核时也不重建边车。
        ro = sqlite3.connect(ep.db.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        ro.execute("SELECT COUNT(*) FROM sessions").fetchone()
    except (RuntimeError, sqlite3.Error) as e:
        print(f"❌ 还原后复核失败：{e}；可从保护快照恢复：{pre_snap}")
        return False
    finally:
        if ro is not None:
            ro.close()
    return True


# ---------------------------------------------------------------- 迁移执行


def do_migrate(src_ep, dst_ep, sid, mode="move", on_conflict="ask",
               dry_run=False, assume_yes=False, target_uid=None, backup_root=None):
    """执行单对话迁移"""
    src_row = fetch_session_row(src_ep, sid)
    if not src_row:
        print(f"❌ 源版本（{src_ep.label}）中找不到对话: {sid}")
        sys.exit(1)
    sid = src_row["id"]
    if not _is_safe_id_component(sid):
        print(f"❌ 源会话 id 含非法路径成分，拒绝迁移：{sid!r}")
        sys.exit(1)

    if src_ep.name == dst_ep.name and src_ep.db == dst_ep.db:
        return _migrate_intra(src_ep, src_row, target_uid, dry_run, assume_yes, mode,
                              backup_root=backup_root)

    return _migrate_cross(src_ep, dst_ep, src_row, mode, on_conflict,
                          dry_run, assume_yes, target_uid, backup_root)


def _migrate_intra(ep, src_row, target_uid, dry_run, assume_yes, mode="move",
                   backup_root=None):
    """同版本迁移，三种语义：

    1) copy（--mode copy）：无论源属于哪个账号，都克隆出一条新对话，源保持不动
    2) move + 源属其他账号：改 sessions.user_id 完成归属转移（源账号看不到该对话）
    3) move + 源已属目标账号：没有归属可改，退化为同版本克隆

    以前 mode 参数收下却没用：跨账号 + copy 时走的是 UPDATE（归属转移），
    源账号会失去这条对话，与帮助文本「copy=保留源」直接矛盾。
    """
    if not target_uid:
        target_uid, how = get_current_uid(ep)
        if target_uid:
            print(f"  目标账号: {target_uid[:12]}…（来源: {_uid_src_text(how)}）")
            # 同版本路径以前完全没接这个告警：靠 DB 反推出的 uid 会静默当作目标账号
            _warn_weak_target_uid(how)
    if not target_uid:
        print("❌ 无法确定目标 user_id，请加 --target-uid 指定")
        if dry_run:
            # dry-run 也必须有目标账号：走 copy 还是 clone、写到哪个 uid 全由它决定，
            # 拿它当占位符"预览"出来的计划是假的，不如直接说清楚
            print("   （dry-run 同样需要目标账号：它决定 copy / clone 语义与写入的 uid）")
        sys.exit(1)

    sid = src_row["id"]
    old_uid = src_row.get("user_id", "")
    print("=" * 70)
    print(f"同版本迁移（{ep.label}）")
    print("=" * 70)
    print(f"\n  对话: {str(src_row.get('title'))[:50]}")
    print(f"  {old_uid[:12]}… → {target_uid[:12]}…")
    if mode == "copy":
        # copy 的核心承诺是"源不动"：跨账号时也一样，克隆到目标账号而不是改归属
        print("\n  ℹ️  --mode copy：保留源对话，改为克隆一份归属到目标账号")
        return _clone_intra(ep, src_row, target_uid, dry_run, assume_yes,
                                backup_root=backup_root)
    if old_uid == target_uid:
        # 归属无需变更：真正的诉求是复制一份，交给克隆逻辑处理
        print("\n  ℹ️  该对话已属于当前账号，无归属可改 → 按「同版本复制」处理")
        return _clone_intra(ep, src_row, target_uid, dry_run, assume_yes,
                                backup_root=backup_root)
    if dry_run:
        print("\n  [dry-run] UPDATE sessions SET user_id=? WHERE id=?")
        return
    if not assume_yes and not ask_yes_no("\n确认迁移？(y/N): "):
        print("已取消")
        _STATE["cancelled"] = True
        return

    # 同版本迁移同样必须备份，否则改完 user_id 无法回滚
    # kind 一次写定：建完再改的话，两次写之间中断会让回滚走通用分支，
    # 同库场景下反而把还没动过的原对话行删掉
    bp = create_backup(
        ep, ep, src_row, None, sid, "intra", backup_root,
        kind="session_intra",
        extra_meta={"source_user_id": old_uid, "target_user_id": target_uid},
    )
    # 这里以前会把 meta.json 读回来塞进 meta 变量，但后面一次都没用过：
    # 多一个无关的崩溃点（meta 半截损坏时反而把正常的同版本迁移带崩），删掉
    print(f"  📦 备份: {bp.name}")

    conn = connect_rw(ep.db)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        cur = conn.execute("UPDATE sessions SET user_id = ? WHERE id = ?", (target_uid, sid))
        # UPDATE 的命中行数必须核对：命中 0 行时 commit 一样「成功」，
        # 只靠事后 COUNT 会把「其实没改到」和「本来就等于目标值」混为一谈。
        updated = cur.rowcount
        if updated != 1:
            conn.rollback()
            raise RuntimeError(
                f"UPDATE 预期改动 1 行，实际改动 {updated} 行"
                f"（对话 {sid} 可能已被删除或被并发修改），已回滚、未做任何改动"
            )
        # 同版本跨账号归属转移也要把分组改挂到目标账号名下（否则会话归 B、分组仍归 A）
        if src_row.get("space_id") and "space_id" in table_columns(conn, "sessions"):
            meta = json.loads((bp / "meta.json").read_text(encoding="utf-8"))
            conn.execute("SAVEPOINT space_remap")
            try:
                final_space = _remap_space_for_migrate(
                    conn, ep, src_row, target_uid, bp, meta)
                conn.execute("UPDATE sessions SET space_id = ? WHERE id = ?",
                             (final_space, sid))
                conn.execute("RELEASE space_remap")
            except sqlite3.Error as e:
                try:
                    conn.execute("ROLLBACK TO space_remap")
                    conn.execute("RELEASE space_remap")
                except sqlite3.Error:
                    pass
                conn.execute("UPDATE sessions SET space_id = NULL WHERE id = ?", (sid,))
                meta["space_remap"] = {"action": "cleared",
                                       "original": src_row.get("space_id"),
                                       "final": None, "error": str(e)}
                print(f"  ⚠️  分组重映射失败（{e}）：space_id 置空，落在目标账号未分组")
            _write_meta(bp, meta)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        n = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE id = ? AND user_id = ?", (sid, target_uid)
        ).fetchone()[0]
    finally:
        conn.close()
    print()
    if not _report_verify("完成（user_id 已改到目标账号）", n):
        # 这一支理论上不可达（commit 前已用 rowcount 拦过）。真发生时 UPDATE
        # 已经提交，说「已中止」与事实不符；改成给回滚标签，别让用户无路可走。
        print(f"  ⚠️  验证未通过，但 UPDATE 已提交；请执行回滚：")
        print(f"     python3 scripts/migrate_session.py --rollback {bp.name}")
        # 必须非零退出：do_migrate 的调用方不接收返回值，return 会被丢掉，
        # 自动化就会把「验证未通过、请回滚」当成成功
        sys.exit(1)
    print(f"  回滚: python3 scripts/migrate_session.py --rollback {bp.name}")


def _session_id_field_re(sid: str):
    """匹配正文里 `"sessionId":"<sid>"` 这个字段（容忍冒号/引号两侧空白）

    _rewrite_session_id() 与 _contains_old_session_id() **必须共用这一个正则**：
    以前改写用的是 `\\s*` 容忍空格，残留校验用的是字面量 `"sessionId":"<sid>"`，
    于是写成 `"sessionId": "<sid>"` 时「改写得到、校验查不出」—— 残留校验会漏报。
    """
    return re.compile(r'("sessionId"\s*:\s*")' + re.escape(sid) + r'(")')


def _rewrite_session_id(path: Path, old_sid: str, new_sid: str):
    """把正文 jsonl 里内嵌的 sessionId 换成新 id

    只替换 "sessionId":"<old>" 这种字段值：会话正文（text）里同样会出现这个 id 串
    （日志、路径、引用等），整行 replace 会把用户可见的消息内容一起改坏。

    ⚠️ 读写两端都用 `errors="surrogateescape"`：正文里可能夹杂非 UTF-8 字节
    （二进制转义、被截断的多字节字符）。用 `errors="replace"` 读会把它们变成
    U+FFFD，再写回磁盘就是**静默篡改用户数据**，而且不可逆。surrogateescape
    能把读到的字节原样带回去写。

    逐行流式处理，避免把几 MB 的正文整个读进内存。
    """
    pat = _session_id_field_re(old_sid)
    tmp = path.with_name(path.name + ".tmp")
    try:
        # newline="" 保证 \r\n 原样保留，不被通用换行模式改写
        with open(path, encoding="utf-8", errors="surrogateescape", newline="") as fin, \
                open(tmp, "w", encoding="utf-8", errors="surrogateescape", newline="") as fout:
            for line in fin:
                fout.write(pat.sub(lambda m: m.group(1) + new_sid + m.group(2), line))
        tmp.replace(path)
    except Exception:
        # 失败时清掉 .tmp，否则下次复制会撞上一个残缺文件
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _contains_old_session_id(path: Path, old_sid: str) -> bool:
    """流式判断文件里是否还残留 `"sessionId":"<old>"` 字段

    只认字段形态：消息正文里引用到的旧 id 是有意保留的，不能被算成残留。
    逐行扫描，避免把整份正文读进内存。

    用与改写同一套正则（容忍 `"sessionId": "<old>"` 这种带空格的写法），
    否则改写得到的写法校验查不出 → 漏报。
    """
    pat = _session_id_field_re(old_sid)
    try:
        # 与 _rewrite_session_id 同一套 errors：非 UTF-8 字节不该在这里被替换掉
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                if pat.search(line):
                    return True
    except OSError:
        return False
    return False


def _clone_title(old_title: str) -> str:
    """克隆副本的标题：每次克隆都再追加一个「（副本）」

    只判断"是否已以（副本）结尾"会不够：克隆副本时不再加标记，
    客户端里就会出现两条同名「xxx（副本）」，分不清哪份是哪份。
    """
    return f"{old_title}（副本）" if old_title else "（副本）"


def _rewrite_tree_ids(path: Path, old_sid: str, new_sid: str):
    """改写一处正文产物里的 sessionId（文件自身，以及目录内的文件）

    顶层按扩展名过滤，tool-results/ 这类目录则递归处理内部文件——
    只改顶层的话，目录里内嵌的旧 id 会残留。
    """
    if path.is_file():
        if path.suffix in (".jsonl", ".json", ".ndjson", ".txt"):
            _rewrite_session_id(path, old_sid, new_sid)
        return
    if path.is_dir():
        for inner in path.rglob("*"):
            if inner.is_file() and inner.suffix in (".jsonl", ".json", ".ndjson", ".txt"):
                _rewrite_session_id(inner, old_sid, new_sid)


def _clone_intra(ep, src_row, target_uid, dry_run, assume_yes, backup_root=None):
    """同版本内克隆一条对话：新 id + 复制正文（改写 sessionId）+ 任务数据 + 工具结果"""
    sid = src_row["id"]
    new_sid = str(uuid.uuid4())
    old_title = (src_row.get("custom_title") or src_row.get("title") or "").strip()
    new_title = _clone_title(old_title)

    src_info = collect_info(ep, src_row, deep=True)

    print(f"\n  模式:      复制（同版本内克隆出新对话）")
    print(f"  新对话 id: {new_sid}")
    print(f"  新标题:    {new_title or '(无标题)'}")
    print()
    print("  【源对话】")
    print(render_single(src_info))

    if dry_run:
        print("\n  [dry-run] 将执行：")
        print(f"   1. INSERT sessions / session_usage（新 id {new_sid[:8]}…）")
        print(f"   2. 复制 {len(src_info.files)} 项正文，"
              f"共 {fmt_size(src_info.file_size)}（文件名换成新 id，正文内 sessionId 一并改写）")
        if src_info.has_tasks:
            print("   3. 复制任务数据")
        return

    if not assume_yes and not ask_yes_no(f"\n确认在{ep.label}内复制出一份？(y/N): "):
        print("已取消")
        _STATE["cancelled"] = True
        return

    # 备份仍以源 id 为准；kind=session_clone 让回滚只删克隆产物、不动原始对话
    bp = create_backup(
        ep, ep, src_row, None, sid, "copy", backup_root,
        kind="session_clone",
        extra_meta={
            "new_session_id": new_sid,
            "source_user_id": src_row.get("user_id", ""),
            "target_user_id": target_uid,
            "cloned_tasks": False,
            "copied_to": [],   # 回滚按此列表删除克隆产物
        },
    )
    meta = json.loads((bp / "meta.json").read_text(encoding="utf-8"))
    print(f"\n  📦 备份: {bp.name}")

    conn = connect_rw(ep.db)
    committed_dst = False
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        cols = table_columns(conn, "sessions")
        row = dict(src_row)
        row["id"] = new_sid
        row["user_id"] = target_uid
        # 标题打上副本标记，避免两条同名对话分不清
        if "custom_title" in cols:
            row["custom_title"] = new_title
        elif "title" in cols:
            row["title"] = new_title
        ks = [k for k in row if k in cols]
        conn.execute(
            f"INSERT INTO sessions ({','.join(ks)}) VALUES ({','.join('?' * len(ks))})",
            [row[k] for k in ks],
        )
        # 克隆副本归属目标账号：space_id 也重映射到目标名下分组（不继承源账号分组）
        if src_row.get("space_id") and "space_id" in cols:
            conn.execute("SAVEPOINT space_remap")
            try:
                final_space = _remap_space_for_migrate(
                    conn, ep, src_row, target_uid, bp, meta)
                conn.execute("UPDATE sessions SET space_id = ? WHERE id = ?",
                             (final_space, new_sid))
                conn.execute("RELEASE space_remap")
            except sqlite3.Error as e:
                try:
                    conn.execute("ROLLBACK TO space_remap")
                    conn.execute("RELEASE space_remap")
                except sqlite3.Error:
                    pass
                conn.execute("UPDATE sessions SET space_id = NULL WHERE id = ?", (new_sid,))
                meta["space_remap"] = {"action": "cleared",
                                       "original": src_row.get("space_id"),
                                       "final": None, "error": str(e)}
                print(f"  ⚠️  副本分组重映射失败（{e}）：space_id 置空")
            _write_meta(bp, meta)

        if _has_usage_table(conn):
            cur = conn.execute("SELECT * FROM session_usage WHERE session_id = ?", (sid,))
            u = cur.fetchone()
            if u:
                ucols = [d[0] for d in cur.description]
                urow = dict(zip(ucols, u))
                urow["session_id"] = new_sid
                ks2 = [k for k in urow if k in ucols]
                if ks2:
                    conn.execute(
                        f"INSERT OR REPLACE INTO session_usage ({','.join(ks2)}) "
                        f"VALUES ({','.join('?' * len(ks2))})",
                        [urow[k] for k in ks2],
                    )
        else:
            print("  ℹ️  当前库没有 session_usage 表，跳过克隆用量记录")
        conn.commit()
        committed_dst = True
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        n = conn.execute("SELECT COUNT(*) FROM sessions WHERE id = ?", (new_sid,)).fetchone()[0]
    except Exception:
        if not committed_dst:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            shutil.rmtree(str(bp), ignore_errors=True)
            global _LAST_CREATED_BP
            if _LAST_CREATED_BP == bp.name:
                _LAST_CREATED_BP = ""
        raise
    finally:
        conn.close()
    print()
    if not _report_verify("新 session 行已写入", n):
        # 与 _migrate_intra 同范式：commit 已执行，不能说「已中止」，
        # 必须给出备份标签；返回值没人消费，直接非零退出
        print("  ⚠️  验证未通过，但 INSERT 已提交；请执行回滚：")
        print(f"     python3 scripts/migrate_session.py --rollback {bp.name}")
        sys.exit(1)

    # 正文文件：文件名换成新 id；jsonl 内部的 sessionId 也要跟着换
    print("\n📄 复制对话正文...")
    for f in src_info.files:
        if not f.exists():
            continue
        target = f.parent / f.name.replace(sid, new_sid)
        if not safe_copy(f, target):
            raise RuntimeError("复制对话正文失败，已中止（请执行回滚）")
        # 先登记再改写：反过来做的话，改写失败会留下磁盘上有文件、
        # meta 里却没记录 → 回滚删不掉，成为孤儿文件（C8）
        meta["copied_to"].append(str(target))
        _write_meta(bp, meta)
        # .jsonl 是正文；.meta.json / .file-rollback.ndjson 也可能内嵌 sessionId，
        # tool-results/ 目录内部文件同样处理（S2）
        # OSError（只读/被占用/磁盘满）必须转成 RuntimeError：此刻新 id 的库行
        # 已经 commit 了，裸 OSError 会绕过顶层的人话提示，用户看到完整 traceback
        # 却不知道要先回滚，磁盘上还留着半截副本。
        try:
            _rewrite_tree_ids(target, sid, new_sid)
        except OSError as e:
            raise RuntimeError(
                f"改写 {target.name} 里的 sessionId 失败：{e}\n"
                f"   副本的库行已经写入（新 id {new_sid}），请用 --rollback 回滚本次克隆"
            )
        mark = "目录" if target.is_dir() else "文件"
        print(f"  ✅ {target.name} [{mark}] ({fmt_size(path_size(target))})")

    # 校验：只查 "sessionId" 字段是否仍是旧值。
    # 用 `sid in 全文` 会误报——消息正文里引用旧 id 现在是有意保留的。
    # 逐行流式扫描（与 _rewrite_session_id 一致）：整份 read_text 会把几 MB 的
    # 正文和 tool-results 全读进内存。
    leftovers = []
    for rel in meta.get("copied_to", []):
        p = Path(rel)
        try:
            if p.is_file():
                if _contains_old_session_id(p, sid):
                    leftovers.append(p.name)
            elif p.is_dir():
                for inner in p.rglob("*"):
                    if inner.is_file() and _contains_old_session_id(inner, sid):
                        leftovers.append(inner.name)
        except Exception:
            pass
    if leftovers:
        print(f"  ⚠️  以下文件的 sessionId 字段仍是旧值，请人工确认：{', '.join(leftovers)}")

    src_tasks = _safe_task_path(ep.tasks_dir, sid)
    if src_tasks.exists():
        dst_tasks = _safe_task_path(ep.tasks_dir, new_sid)
        if dst_tasks.exists() and not remove_path(dst_tasks):
            raise RuntimeError(f"清理已存在的目标任务目录 {new_sid[:8]}… 失败（请执行回滚）")
        if copy_tree(src_tasks, dst_tasks):
            meta["cloned_tasks"] = True
            _write_meta(bp, meta)
            print("  ✅ 任务数据已复制")
        else:
            # 半截目录也要能回滚：先登记，回滚按 cloned_tasks 清理（S5）
            meta["cloned_tasks"] = True
            _write_meta(bp, meta)
            raise RuntimeError("复制任务数据失败（请执行回滚）")

    # 这里以前还有一次裸 write_text(meta.json)：内容与上面每次 _write_meta 写的完全
    # 相同，却绕过了原子写（写到一半中断就得到损坏的 meta）。删除即可，
    # 最后一次状态变更已经由 _write_meta 落盘。

    print("\n" + "=" * 70)
    print("✅ 同版本复制完成")
    print("=" * 70)
    print(f"\n  原标题: {clip(old_title or '(无标题)', 40)}")
    print(f"  新对话: {clip(new_title or '(无标题)', 40)}")
    print(f"  新 id:  {new_sid}")
    print(f"  备份:   {bp}")
    print(f"  回滚:   python3 scripts/migrate_session.py --rollback {bp.name}")
    print("\n  现在可以在客户端里看到这条副本（原对话保持不变）。")


def _migrate_cross(src_ep, dst_ep, src_row, mode, on_conflict,
                   dry_run, assume_yes, target_uid, backup_root):
    """跨版本迁移：源库读出 → 目标库插入 → 复制正文 → (move) 删除源"""
    sid = src_row["id"]

    # 目标 user_id
    if not target_uid:
        target_uid, how = get_current_uid(dst_ep)
        if target_uid:
            print(f"  目标账号: {target_uid[:12]}…"
                  f"（来源: {_uid_src_text(how)}）")
            _warn_weak_target_uid(how)
    if not target_uid:
        print("❌ 无法确定目标版本的 user_id，请用 --target-uid 指定")
        sys.exit(1)

    src_info = collect_info(src_ep, src_row, deep=True)
    dst_row = fetch_session_row(dst_ep, sid)
    dst_info = collect_info(dst_ep, dst_row, deep=True) if dst_row else None
    override_row = None   # 软冲突时被覆盖掉的目标记录（id 与源不同）

    print()
    print("=" * 70)
    print("单对话跨版本迁移")
    print("=" * 70)
    print(f"\n  方向: {src_ep.label} → {dst_ep.label}   模式: {mode}")
    print()
    print("  【源对话】")
    print(render_single(src_info))

    # 硬冲突：ID 相同
    # 注意：这里必须初始化为 None，否则「无冲突」时会被误判成"已确认覆盖"，
    # 从而跳过下面的执行前确认（默认 move 会删源，不加确认很危险）。
    decision = None
    if dst_info:
        if dry_run:
            # dry-run 只展示计划、不写盘，不能向用户提问：
            # 以前 ask_conflict 在 dry-run 判断之前，管道输入时 EOFError
            # 会被当成"已取消"，计划根本不打印。
            print(render_diff(src_info, dst_info, "id"))
        else:
            decision = ask_conflict(src_info, dst_info, "id", assume_yes, on_conflict)
            if decision == "cancel":
                print("\n已取消，未做任何改动")
                _STATE["cancelled"] = True
                return
            if decision == "skip":
                print("\n已跳过该对话")
                return
    else:
        # 软冲突：标题相同但 id 不同
        same_title = [
            r for r in list_sessions(dst_ep)
            if (r.get("custom_title") or r.get("title") or "").strip() == src_info.title
            and r.get("id") != sid and src_info.title
        ]
        if same_title:
            if len(same_title) > 1:
                # 只处理第一条，其余同名对话仍在客户端里继续重复，必须让用户知道
                print(f"\n  ⚠️  目标版本里共有 {len(same_title)} 条同名对话，"
                      f"本次只处理其中 1 条，剩余的仍需手动清理：")
                for r in same_title[1:]:
                    print(f"     {r.get('id')}  {str(r.get('custom_title') or r.get('title'))[:30]}")
            d_info = collect_info(dst_ep, same_title[0], deep=True)
            if dry_run:
                print(render_diff(src_info, d_info, "title"))
                override_row = same_title[0]   # 只为把"删除旧对话"这一步写进计划
            else:
                decision = ask_conflict(src_info, d_info, "title", assume_yes, on_conflict)
                if decision == "cancel":
                    print("\n已取消，未做任何改动")
                    _STATE["cancelled"] = True
                    return
                if decision == "skip":
                    print("\n已跳过该对话（源与目标均未改动）")
                    return
                # 覆盖：删掉目标那条旧记录，仍用「源的 id」写入。
                # 不能改用目标 id——否则 db 里的 id 与正文文件名对不上，客户端会读到空对话。
                override_row = same_title[0]
                print(f"\n  → 将删除目标中的旧对话 {d_info.session_id[:8]}…，"
                      f"并以源 id {sid[:8]}… 写入（保证正文文件与 id 一致）")

    # 正文保护（评审 N05）：源会话缺主 .jsonl 时若覆盖，目标原有 <sid>.jsonl 会被当成
    # 「源里多余文件」清掉（软冲突还会删 override_row 的正文），留下空会话还报成功。
    src_has_main_jsonl = any(f.is_file() and f.name == f"{sid}.jsonl" for f in src_info.files)
    dst_existing_now = find_project_files(dst_ep, sid)
    dst_has_jsonl_now = any(f.is_file() and f.name == f"{sid}.jsonl" for f in dst_existing_now)
    loss_targets = []
    if dst_row is not None:
        loss_targets.append("目标同 id 会话")
    if dst_has_jsonl_now:
        loss_targets.append("目标已有正文 .jsonl")
    if override_row is not None:
        loss_targets.append(f"软冲突待删旧对话 {str(override_row.get('id'))[:8]}…")
    if not src_has_main_jsonl and loss_targets:
        print(f"\n  ⛔ 源会话缺少主正文 .jsonl，而目标存在{'、'.join(loss_targets)}："
              "迁移会删除目标原有正文并留下空会话，已拒绝执行。")
        if dry_run:
            print("  [dry-run] 未做任何改动，但预检未通过（存在缺正文拒绝覆盖项），退出码非 0")
            sys.exit(1)
        raise RuntimeError("源会话缺少正文 .jsonl，拒绝破坏性覆盖目标已有对话（源与目标均未改动）")
    if not src_has_main_jsonl:
        print("  ⚠️  源会话缺少主正文 .jsonl，写入后目标可能只有库记录而无正文文件")

    # 计划摘要
    files = src_info.files
    steps = [
        f"目标库插入 session 行（user_id 改写为 {target_uid[:12]}…）",
        f"复制 {len(files)} 个正文文件，共 {fmt_size(src_info.file_size)}",
    ]
    if src_row.get("space_id"):
        steps.append("重映射分组归属（space_id → 目标账号名下分组，无对应分组时复制源分组）")
    if override_row:
        steps.append(f"删除目标中的旧对话 {str(override_row['id'])[:8]}…（标题重复）")
    if src_info.has_tasks:
        steps.append(f"复制任务数据 tasks/{sid[:8]}…")
    if mode == "move":
        steps.append("删除源版本中的该对话（行 + 文件）")
    # 备份落点要和 create_backup 实际用的目录一致：
    # 单对话备份在 migrate_backups/session/（以前这里只打印 migrate_backups/，
    # 和实际落点对不上）；给了 --backup-dir 时以它为准。
    if backup_root:
        backup_desc = f"{Path(backup_root).name}/session/"
    else:
        backup_desc = f"{dst_ep.backup_dir.name}/session/"
    steps.append(f"备份到 {backup_desc}")

    print()
    print("  【将执行】")
    for i, s in enumerate(steps, 1):
        print(f"   {i}. {s}")

    if dry_run:
        print("\n  [dry-run] 未做任何改动")
        return

    # 冲突询问里已经确认过覆盖时，不再重复确认一次
    if not assume_yes and decision != "overwrite":
        if not ask_yes_no("\n确认执行？(y/N): "):
            print("已取消")
            _STATE["cancelled"] = True
            return

    # 备份
    print("\n📦 备份中...")
    bp = create_backup(src_ep, dst_ep, src_row, dst_row, sid, mode, backup_root,
                       extra_row=override_row)
    meta = json.loads((bp / "meta.json").read_text(encoding="utf-8"))
    meta["target_user_id"] = target_uid
    # 立即落盘：等到目标库写完才写 meta 的话，中途失败时磁盘上的 meta 会缺这个字段
    _write_meta(bp, meta)
    print(f"  ✅ {bp.name}")

    # 写入目标库
    print("\n🔄 写入目标版本...")
    conn = connect_rw(dst_ep.db)
    committed_dst = False
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        dst_cols = table_columns(conn, "sessions")
        cols = [c for c in src_row.keys() if c in dst_cols]
        values = []
        for c in cols:
            v = src_row[c]
            if c == "user_id":
                v = target_uid          # 关键：跨版本必须改写 user_id
            elif c == "id":
                v = sid
            values.append(v)
        # 目标表可能比源表多列（版本漂移：43 列 vs 30 列）。INSERT OR REPLACE 是
        # 「先删后插」，不填这些列会把目标原行的值重置成 NULL/默认值 ——
        # 用户改过的 custom_title 之类会静默丢失。用目标原值回填。
        _old = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
        if _old is not None:
            # 这条连接没设 row_factory，fetchone() 返回 tuple；
            # SELECT * 的列序与 table_columns() 一致，按位置配对
            _old_d = dict(zip(dst_cols, _old))
            for c in dst_cols:
                if c not in cols and c in _old_d:
                    cols.append(c)
                    values.append(_old_d[c])

        conn.execute(
            f"INSERT OR REPLACE INTO sessions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            values,
        )

        # 分组（spaces）重映射：仅当源行真的带非空 space_id 且目标有该列时才跑。
        # 若源库较老没有 space_id 列，上面已用目标原行的 space_id 回填保留，绝不能
        # 再拿源里的 None 去 UPDATE NULL 清掉目标原有分组。
        committed_dst = False
        if src_row.get("space_id") and "space_id" in dst_cols:
            conn.execute("SAVEPOINT space_remap")
            try:
                final_space = _remap_space_for_migrate(
                    conn, src_ep, src_row, target_uid, bp, meta)
                conn.execute("UPDATE sessions SET space_id = ? WHERE id = ?",
                             (final_space, sid))
                conn.execute("RELEASE space_remap")
            except sqlite3.Error as e:
                # 只对数据库 SQL 异常做 SAVEPOINT 回滚降级（评审 K12 / S-B#1）；
                # meta 写盘等非 SQL 异常不吞，交由外层统一回滚整笔 INSERT，绝不清成 NULL 半截提交。
                try:
                    conn.execute("ROLLBACK TO space_remap")
                    conn.execute("RELEASE space_remap")
                except sqlite3.Error:
                    pass
                conn.execute("UPDATE sessions SET space_id = NULL WHERE id = ?", (sid,))
                meta["space_remap"] = {"action": "cleared",
                                       "original": src_row.get("space_id"),
                                       "final": None, "error": str(e)}
                print(f"  ⚠️  分组重映射失败（{e}）：space_id 置空，对话将显示在未分组")
            _write_meta(bp, meta)
        elif "space_id" in dst_cols:
            # 源行未提供 space_id（老源库无该列等）：上面已用目标原行回填保留。
            # 但回填值仍须属于目标账号且存活（评审 N10）；若已软删/悬空/属于他人，
            # 按会话 cwd 匹配目标存活组改挂，匹配不到置空，避免继续隐身。
            _r_sp = conn.execute("SELECT space_id, cwd FROM sessions WHERE id = ?", (sid,)).fetchone()
            _cur_sp, _cur_cwd = (_r_sp[0], _r_sp[1]) if _r_sp else (None, None)
            if _cur_sp:
                _sp_chk = _read_space_row(conn, _cur_sp)
                if not (_sp_chk and _sp_chk.get("user_id") == target_uid and _space_alive(_sp_chk)):
                    conn.execute("SAVEPOINT space_remap_backfill")
                    try:
                        _m_b = SpaceIndex(conn, target_uid).find_by_paths(
                            [_cur_cwd or src_row.get("cwd")], None)
                        if _m_b:
                            _fb = _m_b["id"]
                            _fr = {"action": "reused", "original": _cur_sp, "final": _fb,
                                   "name": _m_b.get("name"), "reason": "target_backfill_invalid"}
                            _bp_act = _bump_space_activity(conn, _m_b, _to_int(src_row.get("last_activity_at")))
                            if _bp_act:
                                _fr["activity_prev"], _fr["activity_set"] = _bp_act
                            print(f"  🔧 目标原回填分组已失效，已改挂目标存活分组「{_m_b.get('name')}」")
                        else:
                            _fb = None
                            _fr = {"action": "cleared", "original": _cur_sp, "final": None,
                                   "reason": "target_backfill_invalid"}
                            print("  🔧 目标原回填分组已失效且无匹配存活组，space_id 置空（落未分组）")
                        conn.execute("UPDATE sessions SET space_id = ? WHERE id = ?", (_fb, sid))
                        conn.execute("RELEASE space_remap_backfill")
                    except sqlite3.Error as e:
                        # K12 / S-B#1：RELEASE 之后绝不再做 SQL 回滚尝试；meta 写入移到 SAVEPOINT try 之外
                        try:
                            conn.execute("ROLLBACK TO space_remap_backfill")
                            conn.execute("RELEASE space_remap_backfill")
                        except sqlite3.Error:
                            pass
                        conn.execute("UPDATE sessions SET space_id = NULL WHERE id = ?", (sid,))
                        _fr = {"action": "cleared", "original": _cur_sp,
                               "final": None, "reason": "target_backfill_invalid",
                               "error": str(e)}
                    # _write_meta 在 SAVEPOINT try 块外：即使写 meta 抛 OSError，也不会把已回填/改挂的
                    # 分组清成 NULL 再提交；由外层未提交事务统一回滚本次 INSERT 并清理未生效备份。
                    meta["space_remap"] = _fr
                    _write_meta(bp, meta)

        # usage（评审 K08 / S-A#8、S-C#3：两侧库都判 _has_usage_table 与列交集非空才写，
        # 老库没有 session_usage 表时正常跳过，绝不生成空列 INSERT 或报 SQL 语法错误）
        sconn = connect_ro(src_ep.db)
        if sconn is not None:
            try:
                if _has_usage_table(sconn):
                    r = sconn.execute(
                        "SELECT * FROM session_usage WHERE session_id = ?", (src_row["id"],)
                    ).fetchone()
                    if r:
                        if not _has_usage_table(conn):
                            print("  ℹ️  目标库没有 session_usage 表：会话正常迁移，用量记录跳过")
                        else:
                            ucols = table_columns(sconn, "session_usage")
                            urow = dict(zip(ucols, r))
                            urow["session_id"] = sid
                            dcols = [c for c in urow.keys() if c in table_columns(conn, "session_usage")]
                            if dcols:
                                conn.execute(
                                    f"INSERT OR REPLACE INTO session_usage ({','.join(dcols)}) VALUES ({','.join('?' * len(dcols))})",
                                    [urow[c] for c in dcols],
                                )
                            else:
                                print("  ⚠️  源用量列与目标 session_usage 表无交集，用量记录未写入")
            finally:
                sconn.close()

        # workspaces（登记工作目录，否则客户端可能找不到路径）
        if src_row.get("cwd"):
            # 先删后插必须放进 SAVEPOINT：INSERT 失败时（比如目标表有别的
            # NOT NULL 无默认值列）不能把已删掉的原记录也一起丢掉
            conn.execute("SAVEPOINT ws_upsert")
            try:
                # 表允许同一 path 多行：取 MAX 再和源时间比，保留较晚的那个，
                # 否则跨账号迁移会把目标侧工作区的排序时间往回拨
                old_ws = conn.execute(
                    "SELECT MAX(last_opened_at) FROM workspaces WHERE path = ?",
                    (src_row["cwd"],),
                ).fetchone()
                ts = max(
                    int(src_row.get("last_activity_at") or 0),
                    int((old_ws[0] if old_ws else 0) or 0),
                ) or int(datetime.now().timestamp() * 1000)
                conn.execute("DELETE FROM workspaces WHERE path = ?", (src_row["cwd"],))
                conn.execute(
                    "INSERT INTO workspaces (path, last_opened_at) VALUES (?, ?)",
                    (src_row["cwd"], ts),
                )
                conn.execute("RELEASE ws_upsert")
            except Exception as e:
                try:
                    conn.execute("ROLLBACK TO ws_upsert")
                    conn.execute("RELEASE ws_upsert")
                except sqlite3.Error:
                    pass
                # 以前这里是 except: pass —— 登记失败会导致"迁移成功但客户端打不开"，
                # 属于静默失败，至少要告警
                print(f"  ⚠️  workspaces 登记失败（{e}）：目标客户端可能找不到该工作目录，")
                print("     如果迁移后打不开这条对话，请手动打开一次该工作目录")

        # 软冲突覆盖：先在事务内删数据库行，文件留到 commit 成功之后再删
        # （反过来做的话，commit 失败会出现"行还在、正文没了"的不一致）。
        #
        # override_deleted 必须在 commit **之前**落盘：它是回滚把旧对话整条还原的
        # 唯一依据，等 commit 与删文件都做完再写的话，中途崩掉会留下
        # 「库里已经删了、meta 里没记」的状态，回滚会静默漏掉这条旧对话。
        # 先记 intent 是安全的：回滚的还原动作（INSERT OR REPLACE 原行 + 从备份
        # 原样复制回文件）在「其实还没删」时是幂等的。
        override_files = []
        if override_row:
            ov_id = override_row["id"]
            if _has_usage_table(conn):
                conn.execute("DELETE FROM session_usage WHERE session_id = ?", (ov_id,))
            conn.execute("DELETE FROM sessions WHERE id = ?", (ov_id,))
            override_files = find_project_files(dst_ep, ov_id)
            meta["override_deleted"] = True
            meta["target_overwritten"] = dst_row is not None
            _write_meta(bp, meta)

        # 验证放在 commit 之前：同一连接能看到自己未提交的写入，能真实反映
        # SQL 有没有命中。commit 之后再查几乎必然为 1，等于防错了时点。
        n = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE id = ? AND user_id = ?", (sid, target_uid)
        ).fetchone()[0]
        if not _report_verify("session 行已写入目标库", n):
            conn.rollback()
            # 库已回滚、数据未改动，此时备份目录里只有一份空 meta.json；
            # 不清理会让 --backups 多出一条 applied=[] 的假备份
            # （migrate.py / migrate_project.py 的同类失败都会清半成品）
            shutil.rmtree(str(bp), ignore_errors=True)
            global _LAST_CREATED_BP
            _LAST_CREATED_BP = ""
            # 写入没生效还继续复制正文、move 模式还会删源 → 「目标没写进去、源被删了」。
            # 与 _migrate_intra() 的 rowcount != 1 直接 rollback + raise 保持同一口径。
            raise RuntimeError(
                "目标库写入验证失败（预期 1 行，实际 0 行），已回滚；"
                "源数据未被删除"
            )
        conn.commit()
        committed_dst = True
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        meta["target_overwritten"] = dst_row is not None
        _write_meta(bp, meta)

        if override_row:
            # remove_path 现在不抛 OSError（失败返回 False），所以这里的
            # except 分支是死代码；而且不管删没删掉都打印 ✅，用户以为清干净了。
            stuck = [f.name for f in override_files if not remove_path(f, quiet=True)]
            print(f"  ✅ 已删除目标中的旧对话行 {override_row['id'][:8]}…"
                  + (f"（{len(stuck)} 个附属文件未能删除）" if stuck else ""))
            if stuck:
                print(f"  ⚠️  未删掉的附属文件：{', '.join(stuck)}")
                print("     通常是仍被客户端 / 索引服务占用；这些文件已备份，"
                      "回滚会原样还原，也可手动清理")
            _write_meta(bp, meta)
    except Exception:
        # commit 前任何异常：目标事务回滚、源未删除（源删在目标 commit 之后）→ 本次备份
        # 从未生效，清理备份目录避免 --backups 多出假备份或误导用户回滚（评审 K08 / S-C#3）
        if not committed_dst:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            shutil.rmtree(str(bp), ignore_errors=True)
            if _LAST_CREATED_BP == bp.name:
                _LAST_CREATED_BP = ""
        raise
    finally:
        conn.close()

    # 复制正文文件
    print("\n📄 复制对话正文...")
    # 目标目录必须与【写进库里的 cwd】一致：库行直接沿用源行，cwd 也是源的值，
    # 客户端会按这个 cwd 推导 slug。以前优先沿用目标侧旧的 slug 目录，
    # 目标原行 cwd 与源不同时就会出现"库行 cwd 指向新目录、正文却在旧目录"
    # → 客户端按新 cwd 推 slug 找不到正文。
    # 目录名优先用【源侧真实存在的目录名】：那是客户端按 cwd 实际建出来的 slug。
    # cwd_to_slug() 只是我们自己推的规则（折叠连续 "-"、盘符转小写），只作兜底。
    slug = ""
    if src_info.files:
        slug = src_info.files[0].parent.name
    if not slug:
        slug = cwd_to_slug(src_row.get("cwd", "")) or cwd_to_slug(src_info.cwd)
    if slug:
        dst_dir = dst_ep.projects_dir / slug
    else:
        # 源侧连正文都没有（罕见）：没有文件要复制，沿用目标已有目录即可
        existing0 = find_project_files(dst_ep, sid)
        if not existing0:
            raise RuntimeError(
                "无法确定目标 projects 子目录（会话记录里 cwd 为空），"
                "为避免正文落到 projects 根目录导致客户端打不开，已中止；请回滚本次迁移"
            )
        dst_dir = existing0[0].parent
    dst_dir.mkdir(parents=True, exist_ok=True)
    if dst_dir == dst_ep.projects_dir:
        raise RuntimeError("目标目录退化成 projects 根目录，已中止（请回滚本次迁移）")

    existing = find_project_files(dst_ep, sid)
    if existing and existing[0].parent != dst_dir:
        print(f"  ℹ️  目标原有正文在 {existing[0].parent.name}/，本次写入 {dst_dir.name}/"
              f"（库里的 cwd 已改为源的值，客户端按新目录查找）")

    for f in src_info.files:
        if not f.exists():
            continue
        target = dst_dir / f.name
        if not safe_copy(f, target):
            raise RuntimeError("复制对话正文失败，已中止（请先回滚或将源数据手动恢复）")
        # 先登记再继续：以前是循环跑完才写 meta["copied_to"]，第 2 个及以后文件
        # 失败时，先前已复制到目标侧的文件不在 meta 里 → 精确回滚漏删 → 孤儿正文。
        # （_clone_intra 早已按这个顺序修过，跨版本这条路径漏改。）
        meta["copied_to"].append(str(target))
        _write_meta(bp, meta)
        mark = "目录" if f.is_dir() else "文件"
        print(f"  ✅ {f.name} [{mark}] ({fmt_size(path_size(f))})")

    # 覆盖场景：目标侧「源里没有」的同 id 附属文件（例如目标多出的 {sid}.meta.json /
    # tool-results/）要清掉，否则新旧混搭、客户端可能读到过期元数据。
    # 这些文件已备份在 dst_files/，回滚会原样还原。
    # 以前这里的判据是 `if dst_row:`：目标行不存在时（典型场景——上次迁移半途崩了，
    # 库行回滚掉了但正文没删）明明会削到这些孤儿文件，却因为没"行"就整段跳过，
    # 新旧文件混在同一目录里，客户端可能读到过期元数据。
    # 现在改成 always：备份那一步已无条件把原文件存进 dst_files/，删得放心。
    if existing:
        copied_names = {f.name for f in src_info.files}
        for f in existing:
            if f.name in copied_names or not f.exists():
                continue
            print(f"  ℹ️  目标侧残留文件 {f.name} 本次将被替换"
                  f"{'（目标库中已无对应行，属于孤儿文件）' if not dst_row else ''}")
            # quiet=True：失败提示由下面这条带上下文的分支统一打，别重复两遍
            if remove_path(f, quiet=True):
                print(f"  ✅ 已清理目标侧多余的附属文件 {f.name}")
            else:
                print(f"  ⚠️  未能清理目标侧旧文件 {f.name}（已备份在 dst_files/，"
                      f"可手动删除）")

    # 任务数据
    src_tasks = _safe_task_path(src_ep.tasks_dir, src_row["id"])
    if src_tasks.exists():
        dst_tasks = _safe_task_path(dst_ep.tasks_dir, sid)
        if dst_tasks.exists() and not remove_path(dst_tasks):
            # 顶层只捕 RuntimeError / sqlite3.Error，裸 OSError 会直接变 traceback，
            # 而此时数据库已经 commit、正文也复制完了 —— 必须给出可操作的回滚提示。
            raise RuntimeError("清理目标侧已存在的任务目录失败（数据库已写入，请执行回滚）")
        # 复制失败同理：先登记再抛，半截目录也要能被回滚清掉
        if not copy_tree(src_tasks, dst_tasks):
            meta["tasks_copied"] = True
            _write_meta(bp, meta)
            raise RuntimeError("复制任务数据失败（数据库已写入，请执行回滚）")
        meta["tasks_copied"] = True
        _write_meta(bp, meta)
        print("  ✅ 任务数据已复制")

    # move：删除源
    if mode == "move":
        print("\n🧹 删除源版本数据（move 模式）...")
        # 同事务内先 DELETE（不 commit）→ 核对 rowcount==1 → 落盘 meta source_deleted=True
        # → commit。DELETE 被触发器/约束拒绝或写 meta 失败时 rollback 源事务并复位 meta，
        # 绝不留下「源未删但 meta 标已删」的假标记（评审 N07）；回滚侧还会实查源库行兜底。
        conn = connect_rw(src_ep.db)
        committed_src = False
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if _has_usage_table(conn):
                conn.execute("DELETE FROM session_usage WHERE session_id = ?", (src_row["id"],))
            cur_del = conn.execute("DELETE FROM sessions WHERE id = ?", (src_row["id"],))
            if cur_del.rowcount != 1:
                raise RuntimeError(f"源 session 删除影响行数为 {cur_del.rowcount}（预期 1）")
            meta["source_deleted"] = True
            _write_meta(bp, meta)
            conn.commit()
            committed_src = True
        except Exception as e:
            if not committed_src:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            meta["source_deleted"] = bool(committed_src)
            try:
                _write_meta(bp, meta)
            except OSError:
                pass
            raise RuntimeError(
                f"源删除失败（源事务已回滚，源会话仍在）：{type(e).__name__}: {e}；"
                f"目标侧可用备份回滚：python3 scripts/migrate_session.py --rollback {bp.name} --yes"
            ) from e
        finally:
            conn.close()
        # commit 成功后清理旧 WAL 并只读复核源行确实已删
        _rc = connect_rw(src_ep.db)
        try:
            _rc.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            _rc.close()
        _ex_after = _session_exists_in_db(src_ep.db, src_row["id"])
        left = 1 if _ex_after is True else (0 if _ex_after is False else -1)
        if not _report_verify("源 session 行已删除", left, expect=0):
            raise RuntimeError(
                f"源 session 行删除复核未通过；备份标签 {bp.name}，"
                f"可执行 --rollback {bp.name} 回滚本次迁移")
        for f in src_info.files:
            if f.exists():
                kind = "目录" if f.is_dir() else "文件"  # 需在删除前判断
                # remove_path 只对**不可恢复**的情况抛 OSError，其余失败返回 False，
                # 只 catch OSError 的话，"返回 False" 那一路照样打印 ✅，
                # 用户以为删干净了，结果源和目标各留一份。
                # remove_path 失败只返回 False（不抛），所以这里的 except 是死代码；
                # 且它自己还会打一段 ⚠️，调用方再打一遍就是双重信息。
                # quiet=True 关掉它自带的那段，由下面两条带上下文的说明统一输出。
                ok = remove_path(f, quiet=True)   # 可能是文件，也可能是 tool-results 目录
                if ok:
                    print(f"  ✅ 已删除源{kind} {f.name}")
                else:
                    print(f"  ⚠️  未能删除源{kind} {f.name}（被占用或权限不足）")
                    print("     目标侧已写入完成；该源文件需要你手动清理（否则两边各留一份）")
        if src_tasks.exists():
            # 走 remove_path：只读的任务文件在 Windows 上 rmtree 会直接失败，
            # 而它会先抹掉只读位重试一次（见 remove_path）
            if remove_path(src_tasks, quiet=True):
                print(f"  ✅ 已删除源任务目录 {src_tasks.name}")
            else:
                print(f"  ⚠️  未能删除源任务目录 {src_tasks.name}（被占用或只读）")
                print("     目标侧已复制完成；该源目录需要你手动清理")
        # 文件删完后源目录可能空了，顺手清理，避免残留空目录
        for d in {f.parent for f in src_info.files}:
            try:
                if d.exists() and not any(d.iterdir()):
                    d.rmdir()
                    print(f"  ✅ 已清理空目录 {d.name}")
            except Exception:
                pass

    _write_meta(bp, meta)

    print("\n" + "=" * 70)
    print("✅ 迁移完成")
    print("=" * 70)
    print(f"\n  对话:   {clip(src_info.display_title, 40)}")
    print(f"  方向:   {src_ep.label} → {dst_ep.label}（{mode}）")
    print(f"  备份:   {bp}")
    print(f"  回滚:   python3 scripts/migrate_session.py --rollback {bp.name}")
    _sr = meta.get("space_remap") or {}
    if _sr.get("action") == "reused":
        print(f"  分组:   已挂到目标版本的「{_sr.get('name')}」分组")
    elif _sr.get("action") == "copied":
        print(f"  分组:   已复制「{_sr.get('name')}」分组到目标版本")
    elif _sr.get("action") == "cleared":
        print("  分组:   未能匹配分组，对话落在未分组（最近列表可见）")
    print(f"\n  现在可以重新打开 {dst_ep.label} 客户端，即可看到该对话。")


# ---------------------------------------------------------------- 交互式


def choose_edition(prompt, default="domestic"):
    """选择版本"""
    print(f"\n{prompt}")
    print("  1. 国内版（~/.workbuddy）")
    print("  2. 国际版（~/.workbuddy-ai）")
    while True:
        try:
            c = input(f"请输入序号（默认 {'1' if default == 'domestic' else '2'}）: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消")
            _STATE["cancelled"] = True
            sys.exit(1)
        if not c:
            return default
        if c == "1":
            return "domestic"
        if c == "2":
            return "intl"
        print("  请输入 1 或 2")


def print_session_table(ep: EditionPaths, rows, quick=True):
    """打印对话列表"""
    print()
    print("=" * 70)
    print(f"{ep.label} 对话列表（{len(rows)} 个）")
    print("=" * 70)
    if not rows:
        print("\n  （无对话）\n")
        return
    print(f"\n  {pad('序号', 6)}{pad('ID', 11)}{pad('最后活动', 14)}"
          f"{pad('状态', 12)}{pad('大小', 12)}标题")
    print("  " + "─" * 86)
    for i, r in enumerate(rows, 1):
        sid = r["id"]
        files = find_project_files(ep, sid)
        # 必须递归：tool-results 是目录，stat().st_size 只会返回 ~4KB
        size = sum(path_size(f) for f in files if f.exists())
        title = (r.get("custom_title") or r.get("title") or "").strip() or "(无标题)"
        print(
            f"  {pad(i, 6)}{pad(sid[:8], 11)}{pad(fmt_time(r.get('last_activity_at')), 14)}"
            f"{pad(r.get('status') or '-', 12)}{pad(fmt_size(size), 12)}{clip(title, 40)}"
        )
    print()


def pick_session(ep: EditionPaths, query=None):
    """交互式选择一个对话"""
    rows = list_sessions(ep, query)
    if not rows:
        print(f"❌ {ep.label} 没有匹配的对话")
        sys.exit(1)
    print_session_table(ep, rows)
    while True:
        try:
            c = input(f"请选择要迁移的对话（1-{len(rows)}，q 退出）: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已取消")
            _STATE["cancelled"] = True
            sys.exit(1)
        if c.lower() == "q":
            sys.exit(1)
        try:
            idx = int(c) - 1
            if 0 <= idx < len(rows):
                return rows[idx]["id"]
        except ValueError:
            pass
        print(f"  请输入 1-{len(rows)} 的数字")


def interactive(force=False, mode=None, dry_run=False, assume_yes=False,
                target_uid=None, backup_root=None, assume_closed=False,
                on_conflict=None, src=None, dst=None, query=None):
    """交互式向导

    force: 透传 --force。以前向导里检测不可信（tasklist/ps 调用失败）时固定
           force=False，直接 exit(2)，命令行给的 --force 形同虚设。
    on_conflict: 透传 --on-conflict。以前向导里三处调用都把冲突策略写死成 "ask"，
           `--on-conflict overwrite` 在没给 --session-id 时形同虚设。
    src / dst / query: 透传 --from / --to / --query，给了就不再重复问。
    assume_closed: 透传 --assume-clients-closed（只绕「检测失败」，不绕「真检测到」）。
    mode / dry_run / assume_yes / target_uid / backup_root：同样透传命令行值。
    以前向导路径把它们**全部静默丢弃**（自己重问 mode、把 assume_yes 写死 False），
    `--mode copy --yes` 之类在「没给 --session-id」时形同虚设。
    传 None / False 表示"命令行没给"，此时由向导照常询问。

    历史上这里还有一个 `dir_arg` 形参：main() 从未传值、函数体内也从未引用，
    而本脚本的 CLI 根本没有 --dir 选项（--dir 是 migrate.py 的参数），已删除。
    """
    print("=" * 70)
    print("WorkBuddy 单对话跨版本迁移")
    print("=" * 70)

    # 与显式 --session-id 那条路径同口径：--dry-run 只看计划、不写盘，
    # 不该要求关客户端（以前向导里给了 --dry-run 照样被这条守卫拦下）
    if not dry_run and not require_clients_closed(force, assume_closed=assume_closed):
        sys.exit(2)

    # 命令行没给时按 ask（do_migrate 的默认值），但显式传 None 会盖掉它的默认
    on_conflict = on_conflict or "ask"

    if src:
        print(f"\n【第 1 步】源版本：{src}（来自命令行 --from）")
        src_name = src
    else:
        src_name = choose_edition("\n【第 1 步】选择【源版本】（对话当前所在的版本）")
    if dst:
        print(f"\n【第 2 步】目标版本：{dst}（来自命令行 --to）")
        dst_name = dst
    else:
        dst_name = choose_edition("\n【第 2 步】选择【目标版本】（要迁移到的版本）")

    src_ep = resolve_edition(src_name)
    dst_ep = resolve_edition(dst_name)

    if not src_ep.exists():
        print(f"\n❌ {src_ep.label} 没有数据：{src_ep.db}")
        sys.exit(1)
    if src_name == dst_name:
        print("\n⚠️  源版本与目标版本相同，这是同版本内的迁移。")
        print("   如果是要在账号之间迁移整个账号的数据，请用 scripts/migrate.py")
        print("   · 源对话属于别的账号 → 只把该对话的 user_id 改到当前账号")
        print("   · 源对话已属于当前账号 → 复制出一份新对话（新 id，标题加「（副本）」）")
        if not ask_yes_no("   是否继续？(y/N): "):
            sys.exit(1)
    elif not dst_ep.exists():
        print(f"\n❌ {dst_ep.label} 没有数据：{dst_ep.db}")
        print("   请至少登录并使用一次目标版本，再执行迁移。")
        sys.exit(1)

    print("\n【第 3 步】选择要迁移的对话")
    # --query 透传：以前向导里这一律按「列出全部」处理，命令行给的过滤词白给了
    sid = pick_session(src_ep, query=query)

    if mode:
        # 命令行已明确指定 --mode，不再重复询问
        print(f"\n【第 4 步】迁移模式：{mode}（来自命令行 --mode）")
    else:
        print("\n【第 4 步】迁移模式")
        print("  1. move  —— 迁移后删除源版本中的该对话（默认）")
        print("  2. copy  —— 迁移后保留源版本中的该对话")
        while True:
            try:
                c = input("请输入序号（默认 1）: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n已取消")
                _STATE["cancelled"] = True
                return
            mode = "copy" if c == "2" else "move"
            break

    if dry_run:
        # 命令行给了 --dry-run：只预览，不落盘，也不再问"是否正式执行"
        do_migrate(src_ep, dst_ep, sid, mode=mode, on_conflict=on_conflict,
                   dry_run=True, assume_yes=True, target_uid=target_uid,
                   backup_root=backup_root)
        print("\n  [--dry-run] 未做任何改动")
        return

    # 默认 move 会删源，先预览一次更稳妥（非交互 --yes 时跳过询问）
    if not assume_yes and ask_yes_no("\n是否先【空跑预览】不写盘（dry-run）？(y/N): "):
        do_migrate(src_ep, dst_ep, sid, mode=mode, on_conflict=on_conflict,
                   dry_run=True, assume_yes=True, target_uid=target_uid,
                   backup_root=backup_root)
        if not ask_yes_no("\n按上面的计划【正式执行】？(y/N): "):
            print("已取消")
            _STATE["cancelled"] = True
            return

    do_migrate(src_ep, dst_ep, sid, mode=mode, on_conflict=on_conflict,
               dry_run=False, assume_yes=assume_yes, target_uid=target_uid,
               backup_root=backup_root)


# ---------------------------------------------------------------- CLI


def main():
    # 进程内重复调用 main() 时不能沿用上一次的取消标记
    _STATE["cancelled"] = False
    parser = argparse.ArgumentParser(
        description="WorkBuddy 单对话跨版本迁移（国内版 ⇄ 国际版）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # --from / --to 默认 None（而不是写死 domestic）：向导路径要靠 None 区分
    # "命令行没给，该问用户" 与 "用户确实选了 domestic"
    parser.add_argument("--from", dest="src", choices=["domestic", "intl"], default=None,
                        help="源版本（默认询问；显式给值时向导不再问）")
    parser.add_argument("--to", dest="dst", choices=["domestic", "intl"], default=None,
                        help="目标版本（默认询问；显式给值时向导不再问）")
    parser.add_argument("--session-id", "-i", help="要迁移的对话 id（支持前缀）")
    parser.add_argument("--list", "-l", action="store_true", help="列出源版本的对话")
    parser.add_argument("--query", "-q", help="按标题/路径/id 过滤")
    parser.add_argument("--mode", "-m", choices=["move", "copy"], default=None,
                        help="迁移语义：move=迁移后删除源（默认），copy=保留源")
    parser.add_argument("--on-conflict", choices=["ask", "skip", "overwrite", "newer"],
                        default=None, help="冲突策略（默认 ask；向导路径同样生效）")
    parser.add_argument("--target-uid", help="手动指定目标版本的 user_id")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不写盘")
    parser.add_argument("--yes", "-y", action="store_true",
                        help="非交互模式：跳过确认询问（冲突策略见 --on-conflict，"
                             "无终端时 ask 会降级为 skip）")
    parser.add_argument("--force", action="store_true", help="跳过「客户端必须关闭」检测")
    parser.add_argument("--assume-clients-closed", action="store_true",
                        help="只在【进程检测本身失败】时放行（比 --force 温和）："
                             "真检测到客户端仍在运行照样拦下来")
    parser.add_argument("--backups", action="store_true", help="列出可回滚的备份")
    parser.add_argument("--repair-spaces", nargs="?", const="both",
                        choices=["domestic", "intl", "both"], default=None, metavar="EDITION",
                        help="修复历史迁移遗留的悬空分组引用（space_id）：对话能搜到、"
                             "能继续，但分组/最近里不显示。可选 domestic/intl/both，默认 both")
    parser.add_argument("--rollback", help="回滚指定备份（标签或前缀）")
    parser.add_argument("--full", action="store_true", help="与 --rollback 配合：整库恢复")
    parser.add_argument("--backup-dir",
                        help="备份目录：新建的备份放这里；查找/回滚时作为【额外】搜索根，"
                             "仍会回退扫描两个版本的标准目录")

    args = parser.parse_args()

    # 依赖参数检查：以前 --full 不带 --rollback 会被静默忽略 —— 用户以为自己选了
    # "整库恢复"，实际跑的还是不带 --full 的精确回滚，两边的数据结构捋不一致。
    # 与 migrate.py 的「--target 必须配 --source」「--generate-commands 必须配
    # --restore-tasks」同口径：这类组合静默忽略只会让人以为参数生效了。
    if args.full and not args.rollback:
        print("❌ --full 必须与 --rollback 一起使用"
              "（它决定的是【回滚】走整库恢复还是精确回滚，单独给不产生任何效果）")
        print("   用法：python3 scripts/migrate_session.py --rollback <TAG> --full")
        sys.exit(1)

    # --target-uid 直接决定「对话归到哪个账号下」，拼错就是把数据迁到一个
    # 不存在的 uid 里（表现同样是"迁移成功但对话消失"）。与 migrate.py 的
    # --target 同口径：不像 UUID 就告警，非交互模式另要一次显式确认。
    if args.target_uid and legacy is not None and not legacy._looks_like_uid(args.target_uid):
        print(f"⚠️  --target-uid 不像一个 WorkBuddy user_id（应为 UUID 形态）：{args.target_uid}")
        print("   拼错会把对话迁到不存在的账号下，请确认；可用 --rollback 回滚。")
        if not args.yes and not ask_yes_no("   确认继续？(y/N): "):
            print("已取消")
            _STATE["cancelled"] = True
            sys.exit(1)

    if legacy is None:
        print("⚠️  未找到 scripts/migrate.py，部分功能（当前账号推断）将降级")

    if args.backups:
        list_backups(args.backup_dir)
        return

    if args.rollback:
        # 回滚同样要改库（UPDATE/DELETE/覆盖）+ 删文件，客户端持锁时
        # 内存缓存会在退出时把回滚结果覆盖回去 —— 与迁移路径同一风险，
        # 因此同样要求客户端已关闭（--backups 只读，不检测）。
        if not require_clients_closed(args.force,
                                      assume_closed=args.assume_clients_closed):
            sys.exit(2)
        if not rollback(args.rollback, args.backup_dir, full=args.full, assume_yes=args.yes):
            # 用户取消：非零退出，自动化才能区分「取消」与「回滚成功」
            sys.exit(1)
        return

    if args.repair_spaces:
        # 修复要改库（UPDATE sessions / INSERT spaces），与迁移同一风险口径：
        # 客户端持锁时内存缓存可能把修复结果覆盖回去，必须先关闭客户端
        if not args.dry_run and not require_clients_closed(
                args.force, assume_closed=args.assume_clients_closed):
            sys.exit(2)
        if not repair_spaces(args.repair_spaces, assume_yes=args.yes,
                             dry_run=args.dry_run, backup_root=args.backup_dir):
            sys.exit(1)
        return

    # 显式路径上 --from / --to 没给时按 domestic（这两个参数的默认值是 None，
    # 好让向导区分"没给，该问"和"确实选了 domestic"）
    src_edition = args.src or "domestic"
    dst_edition = args.dst or "domestic"

    src_ep = resolve_edition(src_edition)

    if args.list:
        rows = list_sessions(src_ep, args.query)
        print_session_table(src_ep, rows)
        return

    if not args.session_id:
        # 透传命令行参数：以前只传 force，--mode / --yes / --dry-run / --target-uid /
        # --backup-dir 在"未给 --session-id"时全部被静默丢弃
        interactive(force=args.force, mode=args.mode, dry_run=args.dry_run,
                    assume_yes=args.yes, target_uid=args.target_uid,
                    backup_root=args.backup_dir,
                    assume_closed=args.assume_clients_closed,
                    on_conflict=args.on_conflict,
                    src=args.src, dst=args.dst, query=args.query)
        return

    # 显式指定对话 id
    if not args.dry_run and not require_clients_closed(
            args.force, assume_closed=args.assume_clients_closed):
        sys.exit(2)

    dst_ep = resolve_edition(dst_edition)
    if not src_ep.exists():
        print(f"❌ 源版本没有数据：{src_ep.db}")
        print(f"   本次使用的数据目录：{src_ep.root}")
        print("   若它属于另一个版本，请用 --from / --to 换方向，"
              "或设 WORKBUDDY_MIGRATE_HOME 指向正确的 home")
        sys.exit(1)
    if src_edition != dst_edition and not dst_ep.exists():
        print(f"❌ 目标版本没有数据：{dst_ep.db}")
        print(f"   本次使用的数据目录：{dst_ep.root}")
        print("   请至少登录并使用一次目标版本，或用 --to 换一个目标版本")
        sys.exit(1)

    do_migrate(
        src_ep, dst_ep, args.session_id,
        # `or "ask"` 与向导侧写法对齐：显式路径上 argparse 的默认值也是 None
        # （好区分"没给"与"确实选了"），靠 do_migrate 的 fallthrough 也能等价
        # 落到 ask，但两处写法不一致早晚有人踩
        mode=args.mode or "move", on_conflict=args.on_conflict or "ask",
        dry_run=args.dry_run, assume_yes=args.yes,
        target_uid=args.target_uid, backup_root=args.backup_dir,
    )


if __name__ == "__main__":
    _strip_sandbox_shim()
    try:
        main()
        # 取消（确认提示里答否 / 向导里选 q）不能以 0 退出：
        # 自动化会把「什么都没做」当成成功。与 migrate.py 的 rollback 分支同口径。
        if _STATE["cancelled"]:
            sys.exit(1)
    except RuntimeError as e:
        # 备份/复制阶段的业务性中止：给出人话提示，不打 traceback
        print(f"\n❌ {e}")
        if _LAST_CREATED_BP and _LAST_CREATED_BP not in str(e):
            print(f"   本次备份标签：{_LAST_CREATED_BP}")
            print(f"   回滚命令：python3 scripts/migrate_session.py --rollback {_LAST_CREATED_BP} --yes")
        sys.exit(1)
    except OSError as e:
        # 磁盘满 / 权限不足：同样给人话，不要甩 traceback
        print(f"\n❌ 文件操作失败：{e}")
        if _LAST_CREATED_BP:
            print(f"   本次备份标签：{_LAST_CREATED_BP}（可用 --rollback {_LAST_CREATED_BP} 回滚）")
        sys.exit(1)
    except (AttributeError, TypeError) as e:
        print(f"\n❌ 操作失败（{type(e).__name__}）：{e}")
        sys.exit(1)
    except sqlite3.Error as e:
        print(f"\n❌ 数据库写入失败：{e}")
        print("   常见原因：表或列缺失（新旧版本结构差异）、NOT NULL 无默认值约束冲突、库文件被锁定等。")
        if _LAST_CREATED_BP:
            print(f"   处理：用 --rollback {_LAST_CREATED_BP} 回滚本次操作（备份标签 {_LAST_CREATED_BP}）。")
        else:
            print("   处理：先用 --backups 查看备份。")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(130)

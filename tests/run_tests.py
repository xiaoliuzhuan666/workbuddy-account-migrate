#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
端到端测试：单对话跨版本迁移

全部在【临时 fixture】中运行（由 prepare_fixture.py 从真实数据只读复制而来），
绝不触碰真实数据目录。

平台说明
--------
仅 Windows 实测通过（Windows 11 + Python 3.13）。

原因：fixture 是从本机真实 WorkBuddy 数据复制来的，其中 session 的 cwd、
projects 目录名都是 Windows 路径格式；测试用例据此构造数据。
macOS / Linux 未测试——若本机没有安装并登录过 WorkBuddy，
prepare_fixture.py 会造不出 fixture，测试也就无从运行。

用法:
  python3 tests/run_tests.py
"""

import atexit
import hashlib
import io
import json
import os
import platform
import shutil
import re
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

# Windows 终端默认可能是 GBK/CP936，打印第一个 emoji 就会 UnicodeEncodeError，
# 整个套件直接崩 —— 与文件里反复声明的「仅 Windows 实测通过」自相矛盾。
# 与 scripts/migrate.py / migrate_session.py 同一套包装；先判断编码再包，
# 避免二次包装把上一个 wrapper 里块缓冲的输出丢掉。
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


TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
SCRIPT = ROOT / "scripts" / "migrate_session.py"

sys.path.insert(0, str(TESTS_DIR))
import prepare_fixture  # noqa: E402

PY = sys.executable
PASS, FAIL = [], []

# 测试结构性 home 防呆（评审 S-D#1 / K18）：本进程及所有子进程一律开启 guard，
# 任何解析/绑定到真实 ~/.workbuddy 或 ~/.workbuddy-ai 的代码立即抛 RuntimeError，
# 从结构上杜绝「测试忘设临时 home 覆盖真实库」类事故重演。
os.environ["WORKBUDDY_MIGRATE_TEST_GUARD"] = "1"
_CLEANED = False   # _finish 成功清理后置真，atexit 不再重复删

# 测试 helper 打开的 sqlite 连接统一登记，进程退出时兜底关闭。
# 以前每个 helper 都是 `c = sqlite3.connect(...)` + 末尾 `c.close()`，中间任何
# 异常 / sys.exit 都会泄漏 fd（生产代码早已改成 finally，这里是漏网的一批）。
_OPEN_CONNS = []


def _conn(db):
    """测试用 sqlite 连接：登记到 _OPEN_CONNS，由 atexit 兜底关闭

    连接前必须校验库文件存在：sqlite3.connect 对不存在的路径会**凭空创建空库**，
    半清理的 fixture 上一跑就多出几个空 workbuddy.db，之后报的
    "no such table: sessions" 看起来像数据损坏（pick_test_session 的注释里
    点名过这个坑，这里是把它落到 helper 层）。
    """
    p = Path(str(db))
    if not p.exists():
        raise AssertionError(f"fixture 缺少数据库：{p}（不会自动创建空库）")
    c = sqlite3.connect(str(p))
    _OPEN_CONNS.append(c)
    return c


def _new_conn(db):
    """与 _conn() 相对：目标库文件本来就该由用例自己新建，所以不做存在性校验

    同样登记到 _OPEN_CONNS —— 单元测试里用例失败会 raise 出 KeyboardInterrupt
    之外的任意异常，裸 `sqlite3.connect` + 末尾 close() 的写法一律泄漏句柄。
    """
    c = sqlite3.connect(str(db))
    _OPEN_CONNS.append(c)
    return c


def _close_open_conns(keep=0):
    while len(_OPEN_CONNS) > keep:
        try:
            _OPEN_CONNS.pop().close()
        except Exception:
            pass


atexit.register(_close_open_conns)


def run(args, env_home, stdin=None):
    """运行迁移脚本"""
    env = dict(os.environ)
    env["WORKBUDDY_MIGRATE_HOME"] = str(env_home)
    env["PYTHONIOENCODING"] = "utf-8"
    # 剥掉沙箱注入的 PYTHONPATH（与 run_dual_edition_tests._env 同一处理）：
    # 脚本的 _strip_sandbox_shim 检测到它会 os.execv re-exec 自身，而 Windows
    # 上 execv 是「派生新进程 + 原进程立即退出 0」——子进程真实退出码被吞掉，
    # 所有「预期非零退出」的断言在 WorkBuddy 会话内跑会假红。
    env.pop("PYTHONPATH", None)
    return subprocess.run(
        [PY, str(SCRIPT)] + args,
        env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
        input=stdin, timeout=180,
    )


def _partial_copy_supported():
    """本平台能否「只阻塞单个文件」，造出「部分成功后才失败」的场景

    Windows 走独占句柄（share=0），只锁那一个文件，断言可验证。

    其他平台没有等价手段：
      · POSIX 父目录 chmod 0555 会把同目录所有文件一起挡掉 → 第一个文件就失败，
        `copied_to` 必然为空，断言不成立（这正是本用例在 macOS 上红的原因）；
      · macOS 的 chflags uchg 表面可用，但 shutil.copy2 会把 st_flags 一起复制，
        占位文件被当成「目标侧原有内容」备份走，回滚又把它连同 uchg 还原回来，
        反而在备份目录里留下删不掉的副本，污染后续用例的 fixture 清理；
      · 断链符号链接不行：`open(dst, 'wb')` 会把链接目标创建出来，复制照样成功。

    所以只有 Windows 判定为可验证，其余平台显式跳过这条断言 —— 跳过比
    「装作通过」诚实，也比让 macOS 用户天天看到一条像回归的假红好。
    """
    return platform.system() == "Windows"


def _block_writes(path: Path):
    """制造「写入目标必然失败」，返回解锁回调

    只读位已经不能用了 —— 产品复制前会先抹掉只读位（修只读位传染后的正确行为）。
    Windows 用独占句柄（share=0）；POSIX 用「目标不存在 + 父目录不可写」。
    """
    if platform.system() == "Windows":
        path.write_bytes(b"0" * 16)
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = ctypes.c_void_p
        h = k32.CreateFileW(str(path), 0x80000000 | 0x40000000, 0, None, 3, 0, None)
        invalid = ctypes.c_void_p(-1).value
        if h and h != invalid:
            return lambda: k32.CloseHandle(ctypes.c_void_p(h))
        return lambda: None
    # ⚠️ 仅对非 root 有效：root 会绕过权限位，该用例在 root 容器里会假失败。
    # 本套件声明只保证 Windows 实测（那里走 CreateFileW 分支）。
    path.unlink(missing_ok=True)
    parent = path.parent
    try:
        orig_mode = parent.stat().st_mode
    except OSError:
        orig_mode = 0o755
    os.chmod(str(parent), 0o555)
    return lambda: os.chmod(str(parent), orig_mode)


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"  ✅ {name}")
    else:
        FAIL.append(name)
        print(f"  ❌ {name}  {detail}")


def db_rows(home, edition, sid=None):
    """读取某版本 fixture 的 session"""
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    # 与生产侧对齐：异常路径也要关（_OPEN_CONNS 的 atexit 只是第二道保险）
    try:
        if sid:
            return c.execute(
                "SELECT id, user_id, title FROM sessions WHERE id = ?", (sid,)
            ).fetchone()
        return c.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    finally:
        c.close()


def project_files(home, edition, sid):
    p = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "projects"
    return sorted(p.glob(f"*/{sid}*"))


def db_row_full(home, edition, sid):
    """读取整行（含 custom_title）"""
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    try:
        return c.execute(
            "SELECT id, user_id, title, custom_title FROM sessions WHERE id = ?", (sid,)
        ).fetchone()
    finally:
        c.close()


def _find_clone_sid(home, edition, base_sid):
    """找出同版本克隆出来的那条对话

    不能只取 custom_title LIKE '%副本%' 的第一条：fixture 里本来可能就有别的
    副本（甚至是上一个用例留下的），断言会锁到错的那条、时好时坏。
    先按「原标题 + （副本）」精确匹配（_clone_title 的规则），都匹配不上才退回
    最近插入的那条。
    """
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    try:
        row = c.execute(
            "SELECT COALESCE(custom_title, title, '') FROM sessions WHERE id = ?", (base_sid,)
        ).fetchone()
        want = ((row[0] or "").strip() + "（副本）") if row else ""
        if want:
            hit = c.execute(
                "SELECT id FROM sessions WHERE id != ? "
                "AND COALESCE(custom_title, title, '') = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (base_sid, want),
            ).fetchone()
            if hit:
                return hit[0]
        r = c.execute(
            "SELECT id FROM sessions WHERE id != ? AND custom_title LIKE '%副本%' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (base_sid,),
        ).fetchone()
        return r[0] if r else None
    finally:
        c.close()


def _jsonl_path(home, edition, sid):
    p = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "projects"
    hits = sorted(p.glob(f"*/{sid}.jsonl"))
    return hits[0] if hits else None


def first_session(home, edition):
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    try:
        r = c.execute("SELECT id, title FROM sessions ORDER BY last_activity_at DESC LIMIT 1").fetchone()
    finally:
        c.close()
    return r


def pick_test_session(home) -> tuple:
    """挑一条【国内版有、国际版没有】的最新对话作为测试用例

    fixture 取自真实数据，用户可能已经把某些对话迁到国际版了。若刚好选到两边
    都存在的对话，后面「无冲突迁移」的用例会全部撞上硬冲突而失败——那是数据
    状态问题，不是脚本缺陷，所以这里主动避开。
    """
    dom_db = home / ".workbuddy" / "workbuddy.db"
    intl_db = home / ".workbuddy-ai" / "workbuddy.db"
    for db in (dom_db, intl_db):
        if not db.exists():
            # 没装对应版本时 fixture 里根本没有库；sqlite3.connect 会凭空建一个空文件，
            # 后面 "no such table: sessions" 直接 traceback，整个套件没有友好退路
            print(f"❌ fixture 缺少数据库：{db}")
            print("   本机需要安装并登录过 WorkBuddy（国内版/国际版）才能造出 fixture。")
            sys.exit(1)
    # 这两连接不能靠"末尾 c.close()"兜底：中间任何 sys.exit / 异常都会跳过它，
    # 残留句柄会让下一次 build() 清理 fixture 时报 WinError 32/145
    c = sqlite3.connect(str(dom_db))
    try:
        if not c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'"
        ).fetchone():
            print(f"❌ fixture 的库里没有 sessions 表：{dom_db}")
            sys.exit(1)
        rows = c.execute(
            "SELECT id, title FROM sessions ORDER BY last_activity_at DESC"
        ).fetchall()
    finally:
        c.close()
    d = sqlite3.connect(str(intl_db))
    # 国际版的库同样要先确认有 sessions 表：只查国内版的话，国际版缺表会直接
    # OperationalError，整个套件崩掉而不是给一句可操作的提示
    try:
        if not d.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'"
        ).fetchone():
            print(f"❌ fixture 的库里没有 sessions 表：{intl_db}")
            print("   本机需要安装并登录过 WorkBuddy（国际版）才能造出 fixture。")
            sys.exit(1)
        have = {r[0] for r in d.execute("SELECT id FROM sessions")}
    finally:
        d.close()
    for sid, title in rows:
        if sid not in have:
            return str(sid), str(title or "")
    if rows:
        print("  ⚠️  国内版所有对话在国际版都已存在，只能选到会冲突的对话")
        return str(rows[0][0]), str(rows[0][1] or "")
    # fixture 里一条对话都没有，后续用例无从运行
    print("❌ fixture 里没有任何对话，无法运行测试")
    sys.exit(1)


def session_with_tool_results(home):
    """找出一条正文里带**非空**目录的对话（没有则返回 None）

    只判断「目录存在」不够：真实 projects/ 里存在空的 tool-results/ 目录，
    命中它会让 [13] 拿空文件列表去比对（`bool(sf)` 为 False），在数据稀疏的
    机器上表现为误报失败。这里要求目录内至少有一个文件，否则继续往后找。
    """
    p = home / ".workbuddy" / "projects"
    for f in sorted(p.glob("*/*")):
        if f.is_dir() and any(x.is_file() for x in f.rglob("*")):
            return f.name
    return None


def main():
    print("=" * 70)
    print("单对话跨版本迁移 — 端到端测试（临时 fixture）")
    print("=" * 70)

    # fixture 目录默认**每次运行独立**：固定路径 + 本机常驻的 WorkBuddy 客户端，
    # 交叠运行会互相删掉对方的库；客户端 / 索引服务偶尔锁住被复制过来的
    # projects 子目录，rmtree 半清理后留下的残缺 fixture 会传染给下一次运行。
    if not os.environ.get(prepare_fixture.FIXTURE_DIR_ENV):
        unique = f"{prepare_fixture.FIXTURE_NAME}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        os.environ[prepare_fixture.FIXTURE_DIR_ENV] = str(
            Path(tempfile.gettempdir()) / unique)

    home = prepare_fixture.build()

    # 本机只有国内版数据时，跨版本端到端用例（domestic ⇄ intl）根本无从运行。
    # 过去这里会直接抛 sqlite3 "unable to open database file" traceback，看着像脚本坏了，
    # 实际是环境缺数据（README「项目结构」已注明）。改成显式跳过，退出码 0。
    if not (home / ".workbuddy-ai" / "workbuddy.db").exists():
        print()
        print("⏭️  跳过端到端测试：本机没有国际版数据（~/.workbuddy-ai/workbuddy.db）。")
        print("   本套 e2e 全是「国内版 ⇄ 国际版」跨版本场景，fixture 只能造出国内版一半。")
        print("   这不是脚本缺陷，属于环境限制。先跑不依赖跨版本数据的单元用例。")
        # 以前这里直接 return 0，把注释自称「不依赖 fixture 数据」的 unit_tests
        # 也一起跳过了 —— 只装国内版的环境会拿到一个「全绿」的假结果。
        unit_tests(home)
        return _finish(home)

    print(f"\nfixture: {home}\n")
    # ⚠️ 用例编号 = 执行序（打印出来就是 [1] [2] … 依次递增）。
    # 历史上多次被破坏，成因都一样：
    # 编号与「文件里的先后」对不上，读源码的人按文件顺序核对就得出错误结论。
    # 现在两者**刻意做成一致**：main() 里只留 [1]~[21] 的内联用例，[22]~[28]
    # 全是函数，且**定义顺序 = 调用顺序**（unit_tests → migrate_py_e2e →
    # cli_entrypoints_e2e → task_restore_e2e → _case_full_copy_keeps_source →
    # _case_full_requires_rollback → backup_variants_e2e）。
    # 加用例时：新的一段写成函数放在对应位置，取「它在执行序列里的下一个号」。
    # 改完用 `python tests/run_tests.py | grep '^\['` 核对是否严格递增。
    # 跑完（含中途异常）自动清理：fixture 里是真实对话正文与记忆，长期留在系统
    # 临时目录等于持续泄漏个人数据。调试时设 WB_KEEP_FIXTURE=1 可保留。
    if not os.environ.get("WB_KEEP_FIXTURE"):
        # ⚠️ 顺序要紧：atexit 是 LIFO，两个清理分别注册的话，后注册的
        # prepare_fixture.clean 会**先**跑 —— 而此时测试用的 sqlite 连接还开着
        # （Windows 上打开的句柄会让 rmtree 报 WinError 145），fixture 就删不掉，
        # 里面是真实对话正文与记忆的副本。所以合成一个：先关连接，再删目录。
        def _cleanup_all():
            _close_open_conns()
            # 失败时保留现场（_finish 已打印路径）；成功时 _finish 已经删过
            if FAIL or _CLEANED or os.environ.get("WB_KEEP_FIXTURE"):
                return
            prepare_fixture.clean()

        atexit.register(_cleanup_all)

    sid, title = pick_test_session(home)
    print(f"测试用例对话: {sid[:8]}… 《{str(title)[:30]}》\n")

    src_before = db_rows(home, "domestic")
    dst_before = db_rows(home, "intl")

    # ---------- 1. 列表 ----------
    print("\n[1] 对话列表")
    r = run(["--list", "--from", "domestic"], home)
    check("国内版列表可执行", r.returncode == 0, r.stderr[-300:])
    check("国内版列表包含该对话", sid[:8] in r.stdout)
    r = run(["--list", "--from", "intl"], home)
    check("国际版列表可执行", r.returncode == 0, r.stderr[-300:])

    # ---------- 2. dry-run 不改动 ----------
    print("\n[2] dry-run 不写盘")
    r = run(["--from", "domestic", "--to", "intl", "--session-id", sid, "--dry-run", "--yes", "--force"], home)
    check("dry-run 成功", r.returncode == 0, r.stderr[-300:])
    check("dry-run 后源未变", db_rows(home, "domestic") == src_before)
    check("dry-run 后目标未变", db_rows(home, "intl") == dst_before)
    check("dry-run 提示未改动", "dry-run" in r.stdout)
    # 计划里的备份落点必须和实际一致（单对话备份在 migrate_backups/session/，
    # 以前只打印 migrate_backups/）
    check("dry-run 计划的备份落点含 session/", "session/" in r.stdout, r.stdout[-300:])

    # ---------- 3. move 迁移 ----------
    print("\n[3] move 模式跨版本迁移")
    # 源对话的分组引用：迁移后必须指向目标账号名下真实存在的分组，
    # 否则侧栏不渲染（能搜到、能继续，但分组/最近里隐身 —— 本次修复的 bug）
    _src_space = None
    _c = _conn(str(home / ".workbuddy" / "workbuddy.db"))
    try:
        if any(r[1] == "space_id" for r in _c.execute("PRAGMA table_info(sessions)")):
            _r = _c.execute("SELECT space_id FROM sessions WHERE id = ?", (sid,)).fetchone()
            _src_space = _r[0] if _r else None
    finally:
        _c.close()
    r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
             "--mode", "move", "--yes", "--force", "--on-conflict", "overwrite"], home)
    check("move 迁移成功", r.returncode == 0, r.stderr[-500:])

    row = db_rows(home, "intl", sid)
    check("目标库已写入该对话", row is not None)
    if row:
        intl_uid = _current_uid(home, "intl")
        check("user_id 已改写为目标账号", intl_uid and row[1] == intl_uid,
              f"got={row[1]} want={intl_uid}")
        if _src_space:
            _c = _conn(str(home / ".workbuddy-ai" / "workbuddy.db"))
            try:
                _has_spaces = _c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='spaces'"
                ).fetchone()
                if _has_spaces:
                    _ok = _c.execute(
                        "SELECT COUNT(*) FROM sessions s JOIN spaces sp ON s.space_id = sp.id "
                        "WHERE s.id = ? AND sp.user_id = s.user_id "
                        "AND (sp.deleted_at IS NULL OR sp.deleted_at = -1)", (sid,)
                    ).fetchone()[0]
                    check("迁移后 space_id 指向目标账号名下存活分组", _ok == 1,
                          f"space_id={_c.execute('SELECT space_id FROM sessions WHERE id=?', (sid,)).fetchone()[0]}")
            finally:
                _c.close()
    check("源库已删除该对话", db_rows(home, "domestic", sid) is None)
    check("源文件已删除", len(project_files(home, "domestic", sid)) == 0)
    check("目标正文文件已复制", len(project_files(home, "intl", sid)) >= 1,
          f"{len(project_files(home, 'intl', sid))} 个")
    # 目标库里若本来就有同标题对话，显式 overwrite 会先删它再写入，
    # 净变化是 0 而不是 +1；用「不少于迁移前」覆盖两种情形
    check("目标 session 数未减少", db_rows(home, "intl") >= dst_before,
          f"{db_rows(home, 'intl')} vs {dst_before}")

    tag = _last_backup_tag(home)
    check("已创建备份", tag is not None)

    # ---------- 4. 回滚 ----------
    print("\n[4] 回滚（move）")
    if tag:
        r = run(["--rollback", tag, "--yes", "--force"], home)
        check("回滚成功", r.returncode == 0, r.stderr[-500:])
        check("源已恢复该对话", db_rows(home, "domestic", sid) is not None)
        check("源文件已恢复", len(project_files(home, "domestic", sid)) >= 1)
        check("目标已移除该对话", db_rows(home, "intl", sid) is None)
        check("源 session 数复原", db_rows(home, "domestic") == src_before)
        check("目标 session 数复原", db_rows(home, "intl") == dst_before)

    # ---------- 5. copy 模式 ----------
    print("\n[5] copy 模式保留源")
    r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
             "--mode", "copy", "--yes", "--force", "--on-conflict", "overwrite"], home)
    check("copy 迁移成功", r.returncode == 0, r.stderr[-500:])
    check("copy 后源仍保留", db_rows(home, "domestic", sid) is not None)
    check("copy 后源 session 数不变", db_rows(home, "domestic") == src_before)
    check("copy 后目标已有该对话", db_rows(home, "intl", sid) is not None)

    # ---------- 6. 硬冲突（再次迁移同一对话） ----------
    print("\n[6] 硬冲突：重复迁移同一对话")
    r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
             "--mode", "copy", "--force"], home, stdin="n\n")
    check("检测到 ID 冲突", "相同 ID" in r.stdout, r.stdout[-300:])
    check("展示差异对比表", "最后活动" in r.stdout and "消息数" in r.stdout)
    check("硬冲突只有两个选项", "不操作（取消）" in r.stdout and "不覆盖" not in r.stdout)
    check("选择不操作后取消", "已取消" in r.stdout)

    # ---------- 7. 软冲突（标题相同、id 不同） ----------
    print("\n[7] 软冲突：标题相同但 ID 不同")
    fake_id = _make_same_title_session(home, sid, title)
    if fake_id:
        r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
                 "--mode", "copy", "--force"], home, stdin="s\n")
        check("检测到标题冲突", "标题相同" in r.stdout, r.stdout[-300:])
        check("软冲突有三个选项", "不覆盖（跳过该对话）" in r.stdout)
        check("选择不覆盖后跳过", "已跳过" in r.stdout)
        check("跳过不改变目标旧对话", db_rows(home, "intl", fake_id) is not None)

        # 覆盖路径
        r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
                 "--mode", "copy", "--force"], home, stdin="y\n")
        check("覆盖后目标旧对话被删除", db_rows(home, "intl", fake_id) is None)
        check("覆盖后源 id 存在（文件与 id 一致）", db_rows(home, "intl", sid) is not None)

    # ---------- 8. 客户端未关闭检测 ----------
    # 注：无法在测试里真的拉起客户端，所以不再断言"被拦截"（那样会因
    # `blocked or returncode == 0` 恒真而失去意义）。改为断言检测分支确实执行了，
    # 真正的"排除自身进程 / 检测失败不上报"放到单元用例里验证。
    print("\n[8] 客户端运行检测分支被执行")
    # 关键回归点：仓库目录名含 "workbuddy"，脚本自己的命令行会命中进程关键字。
    # 若没有排除自身进程，这里会被"检测到客户端正在运行"无条件拦住。
    _remove_from_intl(home, sid)   # 清掉目标侧，避免撞上硬冲突而不是在测进程检测
    r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
             "--dry-run", "--force"], home)
    check("--force 时 dry-run 正常执行", r.returncode == 0 and "dry-run" in r.stdout,
          r.stdout[-300:])
    r = run(["--from", "domestic", "--to", "intl", "--session-id", sid, "--dry-run"], home)
    check("不带 --force 时不会被脚本自身误拦",
          r.returncode == 0 and "正在运行" not in r.stdout, r.stdout[-300:])

    # ---------- 9. 无冲突时也必须确认（move 会删源，不能默认执行） ----------
    print("\n[9] 无冲突时的执行前确认")
    _remove_from_intl(home, sid)   # 先清掉目标侧，构造「无冲突」场景
    before_src = db_rows(home, "domestic")
    r = run(["--from", "domestic", "--to", "intl", "--session-id", sid, "--force"],
            home, stdin="n\n")
    check("无冲突时仍会要求确认", "确认执行" in r.stdout, r.stdout[-300:])
    check("回答 n 后未执行迁移", db_rows(home, "domestic") == before_src)
    check("回答 n 后提示已取消", "已取消" in r.stdout)

    # ---------- 10. 非交互冲突降级为 skip ----------
    print("\n[10] 非交互模式下冲突降级为 skip")
    # 先迁一次让目标存在该对话，制造冲突
    run(["--from", "domestic", "--to", "intl", "--session-id", sid,
         "--mode", "copy", "--yes", "--force"], home)
    r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
             "--yes", "--force"], home)
    check("非交互冲突不覆盖", "已跳过" in r.stdout or "降级为 skip" in r.stdout,
          r.stdout[-300:])

    # ---------- 11. 同版本迁移 + 回滚 ----------
    print("\n[11] 同版本迁移（改 user_id）与回滚")
    real_uid = _current_uid(home, "domestic")
    fake_uid = "fake-uid-0000-1111-2222-333344445555"
    if real_uid:
        _set_uid(home, "domestic", sid, fake_uid)
        r = run(["--from", "domestic", "--to", "domestic", "--session-id", sid,
                 "--target-uid", real_uid, "--yes", "--force"], home)
        check("同版本迁移成功", r.returncode == 0, r.stderr[-300:])
        check("同版本迁移会创建备份", "备份" in r.stdout, r.stdout[-300:])
        row = db_rows(home, "domestic", sid)
        check("user_id 已改为目标账号", row and row[1] == real_uid, f"got={row[1] if row else None}")

        tag = _last_backup_tag(home, "domestic")
        if tag:
            r = run(["--rollback", tag, "--yes", "--force"], home)
            check("同版本回滚成功", r.returncode == 0, r.stderr[-300:])
            row = db_rows(home, "domestic", sid)
            check("user_id 已改回原值", row and row[1] == fake_uid, f"got={row[1] if row else None}")
        _set_uid(home, "domestic", sid, real_uid)   # 还原现场

    # ---------- 12. 同版本复制（克隆出新对话） ----------
    print("\n[12] 同版本复制：克隆出一份新对话")
    before = db_rows(home, "domestic")
    r = run(["--from", "domestic", "--to", "domestic", "--session-id", sid,
             "--mode", "copy", "--yes", "--force"], home)
    check("同版本复制可执行", r.returncode == 0, r.stderr[-400:])
    check("不再提示「无需迁移」", "无需迁移" not in r.stdout, r.stdout[-300:])
    check("对话数 +1", db_rows(home, "domestic") == before + 1,
          f"{before} → {db_rows(home, 'domestic')}")

    new_sid = _find_clone_sid(home, "domestic", sid)
    check("克隆出新对话", bool(new_sid), str(new_sid))
    if new_sid:
        row = db_row_full(home, "domestic", new_sid)
        shown = (row[3] or row[2] or "") if row else ""
        check("副本标题带「副本」标记", "副本" in shown, f"got={shown}")

        cj = _jsonl_path(home, "domestic", new_sid)
        check("副本正文已生成", cj is not None and cj.exists())
        if cj is not None and cj.exists() and new_sid:
            txt = cj.read_text(encoding="utf-8", errors="replace")
            # 只应改写 "sessionId" 字段值；消息正文里引用到的旧 id 必须原样保留。
            # 与改写逻辑共用同一套正则（容忍 "sessionId": "<sid>" 这种带空格写法），
            # 否则会出现「改得到、查不出」的漏报。
            field_re = re.compile(r'("sessionId"\s*:\s*")' + re.escape(sid) + r'(")')

            def _text_refs(s):
                """正文里非字段形态的旧 id 出现次数"""
                return len(re.findall(re.escape(sid), s)) - len(field_re.findall(s))

            check("副本正文内 sessionId 字段已改写", f'"sessionId":"{new_sid}"' in txt,
                  f'未找到 "sessionId":"{new_sid}"')
            check("副本正文不再残留旧的 sessionId 字段", not field_re.search(txt))
            # 「消息正文里引用的旧 id 未被改写」这条语义要靠**计数对拍**验证：
            # 以前写成 `字段不在 txt 且 new_sid 在 txt`，与它声称的语义无关。
            src_jsonl = _jsonl_path(home, "domestic", sid)
            src_txt = (src_jsonl.read_text(encoding="utf-8", errors="replace")
                       if src_jsonl is not None else "")
            check("消息正文里引用的旧 id 未被改写",
                  _text_refs(txt) == _text_refs(src_txt),
                  f"副本 {_text_refs(txt)} 处 vs 源 {_text_refs(src_txt)} 处")

        orig = db_row_full(home, "domestic", sid)
        oshown = str((orig[3] or orig[2] or "") if orig else "")
        check("原始对话保留", orig is not None)
        check("原始对话未被加副本标记", orig is not None and "副本" not in oshown, f"got={oshown}")

        tag = _last_backup_tag(home, "domestic")
        if tag:
            r = run(["--rollback", tag, "--yes", "--force"], home)
            check("克隆回滚成功", r.returncode == 0, r.stderr[-300:])
            check("回滚后副本已删除", db_row_full(home, "domestic", new_sid) is None)
            check("回滚后原始对话仍在", db_row_full(home, "domestic", sid) is not None)
            check("回滚后对话数还原", db_rows(home, "domestic") == before,
                  f"got={db_rows(home, 'domestic')}")

    # ---------- 13. 正文含目录（tool-results） ----------
    print("\n[13] 正文含目录（tool-results）时完整复制")
    # 用例对话不一定带 tool-results，单独找一条带目录的来测。
    # 这里同样要求目录非空：只有空目录时无从比对文件清单，应跳过而不是判失败。
    tsid = session_with_tool_results(home)
    src_dirs = ([f for f in project_files(home, "domestic", tsid)
                 if f.is_dir() and any(x.is_file() for x in f.rglob("*"))]
                if tsid else [])
    if not src_dirs:
        print("  ⏭️  当前 fixture 没有非空的 tool-results 目录，跳过")
    else:
        _remove_from_intl(home, tsid)   # 先清干净，避免硬冲突降级为 skip
        r = run(["--from", "domestic", "--to", "intl", "--session-id", tsid,
                 "--mode", "copy", "--yes", "--force"], home)
        check("含目录的正文可迁移", r.returncode == 0, r.stderr[-400:])
        # 与源侧保持同一套过滤条件：迁移走 copytree，空目录也会被复制，
        # 若这里不过滤「非空」，目标侧可能比源侧多出空目录，数量比对就会误判
        dst_dirs = [f for f in project_files(home, "intl", tsid)
                    if f.is_dir() and any(x.is_file() for x in f.rglob("*"))]
        check("目标侧目录已复制", len(dst_dirs) == len(src_dirs),
              f"src={len(src_dirs)} dst={len(dst_dirs)}")
        if dst_dirs:
            # 按「目录名 → 文件相对路径清单」逐目录比对：
            # 只比排序后第一个目录的话，数量相等而内容错位时仍会误判通过。
            def _dir_map(dirs):
                # 键用 "slug/name"：同一 sid 可能在多个 slug 下都有目录，
                # 只用 d.name 会塌缩成最后一个，比对退化成"只看一个目录"
                return {f"{d.parent.name}/{d.name}": sorted(
                    str(p.relative_to(d)) for p in d.rglob("*") if p.is_file())
                    for d in dirs}

            smap, dmap = _dir_map(src_dirs), _dir_map(dst_dirs)
            check("每个非空目录的文件清单一致", bool(smap) and smap == dmap,
                  f"{smap} vs {dmap}")

    # ---------- 14. 跨账号 + copy：源必须保留 ----------
    print("\n[14] 跨账号 + --mode copy：源对话必须保留（不能退化成归属转移）")
    csid, _ctitle = pick_test_session(home)
    other_uid = "other-uid-0000-1111-2222-333344445555"
    dom_uid = _current_uid(home, "domestic")
    if csid and dom_uid:
        _remove_from_intl(home, csid)
        _set_uid(home, "domestic", csid, other_uid)
        before_n = db_rows(home, "domestic")
        r = run(["--from", "domestic", "--to", "domestic", "--session-id", csid,
                 "--mode", "copy", "--target-uid", dom_uid, "--yes", "--force"], home)
        check("跨账号 copy 可执行", r.returncode == 0, r.stderr[-300:])
        src_row = db_rows(home, "domestic", csid)
        check("copy 后源对话仍在", src_row is not None)
        check("copy 后源归属没被改走", src_row is not None and src_row[1] == other_uid,
              f"got={src_row[1] if src_row else None}")
        check("copy 后对话数 +1", db_rows(home, "domestic") == before_n + 1,
              f"{before_n} → {db_rows(home, 'domestic')}")
        clone_sid = _find_clone_sid(home, "domestic", csid)
        if clone_sid:
            crow = db_rows(home, "domestic", clone_sid)
            check("副本归属目标账号", crow and crow[1] == dom_uid,
                  f"got={crow[1] if crow else None}")
        tag = _last_backup_tag(home, "domestic")
        if tag:
            run(["--rollback", tag, "--yes", "--force"], home)
        _set_uid(home, "domestic", csid, dom_uid)   # 还原现场

    # ---------- 15. 软冲突覆盖：回滚要还原被删对话的 usage ----------
    print("\n[15] 软冲突覆盖后回滚：被删对话的 session_usage 要还原")
    fake_id = _make_same_title_session(home, sid, title)
    if fake_id:
        _ensure_usage(home, "intl", fake_id)
        check("构造：被覆盖对话有 usage", _usage_exists(home, "intl", fake_id))
        r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
                 "--mode", "move", "--force"], home, stdin="y\ny\n")
        check("覆盖执行成功", r.returncode == 0, r.stderr[-300:])
        check("覆盖后旧对话已删除", db_rows(home, "intl", fake_id) is None)
        tag = _last_backup_tag(home, "intl")
        if tag:
            rr = run(["--rollback", tag, "--yes", "--force"], home)
            check("覆盖场景回滚成功", rr.returncode == 0, rr.stderr[-300:])
            check("回滚后旧对话恢复", db_rows(home, "intl", fake_id) is not None)
            check("回滚后旧对话 usage 恢复", _usage_exists(home, "intl", fake_id))
        _remove_from_intl(home, fake_id)

    # ---------- 16. cwd 为空：正文不得落到 projects 根目录 ----------
    print("\n[16] 会话 cwd 为空时，正文不得落到 projects 根目录")
    esid, _etitle = first_session(home, "domestic")
    if esid:
        origin_cwd = _get_cwd(home, "domestic", esid)
        _remove_from_intl(home, esid)
        _set_cwd(home, "domestic", esid, "")
        r = run(["--from", "domestic", "--to", "intl", "--session-id", esid,
                 "--mode", "copy", "--yes", "--force"], home)
        root_hits = sorted((home / ".workbuddy-ai" / "projects").glob(f"{esid}.*"))
        check("正文没有落到 projects 根目录", not root_hits, str(root_hits))
        # 严格断言：源侧有正文时，cwd 为空也必须靠「源侧目录名」放进正确子目录。
        # 以前写成 if/else 两分支都判通过，等于无论脚本怎么走都会绿（弱断言）。
        if sorted((home / ".workbuddy" / "projects").glob(f"*/{esid}*")):
            check("cwd 为空时仍能放进正确子目录",
                  r.returncode == 0 and len(project_files(home, "intl", esid)) >= 1,
                  f"rc={r.returncode} files={len(project_files(home, 'intl', esid))} "
                  f"stdout={r.stdout[-200:]}")
        else:
            print("  ⏭️  该对话在源侧没有正文文件，跳过「放进子目录」断言")
        _set_cwd(home, "domestic", esid, origin_cwd)   # 还原

    # ---------- 17. 中途失败时 meta 必须已落盘 ----------
    print("\n[17] 迁移中途失败时，备份 meta.json 必须已包含阶段标记")
    fsid, _ftitle = first_session(home, "domestic")
    src_hits = sorted((home / ".workbuddy" / "projects").glob(f"*/{fsid}*")) if fsid else []
    if fsid and src_hits:
        _remove_from_intl(home, fsid)
        slug = src_hits[0].parent.name
        d = home / ".workbuddy-ai" / "projects" / slug
        d.mkdir(parents=True, exist_ok=True)
        # 让【最后一个文件】复制失败（不是第一个）：它之前的文件会先成功复制，
        # 这样才验证得到"已复制的文件是否登记进 meta"。
        # 以前只挡住第一个文件，覆盖不到"部分成功后失败"这条路径。
        ordered = sorted(src_hits, key=lambda p: str(p))
        files_only = [p for p in ordered if not p.is_dir()]
        victim = files_only[-1] if files_only else None
        ro = d / (victim.name if victim else f"{fsid}.jsonl")
        prior = [p for p in ordered if p.name != ro.name]
        before_src_rows = db_rows(home, "domestic", fsid)
        # 必须在 _block_writes() 创建占位文件【之前】取快照，否则 pre_dst 会把它算进去
        pre_dst = {p.name for p in project_files(home, "intl", fsid)}
        # 目标写入必然失败：只读位已不能制造失败（产品会先抹掉只读位再写）
        unlock = _block_writes(ro)
        r = run(["--from", "domestic", "--to", "intl", "--session-id", fsid,
                 "--mode", "move", "--yes", "--force"], home)
        check("正文复制失败时迁移中止", r.returncode != 0, r.stdout[-300:])
        # 迁移进程已退出，立刻释放独占句柄：否则回滚删这个文件也会失败
        # （现在的回滚会如实报告"没删掉"并返回非零，正是预期行为）
        unlock()
        tag = _last_backup_tag(home, "intl")
        if tag:
            mp = _backup_root(home, "intl") / tag / "meta.json"
            mt = mp.read_text(encoding="utf-8") if mp.exists() else ""
            check("失败后 meta 已落盘阶段标记", '"target_overwritten"' in mt, mt[:200])
            if prior:
                # 关键回归：失败前已复制的文件必须已登记进 copied_to，
                # 否则回滚不会删它们 → 目标侧残留孤儿正文
                if _partial_copy_supported():
                    compact = mt.replace(" ", "").replace("\n", "")
                    check("失败前已复制的文件已登记进 meta",
                          '"copied_to":[]' not in compact, mt[:300])
                else:
                    print("  ⏭️  跳过「失败前已复制的文件已登记进 meta」："
                          "本平台无法只阻塞单个文件，造不出『部分成功后失败』"
                          "（见 _partial_copy_supported 注释）")
            rr = run(["--rollback", tag, "--yes", "--force"], home)
            check("失败后可用备份回滚", rr.returncode == 0,
                  f"rc={rr.returncode} out={(rr.stdout + rr.stderr)[-800:]}")
            check("回滚后源对话仍在", db_rows(home, "domestic", fsid) == before_src_rows)
            left = {p.name for p in project_files(home, "intl", fsid)}
            check("回滚后目标侧没有孤儿正文", left == pre_dst,
                  f"left={left} expect={pre_dst}")
        _rm(ro)
        _remove_from_intl(home, fsid)

    # ---------- 18. 跨版本目标目录名沿用源侧真实目录名 ----------
    print("\n[18] 跨版本迁移的 projects 子目录沿用源侧真实目录名")
    ssid, _stitle = first_session(home, "domestic")
    s_hits = sorted((home / ".workbuddy" / "projects").glob(f"*/{ssid}*")) if ssid else []
    if ssid and s_hits:
        _remove_from_intl(home, ssid)
        r = run(["--from", "domestic", "--to", "intl", "--session-id", ssid,
                 "--mode", "copy", "--yes", "--force"], home)
        check("跨版本复制成功", r.returncode == 0, r.stderr[-300:])
        d_hits = sorted((home / ".workbuddy-ai" / "projects").glob(f"*/{ssid}*"))
        check("目标目录名与源侧一致",
              bool(d_hits) and d_hits[0].parent.name == s_hits[0].parent.name,
              f"src={s_hits[0].parent.name if s_hits else None} "
              f"dst={d_hits[0].parent.name if d_hits else None}")
        _remove_from_intl(home, ssid)

    # ---------- 19. 任务数据的备份与回滚 ----------
    print("\n[19] 跨版本 move：tasks/ 任务数据必须能备份与回滚")
    # 注意：本用例会动 tasks/，必须放在 [20] --full 整库回滚【之前】，
    # 否则整库恢复会把本用例造的数据冲掉（原来两段顺序是反的，注释与代码相反）
    tsid2, _t2 = first_session(home, "domestic")
    if tsid2:
        _remove_from_intl(home, tsid2)
        src_tasks = home / ".workbuddy" / "tasks" / tsid2
        src_tasks.mkdir(parents=True, exist_ok=True)
        (src_tasks / "1.json").write_text(
            '{"subject":"任务A","status":"pending"}', encoding="utf-8"
        )
        r = run(["--from", "domestic", "--to", "intl", "--session-id", tsid2,
                 "--mode", "move", "--yes", "--force"], home)
        check("move 迁移成功", r.returncode == 0, r.stderr[-300:])
        dst_tasks = home / ".workbuddy-ai" / "tasks" / tsid2
        check("任务数据已复制到目标", dst_tasks.exists())
        check("move 后源任务目录已删除", not src_tasks.exists())
        tag = _last_backup_tag(home, "intl")
        if tag:
            rr = run(["--rollback", tag, "--yes", "--force"], home)
            check("回滚可执行", rr.returncode == 0, rr.stderr[-300:])
            check("回滚后源任务数据恢复",
                  src_tasks.exists() and (src_tasks / "1.json").exists())
            check("回滚后目标任务数据已清理", not dst_tasks.exists())
        _remove_from_intl(home, tsid2)

    # ---------- 20. 整库回滚清理 -wal / -shm ----------
    print("\n[20] --full 整库回滚会清掉残留的 -wal / -shm")
    tag = _last_backup_tag(home, "intl")
    if tag:
        wal = home / ".workbuddy-ai" / "workbuddy.db-wal"
        shm = home / ".workbuddy-ai" / "workbuddy.db-shm"
        wal.write_bytes(b"stale-wal")
        shm.write_bytes(b"stale-shm")
        r = run(["--rollback", tag, "--full", "--yes", "--force"], home)
        check("整库回滚可执行", r.returncode == 0, r.stderr[-300:])
        check("回滚后 -wal 已清理", not wal.exists())
        check("回滚后 -shm 已清理", not shm.exists())

    # ---------- 21. 覆盖后 --full 回滚要还原目标原有正文 ----------
    print("\n[21] 硬冲突覆盖后 --full 回滚：目标被覆盖前的正文必须还原")
    _remove_from_intl(home, sid)
    r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
             "--mode", "copy", "--yes", "--force"], home)
    check("先做一次 copy 让目标有正文", r.returncode == 0, r.stderr[-300:])
    if len(project_files(home, "intl", sid)) >= 1:
        r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
                 "--mode", "move", "--on-conflict", "overwrite", "--yes", "--force"], home)
        check("覆盖执行成功", r.returncode == 0, r.stderr[-300:])
        tag = _last_backup_tag(home, "intl")
        if tag:
            rr = run(["--rollback", tag, "--full", "--yes", "--force"], home)
            check("--full 回滚可执行", rr.returncode == 0, rr.stderr[-300:])
            check("--full 回滚后目标正文仍在",
                  len(project_files(home, "intl", sid)) >= 1,
                  f"{len(project_files(home, 'intl', sid))} 个文件")
            check("--full 回滚后目标 session 行仍在",
                  db_rows(home, "intl", sid) is not None)
    _remove_from_intl(home, sid)

    # ---------- 22. migrate.py / migrate_session.py 单元测试（不依赖 fixture 数据） ----------
    unit_tests(home)

    # ---------- 23. migrate.py 主流程端到端（fixture） ----------
    migrate_py_e2e(home)

    # ---------- 24. CLI 入口：--backups 列表 + 交互式向导 ----------
    cli_entrypoints_e2e(home)

    # ---------- 25. migrate.py 任务恢复（此前零覆盖的写路径） ----------
    task_restore_e2e(home)

    # ---------- 26. copy 模式的 --full 回滚不动源版本 ----------
    _case_full_copy_keeps_source(home)

    # ---------- 27. --full 必须配 --rollback ----------
    _case_full_requires_rollback(home)

    # ---------- 28. 旧格式 / 缺件 / 损坏备份的完整 CLI 回滚 ----------
    backup_variants_e2e(home)

    # ---------- 汇总 ----------
    return _finish(home)


def _finish(home=None):
    print("\n" + "=" * 70)
    print(f"结果: 通过 {len(PASS)} / 失败 {len(FAIL)}")
    if FAIL:
        print("失败项:")
        for f in FAIL:
            print(f"  - {f}")
        if home:
            # 失败时保留 fixture 便于排查
            print(f"fixture 保留在：{home}")
    elif home and not os.environ.get("WB_KEEP_FIXTURE"):
        # 成功时清掉：里面是真实对话正文的副本，不该长期躺在 %TEMP%
        # WB_KEEP_FIXTURE=1 时保留（调试要看现场）
        global _CLEANED
        # Windows 上必须先关 sqlite 句柄再删目录，否则 rmtree 会 WinError 145；
        # 且只有真的删掉了才能置 _CLEANED（否则 atexit 会跳过带重试的 clean）
        _close_open_conns()
        shutil.rmtree(str(home), ignore_errors=True)
        if not home.exists():
            _CLEANED = True
        else:
            print(f"  ⚠️  fixture 未能删除，请手动清理：{home}")
    elif home:
        print(f"fixture 按 WB_KEEP_FIXTURE 保留在：{home}")
    print("=" * 70)
    return 1 if FAIL else 0


def _current_uid(home, edition):
    """读取 account-snapshot 里的当前 uid"""
    p = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") \
        / "storage" / "skeleton" / "account-snapshot.json"
    if not p.exists():
        return None
    import json
    try:
        return (json.loads(p.read_text(encoding="utf-8")).get("primary") or {}).get("uid")
    except Exception:
        return None


def _backup_root(home, edition="intl"):
    """单对话迁移备份所在目录（新版在 migrate_backups/session/）"""
    base = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "migrate_backups"
    sess = base / "session"
    if sess.exists():
        return sess
    return base


def _last_backup_tag(home, edition="intl"):
    bd = _backup_root(home, edition)
    if not bd.exists():
        return None
    tags = sorted([d.name for d in bd.iterdir() if d.is_dir()], reverse=True)
    return tags[0] if tags else None


def _set_uid(home, edition, sid, uid):
    """直接改某版本 fixture 里某个 session 的 user_id（测试用）"""
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    c.execute("UPDATE sessions SET user_id = ? WHERE id = ?", (uid, sid))
    c.commit()
    c.close()


def _remove_from_intl(home, sid):
    """清掉国际版 fixture 中的某个对话（行 + 正文文件 + 任务数据）

    一次运行内多个用例会复用同一份 fixture，任务/正文数据若不清干净，后面的用例
    会把前面用例的残留当成"迁移前就有的数据"，导致断言互相污染。
    （注意：fixture 目录本身**每次 build() 都重建**、跑完还会被清理，
    不存在"跨运行复用"，这里的清理只为同一次运行内的用例隔离。）
    """
    db = home / ".workbuddy-ai" / "workbuddy.db"
    c = _conn(str(db))
    c.execute("DELETE FROM sessions WHERE id = ?", (sid,))
    c.execute("DELETE FROM session_usage WHERE session_id = ?", (sid,))
    c.commit()
    c.close()
    for f in project_files(home, "intl", sid):
        _rm(f)
    _rm(home / ".workbuddy-ai" / "tasks" / sid)


def _rm(p):
    """删除文件或目录（tool-results 是目录）"""
    import shutil
    if p.is_dir():
        shutil.rmtree(str(p))
    elif p.exists():
        p.unlink()


def _usage_exists(home, edition, sid):
    """某版本 fixture 里该对话是否还有 session_usage 记录"""
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    try:
        n = c.execute(
            "SELECT COUNT(*) FROM session_usage WHERE session_id = ?", (sid,)
        ).fetchone()[0]
    except sqlite3.OperationalError:
        n = 0
    c.close()
    return n > 0


def _ensure_usage(home, edition, sid):
    """给某条对话补一条 session_usage（用于验证覆盖/回滚是否保住它）

    表里有 used / size / updated_at 等 NOT NULL 列，所以直接照抄一条已有记录
    再改 session_id，比自己拼空值更容易满足约束。
    """
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    try:
        cols = [d[0] for d in c.execute("SELECT * FROM session_usage LIMIT 1").description]
        exist = c.execute("SELECT * FROM session_usage LIMIT 1").fetchone()
        row: dict = dict(zip(cols, exist)) if exist else {}
        row["session_id"] = sid
        for k, v in (("used", 1), ("size", 1), ("updated_at", 1789000000000)):
            if k in cols and not row.get(k):
                row[k] = v
        ks = [k for k in row if k in cols]
        c.execute(
            f"INSERT OR REPLACE INTO session_usage ({','.join(ks)}) "
            f"VALUES ({','.join('?' * len(ks))})",
            [row[k] for k in ks],
        )
        c.commit()
    except sqlite3.Error as e:
        print(f"  ⚠️  构造 usage 失败: {e}")
    finally:
        c.close()


def _get_cwd(home, edition, sid):
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    r = c.execute("SELECT cwd FROM sessions WHERE id = ?", (sid,)).fetchone()
    c.close()
    return r[0] if r else None


def _set_cwd(home, edition, sid, cwd):
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    c.execute("UPDATE sessions SET cwd = ? WHERE id = ?", (cwd, sid))
    c.commit()
    c.close()


def _make_same_title_session(home, sid, title):
    """在目标库造一条同标题、不同 id 的旧对话，返回其 id"""
    import json
    db = home / ".workbuddy-ai" / "workbuddy.db"
    c = _conn(str(db))
    # 先清掉源 id，避免硬冲突抢先触发
    c.execute("DELETE FROM sessions WHERE id = ?", (sid,))
    c.execute("DELETE FROM session_usage WHERE session_id = ?", (sid,))
    for f in project_files(home, "intl", sid):
        _rm(f)

    cols = [d[0] for d in c.execute("SELECT * FROM sessions LIMIT 1").description]
    row = dict(zip(cols, c.execute("SELECT * FROM sessions LIMIT 1").fetchone()))
    fake = "11111111-2222-3333-4444-555555555555"
    row["id"] = fake
    row["title"] = title
    row["custom_title"] = None
    row["last_activity_at"] = 1789000000000
    row["created_at"] = 1789000000000
    ks = [k for k in row if k in cols]
    c.execute(
        f"INSERT OR REPLACE INTO sessions ({','.join(ks)}) VALUES ({','.join('?' * len(ks))})",
        [row[k] for k in ks],
    )
    c.commit()
    c.close()

    # 沿用源侧的同名目录，不硬编码平台相关的 slug
    src_dirs = sorted((home / ".workbuddy" / "projects").glob(f"*/{sid}*"))
    slug = src_dirs[0].parent.name if src_dirs else "default-workspace"
    d = home / ".workbuddy-ai" / "projects" / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / (fake + ".jsonl")).write_text(
        "\n".join(['{"type":"message","role":"user","timestamp":1789000000000,'
                   '"content":[{"type":"input_text","text":"旧的提问"}]}'] * 5),
        encoding="utf-8",
    )
    return fake


def _json_ok(p):
    """文件存在且是合法 JSON"""
    import json
    try:
        json.loads(p.read_text(encoding="utf-8"))
        return True
    except Exception:
        return False


def _account_backup_tags(home, edition="domestic"):
    """整账号备份的标签（migrate.py 放在 migrate_backups/ 根下，不是 session/ 子目录）"""
    base = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "migrate_backups"
    if not base.exists():
        return []
    return sorted(d.name for d in base.iterdir() if d.is_dir() and d.name != "session")
def _r4_review_regressions(tmp_root, scripts_dir=None):
    """第四轮外部复查（S-A/S-B/S-C/S-D）回归测试集（自包含，全部指向临时目录）

    安全约束：所有子进程 env 强制 WORKBUDDY_MIGRATE_HOME 指向 tmp_root 下临时目录并剥离
    PYTHONPATH；进程内调用前显式设置临时 env 并断言 resolve 路径在临时目录下。
    """
    import contextlib
    import io
    import json
    import os
    import sqlite3
    import subprocess
    import sys
    import time
    import hashlib
    from pathlib import Path

    passed, failed = [], []
    def check(name, cond, detail=""):
        if cond:
            passed.append(name)
            print(f"  ✅ {name}")
        else:
            failed.append(name)
            print(f"  ❌ {name}" + (f" — {str(detail)[:300]}" if detail else ""))

    tmp_root = Path(tmp_root).resolve()
    tmp_root.mkdir(parents=True, exist_ok=True)
    PY = sys.executable
    REPO_SCRIPTS = Path(__file__).resolve().parent if "__file__" in globals() else None
    # __file__ 在 exec 内嵌时可能指向 tests/run_tests.py，统一用仓库 scripts 绝对路径推导
    SCRIPTS = Path(scripts_dir) if scripts_dir else Path(__file__).resolve().parent.parent / "scripts"
    MS_SCRIPT = SCRIPTS / "migrate_session.py"
    MIG_SCRIPT = SCRIPTS / "migrate.py"
    MP_SCRIPT = SCRIPTS / "migrate_project.py"

    sys.path.insert(0, str(SCRIPTS))
    import migrate_session as ms
    import migrate as mig
    import migrate_project as mp
    import spaces_common as sc

    def run_py(script, home, *args, timeout=60):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        env.pop("PYTHONPATH", None)
        env["WORKBUDDY_MIGRATE_HOME"] = str(home)
        env["WORKBUDDY_MIGRATE_TEST_GUARD"] = "1"
        return subprocess.run([PY, str(script), *args], env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout)

    def run_driver(home, body_code, timeout=60):
        """在隔离子进程内执行一段 Python 代码（自动设好临时 WORKBUDDY_MIGRATE_HOME）"""
        driver = tmp_root / f"drv_{abs(hash(body_code))}_{int(time.time()*1000000)%1000000}.py"
        driver.write_text(body_code, encoding="utf-8")
        try:
            return run_py(driver, home)
        finally:
            driver.unlink(missing_ok=True)

    UID_A = "11111111-1111-1111-1111-111111111111"
    UID_B = "22222222-2222-2222-2222-222222222222"
    UID_C = "33333333-3333-3333-3333-333333333333"

    def mk_wb(home, ed, uid, sid=None, cwd="C:/proj/r4", title="测试会话",
              with_usage=True, with_spaces=True, with_sp_col=True, extra_sql=""):
        root = Path(home) / (".workbuddy" if ed == "domestic" else ".workbuddy-ai")
        (root / "storage" / "skeleton").mkdir(parents=True, exist_ok=True)
        (root / "storage" / "skeleton" / "account-snapshot.json").write_text(
            json.dumps({"primary": {"uid": uid}}), encoding="utf-8")
        (root / "sessions").mkdir(exist_ok=True)
        (root / "tasks").mkdir(exist_ok=True)
        db = root / "workbuddy.db"
        c = sqlite3.connect(str(db))
        c.execute("PRAGMA journal_mode=WAL")
        sp_col_sql = "space_id TEXT," if with_sp_col else ""
        c.execute(f"""CREATE TABLE sessions (
            id TEXT PRIMARY KEY, cwd TEXT, user_id TEXT, title TEXT, custom_title TEXT,
            status TEXT, created_at INTEGER, updated_at INTEGER, deleted_at INTEGER,
            last_activity_at INTEGER, {sp_col_sql} model TEXT)""")
        if with_usage:
            c.execute("CREATE TABLE session_usage (session_id TEXT PRIMARY KEY, used INTEGER, size INTEGER)")
        if with_spaces:
            c.execute("""CREATE TABLE spaces (
                id TEXT PRIMARY KEY, user_id TEXT, name TEXT, device_id TEXT,
                primary_folder_path TEXT, create_folder_path TEXT,
                created_at INTEGER, updated_at INTEGER, deleted_at INTEGER DEFAULT -1,
                last_activity_at INTEGER)""")
            c.execute("CREATE TABLE space_folders (space_id TEXT, path TEXT, sort_order INTEGER DEFAULT 0)")
        c.execute("CREATE TABLE workspaces (path TEXT, last_opened_at INTEGER)")
        if sid:
            cols = ["id", "cwd", "user_id", "title", "status", "created_at", "updated_at", "last_activity_at"]
            vals = [sid, cwd, uid, title, "completed", 100, 100, 100]
            if with_sp_col:
                cols.append("space_id")
                vals.append(None)
            c.execute(f"INSERT INTO sessions ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})", vals)
            if with_usage:
                c.execute("INSERT INTO session_usage (session_id, used, size) VALUES (?, 10, 100)", (sid,))
            # 写一条正文文件
            slug = ms.cwd_to_slug(cwd)
            jd = root / "projects" / slug
            jd.mkdir(parents=True, exist_ok=True)
            (jd / f"{sid}.jsonl").write_text(
                json.dumps({"sessionId": sid, "body": f"BODY_OF_{sid}"}) + "\n", encoding="utf-8")
        if extra_sql:
            c.executescript(extra_sql)
        c.commit()
        c.close()
        return root, db

    def q(db, sql, params=()):
        c = sqlite3.connect(str(db))
        try:
            return c.execute(sql, params).fetchall()
        finally:
            c.close()

    def last_session_backup(home, ed="intl"):
        bd = Path(home) / (".workbuddy" if ed == "domestic" else ".workbuddy-ai") / "migrate_backups" / "session"
        if not bd.exists():
            return None
        dirs = [d for d in bd.iterdir() if d.is_dir() and (d / "meta.json").exists()]
        return sorted(dirs, key=lambda d: (d.stat().st_mtime_ns, d.name))[-1] if dirs else None

    # ===================== K13：create_backup 先校验后建目录 =====================
    os.environ["WORKBUDDY_MIGRATE_HOME"] = str(tmp_root)
    ep_fake = ms.resolve_edition("domestic")
    k13_root = tmp_root / "k13_bk_root"
    k13_raised = False
    try:
        ms.create_backup(ep_fake, ep_fake, {"id": "..\\evil"}, None, "..\\evil_k13", "copy",
                         backup_root=str(k13_root))
    except RuntimeError:
        k13_raised = True
    check("K13：create_backup 在 mkdir 前拒绝非法 session_id（根外零目录创建）",
          k13_raised and (not k13_root.exists() or not list(k13_root.rglob("*"))))

    # ===================== K21 / K20 / K19：公共模块与索引、device_id =====================
    check("K21：三个脚本共用路径归一函数，项目和会话工具共用 SpaceIndex",
          ms.SpaceIndex is mp.SpaceIndex is sc.SpaceIndex
          and mig._norm_fs_path is ms._norm_fs_path is mp._norm_fs_path is sc.norm_fs_path)
    _cm = sqlite3.connect(":memory:")
    _cm.executescript(
        "CREATE TABLE spaces (id TEXT PRIMARY KEY, user_id TEXT, name TEXT, primary_folder_path TEXT,"
        " create_folder_path TEXT, deleted_at INTEGER DEFAULT -1, last_activity_at INTEGER, created_at INTEGER);"
        "CREATE TABLE space_folders (space_id TEXT, path TEXT, sort_order INTEGER DEFAULT 0);"
        "INSERT INTO spaces (id,user_id,name,primary_folder_path,deleted_at,last_activity_at) VALUES ('oth','u1','默认','/other/p',-1,100);"
        "INSERT INTO spaces (id,user_id,name,deleted_at,last_activity_at) VALUES ('nop','u1','默认',-1,10);")
    _idx = sc.SpaceIndex(_cm, "u1")
    check("K20：SpaceIndex 零路径时不做名称兜底（不误挂同名组）",
          _idx.find_by_paths(["", None], "默认") is None)
    check("K20：SpaceIndex 只把无路径同名空组纳入名称兜底（不挂有其它路径同名组）",
          (_idx.find_by_paths(["/my/p"], "默认") or {}).get("id") == "nop")
    _cm.close()

    # K19：device_id 三级优先级测试（第①②级与非法文件回退）
    ddir1 = tmp_root / "dev_case1"
    ddir1.mkdir()
    _u1 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _u2 = "11112222-3333-4444-5555-666666666666"
    _u3 = "99990000-1111-2222-3333-444444444444"
    (ddir1 / "device-id").write_text(_u1 + "\n", encoding="utf-8")
    _dc1 = sqlite3.connect(str(ddir1 / "workbuddy.db"))
    _dc1.execute("CREATE TABLE spaces (id TEXT, user_id TEXT, device_id TEXT, deleted_at INTEGER)")
    check("K19 ①：目标根目录有合法 device-id 文件时优先取文件 UUID",
          sc.resolve_local_device_id(_dc1, "u") == _u1)
    # 文件内容为脏字符串时回退表内合法值
    (ddir1 / "device-id").write_text("garbage-not-uuid", encoding="utf-8")
    _dc1.executemany("INSERT INTO spaces VALUES (?, 'u', ?, -1)", [
        ("a", "bad-string"), ("b", _u2), ("c", _u2), ("d", _u3)])
    check("K19 ②：文件非 UUID 且表内多条时取计数最多的合法 UUID",
          sc.resolve_local_device_id(_dc1, "u") == _u2)
    _dc1.close()
    ddir2 = tmp_root / "dev_case2"
    ddir2.mkdir()
    _dc2 = sqlite3.connect(str(ddir2 / "workbuddy.db"))
    _dc2.execute("CREATE TABLE spaces (id TEXT, user_id TEXT, device_id TEXT, deleted_at INTEGER)")
    _g3 = sc.resolve_local_device_id(_dc2, "u")
    check("K19 ③：空表无文件时生成稳定非空 UUID（非空串）",
          len(_g3) == 36 and _g3.count("-") == 4 and sc.resolve_local_device_id(_dc2, "u") == _g3)
    _dc2.close()

    # ===================== K01：回滚重试 / 源行重现正文双丢 / 源库打不开 =====================
    h_k01a = tmp_root / "k01a"
    d_root, d_db = mk_wb(h_k01a, "domestic", UID_A, "s_mv_a", cwd="C:/proj/mva")
    mk_wb(h_k01a, "intl", UID_B)
    r = run_py(MS_SCRIPT, h_k01a, "--from", "domestic", "--to", "intl", "--session-id", "s_mv_a",
               "--mode", "move", "--yes", "--force")
    check("K01 前置：move 迁移成功", r.returncode == 0, r.stdout[-300:] + r.stderr[-300:])
    bp_a = last_session_backup(h_k01a, "intl")
    # 模拟「第一次回滚已恢复源库行 commit、但源正文尚未恢复就中断」后的状态
    _ca = sqlite3.connect(str(d_db))
    _ca.execute("INSERT OR REPLACE INTO sessions (id, cwd, user_id, title, status) VALUES ('s_mv_a', 'C:/proj/mva', ?, '新标题或原行', 'completed')", (UID_A,))
    _ca.commit(); _ca.close()
    src_j_a = d_root / "projects" / ms.cwd_to_slug("C:/proj/mva") / "s_mv_a.jsonl"
    assert not src_j_a.exists(), "前置应为源正文已被 move 删除"
    rb1 = run_py(MS_SCRIPT, h_k01a, "--rollback", bp_a.name, "--yes", "--force")
    check("K01/S-A#1：源行已恢复但正文缺失时重跑回滚补齐源正文并正常完成",
          rb1.returncode == 0 and src_j_a.exists() and "BODY_OF_s_mv_a" in src_j_a.read_text(encoding="utf-8")
          and not (h_k01a / ".workbuddy-ai" / "projects" / ms.cwd_to_slug("C:/proj/mva") / "s_mv_a.jsonl").exists(),
          f"rc={rb1.returncode} out={rb1.stdout[-500:]}")

    # 场景 2a：move 后源行重新出现（如云同步拉回库行）但源正文仍被删 → 精确回滚与 --full 都不双丢
    for use_full in (False, True):
        hh = tmp_root / ("k01b_full" if use_full else "k01b_prec")
        dr, ddb = mk_wb(hh, "domestic", UID_A, "s_mv_b", cwd="C:/proj/mvb")
        ir, idb = mk_wb(hh, "intl", UID_B)
        r = run_py(MS_SCRIPT, hh, "--from", "domestic", "--to", "intl", "--session-id", "s_mv_b",
                   "--mode", "move", "--yes", "--force")
        bpx = last_session_backup(hh, "intl")
        _cb = sqlite3.connect(str(ddb))
        _cb.execute("INSERT INTO sessions (id, cwd, user_id, title) VALUES ('s_mv_b', 'C:/proj/mvb', ?, '云同步重现行')", (UID_A,))
        _cb.commit(); _cb.close()
        args = ["--rollback", bpx.name, "--yes", "--force"] + (["--full"] if use_full else [])
        rbx = run_py(MS_SCRIPT, hh, *args)
        src_j = dr / "projects" / ms.cwd_to_slug("C:/proj/mvb") / "s_mv_b.jsonl"
        dst_j = ir / "projects" / ms.cwd_to_slug("C:/proj/mvb") / "s_mv_b.jsonl"
        check(f"K01/S-C#1：源行重现但正文缺失时 {'--full' if use_full else '精确'}回滚补齐源正文、不双丢且退 0",
              rbx.returncode == 0 and src_j.exists() and "BODY_OF_s_mv_b" in src_j.read_text(encoding="utf-8")
              and not dst_j.exists() and q(ddb, "SELECT COUNT(*) FROM sessions WHERE id='s_mv_b'")[0][0] == 1,
              f"rc={rbx.returncode} src_j={src_j.exists()} dst_j={dst_j.exists()} out={rbx.stdout[-500:]}")

    # 场景 3：源库打不开时回滚非零退出、目标侧行与正文分毫不动
    h_k01c = tmp_root / "k01c"
    dr_c, _ = mk_wb(h_k01c, "domestic", UID_A, "s_mv_c", cwd="C:/proj/mvc")
    ir_c, idb_c = mk_wb(h_k01c, "intl", UID_B)
    run_py(MS_SCRIPT, h_k01c, "--from", "domestic", "--to", "intl", "--session-id", "s_mv_c",
           "--mode", "move", "--yes", "--force")
    bp_c = last_session_backup(h_k01c, "intl")
    # 把源库改名为备份（路径不存在 → mode=ro 打不开）模拟源库当前不可读
    dr_db = dr_c / "workbuddy.db"
    dr_db.rename(dr_c / "workbuddy.db.hidden")
    for suf in ("-wal", "-shm"):
        p = Path(str(dr_db) + suf)
        if p.exists():
            p.rename(dr_c / ("workbuddy.db.hidden" + suf))
    rb_c = run_py(MS_SCRIPT, h_k01c, "--rollback", bp_c.name, "--yes", "--force")
    dst_j_c = ir_c / "projects" / ms.cwd_to_slug("C:/proj/mvc") / "s_mv_c.jsonl"
    check("K01/S-C#1 附带：源库打不开时回滚在改目标前中止（目标行与正文完好、非零退出）",
          rb_c.returncode != 0 and dst_j_c.exists()
          and q(idb_c, "SELECT COUNT(*) FROM sessions WHERE id='s_mv_c'")[0][0] == 1
          and "源数据库当前无法只读连接" in rb_c.stdout, f"rc={rb_c.returncode} out={rb_c.stdout[-400:]}")

    # 源记录、正文、任务和两侧快照独立失效，任何一步都不能清理目标。
    h_gate = tmp_root / "rollback-gate"
    root_s, db_s = mk_wb(h_gate, "domestic", UID_A, "gate")
    root_t, db_t = mk_wb(h_gate, "intl", UID_B)
    task = Path("tasks/gate/data")
    (root_s / task).parent.mkdir()
    (root_s / task).write_bytes(b"task")
    moved = run_py(MS_SCRIPT, h_gate, "--from", "domestic", "--to", "intl",
                   "--session-id", "gate", "--mode", "move", "--yes", "--force")
    bp_gate = last_session_backup(h_gate)
    assert moved.returncode == 0 and bp_gate, moved.stdout[-500:]
    gate_args = ("--rollback", bp_gate.name, "--yes", "--force")
    body = Path("projects") / ms.cwd_to_slug("C:/proj/r4") / "gate.jsonl"

    def target_intact():
        return (q(db_t, "SELECT id FROM sessions") == [("gate",)]
                and (root_t / body).is_file() and (root_t / task).read_bytes() == b"task")

    for backup_name in ("snapshot_src.db", "snapshot_dst.db", "src_session.json"):
        bad = bp_gate / backup_name
        orig = bad.read_bytes()
        try:
            bad.write_bytes(b"broken")
            extra = [] if backup_name.endswith("json") else ["--full"]
            rr = run_py(MS_SCRIPT, h_gate, *gate_args, *extra)
            check(f"{backup_name} 损坏时拒绝回滚，源库不动且目标完整",
                  rr.returncode == 1 and not q(db_s, "SELECT id FROM sessions")
                  and target_intact() and "Traceback" not in rr.stderr, rr.stdout[-250:])
        finally:
            bad.write_bytes(orig)

    meta_path = bp_gate / "meta.json"
    old_meta = meta_path.read_bytes()
    for entries in ([], [{"path": str(root_t / body)}]):
        meta = json.loads(old_meta)
        meta["override_files"] = entries
        problems = []
        ms._sanitize_restore_paths(meta, (root_t / "projects", root_s / "projects"), problems,
                                   field_policies={"override_files": ((root_t / "projects",), [])})
        check(f"override_id 缺失且有 {len(entries)} 项时按清单内容处理",
              bool(problems) == bool(entries) and not meta["override_files"])
    meta = json.loads(old_meta)
    meta["override_files"] = [{"path": str(root_t / body)}]
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    rr = run_py(MS_SCRIPT, h_gate, *gate_args)
    meta_path.write_bytes(old_meta)
    check("CLI 缺少 override_id 时受控拒绝并保留目标",
          rr.returncode == 1 and "缺少合法的 override_id" in rr.stdout
          and "Traceback" not in rr.stderr and target_intact())

    driver_header = f"""
import sys, os
from pathlib import Path
sys.path.insert(0, r"{SCRIPTS}")
import migrate_session as ms
"""
    for fault in ("body", "task", "probe", "replace"):
        rr = run_driver(h_gate, driver_header + f"""
fault = "{fault}"
def partial(src, dst):
    dst.write_bytes(b"partial")
    return False
if fault == "body":
    ms.safe_copy = partial
elif fault == "task":
    ms.copy_tree = partial
elif fault == "probe":
    ms._session_exists_in_db = lambda *a: next(probes)
    probes = iter([False, None])
else:
    orig_replace = os.replace
    def fail_replace(src, dst):
        if Path(dst) == Path(r"{db_t}"):
            raise PermissionError("injected replace failure")
        return orig_replace(src, dst)
    os.replace = fail_replace
ms.rollback("{bp_gate.name}", full=fault != "probe", assume_yes=True)
""")
        complete = (not (root_s / body).exists() if fault == "body" else
                    not (root_s / task).parent.exists() if fault == "task" else
                    "未能确认源会话" in rr.stdout if fault == "probe" else
                    "injected replace failure" in rr.stdout and not list(root_t.glob("*.restore-tmp-*")))
        check(f"回滚注入 {fault} 失败时保留目标且不发布半份数据",
              rr.returncode == 1 and complete and target_intact() and "Traceback" not in rr.stderr,
              rr.stdout[-250:] + rr.stderr[-200:])
    retry = run_py(MS_SCRIPT, h_gate, *gate_args)
    check("故障消除后重新回滚，源正文及任务完整且目标已清理",
          retry.returncode == 0 and b"BODY_OF_gate" in (root_s / body).read_bytes()
          and (root_s / task).read_bytes() == b"task" and not q(db_t, "SELECT id FROM sessions"))

    h_soft = tmp_root / "full-soft"
    mk_wb(h_soft, "domestic", UID_A, "incoming")
    soft_root, soft_db = mk_wb(h_soft, "intl", UID_B, "previous")
    previous = soft_root / body.with_name("previous.jsonl")
    previous_bytes = previous.read_bytes()
    copied = run_py(MS_SCRIPT, h_soft, "--from", "domestic", "--to", "intl",
                    "--session-id", "incoming", "--mode", "copy", "--on-conflict", "overwrite",
                    "--yes", "--force")
    assert copied.returncode == 0 and not previous.exists(), copied.stdout[-500:]
    restored = run_py(MS_SCRIPT, h_soft, "--rollback", last_session_backup(h_soft).name,
                      "--full", "--yes", "--force")
    check("--full 恢复软冲突中被删除的原对话行和正文",
          restored.returncode == 0 and previous.exists() and previous.read_bytes() == previous_bytes
          and q(soft_db, "SELECT id FROM sessions") == [("previous",)], restored.stdout[-250:])

    h_intra = tmp_root / "intra-io"
    _, db_intra = mk_wb(h_intra, "domestic", UID_A, "intra", extra_sql=(
        f"INSERT INTO spaces(id,user_id,name) VALUES('sp','{UID_A}','test');"
        "UPDATE sessions SET space_id='sp';"))
    rr = run_driver(h_intra, driver_header + f"""
ep = ms.resolve_edition("domestic")
orig = ms._atomic_write_text
def inject(path, *args, **kwargs):
    if path.name == "src_space.json":
        raise OSError("injected intra failure")
    return orig(path, *args, **kwargs)
ms._atomic_write_text = inject
try:
    ms._migrate_intra(ep, ms.fetch_session_row(ep, "intra"), "{UID_B}", False, True)
except OSError as e:
    print(e)
""")
    check("同版本分组快照写失败时账号与分组一起回滚",
          rr.returncode == 0 and "injected intra failure" in rr.stdout
          and q(db_intra, "SELECT user_id,space_id FROM sessions") == [(UID_A, "sp")],
          rr.stdout[-200:] + rr.stderr[-200:])

    # K11⑤ + K07(N07)：源 DELETE 被触发器阻断 → 迁移失败 meta 不含假已删标志 + 回滚保护源新会话
    h_srcfail = tmp_root / "srcdel_fail"
    dr_sf, ddb_sf = mk_wb(h_srcfail, "domestic", UID_A, "s_sf1", cwd="C:/proj/sf")
    ir_sf, idb_sf = mk_wb(h_srcfail, "intl", UID_B)
    _csf = sqlite3.connect(str(ddb_sf))
    _csf.execute("CREATE TRIGGER trg_block_del BEFORE DELETE ON sessions BEGIN SELECT RAISE(ABORT, 'block'); END")
    _csf.commit(); _csf.close()
    r_sf = run_py(MS_SCRIPT, h_srcfail, "--from", "domestic", "--to", "intl", "--session-id", "s_sf1",
                  "--mode", "move", "--yes", "--force")
    bp_sf = last_session_backup(h_srcfail, "intl")
    tag_real = bp_sf.name if bp_sf else ""
    meta_sf = json.loads((bp_sf / "meta.json").read_text(encoding="utf-8")) if bp_sf else {}
    # 源库新增一条无关会话（测试回滚 --full 不抹源无关新数据）
    _csf = sqlite3.connect(str(ddb_sf))
    _csf.execute("INSERT INTO sessions (id, cwd, user_id, title) VALUES ('unrelated_new', 'C:/u', ?, '迁移后新会话')", (UID_A,))
    _csf.commit(); _csf.close()
    rb_sf = run_py(MS_SCRIPT, h_srcfail, "--rollback", tag_real, "--full", "--yes", "--force")
    check("K11⑤/K07：源 DELETE 失败不落假 source_deleted，--full 回滚不抹源库无关新会话且提示真实标签",
          r_sf.returncode != 0 and bool(bp_sf) and meta_sf.get("source_deleted") is False
          and tag_real in (r_sf.stdout + r_sf.stderr) and "<备份标签>" not in (r_sf.stdout + r_sf.stderr)
          and rb_sf.returncode == 0
          and q(ddb_sf, "SELECT COUNT(*) FROM sessions WHERE id='unrelated_new'")[0][0] == 1
          and q(ddb_sf, "SELECT COUNT(*) FROM sessions WHERE id='s_sf1'")[0][0] == 1,
          f"mv_rc={r_sf.returncode} rb_rc={rb_sf.returncode} tag_in_out={tag_real in r_sf.stdout} rb_out={rb_sf.stdout[-400:]}")

    # ===================== K02：回滚按操作隔离路径护栏 =====================
    # copy：篡改 copied_to 指源正文 → 不删源文件且非零退出
    h_k02 = tmp_root / "k02"
    dr2, ddb2 = mk_wb(h_k02, "domestic", UID_A, "s_cp", cwd="C:/proj/k02")
    ir2, idb2 = mk_wb(h_k02, "intl", UID_B)
    run_py(MS_SCRIPT, h_k02, "--from", "domestic", "--to", "intl", "--session-id", "s_cp",
           "--mode", "copy", "--yes", "--force")
    bp_cp = last_session_backup(h_k02, "intl")
    mp_cp = bp_cp / "meta.json"
    m_cp = json.loads(mp_cp.read_text(encoding="utf-8"))
    src_j2 = dr2 / "projects" / ms.cwd_to_slug("C:/proj/k02") / "s_cp.jsonl"
    m_cp["copied_to"] = [str(src_j2)]
    mp_cp.write_text(json.dumps(m_cp), encoding="utf-8")
    rb_cp = run_py(MS_SCRIPT, h_k02, "--rollback", bp_cp.name, "--yes", "--force")
    check("K02/S-A#2：跨版本 copy 篡改 copied_to 指向源正文时拒绝删除源文件且非零退出",
          rb_cp.returncode != 0 and src_j2.exists(), f"rc={rb_cp.returncode}")

    # 非 clone 塞入 new_session_id 指向其他会话文件 → 不允许删除
    run_py(MS_SCRIPT, h_k02, "--from", "domestic", "--to", "intl", "--session-id", "s_cp",
           "--mode", "copy", "--yes", "--force")
    bp_nc = last_session_backup(h_k02, "intl")
    victim_file = ir2 / "projects" / ms.cwd_to_slug("C:/proj/k02") / "victim_other.jsonl"
    victim_file.write_text('{"victim":1}\n', encoding="utf-8")
    m_nc = json.loads((bp_nc / "meta.json").read_text(encoding="utf-8"))
    m_nc["new_session_id"] = "victim_other"
    m_nc["copied_to"] = [str(victim_file)]
    (bp_nc / "meta.json").write_text(json.dumps(m_nc), encoding="utf-8")
    rb_nc = run_py(MS_SCRIPT, h_k02, "--rollback", bp_nc.name, "--yes", "--force")
    check("K02/S-A#2：非 clone 备份额外 new_session_id 不被纳入允许删除 ID",
          rb_nc.returncode != 0 and victim_file.exists(), f"rc={rb_nc.returncode}")

    # clone：篡改 copied_to 指向原始对话正文 → 原始正文完好
    h_k02b = tmp_root / "k02_clone"
    dr_cb, ddb_cb = mk_wb(h_k02b, "domestic", UID_A, "s_orig", cwd="C:/proj/orig")
    # 同库另一账号 UID_B 快照（同版本需要 account-snapshot 的 primary uid 作目标，或 --target-uid 指定）
    r_cl = run_py(MS_SCRIPT, h_k02b, "--from", "domestic", "--to", "domestic", "--session-id", "s_orig",
                  "--mode", "copy", "--target-uid", UID_B, "--yes", "--force")
    bp_cl = last_session_backup(h_k02b, "domestic")
    if bp_cl:
        m_cl = json.loads((bp_cl / "meta.json").read_text(encoding="utf-8"))
        orig_j = dr_cb / "projects" / ms.cwd_to_slug("C:/proj/orig") / "s_orig.jsonl"
        m_cl["copied_to"] = [str(orig_j)]
        (bp_cl / "meta.json").write_text(json.dumps(m_cl), encoding="utf-8")
        rb_cl = run_py(MS_SCRIPT, h_k02b, "--rollback", bp_cl.name, "--yes", "--force")
        check("K02/S-A#2：clone 篡改 copied_to 指向原始对话正文时原正文完好且非零退出",
              rb_cl.returncode != 0 and orig_j.exists(), f"rc={rb_cl.returncode} mv_out={r_cl.stdout[-200:]}")
    else:
        check("K02：clone 备份已生成", False, r_cl.stdout[-300:] + r_cl.stderr[-300:])

    # ===================== K05：_keep_target 下用量不被旧值覆盖 =====================
    h_kt = tmp_root / "kt_usage"
    dr_kt, ddb_kt = mk_wb(h_kt, "domestic", UID_A, "s_kt", cwd="C:/proj/kt", title="源新版本标题")
    ir_kt, idb_kt = mk_wb(h_kt, "intl", UID_B, "s_kt", cwd="C:/proj/kt", title="目标旧标题")
    # 目标旧 usage 设为 555，源 usage 为 10 → 覆盖后目标 usage 为 10
    _ck = sqlite3.connect(str(idb_kt))
    _ck.execute("UPDATE session_usage SET used = 555 WHERE session_id = 's_kt'")
    _ck.commit(); _ck.close()
    r_kt = run_py(MS_SCRIPT, h_kt, "--from", "domestic", "--to", "intl", "--session-id", "s_kt",
                  "--mode", "copy", "--on-conflict", "overwrite", "--yes", "--force")
    bp_kt = last_session_backup(h_kt, "intl")
    used_before_rb = q(idb_kt, "SELECT used FROM session_usage WHERE session_id='s_kt'")[0][0]
    (bp_kt / "dst_session.json").unlink()  # 触发 _keep_target
    rb_kt = run_py(MS_SCRIPT, h_kt, "--rollback", bp_kt.name, "--yes", "--force")
    used_after_rb = q(idb_kt, "SELECT used FROM session_usage WHERE session_id='s_kt'")[0][0]
    check("K05/S-A#5：_keep_target 下 session_usage 保留迁移后值不被 dst_usage.json 旧值覆盖",
          r_kt.returncode == 0 and used_before_rb == 10 and used_after_rb == 10 and rb_kt.returncode != 0,
          f"before={used_before_rb} after={used_after_rb} rc={rb_kt.returncode}")

    # ===================== K08 / S-C#3：缺 session_usage 表兼容与失败清理备份 =====================
    h_u1 = tmp_root / "no_usage_dst"
    mk_wb(h_u1, "domestic", UID_A, "s_u1", cwd="C:/proj/u1")
    i_u1_root, i_u1_db = mk_wb(h_u1, "intl", UID_B, with_usage=False)
    r_u1 = run_py(MS_SCRIPT, h_u1, "--from", "domestic", "--to", "intl", "--session-id", "s_u1",
                  "--mode", "copy", "--yes", "--force")
    check("K08：目标库缺 session_usage 表时跨版本 copy 正常成功且跳过用量",
          r_u1.returncode == 0 and q(i_u1_db, "SELECT COUNT(*) FROM sessions WHERE id='s_u1'")[0][0] == 1
          and "没有 session_usage 表" in r_u1.stdout, f"rc={r_u1.returncode} out={r_u1.stdout[-400:]} {r_u1.stderr[-200:]}")

    h_u2 = tmp_root / "no_usage_clone"
    d_u2_root, d_u2_db = mk_wb(h_u2, "domestic", UID_A, "s_u2", cwd="C:/proj/u2", with_usage=False)
    r_u2 = run_py(MS_SCRIPT, h_u2, "--from", "domestic", "--to", "domestic", "--session-id", "s_u2",
                  "--mode", "copy", "--target-uid", UID_B, "--yes", "--force")
    check("K08：源库缺 session_usage 表时同版本克隆正常成功",
          r_u2.returncode == 0 and q(d_u2_db, "SELECT COUNT(*) FROM sessions WHERE user_id=?", (UID_B,))[0][0] == 1,
          f"rc={r_u2.returncode} out={r_u2.stdout[-300:]}")

    # commit 前异常清理未生效备份（不残留假备份目录）：源有 usage 而目标 usage 表结构无法插入（构造无交集列时只跳过，不抛；
    # 改用触发器在目标 sessions INSERT 时 ABORT 模拟 commit 前 SQL 失败）
    h_bkf = tmp_root / "bk_cleanup"
    mk_wb(h_bkf, "domestic", UID_A, "s_bf", cwd="C:/proj/bf")
    _, i_bk_db = mk_wb(h_bkf, "intl", UID_B)
    _cbk = sqlite3.connect(str(i_bk_db))
    _cbk.execute("CREATE TRIGGER trg_fail_ins BEFORE INSERT ON sessions BEGIN SELECT RAISE(ABORT, 'forced ins fail'); END")
    _cbk.commit(); _cbk.close()
    bk_dir_b = h_bkf / ".workbuddy-ai" / "migrate_backups" / "session"
    before_cnt = len(list(bk_dir_b.iterdir())) if bk_dir_b.exists() else 0
    r_bf = run_py(MS_SCRIPT, h_bkf, "--from", "domestic", "--to", "intl", "--session-id", "s_bf",
                  "--mode", "copy", "--yes", "--force")
    after_dirs = [d for d in bk_dir_b.iterdir() if d.is_dir()] if bk_dir_b.exists() else []
    check("K08/S-C#3：目标 commit 前 INSERT 失败已回滚并清理本次未生效备份目录（不留假备份）",
          r_bf.returncode != 0 and len(after_dirs) == before_cnt
          and "本次备份标签" not in r_bf.stdout and "常见原因：目标版本库结构比源版本新" not in r_bf.stdout,
          f"rc={r_bf.returncode} before={before_cnt} after={len(after_dirs)}")

    # ===================== K14：缺正文拒绝在 --dry-run 下非零 =====================
    h_dr = tmp_root / "dry_reject"
    dr_d, _ = mk_wb(h_dr, "domestic", UID_A, "s_dr", cwd="C:/proj/dr")
    # 删掉源正文，仅留库行；目标放同 id 正文
    (dr_d / "projects" / ms.cwd_to_slug("C:/proj/dr") / "s_dr.jsonl").unlink()
    ir_d, _ = mk_wb(h_dr, "intl", UID_B, "s_dr", cwd="C:/proj/dr")
    r_dr = run_py(MS_SCRIPT, h_dr, "--from", "domestic", "--to", "intl", "--session-id", "s_dr",
                  "--mode", "copy", "--dry-run", "--yes", "--force")
    check("K14/S-B#4：缺正文覆盖拒绝在 --dry-run 下也返回非零（预检不通过）",
          r_dr.returncode != 0 and "预检未通过" in r_dr.stdout, f"rc={r_dr.returncode} out={r_dr.stdout[-300:]}")

    # ===================== K06 / K07 / K17：repair_spaces =====================
    # K06：空 SQLite 库（0 表）报错非零；有 sessions 含 space_id 无 spaces 表正常跳过退 0
    h_r0 = tmp_root / "rep_empty_db"
    (h_r0 / ".workbuddy").mkdir(parents=True)
    sqlite3.connect(str(h_r0 / ".workbuddy" / "workbuddy.db")).close()
    r_r0 = run_py(MS_SCRIPT, h_r0, "--repair-spaces", "domestic", "--yes", "--force")
    check("K06/S-A#6：repair-spaces 对空 SQLite 库（缺 sessions 表）报错非零而非旧版跳过",
          r_r0.returncode != 0 and "缺少 sessions 表" in r_r0.stdout and "没有需要修复的对话" not in r_r0.stdout,
          f"rc={r_r0.returncode} out={r_r0.stdout[-300:]}")

    h_r1 = tmp_root / "rep_no_spaces"
    mk_wb(h_r1, "domestic", UID_A, with_spaces=False, sid="s_1")
    r_r1 = run_py(MS_SCRIPT, h_r1, "--repair-spaces", "--yes", "--force")
    check("K06：sessions 存在（含 space_id）但无 spaces 表属正常旧版跳过，默认 both 退 0",
          r_r1.returncode == 0 and "没有 spaces 表" in r_r1.stdout, f"rc={r_r1.returncode}")

    # K07：repair_spaces 跨账号可信来源判定
    h_r7 = tmp_root / "rep_k07"
    d7_root, d7_db = mk_wb(h_r7, "domestic", UID_B, with_spaces=True)
    i7_root, i7_db = mk_wb(h_r7, "intl", UID_C, with_spaces=True)
    _c7 = sqlite3.connect(str(d7_db))
    _c7.execute("INSERT INTO sessions (id,cwd,user_id,title,space_id) VALUES ('k7_ok','C:/proj/trusted',?,'t1','sp-trusted')", (UID_B,))
    _c7.execute("INSERT INTO sessions (id,cwd,user_id,title,space_id) VALUES ('k7_bad','C:/proj/mine',?,'t2','sp-unrel')", (UID_B,))
    _c7.commit(); _c7.close()
    _ci7 = sqlite3.connect(str(i7_db))
    _ci7.execute("INSERT INTO spaces (id,user_id,name,primary_folder_path,deleted_at) VALUES ('sp-trusted',?,'可信源组','C:/proj/trusted',-1)", (UID_A,))
    _ci7.execute("INSERT INTO spaces (id,user_id,name,primary_folder_path,deleted_at) VALUES ('sp-unrel',?,'第三方敏感组','D:/secret/other',-1)", (UID_C,))
    _ci7.commit(); _ci7.close()
    r_k7 = run_py(MS_SCRIPT, h_r7, "--repair-spaces", "domestic", "--yes", "--force")
    k7_sp = q(d7_db, "SELECT id, name, user_id FROM spaces WHERE name IN ('可信源组', '第三方敏感组')")
    k7_sess = dict((r[0], r[1]) for r in q(d7_db, "SELECT id, space_id FROM sessions WHERE id IN ('k7_ok','k7_bad')"))
    k7_ok_sp = q(d7_db, "SELECT id, user_id FROM spaces WHERE id = ?", (k7_sess.get("k7_ok"),)) if k7_sess.get("k7_ok") else []
    check("K07/S-A#7：repair 可信跨账号源组（路径相关）复制还原，无关第三方组（路径不相关）不复制名称与目录",
          r_k7.returncode == 0 and len(k7_sp) == 1 and k7_sp[0][1] == "可信源组" and k7_sp[0][2] == UID_B
          and k7_sess.get("k7_bad") is None and bool(k7_ok_sp),
          f"rc={r_k7.returncode} sp={k7_sp} sess={k7_sess}")

    # K17：首次 _write_meta 抛 OSError 不逃逸、记 had_error、继续处理后续版本
    h_k17 = tmp_root / "rep_meta_oserr"
    mk_wb(h_k17, "domestic", UID_A, "s_e1", cwd="C:/proj/e1",
          extra_sql="INSERT INTO sessions (id,cwd,user_id,space_id) VALUES ('bad_e1','C:/p', '" + UID_A + "', 'ghost_e');")
    mk_wb(h_k17, "intl", UID_B)
    drv17 = tmp_root / "drv_k17.py"
    drv17.write_text(f"""
import os, sys, json
os.environ["WORKBUDDY_MIGRATE_HOME"] = r"{h_k17}"
sys.path.insert(0, r"{SCRIPTS}")
import migrate_session as ms
orig = ms._write_meta
def fake(p, meta):
    if isinstance(meta, dict) and meta.get("kind") == "repair_spaces":
        raise OSError("injected initial meta write fail")
    return orig(p, meta)
ms._write_meta = fake
ret = ms.repair_spaces("both", assume_yes=True, dry_run=False)
print("RESULT_K17 ret=", ret, "cancelled=", ms._STATE["cancelled"])
""", encoding="utf-8")
    r_k17 = run_py(drv17, h_k17)
    drv17.unlink(missing_ok=True)
    check("K17/S-C#5(a)：首次写 meta OSError 被捕获记 had_error 并返回 False（不异常逃逸中断汇总）",
          r_k17.returncode == 0 and "RESULT_K17 ret= False" in r_k17.stdout,
          f"rc={r_k17.returncode} out={r_k17.stdout[-300:]} err={r_k17.stderr[-200:]}")

    # ===================== K03：_rollback_repair 保护快照不覆盖与中断不丢 WAL =====================
    h_k3 = tmp_root / "rb_rep_k3"
    _, db_k3 = mk_wb(h_k3, "domestic", UID_A, "s_k3", cwd="C:/proj/k3",
                     extra_sql=f"INSERT INTO spaces (id,user_id,name,deleted_at) VALUES ('sp_bad_k3','{UID_A}','g',-1); UPDATE sessions SET space_id='ghost_k3' WHERE id='s_k3';")
    r_rep3 = run_py(MS_SCRIPT, h_k3, "--repair-spaces", "domestic", "--yes", "--force")
    check("K03 前置：repair-spaces 成功生成可回滚快照", r_rep3.returncode == 0, r_rep3.stdout[-300:])
    rdir3 = h_k3 / ".workbuddy" / "migrate_backups" / "repair_spaces"
    rb_dirs = [d for d in rdir3.iterdir() if d.is_dir()]
    rb_tag3 = rb_dirs[0].name if rb_dirs else "missing"
    # 第一次回滚 + 再改一次再回滚：保护快照不覆盖、不报错
    rr1 = run_py(MS_SCRIPT, h_k3, "--rollback", rb_tag3, "--yes", "--force")
    rr2 = run_py(MS_SCRIPT, h_k3, "--rollback", rb_tag3, "--yes", "--force")
    pre_snaps = sorted(rb_dirs[0].glob("prefull_rollback*.db")) if rb_dirs else []
    check("K03/S-A#3：重复修复回滚成功且历史保护快照不被删除或覆盖（prefull 文件递增保留）",
          rr1.returncode == 0 and rr2.returncode == 0 and len(pre_snaps) >= 2,
          f"rc1={rr1.returncode} rc2={rr2.returncode} pre_snaps={[p.name for p in pre_snaps]} out2={rr2.stdout[-300:]}")

    # 强杀窗口验证：WAL 中有未落盘已提交行，在 checkpoint 后、replace 前用 os._exit(77) 硬杀进程 → 正式库数据仍完整
    h_k3k = tmp_root / "rb_rep_kill"
    k3k_root, k3k_db = mk_wb(h_k3k, "domestic", UID_A)
    snap_dir = h_k3k / "repair_bp_sim"
    snap_dir.mkdir(parents=True, exist_ok=True)
    ms.snapshot_db(k3k_db, snap_dir / "snapshot.db")
    (snap_dir / "meta.json").write_text(json.dumps({"kind": "repair_spaces", "edition": "domestic"}), encoding="utf-8")
    drv_seed = tmp_root / "drv_seed_wal.py"
    drv_seed.write_text(f"""
import os, sqlite3
db = r"{k3k_db}"
c = sqlite3.connect(db, isolation_level=None)
c.execute("PRAGMA journal_mode=WAL")
c.execute("PRAGMA wal_autocheckpoint=0")
c.execute("INSERT INTO sessions (id, user_id) VALUES ('in_wal_uncommitted_ckpt', 'u')")
# 强杀写入子进程：不触发 sqlite close 自动 checkpoint，留下非空 -wal 且无句柄占用（模拟崩溃现场）
os._exit(0)
""", encoding="utf-8")
    r_seed = run_py(drv_seed, h_k3k)
    drv_seed.unlink(missing_ok=True)
    assert Path(str(k3k_db) + "-wal").exists() and Path(str(k3k_db) + "-wal").stat().st_size > 0, "前置应留下非空 WAL"

    drv_kill = tmp_root / "drv_kill.py"
    drv_kill.write_text(f"""
import os, sys
os.environ["WORKBUDDY_MIGRATE_HOME"] = r"{h_k3k}"
os.environ["WORKBUDDY_MIGRATE_TEST_GUARD"] = "1"
sys.path.insert(0, r"{SCRIPTS}")
import migrate_session as ms
assert str(ms.resolve_edition("domestic").db).startswith(r"{h_k3k}")
# 在 checkpoint 完成、边车已移走后，于 os.replace 调用点模拟断电/强杀（os._exit 不走任何 except/finally）
def fake_replace(a, b):
    # 顺便断言正式库 -wal 已被移走（证明中断点确实位于「边车已移走、replace 未执行」窗口内）
    assert not ms.Path(str(ms.resolve_edition("domestic").db) + "-wal").exists(), "应已移走边车"
    os._exit(77)
os.replace = fake_replace
_rb_ret = ms._rollback_repair(ms.Path(r"{snap_dir}"), {{"edition": "domestic"}}, assume_yes=True)
print("RB_RET=", _rb_ret, flush=True)
""", encoding="utf-8")
    r_kill = run_py(drv_kill, h_k3k)
    drv_kill.unlink(missing_ok=True)
    survived = q(k3k_db, "SELECT COUNT(*) FROM sessions WHERE id='in_wal_uncommitted_ckpt'")[0][0]
    check("K03/S-A#3：热 WAL 下在边车已移走、replace 前模拟强杀（os._exit 硬退）后正式库已提交数据零丢失",
          r_seed.returncode == 0 and r_kill.returncode == 77 and survived == 1,
          f"rc_seed={r_seed.returncode} rc={r_kill.returncode} survived={survived} out={r_kill.stdout[-300:]} err={r_kill.stderr[-200:]}")

    # ===================== K04：任务目录链接 / junction 防护 =====================
    h_k4 = tmp_root / "task_links"
    troot = h_k4 / "tasks"
    (troot / "other_sess").mkdir(parents=True)
    (troot / "other_sess" / "keep.json").write_text("{}", encoding="utf-8")
    link_p = troot / "cur_sess"
    made_link = False
    try:
        os.symlink(str(troot / "other_sess"), str(link_p), target_is_directory=True)
        made_link = True
    except OSError:
        mkj = subprocess.run(["cmd", "/c", "mklink", "/J", str(link_p), str(troot / "other_sess")],
                             capture_output=True)
        made_link = link_p.exists() and mkj.returncode == 0
    if made_link:
        tp_err = False
        try:
            ms._safe_task_path(troot, "cur_sess")
        except RuntimeError:
            tp_err = True
        check("K04/S-A#4：_safe_task_path 拒绝指向其他会话目录的符号链接/目录联接", tp_err)
        from unittest.mock import patch
        for mod in (ms, mp):
            with patch("os.unlink", side_effect=PermissionError), patch("os.rmdir", side_effect=PermissionError), patch("os.chmod") as chmod:
                failed_remove = not mod.remove_path(link_p)
                mod._ensure_writable(troot / "cur_sess")
                check(f"{mod.__name__}：链接删除失败不改目标权限", failed_remove and not chmod.called)
        # remove_path 纵深防御：只删链接本身，不删被链接目录里的文件
        ms.remove_path(link_p, quiet=True)
        check("K04：remove_path 清理链接时只移除链接本身，被指向目录内容完好",
              (troot / "other_sess" / "keep.json").exists())
    else:
        check("K04：环境支持创建 symlink/junction 测试链接", False, "mklink 与 symlink 均失败")

    # restore_tasks 对链接目录拒绝写入（子进程 CLI）
    rt_wb = tmp_root / "rt_wb"
    (rt_wb / "sessions").mkdir(parents=True)
    (rt_wb / "sessions" / "cur.json").write_text(json.dumps(
        {"kind": "interactive", "sessionId": "cur_rt_sid"}), encoding="utf-8")
    (rt_wb / "tasks" / "hist_s").mkdir(parents=True)
    (rt_wb / "tasks" / "hist_s" / "1.json").write_text(json.dumps(
        {"id": "1", "subject": "历史任务A", "status": "pending"}), encoding="utf-8")
    victim_ext = tmp_root / "victim_outside_tasks"
    victim_ext.mkdir()
    (victim_ext / "keep.txt").write_text("keep", encoding="utf-8")
    rt_link = rt_wb / "tasks" / "cur_rt_sid"
    try:
        os.symlink(str(victim_ext), str(rt_link), target_is_directory=True)
    except OSError:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(rt_link), str(victim_ext)], capture_output=True)
    r_rt = run_py(MIG_SCRIPT, tmp_root, "--dir", str(rt_wb), "--restore-tasks",
                  "--session", "hist_s", "--yes", "--force")
    check("K04/S-A#4：migrate.py restore_tasks 检测到目标任务目录为链接时拒绝写入外部目录",
          r_rt.returncode != 0 and [p.name for p in victim_ext.iterdir()] == ["keep.txt"],
          f"rc={r_rt.returncode} out={r_rt.stdout[-300:]} files={list(victim_ext.iterdir())}")
    # 清理测试链接避免后续 rmtree 困扰
    try:
        if rt_link.exists():
            os.rmdir(str(rt_link)) if not os.path.islink(str(rt_link)) else os.unlink(str(rt_link))
    except OSError:
        pass

    # ===================== K11（S-A#11）：5 项报告声明全部固化进正式测试 =====================
    # K11-① migrate_memory 注入失败后的提交状态文案
    h_k11a = tmp_root / "k11_mem_fail"
    w1 = h_k11a / ".workbuddy"
    mk_wb(h_k11a, "domestic", UID_A, "k11s1", cwd="C:/k11")
    # 用 m._set_workbuddy_dir 绑定临时库后跑 migrate()
    drv_mem = tmp_root / "drv_k11_mem.py"
    drv_mem.write_text(f"""
import sys, os, io, contextlib, sqlite3
os.environ["WORKBUDDY_MIGRATE_HOME"] = r"{h_k11a}"
os.environ["WORKBUDDY_MIGRATE_TEST_GUARD"] = "1"
sys.path.insert(0, r"{SCRIPTS}")
import migrate as m
m._set_workbuddy_dir(r"{w1}")
m.BACKUP_DIR = m.WORKBUDDY_DIR / "migrate_backups"
assert str(m.DB_PATH).startswith(r"{h_k11a}")
m.migrate_memory = lambda *a, **k: (_ for _ in ()).throw(OSError("simulated memory ENOSPC"))
buf = io.StringIO()
escaped = None
try:
    with contextlib.redirect_stdout(buf):
        m.migrate(r"{UID_A}", target_uid=r"{UID_B}", skip_confirm=True)
except Exception as e:
    escaped = type(e).__name__
except SystemExit as e:
    escaped = f"SystemExit({{e.code}})"
out = buf.getvalue()
c = sqlite3.connect(r"{w1 / 'workbuddy.db'}")
uid_now = c.execute("SELECT user_id FROM sessions WHERE id='k11s1'").fetchone()[0]
c.close()
all_ok = (escaped is not None and ("会话与分组的修改已在同一事务中回滚" not in out)
          and ("会话与分组迁移已提交生效" in out)
          and ("migrate.py --rollback " in out and "--rollback <" not in out)
          and uid_now == r"{UID_B}")
print("K11_1 ALL_OK=", all_ok)
""", encoding="utf-8")
    rk1 = run_py(drv_mem, h_k11a)
    drv_mem.unlink(missing_ok=True)
    check("K11-① 固化：migrate_memory 注入失败明确提示已提交未回滚与真实 tag（DB 确已提交）",
          rk1.returncode == 0 and "K11_1 ALL_OK= True" in rk1.stdout,
          f"out={rk1.stdout[-200:]} err={rk1.stderr[-200:]}")

    # K11-② repair_spaces 提交后写 changes.json ENOSPC 不逃逸、如实提示已提交与 tag
    h_k11b = tmp_root / "k11_chg_fail"
    dkb_root, dkb_db = mk_wb(h_k11b, "domestic", UID_A, with_spaces=True)
    _ckb = sqlite3.connect(str(dkb_db))
    _ckb.execute("INSERT INTO sessions (id,cwd,user_id,space_id) VALUES ('kbad1','C:/k11b',?,'ghost_sp')", (UID_A,))
    _ckb.commit(); _ckb.close()
    drv_chg = tmp_root / "drv_k11_chg.py"
    drv_chg.write_text(f"""
import os, sys, io, contextlib, json
os.environ["WORKBUDDY_MIGRATE_HOME"] = r"{h_k11b}"
os.environ["WORKBUDDY_MIGRATE_TEST_GUARD"] = "1"
sys.path.insert(0, r"{SCRIPTS}")
import migrate_session as ms
orig_aw = ms._atomic_write_text
def fake_aw(path, content, *a, **k):
    if ms.Path(str(path)).name == "changes.json":
        raise OSError("ENOSPC simulated")
    return orig_aw(path, content, *a, **k)
ms._atomic_write_text = fake_aw
buf = io.StringIO()
escaped = None
ret = None
try:
    with contextlib.redirect_stdout(buf):
        ret = ms.repair_spaces("domestic", assume_yes=True, dry_run=False)
except Exception as e:
    escaped = repr(e)
out = buf.getvalue()
all_ok2 = (escaped is None and ret is False and ("已提交生效" in out and "修改并未回滚" in out)
           and ("未提交事务已回滚" not in out) and ("--rollback " in out))
print("K11_2 ALL_OK=", all_ok2)
""", encoding="utf-8")
    rk2 = run_py(drv_chg, h_k11b)
    drv_chg.unlink(missing_ok=True)
    check("K11-② 固化：changes.json 写失败不逃逸、不谎报已回滚、给出已提交说明与真实回滚 tag",
          rk2.returncode == 0 and "K11_2 ALL_OK= True" in rk2.stdout, f"out={rk2.stdout[-250:]}")

    # K11-③ 整账号 migrate_sessions_and_spaces 分组写入失败联合事务回滚
    h_k11c = tmp_root / "k11_tx"
    w3 = h_k11c / ".workbuddy"
    mk_wb(h_k11c, "domestic", UID_A, "txs1", cwd="C:/k11c",
          extra_sql=f"INSERT INTO spaces (id,user_id,name,deleted_at) VALUES ('txsp1','{UID_A}','gx',-1);")
    drv_tx = tmp_root / "drv_k11_tx.py"
    drv_tx.write_text(f"""
import sys, os, sqlite3, io, contextlib
os.environ["WORKBUDDY_MIGRATE_HOME"] = r"{h_k11c}"
os.environ["WORKBUDDY_MIGRATE_TEST_GUARD"] = "1"
sys.path.insert(0, r"{SCRIPTS}")
import migrate as m
m._set_workbuddy_dir(r"{w3}")
m.BACKUP_DIR = m.WORKBUDDY_DIR / "migrate_backups"
assert str(m.DB_PATH).startswith(r"{h_k11c}")
c = sqlite3.connect(r"{w3 / 'workbuddy.db'}")
c.execute("CREATE TRIGGER trg_sp_abort BEFORE UPDATE ON spaces BEGIN SELECT RAISE(ABORT, 'block space update'); END")
c.commit(); c.close()
buf = io.StringIO()
raised = False
with contextlib.redirect_stdout(buf):
    try:
        m.migrate(r"{UID_A}", target_uid=r"{UID_B}", skip_confirm=True)
    except Exception:
        raised = True
    except SystemExit:
        raised = True
c = sqlite3.connect(r"{w3 / 'workbuddy.db'}")
s_uid = c.execute("SELECT user_id FROM sessions WHERE id='txs1'").fetchone()[0]
sp_uid = c.execute("SELECT user_id FROM spaces WHERE id='txsp1'").fetchone()[0]
c.close()
print("K11_3 ALL_OK=", (raised and s_uid == r"{UID_A}" and sp_uid == r"{UID_A}" and ("已在同一事务中回滚" in buf.getvalue())))
""", encoding="utf-8")
    rk3 = run_py(drv_tx, h_k11c)
    drv_tx.unlink(missing_ok=True)
    check("K11-③ 固化：分组写入失败触发器下整账号 Session+分组同事务回滚（两者均保持源账号）",
          rk3.returncode == 0 and "K11_3 ALL_OK= True" in rk3.stdout,
          f"out={rk3.stdout[-200:]} err={rk3.stderr[-200:]}")

    # K11-④ 同名空分组合并 CLI 退 0、备份保留、--rollback 真实还原源组与文件夹
    h_k11d = tmp_root / "k11_empty_merge"
    w4 = h_k11d / ".workbuddy"
    mk_wb(h_k11d, "domestic", UID_B, "tkeep1", cwd="C:/k11d",
          extra_sql=(
              "INSERT INTO spaces (id,user_id,name,primary_folder_path,deleted_at,last_activity_at) VALUES "
              f"('sp_empty_src','{UID_A}','same_grp','C:/k11d',-1,20), ('sp_same_dst','{UID_B}','same_grp','C:/k11d',-1,10);"
              "INSERT INTO space_folders (space_id,path) VALUES ('sp_empty_src','C:/k11d/subX'), ('sp_same_dst','C:/k11d');"
          ))
    m_cli = run_py(MIG_SCRIPT, h_k11d, "--source", UID_A, "--target", UID_B,
                   "--dir", str(w4), "--yes", "--force")
    # 找备份标签（migrate.py 备份在 w4/migrate_backups 下）
    m_bks = sorted([d.name for d in (w4 / "migrate_backups").iterdir()
                    if d.is_dir() and (d / "meta.json").exists()]) if (w4 / "migrate_backups").exists() else []
    m_tag = m_bks[-1] if m_bks else ""
    # 确认源空分组已被合并软删后再回滚
    sp_merged = q(w4 / "workbuddy.db", "SELECT deleted_at FROM spaces WHERE id='sp_empty_src'")
    rb_m = run_py(MIG_SCRIPT, h_k11d, "--rollback", m_tag, "--dir", str(w4), "--yes", "--force") if m_tag else None
    sp_after = q(w4 / "workbuddy.db", "SELECT deleted_at FROM spaces WHERE id='sp_empty_src'")
    folders_after = q(w4 / "workbuddy.db", "SELECT COUNT(*) FROM space_folders WHERE space_id='sp_empty_src'")
    check("K11-④ 固化：同名空分组合并迁移退 0 且保留备份，--rollback 真实还原源空分组存活与文件夹",
          m_cli.returncode == 0 and bool(m_tag) and sp_merged and sp_merged[0][0] not in (-1, None)
          and rb_m is not None and rb_m.returncode == 0
          and sp_after and sp_after[0][0] == -1 and folders_after[0][0] == 1,
          f"mig_rc={m_cli.returncode} tag={m_tag} merged={sp_merged} rb_rc={rb_m.returncode if rb_m else None} out={rb_m.stdout[-300:] if rb_m else ''}")

    # ===================== K09 + S-B#3：整账号提交后验证失败非零退出 =====================
    h_k9 = tmp_root / "k09_postverify"
    w9 = h_k9 / ".workbuddy"
    mk_wb(h_k9, "domestic", UID_A, "s_k9", cwd="C:/k9")
    drv_v9 = tmp_root / "drv_k9.py"
    drv_v9.write_text(f"""
import sys, os, io, contextlib
os.environ["WORKBUDDY_MIGRATE_HOME"] = r"{h_k9}"
os.environ["WORKBUDDY_MIGRATE_TEST_GUARD"] = "1"
sys.path.insert(0, r"{SCRIPTS}")
import migrate as m
m._set_workbuddy_dir(r"{w9}")
m.BACKUP_DIR = m.WORKBUDDY_DIR / "migrate_backups"
m._verify_spaces_after_commit = lambda *a, **k: False  # 模拟提交后只读验证未通过
m.migrate(r"{UID_A}", target_uid=r"{UID_B}", skip_confirm=True)
""", encoding="utf-8")
    rk9 = run_py(drv_v9, h_k9)
    drv_v9.unlink(missing_ok=True)
    check("K09/S-A#9+S-B#3：提交后验证失败时整账号迁移非零退出并明确提示已提交及回滚命令",
          rk9.returncode == 1 and "提交后验证未完全通过" in rk9.stdout and "--rollback " in rk9.stdout,
          f"rc={rk9.returncode} out={rk9.stdout[-350:]}")

    # K09 内部：_verify_spaces_after_commit 在 left=-1 时也返回 False 并打印警告
    # 直接让 DB_PATH 指向一个空目录使 ro 打不开触发 -1 分支
    _old_db_path = mig.DB_PATH
    try:
        mig.DB_PATH = tmp_root / "nonexist_dir_999" / "workbuddy.db"
        with contextlib.redirect_stdout(io.StringIO()) as _b9:
            _v9 = mig._verify_spaces_after_commit(UID_A, UID_B, True)
        check("K09/S-B#3：_verify_spaces_after_commit 只读复核失败(-1)打印明确警告并返回 False",
              _v9 is False and "事后复核" in _b9.getvalue(), repr(_b9.getvalue()))
    finally:
        mig.DB_PATH = _old_db_path

    # ===================== K12：回填 SAVEPOINT 后写 meta 失败不清 NULL =====================
    h_k12 = tmp_root / "k12_backfill"
    # 源 sessions 无 space_id 列；目标有 space_id 列且目标原行 space_id='sp_del'（软删分组，会触发改挂）
    d12_root = h_k12 / ".workbuddy"
    (d12_root / "storage" / "skeleton").mkdir(parents=True)
    (d12_root / "storage" / "skeleton" / "account-snapshot.json").write_text(json.dumps({"primary": {"uid": UID_A}}), encoding="utf-8")
    c12s = sqlite3.connect(str(d12_root / "workbuddy.db"))
    c12s.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, user_id TEXT, title TEXT, last_activity_at INTEGER, created_at INTEGER, updated_at INTEGER);"
        "CREATE TABLE session_usage (session_id TEXT PRIMARY KEY, used INTEGER);"
        f"INSERT INTO sessions VALUES ('s_k12','C:/k12','{UID_A}','t',100,1,1);")
    c12s.commit(); c12s.close()
    (d12_root / "projects" / ms.cwd_to_slug("C:/k12")).mkdir(parents=True)
    (d12_root / "projects" / ms.cwd_to_slug("C:/k12") / "s_k12.jsonl").write_text('{"body":"k12"}\n', encoding="utf-8")

    i12_root = h_k12 / ".workbuddy-ai"
    (i12_root / "storage" / "skeleton").mkdir(parents=True)
    (i12_root / "storage" / "skeleton" / "account-snapshot.json").write_text(json.dumps({"primary": {"uid": UID_B}}), encoding="utf-8")
    c12d = sqlite3.connect(str(i12_root / "workbuddy.db"))
    c12d.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, user_id TEXT, title TEXT, last_activity_at INTEGER, created_at INTEGER, updated_at INTEGER, space_id TEXT);"
        "CREATE TABLE session_usage (session_id TEXT PRIMARY KEY, used INTEGER);"
        "CREATE TABLE workspaces (path TEXT, last_opened_at INTEGER);"
        "CREATE TABLE spaces (id TEXT PRIMARY KEY, user_id TEXT, name TEXT, deleted_at INTEGER DEFAULT -1);"
        "CREATE TABLE space_folders (space_id TEXT, path TEXT);"
        f"INSERT INTO sessions (id,cwd,user_id,title,space_id) VALUES ('s_k12','C:/k12','{UID_B}','old','sp_del');"
        "INSERT INTO spaces (id,user_id,name,deleted_at) VALUES ('sp_del','" + UID_B + "','已删组',999999);")
    c12d.commit(); c12d.close()

    drv_k12 = tmp_root / "drv_k12.py"
    drv_k12.write_text(f"""
import os, sys, sqlite3, io, contextlib
os.environ["WORKBUDDY_MIGRATE_HOME"] = r"{h_k12}"
os.environ["WORKBUDDY_MIGRATE_TEST_GUARD"] = "1"
sys.path.insert(0, r"{SCRIPTS}")
import migrate_session as ms
# 注入「首次写 meta（回填重映射写的那次）抛 OSError」
state = {{"fired": False}}
orig_wm = ms._write_meta
def fail_once(p, meta):
    if not state["fired"] and isinstance(meta, dict) and "space_remap" in meta:
        state["fired"] = True
        print("K12 fired meta OSError after space_remap")
        raise OSError("injected meta write failure after RELEASE")
    return orig_wm(p, meta)
ms._write_meta = fail_once
sys.argv = ["migrate_session.py", "--from", "domestic", "--to", "intl", "--session-id", "s_k12",
            "--mode", "copy", "--on-conflict", "overwrite", "--yes", "--force"]
try:
    ms.main()
except SystemExit as e:
    print("K12 exited rc=", e.code)
except Exception as e:
    print("K12 raised=", type(e).__name__)
c = sqlite3.connect(r"{i12_root / 'workbuddy.db'}")
row = c.execute("SELECT space_id, title FROM sessions WHERE id='s_k12'").fetchone()
c.close()
print("K12 db_row=", row)
""", encoding="utf-8")
    rk12 = run_py(drv_k12, h_k12)
    drv_k12.unlink(missing_ok=True)
    # 未提交事务必须整体回滚：库中仍是原目标行（title='old', space_id='sp_del'），绝不存在「新标题行提交且 space_id=NULL」
    check("K12/S-B#1：回填改挂后写 meta 失败不会把分组清 NULL 提交（整笔 INSERT 回滚保留原目标行）",
          "('sp_del', 'old')" in rk12.stdout, f"out={rk12.stdout[-350:]}")

    # ===================== K15：_scan_edition 原目录（含 -shm）零写入 =====================
    h_scan = tmp_root / "scan_shm"
    h_scan.mkdir()
    sdb = h_scan / "workbuddy.db"
    _sc1 = sqlite3.connect(str(sdb))
    _sc1.execute("PRAGMA journal_mode=WAL")
    _sc1.execute("CREATE TABLE sessions (id TEXT, user_id TEXT)")
    _sc1.commit()
    _sc1.execute("PRAGMA wal_autocheckpoint=0")
    _sc1.execute(f"INSERT INTO sessions VALUES ('scan1', '{UID_A}'), ('scan2', '{UID_B}')")
    _sc1.commit()
    # 确保 -shm 已生成
    _sc1.execute("SELECT COUNT(*) FROM sessions").fetchall()
    def _dir_finger(d):
        out = {}
        for f in sorted(Path(d).iterdir()):
            if f.is_file():
                st = f.stat()
                out[f.name] = (hashlib.sha256(f.read_bytes()).hexdigest(), st.st_mtime_ns, st.st_size)
        return out
    fp_before = _dir_finger(h_scan)
    _scan_res = mig._scan_edition(h_scan)
    fp_after = _dir_finger(h_scan)
    _sc1.close()
    check("K15/S-C#2：_scan_edition 非空 WAL 且 -shm 存在时统计正确且原目录所有文件（含 -shm）哈希/mtime 不变",
          _scan_res == (2, 2) and fp_before == fp_after,
          f"res={_scan_res} changed={[k for k in fp_after if fp_before.get(k) != fp_after.get(k)]} added={set(fp_after)-set(fp_before)}")

    # ===================== K18：测试结构性 home 防呆（忘设 env 也拒绝真实目录） =====================
    drv_guard = tmp_root / "drv_guard.py"
    drv_guard.write_text(f"""
import os, sys
os.environ["WORKBUDDY_MIGRATE_TEST_GUARD"] = "1"
os.environ.pop("WORKBUDDY_MIGRATE_HOME", None)  # 故意不设 home，模拟未来忘记设 env 的新增测试
sys.path.insert(0, r"{SCRIPTS}")
import migrate_project as mp
from pathlib import Path
from types import SimpleNamespace
res = []
try:
    import migrate
    res.append("UNSAFE")
except RuntimeError:
    res.append("BLOCKED")
os.environ["WORKBUDDY_MIGRATE_HOME"] = r"{tmp_root}"
import migrate_session as ms, migrate as mig
os.environ.pop("WORKBUDDY_MIGRATE_HOME")
for fn in (
    lambda: ms.resolve_edition("domestic"),
    lambda: mig._set_workbuddy_dir(Path.home() / ".workbuddy"),
    lambda: mp.resolve_edition("intl"),
    lambda: mp._edition_from_args(SimpleNamespace(dir="~/.workbuddy")),
):
    try:
        fn()
        res.append("UNSAFE")
    except RuntimeError:
        res.append("BLOCKED")
print("GUARD_RESULTS=", res)
""", encoding="utf-8")
    rg = run_py(drv_guard, tmp_root)  # run_py 会设 WORKBUDDY_MIGRATE_HOME，但脚本内 pop 掉测试真忘设的情况
    drv_guard.unlink(missing_ok=True)
    check("K18/S-D#1：guard 开启且忘设 home 时三脚本底层解析一律抛错拒绝真实目录（结构性防呆）",
          rg.returncode == 0 and "['BLOCKED', 'BLOCKED', 'BLOCKED', 'BLOCKED', 'BLOCKED']" in rg.stdout,
          f"out={rg.stdout[-200:]} err={rg.stderr[-200:]}")

    # ===================== K22：format_version bool 绕过、F-54 CLI 检测失败分支、codebuddy 检出、F-55 =====================
    # format_version "2" 与 True 均拒绝（隔离子进程或直接调 mp 的包读取函数）
    import tarfile
    for bad_ver, label in (("2", "字符串 '2'"), (True, "布尔 True")):
        pkg_p = tmp_root / f"badver_{label[-2:]}.wbproj"
        with tarfile.open(str(pkg_p), "w:gz") as tf:
            for nm, obj in (("manifest.json", {"format": mp.PKG_FORMAT, "format_version": bad_ver}),
                            ("sessions.json", []), ("usage.json", [])):
                b = json.dumps(obj).encode("utf-8")
                ti = tarfile.TarInfo(nm); ti.size = len(b)
                tf.addfile(ti, __import__("io").BytesIO(b))
        mp_home = tmp_root / ("mph_" + label[-1:])
        mk_wb(mp_home, "domestic", UID_B)
        r_bv = run_py(MP_SCRIPT, mp_home, "import", str(pkg_p), "--cwd", str(tmp_root), "--dry-run", "--yes", "--force")
        check(f"K22：format_version 为{label}时拒绝导入（不被绕过）",
              r_bv.returncode != 0 and "format_version" in (r_bv.stdout + r_bv.stderr),
              f"rc={r_bv.returncode}")

    # 真实 find_running_clients 能从 tasklist CSV 检出 CodeBuddy.exe（mock subprocess.run）
    _orig_srun = mig.subprocess.run
    try:
        class _FakeProc:
            returncode = 0
            stderr = ""
            stdout = '"CodeBuddy.exe","43210","Console","1","50,000 K"\n'
            args = ["tasklist", "/FO"]
        mig.subprocess.run = lambda *a, **k: _FakeProc()
        _orig_ps_sys = mig.platform.system
        mig.platform.system = lambda: "Windows"
        _fc = mig.find_running_clients()
        mig.platform.system = _orig_ps_sys
    finally:
        mig.subprocess.run = _orig_srun
    check("K22 核实：PROC_KEYWORDS 已含 codebuddy，find_running_clients 能检出 CodeBuddy.exe",
          _fc[1] is True and any("CodeBuddy" in x for x in _fc[0]), str(_fc))

    # F-54：进程检测失败 + --assume-clients-closed 的 CLI 级测试（子进程 driver 调 m.main()）
    for case_label, fake_fr, extra_args, expect_rc in [
        ("检测失败无确认参数被拦（exit 2）", ([], False), [], 2),
        ("检测失败带 --assume-clients-closed 放行（不 exit 2）", ([], False), ["--assume-clients-closed"], None),
        ("真检测到 CodeBuddy 进程时 --assume-clients-closed 仍拦截（exit 2）", (["CodeBuddy.exe"], True), ["--assume-clients-closed"], 2),
    ]:
        h_f54 = tmp_root / ("f54_" + str(abs(hash(case_label))))
        w54 = h_f54 / ".workbuddy"
        mk_wb(h_f54, "domestic", UID_A, "f54s1", cwd="C:/f54")
        code54 = f"""
import sys, os
sys.path.insert(0, r"{SCRIPTS}")
import migrate as m
m.find_running_clients = lambda: {fake_fr!r}
sys.argv = ["migrate.py", "--dir", r"{w54}", "--source", r"{UID_A}", "--target", r"{UID_B}",
            "--yes", "--force"] if False else ["migrate.py", "--dir", r"{w54}", "--source", r"{UID_A}", "--target", r"{UID_B}"] + {extra_args!r}
# 注意 --force 会连「真检测到客户端」也跳过，故基线不带 --force，只按用例加参数；源无其它数据会因退出码 3/非 2 结束，不影响守卫判定
try:
    m.main()
except SystemExit as e:
    print("EXIT_CODE=", e.code)
"""
        # 为保证「不带 --force」时正常放行用例能走完（无数据返回 3 也代表通过了守卫），期望退出码逻辑：
        # 拒绝守卫时固定为 2；放行时退出码不应为 2（可能为 0 或 3）
        drv54 = tmp_root / f"drv_f54_{abs(hash(case_label))}.py"
        drv54.write_text(code54, encoding="utf-8")
        r54 = run_py(drv54, h_f54)
        drv54.unlink(missing_ok=True)
        ec_lines = [l for l in r54.stdout.splitlines() if l.startswith("EXIT_CODE=")]
        ec_val = ec_lines[-1].split("=")[1].strip() if ec_lines else f"RC({r54.returncode})"
        ok54 = (ec_val == "2") if expect_rc == 2 else (ec_val != "2")
        check(f"K22 F-54 CLI：{case_label}", ok54, f"out={r54.stdout[-300:]} err={r54.stderr[-200:]}")

    # F-55：进程内调用 migrate() 源无数据返回 3 而不是抛 SystemExit(3)
    drv55 = tmp_root / "drv_f55.py"
    drv55.write_text(f"""
import sys, os, sqlite3
sys.path.insert(0, r"{SCRIPTS}")
import migrate as m
wb55 = r"{tmp_root / 'f55_wb' / '.workbuddy'}"
os.makedirs(wb55, exist_ok=True)
c = sqlite3.connect(os.path.join(wb55, "workbuddy.db"))
c.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, user_id TEXT)")
c.commit(); c.close()
m._set_workbuddy_dir(wb55)
m.BACKUP_DIR = m.WORKBUDDY_DIR / "migrate_backups"
try:
    rc = m.migrate(r"{UID_C}", target_uid=r"{UID_B}", skip_confirm=True)
    print("F55_RET=", rc)
except SystemExit as e:
    print("F55_SYSEXIT=", e.code)
""", encoding="utf-8")
    r55 = run_py(drv55, tmp_root)
    drv55.unlink(missing_ok=True)
    check("K22 F-55：migrate() 源无数据时返回 3 而不抛 SystemExit（内部控制流解耦）",
          r55.returncode == 0 and "F55_RET= 3" in r55.stdout, f"out={r55.stdout[-200:]}")

    # K16：跨 OS 导入时子目录大小写比较按源路径形态（Windows 源忽略大小写保留相对段大小写）
    _orig_ps16 = mp.platform.system
    try:
        mp.platform.system = lambda: "Darwin"
        _c16 = sqlite3.connect(":memory:")
        _c16.executescript(
            "CREATE TABLE spaces (id TEXT PRIMARY KEY, user_id TEXT, name TEXT, primary_folder_path TEXT,"
            " create_folder_path TEXT, deleted_at INTEGER, created_at INTEGER, updated_at INTEGER);"
            "CREATE TABLE space_folders (space_id TEXT, path TEXT, sort_order INTEGER DEFAULT 0);")
        mp._copy_space_to_target(
            _c16.cursor(), {"id": "sp16", "name": "跨OS组"},
            [{"path": "c:/work/proj/Sub Dir", "sort_order": 1}], "u1", "/mac/newproj", "C:/Work/Proj", 100)
        _fps16 = [r[0] for r in _c16.execute("SELECT path FROM space_folders")]
        _c16.close()
        check("K16/S-C#4：Windows 源路径子目录在模拟 POSIX 目标下按源大小写规则匹配并改写保留大小写",
              _fps16 == ["/mac/newproj/Sub Dir"], str(_fps16))
    finally:
        mp.platform.system = _orig_ps16

    print(f"\n[R4 自包含回归] 共 {len(passed)} 通过 / {len(failed)} 失败")
    if failed:
        print("FAILED LIST:", failed)
    return passed, failed


def unit_tests(home):
    """migrate.py / migrate_session.py 的纯函数级用例（不依赖 fixture 里的真实会话）"""
    # 安全兜底：单测全程把 WORKBUDDY_MIGRATE_HOME 锁到传入的临时 home，防止任何
    # 进程内调用 resolve_edition()（未显式传 home）意外解析到真实用户数据目录。
    os.environ["WORKBUDDY_MIGRATE_HOME"] = str(Path(home).resolve())
    import io as _io
    import json as _json
    import shutil as _sh
    import subprocess as _sp
    import tempfile as _tf
    from contextlib import closing, redirect_stdout as _redirect_stdout

    print("\n[22] 单元级用例（migrate.py / migrate_session.py）")
    tmp = Path(_tf.mkdtemp(prefix="wb-unit-"))
    conn_start = len(_OPEN_CONNS)
    old_env = os.environ.get("WORKBUDDY_MIGRATE_HOME")
    os.environ["WORKBUDDY_MIGRATE_HOME"] = str(tmp)
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        for m in ("migrate", "migrate_session"):
            sys.modules.pop(m, None)
        # ⚠️ import migrate 之前必须先 flush：migrate.py 顶层在 Windows 会把
        # sys.stdout 换成新的 TextIOWrapper，旧 wrapper 被 GC 时里面**块缓冲**的
        # 输出会一起丢失。stdout 重定向到文件/管道时（CI、`> log`）就会看不到
        # 前面所有 e2e 用例的结果，只剩单元用例，排查失败非常误导。
        sys.stdout.flush()
        sys.stderr.flush()
        import migrate  # type: ignore[import-not-found]  # scripts/ 已加入 sys.path
        import migrate_session as ms  # type: ignore[import-not-found]

        # [22.1] 跨 slug 同名正文 fail-fast：三组标签共用同一判据
        _dup = tmp / "dupslug"
        (_dup / "slugA").mkdir(parents=True, exist_ok=True)
        (_dup / "slugB").mkdir(parents=True, exist_ok=True)
        _fa = _dup / "slugA" / "s.jsonl"; _fa.write_text("A", encoding="utf-8")
        _fb = _dup / "slugB" / "s.jsonl"; _fb.write_text("B", encoding="utf-8")
        for _label in ("源侧正文", "目标侧原有正文", "被覆盖的目标旧对话正文"):
            try:
                ms._reject_duplicate_names(_dup / "bp", [_fa, _fb], _label)
                check(f"{_label}：同名正文应中止", False)
            except RuntimeError as _e:
                _m = str(_e)
                # 稳定契约：抛 RuntimeError + 两条完整路径都在消息里；
                # 具体措辞留给实现，免得润色文案就把测试打红
                check(f"{_label}：同名正文中止且列出两条完整路径",
                      str(_fa) in _m and str(_fb) in _m, _m[:200])
        try:
            ms._reject_duplicate_names(_dup / "bp", [_fa], "源侧正文")
            check("单文件不触发 fail-fast", True)
        except RuntimeError as _e:
            check("单文件不触发 fail-fast", False, str(_e)[:120])

        # [22.3] 备份缺件检查：full 与 precise 两条回滚共用同一函数
        _bp = tmp / "bpcheck"
        (_bp / "dst_files" / "slugX").mkdir(parents=True, exist_ok=True)
        (_bp / "dst_files" / "slugX" / "s.jsonl").write_text("x", encoding="utf-8")
        _pr = []
        ms._check_backup_files_present(_bp, {"dst_files": [{"rel": "slugX/s.jsonl"}]}, _pr)
        check("备份齐全时不记账", not _pr, str(_pr))
        _pr2 = []
        ms._check_backup_files_present(
            _bp, {"dst_files": [{"rel": "slugX/missing.jsonl"}]}, _pr2)
        check("备份缺件时记账", any("备份缺少" in x for x in _pr2), str(_pr2))
        # 旧平铺备份（meta 里只有 name、没有 rel）不能误报
        (_bp / "files").mkdir(parents=True, exist_ok=True)
        (_bp / "files" / "old.jsonl").write_text("x", encoding="utf-8")
        _pr3 = []
        ms._check_backup_files_present(_bp, {"src_files": [{"name": "old.jsonl"}]}, _pr3)
        check("旧平铺备份不误报", not _pr3, str(_pr3))
        # meta 值为 null 不能崩（本轮刚补的容错）
        _pr4 = []
        ms._check_backup_files_present(_bp, {"dst_files": None}, _pr4)
        check("meta 值为 null 不崩", not _pr4, str(_pr4))

        # [22.4] 旧平铺备份：读取路径必须回退到 name（rel 缺失）
        _bp2 = tmp / "bpflat"
        (_bp2 / "files").mkdir(parents=True, exist_ok=True)
        (_bp2 / "files" / "old.jsonl").write_text("OLD", encoding="utf-8")
        _fm = {"name": "old.jsonl", "path": str(tmp / "restored.jsonl")}
        _src2 = ms._backup_file_path(_bp2, "files", _fm)
        check("旧平铺备份：读取路径回退到 name",
              _src2.exists() and _src2.read_text(encoding="utf-8") == "OLD", str(_src2))
        # 新布局优先用 rel
        (_bp2 / "files" / "slugA").mkdir(parents=True, exist_ok=True)
        (_bp2 / "files" / "slugA" / "old.jsonl").write_text("NEW", encoding="utf-8")
        _fm2 = {"name": "old.jsonl", "rel": "slugA/old.jsonl"}
        _src3 = ms._backup_file_path(_bp2, "files", _fm2)
        check("新布局：读取路径用 rel",
              _src3.read_text(encoding="utf-8") == "NEW", str(_src3))

        # [24.1] helper 边界：空条目 / 越界 rel 绝不能退化成「组目录」。
        # 组目录 .exists() 为真，会走进 safe_copy → 先删 f["path"] 再 copytree，
        # 这是第二十四轮复核实测出来的破坏性回归。
        _bp3 = tmp / "bpsafe"
        (_bp3 / "files").mkdir(parents=True, exist_ok=True)
        check("空 meta 条目不返回组目录",
              ms._backup_file_path(_bp3, "files", {}) is None)
        check("只有 path 的条目不返回组目录",
              ms._backup_file_path(_bp3, "files", {"path": "/x"}) is None)
        for _bad in ("/etc/passwd", "C:/abs/x", "../outside", "a/../b", "", "\\\\srv\\share"):
            check("越界 rel 被拒绝：" + repr(_bad),
                  ms._backup_file_path(_bp3, "files", {"rel": _bad}) is None)
        check("非 dict 条目被拒绝",
              ms._backup_file_path(_bp3, "files", "junk") is None)
        _good = ms._backup_file_path(_bp3, "files", {"name": "a.jsonl"})
        check("正常条目指向组内文件而非组目录",
              _good is not None and _good.name == "a.jsonl" and _good != _bp3 / "files",
              str(_good))
        # 缺件检查对非法条目不能静默跳过，且不能与还原循环重复记两笔
        _pr5 = []
        ms._check_backup_files_present(_bp3, {"dst_files": [{"path": "/x"}]}, _pr5)
        check("非法条目：缺件检查不再静默跳过", bool(_pr5), str(_pr5))
        _dup = ms._backup_entry_invalid_msg({"path": "/x"})
        _pr6 = [_dup]
        ms._check_backup_files_present(_bp3, {"dst_files": [{"path": "/x"}]}, _pr6)
        check("非法条目不重复记账", len(_pr6) == 1, str(_pr6))

        # [25.1] 同族变体：rel 解析出来是「目录」而不是文件。
        # '.' / './' 退化成组目录，'slug' / 'slug/' 指向整个 slug 目录；
        # 目录 exists() 为真 → safe_copy 先删 f["path"] 再 copytree，
        # 且缺件检查看到目录存在不会记任何问题（静默）。
        for _dirish in (".", "./", "slug/", "slug"):
            check("目录型 rel 被拒绝：" + repr(_dirish),
                  ms._backup_file_path(_bp3, "files",
                                       {"rel": _dirish, "name": "x", "path": "/x"}) is None)
        check("name 回退也不能是 '.'",
              ms._backup_file_path(_bp3, "files", {"name": "."}) is None)
        check("name 回退也不能带尾斜杠",
              ms._backup_file_path(_bp3, "files", {"name": "slug/"}) is None)
        # 目录必须真的存在：否则 helper 不拦时也会因「缺件」记账，断言会恒真
        (_bp3 / "files" / "slug").mkdir(parents=True, exist_ok=True)
        _pr7 = []
        ms._check_backup_files_present(
            _bp3, {"src_files": [{"rel": "slug", "name": "x", "path": "/x"}]}, _pr7)
        check("目录型 rel：缺件检查不再静默", bool(_pr7), str(_pr7))
        # 反例：合法 v3 文件与 is_dir=True 的 tool-results 目录条目不能被误伤
        _ok_file = ms._backup_file_path(
            _bp3, "files", {"rel": "slugA/a.jsonl", "name": "a.jsonl", "path": "/x"})
        check("合法 v3 两段式 rel 不受影响",
              _ok_file is not None and _ok_file == _bp3 / "files" / "slugA" / "a.jsonl",
              str(_ok_file))
        _ok_dir = ms._backup_file_path(
            _bp3, "files", {"rel": "slugA/tool-results", "name": "tool-results",
                            "is_dir": True, "path": "/x"})
        check("合法 tool-results 目录条目不受影响",
              _ok_dir is not None and _ok_dir == _bp3 / "files" / "slugA" / "tool-results",
              str(_ok_dir))

        # [25.2] 结构网：只调 helper 的单测保证不了 6 个还原循环都在用它。
        # 三条断言分别钉住「调用点数量」「守卫数量」「内联表达式的位置」。
        import ast as _ast
        _src_txt = Path(ms.__file__).read_text(encoding="utf-8")
        _tree = _ast.parse(_src_txt)
        # 统计所有 Call（不只 Assign）：改成「直接作为实参传递」也照样计入
        _calls = sum(1 for _nd in _ast.walk(_tree)
                     if isinstance(_nd, _ast.Call)
                     and isinstance(_nd.func, _ast.Name)
                     and _nd.func.id == "_backup_file_path")
        check("5 处读取点（含统一源文件补齐 helper）全部调用 _backup_file_path", _calls == 5, str(_calls))
        # 5 = 源文件补齐 1 处 + 整库目标文件 1 处 + 精确回滚目标文件 2 处 + 缺件检查 1 处
        # （源侧循环统一收口进 _ensure_src_files_present，防重试/双丢且守卫集中不漂移）
        _guards = sum(1 for _nd in _ast.walk(_tree)
                      if isinstance(_nd, _ast.If)
                      and isinstance(_nd.test, _ast.Compare)
                      and isinstance(_nd.test.left, _ast.Name)
                      and _nd.test.left.id == "srcf"
                      and any(isinstance(_op, _ast.Is) for _op in _nd.test.ops)
                      and any(isinstance(_c, _ast.Constant) and _c.value is None
                              for _c in _nd.test.comparators))
        _guards += sum(1 for _nd in _ast.walk(_tree)
                       if isinstance(_nd, _ast.If)
                       and isinstance(_nd.test, _ast.BoolOp)
                       and isinstance(_nd.test.op, _ast.Or)
                       and any(isinstance(_v, _ast.Compare)
                               and isinstance(_v.left, _ast.Name)
                               and _v.left.id == "srcf"
                               and any(isinstance(_op, _ast.Is) for _op in _v.ops)
                               and any(isinstance(_c, _ast.Constant) and _c.value is None
                                       for _c in _v.comparators)
                               for _v in _nd.test.values))
        check("5 个读取点都有 srcf is None 守卫", _guards == 5, str(_guards))
        # 内联表达式用 AST 定位：多空格 / 单引号 / 换变量名都抓得到，
        # 唯一合法的一处是 helper 自己那行 `entry.get("rel") or entry.get("name")`。
        _helper = next((_nd for _nd in _tree.body
                        if isinstance(_nd, _ast.FunctionDef)
                        and _nd.name == "_backup_file_path"), None)
        _inline = []
        for _nd in _ast.walk(_tree):
            if (isinstance(_nd, _ast.BoolOp) and isinstance(_nd.op, _ast.Or)
                    and any(isinstance(_v, _ast.Call)
                            and isinstance(_v.func, _ast.Attribute)
                            and _v.func.attr == "get" and _v.args
                            and isinstance(_v.args[0], _ast.Constant)
                            and _v.args[0].value == "rel"
                            for _v in _nd.values)):
                _inline.append(_nd.lineno)
        _inside_helper = (_helper is not None
                          and all(_helper.lineno <= _ln <= _helper.end_lineno
                                  for _ln in _inline))
        # 拆成两条：helper 若改写成 IfExp（没有 Or 节点），红的是下一条
        # 「helper 内保留回退判据」，不会被误读成「内联表达式位置不对」。
        check("内联 rel/name 回退只允许在 helper 内",
              _helper is not None and _inside_helper, str(_inline))
        check("helper 内确实保留 rel/name 回退判据",
              bool(_inline) and _inside_helper,
              "若 helper 改写了回退写法，请同步更新本断言与实际判据")

        # [26.1] 写侧护栏：sanitizer 既不能误剔正常条目，也要挡住越界路径。
        # roots 必须是「两个 edition 根 + 备份自身」——只给一个根会把跨版本
        # 迁移的另一侧正文全部误剔（2026-11 首次启用失败的原因）。
        _root_a = tmp / "edA"
        _root_b = tmp / "edB"
        _bpz = tmp / "backupz"
        for _d in (_root_a, _root_b, _bpz):
            _d.mkdir(parents=True, exist_ok=True)
        _roots = (_root_a, _root_b, _bpz)
        _good_src = str(_root_a / "projects" / "slugA" / "a.jsonl")
        _good_dst = str(_root_b / "projects" / "slugB" / "b.jsonl")
        _good_bp = str(_bpz / "files" / "a.jsonl")
        _evil = str(tmp / "elsewhere" / "evil.jsonl")
        _meta_ok = {
            "src_files": [{"path": _good_src, "name": "a.jsonl"}],
            "dst_files": [{"path": _good_dst, "name": "b.jsonl"}],
            "override_files": [],
            "copied_to": [_good_dst, _good_bp],
        }
        _prz = []
        ms._sanitize_restore_paths(_meta_ok, _roots, _prz)
        check("sanitizer：两个 edition 根 + 备份自身的正常条目全保留",
              not _prz and len(_meta_ok["src_files"]) == 1
              and len(_meta_ok["dst_files"]) == 1
              and len(_meta_ok["copied_to"]) == 2,
              str(_prz) + " " + str(_meta_ok))
        _meta_bad = {
            "src_files": [{"path": _evil, "name": "evil.jsonl"}],
            "dst_files": None,
            "override_files": [],
            "copied_to": [_evil, _good_dst],
        }
        _prz2 = []
        ms._sanitize_restore_paths(_meta_bad, _roots, _prz2)
        check("sanitizer：越界还原路径被剔除并记账",
              len(_meta_bad["src_files"]) == 0
              and any("还原路径不在数据目录内" in x for x in _prz2), str(_prz2))
        check("sanitizer：越界清理路径被剔除并记账",
              _meta_bad["copied_to"] == [_good_dst]
              and any("清理路径不在数据目录内" in x for x in _prz2),
              str(_meta_bad["copied_to"]))

        # 根目录本身（cand == r）、内部符号链接逃逸一律拒绝
        _meta_root = {"src_files": [], "dst_files": [], "override_files": [],
                      "copied_to": [str(_root_a), str(_bpz)]}
        _pr_root = []
        ms._sanitize_restore_paths(_meta_root, _roots, _pr_root)
        check("sanitizer：目录根本身（cand == r）被拒绝删除",
              _meta_root["copied_to"] == [] and len(_pr_root) == 2, str(_meta_root))
        _outside_dir = tmp / "san-outside"
        _outside_dir.mkdir(parents=True, exist_ok=True)
        (_outside_dir / "s.txt").write_text("keep", encoding="utf-8")
        _link_in = _root_a / "projects" / "link-out"
        _link_in.parent.mkdir(parents=True, exist_ok=True)
        _made_link = False
        try:
            os.symlink(str(_outside_dir), str(_link_in), target_is_directory=True)
            _made_link = True
        except OSError:
            import subprocess as _sp_sub
            rr_lnk = _sp_sub.run(["cmd", "/c", "mklink", "/J", str(_link_in), str(_outside_dir)],
                                 capture_output=True)
            _made_link = (_link_in.exists() and rr_lnk.returncode == 0)
        if _made_link:
            _meta_sym = {"src_files": [], "dst_files": [], "override_files": [],
                         "copied_to": [str(_link_in / "s.txt")]}
            _pr_sym = []
            ms._sanitize_restore_paths(_meta_sym, (_root_a / "projects",), _pr_sym)
            check("sanitizer：projects 内指向外部目录的符号链接/联接点逃逸被拒绝",
                  _meta_sym["copied_to"] == [] and len(_pr_sym) == 1, str(_meta_sym))
        # 旧实现用字符串 startswith，<root>2 这种同前缀目录会被误放行
        _sibling = str(_root_a) + "2"
        _meta_pref = {"src_files": [{"path": str(Path(_sibling) / "evil.jsonl"),
                                     "name": "x"}], "copied_to": []}
        _prz3 = []
        ms._sanitize_restore_paths(_meta_pref, _roots, _prz3)
        check("sanitizer：同前缀目录不被误放行",
              len(_meta_pref["src_files"]) == 0, str(_meta_pref["src_files"]))
        # copied_to 里的脏值会在回滚的 Path(rel) 处 TypeError 崩在半途，同样要剔除
        _meta_junk = {"copied_to": [None, 123, _evil, _good_dst]}
        _prz4 = []
        ms._sanitize_restore_paths(_meta_junk, _roots, _prz4)
        check("sanitizer：非字符串 / 越界清理路径都剔除且记账",
              _meta_junk["copied_to"] == [_good_dst]
              and sum(1 for x in _prz4 if "已跳过" in x) == 3, str(_prz4))
        # 结构断言：rollback 里必须真的调用了它，防止再次被注释掉却只留实现
        _san_calls = [_nd for _nd in _ast.walk(_tree)
                      if isinstance(_nd, _ast.Call)
                      and isinstance(_nd.func, _ast.Name)
                      and _nd.func.id == "_sanitize_restore_paths"]
        check("rollback 已接回 _sanitize_restore_paths",
              len(_san_calls) == 1, str(len(_san_calls)))
        # 单测里的 roots 是测试自己传的，保证不了调用点也传对；钉住参数本身
        _roots_txt = (_ast.unparse(_san_calls[0].args[1])
                      if len(_san_calls) == 1 and len(_san_calls[0].args) > 1 else "")
        check("sanitizer roots 限定为两侧 projects_dir（不含 edition 根与备份目录）",
              all(x in _roots_txt for x in ("src_ep.projects_dir", "dst_ep.projects_dir"))
              and "src_ep.root" not in _roots_txt and "dst_ep.root" not in _roots_txt,
              _roots_txt)

        # [22.2] usage 缺表判定：rollback 的三处 ℹ️ 分支依赖它
        _uc = __import__("sqlite3").connect(str(tmp / "usage.db"))
        _uc.execute("CREATE TABLE sessions (id TEXT)"); _uc.commit()
        check("缺表时 _has_usage_table=False", ms._has_usage_table(_uc) is False)
        _uc.execute("CREATE TABLE session_usage (session_id TEXT)"); _uc.commit()
        check("有表时 _has_usage_table=True", ms._has_usage_table(_uc) is True)
        _uc.close()

        # ⚠️ 进程内一律禁止「向用户提问」。
        # require_clients_closed() 在真检测到客户端时会用 input() 问一次，判据是
        # sys.stdin.isatty() —— 那是**真实终端**的属性，跟 stdout 重定向到哪无关。
        # 直接 `python tests/run_tests.py`（开发者机器上最常见的跑法）会卡在一个
        # 没人看的提问上；而 `... 2>&1`（管道 stdin，立刻 EOF）又是好的。
        # 可运行性不能绑在 stdin 类型上，所以这里统一钉死成 False。
        # 需要覆盖提问行为的用例（2.12a）在自己那个块里临时改成 True。
        _orig_can_prompt = migrate._stdin_can_prompt
        migrate._stdin_can_prompt = lambda: False

        # --- 1) user_id 判定不能只看"含连字符" ---
        check("UUID 形态目录算账号",
              migrate._looks_like_uid("12345678-1234-1234-1234-123456789abc"))
        check("普通带连字符目录不算账号",
              not migrate._looks_like_uid("projects-backup"))
        check("非 UUID 短串不算账号", not migrate._looks_like_uid("abc-def"))

        # --- 2) Memory 重复迁移不得重复追加 ---
        mem = tmp / "memory"
        mem.mkdir(parents=True, exist_ok=True)
        migrate.MEMORY_DIR = mem
        suid, duid = "aaaaaaaa-1111-2222-3333-444444444444", "bbbbbbbb-1111-2222-3333-444444444444"

        def _blk(t):
            return f"<!-- RAW_JSON_START {{'memoryBlock':'{t}'}} RAW_JSON_END -->".replace("'", '"')

        (mem / f"{suid}_memory.md").write_text("# 源\n" + _blk("源账号记忆"), encoding="utf-8")
        (mem / f"{duid}_memory.md").write_text("# 目标\n" + _blk("目标自己的记忆"), encoding="utf-8")
        migrate.migrate_memory(suid, duid)
        migrate.migrate_memory(suid, duid)   # 故意再跑一次
        txt = (mem / f"{duid}_memory.md").read_text(encoding="utf-8")
        check("Memory 迁移后含源块", "源账号记忆" in txt)
        check("重复迁移不重复追加", txt.count("源账号记忆") == 1,
              f"出现 {txt.count('源账号记忆')} 次")

        # --- 2.5) 国际版不读平台 storage.json（否则 --intl 会拿到国内版 uid）---
        check("国际版目录不读平台 storage.json",
              migrate._storage_json_for(tmp / ".workbuddy-ai") is None)
        ai = tmp / ".workbuddy-ai"
        (ai / "storage" / "skeleton").mkdir(parents=True, exist_ok=True)
        (ai / "storage" / "skeleton" / "account-snapshot.json").write_text(
            _json.dumps({"primary": {"uid": "INTL-UID-0000"}}), encoding="utf-8"
        )
        migrate.WORKBUDDY_DIR = ai
        migrate.STORAGE_JSON = migrate._storage_json_for(ai)
        migrate.ACCOUNT_SNAPSHOT = ai / "storage" / "skeleton" / "account-snapshot.json"
        migrate.DB_PATH = tmp / "nonexistent.db"
        check("国际版 uid 取 account-snapshot",
              migrate.get_current_user_id() == "INTL-UID-0000")

        # --- 2.6) mcp.json 深度合并必须真的生效 ---
        c2 = tmp / "connectors2"
        (c2 / "src").mkdir(parents=True)
        (c2 / "tgt").mkdir(parents=True)
        (c2 / "src" / "mcp.json").write_text(
            _json.dumps({"mcpServers": {"A": {"command": "a"}, "B": {"command": "b"}}}),
            encoding="utf-8",
        )
        (c2 / "tgt" / "mcp.json").write_text(
            _json.dumps({"mcpServers": {"A": {"command": "a"}}}), encoding="utf-8"
        )
        migrate.CONNECTORS_DIR = c2
        migrate.migrate_connectors("src", "tgt")
        merged = _json.loads((c2 / "tgt" / "mcp.json").read_text(encoding="utf-8"))
        check("mcp.json 深度合并生效（顶层 key 已存在也要合并）",
              "B" in merged.get("mcpServers", {}), str(merged))
        migrate.migrate_connectors("src", "tgt")   # 幂等
        merged2 = _json.loads((c2 / "tgt" / "mcp.json").read_text(encoding="utf-8"))
        check("重复合并结果一致", merged2 == merged)

        # --- 2.7) 目标 connector 目录不存在时能被创建出来 ---
        c3 = tmp / "connectors3"
        (c3 / "src").mkdir(parents=True)
        (c3 / "src" / "mcp.json").write_text(_json.dumps({"mcpServers": {}}), encoding="utf-8")
        migrate.CONNECTORS_DIR = c3
        migrate.migrate_connectors("src", "brand-new")
        check("目标 connector 目录不存在时自动创建", (c3 / "brand-new").exists())

        # --- 2.8) memory 文件名也要做 UUID 校验 ---
        mem2 = tmp / "memory2"
        mem2.mkdir()
        (mem2 / "12345678-1234-1234-1234-123456789abc_memory.md").write_text("x", encoding="utf-8")
        (mem2 / "随便一个笔记_memory.md").write_text("x", encoding="utf-8")
        migrate.MEMORY_DIR = mem2
        migrate.CONNECTORS_DIR = tmp / "no-such-connectors"
        uids = migrate.get_all_user_ids()
        check("memory 里的 UUID 文件名算账号",
              "12345678-1234-1234-1234-123456789abc" in uids, str(uids))
        check("memory 里的非 UUID 文件名不算账号",
              "随便一个笔记" not in uids, str(uids))

        # --- 2.9) 进程检测要排除脚本自身 ---
        # 进程检测只有 migrate.py 一份实现（migrate_session.py 走薄委托），所以这里
        # 直接测 migrate 的那份；两处引用同一函数，行为一致。
        check("自身进程被排除",
              migrate._is_self_process(str(os.getpid()), "python migrate_session.py"))
        check("真实客户端不被误排除",
              not migrate._is_self_process("4321", "/Applications/WorkBuddy.app/WorkBuddy"))
        check("路径里恰好含 migrate.py 的第三方进程不被当成自己",
              not migrate._is_self_process("4321", "/opt/backup/migrate.py.bak/run"))
        check("非 Windows 的完整命令行能取出可读进程名",
              migrate._client_display_name(
                  "/Applications/WorkBuddy.app/Contents/MacOS/WorkBuddy --type=gpu",
                  "workbuddy") == "WorkBuddy")

        # --- 2.10) 非 WAL 库 checkpoint 不误报 ---
        nw = tmp / "nw.db"
        cn = _new_conn(nw)
        cn.execute("PRAGMA journal_mode=DELETE")
        cn.execute("CREATE TABLE t (a)")
        cn.commit()
        ok_nw = migrate._wal_checkpoint(cn.cursor(), "测试 ")
        cn.close()
        check("非 WAL 库 checkpoint 不误报占锁", ok_nw)

        # --- 2.10b) cwd_to_slug 要处理 UNC 路径（B）---
        check("普通盘符路径 slug 不变",
              ms.cwd_to_slug(r"C:\Users\alice\WorkBuddy") == "c-Users-alice-WorkBuddy",
              ms.cwd_to_slug(r"C:\Users\alice\WorkBuddy"))
        check("UNC 路径能算出 slug",
              ms.cwd_to_slug(r"\\server\share\proj") == "unc-server-share-proj",
              ms.cwd_to_slug(r"\\server\share\proj"))

        # --- 2.10c) 克隆标题每次都追加「（副本）」（E）---
        check("首次克隆加一次副本标记", ms._clone_title("标题") == "标题（副本）")
        check("克隆副本时再加一次", ms._clone_title("标题（副本）") == "标题（副本）（副本）")

        # --- 2.10d) find_project_files 不误带别的会话（G）---
        pj = tmp / "projects2"
        (pj / "slug-a").mkdir(parents=True)
        (pj / "slug-b").mkdir(parents=True)
        (pj / "slug-a" / "aaaa.jsonl").write_text("x", encoding="utf-8")
        (pj / "slug-b" / "aaaa1111.jsonl").write_text("x", encoding="utf-8")
        (pj / "slug-b" / "aaaa").mkdir()
        fake_ep = ms.EditionPaths(
            name="domestic", root=tmp, db=tmp / "x.db", memory_dir=tmp / "memory",
            connectors_dir=tmp / "conn", tasks_dir=tmp / "tasks", projects_dir=pj,
            sessions_dir=tmp / "sessions", backup_dir=tmp / "backups",
            account_snapshot=tmp / "snapshot.json",
        )
        hits = sorted(f.name for f in ms.find_project_files(fake_ep, "aaaa"))
        check("短 id 不会误带别的会话文件", hits == ["aaaa", "aaaa.jsonl"], str(hits))

        # --- 2.10e) get_connector_info 与 get_all_user_ids 判定一致（A）---
        cdir4 = tmp / "connectors4"
        (cdir4 / "12345678-1234-1234-1234-123456789abc").mkdir(parents=True)
        (cdir4 / ".12345678-1234-1234-1234-123456789abc").mkdir(parents=True)
        migrate.CONNECTORS_DIR = cdir4
        migrate.MEMORY_DIR = tmp / "no-such-memory"
        migrate.DB_PATH = tmp / "no-such.db"
        ci = set(migrate.get_connector_info())
        au = set(migrate.get_all_user_ids())
        check("隐藏目录不算 connector 账号",
              ".12345678-1234-1234-1234-123456789abc" not in ci, str(ci))
        check("两个函数的账号集合一致", ci == au, f"connector={ci} all={au}")

        # --- 2.11) 绑国际版时不得沿用国内版 storage.json（C2/C10）---
        intl_ep = ms.resolve_edition("intl")
        if intl_ep.root.exists():
            with intl_ep.bind_legacy():
                check("绑国际版后不再使用平台 storage.json",
                      ms.legacy.STORAGE_JSON is None, str(ms.legacy.STORAGE_JSON))
        else:
            # 空转必须说出来：fixture 缺国际版目录时这条断言什么也没测到，
            # 却会混进「通过」的计数里，掩盖真实缺口
            print("  ⏭️  fixture 里没有国际版目录，2.11 未执行（不算通过）")

        # --- 2.12) 检测不可信时：--force 放行、不 --force 拒绝 ---
        # 进程检测只有 migrate.py 一份实现，打桩点也在它那边；
        # migrate_session.require_clients_closed 是薄委托，走的是同一份逻辑。
        orig_find = migrate.find_running_clients
        orig_can_prompt = migrate._stdin_can_prompt
        try:
            # ⚠️ 必须一起桩掉「能不能问」：真检测到客户端时 require_clients_closed()
            # 会在 TTY 里 input() 等用户回答。这里打的是 find_running_clients 的桩，
            # 而 sys.stdin.isatty() 看的是**真实终端** —— 在开发者机器上直接
            # `python tests/run_tests.py`（管道 stdout 也没用，判的是 stdin）会让
            # 整套测试卡在这一行等一个没人看的回答。非 TTY 环境跑不出来的回归，
            # 所以显式桩成 False 把它钉死。
            migrate._stdin_can_prompt = lambda: False
            migrate.find_running_clients = lambda: ([], False)   # 模拟检测失败
            check("检测不可信 + --force 放行", ms.require_clients_closed(force=True))
            check("检测不可信且无 --force 时拒绝", not ms.require_clients_closed(force=False))
            check("migrate.py：检测不可信 + --force 放行",
                  migrate.require_clients_closed(force=True))
            check("migrate.py：检测不可信且无 --force 时拒绝",
                  not migrate.require_clients_closed(force=False))
            # --assume-clients-closed 只在【检测失败】这一档兜底，比 --force 温和：
            # 现在 migrate_session.py 也支持它了，两个脚本必须同口径
            check("检测不可信 + --assume-clients-closed 放行",
                  ms.require_clients_closed(force=False, assume_closed=True))
            check("migrate.py：检测不可信 + --assume-clients-closed 放行",
                  migrate.require_clients_closed(force=False, assume_closed=True))

            # 检测可信且确实发现了客户端：两种情况都该拒绝（除非 --force）
            migrate.find_running_clients = lambda: (["WorkBuddy.exe"], True)
            check("检测到客户端时拒绝（两个脚本一致）",
                  not ms.require_clients_closed(force=False)
                  and not migrate.require_clients_closed(force=False))
            # assume_closed 不是第二个 --force：真检测到客户端时必须照拦
            check("检测到客户端时 --assume-clients-closed 不放行",
                  not ms.require_clients_closed(force=False, assume_closed=True)
                  and not migrate.require_clients_closed(force=False, assume_closed=True))
            check("检测到客户端 + --force 才放行",
                  ms.require_clients_closed(force=True)
                  and migrate.require_clients_closed(force=True))

            # 检测可信且干净：应放行
            migrate.find_running_clients = lambda: ([], True)
            check("检测可信且无客户端时放行",
                  ms.require_clients_closed(force=False)
                  and migrate.require_clients_closed(force=False))

            # --- 2.12a) TTY 下会询问而不是直接拒绝（新增行为，必须罩住） ---
            # 上面把 _stdin_can_prompt 桩成 False 测的是「非终端 / 自动化」这条老路径；
            # 这里反过来桩成 True，验证真终端里确实会问、且回答决定放行与否。
            migrate._stdin_can_prompt = lambda: True
            migrate.find_running_clients = lambda: (["WorkBuddy.exe"], True)
            orig_ask = migrate._ask_yes_no
            try:
                migrate._ask_yes_no = lambda p: False
                check("TTY 下回答否 = 取消（等同旧行为的拒绝）",
                      not migrate.require_clients_closed(force=False))

                migrate._ask_yes_no = lambda p: True
                check("TTY 下回答 y = 强制继续（--force 之外的第二条出路）",
                      migrate.require_clients_closed(force=False))

                # --force 不该再打扰用户：明明已经说了"别问我"
                _asked = []
                migrate._ask_yes_no = lambda p: _asked.append(p) or True
                migrate.require_clients_closed(force=True)
                check("--force 时不再询问（已经显式授权过）", not _asked)
            finally:
                migrate._ask_yes_no = orig_ask
        finally:
            migrate.find_running_clients = orig_find
            migrate._stdin_can_prompt = orig_can_prompt

        # --- 2.12b) 回滚路径同样受「客户端必须关闭」守卫约束---
        # 迁移路径早有守卫，--rollback 却直接改库（UPDATE/DELETE/覆盖）+ 删文件。
        # 这里直接驱动 main()，断言检测不可信且未给 --force 时退出 2 且 rollback 未被调用。
        orig_argv = sys.argv
        orig_find = migrate.find_running_clients
        orig_rollback = ms.rollback
        calls = []
        try:
            migrate.find_running_clients = lambda: ([], False)      # 模拟检测不可信
            ms.rollback = lambda *a, **k: calls.append(a)      # 通过守卫后才该被调用

            sys.argv = ["migrate_session.py", "--rollback", "x", "--yes"]
            code = None
            try:
                ms.main()
            except SystemExit as e:
                code = e.code
            check("回滚路径：检测不可信且无 --force 时退出 2", code == 2, f"got={code}")
            check("回滚路径：未过守卫时不会执行 rollback", not calls, str(calls))

            sys.argv = ["migrate_session.py", "--rollback", "x", "--yes", "--force"]
            try:
                ms.main()
            except SystemExit:
                pass
            check("回滚路径：--force 时才走到 rollback", bool(calls), str(calls))
        finally:
            sys.argv = orig_argv
            migrate.find_running_clients = orig_find
            ms.rollback = orig_rollback

        # --- 3) home 被覆盖时不得读真实机器 storage.json ---
        sp_ = migrate._get_storage_json_path()
        check("fixture home 下不会读到真实机器 storage.json",
              sp_ is None or str(tmp) in str(sp_), f"got={sp_}")

        # --- 4) 数据库备份走 sqlite backup API ---
        dbp = tmp / "workbuddy.db"
        c = _new_conn(dbp)
        c.execute("CREATE TABLE t (a TEXT)")
        c.execute("INSERT INTO t VALUES ('x')")
        c.commit()
        c.close()
        bak = tmp / "bak.db"
        ok = migrate._backup_db(dbp, bak)
        c2 = _new_conn(bak)
        n = c2.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        c2.close()
        check("数据库备份用 backup API 且内容完整", ok and n == 1)
        # migrate_session 的整库快照同样可用（源库只读打开）
        check("snapshot_db 可用", ms.snapshot_db(dbp, tmp / "snap.db"))

        # --- 4.5) 回滚要撤销"迁移新建"的目标 memory / connectors（C7）---
        mem3 = tmp / "memory3"
        mem3.mkdir()
        conn3 = tmp / "connectors5"
        migrate.MEMORY_DIR = mem3
        migrate.CONNECTORS_DIR = conn3
        migrate.BACKUP_DIR = tmp / "backups3"
        migrate.DB_PATH = tmp / "nonexistent3.db"
        btag = migrate.create_backup("tgt-uid-0000", "20260921000000")
        # 模拟"迁移前目标账号没有 memory/connectors，迁移后才出现"
        (mem3 / "tgt-uid-0000_memory.md").write_text("迁移新建", encoding="utf-8")
        (conn3 / "tgt-uid-0000").mkdir(parents=True)
        migrate.rollback(btag, skip_confirm=True)
        check("回滚撤销了迁移新建的 Memory",
              not (mem3 / "tgt-uid-0000_memory.md").exists())
        check("回滚撤销了迁移新建的 Connectors",
              not (conn3 / "tgt-uid-0000").exists())

        # --- 4.6) 回滚的两个守卫（meta 兜底 / 边车清理顺序）---
        # 备份目录里既没有 meta.json 也没有 workbuddy.db 时：
        #   ① 不能因 meta 未绑定而 NameError 崩栈
        #   ② 不能先删活库的 -wal / -shm —— 数据一点没恢复却把未 checkpoint 的
        #      WAL 删掉 = 永久丢失
        live = tmp / "live.db"
        lc = _new_conn(live)
        lc.execute("CREATE TABLE t (a)")
        lc.commit()
        lc.close()
        live_wal = Path(str(live) + "-wal")
        live_shm = Path(str(live) + "-shm")
        live_wal.write_bytes(b"pending-wal")
        live_shm.write_bytes(b"pending-shm")
        migrate.DB_PATH = live
        migrate.BACKUP_DIR = tmp / "backups4"
        weird = migrate.BACKUP_DIR / "20260921000000_deadbeef"
        weird.mkdir(parents=True)
        (weird / "deadbeef").mkdir()   # 只有目标账号 connector 目录，没有 meta / db
        crashed = False
        try:
            migrate.rollback("20260921000000_deadbeef", skip_confirm=True)
        except SystemExit:
            crashed = True
        except Exception as e:      # noqa: BLE001 - 单元用例要抓住任何崩栈
            crashed = True
            print(f"    异常: {e!r}")
        check("无 meta.json 的备份回滚不崩栈", not crashed)
        check("无 workbuddy.db 的备份不会删活库 -wal", live_wal.exists())
        check("无 workbuddy.db 的备份不会删活库 -shm", live_shm.exists())

        # --- 4.7) 回滚遇到损坏的 meta.json：给可操作提示，而不是 traceback ---
        # meta.json 是半截损坏时（写到一半断电），migrate_session.rollback() 以前是
        # 裸 json.loads，且发生在"要不要回滚"的确认询问之前 → 用户连提示都看不到。
        badroot = tmp / "badbackups"
        badbp = badroot / "20260922000000_domestic2intl_12345678"
        badbp.mkdir(parents=True)
        (badbp / "meta.json").write_text('{"from_edition": "domest', encoding="utf-8")
        code = None
        try:
            ms.rollback(badbp.name, backup_root=str(badroot), assume_yes=True)
        except SystemExit as e:
            code = e.code
        except Exception as e:      # noqa: BLE001 - 单元用例要抓住任何崩栈
            code = f"EXC {e!r}"
        check("损坏的 meta.json 不会 traceback（退出码 1）", code == 1, f"got={code}")

        WTGT = "aaaaaaaa-1111-2222-3333-444444444444"      # 目标账号
        WEMPTY = "bbbbbbbb-1111-2222-3333-444444444444"    # 只有一条重复 memory → 合并无新增
        WDATA = "cccccccc-1111-2222-3333-444444444444"     # 有 session + 新 memory
        # --- 4.8) 向导：源账号"合并后无新增"(exit 3) 之后可以换源重试 ---
        # 以前 SystemExit 直接穿透向导：挑了个没有新内容的源账号就被踢出进程，
        # 而向导本来正好能让他换一个源再试一次。
        # ⚠️ 必须用 _set_workbuddy_dir() 整体重绑：只改 migrate.WORKBUDDY_DIR
        # 的话 DB_PATH 等仍然指向真实数据目录（2026-09-23 事故就是这么发生的）。
        wroot = tmp / "wizard" / ".workbuddy"
        wroot.mkdir(parents=True)
        orig_dir = migrate.WORKBUDDY_DIR
        wc = _new_conn(wroot / "workbuddy.db")
        wc.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, user_id TEXT, title TEXT, "
            "status TEXT, created_at INTEGER, updated_at INTEGER, last_activity_at INTEGER, "
            "cwd TEXT, model TEXT, mode TEXT, custom_title TEXT)")
        wc.execute("INSERT INTO sessions VALUES ('t1',?,?,'',1,1,1,'','','','')",
                   (WTGT, "target"))
        wc.execute("INSERT INTO sessions VALUES ('d1',?,?,'',1,1,1,'','','','')",
                   (WDATA, "with data"))
        wc.commit()
        wc.close()
        wmem = wroot / "memory"
        wmem.mkdir()
        dup = '<!-- RAW_JSON_START {"memoryBlock":"dup"} RAW_JSON_END -->'
        for uid in (WTGT, WEMPTY):
            (wmem / f"{uid}_memory.md").write_text(dup, encoding="utf-8")
        migrate._set_workbuddy_dir(wroot)
        try:
            # _set_workbuddy_dir() 会 resolve()（--dir 传相对路径时 as_uri() 才不会抛），
            # 而 wroot 可能还是 8.3 短路径（USER~1），直接比字符串会假失败
            assert migrate.DB_PATH.resolve() == (wroot / "workbuddy.db").resolve(), migrate.DB_PATH
            all_uids = sorted(migrate.get_all_user_ids())
            check("向导用例：三个账号都被扫到", len(all_uids) == 3, str(all_uids))
            # ⚠️ input 平时是 builtins 的名字、不是 migrate 的模块属性：
            # 打完桩若把它设回 None，后续用例里 migrate 内的 input(...) 会变成
            # 「NoneType is not callable」，Ctrl-C 那条用例就跟着假失败。
            _had_input = hasattr(migrate, "input")
            _orig_input = getattr(migrate, "input", None)
            seq = iter([str(all_uids.index(WTGT) + 1),
                        str(all_uids.index(WEMPTY) + 1),
                        str(all_uids.index(WDATA) + 1)])
            migrate.input = lambda p="": next(seq)
            # ⚠️ 这两个桩用完必须还原：不还原的话后面「Ctrl-C 返回否」那条用例
            # 拿到的是这里的 lambda（恒 True），会假失败。
            _orig_yes_no = migrate._ask_yes_no
            migrate._ask_yes_no = lambda p: True
            escaped = None
            try:
                migrate.interactive_migrate(skip_edition_prompt=True, skip_confirm=True)
            except SystemExit as e:
                escaped = e.code
            finally:
                migrate._ask_yes_no = _orig_yes_no
                if _had_input:
                    migrate.input = _orig_input
                else:
                    del migrate.input
            check("无新增内容后不再直接退出进程", escaped is None, f"SystemExit={escaped}")
            con = None
            try:
                con = _new_conn(wroot / "workbuddy.db")
                moved = con.execute(
                    "SELECT COUNT(*) FROM sessions WHERE user_id = ?", (WTGT,)).fetchone()[0]
            finally:
                if con is not None:
                    con.close()
            check("换源后第二轮真的迁移了", moved == 2, f"target sessions={moved}")
        finally:
            migrate._set_workbuddy_dir(orig_dir)

        # --- 4.9) 两份登录态不一致时以客户端登录态为准（v1.6.3 口径）---
        # 选错目标账号 = 整个账号的 session 被改到面板看不到的 uid 下（对话"消失"）。
        # v1.6.3 起口径固定为 account-snapshot → 平台 storage.json → DB 反推，
        # 不再把两份登录态的冲突交给用户仲裁；但每一次回落都必须留下可见痕迹，
        # 且"只剩 DB 反推"时必须能被调用方识别出来（整账号迁移会拦一次）。
        arb = tmp / "arb" / ".workbuddy"
        (arb / "storage" / "skeleton").mkdir(parents=True)
        A, B = "aaaaaaaa-1111-2222-3333-444444444444", "bbbbbbbb-1111-2222-3333-444444444444"
        snap = arb / "storage" / "skeleton" / "account-snapshot.json"
        snap.write_text(_json.dumps({"primary": {"uid": A}}), encoding="utf-8")
        plat = arb / "platform-storage.json"
        plat.write_text(_json.dumps({"genie.userId": B}), encoding="utf-8")
        arb_dir, arb_storage = migrate.WORKBUDDY_DIR, migrate.STORAGE_JSON
        migrate._set_workbuddy_dir(arb)
        try:
            # 本机没有平台 storage.json，直接把候选路径指到临时文件上
            migrate.STORAGE_JSON = plat
            picked = migrate.get_current_user_id(verbose=False)
            check("两份登录态不一致时以客户端登录态为准", picked == A, f"got={picked}")
            # 客户端登录态读不到时才回落到扩展侧记录，且回落路径必须真的能走到
            snap.write_text(_json.dumps({}), encoding="utf-8")
            picked2 = migrate.get_current_user_id(verbose=False)
            check("读不到 account-snapshot 时回落到 storage.json", picked2 == B,
                  f"got={picked2}")
            # 两份都读不到（且临时目录里没有 DB）时不能假装有结果
            migrate.STORAGE_JSON = None
            picked3 = migrate.get_current_user_id(verbose=False)
            check("两份登录态都没有时不假装有结果", picked3 == "", f"got={picked3}")
        finally:
            migrate.STORAGE_JSON = arb_storage
            migrate._set_workbuddy_dir(arb_dir)

        # --- 5) 含中文的 mcp.json 必须按 utf-8 解析 ---
        cdir = tmp / "connectors" / "12345678-1234-1234-1234-123456789abc"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "mcp.json").write_text(
            _json.dumps({"mcpServers": {"中文服务": {"command": "x"}}}, ensure_ascii=False),
            encoding="utf-8",
        )
        migrate.CONNECTORS_DIR = tmp / "connectors"
        info = migrate.get_connector_info()
        check("中文 mcp.json 能解析出 server",
              any(v.get("mcp_servers") == 1 for v in info.values()), str(info))

        # --- 6) 正文 id 改写只动 sessionId 字段，不动正文文本 ---
        old_sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        new_sid = "11111111-2222-3333-4444-555555555555"
        jf = tmp / "s.jsonl"
        jf.write_text(
            '{"sessionId":"' + old_sid + '","text":"引用旧 id ' + old_sid + '"}\n',
            encoding="utf-8",
        )
        ms._rewrite_session_id(jf, old_sid, new_sid)
        t = jf.read_text(encoding="utf-8")
        check("sessionId 字段已改写", f'"sessionId":"{new_sid}"' in t, t)
        check("正文里同串 id 不被误改", t.count(old_sid) == 1, t)

        # --- 6.5) .meta.json / .file-rollback.ndjson / 目录内文件也要改写---
        # 这两种附属文件此前没有专门用例，只靠后缀 .json / .ndjson "侥幸"命中
        tree = tmp / "tree"
        (tree / "inner").mkdir(parents=True)
        (tree / "s.meta.json").write_text('{"sessionId":"' + old_sid + '"}', encoding="utf-8")
        (tree / "s.file-rollback.ndjson").write_text(
            '{"sessionId":"' + old_sid + '"}\n', encoding="utf-8"
        )
        (tree / "inner" / "t.txt").write_text(
            '{"sessionId":"' + old_sid + '"}', encoding="utf-8"
        )
        ms._rewrite_tree_ids(tree, old_sid, new_sid)
        check("_rewrite_tree_ids 改写 .meta.json",
              f'"sessionId":"{new_sid}"' in (tree / "s.meta.json").read_text(encoding="utf-8"))
        check("_rewrite_tree_ids 改写 .file-rollback.ndjson",
              f'"sessionId":"{new_sid}"' in (tree / "s.file-rollback.ndjson").read_text(encoding="utf-8"))
        check("_rewrite_tree_ids 递归改写目录内文件",
              f'"sessionId":"{new_sid}"' in (tree / "inner" / "t.txt").read_text(encoding="utf-8"))

        chk = tmp / "chk.jsonl"
        chk.write_text('{"sessionId":"' + new_sid + '","text":"' + old_sid + '"}\n',
                       encoding="utf-8")
        check("_contains_old_session_id 不把正文里的旧 id 当残留",
              not ms._contains_old_session_id(chk, old_sid))
        chk.write_text('{"sessionId":"' + old_sid + '"}\n', encoding="utf-8")
        check("_contains_old_session_id 能识别残留字段",
              ms._contains_old_session_id(chk, old_sid))

        # 带空格的写法 `"sessionId": "<sid>"`：改写与残留校验必须用同一套正则。
        # 以前改写用 \s* 容忍空格、校验用字面量针 → 改写得到但校验查不出（漏报）。
        sp = tmp / "spaced.jsonl"
        sp.write_text('{"sessionId": "' + old_sid + '"}\n', encoding="utf-8")
        check("带空格写法能被识别为残留", ms._contains_old_session_id(sp, old_sid))
        ms._rewrite_session_id(sp, old_sid, new_sid)
        sp_txt = sp.read_text(encoding="utf-8")
        check("带空格写法同样会被改写",
              new_sid in sp_txt and old_sid not in sp_txt, sp_txt)
        check("改写后不再报残留", not ms._contains_old_session_id(sp, old_sid))

        # --- 7) --rollback 与 --source 互斥；--rollback 支持 --yes ---
        # 注：migrate.py 现在也有「客户端必须关闭」检测，
        # 单元用例一律带 --force，否则在客户端运行时会先被拦下，测不到真正的断言点。
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        # 剥掉沙箱 PYTHONPATH：脚本检测到它会 os.execv re-exec，Windows 上
        # 原进程立即退出 0，真实退出码被吞（与 run() 同一处理）
        env.pop("PYTHONPATH", None)
        r = _sp.run(
            [sys.executable, str(ROOT / "scripts" / "migrate.py"),
             "--rollback", "x", "--source", "y", "--force"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=60,
        )
        out = r.stdout + r.stderr
        check("--rollback 与 --source 同给时报错", r.returncode != 0 and "不能与" in out, out[-200:])

        r = _sp.run(
            [sys.executable, str(ROOT / "scripts" / "migrate.py"),
             "--rollback", "no-such-tag", "--yes", "--force"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=60,
        )
        out = r.stdout + r.stderr
        check("--rollback --yes 不再等待人工确认", "备份不存在" in out, out[-200:])

        # 标签本身是路径时必须拒绝（否则会被拼进备份目录做 rmtree/copytree）
        r = _sp.run(
            [sys.executable, str(ROOT / "scripts" / "migrate.py"),
             "--rollback", "../../etc", "--yes", "--force"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=60,
        )
        out = r.stdout + r.stderr
        check("--rollback 拒绝含路径分隔符的标签",
              r.returncode != 0 and "不合法" in out, out[-200:])

        # migrate_session.py 的 --rollback 同样要拒绝路径形态的标签：
        # 它以前不校验，load_backup() 会把标签直接拼进候选备份根目录
        r = _sp.run(
            [sys.executable, str(ROOT / "scripts" / "migrate_session.py"),
             "--rollback", "../../etc", "--yes", "--force"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=60,
        )
        out = r.stdout + r.stderr
        check("migrate_session --rollback 也拒绝路径形态标签",
              r.returncode != 0 and "不合法" in out, out[-200:])
        # 「不合法」和「找不到」必须是两个不同的事实：混成一句会先打
        # "❌ 标签不合法"紧接着又打"❌ 找不到备份: ../../etc"
        _bp_inv, _why_inv = ms.find_backup("../../etc")
        _bp_nf, _why_nf = ms.find_backup("20990101000000_no_such_backup")
        check("非法标签的理由是 invalid", _bp_inv is None and _why_inv == "invalid",
              f"got={_why_inv}")
        check("合法但不存在的理由是 notfound", _bp_nf is None and _why_nf == "notfound",
              f"got={_why_nf}")
        _buf = _io.StringIO()
        try:
            with _redirect_stdout(_buf):
                ms.rollback("../../etc", assume_yes=True)
        except SystemExit:
            pass
        out_inv = _buf.getvalue()
        check("非法标签只报一次『不合法』，不再接着报『找不到』",
              "不合法" in out_inv and "找不到备份" not in out_inv, out_inv[-300:])

        # --- 8) 依赖参数缺失时明确报错（以前会被静默忽略）---
        r = _sp.run(
            [sys.executable, str(ROOT / "scripts" / "migrate.py"), "--target", "some-uid", "--force"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=60,
        )
        out = r.stdout + r.stderr
        check("--target 单独给会报错", r.returncode != 0 and "必须与 --source" in out, out[-200:])

        r = _sp.run(
            [sys.executable, str(ROOT / "scripts" / "migrate.py"), "--generate-commands", "--force"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=60,
        )
        out = r.stdout + r.stderr
        check("--generate-commands 单独给会报错",
              r.returncode != 0 and "必须与 --restore-tasks" in out, out[-200:])

        # --- 9) 目标账号裁决与静默失败修复的回归点 ---
        # 9.1) 路径在别处的同名脚本不能被当成自己（误报会静默关掉客户端检测）
        check("第三方目录下的 migrate.py 不被当成自己",
              not migrate._is_self_process("4321", "python /opt/other/project/migrate.py"))
        check("裸脚本名仍被当成自己（已知局限，误拦可用 --force）",
              migrate._is_self_process("4321", "python migrate_session.py"))

        # 9.2) 目标侧的空壳不算「已有」，要从源补齐；同名不同值要报冲突而不是静默
        c6 = tmp / "connectors6"
        (c6 / "src").mkdir(parents=True)
        (c6 / "tgt").mkdir(parents=True)
        (c6 / "src" / "mcp.json").write_text(
            _json.dumps({"mcpServers": {"A": {"command": "src-cmd", "args": ["--x"]}}}),
            encoding="utf-8",
        )
        (c6 / "tgt" / "mcp.json").write_text(
            _json.dumps({"mcpServers": {"A": {"command": "", "args": []}}}),
            encoding="utf-8",
        )
        migrate.CONNECTORS_DIR = c6
        migrate.migrate_connectors("src", "tgt")
        merged3 = _json.loads((c6 / "tgt" / "mcp.json").read_text(encoding="utf-8"))
        check("目标侧空壳（空串 / 空列表）从源补齐",
              merged3.get("mcpServers", {}).get("A")
              == {"command": "src-cmd", "args": ["--x"]}, str(merged3))
        st = migrate.deep_merge_dict(
            {"mcpServers": {"A": {"command": "src-cmd", "args": ["--x"]}}},
            {"mcpServers": {"A": {"command": "tgt-cmd", "args": ["--y"]}}},
        )
        check("同名不同值报为冲突而不是静默",
              st["conflicts"] == ["mcpServers.A.command", "mcpServers.A.args"], str(st))

        # 9.3) connect_rw 不得凭空创建空库
        before_names = set(p.name for p in tmp.iterdir())
        _rw_raised = False
        try:
            ms.connect_rw(tmp / "no-such-db.db")
        except RuntimeError:
            _rw_raised = True
        check("connect_rw 对不存在的库报错", _rw_raised)
        check("connect_rw 没有凭空建出空库",
              set(p.name for p in tmp.iterdir()) == before_names)

        # 9.4) 确认询问遇到 Ctrl-C 返回「否」而不是抛 traceback
        import builtins as _builtins
        _orig_input = _builtins.input

        def _kb(*a, **k):
            raise KeyboardInterrupt

        try:
            _builtins.input = _kb
            check("确认询问遇到 Ctrl-C 返回否而不是抛异常",
                  migrate._ask_yes_no("test?") is False)
        finally:
            _builtins.input = _orig_input

        # 9.5) memory 文件名的账号判定与 get_all_user_ids 一致
        mem4 = tmp / "memory4"
        mem4.mkdir()
        (mem4 / "随便一个笔记_memory.md").write_text("x", encoding="utf-8")
        migrate.MEMORY_DIR = mem4
        migrate.DB_PATH = tmp / "no-such4.db"
        check("get_memory_sizes 不把非 UUID 文件名当账号",
              "随便一个笔记" not in migrate.get_memory_sizes(),
              str(migrate.get_memory_sizes()))

        # 9.6) _to_int：脏时间戳的容错（此前只被 e2e 间接扫到，fixture 里
        # 根本没有脏数据 —— 等于没测。这里直接打表 + 走一遍真实调用点）
        _ti = ms._to_int
        check("_to_int 空值回退默认值",
              _ti(None) == 0 and _ti("") == 0 and _ti(None, -1) == -1)
        check("_to_int 正常数字与负数",
              _ti(0) == 0 and _ti("123") == 123 and _ti(-7) == -7)
        # 真正的回归场景：某次导出把时间戳写成了 ISO 字符串，int() 会 ValueError
        check("_to_int ISO 串不炸（这就是它存在的原因）",
              _ti("2026-09-21T10:30:00.000Z") == 0
              and _ti("2026-09-21T10:30:00.000Z", 1) == 1)
        check("_to_int 其它脏输入不炸",
              _ti("abc") == 0 and _ti([]) == 0 and _ti({}) == 0
              and _ti("12.5") == 0)
        # REAL 列会给出真正的 float（不是 "12.5" 这种字符串），能 truncate 就别丢
        check("_to_int 真 float 按 int() 截断", _ti(12.7) == 12 and _ti(-0.5) == 0)

        # 走一遍真实调用点：collect_info() 在 --list 的循环里被调用，
        # 一条脏数据以前会让整个命令崩。fixture 里造不出这种数据，只能手搓。
        _ti_sid = "aaaaaaaa-0000-4000-8000-000000000001"
        # 用 resolve_edition 而不是手搓 EditionPaths：这个 dataclass 字段多
        # （connectors_dir / sessions_dir / account_snapshot…），缺一个就炸，
        # 而这里只想验证时间戳容错
        _ti_ep = ms.resolve_edition("domestic")
        _ti_row = {
            "id": _ti_sid,
            "title": "脏时间戳会话",
            "created_at": "2026-09-21T10:30:00.000Z",   # ISO 串，不是数字
            "updated_at": None,                          # 空
            "last_activity_at": "not-a-number",          # 完全不是数字
        }
        _ti_info = None
        try:
            _ti_info = ms.collect_info(_ti_ep, _ti_row, deep=False)
        except Exception as _e:
            check("collect_info 遇脏时间戳不抛异常", False,
                  f"{type(_e).__name__}: {_e}")
        if _ti_info is not None:
            check("collect_info 遇脏时间戳不抛异常", True)
            check("collect_info 脏时间戳被容错成 0",
                  _ti_info.created_at == 0 and _ti_info.updated_at == 0
                  and _ti_info.last_activity_at == 0,
                  f"{_ti_info.created_at}/{_ti_info.updated_at}/"
                  f"{_ti_info.last_activity_at}")

        # 9.6) 原子写失败要向上抛，且不留 .tmp
        d_target = tmp / "atomic-target"
        d_target.mkdir()
        _aw_raised = False
        try:
            migrate._atomic_write_text(d_target, "{}")
        except OSError:
            _aw_raised = True
        check("原子写目标不可写时报错", _aw_raised)
        check("原子写失败后没有残留 .tmp", not (tmp / "atomic-target.tmp").exists())

        # [22.5] 分组（spaces）重映射：「迁移成功但对话在分组/最近里隐身」的根因
        # 是 space_id 仍指向源版本的分组（目标库 spaces 表没有这个 id）。
        # 合成双版本库覆盖 reused / copied / cleared / kept 四路 + 回滚逆操作
        # + --repair-spaces CLI。不依赖 fixture 里的真实会话。
        _sp_home = tmp / "space-home"
        _sp_dom = ms.resolve_edition("domestic", home=_sp_home)
        _sp_intl = ms.resolve_edition("intl", home=_sp_home)
        _SP_UID_D = "11111111-1111-1111-1111-111111111111"
        _SP_UID_I = "22222222-2222-2222-2222-222222222222"

        def _sp_mkdb(ep, folders_extra):
            ep.root.mkdir(parents=True, exist_ok=True)
            c = _new_conn(ep.db)
            c.executescript(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, user_id TEXT,"
                " title TEXT, status TEXT DEFAULT 'Pending', created_at INTEGER,"
                " updated_at INTEGER, last_activity_at INTEGER, deleted_at INTEGER,"
                " space_id TEXT);"
                "CREATE TABLE spaces (id TEXT PRIMARY KEY, user_id TEXT NOT NULL,"
                " device_id TEXT NOT NULL, name TEXT NOT NULL, primary_folder_path TEXT,"
                " create_folder_path TEXT, pinned INTEGER NOT NULL DEFAULT 0,"
                " sort_order INTEGER, status TEXT NOT NULL DEFAULT 'active',"
                " transport TEXT NOT NULL DEFAULT 'local',"
                " deleted_at INTEGER NOT NULL DEFAULT -1,"
                " created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,"
                " last_activity_at INTEGER);"
            )
            # 真实 _migrate_cross 在验证前会写 session_usage、登记 workspaces；
            # 缺表会在验证前抛 OperationalError 让「验证失败」断言假绿（评审员指出的假阳性）
            c.execute("CREATE TABLE session_usage (session_id TEXT PRIMARY KEY, used INTEGER)")
            c.execute("CREATE TABLE workspaces (path TEXT, last_opened_at INTEGER)")
            if folders_extra:
                c.execute("CREATE TABLE space_folders (space_id TEXT NOT NULL,"
                          " path TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0,"
                          " type TEXT NOT NULL DEFAULT 'local', display_name TEXT)")
            else:
                c.execute("CREATE TABLE space_folders (space_id TEXT NOT NULL,"
                          " path TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0)")
            c.commit()
            return c

        def _sp_add_space(c, sid, uid, name, path, activity=1000):
            c.execute("INSERT INTO spaces (id, user_id, device_id, name,"
                      " primary_folder_path, created_at, updated_at, last_activity_at)"
                      " VALUES (?,?,?,?,?,?,?,?)",
                      (sid, uid, "dev-1", name, path, 1000, 1000, activity))
            c.execute("INSERT INTO space_folders (space_id, path, sort_order)"
                      " VALUES (?,?,0)", (sid, path))
            c.commit()

        check("路径归一化：尾部分隔符不影响比较",
              ms._norm_fs_path("C:/proj/alpha/") == ms._norm_fs_path("C:/proj/alpha"))
        if platform.system() == "Windows":
            check("路径归一化：反斜杠与大小写（Windows）",
                  ms._norm_fs_path("C:\\Proj\\Alpha") == ms._norm_fs_path("c:/proj/alpha"))

        _sp_cd = _sp_mkdb(_sp_dom, True)
        _sp_ci = _sp_mkdb(_sp_intl, False)   # 国际版少 type/display_name 列（版本漂移）
        _sp_add_space(_sp_cd, "spA-dom", _SP_UID_D, "alpha", "C:\\proj\\alpha")
        _sp_add_space(_sp_ci, "spA-intl", _SP_UID_I, "alpha", "C:\\proj\\alpha", activity=100)
        _sp_add_space(_sp_cd, "spB-dom", _SP_UID_D, "beta", "C:\\proj\\beta")
        _sp_add_space(_sp_ci, "spK", _SP_UID_I, "kept", "C:\\proj\\kept")

        # A) reused：目标已有同路径分组 → 改指它，不新增分组；活动时间拨快
        _sp_bp = tmp / "space-bp-a"; _sp_bp.mkdir()
        _sp_meta = {}
        _sp_row = {"id": "sp-s1", "user_id": _SP_UID_D, "space_id": "spA-dom",
                   "cwd": "C:/proj/alpha", "last_activity_at": 5000}
        _sp_final = ms._remap_space_for_migrate(_sp_ci, _sp_dom, _sp_row,
                                                _SP_UID_I, _sp_bp, _sp_meta)
        _sp_ci.commit()
        check("reused：改指目标已有分组", _sp_final == "spA-intl", str(_sp_final))
        check("reused：meta 记录 action 与活动时间原值",
              _sp_meta["space_remap"]["action"] == "reused"
              and _sp_meta["space_remap"]["activity_prev"] == 100,
              str(_sp_meta.get("space_remap")))
        check("reused：目标分组活动时间被拨到对话时间",
              _sp_ci.execute("SELECT last_activity_at FROM spaces WHERE id='spA-intl'"
                             ).fetchone()[0] == 5000)
        check("reused：源分组快照已备份", (_sp_bp / "src_space.json").exists())
        _sp_problems = []
        ms._undo_space_remap(_sp_ci, _sp_meta, "sp-s1", _sp_problems)
        _sp_ci.commit()
        check("reused：回滚还原分组活动时间",
              _sp_ci.execute("SELECT last_activity_at FROM spaces WHERE id='spA-intl'"
                             ).fetchone()[0] == 100)

        # B) copied：目标没有对应分组 → 整条复制（id 沿用、归属改写、列交集）
        _sp_bp = tmp / "space-bp-b"; _sp_bp.mkdir()
        _sp_meta = {}
        _sp_row = {"id": "sp-s2", "user_id": _SP_UID_D, "space_id": "spB-dom",
                   "cwd": "C:/proj/beta", "last_activity_at": 5000}
        _sp_final = ms._remap_space_for_migrate(_sp_ci, _sp_dom, _sp_row,
                                                _SP_UID_I, _sp_bp, _sp_meta)
        _sp_ci.commit()
        check("copied：沿用源分组 id", _sp_final == "spB-dom", str(_sp_final))
        check("copied：分组归属改写为目标账号",
              _sp_ci.execute("SELECT user_id FROM spaces WHERE id='spB-dom'"
                             ).fetchone()[0] == _SP_UID_I)
        check("copied：space_folders 按列交集复制",
              _sp_ci.execute("SELECT COUNT(*) FROM space_folders WHERE space_id='spB-dom'"
                             ).fetchone()[0] == 1)
        _sp_problems = []
        ms._undo_space_remap(_sp_ci, _sp_meta, "sp-s2", _sp_problems)
        _sp_ci.commit()
        check("copied：回滚删除复制的分组与 folders",
              _sp_ci.execute("SELECT COUNT(*) FROM spaces WHERE id='spB-dom'"
                             ).fetchone()[0] == 0
              and _sp_ci.execute("SELECT COUNT(*) FROM space_folders WHERE space_id='spB-dom'"
                                 ).fetchone()[0] == 0)
        check("copied：回滚不影响源分组",
              _sp_cd.execute("SELECT COUNT(*) FROM spaces WHERE id='spB-dom'"
                             ).fetchone()[0] == 1)

        # B2) copied 回滚护栏：复制的分组若被其他会话引用则不删
        _sp_bp = tmp / "space-bp-b2"; _sp_bp.mkdir()
        _sp_meta = {}
        _sp_row = {"id": "sp-s2b", "user_id": _SP_UID_D, "space_id": "spB-dom",
                   "cwd": "C:/proj/beta", "last_activity_at": 5000}
        ms._remap_space_for_migrate(_sp_ci, _sp_dom, _sp_row, _SP_UID_I, _sp_bp, _sp_meta)
        _sp_ci.execute("INSERT INTO sessions (id, user_id, space_id) VALUES ('other-s',"
                       " ?, 'spB-dom')", (_SP_UID_I,))
        _sp_ci.commit()
        _sp_problems = []
        ms._undo_space_remap(_sp_ci, _sp_meta, "sp-s2b", _sp_problems)
        _sp_ci.commit()
        check("copied：有其他会话引用时回滚不删分组",
              _sp_ci.execute("SELECT COUNT(*) FROM spaces WHERE id='spB-dom'"
                             ).fetchone()[0] == 1 and _sp_problems)
        _sp_ci.execute("DELETE FROM sessions WHERE id='other-s'")
        _sp_ci.execute("DELETE FROM spaces WHERE id='spB-dom'")
        _sp_ci.execute("DELETE FROM space_folders WHERE space_id='spB-dom'")
        _sp_ci.commit()

        # C) cleared：源分组本就悬空且按 cwd 匹配不到 → 置空（宁可未分组也不隐身）
        _sp_bp = tmp / "space-bp-c"; _sp_bp.mkdir()
        _sp_meta = {}
        _sp_row = {"id": "sp-s3", "user_id": _SP_UID_D, "space_id": "sp-ghost",
                   "cwd": "C:/proj/gamma", "last_activity_at": 5000}
        _sp_final = ms._remap_space_for_migrate(_sp_ci, _sp_dom, _sp_row,
                                                _SP_UID_I, _sp_bp, _sp_meta)
        _sp_ci.commit()
        check("cleared：悬空引用置空", _sp_final is None
              and _sp_meta["space_remap"]["action"] == "cleared", str(_sp_meta))

        # D) kept：目标已有同 id 且归属正确的分组 → 不动
        _sp_bp = tmp / "space-bp-d"; _sp_bp.mkdir()
        _sp_meta = {}
        _sp_row = {"id": "sp-s4", "user_id": _SP_UID_D, "space_id": "spK",
                   "cwd": "C:/proj/kept", "last_activity_at": 5000}
        _sp_final = ms._remap_space_for_migrate(_sp_ci, _sp_dom, _sp_row,
                                                _SP_UID_I, _sp_bp, _sp_meta)
        check("kept：归属正确的同 id 分组不动", _sp_final == "spK"
              and _sp_meta["space_remap"]["action"] == "kept", str(_sp_meta))
        _sp_cd.close()
        _sp_ci.close()

        # E) --repair-spaces CLI：修复旧版迁移遗留的悬空引用（独立合成 home）
        _sp_home2 = tmp / "space-repair-home"
        _sp_dom2 = ms.resolve_edition("domestic", home=_sp_home2)
        _sp_intl2 = ms.resolve_edition("intl", home=_sp_home2)
        _sp_cd2 = _sp_mkdb(_sp_dom2, True)
        _sp_ci2 = _sp_mkdb(_sp_intl2, False)
        _sp_add_space(_sp_cd2, "spA-dom", _SP_UID_D, "alpha", "C:\\proj\\alpha")
        _sp_add_space(_sp_cd2, "spB-dom", _SP_UID_D, "beta", "C:\\proj\\beta")
        _sp_add_space(_sp_ci2, "spA-intl", _SP_UID_I, "alpha", "C:\\proj\\alpha")
        for _s, _sp in (("r1", "spA-dom"), ("r2", "spB-dom")):
            _sp_ci2.execute("INSERT INTO sessions (id, cwd, user_id, title, space_id,"
                            " created_at, updated_at, last_activity_at)"
                            " VALUES (?,?,?,?,?,?,?,?)",
                            (_s, "C:/proj/" + ("alpha" if _s == "r1" else "beta"),
                             _SP_UID_I, "能搜到但不显示", _sp, 1, 1, 5000))
        _sp_ci2.commit()
        _sp_cd2.close()
        _sp_ci2.close()
        _sp_r = run(["--repair-spaces", "--dry-run", "--force"], _sp_home2)
        check("repair：dry-run 成功", _sp_r.returncode == 0,
              _sp_r.stdout[-300:] + _sp_r.stderr[-300:])
        _sp_c = _new_conn(_sp_intl2.db)
        check("repair：dry-run 不改库",
              _sp_c.execute("SELECT space_id FROM sessions WHERE id='r1'"
                            ).fetchone()[0] == "spA-dom")
        _sp_c.close()
        _sp_r = run(["--repair-spaces", "--yes", "--force"], _sp_home2)
        check("repair：执行成功", _sp_r.returncode == 0,
              _sp_r.stdout[-400:] + _sp_r.stderr[-400:])
        _sp_c = _new_conn(_sp_intl2.db)
        check("repair：r1 改挂已有分组",
              _sp_c.execute("SELECT space_id FROM sessions WHERE id='r1'"
                            ).fetchone()[0] == "spA-intl")
        check("repair：r2 复制源分组",
              _sp_c.execute("SELECT space_id FROM sessions WHERE id='r2'"
                            ).fetchone()[0] == "spB-dom")
        check("repair：复制的分组归属正确",
              _sp_c.execute("SELECT user_id FROM spaces WHERE id='spB-dom'"
                            ).fetchone()[0] == _SP_UID_I)
        _sp_c.close()
        check("repair：快照与变更日志已生成",
              any((_sp_intl2.backup_dir / "repair_spaces").glob("*/changes.json")))
        _sp_r = run(["--repair-spaces", "--yes", "--force"], _sp_home2)
        check("repair：幂等（再跑无修复）",
              _sp_r.returncode == 0 and "没有需要修复" in _sp_r.stdout,
              _sp_r.stdout[-300:])

        # F) 事务原子性回归：分组写入必须和 session 行同事务。
        # 用触发器把新插入行的 user_id 改坏 → 写入验证必然失败 → 整段回滚。
        # 若分组重映射放在 session INSERT 之前（最外层 SAVEPOINT 的 RELEASE
        # 会直接 commit），复制的分组就会提前落盘，回滚后留下孤儿分组。
        _sp_home3 = tmp / "space-atomic-home"
        _sp_dom3 = ms.resolve_edition("domestic", home=_sp_home3)
        _sp_intl3 = ms.resolve_edition("intl", home=_sp_home3)
        # 写登录态快照：否则合成目标库 0 会话会在「无法确定目标 user_id」提前退出，
        # 根本走不到目标写入与验证分支（之前就因此测不到断言点）
        for _ep_s, _u_s in ((_sp_dom3, _SP_UID_D), (_sp_intl3, _SP_UID_I)):
            _snap_dir = _ep_s.account_snapshot.parent
            _snap_dir.mkdir(parents=True, exist_ok=True)
            _ep_s.account_snapshot.write_text(
                _json.dumps({"primary": {"uid": _u_s}}), encoding="utf-8")
        _sp_cd3 = _sp_mkdb(_sp_dom3, True)
        _sp_ci3 = _sp_mkdb(_sp_intl3, False)
        _sp_add_space(_sp_cd3, "spF-dom", _SP_UID_D, "five", "C:\\proj\\five")
        _sp_cd3.execute("INSERT INTO sessions (id, cwd, user_id, title, space_id,"
                        " created_at, updated_at, last_activity_at)"
                        " VALUES ('s5','C:/proj/five',?,'原子性', 'spF-dom',1,1,5000)",
                        (_SP_UID_D,))
        _sp_cd3.commit()
        _sp_ci3.execute("CREATE TRIGGER sabotage AFTER INSERT ON sessions BEGIN "
                        "UPDATE sessions SET user_id='sabotaged' WHERE id=NEW.id; END")
        _sp_ci3.commit()
        _sp_cd3.close()
        _sp_ci3.close()
        _sp_r = run(["--from", "domestic", "--to", "intl", "--session-id", "s5",
                     "--yes", "--force", "--on-conflict", "overwrite"], _sp_home3)
        check("atomic：验证失败时非零退出", _sp_r.returncode != 0,
              _sp_r.stdout[-300:] + _sp_r.stderr[-300:])
        check("atomic：确认走到目标库写入验证失败分支（非缺表等提前异常）",
              "目标库写入验证失败" in _sp_r.stdout, _sp_r.stdout[-600:])
        _sp_c = _new_conn(_sp_intl3.db)
        check("atomic：回滚后无 session 行",
              _sp_c.execute("SELECT COUNT(*) FROM sessions WHERE id='s5'"
                            ).fetchone()[0] == 0)
        check("atomic：回滚后无孤儿分组（分组写入不得提前提交）",
              _sp_c.execute("SELECT COUNT(*) FROM spaces WHERE id='spF-dom'"
                            ).fetchone()[0] == 0)
        _sp_c.close()
        _sp_c = _new_conn(_sp_dom3.db)
        check("atomic：源对话未被删除",
              _sp_c.execute("SELECT COUNT(*) FROM sessions WHERE id='s5'"
                            ).fetchone()[0] == 1)
        _sp_c.close()

        # [22.6] migrate.py（整账号合并）的 spaces 一致性兜底：
        # 正常改归属 + 同名合并后，仍可能漏下「指向他人分组 / 已软删分组 / 悬空分组」
        # 的会话（历史遗留错挂引用）。migrate_spaces 应按 cwd 改挂本账号分组，匹配不到置空。
        _ms_db = tmp / "ms-spaces.db"
        _ms_c = _new_conn(_ms_db)
        _ms_c.executescript(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, user_id TEXT, cwd TEXT,"
            " deleted_at INTEGER, space_id TEXT);"
            "CREATE TABLE spaces (id TEXT PRIMARY KEY, user_id TEXT NOT NULL,"
            " device_id TEXT NOT NULL, name TEXT NOT NULL, primary_folder_path TEXT,"
            " create_folder_path TEXT, deleted_at INTEGER NOT NULL DEFAULT -1,"
            " updated_at INTEGER, created_at INTEGER, last_activity_at INTEGER);"
            "CREATE TABLE space_folders (space_id TEXT NOT NULL, path TEXT NOT NULL,"
            " sort_order INTEGER NOT NULL DEFAULT 0);"
        )
        _ms_uid_s, _ms_uid_t, _ms_uid_x = "uid-src", "uid-dst", "uid-third"
        for _spid, _u, _nm, _p, _del in (
            ("sp-src-a", _ms_uid_s, "alpha", "/proj/alpha", -1),
            ("sp-src-soft", _ms_uid_s, "soft", "/proj/soft", 12345),  # 软删的源分组
            ("sp-third", _ms_uid_x, "third", "/other/third", -1),     # 第三方分组（不该被迁）
            ("sp-dst-beta", _ms_uid_t, "beta", "/proj/beta", -1),
        ):
            _ms_c.execute("INSERT INTO spaces (id, user_id, device_id, name,"
                          " primary_folder_path, deleted_at, created_at) VALUES (?,?,?,?,?,?,?)",
                          (_spid, _u, "d", _nm, _p, _del, 1))
        for _sid, _u, _cwd, _sp in (
            ("ms-s1", _ms_uid_s, "/proj/alpha", "sp-src-a"),      # 正常随源分组迁走
            ("ms-s2", _ms_uid_t, "/proj/beta", "sp-third"),       # 已属目标账号但挂着第三方分组
            ("ms-s3", _ms_uid_t, "/proj/beta", "sp-src-soft"),    # 挂在软删分组上
            ("ms-s4", _ms_uid_t, "/proj/nowhere", "sp-missing"),  # 悬空且无法按路径匹配 → 置空
        ):
            _ms_c.execute("INSERT INTO sessions (id, user_id, cwd, deleted_at, space_id)"
                          " VALUES (?,?,?,NULL,?)", (_sid, _u, _cwd, _sp))
        _ms_c.commit()
        _old_db_path = migrate.DB_PATH
        migrate.DB_PATH = Path(str(_ms_db))
        try:
            migrate.migrate_sessions(_ms_uid_s, _ms_uid_t)
            migrate.migrate_spaces(_ms_uid_s, _ms_uid_t)
        finally:
            migrate.DB_PATH = _old_db_path
        _ms_g = {r[0]: (r[1], r[2]) for r in _ms_c.execute(
            "SELECT id, user_id, space_id FROM sessions")}
        check("migrate.py：源分组正常改归属后原样保留",
              _ms_g.get("ms-s1") == (_ms_uid_t, "sp-src-a"), str(_ms_g.get("ms-s1")))
        check("migrate.py：误挂他人分组的会话改挂本账号同路径分组",
              _ms_g.get("ms-s2") == (_ms_uid_t, "sp-dst-beta"), str(_ms_g.get("ms-s2")))
        check("migrate.py：挂在软删分组上的会话改挂有效分组",
              _ms_g.get("ms-s3") == (_ms_uid_t, "sp-dst-beta"), str(_ms_g.get("ms-s3")))
        check("migrate.py：悬空且无法匹配的分组引用置空",
              _ms_g.get("ms-s4") == (_ms_uid_t, None), str(_ms_g.get("ms-s4")))
        check("migrate.py：第三方分组未被迁移",
              _ms_c.execute("SELECT user_id FROM spaces WHERE id='sp-third'"
                            ).fetchone()[0] == _ms_uid_x)
        _ms_c.close()

        # [22.7] 路径安全（target_uid 越界拒绝）、WAL 兜底备份、回滚分组逆操作保护
        check("_is_safe_path_component：拒绝 .. / 绝对路径 / 分隔符 / 尾点",
              not migrate._is_safe_path_component("../x")
              and not migrate._is_safe_path_component(str(tmp))
              and not migrate._is_safe_path_component("a/b")
              and not migrate._is_safe_path_component("a\\b")
              and not migrate._is_safe_path_component("..")
              and not migrate._is_safe_path_component("bad.")
              and migrate._is_safe_path_component(_SP_UID_D))

        # 绑定到临时目录后 create_backup 拒绝危险 target_uid（断言不碰真实数据目录）
        assert str(migrate.DB_PATH).startswith(str(tmp)), migrate.DB_PATH
        _bk_dir_saved = migrate.BACKUP_DIR
        migrate.BACKUP_DIR = tmp / "m07-backups"
        try:
            _bad_bk = False
            try:
                migrate.create_backup("../../escape", "20261226120000")
            except RuntimeError:
                _bad_bk = True
            check("create_backup：危险 target_uid 直接拒绝且不删外部目录", _bad_bk)

            # WAL 兜底备份：monkeypatch backup() 抛错 → VACUUM INTO 仍导出含 WAL 的行
            _wdb = tmp / "wal-src.db"
            _wc = _new_conn(_wdb)
            _wc.execute("PRAGMA journal_mode=WAL")
            _wc.execute("CREATE TABLE t (v TEXT)")
            _wc.commit()
            _wc.execute("INSERT INTO t VALUES ('in-wal')")
            _wc.commit()
            import sqlite3 as _sq_mod
            _real_sql_conn = _sq_mod.connect

            class _NoBkConn:
                def __init__(self, c): self._c = c
                def __getattr__(self, k): return getattr(self._c, k)
                def __enter__(self): return self
                def __exit__(self, *a): self._c.commit(); return False
                def backup(self, *a, **k): raise RuntimeError("forced backup fail")
                def close(self): self._c.close()

            _orig_sq_connect = _sq_mod.connect
            try:
                _sq_mod.connect = lambda *a, **k: _NoBkConn(_real_sql_conn(*a, **k))
                _vac_ok = migrate._backup_db(_wdb, tmp / "wal-bak.db")
            finally:
                _sq_mod.connect = _orig_sq_connect
            _bc = _sq_mod.connect(str(tmp / "wal-bak.db"))
            _vals = [r[0] for r in _bc.execute("SELECT v FROM t")]
            _bc.close()
            _wc.close()
            check("WAL 兜底：backup API 失败时 VACUUM INTO 保留未落盘 WAL 行",
                  _vac_ok and _vals == ["in-wal"], str(_vals))
        finally:
            migrate.BACKUP_DIR = _bk_dir_saved

        # --rollback 篡改 meta target_uid 拒绝且外部目录保留（子进程）
        _msub_home = tmp / "m-sub-home"
        _msub_dom = ms.resolve_edition("domestic", home=_msub_home)
        _msub_dom.root.mkdir(parents=True, exist_ok=True)
        _mc = _new_conn(_msub_dom.db)
        _mc.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
        _mc.execute("INSERT INTO sessions VALUES ('x')")
        _mc.commit()
        _mc.close()
        _victim = tmp / "victim-untouched"
        _victim.mkdir()
        (_victim / "keep.txt").write_text("keep", encoding="utf-8")
        _fbp = _msub_dom.backup_dir / "20261226129999_12345678"
        _fbp.mkdir(parents=True, exist_ok=True)
        _sh.copy2(str(_msub_dom.db), str(_fbp / "workbuddy.db"))
        (_fbp / "meta.json").write_text(_json.dumps(
            {"kind": "account", "target_uid": str(_victim)}), encoding="utf-8")
        _rb = run(["--rollback", _fbp.name, "--yes", "--force"], _msub_home)
        check("rollback：meta target_uid 绝对路径越界被拒（退非零、外部目录完好）",
              _rb.returncode != 0 and (_victim / "keep.txt").exists(), f"rc={_rb.returncode}")

        # 回滚 _undo_space_remap（helper 层单测）：易主不删 folders、归属匹配正常删组删 folders
        _ui_c = _new_conn(tmp / "undo-space.db")
        _ui_c.executescript(
            "CREATE TABLE spaces (id TEXT PRIMARY KEY, user_id TEXT, last_activity_at INTEGER);"
            "CREATE TABLE space_folders (space_id TEXT, path TEXT);"
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, space_id TEXT);"
        )
        _ui_c.execute("INSERT INTO spaces VALUES ('cp1', 'owner-other', 1)")
        _ui_c.execute("INSERT INTO space_folders VALUES ('cp1', '/keep')")
        _ui_c.commit()
        _up = []
        ms._undo_space_remap(_ui_c, {"space_remap": {"action": "copied", "copied_id": "cp1",
                                                     "owner": "owner-origin"}}, "s-none", _up)
        _ui_c.commit()
        check("_undo_space_remap：归属不符未删 spaces 行时保留 folders",
              _ui_c.execute("SELECT COUNT(*) FROM space_folders WHERE space_id='cp1'"
                            ).fetchone()[0] == 1)
        _ui_c.execute("INSERT INTO spaces VALUES ('cp2', 'owner-origin', 1)")
        _ui_c.execute("INSERT INTO space_folders VALUES ('cp2', '/mine')")
        _ui_c.commit()
        ms._undo_space_remap(_ui_c, {"space_remap": {"action": "copied", "copied_id": "cp2",
                                                     "owner": "owner-origin"}}, "s-none", [])
        _ui_c.commit()
        check("_undo_space_remap：归属匹配且无其他引用时确实删除 spaces 行（DB 结果验证，非恒真）",
              _ui_c.execute("SELECT COUNT(*) FROM spaces WHERE id='cp2'").fetchone()[0] == 0
              and _ui_c.execute("SELECT COUNT(*) FROM space_folders WHERE space_id='cp2'"
                                ).fetchone()[0] == 0)
        _ui_c.close()

        # repair 失败退出码非 0（损坏的国际版库文件）
        _rf_home = tmp / "repair-fail-home"
        ms.resolve_edition("intl", home=_rf_home).root.mkdir(parents=True, exist_ok=True)
        (_rf_home / ".workbuddy-ai" / "workbuddy.db").write_bytes(b"corrupt!" * 100)
        _rr = run(["--repair-spaces", "intl", "--yes", "--force"], _rf_home)
        check("repair-spaces：损坏库返回非零退出且不打印「没有需要修复」",
              _rr.returncode != 0 and "没有需要修复的对话" not in _rr.stdout,
              f"rc={_rr.returncode}")

        # [22.7.1] 同版本跨账号 move / copy 的分组归属与回滚（CLI 级）
        def _mk_msynth(home, edition, uid, with_space_col=True):
            ep = ms.resolve_edition(edition, home=home)
            ep.root.mkdir(parents=True, exist_ok=True)
            c = _new_conn(ep.db)
            extra = ", space_id TEXT" if with_space_col else ""
            c.executescript(
                f"CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, user_id TEXT,"
                f" title TEXT, custom_title TEXT, status TEXT DEFAULT 'completed',"
                f" created_at INTEGER DEFAULT 1, updated_at INTEGER DEFAULT 1,"
                f" last_activity_at INTEGER DEFAULT 100, deleted_at INTEGER{extra});"
                "CREATE TABLE session_usage (session_id TEXT PRIMARY KEY);"
                "CREATE TABLE workspaces (path TEXT, last_opened_at INTEGER);"
                "CREATE TABLE spaces (id TEXT PRIMARY KEY, user_id TEXT, device_id TEXT,"
                " name TEXT, primary_folder_path TEXT, create_folder_path TEXT,"
                " deleted_at INTEGER NOT NULL DEFAULT -1, created_at INTEGER DEFAULT 1,"
                " updated_at INTEGER DEFAULT 1, last_activity_at INTEGER DEFAULT 1);"
                "CREATE TABLE space_folders (space_id TEXT, path TEXT, sort_order INTEGER DEFAULT 0);"
            )
            ep.account_snapshot.parent.mkdir(parents=True, exist_ok=True)
            ep.account_snapshot.write_text(
                _json.dumps({"primary": {"uid": uid}}), encoding="utf-8")
            c.commit()
            return ep, c

        _hm = tmp / "intra-ms-home"
        _ep_hm, _c_hm = _mk_msynth(_hm, "domestic", _SP_UID_D)
        _c_hm.execute("INSERT INTO spaces (id,user_id,name,primary_folder_path) VALUES"
                      " ('gA',?, 'A组', 'C:/p/a'), ('gB',?, 'B组', 'C:/p/b')",
                      (_SP_UID_D, _SP_UID_I))
        _c_hm.execute("INSERT INTO sessions (id,cwd,user_id,title,space_id) VALUES"
                      " ('im1','C:/p/a',?,'mv', 'gA'), ('ic1','C:/p/a',?,'cp','gA')",
                      (_SP_UID_D, _SP_UID_D))
        _c_hm.commit()
        _r_mv = run(["--from", "domestic", "--to", "domestic", "--session-id", "im1",
                     "--mode", "move", "--target-uid", _SP_UID_I, "--yes", "--force"], _hm)
        _mv_row = _c_hm.execute("SELECT user_id, space_id FROM sessions WHERE id='im1'").fetchone()
        _mv_sp_owner = _c_hm.execute("SELECT user_id FROM spaces WHERE id=?",
                                     (_mv_row[1],)).fetchone()[0] if _mv_row and _mv_row[1] else None
        check("同版本跨账号 move：会话与分组都改归目标账号",
              _r_mv.returncode == 0 and _mv_row[0] == _SP_UID_I and _mv_sp_owner == _SP_UID_I,
              f"{_mv_row} {_mv_sp_owner}")
        _copied_gid = _mv_row[1]   # 迁移时给目标账号复制的新分组 id（与原 gA 不同）
        _bks = sorted(( _hm / ".workbuddy" / "migrate_backups" / "session").iterdir())
        _rb_mv = run(["--rollback", _bks[-1].name, "--yes", "--force"], _hm)
        _mv_back = _c_hm.execute("SELECT user_id, space_id FROM sessions WHERE id='im1'").fetchone()
        check("同版本跨账号 move 回滚：user_id 与原 space_id 都恢复",
              _rb_mv.returncode == 0 and _mv_back == (_SP_UID_D, "gA"), str(_mv_back))
        check("同版本跨账号 move 回滚：复制的新分组及其 folders 一并清除（不残留孤儿组）",
              _copied_gid != "gA"
              and _c_hm.execute("SELECT COUNT(*) FROM spaces WHERE id=?", (_copied_gid,)).fetchone()[0] == 0
              and _c_hm.execute("SELECT COUNT(*) FROM space_folders WHERE space_id=?",
                                (_copied_gid,)).fetchone()[0] == 0)

        _r_cp = run(["--from", "domestic", "--to", "domestic", "--session-id", "ic1",
                     "--mode", "copy", "--target-uid", _SP_UID_I, "--yes", "--force"], _hm)
        _cp_others = _c_hm.execute(
            "SELECT s.id, sp.user_id FROM sessions s LEFT JOIN spaces sp ON sp.id=s.space_id"
            " WHERE s.id != 'ic1' AND s.id != 'im1'").fetchall()
        check("同版本跨账号 copy：克隆副本的分组归属目标账号",
              _r_cp.returncode == 0 and len(_cp_others) == 1 and _cp_others[0][1] == _SP_UID_I,
              str(_cp_others))

        # [22.7.2] 源无 space_id 列时跨版本覆盖：目标原分组有效才保留，软删/悬空/他人须修正（N10）
        _hb = tmp / "backfill-home"
        _ep_bd, _c_bd = _mk_msynth(_hb, "domestic", _SP_UID_D, with_space_col=False)
        _ep_bi, _c_bi = _mk_msynth(_hb, "intl", _SP_UID_I, with_space_col=True)
        _c_bd.executemany(
            "INSERT INTO sessions (id,cwd,user_id,title) VALUES (?,?,?,?)",
            [("bc1", "C:/p/x", _SP_UID_D, "src1"), ("bc2", "C:/nomatch", _SP_UID_D, "src2"),
             ("bc3", "C:/p/x", _SP_UID_D, "src3"), ("bc4", "C:/nomatch4", _SP_UID_D, "src4")])
        _c_bi.executemany(
            "INSERT INTO spaces (id,user_id,name,primary_folder_path,deleted_at) VALUES (?,?,?,?,?)",
            [("keep-g", _SP_UID_I, "g", "C:/p/x", -1),
             ("soft-g", _SP_UID_I, "sg", "C:/soft", 123456),
             ("other-g", _SP_UID_D, "og", "C:/other", -1)])
        _c_bi.executemany(
            "INSERT INTO sessions (id,cwd,user_id,title,space_id) VALUES (?,?,?,?,?)",
            [("bc1", "C:/p/y", _SP_UID_I, "dst1", "keep-g"),
             ("bc2", "C:/p/y", _SP_UID_I, "dst2", "soft-g"),
             ("bc3", "C:/p/y", _SP_UID_I, "dst3", "other-g"),
             ("bc4", "C:/p/y", _SP_UID_I, "dst4", "ghost-g-nonexist")])
        _c_bd.commit(); _c_bi.commit()
        _c_bd.close(); _c_bi.close()
        for _sid_b in ("bc1", "bc2", "bc3", "bc4"):
            (_ep_bd.projects_dir / "p-x").mkdir(parents=True, exist_ok=True)
            # 源侧正文放在与 cwd 对应的真实目录（按 cwd_to_slug 建目录让 dst_dir 正确解析）
            _sl_b = ms.cwd_to_slug({"bc1": "C:/p/x", "bc2": "C:/nomatch",
                                    "bc3": "C:/p/x", "bc4": "C:/nomatch4"}[_sid_b])
            (_ep_bd.projects_dir / _sl_b).mkdir(parents=True, exist_ok=True)
            (_ep_bd.projects_dir / _sl_b / f"{_sid_b}.jsonl").write_text(f"body-{_sid_b}\n", encoding="utf-8")
            _rb_bc = run(["--from", "domestic", "--to", "intl", "--session-id", _sid_b,
                          "--yes", "--force", "--on-conflict", "overwrite"], _hb)
            check(f"回填前置：{_sid_b} 迁移成功", _rb_bc.returncode == 0, _rb_bc.stdout[-300:])
        _c_chk = _new_conn(_ep_bi.db)
        _bf_map = dict(_c_chk.execute(
            "SELECT id, space_id FROM sessions WHERE id IN ('bc1','bc2','bc3','bc4')").fetchall())
        _c_chk.close()
        check("源无 space_id 列：目标回填为合法存活本人分组时原样保留",
              _bf_map.get("bc1") == "keep-g", str(_bf_map))
        check("源无 space_id 列：目标回填为已软删分组时不保留（无 cwd 匹配则置 NULL）",
              _bf_map.get("bc2") is None, str(_bf_map))
        check("源无 space_id 列：目标回填为他人分组时改挂到 cwd 匹配的本人存活组",
              _bf_map.get("bc3") == "keep-g", str(_bf_map))
        check("源无 space_id 列：目标回填为悬空分组时置 NULL 不保留悬空引用",
              _bf_map.get("bc4") is None, str(_bf_map))
        _c_hm.close()

        # [22.7.1b] 完整 rollback() 流程下的 _keep_target（N06）：DB 行保留时正文与任务也保留
        _kt_home = tmp / "keep-target-home"
        _ep_kd, _c_kd = _mk_msynth(_kt_home, "domestic", _SP_UID_D)
        _ep_ki, _c_ki = _mk_msynth(_kt_home, "intl", _SP_UID_I)
        _c_kd.execute("INSERT INTO sessions (id,cwd,user_id,title) VALUES ('kt1','C:/kt',?,'src-kt')", (_SP_UID_D,))
        _c_ki.execute("INSERT INTO sessions (id,cwd,user_id,title) VALUES ('kt1','C:/kt',?,'dst-kt')", (_SP_UID_I,))
        _c_kd.commit(); _c_ki.commit(); _c_kd.close(); _c_ki.close()
        _kd_slug = ms.cwd_to_slug("C:/kt")
        (_ep_kd.projects_dir / _kd_slug).mkdir(parents=True, exist_ok=True)
        (_ep_kd.projects_dir / _kd_slug / "kt1.jsonl").write_text("KT_SRC_BODY\n", encoding="utf-8")
        (_ep_ki.projects_dir / _kd_slug).mkdir(parents=True, exist_ok=True)
        (_ep_ki.projects_dir / _kd_slug / "kt1.jsonl").write_text("KT_OLD_DST_BODY\n", encoding="utf-8")
        _kt_tdir = _ep_ki.tasks_dir / "kt1"
        _kt_tdir.mkdir(parents=True, exist_ok=True)
        (_kt_tdir / "1.json").write_text('{"id":1}', encoding="utf-8")
        _r_kt = run(["--from", "domestic", "--to", "intl", "--session-id", "kt1",
                     "--mode", "move", "--on-conflict", "overwrite", "--yes", "--force"], _kt_home)
        check("keep_target 前置：跨版本 move 覆盖成功", _r_kt.returncode == 0, _r_kt.stdout[-300:])
        _bp_kt = sorted((_kt_home / ".workbuddy-ai" / "migrate_backups" / "session").iterdir())[-1]
        (_bp_kt / "dst_session.json").unlink()   # 触发目标原行不可还原 → _keep_target=True
        _rb_kt = run(["--rollback", _bp_kt.name, "--yes", "--force"], _kt_home)
        _j_kt = _ep_ki.projects_dir / _kd_slug / "kt1.jsonl"
        with closing(_conn(_ep_ki.db)) as _c_kt:
            _row_kt = _c_kt.execute("SELECT title FROM sessions WHERE id='kt1'").fetchone()
        check("keep_target：走完整回滚流程时迁移行、迁移正文与迁移任务均保留（非零退出但不毁文件）",
              _rb_kt.returncode != 0 and _row_kt and _row_kt[0] == "src-kt"
              and _j_kt.exists() and _j_kt.read_text(encoding="utf-8") == "KT_SRC_BODY\n"
              and _kt_tdir.exists() and "精确回滚完成" not in _rb_kt.stdout,
              f"rc={_rb_kt.returncode} row={_row_kt} j_exists={_j_kt.exists()}")

        # [22.7.3] 复核轮 1 新问题的正式回归（bak.jsonl 绕过 / 空属主复制他人组 / 修复回滚边车与收尾写盘）
        # (a) 源仅有 <sid>.bak.jsonl 无主 <sid>.jsonl：拒绝覆盖目标主正文
        _bk_home = tmp / "bakjsonl-home"
        _ep_bd2, _cb2 = _mk_msynth(_bk_home, "domestic", _SP_UID_D)
        _ep_bi2, _cbi2 = _mk_msynth(_bk_home, "intl", _SP_UID_I)
        _cb2.execute("INSERT INTO sessions (id,cwd,user_id,title) VALUES ('bk1','C:/bk',?,'src')", (_SP_UID_D,))
        _cbi2.execute("INSERT INTO sessions (id,cwd,user_id,title) VALUES ('bk1','C:/bk',?,'dst')", (_SP_UID_I,))
        _cb2.commit(); _cbi2.commit(); _cb2.close(); _cbi2.close()
        _sl_bk = ms.cwd_to_slug("C:/bk")
        (_ep_bd2.projects_dir / _sl_bk).mkdir(parents=True, exist_ok=True)
        (_ep_bd2.projects_dir / _sl_bk / "bk1.bak.jsonl").write_text("only-bak\n", encoding="utf-8")
        (_ep_bi2.projects_dir / _sl_bk).mkdir(parents=True, exist_ok=True)
        _dst_main_bk = _ep_bi2.projects_dir / _sl_bk / "bk1.jsonl"
        _dst_main_bk.write_text("MAIN_TARGET_KEEP\n", encoding="utf-8")
        _r_bk = run(["--from", "domestic", "--to", "intl", "--session-id", "bk1",
                     "--mode", "copy", "--on-conflict", "overwrite", "--yes", "--force"], _bk_home)
        check("缺正文保护：源仅有 <sid>.bak.jsonl 不算主正文，拒绝覆盖且目标主 <sid>.jsonl 完好",
              _r_bk.returncode != 0 and _dst_main_bk.exists()
              and _dst_main_bk.read_text(encoding="utf-8") == "MAIN_TARGET_KEEP\n",
              f"rc={_r_bk.returncode} exists={_dst_main_bk.exists()}")

        # (b) 源会话 user_id 为 "" 时错挂第三方分组：同样不复制他人分组
        import sqlite3 as _sq_i
        _mc = _sq_i.connect(":memory:")
        _mc.executescript(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, space_id TEXT, cwd TEXT, user_id TEXT);"
            "CREATE TABLE spaces (id TEXT PRIMARY KEY, user_id TEXT, name TEXT,"
            " primary_folder_path TEXT, deleted_at INTEGER DEFAULT -1);"
            "CREATE TABLE space_folders (space_id TEXT, path TEXT);"
            "INSERT INTO spaces (id,user_id,name,primary_folder_path) VALUES ('spC','third-uid','第三方组','C:/sec');"
            "INSERT INTO space_folders VALUES ('spC','C:/sec/sub');")
        # 直接调用内部校验逻辑所属函数（在 conn 上模拟目标库 spaces，src_ep 用内存临时库）
        _src_db_tmp = tmp / "src-owner-empty.db"
        _sc_w = _sq_i.connect(str(_src_db_tmp))
        _sc_w.executescript(
            "CREATE TABLE spaces (id TEXT PRIMARY KEY, user_id TEXT, name TEXT,"
            " primary_folder_path TEXT, deleted_at INTEGER DEFAULT -1);"
            "CREATE TABLE space_folders (space_id TEXT, path TEXT);"
            "INSERT INTO spaces VALUES ('spC','third-uid','第三方组','C:/sec',-1);"
            "INSERT INTO space_folders VALUES ('spC','C:/sec/sub');")
        _sc_w.commit(); _sc_w.close()
        # 目标库 sessions 行负责打开事务（_remap_space_for_migrate 在事务内调用）
        _mc.execute("INSERT INTO sessions VALUES ('sx','spC','C:/mine', '')")
        _mc.commit()
        _ep_fake_src = ms.resolve_edition("domestic", home=tmp / "fake-home")
        # 用 dataclasses.replace 构造指向 _src_db_tmp 的 EditionPaths
        import dataclasses as _dc_mod
        _ep_src_tmp = _dc_mod.replace(_ep_fake_src, root=_src_db_tmp.parent, db=_src_db_tmp)
        _m_bmp = tmp / "owner-bp"
        _m_bmp.mkdir(parents=True, exist_ok=True)
        _fin_own = ms._remap_space_for_migrate(
            _mc, _ep_src_tmp, {"space_id": "spC", "user_id": "", "cwd": "C:/mine"},
            "target-uid", _m_bmp, {})
        _names_own = [r[0] for r in _mc.execute("SELECT name FROM spaces WHERE user_id='target-uid'")]
        check("源会话 user_id 为空时错挂他人分组：不复制他人分组名称与目录",
              _fin_own != "spC" and "第三方组" not in _names_own, f"{_fin_own} {_names_own}")
        _mc.close()

        # (c) _rollback_repair：失败时边车移回原位不丢 WAL 行、成功/失败均无 restore-tmp 残留
        # 安全隔离：_rollback_repair 内部按环境变量解析 edition，必须把 env 锁到临时 home
        # 并断言解析结果确为临时库，finally 恢复原 env，绝不允许触碰真实库！
        _rb_r_home = tmp / "rb-repair-sidecar"
        _prev_rb_env = os.environ.get("WORKBUDDY_MIGRATE_HOME")
        os.environ["WORKBUDDY_MIGRATE_HOME"] = str(_rb_r_home)
        try:
            ep_dom_rs = ms.resolve_edition("domestic")
            assert ep_dom_rs.db.parent.parent == _rb_r_home.resolve(), (
                f"安全锁：测试库必须位于临时目录下，实际 {ep_dom_rs.db}")
            ep_dom_rs.root.mkdir(parents=True, exist_ok=True)
            _cr = _new_conn(ep_dom_rs.db)
            try:
                _cr.execute("PRAGMA journal_mode=WAL")
                _cr.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, space_id TEXT)")
                _cr.execute("INSERT INTO sessions VALUES ('base', NULL)")
                _cr.commit()
                _snap_src_dir = tmp / "repair-bp-sidecar"
                _snap_src_dir.mkdir(parents=True, exist_ok=True)
                assert ms.snapshot_db(ep_dom_rs.db, _snap_src_dir / "snapshot.db")
                _cr.execute("PRAGMA wal_autocheckpoint=0")
                _cr.execute("INSERT INTO sessions VALUES ('wal-u1', NULL), ('wal-u2', NULL)")
                _cr.commit()
                (_snap_src_dir / "meta.json").write_text(_json.dumps(
                    {"kind": "repair_spaces", "edition": "domestic", "tag": _snap_src_dir.name}),
                    encoding="utf-8")
                _real_replace = os.replace
                _ctx_m = __import__("contextlib")
                _io_m = __import__("io")
                try:
                    os.replace = lambda a, b: (_ for _ in ()).throw(OSError("simulated replace busy"))
                    with _ctx_m.redirect_stdout(_io_m.StringIO()):
                        _rb_ret = ms._rollback_repair(
                            _snap_src_dir, {"edition": "domestic"}, assume_yes=True)
                finally:
                    os.replace = _real_replace
                _cc1 = _new_conn(ep_dom_rs.db)
                try:
                    _vals_back = sorted(r[0] for r in _cc1.execute("SELECT id FROM sessions").fetchall())
                finally:
                    _cc1.close()
                _tmp_left = list(ep_dom_rs.db.parent.glob("*.restore-tmp-*"))
                check("_rollback_repair：replace 失败时 -wal/-shm 已移回原位（未丢 WAL 已提交数据）且返回 False",
                      _rb_ret is False and _vals_back == ["base", "wal-u1", "wal-u2"] and not _tmp_left,
                      f"{_vals_back} tmp={_tmp_left}")
            finally:
                _cr.close()
            with _ctx_m.redirect_stdout(_io_m.StringIO()):
                _rb_ok2 = ms._rollback_repair(_snap_src_dir, {"edition": "domestic"}, assume_yes=True)
            _tmp_left2 = list(ep_dom_rs.db.parent.glob("*.restore-tmp-*"))
            _cc2 = _new_conn(ep_dom_rs.db)
            try:
                _ids_after2 = sorted(r[0] for r in _cc2.execute("SELECT id FROM sessions").fetchall())
            finally:
                _cc2.close()
            check("_rollback_repair：成功路径无 .restore-tmp 主文件/边车残留且快照已还原",
                  _rb_ok2 is True and not _tmp_left2 and _ids_after2 == ["base"],
                  f"rb_ok2={_rb_ok2} ids={_ids_after2} tmp={_tmp_left2}")
        finally:
            if _prev_rb_env is None:
                os.environ.pop("WORKBUDDY_MIGRATE_HOME", None)
            else:
                os.environ["WORKBUDDY_MIGRATE_HOME"] = _prev_rb_env

        # [22.8] 沙箱 shim 剥离 + 重开（真实子进程 + 假 sitecustomize 标记 + 含空格路径/参数 + 退出码透传）
        # 原 PYTHONPATH 保持不动（子进程 env 单独设置，不污染测试进程环境）
        import subprocess as _subp
        _shim_dir = tmp / "fake shim dir"
        _shim_dir.mkdir(parents=True, exist_ok=True)
        (_shim_dir / "sitecustomize.py").write_text(
            "import os\n"
            "_m = os.environ.get('WB_TEST_SHIM_MARKER')\n"
            "if _m:\n"
            "    with open(_m, 'a', encoding='utf-8') as _f:\n"
            "        _f.write('shim-loaded\\n')\n", encoding="utf-8")
        _script_space_dir = tmp / "script dir with space"
        _script_space_dir.mkdir(parents=True, exist_ok=True)
        for _sname in ("spaces_common.py", "migrate.py", "migrate_session.py", "migrate_project.py"):
            # spaces_common.py 为 scripts/ 分发包的标准组成部分（公共 spaces 模块，K21），随包一起复制
            _sh.copy2(str(ROOT / "scripts" / _sname), str(_script_space_dir / _sname))
        _synthetic_home = tmp / "shim-test-home"
        ms.resolve_edition("domestic", home=_synthetic_home).root.mkdir(parents=True, exist_ok=True)
        _sdb = _synthetic_home / ".workbuddy" / "workbuddy.db"
        _sc = _new_conn(_sdb)
        _sc.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, cwd TEXT, last_activity_at INTEGER, deleted_at INTEGER, user_id TEXT)")
        _sc.commit(); _sc.close()

        for _sname in ("migrate.py", "migrate_session.py", "migrate_project.py"):
            _marker = tmp / f"marker-{ _sname }.log"
            _env = dict(os.environ, PYTHONPATH=str(_shim_dir), WB_TEST_SHIM_MARKER=str(_marker),
                        WORKBUDDY_MIGRATE_HOME=str(_synthetic_home))
            # 1) 脚本路径含空格 + PYTHONPATH 有真 shim：剥离后重开应正常打印 --help 且 shim 只在外层加载 1 次
            _r1 = _subp.run([sys.executable, "-B", str(_script_space_dir / _sname), "--help"],
                            env=_env, capture_output=True, text=True, timeout=60)
            _mark_lines = _marker.read_text(encoding="utf-8").splitlines() if _marker.exists() else []
            check(f"{_sname}：含空格脚本路径剥离 shim 后正常启动且子进程不再加载 shim",
                  _r1.returncode == 0 and "usage:" in _r1.stdout.lower() and len(_mark_lines) == 1,
                  f"rc={_r1.returncode} marks={len(_mark_lines)} out={_r1.stdout[-150:]} err={_r1.stderr[-200:]}")

        # 2) 参数含空格 + 子进程业务失败非零退出码透传（Windows execv 会吞成 0，subprocess.call 应透传 1）
        _m2 = tmp / "marker-passthrough.log"
        _env2 = dict(os.environ, PYTHONPATH=str(_shim_dir), WB_TEST_SHIM_MARKER=str(_m2),
                     WORKBUDDY_MIGRATE_HOME=str(_synthetic_home))
        _r_mp_err = _subp.run(
            [sys.executable, "-B", str(_script_space_dir / "migrate_project.py"),
             "info", "not exist 中文 带空格 包.wbproj"],
            env=_env2, capture_output=True, text=True, timeout=60)
        check("migrate_project：含空格参数原样传递且非零退出码透传（rc==1 而非被吞成 0）",
              _r_mp_err.returncode == 1 and "包不存在" in _r_mp_err.stdout,
              f"rc={_r_mp_err.returncode} out={_r_mp_err.stdout[-200:]} err={_r_mp_err.stderr[-200:]}")

        _r_ms_err = _subp.run(
            [sys.executable, "-B", str(_script_space_dir / "migrate_session.py"),
             "--session-id", "no-such-id 123", "--dry-run", "--yes", "--force"],
            env=dict(_env2), capture_output=True, text=True, timeout=60)
        check("migrate_session：剥离 shim 后业务失败非零退出码透传（rc==1）",
              _r_ms_err.returncode == 1 and "找不到对话" in _r_ms_err.stdout,
              f"rc={_r_ms_err.returncode} out={_r_ms_err.stdout[-200:]} err={_r_ms_err.stderr[-200:]}")

        _r_m_err = _subp.run(
            [sys.executable, "-B", str(_script_space_dir / "migrate.py"),
             "--source", "../bad 越界", "--target", _SP_UID_D, "--yes"],
            env=dict(_env2), capture_output=True, text=True, timeout=60)
        check("migrate.py：剥离 shim 后路径越界拒绝且非零退出码透传（rc==1）",
              _r_m_err.returncode == 1 and "非法路径成分" in _r_m_err.stdout,
              f"rc={_r_m_err.returncode} out={_r_m_err.stdout[-200:]} err={_r_m_err.stderr[-200:]}")

        # 3) 三个脚本被 import 时（__name__ != __main__）不重开宿主进程
        for _sname in ("migrate.py", "migrate_session.py", "migrate_project.py"):
            _modn = _sname[:-3]
            _code_imp = ("import sys; sys.path.insert(0, " + repr(str(_script_space_dir)) + "); "
                         f"import {_modn}; print('IMPORT_OK_NO_EXEC')")
            _ri = _subp.run([sys.executable, "-c", _code_imp], env=_env2,
                            capture_output=True, text=True, timeout=60)
            check(f"{_modn} 被 import 时不重开宿主进程",
                  _ri.returncode == 0 and "IMPORT_OK_NO_EXEC" in _ri.stdout and _ri.stdout.count("IMPORT_OK_NO_EXEC") == 1,
                  f"rc={_ri.returncode} out={_ri.stdout[-200:]}")
        # 第四轮外部复查（S-A/S-B/S-C/S-D）正式固化回归测试（计入全局 PASS/FAIL）
        with _tf.TemporaryDirectory(prefix="r4-reg-") as _r4_dir:
            _r4_p, _r4_f = _r4_review_regressions(Path(_r4_dir), str(ROOT / 'scripts'))
        PASS.extend(_r4_p)
        FAIL.extend(_r4_f)
    finally:
        # Windows 删除数据库前须释放句柄，保留调用方已有的连接。
        _close_open_conns(keep=conn_start)
        if old_env is None:
            os.environ.pop("WORKBUDDY_MIGRATE_HOME", None)
        else:
            os.environ["WORKBUDDY_MIGRATE_HOME"] = old_env
        try:
            migrate._stdin_can_prompt = _orig_can_prompt
        except Exception:
            pass    # import 就失败时这个桩也不存在
        _sh.rmtree(tmp)




def migrate_py_e2e(home):
    """migrate.py 整账号迁移的端到端用例

    此前 migrate.py 只有纯函数级单测（create_backup / rollback / _backup_db / …），
    **主流程 migrate() 一次都没真正跑过** —— 这个缺口
    而「回滚 meta 兜底、边车清理顺序」两项正好都落在未覆盖区。
    这里在 fixture 上真跑一遍：造源账号 → 改 user_id → 校验备份 → 整库回滚。
    """
    print("\n[23] migrate.py 整账号迁移端到端（改 user_id + 备份 + 整库回滚）")
    mig = ROOT / "scripts" / "migrate.py"
    # ⚠️ 必须用 --dir 钉住版本：migrate.py 的自动探测在"两个版本目录都存在"时
    # 优先选国际版（~/.workbuddy-ai），而本用例造的数据在国内版里 ——
    # 不钉住的话它会在 intl 库上跑，判定"源账号无任何数据"直接返回（不报错、也不备份）。
    dom_dir = home / ".workbuddy"

    def run_mig(args, stdin=None):
        env = dict(os.environ)
        env["WORKBUDDY_MIGRATE_HOME"] = str(home)
        env["PYTHONIOENCODING"] = "utf-8"
        env.pop("PYTHONPATH", None)   # 防 os.execv re-exec 吞退出码（见 run()）
        return subprocess.run(
            [PY, str(mig), "--dir", str(dom_dir)] + args, env=env, capture_output=True,
            text=True, encoding="utf-8", errors="replace", input=stdin, timeout=180,
        )

    # --- 只读命令 ---
    r = run_mig(["--diagnose"])
    check("migrate.py --diagnose 可执行", r.returncode == 0, r.stderr[-300:])
    check("诊断输出含账号分布", "账号数据诊断" in r.stdout and "当前登录" in r.stdout,
          r.stdout[-300:])
    r = run_mig(["--list-tasks"])
    check("migrate.py --list-tasks 可执行", r.returncode == 0, r.stderr[-300:])

    sid, _title = pick_test_session(home)
    dst_uid = _current_uid(home, "domestic")
    src_uid = "11111111-1111-1111-1111-111111111111"
    if not (sid and dst_uid):
        print("  ⏭️  缺少可用的 session 或当前 uid，跳过整账号迁移用例")
        return

    # --- 造一个"旧账号"名下的对话，然后整账号迁到当前账号 ---
    _set_uid(home, "domestic", sid, src_uid)
    before_tags = set(_account_backup_tags(home))
    r = run_mig(["--source", src_uid, "--target", dst_uid, "--yes", "--force"])
    check("整账号迁移可执行", r.returncode == 0, r.stderr[-400:])
    row = db_rows(home, "domestic", sid)
    check("该对话的 user_id 已迁到目标账号",
          row is not None and row[1] == dst_uid,
          f"got={(row[1] if row else None) or ''}… want={dst_uid[:8]}…  out={r.stdout[-200:]}")

    new_tags = [t for t in _account_backup_tags(home) if t not in before_tags]
    check("已创建整账号备份", len(new_tags) == 1, str(new_tags))
    tag = new_tags[0] if new_tags else None
    if tag:
        mp = home / ".workbuddy" / "migrate_backups" / tag / "meta.json"
        check("备份 meta.json 已写出且可解析（原子写）", mp.exists() and _json_ok(mp), str(mp))
        if _json_ok(mp):
            import json
            meta = json.loads(mp.read_text(encoding="utf-8"))
            check("meta 记录了 target_uid", meta.get("target_uid") == dst_uid,
                  str(meta)[:200])
        rr = run_mig(["--rollback", tag, "--yes", "--force"])
        check("整账号回滚可执行", rr.returncode == 0, rr.stderr[-400:])
        row2 = db_rows(home, "domestic", sid)
        check("回滚后 user_id 复原", row2 is not None and row2[1] == src_uid,
              f"got={(row2[1] if row2 else None) or ''} want={src_uid}")

    # --- 源账号在所选目录下确实没数据时，必须说清"用的是哪个目录" ---
    # 两个版本都装时自动探测会选国际版，用户在国内版里有数据却只看到
    # "无任何数据"（退出码还是 0），很容易误判成"真没东西可迁"。
    r = run_mig(["--source", "22222222-2222-2222-2222-222222222222",
                 "--target", dst_uid, "--yes", "--force"])
    # 退出码 3 = 无数据可迁（见 README「退出码」）：不能与「迁移成功」的 0 混用
    check("源账号无数据时给出目录与换版本提示",
          r.returncode == 3 and "本次使用的数据目录" in r.stdout and "--dir" in r.stdout,
          f"rc={r.returncode} {r.stdout[-300:]}")

    _set_uid(home, "domestic", sid, dst_uid)   # 还原现场


def cli_entrypoints_e2e(home):
    """两个此前零覆盖的用户入口：`--backups` 列表、交互式向导

    这两个都是用户直接打交道的入口，却从未被任何用例跑过。交互式向导尤其值得补：
    近期改过它的参数透传（`--mode` / `--dry-run` / `--yes` / `--target-uid` /
    `--backup-dir` 以前在"未给 --session-id"时被静默丢弃），改完没有任何回归网。
    """
    print("\n[24] CLI 入口：--backups 列表 + 交互式向导（--dry-run 不写盘）")
    sid, _title = pick_test_session(home)
    if not sid:
        print("  ⏭️  fixture 里没有可用对话，跳过")
        return

    # --- 1) --backups：先造一个备份，再列出来 ---
    _remove_from_intl(home, sid)
    r = run(["--from", "domestic", "--to", "intl", "--session-id", sid,
             "--mode", "copy", "--yes", "--force"], home)
    check("造备份：copy 迁移成功", r.returncode == 0, r.stderr[-300:])
    r = run(["--backups"], home)
    check("--backups 可执行", r.returncode == 0, r.stderr[-300:])
    check("--backups 列出备份与回滚命令",
          "单对话迁移备份" in r.stdout and "--rollback" in r.stdout, r.stdout[-400:])
    tag = _last_backup_tag(home, "intl")
    if tag:
        check("--backups 列出了刚建的备份", tag[:20] in r.stdout, r.stdout[-400:])

    # --- 2) 交互式向导 + --dry-run：走完全流程但不写盘 ---
    before_src = db_rows(home, "domestic")
    before_dst = db_rows(home, "intl")
    # 输入顺序：源版本(1=国内版) → 目标版本(2=国际版) → 选对话(1) → 模式(1=move)
    r = run(["--dry-run", "--force"], home, stdin="1\n2\n1\n1\n")
    check("向导 --dry-run 可执行", r.returncode == 0, r.stderr[-400:])
    check("向导走到第 4 步并打印计划",
          "第 4 步" in r.stdout and "dry-run" in r.stdout, r.stdout[-400:])
    check("向导 --dry-run 未改动任何数据",
          db_rows(home, "domestic") == before_src and db_rows(home, "intl") == before_dst,
          f"src {before_src}→{db_rows(home, 'domestic')} "
          f"dst {before_dst}→{db_rows(home, 'intl')}")

    # --- 3) 向导透传 --mode：不应再问模式 ---
    r = run(["--dry-run", "--mode", "copy", "--force"], home, stdin="1\n2\n1\n")
    check("向导透传 --mode（不再重复询问）",
          r.returncode == 0 and "来自命令行 --mode" in r.stdout, r.stdout[-400:])

    _remove_from_intl(home, sid)


def _set_status(home, edition, sid, status, created_at=None):
    """直接改某版本 fixture 里某个 session 的 status（测试用）

    restore_tasks 会用 `WHERE status='working' ORDER BY created_at DESC LIMIT 1`
    猜"当前 session"，测试里把它置成 working 并给一个极大的 created_at 才能稳定命中。
    """
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    if created_at is None:
        c.execute("UPDATE sessions SET status = ? WHERE id = ?", (status, sid))
    else:
        c.execute("UPDATE sessions SET status = ?, created_at = ? WHERE id = ?",
                  (status, created_at, sid))
    c.commit()
    c.close()


def _other_session_id(home, edition, exclude):
    """取一条不等于 exclude 的 session id（测试用）"""
    db = home / (".workbuddy-ai" if edition == "intl" else ".workbuddy") / "workbuddy.db"
    c = _conn(str(db))
    r = c.execute(
        "SELECT id FROM sessions WHERE id != ? ORDER BY last_activity_at DESC LIMIT 1",
        (exclude,),
    ).fetchone()
    c.close()
    return r[0] if r else None


def task_restore_e2e(home):
    """`--restore-tasks` / `--generate-commands`：此前零覆盖的任务恢复写路径

    `restore_tasks()` 会把历史任务重新写成 `tasks/<当前 session>/<n>.json`，
    是仓库里最后一个没被任何用例跑过的写路径。
    """
    print("\n[25] migrate.py 任务恢复：--restore-tasks / --generate-commands")
    dom = home / ".workbuddy"
    mig = ROOT / "scripts" / "migrate.py"

    def run_mig(args):
        env = dict(os.environ)
        env["WORKBUDDY_MIGRATE_HOME"] = str(home)
        env["PYTHONIOENCODING"] = "utf-8"
        env.pop("PYTHONPATH", None)   # 防 os.execv re-exec 吞退出码（见 run()）
        return subprocess.run(
            [PY, str(mig), "--dir", str(dom)] + args, env=env, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=180,
        )

    sid, _title = pick_test_session(home)
    # ⚠️ "当前 session"必须与源 session 不同：否则 restore_tasks 读写的都是同一个
    # tasks/<sid>/ 目录，断言会读到源文件而不是恢复出的文件（第一版就栽在这）
    cur_sid = _other_session_id(home, "domestic", sid)
    if not (sid and cur_sid):
        print("  ⏭️  没有可用对话，跳过")
        return

    # 造数据：源 session 下放一个 pending 任务
    src_tasks = dom / "tasks" / sid
    src_tasks.mkdir(parents=True, exist_ok=True)
    (src_tasks / "1.json").write_text(
        json.dumps({"subject": "端到端任务A", "description": "d", "status": "pending",
                    "id": "1"}, ensure_ascii=False),
        encoding="utf-8",
    )
    # 造"当前 session"：置 working + 极大 created_at，保证被稳定选中
    _set_status(home, "domestic", cur_sid, "working", created_at=9999999999999)

    # --restore-tasks 只读库 + 写 tasks/，守卫已放宽为「只告警」；
    # 这里保留 --force 仅为兼容旧用例（守卫不再拦这条路径）
    r = run_mig(["--restore-tasks", "--session", sid, "--yes", "--force"])
    check("--restore-tasks 可执行", r.returncode == 0, r.stderr[-400:])
    check("任务恢复流程跑完", "任务恢复完成" in r.stdout, r.stdout[-400:])
    m = re.search(r"当前 session: (\S+)", r.stdout)
    got = m.group(1) if m else None
    check("解析出恢复目标 session", got == cur_sid, f"got={got} want={cur_sid}")
    if got:
        dst_dir = dom / "tasks" / got
        files = sorted(dst_dir.glob("*.json")) if dst_dir.exists() else []
        check("任务文件已写入该 session 的 tasks 目录", len(files) >= 1, str(dst_dir))
        # 目标目录里可能本来就有文件（next_id 会往后排），所以要看【有没有一份】
        # 带 restored_from_session 元数据的恢复产物，而不是盯第一个文件
        texts = [f.read_text(encoding="utf-8") for f in files]
        check("恢复出的任务含 subject 与 restored_from 元数据",
              any("端到端任务A" in t and "restored_from_session" in t for t in texts),
              f"{files} {texts[:1]}")

    # --generate-commands：只读打印，不写盘
    before = len(list((dom / "tasks").rglob("*.json")))
    r = run_mig(["--restore-tasks", "--generate-commands", "--session", sid])
    check("--generate-commands 可执行", r.returncode == 0, r.stderr[-400:])
    check("--generate-commands 打印 TaskCreate 参数",
          "端到端任务A" in r.stdout and "activeForm" in r.stdout, r.stdout[-400:])
    after = len(list((dom / "tasks").rglob("*.json")))
    check("--generate-commands 不写盘", before == after, f"{before} → {after}")

    _rm(src_tasks)


def _case_full_copy_keeps_source(home):
    """[26] copy 模式的 --full 回滚不还原源侧（源是用户特意保留的）"""
    print("\n[26] copy 模式的 --full 回滚不还原源侧（源是用户特意保留的）")
    c_sid, _c_title = first_session(home, "domestic")
    if c_sid:
        _remove_from_intl(home, c_sid)
        r = run(["--from", "domestic", "--to", "intl", "--session-id", c_sid,
                 "--mode", "copy", "--yes", "--force"], home)
        check("copy 迁移成功", r.returncode == 0, r.stderr[-300:])
        tag = _last_backup_tag(home, "intl")
        if tag:
            src_db = home / ".workbuddy" / "workbuddy.db"
            # 迁移之后再取指纹：这里要比的是"回滚有没有动源"，不是"迁移有没有动源"
            before = hashlib.md5(src_db.read_bytes()).hexdigest()
            rr = run(["--rollback", tag, "--full", "--yes", "--force"], home)
            check("--full 回滚可执行", rr.returncode == 0, rr.stderr[-300:])
            check("copy 模式输出跳过源库的提示", "跳过" in rr.stdout, rr.stdout[-300:])
            after = hashlib.md5(src_db.read_bytes()).hexdigest()
            # copy 模式迁移没碰过源侧数据，还原整库快照会把源版本迁移之后新增的
            # 对话 / 消息一起抹掉（精确回滚一向是用 source_deleted 守卫的）
            check("copy 模式 --full 回滚后源库逐字节未变", before == after,
                  f"{before[:8]} → {after[:8]}")
            # 反证：目标侧必须真的滚回去了 —— 否则"源库没变"可能只是压根没执行
            check("--full 回滚后目标侧的对话已撤掉",
                  db_rows(home, "intl", c_sid) is None)
        _remove_from_intl(home, c_sid)



def _case_full_requires_rollback(home):
    """[27] --full 不带 --rollback 要显式报错"""
    print("\n[27] --full 不带 --rollback 要显式报错，不能被静默忽略")
    r = run(["--full", "--yes", "--force"], home)
    check("--full 缺少 --rollback 时退出非 0", r.returncode != 0, r.stdout[-300:])
    check("--full 缺少 --rollback 时给出用法说明",
          "--full" in r.stdout and "--rollback" in r.stdout, r.stdout[-200:])




def backup_variants_e2e(home):
    """[28] 旧格式 / 缺件 / 损坏备份：三条完整 CLI 回滚

    长期挂账的两条 e2e 合并成同一套 fixture：复制一份正常备份，分别改造成
    「v2 平铺」「缺一个正文文件」「dst_session.json 损坏」，各跑一次真实
    `--rollback`，覆盖读取回退、缺件记账、usage 孤儿三条分支。
    每个变体用独立的 home 副本，避免三次回滚互相污染主 fixture 的状态。
    """
    print("\n[28] 旧格式 / 缺件 / 损坏备份：三条完整 CLI 回滚")

    def _mk_flat(bp):
        """把 v3 的 {slug}/{name} 备份改造成 v2 平铺，并去掉 meta 里的 rel"""
        mp = bp / "meta.json"
        meta = json.loads(mp.read_text(encoding="utf-8"))
        for key, group in (("src_files", "files"), ("dst_files", "dst_files"),
                           ("override_files", "override_files")):
            for f in (meta.get(key) or []):
                rel = f.pop("rel", None)
                if not rel:
                    continue
                src, dst = bp / group / rel, bp / group / f["name"]
                if src.exists() and src != dst:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if src.is_dir():
                        shutil.copytree(src, dst, dirs_exist_ok=True)
                    else:
                        shutil.copy2(src, dst)
        meta["version"] = 2
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return bool(meta.get("src_files"))

    def _mk_missing(bp):
        meta = json.loads((bp / "meta.json").read_text(encoding="utf-8"))
        for f in (meta.get("src_files") or []):
            p = bp / "files" / (f.get("rel") or f["name"])
            if p.is_file():
                p.unlink()
                return True
        return False

    def _mk_broken(bp):
        mp = bp / "meta.json"
        meta = json.loads(mp.read_text(encoding="utf-8"))
        meta["target_existed"] = True
        (bp / "dst_session.json").write_text("{ 不是 JSON", encoding="utf-8")
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return True

    variants = (
        ("旧平铺备份", "flat", _mk_flat),
        ("缺件备份", "missing", _mk_missing),
        ("损坏目标行备份", "broken", _mk_broken),
    )
    _close_open_conns()   # 复制前让 WAL 落盘，副本里的库才完整
    _leftovers = []
    for _label, _suffix, _mutate in variants:
        _vroot = Path(tempfile.mkdtemp(prefix="wb-bkvar-"))
        _vh = _vroot / "home"
        try:
            shutil.copytree(home, _vh)
            _vsid, _ = pick_test_session(_vh)
            _r = run(["--from", "domestic", "--to", "intl", "--session-id", _vsid,
                      "--mode", "move", "--yes", "--force",
                      "--on-conflict", "overwrite"], _vh)
            if _r.returncode != 0:
                check(f"{_label}：迁移准备成功", False,
                      (_r.stdout + _r.stderr)[-300:])
                continue
            _tag = _last_backup_tag(_vh, "intl")
            if not _tag:
                check(f"{_label}：备份已创建", False, "")
                continue
            _bp0 = _backup_root(_vh, "intl") / _tag
            _bp = _backup_root(_vh, "intl") / (_tag + "_" + _suffix)
            shutil.copytree(_bp0, _bp)
            if not _mutate(_bp):
                check(f"{_label}：变体构造成功", False, "")
                continue
            _usage_before = False
            if _suffix == "broken":
                _ensure_usage(_vh, "intl", _vsid)
                _usage_before = _usage_exists(_vh, "intl", _vsid)
                # _ensure_usage 写库失败时只告警；若不钉住前置条件，
                # 后面的「usage 行仍在」会退化成恒真断言
                check("损坏目标行：构造前置——回滚前 usage 行存在", _usage_before)
            _rr = run(["--rollback", _bp.name, "--yes", "--force"], _vh)
            _out = _rr.stdout + _rr.stderr
            if _suffix == "flat":
                check("旧平铺备份：完整 CLI 回滚成功", _rr.returncode == 0, _out[-500:])
                check("旧平铺备份：源侧正文已还原",
                      len(project_files(_vh, "domestic", _vsid)) >= 1,
                      f"files={len(project_files(_vh, 'domestic', _vsid))}")
                check("旧平铺备份：没有误报缺件", "备份缺少" not in _out, _out[-300:])
            elif _suffix == "missing":
                check("缺件备份：回滚如实报「备份缺少」", "备份缺少" in _out, _out[-400:])
                check("缺件备份：回滚退出码非 0", _rr.returncode != 0,
                      f"rc={_rr.returncode}")
            else:
                check("损坏目标行：usage 未删造成孤儿（有输出）",
                      "未删除（避免孤儿）" in _out, _out[-500:])
                check("损坏目标行：usage 行仍在",
                      _usage_before and _usage_exists(_vh, "intl", _vsid),
                      f"before={_usage_before}")
        finally:
            _close_open_conns()
            shutil.rmtree(_vroot, ignore_errors=True)
            if _vroot.exists():
                # 副本里是真实对话正文与记忆，静默残留等于持续泄漏个人数据
                _leftovers.append(str(_vroot))
    check("三个变体的临时 home 副本均已清理", not _leftovers, str(_leftovers))


if __name__ == "__main__":
    sys.exit(main())

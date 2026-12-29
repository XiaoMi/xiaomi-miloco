"""macOS launchd 分支：plist 生成 + 平台选路 + launchctl 生命周期。"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import time

import pytest

from miloco_cli.commands import service


def _cp(rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["launchctl"], returncode=rc, stdout=out, stderr=err
    )


# autouse fixture 默认把 _same_miloco_home / kill 函数打成 no-op（防真杀进程）；
# 要测真实实现的用例用这些引用。
_REAL_SAME_MILOCO_HOME = service._same_miloco_home
_REAL_TERMINATE = service._terminate
_REAL_KILL_NOW = service._kill_now


@pytest.fixture(autouse=True)
def _redirect_plist(monkeypatch, tmp_path):
    """把 LaunchAgent plist 重定向到 tmp，避免污染真实 ~/Library/LaunchAgents。"""
    monkeypatch.setattr(
        service, "_launchagent_plist", lambda: tmp_path / "com.xiaomi.miloco.backend.plist"
    )


@pytest.fixture(autouse=True)
def _no_real_process_scan(monkeypatch):
    """默认不让测试扫真实进程表 / 调真实 launchctl。

    新增的残留回收会 SIGKILL 命中的 PID；开发机若正跑着 backend（或测试机就是部
    署机），跑一遍 CLI 测试就会把真进程杀掉。这里把「能否证明属于本实例」默认
    打成否，并把真正的 kill 与 launchctl 变成 no-op；需要断言行为的用例自行覆盖。
    """
    monkeypatch.setattr(service, "_same_miloco_home", lambda pid: False)
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: None)
    monkeypatch.setattr(service, "_kill_now", lambda pid: None)
    # _launchd_backend_pid 走 _launchctl；默认失败即等价于 job 未运行。
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(1))


def test_use_launchd_matches_platform(monkeypatch):
    monkeypatch.setattr(service.sys, "platform", "darwin")
    assert service._use_launchd() is True
    monkeypatch.setattr(service.sys, "platform", "linux")
    assert service._use_launchd() is False


def test_generate_launchagent_plist_shape(monkeypatch, tmp_path):
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    monkeypatch.setattr(service, "_resolve_timezone", lambda: None)

    cmd = ["/opt/py/bin/python", "-m", "miloco.main"]
    service._generate_launchagent_plist(cmd)

    plist_path = service._launchagent_plist()
    assert plist_path.exists()
    data = plistlib.loads(plist_path.read_bytes())

    assert data["Label"] == "com.xiaomi.miloco.backend"
    # 启动器在前，backend 命令在后 —— python 作为签名启动器的子进程运行
    launcher = str(tmp_path / "miloco.app" / "Contents" / "MacOS" / "miloco")
    assert data["ProgramArguments"] == [launcher, *cmd]
    assert data["RunAtLoad"] is True
    # 对齐 supervisord autorestart=true:非 0 退出码或信号崩溃都重拉,clean exit 不拉
    assert data["KeepAlive"] == {"SuccessfulExit": False}
    # launchd 只 SIGKILL job 主进程(启动器),不递归收 python 子进程。收尾窗口必须
    # 长于 backend 自己的有界关停(uvicorn 10s + perception stop 10s),否则启动器
    # 先死、python 被 reparent 成孤儿;又必须短于 CLI 等卸载的预算。
    assert data["ExitTimeOut"] == service._LAUNCHD_EXIT_TIMEOUT_S
    assert service._LAUNCHD_BOOTOUT_WAIT_S > data["ExitTimeOut"]
    assert data["WorkingDirectory"] == str(tmp_path)
    # launchd 不做轮转,故它只兜底 backend dup2 之前的输出,写独立的小文件;
    # miloco-backend.log 由 backend 自己接管并轮转,不能再交给 StandardOutPath
    # (否则无人轮转,实测涨到 874MB)。
    assert data["StandardOutPath"] == str(tmp_path / "log" / "launchd-stdio.log")
    assert data["StandardErrorPath"] == str(tmp_path / "log" / "launchd-stdio.log")

    env = data["EnvironmentVariables"]
    # 关键契约:MILOCO_SUPERVISED 的语义是"外部管理者会收集并轮转我的 stdout"。
    # launchd 只重定向、不轮转,声称它会让 backend 的 bootstrap 跳过自管日志分支,
    # 于是两边都放手 → 日志无限增长。这条断言防止它被手滑加回来。
    assert "MILOCO_SUPERVISED" not in env
    assert env["MILOCO_HOME"] == str(tmp_path)
    assert env["HOME"]  # 必须显式给（launchd 不保证）
    assert "/opt/homebrew/bin" in env["PATH"]  # 后端 shell 调 ffmpeg 需要
    assert "/.local/bin" in env["PATH"]  # uv 工具所在，不能丢失继承
    # 未配置时区 → 不注入 TZ
    assert "TZ" not in env and "MILOCO_TIMEZONE" not in env


def test_generate_launchagent_plist_timezone(monkeypatch, tmp_path):
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    monkeypatch.setattr(service, "_resolve_timezone", lambda: "Asia/Shanghai")

    service._generate_launchagent_plist(["/opt/py/bin/python", "-m", "miloco.main"])
    env = plistlib.loads(service._launchagent_plist().read_bytes())[
        "EnvironmentVariables"
    ]
    assert env["TZ"] == "Asia/Shanghai"
    assert env["MILOCO_TIMEZONE"] == "Asia/Shanghai"


def test_generate_launchagent_plist_idempotent(monkeypatch, tmp_path):
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    monkeypatch.setattr(service, "_resolve_timezone", lambda: None)

    cmd = ["/opt/py/bin/python", "-m", "miloco.main"]
    service._generate_launchagent_plist(cmd)
    plist_path = service._launchagent_plist()
    mtime1 = plist_path.stat().st_mtime_ns
    service._generate_launchagent_plist(cmd)  # 内容不变 → 不重写
    assert plist_path.stat().st_mtime_ns == mtime1


# ─── launchctl 生命周期 ──────────────────────────────────────────────────────


def test_launchd_backend_pid_parses(monkeypatch):
    monkeypatch.setattr(
        service, "_launchctl", lambda *a: _cp(0, "\tstate = running\n\tpid = 4242\n")
    )
    assert service._launchd_backend_pid() == 4242
    # 未加载(print 非零)→ None
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(1))
    assert service._launchd_backend_pid() is None


def test_launchd_is_loaded(monkeypatch):
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    assert service._launchd_is_loaded() is True
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(1))
    assert service._launchd_is_loaded() is False


def test_launchd_reload_retries_on_eio(monkeypatch):
    """bootout→bootstrap 撞 EIO 竞态 → 重试后成功。"""
    monkeypatch.setattr(service.time, "sleep", lambda *_: None)
    calls = {"bootstrap": 0}

    def fake(*args):
        cmd = args[0]
        if cmd == "print":  # 一直未加载 → wait 循环秒退、事后判定也 False
            return _cp(1)
        if cmd == "bootout":
            return _cp(0)
        if cmd == "bootstrap":
            calls["bootstrap"] += 1
            if calls["bootstrap"] == 1:
                return _cp(5, "", "Bootstrap failed: 5: Input/output error")
            return _cp(0)
        return _cp(0)

    monkeypatch.setattr(service, "_launchctl", fake)
    ok, err = service._launchd_reload()
    assert ok is True and err == ""
    assert calls["bootstrap"] == 2  # 首次 EIO → 重试第二次成功


def test_launchd_reload_gives_up_after_retries(monkeypatch):
    monkeypatch.setattr(service.time, "sleep", lambda *_: None)

    def fake(*args):
        if args[0] == "print":
            return _cp(1)
        if args[0] == "bootout":
            return _cp(0)
        return _cp(5, "", "persistent EIO")  # bootstrap 永远失败

    monkeypatch.setattr(service, "_launchctl", fake)
    ok, err = service._launchd_reload()
    assert ok is False and "persistent EIO" in err


def test_launchd_crashloop_check(monkeypatch):
    """窗口内 backend 换 ≥3 个 pid → 判 crashloop 并 bootout。单次重启(2 pid)容忍。"""
    pids = iter([100, 100, 200, 300, 300])
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: next(pids, None))
    booted = {"n": 0}
    monkeypatch.setattr(
        service,
        "_launchctl",
        lambda *a: (booted.__setitem__("n", booted["n"] + 1), _cp(0))[1],
    )
    check = service._launchd_crashloop_check()
    assert check() is False  # {100}
    assert check() is False  # {100}
    assert check() is False  # {100,200} = 2，容忍单次重启
    assert check() is True  # {100,200,300} = 3 → crashloop
    assert booted["n"] >= 1  # 已 bootout 停掉


def test_reap_legacy_supervisord(monkeypatch, tmp_path):
    """darwin 升级迁移:reap 残留 supervisord + 清老运行时文件。"""
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    monkeypatch.setattr(service, "_find_supervisord_pids", lambda: [111, 222])
    terminated: list[int] = []
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: terminated.append(pid))
    (tmp_path / "supervisord.conf").write_text("x")
    (tmp_path / "supervisord.pid").write_text("1")
    (tmp_path / "supervisor.sock").write_text("")

    reaped = service._reap_legacy_supervisord()
    assert reaped == [111, 222]
    assert terminated == [111, 222]
    assert not (tmp_path / "supervisord.conf").exists()
    assert not (tmp_path / "supervisord.pid").exists()
    assert not (tmp_path / "supervisor.sock").exists()


def test_reap_legacy_supervisord_noop(monkeypatch, tmp_path):
    """无残留时 no-op:不 terminate、不误删文件。"""
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    monkeypatch.setattr(service, "_find_supervisord_pids", lambda: [])
    monkeypatch.setattr(
        service, "_terminate", lambda *a, **k: pytest.fail("不应 terminate")
    )
    (tmp_path / "supervisord.conf").write_text("keep")
    assert service._reap_legacy_supervisord() == []
    assert (tmp_path / "supervisord.conf").exists()  # 未误删


def test_tail_lines(tmp_path):
    f = tmp_path / "log"
    f.write_text("line1\nline2\nline3\nline4\nline5\nline6\n")
    assert service._tail_lines(f, 3) == ["line4", "line5", "line6"]
    assert service._tail_lines(f, 10) == [
        "line1", "line2", "line3", "line4", "line5", "line6"
    ]
    assert service._tail_lines(tmp_path / "nope", 3) == []


def test_extract_log_ts():
    ts = service._extract_log_ts(
        "2026-07-30 12:34:56 - miot.central_hub - ERROR - ..."
    )
    # time.mktime 按本地时区解析;只要 > 0 即可（时区不等同,不判绝对值）
    assert ts > 0
    assert service._extract_log_ts("not a log line") == 0.0


def test_is_miloco_backend_proc(monkeypatch):
    """端口清理只针对本用户的 miloco backend，不误杀用户进程/别的用户的部署。"""
    uid = os.getuid()

    def _ps(args, **k):
        # args = ["ps", "-ww", "-p", pid, "-o", "uid=,command="]
        pid = args[args.index("-p") + 1]
        if pid == "1111":
            return subprocess.CompletedProcess(
                args, 0, stdout=f"{uid} /usr/bin/python -m miloco.main\n"
            )
        if pid == "3333":
            # 同命令行但是别人的进程：不能杀
            return subprocess.CompletedProcess(
                args, 0, stdout=f"{uid + 1} /usr/bin/python -m miloco.main\n"
            )
        return subprocess.CompletedProcess(
            args, 0, stdout=f"{uid} /usr/sbin/nginx -g daemon off;\n"
        )

    monkeypatch.setattr(service.subprocess, "run", _ps)
    assert service._is_miloco_backend_proc(1111) is True
    assert service._is_miloco_backend_proc(2222) is False
    assert service._is_miloco_backend_proc(3333) is False


def test_launchd_start_kills_only_miloco_port_pid(monkeypatch):
    """启动前端口清理：非 miloco 进程不杀，直接报 port already in use。"""
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: 9999)  # nginx 之类的用户进程
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: False)
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: True)
    monkeypatch.setattr(service, "_launcher_ready_or_exit", lambda pretty: None)
    monkeypatch.setattr(service, "_server_cmd_or_exit", lambda pretty: ["python"])
    killed = []
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: killed.append(pid))
    captured = {}
    monkeypatch.setattr(service, "print_result", lambda p, pretty: captured.update(p))
    cfg = {"server": {"url": "http://127.0.0.1:1810"}}
    with pytest.raises(SystemExit):
        service._launchd_start(cfg, pretty=False)
    assert killed == []  # 非 miloco 进程没有被杀
    assert "port already in use" in captured.get("message", "")


def test_launchd_kill_non_miloco_port_holder_reports(monkeypatch):
    """kill 时端口被非 miloco 进程占用 → 不误杀 + 明确报错。"""
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: 4242)  # 用户 http.server
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: False)
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: True)
    monkeypatch.setattr(service, "_has_port_lookup_tool", lambda: True)
    killed = []
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: killed.append(pid))
    captured = {}
    monkeypatch.setattr(service, "print_result", lambda p, pretty: captured.update(p))
    cfg = {"server": {"url": "http://127.0.0.1:1810"}}
    with pytest.raises(SystemExit):
        service._launchd_kill(cfg, pretty=False)
    assert killed == []  # 未误杀
    assert "非 miloco" in captured.get("error", "")


def test_launchd_kill_reaps_snapshot_and_orphans(monkeypatch):
    """逃生舱也要收孤儿：bootout 前快照旧 job，卸载后按 PID 收；再按 uid+home
    兜底收 ppid==1 的历史孤儿。否则孤儿不监听端口，用户看到 cleaned 但实际还在
    跑感知、抢摄像头。"""
    snapshots: list[set[int]] = []
    monkeypatch.setattr(service, "_launchd_job_pids", lambda: {100, 101})
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(
        service,
        "_reap_snapshot",
        lambda stale, grace=0: snapshots.append(stale) or [101, 100],
    )
    monkeypatch.setattr(
        service,
        "_miloco_backend_entries",
        lambda: [
            (100, 1, "/app/miloco /py/python -m miloco.main"),
            (101, 100, "/py/python -m miloco.main"),
            (300, 1, "/py/python -m miloco.main"),  # 历史孤儿
            (400, 999, "/dev/python -m miloco.main"),  # 不在 ppid==1 链上
        ],
    )
    monkeypatch.setattr(service, "_reap_pids", lambda pids, grace=0: list(pids))
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: None)
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    captured: dict = {}
    monkeypatch.setattr(service, "print_result", lambda p, pretty: captured.update(p))

    service._launchd_kill(_cfg(), pretty=False)

    assert snapshots == [{100, 101}]
    # 快照先收 101/100；兜底把历史孤儿 300 也收掉（100/101 不重复）。
    assert captured["killed_backend"] == [101, 100, 300]


def test_launchd_start_already_running(monkeypatch):
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 999)
    captured: dict = {}
    monkeypatch.setattr(
        service, "print_result", lambda payload, pretty: captured.update(payload)
    )
    cfg = {"server": {"url": "http://127.0.0.1:1810"}}
    with pytest.raises(SystemExit):
        service._launchd_start(cfg, pretty=False)
    assert "already running" in captured.get("message", "")


def test_launchd_start_missing_launcher_does_not_touch_running_backend(monkeypatch):
    """签名启动器缺失时必须先于任何破坏性拆卸退出:_launcher_ready_or_exit /
    _server_cmd_or_exit 任一失败都会 sys.exit(1),此时不能已经杀过旧
    supervisord/端口占用者 —— 否则用户从「老版本还在跑」变成「服务被停且起不来」。
    """
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(
        service, "_launcher_ready_or_exit", lambda pretty: (_ for _ in ()).throw(SystemExit(1))
    )
    reaped: list = []
    monkeypatch.setattr(
        service, "_reap_legacy_supervisord", lambda: reaped.append(1) or []
    )
    cleaned: list = []
    monkeypatch.setattr(
        service, "_cleanup_stale_port_holder", lambda *a, **k: cleaned.append(1)
    )

    with pytest.raises(SystemExit):
        service._launchd_start({"server": {"url": "http://127.0.0.1:1810"}}, pretty=False)

    assert reaped == []  # 校验失败前不许碰残留 supervisord
    assert cleaned == []  # 也不许碰占端口的旧后端


# ─── 环境变量透传（launchd 不继承 shell 环境） ────────────────────────────────


def test_passthrough_env_picks_miloco_and_network_vars(monkeypatch):
    """MILOCO_* 与代理/CA 变量要捞进来——launchd 不继承 shell,不透传就静默失效。"""
    monkeypatch.setenv("MILOCO_MODEL__OMNI__API_KEY", "sk-xxx")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("no_proxy", "localhost")  # 小写变体 httpx 认
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ca.pem")
    monkeypatch.setenv("UNRELATED_VAR", "nope")

    env = service._passthrough_env()

    assert env["MILOCO_MODEL__OMNI__API_KEY"] == "sk-xxx"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert env["no_proxy"] == "localhost"
    assert env["SSL_CERT_FILE"] == "/etc/ca.pem"
    assert "UNRELATED_VAR" not in env  # 白名单之外不带


def test_passthrough_env_denies_supervised_flag(monkeypatch):
    """MILOCO_SUPERVISED 必须挡死:透传进去会让 backend 跳过自管日志 → 退回无轮转。"""
    monkeypatch.setenv("MILOCO_SUPERVISED", "1")
    assert "MILOCO_SUPERVISED" not in service._passthrough_env()


def test_passthrough_env_denies_miloco_home(monkeypatch):
    """MILOCO_HOME 由 miloco_home() 算好显式写入,不从环境二次取。"""
    monkeypatch.setenv("MILOCO_HOME", "/tmp/whatever")
    assert "MILOCO_HOME" not in service._passthrough_env()


def test_plist_passthrough_does_not_override_explicit(monkeypatch, tmp_path):
    """显式项优先:环境里的同名值不能盖掉算好的 PATH / HOME / MILOCO_HOME。"""
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    monkeypatch.setenv("MILOCO_EXTRA_FLAG", "kept")
    monkeypatch.setattr(service, "_resolve_timezone", lambda: None)

    service._generate_launchagent_plist(["/opt/py/bin/python", "-m", "miloco.main"])
    env = plistlib.loads(service._launchagent_plist().read_bytes())[
        "EnvironmentVariables"
    ]

    assert env["MILOCO_EXTRA_FLAG"] == "kept"  # 透传生效
    assert env["MILOCO_HOME"] == str(tmp_path)  # 显式项仍是算出来的那个
    assert "/opt/homebrew/bin" in env["PATH"]  # PATH 没被环境里的覆盖


def test_is_miloco_backend_proc_uses_ww(monkeypatch):
    """必须传 -ww：macOS 的 BSD ps 在非 tty 输出下把 command 截断到 80 列，
    而默认安装路径（uv tool 的 venv python）+ ` -m miloco.main` 就在 80 列附近 ——
    用户名稍长就把判据词截掉，端口清理静默失效。"""
    seen: dict = {}

    def _ps(args, **k):
        seen["args"] = list(args)
        return subprocess.CompletedProcess(
            args, 0, stdout=f"{os.getuid()} python -m miloco.main\n"
        )

    monkeypatch.setattr(service.subprocess, "run", _ps)
    assert service._is_miloco_backend_proc(1111) is True
    assert "-ww" in seen["args"]


def test_find_supervisord_pids_uses_ww(monkeypatch, tmp_path):
    """同理：要匹配完整的 `supervisord -c <绝对路径 conf>`，截断会让迁移 reap 失效。"""
    monkeypatch.setattr(service, "miloco_home", lambda: tmp_path)
    seen: dict = {}

    def _ps(args, **k):
        seen["args"] = list(args)
        return subprocess.CompletedProcess(args, 0, stdout="")

    monkeypatch.setattr(service.subprocess, "run", _ps)
    service._find_supervisord_pids()
    assert "-ww" in seen["args"]


def test_launchd_start_kills_miloco_port_holder_and_continues(monkeypatch):
    """门禁的**正向**分支：确认是 miloco 残留就杀掉并继续启动。

    只有负向用例（非 miloco 不杀）时，把条件写反成 `not _is_miloco_backend_proc(...)`
    现有测试照样全绿 —— 那正好是「误杀用户进程」的方向。
    """
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: 7777)
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: True)
    killed: list = []
    # 杀掉之后端口就释放了
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: not killed)
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: killed.append(pid))
    monkeypatch.setattr(service, "_launcher_ready_or_exit", lambda pretty: None)
    monkeypatch.setattr(service, "_server_cmd_or_exit", lambda pretty: ["python"])
    monkeypatch.setattr(service, "_generate_launchagent_plist", lambda cmd: None)
    monkeypatch.setattr(service, "_launchd_reload", lambda *a, **k: (True, ""))
    monkeypatch.setattr(service, "_wait_for_health", lambda *a, **k: None)
    monkeypatch.setattr(service, "_launchd_crashloop_check", lambda: None)
    monkeypatch.setattr(service, "_check_lnp_blocked", lambda pretty: None)
    captured: dict = {}
    monkeypatch.setattr(service, "print_result", lambda p, pretty: captured.update(p))

    service._launchd_start({"server": {"url": "http://127.0.0.1:1810"}}, pretty=False)

    assert killed == [7777]
    assert captured.get("code") == 0 and captured.get("message") == "started"


def test_launchd_restart_cleans_stale_port_holder(monkeypatch):
    """restart 也要走同一段端口清理：旧 python 被 SIGKILL 成孤儿占端口时，
    只有 start 能自愈而 restart 直接 crashloop 报错，恢复路径不该不对称。"""
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: 7777)
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: True)
    killed: list = []
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: not killed)
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: killed.append(pid))
    monkeypatch.setattr(service, "_launcher_ready_or_exit", lambda pretty: None)
    monkeypatch.setattr(service, "_server_cmd_or_exit", lambda pretty: ["python"])
    monkeypatch.setattr(service, "_generate_launchagent_plist", lambda cmd: None)
    monkeypatch.setattr(service, "_launchd_reload", lambda *a, **k: (True, ""))
    monkeypatch.setattr(service, "_wait_for_health", lambda *a, **k: None)
    monkeypatch.setattr(service, "_launchd_crashloop_check", lambda: None)
    monkeypatch.setattr(service, "_check_lnp_blocked", lambda pretty: None)
    monkeypatch.setattr(service, "print_result", lambda p, pretty: None)

    service._launchd_restart({"server": {"url": "http://127.0.0.1:1810"}}, pretty=False)
    assert killed == [7777]


def test_launchd_restart_does_not_kill_live_managed_backend(monkeypatch):
    """有活着的受管实例时不许在这里掐它：端口正是它在占，
    应由 _launchd_reload 的 bootout 按 ExitTimeOut 优雅收走。"""
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 4321)
    killed: list = []
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: killed.append(pid))
    monkeypatch.setattr(
        service, "_find_pid_by_port", lambda url: pytest.fail("不该查端口")
    )
    monkeypatch.setattr(service, "_launcher_ready_or_exit", lambda pretty: None)
    monkeypatch.setattr(service, "_server_cmd_or_exit", lambda pretty: ["python"])
    monkeypatch.setattr(service, "_generate_launchagent_plist", lambda cmd: None)
    monkeypatch.setattr(service, "_launchd_reload", lambda *a, **k: (True, ""))
    monkeypatch.setattr(service, "_wait_for_health", lambda *a, **k: None)
    monkeypatch.setattr(service, "_launchd_crashloop_check", lambda: None)
    monkeypatch.setattr(service, "_check_lnp_blocked", lambda pretty: None)
    monkeypatch.setattr(service, "print_result", lambda p, pretty: None)

    service._launchd_restart({"server": {"url": "http://127.0.0.1:1810"}}, pretty=False)
    assert killed == []


def test_launchd_job_pids_includes_launcher_and_direct_children(monkeypatch):
    """快照只取「launcher + 它的直接子进程(python)」；别的 miloco 进程(历史孤儿)
    不在快照里，由 ppid==1 判据单独覆盖。不按 home 过滤：launchd 的 job pid 本身
    就是身份证明。"""
    uid = os.getuid()
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 200)
    monkeypatch.setattr(
        service,
        "_scan_ps_entries",
        lambda: [
            (200, 1, uid, "/app/miloco /py/python -m miloco.main"),
            (201, 200, uid, "/py/python -m miloco.main"),
            (300, 1, uid, "/py/python -m miloco.main"),
        ],
    )

    assert service._launchd_job_pids() == {200, 201}


def test_reap_stale_backends_kills_old_job_and_orphans_only(monkeypatch):
    """只收两类：bootout 前快照的旧 job 进程，以及 ppid==1 的历史孤儿。

    当前 job 的 launcher / python 和用户手工起的 dev 后端都不能碰 —— 后者既不在
    快照里，ppid 也不是 1，误杀会把开发环境的活实例带走。
    """
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 200)
    monkeypatch.setattr(
        service,
        "_miloco_backend_entries",
        lambda: [
            (200, 1, "/app/miloco /py/python -m miloco.main"),  # 当前 launcher
            (201, 200, "/py/python -m miloco.main"),  # 当前 python
            (100, 1, "/app/miloco /py/python -m miloco.main"),  # 旧 launcher
            (101, 100, "/py/python -m miloco.main"),  # 旧 python(还没 reparent)
            (300, 1, "/py/python -m miloco.main"),  # 历史孤儿
            (400, 999, "/dev/python -m miloco.main"),  # 用户 dev 实例
        ],
    )
    killed: list[int] = []
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: killed.append(pid))
    # entries 已由 _miloco_backend_entries 按 uid/home 过滤；这里复核谓词直接放行。
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: True)
    monkeypatch.setattr(service, "_same_miloco_home", lambda pid: True)

    service._reap_stale_backends({100, 101})

    # python(101) 先于 launcher(100) 收：后者 waitpid 立即返回，少等一轮 grace。
    assert killed == [101, 100, 300]


def test_reap_stale_backends_reaps_descendants_without_snapshot(monkeypatch):
    """start 场景没有旧 job 快照，只能靠 ppid==1 找根；启动器的 python 子进程必须
    跟着一起收 —— 先杀启动器会让它被 reparent，本轮进程表里就对不上了。"""
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 200)
    monkeypatch.setattr(
        service,
        "_miloco_backend_entries",
        lambda: [
            (200, 1, "/app/miloco /py/python -m miloco.main"),  # 当前 launcher
            (201, 200, "/py/python -m miloco.main"),  # 当前 python
            (100, 1, "/app/miloco /py/python -m miloco.main"),  # 上一轮残留的 launcher
            (101, 100, "/py/python -m miloco.main"),  # 它的 python(父子关系还在)
            (400, 999, "/dev/python -m miloco.main"),  # 用户 dev 实例
        ],
    )
    killed: list[int] = []
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: killed.append(pid))
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: True)
    monkeypatch.setattr(service, "_same_miloco_home", lambda pid: True)

    service._reap_stale_backends(set())

    assert killed == [101, 100]


def test_reap_stale_backends_skips_when_current_job_unknown(monkeypatch):
    """拿不到当前 job 主进程就分不清新旧实例 —— 宁可漏收，也不误杀刚起来的实例。"""
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(
        service,
        "_miloco_backend_entries",
        lambda: [(300, 1, "/py/python -m miloco.main")],
    )
    killed: list[int] = []
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: killed.append(pid))

    service._reap_stale_backends({300})

    assert killed == []


def test_miloco_backend_entries_scopes_to_uid_and_home(monkeypatch):
    """候选集必须是「同 uid + 同 MILOCO_HOME」：别的用户的进程、同用户另一套
    miloco(不同 home/端口) 都不能算进来。"""
    uid = os.getuid()
    monkeypatch.setattr(
        service,
        "_scan_ps_entries",
        lambda: [
            (111, 1, uid, "/py/python -m miloco.main"),  # 本实例
            (222, 1, uid + 1, "/py/python -m miloco.main"),  # 别的用户
            (333, 1, uid, "/py/python -m miloco.main"),  # 同用户另一套 home
            (444, 1, uid, "/usr/sbin/nginx -g daemon off;"),  # 无关进程
        ],
    )
    monkeypatch.setattr(service, "_same_miloco_home", lambda pid: pid != 333)

    assert service._miloco_backend_entries() == [(111, 1, "/py/python -m miloco.main")]


def test_same_miloco_home_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "miloco_home", lambda: tmp_path)
    if sys.platform.startswith("linux"):
        monkeypatch.setattr(service, "_read_proc_env_linux", lambda pid: None)
        assert _REAL_SAME_MILOCO_HOME(123) is False
        monkeypatch.setattr(
            service,
            "_read_proc_env_linux",
            lambda pid: {"MILOCO_HOME": str(tmp_path)},
        )
        assert _REAL_SAME_MILOCO_HOME(123) is True
        monkeypatch.setattr(
            service, "_read_proc_env_linux", lambda pid: {"MILOCO_HOME": "/other"}
        )
        assert _REAL_SAME_MILOCO_HOME(123) is False
    else:
        monkeypatch.setattr(service, "_read_ps_env_macos", lambda pid: None)
        assert _REAL_SAME_MILOCO_HOME(123) is False
        monkeypatch.setattr(
            service,
            "_read_ps_env_macos",
            lambda pid: f"python MILOCO_HOME={tmp_path} PATH=/bin",
        )
        assert _REAL_SAME_MILOCO_HOME(123) is True
        monkeypatch.setattr(
            service,
            "_read_ps_env_macos",
            lambda pid: "python MILOCO_HOME=/other PATH=/bin",
        )
        assert _REAL_SAME_MILOCO_HOME(123) is False


def test_ps_env_matches_home_handles_spaces():
    """macOS 的 ps eww 用空白分隔环境项；home 路径含空格时不能按 \\S+ 截断。
    用「精确值 + 下一个 KEY= / 行尾」匹配。"""
    expected = "/Volumes/My SSD/miloco"
    assert service._ps_env_matches_home(
        f"/py/python -m miloco.main HOME=/Users/cat "
        f"MILOCO_HOME={expected} PATH=/bin",
        expected,
    )
    # 只是前缀更长的另一个 home
    assert not service._ps_env_matches_home(
        "/py -m miloco.main MILOCO_HOME=/Volumes/My SSD/miloco2 PATH=/bin",
        expected,
    )
    # 另一个 home
    assert not service._ps_env_matches_home(
        "/py -m miloco.main MILOCO_HOME=/Volumes/My SSD/other PATH=/bin",
        expected,
    )
    # 最后一个环境项（行尾）
    assert service._ps_env_matches_home(
        f"/py -m miloco.main PATH=/bin MILOCO_HOME={expected}", expected
    )


def test_terminate_swallows_permission_error(monkeypatch):
    """无权处理的 PID 只能跳过：start/restart 已经起好新实例后，不能因为清理
    另一个用户的进程抛 PermissionError 而以 traceback 失败。

    必须调用模块级保存的真实实现：autouse fixture 已把 service._terminate /
    _kill_now 换成 no-op，直接调它们测不到新加的 except PermissionError。
    """

    def _kill(pid, sig):
        raise PermissionError(pid)

    monkeypatch.setattr(service.os, "kill", _kill)
    _REAL_TERMINATE(123, grace=0.1)  # 不抛异常
    _REAL_KILL_NOW(123)  # 同上


def test_reap_snapshot_kills_only_snapshot_pids(monkeypatch):
    """bootout 快照是精确账本：只收快照里的 PID，且必须同 uid + 命令行仍匹配
    (防 PID 复用)；快照外的进程一个都不碰。"""
    uid = os.getuid()
    monkeypatch.setattr(
        service,
        "_scan_ps_entries",
        lambda: [
            (100, 1, uid, "/app/miloco /py/python -m miloco.main"),
            (101, 100, uid, "/py/python -m miloco.main"),
            (200, 1, uid, "/app/miloco /py/python -m miloco.main"),  # 不在快照
            (300, 1, uid + 1, "/py/python -m miloco.main"),  # 别的用户
        ],
    )
    killed: list[int] = []
    monkeypatch.setattr(service, "_terminate", lambda pid, *a, **k: killed.append(pid))

    service._reap_snapshot({100, 101, 300})

    # python(101) 先收；100 是 launcher(ppid==1)，排后面。
    assert killed == [101, 100]


def test_launchd_reload_reaps_snapshot_before_bootstrap(monkeypatch):
    """回收必须落在「job 已卸载」之后、「bootstrap」之前：旧实例卡死时仍占着
    监听端口，等新实例起来、健康检查超时之后再收就太晚了。"""
    order: list = []

    def _fake_launchctl(*args):
        order.append(args[0])
        return _cp(0)

    monkeypatch.setattr(service, "_launchctl", _fake_launchctl)
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: False)
    monkeypatch.setattr(
        service,
        "_reap_snapshot",
        lambda stale, grace=service._REAP_GRACE_S: order.append(("reap", stale)),
    )
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: order.append("trim"))

    ok, err = service._launchd_reload({100, 101})

    assert ok and err == ""
    assert order == ["bootout", ("reap", {100, 101}), "trim", "bootstrap"]


def test_launchd_stop_reaps_snapshot_after_unload(monkeypatch):
    """stop 也要按快照收：就绪后端卡在 lifespan 关停、超过 ExitTimeOut 时，
    launchd 只杀启动器，python 会带着感知继续跑。"""
    reaped: list[set[int]] = []
    monkeypatch.setattr(service, "_backend_ready", lambda cfg: True)
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 200)
    monkeypatch.setattr(service, "_launchd_job_pids", lambda: {100, 101})
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: False)
    monkeypatch.setattr(service, "_wait_launchd_unload", lambda deadline: True)
    monkeypatch.setattr(
        service, "_reap_snapshot", lambda stale, grace=0: reaped.append(stale)
    )
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: None)
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: None)
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    monkeypatch.setattr(service, "print_result", lambda p, pretty: None)

    service._launchd_stop(_cfg(), pretty=False, quiet=True)

    assert reaped == [{100, 101}]


def test_launchd_restart_snapshots_old_job_and_reaps_after_health(monkeypatch):
    """顺序必须是「bootout 前快照 → reload → 健康检查 → 回收」：快照取早了是空的，
    回收放健康检查前则可能在新实例还没起来时误判/白杀。"""
    order: list = []
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launcher_ready_or_exit", lambda pretty: None)
    monkeypatch.setattr(service, "_server_cmd_or_exit", lambda pretty: ["python"])
    monkeypatch.setattr(
        service, "_launchd_job_pids", lambda: order.append("snapshot") or {100, 101}
    )
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 200)
    monkeypatch.setattr(service, "_generate_launchagent_plist", lambda cmd: None)
    monkeypatch.setattr(
        service,
        "_launchd_reload",
        lambda *a, **k: order.append("reload") or (True, ""),
    )
    monkeypatch.setattr(
        service, "_wait_for_health", lambda *a, **k: order.append("health")
    )
    monkeypatch.setattr(
        service, "_reap_stale_backends", lambda stale: order.append(("reap", stale))
    )
    monkeypatch.setattr(service, "_check_lnp_blocked", lambda pretty: None)
    monkeypatch.setattr(service, "print_result", lambda p, pretty: None)

    service._launchd_restart({"server": {"url": "http://127.0.0.1:1810"}}, pretty=False)

    assert order == ["snapshot", "reload", "health", ("reap", {100, 101})]


def test_launchd_restart_missing_launcher_does_not_touch_running_backend(monkeypatch):
    """restart 是升级脚本/hermes 插件最常调的命令（见 install-hermes.sh step 7），
    同 start：签名启动器缺失时不能先拆掉活着的旧实例再退出——那会把「重启」变成
    「停机且起不来」。"""
    monkeypatch.setattr(
        service, "_launcher_ready_or_exit", lambda pretty: (_ for _ in ()).throw(SystemExit(1))
    )
    reaped: list = []
    monkeypatch.setattr(
        service, "_reap_legacy_supervisord", lambda: reaped.append(1) or []
    )
    cleaned: list = []
    monkeypatch.setattr(
        service, "_cleanup_stale_port_holder", lambda *a, **k: cleaned.append(1)
    )

    with pytest.raises(SystemExit):
        service._launchd_restart({"server": {"url": "http://127.0.0.1:1810"}}, pretty=False)

    assert reaped == []
    assert cleaned == []


def test_plist_is_not_world_readable(monkeypatch, tmp_path):
    """plist 必须 0600：EnvironmentVariables 里是环境快照，含 MILOCO_* 的云端
    API key 与可能带凭证的 HTTPS_PROXY。~/Library/LaunchAgents 与 ~ 默认 755，
    落成 0644 就等于同机其他账号 `plutil -p` 直接读出密钥。"""
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    monkeypatch.setenv("MILOCO_MODEL__OMNI__API_KEY", "sk-secret")
    monkeypatch.setattr(service, "_resolve_timezone", lambda: None)

    service._generate_launchagent_plist(["/opt/py/bin/python", "-m", "miloco.main"])
    plist_path = service._launchagent_plist()
    assert "sk-secret" in plist_path.read_bytes().decode()  # 确实写进去了
    assert oct(plist_path.stat().st_mode & 0o777) == "0o600"

    # 内容没变的幂等分支也要收权限（升级上来的旧 plist 是 0644）
    os.chmod(plist_path, 0o644)
    service._generate_launchagent_plist(["/opt/py/bin/python", "-m", "miloco.main"])
    assert oct(plist_path.stat().st_mode & 0o777) == "0o600"


def test_check_lnp_blocked_window_is_relative_to_log_tail(monkeypatch, tmp_path):
    """LNP 提示的时间窗必须与宿主时钟解耦。

    plist 显式注入 TZ/MILOCO_TIMEZONE，后端日志时间戳按注入时区打，而 CLI 侧
    _extract_log_ts 用 time.mktime 按 CLI 进程本地时区解析。用 `time.time() - 15`
    做窗口，两者不一致时相差整小时数：Errno 65 行会全部落在窗外，提示恰好在最需要
    它的场景里永远不出现。改成相对日志尾部时间戳后，偏移多少都不影响判定。
    """
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    log_file = log_dir / "miloco-backend.log"
    # 模拟"注入时区比宿主快 8 小时"：整段日志的时间戳都偏移了
    shifted = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + 8 * 3600))
    log_file.write_text(
        f"{shifted} - miot.central_hub - ERROR - connect failed: [Errno 65] "
        "No route to host\n"
        f"{shifted} - miot.central_hub - INFO - retrying\n"
    )
    monkeypatch.setattr(service, "_log_dir", lambda: log_dir)
    printed: list = []
    monkeypatch.setattr(service, "print", lambda *a, **k: printed.append(a), raising=False)

    service._check_lnp_blocked(pretty=True)
    out = "\n".join(str(a) for args in printed for a in args)
    assert "LNP" in out, "偏移时区的日志也必须能命中提示"


def test_check_lnp_blocked_ignores_stale_log(monkeypatch, tmp_path):
    """相对窗口不能把陈旧日志当成"刚刚发生"：文件 mtime（真 epoch，抗时区）兜底。"""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    log_file = log_dir / "miloco-backend.log"
    log_file.write_text("2020-01-01 00:00:00 - x - ERROR - [Errno 65] No route\n")
    old = time.time() - 7200
    os.utime(log_file, (old, old))
    monkeypatch.setattr(service, "_log_dir", lambda: log_dir)
    printed: list = []
    monkeypatch.setattr(service, "print", lambda *a, **k: printed.append(a), raising=False)

    service._check_lnp_blocked(pretty=True)
    assert printed == []


def test_logs_follow_uses_capital_F(monkeypatch, tmp_path):
    """`service logs -f` 必须用 tail -F：主日志现在是 rename 式轮转，
    小写 -f 跟随已打开的 fd，轮转后用户盯着的"实时日志"会静默冻结。"""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    latest = log_dir / "miloco-backend.log"
    latest.write_text("x\n")
    monkeypatch.setattr(service, "_log_dir", lambda: log_dir)
    monkeypatch.setattr(service, "_find_latest_log", lambda: latest)
    captured: dict = {}
    monkeypatch.setattr(
        service.os, "execvp", lambda file, args: captured.update(file=file, args=args)
    )

    service.service_logs.callback(lines=50, follow=True, source="auto")
    assert "-F" in captured["args"] and "-f" not in captured["args"]


def _capture_logs(monkeypatch, log_dir):
    """把 _log_dir 指到 tmp，并拦下 os.execvp 拿 tail 收到的参数。"""
    captured: dict = {}
    monkeypatch.setattr(service, "_log_dir", lambda: log_dir)
    monkeypatch.setattr(
        service.os, "execvp", lambda file, args: captured.update(file=file, args=args)
    )
    return captured


def test_logs_falls_back_to_launchd_stdio(monkeypatch, tmp_path, capsys):
    """主日志不存在时兜底到 launchd-stdio.log，并说明换了文件。

    原先只回一句 "no backend log" 再 exit 1，用户连该去哪看都不知道。
    """
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    stdio = log_dir / "launchd-stdio.log"
    stdio.write_text("Traceback (most recent call last):\n")
    captured = _capture_logs(monkeypatch, log_dir)

    service.service_logs.callback(lines=50, follow=False, source="auto")

    assert captured["args"] == ["tail", "-n50", str(stdio)]
    assert "launchd-stdio.log" in capsys.readouterr().err


def test_logs_keeps_backend_log_when_stdio_is_newer(monkeypatch, tmp_path, capsys):
    """兜底日志更新时只提示、不换文件（提示里已带 `--source stdio`，选择权留用户）。"""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    backend = log_dir / "miloco-backend.log"
    backend.write_text("main log\n")
    (log_dir / "launchd-stdio.log").write_text("Traceback\n")
    old = time.time() - 600
    os.utime(backend, (old, old))
    captured = _capture_logs(monkeypatch, log_dir)

    service.service_logs.callback(lines=50, follow=False, source="auto")

    assert captured["args"] == ["tail", "-n50", str(backend)]
    assert "--source stdio" in capsys.readouterr().err


def test_logs_no_hint_when_backend_log_is_fresh(monkeypatch, tmp_path, capsys):
    """正常态不能挂提示：主日志一直在写，stdio 恒更旧（用绝对时间窗会误报）。"""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    backend = log_dir / "miloco-backend.log"
    backend.write_text("main log\n")
    stdio = log_dir / "launchd-stdio.log"
    stdio.write_text("objc[4799]: Class AVFFrameReceiver is implemented in both ...\n")
    old = time.time() - 600
    os.utime(stdio, (old, old))
    captured = _capture_logs(monkeypatch, log_dir)

    service.service_logs.callback(lines=3, follow=False, source="auto")

    assert captured["args"] == ["tail", "-n3", str(backend)]
    assert capsys.readouterr().err == ""


def test_logs_source_stdio_forces_stdio(monkeypatch, tmp_path, capsys):
    """--source stdio 无视主日志直接给兜底日志（提示里指的就是这条命令）。"""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    (log_dir / "miloco-backend.log").write_text("main log\n")
    stdio = log_dir / "launchd-stdio.log"
    stdio.write_text("objc[4799]: ...\n")
    captured = _capture_logs(monkeypatch, log_dir)

    service.service_logs.callback(lines=50, follow=False, source="stdio")

    assert captured["args"][-1] == str(stdio)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("source", "expected"),
    [("backend", "no backend log"), ("stdio", "no launchd stdio log")],
)
def test_logs_explicit_source_missing_exits(
    monkeypatch, tmp_path, capsys, source, expected
):
    """显式指定却拿不到时必须硬失败：静默回落到另一个文件会让 --source 变成谎言。"""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    _capture_logs(monkeypatch, log_dir)

    with pytest.raises(SystemExit) as exc:
        service.service_logs.callback(lines=50, follow=False, source=source)

    assert exc.value.code == 1
    assert expected in capsys.readouterr().err


def test_logs_auto_exits_when_no_log_at_all(monkeypatch, tmp_path, capsys):
    """两个都不存在时保持原有行为（exit 1），别把 auto 变成"永远成功"。"""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    _capture_logs(monkeypatch, log_dir)

    with pytest.raises(SystemExit) as exc:
        service.service_logs.callback(lines=50, follow=False, source="auto")

    assert exc.value.code == 1
    assert "no backend log" in capsys.readouterr().err


def test_launchd_status_includes_stdio_log_file(monkeypatch, tmp_path):
    """钉住 helper 真的接到了 status 上（只测 helper 会漏掉接线），且 log_file 语义未变。"""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    stdio = log_dir / "launchd-stdio.log"
    stdio.write_text("objc[4799]: ...\n")
    monkeypatch.setattr(service, "_log_dir", lambda: log_dir)
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: True)
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 4321)
    monkeypatch.setattr(service, "_process_uptime_seconds", lambda pid: 7)
    printed: list = []
    monkeypatch.setattr(service, "print_result", lambda data, pretty: printed.append(data))

    service._launchd_status({"server": {"url": "http://127.0.0.1:1810"}}, pretty=False)

    assert printed[0]["stdio_log_file"] == str(stdio)
    assert printed[0]["log_file"] is None


def test_stdio_log_field_absent_when_file_missing(monkeypatch, tmp_path):
    """文件不存在时整个键缺席（Linux 上本来就没有这个文件，行为零变化）。"""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    monkeypatch.setattr(service, "_log_dir", lambda: log_dir)

    assert service._stdio_log_field() == {}


def test_stdio_log_field_swallows_unreadable_dir(monkeypatch):
    """目录不可读（EACCES）时 status 不该整个失败 —— 少一个诊断字段而已。"""

    class _Unreadable:
        def exists(self):
            raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(service, "_launchd_stdio_path", lambda: _Unreadable())

    assert service._stdio_log_field() == {}


def test_trim_launchd_stdio_caps_runaway_file(monkeypatch, tmp_path):
    """launchd 兜底 stdio 日志必须有上限。

    没有任何写方轮转它：后端在接管 fd **之前**崩溃（最现实的是手改坏 config.json
    → bootstrap 里 get_settings() 抛 ValidationError）时，KeepAlive 按 launchd 的
    ~10s 节流不停重拉，每次追加一份 traceback ≈ 17MB/天，而崩溃循环检测只在
    start/restart 的健康探测窗口内布防 —— 正是本 PR 引为动机的失控形态换了个文件。
    """
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    stdio = log_dir / "launchd-stdio.log"
    stdio.write_text("".join(f"line-{i}\n" for i in range(140000)))  # > 1MB
    assert stdio.stat().st_size > service._LAUNCHD_STDIO_TRIM_THRESHOLD
    monkeypatch.setattr(service, "_log_dir", lambda: log_dir)

    service._trim_launchd_stdio()

    kept = stdio.read_text().splitlines()
    assert len(kept) == service._LAUNCHD_STDIO_KEEP_LINES
    assert kept[-1] == "line-139999"  # 保留的是**最后** N 行（最新的报错）
    assert oct(stdio.stat().st_mode & 0o777) == "0o600"


def test_trim_launchd_stdio_leaves_small_file_but_tightens_mode(monkeypatch, tmp_path):
    """1MB 以内不折腾内容，但权限照收：这个文件由 launchd 按 umask 建出来通常是
    0644，是本 PR 全部日志产物里唯一没收紧的缺口。"""
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    stdio = log_dir / "launchd-stdio.log"
    stdio.write_text("boot ok\n")
    os.chmod(stdio, 0o644)
    monkeypatch.setattr(service, "_log_dir", lambda: log_dir)

    service._trim_launchd_stdio()

    assert stdio.read_text() == "boot ok\n"  # 内容不动
    assert oct(stdio.stat().st_mode & 0o777) == "0o600"


def test_trim_launchd_stdio_missing_file_is_noop(monkeypatch, tmp_path):
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    monkeypatch.setattr(service, "_log_dir", lambda: log_dir)
    service._trim_launchd_stdio()  # 不抛异常即可
    assert not (log_dir / "launchd-stdio.log").exists()


def test_launchd_reload_trims_stdio_between_bootout_and_bootstrap(monkeypatch):
    """裁剪必须发生在 bootout 之后、bootstrap 之前 —— 那是唯一没人持有该 fd 的窗口。"""
    order: list[str] = []

    def _fake_launchctl(*args):
        order.append(args[0])
        return _cp(0)

    monkeypatch.setattr(service, "_launchctl", _fake_launchctl)
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: False)
    monkeypatch.setattr(
        service, "_trim_launchd_stdio", lambda: order.append("trim")
    )

    ok, err = service._launchd_reload()

    assert ok and err == ""
    assert order == ["bootout", "trim", "bootstrap"]


def test_reload_gives_up_when_job_never_unloads(monkeypatch):
    """job 一直卸不掉时必须直接失败：不 bootstrap、不裁日志、更不能报成功。

    `launchctl print` 对"卸载中"的 job 同样返回 0，所以 `_launchd_is_loaded()` 分不清
    「旧 job 还没卸完」和「新 job 已加载」。超时后继续往下走，重试循环里的竞态兜底
    `if _launchd_is_loaded(): return True` 就会把前者误判成后者 —— 新 plist 从未被
    bootstrap，旧实例随后退出，restart 实际变成 stop，而用户看到的是"启动超时"。
    """
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: True)
    monkeypatch.setattr(service, "_LAUNCHD_BOOTOUT_WAIT_S", 0.1)
    calls: list[tuple] = []

    def _fake_launchctl(*args):
        calls.append(args)
        return _cp(0)

    monkeypatch.setattr(service, "_launchctl", _fake_launchctl)
    trimmed: list[int] = []
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: trimmed.append(1))

    ok, err = service._launchd_reload()

    assert ok is False and "未从 launchd 卸载" in err
    assert trimmed == []  # 别人还持有 fd 时不许截断
    assert not any(c[0] == "bootstrap" for c in calls)  # 不许盲发 bootstrap
    assert [c[0] for c in calls] == ["bootout"]


def test_bootout_wait_covers_launchd_exit_timeout():
    """plist 显式给 ExitTimeOut；CLI 等卸载的预算必须比它长 —— 否则 stop/restart
    会在 launchd 还没决定杀启动器时先放弃等待，把「job 还没卸完」误判成已卸载。
    同时 ExitTimeOut 要覆盖 backend 自己的有界关停（10s 等请求 + 10s perception）。"""
    assert service._LAUNCHD_EXIT_TIMEOUT_S >= 25
    assert service._LAUNCHD_BOOTOUT_WAIT_S > service._LAUNCHD_EXIT_TIMEOUT_S


def _cfg():
    return {"server": {"url": "http://127.0.0.1:1810"}}


def test_stop_waits_for_unload_before_checking_port(monkeypatch, capsys):
    """bootout 后必须等 job 真正卸载,才能查端口残留 —— 否则 backend 优雅退出期间
    早释放了监听 socket,_find_pid_by_port 提前返回 None,会把"job 还没卸完"误判成
    "stopped"(调用方紧接着 start 会撞见旧 job 仍在)。"""
    monkeypatch.setattr(service, "_backend_ready", lambda cfg: True)
    loaded_calls = {"n": 0}

    def _fake_is_loaded():
        loaded_calls["n"] += 1
        # 前两次仍 loaded(模拟卸载中),第三次才真正消失
        return loaded_calls["n"] < 3

    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: None)
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_is_loaded", _fake_is_loaded)
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: None)
    monkeypatch.setattr(service.time, "sleep", lambda s: None)  # 别真等 0.3s

    service._launchd_stop(_cfg(), pretty=False)

    # 必须真的轮询到 job 消失(第 3 次调用返回 False)才继续,不能只查一次就放弃等待
    assert loaded_calls["n"] >= 3


def test_stop_gives_up_waiting_but_still_falls_back_to_port_cleanup(monkeypatch):
    """job 一直卸不掉也不能卡死或跳过残留清理:超时后继续走端口兜底(与 reload 的
    "直接失败"不同 —— stop 没有后续 bootstrap 步骤需要"卸载完成"这个前提)。"""
    monkeypatch.setattr(service, "_backend_ready", lambda cfg: True)
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: True)  # 永不消失
    monkeypatch.setattr(service, "_LAUNCHD_BOOTOUT_WAIT_S", 0.05)
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: None)

    port_checked: list[bool] = []

    def _fake_find_pid_by_port(url):
        port_checked.append(True)
        return None

    monkeypatch.setattr(service, "_find_pid_by_port", _fake_find_pid_by_port)

    service._launchd_stop(_cfg(), pretty=False)  # 不应抛异常 / 不应无限等待

    assert port_checked  # 超时后仍然走到了端口兜底清理


def test_stop_skips_trim_when_job_never_unloads(monkeypatch):
    """job 超时仍未卸载时,launchd 可能仍持着 launchd-stdio.log 的 fd,不能裁剪
    (_trim_launchd_stdio 自己的前置条件是"没人持有该 fd"),否则会留一段 NUL 空洞。"""
    monkeypatch.setattr(service, "_backend_ready", lambda cfg: True)
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: None)
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: True)  # 永不消失
    monkeypatch.setattr(service, "_LAUNCHD_BOOTOUT_WAIT_S", 0.05)
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    trimmed: list[int] = []
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: trimmed.append(1))

    service._launchd_stop(_cfg(), pretty=False)

    assert trimmed == []


def test_stop_trims_when_job_unloads_in_time(monkeypatch):
    """job 正常卸载完的路径必须仍然裁剪 —— 前一条测试只钉住"超时不裁"这一半。"""
    monkeypatch.setattr(service, "_backend_ready", lambda cfg: True)
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: None)
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: False)  # 已卸载
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    trimmed: list[int] = []
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: trimmed.append(1))

    service._launchd_stop(_cfg(), pretty=False)

    assert trimmed == [1]


def test_cleanup_stale_port_holder_uses_30s_grace_by_default(monkeypatch):
    """start/restart 共用的端口清理必须跟 stop 同一个 30s grace,不能停在
    _terminate 的默认 6s —— 后端自身关停序列里单是 perception stop_engine 一步
    就有 10s 预算,6s 必然中途 SIGKILL,留半截清理并丢掉最后一段 trace。"""
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: 4321)
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: True)
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)

    calls: list[tuple] = []
    monkeypatch.setattr(
        service, "_terminate", lambda pid, grace=6.0: calls.append((pid, grace))
    )

    service._cleanup_stale_port_holder(_cfg(), pretty=False)

    assert calls == [(4321, service._MILOCO_STOP_GRACE_S)]
    assert service._MILOCO_STOP_GRACE_S >= 30.0


def test_launchd_stop_reuses_same_grace_constant_as_cleanup(monkeypatch):
    """_launchd_stop 和 _cleanup_stale_port_holder 必须共用同一个 grace 常量,
    不能各写一份字面量(否则将来改一处会漏改另一处,重新制造这次修的不对称问题)。"""
    monkeypatch.setattr(service, "_backend_ready", lambda cfg: True)
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: False)
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: None)
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: 4321)
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: True)

    calls: list[tuple] = []
    monkeypatch.setattr(
        service, "_terminate", lambda pid, grace=6.0: calls.append((pid, grace))
    )

    service._launchd_stop(_cfg(), pretty=False)

    assert calls == [(4321, service._MILOCO_STOP_GRACE_S)]


def test_install_script_launchd_label_matches_service():
    """install.py 的卸载路径必须用同一个 label，才能 bootout 掉并删掉 plist。

    install.py 跑在 miloco-cli 装好之前，跨包 import 不现实，这份副本只能靠断言
    钉住。漂移的后果是卸载后 plist 留着 —— 它 RunAtLoad=true，之后每次登录 launchd
    都会去 spawn 一个已被删掉的 miloco.app。
    """
    import re
    from pathlib import Path

    install_py = Path(__file__).resolve().parents[2] / "scripts" / "install.py"
    m = re.search(
        r'^    LAUNCHD_LABEL = "([^"]+)"', install_py.read_text(encoding="utf-8"), re.M
    )
    assert m, "scripts/install.py 里找不到 LAUNCHD_LABEL"
    assert m.group(1) == service._LAUNCHD_LABEL


# ─── stop 的等待预算按「就绪」分档（宿主给 stop 的预算只有 5s）────────────────


def test_backend_ready_false_when_health_unreachable():
    """端口没人听 → 未就绪。不能抛异常，也不能在那里耗满超时。"""
    assert service._backend_ready({"server": {"url": "http://127.0.0.1:1"}}) is False


def test_backend_ready_true_on_200(monkeypatch):
    import httpx

    monkeypatch.setattr(
        httpx, "get", lambda *a, **k: type("_R", (), {"status_code": 200})()
    )
    assert service._backend_ready(_cfg()) is True


def test_launchd_stop_not_ready_escalates_to_sigkill(monkeypatch):
    """未就绪（正在启动/已坏）时不许等它初始化完：到点 SIGKILL 掉 job 的进程，且整段
    收尾共享 _STOP_BUDGET_S（端口兜底的 grace 只能花剩余部分）。

    实测「掐断在飞的 restart 之后立刻 stop」原来是 5.28s —— 正好压过宿主的 5s stop
    预算，超时算服务失败并连累同批其它插件（device-pair-notifier 一起超时）。
    本例端口是「已绑定但 /health 不通」那一档（忙/卡），保留观察窗口后再杀。
    """
    monkeypatch.setattr(service, "_backend_ready", lambda cfg: False)
    monkeypatch.setattr(service, "_STOP_BUDGET_S", 0.05)
    monkeypatch.setattr(service.time, "sleep", lambda *_: None)
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 111)
    monkeypatch.setattr(service, "_find_miloco_backend_pids", lambda: [111, 333])
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: 222)
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: True)
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: True)  # 永不消失
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: None)

    killed: list[int] = []
    monkeypatch.setattr(service, "_kill_now", lambda pid: killed.append(pid))
    graces: list[float] = []
    monkeypatch.setattr(
        service, "_terminate", lambda pid, grace=6.0: graces.append(grace)
    )

    service._launchd_stop(_cfg(), pretty=False)

    # 全扫到的 launcher(111) + python(333)，加端口(222) 兜底，去重后逐个 SIGKILL
    assert killed == [111, 333, 222]
    # 端口兜底只花总预算的剩余部分，不能另起一份 grace
    assert len(graces) == 1 and 0.0 <= graces[0] <= service._STOP_BUDGET_S


def test_launchd_stop_not_ready_unbound_port_kills_without_waiting(monkeypatch):
    """(i) 端口还没监听 = 已证它还没进 serve 阶段（uvicorn 先跑完 lifespan 再 bind），
    没有可收的尾 —— 不许先把预算浪费在等它，必须直接 SIGKILL（实测那一等就是 2.26s，
    而杀完 0.05s 就卸载）。"""
    monkeypatch.setattr(service, "_backend_ready", lambda cfg: False)
    monkeypatch.setattr(service, "_STOP_BUDGET_S", 0.05)
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 111)
    monkeypatch.setattr(service, "_find_miloco_backend_pids", lambda: [111, 333])
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: None)  # 端口未绑定
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: True)  # 永不消失
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: None)

    events: list[str] = []
    monkeypatch.setattr(service.time, "sleep", lambda *_: events.append("sleep"))
    monkeypatch.setattr(
        service, "_kill_now", lambda pid: events.append(f"kill {pid}")
    )
    monkeypatch.setattr(service, "_terminate", lambda pid, grace=6.0: None)

    service._launchd_stop(_cfg(), pretty=False)

    # 关键断言：第一个动作就是杀，中间不许有 sleep（即没有"等它优雅退出"那一段）
    assert events[0] == "kill 111"
    assert "kill 333" in events


def test_launchd_stop_ready_keeps_grace_and_never_sigkills(monkeypatch):
    """就绪的后端完全不受影响：预算与 grace 保持原值、也不许 SIGKILL —— 它的关停
    序列可能真的花十几秒（见 _MILOCO_STOP_GRACE_S），压成 2s 会丢半截清理和最后
    一段 trace。"""
    monkeypatch.setattr(service, "_backend_ready", lambda cfg: True)
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: 111)
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: 222)
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: True)
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: True)
    monkeypatch.setattr(service, "_LAUNCHD_BOOTOUT_WAIT_S", 0.05)
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: None)

    killed: list[int] = []
    monkeypatch.setattr(service, "_kill_now", lambda pid: killed.append(pid))
    graces: list[float] = []
    monkeypatch.setattr(
        service, "_terminate", lambda pid, grace=6.0: graces.append(grace)
    )

    service._launchd_stop(_cfg(), pretty=False)

    assert killed == []
    assert graces == [service._MILOCO_STOP_GRACE_S]


@pytest.mark.skipif(sys.platform != "linux", reason="僵尸判定读 /proc，只有 Linux 有")
def test_is_running_treats_zombie_as_dead():
    """僵尸 kill(pid,0) 也成功，但必须判为已死 —— 否则不收尸的环境（容器里 PID 1
    是 sleep infinity、docker run 不带 init）会让 _terminate 白等满 grace，实测把
    stop 拖到 40s。"""
    pid = os.fork()
    if pid == 0:
        os._exit(0)  # 子进程立刻退出；父进程不 wait → 变僵尸
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                with open(f"/proc/{pid}/stat", "rb") as f:
                    if f.read().rsplit(b")", 1)[-1].split(None, 1)[0] == b"Z":
                        break
            except OSError:
                pass
            time.sleep(0.02)
        assert service._is_running(pid) is False
    finally:
        os.waitpid(pid, 0)



def test_kill_miloco_backends_never_kills_foreign_port_holder(monkeypatch):
    """端口反查 / fallback 来的 PID 必须先证明属于 miloco 才允许 SIGKILL —— 用户其它
    服务（比如 dev server）占用了 miloco 的端口时，绝不能把它误杀；本文件对「按端口
    收尾」的这道验证在 _cleanup_stale_port_holder / _launchd_stop 都钉着，升级路径
    同样不能例外。"""
    monkeypatch.setattr(service, "_find_miloco_backend_pids", lambda: [111])
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: 999)  # 别人的服务
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: pid == 111)
    killed: list[int] = []
    monkeypatch.setattr(service, "_kill_now", lambda pid: killed.append(pid))

    service._kill_miloco_backends("http://127.0.0.1:1810", 999)

    assert killed == [111]

    # 反向:能证明是 miloco 的端口占用者/fallback 仍然要杀
    killed.clear()
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: True)
    service._kill_miloco_backends("http://127.0.0.1:1810", 999)

    assert sorted(killed) == [111, 999]


def test_miloco_backend_predicate_requires_word_boundary():
    """枚举扫描与单 PID 验证必须用同一个词边界谓词：substring 会命中
    ``python -m miloco.main_v2`` 这类无关进程，而这个谓词的输出直通 SIGKILL。"""
    assert service._MILOCO_BACKEND_RE.search("/x/python -m miloco.main")
    assert not service._MILOCO_BACKEND_RE.search("/x/python -m miloco.main_v2")
    assert not service._MILOCO_BACKEND_RE.search("vim miloco/main.py")


def test_launchd_stop_budget_anchored_before_probe(monkeypatch):
    """未就绪预算必须从函数入口起算：探活(≤1s)/查 job PID/扫描/bootout 都要折进去。
    锚在它们之后，这段开销就骑在预算之上 —— 未就绪最坏端到端成了 5s，正好贴住调用方
    的硬失败线（那条档恰好是探活必然吃满 1s 的「端口已绑但 /health 不通」）。"""
    monkeypatch.setattr(service, "_STOP_BUDGET_S", 0.05)

    def _slow_probe(cfg):
        time.sleep(0.03)  # 假装探活阻塞
        return False

    monkeypatch.setattr(service, "_backend_ready", _slow_probe)
    monkeypatch.setattr(service, "_launchd_backend_pid", lambda: None)
    monkeypatch.setattr(service, "_find_miloco_backend_pids", lambda: [])
    monkeypatch.setattr(service, "_find_pid_by_port", lambda url: 222)
    monkeypatch.setattr(service, "_is_miloco_backend_proc", lambda pid: True)
    monkeypatch.setattr(service, "_reap_legacy_supervisord", lambda: [])
    monkeypatch.setattr(service, "_launchd_is_loaded", lambda: True)
    monkeypatch.setattr(service, "_launchctl", lambda *a: _cp(0))
    monkeypatch.setattr(service, "_is_port_in_use", lambda url: False)
    monkeypatch.setattr(service, "_trim_launchd_stdio", lambda: None)
    monkeypatch.setattr(service, "_kill_now", lambda pid: None)
    monkeypatch.setattr(service, "_terminate", lambda pid, grace=6.0: None)

    seen: list[float] = []

    def _fake_wait(deadline: float) -> bool:
        seen.append(deadline)
        return True

    monkeypatch.setattr(service, "_wait_launchd_unload", _fake_wait)

    t_start = time.time()
    service._launchd_stop(_cfg(), pretty=False)

    assert seen, "未就绪 + 端口已绑必须走「等卸载」"
    # 锚点在入口：deadline 距调用开始不超过预算（+容差），说明探活的 0.03s 已折进去
    assert seen[0] - t_start <= service._STOP_BUDGET_S + 0.01, seen[0] - t_start

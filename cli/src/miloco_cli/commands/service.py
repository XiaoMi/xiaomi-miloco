"""service 命令组：start / stop / restart / status / logs"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import click

from miloco_cli.config import miloco_home, read_runtime_env
from miloco_cli.output import print_result

_PROGRAM_NAME = "miloco-backend"
_SERVER_MODULE = "miloco.main"


# 路径相关常量延迟到调用时解析：``miloco_home()``
def _log_dir() -> Path:
    return miloco_home() / "log"


def _supervisor_conf() -> Path:
    return miloco_home() / "supervisord.conf"


def _supervisor_pid_file() -> Path:
    return miloco_home() / "supervisord.pid"


def _supervisor_sock() -> Path:
    return miloco_home() / "supervisor.sock"


def _supervisor_log() -> Path:
    return _log_dir() / "supervisord.log"


# ─── 进程 / 端口辅助 ─────────────────────────────────────────────────────────


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    # 僵尸进程 kill(pid,0) 也成功，但它已经死了。不收尸的环境（容器里 PID 1 是
    # `sleep infinity`、docker run 不带 init）会让 supervisord 长期以僵尸形态「活着」，
    # _terminate 白等满 grace 才升级 SIGKILL —— 实测把 stop 拖到 40s。
    # 只有 Linux 有 /proc；读不到就按老口径当作活着。
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            # comm 字段可能含空格与括号，故从最后一个 ')' 之后取 state
            state = f.read().rsplit(b")", 1)[-1].split(None, 1)[0]
        return state != b"Z"
    except (OSError, IndexError):
        return True


def _kill_now(pid: int) -> None:
    """SIGKILL，不给优雅余地：只用于已判定「没有可收的尾」的进程。"""
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # 进程已经没了 = 目的已达成
    except PermissionError:
        # 不是本用户/本实例的进程。调用方已按 uid 过滤，这里只是防御：
        # 清理是 best-effort，不该让一个无权处理的 PID 中断整段流程。
        pass


def _is_port_in_use(base_url: str) -> bool:
    parsed = urlparse(base_url)
    host = parsed.hostname or "localhost"
    port = parsed.port
    if port is None:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex((host, port)) == 0


def _find_pid_by_port(base_url: str) -> int | None:
    """通过端口反查监听进程的 PID。优先 lsof（macOS/Linux 通用），lsof 缺失时回退 ss（Linux）。"""
    parsed = urlparse(base_url)
    port = parsed.port
    if port is None:
        return None
    try:
        result = subprocess.run(
            ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except FileNotFoundError:
        # 部分精简 Linux 无 lsof，回退 ss（iproute2，多数发行版自带）
        return _find_pid_by_port_ss(port)
    except Exception:
        return None
    pids = [int(x) for x in result.stdout.split() if x.isdigit()]
    return pids[0] if pids else None


def _has_port_lookup_tool() -> bool:
    """系统是否具备按端口反查进程的工具（lsof 或 ss）。"""
    return bool(shutil.which("lsof") or shutil.which("ss"))


def _find_pid_by_port_ss(port: int) -> int | None:
    """lsof 不可用时的回退：用 ss 反查监听端口的 PID（Linux）。"""
    import re

    try:
        result = subprocess.run(
            ["ss", "-tlnp", f"sport = :{port}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return None
    m = re.search(r"pid=(\d+)", result.stdout)
    return int(m.group(1)) if m else None


# miloco 后端的命令行特征。**必须词边界**：token 级匹配 ``-m`` + ``miloco.main``
# 才能避免命中 vim / grep miloco.main.py，也避免 ``python -m miloco.main_v2`` 这种
# 词字符续接的无关进程 —— 这个谓词的输出直通 SIGKILL，宽一个字就是误杀。
_MILOCO_BACKEND_RE = re.compile(r"-m\s+miloco\.main\b")


def _scan_ps_entries() -> list[tuple[int, int, int, str]]:
    """扫一遍进程表，返回 ``(pid, ppid, uid, command)``。

    ``-ww``：macOS 的 BSD ps 在 stdout 不是 tty（``capture_output=True`` 就是管道）
    时把 command 截断到 80 列，只有 ``-ww`` 解除 —— 而本项目默认安装路径下
    ``/Users/<name>/.../miloco/bin/python -m miloco.main`` 约 77~85 列，用户名稍长
    就把特征截掉、谓词恒 False（方向仍安全：只会漏杀，不会误杀）。
    """
    try:
        result = subprocess.run(
            ["ps", "-ww", "-axo", "pid=,ppid=,uid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return []
    entries: list[tuple[int, int, int, str]] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue  # 表头 / 异常输出
        try:
            entries.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3]))
        except ValueError:
            # 前 N 列不是数字(表头 / 被信号打断的半行):跳过这一行,继续扫。
            continue
    return entries


def _scan_ps(match) -> list[int]:
    """按命令行谓词扫一遍进程表，返回**本用户**命中的 PID。

    只返回同 uid 的进程：本 CLI 只能给同 uid 进程发信号，别的用户的同名
    进程也不归本实例管（另一个用户的独立部署）。
    """
    uid = os.getuid()
    return [
        pid
        for pid, _ppid, entry_uid, cmd in _scan_ps_entries()
        if entry_uid == uid and match(cmd)
    ]


def _find_supervisord_pids() -> list[int]:
    """枚举所有加载本项目 supervisord.conf 的守护进程 PID（socket 失联也能找到）。"""
    conf = str(_supervisor_conf())
    return _scan_ps(lambda cmd: "supervisord" in cmd and conf in cmd)


def _terminate(pid: int, grace: float = 6.0) -> None:
    """SIGTERM 优雅退出，超时未退则 SIGKILL。"""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        # 同 _kill_now：无权处理的进程不归本实例，跳过而不是让 start/restart
        # 在「新实例已健康」之后以 traceback 失败。
        return
    deadline = time.time() + grace
    while time.time() < deadline:
        time.sleep(0.2)
        if not _is_running(pid):
            return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # 进程已经没了 = 目的已达成
    except PermissionError:
        pass  # 同上:无权处理,跳过


def _process_uptime_seconds(pid: int) -> int | None:
    """进程已运行秒数（跨平台：ps -o etimes=）。"""
    try:
        result = subprocess.run(
            ["ps", "-o", "etimes=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return None
    s = result.stdout.strip()
    return int(s) if s.isdigit() else None


# ─── server 启动命令解析 ─────────────────────────────────────────────────────


def _server_cmd_or_exit(pretty: bool) -> list[str]:
    """根据 ``server.python_bin`` 构造启动命令；非法则退出。"""
    from miloco_cli.config import get_value

    try:
        python_bin = get_value("server.python_bin")
    except KeyError:
        python_bin = ""

    if not python_bin:
        print_result(
            {
                "error": "server.python_bin 未配置",
                "hint": "配置方法: miloco-cli config set server.python_bin /path/to/python",
            },
            pretty,
        )
        sys.exit(1)

    p = Path(str(python_bin))
    if not p.exists() or not os.access(p, os.X_OK):
        print_result(
            {
                "error": f"server.python_bin 指向的解释器不可执行: {python_bin}",
                "hint": "通过 miloco-cli config set server.python_bin <path> 更新",
            },
            pretty,
        )
        sys.exit(1)

    return [str(p), "-m", _SERVER_MODULE]


# ─── supervisor 辅助 ─────────────────────────────────────────────────────────


def _parse_uptime_seconds(uptime_str: str) -> int | None:
    """'0:01:23' or '2 days, 0:01:23' → seconds"""
    try:
        days = 0
        if " days, " in uptime_str:
            day_part, uptime_str = uptime_str.split(" days, ")
            days = int(day_part)
        elif " day, " in uptime_str:
            day_part, uptime_str = uptime_str.split(" day, ")
            days = int(day_part)
        h, m, s = uptime_str.split(":")
        return days * 86400 + int(h) * 3600 + int(m) * 60 + int(s)
    except Exception:
        return None


def _find_latest_log() -> Path | None:
    """查找 backend 日志文件(固定名 miloco-backend.log,轮转的 .1….20)。

    轮转归属按平台不同但布局一致(10MB × 20):macOS(launchd) 由 backend 自管
    (utils/log_rotation.py);Linux(supervisord) 仍由 supervisord 做,backend 侧被
    ``MILOCO_SUPERVISED=1`` 显式关掉 —— 改动这两处任一都会让 Linux 变成「两边都不轮转」。

    历史上 daemon 模式用过 per-boot 时间戳名 ``miloco-backend_<ts>.log``;该形态自
    launchd 迁移起不再产生,仅为从旧版升级上来、目录里还留着旧文件的机器保留 fallback。
    """
    log_dir = _log_dir()
    if not log_dir.exists():
        return None
    supervised = log_dir / "miloco-backend.log"
    if supervised.exists():
        return supervised
    # 升级残留:旧版按 boot 时间戳命名的日志,新版不再产生
    candidates = sorted(log_dir.glob("miloco-backend_*.log"))
    return candidates[-1] if candidates else None


def _find_latest_log_str() -> str | None:
    log = _find_latest_log()
    return str(log) if log else None


def _resolve_timezone() -> str | None:
    """部署时区 IANA 名,注入进程管理器的环境让 backend 子进程继承。

    Linux 走 supervisord 的 ``environment=``；macOS 走 LaunchAgent plist 的
    ``EnvironmentVariables``（见 ``_generate_launchagent_plist``,同时写 ``TZ``
    与 ``MILOCO_TIMEZONE``）。

    委托共享 ``deploy_tz.explicit_timezone_name()``（CLI 侧时区解析唯一真源,与
    time_compute / backend ``deploy_timezone()`` / 插件 ``deployTimezone()`` 同序）:
    ``MILOCO_TIMEZONE`` env > ``config.json`` 的 ``timezone``。两者都拿不到（或名字
    非法——比旧实现多一道 IANA 校验,非法名 warning 后不注入）→ 返回 None,
    不强塞 Asia/Shanghai:让子进程继承宿主 TZ、backend 自身再走系统反查兜底,避免把
    未配置部署错标成中国时区。

    注入 ``TZ`` 是防御纵深:除 ``MILOCO_TIMEZONE`` 让 pydantic ``settings.timezone`` 生效外,
    ``TZ`` 还统一 backend 里一切"裸" naive datetime(``datetime.now()`` / ``fromtimestamp``,
    含尚未逐个改造到 ``deploy_timezone()`` 的调用点)的 OS 级时区。
    """
    from miloco_cli.deploy_tz import explicit_timezone_name

    return explicit_timezone_name()


def _read_runtime_env() -> dict[str, str]:
    """读取用户级 runtime 环境，供 supervisord 继承。"""
    return read_runtime_env()


def _ensure_miloco_home_in_env() -> None:
    """确保从 runtime 指针文件设置 ``os.environ['MILOCO_HOME']``。

    优先级：
      1. ``os.environ`` 已有 ``MILOCO_HOME``，直接使用；
      2. 否则从 ``~/.config/miloco/default.env`` 注入；
      3. 都没有时使用 ``miloco_home()`` 的当前 fallback，保持原行为。

    本函数不修改 ``miloco_home()`` 或 ``.env``，只确保当前进程环境已有值。
    """
    if os.environ.get("MILOCO_HOME"):
        return
    runtime_env = _read_runtime_env()
    if "MILOCO_HOME" in runtime_env:
        os.environ["MILOCO_HOME"] = runtime_env["MILOCO_HOME"]
        return
    # 最后使用 miloco_home() 的结果，保持原有 fallback 行为。
    os.environ["MILOCO_HOME"] = str(miloco_home())


_SUPERVISOR_INLINE_COMMENT_RE = re.compile(r"\s[#;]")


def _escape_supervisor_env_value(value: str) -> str:
    """转义 supervisord 带引号的 ``environment=`` 配置值。"""
    if "\n" in value or "\r" in value:
        raise click.ClickException(
            "runtime env 的值不能包含换行符，请修正 ~/.config/miloco/default.env"
        )
    if "'" in value and '"' in value:
        raise click.ClickException(
            "runtime env 的值不能同时包含单引号和双引号，"
            "请改用 shell 环境变量传递"
        )
    if _SUPERVISOR_INLINE_COMMENT_RE.search(value):
        raise click.ClickException(
            "runtime env 的值不能在空白字符后包含 # 或 ;"
            "（supervisord 会将其视为内联注释并截断 environment 配置），"
            "请改用 shell 环境变量传递"
        )
    # supervisord 先做配置插值，再用 shlex 解析 environment。字面 '%' 需
    # 加倍；单引号内的反斜杠不会被 shlex 处理，因此值含反斜杠或双引号时
    # 优先走单引号路径。无法安全表达的单双引号组合在上面明确拒绝。
    return value.replace("%", "%%")


def _supervisor_env_item(key: str, value: str) -> str:
    escaped = _escape_supervisor_env_value(value)
    if "'" not in value and ("\"" in value or "\\" in value):
        return f"{key}='{escaped}'"
    # 双引号路径中 shlex 会解释反斜杠，必须加倍才能保留原值。
    escaped_backslashes = escaped.replace("\\", "\\\\")
    return f'{key}="{escaped_backslashes}"'


def _generate_supervisor_conf(server_cmd: str) -> None:
    log_dir = _log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    sup_conf_path = _supervisor_conf()
    tz = _resolve_timezone()
    # 解析到时区才追加 TZ + MILOCO_TIMEZONE；否则不塞,交给子进程继承宿主 + backend 兜底。
    tz_env = (
        f",{_supervisor_env_item('TZ', tz)},"
        f'{_supervisor_env_item("MILOCO_TIMEZONE", tz)}'
        if tz
        else ""
    )

    # 1. 先确保 os.environ['MILOCO_HOME'] 有值（runtime pointer / fallback）
    _ensure_miloco_home_in_env()

    # 2. 从用户级 runtime env 读所有 env，序列化进 supervisord.conf::environment=
    #    backend 启动不依赖 user shell rc。
    runtime_env = _read_runtime_env()
    # MILOCO_HOME 强制用 os.environ 此刻的值（最权威）
    runtime_env["MILOCO_HOME"] = os.environ["MILOCO_HOME"]
    runtime_env_items = ",".join(
        _supervisor_env_item(key, value) for key, value in runtime_env.items()
    )

    conf = f"""\
[supervisord]
logfile={_supervisor_log()}
logfile_maxbytes=10MB
logfile_backups=2
pidfile={_supervisor_pid_file()}
nodaemon=false
silent=true

[unix_http_server]
file={_supervisor_sock()}

[supervisorctl]
serverurl=unix://{_supervisor_sock()}

[rpcinterface:supervisor]
supervisor.rpcinterface_factory = supervisor.rpcinterface:make_main_rpcinterface

[program:{_PROGRAM_NAME}]
command={server_cmd}
autorestart=true
startretries=3
startsecs=5
stopwaitsecs=30
redirect_stderr=true
stdout_logfile={log_dir}/miloco-backend.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=20
environment=MILOCO_SUPERVISED="1",{runtime_env_items}{tz_env}
"""
    if sup_conf_path.exists() and sup_conf_path.read_text() == conf:
        return
    sup_conf_path.write_text(conf)


def _supervisord_is_running() -> bool:
    if not _supervisor_sock().exists() or not _supervisor_conf().exists():
        return False
    result = _supervisorctl("pid")
    return result.returncode == 0 and result.stdout.strip().isdigit()


def _supervisorctl(*args: str, timeout: float = 8.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["supervisorctl", "-c", str(_supervisor_conf()), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args, returncode=1, stdout="", stderr="timeout"
        )


def _read_proc_env_linux(pid: int) -> dict[str, str] | None:
    """Linux: /proc/<pid>/environ（NUL 分隔）。读不到返回 None。"""
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    env: dict[str, str] = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode("utf-8", "surrogateescape")] = value.decode(
                "utf-8", "surrogateescape"
            )
    return env


def _read_ps_env_macos(pid: int) -> str | None:
    """macOS: ps eww 的原始输出（命令行 + 环境）。读不到返回 None。"""
    try:
        out = subprocess.run(
            ["ps", "eww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return None
    return out.stdout


def _ps_env_matches_home(raw: str, expected: str) -> bool:
    """ps eww 输出里是否有精确的 ``MILOCO_HOME=<expected>``。

    环境项以空白分隔，home 路径本身可能含空格，所以不能先切出
    ``MILOCO_HOME=\\S+`` 再比：用「精确值 + 下一个 KEY= / 结尾」做边界匹配。
    """
    pattern = (
        re.escape(f"MILOCO_HOME={expected}")
        + r"(?=(?:\s+[A-Za-z_][A-Za-z0-9_]*=)|\s*$)"
    )
    return re.search(pattern, raw, re.MULTILINE) is not None


def _same_miloco_home(pid: int) -> bool:
    """进程的 MILOCO_HOME 是否就是本 CLI 管的那个 home。

    读不到环境时返回 False（无法证明 → 不杀）：误杀另一套实例的代价远大于漏收。
    Linux 读 /proc/<pid>/environ；macOS 没有 /proc，退回 ps eww（见
    _ps_env_matches_home，支持 home 路径含空格）。
    """
    expected = str(miloco_home())
    if sys.platform.startswith("linux"):
        env = _read_proc_env_linux(pid)
        return env is not None and env.get("MILOCO_HOME") == expected
    raw = _read_ps_env_macos(pid)
    return bool(raw) and _ps_env_matches_home(raw, expected)


def _miloco_backend_entries() -> list[tuple[int, int, str]]:
    """能证明属于**本实例**的 miloco backend 条目（launcher + python 子进程）。

    三个条件缺一不可：同 uid（本 CLI 只能管本用户）、命令行匹配
    ``-m miloco.main``、进程环境里的 MILOCO_HOME 等于当前 home。同机另一套
    miloco（不同 home / 端口）因此不会被当成残留。
    """
    uid = os.getuid()
    return [
        (pid, ppid, cmd)
        for pid, ppid, entry_uid, cmd in _scan_ps_entries()
        if entry_uid == uid
        and _MILOCO_BACKEND_RE.search(cmd)
        and _same_miloco_home(pid)
    ]


def _find_miloco_backend_pids() -> list[int]:
    """枚举属于**本实例**的后端进程（launcher stub 与它的 python 子进程都算）。

    只给 stop 的升级路径用：SIGKILL 打在 job 主进程(launcher)上时，真正干活的 python
    子进程不会跟着死，会变成 ppid=1 的孤儿继续初始化 —— 实测多活十几秒，且初始化完
    还会去 bind 端口。按「可证明属于本实例」全扫一遍才收得干净；同机另一套
    miloco（不同 MILOCO_HOME）不碰。
    """
    return [pid for pid, _ppid, _cmd in _miloco_backend_entries()]


def _kill_miloco_backends(url: str, fallback_pid: int | None) -> None:
    """SIGKILL 掉属于**本实例**的后端进程（按进程名扫 + 端口/fallback 兜底）。

    为什么要全扫：只杀 launcher/job 主进程的话，它的 python 子进程不会跟着死，会成
    ppid=1 的孤儿继续初始化、最后去 bind 端口 —— 等于"报了 stopped 后端又起来"。

    ``_find_miloco_backend_pids`` 的结果是命令行 + uid + MILOCO_HOME 三重匹配出来的、
    天然可证明；端口反查与 fallback 两个来源**可能是用户其它服务**（比如它占用了
    miloco 的端口），所以必须过一遍 ``_is_miloco_backend_proc``（uid + 命令行）才
    允许 SIGKILL —— 与 ``_cleanup_stale_port_holder`` / ``_launchd_stop`` 的端口兜底
    同一道验证。端口本身就是本 home 配置的，故不需要再比 MILOCO_HOME。
    """
    proven = _find_miloco_backend_pids()
    extra = [pid for pid in (_find_pid_by_port(url), fallback_pid) if pid]
    for pid in dict.fromkeys([*proven, *extra]):
        if pid in proven or _is_miloco_backend_proc(pid):
            _kill_now(pid)


def _get_backend_pid_from_supervisor() -> int | None:
    """从 supervisorctl status 输出中解析 backend 的 PID。"""
    result = _supervisorctl("status", _PROGRAM_NAME)
    # 格式: "miloco-backend   RUNNING   pid 12345, uptime 0:01:23"
    line = result.stdout.strip()
    if "RUNNING" not in line:
        return None
    import re

    m = re.search(r"pid\s+(\d+)", line)
    return int(m.group(1)) if m else None


def _resolve_backend_pid(cfg: dict, timeout: float = 8.0) -> int | None:
    """取 backend PID：轮询 supervisor 至 RUNNING（避开 startsecs 窗口），兜底按端口反查。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        pid = _get_backend_pid_from_supervisor()
        if pid:
            return pid
        time.sleep(0.3)
    return _find_pid_by_port(cfg["server"]["url"])


def _wait_for_health(
    cfg: dict, pretty: bool, fatal_check: Callable[[], bool] | None = None
) -> None:
    """轮询 /health，超时 30 秒。``fatal_check`` 返回 True 时判定启动失败提前退出
    （supervisord 传 FATAL 检测；launchd 传 crashloop 检测，见
    ``_launchd_crashloop_check``）。"""
    import httpx

    health_url = cfg["server"]["url"].rstrip("/") + "/health"
    deadline = time.time() + 30
    while time.time() < deadline:
        if fatal_check and fatal_check():
            print_result({"error": "process failed to start, check logs"}, pretty)
            sys.exit(1)
        try:
            if httpx.get(health_url, timeout=2, verify=False).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.5)
    print_result(
        {"error": "service did not become ready within 30s, check logs"}, pretty
    )
    sys.exit(1)


def _supervisor_fatal() -> bool:
    return "FATAL" in _supervisorctl("status", _PROGRAM_NAME).stdout


def _backend_ready(cfg: dict) -> bool:
    """一次性探 /health，只用来挑 stop 的等待预算，不参与成败判定。

    就绪的后端关停序列可能真的花十几秒（感知管线/中枢连接/在途请求，见
    ``_MILOCO_STOP_GRACE_S``），未就绪的（正在启动 / 已坏）没有可收的尾，改用
    ``_STOP_BUDGET_S`` 换速度 —— 宿主的 stop 预算只有 5s（openclaw 的
    PLUGIN_SERVICE_REPLACEMENT_STOP_TIMEOUT_MS）。
    """
    import httpx

    # 本地 backend 是 http（main.py 起 uvicorn 不带任何 ssl 参数），httpx 对 http 不做
    # 证书校验，所以不传 verify —— 照抄别处的 verify=False 对 http 毫无作用，还会白白
    # 挂一条 CodeQL request-without-cert-validation（局部回环上的误报）。
    try:
        url = cfg["server"]["url"].rstrip("/") + "/health"
        return httpx.get(url, timeout=1).status_code == 200
    except Exception:
        return False


# ─── launchd (macOS) ─────────────────────────────────────────────────────────
#
# macOS 上以用户态(euid 501)跑的后端直连 LAN 网关会被 Local Network Privacy(LNP)
# 拦。绕过它的正道:让 python 作为"有独立签名身份的 app"的子进程运行,LNP 把子进程的
# 本地网络访问归属到该 app、授权一次即通。故 darwin 不用 supervisord(双 fork 会丢 gui
# 会话归属),改用 launchd:
#   launchd(gui/uid) → miloco.app 签名启动器 → python -m miloco.main(子进程)
# 启动器是随包 vendored 的签名 stub,只负责 posix_spawn 其参数指定的子进程。

_LAUNCHD_LABEL = "com.xiaomi.miloco.backend"


def _use_launchd() -> bool:
    return sys.platform == "darwin"


def _launchagent_plist() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{_LAUNCHD_LABEL}.plist"


def _launcher_bin() -> Path:
    """vendored 签名启动器可执行文件(部署时落到 miloco_home()/miloco.app)。"""
    return miloco_home() / "miloco.app" / "Contents" / "MacOS" / "miloco"


def _launchd_domain() -> str:
    return f"gui/{os.getuid()}"


def _launchd_target() -> str:
    return f"{_launchd_domain()}/{_LAUNCHD_LABEL}"


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["launchctl", *args], capture_output=True, text=True, timeout=15
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args, returncode=1, stdout="", stderr="timeout"
        )


def _launchd_is_loaded() -> bool:
    return _launchctl("print", _launchd_target()).returncode == 0


def _wait_launchd_unload(deadline: float) -> bool:
    """等到 job 从 launchd 卸载或到点（deadline 由调用方按预算定）；返回是否已卸载。"""
    while time.time() < deadline and _launchd_is_loaded():
        time.sleep(0.3)
    return not _launchd_is_loaded()


def _launchd_backend_pid() -> int | None:
    """从 ``launchctl print`` 输出解析 backend PID(未运行/未加载则 None)。"""
    result = _launchctl("print", _launchd_target())
    if result.returncode != 0:
        return None
    import re

    m = re.search(r"\bpid = (\d+)", result.stdout)
    return int(m.group(1)) if m else None


def _launchd_job_pids() -> set[int]:
    """当前 job 的 launcher 及其直接子进程(backend python) PID。

    重启前快照:重启后这些 PID 还活着,就是没退干净的旧实例。job 未运行时为空。
    python 一定是 launcher 的直接子进程 —— 签名启动器只 posix_spawn 这一个进程。
    这里不按 MILOCO_HOME 过滤:快照的身份来自 launchd 的 job pid 本身,即使
    `ps eww` 读不到环境(或 home 在 start 之后被改过)也要能按 PID 收口。
    """
    launcher = _launchd_backend_pid()
    if launcher is None:
        return set()
    uid = os.getuid()
    return {launcher} | {
        pid
        for pid, ppid, entry_uid, cmd in _scan_ps_entries()
        if ppid == launcher and entry_uid == uid and _MILOCO_BACKEND_RE.search(cmd)
    }


# 收残留时给旧进程的 SIGTERM 宽限。旧实例正常 1~3s 就退完;过了这个时间还在,
# 基本就是卡在关停里、再等也不会退,直接 SIGKILL。只在真出现残留下才付这段延迟。
_REAP_GRACE_S = 3.0


def _reap_pids(pids: list[int], grace: float = _REAP_GRACE_S) -> list[int]:
    """收掉一组已判定属于本实例的 backend PID，并打一行可审计的 stderr。"""
    for pid in pids:
        _terminate(pid, grace=grace)
    if pids:
        print(
            "[miloco-cli] reaped stale backend process(es): "
            + ", ".join(str(pid) for pid in pids),
            file=sys.stderr,
        )
    return pids


def _reap_snapshot(stale_pids: set[int], grace: float = _REAP_GRACE_S) -> list[int]:
    """bootout 后、bootstrap 前，按快照精确收旧 job 的残留进程。

    这一步必须在 bootstrap 之前：旧实例若卡到连 SIGTERM 都没处理，监听 socket
    没释放，新实例会 bind 失败、健康检查永远过不去（健康检查在 reaper 之前）。
    快照本身就是"属于哪个实例"的证明，故只复核 uid + 命令行（防 PID 复用）；
    不依赖 MILOCO_HOME —— 这一步即使 ps eww 读不到环境也要能收口。
    """
    if not stale_pids:
        return []
    uid = os.getuid()
    alive = [
        (pid, ppid)
        for pid, ppid, entry_uid, cmd in _scan_ps_entries()
        if pid in stale_pids and entry_uid == uid and _MILOCO_BACKEND_RE.search(cmd)
    ]
    # python 先收:它是 launcher 的 waitpid 对象,先退出能让 launcher 立刻返回;
    # 反过来先收 ppid==1 的 launcher 要等满 grace 才轮到 python,最坏 2×grace。
    alive.sort(key=lambda item: item[1] == 1)
    return _reap_pids([pid for pid, _ppid in alive], grace=grace)


def _reap_stale_backends(stale_pids: set[int]) -> None:
    """健康检查通过后的兜底回收。

    两类目标(以及旧 launcher 的 python 子进程):
    - ``stale_pids``:bootout 前快照里、重启后仍活着的旧 job 进程;
    - ``ppid == 1`` 的历史孤儿:launchd 只收 job 主进程(launcher),python 子进程
      被 reparent 后既不监听端口、job 也已卸载,按端口 / job 的清理都匹配不到。

    ``_miloco_backend_entries`` 已把范围钉死在「同 uid + 同 MILOCO_HOME」:
    同机另一套 miloco(不同 home / 端口)不会被当成孤儿;用户手工起的 dev 实例
    只要用不同 home 也安全。
    拿不到当前 job 主进程时直接放弃:分不清新旧实例,误杀新实例的代价远大于漏收。
    """
    current_launcher = _launchd_backend_pid()
    if current_launcher is None:
        return
    entries = _miloco_backend_entries()
    # 扫描期间 launchd 可能重建了新实例:两次读取不一致就放弃,避免把新 launcher
    # 当成旧残留(它同样 ppid==1)。
    if _launchd_backend_pid() != current_launcher:
        return
    keep = {current_launcher} | {
        pid for pid, ppid, _cmd in entries if ppid == current_launcher
    }
    victims = {
        pid
        for pid, ppid, _cmd in entries
        if pid not in keep and (pid in stale_pids or ppid == 1)
    }
    # 旧 launcher 的 python 子进程:签名启动器只 spawn 一个直接子进程,一层就够。
    victims |= {
        pid for pid, ppid, _cmd in entries if ppid in victims and pid not in keep
    }
    # 扫完到轮到自己 kill 之间可能隔了几秒(前面 victim 的 grace),逐个复核
    # 命令行 + home,防 PID 复用后误杀无关进程。按 entries 顺序输出,便于日志对照。
    targets = [
        pid
        for pid, _ppid, _cmd in entries
        if pid in victims and _is_miloco_backend_proc(pid) and _same_miloco_home(pid)
    ]
    # python 先收(理由同 _reap_snapshot):launcher 的 waitpid 会立刻返回。
    ppid_of = {pid: ppid for pid, ppid, _cmd in entries}
    targets.sort(key=lambda pid: ppid_of.get(pid) == 1)
    _reap_pids(targets)


# launchd 不继承登录 shell 环境(实测只给 OSLogRateLimit / XPC_* / SSH_AUTH_SOCK /
# LOGNAME / USER / HOME / SHELL / TMPDIR 和最小 PATH 共 10 个)。supervisord 时代
# backend 是 shell 启动链的子孙进程、继承整套环境,以下两类因此会**静默失效**:
#   1. MILOCO_* —— settings 是 env_prefix="MILOCO_" + env_nested_delimiter="__",
#      `export MILOCO_MODEL__OMNI__API_KEY=…` 这类覆盖会悄悄回落到 config.json;
#   2. 代理 / 自定义 CA —— backend 代码里搜不到,但 httpx / requests 底层会读,
#      丢了以后表现为云端调用失败,很难联想到是环境变量没了。
# 故在生成 plist 时按白名单快照当前环境(语义对齐 supervisord "继承启动时环境")。
_ENV_PASSTHROUGH_EXACT = frozenset(
    {
        # 大小写两套都捞:httpx / requests 认小写,curl 等认大写。
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    }
)
_ENV_PASSTHROUGH_PREFIX = "MILOCO_"
# MILOCO_HOME 由 miloco_home() 算好后显式写入,无需也不该从环境二次取;
# MILOCO_SUPERVISED 更要挡死——shell 里若残留它(如调试),透传进去会让 backend
# 以为"外部管理者会轮转我的 stdout",跳过自管日志分支,又退回无轮转的老问题。
_ENV_PASSTHROUGH_DENY = frozenset({"MILOCO_HOME", "MILOCO_SUPERVISED"})


def _passthrough_env() -> dict[str, str]:
    """按白名单快照当前进程环境,供写入 plist 的 EnvironmentVariables。"""
    out: dict[str, str] = {}
    for key, value in os.environ.items():
        if key in _ENV_PASSTHROUGH_DENY:
            continue
        if key in _ENV_PASSTHROUGH_EXACT or key.startswith(_ENV_PASSTHROUGH_PREFIX):
            out[key] = value
    return out


def _generate_launchagent_plist(cmd: list[str]) -> None:
    """写 ``~/Library/LaunchAgents/com.xiaomi.miloco.backend.plist``(内容变才写,idempotent)。

    ProgramArguments = 签名启动器 + cmd(=[python_bin, -m, miloco.main]);
    EnvironmentVariables = 白名单透传的宿主环境(见 ``_passthrough_env``)叠加显式项,
    显式项优先。显式项补的是 launchd 给不全的 ``PATH``(含 homebrew,后端要 shell 调裸
    ffmpeg)与 miloco 自身约定的 ``MILOCO_HOME`` / 时区。
    """
    log_dir = _log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    plist_path = _launchagent_plist()
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    # launchd 只做 fd 重定向、不做轮转，所以这里**不能**声称 MILOCO_SUPERVISED
    # （那个标志的契约是"外部管理者会收集并轮转我的 stdout"，supervisord 成立、
    # launchd 不成立）。不设它 → backend 的 bootstrap 走 daemon 分支，自己接管
    # miloco-backend.log 并按 10MB × 20 轮转（对齐 supervisord 时代的上限）。
    #
    # StandardOutPath 因此只兜底 backend 完成 dup2 **之前**的输出：解释器启动失败、
    # 启动器自身的报错、import 期异常。
    #
    # "极少"只在后端能跑到 dup2 那一步时成立:bootstrap() 里 get_settings() 在
    # _redirect_stdio_to_file 之前,所以 config.json 被手改坏(多个逗号、枚举值拼错)
    # 会让后端在 import 期抛 pydantic ValidationError 并把 traceback 写进这个文件,
    # 然后 KeepAlive 按 launchd 的 ~10s 节流不停重拉 ≈ 17MB/天 —— 而
    # _launchd_crashloop_check 只在 service start/restart 的健康探测窗口内布防,
    # "启动成功之后才开始崩(比如改坏配置又重启了 mac)"没人再进那个窗口。
    # 正是本 PR 引为动机的那个失控形态,只是换了一个文件。故 _launchd_reload /
    # _launchd_stop 在 bootout 之后裁剪它(见 _trim_launchd_stdio)。
    #
    # 不合并进 miloco-backend.log 是因为**轮转归属**:launchd 无父侧轮转,接管 fd
    # 之前那段没人管,分开才能对它用粗暴裁剪(别拿"偏移会写坏"当理由——实测 launchd
    # 以 O_APPEND 且不截断打开,交错追加是安全的)。
    launchd_stdio = str(log_dir / "launchd-stdio.log")

    # 白名单快照宿主环境打底,显式项覆盖其上(显式优先)。
    env = _passthrough_env()
    env.update(
        {
            "MILOCO_HOME": str(miloco_home()),
            # launchd 实测是给 HOME 的,这里显式固定是为了不依赖其默认行为
            # (也避免 plist 被搬到别的账号下时 HOME 跟着漂)。
            "HOME": str(Path.home()),
            # launchd 只给最小 PATH;补 homebrew(arm64 /opt/homebrew、intel /usr/local)
            # 供后端 shell 调裸 ffmpeg,并补 ~/.local/bin(uv 工具所在),避免丢失继承。
            "PATH": (
                f"/opt/homebrew/bin:/usr/local/bin:{Path.home()}/.local/bin"
                ":/usr/bin:/bin:/usr/sbin:/sbin"
            ),
        }
    )
    tz = _resolve_timezone()
    if tz:
        env["TZ"] = tz
        env["MILOCO_TIMEZONE"] = tz

    plist = {
        "Label": _LAUNCHD_LABEL,
        "ProgramArguments": [str(_launcher_bin()), *cmd],
        "EnvironmentVariables": env,
        "RunAtLoad": True,
        # 对齐 supervisord autorestart=true:非 0 退出码 或 信号崩溃 都重拉,
        # clean exit(0)不拉。信号崩溃依赖启动器如实透传 WIFSIGNALED(见
        # miloco_launcher.c),否则这条路匹配不上。
        # launchd 内建 ~10s ThrottleInterval 防紧循环;"放弃"语义由 CLI 侧
        # _launchd_crashloop_check 在健康探测窗口内补。
        "KeepAlive": {"SuccessfulExit": False},
        # launchd 只收 job 主进程(启动器),不递归收 python 子进程。30s 覆盖常见
        # 关停路径(uvicorn 等在途请求最多 10s + perception stop 最多 10s);
        # lifespan 里仍有几个无界 await,所以这不是硬保证 —— 真正的兜底是
        # start/restart 健康后的残留回收(_reap_stale_backends)。
        "ExitTimeOut": _LAUNCHD_EXIT_TIMEOUT_S,
        "StandardOutPath": launchd_stdio,
        "StandardErrorPath": launchd_stdio,
        "WorkingDirectory": str(miloco_home()),
    }
    data = plistlib.dumps(plist)
    if plist_path.exists() and plist_path.read_bytes() == data:
        # 内容没变也要收权限:升级上来的 plist 是旧版本按 umask 落的 0644。
        os.chmod(plist_path, 0o600)
        return
    # 原子写入:先写 .tmp 再 os.replace,避免中途 crash/断电留下损坏的 plist
    # (launchd 会尝试加载损坏文件)。
    tmp = plist_path.with_name(plist_path.name + ".tmp")
    tmp.write_bytes(data)
    # 0600:EnvironmentVariables 里是 _passthrough_env() 的快照,含 MILOCO_* 里的
    # 云端 API key(如 MILOCO_MODEL__OMNI__API_KEY)与可能带凭证的 HTTPS_PROXY。
    # write_bytes 按 umask 022 落成 0644,而 ~/Library/LaunchAgents 与 ~ 默认 755 →
    # 同机其他账号 plutil -p 就能读出来。日志(bootstrap / log_rotation,CodeQL #619)
    # 都已收紧到 0600,这份更敏感,不能例外。os.replace 不改已有权限,故在 tmp 上改。
    os.chmod(tmp, 0o600)
    os.replace(tmp, plist_path)


# launchd 给 job 主进程(签名启动器)的收尾时间:SIGTERM → 等这么久 → SIGKILL。
# 取 30s 是为了覆盖常见关停路径(uvicorn timeout_graceful_shutdown 10s + lifespan
# 里 perception stop 最多 10s);lifespan 仍有几个无界 await,30s 不是硬保证 ——
# 真正的兜底是 start/restart 健康后的残留回收。必须短于
# _LAUNCHD_BOOTOUT_WAIT_S,否则 stop/restart 会先放弃等卸载。
_LAUNCHD_EXIT_TIMEOUT_S = 30

# 等 bootout 把 job 从 launchd 卸掉的预算。必须覆盖 launchd 的 ExitTimeOut:
# 后端要收感知管线、中枢连接、在途请求,退出超过个位数秒是常态 —— 同文件
# _launchd_stop 把 grace 提到 30s 正是这个理由,这里不能还停在 8s。循环一探到
# job 消失就立刻继续,正常路径不变慢。
_LAUNCHD_BOOTOUT_WAIT_S = 35.0

_LAUNCHD_STDIO_KEEP_LINES = 200
_LAUNCHD_STDIO_TRIM_THRESHOLD = 1 << 20  # 1MB 以内不折腾


def _launchd_stdio_path() -> Path:
    """launchd 自己的 StandardOutPath/StandardErrorPath 落点（见 plist 生成处）。"""
    return _log_dir() / "launchd-stdio.log"


def _stdio_log_field() -> dict:
    """``service status`` 附加的 launchd 兜底日志字段(文件不存在则空)。

    加键而非改 ``log_file``:hermes 插件在解析这份 JSON。按存在性判断,Linux 上零变化。
    """
    path = _launchd_stdio_path()
    try:
        if path.exists():
            return {"stdio_log_file": str(path)}
    except OSError:
        pass  # 目录不可读(EACCES)等:当作没有这个文件,status 不该因此失败
    return {}


def _stdio_newer_than_backend(backend: Path, stdio: Path) -> bool:
    """兜底日志是否比主日志更新 —— "后端崩在接管 stdio 之前" 的判据。

    后端健康时主日志一直在写,stdio 更旧;停机时两边都不动。用 mtime 绝对值做窗口
    反而会在停机后恒真。
    """
    try:
        return stdio.stat().st_mtime > backend.stat().st_mtime
    except OSError:
        return False


def _trim_launchd_stdio() -> None:
    """把 launchd 兜底 stdio 日志裁到最后 N 行，并收紧到 0600。

    为什么需要：这个文件没有任何写方轮转它。后端接管 fd **之前**就崩溃时
    （最现实的是手改坏 config.json → bootstrap 里 get_settings() 抛
    ValidationError），KeepAlive 会按 launchd 的 ~10s 节流不停重拉，每次追加一份
    traceback ≈ 17MB/天，而崩溃循环检测只在 start/restart 的健康探测窗口内布防。

    **只能在 bootout 完成、bootstrap 之前调用**：那是唯一没有进程持有该 fd 的
    窗口。job 还在跑时截断，能否安全取决于 launchd 是否以 O_APPEND 打开（未见
    文档保证），非 append 的写方会按旧偏移继续写、在文件里留一段空洞。

    裁剪不是硬上限（用户始终不跑 start/restart 就不会触发），但增长速率与
    「修配置必然要重启服务」这个事实配起来足够：真出问题的人一定会走到这里。
    """
    path = _launchd_stdio_path()
    if not path.exists():
        return
    try:
        # 权限先收:本 PR 其余日志产物(轮转后日志、重定向后的 stdio、plist)都是
        # 0600,这个文件由 launchd 按 umask 创建通常是 0644,是唯一缺口。
        # 放在体积判断之前,免得小文件永远收不到权限。
        os.chmod(path, 0o600)
        if path.stat().st_size <= _LAUNCHD_STDIO_TRIM_THRESHOLD:
            return
        tail = _tail_lines(path, _LAUNCHD_STDIO_KEEP_LINES)
        # write_text 是 O_TRUNC 原地截断,不换 inode,所以上面 chmod 的结果保持有效。
        path.write_text("\n".join(tail) + "\n", encoding="utf-8")
    except OSError:
        pass  # 兜底日志的裁剪失败不该阻断 start / stop / restart


def _launchd_reload(stale_pids: set[int] | None = None) -> tuple[bool, str]:
    """bootout(容错)+ 等 launchd 拆卸完成 + 收旧 job 残留 + bootstrap 重新加载。

    直接 bootout 后立刻 bootstrap 会撞 launchd 拆卸竞态,报
    ``Bootstrap failed: 5: Input/output error``。故 bootout 后轮询到 job 真正从
    launchd 消失再 bootstrap,并对该竞态做有限重试。

    ``stale_pids`` 是 bootout 前快照的旧 job 进程。job 从 launchd 域里消失不代表
    进程已退出(launchd 只负责 SIGKILL 启动器);必须先按快照收掉,否则旧实例
    卡在关停里时会继续占着监听端口/日志 fd,新实例 bind 失败、健康检查永远过不去。

    等待超时视为**明确失败**(返回 False),不再往下 bootstrap:那之后的每一步都建立在
    "job 已消失"这个前提上,详见下面 `if _launchd_is_loaded()` 处的注释。
    """
    target = _launchd_target()
    _launchctl("bootout", target)  # 未加载时报错,忽略
    # 等 job 从 launchd 完全消失,避免 bootstrap 撞拆卸竞态。
    if not _wait_launchd_unload(time.time() + _LAUNCHD_BOOTOUT_WAIT_S):
        # 拆卸没结束就往下走会连错三步:
        #   ① 在 launchd 仍持有 fd 时截断 launchd-stdio.log(_trim_launchd_stdio
        #      的前置条件就是"没人持有该 fd");
        #   ② bootstrap 必撞 EIO;
        #   ③ 下面那条竞态兜底 `if _launchd_is_loaded(): return True` 会把**旧 job
        #      还没卸完**误判成"新 job 已加载"—— launchctl print 对"卸载中"的 job
        #      同样返回 0,两种状态在这个函数里不可区分。
        # 后果是 restart 变成 stop:新 plist 从未被 bootstrap,旧实例随后退出,
        # _wait_for_health 白等 30s 报"启动超时",而后端日志里什么异常都没有
        # (它是被正常 SIGTERM 收走的),排查方向被彻底带偏。宁可明确失败。
        return False, (
            f"旧 job 在 {_LAUNCHD_BOOTOUT_WAIT_S:.0f}s 内未从 launchd 卸载,"
            "已放弃 bootstrap;请稍后重试 miloco-cli service restart"
        )
    # job 已从 launchd 消失,但 python 可能还卡在关停里(launchd 只收启动器)。
    # 先按快照收掉,释放监听端口与 launchd-stdio.log 的 fd,再裁剪、再 bootstrap。
    _reap_snapshot(stale_pids or set())
    # 此刻没人持有 launchd-stdio.log 的 fd → 可以安全裁剪
    # (bootstrap 之后再裁就可能撞上持有旧偏移的写方)。
    _trim_launchd_stdio()
    err = ""
    for _ in range(5):
        result = _launchctl("bootstrap", _launchd_domain(), str(_launchagent_plist()))
        if result.returncode == 0:
            return True, ""
        err = (result.stderr or result.stdout).strip()
        # 上面已确认旧 job 卸载完毕,故此刻 loaded 只可能是"本次 bootstrap 报错但
        # 实际生效"(拆卸/加载竞态)→ 视作成功。
        if _launchd_is_loaded():
            return True, ""
        time.sleep(0.6)
    return False, err


def _check_lnp_blocked(pretty: bool) -> None:
    """后端已起，但若近期日志里有 Errno 65 则说明 macOS LNP 仍拦着中枢连接——给用户
    一条可操作的提示，告诉他们去哪打开授权开关。

    "近期" = 日志文件 mtime 在 60s 内（真 epoch，抗时区）且该行落在日志尾部时间戳
    的 15s 窗口内（相对比较，抗 plist 注入的 TZ 与宿主时区不一致）。不阻塞。"""
    log_dir = _log_dir()
    log_file = log_dir / "miloco-backend.log"
    if not log_file.exists():
        return
    try:
        lines = _tail_lines(log_file, 400)
        # 第一道:「日志本身是否新鲜」用 mtime 判(真 epoch,与任何时区无关)。下面的
        # 相对窗口只看行与行的间隔,单独用它会把一小时前停机留下的尾部 Errno 65 也
        # 算成"刚刚发生"。
        if time.time() - log_file.stat().st_mtime > 60:
            return
        # 第二道:窗口基准取**日志自己最后一行**的时间戳,而不是 time.time()。plist
        # 显式注入 TZ/MILOCO_TIMEZONE,后端时间戳按注入时区打;CLI 侧 _extract_log_ts
        # 用 time.mktime 按 CLI 进程本地时区解析。两者不一致时相差整小时数 —— 要么
        # Errno 65 行全部落在窗外(提示在最需要它的场景里永远不出现),要么旧行被误判
        # 成近期。相对比较与宿主时钟、注入 TZ 都解耦。
        stamps = [ts for ts in (_extract_log_ts(ln) for ln in lines) if ts > 0]
        if not stamps:
            return
        cutoff = max(stamps) - 15
        hits = [
            ln for ln in lines if "Errno 65" in ln and _extract_log_ts(ln) >= cutoff
        ]
    except Exception:
        return
    if not hits:
        return
    # padding 按**终端显示宽度**算(East Asian Wide/Fullwidth 占 2 列,箭头 → 是
    # Neutral 占 1 列),不是按字符数。改动这三行文案时要重算,否则右边框会歪:
    #   61 - display_width(内容) = 该行补的空格数
    box = (
        "\n"
        + "┌" + "─" * 61 + "┐\n"
        "│  macOS LNP 正在拦截中枢连接 (Errno 65)" + " " * 22 + "│\n"
        "│" + " " * 61 + "│\n"
        "│  → 系统设置 → 隐私与安全性 → 本地网络" + " " * 23 + "│\n"
        "│     找到 miloco 并打开开关" + " " * 34 + "│\n"
        "└" + "─" * 61 + "┘"
    )
    if pretty:
        print(box)
    else:
        # 调用点在 print_result(...) 之后,非 pretty 模式的 stdout 是给
        # openclaw / hermes 解析的 JSON;这个 ASCII 框打到 stdout 会变成
        # json.loads 解析不了的噪声。走 stderr:既不污染机器可读输出,
        # 又不丢掉这条对人有用的提示。
        print(box, file=sys.stderr)


def _tail_lines(path: Path, n: int, block: int = 65536) -> list[str]:
    """读文件末尾 ~n 行,只 seek 尾部若干块,不读全量(避免大日志 OOM)。"""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            buf = b""
            pos = size
            while pos > 0 and buf.count(b"\n") <= n:
                step = min(block, pos)
                pos -= step
                f.seek(pos)
                buf = f.read(step) + buf
        return buf.decode("utf-8", errors="replace").splitlines()[-n:]
    except Exception:
        return []


def _extract_log_ts(line: str) -> float:
    """从 ``2026-07-30 12:00:00`` 格式日志行提取 unix epoch，失败返回 0。
    日志时间戳是**本地时区**，故用 ``time.mktime`` 而非 ``calendar.timegm``。"""
    try:
        ts_str = line.split(" - ")[0].strip()
        dt = time.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
        return time.mktime(dt)
    except Exception:
        return 0.0


def _launchd_crashloop_check() -> Callable[[], bool]:
    """给 ``_wait_for_health`` 用的 fatal_check：检测后端反复重生(crashloop)。

    launchd `KeepAlive={SuccessfulExit:false}` 没有 supervisord `startretries→FATAL` 的
    "放弃"态,持续崩溃会每 ~10s 无限重拉。这里在健康探测窗口内跟踪 backend pid:
    正常启动 pid 恒定;若窗口内见到 ≥3 个不同 pid(即崩溃重生 ≥2 次),判定 crashloop,
    **bootout 停掉**(不再无限重生)并让 `_wait_for_health` 报失败退出——对齐 FATAL 语义。
    单次重启(2 个 pid)容忍,不误判慢启动。
    """
    seen: set[int] = set()

    def check() -> bool:
        pid = _launchd_backend_pid()
        if pid:
            seen.add(pid)
        if len(seen) >= 3:
            _launchctl("bootout", _launchd_target())  # 放弃:停止无限重生
            return True
        return False

    return check


def _is_miloco_backend_proc(pid: int) -> bool:
    """判断进程是不是**本用户**的 miloco backend(同 uid + 命令行含 ``-m miloco.main``)。

    用于启动前按端口清理：只允许杀可证明属于本实例的残留进程，绝不误杀
    用户其它服务占用了同一端口、或别的用户的 miloco 部署。token 级匹配
    (``-m`` + ``miloco.main`` 词边界),避免命中 vim/grep miloco.main.py 等无关进程。

    ``-ww`` 不可省:macOS 的 BSD ps 在 stdout 不是 tty 时(``capture_output=True``
    就是管道)把 command 截断到 80 列,只有 -ww 解除。安装器写进 plist 的
    python_bin 是 uv tool 的 venv 解释器(``/Users/<name>/.local/share/uv/tools/
    miloco/bin/python``),加上 ``-m miloco.main`` 约 77-85 列 —— 用户名稍长就把
    ``-m miloco.main`` 截掉,谓词恒 False,按端口清理残留的能力在默认安装路径上直接
    失效(方向仍安全:只会漏杀,不会误杀)。
    """
    try:
        out = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "uid=,command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return False
    parts = out.stdout.strip().split(None, 1)
    if len(parts) < 2:
        return False
    try:
        if int(parts[0]) != os.getuid():
            return False
    except ValueError:
        return False
    return bool(_MILOCO_BACKEND_RE.search(parts[1]))


def _reap_legacy_supervisord() -> list[int]:
    """darwin 升级迁移:老版本后端由 supervisord 托管,切到 launchd 前必须把残留的
    supervisord 守护进程收拾掉——否则它 autorestart 的 backend 占着端口,新 launchd
    实例起不来 / 撞端口。reap 全部 supervisord(其 shutdown 连带停子 backend)并清掉
    老运行时文件(conf/pid/sock)。无残留时是 no-op,可反复安全调用。"""
    reaped: list[int] = []
    for pid in _find_supervisord_pids():
        _terminate(pid)
        reaped.append(pid)
    if reaped:
        for f in (_supervisor_sock(), _supervisor_pid_file(), _supervisor_conf()):
            f.unlink(missing_ok=True)
    return reaped


def _launcher_ready_or_exit(pretty: bool) -> None:
    launcher = _launcher_bin()
    if not launcher.exists() or not os.access(launcher, os.X_OK):
        print_result(
            {
                "error": f"签名启动器缺失或不可执行: {launcher}",
                # 面向真实用户给可操作路径:重跑安装器是普通用户唯一能做的动作。
                # 原提示只指了 scripts/sync-to-remote.sh —— 那是开发者部署脚本,
                # 装过发布包的用户手上没有它,照着做只会更困惑。
                "hint": (
                    "macOS 后端必须由签名启动器拉起（否则拿不到局域网权限）。"
                    "请重跑安装器补齐 miloco.app："
                    # 必须是 install.sh:release 产物里没有独立可下载的 install.py
                    # (build.sh 把它 base64 内嵌进 install.sh),且这是仓库其它
                    # 各处(install-guide-openclaw.md / install-hermes.sh /
                    # release.yml)统一的写法。
                    "curl -LsSf https://github.com/XiaoMi/xiaomi-miloco/releases"
                    "/latest/download/install.sh | bash"
                    "（开发部署用 scripts/sync-to-remote.sh）。"
                    "若安装时看到过「签名启动器包缺失」告警，则是发布包漏打了 launcher"
                    "，需换一个完整的发布包。"
                ),
            },
            pretty,
        )
        sys.exit(1)


# 与 _launchd_stop 同口径:对齐 supervisord 时代 stopwaitsecs=30。后端自身的关停
# 序列里 perception stop_engine 单步预算就是 10s(见 main.py lifespan),之后还排着
# dispatcher / poller / metrics_client(drain queue)/ event_log,默认 6s 必然在
# 中途 SIGKILL,留半截清理并丢掉最后一段 trace。
_MILOCO_STOP_GRACE_S = 30.0

# 未就绪后端整段 stop 的总预算：从进入收尾到端口兜底全部共享它，各阶段只花"剩余
# 时间"。**必须整段共享** —— 各阶段各自计预算，叠加起来最坏是「探活 1s + 等卸载
# 2s + 杀后等 2s + 端口兜底 2s ≈ 7s」，越过调用方的硬失败线（openclaw 给 plugin
# service 的 stop 预算只有 5s，超时算服务失败）。
# 为什么未就绪才压：未就绪 = 正在启动或已坏，感知管线/中枢连接都还没建立，没有可
# 收的尾；而启动期的同步初始化（模型加载等）会让 SIGTERM 排到秒级之后才轮到处理，
# 等它没有意义。就绪的后端仍走 _MILOCO_STOP_GRACE_S，理由见上。
_STOP_BUDGET_S = 3.0


def _cleanup_stale_port_holder(
    cfg: dict, pretty: bool, grace: float = _MILOCO_STOP_GRACE_S
) -> None:
    """启动前端口清理：只杀可证明属于 miloco 的残留进程，否则报 port-in-use 退出。

    抽成函数是为了让 ``restart`` 和 ``start`` 走同一段逻辑：旧 python 对 SIGTERM
    无响应、超过 launchd ExitTimeOut 被 SIGKILL 成孤儿占着端口时，只有 start 能自
    愈而 restart 直接 crashloop 报错 —— 语义更强的命令反而更脆，恢复路径不对称。
    """
    port_pid = _find_pid_by_port(cfg["server"]["url"])
    if port_pid and _is_miloco_backend_proc(port_pid):
        _terminate(port_pid, grace=grace)
    if _is_port_in_use(cfg["server"]["url"]):
        print_result(
            {"code": 1, "message": f"port already in use: {cfg['server']['url']}"},
            pretty,
        )
        sys.exit(1)


def _launchd_start(cfg: dict, pretty: bool) -> None:
    pid = _launchd_backend_pid()
    if pid:
        print_result({"code": 1, "message": f"already running (pid={pid})"}, pretty)
        sys.exit(1)
    # 前置校验必须跑在破坏性拆卸之前:这两步任一失败都会 sys.exit(1),此时旧
    # supervisord/后端还活着,用户停在「老版本仍在跑」而不是「服务被停且起不来」。
    _launcher_ready_or_exit(pretty)
    cmd = _server_cmd_or_exit(pretty)
    _reap_legacy_supervisord()  # 老 supervisord 版升级迁移:先清残留再起 launchd
    # 兜底：supervisord 被 SIGKILL 后其子 backend 可能仍占端口。只清理可证明
    # 属于 miloco 的残留进程(命令行含 -m miloco.main)，绝不碰任意用户进程。
    _cleanup_stale_port_holder(cfg, pretty)
    _generate_launchagent_plist(cmd)
    ok, err = _launchd_reload()
    if not ok:
        print_result({"error": f"launchctl bootstrap failed: {err}"}, pretty)
        sys.exit(1)
    _wait_for_health(cfg, pretty, fatal_check=_launchd_crashloop_check())
    # 新实例已健康:历史孤儿(launchd 只收启动器留下的 ppid=1 python)在这里收掉。
    # start 时没有旧 job,故快照为空,只命中 ppid==1 的老残留。
    _reap_stale_backends(set())
    print_result(
        {"code": 0, "message": "started", "pid": _launchd_backend_pid()}, pretty
    )
    _check_lnp_blocked(pretty)


def _launchd_stop(cfg: dict, pretty: bool, quiet: bool = False) -> None:
    url = cfg["server"]["url"]
    # 预算锚点取在入口：探活(≤1s)/查 job PID/扫残留/bootout 都可能阻塞，锚在它们之后
    # 等于把这些开销叠加在预算之上 —— 未就绪最坏端到端就成了 5s，正好贴住调用方的
    # 硬失败线。折进来之后，到点时各阶段自然退化为"不等、直接收"，方向安全。
    t0 = time.time()
    # 未就绪（正在启动/已坏）走 _STOP_BUDGET_S 总预算 + 允许 SIGKILL；就绪的后端保留
    # 原预算（收尾可能真到 30s 量级）。理由见两个常量的注释。
    ready = _backend_ready(cfg)
    backend_pid = _launchd_backend_pid() or _find_pid_by_port(url)
    legacy = _reap_legacy_supervisord()  # 混合态:连带停掉残留的老 supervisord
    acted = _launchd_is_loaded() or backend_pid is not None or bool(legacy)
    # bootout 前快照 job 进程:job 从 launchd 消失 ≠ 进程已退出(launchd 只收
    # 启动器),下面按这份快照补回收。未就绪档不扫:下面 _kill_miloco_backends
    # 会按名全扫 SIGKILL,而那一档只有 3s 总预算,不该多花一次 ps。
    stale_pids = _launchd_job_pids() if ready else set()
    _launchctl("bootout", _launchd_target())  # 未加载时报错,忽略;同时撤掉 KeepAlive
    # 等 job 真正从 launchd 消失,复用 _launchd_reload 的等待预算:bootout 只是
    # 发出拆卸请求,backend 收尾(感知管线/中枢连接/在途请求)可能耗时到 30s 量级,
    # 期间它早已释放监听 socket ——若这里不等、立刻查端口,_find_pid_by_port 会
    # 提前返回 None,让下面的残留清理整段跳过,stop 就在 job 还没卸完时误报
    # "stopped"(调用方紧接着 start 会撞见旧 job 仍在,见 _launchd_start 的
    # already-running 分支)。超时仍未卸载也不阻断:继续走残留清理兜底。
    budget_s = _LAUNCHD_BOOTOUT_WAIT_S if ready else _STOP_BUDGET_S
    deadline = time.time() + budget_s if ready else t0 + _STOP_BUDGET_S
    if ready or _find_pid_by_port(url) is not None:
        unloaded = _wait_launchd_unload(deadline)
    else:
        # 端口还没监听 = 已经证明它还没进 serve 阶段(uvicorn 先跑完 lifespan 再
        # bind),没有可收的尾 —— 不等,直接进 SIGKILL,别把预算浪费在等一个必然
        # 要杀的进程上(实测这一等就是 2.26s,而杀完 0.05s 就卸载)。
        unloaded = not _launchd_is_loaded()
    if not unloaded and not ready:
        # 到点还没卸载:SIGKILL 掉 job 的进程。bootout 已撤掉 KeepAlive,杀了不会被
        # 拉起来。为什么必须按进程名全扫,见 _kill_miloco_backends 的 docstring。
        _kill_miloco_backends(url, backend_pid)
        unloaded = _wait_launchd_unload(deadline)
    # 就绪后端可能卡在 lifespan 关停里,launchd 到 ExitTimeOut 只杀启动器 —— 按
    # bootout 前的快照补一刀(未就绪档上面已 SIGKILL,这里通常是空集)。预算到点
    # 则 grace 归零直接 SIGKILL,不额外拖长 stop。
    _reap_snapshot(
        stale_pids,
        grace=min(_REAP_GRACE_S, max(0.0, deadline - time.time())),
    )
    # 兜底:bootout 后仍在监听端口的残留进程——只清理可证明属于 miloco 的
    # (命令行含 -m miloco.main),绝不误杀用户其它服务(与 _launchd_start 一致)。
    port_pid = _find_pid_by_port(url)
    if port_pid and _is_miloco_backend_proc(port_pid):
        # 复用 _MILOCO_STOP_GRACE_S(与 _cleanup_stale_port_holder 同一个常量),
        # 避免两处各写一份 30.0 字面量、将来改一处漏改另一处。理由同该常量注释:
        # bootout 的 SIGTERM 经 launcher 转发到 python 后,这里紧接着再发一次
        # SIGTERM,backend 要收感知管线、中枢连接、在途请求,6s 默认值必然中途 SIGKILL。
        # 未就绪时只花总预算的剩余部分,不在这里另起一份新的 grace。
        _terminate(
            port_pid,
            grace=_MILOCO_STOP_GRACE_S if ready else max(0.0, deadline - time.time()),
        )
    if _is_port_in_use(cfg["server"]["url"]) and not _has_port_lookup_tool():
        print_result(
            {
                "error": f"端口仍被占用，且系统无 lsof / ss 可定位残留进程: {cfg['server']['url']}",
                "hint": "请安装 lsof 后重试，或手动 kill 占用该端口的进程",
            },
            pretty,
        )
        sys.exit(1)
    # 只有 job 真从 launchd 消失(= 没人持有那个 fd)才裁剪,与 _trim_launchd_stdio
    # 自己写明的前置条件一致:job 还在跑时裁,launchd 是否以 O_APPEND 打开未见文档
    # 保证,非 append 的写方会按旧偏移继续写、在文件里留一段 NUL 空洞 —— 超时分支
    # 下 launchd 可能仍持着 fd,不该无条件裁。顺手裁一次是因为崩溃循环中的用户很
    # 可能先 `service stop` 止血再去改配置,不该让日志在那期间一直躺着占几百 MB。
    if unloaded:
        _trim_launchd_stdio()
    else:
        print(
            f"警告:job 未在 {budget_s:.0f}s 内卸载,"
            "跳过 launchd-stdio.log 裁剪(避免截断到仍持有 fd 的写方)",
            file=sys.stderr,
        )
    if not quiet:
        print_result(
            {
                "code": 0,
                "message": "stopped" if acted else "not running",
                "pid": backend_pid,
            },
            pretty,
        )


def _launchd_restart(cfg: dict, pretty: bool) -> None:
    # 同 start:前置校验先行,拆掉活实例之前先确认新实例起得来。
    _launcher_ready_or_exit(pretty)
    cmd = _server_cmd_or_exit(pretty)
    _reap_legacy_supervisord()  # 升级迁移:先清残留 supervisord,免其 backend 占端口
    # bootout 前快照旧 job 的进程(launcher + python):重启后还活着 = 没退干净。
    # launchd 的 job 会先于进程消失(只负责 SIGKILL 启动器),所以不能靠"job 已卸载"
    # 推断"旧实例已退出";这里按 PID 精确记账,不靠端口。
    stale_pids = _launchd_job_pids()
    # 与 start 同一段清理,恢复路径必须对称。但只在 launchd 手上**没有**活着的
    # backend 时才做:有活实例时端口正是它在占,该由下面 _launchd_reload 的 bootout
    # 按 ExitTimeOut 优雅收走,而不是在这里先 SIGTERM/6s 后 SIGKILL 掐掉。要清的是
    # 「job 还挂着但进程已被 SIGKILL 成孤儿、端口没释放」那种残留。
    if _launchd_backend_pid() is None:
        _cleanup_stale_port_holder(cfg, pretty)
    _generate_launchagent_plist(cmd)
    ok, err = _launchd_reload(stale_pids)
    if not ok:
        print_result({"error": f"launchctl bootstrap failed: {err}"}, pretty)
        sys.exit(1)
    _wait_for_health(cfg, pretty, fatal_check=_launchd_crashloop_check())
    # 新实例已健康:旧实例若卡在关停里(uvicorn 超时后 lifespan 仍可能挂),或历史
    # 孤儿还留着,都在这里收掉 —— 否则它会带着整条感知管线继续抢摄像头。
    _reap_stale_backends(stale_pids)
    print_result(
        {"code": 0, "message": "restarted", "pid": _launchd_backend_pid()}, pretty
    )
    _check_lnp_blocked(pretty)


def _launchd_status(cfg: dict, pretty: bool) -> None:
    if _launchd_is_loaded():
        pid = _launchd_backend_pid()
        if pid:
            print_result(
                {
                    "running": True,
                    "managed": True,
                    "pid": pid,
                    "uptime_seconds": _process_uptime_seconds(pid),
                    "log_file": _find_latest_log_str(),
                    **_stdio_log_field(),
                    "server": {"url": cfg["server"]["url"]},
                },
                pretty,
            )
            return
        print_result(
            {
                "running": False,
                "managed": True,
                "log_file": _find_latest_log_str(),
                **_stdio_log_field(),
            },
            pretty,
        )
        return
    pid = _find_pid_by_port(cfg["server"]["url"])
    if not pid:
        print_result({"running": False}, pretty)
        return
    print_result(
        {
            "running": True,
            "managed": False,
            "pid": pid,
            "uptime_seconds": _process_uptime_seconds(pid),
            "log_file": _find_latest_log_str(),
            **_stdio_log_field(),
            "server": {"url": cfg["server"]["url"]},
        },
        pretty,
    )


def _launchd_kill(cfg: dict, pretty: bool) -> None:
    # 逃生舱也要覆盖本 PR 要治的孤儿:job 已卸载、python 被 reparent 成 ppid=1。
    # bootout 前先快照旧 job,卸载后按 PID 收;再按 uid+home 兜底收历史孤儿。
    stale_pids = _launchd_job_pids()
    _launchctl("bootout", _launchd_target())
    killed_supervisord = _reap_legacy_supervisord()  # 逃生舱:残留老 supervisord 也清
    killed_backend: list[int] = _reap_snapshot(stale_pids)
    entries = _miloco_backend_entries()
    roots = {pid for pid, ppid, _cmd in entries if ppid == 1}
    orphans = {
        pid for pid, ppid, _cmd in entries if pid in roots or ppid in roots
    } - set(killed_backend)
    ppid_of = {pid: ppid for pid, ppid, _cmd in entries}
    orphan_list = sorted(orphans, key=lambda pid: (ppid_of.get(pid) == 1, pid))
    killed_backend.extend(_reap_pids(orphan_list))
    port_pid = _find_pid_by_port(cfg["server"]["url"])
    if (
        port_pid
        and port_pid not in killed_backend
        and _is_miloco_backend_proc(port_pid)  # 只杀 miloco,不误杀用户进程
    ):
        _terminate(port_pid)
        killed_backend.append(port_pid)
    if _is_port_in_use(cfg["server"]["url"]):
        leftover = _find_pid_by_port(cfg["server"]["url"])
        if leftover and not _is_miloco_backend_proc(leftover):
            # 端口被非 miloco 进程占用:不误杀,明确提示(与 _launchd_start 口径一致)
            print_result(
                {
                    "error": f"端口 {cfg['server']['url']} 仍被非 miloco 进程占用 (pid={leftover})",
                    "hint": "该进程不是 miloco backend，未动它；请自行处理后重试",
                },
                pretty,
            )
            sys.exit(1)
        if not _has_port_lookup_tool():
            print_result(
                {
                    "error": f"端口仍被占用，且系统无 lsof / ss 可定位残留进程: {cfg['server']['url']}",
                    "hint": "请安装 lsof 后重试，或手动 kill 占用该端口的进程",
                },
                pretty,
            )
            sys.exit(1)
    print_result(
        {
            "code": 0,
            "message": "cleaned",
            "killed_backend": killed_backend,
            "killed_supervisord": killed_supervisord,
        },
        pretty,
    )


# ─── 命令定义 ────────────────────────────────────────────────────────────────


@click.group("service")
def service_group():
    """服务管理：启动 / 停止 / 重启 / 状态 / 日志。"""


@service_group.command("start")
@click.option("--foreground", is_flag=True, help="前台运行（不 daemonize）")
@click.option("--pretty", is_flag=True)
def service_start(foreground, pretty):
    """启动 Miloco Backend 服务。"""
    # macOS: 走 launchd（签名启动器绕过 LNP）。--foreground 仍直接 execvp 便于调试，
    # 但此时 python 以 euid 501 直跑、受 LNP 限，本地中枢连接不可用（仅供本地排障）。
    if _use_launchd() and not foreground:
        from miloco_cli.config import load_config

        _launchd_start(load_config(), pretty)
        return

    # 检查 supervisor 托管的进程是否已在运行
    if _supervisord_is_running():
        backend_pid = _get_backend_pid_from_supervisor()
        if backend_pid:
            print_result(
                {"code": 1, "message": f"already running (pid={backend_pid})"}, pretty
            )
            sys.exit(1)

    from miloco_cli.config import load_config

    cfg = load_config()
    if _is_port_in_use(cfg["server"]["url"]):
        print_result(
            {"code": 1, "message": f"port already in use: {cfg['server']['url']}"},
            pretty,
        )
        sys.exit(1)

    cmd = _server_cmd_or_exit(pretty)

    if foreground:
        os.execvp(cmd[0], cmd)
        # 不会到达这里
    else:
        _generate_supervisor_conf(shlex.join(cmd))

        if _supervisord_is_running():
            _supervisorctl("reread")
            _supervisorctl("update")
            result = _supervisorctl("start", _PROGRAM_NAME)
            if result.returncode != 0:
                print_result(
                    {"error": f"supervisorctl start failed: {result.stdout.strip()}"},
                    pretty,
                )
                sys.exit(1)
        else:
            # 防重复孵化：socket 失联但仍有残留守护进程时，先 reap 再起，保证全局单例
            for orphan in _find_supervisord_pids():
                _terminate(orphan)
            _supervisor_sock().unlink(missing_ok=True)
            _supervisor_pid_file().unlink(missing_ok=True)
            try:
                subprocess.run(
                    ["supervisord", "-c", str(_supervisor_conf())],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except (subprocess.CalledProcessError, FileNotFoundError) as e:
                print_result({"error": f"supervisord failed to start: {e}"}, pretty)
                sys.exit(1)

        _wait_for_health(cfg, pretty, fatal_check=_supervisor_fatal)
        backend_pid = _resolve_backend_pid(cfg)
        print_result({"code": 0, "message": "started", "pid": backend_pid}, pretty)


@service_group.command("stop")
@click.option("--pretty", is_flag=True)
@click.pass_context
def service_stop(ctx, pretty):
    """停止 Miloco Backend 服务。"""
    _do_stop(pretty=pretty, quiet=ctx.obj.get("quiet", False) if ctx.obj else False)


def _do_stop(pretty: bool, quiet: bool = False) -> None:
    from miloco_cli.config import load_config

    cfg = load_config()

    if _use_launchd():
        _launchd_stop(cfg, pretty, quiet)
        return

    # 预算按就绪状态分档：未就绪（正在启动/已坏）没有可收的尾，整段共享一个总预算、
    # 到点 SIGKILL；就绪的后端保留原 grace。理由见 _STOP_BUDGET_S 的注释。
    # 锚点取在入口：探活(≤1s)与 load_config 都算进预算，锚在探活之后等于让这段开销
    # 骑在预算之上（未就绪端到端最坏会顶到 5s 线）。
    t0 = time.time()
    ready = _backend_ready(cfg)
    deadline = None if ready else t0 + _STOP_BUDGET_S

    def _budget(default: float) -> float:
        """未就绪时给"此刻剩余的预算"（到点即 0 → _terminate 立刻升级 SIGKILL），
        否则给原值。**必须在每个用点现场算**，不能开头算一次存起来 —— 否则各阶段各自
        拿一份"剩余"，叠加起来照样越过调用方的硬失败线。"""
        return default if deadline is None else max(0.0, deadline - time.time())

    # reap 前先快照：是否有可停对象 + backend pid（reap 会连带停 backend，事后无从得知）
    control_up = _supervisord_is_running()
    backend_pid = _get_backend_pid_from_supervisor() if control_up else None
    if backend_pid is None:
        backend_pid = _find_pid_by_port(cfg["server"]["url"])
    acted = control_up or bool(_find_supervisord_pids()) or backend_pid is not None

    # 1. 控制通道在线时，优雅 shutdown supervisord（连带停掉子进程）
    sup_pid: int | None = None
    if control_up:
        # 先读 pidfile 再 shutdown，避免 shutdown 后 pidfile 被清理
        try:
            sup_pid = int(_supervisor_pid_file().read_text().strip())
        except (ValueError, OSError):
            # pidfile 异常时回退：控制通道在线，supervisorctl pid 必能拿到
            result = _supervisorctl("pid")
            out = result.stdout.strip()
            sup_pid = int(out) if out.isdigit() else None
        # RPC 自己的 timeout 也必须吃共享预算：supervisord 要等子进程停完
        # (stopwaitsecs=30) 才有响应，客户端全程阻塞 —— 不放进来，未就绪路径的上界就
        # 从"探活 1s + 预算 3s"变成"再 + 8s"，越过调用方 5s 的硬失败线。掐客户端不影响
        # 已送达的 shutdown 意图，剩下的交给下面按进程名收尾。
        # 下限 0.5s：预算被前面的冷启动吃光时 timeout≈0 会让 supervisorctl 刚 spawn
        # 就被杀、请求根本没写进 socket —— 那"断 autorestart"就落空了。送达只需写一次
        # socket，0.5s 足够；这 0.5s 是本路径唯一允许超出共享预算的部分。
        _supervisorctl("shutdown", timeout=max(0.5, _budget(8.0)))

    # 2. 未就绪（正在启动/已坏）时，shutdown 之后立刻把手上的后端进程全收掉：
    # ① 顺序不能反 —— 必须先 shutdown 撤掉 autorestart 意图，否则杀了会被立刻拉起来；
    # ② 必须按进程名全扫（_find_miloco_backend_pids）：这类后端可能还没被 supervisord
    #    记上 PID、也还没监听端口，只按 pid/端口找会漏，漏下的会继续初始化到 bind
    #    端口（等于"报了 stopped 后端又起来"）；
    # ③ 端口还没监听 = 已证它没进 serve 阶段（uvicorn 先跑完 lifespan 再 bind），没有
    #    可收的尾 → 直接 SIGKILL，别把预算花在等一个必然要杀的进程上（实测启动期的
    #    SIGTERM 要 ~3s 才轮到处理）；端口已绑但 /health 不通（忙/卡）的仍给有界窗口。
    # 顺手也把 supervisord 解围了 —— 它正陪着等这个子进程（stopwaitsecs=30）。
    # 控制通道失联（sock/conf 缺失但守护进程还活着）时，上面那步 shutdown 整个跳过，
    # 没有任何东西撤掉 autorestart —— 必须先 reap 守护进程再杀后端，否则杀掉的后端会被
    # autorestart=true 立刻重生，而它已不归任何人管（第 4 步按端口也找不到：还没 bind）。
    # 那就是本函数要消灭的「报了 stopped 后端又起来」，只是触发路径换成了控制通道失联。
    if not ready and not control_up:
        for pid in _find_supervisord_pids():
            _terminate(pid, grace=_budget(6.0))

    if not ready:
        force = _find_pid_by_port(cfg["server"]["url"]) is None
        for pid in _find_miloco_backend_pids():
            if force:
                _kill_now(pid)
            else:
                _terminate(pid, grace=_budget(0.0))

    if sup_pid:
        _terminate(sup_pid, grace=_budget(40.0))

    # 3. 兜底：reap 所有残留 supervisord 守护进程（socket 失联也能杀，断掉 autorestart）
    for pid in _find_supervisord_pids():
        _terminate(pid, grace=_budget(6.0))

    # 4. 兜底：autorestart 已断，按端口收尾仍在监听的 backend
    # 端口可能被用户其它服务占用，只有命令行能证明属于 miloco 的才允许收。就绪档保持
    # 原样（尊重"就绪路径不动"）；未就绪档的 grace 已被压成≈0（事实 SIGKILL），必须先验。
    port_pid = _find_pid_by_port(cfg["server"]["url"])
    if port_pid and (ready or _is_miloco_backend_proc(port_pid)):
        _terminate(port_pid, grace=_budget(6.0))

    # 5. 清理运行时文件
    for f in (_supervisor_sock(), _supervisor_pid_file()):
        f.unlink(missing_ok=True)

    # 清理后端口仍被占用，却无 lsof/ss 可定位残留进程 → 明确报错退出，不静默假装已停
    if _is_port_in_use(cfg["server"]["url"]) and not _has_port_lookup_tool():
        print_result(
            {
                "error": f"端口仍被占用，且系统无 lsof / ss 可定位残留进程: {cfg['server']['url']}",
                "hint": "请安装 lsof 或 ss（iproute2）后重试，或手动 kill 占用该端口的进程",
            },
            pretty,
        )
        sys.exit(1)

    if not quiet:
        msg = "stopped" if acted else "not running"
        print_result({"code": 0, "message": msg, "pid": backend_pid}, pretty)


@service_group.command("restart")
@click.option("--pretty", is_flag=True)
@click.pass_context
def service_restart(ctx, pretty):
    """重启 Miloco Backend 服务。"""
    if _use_launchd():
        from miloco_cli.config import load_config

        _launchd_restart(load_config(), pretty)
        return

    if _supervisord_is_running():
        cmd = _server_cmd_or_exit(pretty)
        _generate_supervisor_conf(shlex.join(cmd))
        _supervisorctl("reread")
        _supervisorctl("update")
        result = _supervisorctl("restart", _PROGRAM_NAME)
        if result.returncode != 0:
            print_result(
                {"error": f"supervisorctl restart failed: {result.stdout.strip()}"},
                pretty,
            )
            sys.exit(1)

        from miloco_cli.config import load_config

        cfg = load_config()
        _wait_for_health(cfg, pretty, fatal_check=_supervisor_fatal)
        backend_pid = _resolve_backend_pid(cfg)
        print_result({"code": 0, "message": "restarted", "pid": backend_pid}, pretty)
    else:
        _do_stop(pretty=pretty, quiet=True)
        ctx.invoke(service_start, foreground=False, pretty=pretty)


@service_group.command("status")
@click.option("--pretty", is_flag=True)
def service_status(pretty):
    """查询服务进程状态（PID、端口、uptime）。"""
    from miloco_cli.config import load_config

    cfg = load_config()

    if _use_launchd():
        _launchd_status(cfg, pretty)
        return

    # 优先从 supervisor 查询
    if _supervisord_is_running():
        result = _supervisorctl("status", _PROGRAM_NAME)
        line = result.stdout.strip()
        parts = line.split()
        state = parts[1] if len(parts) > 1 else "UNKNOWN"
        # 格式: "miloco-backend   RUNNING   pid 12345, uptime 0:01:23"
        if state == "RUNNING":
            import re

            pid = None
            uptime_seconds = None
            m_pid = re.search(r"pid\s+(\d+)", line)
            if m_pid:
                pid = int(m_pid.group(1))
            m_uptime = re.search(r"uptime\s+(.+)", line)
            if m_uptime:
                uptime_seconds = _parse_uptime_seconds(m_uptime.group(1))

            print_result(
                {
                    "running": True,
                    "managed": True,
                    "pid": pid,
                    "uptime_seconds": uptime_seconds,
                    "log_file": _find_latest_log_str(),
                    **_stdio_log_field(),
                    "server": {"url": cfg["server"]["url"]},
                },
                pretty,
            )
            return
        else:
            print_result(
                {
                    "running": False,
                    "managed": True,
                    "supervisor_state": state,
                    "log_file": _find_latest_log_str(),
                    **_stdio_log_field(),
                },
                pretty,
            )
            return

    # 兜底：通过端口找非托管进程
    managed = False
    pid = _find_pid_by_port(cfg["server"]["url"])
    if not pid:
        print_result({"running": False}, pretty)
        return

    uptime_seconds = _process_uptime_seconds(pid)

    print_result(
        {
            "running": True,
            "managed": managed,
            "pid": pid,
            "uptime_seconds": uptime_seconds,
            "log_file": _find_latest_log_str(),
            **_stdio_log_field(),
            "server": {"url": cfg["server"]["url"]},
        },
        pretty,
    )


@service_group.command("kill")
@click.option("--pretty", is_flag=True)
def service_kill(pretty):
    """强制杀掉所有 supervisord 守护进程与残留 backend，清运行时文件（脏状态逃生舱）。"""
    from miloco_cli.config import load_config

    cfg = load_config()

    if _use_launchd():
        _launchd_kill(cfg, pretty)
        return

    killed_supervisord: list[int] = []
    killed_backend: list[int] = []

    # 先杀全部 supervisord（断 autorestart），再按端口收尾残留 backend
    for pid in _find_supervisord_pids():
        _terminate(pid)
        killed_supervisord.append(pid)
    port_pid = _find_pid_by_port(cfg["server"]["url"])
    if port_pid:
        _terminate(port_pid)
        killed_backend.append(port_pid)

    removed: list[str] = []
    for f in (_supervisor_sock(), _supervisor_pid_file()):
        if f.exists():
            f.unlink(missing_ok=True)
            removed.append(str(f))

    # 清理后端口仍被占用，却无 lsof/ss 可定位残留进程 → 明确报错退出
    if _is_port_in_use(cfg["server"]["url"]) and not _has_port_lookup_tool():
        print_result(
            {
                "error": f"端口仍被占用，且系统无 lsof / ss 可定位残留进程: {cfg['server']['url']}",
                "hint": "请安装 lsof 或 ss（iproute2）后重试，或手动 kill 占用该端口的进程",
            },
            pretty,
        )
        sys.exit(1)

    print_result(
        {
            "code": 0,
            "message": "cleaned",
            "killed_supervisord": killed_supervisord,
            "killed_backend": killed_backend,
            "removed": removed,
        },
        pretty,
    )


@service_group.command("logs")
@click.option("--follow", "-f", is_flag=True, help="持续跟踪日志（类似 tail -f）")
@click.option("--lines", "-n", default=50, show_default=True, help="显示最后 N 行")
@click.option(
    "--source",
    type=click.Choice(["auto", "backend", "stdio"]),
    default="auto",
    show_default=True,
    help="看哪个日志：auto=主日志优先，缺失时兜底 launchd 的 stdio 日志",
)
def service_logs(follow, lines, source):
    """查看服务日志。

    ``auto`` 下主日志优先,不存在时兜底到 ``launchd-stdio.log`` —— 后端没走到接管
    stdio 那一步时,它是唯一线索。
    """
    log_dir = _log_dir()
    if not log_dir.exists():
        click.echo(f"log dir not found: {log_dir}", err=True)
        sys.exit(1)

    stdio = _launchd_stdio_path()
    backend = _find_latest_log()

    if source == "stdio":
        if not stdio.exists():
            click.echo(f"no launchd stdio log: {stdio}", err=True)
            sys.exit(1)
        chosen = stdio
    elif source == "backend":
        if backend is None:
            click.echo(f"no backend log in {log_dir}", err=True)
            sys.exit(1)
        chosen = backend
    elif backend is not None:
        chosen = backend
        # 只提示、不换文件——静默换文件比给一个陈旧的已知文件更意外。
        if _stdio_newer_than_backend(backend, stdio):
            click.echo(
                f"提示：{stdio.name} 比主日志更新，后端可能崩在接管 stdio 之前；"
                "看那一段：miloco-cli service logs --source stdio",
                err=True,
            )
    elif stdio.exists():
        chosen = stdio
        click.echo(
            "miloco-backend.log 不存在（后端没走到接管 stdio 那一步），"
            f"改看 launchd 兜底日志：{stdio}",
            err=True,
        )
    else:
        click.echo(f"no backend log in {log_dir}", err=True)
        sys.exit(1)

    cmd = ["tail", f"-n{lines}"]
    if follow:
        # -F 而非 -f:主日志现在是 rename 式轮转(每 10MB 一次,log_rotation.py)。
        # -f 跟随的是已打开的 fd,轮转后 tail 继续读被改名的旧 inode,新文件的输出
        # 再也看不到 —— 用户盯着的「实时日志」静默冻结。-F 按**名字**跟随并在文件
        # 被替换时重开(BSD/GNU tail 都支持)。兜底日志是原地截断,-F 同样跟得住。
        cmd.append("-F")
    cmd.append(str(chosen))

    os.execvp("tail", cmd)

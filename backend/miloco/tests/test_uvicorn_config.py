"""uvicorn 启动配置的关停契约。"""

from __future__ import annotations

import pytest
from miloco.config import reset_settings
from miloco.utils import uvicorn as uvicorn_utils


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """每个用例独立 $MILOCO_HOME，避免读到用户真实 config.json。"""
    monkeypatch.setenv("MILOCO_HOME", str(tmp_path))
    reset_settings()
    yield
    reset_settings()


def test_graceful_shutdown_is_bounded():
    """SIGTERM 后等在途请求必须有上限。

    uvicorn 默认 timeout_graceful_shutdown=None = 无限等：只要有一条 SSE / 长请求
    不结束，就永远走不到 lifespan shutdown，感知管线不被取消；launchd 只收启动器，
    重启后 python 会变成继续烧 CPU、抢摄像头的孤儿。
    """
    assert uvicorn_utils._GRACEFUL_SHUTDOWN_TIMEOUT_S > 0

    cfg = uvicorn_utils.get_uvicorn_config()

    assert (
        cfg["timeout_graceful_shutdown"] == uvicorn_utils._GRACEFUL_SHUTDOWN_TIMEOUT_S
    )

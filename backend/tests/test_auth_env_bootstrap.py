from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from app import config as app_config
from app.config import Settings


@pytest.fixture(autouse=True)
def isolated_auth_store(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[tuple[ModuleType, Path, Path]]:
    monkeypatch.setattr(app_config.settings, "data_dir", tmp_path)
    from app.services import auth

    auth_path = tmp_path / "user_data" / "auth.json"
    env_path = tmp_path / ".env"
    monkeypatch.setattr(app_config, "_ENV_FILE", env_path)
    monkeypatch.setattr(app_config.settings, "auth_password", "")
    auth._sessions.clear()
    auth._configured_cache = None
    yield auth, auth_path, env_path
    auth._sessions.clear()
    auth._configured_cache = None


def test_bootstrap_recovers_compose_interpolated_password_from_raw_env(
    isolated_auth_store: tuple[ModuleType, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    auth, auth_path, env_path = isolated_auth_store
    password = "pw${special}-secret"
    env_path.write_text(
        f"AUTH_PASSWORD={password}\nDATA_DIR={tmp_path}\n",
        encoding="utf-8",
    )
    configured = Settings(_env_file=env_path)
    configured.auth_password = "pw-secret"  # 模拟 Compose 将未定义的 ${special} 插值为空串
    monkeypatch.setattr(app_config, "settings", configured)

    assert auth.bootstrap_from_env() is True
    assert auth_path.exists()
    assert password not in auth_path.read_text(encoding="utf-8")
    assert auth.verify_and_create_session(auth.DEFAULT_USERNAME, password) is not None
    assert auth.verify_and_create_session(auth.DEFAULT_USERNAME, "pw-secret") is None


def test_bootstrap_same_password_keeps_file_and_sessions(
    isolated_auth_store: tuple[ModuleType, Path, Path],
) -> None:
    """密码与 .env 一致时 bootstrap 幂等: 不重写 auth.json、不清会话。

    当前设计以 .env 为唯一真值源, 改密码会覆盖 auth.json; 但若值未变,
    必须无副作用, 否则每次重启都会踢掉所有在线用户。
    """
    auth, auth_path, env_path = isolated_auth_store
    auth.set_password(auth.DEFAULT_USERNAME, "web-managed-secret")
    token = auth.verify_and_create_session(auth.DEFAULT_USERNAME, "web-managed-secret")
    assert token is not None
    # 建会话会持久化 token, 基准快照须在其之后取
    before = auth_path.read_bytes()
    env_path.write_text("AUTH_PASSWORD=web-managed-secret\n", encoding="utf-8")
    app_config.settings.auth_password = "web-managed-secret"

    assert auth.bootstrap_from_env() is False
    assert auth_path.read_bytes() == before
    assert auth.is_valid_session(token) is True
    assert auth.verify_and_create_session(auth.DEFAULT_USERNAME, "web-managed-secret") is not None

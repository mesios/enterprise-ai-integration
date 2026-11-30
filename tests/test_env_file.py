"""The .env loader must pick up edits without a restart and survive Windows encodings."""

import os

from src.config import load_env_file


def test_edit_is_picked_up_without_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("ZZ_TEST_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("ZZ_TEST_KEY=\n", encoding="utf-8")
    load_env_file(env)
    assert os.environ["ZZ_TEST_KEY"] == ""
    env.write_text("ZZ_TEST_KEY=sk-ant-new\n", encoding="utf-8")
    load_env_file(env)
    assert os.environ["ZZ_TEST_KEY"] == "sk-ant-new"
    monkeypatch.delenv("ZZ_TEST_KEY")


def test_real_environment_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("ZZ_REAL_KEY", "from-shell")
    env = tmp_path / ".env"
    env.write_text("ZZ_REAL_KEY=from-file\n", encoding="utf-8")
    load_env_file(env)
    assert os.environ["ZZ_REAL_KEY"] == "from-shell"


def test_bom_utf16_quotes_and_spaces(tmp_path, monkeypatch):
    for name in ("ZZ_A", "ZZ_B"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_bytes("ZZ_A = 'sk-ant-a'\n".encode("utf-8-sig"))
    load_env_file(env)
    assert os.environ["ZZ_A"] == "sk-ant-a"
    env.write_bytes('export ZZ_B="sk-ant-b"\r\n'.encode("utf-16"))
    load_env_file(env)
    assert os.environ["ZZ_B"] == "sk-ant-b"
    monkeypatch.delenv("ZZ_A")
    monkeypatch.delenv("ZZ_B")

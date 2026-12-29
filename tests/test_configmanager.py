import io
import logging
import os
import pytest

from agesuta.configmanager import ConfigManager


def make_manager(tmp_path, default_dic, type_dic=None, filename="cfg.ini"):
    cfg_path = str(tmp_path / filename)
    return ConfigManager(default_dic, type_dic, config_path=cfg_path)


def test_init_creates_file_with_type_conversion(tmp_path):
    default_dic = {"debug": "true", "count": "5", "name": "app"}
    type_dic = {"debug": bool, "count": int}
    cm = make_manager(tmp_path, default_dic, type_dic)

    assert os.path.exists(cm.config_path)
    assert cm.get("debug") is True
    assert cm.get("count") == 5
    assert cm.get("name") == "app"


def test_get_default_override(tmp_path):
    cm = make_manager(tmp_path, {"name": "app"})
    assert cm.get("missing") is None
    assert cm.get("missing", "fallback") == "fallback"


def test_set_with_valid_and_invalid_conversion(tmp_path):
    default_dic = {"count": "5"}
    type_dic = {"count": int}
    cm = make_manager(tmp_path, default_dic, type_dic)

    cm.set("count", "10")
    assert cm.get("count") == 10

    cm.set("count", "not_an_int")
    assert cm.get("count") == 10  # 変換失敗時は変更されない

    cm.set("count", 20)
    assert cm.get("count") == 20


def test_convert_value_bool_int_float_str(tmp_path):
    cm = make_manager(tmp_path, {"name": "app"})

    assert cm._convert_value("true", bool, "x", False) is True
    assert cm._convert_value("no", bool, "x", False) is False
    assert cm._convert_value("invalid_bool", bool, "x", "FALLBACK") == "FALLBACK"

    assert cm._convert_value("123", int, "x", 0) == 123
    assert cm._convert_value("abc", int, "x", 99) == 99

    assert cm._convert_value("1.5", float, "x", 0.0) == 1.5

    assert cm._convert_value("hello", str, "x", "def") == "hello"


def test_allget_returns_independent_copy(tmp_path):
    default_dic = {"count": "5"}
    type_dic = {"count": int}
    cm = make_manager(tmp_path, default_dic, type_dic)

    snapshot = cm.allget()
    snapshot["count"] = 0
    assert cm.get("count") != 0


def test_env_var_override_on_reload(tmp_path, monkeypatch):
    cm = make_manager(tmp_path, {"name": "app"}, filename="cfg2.ini")
    assert cm.get("name") == "app"

    monkeypatch.setenv("NAME", "env_name")
    cm.reload()

    assert cm.get("name") == "env_name"


# --- T-298: 設定値を平文でログへ出さない ---
# 2026-09-08 の再現: ConfigManager を CustomLogger.log_main() より先に作ると、
# マスク付きのハンドラがまだ無いため、型変換失敗の WARNING が生の値のまま
# 出力された（Python の lastResort ハンドラ経由）。ここでは「マスクを通らない
# ハンドラ」を直接つないだロガーを渡し、ハンドラの構成に依らず ConfigManager
# 自身が伏せているかを確かめる。値はすべて架空。

# 字のまま書くと GitHub の秘密検出に本物の鍵として止められるため、接頭辞を分けて連結する
_FAKE_SLACK = "xoxb-" + "0000000000-0000000000000-FAKEFAKEFAKEFAKEFAKEFAKE"
_FAKE_CF = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789-_Ab"
_FAKE_PASSWORD = "Pa55-word-FAKE"


def _plain_logger(name):
    """マスク処理を一切持たないハンドラだけをつないだロガーと、出力先を返す。"""
    stream = io.StringIO()
    logger = logging.getLogger(f"test_t298.{name}")
    logger.handlers.clear()
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger, stream


def _write_ini(path, pairs):
    with open(path, "w", encoding="utf-8") as f:
        f.write("[DEFAULT]\n")
        for k, v in pairs.items():
            f.write(f"{k} = {v}\n")


def test_type_conversion_failure_does_not_log_raw_value(tmp_path):
    """09-08 の再現形: 型変換に失敗した秘密の値が WARNING に生で出ない"""
    logger, stream = _plain_logger("convert")
    cfg = tmp_path / "cfg.ini"
    _write_ini(cfg, {"slack_token": _FAKE_SLACK})
    cm = ConfigManager(
        {"slack_token": "0"},
        {"slack_token": int},
        config_path=str(cfg),
        logger_instance=logger,
    )
    out = stream.getvalue()
    assert "型変換失敗" in out, "前提の WARNING が出ていない"
    assert _FAKE_SLACK not in out, "型変換失敗のログに生の値が出ている"
    assert cm.get("slack_token") == 0


def test_unprefixed_secret_values_are_not_logged_on_any_path(tmp_path, monkeypatch):
    """接頭辞のない値（Cloudflare 形式・パスワード）も、どの経路のログにも生で出ない"""
    logger, stream = _plain_logger("paths")
    cfg = tmp_path / "cfg.ini"
    _write_ini(cfg, {"CLOUDFLARE_API_TOKEN": _FAKE_CF, "app_password": "x"})
    cm = ConfigManager(
        {"CLOUDFLARE_API_TOKEN": "", "app_password": "", "name": "app"},
        config_path=str(cfg),
        logger_instance=logger,
    )
    # 環境変数による上書き・再読込・メモリ上での set()・保存の各経路
    monkeypatch.setenv("APP_PASSWORD", _FAKE_PASSWORD)
    cm.reload()
    cm.set("CLOUDFLARE_API_TOKEN", _FAKE_CF[::-1])
    cm.save()

    out = stream.getvalue()
    assert "CLOUDFLARE_API_TOKEN" in out, "前提のログが出ていない"
    assert _FAKE_CF not in out
    assert _FAKE_CF[::-1] not in out
    assert _FAKE_PASSWORD not in out
    # 値そのものは正しく読めている（伏せるのはログだけ）
    assert cm.get("app_password") == _FAKE_PASSWORD
    assert cm.get("CLOUDFLARE_API_TOKEN") == _FAKE_CF[::-1]


def test_secret_key_inside_non_secret_named_item_is_masked(tmp_path):
    """項目名が秘密らしくなくても、値が既知の形式ならログでは伏せる"""
    logger, stream = _plain_logger("shape")
    cfg = tmp_path / "cfg.ini"
    _write_ini(cfg, {"notify": _FAKE_SLACK})
    ConfigManager({"notify": ""}, config_path=str(cfg), logger_instance=logger)
    assert _FAKE_SLACK not in stream.getvalue()


def test_non_secret_values_are_still_logged(tmp_path):
    """秘密でない値は従来どおりログに出る（調査に使えることを保つ）"""
    logger, stream = _plain_logger("plain")
    cfg = tmp_path / "cfg.ini"
    _write_ini(cfg, {"name": "my_app_name"})
    ConfigManager({"name": "app"}, config_path=str(cfg), logger_instance=logger)
    assert "my_app_name" in stream.getvalue()

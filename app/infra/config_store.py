"""配置读写与校验（infra 层）。

职责：
- 以 config/settings.default.json 为出厂默认，用户 config/settings.json 为覆盖层。
- 深合并：用户只写差异项，缺省项回退默认。
- 健壮性：用户配置损坏时自动备份为 .bak 并回退默认；删除用户配置可重建。
- 路径覆盖在加载后立即推送给 app.infra.paths，使路径解析与配置联动。
- 变更通过 subscribe 通知（业务层可用，UI 层不必长轮询配置）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from app.infra import paths

__all__ = ["ConfigStore", "ConfigError", "get_config", "reset_config"]

# 旧版出厂默认误把 API 模型名当成界面名写进配置，装载时纠正成界面显示名。
_LEGACY_NOTE_MODELS = {"deepseek-chat", "deepseek chat", "deepseek_chat"}

# 进程内共享的配置实例。infra/services 各模块都通过 get_config() 取，
# 避免每个模块各造一个 ConfigStore 反复读盘、也避免路径覆盖被互相冲掉。
_shared: "ConfigStore | None" = None


def get_config() -> "ConfigStore":
    global _shared
    if _shared is None:
        _shared = ConfigStore()
    return _shared


def reset_config() -> None:
    """丢弃共享实例（测试用，或配置文件被外部改动后强制重载）。"""
    global _shared
    _shared = None


class ConfigError(Exception):
    """配置加载/解析失败。"""


class ConfigStore:
    def __init__(self, user_file: Path | None = None, default_file: Path | None = None) -> None:
        self._default_file = Path(default_file) if default_file else paths.default_settings_file()
        self._user_file = Path(user_file) if user_file else paths.settings_file()
        self._data: dict[str, Any] = {}
        self._listeners: list[Callable[[dict], None]] = []
        self.load()

    # ── 加载 ──────────────────────────────────────────
    def load(self) -> None:
        defaults = self._read_json(self._default_file, required=True)
        user: dict[str, Any] = {}
        if self._user_file.exists():
            try:
                user = self._read_json(self._user_file, required=False)
            except Exception:
                # 坏文件：备份后回退默认
                self._backup_corrupt(self._user_file)
                user = {}
        self._data = self._deep_merge(defaults, user)
        self._normalize_note_model(defaults)
        self._push_paths()

    def _normalize_note_model(self, defaults: dict[str, Any]) -> None:
        """把老配置里遗留的 API 模型名纠正为界面显示名。只改内存，不写用户文件。"""
        note = self._data.get("note")
        if not isinstance(note, dict):
            return
        cur = str(note.get("model") or "").strip()
        if cur.lower() not in _LEGACY_NOTE_MODELS:
            return
        want = str(((defaults.get("note") or {}).get("model")) or "").strip()
        if want:
            note["model"] = want

    def _push_paths(self) -> None:
        overrides = self._data.get("paths", {})
        paths.set_overrides(overrides)

    # ── 读取 ──────────────────────────────────────────
    def get(self, key: str, default: Any = None) -> Any:
        """支持点路径，如 "update.auto_check"。"""
        cur: Any = self._data
        for part in key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur

    def as_dict(self) -> dict[str, Any]:
        return dict(self._data)

    # ── 写入 ──────────────────────────────────────────
    def set(self, key: str, value: Any) -> None:
        parts = key.split(".")
        cur = self._data
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value
        self._save_user()
        self._push_paths()
        self._notify()

    def update(self, mapping: dict[str, Any]) -> None:
        self._deep_merge_inplace(self._data, mapping)
        self._save_user()
        self._push_paths()
        self._notify()

    def reset(self) -> None:
        """删除用户配置并重建为默认。"""
        if self._user_file.exists():
            self._user_file.unlink()
        self.load()

    # ── 订阅 ──────────────────────────────────────────
    def subscribe(self, cb: Callable[[dict], None]) -> None:
        self._listeners.append(cb)

    def _notify(self) -> None:
        for cb in self._listeners:
            cb(self._data)

    # ── 内部 ──────────────────────────────────────────
    def _save_user(self) -> None:
        self._user_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._user_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._user_file)  # 原子写，避免半截文件

    @staticmethod
    def _backup_corrupt(path: Path) -> None:
        if path.exists():
            bak = path.with_name(path.name + ".bak")
            try:
                path.replace(bak)
            except OSError:
                pass

    @staticmethod
    def _read_json(path: Path, required: bool) -> dict[str, Any]:
        if not path.exists():
            if required:
                raise ConfigError(f"缺失默认配置: {path}")
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            if required:
                raise ConfigError(f"默认配置损坏: {e}") from e
            raise

    @staticmethod
    def _deep_merge(base: dict, override: dict) -> dict:
        out = dict(base)
        for k, v in override.items():
            if k in out and isinstance(out[k], dict) and isinstance(v, dict):
                out[k] = ConfigStore._deep_merge(out[k], v)
            else:
                out[k] = v
        return out

    @staticmethod
    def _deep_merge_inplace(base: dict, override: dict) -> None:
        for k, v in override.items():
            if k in base and isinstance(base[k], dict) and isinstance(v, dict):
                ConfigStore._deep_merge_inplace(base[k], v)
            else:
                base[k] = v

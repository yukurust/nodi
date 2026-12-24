"""macOS owns the login item. Never register it during startup or refresh."""

from __future__ import annotations

import plistlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DESCRIPTION = "Macにログインすると自動的に起動します"
SETTINGS = "システム設定の「一般」→「ログイン項目と機能拡張」を確認してください"


@dataclass(frozen=True)
class LoginState:
    enabled: bool = False
    editable: bool = True
    message: str = ""


def _main_service() -> Any:
    from Foundation import NSBundle
    from ServiceManagement import SMAppService

    if NSBundle.mainBundle().bundleIdentifier() != "com.yukurust.nodi":
        return None  # Never register Python or a development host.
    return SMAppService.mainAppService()


def _launch_agents(directory: Path):
    for path in directory.glob("*.plist"):
        try:
            with path.open("rb") as stream:
                data = plistlib.load(stream)
        except (OSError, ValueError, plistlib.InvalidFileException):
            continue
        if not isinstance(data, dict) or not (data.get("RunAtLoad") or data.get("KeepAlive")):
            continue
        args = data.get("ProgramArguments", [])
        if not isinstance(args, list):
            continue
        commands = [data.get("Program"), *args]
        if any(
            isinstance(arg, str)
            and (
                arg.endswith("/Nodi.app/Contents/MacOS/Nodi")
                or arg.endswith("/Nodi.app")
                or arg in ("com.yukurust.nodi", "Nodi", "Nodi.app")
            )
            for arg in commands
        ):
            yield path


def _legacy_state() -> LoginState | None:
    from Foundation import NSURL
    from ServiceManagement import SMAppService

    for directory in (Path.home() / "Library/LaunchAgents", Path("/Library/LaunchAgents")):
        for path in _launch_agents(directory):
            url = NSURL.fileURLWithPath_(str(path))
            status = SMAppService.statusForLegacyURL_(url)
            return LoginState(status == 1, False, "既存の LaunchAgent で管理されています")
    return None


class SessionItems:
    """Compatibility path for ad-hoc bundles returning SMAppServiceStatusNotFound."""

    def __init__(self):
        import CoreServices as cs
        from Foundation import NSBundle

        self.cs = cs
        self.url = NSBundle.mainBundle().bundleURL()
        self.items = cs.LSSharedFileListCreate(None, cs.kLSSharedFileListSessionLoginItems, None)
        if self.items is None:
            raise RuntimeError("Login items unavailable")

    def find(self):
        cs = self.cs
        items, _ = cs.LSSharedFileListCopySnapshot(self.items, None)
        if items is None:
            raise RuntimeError("Login items unavailable")
        flags = cs.kLSSharedFileListDoNotMountVolumes | cs.kLSSharedFileListNoUserInteraction
        for item in items:
            url, _ = cs.LSSharedFileListItemCopyResolvedURL(item, flags, None)
            if (
                url
                and url.URLByResolvingSymlinksInPath() == self.url.URLByResolvingSymlinksInPath()
            ):
                return item
        return None

    def change(self, existing: Any) -> None:
        cs = self.cs
        if existing is None:
            cs.LSSharedFileListInsertItemURL(
                self.items, cs.kLSSharedFileListItemLast, None, None, self.url, None, None
            )
        else:
            cs.LSSharedFileListItemRemove(self.items, existing)


def login_item(
    enabled: bool | None = None,
    *,
    service_factory: Callable[[], Any] = _main_service,
    session_factory: Callable[[], Any] = SessionItems,
    legacy: Callable[[], LoginState | None] = _legacy_state,
) -> LoginState:
    """Read before every explicit change and reconcile against macOS afterwards."""
    try:
        service = service_factory()
        if service is None:
            return LoginState(False, False, "アプリケーションフォルダの Nodi.app で設定できます")
        status = service.status()
        if status in (0, 3):
            if (existing := legacy()) is not None:
                return existing
            session = session_factory()
            item = session.find()
            if status == 3 or item is not None:
                active = item is not None
                if enabled is not None and enabled != active:
                    try:
                        session.change(item)
                    except Exception:
                        pass  # Always read back the state, including partial failures.
                    active = session.find() is not None
                    if active != enabled:
                        return LoginState(active, True, "変更できませんでした。" + SETTINGS)
                return LoginState(active)
        failed = False
        if status in (0, 1) and enabled is not None and enabled != (status == 1):
            try:
                if enabled:
                    ok, _ = service.registerAndReturnError_(None)
                else:
                    ok, _ = service.unregisterAndReturnError_(None)
                failed = not ok
            except Exception:
                failed = True
            status = service.status()
            failed |= enabled != (status == 1)
        if status == 2:
            return LoginState(False, False, "承認待ちです。" + SETTINGS)
        if status not in (0, 1):
            return LoginState(False, False, "アプリケーションフォルダの Nodi.app を開いてください")
        if failed:
            return LoginState(status == 1, True, "変更できませんでした。" + SETTINGS)
        return LoginState(status == 1)
    except Exception:
        return LoginState(False, False, "状態を取得できませんでした。" + SETTINGS)

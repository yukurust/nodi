import plistlib
from types import SimpleNamespace

import pytest

from nodi.login_item import DESCRIPTION, LoginState, _launch_agents, login_item


class Session:
    item = None

    def find(self):
        return self.item

    def change(self, item):
        self.item = object() if item is None else None


class Service:
    def __init__(self, status=0):
        self.value = status
        self.calls = []
        self.session = Session()

    def status(self):
        return self.value

    def registerAndReturnError_(self, _):
        self.calls.append(True)
        self.value = 1
        return True, None

    def unregisterAndReturnError_(self, _):
        self.calls.append(False)
        self.value = 0
        return True, None

    def update(self, enabled=None):
        return login_item(
            enabled,
            service_factory=lambda: self,
            legacy=lambda: None,
            session_factory=lambda: self.session,
        )


def test_login_item_only_changes_on_explicit_transition():
    service = Service()
    assert service.update() == LoginState(False)
    assert service.update(False) == LoginState(False)
    assert service.calls == []
    assert service.update(True) == LoginState(True)
    assert service.update() == service.update(True) == LoginState(True)
    assert service.update(False) == LoginState(False)
    assert service.calls == [True, False]


def test_pending_failed_and_unavailable():
    service = Service(2)
    result = service.update(True)
    assert not result.editable and "承認待ち" in result.message
    assert service.calls == []
    service.value = 0
    service.registerAndReturnError_ = lambda _: (False, "failed")
    result = service.update(True)
    assert not result.enabled and "変更できません" in result.message
    service.value = 1
    service.unregisterAndReturnError_ = lambda _: 1 / 0
    result = service.update(False)
    assert result.enabled and "変更できません" in result.message
    service.value = 3
    assert service.update(True).enabled
    assert service.update().enabled
    service.value = 0
    assert service.update(True).enabled  # Existing session item, no second registration.
    assert not service.update(False).enabled
    assert not service.calls
    service.value = 3
    service.session.change = lambda _: None
    assert "変更できません" in service.update(True).message
    assert not login_item(True, service_factory=lambda: None).editable


def test_legacy_agent_prevents_duplicate_registration(tmp_path):
    path = tmp_path / "custom.plist"
    path.write_bytes(
        plistlib.dumps(
            {
                "RunAtLoad": True,
                "ProgramArguments": ["/usr/bin/open", "-a", "Nodi"],
            }
        )
    )
    (tmp_path / "invalid.plist").write_bytes(b"invalid")
    assert list(_launch_agents(tmp_path)) == [path]
    service = Service()
    existing = LoginState(True, False, "managed")
    for request in (None, True, False):
        assert (
            login_item(request, service_factory=lambda: service, legacy=lambda: existing)
            == existing
        )
    assert service.calls == []


def test_offscreen_login_switch_keyboard_and_refresh():
    appkit = pytest.importorskip("AppKit")
    from nodi.main_window import create_main_window
    from nodi.ui_model import WindowActions

    appkit.NSApplication.sharedApplication()
    service = Service()

    def noop(*args):
        pass

    window = create_main_window(
        WindowActions(
            toggle_pause=noop,
            set_magnet=noop,
            set_guard=noop,
            set_fine_mode=noop,
            simple_calibrate=noop,
            recenter=noop,
            full_calibrate=noop,
            reload_config=noop,
            open_config=noop,
            quit=noop,
            open_privacy_settings=noop,
            open_project=noop,
            login_item=service.update,
        )
    )
    window.select_page("preparation")
    window.windowDidBecomeKey_(None)
    switch = window._switches["login"][0]
    caption = window._switch_captions["login"][0]
    assert caption.stringValue() == DESCRIPTION
    assert not switch.is_on()
    for key, enabled in ((49, True), (36, False)):
        switch.keyDown_(SimpleNamespace(keyCode=lambda key=key: key))
        assert switch.is_on() is enabled
    service.value = 2
    window.windowDidBecomeKey_(None)
    assert not switch.isEnabled() and "承認待ち" in caption.stringValue()
    service.value = 1
    window.windowDidBecomeKey_(None)
    assert switch.is_on() and switch.isEnabled() and caption.stringValue() == DESCRIPTION
    assert service.calls == [True, False]

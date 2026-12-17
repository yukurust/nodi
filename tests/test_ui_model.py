"""Pure presentation logic for the GUI: state texts, status rows, permissions, snapshot."""

from dataclasses import replace

import pytest

from nodi.config import Config
from nodi.controller import State
from nodi.permissions import PermissionSnapshot, privacy_settings_url
from nodi.ui_model import (
    SIDEBAR_CATEGORIES,
    TONE_ACTIVE,
    TONE_ERROR,
    TONE_MUTED,
    TONE_NORMAL,
    TONE_WARNING,
    build_window_snapshot,
    filter_sidebar_categories,
    header_info,
    menu_bar_symbol,
    permission_rows,
    status_rows,
    translate_calibration_status,
    translate_camera_notice,
    translate_prompt,
)


class StubController:
    def __init__(self, **overrides):
        self.state = State.RUNNING
        self.status = "Running"
        self.calibration_status = "Calibration: saved"
        self.magnet_status = "Magnet: on (0 nearby)"
        self.cornix_status = "Cornix: on"
        self.cornix_unlock_hint = "A + S"
        self.fine_status = "Fine: off"
        self.light_status = "Light: 103 lux"
        self.input_guard_status = "Guard: on (2s)"
        self.magnet_enabled = True
        self.fine_active = False
        self.fine_requested = False
        self.config = Config()
        for key, value in overrides.items():
            setattr(self, key, value)


def _rows(controller, **kwargs):
    return {row.key: row for row in status_rows(controller, **kwargs)}


def test_header_running_and_waiting():
    running = header_info(StubController())
    assert running.title == "動いています"
    assert running.tone == TONE_NORMAL
    assert running.symbol == "checkmark.circle.fill"
    assert running.state_key == "running"
    assert running.button_title == "一時停止"
    assert running.button_symbol == "pause.fill"
    assert running.button_enabled is True
    assert running.pause_hotkey == "⌃⌥⌘H"
    assert "カーソルをやさしく動かして" in running.detail

    waiting = header_info(StubController(status="Waiting for stable face…"))
    assert waiting.title == "顔を確認しています"
    assert waiting.tone == TONE_ACTIVE
    assert waiting.symbol == "person.crop.circle"
    assert "少しお待ち" in waiting.detail
    assert waiting.button_enabled is True


def test_header_paused_offers_resume_button():
    paused = header_info(StubController(state=State.PAUSED, status="Paused"))
    assert paused.title == "一時停止中です"
    assert paused.tone == TONE_WARNING
    assert paused.symbol == "pause.circle.fill"
    assert paused.state_key == "paused"
    assert paused.button_title == "再開"
    assert paused.button_symbol == "play.fill"
    assert paused.button_enabled is True
    assert "元の位置から続き" in paused.detail


@pytest.mark.parametrize(
    ("state", "status", "title", "symbol", "detail_part", "enabled"),
    [
        (
            State.DARK_PAUSED,
            "Paused: too dark (12 lux)",
            "画面が暗いため休んでいます",
            "moon.fill",
            "明るくなると自動で再開します",
            True,
        ),
        (
            State.DARK_PAUSED,
            "Paused: too dark",
            "画面が暗いため休んでいます",
            "moon.fill",
            "明るくなると自動で再開します",
            True,
        ),
        (
            State.INPUT_GUARDED,
            "Paused: other input",
            "操作を検知して一時停止中です",
            "hand.point.up.left.fill",
            "手を離すと、自動で再開します",
            True,
        ),
        (
            State.FACE_LOST,
            "No face (waiting)",
            "顔が見つかりません",
            "person.crop.circle.badge.questionmark",
            "カメラに顔",
            True,
        ),
        (
            State.CALIBRATING,
            "Calibrating 3/5: Turn your head to look at the LEFT edge",
            "位置合わせ中です",
            "viewfinder",
            "3/5 — 画面の左端を見てください",
            False,
        ),
        (
            State.SIMPLE_CALIBRATING,
            "Simple calibrating: Look at the CENTER of the screen",
            "位置合わせ中です",
            "viewfinder",
            "画面中央を見てください",
            False,
        ),
        (
            State.RECENTERING,
            "Recentering: Look at the CENTER of the screen",
            "位置合わせ中です",
            "viewfinder",
            "画面中央を見てください",
            False,
        ),
    ],
)
def test_header_state_mapping(state, status, title, symbol, detail_part, enabled):
    info = header_info(StubController(state=state, status=status))
    assert info.title == title
    assert info.symbol == symbol
    assert detail_part in info.detail
    assert info.button_enabled is enabled
    assert info.state_key == state.value


def test_header_fatal_and_camera_notice():
    fatal = header_info(StubController(), fatal="boom\nsecond line")
    assert fatal.title == "停止しました"
    assert "問題が起きたため停止しました" in fatal.detail
    assert "boom" in fatal.detail
    assert fatal.tone == TONE_ERROR
    assert fatal.symbol == "exclamationmark.triangle.fill"
    assert fatal.state_key == "stopped"
    assert fatal.button_enabled is False

    notice = header_info(
        StubController(),
        notice="cannot open camera 0 (is camera access allowed for this terminal app?)",
    )
    assert notice.title == "動いています"
    assert "カメラ 0 を開けません" in notice.detail
    assert "カメラの許可" in notice.detail
    assert notice.tone == TONE_WARNING
    assert notice.symbol == "video.slash.fill"


def test_translate_helpers():
    assert translate_prompt("Tilt your head to look at the TOP edge") == "画面上端を見てください"
    assert translate_prompt("unknown prompt") == "unknown prompt"
    assert translate_calibration_status("Auto-recenter: waiting for stable face…") == (
        "顔が安定するのを待っています"
    )
    assert translate_calibration_status("Recentering: Look at the CENTER of the screen") == (
        "画面中央を見てください"
    )
    assert translate_camera_notice("camera opened but delivers no frames") == (
        "カメラは開きましたが映像が届きません（許可、または他のアプリが使用中か確認してください）"
    )
    assert translate_camera_notice("something else\nmore") == "something else"


def test_calibration_row_values():
    rows = _rows(StubController(calibration_status="Calibration: saved"))
    assert rows["calibration"].value == "保存済み"
    rows = _rows(StubController(calibration_status="Calibration: default"))
    assert rows["calibration"].value == "未設定"
    rows = _rows(StubController(calibration_status="Calibration: last simple 12:34:56"))
    assert rows["calibration"].value == "かんたん位置合わせ（12:34:56）"
    rows = _rows(StubController(calibration_status="Calibration: last recenter 01:02:03"))
    assert rows["calibration"].value == "中央に戻す（01:02:03）"


@pytest.mark.parametrize(
    ("raw", "value", "tone", "symbol"),
    [
        ("Light: off", "オフ", TONE_MUTED, "sun.max"),
        (
            "⚠️ Light: unavailable (sensor not found)",
            "利用できません（sensor not found）",
            TONE_WARNING,
            "sun.max",
        ),
        ("Light: starting…", "計測中…", TONE_NORMAL, "sun.max"),
        ("Light: 103 lux", "103 lux", TONE_NORMAL, "sun.max"),
        ("Light: 12 lux (too dark)", "12 lux（暗い）", TONE_WARNING, "sun.max"),
        ("Light: 35 lux (resumes at 45)", "35 lux（45 lux で再開）", TONE_WARNING, "sun.max"),
        ("Light: custom", "Light: custom", TONE_NORMAL, "sun.max"),
    ],
)
def test_light_row_values(raw, value, tone, symbol):
    row = _rows(StubController(light_status=raw))["light"]
    assert row.value == value
    assert row.tone == tone
    assert row.symbol == symbol


@pytest.mark.parametrize(
    ("raw", "hint", "value", "tone"),
    [
        ("Cornix: off", "A + S", "オフ", TONE_MUTED),
        ("Cornix: on", "A + S", "接続中", TONE_NORMAL),
        ("Cornix: on (fine key pressed)", "A + S", "接続中（微調整キー押下）", TONE_ACTIVE),
        ("Cornix: locked", "A + S", "ロック中（A + S で解除）", TONE_WARNING),
        ("Cornix: locked", "", "ロック中（解除待ち）", TONE_WARNING),
        ("⚠️ Cornix: on (not connected)", "A + S", "未接続（再接続中）", TONE_WARNING),
        ("⚠️ Cornix: on (hid error)", "A + S", "利用できません（hid error）", TONE_WARNING),
        ("Cornix: weird", "A + S", "Cornix: weird", TONE_NORMAL),
    ],
)
def test_cornix_row_values(raw, hint, value, tone):
    row = _rows(StubController(cornix_status=raw, cornix_unlock_hint=hint))["cornix"]
    assert row.value == value
    assert row.tone == tone


def test_fine_guard_and_magnet_rows():
    rows = _rows(StubController(fine_status="Fine: on"))
    assert rows["fine"].value == "オン"
    assert rows["fine"].tone == TONE_ACTIVE
    rows = _rows(StubController(fine_status="Fine: off"))
    assert rows["fine"].value == "オフ"
    assert rows["fine"].tone == TONE_MUTED

    guard_cases = [
        ("Guard: off", "オフ", TONE_MUTED),
        ("Guard: on (2s)", "オン（2s）", TONE_NORMAL),
        ("Guard: active (2s)", "作動中（2s）", TONE_WARNING),
        (
            "⚠️ Guard: unavailable (permission missing)",
            "利用できません（permission missing）",
            TONE_WARNING,
        ),
        ("Guard: odd", "Guard: odd", TONE_NORMAL),
    ]
    for raw, value, tone in guard_cases:
        row = _rows(StubController(input_guard_status=raw))["guard"]
        assert (row.value, row.tone) == (value, tone)

    magnet_cases = [
        ("Magnet: off", "オフ", TONE_MUTED),
        ("Magnet: on (0 nearby)", "オン（近くに 0 件）", TONE_NORMAL),
        ("Magnet: on, snapped (2 nearby)", "吸着中（近くに 2 件）", TONE_ACTIVE),
        (
            "⚠️ Magnet: on (no Accessibility permission)",
            "アクセシビリティの許可が必要です",
            TONE_WARNING,
        ),
        ("⚠️ Magnet: problem", "Magnet: problem", TONE_WARNING),
        ("Magnet: strange", "Magnet: strange", TONE_NORMAL),
    ]
    for raw, value, tone in magnet_cases:
        row = _rows(StubController(magnet_status=raw))["magnet"]
        assert (row.value, row.tone) == (value, tone)


def test_camera_face_row_values():
    assert _rows(StubController())["camera"].value == "正常"
    assert _rows(StubController(state=State.PAUSED))["camera"].value == "一時停止中"
    assert _rows(StubController(state=State.DARK_PAUSED))["camera"].value == "一時停止中"
    assert _rows(StubController(state=State.CALIBRATING))["camera"].value == "位置合わせ中"
    face = _rows(StubController(state=State.FACE_LOST))["camera"]
    assert face.value == "顔が見つかりません"
    assert face.tone == TONE_WARNING
    waiting = _rows(StubController(status="Waiting for stable face…"))["camera"]
    assert waiting.value == "顔を探しています"
    notice = _rows(StubController(), notice="cannot open camera 1 ...")["camera"]
    assert notice.value == "カメラを開けません"
    assert notice.tone == TONE_WARNING
    no_frames = _rows(StubController(), notice="camera opened but delivers no frames")["camera"]
    assert no_frames.value == "映像が届きません"
    other = _rows(StubController(), notice="boom")["camera"]
    assert other.value == "問題あり（詳細は上部）"
    fatal = _rows(StubController(), fatal="boom")["camera"]
    assert fatal.value == "停止しました"
    assert fatal.tone == TONE_ERROR


def test_permission_rows_map_states_and_urls():
    rows = {row.key: row for row in permission_rows(PermissionSnapshot())}
    assert rows["camera"].value == "確認できません"
    assert rows["camera"].granted is None
    assert rows["accessibility"].value == "確認できません"
    assert rows["input_monitoring"].value == "確認できません"
    for key, row in rows.items():
        assert row.settings_url == privacy_settings_url(key)
        assert row.settings_url.startswith(
            "x-apple.systempreferences:com.apple.preference.security?Privacy_"
        )

    granted = {
        row.key: row
        for row in permission_rows(
            PermissionSnapshot(camera="authorized", accessibility=True, input_monitoring=True)
        )
    }
    assert granted["camera"].value == "許可済み"
    assert granted["camera"].tone == TONE_NORMAL
    assert granted["camera"].granted is True
    assert granted["accessibility"].tone == TONE_NORMAL
    assert granted["input_monitoring"].granted is True

    denied = {
        row.key: row
        for row in permission_rows(
            PermissionSnapshot(camera="denied", accessibility=False, input_monitoring=False)
        )
    }
    assert denied["camera"].value == "未許可"
    assert denied["camera"].granted is False
    assert denied["camera"].tone == TONE_WARNING
    assert denied["accessibility"].value == "未許可"
    assert denied["input_monitoring"].value == "未許可"

    for status, value in (
        ("restricted", "制限されています"),
        ("not_determined", "未設定"),
        ("something", "確認できません"),
    ):
        row = permission_rows(PermissionSnapshot(camera=status))[0]
        assert row.value == value
        assert row.tone in (TONE_WARNING, TONE_MUTED)


def test_window_snapshot_contains_actions_hotkeys_and_permissions():
    controller = StubController()
    snap = build_window_snapshot(
        controller,
        permissions=PermissionSnapshot(camera="authorized", accessibility=True),
    )
    assert snap.header.state_key == "running"
    assert [row.key for row in snap.rows] == [
        "calibration",
        "light",
        "cornix",
        "fine",
        "guard",
        "magnet",
        "camera",
    ]
    assert snap.magnet_enabled is True
    assert snap.magnet_caption == "近くのボタンやリンクにカーソルを合わせやすくします"
    assert snap.guard_enabled is True
    assert "2 秒" in snap.guard_caption
    assert "マウスやトラックパッド" in snap.guard_caption
    assert snap.simple_hotkey == "⌃⌥⌘C"
    assert snap.recenter_hotkey == "⌃⌥⌘R"
    assert snap.fine_mode_on is False
    assert snap.fine_hotkey == "⌃⌥⌘F"
    assert snap.fine_caption == "キーを押している間、ゆっくり動かします（⌃⌥⌘F）"
    assert snap.alignment_status == "位置合わせは完了しています"
    assert snap.setup_complete is True
    assert snap.can_control is True
    assert snap.permissions[0].value == "許可済み"
    assert snap.rows[0].description == "頭の向きと画面位置の対応づけ"
    fine_on = StubController(fine_requested=True)
    assert build_window_snapshot(fine_on).fine_mode_on is True

    slow = StubController(
        config=replace(
            Config(),
            input_guard=replace(Config().input_guard, timeout_ms=1500.0),
        )
    )
    assert "1.5 秒" in build_window_snapshot(slow).guard_caption
    no_hotkey = StubController(
        config=replace(
            Config(),
            hotkeys=replace(Config().hotkeys, fine_mode=""),
        )
    )
    assert build_window_snapshot(no_hotkey).fine_caption == "キーを押している間、ゆっくり動かします"

    stopped = build_window_snapshot(controller, fatal="boom")
    assert stopped.can_control is False
    assert stopped.header.state_key == "stopped"


def test_alignment_status_and_setup_complete():
    saved = build_window_snapshot(StubController(calibration_status="Calibration: saved"))
    assert saved.alignment_status == "位置合わせは完了しています"
    default = build_window_snapshot(
        StubController(calibration_status="Calibration: default")
    )
    assert "まだ位置合わせをしていません" in default.alignment_status
    simple = build_window_snapshot(
        StubController(calibration_status="Calibration: last simple 12:34:56")
    )
    assert simple.alignment_status == "前回の位置合わせ: かんたん位置合わせ（12:34:56）"
    recenter = build_window_snapshot(
        StubController(calibration_status="Calibration: last recenter 01:02:03")
    )
    assert recenter.alignment_status == "前回の位置合わせ: 中央に戻す（01:02:03）"

    incomplete = build_window_snapshot(
        StubController(),
        permissions=PermissionSnapshot(
            camera="not_determined", accessibility=False, input_monitoring=False
        ),
    )
    assert incomplete.setup_complete is False
    complete = build_window_snapshot(
        StubController(),
        permissions=PermissionSnapshot(
            camera="authorized", accessibility=True, input_monitoring=False
        ),
    )
    assert complete.setup_complete is True
    missing_accessibility = build_window_snapshot(
        StubController(),
        permissions=PermissionSnapshot(camera="authorized", accessibility=None),
    )
    assert missing_accessibility.setup_complete is False


def test_menu_bar_symbol_mapping():
    assert menu_bar_symbol("running") == "cursorarrow.rays"
    for state in ("paused", "dark_paused", "input_guarded"):
        assert menu_bar_symbol(state) == "pause.circle"
    assert menu_bar_symbol("face_lost") == "person.crop.circle.badge.questionmark"
    for state in ("calibrating", "simple_calibrating", "recentering"):
        assert menu_bar_symbol(state) == "viewfinder"
    assert menu_bar_symbol("running", fatal=True) == "exclamationmark.triangle"
    assert menu_bar_symbol("running", notice=True) == "exclamationmark.triangle"
    assert menu_bar_symbol("stopped") == "exclamationmark.triangle"


def test_sidebar_categories_and_filter():
    keys = [category.key for category in SIDEBAR_CATEGORIES]
    assert keys == ["home", "motion", "alignment", "shortcuts", "preparation", "about"]
    assert [category.title for category in SIDEBAR_CATEGORIES] == [
        "ホーム",
        "動き",
        "位置合わせ",
        "ショートカット",
        "準備",
        "このアプリについて",
    ]
    for category in SIDEBAR_CATEGORIES:
        assert category.symbol
        assert category.keywords
    assert filter_sidebar_categories("") == tuple(keys)
    assert filter_sidebar_categories("   ") == tuple(keys)
    assert filter_sidebar_categories("マグネット") == ("motion",)
    assert filter_sidebar_categories("権限") == ("preparation",)
    assert filter_sidebar_categories("camera") == ("preparation",)
    assert filter_sidebar_categories("アクセシビリティ") == ("preparation",)
    assert filter_sidebar_categories("バージョン") == ("about",)
    assert filter_sidebar_categories("リセンター") == ("alignment",)
    assert filter_sidebar_categories("ショートカット") == ("shortcuts",)
    assert filter_sidebar_categories("キーボード") == ("shortcuts",)
    assert filter_sidebar_categories("keyboard") == ("shortcuts",)
    assert filter_sidebar_categories("入力") == ("motion", "preparation")
    assert filter_sidebar_categories("存在しない語") == ()
    # Case-insensitive and partial matches.
    assert filter_sidebar_categories("GITHUB") == ("about",)
    assert filter_sidebar_categories("キャリブ") == ("alignment",)
    assert filter_sidebar_categories("ようこそ") == ("home", "preparation")


def test_status_rows_have_descriptions():
    rows = {row.key: row for row in status_rows(StubController())}
    assert rows["fine"].title == "微調整モード"
    assert rows["magnet"].title == "ボタンに吸着"
    assert rows["guard"].title == "他の操作で一時停止"
    assert rows["calibration"].title == "位置合わせ"
    assert rows["light"].description == "暗いときに自動で一時停止"
    assert rows["magnet"].description == "近くのボタンやリンクに吸着"
    assert all(row.description for row in rows.values())

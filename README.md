# Nodi

> 頭の向きだけで、macOS のカーソルを思いどおりの場所へ動かすアプリ。

<p align="center">
  <img src="assets/icon-1024.png" width="160" alt="Nodi アイコン">
</p>

Nodi は、Mac のカメラで顔の向きを読み取り、頭を向けた先へカーソルをやさしく動かす
macOS アプリです。映像の処理はすべてこの Mac の中で完結し、顔の映像や向きを保存・送信しません。
一般的な Mac では **Python や uv は不要**で、配布用の `Nodi.app` をダウンロードして
カメラとアクセシビリティを許可するだけですぐに使い始められます。

Cornix LP / Vial の Raw HID 連携やクリック出力などは、必要な人だけがオンにする**オプション機能**です。

---

## スクリーンショット

ライト / ダークの両方で、白黒基調の落ち着いた設定画面になっています。

| ホーム（ライト） | 動き（ダーク） | ショートカット（Listen） |
| --- | --- | --- |
| ![ホーム](docs/screenshots/home-light.png) | ![動き](docs/screenshots/motion-dark.png) | ![ショートカット](docs/screenshots/shortcuts-light.png) |

そのほかのページ・ダークテーマ、Listen シート（`listen-light.png` / `listen-dark.png`）の
スクリーンショットは [`docs/screenshots/`](docs/screenshots/) にあります。

---

## 特徴

- **頭の向きで絶対位置カーソル操作** — MediaPipe Face Landmarker をアプリに同梱し、オフラインでも初回から動作
- **かんたん位置合わせ / 5 点位置合わせ / リセンター** — 画面の中央や四隅を見るだけで、頭の向きと画面位置を対応づけ
- **ボタンに吸着（マグネット）** — 近くのボタンやリンクへカーソルを合わせやすくする任意機能
- **他の入力で一時停止（入力ガード）** — マウス・トラックパッドを操作したときに自動で一時停止。除外機器も指定可能（任意）
- **画面消灯時の自動停止** — すべての画面が消灯すると、カメラを解放して頭部追跡とカーソル移動、クリック出力を止めます。Nodi でドラッグ中なら左ボタンも離します。外部画面を使用中は内蔵画面が消えても動作を続けます。
- **照度センサーによる dark pause** — 周囲が暗くなったときに自動で休み、明るくなると再開（任意）
- **微調整モード（fine mode）** — キーやマウスボタンを押している間だけゆっくり動かす（任意）
- **Listen 式ショートカット設定** — 「Listen」ボタンを押して次のキー入力を待つだけ。Esc でキャンセル、Delete で未割り当て、重複は警告
- **クリック出力コマンド（オプション）** — 左クリック / 右クリック / 中クリックを任意のキーに割り当てて、現在のカーソル位置でクリックを生成
- **Cornix / Vial Raw HID 連携（オプション・既定オフ）** — 有効にしたときだけ Cornix LP の自動アンロック、A+S パネル、微調整キー連携を使用
- **白黒基調の設定ウィンドウ** — サイドバー + 詳細ペイン、角丸カード、大型トグルスイッチ。ライト / ダーク両対応

---

## ダウンロードとインストール（一般ユーザー向け）

**Python / uv / ターミナルは不要です。**

1. [GitHub Releases](https://github.com/yukurust/keybind2me/releases) から最新の
   `Nodi-<version>.zip` をダウンロードします。
2. ダウンロードした zip を展開し、`Nodi.app` を「アプリケーション」フォルダへドラッグします。
3. `Nodi.app` をダブルクリックして起動します。
4. 初回起動時に macOS のダイアログが表示されたら、次の許可を与えます。
   - **カメラ**: 頭の向きを読み取るために必須
   - **アクセシビリティ**: カーソル移動・ショートカット・クリック出力に必須
   - **入力監視**: 「Cornix / Vial Raw HID 連携」をオンにした場合のみ（既定では不要・案内も表示されません）
5. 画面中央を見て位置合わせをします（「かんたん位置合わせ」がおすすめです）。

### Gatekeeper の警告について

現在の配布ビルドは **ad-hoc 署名**（Apple Developer Program による公証なし）です。そのため、
初回起動時に「開発元を確認できません」などの警告が出ることがあります。その場合は
`Nodi.app` を Control キーを押しながらクリック →「開く」を選ぶか、
「システム設定 > プライバシーとセキュリティ」の「このまま開く」を選択してください。

### 初回の権限メモ

- 権限を変更したあとは `Nodi.app` を一度終了して再起動してください。
- ターミナルから `uv run nodi` で開発実行する場合、カメラ / アクセシビリティ / 入力監視の許可は
  **実行元のターミナルアプリ**に与える必要があります。配布版 `Nodi.app` の場合は Nodi 自身に許可します。
- アクセシビリティが未許可でもアプリは起動し、設定画面から案内を確認できます。クリック出力だけが無効になり、
  ほかの機能は動き続けます。

### プライバシー

- カメラの映像は MediaPipe Face Landmarker による頭の向きの推定にのみ使い、**この Mac 上だけで処理**します。
- 顔の映像・顔の特徴点・頭の向きをファイルに保存したり、ネットワークへ送信したりすることはありません。
- 顔モデル（`face_landmarker.task`）はアプリに同梱されており、初回起動からオフラインで動作します。
- 設定は `~/.config/nodi/config.json`、キャッシュと制御ソケットは `~/.cache/nodi/` に保存されます。

---

## クイックスタート（Cornix / Vial なしで即使える）

1. `Nodi.app` を起動し、カメラとアクセシビリティを許可します。
2. ホーム画面の「かんたん位置合わせ」を押し、画面中央を約 1.2 秒見ます。
3. 頭を左右・上下に向けると、カーソルが画面上を移動します。
4. 止めたいときは「一時停止」（既定 `⌃⌥⌘H`）を押します。再開も同じキーでできます。
5. 必要に応じて「動き」ページでマグネット吸着や入力ガードを切り替えます。
6. 「ショートカット」ページで、よく使うコマンドに好きなキーを割り当てられます。

画面が再び点灯すると、そのときのカーソル位置を基準に頭部操作を再開します。手動で一時停止していた場合や、照度センサーが暗さを検出している場合は、停止を続けます。

既定の主なショートカット:

| コマンド | 既定キー |
| --- | --- |
| 一時停止 / 再開 | `⌃⌥⌘H` |
| 簡易位置合わせ | `⌃⌥⌘C` |
| リセンター | `⌃⌥⌘R` |
| マグネット吸着の切替 | `⌃⌥⌘M` |
| 微調整モード（押している間） | `⌃⌥⌘F` |
| 左 / 右 / 中クリック | 未設定（Listen で割り当て） |

単独の文字キーは誤爆防止のため使えません。`⌃⌥⇧⌘` と組み合わせるか、`F13`〜`F20` などの
ファンクションキーを使ってください。

---

## 詳しいオプション

### Cornix / Vial Raw HID 連携（既定オフ）

Cornix LP（Vial ファームウェア）の Raw HID を読み、右手スペースのキーで微調整モードを使ったり、
Vial のロック解除（A+S）を案内したりする機能です。**既定ではオフ**で、オフの間は Raw HID を開かず、
「入力監視」の権限案内も表示しません。

- 有効にする: GUI の「動き」→「オプション機能」→
  「Cornix / Vial Raw HID 連携を有効にする」をオン
  （または `config.json` の `"cornix": {"enabled": true}`）。
- 有効にすると、自動アンロック、A+S パネル、微調整キー、`cornix-watch` / `cornix-learn` が従来どおり動きます。
- 追加で「入力監視」の許可が必要になる場合があります。不要な場合はオフのままにしてください。
- 既存の設定ファイルの `cornix.fine_keys` などはそのまま利用できます。

### クリック出力コマンド（既定オン・オフ可能）

「左クリック」「右クリック」「中クリック」をコマンドとして Listen で任意のキーに割り当てられます。
実行すると、現在のカーソル位置で `CGEvent` のクリックを生成します。一般ユーザーは Vial なしでクリックできます。

- 右クリックや中クリックも同様に割り当て可能です。
- **Vial / Cornix 側でクリックを設定している環境**では、二重クリックを避けるため
  「動き」→「オプション機能」→「クリック出力コマンドを有効にする」をオフにしてください
  （`config.json` の `"click_output": {"enabled": false}`）。オフの間はクリックコマンドは何もしません。
- アクセシビリティ権限がない場合は、クリック出力だけが無効になって警告が表示され、
  カーソル移動などほかの機能はそのまま動きます。
- Nodi が生成したクリックには専用のマーカーを付けており、Nodi 自身の入力ガードは反応しません。

### 頭を動かしてドラッグ＆ドロップする

1. クリック出力をオンにし、「ショートカット」→「ドラッグ開始・終了」の Listen で空いているキーを割り当てます。初期状態では未設定です。
2. 頭を動かして対象にカーソルを合わせ、割り当てたキーを1回押します。Nodi が左ボタンを押したままにします。
3. 頭を動かしてドロップ先に移動し、同じキーをもう一度押して離します。

Esc でもその場で左ボタンを離せます。操作を取り消せるかどうかは移動先のアプリによります。
一時停止、追跡の中断、クリック出力の無効化、終了時にもボタンを離します。

入力ガードがオンの間は、マウスやトラックパッドでのドラッグ中や、⌘⇧4・⌘⇧5 で範囲や撮影方法を選んでいる間、頭部操作を止めます。
撮影や中止の後、手動入力の待ち時間が過ぎると、そのときのカーソル位置から頭部操作を再開します。

### マウスクリックをショートカットのトリガーにする（既定オフ）

「Listen」中にマウスの左・右・中クリック（およびマウス4/5）を押して、コマンドのトリガーとして
割り当てられます。既定ではオフです。Vial 側でクリックを設定している環境と干渉しないよう、
次の両方で無効化できます。

- GUI: 「動き」→「オプション機能」→「クリックをショートカットのトリガーにする」
- 設定ファイル: `"click_triggers": {"enabled": false}`（既定）

オフの間はマウスボタンのグローバル監視自体をインストールせず、Listen でマウスを押すと
「機能がオフです」という案内を表示します。

### そのほかのオプションと設定

- **入力ガードの除外機器**: 「動き」→「入力ガードの除外機器」から、接続中の HID 機器または手入力で追加。
  追加した機器からのクリック・スクロール・移動では一時停止しません。
- **dark pause**: `ambient_light` セクションで照度しきい値・再開しきい値・ポーリング間隔を変更できます。
- **細かい調整**: `gain_x` / `gain_y` / `curve`、One Euro フィルタ（`one_euro`）、`yaw_half_range` /
  `pitch_half_range`、マグネット（`magnet`）、微調整の倍率（`fine_mode.gain`）など。
- **設定の再読み込み**: 「このアプリについて」→「設定を再読み込み」、または `config.json` を編集後に
  再読み込みします。GUI のスイッチ変更の一部（Cornix・クリック関連）は即座に保存されます。

### 設定ファイルの例

`~/.config/nodi/config.json`:

```json
{
  "camera_index": 0,
  "gain_x": 0.75,
  "gain_y": 0.75,
  "curve": 1.0,
  "one_euro": { "min_cutoff": 0.4, "beta": 3.0 },
  "yaw_half_range": 0.35,
  "pitch_half_range": 0.21,
  "magnet": {
    "enabled": true,
    "strength": 0.5,
    "radius_px": 10,
    "release_factor": 1.15,
    "poll_ms": 100,
    "require_slow": true,
    "max_speed_px_per_s": 40
  },
  "cornix": {
    "enabled": false,
    "poll_ms": 25,
    "hold_ms": 40,
    "fine_keys": [{ "row": 7, "col": 5 }]
  },
  "click_triggers": { "enabled": false },
  "click_output": { "enabled": true },
  "ambient_light": {
    "enabled": true,
    "min_lux": 30,
    "resume_lux": 45,
    "poll_ms": 2000
  },
  "fine_mode": { "enabled": true, "gain": 0.4 },
  "input_guard": {
    "enabled": true,
    "timeout_ms": 2000,
    "excluded_devices": []
  },
  "hotkeys": {
    "bindings": {
      "toggle-pause": "⌃⌥⌘H",
      "simple-calibrate": "⌃⌥⌘C",
      "recenter": "⌃⌥⌘R",
      "calibrate": "",
      "toggle-magnet": "⌃⌥⌘M",
      "toggle-guard": "",
      "fine-mode": "⌃⌥⌘F",
      "pause": "",
      "resume": "",
      "magnet-on": "",
      "magnet-off": "",
      "guard-on": "",
      "guard-off": "",
      "fine-on": "",
      "fine-off": "",
      "toggle-fine": "",
      "left-click": "",
      "right-click": "",
      "middle-click": ""
    }
  },
  "voice_prompts": true
}
```

設定ファイルを手で編集する場合は JSON として有効なまま保存してください。
`calibration` は位置合わせを実行すると自動的に追記・保存されます。

### コマンドライン（開発・上級者向け）

インストール（開発環境）後は `nodi` コマンドが使えます。

```bash
nodi                      # メニューバー + 設定ウィンドウで起動
nodi --dry-run            # カーソルを動かさずログだけ確認
nodi --cornix             # Cornix/Vial Raw HID 連携を今回だけ有効化
nodi --no-cornix          # Cornix 連携を無効化（既定）
nodi --click-triggers     # マウスクリックをトリガーとして有効化
nodi --no-click-output    # クリック出力を無効化
nodi --calibrate          # 起動時に 5 点位置合わせ
nodi --simple-calibrate   # 起動時に簡易位置合わせ
nodi trigger status       # 起動中のインスタンスの状態を表示
nodi trigger toggle-pause # 一時停止 / 再開（正しくは toggle-pause）
nodi trigger left-click   # 現在位置で左クリック（クリック出力がオンの場合）
nodi cornix-watch         # Cornix の行列を観察（オプション）
nodi light-watch          # 照度センサーの値を観察
```

---

## 開発者向けビルド手順

必要なもの: macOS 13 以降（ビルドは Apple Silicon を想定）、Python 3.12、[uv](https://docs.astral.sh/uv/)、
Xcode Command Line Tools（`codesign` / `iconutil`）、任意で `librsvg`（`rsvg-convert`、アイコン再生成用）。

```bash
cd nodi
uv sync --all-groups            # 実行 + 開発 + ビルド依存を同期
uv run pytest -q                # 全テスト
uv run ruff check .             # 静的チェック

# アイコンの再生成（SVG -> .icns / PNG）
./scripts/make_icon.sh

# 全ページのスクリーンショットを再生成（ライト / ダーク）
.venv/bin/python scripts/capture_screenshots.py docs/screenshots

# 配布用 .app と zip をビルド（オフスクリーン GUI 自己テスト付き）
UV_CACHE_DIR=/tmp/uv-cache ./scripts/build_app.sh
# 出力: dist/Nodi.app と dist/Nodi-<version>.zip
# ~/Downloads へコピーする場合:
./scripts/build_app.sh --copy-to ~/Downloads
```

- `scripts/build_app.sh` は PyInstaller で standalone な `Nodi.app` を生成し、アイコン・
  オフライン用の顔モデル（`face_landmarker.task`）を同梱します。
- bundle id は `com.yukurust.nodi`、実行ファイル名は `Nodi`、Info.plist には
  `CFBundleDisplayName`、`NSCameraUsageDescription`、`LSUIElement = false` などが設定されます。
- ad-hoc 署名（`codesign --sign -`）と `codesign --verify`、オフスクリーン GUI 自己テストで検証します。

---

## 制限・注意

- **ad-hoc 署名・公証未実施**: 配布版は Apple の公証を受けていません。Gatekeeper の警告が出る場合は
  上記の手順で開いてください。
- **対応 OS**: macOS 13 以降。現状の配布ビルドは Apple Silicon 向けです。
- **カメラが必要**: 顔の向きを読み取るため、内蔵 / 外付けカメラが必要です。
- **クリックはオプション**: クリック出力は設定でオフにできます。Vial/Cornix 側でクリックを設定している場合は
  オフにしてください。アクセシビリティ権限がない間はクリック出力のみ動作しません。
- **Cornix / Vial 連携はオプション**: 既定オフです。有効化しない限り Raw HID は開かず、入力監視の許可も不要です。
- **権限の再許可**: ad-hoc 署名のため、アプリを再ビルドして差し替えるとアクセシビリティ等の許可が
  リセットされることがあります。その場合はシステム設定で再度許可してください。
- **音声プロンプト**: 位置合わせ中の読み上げに macOS の `say` を使用します（`voice_prompts` でオフにできます）。
- **クリック/スクロールの同時利用**: スクロールやドラッグの合成は行いません。クリック出力のみオプションです。

---

## ライセンス

このリポジトリは [MIT License](LICENSE) の下で公開されています。
依存ライブラリ（MediaPipe、OpenCV、NumPy、rumps、PyObjC など）はそれぞれのライセンスに従います。

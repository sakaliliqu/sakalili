# -*- coding: utf-8 -*-
"""MainWindow entry module (reassembled from Mixin parts)."""

from __future__ import annotations

from .main_window_shared import *  # noqa: F401,F403
from .main_window_part1 import MainWindowPart1Mixin
from .main_window_part2 import MainWindowPart2Mixin
from .main_window_part3 import MainWindowPart3Mixin


class MainWindow(MainWindowPart1Mixin, MainWindowPart2Mixin, MainWindowPart3Mixin, FullmapPatrolMixin, QMainWindow):
    # 企业微信发送线程 → 主线程写日志（跨线程只发信号，不直接碰控件）
    ugp1_notify_log = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("YOLO 屏幕区域识别 + 键鼠自动化原型")
        # 启动最大化由入口 main.py 的 showMaximized() 负责。
        # 不要在这里提前 setWindowState(WindowMaximized)：窗口未显示时设置只会
        # 留下状态标志，之后 showMaximized() 误以为已最大化而不调整几何。
        self.resize(1100, 760)  # 非最大化场景（如脚本 show()）的兜底尺寸
        self.setAcceptDrops(True)

        self.capturer: ScreenCapturer | None = None
        # 抓取源：screen = 全屏裁区域；window = 按窗口抓；camera = USB 采集卡
        self.capture_config = load_capture_config()
        # 启动默认用采集卡；打不开时由 _start_camera_capture 回退屏幕并记日志。
        # 采集卡不落盘，因此不再按上次的 screen/window 当默认。
        self.capture_source = "camera"
        self.camera_capturer: CameraCapturer | None = None
        self._camera_fail_at = 0.0
        self._camera_minimap_at = 0.0
        # LKVM v1 共享内存读取（后台线程）与发布（当前采集卡画面）
        self._lkvm_reader = None
        self._lkvm_thread = None
        self._lkvm_stop = threading.Event()
        self._lkvm_lock = threading.Lock()
        # LKVM 发布端（采集卡 → 共享内存，后台线程；默认关闭，在「发布LKVM」标签页启动）
        self._lkvm_pub_thread: threading.Thread | None = None
        self._lkvm_pub_stop = threading.Event()
        self._lkvm_pub_lock = threading.Lock()
        self._lkvm_pub_stats: dict = {}
        self._lkvm_pub_name = ""
        self._lkvm_pub_error_logged = False
        self._lkvm_pub_last_state = ""
        self._lkvm_pub_last_note = ""
        self._lkvm_pub_pending_attach = False
        # 本机发布直通：最新一帧 (seq, BGR) 原子引用，供主程序读取时跳过共享内存回读
        self._lkvm_pub_latest = None
        self._lkvm_pub_last_consumed_seq = 0
        self._lkvm_direct_name = ""
        # 停止后的按键补发（串口首次打开 1.2s、Moonlight 远端最长 3s/键）统一走
        # 后台线程；这里只保存"最新的补发请求"，避免多个定时器叠加开串口。
        self._release_lock = threading.Lock()
        self._release_req = None
        self._release_thread = None
        self._lkvm_latest = None
        self._lkvm_error = ""
        self._lkvm_error_logged = ""
        self._lkvm_black_logged = False
        self._capture_restore_failed = False
        # 启动恢复期间不落盘：设备打不开回退屏幕时，保留上次的设备选择供下次重试
        self._restoring_session = False
        # LKVM 首帧尺寸未知：上次的识别区域/小地图先挂起，拿到首帧后再夹取恢复
        self._pending_camera_restore: dict | None = None
        self.window_capturer: WindowCapturer | None = None
        self._window_fail_at = 0.0
        # 窗口抓取时 region 是「客户区局部坐标」，这里保存客户区的屏幕矩形，
        # 用于换算屏幕坐标 / 子区域发布 / 窗口抓取失败时回退全屏裁切。
        self._window_client: tuple[int, int, int, int] | None = None
        self._window_region_full = False   # 当前 region 是否正好是整块客户区
        self.region: tuple[int, int, int, int] | None = None
        # 命名子区域：画面内像素，相对外层区域左上角
        # hp_bar / mp_bar：自动吃药 OCR 的血条/蓝条数字区域（未设置不影响其它功能）
        self.zones: dict[str, tuple[int, int, int, int] | None] = {
            "me": None, "hp_bar": None, "mp_bar": None}
        self._zone_ratio: dict[str, tuple[float, float, float, float] | None] = {
            "me": None, "hp_bar": None, "mp_bar": None}
        # 当前 self.zones 属于哪一套抓取源（screen/camera/window）：
        # 切换抓取源但还没恢复新区前，防止 _save_capture_config 用空/旧坐标
        # 覆盖已持久化的 camera_zones / window_zones（血条/蓝条/小地图丢失）。
        self._zones_owner: str | None = None
        # 自动吃药 OCR 最新结果：{"hp": {...} | None, "mp": {...} | None, "ts": ...}
        self._vital_result: dict = {"hp": None, "mp": None, "ts": 0.0}
        self._vital_ocr_at = 0.0
        self._vital_seq = 0
        self._vital_log_at: dict[str, float] = {}
        # 脚本按键 / 攻击范围配置（界面编辑，落 key_config.json 供脚本读取）
        self.key_config = load_key_config()
        self.platform_center = dict(self.key_config.get("platform_center") or {})
        self.rest_point = dict(self.key_config.get("rest_point") or {})
        self._minimap_seq = 0
        self._minimap_error_logged = False
        self._minimap_empty_sig = None
        self._mm_diag_at = 0.0          # 黄菱形丢失诊断日志 / 截图限频（10s）
        self._mm_lost_since = 0.0       # 本次丢失的起始时刻（0 = 当前正常）
        self._minimap_tracker = MinimapTracker()
        self._scroll_align = None        # 小地图卷轴对齐（相对滚动+贴边锚点）
        self._scroll_align_key = None    # 对齐器绑定的 (map_id, 画布尺寸)
        self._scroll_align_layers = []   # 平台层缓存（画布坐标）
        self._scroll_align_log_at = 0.0  # [全图·对齐] 日志限频
        self._scroll_align_src = None    # 上一次对齐来源（clamp/rel）
        self._ref_hold = None            # 参考图定位上次结果 (abs_x, abs_y, rel_x, rel_y)
        self._zoom_dialog: MinimapZoomDialog | None = None
        self._zoom_pick_target = "center"   # 放大选点目标：center / rest
        self.realme_class = str(self.key_config["realme_class"])
        self.monster_prefix = str(self.key_config["monster_prefix"])
        self.jz_prefix = str(self.key_config["jz_prefix"])
        self._attack_range = dict(self.key_config["attack_range"])
        # 双层挂机：绳子/安全区只在 zone("me") 第一次设置好后恢复一次
        self._dual_overlays_restored = False
        # 识别帧率：屏幕/窗口抓图节拍 + 采集卡/LKVM 的提交时间闸（key_config.detect_fps）
        self._fps_win: list[float] = []
        self._fps_log_at = time.monotonic()
        self._fps_start_at = time.monotonic()
        self._last_submit_at = 0.0
        self.frame: np.ndarray | None = None
        self.frozen = False
        self.model_path = ""
        self.script_path = ""
        self._req_id = 0
        self._latest_req = -1
        # 预览层 realme 短时保持 + 10s 统计（只影响显示，不改识别/脚本）
        self._realme_last = None
        # outer 块（非放大区）最近一次高置信检出 realme 的时间/置信度；
        # 用于 outer 已稳定检出时跳过 outer_zoom 二次推理
        self._realme_outer_last = None
        self._realme_stat_at = time.monotonic()
        self._realme_total = 0
        self._realme_seen = 0
        self._realme_conf_sum = 0.0
        self._realme_conf_min = 1.0
        self._realme_conf_max = 0.0
        self._realme_low = 0
        self._realme_center = None
        self._realme_jitter = (0.0, 0.0)
        self._realme_miss_run = 0
        self._realme_miss_max = 0
        self._realme_hold_n = 0
        self._realme_hold_log_at = 0.0
        self._realme_edge_log_at = 0.0
        self._busy = False
        self._pending_auto = False
        self._shown_errors: set[str] = set()
        self._wheel_filter = _WheelSafeFilter(self)
        # 全局安装：本轮之后新建的下拉/数值框也自动生效（只拦滚轮改值，
        # 表格、文本框、右侧 QScrollArea 的滚动不受影响）
        _app = QApplication.instance()
        if _app is not None:
            _app.installEventFilter(self._wheel_filter)
        # 巡图叠加层（只影响预览绘制，不参与识别）
        self.overlay_path = ""
        self.overlay_image: QImage | None = None

        # —— 地图搜索（全图巡路用）——
        # 地图库缓存：元素为 (map_id, 下拉显示文本, 搜索键)；搜索框按搜索键模糊匹配
        self._map_lib: list[tuple[str, str, str]] | None = None
        # _load_map_meta 的缓存；fullmap_map_id 变化时清掉
        self._map_meta_cache: dict | None = None
        # 平台拓扑图缓存：(map_id, PlatformGraph)；换图时按 map_id 自动重建
        self._platform_graph_cache = None

        self.bridge = _Bridge()
        self.bridge.panic.connect(self._on_panic)
        self.bridge.start_script.connect(self._on_start_hotkey)
        self.bridge.script_done.connect(self._on_script_done)
        self.core = InputCore(
            log_fn=self._log_script,
            serial_port=str(self.key_config.get("serial_port") or ""),
            background_hwnd=int(self.capture_config.get("hwnd") or 0),
            background_title=str(self.capture_config.get("title") or ""),
            allow_local_fallback=bool(self.key_config.get("allow_local_fallback", False)))
        self.core.set_backend(
            str(self.key_config.get("input_backend") or "serial"), log=False)
        # 手动键鼠转发：只在勾选且脚本/UGP1 未占用时运行
        self._forward_sync = False
        self.forward_hwnd = int(
            self.key_config.get("manual_forward_window_hwnd") or 0)
        self.forward_title = str(
            self.key_config.get("manual_forward_window_title") or "")
        self.manual_forwarder = ManualForwarder(
            self.core, log_fn=self._log_script,
            on_fault=lambda msg: self.bridge.forward_failed.emit(str(msg)))
        self.bridge.forward_failed.connect(self._on_forward_failed)
        self.monitor = get_monitor()
        self.script_runner = ScriptRunner(self.core, self.monitor, self._log_script)
        self.script_runner.on_finished = lambda p, ok, m: self.bridge.script_done.emit(p, ok, m)

        # 「开始挂机」勾选框的自动回弹保护：程序化 setChecked 不再触发启停
        self._auto_sync = False
        self._build_ui()
        if str(self.key_config.get("input_backend") or "serial") == "serial":
            self.core.set_backend("serial", log=False,
                                  serial_port=self._serial_port_value())
        self.ugp1 = ObsBridge(self.core, self)
        self.ugp1.set_gain(self.ugp1_gain_spin.value(), log=False)
        self.ugp1.set_prewarm_click(
            self.key_config.get("ugp1_prewarm_click"), log=False)
        self.ugp1.set_mouse_output(
            self.ugp1_mouse_output_check.isChecked(), log=False)
        self.ugp1.status_changed.connect(self._on_ugp1_status)
        self.ugp1.frame_received.connect(self._on_ugp1_frame)
        self.ugp1.log.connect(self._log_script)
        self.ugp1.set_cursor_probe(self._cursor_probe_snapshot)
        self.ugp1.set_target_rect_provider(self._bridge_target_rect)
        self.ugp1.set_esc_region_provider(self._bridge_esc_region)
        self.ugp1.esc_trail.connect(self._append_bridge_trail)
        self._update_ugp1_buttons()
        # 断线提醒：沿用宿主同一条企业微信通道（webhook / 界面模拟）
        self.notifier = WeChatNotifier(self.core)
        self.ugp1_notify_log.connect(self._log_script)
        self._ugp1_was_connected = False
        self._ugp1_mute_notify = False
        self._ugp1_alert_pending = False
        self._ugp1_alert_sent = False
        self._ugp1_last_alert_at = 0.0
        self._ugp1_down_detail = ""
        self._ugp1_down_timer = QTimer(self)
        self._ugp1_down_timer.setSingleShot(True)
        self._ugp1_down_timer.timeout.connect(self._on_ugp1_down_timeout)
        self.bridge.log.connect(self._append_log)
        # 界面日志同步写到 outputs/logs/ui.log（超 2MB 自动滚一份 .old），
        # 便于手动转发这类问题离线排查。
        self._log_file = ""
        try:
            _log_dir = os.path.join(app_dir(), "logs")
            os.makedirs(_log_dir, exist_ok=True)
            _log_path = os.path.join(_log_dir, "ui.log")
            if os.path.isfile(_log_path) and os.path.getsize(_log_path) > 2 * 1024 * 1024:
                os.replace(_log_path, _log_path + ".old")
            self._log_file = _log_path
        except Exception:
            self._log_file = ""
        # 日志按模块单独管理：UI 可按模块筛选显示；各模块独立落盘到 logs/modules/
        self._log_module_filter = ""
        self._log_buffer = deque(maxlen=3000)
        self._log_files: dict[str, str] = {}
        if self._log_file:
            try:
                _mod_dir = os.path.join(os.path.dirname(self._log_file), "modules")
                os.makedirs(_mod_dir, exist_ok=True)
                for _m, _f in LOG_MODULE_FILES.items():
                    _mp = os.path.join(_mod_dir, _f)
                    if os.path.isfile(_mp) and os.path.getsize(_mp) > 2 * 1024 * 1024:
                        os.replace(_mp, _mp + ".old")
                    self._log_files[_m] = _mp
            except Exception:
                self._log_files = {}
        self._setup_detect_thread()
        self._setup_vital_thread()
        self._setup_monitor()

        self.capture_timer = QTimer(self)
        # 精确节拍：LKVM/采集卡按 60fps 预览，默认 CoarseTimer 会被系统合并到 ~15.6ms，
        # 实际只有 ~40~50fps；PreciseTimer 才能稳定跑满 60fps 且不额外空转。
        self.capture_timer.setTimerType(Qt.PreciseTimer)
        self.capture_timer.timeout.connect(self._on_tick)

        # 鼠标坐标轮询：直接调 GetCursorPos，开销极小，30ms 一次（约 33Hz）
        self.coord_timer = QTimer(self)
        self.coord_timer.timeout.connect(self._update_coords)
        self.coord_timer.start(30)

        # 手动转发状态：500ms 刷新目标窗口客户区与状态文案
        self.forward_timer = QTimer(self)
        self.forward_timer.timeout.connect(self._refresh_forward_status)
        self.forward_timer.start(500)

        # UGP1 鼠标红点：最近一次有效 screen_point（桌面绝对坐标）+ 接收时间。
        # 心跳/无动作帧不带坐标，这里只在有新坐标时更新，过期或断开才清除。
        self._um_cursor_screen: tuple[float, float] | None = None
        self._um_cursor_at = 0.0
        # UM 消息触发的帧率提升：收到 UM 活动消息期间为 True（默认 False → 30fps）
        self._um_fps_boost = False
        self._um_last_frame_at = 0.0
        # 画面实测光标（模板定位）：只用于轨迹取证和首帧闭环初始化。
        # 没有分数够高的匹配就明确置空，绝不用模型值冒充真实光标。
        self._cursor_tpl = None
        self._cursor_tpl_loaded = False
        self._cursor_probe: dict | None = None
        self._cursor_probe_lock = threading.Lock()
        self._cursor_probe_error_logged = False
        # shapes 轨迹（预览图像像素）：退出小游戏后保留，下一局开始时清空
        self._traj_key: tuple[int, int] | None = None
        self._traj_points: list[tuple[float, float]] = []
        # 脚本实际鼠标轨迹（预览图像像素）：从 outputs/pointer_trail.json 读
        self._ptr_trail_session = None
        self._ptr_trail_read_at = 0.0
        self._ptr_trail_seen_at = 0.0
        # 最近一次「状态帧」（阶段事件/心跳）里的游戏状态：
        # (running, in_minigame, game_type, game_number, round_id)。
        # UM 的 MOVE 帧只带 screen_point，不带这些字段，必须沿用最近状态，
        # 否则整段会被判成「非 shapes」，一条轨迹都画不出来。
        self._traj_live: tuple[bool, bool, str, int, int] | None = None
        self._traj_logged_at = 0
        self.um_cursor_timer = QTimer(self)
        self.um_cursor_timer.timeout.connect(self._refresh_um_cursor)
        self.um_cursor_timer.start(500)
        # 脚本鼠标轨迹预览：100ms 刷新一次（只读小文件，不参与识别）
        self.ptr_trail_timer = QTimer(self)
        self.ptr_trail_timer.timeout.connect(self._refresh_pointer_trail)
        self.ptr_trail_timer.start(100)

        self._preselect_model()
        # 恢复上次选择的脚本（文件不存在则忽略并提示，避免启动即报错）
        saved_script = str(self.capture_config.get("script_path") or "")
        if saved_script:
            if os.path.isfile(saved_script):
                self._set_script(saved_script, persist=False)
            else:
                self._log_script(
                    f"[脚本] 上次的脚本已不存在：{saved_script}（请重新选择）")
        self._refresh_status()
        # 启动不自动选定屏幕区域：必须由用户手动框选外层区域后才开始抓屏 / 识别。
        # 之前的 zones.json 只作为「上次画过」的记录，不自动套用到本次启动。
        mode_hint = (
            "窗口抓取：只在窗口客户区内单击/拖动（越界自动夹到客户区），"
            "结果按客户区局部坐标记录"
            if self.capture_source == "window" else
            "屏幕抓取：单击处即外层区域左上角，默认生成 1366×768")
        self._log_script(
            f"[区域] 启动未选定识别区域：请点「选择区域」——{mode_hint}；"
            "框好后 me 子区域会自动算出并以框显示在预览图上")
        if self.capture_source == "window":
            cfg = self.capture_config
            self._log_script(
                "[抓取源] 上次使用窗口抓取"
                f"（标题「{cfg.get('title') or ''}」"
                f" / 句柄 0x{int(cfg.get('hwnd') or 0):X}）："
                "点「应用窗口抓取」即可恢复；窗口被遮挡也能拿到画面，最小化不支持")
        self._restore_overlay()
        self._restore_last_session()
        self._refresh_platform_marker()
        self._refresh_rest_marker()
        self._log_script(
            "[输入] 当前输入后端="
            f"{self._backend_label(str(self.key_config.get('input_backend') or 'serial'))}"
            "（脚本启动时读取 key_config.json）")

    # ================================================================== #
    # UI
    # ================================================================== #
    def _build_ui(self) -> None:
        self.setStyleSheet(QSS)
        central = QWidget()
        outer = QHBoxLayout(central)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(12)

        splitter = QSplitter(Qt.Horizontal)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(8)

        title = QLabel("屏幕区域识别")
        title.setObjectName("Title")
        subtitle = QLabel("点「选择区域」：屏幕模式在整个桌面选，窗口模式只允许在窗口客户区内选"
                          "（点击处为左上角，默认生成 1366×768）。"
                          "检测结果以彩色框 + 类别图例叠加显示。")
        subtitle.setObjectName("Subtitle")
        subtitle.setWordWrap(True)
        left_layout.addWidget(title)
        left_layout.addWidget(subtitle)

        self.display = DisplayWidget()
        self.display.zone_changed.connect(self._on_zone_changed)
        self.display.sub_region_changed.connect(self._on_sub_region_changed)
        self.display.overlay_moved.connect(self._on_overlay_moved)
        self.display.image_clicked.connect(self._on_platform_clicked)
        self.display.rope_changed.connect(self._on_display_rope_changed)
        self.display.safe_zones_changed.connect(self._on_display_safe_zones_changed)
        self.display.combat_fence_changed.connect(self._on_combat_fence_changed)

        # 预览缩放：默认 100%（1:1 像素），可放大/缩小；Ctrl+滚轮也可缩放
        zoom_row = QHBoxLayout()
        zoom_row.setSpacing(6)
        self.btn_zoom_out = QPushButton("−")
        self.btn_zoom_out.setFixedWidth(34)
        self.btn_zoom_out.setToolTip("缩小预览（Ctrl+滚轮也可以）")
        self.btn_zoom_in = QPushButton("+")
        self.btn_zoom_in.setFixedWidth(34)
        self.btn_zoom_in.setToolTip("放大预览（Ctrl+滚轮也可以）")
        self.btn_zoom_100 = QPushButton("100%")
        self.btn_zoom_100.setToolTip("按 1:1 像素显示，并回到左上角")
        self.btn_zoom_fit = QPushButton("全图")
        self.btn_zoom_fit.setToolTip("缩放到整帧刚好放进预览，并回到左上角")
        self.zoom_label = QLabel("70%")
        self.zoom_label.setObjectName("Coord")
        self.btn_zoom_out.clicked.connect(
            lambda: self.display.set_zoom(self.display.zoom() / 1.25))
        self.btn_zoom_in.clicked.connect(
            lambda: self.display.set_zoom(self.display.zoom() * 1.25))
        self.btn_zoom_100.clicked.connect(self._reset_preview_zoom)
        self.btn_zoom_fit.clicked.connect(self._fit_preview_all)
        self.display.zoom_changed.connect(self._on_preview_zoom_changed)
        zoom_row.addWidget(QLabel("缩放"))
        zoom_row.addWidget(self.btn_zoom_out)
        zoom_row.addWidget(self.zoom_label)
        zoom_row.addWidget(self.btn_zoom_in)
        zoom_row.addWidget(self.btn_zoom_100)
        zoom_row.addWidget(self.btn_zoom_fit)
        zoom_row.addStretch(1)
        left_layout.addLayout(zoom_row)

        # 1:1/放大时画面可能大于可视区，用滚动区承载，滚动条查看其余部分
        self.preview_scroll = QScrollArea()
        self.preview_scroll.setWidget(self.display)
        self.preview_scroll.setWidgetResizable(False)
        self.preview_scroll.setAlignment(Qt.AlignCenter)
        self.preview_scroll.setFrameShape(QScrollArea.NoFrame)
        left_layout.addWidget(self.preview_scroll, 1)

        # 固定位置的鼠标坐标实时显示
        coord_row = QHBoxLayout()
        coord_row.setSpacing(18)
        self.coord_abs = QLabel("绝对坐标   X ----   Y ----")
        self.coord_abs.setObjectName("Coord")
        self.coord_abs.setFont(QFont("Consolas", 11))
        self.coord_rel = QLabel("区域内     X ----   Y ----   （未设置区域）")
        self.coord_rel.setObjectName("Coord")
        self.coord_rel.setFont(QFont("Consolas", 11))
        coord_row.addWidget(self.coord_abs)
        coord_row.addWidget(self.coord_rel)
        coord_row.addStretch(1)
        left_layout.addLayout(coord_row)

        self.summary_label = QLabel("等待图像…")
        self.summary_label.setObjectName("Summary")
        left_layout.addWidget(self.summary_label)

        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(10)

        # 右侧按功能分标签页：每个标签页内部各自纵向滚动
        def _make_tab_page():
            page = QWidget()
            page_lay = QVBoxLayout(page)
            page_lay.setContentsMargins(4, 6, 4, 4)
            page_lay.setSpacing(10)
            area = QScrollArea()
            area.setWidgetResizable(True)
            area.setWidget(page)
            area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            area.setFrameShape(QScrollArea.NoFrame)
            return area, page, page_lay

        tab_screen, page_screen, lay_screen = _make_tab_page()
        tab_canvas, page_canvas, lay_canvas = _make_tab_page()
        tab_keys, page_keys, lay_keys = _make_tab_page()
        tab_auto, page_auto, lay_auto = _make_tab_page()
        tab_pub, page_pub, lay_pub = _make_tab_page()

        # 画布视图标签页内的分组（控件在下方按键组构建时逐一放入这些布局）
        # 最上方放「画布视图」显示开关，其余分组在下面
        canvas_top_form = QFormLayout()
        lay_canvas.addLayout(canvas_top_form)
        self._canvas_page_layout = lay_canvas
        g_canvas_map = QGroupBox("画布与地图")
        canvas_form = QFormLayout(g_canvas_map)
        lay_canvas.addWidget(g_canvas_map)
        g_canvas_center = QGroupBox("平台中心")
        v_canvas_center = QVBoxLayout(g_canvas_center)
        lay_canvas.addWidget(g_canvas_center)
        g_canvas_rope = QGroupBox("绳子 / 安全区 / 瞬移点 / 下跳点")
        v_canvas_rope = QVBoxLayout(g_canvas_rope)
        lay_canvas.addWidget(g_canvas_rope)
        g_canvas_rest = QGroupBox("休息区")
        v_canvas_rest = QVBoxLayout(g_canvas_rest)
        lay_canvas.addWidget(g_canvas_rest)

        # ---------------- 屏幕区域 ----------------
        g_region = QGroupBox("1 · 屏幕区域")
        v = QVBoxLayout(g_region)
        row = QHBoxLayout()
        self.btn_select = QPushButton("选择屏幕区域")
        self.btn_select.setToolTip(
            "单击：点击处为左上角，直接生成 1366×768；靠近边缘会自动内移。\n"
            "按住拖动：自定义大小（微调入口）。Esc 取消。\n"
            "窗口抓取时只能在窗口客户区内选，越界自动夹到客户区，结果记客户区局部坐标。")
        self.btn_select.clicked.connect(self._choose_region)
        self.btn_fullscreen = QPushButton("全图")
        self.btn_fullscreen.setToolTip(
            "一键把识别区域扩到整块画面：\n"
            "- 屏幕抓取：整块虚拟桌面（多显示器的并集）；\n"
            "- 窗口抓取：整块窗口客户区；\n"
            "- 采集卡 / LKVM：整块画面（等同「全帧」按钮）。\n"
            "改完后 me 子区域按新外层自动重算。")
        self.btn_fullscreen.clicked.connect(self._apply_fullscreen_region)
        self.btn_clear_region = QPushButton("清除")
        self.btn_clear_region.clicked.connect(self._clear_region)
        row.addWidget(self.btn_select, 1)
        row.addWidget(self.btn_fullscreen)
        row.addWidget(self.btn_clear_region)
        v.addLayout(row)

        # 抓取源：屏幕区域（默认，回退方案）/ 按窗口抓取（窗口被遮挡也能拿到画面）
        src_row = QHBoxLayout()
        self.capture_mode_combo = QComboBox()
        self.capture_mode_combo.addItem("屏幕区域（全屏裁区域）", "screen")
        self.capture_mode_combo.addItem("窗口（被遮挡也能抓）", "window")
        self.capture_mode_combo.addItem("采集卡（USB 视频）", "camera")
        self.capture_mode_combo.addItem("LKVM 共享内存", "lkvm")
        self.capture_mode_combo.setCurrentIndex(
            max(0, self.capture_mode_combo.findData(self.capture_source)))
        self.capture_mode_combo.currentIndexChanged.connect(self._on_capture_mode_changed)
        self._wheel_safe(self.capture_mode_combo)
        src_row.addWidget(QLabel("抓取源"))
        src_row.addWidget(self.capture_mode_combo, 1)
        v.addLayout(src_row)

        win_row = QHBoxLayout()
        self.window_title_edit = QLineEdit(str(self.capture_config.get("title") or ""))
        self.window_title_edit.setPlaceholderText("窗口标题关键词（子串匹配）")
        self.window_title_edit.setToolTip(
            "按标题定位窗口，大小写不敏感、子串匹配；留空则只用句柄。")
        self.window_title_edit.editingFinished.connect(self._on_window_fields_changed)
        self.window_hwnd_edit = QLineEdit(
            f"0x{int(self.capture_config.get('hwnd') or 0):X}"
            if int(self.capture_config.get("hwnd") or 0) else "")
        self.window_hwnd_edit.setPlaceholderText("句柄（可空）")
        self.window_hwnd_edit.setFixedWidth(96)
        self.window_hwnd_edit.setToolTip(
            "十六进制（0x1234）或十进制；填写时优先用句柄，失效后按标题重新查找。")
        self.window_hwnd_edit.editingFinished.connect(self._on_window_fields_changed)
        win_row.addWidget(self.window_title_edit, 1)
        win_row.addWidget(QLabel("句柄"))
        win_row.addWidget(self.window_hwnd_edit)
        v.addLayout(win_row)

        win_btn_row = QHBoxLayout()
        self.btn_pick_window = QPushButton("选择窗口…")
        self.btn_pick_window.clicked.connect(self._pick_window)
        self.btn_apply_window = QPushButton("应用窗口抓取")
        self.btn_apply_window.clicked.connect(self._apply_window_capture)
        win_btn_row.addWidget(self.btn_pick_window, 1)
        win_btn_row.addWidget(self.btn_apply_window, 1)
        v.addLayout(win_btn_row)

        # 调整被捕获窗口本身的内容区尺寸（物理像素，已扣掉边框/标题栏）
        size_row = QHBoxLayout()
        self.window_width_spin = QSpinBox()
        self.window_width_spin.setRange(64, 8192)
        self.window_width_spin.setSingleStep(10)
        self.window_width_spin.setSuffix(" px")
        self.window_width_spin.setFixedWidth(64)
        self.window_width_spin.setValue(DEFAULT_WINDOW_CLIENT[0])
        self.window_width_spin.setToolTip("被捕获窗口的内容区（客户区）宽度，物理像素")
        self.window_height_spin = QSpinBox()
        self.window_height_spin.setRange(64, 8192)
        self.window_height_spin.setSingleStep(10)
        self.window_height_spin.setSuffix(" px")
        self.window_height_spin.setFixedWidth(64)
        self.window_height_spin.setValue(DEFAULT_WINDOW_CLIENT[1])
        self.window_height_spin.setToolTip("被捕获窗口的内容区（客户区）高度，物理像素")
        self.btn_resize_window = QPushButton("调整窗口大小")
        self.btn_resize_window.setEnabled(False)
        self.btn_resize_window.setToolTip(
            "按上面的内容区尺寸调整被捕获的窗口本身（不是抓取区域）。\n"
            "按物理像素、自动扣除边框与标题栏；成功后外层区域与 me 子区域同步重算。")
        self.btn_resize_window.clicked.connect(self._resize_target_window)
        size_row.addWidget(QLabel("窗口内容"))
        size_row.addWidget(self.window_width_spin)
        size_row.addWidget(QLabel("×"))
        size_row.addWidget(self.window_height_spin)
        size_row.addStretch(1)
        self._wheel_safe(self.window_width_spin, self.window_height_spin)
        v.addLayout(size_row)
        v.addWidget(self.btn_resize_window)

        # 采集卡识别区域：采集卡没有“窗口”，用画面内的 X/Y/宽/高 决定识别范围；
        # 默认整帧，切到采集卡时自动填满。只在采集卡模式显示。
        self.cam_region_row = QWidget()
        cr = QHBoxLayout(self.cam_region_row)
        cr.setContentsMargins(0, 0, 0, 0)

        def _cam_spin(lo, hi, val, tip):
            sp = QSpinBox()
            sp.setRange(lo, hi)
            sp.setSingleStep(10)
            sp.setFixedWidth(64)
            sp.setValue(val)
            sp.setToolTip(tip)
            sp.valueChanged.connect(self._on_camera_region_changed)
            self._wheel_safe(sp)
            return sp

        self.cam_x_spin = _cam_spin(0, 8192, 0, "识别区域左上角 X（画面像素）")
        self.cam_y_spin = _cam_spin(0, 8192, 0, "识别区域左上角 Y（画面像素）")
        self.cam_w_spin = _cam_spin(16, 8192, 1920, "识别区域宽度（画面像素）")
        self.cam_h_spin = _cam_spin(16, 8192, 1080, "识别区域高度（画面像素）")
        self.btn_cam_full = QPushButton("全帧")
        self.btn_cam_full.setToolTip("把识别区域恢复成整帧（默认值）")
        self.btn_cam_full.clicked.connect(self._reset_camera_region)
        cr.addWidget(QLabel("识别区域 X"))
        cr.addWidget(self.cam_x_spin)
        cr.addWidget(QLabel("Y"))
        cr.addWidget(self.cam_y_spin)
        cr.addWidget(QLabel("宽"))
        cr.addWidget(self.cam_w_spin)
        cr.addWidget(QLabel("高"))
        cr.addWidget(self.cam_h_spin)
        cr.addWidget(self.btn_cam_full)
        cr.addStretch(1)
        v.addWidget(self.cam_region_row)
        self.cam_region_row.setVisible(False)

        # 左键拖框目标：识别区域 / 小地图区域（一次只改一个，互不覆盖）
        target_row = QHBoxLayout()
        target_row.addWidget(QLabel("拖框目标"))
        self.draw_target_combo = QComboBox()
        self.draw_target_combo.addItem("识别区域", "recognition")
        self.draw_target_combo.addItem("小地图区域", "zone")
        self.draw_target_combo.addItem("血条", "hp_bar")
        self.draw_target_combo.addItem("蓝条区域", "mp_bar")
        self.draw_target_combo.addItem("战斗电子围栏", "combat_fence")
        self.draw_target_combo.setToolTip(
            "左键拖框只设置所选目标；右键只清除所选目标，互不覆盖。\n"
            "识别区域：采集卡/LKVM 送检裁剪范围；小地图区域：小地图识别范围；\n"
            "血条 / 蓝条区域：自动吃药 OCR 识别 HP/MP 数字的框选范围；\n"
            "战斗电子围栏：在小地图内拖框，只限制战斗，不限制巡路和绳梯。")
        self.draw_target_combo.currentIndexChanged.connect(self._on_draw_target_changed)
        target_row.addWidget(self.draw_target_combo)
        self.draw_target_hint = QLabel("当前：小地图区域")
        self.draw_target_hint.setObjectName("Hint")
        target_row.addWidget(self.draw_target_hint)
        target_row.addStretch(1)
        v.addLayout(target_row)
        self._apply_draw_target("zone")   # 初始默认：小地图区域（与 display 默认一致）

        # LKVM 共享内存读取：名称可填，留空时按“扫描/自动选择”找活跃流
        lkvm_row = QHBoxLayout()
        self.lkvm_name_edit = QLineEdit()
        self.lkvm_name_edit.setPlaceholderText("留空自动扫描；如 LocalKVM_Frame_v1")
        self.btn_lkvm_scan = QPushButton("扫描")
        self.btn_lkvm_scan.setToolTip("扫描当前桌面会话里活跃的 LKVM v1 共享内存")
        self.btn_lkvm_scan.clicked.connect(self._scan_lkvm_streams)
        lkvm_row.addWidget(QLabel("LKVM 名称"))
        lkvm_row.addWidget(self.lkvm_name_edit, 1)
        lkvm_row.addWidget(self.btn_lkvm_scan)
        v.addLayout(lkvm_row)

        self.capture_label = QLabel(self._capture_source_text())
        self.capture_label.setObjectName("Hint")
        self.capture_label.setWordWrap(True)
        v.addWidget(self.capture_label)

        # 巡图叠加层：只影响预览绘制，不参与识别；位置随上次启动恢复
        ov_row = QHBoxLayout()
        self.btn_overlay_load = QPushButton("上传巡图图层")
        self.btn_overlay_load.setToolTip(
            "选择一张图片（推荐带透明通道的 PNG），叠加显示在预览画面上。\n"
            "在预览里按住鼠标左键可拖动位置；位置会保存，下次启动自动恢复。\n"
            "图层只影响显示，不参与识别、不改动检测框。")
        self.btn_overlay_load.clicked.connect(self._choose_overlay)
        self.btn_overlay_clear = QPushButton("清除图层")
        self.btn_overlay_clear.clicked.connect(self._clear_overlay)
        ov_row.addWidget(self.btn_overlay_load, 1)
        ov_row.addWidget(self.btn_overlay_clear)
        v.addLayout(ov_row)
        self.overlay_label = QLabel("巡图图层：未加载")
        self.overlay_label.setObjectName("Hint")
        self.overlay_label.setWordWrap(True)
        v.addWidget(self.overlay_label)

        form = QFormLayout()
        self.live_check = QCheckBox("实时刷新预览")
        self.live_check.setChecked(True)
        self.live_check.toggled.connect(self._update_timer)
        form.addRow(self.live_check)

        self.freeze_check = QCheckBox("冻结当前画面（停止刷新，用这一帧做识别）")
        self.freeze_check.toggled.connect(self._toggle_freeze)
        form.addRow(self.freeze_check)
        v.addLayout(form)

        self.region_label = QLabel("区域：未设置")
        self.region_label.setObjectName("Hint")
        self.region_label.setWordWrap(True)
        v.addWidget(self.region_label)

        self.sub_label = QLabel("子区域：未绘制（在左侧预览图上按住左键拖拽绘制，右键清除）")
        self.sub_label.setObjectName("Hint")
        self.sub_label.setWordWrap(True)
        v.addWidget(self.sub_label)
        lay_screen.addWidget(g_region)

        # ---------------- 模型与识别 ----------------
        g_model = QGroupBox("2 · 模型与识别")
        v = QVBoxLayout(g_model)
        row = QHBoxLayout()
        self.btn_model = QPushButton("选择模型…")
        self.btn_model.clicked.connect(self._choose_model)
        self.btn_default_model = QPushButton("默认")
        self.btn_default_model.setToolTip("使用程序目录下的 yolov8n.pt（需自行下载或联网自动下载）")
        self.btn_default_model.clicked.connect(self._choose_default_model)
        row.addWidget(self.btn_model, 1)
        row.addWidget(self.btn_default_model)
        v.addLayout(row)

        self.model_edit = QLineEdit()
        self.model_edit.setReadOnly(True)
        self.model_edit.setPlaceholderText("未加载模型（.pt / .onnx），识别功能不可用")
        v.addWidget(self.model_edit)

        row = QHBoxLayout()
        self.btn_detect = QPushButton("识别当前画面")
        self.btn_detect.setObjectName("Primary")
        self.btn_detect.clicked.connect(self._detect_now)
        self.detect_auto_check = QCheckBox("自动识别（实时）")
        self.detect_auto_check.setChecked(True)
        self.detect_auto_check.setToolTip(
            "框选区域后自动持续识别，无需再点按钮。\n"
            "取消勾选即停止自动识别，回到按需识别（点「识别当前画面」）。"
        )
        self.detect_auto_check.toggled.connect(self._on_auto_toggled)
        self.preview_pause_check = QCheckBox("省电（暂停预览）")
        self.preview_pause_check.setChecked(False)
        self.preview_pause_check.setToolTip(
            "勾选后暂停主预览画面重绘，降低长时间挂机的 CPU/GPU 占用；\n"
            "YOLO 识别、小地图定位与自动吃药仍正常全速运行。")
        row.addWidget(self.btn_detect, 1)
        row.addWidget(self.detect_auto_check)
        row.addWidget(self.preview_pause_check)
        v.addLayout(row)

        dev_row = QHBoxLayout()
        dev_row.addWidget(QLabel("推理设备"))
        self.infer_device = QComboBox()
        self.infer_device.addItem("自动（有 GPU 用 GPU）", "auto")
        self.infer_device.addItem("CPU", "cpu")
        self.infer_device.addItem("GPU 0", "0")
        self.infer_device.setToolTip(
            "只影响 YOLO 模型推理，不影响抓屏/小地图 CV。\n"
            "CPU 兼容性最好；GPU 需要 CUDA 版 torch 与可用的 NVIDIA 显卡。\n"
            "切换后下一帧识别即生效，无需重新加载模型。")
        idx = self.infer_device.findData(
            str(self.capture_config.get("infer_device") or "auto"))
        self.infer_device.setCurrentIndex(idx if idx >= 0 else 0)
        self.infer_device.currentIndexChanged.connect(self._on_infer_device_changed)
        dev_row.addWidget(self.infer_device, 1)
        v.addLayout(dev_row)

        self.model_status = QLabel("模型：未加载")
        self.model_status.setObjectName("Hint")
        self.model_status.setWordWrap(True)
        v.addWidget(self.model_status)
        lay_screen.addWidget(g_model)

        # ---------------- 统计 ----------------
        g_stats = QGroupBox("3 · 检测统计")
        v = QVBoxLayout(g_stats)
        self.stats_table = QTableWidget(0, 3)
        self.stats_table.setHorizontalHeaderLabels(["类别", "数量", "最高置信度"])
        self.stats_table.verticalHeader().setVisible(False)
        self.stats_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.stats_table.setSelectionMode(QTableWidget.NoSelection)
        self.stats_table.horizontalHeader().setStretchLastSection(True)
        self.stats_table.setMinimumHeight(130)
        v.addWidget(self.stats_table)

        lay_screen.addWidget(g_stats)

        # ---------------- 按键与攻击 ----------------
        g_keys = QGroupBox("4 · 按键与攻击（脚本）")
        v = QVBoxLayout(g_keys)
        key_form = QFormLayout()
        # 角色ID / 名字模板 / 帽子辅助 / 帽子颜色 / 帽子状态 → 归入「屏幕与识别」标签页
        g_realme = QGroupBox("角色识别辅助（名字模板 / 帽子）")
        realme_form = QFormLayout(g_realme)
        self.attack_key_edit = QLineEdit(str(self.key_config["attack_key"]))
        self.attack_key_edit.setMaxLength(16)
        self.attack_key_edit.setToolTip("脚本持续攻击用的按键名，例如 z / x / space")
        self.attack_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("攻击键", self.attack_key_edit)

        self.realme_name_edit = QLineEdit(
            str(self.key_config.get("realme_id") or "Sakalili"))
        self.realme_name_edit.setMaxLength(32)
        self.realme_name_edit.setToolTip(
            "角色名字（如 Sakalili），用于名字牌模板匹配辅助识别 realme")
        self.realme_name_edit.editingFinished.connect(self._save_key_config_now)
        # 角色ID 放在「屏幕与识别」标签页的名字模板上方
        realme_form.addRow("角色ID", self.realme_name_edit)

        self.realme_facing_combos = {}
        facing_row = QHBoxLayout()
        for suffix, default in (("l", "left"), ("m", "right"), ("r", "middle")):
            facing_row.addWidget(QLabel("realme_" + suffix))
            combo = QComboBox()
            for label, value in (("朝左", "left"), ("朝右", "right"),
                                 ("中间", "middle"), ("不提供朝向", "none")):
                combo.addItem(label, value)
            combo.setCurrentIndex(max(0, combo.findData(str(
                self.key_config.get("realme_facing_" + suffix, default)))))
            combo.setToolTip("只配置朝向；realme_l/m/r 都始终参与主角色锁定")
            combo.currentIndexChanged.connect(self._save_key_config_now)
            self.realme_facing_combos[suffix] = combo
            facing_row.addWidget(combo)
        facing_row.addStretch(1)
        key_form.addRow("类别朝向", facing_row)

        self.realme_name_status = QLabel("")
        self.realme_name_status.setStyleSheet("color:#8a8a8a;")
        self.realme_name_btn = QPushButton("学习名字模板")
        self.realme_name_btn.setToolTip(
            "点击后在画面上框选角色的名字文字，预览确认后保存为模板")
        self.realme_name_btn.clicked.connect(self._on_learn_realme_name)
        name_row = QHBoxLayout()
        name_row.addWidget(self.realme_name_status, 1)
        name_row.addWidget(self.realme_name_btn)
        realme_form.addRow("名字模板", name_row)
        self._refresh_realme_name_status()

        self.realme_hat_check = QCheckBox("启用帽子辅助（保守加成，最多 +25%）")
        self.realme_hat_check.setChecked(
            bool(self.key_config.get("realme_hat_enabled", True)))
        self.realme_hat_check.toggled.connect(self._save_key_config_now)
        self.realme_hat_tpl_btn = QPushButton("截取帽子模板")
        self.realme_hat_tpl_btn.clicked.connect(self._on_hat_template)
        hat_tpl_row = QHBoxLayout()
        hat_tpl_row.addWidget(self.realme_hat_check, 1)
        hat_tpl_row.addWidget(self.realme_hat_tpl_btn)
        realme_form.addRow("帽子辅助", hat_tpl_row)

        self._hat_hsv = list(self.key_config.get("realme_hat_hsv") or [])
        self.hat_color_combo = QComboBox()
        for label, hsv in (("未设置", []), ("绿色", [60, 150, 150]),
                           ("黄色", [30, 160, 160]), ("红色", [0, 170, 150]),
                           ("蓝色", [110, 150, 150]), ("紫色", [140, 140, 140]),
                           ("自定义 / 画面取色", None)):
            self.hat_color_combo.addItem(label, hsv)
        color_index = 0
        if self._hat_hsv:
            color_index = self.hat_color_combo.count() - 1
            for i in range(1, self.hat_color_combo.count() - 1):
                if list(self.hat_color_combo.itemData(i)) == self._hat_hsv:
                    color_index = i
                    break
        self.hat_color_combo.setCurrentIndex(color_index)
        self.hat_color_combo.currentIndexChanged.connect(self._on_hat_color_preset)
        self.hat_color_btn = QPushButton("画面取色")
        self.hat_color_btn.clicked.connect(self._on_hat_pick_color)
        hat_color_row = QHBoxLayout()
        hat_color_row.addWidget(self.hat_color_combo, 1)
        hat_color_row.addWidget(self.hat_color_btn)
        realme_form.addRow("帽子颜色", hat_color_row)
        self.realme_hat_status = QLabel("")
        self.realme_hat_status.setStyleSheet("color:#8a8a8a;")
        realme_form.addRow("帽子状态", self.realme_hat_status)
        self._refresh_realme_hat_status()
        # 五角星辅助：头顶金色五角星，只加分不扣分，默认开（保持原有行为）
        self.realme_star_check = QCheckBox(
            "启用五角星辅助（头顶金色五角星，只加分，最多 +50%）")
        self.realme_star_check.setToolTip(
            "勾选后：多个 realme 候选分不开时，用头顶金色五角星模板匹配决胜；\n"
            "找不到星不扣分。取消勾选关闭该辅助。修改后脚本下次启动生效。")
        self.realme_star_check.setChecked(
            bool(self.key_config.get("realme_star_enabled", True)))
        self.realme_star_check.toggled.connect(self._save_key_config_now)
        realme_form.addRow("五角星辅助", self.realme_star_check)
        lay_screen.addWidget(g_realme)

        self.group_attack_check = QCheckBox("启用群体攻击（范围内 ≥2 只怪用群攻键）")
        self.group_attack_check.setChecked(
            bool(self.key_config.get("group_attack_enabled", False)))
        self.group_attack_check.setToolTip(
            "勾选后：攻击范围内若同时有 2 只及以上 monster，就按「群体攻击键」；\n"
            "只有 1 只时仍按普通攻击键。不勾选则永远用普通攻击键。\n"
            "修改后脚本下次启动生效。")
        self.group_attack_check.toggled.connect(self._save_key_config_now)
        key_form.addRow("", self.group_attack_check)

        self.group_attack_key_edit = QLineEdit(
            str(self.key_config.get("group_attack_key", "x")))
        self.group_attack_key_edit.setMaxLength(16)
        self.group_attack_key_edit.setToolTip(
            "群体攻击键（例如范围技能键）。仅在勾选「启用群体攻击」且\n"
            "攻击范围内有 2 只及以上 monster 时使用。")
        self.group_attack_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("群体攻击键", self.group_attack_key_edit)

        self.group_enemy_check = QCheckBox("启用聚怪站位")
        self.group_enemy_check.setChecked(
            bool(self.key_config.get("group_enemy_enabled", False)))
        self.group_enemy_check.setToolTip(
            "勾选后：所有挂机模式（平台巡逻/双层/多层/全图巡路）都会先把角色移到\n"
            "「能同时覆盖最多怪物」的站位再开打；\n"
            "不勾选：怪物一进攻击范围就直接攻击，不做聚怪走位。\n"
            "修改后脚本下次启动生效。")
        self.group_enemy_check.toggled.connect(self._save_key_config_now)
        key_form.addRow("", self.group_enemy_check)

        self.jump_key_edit = QLineEdit(str(self.key_config.get("jump_key", "c")))
        self.jump_key_edit.setMaxLength(16)
        self.jump_key_edit.setToolTip("平台/巡路卡住时按一下的跳跃键，例如 c / space")
        self.jump_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("跳跃键", self.jump_key_edit)

        self.teleport_key_edit = QLineEdit(str(self.key_config.get("teleport_key", "g")))
        self.teleport_key_edit.setMaxLength(16)
        self.teleport_key_edit.setToolTip("瞬移/回城键（全图巡路阶段使用）")
        self.teleport_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("瞬移键", self.teleport_key_edit)

        self.loot_enabled_check = QCheckBox(
            "启用自动拾取（全图巡路检测到掉落物时按拾取键）")
        self.loot_enabled_check.setChecked(
            bool(self.key_config.get("loot_enabled", False)))
        self.loot_enabled_check.setToolTip(
            "勾选后，全图巡路在无贴脸怪且检测到掉落物时自动按拾取键；默认不勾选。")
        self.loot_enabled_check.toggled.connect(self._save_key_config_now)
        key_form.addRow("", self.loot_enabled_check)

        self.loot_key_edit = QLineEdit(str(self.key_config.get("loot_key", "z")))
        self.loot_key_edit.setMaxLength(16)
        self.loot_key_edit.setToolTip("拾取掉落物按键，例如 z / x / f")
        self.loot_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("拾取键", self.loot_key_edit)

        # 自动吃药：总开关（勾选才启用 OCR 与脚本按键）+ 加血/加蓝键 + 吃药比例
        self.potion_enabled_check = QCheckBox(
            "启用自动吃药（OCR 实时识别血条/蓝条，低于比例按加血/加蓝键）")
        self.potion_enabled_check.setChecked(
            bool(self.key_config.get("potion_enabled", False)))
        self.potion_enabled_check.setToolTip(
            "勾选后才启用：后台 OCR 实时识别「血条」「蓝条区域」数字，\n"
            "并把结果写给挂机脚本；血量/蓝量低于设定比例时按对应药键。\n"
            "不勾选 = 完全关闭（不做 OCR、脚本不按药键），默认不勾选。")
        self.potion_enabled_check.toggled.connect(self._on_potion_enabled_toggled)
        key_form.addRow("", self.potion_enabled_check)

        self.heal_key_edit = QLineEdit(str(self.key_config.get("heal_key", "1")))
        self.heal_key_edit.setMaxLength(16)
        self.heal_key_edit.setToolTip(
            "自动吃药：血量低于设定比例时按一下的按键（如 1 / q / pageup）。\n"
            "只在脚本挂机时生效，修改后需重启脚本。")
        self.heal_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("加血键", self.heal_key_edit)

        self.mana_key_edit = QLineEdit(str(self.key_config.get("mana_key", "2")))
        self.mana_key_edit.setMaxLength(16)
        self.mana_key_edit.setToolTip(
            "自动吃药：蓝量低于设定比例时按一下的按键（如 2 / e / pagedown）。\n"
            "只在脚本挂机时生效，修改后需重启脚本。")
        self.mana_key_edit.editingFinished.connect(self._save_key_config_now)
        key_form.addRow("加蓝键", self.mana_key_edit)

        potion_row = QHBoxLayout()
        potion_row.setSpacing(6)
        self.hp_potion_spin = QSpinBox()
        self.hp_potion_spin.setRange(0, 100)
        self.hp_potion_spin.setSingleStep(5)
        self.hp_potion_spin.setSuffix(" %")
        self.hp_potion_spin.setFixedWidth(72)
        self.hp_potion_spin.setValue(int(self.key_config.get("hp_potion_pct", 0)))
        self.hp_potion_spin.setToolTip(
            "血量低于该百分比时按「加血键」；0 = 关闭。\n"
            "百分比由「血条」区域 OCR 识别出的 当前值/最大值 自动计算。")
        self.hp_potion_spin.valueChanged.connect(self._save_key_config_now)
        self.mp_potion_spin = QSpinBox()
        self.mp_potion_spin.setRange(0, 100)
        self.mp_potion_spin.setSingleStep(5)
        self.mp_potion_spin.setSuffix(" %")
        self.mp_potion_spin.setFixedWidth(72)
        self.mp_potion_spin.setValue(int(self.key_config.get("mp_potion_pct", 0)))
        self.mp_potion_spin.setToolTip(
            "蓝量低于该百分比时按「加蓝键」；0 = 关闭。\n"
            "百分比由「蓝条区域」OCR 识别出的 当前值/最大值 自动计算。")
        self.mp_potion_spin.valueChanged.connect(self._save_key_config_now)
        potion_row.addWidget(QLabel("血<"))
        potion_row.addWidget(self.hp_potion_spin)
        potion_row.addWidget(QLabel("蓝<"))
        potion_row.addWidget(self.mp_potion_spin)
        potion_row.addStretch(1)
        key_form.addRow("吃药比例", potion_row)
        self._wheel_safe(self.hp_potion_spin, self.mp_potion_spin)
        self.vital_ocr_label = QLabel("")
        self.vital_ocr_label.setObjectName("Hint")
        self.vital_ocr_label.setWordWrap(True)
        self.vital_ocr_label.setToolTip(
            "血条 / 蓝条区域在「屏幕与识别」标签页的「拖框目标」里选择：\n"
            "选「血条」或「蓝条区域」后在左侧预览图上按住左键拖框，右键可清除当前目标。\n"
            "区域随识别区自动持久化，并随「导出按键配置」一起导出 / 导入。")
        key_form.addRow("OCR 状态", self.vital_ocr_label)
        self._refresh_vital_label()

        self.backend_combo = QComboBox()
        self.backend_combo.addItem("物理输出（串口 ESP32-S3，默认）", "serial")
        self.backend_combo.addItem("前台 SendInput", "foreground")
        self.backend_combo.addItem("窗口后台 PostMessage（失焦可用）", "background")
        self.backend_combo.addItem("Moonlight 后台注入（失焦可用）", "moonlight")
        idx = self.backend_combo.findData(
            str(self.key_config.get("input_backend", "serial")))
        self.backend_combo.setCurrentIndex(max(0, idx))
        self.backend_combo.setToolTip(
            "物理输出（默认）：键鼠指令经串口发给 ESP32-S3（115200 8N1）。\n"
            "前台：按键/鼠标发给当前前台窗口。\n"
            "窗口后台：PostMessage 发给「窗口抓取」当前选定的窗口，支持客户区点击、"
            "滚轮与 Unicode 文本；请先应用窗口抓取。\n"
            "Moonlight 后台：把 SDL 键盘/鼠标事件投进 Moonlight 进程，"
            "串流窗口失焦也能操作远端（相对鼠标）。\n"
            "串口打不开时会记日志并回退前台；改动在下次启动脚本时生效。")
        self.backend_combo.currentIndexChanged.connect(self._on_backend_changed)
        self._wheel_safe(self.backend_combo)
        key_form.addRow("输入后端", self.backend_combo)

        port_row = QHBoxLayout()
        self.serial_port_combo = QComboBox()
        self.serial_port_combo.setEditable(True)
        self.serial_port_combo.setMinimumWidth(170)
        self.serial_port_combo.setToolTip(
            "ESP32-S3 所在串口（如 COM4）。留空自动选择 USB 串口；"
            "插拔后点「刷新串口」")
        self.btn_serial_refresh = QPushButton("刷新串口")
        self.btn_serial_refresh.clicked.connect(self._refresh_serial_ports)
        port_row.addWidget(self.serial_port_combo, 1)
        port_row.addWidget(self.btn_serial_refresh)
        key_form.addRow("串口", port_row)
        self._refresh_serial_ports(initial=True)
        self.serial_port_combo.currentIndexChanged.connect(self._on_serial_port_changed)
        if self.serial_port_combo.lineEdit() is not None:
            self.serial_port_combo.lineEdit().editingFinished.connect(
                self._on_serial_port_changed)

        self.mode_combo = QComboBox()
        self.mode_combo.addItem("平台巡逻", "platform_patrol")
        self.mode_combo.addItem("双层挂机", "dual_layer")
        self.mode_combo.addItem("多层挂机", "multi_layer")
        self.mode_combo.addItem("全图巡路", "patrol")
        idx = self.mode_combo.findData(str(self.key_config.get("grind_mode", "platform_patrol")))
        self.mode_combo.setCurrentIndex(max(0, idx))
        self.mode_combo.setToolTip(
            "平台巡逻：黄菱形在容错圈内时，追 realme 寻怪范围内最近的怪，"
            "进攻击范围后开打，不在圈内先回平台中心；"
            "双层挂机：在小地图上画一条绳子（直线）和两个安全区；无怪时走向绳子附近，"
            "根据角色在线上/下方执行跳跃切换层；越出安全区边界会触发保护；"
            "多层挂机：双层挂机的升级版，支持多层地图与自动跳跃；"
            "全图巡路：自动识别当前地图 + 寻路 + 寻怪 + 聚怪的一体化方案")
        self.mode_combo.currentIndexChanged.connect(self._save_key_config_now)
        self.mode_combo.currentIndexChanged.connect(self._refresh_patrol_overlay)
        key_form.addRow("挂机模式", self.mode_combo)

        # 全图巡路：地图搜索（模糊匹配名称库）→ 下拉选择 → 写入 fullmap_map_id
        self.map_search_edit = QLineEdit()
        self.map_search_edit.setPlaceholderText("输入地图名搜索，如：磨菇村 / 南港")
        self.map_search_edit.setToolTip(
            "按「街道+地图名」模糊匹配地图库；输入后在下拉框选择目标地图")
        self.map_search_edit.textChanged.connect(self._on_map_search_changed)
        canvas_form.addRow("地图搜索", self.map_search_edit)

        self.map_pick_combo = QComboBox()
        self.map_pick_combo.setToolTip(
            "匹配到的地图；选中即写入配置，全图巡路用该 map_id 加载平台/传送门")
        # BUG-4：currentIndexChanged 在「点击与静默选中同项」时不触发——
        # 搜索重填后 currentIndex 被 blockSignals 静默置 0，点击第一项
        # 0→0 无变化 → 信号丢失。改用 activated（用户点击必触发，
        # 程序化回显不触发，语义恰好）。
        self.map_pick_combo.activated.connect(self._on_map_picked)
        canvas_form.addRow("地图选择", self.map_pick_combo)

        # 全图巡路：巡路平台与绳子多选（不勾=全图；勾选后仅按所选平台与绳子规划并校验闭环）
        self.platform_filter_combo = _CheckableComboBox()
        self.platform_filter_combo.setToolTip(
            "全图巡路的巡路平台 / 绳子（可多选）：\n"
            "- 勾选后只按所选平台（P）与绳/梯（R/L）规划巡路路径；\n"
            "- 选完自动检测是否能构成闭环并提示「可以闭环」或「巡路无法闭环」；\n"
            "- 全部不勾 = 全图巡路；按地图分别保存，换图自动切换。")
        self.platform_filter_combo.rowToggled.connect(self._on_platform_filter_row)
        canvas_form.addRow("巡路平台/绳", self.platform_filter_combo)

        self.patrol_loop_status_label = QLabel("全图巡路（未限制）")
        self.patrol_loop_status_label.setStyleSheet("color: #8b949e; font-size: 12px;")
        canvas_form.addRow("闭环校验", self.patrol_loop_status_label)

        # 全图巡路：拉黑平台/绳子多选（勾上的平台/绳在脚本侧从拓扑里剔除，不再当平台/绳子用）
        self.blacklist_filter_combo = _CheckableComboBox()
        self.blacklist_filter_combo.setToolTip(
            "全图巡路的拉黑平台 / 绳子（可多选）：\n"
            "- 拉黑的平台不作为巡路目标（不把它当平台处理，路径仍可路过）；\n"
            "- 拉黑的绳子/梯子不再用于爬绳、跳抓等动作；\n"
            "- 按地图分别保存，换图自动切换；全不勾 = 不拉黑。")
        self.blacklist_filter_combo.rowToggled.connect(self._on_blacklist_filter_row)
        canvas_form.addRow("拉黑平台", self.blacklist_filter_combo)

        # 全图巡路动作类型总开关（勾选启用，取消后规划路径时跳过该类高风险动作边）
        edge_row = QHBoxLayout()
        edge_row.setContentsMargins(0, 0, 0, 0)
        edge_row.setSpacing(8)
        self.fullmap_jump_grab_check = QCheckBox("跳抓")
        self.fullmap_jump_grab_check.setChecked(
            bool(self.key_config.get("fullmap_enable_jump_grab", True)))
        self.fullmap_jump_grab_check.setToolTip("允许全图巡路使用「跳抓绳/梯」边")
        self.fullmap_jump_grab_check.toggled.connect(self._on_fullmap_edge_toggle)
        self.fullmap_rope_jump_check = QCheckBox("绳跳")
        self.fullmap_rope_jump_check.setChecked(
            bool(self.key_config.get("fullmap_enable_rope_jump", True)))
        self.fullmap_rope_jump_check.setToolTip("允许全图巡路使用「绳上左右跳」边")
        self.fullmap_rope_jump_check.toggled.connect(self._on_fullmap_edge_toggle)
        self.fullmap_long_drop_check = QCheckBox("长落")
        self.fullmap_long_drop_check.setChecked(
            bool(self.key_config.get("fullmap_enable_long_drop", True)))
        self.fullmap_long_drop_check.setToolTip("允许全图巡路使用「远跳长落」边")
        self.fullmap_long_drop_check.toggled.connect(self._on_fullmap_edge_toggle)
        edge_row.addWidget(self.fullmap_jump_grab_check)
        edge_row.addWidget(self.fullmap_rope_jump_check)
        edge_row.addWidget(self.fullmap_long_drop_check)
        edge_row.addStretch(1)
        canvas_form.addRow("巡路动作", edge_row)

        self._init_map_selection()
        # 延后到事件循环：拓扑构建可能耗时，不阻塞界面搭建
        QTimer.singleShot(0, self._refresh_platform_filter)

        # 画布视图：全图巡路自动拼接的小地图 + 黄点实时位置（内嵌在画布视图标签页顶部）
        self.btn_canvas_view = QPushButton("显示画布视图")
        self.btn_canvas_view.setCheckable(True)
        self.btn_canvas_view.setToolTip(
            "在「画布视图」标签页顶部内嵌显示全图巡路按滚动偏移累积拼接的小地图，\n"
            "黄点为当前画布坐标位置；换图自动重置。")
        self.btn_canvas_view.setChecked(True)
        self.btn_canvas_view.toggled.connect(self._toggle_canvas_dock)
        # 画布视图开关放在画布视图标签页最上方（独立于「画布与地图」分组）
        canvas_top_form.addRow("画布视图", self.btn_canvas_view)
        self._init_canvas_dock()

        self.tolerance_spin = QSpinBox()
        self.tolerance_spin.setRange(0, 5000)
        self.tolerance_spin.setSingleStep(2)
        self.tolerance_spin.setSuffix(" px")
        self.tolerance_spin.setValue(int(self.key_config.get("tolerance_px", 12)))
        self.tolerance_spin.setToolTip("平台挂机的容错半径（小地图上的像素）")
        self.tolerance_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.tolerance_spin)
        key_form.addRow("容错半径", self.tolerance_spin)

        self.patrol_range_w_spin = QSpinBox()
        self.patrol_range_w_spin.setRange(0, 5000)
        self.patrol_range_w_spin.setSingleStep(10)
        self.patrol_range_w_spin.setSuffix(" px")
        self.patrol_range_w_spin.setValue(
            int(self.key_config.get("patrol_range_w_px", 600)))
        self.patrol_range_w_spin.setToolTip(
            "平台巡逻寻怪长方形的水平总宽（屏幕像素，左右方向）。\n"
            "以 realme 当前位置为中心，左右各占一半；与容错半径、攻击范围互相独立。")
        self.patrol_range_w_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.patrol_range_w_spin)
        key_form.addRow("寻怪长度(左右)", self.patrol_range_w_spin)

        self.patrol_range_h_spin = QSpinBox()
        self.patrol_range_h_spin.setRange(0, 5000)
        self.patrol_range_h_spin.setSingleStep(10)
        self.patrol_range_h_spin.setSuffix(" px")
        self.patrol_range_h_spin.setValue(
            int(self.key_config.get("patrol_range_h_px", 600)))
        self.patrol_range_h_spin.setToolTip(
            "平台巡逻寻怪长方形的垂直总高（屏幕像素，上下方向）。\n"
            "以 realme 当前位置为中心，上下各占一半。")
        self.patrol_range_h_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.patrol_range_h_spin)
        key_form.addRow("寻怪宽度(上下)", self.patrol_range_h_spin)

        # 平台巡逻瞬移接近：距离超过阈值时用「方向键 + 瞬移键」靠近，
        # 进入阈值内恢复普通走位；与寻怪长宽、容错半径互相独立。
        # 「启用瞬移」总开关：不勾选时距离/时序置灰，脚本也完全不套用瞬移逻辑。
        self.patrol_teleport_enable_check = QCheckBox("启用瞬移")
        self.patrol_teleport_enable_check.setChecked(
            bool(self.key_config.get("patrol_teleport_enabled", True)))
        self.patrol_teleport_enable_check.setToolTip(
            "勾选后才启用「方向键 + 瞬移键」接近；不勾选时平台巡逻完全\n"
            "退回原来的普通走位，瞬移距离/时序也不生效。")
        self.patrol_teleport_enable_check.toggled.connect(
            self._on_patrol_teleport_enabled_changed)
        key_form.addRow("", self.patrol_teleport_enable_check)

        self.patrol_teleport_dist_spin = QSpinBox()
        self.patrol_teleport_dist_spin.setRange(0, 5000)
        self.patrol_teleport_dist_spin.setSingleStep(10)
        self.patrol_teleport_dist_spin.setSuffix(" px")
        self.patrol_teleport_dist_spin.setValue(
            int(self.key_config.get("patrol_teleport_dist_px", 200)))
        self.patrol_teleport_dist_spin.setToolTip(
            "平台巡逻：目标 monster 与 realme 的距离超过该值（屏幕像素）时，\n"
            "改用「方向键 + 瞬移键」接近；进入该距离内恢复原有走位逻辑。\n"
            "0 = 关闭瞬移接近；与寻怪长宽、容错半径互相独立。")
        self.patrol_teleport_dist_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.patrol_teleport_dist_spin)
        key_form.addRow("瞬移距离", self.patrol_teleport_dist_spin)

        self.patrol_teleport_order_combo = QComboBox()
        self.patrol_teleport_order_combo.addItem("按住方向→按瞬移键", "dir_then_key")
        self.patrol_teleport_order_combo.addItem("先按瞬移键→给方向", "key_then_dir")
        order = str(self.key_config.get("patrol_teleport_order") or "dir_then_key")
        order_idx = self.patrol_teleport_order_combo.findData(order)
        self.patrol_teleport_order_combo.setCurrentIndex(max(0, order_idx))
        self.patrol_teleport_order_combo.setToolTip(
            "瞬移接近时两个键的先后顺序；中间会留一段短间隔，避免同帧冲突。\n"
            "按游戏实际机制选择，不确定时两种都试。")
        self.patrol_teleport_order_combo.currentIndexChanged.connect(
            self._save_key_config_now)
        self._wheel_safe(self.patrol_teleport_order_combo)
        key_form.addRow("瞬移时序", self.patrol_teleport_order_combo)
        self._sync_patrol_teleport_enabled()

        center_row = QHBoxLayout()
        self.btn_pick_center = QPushButton("点选平台中心")
        self.btn_pick_center.setCheckable(True)
        self.btn_pick_center.setToolTip(
            "按下后在左侧预览的小地图区域里点一下，设定平台中心；\n"
            "预览会显示十字和容错圈，坐标保存到 key_config.json")
        self.btn_pick_center.toggled.connect(self._on_pick_center_toggled)
        self.btn_zoom_pick = QPushButton("放大选点…")
        self.btn_zoom_pick.setToolTip(
            "把小地图区域放大 2–6 倍再点平台中心；\n"
            "点击位置会精确换算回小地图局部坐标保存。")
        self.btn_zoom_pick.clicked.connect(
            lambda: self._open_zoom_picker("center"))
        self.center_label = QLabel("平台中心：未设置")
        self.center_label.setObjectName("Hint")
        self.center_label.setWordWrap(True)
        center_row.addWidget(self.btn_pick_center)
        center_row.addWidget(self.btn_zoom_pick)
        v_canvas_center.addLayout(center_row)
        v_canvas_center.addWidget(self.center_label)

        # ---- 双层挂机：绳子 + 安全区 ----
        dual_row = QHBoxLayout()
        self.btn_draw_rope = QPushButton("画绳子")
        self.btn_draw_rope.setToolTip(
            "打开放大窗口画绳子：在放大的小地图上左键点两次定一条**垂直线**；\n"
            "X 锁定第一次点击的位置，第二次只需点绳子上下位置；\n"
            "右键可取消已点的第一个端点。")
        self.btn_draw_rope.clicked.connect(lambda: self._open_zoom_picker("rope"))
        self.btn_pick_rope = QPushButton("取绳点：开始")
        self.btn_pick_rope.setToolTip(
            "把角色站在绳子上，点一下记录起点（取当前黄菱形中心）；\n"
            "再移动到绳子另一端，点第二下记录终点（同样取黄菱形中心）；\n"
            "两点强制垂直、X 取平均，绳子和黄菱形的 X 完全一致，不用手动点准。")
        self.btn_pick_rope.clicked.connect(self._on_pick_rope_point)
        self.btn_clear_rope = QPushButton("清除绳子")
        self.btn_clear_rope.setToolTip("清除已画的绳子")
        self.btn_clear_rope.clicked.connect(self._on_clear_rope)
        self.btn_straighten_rope = QPushButton("拉直绳子")
        self.btn_straighten_rope.setToolTip(
            "把已保存的倾斜绳子全部改成垂直线（X 取原绳子中心，不改变脚本判定的 X）；\n"
            "老配置建议先用这个拉直，之后重画的绳子本身就会锁定垂直。")
        self.btn_straighten_rope.clicked.connect(self._on_straighten_ropes)
        self.btn_draw_safe = QPushButton("画安全区")
        self.btn_draw_safe.setToolTip(
            "打开放大窗口画安全区：在放大的小地图上左键拖框画矩形（最多两个）；\n"
            "右键清除最后一个。")
        self.btn_draw_safe.clicked.connect(lambda: self._open_zoom_picker("safe"))
        self.btn_clear_safe = QPushButton("清除安全区")
        self.btn_clear_safe.setToolTip("清除所有安全区")
        self.btn_clear_safe.clicked.connect(self._on_clear_safe_zones)
        self.btn_draw_tp = QPushButton("点瞬移点")
        self.btn_draw_tp.setToolTip(
            "打开放大窗口点瞬移点：左键逐个添加（下层→上层用），右键撤销最后一个；\n"
            "脚本在下层长时间无怪时会走到最近的瞬移点，按 上+瞬移键 切到上层。")
        self.btn_draw_tp.clicked.connect(lambda: self._open_zoom_picker("tp"))
        self.btn_clear_tp = QPushButton("清除瞬移点")
        self.btn_clear_tp.setToolTip("清除所有瞬移点")
        self.btn_clear_tp.clicked.connect(self._on_clear_teleports)
        dual_row.addWidget(self.btn_draw_rope)
        dual_row.addWidget(self.btn_pick_rope)
        dual_row.addWidget(self.btn_clear_rope)
        dual_row.addWidget(self.btn_draw_tp)
        dual_row.addWidget(self.btn_clear_tp)
        dual_row.addWidget(self.btn_draw_safe)
        dual_row.addWidget(self.btn_clear_safe)
        v_canvas_rope.addLayout(dual_row)
        # 下跳点：上层→下层用，可多个；没有下跳点时脚本原地 下+跳
        drop_row = QHBoxLayout()
        self.btn_draw_drop = QPushButton("点下跳点")
        self.btn_draw_drop.setToolTip(
            "打开放大窗口点下跳点（上层→下层用）：左键逐个添加，右键撤销最后一个。\n"
            "上层无怪切下层时，脚本会走到最近的下跳点再 下+跳；没有下跳点则原地跳。")
        self.btn_draw_drop.clicked.connect(lambda: self._open_zoom_picker("drop"))
        self.btn_clear_drop = QPushButton("清除下跳点")
        self.btn_clear_drop.setToolTip("清除所有下跳点")
        self.btn_clear_drop.clicked.connect(self._on_clear_drop_points)
        drop_row.addWidget(self.btn_draw_drop)
        drop_row.addWidget(self.btn_clear_drop)
        drop_row.addStretch(1)
        v_canvas_rope.addLayout(drop_row)
        # 绳子 / 瞬移点 / 下跳点 / 安全区 可导出成 JSON，换机或重装时一键导入
        dual_io_row = QHBoxLayout()
        self.btn_export_map = QPushButton("导出配置…")
        self.btn_export_map.setToolTip(
            "把当前的绳子 / 瞬移点 / 下跳点 / 安全区导出成 JSON 文件，便于备份或换机导入")
        self.btn_export_map.clicked.connect(self._on_export_minimap_geometry)
        self.btn_import_map = QPushButton("导入配置…")
        self.btn_import_map.setToolTip(
            "从 JSON 文件导入绳子 / 瞬移点 / 下跳点 / 安全区；\n"
            "坐标按小地图实际尺寸自动缩放，导入后立即保存并生效")
        self.btn_import_map.clicked.connect(self._on_import_minimap_geometry)
        dual_io_row.addWidget(self.btn_export_map)
        dual_io_row.addWidget(self.btn_import_map)
        dual_io_row.addWidget(self.btn_straighten_rope)
        dual_io_row.addStretch(1)
        v_canvas_rope.addLayout(dual_io_row)
        self.dual_info_label = QLabel("绳子：未设置 | 瞬移点：未设置 | 安全区：未设置")
        self.dual_info_label.setObjectName("Hint")
        self.dual_info_label.setWordWrap(True)
        v_canvas_rope.addWidget(self.dual_info_label)

        # 休息点：挂机时长到 → 走到休息点 X → 按一次跳跃 → 休息倒计时 → 回到挂机；
        # 关闭即完全恢复原纯挂机，不影响原有巡逻 / 攻击逻辑。
        rest_row = QHBoxLayout()
        self.rest_enabled_check = QCheckBox("启用休息点")
        self.rest_enabled_check.setChecked(
            bool(self.key_config.get("rest_enabled", False)))
        self.rest_enabled_check.setToolTip(
            "开启后：挂机时长到了先普通走位接近，进入「跳跃起点」距离后持续跳跃"
            "到休息点范围内，休息一段时间后返回，如此循环。\n"
            "关闭 = 完全恢复原来的纯挂机。")
        self.rest_enabled_check.toggled.connect(self._on_rest_enabled_toggled)
        self.btn_zoom_pick_rest = QPushButton("放大选休息点…")
        self.btn_zoom_pick_rest.setToolTip(
            "把小地图区域放大后点一下设定休息点；允许选在平台容错圈之外。\n"
            "坐标保存到 key_config.json，供脚本前往/返回。")
        self.btn_zoom_pick_rest.clicked.connect(
            lambda: self._open_zoom_picker("rest"))
        rest_row.addWidget(self.rest_enabled_check)
        rest_row.addWidget(self.btn_zoom_pick_rest)
        v_canvas_rest.addLayout(rest_row)

        rest_time_row = QHBoxLayout()
        self.rest_grind_spin = QSpinBox()
        self.rest_grind_spin.setRange(1, 86400)
        self.rest_grind_spin.setSuffix(" s")
        self.rest_grind_spin.setValue(
            int(self.key_config.get("rest_grind_s", 300)))
        self.rest_grind_spin.setToolTip(
            "每次挂机多久去休息一次（基准值，脚本每次按 ±15% 随机）。")
        self.rest_grind_spin.valueChanged.connect(self._save_key_config_now)
        self.rest_rest_spin = QSpinBox()
        self.rest_rest_spin.setRange(1, 86400)
        self.rest_rest_spin.setSuffix(" s")
        self.rest_rest_spin.setValue(
            int(self.key_config.get("rest_rest_s", 60)))
        self.rest_rest_spin.setToolTip(
            "每次休息多久（基准值，脚本每次按 ±15% 随机）。")
        self.rest_rest_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.rest_grind_spin, self.rest_rest_spin)
        rest_time_row.addWidget(QLabel("挂机时长"))
        rest_time_row.addWidget(self.rest_grind_spin, 1)
        rest_time_row.addWidget(QLabel("休息时长"))
        rest_time_row.addWidget(self.rest_rest_spin, 1)
        v_canvas_rest.addLayout(rest_time_row)

        rest_area_row = QHBoxLayout()
        self.rest_radius_spin = QDoubleSpinBox()
        self.rest_radius_spin.setRange(0.5, 50.0)
        self.rest_radius_spin.setSingleStep(0.5)
        self.rest_radius_spin.setDecimals(1)
        self.rest_radius_spin.setSuffix(" px")
        self.rest_radius_spin.setValue(
            float(self.key_config.get("rest_radius_px", 6.0)))
        self.rest_radius_spin.setToolTip(
            "休息点范围半径（小地图像素）：dx²+dy² 在圆内才算到达；"
            "休息期间离开会自动走回。默认 6px。")
        self.rest_radius_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.rest_radius_spin)
        rest_area_row.addWidget(QLabel("范围半径"))
        rest_area_row.addWidget(self.rest_radius_spin, 1)
        self.rest_jump_spin = QDoubleSpinBox()
        self.rest_jump_spin.setRange(0.0, 500.0)
        self.rest_jump_spin.setSingleStep(5.0)
        self.rest_jump_spin.setDecimals(0)
        self.rest_jump_spin.setSuffix(" px")
        self.rest_jump_spin.setValue(
            float(self.key_config.get("rest_jump_start_px", 40.0)))
        self.rest_jump_spin.setToolTip(
            "水平距离小于它才进入「持续跳跃靠近」；之前只普通走位。默认 40px。")
        self.rest_jump_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.rest_jump_spin)
        rest_area_row.addWidget(QLabel("跳跃起点"))
        rest_area_row.addWidget(self.rest_jump_spin, 1)
        v_canvas_rest.addLayout(rest_area_row)

        self.rest_label = QLabel("休息点：未设置")
        self.rest_label.setObjectName("Hint")
        self.rest_label.setWordWrap(True)
        v_canvas_rest.addWidget(self.rest_label)

        v.addLayout(key_form)

        self.range_spins: dict[str, QSpinBox] = {}
        rng_row1 = QHBoxLayout()
        rng_row2 = QHBoxLayout()
        for side, label, row, tip in (
                ("up", "上", rng_row1, "以 realme 框为基准向上外扩的像素"),
                ("down", "下", rng_row1, "以 realme 框为基准向下外扩的像素"),
                ("forward", "前方", rng_row2,
                 "角色朝向前方的攻击距离（单方向，攻击矩形随朝向旋转）")):
            box = QSpinBox()
            box.setRange(0, 3000)
            box.setSingleStep(5)
            box.setSuffix(" px")
            box.setFixedWidth(76)
            box.setValue(int(self._attack_range.get(side, 0)))
            box.setToolTip(tip)
            box.valueChanged.connect(self._save_key_config_now)
            self.range_spins[side] = box
            row.addWidget(QLabel(label))
            row.addWidget(box, 1)
        v.addLayout(rng_row1)
        v.addLayout(rng_row2)

        # 群攻范围（横向，左右各一个方向；仅勾选群攻时生效）
        rng_row3 = QHBoxLayout()
        rng_row3.addWidget(QLabel("群攻横向(左右)"))
        self.group_range_spin = QSpinBox()
        self.group_range_spin.setRange(0, 3000)
        self.group_range_spin.setSingleStep(5)
        self.group_range_spin.setSuffix(" px")
        self.group_range_spin.setFixedWidth(76)
        self.group_range_spin.setValue(int(
            self.key_config.get("group_attack_range", 250)))
        self.group_range_spin.setToolTip(
            "启用群体攻击时的横向范围：角色左右各方向的像素，"
            "形成以角色为中心的对称矩形；上下仍沿用上面的上/下值。")
        self.group_range_spin.valueChanged.connect(self._save_key_config_now)
        rng_row3.addWidget(self.group_range_spin, 1)
        v.addLayout(rng_row3)

        self._wheel_safe(*self.range_spins.values(), self.group_range_spin)
        key_hint = QLabel(
            "攻击判定：realme 框按「上/下/前方」像素外扩后得到朝向前方的攻击矩形，"
            "范围内出现 monster*（monster、monster1…）→ 按住攻击键；"
            "启用群体攻击时：范围内 ≥2 只怪改用群攻键，且横向范围改用「群攻横向」值。"
            "脚本桥接报告 shapes 小游戏进行中时禁止攻击。"
            "这里的改动保存为 key_config.json，"
            "重新启动脚本后生效（运行中的脚本不热更新）。")
        key_hint.setObjectName("Hint")
        key_hint.setWordWrap(True)
        v.addWidget(key_hint)

        # 4 个定时按键：按键名 / 按住时长 / 间隔都可改；间隔是固定基准，
        # 实际按住时长由脚本按 ±15% 随机（下限 60ms）
        self.timed_enabled: list[QCheckBox] = []
        self.timed_key_edit: list[QLineEdit] = []
        self.timed_hold: list[QDoubleSpinBox] = []
        self.timed_interval: list[QDoubleSpinBox] = []
        for index, slot in enumerate(self.key_config["timed_keys"]):
            row1 = QHBoxLayout()
            enable = QCheckBox(f"定时 {index + 1}")
            enable.setChecked(bool(slot["enabled"]))
            enable.toggled.connect(self._save_key_config_now)
            key_edit = QLineEdit(str(slot["key"]))
            key_edit.setMaxLength(16)
            key_edit.setFixedWidth(48)
            key_edit.setToolTip("游戏里的按键名，例如 1 / f / space")
            key_edit.editingFinished.connect(self._save_key_config_now)
            hold = QDoubleSpinBox()
            hold.setRange(0.01, 10.0)
            hold.setDecimals(2)
            hold.setSingleStep(0.05)
            hold.setSuffix(" s")
            hold.setFixedWidth(70)
            hold.setValue(float(slot["hold"]))
            hold.setToolTip("单次按住时长基准（秒）；每次按下按 ±15% 随机，不低于 60ms")
            hold.valueChanged.connect(self._save_key_config_now)
            interval = QDoubleSpinBox()
            interval.setRange(1.0, 86400.0)
            interval.setDecimals(1)
            interval.setSingleStep(10.0)
            interval.setSuffix(" s")
            interval.setFixedWidth(82)
            interval.setValue(max(1.0, float(slot.get("interval", 1.0))))
            interval.setToolTip("距上次实际触发的秒数（固定基准，不做随机）")
            interval.valueChanged.connect(self._save_key_config_now)
            row1.addWidget(enable)
            row1.addWidget(key_edit, 1)
            row2 = QHBoxLayout()
            row2.setSpacing(6)
            row2.addWidget(QLabel("按住"))
            row2.addWidget(hold)
            row2.addWidget(QLabel("每"))
            row2.addWidget(interval)
            row2.addStretch(1)
            v.addLayout(row1)
            v.addLayout(row2)
            self.timed_enabled.append(enable)
            self.timed_key_edit.append(key_edit)
            self.timed_hold.append(hold)
            self.timed_interval.append(interval)
        self._wheel_safe(*self.timed_hold, *self.timed_interval)

        # 按键标签页配置导入 / 导出（JSON）：只处理「按键」标签页自己的参数，
        # 不碰角色识别辅助 / 画布 / 屏幕与识别 / 自动化等其它标签页的配置。
        key_io_row = QHBoxLayout()
        self.btn_export_key_cfg = QPushButton("导出按键配置…")
        self.btn_export_key_cfg.setToolTip(
            "只导出「按键」标签页当前配置（按键 / 攻击 / 挂机模式 / 巡逻与瞬移 / "
            "攻击范围 / 定时按键 / 自动吃药与血条蓝条区域比例）成 JSON 文件；"
            "不含其它标签页的参数")
        self.btn_export_key_cfg.clicked.connect(self._on_export_key_attack_config)
        self.btn_import_key_cfg = QPushButton("导入按键配置…")
        self.btn_import_key_cfg.setToolTip(
            "从 JSON 文件导入「按键」标签页配置：只覆盖文件里出现的按键页字段，\n"
            "血条/蓝条区域按比例还原；其它标签页参数保持不变；\n"
            "导入后立即保存并刷新界面；运行中的脚本需重启后生效")
        self.btn_import_key_cfg.clicked.connect(self._on_import_key_attack_config)
        key_io_row.addWidget(self.btn_export_key_cfg)
        key_io_row.addWidget(self.btn_import_key_cfg)
        key_io_row.addStretch(1)
        v.addLayout(key_io_row)
        lay_keys.addWidget(g_keys)

        # ---------------- 脚本 ----------------
        g_script = QGroupBox("5 · 键鼠自动化脚本")
        v = QVBoxLayout(g_script)
        self.btn_load_script = QPushButton("加载 .py 脚本…")
        self.btn_load_script.clicked.connect(self._load_script)
        v.addWidget(self.btn_load_script)

        self.script_label = QLabel("脚本：未加载")
        self.script_label.setObjectName("Hint")
        self.script_label.setWordWrap(True)
        v.addWidget(self.script_label)

        warn = QLabel(
            "⚠ 风险提示：脚本会以当前用户权限真实操作键盘和鼠标（移动、点击、输入）。"
            "请只加载你信任的脚本；加载后不会自动执行，必须手动点击「运行」。"
        )
        warn.setObjectName("Warn")
        warn.setWordWrap(True)
        v.addWidget(warn)

        self.risk_check = QCheckBox("我已知悉风险，运行后果由我承担")
        self.risk_check.toggled.connect(self._update_script_buttons)
        v.addWidget(self.risk_check)

        # 与「运行/停止」共用同一条启停链路：勾选=运行，取消=停止；
        # 热键/按钮/异常退出/急停/关窗都会把勾选状态同步回来。
        self.auto_check = QCheckBox("开始挂机")
        self.auto_check.setToolTip(
            "勾选：按当前选择的模式启动脚本（等同「运行」）。\n"
            "取消：停止脚本（等同「停止」）。\n"
            "F11 启动、F12 急停、脚本自行退出、关窗都会自动同步这个勾选框。")
        self.auto_check.toggled.connect(self._on_auto_toggle)
        v.addWidget(self.auto_check)

        self.reconnect_check = QCheckBox("断线后自动重连（仅挂机脚本运行时）")
        self.reconnect_check.setChecked(bool(self.key_config.get("reconnect_enabled", False)))
        self.reconnect_check.setToolTip(
            "参考图连续两个新鲜帧确认后才接管；先释放全部按键并停止战斗，"
            "地图就绪两帧后恢复。F12/停止始终优先。参考图目录可在 key_config.json 配置。")
        self.reconnect_check.toggled.connect(self._save_key_config_now)
        v.addWidget(self.reconnect_check)
        reconnect_form = QFormLayout()
        self.reconnect_mode_combo = QComboBox()
        self.reconnect_mode_combo.addItem("自动识别官方/经典登录页", "auto")
        self.reconnect_mode_combo.addItem("官方登录页", "official")
        self.reconnect_mode_combo.addItem("经典登录页", "classic")
        idx = self.reconnect_mode_combo.findData(
            str(self.key_config.get("reconnect_login_mode", "auto")))
        self.reconnect_mode_combo.setCurrentIndex(max(0, idx))
        self.reconnect_mode_combo.currentIndexChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.reconnect_mode_combo)
        reconnect_form.addRow("登录页", self.reconnect_mode_combo)
        self.reconnect_account_edit = QLineEdit(
            str(self.key_config.get("reconnect_account", "")))
        self.reconnect_account_edit.setMaxLength(256)
        self.reconnect_account_edit.editingFinished.connect(self._save_key_config_now)
        reconnect_form.addRow("账号", self.reconnect_account_edit)
        self.reconnect_password_edit = QLineEdit()
        self.reconnect_password_edit.setEchoMode(QLineEdit.Password)
        self.reconnect_password_edit.setMaxLength(512)
        self.reconnect_password_edit.setPlaceholderText(
            "已保存 DPAPI 密文；留空保持不变"
            if self.key_config.get("reconnect_password_dpapi") else
            "输入后仅保存当前 Windows 用户的 DPAPI 密文")
        self.reconnect_password_edit.editingFinished.connect(self._save_key_config_now)
        reconnect_form.addRow("密码", self.reconnect_password_edit)
        v.addLayout(reconnect_form)

        row = QHBoxLayout()
        self.btn_run = QPushButton("运行")
        self.btn_run.setObjectName("Primary")
        self.btn_run.setToolTip(
            "只做链路准备：启动脚本桥接监听，由主程序执行插件 move_px/click；\n"
            "不启动挂机脚本、不触发识别。勾选「开始挂机」才真正挂机。")
        self.btn_run.clicked.connect(self._run_link)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setObjectName("Danger")
        self.btn_stop.setToolTip(
            "与 F12 急停完全同一条路径：立即终止挂机脚本、断开 UGP1，\n"
            "补发全零状态帧并关闭串口，然后复位待机状态。\n"
            "（实时预览/识别不受影响，需要停请取消「实时预览」。）")
        self.btn_stop.clicked.connect(lambda: self._on_panic("停止按钮"))
        row.addWidget(self.btn_run)
        row.addWidget(self.btn_stop)
        v.addLayout(row)

        self.stop_hint = QLabel(
            "全局热键：F11 启动脚本 / F12 急停（立即中断脚本并补发所有按键释放）")
        self.stop_hint.setObjectName("Hint")
        self.stop_hint.setWordWrap(True)
        v.addWidget(self.stop_hint)

        log_bar = QHBoxLayout()
        log_title = QLabel("脚本日志")
        log_title.setObjectName("Hint")
        log_bar.addWidget(log_title)
        log_bar.addStretch(1)
        self.log_filter_combo = QComboBox()
        self.log_filter_combo.addItem("全部")
        for _m in LOG_MODULE_NAMES:
            self.log_filter_combo.addItem(_m)
        self.log_filter_combo.setToolTip(
            "日志按模块筛选显示：选中某模块后上方日志框只显示该模块的行；\n"
            "磁盘 ui.log 仍记录全量，各模块同时单独落盘到 outputs/logs/modules/")
        self.log_filter_combo.currentIndexChanged.connect(self._on_log_filter_changed)
        log_bar.addWidget(self.log_filter_combo)
        self.btn_clear_log = QPushButton("清除日志")
        self.btn_clear_log.setToolTip("只清空上方日志框的显示内容，不会删除磁盘上的日志文件")
        self.btn_clear_log.clicked.connect(self._clear_log)
        log_bar.addWidget(self.btn_clear_log)
        v.addLayout(log_bar)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(120)
        self.log_view.setPlaceholderText("脚本日志输出…")
        v.addWidget(self.log_view)
        lay_auto.addWidget(g_script)

        # ---------------- 手动键鼠转发 ----------------
        g_forward = QGroupBox("6 · 手动键鼠转发（串口 HID 桥）")
        v = QVBoxLayout(g_forward)
        self.forward_check = QCheckBox(
            "启用键鼠转发到目标机（仅目标窗口前台时）")
        self.forward_check.setToolTip(
            "勾选后：本机键鼠状态按 60Hz 经物理输出串口发给 ESP32-S3 HID 桥。\n"
            "只读转发，不拦截本机键鼠；只有目标窗口处于前台时才发送，\n"
            "切走/最小化会立即补一帧全零状态。\n"
            "脚本运行、脚本桥接监听、F12 急停、关窗都会自动停止转发。")
        self.forward_check.toggled.connect(self._on_forward_toggled)
        v.addWidget(self.forward_check)

        forward_row = QHBoxLayout()
        self.forward_window_label = QLabel("目标窗口：未选择")
        self.forward_window_label.setObjectName("Hint")
        self.forward_window_label.setWordWrap(True)
        forward_row.addWidget(self.forward_window_label, 1)
        self.btn_forward_pick = QPushButton("选择…")
        self.btn_forward_pick.setToolTip(
            "选择接收键鼠的目标窗口（通常是 Moonlight 串流窗口）。\n"
            "未选择时启用转发会依次尝试：上次的窗口、窗口抓取句柄、Moonlight 窗口。")
        self.btn_forward_pick.clicked.connect(self._pick_forward_window)
        forward_row.addWidget(self.btn_forward_pick)
        v.addLayout(forward_row)

        self.forward_status = QLabel("状态：未启用")
        self.forward_status.setObjectName("Hint")
        self.forward_status.setWordWrap(True)
        v.addWidget(self.forward_status)

        forward_hint = QLabel(
            "只读转发：本机键鼠不被拦截；目标窗口不在前台时自动暂停并补发零状态。\n"
            "脚本运行或脚本桥接监听期间不可用；转发时 F11 启动脚本会被忽略。")
        forward_hint.setObjectName("Hint")
        forward_hint.setWordWrap(True)
        v.addWidget(forward_hint)
        self._refresh_forward_window_label()
        lay_auto.addWidget(g_forward)

        # ---------------- 脚本桥接（TCP NDJSON 服务） ----------------
        g_ugp1 = QGroupBox("7 · 脚本桥接（TCP NDJSON 服务）")
        v = QVBoxLayout(g_ugp1)
        ugp1_form = QFormLayout()
        self.ugp1_host_edit = QLineEdit(
            str(self.key_config.get("bridge_host") or BRIDGE_DEFAULT_HOST))
        self.ugp1_host_edit.setMaxLength(64)
        self.ugp1_host_edit.setPlaceholderText("127.0.0.1")
        self.ugp1_host_edit.setToolTip(
            "监听地址，默认只监听本机回环 127.0.0.1。\n"
            "OBS 插件「Script Bridge Host」填同一个地址。")
        self.ugp1_host_edit.editingFinished.connect(self._save_key_config_now)
        ugp1_form.addRow("监听地址", self.ugp1_host_edit)

        self.ugp1_port_spin = QSpinBox()
        self.ugp1_port_spin.setRange(1, 65535)
        self.ugp1_port_spin.setValue(
            int(self.key_config.get("bridge_port") or BRIDGE_DEFAULT_PORT))
        self.ugp1_port_spin.setToolTip(
            "监听端口，默认 24910（插件默认值）。\n"
            "OBS 插件「Script Bridge Port」要填同一个端口。")
        self.ugp1_port_spin.valueChanged.connect(self._on_ugp1_port_changed)
        self._wheel_safe(self.ugp1_port_spin)
        ugp1_form.addRow("监听端口", self.ugp1_port_spin)

        self.ugp1_gain_spin = QDoubleSpinBox()
        self.ugp1_gain_spin.setRange(0.20, 5.00)
        self.ugp1_gain_spin.setSingleStep(0.05)
        self.ugp1_gain_spin.setDecimals(2)
        self.ugp1_gain_spin.setValue(
            float(self.key_config.get("ugp1_mouse_gain", 1.0) or 1.0))
        self.ugp1_gain_spin.setToolTip(
            "Moonlight 远端指针加速补偿：增益 = 远端实际位移 / 发送位移。\n"
            "例如发 100px 实际走 130px，填 1.30；程序发送 delta/增益。\n"
            "前台 SendInput 不使用该值。")
        self.ugp1_gain_spin.valueChanged.connect(self._on_ugp1_gain_changed)
        self._wheel_safe(self.ugp1_gain_spin)
        ugp1_form.addRow("远端增益", self.ugp1_gain_spin)

        # 鼠标输出总开关：默认不勾选 = 停发（只收状态/提示/预览）
        self.ugp1_mouse_output_check = QCheckBox("鼠标输出(move/点击/预热)")
        self.ugp1_mouse_output_check.setChecked(
            bool(self.key_config.get("ugp1_mouse_output_enabled", False)))
        self.ugp1_mouse_output_check.setToolTip(
            "勾选后才把插件的 move_px/click 和进入小游戏的预热点击发给目标窗口。\n"
            "不勾选时只停发鼠标注入；监听、状态提示、企业微信提醒、\n"
            "预览绿圈与品红轨迹都照常。切换立即生效并保存。")
        self.ugp1_mouse_output_check.toggled.connect(
            self._on_ugp1_mouse_output_changed)
        ugp1_form.addRow("鼠标输出", self.ugp1_mouse_output_check)
        v.addLayout(ugp1_form)

        ugp1_btns = QHBoxLayout()
        self.btn_ugp1_listen = QPushButton("启动监听")
        self.btn_ugp1_listen.setObjectName("Primary")
        self.btn_ugp1_listen.setToolTip(
            "在本机监听 TCP 端口，等 OBS 插件连上来；\n"
            "插件 Ping 能看到 HID/接管状态才算真正通。")
        self.btn_ugp1_listen.clicked.connect(self._connect_ugp1)
        self.btn_ugp1_stop = QPushButton("停止监听")
        self.btn_ugp1_stop.setObjectName("Danger")
        self.btn_ugp1_stop.clicked.connect(self._disconnect_ugp1)
        self.btn_ugp1_reset = QPushButton("重置光标模型")
        self.btn_ugp1_reset.setToolTip(
            "清空 Moonlight 远端光标模型；下一帧 MOVE/CLICK 视作已对齐。\n"
            "手动把远端光标放到目标附近、换局或换后端后可用。")
        self.btn_ugp1_reset.clicked.connect(self._reset_ugp1_cursor)
        ugp1_btns.addWidget(self.btn_ugp1_listen)
        ugp1_btns.addWidget(self.btn_ugp1_stop)
        ugp1_btns.addWidget(self.btn_ugp1_reset)
        v.addLayout(ugp1_btns)

        self.ugp1_status_label = QLabel("状态：未监听")
        self.ugp1_status_label.setObjectName("Hint")
        self.ugp1_status_label.setWordWrap(True)
        v.addWidget(self.ugp1_status_label)

        self.ugp1_frame_label = QLabel("最近一帧：—")
        self.ugp1_frame_label.setObjectName("Hint")
        self.ugp1_frame_label.setWordWrap(True)
        v.addWidget(self.ugp1_frame_label)

        ugp1_hint = QLabel(
            "OBS 插件「Script Bridge TCP NDJSON」把 Host/Port 指到本机后，"
            "插件负责识别与 60Hz 拟人轨迹，本程序负责把 move_px/click 落到目标窗口。\n"
            "协议与 obs-lkvm 本地网关一致：start/heartbeat/end 为接管租约，"
            "超时未续期会自动释放全部按键。")
        ugp1_hint.setObjectName("Hint")
        ugp1_hint.setWordWrap(True)
        v.addWidget(ugp1_hint)
        lay_auto.addWidget(g_ugp1)

        # ---------------- 发布 LKVM（原独立 lkvm_publisher.py 集成进主程序） ----------------
        g_pub = QGroupBox("发布 LKVM（采集卡 → 共享内存）")
        v_pub = QVBoxLayout(g_pub)
        pub_form = QFormLayout()
        self.lkvm_pub_name_edit = QLineEdit(
            str(self.capture_config.get("lkvm_publish_name") or "LocalKVM_Frame_v1"))
        self.lkvm_pub_name_edit.setToolTip("发布到该共享内存名称；不要加 Global\\ 前缀")
        pub_form.addRow("共享内存名称", self.lkvm_pub_name_edit)
        v_pub.addLayout(pub_form)
        pub_btns = QHBoxLayout()
        self.btn_lkvm_pub_start = QPushButton("启动发布")
        self.btn_lkvm_pub_start.setObjectName("Primary")
        self.btn_lkvm_pub_start.setToolTip("打开采集卡并在后台线程把画面写入共享内存")
        self.btn_lkvm_pub_start.clicked.connect(self._start_lkvm_publish)
        self.btn_lkvm_pub_stop = QPushButton("停止发布")
        self.btn_lkvm_pub_stop.setEnabled(False)
        self.btn_lkvm_pub_stop.clicked.connect(self._stop_lkvm_publish)
        pub_btns.addWidget(self.btn_lkvm_pub_start)
        pub_btns.addWidget(self.btn_lkvm_pub_stop)
        pub_btns.addStretch(1)
        v_pub.addLayout(pub_btns)
        self.lkvm_pub_state_label = QLabel("状态：已停止")
        self.lkvm_pub_fps_label = QLabel("帧率：—（实际发布速率）")
        self.lkvm_pub_size_label = QLabel("尺寸：—")
        self.lkvm_pub_cost_label = QLabel("耗时：—")
        self.lkvm_pub_shm_label = QLabel("共享内存：—")
        self.lkvm_pub_note_label = QLabel("")
        for _lb in (self.lkvm_pub_state_label, self.lkvm_pub_fps_label,
                    self.lkvm_pub_size_label, self.lkvm_pub_cost_label,
                    self.lkvm_pub_shm_label, self.lkvm_pub_note_label):
            _lb.setObjectName("Hint")
            _lb.setWordWrap(True)
            v_pub.addWidget(_lb)
        pub_hint = QLabel(
            "发布线程独占采集卡：启动后若当前抓取源是采集卡/LKVM，主程序会自动切到"
            "「LKVM 共享内存」读取自己发布的同一路流（预览/识别/脚本共用）；"
            "也可在「屏幕与识别」页把抓取源设为「LKVM 共享内存」并填同名。\n"
            f"帧率策略：默认 {LKVM_PUB_FPS_DEFAULT}fps；收到 UM 消息期间自动升到最高 "
            f"{LKVM_PUB_FPS_MAX}fps，UM 结束时回到 {LKVM_PUB_FPS_DEFAULT}fps。\n"
            "默认不自动启动；停止或退出时会先把共享内存写入端标记退出，再释放采集卡。")
        pub_hint.setObjectName("Hint")
        pub_hint.setWordWrap(True)
        v_pub.addWidget(pub_hint)
        lay_pub.addWidget(g_pub)

        for _lay in (lay_screen, lay_canvas, lay_keys, lay_auto, lay_pub):
            _lay.addStretch(1)
        self.right_tabs = QTabWidget()
        self.right_tabs.addTab(tab_screen, "屏幕与识别")
        self.right_tabs.addTab(tab_canvas, "画布视图")
        self.right_tabs.addTab(tab_keys, "按键")
        self.right_tabs.addTab(tab_auto, "自动化")
        self.right_tabs.addTab(tab_pub, "发布LKVM")
        right_layout.addWidget(self.right_tabs)

        # 发布状态刷新定时器（500ms，同独立发布端）
        self._lkvm_pub_timer = QTimer(self)
        self._lkvm_pub_timer.setInterval(500)
        self._lkvm_pub_timer.timeout.connect(self._refresh_lkvm_publish_status)

        # 右侧控件栏：宽度按各标签页内容的最大宽度一次定死，
        # 保证所有控件完整显示、不需要横向滚动；固定下来避免按钮文字变化
        # （如"识别中…"）导致整栏宽度抖动。每个标签页内部各自纵向滚动。
        _pages = (page_screen, page_canvas, page_keys, page_auto, page_pub)
        bar_w = max(max(p.sizeHint().width(), p.minimumSizeHint().width())
                    for p in _pages)
        bar_w += tab_screen.verticalScrollBar().sizeHint().width()
        bar_w += tab_screen.frameWidth() * 2 + 20
        panel_w = max(360, int(bar_w))
        right.setFixedWidth(panel_w)
        splitter.addWidget(right)
        # 左右并排：预览占主体宽度，右侧一栏放全部分组
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([max(200, 1840 - panel_w), panel_w])

        outer.addWidget(splitter)
        self.setCentralWidget(central)
        self.statusBar().showMessage("就绪")

        self._update_script_buttons()

        # 双层挂机：绳子和安全区的恢复移到 _apply_zone("me", ...) 之后做
        # （因为 setupUi 里 zones["me"] 还是 None，没偏移就画错位置）

        # 启动即发布一次区域状态，脚本侧能明确区分"未框选"和"程序没在跑"
        self._publish_region_state("尚未框选区域")

    # ================================================================== #
    # 基础设施
    # ================================================================== #
    def _wheel_safe(self, *widgets) -> None:
        """数值输入框 / 下拉框：滚轮不改值，滚动交给最近的滚动面板。"""
        for widget in widgets:
            widget.installEventFilter(self._wheel_filter)

    def _sync_patrol_teleport_enabled(self) -> None:
        """按「启用瞬移」勾选状态置灰/恢复距离与时序控件。"""
        enabled = True
        if hasattr(self, "patrol_teleport_enable_check"):
            enabled = bool(self.patrol_teleport_enable_check.isChecked())
        for name in ("patrol_teleport_dist_spin", "patrol_teleport_order_combo"):
            widget = getattr(self, name, None)
            if widget is not None:
                widget.setEnabled(enabled)

    def _on_patrol_teleport_enabled_changed(self, _checked: bool = False) -> None:
        """勾选变化：立即置灰/恢复控件并落盘，运行中的脚本下一帧生效。"""
        self._sync_patrol_teleport_enabled()
        self._save_key_config_now()

    def _setup_detect_thread(self) -> None:
        self.detect_thread = QThread(self)
        self.detect_worker = DetectWorker()
        self.detect_worker.moveToThread(self.detect_thread)
        self.detect_thread.started.connect(self.detect_worker.run)
        self.detect_worker.detected.connect(self._on_detected)
        self.detect_worker.failed.connect(self._on_detect_failed)
        self.detect_worker.loaded.connect(self._on_model_loaded)
        self.detect_worker.busy.connect(self._on_busy)
        self.detect_worker.warned.connect(self._log_script)
        self.detect_worker.set_device(
            str(self.capture_config.get("infer_device") or "auto"))
        self.detect_thread.start()

    def _setup_monitor(self) -> None:
        ok = self.monitor.start()
        if ok:
            self.monitor.on_panic(lambda: self.bridge.panic.emit())
            self.monitor.on_start(lambda: self.bridge.start_script.emit())
            # H7: 主进程同步把 F10 转发到子进程 stdin 控制管道（子进程 pynput 失效时仍可人工抢权，
            # 子进程侧带 200ms 防抖避免与自身监听重复翻转）
            self.monitor.on_pause(lambda: self.script_runner.toggle_pause())
            self._log_script(
                f"[监听] 全局热键已就绪：{self.monitor.start_key.upper()} 启动脚本、"
                f"{self.monitor.pause_key.upper()} 人工抢权暂停、"
                f"{self.monitor.panic_key.upper()} 急停（只监听不拦截，"
                "按键仍会传给前台游戏）")
        else:
            self._log_script(
                f"[监听] 键鼠全局监听启动失败: {self.monitor.error} → "
                "F11 启动 / F10 暂停 / F12 急停热键都不可用，只能用界面上的「运行」「停止」按钮")

    # ------------------------------------------------------------------ #
    # 区域
    # ------------------------------------------------------------------ #
    def _outer_origin_screen(self) -> tuple[int, int]:
        """外层区域左上角的屏幕坐标。

        窗口抓取时 region 是客户区局部坐标，要加上客户区原点才是屏幕坐标；
        屏幕抓取时 region 本身就是屏幕坐标。
        """
        if self.region is None:
            return (0, 0)
        if self.capture_source == "window" and self._window_client is not None:
            return (int(self._window_client[0] + self.region[0]),
                    int(self._window_client[1] + self.region[1]))
        return (int(self.region[0]), int(self.region[1]))

    def _outer_screen_rect(self) -> tuple[int, int, int, int] | None:
        """外层区域的屏幕矩形（脚本 / 抓屏 / 子区域发布统一用这个）。"""
        if self.region is None:
            return None
        ox, oy = self._outer_origin_screen()
        return (ox, oy, int(self.region[2]), int(self.region[3]))

    def _publish_region_state(self, reason: str) -> None:
        """把外层区域 + 两块命名子区域写给脚本（单一口径）。"""
        image_size = (self.region[2], self.region[3]) if self.region else None
        zones = {k: v for k, v in self.zones.items() if v}
        ratios = {k: self._zone_ratio.get(k) for k in zones if self._zone_ratio.get(k)}
        cap = self._capture_info()
        publish_region(
            self._outer_screen_rect(), reason, minimized=self.isMinimized(),
            image_size=image_size, zones=zones, zones_ratio=ratios,
            capture=cap,
        )
        mode = cap.get("mode")
        if mode and mode != getattr(self, "_last_capture_mode", None):
            self._last_capture_mode = mode
            if mode == "split":
                self._log_script(
                    "[区域] 子区域包围盒超过屏幕 60%：capture_rect 标记为 split"
                    "（兼容字段；分域检测不受影响）")
            else:
                self._log_script(
                    "[区域] 子区域包围盒（兼容字段 capture_rect）："
                    f"{cap.get('rect')}（屏幕 {cap.get('screen')}）")
        self._log_zone_infer_mode()

    def _log_zone_infer_mode(self) -> None:
        """分域检测的格局只在变化时打一条，避免每次拖动都刷屏。"""
        parts, sig = [], []
        # 整块外层区域同时跑 monster / realme（攻击判定用）；子区域不再参与裁图
        if self.region is not None:
            if self.frame is not None:
                fh, fw = self.frame.shape[:2]
            else:
                fw, fh = int(self.region[2]), int(self.region[3])
            minsz = zone_imgsz("outer", fw, fh)
            parts.append(f"outer→{'/'.join(self._outer_classes())}"
                         f"（整块外层区域 {fw}×{fh} @imgsz={minsz}，按训练尺度换算）")
            sig.append(("outer", "full", fw, fh, minsz))
        for name in ("me",):
            rect = self.zones.get(name)
            if not rect:
                continue
            w, h = int(rect[2]), int(rect[3])
            parts.append(f"小地图→纯CV（黄菱形/红圆/橙圆，{w}×{h}）")
            sig.append(("me", w, h, 0, 0.0))
        if tuple(sig) == getattr(self, "_zone_infer_sig", None):
            return
        self._zone_infer_sig = tuple(sig)
        if not parts:
            self._log_script("[分域] 还没有外层区域 → 不做识别：请先框选屏幕区域")
            return
        self._no_zone_logged = False
        self._log_script(
            "[分域] 整块外层区域推理 monster*/realme；小地图只做纯 CV："
            + "，".join(parts)
            + "；未绘制的小地图对应功能不启用")
        # 小地图已改为纯 CV，不再有 me 推理开销，无需再打印三块耗时

    def _zone_group(self, source: str | None = None) -> str:
        """当前抓取源对应的区域持久化分组：采集卡/LKVM 共用 camera，其余同名。"""
        src = self.capture_source if source is None else source
        return "camera" if src in ("camera", "lkvm") else src

    def _zone_basis_wh(self) -> tuple[int, int]:
        """子区域坐标的尺寸基准：采集卡/LKVM 是全帧，屏幕/窗口是外层识别区。"""
        if (self.capture_source in ("camera", "lkvm")
                and self.frame is not None):
            fh, fw = self.frame.shape[:2]
            if fw > 0 and fh > 0:
                return int(fw), int(fh)
        if not self.region or self.region[2] <= 0 or self.region[3] <= 0:
            return (0, 0)
        return int(self.region[2]), int(self.region[3])

    def _compute_ratio(self, rect: tuple[int, int, int, int]):
        ow, oh = self._zone_basis_wh()
        if ow <= 0 or oh <= 0:
            return None
        x, y, w, h = rect
        return (x / ow, y / oh, w / ow, h / oh)

    # ---------------------- 命名子区域：持久化 ------------------------- #
    def _zones_config_path(self):
        return os.path.join(app_dir(), "zones.json")

    @staticmethod
    def _atomic_write_json(path: str, payload, indent: int = 2) -> None:
        """P2-H10: 原子 JSON 落盘（.tmp + allow_nan=False + flush + fsync + replace）。"""
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=indent, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def _save_zones(self) -> None:
        """把屏幕模式的外层 + 子区域（屏幕绝对坐标）写入 zones.json。

        窗口抓取时外层是窗口客户区、屏幕坐标随窗口移动而变，写进 zones.json
        只会在下次屏幕框选时误导，因此窗口模式不落盘。
        采集卡/LKVM 的识别区域与子区域是画面像素，改存 capture_config.json，
        这里不写，避免两套坐标语义混在同一个文件里。
        """
        if not self.region or self.capture_source != "screen":
            return
        ox, oy = self.region[0], self.region[1]
        data = {"outer": [int(v) for v in self.region], "zones": {}}
        for name, rect in self.zones.items():
            if rect:
                data["zones"][name] = [ox + int(rect[0]), oy + int(rect[1]),
                                       int(rect[2]), int(rect[3])]
        try:
            self._atomic_write_json(self._zones_config_path(), data, indent=2)
        except (OSError, TypeError, ValueError):
            pass

    def _persist_regions(self) -> None:
        """识别区域/小地图一改动就立即落盘，避免异常退出丢掉上次选择。

        窗口抓取的 region / 子区域是客户区局部坐标，窗口大小不变时同样适用，
        因此也写进 capture_config.json，下次启动原样恢复。
        """
        if self.capture_source in ("camera", "lkvm", "window"):
            self._save_capture_config()
        else:
            self._save_zones()

    def _apply_default_zones(self) -> None:
        """按当前外层区域重算子区域（me 贴左上角）。

        只在用户画好或改选外层区域时调用：已保存/手画的子区域一律覆盖重算，
        手动微调保留到下次改选外层；启动时不调用（启动也不自动选外层区域）。
        算完立即写盘，供下次框选前参考。
        """
        if not self.region:
            return
        _, _, ow, oh = self.region
        ox, oy = self._outer_origin_screen()
        for name, rect in default_zone_rects(self.region).items():
            self._apply_zone(name, rect, save=False, publish=False)
            x, y, w, h = self.zones[name]
            dw, dh = DEFAULT_ZONE_SIZE[name]
            where = "外层区域左上角起" if name == "me" else "外层区域中心"
            label = "小地图" if name == "me" else name
            text = (f"[区域] {label} 子区域按外层区域自动计算：{where} {dw}×{dh} → "
                    f"画面内 x={x}, y={y}, {w}×{h}；屏幕 x={ox + x}, y={oy + y}")
            if zone_default_compressed(name, (x, y, w, h)):
                text += f"（外层区域 {ow}×{oh} 比默认 {dw}×{dh} 小，已按中心压缩）"
            self._log_script(text)
        # 血条/蓝条区域若已画过：外层区域变尺寸后按原比例重算，保持相对位置
        self._rescale_zones()
        self._refresh_zone_label()
        self._publish_region_state("识别区域已更新")
        self._save_zones()

    def _set_capture_mode_silent(self, mode: str) -> None:
        """只同步「抓取源」下拉框显示，不触发 _on_capture_mode_changed。"""
        index = self.capture_mode_combo.findData(mode)
        if index >= 0 and self.capture_mode_combo.currentIndex() != index:
            self.capture_mode_combo.blockSignals(True)
            self.capture_mode_combo.setCurrentIndex(index)
            self.capture_mode_combo.blockSignals(False)

    def _restore_last_session(self) -> None:
        """启动时按上次关闭的抓取源恢复区域（缺失/损坏时按默认采集卡启动）。"""
        # 离屏自检不自动抓屏，避免自检真的拉起抓取与推理
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return
        self._capture_restore_failed = False
        cfg = self.capture_config
        source = str(cfg.get("source") or "").strip().lower()
        if source not in ("screen", "window", "camera", "lkvm"):
            # 旧配置没有 source：保持原有默认（先试采集卡，失败回退屏幕）
            source = "camera"
        self.capture_source = source
        self._set_capture_mode_silent(source)
        self._restoring_session = True
        try:
            if source == "camera":
                # 打不开会在内部回退屏幕并记日志
                self._start_camera_capture()
                if self.capture_source == "camera":
                    self._apply_camera_restore(cfg)
                else:
                    self._capture_restore_failed = True
                    self._log_script(
                        "[抓取源] 上次的采集卡不可用，已回退屏幕；"
                        "上次的采集卡识别区域不再适用"
                        "（设备选择仍保留，下次启动会重试）")
                    self._restore_region_from_disk()
            elif source == "lkvm":
                name = str(cfg.get("lkvm_name") or "").strip()
                if name and hasattr(self, "lkvm_name_edit"):
                    self.lkvm_name_edit.setText(name)
                self._start_lkvm_capture()
                if self.capture_source == "lkvm":
                    # 首帧之前不知道帧尺寸：先挂起，等 _tick_lkvm 拿到画面后再夹取
                    self._pending_camera_restore = cfg
                else:
                    self._capture_restore_failed = True
                    self._log_script(
                        "[抓取源] 上次的 LKVM 共享内存不可用，已回退屏幕；"
                        "上次的 LKVM 识别区域不再适用"
                        "（设备选择仍保留，下次启动会重试）")
                    self._restore_region_from_disk()
            elif source == "window":
                title = str(cfg.get("title") or "").strip()
                hwnd = int(cfg.get("hwnd") or 0)
                if title or hwnd:
                    if self._apply_window(silent=True):
                        self._log_restored_selection()
                        return
                    self._capture_restore_failed = True
                    self._log_script(
                        "[抓取源] 上次的窗口不可用，本次回退屏幕区域抓取"
                        "（窗口选择仍保留在 capture_config.json）")
                    self.capture_source = "screen"
                    self._set_capture_mode_silent("screen")
                self._restore_region_from_disk()
            else:
                self._restore_region_from_disk()
            self._log_restored_selection()
        finally:
            self._restoring_session = False

    # 「按键」标签页配置字段：导入 / 导出只处理这些项，
    # 不碰角色识别辅助、画布（地图 / 平台中心 / 绳子 / 休息区）、屏幕与识别、
    # 自动化等其它标签页的配置。
    KEY_ATTACK_CFG_FIELDS = (
        "attack_key",
        "realme_facing_l", "realme_facing_m", "realme_facing_r",
        "group_attack_enabled", "group_attack_key", "group_attack_range",
        "group_enemy_enabled",
        "jump_key", "teleport_key", "loot_enabled", "loot_key",
        "potion_enabled",
        "heal_key", "mana_key", "hp_potion_pct", "mp_potion_pct",
        "input_backend", "serial_port", "grind_mode",
        "tolerance_px", "patrol_range_w_px", "patrol_range_h_px",
        "patrol_teleport_enabled", "patrol_teleport_dist_px",
        "patrol_teleport_order",
        "attack_range", "timed_keys",
    )
    # 字典字段导入时按子键合并，缺的子键保留当前值（不整份重置）
    KEY_ATTACK_DICT_FIELDS = ("attack_range",)


QSS = """
QWidget { background:#111722; color:#dbe6f3; font-family:"Microsoft YaHei","Segoe UI"; font-size:12px; }
QMainWindow { background:#0d121b; }
QLabel#Title { font-size:18px; font-weight:700; color:#eaf3ff; }
QLabel#Subtitle { color:#8ea3bd; }
QLabel#Hint { color:#8ea3bd; font-size:11px; }
QLabel#Warn { color:#ffb86b; background:#2a1e12; border:1px solid #5c3f1d; border-radius:6px; padding:8px; }
QLabel#Summary { color:#9fd2ff; font-size:12px; }
QLabel#Coord { color:#7ee0b0; background:#0e141d; border:1px solid #253247; border-radius:5px; padding:4px 10px; }
QGroupBox { border:1px solid #253247; border-radius:8px; margin-top:16px; padding:10px 10px 8px 10px; background:#151d2a; }
QGroupBox::title { subcontrol-origin:margin; left:10px; padding:0 4px; color:#9db4d0; font-weight:600; }
QPushButton { background:#22314a; border:1px solid #33465f; border-radius:6px; padding:6px 10px; }
QPushButton:hover { background:#2b3d59; }
QPushButton:disabled { color:#5d6b7d; background:#1a2230; border-color:#242f3f; }
QPushButton#Primary { background:#1f6feb; border-color:#2f81f7; color:#ffffff; font-weight:600; }
QPushButton#Primary:hover { background:#2a7bf5; }
QPushButton#Danger { background:#7a2a2a; border-color:#a13a3a; color:#ffdede; }
QPushButton#Danger:hover { background:#8f3333; }
QLineEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox { background:#0e141d; border:1px solid #2a3a50; border-radius:5px; padding:4px 6px; }
QTableWidget { background:#0e141d; border:1px solid #2a3a50; gridline-color:#223042; }
QHeaderView::section { background:#18212e; color:#9db4d0; border:0px; padding:4px; }
QCheckBox { spacing:8px; }
QScrollArea { background:transparent; }
QTabWidget::pane { border:1px solid #253247; border-radius:8px; background:#151d2a; }
QTabBar::tab { background:#162131; color:#9db4d0; border:1px solid #253247; border-top-left-radius:6px; border-top-right-radius:6px; padding:6px 14px; margin-right:2px; }
QTabBar::tab:selected { background:#22314a; color:#eaf3ff; font-weight:600; }
QTabBar::tab:hover { background:#1d2b40; }
QScrollBar:vertical { background:#0e141d; width:10px; }
QScrollBar::handle:vertical { background:#2c3d54; border-radius:5px; }
QStatusBar { color:#8ea3bd; }
"""

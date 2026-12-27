# -*- coding: utf-8 -*-
"""MainWindow 主視窗入口（由語意功能 Mixin 組裝）。"""

from __future__ import annotations

from .main_window_shared import *  # noqa: F401,F403
from .main_window_ui import MainWindowUIMixin
from .main_window_capture import MainWindowCaptureMixin
from .main_window_minimap import MainWindowMinimapMixin
from .main_window_script import MainWindowScriptMixin
from .main_window_io import MainWindowIOMixin


class MainWindow(MainWindowUIMixin, MainWindowCaptureMixin, MainWindowMinimapMixin, MainWindowScriptMixin, MainWindowIOMixin, FullmapPatrolMixin, QMainWindow):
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

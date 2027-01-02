# -*- coding: utf-8 -*-
"""UI 介面建構、分頁、控制項與版面配置 Mixin。"""

from __future__ import annotations

from .main_window_shared import *  # noqa: F401,F403


class MainWindowUIMixin:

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
        tab_lie, page_lie, lay_lie = _make_tab_page()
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
        self.preview_pause_check.toggled.connect(self._on_preview_pause_toggled)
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

        hud_row = QHBoxLayout()
        self.hud_mask_check = QCheckBox("HUD 遮罩")
        self.hud_mask_check.setChecked(
            bool(self.key_config.get("hud_mask_enabled", True)))
        self.hud_mask_check.setToolTip("送检副本遮挡小地图/血蓝条，减少误检")
        self.hud_mask_check.toggled.connect(self._save_key_config_now)
        self.hud_bottom_spin = QSpinBox()
        self.hud_bottom_spin.setRange(0, 240)
        self.hud_bottom_spin.setSingleStep(10)
        self.hud_bottom_spin.setSuffix(" px")
        self.hud_bottom_spin.setFixedWidth(72)
        self.hud_bottom_spin.setValue(
            int(self.key_config.get("hud_mask_bottom_px", 0) or 0))
        self.hud_bottom_spin.setToolTip("额外遮挡底部快捷栏像素高度（0=不遮挡）")
        self.hud_bottom_spin.valueChanged.connect(self._save_key_config_now)
        self.realme_zoom_check = QCheckBox("主角放大区")
        self.realme_zoom_check.setChecked(
            bool(self.key_config.get("realme_zoom_enabled", True)))
        self.realme_zoom_check.setToolTip("outer 漏检/低置信时对主角局部二次高分辨率推理")
        self.realme_zoom_check.toggled.connect(self._save_key_config_now)
        self._wheel_safe(self.hud_bottom_spin)
        hud_row.addWidget(self.hud_mask_check)
        hud_row.addWidget(QLabel("底遮"))
        hud_row.addWidget(self.hud_bottom_spin)
        hud_row.addWidget(self.realme_zoom_check)
        hud_row.addStretch(1)
        v.addLayout(hud_row)

        self.model_status = QLabel("模型：未加载")
        self.model_status.setObjectName("Hint")
        self.model_status.setWordWrap(True)
        v.addWidget(self.model_status)
        lay_screen.addWidget(g_model)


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

        self.vital_mode_combo = QComboBox()
        self.vital_mode_combo.addItem("像素色条（极速，推荐）", "color")
        self.vital_mode_combo.addItem("EasyOCR（数字识别）", "ocr")
        _vmode_idx = self.vital_mode_combo.findData(
            str(self.key_config.get("vital_mode") or "color").strip().lower())
        self.vital_mode_combo.setCurrentIndex(_vmode_idx if _vmode_idx >= 0 else 0)
        self.vital_mode_combo.setToolTip(
            "像素色条：直接测量血条/蓝条颜色填充比例，耗时 <0.2ms；\n"
            "EasyOCR：识别血蓝条数字（已加画面变化门控与单行快路径）。")
        self.vital_mode_combo.currentIndexChanged.connect(self._on_vital_mode_changed)
        self._wheel_safe(self.vital_mode_combo)
        key_form.addRow("血蓝识别", self.vital_mode_combo)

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
        idx = self.backend_combo.findData(
            str(self.key_config.get("input_backend", "serial")))
        self.backend_combo.setCurrentIndex(max(0, idx))
        self.backend_combo.setToolTip(
            "物理输出（默认）：键鼠指令经串口发给 ESP32-S3（115200 8N1）。\n"
            "前台：按键/鼠标发给当前前台窗口。\n"
            "窗口后台：PostMessage 发给「窗口抓取」当前选定的窗口，支持客户区点击、"
            "滚轮与 Unicode 文本；请先应用窗口抓取。\n"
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

        # 全图巡路：地图数据目录（兼容 data 根目录或 data/maps 目录）
        mdir_row = QHBoxLayout()
        self.fullmap_data_dir_edit = QLineEdit(
            str(self.key_config.get("fullmap_data_dir") or r"E:\w11\XUEXI\mxdjson\data"))
        self.fullmap_data_dir_edit.setPlaceholderText("地图数据目录（含 maps/ 与 client/）")
        self.fullmap_data_dir_edit.setToolTip(
            "可填 data 根目录（自动读 maps/<id>.json 与 client/local_maps.json），\n"
            "也可直接填 maps 目录。修改后立即刷新地图库与拓扑缓存。")
        self.fullmap_data_dir_edit.editingFinished.connect(self._on_fullmap_data_dir_changed)
        self.btn_fullmap_data_dir = QPushButton("浏览…")
        self.btn_fullmap_data_dir.clicked.connect(self._browse_fullmap_data_dir)
        mdir_row.addWidget(self.fullmap_data_dir_edit, 1)
        mdir_row.addWidget(self.btn_fullmap_data_dir)
        canvas_form.addRow("地图数据目录", mdir_row)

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

        # 全图巡路行为微调（驻留模式 + 顺路漫游概率）与卷轴素材采集开关
        roam_row = QHBoxLayout()
        roam_row.setContentsMargins(0, 0, 0, 0)
        roam_row.setSpacing(6)
        self.fullmap_dwell_mode_combo = QComboBox()
        self.fullmap_dwell_mode_combo.addItem("偏置+前瞻(拟人)", "arrival_bias")
        self.fullmap_dwell_mode_combo.addItem("平台中心", "center")
        _dm_idx = self.fullmap_dwell_mode_combo.findData(
            str(self.key_config.get("fullmap_dwell_point_mode") or "arrival_bias"))
        self.fullmap_dwell_mode_combo.setCurrentIndex(_dm_idx if _dm_idx >= 0 else 0)
        self.fullmap_dwell_mode_combo.setToolTip(
            "全图巡路到达平台后的停点策略：\n"
            "偏置+前瞻：按朝向随机偏移并朝下一动作提前站位；\n"
            "平台中心：固定停在平台几何中心。")
        self.fullmap_dwell_mode_combo.currentIndexChanged.connect(self._save_key_config_now)
        self.fullmap_roam_prob_spin = QSpinBox()
        self.fullmap_roam_prob_spin.setRange(0, 100)
        self.fullmap_roam_prob_spin.setSingleStep(5)
        self.fullmap_roam_prob_spin.setSuffix(" %")
        self.fullmap_roam_prob_spin.setFixedWidth(68)
        self.fullmap_roam_prob_spin.setValue(
            int(round(float(self.key_config.get("fullmap_roam_prob", 0.75)) * 100)))
        self.fullmap_roam_prob_spin.setToolTip("顺路往平台较宽一侧多走半段的概率（0~100%）")
        self.fullmap_roam_prob_spin.valueChanged.connect(self._save_key_config_now)
        self._wheel_safe(self.fullmap_dwell_mode_combo, self.fullmap_roam_prob_spin)
        roam_row.addWidget(self.fullmap_dwell_mode_combo, 1)
        roam_row.addWidget(QLabel("漫游"))
        roam_row.addWidget(self.fullmap_roam_prob_spin)
        canvas_form.addRow("巡路行为", roam_row)

        self.fullmap_scroll_capture_check = QCheckBox("采集卷轴拼接素材（落盘截图）")
        self.fullmap_scroll_capture_check.setChecked(
            bool(self.key_config.get("fullmap_scroll_capture", False)))
        self.fullmap_scroll_capture_check.setToolTip(
            "勾选后（全图巡路时）以 ~10fps 将小地图画布逐帧保存到 outputs/fullmap_scroll_seq/；\n"
            "日常挂机请保持取消，避免持续写盘。切换立即生效。")
        self.fullmap_scroll_capture_check.toggled.connect(self._save_key_config_now)
        canvas_form.addRow("卷轴采集", self.fullmap_scroll_capture_check)

        self.fullmap_combat_check = QCheckBox("全图巡路边走边打（取消=纯跑图测路线）")
        self.fullmap_combat_check.setChecked(
            bool(self.key_config.get("fullmap_combat_enabled", True)))
        self.fullmap_combat_check.setToolTip("取消勾选后全图巡路不打怪，只按拓扑跑图测试路线；脚本重启生效")
        self.fullmap_combat_check.toggled.connect(self._save_key_config_now)
        canvas_form.addRow("巡路战斗", self.fullmap_combat_check)

        self.fullmap_prefer_most_mobs_check = QCheckBox("视野怪多优先（脚下先清，实时生效）")
        self.fullmap_prefer_most_mobs_check.setChecked(
            bool(self.key_config.get("fullmap_prefer_most_mobs", False)))
        self.fullmap_prefer_most_mobs_check.setToolTip(
            "默认关闭（沿用原全图巡路打分）；勾选后立即生效，无需重启脚本：\n"
            "1. 脚下优先：当前平台在 YOLO 视野内有活怪时先清完再离开；\n"
            "2. 怪多优先：直奔 YOLO 视野内活怪最多的可达平台（并列取最近）；\n"
            "3. 防抖护栏：赶路锁定惯性防半路折返，跳过失败/拉黑平台，视野全空自动退回全图巡路。")
        self.fullmap_prefer_most_mobs_check.toggled.connect(self._save_key_config_now)
        canvas_form.addRow("巡路选台", self.fullmap_prefer_most_mobs_check)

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

        # 群攻范围与方向（仅勾选群攻时生效）
        rng_row3 = QHBoxLayout()
        rng_row3.addWidget(QLabel("群攻范围"))
        self.group_range_spin = QSpinBox()
        self.group_range_spin.setRange(0, 3000)
        self.group_range_spin.setSingleStep(5)
        self.group_range_spin.setSuffix(" px")
        self.group_range_spin.setFixedWidth(76)
        self.group_range_spin.setValue(int(
            self.key_config.get("group_attack_range", 250)))
        self.group_range_spin.setToolTip(
            "启用群体攻击时的横向范围像素；上下仍沿用上面的上/下值。")
        self.group_range_spin.valueChanged.connect(self._save_key_config_now)
        rng_row3.addWidget(self.group_range_spin)
        rng_row3.addWidget(QLabel("方向"))
        self.group_attack_dir_combo = QComboBox()
        self.group_attack_dir_combo.addItem("只向前方", "forward")
        self.group_attack_dir_combo.addItem("两边都攻击", "both")
        _grp_dir = str(
            self.key_config.get("group_attack_direction") or "both").strip().lower()
        _grp_dir_idx = self.group_attack_dir_combo.findData(_grp_dir)
        self.group_attack_dir_combo.setCurrentIndex(
            _grp_dir_idx if _grp_dir_idx >= 0 else 1)
        self.group_attack_dir_combo.setToolTip(
            "群体攻击范围方向：\n"
            "（1）只向前方：群体攻击范围跟随 realme 朝向，只向前方延伸；\n"
            "（2）两边都攻击：以 realme 为中心，左右两边对称延伸。")
        self.group_attack_dir_combo.currentIndexChanged.connect(
            self._save_key_config_now)
        rng_row3.addWidget(self.group_attack_dir_combo, 1)
        v.addLayout(rng_row3)

        self._wheel_safe(*self.range_spins.values(), self.group_range_spin,
                         self.group_attack_dir_combo)
        key_hint = QLabel(
            "攻击判定：realme 框按「上/下/前方」像素外扩后得到朝向前方的攻击矩形，"
            "范围内出现 monster*（monster、monster1…）→ 按住攻击键；"
            "启用群体攻击时：范围内 ≥2 只怪改用群攻键，并按「群攻范围 + 方向」"
            "（只向前方跟随朝向 / 两边都攻击对称范围）判定。"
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

        # ---------------- 拟人化与告警 ----------------
        g_human = QGroupBox("拟人化与告警阈值（脚本启动生效）")
        v_hum = QVBoxLayout(g_human)
        self.human_enabled_check = QCheckBox("启用拟人化总开关")
        self.human_enabled_check.setChecked(
            bool(self.key_config.get("human_enabled", True)))
        self.human_enabled_check.toggled.connect(self._save_key_config_now)
        v_hum.addWidget(self.human_enabled_check)

        rhy_row1 = QHBoxLayout()
        self.human_rhythm_check = QCheckBox("节奏慢漂移")
        self.human_rhythm_check.setChecked(
            bool(self.key_config.get("human_rhythm_enabled", True)))
        self.human_rhythm_check.setToolTip("1/f 慢漂移，让操作节奏随时间自然起伏")
        self.human_rhythm_check.toggled.connect(self._save_key_config_now)
        self.human_exgauss_check = QCheckBox("ex-Gaussian 反应")
        self.human_exgauss_check.setChecked(
            bool(self.key_config.get("human_exgauss_enabled", True)))
        self.human_exgauss_check.setToolTip("高斯主体 + 指数尾，更贴合真人反应时间分布")
        self.human_exgauss_check.toggled.connect(self._save_key_config_now)
        rhy_row1.addWidget(self.human_rhythm_check)
        rhy_row1.addWidget(self.human_exgauss_check)
        rhy_row1.addStretch(1)
        v_hum.addLayout(rhy_row1)

        rhy_row2 = QHBoxLayout()
        self.human_hick_check = QCheckBox("Hick 律犹豫")
        self.human_hick_check.setChecked(
            bool(self.key_config.get("human_hick_enabled", True)))
        self.human_hick_check.setToolTip("怪物越多，切换目标的微停顿按对数略增")
        self.human_hick_check.toggled.connect(self._save_key_config_now)
        self.human_burst_check = QCheckBox("爆发-停顿（降效）")
        self.human_burst_check.setChecked(
            bool(self.key_config.get("human_burst_enabled", False)))
        self.human_burst_check.setToolTip("连续操作后随机长停顿 0.5~3s，会降低刷图效率，默认关")
        self.human_burst_check.toggled.connect(self._save_key_config_now)
        rhy_row2.addWidget(self.human_hick_check)
        rhy_row2.addWidget(self.human_burst_check)
        rhy_row2.addStretch(1)
        v_hum.addLayout(rhy_row2)

        self.attack_mouse_check = QCheckBox("攻击间隙随机鼠标微抖/游走")
        self.attack_mouse_check.setChecked(
            bool(self.key_config.get("attack_mouse_enabled", True)))
        self.attack_mouse_check.setToolTip("打怪间隙未按住攻击键时小幅随机移动鼠标；取消可排查鼠标问题")
        self.attack_mouse_check.toggled.connect(self._save_key_config_now)
        v_hum.addWidget(self.attack_mouse_check)

        alert_form = QFormLayout()
        self.attack_stall_spin = QSpinBox()
        self.attack_stall_spin.setRange(5, 3600)
        self.attack_stall_spin.setSingleStep(10)
        self.attack_stall_spin.setSuffix(" s")
        self.attack_stall_spin.setValue(
            int(round(float(self.key_config.get("attack_stall_warn_s", 60.0)))))
        self.attack_stall_spin.setToolTip("连续这么久未攻击时通过企业微信告警")
        self.attack_stall_spin.valueChanged.connect(self._save_key_config_now)
        alert_form.addRow("停手看门狗", self.attack_stall_spin)

        self.still_stop_spin = QSpinBox()
        self.still_stop_spin.setRange(0, 86400)
        self.still_stop_spin.setSingleStep(30)
        self.still_stop_spin.setSuffix(" s")
        self.still_stop_spin.setValue(
            int(round(float(self.key_config.get("realme_still_stop_s", 120.0)))))
        self.still_stop_spin.setToolTip("小地图黄点连续不动超过该时长则自动停机（0=关闭，站桩图可设 0）")
        self.still_stop_spin.valueChanged.connect(self._save_key_config_now)
        alert_form.addRow("静止停机", self.still_stop_spin)

        away_row = QHBoxLayout()
        self.away_alert_check = QCheckBox("启用离区提醒")
        self.away_alert_check.setChecked(
            bool(self.key_config.get("away_alert_enabled", True)))
        self.away_alert_check.toggled.connect(self._save_key_config_now)
        self.away_alert_spin = QSpinBox()
        self.away_alert_spin.setRange(5, 86400)
        self.away_alert_spin.setSingleStep(30)
        self.away_alert_spin.setSuffix(" s")
        self.away_alert_spin.setValue(
            int(round(float(self.key_config.get("away_alert_after_s", 300.0)))))
        self.away_alert_spin.setToolTip("离开挂机区域超过该秒数发企业微信提醒")
        self.away_alert_spin.valueChanged.connect(self._save_key_config_now)
        away_row.addWidget(self.away_alert_check)
        away_row.addWidget(self.away_alert_spin)
        away_row.addStretch(1)
        alert_form.addRow("离区提醒", away_row)

        self.jz_alert_check = QCheckBox("启用卷轴出现企业微信提醒（jz*）")
        self.jz_alert_check.setChecked(
            bool(self.key_config.get("jz_alert_enabled", True)))
        self.jz_alert_check.toggled.connect(self._save_key_config_now)
        alert_form.addRow("", self.jz_alert_check)
        self._wheel_safe(self.attack_stall_spin, self.still_stop_spin, self.away_alert_spin)
        v_hum.addLayout(alert_form)
        lay_keys.addWidget(g_human)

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
        self.log_verbose_check = QCheckBox("详细日志")
        self.log_verbose_check.setChecked(
            bool(self.key_config.get("ui_verbose_log", False)))
        self.log_verbose_check.setToolTip(
            "默认关闭：只保留关键信息、告警与异常，隐藏全图画布/参考/预览统计/FPS 等刷屏日志。\n"
            "有需要时勾选即可立即显示详细日志，并同步影响下次启动的脚本日志。")
        self.log_verbose_check.toggled.connect(self._on_log_verbose_toggled)
        log_bar.addWidget(self.log_verbose_check)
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

        # ---------------- 测谎弹窗检测（本地 OpenCV） ----------------
        g_lie = QGroupBox("测谎弹窗检测（本地 OpenCV）")
        v_lie = QVBoxLayout(g_lie)
        self.lie_detect_enabled_check = QCheckBox("启用测谎弹窗检测（低频后台线程）")
        self.lie_detect_enabled_check.setChecked(
            bool(self.key_config.get("lie_detect_enabled", True)))
        self.lie_detect_enabled_check.setToolTip(
            "使用独立低频后台线程识别居中测谎/倒计时弹窗（默认 2 次/秒，CPU 占用 <0.5%）；\n"
            "UM 正在接管测谎小游戏期间自动休眠。")
        self.lie_detect_enabled_check.toggled.connect(self._on_lie_settings_changed)
        v_lie.addWidget(self.lie_detect_enabled_check)

        self.lie_detect_loose_check = QCheckBox("宽松模式（标题未命中时校验纹理与外框）")
        self.lie_detect_loose_check.setChecked(
            bool(self.key_config.get("lie_detect_loose", False)))
        self.lie_detect_loose_check.setToolTip(
            "标题模板匹配不到时，允许通过内部纹理复杂度与外框平滑度连续 2 帧确认。")
        self.lie_detect_loose_check.toggled.connect(self._on_lie_settings_changed)
        v_lie.addWidget(self.lie_detect_loose_check)

        lie_form = QFormLayout()
        self.lie_detect_freq_combo = QComboBox()
        self.lie_detect_freq_combo.addItem("1 次/秒（省电）", 1000)
        self.lie_detect_freq_combo.addItem("2 次/秒（推荐）", 500)
        self.lie_detect_freq_combo.addItem("4 次/秒（高灵敏）", 250)
        _lie_iv = int(self.key_config.get("lie_detect_interval_ms", 500) or 500)
        _lie_iv_idx = self.lie_detect_freq_combo.findData(_lie_iv)
        self.lie_detect_freq_combo.setCurrentIndex(_lie_iv_idx if _lie_iv_idx >= 0 else 1)
        self.lie_detect_freq_combo.currentIndexChanged.connect(self._on_lie_settings_changed)
        lie_form.addRow("检测频率", self.lie_detect_freq_combo)

        self.lie_detect_action_combo = QComboBox()
        self.lie_detect_action_combo.addItem("自动停止挂机脚本（推荐）", "stop")
        self.lie_detect_action_combo.addItem("自动暂停挂机脚本（F10 通道）", "pause")
        self.lie_detect_action_combo.addItem("仅告警不停止脚本", "alert_only")
        _lie_act = str(self.key_config.get("lie_detect_action", "stop") or "stop")
        _lie_act_idx = self.lie_detect_action_combo.findData(_lie_act)
        self.lie_detect_action_combo.setCurrentIndex(_lie_act_idx if _lie_act_idx >= 0 else 0)
        self.lie_detect_action_combo.setToolTip(
            "检测到测谎弹窗时对挂机脚本执行的动作：\n"
            "- 自动停止：立即终止挂机脚本并释放全部键鼠；\n"
            "- 自动暂停：发 PAUSE 暂停挂机并释放键鼠（按 F10 恢复）；\n"
            "- 仅告警：只写日志、发通知与提示音。")
        self.lie_detect_action_combo.currentIndexChanged.connect(self._on_lie_settings_changed)
        lie_form.addRow("命中动作", self.lie_detect_action_combo)
        self._wheel_safe(self.lie_detect_freq_combo, self.lie_detect_action_combo)
        v_lie.addLayout(lie_form)

        lie_alert_row = QHBoxLayout()
        self.lie_detect_wechat_check = QCheckBox("企业微信提醒")
        self.lie_detect_wechat_check.setChecked(
            bool(self.key_config.get("lie_detect_wechat", True)))
        self.lie_detect_wechat_check.toggled.connect(self._on_lie_settings_changed)
        self.lie_detect_beep_check = QCheckBox("本地提示音")
        self.lie_detect_beep_check.setChecked(
            bool(self.key_config.get("lie_detect_beep", True)))
        self.lie_detect_beep_check.toggled.connect(self._on_lie_settings_changed)
        lie_alert_row.addWidget(self.lie_detect_wechat_check)
        lie_alert_row.addWidget(self.lie_detect_beep_check)
        lie_alert_row.addStretch(1)
        v_lie.addLayout(lie_alert_row)

        lie_btn_row = QHBoxLayout()
        self.btn_lie_test_now = QPushButton("立即检测当前帧")
        self.btn_lie_test_now.setToolTip("对当前预览画面跑一次测谎弹窗检测并显示耗时（测试不触发停机/推送）")
        self.btn_lie_test_now.clicked.connect(self._on_lie_test_now)
        lie_btn_row.addWidget(self.btn_lie_test_now)
        lie_btn_row.addStretch(1)
        v_lie.addLayout(lie_btn_row)

        self.lie_detect_status_label = QLabel("状态：等待画面…")
        self.lie_detect_status_label.setObjectName("Hint")
        self.lie_detect_status_label.setWordWrap(True)
        v_lie.addWidget(self.lie_detect_status_label)

        self.lie_detect_perf_label = QLabel("耗时：—")
        self.lie_detect_perf_label.setObjectName("Hint")
        self.lie_detect_perf_label.setWordWrap(True)
        v_lie.addWidget(self.lie_detect_perf_label)
        lay_lie.addWidget(g_lie)

        # ---------------- 脚本桥接（TCP NDJSON 服务） ----------------
        g_ugp1 = QGroupBox("7 · 脚本桥接（TCP NDJSON 服务）")
        v = QVBoxLayout(g_ugp1)
        self.ugp1_auto_connect_check = QCheckBox("启用脚本桥接（开启脚本时自动连接）")
        self.ugp1_auto_connect_check.setChecked(
            bool(self.key_config.get("bridge_auto_connect", False)))
        self.ugp1_auto_connect_check.setToolTip(
            "勾选后：开启挂机脚本或点击「运行」时自动启动脚本桥接监听；\n"
            "不勾选：完全不启用脚本桥接，开启脚本也不连接（取消勾选会立即停止当前监听）。")
        self.ugp1_auto_connect_check.toggled.connect(self._on_ugp1_auto_connect_changed)
        v.addWidget(self.ugp1_auto_connect_check)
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
        lay_lie.addWidget(g_ugp1)

        # ---------------- 企业微信通知与测谎录像 ----------------
        g_notify = QGroupBox("8 · 企业微信通知与测谎录像")
        v_ntf = QVBoxLayout(g_notify)
        ntf_form = QFormLayout()
        wh_row = QHBoxLayout()
        self.wechat_webhook_edit = QLineEdit(str(resolve_webhook().get("url") or ""))
        self.wechat_webhook_edit.setPlaceholderText("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...")
        self.wechat_webhook_edit.setToolTip("保存到程序目录 wechat_webhook.txt，主程序与挂机脚本共用")
        self.btn_webhook_save = QPushButton("保存")
        self.btn_webhook_save.clicked.connect(self._save_wechat_webhook)
        self.btn_webhook_test = QPushButton("测试")
        self.btn_webhook_test.clicked.connect(self._test_wechat_webhook)
        wh_row.addWidget(self.wechat_webhook_edit, 1)
        wh_row.addWidget(self.btn_webhook_save)
        wh_row.addWidget(self.btn_webhook_test)
        ntf_form.addRow("企业微信链接", wh_row)

        self.only_jc_mode_check = QCheckBox("仅测谎监督模式（不打怪/不移动，仅测谎接管与录像）")
        self.only_jc_mode_check.setChecked(
            not bool(self.key_config.get("normal_enable", True)))
        self.only_jc_mode_check.setToolTip("勾选后脚本只监督测谎小游戏与录像，不执行任何挂机打怪或移动；重启生效")
        self.only_jc_mode_check.toggled.connect(self._save_key_config_now)
        ntf_form.addRow("", self.only_jc_mode_check)

        jc_row = QHBoxLayout()
        self.jc_alert_check = QCheckBox("测谎企业微信提醒")
        self.jc_alert_check.setChecked(
            bool(self.key_config.get("jc_alert_enabled", True)))
        self.jc_alert_check.toggled.connect(self._save_key_config_now)
        self.jc_esc_check = QCheckBox("测谎结束自动按 ESC")
        self.jc_esc_check.setChecked(
            bool(self.key_config.get("jc_result_esc_enabled", True)))
        self.jc_esc_check.setToolTip("同时控制脚本侧与桥接侧在测谎结束后的自动 ESC 收尾")
        self.jc_esc_check.toggled.connect(self._save_key_config_now)
        jc_row.addWidget(self.jc_alert_check)
        jc_row.addWidget(self.jc_esc_check)
        jc_row.addStretch(1)
        ntf_form.addRow("测谎选项", jc_row)

        self.jc_rec_enabled_check = QCheckBox("测谎小游戏自动录像（shapes 期间）")
        self.jc_rec_enabled_check.setChecked(
            bool(self.key_config.get("jc_rec_enabled", True)))
        self.jc_rec_enabled_check.toggled.connect(self._save_key_config_now)
        ntf_form.addRow("", self.jc_rec_enabled_check)

        rec_row = QHBoxLayout()
        self.jc_rec_dir_edit = QLineEdit(
            str(self.key_config.get("jc_rec_dir") or r"E:\w11\自动\测谎截图"))
        self.jc_rec_dir_edit.editingFinished.connect(self._save_key_config_now)
        self.btn_jc_rec_browse = QPushButton("浏览…")
        self.btn_jc_rec_browse.clicked.connect(self._browse_jc_rec_dir)
        rec_row.addWidget(self.jc_rec_dir_edit, 1)
        rec_row.addWidget(self.btn_jc_rec_browse)
        ntf_form.addRow("录像保存目录", rec_row)
        v_ntf.addLayout(ntf_form)
        lay_lie.addWidget(g_notify)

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

        for _lay in (lay_screen, lay_canvas, lay_keys, lay_auto, lay_lie, lay_pub):
            _lay.addStretch(1)
        self.right_tabs = QTabWidget()
        self.right_tabs.addTab(tab_screen, "屏幕与识别")
        self.right_tabs.addTab(tab_canvas, "画布视图")
        self.right_tabs.addTab(tab_keys, "按键")
        self.right_tabs.addTab(tab_auto, "自动化")
        self.right_tabs.addTab(tab_lie, "测谎页面")
        self.right_tabs.addTab(tab_pub, "发布LKVM")
        right_layout.addWidget(self.right_tabs)

        # 发布状态刷新定时器（500ms，同独立发布端）
        self._lkvm_pub_timer = QTimer(self)
        self._lkvm_pub_timer.setInterval(500)
        self._lkvm_pub_timer.timeout.connect(self._refresh_lkvm_publish_status)

        # 右侧控件栏：宽度按各标签页内容的最大宽度一次定死，
        # 保证所有控件完整显示、不需要横向滚动；固定下来避免按钮文字变化
        # （如"识别中…"）导致整栏宽度抖动。每个标签页内部各自纵向滚动。
        _pages = (page_screen, page_canvas, page_keys, page_auto, page_lie, page_pub)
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

    @staticmethod
    def _panel_to_canvas_scale(meta) -> float:
        """面板像素 → 画布像素比例（canvas px / panel px）。

        1 面板px = 2^mag 世界px（实测口径），canvas px = world / (width/cw)，
        所以 k = 2^mag / (world_per_canvas_px)。长条/高图的小地图只显示局部窗口，
        不能用 cw/vw——那等于假设整幅画布都塞进面板，永远判不出卷轴。
        """
        try:
            cw, ch = meta.canvas_size
            cw = max(1.0, float(cw))
            ch = max(1.0, float(ch))
            mag = float(getattr(meta, "magnification", 0.0) or 0.0)
            if mag <= 0.0:
                return 0.0
            wpc = 0.5 * (float(meta.width) / cw + float(meta.height) / ch)
            if wpc <= 1e-6:
                return 0.0
            return float((2.0 ** mag) / wpc)
        except (AttributeError, TypeError, ValueError, ZeroDivisionError):
            return 0.0

    def _build_align_layers(self, meta, cw, ch):
        """平台层（画布坐标）：[(y_canvas, [(x1, x2), ...])]。

        贴边锚点只给出一个候选绝对偏移（0 或 canvas−窗口），必须靠平台数据
        印证——小地图美术里的黄色装饰也会「黄点在动+地图静止」，光看运动
        特征会把锚点定死。
        """
        pg = self._load_platform_graph()
        if pg is None:
            return []
        try:
            mx = float(meta.center_x)
            my = float(meta.center_y)
            sx = float(cw) / float(meta.width)
            sy = float(ch) / float(meta.height)
        except (AttributeError, TypeError, ValueError, ZeroDivisionError):
            return []
        out = []
        for nd in getattr(pg, "nodes", {}).values():
            try:
                if float(nd.length) < 30.0:      # 太窄的碎平台站不住
                    continue
                y = (float(nd.y) + my) * sy
                a = (float(nd.x_min) + mx) * sx
                b = (float(nd.x_max) + mx) * sx
            except (AttributeError, TypeError, ValueError):
                continue
            out.append((y, [(a, b)]))
        return out

    def _open_hat_dialog(self, mode: str):
        sub = self._grab_hat_sub()
        if sub is None:
            return None
        rgb = cv2.cvtColor(sub, cv2.COLOR_BGR2RGB)
        dlg = _HatCaptureDialog(frame_to_qimage(rgb), sub, mode, self)
        if dlg.exec() != QDialog.Accepted:
            return None
        return dlg.result()

    def _potion_enabled(self) -> bool:
        """自动吃药总开关：界面勾选框优先，缺控件时读配置文件值。"""
        chk = getattr(self, "potion_enabled_check", None)
        if chk is not None:
            return bool(chk.isChecked())
        return bool(self.key_config.get("potion_enabled", False))

    def _build_zone_jobs(self) -> list:
        """从当前预览帧里构建分域推理任务。

        - outer：**整块外层区域**送检，同时跑 monster*（前缀匹配）与界面配置的 realme 类别
          （模型里没有 realme 时自动跳过该类，不报错）；
        - outer_zoom：围绕上一帧主角色位置裁剪的 realme 高分辨率放大区（可选），
          只跑 realme 类别，坐标映射回外层画面，脚本侧按 zone 去重；
        - 小地图不再进这里：由 minimap.py 做纯 CV；
        - 任务取自**同一帧** self.frame（同一 tick 抓的外层画面），天然同一时序。
        """
        if self.frame is None or self.region is None:
            return []
        fh, fw = self.frame.shape[:2]
        hud_mask_on = bool(self.key_config.get("hud_mask_enabled", True))
        try:
            hud_bottom_px = max(0, int(self.key_config.get("hud_mask_bottom_px", 0) or 0))
        except (TypeError, ValueError):
            hud_bottom_px = 0

        def _hud_rects_in_crop(off_x: int, off_y: int) -> list[tuple[int, int, int, int]]:
            rects = []
            for key in ("me", "hp_bar", "mp_bar"):
                z = self.zones.get(key)
                if z is None and key == "me":
                    z = getattr(self, "_autoframe_box", None)
                if z and len(z) >= 4:
                    rects.append((int(z[0]) - off_x, int(z[1]) - off_y, int(z[2]), int(z[3])))
            return rects

        if self.capture_source in ("camera", "lkvm"):
            # 采集卡/LKVM：只裁剪识别区域送检（默认整帧时与原来完全一致）
            rx, ry, rw, rh = (int(v) for v in self.region)
            rx = max(0, min(rx, max(0, fw - 1)))
            ry = max(0, min(ry, max(0, fh - 1)))
            rw = max(1, min(rw, fw - rx))
            rh = max(1, min(rh, fh - ry))
            if hud_mask_on:
                # 只拷贝一次独立连续副本，再原地打 HUD 遮罩（绝不修改 self.frame）
                crop = np.array(self.frame[ry:ry + rh, rx:rx + rw], copy=True, order="C")
                crop = apply_hud_mask(
                    crop, _hud_rects_in_crop(rx, ry), bottom_px=hud_bottom_px, inplace=True)
            else:
                crop = np.ascontiguousarray(self.frame[ry:ry + rh, rx:rx + rw])
            jobs = [{
                "zone": "outer",
                "frame": crop,
                "rect": (rx, ry, rw, rh),
                "classes": self._outer_classes(),
                "imgsz": zone_imgsz("outer", rw, rh),
            }]
            zoom = self._build_realme_zoom_job(
                rh, rw, rx, ry, src_frame=crop, local_offset=(rx, ry))
        else:
            ox, oy = self._outer_origin_screen()
            outer_frame = self.frame
            if hud_mask_on:
                outer_frame = apply_hud_mask(
                    outer_frame, _hud_rects_in_crop(0, 0), bottom_px=hud_bottom_px)
            jobs = [{
                # outer：整块外层区域推理；imgsz 仍按训练尺度换算（640 × 长边 / 1024）
                "zone": "outer",
                "frame": outer_frame,
                "rect": (ox, oy, fw, fh),
                "classes": self._outer_classes(),
                "imgsz": zone_imgsz("outer", fw, fh),
            }]
            zoom = self._build_realme_zoom_job(
                fh, fw, int(ox), int(oy), src_frame=outer_frame, local_offset=(0, 0))
        if zoom is not None:
            jobs.append(zoom)
        return jobs

    def _build_realme_zoom_job(self, fh: int, fw: int, ox: int, oy: int,
                               src_frame=None,
                               local_offset: tuple[int, int] = (0, 0)):
        """realme 高分辨率放大区：围绕上一帧主角色框中心裁剪小块单独送检。

        outer 整块送检时主角在整图占比小，低分辨率下容易漏检/置信度低。
        放大区只跑 realme 类别，按接近原生分辨率送检（不按 1024 训练基准缩），
        rect 用屏幕坐标（与 outer 同口径），_infer_jobs 会把结果映射回外层画面。
        上一帧 realme 位置缺失/超过 1s 时不生成（恢复期只有 outer 一块）。
        """
        if not bool(self.key_config.get("realme_zoom_enabled", True)):
            return None
        try:
            scale = float(self.key_config.get("realme_zoom_scale", 3.0) or 3.0)
        except (TypeError, ValueError):
            scale = 3.0
        if scale <= 1.0:
            return None
        # outer 块刚以高置信度稳定检出 realme 时跳过放大区二次推理（每帧少跑
        # 一次完整 model.predict）；outer 漏检/低置信超过宽限期后才启用 zoom 兜底。
        try:
            skip_conf = float(self.key_config.get("realme_zoom_skip_conf", 0.55))
            skip_age = float(self.key_config.get("realme_zoom_skip_age_s", 0.30))
        except (TypeError, ValueError):
            skip_conf, skip_age = 0.55, 0.30
        if skip_conf > 0:
            outer_last = getattr(self, "_realme_outer_last", None)
            if isinstance(outer_last, dict):
                age = time.monotonic() - float(outer_last.get("t") or 0.0)
                if (age <= skip_age
                        and float(outer_last.get("conf") or 0.0) >= skip_conf):
                    return None
        last = getattr(self, "_realme_last", None)
        if not isinstance(last, dict):
            return None
        det = last.get("det")
        if not isinstance(det, dict):
            return None
        if time.monotonic() - float(last.get("t") or 0.0) > 1.0:
            return None
        try:
            x1, y1, x2, y2 = (float(v) for v in det.get("xyxy") or ())
        except (TypeError, ValueError):
            return None
        base_frame = self.frame if src_frame is None else src_frame
        if base_frame is None:
            return None
        off_x, off_y = int(local_offset[0]), int(local_offset[1])
        bw, bh = max(1.0, x2 - x1), max(1.0, y2 - y1)
        side = min(480.0, max(96.0, max(bw, bh) * scale))
        cx, cy = (x1 + x2) / 2.0 - off_x, (y1 + y2) / 2.0 - off_y
        if cx < 0.0 or cy < 0.0 or cx >= fw or cy >= fh:
            return None
        rx = min(max(cx - side / 2.0, 0.0), max(0.0, fw - side))
        ry = min(max(cy - side / 2.0, 0.0), max(0.0, fh - side))
        rx, ry = int(rx), int(ry)
        rw = min(int(side), fw - rx)
        rh = min(int(side), fh - ry)
        if rw < 16 or rh < 16 or rx < 0 or ry < 0:
            return None
        crop = np.ascontiguousarray(base_frame[ry:ry + rh, rx:rx + rw])
        realme = str(self.realme_class or "realme").strip().rstrip("*")
        # 放大区按接近原生分辨率送检，放大才有意义；上限 640 与模型训练一致
        imgsz = max(96, min(640, ((max(rw, rh) + 31) // 32) * 32))
        return {
            "zone": "outer_zoom",
            "frame": crop,
            "rect": (ox + rx, oy + ry, rw, rh),
            "classes": (f"{realme}*",),
            "imgsz": imgsz,
        }

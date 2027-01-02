# -*- coding: utf-8 -*-
"""demo_follow_me 語意模組：小地圖座標、參考圖對齊與全圖拓撲定位。"""



def _check_region_scale() -> None:
    """小地图改为纯 CV 检测后不再依赖模型尺度；保留空实现避免调用点报错。"""
    return


def _minimap_snapshot():
    """读取宿主发布的小地图状态（黄菱形/红圆/橙圆）；没有就返回 None。

    走位等阻塞循环每 10ms 会调多个 getter（pos/platform/snapped/scale…），
    每个 getter 都走这里；MinimapAPI.latest 每次都是 open+json.load 读盘，
    不做缓存时约 800+ 次/秒。这里按 25ms 复用同一快照，把读盘降到 ≤40 次/秒。
    """
    api = globals().get("minimap")
    if api is None:
        return None
    now = time.monotonic()
    entry = _MM_SNAPSHOT_CACHE.get("entry")
    if isinstance(entry, tuple) and len(entry) == 2:
        if now - float(entry[0]) < _MM_SNAPSHOT_TTL_S:
            return entry[1]
    elif now - float(_MM_SNAPSHOT_CACHE.get("at") or 0.0) < _MM_SNAPSHOT_TTL_S:
        return _MM_SNAPSHOT_CACHE.get("snap")
    try:
        snap = api.latest(CONFIG["max_age_ms"])
    except Exception as exc:
        _log_once_platform("minimap_error", f"读取小地图状态失败（忽略）：{exc}")
        snap = None
    _MM_SNAPSHOT_CACHE["entry"] = (now, snap)
    _MM_SNAPSHOT_CACHE["at"] = now
    _MM_SNAPSHOT_CACHE["snap"] = snap
    return snap


def _minimap_demand_hz(state, mode) -> float:
    """小地图帧率需求（Hz）：#8 起任何状态/模式都不再降频，固定给上限 30。

    旧逻辑按 jc 2Hz / 攻击 10Hz / 走位 15Hz / 爬绳 30Hz 分档降频，巡路走位与跳抓
    实际只拿到 12~15Hz 观测，滞后被拉长；现在宿主也不再按此限帧，来帧就算。
    """
    return 30.0


def _publish_minimap_demand(state, hz: float) -> None:
    """把帧率需求 + realme 锚点门控椭圆优先写入共享内存（SHM 正常时零写盘）。"""
    now = time.monotonic()
    hz = float(hz)
    prev = float(state.get("mm_demand_hz") or 0.0)
    gate = state.get("rp_gate")
    gatev = ([round(float(v), 1) for v in gate]
             if gate is not None and len(gate) == 4 else None)
    same = (abs(prev - hz) < 0.1 and gatev == (state.get("mm_demand_gate") or None))
    last_at = float(state.get("mm_demand_at") or 0.0)
    if same and (now - last_at) < 1.0:
        return
    if not same and (now - last_at) < 0.10:
        return
    state["mm_demand_hz"] = hz
    state["mm_demand_gate"] = gatev
    state["mm_demand_at"] = now
    payload = {"minimap_hz": hz, "realme_gate": gatev, "updated_at": time.time()}
    shm_ok = False
    try:
        from app import shm_ipc as _shm_ipc
        shm_ok = bool(_shm_ipc.write_channel(_MINIMAP_DEMAND_PATH, payload, size=8192))
    except Exception:
        shm_ok = False
    if shm_ok:
        return
    if now - float(state.get("mm_demand_disk_at") or 0.0) < 0.50:
        return
    state["mm_demand_disk_at"] = now
    try:
        tmp = _MINIMAP_DEMAND_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, _MINIMAP_DEMAND_PATH)
    except OSError:
        return


def _point_to_mm_px(mm, point):
    """把 {nx,ny} 或 {x,y,zone_w,zone_h} 换成当前小地图局部像素；无效返回 None。"""
    if not isinstance(point, dict):
        return None
    size = getattr(mm, "size", None) or (0, 0)
    zw, zh = int(size[0]), int(size[1])
    if zw <= 0 or zh <= 0:
        return None
    nx, ny = point.get("nx"), point.get("ny")
    if nx is not None and ny is not None:
        return float(nx) * zw, float(ny) * zh
    px, py = point.get("x"), point.get("y")
    if px is None or py is None:
        return None
    sw = int(point.get("zone_w") or zw) or zw
    sh = int(point.get("zone_h") or zh) or zh
    return float(px) * zw / sw, float(py) * zh / sh


def _fullmap_dot_saturated(mm) -> bool:
    """黄点是否贴住小地图内框边缘（宿主 locator 字段；没有该字段时为 False）。"""
    loc = getattr(mm, "locator", None) if mm is not None else None
    if not isinstance(loc, dict):
        return False
    return bool(loc.get("saturated")) and str(loc.get("edge") or "none") != "none"


def _fullmap_get_graph(loc):
    """按 locator.map_id / CONFIG['fullmap_map_json'] 加载地图并构建拓扑图（按 id 缓存）。"""
    mid = str((loc or {}).get("map_id") or "").strip()
    if not mid:
        return None
    if mid in _FULLMAP_GRAPH_CACHE:
        return _FULLMAP_GRAPH_CACHE[mid]
    graph = None
    try:
        import json as _json
        import fullmap_graph as _fg
        _base_repo = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
        _data_dir = str(CONFIG.get("fullmap_data_dir") or "").strip()
        _search_dirs = []
        if _data_dir:
            _search_dirs.append(os.path.join(_data_dir, "maps"))
            _search_dirs.append(_data_dir)
        _search_dirs.extend([
            os.path.join(_base_repo, "maps"),
            os.path.join(_base_repo, "..", "maps"),
            r"E:\w11\XUEXI\mxdjson\data\maps",
        ])
        _explicit = str(CONFIG.get("fullmap_map_json") or "").strip()
        path = _fg.resolve_map_json_path(mid, explicit_path=_explicit, search_dirs=_search_dirs)
        if path and os.path.isfile(path):
            _cache_dir = os.path.join(_base_repo, "assets", "topology_cache")
            _cal_path = os.path.join(_base_repo, "assets", "minimap_x_calibrations.json")
            if not os.path.isfile(_cal_path):
                _cal_path = None
            try:
                graph = _fg.load_or_build_topology(
                    mid, path, _cache_dir,
                    merge_short_platforms=bool(CONFIG.get("fullmap_merge_short_platforms", False)),
                    enable_teleport=bool(CONFIG.get("fullmap_enable_teleport", True)),
                    teleport_distance_px=float(CONFIG.get("fullmap_teleport_distance_px", 150.0)),
                    calibration_path=_cal_path)
            except Exception:
                with open(path, encoding="utf-8") as fh:
                    data = _json.load(fh)
                data.setdefault("map_id", mid)
                graph = _fg.PlatformGraphBuilder().build(data)
            _sp_tot = sum(int(getattr(n, "spawn_count", 0) or 0) for n in graph.nodes.values())
            _sp_tag = (" 刷怪点=%d" % _sp_tot) if getattr(graph, "has_life_data", False) else ""
            log("[全图·拓扑] map=%s 平台=%d 边=%d%s" % (
                mid, len(graph.nodes), len(graph.edges), _sp_tag))
        else:
            log("[全图·拓扑] 未找到地图文件 map=%s（data_dir=%s explicit=%s）" % (
                mid, _data_dir or "-", _explicit or "-"))
    except Exception as exc:
        log("[全图·拓扑] 构建失败：%s" % exc)
        graph = None
    _FULLMAP_GRAPH_CACHE[mid] = graph
    return graph


def _fullmap_filtered_graph(base, blocked_lids):
    """按「拉黑绳/梯」从拓扑里剔除梯绳及引用它们的边（不改原图与落盘缓存）。

    拉黑平台不走这里：用户口径是「不把它当平台/不作为巡路目标，路过也没事」，
    由 FSM 的 get_blocked_pids 把它排除出目标池即可，拓扑节点和边都保留；
    拉黑绳/梯：从 ladders 删掉；ladder_id/target_ladder_id 引用它的边
    （CLIMB_* / JUMP_GRAB / JUMP_ROPE_*）一并删掉 → 不再抓/爬这根绳。
    空拉黑直接返回原图（零开销）；同一组合复用缓存对象，FSM 不会反复重建。
    """
    if base is None:
        return None
    if not blocked_lids:
        return base
    key = (id(base), tuple(sorted(int(v) for v in blocked_lids)))
    hit = _FULLMAP_FILTERED_GRAPH.get(key)
    if hit is not None:
        return hit
    try:
        import fullmap_graph as _fg
        nodes = dict(base.nodes)
        ladders = [ld for ld in (getattr(base, "ladders", None) or [])
                   if int(getattr(ld, "id", -1)) not in blocked_lids]
        edges = []
        for e in (getattr(base, "edges", None) or []):
            _lid = getattr(e, "ladder_id", None)
            _tlid = getattr(e, "target_ladder_id", None)
            if _lid is not None and int(_lid) in blocked_lids:
                continue
            if _tlid is not None and int(_tlid) in blocked_lids:
                continue
            edges.append(e)
        g = _fg.PlatformGraph(str(getattr(base, "map_id", "") or ""),
                              nodes, ladders, edges,
                              portals=list(getattr(base, "portals", None) or []),
                              has_life_data=bool(getattr(base, "has_life_data", False)),
                              mob_rate=float(getattr(base, "mob_rate", 1.0) or 1.0))
    except Exception:
        return base
    _FULLMAP_FILTERED_GRAPH[key] = g
    return g


def _dl_tp_list(settings):
    """读出瞬移点列表（小地图局部坐标）。"""
    raw = None
    if isinstance(settings, dict):
        raw = settings.get("teleport_points")
    if raw is None:
        raw = CONFIG.get("dual_layer_teleport_points")
    out = []
    for p in raw or []:
        try:
            if isinstance(p, dict):
                out.append({"x": float(p.get("x") or 0),
                            "y": float(p.get("y") or 0)})
            else:
                out.append({"x": float(p[0]), "y": float(p[1])})
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _dl_update_layer(state, raw, mm):
    """判层迟滞：连续 N 个新小地图帧一致 + 持续 window_s 才切换，避免边界抖动来回跳。

    以前只要求连续 2 帧（约 0.15s），层判定在 upper/lower 间 1-2s 内反复抖动，
    导致切层方向错乱。现在额外要求 pending_raw 持续稳定 ≥0.5s 才允许切换，
    抖动时保持旧的稳定层，不跟着噪声来回跳。
    """
    if raw is None:
        return state.get("dl_layer_stable")
    need = max(1, int(CONFIG.get("dual_layer_layer_confirm_frames", 3)))
    if not CONFIG.get("human_enabled", False):
        need = 1
    window_s = max(0.0, float(CONFIG.get("dual_layer_layer_stable_window_s", 0.5)))
    seq = getattr(mm, "seq", None)
    stamp = seq if seq is not None else getattr(mm, "ts", None)
    now = time.monotonic()
    stable = state.get("dl_layer_stable")
    if stable is None:
        state["dl_layer_stable"] = raw
        state["dl_layer_pending_raw"] = raw
        state["dl_layer_confirm"] = need
        state["dl_layer_pending_since"] = now
        state["dl_layer_last_seq"] = stamp
        return raw
    if stamp is not None and stamp == state.get("dl_layer_last_seq"):
        return stable
    state["dl_layer_last_seq"] = stamp
    if raw == state.get("dl_layer_pending_raw"):
        state["dl_layer_confirm"] = int(state.get("dl_layer_confirm") or 0) + 1
    else:
        state["dl_layer_pending_raw"] = raw
        state["dl_layer_confirm"] = 1
        state["dl_layer_pending_since"] = now
    pending_since = float(state.get("dl_layer_pending_since") or now)
    if (int(state.get("dl_layer_confirm") or 0) >= need
            and (window_s <= 0.0 or now - pending_since >= window_s)
            and raw != stable):
        state["dl_layer_stable"] = raw
        log(f"[双层挂机] 判层切换为 {raw}（连续 {need} 帧 + 稳定 {window_s:.1f}s）")
        return raw
    return state.get("dl_layer_stable")

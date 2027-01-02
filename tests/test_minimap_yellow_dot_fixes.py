"""Regression tests for minimap yellow-dot false lock on sandstone/static art."""
import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


class _MiniArr:
    """Tiny pure-Python 2D/3D array shim so minimap tests run without numpy."""

    def __init__(self, data):
        self._data = data
        self.shape = self._infer_shape(data)
        self.size = 1
        for d in self.shape:
            self.size *= d

    @staticmethod
    def _infer_shape(d):
        sh = []
        cur = d
        while isinstance(cur, list):
            sh.append(len(cur))
            cur = cur[0] if cur else []
        return tuple(sh)

    def _flat(self, node=None):
        if node is None:
            node = self._data
        if isinstance(node, list):
            for x in node:
                yield from self._flat(x)
        else:
            yield node

    def astype(self, _t):
        def _conv(node):
            if isinstance(node, list):
                return [_conv(x) for x in node]
            return bool(node)
        return _MiniArr(_conv(self._data))

    def any(self):
        return any(bool(x) for x in self._flat())

    def sum(self):
        return sum(1 if isinstance(x, bool) and x else (0 if isinstance(x, bool) else x)
                   for x in self._flat())

    def mean(self):
        vals = list(self._flat())
        return sum(vals) / float(max(1, len(vals)))

    def _elemwise(self, other, fn):
        def _rec(a, b):
            if isinstance(a, list):
                if isinstance(b, list):
                    return [_rec(x, y) for x, y in zip(a, b)]
                return [_rec(x, b) for x in a]
            return fn(a, b)
        b_data = other._data if isinstance(other, _MiniArr) else other
        return _MiniArr(_rec(self._data, b_data))

    def __ge__(self, o):
        return self._elemwise(o, lambda a, b: a >= b)

    def __le__(self, o):
        return self._elemwise(o, lambda a, b: a <= b)

    def __and__(self, o):
        return self._elemwise(o, lambda a, b: bool(a) and bool(b))

    def __getitem__(self, idx):
        if isinstance(idx, _MiniArr):
            # Boolean mask selection on 2D array
            out = []
            for r_a, r_m in zip(self._data, idx._data):
                for va, vm in zip(r_a, r_m):
                    if vm:
                        out.append(va)
            return _MiniArr(out)
        if not isinstance(idx, tuple):
            return self._data[idx]
        if len(idx) == 2:
            ys, xs = idx
            if isinstance(ys, int) and isinstance(xs, int):
                return self._data[ys][xs]
            rows = self._data[ys]
            return _MiniArr([row[xs] for row in rows])
        if len(idx) == 3:
            ys, xs, cs = idx
            rows = self._data[ys]
            return _MiniArr([[px[cs] for px in row[xs]] for row in rows])
        raise KeyError(idx)


def _import_minimap():
    stubbed = False
    if "numpy" not in sys.modules:
        try:
            import numpy as _np  # noqa: F401
        except ImportError:
            mod = types.ModuleType("numpy")
            mod.ndarray = object
            mod.uint8 = int
            mod.array = lambda v, dtype=None: v
            mod.count_nonzero = lambda a: int(a.sum()) if isinstance(a, _MiniArr) else sum(1 for x in a if x)
            sys.modules["numpy"] = mod
            stubbed = True
    import app.minimap as mm
    return mm, stubbed


def _make_hsv_patch(h, w, fill_hsv, pixels=None):
    grid = [[[fill_hsv[0], fill_hsv[1], fill_hsv[2]] for _ in range(w)] for _ in range(h)]
    for (y, x), val in (pixels or {}).items():
        grid[y][x] = list(val)
    return _MiniArr(grid)


class TestMinimapYellowDotFixes(unittest.TestCase):
    def test_yellow_core_rejects_dull_sandstone_and_accepts_player_diamond(self):
        mm, stubbed = _import_minimap()
        try:
            # 101030101 sandstone terrain: H=23, S=108, V=195 (matches loose S>=80 and white-core S<=200)
            sandstone_hsv = _make_hsv_patch(6, 6, (23, 108, 195))
            self.assertTrue(
                mm._has_white_core(sandstone_hsv, 0, 0, 6, 6, small=True),
                "确认旧逻辑里砂岩块会误过白心检查",
            )
            self.assertFalse(
                mm._has_yellow_core(sandstone_hsv, 0, 0, 6, 6),
                "低饱和砂岩块必须被 _has_yellow_core 拒绝",
            )
            self.assertFalse(
                mm._me_criteria_ok(sandstone_hsv, 0, 0, 6, 6, 36, 4, 1.0, 1.0),
                "砂岩块不得通过 _me_criteria_ok",
            )

            # Real player 6x6 yellow diamond: saturated yellow ring (H=29, S=245, V=255) + 2x2 white core
            diamond_px = {}
            rows = [(2, 3), (1, 4), (0, 5), (0, 5), (1, 4), (2, 3)]
            for dy, (a, b) in enumerate(rows):
                for dx in range(a, b + 1):
                    diamond_px[(dy, dx)] = (29, 245, 255)
            for dy in (2, 3):
                for dx in (2, 3):
                    diamond_px[(dy, dx)] = (30, 110, 255)
            diamond_hsv = _make_hsv_patch(6, 6, (0, 0, 40), diamond_px)
            self.assertTrue(mm._has_yellow_core(diamond_hsv, 0, 0, 6, 6))
            self.assertTrue(mm._has_white_core(diamond_hsv, 0, 0, 6, 6, small=True))
            self.assertTrue(mm._me_criteria_ok(diamond_hsv, 0, 0, 6, 6, 24, 4, 0.667, 1.0))
        finally:
            if stubbed:
                sys.modules.pop("numpy", None)
                sys.modules.pop("app.minimap", None)

    def test_me_score_prefers_real_diamond_over_solid_square_decoy(self):
        mm, stubbed = _import_minimap()
        try:
            # Real 6x6 diamond (extent=0.667, saturated yellow ring + white core)
            d_mask = [[0] * 6 for _ in range(6)]
            d_px = {}
            for dy, (a, b) in enumerate([(2, 3), (1, 4), (0, 5), (0, 5), (1, 4), (2, 3)]):
                for dx in range(a, b + 1):
                    d_mask[dy][dx] = 255
                    d_px[(dy, dx)] = (29, 245, 255)
            for dy in (2, 3):
                for dx in (2, 3):
                    d_px[(dy, dx)] = (30, 110, 255)
            diamond_hsv = _make_hsv_patch(6, 6, (0, 0, 40), d_px)
            s_diamond = mm._me_score(diamond_hsv, _MiniArr(d_mask), 0, 0, 6, 6, 24.0 / 36.0)

            # Solid 5x5 dull sandstone square with 3 borderline yellow pixels (extent=1.0)
            sq_mask = _MiniArr([[255] * 5 for _ in range(5)])
            sq_px = {(0, 0): (26, 175, 210), (0, 1): (26, 175, 210), (0, 2): (26, 175, 210)}
            sq_hsv = _make_hsv_patch(5, 5, (23, 110, 195), sq_px)
            s_decoy = mm._me_score(sq_hsv, sq_mask, 0, 0, 5, 5, 1.0)

            self.assertGreater(
                s_diamond, s_decoy + 0.25,
                f"真黄菱形得分({s_diamond})应显著高于实心浅黄方块诱饵({s_decoy})",
            )
        finally:
            if stubbed:
                sys.modules.pop("numpy", None)
                sys.modules.pop("app.minimap", None)

    def test_template_threshold_calibrated_for_ccoeff_normed(self):
        mm, stubbed = _import_minimap()
        try:
            self.assertLessEqual(mm.ME_TPL_SCORE, 0.85)
            self.assertGreaterEqual(mm.ME_TPL_SCORE, 0.70)
            self.assertLessEqual(mm.ME_TPL_REFRESH, 0.95)
        finally:
            if stubbed:
                sys.modules.pop("numpy", None)
                sys.modules.pop("app.minimap", None)

    def test_tracker_bg_yellow_mask_rejects_static_fallback_when_real_me_exists(self):
        """Even if prev/template was stuck on a static bg pixel, bg_yellow_mask recovers to real player."""
        mm, stubbed = _import_minimap()
        orig_det, orig_cv2, orig_tpl = mm.detect, mm.cv2, mm.ME_TPL_ENABLE
        orig_mtpl = mm._match_me_template
        orig_mktpl = mm._make_me_template
        orig_rx = mm._detect_me_relaxed
        orig_crx = mm._detect_me_color_relaxed
        orig_grx = mm._detect_me_global_relaxed
        try:
            mm.cv2 = object()
            mm.ME_TPL_ENABLE = True
            # Two candidates: static yellow icon at (47, 23) + real player at (33, 55)
            mm.detect = lambda _f, _z: {
                "markers": [
                    {"kind": "me", "cx": 47.0, "cy": 23.0, "w": 6, "h": 6, "conf": 0.95},
                    {"kind": "me", "cx": 33.0, "cy": 55.0, "w": 6, "h": 6, "conf": 0.88},
                ],
                "errors": [],
            }
            # Simulate template still matching the static icon at (47, 23)
            mm._match_me_template = lambda *_a, **_kw: {
                "kind": "me", "cx": 47.0, "cy": 23.0, "w": 7, "h": 7, "conf": 0.92,
                "template": True, "tpl_score": 0.92, "stale": False, "misses": 0,
            }
            mm._make_me_template = lambda *_a, **_kw: None
            mm._detect_me_relaxed = lambda *_a, **_kw: None
            mm._detect_me_color_relaxed = lambda *_a, **_kw: None
            mm._detect_me_global_relaxed = lambda *_a, **_kw: None

            class _Frame:
                shape = (120, 120, 3)
                size = 120 * 120 * 3

                def __getitem__(self, _idx):
                    return None

            bg_grid = [[0] * 113 for _ in range(97)]
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    bg_grid[23 + dy][47 + dx] = 255
            bg_mask = _MiniArr(bg_grid)

            tr = mm.MinimapTracker()
            z = (0, 0, 113, 97)
            tr._zone = z
            tr._prev = (47.0, 23.0)
            tr._tpl = {"tpl": object(), "mask": object()}
            out = tr.detect(_Frame(), z, bg_yellow_mask=bg_mask)
            me_list = [m for m in out["markers"] if m.get("kind") == "me"]
            self.assertEqual(len(me_list), 1)
            self.assertAlmostEqual(me_list[0]["cx"], 33.0, delta=0.5)
            self.assertAlmostEqual(me_list[0]["cy"], 55.0, delta=0.5)
        finally:
            mm.detect, mm.cv2, mm.ME_TPL_ENABLE = orig_det, orig_cv2, orig_tpl
            mm._match_me_template = orig_mtpl
            mm._make_me_template = orig_mktpl
            mm._detect_me_relaxed = orig_rx
            mm._detect_me_color_relaxed = orig_crx
            mm._detect_me_global_relaxed = orig_grx
            if stubbed:
                sys.modules.pop("numpy", None)
                sys.modules.pop("app.minimap", None)

    def test_main_window_minimap_wires_bg_yellow_mask_and_map_switch_reset(self):
        with open(os.path.join(ROOT, "app", "main_window_minimap.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("bg_yellow_mask=_bg_ymask", src)
        self.assertIn("def _load_static_minimap_yellow_mask", src)
        self.assertIn("def _slice_bg_yellow_mask", src)
        self.assertIn("self._minimap_tracker.reset()", src)


if __name__ == "__main__":
    unittest.main()

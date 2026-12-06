"""Click-through warm amber overlay & multi-monitor ultra-low screen dimmer overlays."""

from __future__ import annotations

from PyQt6.QtCore import QRect, Qt
from PyQt6.QtGui import QColor, QGuiApplication, QPainter, QScreen
from PyQt6.QtWidgets import QWidget

from ..core.win32_api import set_exclude_from_capture, set_overlay_window_flags


class BlueLightFilterOverlay(QWidget):
    """Full virtual-desktop translucent amber tint overlay for Yellow (No-Blue) Eye-Care Mode."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._enabled = False
        self._exclude_capture = False
        self._tint = QColor(255, 176, 44, 68)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        app = QGuiApplication.instance()
        if app is not None:
            for sig_name in ("screenAdded", "screenRemoved", "primaryScreenChanged"):
                sig = getattr(app, sig_name, None)
                if sig is not None:
                    sig.connect(self.sync_geometry)

    @property
    def is_filter_enabled(self) -> bool:
        return self._enabled

    def _virtual_geometry(self) -> QRect:
        screens = QGuiApplication.screens()
        if not screens:
            return QRect(0, 0, 1920, 1080)
        virt = QRect(screens[0].geometry())
        for scr in screens[1:]:
            virt = virt.united(scr.geometry())
        return virt

    def sync_geometry(self) -> None:
        rect = self._virtual_geometry()
        if self.geometry() != rect:
            self.setGeometry(rect)

    def _apply_native_flags(self) -> None:
        if not QGuiApplication.platformName().lower().startswith("windows"):
            return
        try:
            hwnd = int(self.winId())
        except Exception:
            return
        if hwnd:
            set_overlay_window_flags(hwnd, click_through=True, no_activate=True, app_window=False)
            set_exclude_from_capture(hwnd, self._exclude_capture)

    def set_exclude_capture(self, exclude: bool) -> None:
        self._exclude_capture = bool(exclude)
        if self.isVisible():
            self._apply_native_flags()

    def set_enabled(self, enabled: bool) -> None:
        want = bool(enabled)
        self._enabled = want
        if want:
            self.sync_geometry()
            self.show()
            self._apply_native_flags()
            self.raise_()
            self.update()
        else:
            self.hide()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._apply_native_flags()

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        if not self._enabled:
            return
        p = QPainter(self)
        p.fillRect(self.rect(), self._tint)
        p.end()


class _SingleScreenDimmer(QWidget):
    """Click-through translucent black dimmer overlay bound to a single QScreen."""

    def __init__(self, screen: QScreen) -> None:
        super().__init__(None)
        self._screen = screen
        self._alpha = 0
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        screen.geometryChanged.connect(self._sync_screen_geo)
        self._sync_screen_geo()

    def _sync_screen_geo(self) -> None:
        try:
            geo = self._screen.geometry()
        except RuntimeError:
            return
        if self.geometry() != geo:
            self.setGeometry(geo)

    def _apply_native_flags(self) -> None:
        if not QGuiApplication.platformName().lower().startswith("windows"):
            return
        try:
            hwnd = int(self.winId())
        except Exception:
            return
        if hwnd:
            set_overlay_window_flags(hwnd, click_through=True, no_activate=True, app_window=False)
            # Always exclude dimmer veil from screenshots/OBS so captured images remain bright!
            set_exclude_from_capture(hwnd, True)

    def set_dim_alpha(self, alpha: int) -> None:
        clamped = max(0, min(236, int(alpha)))
        if clamped <= 0:
            self._alpha = 0
            if self.isVisible():
                self.hide()
            return
        changed = clamped != self._alpha
        self._alpha = clamped
        self._sync_screen_geo()
        if not self.isVisible():
            self.show()
            self._apply_native_flags()
            self.raise_()
        elif changed:
            self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._apply_native_flags()

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        if self._alpha <= 0:
            return
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, self._alpha))
        p.end()


class ScreenDimmerManager:
    """Hybrid multi-monitor brightness controller: DDC/WMI hardware + ultra-low per-screen software dimming.

    - On DDC-capable monitors:
      - 30%..100% maps to 0%..100% hardware backlight (0% overlay alpha).
      - 0%..29% holds hardware backlight at 0% AND applies ultra-low sub-backlight dimming up to alpha=218 (~85.5%).
    - On non-DDC monitors (e.g. external DVI/HDMI displays without DDC/CI):
      - 0%..100% smoothly dims via software overlay from alpha=234 (~92% dark at 0%) down to alpha=0 (at 100%).
    """

    def __init__(self) -> None:
        self._level: int = 100
        self._ddc_monitors: list[dict] = []
        self._overlays: dict[str, _SingleScreenDimmer] = {}
        app = QGuiApplication.instance()
        if app is not None:
            for sig_name in ("screenAdded", "screenRemoved", "primaryScreenChanged"):
                sig = getattr(app, sig_name, None)
                if sig is not None:
                    sig.connect(self._rebuild_screens)

    @property
    def level(self) -> int:
        return self._level

    @staticmethod
    def hardware_level_for_ui(ui_level: int) -> int:
        """Map unified 0..100 UI brightness (where 0..30 is ultra-low sub-backlight) to 0..100 hardware DDC."""
        lvl = max(0, min(100, int(ui_level)))
        if lvl <= 30:
            return 0
        return int(round((lvl - 30) * 100.0 / 70.0))

    @staticmethod
    def ui_level_from_hardware(hw_level: int) -> int:
        """Convert initial 0..100 hardware brightness read from monitor into unified 30..100 UI scale."""
        if hw_level < 0:
            return 100
        clamped = max(0, min(100, int(hw_level)))
        return int(round(30 + clamped * 0.70))

    def set_monitor_capabilities(self, monitors: list[dict]) -> None:
        self._ddc_monitors = list(monitors or [])
        self._apply_overlays()

    def _screen_supports_ddc(self, scr: QScreen, idx: int) -> bool:
        if not self._ddc_monitors:
            return False
        sg = scr.geometry()
        dpr = max(1.0, float(scr.devicePixelRatio()))
        # Match against physical or logical rect in EnumDisplayMonitors
        best_dist = 10**12
        best_ddc = False
        pw = int(round(sg.width() * dpr))
        ph = int(round(sg.height() * dpr))
        for m in self._ddc_monitors:
            ml = int(m.get("left", 0))
            mt = int(m.get("top", 0))
            mw = int(m.get("right", 0)) - ml
            mh = int(m.get("bottom", 0)) - mt
            d_phys = abs(ml - sg.x()) + abs(mt - sg.y()) + abs(mw - pw) + abs(mh - ph)
            d_log = abs(ml - sg.x()) + abs(mt - sg.y()) + abs(mw - sg.width()) + abs(mh - sg.height())
            d = min(d_phys, d_log)
            if d < best_dist:
                best_dist = d
                best_ddc = bool(m.get("ddc", False))
        if best_dist < 900:
            return best_ddc
        if 0 <= idx < len(self._ddc_monitors):
            return bool(self._ddc_monitors[idx].get("ddc", False))
        return False

    def _rebuild_screens(self, *_args: object) -> None:
        screens = QGuiApplication.screens()
        live_keys = {f"{i}:{s.name()}" for i, s in enumerate(screens)}
        for k in list(self._overlays.keys()):
            if k not in live_keys:
                ov = self._overlays.pop(k)
                ov.hide()
                ov.close()
        self._apply_overlays()

    def _apply_overlays(self) -> None:
        screens = QGuiApplication.screens()
        lvl = self._level
        for i, scr in enumerate(screens):
            key = f"{i}:{scr.name()}"
            ov = self._overlays.get(key)
            if ov is None:
                ov = _SingleScreenDimmer(scr)
                self._overlays[key] = ov
            has_ddc = self._screen_supports_ddc(scr, i)
            if lvl >= 100:
                alpha = 0
            elif has_ddc:
                if lvl >= 30:
                    alpha = 0
                else:
                    u = (30.0 - float(lvl)) / 30.0
                    alpha = int(round(218.0 * (u ** 0.88)))
            else:
                u = (100.0 - float(lvl)) / 100.0
                alpha = int(round(234.0 * (u ** 0.92)))
            ov.set_dim_alpha(alpha)

    def set_level(self, ui_level: int) -> int:
        """Apply unified 0..100 brightness across all screens immediately and return target 0..100 hardware DDC level."""
        self._level = max(0, min(100, int(ui_level)))
        self._apply_overlays()
        return self.hardware_level_for_ui(self._level)

    def close(self) -> None:
        for ov in list(self._overlays.values()):
            try:
                ov.hide()
                ov.close()
            except Exception:
                pass
        self._overlays.clear()

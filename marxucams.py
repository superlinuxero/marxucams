#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MarxuCams (Qt6 + GStreamer) — visor RTSP embebido.

Modo pantalla completa: solo el vídeo ocupa toda la pantalla (simple o grid).
Ciclo play/stop/play seguro, con reconexión automática si la cámara cae.
Navegación con flechas también en fullscreen (modo simple).

Requisitos Arch / Debian / Ubuntu:
  vea README.md / README.txt para comandos de instalación

Uso:
  python3 marxucams.py                      (arranca como la última vez si había algo reproduciéndose)
  python3 marxucams.py --grid               (vista grid)
  python3 marxucams.py --grid --fullscreen  (videowall: grid a pantalla completa)
  python3 marxucams.py -c 2 -f              (cámara nº 2 a pantalla completa)
  python3 marxucams.py -c "Garaje"          (por nombre, exacto o parcial)
  python3 marxucams.py --transport udp      (fuerza el transporte RTSP)
  python3 marxucams.py --aspect 4:3         (fuerza la proporción de imagen: auto, 16:9 o 4:3)

Configuración:
  - Por defecto: ~/.config/MarxuCams/cameras.json (respeta XDG_CONFIG_HOME)
  - Modo portable / personalizado: variable MARXUCAMS_CONFIG_DIR=/ruta
  - Cada cámara admite "url_grid" (sub-stream de baja resolución solo para el grid)
    y "aspect" ("auto", "16:9", "4:3" o cualquier "N:M"); si falta, manda el global.
  - Último estado (vista, transporte, aspecto, cámara) en settings.json, en la misma carpeta.
"""

import argparse
import json
import math
import os
import re
import signal
import sys
import threading
import time
from enum import Enum

import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst

# GstRtsp es opcional: permite fijar el transporte con el enum correcto
try:
    gi.require_version("GstRtsp", "1.0")
    from gi.repository import GstRtsp
except (ValueError, ImportError):
    GstRtsp = None

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QListWidget, QListWidgetItem,
    QLabel, QPushButton, QVBoxLayout, QHBoxLayout, QComboBox,
    QDialog, QDialogButtonBox, QMessageBox, QTableWidget,
    QTableWidgetItem, QHeaderView, QAbstractItemView, QFrame,
    QGridLayout,
)
from PySide6.QtCore import Qt, Signal, QTimer, QEvent, QRectF
from PySide6.QtGui import (
    QImage, QPainter, QColor, QKeySequence, QShortcut, QPen, QCursor,
    QTextOption,
)

# ---------------------------------------------------------------------------
# Constantes y rutas
# ---------------------------------------------------------------------------
_XDG = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
CONFIG_DIR = os.environ.get("MARXUCAMS_CONFIG_DIR") or os.path.join(_XDG, "MarxuCams")
CONFIG_PATH = os.path.join(CONFIG_DIR, "cameras.json")
SETTINGS_PATH = os.path.join(CONFIG_DIR, "settings.json")

MAX_CAMS = 12
DEFAULT_CAMS = [{"name": "Cámara 1", "url": "rtsp://192.168.20.8:554/stream1"}]

# Ancho al que GStreamer reduce cada cámara en la vista grid (ahorra mucha CPU).
# Súbelo (p. ej. 960) si quieres más calidad en fullscreen y tu CPU lo aguanta.
GRID_SCALE_WIDTH = 640

# Segundos sin mover el ratón para ocultar el cursor en pantalla completa
CURSOR_HIDE_S = 3.0


class ViewMode(Enum):
    SINGLE = 0
    GRID = 1


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def mask_url(text):
    """Oculta la contraseña de URLs tipo rtsp://usuario:clave@host/..."""
    return re.sub(r"(://[^/:@\s]+):[^@/\s]*@", r"\1:****@", str(text))


def grid_dims(n):
    """Devuelve (columnas, filas) para n cámaras, lo más cuadrado posible."""
    if n <= 0:
        return 1, 1
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    return cols, rows


def parse_aspect(spec):
    """'16:9' -> 1.777...; 'auto', vacío o inválido -> None (proporción propia del stream)."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)\s*", str(spec or ""))
    if m:
        w, h = float(m.group(1)), float(m.group(2))
        if w > 0 and h > 0:
            return w / h
    return None


# ---------------------------------------------------------------------------
# Configuración (JSON)
# ---------------------------------------------------------------------------
def _parse_cameras(data):
    cams = []
    for e in data:
        if len(cams) >= MAX_CAMS:
            break
        if not isinstance(e, dict):
            continue
        url = str(e.get("url", "")).strip()
        if url:
            cam = {"name": str(e.get("name", "Cámara")) or "Cámara", "url": url}
            url_grid = str(e.get("url_grid", "") or "").strip()
            if url_grid:
                cam["url_grid"] = url_grid
            aspect = str(e.get("aspect", "") or "").strip()
            if aspect.lower() == "auto":
                cam["aspect"] = "auto"
            elif parse_aspect(aspect) is not None:
                cam["aspect"] = aspect
            cams.append(cam)
    return cams


def load_config():
    if not os.path.exists(CONFIG_PATH):
        return list(DEFAULT_CAMS)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return _parse_cameras(data) or list(DEFAULT_CAMS)
    except Exception as ex:
        print("Error leyendo config:", ex)
        return list(DEFAULT_CAMS)


def _write_json_private(path, data):
    """Escritura atómica y con permisos 0600 (las URLs pueden llevar claves)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def save_config(cams):
    _write_json_private(CONFIG_PATH, cams)


def load_settings():
    """Último estado de la aplicación (vista, transporte, cámara). Nunca falla."""
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(data):
    try:
        _write_json_private(SETTINGS_PATH, data)
    except OSError as ex:
        print("No se pudo guardar settings:", ex)

# ---------------------------------------------------------------------------
# Widget que pinta los frames (mantiene aspecto, centrado)
# ---------------------------------------------------------------------------
class VideoWidget(QWidget):
    """Recibe frames desde hilos de GStreamer con push_frame().

    Solo se conserva el último frame: si la GUI va más lenta que el stream,
    los intermedios se descartan en vez de acumularse en la cola de eventos.

    Puede mostrar un texto de estado encima (set_overlay), p. ej. "Conectando…"
    o "Sin señal"; se borra solo cuando llega el siguiente frame.
    """
    _frame_signal = Signal()

    def __init__(self, smooth=True):
        super().__init__()
        self._img = None
        self._latest = None
        self._scheduled = False
        self._lock = threading.Lock()
        self._smooth = smooth
        self._overlay = ""
        self._overlay_error = False
        self._aspect = None        # None = la propia del frame; si no, proporción forzada
        self.setMinimumSize(320, 180)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self._frame_signal.connect(self._on_frame, Qt.QueuedConnection)

    # Llamado desde el hilo de streaming de GStreamer
    def push_frame(self, img):
        with self._lock:
            self._latest = img
            if self._scheduled:
                return
            self._scheduled = True
        self._frame_signal.emit()

    def _on_frame(self):
        with self._lock:
            self._img = self._latest
            self._latest = None
            self._scheduled = False
        if self._overlay:           # llegó vídeo: la cámara está viva
            self._overlay = ""
            self._overlay_error = False
        self.update()

    def set_aspect(self, spec):
        """Fuerza la proporción con la que se DIBUJA la imagen ('16:9', '4:3', 'auto').

        Útil porque muchas cámaras no declaran su proporción real (píxeles no
        cuadrados, resoluciones que no corresponden con la imagen): la imagen se
        estira/encoge al formato indicado, con barras si el widget es de otra forma.
        """
        self._aspect = parse_aspect(spec)
        self.update()

    def set_overlay(self, text, error=False):
        self._overlay = text or ""
        self._overlay_error = bool(error) and bool(text)
        self.update()

    def clear(self):
        with self._lock:
            self._img = None
            self._latest = None
        self._overlay = ""
        self._overlay_error = False
        self.update()

    def paintEvent(self, ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(20, 20, 22))
        img = self._img
        if img is not None and not img.isNull():
            mode = Qt.SmoothTransformation if self._smooth else Qt.FastTransformation
            W, H = self.width(), self.height()
            ar = self._aspect or (img.width() / max(1, img.height()))
            if W / max(1, H) > ar:
                w, h = int(H * ar), H
            else:
                w, h = W, int(W / ar)
            w, h = max(1, w), max(1, h)
            scaled = img.scaled(w, h, Qt.IgnoreAspectRatio, mode)
            p.drawImage((W - w) // 2, (H - h) // 2, scaled)
        if self._overlay:
            self._paint_overlay(p)

    def _paint_overlay(self, p):
        r = self.rect()
        if self._img is not None:               # último frame congelado, atenuado
            p.fillRect(r, QColor(0, 0, 0, 150))
        if self._overlay_error:                 # borde rojo
            p.setPen(QPen(QColor(220, 60, 60), 3))
            p.setBrush(Qt.NoBrush)
            p.drawRect(r.adjusted(1, 1, -2, -2))
        f = p.font()
        f.setPixelSize(max(11, min(22, self.height() // 10)))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor(255, 190, 190) if self._overlay_error else QColor(235, 235, 235))
        p.drawText(QRectF(r.adjusted(8, 8, -8, -8)), self._overlay,
                   QTextOption(Qt.AlignCenter))


# Tamaño base de tarjeta en modo grid (16:9)
GRID_BASE_WIDTH = 160
GRID_BASE_HEIGHT = 90


def build_card(vw, name, font_px, margin, on_click=None):
    """Tarjeta (marco + vídeo + nombre) para el grid. Reutiliza el VideoWidget.
    Si se pasa on_click (callable sin argumentos), la tarjeta entera es clicable."""
    card = QFrame()
    card.setObjectName("card")
    card.setFrameShape(QFrame.StyledPanel)
    # Selector por id: el estilo no se hereda a los hijos (QLabel / VideoWidget)
    card.setStyleSheet("#card { background: #1a1a1e; border: 1px solid #3a3a40; }")
    lay = QVBoxLayout(card)
    lay.setContentsMargins(margin, margin, margin, margin)
    lay.setSpacing(2)
    # Solo tamaño MÍNIMO: un máximo impediría que el grid llene la pantalla completa
    vw.setMinimumSize(GRID_BASE_WIDTH, GRID_BASE_HEIGHT)
    lay.addWidget(vw, 1)
    lbl = QLabel(name)
    lbl.setAlignment(Qt.AlignCenter)
    lbl.setStyleSheet("color: white; font-size: %dpx; padding: 2px;" % font_px)
    lay.addWidget(lbl)

    if on_click:
        card.setCursor(Qt.PointingHandCursor)

        def _mouse_press(ev):
            if ev.button() == Qt.LeftButton:
                on_click()
        # Los hijos reciben el clic antes que la tarjeta: se lo ponemos a los tres
        for w in (card, lbl, vw):
            w.mousePressEvent = _mouse_press

    return card


# ---------------------------------------------------------------------------
# Reproductor GStreamer -> frames a VideoWidget
# ---------------------------------------------------------------------------
class GstPlayer:
    RETRY_DELAYS_MS = (2000, 5000, 10000, 30000)
    STALL_FIRST_FRAME_S = 20.0   # sin NINGÚN frame desde que se conectó
    STALL_RUNNING_S = 8.0        # sin frames tras haber reproducido bien

    def __init__(self, video_widget, on_error=None, on_status=None,
                 scale_width=None, protocol="tcp"):
        self.video = video_widget
        self.on_error = on_error
        self.on_status = on_status
        self.scale_width = scale_width
        self.protocol = protocol
        self.pipeline = None
        self._uri = None
        self._gen = 0      # invalida reconexiones pendientes al parar/cambiar
        self._retry = 0
        self._ov = ("", False)          # último overlay (texto, es_error)
        self._started_at = 0.0
        self._last_frame = 0.0
        self._got_frame = False
        # Watchdog: detecta streams congelados que no generan error ni EOS
        self._watchdog = QTimer()
        self._watchdog.setInterval(2000)
        self._watchdog.timeout.connect(self._check_stall)

    # ------------------------------------------------------------------
    def is_active(self):
        return self._uri is not None

    def play(self, uri):
        self.stop()
        self._uri = uri
        self._retry = 0
        try:
            self._start()
        except Exception:
            self._uri = None
            self._set_overlay("Error al iniciar", True)
            raise
        self._watchdog.start()

    def _start(self):
        self._teardown()
        self._started_at = time.monotonic()
        self._got_frame = False
        self._set_overlay("Conectando…")
        p = Gst.ElementFactory.make("playbin", None)
        if not p:
            raise RuntimeError("No se pudo crear playbin")
        p.set_property("uri", self._uri)
        p.set_property("buffer-duration", 300 * Gst.MSECOND)

        # Solo vídeo: no decodificamos audio ni subtítulos (GST_PLAY_FLAG_VIDEO)
        try:
            p.set_property("flags", 0x1)
        except Exception:
            # Alternativa: audio a fakesink
            fake_audio = Gst.ElementFactory.make("fakesink", "audiosink")
            if fake_audio:
                fake_audio.set_property("sync", False)
                p.set_property("audio-sink", fake_audio)

        # Video -> (escalado opcional) -> appsink en BGRx.
        # Con scale_width solo se fija el ANCHO: GStreamer calcula el alto
        # manteniendo la proporción real de la cámara (sin estirar 4:3 a 16:9).
        if self.scale_width:
            scale = "videoscale ! video/x-raw,width=%d ! " % int(self.scale_width)
        else:
            scale = ""
        desc = (scale + "videoconvert ! video/x-raw,format=BGRx "
                "! appsink name=as emit-signals=true sync=false "
                "max-buffers=1 drop=true")
        try:
            vbin = Gst.parse_bin_from_description(desc, True)
        except Exception as ex:
            raise RuntimeError("No se pudo crear el sink de video: %s" % ex)

        appsink = vbin.get_by_name("as")
        appsink.connect("new-sample", self._on_new_sample)
        p.set_property("video-sink", vbin)

        p.connect("source-setup", self._on_source_setup)

        bus = p.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_error)
        bus.connect("message::eos", self._on_eos)
        bus.connect("message::state-changed", self._on_state_changed)

        self.pipeline = p
        ret = p.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self._teardown()
            raise RuntimeError("GStreamer no pudo iniciar el pipeline")

    # ------------------------------------------------------------------
    def _on_source_setup(self, playbin, source):
        factory = source.get_factory()
        if not factory or factory.get_name() != "rtspsrc":
            return
        try:
            if GstRtsp is not None:
                lt = GstRtsp.RTSPLowerTrans
                source.set_property(
                    "protocols", lt.TCP if self.protocol == "tcp" else lt.UDP)
            else:
                source.set_property("protocols", self.protocol)
        except Exception as ex:
            print("No se pudo fijar el transporte RTSP:", ex)
        for prop, val in (("latency", 150),
                          ("drop-on-latency", True),
                          ("do-retransmission", False),
                          ("tcp-timeout", 5000000)):   # µs: acota bloqueos
            try:
                source.set_property(prop, val)
            except Exception as ex:
                print("No se pudo configurar rtspsrc.%s: %s" % (prop, ex))

    # ------------------------------------------------------------------
    def _on_new_sample(self, sink):
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        # Marca de vida para el watchdog (hilo de streaming)
        self._last_frame = time.monotonic()
        self._got_frame = True
        buf = sample.get_buffer()
        caps = sample.get_caps()
        if not buf or not caps:
            return Gst.FlowReturn.OK
        st = caps.get_structure(0)
        w = st.get_value("width")
        h = st.get_value("height")
        ok, mi = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            if mi.size < w * h * 4:
                return Gst.FlowReturn.OK
            img = QImage(mi.data, w, h, w * 4, QImage.Format_RGB32).copy()
        finally:
            buf.unmap(mi)
        video = self.video
        if video is not None:
            try:
                video.push_frame(img)
            except RuntimeError:
                # El widget C++ ya fue destruido (carrera al cerrar/cambiar)
                pass
        return Gst.FlowReturn.OK

    # ------------------------------------------------------------------
    def _check_stall(self):
        """Cada 2 s: si no llegan frames, forzar reconexión."""
        if not self._uri or self.pipeline is None:
            return
        if self._got_frame:
            self._retry = 0                 # reproduce bien: reinicia el backoff
            self._ov = ("", False)
            limit, ref = self.STALL_RUNNING_S, self._last_frame
        else:
            limit, ref = self.STALL_FIRST_FRAME_S, self._started_at
        if time.monotonic() - ref > limit:
            print("Sin frames desde hace %d s: reconectando" % limit)
            if self.on_error:
                self.on_error("Sin señal: reconectando")
            self._schedule_reconnect("Sin señal")

    def _on_error(self, bus, msg):
        if self.pipeline is None:
            return
        err, dbg = msg.parse_error()
        txt = "Error GStreamer: %s" % mask_url(err.message)
        print(txt, mask_url(dbg or ""))
        if self.on_error:
            self.on_error(txt)
        self._schedule_reconnect("Error de conexión")

    def _on_eos(self, bus, msg):
        if self.pipeline is None:
            return
        print("Fin del stream")
        if self.on_status:
            self.on_status("Fin de stream")
        self._schedule_reconnect("Fin de stream")

    def _on_state_changed(self, bus, msg):
        if self.pipeline is None or msg.src != self.pipeline:
            return
        old, new, pending = msg.parse_state_changed()
        if new == Gst.State.PLAYING and self.on_status:
            self.on_status("Reproduciendo")

    # ------------------------------------------------------------------
    def _schedule_reconnect(self, reason="Error"):
        if not self._uri:
            return
        self._teardown()
        delay = self.RETRY_DELAYS_MS[min(self._retry, len(self.RETRY_DELAYS_MS) - 1)]
        self._retry += 1
        gen = self._gen
        self._set_overlay("%s\nReconectando en %d s…" % (reason, delay // 1000), True)
        if self.on_status:
            self.on_status("%s. Reconectando en %d s ..." % (reason, delay // 1000))
        QTimer.singleShot(delay, lambda: self._reconnect(gen))

    def _reconnect(self, gen):
        if gen != self._gen or not self._uri:
            return   # se paró o se cambió de cámara mientras esperábamos
        try:
            self._start()
        except Exception as ex:
            if self.on_error:
                self.on_error(mask_url(ex))
            self._schedule_reconnect("Error")

    # ------------------------------------------------------------------
    def _set_overlay(self, text, error=False):
        self._ov = (text, error)
        self._apply_overlay()

    def _apply_overlay(self):
        if self.video is None:
            return
        try:
            self.video.set_overlay(*self._ov)
        except RuntimeError:
            pass

    def set_video_widget(self, new_widget):
        self.video = new_widget
        self._apply_overlay()     # el estado (p. ej. "Reconectando") sigue visible

    def _teardown(self):
        p, self.pipeline = self.pipeline, None
        if p is None:
            return
        try:
            p.get_bus().remove_signal_watch()
        except Exception:
            pass
        try:
            p.set_state(Gst.State.NULL)
        except Exception:
            pass

    def stop(self):
        self._gen += 1
        self._uri = None
        self._watchdog.stop()
        self._teardown()
        self._ov = ("", False)
        if self.video is not None:
            try:
                self.video.clear()
            except RuntimeError:
                pass


# ---------------------------------------------------------------------------
# N pipelines simultáneos para la vista grid
# ---------------------------------------------------------------------------
class MultiGstPlayer:
    """Gestiona N pipelines GStreamer simultáneos."""

    def __init__(self, max_grids=MAX_CAMS):
        self.max_grids = max_grids
        self.players = []  # lista de (GstPlayer, VideoWidget, cam_dict)

    def start_grid(self, cameras, protocol="tcp", aspect="auto"):
        self.stop_all()
        for cam in cameras[: self.max_grids]:
            vw = VideoWidget(smooth=False)
            vw.set_aspect(cam.get("aspect") or aspect)
            name = cam.get("name", "")
            # Sub-stream (ligero) si está configurado; si no, el principal reducido
            sub = cam.get("url_grid")
            player = GstPlayer(
                vw,
                on_error=lambda txt, n=name: print("[%s] %s" % (n, txt)),
                scale_width=None if sub else GRID_SCALE_WIDTH,
                protocol=protocol,
            )
            try:
                player.play(sub or cam["url"])
            except Exception as ex:
                print("No se pudo iniciar %s: %s" % (name, mask_url(ex)))
            self.players.append((player, vw, cam))

    def apply_aspect(self, aspect):
        """Reaplica la proporción global (la de cada cámara, si la tiene, manda)."""
        for _, vw, cam in self.players:
            vw.set_aspect(cam.get("aspect") or aspect)

    def stop_all(self):
        for player, _, _ in self.players:
            player.stop()
        self.players = []

    def get_video_widgets(self):
        """Lista de (VideoWidget, nombre) para pintar el grid."""
        return [(vw, cam["name"]) for _, vw, cam in self.players]


# ---------------------------------------------------------------------------
# Ventana de pantalla completa (solo video, sin bordes)
# ---------------------------------------------------------------------------
class FullscreenWindow(QMainWindow):
    """Ventana a pantalla completa que muestra SOLO el video.
    Captura el teclado con un filtro de eventos global, así funciona aunque
    el foco esté en el widget de video. En modo grid reutiliza los
    VideoWidget (y pipelines) de la ventana principal: no abre conexiones
    nuevas a las cámaras."""

    aboutToClose = Signal()

    def __init__(self, main, grid_mode=False):
        super().__init__()
        self._main = main
        self.grid_mode = grid_mode
        self._grid_widgets = []
        self._closed = False
        # Sin esto la ventana (hija de MainWindow) quedaría viva tras cerrarse
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint
                            | Qt.WindowStaysOnTopHint)
        self.setFocusPolicy(Qt.StrongFocus)

        if grid_mode:
            self.grid_container = QWidget()
            self.grid_container.setStyleSheet("background: #141416;")
            self.grid_container.mouseDoubleClickEvent = (
                lambda e: self._main.on_fullscreen_double_click())
            self.grid_layout = QGridLayout(self.grid_container)
            self.grid_layout.setContentsMargins(0, 0, 0, 0)
            self.grid_layout.setSpacing(4)
            self.setCentralWidget(self.grid_container)
            self.video_widget = None
        else:
            self.video_widget = VideoWidget()
            self.video_widget.setFocusPolicy(Qt.NoFocus)
            # Clic simple: volver al grid (solo si venimos de él); doble clic: salir
            self.video_widget.mousePressEvent = (
                lambda e: self._main.on_fullscreen_click()
                if e.button() == Qt.LeftButton else None)
            self.video_widget.mouseDoubleClickEvent = (
                lambda e: self._main.on_fullscreen_double_click())
            self.setCentralWidget(self.video_widget)

        # Etiqueta flotante con el nombre de la cámara
        self.info = QLabel("", self)
        self.info.setStyleSheet(
            "background: rgba(0,0,0,180); color: white;"
            "padding: 10px 18px; border-radius: 10px;"
            "font-size: 20px; font-weight: bold;"
        )
        self.info.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.info.hide()

        self._info_timer = QTimer(self)
        self._info_timer.setSingleShot(True)
        self._info_timer.timeout.connect(self.info.hide)

        # Filtro global de eventos de teclado
        self._app = QApplication.instance()
        self._app.installEventFilter(self)

        # Cursor: se oculta tras CURSOR_HIDE_S segundos quieto y reaparece al moverlo
        self._cursor_hidden = False
        self._last_pos = QCursor.pos()
        self._last_move = time.monotonic()
        self._cursor_timer = QTimer(self)
        self._cursor_timer.setInterval(250)
        self._cursor_timer.timeout.connect(self._poll_cursor)
        self._cursor_timer.start()

    def _poll_cursor(self):
        pos = QCursor.pos()
        now = time.monotonic()
        if pos != self._last_pos:
            self._last_pos = pos
            self._last_move = now
            self._show_cursor()
        elif now - self._last_move >= CURSOR_HIDE_S:
            self._hide_cursor()

    def _hide_cursor(self):
        if not self._cursor_hidden:
            QApplication.setOverrideCursor(Qt.BlankCursor)
            self._cursor_hidden = True

    def _show_cursor(self):
        if self._cursor_hidden:
            QApplication.restoreOverrideCursor()
            self._cursor_hidden = False

    # ------------------------------------------------------------------
    def eventFilter(self, obj, event):
        et = event.type()
        if et == QEvent.ShortcutOverride:
            if event.key() in (Qt.Key_Escape, Qt.Key_F11,
                               Qt.Key_Left, Qt.Key_Right,
                               Qt.Key_A, Qt.Key_D,
                               Qt.Key_PageUp, Qt.Key_PageDown):
                event.accept()
                return True
            return False

        if et == QEvent.KeyPress:
            key = event.key()
            if key in (Qt.Key_Escape, Qt.Key_F11):
                self._main.on_escape()
                return True
            if key in (Qt.Key_Left, Qt.Key_A, Qt.Key_PageUp):
                self._prev()
                return True
            if key in (Qt.Key_Right, Qt.Key_D, Qt.Key_PageDown):
                self._next()
                return True
        return False

    # Redundancia por si el filtro no llega
    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key_Escape, Qt.Key_F11):
            self._main.on_escape()
        elif key in (Qt.Key_Left, Qt.Key_A, Qt.Key_PageUp):
            self._prev()
        elif key in (Qt.Key_Right, Qt.Key_D, Qt.Key_PageDown):
            self._next()
        else:
            super().keyPressEvent(event)

    # En modo grid no hay "cámara actual": se ignoran las flechas
    def _prev(self):
        if not self.grid_mode:
            self._main.prev_camera()

    def _next(self):
        if not self.grid_mode:
            self._main.next_camera()

    # ------------------------------------------------------------------
    def showEvent(self, event):
        super().showEvent(event)
        self.activateWindow()
        self.raise_()
        self.setFocus(Qt.ActiveWindowFocusReason)
        # No grabKeyboard() en Wayland - causa problemas

    def show_camera_name(self, name):
        self.info.setText(name)
        self.info.adjustSize()
        self.info.move(30, 30)
        self.info.show()
        self.info.raise_()
        self._info_timer.start(2500)

    def populate_grid(self, video_widgets):
        """Llena el grid con lista de (VideoWidget, nombre) llenando la pantalla."""
        if not self.grid_mode:
            return
        n = len(video_widgets)
        cols, rows = grid_dims(n)
        for c in range(cols):
            self.grid_layout.setColumnStretch(c, 1)
        for r in range(rows):
            self.grid_layout.setRowStretch(r, 1)
        self._grid_widgets = []
        for i, (vw, name) in enumerate(video_widgets):
            row, col = divmod(i, cols)
            card = build_card(vw, name, font_px=14, margin=3,
                              on_click=lambda i=i: self._main.on_grid_camera_clicked(i))
            self.grid_layout.addWidget(card, row, col)
            vw.show()
            self._grid_widgets.append(vw)

    def release_grid_widgets(self):
        """Saca los VideoWidget de esta ventana para que no se destruyan con ella."""
        for vw in self._grid_widgets:
            try:
                vw.setParent(None)
            except RuntimeError:
                pass
        self._grid_widgets = []

    def closeEvent(self, event):
        if self._closed:
            event.accept()
            return
        self._closed = True
        self._cursor_timer.stop()
        self._show_cursor()
        self.release_grid_widgets()
        try:
            self._app.removeEventFilter(self)
        except Exception:
            pass
        # Avisar a la ventana principal (restaura vídeo, cursor y ventana)
        self.aboutToClose.emit()
        event.accept()


# ---------------------------------------------------------------------------
# Dialogo de configuracion
# ---------------------------------------------------------------------------
class ConfigDialog(QDialog):
    ASPECT_CHOICES = ["Global", "Auto", "16:9", "4:3"]

    def __init__(self, parent, cameras):
        super().__init__(parent)
        self.setWindowTitle("Configuración de cámaras")
        self.setMinimumWidth(980)
        self.cameras = list(cameras)
        self.result_cameras = None

        layout = QVBoxLayout(self)

        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(
            ["Nombre", "URL RTSP (principal)", "URL grid (opcional)", "Aspecto"])
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.AllEditTriggers)
        layout.addWidget(self.table)

        hint = QLabel("URL grid: sub-stream de baja resolución que se usa solo en la "
                      "vista grid (menos CPU y red). Si se deja vacía, el grid usa la "
                      "URL principal reducida de tamaño.\n"
                      "Aspecto: proporción con la que se dibuja la imagen de esa cámara. "
                      "«Global» usa el selector de la ventana principal; «Auto» respeta "
                      "la que declara el stream.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray;")
        layout.addWidget(hint)

        h = QHBoxLayout()
        b_add = QPushButton("Añadir cámara")
        b_add.clicked.connect(self.on_add)
        b_del = QPushButton("Eliminar seleccionada")
        b_del.clicked.connect(self.on_del)
        lbl = QLabel("Máximo %d cámaras" % MAX_CAMS)
        lbl.setAlignment(Qt.AlignRight)
        h.addWidget(b_add)
        h.addWidget(b_del)
        h.addStretch()
        h.addWidget(lbl)
        layout.addLayout(h)

        for c in self.cameras:
            self.add_row(c["name"], c["url"], c.get("url_grid", ""), c.get("aspect", ""))

        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def add_row(self, name="", url="", url_grid="", aspect=""):
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(name))
        self.table.setItem(row, 1, QTableWidgetItem(url))
        self.table.setItem(row, 2, QTableWidgetItem(url_grid))
        combo = QComboBox()
        combo.addItems(self.ASPECT_CHOICES)
        if aspect:
            idx = combo.findText(aspect, Qt.MatchFixedString)   # sin distinguir mayúsculas
            if idx < 0:
                combo.addItem(aspect)                           # p. ej. "16:10" puesto a mano
                idx = combo.count() - 1
            combo.setCurrentIndex(idx)
        self.table.setCellWidget(row, 3, combo)

    def on_add(self):
        if self.table.rowCount() >= MAX_CAMS:
            QMessageBox.warning(self, "Aviso", "Máximo %d cámaras." % MAX_CAMS)
            return
        n = self.table.rowCount() + 1
        self.add_row("Cámara %d" % n)

    def on_del(self):
        row = self.table.currentRow()
        if row >= 0:
            self.table.removeRow(row)

    def _cell(self, row, col):
        item = self.table.item(row, col)
        return item.text().strip() if item else ""

    def _aspect(self, row):
        combo = self.table.cellWidget(row, 3)
        text = combo.currentText() if combo else "Global"
        return "" if text == "Global" else text.lower() if text == "Auto" else text

    def get_cameras(self):
        cams, bad = [], []
        for row in range(self.table.rowCount()):
            name = self._cell(row, 0) or ("Cámara %d" % (row + 1))
            url = self._cell(row, 1)
            url_grid = self._cell(row, 2)
            aspect = self._aspect(row)
            if not url:
                bad.append(name)
            else:
                cam = {"name": name, "url": url}
                if url_grid:
                    cam["url_grid"] = url_grid
                if aspect:
                    cam["aspect"] = aspect
                cams.append(cam)
        if bad:
            QMessageBox.warning(self, "Falta URL",
                                "Falta la URL principal en: " + ", ".join(bad))
            return None
        if not cams:
            QMessageBox.warning(self, "Sin cámaras", "Añade al menos una cámara.")
            return None
        return cams[:MAX_CAMS]

    def accept(self):
        # Validar ANTES de cerrar: si falla, el diálogo sigue abierto con los cambios
        cams = self.get_cameras()
        if cams is None:
            return
        self.result_cameras = cams
        super().accept()


# ---------------------------------------------------------------------------
# Ventana principal
# ---------------------------------------------------------------------------
class MainWindow(QMainWindow):
    TITLE = "MarxuCams - Visor RTSP (Qt + GStreamer)"

    def __init__(self, cameras, settings=None):
        super().__init__()
        self.setWindowTitle(self.TITLE)
        self.resize(1100, 680)
        self.cameras = cameras
        self.settings = settings or {}
        self.is_fullscreen = False
        self.current_cam = None
        self.current_index = -1
        self.fullscreen_window = None
        self.view_mode = ViewMode.SINGLE
        self._closing = False
        self._transitioning = False   # grid fullscreen <-> cámara fullscreen
        self._return_to_grid = False  # cámara fullscreen abierta desde el grid fullscreen
        self._last_transition = 0.0   # para ignorar el 2º clic de un doble clic
        self.multi_player = MultiGstPlayer(max_grids=MAX_CAMS)

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(6, 6, 6, 6)
        main_layout.setSpacing(6)

        # Sidebar
        side = QVBoxLayout()
        self.count_label = QLabel("<b>Cámaras (%d/%d)</b>" % (len(self.cameras), MAX_CAMS))
        side.addWidget(self.count_label)

        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.itemDoubleClicked.connect(self.on_item_activated)
        self.list.currentRowChanged.connect(self.on_current_row_changed)
        side.addWidget(self.list)

        # Transporte RTSP (se aplica al iniciar cada cámara / el grid)
        tr = QHBoxLayout()
        tr.addWidget(QLabel("Transporte:"))
        self.combo_proto = QComboBox()
        self.combo_proto.addItems(["TCP", "UDP"])
        if self.settings.get("proto") in ("TCP", "UDP"):
            self.combo_proto.setCurrentText(self.settings["proto"])
        tr.addWidget(self.combo_proto)
        # Proporción con la que se dibuja la imagen (cada cámara puede sobreescribirla)
        tr.addWidget(QLabel("Aspecto:"))
        self.combo_aspect = QComboBox()
        self.combo_aspect.addItems(["Auto", "16:9", "4:3"])
        if self.settings.get("aspect") in ("Auto", "16:9", "4:3"):
            self.combo_aspect.setCurrentText(self.settings["aspect"])
        tr.addWidget(self.combo_aspect)
        tr.addStretch()
        side.addLayout(tr)

        # Botones de navegación
        nav_layout = QHBoxLayout()
        self.btn_prev = QPushButton("< Anterior")
        self.btn_prev.clicked.connect(self.prev_camera)
        self.btn_next = QPushButton("Siguiente >")
        self.btn_next.clicked.connect(self.next_camera)
        nav_layout.addWidget(self.btn_prev)
        nav_layout.addWidget(self.btn_next)
        side.addLayout(nav_layout)

        self.status = QLabel("Listo")
        self.status.setWordWrap(True)
        side.addWidget(self.status)

        btn_bar = QGridLayout()
        btn_bar.setSpacing(4)
        b_conf = QPushButton("Configuración")
        b_conf.clicked.connect(self.on_config)
        b_stop = QPushButton("Detener")
        b_stop.clicked.connect(self.on_stop)
        b_fs = QPushButton("Pantalla completa (F11)")
        b_fs.clicked.connect(self.toggle_fullscreen)
        self.btn_grid = QPushButton("Vista Grid")
        self.btn_grid.setCheckable(True)
        self.btn_grid.toggled.connect(self.on_grid_toggled)
        btn_bar.addWidget(b_conf, 0, 0)
        btn_bar.addWidget(b_stop, 0, 1)
        btn_bar.addWidget(b_fs, 1, 0)
        btn_bar.addWidget(self.btn_grid, 1, 1)
        side.addLayout(btn_bar)

        main_layout.addLayout(side, 0)

        # Zona de video (single)
        self.video = VideoWidget()
        main_layout.addWidget(self.video, 1)

        # Contenedor de grid (oculto inicialmente)
        self.grid_container = QWidget()
        self.grid_layout = QGridLayout(self.grid_container)
        self.grid_layout.setContentsMargins(0, 0, 0, 0)
        self.grid_layout.setSpacing(4)
        self.grid_container.hide()
        main_layout.addWidget(self.grid_container, 1)

        # Reproductor single
        self.player = GstPlayer(self.video, self.on_gst_error, self.set_status)

        # Atajos de teclado (solo activos con esta ventana visible)
        self._shortcuts = []
        self._add_shortcut("F11", self.toggle_fullscreen)
        self._add_shortcut("Escape", self.on_escape)
        self._add_shortcut("Left", self.prev_camera)
        self._add_shortcut("Right", self.next_camera)

        self.rebuild_list()
        self.apply_aspect()
        # Conectar al final: apply_aspect necesita que ya existan todos los widgets
        self.combo_aspect.currentTextChanged.connect(lambda _t: self.apply_aspect())

    def _add_shortcut(self, key, callback):
        sc = QShortcut(QKeySequence(key), self)
        sc.setContext(Qt.WindowShortcut)
        sc.activated.connect(callback)
        self._shortcuts.append(sc)

    def _proto(self):
        return "tcp" if self.combo_proto.currentText() == "TCP" else "udp"

    def _global_aspect(self):
        return self.combo_aspect.currentText().lower()      # "auto" | "16:9" | "4:3"

    def _aspect_for(self, cam):
        """Proporción efectiva: la de la cámara si la tiene; si no, la global."""
        return (cam or {}).get("aspect") or self._global_aspect()

    def apply_aspect(self):
        """Aplica la proporción a todos los widgets de vídeo que existan ahora."""
        spec = self._aspect_for(self.current_cam)
        self.video.set_aspect(spec)
        win = self.fullscreen_window
        if win is not None and not win.grid_mode:
            win.video_widget.set_aspect(spec)
        self.multi_player.apply_aspect(self._global_aspect())

    # ------------------------------------------------------------------
    def rebuild_list(self):
        self.list.blockSignals(True)
        self.list.clear()
        for c in self.cameras:
            # Se muestra la URL sin contraseña; el dato original va en UserRole
            item = QListWidgetItem("%s\n%s" % (c["name"], mask_url(c["url"])))
            item.setData(Qt.UserRole, c)
            self.list.addItem(item)
        if 0 <= self.current_index < self.list.count():
            self.list.setCurrentRow(self.current_index)
        self.list.blockSignals(False)
        self.count_label.setText("<b>Cámaras (%d/%d)</b>"
                                 % (len(self.cameras), MAX_CAMS))

    def on_item_activated(self, item):
        row = self.list.row(item)
        if self.view_mode == ViewMode.GRID:
            # Doble clic en grid: pasar a vista simple con esa cámara
            self.current_index = row
            self.current_cam = item.data(Qt.UserRole)
            self.btn_grid.setChecked(False)   # exit_grid_mode la reproduce
            return
        self.select_camera(row)

    def on_current_row_changed(self, row):
        self.current_index = row if row >= 0 else -1

    def select_camera(self, row):
        if row < 0 or row >= self.list.count():
            return
        self.current_index = row
        self.list.blockSignals(True)
        self.list.setCurrentRow(row)
        self.list.blockSignals(False)
        cam = self.list.item(row).data(Qt.UserRole)
        if cam:
            self.play(cam)

    def prev_camera(self):
        if self.view_mode == ViewMode.GRID or self.current_index <= 0:
            return
        self.select_camera(self.current_index - 1)

    def next_camera(self):
        if (self.view_mode == ViewMode.GRID or self.current_index < 0
                or self.current_index >= self.list.count() - 1):
            return
        self.select_camera(self.current_index + 1)

    # ------------------------------------------------------------------
    def play(self, cam):
        self.current_cam = cam
        self.apply_aspect()
        self.player.protocol = self._proto()
        self.set_status("Conectando con %s ..." % cam["name"])
        self.setWindowTitle("MarxuCams - %s" % cam["name"])

        if self.is_fullscreen and self.fullscreen_window:
            self.fullscreen_window.show_camera_name(cam["name"])

        try:
            self.player.play(cam["url"])
        except Exception as ex:
            self.on_gst_error(mask_url(ex))

    def on_stop(self):
        if self.is_fullscreen and self.fullscreen_window:
            self.fullscreen_window.close()
        self.player.stop()
        if self.view_mode == ViewMode.GRID:
            self._clear_grid_layout()
            self.multi_player.stop_all()
        self.set_status("Detenido")
        self.setWindowTitle(self.TITLE)

    # ------------------------------------------------------------------
    # Grid
    # ------------------------------------------------------------------
    def on_grid_toggled(self, checked):
        if checked:
            self.enter_grid_mode()
        else:
            self.exit_grid_mode()

    def enter_grid_mode(self):
        self.view_mode = ViewMode.GRID
        self.btn_grid.setText("Vista Simple")
        self.btn_grid.setChecked(True)
        # Parar la cámara simple: no dejamos una conexión extra abierta
        self.player.stop()
        self.video.hide()
        self.grid_container.show()
        self.multi_player.start_grid(self.cameras, protocol=self._proto(),
                                         aspect=self._global_aspect())
        self._populate_grid()
        self.setWindowTitle("MarxuCams - Vista Grid")
        self.set_status("Vista grid (%d cámaras) - clic en una cámara para verla sola"
                        % len(self.multi_player.players))

    def on_grid_camera_clicked(self, index):
        """Clic en una cámara del grid (ventana normal o pantalla completa)."""
        # Diferido: el clic llega dentro de un widget que vamos a reubicar/destruir
        QTimer.singleShot(0, lambda: self._open_camera_from_grid(index))

    def _open_camera_from_grid(self, index):
        if self.view_mode != ViewMode.GRID or not (0 <= index < len(self.cameras)):
            return   # también filtra clics duplicados
        cam = self.cameras[index]
        from_fullscreen = self.is_fullscreen and self.fullscreen_window is not None
        self.current_index = index
        self.current_cam = cam
        self.list.blockSignals(True)
        self.list.setCurrentRow(index)
        self.list.blockSignals(False)

        if not from_fullscreen:
            # Ventana normal: exit_grid_mode reproduce current_cam
            self.btn_grid.setChecked(False)
            return

        # Pantalla completa: cerrar el grid fullscreen SIN mostrar la ventana
        # principal, pasar a vista simple y abrir esa cámara en pantalla completa
        self._transitioning = True
        try:
            self.fullscreen_window.close()
            self.btn_grid.setChecked(False)
        finally:
            self._transitioning = False
        self._return_to_grid = True
        self.toggle_fullscreen()
        self._last_transition = time.monotonic()
        if self.fullscreen_window:
            self.fullscreen_window.show_camera_name(cam["name"])

    def exit_grid_mode(self):
        self.view_mode = ViewMode.SINGLE
        self.btn_grid.setText("Vista Grid")
        self.btn_grid.setChecked(False)
        self._clear_grid_layout()
        self.multi_player.stop_all()
        self.grid_container.hide()
        self.video.show()
        if self.current_cam:
            self.play(self.current_cam)
        else:
            self.set_status("Listo")

    def _clear_grid_layout(self):
        """Vacía el grid SIN destruir los VideoWidget (siguen vivos en multi_player)."""
        for _, vw, _ in self.multi_player.players:
            vw.setParent(None)
        while self.grid_layout.count():
            item = self.grid_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

    def _populate_grid(self):
        """Pinta las tarjetas con los VideoWidget existentes."""
        self._clear_grid_layout()
        # Quitar stretches de poblaciones anteriores (columnas/filas vacías)
        for i in range(MAX_CAMS):
            self.grid_layout.setColumnStretch(i, 0)
            self.grid_layout.setRowStretch(i, 0)
        widgets = self.multi_player.get_video_widgets()
        cols, rows = grid_dims(len(widgets))
        for c in range(cols):
            self.grid_layout.setColumnStretch(c, 1)
        for r in range(rows):
            self.grid_layout.setRowStretch(r, 1)
        for i, (vw, name) in enumerate(widgets):
            row, col = divmod(i, cols)
            card = build_card(vw, name, font_px=11, margin=4,
                              on_click=lambda i=i: self.on_grid_camera_clicked(i))
            self.grid_layout.addWidget(card, row, col)
            vw.show()

    # ------------------------------------------------------------------
    def on_config(self):
        dlg = ConfigDialog(self, self.cameras)
        if dlg.exec() != QDialog.Accepted or not dlg.result_cameras:
            return
        cams = dlg.result_cameras
        try:
            save_config(cams)
        except OSError as ex:
            QMessageBox.warning(self, "Error", "No se pudo guardar la configuración:\n%s" % ex)
        old_cam = self.current_cam
        self.cameras = cams
        # ¿Sigue existiendo la cámara que se estaba viendo?
        self.current_index = next(
            (i for i, c in enumerate(cams) if old_cam and c["url"] == old_cam["url"]), -1)
        if self.current_index >= 0:
            self.current_cam = cams[self.current_index]     # versión actualizada
        if self.current_index < 0 and old_cam is not None:
            self.current_cam = None
            if self.view_mode == ViewMode.SINGLE:
                self.player.stop()
                self.set_status("Cámara eliminada de la configuración")
                self.setWindowTitle(self.TITLE)
        self.rebuild_list()
        self.apply_aspect()
        if self.view_mode == ViewMode.GRID:
            self._clear_grid_layout()
            self.multi_player.start_grid(self.cameras, protocol=self._proto(),
                                         aspect=self._global_aspect())
            self._populate_grid()

    # ------------------------------------------------------------------
    # Pantalla completa
    # ------------------------------------------------------------------
    def toggle_fullscreen(self):
        if self.is_fullscreen:
            if self.fullscreen_window:
                self.fullscreen_window.close()
            return

        grid = self.view_mode == ViewMode.GRID
        win = FullscreenWindow(self, grid_mode=grid)
        self.fullscreen_window = win
        if grid:
            # Reutiliza los mismos VideoWidget/pipelines: sin conexiones nuevas
            self._clear_grid_layout()
            win.populate_grid(self.multi_player.get_video_widgets())
        else:
            win.video_widget.set_aspect(self._aspect_for(self.current_cam))
            self.player.set_video_widget(win.video_widget)
        win.aboutToClose.connect(self.on_fullscreen_closed)
        win.showFullScreen()
        self.hide()
        self.is_fullscreen = True
        if grid:
            win.show_camera_name("Clic en una cámara para verla sola · Esc para salir")

    def on_fullscreen_closed(self):
        """Se llama desde FullscreenWindow.closeEvent (siempre, sea cual sea la vía)."""
        if self._closing:
            return
        win = self.fullscreen_window
        if win is None:
            return
        self.fullscreen_window = None
        self.is_fullscreen = False
        if win.grid_mode:
            if not self._transitioning:
                # La ventana ya soltó los VideoWidget; los recolocamos en el grid normal
                self.grid_container.show()
                self._populate_grid()
        else:
            self.player.set_video_widget(self.video)
        if not self._transitioning:
            self._return_to_grid = False
            self.show()
            self.raise_()
            self.activateWindow()

    def _recent_transition(self):
        return time.monotonic() - self._last_transition < 0.6

    def on_escape(self):
        if not self.is_fullscreen:
            return
        win = self.fullscreen_window
        if self._return_to_grid and win is not None and not win.grid_mode:
            # Cámara abierta desde el grid fullscreen: Esc/F11 vuelve a él.
            # Diferido: se llama desde dentro de un evento de la ventana que se cierra
            QTimer.singleShot(0, self._return_to_grid_fullscreen)
            return
        self.toggle_fullscreen()

    def on_fullscreen_click(self):
        """Clic simple sobre el vídeo en fullscreen: solo vuelve al grid si venimos de él."""
        if self._return_to_grid and not self._recent_transition():
            self.on_escape()

    def on_fullscreen_double_click(self):
        """Doble clic: salir de fullscreen (ignora el 2º clic de un doble clic sobre una tarjeta)."""
        if not self._recent_transition():
            self.on_escape()

    def _return_to_grid_fullscreen(self):
        win = self.fullscreen_window
        if not (self._return_to_grid and self.is_fullscreen
                and win is not None and not win.grid_mode):
            return
        self._return_to_grid = False
        # Cerrar la cámara fullscreen SIN mostrar la ventana principal,
        # reactivar el grid y abrirlo de nuevo en pantalla completa
        self._transitioning = True
        try:
            win.close()
            self.btn_grid.setChecked(True)   # enter_grid_mode: reinicia las cámaras del grid
        finally:
            self._transitioning = False
        self.toggle_fullscreen()
        self._last_transition = time.monotonic()

    # ------------------------------------------------------------------
    def on_gst_error(self, txt):
        self.set_status(txt)

    def set_status(self, txt):
        self.status.setText(str(txt))

    # ------------------------------------------------------------------
    # Arranque (argumentos de línea de comandos / última sesión) y ajustes
    # ------------------------------------------------------------------
    def find_camera_index(self, spec):
        """spec: número 1..N o nombre (exacto o parcial, sin mayúsculas). -1 si no existe."""
        if spec is None or str(spec).strip() == "":
            return -1
        s = str(spec).strip()
        if s.isdigit() and 0 <= int(s) - 1 < len(self.cameras):
            return int(s) - 1
        low = s.lower()
        for i, c in enumerate(self.cameras):
            if c["name"].lower() == low:
                return i
        for i, c in enumerate(self.cameras):
            if low in c["name"].lower():
                return i
        return -1

    def start_session(self, mode, index, fullscreen):
        if 0 <= index < len(self.cameras):
            self.current_index = index
            self.current_cam = self.cameras[index]
            self.list.blockSignals(True)
            self.list.setCurrentRow(index)
            self.list.blockSignals(False)
        if mode == "grid":
            self.btn_grid.setChecked(True)      # enter_grid_mode
        elif self.current_cam:
            self.play(self.current_cam)
        if fullscreen:
            self.toggle_fullscreen()
            if mode != "grid" and self.fullscreen_window and self.current_cam:
                self.fullscreen_window.show_camera_name(self.current_cam["name"])

    def apply_startup(self, args):
        s = self.settings
        if args.transport:
            self.combo_proto.setCurrentText(args.transport.upper())
        if args.aspect:
            self.combo_aspect.setCurrentText("Auto" if args.aspect == "auto" else args.aspect)
        # Cámara: argumento > última usada
        idx = -1
        if args.camera:
            idx = self.find_camera_index(args.camera)
            if idx < 0:
                print("Cámara no encontrada: %s" % args.camera)
        if idx < 0:
            idx = self.find_camera_index(s.get("camera_name"))
        if idx < 0 and isinstance(s.get("camera_index"), int) \
                and 0 <= s["camera_index"] < len(self.cameras):
            idx = s["camera_index"]

        if args.grid or args.fullscreen or args.camera:
            if args.grid:
                mode = "grid"
            elif args.camera:
                mode = "single"
            else:
                mode = s.get("view", "single")
            self.start_session(mode, idx if idx >= 0 else 0, args.fullscreen)
        elif s.get("resume"):
            self.start_session(s.get("view", "single"), idx, False)
        elif idx >= 0:
            # Sin reproducir: solo deja marcada la última cámara
            self.current_index = idx
            self.current_cam = self.cameras[idx]
            self.list.blockSignals(True)
            self.list.setCurrentRow(idx)
            self.list.blockSignals(False)

    def _save_settings(self):
        playing = ((self.view_mode == ViewMode.GRID and bool(self.multi_player.players))
                   or (self.view_mode == ViewMode.SINGLE and self.player.is_active()))
        save_settings({
            "view": "grid" if self.view_mode == ViewMode.GRID else "single",
            "proto": self.combo_proto.currentText(),
            "aspect": self.combo_aspect.currentText(),
            "camera_name": self.current_cam["name"] if self.current_cam else "",
            "camera_index": self.current_index,
            "resume": bool(playing),
        })

    def closeEvent(self, event):
        # Marcar primero: evita que on_fullscreen_closed re-muestre la ventana
        self._closing = True
        self._save_settings()
        if self.fullscreen_window:
            try:
                self.fullscreen_window.close()
            except Exception:
                pass
        try:
            self.player.stop()
        except Exception:
            pass
        try:
            self.multi_player.stop_all()
        except Exception:
            pass
        # Forzar salida de la aplicación (importante en Wayland)
        QApplication.quit()
        event.accept()


# ---------------------------------------------------------------------------
def parse_args():
    parser = argparse.ArgumentParser(
        prog="marxucams", allow_abbrev=False,
        description="Visor RTSP multicámara (Qt + GStreamer)")
    parser.add_argument("--grid", action="store_true",
                        help="arrancar en vista grid")
    parser.add_argument("-c", "--camera", metavar="N|NOMBRE",
                        help="arrancar con esa cámara (número 1..N o nombre)")
    parser.add_argument("-f", "--fullscreen", action="store_true",
                        help="arrancar en pantalla completa")
    parser.add_argument("--transport", choices=["tcp", "udp"],
                        help="transporte RTSP (por defecto, el último usado)")
    parser.add_argument("--aspect", choices=["auto", "16:9", "4:3"],
                        help="proporción global de la imagen (por defecto, la última usada)")
    # Lo que no es nuestro (opciones de Qt como -platform) se deja pasar
    return parser.parse_known_args()


def main():
    args, qt_args = parse_args()
    Gst.init(None)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app = QApplication([sys.argv[0]] + qt_args)
    app.setApplicationName("MarxuCams")
    # Durante la transición grid->cámara no hay ventana visible un instante;
    # MainWindow.closeEvent ya llama a QApplication.quit() explícitamente
    app.setQuitOnLastWindowClosed(False)
    win = MainWindow(load_config(), load_settings())
    if not args.fullscreen:       # en modo videowall no mostramos la ventana principal
        win.show()
    QTimer.singleShot(0, lambda: win.apply_startup(args))
    sys.exit(app.exec())

if __name__ == "__main__":
    main()

"""Imagen que la máquina dibuja con la gráfica del equipo (SPICE con GL): se pinta sin copiarla.

QEMU comparte la imagen como un «dmabuf», EGL la abre como textura y Qt la pone en la ventana.

    python3 -m boxemu.ui.gl_surface      # dice con qué gráfica funciona aquí; vacío si con ninguna
"""
from __future__ import annotations

import ctypes as C
import os
import sys
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QImage, QOffscreenSurface, QOpenGLContext, QPainter
from PySide6.QtOpenGL import QOpenGLFramebufferObject, QOpenGLTexture, QOpenGLTextureBlitter
from PySide6.QtOpenGLWidgets import QOpenGLWidget

TEXTURE_2D, COLOR_BUFFER, RENDERER = 0x0DE1, 0x4000, 0x1F01
LINUX_DMA_BUF, NO_CONTEXT = 0x3270, None
WIDTH, HEIGHT, FOURCC, FD, OFFSET, PITCH, END = 0x3057, 0x3056, 0x3271, 0x3272, 0x3273, 0x3274, 0x3038
XRGB8888, FOR_RENDERING = 0x34325258, 1 << 2
WAIT = 100  # ms que se espera a que las ventanas pinten antes de dejar seguir a la máquina


class _Egl:
    """Lo que Qt no ofrece: abrir un dmabuf como textura del contexto en uso."""

    def __init__(self):
        egl = C.CDLL("libEGL.so.1")
        egl.eglGetProcAddress.restype, egl.eglGetProcAddress.argtypes = C.c_void_p, [C.c_char_p]
        egl.eglGetCurrentDisplay.restype = C.c_void_p

        def function(name, result, *args):
            address = egl.eglGetProcAddress(name)
            if not address:
                raise OSError(f"no {name.decode()}")
            return C.CFUNCTYPE(result, *args)(address)
        self.display = egl.eglGetCurrentDisplay
        self.create = function(b"eglCreateImageKHR", C.c_void_p, C.c_void_p, C.c_void_p, C.c_uint, C.c_void_p,
                               C.POINTER(C.c_int))
        self.destroy = function(b"eglDestroyImageKHR", C.c_uint, C.c_void_p, C.c_void_p)
        self.target = function(b"glEGLImageTargetTexture2DOES", None, C.c_uint, C.c_void_p)

    def open(self, texture: QOpenGLTexture, width, height, fourcc, fd, stride) -> bool:
        """Con un contexto activo. La textura conserva la imagen: ni el descriptor ni la de EGL hacen falta después."""
        display = self.display()
        if not display:
            return False  # Qt usa GLX
        values = (WIDTH, width, HEIGHT, height, FOURCC, fourcc, FD, fd, OFFSET, 0, PITCH, stride, END)
        image = self.create(display, NO_CONTEXT, LINUX_DMA_BUF, None, (C.c_int * len(values))(
            *(C.c_int(v).value for v in values)))
        if not image:
            return False
        texture.bind()
        self.target(TEXTURE_2D, image)
        texture.release()
        self.destroy(display, image)
        return True


class Frames:
    """Los cuadros de un monitor, para todas las ventanas que lo muestran.

    QEMU no manda otro hasta que se confirma el anterior, una sola vez aunque haya varias ventanas. Una ventana
    tapada o minimizada no pinta: por eso no se la espera, y en todo caso no más de WAIT.
    """

    def __init__(self, channel, connect):
        """connect: on_signal, que esquiva el connect() propio de los canales."""
        self.channel, self.active, self.serial = channel, False, 0
        self.size: QSize | None = None
        self._views, self._waiting, self._pending = [], set(), False
        self._timer = QTimer(singleShot=True, interval=WAIT, timeout=self._done)
        self._signals = [connect(channel, "notify::gl-scanout", self._changed), connect(channel, "gl-draw", self._draw)]

    def add(self, view):
        if view not in self._views:
            self._views.append(view)

    def remove(self, view):
        if view in self._views:
            self._views.remove(view)
        self.painted(view)

    def stop(self, disconnect):
        """La conexión se cerró: el canal ya no sirve."""
        for number in self._signals:
            disconnect(self.channel, number)
        self._signals, self._pending = [], False
        self._timer.stop()

    def scanout(self):
        image = self.channel.get_gl_scanout()
        return image if image is not None and image.fd >= 0 and image.width and image.height else None

    def _changed(self, *_):
        image = self.scanout()
        if image is None:
            return  # la máquina apagó el monitor: la última imagen se queda a la vista
        self.active, self.size = True, QSize(image.width, image.height)
        self.serial += 1
        for view in list(self._views):
            view.frames_changed()

    def _draw(self, *_):
        self._pending = True
        self._waiting = {view for view in self._views if view.frame_drawn()}
        self._timer.start()

    def painted(self, view):
        self._waiting.discard(view)
        if self._pending and not self._waiting:
            self._done()

    def _done(self):
        if self._pending:
            self._pending = False
            self._waiting.clear()
            self._timer.stop()
            self.channel.gl_draw_done()


class GlSurface(QOpenGLWidget):
    """Va encima de la pantalla, que sigue atendiendo el ratón y el teclado."""

    def __init__(self, screen):
        super().__init__(screen)
        self.screen, self.failed = screen, False
        self._egl = self._blitter = self._texture = self._shown = None
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.NoFocus)
        self.frameSwapped.connect(self._swapped)
        self.hide()
        self.fit()

    def fit(self):
        """Cubre la pantalla en puntos enteros del monitor. Con escalas como 150 % sobresale un poco: si midiera medio
        punto de más, Qt la ampliaría y se vería borrosa."""
        step = Fraction(self.screen.devicePixelRatioF()).limit_denominator(24).denominator
        origin = self.screen.mapTo(self.screen.window(), QPoint(0, 0))
        left, top = -(origin.x() % step), -(origin.y() % step)
        area = QRect(left, top, -(-(self.screen.width() - left) // step) * step,
                     -(-(self.screen.height() - top) // step) * step)
        if area != self.geometry():
            self.setGeometry(area)

    def exposed(self) -> bool:
        window = self.window().windowHandle()
        return self.isVisible() and window is not None and window.isExposed()

    def _swapped(self):
        if self.screen.frames:
            self.screen.frames.painted(self.screen)

    def initializeGL(self):
        # También al pasar a otra ventana: el contexto es nuevo y lo anterior ya no vale.
        self._shown, self._texture = None, QOpenGLTexture(QOpenGLTexture.Target2D)
        self._blitter = QOpenGLTextureBlitter()
        try:
            self._egl = self._egl or _Egl()
            self.failed = not (self._texture.create() and self._blitter.create())
        except OSError:
            self.failed = True
        self.context().aboutToBeDestroyed.connect(self._free)

    def _free(self):
        if self._texture is not None:
            self.makeCurrent()
            self._texture.destroy()
            self._blitter.destroy()
            self._texture = self._blitter = None
            self.doneCurrent()

    def _take(self):
        """Abre la imagen de ahora si aún no es la que hay en la textura."""
        frames = self.screen.frames
        if self.failed or frames is None or not frames.active or self._shown == (frames, frames.serial):
            return
        image = frames.scanout()
        if image is None:
            return
        self._shown = frames, frames.serial
        self._top = image.y0top
        if not self._egl.open(self._texture, image.width, image.height, image.format, image.fd, image.stride):
            self.failed = True
            QTimer.singleShot(0, self.screen.gl_failed.emit)

    def _blit(self, matrix, smooth):
        kind = QOpenGLTexture.Linear if smooth else QOpenGLTexture.Nearest
        self._texture.setMinMagFilters(kind, kind)
        origins = QOpenGLTextureBlitter.Origin
        self._blitter.bind()
        self._blitter.blit(self._texture.textureId(), matrix,
                           origins.OriginBottomLeft if self._top else origins.OriginTopLeft)
        self._blitter.release()

    def paintGL(self):
        self._take()
        gl = self.context().functions()
        gl.glClearColor(0, 0, 0, 1)
        gl.glClear(COLOR_BUFFER)
        if self._shown is None or self.failed:
            return
        frame, ratio = self.screen._frame(), self.devicePixelRatioF()
        here = frame.translated(-self.pos())
        exact = self.screen.exact(frame)
        target = QRectF(here.x() * ratio, here.y() * ratio, here.width() * ratio, here.height() * ratio)
        if exact:
            target = QRectF(round(target.x()), round(target.y()), self.screen.extent.width(), self.screen.extent.height())
        view = QRectF(0, 0, round(self.width() * ratio), round(self.height() * ratio)).toRect()
        self._blit(QOpenGLTextureBlitter.targetTransform(target, view), not exact)
        # La máquina puede dejar la imagen transparente, y en Wayland se vería lo de detrás de la ventana.
        gl.glColorMask(False, False, False, True)
        gl.glClear(COLOR_BUFFER)
        gl.glColorMask(True, True, True, True)
        painter = QPainter(self)
        painter.translate(-self.pos())
        self.screen.paint_over(painter, frame)
        painter.end()

    def picture(self):
        """La imagen de la máquina a su tamaño, para guardarla."""
        if self._texture is None or self.failed:
            return None
        self.makeCurrent()
        self._take()
        image = None
        if self._shown is not None:
            size = self.screen.extent
            target = QOpenGLFramebufferObject(size)
            target.bind()
            gl = self.context().functions()
            gl.glViewport(0, 0, size.width(), size.height())
            area = QRectF(0, 0, size.width(), size.height())
            self._blit(QOpenGLTextureBlitter.targetTransform(area, area.toRect()), False)
            image = target.toImage().convertToFormat(QImage.Format_RGB32)
            target.release()
        self.doneCurrent()
        return image


def _shared_image(node):
    """Una imagen hecha por esa gráfica, como las que hará QEMU: (descriptor, ancho de línea)."""
    gbm = C.CDLL("libgbm.so.1")
    for name, result, args in (("gbm_create_device", C.c_void_p, [C.c_int]), ("gbm_bo_get_fd", C.c_int, [C.c_void_p]),
                               ("gbm_bo_create", C.c_void_p, [C.c_void_p] + [C.c_uint32] * 4),
                               ("gbm_bo_get_stride", C.c_uint32, [C.c_void_p])):
        getattr(gbm, name).restype, getattr(gbm, name).argtypes = result, args
    device = gbm.gbm_create_device(os.open(node, os.O_RDWR | os.O_CLOEXEC))
    image = device and gbm.gbm_bo_create(device, 256, 256, XRGB8888, FOR_RENDERING)
    return (gbm.gbm_bo_get_fd(image), gbm.gbm_bo_get_stride(image)) if image else (-1, 0)


def working_node() -> str:
    """La primera gráfica cuyas imágenes sabe mostrar este escritorio. Con una QGuiApplication ya creada."""
    surface, context = QOffscreenSurface(), QOpenGLContext()
    surface.create()
    if not context.create() or not context.makeCurrent(surface):
        return ""
    if "pipe" in (context.functions().glGetString(RENDERER) or ""):
        return ""  # llvmpipe o softpipe: el escritorio no usa ninguna gráfica
    egl = _Egl()
    for node in sorted(Path("/dev/dri").glob("renderD*")):
        try:
            fd, stride = _shared_image(node)
        except OSError:
            continue
        texture = QOpenGLTexture(QOpenGLTexture.Target2D)
        if fd >= 0 and texture.create() and egl.open(texture, 256, 256, XRGB8888, fd, stride):
            return str(node)
    return ""


if __name__ == "__main__":
    os.environ.setdefault("QT_XCB_GL_INTEGRATION", "xcb_egl")  # como en el visor
    app = QGuiApplication(sys.argv[:1])
    try:
        print(working_node(), flush=True)
    except OSError:
        pass
    os._exit(0)  # sin deshacer nada: solo importa la respuesta

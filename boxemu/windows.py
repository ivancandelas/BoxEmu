"""Lo propio de Windows: carpetas, programas, tuberías con nombre, credenciales y teclado. Sin Qt."""
from __future__ import annotations

import ctypes
import io
import os
import subprocess
import sys
from ctypes import wintypes

PIPES = "\\\\.\\pipe\\"
DOCKER_PIPE, PODMAN_PIPE = PIPES + "docker_engine", PIPES + "podman-machine-default"


def setup():
    """Al cargar BoxEmu, antes que nada."""
    local = os.environ.get("LOCALAPPDATA")
    if local:
        for name, folder in (("XDG_DATA_HOME", "BoxEmu\\data"), ("XDG_CONFIG_HOME", "BoxEmu\\config"), ("XDG_CACHE_HOME", "BoxEmu\\cache")):
            os.environ.setdefault(name, os.path.join(local, folder))
    # El instalador de VirtualBox no lo añade a PATH, pero sí dice dónde está.
    box = os.environ.get("VBOX_MSI_INSTALL_PATH") or os.environ.get("VBOX_INSTALL_PATH") or \
        os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"), "Oracle\\VirtualBox")
    if os.path.isdir(box):
        os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + box.rstrip("\\")
    if not (sys.stdout and sys.stdout.isatty()):  # sin terminal propia, cada programa abriría la suya un instante
        start = subprocess.Popen.__init__

        def quiet(self, *args, **options):
            options.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
            start(self, *args, **options)
        subprocess.Popen.__init__ = quiet


# --- Tuberías con nombre ------------------------------------------------------------------
def pipe_exists(path) -> bool:
    """Sin abrirla: eso ocuparía un turno del servicio."""
    try:
        return path[len(PIPES):] in os.listdir(PIPES)
    except OSError:
        return False


class _PipeFile(io.RawIOBase):
    def __init__(self, pipe):
        self._pipe = pipe
        pipe.users += 1

    def readable(self):
        return True

    def readinto(self, buffer):
        data = self._pipe.recv(len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def close(self):
        if not self.closed:
            super().close()
            self._pipe.drop()


class Pipe:
    """Lo que http.client usa de un socket, sobre una tubería con nombre y con límite de espera."""

    def __init__(self, path, timeout=None):
        import _winapi
        self._api, self.timeout, self.users = _winapi, timeout, 1
        self._handle, self._shut = None, False
        for _ in range(2):
            try:
                self._handle = _winapi.CreateFile(path, _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 0, _winapi.NULL,
                                                  _winapi.OPEN_EXISTING, _winapi.FILE_FLAG_OVERLAPPED, _winapi.NULL)
                return
            except OSError as exc:
                if exc.winerror != _winapi.ERROR_PIPE_BUSY:
                    raise
                try:
                    _winapi.WaitNamedPipe(path, int((timeout or 20) * 1000))
                except OSError:
                    break
        raise TimeoutError(path)

    def settimeout(self, timeout):
        self.timeout = timeout

    def _finish(self, operation, error):
        """(bytes, error) al terminar; si se agota el tiempo, se cancela."""
        api = self._api
        if error == api.ERROR_IO_PENDING:
            wait = api.INFINITE if self.timeout is None else int(self.timeout * 1000)
            if api.WaitForMultipleObjects([operation.event], False, wait) == api.WAIT_TIMEOUT:
                operation.cancel()
                operation.GetOverlappedResult(True)
                raise TimeoutError("timed out")
        return operation.GetOverlappedResult(True)

    def sendall(self, data):
        view = memoryview(data).cast("B")
        while view:
            part = bytes(view[:65536])
            done, _ = self._finish(*self._api.WriteFile(self._handle, part, overlapped=True))
            view = view[done:]

    def recv(self, size) -> bytes:
        try:
            operation, error = self._api.ReadFile(self._handle, min(size, 1 << 20), overlapped=True)
            done, _ = self._finish(operation, error)
        except BrokenPipeError:  # el servicio cerró su lado
            return b""
        return bytes(operation.getbuffer()[:done])

    def makefile(self, _mode="rb", *_):
        return io.BufferedReader(_PipeFile(self), 65536)

    def drop(self):
        self.users -= 1
        if not self.users and self._handle is not None:
            self._api.CloseHandle(self._handle)
            self._handle = None

    def close(self):
        """Como en un socket, quien aún lee la respuesta puede terminar."""
        if not self._shut:
            self._shut = True
            self.drop()


# --- Administrador de credenciales ----------------------------------------------------------
class _Credential(ctypes.Structure):
    _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.c_void_p),
                ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]


GENERIC, THIS_COMPUTER = 1, 2


def _credentials():
    library = ctypes.WinDLL("advapi32", use_last_error=True)
    library.CredWriteW.argtypes = [ctypes.POINTER(_Credential), wintypes.DWORD]
    library.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_Credential))]
    library.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    library.CredFree.argtypes, library.CredFree.restype = [ctypes.c_void_p], None
    return library


def save_secret(name, secret) -> bool:
    raw = secret.encode()
    blob = ctypes.create_string_buffer(raw, len(raw))
    entry = _Credential(Type=GENERIC, TargetName=name, CredentialBlobSize=len(raw), CredentialBlob=ctypes.cast(blob, ctypes.c_void_p),
                        Persist=THIS_COMPUTER, UserName="BoxEmu")
    return bool(_credentials().CredWriteW(ctypes.byref(entry), 0))


def read_secret(name) -> str:
    library, found = _credentials(), ctypes.POINTER(_Credential)()
    if not library.CredReadW(name, GENERIC, 0, ctypes.byref(found)):
        return ""
    try:
        return ctypes.string_at(found.contents.CredentialBlob, found.contents.CredentialBlobSize).decode()
    finally:
        library.CredFree(found)


def forget_secret(name):
    _credentials().CredDeleteW(name, GENERIC, 0)


# --- Teclado ------------------------------------------------------------------------------
def pc_code(scan: int) -> int:
    """Windows ya da el código de PC con 0x100 en las extendidas, salvo en tres teclas."""
    return {0x145: 0x45, 0x45: 0x146, 0x136: 0x36}.get(scan, scan if scan & 0xFF else 0)

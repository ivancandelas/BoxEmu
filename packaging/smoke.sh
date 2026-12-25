#!/bin/bash
# Instala un paquete en un sistema limpio (un contenedor, como root) y comprueba que arranca: smoke.sh archivo
set -eu
package=$(readlink -f "$1")
say() { echo "== $*"; }
if command -v apt-get >/dev/null; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    get() { apt-get install -qq -y --no-install-recommends "$@" >/dev/null; }
    tools="xvfb weston python3-gi gir1.2-spiceclientgtk-3.0"
else
    get() { dnf install -q -y --setopt=install_weak_deps=False "$@" >/dev/null; }
    tools="xorg-x11-server-Xvfb weston python3-gobject spice-gtk3 gobject-introspection"
fi
if [[ $package == *.deb ]]; then
    get "$package"
    boxemu=boxemu
    say "instalado: $(dpkg-query -W boxemu)"
    # El tema de GTK es opcional: Qt lo usa en los escritorios que ya traen GTK.
    if find /usr/lib/boxemu/vendor -name "*.so*" ! -name libqgtk3.so -exec ldd {} + | grep "not found"; then
        echo "Faltan dependencias en el .deb"; exit 1
    fi
else
    export APPIMAGE_EXTRACT_AND_RUN=1  # los contenedores no tienen FUSE
    if command -v dnf >/dev/null; then get python3 python3-libvirt libglvnd-egl libglvnd-glx fontconfig dbus-libs libxkbcommon-x11; else get python3 python3-libvirt libegl1 libgl1 libfontconfig1 libdbus-1-3 libxkbcommon-x11-0; fi
    boxemu=$package
fi
LANG=es_MX.UTF-8 "$boxemu" --check >/tmp/check.txt || true
grep -q "Verificación del equipo" /tmp/check.txt
LANG=C "$boxemu" --check | head -1
get $tools

export QT_FORCE_STDERR_LOGGING=1  # Fedora manda los avisos de Qt al registro del sistema
export XDG_RUNTIME_DIR=/tmp/runtime; mkdir -p -m 700 $XDG_RUNTIME_DIR
Xvfb :9 -screen 0 1400x900x24 >/dev/null 2>&1 &
weston --backend=headless --socket=boxemu-test --idle-time=0 >/tmp/weston.txt 2>&1 &
sleep 3
for platform in xcb wayland; do
    code=0
    DISPLAY=:9 WAYLAND_DISPLAY=boxemu-test QT_QPA_PLATFORM=$platform timeout 15 "$boxemu" -c test:///default \
        >/tmp/window.txt 2>&1 || code=$?
    # 124: seguía abierta cuando se agotó el tiempo
    if [[ $code != 124 ]] || grep -E "Traceback|could not|cannot open" /tmp/window.txt; then
        cat /tmp/window.txt; echo "La ventana no abre en $platform (código $code)"; exit 1
    fi
    say "ventana principal en $platform"
done
"$boxemu" --module qtviewer --help >/dev/null
say "visor de Qt"
QT_QPA_PLATFORM=offscreen "$boxemu" --module ui.gl_surface 2>/tmp/gl.txt || { cat /tmp/gl.txt; exit 1; }
if grep Traceback /tmp/gl.txt; then cat /tmp/gl.txt; exit 1; fi
say "imagen por la gráfica"
DISPLAY=:9 "$boxemu" --module viewer --help >/dev/null
say "visor de GTK"
if [[ $package == *.deb ]]; then
    apt-get purge -qq -y boxemu >/dev/null
    [[ ! -e /usr/lib/boxemu && ! -e /usr/bin/boxemu ]]
    say "se desinstala sin dejar restos"
fi
say "correcto"

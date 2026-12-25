"""Elige el adaptador de cada conexión: libvirt, contenedores, VirtualBox o QEMU suelto."""
from . import containers, external, incus
from .backend import Host


def open_host(uri: str):
    if containers.is_container_uri(uri):
        return containers.ContainerHost(uri)
    if uri == incus.INCUS:
        return incus.IncusHost(uri)
    if uri == external.VBOX:
        return external.VirtualBoxHost()
    if uri == external.LOOSE:
        return external.LooseQemuHost()
    return Host(uri)


def detected() -> list[str]:
    """Lo que hay en este equipo además de libvirt."""
    return containers.available_engines() + [incus.INCUS] * incus.available() + external.available()

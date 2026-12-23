"""Elige el adaptador de cada conexión: libvirt o contenedores."""
from .backend import Host
from .containers import ContainerHost, is_container_uri


def open_host(uri: str) -> Host | ContainerHost:
    return ContainerHost(uri) if is_container_uri(uri) else Host(uri)

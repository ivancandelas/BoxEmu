"""Redes de libvirt y de Docker/Podman: datos comunes, validación y XML. Sin Qt."""
from __future__ import annotations

import ipaddress
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

NAT, HOST_ONLY, INTERNAL, BRIDGE, ROUTED, OTHER = "nat", "host", "internal", "bridge", "route", "other"
KINDS = {NAT: "NAT", HOST_ONLY: "Solo anfitrión", INTERNAL: "Interna", BRIDGE: "Puente", ROUTED: "Enrutada",
         OTHER: "Otra"}
HELP = {NAT: "Salen a internet a través de este equipo. Desde fuera no se llega a ellas.",
        HOST_ONLY: "Hablan entre sí y con este equipo, sin internet.",
        INTERNAL: "Solo hablan entre sí, ni siquiera con este equipo.",
        BRIDGE: "Se conectan a tu red local como un equipo más. Necesita un puente ya creado en el sistema."}


@dataclass(frozen=True)
class Network:
    uri: str
    id: str
    name: str
    kind: str
    active: bool
    subnet: str = ""  # 192.168.122.0/24
    gateway: str = ""
    dhcp: tuple[str, str] | None = None
    device: str = ""  # interfaz del equipo
    autostart: bool = False
    used_by: tuple[str, ...] = ()
    running: tuple[str, ...] = ()  # de esas, las encendidas
    builtin: bool = False  # la crea el propio Docker: no se puede quitar
    editable: bool = False
    group: str = ""  # proyecto de Compose

    @property
    def key(self):
        return self.uri, self.id


@dataclass(frozen=True)
class NetworkSpec:
    name: str
    kind: str = NAT
    subnet: str = ""
    dhcp: bool = True
    device: str = ""  # puente existente
    autostart: bool = True

    def problem(self, taken=()) -> str:
        """taken: [(nombre de quien la usa, red)] ya presentes en el equipo."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,49}", self.name):
            return "El nombre solo admite letras sin acento, números, puntos y guiones."
        if self.kind == BRIDGE:
            return "" if self.device else "Elige el puente al que se conectará."
        if self.kind == INTERNAL or not self.subnet:
            return ""
        try:
            net = ipaddress.ip_network(self.subnet)
        except ValueError:
            return "Escribe la subred como 192.168.150.0/24, terminada en la dirección de la red."
        if net.version != 4 or not net.is_private or net.is_loopback or net.is_link_local:
            return "Usa una subred IPv4 privada: 10.x.x.x, de 172.16.x.x a 172.31.x.x, o 192.168.x.x."
        if net.prefixlen > 29:
            return "La subred es demasiado pequeña: usa /29 o un número menor."
        for owner, other in taken:
            if net.overlaps(ipaddress.ip_network(other, strict=False)):
                return f"Esa subred choca con {other}, que usa {owner}."
        return ""


def host_routes(path="/proc/net/route") -> list[tuple[str, str]]:
    """Subredes a las que ya llega este equipo, p. ej. la de casa o una VPN."""
    found = []
    try:
        lines = Path(path).read_text().splitlines()[1:]
    except OSError:
        return found
    for line in lines:
        name, address, *rest = line.split()
        mask = rest[5]
        if address != "00000000" and mask != "00000000":
            text = lambda n: str(ipaddress.ip_address(int(n, 16).to_bytes(4, "little")))
            found.append((f"la conexión {name}", str(ipaddress.ip_network(f"{text(address)}/{text(mask)}"))))
    return found


def taken_subnets(networks, skip=None) -> list[tuple[str, str]]:
    own = {n.device for n in networks if n.key == skip and n.device}
    routes = [r for r in host_routes() if r[0].removeprefix("la conexión ") not in own]
    return [(f"la red «{n.name}»", n.subnet) for n in networks if n.subnet and n.key != skip] + routes


def suggest_subnet(taken) -> str:
    used = [ipaddress.ip_network(s, strict=False) for _, s in taken]
    for third in range(150, 255):
        net = ipaddress.ip_network(f"192.168.{third}.0/24")
        if not any(net.overlaps(u) for u in used):
            return str(net)
    return ""


def host_bridges(base="/sys/class/net") -> list[str]:
    """Puentes del sistema que no son de libvirt ni de Docker."""
    return sorted(p.parent.name for p in Path(base).glob("*/bridge")
                  if not re.match(r"virbr|docker|br-[0-9a-f]{12}$|podman|cni", p.parent.name))


# --- XML de libvirt ------------------------------------------------------------------
def parse_network(uri, xml, active, autostart, used_by=(), running=()) -> Network:
    root = ET.fromstring(xml)
    forward = root.find("forward")
    mode = forward.get("mode", "nat") if forward is not None else ""
    ip = next((e for e in root.findall("ip") if e.get("family", "ipv4") == "ipv4"), None)
    kind = {"nat": NAT, "bridge": BRIDGE, "route": ROUTED, "": HOST_ONLY if ip is not None else INTERNAL}.get(mode, OTHER)
    subnet = gateway = ""
    dhcp = None
    if ip is not None and ip.get("address"):
        gateway = ip.get("address")
        subnet = str(ipaddress.ip_interface(
            f"{gateway}/{ip.get('netmask') or ip.get('prefix') or 24}").network)
        ranged = ip.find("dhcp/range")
        dhcp = (ranged.get("start"), ranged.get("end")) if ranged is not None else None
    bridge = root.find("bridge")
    return Network(uri, root.findtext("uuid", ""), root.findtext("name"), kind, active, subnet, gateway, dhcp,
                   bridge.get("name", "") if bridge is not None else "", autostart, tuple(used_by), tuple(running),
                   editable=kind != OTHER)


def network_xml(spec: NetworkSpec, original: str = "") -> str:
    """XML nuevo, o el original con los cambios; conserva lo que BoxEmu no conoce."""
    root = ET.fromstring(original) if original else ET.Element("network")
    old = parse_network("", original, False, False) if original else None
    if not original:
        ET.SubElement(root, "name").text = spec.name
    if not old or old.kind != spec.kind:
        for tag in ("forward", "bridge", *(("ip",) if spec.kind in (INTERNAL, BRIDGE) else ())):
            for el in root.findall(tag):
                root.remove(el)
        if spec.kind in (NAT, BRIDGE, ROUTED):
            ET.SubElement(root, "forward", mode=spec.kind)
    if spec.kind == BRIDGE:
        bridge = root.find("bridge")
        bridge = bridge if bridge is not None else ET.SubElement(root, "bridge")
        bridge.attrib = {"name": spec.device}
    elif spec.kind != INTERNAL and spec.subnet and (
            not old or old.subnet != spec.subnet or bool(old.dhcp) != spec.dhcp or old.kind != spec.kind):
        for el in [e for e in root.findall("ip") if e.get("family", "ipv4") == "ipv4"]:
            root.remove(el)
        net = ipaddress.ip_network(spec.subnet)
        ip = ET.SubElement(root, "ip", address=str(net[1]), netmask=str(net.netmask))
        if spec.dhcp:
            ET.SubElement(ET.SubElement(ip, "dhcp"), "range", start=str(net[2]), end=str(net[-2]))
    return ET.tostring(root, encoding="unicode")


# --- API de Docker --------------------------------------------------------------------
def parse_docker(uri, data, used_by=(), running=()) -> Network:
    config = ((data.get("IPAM") or {}).get("Config") or [{}])[0]
    driver, options = data.get("Driver", ""), data.get("Options") or {}
    kind = INTERNAL if data.get("Internal") else NAT if driver == "bridge" else OTHER
    device = options.get("com.docker.network.bridge.name") or (f"br-{data['Id'][:12]}" if driver == "bridge" else "")
    builtin = data["Name"] in ("bridge", "host", "none", "podman")
    return Network(uri, data["Id"], data["Name"], kind, True, config.get("Subnet", ""), config.get("Gateway", ""),
                   None, device, True, tuple(used_by), tuple(running), builtin,
                   group=(data.get("Labels") or {}).get("com.docker.compose.project", ""))


def docker_body(spec: NetworkSpec) -> dict:
    body = {"Name": spec.name, "Driver": "bridge", "Internal": spec.kind == INTERNAL, "CheckDuplicate": True}
    if spec.subnet:
        body["IPAM"] = {"Config": [{"Subnet": spec.subnet}]}
    return body


def collect(hosts) -> tuple[list[Network], list[str]]:
    found, problems = [], []
    for host in hosts:
        if hasattr(host, "network_list"):
            try:
                found += host.network_list()
            except Exception as exc:  # una conexión caída no oculta las demás
                problems.append(f"{host.uri}: {exc}")
    return sorted(found, key=lambda n: (n.uri, n.builtin, n.name.lower())), problems

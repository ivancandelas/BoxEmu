"""Redes de libvirt y de Docker/Podman: datos comunes, validación y XML. Sin Qt."""
from __future__ import annotations

import ipaddress
import re
import secrets
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from .i18n import tr

NAT, HOST_ONLY, INTERNAL, BRIDGE, ROUTED, OTHER = "nat", "host", "internal", "bridge", "route", "other"
KINDS = {NAT: "NAT", HOST_ONLY: tr("Host-only"), INTERNAL: tr("Internal"), BRIDGE: tr("Bridge"), ROUTED: tr("Routed"),
         OTHER: tr("Other")}
HELP = {NAT: tr("They reach the internet through this computer. They cannot be reached from outside."),
        HOST_ONLY: tr("They talk to each other and to this computer, without internet."),
        INTERNAL: tr("They only talk to each other, not even to this computer."),
        BRIDGE: tr("They connect to your local network like any other computer. It needs a bridge already created on "
                   "the system."),
        ROUTED: tr("Your local network can reach them directly, but its router must know the way to this subnet.")}


NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,49}")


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
    domain: str = ""
    ipv6: str = ""  # subred
    pool: str = ""  # Docker: parte de la subred de la que reparte direcciones
    fixed: bool = False  # solo se ve: BoxEmu no la cambia ni la borra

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
    # Vacío: lo de costumbre o, al editar sin mover la subred, lo que ya tenía. None: no se toca.
    gateway: str = ""
    dhcp_range: tuple[str, str] | None = None
    domain: str | None = None
    ipv6: str | None = None
    pool: str = ""

    def problem(self, taken=()) -> str:
        """taken: [(nombre de quien la usa, red)] ya presentes en el equipo."""
        if not NAME.fullmatch(self.name):
            return tr("The name only allows unaccented letters, numbers, dots and hyphens.")
        if self.kind == BRIDGE:
            return "" if self.device else tr("Choose the bridge to connect to.")
        if not self.subnet:
            return tr("To choose the gateway or the range, write the subnet too.") if self.gateway or self.pool else self._ipv6_problem()
        try:
            net = ipaddress.ip_network(self.subnet)
        except ValueError:
            return tr("Write the subnet like 192.168.150.0/24, ending in the network address.")
        if net.version != 4 or not net.is_private or net.is_loopback or net.is_link_local:
            return tr("Use a private IPv4 subnet: 10.x.x.x, 172.16.x.x to 172.31.x.x, or 192.168.x.x.")
        if net.prefixlen > 29:
            return tr("The subnet is too small: use /29 or a lower number.")
        for owner, other in taken:
            if net.overlaps(ipaddress.ip_network(other, strict=False)):
                return tr("That subnet clashes with {other}, used by {owner}.", other=other, owner=owner)
        return self._address_problem(net) or self._ipv6_problem()

    def _address_problem(self, net) -> str:
        def inside(text):
            try:
                address = ipaddress.ip_address(text)
            except ValueError:
                return None
            return address if address in net and address not in (net[0], net[-1]) else None
        gateway = inside(self.gateway or str(net[1]))
        if not gateway:
            return tr("The gateway must be an address in the subnet, for example {example}.", example=net[1])
        if self.dhcp and self.dhcp_range:
            first, last = map(inside, self.dhcp_range)
            if not first or not last or first > last:
                return tr("The range must go from one address in the subnet to a higher one.")
            if first <= gateway <= last:
                return tr("The range cannot include the gateway, {gateway}.", gateway=gateway)
        if self.pool:
            try:
                fits = ipaddress.ip_network(self.pool).subnet_of(net)
            except (ValueError, TypeError):
                fits = False
            if not fits:
                return tr("Write the range as a part of the subnet, for example {example}.",
                          example=list(net.subnets(1))[1])
        if self.domain and not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*", self.domain):
            return tr("The domain only allows unaccented letters, numbers, dots and hyphens.")
        return ""

    def _ipv6_problem(self) -> str:
        if not self.ipv6:
            return ""
        try:
            net = ipaddress.ip_network(self.ipv6)
        except ValueError:
            net = None
        if not net or net.version != 6 or net.prefixlen != 64 or net.is_link_local or net.is_multicast:
            return tr("Write the IPv6 subnet like fd12:3456:789a::/64, ending in /64.")
        return ""


@dataclass(frozen=True)
class Address:
    machine: str  # vacío: reservada para algo que no es una máquina de esta conexión
    mac: str
    fixed: str = ""
    now: str = ""


def ipv4_index(xml) -> int:
    """Qué <ip> de la red es la de IPv4."""
    return next((i for i, e in enumerate(ET.fromstring(xml).findall("ip")) if e.get("family", "ipv4") == "ipv4"), 0)


def reservations(xml) -> dict[str, str]:
    """{mac: dirección} de las reservadas con DHCP."""
    root = ET.fromstring(xml)
    ips = root.findall("ip")
    return {h.get("mac").lower(): h.get("ip") for h in (ips[ipv4_index(xml)].iterfind("dhcp/host") if ips else ())
            if h.get("mac") and h.get("ip")}


def reservation_problem(net: Network, wanted: dict[str, str]) -> str:
    if not net.dhcp:
        return tr("This network does not hand out addresses: turn on DHCP by editing it.")
    subnet, seen = ipaddress.ip_network(net.subnet), set()
    for text in filter(None, wanted.values()):
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            return tr("“{text}” is not an address like {example}.", text=text, example=subnet[10] if subnet.num_addresses > 11 else subnet[2])
        if ip not in subnet or ip in (subnet[0], subnet[-1]):
            return tr("{ip} is not in this network, {subnet}.", ip=ip, subnet=subnet)
        if str(ip) == net.gateway:
            return tr("{ip} is this computer's address on the network.", ip=ip)
        if ip in seen:
            return tr("{ip} is repeated: each machine needs its own.", ip=ip)
        seen.add(ip)
    return ""


def automatic_range(subnet, gateway="") -> tuple[str, str]:
    """El tramo más grande que deja fuera la puerta de enlace."""
    net = ipaddress.ip_network(subnet)
    own = ipaddress.ip_address(gateway) if gateway else net[1]
    below, above = int(own) - int(net[1]), int(net[-2]) - int(own)
    return (str(own + 1), str(net[-2])) if above >= below else (str(net[1]), str(own - 1))


def suggest_ipv6() -> str:
    """Una subred privada al azar, como pide la RFC 4193 para que no choque con otras."""
    return str(ipaddress.ip_network((int.from_bytes(b"\xfd" + secrets.token_bytes(5)) << 80, 64)))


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
            found.append((tr("the connection {name}", name=name),
                          str(ipaddress.ip_network(f"{text(address)}/{text(mask)}"))))
    return found


def taken_subnets(networks, skip=None) -> list[tuple[str, str]]:
    own = {n.device for n in networks if n.key == skip and n.device}
    routes = [r for r in host_routes() if r[0].removeprefix(tr("the connection ")) not in own]
    return [(tr("the network “{name}”", name=n.name),
             n.subnet) for n in networks if n.subnet and n.key != skip and not inside_vbox(n)] + routes


def inside_vbox(n) -> bool:
    """Una red NAT de VirtualBox no toca las del equipo: puede repetir su subred."""
    return n.uri.startswith("vbox:") and n.kind == NAT


# --- VirtualBox ------------------------------------------------------------------------
def vbox_records(text) -> list[dict[str, str]]:
    """Salida de «VBoxManage list …»: un registro por red."""
    found = []
    for block in re.split(r"\n\s*\n", text):
        record = {}
        for m in re.finditer(r"^([A-Z][A-Za-z0-9 ]*):[ \t]*(.*)$", block, re.M):
            record.setdefault(m[1], m[2].strip())
        if record.get("Name") or record.get("NetworkName"):
            found.append(record)
    return found


def vbox_uses(data) -> list[tuple[str, str]]:
    """[(tipo, red)] de una máquina; data: su «showvminfo --machinereadable»."""
    ways = {"natnetwork": (NAT, "nat-network"), "hostonly": (HOST_ONLY, "hostonlyadapter"), "hostonlynetwork": (HOST_ONLY, "hostonly-network"),
            "intnet": (INTERNAL, "intnet")}
    return [(ways[data[f"nic{n}"]][0], name) for n in range(1, 37) if data.get(f"nic{n}") in ways
            and (name := data.get(f"{ways[data[f'nic{n}']][1]}{n}"))]


def parse_vbox_networks(uri, nat, adapters, mac_nets, servers, machines) -> list[Network]:
    """Los cuatro primeros, registros de cada lista; machines: [(nombre, encendida, vbox_uses)]."""
    ranges = {s.get("NetworkName"): (s.get("LowerIPAddress") or s.get("lowerIPAddress", ""), s.get("UpperIPAddress") or s.get("upperIPAddress", ""))
              for s in servers if s.get("Enabled", "Yes") == "Yes"}

    def network(kind, name, active, subnet="", gateway="", dhcp=None, **more):
        mine = sorted((vm, on) for vm, on, uses in machines if (kind, name) in uses)
        return Network(uri, f"{kind}:{name}", name, kind, active, subnet, gateway, dhcp, used_by=tuple(n for n, _ in mine),
                       running=tuple(n for n, on in mine if on), fixed=kind != NAT, **more)

    def around(address, mask):
        try:
            return str(ipaddress.ip_network(f"{address}/{mask}", strict=False)) if address not in ("", "0.0.0.0") else ""
        except ValueError:
            return ""
    found = []
    for r in nat:
        name, subnet = r.get("Name") or r["NetworkName"], r.get("Network", "")
        gateway = r.get("Gateway") or r.get("IP", "")
        dhcp = (ranges.get(name) or automatic_range(subnet, gateway)) if "Yes" in (r.get("DHCP Server"), r.get("DHCP Enabled")) else None
        found.append(network(NAT, name, r.get("Enabled", "Yes") == "Yes", subnet, gateway, dhcp, editable=bool(NAME.fullmatch(name)),
                             ipv6=r.get("IPv6 Prefix", "") if "Yes" in (r.get("IPv6"), r.get("IPv6 Enabled")) else ""))
    for r in adapters:
        found.append(network(HOST_ONLY, r["Name"], r.get("Status") == "Up", around(r.get("IPAddress", ""), r.get("NetworkMask", "")), r.get("IPAddress", ""),
                             ranges.get(r.get("VBoxNetworkName")), device=r["Name"]))
    for r in mac_nets:
        low, high = r.get("LowerIP", ""), r.get("UpperIP", "")
        found.append(network(HOST_ONLY, r["Name"], r.get("State") == "Enabled", around(low, r.get("NetworkMask", "")), "", (low, high) if low else None))
    names = sorted({name for _, _, uses in machines for kind, name in uses if kind == INTERNAL})  # solo existen por usarlas
    return found + [network(INTERNAL, name, True, dhcp=ranges.get(name)) for name in names]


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
    kind = {"nat": NAT, "bridge": BRIDGE, "route": ROUTED, "": HOST_ONLY if ip is not None else INTERNAL}.get(mode,
                                                                                                              OTHER)
    subnet = gateway = ""
    dhcp = None
    if ip is not None and ip.get("address"):
        gateway = ip.get("address")
        subnet = str(ipaddress.ip_interface(
            f"{gateway}/{ip.get('netmask') or ip.get('prefix') or 24}").network)
        ranged = ip.find("dhcp/range")
        dhcp = (ranged.get("start"), ranged.get("end")) if ranged is not None else None
    six = next((e for e in root.findall("ip") if e.get("family") == "ipv6" and e.get("address")), None)
    ipv6 = str(ipaddress.ip_interface(f"{six.get('address')}/{six.get('prefix') or 64}").network) if six is not None else ""
    bridge, domain = root.find("bridge"), root.find("domain")
    return Network(uri, root.findtext("uuid", ""), root.findtext("name"), kind, active, subnet, gateway, dhcp,
                   bridge.get("name", "") if bridge is not None else "", autostart, tuple(used_by), tuple(running),
                   editable=kind != OTHER, domain=domain.get("name", "") if domain is not None else "", ipv6=ipv6)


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
    elif spec.kind != INTERNAL and spec.subnet:
        _set_ipv4(root, spec, old)
        if spec.domain is not None and spec.domain != (old.domain if old else ""):
            for el in root.findall("domain"):
                root.remove(el)
            if spec.domain:
                ET.SubElement(root, "domain", name=spec.domain, localOnly="yes")
        ipv6 = spec.ipv6 if spec.ipv6 is not None else old.ipv6 if old else ""
        if ipv6 != (old.ipv6 if old else "") or ipv6 and old.kind != spec.kind:
            _set_ipv6(root, spec.kind, ipv6)
    return ET.tostring(root, encoding="unicode")


def _set_ipv4(root, spec, old):
    net = ipaddress.ip_network(spec.subnet)
    if old and old.subnet == spec.subnet:  # se retoca, para no perder las direcciones reservadas
        gateway = spec.gateway or old.gateway
        ip = next(e for e in root.findall("ip") if e.get("family", "ipv4") == "ipv4")
        ip.set("address", gateway)
        ranged = spec.dhcp_range or old.dhcp
    else:
        for el in [e for e in root.findall("ip") if e.get("family", "ipv4") == "ipv4"]:
            root.remove(el)
        gateway = spec.gateway or str(net[1])
        ip = ET.SubElement(root, "ip", address=gateway, netmask=str(net.netmask))
        ranged = spec.dhcp_range
    dhcp = ip.find("dhcp")
    if not spec.dhcp:
        if dhcp is not None:
            ip.remove(dhcp)
        return
    dhcp = dhcp if dhcp is not None else ET.SubElement(ip, "dhcp")
    el = dhcp.find("range")
    if el is None:
        el = ET.Element("range")
        dhcp.insert(0, el)
    start, end = ranged or automatic_range(spec.subnet, gateway)
    el.set("start", start)
    el.set("end", end)


def _set_ipv6(root, kind, ipv6):
    for el in [e for e in root.findall("ip") if e.get("family") == "ipv6"]:
        root.remove(el)
    forward = root.find("forward")
    nat = forward.find("nat") if forward is not None else None
    if ipv6:
        ET.SubElement(root, "ip", family="ipv6", address=str(ipaddress.ip_network(ipv6)[1]), prefix="64")
        if kind == NAT:  # sin esto saldría a internet con direcciones privadas, que no vuelven
            (nat if nat is not None else ET.SubElement(forward, "nat")).set("ipv6", "yes")
    elif nat is not None:
        nat.attrib.pop("ipv6", None)


# --- API de Docker --------------------------------------------------------------------
def parse_docker(uri, data, used_by=(), running=()) -> Network:
    configs = (data.get("IPAM") or {}).get("Config") or []
    config = next((c for c in configs if ":" not in c.get("Subnet", "")), {})
    ipv6 = next((c["Subnet"] for c in configs if ":" in c.get("Subnet", "")), "")
    driver, options = data.get("Driver", ""), data.get("Options") or {}
    kind = INTERNAL if data.get("Internal") else NAT if driver == "bridge" else OTHER
    device = options.get("com.docker.network.bridge.name") or (f"br-{data['Id'][:12]}" if driver == "bridge" else "")
    builtin = data["Name"] in ("bridge", "host", "none", "podman")
    return Network(uri, data["Id"], data["Name"], kind, True, config.get("Subnet", ""), config.get("Gateway", ""),
                   None, device, True, tuple(used_by), tuple(running), builtin, editable=not docker_fixed(data),
                   group=(data.get("Labels") or {}).get("com.docker.compose.project", ""), ipv6=ipv6, pool=config.get("IPRange", ""))


def docker_fixed(data) -> str:
    """Por qué no se puede cambiar, o vacío. Cambiarla es crearla de nuevo."""
    if data["Name"] in ("bridge", "host", "none", "podman"):
        return tr("Docker creates it and needs it.")
    if (data.get("Labels") or {}).get("com.docker.compose.project"):
        return tr("It belongs to a Compose project: change it in its file.")
    if data.get("Driver") != "bridge" or data.get("Scope", "local") != "local":
        return tr("BoxEmu can only change bridge networks.")
    return ""


def docker_edited(data: dict, spec: NetworkSpec) -> dict:
    """Petición para crearla de nuevo con los cambios, sin perder lo que BoxEmu no muestra."""
    body = docker_same(data)
    body["Name"] = spec.name
    body["Internal"] = spec.kind == INTERNAL
    old = parse_docker("", data)
    four, six = ([c for c in body["IPAM"]["Config"] if (":" in c.get("Subnet", "")) is v6] for v6 in (False, True))
    if (spec.subnet, spec.gateway or old.gateway, spec.pool) != (old.subnet, old.gateway, old.pool):
        four = _docker_ipv4(spec)
    if spec.ipv6 is not None and spec.ipv6 != old.ipv6:
        six = [{"Subnet": spec.ipv6}] if spec.ipv6 else []
        body["EnableIPv6"] = bool(spec.ipv6)
    body["IPAM"]["Config"] = four + six
    return body


def _docker_ipv4(spec) -> list[dict]:
    found = {"Subnet": spec.subnet, "Gateway": spec.gateway, "IPRange": spec.pool}
    return [{k: v for k, v in found.items() if v}] if spec.subnet else []


def docker_same(data: dict) -> dict:
    ipam = data.get("IPAM") or {}
    return {"Name": data["Name"], "CheckDuplicate": True, "Driver": data.get("Driver", "bridge"), "Internal": bool(data.get("Internal")),
            "Attachable": bool(data.get("Attachable")), "EnableIPv6": bool(data.get("EnableIPv6")), "Options": dict(data.get("Options") or {}),
            "Labels": dict(data.get("Labels") or {}),
            "IPAM": {"Driver": ipam.get("Driver") or "default", "Options": ipam.get("Options") or {},
                     "Config": [{k: v for k, v in c.items() if v} for c in ipam.get("Config") or []]}}


def endpoint_body(endpoint: dict, container: str, subnets=None) -> tuple[dict, bool]:
    """Lo que hay que conservar al reconectar. subnets: las nuevas; una dirección fija fuera de ellas se quita (True)."""
    fixed = {k: v for k, v in (endpoint.get("IPAMConfig") or {}).items() if v}
    lost = False
    if subnets is not None:
        for key in ("IPv4Address", "IPv6Address"):
            if key in fixed and not any(ipaddress.ip_address(fixed[key]) in ipaddress.ip_network(s, strict=False) for s in subnets):
                fixed.pop(key)
                lost = True
    data = {"IPAMConfig": fixed, "Links": endpoint.get("Links"), "DriverOpts": endpoint.get("DriverOpts"),
            "Aliases": [a for a in endpoint.get("Aliases") or [] if a != container[:12]]}
    return {k: v for k, v in data.items() if v}, lost


def docker_body(spec: NetworkSpec) -> dict:
    body = {"Name": spec.name, "Driver": "bridge", "Internal": spec.kind == INTERNAL, "CheckDuplicate": True}
    config = _docker_ipv4(spec)
    if spec.ipv6:
        body["EnableIPv6"] = True
        config.append({"Subnet": spec.ipv6})
    if config:
        body["IPAM"] = {"Config": config}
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

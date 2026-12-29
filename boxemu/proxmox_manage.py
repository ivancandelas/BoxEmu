"""Administrar las máquinas y contenedores de Proxmox VE: instantáneas, respaldos, clonar, crear, configurar y eliminar. Sin Qt.

`Manage` completa a `ProxmoxHost`, que pone la conexión (`_request`, `_path`, `get`).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from urllib.parse import quote

from .backend import BackendError, Snapshot
from .i18n import tr
from .importer import Cancelled

# Qué privilegio pide cada acción; con varios, hacen falta todos.
NEEDS = {"snapshots": {"VM.Snapshot"}, "backups": {"VM.Backup"}, "clone": {"VM.Clone", "VM.Allocate"}, "delete": {"VM.Allocate"},
         "settings": {"VM.Config.Options"}}
CREATE = {"VM.Allocate", "Datastore.AllocateSpace"}
SNAPSHOTS = ("lvmthin", "zfspool", "rbd", "btrfs", "cephfs", "zfs")  # almacenes que las admiten con cualquier disco
WINDOWS = ("win11", "win10")
SYSTEMS = (("l26", "Linux"), ("win11", "Windows 11 / 2022 / 2025"), ("win10", "Windows 10 / 2016 / 2019"), ("other", tr("Other")))
MODELS = ("virtio", "e1000", "rtl8139", "vmxnet3")
_BUSES = {"scsi": 31, "virtio": 16, "sata": 6, "ide": 4}
_HELD = re.compile(r"(?:scsi|virtio|sata|ide|efidisk|tpmstate|mp|unused)\d+|rootfs|vmstate")  # opciones que guardan un disco
_DRIVE = re.compile(r"(?:scsi|virtio|sata|ide|mp|unused)\d+|rootfs")


@dataclass(frozen=True)
class Drive:
    key: str  # scsi0, mp1, rootfs, unused0; vacío si aún no existe
    volume: str  # «almacén:nombre»; en uno nuevo, solo el almacén
    gib: float = 0
    cd: bool = False
    mount: str = ""  # carpeta donde lo ve un contenedor
    qcow2: bool = False  # al crearlo en una carpeta, para que admita instantáneas

    @property
    def unused(self):
        return self.key.startswith("unused")


@dataclass(frozen=True)
class Nic:
    key: str
    bridge: str
    model: str = "virtio"  # solo máquinas
    ip: str = "dhcp"  # solo contenedores: dhcp, manual, vacío o dirección/máscara
    gateway: str = ""


@dataclass(frozen=True)
class Setup:
    """Lo que se puede cambiar desde BoxEmu; lo demás de la configuración se conserva."""
    name: str
    cpus: int  # 0: sin límite, solo contenedores
    memory: int  # MiB
    autostart: bool = False
    notes: str = ""
    drives: tuple[Drive, ...] = ()
    nics: tuple[Nic, ...] = ()


@dataclass(frozen=True)
class Storage:
    name: str
    content: frozenset
    free: int  # bytes
    kind: str = ""

    @property
    def folder(self) -> bool:
        return self.kind in ("dir", "nfs", "cifs")


@dataclass(frozen=True)
class Place:
    """Lo que ofrece un nodo para crear o configurar."""
    node: str
    storages: tuple[Storage, ...] = ()
    bridges: tuple[str, ...] = ()
    isos: tuple[str, ...] = ()
    templates: tuple[str, ...] = ()

    def keeping(self, what) -> list[Storage]:
        """Para discos, primero los que admiten instantáneas."""
        return sorted((s for s in self.storages if what in s.content), key=lambda s: what in ("images", "rootdir") and s.kind not in SNAPSHOTS)


@dataclass(frozen=True)
class NewGuest:
    node: str
    name: str
    container: bool
    cpus: int
    memory: int  # MiB
    storage: str
    gib: int
    bridge: str
    source: str = ""  # ISO, o plantilla del contenedor
    system: str = "l26"
    efi: bool = False
    spice: bool = False
    qcow2: bool = False
    password: str = ""
    autostart: bool = False
    start: bool = True


@dataclass(frozen=True)
class Backup:
    volume: str
    created: int
    size: int
    notes: str = ""
    protected: bool = False


def host_name(text: str) -> str:
    """Proxmox solo admite nombres como los de un equipo: letras sin acento, números, guiones y puntos."""
    import unicodedata
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"\.{2,}", ".", re.sub(r"[^A-Za-z0-9.]+", "-", plain)).strip("-.")[:63].strip("-.")


def valid_name(text: str) -> bool:
    return len(text) <= 63 and all(re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?", part) for part in text.split("."))


def snapshot_name(title: str, taken=()) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", host_name(title.replace("_", " ")).replace("-", "_"))[:34]
    if not re.match("[A-Za-z]", base) or base.lower() == "current":
        base = f"s_{base}"
    base, name, n = base.rstrip("_"), base.rstrip("_"), 2
    if len(base) < 2:
        base = name = f"{base}_1"
    while name in taken:
        name, n = f"{base}_{n}", n + 1
    return name


def gib(text) -> float:
    """«32G», «512M»; sin unidad son bytes."""
    found = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)", str(text))
    return float(found[1]) * {"": 2**-30, "K": 2**-20, "M": 2**-10, "G": 1, "T": 1024}[found[2]] if found else 0


def _parts(text) -> list[tuple[str, str]]:
    """En orden y sin perder nada; lo que va sin nombre queda en «»."""
    return [(k, v) if eq else ("", k) for k, eq, v in (p.partition("=") for p in str(text).split(","))]


def _join(parts) -> str:
    return ",".join(f"{k}={v}" if k else v for k, v in parts)


def _with(text, **values) -> str:
    """Cambia solo esas opciones; None quita una."""
    parts = [(k, values.pop(k)) if k in values else (k, v) for k, v in _parts(text)]
    return _join((k, v) for k, v in (*parts, *values.items()) if v is not None)


def _in_order(key):
    return re.sub(r"\d+", "", key), int(re.sub(r"\D", "", key) or 0)


def read_setup(config: dict, container: bool) -> Setup:
    drives, nics = [], []
    for key in sorted(config, key=_in_order):
        value = config[key]
        if _DRIVE.fullmatch(key):
            options = dict(_parts(value))
            volume = options.get("") or options.get("file") or options.get("volume", "")
            drives.append(Drive(key, volume, gib(options.get("size", "")), options.get("media") == "cdrom",
                                "/" if key == "rootfs" else options.get("mp", "")))
        elif re.fullmatch(r"net\d+", key):
            parts = _parts(value)
            options = dict(parts)
            model = options.get("model") or next((k for k, v in parts if re.fullmatch(r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", v)), parts[0][0] or parts[0][1])
            nics.append(Nic(key, options.get("bridge", ""), "" if container else model, options.get("ip", "") if container else "", options.get("gw", "")))
    if container:
        cpus = int(config.get("cores", 0))
    else:
        cpus = int(config.get("cores", 1)) * int(config.get("sockets", 1))
    return Setup(config.get("hostname" if container else "name", ""), cpus,
                 int(float(str(config.get("memory", 512)).split(",")[0].removeprefix("current="))),
                 str(config.get("onboot", 0)) == "1", config.get("description", "").rstrip("\n"), tuple(drives), tuple(nics))


def problem(new: Setup, container: bool) -> str:
    """Por qué no se puede guardar; vacío si se puede."""
    if new.name and not valid_name(new.name):
        return tr("The name can only have letters without accents, numbers, hyphens and dots.")
    if container:
        mounts = [d.mount for d in new.drives if not d.unused]
        if any(not m.startswith("/") or "," in m for m in mounts):
            return tr("Type where the container will see each disk, for example /mnt/data.")
        if len(set(mounts)) < len(mounts):
            return tr("Two disks cannot use the same folder.")
        if any(n.ip not in ("", "dhcp", "manual") and not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}/\d{1,2}", n.ip) for n in new.nics):
            return tr("The address looks like 192.168.1.20/24, or dhcp.")
    return ""


def _free_key(prefix, limit, used) -> str:
    key = next((f"{prefix}{i}" for i in range(limit) if f"{prefix}{i}" not in used), "")
    if not key:
        raise BackendError(tr("There is no room for more disks or adapters."))
    used.add(key)
    return key


def changes(config: dict, new: Setup, container: bool) -> tuple[list[str], dict, list[tuple[str, int]]]:
    """(discos sin usar que se borran, valores que se envían, [(disco, GiB que tendrá)])."""
    old, values, gone, grown = read_setup(config, container), {}, [], []
    if new.name != old.name:
        values["hostname" if container else "name"] = new.name
    if new.cpus != old.cpus:
        sockets = int(config.get("sockets", 1))
        if container and not new.cpus:
            gone.append("cores")
        elif container or not new.cpus % sockets:
            values["cores"] = new.cpus if container else new.cpus // sockets
        else:
            values |= {"cores": new.cpus, "sockets": 1}
    if new.memory != old.memory:
        values["memory"] = new.memory
        if int(config.get("balloon", 0)) > new.memory:
            values["balloon"] = new.memory
    if new.autostart != old.autostart:
        values["onboot"] = int(new.autostart)
    if new.notes != old.notes:
        values["description"] = new.notes
    before, kept, used = {d.key: d for d in old.drives}, {d.key for d in new.drives}, set(config)
    # Un disco sin usar que se conecta sigue siendo el mismo: no se borra.
    connected = {d.volume for d in new.drives if not d.key}
    erased = [d.key for d in old.drives if d.unused and d.key not in kept and d.volume not in connected]
    gone += [d.key for d in old.drives if not d.unused and d.key not in kept]
    hard = next((d.key for d in old.drives if not d.cd and not d.unused), "scsi0")
    bus = re.sub(r"\d+", "", hard)
    for d in new.drives:
        was = before.get(d.key)
        if was is None:
            key = _free_key("mp", 256, used) if container else _free_key(bus, _BUSES.get(bus, 4), used)
            values[key] = (d.volume if ":" in d.volume else f"{d.volume}:{d.gib:g}") + (
                f",mp={d.mount}" if container else ",format=qcow2" if d.qcow2 else "")
            continue
        if d.cd and d.volume != was.volume:
            values[d.key] = f"{d.volume or 'none'},media=cdrom"
        elif container and d.mount != was.mount and d.key != "rootfs":
            values[d.key] = _with(config[d.key], mp=d.mount)
        if not d.cd and not d.unused and d.gib > was.gib:
            grown.append((d.key, int(d.gib)))
    cards, kept = {n.key: n for n in old.nics}, {n.key for n in new.nics}
    gone += [n.key for n in old.nics if n.key not in kept]
    for n in new.nics:
        was = cards.get(n.key)
        if n == was:
            continue
        address = {"ip": n.ip or None, "gw": n.gateway if n.gateway and n.ip not in ("", "dhcp", "manual") else None}
        if was is None:
            key = _free_key("net", 32, used)
            values[key] = _with(f"name=eth{key[3:]},bridge={n.bridge},firewall=1,type=veth", **address) if container else \
                f"{n.model},bridge={n.bridge},firewall=1"
        elif container:
            values[n.key] = _with(config[n.key], bridge=n.bridge or None, **address)
        else:  # el modelo es el nombre de la opción que lleva la dirección MAC
            parts = [(n.model if k == was.model else k, n.model if not k and v == was.model else v) for k, v in _parts(config[n.key])]
            values[n.key] = _with(_join(parts), bridge=n.bridge or None)
    if gone:
        values["delete"] = ",".join(gone)
    return erased, values, grown


def creation(new: NewGuest, vmid: str, modern=True) -> dict:
    """Lo que se envía para crearla. modern: Proxmox 8 o posterior."""
    values = {"vmid": vmid, "cores": new.cpus, "memory": new.memory, "onboot": int(new.autostart)}
    if new.container:
        values |= {"hostname": new.name, "ostemplate": new.source, "rootfs": f"{new.storage}:{new.gib}", "swap": 512, "unprivileged": 1,
                   "features": "nesting=1", "password": new.password}
        if new.bridge:
            values["net0"] = f"name=eth0,bridge={new.bridge},firewall=1,ip=dhcp,type=veth"
        return values
    windows, disk = new.system in WINDOWS, f"{new.storage}:{new.gib}" + (",format=qcow2" if new.qcow2 else "")
    # El instalador de Windows no trae los controladores virtio: sin esto no vería el disco ni la red.
    key = "sata0" if windows else "scsi0"
    values |= {"name": new.name, "ostype": new.system, "scsihw": "virtio-scsi-single", "agent": 1, key: f"{disk},discard=on" + ("" if windows else ",iothread=1"),
               "cpu": "x86-64-v2-AES" if modern else "kvm64", "ide2": f"{new.source or 'none'},media=cdrom",
               "boot": f"order={key};ide2" + (";net0" if new.bridge else "")}
    if new.bridge:
        values["net0"] = f"{'e1000' if windows else 'virtio'},bridge={new.bridge},firewall=1"
    if new.efi or new.system == "win11":
        values |= {"bios": "ovmf", "machine": "q35", "efidisk0": f"{new.storage}:1,efitype=4m,pre-enrolled-keys=1"}
    if new.system == "win11":
        values["tpmstate0"] = f"{new.storage}:1,version=v2.0"
    if new.spice:
        values |= {"vga": "qxl", "usb0": "spice", "audio0": "device=ich9-intel-hda,driver=spice"}
    return values


class Manage:
    PATIENCE = 180  # lo que Proxmox hace antes de contestar, como reservar un disco

    # --- Tareas -----------------------------------------------------------------------
    def _slow(self, method, path, **values):
        conn = self._connect(self.PATIENCE)
        try:
            return self._request(method, path, conn, **values)
        finally:
            conn.close()

    def _follow(self, task, progress=None, cancelled=None, patience=None):
        """Proxmox contesta enseguida con el número de una tarea: aquí se espera a saber si salió bien. Sin patience, hasta que acabe."""
        if not str(task or "").startswith("UPID:"):
            return  # se hizo al momento
        path = f"/nodes/{quote(task.split(':')[1], safe='')}/tasks/{quote(task, safe='')}"
        end, seen, asked = patience and time.monotonic() + patience, 0, False
        while end is None or time.monotonic() < end:
            now = self._request("GET", f"{path}/status")
            if now["status"] == "stopped":
                result = now.get("exitstatus", "OK")
                if asked and result != "OK":
                    raise Cancelled
                if result != "OK" and not result.startswith("WARNINGS"):
                    raise BackendError("\n".join([result, *self._why(path)]))
                return
            if cancelled and cancelled() and not asked:
                asked = True
                self._request("DELETE", path)
            if progress:
                lines = self._request("GET", f"{path}/log", start=seen, limit=500)
                seen += len([line for line in lines if line.get("t") != "no content"])
                for line in reversed(lines):
                    if found := re.search(r"(\d+(?:\.\d+)?) ?%", line.get("t", "")):
                        progress(min(100, float(found[1])))
                        break
            time.sleep(0.4 if end else 1)

    def _touched(self, uuid):
        """Que la próxima consulta lea su configuración y su estado de verdad."""
        self._configs.pop(uuid, None)
        self._watch[uuid] = time.monotonic() + 30

    def _numbered(self, make) -> str:
        """make(número) crea algo y devuelve su tarea. Otro puede ocupar el número entre que se pide y se usa: entonces se prueba con el siguiente."""
        for last in (False, False, True):
            fresh = str(self._request("GET", "/cluster/nextid"))
            try:
                make(fresh)
            except BackendError as exc:
                if last or not re.search(rf"\b{fresh}\b.*already exists|already exists.*\b{fresh}\b", str(exc)):
                    raise
            else:
                self._touched(fresh)
                return fresh

    # --- Instantáneas -----------------------------------------------------------------
    def snapshots(self, uuid) -> list[Snapshot]:
        found = self._request("GET", self._path(self.get(uuid), "/snapshot"))
        now = next((s.get("parent", "") for s in found if s["name"] == "current"), "")
        return [Snapshot(s["name"], s.get("parent", ""), (s.get("description") or "").strip(), s.get("snaptime", 0),
                         "running" if s.get("vmstate") else "disks", s["name"] == now) for s in
                sorted(found, key=lambda s: s.get("snaptime", 0)) if s["name"] != "current"]

    def snapshot_limit(self, config) -> str:
        return ""

    running_snapshot_limit = snapshot_limit

    def take_snapshot(self, uuid, title, description="", memory=False):
        """Proxmox no admite espacios ni acentos en el nombre: lo que se escribió queda al principio de la descripción."""
        guest = self.get(uuid)
        name = snapshot_name(title, {s.name for s in self.snapshots(uuid)})
        values = {"snapname": name, "description": "\n".join(filter(None, (title if title != name else "", description)))}
        if memory and not guest.container:
            values["vmstate"] = 1
        try:
            self._follow(self._request("POST", self._path(guest, "/snapshot"), **values))
        except BackendError as exc:
            if "snapshot feature is not available" not in str(exc):
                raise
            raise BackendError(tr("The storage of its disks does not allow snapshots. LVM-thin, ZFS, Btrfs and Ceph do and, for machines, also qcow2 "
                                  "disks. You can still make backups.")) from None

    def restore_snapshot(self, uuid, name):
        self._follow(self._request("POST", self._path(self.get(uuid), f"/snapshot/{quote(name, safe='')}/rollback")))
        self._touched(uuid)

    def delete_snapshot(self, uuid, name):
        self._follow(self._request("DELETE", self._path(self.get(uuid), f"/snapshot/{quote(name, safe='')}")))

    # --- Respaldos --------------------------------------------------------------------
    def backups(self, uuid) -> tuple[list[Storage], list[Backup]]:
        """(almacenes donde se puede respaldar, respaldos de esa máquina, el último primero)."""
        node = self.get(uuid).node
        places, found = self._storages(node, "backup"), []
        for place in places:
            for b in self._request("GET", self._storage(node, place.name), content="backup", vmid=uuid):
                found.append(Backup(b["volid"], b.get("ctime", 0), b.get("size", 0), (b.get("notes") or "").strip(), bool(b.get("protected"))))
        return places, sorted(set(found), key=lambda b: -b.created)

    @staticmethod
    def _storage(node, name, volume="") -> str:
        return f"/nodes/{quote(node, safe='')}/storage/{quote(name, safe='')}/content" + (f"/{quote(volume, safe='')}" if volume else "")

    def back_up(self, uuid, storage, notes="", stop=False, progress=None, cancelled=None):
        """Encendida, se copia mientras sigue funcionando; stop la apaga antes y la vuelve a encender."""
        guest = self.get(uuid)
        values = {"vmid": uuid, "storage": storage, "mode": "stop" if stop else "snapshot", "compress": "zstd"}
        if notes:
            values["notes-template"] = notes.replace("\\", "\\\\").replace("\n", "\\n").replace("{{", "{ {")
        self._follow(self._request("POST", f"/nodes/{quote(guest.node, safe='')}/vzdump", **values), progress, cancelled)

    def delete_backup(self, uuid, volume):
        node = self.get(uuid).node
        self._follow(self._request("DELETE", self._storage(node, volume.partition(":")[0], volume)))

    def restore_backup(self, uuid, volume, fresh=False, progress=None, cancelled=None) -> str:
        """Sobre la misma, que pierde lo que tiene ahora, o en una nueva. Devuelve cuál quedó."""
        guest = self.get(uuid)
        values = {"unique": 1} if fresh else {"force": 1}
        if guest.container:  # sin decirle el almacén, Proxmox usaría «local», que no suele admitir discos
            root = self._request("GET", self._path(guest, "/config")).get("rootfs", "")
            values |= {"ostemplate": volume, "restore": 1, "storage": root.partition(":")[0]}
        else:
            values["archive"] = volume

        def make(target):
            self._follow(self._request("POST", f"/nodes/{quote(guest.node, safe='')}/{'lxc' if guest.container else 'qemu'}", vmid=target, **values),
                         progress, cancelled)
        if fresh:
            return self._numbered(make)
        make(uuid)
        self._touched(uuid)
        return uuid

    # --- Clonar y eliminar ------------------------------------------------------------
    def linked_clone_problem(self, uuid) -> str:
        return "" if self._request("GET", self._path(self.get(uuid), "/config")).get("template") else tr("Proxmox only makes linked clones of templates.")

    def clone(self, uuid, name, progress=None, cancelled=None, full=True) -> str:
        guest = self.get(uuid)
        return self._numbered(lambda fresh: self._follow(self._request("POST", self._path(guest, "/clone"), newid=fresh, full=int(full), **{
            "hostname" if guest.container else "name": host_name(name)}), progress, cancelled))

    def linked_clone(self, uuid, name) -> str:
        return self.clone(uuid, name, full=False)

    def removable_disks(self, uuid) -> list[str]:
        return []  # Proxmox borra siempre los suyos con la máquina

    def delete(self, uuid, everything=False, name=""):
        """name: el que tenía al ir a la papelera. Proxmox reutiliza los números, y con ese podría haber ya otra máquina."""
        guest = self.look(uuid)
        if name and guest.name != name:
            raise BackendError(tr("Number {id} is now another machine, “{name}”. It was not deleted.", id=uuid, name=guest.name))
        self._follow(self._request("DELETE", self._path(guest), purge=1))
        self._configs.pop(uuid, None)

    # --- Configurar -------------------------------------------------------------------
    def _storages(self, node, content="") -> list[Storage]:
        found = self._request("GET", f"/nodes/{quote(node, safe='')}/storage", enabled=1, **({"content": content} if content else {}))
        return [Storage(s["storage"], frozenset(s.get("content", "").split(",")), s.get("avail", 0), s.get("type", "")) for s in
                sorted(found, key=lambda s: s["storage"]) if s.get("active", 1)]

    def place(self, node) -> Place:
        storages = self._storages(node)
        files = {"iso": [], "vztmpl": []}
        for s in storages:
            for kind, names in files.items():
                if kind in s.content:
                    names += [f["volid"] for f in self._request("GET", self._storage(node, s.name), content=kind)]
        try:
            bridges = [b["iface"] for b in self._request("GET", f"/nodes/{quote(node, safe='')}/network", type="any_bridge")]
        except BackendError:  # sin permiso para verlos: el que trae Proxmox de fábrica
            bridges = ["vmbr0"]
        return Place(node, tuple(storages), tuple(sorted(bridges)), tuple(sorted(files["iso"])), tuple(sorted(files["vztmpl"])))

    def nodes(self) -> list[str]:
        return sorted(n["node"] for n in self._request("GET", "/nodes") if n.get("status") == "online")

    def configuration(self, uuid) -> tuple[dict, Place]:
        """La que tendrá al encenderla, con lo que ya se cambió y aún no se aplica."""
        guest = self.get(uuid)
        return self._request("GET", self._path(guest, "/config")), self.place(guest.node)

    def reconfigure(self, uuid, config, new: Setup) -> bool:
        """config: la que se leyó al abrir la ventana. True si algo queda pendiente de apagarla y encenderla."""
        guest = self.get(uuid)
        erased, values, grown = changes(config, new, guest.container)
        path, digest = self._path(guest, "/config"), {"digest": config["digest"]} if "digest" in config else {}
        # Las máquinas contestan con una tarea; los contenedores, al terminar.
        method = "PUT" if guest.container else "POST"
        try:
            if values:
                self._follow(self._slow(method, path, **values, **digest))
                digest = {}  # ya cambió, y fue por esto
            for key, size in grown:
                self._follow(self._slow("PUT", self._path(guest, "/resize"), disk=key, size=f"{size}G"))
            if erased:
                self._follow(self._slow(method, path, delete=",".join(erased), **digest))
        finally:
            self._touched(uuid)
        return any("pending" in p or p.get("delete") for p in self._request("GET", self._path(guest, "/pending")) or ())

    # --- Discos -----------------------------------------------------------------------
    disk_form = "proxmox"  # qué formulario usa «Discos e imágenes»

    def _held(self, conn, guests) -> dict[str, list[tuple[dict, str]]]:
        """{«almacén:nombre»: [(máquina, opción)]} con lo de ahora y lo que tendrá al reiniciarse."""
        held = {}
        for g in guests:
            try:
                rows = self._request("GET", f"/nodes/{quote(g['node'], safe='')}/{g['type']}/{g['vmid']}/pending", conn)
            except BackendError:  # su nodo no contesta: sus discos salen como suyos por el número que llevan
                conn.close()
                continue
            for row in rows:
                for value in {str(row.get("value", "")), str(row.get("pending", ""))} if _HELD.fullmatch(row["key"]) else ():
                    options = dict(_parts(value))
                    volume = options.get("") or options.get("file") or options.get("volume", "")
                    if ":" in volume and options.get("media") != "cdrom":
                        held.setdefault(volume, []).append((g, row["key"], gib(options.get("size", ""))))
        return held

    def _volumes(self) -> dict[str, dict]:
        """{«nodo|almacén:nombre»: lo que se sabe}. En un almacén local, el mismo nombre en otro nodo es otro disco."""
        conn, found = self._connect(), {}
        try:
            resources = self._request("GET", "/cluster/resources", conn)
            guests = [r for r in resources if r["type"] in ("qemu", "lxc")]
            stores = sorted((r for r in resources if r["type"] == "storage"), key=lambda r: r["node"])
            shared = {r["storage"]: r["node"] for r in reversed(stores) if r.get("shared") and r.get("status", "available") == "available"}
            by_node = {}
            for g in guests:
                by_node.setdefault(g["node"], []).append(g)
            for node, mine in by_node.items():
                for volume, holders in self._held(conn, mine).items():
                    where = shared.get(volume.partition(":")[0], node)
                    known = found.setdefault(f"{where}|{volume}", {"held": [], "size": 0, "used": -1, "shared": volume.partition(":")[0] in shared})
                    known["held"] += [h[:2] for h in holders]
                    known["size"] = max(known["size"], *(int(h[2] * 2**30) for h in holders))
            numbers = {str(g["vmid"]): g for g in guests}
            for r in stores:
                name, node = r["storage"], r["node"]
                if not {"images", "rootdir"} & set(r.get("content", "").split(",")) or r.get("status", "available") != "available" or shared.get(name, node) != node:
                    continue
                try:
                    items = self._request("GET", self._storage(node, name), conn)
                except BackendError:  # sin permiso para verlo: queda lo que dicen las máquinas
                    conn.close()
                    continue
                for item in items:
                    if item.get("content") in ("images", "rootdir"):
                        known = found.setdefault(f"{node}|{item['volid']}", {"held": [], "size": 0, "used": -1, "shared": name in shared})
                        known |= {"size": item.get("size") or known["size"], "used": item.get("used") or -1, "format": item.get("format", ""),
                                  "number": str(item.get("vmid") or ""), "owner": numbers.get(str(item.get("vmid")))}
        finally:
            conn.close()
        return found

    def media(self) -> list:
        """Los discos de sus máquinas y los que quedaron sueltos. Lo que no está claro cuenta como usado."""
        from .media import DISK, Medium
        found = []
        for key, v in self._volumes().items():
            volume = key.partition("|")[2]
            store, _, name = volume.partition(":")
            using = [(g, k) for g, k in v["held"] if not k.startswith("unused")]
            if "cloudinit" in name or "-state-" in name or using and v["size"] < 16 * 2**20:
                continue  # apoyos de la máquina: arranque UEFI, TPM y estados guardados
            if not v["held"] and v.get("owner"):  # de una instantánea, o de una máquina que no se pudo leer
                using = [(v["owner"], "")]
            title = lambda g: g.get("name") or str(g["vmid"])
            found.append(Medium(DISK, self.uri, key, name.rpartition("/")[2], store, v["used"], v["size"], v.get("format", ""),
                                tuple(sorted({title(g) for g, _ in using})),
                                spare="" if using else ", ".join(sorted({title(g) for g, _ in v["held"]})), grows=any(k and k not in ("vmstate",) and not k.startswith(("efidisk", "tpmstate")) and not g.get("template") for g, k in using)))
        return found

    def disk_targets(self) -> tuple[list, dict[str, list[Storage]]]:
        """(máquinas a las que se puede poner un disco, {nodo: almacenes})"""
        vms, stores = [v for v in self.list_vms() if "settings" in v.can], {}
        for node in sorted({v.node for v in vms}):
            try:
                stores[node] = self._storages(node)
            except BackendError:  # apagado o sin permiso
                continue
        return [v for v in vms if v.node in stores], stores

    def _volume(self, key) -> dict:
        found = self._volumes().get(key)
        if not found:
            raise BackendError(tr("The disk no longer exists."))
        return found

    def delete_medium(self, _kind, key):
        """Solo los que no usa nadie: los que una máquina tiene sin conectar, o los que dejó una que ya no existe."""
        v, (node, _, volume) = self._volume(key), key.partition("|")
        if any(not k.startswith("unused") for _, k in v["held"]) or not v["held"] and v.get("owner"):
            raise BackendError(tr("A machine or container is using it."))
        if v["held"]:  # así Proxmox comprueba además que no lo necesite una instantánea
            for g, option in v["held"]:
                path = f"/nodes/{quote(g['node'], safe='')}/{g['type']}/{g['vmid']}/config"
                now = self._request("GET", path)
                if dict(_parts(now.get(option, ""))).get("") != volume:
                    raise BackendError(tr("It changed in the meantime. It was not deleted."))
                try:
                    self._follow(self._slow("PUT" if g["type"] == "lxc" else "POST", path, delete=option, digest=now["digest"]))
                except BackendError as exc:
                    if "still in use" not in str(exc):
                        raise
                    raise BackendError(tr("A snapshot of “{name}” needs it. Delete the snapshot first.", name=g.get("name") or g["vmid"])) from None
                self._touched(str(g["vmid"]))
            return
        number = v.get("number")
        if v["shared"]:
            raise BackendError(tr("It is on a shared storage, and a machine of another cluster could be using it. Delete it from Proxmox."))
        try:
            # El token puede no ver todas las máquinas; si el número está ocupado, esto falla.
            free = number and str(self._request("GET", "/cluster/nextid", vmid=number)) == number
        except BackendError:
            free = False
        if not free:
            raise BackendError(tr("It belongs to machine {id}, which this token cannot see. It was not deleted.", id=number or "?"))
        self._follow(self._slow("DELETE", self._storage(node, volume.partition(":")[0], volume)))

    def resize_disk(self, key, gib):
        v = self._volume(key)
        if gib * 2**30 <= v["size"]:
            raise BackendError(tr("A disk can only be enlarged."))
        g, option = next(iter(self._connected(v)), (None, ""))
        if not g:
            raise BackendError(tr("Only disks connected to a machine can be enlarged."))
        self._follow(self._slow("PUT", f"/nodes/{quote(g['node'], safe='')}/{g['type']}/{g['vmid']}/resize", disk=option, size=f"{gib}G"))
        self._touched(str(g["vmid"]))

    def edit_disk(self, key, storage="", gib=0, progress=None, cancelled=None) -> str:
        """Lo agranda o lo lleva a otro almacén del mismo nodo; su máquina lo sigue teniendo. Devuelve dónde quedó."""
        if gib:
            self.resize_disk(key, gib)
        node, _, volume = key.partition("|")
        if not storage or storage == volume.partition(":")[0]:
            return key
        using = self._connected(self._volume(key))
        if len(using) != 1:
            raise BackendError(tr("Only disks connected to a single machine can be moved."))
        (g, option), = using
        name, box = g.get("name") or g["vmid"], g["type"] == "lxc"
        if box and self._running(g):
            raise BackendError(tr("“{name}” has to be shut down first.", name=name))
        before = set(self._volumes())
        try:
            self._follow(self._slow("POST", f"/nodes/{quote(g['node'], safe='')}/{g['type']}/{g['vmid']}/{'move_volume' if box else 'move_disk'}",
                                    **{"volume" if box else "disk": option}, storage=storage, delete=1), progress, cancelled)
        except BackendError as exc:
            if "snapshot" not in str(exc):
                raise
            raise BackendError(tr("A snapshot of “{name}” needs it. Delete the snapshot first.", name=name)) from None
        finally:
            self._touched(str(g["vmid"]))
        return next((k for k in set(self._volumes()) - before if k.partition("|")[2].startswith(f"{storage}:")), "")

    def _running(self, g) -> bool:
        """Se pregunta al momento: el resumen del clúster va hasta 10 s atrasado."""
        now = self._request("GET", f"/nodes/{quote(g['node'], safe='')}/{g['type']}/{g['vmid']}/status/current") or {}
        return now.get("status", g.get("status")) == "running"

    def _connected(self, v) -> list[tuple[dict, str]]:
        """Una vez cada una, aunque tenga cambios pendientes y salga dos."""
        return list({(g["vmid"], k): (g, k) for g, k in v["held"] if not k.startswith(("unused", "efidisk", "tpmstate", "vmstate"))}.values())

    def unplug_disk(self, key) -> str:
        """Lo quita de su máquina, que lo conserva sin usar. Devuelve un aviso si no será hasta apagarla."""
        using = self._connected(self._volume(key))
        if not using:
            raise BackendError(tr("It is not connected to a machine."))
        waiting = ""
        for g, option in using:
            if option == "rootfs":
                raise BackendError(tr("It is the main disk of the container “{name}”, which cannot be without it.", name=g.get("name") or g["vmid"]))
            path = f"/nodes/{quote(g['node'], safe='')}/{g['type']}/{g['vmid']}"
            now = self._request("GET", f"{path}/config")
            if key.partition("|")[2] not in dict(_parts(now.get(option, ""))).values():
                raise BackendError(tr("It changed in the meantime. It was not disconnected."))
            self._follow(self._slow("PUT" if g["type"] == "lxc" else "POST", f"{path}/config", delete=option, digest=now["digest"]))
            self._touched(str(g["vmid"]))
            if any(p["key"] == option and p.get("delete") for p in self._request("GET", f"{path}/pending")):
                waiting = tr("“{name}” is running: the disk will be disconnected when you shut it down.", name=g.get("name") or g["vmid"])
        return waiting

    def duplicate_disk(self, key, uuid, storage, qcow2=False, progress=None, cancelled=None) -> str:
        """La copia queda conectada a la máquina uuid: en Proxmox no hay discos sueltos."""
        v, (node, _, volume) = self._volume(key), key.partition("|")
        owners, target = [g for g, _ in v["held"]] or [g for g in (v.get("owner"),) if g], self.get(uuid)
        if target.container or any(g["type"] == "lxc" for g in owners):
            raise BackendError(tr("Proxmox does not copy the disks of containers. Clone the whole container."))
        if on := [g.get("name") or str(g["vmid"]) for g in owners if self._running(g)]:
            raise BackendError(tr("“{name}” has to be shut down first.", name=", ".join(sorted(set(on)))))
        if target.node != node and not v["shared"]:
            raise BackendError(tr("The disk is on another node of the cluster."))
        path = self._path(target, "/config")
        config = self._request("GET", path)
        setup, before = read_setup(config, False), set(self._volumes())
        source = Drive("", f"{storage}:0,import-from={volume}", 0, qcow2=qcow2)
        _, values, _ = changes(config, replace(setup, drives=(*setup.drives, source)), False)
        try:
            self._follow(self._slow("POST", path, digest=config["digest"], **values), progress, cancelled)
        finally:
            self._touched(uuid)
        return next(iter(set(self._volumes()) - before), "")

    def new_disk(self, uuid, storage, gib, mount="", qcow2=False) -> str:
        """En Proxmox cada disco es de una máquina: se crea ya conectado."""
        guest = self.get(uuid)
        config = self._request("GET", self._path(guest, "/config"))
        setup, before = read_setup(config, guest.container), set(self._volumes())
        new = replace(setup, drives=(*setup.drives, Drive("", storage, gib, mount=mount, qcow2=qcow2)))
        if said := problem(new, guest.container):
            raise BackendError(said)
        self.reconfigure(uuid, config, new)
        return next(iter(set(self._volumes()) - before), "")

    # --- Crear ------------------------------------------------------------------------
    def create(self, new: NewGuest, progress=None, cancelled=None) -> str:
        major = int(str(self._request("GET", "/version").get("version", "8")).split(".")[0])
        uuid = self._numbered(lambda fresh: self._follow(self._slow(
            "POST", f"/nodes/{quote(new.node, safe='')}/{'lxc' if new.container else 'qemu'}", **creation(new, fresh, major >= 8)), progress, cancelled))
        if new.start:
            self.start(uuid)
        return uuid

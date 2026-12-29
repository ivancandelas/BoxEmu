# BoxEmu

[Español](README.es.md)

A desktop app in the style of VirtualBox / VMware Player to control what runs on your computer:
QEMU/KVM machines through **libvirt**, **Docker** and **Podman** containers, **VirtualBox** machines
LXC containers with **Incus**, the machines of a **Proxmox VE** server, and standalone QEMU processes. It also manages Xen, bhyve or LXC through libvirt if you already use them.
Not affiliated with Oracle, VMware, Docker or Proxmox.

Author: Ivan Candelas. Sponsored by Nexus Core.

![BoxEmu main window with virtual machines and containers](assets/boxemu-en.png)

## Install

Download the package from [Releases](https://github.com/ivancandelas/BoxEmu/releases) (x86_64):

- **Ubuntu 24.04 or later, Debian 13:** `sudo apt install ./boxemu_*_amd64.deb`
- **Other distributions:** `chmod +x BoxEmu-*.AppImage` and open it. It uses Python 3.10 or later,
  libvirt and QEMU from your system; “Check computer” tells you what is missing.
- **Windows:** unzip `BoxEmu-*-windows-x64.zip` and open `BoxEmu.exe`. See [Windows](#windows).
- **Mac with an Apple chip:** open `BoxEmu-*-macos-arm64.dmg` and drag BoxEmu to Applications. See [macOS](#macos).

## Run from source

    sudo apt install python3-libvirt libvirt-daemon-system qemu-system-x86 swtpm ovmf
    sudo apt install python3-gi gir1.2-spiceclientgtk-3.0 virt-viewer   # machine window
    pip install --user PySide6
    python3 -m boxemu                       # saved connections
    python3 -m boxemu -c qemu:///session    # a single connection
    python3 -m boxemu --check               # check the computer in the terminal
    python3 -m boxemu --launcher install    # add it to the applications menu

The first time, “Check computer” opens and tells you what is missing and how to fix it on your
system. Later you can find it in the Help menu.

BoxEmu asks whether you want to be told about new versions. Only if you accept does it ask GitHub, once a day and without
sending anything about you or your machines. With the
AppImage, the notice can also update it when you ask: it downloads the new one, checks it and replaces the file. With the
.deb package or the source code it tells you how. You can change it, or check at any time, in the Help menu.

Machines in `qemu:///session` keep their disks in `~/BoxEmu VMs` (pool `boxemu`, created with the
first machine). `qemu:///system` uses an existing pool.

Docker and Podman containers appear in the same list, grouped by Compose project: start, stop,
pause, restart, terminal, log and usage. Each machine or container has a colored label with its type
(KVM, QEMU, Docker, LXC…). Docker requires your user to have permission; Podman, enabling
`podman.socket`.

LXC containers are complete systems that share your computer's kernel and keep what you install in them. With
[Incus](https://linuxcontainers.org/incus/) installed, “New LXC container…” lists the systems published by the Linux Containers
project (Debian, Ubuntu, Fedora, Alpine, Arch…), downloads the one you choose and starts it. Its processors, memory, ports and shared
folders can be changed while it runs. Help → Check computer says how to install Incus and give your user permission.

In a Docker or Podman container's Settings, the name, memory, processors and automatic restart change immediately.
Changing anything else (image, ports, volumes, variables, network, user, health check, graphics card) recreates it, and the previous one
stays in the trash; for
Compose containers they are only shown, because they are changed in the Compose file.

The “Containers” menu gathers the rest of the Docker work:

- **Compose projects**: create one, edit its files and `.env` (checked before saving), apply them, rebuild, delete its containers,
  remove those of services no longer in the file, and read the log of all its services together.
- **Updates**: see which containers have a newer image for the same tag and update the ones you choose, keeping their volumes and options.
- **Free up space**: what no container uses and how much it takes up, with nothing selected for you.
- **Build** an image from a Dockerfile, **upload** it, and sign in to **private registries**.

A container's “Diagnosis” tab says in plain words why it stopped, whether it is healthy, what it is running and what it wrote outside its
volumes. “Files…” browses it and copies files in and out; in “Disks and images”, the same for a volume, which can also be backed up to a
`.tar.gz` and restored into a new one. When creating a container you can paste a `docker run` command: BoxEmu fills in the form and
says what it does not apply. Podman pods appear as a group that is started, shut down or deleted as a whole. File → Add connection also reaches Docker on another computer over SSH.
File → Connections lists them all with their status, and there you can edit (address, token or secret), rename, reorder, check or remove each one.

File → Add connection → Proxmox VE shows the virtual machines and LXC containers of all the nodes of a server or cluster, with their
usage, details and latest tasks. It starts, shuts down, creates, configures, clones and deletes them, and makes their snapshots and
backups, depending on the permissions you give it. It uses an API token, which is kept in the system
keyring; the window shows how to create one with few permissions, or one that can only look. If the server has its own certificate,
as Proxmox does by default, you check its fingerprint once and BoxEmu warns you if it changes.
The display of the machines (VNC or SPICE) and the console of the containers open in BoxEmu's own window, always encrypted; “Open in
browser” takes you to any machine in the web page of Proxmox.
The steps are in [Proxmox VE](#proxmox-ve).

VirtualBox machines are started, paused, saved and shut down from BoxEmu; their settings are changed
in VirtualBox. A QEMU started by hand also appears: it can always be terminated and, with
`-qmp unix:control.sock,server,nowait`, also paused, restarted and shut down.

When creating, a “Recommended” panel explains what suits you. For machines it recognizes the ISO with
`osinfo-db` (`gir1.2-libosinfo-1.0`) and adapts to your computer; for containers it suggests ports,
volumes and limits based on the image, which you can search for on Docker Hub.

The “DOS / FreeDOS” system creates a machine like those of the nineties: IDE disk, floppy drive, Sound Blaster 16 and AMD
PCnet network. It installs from an ISO, which is recognized if it is FreeDOS, or from a floppy image; with several
floppies, change them in the machine's window (Devices → Optical drives). After installing from a CD, eject it, or the
machine will start from it again. If a game draws slowly, as the original Doom does, try “Emulate the processor” in
Settings → System, or a version that uses another video mode, such as FastDoom.

Old Windows versions have their own systems, with devices they already know: “Windows Vista / 7”, “Windows 2000 / XP” and
“Windows 95 / 98 / Me”. BoxEmu recognizes most installation ISOs from 2000 onwards; choose the system yourself for the
others. Bring your own disc and license. For the clipboard and automatic resolution in XP and 7, use Devices → Insert guest
tools: BoxEmu downloads the last SPICE tools made for them and puts them in the drive (needs `xorriso`).

A machine can also be created from a disk you already have (qcow2, raw, VDI, VMDK or VHD), such as a
cloud image. BoxEmu reads what it is, turns on UEFI if the disk needs it, and works on a copy or on the
file itself; disks from other programs are always copied.

No installation image yet? “Download…”, next to “ISO image” in New, lists what Debian, Ubuntu, Fedora, Linux Mint, openSUSE,
Arch Linux, Alpine, Rocky Linux, AlmaLinux, FreeBSD, OpenBSD and FreeDOS publish right now. BoxEmu downloads the one you
choose, checks it and fills in the rest; the list says which ones can be installed without questions. If the connection
drops, the download continues where it was. It runs in the background: the machine is created when it finishes, and “Download
only” just saves the image. The list is only read when you open it.

The fastest way to have a Linux machine is “Download a system ready to use”, in New → Hard disk: choose Debian, Ubuntu
or Fedora, and BoxEmu downloads the official image, checks it and creates the machine. The image stays in your downloads
folder for the next ones.

Cloud images (Debian, Ubuntu, Fedora…) come installed but without a user: BoxEmu creates it on the first start with
your password, language and keyboard, and enlarges the copy to the size you choose. It needs `xorriso` and an image with
cloud-init; Debian's “nocloud” images do not have it.

Snapshots can be taken by themselves: in the machine's “Snapshots” tab, “Automatic” takes one before each start, or every
hour, 4 hours, day or week, and keeps the last ones you choose. It is off until you turn it on. Only the automatic ones are
deleted, never the ones you take.

Deleting moves the machine or container to the trash: it is hidden, stays intact and can be recovered
instantly. It is only erased from there. Full clones show their progress and can be cancelled;
linked ones are ready at once and only take up what changes.

Windows 11 can be installed without answering questions: BoxEmu offers it when you choose its ISO
(needs `xorriso`). The window has two views: list with details (Ctrl+1) and a table to act on several
at once (Ctrl+2). Home sums up what is running and how much it uses, Ctrl+K finds any action, and
“View” has the light, dark and system themes.

“Filter”, next to the search box, narrows the list by status and type. The “Usage” tab of each machine
and container has charts of its processor, memory, disk and network over the last five minutes.

“Disks and images” creates disks (size, format, location and the machine they go to), imports or duplicates them,
and later changes any of that. It adds ISO files, from your folders or the catalog, and renames or moves them. Container
images can be updated, renamed, and saved to or loaded from a file. Volumes can be normal, a folder of this computer or a
network one (NFS or SMB), and can be copied under another name or from Docker to Podman. Whatever is in use cannot be deleted.
A volume can be emptied, and when copying it its containers can move to the copy. A disk can be connected to or disconnected from a
running machine (VirtIO, SCSI or USB) and compacted, to get back the space it no longer uses. “Locations” are the folders where disks
and ISO images are kept: add one from another drive, rename it, or remove it from the list without deleting its files.
The disks of VirtualBox and Proxmox are there too, with the machine that uses each one: create them, enlarge them, move them, duplicate them, disconnect them, and delete those nobody uses.
VirtualBox only enlarges VDI and VHD disks of machines that are off and have no snapshots; in Proxmox, a disk is created for a machine,
and deleting one left behind by a machine that no longer exists also needs the `Datastore.Allocate` permission.
VirtualBox disks can also be renamed, compacted, imported (VDI, VMDK or VHD) and removed from the list when their file is gone. In Proxmox a disk moves to
another storage of the same node, even with the machine running; for a container, shut it down first.
To duplicate a disk, its machine must be off. In Proxmox the copy is connected to the machine you choose, and the disks of containers cannot be copied.

“Networks” shows, creates, edits and deletes libvirt and Docker networks, with their gateway, address range, fixed address per machine, IPv6 and
domain, and connects containers, with another name or a fixed address if needed. The networks of VirtualBox are there too: the NAT ones are created, edited
and deleted, and the host-only and internal ones are shown with the machines that use them.

Select several with Ctrl or Shift to start, shut down, group or trash them together, and drag machines onto a group to
move them. Machine → New group… creates one, and so does dropping a machine on another; a group can mix QEMU/KVM, VirtualBox and
Docker. Right-click a group to start or shut it down as a whole. QEMU/KVM machines can start automatically: Settings → General.
In full screen,
move the mouse to the top edge to see the bar with the menus.

To emulate ARM install `qemu-system-arm` and `qemu-efi-aarch64`; it will appear under
“Virtualization” when creating a machine. RISC-V needs a firmware that Ubuntu and Debian do not fully
provide.

File → “Import machine” copies machines from VirtualBox (`.ova`, `.ovf`, `.vbox`) and VMware (`.vmx`,
`.ova`, `.ovf`). The original is not modified. Machine → “Export” does the opposite: it saves a powered-off
machine in an `.ova` for VirtualBox, VMware or another BoxEmu.

## Windows

For 64-bit Windows. There are two ways to use it:

- **Installer** (`BoxEmu-*-windows-x64-setup.exe`): adds BoxEmu to the Start menu, only for your account and without administrator rights.
- **Without installing** (`BoxEmu-*-windows-x64.zip`): unzip the folder wherever you like and open `BoxEmu.exe`.

The program is not signed, so Windows shows a warning the first time: “More info” → “Run anyway”. You can check the download first by
comparing the result of `Get-FileHash BoxEmu-*-windows-x64*` in PowerShell with the `SHA256SUMS` file of the same release.

| What | On Windows |
|---|---|
| Proxmox VE | See, control and manage. The displays are always seen by VNC, also those of SPICE machines and containers |
| Docker and Podman | The ones of this computer, with Docker Desktop or a Podman machine running, and Docker on another computer through SSH |
| VirtualBox | The machines you already have |
| QEMU/KVM, other libvirt servers, Incus | Not available |

- With VNC there is no sound, shared clipboard, USB or file sending.
- After clicking the display, the Windows key, Alt+Tab, Alt+F4 and similar shortcuts go to the machine. Press Right Ctrl to get them back.
  Ctrl+Alt+Del always stays on your computer: send it from the menu.
- Docker on another computer through SSH uses the `ssh` program that comes with Windows. Connect once from a terminal first, to accept the
  server, and use a key without a password or loaded in the SSH agent.
- To update, use “Update now” in the notice of a new version, or Help → Check for new versions. If you use the `.zip`, replace the folder. Your connections and settings are kept,
  also when you uninstall BoxEmu.

## macOS

For Macs with an Apple chip (M1 or later) and macOS 13 or later. There is no version for Intel Macs.

Open `BoxEmu-*-macos-arm64.dmg` and drag BoxEmu to Applications. The program is not signed with an Apple account, so macOS blocks it the
first time: try to open it, then go to System Settings → Privacy & Security and choose “Open Anyway”. You can check the download first by
comparing the result of `shasum -a 256 BoxEmu-*-macos-arm64.dmg` with the `SHA256SUMS` file of the same release.

| What | On macOS |
|---|---|
| Proxmox VE | See, control and manage. The displays are always seen by VNC, also those of SPICE machines and containers |
| Docker and Podman | The ones of this Mac, with Docker Desktop, OrbStack, Colima, Rancher Desktop or a Podman machine running, and Docker on another computer through SSH |
| VirtualBox | The machines you already have |
| QEMU/KVM, other libvirt servers, Incus | Not available |

- With VNC there is no sound, shared clipboard, USB or file sending.
- The first time you connect to a server on your network, macOS asks whether BoxEmu may find devices on it: choose “Allow”, or it cannot
  connect. You can change it in System Settings → Privacy & Security → Local Network.
- The host key is Right ⌘. In the machine, ⌘ is the Windows key and ⌥ is Alt. macOS keeps some shortcuts for itself, such as ⌘Tab.
- Docker on another computer through SSH: connect once from Terminal first, to accept the server, and use a key without a password or
  loaded in the SSH agent.
- To update, download the new `.dmg` and replace BoxEmu in Applications. Your connections and settings are kept.

## Proxmox VE

### What you need

- The address of the server or of any node of the cluster. From this computer you must reach port **8006** and, only for SPICE
  displays and the console of containers, port **3128**.
- An API token of Proxmox. BoxEmu does not use your password.
- A system keyring (GNOME Keyring, KWallet or KeePassXC) and `gir1.2-secret-1` to remember the token. Without them it works, but the
  token is only remembered until you close BoxEmu. On Windows it uses the Credential Manager and on macOS the Keychain, with nothing to install.

### Create the token

In the shell of the server (node → Shell), as `root`:

    pveum role add BoxEmu --privs "VM.Audit VM.PowerMgmt VM.Console Sys.Audit VM.Snapshot VM.Backup VM.Clone VM.Allocate VM.Config.CPU VM.Config.Memory VM.Config.Disk VM.Config.CDROM VM.Config.Network VM.Config.Options VM.Config.HWType Datastore.Audit Datastore.AllocateSpace SDN.Use"
    pveum user add boxemu@pve
    pveum acl modify / --users boxemu@pve --roles BoxEmu
    pveum user token add boxemu@pve app --privsep 0

The last one shows the token ID (`boxemu@pve!app`) and its secret (`value`), which Proxmox does not show again. In the web page it is
done in Datacenter → Permissions: Roles, Users, Permissions → Add and API Tokens. There, clear “Privilege Separation”, or give the token
its own permissions: otherwise it connects but sees no machines.

| Privilege | What it is for |
|---|---|
| `VM.Audit` | See the machines, their configuration and their usage. The only one required |
| `VM.PowerMgmt` | Start, shut down, restart and force off |
| `VM.Console` | Open the display of the machines and the console of the containers |
| `Sys.Audit` | Measure the processor against the whole node, and see the tasks started by others |
| `VM.Snapshot` | Take, restore and delete snapshots |
| `VM.Backup` | Make, see and delete backups. Restoring them also needs `VM.Allocate` |
| `VM.Clone` and `VM.Allocate` | Clone. `VM.Allocate` alone also creates and deletes |
| `VM.Config.*` | Change name, notes, processors, memory, disks, optical disc and network |
| `Datastore.Audit` and `Datastore.AllocateSpace` | See the storages and save disks and backups in them |
| `SDN.Use` | Connect to a network (Proxmox 8 or later; version 7 does not have it: remove it from the command) |

**Only see and power**, without being able to change or delete anything: create the role with `"VM.Audit VM.PowerMgmt VM.Console Sys.Audit"`.
BoxEmu only offers what the token can do.

**Only look:** use the built-in `PVEAuditor` role. BoxEmu disables the actions, and the server refuses them anyway.

    pveum user add viewer@pve
    pveum acl modify / --users viewer@pve --roles PVEAuditor
    pveum user token add viewer@pve app --privsep 0

**Only some machines:** instead of `/`, give the permission on each one, for example `pveum acl modify /vms/100 --users boxemu@pve --roles BoxEmu`.

**If you created the role with BoxEmu 0.31 or earlier**, give it the new permissions and wait a minute; the token stays the same:

    pveum role modify BoxEmu --privs "VM.Audit VM.PowerMgmt VM.Console Sys.Audit VM.Snapshot VM.Backup VM.Clone VM.Allocate VM.Config.CPU VM.Config.Memory VM.Config.Disk VM.Config.CDROM VM.Config.Network VM.Config.Options VM.Config.HWType Datastore.Audit Datastore.AllocateSpace SDN.Use"

### Add the connection

1. File → Add connection → Proxmox VE. Type the server (`192.168.1.10`, `pve.example.com` or the address copied from the browser), the
   token ID and the secret.
2. If your computer does not know who signed the certificate, BoxEmu shows its SHA-256 fingerprint. Compare it with the one in node →
   System → Certificates, or with this command, and accept it only if it is the same. The token is not sent before that:

        openssl x509 -in /etc/pve/local/pve-ssl.pem -noout -fingerprint -sha256

   If you uploaded your own certificate, the file is `/etc/pve/local/pveproxy-ssl.pem`.
3. The server appears in the list on the left. One node is enough: the machines of the whole cluster are shown.

To change the address or the token, select the server in the list, choose “Remove connection” and add it again. The machines are not touched.

### See the display

“View display” opens any machine that is on, and “Open terminal” the console of a container; if a console looks empty, press Enter. BoxEmu
uses what the machine has in Hardware → Display:

| Display in Proxmox | How it is seen | Port | What it offers |
|---|---|---|---|
| Default, Standard VGA, VMware… | VNC | 8006 | Picture, keyboard and mouse. Nothing to change. Several people can watch at once |
| Serial terminal | VNC | 8006 | A text console |
| SPICE, and VirtIO-GPU in recent versions | SPICE | 3128 | Also shared clipboard, sound, sending files, USB and several monitors |

To change to SPICE, choose it in Hardware → Display (or run `qm set 100 --vga qxl`), then **shut the machine down and start it again**; a
restart from inside is not enough. “SPICE dual monitor” and the following ones give it several monitors. To pass USB devices, add a USB
device of type “Spice port” in Hardware. For the clipboard and the automatic resolution, install the guest tools inside the machine:
`spice-vdagent` on Linux, or the virtio-win disc on Windows.

If the SPICE library is not on your computer, BoxEmu shows SPICE machines and containers by VNC, with picture, keyboard and mouse only.

“Open in browser” goes to the machine in the web page of Proxmox.

### Manage

| What | Where | Details |
|---|---|---|
| Create | New → New in Proxmox | Machines with an ISO of the server, or containers with one of its templates. Both are uploaded or downloaded in the web page of Proxmox |
| Settings | Settings | Name, notes, processors, memory, automatic start, disks, optical disc and network. While running, what cannot be applied at once waits until you shut it down and start it, and BoxEmu says so |
| Disks | Settings → Storage | Add, enlarge and remove. One you remove stays “not in use”: you can connect it again or delete it forever |
| Snapshots | “Snapshots” tab | For a running machine you can save the memory too. If you do not, it is left powered off when restored. The storage must allow them: LVM-thin, ZFS, Btrfs, Ceph, or qcow2 disks |
| Backups | More → Backups | Made with the machine running or shutting it down. Restored over it, while powered off, or as a new one |
| Clone | More → Clone | Powered off. A linked clone can only be made of a template |
| Delete | More → Move to trash | In the trash it stays intact on the server. “Delete forever” erases it with its disks and keeps its backups |

Snapshots do not replace backups: they are on the same disk as the machine.

### If something fails

| What you see | What to check |
|---|---|
| It does not answer on port 8006 | The address, the firewall, and that you can open `https://server:8006` in the browser |
| Proxmox did not accept the token | The ID is complete (`user@pve!name`), the secret is the right one, and the token has not expired |
| It connects but shows no machines | “Privilege Separation”: the token needs its own permissions, or recreate it with `--privsep 0` |
| The buttons are disabled or missing | The token lacks that permission: see the table of privileges. After changing them, BoxEmu takes up to a minute to notice |
| No storages, ISO images or templates appear | `Datastore.Audit` and `Datastore.AllocateSpace` are missing, or that storage does not accept that content (Datacenter → Storage → Content) |
| The storage does not allow snapshots | Containers in a folder (`local`) cannot have them: use LVM-thin, ZFS, Btrfs or Ceph, or make backups |
| The token cannot open displays | `VM.Console` is missing: use the `pveum role modify` command above |
| The display cannot be opened | With SPICE and containers, port 3128 of the server is closed or blocked |
| The certificate changed | If you renewed it, remove the connection and add it again. If not, do not continue: someone may be impersonating the server |
| The picture was lost | The machine restarted or was opened elsewhere: choose “View it here” |

### What is stored and how to revoke it

The secret is in the system keyring, and the approved fingerprint in `~/.local/share/boxemu/proxmox.json` (on
Windows, inside `%LOCALAPPDATA%\BoxEmu`). The connection itself, without
the secret, is in BoxEmu's settings. “Remove connection” deletes all three. To revoke the access on the server:

    pveum user token remove boxemu@pve app
    pveum user delete boxemu@pve
    pveum role delete BoxEmu

## Languages

BoxEmu follows your system's language; change it in View → Language. It is available in English, Spanish,
German, French, Italian, Brazilian Portuguese, Polish, Russian, Japanese, Korean and Simplified Chinese.
Except for Spanish, no native speaker has reviewed them yet: corrections are welcome, in
`boxemu/locale/<language>/LC_MESSAGES/boxemu.po`. To add one: `python3 tools/translations.py nl`, translate
its file, run the program again and add the language to `NAMES` in `boxemu/i18n.py`.

## Structure

- `boxemu/domxml.py`: creates and edits the XML, keeping what it does not recognize.
- `boxemu/backend.py`: libvirt operations, without Qt.
- `boxemu/containers.py`: Docker and Podman through their local API; `hub.py` searches Docker Hub.
- `boxemu/container_config.py`: settings of an existing container, applied live or by recreating it.
- `boxemu/compose.py`: Compose projects, with the `docker compose` program; `docker_run.py` reads a pasted `docker run`.
- `boxemu/container_files.py`: files of containers and volumes, and volume backups.
- `boxemu/image_updates.py`, `cleanup.py`, `diagnosis.py` and `registries.py`: newer images, unused space, why a container
  stopped, and private registries.
- `boxemu/external.py`: VirtualBox and standalone QEMU.
- `boxemu/coexist.py`: shares cores between VirtualBox and KVM.
- `boxemu/osinfo.py`, `advice.py` and `recipes.py`: recognize systems and recommend.
- `boxemu/unattended.py`, `boxemu/autoinstall.py`: answers to install Windows 11, Ubuntu, Debian,
  Fedora and FreeBSD.
- `boxemu/disks.py`: recognizes a disk that already exists.
- `boxemu/cloudimages.py` and `download.py`: official cloud images, and checked downloads.
- `boxemu/incus.py`: LXC containers through the local API of Incus.
- `boxemu/vnc.py` and `boxemu/ui/vnc_screen.py`: VNC client over websocket and its picture.
- `boxemu/proxmox.py`: machines and containers of Proxmox VE through its API.
- `boxemu/proxmox_manage.py` and `boxemu/ui/proxmox_dialog.py`: creating, configuring, backing up, cloning and deleting them.
- `boxemu/isos.py`: list of official installation ISOs.
- `boxemu/storage.py`: locations, connecting disks while running, and compacting.
- `boxemu/media.py`: disks and images of all connections.
- `boxemu/networks.py`: libvirt, Docker and VirtualBox networks.
- `boxemu/display.py`: how to reach the display of a libvirt machine, here or over SSH.
- `boxemu/firmware.py`: UEFI boot configuration of each snapshot.
- `boxemu/autosnap.py`: automatic snapshots.
- `boxemu/trash.py`: trash.
- `boxemu/usage.py`: usage of the computer, machines and containers.
- `boxemu/exporter.py`: saves a machine as `.ova`.
- `boxemu/importer.py`: reads VirtualBox and VMware machines.
- `boxemu/system_check.py`: computer check and differences between systems.
- `boxemu/viewer.py`: machine window (GTK and spice-gtk), in a separate process.
- `boxemu/qtviewer.py`: new viewer in Qt, without GTK, in testing (View → Use the new viewer). The display
  is in `ui/spice_screen.py`, the keyboard in `keycodes.py` and `ui/wayland.py`, the clipboard in
  `clipboard.py` and sending files in `file_transfer.py`.
- `boxemu/microphone.py`: permission to use the microphone, for both viewers.
- `boxemu/virt.py` and `spice.py`: make libvirt and SPICE optional; `windows.py` and `macos.py`: what is specific to Windows and macOS.
- `boxemu/i18n.py` and `locale/`: language and translations; `launcher.py`: applications menu; `updates.py`: notice
  of new versions.
- `boxemu/ui/`: main window, creation, settings and snapshots (PySide6).

## Packages

    python3 packaging/build.py              # .deb and AppImage in dist/
    python packaging/build_windows.py         # on Windows: BoxEmu.exe and its .zip
    python3 packaging/build_macos.py          # on a Mac: BoxEmu.app and its .dmg

Pushing a `v1.2.3` tag that matches `__version__` builds, tests and publishes that version.

## Tests

    python3 -m unittest                       # quick
    BOXEMU_QEMU_TESTS=1 python3 -m unittest   # with disposable QEMU machines
    BOXEMU_DOCKER_TESTS=1 python3 -m unittest tests.test_containers   # also test_compose, test_gui_docker…

## Limitations

- VirtualBox and KVM can freeze a machine if they meet on a processor core. BoxEmu shares the cores
  between them, so each uses half while they run together. If you have KVM machines, VirtualBox ones
  start with half of the processors, even from VirtualBox itself, as long as BoxEmu is open; View →
  “Reserve processors for KVM” turns that off. With the VirtualBox window open, running KVM machines
  keep to the other half. Starting one with `VBoxManage` while KVM runs is not covered. If one was already running with all of them it cannot be
  changed, and BoxEmu tells you why.
- The built-in window shows SPICE and VNC machines, on this computer and on servers reached over SSH. Without
  spice-gtk (for SPICE) or on servers reached another way `virt-viewer` is used; without graphics, `virsh console`.
  VNC has no sound, clipboard, file transfer or USB.
- Port forwarding is enabled by BoxEmu: if the machine was started from another tool, it applies when
  BoxEmu opens.
- Machines can only be created on QEMU/KVM connections.
- An existing disk can only be used on the user connection. One made of several files must keep them in the
  same folder.
- The usage charts start when BoxEmu opens and pause while its window is hidden. Network usage of a machine
  with the default NAT needs `qemu-guest-agent` inside it; VirtualBox and standalone QEMU do not show it.
- Unattended installation is only for Windows 11, Ubuntu (Server, and Desktop 24.04 or later), Debian (12
  and 13), Fedora (44 and 45) and FreeBSD (15.2), on the user connection. All but Windows need
  `xorriso`. Debian and Fedora need Internet and their “netinst” or DVD image, not the live one. FreeBSD needs its
  “disc1” or DVD image and, while it installs, room for a copy of it; it has no desktop.
- DOS machines have no shared folders, shared clipboard or USB: pass files in an ISO or floppy image. They turn off with
  “Force shutdown” or, in FreeDOS, by typing `fdapm poweroff`.
- Old Windows machines have no UEFI or shared folders, and get no security updates: disconnect their network cable if they
  do not need it.
- The list of installation ISOs only has 64-bit PC images. BoxEmu
  compares each file with the checksum its project publishes, over HTTPS, but does not check signatures. Linux Mint's list
  comes from kernel.org, one of its mirrors. Windows is not included: Microsoft only offers it on its page.
- OpenBSD is recognized, but its installer has to be answered by hand.
- Editing a Docker or Podman network creates it again and reconnects its containers, which lose their connections for a moment. Only
  bridge networks outside Compose can be edited, and Podman does not say which addresses were fixed by hand, so they become automatic.
- Compacting only recovers what the system inside has released (`fstrim`, or optimizing the drives in Windows); while running it needs the
  guest agent. Disks shared with linked clones cannot be compacted. In VirtualBox it only recovers the space filled with zeros, with the machine off.
- libvirt networks are renamed with their machines off, and Docker or Podman ones without containers.
- The host-only networks of VirtualBox are created and changed in VirtualBox.
- VMware machines can only be imported; they are not listed or controlled yet.
- On the system connection, cancelling a clone waits for the current disk to finish.
- Compose needs its program (`docker compose`). A project whose files are not on this computer can only be started and stopped.
- The Docker Hub search only shows
  public images. BoxEmu does not store passwords: `docker login` does.
- Podman cannot check for newer images without downloading them. Its pods cannot be created or changed from BoxEmu, and
  showing them needs Podman 4 or later.
- Docker on another computer needs key access over SSH and the `docker` program there. Compose files, building and registries only
  work with the engine of this computer.
- Listing files needs the container running and a shell in its image. Copying files needs Python 3.10.12, 3.11.4 or 3.12.
- LXC containers: only Incus on this computer. Its virtual machines, snapshots, networks and storage do not appear, and LXD
  is not supported. A user in the “incus” group but not in “incus-admin” cannot forward ports. If Docker is on the same computer, its
  firewall may leave them without Internet: BoxEmu shows the command that allows it, but does not change the firewall itself.
- Proxmox VE: machines seen by VNC have no clipboard, sound, files or USB. ISO images and templates are not
  uploaded, machines and disks are not moved between nodes, and backups or snapshots are not scheduled: that is done in its web page.
  Containers cannot be paused, and a machine paused from elsewhere takes up to 20 seconds to appear as paused.
  Without a keyring (`gir1.2-secret-1`), the token has to be typed again each time.
- 3D acceleration (Settings → Display) is only for Linux machines on this computer's user connection. With it there is no
  preview, and you cannot save the state or take snapshots while running. The picture is as smooth as your monitor when
  the graphics driver can share it with the window; if it cannot, it stays at about 33 images per second.
- With shared folders connected you cannot save the state or take snapshots while running, unless you
  have libvirt 11.3 and virtiofsd 1.13 or later; in the guest, user 1000 can write, not root.
- Automatic snapshots every so often need BoxEmu open. A running machine stops responding until each one finishes; those that
  cannot be taken while running (3D, shared folders, UEFI) wait until it is powered off.
- With UEFI, snapshots require the machine to be powered off, unless libvirt is 10.10 or later and the
  machine was created in BoxEmu with it, on the user connection. Otherwise they
  include its boot configuration (NVRAM) only in `qemu:///session`, and never the TPM.
- A UEFI clone gets a new NVRAM and TPM; a Windows with BitLocker will ask for the key.
- Shared folders mount by themselves in `/mnt` when a Linux machine starts, if its system has systemd 254 or later
  (Debian 13, Ubuntu 24.04 and Fedora 45, for example). One added while it runs appears at once only if
  `qemu-guest-agent` is allowed to run commands, as in Debian and Ubuntu; in Fedora, on the next start.
- Only x86 machines on this computer can be exported; snapshots, the TPM,
  shared folders and port forwarding are not included, and its networks become NAT. VirtualBox does not read
  whether it uses UEFI: turn on EFI there before starting it.
- Linked clones only work on the user connection and with machines without snapshots. They share a read-only disk
  (`*.boxemu-base.qcow2`) that must stay in its folder; it is erased with the last machine that uses it.
- USB devices are passed with the machine window open: by hand (Devices → USB) or by themselves, if you tick “Always pass
  it” there or in Settings. If the device is mounted, BoxEmu unmounts it first, with `udisksctl`. If the window process is
  killed, unplug the device and plug it in again.

## License

GPL-3.0. See [LICENSE](LICENSE).

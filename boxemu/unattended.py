"""Instalación desatendida de Windows 11: genera el disco con las respuestas. Sin Qt ni libvirt."""
from __future__ import annotations

import getpass
import locale
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

from .i18n import tr

TOOLS = ("xorriso", "genisoimage", "mkisofs")
# Claves genéricas que publica Microsoft: eligen la edición, no activan Windows.
EDITIONS = {"pro": ("Windows 11 Pro", "VK7JG-NPHTM-C97JM-9MPGT-3V66T"),
            "home": ("Windows 11 Home", "YTMG3-N6DKC-DKB77-7M9GH-8HVX7")}


def system_locale() -> str:
    found = re.match(r"([a-z]{2})_([A-Z]{2})", locale.setlocale(locale.LC_CTYPE) or "")
    return f"{found[1]}-{found[2]}" if found else "en-US"


def system_user() -> str:
    try:
        return getpass.getuser()[:20]
    except (OSError, KeyError):
        return ""


@dataclass(frozen=True)
class Answers:
    user: str
    password: str = field(repr=False)
    computer: str = ""
    edition: str = "pro"
    language: str = "en-US"  # debe ser el de la ISO
    keyboard: str = "en-US"
    tools: bool = True  # instala los complementos de virtio-win
    accept_license: bool = False

    def problem(self) -> str:
        if not re.fullmatch(r'[^\x00-\x1f"/\\\[\]:;|=,+*?<>@%]{1,20}', self.user) or not self.user.strip(" ."):
            return tr("The user name allows up to 20 characters, without signs such as / \\ : ; @ % or quotes.")
        if self.user.lower() in ("administrator", "administrador", "guest", "invitado", "system"):
            return tr("Windows reserves that user name. Choose another one.")
        if not self.password or re.search(r"[\x00-\x1f]", self.password):
            return tr("Type a password for the Windows account.")
        if not all(re.fullmatch(r"[a-z]{2,3}-[A-Z]{2}", v) for v in (self.keyboard, self.language)):
            return tr("Write the keyboard and region like “es-MX” or “en-US”.")
        if not self.accept_license:
            return tr("To install without questions you have to accept the Windows license terms.")
        return ""


def computer_name(name: str) -> str:
    """Nombre de red válido: hasta 15 letras, números o guiones, y no solo números."""
    plain = re.sub(r"[^A-Za-z0-9-]+", "-", name).strip("-")[:15].strip("-")
    return plain if plain and not plain.isdigit() else "BOXEMU-PC"


def _component(name, body) -> str:
    return (f'<component name="Microsoft-Windows-{name}" processorArchitecture="amd64" '
            f'publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">{body}</component>')


def answer_file(a: Answers) -> str:
    user, password = escape(a.user), escape(a.password)
    add = 'wcm:action="add"'
    regional = (f"<InputLocale>{a.keyboard}</InputLocale><SystemLocale>{a.language}</SystemLocale>"
                f"<UILanguage>{a.language}</UILanguage><UserLocale>{a.keyboard}</UserLocale>")
    partitions = "".join(
        f"<CreatePartition {add}><Order>{n}</Order><Type>{kind}</Type>{size}</CreatePartition>"
        for n, kind, size in ((1, "EFI", "<Size>260</Size>"), (2, "MSR", "<Size>16</Size>"),
                              (3, "Primary", "<Extend>true</Extend>")))
    formats = (f"<ModifyPartition {add}><Order>1</Order><PartitionID>1</PartitionID><Format>FAT32</Format>"
               f"</ModifyPartition><ModifyPartition {add}><Order>2</Order><PartitionID>3</PartitionID>"
               "<Format>NTFS</Format><Letter>C</Letter></ModifyPartition>")
    setup = (
        f"<DiskConfiguration><Disk {add}><DiskID>0</DiskID><WillWipeDisk>true</WillWipeDisk>"
        f"<CreatePartitions>{partitions}</CreatePartitions><ModifyPartitions>{formats}</ModifyPartitions>"
        "</Disk></DiskConfiguration><ImageInstall><OSImage><InstallTo><DiskID>0</DiskID>"
        "<PartitionID>3</PartitionID></InstallTo></OSImage></ImageInstall><UserData>"
        f"<AcceptEula>{str(a.accept_license).lower()}</AcceptEula>"
        f"<ProductKey><Key>{EDITIONS[a.edition][1]}</Key></ProductKey></UserData>")
    secret = f"<Password><Value>{password}</Value><PlainText>true</PlainText></Password>"
    first = ""
    if a.tools:
        # La letra de la unidad depende de cuántos discos haya: se busca.
        command = ("cmd /c for %d in (D E F G H) do if exist %d:\\virtio-win-guest-tools.exe "
                   "%d:\\virtio-win-guest-tools.exe /install /quiet /norestart")
        first = (f"<FirstLogonCommands><SynchronousCommand {add}><Order>1</Order><CommandLine>{command}"
                 "</CommandLine></SynchronousCommand></FirstLogonCommands>")
    shell = (
        "<OOBE><HideEULAPage>true</HideEULAPage><HideOnlineAccountScreens>true</HideOnlineAccountScreens>"
        "<HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE><ProtectYourPC>3</ProtectYourPC></OOBE>"
        f"<UserAccounts><LocalAccounts><LocalAccount {add}><Name>{user}</Name><Group>Administrators</Group>"
        f"{secret}</LocalAccount></LocalAccounts></UserAccounts>"
        # Un solo inicio automático: hace falta para instalar los complementos.
        f"<AutoLogon><Enabled>true</Enabled><Username>{user}</Username>{secret}<LogonCount>1</LogonCount>"
        f"</AutoLogon>{first}")
    computer = f"<ComputerName>{computer_name(a.computer)}</ComputerName>"
    passes = (("windowsPE", _component("International-Core-WinPE", f"<SetupUILanguage><UILanguage>{a.language}"
                                       f"</UILanguage></SetupUILanguage>{regional}") + _component("Setup", setup)),
              ("specialize", _component("Shell-Setup", computer)),
              ("oobeSystem", _component("International-Core", regional) + _component("Shell-Setup", shell)))
    body = "".join(f'<settings pass="{name}">{content}</settings>' for name, content in passes)
    return ('<?xml version="1.0" encoding="utf-8"?>\n<unattend xmlns="urn:schemas-microsoft-com:unattend" '
            f'xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">{body}</unattend>\n')


def iso_tool() -> list[str] | None:
    name = next((t for t in TOOLS if shutil.which(t)), "")
    return [name, "-as", "mkisofs"] if name == "xorriso" else [name] if name else None


def write_iso(path: Path, label: str, files: dict[str, str | bytes]):
    """Disco con esos archivos. Puede llevar contraseñas: solo lo lee su dueño."""
    tool = iso_tool()
    if not tool:
        raise RuntimeError(tr("A program to create ISO images, such as xorriso, is missing."))
    if path.exists():
        raise RuntimeError(tr("{path} already exists.", path=path))
    with tempfile.TemporaryDirectory() as folder:
        for name, text in files.items():
            (Path(folder) / name).write_bytes(text if isinstance(text, bytes) else text.encode())
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        done = subprocess.run([*tool, "-quiet", "-J", "-r", "-V", label, "-o", str(path), folder],
                              capture_output=True, text=True, errors="replace")
    if done.returncode:
        path.unlink(missing_ok=True)
        raise RuntimeError(tr("Could not create the answer disk: {error}", error=done.stderr.strip()[-300:]))
    path.chmod(0o600)


def build_iso(answers: Answers, path: Path):
    """La contraseña va en claro, como exige Windows."""
    write_iso(path, "RESPUESTAS", {"autounattend.xml": answer_file(answers)})

# BoxEmu

Interfaz de escritorio al estilo VirtualBox / VMware Player para los hipervisores
de **libvirt**: QEMU, KVM y, para administrar lo existente, LXC, Xen o bhyve.
Es una prueba de concepto y no está afiliada a Oracle ni a VMware.

## Uso

    sudo apt install python3-libvirt libvirt-daemon-system qemu-system-x86 swtpm ovmf
    sudo apt install python3-gi gir1.2-spiceclientgtk-3.0 virt-viewer   # ventana de la máquina
    pip install --user PySide6
    python3 -m boxemu                       # conexiones guardadas
    python3 -m boxemu -c qemu:///session    # solo una conexión
    python3 -m boxemu --check               # verificar el equipo en la terminal

La primera vez se abre «Verificar equipo», que indica qué falta y cómo resolverlo en tu
sistema. Después está en el menú Ayuda.

Las máquinas de `qemu:///session` guardan sus discos en `~/BoxEmu VMs` (pool `boxemu`,
que se crea con la primera máquina). En `qemu:///system` se usa un pool existente.

Los contenedores de Docker y Podman aparecen en la misma lista, agrupados por proyecto de
Compose: iniciar, detener, pausar, reiniciar, terminal, registro y consumo. Cada máquina o
contenedor lleva una etiqueta de color con su tipo (KVM, QEMU, Docker, LXC…). Docker exige
que tu usuario tenga permiso; Podman, activar `podman.socket`.

Con el botón derecho puedes mover una máquina a un grupo, e iniciar o apagar todo el grupo.
En pantalla completa, lleva el ratón al borde superior para ver la barra con los menús.

Para emular ARM instala `qemu-system-arm` y `qemu-efi-aarch64`; aparecerá en
«Virtualización» al crear una máquina. RISC-V necesita un firmware que Ubuntu y Debian no
ofrecen completo.

En Archivo → «Importar máquina» se copian máquinas de VirtualBox (`.ova`, `.ovf`, `.vbox`) y
VMware (`.vmx`, `.ova`, `.ovf`). La original no se modifica.

## Estructura

- `boxemu/domxml.py`: crea y edita el XML, conservando lo que no reconoce.
- `boxemu/backend.py`: operaciones de libvirt, sin Qt.
- `boxemu/containers.py`: Docker y Podman por su API local.
- `boxemu/importer.py`: lectura de máquinas de VirtualBox y VMware.
- `boxemu/system_check.py`: verificación del equipo y diferencias entre sistemas.
- `boxemu/viewer.py`: ventana de la máquina (GTK y spice-gtk), en un proceso aparte.
- `boxemu/ui/`: ventana principal, asistente, configuración e instantáneas (PySide6).

## Pruebas

    python3 -m unittest                       # rápidas
    BOXEMU_QEMU_TESTS=1 python3 -m unittest   # con máquinas QEMU desechables
    BOXEMU_DOCKER_TESTS=1 python3 -m unittest tests.test_containers

## Limitaciones

- La ventana propia es para máquinas SPICE locales. Sin spice-gtk, con VNC o en
  servidores remotos se usa `virt-viewer`; sin gráficos, `virsh console`.
- El reenvío de puertos lo activa BoxEmu: con la máquina iniciada desde otra herramienta,
  se aplica al abrir BoxEmu.
- Crear máquinas solo funciona en conexiones QEMU/KVM. No adopta procesos QEMU
  lanzados a mano, fuera de libvirt.
- Con carpetas compartidas conectadas no se puede guardar el estado ni tomar
  instantáneas encendida; en el invitado escribe el usuario 1000, no root.
- Con UEFI, las instantáneas exigen la máquina apagada y no incluyen la NVRAM.
- Un clon UEFI estrena NVRAM y TPM; un Windows con BitLocker pedirá la clave.
- Faltan: montaje automático de carpetas, filtros USB, exportar a OVA y clones enlazados.

## Licencia

GPL-3.0. Consulta [LICENSE](LICENSE).

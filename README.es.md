# BoxEmu

[English](README.md)

Interfaz de escritorio al estilo VirtualBox / VMware Player para controlar lo que corre en tu
equipo: máquinas QEMU/KVM con **libvirt**, contenedores de **Docker** y **Podman**, máquinas de
**VirtualBox**, contenedores LXC con **Incus**, las máquinas de un servidor **Proxmox VE** y procesos de QEMU sueltos. También administra Xen, bhyve o LXC con libvirt si ya
los usas.
No está afiliada a Oracle, VMware, Docker ni Proxmox.

Autor: Ivan Candelas. Sponsored by Nexus Core.

![Ventana principal de BoxEmu con máquinas virtuales y contenedores](assets/boxemu-es.png)

## Instalar

Descarga el paquete de [Releases](https://github.com/ivancandelas/BoxEmu/releases) (x86_64):

- **Ubuntu 24.04 o posterior, Debian 13:** `sudo apt install ./boxemu_*_amd64.deb`
- **Otras distribuciones:** `chmod +x BoxEmu-*.AppImage` y ábrelo. Usa Python 3.10 o posterior,
  libvirt y QEMU de tu sistema; «Verificar equipo» indica qué falta.
- **Windows:** descomprime `BoxEmu-*-windows-x64.zip` y abre `BoxEmu.exe`. Ver [Windows](#windows).
- **Mac con chip de Apple:** abre `BoxEmu-*-macos-arm64.dmg` y arrastra BoxEmu a Aplicaciones. Ver [macOS](#macos).

## Ejecutar desde el código

    sudo apt install python3-libvirt libvirt-daemon-system qemu-system-x86 swtpm ovmf
    sudo apt install python3-gi gir1.2-spiceclientgtk-3.0 virt-viewer   # ventana de la máquina
    pip install --user PySide6
    python3 -m boxemu                       # conexiones guardadas
    python3 -m boxemu -c qemu:///session    # solo una conexión
    python3 -m boxemu --check               # verificar el equipo en la terminal
    python3 -m boxemu --launcher install    # añadirlo al menú de aplicaciones

La primera vez se abre «Verificar equipo», que indica qué falta y cómo resolverlo en tu
sistema. Después está en el menú Ayuda.

BoxEmu pregunta si quieres que te avise de las versiones nuevas. Solo si aceptas consulta a GitHub, una vez al día y sin
enviar nada sobre ti ni tus máquinas. Con el AppImage, el aviso también puede actualizarlo cuando se lo
pidas: descarga el nuevo, lo comprueba y reemplaza el archivo. Con el paquete .deb o el código fuente, dice cómo hacerlo.
Se cambia, o se consulta en cualquier momento, en el menú Ayuda.

Las máquinas de `qemu:///session` guardan sus discos en `~/BoxEmu VMs` (pool `boxemu`,
que se crea con la primera máquina). En `qemu:///system` se usa un pool existente.

Los contenedores de Docker y Podman aparecen en la misma lista, agrupados por proyecto de
Compose: iniciar, detener, pausar, reiniciar, terminal, registro y consumo. Cada máquina o
contenedor lleva una etiqueta de color con su tipo (KVM, QEMU, Docker, LXC…). Docker exige
que tu usuario tenga permiso; Podman, activar `podman.socket`.

Los contenedores LXC son sistemas completos que comparten el núcleo de tu equipo y conservan lo que instalas en ellos. Con
[Incus](https://linuxcontainers.org/incus/) instalado, «Nuevo contenedor LXC…» muestra los sistemas que publica el proyecto Linux
Containers (Debian, Ubuntu, Fedora, Alpine, Arch…), descarga el que elijas y lo enciende. Sus procesadores, memoria, puertos y carpetas
compartidas se cambian sin apagarlo. Ayuda → Verificar equipo dice cómo instalar Incus y dar permiso a tu usuario.

En la Configuración de los de Docker y Podman, el nombre, la memoria, los procesadores y el reinicio automático se cambian
al momento. Para cambiar lo demás (imagen, puertos, volúmenes, variables, red, usuario, comprobación de salud, tarjeta gráfica) se crea de
nuevo y el anterior queda en la papelera; en los de Compose solo se muestran, porque se cambian en su archivo.

El menú «Contenedores» reúne lo demás de Docker:

- **Proyectos de Compose**: crear uno, editar sus archivos y su `.env` (se comprueban antes de guardar), aplicarlos, recompilar, borrar sus
  contenedores, quitar los de servicios que ya no están en el archivo y leer juntos los registros de todos sus servicios.
- **Actualizaciones**: qué contenedores tienen una imagen más nueva de su misma etiqueta, y actualizar los que elijas conservando sus
  volúmenes y opciones.
- **Liberar espacio**: lo que ningún contenedor usa y cuánto ocupa, sin nada marcado de antemano.
- **Compilar** una imagen desde un Dockerfile, **subirla** e iniciar sesión en **registros privados**.

La pestaña «Diagnóstico» de un contenedor dice con palabras claras por qué se detuvo, si está bien, qué ejecuta y qué escribió fuera de
sus volúmenes. «Archivos…» lo recorre y copia archivos en los dos sentidos; en «Discos e imágenes», lo mismo con un volumen, que además
se respalda en un `.tar.gz` y se restaura en uno nuevo. Al crear un contenedor puedes pegar una orden `docker run`: BoxEmu llena el
formulario y dice qué no aplica. Los pods de Podman aparecen como un grupo que se enciende, apaga o elimina entero. Archivo → Añadir conexión también llega al Docker de otro equipo por SSH.
En Archivo → Conexiones están todas con su estado, y ahí se edita (dirección, token o secreto), se renombra, se ordena, se vuelve a comprobar o se quita cada una.

Archivo → Añadir conexión → Proxmox VE muestra las máquinas virtuales y los contenedores LXC de todos los nodos de un servidor o
clúster, con su consumo, sus detalles y sus últimas tareas. Los enciende, apaga, crea, configura, clona y elimina, y
hace sus instantáneas y respaldos, según los permisos que le des. Usa un token de API, que se guarda en el
llavero del sistema; la ventana dice cómo crear uno con pocos permisos, o uno que solo pueda mirar. Si el servidor tiene un
certificado propio, como hace Proxmox de fábrica, compruebas su huella una vez y BoxEmu te avisa si cambia.
La pantalla de las máquinas (VNC o SPICE) y la consola de los contenedores se abren en la ventana propia de BoxEmu, siempre con cifrado;
Si en tu equipo falta la biblioteca de SPICE, BoxEmu muestra por VNC las máquinas SPICE y los contenedores, solo con imagen, teclado y ratón.

«Abrir en el navegador» te lleva a cualquier máquina en la página de Proxmox.
Los pasos están en [Proxmox VE](#proxmox-ve).

Las máquinas de VirtualBox se inician, pausan, guardan y apagan desde BoxEmu; su configuración
se cambia en VirtualBox. Un QEMU iniciado a mano también aparece: siempre se puede terminar, y
con `-qmp unix:control.sock,server,nowait` también pausar, reiniciar y apagar.

Al crear, un panel «Recomendado» explica qué conviene. Para máquinas reconoce la ISO con
`osinfo-db` (`gir1.2-libosinfo-1.0`) y se ajusta a tu equipo; para contenedores propone puertos,
volúmenes y límites según la imagen, que puedes buscar en Docker Hub.

El sistema «DOS / FreeDOS» crea una máquina como las de los noventa: disco IDE, disquetera, Sound Blaster 16 y red AMD
PCnet. Se instala desde una ISO, que se reconoce si es de FreeDOS, o desde una imagen de disquete; si son varios
disquetes, se cambian en la ventana de la máquina (Dispositivos → Unidades ópticas). Después de instalar desde un CD,
expúlsalo o la máquina volverá a arrancar de él. Si un juego dibuja despacio, como el Doom original,
prueba «Emular el procesador» en Configuración → Sistema, o una versión que use otro modo de vídeo, como FastDoom.

Los Windows antiguos tienen su propio sistema, con dispositivos que ya conocen: «Windows Vista / 7», «Windows 2000 / XP» y
«Windows 95 / 98 / Me». BoxEmu reconoce casi todas las ISO de instalación desde 2000; en las demás, elige tú el sistema. El
disco y la licencia los pones tú. Para el portapapeles y la resolución automática en XP y 7, usa Dispositivos → Insertar
herramientas del invitado: BoxEmu descarga las últimas de SPICE hechas para ellos y las pone en la unidad (necesita
`xorriso`).

También se puede crear una máquina con un disco que ya tienes (qcow2, raw, VDI, VMDK o VHD), como una
imagen de nube. BoxEmu lee qué es, activa UEFI si el disco lo necesita y trabaja con una copia o con el
mismo archivo; los discos de otros programas siempre se copian.

¿Aún no tienes la imagen de instalación? «Descargar…», junto a «Imagen ISO» en Nueva, muestra lo que publican ahora Debian,
Ubuntu, Fedora, Linux Mint, openSUSE, Arch Linux, Alpine, Rocky Linux, AlmaLinux, FreeBSD, OpenBSD y FreeDOS. BoxEmu descarga
la que elijas, la comprueba y completa lo demás; la lista dice cuáles se pueden instalar sin preguntas. Si se corta la
conexión, la descarga sigue donde iba. Va en segundo plano: la máquina se crea al terminar, y «Solo descargar» únicamente
guarda la imagen. La lista solo se consulta cuando la abres.

La forma más rápida de tener una máquina Linux es «Descargar un sistema listo para usar», en Nueva → Disco duro: elige
Debian, Ubuntu o Fedora, y BoxEmu descarga la imagen oficial, la comprueba y crea la máquina. La imagen se queda en tu
carpeta de descargas para las siguientes.

Las imágenes de nube (Debian, Ubuntu, Fedora…) vienen instaladas pero sin usuario: BoxEmu lo crea en el primer arranque,
con tu contraseña, idioma y teclado, y amplía la copia al tamaño que elijas. Necesita `xorriso` y una imagen con
cloud-init; las «nocloud» de Debian no lo traen.

Las instantáneas se pueden tomar solas: en la pestaña «Instantáneas» de la máquina, «Automáticas» toma una antes de cada
inicio, o cada hora, 4 horas, día o semana, y conserva las últimas que elijas. Está apagado hasta que lo actives. Solo se
borran las automáticas, nunca las que tomas tú.

Al eliminar, la máquina o el contenedor va a la papelera: se oculta, sigue intacto y se recupera al
instante. Solo se borra desde ahí. Los clones completos muestran su avance y se pueden
cancelar; los enlazados quedan listos al momento y solo ocupan lo que cambie.

Windows 11 se puede instalar sin responder preguntas: BoxEmu lo ofrece al elegir su ISO
(necesita `xorriso`). La ventana tiene dos vistas: lista con detalle (Ctrl+1) y tabla para actuar sobre varias a la vez
(Ctrl+2). El inicio resume qué corre y cuánto consume, Ctrl+K busca cualquier acción y en «Ver» se
elige tema claro, oscuro o el del sistema.

«Filtrar», junto al buscador, reduce la lista por estado y por tipo. La pestaña «Consumo» de cada máquina
y contenedor tiene gráficas de su procesador, memoria, disco y red de los últimos cinco minutos.

En «Discos e imágenes» se crean discos (tamaño, formato, lugar y la máquina a la que van), se importan o duplican, y luego se cambia cualquiera de esas cosas. Se añaden ISO, de tus carpetas o del catálogo, y se
les cambia el nombre o el lugar. Las imágenes de contenedores se actualizan, renombran y guardan o cargan de un archivo.
Los volúmenes pueden ser normales, una carpeta de este equipo o una de la red (NFS o SMB), y se copian con otro nombre o
de Docker a Podman. Lo que está en uso no se puede borrar.
Un volumen se puede vaciar, y al copiarlo sus contenedores pueden pasar a la copia. Un disco se conecta o se quita con la máquina
encendida (VirtIO, SCSI o USB) y se compacta para recuperar el espacio que ya no usa. Las «Ubicaciones» son las carpetas donde se guardan
discos e ISO: añade una de otra unidad, renómbrala o quítala de la lista sin borrar sus archivos.
También están los discos de VirtualBox y de Proxmox, con la máquina que usa cada uno: se crean, se agrandan, se mueven, se duplican, se desconectan y se borran los que no usa nadie.
VirtualBox solo agranda discos VDI y VHD de máquinas apagadas y sin instantáneas; en Proxmox, cada disco se crea para una máquina,
y borrar el que dejó una que ya no existe pide además el permiso `Datastore.Allocate`.
Los de VirtualBox además se renombran, se compactan, se importan (VDI, VMDK o VHD) y se quitan de la lista cuando su archivo ya no existe. En Proxmox un disco
pasa a otro almacén del mismo nodo, también con la máquina encendida; si es de un contenedor, apágalo antes.
Para duplicar un disco, su máquina debe estar apagada. En Proxmox la copia queda conectada a la máquina que elijas, y los discos de contenedores no se pueden copiar.

En «Redes» se ven, crean, editan y eliminan las redes de libvirt y Docker, con su puerta de enlace, rango de direcciones, dirección fija por máquina,
IPv6 y dominio, y se conectan contenedores, con otro nombre o dirección fija si hace falta. También están las de
VirtualBox: las NAT se crean, editan y eliminan, y las «solo anfitrión» e internas se ven con las máquinas que las usan.

Elige varias con Ctrl o Mayús para iniciarlas, apagarlas, agruparlas o mandarlas a la papelera a la vez, y arrastra
máquinas a un grupo para moverlas. Lo creas con Máquina → «Grupo nuevo…» o soltando una máquina sobre
otra, y puede mezclar QEMU/KVM, VirtualBox y Docker. Con el botón derecho sobre un grupo, lo inicias o apagas entero.
Las máquinas de QEMU/KVM pueden iniciarse solas: Configuración → General.
En pantalla completa, lleva el ratón al borde superior para ver la barra con los menús.

Para emular ARM instala `qemu-system-arm` y `qemu-efi-aarch64`; aparecerá en
«Virtualización» al crear una máquina. RISC-V necesita un firmware que Ubuntu y Debian no
ofrecen completo.

En Archivo → «Importar máquina» se copian máquinas de VirtualBox (`.ova`, `.ovf`, `.vbox`) y
VMware (`.vmx`, `.ova`, `.ovf`). La original no se modifica. Máquina → «Exportar» hace lo contrario: guarda
una máquina apagada en un `.ova` para VirtualBox, VMware u otro BoxEmu.

## Windows

Para Windows de 64 bits. Hay dos formas de usarlo:

- **Instalador** (`BoxEmu-*-windows-x64-setup.exe`): añade BoxEmu al menú Inicio, solo para tu cuenta y sin permisos de administrador.
- **Sin instalar** (`BoxEmu-*-windows-x64.zip`): descomprime la carpeta donde quieras y abre `BoxEmu.exe`.

El programa no está firmado, así que Windows avisa la primera vez: «Más información» → «Ejecutar de todas formas». Antes puedes comprobar
la descarga: compara el resultado de `Get-FileHash BoxEmu-*-windows-x64*` en PowerShell con el archivo `SHA256SUMS` de esa versión.

| Qué | En Windows |
|---|---|
| Proxmox VE | Ver, controlar y administrar. Las pantallas se ven siempre por VNC, también las de máquinas SPICE y contenedores |
| Docker y Podman | Los de este equipo, con Docker Desktop o una máquina de Podman en marcha, y el Docker de otro equipo por SSH |
| VirtualBox | Las máquinas que ya tengas |
| QEMU/KVM, otros servidores de libvirt, Incus | No están disponibles |

- Por VNC no hay sonido, portapapeles compartido, USB ni envío de archivos.
- Tras hacer clic en la pantalla, la tecla Windows, Alt+Tab, Alt+F4 y atajos parecidos van a la máquina. Ctrl derecho te los devuelve.
  Ctrl+Alt+Supr siempre se queda en tu equipo: envíalo desde el menú.
- Docker en otro equipo por SSH usa el programa `ssh` que trae Windows. Conéctate antes una vez desde una terminal, para aceptar el
  servidor, y usa una clave sin contraseña o cargada en el agente de SSH.
- Para actualizar, usa «Actualizar ahora» en el aviso de versión nueva, o Ayuda → Buscar versiones nuevas. Con el `.zip`, reemplaza la carpeta. Tus conexiones y ajustes se conservan,
  también al desinstalar BoxEmu.

## macOS

Para Mac con chip de Apple (M1 o posterior) y macOS 13 o posterior. No hay versión para los Mac con Intel.

Abre `BoxEmu-*-macos-arm64.dmg` y arrastra BoxEmu a Aplicaciones. El programa no está firmado con una cuenta de Apple, así que macOS lo
bloquea la primera vez: intenta abrirlo y después elige «Abrir igualmente» en Ajustes del Sistema → Privacidad y seguridad. Antes puedes
comprobar la descarga: compara el resultado de `shasum -a 256 BoxEmu-*-macos-arm64.dmg` con el archivo `SHA256SUMS` de esa versión.

| Qué | En macOS |
|---|---|
| Proxmox VE | Ver, controlar y administrar. Las pantallas se ven siempre por VNC, también las de máquinas SPICE y contenedores |
| Docker y Podman | Los de este Mac, con Docker Desktop, OrbStack, Colima, Rancher Desktop o una máquina de Podman en marcha, y el Docker de otro equipo por SSH |
| VirtualBox | Las máquinas que ya tengas |
| QEMU/KVM, otros servidores de libvirt, Incus | No están disponibles |

- Por VNC no hay sonido, portapapeles compartido, USB ni envío de archivos.
- La primera vez que te conectes a un servidor de tu red, macOS pregunta si BoxEmu puede buscar dispositivos en ella: elige «Permitir», o
  no podrá conectarse. Se cambia en Ajustes del Sistema → Privacidad y seguridad → Red local.
- La tecla anfitriona es ⌘ derecha. En la máquina, ⌘ es la tecla Windows y ⌥ es Alt. macOS se queda con algunos atajos, como ⌘Tab.
- Docker en otro equipo por SSH: conéctate antes una vez desde Terminal, para aceptar el servidor, y usa una clave sin contraseña o
  cargada en el agente de SSH.
- Para actualizar, descarga el `.dmg` nuevo y reemplaza BoxEmu en Aplicaciones. Tus conexiones y ajustes se conservan.

## Proxmox VE

### Qué necesitas

- La dirección del servidor o de cualquier nodo del clúster. Desde este equipo hay que llegar al puerto **8006** y, solo para las
  pantallas SPICE y la consola de los contenedores, al **3128**.
- Un token de API de Proxmox. BoxEmu no usa tu contraseña.
- Un llavero del sistema (GNOME Keyring, KWallet o KeePassXC) y `gir1.2-secret-1` para recordar el token. Sin ellos funciona, pero el
  token solo se recuerda hasta cerrar BoxEmu. En Windows se usa el Administrador de credenciales y en macOS el Llavero, sin instalar nada.

### Crear el token

En la terminal del servidor (nodo → Shell), como `root`:

    pveum role add BoxEmu --privs "VM.Audit VM.PowerMgmt VM.Console Sys.Audit VM.Snapshot VM.Backup VM.Clone VM.Allocate VM.Config.CPU VM.Config.Memory VM.Config.Disk VM.Config.CDROM VM.Config.Network VM.Config.Options VM.Config.HWType Datastore.Audit Datastore.AllocateSpace SDN.Use"
    pveum user add boxemu@pve
    pveum acl modify / --users boxemu@pve --roles BoxEmu
    pveum user token add boxemu@pve app --privsep 0

La última muestra el ID del token (`boxemu@pve!app`) y su secreto (`value`), que Proxmox no vuelve a enseñar. En la página web se hace en
Datacenter → Permissions: Roles, Users, Permissions → Add y API Tokens. Ahí desmarca «Privilege Separation» o dale permisos propios al
token: si no, conecta pero no ve ninguna máquina.

| Privilegio | Para qué sirve |
|---|---|
| `VM.Audit` | Ver las máquinas, su configuración y su consumo. El único obligatorio |
| `VM.PowerMgmt` | Encender, apagar, reiniciar y forzar el apagado |
| `VM.Console` | Abrir la pantalla de las máquinas y la consola de los contenedores |
| `Sys.Audit` | Medir el procesador respecto a todo el nodo, y ver las tareas que iniciaron otros |
| `VM.Snapshot` | Tomar, restaurar y eliminar instantáneas |
| `VM.Backup` | Hacer, ver y eliminar respaldos. Restaurarlos pide también `VM.Allocate` |
| `VM.Clone` y `VM.Allocate` | Clonar. `VM.Allocate` solo, además, crear y eliminar |
| `VM.Config.*` | Cambiar nombre, notas, procesadores, memoria, discos, disco óptico y red |
| `Datastore.Audit` y `Datastore.AllocateSpace` | Ver los almacenes y guardar en ellos discos y respaldos |
| `SDN.Use` | Conectar a una red (Proxmox 8 o posterior; en la versión 7 no existe: quítalo de la orden) |

**Solo ver y encender**, sin poder cambiar ni borrar nada: crea el rol con `"VM.Audit VM.PowerMgmt VM.Console Sys.Audit"`.
BoxEmu solo ofrece lo que el token puede hacer.

**Solo mirar:** usa el rol `PVEAuditor`, que ya viene con Proxmox. BoxEmu desactiva las acciones, y el servidor las rechaza de todos modos.

    pveum user add mira@pve
    pveum acl modify / --users mira@pve --roles PVEAuditor
    pveum user token add mira@pve app --privsep 0

**Solo algunas máquinas:** en vez de `/`, da el permiso en cada una, por ejemplo `pveum acl modify /vms/100 --users boxemu@pve --roles BoxEmu`.

**Si creaste el rol con BoxEmu 0.31 o anterior**, dale los permisos nuevos y espera un minuto; no hay que cambiar el token:

    pveum role modify BoxEmu --privs "VM.Audit VM.PowerMgmt VM.Console Sys.Audit VM.Snapshot VM.Backup VM.Clone VM.Allocate VM.Config.CPU VM.Config.Memory VM.Config.Disk VM.Config.CDROM VM.Config.Network VM.Config.Options VM.Config.HWType Datastore.Audit Datastore.AllocateSpace SDN.Use"

### Añadir la conexión

1. Archivo → Añadir conexión → Proxmox VE. Escribe el servidor (`192.168.1.10`, `pve.ejemplo.com` o la dirección copiada del navegador), el
   ID del token y el secreto.
2. Si tu equipo no conoce a quien firmó el certificado, BoxEmu muestra su huella SHA-256. Compárala con la de nodo → System → Certificates,
   o con esta orden, y acéptala solo si es la misma. El token no se envía antes:

        openssl x509 -in /etc/pve/local/pve-ssl.pem -noout -fingerprint -sha256

   Si subiste un certificado propio, el archivo es `/etc/pve/local/pveproxy-ssl.pem`.
3. El servidor aparece en la lista de la izquierda. Con un nodo basta: se muestran las máquinas de todo el clúster.

Para cambiar la dirección o el token, elige el servidor en la lista, pulsa «Quitar conexión» y añádelo otra vez. Las máquinas no se tocan.

### Ver la pantalla

«Ver pantalla» abre cualquier máquina encendida, y «Abrir terminal», la consola de un contenedor; si una consola se ve vacía, pulsa Intro.
BoxEmu usa lo que la máquina tenga en Hardware → Display:

| Pantalla en Proxmox | Cómo se ve | Puerto | Qué ofrece |
|---|---|---|---|
| Default, Standard VGA, VMware… | VNC | 8006 | Imagen, teclado y ratón. No hay que cambiar nada. Varias personas pueden verla a la vez |
| Serial terminal | VNC | 8006 | Una consola de texto |
| SPICE, y VirtIO-GPU en versiones recientes | SPICE | 3128 | Además, portapapeles compartido, sonido, envío de archivos, USB y varios monitores |

Para cambiar a SPICE, elígelo en Hardware → Display (o ejecuta `qm set 100 --vga qxl`), y después **apaga la máquina y vuelve a
encenderla**; reiniciarla desde dentro no basta. «SPICE dual monitor» y las siguientes le dan varios monitores. Para pasar dispositivos
USB, añade en Hardware un USB de tipo «Spice port». Para el portapapeles y la resolución automática, instala las herramientas dentro de la
máquina: `spice-vdagent` en Linux, o el disco virtio-win en Windows.

«Abrir en el navegador» va a la máquina en la página de Proxmox.

### Administrar

| Qué | Dónde | Detalles |
|---|---|---|
| Crear | Nueva → Nueva en Proxmox | Máquinas con una ISO del servidor, o contenedores con una de sus plantillas. Ambas se suben o descargan en la página de Proxmox |
| Configurar | Configuración | Nombre, notas, procesadores, memoria, inicio automático, discos, disco óptico y red. Encendida, lo que no se pueda aplicar al momento espera a que la apagues y la enciendas, y BoxEmu lo dice |
| Discos | Configuración → Almacenamiento | Añadir, agrandar y quitar. El que quitas queda «sin usar»: puedes conectarlo otra vez o eliminarlo para siempre |
| Instantáneas | Pestaña «Instantáneas» | De una máquina encendida puedes guardar también la memoria. Si no la guardas, al restaurarla queda apagada. El almacén debe admitirlas: LVM-thin, ZFS, Btrfs, Ceph, o discos qcow2 |
| Respaldos | Más → Respaldos | Se hacen con la máquina encendida o apagándola. Se restauran encima, con la máquina apagada, o en una nueva |
| Clonar | Más → Clonar | Apagada. El clon enlazado solo se puede hacer de una plantilla |
| Eliminar | Más → Mover a la papelera | En la papelera sigue intacta en el servidor. «Eliminar para siempre» la borra con sus discos y conserva sus respaldos |

Las instantáneas no sustituyen a los respaldos: están en el mismo disco que la máquina.

### Si algo falla

| Qué ves | Qué revisar |
|---|---|
| No responde en el puerto 8006 | La dirección, el cortafuegos, y que puedas abrir `https://servidor:8006` en el navegador |
| Proxmox no aceptó el token | Que el ID esté completo (`usuario@pve!nombre`), que el secreto sea el correcto y que el token no haya caducado |
| Conecta pero no muestra máquinas | «Privilege Separation»: el token necesita permisos propios, o créalo de nuevo con `--privsep 0` |
| Los botones están desactivados o no aparecen | El token no tiene ese permiso: mira la tabla de privilegios. Al cambiarlos, BoxEmu tarda hasta un minuto en verlo |
| No aparecen almacenes, ISO o plantillas | Faltan `Datastore.Audit` y `Datastore.AllocateSpace`, o ese almacén no admite ese contenido (Datacenter → Storage → Content) |
| El almacén no admite instantáneas | Los contenedores en una carpeta (`local`) no las admiten: usa LVM-thin, ZFS, Btrfs o Ceph, o haz respaldos |
| El token no puede abrir pantallas | Falta `VM.Console`: usa la orden `pveum role modify` de arriba |
| No se puede abrir la pantalla | Con SPICE y contenedores, el puerto 3128 del servidor está cerrado o bloqueado |
| El certificado cambió | Si lo renovaste, quita la conexión y añádela otra vez. Si no, no sigas: alguien puede estar suplantando al servidor |
| Se perdió la imagen | La máquina se reinició o se abrió en otro sitio: pulsa «Verla aquí» |

### Qué se guarda y cómo retirarle el acceso

El secreto está en el llavero del sistema, y la huella aprobada en `~/.local/share/boxemu/proxmox.json` (en
Windows, dentro de `%LOCALAPPDATA%\BoxEmu`). La conexión, sin el secreto, está en
la configuración de BoxEmu. «Quitar conexión» borra las tres cosas. Para retirar el acceso en el servidor:

    pveum user token remove boxemu@pve app
    pveum user delete boxemu@pve
    pveum role delete BoxEmu

## Idiomas

BoxEmu usa el idioma de tu sistema; se cambia en Ver → Idioma. Está en inglés, español, alemán, francés,
italiano, portugués de Brasil, polaco, ruso, japonés, coreano y chino simplificado. Salvo el español,
aún no los ha revisado ninguna persona nativa: se agradecen correcciones, en
`boxemu/locale/<idioma>/LC_MESSAGES/boxemu.po`. Para añadir otro: `python3 tools/translations.py nl`, traduce
su archivo, vuelve a ejecutar el programa y añade el idioma a `NAMES` en `boxemu/i18n.py`.

## Estructura

- `boxemu/domxml.py`: crea y edita el XML, conservando lo que no reconoce.
- `boxemu/backend.py`: operaciones de libvirt, sin Qt.
- `boxemu/containers.py`: Docker y Podman por su API local; `hub.py` busca en Docker Hub.
- `boxemu/compose.py`: proyectos de Compose, con el programa `docker compose`; `docker_run.py` entiende un `docker run` pegado.
- `boxemu/container_files.py`: archivos de contenedores y volúmenes, y copias de volúmenes.
- `boxemu/image_updates.py`, `cleanup.py`, `diagnosis.py` y `registries.py`: imágenes nuevas, espacio sin usar, por qué se detuvo un
  contenedor y registros privados.
- `boxemu/external.py`: VirtualBox y QEMU suelto.
- `boxemu/coexist.py`: reparto de núcleos entre VirtualBox y KVM.
- `boxemu/osinfo.py`, `advice.py` y `recipes.py`: reconocer sistemas y recomendar.
- `boxemu/unattended.py`, `boxemu/autoinstall.py`: respuestas para instalar Windows 11, Ubuntu, Debian,
  Fedora y FreeBSD.
- `boxemu/disks.py`: reconoce un disco que ya existe.
- `boxemu/cloudimages.py` y `download.py`: imágenes de nube oficiales y descargas comprobadas.
- `boxemu/incus.py`: contenedores LXC por la API local de Incus.
- `boxemu/vnc.py` y `boxemu/ui/vnc_screen.py`: cliente VNC por websocket y su imagen.
- `boxemu/proxmox.py`: máquinas y contenedores de Proxmox VE por su API.
- `boxemu/proxmox_manage.py` y `boxemu/ui/proxmox_dialog.py`: crearlos, configurarlos, respaldarlos, clonarlos y eliminarlos.
- `boxemu/isos.py`: lista de ISO de instalación oficiales.
- `boxemu/storage.py`: ubicaciones, conectar discos en caliente y compactar.
- `boxemu/media.py`: discos e imágenes de todas las conexiones.
- `boxemu/networks.py`: redes de libvirt, Docker y VirtualBox.
- `boxemu/display.py`: cómo llegar a la pantalla de una máquina de libvirt, de aquí o por SSH.
- `boxemu/firmware.py`: configuración de arranque UEFI de cada instantánea.
- `boxemu/autosnap.py`: instantáneas automáticas.
- `boxemu/trash.py`: papelera.
- `boxemu/usage.py`: consumo del equipo, las máquinas y los contenedores.
- `boxemu/exporter.py`: guarda una máquina en `.ova`.
- `boxemu/importer.py`: lectura de máquinas de VirtualBox y VMware.
- `boxemu/system_check.py`: verificación del equipo y diferencias entre sistemas.
- `boxemu/viewer.py`: ventana de la máquina (GTK y spice-gtk), en un proceso aparte.
- `boxemu/container_config.py`: configuración de un contenedor existente, al momento o creándolo de nuevo.
- `boxemu/qtviewer.py`: visor nuevo en Qt, sin GTK, en pruebas (Ver → Usar el visor nuevo). La pantalla está en
  `ui/spice_screen.py`, el teclado en `keycodes.py` y `ui/wayland.py`,
  el portapapeles en `clipboard.py` y el envío de archivos en `file_transfer.py`.
- `boxemu/microphone.py`: permiso para usar el micrófono, en los dos visores.
- `boxemu/virt.py` y `spice.py`: hacen opcionales libvirt y SPICE; `windows.py` y `macos.py`: lo propio de Windows y de macOS.
- `boxemu/i18n.py` y `locale/`: idioma y traducciones; `launcher.py`: menú de aplicaciones; `updates.py`: aviso de
  versiones nuevas.
- `boxemu/ui/`: ventana principal, creación, configuración e instantáneas (PySide6).

## Paquetes

    python3 packaging/build.py              # .deb y AppImage en dist/
    python packaging/build_windows.py         # en Windows: BoxEmu.exe y su .zip
    python3 packaging/build_macos.py          # en un Mac: BoxEmu.app y su .dmg

Al subir una etiqueta `v1.2.3` igual a `__version__` se construye, prueba y publica esa versión.

## Pruebas

    python3 -m unittest                       # rápidas
    BOXEMU_QEMU_TESTS=1 python3 -m unittest   # con máquinas QEMU desechables
    BOXEMU_DOCKER_TESTS=1 python3 -m unittest tests.test_containers   # también test_compose, test_gui_docker…

## Limitaciones

- VirtualBox y KVM pueden congelar una máquina si coinciden en un núcleo del procesador. BoxEmu
  les reparte los núcleos, así que cada uno usa la mitad mientras estén juntos. Inicia las de
  VirtualBox desde BoxEmu: si ya estaban encendidas no se puede, y te lo explica.
- La ventana propia muestra las máquinas SPICE y VNC, de este equipo y de servidores por SSH. Sin
  spice-gtk (para SPICE), o en servidores a los que se llega de otra forma, se usa `virt-viewer`; sin
  gráficos, `virsh console`. VNC no lleva sonido, portapapeles, archivos ni USB.
- El reenvío de puertos lo activa BoxEmu: con la máquina iniciada desde otra herramienta,
  se aplica al abrir BoxEmu.
- Crear máquinas solo funciona en conexiones QEMU/KVM.
- Un disco existente solo se puede usar en la conexión de usuario. Si se compone de varios archivos, deben
  estar en la misma carpeta.
- Las gráficas de consumo empiezan al abrir BoxEmu y se detienen mientras su ventana está oculta. La red de
  una máquina con el NAT predeterminado necesita `qemu-guest-agent` dentro; VirtualBox y QEMU suelto no la muestran.
- La instalación automática es solo para Windows 11, Ubuntu (Server, y Desktop 24.04 o posterior), Debian (12
  y 13), Fedora (44 y 45) y FreeBSD (15.2), en la conexión de usuario. Todos menos
  Windows necesitan `xorriso`. Debian y Fedora necesitan Internet y su imagen «netinst» o DVD, no la live. FreeBSD
  necesita su imagen «disc1» o DVD y, mientras instala, espacio para una copia de ella; no trae escritorio.
- Las máquinas DOS no tienen carpetas compartidas, portapapeles común ni USB: pasa los archivos en una imagen ISO o de
  disquete. Se apagan con «Forzar apagado» o, en FreeDOS, escribiendo `fdapm poweroff`.
- Las máquinas con Windows antiguos no tienen UEFI ni carpetas compartidas, y no reciben actualizaciones de seguridad:
  desconecta su cable de red si no lo necesitan.
- La lista de ISO de instalación solo tiene imágenes para PC de 64 bits. BoxEmu compara cada archivo con la suma que publica su proyecto, por HTTPS, pero no comprueba firmas. La
  lista de Linux Mint sale de kernel.org, uno de sus espejos. Windows no está: Microsoft solo lo ofrece en su página.
- OpenBSD se reconoce, pero su instalador se responde a mano.
- Editar una red de Docker o Podman la crea de nuevo y reconecta sus contenedores, que pierden sus conexiones un momento. Solo se
  editan las de tipo puente que no son de Compose, y Podman no dice qué direcciones se fijaron a mano: pasan a ser automáticas.
- Compactar solo recupera lo que el sistema de dentro ya soltó (`fstrim`, u optimizar las unidades en Windows); encendida, necesita el
  agente invitado. Los discos que comparten datos con clones enlazados no se compactan. En VirtualBox solo se recupera el espacio lleno de ceros, con la máquina apagada.
- Las redes de libvirt se renombran con sus máquinas apagadas, y las de Docker o Podman sin contenedores.
- Las redes «solo anfitrión» de VirtualBox se crean y se cambian en VirtualBox.
- De VMware solo se importan máquinas; todavía no se listan ni se controlan.
- En la conexión del sistema, cancelar un clon espera a que termine el disco en curso.
- Compose necesita su programa (`docker compose`). Un proyecto cuyos archivos no están en este equipo solo se enciende y apaga.
- El buscador de Docker Hub solo muestra
  imágenes públicas. BoxEmu no guarda contraseñas: lo hace `docker login`.
- Podman no puede comprobar si hay imágenes nuevas sin descargarlas. Sus pods no se crean ni se cambian desde BoxEmu, y verlos exige
  Podman 4 o posterior.
- El Docker de otro equipo necesita acceso por SSH con clave y el programa `docker` allá. Los archivos de Compose, compilar y los
  registros solo funcionan con el motor de este equipo.
- Ver los archivos exige el contenedor encendido y un intérprete de órdenes en su imagen. Copiarlos, Python 3.10.12, 3.11.4 o 3.12.
- Contenedores LXC: solo los de Incus en este equipo. No aparecen sus máquinas virtuales, instantáneas, redes ni almacenamiento, y no
  se admite LXD. Quien está en el grupo «incus» pero no en «incus-admin» no puede redirigir puertos. Si Docker está en el
  mismo equipo, su cortafuegos puede dejarlos sin Internet: BoxEmu muestra la orden que lo permite, pero no cambia el cortafuegos.
- Proxmox VE: las máquinas que se ven por VNC no tienen portapapeles, sonido, archivos ni USB. No se suben ISO ni
  plantillas, no se mueven discos ni máquinas entre nodos, ni se programan respaldos o instantáneas: eso se hace en su página.
  Los contenedores no se pausan, y una máquina pausada desde otro sitio tarda hasta 20 segundos en verse en pausa.
  Sin llavero (`gir1.2-secret-1`), hay que escribir el token cada vez.
- La aceleración 3D (Configuración → Pantalla) es solo para máquinas Linux en la conexión de usuario de este equipo. Con ella
  no hay vista previa, ni se puede guardar el estado o tomar instantáneas encendida. La imagen es
  tan fluida como el monitor si el controlador gráfico sabe compartirla con la ventana; si no, se queda en unas 33 por segundo.
- Con carpetas compartidas conectadas no se puede guardar el estado ni tomar
  instantáneas encendida; en el invitado escribe el usuario 1000, no root.
- Las instantáneas automáticas cada cierto tiempo necesitan BoxEmu abierto. Una máquina encendida deja de responder hasta que
  termina cada una; las que no se pueden tomar encendida (3D, carpetas compartidas, UEFI) esperan a que se apague.
- Con UEFI, las instantáneas exigen apagar la máquina; incluyen su configuración de arranque (NVRAM) solo en
  `qemu:///session`, y nunca el TPM.
- Un clon UEFI estrena NVRAM y TPM; un Windows con BitLocker pedirá la clave.
- Las carpetas compartidas se montan solas en `/mnt` al arrancar una máquina Linux, si su sistema tiene systemd 254 o
  posterior (por ejemplo, Debian 13, Ubuntu 24.04 y Fedora 45). Una añadida en marcha aparece al momento solo si
  `qemu-guest-agent` puede ejecutar órdenes, como en Debian y Ubuntu; en Fedora, en el siguiente arranque.
- Solo se exportan máquinas x86 de este equipo; no se incluyen las instantáneas,
  el TPM, las carpetas compartidas ni el reenvío de puertos, y sus redes pasan a NAT. VirtualBox
  no lee si usa UEFI: activa EFI ahí antes de iniciarla.
- Los clones enlazados solo funcionan en la conexión de usuario y con máquinas sin instantáneas. Comparten un disco de
  solo lectura (`*.boxemu-base.qcow2`) que debe quedarse en su carpeta; se borra con la última máquina que lo usa.
- Los dispositivos USB se pasan con la ventana de la máquina abierta: a mano (Dispositivos → USB) o solos, si marcas «Pasar
  siempre» ahí o en Configuración. Si está montado, BoxEmu lo desmonta antes, con `udisksctl`. Si el proceso de la ventana
  muere de golpe, desenchúfalo y vuelve a conectarlo.

## Licencia

GPL-3.0. Consulta [LICENSE](LICENSE).

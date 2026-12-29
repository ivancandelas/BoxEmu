# Capturas del README en Windows y Mac, con marco y datos inventados. BOXEMU_LANG=en|es readme_so.py destino (desde la carpeta del código)
import sys,time,uuid; import os; sys.path.insert(0,os.getcwd())
from PySide6.QtWidgets import QApplication; app=QApplication([])
from boxemu.ui.icons import app_icon; app.setWindowIcon(app_icon())
from boxemu.backend import VM,RUNNING,OFF,PAUSED,SESSION; from boxemu.containers import Container,DOCKER; from boxemu.domxml import new_domain; from boxemu.usage import Equipment,Meter,Load
from boxemu.ui import theme,main_window as M; from boxemu.i18n import LANGUAGE,tr,trc; T=(lambda es,en: en if LANGUAGE=='en' else es)
import xml.etree.ElementTree as ET; GB=2**30
def vm(n,os_,mem,cpu,st):
    c=new_domain(n,os_,mem,cpu); c.root.set('type','kvm'); return VM(SESSION,str(uuid.uuid5(uuid.NAMESPACE_DNS,n)),n,st,ET.tostring(c.root,encoding='unicode'),2)
def box(n,img,st,grp='',svc='',ports=(),nets=(),mounts=()): return Container(DOCKER,uuid.uuid5(uuid.NAMESPACE_DNS,n).hex*2,n,st,trc('container','Running') if st==RUNNING else tr('Stopped'),img,grp,svc,ports,nets,mounts)
V=[vm(T('Fedora de escritorio','Fedora desktop'),'linux',4096,4,RUNNING),vm(T('Servidor Debian','Debian server'),'linux',2048,2,OFF),vm('Windows 11','win11',8192,4,OFF)]
B=[box(T('tienda','shop')+'-db-1','postgres:17',RUNNING,T('tienda','shop'),'db',('5432 → 5432/tcp'+tr(' (this computer only)'),),((T('tienda','shop')+'_default','172.20.0.2'),),(('/var/lib/postgresql/data',T('tienda_datos','shop_data')),)),box(T('tienda','shop')+'-web-1','nginx:alpine',RUNNING,T('tienda','shop'),'web',('8080 → 80/tcp'+tr(' (this computer only)'),),((T('tienda','shop')+'_default','172.20.0.3'),),(('/usr/share/nginx/html',T('tienda','shop')+'_web'),)),box('cache','redis:7-alpine',OFF)]
LOG='\n'.join(f'172.20.0.1 - - "GET {p} HTTP/1.1" 200 {n}' for p,n in (('/',5120),(T('/estilos.css','/styles.css'),2210),(T('/productos','/products'),8841),(T('/productos','/products')+'/12',4310),(T('/carrito','/cart'),1932),(T('/imagenes','/images')+'/logo.svg',988)))
from boxemu.proxmox import describe; from boxemu.external import describe_vbox,VBOX as X
P='proxmox://boxemu@pve!app@pve.example.com:8006'
def g(i,n,kind,st,mem,cpu): return describe(P,{'type':kind,'vmid':i,'name':n,'status':st,'node':'pve','maxmem':mem*GB,'maxcpu':cpu},{'ostype':'l26' if kind=='qemu' else 'debian','scsi0' if kind=='qemu' else 'rootfs':f'local-lvm:vm-{i}-disk-0,size=32G','net0':'virtio=BC:24:11:00:00:01,bridge=vmbr0' if kind=='qemu' else 'name=eth0,bridge=vmbr0,ip=dhcp'})
PV=[g(100,T('servidor-web','web-server'),'qemu','running',4,2),g(101,T('correo','mail'),'lxc','running',1,1)]
XV=[describe_vbox(X,{'name':'Ubuntu 24.04','UUID':'7a4b1b7c-0000-4000-8000-000000000001','VMState':'poweroff','ostype':'Ubuntu_64','memory':'4096','cpus':'2','vram':'32','nic1':'nat'})]
class Host:
    interval=1; session=True; can_create=can_import=can_network=True; local=True; limits=cpus=None
    def __init__(self,u): self.uri=u
    def list_vms(self): return {P:PV,X:XV}.get(self.uri,B)
    def log_text(self,*a): return LOG
    def screenshot(self,*a): return None
    def counters(self): return {}
    def snapshots(self,*a): return []
    hide_empty=False
    def __getattr__(self,n):
        if n.startswith('__'): raise AttributeError(n)
        return lambda *a,**k: None
M.open_host=Host; LOADS={PV[0].key:Load(7.0,1.8*GB),PV[1].key:Load(1.0,.3*GB),B[0].key:Load(1.4,.18*GB),B[1].key:Load(.6,.03*GB)}
Meter.read=lambda s,h:{k:v for k,v in LOADS.items() if k[0]==h.uri}; Meter.equipment=lambda *a,**k:Equipment(18.0,9.4*GB,32*GB,210*GB,512*GB)
w=M.MainWindow([DOCKER,P,X]); theme.setup('light'); w.show(); a=w.screen().availableGeometry(); fw,fh=w.frameGeometry().width()-w.width(),w.frameGeometry().height()-w.height()
w.resize(min(1230,a.width()-fw-16),min(740,a.height()-fh-16)); w.move(a.x()+8,a.y()+8)
def spin(s):
    t=time.time()
    while time.time()-t<s: app.processEvents(); time.sleep(.02)
spin(3); w.go_to(B[1].key); w.raise_(); w.activateWindow(); spin(4); w.setFocus(); spin(.5); f=w.frameGeometry(); print(app.platformName(),a,f,w.screen().devicePixelRatio())
if sys.platform=='darwin':
    import subprocess; subprocess.run(['screencapture','-x','-R',f'{f.x()},{f.y()},{f.width()},{f.height()}',sys.argv[1]],check=True)
elif sys.platform=='win32': w.screen().grabWindow(0,f.x(),f.y(),f.width(),f.height()).save(sys.argv[1])
else: w.grab().save(sys.argv[1])
w.timer.stop(); w.close()

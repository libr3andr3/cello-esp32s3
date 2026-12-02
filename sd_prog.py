#!/usr/bin/env python3
"""Escribe el programa de Cello en su tarjeta SD.

  sd_prog.py tarjeta [montaje]   la SD está en el lector de ESTA computadora: copia prog/cello.py y apps/
  sd_prog.py usb                 la SD está en Cello: lo sube por USB (monitor), verifica y recarga el programa
  sd_prog.py app <script.py> [args]   sube un programa a apps/ de la SD de Cello y lo ejecuta

En Cello, main.py (flash) lee /sd/prog/cello.py al arrancar; sin SD, si falla, o con el botón ROJO
apretado al encender, usa la copia de la flash.
"""
import base64, glob, hashlib, json, os, shutil, sys, time, urllib.request

DIR = os.path.dirname(os.path.abspath(__file__))
PROG = os.path.join(DIR, "device", "cello.py")
APPS = os.path.join(DIR, "device", "apps")
URL = "http://127.0.0.1:%s" % os.environ.get("CELLO_HTTP", "8765")


def sha(b):
    return hashlib.sha256(b).hexdigest()


def compila(ruta):
    compile(open(ruta, "rb").read(), ruta, "exec")     # solo revisa la sintaxis antes de mandarlo


# ---------------------------------------------------------------- tarjeta en esta computadora
def buscar_tarjeta():
    for m in sorted(glob.glob("/media/%s/*" % os.environ.get("USER", "")) + glob.glob("/run/media/*/*")):
        if os.path.isdir(os.path.join(m, "prog")) or os.path.exists(os.path.join(m, "cello_test.txt")) or glob.glob(m + "/v_*.wav"):
            return m
    return None


def tarjeta(montaje=None):
    m = montaje or buscar_tarjeta()
    if not m or not os.path.isdir(m):
        sys.exit("no encuentro la SD de Cello montada en esta computadora (pásame la ruta de montaje)")
    compila(PROG)
    os.makedirs(os.path.join(m, "prog"), exist_ok=True)
    dst = os.path.join(m, "prog", "cello.py")
    if os.path.exists(dst):
        shutil.copyfile(dst, os.path.join(m, "prog", "cello.anterior"))
    datos = open(PROG, "rb").read()
    open(dst + ".nuevo", "wb").write(datos)
    os.replace(dst + ".nuevo", dst)
    os.makedirs(os.path.join(m, "apps"), exist_ok=True)
    apps = sorted(glob.glob(APPS + "/*.py"))
    for a in apps:
        shutil.copyfile(a, os.path.join(m, "apps", os.path.basename(a)))
    os.sync()
    if sha(open(dst, "rb").read()) != sha(datos):
        sys.exit("la copia en la tarjeta no coincide; vuelve a intentarlo")
    print("programa escrito en %s (%d bytes, sha %s) + %d apps" % (dst, len(datos), sha(datos)[:12], len(apps)))
    print("ahora: expulsa la tarjeta, ponla en Cello y reinícialo (o desconecta y conecta el USB)")


# ---------------------------------------------------------------- tarjeta en Cello, por USB
def cmd(linea, timeout=60):
    req = urllib.request.Request(URL + "/cmd", data=linea.encode(), headers={"X-Quiet": "1"})
    d = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    if not d["ok"]:
        raise RuntimeError("%s -> %s" % (linea.split()[0], d["out"][-3:]))
    return d["out"]


def post(ruta, cuerpo=b""):
    urllib.request.urlopen(urllib.request.Request(URL + ruta, data=cuerpo), timeout=10).read()


def linea_libre():
    try:
        e = json.loads(urllib.request.urlopen("http://127.0.0.1:8766/estado", timeout=2).read())["estado"]
    except Exception:
        return True
    return e == "libre"


def subir(local_bytes, remoto):
    for o in range(0, max(len(local_bytes), 1), 1500):
        cmd("fput %s.nuevo %s %s" % (remoto, "w" if o == 0 else "a", base64.b64encode(local_bytes[o:o + 1500]).decode()))
        print("\r  %s: %d%%" % (remoto, min(100, (o + 1500) * 100 // max(len(local_bytes), 1))), end="", flush=True)
    print()
    if cmd("sha %s.nuevo" % remoto)[-1] != sha(local_bytes):
        raise RuntimeError("lo que llegó a la SD no coincide con el archivo")
    cmd("mv %s.nuevo %s" % (remoto, remoto))


def esperar(timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            return json.loads(cmd("prog", 10)[-1])
        except Exception:
            time.sleep(1.5)
    raise RuntimeError("Cello no volvió a contestar en %d s" % timeout)


def usb():
    if not linea_libre():
        sys.exit("hay una llamada en curso; espera a que termine")
    compila(PROG)
    datos = open(PROG, "rb").read()
    cmd("mkdir prog"); cmd("mkdir apps")
    try:
        cmd("mv prog/cello.py prog/cello.anterior")
        cmd("sha prog/cello.anterior")
    except RuntimeError:
        pass
    subir(datos, "prog/cello.py")
    for a in sorted(glob.glob(APPS + "/*.py")):
        subir(open(a, "rb").read(), "apps/" + os.path.basename(a))
    print("recargando el programa en Cello...")
    cmd("recargar")
    post("/liberar", b"12")          # que el monitor no le hable mientras arranca
    time.sleep(12)
    post("/retomar")
    p = esperar()
    print("Cello corre el programa de la %s (%s, sha %s)" % (p["origen"].upper(), p["archivo"], p["sha"]))
    if p["origen"] != "sd" or p["sha"] != sha(datos)[:12]:
        sys.exit("ojo: no está corriendo la versión recién subida. Arranque: " + p.get("arranque", ""))


def app(script, args):
    compila(script)
    nombre = os.path.basename(script)
    cmd("mkdir apps")
    subir(open(script, "rb").read(), "apps/" + nombre)
    for l in cmd("run apps/%s %s" % (nombre, " ".join(args)), 300):
        print(l)


if __name__ == "__main__":
    a = sys.argv[1:]
    try:
        if not a or a[0] == "tarjeta":
            tarjeta(a[1] if len(a) > 1 else None)
        elif a[0] == "usb":
            usb()
        elif a[0] == "app" and len(a) > 1:
            app(a[1], a[2:])
        else:
            print(__doc__)
    except (RuntimeError, OSError, SyntaxError) as e:
        sys.exit("error: %s" % e)

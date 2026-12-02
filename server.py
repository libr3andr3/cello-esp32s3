#!/usr/bin/env python3
# Monitor local de Cello: es dueño del puerto serie, sondea el estado en vivo,
# sirve la página web y ejecuta comandos y reglas.
#   http://127.0.0.1:8765
import serial, threading, json, time, os, sys, subprocess, base64
from urllib.parse import urlparse, parse_qs, quote
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

DIR = os.path.dirname(os.path.abspath(__file__))
PORT = os.environ.get("CELLO_PORT", "")      # vacío: se busca la placa (Espressif) cada vez que se abre


def puerto():
    import glob
    if PORT:
        return PORT
    p = sorted(glob.glob("/dev/serial/by-id/usb-Espressif*")) or sorted(glob.glob("/dev/ttyACM*")) or ["/dev/ttyACM0"]
    return p[0]
HTTP = int(os.environ.get("CELLO_HTTP", "8765"))
RULES = os.path.join(DIR, "reglas.txt")
PROG = os.path.join(DIR, "progreso.json")

lock = threading.RLock()
ser = None
state = {}
link = {"ok": False, "t": 0, "err": ""}
log = []            # [t, tipo, texto]
pause_until = 0
logn = 0


def add(kind, text):
    global logn
    logn += 1
    log.append([logn, time.strftime("%H:%M:%S"), kind, text])
    del log[:-300]


def open_port():
    global ser
    p = puerto()
    if not os.access(p, os.W_OK):
        subprocess.run(["sudo", "-n", "setfacl", "-m", "u:%s:rw" % os.environ.get("USER", "libre"), os.path.realpath(p)],
                       capture_output=True)
    ser = serial.Serial(p, 115200, timeout=0.05, write_timeout=2)


def run(line, timeout=120):
    """Envía un comando; devuelve (ok, [líneas])."""
    global ser
    with lock:
        if ser is None:
            open_port()
        try:
            ser.reset_input_buffer()
            ser.write(line.encode() + b"\n")
            t0 = time.time(); buf = b""; out = []
            while time.time() - t0 < timeout:
                buf += ser.read(4096)
                while b"\n" in buf:
                    l, buf = buf.split(b"\n", 1)
                    l = l.decode("utf-8", "replace").rstrip("\r")
                    if l == "OK":
                        return True, out
                    out.append(l)
                    if l.startswith("ERR"):
                        return False, out
            return False, out + ["(sin respuesta en %ss)" % timeout]
        except (OSError, serial.SerialException) as e:
            try:
                ser.close()
            except Exception:
                pass
            ser = None
            raise


def command(line, who="web"):
    shown = line
    if line.startswith("wifi ") and len(line.split()) > 2:
        shown = " ".join(line.split()[:2]) + " ********"
    add("cmd", "%s> %s" % (who, shown))
    try:
        ok, out = run(line)
    except Exception as e:
        ok, out = False, ["puerto serie: %r" % e]
    for l in out:
        add("out" if ok or not l.startswith("ERR") else "err", l)
    return ok, out


def rules():
    r = {}
    try:
        for l in open(RULES):
            l = l.strip()
            if l and not l.startswith("#") and ":" in l:
                k, v = l.split(":", 1)
                r.setdefault(k.strip(), []).append(v.strip())
    except OSError:
        pass
    return r


def fire(trigger):
    for c in rules().get(trigger, []):
        add("regla", "%s → %s" % (trigger, c))
        for part in c.split(";"):
            if part.strip():
                command(part.strip(), "regla")


def poller():
    global state, ser
    prev = None
    misses = 0
    while True:
        if time.time() < pause_until:
            with lock:
                if ser is not None:
                    ser.close(); ser = None
            link["ok"] = False; link["err"] = "puerto liberado para subir programa"
            time.sleep(0.3); continue
        try:
            ok, out = run("state", 3)
            st = json.loads(out[-1]) if ok and out else None
        except Exception as e:
            link["ok"] = False; link["err"] = repr(e)
            time.sleep(1); continue
        if st is None:
            # La placa no contesta: seguramente quedó en el REPL (programa interrumpido).
            # Ctrl-C + Ctrl-D la reinicia por software y vuelve a arrancar main.py.
            misses += 1
            link["ok"] = False; link["err"] = "la placa no contesta; reiniciando el programa"
            if misses >= 3:
                misses = 0
                try:
                    with lock:
                        ser.write(b"\x03\x03\x04")
                    add("err", "la placa no contestaba: reinicio por software enviado")
                except Exception:
                    pass
                time.sleep(4)
            time.sleep(0.2); continue
        misses = 0
        link.update(ok=True, t=time.time(), err="")
        en_llamada = bool(st.get("llamada"))
        if en_llamada and state:
            st = dict(state, **st)        # en llamada la placa manda un estado mínimo: se completa con el último
        elif en_llamada:
            time.sleep(0.25); continue
        state = st
        if prev is not None:
            names = st["cfg"]["btn_names"]
            for i, (a, b) in enumerate(zip(prev["btn"], st["btn"])):
                if a != b:
                    add("evento", "botón %s %s" % (names[i], "PULSADO" if b else "suelto"))
                    fire(names[i] if b else names[i] + "-")
            d = st["enc"] - prev["enc"]
            if d:
                add("evento", "encoder %+d (total %d)" % (d, st["enc"]))
                fire("enc+" if d > 0 else "enc-")
            u, pu = (st.get("nfc") or {}).get("uid"), (prev.get("nfc") or {}).get("uid")
            if u != pu:
                if u:
                    add("evento", "NFC: tarjeta %s (%s)" % (u, st["nfc"].get("tipo")))
                    fire("nfc"); fire("nfc:" + u)
                else:
                    add("evento", "NFC: tarjeta retirada"); fire("nfc-")
            if st.get("encsw") and not prev.get("encsw"):
                add("evento", "encoder pulsado"); fire("encsw")
            for n, (lv, cnt) in st["gpio"].items():
                p = prev["gpio"].get(n)
                if p and cnt != p[1]:
                    fire("gpio" + n)
        prev = st
        time.sleep(0.25 if en_llamada else 0.06)   # en llamada se sondea despacio: el audio manda


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            self.send(200, open(os.path.join(DIR, "web.html"), "rb").read(), "text/html")
        elif path == "/state":
            since = int(self.path.split("since=")[1]) if "since=" in self.path else 0
            try:
                prog = json.load(open(PROG))
            except Exception:
                prog = []
            try:
                rt = open(RULES).read()
            except OSError:
                rt = ""
            self.send(200, {"link": link, "state": state, "log": [l for l in log if l[0] > since],
                            "progreso": prog, "reglas": rt})
        elif path == "/archivos":
            try:
                ok, out = run("ls", 20)
                self.send(200, {"ok": ok, "archivos": [json.loads(l) for l in out if l.startswith("[")]})
            except Exception as e:
                self.send(200, {"ok": False, "archivos": [], "error": repr(e)})
        elif path == "/bajar":
            name = parse_qs(urlparse(self.path).query)["name"][0]
            data = b""
            while True:
                ok, out = run("fget %s %d 3000" % (name.replace(" ", "%20"), len(data)), 20)
                if not ok:
                    return self.send(500, {"error": out})
                chunk = base64.b64decode(out[-1]) if out else b""
                data += chunk
                if len(chunk) < 3000:
                    break
            add("cmd", "descargado %s (%d bytes)" % (name, len(data)))
            self.send(200, data, "audio/wav" if name.lower().endswith(".wav") else "application/octet-stream")
        else:
            self.send(404, {"error": "no existe"})

    def do_POST(self):
        global pause_until
        if self.headers.get("Origin") and "127.0.0.1:%d" % HTTP not in self.headers["Origin"] \
                and "localhost:%d" % HTTP not in self.headers["Origin"]:
            return self.send(403, {"error": "origen no permitido"})
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path.startswith("/subir"):
            name = os.path.basename(parse_qs(urlparse(self.path).query)["name"][0]).replace(" ", "%20")
            add("cmd", "subiendo %s (%d bytes) a la SD..." % (name, len(raw)))
            try:
                for o in range(0, max(len(raw), 1), 1500):
                    ok, out = run("fput %s %s %s" % (name, "w" if o == 0 else "a", base64.b64encode(raw[o:o + 1500]).decode()), 20)
                    if not ok:
                        add("err", "fallo al subir: %s" % out)
                        return self.send(500, {"ok": False, "out": out})
            except Exception as e:
                return self.send(500, {"ok": False, "out": [repr(e)]})
            add("out", "subido %s" % name)
            return self.send(200, {"ok": True})
        body = raw.decode()
        if self.path == "/cmd":
            if self.headers.get("X-Quiet"):
                try:
                    ok, out = run(body.strip())
                except Exception as e:
                    ok, out = False, [repr(e)]
            else:
                ok, out = command(body.strip(), self.headers.get("X-Who", "web"))
            self.send(200, {"ok": ok, "out": out})
        elif self.path == "/reglas":
            open(RULES, "w").write(body)
            add("cmd", "reglas guardadas")
            self.send(200, {"ok": True})
        elif self.path == "/liberar":
            pause_until = time.time() + float(body or 25)
            time.sleep(0.8)
            self.send(200, {"ok": True})
        elif self.path == "/retomar":
            pause_until = 0
            self.send(200, {"ok": True})
        else:
            self.send(404, {"error": "no existe"})


if __name__ == "__main__":
    if not os.path.exists(RULES):
        open(RULES, "w").write("# Reglas: <disparador>: <comando>[; <comando>...]\n"
                               "# Disparadores: nombre de botón (b1, verde...), nombre- (al soltar), enc+, enc-, encsw, gpioN, nfc, nfc:<uid>, nfc-\n"
                               "b1: tone 660 120\nb2: tone 880 120\nb3: tone 990 120\nb4: play Yes.wav\n")
    threading.Thread(target=poller, daemon=True).start()
    print("Monitor Cello en http://127.0.0.1:%d" % HTTP, flush=True)
    ThreadingHTTPServer(("127.0.0.1", HTTP), H).serve_forever()

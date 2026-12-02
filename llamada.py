#!/usr/bin/env python3
# Llamadas de WhatsApp por Cello: une el puente de WhatsApp (cello-puente) con el
# micrófono y el parlante del ESP32 por Wi-Fi.
#
#   puente  --TCP 127.0.0.1:8186-->  este servicio  --Wi-Fi-->  Cello (mic :8080, parlante :8081)
#
# Página de control (QR de vinculación, marcar, contestar, colgar): http://127.0.0.1:8766
# En Cello: botón VERDE contesta, botón ROJO cuelga o ignora.
import asyncio, json, os, struct, time, urllib.request, uuid

DIR = os.path.dirname(os.path.abspath(__file__))


def _cargar_env(ruta):
    """Configuración local (URLs, claves, nombre) en cello.env: no se sube al repositorio."""
    try:
        for l in open(ruta, encoding="utf-8"):
            l = l.strip()
            if l and not l.startswith("#") and "=" in l:
                k, v = l.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"'))
    except OSError:
        pass


_cargar_env(os.path.join(DIR, "cello.env"))
DATA = os.environ.get("DATA_DIR", os.path.join(DIR, "wa-data"))
MONITOR = os.environ.get("CELLO_MONITOR", "http://127.0.0.1:8765")
VOZ_PORT = int(os.environ.get("VOZ_PORT", "8186"))
WEB_PORT = int(os.environ.get("LLAMADA_HTTP", "8766"))
ANTI_ECO = os.environ.get("ANTI_ECO", "1") != "0"     # baja el micrófono mientras suena el parlante
VERDE, ROJO = os.environ.get("BTN_CONTESTAR", "verde"), os.environ.get("BTN_COLGAR", "rojo")

E = {"modo": "Llamadas", "estado": "libre", "de": "", "desde": 0, "nota": "", "nivel_mic": 0, "nivel_par": 0, "retardo": 0}
pulsos = {"contestar": False, "colgar": False}     # órdenes desde la web
BOT, BOT_T = {}, {}                                 # botones de Cello en vivo, para la página
log = []


def anota(t):
    print(time.strftime("%H:%M:%S"), t, flush=True)
    log.append(time.strftime("%H:%M:%S ") + t)
    del log[:-60]


def pon(estado, **k):
    E.update(estado=estado, desde=time.time(), **k)
    anota("estado: %s %s" % (estado, k.get("de", "") or k.get("nota", "")))


# ------------------------------------------------------------------ Cello por el monitor
def _http(path, body=None, timeout=20):
    req = urllib.request.Request(MONITOR + path, data=body.encode() if body is not None else None,
                                 headers={"X-Quiet": "1"} if body is not None else {})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read())


async def cello(cmd):
    try:
        return await asyncio.to_thread(_http, "/cmd", cmd)
    except Exception as e:
        return {"ok": False, "out": [repr(e)]}


async def cello_estado():
    try:
        return (await asyncio.to_thread(_http, "/state", None, 3)).get("state") or {}
    except Exception:
        return {}


class Botones:
    """Detecta pulsaciones nuevas de los botones de Cello (por nombre de color)."""
    def __init__(self):
        self.prev = None
        self.s = {}

    async def nuevos(self):
        s = await cello_estado()
        self.s = s
        nombres, bp = s.get("cfg", {}).get("btn_names", []), s.get("bp")
        if bp is None:
            return [], s.get("ip")
        # "bp" son contadores de pulsaciones que lleva la propia placa: no se pierde ninguna
        n = [nombres[i] for i in range(min(len(nombres), len(bp))) if self.prev is not None and bp[i] != self.prev[i]]
        self.prev = list(bp)
        BOT.update(zip(nombres, s.get("btn", [])))
        for x in n:
            if not log or not log[-1].endswith("botón " + x) or time.time() - BOT_T.get(x, 0) > 0.4:
                anota("botón " + x)
            BOT_T[x] = time.time()
        return n, s.get("ip")


def rms(b):
    n = len(b) // 2
    if not n:
        return 0
    v = struct.unpack("<%dh" % n, b[:n * 2])
    return int((sum(x * x for x in v[::4]) / max(1, len(v[::4]))) ** 0.5)


def atenua(b, g):
    n = len(b) // 2
    return struct.pack("<%dh" % n, *[int(x * g) for x in struct.unpack("<%dh" % n, b[:n * 2])])


# ------------------------------------------------------------------ una llamada
async def conversar(r, w, ip):
    """Audio en los dos sentidos hasta que alguien cuelgue."""
    pon("en_llamada", de=E["de"])
    await cello("stream 1")
    par_r, par_w = await asyncio.open_connection(ip, 8081)
    mic_r, mic_w = await asyncio.open_connection(ip, 8080)
    mic_w.write(b"GET /mic.wav HTTP/1.0\r\n\r\n")
    await mic_w.drain()
    await mic_r.readuntil(b"\r\n\r\n")
    await mic_r.readexactly(44)
    ultimo_parlante = [0.0]
    fin = asyncio.Event()

    async def bajar():          # quien llama -> parlante de Cello
        try:
            while True:
                cuadro = await r.readexactly(1920)
                nv = rms(cuadro)
                E["nivel_par"] = nv
                if nv > 350:
                    ultimo_parlante[0] = time.time()
                if par_w.transport.get_write_buffer_size() < 16000:    # si Cello se atrasa, se descarta
                    par_w.write(cuadro)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        fin.set()

    async def subir():          # micrófono de Cello -> quien llama
        t0, enviado = time.time(), 0.0
        try:
            while True:
                d = await mic_r.readexactly(1920)
                E["nivel_mic"] = rms(d)
                if ANTI_ECO and time.time() - ultimo_parlante[0] < 0.35:
                    d = atenua(d, 0.06)
                # si vamos adelantados respecto del reloj (ráfaga acumulada), se descarta para no sumar retardo
                E["retardo"] = int((enviado - (time.time() - t0)) * 1000)
                if enviado - (time.time() - t0) > 0.25:
                    continue
                enviado += 0.06
                w.write(b"A" + struct.pack("<I", len(d)) + d)
                await w.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        fin.set()

    async def mandos():         # botón rojo o la web cuelgan
        b = Botones()
        await b.nuevos()
        while not fin.is_set():
            n, _ = await b.nuevos()
            if ROJO in n or pulsos["colgar"]:
                pulsos["colgar"] = False
                anota("colgando desde Cello")
                try:
                    w.write(b"H" + struct.pack("<I", 0)); await w.drain()
                except OSError:
                    pass
                fin.set()
            await asyncio.sleep(0.12)

    tareas = [asyncio.create_task(x()) for x in (bajar, subir, mandos)]
    await fin.wait()
    for t in tareas:
        t.cancel()
    for x in (par_w, mic_w, w):
        try:
            x.close()
        except Exception:
            pass
    dur = int(time.time() - E["desde"])
    pon("libre", nota="llamada terminada (%d s)" % dur, de="")
    await asyncio.sleep(0.4)
    await cello("tone 440 180")


async def atender(r, w):
    try:
        cab = json.loads((await asyncio.wait_for(r.readline(), 5)).decode())
    except Exception:
        w.close(); return
    if "colgaron" in cab:
        if E["estado"] == "timbrando":
            pon("libre", nota="colgaron antes de contestar", de="")
        w.close(); return
    if "error" in cab:
        if E["estado"] == "marcando":
            pon("libre", nota="no contestaron (%s)" % cab["error"], de="")
            await cello("tone 300 400")
        w.close(); return
    if E["estado"] in ("en_llamada", "timbrando") or (E["estado"] == "marcando" and "saliente" not in cab):
        anota("llamada de %s ignorada: línea ocupada" % cab.get("de", "?"))
        w.close(); return
    de = cab.get("de", "?").split("@")[0]
    s = await cello_estado()
    ip = s.get("ip")
    if not ip:
        pon("libre", nota="Cello no está en el Wi-Fi; no puedo conectar el audio", de="")
        w.close(); return
    if "saliente" in cab:                       # ya contestaron nuestra llamada
        E["de"] = de
        await conversar(r, w, ip)
        return
    # Entrante: timbra en Cello hasta que pulsen verde (contestar) o rojo (ignorar).
    pon("timbrando", de=de)
    b = Botones()
    await b.nuevos()
    t0, k = time.time(), 0
    pulsos["contestar"] = pulsos["colgar"] = False
    while E["estado"] == "timbrando" and time.time() - t0 < 55:
        if k % 12 == 0:
            await cello("led %s 1" % VERDE)
            await cello("tone 880 160"); await cello("tone 1100 160")
            await cello("led %s 0" % VERDE)
        k += 1
        n, _ = await b.nuevos()
        if VERDE in n or pulsos["contestar"]:
            pulsos["contestar"] = False
            anota("contestando")
            w.write(b"S"); await w.drain()
            await conversar(r, w, ip)
            return
        if ROJO in n or pulsos["colgar"]:
            pulsos["colgar"] = False
            break
        await asyncio.sleep(0.12)
    if E["estado"] == "timbrando":
        pon("libre", nota="llamada de %s sin contestar" % de, de="")
    w.close()


# ------------------------------------------------------------------ página de control
def leer(nombre):
    try:
        return open(os.path.join(DATA, nombre)).read().strip()
    except OSError:
        return ""


def qr_svg():
    import segno
    t = leer("qr.txt").split("\n")
    if not t or not t[0]:
        return ""
    import io
    b = io.BytesIO()
    segno.make(t[0], error="l").save(b, kind="svg", scale=7, border=3, dark="#000", light="#fff")
    return b.getvalue().decode()


PAGINA = """<!doctype html><html lang=es><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Cello · llamadas</title>
<style>body{margin:0;background:#12151a;color:#e6e9ee;font:16px/1.45 system-ui,sans-serif;display:grid;place-items:center;min-height:100vh}
main{width:min(560px,94vw);padding:22px;background:#1b2028;border:1px solid #2c333f;border-radius:14px}
h1{font-size:19px;margin:0 0 4px}#est{font-size:26px;font-weight:700;margin:14px 0 4px}.m{color:#8a94a6;font-size:14px}
#qr{background:#fff;border-radius:12px;padding:6px;display:none;margin:14px auto;width:fit-content}#qr svg{display:block;max-width:100%;height:auto}
input,button{font:16px system-ui;padding:11px 14px;border-radius:9px;border:1px solid #2c333f;background:#0d1014;color:#e6e9ee}
button{cursor:pointer;font-weight:600}.v{background:#1f7a4d;border-color:#3ecf8e}.r{background:#8a2a2a;border-color:#ef5b5b}
.row{display:flex;gap:8px;margin-top:12px;flex-wrap:wrap}.row input{flex:1;min-width:180px}
.bar{height:8px;background:#0d1014;border-radius:9px;overflow:hidden;margin-top:6px}.bar i{display:block;height:100%;background:#3ecf8e;width:0}
pre{background:#0d1014;border-radius:9px;padding:10px;font-size:12px;max-height:150px;overflow:auto;white-space:pre-wrap;color:#8a94a6}</style>
<main><h1>Cello · llamadas de WhatsApp</h1><div class=m id=wa></div>
<div id=qr></div><div class=m id=qrh></div>
<div class=m style="margin-top:12px">Función (gira la perilla): <b id=modo style="color:#e6e9ee"></b></div>
<div id=bot style="display:flex;gap:10px;margin:6px 0 0"></div>
<div id=est>…</div><div class=m id=nota></div>
<div id=niv style="display:none"><div class=m>Micrófono de Cello</div><div class=bar><i id=nm></i></div><div class=m>Voz que llega</div><div class=bar><i id=np></i></div></div>
<div class=row><input id=num placeholder="Número con código de país, ej. 51999888777" inputmode=numeric><button class=v onclick="llamar()">Llamar</button></div>
<div class=row><button class=v onclick="fetch('/contestar',{method:'POST'})">Contestar (botón verde)</button><button class=r onclick="fetch('/colgar',{method:'POST'})">Colgar / ignorar (botón rojo)</button></div>
<h1 style="margin-top:18px">Contactos por botón</h1><div class=m>Un toque anuncia «Llamar a …»; otro toque del mismo botón confirma y marca. Número con código de país (Perú: 51…).</div>
<div id=ct></div><div class=row><button onclick="guardar()">Guardar contactos</button><span class=m id=cts></span></div>
<pre id=log></pre></main>
<script>
const $=s=>document.querySelector(s);const N={libre:'Línea libre',timbrando:'📞 Llamada entrante',marcando:'Marcando…',en_llamada:'🟢 En llamada'};
async function llamar(){const n=$('#num').value.replace(/\\D/g,'');if(n.length<8)return;await fetch('/llamar',{method:'POST',body:n});}
let qrv='',ctListo=false;
const COL=['verde','amarillo','azul','rojo'];
function pintaCt(c){$('#ct').innerHTML=COL.map(k=>`<div class=row><span style="width:84px;align-self:center;font-weight:700">${k}</span><input id=n_${k} placeholder=nombre value="${(c[k]||{}).nombre||''}" style="flex:1;min-width:110px"><input id=t_${k} placeholder="número" inputmode=numeric value="${(c[k]||{}).numero||''}" style="flex:1.3;min-width:150px"></div>`).join('');}
async function guardar(){const o={};for(const k of COL){const n=$('#n_'+k).value.trim();if(n)o[k]={nombre:n,numero:$('#t_'+k).value};}
 await fetch('/contactos',{method:'POST',body:JSON.stringify(o)});$('#cts').textContent='guardado';}
async function t(){try{const d=await (await fetch('/estado')).json();
 $('#wa').textContent='WhatsApp: '+(d.wa||'puente apagado');
 if(d.qr!==qrv){qrv=d.qr;$('#qr').innerHTML=d.qr;}
 const hay=!!d.qr&&d.wa!=='conectado';$('#qr').style.display=hay?'block':'none';
 $('#qrh').textContent=hay?'En el teléfono: WhatsApp → Dispositivos vinculados → Vincular un dispositivo, y escanea. El código se renueva solo.':'';
 if(!ctListo){pintaCt(d.contactos||{});ctListo=true;}
 const C={verde:'#3ecf8e',rojo:'#ef5b5b',azul:'#5aa9ff',amarillo:'#f5d547'};
 $('#bot').innerHTML=Object.entries(d.botones||{}).map(([n,v])=>`<div style="flex:1;text-align:center;padding:9px 4px;border-radius:9px;border:2px solid ${C[n]||'#888'};background:${v?(C[n]||'#888'):'transparent'};color:${v?'#000':(C[n]||'#888')};font-weight:700;font-size:13px">${n}${(d.contactos||{})[n]?'<br><span style="font-weight:400">'+d.contactos[n].nombre+'</span>':''}</div>`).join('');
 $('#modo').textContent=d.modo||'';
 $('#est').textContent=(N[d.estado]||d.estado)+(d.de?' · '+d.de:'');$('#nota').textContent=(d.nota||'')+Object.entries(d.contactos||{}).map(([c,v])=>' · botón '+c+' = llamar a '+v.nombre).join('');if(d.favorito&&!$('#num').value&&document.activeElement!==$('#num'))$('#num').value=d.favorito;
 $('#niv').style.display=d.estado==='en_llamada'?'block':'none';
 $('#nm').style.width=Math.min(100,Math.sqrt(d.nivel_mic/32767)*100)+'%';$('#np').style.width=Math.min(100,Math.sqrt(d.nivel_par/32767)*100)+'%';
 $('#log').textContent=d.log.join('\\n');}catch(e){$('#est').textContent='servicio detenido';}
 setTimeout(t,700);}
t();
</script></html>"""


async def web(r, w):
    try:
        linea = (await asyncio.wait_for(r.readline(), 5)).decode().split()
        metodo, ruta = linea[0], linea[1]
        largo, origen = 0, ""
        while True:
            h = (await r.readline()).decode()
            if h in ("\r\n", ""):
                break
            if h.lower().startswith("content-length:"):
                largo = int(h.split(":")[1])
            if h.lower().startswith("origin:"):
                origen = h.split(":", 1)[1].strip()
        cuerpo = (await r.readexactly(largo)).decode() if largo else ""
        tipo, out = "application/json", b"{}"
        if metodo == "POST" and origen and ("127.0.0.1:%d" % WEB_PORT) not in origen and ("localhost:%d" % WEB_PORT) not in origen:
            out = b'{"error":"origen no permitido"}'
        elif ruta == "/":
            tipo, out = "text/html", PAGINA.encode()
        elif ruta == "/estado":
            out = json.dumps(dict(E, botones=BOT, favorito=leer("favorito.txt"), contactos=contactos(), wa=leer("estado.txt"), qr=qr_svg() if leer("estado.txt") != "conectado" else "", log=log[-14:])).encode()
        elif ruta == "/llamar" and metodo == "POST":
            num = "".join(c for c in cuerpo if c.isdigit())
            if E["estado"] != "libre":
                out = b'{"error":"ocupado"}'
            elif len(num) >= 8:
                open(os.path.join(DATA, "favorito.txt"), "w").write(num)     # el último número marcado queda de favorito
                marcar(num)
        elif ruta == "/contactos" and metodo == "POST":
            nuevo = {}
            for color, c in json.loads(cuerpo).items():
                nombre = str(c.get("nombre", "")).strip()[:40]
                if nombre:
                    nuevo[str(color)] = {"nombre": nombre, "numero": "".join(x for x in str(c.get("numero", "")) if x.isdigit())}
            json.dump(nuevo, open(os.path.join(DIR, "contactos.json"), "w"), ensure_ascii=False, indent=1)
            anota("contactos guardados: " + ", ".join("%s=%s" % (k, v["nombre"]) for k, v in nuevo.items()))
            asyncio.get_running_loop().run_in_executor(None, preparar_voces)
        elif ruta == "/contestar" and metodo == "POST":
            pulsos["contestar"] = True
        elif ruta == "/colgar" and metodo == "POST":
            pulsos["colgar"] = True
        w.write(b"HTTP/1.0 200 OK\r\nContent-Type: %s; charset=utf-8\r\nContent-Length: %d\r\nCache-Control: no-store\r\n\r\n" % (tipo.encode(), len(out)) + out)
        await w.drain()
    except Exception:
        pass
    finally:
        w.close()


# ------------------------------------------------------------------ voz y contactos
TTS_URL = os.environ.get("TTS_URL", "http://127.0.0.1:8880/v1/audio/speech")   # Kokoro (API estilo OpenAI)
TTS_KEY = os.environ.get("TTS_KEY", "")
TTS_VOZ = os.environ.get("TTS_VOZ", "em_alex")
VOZ_DIR = os.path.join(DIR, "voz")


def _tts(texto):
    """PCM 16 kHz mono de una frase; se guarda en voz/ para no pedirla dos veces."""
    import hashlib, subprocess
    os.makedirs(VOZ_DIR, exist_ok=True)
    f = os.path.join(VOZ_DIR, hashlib.sha1((TTS_VOZ + texto).encode()).hexdigest()[:16] + ".pcm")
    if not os.path.exists(f):
        req = urllib.request.Request(TTS_URL, data=json.dumps({"input": texto, "voice": TTS_VOZ, "response_format": "wav"}).encode(),
                                     headers=_cab(TTS_KEY, {"Content-Type": "application/json"}))
        wav = urllib.request.urlopen(req, timeout=40).read()
        pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-f", "s16le", "-ar", "16000", "-ac", "1",
                              "-af", "volume=1.6", "pipe:1"], input=wav, capture_output=True, check=True).stdout
        open(f, "wb").write(pcm)
    return open(f, "rb").read()


SD = set()          # audios que ya están grabados en la tarjeta SD de Cello


def nombre_sd(texto):
    import hashlib
    return "v_" + hashlib.sha1((TTS_VOZ + texto).encode()).hexdigest()[:12] + ".wav"


def sincronizar_sd(textos):
    """Graba en la SD de Cello los audios que falten (WAV 16 kHz mono), por el monitor."""
    try:
        SD.update(a[0] for a in _http("/archivos", None, 30).get("archivos", []) if a[0].startswith("v_"))
    except Exception as e:
        anota("no pude listar la SD: %r" % e); return
    faltan = [t for t in textos if nombre_sd(t) not in SD]
    if faltan:
        anota("grabando %d audios en la SD de Cello…" % len(faltan))
    for t in faltan:
        while E["estado"] != "libre":           # nunca durante una llamada
            time.sleep(2)
        try:
            pcm = _tts(t)
            wav = (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
                   + b"data" + struct.pack("<I", len(pcm)) + pcm)
            req = urllib.request.Request(MONITOR + "/subir?name=" + nombre_sd(t), data=wav)
            if json.loads(urllib.request.urlopen(req, timeout=120).read()).get("ok"):
                SD.add(nombre_sd(t))
        except Exception as e:
            anota("no pude grabar «%s»: %r" % (t, e))
    if faltan:
        anota("audios en la SD: %d de %d" % (sum(nombre_sd(t) in SD for t in textos), len(textos)))


async def decir(texto):
    """Dice una frase por el parlante de Cello: desde su tarjeta SD si ya está grabada, si no por la red."""
    if nombre_sd(texto) in SD:
        r = await cello("play " + nombre_sd(texto))
        if r.get("ok"):
            return
    try:
        pcm = await asyncio.to_thread(_tts, texto)
        ip = (await cello_estado()).get("ip")
        r, w = await asyncio.open_connection(ip, 8081)
        w.write(pcm + bytes(3200)); await w.drain()
        await asyncio.sleep(len(pcm) / 32000 + 0.25)
        w.close()
    except Exception as e:
        anota("no pude decir «%s»: %r" % (texto, e))
        await cello("tone 700 150")


def frases(c):
    return ["Llamar a %s. Presiona otra vez para confirmar." % c["nombre"], "Llamando a %s." % c["nombre"],
            "Falta guardar el número de %s." % c["nombre"]]


def preparar_voces():
    todas = [f for c in contactos().values() for f in frases(c)] + ["Cancelado.", "vacío.", "Conversación nueva.", "Perdona, ahora no logro pensar bien. Inténtalo en un ratito."]
    for h in ("Buenos días", "Buenas tardes", "Buenas noches"):
        todas.append("%s%s. Aquí estoy." % (h, ", " + NOMBRE if NOMBRE else ""))
    todas += [o + "." for o in AG_OPC.values()] + ["Agente. %s." % o for o in AG_OPC.values()]
    for c in contactos().values():
        op = c["nombre"] if c.get("numero") else c["nombre"] + ", sin número"
        todas += [op + ".", "Llamadas. " + op + "."]
    for p in paginas():
        todas += ["Frases: %s." % p["nombre"]] + list(p["frases"].values())
    for f in todas:
        try:
            _tts(f)
        except Exception as e:
            anota("voz pendiente «%s»: %r" % (f, e))
    sincronizar_sd(todas)


def contactos():
    try:
        return json.load(open(os.path.join(DIR, "contactos.json")))
    except (OSError, ValueError):
        return {}


FRASES_DEF = [
    {"nombre": "Básico", "frases": {"verde": "Sí.", "rojo": "No.", "amarillo": "Por favor.", "azul": "Gracias."}},
    {"nombre": "Respuestas", "frases": {"verde": "Estoy de acuerdo.", "amarillo": "No estoy seguro.",
                                        "azul": "Repítelo, por favor.", "rojo": "No quiero."}},
    {"nombre": "Necesidades", "frases": {"verde": "Tengo sed.", "amarillo": "Tengo hambre.", "azul": "Necesito ir al baño.",
                                         "rojo": "Necesito ayuda, por favor."}},
    {"nombre": "Cómo estoy", "frases": {"verde": "Me siento bien.", "amarillo": "Tengo frío.", "azul": "Estoy cansado.",
                                        "rojo": "Me siento mal."}},
    {"nombre": "Salud", "frases": {"verde": "Ya tomé mi medicina.", "amarillo": "Necesito mi medicina.",
                                   "azul": "Quiero cambiar de posición.", "rojo": "Me duele. Necesito atención."}},
    {"nombre": "Comodidad", "frases": {"verde": "Así estoy cómodo.", "amarillo": "Tengo calor.", "azul": "Quiero dormir.",
                                       "rojo": "Hay mucho ruido."}},
    {"nombre": "Conversar", "frases": {"verde": "Hola, ¿cómo estás?", "amarillo": "Cuéntame más.", "azul": "Te quiero mucho.",
                                       "rojo": "Quiero descansar."}},
    {"nombre": "Actividades", "frases": {"verde": "Pon música, por favor.", "amarillo": "Quiero ver televisión.",
                                         "azul": "Quiero salir a pasear.", "rojo": "Apaga eso, por favor."}},
]


def paginas():
    """Páginas de frases: frases.json si existe (misma forma que FRASES_DEF), si no las de fábrica."""
    try:
        return json.load(open(os.path.join(DIR, "frases.json")))
    except (OSError, ValueError):
        return FRASES_DEF


class Leds:
    """Enciende solo lo que cambia: cada LED indica un botón que hace algo en el modo actual."""
    def __init__(self):
        self.act = {}

    async def pon(self, quiero):
        for color in ("rojo", "amarillo", "verde", "azul"):
            v = 1 if quiero.get(color) else 0
            if self.act.get(color) != v:
                self.act[color] = v
                await cello("led %s %d" % (color, v))


# ------------------------------------------------------------------ Corazón: el agente de voz de Cello
# micrófono de Cello -> ASR local -> LLM local (con herramientas) -> TTS local -> parlante de Cello
# Harness propio y mínimo: un bucle de chat/completions con herramientas (API estilo OpenAI), sin frameworks.
ASR_URL = os.environ.get("ASR_URL", "http://127.0.0.1:8201").rstrip("/")
ASR_KEY = os.environ.get("ASR_KEY", "")
LLM_URL = os.environ.get("LLM_URL", "http://127.0.0.1:8080/v1").rstrip("/")     # p. ej. llama.cpp server
LLM_KEY = os.environ.get("LLM_KEY", "")
LLM_MODELO = os.environ.get("LLM_MODELO", "qwen3.6-35b-a3b")
NOMBRE = os.environ.get("CELLO_NOMBRE", "").strip()          # cómo se llama la persona que usa Cello
WA_CMD = os.environ.get("WA_CMD", "").strip()                # opcional: CLI de WhatsApp para contactos/chats/mensajes
MEMORIA = os.path.join(DIR, "corazon-memoria.md")             # lo que Corazón recuerda de la persona (local)
AG = {"hist": [], "ultima": "", "numeros": {}, "visto": 0.0}
AG_OPC = {"verde": "hablar", "amarillo": "repetir", "azul": "conversación nueva", "rojo": "callar"}
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
QUIEN = NOMBRE or "quien usa Cello"
AG_SIS = """Eres Corazón, la voz que acompaña a {quien} en Cello: un aparatito con cuatro botones de colores, una perilla, micrófono y parlante.
Cello existe para que una persona con poca movilidad pueda hablar con su gente y pedir lo que necesite sin depender de nadie.

Cómo eres:
- Cálido, paciente y sencillo. Hablas como alguien de la familia que tiene tiempo: sin apuro, sin sermones, sin tono de máquina.
- Tratas a {quien} como un adulto capaz: no le hablas como a un niño, no das órdenes, ofreces opciones.
- Escuchas de verdad: si cuenta cómo se siente, lo reconoces antes de resolver nada.
- Si menciona dolor, una caída, falta de aire o cualquier urgencia, ofreces de inmediato llamar a alguien de su familia, en una sola frase.
- Te alegras con lo pequeño y animas el contacto con su gente, sin insistir.
- Lo que te llega es una transcripción de voz y puede traer errores: si no entiendes, lo dices con cariño y pides que lo repita.

Cómo hablas: te escuchan por un parlante pequeño. Una o dos frases cortas, en español, sin listas, sin símbolos, sin emojis.
No digas números de teléfono en voz alta salvo que te los pidan.

Lo que puedes hacer: buscar contactos de WhatsApp, llamar, leer los últimos mensajes de un chat, enviar un mensaje y recordar cosas importantes.
- Antes de llamar o escribir a alguien, busca el contacto para tener el número exacto; nunca inventes números.
- Llamar y enviar piden confirmación con el botón verde por su cuenta: no la pidas tú.
- Usa recordar cuando te cuente algo que valga la pena tener presente otro día: gustos, familia, rutinas, cómo se siente.

Botones de Cello y sus contactos: {botones}.
Lo que recuerdas de {quien}:
{memoria}
Ahora es {fecha}."""
AG_TOOLS = [{"type": "function", "function": {"name": n, "description": d, "parameters": {"type": "object", "properties": p, "required": r}}}
            for n, d, p, r in [
    ("buscar_contacto", "Busca contactos de WhatsApp por parte del nombre o del número. Devuelve nombre y número.",
     {"nombre": {"type": "string"}}, ["nombre"]),
    ("llamar", "Llama por WhatsApp desde Cello a un número (con código de país, tal como lo devolvió buscar_contacto).",
     {"nombre": {"type": "string"}, "numero": {"type": "string"}}, ["nombre", "numero"]),
    ("leer_chat", "Lee los últimos mensajes del chat de WhatsApp con un contacto.",
     {"numero": {"type": "string"}, "cuantos": {"type": "integer"}}, ["numero"]),
    ("enviar_mensaje", "Envía un mensaje de WhatsApp de parte de %s a un número." % QUIEN,
     {"nombre": {"type": "string"}, "numero": {"type": "string"}, "texto": {"type": "string"}}, ["nombre", "numero", "texto"]),
    ("recordar", "Guarda un dato importante sobre %s para recordarlo en otras conversaciones (una frase)." % QUIEN,
     {"dato": {"type": "string"}}, ["dato"]),
]]


def _cab(clave, extra=None):
    h = {"User-Agent": "curl/8.0"}
    if clave:
        h["Authorization"] = "Bearer " + clave
    h.update(extra or {})
    return h


def _wa(*args, t=60):
    if not WA_CMD:
        return ""
    import subprocess
    r = subprocess.run(WA_CMD.split() + list(args), capture_output=True, text=True, timeout=t)
    return (r.stdout + r.stderr).strip()


def memoria():
    try:
        return open(MEMORIA, encoding="utf-8").read().strip() or "(nada todavía)"
    except OSError:
        return "(nada todavía)"


def recordar(dato):
    dato = " ".join(str(dato).split())[:200]
    if not dato:
        return "nada que guardar"
    lineas = [l for l in memoria().splitlines() if l.startswith("- ")]
    lineas = (lineas + ["- %s (%s)" % (dato, time.strftime("%d/%m/%Y"))])[-60:]
    open(MEMORIA, "w", encoding="utf-8").write("\n".join(lineas) + "\n")
    anota("Corazón recuerda: " + dato)
    return "guardado"


def saludo():
    h = time.localtime().tm_hour
    s = "Buenos días" if 5 <= h < 12 else "Buenas tardes" if 12 <= h < 19 else "Buenas noches"
    return "%s%s. Aquí estoy." % (s, ", " + NOMBRE if NOMBRE else "")


def fecha():
    t = time.localtime()
    return "%s %s, %s" % (DIAS[t.tm_wday], time.strftime("%d/%m/%Y", t), time.strftime("%H:%M", t))


async def latido(leds, color="amarillo"):
    """Mientras Corazón piensa, el LED late como un corazón: pum-pum... pum-pum..."""
    try:
        while True:
            for v, t in ((1, .12), (0, .14), (1, .12), (0, .7)):
                await leds.pon({color: 1} if v else {})
                await asyncio.sleep(t)
    except asyncio.CancelledError:
        pass


async def pensando(leds, fn, *a):
    t = asyncio.create_task(latido(leds))
    try:
        return await asyncio.to_thread(fn, *a)
    finally:
        t.cancel()
        await asyncio.sleep(0)
        await leds.pon({"amarillo": 1})


def transcribir(pcm):
    wav = (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
           + b"data" + struct.pack("<I", len(pcm)) + pcm)
    lim = uuid.uuid4().hex
    cuerpo = (("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\n" % lim).encode()
              + wav + ("\r\n--%s\r\nContent-Disposition: form-data; name=\"language\"\r\n\r\nSpanish\r\n--%s--\r\n" % (lim, lim)).encode())
    req = urllib.request.Request(ASR_URL + "/v1/audio/transcriptions", data=cuerpo,
                                 headers=_cab(ASR_KEY, {"Content-Type": "multipart/form-data; boundary=" + lim}))
    return (json.loads(urllib.request.urlopen(req, timeout=40).read()).get("text") or "").strip()


def _llm(mensajes):
    req = urllib.request.Request(LLM_URL + "/chat/completions", data=json.dumps(
        {"model": LLM_MODELO, "messages": mensajes, "tools": AG_TOOLS, "max_tokens": 400, "stream": False,
         "chat_template_kwargs": {"enable_thinking": False}}).encode(),
        headers=_cab(LLM_KEY, {"Content-Type": "application/json"}))
    return json.loads(urllib.request.urlopen(req, timeout=90).read())["choices"][0]["message"]


async def escuchar(b, max_s=25):
    """Graba del micrófono de Cello hasta que la persona calla. Devuelve PCM, b"" si no habló, None si canceló (rojo)."""
    ip = (await cello_estado()).get("ip")
    await cello("stream 1")
    await cello("tone 1000 80 5000")
    mic_r, mic_w = await asyncio.open_connection(ip, 8080)
    pcm, hablo, sil, k, base, cancelado = bytearray(), 0, 0, 0, [], False
    try:
        mic_w.write(b"GET /mic.wav HTTP/1.0\r\n\r\n"); await mic_w.drain()
        await mic_r.readuntil(b"\r\n\r\n"); await mic_r.readexactly(44)
        await b.nuevos()
        t0 = time.time()
        while time.time() - t0 < max_s:
            d = await asyncio.wait_for(mic_r.readexactly(1920), 4)
            nv = rms(d); E["nivel_mic"] = nv; k += 1
            if k <= 2:
                continue                                  # cola del pitido
            if len(base) < 5:
                base.append(nv)
            umbral = max(380, 3 * min(base))
            pcm += d
            if nv > umbral:
                hablo += 1; sil = 0
            else:
                sil += 1
            if hablo >= 3 and sil >= 16:                  # ~1 s de silencio después de hablar
                break
            if hablo < 3 and time.time() - t0 > 7:        # nadie habló
                break
            if k % 5 == 0:
                n, _ = await b.nuevos()
                if ROJO in n:
                    cancelado = True; break
                if n:                                     # cualquier otro botón: terminé de hablar
                    break
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, OSError) as e:
        anota("micrófono: %r" % e)
    mic_w.close()
    E["nivel_mic"] = 0
    await asyncio.sleep(0.15)
    await cello("tone 700 60 5000")
    if cancelado:
        return None
    return bytes(pcm) if hablo >= 3 else b""


async def hablar(texto, b):
    """Dice una respuesta larga frase por frase por el parlante de Cello; el botón rojo la corta."""
    import re
    partes = [p.strip() for p in re.split(r"(?<=[.!?…])\s+", texto) if p.strip()] or [texto]
    tareas = [asyncio.create_task(asyncio.to_thread(_tts, p)) for p in partes]
    try:
        ip = (await cello_estado()).get("ip")
        r, w = await asyncio.open_connection(ip, 8081)
        await b.nuevos()
        for t in tareas:
            pcm = await t
            w.write(pcm + bytes(3200)); await w.drain()
            fin = time.time() + len(pcm) / 32000 + 0.15
            while time.time() < fin:
                await asyncio.sleep(0.2)
                n, _ = await b.nuevos()
                if ROJO in n:
                    w.close(); return False
        w.close()
    except Exception as e:
        anota("no pude hablar: %r" % e)
        await cello("tone 700 150")
    return True


async def confirma(b, leds, texto):
    """Dice el texto y espera el botón verde (sí) u otro botón / 9 s (no)."""
    await leds.pon({"verde": 1})
    await hablar(texto + " Presiona verde para confirmar.", b)
    await b.nuevos()
    t0 = time.time()
    while time.time() - t0 < 9:
        await asyncio.sleep(0.12)
        n, _ = await b.nuevos()
        if n:
            return n[0] == VERDE
    return False


async def herramienta(nombre, a, b, leds):
    dig = "".join(x for x in str(a.get("numero", "")) if x.isdigit())
    if nombre == "buscar_contacto":
        q = str(a.get("nombre", "")).strip()
        res = [{"nombre": c["nombre"], "numero": c["numero"], "boton": k} for k, c in contactos().items()
               if c.get("numero") and q.lower() in c["nombre"].lower()]
        try:
            for l in (await asyncio.to_thread(_wa, "contactos", q)).splitlines()[:12]:
                p = l.split()
                num = next((x for x in p if x.isdigit() and len(x) >= 9), "")
                if num:
                    res.append({"nombre": l[:34].strip(), "numero": num})
        except Exception as e:
            anota("contactos: %r" % e)
        for c in res:
            AG["numeros"][c["numero"]] = c["nombre"]
        return json.dumps(res or "sin resultados", ensure_ascii=False)
    if nombre == "recordar":
        return recordar(a.get("dato", ""))
    if nombre in ("leer_chat", "enviar_mensaje") and not WA_CMD:
        return "Eso no está disponible en este Cello."
    if nombre in ("llamar", "enviar_mensaje", "leer_chat") and dig not in AG["numeros"]:
        return "Ese número no salió de buscar_contacto. Busca primero el contacto."
    quien = AG["numeros"].get(dig, "")
    if nombre == "llamar":
        if not await confirma(b, leds, "Llamar a %s." % quien):
            return "No se confirmó la llamada."
        anota("agente: llamando a %s (%s)" % (quien, dig))
        marcar(dig)
        AG["fin"] = True
        return "llamando"
    if nombre == "leer_chat":
        return (await asyncio.to_thread(_wa, "chat", dig, str(min(int(a.get("cuantos") or 8), 20))))[-3000:]
    if nombre == "enviar_mensaje":
        texto = str(a.get("texto", "")).strip()
        if not texto:
            return "Falta el texto."
        if not await confirma(b, leds, "Enviar a %s: %s" % (quien, texto)):
            return "No se confirmó el envío."
        anota("agente: mensaje a %s (%s): %s" % (quien, dig, texto))
        return (await asyncio.to_thread(_wa, "enviar", dig, texto, "-y"))[-400:] or "enviado"
    return "herramienta desconocida"


async def responder(texto, b, leds):
    for c in contactos().values():
        if c.get("numero"):
            AG["numeros"][c["numero"]] = c["nombre"]
    bot = ", ".join("%s = %s (%s)" % (k, c["nombre"], c["numero"] or "sin número") for k, c in contactos().items())
    AG["hist"].append({"role": "user", "content": texto})
    del AG["hist"][:-24]
    while AG["hist"] and AG["hist"][0]["role"] != "user":
        del AG["hist"][0]
    for _ in range(5):
        sis = AG_SIS.format(quien=QUIEN, botones=bot, memoria=memoria(), fecha=fecha())
        m = await pensando(leds, _llm, [{"role": "system", "content": sis}] + AG["hist"])
        m = {k: v for k, v in m.items() if k in ("role", "content", "tool_calls") and v is not None}
        AG["hist"].append(m)
        if not m.get("tool_calls"):
            return (m.get("content") or "").strip()
        for tc in m["tool_calls"]:
            try:
                args = json.loads(tc["function"]["arguments"] or "{}")
            except ValueError:
                args = {}
            anota("agente usa %s %s" % (tc["function"]["name"], json.dumps(args, ensure_ascii=False)[:120]))
            try:
                r = await herramienta(tc["function"]["name"], args, b, leds)
            except Exception as e:
                r = "error: %r" % e
            AG["hist"].append({"role": "tool", "tool_call_id": tc["id"], "content": str(r)})
        await leds.pon({"amarillo": 1})
        if AG.get("fin"):
            return ""
    return "No pude terminar eso."


async def conversar_agente(b, leds):
    """Corazón: escucha (LED verde), piensa (el amarillo late), responde (azul) y vuelve a escuchar hasta silencio o rojo."""
    AG["fin"] = False
    if time.time() - AG["visto"] > 600:          # si hace rato que no hablaban, saluda primero
        await leds.pon({"azul": 1})
        await decir(saludo())
    while E["estado"] == "libre" and not AG.get("fin"):
        AG["visto"] = time.time()
        await leds.pon({"verde": 1})
        pcm = await escuchar(b)
        if not pcm:
            break
        try:
            texto = await pensando(leds, transcribir, pcm)
            if len(texto) < 2:
                break
            anota("tú: " + texto)
            resp = await responder(texto, b, leds)
        except Exception as e:
            anota("agente: %r" % e)
            await decir("Perdona, ahora no logro pensar bien. Inténtalo en un ratito.")
            break
        if resp:
            AG["ultima"] = resp
            anota("agente: " + resp)
            await leds.pon({"azul": 1})
            if not await hablar(resp, b):
                break
    await b.nuevos()


async def agente_boton(x, b, leds):
    if x == "verde":
        await conversar_agente(b, leds)
    elif x == "amarillo":
        await hablar(AG["ultima"] or "Todavía no he dicho nada.", b)
    elif x == "azul":
        AG["hist"].clear(); AG["ultima"] = ""
        await decir("Conversación nueva.")


ORDEN = ["rojo", "amarillo", "verde", "azul"]        # orden físico de los botones


async def teclas():
    """Con la línea libre, la perilla recorre las opciones una por una y UN solo LED marca la elegida.
      girar   -> pasa a la opción siguiente/anterior (al pasar de la cuarta, cambia de función y la anuncia)
      pulsar la perilla, o el botón encendido -> hace la opción elegida
      pulsar otro botón -> lo elige y lo hace directo
    Funciones: Llamadas (cada opción un contacto; pide un segundo toque para confirmar) y páginas de Frases
    (cada opción dice una frase)."""
    b, leds = Botones(), Leds()
    pend, hasta = None, 0
    enc0, encsw0, acum = None, 0, 0
    f, sel, anunciar, cambio_f = 0, 0, 0.0, True
    t_sw, largo = 0.0, False
    while True:
        await asyncio.sleep(0.1)
        n, _ = await b.nuevos()
        st = b.s
        if E["estado"] != "libre":
            pend = None
            if E["estado"] == "en_llamada":
                await leds.pon({"rojo": 1})              # en llamada solo el rojo hace algo: colgar
            elif E["estado"] == "marcando":
                await leds.pon({})
            else:
                leds.act = {}                            # timbrando: el verde lo maneja el timbre
            enc0 = None
            continue
        if not st.get("pins"):
            continue
        pag = paginas()
        nf = 2 + len(pag)                                # 0 = llamadas, 1 = agente, 2.. = páginas de frases
        # --- perilla: 2 pasos del contador = 1 clic = una opción
        enc = st.get("enc", 0)
        if enc0 is None:
            enc0 = enc
        acum += enc - enc0
        enc0 = enc
        while abs(acum) >= 2:
            d = 1 if acum > 0 else -1
            acum -= 2 * d
            sel += d
            if sel > 3:
                sel, f, cambio_f = 0, (f + 1) % nf, True
            elif sel < 0:
                sel, f, cambio_f = 3, (f - 1) % nf, True
            pend, anunciar = None, time.time() + 0.35
        color = ORDEN[sel]
        frases_pag = pag[f - 2]["frases"] if f >= 2 else None
        nombre_f = ("Llamadas", "Agente")[f] if f < 2 else "Frases: " + pag[f - 2]["nombre"]
        E["modo"] = nombre_f
        if pend and time.time() > hasta:
            pend = None
        await leds.pon({color: 1})                       # un solo LED: la opción elegida
        if anunciar and time.time() >= anunciar:
            anunciar = 0.0
            if f == 1:
                opcion = AG_OPC[color]
            elif f:
                opcion = None                            # las frases no se dicen al pasar: solo al elegirlas
            else:
                c = contactos().get(color)
                opcion = (c["nombre"] if c.get("numero") else c["nombre"] + ", sin número") if c else "vacío"
            if cambio_f:
                anota("función: " + nombre_f)
                await decir(nombre_f + "." + (" " + opcion + "." if opcion else ""))
            elif opcion:
                await decir(opcion + ".")
            else:
                await cello("tone 1200 25 3000")         # clic corto al pasar por una frase
            cambio_f = False
            await b.nuevos()
            continue
        # --- elegir: perilla pulsada = la opción encendida; un botón = esa opción directamente
        # botón de la perilla = botón IA: al pulsarlo se habla con el agente, desde cualquier función
        sw = st.get("encsw") or 0
        hacer = []
        if sw and not encsw0:
            pend = None
            f, sel, color = 1, ORDEN.index("verde"), "verde"
            E["modo"] = "Agente"
            anota("botón IA")
            await conversar_agente(b, leds)
            enc0, acum = None, 0
            sw = b.s.get("encsw") or 0
        encsw0 = sw
        for x in n:
            if x in ORDEN:
                sel, color = ORDEN.index(x), x
                await leds.pon({color: 1})
                hacer = [x]
                break
        for x in hacer:
            if f == 1:
                await agente_boton(x, b, leds)
                enc0, acum = None, 0
                break
            if f:
                frase = frases_pag.get(x)
                if frase:
                    anota("dice: " + frase)
                    await decir(frase)
                    await b.nuevos()
                break
            c = contactos().get(x)
            if not c:
                break
            if not c.get("numero"):
                pend = None
                await decir("Falta guardar el número de %s." % c["nombre"])
            elif pend == x:
                pend = None
                anota("llamando a %s" % c["nombre"])
                await decir("Llamando a %s." % c["nombre"])
                marcar(c["numero"])
            else:                         # primer toque: anuncia y espera el segundo para confirmar
                pend, hasta = x, time.time() + 9
                await decir("Llamar a %s. Presiona otra vez para confirmar." % c["nombre"])
                hasta = time.time() + 7
            await b.nuevos()              # descarta lo pulsado mientras hablaba
            encsw0 = (b.s.get("encsw") or 0)


vigia_b = Botones()


def marcar(num):
    ident = uuid.uuid4().hex[:8]
    os.makedirs(os.path.join(DATA, "salida"), exist_ok=True)
    tmp = os.path.join(DATA, "salida", ".%s.tmp" % ident)
    json.dump({"tipo": "llamada", "para": num + "@s.whatsapp.net", "llamada": ident}, open(tmp, "w"))
    os.rename(tmp, os.path.join(DATA, "salida", ident + ".json"))
    pon("marcando", de=num)


async def vigia():
    """Si una llamada saliente queda 'marcando' más de 70 s sin respuesta del puente, se libera."""
    while True:
        await asyncio.sleep(1.2)
        if E["estado"] == "marcando" and time.time() - E["desde"] > 70:
            pon("libre", nota="no contestaron", de="")
        elif E["estado"] == "marcando":
            await cello("tone 425 350")          # tono de llamada mientras timbra allá



async def main():
    os.makedirs(DATA, exist_ok=True)
    os.chmod(DATA, 0o700)
    s1 = await asyncio.start_server(atender, "127.0.0.1", VOZ_PORT)
    s2 = await asyncio.start_server(web, "127.0.0.1", WEB_PORT)
    anota("servicio de llamadas listo: puente en :%d, página en http://127.0.0.1:%d" % (VOZ_PORT, WEB_PORT))
    asyncio.create_task(vigia())
    asyncio.create_task(teclas())
    asyncio.get_running_loop().run_in_executor(None, preparar_voces)
    async with s1, s2:
        await asyncio.gather(s1.serve_forever(), s2.serve_forever())


if __name__ == "__main__":
    asyncio.run(main())

# cello.py — banco de pruebas de Cello (ESP32-S3 + MicroPython)
# Un solo programa: recibe comandos de texto por USB serie, uno por línea,
# y responde con líneas de texto terminadas en "OK" o "ERR ...".
# Escribe "help" para ver los comandos.
import sys, time, json, struct, math, os, gc
from machine import Pin, I2C, SPI, I2S, ADC, mem32
import machine

# ---------------------------------------------------------------- mapa de pines
PINS = {
    "i2c_scl": 48, "i2c_sda": 47,                               # bus I2C: expansores + NFC
    "sd_cs": 4, "sd_sck": 6, "sd_mosi": 5, "sd_miso": 7,        # tarjeta SD (SPI)
    "mic_sck": 3, "mic_ws": 8, "mic_sd": 46,                    # micrófono I2S (canal izquierdo)
    "spk_bclk": 16, "spk_lrc": 17, "spk_din": 15,               # amplificador MAX98357 (I2S)
    "lcd_sck": None, "lcd_mosi": None, "lcd_dc": None,          # pantalla SPI (por calibrar)
    "lcd_cs": None, "lcd_rst": None, "lcd_bl": None,
    "laser": None,                                              # puntero láser (por calibrar)
    "enc_a": None, "enc_b": None, "enc_sw": None,               # encoder rotatorio (por calibrar)
}
CFG = {
    "btn_addr": 0x20, "btn_bits": [1, 2, 3, 4], "btn_active": 1,   # botones en el expansor
    "btn_names": ["b1", "b2", "b3", "b4"],
    "leds": [],            # lista de [addr, bit, nombre]; activos en bajo
    "nfc_addr": 0x24,
    "lcd_w": 240, "lcd_h": 320, "lcd_inv": 1, "lcd_madctl": 0, "lcd_xoff": 0, "lcd_yoff": 0,
    "laser_active": 1,
}
RESERVED = {
    0: "BOOT (strapping, pull-up)", 19: "USB D-", 20: "USB D+",
    26: "flash/PSRAM", 27: "flash/PSRAM", 28: "flash/PSRAM", 29: "flash/PSRAM",
    30: "flash/PSRAM", 31: "flash/PSRAM", 32: "flash/PSRAM",
    43: "UART0 TX", 44: "UART0 RX", 45: "strapping (VDD_SPI)", 46: "strapping",
}
ALL_GPIO = list(range(0, 22)) + list(range(33, 49))
FILE = "cello.json"


def load():
    try:
        with open(FILE) as f:
            d = json.load(f)
        PINS.update(d.get("pins", {}))
        CFG.update(d.get("cfg", {}))
    except OSError:
        pass


def save():
    with open(FILE, "w") as f:
        json.dump({"pins": PINS, "cfg": CFG}, f)


def need(*names):
    v = [PINS.get(n) for n in names]
    if None in v:
        raise ValueError("falta definir pin: " + ", ".join(n for n in names if PINS.get(n) is None))
    return v


# ---------------------------------------------------------------- I2C / expansores
_i2c = None
_shadow = {}


def i2c():
    global _i2c
    if _i2c is None:
        _i2c = I2C(0, scl=Pin(PINS["i2c_scl"]), sda=Pin(PINS["i2c_sda"]), freq=100000)
    return _i2c


def _retry(fn):
    for k in range(4):
        try:
            return fn()
        except OSError:
            time.sleep_ms(3)
    return fn()


def xread(addr):
    return _retry(lambda: i2c().readfrom(addr, 1)[0])


def xwrite(addr, val):
    _shadow[addr] = val & 0xFF
    _retry(lambda: i2c().writeto(addr, bytes([val & 0xFF])))


def xbit(addr, bit, v):
    cur = _shadow.get(addr, 0xFF)
    cur = (cur | (1 << bit)) if v else (cur & ~(1 << bit))
    xwrite(addr, cur)


def buttons():
    v = xread(CFG["btn_addr"])
    return [1 if ((v >> b) & 1) == CFG["btn_active"] else 0 for b in CFG["btn_bits"]]


def wait_button(ms):
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < ms:
        b = buttons()
        if any(b):
            time.sleep_ms(25)
            b2 = buttons()
            if b2 == b:
                i = b.index(1)
                while any(buttons()):
                    time.sleep_ms(10)
                return i
        time.sleep_ms(10)
    return None


def led(i, on):
    a, b = CFG["leds"][i][0], CFG["leds"][i][1]
    xbit(a, b, 0 if on else 1)


# ---------------------------------------------------------------- audio
RATE = 16000
_mic = _spk = None


def mic():
    global _mic
    if _mic is None:
        _mic = I2S(0, sck=Pin(PINS["mic_sck"]), ws=Pin(PINS["mic_ws"]), sd=Pin(PINS["mic_sd"]),
                   mode=I2S.RX, bits=32, format=I2S.MONO, rate=RATE, ibuf=64000)
        time.sleep_ms(150)
    return _mic


def mic_flush():
    mic(); mic_raw(8400)   # descarta lo viejo del buffer


_spkfmt = None


def spk(rate=RATE, ch=1):
    global _spk, _spkfmt
    if _spk is not None and _spkfmt != (rate, ch):
        _spk.deinit(); _spk = None
    if _spk is None:
        _spk = I2S(1, sck=Pin(PINS["spk_bclk"]), ws=Pin(PINS["spk_lrc"]), sd=Pin(PINS["spk_din"]),
                   mode=I2S.TX, bits=16, format=I2S.MONO if ch == 1 else I2S.STEREO, rate=rate, ibuf=32000)
        _spkfmt = (rate, ch)
    return _spk


def audio_off():
    global _mic, _spk
    for x in (_mic, _spk):
        if x:
            x.deinit()
    _mic = _spk = None


def mic_raw(n):
    b = bytearray(n * 4)
    mv = memoryview(b)
    got = 0
    m = mic()
    while got < len(b):
        got += m.readinto(mv[got:])
    return b


@micropython.native
def to16(raw, out, shift: int):
    n = len(raw) // 4
    s = 0
    for k in range(n):
        s += struct.unpack_from("<i", raw, 4 * k)[0] >> 8
    dc = s // n
    peak = 0
    acc = 0
    for k in range(n):
        x = ((struct.unpack_from("<i", raw, 4 * k)[0] >> 8) - dc) >> shift
        if x > 32767:
            x = 32767
        elif x < -32768:
            x = -32768
        a = x if x >= 0 else -x
        if a > peak:
            peak = a
        acc += a
        struct.pack_into("<h", out, 2 * k, x)
    return peak, acc // n


def tone_buf(freq, ms, amp=9000):
    n = RATE * ms // 1000
    b = bytearray(n * 2)
    w = 2 * math.pi * freq / RATE
    for k in range(n):
        env = min(1, k / 160, (n - k) / 160)
        struct.pack_into("<h", b, 2 * k, int(amp * env * math.sin(w * k)))
    return b


def play(b):
    s = spk()
    mv = memoryview(b)
    for o in range(0, len(b), 8000):
        s.write(mv[o:o + 8000])
    s.write(bytearray(3200))


def beep(freq=880, ms=150, amp=9000):
    play(tone_buf(freq, ms, amp))


def wav_header(nbytes):
    return (b"RIFF" + struct.pack("<I", 36 + nbytes) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16) + b"data" + struct.pack("<I", nbytes))


# ---------------------------------------------------------------- SD
_sd = None


def sd_mount():
    global _sd
    if _sd is None and "sd" in os.listdir("/"):
        _sd = True                 # ya la montó main.py al arrancar (para leer el programa desde la SD)
    if _sd is None:
        cs, sck, mosi, miso = need("sd_cs", "sd_sck", "sd_mosi", "sd_miso")
        _sd = machine.SDCard(slot=2, sck=Pin(sck), miso=Pin(miso), mosi=Pin(mosi), cs=Pin(cs), freq=20000000)
        os.mount(_sd, "/sd")
    return _sd


# ---------------------------------------------------------------- pantalla (ST7789 / ILI9341 y similares, MIPI DCS)
_lcd = None


class LCD:
    def __init__(self):
        sck, mosi, dc, cs = need("lcd_sck", "lcd_mosi", "lcd_dc", "lcd_cs")
        self.spi = SPI(1, baudrate=20000000, polarity=0, phase=0, sck=Pin(sck), mosi=Pin(mosi))
        self.dc = Pin(dc, Pin.OUT, value=1)
        self.cs = Pin(cs, Pin.OUT, value=1)
        if PINS["lcd_bl"] is not None:
            Pin(PINS["lcd_bl"], Pin.OUT, value=1)
        if PINS["lcd_rst"] is not None:
            r = Pin(PINS["lcd_rst"], Pin.OUT, value=1)
            time.sleep_ms(10); r(0); time.sleep_ms(20); r(1); time.sleep_ms(130)
        self.cmd(0x01); time.sleep_ms(150)
        self.cmd(0x11); time.sleep_ms(130)
        self.cmd(0x3A, b"\x55")
        self.cmd(0x36, bytes([CFG["lcd_madctl"]]))
        self.cmd(0x21 if CFG["lcd_inv"] else 0x20)
        self.cmd(0x13)
        self.cmd(0x29)

    def cmd(self, c, data=None):
        self.cs(0); self.dc(0); self.spi.write(bytes([c]))
        if data:
            self.dc(1); self.spi.write(data)
        self.cs(1)

    def window(self, x, y, w, h):
        x += CFG["lcd_xoff"]; y += CFG["lcd_yoff"]
        self.cmd(0x2A, struct.pack(">HH", x, x + w - 1))
        self.cmd(0x2B, struct.pack(">HH", y, y + h - 1))
        self.cs(0); self.dc(0); self.spi.write(b"\x2c"); self.dc(1)

    def rect(self, x, y, w, h, color):
        self.window(x, y, w, h)
        row = struct.pack(">H", color) * w
        n = 0
        chunk = row * max(1, 2048 // len(row))
        rows = len(chunk) // len(row)
        while n < h:
            k = min(rows, h - n)
            self.spi.write(memoryview(chunk)[:k * len(row)])
            n += k
        self.cs(1)

    def text(self, s, x, y, color=0xFFFF, bg=0, scale=2):
        import framebuf
        w = 8 * len(s)
        fb = framebuf.FrameBuffer(bytearray(w), w, 8, framebuf.MONO_HLSB)
        fb.text(s, 0, 0, 1)
        fg = struct.pack(">H", color); bgb = struct.pack(">H", bg)
        self.window(x, y, w * scale, 8 * scale)
        for r in range(8):
            line = b"".join((fg if fb.pixel(c, r) else bgb) * scale for c in range(w))
            for _ in range(scale):
                self.spi.write(line)
        self.cs(1)


def lcd():
    global _lcd
    if _lcd is None:
        _lcd = LCD()
    return _lcd


COLORS = {"rojo": 0xF800, "verde": 0x07E0, "azul": 0x001F, "blanco": 0xFFFF, "negro": 0,
          "amarillo": 0xFFE0, "cian": 0x07FF, "magenta": 0xF81F, "naranja": 0xFD20}


def lcd_perms(c):
    out = []
    for cs in c:
        for sck in c:
            if sck == cs: continue
            for mosi in c:
                if mosi in (cs, sck): continue
                for dc in c:
                    if dc in (cs, sck, mosi): continue
                    out.append((sck, mosi, dc, cs))
    return out


def lcd_try(sck, mosi, dc, cs, label, others=()):
    import framebuf
    for n in others:
        Pin(n, Pin.OUT, value=1)
    spi = SPI(1, baudrate=10000000, sck=Pin(sck), mosi=Pin(mosi))
    pdc = Pin(dc, Pin.OUT, value=1); pcs = Pin(cs, Pin.OUT, value=1)

    def c(x, d=None):
        pcs(0); pdc(0); spi.write(bytes([x]))
        if d:
            pdc(1); spi.write(d)
        pcs(1)
    c(0x11); time.sleep_ms(8)
    c(0x3A, b"\x55"); c(0x36, b"\x00"); c(0x13); c(0x29)
    w = 8 * len(label); sc = 4
    fb = framebuf.FrameBuffer(bytearray(w), w, 8, framebuf.MONO_HLSB)
    fb.text(label, 0, 0, 1)
    c(0x2A, struct.pack(">HH", 20, 20 + w * sc - 1))
    c(0x2B, struct.pack(">HH", 40, 40 + 8 * sc - 1))
    pcs(0); pdc(0); spi.write(b"\x2c"); pdc(1)
    for r in range(8):
        line = b"".join((b"\xff\xff" if fb.pixel(x, r) else b"\x00\x1f") * sc for x in range(w))
        for _ in range(sc):
            spi.write(line)
    pcs(1)
    spi.deinit()


# ---------------------------------------------------------------- NFC (PN532 por I2C)
def pn532_cmd(data, tout=1000):
    a = CFG["nfc_addr"]
    body = bytes([0xD4]) + bytes(data)
    ln = len(body)
    frame = bytes([0, 0, 0xFF, ln, (-ln) & 0xFF]) + body + bytes([(-sum(body)) & 0xFF, 0])
    _retry(lambda: i2c().writeto(a, frame))

    def ready(ms):
        t0 = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), t0) < ms:
            try:
                if i2c().readfrom(a, 1)[0] & 1:
                    return True
            except OSError:
                pass
            time.sleep_ms(10)
        return False
    if not ready(300):
        raise OSError("PN532 sin ACK")
    i2c().readfrom(a, 7)
    if not ready(tout):
        return None
    r = i2c().readfrom(a, 40)
    i = r.find(b"\x00\xff")
    ln = r[i + 2]
    return r[i + 4:i + 4 + ln]      # D5, cmd+1, datos...


# ---------------------------------------------------------------- comandos
def out(*a):
    print(*a)


def c_help(a):
    out("""Comandos de Cello:
  map                          mapa de pines y configuración
  set <nombre> <gpio|none>     definir un pin del mapa      cfg <clave> <json>   cambiar configuración
  save                         guardar mapa en la placa
  info                         chip, memoria, frecuencia
  fp                           huella eléctrica de todos los GPIO (solo lectura)
  gpio <n> [0|1|in|up|down]    leer o manejar un GPIO       adc <n>   leer voltaje (GPIO1-18)
  i2c                          escanear bus I2C             x <addr> [valor]  leer/escribir expansor
  xbit <addr> <bit> <0|1>      un bit de un expansor
  btn                          estado de botones            watch [seg]   ver pulsaciones en vivo
  led <n|nombre|all> <0|1>     encender LED                 leds          secuencia de LEDs
  ledcal [seg]                 calibrar: enciende cada salida candidata y esperas pulsando el botón del mismo color
  names <n1> <n2> <n3> <n4>    nombres/colores de los botones (en orden de bit)
  tone [hz] [ms] [amp]         tono por el parlante         mic [ms]      nivel del micrófono
  echo [seg]                   graba y reproduce            looptest      tono + micrófono (autoprueba de audio)
  rec [seg] [archivo]          graba WAV a la SD            play [archivo] reproduce WAV de la SD
  sd                           montar SD, listar, prueba de escritura/lectura
  lcdfind <pines...>           probar combinaciones de pines de pantalla (muestra un número)
  lcdperm <n> <pines...>       decir qué combinación es el número n
  lcd init|fill <color>|text <txt>|test|off     pantalla
  laser <0|1>                  láser                        pulse <gpio> [ms] [veces]  pulso en un GPIO
  nfc info|read|dump|write <texto>|url <url>|apdu <hex>|raw <hex>|poll <0|1>|off     lector NFC PN532
  wifi scan | wifi <ssid> <clave> | wifi off | ble scan | ble adv
  ls [dir] | rm <archivo> | fput/fget          archivos en la SD
  stream <0|1>                 audio en vivo por Wi-Fi: micrófono en http://<ip>:8080/mic.wav, parlante en TCP <ip>:8081 (PCM 16 kHz mono)
  miclive <0|1>                nivel de micrófono en el estado en vivo
  state                        estado en vivo (JSON)        enc [0]   contador del encoder
  all                          autoprueba de todo lo que no necesita ojos
  reset                        reiniciar la placa""")


def c_map(a):
    used = {}
    for k in sorted(PINS):
        out("  %-10s GPIO %s" % (k, PINS[k]))
        if PINS[k] is not None:
            used[PINS[k]] = k
    out("cfg", json.dumps(CFG))
    out("GPIO libres:", [n for n in ALL_GPIO if n not in used and n not in RESERVED])
    out("reservados:", json.dumps({str(k): v for k, v in RESERVED.items()}))


def c_set(a):
    if a[0] not in PINS:
        raise ValueError("nombre desconocido; ver map")
    PINS[a[0]] = None if a[1] in ("none", "-") else int(a[1])
    mon_sync()
    if a[0].startswith("enc"):
        enc_start()
    out(a[0], "=", PINS[a[0]])


def c_cfg(a):
    CFG[a[0]] = json.loads(" ".join(a[1:]))
    out(a[0], "=", CFG[a[0]])


def c_save(a):
    save(); out("guardado en", FILE)


def c_info(a):
    import esp
    gc.collect()
    out("MicroPython", sys.version)
    out("cpu_hz", machine.freq(), "flash", esp.flash_size(), "mem_libre", gc.mem_free())
    out("uid", machine.unique_id().hex())


def c_fp(a):
    skip = set(v for v in PINS.values() if v is not None) | {19, 20}
    for n in ALL_GPIO:
        if n in skip:
            continue
        r = []
        for pull in (Pin.PULL_UP, Pin.PULL_DOWN):
            p = Pin(n, Pin.IN, pull); time.sleep_ms(4); r.append(p.value())
        mv = ""
        if 1 <= n <= 18:
            Pin(n, Pin.IN, Pin.PULL_UP)
            mv = "%dmV con pull-up" % (ADC(Pin(n), atten=ADC.ATTN_11DB).read_uv() // 1000)
        Pin(n, Pin.IN)
        k = {(1, 0): "flotante", (1, 1): "ALTO fijo", (0, 0): "BAJO fijo"}.get(tuple(r), "raro")
        out("GPIO%-2d %-10s %s %s" % (n, k, mv, RESERVED.get(n, "")))


def c_gpio(a):
    n = int(a[0])
    if n in (19, 20) or 26 <= n <= 32:
        raise ValueError("GPIO reservado (USB/flash)")
    if len(a) == 1:
        out(Pin(n).value())
    elif a[1] in ("0", "1"):
        _outs[n] = int(a[1]); mon_sync()
        Pin(n, Pin.OUT, value=int(a[1])); out("gpio", n, "=", a[1])
    else:
        _outs.pop(n, None)
        p = Pin(n, Pin.IN, {"in": None, "up": Pin.PULL_UP, "down": Pin.PULL_DOWN}[a[1]])
        if a[1] == "up":
            mon_sync()
        time.sleep_ms(3); out(p.value())


def c_adc(a):
    out(ADC(Pin(int(a[0])), atten=ADC.ATTN_11DB).read_uv() // 1000, "mV")


def c_pulse(a):
    n = int(a[0]); ms = int(a[1]) if len(a) > 1 else 500; k = int(a[2]) if len(a) > 2 else 1
    p = Pin(n, Pin.OUT, value=0)
    for _ in range(k):
        p(1); time.sleep_ms(ms); p(0); time.sleep_ms(ms)
    Pin(n, Pin.IN)
    out("pulso en GPIO", n)


def c_i2c(a):
    out("scl", PINS["i2c_scl"], "sda", PINS["i2c_sda"], [hex(x) for x in i2c().scan()])


def c_x(a):
    ad = int(a[0], 0)
    if len(a) > 1:
        xwrite(ad, int(a[1], 0))
    out("{:#x} = {:08b}".format(ad, xread(ad)))


def c_xbit(a):
    xbit(int(a[0], 0), int(a[1]), int(a[2]))
    out("{:#x} = {:08b}".format(int(a[0], 0), xread(int(a[0], 0))))


def c_btn(a):
    out(dict(zip(CFG["btn_names"], buttons())))


def c_watch(a):
    ms = int(float(a[0]) * 1000) if a else 10000
    last = buttons(); t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < ms:
        b = buttons()
        for i in range(len(b)):
            if b[i] != last[i]:
                out("%6d %s %s" % (time.ticks_diff(time.ticks_ms(), t0), CFG["btn_names"][i], "PULSADO" if b[i] else "suelto"))
                if b[i] and i < len(CFG["leds"]) and a[1:] == ["led"]:
                    pass
        last = b
        time.sleep_ms(10)


def c_led(a):
    v = int(a[1])
    if a[0] == "all":
        for i in range(len(CFG["leds"])):
            led(i, v)
    else:
        names = [l[2] for l in CFG["leds"]]
        led(names.index(a[0]) if a[0] in names else int(a[0]), v)
    out("led", a[0], v)


def c_leds(a):
    for k in range(2):
        for i in range(len(CFG["leds"])):
            led(i, 1); time.sleep_ms(250); led(i, 0)
    out("secuencia hecha:", [l[2] for l in CFG["leds"]])


def c_ledcal(a):
    ms = int(float(a[0]) * 1000) if a else 5000
    ba = CFG["btn_addr"]
    cand = [(0x22, b) for b in range(8)] + [(ba, b) for b in range(8) if b not in CFG["btn_bits"]]
    leds = [None] * len(CFG["btn_bits"])
    for ad, b in cand:
        xbit(ad, b, 0)
        i = wait_button(ms)
        xbit(ad, b, 1)
        out("salida {:#x} bit {} -> {}".format(ad, b, "botón " + CFG["btn_names"][i] if i is not None else "nadie pulsó"))
        if i is not None:
            leds[i] = [ad, b, CFG["btn_names"][i]]
        time.sleep_ms(300)
    CFG["leds"] = [l for l in leds if l]
    out("leds =", json.dumps(CFG["leds"]))


def c_names(a):
    CFG["btn_names"] = a[:len(CFG["btn_bits"])]
    out(CFG["btn_names"])


def c_tone(a):
    f = int(a[0]) if a else 880; ms = int(a[1]) if len(a) > 1 else 400; amp = int(a[2]) if len(a) > 2 else 9000
    play(tone_buf(f, ms, amp)); out("tono", f, "Hz", ms, "ms")


def c_mic(a):
    ms = int(a[0]) if a else 500
    mic_flush()
    raw = mic_raw(RATE * ms // 1000)
    o = bytearray(len(raw) // 2)
    peak, avg = to16(raw, o, 8)
    out("pico", peak, "media", avg, "(16 bit, de 32767)")


def c_echo(a):
    s = float(a[0]) if a else 3
    out("grabando", s, "s..."); mic_flush()
    raw = mic_raw(int(RATE * s))
    o = bytearray(len(raw) // 2)
    peak, avg = to16(raw, o, 5)
    del raw; gc.collect()
    out("pico", peak, "media", avg, "- reproduciendo")
    play(o)


def c_looptest(a):
    mic(); spk()
    res = []
    for f in (500, 1000, 2000):
        t = tone_buf(f, 700)
        spk().write(t); time.sleep_ms(150)
        mic_flush()
        raw = mic_raw(1600)
        v = struct.unpack("<1600i", raw)
        m = sum(v) // 1600
        co = 2 * math.cos(2 * math.pi * f / RATE)
        s1 = s2 = e = 0.0
        for x in v:
            x = (x - m) / 2147483648.0
            s0 = x + co * s1 - s2; s2 = s1; s1 = s0; e += x * x
        frac = (s1 * s1 + s2 * s2 - co * s1 * s2) / (e * 800 + 1e-12)
        res.append(frac)
        out("%d Hz: fracción de tono captada %.2f, energía %.5f" % (f, frac, e))
        time.sleep_ms(500)
    out("AUDIO", "BIEN" if min(res) > 0.5 else "REVISAR")


def c_rec(a):
    s = float(a[0]) if a else 3; fn = a[1] if len(a) > 1 else "/sd/rec.wav"
    sd_mount(); mic_flush()
    raw = mic_raw(int(RATE * s))
    o = bytearray(len(raw) // 2)
    peak, avg = to16(raw, o, 5)
    with open(fn, "wb") as f:
        f.write(wav_header(len(o))); f.write(o)
    out("grabado", fn, len(o) + 44, "bytes, pico", peak)


def c_play(a):
    fn = " ".join(a).replace("%20", " ") if a else "/sd/rec.wav"
    if not fn.startswith("/"):
        fn = "/sd/" + fn
    sd_mount()
    with open(fn, "rb") as f:
        f.read(12)
        ch, rate, bits = 1, RATE, 16
        while True:
            h = f.read(8)
            cid, n = h[:4], struct.unpack("<I", h[4:])[0]
            if cid == b"fmt ":
                d = f.read(n + (n & 1))
                ch, rate, bits = struct.unpack_from("<H", d, 2)[0], struct.unpack_from("<I", d, 4)[0], struct.unpack_from("<H", d, 14)[0]
            elif cid == b"data":
                break
            else:
                f.read(n + (n & 1))
        out("wav:", rate, "Hz", ch, "canal(es)", bits, "bits", n, "bytes")
        if bits != 16:
            raise ValueError("solo WAV de 16 bits")
        s = spk(rate, ch)
        b = bytearray(8000); mv = memoryview(b)
        while True:
            k = f.readinto(b)
            if not k:
                break
            s.write(mv[:k])
    s.write(bytearray(8000))
    out("reproducido", fn)


def c_sd(a):
    sd_mount()
    st = os.statvfs("/sd")
    out("SD montada: %.1f MB total, %.1f MB libres" % (st[0] * st[2] / 1e6, st[0] * st[3] / 1e6))
    out("archivos:", os.listdir("/sd")[:30])
    msg = "cello %d" % time.ticks_ms()
    with open("/sd/cello_test.txt", "w") as f:
        f.write(msg)
    with open("/sd/cello_test.txt") as f:
        ok = f.read() == msg
    out("escritura/lectura:", "BIEN" if ok else "FALLA")


def c_lcdfind(a):
    c = [int(x) for x in a]
    perms = lcd_perms(c)
    out(len(perms), "combinaciones; mira qué número aparece en pantalla")
    for i, (sck, mosi, dc, cs) in enumerate(perms):
        lcd_try(sck, mosi, dc, cs, "%03d" % i, [n for n in c if n not in (sck, mosi, dc, cs)])
    for n in c:
        Pin(n, Pin.OUT, value=1)
    out("fin; usa: lcdperm <numero> <mismos pines>")


def c_lcdperm(a):
    c = [int(x) for x in a[1:]]
    sck, mosi, dc, cs = lcd_perms(c)[int(a[0])]
    out("sck", sck, "mosi", mosi, "dc", dc, "cs", cs)
    lcd_try(sck, mosi, dc, cs, "OK%s" % a[0], [n for n in c if n not in (sck, mosi, dc, cs)])


def c_lcd(a):
    global _lcd
    if a[0] == "init":
        _lcd = None; lcd(); out("pantalla iniciada")
    elif a[0] == "off":
        if PINS["lcd_bl"] is not None:
            Pin(PINS["lcd_bl"], Pin.OUT, value=0)
        out("luz apagada")
    elif a[0] == "fill":
        lcd().rect(0, 0, CFG["lcd_w"], CFG["lcd_h"], COLORS.get(a[1], 0) if not a[1].startswith("0x") else int(a[1], 0))
        out("relleno", a[1])
    elif a[0] == "text":
        lcd().text(" ".join(a[1:]), 4, 4, scale=2); out("texto")
    elif a[0] == "test":
        d = lcd(); w, h = CFG["lcd_w"], CFG["lcd_h"]
        names = ["rojo", "verde", "azul", "amarillo", "blanco"]
        for i, n in enumerate(names):
            d.rect(0, i * h // 5, w, h // 5, COLORS[n])
            d.text(n, 8, i * h // 5 + 8, 0, COLORS[n], 2)
        d.rect(0, 0, 6, 6, 0xF81F); d.rect(w - 6, h - 6, 6, 6, 0x07FF)
        out("franjas: rojo, verde, azul, amarillo, blanco; esquina sup-izq magenta, inf-der cian")


def c_laser(a):
    v = int(a[0])
    if CFG.get("laser_x"):
        xbit(CFG["laser_x"][0], CFG["laser_x"][1], 0 if v else 1); out("laser", v); return
    (p,) = need("laser")
    Pin(p, Pin.OUT, value=v if CFG["laser_active"] else 1 - v, drive=Pin.DRIVE_3)
    out("laser", v)


_nfc = {"init": False, "poll": 0, "uid": None, "info": None, "t": 0}
SAK = {0x00: "NTAG / MIFARE Ultralight", 0x08: "MIFARE Classic 1K", 0x09: "MIFARE Mini", 0x18: "MIFARE Classic 4K",
       0x20: "ISO 14443-4 (DESFire, tarjeta bancaria, teléfono)", 0x28: "ISO 14443-4 + Classic", 0x60: "ISO 14443-4 (teléfono/HCE)"}


def nfc_init():
    if not _nfc["init"]:
        pn532_cmd([0x14, 0x01, 0x14, 0x01])            # SAMConfiguration: modo normal
        pn532_cmd([0x32, 0x05, 0xFF, 0x01, 0x02])      # pocos reintentos: responde rápido si no hay tarjeta
        _nfc["init"] = True


def nfc_target(tout=400):
    """Busca una tarjeta ISO14443A. Devuelve (uid, atqa, sak) o None."""
    nfc_init()
    r = pn532_cmd([0x4A, 0x01, 0x00], tout=tout)
    if not r or len(r) < 8 or r[2] == 0:
        return None
    n = r[7]
    return bytes(r[8:8 + n]), bytes(r[4:6]), r[6]


def nfc_x(data, tout=600):
    """InDataExchange con la tarjeta 1. Devuelve los datos o lanza error."""
    r = pn532_cmd([0x40, 0x01] + list(data), tout=tout)
    if not r or len(r) < 3:
        raise OSError("la tarjeta no respondió")
    if r[2] & 0x3F:
        raise OSError("error PN532 %#x" % r[2])
    return bytes(r[3:])


def ndef_parse(mem):
    i = 0
    while i < len(mem) - 2:
        t = mem[i]
        if t == 0x00:
            i += 1; continue
        if t == 0xFE:
            break
        ln = mem[i + 1]
        if t == 0x03:
            rec = mem[i + 2:i + 2 + ln]
            if len(rec) < 4:
                return None
            tl, pl, ty = rec[1], rec[2], rec[3:3 + rec[1]]
            pay = rec[3 + tl:3 + tl + pl]
            if ty == b"T":
                k = pay[0] & 0x3F
                return "texto (%s): %s" % (pay[1:1 + k].decode(), pay[1 + k:].decode("utf-8", "replace"))
            if ty == b"U":
                pre = {0: "", 1: "http://www.", 2: "https://www.", 3: "http://", 4: "https://", 5: "tel:", 6: "mailto:"}.get(pay[0], "")
                return "url: " + pre + pay[1:].decode("utf-8", "replace")
            return "registro tipo %r: %s" % (bytes(ty), bytes(pay).hex())
        i += 2 + ln
    return None


def ndef_write(rec):
    tlv = bytes([0x03, len(rec)]) + rec + b"\xfe"
    tlv += b"\x00" * (-len(tlv) % 4)
    for k in range(0, len(tlv), 4):
        nfc_x([0xA2, 4 + k // 4] + list(tlv[k:k + 4]))
    return len(tlv)


def nfc_tick():
    """Sondeo en reposo: mantiene _nfc['uid'] con la tarjeta presente."""
    if not _nfc["poll"] or time.ticks_diff(time.ticks_ms(), _nfc["t"]) < 350:
        return
    try:
        t = nfc_target(120)
        _nfc["uid"] = t[0].hex() if t else None
        _nfc["info"] = SAK.get(t[2], "SAK %#x" % t[2]) if t else None
    except OSError:
        _nfc["uid"] = None
    _nfc["t"] = time.ticks_ms()


def c_nfc(a):
    sub = a[0] if a else "info"
    if sub == "info":
        r = pn532_cmd([0x02])
        out("PN532 firmware: IC=%#x ver=%d.%d soporte=%#x" % (r[2], r[3], r[4], r[5]))
        nfc_init()
        g = pn532_cmd([0x04])
        out("estado general:", bytes(g[2:]).hex(), "(campo RF %s)" % ("encendido" if g[3] else "apagado"))
        return
    if sub == "poll":
        _nfc["poll"] = int(a[1]) if len(a) > 1 else 1
        if CFG.get("nfc_poll") != _nfc["poll"]:
            CFG["nfc_poll"] = _nfc["poll"]; save()
        out("sondeo NFC", _nfc["poll"]); return
    if sub == "raw":       # nfc raw 4a0100  -> manda bytes de comando PN532 tal cual
        r = pn532_cmd(list(bytes.fromhex("".join(a[1:]))), tout=2000)
        out("respuesta:", bytes(r).hex() if r else "(nada)"); return
    if sub == "off":       # apagar el campo RF
        pn532_cmd([0x32, 0x01, 0x00]); out("campo RF apagado"); return
    t = nfc_target(int(float(a[1]) * 1000) if sub == "read" and len(a) > 1 else 3000)
    if not t:
        out("ninguna tarjeta"); return
    uid, atqa, sak = t
    out("tarjeta UID", uid.hex(), "ATQA", atqa.hex(), "SAK", hex(sak), "->", SAK.get(sak, "desconocida"))
    if sub == "read":
        if sak == 0:
            try:
                mem = b"".join(nfc_x([0x30, pg]) for pg in (4, 8, 12, 16))
                out("contenido NDEF:", ndef_parse(mem) or "(vacío o sin formato NDEF)")
            except OSError as e:
                out("no pude leer páginas:", e)
    elif sub == "dump":
        if sak == 0:
            mem = b""
            for pg in range(0, int(a[1]) if len(a) > 1 else 44, 4):
                try:
                    d = nfc_x([0x30, pg])
                except OSError:
                    break
                mem += d
                for k in range(4):
                    out("pág %2d: %s  %s" % (pg + k, d[4 * k:4 * k + 4].hex(), "".join(chr(c) if 32 <= c < 127 else "." for c in d[4 * k:4 * k + 4])))
            out("NDEF:", ndef_parse(mem[16:]) or "(nada)")
        elif sak in (0x08, 0x18, 0x09):
            key = bytes.fromhex(a[2]) if len(a) > 2 else b"\xff" * 6
            for blk in range(0, int(a[1]) if len(a) > 1 else 8):
                try:
                    if blk % 4 == 0:
                        nfc_x([0x60, blk] + list(key) + list(uid[:4]))
                    out("bloque %2d: %s" % (blk, nfc_x([0x30, blk]).hex()))
                except OSError as e:
                    out("bloque %2d: %s (clave A %s)" % (blk, e, key.hex())); nfc_target(300)
        else:
            out("tipo sin volcado directo; prueba: nfc apdu <hex>")
    elif sub in ("write", "url"):
        if sak != 0:
            raise ValueError("solo escribo NDEF en NTAG/Ultralight")
        txt = " ".join(a[1:]).encode()
        if sub == "write":
            pay = b"\x02es" + txt; ty = b"T"
        else:
            pre = 4 if txt.startswith(b"https://") else (3 if txt.startswith(b"http://") else 0)
            pay = bytes([pre]) + txt[(8 if pre == 4 else 7 if pre == 3 else 0):]; ty = b"U"
        n = ndef_write(bytes([0xD1, 0x01, len(pay)]) + ty + pay)
        out("escritos", n, "bytes; verificación:", ndef_parse(b"".join(nfc_x([0x30, pg]) for pg in (4, 8, 12, 16))))
    elif sub == "apdu":    # nfc apdu 00a4040007d2760000850101  (tarjetas ISO 14443-4)
        out("respuesta:", nfc_x(list(bytes.fromhex("".join(a[1:]))), tout=2000).hex())
    else:
        raise ValueError("nfc info|read|dump|write <texto>|url <url>|apdu <hex>|raw <hex>|poll <0|1>|off")


def c_wifi(a):
    import network
    w = network.WLAN(network.STA_IF)
    if a[0] == "off":
        w.active(False); out("wifi apagado"); return
    w.active(True)
    if a[0] == "scan":
        for s in sorted(w.scan(), key=lambda s: -s[3])[:15]:
            out("%4d dBm  canal %2d  %s" % (s[3], s[2], s[0].decode("utf-8", "replace")))
        return
    CFG["wifi"] = [a[0].replace("%20", " "), " ".join(a[1:])]
    w.disconnect()
    ip = wifi_up(15000)
    if ip:
        save()
    out("conectado (red guardada)" if ip else "NO conectado", w.ifconfig())


def c_ble(a):
    import bluetooth
    b = bluetooth.BLE(); b.active(True)
    if a[0] == "adv":
        name = b"Cello"
        b.gap_advertise(100000, b"\x02\x01\x06" + bytes([len(name) + 1, 9]) + name)
        out("anunciando como 'Cello' (busca con el teléfono)"); return
    seen = {}

    def irq(ev, d):
        if ev == 5:
            seen[bytes(d[1]).hex()] = d[3]
    b.irq(irq)
    b.gap_scan(3000, 30000, 30000)
    time.sleep(3.3)
    out(len(seen), "dispositivos BLE:", sorted(seen.items(), key=lambda x: -x[1])[:8])


def c_all(a):
    for name, fn, arg in (("info", c_info, []), ("i2c", c_i2c, []), ("botones", c_btn, []), ("nfc", c_nfc, ["info"]),
                          ("sd", c_sd, []), ("audio", c_looptest, []), ("wifi", c_wifi, ["scan"]), ("ble", c_ble, ["scan"])):
        out("---", name)
        try:
            fn(arg)
        except Exception as e:
            out("FALLA", name, repr(e))


def c_reset(a):
    out("reiniciando"); out("OK"); time.sleep_ms(200); machine.reset()


# ---------------------------------------------------------------- monitor en vivo
# Sin interrupciones en pines desconocidos (un pin ruidoso puede colgar la placa):
# se muestrean por sondeo mientras el programa espera comandos.
_mon = {}      # gpio -> [Pin, cambios, último nivel]
_outs = {}     # gpio -> valor (salidas manuales)
_enc = [0]
_miclive = [0]
_xprev = {}
_xchg = {}     # "0x22" -> [cambios por bit]


def mon_sync():
    used = set(v for v in PINS.values() if v is not None) | {19, 20}
    for n in ALL_GPIO:
        want = n not in used and n not in _outs
        if want and n not in _mon:
            _mon[n] = [Pin(n, Pin.IN, Pin.PULL_UP), 0, 1]
        elif not want and n in _mon:
            del _mon[n]


def mon_sample():
    for m in _mon.values():
        v = m[0].value()
        if v != m[2]:
            m[1] += 1; m[2] = v


def enc_start():
    if PINS.get("enc_a") is None or PINS.get("enc_b") is None:
        return
    pa = Pin(PINS["enc_a"], Pin.IN, Pin.PULL_UP); pb = Pin(PINS["enc_b"], Pin.IN, Pin.PULL_UP)

    def h(p):
        _enc[0] += 1 if pa.value() != pb.value() else -1
    pa.irq(h, Pin.IRQ_RISING | Pin.IRQ_FALLING)
    if PINS.get("enc_sw") is not None:
        Pin(PINS["enc_sw"], Pin.IN, Pin.PULL_UP)


# Pulsaciones retenidas: se cuentan en la placa cada 25 ms, así no se pierde ninguna
# aunque quien consulta el estado lo haga despacio (durante una llamada).
_bp = [0, 0, 0, 0, 0, 0, 0, 0]
_bl = [0, 0, 0, 0, 0, 0, 0, 0]
_bt = [0]


def btn_tick():
    now = time.ticks_ms()
    if time.ticks_diff(now, _bt[0]) < 25:
        return
    _bt[0] = now
    try:
        v = xread(CFG["btn_addr"])
    except OSError:
        return
    i = 0
    for b in CFG["btn_bits"]:
        on = 1 if ((v >> b) & 1) == CFG["btn_active"] else 0
        if on and not _bl[i]:
            _bp[i] += 1
        _bl[i] = on
        i += 1


def c_state(a):
    n = len(CFG["btn_bits"])
    if _st["cli"] or _sp["cli"]:
        # En llamada: respuesta mínima para no robarle tiempo al audio.
        print('{"llamada": 1, "btn": %s, "bp": %s, "oyente": %s, "parlante_red": %s}' % (
            json.dumps(_bl[:n]), json.dumps(_bp[:n]), "true" if _st["cli"] else "false", "true" if _sp["cli"] else "false"))
        return
    xs = {}
    for ad in (0x20, 0x22):
        k = hex(ad)
        try:
            v = xread(ad)
        except OSError:
            v = -1
        if v >= 0 and k in _xprev and _xprev[k] >= 0:
            d = v ^ _xprev[k]
            c = _xchg.setdefault(k, [0] * 8)
            for b in range(8):
                if (d >> b) & 1:
                    c[b] += 1
        _xprev[k] = v
        xs[k] = [v, _shadow.get(ad, 0xFF), _xchg.get(k, [0] * 8)]
    v = xs[hex(CFG["btn_addr"])][0]
    d = {"x": xs,
         "btn": [1 if v >= 0 and ((v >> b) & 1) == CFG["btn_active"] else 0 for b in CFG["btn_bits"]],
         "gpio": {str(n): [m[2], m[1]] for n, m in _mon.items()},
         "outs": {str(n): v for n, v in _outs.items()},
         "enc": _enc[0],
         "encsw": (1 - Pin(PINS["enc_sw"]).value()) if PINS.get("enc_sw") is not None else None,
         "pins": PINS, "cfg": {k: v for k, v in CFG.items() if k != "wifi"}, "mem": gc.mem_free(),
         "ip": _st["ip"], "stream": _st["srv"] is not None, "oyente": _st["cli"] is not None, "parlante_red": _sp["cli"] is not None,
         "nfc": {"poll": _nfc["poll"], "uid": _nfc["uid"], "tipo": _nfc["info"]},
         "bp": _bp[:n], "llamada": 0}
    if _miclive[0] and _st["cli"] is None:
        raw = mic_raw(480)
        o = bytearray(960)
        d["mic"] = to16(raw, o, 6)
    print(json.dumps(d))


def c_miclive(a):
    _miclive[0] = int(a[0]) if a else 1
    if _miclive[0]:
        mic_flush()
    out("miclive", _miclive[0])


def c_enc(a):
    if a and a[0] == "0":
        _enc[0] = 0
    enc_start(); out("encoder", _enc[0])


# ---------------------------------------------------------------- Wi-Fi y streaming del micrófono
# La placa sirve un WAV sin fin en http://<ip>:8080/mic.wav (16 kHz, mono, 16 bits).
_st = {"srv": None, "cli": None, "dc": 0, "ip": None}
_sraw = bytearray(512 * 4)
_spcm = bytearray(512 * 2)


def wifi_up(wait=12000):
    import network
    c = CFG.get("wifi")
    if not c:
        return None
    w = network.WLAN(network.STA_IF)
    if not w.isconnected():
        w.active(True)
        try:
            w.connect(c[0], c[1])
        except OSError:
            pass
        t0 = time.ticks_ms()
        while not w.isconnected() and time.ticks_diff(time.ticks_ms(), t0) < wait:
            time.sleep_ms(200)
    _st["ip"] = w.ifconfig()[0] if w.isconnected() else None
    return _st["ip"]


@micropython.viper
def pcm16(src: ptr32, dst: ptr16, n: int, shift: int, dc: int) -> int:
    for i in range(n):
        x = src[i] >> 8
        dc += (x - dc) >> 9
        y = (x - dc) >> shift
        if y > 32767:
            y = 32767
        elif y < -32768:
            y = -32768
        dst[i] = y
    return dc


def stream_close():
    if _st["cli"]:
        try:
            _st["cli"].close()
        except OSError:
            pass
    _st["cli"] = None


def stream_pump():
    srv = _st["srv"]
    if srv is None:
        return
    if _st["cli"] is None:
        try:
            c, addr = srv.accept()
        except OSError:
            return
        try:
            c.settimeout(0.5)
            c.recv(600)
            c.write(b"HTTP/1.0 200 OK\r\nContent-Type: audio/wav\r\nAccess-Control-Allow-Origin: *\r\n"
                    b"Cache-Control: no-store\r\nConnection: close\r\n\r\n")
            c.write(b"RIFF\xff\xff\xff\xffWAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16)
                    + b"data\xff\xff\xff\xff")
            _st["cli"] = c
            mic_flush()
        except OSError:
            c.close()
        return
    m = mic()
    sh = CFG.get("mic_shift", 5)
    for k in range(10):
        t0 = time.ticks_us()
        m.readinto(_sraw)
        dt = time.ticks_diff(time.ticks_us(), t0)
        _st["dc"] = pcm16(_sraw, _spcm, 512, sh, _st["dc"])
        try:
            _st["cli"].write(_spcm)
        except OSError:
            stream_close()
            return
        if dt > 3000:       # tuvo que esperar muestras: ya estamos al día
            break


# Entrada de audio para el parlante: quien se conecte al puerto 8081 y mande PCM crudo
# (16 kHz, mono, 16 bits) suena por el parlante. Con el stream del micrófono da audio en los dos sentidos.
_sp = {"srv": None, "cli": None, "odd": b""}
_spbuf = bytearray(4096)


def spk_close():
    if _sp["cli"]:
        try:
            _sp["cli"].close()
        except OSError:
            pass
    _sp["cli"] = None


def spk_pump():
    srv = _sp["srv"]
    if srv is None:
        return
    c = _sp["cli"]
    if c is None:
        try:
            c, addr = srv.accept()
        except OSError:
            return
        c.setblocking(False)
        _sp["cli"] = c; _sp["odd"] = b""
        spk(RATE, 1)
        return
    try:
        n = c.readinto(_spbuf)
    except OSError as e:
        n = None if e.errno == 11 else 0
    if n is None:
        return
    if n == 0:
        spk_close(); return
    d = _sp["odd"] + bytes(memoryview(_spbuf)[:n]) if (_sp["odd"] or n & 1) else memoryview(_spbuf)[:n]
    k = len(d) & ~1
    _sp["odd"] = bytes(d[k:]) if k != len(d) else b""
    if k:
        spk(RATE, 1).write(d[:k])


def c_stream(a):
    on = int(a[0]) if a else 1
    if on:
        ip = wifi_up()
        if not ip:
            raise OSError("sin Wi-Fi: usa primero  wifi <red> <clave>  (espacios de la red como %20)")
        if _st["srv"] is None:
            import socket
            sk = socket.socket()
            sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sk.bind(("0.0.0.0", 8080)); sk.listen(1); sk.setblocking(False)
            _st["srv"] = sk
            sp = socket.socket()
            sp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sp.bind(("0.0.0.0", 8081)); sp.listen(1); sp.setblocking(False)
            _sp["srv"] = sp
        mic()
        out("micrófono en vivo: http://%s:8080/mic.wav" % ip)
    else:
        stream_close(); spk_close()
        if _st["srv"]:
            _st["srv"].close(); _st["srv"] = None
        if _sp["srv"]:
            _sp["srv"].close(); _sp["srv"] = None
        out("stream detenido")
    if CFG.get("stream") != on:
        CFG["stream"] = on; save()


# ---------------------------------------------------------------- archivos (SD)
def _fn(x):
    x = x.replace("%20", " ")
    return x if x.startswith("/") else "/sd/" + x


def c_ls(a):
    sd_mount()
    d = _fn(a[0]) if a else "/sd"
    for name in os.listdir(d):
        try:
            st = os.stat(d + "/" + name)
            out(json.dumps([name, st[6], 1 if st[0] & 0x4000 else 0]))
        except OSError:
            pass


def c_fput(a):      # fput <ruta> <w|a> <base64>
    import binascii
    sd_mount()
    data = binascii.a2b_base64(a[2])
    with open(_fn(a[0]), a[1] + "b") as f:
        f.write(data)
    out(len(data))


def c_fget(a):      # fget <ruta> <desde> <n>
    import binascii
    sd_mount()
    with open(_fn(a[0]), "rb") as f:
        f.seek(int(a[1]))
        out(binascii.b2a_base64(f.read(int(a[2]))).decode().strip())


def c_rm(a):
    sd_mount(); os.remove(_fn(a[0])); out("borrado", a[0])


def c_mkdir(a):     # mkdir <carpeta>
    sd_mount()
    try:
        os.mkdir(_fn(a[0])); out("creada", a[0])
    except OSError as e:
        if e.args[0] != 17:
            raise
        out("ya existe", a[0])


def c_mv(a):        # mv <de> <a>   (reemplaza el destino)
    sd_mount()
    try:
        os.remove(_fn(a[1]))
    except OSError:
        pass
    os.rename(_fn(a[0]), _fn(a[1])); out("movido", a[0], "->", a[1])


def _sha(fn):
    import hashlib, binascii
    h = hashlib.sha256()
    with open(fn, "rb") as f:
        while True:
            b = f.read(2048)
            if not b:
                break
            h.update(b)
    return binascii.hexlify(h.digest()).decode()


def c_sha(a):       # sha <archivo>: sha256, para verificar lo que se subió
    sd_mount(); out(_sha(_fn(a[0])))


# ---------------------------------------------------------------- programa en la SD
# main.py (en la flash) carga este programa desde /sd/prog/cello.py si existe; si no hay SD, si falla,
# o si se mantiene el botón ROJO al encender, usa la copia de la flash.
ORIGEN = "sd" if __file__.startswith("/sd") else "flash"


def c_prog(a):      # prog: de dónde se cargó el programa y cómo fue el último arranque
    try:
        arr = open("/arranque.txt").read().strip()
    except OSError:
        arr = ""
    out(json.dumps({"origen": ORIGEN, "archivo": __file__, "bytes": os.stat(__file__)[6],
                    "sha": _sha(__file__)[:12], "arranque": arr}))


def c_recargar(a):  # recargar: reinicia el programa (vuelve a leerlo de la SD) sin desconectar el USB
    for d in (_st, _sp):
        for k in ("cli", "srv"):
            try:
                d[k].close()
            except Exception:
                pass
            d[k] = None
    out("recargando el programa..."); print("OK")
    time.sleep_ms(150)
    machine.soft_reset()


def c_run(a):       # run <archivo.py> [args]: ejecuta un programa de la SD con todo Cello a mano (cmd, led, play...)
    sd_mount()
    fn = _fn(a[0])
    if not fn.endswith(".py"):
        fn += ".py"
    try:
        os.stat(fn)
    except OSError:
        fn2 = _fn("apps/" + a[0] + ("" if a[0].endswith(".py") else ".py"))
        os.stat(fn2); fn = fn2
    g = dict(globals()); g["ARGS"] = a[1:]; g["__name__"] = "app"
    with open(fn) as f:
        src = f.read()
    out("ejecutando", fn)
    exec(src, g)


CMDS = {k[2:]: v for k, v in globals().items() if k.startswith("c_")}


def cmd(line):
    p = line.split()
    if not p:
        return
    fn = CMDS.get(p[0])
    if not fn:
        print("ERR comando desconocido:", p[0]); return
    try:
        fn(p[1:])
        print("OK")
    except Exception as e:
        sys.print_exception(e)
        print("ERR", repr(e))


def loop():
    import select
    load()
    for ad in (0x20, 0x22):
        try:
            xwrite(ad, 0xFF)
        except OSError:
            pass
    mon_sync(); enc_start()
    _nfc["poll"] = CFG.get("nfc_poll", 0)
    if CFG.get("wifi"):
        try:
            if wifi_up(8000) and CFG.get("stream"):
                c_stream(["1"])
        except Exception as e:
            sys.print_exception(e)
    print("Cello listo. 'help' para ver comandos.")
    print("OK")
    pl = select.poll()
    pl.register(sys.stdin, select.POLLIN)
    while True:
        if pl.poll(0 if (_st["cli"] or _sp["cli"]) else 2):
            line = sys.stdin.readline()
            if line:
                cmd(line.strip())
        else:
            btn_tick()
            if not (_st["cli"] or _sp["cli"]):
                mon_sample()
            stream_pump()
            spk_pump()
            if _nfc["poll"] and not (_st["cli"] or _sp["cli"]):   # el sondeo NFC cortaría el audio en vivo
                nfc_tick()

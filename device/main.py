# Arranque de Cello (vive en la flash).
# Carga el programa desde la tarjeta SD (/sd/prog/cello.py) si está; usa la copia de la flash
# si no hay SD, si el programa de la SD falla, o si se mantiene el botón ROJO al encender (modo seguro).
import sys, os, time, machine
from machine import Pin

PROG = "/sd/prog"


def anota(t):
    print(t)
    try:
        with open("/arranque.txt", "w") as f:
            f.write(t)
    except OSError:
        pass


def montar_sd():
    if "sd" in os.listdir("/"):
        return True
    try:
        os.mount(machine.SDCard(slot=2, sck=Pin(6), miso=Pin(7), mosi=Pin(5), cs=Pin(4), freq=20000000), "/sd")
        return True
    except Exception:
        return False


def rojo_apretado():
    try:
        i2c = machine.SoftI2C(scl=Pin(48), sda=Pin(47), freq=100000)
        i2c.writeto(0x20, b"\xff")
        return bool(i2c.readfrom(0x20, 1)[0] & 0x02)
    except OSError:
        return False


def cargar(desde_sd):
    sys.modules.pop("cello", None)
    while PROG in sys.path:
        sys.path.remove(PROG)
    if desde_sd:
        sys.path.insert(0, PROG)
    import cello
    return cello


rtc = machine.RTC()
fallo = rtc.memory() == b"sd-fallo"      # el programa de la SD se cayó en el arranque anterior
rtc.memory(b"")
usar_sd = False
if fallo:
    anota("arranque: el programa de la SD falló la vez anterior -> programa de la flash")
elif rojo_apretado():
    anota("arranque: botón rojo apretado -> modo seguro, programa de la flash")
elif not montar_sd():
    anota("arranque: sin tarjeta SD -> programa de la flash")
else:
    try:
        os.stat(PROG + "/cello.py")
        usar_sd = True
    except OSError:
        anota("arranque: la SD no tiene prog/cello.py -> programa de la flash")

if usar_sd:
    try:
        t = time.ticks_ms()
        cello = cargar(True)
        anota("arranque: programa de la SD (cargado en %d ms)" % time.ticks_diff(time.ticks_ms(), t))
        cello.loop()
    except Exception as e:                 # Ctrl-C y recargar (SystemExit) no entran aquí
        sys.print_exception(e)
        try:
            with open("/sd/prog/error.txt", "w") as f:
                sys.print_exception(e, f)
        except Exception:
            pass
        print("arranque: el programa de la SD falló (%r); reinicio con el de la flash" % e)
        rtc.memory(b"sd-fallo")
        time.sleep_ms(300)
        machine.soft_reset()
else:
    cello = cargar(False)
    cello.loop()

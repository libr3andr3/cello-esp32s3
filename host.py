#!/usr/bin/env python3
# Envía comandos al programa de pruebas de Cello por USB serie.
#   ./cello <comando...>      un comando       ./cello      modo interactivo
import serial, sys, time, os
import glob
PORT = os.environ.get("CELLO_PORT") or (sorted(glob.glob("/dev/serial/by-id/usb-Espressif*")) or sorted(glob.glob("/dev/ttyACM*")) or ["/dev/ttyACM0"])[0]
TOUT = float(os.environ.get("CELLO_TIMEOUT", "120"))

def send(s, line):
    s.reset_input_buffer()
    s.write(line.encode() + b"\n")
    t0 = time.time(); buf = b""; rc = 2
    while time.time() - t0 < TOUT:
        buf += s.read(256)
        while b"\n" in buf:
            l, buf = buf.split(b"\n", 1)
            l = l.decode("utf-8", "replace").rstrip("\r")
            if l == "OK": return 0
            print(l, flush=True)
            if l.startswith("ERR"): return 1
    print("(sin respuesta en %ss)" % TOUT)
    return rc

s = serial.Serial(PORT, 115200, timeout=0.1, write_timeout=2)
if len(sys.argv) > 1:
    sys.exit(send(s, " ".join(sys.argv[1:])))
while True:
    try: line = input("cello> ")
    except EOFError: break
    if line.strip() in ("exit", "quit"): break
    send(s, line)

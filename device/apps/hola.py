# Ejemplo de programa para la SD de Cello: se ejecuta con  run hola  (o ./cello --app device/apps/hola.py).
# Tiene a mano todo el programa de Cello: c_led, c_tone, c_play, xread, PINS, CFG... y ARGS (argumentos).
# Ojo: no imprimas una línea que sea solo "OK" (la usa el protocolo para marcar el fin del comando).
import time
vueltas = int(ARGS[0]) if ARGS else 2
colores = ["rojo", "amarillo", "verde", "azul"]
notas = [523, 659, 784, 1047]
for _ in range(vueltas):
    for c, n in zip(colores, notas):
        c_led([c, "1"])
        c_tone([str(n), "90", "6000"])
        c_led([c, "0"])
print("hola desde la SD:", ORIGEN, "-", vueltas, "vueltas")

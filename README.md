# Cello — pinout y banco de pruebas (ESP32-S3)

Cello es un dispositivo de comunicación construido sobre una placa de desarrollo **ESP32-S3**
(2 MB de PSRAM integrada, 8 MB de flash): 4 botones de color con sus LEDs, encoder rotatorio,
micrófono I2S, amplificador I2S con parlante, tarjeta SD, lector NFC, puntero láser y una pantalla SPI.

Este repositorio documenta **qué hay en cada pin** y trae el programa con el que se descubrió y se
prueba todo: un único programa MicroPython en la placa que recibe comandos de texto, y un monitor web
local para verlo en vivo.

> El pinout no salió de un esquemático: se dedujo sondeando la placa (ver [Cómo se encontró cada cosa](#cómo-se-encontró-cada-cosa)).
> Lo marcado como *por confirmar* todavía no está verificado.

## Pinout

### Por función

| Función | Señal | GPIO | Notas |
|---|---|---|---|
| **Bus I2C** | SCL | 48 | Comparte pin con el LED RGB integrado de la placa (cambia de color con el tráfico I2C) |
| | SDA | 47 | Pull-ups externos |
| **Tarjeta SD** (SPI) | CS | 4 | |
| | MOSI | 5 | |
| | SCK | 6 | |
| | MISO | 7 | |
| **Micrófono I2S** | SCK (BCLK) | 3 | Pin de strapping; sin problema tras el arranque |
| | WS (LRCLK) | 8 | |
| | SD (datos) | 46 | Pin de strapping. El micrófono entrega el canal **izquierdo** |
| **Amplificador I2S** (MAX98357) | DIN | 15 | |
| | BCLK | 16 | |
| | LRC | 17 | |
| **Encoder rotatorio** | A | 42 | Pull-ups externos |
| | B | 41 | |
| | Pulsador | 40 | Activo en bajo |
| **Láser** | Control | 13 | Activo en alto |
| **Pantalla SPI** | — | ¿35–38? | *Sin mapear* (la pantalla no enciende; posiblemente dañada) |
| **USB** | D− / D+ | 19 / 20 | USB nativo (consola de MicroPython) |
| **Flash / PSRAM** | — | 26–32 | No usar |

### Dispositivos en el bus I2C (SCL=48, SDA=47)

| Dirección | Chip | Uso |
|---|---|---|
| `0x20` | Expansor de 8 bits tipo PCF8574 | **Botones** |
| `0x22` | Expansor de 8 bits tipo PCF8574 | **LEDs** |
| `0x24` | PN532 | **Lector NFC** (firmware 1.6) |

**Expansor `0x20` — botones** (activos en alto: el bit lee 1 al pulsar)

| Bit | P0 | P1 | P2 | P3 | P4 | P5 | P6 | P7 |
|---|---|---|---|---|---|---|---|---|
| Uso | libre | botón **rojo** | botón **amarillo** | botón **verde** | botón **azul** | libre | libre | libre |

**Expansor `0x22` — LEDs** (activos en bajo: escribir 0 enciende)

| Bit | P0 | P1 | P2 | P3 | P4 | P5 | P6 | P7 |
|---|---|---|---|---|---|---|---|---|
| Uso | libre | LED | LED | LED | LED | libre | libre | libre |

Los cuatro bits P1–P4 encienden algo; se asume el mismo orden de colores que los botones
(rojo, amarillo, verde, azul), *por confirmar*.

### GPIO por GPIO

| GPIO | Uso | | GPIO | Uso |
|---|---|---|---|---|
| 0 | Botón BOOT (strapping) | | 21 | libre |
| 1 | libre | | 26–32 | flash / PSRAM |
| 2 | libre | | 33 | libre |
| 3 | Micrófono SCK | | 34 | libre |
| 4 | SD CS | | 35 | libre (¿pantalla?) |
| 5 | SD MOSI | | 36 | libre (¿pantalla?) |
| 6 | SD SCK | | 37 | libre (¿pantalla?) |
| 7 | SD MISO | | 38 | libre (¿pantalla?) |
| 8 | Micrófono WS | | 39 | libre |
| 9 | libre | | 40 | Encoder pulsador |
| 10 | libre | | 41 | Encoder B |
| 11 | libre | | 42 | Encoder A |
| 12 | libre | | 43 | UART0 TX |
| 13 | **Láser** | | 44 | UART0 RX |
| 14 | libre | | 45 | libre (strapping VDD_SPI) |
| 15 | Parlante DIN | | 46 | Micrófono SD (strapping) |
| 16 | Parlante BCLK | | 47 | I2C SDA |
| 17 | Parlante LRC | | 48 | I2C SCL + LED RGB de la placa |
| 18 | libre | | 19 / 20 | USB D− / D+ |

"Libre" significa que el pin lee flotante y no se le encontró función; algunos pueden estar cableados
a la pantalla.

## Cómo se encontró cada cosa

Todo con el mismo programa de pruebas, sin esquemático:

1. **Huella eléctrica** (`fp`): cada GPIO se lee con pull-up y con pull-down. Los que quedan "altos fijos"
   tienen pull-ups externos (I2C, SD, encoder); el GPIO 13 mostraba una carga hacia tierra (el láser).
2. **I2C**: escaneo por pares entre los pines con pull-up → respondió SCL=48 / SDA=47 con `0x20`, `0x22`, `0x24`.
3. **SD**: se probó cada combinación CS/SCK/MOSI/MISO enviando `CMD0` hasta que la tarjeta respondió.
4. **Micrófono**: se generó reloj I2S en cada par de pines y se buscó en qué pin aparecían datos.
5. **Parlante**: se emitió un tono repartiendo las tres señales I2S al azar entre los pines libres y se
   escuchó con el micrófono ya encontrado; luego se eliminó pin por pin hasta quedar con los tres necesarios.
6. **Botones, colores, LEDs, encoder y láser**: con el asistente del monitor web ("pulsa el botón verde",
   "gira la perilla ahora", "pulsa cuando veas el láser").

## Banco de pruebas

Requisitos en la computadora: Linux, [`uv`](https://docs.astral.sh/uv/) y la placa por USB (`/dev/ttyACM0`).
La placa lleva MicroPython v1.29 (`ESP32_GENERIC_S3`), descargable de
[micropython.org](https://micropython.org/download/ESP32_GENERIC_S3/).

```bash
./cello --subir      # copia device/cello.py y device/main.py a la placa
./cello --monitor    # monitor web en http://127.0.0.1:8765
./cello help         # lista de comandos
./cello all          # autoprueba: I2C, botones, NFC, SD, audio, Wi-Fi, Bluetooth
```

| Archivo | Qué es |
|---|---|
| `device/cello.py` | El programa único de la placa: recibe una línea de comando por USB y responde con texto terminado en `OK` o `ERR` |
| `device/main.py` | Arranca el programa al encender |
| `cello`, `host.py` | Envío de comandos desde la terminal |
| `server.py`, `web.html` | Monitor web: vista en vivo de botones, expansores y GPIO, asistente de calibración, consola, archivos de la SD, micrófono en vivo y reglas |
| `reglas.txt` | Reglas "disparador: comando" (por ejemplo `verde: play Yes.wav`) |

Algunos comandos:

| Comando | Qué hace |
|---|---|
| `map` · `fp` · `gpio <n> [0\|1\|up]` | Mapa de pines, huella eléctrica, manejar un GPIO |
| `btn` · `led <color> <0\|1>` · `laser <0\|1>` · `enc` | Botones, LEDs, láser, encoder |
| `tone 880 300` · `mic` · `echo 3` · `looptest` | Parlante, nivel de micrófono, eco, autoprueba de audio |
| `sd` · `ls` · `play <archivo.wav>` · `rec 4` | Tarjeta SD: probar, listar, reproducir y grabar WAV |
| `nfc info\|read\|dump\|write <texto>\|url <url>\|apdu <hex>\|raw <hex>` | Lector NFC |
| `wifi <red> <clave>` · `stream 1` | Wi-Fi y micrófono en vivo en `http://<ip>:8080/mic.wav` (WAV sin fin, 16 kHz mono) |

## Avisos

- El micrófono y el parlante están en el mismo aparato y no hay cancelación de eco.
- No se deben poner interrupciones en pines desconocidos: un pin ruidoso puede colgar la placa. El monitor
  muestrea por sondeo.
- `wifi <red> <clave>` guarda la clave en texto plano en la flash de la placa (`cello.json`).
- La lectura NFC está implementada pero falta probarla con tarjetas reales.

## Licencia

MIT.

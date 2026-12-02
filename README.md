# Cello — pinout y banco de pruebas (ESP32-S3)

Cello es un dispositivo de comunicación construido sobre una placa de desarrollo **ESP32-S3**
(2 MB de PSRAM integrada, 8 MB de flash): 4 botones de color con sus LEDs, encoder rotatorio,
micrófono I2S, amplificador I2S con parlante, tarjeta SD, lector NFC, puntero láser y una pantalla SPI.

Este repositorio documenta **qué hay en cada pin** y trae el programa con el que se descubrió y se
prueba todo: un único programa MicroPython en la placa que recibe comandos de texto, y un monitor web
local para verlo en vivo.

Encima de eso, Cello es un **teléfono de WhatsApp soberano**: un *meowcaller* local, un relay de
llamadas self-hosted que corre en tu propia computadora, con tu propio número vinculado como
dispositivo, y un agente de voz (**Corazón**) que usa solo modelos que corren en tu infraestructura.
Está pensado para una persona con poca movilidad: cuatro botones, una perilla y voz, sin pantalla.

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

## Interfaz: perilla, botones y voz

Sin pantalla: **la perilla elige, los botones de color hacen, un solo LED marca la opción y todo se anuncia por voz.**

- **Girar la perilla** recorre las opciones una por una (el LED encendido marca la elegida); al pasar de la cuarta,
  cambia de función y la anuncia: *Llamadas*, *Agente*, y páginas de *Frases* (Básico, Necesidades, Salud...).
- **Pulsar un botón de color** hace esa opción: en *Llamadas* anuncia «Llamar a mamá» y un segundo toque confirma;
  en *Frases* dice la frase al instante.
- **Pulsar la perilla** es el **botón IA**: habla con Corazón desde cualquier función.
- En una llamada: verde contesta, rojo cuelga.

Todos los audios (frases, nombres, avisos) se generan con TTS propio y se guardan en la SD de Cello, que los
reproduce sin red. Las frases se cambian con `frases.json`; los contactos de los botones con la página de llamadas.

## Llamadas de WhatsApp: relay local y self-hosted

```
 tu teléfono / WhatsApp ── servidores de WhatsApp ── cello-puente (Rust, en tu computadora)
                                                         │ TCP 127.0.0.1:8186, PCM 16 kHz
                                                     llamada.py ── Wi-Fi ── Cello (mic :8080, parlante :8081)
```

- `puente/`: puente en Rust sobre [whatsapp-rust](https://github.com/jlucaso1/whatsapp-rust) (VoIP nativo).
  Tu número se vincula como dispositivo con un QR; las llamadas no pasan por ningún servicio de terceros
  aparte del propio WhatsApp. Compilar: clona whatsapp-rust (probado en `4ad6d76205c815f65953dfeb5f4bf0c59ce555bc`)
  junto a `puente/` como `../whatsapp-rust` y corre `cargo build --release` (toolchain en `rust-toolchain.toml`);
  copia el binario a `bin/cello-puente`.
- `llamada.py`: une el puente con el micrófono y el parlante de Cello, toca el timbre, maneja botones, perilla y
  LEDs, y sirve la página de control en `http://127.0.0.1:8766` (QR, contactos por botón, marcar, colgar).
- `./llamadas` arranca todo (monitor, servicio de voz, puente); `./llamadas --parar`; `./llamadas --desvincular`
  borra la sesión local de WhatsApp.
- Protocolo puente ↔ voz: una línea JSON por llamada y luego cuadros crudos de 960 muestras (60 ms, PCM16 LE 16 kHz);
  de vuelta `[tipo u8][largo u32 LE][datos]` con `A` audio, `F` vaciar, `H` colgar, `S` contestar.

## Corazón: el agente de voz

Pulsa la perilla y habla. Corazón escucha (LED verde), piensa (el LED amarillo **late como un corazón**) y responde
(azul) por el parlante; sigue escuchando hasta que haya silencio, y el rojo lo corta.

- **Harness propio y mínimo** (en `llamada.py`, sin frameworks): ASR → LLM con herramientas por la API
  `chat/completions` estilo OpenAI → TTS. Probado con Qwen3.6-35B-A3B en llama.cpp y voz Kokoro, todo self-hosted.
- **Herramientas:** buscar contactos, llamar por WhatsApp, leer un chat, enviar un mensaje, y `recordar` datos
  de la persona (gustos, familia, rutinas) en `corazon-memoria.md`, que vuelve a leer en cada conversación.
- **Lo que no se le deja al modelo:** llamar y enviar siempre se anuncian y esperan el botón verde, y solo se aceptan
  números que salieron de una búsqueda de contactos (el modelo no puede inventar un número).
- **Carácter:** cálido, paciente, trata a la persona como un adulto capaz, reconoce cómo se siente antes de resolver,
  y ante dolor o urgencia ofrece de inmediato llamar a la familia.

## Configuración

Copia `cello.env.example` como `cello.env` (no se sube): nombre de la persona, URLs y claves de TTS, ASR y LLM, y
opcionalmente una CLI de WhatsApp para contactos y mensajes. Los contactos de los botones viven en `contactos.json`
(tampoco se sube).

## Programa en la tarjeta SD

`main.py` (en la flash) es solo un cargador: al encender lee el programa desde **`/sd/prog/cello.py`**.
Usa la copia de la flash si no hay tarjeta, si el programa de la SD falla (se reinicia solo con el de la flash),
o si mantienes el **botón rojo** apretado al encender (modo seguro). El resultado del último arranque queda en `prog`.

| En esta computadora | Qué hace |
|---|---|
| `./cello --sd` | escribe `device/cello.py` y `device/apps/*.py` en la SD: en el lector de la computadora si la tarjeta está ahí, o por USB si está en Cello (verifica sha256 y recarga) |
| `./cello --app archivo.py [args]` | sube un programa a `apps/` de la SD y lo ejecuta en Cello |
| `./cello --subir` | copia de respaldo en la flash (`main.py` + `cello.py`) y luego también a la SD |

| En Cello | Qué hace |
|---|---|
| `prog` | de dónde corre el programa (sd/flash), tamaño, sha y cómo fue el último arranque |
| `recargar` | vuelve a leer el programa de la SD sin desconectar el USB |
| `run <app> [args]` | ejecuta `apps/<app>.py` (o cualquier `.py` de la SD) con todo Cello a mano: `c_led`, `c_tone`, `c_play`, `ARGS`... |
| `mkdir`, `mv`, `sha` | carpetas, renombrar y verificar archivos de la SD |

## Avisos

- El micrófono y el parlante están en el mismo aparato y no hay cancelación de eco: durante una llamada el
  micrófono se baja mientras habla la otra persona (conversación por turnos).
- No se deben poner interrupciones en pines desconocidos: un pin ruidoso puede colgar la placa. El monitor
  muestrea por sondeo.
- `wifi <red> <clave>` guarda la clave en texto plano en la flash de la placa (`cello.json`).
- La lectura NFC está implementada pero falta probarla con tarjetas reales.

## Licencia

MIT.

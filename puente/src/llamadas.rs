// Llamadas de voz de Cello.
//
// Al entrar una llamada 1:1 la contesta y conecta su audio con el servicio de
// voz por TCP (VOZ_ADDR). El audio es PCM mono de 16 kHz, 16 bits, little endian.
//
//   puente -> voz : una línea JSON {"call_id","de"} y luego cuadros crudos de
//                   960 muestras (60 ms) con la voz de quien llama.
//   voz -> puente : mensajes [tipo u8][largo u32 LE][datos]
//                   'A' audio para reproducir, 'F' vaciar lo pendiente
//                   (la persona interrumpió), 'H' colgar.

use std::collections::VecDeque;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use log::{error, info, warn};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use wacore::types::call::{CallAction, IncomingCall};
use wacore::voip_control::signaling::CallPhase;
use wacore::types::events::{Event, EventHandler};
use whatsapp_rust::prelude::*;
use whatsapp_rust::voip::{AudioFormat, CallHandle};

const MUESTRAS: usize = 960; // 60 ms a 16 kHz
/// Tope de audio pendiente por reproducir (2 minutos): protege la memoria.
const COLA_MAX: usize = 16_000 * 120;

pub struct Llamadas {
    client: Arc<Client>,
    voz: String,
}

impl Llamadas {
    pub fn new(client: Arc<Client>, voz: String) -> Self {
        Self { client, voz }
    }
}

impl EventHandler for Llamadas {
    fn handle_event(&self, event: Arc<Event>) {
        let Event::IncomingCall(call) = &*event else { return };
        match &call.action {
            CallAction::Offer { call_id, .. } => {
                let (client, call, voz, cid) =
                    (self.client.clone(), call.clone(), self.voz.clone(), call_id.clone());
                tokio::spawn(async move {
                    if let Err(e) = atender(client, *call, voz).await {
                        error!("llamada {cid}: {e}");
                    }
                });
            }
            CallAction::Terminate { call_id, .. } => {
                info!("llamada {call_id}: colgaron");
                let (voz, cid) = (self.voz.clone(), call_id.clone());
                tokio::spawn(async move {
                    if let Ok(Ok(mut s)) = tokio::time::timeout(Duration::from_secs(2), TcpStream::connect(&voz)).await {
                        let cab = serde_json::json!({"colgaron": cid});
                        let _ = s.write_all(format!("{cab}\n").as_bytes()).await;
                    }
                });
            }
            _ => {}
        }
    }
}

async fn atender(client: Arc<Client>, call: IncomingCall, voz: String) -> Result<(), String> {
    let CallAction::Offer { call_id, audio: ofrecido, is_video, .. } = &call.action else {
        return Ok(());
    };
    info!("llamada {call_id} entrante de {}", call.from);
    let voip = client.voip();
    let tasa = AudioFormat::MLOW_16KHZ_60MS.signaling_rate;
    let compatible = ofrecido.is_empty()
        || ofrecido.iter().any(|c| c.enc.eq_ignore_ascii_case("opus") && c.rate == tasa);
    if *is_video || !compatible {
        return Err("ignorada: es videollamada o su audio no es compatible".into());
    }
    // Sin servicio de voz no hay con quién hablar: mejor rechazar que contestar en silencio.
    let mut sock = match tokio::time::timeout(Duration::from_secs(3), TcpStream::connect(&voz)).await {
        Ok(Ok(s)) => s,
        _ => return Err(format!("ignorada: el servicio de voz {voz} no responde")),
    };
    let _ = sock.set_nodelay(true);
    let cabecera = serde_json::json!({"call_id": call_id, "de": call.from.to_string()});
    sock.write_all(format!("{cabecera}\n").as_bytes()).await.map_err(|e| e.to_string())?;
    // Cello: solo se contesta si el servicio lo pide con una 'S' (botón verde). Cualquier otra
    // cosa, o 60 s sin respuesta, deja la llamada sin tocar para que siga timbrando en el teléfono.
    let mut si = [0u8; 1];
    match tokio::time::timeout(Duration::from_secs(60), sock.read_exact(&mut si)).await {
        Ok(Ok(_)) if si[0] == b'S' => {}
        _ => return Err("no contestada desde Cello".into()),
    }

    // "mic" es lo que oye quien llama (la voz del robot); "parlante" es lo que dice.
    let (mic_tx, mic_rx) = async_channel::bounded::<Vec<i16>>(8);
    let (par_tx, par_rx) = async_channel::bounded::<Vec<i16>>(64);
    let handle = Arc::new(
        voip.accept(&call).audio(mic_rx, par_tx).start().await.map_err(|e| format!("accept: {e}"))?,
    );
    info!("llamada {call_id} contestada");
    conversar(handle, sock, mic_tx, par_rx, call_id.clone()).await;
    Ok(())
}

/// Llamada saliente pedida por el servicio de llamadas (orden «llamada» de la bandeja de salida): marca, espera a que
/// contesten y conecta el audio. Si no se logra, se lo avisa al servicio para que nadie se quede esperando.
pub async fn llamar(client: Arc<Client>, voz: String, para: Jid, sesion: String) {
    if let Err(e) = marcar(client, &voz, &para, &sesion).await {
        error!("llamada saliente {sesion}: {e}");
        if let Ok(Ok(mut s)) = tokio::time::timeout(Duration::from_secs(3), TcpStream::connect(&voz)).await {
            let cab = serde_json::json!({"saliente": sesion, "error": e});
            let _ = s.write_all(format!("{cab}\n").as_bytes()).await;
        }
    }
}

async fn marcar(client: Arc<Client>, voz: &str, para: &Jid, sesion: &str) -> Result<(), String> {
    let (mic_tx, mic_rx) = async_channel::bounded::<Vec<i16>>(8);
    let (par_tx, par_rx) = async_channel::bounded::<Vec<i16>>(64);
    let voip = client.voip();
    let handle = Arc::new(
        voip.call(para).audio(mic_rx, par_tx).start().await.map_err(|e| format!("no pude marcar: {e}"))?,
    );
    let call_id = handle.call_id().to_string();
    info!("llamada {call_id} saliente a {para}: timbrando");
    // Espera a que contesten (hasta 50 s).
    let inicio = std::time::Instant::now();
    loop {
        match handle.phase() {
            Some(CallPhase::Active) => break,
            Some(CallPhase::Ended) => return Err("no contestó o rechazó la llamada".into()),
            None if inicio.elapsed() > Duration::from_secs(3) => {
                return Err("no contestó o rechazó la llamada".into());
            }
            _ => {}
        }
        if inicio.elapsed() > Duration::from_secs(50) {
            let _ = handle.terminate().await;
            return Err("no contestó".into());
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    let mut sock = match tokio::time::timeout(Duration::from_secs(3), TcpStream::connect(voz)).await {
        Ok(Ok(s)) => s,
        _ => {
            let _ = handle.terminate().await;
            return Err(format!("el servicio de llamadas {voz} no responde"));
        }
    };
    let _ = sock.set_nodelay(true);
    let cabecera = serde_json::json!({"call_id": call_id, "de": para.to_string(), "saliente": sesion});
    sock.write_all(format!("{cabecera}\n").as_bytes()).await.map_err(|e| e.to_string())?;
    info!("llamada {call_id} contestada");
    conversar(handle, sock, mic_tx, par_rx, call_id).await;
    Ok(())
}

/// Conecta el audio de una llamada ya establecida con el servicio de llamadas, hasta que alguno cuelgue.
async fn conversar(
    handle: Arc<CallHandle>,
    sock: TcpStream,
    mic_tx: async_channel::Sender<Vec<i16>>,
    par_rx: async_channel::Receiver<Vec<i16>>,
    call_id: String,
) {
    let (mut lee, mut escribe) = sock.into_split();
    let cola: Arc<Mutex<VecDeque<i16>>> = Arc::new(Mutex::new(VecDeque::new()));

    // Quien llama -> servicio de voz.
    let subir = tokio::spawn(async move {
        let mut buf = Vec::with_capacity(MUESTRAS * 2);
        while let Ok(cuadro) = par_rx.recv().await {
            buf.clear();
            for m in &cuadro {
                buf.extend_from_slice(&m.to_le_bytes());
            }
            if escribe.write_all(&buf).await.is_err() {
                break;
            }
        }
    });

    // Servicio de voz -> cola de reproducción. Termina con 'H' o al cerrarse el socket.
    let cola_rx = cola.clone();
    let bajar = tokio::spawn(async move {
        let mut cab = [0u8; 5];
        loop {
            if lee.read_exact(&mut cab).await.is_err() {
                return;
            }
            let largo = u32::from_le_bytes([cab[1], cab[2], cab[3], cab[4]]) as usize;
            if largo > 8 * 1024 * 1024 {
                return;
            }
            let mut datos = vec![0u8; largo];
            if lee.read_exact(&mut datos).await.is_err() {
                return;
            }
            match cab[0] {
                b'A' => {
                    let mut c = cola_rx.lock().unwrap_or_else(|p| p.into_inner());
                    if c.len() + largo / 2 <= COLA_MAX {
                        c.extend(datos.chunks_exact(2).map(|b| i16::from_le_bytes([b[0], b[1]])));
                    }
                }
                b'F' => cola_rx.lock().unwrap_or_else(|p| p.into_inner()).clear(),
                b'H' => return,
                _ => {}
            }
        }
    });

    // Reloj de salida: un cuadro cada 60 ms, con silencio cuando no hay nada que decir.
    let cola_tx = cola.clone();
    let reloj = tokio::spawn(async move {
        let mut tic = tokio::time::interval(Duration::from_millis(60));
        tic.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            tic.tick().await;
            let mut cuadro = vec![0i16; MUESTRAS];
            {
                let mut c = cola_tx.lock().unwrap_or_else(|p| p.into_inner());
                for m in cuadro.iter_mut() {
                    match c.pop_front() {
                        Some(v) => *m = v,
                        None => break,
                    }
                }
            }
            if mic_tx.send(cuadro).await.is_err() {
                break;
            }
        }
    });

    tokio::select! {
        _ = handle.wait_ended() => info!("llamada {call_id} terminó"),
        _ = bajar => {
            // Deja salir lo último que quedó en la cola antes de colgar.
            for _ in 0..100 {
                if cola.lock().unwrap_or_else(|p| p.into_inner()).is_empty() { break; }
                tokio::time::sleep(Duration::from_millis(60)).await;
            }
            warn!("llamada {call_id}: cuelga el servicio de voz");
            let _ = handle.terminate().await;
        }
    }
    reloj.abort();
    subir.abort();
}

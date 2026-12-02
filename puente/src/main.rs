// Puente WhatsApp de Cello: relay local y self-hosted de llamadas de voz.
//
// Vincula tu número como dispositivo (QR), y conecta el audio de las llamadas
// 1:1 con el servicio de voz local (llamada.py) por TCP (ver llamadas.rs).
// Con SOLO_LLAMADAS=1 (como lo usa Cello) ignora los mensajes de texto.
// Sin SOLO_LLAMADAS, también pasa cada mensaje a un "cerebro" HTTP (POST /mensaje).
//
// Bandeja de salida: cada DATA_DIR/salida/*.json es un mensaje saliente.
#![recursion_limit = "512"]

mod llamadas;

use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use log::{error, info, warn};
use serde::{Deserialize, Serialize};
use serde_json::json;
use whatsapp_rust::UploadOptions;
use whatsapp_rust::download::MediaType;
use whatsapp_rust::media::{DocumentOptions, ImageOptions, document_message, image_message};
use whatsapp_rust::pair_code::PairCodeOptions;
use whatsapp_rust::prelude::*;

/// Media más grande que esto no se baja (bytes).
const MAX_MEDIA: u64 = 40 * 1024 * 1024;

struct Cfg {
    data: PathBuf,
    cerebro: String,
    /// Mensajes más viejos que esto (cola offline, historial) se ignoran.
    max_edad: i64,
    /// Chat propio del dueño de la cuenta, donde llegan los avisos (AVISO_JID).
    aviso: Option<Jid>,
}

#[derive(Serialize, Default)]
struct Entrante {
    id: String,
    chat: String,
    sender: String,
    sender_alt: Option<String>,
    recipient: Option<String>,
    push_name: String,
    from_me: bool,
    timestamp: i64,
    kind: String,
    text: Option<String>,
    media_path: Option<String>,
    mimetype: Option<String>,
    file_name: Option<String>,
    seconds: Option<u32>,
}

#[derive(Deserialize, Default)]
struct Respuesta {
    #[serde(default)]
    replies: Vec<String>,
    #[serde(default)]
    avisos: Vec<String>,
}

/// Un mensaje de la bandeja de salida.
#[derive(Deserialize)]
struct Orden {
    /// JID de destino; vacío = chat de avisos (AVISO_JID).
    para: Option<String>,
    tipo: String,
    texto: Option<String>,
    ruta: Option<String>,
    caption: Option<String>,
    nombre: Option<String>,
    miniatura: Option<String>,
    paginas: Option<u32>,
    /// Tipo «llamada»: id de la sesión en el servicio de llamadas.
    llamada: Option<String>,
}

fn anotar(path: &Path, v: serde_json::Value) {
    match std::fs::OpenOptions::new().create(true).append(true).open(path) {
        Ok(mut f) => {
            let _ = writeln!(f, "{v}");
        }
        Err(e) => error!("no pude anotar en {}: {e}", path.display()),
    }
}

fn mime_de(ruta: &str) -> &'static str {
    match Path::new(ruta).extension().and_then(|e| e.to_str()).map(str::to_ascii_lowercase).as_deref() {
        Some("pdf") => "application/pdf",
        Some("jpg" | "jpeg") => "image/jpeg",
        Some("png") => "image/png",
        Some("txt") => "text/plain",
        _ => "application/octet-stream",
    }
}

async fn enviar_orden(client: &Arc<Client>, aviso: Option<&Jid>, p: &Path) -> Result<String, String> {
    let orden: Orden = serde_json::from_str(
        &tokio::fs::read_to_string(p).await.map_err(|e| e.to_string())?,
    )
    .map_err(|e| format!("json: {e}"))?;
    let destino: Jid = match orden.para.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        Some(j) => j.parse().map_err(|e| format!("para inválido: {e:?}"))?,
        None => aviso.cloned().ok_or("sin «para» y sin AVISO_JID")?,
    };
    if orden.tipo == "llamada" {
        // Llamada saliente pedida por el servicio de llamadas: se marca aparte y la orden queda como enviada.
        let voz = std::env::var("VOZ_ADDR").ok().filter(|v| !v.trim().is_empty()).ok_or("sin VOZ_ADDR")?;
        let sesion = orden.llamada.ok_or("falta el id de la llamada")?;
        tokio::spawn(llamadas::llamar(client.clone(), voz.trim().to_string(), destino, sesion.clone()));
        return Ok(format!("llamada {sesion}"));
    }
    let msg = match orden.tipo.as_str() {
        "texto" => wa::Message::text(orden.texto.ok_or("falta texto")?),
        "documento" | "imagen" => {
            let ruta = orden.ruta.ok_or("falta ruta")?;
            let bytes = tokio::fs::read(&ruta).await.map_err(|e| format!("{ruta}: {e}"))?;
            if bytes.len() as u64 > MAX_MEDIA {
                return Err(format!("{ruta}: muy grande"));
            }
            let mime = mime_de(&ruta);
            if orden.tipo == "imagen" {
                let up = client
                    .upload(bytes, MediaType::Image, UploadOptions::default())
                    .await
                    .map_err(|e| format!("upload: {e}"))?;
                let mut o = ImageOptions::default().with_mimetype(mime);
                if let Some(c) = orden.caption {
                    o = o.with_caption(c);
                }
                image_message(up, o)
            } else {
                let nombre = orden.nombre.unwrap_or_else(|| {
                    Path::new(&ruta)
                        .file_name()
                        .map(|n| n.to_string_lossy().into_owned())
                        .unwrap_or_else(|| "archivo".into())
                });
                let up = client
                    .upload(bytes, MediaType::Document, UploadOptions::default())
                    .await
                    .map_err(|e| format!("upload: {e}"))?;
                let mut o = DocumentOptions::default()
                    .with_mimetype(mime)
                    .with_file_name(nombre.clone())
                    .with_title(nombre);
                if let Some(c) = orden.caption {
                    o = o.with_caption(c);
                }
                if let Some(n) = orden.paginas {
                    o = o.with_page_count(n);
                }
                if let Some(m) = orden.miniatura
                    && let Ok(b) = tokio::fs::read(&m).await
                {
                    o = o.with_jpeg_thumbnail(b);
                }
                document_message(up, o)
            }
        }
        otro => return Err(format!("tipo desconocido: {otro}")),
    };
    let r = client.send_message(destino, msg).await.map_err(|e| e.to_string())?;
    Ok(r.message_id.to_string())
}

fn ahora() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn escribir(path: &Path, contenido: &str) {
    if let Err(e) = std::fs::write(path, contenido) {
        error!("no pude escribir {}: {e}", path.display());
    }
}

fn ext_de(mime: Option<&str>, defecto: &str) -> String {
    let m = mime.unwrap_or("").split(';').next().unwrap_or("").trim();
    match m {
        "image/jpeg" => "jpg",
        "image/png" => "png",
        "image/webp" => "webp",
        "image/gif" => "gif",
        "audio/ogg" => "ogg",
        "audio/mpeg" => "mp3",
        "audio/mp4" | "audio/aac" => "m4a",
        "video/mp4" => "mp4",
        "application/pdf" => "pdf",
        "text/plain" => "txt",
        _ => defecto,
    }
    .to_string()
}

#[tokio::main]
async fn main() {
    env_logger::Builder::from_env(env_logger::Env::default().default_filter_or("info")).init();

    let data = PathBuf::from(std::env::var("DATA_DIR").unwrap_or_else(|_| "data".into()));
    std::fs::create_dir_all(data.join("media")).expect("no pude crear DATA_DIR/media");
    let cfg = Arc::new(Cfg {
        cerebro: std::env::var("CEREBRO_URL")
            .unwrap_or_else(|_| "http://127.0.0.1:8795/mensaje".into()),
        max_edad: std::env::var("MAX_EDAD_SEG")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(600),
        data: data.clone(),
        aviso: std::env::var("AVISO_JID").ok().and_then(|j| j.trim().parse().ok()),
    });

    let store = SqliteStore::open(data.join("whatsapp.db").to_string_lossy().as_ref())
        .await
        .expect("no pude abrir whatsapp.db");

    let d_qr = data.clone();
    let d_pc = data.clone();
    let d_ok = data.clone();
    let d_out = data.clone();
    let c_msg = cfg.clone();

    let mut builder = Bot::builder()
        .with_backend(store)
        .on_qr_code(move |code, timeout| {
            let d = d_qr.clone();
            async move {
                let vence = ahora() + timeout.as_secs() as i64;
                escribir(&d.join("qr.txt"), &format!("{code}\n{vence}\n"));
                escribir(&d.join("estado.txt"), "esperando-qr\n");
                info!("QR nuevo (vale {} s) -> qr.txt", timeout.as_secs());
            }
        })
        .on_pair_code(move |code, timeout| {
            let d = d_pc.clone();
            async move {
                escribir(&d.join("pair-code.txt"), &format!("{code}\n{}\n", ahora() + timeout.as_secs() as i64));
                info!("Código de vinculación: {code} (vale {} s)", timeout.as_secs());
            }
        })
        .on_connected(move |_client| {
            let d = d_ok.clone();
            async move {
                let _ = std::fs::remove_file(d.join("qr.txt"));
                let _ = std::fs::remove_file(d.join("pair-code.txt"));
                escribir(&d.join("estado.txt"), "conectado\n");
                info!("✅ conectado a WhatsApp");
            }
        })
        .on_logged_out(move |_info| {
            let d = d_out.clone();
            async move {
                escribir(&d.join("estado.txt"), "desvinculado\n");
                error!("❌ sesión cerrada desde el teléfono");
            }
        })
        .on_message(move |ctx| {
            let cfg = c_msg.clone();
            async move {
                // Cada mensaje en su propia tarea: el cerebro puede tardar
                // (transcripción, visión) y agrupa ráfagas del mismo chat.
                tokio::spawn(async move { manejar(ctx, cfg).await });
            }
        });

    if let Ok(phone) = std::env::var("PAIR_PHONE")
        && !phone.trim().is_empty()
    {
        builder = builder.with_pair_code(PairCodeOptions {
            phone_number: phone.trim().to_string(),
            ..Default::default()
        });
    }

    let bot = builder.build().await.expect("no pude construir el bot");

    // Llamadas de voz: solo si hay un servicio de voz configurado.
    let _llamadas = std::env::var("VOZ_ADDR").ok().filter(|v| !v.trim().is_empty()).map(|voz| {
        info!("llamadas activas -> servicio de voz en {voz}");
        bot.client()
            .subscribe_handler(Arc::new(llamadas::Llamadas::new(bot.client(), voz.trim().to_string())))
    });

    // La web de vinculación deja el número en pedir-codigo.txt cuando el usuario la
    // abre en el mismo teléfono (no puede escanear su propia pantalla).
    let client = bot.client();
    let d_pedir = data.clone();
    tokio::spawn(async move {
        loop {
            tokio::time::sleep(Duration::from_secs(2)).await;
            let f = d_pedir.join("pedir-codigo.txt");
            let Ok(tel) = tokio::fs::read_to_string(&f).await else {
                continue;
            };
            let _ = tokio::fs::remove_file(&f).await;
            let _ = tokio::fs::remove_file(d_pedir.join("pair-error.txt")).await;
            let tel: String = tel.chars().filter(|c| c.is_ascii_digit()).collect();
            if tel.len() < 8 {
                continue;
            }
            info!("pidiendo código de vinculación desde la web");
            match client
                .pair_with_code(PairCodeOptions {
                    phone_number: tel,
                    ..Default::default()
                })
                .await
            {
                Ok(code) => {
                    escribir(&d_pedir.join("pair-code.txt"), &format!("{code}\n{}\n", ahora() + 180));
                }
                Err(e) => {
                    escribir(&d_pedir.join("pair-error.txt"), &format!("{e}\n"));
                    error!("no salió el código: {e}");
                }
            }
        }
    });

    // Bandeja de salida (ver arriba).
    std::fs::create_dir_all(data.join("salida")).expect("no pude crear DATA_DIR/salida");
    let (c_tx, d_tx, aviso_tx) = (bot.client(), data.clone(), cfg.aviso.clone());
    tokio::spawn(async move {
        loop {
            tokio::time::sleep(Duration::from_secs(1)).await;
            let Ok(mut dir) = tokio::fs::read_dir(d_tx.join("salida")).await else { continue };
            let mut archivos = vec![];
            while let Ok(Some(e)) = dir.next_entry().await {
                let p = e.path();
                if p.extension().is_some_and(|x| x == "json") {
                    archivos.push(p);
                }
            }
            archivos.sort();
            for p in archivos {
                let nombre = p.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
                let res = enviar_orden(&c_tx, aviso_tx.as_ref(), &p).await;
                let _ = tokio::fs::remove_file(&p).await;
                let (ok, detalle) = match res {
                    Ok(id) => (true, id),
                    Err(e) => (false, e),
                };
                if ok {
                    info!("salida {nombre} enviada");
                } else {
                    error!("salida {nombre} falló: {detalle}");
                }
                anotar(&d_tx.join("enviados.jsonl"), json!({
                    "ts": ahora(), "archivo": nombre, "ok": ok, "detalle": detalle,
                }));
            }
        }
    });

    let mut handle = bot.spawn();
    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        .expect("SIGTERM");
    tokio::select! {
        _ = &mut handle => {}
        _ = tokio::signal::ctrl_c() => { info!("Ctrl+C: cerrando"); let _ = handle.shutdown().await; }
        _ = term.recv() => { info!("SIGTERM: cerrando"); let _ = handle.shutdown().await; }
    }
}

async fn bajar(
    ctx: &MessageContext,
    cfg: &Cfg,
    m: &dyn whatsapp_rust::download::Downloadable,
    largo: Option<u64>,
    ext: &str,
) -> Option<String> {
    if largo.unwrap_or(0) > MAX_MEDIA {
        warn!("media de {} bytes: muy grande, no la bajo", largo.unwrap_or(0));
        return None;
    }
    match ctx.client.download(m, Default::default()).await {
        Ok(bytes) => {
            let nombre = format!("{}.{}", ctx.info.id, ext)
                .replace(['/', '\\'], "_");
            let path = cfg.data.join("media").join(nombre);
            match tokio::fs::write(&path, &bytes).await {
                Ok(()) => Some(path.to_string_lossy().into_owned()),
                Err(e) => {
                    error!("no pude guardar media: {e}");
                    None
                }
            }
        }
        Err(e) => {
            error!("falló la descarga de media: {e}");
            None
        }
    }
}

async fn manejar(ctx: MessageContext, cfg: Arc<Cfg>) {
    // Cello: este puente es solo para llamadas; no lee, descarga ni reenvía mensajes.
    if std::env::var("SOLO_LLAMADAS").is_ok() {
        return;
    }
    let src = &ctx.info.source;
    // Solo chats 1:1: nada de grupos, estados, listas ni canales.
    if src.is_group
        || matches!(src.chat.server, Server::Group | Server::Broadcast | Server::Newsletter)
    {
        return;
    }
    let ts = ctx.info.timestamp.timestamp();
    if ahora() - ts > cfg.max_edad {
        info!("ignoro mensaje viejo ({} s)", ahora() - ts);
        return;
    }

    let msg = &ctx.message;
    let base = msg.get_base_message();
    let mut e = Entrante {
        id: ctx.info.id.to_string(),
        chat: src.chat.to_string(),
        sender: src.sender.to_string(),
        sender_alt: src.sender_alt.as_ref().map(|j| j.to_string()),
        recipient: src.recipient.as_ref().map(|j| j.to_string()),
        push_name: ctx.info.push_name.to_string(),
        from_me: src.is_from_me,
        timestamp: ts,
        kind: "otro".into(),
        ..Default::default()
    };

    if let Some(t) = msg.text_content() {
        e.kind = "texto".into();
        e.text = Some(t.to_string());
    } else if let Some(m) = base.image_message.as_option() {
        e.kind = "imagen".into();
        e.text = m.caption.clone();
        e.mimetype = m.mimetype.clone();
        let ext = ext_de(m.mimetype.as_deref(), "jpg");
        e.media_path = bajar(&ctx, &cfg, m, m.file_length, &ext).await;
    } else if let Some(m) = base.audio_message.as_option() {
        e.kind = "audio".into();
        e.mimetype = m.mimetype.clone();
        e.seconds = m.seconds;
        let ext = ext_de(m.mimetype.as_deref(), "ogg");
        e.media_path = bajar(&ctx, &cfg, m, m.file_length, &ext).await;
    } else if let Some(m) = base.video_message.as_option() {
        e.kind = "video".into();
        e.text = m.caption.clone();
        e.mimetype = m.mimetype.clone();
        e.seconds = m.seconds;
        let ext = ext_de(m.mimetype.as_deref(), "mp4");
        e.media_path = bajar(&ctx, &cfg, m, m.file_length, &ext).await;
    } else if let Some(m) = base.sticker_message.as_option() {
        e.kind = "sticker".into();
        e.mimetype = m.mimetype.clone();
        e.media_path = bajar(&ctx, &cfg, m, m.file_length, "webp").await;
    } else if let Some(m) = base.document_message.as_option() {
        e.kind = "documento".into();
        e.text = m.caption.clone();
        e.mimetype = m.mimetype.clone();
        e.file_name = m.file_name.clone();
        let ext = ext_de(m.mimetype.as_deref(), "bin");
        e.media_path = bajar(&ctx, &cfg, m, m.file_length, &ext).await;
    } else {
        // Reacciones, recibos, ediciones, encuestas…: no se contestan.
        return;
    }

    let chat = src.chat.clone();
    if !e.from_me {
        let _ = ctx.client.chatstate().send_composing(&chat).await;
    }

    let url = cfg.cerebro.clone();
    let cuerpo = match serde_json::to_string(&e) {
        Ok(c) => c,
        Err(err) => {
            error!("json: {err}");
            return;
        }
    };
    let resp = tokio::task::spawn_blocking(move || -> Result<Respuesta, String> {
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .timeout_global(Some(Duration::from_secs(300)))
            .build()
            .into();
        let mut r = agent
            .post(&url)
            .header("content-type", "application/json")
            .send(cuerpo)
            .map_err(|e| e.to_string())?;
        let texto = r.body_mut().read_to_string().map_err(|e| e.to_string())?;
        serde_json::from_str(&texto).map_err(|e| e.to_string())
    })
    .await;

    let respuesta = match resp {
        Ok(Ok(r)) => r,
        Ok(Err(err)) => {
            error!("el cerebro no respondió: {err}");
            Respuesta::default()
        }
        Err(err) => {
            error!("tarea del cerebro: {err}");
            Respuesta::default()
        }
    };

    for texto in respuesta.replies {
        if texto.trim().is_empty() {
            continue;
        }
        if let Err(err) = ctx.reply(texto).await {
            error!("no pude enviar la respuesta: {err}");
        }
    }
    if !e.from_me {
        let _ = ctx.client.chatstate().send_paused(&chat).await;
    }
    if let Some(jid) = &cfg.aviso {
        for texto in respuesta.avisos {
            if let Err(err) = ctx.client.send_message(jid.clone(), wa::Message::text(texto)).await {
                error!("no pude mandar el aviso: {err}");
            }
        }
    }
}

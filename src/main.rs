use clap::Parser;
use serde::{Deserialize, Serialize};
use std::error::Error;
use std::fs::OpenOptions;
use std::io::{BufWriter, Write};
use std::path::PathBuf;
use url::Url;

type Message = serde_json::Value;

#[derive(Parser, Debug)]
#[command(about = "AIS data logger that streams from aisstream.io")]
struct Args {
    /// Path to the JSONL output file (one JSON object per line)
    #[arg(long)]
    output_jsonl: PathBuf,

    /// Bounding box to filter to, as "lon_min,lat_min,lon_max,lat_max".
    /// Defaults to covering the entire world.
    #[arg(long, default_value = "-180,-90,180,90")]
    bounding_box: BoundingBox,
}

#[derive(Debug, Clone)]
struct BoundingBox {
    lon_min: f64,
    lat_min: f64,
    lon_max: f64,
    lat_max: f64,
}

impl std::str::FromStr for BoundingBox {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        let parts: Vec<&str> = s.split(',').map(str::trim).collect();
        let [lon_min, lat_min, lon_max, lat_max] = parts.as_slice() else {
            return Err(format!(
                "expected 4 comma-separated values (lon_min,lat_min,lon_max,lat_max), got {s:?}"
            ));
        };
        Ok(BoundingBox {
            lon_min: lon_min.parse().map_err(|e| format!("invalid lon_min: {e}"))?,
            lat_min: lat_min.parse().map_err(|e| format!("invalid lat_min: {e}"))?,
            lon_max: lon_max.parse().map_err(|e| format!("invalid lon_max: {e}"))?,
            lat_max: lat_max.parse().map_err(|e| format!("invalid lat_max: {e}"))?,
        })
    }
}

impl BoundingBox {
    fn to_aisstream_bounding_boxes(&self) -> serde_json::Value {
        // aisstream.io expects each corner as [lat, lon].
        serde_json::json!([[
            [self.lat_min, self.lon_min],
            [self.lat_max, self.lon_max]
        ]])
    }
}

fn main() -> Result<(), Box<dyn Error>> {
    dotenvy::dotenv().ok();
    let args = Args::parse();

    let output_file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&args.output_jsonl)?;
    let mut writer = BufWriter::new(output_file);

    // Aisstream
    let aisstream_api_url: Url = Url::parse("wss://stream.aisstream.io/v0/stream")?;
    let aisstream_api_key: String = std::env::var("AISSTREAM_API_KEY")?;

    // WebSocket
    println!("Connecting `{aisstream_api_url}`");
    let (mut socket, _) = tungstenite::connect(aisstream_api_url)?;

    // Authentication
    println!("Authenticating...");
    socket.send(tungstenite::Message::Text(
        serde_json::json!({
            "APIKey": aisstream_api_key,
            "BoundingBoxes": args.bounding_box.to_aisstream_bounding_boxes()
        })
        .to_string(),
    ))?;
    let message = match socket.read()? {
        tungstenite::Message::Binary(message) => {
            match serde_json::from_slice::<AuthMessage>(&message)? {
                AuthMessage::AuthError(message) => {
                    return Err(format!("Authentication error: {message:?}").into());
                }
                AuthMessage::Message(message) => Some(message),
            }
        }
        _ => None,
    };
    println!("Successfully authenticated");
    if let Some(message) = message {
        write_message(&mut writer, &message)?;
    }

    // Loop
    loop {
        let message = match socket.read()? {
            tungstenite::Message::Binary(message) => serde_json::from_slice::<Message>(&message)?,
            tungstenite::Message::Close(message) => {
                return Err(format!("Connection closed: {message:?}").into());
            }
            _ => continue,
        };
        write_message(&mut writer, &message)?;
    }
}

fn write_message(writer: &mut impl Write, message: &Message) -> Result<(), Box<dyn Error>> {
    println!("Message: {message}");
    writeln!(writer, "{message}")?;
    writer.flush()?;
    Ok(())
}

#[derive(Serialize, Deserialize, Clone, Debug)]
#[serde(untagged)]
pub enum AuthMessage {
    AuthError(AuthError),
    Message(Message),
}

#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct AuthError {
    pub error: String,
}

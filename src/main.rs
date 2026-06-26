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
    // TODO: Add argument to override the bounding box.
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
             // Order: lon, lat.
            // "BoundingBoxes": [[[-180, -90], [180, 90]]] // Order: lon, lat
            "BoundingBoxes": [[[48, 22], [65, 30]]]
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

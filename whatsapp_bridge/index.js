/**
 * whatsapp_bridge/index.js
 * ------------------------
 * Connects to WhatsApp via QR scan (Baileys) and forwards incoming
 * 1-on-1 messages & location pins to FastAPI /webhook/chat.
 */

const {
  default: makeWASocket,
  useMultiFileAuthState,
  DisconnectReason,
  fetchLatestBaileysVersion,
} = require("@whiskeysockets/baileys");
const qrcode = require("qrcode-terminal");
const pino = require("pino");

const API_URL = process.env.API_URL || "http://127.0.0.1:8001/webhook/chat";

async function startBridge() {
  const { state, saveCreds } = await useMultiFileAuthState("./auth_info");
  const { version } = await fetchLatestBaileysVersion();

  const sock = makeWASocket({
    version,
    auth: state,
    logger: pino({ level: "silent" }),
    printQRInTerminal: false,
  });

  sock.ev.on("creds.update", saveCreds);

  sock.ev.on("connection.update", (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      console.log("\n📱 Scan this QR code in WhatsApp -> Linked Devices -> Link a Device:\n");
      qrcode.generate(qr, { small: true });
    }

    if (connection === "open") {
      console.log("\n✅ WhatsApp Bridge Connected! Bot is ready for messages.\n");
    } else if (connection === "close") {
      const code = lastDisconnect?.error?.output?.statusCode;
      const shouldReconnect = code !== DisconnectReason.loggedOut;
      console.log(`⚠️ Connection closed (code=${code}). Reconnecting=${shouldReconnect}`);
      if (shouldReconnect) {
        setTimeout(startBridge, 3000);
      }
    }
  });

  sock.ev.on("messages.upsert", async ({ messages, type }) => {
    if (type !== "notify") return;

    for (const msg of messages) {
      if (!msg.message || msg.key.fromMe) continue;

      const jid = msg.key.remoteJid;
      if (!jid || jid.endsWith("@g.us") || jid === "status@broadcast") continue;

      const phone = "+" + jid.split("@")[0].split(":")[0];
      const text =
        msg.message.conversation ||
        msg.message.extendedTextMessage?.text ||
        "";
      const loc = msg.message.locationMessage;
      const latitude = loc ? loc.degreesLatitude : null;
      const longitude = loc ? loc.degreesLongitude : null;

      if (!text.trim() && latitude === null) continue;

      console.log(`📩 Incoming from ${phone}: ${text || `[Location ${latitude}, ${longitude}]`}`);

      try {
        const res = await fetch(API_URL, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            phone,
            body: text,
            latitude,
            longitude,
          }),
        });

        const data = await res.json();
        const replies = data.replies || [];

        for (const reply of replies) {
          await sock.sendMessage(jid, { text: reply });
        }
      } catch (err) {
        console.error("❌ Error forwarding to FastAPI:", err.message);
      }
    }
  });
}

startBridge().catch((err) => {
  console.error("Fatal bridge error:", err);
  process.exit(1);
});

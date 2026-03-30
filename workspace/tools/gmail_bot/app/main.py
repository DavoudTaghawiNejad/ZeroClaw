
import os
import json
import time
import asyncio
from typing import Optional

from flask import Flask, request, redirect, session
from flask_session import Session
from dotenv import load_dotenv
from googleapiclient.discovery import build
from google_auth_oauthlib.flow import Flow
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from werkzeug.middleware.proxy_fix import ProxyFix

import discord

# ----------------------------
# Config
# ----------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
print(BASE_DIR)
load_dotenv(BASE_DIR + '/.env')
DATA_DIR = os.path.join(BASE_DIR, "..", "data")
os.makedirs(DATA_DIR, exist_ok=True)

CLIENT_SECRETS_FILE = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRETS", os.path.join(DATA_DIR, "client_secret.json"))
TOKEN_FILE = os.path.join(DATA_DIR, "gmail_token.json")

DISCORD_BOT_TOKEN = os.environ["DISCORD_BOT_TOKEN"]
DISCORD_CHANNEL_NAME = os.environ.get("DISCORD_CHANNEL_NAME", "larissa")  # #larissa

LLM_API_KEY = os.environ.get("LLM_API_KEY")  # set later

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/gmail.modify"]

POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS", "60"))

# ----------------------------
# Flask OAuth server
# ----------------------------
app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-change-me")

# server-side session storage
app.config["SESSION_TYPE"] = "filesystem"
app.config["SESSION_FILE_DIR"] = os.path.join(DATA_DIR, "flask_session")
app.config["SESSION_PERMANENT"] = False
Session(app)

def load_credentials() -> Optional[Credentials]:
    if not os.path.exists(TOKEN_FILE):
        return None
    return Credentials.from_authorized_user_file(TOKEN_FILE, GMAIL_SCOPES)

def save_credentials(creds: Credentials):
    with open(TOKEN_FILE, "w") as f:
        f.write(creds.to_json())

def get_gmail_service():
    creds = load_credentials()
    if not creds:
        return None
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        save_credentials(creds)
    return build("gmail", "v1", credentials=creds)

@app.get("/oauth/start")
def oauth_start():
    # OAuth flow uses client secrets JSON
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE,
        scopes=GMAIL_SCOPES,
        redirect_uri=os.environ.get("GOOGLE_OAUTH_REDIRECT_URI"),
    )
    auth_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    session["pkce_code_verifier"] = flow.code_verifier
    session["oauth_state"] = state
    return redirect(auth_url)

@app.get("/oauth/callback")
def oauth_callback():
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE,
        scopes=GMAIL_SCOPES,
        state=session.get("oauth_state"),
        redirect_uri=os.environ.get("GOOGLE_OAUTH_REDIRECT_URI"),
    )

    flow.code_verifier = session.get("pkce_code_verifier")
    authorization_response = request.url
    flow.fetch_token(authorization_response=authorization_response)

    creds = flow.credentials
    save_credentials(creds)
    return "Gmail OAuth complete. You can close this page."

# ----------------------------
# Discord + polling
# ----------------------------
class GmailDiscordBridge:
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = False
        self.client = discord.Client(intents=intents)
        self.channel = None

    async def post_to_channel(self, text: str):
        if not self.channel:
            return
        await self.channel.send(text)

    async def ensure_channel(self):
        await self.client.wait_until_ready()
        # find by name
        for ch in self.client.get_all_channels():
            if getattr(ch, "name", None) == DISCORD_CHANNEL_NAME:
                self.channel = ch
                return
        raise RuntimeError(f"Could not find Discord channel #{DISCORD_CHANNEL_NAME} for the bot.")

    async def summarize(self, snippet: str, body: str) -> str:
        # TODO: LLM call (API) goes here later
        # For now, return a placeholder so the pipeline works.
        return f"New email: {snippet.strip()[:200]}"

    async def poll_loop(self):
        while True:
            try:
                svc = get_gmail_service()
                if not svc:
                    await self.post_to_channel("Gmail not authorized yet. Visit /oauth/start")
                    await asyncio.sleep(POLL_INTERVAL_SECONDS)
                    continue

                query = f"is:unread"
                resp = svc.users().messages().list(userId="me", q=query, maxResults=5).execute()
                msgs = resp.get("messages", []) if resp else []

                for m in msgs:
                    msg = svc.users().messages().get(userId="me", id=m["id"], format="full").execute()
                    payload = msg.get("payload", {})
                    headers = payload.get("headers", [])
                    hdr_map = {h["name"].lower(): h["value"] for h in headers if "name" in h and "value" in h}

                    snippet = msg.get("snippet", "") or ""
                    subject = hdr_map.get("subject", "(no subject)")
                    from_ = hdr_map.get("from", "(unknown sender)")

                    # Extract body (very simplified: look for text/plain)
                    body_text = ""
                    parts = payload.get("parts", []) or []
                    # walk parts shallowly
                    for p in parts:
                        if p.get("mimeType") == "text/plain" and "body" in p and p["body"].get("data"):
                            import base64
                            body_text = base64.urlsafe_b64decode(p["body"]["data"]).decode("utf-8", errors="ignore")
                            break

                    summary = await self.summarize(snippet, body_text)
                    await self.post_to_channel(f"📩 **{subject}**\nFrom: {from_}\n{summary}")
                    svc.users().messages().modify(
                        userId="me",
                        id=m["id"],
                        body={"removeLabelIds": ["UNREAD"]}
                    ).execute()

            except Exception as e:
                await self.post_to_channel(f"Polling error: {e}")
            await asyncio.sleep(POLL_INTERVAL_SECONDS)

    async def run(self):
        @self.client.event
        async def on_ready():
            await self.ensure_channel()
            self.client.loop.create_task(self.poll_loop())

        await self.client.start(DISCORD_BOT_TOKEN)

def main():
    # Run Flask OAuth server + Discord poller in same process
    # We'll run Flask in a thread, Discord in asyncio.
    from threading import Thread

    def run_flask():
        host = "0.0.0.0"
        port = int(os.environ.get("PORT", "8080"))
        app.run(host=host, port=port)

    t = Thread(target=run_flask, daemon=True)
    t.start()

    bridge = GmailDiscordBridge()
    asyncio.run(bridge.run())

if __name__ == "__main__":
    main()

import os
import ssl
import imaplib
import email
from email.header import decode_header
import json
import urllib.request


def decode_mime_words(value: str) -> str:
    if not value:
        return ""
    try:
        parts = decode_header(value)
    except Exception:
        return str(value)

    out = ""
    for p, enc in parts:
        if isinstance(p, bytes):
            out += p.decode(enc or "utf-8", errors="replace")
        else:
            out += str(p)
    return out


def get_plaintext_snippet(msg: email.message.Message, max_len: int = 200) -> str:
    snippet = ""
    try:
        if msg.is_multipart():
            for part in msg.walk():
                ctype = part.get_content_type()
                disp = str(part.get('Content-Disposition', ''))
                if ctype == 'text/plain' and 'attachment' not in disp:
                    payload = part.get_payload(decode=True)
                    if payload is None:
                        continue
                    charset = part.get_content_charset() or 'utf-8'
                    snippet = payload.decode(charset, errors='replace')
                    break
        else:
            if msg.get_content_type() == 'text/plain':
                payload = msg.get_payload(decode=True)
                if payload is not None:
                    charset = msg.get_content_charset() or 'utf-8'
                    snippet = payload.decode(charset, errors='replace')
    except Exception:
        snippet = ""

    snippet = (snippet or "").strip().replace("\r", " ").replace("\n", " ")
    if len(snippet) > max_len:
        snippet = snippet[:max_len] + "..."
    return snippet


def main():
    gmail_username = os.getenv('GMAIL_USERNAME')
    gmail_password = os.getenv('GMAIL_PASSWORD')
    if not gmail_username or not gmail_password:
        print('Missing GMAIL_USERNAME or GMAIL_PASSWORD')
        return

    imap_host = os.getenv('GMAIL_IMAP_HOST', 'imap.gmail.com')
    imap_port = int(os.getenv('GMAIL_IMAP_PORT', '993'))

    state_file = os.path.join(os.path.dirname(__file__), 'larissa_last_uid.txt')
    try:
        with open(state_file, 'r', encoding='utf-8') as f:
            last_uid = int((f.read() or '').strip() or '0')
    except Exception:
        last_uid = 0

    context = ssl.create_default_context()

    M = imaplib.IMAP4_SSL(imap_host, imap_port, ssl_context=context)
    M.login(gmail_username, gmail_password)
    M.select('INBOX')

    status, data = M.search(None, '(UNSEEN)')
    if status != 'OK':
        print('IMAP search failed')
        M.logout()
        return

    uids = []
    if data and data[0]:
        try:
            uids = [int(x) for x in data[0].split()]
        except Exception:
            uids = []

    if not uids:
        print('No new unread emails')
        M.logout()
        return

    newest_uid = max(uids)
    sent_any = False

    uids.sort(reverse=True)
    for uid in uids:
        if uid <= last_uid:
            continue

        status, msg_data = M.fetch(str(uid), '(RFC822)')
        if status != 'OK' or not msg_data:
            continue

        raw = msg_data[0][1]
        if raw is None:
            continue

        msg = email.message_from_bytes(raw)
        subject = decode_mime_words(msg.get('Subject'))
        from_ = decode_mime_words(msg.get('From'))
        snippet = get_plaintext_snippet(msg)

        text = f"Larissa: New email (UID {uid})\nFrom: {from_}\nSubject: {subject}".strip()
        if snippet:
            text += f"\nSnippet: {snippet}"

        send_discord_message(text)
        sent_any = True

        # Mark as seen so we don't notify repeatedly
        try:
            M.store(str(uid), '+FLAGS', '\\Seen')
        except Exception:
            pass

    # Update state
    try:
        with open(state_file, 'w', encoding='utf-8') as f:
            f.write(str(newest_uid if sent_any else last_uid))
    except Exception as e:
        print('Failed to update state:', e)

    M.logout()
    print('Done')


if __name__ == '__main__':
    main()

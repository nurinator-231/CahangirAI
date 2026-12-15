# Google Calendar + Gmail (read-only)

Cahangir reads your **primary Google Calendar** and your **Gmail inbox**. It never writes to Google, never
sends or deletes mail. Calendar events are mirrored into Cahangir (source `google_calendar`). A mail that
mentions an exam, a deadline or a meeting with a date becomes a **Sources** item you confirm or reject in the
launcher; nothing from Gmail is added automatically. Links in mail are not opened, attachments are not read,
instructions in mail are never followed.

You use **your own** Google Cloud project and OAuth client. No billing, no card, nothing is paid.
Google renames console pages from time to time; the names below are as of December 2026.

## 1. Google Cloud project
1. Google Cloud Console → project picker → **New project** → name `Cahangir` → **Create**. Select it.
2. **APIs & Services → Library**: enable **Google Calendar API** and **Gmail API**.

## 2. Consent screen (Google Auth Platform)
1. **Branding**: app name `Cahangir`, your e-mail as support and developer contact. No logo needed.
2. **Audience**: user type **External**. Add your own Google address under **Test users**.
3. **Data Access**: add the scopes `.../auth/calendar.readonly` and `.../auth/gmail.readonly`.
4. Important: while the app is in **Testing**, Google expires the sign-in after **7 days**. For a sign-in that
   lasts, press **Publish app** on **Audience**. The app stays *unverified*: when you sign in, Google warns
   "Google hasn't verified this app" → **Advanced** → **Go to Cahangir (unsafe)**. That warning is expected for
   a personal app that only you use; nobody else can use it without your client secret.

## 3. OAuth client
**Clients → Create client** → type **Desktop app** → name `Cahangir server` → **Create**.
Copy the **Client ID** and **Client secret** (or download the JSON). Treat the secret like a password:
never commit it, never paste it into chats.

## 4. Server configuration
On the server (as root), add to `/etc/cahangir/cahangir.env` (mode 600):

```
CAHANGIR_GOOGLE_CLIENT_ID=<client id>
CAHANGIR_GOOGLE_CLIENT_SECRET=<client secret>
CAHANGIR_INTEGRATION_KEY=<Fernet key>
```

Make the Fernet key once, on the server:

```
/opt/cahangir-backend/venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

If this key is lost, the stored Google sign-in cannot be decrypted: just run `connect` again.
Restart the backend so it reads the new variables.

Optional: `CAHANGIR_GOOGLE_SYNC_MINUTES` (default 15, minimum 5), `CAHANGIR_GOOGLE_CONNECT_PORT` (default 8765).

## 5. Connect
From the PC, open SSH with a tunnel (the `-L` part carries the browser's return address to the server):

```
ssh -L 8765:127.0.0.1:8765 user@<server>
```

In that same SSH session run:

```
sudo bash -c 'cd /opt/cahangir-backend && set -a && . /etc/cahangir/cahangir.env && set +a && runuser -u user -- venv/bin/python -m app.google_connect connect'
```

Open the printed address in the PC browser, choose your Google account, allow both read-only permissions.
The browser shows "Hazırdır"; the terminal runs the first sync.

## 6. Check / sync / disconnect
Same command with `status`, `sync` or `disconnect` instead of `connect`.
Devices can trigger a sync with `POST /api/intelligence/integrations/google/sync`; `GET /api/intelligence/status`
shows the connection state, and `/api/devices/capabilities` reports `google_calendar` / `gmail`.

`disconnect` revokes the access at Google and deletes the tokens; events already mirrored stay in Cahangir.
You can also remove Cahangir's access in your Google Account → Security → Third-party connections.

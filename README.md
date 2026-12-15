# Networking Tracker Bot — independent setup

This package contains the complete Python bot, a standalone Telegram form,
SQLite and PostgreSQL storage, Vercel configuration, setup helper and tests.
It contains no existing tokens, passwords, user records or hosting-account links.
You own your new bot and its database. Use a new BotFather token.

## Start on your computer

1. Install Python 3.12. Extract this ZIP and open a terminal in `networking-tracker-bot`.
2. In Telegram, open @BotFather, send `/newbot`, and follow the prompts. Save the token privately.
3. Create a virtual environment and install dependencies:

   ```sh
   python3 -m venv .venv
   ```

   macOS/Linux: `source .venv/bin/activate`

   Windows PowerShell: `.venv\Scripts\Activate.ps1`

   ```sh
   python -m pip install -r requirements.txt
   ```

4. Copy `.env.example` to `.env` with your file manager. Enter your new token.
5. Run `python bot.py`. Open your new bot, tap Start, and send `/id`.
6. Stop the process with Ctrl+C, put your numeric user ID into `MASTER_USER_ID`
   in `.env`, and start again. You now have the master menu.

Without `MINI_APP_URL`, the bot uses chat questions. Local records are saved to
`data/networking.sqlite3`; back up that file while the bot is stopped. Keep the
computer awake and connected. Run only one polling process for the token.
If switching from webhooks, run `python setup.py polling` first.

## Host continuously on Vercel with PostgreSQL

1. Create your own Vercel account/project and a Neon PostgreSQL database.
   Use Neon's SSL connection URL for `DATABASE_URL` (a pooled URL is preferable).
2. Generate a webhook secret with `python setup.py secret`. Save it privately.
3. Install Node.js LTS for the Vercel CLI, then run `npx vercel login`.
4. In this extracted folder, run `npx vercel link` and create your own project.
   Do not link it to someone else's bot project.
5. Add these Production environment variables in the Vercel dashboard:

   | Variable | Value |
   | --- | --- |
   | TELEGRAM_BOT_TOKEN | Your BotFather token |
   | DATABASE_URL | Your PostgreSQL SSL connection URL |
   | TELEGRAM_WEBHOOK_SECRET | The random secret generated above |
   | MASTER_USER_ID | Your Telegram numeric user ID |
   | SHEET_SYNC_ENABLED | false |

6. Run `npx vercel --prod`. Note your stable production HTTPS domain.
7. Add `MINI_APP_URL=https://your-project.vercel.app` in Vercel Production,
   then redeploy with `npx vercel --prod`.
8. Put the same settings into your local `.env`. Stop local polling. Run:

   ```sh
   python setup.py database
   python setup.py webhook
   ```

The setup helper verifies authenticated readiness before registering the webhook.
The form is included and needs no frontend build or sibling project.
Configure your Mini App domain in BotFather if Telegram asks for it.
PostgreSQL schema initialization is additive and automatic on server startup.
Local SQLite and hosted PostgreSQL are separate stores; this package does not
copy existing records between them.

## Using the bot

Tap New entry, fill the name, choose Shisu Mandal / Group 1 / Group 2 / Group 3,
and enter discussion notes. The form shows one question at a time.
Add the bot to a Telegram group to save entries against that group. Every member
must Start the bot privately once so it can send forms and exports in DMs.
For reliable group commands use `/new@YourBotUsername` and `/entries@YourBotUsername`.
Give Delete messages permission if you want requests removed after private delivery.
A user's original group command can still trigger Telegram notifications.

Members see their own entries. Coordinators see all entries in their assigned
group. Admins and the master can view all bot entries. The master assigns roles
from Manage access using Telegram's person/group pickers; password login is no
longer used in this version. Reports includes exports and activity. Database
includes a destructive Sanitize option that requires explicit confirmation.
Exports are CSV files readable by Excel/Google Sheets; this is not automatic
live spreadsheet synchronization.

The optional Power Automate integration requires your own licensed Microsoft
flow, an HTTPS endpoint returning `{"ok":true}` after writing, and explicit
`SHEET_CHAT_IDS`. Leave it disabled until tested. An ambiguous delivery is held
for review to avoid duplicate Excel rows.

## Verify and troubleshoot

Run `python -m unittest discover -s tests -v` for offline tests.
Test Start, master menu and Back, a private form, a group form saved against the
correct group, member-only visibility, coordinator visibility and CSV exports.
Use a fresh test bot/database before real deployment. Mock tests cannot prove
your Telegram permissions, Microsoft license or hosting credentials.

401 webhook: check the secret on both sides. 503 readiness: check database,
token and deployment logs. Conflict: stop polling or remove the webhook.
Missing private messages: tap Start, unblock the bot and try again.
Role picker fails: check Telegram client support and use the command Help menu.
Never share `.env`, `.vercel`, local data files or your database connection URL.

## Capacity and backups

The hosted handler processes work inside each webhook request with a 60-second
configured timeout. Setup starts with one webhook connection to preserve order.
Large exports and burst traffic need measurement before expanding concurrency.
Exports currently have row limits in the storage methods; do not assume a very
large export contains every row. Keep PostgreSQL backups and monitor hosting
usage. No guaranteed user-capacity number is supplied with this package.

Change the group choices in `bot.py` and `public/index.html` together.
Redeploy code changes with `npx vercel --prod`. Re-run `python setup.py webhook`
if webhook or command configuration changes.

# NUS NSWS Daily Telegram Scraper

A lightweight GitHub Actions scraper that checks the [NUS Student Work Scheme (NSWS)](https://inetapps.nus.edu.sg/nsws/app/student/browse-jobs?page=0&windowSize=10&filterType=both) once a day for both **Jobs** and **Research Recruitment** (`filterType=both`) and sends newly posted listings to your Telegram bot.

## How It Works

1. Exchanges your `NSWS_REFRESH_TOKEN` at `POST /nsws/login/refresh` for a short-lived Bearer access token.
2. Paginates `POST /nsws/api/v1/job/getall` (`filterType=both`) to fetch all open listings.
3. Compares `jobRefId` values against `state/seen_jobs.json`.
4. Sends new listings to Telegram (split into `< 4096`-char HTML messages) and commits the updated `state/seen_jobs.json` back to the repo.
   - On the very first run (when `seen_ids` is empty), it sends at most `INITIAL_SEND_LIMIT` (default `10`) listings so you aren't flooded, while still recording all existing IDs.
   - On subsequent runs, if no new listings are found, it stays silent.
   - If authentication fails (e.g., your refresh token expired), it sends a Telegram alert reminding you to update `NSWS_REFRESH_TOKEN`.

## Setup

### 1. Create a Telegram Bot & Get Your Chat ID

1. Message [@BotFather](https://t.me/BotFather) on Telegram and run `/newbot` to get your `TELEGRAM_BOT_TOKEN`.
2. Start a chat with your new bot (send any message like `/start`).
3. Visit `https://api.telegram.org/bot<YOUR_BOT_TOKEN>/getUpdates` in a browser (or message [@userinfobot](https://t.me/userinfobot)) to find your numeric `TELEGRAM_CHAT_ID`.

### 2. Get Your `NSWS_REFRESH_TOKEN`

1. Log in to [NUS NSWS](https://inetapps.nus.edu.sg/nsws/app/student/browse-jobs?page=0&windowSize=10&filterType=both) in your browser via NUS SSO.
2. Open **DevTools** (`F12`) -> **Console** and run:
   ```js
   JSON.parse(sessionStorage.getItem("auth_info")).refreshToken
   ```
3. Copy the returned token string.

### 3. Push to GitHub & Configure Repository Secrets

1. Create a **private** GitHub repository (recommended so your job state isn't public) and push this folder to it.
2. Go to **Settings -> Secrets and variables -> Actions -> New repository secret** and add:
   - `NSWS_REFRESH_TOKEN` — your NSWS refresh token
   - `TELEGRAM_BOT_TOKEN` — your Telegram bot token
   - `TELEGRAM_CHAT_ID` — your Telegram chat ID
   - *(Optional)* `GH_PAT` — a GitHub Personal Access Token with `Secrets: Read and write` permission on this repo. If set, the workflow automatically updates `NSWS_REFRESH_TOKEN` whenever NSWS rotates the refresh token.

### 4. Test It

- **In GitHub**: Open the **Actions** tab -> **Daily NUS NSWS Scraper** -> **Run workflow**.
- **Locally** (dry run without sending Telegram messages):
  ```bash
  pip install -r requirements.txt
  # PowerShell:
  $env:NSWS_REFRESH_TOKEN="your_token"
  $env:DRY_RUN="true"
  python scraper.py
  ```

## Schedule

The workflow in `.github/workflows/daily-scrape.yml` runs daily at `01:00 UTC` (`09:00 SGT`). Edit the `cron` expression if you prefer a different time.

=== RealQuiz Bot — Railway Deployment ===

FILES:
  quizbot.py          — Main Telegram bot (run this)
  realquiz_scraper.py — Standalone scraper (optional, bot has /scrape built-in)
  requirements.txt    — Python dependencies
  Procfile            — Railway start command

RAILWAY SETUP STEPS:
1. Create a new project on railway.app
2. Choose "Deploy from local files" and upload these 4 files
   (or push to a GitHub repo and connect that)
3. Go to Variables and add:
      BOT_TOKEN     = your bot token from @BotFather
      ADMIN_CHAT_ID = your Telegram user ID from @userinfobot
4. Railway will auto-detect Python, install requirements, and start the bot

The bot will run 24/7 on Railway — completely independent of your laptop.

USING THE BOT:
  /start       — show command buttons
  /scrape      — pick batches + category and build question bank
  /scrapestop  — stop scraping
  /login       — log into realquiz.net
  /play        — auto-answer a quiz round
  /autoloop    — play rounds non-stop

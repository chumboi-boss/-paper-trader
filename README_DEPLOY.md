# Paper Trader — deploy-ready version

This folder was rebuilt from the files you uploaded, in the structure Flask
and a host expect:

- app.py, prices.py, scanner.py, strategies.py, mailer.py, test_email.py
- templates/ (all .html files)
- requirements.txt, Procfile, render.yaml, .env.example, .gitignore

NOT included: trader.db (the hosted site creates a fresh database — your
local accounts stay on your PC), and main.py (a PyCharm sample, not part
of the site).

## What was changed vs your uploaded code (and why)

1. mailer.py — the mail address / app password are no longer typed into the
   code. They are read from the MAIL_ADDRESS / MAIL_APP_PASSWORD
   environment variables, like SECRET_KEY. Set them in the host's
   Environment settings, never in code and never in GitHub.
2. app.py — SECRET_KEY comes from the SECRET_KEY environment variable
   (a temporary random one is generated with a warning if it is missing).
3. app.py — init_db() now runs when the app is imported, so the database
   is created under gunicorn on a host, not only under `python app.py`.
4. app.py — scanner and bot runner can start on a host: when the host sets
   RUN_BACKGROUND_JOBS=1, start_background_jobs() runs them once.
   The host MUST use a single gunicorn worker (see Procfile) or the bots
   would run twice and double-trade.
5. app.py — debug mode is off unless FLASK_DEBUG=1, and the app binds
   0.0.0.0:$PORT (what hosts require).
6. app.py — trades / bot forms reject NaN and infinity quantities.
7. Local running is unchanged: `python app.py` still works, codes still
   print to the Run panel when email is not configured.

## Deploy on Render (free)

1. Create a GitHub account/repo, upload THIS folder's contents (not
   trader.db, not .env). Keep the repo private.
2. render.com -> New -> Web Service -> connect the repo.
   Name: paper-trader (or closest available). It will read render.yaml,
   or set manually: Build `pip install -r requirements.txt`,
   Start `gunicorn --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:$PORT app:app`
3. Environment: SECRET_KEY (Render can generate it), RUN_BACKGROUND_JOBS=1,
   MAIL_ADDRESS and MAIL_APP_PASSWORD (your Gmail + its App Password).
4. Deploy, open the link, register, verify, trade, create a bot.

Free-tier reality: the service sleeps after ~15 idle minutes (bots pause
while asleep), and the SQLite database is wiped on restart/redeploy, so
accounts are temporary on the free demo. For permanent accounts / 24/7
bots, use the same folder on an always-on server (e.g. Oracle Cloud
Always Free) where trader.db sits on a real disk.

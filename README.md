# OpMo Results Puller

Pulls iRacing race results straight into the [OpMo Endurance Signup](https://github.com/OblivionsPeak/opmo-endurance-signup) app — no more chasing drivers for CSV exports. Team start/finish positions and per-driver laps land in Firestore, and every driver's profile history updates automatically.

**Only the person pulling results runs this** (TP or a co-admin) — drivers never need it.

## Download & run

Grab `OpMoResultsPuller.exe` from the [latest release](../../releases/latest) and run it. It walks you through:

1. **iRacing login** — any active iRacing member account (used read-only, to fetch results; email is remembered, password is not).
2. **Pick the session** — recent hosted sessions you drove/hosted are listed (up to 90 days back), or paste any **subsession ID** — including old ones for backfilling past races, and sessions you weren't in.
3. **Pick the signup-app race** these results belong to.
4. **Review the match summary** (drivers matched by iRacing Customer ID, with name fallback for old registrations), confirm, then enter the **TP password** to write.

> Windows SmartScreen may warn on first run (unsigned exe): More info → Run anyway.
> If iRacing asks for CAPTCHA verification, log into members.iracing.com in a browser once, then rerun.

## What it writes

- `endurance_races/{race}.results` — start/finish per team (merged; other teams' entries untouched)
- `endurance_registrations/{driver}.laps` — laps completed per driver

Writes require the TP password (Firebase Auth) — the same one used for TP Mode in the app.

## From source

```bat
py -3.12 -m venv venv
venv\Scripts\pip install requests
venv\Scripts\python puller.py
```

Build the exe: `venv\Scripts\pip install pyinstaller && venv\Scripts\pyinstaller --onefile --console --name OpMoResultsPuller puller.py`

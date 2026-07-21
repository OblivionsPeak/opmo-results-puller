"""OpMo Results Puller — pull iRacing race results into the Endurance Signup app.

Run after a race night (TP only). Flow:
  1. Log into the iRacing Data API with your iRacing member account
  2. Pick the session (recent hosted sessions, or paste a subsession ID)
  3. Results are matched to signup registrations by iRacing Customer ID
  4. Review the summary, then sign in as the TP account to write
     team start/finish + per-driver laps straight into Firestore

Nothing runs on drivers' machines; their profiles update automatically.
"""

import base64
import getpass
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import requests

# Windows consoles often default to cp1252, which can't print ✓/═ — never crash over cosmetics
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

FIREBASE_KEY = "AIzaSyBCmOk5BeUOcX7y_0araxAqco_hJ8E4H94"
FIRESTORE = "https://firestore.googleapis.com/v1/projects/operation-motorsport-scoring/databases/(default)/documents"
TP_EMAIL = "tp@opmo-endurance.app"
IR = "https://members-ng.iracing.com"
CONFIG_DIR = os.path.join(os.environ.get("APPDATA", "."), "OpMoResultsPuller")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def die(msg, code=1):
    print(f"\n✗ {msg}")
    try:
        input("\nPress Enter to close…")
    except EOFError:
        pass
    sys.exit(code)


# ── iRacing Data API ──────────────────────────────────────────────────────

def iracing_login(sess):
    cfg = load_config()
    email = cfg.get("iracing_email") or ""
    prompt = f"iRacing email [{email}]: " if email else "iRacing email: "
    entered = input(prompt).strip()
    if entered:
        email = entered
    if not email:
        die("An iRacing account email is required.")
    pw = getpass.getpass("iRacing password (hidden): ")
    # iRacing's legacy auth hash: base64(sha256(password + lowercased email))
    hashed = base64.b64encode(hashlib.sha256((pw + email.lower()).encode()).digest()).decode()
    r = sess.post(f"{IR}/auth", json={"email": email, "password": hashed}, timeout=30)
    try:
        data = r.json()
    except ValueError:
        die(f"Unexpected auth response (HTTP {r.status_code}). iRacing may be down.")
    if data.get("verificationRequired"):
        die("iRacing wants CAPTCHA verification for this login. Open members.iracing.com "
            "in your browser, log in once (same network), then run this again.")
    if r.status_code != 200 or not data.get("authcode"):
        die("iRacing login failed — check email/password.")
    cfg["iracing_email"] = email
    save_config(cfg)
    print("✓ Logged into iRacing\n")
    return data.get("custId") or data.get("cust_id")


def ir_get(sess, path, **params):
    """Data API call with the S3-link indirection resolved."""
    r = sess.get(f"{IR}{path}", params=params, timeout=30)
    if r.status_code == 401:
        die("iRacing session expired mid-run — try again.")
    r.raise_for_status()
    data = r.json()
    if isinstance(data, dict) and "link" in data:
        r2 = sess.get(data["link"], timeout=60)
        r2.raise_for_status()
        return r2.json()
    return data


def fetch_chunks(sess, chunk_info):
    out = []
    base = chunk_info.get("base_download_url", "")
    for name in chunk_info.get("chunk_file_names", []):
        r = sess.get(base + name, timeout=60)
        r.raise_for_status()
        out.extend(r.json())
    return out


def recent_hosted_sessions(sess, cust_id, days=14):
    begin = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%MZ")
    finish = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    data = ir_get(sess, "/data/results/search_hosted",
                  cust_id=cust_id, start_range_begin=begin, start_range_end=finish)
    info = (data.get("data") or {})
    if not info.get("chunk_info", {}).get("chunk_file_names"):
        return []
    rows = fetch_chunks(sess, info["chunk_info"])
    rows.sort(key=lambda r: r.get("start_time", ""), reverse=True)
    return rows


def pick_session(sess, cust_id):
    days_in = input("Search hosted sessions from the last how many days? [14, max 90]: ").strip()
    days = min(90, max(1, int(days_in))) if days_in.isdigit() else 14
    print(f"Looking up your hosted sessions from the last {days} days…")
    try:
        rows = recent_hosted_sessions(sess, cust_id, days)
    except Exception as e:
        print(f"  (search failed: {e})")
        rows = []
    if rows:
        print()
        for i, row in enumerate(rows[:15], 1):
            when = (row.get("start_time") or "")[:16].replace("T", " ")
            print(f"  {i:2}. {when}  {row.get('session_name', '?')}  ({row.get('track', {}).get('track_name', '?')})")
        print("   0. Enter a subsession ID manually")
        choice = input("\nPick the race session: ").strip()
        if choice.isdigit() and 1 <= int(choice) <= min(15, len(rows)):
            return rows[int(choice) - 1]["subsession_id"]
    else:
        print("  none found — you can paste a subsession ID instead (from the session's results page URL).")
    sid = input("Subsession ID: ").strip()
    if not sid.isdigit():
        die("A numeric subsession ID is required.")
    return int(sid)


def race_results(sess, subsession_id):
    data = ir_get(sess, "/data/results/get", subsession_id=subsession_id, include_licenses="false")
    # the RACE simsession is event_type 6 / the one named "RACE"; fall back to last
    sessions = data.get("session_results", [])
    race = next((s for s in sessions if (s.get("simsession_name") or "").upper().startswith("RACE")),
                sessions[-1] if sessions else None)
    if not race:
        die("No race session found in that subsession.")
    return data, race.get("results", [])


# ── Firestore (signup app data) ───────────────────────────────────────────

def fs_value(v):
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, str):
        return {"stringValue": v}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {k: fs_value(x) for k, x in v.items()}}}
    raise TypeError(str(type(v)))


def fs_parse(fields):
    out = {}
    for k, v in (fields or {}).items():
        if "stringValue" in v: out[k] = v["stringValue"]
        elif "integerValue" in v: out[k] = int(v["integerValue"])
        elif "doubleValue" in v: out[k] = v["doubleValue"]
        elif "booleanValue" in v: out[k] = v["booleanValue"]
        elif "nullValue" in v: out[k] = None
        elif "timestampValue" in v: out[k] = v["timestampValue"]
        elif "mapValue" in v: out[k] = fs_parse(v["mapValue"].get("fields"))
        elif "arrayValue" in v:
            out[k] = [fs_parse({"x": x})["x"] for x in v["arrayValue"].get("values", [])]
    return out


def fs_list(collection):
    docs, token = [], None
    while True:
        params = {"pageSize": 300}
        if token:
            params["pageToken"] = token
        r = requests.get(f"{FIRESTORE}/{collection}", params=params, timeout=30)
        r.raise_for_status()
        body = r.json()
        for d in body.get("documents", []):
            parsed = fs_parse(d.get("fields"))
            parsed["_id"] = d["name"].rsplit("/", 1)[1]
            docs.append(parsed)
        token = body.get("nextPageToken")
        if not token:
            return docs


def tp_login():
    pw = getpass.getpass("\nTP password (the signup app's Team Principal password, hidden): ")
    r = requests.post(
        f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={FIREBASE_KEY}",
        json={"email": TP_EMAIL, "password": pw, "returnSecureToken": True}, timeout=30)
    if r.status_code != 200:
        die("TP sign-in failed — wrong password?")
    print("✓ Signed in as TP")
    return r.json()["idToken"]


def fs_patch(token, path, fields, mask):
    params = [("updateMask.fieldPaths", m) for m in mask]
    r = requests.patch(f"{FIRESTORE}/{path}", params=params,
                       headers={"Authorization": f"Bearer {token}"},
                       json={"fields": {k: fs_value(v) for k, v in fields.items()}}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"write failed ({r.status_code}): {r.text[:200]}")


# ── Matching & main flow ──────────────────────────────────────────────────

def pick_race(races):
    races = sorted(races, key=lambda r: r.get("dateStart") or "", reverse=True)
    print("\nSignup-app races:")
    for i, race in enumerate(races[:12], 1):
        when = (race.get("dateStart") or "?")[:10]
        print(f"  {i:2}. {when}  {race.get('track', '?')}  {race.get('format', '')}")
    choice = input("Which race do these results belong to? ").strip()
    if not (choice.isdigit() and 1 <= int(choice) <= min(12, len(races))):
        die("Pick a race number from the list.")
    return races[int(choice) - 1]


def main():
    print("═" * 62)
    print("  OpMo Results Puller — iRacing → Endurance Signup")
    print("═" * 62 + "\n")

    sess = requests.Session()
    my_cust = iracing_login(sess)
    subsession = pick_session(sess, my_cust)
    print(f"\nFetching results for subsession {subsession}…")
    _, rows = race_results(sess, subsession)
    print(f"✓ {len(rows)} classified entries\n")

    print("Loading signup-app data…")
    races = fs_list("endurance_races")
    regs = fs_list("endurance_registrations")
    race = pick_race(races)
    race_regs = [r for r in regs if r.get("raceId") == race["_id"]]
    if not race_regs:
        die("No registrations found for that race in the signup app.")

    # index iRacing results by cust_id (positions in the Data API are 0-based)
    by_cust = {}
    for entry in rows:
        drivers = entry.get("driver_results") or [entry]
        for d in drivers:
            cid = str(d.get("cust_id") or "")
            if cid:
                by_cust[cid] = {
                    "start": (entry.get("starting_position") or 0) + 1,
                    "finish": (entry.get("finish_position") or 0) + 1,
                    "laps": d.get("laps_complete"),
                    "name": d.get("display_name", "?"),
                }

    # name fallback for registrations made before Customer IDs were collected;
    # iRacing appends digits to duplicate display names ("Jane Doe2")
    def base(s):
        return str(s or "").lower().strip().replace("  ", " ").rstrip("0123456789").strip()
    by_name = {base(h["name"]): h for h in by_cust.values()}

    results_map = dict(race.get("results") or {})
    lap_writes, matched, unmatched = [], [], []
    for reg in race_regs:
        hit = by_cust.get(str(reg.get("custId") or "").strip())
        if not hit:
            hit = by_name.get(base(reg.get("iracing"))) or by_name.get(base(reg.get("name")))
        if not hit:
            unmatched.append(reg.get("name") or reg.get("iracing") or "?")
            continue
        matched.append(f"{reg.get('name')}  laps={hit['laps']}  team P{hit['finish']}")
        if hit["laps"] is not None:
            lap_writes.append((reg["_id"], hit["laps"]))
        if reg.get("carId"):
            results_map[reg["carId"]] = {"start": hit["start"], "finish": hit["finish"]}

    print(f"\nMatched {len(matched)} of {len(race_regs)} registered drivers:")
    for m in matched:
        print(f"  ✓ {m}")
    if unmatched:
        print(f"\nNot in this session's results (skipped): {', '.join(unmatched)}")
    if not matched:
        die("Nothing matched — is this the right subsession / race? "
            "Check that registrations carry iRacing Customer IDs.")

    print(f"\nAbout to write: team start/finish for {len(results_map)} team(s) "
          f"+ laps for {len(lap_writes)} driver(s) → '{race.get('track')}'")
    if input("Proceed? (y/n): ").strip().lower() != "y":
        die("Aborted — nothing written.", 0)

    token = tp_login()
    fs_patch(token, f"endurance_races/{race['_id']}", {"results": results_map}, ["results"])
    for reg_id, laps in lap_writes:
        fs_patch(token, f"endurance_registrations/{reg_id}", {"laps": laps}, ["laps"])

    print("\n✓ Done — results are live. Driver profiles update automatically.")
    input("\nPress Enter to close…")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
    except requests.RequestException as e:
        die(f"Network error: {e}")

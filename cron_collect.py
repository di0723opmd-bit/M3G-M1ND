"""cron_collect.py : à lancer par un cron Render (ou cron-job.org) pour appeler la route /collect de DakarMind.
Variables : SERVICE_URL (ex. https://dakarmind.onrender.com), CRON_TOKEN (la même valeur que sur le service web).
Bibliothèque standard seulement. Code de sortie 0 = collecte faite, 1 = échec (le cron le signale)."""
import json
import os
import sys
import urllib.error
import urllib.request

url = os.getenv("SERVICE_URL", "").strip().rstrip("/")
token = os.getenv("CRON_TOKEN", "").strip()
if not url.startswith("https://") or not token:
    print("SERVICE_URL (https://...) et CRON_TOKEN sont obligatoires")
    sys.exit(1)
request = urllib.request.Request(url + "/collect", method="POST", headers={"X-Cron-Token": token, "User-Agent": "dakarmind-cron"})
for attempt in (1, 2):                       # un service gratuit peut dormir : le premier appel le réveille, le second collecte
    try:
        with urllib.request.urlopen(request, timeout=110) as reply:
            body = json.loads(reply.read().decode("utf-8") or "{}")
            print("collecte :", body)
            sys.exit(0 if body.get("ok") else 1)
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code} (essai {attempt})")
        if exc.code in (401, 403):
            sys.exit(1)
    except Exception as exc:                 # noqa: BLE001
        print(f"échec : {type(exc).__name__} (essai {attempt})")
sys.exit(1)

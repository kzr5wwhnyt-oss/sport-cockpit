# Sport Cockpit

Persönliche Trainings-App (PWA). Strava-Daten werden von GitHub Actions alle 2 Stunden geholt und **verschlüsselt** gespeichert (Branch `daten`); ohne App-Passwort ist nichts lesbar.

- `sync/strava_sync.py` – holt Strava-Daten
- `web/` – die App
- `.github/workflows/sync.yml` – Abruf + Veröffentlichung

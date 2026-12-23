# quest-todo-mcp

Aufgaben, Ziele, Gewohnheiten, Notizen, Kontakte und Journal in einer App – als MCP-Server für Claude und als
schnelle Weboberfläche, die sich aufs Handy installieren lässt. Ein Prozess, eine SQLite-Datei, ein Zugangs-Key.

![Heute: Tagesplan mit Quest-Arbeit und Zeitleiste](docs/screenshots/heute.png)

| | |
| --- | --- |
| ![Woche planen](docs/screenshots/planen.png) | ![Gewohnheiten](docs/screenshots/gewohnheiten.png) |
| ![Journal](docs/screenshots/journal.png) | ![Kontakte](docs/screenshots/kontakte.png) |
| ![Ablage](docs/screenshots/ablage.png) | ![Wochenrückblick](docs/screenshots/rueckblick.png) |

<p align="center">
  <img src="docs/screenshots/handy-heute.png" width="260" alt="Heute auf dem Handy">
  &nbsp;&nbsp;
  <img src="docs/screenshots/handy-gewohnheiten.png" width="260" alt="Gewohnheiten auf dem Handy">
</p>

## Was drin ist

- **Aufgaben mit Tagesplan:** Geplant wird nach Tagen statt nach Uhrzeiten. Aufgaben zieht man auf einen Tag und
  an ihren Platz; Liegengebliebenes rutscht auf heute. Dazu Liste, Board und Kalender, verschachtelte Projekte
  und Rückgängig für jede Änderung.
- **Quests und Fokus:** Quests sind übergeordnete Ziele, angelehnt an [Quest](https://quest.app). Der
  Fokus-Timer erfasst Zeit an einer Aufgabe, der Rückblick zeigt, wie viel der Woche in die Ziele geflossen ist.
- **Gewohnheiten:** Ja/Nein oder Menge mit Tagesziel, optional als Challenge mit Zeitraum. Abends einmal
  durchklicken, der Verlauf füllt sich als Kästchen-Raster mit Serie und Quote.
- **Ablage:** „Notiz an mich“ für Links, Ideen, Zitate, Fotos und Dateien. Eine KI sortiert in Kategorien und
  vergibt Tags; Drops lassen sich mit Projekten und Aufgaben verknüpfen.
- **Kontakte:** Adressbuch mit fortlaufenden Einträgen über Menschen, Geburtstagen, vCard-Import und -Export und
  Dublettensuche. Das Handy bindet es per CardDAV ein (nur lesend).
- **Journal:** ein Eintrag je Tag mit Markdown, Fotos und verknüpften Kontakten, dazu „An diesem Tag“.
- **Kalender-Abo:** offene Aufgaben als iCalendar-Adresse für Outlook, Google Kalender oder iPhone, je Abo mit
  Projektfilter. Übertragen werden Titel, Projekt und Frist, keine Notizen.
- **Überall aktuell:** Alle offenen Geräte bleiben per Server-Sent Events synchron. Die Seite ist eine PWA mit
  Push-Erinnerungen und Teilen-Menü auf Android.

## Mit Claude

Der Server spricht MCP. Claude legt Aufgaben an, plant den Tag, startet den Timer, trägt Gewohnheiten ein,
merkt sich etwas über Menschen und schreibt ins Journal.

- **Claude Code:** `claude mcp add --transport http --scope user todo https://<app>.fly.dev/mcp`, dann `/mcp`
  → Authentifizieren. Ohne Zwei-Faktor-Anmeldung geht auch `--header "Authorization: Bearer <key>"`.
- **claude.ai, Desktop, Handy:** Einstellungen → Connectors → *Add custom connector* → `https://<app>.fly.dev/mcp`.

In der Weboberfläche füllt auf Wunsch ein Sprachmodell neue Aufgaben aus einer Beschreibung aus (Anthropic,
OpenAI, Gemini, OpenRouter, Mistral oder ein eigener OpenAI-kompatibler Endpunkt). Der API-Key liegt
verschlüsselt in der Datenbank.

<details>
<summary>Alle MCP-Tools</summary>

- Aufgaben: `overview`, `list_tasks`, `get_task`, `add_task`, `update_task`, `complete_tasks`, `delete_tasks`,
  `order_day`, `list_projects`
- Quests und Zeit: `list_quests`, `add_quest`, `update_quest`, `start_focus`, `stop_focus`, `time_report`
- Gewohnheiten: `list_habits`, `log_habit`, `add_habit`
- Ablage: `add_drop`, `list_drops`, `update_drop`, `delete_drops`, `link_drops`
- Kontakte: `list_contacts`, `get_contact`, `list_birthdays`, `add_contact`, `update_contact`, `delete_contacts`,
  `add_contact_note`, `update_contact_note`, `delete_contact_notes`, `find_duplicate_contacts`, `merge_contacts`,
  `keep_contacts_apart`
- Journal: `write_journal`, `list_journal`, `get_journal`, `link_journal_people`

</details>

## Sicherheit

<img src="docs/screenshots/anmeldung.png" width="520" alt="Anmeldung mit Sicherheitsprüfung">

Die App ist für genau eine Person gebaut. Alles hängt an einem geheimen Key (`TODO_ACCESS_KEY`, mindestens
24 Zeichen), optional mit zweitem Faktor.

- **Zwei-Faktor-Anmeldung** (TOTP) mit Wiederherstellungscodes. Ist sie an, gilt der Key allein nirgends mehr.
- **Rechenaufgabe vor der Anmeldung:** Anmelde- und Freigabeseite lösen eine kleine SHA-256-Aufgabe (Proof of
  Work), bevor der Server Key und Code überhaupt prüft. Ein Captcha ohne fremden Dienst.
- **Bremse:** 10 Fehlversuche je Adresse sperren für 15 Minuten.
- **Anmeldeprotokoll** mit Push-Nachricht bei neuem Gerät oder neuer Adresse. „Überall abmelden“ beendet alle
  Sitzungen und widerruft alle Token.
- **OAuth für Claude** mit PKCE, nur an `claude.ai`, `claude.com` und lokale Clients. Tokens, Handy-Passwort und
  Kalender-Adressen sind nur als Hash gespeichert.
- **Eigene Zugänge mit engem Zweck:** Der Ablage-Token kann nur Drops anlegen, das Handy-Passwort nur Kontakte
  lesen, eine Kalender-Adresse nur ihren Kalender.
- **Browser:** strenge Content Security Policy (nur das eigene Skript per Hash), HSTS, Schreiben nur von der
  eigenen Herkunft, Abmelden löscht die lokalen Daten.
- **Fremde Inhalte:** Linkvorschauen gehen nur an öffentliche Adressen. Fotos werden ohne Aufnahmeort gespeichert.
- **Getestet:** `tests/test_security.py` geht alle Routen durch. Eine neue Route ohne Schutz lässt den Test
  scheitern.

Die Daten liegen unverschlüsselt in der SQLite-Datei auf dem Server. Wer den Server betreibt, kann sie lesen.

## Ausprobieren

```sh
export TODO_ACCESS_KEY=$(openssl rand -hex 32) TODO_DB_PATH=data/demo.db
uv run python scripts/seed_demo.py   # ausgedachte Aufgaben, Quests, Kontakte und Zeiterfassung
uv run todo-mcp                      # http://localhost:8000, Anmelden mit $TODO_ACCESS_KEY
```

Tests: `uv run python -m unittest discover -s tests`

| Variable | Bedeutung | Standard |
| --- | --- | --- |
| `TODO_ACCESS_KEY` | Zugangs-Key, Pflicht | – |
| `TODO_PUBLIC_URL` | öffentliche Adresse | `http://localhost:8000` |
| `TODO_DB_PATH` | SQLite-Datei | `data/todo.db` |
| `TODO_FILE_DIR` | Anhänge und Fotos | `files/` neben der Datenbank |
| `TODO_TIMEZONE` | Zeitzone | `Europe/Berlin` |
| `TODO_LOGIN_POW_BITS` | Schwierigkeit der Rechenaufgabe, 0 schaltet ab | `20` |

## Deployment (Fly.io)

```sh
cp fly.toml.example fly.toml   # App-Name und TODO_PUBLIC_URL anpassen
fly apps create <app>
fly volumes create todo_data --region fra --size 1 -a <app>
fly secrets set TODO_ACCESS_KEY=$(openssl rand -hex 32) -a <app>
fly deploy --ha=false
```

Es läuft genau eine Maschine, weil SQLite und der Echtzeit-Verteiler im Prozess liegen. Sie läuft durchgehend,
damit Erinnerungen pünktlich kommen.

- **Key wechseln:** `fly secrets set TODO_ACCESS_KEY=…` trennt alle Sitzungen und Claude-Verbindungen und setzt
  Zwei-Faktor-Anmeldung und den gespeicherten KI-Key zurück.
- **Handy und Wiederherstellungscodes verloren:** `fly ssh console -a <app> -C todo-mcp-reset-2fa`

## Lizenz

MIT, siehe [LICENSE](LICENSE).

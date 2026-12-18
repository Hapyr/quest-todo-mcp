# quest-todo-mcp

Persönliche Aufgabenliste als MCP-Server für Claude – mit einer schnellen Weboberfläche, die sich als App
installieren lässt. Aufgaben entstehen im Gespräch mit Claude, per Beschreibung an ein Sprachmodell deiner
Wahl oder direkt in der Oberfläche. Geplant wird nach Tagen statt nach Uhrzeiten, gearbeitet an einer Sache
zur Zeit, und die erfasste Zeit zeigt, wie viel davon in deine Ziele fließt.

![Heute: Tagesplan mit Quest-Arbeit, laufendem Timer und Zeitleiste](docs/screenshots/heute.jpg)

| | |
| --- | --- |
| ![Woche planen](docs/screenshots/planen.jpg) | ![Fokus](docs/screenshots/fokus.jpg) |
| ![Wochenrückblick](docs/screenshots/rueckblick.jpg) | ![Quests](docs/screenshots/quests.jpg) |
| ![Neue Aufgabe per KI](docs/screenshots/neue-aufgabe.jpg) | ![Auf dem Handy](docs/screenshots/handy.jpg) |

Alle Ansichten: Heute, Planen, Liste, Board, Kalender (Monat und Woche), Quests, Rückblick, Fokus, Ablage. Karten
lassen sich ziehen (Status, Datum, Tag im Plan), jede Änderung lässt sich über die Meldung unten
rückgängig machen, und alle offenen Geräte bleiben in Echtzeit synchron.

## Ausprobieren

```sh
export TODO_ACCESS_KEY=$(openssl rand -hex 32) TODO_DB_PATH=data/demo.db
uv run python scripts/seed_demo.py   # ausgedachte Aufgaben, Quests und 12 Wochen Zeiterfassung
uv run todo-mcp                      # http://localhost:8000, Anmelden mit $TODO_ACCESS_KEY
```

## Quests, Tagesplan & Fokus

Angelehnt an [Quest](https://quest.app): Ziele → Aufgaben im Tagesplan → erfasste Zeit.

- **Quests** sind übergeordnete Ziele. Aufgaben werden einer Quest zugeordnet; Zeit an solchen Aufgaben
  zählt als Quest-Zeit. Quests legt man in der Weboberfläche oder über Claude an.
- **Planen:** Aufgaben per Ziehen auf Wochentage verteilen (`plan_date`, ohne Uhrzeit, unabhängig von
  der Fälligkeit). Offene Aufgaben aus vergangenen Tagen rutschen automatisch auf heute.
- **Reihenfolge des Tages:** In Heute und Planen zieht man Aufgaben an ihren Platz; die Linie zeigt, wo sie
  landen. Gespeichert als `plan_order`, unabhängig von der Priorität. Neu eingeplante Aufgaben stehen
  hinten, bis man umsortiert; wer eine Aufgabe auf einen anderen Tag legt, beginnt dort neu. Über MCP:
  `order_day`, und `overview` liefert `planned_today` in dieser Reihenfolge.
- **Heute:** der Tagesplan, getrennt in Quest-Arbeit und Sonstiges, mit Play-Knopf je Aufgabe,
  Vorschlägen (fällig oder in Arbeit) und einer Zeitleiste der heute erfassten Zeit.
- **Detailblatt:** Aufgabe und Drop öffnen im selben Aufbau – Titel, Eigenschaften als Zeilen (Projekt über
  den Projekt-Picker), Inhalt, Verknüpftes; am Handy als Vollbild. In der Aufgabe stehen Notizen und die
  verknüpften Drops gemeinsam unter „Notizen & Material“.
- **Fokus:** Vollbild-Stoppuhr für eine Aufgabe (Play-Knopf oder Fokus-Icon im Detailblatt; oben in der
  Kopfzeile erscheint nur der laufende Timer), Pause, Erledigt, Notizen und schneller Wechsel zu
  anderen Aufgaben des Tages (Leertaste startet/pausiert). Es läuft immer höchstens ein Timer; er läuft
  auf dem Server weiter, auch wenn die Seite geschlossen ist. Sitzungen unter 10 Sekunden werden verworfen.
- **Kalender:** Umschalter *Geplant / Fällig / Beides*. Bei „Beides“ steht der geplante Tag gefüllt, die
  Frist umrandet mit Fähnchen; fallen beide auf denselben Tag, erscheint die Aufgabe nur einmal.
  Überfahren hebt das Gegenstück hervor, Ziehen verschiebt genau den gezogenen Termin.
- **Kalender → Woche:** oben die Aufgaben je Tag (am Handy als Striche, darunter als Liste), darunter die
  erfasste Zeit als Wochenraster; Einträge nachtragen, korrigieren, löschen.
- **Rückblick:** Quest-Zeit gegenüber dem Wochenziel (Standard 20 h, anklickbar), Tagesschnitt,
  Quest-Anteil, Zeit pro Tag und Quest sowie die letzten 12 Wochen.

Status: Offen (`todo`), In Arbeit (`doing`), Zurückgestellt (`deferred`), Erledigt (`done`).
Zurückgestellte Aufgaben ruhen: Sie fehlen im Überblick und in der Standardsuche, lösen keine
Erinnerungen aus und stehen in der Liste eingeklappt unter „Zurückgestellt“.

## Projekte

Projekte lassen sich beliebig tief verschachteln. Eine Aufgabe trägt ihr Projekt als Pfad, Unterprojekte
mit „/“ getrennt: `Gewerbe/new-move/Website`.

- **Umschalter** oben neben dem Ansichtstitel (Taste `P`): Suche und Baum in einem. Tippen filtert,
  Enter wählt. Gibt es den Namen noch nicht, legt Enter ihn an, mit „/“ als Unterprojekt; fehlende
  Oberprojekte entstehen mit. Das gewählte Projekt gilt für Heute, Planen, Liste, Board, Kalender und Ablage und
  zeigt die Unterprojekte mit. Neue Aufgaben landen dort.
- **Bearbeiten** (Stift in der Zeile): Umbenennen, oder mit anderem Pfad verschieben, samt Unterprojekten
  und Aufgaben. Ist das Ziel schon vergeben, werden beide zusammengeführt. **Löschen** entfernt das Projekt
  samt Unterprojekten; die Aufgaben bleiben und landen im Oberprojekt.
- Groß- und Kleinschreibung gleicht der Server an: Wer `gewerbe/neu` eingibt, bekommt `Gewerbe/neu`.
  Leere Projekte bleiben bestehen, bis man sie löscht (Tabelle `projects`).
- Über MCP: `project` bei `add_task`/`update_task` ist der Pfad; der Projektfilter von `list_tasks`
  schließt Unterprojekte ein; `list_projects` liefert alle Pfade.

## Ablage

Wie „Notiz an mich“ in Signal, nur sortiert: Ideen, Links, Buchtipps, Zitate und alles andere, was man
sich merken will. Ansicht **Ablage** mit Schnellfeld (Enter legt ab) und darunter Ansicht (chronologisch, Kategorien,
Tags) und einem Knopf **Optionen**. Er klappt darunter einen Bereich auf mit Text, Zeitraum, Art (Nur Text, Links, Fotos,
Dateien), Status (Angeheftet, Ohne/Mit Aufgabe), Kategorien und Tags – alles mehrfach wählbar (in einer
Gruppe „oder“, zwischen Gruppen „und“), dazu Kategorien verwalten, Archiv und der Stand der KI-Sortierung.
Aktive Filter stehen als Chips über den Drops. Dazu Anheften und „Als Aufgabe anlegen“.

- **Einsortieren:** Ein Drop wird sofort gespeichert; der KI-Assistent sortiert ihn im Hintergrund in eine
  Kategorie (bis zu 20 Drops pro Aufruf) und vergibt Tags, bei langen Notizen und Links auch eine
  Überschrift. Die Kategorien sind eine feste, editierbare Liste. Passt keine, nimmt die KI die
  nächstliegende und schlägt eine neue vor, die man übernimmt oder verwirft. Umbenennen in einen
  vorhandenen Namen führt zusammen; gelöschte Kategorien werden neu einsortiert.
  Die KI bekommt neben dem Text auch die Linkvorschau und den Textanfang der verlinkten Seite und vergibt
  bis zu fünf Tags zum Thema. Unter „Kategorien“ stehen eigene **Hinweise fürs Einsortieren** (Freitext, geht
  in jeden Aufruf mit) und „Alle neu einsortieren“.
- **Projekt & Aufgaben:** Ein Drop kann optional einem Projekt gehören und mit beliebig vielen Aufgaben
  verknüpft sein (Tabelle `drop_tasks`). Im Drop-Dialog stehen beide als Chips: Das Projekt wählt man im
  selben Picker wie oben in der Kopfzeile, „Mit Aufgabe verknüpfen“ öffnet ein Overlay mit Suche, wenigen
  Vorschlägen (Projekt des Drops, heutiger Plan, zuletzt bearbeitet) und Häkchen. Umgekehrt zeigt jede
  Aufgabe „Aus der Ablage“ mit ihren Drops und demselben Overlay zum Verknüpfen. Mehrere Drops auf einmal:
  Häkchen beim Überfahren der Kachel (am Handy langes Drücken), dann „Projekt“ oder „Verknüpfen“ in der
  Leiste. „Als Aufgabe anlegen“ verknüpft automatisch, ein im gewählten Projekt abgelegter Drop gehört zum
  Projekt. Wird eine Aufgabe gelöscht, bleiben ihre Drops.
  Über MCP: `project` und `task_ids` bei `add_drop`/`update_drop`, `link_drops` zum Verknüpfen und Lösen,
  `list_drops(project=…, task_id=…)`; `get_task` listet die Drops.
- **Ansichten:** chronologisch, als Buckets je Kategorie oder je Tag (am Desktop Spalten, am Handy Stapel).
- **Erfassen:** in der App; über das Teilen-Menü von Android (installierte PWA, Web Share Target `/share`);
  per Ablage-Token (Einstellungen → Ablage), der nur Drops anlegen kann, z. B. aus einem iPhone-Kurzbefehl:
  `POST /api/drops` mit `Authorization: Bearer <token>` und dem Text als Body; über Claude mit `add_drop`.
- **Anhänge:** Fotos, Screenshots, PDFs und beliebige Dateien (bis zu 10 je Drop, je 25 MB) über den
  Anhängen-Knopf, Einfügen (Strg+V) oder Hineinziehen. Fotos werden gedreht, auf 2560 px verkleinert und
  ohne EXIF-Daten gespeichert (also ohne Ort), PNG-Screenshots bleiben verlustfrei; dazu ein Vorschaubild,
  das auch die KI zum Einsortieren sieht. PDFs bleiben unverändert; die erste Seite wird als Vorschaubild
  gerendert (pdfium), ihr Textanfang hilft beim Einsortieren und ist über `list_drops` durchsuchbar. Andere Dateien gibt es nur zum Herunterladen. Ablage auf der
  Platte neben der Datenbank (`TODO_FILE_DIR`, Standard `files/` neben `TODO_DB_PATH`, auf Fly im Volume).
- **Linkvorschau:** Für den ersten Link eines Drops holt der Server Titel, Beschreibung und Bild der Seite
  (Open Graph, für YouTube oEmbed) – vor dem Einsortieren, damit die KI den Seitentitel kennt. Nur
  öffentliche Adressen (jede Weiterleitung geprüft), 8 s Zeitlimit, Bild als kleines JPEG im Ablageordner.
  Ändert sich der Link im Text, gibt es eine neue Vorschau.
- **Teilen-Menü:** Den POST des Teilen-Menüs fängt der Service Worker ab und speichert Text und Dateien
  zwischen; die Seite lädt sie dann mit der normalen Anmeldung hoch.

## Aufgaben per KI anlegen

- **Neue Aufgabe** (Knopf oben in den Aufgaben-Ansichten, am Handy „+“ unten rechts, Taste `N`): Aufgabe in eigenen Worten
  beschreiben – ein Sprachmodell füllt Titel, Beschreibung, Frist, geplanten Tag, Priorität, Projekt,
  Tags und Quest aus; mehrere Aufgaben in einer Beschreibung werden getrennt angelegt. Ohne KI wird die
  erste Zeile zum Titel. Alles lässt sich rückgängig machen.
- **Modellunabhängig** (Einstellungen → KI-Assistent): Anthropic über das offizielle SDK mit Structured
  Outputs (Standard `claude-opus-5-5`, Effort `low`, serverseitiger Fallback bei Ablehnungen); OpenAI,
  Google Gemini, OpenRouter, Mistral oder ein eigener OpenAI-kompatibler `https://`-Endpunkt über
  Chat Completions mit Tool-Aufruf. „Modelle laden“ fragt die verfügbaren Modelle ab und prüft den Key.
- Der API-Key liegt verschlüsselt in der Datenbank (Schlüssel abgeleitet aus `TODO_ACCESS_KEY`) und wird
  nie an den Browser zurückgegeben. Wird `TODO_ACCESS_KEY` geändert, muss der Key neu eingetragen werden.
- **Skill für Claude-Apps** (Einstellungen → Skill herunterladen, `/skill/aufgaben-anlegen.zip`): gleiche
  Anleitung wie der Assistent, damit Claude in claude.ai, Desktop, Handy und Claude Code Aufgaben über den
  todo-Connector genauso anlegt. Anleitung und Beispiele stehen an einer Stelle in `agent.py`.

## Echtzeit & Performance

- Alle offenen Oberflächen bleiben live synchron: Jede Änderung (Web, Handy, Claude über MCP) schickt der
  Server per Server-Sent Events (`/api/events`) als Ereignis mit nur den geänderten Zeilen, typischerweise
  in unter 50 ms. Schreiben läuft weiter über REST. Nach einem Verbindungsabbruch verbindet sich die Seite
  selbst neu und gleicht per ETag ab; ohne Verbindung fragt sie alle 10 s nach.
- Der Verteiler liegt im Prozess – das passt zu genau einer Fly-Maschine mit SQLite. Für mehrere Maschinen
  bräuchte es einen gemeinsamen Kanal (z. B. Redis Pub/Sub oder Postgres LISTEN/NOTIFY).
- Seite und Daten gehen gzip-komprimiert raus (Seite ≈ 32 KB, bei Wiederkehr 304), die Symbolschrift wird
  auf die genutzten Icons beschränkt (≈ 16 KB statt 1,4 MB). Neue Icons in `icon_names` im `<head>` ergänzen.

## Auth & Sicherheit

Ein geheimer Key (`TODO_ACCESS_KEY`) schützt alles, optional zusätzlich ein zweiter Faktor:

| Zugang | Wie |
| --- | --- |
| Claude Code, Skripte | Header `Authorization: Bearer <key>` – nur ohne 2FA; mit 2FA per OAuth wie unten |
| claude.ai, Claude Desktop, Claude-App (Handy), Claude Code mit 2FA | OAuth – beim Verbinden auf der Freigabeseite Key (und Code) eingeben |
| Website | Login mit Key (und Code), danach 90 Tage Cookie; Schreibzugriffe nur von der eigenen Origin |

- **Zwei-Faktor-Anmeldung** (Einstellungen → Sicherheit): Einmalcodes aus einer Authenticator-App (TOTP),
  dazu 8 Wiederherstellungscodes. Mit 2FA gilt der Key allein nirgends mehr – auch nicht als Bearer-Header.
  Beim Einschalten werden alle anderen Sitzungen und Claude-Verbindungen getrennt. Claude Code danach per
  OAuth verbinden: `claude mcp add --transport http --scope user todo https://<app>.fly.dev/mcp`, dann `/mcp`
  → Authentifizieren.
- **Überall abmelden** (Einstellungen → Sicherheit) beendet alle Browser-Sitzungen und OAuth-Verbindungen.
- Sitzungs-Cookies sind mit einem zufälligen Geheimnis signiert, das nur in der Datenbank liegt – aus dem Key
  allein lässt sich keins bauen. „Überall abmelden“, das Einschalten von 2FA und ein Key-Wechsel erzeugen ein neues.
- Bremse gegen Durchprobieren: 10 Fehlversuche je Adresse (IPv6: je /64-Netz) in 15 Minuten; falsche 2FA-Codes
  nach richtigem Key zählen zusätzlich über alle Adressen (5 in 15 Minuten).
- Anfragen sind auf 1 MB begrenzt (Uploads 60 MB), auch ohne `Content-Length`. Bilder, die sich nicht verkleinert
  entpacken lassen (PNG, WebP, GIF), werden über 12 Megapixel abgelehnt – die Maschine hat nur 256 MB.
- **Key wechseln** (`fly secrets set TODO_ACCESS_KEY=…`): Beim Start werden alle OAuth-Clients und -Tokens
  gelöscht, alle Cookies ungültig; 2FA und der gespeicherte LLM-Key werden zurückgesetzt (sie sind mit dem
  alten Key verschlüsselt).
- **Handy und Wiederherstellungscodes verloren:** `fly ssh console -a <app> -C todo-mcp-reset-2fa`.
- OAuth: PKCE Pflicht, Codes nur an `claude.ai`/`claude.com` und lokale Clients; die Freigabeseite verlangt
  immer Key (und Code) und zeigt das Ziel. Tokens werden nur als SHA-256-Hash gespeichert; Access-Tokens
  laufen nach 1 h ab, Refresh-Tokens (90 Tage) rotieren. Ungenutzte Client-Registrierungen werden begrenzt.
- Nach 10 Fehlversuchen pro IP ist der Login 15 Minuten gesperrt; Formulare fremder Seiten zählen nicht mit.
- Header: CSP (Hauptseite nur mit Hash des eigenen Skripts), HSTS, `frame-ancestors 'self'`/`X-Frame-Options: SAMEORIGIN` (keine fremden Seiten),
  `nosniff`, `Referrer-Policy`. Anfragen über 1 MB werden abgelehnt.

## Lokal starten

```sh
TODO_ACCESS_KEY=$(openssl rand -hex 32) uv run todo-mcp   # http://localhost:8000
```

Umgebungsvariablen: `TODO_ACCESS_KEY` (Pflicht, ≥ 24 Zeichen), `TODO_PUBLIC_URL` (Standard
`http://localhost:8000`), `TODO_DB_PATH` (Standard `data/todo.db`), `TODO_TIMEZONE` (Standard
`Europe/Berlin`), `PORT`.

## Deployment (Fly.io)

```sh
cp fly.toml.example fly.toml   # App-Name und TODO_PUBLIC_URL anpassen
fly apps create <app>
fly volumes create todo_data --region fra --size 1 -a <app>
fly secrets set TODO_ACCESS_KEY=$(openssl rand -hex 32) -a <app>
fly deploy --ha=false
```

Nur eine Maschine (SQLite auf dem Volume). Sie läuft durchgehend, damit Erinnerungen pünktlich
verschickt werden.

## Android-App & Benachrichtigungen

Die Website ist eine installierbare PWA: in Chrome auf Android öffnen, anmelden, Menü (⋮) →
„App installieren“. In der App über die Glocke Benachrichtigungen aktivieren.

Push-Nachrichten (Web Push mit VAPID; der Schlüssel wird beim ersten Start erzeugt und in der Datenbank
gespeichert):

- zur Fälligkeit jeder offenen Aufgabe mit Uhrzeit (verpasste werden bis 15 Minuten nachgeholt)
- um 20:00 Uhr ein Ausblick auf alles, was morgen fällig ist (nur wenn etwas ansteht)

## Verbinden

- **Claude Code:** `claude mcp add --transport http --scope user todo https://<app>.fly.dev/mcp --header "Authorization: Bearer <key>"`
- **claude.ai / Handy:** Einstellungen → Connectors → *Add custom connector* → URL `https://<app>.fly.dev/mcp`,
  dann *Connect* und den Key eingeben. Der Connector steht danach auch in der Handy-App zur Verfügung.

## MCP-Tools

`overview`, `list_tasks`, `get_task`, `list_projects`, `add_task`, `update_task`, `complete_tasks`, `delete_tasks`,
`order_day`, `link_drops`, `list_quests`, `add_quest`, `update_quest`, `start_focus`, `stop_focus`, `time_report`

## Lizenz

MIT, siehe [LICENSE](LICENSE).

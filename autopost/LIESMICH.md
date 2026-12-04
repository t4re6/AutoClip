# Autopost in der Cloud

Dieses Verzeichnis postet die Clips aus `clips/` automatisch auf TikTok und YouTube. Es läuft als GitHub-Action
alle 30 Minuten, auch wenn der PC aus ist.

**Wie es gerade steht:** [STATUS.md](STATUS.md)

## Warum es das braucht

Buffer nimmt im Gratis-Plan nur 10 geplante Posts pro Kanal an. Alles weitere muss nachgefüllt werden, sobald
Buffer etwas veröffentlicht hat. Das erledigt `cloud.py`: Es fragt Buffer ab, sieht nach, was veröffentlicht ist,
und plant den nächsten Clip aus dem Plan auf den nächsten freien Termin ein.

## Dateien

| Datei | Wer ändert sie | Inhalt |
|---|---|---|
| `postplan.json` | PC oder direkt hier | Reihenfolge und Texte aller Clips |
| `config.json` | PC oder direkt hier | Kanäle, Slots (`12:15`, `19:30` …), Vorrat, `aktiv` |
| `state.json` | nur `cloud.py` | welcher Clip wo eingeplant oder veröffentlicht ist. Nicht von Hand ändern |
| `STATUS.md` | nur `cloud.py` | derselbe Stand zum Lesen, mit Protokoll |
| `lauf.log` | nur `cloud.py` | Abbrüche (Key ungültig, Buffer oder GitHub nicht erreichbar) |
| `probe.txt` | nur `cloud.py` | Ergebnis der letzten Probe |
| `anstoss.txt` | wer einen Lauf auslösen will | Inhalt egal. Jede Änderung startet die Action sofort |
| `cloud.py` | | das Script |
| `../.github/workflows/autopost.yml` | | wann die Action läuft: Minute 11 und 41 jeder Stunde, dazu sofort bei jeder Änderung an `postplan.json`, `config.json` oder `anstoss.txt` |

Der Buffer-Key liegt als Secret `BUFFER_KEY` unter Settings → Secrets and variables → Actions. Er steht in keiner Datei.

## Regeln

- **Reihenfolge wie im Plan.** Fehlt ein einzelner Clip im Repo oder lehnt Buffer ihn ab, wird er zurückgestellt und
  später nachgeholt.
- **Serien bleiben am Stück.** Clips mit gleichem `serie`-Feld kommen direkt nacheinander. Eine Serie beginnt erst,
  wenn alle Teile im Repo liegen. Lässt sich mittendrin ein Teil nicht einplanen, wartet der Kanal, statt einen
  anderen Clip dazwischenzuschieben.
- **Nichts doppelt.** Jeder Clip wird pro Kanal genau einmal eingeplant. Der Stand wird nach jedem neuen Post sofort
  gespeichert.
- **Fällt ein Serienteil aus,** löscht das Script die späteren, noch nicht veröffentlichten Posts des Kanals und plant
  ab dem ausgefallenen Teil neu ein. So bleibt die Reihenfolge. Das geschieht einmal pro Clip und Kanal. Scheitert
  derselbe Teil nochmals, läuft die Serie ohne ihn weiter und der Teil steht in `STATUS.md` unter «Probleme».
- **Ein Einzelclip, der am Tageslimit von Buffer scheitert,** wird einmal hinten nachgeholt. Alle anderen abgelehnten
  Posts stehen mit dem Grund in `STATUS.md` unter «Probleme» und lassen sich über `nachholen` in `config.json`
  nochmals einplanen, siehe unten.

## YouTube: höchstens 2 Posts in 24 Stunden

Buffer veröffentlicht im Gratis-Plan pro YouTube-Kanal höchstens 2 Shorts in 24 Stunden. Gezählt wird gleitend, nicht
pro Kalendertag ([Buffer: Daily posting limits](https://support.buffer.com/articles/daily-posting-limits-kJ0JtpsdvD)).
Zwei Posts täglich zur immer gleichen Uhrzeit liegen genau auf dieser Grenze: Der Post von gestern 13:00 ist heute um
13:00 erst seit 24 Stunden draussen, auf die Sekunde. Weil Buffer bei YouTube 2 bis 6 Minuten bis zur Veröffentlichung
braucht, mal mehr und mal weniger, zählt er an manchen Tagen noch mit und der neue Post wird abgelehnt. So sind im
November 7 YouTube-Posts ausgefallen.

Darum hält `cloud.py` auf YouTube zum vorletzten Post 24 Stunden plus 15 Minuten Abstand. Die Posts rücken dadurch
jeden Tag eine Viertelstunde hinter den Slot (13:15, 13:30 … bis 14:30, abends 20:15 … 21:30). Danach wird ein Slot
ausgelassen und es geht wieder bei 13:00 und 20:00 los. Das ergibt 13 statt 14 YouTube-Posts pro Woche. TikTok ist
nicht betroffen und bleibt bei 12:15 und 19:30.

Stehen bei Buffer geplante YouTube-Posts, die diesen Abstand nicht haben (von Hand verschoben oder noch im alten
Takt eingeplant), löscht das Script sie und plant sie in gleicher Reihenfolge mit Abstand neu ein. Posts, die in
den nächsten 45 Minuten rausgehen, fasst es dabei nicht an. Am 04.12.2026 ist das einmal für 9 Posts geschehen.

Einstellen lässt sich das in `config.json`:

| Schlüssel | Wert | Bedeutung |
|---|---|---|
| `tageslimit` | `{"youtube": 2}` | Posts in 24 Stunden pro Kanal. Mit einem bezahlten Buffer-Plan (100 pro Tag) den Eintrag leeren: `{}` |
| `limit_puffer_min` | `15` | Sicherheitsabstand in Minuten |
| `slot_spielraum_min` | `90` | so weit darf ein Post hinter seinen Slot rücken, bevor der Slot ausgelassen wird |
| `umplanen` | `true` | darf das Script eigene, noch nicht veröffentlichte Posts löschen und neu einplanen (Abstand, Serien)? Mit `false` fasst es nichts an, was schon bei Buffer liegt |

## Wenn etwas nicht stimmt

Braucht etwas Aufmerksamkeit, endet der Lauf mit Fehler und GitHub schickt eine Mail (pro Ursache höchstens einmal
am Tag): Key ungültig, Kanal bei Buffer getrennt, Post von der Plattform abgelehnt, Vorrat fast leer.

| Meldung | Was tun |
|---|---|
| Secret `BUFFER_KEY` fehlt / Buffer lehnt den Key ab | neuen Key bei Buffer holen, Secret neu anlegen |
| Kanal ist nicht mehr verbunden | in Buffer den Kanal neu verbinden |
| im Repo fehlen Clips | Clips nach `clips/` hochladen (macht Claude oder `clips_hochladen.bat` auf dem PC) |
| Plan ist leer | neue Clips schneiden lassen |
| Clip lässt sich nicht einplanen | Datei prüfen (Format, Grösse) und neu hochladen, oder den Eintrag aus dem Plan nehmen |
| Post abgelehnt | Grund steht in `STATUS.md`. Serienteile und Limit-Ausfälle holt das Script einmal selbst nach, alles andere über `nachholen` |
| Umplanen ist stehen geblieben / heute schon zweimal umgeplant | in Buffer nachsehen, ob dort Posts von Hand verändert wurden |

## Von Hand

- **Pausieren:** in `config.json` `"aktiv": false` setzen. Buffer veröffentlicht weiter, was schon eingeplant ist.
- **Sofort laufen lassen:** Actions → Autopost → Run workflow. Mit `probe` wird nur nachgesehen, das Ergebnis steht
  dann in `probe.txt`. Oder `anstoss.txt` ändern und speichern. Steht dabei `[probe]` in der Commit-Nachricht, wird
  ebenfalls nur nachgesehen.
- **Reihenfolge ändern:** Einträge in `postplan.json` umstellen. Was schon bei Buffer liegt, bleibt, wie es ist.
- **Posting-Zeiten ändern:** `slots` in `config.json`. Gilt für alles, was ab dann eingeplant wird.
- **Abgelehnten Post nachholen:** in `config.json` eintragen, zum Beispiel `"nachholen": {"youtube": ["paradox-09"]}`.
  Der Clip wird auf diesem Kanal neu eingeplant: hinter allem, was schon bei Buffer liegt, und nie mitten in einer Serie.
  Pro Clip und Kanal höchstens zweimal. Der Eintrag darf danach stehen bleiben.

## Der PC

`autopost.py` im AutoVideo-Ordner gleicht Plan und Konfiguration mit diesem Verzeichnis ab, holt `STATUS.md` und
verschiebt veröffentlichte Clips nach `gepostet/`. Es spricht nie mit Buffer. Lief die Action über 75 Minuten nicht,
weil der Zeitplan von GitHub aussetzt, startet es sie von dort aus. Nötig ist der PC für das Posten nicht.

Der Zeitplan von GitHub ist nicht auf die Minute verlässlich: Läufe kommen verspätet, einzelne fallen aus, und ein
neu angelegter Zeitplan braucht manchmal Stunden, bis er anspringt. Für das Posten reicht ein Lauf alle paar Stunden,
der Vorrat bei Buffer deckt fünf Tage.

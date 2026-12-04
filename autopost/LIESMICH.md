# Autopost in der Cloud

Dieses Verzeichnis postet die Clips aus `clips/` automatisch auf TikTok und YouTube. Es läuft als GitHub-Action
alle 30 Minuten, auch wenn der PC aus ist.

**Wie es gerade steht:** [STATUS.md](STATUS.md)

## Warum es das braucht

Buffer nimmt im Gratis-Plan nur 10 geplante Posts pro Kanal an. Alles weitere muss nachgefüllt werden, sobald
Buffer etwas veröffentlicht hat. Das erledigt `cloud.py`: Es fragt Buffer ab, sieht nach, was veröffentlicht ist,
und plant den nächsten Clip aus dem Plan auf den nächsten freien Slot ein.

## Dateien

| Datei | Wer ändert sie | Inhalt |
|---|---|---|
| `postplan.json` | PC oder direkt hier | Reihenfolge und Texte aller Clips |
| `config.json` | PC oder direkt hier | Kanäle, Slots (`12:15`, `19:30` …), Vorrat, `aktiv` |
| `state.json` | nur `cloud.py` | welcher Clip wo eingeplant oder veröffentlicht ist. Nicht von Hand ändern |
| `STATUS.md` | nur `cloud.py` | derselbe Stand zum Lesen, mit Protokoll |
| `lauf.log` | nur `cloud.py` | Abbrüche (Key ungültig, Buffer oder GitHub nicht erreichbar) |
| `cloud.py` | | das Script |
| `../.github/workflows/autopost.yml` | | der Zeitplan der Action |

Der Buffer-Key liegt als Secret `BUFFER_KEY` unter Settings → Secrets and variables → Actions. Er steht in keiner Datei.

## Regeln

- **Reihenfolge wie im Plan.** Fehlt ein einzelner Clip im Repo oder lehnt Buffer ihn ab, wird er zurückgestellt und
  später nachgeholt.
- **Serien bleiben am Stück.** Clips mit gleichem `serie`-Feld kommen direkt nacheinander. Eine Serie beginnt erst,
  wenn alle Teile im Repo liegen. Lässt sich mittendrin ein Teil nicht einplanen, wartet der Kanal, statt einen
  anderen Clip dazwischenzuschieben.
- **Nichts doppelt.** Jeder Clip wird pro Kanal genau einmal eingeplant. Der Stand wird nach jedem neuen Post sofort
  gespeichert.
- **Fehlgeschlagene Posts werden nicht von selbst wiederholt.** Sie stehen in `STATUS.md` unter «Probleme».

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

## Von Hand

- **Pausieren:** in `config.json` `"aktiv": false` setzen. Buffer veröffentlicht weiter, was schon eingeplant ist.
- **Sofort laufen lassen:** Actions → Autopost → Run workflow. Mit `probe` wird nur nachgesehen, das Ergebnis steht
  dann in `probe.txt`.
- **Reihenfolge ändern:** Einträge in `postplan.json` umstellen. Was schon bei Buffer liegt, bleibt, wie es ist.
- **Posting-Zeiten ändern:** `slots` in `config.json`. Gilt für alles, was ab dann eingeplant wird.

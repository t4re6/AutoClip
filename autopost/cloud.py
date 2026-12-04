#!/usr/bin/env python3
"""AutoVideo Cloud-Autopost — laeuft als GitHub-Action im Repo t4re6/AutoClip, unabhaengig vom PC.

Buffer nimmt im Gratis-Plan nur 10 geplante Posts pro Kanal an. Dieses Script haelt den Vorrat voll:
Sobald Buffer etwas veröffentlicht hat, plant es den naechsten Clip aus dem Plan auf den naechsten
freien Slot ein.

Dateien im Repo:
  autopost/postplan.json   Reihenfolge und Texte (kommt vom PC, wird hier nur gelesen)
  autopost/config.json     Kanaele, Slots, Vorrat (kommt vom PC, wird hier nur gelesen)
  autopost/state.json      Stand: welcher Clip wo eingeplant oder veröffentlicht ist (schreibt nur dieses Script)
  autopost/STATUS.md       derselbe Stand zum Lesen, mit den letzten Meldungen
  autopost/lauf.log        Abbrueche (Key ungueltig, GitHub oder Buffer nicht erreichbar)
  clips/<name>.mp4         die Videos, Buffer holt sie ueber die oeffentliche Adresse

Regeln:
  - Plan-Reihenfolge. Teile mit gleichem "serie"-Feld werden nie uebersprungen: Laesst sich ein Teil nicht
    einplanen, wartet der Kanal, damit kein anderes Video dazwischen rutscht.
  - Nie doppelt: Ein Clip wird pro Kanal genau einmal eingeplant. Der Stand wird nach jedem neuen Post
    sofort gespeichert. Geht das Speichern schief, erkennt der naechste Lauf den Post am Slot und uebernimmt ihn.
  - Schlaegt etwas fehl, das Aufmerksamkeit braucht (Key ungueltig, Kanal getrennt, Post abgelehnt,
    Vorrat fast leer), endet der Lauf mit Fehler. GitHub schickt dann eine Mail. Pro Ursache hoechstens einmal am Tag.

MODUS (Umgebungsvariable): normal | probe (liest Buffer, plant nichts ein, schreibt autopost/probe.txt)
"""
import base64
import datetime as dt
import json
import math
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

VERSION = "2.6"
REPO = os.environ.get("GITHUB_REPOSITORY", "t4re6/AutoClip")
BRANCH = os.environ.get("AUTOPOST_BRANCH", "main")
GH_API = os.environ.get("AUTOPOST_API") or os.environ.get("GITHUB_API_URL", "https://api.github.com")
BUFFER_API = os.environ.get("AUTOPOST_BUFFER", "https://api.buffer.com")
RAW = os.environ.get("AUTOPOST_RAW", f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/") + "clips/"
MODUS = (os.environ.get("MODUS") or "normal").strip().lower()
DIR = "autopost"
OFFEN = ("scheduled", "sending")
TAGE = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]

ZAEHLT = ("scheduled", "sending", "sent")      # was bei Buffer fuers Tageslimit zaehlt

DEFAULT = {
    "vorrat": 10, "vorlauf_min": 20, "zeitzone": "Europe/Zurich", "aktiv": True, "alarm_unter": 4,
    "youtube_kategorie": {"*": "20"},
    # Buffer veroeffentlicht im Gratis-Plan hoechstens 2 YouTube-Shorts in 24 Stunden (gleitend, nicht pro Kalendertag).
    # Zwei Posts im festen 24-Stunden-Takt liegen genau auf der Grenze und scheitern deshalb immer wieder (gemessen:
    # Buffer braucht bei YouTube 2 bis 6 Minuten bis zur Veroeffentlichung, mal mehr, mal weniger). Darum haelt das
    # Script zum vorletzten Post 24 Stunden plus Puffer Abstand und rueckt dafuer bis `slot_spielraum_min` hinter
    # den Slot. Reicht das nicht, laesst es den Slot aus.
    "tageslimit": {"youtube": 2}, "limit_puffer_min": 15, "slot_spielraum_min": 90,
    # Darf das Script eigene, noch nicht veroeffentlichte Posts loeschen und neu einplanen? Es tut das in zwei Faellen:
    # geplante Posts halten den Abstand fuers Tageslimit nicht ein, oder ein Serienteil ist ausgefallen und die
    # Serie muss von diesem Teil an neu eingeplant werden, damit die Reihenfolge stimmt.
    "umplanen": True, "umplanen_schutz_min": 45,
}

CREATE = """mutation($input: CreatePostInput!){ createPost(input:$input){ __typename
 ... on PostActionSuccess { post { id status dueAt } }
 ... on InvalidInputError { message } ... on LimitReachedError { message }
 ... on UnexpectedError { message } ... on RestProxyError { message }
 ... on NotFoundError { message } ... on UnauthorizedError { message } } }"""

# Abfragen von neu nach alt. Die letzte ist die des alten PC-Scripts und hat nachweislich funktioniert.
POSTS = [
    ("seiten+text+fehler", """query($after: String){ posts(input:{organizationId:"%(org)s", filter:{channelIds:%(ids)s}}, first:100, after:$after) {
  edges { node { id status dueAt channelId externalLink text sentAt error { message rawError } } } pageInfo { hasNextPage endCursor } } }"""),
    ("seiten+text", """query($after: String){ posts(input:{organizationId:"%(org)s", filter:{channelIds:%(ids)s}}, first:100, after:$after) {
  edges { node { id status dueAt channelId externalLink text } } pageInfo { hasNextPage endCursor } } }"""),
    ("seiten", """query($after: String){ posts(input:{organizationId:"%(org)s", filter:{channelIds:%(ids)s}}, first:100, after:$after) {
  edges { node { id status dueAt channelId externalLink } } pageInfo { hasNextPage endCursor } } }"""),
    ("einfach", """query { posts(input:{organizationId:"%(org)s", filter:{channelIds:%(ids)s}}, first:100) {
  edges { node { id status dueAt channelId externalLink } } } }"""),
    ("ohne-filter", """query { posts(input:{organizationId:"%(org)s"}, first:100) {
  edges { node { id status dueAt channelId externalLink } } } }"""),
]

DELETE = "mutation($input: DeletePostInput!){ deletePost(input:$input){ __typename ... on DeletePostSuccess { id } } }"

CHANNELS = 'query { channels(input:{organizationId:"%s"}) { id service name isDisconnected } }'


class Schluss(RuntimeError):
    """Lauf abbrechen, Ursache melden (Key, Netzwerk, kaputte Dateien)."""


class BufferFehler(RuntimeError):
    pass


class Limit(BufferFehler):
    pass


ZEILEN = []          # alles, was der Lauf meldet
WICHTIG = []         # davon das, was ins Protokoll in STATUS.md gehoert


def log(msg, leise=False):
    line = f"{lokal(jetzt()):%d.%m. %H:%M}  {msg}"
    ZEILEN.append(line)
    if not leise:
        WICHTIG.append(line)
    print(line, flush=True)


# ---------------------------------------------------------------- Zeit

def jetzt():
    s = os.environ.get("AUTOPOST_JETZT")
    if s:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(dt.timezone.utc)
    return dt.datetime.now(dt.timezone.utc)


_ZONE = [None, "Europe/Zurich"]


def _sommerzeit(u):
    """EU-Regel als Reserve, falls keine Zeitzonendaten da sind: letzter Sonntag Maerz bis Oktober, 01:00 UTC."""
    def letzter_sonntag(jahr, monat):
        d = dt.datetime(jahr, monat, 31, 1, tzinfo=dt.timezone.utc)
        return d - dt.timedelta(days=(d.weekday() + 1) % 7)
    return letzter_sonntag(u.year, 3) <= u < letzter_sonntag(u.year, 10)


def lokal(u):
    """UTC (mit tzinfo) -> lokale Zeit ohne tzinfo."""
    if _ZONE[0] is None:
        try:
            from zoneinfo import ZoneInfo
            _ZONE[0] = ZoneInfo(_ZONE[1])
        except Exception:
            _ZONE[0] = False
    if _ZONE[0]:
        return u.astimezone(_ZONE[0]).replace(tzinfo=None)
    return (u + dt.timedelta(hours=2 if _sommerzeit(u) else 1)).replace(tzinfo=None)


def nach_utc(l):
    """Lokale Zeit ohne tzinfo -> UTC mit tzinfo."""
    if _ZONE[0] is None:
        lokal(jetzt())
    if _ZONE[0]:
        return l.replace(tzinfo=_ZONE[0]).astimezone(dt.timezone.utc)
    u = (l - dt.timedelta(hours=1)).replace(tzinfo=dt.timezone.utc)
    return u - dt.timedelta(hours=1) if _sommerzeit(u - dt.timedelta(hours=1)) else u


def iso(u):
    return u.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def von_iso(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def tag(l):
    return f"{TAGE[l.weekday()]} {l:%d.%m. %H:%M}"


def next_slot(slots, nach):
    day = nach.date()
    for _ in range(400):
        for s in sorted(slots):
            h, m = map(int, s.split(":"))
            t = dt.datetime.combine(day, dt.time(h, m))
            if t > nach:
                return t
        day += dt.timedelta(days=1)
    raise Schluss("kein Slot gefunden")


# ---------------------------------------------------------------- HTTP

def http(req, timeout=60, tries=3):
    last = None
    for n in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read()
            if code < 500 and code != 429:
                return code, body
            last = f"HTTP {code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = f"Netzwerk: {getattr(e, 'reason', e)}"
        if n + 1 < tries:
            time.sleep(float(os.environ.get("AUTOPOST_PAUSE", "4")) * (n + 1))
    raise Schluss(f"{urllib.parse.urlparse(req.full_url).netloc} nicht erreichbar ({last})")


def gh(method, path, body=None):
    token = os.environ.get("GITHUB_TOKEN", "")
    req = urllib.request.Request(GH_API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "AutoVideo-Cloud"})
    return http(req)


def qpath(p):
    return "/".join(urllib.parse.quote(x) for x in p.split("/"))


def gh_get(path):
    """Liefert (bytes, sha) oder (None, None)."""
    code, body = gh("GET", f"/repos/{REPO}/contents/{qpath(path)}?ref={BRANCH}")
    if code == 404:
        return None, None
    if code != 200:
        raise Schluss(f"{path} nicht lesbar (HTTP {code})")
    j = json.loads(body)
    if j.get("content"):
        return base64.b64decode(j["content"]), j["sha"]
    if not j.get("size"):
        return b"", j["sha"]
    code, body = gh("GET", f"/repos/{REPO}/git/blobs/{j['sha']}")       # Dateien ueber 1 MB
    if code != 200:
        raise Schluss(f"{path} nicht lesbar (HTTP {code})")
    return base64.b64decode(json.loads(body)["content"]), j["sha"]


def gh_put(path, data, message, sha):
    body = {"message": message, "content": base64.b64encode(data).decode(), "branch": BRANCH}
    if sha:
        body["sha"] = sha
    code, text = gh("PUT", f"/repos/{REPO}/contents/{qpath(path)}", body)
    if code not in (200, 201):
        raise Schluss(f"{path} nicht schreibbar (HTTP {code}): {text[:150]!r}")
    return json.loads(text)["content"]["sha"]


def clips_im_repo():
    code, body = gh("GET", f"/repos/{REPO}/git/trees/{BRANCH}?recursive=1")
    if code != 200:
        raise Schluss(f"Repo-Inhalt nicht lesbar (HTTP {code})")
    j = json.loads(body)
    if j.get("truncated"):
        return None                                   # dann einzeln ueber die Adresse pruefen
    return {x["path"][6:] for x in j["tree"] if x["type"] == "blob" and x["path"].startswith("clips/")}


def clip_erreichbar(name):
    req = urllib.request.Request(RAW + urllib.parse.quote(name), method="HEAD", headers={"User-Agent": "AutoVideo-Cloud"})
    try:
        return http(req, timeout=30, tries=2)[0] == 200
    except Schluss:
        return False


# ---------------------------------------------------------------- Buffer

def buffer(query, variables=None):
    key = (os.environ.get("BUFFER_KEY") or "").strip()
    if not key:
        raise Schluss("Secret BUFFER_KEY fehlt (Repo > Settings > Secrets and variables > Actions)")
    req = urllib.request.Request(BUFFER_API, method="POST",
                                 data=json.dumps({"query": query, "variables": variables or {}}).encode(),
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                          "User-Agent": "AutoVideo/2.0"})
    code, body = http(req, timeout=120)
    if code in (401, 403):
        raise Schluss(f"Buffer lehnt den Key ab (HTTP {code})")
    try:
        j = json.loads(body)
    except ValueError:
        raise BufferFehler(f"Buffer HTTP {code}: {body[:160]!r}")
    if j.get("errors"):
        raise BufferFehler(f"Buffer: {j['errors'][0].get('message')}")
    if not isinstance(j.get("data"), dict):
        raise BufferFehler(f"Buffer HTTP {code}: keine Daten")
    return j["data"]


def hole_posts(cfg, state, gesucht):
    """Posts der eigenen Kanaele. Liefert (liste, vollstaendig, hat_text).
    Blaettert, bis alle gesuchten IDs gefunden sind oder Buffer nichts mehr hat."""
    arg = {"org": cfg["organization_id"], "ids": json.dumps([k["id"] for k in cfg["kanaele"].values()])}
    merk = state.setdefault("meta", {}).get("abfrage")
    start = next((i for i, (n, _) in enumerate(POSTS) if n == merk), 0)
    fehler = None
    for i in list(range(start, len(POSTS))) + list(range(0, start)):
        name, q = POSTS[i]
        try:
            posts, after, voll = [], None, False
            for seite in range(60):
                data = buffer(q % arg, {"after": after} if "$after" in q else None)["posts"]
                posts += [e["node"] for e in data.get("edges", [])]
                info = data.get("pageInfo")
                if not info:
                    voll = len(data.get("edges", [])) < 100 and seite == 0
                    break
                if not info.get("hasNextPage"):
                    voll = True
                    break
                if gesucht <= {p["id"] for p in posts}:
                    break                             # alles Offene gefunden, aeltere Seiten braucht es nicht
                after = info.get("endCursor")
            if merk != name:
                state["meta"]["abfrage"] = name
                log(f"Buffer-Abfrage: Variante «{name}»", leise=True)
            mine = {k["id"] for k in cfg["kanaele"].values()}
            return [p for p in posts if p.get("channelId") in mine], voll, bool(re.search(r"\btext\b", q))
        except BufferFehler as e:
            fehler = e
            log(f"Buffer-Abfrage «{name}» geht nicht: {str(e)[:300]}", leise=True)
    raise Schluss(f"Buffer-Posts nicht abfragbar: {fehler}")


def diagnose(cfg, posts, stand=None):
    """Nur in der Probe: zeigt, was Buffer wirklich liefert (Reihenfolge, Felder, Filter). Aendert nichts."""
    STAND = stand or {}
    try:
        kan = {k["id"]: n for n, k in cfg["kanaele"].items()}
        zahl = {}
        for p in posts:
            key = (kan.get(p.get("channelId"), "?"), p.get("status"))
            zahl[key] = zahl.get(key, 0) + 1
        log("Diagnose: " + ", ".join(f"{k} {s}: {n}" for (k, s), n in sorted(zahl.items(), key=str)), leise=True)
        if posts:
            log(f"Diagnose: Reihenfolge der Antwort: erster {posts[0].get('dueAt')} ({posts[0].get('status')}), "
                f"letzter {posts[-1].get('dueAt')} ({posts[-1].get('status')})", leise=True)
        def typ(t):
            s = ""
            while t:
                s += {"NON_NULL": "!", "LIST": "[]"}.get(t.get("kind"), t.get("name") or "")
                t = t.get("ofType")
            return s
        T = "type { kind name ofType { kind name ofType { kind name ofType { kind name } } } }"
        q = buffer("{ __schema { queryType { fields { name args { name %s } } } } }" % T)
        f = [x for x in q["__schema"]["queryType"]["fields"] if x["name"] == "posts"]
        log("Diagnose: posts(" + ", ".join(f"{a['name']}: {typ(a['type'])}" for a in (f[0]["args"] if f else [])) + ")", leise=True)
        gesehen, offen = set(), ["PostsInput", "PostsFiltersInput", "Post", "PostSortInput", "PostStatus"]
        for a in (f[0]["args"] if f else []):
            n = typ(a["type"]).replace("!", "").replace("[]", "")
            if n and n not in offen:
                offen.insert(0, n)
        while offen and len(gesehen) < 9:
            name = offen.pop(0)
            if name in gesehen:
                continue
            gesehen.add(name)
            d = buffer('{ __type(name:"%s") { kind inputFields { name %s } fields { name } enumValues { name } } }' % (name, T)).get("__type")
            if not d:
                continue
            if d.get("inputFields"):
                log(f"Diagnose: {name} {{ " + ", ".join(f"{x['name']}: {typ(x['type'])}" for x in d["inputFields"]) + " }", leise=True)
                for x in d["inputFields"]:
                    n = typ(x["type"]).replace("!", "").replace("[]", "")
                    if n and n not in gesehen and n not in ("String", "Int", "Boolean", "ID", "Float", "DateTime") and ("Post" in n or "Sort" in n or "Filter" in n or "Status" in n):
                        offen.append(n)
            elif d.get("enumValues"):
                log(f"Diagnose: {name} = " + " | ".join(x["name"] for x in d["enumValues"]), leise=True)
            elif d.get("fields"):
                log(f"Diagnose: {name} hat Felder " + ", ".join(x["name"] for x in d["fields"]), leise=True)
        # Sortierschluessel und Fehlergrund abgelehnter Posts
        d = buffer('{ __type(name:"PostSortableKey") { kind enumValues { name } } }').get("__type") or {}
        log(f"Diagnose: PostSortableKey ({d.get('kind')}) = " + " | ".join(x["name"] for x in d.get("enumValues") or []), leise=True)
        pf = buffer('{ __type(name:"Post") { fields { name %s } } }' % T)["__type"]["fields"]
        et = [typ(x["type"]) for x in pf if x["name"] == "error"]
        log("Diagnose: Post.error: " + (et[0] if et else "gibt es nicht") + ", Post.sentAt: "
            + "".join(typ(x["type"]) for x in pf if x["name"] == "sentAt"), leise=True)
        auswahl = "error"
        if et:
            en = et[0].replace("!", "").replace("[]", "")
            ed = buffer('{ __type(name:"%s") { kind fields { name %s } } }' % (en, T)).get("__type") or {}
            if ed.get("fields"):
                einfach = [x["name"] for x in ed["fields"]
                           if typ(x["type"]).replace("!", "") in ("String", "Int", "Boolean", "ID", "Float", "DateTime")
                           or (x["type"].get("kind") == "ENUM" or (x["type"].get("ofType") or {}).get("kind") == "ENUM")]
                log(f"Diagnose: {en} hat Felder " + ", ".join(f"{x['name']}: {typ(x['type'])}" for x in ed["fields"]), leise=True)
                auswahl = "error { " + " ".join(einfach) + " }" if einfach else None
        if auswahl:
            q = ('query { posts(input:{organizationId:"%s", filter:{channelIds:%s, status:[error]}}, first:30) '
                 '{ edges { node { id status dueAt channelId %s } } } }') % (
                 cfg["organization_id"], json.dumps([k["id"] for k in cfg["kanaele"].values()]), auswahl)
            kurz_von = {p.get("id"): k for k, e in STAND.get("clips", {}).items() for p in e.values()}
            for e in buffer(q)["posts"]["edges"]:
                n = e["node"]
                log(f"Diagnose: abgelehnt {kan.get(n.get('channelId'), '?')} {kurz_von.get(n['id'], n['id'])} "
                    f"({(n.get('dueAt') or '')[:10]}): {json.dumps(n.get('error'), ensure_ascii=False)[:300]}", leise=True)
        # Wie puenktlich veroeffentlicht Buffer? (sentAt - dueAt in Sekunden, alt -> neu; X = abgelehnt)
        q = ('query { posts(input:{organizationId:"%s", filter:{channelIds:%s}}, first:100) '
             '{ edges { node { id status dueAt sentAt createdAt updatedAt channelId } } } }') % (
             cfg["organization_id"], json.dumps([k["id"] for k in cfg["kanaele"].values()]))
        nodes = [e["node"] for e in buffer(q)["posts"]["edges"]]
        for name in sorted(set(kan.values())):
            teile = []
            for n in sorted((n for n in nodes if kan.get(n.get("channelId")) == name and n.get("status") in ("sent", "error")),
                            key=lambda n: n.get("dueAt") or ""):
                if n["status"] == "error":
                    v = "X"
                    if n.get("updatedAt") and n.get("dueAt"):
                        v = f"X({(von_iso(n['updatedAt']) - von_iso(n['dueAt'])).total_seconds():.0f})"
                elif n.get("sentAt") and n.get("dueAt"):
                    v = f"{(von_iso(n['sentAt']) - von_iso(n['dueAt'])).total_seconds():.0f}"
                else:
                    v = "?"
                teile.append(f"{lokal(von_iso(n['dueAt'])):%d.%H}h:{v}" if n.get("dueAt") else v)
            log(f"Diagnose: {name} Verzug in s (Tag.Stunde:Sekunden): " + " ".join(teile), leise=True)
        # Was die API aendern kann (nur Namen und Eingaben, es wird nichts aufgerufen)
        m = buffer("{ __schema { mutationType { fields { name args { name %s } } } } }" % T)["__schema"]["mutationType"]["fields"]
        log("Diagnose: Mutationen: " + ", ".join(x["name"] for x in m), leise=True)
        R = "kind name possibleTypes { name } fields { name }"
        mt = buffer("{ __schema { mutationType { fields { name type { kind name ofType { kind name } } } } } }")["__schema"]["mutationType"]["fields"]
        for x in mt:
            if x["name"] in ("deletePost", "editPost", "createPost"):
                rn = x["type"].get("name") or (x["type"].get("ofType") or {}).get("name")
                d = buffer('{ __type(name:"%s") { %s } }' % (rn, R)).get("__type") or {}
                log(f"Diagnose: {x['name']} liefert {rn} ({d.get('kind')}): "
                    + ", ".join(y["name"] for y in (d.get("possibleTypes") or d.get("fields") or [])), leise=True)
                for y in d.get("possibleTypes") or []:
                    if "Success" in y["name"] or "Delete" in y["name"]:
                        e = buffer('{ __type(name:"%s") { fields { name %s } } }' % (y["name"], T)).get("__type") or {}
                        log(f"Diagnose: {y['name']} {{ " + ", ".join(f"{z['name']}: {typ(z['type'])}" for z in e.get("fields") or []) + " }", leise=True)
        for x in m:
            if "ost" in x["name"] and any(w in x["name"].lower() for w in ("update", "edit", "delete", "remove", "schedul", "move", "retry")):
                for a in x["args"]:
                    n = typ(a["type"]).replace("!", "").replace("[]", "")
                    d = buffer('{ __type(name:"%s") { inputFields { name %s } } }' % (n, T)).get("__type") or {}
                    log(f"Diagnose: {x['name']}({a['name']}: {typ(a['type'])}) {{ "
                        + ", ".join(f"{y['name']}: {typ(y['type'])}" for y in d.get("inputFields") or []) + " }", leise=True)
    except Exception as e:                                                    # Diagnose darf die Probe nie kippen
        log(f"Diagnose unvollständig: {type(e).__name__}: {str(e)[:200]}", leise=True)


def delete_post(post_id):
    res = buffer(DELETE, {"input": {"id": post_id}})["deletePost"]
    if res.get("__typename") != "DeletePostSuccess":
        raise BufferFehler(f"Buffer löscht den Post nicht ({res.get('__typename')})")


def create_post(channel_id, text, due_utc, video_url, metadata=None):
    inp = {"channelId": channel_id, "text": text, "mode": "customScheduled",
           "schedulingType": "automatic", "dueAt": due_utc, "assets": [{"video": {"url": video_url}}]}
    if metadata:
        inp["metadata"] = metadata
    res = buffer(CREATE, {"input": inp})["createPost"]
    typ = res.get("__typename")
    if typ == "PostActionSuccess":
        return res["post"]
    if typ == "LimitReachedError":
        raise Limit(res.get("message") or "Limit erreicht")
    if typ == "UnauthorizedError":
        raise Schluss(f"Buffer lehnt den Key ab ({res.get('message')})")
    raise BufferFehler(f"{typ}: {res.get('message')}")


# ---------------------------------------------------------------- Plan und Stand

def repo_name(item):
    return item.get("repo") or f"{item['kurz']}.mp4"


def kategorie(cfg, kurz):
    for prefix, cat in cfg["youtube_kategorie"].items():
        if prefix != "*" and kurz.startswith(prefix):
            return cat
    return cfg["youtube_kategorie"].get("*", "24")


def payload(cfg, item, kanal):
    if kanal == "tiktok":
        return item["tiktok"], None
    title = item["yt_titel"]
    if "#shorts" not in title.lower():
        title = f"{title} #shorts"
    if len(title) > 100:
        title = item["yt_titel"][:100]
    desc = item.get("yt_beschreibung") or "#shorts"
    return desc, {"youtube": {"title": title, "categoryId": kategorie(cfg, item["kurz"]),
                              "privacy": "public", "madeForKids": False, "notifySubscribers": True}}


def norm(s):
    return " ".join((s or "").split())


def grund(err):
    """Fehlermeldung von Buffer in einem kurzen Satz."""
    if not isinstance(err, dict):
        return str(err)[:160]
    roh = " ".join(str(err.get(k) or "") for k in ("message", "rawError"))
    m = re.search(r"limit of (\d+) posts? per 24 hours", roh)
    if m or "daily posting limit" in roh.lower():
        return f"Tageslimit von Buffer erreicht ({m.group(1) + ' Posts' if m else 'zu viele Posts'} in 24 Stunden)"
    return " ".join((err.get("message") or err.get("rawError") or "ohne Angabe").split())[:160]


def zeitpunkt(p):
    """Wann ein Post bei Buffer fuers Tageslimit zaehlt: geplante Zeit, bei veroeffentlichten die spaetere von beiden."""
    z = von_iso(p["dueAt"])
    if p.get("sentAt"):
        try:
            z = max(z, von_iso(p["sentAt"]))
        except ValueError:
            pass
    return z


def termin(slots, nach, zeiten, limit, fenster, spielraum):
    """Naechster Termin nach `nach` (lokale Zeit). Ohne Tageslimit der naechste Slot. Mit Tageslimit duerfen im
    Fenster vor dem Termin hoechstens limit-1 Posts liegen: dafuer rueckt er bis `spielraum` Minuten hinter den
    Slot, sonst wird der Slot ausgelassen. Spaetere, schon feststehende Posts duerfen durch den neuen Termin
    ebenfalls nicht ueber das Limit kommen."""
    anker = next_slot(slots, nach)
    if not limit:
        return anker
    zs = sorted(zeiten)
    for _ in range(400):
        t0 = t = nach_utc(anker)
        for _ in range(50):
            im = [z for z in zs if t - fenster < z <= t]
            if len(im) < limit:
                break
            t = im[len(im) - limit] + fenster
        schub = max(0, math.ceil((t - t0).total_seconds() / 300) * 5)        # auf volle fuenf Minuten
        if schub <= spielraum:
            t = t0 + dt.timedelta(minutes=schub)
            spaeter = [u for u in zs if t < u < t + fenster]
            if all(sum(1 for z in zs if u - fenster < z < u) + 1 < limit for u in spaeter):
                return anker + dt.timedelta(minutes=schub)
        anker = next_slot(slots, anker)
    raise Schluss("kein Termin gefunden, der das Tageslimit einhält")


class Lauf:
    def __init__(self):
        self.alarme = []          # (schluessel, text)
        self.fehlend = []         # Clips, die im Repo fehlen
        self.geaendert = False
        self.state_sha = None
        self.state = None
        self.probe = []           # in Probe und Pause nur gedachte Eintraege
        self.im_repo = None       # Namen der Clips im Repo (None: unbekannt)

    def alarm(self, key, text):
        """Vormerken; gemeldet wird am Ende des Laufs, pro Ursache hoechstens einmal am Tag."""
        if key not in [k for k, _ in self.alarme]:
            self.alarme.append((key, text))

    def speichern(self, grund):
        if MODUS != "normal":
            return
        self.state.setdefault("meta", {})["zeit"] = f"{lokal(jetzt()):%Y-%m-%d %H:%M}"
        data = json.dumps(self.state, ensure_ascii=False, indent=1).encode("utf-8")
        self.state_sha = gh_put(f"{DIR}/state.json", data, f"stand: {grund}", self.state_sha)
        self.geaendert = False


def nachholen(L, cfg):
    """Abgelehnte Posts, die laut Konfiguration (`nachholen`) nochmals raus sollen: Der Eintrag kommt aus dem Stand,
    danach plant das Auffuellen den Clip in Plan-Reihenfolge neu ein. Hoechstens zweimal pro Clip und Kanal."""
    merk = L.state["meta"].setdefault("nachgeholt", {})
    for kanal, liste in (cfg.get("nachholen") or {}).items():
        for kurz in liste or []:
            p = L.state["clips"].get(kurz, {}).get(kanal)
            if not p or p.get("status") not in ("error", "fehlt"):
                continue
            key = f"{kurz}:{kanal}"
            if len(merk.get(key, [])) >= 2:
                continue
            merk.setdefault(key, []).append({k: p[k] for k in ("id", "dueAt", "status", "fehler") if p.get(k)})
            del L.state["clips"][kurz][kanal]
            if not L.state["clips"][kurz]:
                del L.state["clips"][kurz]
            L.geaendert = True
            wann = f" (war am {lokal(von_iso(p['dueAt'])):%d.%m.} nicht veröffentlicht)" if p.get("dueAt") else ""
            log(f"{kanal}: {kurz} wird nachgeholt{wann}")
    if not merk:
        del L.state["meta"]["nachgeholt"]


def sync(L, cfg, posts, voll):
    """Status der eigenen Posts aus Buffer nachziehen."""
    by_id = {p["id"]: p for p in posts}
    im_umbau = {i for ids in L.state["meta"].get("umbau_offen", {}).values() for i in ids}
    for kurz, entry in L.state["clips"].items():
        for kanal, p in entry.items():
            n = by_id.get(p.get("id"))
            if n is None:
                if voll and p.get("status") in OFFEN and p.get("id") not in im_umbau:
                    p["status"] = "fehlt"
                    L.geaendert = True
                    L.alarm(f"fehlt:{kurz}:{kanal}", f"{kurz} ist bei Buffer auf {kanal} nicht mehr zu finden (gelöscht?)")
                continue
            if n.get("dueAt") and n["dueAt"] != p.get("dueAt") and n["status"] in OFFEN:
                p["dueAt"] = n["dueAt"]
                L.geaendert = True
                log(f"{kanal}: {kurz} wurde in Buffer verschoben auf {tag(lokal(von_iso(n['dueAt'])))}")
            if n["status"] == "error" and n.get("error") and not p.get("fehler"):
                p["fehler"] = grund(n["error"])
                L.geaendert = True
            if n["status"] == "sent" and n.get("sentAt") and p.get("sentAt") != n["sentAt"]:
                p["sentAt"] = n["sentAt"]
                L.geaendert = True
            if n["status"] != p.get("status"):
                p["status"] = n["status"]
                L.geaendert = True
                if n.get("externalLink"):
                    p["url"] = n["externalLink"]
                if n["status"] == "error":
                    L.alarm(f"error:{kurz}:{kanal}", f"{kanal} hat {kurz} abgelehnt"
                            + (f": {p['fehler']}" if p.get("fehler") else ", in Buffer nachsehen"))
                elif n["status"] == "sent":
                    log(f"{kanal}: veröffentlicht — {kurz}  {p.get('url', '')}")
                else:
                    log(f"{kanal}: {kurz} ist jetzt «{n['status']}»")
            elif n["status"] == "sent" and n.get("externalLink") and not p.get("url"):
                p["url"] = n["externalLink"]
                L.geaendert = True


def erster_verstoss(L, cfg, kanal, kc, posts, schutz):
    """Erster eigener geplanter Post (Zeit), vor dem im 24-Stunden-Fenster schon so viele Posts liegen, wie das
    Tageslimit erlaubt. Gerechnet wird mit den geplanten Zeiten und zwei Dritteln des Puffers, damit ein Post,
    den das Script selbst mit vollem Puffer eingeplant hat, nie als Verstoss gilt."""
    limit = (cfg.get("tageslimit") or {}).get(kanal)
    if not limit:
        return None
    pruef = dt.timedelta(hours=24, minutes=cfg["limit_puffer_min"] * 2 / 3)
    eigene = {p.get("id") for e in L.state["clips"].values() for p in e.values()}
    alle = [(von_iso(e[kanal]["dueAt"]), e[kanal].get("status") in OFFEN) for e in L.state["clips"].values()
            if e.get(kanal, {}).get("dueAt") and e[kanal].get("status") in ZAEHLT]
    alle += [(von_iso(p["dueAt"]), False) for p in posts if p.get("channelId") == kc["id"] and p.get("id") not in eigene
             and p.get("dueAt") and p.get("status") in ZAEHLT]
    alle.sort(key=lambda x: x[0])
    for i, (t, eigen_geplant) in enumerate(alle):
        if eigen_geplant and t > schutz and sum(1 for z, _ in alle[:i] if t - pruef < z) >= limit:
            return t
    return None


def umplanen(L, cfg, plan, posts, voll):
    """Eigene geplante Posts bei Buffer loeschen, damit das Auffuellen sie gleich danach richtig neu einplant.
    Anlass 1: Ein Serienteil ist ausgefallen. Dann kommen alle spaeteren Posts des Kanals weg und der Teil wird
    einmal nachgeholt, die Serie bleibt in der Reihenfolge. Ein Einzelclip, der am Tageslimit scheiterte, wird
    einmal hinten nachgeholt, ohne etwas zu loeschen.
    Anlass 2: Geplante Posts halten den Abstand fuers Tageslimit nicht ein (im alten 24-Stunden-Takt eingeplant
    oder von Hand verschoben).
    Geloescht wird von hinten nach vorn. Vorher steht im Stand, welche Posts dran sind (`umbau_offen`), und nach
    jedem Post wird gespeichert: Bricht es mittendrin ab, raeumt der naechste Lauf auf und nichts geht verloren."""
    if not cfg.get("umplanen", True):
        return
    scharf = cfg["aktiv"] and MODUS == "normal"
    if not scharf and MODUS == "normal":
        return                                        # pausiert: nichts anfassen
    now = jetzt()
    schutz = now + dt.timedelta(minutes=cfg["umplanen_schutz_min"])
    meta = L.state["meta"]
    heute = f"{lokal(now):%Y-%m-%d}"
    index = {x["kurz"]: i for i, x in enumerate(plan)}
    clips = L.state["clips"]
    by_id = {p["id"]: p for p in posts}

    def raus(kurz, kanal):
        del clips[kurz][kanal]
        if not clips[kurz]:
            del clips[kurz]
        L.geaendert = True

    for kanal, kc in cfg["kanaele"].items():
        # Aufraeumen nach einem abgebrochenen Lauf: bei Buffer schon geloescht, im Stand noch eingetragen
        merk = meta.get("umbau_offen", {}).get(kanal, [])
        if scharf:
            for pid in list(merk):
                kurz = next((k for k, e in clips.items() if e.get(kanal, {}).get("id") == pid), None)
                if kurz is None or (pid in by_id and by_id[pid].get("status") not in OFFEN):
                    merk.remove(pid)                  # schon ausgetragen, oder inzwischen veroeffentlicht
                elif pid not in by_id and voll:
                    raus(kurz, kanal)
                    merk.remove(pid)
                    log(f"{kanal}: {kurz} war schon gelöscht, wird neu eingeplant", leise=True)
        ab, grund, wiederholen = None, None, []
        for kurz in [k for k, e in clips.items() if e.get(kanal, {}).get("status") == "error"]:
            p = clips[kurz][kanal]
            if kurz not in index or not p.get("dueAt") or von_iso(p["dueAt"]) < now - dt.timedelta(hours=36):
                continue                              # nur frisch ausgefallene Posts, alte bleiben, wie sie sind
            item, key = plan[index[kurz]], f"{kurz}:{kanal}"
            am_limit = "Tageslimit" in (p.get("fehler") or "")
            if meta.get("nachgeholt", {}).get(key) or not (item.get("serie") or am_limit):
                continue                              # schon einmal nachgeholt, oder Einzelclip mit anderem Grund
            wiederholen.append((kurz, p))
            if item.get("serie"):
                t = von_iso(p["dueAt"])
                if ab is None or t < ab:
                    ab, grund = t, f"{kurz} ausgefallen ist: Die Serie «{item['serie']}» wird ab diesem Teil neu eingeplant"
        v = erster_verstoss(L, cfg, kanal, kc, posts, schutz)
        if v is not None and (ab is None or v < ab):
            ab, grund = v, grund or "der Abstand fürs Tageslimit von Buffer fehlt"
        opfer = []
        if ab is not None:
            opfer = sorted(((von_iso(p["dueAt"]), kurz, p) for kurz, e in clips.items() for k, p in e.items()
                            if k == kanal and p.get("status") in OFFEN and p.get("id") and p.get("dueAt")
                            and von_iso(p["dueAt"]) >= ab and von_iso(p["dueAt"]) > schutz), key=lambda x: x[0], reverse=True)
        ok = True
        if opfer:
            zaehler = meta.get("umgeplant", {}).get(kanal) or {"tag": "", "n": 0}
            neu_heute = not any(p["id"] in merk for _, _, p in opfer)          # Fortsetzung zaehlt nicht neu
            if neu_heute and zaehler["tag"] == heute and zaehler["n"] >= 2:
                L.alarm(f"umplanen:{kanal}", f"{kanal}: heute schon zweimal umgeplant und es reicht nicht (weil {grund}). In Buffer nachsehen")
                continue
            erster = tag(lokal(opfer[-1][0]))
            if not scharf:
                log(f"[probe] {kanal}: würde {len(opfer)} Posts ab {erster} neu einplanen, weil {grund}", leise=True)
            else:
                log(f"{kanal}: plane {len(opfer)} Posts ab {erster} neu ein, weil {grund}")
                if neu_heute:
                    meta.setdefault("umgeplant", {})[kanal] = {"tag": heute, "n": (zaehler["n"] if zaehler["tag"] == heute else 0) + 1}
                merk = meta.setdefault("umbau_offen", {}).setdefault(kanal, merk)
                merk += [p["id"] for _, _, p in opfer if p["id"] not in merk]
                L.speichern(f"{kanal}: {len(opfer)} Posts werden umgeplant")       # erst merken, dann loeschen
            for _, kurz, p in opfer:
                if scharf:
                    try:
                        delete_post(p["id"])
                    except BufferFehler as e:
                        ok = False
                        log(f"{kanal}: {kurz} liess sich nicht löschen ({e}), das Umplanen hört hier auf")
                        L.alarm(f"umplanen:{kanal}", f"{kanal}: Umplanen ist bei {kurz} stehen geblieben ({e})")
                        break
                    merk.remove(p["id"])
                raus(kurz, kanal)
                posts[:] = [q for q in posts if q.get("id") != p["id"]]
                if scharf:
                    log(f"{kanal}: gelöscht zum Umplanen — {kurz} ({tag(lokal(von_iso(p['dueAt'])))})", leise=True)
                    L.speichern(f"{kurz} auf {kanal} zum Umplanen geloescht")
        if scharf and merk:                           # vorgemerkt bleibt nur, was jetzt noch zu loeschen waere
            rest = {p["id"] for _, _, p in opfer}
            merk[:] = [pid for pid in merk if pid in rest]
        if "umbau_offen" in meta:
            if not meta["umbau_offen"].get(kanal):
                meta["umbau_offen"].pop(kanal, None)
            if not meta["umbau_offen"]:
                del meta["umbau_offen"]
        if ok:
            for kurz, p in wiederholen:                 # erst jetzt: vorher stuende der Teil hinter den spaeteren
                meta.setdefault("nachgeholt", {}).setdefault(f"{kurz}:{kanal}", []).append(
                    dict({k: p[k] for k in ("id", "dueAt", "status", "fehler") if p.get(k)}, von_selbst=True))
                raus(kurz, kanal)
                log(f"{kanal}: {kurz} wird einmal nachgeholt" + (f" ({p['fehler']})" if p.get("fehler") else ""),
                    leise=not scharf)


def naechster(L, plan, kanal, skip, im_repo):
    """Der Clip, der auf diesem Kanal als Naechstes dran ist: (item, laufende_serie) oder (None, None).
    Eine angefangene Serie wird zuerst zu Ende gebracht, davor kommt kein anderer Clip.
    Eine neue Serie beginnt erst, wenn alle ihre Teile im Repo liegen."""
    clips = L.state["clips"]
    index = {x["kurz"]: i for i, x in enumerate(plan)}
    letzter = None
    for kurz, e in clips.items():
        p = e.get(kanal)
        if p and p.get("dueAt") and kurz in index:
            d = von_iso(p["dueAt"])
            if letzter is None or d > letzter[0]:
                letzter = (d, kurz)
    if letzter:
        s = plan[index[letzter[1]]].get("serie")
        if s:
            for x in plan:
                if x.get("serie") == s and kanal not in clips.get(x["kurz"], {}):
                    return x, s
    for x in plan:
        if kanal in clips.get(x["kurz"], {}) or x["kurz"] in skip:
            continue
        s = x.get("serie")
        if s and im_repo is not None:
            teile = [y for y in plan if y.get("serie") == s and kanal not in clips.get(y["kurz"], {})]
            fehl = [y["kurz"] for y in teile if repo_name(y) not in im_repo]
            if fehl:
                L.fehlend += fehl
                skip.update(y["kurz"] for y in teile)
                continue
        return x, None
    return None, None


def kommende(L, plan, kanal, n):
    """Die naechsten n Clips, die auf diesem Kanal eingeplant werden, in der Reihenfolge des Scripts
    (Serien am Stueck, Nachzuegler danach). Liefert (namen, anzahl_offen). Aendert nichts."""
    echt = L.state["clips"]
    offen = sum(1 for x in plan if kanal not in echt.get(x["kurz"], {}))
    L.state["clips"] = {k: dict(e) for k, e in echt.items()}
    fehlend = list(L.fehlend)
    try:
        namen, spaet = [], dt.datetime(2999, 1, 1, tzinfo=dt.timezone.utc)
        for i in range(n):
            item, _ = naechster(L, plan, kanal, set(), L.im_repo)
            if item is None:
                break
            namen.append(item["kurz"])
            L.state["clips"].setdefault(item["kurz"], {})[kanal] = {"id": None, "status": "probe", "dueAt": iso(spaet + dt.timedelta(minutes=i))}
        return namen, offen
    finally:
        L.state["clips"] = echt
        L.fehlend[:] = fehlend


def fuellen(L, cfg, plan, posts, voll, hat_text, im_repo):
    """Freie Plaetze pro Kanal fuellen. Liefert die Zahl neuer Posts."""
    now = lokal(jetzt())
    heute = f"{now:%Y-%m-%d}"
    neu = 0
    eigene = {p.get("id") for e in L.state["clips"].values() for p in e.values()}
    versuche = L.state["meta"].setdefault("fehlversuche", {})
    for kanal, kc in cfg["kanaele"].items():
        mine = [p for e in L.state["clips"].values() for k, p in e.items() if k == kanal]
        bei_buffer = [p for p in posts if p.get("channelId") == kc["id"] and p.get("status") in OFFEN]
        n_offen = len(bei_buffer) if voll else max(len(bei_buffer), sum(1 for p in mine if p.get("status") in OFFEN))
        frei = cfg["vorrat"] - n_offen
        # geplante Posts, die Buffer kennt, der Stand aber nicht: Slot -> Post
        fremd = {von_iso(p["dueAt"]): p for p in bei_buffer if p["id"] not in eigene and p.get("dueAt")}
        letzte = max([lokal(von_iso(p["dueAt"])) for p in mine if p.get("dueAt")] + [now])
        blockiert, skip = None, set()
        limit = (cfg.get("tageslimit") or {}).get(kanal)
        fenster = dt.timedelta(hours=24, minutes=cfg["limit_puffer_min"])
        zeiten = [zeitpunkt(p) for p in mine if p.get("dueAt") and p.get("status") in ZAEHLT]
        frueh = lambda: max(letzte, now + dt.timedelta(minutes=cfg["vorlauf_min"]))

        def fremde_zeiten():
            """Posts, die Buffer auf dem Kanal kennt, der Stand aber nicht (von Hand eingeplant): zaehlen fuers Limit mit."""
            return [zeitpunkt(p) for p in posts if p.get("channelId") == kc["id"] and p.get("id") not in eigene
                    and p.get("dueAt") and p.get("status") in ZAEHLT]

        def aussetzen(item, serie, grund):
            """Clip lässt sich gerade nicht einplanen. Liefert True, wenn der Kanal deshalb warten muss."""
            if serie:                                 # mitten in einer Serie: nie ueberspringen
                return (item["kurz"], grund)
            skip.update(y["kurz"] for y in plan if item.get("serie") and y.get("serie") == item["serie"])
            skip.add(item["kurz"])
            return None

        for _ in range(len(plan) + 5):
            if frei <= 0 and not fremd:
                break
            item, serie = naechster(L, plan, kanal, skip, im_repo)
            if item is None:
                break
            kurz, name = item["kurz"], repo_name(item)
            if im_repo is not None and name not in im_repo:
                L.fehlend.append(kurz)
                blockiert = aussetzen(item, serie, f"{kurz} fehlt im Repo (Serie «{serie}»)")
                if blockiert:
                    break
                continue
            text, meta = payload(cfg, item, kanal)
            # naechster Slot; liegt dort schon ein Post, den der Stand nicht kennt, wird er uebernommen oder umgangen
            uebernommen = False
            while True:
                # ohne die fremden Posts gerechnet: so kommt derselbe Termin heraus wie in dem Lauf, der den Post angelegt hat
                due = termin(kc["slots"], frueh(), zeiten, limit, fenster, cfg["slot_spielraum_min"])
                f = fremd.get(nach_utc(due))
                if f is None:
                    break
                letzte = due
                if not hat_text or norm(f.get("text")) == norm(text):
                    del fremd[nach_utc(due)]
                    L.state["clips"].setdefault(kurz, {})[kanal] = {"id": f["id"], "status": f["status"], "dueAt": f["dueAt"]}
                    eigene.add(f["id"])
                    zeiten.append(nach_utc(due))
                    log(f"{kanal}: {kurz} lag schon bei Buffer ({tag(due)}), in den Stand übernommen")
                    L.speichern(f"{kurz} uebernommen")
                    uebernommen = True
                    break
            if uebernommen:
                continue
            if limit:
                fz = fremde_zeiten()
                if fz:
                    due = termin(kc["slots"], frueh(), zeiten + fz, limit, fenster, cfg["slot_spielraum_min"])
            if frei <= 0:
                break
            if not cfg["aktiv"] or MODUS != "normal":
                log(f"[{'probe' if MODUS != 'normal' else 'pausiert'}] {kanal}: würde einplanen {tag(due)} — {kurz}", leise=True)
                L.state["clips"].setdefault(kurz, {})[kanal] = {"id": None, "status": "probe", "dueAt": iso(nach_utc(due))}
                L.probe.append((kurz, kanal))
                zeiten.append(nach_utc(due))
                letzte, frei = due, frei - 1
                continue
            key = f"{kurz}:{kanal}"
            v = versuche.get(key) or {"n": 0, "tag": ""}
            if v["n"] >= 5 and v["tag"] == heute:     # nach fuenf Ablehnungen nur noch ein Versuch pro Tag
                blockiert = aussetzen(item, serie, f"{kurz} wurde {v['n']}-mal abgelehnt (Serie «{serie}»)")
                if blockiert:
                    break
                continue
            if not clip_erreichbar(name):
                L.fehlend.append(kurz)
                blockiert = aussetzen(item, serie, f"{kurz} ist unter der Clip-Adresse noch nicht abrufbar")
                if blockiert:
                    break
                continue
            try:
                post = create_post(kc["id"], text, iso(nach_utc(due)), RAW + urllib.parse.quote(name), meta)
            except Limit as e:
                log(f"{kanal}: Buffer nimmt nichts mehr an ({e})")
                break
            except BufferFehler as e:
                v = versuche[key] = {"n": v["n"] + 1, "tag": heute}
                log(f"{kanal}: konnte {kurz} nicht einplanen ({v['n']}. Versuch): {e}")
                if v["n"] == 5:
                    L.alarm(f"abgelehnt:{key}", f"{kurz} lässt sich auf {kanal} nicht einplanen: {e}")
                blockiert = aussetzen(item, serie, f"{kurz} liess sich nicht einplanen")
                if blockiert:
                    break
                continue
            versuche.pop(key, None)
            L.state["clips"].setdefault(kurz, {})[kanal] = {"id": post["id"], "status": post.get("status", "scheduled"),
                                                            "dueAt": post.get("dueAt") or iso(nach_utc(due))}
            eigene.add(post["id"])
            log(f"{kanal}: eingeplant {tag(due)} — {kurz}")
            L.speichern(f"{kurz} auf {kanal} eingeplant")
            zeiten.append(nach_utc(due))
            letzte, frei, neu = due, frei - 1, neu + 1
        # Vorrat pruefen
        stand = sum(1 for e in L.state["clips"].values() for k, p in e.items() if k == kanal and p.get("status") in OFFEN)
        rest = sum(1 for x in plan if kanal not in L.state["clips"].get(x["kurz"], {}))
        if cfg["aktiv"] and MODUS == "normal" and stand < cfg["alarm_unter"]:
            if blockiert:
                L.alarm(f"blockiert:{blockiert[0]}", f"Nur noch {stand} Posts auf {kanal} geplant: {blockiert[1]}")
            elif rest == 0:
                if stand > 0:                         # solange noch etwas laeuft; danach steht es in STATUS.md
                    L.alarm("leer", f"Nur noch {stand} Posts geplant und der Plan ist leer, neue Clips nötig")
            elif frei > 0 and L.fehlend:
                L.alarm("fehlend", f"Nur noch {stand} Posts auf {kanal} geplant, im Repo fehlen Clips: "
                                   + ", ".join(sorted(set(L.fehlend))[:8]))
            elif frei > 0:
                L.alarm(f"vorrat:{kanal}", f"{kanal}: nur noch {stand} Posts geplant, Auffüllen klappt nicht")
        elif blockiert:
            log(f"{kanal}: wartet — {blockiert[1]}", leise=True)
    # Probe-Eintraege wieder entfernen, sie gehoeren nicht in den Stand
    for kurz, kanal in L.probe:
        L.state["clips"][kurz].pop(kanal, None)
        if not L.state["clips"][kurz]:
            del L.state["clips"][kurz]
    return neu


# ---------------------------------------------------------------- Bericht

NAME = {"tiktok": "TikTok", "youtube": "YouTube"}


def status_md(L, cfg, plan, protokoll=()):
    clips, thema = L.state["clips"], {x["kurz"]: x.get("thema") or x.get("yt_titel", "") for x in plan}
    kan = list(cfg["kanaele"])
    name = lambda k: NAME.get(k, k.capitalize())
    now = lokal(jetzt())
    gepl = {}
    for kurz, e in clips.items():
        for k, p in e.items():
            if p.get("status") in OFFEN and p.get("dueAt"):
                gepl.setdefault(kurz, {})[k] = lokal(von_iso(p["dueAt"]))
    offen = [x for x in plan if any(k not in clips.get(x["kurz"], {}) for k in kan)]
    slots = max(len(kc["slots"]) for kc in cfg["kanaele"].values())
    n_gepl = {k: sum(1 for d in gepl.values() if k in d) for k in kan}
    try:
        z = dt.datetime.strptime(L.state["meta"].get("zeit", ""), "%Y-%m-%d %H:%M")
    except ValueError:
        z = now
    ende = max([max(d.values()) for d in gepl.values()] + [z]) + dt.timedelta(days=len(offen) / slots)
    kopf = (f"Stand: {TAGE[z.weekday()]} {z:%d.%m.%Y %H:%M} · bei Buffer eingeplant: "
            + ", ".join(f"{name(k)} {n_gepl[k]}" for k in kan) + f" · im Plan warten {len(offen)} Clips")
    if offen or gepl:
        kopf += f" · reicht bis etwa {TAGE[ende.weekday()]} {ende:%d.%m.%Y}"
    out = ["# AutoVideo: Stand", "", kopf, ""]
    if not cfg["aktiv"]:
        out += ["**PAUSIERT:** In der Konfiguration steht `aktiv` auf `false`, es wird nichts Neues eingeplant.", ""]
    out += ["## Fix bei Buffer eingeplant", "", "| Clip | " + " | ".join(name(k) for k in kan) + " |", "|---|" + "---|" * len(kan)]
    for kurz, d in sorted(gepl.items(), key=lambda x: min(x[1].values())):
        out.append(f"| {kurz} — {thema.get(kurz, '')} | " + " | ".join(tag(d[k]) if k in d else "–" for k in kan) + " |")
    if not gepl:
        out.append("| nichts | " + " | ".join("–" for _ in kan) + " |")
    out += ["", "## Wartet im Plan", ""]
    if offen:
        out.append(f"{len(offen)} Clips. Als Nächstes:")
        out.append("")
        for k in kan:
            folge, rest = kommende(L, plan, k, 8)
            out.append(f"- {name(k)}: " + (", ".join(folge) + (" …" if rest > len(folge) else "") if folge else "nichts mehr"))
        fehl = [x["kurz"] for x in offen if L.im_repo is not None and repo_name(x) not in L.im_repo]
        if fehl:
            out += ["", f"Noch nicht im Repo ({len(fehl)}): " + ", ".join(fehl[:12]) + (" …" if len(fehl) > 12 else "")]
    else:
        out.append("Der Plan ist leer. Neue Clips nötig.")
    sent = []
    for kurz, e in clips.items():
        ds = [von_iso(p["dueAt"]) for p in e.values() if p.get("status") == "sent" and p.get("dueAt")]
        if ds:
            sent.append((max(ds), kurz, e))
    sent.sort(key=lambda x: x[0], reverse=True)
    out += ["", "## Zuletzt veröffentlicht", ""]
    for d, kurz, e in sent[:12]:
        links = " · ".join(f"[{name(k)}]({e[k]['url']})" if e.get(k, {}).get("url") else
                           (name(k) if e.get(k, {}).get("status") == "sent" else f"{name(k)}: {e.get(k, {}).get('status', 'offen')}")
                           for k in kan)
        out.append(f"- {tag(lokal(d))} · {kurz} — {thema.get(kurz, '')} · {links}")
    n = {k: sum(1 for e in clips.values() if e.get(k, {}).get("status") == "sent") for k in kan}
    out += ["", "Insgesamt veröffentlicht: " + ", ".join(f"{name(k)} {v}" for k, v in n.items())]
    prob = [f"- {text}" for _, text in L.alarme]
    for key, v in L.state["meta"].get("fehlversuche", {}).items():
        prob.append(f"- {key.replace(':', ' auf ')}: {v['n']} Fehlversuche beim Einplanen"
                    + (", ab jetzt ein Versuch pro Tag" if v["n"] >= 5 else ""))
    alt = []
    for kurz, e in clips.items():
        for k, p in e.items():
            if p.get("status") in ("error", "fehlt"):
                wann = f" ({lokal(von_iso(p['dueAt'])):%d.%m.})" if p.get("dueAt") else ""
                was = "bei Buffer nicht mehr gefunden" if p["status"] == "fehlt" else ("nicht veröffentlicht" if p.get("fehler") else "von der Plattform abgelehnt")
                alt.append((p.get("dueAt", ""), f"- {kurz} auf {name(k)}: {was}{wann}" + (f". {p['fehler']}" if p.get("fehler") else "")))
    prob += [x for _, x in sorted(alt, reverse=True)]
    if prob:
        out += ["", "## Probleme", ""] + prob
    if protokoll:
        out += ["", "## Protokoll", "", "```"] + list(protokoll) + ["```"]
    out += ["", "---", f"Das Auffüllen läuft alle 30 Minuten als GitHub-Action (`autopost/cloud.py`, Version {VERSION}), auch wenn der PC aus ist.",
            f"Zuletzt bestätigter Lauf: {tag(now)} <!-- puls {iso(jetzt())} -->", ""]
    return "\n".join(out)


def schreibe(path, text, grund):
    alt, sha = gh_get(path)
    data = text.encode("utf-8")
    if alt != data:
        gh_put(path, data, grund, sha)


# ---------------------------------------------------------------- Lauf

def lade(path, pflicht=True):
    data, sha = gh_get(path)
    if data is None:
        if pflicht:
            raise Schluss(f"{path} fehlt im Repo")
        return None, None
    try:
        return json.loads(data), sha
    except ValueError:
        raise Schluss(f"{path} ist kein gültiges JSON")


def run():
    L = Lauf()
    cfg0, _ = lade(f"{DIR}/config.json")
    cfg = dict(DEFAULT)
    cfg.update(cfg0)
    _ZONE[1] = cfg["zeitzone"]
    plan, _ = lade(f"{DIR}/postplan.json")
    L.state, L.state_sha = lade(f"{DIR}/state.json")
    if not isinstance(plan, list) or not isinstance(L.state.get("clips"), dict) or "kanaele" not in cfg:
        raise Schluss("Plan, Stand oder Konfiguration haben nicht die erwartete Form")
    kurz = [x.get("kurz") for x in plan]
    if len(set(kurz)) != len(kurz):
        raise Schluss("Der Plan enthält einen Clip doppelt")
    meta = L.state.setdefault("meta", {})
    vorher = json.dumps(L.state, sort_keys=True)
    log(f"Lauf {VERSION}, Modus {MODUS}{'' if cfg['aktiv'] else ', pausiert'}: {len(plan)} Clips im Plan, {len(L.state['clips'])} im Stand", leise=True)

    # Kanaele verbunden?
    try:
        ch = {c["id"]: c for c in buffer(CHANNELS % cfg["organization_id"])["channels"]}
        for kanal, kc in cfg["kanaele"].items():
            c = ch.get(kc["id"])
            if not c or c.get("isDisconnected"):
                L.alarm(f"kanal:{kanal}", f"{kanal} ist bei Buffer nicht mehr verbunden, dort neu verbinden")
    except BufferFehler as e:
        log(f"Kanal-Abfrage ging nicht: {e}")

    if cfg["aktiv"] or MODUS != "normal":
        nachholen(L, cfg)
    offene_ids = {p["id"] for e in L.state["clips"].values() for p in e.values() if p.get("status") in OFFEN and p.get("id")}
    posts, voll, hat_text = hole_posts(cfg, L.state, offene_ids)
    gefunden = offene_ids & {p["id"] for p in posts}
    log(f"Buffer: {len(posts)} Posts gelesen ({'alle' if voll else 'neueste'}), {len(gefunden)} von {len(offene_ids)} offenen wiedergefunden", leise=True)
    if offene_ids and len(gefunden) < len(offene_ids) / 2:
        raise Schluss("Buffer liefert die offenen Posts nicht zurück, Stand und Buffer passen nicht zusammen. Nichts eingeplant.")
    if MODUS != "normal":
        diagnose(cfg, posts, L.state)
    sync(L, cfg, posts, voll)          # gespeichert wird mit dem naechsten neuen Post oder am Ende des Laufs
    umplanen(L, cfg, plan, posts, voll)
    L.im_repo = im_repo = clips_im_repo()
    neu = fuellen(L, cfg, plan, posts, voll, hat_text, im_repo)

    # Alarme: pro Ursache hoechstens einmal am Tag als Fehler melden
    heute = f"{lokal(jetzt()):%Y-%m-%d}"
    gemeldet = meta.setdefault("alarme", {})
    neu_alarm = [(k, t) for k, t in L.alarme if gemeldet.get(k) != heute]
    for k, text in L.alarme:
        log("ACHTUNG: " + text, leise=(k, text) not in neu_alarm)
    for k, _ in neu_alarm:
        gemeldet[k] = heute
    for k in [k for k, d in gemeldet.items() if d < f"{lokal(jetzt()) - dt.timedelta(days=14):%Y-%m-%d}"]:
        del gemeldet[k]

    if json.dumps(L.state, sort_keys=True) != vorher and MODUS == "normal":
        L.speichern("lauf")

    if MODUS == "normal":
        # STATUS.md schreiben, wenn sich etwas geaendert hat, sonst alle 6 Stunden als Lebenszeichen
        alt, sha = gh_get(f"{DIR}/STATUS.md")
        alt = (alt or b"").decode("utf-8", "replace")
        frueher = alt.split("## Protokoll\n\n```\n", 1)[1].split("\n```", 1)[0].splitlines() if "## Protokoll\n\n```\n" in alt else []
        bericht = status_md(L, cfg, plan, (frueher + WICHTIG)[-40:])
        puls = alt.rsplit("<!-- puls ", 1)[1].split(" ")[0] if "<!-- puls " in alt else None
        try:
            alter = (jetzt() - von_iso(puls)).total_seconds() if puls else 1e9
        except ValueError:
            alter = 1e9
        if alt.split("\nZuletzt bestätigter Lauf:")[0] != bericht.split("\nZuletzt bestätigter Lauf:")[0] or alter > 6 * 3600:
            gh_put(f"{DIR}/STATUS.md", bericht.encode("utf-8"), "status", sha)
    else:
        schreibe(f"{DIR}/probe.txt", "\n".join(ZEILEN) + "\n\n" + status_md(L, cfg, plan), "probe")
    return 1 if neu_alarm else 0


def main():
    try:
        code = run()
    except Schluss as e:
        log(f"ABBRUCH: {e}")
        code = melde_abbruch(str(e))
    except Exception:
        log("FEHLER: " + traceback.format_exc().strip().replace("\n", " | ")[-900:])
        code = melde_abbruch("unerwarteter Fehler, siehe Protokoll der Action")
    sys.exit(code)


def melde_abbruch(text):
    """Abbruch ins Log im Repo schreiben; als Fehler zaehlt er nur einmal am Tag pro Ursache."""
    try:
        alt, sha = gh_get(f"{DIR}/lauf.log")
        zeilen = ((alt or b"").decode("utf-8", "replace").splitlines())
        heute = f"{lokal(jetzt()):%d.%m.}"
        schon = any(l.startswith(heute) and "ABBRUCH" in l and text[:40] in l for l in zeilen[-200:])
        if MODUS == "normal" and not schon:
            gh_put(f"{DIR}/lauf.log", ("\n".join((zeilen + ZEILEN)[-400:]) + "\n").encode("utf-8"), "log", sha)
        elif MODUS != "normal":
            schreibe(f"{DIR}/probe.txt", "\n".join(ZEILEN) + "\n", "probe")
        return 0 if schon else 1
    except Exception:
        return 1


if __name__ == "__main__":
    main()

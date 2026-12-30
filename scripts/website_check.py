"""
Wöchentlicher Website-Check für papist-bau.de mit Bericht per Mail (Montag früh).

Prüft: Erreichbarkeit und Weiterleitungen, SSL-Zertifikat, alle Seiten (Sitemap + Links auf der Seite),
kaputte Links und Bilder, Kontaktformulare und Kontaktwege, Google-Tracking und Cookie-Banner,
Impressum/Datenschutz, Grundlagen der Suchmaschinen-Optimierung, Sicherheits-Einstellungen des Servers,
Test in echten Browsern (Chrome/Edge, Firefox, Safari), Google PageSpeed Insights (Handy + Computer) und Mozilla Observatory. Vergleicht mit der Vorwoche.

Läuft als GitHub-Ablauf (.github/workflows/website_check.yml), Mail über denselben Weg wie die Tagesübersicht.
Das Repository ist öffentlich → im Protokoll nur Zahlen ausgeben, der Bericht selbst geht nur per Mail.

  website_check.py                               prüfen und Bericht verschicken
  website_check.py --ausgabe ordner              prüfen, Bericht nur als Datei schreiben (nichts verschicken)
  website_check.py --ohne-pagespeed              schneller Lauf ohne PageSpeed/Observatory
  website_check.py --ohne-browser                ohne Browser-Test (sonst nötig: pip install playwright, playwright install)
  website_check.py --vorher alt.json --merken neu.json    Vergleich mit der Vorwoche
  website_check.py --selbsttest
"""

import argparse
import concurrent.futures
import datetime
import email.message
import email.utils
import html
import html.parser
import json
import os
import pathlib
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

START = "https://papist-bau.de/"
HOST = "papist-bau.de"
KONTAKTSEITE = "https://papist-bau.de/kontakt/"
# Seiten für PageSpeed (jede kostet ~30 s pro Gerät)
PAGESPEED_SEITEN = ["https://papist-bau.de/", "https://papist-bau.de/kontakt/", "https://papist-bau.de/badsanierung/"]
MAX_SEITEN = 400
LANGSAM_S = 3.0
UA = "Mozilla/5.0 (compatible; PapistBau-Websitecheck/1.0; +https://papist-bau.de/)"
# Diese Seiten sperren automatische Abrufe grundsätzlich → nicht als kaputt melden
BOT_SPERRE = ("instagram.com", "facebook.com", "linkedin.com", "tiktok.com", "x.com", "twitter.com", "pinterest.")

FEHLER, WARNUNG, HINWEIS = "fehler", "warnung", "hinweis"
STUFE_TEXT = {FEHLER: "Fehler", WARNUNG: "Warnung", HINWEIS: "Hinweis"}
STUFE_FARBE = {FEHLER: "#c00000", WARNUNG: "#b8860b", HINWEIS: "#555555"}


# ── Abrufen ──

class _KeineWeiterleitung(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_OHNE_WEITER = urllib.request.build_opener(_KeineWeiterleitung)


def abrufen(url, *, lesen=True, weiterleiten=True, max_bytes=3_000_000, versuche=2, timeout=25):
    """→ dict(status, url, headers, body, zeit, fehler). Wirft nie."""
    oeffner = urllib.request.build_opener() if weiterleiten else _OHNE_WEITER
    ergebnis = {}
    for versuch in range(versuche):
        t0 = time.monotonic()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*", "Accept-Language": "de-DE,de"})
            with oeffner.open(req, timeout=timeout) as r:
                body = r.read(max_bytes) if lesen else b""
                return {"status": r.status, "url": r.url, "headers": dict(r.headers), "body": body,
                        "zeit": time.monotonic() - t0, "fehler": None}
        except urllib.error.HTTPError as e:
            ergebnis = {"status": e.code, "url": url, "headers": dict(e.headers or {}), "body": b"",
                        "zeit": time.monotonic() - t0, "fehler": None}
            if e.code < 500 and e.code != 429:
                return ergebnis
        except Exception as e:   # Zeitüberschreitung, DNS, Verbindungsabbruch, Zertifikat
            ergebnis = {"status": 0, "url": url, "headers": {}, "body": b"", "zeit": time.monotonic() - t0,
                        "fehler": type(e).__name__ + (": " + str(getattr(e, "reason", "")) if getattr(e, "reason", "") else "")}
        if versuch + 1 < versuche:
            time.sleep(3)
    return ergebnis


def ist_html(r):
    return "text/html" in r["headers"].get("Content-Type", r["headers"].get("content-type", ""))


def text_von(r):
    return r["body"].decode("utf-8", "replace")


# ── HTML zerlegen ──

class Seite(html.parser.HTMLParser):
    def __init__(self, url):
        super().__init__(convert_charrefs=True)
        self.url = url
        self.links, self.ressourcen = [], []      # (Ziel, Art)
        self.titel, self.beschreibung, self.robots, self.canonical = None, None, "", None
        self.h1 = 0
        self.bilder_ohne_alt = 0
        self.formulare = []                         # [{"klasse", "action", "felder"}]
        self.iframes = []
        self.http_ressourcen = []
        self.generator = ""
        self._im_titel = False
        self._form = None
        self._unsichtbar = 0
        self.text_teile = []

    def _abs(self, wert):
        return urllib.parse.urljoin(self.url, (wert or "").strip())

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in ("script", "style", "noscript"):
            self._unsichtbar += 1
        if tag == "title":
            self._im_titel = True
        elif tag == "meta":
            name = a.get("name", "").lower()
            if name == "description":
                self.beschreibung = a.get("content", "").strip()
            elif name == "robots":
                self.robots = a.get("content", "").lower()
            elif name == "generator":
                self.generator += a.get("content", "") + " "
        elif tag == "link":
            rel = a.get("rel", "").lower()
            if rel == "canonical":
                self.canonical = self._abs(a.get("href"))
            elif rel in ("stylesheet", "icon", "shortcut icon", "apple-touch-icon") and a.get("href"):
                self.ressourcen.append((self._abs(a["href"]), "CSS/Icon"))
        elif tag == "h1":
            self.h1 += 1
        elif tag == "a" and a.get("href"):
            self.links.append((self._abs(a["href"]), "Link"))
        elif tag == "img":
            src = a.get("data-lazy-src") or a.get("data-src") or a.get("src")
            if src and not src.startswith("data:"):
                self.ressourcen.append((self._abs(src), "Bild"))
            if "alt" not in a and "aria-hidden" not in a:
                self.bilder_ohne_alt += 1
        elif tag == "script" and (a.get("src") or a.get("data-rocket-src")):
            self.ressourcen.append((self._abs(a.get("src") or a.get("data-rocket-src")), "Skript"))
        elif tag == "iframe":
            src = a.get("data-lazy-src") or a.get("data-src") or a.get("src")
            if src and not src.startswith("about:"):
                self.iframes.append(self._abs(src))
        elif tag == "form":
            self._form = {"klasse": a.get("class", ""), "action": a.get("action", ""), "felder": 0, "methode": a.get("method", "get").lower()}
            self.formulare.append(self._form)
        elif tag in ("input", "textarea", "select") and self._form is not None:
            if a.get("type", "text").lower() not in ("hidden", "submit", "button", "search"):
                self._form["felder"] += 1
        for attr in ("src", "href"):
            if tag in ("img", "script", "link", "iframe", "source") and a.get(attr, "").startswith("http://"):
                self.http_ressourcen.append(a[attr])

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._unsichtbar:
            self._unsichtbar -= 1
        if tag == "title":
            self._im_titel = False
        elif tag == "form":
            self._form = None

    def handle_data(self, data):
        if self._im_titel:
            self.titel = (self.titel or "") + data
        elif not self._unsichtbar:
            self.text_teile.append(data)

    @property
    def woerter(self):
        return len(" ".join(self.text_teile).split())


def zerlege(url, quelltext):
    s = Seite(url)
    try:
        s.feed(quelltext)
    except Exception:
        pass
    s.titel = (s.titel or "").strip() or None
    bekannt = {z for z, _ in s.ressourcen} | {z for z, _ in s.links}
    s.ressourcen += [(z, "Hintergrundbild") for z in hintergrundbilder(url, quelltext) if z not in bekannt]
    return s


def hintergrundbilder(url, quelltext):
    """Bilder, die nicht als <img> eingebaut sind, sondern im Stil oder in Elementor-Einstellungen stehen (z. B. Parallax)."""
    t = re.sub(r"\bsrcset=(\"[^\"]*\"|'[^']*')", "", html.unescape(quelltext).replace("\\/", "/"))   # Größenvarianten auslassen
    muster = r"(?:https?:)?//(?:www\.)?papist-bau\.de/wp-content/uploads/[^\s\"'<>()\\,]+?\.(?:jpe?g|png|webp|gif|svg|avif)"
    return sorted({urllib.parse.urljoin(url, m) for m in re.findall(muster, t, re.I)})


def kontaktformular(s):
    """Ein echtes Anfrageformular: mindestens 3 sichtbare Felder, keine Suche."""
    return [f for f in s.formulare if f["felder"] >= 3 and "search" not in f["klasse"].lower() and "qodef-m-form" not in f["klasse"]]


TRACKING = [
    ("Google Analytics 4", re.compile(r"(?:gtag\(\s*['\"]config['\"]\s*,\s*['\"]|googletagmanager\.com/gtag/js\?id=)(G-[A-Z0-9]{6,12})")),
    ("Google Tag Manager", re.compile(r"\b(GTM-[A-Z0-9]{5,9})\b")),
    ("Google Ads", re.compile(r"\b(AW-\d{6,12})\b")),
    ("Altes Google Analytics (abgeschaltet seit 2023)", re.compile(r"\b(UA-\d{4,10}-\d{1,4})\b")),
    ("Meta/Facebook-Pixel", re.compile(r"fbq\(\s*['\"]init['\"]\s*,\s*['\"](\d{10,20})")),
]
CONSENT = re.compile(r"borlabs|complianz|cookiebot|usercentrics|real-cookie-banner|cookie-law-info|cookieyes|"
                     r"cookie-notice|moove_gdpr|consentmanager|ccm19|klaro|iubenda|termly|onetrust|gdpr-cookie", re.I)


def tracking_ids(quelltext):
    """→ {Name: {IDs}}"""
    out = {}
    for name, muster in TRACKING:
        ids = set(muster.findall(quelltext))
        if ids:
            out[name] = ids
    return out


# ── Ergebnis sammeln ──

class Bericht:
    def __init__(self):
        self.punkte = []       # dict(bereich, stufe, text, details[list], key)
        self.kennzahlen = {}   # für die Kopfzeile und den Vergleich
        self.pagespeed = []    # [{"url", "geraet", ...}]
        self.observatory = None
        self.ok = []           # (Bereich, Text) – was in Ordnung ist
        self.umleitungen = {}  # interne Adresse → Endadresse
        self.browser = []      # Ergebnisse aus dem Test in echten Browsern
        self.kaputte_adressen = set()
        self.kaputt = []       # [{"art", "url", "seiten", "beschaedigt"}] – kaputte eigene Links und Dateien

    def melde(self, bereich, stufe, text, details=None, key=None):
        self.punkte.append({"bereich": bereich, "stufe": stufe, "text": text, "details": list(details or []),
                            "key": key or f"{bereich}|{text}"})

    def gut(self, bereich, text):
        self.ok.append((bereich, text))

    def anzahl(self, stufe):
        return sum(1 for p in self.punkte if p["stufe"] == stufe)


def kurz(url):
    return url.replace("https://papist-bau.de", "").replace("http://papist-bau.de", "") or "/"


def mz(n, eins, viele):
    return f"{n} {eins if n == 1 else viele}"


# ── Einzelne Prüfungen ──

def pruefe_weiterleitungen(b):
    ziel = START
    for start in ("http://papist-bau.de/", "http://www.papist-bau.de/", "https://www.papist-bau.de/"):
        r = abrufen(start, lesen=False, weiterleiten=False)
        nach = r["headers"].get("Location") or r["headers"].get("location") or ""
        if r["status"] in (301, 308) and urllib.parse.urljoin(start, nach).rstrip("/") == ziel.rstrip("/"):
            continue
        if r["status"] in (301, 302, 307, 308):
            # mehrstufig: zweiten Schritt prüfen
            r2 = abrufen(urllib.parse.urljoin(start, nach), lesen=False)
            if r2["status"] == 200 and r2["url"].rstrip("/") == ziel.rstrip("/"):
                stufe = HINWEIS if r["status"] in (301, 308) else WARNUNG
                b.melde("Erreichbarkeit", stufe, f"{start} leitet nicht direkt, sondern über Umwege weiter (Status {r['status']})",
                        key=f"weiterleitung|{start}")
                continue
        b.melde("Erreichbarkeit", FEHLER, f"{start} führt nicht sauber auf {ziel} (Status {r['status'] or r['fehler']})",
                key=f"weiterleitung|{start}")
    if not any(p["bereich"] == "Erreichbarkeit" for p in b.punkte):
        b.gut("Erreichbarkeit", "http:// und www. leiten sauber auf https://papist-bau.de/ weiter")


def pruefe_zertifikat(b):
    try:
        with socket.create_connection((HOST, 443), timeout=15) as sock:
            with ssl.create_default_context().wrap_socket(sock, server_hostname=HOST) as s:
                cert = s.getpeercert()
        ende = datetime.datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), datetime.timezone.utc)
        tage = (ende - datetime.datetime.now(datetime.timezone.utc)).days
        b.kennzahlen["ssl_tage"] = tage
        aussteller = dict(x[0] for x in cert.get("issuer", ())).get("organizationName", "")
        if tage < 7:
            b.melde("Sicherheit", FEHLER, f"SSL-Zertifikat läuft in {tage} Tagen ab ({ende:%d.%m.%Y})", key="ssl-ablauf")
        elif tage < 14:
            b.melde("Sicherheit", WARNUNG, f"SSL-Zertifikat läuft in {tage} Tagen ab ({ende:%d.%m.%Y}) – verlängert es sich automatisch?", key="ssl-ablauf")
        else:
            b.gut("Sicherheit", f"SSL-Zertifikat gültig bis {ende:%d.%m.%Y} ({tage} Tage, {aussteller})")
    except Exception as e:
        b.melde("Sicherheit", FEHLER, f"SSL-Zertifikat nicht prüfbar oder ungültig ({type(e).__name__})", key="ssl-fehler")


def sitemap_urls():
    """Alle Seiten aus robots.txt → Sitemap-Index → Einzel-Sitemaps."""
    r = abrufen(START + "robots.txt")
    karten = re.findall(r"(?im)^sitemap:\s*(\S+)", text_von(r)) or [START + "sitemap_index.xml"]
    urls, gesehen = [], set()
    while karten:
        k = karten.pop(0)
        if k in gesehen:
            continue
        gesehen.add(k)
        inhalt = text_von(abrufen(k))
        for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", inhalt):
            loc = html.unescape(loc)
            if loc.endswith(".xml"):
                karten.append(loc)
            elif "/wp-content/" not in loc:
                urls.append(loc)
    return r, list(dict.fromkeys(urls))


def normalisiere(url):
    u = urllib.parse.urldefrag(url)[0]
    p = urllib.parse.urlsplit(u)
    if p.netloc.lower() in (HOST, "www." + HOST) and p.scheme in ("http", "https"):
        return urllib.parse.urlunsplit(("https", HOST, p.path or "/", p.query, ""))
    return u


def ist_seite_intern(url):
    p = urllib.parse.urlsplit(url)
    if p.netloc not in (HOST, "www." + HOST) or p.query:
        return False
    pfad = p.path.lower()
    if re.search(r'["\\@]|%22|%5c|&quot;', pfad):   # beschädigte Link-Adresse → wird bei den Links gemeldet
        return False
    if any(x in pfad for x in ("/wp-content/", "/wp-json/", "/wp-admin", "/wp-login", "/feed", "/xmlrpc", "/wp-includes/")):
        return False
    return not re.search(r"\.(jpe?g|png|gif|webp|svg|pdf|zip|mp4|webm|docx?|xlsx?|xml|txt|js|css|ico)$", pfad)


def crawle(b, sitemap):
    """Lädt alle Seiten (Sitemap + intern verlinkte). → {url: (Abruf, Seite|None)}"""
    seiten, warteschlange = {}, list(dict.fromkeys([START] + [normalisiere(u) for u in sitemap]))
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        while warteschlange and len(seiten) < MAX_SEITEN:
            stapel = []
            while warteschlange and len(seiten) + len(stapel) < MAX_SEITEN:
                u = warteschlange.pop(0)
                if u not in seiten and u not in stapel:
                    stapel.append(u)
            for u, r in zip(stapel, pool.map(abrufen, stapel)):
                ziel_u = normalisiere(r["url"])
                if r["status"] == 200 and ziel_u != u:          # Weiterleitung: Seite unter ihrer Endadresse führen
                    b.umleitungen[u] = ziel_u
                    if ziel_u in seiten:
                        continue
                    u = ziel_u
                s = zerlege(r["url"], text_von(r)) if r["status"] == 200 and ist_html(r) else None
                seiten[u] = (r, s)
                if s:
                    for ziel, _ in s.links:
                        z = normalisiere(ziel)
                        if ist_seite_intern(z) and z not in seiten and z not in warteschlange:
                            warteschlange.append(z)
    if len(seiten) >= MAX_SEITEN:
        b.melde("Seiten", HINWEIS, f"Mehr als {MAX_SEITEN} Seiten gefunden – nur die ersten {MAX_SEITEN} geprüft", key="max-seiten")
    return seiten


def pruefe_seiten(b, seiten, sitemap):
    gut = {u: s for u, (r, s) in seiten.items() if s}
    b.kennzahlen["seiten"] = len(seiten)
    b.kennzahlen["seiten_ok"] = len(gut)
    sitemap_set = {normalisiere(u) for u in sitemap}

    kaputt = [(u, r) for u, (r, s) in seiten.items() if r["status"] != 200]
    for u, r in kaputt:
        quelle = "aus der Sitemap" if u in sitemap_set else "verlinkt"
        b.melde("Seiten", FEHLER, f"Seite nicht aufrufbar: {kurz(u)} (Status {r['status'] or r['fehler']}, {quelle})", key=f"seite|{u}")
    umgeleitet = [u for u in b.umleitungen if u in sitemap_set]
    if umgeleitet:
        b.melde("Suchmaschinen", WARNUNG, f"{mz(len(umgeleitet), 'Seite', 'Seiten')} in der Sitemap leiten weiter (Sitemap sollte nur Endadressen enthalten)",
                [kurz(u) for u in umgeleitet], key="sitemap-weiterleitung")

    # Beim parallelen Abruf kann der Server kurz ausgebremst sein → langsame Seiten einzeln nachmessen
    for u, (r, s) in list(seiten.items()):
        if s and r["zeit"] > LANGSAM_S:
            r["zeit"] = min(r["zeit"], abrufen(u, versuche=1)["zeit"])
    zeiten = sorted(((r["zeit"], u) for u, (r, s) in seiten.items() if s), reverse=True)
    if zeiten:
        b.kennzahlen["antwortzeit_schnitt"] = round(sum(z for z, _ in zeiten) / len(zeiten), 2)
    langsam = [f"{kurz(u)} ({z:.1f} s)" for z, u in zeiten if z > LANGSAM_S]
    if langsam:
        b.melde("Geschwindigkeit", WARNUNG, f"{mz(len(langsam), 'Seite antwortet', 'Seiten antworten')} langsamer als {LANGSAM_S:.0f} Sekunden",
                langsam, key="langsame-seiten")
    if not kaputt:
        b.gut("Seiten", f"Alle {len(seiten)} gefundenen Seiten sind aufrufbar (Antwortzeit im Schnitt {b.kennzahlen.get('antwortzeit_schnitt', 0):.1f} s)")

    # Suchmaschinen-Grundlagen – nur für echte Inhaltsseiten, nicht für Schlagwort-/Kategorie-Sammelseiten
    archiv = [u for u in gut if ist_archiv(u)]
    if archiv:
        indexiert = [u for u in archiv if u in sitemap_set and "noindex" not in gut[u].robots]
        if indexiert:
            b.melde("Suchmaschinen", HINWEIS, f"{mz(len(indexiert), 'Schlagwort-/Kategorie-Seite wird', 'Schlagwort-/Kategorie-Seiten werden')} "
                    "bei Google angemeldet (meist doppelter, dünner Inhalt – in Yoast auf „nicht anzeigen“ stellen)",
                    [kurz(u) for u in indexiert], key="archiv-indexiert")
    alle_gut, gut = gut, {u: s for u, s in gut.items() if not ist_archiv(u)}
    titel = {}
    for u, s in gut.items():
        titel.setdefault(s.titel or "", []).append(u)
    ohne_titel = titel.pop("", [])
    if ohne_titel:
        b.melde("Suchmaschinen", WARNUNG, "Seiten ohne Titel", [kurz(u) for u in ohne_titel], key="ohne-titel")
    doppelt = [f"„{t}“: " + ", ".join(kurz(u) for u in us) for t, us in titel.items() if len(us) > 1]
    if doppelt:
        b.melde("Suchmaschinen", HINWEIS, f"{mz(len(doppelt), 'Titel wird', 'Titel werden')} mehrfach verwendet", doppelt, key="doppelte-titel")
    zu_lang = [f"{kurz(u)} ({len(s.titel)} Zeichen)" for u, s in gut.items() if s.titel and len(s.titel) > 65]
    if zu_lang:
        b.melde("Suchmaschinen", HINWEIS, f"{mz(len(zu_lang), 'Titel ist', 'Titel sind')} länger als 65 Zeichen (wird bei Google abgeschnitten)", zu_lang, key="titel-lang")
    ohne_beschr = [kurz(u) for u, s in gut.items() if not s.beschreibung]
    if ohne_beschr:
        b.melde("Suchmaschinen", WARNUNG, f"{mz(len(ohne_beschr), 'Seite hat', 'Seiten haben')} keine Beschreibung (Text unter dem Google-Treffer)", ohne_beschr, key="ohne-beschreibung")
    h1 = [f"{kurz(u)} ({s.h1}×)" for u, s in gut.items() if s.h1 != 1]
    if h1:
        b.melde("Suchmaschinen", HINWEIS, f"{mz(len(h1), 'Seite hat', 'Seiten haben')} nicht genau eine Hauptüberschrift (H1)", h1, key="h1")
    noindex = [kurz(u) for u, s in gut.items() if "noindex" in s.robots and u in sitemap_set]
    if noindex:
        b.melde("Suchmaschinen", FEHLER, "Seiten in der Sitemap sind für Google gesperrt (noindex)", noindex, key="noindex")
    alt = sum(s.bilder_ohne_alt for s in gut.values())
    if alt:
        b.melde("Suchmaschinen", HINWEIS, f"{mz(alt, 'Bild hat', 'Bilder haben')} keinen Alternativtext (wichtig für Google-Bildersuche und Barrierefreiheit)",
                [f"{kurz(u)}: {s.bilder_ohne_alt}" for u, s in gut.items() if s.bilder_ohne_alt], key="alt-text")
    duenn = [f"{kurz(u)} ({s.woerter} Wörter)" for u, s in gut.items() if s.woerter < 100 and u in sitemap_set]
    if duenn:
        b.melde("Suchmaschinen", WARNUNG, f"{mz(len(duenn), 'Seite', 'Seiten')} aus der Sitemap mit kaum Text (leer, Vorlage oder Platzhalter?)",
                duenn, key="duenne-seiten")
    fremd_canon = [f"{kurz(u)} → {kurz(s.canonical)}" for u, s in gut.items() if s.canonical and normalisiere(s.canonical) != u]
    if fremd_canon:
        b.melde("Suchmaschinen", HINWEIS, "Seiten verweisen per „canonical“ auf eine andere Adresse", fremd_canon, key="canonical")
    zeichen = [kurz(u) for u, s in alle_gut.items() if "�" in " ".join(s.text_teile)]
    if zeichen:
        b.melde("Seiten", WARNUNG, f"Kaputte Sonderzeichen (�) im sichtbaren Text auf {mz(len(zeichen), 'Seite', 'Seiten')}", zeichen, key="kaputte-zeichen")
    http = sorted({x for s in alle_gut.values() for x in s.http_ressourcen})
    if http:
        b.melde("Sicherheit", WARNUNG, "Unverschlüsselte Inhalte (http://) auf https-Seiten", http[:20], key="mixed-content")
    if not (ohne_beschr or noindex or ohne_titel):
        b.gut("Suchmaschinen", "Alle Seiten haben Titel und Beschreibung, keine ist versehentlich für Google gesperrt")
    return alle_gut


def ist_archiv(url):
    """Sammel-/Archivseiten von WordPress (Schlagworte, Kategorien, Monatsarchive …), keine eigenen Inhaltsseiten."""
    return bool(re.search(r"/(tag|category|author|page|[a-z]+-category)/|^/\d{4}/(\d{2}/)?$", urllib.parse.urlsplit(url).path))


def pruefe_links(b, gut):
    """Jeden Link und jedes Bild einmal prüfen; merken, auf welcher Seite er steht."""
    fundorte = {}
    for u, s in gut.items():
        for ziel, art in s.links + s.ressourcen + [(i, "Eingebettet") for i in s.iframes]:
            ziel = urllib.parse.urldefrag(ziel)[0]
            if not ziel.startswith(("http://", "https://")):
                continue
            ziel_n = normalisiere(ziel)
            if ziel_n in gut or (ziel_n in fundorte and art in fundorte[ziel_n][0]):
                fundorte.setdefault(ziel_n, ({art}, set()))[1].add(u)
                continue
            eintrag = fundorte.setdefault(ziel_n, (set(), set()))
            eintrag[0].add(art)
            eintrag[1].add(u)
    pruefen = [z for z in fundorte if z not in gut]
    b.kennzahlen["links_geprueft"] = len(fundorte)

    def hole(z):
        return z, abrufen(z, lesen=False, versuche=2, timeout=20)

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        ergebnisse = dict(pool.map(hole, pruefen))
    kaputt, gesperrt, umwege = [], [], []
    for z, r in ergebnisse.items():
        arten, quellen = fundorte[z]
        wo = ", ".join(sorted(kurz(q) for q in quellen)[:5]) + (f" (+{len(quellen) - 5})" if len(quellen) > 5 else "")
        intern = urllib.parse.urlsplit(z).netloc in (HOST, "www." + HOST)
        if r["status"] in (200, 204, 206) or (r["status"] == 405 and not intern):
            if intern and normalisiere(r["url"]) != z and "Link" in arten and ist_seite_intern(z):
                umwege.append(f"{kurz(z)} → {kurz(r['url'])}  (auf {wo})")
            continue
        if not intern and (r["status"] in (401, 403, 429, 999) or any(x in z for x in BOT_SPERRE)):
            gesperrt.append(z)
            continue
        beschaedigt = bool(BESCHAEDIGT.search(z))
        b.kaputte_adressen.add(z)
        if intern:
            b.kaputt.append({"art": "/".join(sorted(arten)), "url": z, "seiten": sorted(kurz(q) for q in quellen), "beschaedigt": beschaedigt})
        text = None if intern and beschaedigt else f"{'/'.join(sorted(arten))}: {z if not intern else kurz(z)} → {r['status'] or r['fehler']}  (auf {wo})"
        kaputt.append((intern, text, z))
    intern_k = [t for i, t, _ in kaputt if i and t]
    for s in sorted({s for k in b.kaputt if k["beschaedigt"] for s in k["seiten"]}):
        n = sum(1 for k in b.kaputt if k["beschaedigt"] and s in k["seiten"])
        intern_k.append(f"{s}: {mz(n, 'Link hat', 'Links haben')} eine beschädigte Adresse (überzählige Anführungszeichen, mailto: bzw. tel: fehlt)")
    extern_k = [t for i, t, _ in kaputt if not i]
    b.kennzahlen["links_kaputt"] = len(kaputt)
    if intern_k:
        b.melde("Links", FEHLER, f"{mz(len(b.kaputt), 'kaputter interner Link / Datei', 'kaputte interne Links / Dateien')}", intern_k,
                key="intern-kaputt|" + "|".join(sorted(z for i, _, z in kaputt if i)))
    if extern_k:
        b.melde("Links", WARNUNG, f"{mz(len(extern_k), 'kaputter Link', 'kaputte Links')} zu anderen Webseiten", extern_k,
                key="extern-kaputt|" + "|".join(sorted(z for i, _, z in kaputt if not i)))
    if umwege:
        b.melde("Links", HINWEIS, f"{mz(len(umwege), 'interner Link führt', 'interne Links führen')} über eine Weiterleitung (funktioniert, ist aber langsamer)",
                umwege[:30], key="link-umwege")
    if gesperrt:
        b.melde("Links", HINWEIS, f"{mz(len(gesperrt), 'Link', 'Links')} zu Instagram/Facebook & Co. sperren automatische Prüfungen – bitte gelegentlich von Hand klicken",
                sorted(set(gesperrt))[:15], key="links-gesperrt")
    if not kaputt:
        b.gut("Links", f"Alle {len(fundorte)} Links, Bilder und Dateien sind erreichbar")


def pruefe_kontakt(b, seiten, gut):
    mit_form = {u: kontaktformular(s) for u, s in gut.items()}
    mit_form = {u: f for u, f in mit_form.items() if f}
    b.kennzahlen["seiten_mit_formular"] = len(mit_form)
    k = seiten.get(KONTAKTSEITE)
    if not k or not k[1]:
        b.melde("Kontakt", FEHLER, f"Kontaktseite {kurz(KONTAKTSEITE)} nicht aufrufbar", key="kontaktseite-weg")
    elif KONTAKTSEITE not in mit_form:
        b.melde("Kontakt", FEHLER, "Auf der Kontaktseite ist KEIN Kontaktformular – nur Telefon/E-Mail. Besucher, die schreiben wollen, finden kein Formular.",
                key="kontaktseite-ohne-formular")
    else:
        b.gut("Kontakt", "Kontaktformular auf der Kontaktseite vorhanden")

    quell = {u: text_von(r) for u, (r, s) in seiten.items() if s}
    wpforms_leer = [kurz(u) for u, s in gut.items() if re.search(r"\[(wpforms|contact-form-7|elementor-template)", " ".join(s.text_teile))]
    if wpforms_leer:
        b.melde("Kontakt", FEHLER, "Formular-Platzhalter wird als Text angezeigt statt als Formular (Formular gelöscht?)", wpforms_leer, key="wpforms-kurzcode")
    anfrage_ohne = [kurz(u) for u, s in gut.items() if u not in mit_form and u != KONTAKTSEITE
                    and not re.search(r"datenschutz|impressum", u)
                    and re.search(r"(?i)anfrage senden|jetzt anfragen|anfrage stellen|füllen sie .{0,20}formular", " ".join(s.text_teile))]
    if anfrage_ohne:
        b.melde("Kontakt", WARNUNG, f"{mz(len(anfrage_ohne), 'Seite fordert', 'Seiten fordern')} zur Anfrage auf, haben aber kein Formular",
                anfrage_ohne, key="anfrage-ohne-formular")

    ohne_tel = [kurz(u) for u, s in gut.items() if not any(z.startswith("tel:") for z, _ in s.links)]
    ohne_mail = [kurz(u) for u, s in gut.items() if not any(z.startswith("mailto:") for z, _ in s.links)]
    ohne_weg = [kurz(u) for u, s in gut.items() if u not in mit_form
                and not any(z.startswith(("tel:", "mailto:")) or "wa.me" in z or "whatsapp" in z for z, _ in s.links)
                and "whatsapp" not in quell.get(u, "").lower()]
    if ohne_weg:
        b.melde("Kontakt", WARNUNG, "Seiten ohne jeden Kontaktweg (kein Formular, Telefon, E-Mail oder WhatsApp)", ohne_weg, key="ohne-kontaktweg")
    elif len(ohne_tel) < len(gut) * 0.2:
        b.gut("Kontakt", f"Telefon klickbar auf {len(gut) - len(ohne_tel)} von {len(gut)} Seiten, E-Mail auf {len(gut) - len(ohne_mail)}")
    if mit_form:
        b.gut("Kontakt", f"Kontaktformular auf {mz(len(mit_form), 'Seite', 'Seiten')}: " + ", ".join(kurz(u) for u in list(mit_form)[:8]))
    tels = sorted({urllib.parse.unquote(z[4:]).replace(" ", "") for s in gut.values() for z, _ in s.links if z.startswith("tel:")})
    if len(tels) > 1:
        b.melde("Kontakt", HINWEIS, "Unterschiedliche Telefonnummern verlinkt – stimmen alle?", tels, key="tel-nummern|" + "|".join(tels))
    mails = sorted({urllib.parse.unquote(z[7:].split("?")[0]).lower() for s in gut.values() for z, _ in s.links if z.startswith("mailto:")})
    if len(mails) > 1:
        b.melde("Kontakt", HINWEIS, "Unterschiedliche E-Mail-Adressen verlinkt – stimmen alle?", mails, key="mail-adressen|" + "|".join(mails))


def pruefe_tracking(b, seiten, gut):
    quell = {u: text_von(r) for u, (r, s) in seiten.items() if s}
    je_seite = {u: tracking_ids(t) for u, t in quell.items()}
    alle = {}
    for ids in je_seite.values():
        for name, werte in ids.items():
            alle.setdefault(name, set()).update(werte)
    b.kennzahlen["tracking"] = {n: sorted(w) for n, w in alle.items()}
    google = {n: w for n, w in alle.items() if n.startswith("Google")}
    if not google:
        b.melde("Tracking", FEHLER, "Kein Google-Tracking gefunden (weder Google Analytics 4 noch Tag Manager noch Google-Ads-Tag). "
                "Besucher und Anfragen aus Google-Anzeigen werden nicht gemessen.", key="kein-google-tracking")
    else:
        for name, werte in google.items():
            ohne = [kurz(u) for u, ids in je_seite.items() if name not in ids]
            b.gut("Tracking", f"{name} aktiv: {', '.join(sorted(werte))} (auf {len(je_seite) - len(ohne)} von {len(je_seite)} Seiten)")
            if ohne:
                b.melde("Tracking", WARNUNG, f"{name} fehlt auf {mz(len(ohne), 'Seite', 'Seiten')}", ohne, key=f"tracking-luecke|{name}")
        if any(len(w) > 1 for w in google.values()):
            b.melde("Tracking", HINWEIS, "Mehrere verschiedene Google-Kennungen eingebaut – gewollt?",
                    [f"{n}: {', '.join(sorted(w))}" for n, w in google.items()], key="mehrere-ids")
    if "Altes Google Analytics (abgeschaltet seit 2023)" in alle:
        b.melde("Tracking", WARNUNG, "Altes Universal Analytics (UA-…) ist noch eingebaut – zählt seit Juli 2023 nichts mehr", key="ua-alt")

    # Banner-Skript muss auf (fast) jeder Seite geladen werden; ein Name im Datenschutz-Text zählt nicht
    consent = {u for u, s in gut.items() if any(CONSENT.search(z) for z, _ in s.ressourcen) or CONSENT.search(quell[u][:200_000].split("</head>")[0])}
    if len(consent) < len(gut) / 2:
        consent = set()
    hat_tracking = bool(alle)
    if hat_tracking and not consent:
        b.melde("Datenschutz", FEHLER, "Tracking ist eingebaut, aber kein Cookie-Banner gefunden (Einwilligung nach DSGVO/TTDSG nötig)", key="tracking-ohne-consent")
    elif consent:
        b.gut("Datenschutz", "Cookie-Banner vorhanden")
    else:
        b.melde("Datenschutz", HINWEIS, "Kein Cookie-Banner gefunden – nötig, sobald Google-Tracking eingebaut wird", key="kein-consent")
    fonts = [kurz(u) for u, t in quell.items() if "fonts.googleapis.com" in t or "fonts.gstatic.com" in t]
    if fonts:
        b.melde("Datenschutz", WARNUNG, f"Schriften werden direkt von Google-Servern geladen ({mz(len(fonts), 'Seite', 'Seiten')}). "
                "Deutsche Gerichte sehen das ohne Einwilligung als Datenschutzverstoß (Abmahnrisiko) – Schriften lokal einbinden.",
                key="google-fonts")
    maps = [kurz(u) for u, s in gut.items() if any("google.com/maps/embed" in i or "maps.google" in i for i in s.iframes)]
    if maps and not consent:
        b.melde("Datenschutz", WARNUNG, "Google Maps ist direkt eingebettet, ohne Einwilligung", maps, key="maps-ohne-consent")


def pruefe_recht(b, seiten, gut):
    for name, muster in (("Impressum", "impressum"), ("Datenschutzerklärung", "datenschutz")):
        ziele = {normalisiere(z) for s in gut.values() for z, _ in s.links if muster in z.lower()}
        ohne = [kurz(u) for u, s in gut.items() if not any(muster in z.lower() for z, _ in s.links)]
        if not ziele:
            b.melde("Rechtliches", FEHLER, f"Kein Link zum {name} gefunden", key=f"recht-fehlt|{muster}")
            continue
        for z in ziele:
            r = seiten.get(z, (abrufen(z, lesen=False), None))[0]
            if r["status"] != 200:
                b.melde("Rechtliches", FEHLER, f"{name} nicht aufrufbar: {kurz(z)} (Status {r['status'] or r['fehler']})", key=f"recht-kaputt|{z}")
        if ohne:
            b.melde("Rechtliches", WARNUNG, f"{name} ist auf {mz(len(ohne), 'Seite', 'Seiten')} nicht verlinkt (muss von jeder Seite erreichbar sein)",
                    ohne, key=f"recht-luecke|{muster}")
        else:
            b.gut("Rechtliches", f"{name} von allen Seiten verlinkt und aufrufbar")


def pruefe_technik(b, start_abruf, robots):
    h = {k.lower(): v for k, v in start_abruf["headers"].items()}
    fehlend = [name for k, name in (("strict-transport-security", "HSTS (erzwingt https)"),
                                    ("x-content-type-options", "X-Content-Type-Options"),
                                    ("x-frame-options", "X-Frame-Options (Schutz vor Einbettung)"),
                                    ("referrer-policy", "Referrer-Policy"))
               if k not in h and not (k == "x-frame-options" and "frame-ancestors" in h.get("content-security-policy", ""))]
    if fehlend:
        b.melde("Sicherheit", HINWEIS, f"{mz(len(fehlend), 'Sicherheits-Einstellung fehlt', 'Sicherheits-Einstellungen fehlen')} am Server (Hosting/Plugin, wenig Aufwand)",
                fehlend, key="header|" + "|".join(fehlend))
    quell = text_von(start_abruf)
    wp = re.search(r'name="generator" content="WordPress ([\d.]+)', quell)
    if wp:
        b.melde("Sicherheit", HINWEIS, f"WordPress-Version {wp.group(1)} ist öffentlich sichtbar (erleichtert gezielte Angriffe)", key="wp-version")
    if robots["status"] != 200:
        b.melde("Suchmaschinen", WARNUNG, "robots.txt nicht erreichbar", key="robots")
    elif re.search(r"(?im)^disallow:\s*/\s*$", text_von(robots)):
        b.melde("Suchmaschinen", FEHLER, "robots.txt sperrt die ganze Seite für Google!", key="robots-sperre")
    for pfad in ("wp-login.php", "xmlrpc.php"):
        r = abrufen(START + pfad, lesen=False, versuche=1)
        if r["status"] == 200 and pfad == "xmlrpc.php":
            b.melde("Sicherheit", HINWEIS, "xmlrpc.php ist offen (wird oft für Passwort-Angriffe genutzt; abschalten, wenn nicht gebraucht)", key="xmlrpc")


# ── Test in echten Browsern (Chrome/Edge, Firefox, Safari) ──

BROWSER = [("chromium", "Chrome/Edge"), ("firefox", "Firefox"), ("webkit", "Safari/iPhone")]
BROWSER_SEITEN = ["https://papist-bau.de/", "https://papist-bau.de/kontakt/", "https://papist-bau.de/leistungen/",
                  "https://papist-bau.de/badsanierung/", "https://papist-bau.de/projekte/", "https://papist-bau.de/stellenangebote/"]
# Der wöchentliche Test soll nicht als Besucher in der Google-Statistik auftauchen
ZAEHLER = re.compile(r"google-analytics\.com|googletagmanager\.com|doubleclick\.net|googleadservices\.com|connect\.facebook\.net|clarity\.ms")
BROWSER_JS = """() => {
  const breite = document.documentElement.clientWidth;
  const sichtbar = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
  const felder = [...document.forms].map(f => [...f.querySelectorAll('input,textarea,select')]
    .filter(e => !['hidden', 'submit', 'search', 'button'].includes(e.type) && sichtbar(e)).length);
  return {zu_breit: Math.max(0, document.documentElement.scrollWidth - breite), formular: felder.some(n => n >= 3),
          text: document.body.innerText.trim().length,
          bilder: [...document.images].filter(i => i.complete && !i.naturalWidth && /^https?:/.test(i.currentSrc || i.src)).map(i => i.currentSrc || i.src)};
}"""
BEWERBEN_KNOPF = ".jp-apply-button"     # öffnet auf den Stellenseiten das Bewerbungsformular (sendet nichts)
MENUE_KNOPF = ".qodef-mobile-header-opener, .qodef-fullscreen-menu-opener, .qodef-side-area-opener, [aria-label*='Menü' i], [aria-label*='menu' i]"
MENUE_LINKS = """() => [...document.querySelectorAll('nav a[href]')].filter(e => {
  const r = e.getBoundingClientRect(), m = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  return r.width > 0 && r.height > 0 && m && (e.contains(m) || m.contains(e)); }).length"""


def js_fehler_text(meldung):
    """Browser formulieren denselben Fehler verschieden lang → auf den gemeinsamen Kern kürzen."""
    return re.sub(r"^(Uncaught )?(TypeError|ReferenceError|SyntaxError|Error): ", "", str(meldung).split("\n")[0]).split(". (In '")[0].strip()[:140]


def _teste_browser(kennung, seiten):
    """Ein Browser, alle Seiten, Computer + Handy. Läuft in eigenem Faden. Schickt nie ein Formular ab."""
    from playwright.sync_api import sync_playwright
    out = []
    with sync_playwright() as p:
        browser = getattr(p, kennung).launch(headless=True)
        try:
            for geraet in ("Computer", "Handy"):
                opt = {"viewport": {"width": 1366, "height": 850}}
                if geraet == "Handy":
                    opt = {"viewport": {"width": 390, "height": 844}, "has_touch": True}
                    if kennung != "firefox":       # Firefox kennt die Handy-Nachbildung nicht, dort zählt nur die Breite
                        opt["is_mobile"] = True
                # Das Zertifikat prüft pruefe_zertifikat(); hier würde nur ein Virenschutz auf dem PC stören
                kontext = browser.new_context(locale="de-DE", ignore_https_errors=True, **opt)
                kontext.route(ZAEHLER, lambda r: r.abort())
                for url in seiten:
                    e = {"url": url, "browser": kennung, "geraet": geraet, "fehler": None, "js": [], "menue": None}
                    for versuch in range(2):
                        seite, js = kontext.new_page(), []
                        seite.on("pageerror", lambda x, js=js: js.append(js_fehler_text(x)))
                        try:
                            antwort = seite.goto(url, wait_until="load", timeout=45000)
                            seite.evaluate("""async () => { for (let y = 0; y < document.body.scrollHeight; y += 700) {
                                window.scrollTo(0, y); await new Promise(r => setTimeout(r, 60)); } window.scrollTo(0, 0); }""")
                            seite.wait_for_timeout(1000)
                            e.update(seite.evaluate(BROWSER_JS), status=antwort.status if antwort else 0, js=sorted(set(js)), fehler=None)
                            if not e["formular"] and seite.locator(BEWERBEN_KNOPF).count():
                                seite.locator(BEWERBEN_KNOPF).first.click(timeout=5000)
                                seite.wait_for_timeout(1200)
                                e["formular"] = seite.evaluate(BROWSER_JS)["formular"]
                            if geraet == "Handy" and url == START:
                                e["menue"] = _teste_menue(seite)
                            break
                        except Exception as x:
                            e["fehler"] = type(x).__name__
                        finally:
                            seite.close()
                    out.append(e)
                kontext.close()
        finally:
            browser.close()
    return out


def _teste_menue(seite):
    """Handymenü antippen → True/False; None, wenn kein Menüknopf erkannt wurde."""
    knopf = next((k for k in seite.locator(MENUE_KNOPF).all() if k.is_visible()), None)
    if not knopf:
        return None
    vorher = seite.evaluate(MENUE_LINKS)
    knopf.click(timeout=5000)
    seite.wait_for_timeout(1200)
    return seite.evaluate(MENUE_LINKS) > vorher


def browser_probleme(e, formular_erwartet):
    """→ Liste kurzer Mängel für eine Seite in einem Browser (leer = in Ordnung)."""
    if e["fehler"]:
        return ["lädt nicht"]
    m = []
    if e.get("status", 200) >= 400:
        m.append(f"Status {e['status']}")
    if e.get("text", 0) < 50:
        m.append("Seite leer")
    if formular_erwartet and not e.get("formular"):
        m.append("Formular nicht sichtbar")
    if e.get("zu_breit", 0) > 5:
        m.append("zu breit")
    if e.get("menue") is False:
        m.append("Menü öffnet nicht")
    return m


def pruefe_browser(b, gut):
    job = next((u for u in sorted(gut) if "/job/" in u), None)
    seiten = [u for u in BROWSER_SEITEN if u in gut] + ([job] if job else [])
    mit_formular = {u for u in seiten if kontaktformular(gut[u])} | {KONTAKTSEITE}
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        laeufe = {k: pool.submit(_teste_browser, k, seiten) for k, _ in BROWSER}
    ausgefallen = []
    for k, name in BROWSER:
        try:
            for e in laeufe[k].result():
                e["name"], e["maengel"] = name, browser_probleme(e, e["url"] in mit_formular)
                b.browser.append(e)
        except Exception as x:
            ausgefallen.append(f"{name} ({type(x).__name__})")
    werte_browser(b, ausgefallen)


def werte_browser(b, ausgefallen=()):
    if ausgefallen:
        b.melde("Browser", WARNUNG, "Test nicht möglich in: " + ", ".join(ausgefallen), key="browser-ausfall")
    maengel, js, bilder = {}, {}, {}
    for e in b.browser:
        wo = f"{e['name']} {e['geraet']}"
        for m in e["maengel"]:
            maengel.setdefault((e["url"], m), []).append(wo)
        for j in e["js"]:
            js.setdefault(j, set()).add(kurz(e["url"]))
        for x in e.get("bilder", []):
            bilder.setdefault(x, set()).add(e["name"])
    for (url, m), wo in sorted(maengel.items()):
        stufe = WARNUNG if m == "zu breit" else FEHLER
        b.melde("Browser", stufe, f"{kurz(url)}: {m}", [", ".join(wo)], key=f"browser|{url}|{m}")
    # Kaputte Bilder stehen schon unter „Links“; hier zählt nur, was einzelne Browser nicht anzeigen können
    teils = [f"{kurz(x)} (nicht in {', '.join(sorted(n))})" for x, n in sorted(bilder.items()) if len(n) < len({e["name"] for e in b.browser})
             and x not in b.kaputte_adressen]
    if teils:
        b.melde("Browser", WARNUNG, "Bilder, die nur manche Browser anzeigen", teils, key="browser-bilder")
    if js:
        b.melde("Browser", WARNUNG, f"{mz(len(js), 'Programmfehler', 'Programmfehler')} im Browser (einzelne Effekte oder Funktionen laufen evtl. nicht)",
                [f"{j}  (auf {', '.join(sorted(s))})" for j, s in sorted(js.items())], key="js-fehler|" + "|".join(sorted(js)))
    b.kennzahlen["browser_tests"] = len(b.browser)
    b.kennzahlen["browser_ok"] = sum(1 for e in b.browser if not e["maengel"])
    if b.browser and not maengel:
        namen = list(dict.fromkeys(e["name"] for e in b.browser))
        b.gut("Browser", f"{len({e['url'] for e in b.browser})} wichtige Seiten funktionieren auf Computer und Handy in " + ", ".join(namen))
    if any(e["menue"] for e in b.browser) and not any(e["menue"] is False for e in b.browser):
        b.gut("Browser", "Handymenü lässt sich öffnen")


# ── PageSpeed Insights und Mozilla Observatory ──

def _psi_abruf(url, geraet, schluessel):
    """Google PageSpeed Insights (braucht für regelmäßige Nutzung einen eigenen kostenlosen Schlüssel)."""
    q = {"url": url, "strategy": geraet, "locale": "de"}
    if schluessel:
        q["key"] = schluessel
    api = ("https://www.googleapis.com/pagespeedonline/v5/runPagespeed?" + urllib.parse.urlencode(q)
           + "".join(f"&category={c}" for c in ("performance", "accessibility", "best-practices", "seo")))
    letzter = None
    for warte in ((0, 20, 60) if schluessel else (0,)):   # ohne Schlüssel nicht lange warten
        time.sleep(warte)
        try:
            with urllib.request.urlopen(urllib.request.Request(api, headers={"User-Agent": UA}), timeout=150) as r:
                d = json.load(r)
            return d.get("lighthouseResult", {}), d.get("loadingExperience", {}), None
        except urllib.error.HTTPError as e:
            letzter = f"PageSpeed-API HTTP {e.code}"
            if e.code not in (429, 500, 502, 503, 504):
                break
        except Exception as e:
            letzter = f"PageSpeed-API {type(e).__name__}"
    return None, None, letzter


def _lighthouse_abruf(url, geraet):
    """Dieselbe Messung wie PageSpeed Insights, aber direkt im GitHub-Ablauf (Node + Chrome vorhanden, kein Schlüssel nötig)."""
    import shutil
    import subprocess
    npx = shutil.which("npx")
    if not npx:
        return None, "Lighthouse nicht verfügbar (kein Node)"
    befehl = [npx, "--yes", "lighthouse@12", url, "--output=json", "--output-path=stdout", "--quiet", "--locale=de",
              "--only-categories=performance,accessibility,best-practices,seo",
              "--chrome-flags=--headless=new --no-sandbox --disable-gpu"] + (["--preset=desktop"] if geraet == "desktop" else [])
    for _ in range(2):
        try:
            r = subprocess.run(befehl, capture_output=True, timeout=240)
            if r.returncode == 0:
                lh = json.loads(r.stdout.decode("utf-8", "replace"))
                if not lh.get("runtimeError"):
                    return lh, None
        except Exception:
            pass
    return None, "Lighthouse-Messung fehlgeschlagen"


def werte_lighthouse(url, geraet, lh, feld=None):
    """Lighthouse-Ergebnis (PageSpeed oder lokal) → kompakte Übersicht."""
    kat = {k: round((v.get("score") or 0) * 100) for k, v in lh.get("categories", {}).items()}
    au = lh.get("audits", {})

    def wert(name):
        return au.get(name, {}).get("displayValue", "–").replace("\xa0", " ")

    def ersparnis(a):
        d = a.get("details") or {}
        return max([d.get("overallSavingsMs") or 0] + [v for k, v in (a.get("metricSavings") or {}).items() if k in ("LCP", "FCP", "TBT") and v])

    chancen = sorted((a for a in au.values() if a.get("score") is not None and a["score"] < 0.9 and ersparnis(a) >= 150),
                     key=lambda a: -ersparnis(a))
    feld = feld or {}
    fm = feld.get("metrics", {}) if not feld.get("origin_fallback") else {}
    konsole = [str(i.get("description", ""))[:160] for i in (au.get("errors-in-console", {}).get("details") or {}).get("items", [])]
    return {"url": url, "geraet": geraet, "fehler": None, "kategorien": kat,
            "lcp": wert("largest-contentful-paint"), "fcp": wert("first-contentful-paint"), "cls": wert("cumulative-layout-shift"),
            "tbt": wert("total-blocking-time"), "si": wert("speed-index"),
            "feld": {"bewertung": feld.get("overall_category") if fm else None,
                     "lcp_ms": fm.get("LARGEST_CONTENTFUL_PAINT_MS", {}).get("percentile"),
                     "inp_ms": fm.get("INTERACTION_TO_NEXT_PAINT", {}).get("percentile"),
                     "cls": fm["CUMULATIVE_LAYOUT_SHIFT_SCORE"]["percentile"] / 100 if "CUMULATIVE_LAYOUT_SHIFT_SCORE" in fm else None},
            "chancen": [f"{a.get('title')} (spart ca. {ersparnis(a) / 1000:.1f} s)" for a in chancen[:4]],
            "konsole": konsole, "details": tempo_details(lh)}


def pagespeed(url, geraet, schluessel=None, psi_gesperrt=False):
    fehler = None
    if not psi_gesperrt:
        lh, feld, fehler = _psi_abruf(url, geraet, schluessel)
        if lh:
            e = werte_lighthouse(url, geraet, lh, feld)
            e["quelle"] = "PageSpeed Insights"
            return e
    lh, fehler2 = _lighthouse_abruf(url, geraet)
    if lh:
        e = werte_lighthouse(url, geraet, lh)
        e["quelle"] = "Lighthouse"
        return e
    return {"url": url, "geraet": geraet, "fehler": "; ".join(x for x in (fehler, fehler2) if x), "psi_fehler": fehler}


def pruefe_pagespeed(b):
    schluessel = os.environ.get("PAGESPEED_API_KEY") or None
    psi_gesperrt = False
    for url in PAGESPEED_SEITEN:
        for geraet in ("mobile", "desktop"):
            p = pagespeed(url, geraet, schluessel, psi_gesperrt)
            if p.get("quelle") == "Lighthouse" or (p["fehler"] and "HTTP 429" in (p.get("psi_fehler") or "")):
                psi_gesperrt = True    # Kontingent erschöpft → restliche Seiten gleich lokal messen
            b.pagespeed.append(p)
    ok = [p for p in b.pagespeed if not p["fehler"]]
    if not ok:
        b.melde("Geschwindigkeit", WARNUNG, "Geschwindigkeit konnte nicht gemessen werden (PageSpeed und Lighthouse nicht erreichbar)",
                sorted({p["fehler"] for p in b.pagespeed}), key="psi-fehler")
        return
    for p in ok:
        g = "Handy" if p["geraet"] == "mobile" else "Computer"
        perf = p["kategorien"].get("performance", 0)
        b.kennzahlen[f"psi|{kurz(p['url'])}|{p['geraet']}"] = p["kategorien"]
        if perf < 50:
            b.melde("Geschwindigkeit", FEHLER, f"PageSpeed {g} {kurz(p['url'])}: nur {perf}/100 (langsam)", key=f"psi-schlecht|{p['url']}|{p['geraet']}")
        elif perf < 75 and p["geraet"] == "mobile":
            b.melde("Geschwindigkeit", WARNUNG, f"PageSpeed {g} {kurz(p['url'])}: {perf}/100", key=f"psi-maessig|{p['url']}|{p['geraet']}")
        for kat, name in (("seo", "Suchmaschinen"), ("accessibility", "Barrierefreiheit"), ("best-practices", "Technik")):
            if p["kategorien"].get(kat, 100) < 80:
                b.melde("Geschwindigkeit" if kat == "best-practices" else "Suchmaschinen", WARNUNG,
                        f"PageSpeed {name} ({g}) {kurz(p['url'])}: {p['kategorien'][kat]}/100", key=f"psi-{kat}|{p['url']}|{p['geraet']}")
    konsole = sorted({k for p in ok for k in p["konsole"]})
    if konsole and not b.browser:      # der Browser-Test meldet das genauer
        b.melde("Technik", WARNUNG, f"{mz(len(konsole), 'JavaScript-Fehler', 'JavaScript-Fehler')} im Browser (Teile der Seite funktionieren evtl. nicht)",
                konsole[:10], key="js-fehler|" + str(len(konsole)))


def pruefe_observatory(b):
    try:
        req = urllib.request.Request(f"https://observatory-api.mdn.mozilla.net/api/v2/scan?host={HOST}", data=b"", method="POST",
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=90) as r:
            d = json.load(r)
        b.observatory = {"note": d.get("grade"), "punkte": d.get("score"), "fehlgeschlagen": d.get("tests_failed"),
                         "bestanden": d.get("tests_passed"), "link": f"https://developer.mozilla.org/de/observatory/analyze?host={HOST}"}
        b.kennzahlen["observatory"] = d.get("grade")
        if d.get("grade") and d["grade"][0] in "DEF":
            b.melde("Sicherheit", HINWEIS, f"Mozilla Observatory (Sicherheits-Einstellungen): Note {d['grade']} ({d.get('score')}/100)", key="observatory")
    except Exception as e:
        b.observatory = {"fehler": type(e).__name__}


# ── Vergleich mit der Vorwoche ──

def vergleiche(b, vorher):
    if not vorher:
        return
    alt = set(vorher.get("keys", []))
    neu_keys = {p["key"] for p in b.punkte if p["stufe"] != HINWEIS}
    for p in b.punkte:
        p["neu"] = p["stufe"] != HINWEIS and p["key"] not in alt
    sammel = ("intern-kaputt", "extern-kaputt", "js-fehler")
    noch_da = {k.split("|")[0] for k in neu_keys} & set(sammel)      # Liste nur geändert → nicht „behoben“
    b.behoben = sorted(vorher.get("texte", {}).get(k, k) for k in alt - neu_keys if k.split("|")[0] not in noch_da)
    b.vorher_datum = vorher.get("datum")
    # Punkteverlauf fürs Geschwindigkeits-PDF; Ergebnisse vor dem 30.12.2026 hatten nur die Kennzahlen
    b.verlauf = vorher.get("verlauf") or [v for v in [{"datum": vorher.get("datum"), "werte": {
        k[4:]: x.get("performance", 0) for k, x in vorher.get("kennzahlen", {}).items() if k.startswith("psi|") and isinstance(x, dict)}}] if v["werte"]]
    themen_alt = {i for k in alt for i in thema_ids(k)}
    themen_jetzt = {i for k in neu_keys for i in thema_ids(k)}
    b.themen_neu = themen_jetzt - themen_alt
    b.themen_behoben = [THEMEN[i][0] if i in THEMEN else vorher.get("texte", {}).get(i, i) for i in sorted(themen_alt - themen_jetzt)]
    b.vorher_kennzahlen = vorher.get("kennzahlen", {})


def merkdaten(b, heute):
    wichtig = [p for p in b.punkte if p["stufe"] != HINWEIS]
    return {"datum": heute.isoformat(), "keys": [p["key"] for p in wichtig],
            "texte": {p["key"]: p["text"] for p in wichtig}, "kennzahlen": b.kennzahlen,
            "verlauf": (getattr(b, "verlauf", []) + ([{"datum": heute.isoformat(), "werte": tempo_werte(b)}] if tempo_werte(b) else []))[-26:]}


# ── Kurze Mail in Klartext (Einzelheiten stehen im PDF) ──

# Thema → (Überschrift, Erklärung, was zu tun ist, wichtig?). None bei „wichtig“ = nach Stufe (Fehler → wichtig)
THEMEN = {
    "startseite": ("Die Website ist nicht erreichbar", "Beim Check ließ sich die Startseite nicht öffnen.", "Sofort selbst aufrufen; wenn sie nicht kommt, den Webhoster anrufen.", True),
    "seiten": ("Seiten lassen sich nicht öffnen", "Besucher landen auf einer Fehlerseite.", "Seiten wiederherstellen oder weiterleiten.", True),
    "kontaktseite-weg": ("Die Kontaktseite fehlt", "Die Kontaktseite lässt sich nicht öffnen.", "Seite wiederherstellen.", True),
    "kontaktseite-ohne-formular": ("Kontaktformular fehlt", "Auf der Kontaktseite ist kein Formular mehr.", "Formular wieder einbauen.", True),
    "browser": ("Seiten funktionieren nicht in jedem Browser", "Einzelne Seiten machen in bestimmten Browsern Probleme.", "Betroffene Seiten laut PDF prüfen lassen.", True),
    "kontaktlinks": ("Links für E-Mail und Telefon sind kaputt", "Wer darauf klickt, landet auf einer Fehlerseite.", "Links neu setzen lassen.", True),
    "kein-google-tracking": ("Google-Tracking fehlt", "Du siehst nicht, wie viele Anfragen deine Google-Anzeigen bringen.", "Tracking zusammen mit einem Cookie-Banner einbauen lassen.", True),
    "tracking-ohne-consent": ("Cookie-Banner fehlt", "Tracking läuft ohne Einwilligung der Besucher, das ist nicht erlaubt.", "Cookie-Banner einbauen lassen.", True),
    "google-fonts": ("Schriften kommen direkt von Google", "Ohne Einwilligung kann das abgemahnt werden.", "Schriften auf der eigenen Website ablegen lassen.", True),
    "ssl": ("Das Sicherheitszertifikat läuft ab", "Danach warnen Browser vor deiner Website.", "Beim Webhoster verlängern lassen.", True),
    "noindex": ("Seiten sind für Google gesperrt", "Google zeigt diese Seiten nicht an.", "Sperre in Yoast aufheben.", True),
    "tempo": ("Die Website lädt am Handy langsam", "", "Bilder verkleinern und unnötige Zusatzprogramme entfernen lassen.", None),
    "langsame-seiten": ("Einzelne Seiten antworten langsam", "Der Server braucht länger als 3 Sekunden.", "Beim Webhoster nachfragen.", False),
    "dateien": ("Bilder oder Links fehlen", "Einzelne Dateien der Website gibt es nicht mehr.", "Neu hochladen oder entfernen lassen.", False),
    "extern-kaputt": ("Links zu fremden Websites gehen nicht mehr", "Die verlinkten Seiten gibt es nicht mehr.", "Links ändern oder entfernen.", False),
    "js-fehler": ("Kleiner Programmfehler im Design", "Die Seiten funktionieren, einzelne Effekte evtl. nicht.", "Design und Plugins aktualisieren lassen.", False),
    "ohne-beschreibung": ("Seiten ohne Google-Beschreibung", "Google sucht sich dort selbst einen Text aus.", "Beschreibung in Yoast eintragen.", False),
    "duenne-seiten": ("Seiten fast ohne Text", "Solche Seiten bringen bei Google nichts.", "Ausfüllen oder aus Google nehmen.", False),
}
# Nur im PDF: für dich ohne direkten Nutzen, für die Betreuung der Website schon
NUR_PDF = ("psi-best-practices", "psi-seo", "psi-accessibility")
BESCHAEDIGT = re.compile(r'["\\]|%22|%5c', re.I)


def thema_ids(key):
    """Prüfpunkt → Thema/Themen in der Mail. Auch für gemerkte Schlüssel der Vorwoche."""
    stamm, _, rest = key.partition("|")
    if stamm in NUR_PDF:
        return []
    if stamm == "intern-kaputt":
        adressen = rest.split("|")
        return (["kontaktlinks"] if any(BESCHAEDIGT.search(a) for a in adressen) else []) + (["dateien"] if any(not BESCHAEDIGT.search(a) for a in adressen) else [])
    stamm = {"psi-schlecht": "tempo", "psi-maessig": "tempo", "seite": "seiten", "ssl-ablauf": "ssl", "ssl-fehler": "ssl"}.get(stamm, stamm)
    return [stamm if stamm in THEMEN else key]


def tempo_schnitt(b, geraet):
    werte = [p["kategorien"].get("performance", 0) for p in b.pagespeed if not p["fehler"] and p["geraet"] == geraet]
    return round(sum(werte) / len(werte)) if werte else None


def seitenliste(seiten, n=3):
    seiten = sorted(set(seiten))
    if len(seiten) > 1 and all("/job/" in s for s in seiten):
        return f"in {len(seiten)} Stellenanzeigen"
    return "auf " + ", ".join("der Startseite" if s == "/" else s for s in seiten[:n]) + (f" und {len(seiten) - n} weiteren" if len(seiten) > n else "")


def themen(b):
    """Fehler und Warnungen, zu wenigen verständlichen Punkten zusammengefasst (wichtige zuerst)."""
    out = {}
    for p in b.punkte:
        if p["stufe"] == HINWEIS:
            continue
        for tid in thema_ids(p["key"]):
            t = out.setdefault(tid, {"id": tid, "punkte": [], "fehler": False})
            t["punkte"].append(p)
            t["fehler"] |= p["stufe"] == FEHLER
    for tid, t in out.items():
        titel, text, tun, wichtig = THEMEN.get(tid, (t["punkte"][0]["text"], "", "", None))
        if tid in ("kontaktlinks", "dateien"):
            betroffen = [k for k in b.kaputt if k["beschaedigt"] == (tid == "kontaktlinks")]
            if tid == "kontaktlinks" and betroffen:
                titel += " " + seitenliste([s for k in betroffen for s in k["seiten"]])
            elif betroffen:
                titel = " und ".join(mz(n, e, v) for n, e, v in (
                    (sum("ild" in k["art"] for k in betroffen), "Bild", "Bilder"), (sum("ild" not in k["art"] for k in betroffen), "Link/Datei", "Links/Dateien")) if n)
                titel += " fehlt" if len(betroffen) == 1 else " fehlen"
                text = "Betroffen: " + seitenliste([s for k in betroffen for s in k["seiten"]]).removeprefix("auf ").replace(" weiteren", " weitere") + "."
        elif tid == "tempo":
            h = tempo_schnitt(b, "mobile")
            c = tempo_schnitt(b, "desktop")
            if not t["fehler"]:
                titel = "Die Website könnte am Handy schneller laden"
            text = f"Google gibt {h} von 100 Punkten" + (f" (Computer: {c})" if c is not None else "") + ". Gut ist ab 90."
        elif tid in ("ohne-beschreibung", "duenne-seiten", "noindex", "langsame-seiten"):
            text += " Betroffen: " + ", ".join(t["punkte"][0]["details"][:3]) + ("." if len(t["punkte"][0]["details"]) <= 3 else " und weitere.")
        elif tid == "seiten":
            text += " Betroffen: " + ", ".join(kurz(p["key"].split("|", 1)[1]) for p in t["punkte"][:3]) + ("." if len(t["punkte"]) <= 3 else " und weitere.")
        elif tid == "ssl":
            text = t["punkte"][0]["text"] + ". " + text
        t.update(titel=titel, text=text, tun=tun, wichtig=t["fehler"] if wichtig is None else wichtig, neu=tid in getattr(b, "themen_neu", ()))
    folge = list(THEMEN)
    return sorted(out.values(), key=lambda t: (not t["wichtig"], folge.index(t["id"]) if t["id"] in THEMEN else 99))


def ueberblick(b):
    """Die wichtigsten Zahlen: (Bezeichnung, Wert, gut?)"""
    k, ids = b.kennzahlen, {t["id"] for t in themen(b)}
    z = [("Seiten erreichbar", f"{k.get('seiten_ok', 0)} von {k.get('seiten', 0)}", k.get("seiten_ok") == k.get("seiten")),
         ("Kontaktformular", "fehlt" if ids & {"kontaktseite-weg", "kontaktseite-ohne-formular"} else "vorhanden", not ids & {"kontaktseite-weg", "kontaktseite-ohne-formular"})]
    if k.get("browser_tests"):
        z.append(("Chrome, Firefox, Safari", "alles gut" if k["browser_ok"] == k["browser_tests"] else f"{k['browser_tests'] - k['browser_ok']} Probleme", k["browser_ok"] == k["browser_tests"]))
    for geraet, name in (("mobile", "Tempo am Handy"), ("desktop", "Tempo am Computer")):
        n = tempo_schnitt(b, geraet)
        if n is not None:
            z.append((name, f"{n} von 100", True if n >= 90 else None if n >= 50 else False))
    if "ssl_tage" in k:
        z.append(("Sicherheitszertifikat", f"noch {k['ssl_tage']} Tage", k["ssl_tage"] >= 14))
    recht = not any(p["bereich"] == "Rechtliches" for p in b.punkte)
    z.append(("Impressum, Datenschutz", "verlinkt" if recht else "bitte prüfen", recht))
    return z


def status_satz(ts):
    w, r = sum(t["wichtig"] for t in ts), sum(not t["wichtig"] for t in ts)
    if w:
        return "#c00000", mz(w, "wichtiger Punkt", "wichtige Punkte"), f"und {mz(r, 'Kleinigkeit', 'Kleinigkeiten')}" if r else "sonst ist alles in Ordnung"
    if r:
        return "#b8860b", mz(r, "Kleinigkeit", "Kleinigkeiten"), "nichts Dringendes"
    return "#1a7f37", "Alles in Ordnung", "nichts zu tun"


def anhang_text(b):
    return ["Website-Check: alle geprüften Punkte"] + (["Geschwindigkeit: ausführliche Messung mit Verbesserungen"] if any(p.get("details") for p in b.pagespeed) else [])


def mail_html(b, heute, logo_cid=None, mit_pdf=True):
    e, ts = html.escape, themen(b)
    farbe, gross, klein = status_satz(ts)
    h2 = '<h2 style="font-size:17px;margin:28px 0 0;padding-bottom:8px;border-bottom:2px solid #111111;color:#111111">{}</h2>'
    teile = []
    if logo_cid:
        teile.append(f'<img src="cid:{logo_cid}" alt="Papist Bau" width="190" style="display:block;border:0">')
    teile.append(f'<h1 style="font-size:20px;margin:14px 0 2px;color:#111111">Website-Check</h1><div style="font-size:14px;color:#555555">papist-bau.de · {heute:%d.%m.%Y}</div>'
                 f'<div style="margin:16px 0 0;padding:12px 16px;border-left:6px solid {farbe};background:#f5f5f5"><div style="font-size:21px;font-weight:bold;color:{farbe}">{gross}</div>'
                 f'<div style="font-size:15px;color:#333333;margin-top:2px">{klein}</div></div>')
    behoben = getattr(b, "themen_behoben", [])
    if behoben:
        teile.append('<div style="margin-top:12px;font-size:15px;line-height:1.45;color:#1a7f37"><b>Seit letztem Mal behoben:</b><br>' + "<br>".join("✓ " + e(t) for t in behoben) + "</div>")
    marke = ' <span style="font-size:12px;background:#111111;color:#ffffff;padding:1px 6px;border-radius:3px;white-space:nowrap">NEU</span>'
    for titel, wichtig in (("Wichtig", True), ("Kleinigkeiten", False)):
        gruppe = [t for t in ts if t["wichtig"] == wichtig]
        if not gruppe:
            continue
        teile.append(h2.format(titel))
        for i, t in enumerate(gruppe, 1):
            text = f'<div style="font-size:15px;line-height:1.45;color:#333333;margin-top:3px">{e(t["text"])}</div>' if t["text"] else ""
            tun = f'<div style="font-size:15px;line-height:1.45;color:#111111;margin-top:3px">→ {e(t["tun"])}</div>' if t["tun"] and wichtig else ""
            nummer = f"{i}. " if wichtig else ""
            teile.append(f'<div style="padding:12px 0;border-bottom:1px solid #cccccc"><div style="font-size:16px;font-weight:bold;line-height:1.35;color:#111111">{nummer}{e(t["titel"])}{marke if t["neu"] else ""}</div>{text}{tun}</div>')
    teile.append(h2.format("Auf einen Blick") + '<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">' + "".join(
        f'<tr><td style="padding:10px 8px 10px 0;border-bottom:1px solid #cccccc;font-size:15px;color:#111111">{e(n)}</td>'
        f'<td style="padding:10px 0;border-bottom:1px solid #cccccc;font-size:15px;font-weight:bold;text-align:right;white-space:nowrap;color:{ {True: "#1a7f37", None: "#b8860b", False: "#c00000"}[gut] }">{e(v)}</td></tr>'
        for n, v, gut in ueberblick(b)) + "</table>")
    if mit_pdf:
        teile.append('<p style="font-size:15px;line-height:1.5;color:#111111;margin:20px 0 0"><b>Im Anhang</b> zum Weiterleiten an die Betreuung deiner Website:' + "".join(f"<br>• {x}" for x in anhang_text(b)) + "</p>")
    return ('<!DOCTYPE html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
            f'<body style="margin:0;padding:18px;font-family:Arial,Helvetica,sans-serif;background:#ffffff"><div style="max-width:520px;margin:0 auto">{"".join(teile)}</div></body></html>')


def mail_text(b, heute):
    ts = themen(b)
    _, gross, klein = status_satz(ts)
    z = [f"Website-Check papist-bau.de, {heute:%d.%m.%Y}", f"{gross}{' ' if klein.startswith('und') else ', '}{klein}", ""]
    z += [f"Behoben: {t}" for t in getattr(b, "themen_behoben", [])]
    for titel, wichtig in (("WICHTIG", True), ("KLEINIGKEITEN", False)):
        gruppe = [t for t in ts if t["wichtig"] == wichtig]
        if gruppe:
            z += ["", titel]
        for t in gruppe:
            z += [f"- {t['titel']}" + (" (NEU)" if t["neu"] else "")] + ([f"  {t['text']}"] if t["text"] else []) + ([f"  -> {t['tun']}"] if t["tun"] and wichtig else [])
    z += ["", "AUF EINEN BLICK"] + [f"{n}: {v}" for n, v, _ in ueberblick(b)]
    return "\n".join(z + ["", "IM ANHANG"] + ["- " + x for x in anhang_text(b)] + [""])


# ── Ausführlicher Bericht (PDF) ──

BEREICHE = ["Erreichbarkeit", "Seiten", "Links", "Kontakt", "Tracking", "Datenschutz", "Rechtliches", "Browser",
            "Geschwindigkeit", "Suchmaschinen", "Sicherheit", "Technik"]


def farbe_punkte(n):
    return "#1a7f37" if n >= 90 else "#b8860b" if n >= 50 else "#c00000"


def bericht_html(b, heute):
    """Inhalt des PDFs: alles, was geprüft wurde, nach Bereichen."""
    f, w, h = b.anzahl(FEHLER), b.anzahl(WARNUNG), b.anzahl(HINWEIS)
    td = 'style="padding:6px 8px;border-bottom:1px solid #ddd;font-size:12px;vertical-align:top;overflow-wrap:anywhere"'
    teile = [f'<p style="font-size:13px;margin:12px 0 0">{b.kennzahlen.get("seiten", 0)} Seiten und {b.kennzahlen.get("links_geprueft", 0)} Links/Dateien geprüft: '
             f'<b>{mz(f, "Fehler", "Fehler")}, {mz(w, "Warnung", "Warnungen")}, {mz(h, "Hinweis", "Hinweise")}</b></p>']
    wichtig = [p for p in b.punkte if p["stufe"] == FEHLER]
    if wichtig:
        teile.append('<h2 style="font-size:16px;margin:18px 0 6px">Das Wichtigste</h2><ol style="padding-left:20px;margin:0;font-size:14px">'
                     + "".join(f'<li style="margin:4px 0"><b>{html.escape(p["bereich"])}:</b> {html.escape(p["text"])}</li>' for p in wichtig) + "</ol>")
    neu = [p for p in b.punkte if p.get("neu")]
    behoben = getattr(b, "behoben", [])
    if hasattr(b, "vorher_datum"):
        zeilen = ""
        if neu:
            zeilen += "".join(f'<li style="margin:3px 0"><b style="color:{STUFE_FARBE[p["stufe"]]}">NEU</b> {html.escape(p["text"])}</li>' for p in neu)
        if behoben:
            zeilen += "".join(f'<li style="margin:3px 0"><b style="color:#1a7f37">BEHOBEN</b> {html.escape(t)}</li>' for t in behoben)
        if not zeilen:
            zeilen = '<li>Keine Veränderung bei Fehlern und Warnungen.</li>'
        teile.append(f'<h2 style="font-size:16px;margin:20px 0 6px">Seit dem letzten Check ({datetime.date.fromisoformat(b.vorher_datum):%d.%m.%Y})</h2>'
                     f'<ul style="padding-left:18px;margin:0;font-size:13px">{zeilen}</ul>')

    # Probleme nach Bereich
    rang = {FEHLER: 0, WARNUNG: 1, HINWEIS: 2}
    for bereich in BEREICHE + sorted({p["bereich"] for p in b.punkte} - set(BEREICHE)):
        ps = sorted((p for p in b.punkte if p["bereich"] == bereich), key=lambda p: rang[p["stufe"]])
        gute = [t for bb, t in b.ok if bb == bereich]
        if not ps and not gute:
            continue
        z = []
        for p in ps:
            det = ""
            if p["details"]:
                mehr = len(p["details"]) - 40
                det = ('<div style="color:#444;font-size:12px;margin-top:3px">' + "<br>".join(html.escape(str(x)) for x in p["details"][:40])
                       + (f"<br>… und {mehr} weitere" if mehr > 0 else "") + "</div>")
            z.append(f'<tr><td {td} width="80"><b style="color:{STUFE_FARBE[p["stufe"]]}">{STUFE_TEXT[p["stufe"]]}</b></td>'
                     f'<td {td}>{html.escape(p["text"])}{det}</td></tr>')
        for t in gute:
            z.append(f'<tr><td {td} width="80"><b style="color:#1a7f37">OK</b></td><td {td}>{html.escape(t)}</td></tr>')
        teile.append(f'<h2 style="font-size:16px;margin:22px 0 6px;border-bottom:2px solid #111;padding-bottom:4px">{bereich}</h2>'
                     f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">{"".join(z)}</table>')

    # Browser-Tabelle
    if b.browser:
        spalten = list(dict.fromkeys((e["name"], e["geraet"]) for e in b.browser))
        th = 'style="padding:6px;font-size:12px;text-align:center;background:#eee"'
        z = []
        for u in dict.fromkeys(e["url"] for e in b.browser):
            zellen = ""
            for sp in spalten:
                e = next((e for e in b.browser if e["url"] == u and (e["name"], e["geraet"]) == sp), None)
                text = "–" if not e else html.escape(", ".join(e["maengel"])) or "OK"
                zellen += f'<td {td} align="center"><b style="color:{"#1a7f37" if text == "OK" else "#c00000"}">{text}</b></td>'
            z.append(f'<tr><td {td}>{kurz(u)}</td>{zellen}</tr>')
        teile.append('<h2 style="font-size:16px;margin:22px 0 6px;border-bottom:2px solid #111;padding-bottom:4px">Test in echten Browsern</h2>'
                     '<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">'
                     f'<tr><th {th}>Seite</th>' + "".join(f'<th {th}>{n}<br>{g}</th>' for n, g in spalten) + f'</tr>{"".join(z)}</table>'
                     '<div style="font-size:12px;color:#555;margin-top:4px">Geprüft: Seite lädt, Inhalt und Formular sichtbar (bei Stellenanzeigen nach Klick auf „Jetzt bewerben“), passt in die Breite, '
                     'Handymenü auf der Startseite öffnet sich. Formulare werden nicht abgeschickt.</div>')

    # PageSpeed-Tabelle
    if b.pagespeed:
        kopf = "".join(f'<th style="padding:6px;font-size:12px;text-align:center;background:#eee">{t}</th>'
                       for t in ("Seite", "Gerät", "Tempo", "Barriere&shy;frei", "Technik", "SEO", "LCP", "CLS", "TBT"))
        z = []
        for p in b.pagespeed:
            g = "Handy" if p["geraet"] == "mobile" else "PC"
            if p["fehler"]:
                z.append(f'<tr><td {td}>{kurz(p["url"])}</td><td {td}>{g}</td><td {td} colspan="7">nicht abrufbar ({html.escape(p["fehler"])})</td></tr>')
                continue
            zellen = "".join(f'<td {td} align="center"><b style="color:{farbe_punkte(p["kategorien"].get(k, 0))}">{p["kategorien"].get(k, "–")}</b></td>'
                             for k in ("performance", "accessibility", "best-practices", "seo"))
            z.append(f'<tr><td {td}>{kurz(p["url"])}</td><td {td}>{g}</td>{zellen}<td {td}>{p["lcp"]}</td><td {td}>{p["cls"]}</td><td {td}>{p["tbt"]}</td></tr>')
        quellen = sorted({p.get("quelle") for p in b.pagespeed if p.get("quelle")})
        quelle_text = ("Google PageSpeed Insights" if quellen == ["PageSpeed Insights"]
                       else "Google Lighthouse (gleiche Messung wie PageSpeed Insights)" if quellen == ["Lighthouse"] else "Google PageSpeed / Lighthouse")
        teile.append(f'<h2 style="font-size:16px;margin:22px 0 6px;border-bottom:2px solid #111;padding-bottom:4px">Geschwindigkeit: {quelle_text}</h2>'
                     f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">{kopf}{"".join(z)}</table>'
                     '<div style="font-size:12px;color:#555;margin-top:4px">Punkte von 0–100 (grün ab 90). LCP = Zeit bis der Hauptinhalt sichtbar ist (gut: unter 2,5 s), '
                     'CLS = Verrutschen beim Laden (gut: unter 0,1), TBT = Zeit, in der die Seite nicht reagiert (gut: unter 200 ms).</div>')
        feld = next((p for p in b.pagespeed if not p["fehler"] and p["geraet"] == "mobile" and p["feld"]["bewertung"]), None)
        if feld:
            fd = feld["feld"]
            bew = {"FAST": "gut", "AVERAGE": "verbesserungswürdig", "SLOW": "schlecht"}.get(fd["bewertung"], fd["bewertung"])
            teile.append(f'<p style="font-size:13px">Echte Besucher (Chrome-Daten der letzten 28 Tage, Handy): <b>{bew}</b>'
                         + (f' · LCP {fd["lcp_ms"] / 1000:.1f} s' if fd["lcp_ms"] else "")
                         + (f' · INP {fd["inp_ms"]} ms' if fd["inp_ms"] else "")
                         + (f' · CLS {fd["cls"]:.2f}' if fd["cls"] is not None else "") + "</p>")
        chancen = next((p["chancen"] for p in b.pagespeed if not p["fehler"] and p["geraet"] == "mobile" and p["chancen"]), [])
        if chancen:
            teile.append('<p style="font-size:13px;margin:8px 0 2px"><b>Größte Verbesserungsmöglichkeiten (Startseite, Handy):</b></p>'
                         '<ul style="font-size:13px;margin:0;padding-left:18px">' + "".join(f"<li>{html.escape(c)}</li>" for c in chancen) + "</ul>")
    if b.observatory and not b.observatory.get("fehler"):
        o = b.observatory
        teile.append(f'<p style="font-size:13px">Mozilla Observatory (Sicherheits-Einstellungen des Servers): Note <b>{o["note"]}</b> '
                     f'({o["punkte"]}/100, {o["bestanden"]} Tests bestanden, {o["fehlgeschlagen"]} nicht) – '
                     f'<a href="{o["link"]}">Details</a></p>')
    return "".join(teile)


def anhaenge(b, heute):
    """→ [(Dateiname, Überschrift, Inhalt)]; die Geschwindigkeit nur, wenn gemessen wurde."""
    a = [("Website-Check", "Website-Check papist-bau.de", bericht_html(b, heute))]
    if any(p.get("details") for p in b.pagespeed):
        a.append(("Geschwindigkeit", "Geschwindigkeit papist-bau.de", tempo_html(b, heute)))
    return a


# ── Ausführliche Geschwindigkeits-Auswertung (eigenes PDF zum Weitergeben) ──

# Messwert → (Name, Kurzform, Erklärung, gut bis, schlecht ab, Einheit); Grenzen von Google
MESSWERTE = {
    "first-contentful-paint": ("Erster Inhalt", "FCP", "Zeit, bis überhaupt etwas zu sehen ist", 1800, 3000, "ms"),
    "largest-contentful-paint": ("Hauptinhalt sichtbar", "LCP", "Zeit, bis das größte Bild oder der größte Text oben zu sehen ist", 2500, 4000, "ms"),
    "speed-index": ("Bildaufbau", "SI", "Wie zügig sich der sichtbare Bereich füllt", 3400, 5800, "ms"),
    "total-blocking-time": ("Blockierte Zeit", "TBT", "Zeit, in der die Seite nicht auf Antippen reagiert", 200, 600, "ms"),
    "cumulative-layout-shift": ("Verrutschen", "CLS", "Wie stark Inhalte beim Laden springen", 0.1, 0.25, ""),
}
MESSWERTE_PC = {"first-contentful-paint": (934, 1600), "largest-contentful-paint": (1200, 2400), "speed-index": (1311, 2300), "total-blocking-time": (150, 350)}

# Maßnahme → (Prüfungen bei Google: die erste vorhandene zählt, Überschrift, was zu tun ist)
MASSNAHMEN = {
    "bilder": (("modern-image-formats", "image-delivery-insight"), "Bilder in WebP oder AVIF umwandeln", "Bilder mit einem Bild-Plugin (z. B. Imagify oder ShortPixel) umwandeln und stärker komprimieren."),
    "bildgroesse": (("uses-responsive-images",), "Bilder in passender Größe ausliefern", "In Elementor eine kleinere Bildgröße wählen, statt das Original vom Browser verkleinern zu lassen."),
    "bildqualitaet": (("uses-optimized-images",), "Bilder stärker komprimieren", "JPEG-Bilder mit etwa 80–85 % Qualität speichern."),
    "bilder-spaeter": (("offscreen-images",), "Bilder weiter unten erst später laden", "„Lazy Load“ in WP Rocket auch für diese Bilder einschalten."),
    "hauptbild": (("prioritize-lcp-image", "lcp-discovery-insight"), "Das große Bild oben früher laden", "Das oberste Bild vorladen (Preload) und von Lazy Load ausnehmen."),
    "blockierend": (("render-blocking-resources", "render-blocking-insight"), "Dateien, die den Seitenaufbau aufhalten", "Kritisches CSS einbinden, übrige CSS- und JavaScript-Dateien verzögert laden (WP Rocket: Datei-Optimierung)."),
    "css": (("unused-css-rules",), "Ungenutztes CSS entfernen", "In WP Rocket „Ungenutztes CSS entfernen“ einschalten; nicht benötigte Plugins auf dieser Seite abschalten."),
    "js": (("unused-javascript",), "Ungenutztes JavaScript verringern", "Skripte nur auf den Seiten laden, die sie brauchen, oder erst nach der ersten Bedienung ausführen."),
    "js-alt": (("legacy-javascript", "legacy-javascript-insight"), "Veraltetes JavaScript ersetzen", "Design und Plugins aktualisieren."),
    "js-doppelt": (("duplicated-javascript", "duplicated-javascript-insight"), "Doppelt geladenes JavaScript entfernen", "Prüfen, welche Plugins dieselbe Bibliothek mitbringen."),
    "js-laufzeit": (("bootup-time",), "JavaScript rechnet lange", "Aufwendige Effekte und Plugins verringern."),
    "minify": (("unminified-css",), "CSS verkleinern", "„CSS verkleinern (Minify)“ in WP Rocket einschalten."),
    "minify-js": (("unminified-javascript",), "JavaScript verkleinern", "„JavaScript verkleinern (Minify)“ in WP Rocket einschalten."),
    "kompression": (("uses-text-compression",), "Textdateien komprimiert übertragen", "GZIP oder Brotli am Server auch für diese Dateien einschalten."),
    "http2": (("uses-http2", "modern-http-insight"), "Modernes Übertragungsverfahren (HTTP/2) nutzen", "Beim Webhoster HTTP/2 oder HTTP/3 einschalten lassen."),
    "server": (("server-response-time", "document-latency-insight"), "Server antwortet zu langsam", "Seiten-Cache prüfen, PHP-Version und Tarif beim Webhoster prüfen."),
    "cache": (("uses-long-cache-ttl", "cache-insight"), "Dateien länger im Browser speichern", "Speicherdauer (Cache-Control) für Bilder, CSS und Skripte auf ein Jahr setzen. Hilft vor allem beim zweiten Besuch."),
    "schrift": (("font-display", "font-display-insight"), "Text schon vor dem Laden der Schrift zeigen", "Für die Schriften „font-display: swap“ setzen."),
    "masse": (("unsized-images",), "Bildern feste Maße geben", "Breite und Höhe angeben, damit beim Laden nichts verrutscht."),
    "gewicht": (("total-byte-weight",), "Seite insgesamt zu groß", "Größte Dateien (siehe unten) verkleinern oder weglassen."),
    "dom": (("dom-size", "dom-size-insight"), "Seite hat sehr viele Elemente", "Verschachtelte Elementor-Bereiche vereinfachen."),
    "animation": (("efficient-animated-content",), "GIFs durch Videos ersetzen", "Bewegte GIFs als MP4 oder WebM einbinden."),
    "umleitung": (("redirects",), "Weiterleitungen vermeiden", "Direkt auf die endgültige Adresse verlinken."),
}


def groesse(n):
    n = (n or 0) / 1024
    return f"{n / 1024:.1f} MB".replace(".", ",") if n >= 1000 else f"{n:.0f} KB"


def dauer(ms):
    return f"{ms / 1000:.1f} s".replace(".", ",") if ms >= 1000 else f"{ms:.0f} ms"


def dateiname(url, n=88):
    """Adresse lesbar kürzen: eigene Seite ohne Domain, ohne Anhängsel hinter dem Fragezeichen."""
    u = str(url or "").split("?")[0].split("#")[0]
    if u.startswith("data:"):
        return "(im Quelltext eingebettet)"
    u = re.sub(r"^https?://(www\.)?papist-bau\.de(?=/)", "", u)
    u = re.sub(r"^https?://", "", u)
    return u if len(u) <= n else u[:n // 3] + " … " + u[-(n - n // 3 - 3):]


def tempo_details(lh):
    """Alles für die ausführliche Auswertung aus einem Lighthouse-Ergebnis (fehlende Teile bleiben leer)."""
    au = lh.get("audits", {})

    def liste(name):
        i = (au.get(name, {}).get("details") or {}).get("items")
        return [x for x in i if isinstance(x, dict)] if isinstance(i, list) else []

    d = {"werte": {k: au[k]["numericValue"] for k in MESSWERTE if isinstance(au.get(k, {}).get("numericValue"), (int, float))}}
    d["massnahmen"] = []
    for mid, (namen, _, _) in MASSNAHMEN.items():
        a = next((au[n] for n in namen if n in au), None)
        if not a or a.get("score") is None or a["score"] >= 0.9:
            continue
        name = next(n for n in namen if n in au)
        det, items = a.get("details") or {}, liste(name)
        ms = max([det.get("overallSavingsMs") or 0] + [v for k, v in (a.get("metricSavings") or {}).items() if k in ("FCP", "LCP", "TBT") and v])
        dateien = []
        for i in items:
            if i.get("url"):
                dateien.append({"url": i["url"], "gesamt": i.get("totalBytes"), "bytes": i.get("wastedBytes"), "ms": i.get("wastedMs") or (i.get("total") if mid == "js-laufzeit" else None)})
        d["massnahmen"].append({"id": mid, "ms": ms, "bytes": sum(x["bytes"] or 0 for x in dateien) if mid not in ("cache", "gewicht") else 0,
                                "wert": str(a.get("displayValue") or "").replace("\xa0", " "), "dateien": dateien})
    d["arten"] = [{"art": i.get("resourceType"), "zahl": i.get("requestCount", 0), "bytes": i.get("transferSize", 0)} for i in liste("resource-summary")]
    anfragen = [i for i in liste("network-requests") if i.get("url")]
    d["dateien"] = [{"url": i["url"], "bytes": i.get("transferSize", 0), "art": i.get("resourceType", "")}
                    for i in sorted(anfragen, key=lambda i: -(i.get("transferSize") or 0))[:10]]
    d["fremd"] = [{"name": str(i.get("entity") if not isinstance(i.get("entity"), dict) else i["entity"].get("text")), "bytes": i.get("transferSize", 0), "ms": i.get("mainThreadTime") or 0}
                  for i in (liste("third-party-summary") or liste("third-parties-insight"))]
    d["server_ms"] = next((i.get("responseTime") for i in liste("server-response-time")), None)
    teile = liste("largest-contentful-paint-element") + liste("lcp-breakdown-insight")
    knoten = [t for t in teile if t.get("type") == "node"] + [i["node"] for t in teile for i in (t.get("items") or []) if isinstance(i, dict) and isinstance(i.get("node"), dict)]
    d["lcp_element"] = next((str(k.get("nodeLabel") or "").replace("\n", " ")[:120] for k in knoten if k.get("nodeLabel")), "")
    d["film"] = [{"ms": i.get("timing", 0), "bild": i["data"]} for i in liste("screenshot-thumbnails") if str(i.get("data", "")).startswith("data:image/")]
    d["maengel"] = []
    for kat in ("accessibility", "best-practices", "seo"):
        for ref in lh.get("categories", {}).get(kat, {}).get("auditRefs", []):
            a = au.get(ref.get("id"), {})
            if a.get("score") is not None and a["score"] < 0.9 and a.get("scoreDisplayMode") != "informative":
                bsp = [str((i.get("node") or {}).get("nodeLabel") or i.get("description") or "").replace("\n", " ")[:70] for i in liste(ref["id"]) if isinstance(i.get("node") or {}, dict)]
                d["maengel"].append({"kat": kat, "titel": str(a.get("title", "")), "zahl": len(bsp), "beispiele": [x for x in dict.fromkeys(bsp) if x][:3]})
    return d


def messwert_stufe(name, wert, geraet):
    gut, schlecht = MESSWERTE[name][3:5]
    if geraet == "desktop":
        gut, schlecht = MESSWERTE_PC.get(name, (gut, schlecht))
    return "#1a7f37" if wert <= gut else "#b8860b" if wert <= schlecht else "#c00000"


def tempo_werte(b):
    """Punkte je Seite und Gerät, z. B. {"/|mobile": 73}"""
    return {f"{kurz(p['url'])}|{p['geraet']}": p["kategorien"].get("performance", 0) for p in b.pagespeed if not p["fehler"]}


def tempo_html(b, heute):
    e = html.escape
    ok = [p for p in b.pagespeed if not p["fehler"] and p.get("details")]
    geraete = {"mobile": "Handy", "desktop": "Computer"}
    seiten = list(dict.fromkeys(p["url"] for p in ok))

    def name(u):
        return "Startseite" if kurz(u) == "/" else kurz(u)

    td = "padding:5px 7px;border-bottom:1px solid #ddd;font-size:11.5px;vertical-align:top;overflow-wrap:break-word"

    def tabelle(kopf, zeilen, rechts=()):
        k = "".join(f'<th style="padding:5px 7px;font-size:11px;background:#eee;text-align:{"right" if i in rechts else "left"}">{x}</th>' for i, x in enumerate(kopf))
        z = "".join('<tr style="break-inside:avoid">' + "".join(f'<td style="{td};{"text-align:right;white-space:nowrap" if i in rechts else ""}">{x}</td>' for i, x in enumerate(r)) + "</tr>" for r in zeilen)
        return f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;margin:4px 0 10px"><thead><tr>{k}</tr></thead><tbody>{z}</tbody></table>'

    def h2(t, neue_seite=False):
        return f'<h2 style="font-size:16px;margin:{"0" if neue_seite else "20px"} 0 6px;border-bottom:2px solid #111;padding-bottom:4px;break-after:avoid;{"break-before:page" if neue_seite else ""}">{t}</h2>'

    def h3(t):
        return f'<h3 style="font-size:13px;margin:14px 0 2px;break-after:avoid">{t}</h3>'

    def text(t):
        return f'<p style="font-size:12px;line-height:1.45;margin:4px 0">{t}</p>'

    def farbig(t, farbe):
        return f'<b style="color:{farbe}">{t}</b>'

    finde = {(p["url"], p["geraet"]): p for p in ok}
    t = []
    # 1. Überblick mit Verlauf
    verlauf = getattr(b, "verlauf", [])[-6:]
    t.append(h2("Punkte von Google (0–100, gut ab 90)"))
    zeilen = []
    for u in seiten:
        for g in geraete:
            p = finde.get((u, g))
            if not p:
                continue
            n = p["kategorien"].get("performance", 0)
            alt = [v["werte"].get(f"{kurz(u)}|{g}") for v in verlauf]
            zeilen.append([e(name(u)), geraete[g]] + [str(a) if a is not None else "–" for a in alt] + [farbig(n, farbe_punkte(n))])
    t.append(tabelle(["Seite", "Gerät"] + [f"{datetime.date.fromisoformat(v['datum']):%d.%m.}" for v in verlauf] + ["heute"], zeilen, rechts=range(2, 3 + len(verlauf))))
    t.append(text("Einzelne Messungen schwanken, Unterschiede bis etwa 10 Punkte sind normal. Entscheidend ist der Trend über mehrere Wochen. "
                  "Gemessen wird wie bei Google PageSpeed Insights: das Handy mit gedrosselter Verbindung und Rechenleistung, also eher strenger als im Alltag."))
    # 2. Einzelwerte
    t.append(h2("Messwerte im Einzelnen"))
    zeilen = []
    for u in seiten:
        for g in geraete:
            p = finde.get((u, g))
            if p:
                w = p["details"]["werte"]
                zeilen.append([e(name(u)), geraete[g]] + [farbig(("0" if w[k] < 0.005 else f"{w[k]:.2f}".replace(".", ",")) if MESSWERTE[k][5] == "" else dauer(w[k]), messwert_stufe(k, w[k], g)) if k in w else "–" for k in MESSWERTE])
    t.append(tabelle(["Seite", "Gerät"] + [f"{v[0]} ({v[1]})" for v in MESSWERTE.values()], zeilen, rechts=range(2, 7)))
    t.append(tabelle(["Messwert", "Bedeutung", "Gut am Handy", "Schlecht am Handy"],
                     [[f"{v[0]} ({v[1]})", v[2], "bis " + (dauer(v[3]) if v[5] else str(v[3]).replace(".", ",")), "über " + (dauer(v[4]) if v[5] else str(v[4]).replace(".", ","))] for v in MESSWERTE.values()], rechts=(2, 3)))
    t.append(text("Grün = gut, gelb = verbesserungswürdig, rot = schlecht. Am Computer gelten strengere Grenzen."))
    feld = [p for p in ok if p["feld"].get("bewertung")]
    if feld:
        t.append(h3("Echte Besucher (Chrome-Daten der letzten 28 Tage)"))
        bew = {"FAST": "gut", "AVERAGE": "verbesserungswürdig", "SLOW": "schlecht"}
        t.append(tabelle(["Seite", "Gerät", "Bewertung", "Hauptinhalt (LCP)", "Reaktion (INP)", "Verrutschen (CLS)"],
                         [[e(name(p["url"])), geraete[p["geraet"]], bew.get(p["feld"]["bewertung"], e(str(p["feld"]["bewertung"]))), dauer(p["feld"]["lcp_ms"]) if p["feld"]["lcp_ms"] else "–",
                           dauer(p["feld"]["inp_ms"]) if p["feld"]["inp_ms"] else "–", f'{p["feld"]["cls"]:.2f}'.replace(".", ",") if p["feld"]["cls"] is not None else "–"] for p in feld], rechts=(3, 4, 5)))
    # 3. Maßnahmen über alle Seiten
    alle = {}
    for p in ok:
        for m in p["details"]["massnahmen"]:
            alle.setdefault(m["id"], []).append((p, m))
    folge = sorted(alle, key=lambda i: (-max(m["ms"] for _, m in alle[i]), -max(m["bytes"] for _, m in alle[i])))
    t.append(h2("Was am meisten bringt", neue_seite=True))
    t.append(text("Sortiert nach der größten möglichen Zeitersparnis auf einer Seite. Die Werte sind Schätzungen von Google und lassen sich nicht einfach zusammenzählen."))
    zeilen = []
    for n, i in enumerate(folge, 1):
        _, titel, tun = MASSNAHMEN[i]
        ms, by = max(m["ms"] for _, m in alle[i]), max(m["bytes"] for _, m in alle[i])
        wo = ", ".join(f"{e(name(u))} ({' + '.join(geraete[g] for g in geraete if any(p['url'] == u and p['geraet'] == g for p, _ in alle[i]))})" for u in seiten if any(p["url"] == u for p, _ in alle[i]))
        zeilen.append([str(n), f"<b>{e(titel)}</b><br>{e(tun)}<br><span style=\"color:#666\">{wo}</span>", "bis " + dauer(ms) if ms >= 50 else "–", "bis " + groesse(by) if by >= 1024 else "–"])
    t.append(tabelle(["Nr.", "Maßnahme", "Zeit", "Daten"], zeilen, rechts=(2, 3)) if zeilen else text("Google hat keine Verbesserungen vorgeschlagen."))
    # 4. Jede Seite im Detail
    arten = {"image": "Bilder", "script": "JavaScript", "stylesheet": "CSS", "font": "Schriften", "document": "Grundgerüst (HTML)", "media": "Videos/Audio", "other": "Sonstiges", "third-party": "davon von fremden Servern"}
    for u in seiten:
        t.append(h2(f"Im Detail: {e(name(u))}", neue_seite=True))
        hd, pc = finde.get((u, "mobile")), finde.get((u, "desktop"))
        p = hd or pc
        d = p["details"]
        if d["film"]:
            t.append(h3(f"So baut sich die Seite auf ({geraete[p['geraet']]})"))
            t.append('<div style="display:flex;gap:6px;margin:6px 0 10px;break-inside:avoid">' + "".join(
                f'<div style="flex:1;text-align:center;font-size:10.5px"><img src="{e(f["bild"])}" style="width:100%;border:1px solid #bbb;display:block"><div style="margin-top:3px">{dauer(f["ms"])}</div></div>' for f in d["film"][:8]) + "</div>")
        fakten = []
        if d["server_ms"] is not None:
            fakten.append(f"Antwortzeit des Servers: <b>{dauer(d['server_ms'])}</b> (gut: unter 600 ms)")
        if d["lcp_element"]:
            fakten.append(f"Größter Inhalt oben (LCP): „{e(d['lcp_element'])}“")
        if fakten:
            t.append(text("<br>".join(fakten)))
        gesamt = {g: next((a for a in x["details"]["arten"] if a["art"] == "total"), None) for g, x in (("mobile", hd), ("desktop", pc)) if x}
        zeilen = []
        for art, bez in list(arten.items()) + [("total", "<b>Gesamt</b>")]:
            zelle = []
            for x in (hd, pc):
                a = next((a for a in x["details"]["arten"] if a["art"] == art), None) if x else None
                zelle += [str(a["zahl"]), groesse(a["bytes"])] if a and a["zahl"] else ["–", "–"]
            if any(z != "–" for z in zelle):
                zeilen.append([bez] + zelle)
        if any(gesamt.values()):
            t.append(h3("Datenmenge") + tabelle(["Art", "Handy: Dateien", "Größe", "Computer: Dateien", "Größe"], zeilen, rechts=(1, 2, 3, 4)))
        if d["dateien"]:
            t.append(h3("Die 10 größten Dateien") + tabelle(["Datei", "Größe"], [[e(dateiname(f["url"])), groesse(f["bytes"])] for f in d["dateien"]], rechts=(1,)))
        if d["fremd"]:
            t.append(h3("Fremde Anbieter") + tabelle(["Anbieter", "Größe", "Rechenzeit"], [[e(f["name"]), groesse(f["bytes"]), dauer(f["ms"])] for f in sorted(d["fremd"], key=lambda f: -f["bytes"])[:10]], rechts=(1, 2)))
        for m in sorted(d["massnahmen"], key=lambda m: (-m["ms"], -m["bytes"])):
            dateien = {f["url"]: f for f in reversed(m["dateien"]) if f["ms"] or f["bytes"] is None or f["bytes"] >= 1024}.values()
            if not dateien or m["id"] in ("http2", "gewicht"):
                continue
            spalten = [("gesamt", "Größe", groesse), ("bytes", "Ersparnis", groesse), ("ms", "Rechenzeit" if m["id"] == "js-laufzeit" else "Zeit", dauer)]
            spalten = [s for s in spalten if any(f[s[0]] for f in dateien)]
            fs = sorted(dateien, key=lambda f: -((f["ms"] if m["id"] in ("blockierend", "js-laufzeit") else f["bytes"] or f["gesamt"]) or 0))
            t.append(h3(e(MASSNAHMEN[m["id"]][1]) + (f' <span style="font-weight:normal;color:#555">– {e(m["wert"])}</span>' if m["wert"] else ""))
                     + tabelle(["Datei"] + [s[1] for s in spalten], [[e(dateiname(f["url"]))] + [s[2](f[s[0]]) if f[s[0]] else "–" for s in spalten] for f in fs[:8]], rechts=range(1, 1 + len(spalten)))
                     + (text(f"… und {len(fs) - 8} weitere Dateien") if len(fs) > 8 else ""))
    # 5. Übrige Google-Prüfungen
    t.append(h2("Weitere Google-Bewertungen", neue_seite=True))
    kats = {"accessibility": "Barrierefreiheit", "best-practices": "Technik", "seo": "Suchmaschinen"}
    t.append(tabelle(["Seite", "Gerät"] + list(kats.values()), [[e(name(p["url"])), geraete[p["geraet"]]] + [farbig(p["kategorien"].get(k, "–"), farbe_punkte(p["kategorien"].get(k, 0))) for k in kats] for p in ok], rechts=(2, 3, 4)))
    funde = {}
    for p in ok:
        for m in p["details"]["maengel"]:
            x = funde.setdefault((m["kat"], m["titel"]), {"seiten": set(), "beispiele": []})
            x["seiten"].add(name(p["url"]))
            x["beispiele"] += [y for y in m["beispiele"] if y not in x["beispiele"]]
    if funde:
        t.append(tabelle(["Bereich", "Beanstandung", "Seiten"], [[kats[k], e(titel) + (f'<br><span style="color:#666">z. B. {e(" · ".join(x["beispiele"][:3]))}</span>' if x["beispiele"] else ""), e(", ".join(sorted(x["seiten"])))]
                                                                     for (k, titel), x in funde.items()]))
    fehlend = [f"{name(p['url'])} ({geraete[p['geraet']]})" for p in b.pagespeed if p["fehler"]]
    if fehlend:
        t.append(text("Diesmal nicht messbar: " + e(", ".join(fehlend))))
    t.append(text('Selbst nachmessen: <a href="https://pagespeed.web.dev/analysis?url=https%3A%2F%2Fpapist-bau.de%2F">pagespeed.web.dev</a>'))
    return "".join(t)


def betreff(b, heute):
    _, gross, _ = status_satz(themen(b))
    return f"Website-Check KW {heute.isocalendar()[1]}: {gross}"


def baue_mail(b, heute, von, an):
    import tagesuebersicht as tu   # gleicher Ordner: Logo und Versand teilen
    m = email.message.EmailMessage()
    m["Subject"] = betreff(b, heute)
    m["From"] = email.utils.formataddr(("Papist Bau Website-Check", von))
    m["To"] = an
    m["Date"] = email.utils.localtime()
    m["Message-ID"] = email.utils.make_msgid(domain=von.split("@")[-1])
    cid = email.utils.make_msgid(domain=von.split("@")[-1])
    m.set_content(mail_text(b, heute))
    m.add_alternative(mail_html(b, heute, cid[1:-1]), subtype="html")
    m.get_payload()[1].add_related(tu.LOGO.read_bytes(), "image", "png", cid=cid, disposition="inline", filename="logo.png")
    for name, titel, inhalt in anhaenge(b, heute):
        seite = tu.pdf_seite(titel, "Einzelheiten", heute, inhalt)
        try:
            m.add_attachment(tu.als_pdf(seite), maintype="application", subtype="pdf", filename=f"{name}_{heute:%Y-%m-%d}.pdf")
        except Exception:      # lieber der Bericht als Webseite als gar keine Einzelheiten
            m.add_attachment(seite.encode("utf-8"), maintype="text", subtype="html", filename=f"{name}_{heute:%Y-%m-%d}.html")
    return m, tu.sende


# ── Ablauf ──

def pruefe_alles(mit_pagespeed=True, mit_browser=True):
    b = Bericht()
    pruefe_weiterleitungen(b)
    pruefe_zertifikat(b)
    robots, sitemap = sitemap_urls()
    if not sitemap:
        b.melde("Suchmaschinen", FEHLER, "Sitemap leer oder nicht erreichbar", key="sitemap")
    b.kennzahlen["sitemap_seiten"] = len(sitemap)
    seiten = crawle(b, sitemap)
    start = seiten.get(START, (abrufen(START), None))[0]
    if start["status"] != 200:
        b.melde("Erreichbarkeit", FEHLER, f"Startseite nicht erreichbar (Status {start['status'] or start['fehler']})", key="startseite")
    gut = pruefe_seiten(b, seiten, sitemap)
    pruefe_links(b, gut)
    pruefe_kontakt(b, seiten, gut)
    pruefe_tracking(b, seiten, gut)
    pruefe_recht(b, seiten, gut)
    pruefe_technik(b, start, robots)
    if mit_browser:
        pruefe_browser(b, gut)
    if mit_pagespeed:
        pruefe_pagespeed(b)
        pruefe_observatory(b)
    return b


def selbsttest():
    q = ('<html><head><title>Bad</title><meta name="description" content="x"><meta name="robots" content="noindex">'
         '<script>gtag("config", "G-ABC1234XYZ");</script><script src="https://www.googletagmanager.com/gtm.js?id=GTM-AB12CD"></script>'
         '</head><body><h1>A</h1><img src="/a.jpg"><img src="b.png" alt=""><a href="tel:+49 1">T</a><a href="/kontakt/#x">K</a>'
         '<form class="qodef-m-form"><input type="search" name="s"></form>'
         '<form class="wpforms-form"><input type="text"><input type="email"><textarea></textarea><input type="hidden"></form>'
         '<script>var nicht_gezaehlt = 1;</script><p>Wir freuen uns auf Ihre Anfrage</p></body></html>')
    s = zerlege("https://papist-bau.de/bad/", q)
    assert s.titel == "Bad" and s.beschreibung == "x" and "noindex" in s.robots and s.h1 == 1
    assert s.bilder_ohne_alt == 1
    assert ("https://papist-bau.de/a.jpg", "Bild") in s.ressourcen and ("https://papist-bau.de/bad/b.png", "Bild") in s.ressourcen
    assert len(kontaktformular(s)) == 1 and kontaktformular(s)[0]["felder"] == 3
    assert "nicht_gezaehlt" not in " ".join(s.text_teile) and "Anfrage" in " ".join(s.text_teile)
    t = tracking_ids(q)
    assert t == {"Google Analytics 4": {"G-ABC1234XYZ"}, "Google Tag Manager": {"GTM-AB12CD"}}, t
    assert tracking_ids('<div class="g-container">G-300x162</div>') == {}
    assert normalisiere("http://www.papist-bau.de/kontakt/#a") == "https://papist-bau.de/kontakt/"
    assert normalisiere("https://papist-bau.de") == "https://papist-bau.de/"
    assert ist_seite_intern("https://papist-bau.de/kontakt/") and not ist_seite_intern("https://papist-bau.de/wp-content/x.jpg")
    assert not ist_seite_intern("https://papist-bau.de/?s=bad") and not ist_seite_intern("https://example.com/")
    lh = {"categories": {"performance": {"score": 0.42}, "seo": {"score": 0.92}},
          "audits": {"largest-contentful-paint": {"displayValue": "5,1\xa0s", "score": 0.1},
                     "render-blocking-resources": {"title": "Blockierende Ressourcen", "score": 0.3, "details": {"overallSavingsMs": 1200}},
                     "unused-css": {"title": "CSS", "score": 0.5, "metricSavings": {"LCP": 300}},
                     "klein": {"title": "x", "score": 0.5, "details": {"overallSavingsMs": 50}},
                     "errors-in-console": {"score": 0, "details": {"items": [{"description": "TypeError: x"}]}}}}
    p = werte_lighthouse("https://papist-bau.de/", "mobile", lh,
                         {"overall_category": "SLOW", "metrics": {"CUMULATIVE_LAYOUT_SHIFT_SCORE": {"percentile": 12}}})
    assert p["kategorien"] == {"performance": 42, "seo": 92} and p["lcp"] == "5,1 s" and p["tbt"] == "–"
    assert [c.split(" (")[0] for c in p["chancen"]] == ["Blockierende Ressourcen", "CSS"] and p["konsole"] == ["TypeError: x"]
    assert p["feld"]["bewertung"] == "SLOW" and p["feld"]["cls"] == 0.12
    assert ist_archiv("https://papist-bau.de/tag/bad/") and ist_archiv("https://papist-bau.de/2025/04/")
    assert ist_archiv("https://papist-bau.de/team-category/team/") and not ist_archiv("https://papist-bau.de/kontakt/")
    assert not ist_seite_intern('https://papist-bau.de/job/x/"+49123\\"')
    # Ausführliche Geschwindigkeit: alte und neue Prüfungsnamen, fehlende Teile, Verlauf
    lh = {"categories": {"performance": {"score": 0.4}, "seo": {"score": 0.8, "auditRefs": [{"id": "link-text"}]}}, "audits": {
        "largest-contentful-paint": {"numericValue": 5100, "displayValue": "5,1 s", "score": 0.2},
        "render-blocking-insight": {"score": 0, "metricSavings": {"FCP": 1500}, "details": {"items": [{"url": "https://papist-bau.de/a<b>.css?x=1", "totalBytes": 2048, "wastedMs": 700}]}},
        "unused-css-rules": {"score": 1, "details": {"items": []}},
        "link-text": {"score": 0, "title": "Links <ohne> Text", "details": {"items": [{"node": {"nodeLabel": "Hier"}}]}}}}
    p = werte_lighthouse(START, "mobile", lh)
    assert [m["id"] for m in p["details"]["massnahmen"]] == ["blockierend"] and p["details"]["massnahmen"][0]["ms"] == 1500
    assert dateiname("https://papist-bau.de/a.css?x=1") == "/a.css" and len(dateiname("https://x.de/" + "a" * 300)) <= 90
    assert groesse(2048) == "2 KB" and groesse(3 * 1024 * 1024) == "3,0 MB" and dauer(1550) in ("1,5 s", "1,6 s") and dauer(80) == "80 ms"
    b = Bericht()
    b.pagespeed = [p, {**werte_lighthouse(START, "desktop", {}), "quelle": "Lighthouse"}, {"url": KONTAKTSEITE, "geraet": "mobile", "fehler": "x"}]
    vergleiche(b, {"datum": "2026-01-05", "keys": [], "kennzahlen": {"psi|/|mobile": {"performance": 33}}})
    m = tempo_html(b, datetime.date(2026, 1, 12))
    assert "05.01." in m and ">33<" in m and "/a&lt;b&gt;.css" in m and "Links &lt;ohne&gt; Text" in m and "nicht messbar" in m
    assert [v["datum"] for v in merkdaten(b, datetime.date(2026, 1, 12))["verlauf"]] == ["2026-01-05", "2026-01-12"]
    assert len(anhaenge(b, datetime.date(2026, 1, 12))) == 2 and len(anhaenge(Bericht(), datetime.date(2026, 1, 12))) == 1
    # Hintergrundbilder (auch mit \\/ und &quot; verpackt), Größenvarianten aus srcset nicht
    h = hintergrundbilder("https://papist-bau.de/x/", r'''<img srcset="https://papist-bau.de/wp-content/uploads/klein-300x1.jpg 300w">
        <div data-s="{&quot;url&quot;:&quot;https:\/\/papist-bau.de\/wp-content\/uploads\/a.jpg&quot;}" style="background:url(//papist-bau.de/wp-content/uploads/b.webp)">''')
    assert h == ["https://papist-bau.de/wp-content/uploads/a.jpg", "https://papist-bau.de/wp-content/uploads/b.webp"], h
    # Browser-Test: Bewertung ohne echten Browser
    assert js_fehler_text("TypeError: e.forEach is not a function. (In 'e.forEach(x)')") == js_fehler_text("e.forEach is not a function")
    basis = {"url": KONTAKTSEITE, "name": "Firefox", "geraet": "Handy", "fehler": None, "status": 200, "text": 900, "formular": True, "zu_breit": 0, "menue": None, "js": []}
    assert browser_probleme(basis, True) == [] and browser_probleme({**basis, "fehler": "TimeoutError"}, True) == ["lädt nicht"]
    assert browser_probleme({**basis, "formular": False, "zu_breit": 40, "menue": False}, True) == ["Formular nicht sichtbar", "zu breit", "Menü öffnet nicht"]
    assert browser_probleme({**basis, "formular": False}, False) == []
    b = Bericht()
    b.browser = [{**basis, "maengel": ["Formular nicht sichtbar"], "js": ["x"]}, {**basis, "name": "Chrome/Edge", "maengel": [], "js": ["x"]}]
    werte_browser(b)
    assert b.anzahl(FEHLER) == 1 and b.anzahl(WARNUNG) == 1 and b.kennzahlen["browser_ok"] == 1
    assert "Test in echten Browsern" in bericht_html(b, datetime.date(2026, 1, 12))
    vergleiche(b, {"datum": "2026-01-05", "keys": ["js-fehler|alt", "weg"], "texte": {"weg": "Weg"}})
    assert b.behoben == ["Weg"]
    b = Bericht()
    b.melde("Kontakt", FEHLER, "Kein Formular", key="k1")
    b.melde("Links", HINWEIS, "Umweg", key="k2")
    b.gut("Seiten", "Alles da")
    vergleiche(b, {"datum": "2026-01-05", "keys": ["alt"], "texte": {"alt": "Alter Fehler"}})
    assert b.punkte[0]["neu"] and not b.punkte[1]["neu"] and b.behoben == ["Alter Fehler"]
    heute = datetime.date(2026, 1, 12)
    h = bericht_html(b, heute)
    assert "NEU" in h and "BEHOBEN" in h and "Alter Fehler" in h
    assert betreff(b, heute) == "Website-Check KW 3: 1 wichtiger Punkt"
    # Kurze Mail: Themen, Reihenfolge, neu/behoben
    b = Bericht()
    kaputt = 'https://papist-bau.de/job/a/%22x'
    b.kaputt = [{"art": "Link", "url": kaputt, "seiten": ["/job/a/", "/job/b/"], "beschaedigt": True},
                {"art": "Bild", "url": "https://papist-bau.de/i.png", "seiten": ["/"], "beschaedigt": False}]
    b.melde("Browser", WARNUNG, "1 Programmfehler", key="js-fehler|x")
    b.melde("Links", FEHLER, "2 kaputte", key=f"intern-kaputt|{kaputt}|https://papist-bau.de/i.png")
    b.melde("Geschwindigkeit", WARNUNG, "Technik", key="psi-best-practices|u|mobile")
    b.melde("Sicherheit", HINWEIS, "nur im PDF", key="wp-version")
    b.melde("Neues", FEHLER, "Unbekannter Punkt", key="gibt-es-nicht|1")
    vergleiche(b, {"datum": "2026-01-05", "keys": ["js-fehler|alt", "google-fonts", "psi-maessig|u|mobile"], "texte": {}})
    ts = themen(b)
    assert [t["id"] for t in ts] == ["kontaktlinks", "gibt-es-nicht|1", "dateien", "js-fehler"], [t["id"] for t in ts]
    assert ts[0]["titel"].endswith("in 2 Stellenanzeigen") and ts[0]["neu"] and not ts[3]["neu"] and ts[2]["titel"] == "1 Bild fehlt"
    assert b.themen_behoben == [THEMEN["google-fonts"][0], THEMEN["tempo"][0]]
    m = mail_html(b, heute)
    assert "2 wichtige Punkte" in m and "nur im PDF" not in m and "Unbekannter Punkt" in m and "2 wichtige Punkte" in mail_text(b, heute)
    assert "Alles in Ordnung" in mail_html(Bericht(), heute) and all(len(v) == 4 for v in THEMEN.values())
    b = Bericht()
    b.melde("Kontakt", FEHLER, "Kein Formular", key="k1")
    assert merkdaten(b, heute)["keys"] == ["k1"]
    print("Selbsttest ok")


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--selbsttest", action="store_true")
    a.add_argument("--ausgabe")
    a.add_argument("--ohne-pagespeed", action="store_true")
    a.add_argument("--ohne-browser", action="store_true")
    a.add_argument("--vorher")
    a.add_argument("--merken")
    a = a.parse_args()
    if a.selbsttest:
        return selbsttest()
    heute = datetime.date.today()
    # Fremde Programme (Browser, Lighthouse) sollen das Mail-Passwort nicht in ihrer Umgebung sehen
    passwort = os.environ.pop("IMAP_PASSWORD", None)
    b = pruefe_alles(mit_pagespeed=not a.ohne_pagespeed, mit_browser=not a.ohne_browser)
    if passwort is not None:
        os.environ["IMAP_PASSWORD"] = passwort
    if a.vorher and os.path.exists(a.vorher):
        try:
            vergleiche(b, json.loads(pathlib.Path(a.vorher).read_text(encoding="utf-8")))
        except (ValueError, KeyError):
            pass
    if a.merken:
        pathlib.Path(a.merken).write_text(json.dumps(merkdaten(b, heute), ensure_ascii=False), encoding="utf-8")
    zahlen = (f"{b.kennzahlen.get('seiten', 0)} Seiten, {b.kennzahlen.get('links_geprueft', 0)} Links, "
              f"{b.anzahl(FEHLER)} Fehler, {b.anzahl(WARNUNG)} Warnungen, {b.anzahl(HINWEIS)} Hinweise; "
              f"Browser-Tests in Ordnung: {b.kennzahlen.get('browser_ok', 0)} von {b.kennzahlen.get('browser_tests', 0)} "
              f"({', '.join(n + ' ' + str(sum(1 for e in b.browser if e['name'] == n)) for _, n in BROWSER)}); "
              f"PageSpeed-Messungen: {sum(1 for p in b.pagespeed if not p['fehler'])} von {len(b.pagespeed)}")
    if a.ausgabe:
        ziel = pathlib.Path(a.ausgabe)
        ziel.mkdir(parents=True, exist_ok=True)
        (ziel / "mail.html").write_text(mail_html(b, heute), encoding="utf-8")
        (ziel / "mail.txt").write_text(mail_text(b, heute), encoding="utf-8")
        import tagesuebersicht as tu
        for name, titel, inhalt in anhaenge(b, heute):
            (ziel / f"{name}.pdf").write_bytes(tu.als_pdf(tu.pdf_seite(titel, "Einzelheiten", heute, inhalt)))
        print(f"Bericht geschrieben, nichts verschickt: {zahlen}")
        return
    m, sende = baue_mail(b, heute, os.environ["IMAP_USER"], os.environ["MAIL_AN"])
    sende(m)
    print(f"Verschickt: {zahlen}")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        raise
    except Exception as fehler:   # nur die Art des Fehlers: das Protokoll ist öffentlich
        print("FEHLER:", type(fehler).__name__, getattr(fehler, "code", None) or getattr(fehler, "smtp_code", "") or "")
        sys.exit(1)

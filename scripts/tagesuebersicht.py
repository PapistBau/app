"""
Tägliche Übersicht per Mail: laufende Projekte, Angebote (erstellt / ausstehend) und als PDF-Anhang alle offenen Projektaufgaben.
Liest nur (Tabellen projects, todos) und ändert nichts. Archivierte Projekte und erledigte Aufgaben bleiben außen vor – wie in der App.

Läuft als GitHub-Ablauf (.github/workflows/tagesuebersicht.yml). Zugangsdaten nur aus Umgebungsvariablen (GitHub Secrets).
WICHTIG: Repository und Protokolle sind öffentlich → dieses Skript gibt NUR Zahlen aus, nie Namen oder Fehlertexte mit Inhalt.

  tagesuebersicht.py                                      laden und verschicken
  tagesuebersicht.py --daten d.json --ausgabe ordner      nichts verschicken, nur Dateien zum Ansehen schreiben
  tagesuebersicht.py --selbsttest
"""

import argparse
import datetime
import email.message
import email.utils
import html
import json
import os
import pathlib
import shutil
import smtplib
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
from zoneinfo import ZoneInfo

SB_URL = os.environ.get("SUPABASE_URL", "https://bthbicznechsnnowkxjz.supabase.co").rstrip("/")
APP_LINK = "https://papistbau.github.io/app/"
TAGE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]

# (Typ in der App, Überschrift, Farbe) – Reihenfolge = Reihenfolge in Mail und PDF
MAIL_GRUPPEN = [
    ("laufend", "Laufende Projekte", "#1f6feb"),
    ("angebot-offen", "Angebote ausstehend", "#cf222e"),
    ("angebot", "Angebote erstellt", "#b87900"),
]
PDF_GRUPPEN = MAIL_GRUPPEN + [("anfrage", "Anfragen", "#8250df"), ("abgeschlossen", "Abgeschlossene Projekte", "#1a7f37")]
PRIO = {"hoch": 0, "mittel": 1, "niedrig": 2}


def e(wert):
    return html.escape(str(wert or "").strip())


def tag(iso):
    """2026-12-03 → 03.12.2026; Unlesbares bleibt, wie es ist."""
    try:
        return datetime.date.fromisoformat(iso[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return iso


def mz(n, eins, viele):
    return f"{n} {eins if n == 1 else viele}"


# ── Auswahl (gleiche Regeln wie in der App) ──

def gruppiere(projects, todos, gruppen):
    """→ [(Überschrift, Farbe, [(Projekt, [offene Aufgaben])])]"""
    offen = {}
    for t in todos:
        if t.get("projId") and not t.get("done"):
            offen.setdefault(str(t["projId"]), []).append(t)
    for liste in offen.values():
        liste.sort(key=lambda t: (PRIO.get(t.get("prio"), 1), t.get("due") or "9999"))
    out = []
    for typ, titel, farbe in gruppen:
        ps = [p for p in projects if p.get("typ") == typ and not p.get("archiviert")]
        ps.sort(key=lambda p: str(p.get("name") or "").strip().casefold())
        out.append((titel, farbe, [(p, offen.get(str(p["id"]), [])) for p in ps]))
    return out


def unterzeile(p):
    """Kunde · Ort, aber nur, was nicht schon im Projektnamen steht."""
    name = str(p.get("name") or "").casefold()
    teile = [str(p.get(k) or "").strip() for k in ("kunde", "ort")]
    return " · ".join(t for t in teile if t and t.casefold() not in name)


# ── Mail ──

def mail_html(projects, todos, heute, anhang):
    gruppen = gruppiere(projects, todos, MAIL_GRUPPEN)
    kacheln = "".join(
        f'<td width="33%" style="padding:10px 6px;text-align:center;border-top:4px solid {f};background:#f6f8fa">'
        f'<div style="font-size:26px;font-weight:bold;color:{f}">{len(ps)}</div><div style="font-size:12px;color:#57606a">{t}</div></td>'
        for t, f, ps in gruppen)
    teile = []
    for titel, farbe, ps in gruppen:
        zeilen = ""
        for p, auf in ps:
            unten = unterzeile(p)
            zeilen += (
                '<tr><td style="padding:8px 4px;border-bottom:1px solid #e5e8eb">'
                f'<div style="font-size:15px;color:#1f2328">{e(p.get("name"))}</div>'
                + (f'<div style="font-size:12px;color:#6e7781">{e(unten)}</div>' if unten else "")
                + '</td><td style="padding:8px 4px;border-bottom:1px solid #e5e8eb;text-align:right;white-space:nowrap;'
                f'font-size:12px;color:#9a6700">{mz(len(auf), "Aufgabe", "Aufgaben") if auf else ""}</td></tr>')
        zeilen = zeilen or '<tr><td style="padding:8px 4px;color:#6e7781">Keine</td></tr>'
        teile.append(f'<h2 style="font-size:17px;color:{farbe};margin:24px 0 4px">{titel} ({len(ps)})</h2>'
                     f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">{zeilen}</table>')
    hinweis = ("Alle offenen Projektaufgaben stehen im angehängten PDF." if anhang else "Zurzeit sind keine Projektaufgaben offen.")
    return (
        '<!DOCTYPE html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;padding:14px;font-family:Arial,Helvetica,sans-serif;background:#ffffff"><div style="max-width:640px;margin:0 auto">'
        f'<h1 style="font-size:21px;margin:0 0 12px;color:#1f2328">Übersicht {TAGE[heute.weekday()]}, {heute:%d.%m.%Y}</h1>'
        f'<table width="100%" cellpadding="0" cellspacing="4"><tr>{kacheln}</tr></table>'
        f'<p style="font-size:14px;color:#1f2328">{hinweis}</p>{"".join(teile)}'
        f'<p style="font-size:12px;color:#6e7781;margin-top:24px"><a href="{APP_LINK}">Zur App</a></p></div></body></html>')


def mail_text(projects, todos, heute):
    out = [f"Übersicht {TAGE[heute.weekday()]}, {heute:%d.%m.%Y}"]
    for titel, _, ps in gruppiere(projects, todos, MAIL_GRUPPEN):
        out += ["", f"{titel} ({len(ps)})"]
        out += [f"- {str(p.get('name') or '').strip()}" + (f" ({mz(len(a), 'Aufgabe', 'Aufgaben')})" if a else "") for p, a in ps]
    return "\n".join(out) + "\n"


# ── Aufgaben-PDF ──

PDF_CSS = """
@page{size:A4;margin:16mm 15mm 16mm;@bottom-right{content:"Seite " counter(page) " von " counter(pages);font:9px Arial;color:#6e7781}}
body{font-family:Arial,Helvetica,sans-serif;color:#1f2328;margin:0;font-size:12px;-webkit-print-color-adjust:exact}
h1{font-size:21px;margin:0}.sub{color:#57606a;margin:3px 0 14px}
h2{font-size:14px;margin:20px 0 6px;break-after:avoid}
.p{border-left:4px solid;padding:2px 0 2px 11px;margin:0 0 14px}
.n{font-weight:bold;font-size:13px;break-after:avoid}.k{color:#6e7781;font-size:11px;break-after:avoid}
.t{display:flex;gap:8px;margin-top:7px}.b{flex:none;width:11px;height:11px;border:1.3px solid #57606a;border-radius:2px;margin-top:1px}
.x{flex:1}.z{white-space:pre-wrap;color:#444c56;font-size:11px;line-height:1.4;margin-top:2px}
.r{color:#cf222e;font-weight:bold}.d{color:#57606a}
"""


def aufgaben_html(projects, todos, heute):
    """→ (HTML, Anzahl offener Aufgaben, Anzahl Projekte)"""
    teile, n_auf, n_proj = [], 0, 0
    for titel, farbe, ps in gruppiere(projects, todos, PDF_GRUPPEN):
        ps = [(p, a) for p, a in ps if a]
        if not ps:
            continue
        teile.append(f'<h2 style="color:{farbe}">{titel}</h2>')
        for p, auf in ps:
            n_proj += 1
            n_auf += len(auf)
            unten = unterzeile(p)
            teile.append(f'<div class="p" style="border-color:{farbe}"><div class="n">{e(p.get("name"))}</div>'
                         + (f'<div class="k">{e(unten)}</div>' if unten else ""))
            for t in auf:
                zusatz = ' <span class="r">· hoch</span>' if t.get("prio") == "hoch" else ""
                if t.get("due"):
                    spaet = t["due"] < heute.isoformat()
                    zusatz += f' <span class="{"r" if spaet else "d"}">· {"überfällig seit" if spaet else "bis"} {e(tag(t["due"]))}</span>'
                notiz = f'<div class="z">{e(t.get("notiz"))}</div>' if e(t.get("notiz")) else ""
                teile.append(f'<div class="t"><div class="b"></div><div class="x">{e(t.get("text"))}{zusatz}{notiz}</div></div>')
            teile.append("</div>")
    kopf = (f'<h1>Offene Projektaufgaben</h1><div class="sub">Papist Bau · {TAGE[heute.weekday()]}, {heute:%d.%m.%Y} · '
            f'{mz(n_auf, "Aufgabe", "Aufgaben")} in {mz(n_proj, "Projekt", "Projekten")}</div>')
    return (f'<!DOCTYPE html><html lang="de"><head><meta charset="utf-8"><title>Offene Projektaufgaben</title><style>{PDF_CSS}</style></head>'
            f'<body>{kopf}{"".join(teile)}</body></html>', n_auf, n_proj)


def als_pdf(seite):
    """Druckt die HTML-Seite mit Chrome (GitHub) bzw. Edge (Windows) als PDF."""
    browser = next((b for b in map(shutil.which, ("google-chrome", "chromium", "chrome")) if b), None)
    edge = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    browser = browser or (edge if os.path.exists(edge) else None)
    if not browser:
        raise RuntimeError("Kein Browser zum PDF-Drucken gefunden")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        quelle, ziel = pathlib.Path(d, "a.html"), pathlib.Path(d, "a.pdf")
        quelle.write_text(seite, encoding="utf-8")
        subprocess.run([browser, "--headless=new", "--disable-gpu", "--no-sandbox", "--no-first-run", "--no-pdf-header-footer",
                        f"--user-data-dir={pathlib.Path(d, 'profil')}", f"--print-to-pdf={ziel}", quelle.as_uri()],
                       check=True, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pdf = ziel.read_bytes()
    if not pdf.startswith(b"%PDF"):
        raise RuntimeError("PDF ist ungültig")
    return pdf


# ── Laden und Verschicken ──

def hole_json(req, pausen=(5, 20, 60)):
    """Nur lesend, darf also bei kurzen Verbindungsaussetzern wiederholt werden."""
    for pause in (*pausen, None):
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                return json.load(res)
        except OSError:   # URLError, Zeitüberschreitung, Verbindungsabbruch
            if pause is None:
                raise
            time.sleep(pause)


def lade(tabelle):
    key = os.environ["SUPABASE_SERVICE_KEY"]
    zeilen = []
    while True:
        req = urllib.request.Request(f"{SB_URL}/rest/v1/{tabelle}?select=data&order=id&offset={len(zeilen)}&limit=1000",
                                     headers={"apikey": key, "Authorization": "Bearer " + key})
        seite = hole_json(req)
        zeilen += [z["data"] for z in seite]
        if len(seite) < 1000:
            return zeilen


def baue_mail(projects, todos, heute, von, an):
    seite, n_auf, _ = aufgaben_html(projects, todos, heute)
    m = email.message.EmailMessage()
    m["Subject"] = f"Übersicht Projekte und Angebote {heute:%d.%m.%Y}"
    m["From"] = email.utils.formataddr(("Papist Bau App", von))
    m["To"] = an
    m["Date"] = email.utils.localtime()
    m["Message-ID"] = email.utils.make_msgid(domain=von.split("@")[-1])
    m.set_content(mail_text(projects, todos, heute))
    m.add_alternative(mail_html(projects, todos, heute, bool(n_auf)), subtype="html")
    if n_auf:
        m.add_attachment(als_pdf(seite), maintype="application", subtype="pdf", filename=f"Projektaufgaben_{heute:%Y-%m-%d}.pdf")
    return m, n_auf


def sende(m):
    with smtplib.SMTP(os.environ.get("SMTP_HOST", "smtp.strato.de"), 587, timeout=60) as s:
        s.starttls(context=ssl.create_default_context())   # ohne gültiges Zertifikat Abbruch, bevor das Passwort gesendet wird
        s.login(os.environ["IMAP_USER"], os.environ["IMAP_PASSWORD"])
        s.send_message(m)


def selbsttest():
    heute = datetime.date(2026, 1, 5)
    ps = [{"id": 1, "typ": "laufend", "name": "Bad <Muster>", "kunde": "Muster", "ort": "Testort"},
          {"id": 2, "typ": "laufend", "name": "Altes", "archiviert": True},
          {"id": 3, "typ": "angebot", "name": "Dach"}, {"id": 4, "typ": "abgeschlossen", "name": "Fertig"}]
    ts = [{"projId": 1, "text": "Später", "prio": "mittel"}, {"projId": "1", "text": "Eilig", "prio": "hoch", "due": "2026-01-02"},
          {"projId": 1, "text": "Erledigtes", "done": True}, {"projId": 2, "text": "Archiviertes"},
          {"projId": 4, "text": "Rest", "due": "2026-01-09"}, {"projId": None, "text": "Ohne Projekt"}]
    seite, n_auf, n_proj = aufgaben_html(ps, ts, heute)
    assert (n_auf, n_proj) == (3, 2)
    assert seite.index("Eilig") < seite.index("Später") < seite.index("Rest")
    assert "überfällig seit 02.01.2026" in seite and "bis 09.01.2026" in seite
    assert not any(w in seite for w in ("Erledigtes", "Archiviertes", "Ohne Projekt", "<Muster>"))
    h = mail_html(ps, ts, heute, True)
    assert "Montag, 05.01.2026" in h and "Laufende Projekte (1)" in h and "2 Aufgaben" in h and "Altes" not in h and "Fertig" not in h
    assert "Angebote ausstehend (0)" in mail_text(ps, ts, heute)
    assert unterzeile(ps[0]) == "Testort"
    print("Selbsttest ok")


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--selbsttest", action="store_true")
    a.add_argument("--daten")
    a.add_argument("--ausgabe")
    a = a.parse_args()
    if a.selbsttest:
        return selbsttest()
    heute = datetime.datetime.now(ZoneInfo("Europe/Berlin")).date() if os.name != "nt" else datetime.date.today()
    if a.daten:
        with open(a.daten, encoding="utf-8") as f:
            d = json.load(f)
        projects, todos = d["projects"], d["todos"]
    else:
        projects, todos = lade("projects"), lade("todos")
    if not projects:
        raise RuntimeError("Keine Projekte geladen")   # lieber Fehler als eine leere Übersicht
    if a.ausgabe:
        m, n = baue_mail(projects, todos, heute, "test@example.com", "test@example.com")
        ziel = pathlib.Path(a.ausgabe)
        ziel.mkdir(parents=True, exist_ok=True)
        (ziel / "mail.html").write_text(m.get_body(("html",)).get_content(), encoding="utf-8")
        for teil in m.iter_attachments():
            (ziel / teil.get_filename()).write_bytes(teil.get_content())
        print(f"Dateien geschrieben, {n} offene Aufgaben, nichts verschickt")
        return
    m, n = baue_mail(projects, todos, heute, os.environ["IMAP_USER"], os.environ["MAIL_AN"])
    sende(m)
    print(f"Verschickt: {len(projects)} Projekte gelesen, {n} offene Aufgaben")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        raise
    except Exception as fehler:   # nur die Art des Fehlers: das Protokoll ist öffentlich
        print("FEHLER:", type(fehler).__name__, getattr(fehler, "code", None) or getattr(fehler, "smtp_code", "") or "")
        sys.exit(1)

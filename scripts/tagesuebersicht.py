"""
Tägliche Übersicht per Mail: kurze Mail mit den Zahlen, dazu zwei PDFs:
„Projekte und Angebote“ (laufend, ausstehend, erstellt) und „Offene Projektaufgaben“.
Liest nur (Tabellen projects, todos) und ändert nichts. Archivierte Projekte und erledigte Aufgaben bleiben außen vor – wie in der App.

Läuft als GitHub-Ablauf (.github/workflows/tagesuebersicht.yml). Zugangsdaten nur aus Umgebungsvariablen (GitHub Secrets).
WICHTIG: Repository und Protokolle sind öffentlich → dieses Skript gibt NUR Zahlen aus, nie Namen oder Fehlertexte mit Inhalt.

  tagesuebersicht.py                                      laden und verschicken
  tagesuebersicht.py --daten d.json --ausgabe ordner      nichts verschicken, nur Dateien zum Ansehen schreiben
  tagesuebersicht.py --selbsttest
"""

import argparse
import base64
import datetime
import email.message
import email.utils
import html
import json
import os
import pathlib
import re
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

# (Typ in der App, Überschrift) – Reihenfolge = Reihenfolge in Mail und PDFs
MAIL_GRUPPEN = [("laufend", "Laufende Projekte"), ("angebot-offen", "Angebote ausstehend"), ("angebot", "Angebote erstellt")]
PDF_GRUPPEN = MAIL_GRUPPEN + [("anfrage", "Anfragen"), ("abgeschlossen", "Abgeschlossene Projekte")]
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
    """→ [(Überschrift, [(Projekt, [offene Aufgaben])])]"""
    offen = {}
    for t in todos:
        if t.get("projId") and not t.get("done"):
            offen.setdefault(str(t["projId"]), []).append(t)
    for liste in offen.values():
        liste.sort(key=lambda t: (PRIO.get(t.get("prio"), 1), t.get("due") or "9999"))
    out = []
    for typ, titel in gruppen:
        ps = [p for p in projects if p.get("typ") == typ and not p.get("archiviert")]
        ps.sort(key=lambda p: str(p.get("name") or "").strip().casefold())
        out.append((titel, [(p, offen.get(str(p["id"]), [])) for p in ps]))
    return out


def unterzeile(p):
    """Kunde · Ort, aber nur, was nicht schon im Projektnamen steht."""
    name = str(p.get("name") or "").casefold()
    teile = [str(p.get(k) or "").strip() for k in ("kunde", "ort")]
    return " · ".join(t for t in teile if t and t.casefold() not in name)


# ── Gestaltung der PDFs (Kopf wie auf dem Briefpapier) ──

LOGO = pathlib.Path(__file__).with_name("logo.png")
MONATE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"]

PDF_CSS = """
@page{size:A4;margin:14mm 15mm 16mm;@bottom-right{content:"Seite " counter(page) " von " counter(pages);font:9px Arial;color:#666}}
*{box-sizing:border-box}
body{font-family:Arial,Helvetica,sans-serif;color:#111;margin:0;font-size:12px;-webkit-print-color-adjust:exact}
header{display:flex;justify-content:space-between;align-items:flex-end;border-bottom:2px solid #111;padding-bottom:10px}
header img{height:58px}h1{font-size:23px;margin:0 0 3px}.sub{color:#555;font-size:12px}
h2{font-size:15px;margin:22px 0 9px;display:flex;justify-content:space-between;break-after:avoid}h2 span{font-weight:normal;color:#555}
.raster{display:grid;grid-template-columns:1fr 1fr;gap:9px}
.karte{border:1px solid #999;border-radius:3px;padding:10px 12px;break-inside:avoid;display:flex;flex-direction:column;min-height:58px}
.name{font-weight:bold;font-size:12.5px;line-height:1.3}.ku{color:#555;font-size:11px;margin-top:2px}
.auf{margin-top:auto;padding-top:7px;font-size:11px}
.projekt{border:1px solid #999;border-radius:3px;margin:0 0 11px;box-decoration-break:clone;-webkit-box-decoration-break:clone;padding-bottom:3px}
.zus{break-inside:avoid}
.ph{background:#ededed;padding:8px 12px}
.t{display:flex;gap:9px;padding:8px 12px;border-top:1px solid #ddd}.ph+.t{border-top:0}
.b{flex:none;width:12px;height:12px;border:1.4px solid #333;border-radius:2px;margin-top:1px}
.x{flex:1;min-width:0}.tt{font-weight:bold}.z{white-space:pre-wrap;color:#333;font-size:11px;line-height:1.45;margin-top:3px}
.lang{columns:2;column-gap:20px}.r{color:#c00000;font-weight:bold}.d{color:#555;font-weight:normal}
"""


def langes_datum(d):
    return f"{TAGE[d.weekday()]}, {d.day}. {MONATE[d.month - 1]} {d.year}"


def pdf_seite(titel, unten, heute, inhalt):
    logo = base64.b64encode(LOGO.read_bytes()).decode()
    return (f'<!DOCTYPE html><html lang="de"><head><meta charset="utf-8"><title>{titel}</title><style>{PDF_CSS}</style></head><body>'
            f'<header><div><h1>{titel}</h1><div class="sub">{langes_datum(heute)}{" · " + unten if unten else ""}</div></div>'
            f'<img src="data:image/png;base64,{logo}" alt="Papist Bau"></header>{inhalt}</body></html>')


def projektkopf(p):
    unten = unterzeile(p)
    return f'<div class="name">{e(p.get("name"))}</div>' + (f'<div class="ku">{e(unten)}</div>' if unten else "")


def uebersicht_html(projects, todos, heute):
    """PDF 1: jedes Projekt und jedes Angebot in einem eigenen Kasten."""
    teile = []
    for titel, ps in gruppiere(projects, todos, MAIL_GRUPPEN):
        karten = "".join(
            f'<div class="karte">{projektkopf(p)}'
            + (f'<div class="auf">{mz(len(a), "offene Aufgabe", "offene Aufgaben")}</div>' if a else "")
            + "</div>" for p, a in ps)
        teile.append(f'<h2>{titel}<span>{len(ps)}</span></h2><div class="raster">{karten}</div>')
    return pdf_seite("Projekte und Angebote", "", heute, "".join(teile))


def aufgaben_html(projects, todos, heute):
    """PDF 2: alle offenen Aufgaben je Projekt → (HTML, Anzahl Aufgaben, Anzahl Projekte)"""
    teile, n_auf, n_proj = [], 0, 0
    for titel, ps in gruppiere(projects, todos, PDF_GRUPPEN):
        ps = [(p, a) for p, a in ps if a]
        if not ps:
            continue
        teile.append(f"<h2>{titel}<span>{mz(sum(len(a) for _, a in ps), 'Aufgabe', 'Aufgaben')}</span></h2>")
        for p, auf in ps:
            n_proj += 1
            n_auf += len(auf)
            zeilen, laenge = [], 0
            for t in auf:
                zusatz = ' <span class="r">dringend</span>' if t.get("prio") == "hoch" else ""
                if t.get("due"):
                    spaet = t["due"] < heute.isoformat()
                    zusatz += f' <span class="{"r" if spaet else "d"}">{"überfällig seit" if spaet else "bis"} {e(tag(t["due"]))}</span>'
                notiz = str(t.get("notiz") or "").strip()
                if notiz:
                    notiz = f'<div class="z{" lang" if notiz.count(chr(10)) >= 12 else ""}">{e(notiz)}</div>'
                laenge += 2 + notiz.count(chr(10))
                zeilen.append(f'<div class="t"><div class="b"></div><div class="x"><div class="tt">{e(t.get("text"))}{zusatz}</div>{notiz}</div></div>')
            # Kurze Projekte bleiben ganz auf einer Seite; bei langen steht der Name nie allein am Seitenende
            kopf = f'<div class="ph">{projektkopf(p)}</div>'
            if laenge <= 30:
                teile.append(f'<div class="projekt zus">{kopf}{"".join(zeilen)}</div>')
            else:
                teile.append(f'<div class="projekt"><div class="zus">{kopf}{zeilen[0]}</div>{"".join(zeilen[1:])}</div>')
    unten = f'{mz(n_auf, "Aufgabe", "Aufgaben")} in {mz(n_proj, "Projekt", "Projekten")}'
    return pdf_seite("Offene Projektaufgaben", unten, heute, "".join(teile)), n_auf, n_proj


# ── Mail: nur die Zahlen, alles Weitere steht in den PDFs ──

def mail_zahlen(projects, todos, n_auf):
    return [(titel, len(ps)) for titel, ps in gruppiere(projects, todos, MAIL_GRUPPEN)] + [("Offene Projektaufgaben", n_auf)]


def mail_html(zahlen, heute, logo_cid):
    zeilen = "".join(
        f'<tr><td style="padding:13px 0;border-bottom:1px solid #cccccc;font-size:16px;color:#111111">{t}</td>'
        f'<td style="padding:13px 0;border-bottom:1px solid #cccccc;font-size:22px;font-weight:bold;text-align:right;color:#111111">{n}</td></tr>'
        for t, n in zahlen)
    return (
        '<!DOCTYPE html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;padding:18px;font-family:Arial,Helvetica,sans-serif;background:#ffffff"><div style="max-width:480px;margin:0 auto">'
        f'<img src="cid:{logo_cid}" alt="Papist Bau" width="190" style="display:block;border:0">'
        f'<h1 style="font-size:20px;margin:14px 0 0;padding-bottom:12px;border-bottom:2px solid #111111;color:#111111">{langes_datum(heute)}</h1>'
        f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">{zeilen}</table>'
        '<p style="font-size:15px;line-height:1.5;color:#111111;margin:18px 0">Die Einzelheiten stehen in den angehängten PDFs.</p>'
        f'<p style="font-size:15px;margin:0"><a href="{APP_LINK}" style="color:#111111">App öffnen</a></p></div></body></html>')


def mail_text(zahlen, heute):
    return "\n".join([langes_datum(heute), ""] + [f"{t}: {n}" for t, n in zahlen] + ["", "Die Einzelheiten stehen in den angehängten PDFs.", APP_LINK, ""])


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
    zahlen = mail_zahlen(projects, todos, n_auf)
    cid = email.utils.make_msgid(domain=von.split("@")[-1])
    m.set_content(mail_text(zahlen, heute))
    m.add_alternative(mail_html(zahlen, heute, cid[1:-1]), subtype="html")
    m.get_payload()[1].add_related(LOGO.read_bytes(), "image", "png", cid=cid, disposition="inline", filename="logo.png")
    anhaenge = [("Projekte_und_Angebote", uebersicht_html(projects, todos, heute))]
    if n_auf:
        anhaenge.append(("Projektaufgaben", seite))
    for name, inhalt in anhaenge:
        m.add_attachment(als_pdf(inhalt), maintype="application", subtype="pdf", filename=f"{name}_{heute:%Y-%m-%d}.pdf")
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
    h = uebersicht_html(ps, ts, heute)
    assert "Montag, 5. Januar 2026" in h and "Laufende Projekte<span>1<" in h and "2 offene Aufgaben" in h
    assert "Altes" not in h and "Fertig" not in h and "<Muster>" not in h
    z = mail_zahlen(ps, ts, n_auf)
    assert [n for _, n in z] == [1, 0, 1, 3] and "Angebote ausstehend: 0" in mail_text(z, heute)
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
        logo = "data:image/png;base64," + base64.b64encode(LOGO.read_bytes()).decode()
        (ziel / "mail.html").write_text(re.sub(r"cid:[^\"]+", logo, m.get_body(("html",)).get_content()), encoding="utf-8")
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

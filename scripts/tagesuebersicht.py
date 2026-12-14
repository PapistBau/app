"""
Tägliche Übersicht per Mail: kurze Mail mit den Zahlen, dazu drei PDFs:
„Projekte und Angebote“ (laufend, ausstehend, erstellt), „Offene Projektaufgaben“ und „To-dos“ (allgemeine To-do-Liste).
Liest nur (Tabellen projects, todos, allgtodos, kategorien) und ändert nichts. Archivierte Projekte und erledigte Aufgaben bleiben außen vor – wie in der App.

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

def todo_gruppen(allg, kategorien):
    """Allgemeine To-dos je Kategorie → [(Kategorie, [offene To-dos])].
    Kategorien mit TODAY/Heute zuerst, dann in der Reihenfolge des Anlegens; To-dos ohne gültige Kategorie
    (deren Kategorie gelöscht wurde – in der App unsichtbar) kommen ans Ende."""
    kats = sorted(kategorien, key=lambda k: (not re.search(r"today|heute", str(k.get("name") or ""), re.I), int(k.get("id") or 0)))
    ids = {str(k.get("id")) for k in kats}
    out = [(str(k.get("name") or "").strip() or "Ohne Namen", offen_sortiert(t for t in allg if str(t.get("katId")) == str(k.get("id"))))
           for k in kats]
    out.append(("Ohne Kategorie – in der App nicht sichtbar", offen_sortiert(t for t in allg if str(t.get("katId")) not in ids)))
    return [(k, a) for k, a in out if a]


def todos_html(allg, kategorien, heute):
    """PDF 3: allgemeine To-dos → (HTML, Anzahl)"""
    gruppen = todo_gruppen(allg, kategorien)
    n = sum(len(a) for _, a in gruppen)
    inhalt = "".join(kasten(f'<div class="name">{e(k)} ({len(a)})</div>', a, heute) for k, a in gruppen)
    return pdf_seite("To-dos", mz(n, "offenes To-do", "offene To-dos"), heute, inhalt), n


def gruppiere(projects, todos, gruppen):
    """→ [(Überschrift, [(Projekt, [offene Aufgaben])])]"""
    offen = {}
    for t in todos:
        if t.get("projId") and not t.get("done"):
            offen.setdefault(str(t["projId"]), []).append(t)
    for k in offen:
        offen[k] = offen_sortiert(offen[k])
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
h2{font-size:15px;margin:22px 0 9px;break-after:avoid}

.karte{border:1px solid #999;border-radius:3px;padding:6px 12px;margin-bottom:5px;break-inside:avoid;display:flex;justify-content:space-between;align-items:center;gap:16px}
.name{font-weight:bold;font-size:12.5px;line-height:1.3}.ku{color:#555;font-size:11px;margin-top:2px}
.karte .name,.karte .ku{display:inline}.karte .ku{margin-left:8px}.auf{flex:none;font-size:11px}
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
            f'<div class="karte"><div>{projektkopf(p)}</div>'
            + (f'<div class="auf">{mz(len(a), "offene Aufgabe", "offene Aufgaben")}</div>' if a else "")
            + "</div>" for p, a in ps)
        teile.append(f'<h2>{titel} ({len(ps)})</h2>{karten}')
    return pdf_seite("Projekte und Angebote", "", heute, "".join(teile))


def offen_sortiert(liste):
    """Offene Einträge wie in der App: zuletzt geändert oben (Reihenfolge der geladenen Liste), nur „dringend“ davor."""
    return sorted((t for t in liste if not t.get("done")), key=lambda t: t.get("prio") != "hoch")


def kasten(kopf, auf, heute):
    """Ein Kasten mit Kopfzeile und Aufgaben. Kurze Kästen bleiben auf einer Seite,
    bei langen steht der Kopf nie allein am Seitenende."""
    zeilen, laenge = [], 0
    for t in auf:
        zusatz = ' <span class="r">dringend</span>' if t.get("prio") == "hoch" else ""
        if t.get("due"):
            spaet = t["due"] < heute.isoformat()
            zusatz += f' <span class="{"r" if spaet else "d"}">{"überfällig seit" if spaet else "bis"} {e(tag(t["due"]))}</span>'
        notiz = str(t.get("notiz") or "").strip()
        laenge += 2 + notiz.count(chr(10))
        if notiz:
            notiz = f'<div class="z{" lang" if notiz.count(chr(10)) >= 12 else ""}">{e(notiz)}</div>'
        zeilen.append(f'<div class="t"><div class="b"></div><div class="x"><div class="tt">{e(t.get("text"))}{zusatz}</div>{notiz}</div></div>')
    kopf = f'<div class="ph">{kopf}</div>'
    if laenge <= 30:
        return f'<div class="projekt zus">{kopf}{"".join(zeilen)}</div>'
    return f'<div class="projekt"><div class="zus">{kopf}{zeilen[0]}</div>{"".join(zeilen[1:])}</div>'


def aufgaben_html(projects, todos, heute):
    """PDF 2: alle offenen Aufgaben je Projekt → (HTML, Anzahl Aufgaben, Anzahl Projekte)"""
    teile, n_auf, n_proj = [], 0, 0
    for titel, ps in gruppiere(projects, todos, PDF_GRUPPEN):
        ps = [(p, a) for p, a in ps if a]
        if not ps:
            continue
        teile.append(f"<h2>{titel} ({mz(sum(len(a) for _, a in ps), 'Aufgabe', 'Aufgaben')})</h2>")
        for p, auf in ps:
            n_proj += 1
            n_auf += len(auf)
            teile.append(kasten(projektkopf(p), auf, heute))
    unten = f'{mz(n_auf, "Aufgabe", "Aufgaben")} in {mz(n_proj, "Projekt", "Projekten")}'
    return pdf_seite("Offene Projektaufgaben", unten, heute, "".join(teile)), n_auf, n_proj


# ── Mail: nur die Zahlen, alles Weitere steht in den PDFs ──

def mail_zahlen(projects, todos, n_auf, n_todo):
    return [(titel, len(ps)) for titel, ps in gruppiere(projects, todos, MAIL_GRUPPEN)] + [("Offene Projektaufgaben", n_auf), ("Offene To-dos", n_todo)]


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
        # Neuere Edge-Fassungen kehren zurück, bevor das PDF fertig geschrieben ist → kurz warten, bis die Datei steht
        groesse, ende = -1, time.monotonic() + 60
        while time.monotonic() < ende:
            jetzt = ziel.stat().st_size if ziel.exists() else -1
            if jetzt > 0 and jetzt == groesse:
                break
            groesse = jetzt
            time.sleep(1)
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
    """Lädt wie die App (zuletzt geändert zuerst) – die Reihenfolge der Aufgaben in den PDFs entspricht so der App."""
    key = os.environ["SUPABASE_SERVICE_KEY"]
    zeilen = []
    while True:
        req = urllib.request.Request(f"{SB_URL}/rest/v1/{tabelle}?select=data&order=updated_at.desc,id.asc&offset={len(zeilen)}&limit=1000",
                                     headers={"apikey": key, "Authorization": "Bearer " + key})
        seite = hole_json(req)
        zeilen += [z["data"] for z in seite]
        if len(seite) < 1000:
            return zeilen


def baue_mail(projects, todos, allg, kategorien, heute, von, an):
    seite, n_auf, _ = aufgaben_html(projects, todos, heute)
    m = email.message.EmailMessage()
    m["Subject"] = f"Übersicht Projekte und Angebote {heute:%d.%m.%Y}"
    m["From"] = email.utils.formataddr(("Papist Bau App", von))
    m["To"] = an
    m["Date"] = email.utils.localtime()
    m["Message-ID"] = email.utils.make_msgid(domain=von.split("@")[-1])
    todo_seite, n_todo = todos_html(allg, kategorien, heute)
    zahlen = mail_zahlen(projects, todos, n_auf, n_todo)
    cid = email.utils.make_msgid(domain=von.split("@")[-1])
    m.set_content(mail_text(zahlen, heute))
    m.add_alternative(mail_html(zahlen, heute, cid[1:-1]), subtype="html")
    m.get_payload()[1].add_related(LOGO.read_bytes(), "image", "png", cid=cid, disposition="inline", filename="logo.png")
    anhaenge = [("Projekte_und_Angebote", uebersicht_html(projects, todos, heute))]
    if n_auf:
        anhaenge.append(("Projektaufgaben", seite))
    if n_todo:
        anhaenge.append(("ToDos", todo_seite))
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
    neu = [{"projId": 1, "text": "Neu geändert"}, {"projId": 1, "text": "Älter"}, {"projId": 1, "text": "Wichtig", "prio": "hoch"}]
    s2, _, _ = aufgaben_html(ps, neu, heute)
    assert s2.index("Wichtig") < s2.index("Neu geändert") < s2.index("Älter")
    assert "überfällig seit 02.01.2026" in seite and "bis 09.01.2026" in seite
    assert not any(w in seite for w in ("Erledigtes", "Archiviertes", "Ohne Projekt", "<Muster>"))
    h = uebersicht_html(ps, ts, heute)
    assert "Montag, 5. Januar 2026" in h and "Laufende Projekte (1)" in h and "2 offene Aufgaben" in h
    assert "Altes" not in h and "Fertig" not in h and "<Muster>" not in h
    ks = [{"id": 5, "name": "Werbung"}, {"id": 9, "name": "TODAY"}, {"id": 7, "name": "Leer"}]
    al = [{"katId": 5, "text": "Flyer"}, {"katId": "9", "text": "Anrufen", "prio": "hoch"}, {"katId": 9, "text": "Alt", "done": True},
          {"katId": 1, "text": "Verwaist"}]
    th, n_todo = todos_html(al, ks, heute)
    assert n_todo == 3 and th.index("TODAY (1)") < th.index("Werbung (1)") < th.index("Ohne Kategorie")
    assert "Alt" not in th and "Leer" not in th and "Verwaist" in th
    z = mail_zahlen(ps, ts, n_auf, n_todo)
    assert [n for _, n in z] == [1, 0, 1, 3, 3] and "Angebote ausstehend: 0" in mail_text(z, heute)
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
        allg, kategorien = d.get("allgtodos", []), d.get("kategorien", [])
    else:
        projects, todos = lade("projects"), lade("todos")
        allg, kategorien = lade("allgtodos"), lade("kategorien")
    if not projects:
        raise RuntimeError("Keine Projekte geladen")   # lieber Fehler als eine leere Übersicht
    if a.ausgabe:
        m, n = baue_mail(projects, todos, allg, kategorien, heute, "test@example.com", "test@example.com")
        ziel = pathlib.Path(a.ausgabe)
        ziel.mkdir(parents=True, exist_ok=True)
        logo = "data:image/png;base64," + base64.b64encode(LOGO.read_bytes()).decode()
        (ziel / "mail.html").write_text(re.sub(r"cid:[^\"]+", logo, m.get_body(("html",)).get_content()), encoding="utf-8")
        for teil in m.iter_attachments():
            (ziel / teil.get_filename()).write_bytes(teil.get_content())
        print(f"Dateien geschrieben, {n} offene Aufgaben, nichts verschickt")
        return
    m, n = baue_mail(projects, todos, allg, kategorien, heute, os.environ["IMAP_USER"], os.environ["MAIL_AN"])
    sende(m)
    print(f"Verschickt: {len(projects)} Projekte gelesen, {n} offene Aufgaben, {len(allg)} To-dos gelesen")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        raise
    except Exception as fehler:   # nur die Art des Fehlers: das Protokoll ist öffentlich
        print("FEHLER:", type(fehler).__name__, getattr(fehler, "code", None) or getattr(fehler, "smtp_code", "") or "")
        sys.exit(1)

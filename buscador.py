"""Buscador de casas de campo: recoge anuncios, filtra, avisa por Telegram
y guarda la ficha de cada anuncio en anuncios.json (para monitorizar desde el móvil).
Variables de entorno: IMAP_USER, IMAP_PASS, TG_TOKEN, TG_CHAT
"""
import email
import imaplib
import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import requests
import yaml
from bs4 import BeautifulSoup

CFG = yaml.safe_load(open("config.yaml", encoding="utf-8"))
DB = sqlite3.connect("vistos.db")
DB.execute("CREATE TABLE IF NOT EXISTS vistos (url TEXT PRIMARY KEY, fecha TEXT DEFAULT CURRENT_TIMESTAMP)")
RUTA_JSON = "anuncios.json"
MAX_REGISTROS = 2000

PRECIO = re.compile(r"(\d{1,3}(?:\.\d{3})+)\s*€")
TERRENO = [
    re.compile(r"(?:parcela|terreno|finca)[^\d]{0,15}(\d[\d.]*)\s*m", re.I),
    re.compile(r"(\d[\d.]*)\s*m²?\s*(?:de\s*)?(?:parcela|terreno|finca)", re.I),
]


def num(s):
    return int(s.replace(".", ""))


def desde_correo():
    c = CFG["correo"]
    M = imaplib.IMAP4_SSL(c["servidor"])
    M.login(os.environ["IMAP_USER"], os.environ["IMAP_PASS"])
    M.select("INBOX")
    desde = (date.today() - timedelta(days=3)).strftime("%d-%b-%Y")
    _, ids = M.search(None, "SINCE", desde)
    out = []
    for i in ids[0].split():
        _, data = M.fetch(i, "(BODY.PEEK[])")
        msg = email.message_from_bytes(data[0][1])
        if not any(r in msg.get("From", "").lower() for r in c["remitentes"]):
            continue
        for parte in msg.walk():
            if parte.get_content_type() != "text/html":
                continue
            html = parte.get_payload(decode=True).decode(parte.get_content_charset() or "utf-8", "ignore")
            for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
                if not any(p in a["href"] for p in c["patrones_enlace"]):
                    continue
                bloque = a
                for _ in range(3):
                    bloque = bloque.parent or bloque
                out.append({"fuente": msg.get("From", "correo"), "url": a["href"], "texto": bloque.get_text(" ", strip=True)})
    M.logout()
    return out


def desde_web():
    webs = CFG.get("webs") or []
    if not webs:
        return []
    from playwright.sync_api import sync_playwright

    out = []
    with sync_playwright() as p:
        nav = p.chromium.launch()
        pag = nav.new_page()
        for s in webs:
            pag.goto(s["url"], wait_until="domcontentloaded")
            pag.wait_for_timeout(3000)
            soup = BeautifulSoup(pag.content(), "html.parser")
            for it in soup.select(s["item"]):
                a = it.select_one(s["enlace"])
                if a and a.get("href"):
                    out.append({"fuente": s["nombre"], "url": urljoin(s["url"], a["href"]), "texto": it.get_text(" ", strip=True)})
        nav.close()
    return out


def evaluar(a):
    """Devuelve el anuncio con sus datos y si cumple los criterios (y si no, por qué)."""
    f = CFG["criterios"]
    t = a["texto"].lower()
    m = PRECIO.search(a["texto"])
    precio = num(m.group(1)) if m else None
    terreno = None
    for r in TERRENO:
        m = r.search(a["texto"])
        if m:
            terreno = num(m.group(1))
            break
    municipio = next((x for x in f["municipios"] if x in t), None)
    motivo = None
    if any(x in t for x in f["excluir"]):
        motivo = "palabra excluida"
    elif not municipio:
        motivo = "municipio fuera de zona"
    elif precio and precio > f["precio_max"]:
        motivo = "precio superior al máximo"
    elif terreno is not None and terreno < f["parcela_min_m2"]:
        motivo = "parcela pequeña"
    return {
        **a,
        "precio": precio,
        "terreno": terreno,
        "municipio": municipio,
        "piscina": "piscina" in t,
        "cumple": motivo is None,
        "motivo": motivo,
    }


def avisar(a):
    txt = (
        f"{'🏊 ' if a['piscina'] else ''}{a['precio'] or 'precio ?'} € · "
        f"{a['terreno'] or '?'} m² terreno\n{a['texto'][:200]}\n{a['url']}"
    )
    if os.environ.get("TG_TOKEN"):
        requests.post(
            f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage",
            data={"chat_id": os.environ["TG_CHAT"], "text": txt},
            timeout=20,
        )
    else:
        print(txt, "\n")


def cargar_registros():
    try:
        return json.load(open(RUTA_JSON, encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def guardar_registros(registros):
    with open(RUTA_JSON, "w", encoding="utf-8") as f:
        json.dump(registros[-MAX_REGISTROS:], f, ensure_ascii=False, indent=1)


def main():
    anuncios = []
    if os.environ.get("IMAP_USER"):
        anuncios += desde_correo()
    anuncios += desde_web()
    registros = cargar_registros()
    for a in anuncios:
        clave = a["url"].split("?")[0]
        if DB.execute("SELECT 1 FROM vistos WHERE url=?", (clave,)).fetchone():
            continue
        DB.execute("INSERT INTO vistos (url) VALUES (?)", (clave,))
        r = evaluar(a)
        registros.append({
            "fecha": datetime.now().isoformat(timespec="minutes"),
            "fuente": r["fuente"],
            "url": clave,
            "resumen": r["texto"][:300],
            "precio": r["precio"],
            "terreno_m2": r["terreno"],
            "municipio": r["municipio"],
            "piscina": r["piscina"],
            "cumple": r["cumple"],
            "motivo_descarte": r["motivo"],
        })
        if r["cumple"]:
            avisar(r)
    DB.commit()
    guardar_registros(registros)


if __name__ == "__main__":
    main()

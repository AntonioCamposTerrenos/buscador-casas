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

# Acepta "95.000 €", "95.000€", "95000 €", "95.000 euros" y "€ 95.000"
PRECIO = re.compile(r"(\d{1,3}(?:\.\d{3})+|\d{4,7})\s*(?:€|euros?\b)|€\s*(\d{1,3}(?:\.\d{3})+|\d{4,7})", re.I)
TERRENO = [
    re.compile(r"(?:parcela|terreno|finca)[^\d]{0,15}(\d[\d.]*)\s*m", re.I),
    re.compile(r"(\d[\d.]*)\s*m²?\s*(?:de\s*)?(?:parcela|terreno|finca)", re.I),
]


def num(s):
    return int(s.replace(".", ""))


MALAS = ("logo", "icon", "pixel", "track", "spacer", "facebook", "twitter", "instagram",
         "linkedin", "badge", "appstore", "googleplay", "beacon", "/open", "banner")


def imagen_valida(img):
    """Devuelve la URL de la foto si parece una foto de anuncio (no logo ni píxel de seguimiento)."""
    src = (img.get("src") or img.get("data-src") or "").strip()
    if not src.startswith("https://"):
        return None
    if any(m in src.lower() for m in MALAS) or "logo" in (img.get("alt") or "").lower():
        return None
    for k in ("width", "height"):
        v = re.sub(r"\D", "", img.get(k) or "")
        if v and int(v) < 60:
            return None
    if re.search(r"(width|height)\s*:\s*[0-5]?\d\s*px", img.get("style") or "", re.I):
        return None
    return src


def anuncios_de_html(html, fuente, patrones, out):
    """Extrae anuncios (enlace, texto, hasta 3 fotos) de un correo HTML. Junta los enlaces repetidos."""
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        if not any(p in a["href"] for p in patrones):
            continue
        clave = a["href"].split("?")[0]
        # Sube por la tarjeta del anuncio (hasta 24 niveles: los correos anidan muchas tablas)
        # sin entrar en un nivel que contenga enlaces de OTROS anuncios.
        bloque, bloque_texto, nivel = a, None, 0
        for nivel in range(24):
            if bloque_texto is None and nivel >= 3 and PRECIO.search(bloque.get_text(" ", strip=True)):
                bloque_texto = bloque          # el trozo más pequeño que ya incluye el precio
            padre = bloque.parent
            if padre is None or padre.name in ("body", "html", "[document]"):
                break
            otros = {x["href"].split("?")[0] for x in padre.find_all("a", href=True)
                     if any(p in x["href"] for p in patrones)}
            if otros - {clave}:
                break
            bloque = padre
        if bloque_texto is None and PRECIO.search(bloque.get_text(" ", strip=True)):
            bloque_texto = bloque
        texto = (bloque_texto or bloque).get_text(" ", strip=True)
        e = out.setdefault(clave, {"fuente": fuente, "url": a["href"], "texto": texto, "imagenes": []})
        if len(texto) > len(e["texto"]):
            e["texto"] = texto
        # Fotos: primero las del enlace y del bloque del texto, después las de toda la tarjeta
        # (en Fotocasa la foto va ENCIMA del precio, en un bloque aparte).
        for img in [*a.find_all("img"), *(bloque_texto or a).find_all("img"), *bloque.find_all("img")]:
            s_img = imagen_valida(img)
            if s_img and s_img not in e["imagenes"] and len(e["imagenes"]) < 3:
                e["imagenes"].append(s_img)


def desde_correo():
    c = CFG["correo"]
    M = imaplib.IMAP4_SSL(c["servidor"])
    M.login(os.environ["IMAP_USER"], os.environ["IMAP_PASS"])
    M.select("INBOX")
    desde = (date.today() - timedelta(days=3)).strftime("%d-%b-%Y")
    _, ids = M.search(None, "SINCE", desde)
    out = {}
    for i in ids[0].split():
        _, data = M.fetch(i, "(BODY.PEEK[])")
        msg = email.message_from_bytes(data[0][1])
        if not any(r in msg.get("From", "").lower() for r in c["remitentes"]):
            continue
        for parte in msg.walk():
            if parte.get_content_type() != "text/html":
                continue
            html = parte.get_payload(decode=True).decode(parte.get_content_charset() or "utf-8", "ignore")
            anuncios_de_html(html, msg.get("From", "correo"), c["patrones_enlace"], out)
    M.logout()
    return list(out.values())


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
    precio = num(m.group(1) or m.group(2)) if m else None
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
    elif precio and precio > f["precio_max"]:
        motivo = "precio superior al máximo"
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
        api = f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}"
        enviado = False
        if a.get("imagenes"):
            try:
                r = requests.post(api + "/sendPhoto", timeout=30,
                                  data={"chat_id": os.environ["TG_CHAT"], "photo": a["imagenes"][0], "caption": txt[:1000]})
                enviado = r.ok
            except requests.RequestException:
                enviado = False
        if not enviado:
            requests.post(api + "/sendMessage", data={"chat_id": os.environ["TG_CHAT"], "text": txt}, timeout=20)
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
            "imagenes": r.get("imagenes", []),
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

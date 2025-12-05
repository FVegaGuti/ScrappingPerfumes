import requests
from bs4 import BeautifulSoup
import mysql.connector
import time
import re
from urllib.parse import urljoin
from datetime import datetime

# ----------------------------
# CONFIG
# ----------------------------
BASE = "https://silkperfumes.cl"
COLLECTION_URL = BASE + "/collections/all?page={}"   # paginación
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

DB_CONFIG = {
    "host": "localhost",
    "user": "root",
    "password": "1233",
    "database": "solo_perfumes"
}

# Opciones
REQUEST_DELAY = 1.0   # segundos entre requests (respeta al servidor)
MAX_PAGES = 1       # límite de seguridad para no buclear infinitamente


# ----------------------------
# CONEXIÓN A MySQL
# ----------------------------
def get_db_connection():
    conn = mysql.connector.connect(**DB_CONFIG)
    return conn

# ----------------------------
# OBTENER URLs de productos desde la página de colecciones
# ----------------------------
def obtener_urls_por_pagina(page):
    url = COLLECTION_URL.format(page)
    print(f"[colección] visitando página {page}: {url}")
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.content, "html.parser")

    # Buscamos todos los links que apunten a /products/ -- esto es robusto para Shopify
    anchors = soup.find_all("a", href=True)
    urls = []
    for a in anchors:
        href = a["href"]
        # normalizar y filtrar enlaces a productos
        if href.startswith("/products/"):
            full = urljoin(BASE, href.split("?")[0])   # quitar parámetros si los hay
            if full not in urls:
                urls.append(full)

    print(f"  encontrados {len(urls)} links de productos en esta página")
    return urls


def obtener_todas_las_urls(max_pages=MAX_PAGES):
    todas = []
    pagina = 1

    while pagina <= max_pages:
        urls = obtener_urls_por_pagina(pagina)
        if not urls:
            print("  no hay más productos en esta página -> terminando paginación")
            break

        # Añadir solo URLs nuevas (evita duplicados por diseño de la web)
        added = 0
        for u in urls:
            if u not in todas:
                todas.append(u)
                added += 1

        print(f"  añadidas {added} URLs nuevas (total acumulado: {len(todas)})")
        pagina += 1
        time.sleep(REQUEST_DELAY)

    print(f"[fin paginación] total URLs encontradas: {len(todas)}")
    return todas


# ----------------------------
# SCRAPEAR PRODUCTO (extraer datos de la página de producto)
# ----------------------------
def scrapear_producto(url):
    print("Scrapeando:", url)
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.content, "html.parser")

    data = {"url": url, "nombre": None, "precio": None, "imagen": None, "descripcion": None, "marca": None, "categoria": None}

    # Nombre (h1 típico en temas de Shopify)
    h1 = soup.find("h1")
    if h1:
        data["nombre"] = h1.get_text(strip=True)

    # Intentos de capturar precio: varios selectores posibles
    price_text = None
    sel_candidates = [
        ".price__current",               # ← precio actual de Shopify
        ".price-item--sale",
        ".price-item--regular",
        ".product__price",
        ".product-price",
        ".product-single__price",
        ".price__default",
        ".price"
    ]

    for sel in sel_candidates:
        el = soup.select_one(sel)
        if el and el.get_text(strip=True):
            price_text = el.get_text(strip=True)
            break

    if price_text:
        print(f"[DEBUG PRECIO RAW] {url} -> '{price_text}'")  # Debug opcional

        # limpiar precio
        num = re.sub(r"[^\d,\.]", "", price_text)
        num = num.replace(".", "").replace(",", ".")  # Manejo seguro

        try:
            data["precio"] = float(num)
        except:
            data["precio"] = None

    if data["precio"] is None:
        print(f"[WARN] No se pudo obtener precio para: {url}")

    # Imagen principal: buscamos img dentro del contenedor de producto
    # img = None

    # el = soup.select_one(".card__main-image")
    # if el:
    #     # Primero chequeamos atributo 'data-src', si existe (lazy loading)
    #     img = el.get("data-src") or el.get("src")
    # else:
    #     img_selectors = [
    #         'img[data-media-id]',
    #         '.product__media--image img',
    #         '.product-single__photo img',
    #         ".featured-image img",
    #         ".product-image img",
    #         ".card__media"
    #     ]
    #     for sel in img_selectors:
    #         el = soup.select_one(sel)
    #         if el and el.get("src"):
    #             img = el.get("src")
    #             break

    # if img:
    #     data["imagen"] = urljoin(BASE, img)

    # Descripción: buscar contenedores típicos
    desc_sel = [".product-description", ".rte", ".product-single__description", "#ProductAccordion-product-template"]
    for sel in desc_sel:
        d = soup.select_one(sel)
        if d:
            data["descripcion"] = d.get_text("\n", strip=True)
            break

    # Marca o categoría: intentar extraer breadcrumbs o metadatos
    # breadcumbs suelen tener enlaces a collections o vendors
    vendor = None
    vendor_el = soup.find(attrs={"itemprop": "brand"})
    if vendor_el:
        vendor = vendor_el.get_text(strip=True)
    else:
        # buscar texto "Marca" o "Vendor" u other selectors
        vendor_candidate = soup.select_one(".product__vendor, .vendor, .product-vendor")
        if vendor_candidate:
            vendor = vendor_candidate.get_text(strip=True)
    data["marca"] = vendor

    # Categoría / Género dentro de la descripción
    categoria = None

    # Buscar el <strong> que diga Género
    genero_strong = soup.find("strong", string=lambda t: t and "género" in t.lower())

    if genero_strong:
        # El texto viene justo después como un nodo de texto
        next_text = genero_strong.next_sibling

        if next_text:
            categoria = next_text.strip()

    data["categoria"] = categoria

    return data


# ----------------------------
# GUARDAR EN MYSQL (upsert producto + insertar precio)
# ----------------------------
def guardar_en_bd(conn, producto_data, tienda_id=1):
    cur = conn.cursor()

    # buscar producto por URL
    cur.execute("SELECT id FROM productos WHERE url_producto = %s", (producto_data["url"],))
    row = cur.fetchone()

    if row:
        producto_id = row[0]
        cur.execute("""
            UPDATE productoss
            SET nombre=%s, imagen_url=%s, descripcion=%s, marca=%s, categoria=%s
            WHERE id=%s
        """, (
            producto_data.get("nombre"),
            producto_data.get("imagen"),
            producto_data.get("descripcion"),
            producto_data.get("marca"),
            producto_data.get("categoria"),
            producto_id
        ))
    else:
        cur.execute("""
            INSERT INTO productoss (nombre, marca, categoria, descripcion, imagen_url, url_producto)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (
            producto_data.get("nombre"),
            producto_data.get("marca"),
            producto_data.get("categoria"),
            producto_data.get("descripcion"),
            producto_data.get("imagen"),
            producto_data.get("url")
        ))
        producto_id = cur.lastrowid

    # insertar precio + fecha
    cur.execute("""
        INSERT INTO precioss (producto_id, tienda_id, precio, fecha_scraping)
        VALUES (%s, %s, %s, %s)
    """, (
        producto_id,
        tienda_id,
        producto_data.get("precio"),
        datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ))

    conn.commit()
    cur.close()

# ----------------------------
# PROCESO PRINCIPAL
# ----------------------------
def main():
    conn = get_db_connection()

    # obtener todas las URLs desde las páginas de colección
    all_urls = obtener_todas_las_urls()

    if not all_urls:
        print("No se encontraron productos. Revisa el selector o la página de colección.")
        return

    print("Comenzando el scraping de cada producto (total):", len(all_urls))
    count = 0
    for u in all_urls:
        try:
            prod = scrapear_producto(u)
            print("DATA EXTRAIDA:", prod)
            # si no hay nombre, saltar
            if not prod.get("nombre"):
                print("  -> salto (sin nombre):", u)
                continue
            guardar_en_bd(conn, prod)
            count += 1
            print(f"  Guardado producto #{count}: {prod.get('nombre')}")
        except Exception as e:
            print("  ERROR scraping:", u, e)
        time.sleep(REQUEST_DELAY)

    conn.close()
    print("Proceso finalizado. Productos guardados:", count)


if __name__ == "__main__":
    main()

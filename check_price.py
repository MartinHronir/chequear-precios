"""
Chequea el precio de varios productos en tiendadelinternas.ar (Tiendanube)
y avisa por ntfy.io si alguno bajó respecto del último precio registrado.

Los productos que pasás a COMPRADOS dejan de chequearse y quedan marcados
en el JSON con "purchased" (fecha y precio pagado).

Guarda en "image" la URL de la primera foto del producto, para que el
dashboard la muestre.

También guarda en "compare_at_price" el precio tachado de la tienda
cuando el producto está en promoción (null si no lo está).

Además del precio actual, guarda un historial con fecha por producto en
price_state.json (para poder calcular variaciones y alimentar el
dashboard más adelante). Si encuentra el formato anterior del archivo
(solo "price" + "last_checked", sin historial), lo migra solo la
primera vez que corre.

Los pedidos se hacen de a uno, en orden (nunca en simultáneo), reusando
la misma conexión (requests.Session) y con una pausa entre cada uno, para
comportarse como un chequeo esporádico y no como una ráfaga de tráfico.
"""

import json
import os
import random
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# ── Configuración ────────────────────────────────────────────────────────
# Agregá acá cada producto que quieras vigilar.
PRODUCT_URLS = [
    "https://tiendadelinternas.ar/productos/acebeam-pokelit-aa/",
    "https://tiendadelinternas.ar/productos/wuben-g5/",
    "https://tiendadelinternas.ar/productos/rocktol-gen-r-lite/",
    "https://tiendadelinternas.ar/productos/acebeam-uc3a/",
    "https://tiendadelinternas.ar/productos/acebeam-uc2a/",
    "https://tiendadelinternas.ar/productos/wuben-x4/"
]

# Productos que ya compraste. Dejan de chequearse, pero se quedan en el
# dashboard, en la sección "Comprados". Para marcar uno, pasá su link de
# PRODUCT_URLS a acá (el producto tiene que haberse chequeado al menos una
# vez). El valor es el precio que pagaste, o None para usar el último
# precio registrado. Para volver a seguirlo, devolvé el link a PRODUCT_URLS.
COMPRADOS = {
    "https://tiendadelinternas.ar/productos/wuben-e7/": 65000,
}

PRICE_META_PROPERTY = "tiendanube:price"
NAME_META_PROPERTY = "og:title"

# Pausa (en segundos) entre pedido y pedido, con algo de variación para
# no ser un intervalo perfectamente regular.
DELAY_RANGE_SECONDS = (2, 5)

# Cuántos días de historial conservar por producto, para que el JSON no
# crezca sin límite.
MAX_HISTORY_DAYS = 90

# Reintentos para el aviso: por si ntfy.io tiene algún hipo momentáneo.
NTFY_RETRY_ATTEMPTS = 2
NTFY_RETRY_DELAY_RANGE_SECONDS = (3, 8)
# ─────────────────────────────────────────────────────────────────────────

STATE_FILE = Path(__file__).parent / "price_state.json"

# "Tema" propio de ntfy.io (ver NTFY_TOPIC en los Secrets del repo). Es
# básicamente una contraseña: cualquiera que lo conozca puede mandar o leer
# avisos en ese tema, así que conviene que sea largo y no adivinable, no un
# nombre corto y obvio.
NTFY_TOPIC = os.environ.get("NTFY_TOPIC")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}


def fetch_page(session: requests.Session, url: str) -> str:
    response = session.get(url, timeout=20)
    response.raise_for_status()
    return response.text


def get_price_and_name(html: str, url: str):
    soup = BeautifulSoup(html, "html.parser")

    price_tag = soup.find("meta", attrs={"property": PRICE_META_PROPERTY})
    if price_tag is None or not price_tag.get("content"):
        raise ValueError("No se encontró la meta-etiqueta del precio")
    price = float(price_tag["content"])

    name_tag = soup.find("meta", attrs={"property": NAME_META_PROPERTY})
    name = name_tag["content"] if name_tag and name_tag.get("content") else url

    return price, name


def get_image_url(html: str):
    """
    Devuelve la URL de la primera imagen del producto (la que la tienda
    declara como og:image), o None si no hay o tiene un formato raro.
    Siempre en https, porque el dashboard se sirve por https.
    """
    soup = BeautifulSoup(html, "html.parser")
    for prop in ("og:image:secure_url", "og:image"):
        tag = soup.find("meta", attrs={"property": prop})
        url = tag["content"].strip() if tag and tag.get("content") else ""
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        # Va a terminar dentro de un atributo HTML: se descarta lo sospechoso.
        if url.startswith("https://") and not re.search(r"[\s\"'<>]", url):
            return url
    return None


def get_compare_at_price(html: str, price: float):
    """
    Devuelve el precio tachado que muestra la tienda si el producto está en
    promoción, o None si no lo está.

    Sale de "data-variants" del producto principal (no de los relacionados).
    Cada color puede tener un precio distinto, así que se usa la variante
    que coincide con el precio que se está siguiendo, priorizando las que
    tienen stock.
    """
    soup = BeautifulSoup(html, "html.parser")
    container = soup.find(id="single-product")
    try:
        variants = json.loads(container["data-variants"])
        matching = [v for v in variants if v.get("price_number") == price]
        if not matching:
            raise ValueError("ninguna variante coincide con el precio")
        matching.sort(key=lambda v: not v.get("available"))
        compare_at = matching[0].get("compare_at_price_number")
    except (TypeError, KeyError, ValueError) as exc:
        # No se corta el chequeo: el precio se registra igual.
        print(f"No se pudo leer el precio tachado: {exc}", file=sys.stderr)
        return None

    return float(compare_at) if compare_at and compare_at > price else None


def format_ars(amount: float) -> str:
    return f"${amount:,.2f}".translate(str.maketrans(",.", ".,"))


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def record_price(state: dict, url: str, name: str, price: float, today: date = None):
    """
    Agrega el precio de hoy al historial del producto (una entrada por día)
    y devuelve el precio previo, o None si es la primera vez que se ve
    este producto.

    Si el producto viene del formato anterior (solo "price" +
    "last_checked", sin "history"), lo migra a un historial de una
    entrada antes de seguir.
    """
    today = today or date.today()
    today_str = today.isoformat()

    product = state.setdefault(url, {})
    if "history" not in product:
        history = []
        if "price" in product:
            last_checked = product.get("last_checked")
            entry_date = (
                datetime.fromisoformat(last_checked).date().isoformat()
                if last_checked
                else today_str
            )
            history = [{"date": entry_date, "price": product["price"]}]
        product = {"name": name, "history": history}
        state[url] = product

    product["name"] = name  # por si cambió el nombre en la tienda
    history = product["history"]
    # Fecha en que se empezó a seguir el producto. Se guarda aparte porque
    # el historial se recorta y con el tiempo esa fecha se perdería.
    product.setdefault("added", history[0]["date"] if history else today_str)

    previous_price = history[-1]["price"] if history else None

    if history and history[-1]["date"] == today_str:
        # Corrida repetida el mismo día: actualiza en vez de duplicar
        history[-1]["price"] = price
    else:
        history.append({"date": today_str, "price": price})

    cutoff = (today - timedelta(days=MAX_HISTORY_DAYS)).isoformat()
    product["history"] = [h for h in history if h["date"] >= cutoff]
    product["last_checked"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    return previous_price


def mark_purchased(state: dict, today: date = None) -> None:
    """
    Marca en el estado los productos de COMPRADOS: guarda la fecha de compra
    (la primera vez que se marcan) y el precio pagado. Congela su historial
    y les saca la promo, para que no sigan figurando como oferta.
    """
    today_str = (today or date.today()).isoformat()
    for url, paid in COMPRADOS.items():
        product = state.get(url)
        if not product or not product.get("history"):
            print(
                f"No se pudo marcar como comprado {url}: nunca se chequeó.",
                file=sys.stderr,
            )
            continue
        purchased = product.get("purchased") or {}
        purchased.setdefault("date", today_str)
        if paid is not None:
            purchased["price"] = paid
        else:
            purchased.setdefault("price", product["history"][-1]["price"])
        product["purchased"] = purchased
        product["compare_at_price"] = None
        print(f"'{product['name']}' marcado como comprado a {format_ars(purchased['price'])}.")


def sort_state(state: dict) -> dict:
    """
    Ordena los productos como se tienen que ver en el dashboard:
    1. Los que están en promoción (la tienda muestra un precio tachado).
    2. Los que bajaron de precio: el actual es menor que el más viejo
       guardado en el historial.
    3. El resto, del agregado más recientemente al más antiguo.
    4. Los comprados, al final, del más reciente al más antiguo.

    Los dos primeros grupos van del descuento más grande al más chico.
    """

    def sort_key(item):
        product = item[1]
        if product.get("purchased"):
            return -1, 0, product["purchased"]["date"]
        history = product["history"]
        current = history[-1]["price"]
        compare_at = product.get("compare_at_price")

        if compare_at and compare_at > current:
            group, base = 2, compare_at
        elif current < history[0]["price"]:
            group, base = 1, history[0]["price"]
        else:
            group, base = 0, current

        return group, (base - current) / base if group else 0, product["added"]

    return dict(sorted(state.items(), key=sort_key, reverse=True))


def notify_ntfy(message: str) -> None:
    if not NTFY_TOPIC:
        print("Falta NTFY_TOPIC; no se pudo avisar.")
        return
    url = f"https://ntfy.sh/{NTFY_TOPIC}"
    # El título va en un header ASCII fijo: los headers HTTP no admiten
    # tildes/ñ de forma confiable, así que todo lo variable (nombre del
    # producto, precios, link) va en el cuerpo, que sí es UTF-8 libre.
    headers = {"Title": "Baja de precio", "Priority": "default"}
    for attempt in range(1, NTFY_RETRY_ATTEMPTS + 1):
        try:
            resp = requests.post(
                url, data=message.encode("utf-8"), headers=headers, timeout=20
            )
            resp.raise_for_status()
            return
        except requests.RequestException:
            if attempt == NTFY_RETRY_ATTEMPTS:
                # Se agotaron los intentos: se deja que falle y que quien
                # llama decida qué hacer (ver main(), que no corta el
                # chequeo del resto de los productos por esto).
                raise
            time.sleep(random.uniform(*NTFY_RETRY_DELAY_RANGE_SECONDS))


def main() -> None:
    state = load_state()
    any_success = False

    session = requests.Session()
    session.headers.update(HEADERS)

    # Los comprados ya no se chequean.
    to_check = [url for url in PRODUCT_URLS if url not in COMPRADOS]

    for i, url in enumerate(to_check):
        if i > 0:
            # Pausa entre pedido y pedido: nunca se descargan todos a la
            # vez, uno por uno con este espacio variable en el medio.
            time.sleep(random.uniform(*DELAY_RANGE_SECONDS))

        try:
            html = fetch_page(session, url)
            current_price, name = get_price_and_name(html, url)
            compare_at_price = get_compare_at_price(html, current_price)
            image_url = get_image_url(html)
        except (requests.RequestException, ValueError) as exc:
            print(f"Error al chequear {url}: {exc}", file=sys.stderr)
            continue

        any_success = True
        previous_price = record_price(state, url, name, current_price)
        # Se pisa en cada corrida: si la tienda quita la promo, queda en null.
        state[url]["compare_at_price"] = compare_at_price
        # Si esta vez no se encontró la foto, se conserva la anterior.
        if image_url:
            state[url]["image"] = image_url
        # Si estaba marcado como comprado y se lo devolvió a PRODUCT_URLS,
        # vuelve a ser un seguimiento normal.
        state[url].pop("purchased", None)

        if previous_price is None:
            print(f"Primera corrida de '{name}': referencia {format_ars(current_price)}")
        elif current_price < previous_price:
            try:
                notify_ntfy(
                    f"¡{name} bajó de precio! {format_ars(previous_price)} → "
                    f"{format_ars(current_price)}\n{url}"
                )
            except requests.RequestException as exc:
                # Si ntfy falla no queremos perder el chequeo de hoy ni el
                # de los productos que todavía faltan: se deja constancia
                # y se sigue.
                print(
                    f"No se pudo avisar por ntfy la baja de '{name}': {exc}",
                    file=sys.stderr,
                )
            print(f"Baja detectada en '{name}': {previous_price} -> {current_price}")
        else:
            print(f"Sin baja en '{name}'. Precio actual: {format_ars(current_price)}")

    mark_purchased(state)
    save_state(sort_state(state))

    if to_check and not any_success:
        sys.exit(1)


if __name__ == "__main__":
    main()

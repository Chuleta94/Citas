#!/usr/bin/env python3
"""
Vigila el portal de citas de Düsseldorf y te manda un correo cuando aparece
una cita para:
  "Umschreibung ausländischer Führerschein (sonstige Staaten)"

Flujo real del portal (según capturas):
  Paso 1: pulsar "Fahrerlaubnisbehörde"
  Paso 2: abrir "Umschreibung ausländische Fahrerlaubnis / Dienstfahrerlaubnis",
          pulsar "+" en "(sonstige Staaten)" hasta 1, pulsar "Weiter"
  Aviso:  pulsar "OK"
  Paso 3: Standort (Höherweg 101) -> pulsar "Weiter"
  Paso 4: "Terminvorschläge". Si dice "Keine Zeiten verfügbar" -> no hay citas.

Uso local:
  pip install playwright && playwright install chromium
  export SMTP_USER="tu_correo@gmail.com"
  export SMTP_PASS="contraseña_de_aplicación"
  export MAIL_TO="tu_correo@gmail.com"
  python termin_watcher.py --debug     # una vuelta con navegador visible
  python termin_watcher.py --once      # una revisión (lo usa GitHub Actions)
  python termin_watcher.py             # modo continuo (cada 10 min)
"""
import argparse
import os
import random
import re
import smtplib
import sys
import time
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from playwright.sync_api import sync_playwright

START_URL = "https://termine.duesseldorf.de/"
# Respaldo: página del paso 3 (se usa solo si el recorrido normal falla)
STEP3_URL = (
    "https://termine.duesseldorf.de/location?mdt=402&select_cnc=1"
    "&cnc-5871=1"
)
ANLIEGEN = "Umschreibung ausländischer Führerschein (sonstige Staaten)"

# Frases que indican que NO hay citas (minúsculas)
NO_SLOT_MARKERS = [
    "keine zeiten verfügbar",
    "keine freien termine",
    "keine termine verfügbar",
]

INTERVAL_MIN = 10          # minutos entre revisiones en modo continuo
REALERT_AFTER_MIN = 60     # no repetir el mismo aviso antes de esto
DEBUG_DIR = Path("debug")
WEITER = re.compile(r"^\s*weiter\s*$", re.I)


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def send_mail(subject, body):
    user = os.environ["SMTP_USER"].strip()
    pwd = "".join(os.environ["SMTP_PASS"].split())   # quita espacios y saltos de línea
    to = os.environ.get("MAIL_TO", user).strip()
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = user, to, subject
    msg.set_content(body)

    # Primero SSL (465); si Gmail corta la conexión, STARTTLS (587)
    try:
        with smtplib.SMTP_SSL(host, 465, timeout=30) as s:
            s.login(user, pwd)
            s.send_message(msg)
    except (smtplib.SMTPServerDisconnected, OSError) as e:
        log(f"Puerto 465 falló ({e}); pruebo el 587")
        with smtplib.SMTP(host, 587, timeout=30) as s:
            s.starttls()
            s.login(user, pwd)
            s.send_message(msg)
    log(f"Correo enviado a {to}")


def save_debug(page, tag):
    DEBUG_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%H%M%S")
    page.screenshot(path=str(DEBUG_DIR / f"{stamp}_{tag}.png"), full_page=True)
    (DEBUG_DIR / f"{stamp}_{tag}.html").write_text(page.content(), encoding="utf-8")
    log(f"Guardado debug/{stamp}_{tag}.(png|html)")


def wait_text(page, text, timeout=30000):
    """Espera hasta que el texto visible de la página contenga `text`."""
    page.wait_for_function(
        "t => document.body.innerText.includes(t)", arg=text, timeout=timeout
    )


def click_weiter(page):
    for getter in (
        lambda: page.get_by_role("button", name=WEITER),
        lambda: page.get_by_role("link", name=WEITER),
        lambda: page.get_by_text(WEITER),
    ):
        loc = getter()
        if loc.count():
            loc.last.scroll_into_view_if_needed()
            loc.last.click()
            return
    raise RuntimeError("No encontré el botón 'Weiter'")


def click_ok(page):
    for getter in (
        lambda: page.get_by_role("button", name=re.compile(r"^\s*ok\s*$", re.I)),
        lambda: page.get_by_role("link", name=re.compile(r"^\s*ok\s*$", re.I)),
        lambda: page.get_by_text("OK", exact=True),
    ):
        loc = getter()
        if loc.count():
            loc.last.click()
            return
    raise RuntimeError("No encontré el botón 'OK' del aviso")


def dismiss_cookies(page):
    for name in ("Akzeptieren", "Alle akzeptieren", "Schließen", "Schliessen"):
        btn = page.get_by_role("button", name=re.compile(f"^{name}$", re.I))
        if btn.count():
            try:
                btn.first.click(timeout=1500)
            except Exception:
                pass


def reach_step3(page, debug):
    """Recorre los pasos 1 y 2 y el aviso hasta llegar al paso 3 (Standort)."""
    # Paso 1
    page.goto(START_URL, wait_until="domcontentloaded", timeout=60000)
    wait_text(page, "Schritt 1")
    dismiss_cookies(page)
    page.get_by_text("Fahrerlaubnisbehörde", exact=True).first.click()

    # Paso 2
    wait_text(page, "Schritt 2")
    row = (
        page.locator("li, tr, div")
        .filter(has_text=re.compile(r"Umschreibung ausländischer Führerschein \(sonstige Staaten\)"))
        .filter(has=page.locator("button"))
        .last
    )
    if not (row.count() and row.is_visible()):
        # El bloque está cerrado: lo abrimos
        page.get_by_text(re.compile(r"Umschreibung ausländische Fahrerlaubnis")).first.click()
        row.wait_for(state="visible", timeout=10000)
    row.locator("button").last.click()   # el último botón de la fila es el "+"
    time.sleep(0.5)
    if not re.search(r"(?<!\d)1(?!\d)", row.inner_text().replace("(sonstige Staaten)", "")):
        log("Aviso: no pude confirmar que el contador quedó en 1")
    if debug:
        save_debug(page, "paso2")

    click_weiter(page)

    # Aviso emergente -> OK
    wait_text(page, "Online-Terminanfrage", timeout=15000)
    click_ok(page)

    # Paso 3
    wait_text(page, "Schritt 3")


def check_once(pw, headless, debug):
    """Devuelve 'available', 'none' o 'unclear'."""
    browser = pw.chromium.launch(headless=headless)
    page = browser.new_context(locale="de-DE").new_page()
    page.set_default_timeout(30000)
    try:
        try:
            reach_step3(page, debug)
        except Exception as e:
            log(f"Recorrido normal falló ({e}); pruebo la página del paso 3 directa")
            save_debug(page, "fallo_recorrido")
            page.goto(STEP3_URL, wait_until="domcontentloaded", timeout=60000)
            wait_text(page, "Schritt 3")

        if debug:
            save_debug(page, "paso3")

        # Paso 3 -> Weiter -> Paso 4
        click_weiter(page)
        wait_text(page, "Schritt 4")
        time.sleep(1)

        text = page.inner_text("body").lower()
        if debug:
            save_debug(page, "paso4")

        if any(m in text for m in NO_SLOT_MARKERS):
            return "none"
        if "schritt 4" in text and "terminvorschl" in text:
            save_debug(page, "posible_cita")
            return "available"

        log("Página no reconocida. URL: " + page.url)
        log("Texto (primeros 800 caracteres): " + text[:800].replace("\n", " | "))
        save_debug(page, "no_reconocida")
        return "unclear"
    except Exception as e:
        log(f"Error durante la revisión: {e}")
        try:
            log("URL actual: " + page.url)
            log("Texto (primeros 800 caracteres): "
                + page.inner_text("body")[:800].replace("\n", " | "))
            save_debug(page, "error")
        except Exception:
            pass
        return "unclear"
    finally:
        browser.close()


def alert_mail():
    send_mail(
        "¡Posible cita disponible en Düsseldorf!",
        f"Parece que hay citas para:\n{ANLIEGEN}\n\nEntra ya: {START_URL}\n"
        "(Aviso automático; confirma en el portal, las citas se llenan rápido.)",
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--debug", action="store_true", help="una vuelta, navegador visible, guarda capturas")
    ap.add_argument("--test-mail", action="store_true", help="solo prueba el envío de correo")
    ap.add_argument("--once", action="store_true", help="una sola revisión y termina (GitHub Actions)")
    args = ap.parse_args()

    if args.test_mail:
        send_mail("Prueba: alerta de cita Düsseldorf", "Si lees esto, el correo funciona.")
        return

    last_alert = 0.0
    unclear_streak = 0
    with sync_playwright() as pw:
        while True:
            result = check_once(pw, headless=not args.debug, debug=args.debug)
            log(f"Resultado: {result}")

            if args.once:
                if result == "available":
                    try:
                        alert_mail()
                    except Exception as e:
                        log(f"No pude enviar el correo: {e}")
                    log("POSIBLE CITA: marco la ejecución como fallida para que GitHub también te avise")
                    return 3
                break

            if result == "available" and time.time() - last_alert > REALERT_AFTER_MIN * 60:
                alert_mail()
                last_alert = time.time()
                unclear_streak = 0
            elif result == "unclear":
                unclear_streak += 1
                if unclear_streak == 6:  # ~1 hora seguida sin entender la página
                    send_mail(
                        "El vigilante de citas necesita revisión",
                        "Las últimas revisiones no se pudieron interpretar "
                        "(¿cambió el portal?). Revisa la carpeta debug/.",
                    )
            else:
                unclear_streak = 0

            if args.debug:
                break
            time.sleep(INTERVAL_MIN * 60 + random.randint(-60, 60))


if __name__ == "__main__":
    sys.exit(main())

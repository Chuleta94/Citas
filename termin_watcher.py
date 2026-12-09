#!/usr/bin/env python3
"""
Vigila el portal de citas de Düsseldorf (Fahrerlaubnisbehörde) y te manda un
correo cuando parece haber citas disponibles para:
  "Umschreibung ausländischer Führerschein (sonstige Staaten)"

IMPORTANTE: los selectores del portal NO fueron probados contra el sitio real.
Corre primero con --debug para ver qué hace y qué página alcanza.

Uso:
  pip install playwright && playwright install chromium
  export SMTP_USER="tu_correo@gmail.com"
  export SMTP_PASS="contraseña_de_aplicación"   # no tu contraseña normal
  export MAIL_TO="tu_correo@gmail.com"
  python termin_watcher.py --debug     # una sola vuelta, con navegador visible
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

URL = "https://termine.duesseldorf.de/select2?md=3"
ANLIEGEN = "Umschreibung ausländischer Führerschein (sonstige Staaten)"

# Frases que indican que NO hay citas (en minúsculas). Ajusta tras el primer --debug.
NO_SLOT_MARKERS = [
    "keine zeiten verfügbar",
    "keine freien termine verfügbar",
    "kein freier termin",
    "keine freien termine",
    "keine termine",
    "derzeit keine",
    "zurzeit keine",
    "nicht verfügbar",
    "no appointment",
]

INTERVAL_MIN = 10          # minutos entre revisiones (no bajes de 5)
REALERT_AFTER_MIN = 60     # no repetir el mismo aviso antes de esto
DEBUG_DIR = Path("debug")


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def send_mail(subject, body):
    user = os.environ["SMTP_USER"]
    pwd = os.environ["SMTP_PASS"]
    to = os.environ.get("MAIL_TO", user)
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = user, to, subject
    msg.set_content(body)
    with smtplib.SMTP_SSL(host, port) as s:
        s.login(user, pwd)
        s.send_message(msg)
    log(f"Correo enviado a {to}")


def save_debug(page, tag):
    DEBUG_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%H%M%S")
    page.screenshot(path=str(DEBUG_DIR / f"{stamp}_{tag}.png"), full_page=True)
    (DEBUG_DIR / f"{stamp}_{tag}.html").write_text(page.content(), encoding="utf-8")
    log(f"Guardado debug/{stamp}_{tag}.(png|html)")


def check_once(pw, headless, debug):
    """Devuelve 'available', 'none' o 'unclear'."""
    browser = pw.chromium.launch(headless=headless)
    page = browser.new_context(locale="de-DE").new_page()
    try:
        page.goto(URL, wait_until="networkidle", timeout=60000)

        # Cookies / avisos, si aparecen
        for name in ("OK", "Akzeptieren", "Schließen", "Schliessen"):
            btn = page.get_by_role("button", name=re.compile(f"^{name}$", re.I))
            if btn.count():
                try:
                    btn.first.click(timeout=1500)
                except Exception:
                    pass

        # Contenedor del Anliegen (el elemento más interno que contiene el texto y un control)
        box = (
            page.locator("li, div")
            .filter(has_text=ANLIEGEN)
            .filter(has=page.locator("button, input"))
            .last
        )
        plus = box.get_by_role("button", name=re.compile(r"\+|hinzu|erhöh|mehr", re.I))
        if plus.count():
            plus.first.click()
        else:
            box.locator("button, input").first.click()

        page.get_by_role("button", name=re.compile(r"weiter", re.I)).first.click()
        page.wait_for_load_state("networkidle", timeout=60000)

        # Paso 3 (Standort) -> paso 4 (Terminvorschläge)
        for _ in range(3):
            text = page.inner_text("body").lower()
            if "schritt 4" in text or any(m in text for m in NO_SLOT_MARKERS):
                break
            loc = page.get_by_text(re.compile(r"höherweg", re.I))
            if loc.count():
                try:
                    loc.first.click(timeout=3000)
                except Exception:
                    pass
            weiter = page.get_by_role("button", name=re.compile(r"weiter", re.I))
            if weiter.count():
                weiter.first.click()
                page.wait_for_load_state("networkidle", timeout=60000)

        text = page.inner_text("body").lower()
        if debug:
            save_debug(page, "resultado")

        # Página real sin citas: "Schritt 4: Terminvorschläge - Keine Zeiten verfügbar"
        if any(m in text for m in NO_SLOT_MARKERS):
            return "none"
        if "schritt 4" in text and "terminvorschl" in text:
            return "available"
        return "unclear"
    except Exception as e:
        log(f"Error durante la revisión: {e}")
        try:
            save_debug(page, "error")
        except Exception:
            pass
        return "unclear"
    finally:
        browser.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--debug", action="store_true", help="una vuelta, navegador visible, guarda capturas")
    ap.add_argument("--test-mail", action="store_true", help="solo prueba el envío de correo")
    ap.add_argument("--once", action="store_true", help="una sola revisión y termina (para GitHub Actions)")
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
                    send_mail(
                        "¡Posible cita disponible en Düsseldorf!",
                        f"Parece que hay citas para:\n{ANLIEGEN}\n\nEntra ya: {URL}\n"
                        "(Aviso automático; confirma en el portal, las citas se llenan rápido.)",
                    )
                break

            if result == "available" and time.time() - last_alert > REALERT_AFTER_MIN * 60:
                send_mail(
                    "¡Posible cita disponible en Düsseldorf!",
                    f"Parece que hay citas para:\n{ANLIEGEN}\n\nEntra ya: {URL}\n"
                    "(Aviso automático; confirma en el portal, las citas se llenan rápido.)",
                )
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

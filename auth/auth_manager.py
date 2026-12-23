#!/usr/bin/env python3
"""Gestor de sesión de Amazon Photos con perfil persistente de Chromium.

Modos:
  - refresh: Comprueba cookies.json con httpx; si ya funcionan sale en <1s.
             Si caducaron (401), abre Chromium headless con /data/chrome_profile
             para refrescar las cookies automáticamente y las guarda en cookies.json.
  - login:   Abre Chromium visible en Xvfb/noVNC (puerto 6080) sobre amazon.es/photos,
             detecta automáticamente cuando el login se completa con éxito (200 OK en
             /drive/v1/account/endpoint), guarda cookies.json y cierra limpiamente.
"""

import argparse
import json
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
COOKIES_PATH = DATA_DIR / "cookies.json"
PROFILE_DIR = DATA_DIR / "chrome_profile"
STATE_DB = DATA_DIR / "state.db"
CHROMIUM_BIN = os.environ.get("CHROMIUM_BIN", "/usr/bin/chromium")
AMAZON_TLD = os.environ.get("AMAZON_TLD", "es").strip().lstrip(".")
AMAZON_BASE_URL = f"https://www.amazon.{AMAZON_TLD}"
AMAZON_PHOTOS_URL = f"{AMAZON_BASE_URL}/photos"
ENDPOINT_URL = f"{AMAZON_BASE_URL}/drive/v1/account/endpoint"
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("amazon-auth")

KEEP_COOKIE_NAMES = {
    f"ubid-acb{AMAZON_TLD}",
    f"at-acb{AMAZON_TLD}",
    f"x-acb{AMAZON_TLD}",
    f"sess-at-acb{AMAZON_TLD}",
    f"sst-acb{AMAZON_TLD}",
    "session-id",
    "ubid-acbes",
    "at-acbes",
    "x-acbes",
    "sess-at-acbes",
    "sst-acbes",
    "session-token",
    "at-main",
    "ubid-main",
}


def verify_cookies(cookies: dict) -> tuple[bool, str]:
    sid = cookies.get("session-id", "").strip()
    if not sid or not any(k.startswith("at-") and cookies.get(k) for k in cookies):
        return False, "missing required keys"
    try:
        with httpx.Client(
            cookies=cookies,
            headers={"user-agent": UA, "x-amzn-sessionid": sid},
            follow_redirects=True,
            timeout=20.0,
        ) as client:
            r = client.get(ENDPOINT_URL)
            if r.status_code == 200:
                return True, "OK"
            return False, f"HTTP {r.status_code}"
    except Exception as exc:
        return False, str(exc)


def save_cookies(cookies: dict) -> None:
    filtered = {k: str(v) for k, v in cookies.items() if k in KEEP_COOKIE_NAMES and v}
    tmp = COOKIES_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(filtered, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(COOKIES_PATH)
    os.chmod(COOKIES_PATH, 0o600)
    log.info("Guardadas %d cookies en %s (%s)", len(filtered), COOKIES_PATH, sorted(filtered.keys()))


def update_state_db(auth_ok: bool, err: str | None = None) -> None:
    if not STATE_DB.is_file():
        return
    try:
        conn = sqlite3.connect(STATE_DB, timeout=15)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('auth_ok', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(auth_ok),),
        )
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('last_auth_refresh', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(now),),
        )
        if auth_ok:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('last_error', 'null') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
            )
        elif err:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('last_error', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(err),),
            )
        conn.commit()
        conn.close()
    except Exception as exc:
        log.warning("No se pudo actualizar state.db: %s", exc)


def extract_amazon_cookies(context) -> dict:
    raw = context.cookies([AMAZON_BASE_URL, AMAZON_PHOTOS_URL])
    out = {}
    for c in raw:
        name = c.get("name", "")
        val = c.get("value", "")
        if name in KEEP_COOKIE_NAMES and val:
            out[name] = val
    return out


def clean_profile_locks() -> None:
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = PROFILE_DIR / lock_name
        if p.exists() or p.is_symlink():
            try:
                p.unlink()
            except OSError:
                pass


def launch_context(pw, headless: bool):
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    clean_profile_locks()
    args = [
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled",
        "--disable-gpu",
        "--window-size=1260,760",
    ]
    return pw.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        executable_path=CHROMIUM_BIN,
        headless=headless,
        user_agent=UA,
        locale="es-ES",
        timezone_id="Europe/Madrid",
        viewport={"width": 1240, "height": 740},
        args=args,
    )


def cmd_refresh(force: bool = False) -> int:
    if not force and COOKIES_PATH.is_file():
        try:
            current = json.loads(COOKIES_PATH.read_text(encoding="utf-8"))
            ok, msg = verify_cookies(current)
            if ok:
                log.info("Cookies actuales en %s siguen válidas (sin abrir Chromium).", COOKIES_PATH)
                update_state_db(True)
                return 0
            log.info("Cookies actuales caducadas (%s); intentando refresco headless con perfil...", msg)
        except Exception as exc:
            log.warning("Error leyendo cookies.json (%s); intentando refresco headless...", exc)

    if not PROFILE_DIR.is_dir() or not any(PROFILE_DIR.iterdir()):
        log.error("No hay perfil persistente en %s. Ejecuta start-login.sh una vez.", PROFILE_DIR)
        update_state_db(False, "NO_PROFILE")
        return 41

    with sync_playwright() as pw:
        ctx = launch_context(pw, headless=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            log.info("Abriendo %s en Chromium headless...", AMAZON_PHOTOS_URL)
            page.goto(AMAZON_PHOTOS_URL, wait_until="domcontentloaded", timeout=45000)
            # Espera breve a posibles redirecciones de sesión de Amazon
            for _ in range(10):
                time.sleep(2)
                url = page.url
                ck = extract_amazon_cookies(ctx)
                ok, msg = verify_cookies(ck)
                if ok:
                    save_cookies(ck)
                    update_state_db(True)
                    log.info("Sesión de Amazon Photos renovada automáticamente con éxito.")
                    return 0
                if "/ap/signin" in url:
                    log.error("Amazon solicita login interactivo (%s). Ejecuta start-login.sh.", url[:90])
                    update_state_db(False, "COOKIES_EXPIRED")
                    return 41
            log.error("No se pudieron renovar las cookies en modo headless (url=%s).", page.url[:100])
            update_state_db(False, "COOKIES_EXPIRED")
            return 41
        finally:
            ctx.close()


def cmd_login(timeout_minutes: int = 20) -> int:
    log.info("============================================================")
    log.info("Iniciando sesión interactiva noVNC (timeout %d min)...", timeout_minutes)
    bind_ip = os.environ.get("LAN_BIND_IP", "localhost")
    novnc_port = os.environ.get("NOVNC_PORT", "6080")
    log.info("Abre en tu navegador: http://%s:%s/vnc.html?autoconnect=true&resize=scale", bind_ip, novnc_port)
    log.info("Inicia sesión en Amazon Photos marcando 'Mantener sesión iniciada'.")
    log.info("En cuanto detecte sesión válida, guardaré las cookies y me cerraré solo.")
    log.info("============================================================")

    deadline = time.time() + timeout_minutes * 60
    with sync_playwright() as pw:
        ctx = launch_context(pw, headless=False)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(AMAZON_PHOTOS_URL, wait_until="domcontentloaded", timeout=60000)

            while time.time() < deadline:
                time.sleep(3)
                ck = extract_amazon_cookies(ctx)
                if "session-id" in ck and any(k.startswith("at-") for k in ck):
                    ok, msg = verify_cookies(ck)
                    if ok:
                        save_cookies(ck)
                        update_state_db(True)
                        log.info("LOGIN_OK_COOKIES_SAVED: ¡Sesión verificada (200 OK)!")
                        try:
                            page.set_content(
                                "<html><body style='font-family:sans-serif;background:#0f172a;color:#e2e8f0;"
                                "display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>"
                                "<div style='text-align:center;padding:32px;border:2px solid #22c55e;border-radius:16px'>"
                                "<h1 style='color:#4ade80'>Sesión de Amazon Photos guardada</h1>"
                                "<p>Perfil persistente y cookies verificados correctamente.</p>"
                                "<p>Esta ventana se cerrará automáticamente en unos segundos (RAM → 0 MB).</p>"
                                "</div></body></html>"
                            )
                        except Exception:
                            pass
                        time.sleep(5)
                        return 0
            log.error("Tiempo agotado (%d min) esperando login en noVNC.", timeout_minutes)
            return 1
        finally:
            ctx.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["refresh", "login"])
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--timeout", type=int, default=20)
    args = parser.parse_args()
    if args.mode == "login":
        return cmd_login(timeout_minutes=args.timeout)
    return cmd_refresh(force=args.force)


if __name__ == "__main__":
    sys.exit(main())

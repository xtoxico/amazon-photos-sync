#!/usr/bin/env python3
"""Sincronizador incremental de fotos -> Amazon Photos (JPG + RAW, sin vídeos).

- Usa directamente la API REST de Amazon Photos con httpx + sqlite3.
- Lee la biblioteca local (PHOTOS_ROOT) en modo SOLO LECTURA.
- Sube únicamente fotos y RAW originales (JPG, PNG, TIF, WEBP, HEIC, NEF, DNG, CR2, ARW, etc.).
- Omite estrictamente todos los vídeos (respetando la cuota de 5 GB de vídeo de Prime).
- Indexa una sola vez todos los hashes MD5 ya presentes en Amazon Photos (remote_md5s)
  para NO volver a subir ni una sola foto que ya esté arriba.
- Crea perezosamente solo las carpetas necesarias bajo REMOTE_ROOT_FOLDER en Amazon Photos.
- Código de salida 41 si las cookies caducan (HTTP 401).
"""

import argparse
import hashlib
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path

import httpx

PHOTOS_ROOT = Path(os.environ.get("PHOTOS_ROOT", "/photos"))
REMOTE_ROOT_FOLDER = os.environ.get("REMOTE_ROOT_FOLDER", "Photos")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
COOKIES_PATH = DATA_DIR / "cookies.json"
STATE_DB = DATA_DIR / "state.db"

IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".heic", ".heif",
    ".nef", ".nrw", ".cr2", ".cr3", ".dng", ".arw", ".orf", ".rw2", ".raf", ".pef", ".srw",
}
SKIP_DIRS = {".dtrash", ".lrprev", "@eadir", ".zfs", ".trashes", "$recycle.bin", "thumbs"}

BASE_PARAMS = {
    "asset": "ALL",
    "tempLink": "false",
    "resourceVersion": "V2",
    "ContentType": "JSON",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("aphotos-sync")


def init_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(STATE_DB, timeout=30)
    conn.execute("PRAGMA journal_mode=DELETE;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS files (
            rel_path TEXT PRIMARY KEY,
            size INTEGER NOT NULL,
            mtime REAL NOT NULL,
            md5 TEXT,
            status TEXT NOT NULL,
            remote_id TEXT,
            error TEXT,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_status ON files(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_md5 ON files(md5)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS remote_md5s (
            md5 TEXT PRIMARY KEY,
            node_id TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS remote_folders (
            rel_dir TEXT PRIMARY KEY,
            node_id TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


def set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )
    conn.commit()


def load_cookies() -> tuple[dict, str, str]:
    if not COOKIES_PATH.is_file():
        log.error("Falta el archivo de cookies: %s", COOKIES_PATH)
        sys.exit(41)
    raw = json.loads(COOKIES_PATH.read_text(encoding="utf-8"))
    cookies = {k.strip(): str(v).strip() for k, v in raw.items() if str(v).strip()}
    if "session-id" not in cookies or not any(k.startswith("at-") for k in cookies):
        log.error("cookies.json incompleto: requiere session-id, ubid-acbes y at-acbes")
        sys.exit(41)
    tld = "es"
    for k in cookies:
        if k.startswith("at-acb"):
            tld = k.split("at-acb", 1)[1]
            break
        if k == "at-main":
            tld = "com"
    eu_tlds = {"es", "uk", "de", "fr", "it", "nl", "se", "pl", "be", "ie"}
    cdproxy = (
        "https://content-eu.drive.amazonaws.com/cdproxy/nodes"
        if tld in eu_tlds
        else "https://content-na.drive.amazonaws.com/cdproxy/nodes"
    )
    return cookies, tld, cdproxy


def make_client(cookies: dict) -> httpx.Client:
    return httpx.Client(
        cookies=cookies,
        headers={
            "user-agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "x-amzn-sessionid": cookies["session-id"],
        },
        follow_redirects=True,
        timeout=httpx.Timeout(connect=20.0, read=180.0, write=180.0, pool=30.0),
    )


def req_retry(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    for attempt in range(6):
        try:
            r = client.request(method, url, **kwargs)
            if r.status_code == 401:
                raise PermissionError("COOKIES_EXPIRED")
            if r.status_code in (429, 500, 502, 503, 504):
                wait = min(30, 2 ** (attempt + 1))
                log.warning("HTTP %d en %s, reintentando en %ds...", r.status_code, url, wait)
                time.sleep(wait)
                continue
            return r
        except PermissionError:
            raise
        except Exception as exc:
            if attempt == 5:
                raise
            wait = min(20, 2 ** (attempt + 1))
            log.warning("Error red (%s), reintentando en %ds...", exc, wait)
            time.sleep(wait)
    raise RuntimeError(f"Reintentos agotados en {url}")


def index_remote_md5s(client: httpx.Client, drive_url: str, conn: sqlite3.Connection) -> int:
    log.info("Indexando catálogo remoto completo de Amazon Photos (cursor /nodes)...")
    conn.execute("DELETE FROM remote_md5s")
    conn.commit()

    start_token = None
    total_nodes = 0
    total_md5 = 0
    pages = 0
    batch = []

    while True:
        params = dict(BASE_PARAMS)
        params["limit"] = "200"
        params["filters"] = "kind:FILE AND status:AVAILABLE"
        if start_token:
            params["startToken"] = start_token

        r = req_retry(client, "GET", f"{drive_url}/nodes", params=params)
        if r.status_code != 200:
            raise RuntimeError(f"Fallo listando /nodes: HTTP {r.status_code} {r.text[:200]}")
        data = r.json()
        items = data.get("data") or []
        pages += 1
        total_nodes += len(items)

        for it in items:
            md5 = (it.get("contentProperties") or {}).get("md5")
            if md5:
                batch.append((str(md5).lower(), str(it.get("id", "")), str(it.get("name", ""))))
                total_md5 += 1

        if len(batch) >= 4000:
            conn.executemany(
                "INSERT OR IGNORE INTO remote_md5s (md5, node_id, name) VALUES (?, ?, ?)",
                batch,
            )
            conn.commit()
            batch.clear()
            log.info("  Indexados %d archivos remotos (%d MD5) en %d páginas...", total_nodes, total_md5, pages)

        start_token = data.get("nextToken")
        if not start_token or not items:
            break

    if batch:
        conn.executemany(
            "INSERT OR IGNORE INTO remote_md5s (md5, node_id, name) VALUES (?, ?, ?)",
            batch,
        )
        conn.commit()

    cnt = conn.execute("SELECT COUNT(*) FROM remote_md5s").fetchone()[0]
    set_meta(conn, "remote_md5_count", cnt)
    set_meta(conn, "remote_indexed_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    log.info("Catálogo remoto indexado: %d hashes MD5 únicos (de %d nodos en %d páginas).", cnt, total_nodes, pages)
    return cnt


def find_or_create_child_folder(client: httpx.Client, drive_url: str, parent_id: str, name: str) -> str:
    # 1) Buscar si ya existe carpeta hija con ese nombre
    r = req_retry(
        client, "GET", f"{drive_url}/nodes/{parent_id}/children",
        params=BASE_PARAMS | {"filters": f"kind:FOLDER AND name:\"{name}\"", "limit": "50"},
    )
    if r.status_code == 200:
        for ch in r.json().get("data") or []:
            if ch.get("name") == name and ch.get("id"):
                return ch["id"]

    # 2) Crear carpeta si no existe (si 409 Conflict, Amazon devuelve el nodeId existente)
    r2 = req_retry(
        client, "POST", f"{drive_url}/nodes",
        json=BASE_PARAMS | {"kind": "FOLDER", "name": name, "parents": [parent_id]},
    )
    j = r2.json() if r2.content else {}
    nid = j.get("id") or (j.get("info") or {}).get("nodeId")
    if nid:
        return nid
    raise RuntimeError(f"No se pudo obtener/crear carpeta '{name}': HTTP {r2.status_code} {r2.text[:200]}")


def ensure_remote_folder(
    client: httpx.Client,
    drive_url: str,
    root_id: str,
    folder_cache: dict[str, str],
    conn: sqlite3.Connection,
    rel_dir: str,
) -> str:
    if rel_dir in folder_cache:
        return folder_cache[rel_dir]

    if "" not in folder_cache:
        fid = find_or_create_child_folder(client, drive_url, root_id, REMOTE_ROOT_FOLDER)
        folder_cache[""] = fid
        conn.execute("INSERT OR REPLACE INTO remote_folders (rel_dir, node_id) VALUES (?, ?)", ("", fid))
        conn.commit()

    if not rel_dir:
        return folder_cache[""]

    parts = rel_dir.split("/")
    cur_rel = ""
    parent_id = folder_cache[""]
    for part in parts:
        cur_rel = f"{cur_rel}/{part}" if cur_rel else part
        if cur_rel not in folder_cache:
            fid = find_or_create_child_folder(client, drive_url, parent_id, part)
            folder_cache[cur_rel] = fid
            conn.execute("INSERT OR REPLACE INTO remote_folders (rel_dir, node_id) VALUES (?, ?)", (cur_rel, fid))
            conn.commit()
        parent_id = folder_cache[cur_rel]
    return parent_id


def md5_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def iter_photos(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d.lower() not in SKIP_DIRS and not d.startswith(".")
        )
        for fn in sorted(filenames):
            if fn.startswith(".") or fn.startswith("._"):
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext not in IMAGE_EXTS:
                continue
            full = Path(dirpath) / fn
            rel = str(full.relative_to(root))
            yield rel, full


def upload_one(client: httpx.Client, cdproxy_url: str, file_path: Path, parent_id: str) -> tuple[str, str]:
    for attempt in range(5):
        try:
            with open(file_path, "rb") as f:
                r = client.post(
                    cdproxy_url,
                    content=f,
                    params={
                        "name": file_path.name,
                        "kind": "FILE",
                        "parentNodeId": parent_id,
                    },
                )
            if r.status_code == 401:
                raise PermissionError("COOKIES_EXPIRED")
            if r.status_code == 409:
                nid = ""
                try:
                    nid = (r.json().get("info") or {}).get("nodeId", "")
                except Exception:
                    pass
                return "already_remote", nid
            if r.status_code < 300:
                nid = ""
                try:
                    nid = r.json().get("id", "")
                except Exception:
                    pass
                return "uploaded", nid
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(min(30, 2 ** (attempt + 1)))
                continue
            return "error", f"HTTP {r.status_code}: {r.text[:180]}"
        except PermissionError:
            raise
        except Exception as exc:
            if attempt == 4:
                return "error", str(exc)[:180]
            time.sleep(min(20, 2 ** (attempt + 1)))
    return "error", "max retries exceeded"


def main():
    parser = argparse.ArgumentParser(description="Sync incremental de fotos -> Amazon Photos")
    parser.add_argument("--check", action="store_true", help="Valida sesión, uso y asegura índice MD5 remoto")
    parser.add_argument("--dry-run", action="store_true", help="Calcula qué falta subir sin transferir nada")
    parser.add_argument("--refresh-remote", action="store_true", help="Reindexa por completo los MD5 remotos")
    parser.add_argument("--max-files", type=int, default=4000, help="Máximo de archivos a subir por sesión")
    parser.add_argument("--max-gb", type=float, default=35.0, help="Máximo de GB a subir por sesión")
    args = parser.parse_args()

    conn = init_db()
    cookies, tld, cdproxy_url = load_cookies()
    drive_url = f"https://www.amazon.{tld}/drive/v1"
    client = make_client(cookies)

    try:
        r_usage = req_retry(client, "GET", f"{drive_url}/account/usage", params=BASE_PARAMS)
        if r_usage.status_code != 200:
            raise PermissionError(f"HTTP {r_usage.status_code}: {r_usage.text[:160]}")
        raw_usage = r_usage.json()

        r_root = req_retry(client, "GET", f"{drive_url}/nodes", params=BASE_PARAMS | {"filters": "isRoot:true"})
        if r_root.status_code != 200 or not (r_root.json().get("data")):
            raise PermissionError(f"Root falló: HTTP {r_root.status_code}")
        root_id = r_root.json()["data"][0]["id"]
    except Exception as exc:
        log.error("Fallo autenticando con Amazon Photos: %s", exc)
        set_meta(conn, "auth_ok", False)
        set_meta(conn, "auth_error", str(exc)[:240])
        conn.close()
        sys.exit(41)

    set_meta(conn, "auth_ok", True)
    set_meta(conn, "auth_error", "")
    set_meta(conn, "tld", tld)

    usage_summary = {}
    for k, v in raw_usage.items():
        if isinstance(v, dict) and "total" in v:
            usage_summary[k] = {
                "count": int(v["total"].get("count", 0)),
                "bytes": int(v["total"].get("bytes", 0)),
                "billable_bytes": int((v.get("billable") or {}).get("bytes", 0)),
            }
    set_meta(conn, "remote_usage", usage_summary)
    log.info(
        "Sesión OK (amazon.%s) · Fotos arriba: %d (%.2f GB, facturables: %d B) · Vídeos arriba: %d (%.2f GB)",
        tld,
        usage_summary.get("photo", {}).get("count", 0),
        usage_summary.get("photo", {}).get("bytes", 0) / 1e9,
        usage_summary.get("photo", {}).get("billable_bytes", 0),
        usage_summary.get("video", {}).get("count", 0),
        usage_summary.get("video", {}).get("bytes", 0) / 1e9,
    )

    cur_md5_cnt = conn.execute("SELECT COUNT(*) FROM remote_md5s").fetchone()[0]
    if args.refresh_remote or cur_md5_cnt == 0:
        index_remote_md5s(client, drive_url, conn)
    else:
        log.info("Usando índice MD5 remoto en caché: %d hashes.", cur_md5_cnt)

    if args.check:
        conn.close()
        client.close()
        return

    if not PHOTOS_ROOT.is_dir():
        log.error("No existe PHOTOS_ROOT: %s", PHOTOS_ROOT)
        sys.exit(1)

    remote_md5s = {r[0] for r in conn.execute("SELECT md5 FROM remote_md5s")}
    folder_cache = {r[0]: r[1] for r in conn.execute("SELECT rel_dir, node_id FROM remote_folders")}
    known = {
        rel: (size, mtime, md5, status)
        for rel, size, mtime, md5, status in conn.execute(
            "SELECT rel_path, size, mtime, md5, status FROM files"
        )
    }

    stats = {
        "scanned": 0,
        "already_local": 0,
        "already_remote_md5": 0,
        "uploaded": 0,
        "uploaded_bytes": 0,
        "errors": 0,
        "pending_remaining": 0,
    }
    max_bytes = int(args.max_gb * (1024 ** 3))
    limit_hit = False

    for rel, full in iter_photos(PHOTOS_ROOT):
        stats["scanned"] += 1
        try:
            st = full.stat()
        except OSError:
            continue

        prev = known.get(rel)
        if prev and prev[0] == st.st_size and abs(prev[1] - st.st_mtime) < 2 and prev[3] in ("uploaded", "already_remote"):
            stats["already_local"] += 1
            continue

        if limit_hit:
            stats["pending_remaining"] += 1
            continue

        digest = prev[2] if (prev and prev[0] == st.st_size and abs(prev[1] - st.st_mtime) < 2 and prev[2]) else md5_file(full)
        now_s = time.strftime("%Y-%m-%d %H:%M:%S")

        if digest.lower() in remote_md5s:
            stats["already_remote_md5"] += 1
            conn.execute(
                """INSERT INTO files (rel_path, size, mtime, md5, status, remote_id, error, updated_at)
                   VALUES (?, ?, ?, ?, 'already_remote', '', '', ?)
                   ON CONFLICT(rel_path) DO UPDATE SET
                     size=excluded.size, mtime=excluded.mtime, md5=excluded.md5,
                     status='already_remote', error='', updated_at=excluded.updated_at""",
                (rel, st.st_size, st.st_mtime, digest, now_s),
            )
            if (stats["already_remote_md5"] % 500) == 0:
                conn.commit()
                log.info("Deduplicadas ya existentes en Amazon: %d (escaneadas: %d)", stats["already_remote_md5"], stats["scanned"])
            continue

        if args.dry_run:
            stats["pending_remaining"] += 1
            continue

        rel_dir = str(Path(rel).parent)
        if rel_dir == ".":
            rel_dir = ""

        try:
            pid = ensure_remote_folder(client, drive_url, root_id, folder_cache, conn, rel_dir)
            status, detail = upload_one(client, cdproxy_url, full, pid)
        except PermissionError:
            log.error("COOKIES_EXPIRED: Amazon devolvió 401. Renueva cookies.json.")
            set_meta(conn, "auth_ok", False)
            set_meta(conn, "auth_error", "Cookies caducadas (HTTP 401)")
            conn.commit()
            conn.close()
            client.close()
            sys.exit(41)

        if status == "uploaded":
            stats["uploaded"] += 1
            stats["uploaded_bytes"] += st.st_size
            remote_md5s.add(digest.lower())
            conn.execute("INSERT OR IGNORE INTO remote_md5s (md5, node_id, name) VALUES (?, ?, ?)", (digest.lower(), detail, full.name))
        elif status == "already_remote":
            stats["already_remote_md5"] += 1
            remote_md5s.add(digest.lower())
            conn.execute("INSERT OR IGNORE INTO remote_md5s (md5, node_id, name) VALUES (?, ?, ?)", (digest.lower(), detail, full.name))
        else:
            stats["errors"] += 1
            log.warning("Error subiendo %s: %s", rel, detail)

        conn.execute(
            """INSERT INTO files (rel_path, size, mtime, md5, status, remote_id, error, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(rel_path) DO UPDATE SET
                 size=excluded.size, mtime=excluded.mtime, md5=excluded.md5,
                 status=excluded.status, remote_id=excluded.remote_id,
                 error=excluded.error, updated_at=excluded.updated_at""",
            (rel, st.st_size, st.st_mtime, digest, status, detail if status != "error" else "", detail if status == "error" else "", now_s),
        )

        if (stats["uploaded"] + stats["already_remote_md5"] + stats["errors"]) % 50 == 0:
            conn.commit()
            log.info(
                "Progreso: subidas=%d (%.2f GB) · ya_en_amazon=%d · errores=%d · carpeta='%s'",
                stats["uploaded"], stats["uploaded_bytes"] / 1e9,
                stats["already_remote_md5"] + stats["already_local"],
                stats["errors"], rel_dir or REMOTE_ROOT_FOLDER,
            )

        if stats["uploaded"] >= args.max_files or stats["uploaded_bytes"] >= max_bytes:
            limit_hit = True
            log.info("Límite de sesión alcanzado (%d archivos / %.2f GB). El resto continúa mañana.", stats["uploaded"], stats["uploaded_bytes"] / 1e9)

    conn.commit()
    set_meta(conn, "last_stats", stats)
    set_meta(conn, "last_run", time.strftime("%Y-%m-%d %H:%M:%S"))
    log.info("========================================")
    log.info("Resumen sesión Amazon Photos (JPG + RAW, sin vídeos):")
    log.info("  Escaneadas (fotos+RAW): %d", stats["scanned"])
    log.info("  Ya en Amazon (MD5/DB):  %d", stats["already_local"] + stats["already_remote_md5"])
    log.info("  Subidas OK esta sesión: %d (%.2f GB)", stats["uploaded"], stats["uploaded_bytes"] / 1e9)
    log.info("  Pendientes restantes:   %d", stats["pending_remaining"])
    log.info("  Errores esta sesión:    %d", stats["errors"])
    log.info("========================================")
    conn.close()
    client.close()


if __name__ == "__main__":
    main()

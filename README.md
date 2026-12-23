# Amazon Photos Sync (Docker + noVNC + Playwright Auto-Refresh)

Sincronizador incremental y ligero para hacer copia de seguridad de una biblioteca local de fotografías hacia **Amazon Photos** (aprovechando el almacenamiento ilimitado de fotos incluido en Amazon Prime), diseñado para servidores domésticos/homelabs con **consumo `0 MB` de RAM en reposo**.

## Características principales

- **Solo fotos y RAW originales (sin vídeos):** sube `.jpg`, `.jpeg`, `.png`, `.tif`, `.tiff`, `.webp`, `.heic`, `.heif`, `.nef`, `.nrw`, `.cr2`, `.cr3`, `.dng`, `.arw`, `.orf`, `.rw2`, `.raf`, `.pef`, `.srw` y omite estrictamente cualquier vídeo para no consumir la cuota de 5 GB de vídeo de Prime.
- **Deduplicación real por MD5:** en el primer arranque indexa el catálogo remoto completo en una base de datos SQLite local (`data/state.db`) para **no volver a subir ni una sola foto que ya exista en Amazon Photos**, aunque esté en otra carpeta.
- **Montaje en solo lectura (`:ro`):** el contenedor jamás modifica ni borra tu biblioteca local.
- **Gestión de sesión sin copiar cookies a mano (`0 MB` de RAM en reposo):**
  - **Login interactivo puntual por noVNC (`start-login.sh`):** levanta un contenedor temporal con Chromium + noVNC en tu red local. Inicias sesión una sola vez en Amazon (pasando tu 2FA normal y marcando *"Mantener sesión iniciada"*), el script detecta automáticamente el `200 OK` de la API, guarda las cookies en `data/cookies.json` (`chmod 600`), conserva el perfil en `data/chrome_profile/` y **se cierra automáticamente** liberando toda la RAM.
  - **Renovación automática antes de cada copia (`run-sync.sh`):** primero valida las cookies actuales con `httpx` en `<1 s` (sin abrir Chromium). Solo si Amazon devuelve `401`, lanza Chromium en modo *headless* durante ~10 segundos con el perfil guardado para refrescar las cookies y vuelve a cerrarlo al instante.
- **Límites diarios configurables:** `MAX_FILES` y `MAX_GB` para hacer subidas progresivas y seguras con `flock` anti-solapamiento.
- **Código de salida `41` si requiere re-login:** ideal para disparar alertas en Home Assistant, Uptime Kuma o tu panel de backups.

---

## Arquitectura

```mermaid
flowchart LR
    A["start-login.sh (solo 1 vez)"] --> B["Docker: amazon-photos-auth (noVNC :6080)"]
    B -- "Detecta 200 OK y se cierra solo" --> C["data/chrome_profile + data/cookies.json"]
    D["systemd timer / cron diario"] --> E["run-sync.sh"]
    E --> F["1. amazon-photos-auth refresh (headless, --rm)"]
    C <--> F
    F -- "OK (0 MB RAM al salir)" --> G["2. amazon-photos-sync (httpx + SQLite, --rm)"]
    H["Biblioteca local (:ro)"] --> G
    C --> G
    G --> I["Amazon Photos (JPG + RAW)"]
```

---

## Requisitos

- Linux con **Docker**
- Cuenta de **Amazon Prime / Amazon Photos**
- Red local (LAN) para acceder puntualmente a noVNC durante el login inicial

---

## Instalación rápida

### 1. Clonar y configurar `.env`

```bash
git clone https://github.com/xtoxico/amazon-photos-sync.git
cd amazon-photos-sync
cp .env.example .env
nano .env
```

Variables disponibles en `.env`:

| Variable | Descripción | Ejemplo |
|---|---|---|
| `PHOTOS_HOST_DIR` | Carpeta local con tus fotos (se monta en `:ro`) | `/mnt/nas/Fotografia` |
| `REMOTE_ROOT_FOLDER` | Carpeta raíz destino dentro de Amazon Photos | `Fotografia` |
| `AMAZON_TLD` | Dominio de tu cuenta Amazon (`es`, `com`, `de`, `fr`, `co.uk`, `it`...) | `es` |
| `LAN_BIND_IP` | IP local donde escuchará noVNC (**no exponer a Internet**) | `192.168.1.50` |
| `NOVNC_PORT` | Puerto local de noVNC | `6080` |
| `MAX_FILES` | Máximo de archivos nuevos por ejecución | `4000` |
| `MAX_GB` | Máximo de GB por ejecución | `35` |
| `DOCKER_USER` | `UID:GID` con permisos sobre `./data` | `1000:1000` |
| `TZ` | Zona horaria | `Europe/Madrid` |

### 2. Construir las dos imágenes Docker

```bash
# Imagen principal de subida (muy ligera: Python slim + httpx)
docker build -t amazon-photos-sync:latest .

# Imagen de autenticación (Chromium + Playwright + noVNC, solo se ejecuta bajo demanda)
docker build -t amazon-photos-auth:latest ./auth
```

### 3. Iniciar sesión una sola vez (noVNC)

```bash
./start-login.sh
```

1. Abre la URL que muestra el script en tu navegador (p. ej. `http://192.168.1.50:6080/vnc.html?autoconnect=true&resize=scale`).
2. Inicia sesión en Amazon Photos con tu usuario, contraseña y 2FA habituales, marcando **«Mantener sesión iniciada»**.
3. En cuanto el script comprueba que la API responde `200 OK`, muestra una pantalla verde de confirmación, guarda `data/cookies.json` (`0600`) y `data/chrome_profile/`, y **detiene y elimina el contenedor automáticamente** (`0 MB` de RAM).
4. Si no completas el login, el contenedor se apaga solo tras 20 minutos por seguridad.

### 4. Ejecutar una sincronización (o programarla con `systemd`)

Prueba manual:
```bash
./run-sync.sh
tail -f data/sync.log
```

Para automatizarla cada madrugada, adapta las rutas en `systemd/amazon-photos-sync.service` y `systemd/amazon-photos-sync.timer` y actívalo:

```bash
sudo cp systemd/amazon-photos-sync.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now amazon-photos-sync.timer
```

---

## Seguridad y buenas prácticas

- **Nunca subas `data/` ni `.env` a Git** (ya están excluidos en `.gitignore`).
- `LAN_BIND_IP` debe apuntar a tu IP privada o `127.0.0.1`; **no publiques el puerto `6080` a Internet** (noVNC no tiene contraseña porque está pensado para uso puntual en LAN y se apaga solo).
- El contenedor `amazon-photos-auth` **no intenta resolver ni saltar CAPTCHAs ni 2FA**: el login inicial siempre lo realiza el usuario de forma legítima y visible.

---

## Licencia

MIT

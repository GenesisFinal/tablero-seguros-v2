#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
===============================================================================
TABLERO DE SEGUROS V2 - MERCADO ASEGURADOR ARGENTINO
Monitor Autónomo SINENSUP (SSN), Verificador SHA-256, Compilador y Deploy
===============================================================================
1. Consulta en vivo el portal oficial SINENSUP (https://sinensup.ssn.gob.ar/Sinensup/).
2. Detecta automáticamente:
   a) Cualquier nuevo trimestre publicado por la SSN (>= 2021-2).
   b) Rectificaciones o incorporaciones tardías de balances en los últimos 3
      trimestres publicados por SINENSUP comparando el hash SHA-256 del .mdb
      remoto contra 'data_v2/sinensup_hashes.json' y 'Bases/{periodo}.mdb'.
   c) Nuevos boletines trimestrales de Asegurados/Rentistas de Seguros de Retiro
      publicados por la SSN en su planilla oficial vinculada a argentina.gob.ar.
3. Si detecta cualquier novedad o rectificación, extrae las bases .mdb en 'Bases/',
   invalida el caché Parquet de los períodos modificados, recompila el dataset
   multi-trimestral con Emisión Directa Neta e IPC INDEC actualizado, sincroniza
   'tablero_v2.html' / 'index.html' y despliega automáticamente en GitHub Pages.

Uso:
  python3 actualizar_tablero_v2.py                 # Modo autónomo completo (nuevos períodos + SHA-256 últimos 3 trimestres + Retiro)
  python3 actualizar_tablero_v2.py --auto          # Alias explícito para ejecución desatendida (macOS launchd / cron)
  python3 actualizar_tablero_v2.py --auto --ci     # Modo GitHub Actions (compila sin usar API REST de deploy; el workflow hace git push)
  python3 actualizar_tablero_v2.py --check         # Solo verifica en vivo períodos nuevos y SHA-256 en SINENSUP sin modificar archivos
  python3 actualizar_tablero_v2.py --force         # Fuerza recompilación completa de todas las bases y despliegue a GitHub Pages
  python3 actualizar_tablero_v2.py --period 2026-3 # Fuerza re-descarga de un período específico desde SINENSUP
  python3 actualizar_tablero_v2.py --deploy-only   # Solo sincroniza los archivos actuales con GitHub Pages
"""

import os
import io
import sys
import glob
import json
import time
import base64
import shutil
import hashlib
import zipfile
import argparse
import datetime
import subprocess
from urllib.parse import urljoin
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BASES_DIR = os.path.join(BASE_DIR, "Bases")
SRC_V2_DIR = os.path.join(BASE_DIR, "src_v2")
DATA_V2_DIR = os.path.join(BASE_DIR, "data_v2")
HASHES_FILE = os.path.join(DATA_V2_DIR, "sinensup_hashes.json")
DATASET_JSON_FILE = os.path.join(DATA_V2_DIR, "dataset_v2.json")
TOKEN_FILE = os.path.join(BASE_DIR, "GitHub token.txt")
REPO_NAME = "tablero-seguros-v2"

BASE_SSN_URL = "https://sinensup.ssn.gob.ar"
PORTAL_URL = f"{BASE_SSN_URL}/Sinensup/menu.faces?idSession=reportes"
FRAME_CENTRAL_URL = f"{BASE_SSN_URL}/Sinensup/sinesup_frame_central.html"
MENU2_URL = f"{BASE_SSN_URL}/Sinensup/menu2.faces"
ZIP_PAGE_URL = f"{BASE_SSN_URL}/Sinensup/facelets/archivoZipBalances.faces"

# Cantidad de trimestres recientes a re-verificar siempre por SHA-256 para
# capturar presentaciones tardías y balances rectificativos publicados por SSN.
RECENT_HASH_CHECK_COUNT = 3

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
}

FILES_TO_DEPLOY = [
    ("tablero_v2.html", "index.html"),
    ("tablero_v2.html", "tablero_v2.html"),
    (".nojekyll", ".nojekyll"),
    (".gitignore", ".gitignore"),
    ("README.md", "README.md"),
    ("requirements.txt", "requirements.txt"),
    (".github/workflows/auto_update_ssn.yml", ".github/workflows/auto_update_ssn.yml"),
    ("actualizar_tablero_v2.py", "actualizar_tablero_v2.py"),
    ("src_v2/db_engine_v2.py", "src_v2/db_engine_v2.py"),
    ("src_v2/insurance_kpis_v2.py", "src_v2/insurance_kpis_v2.py"),
    ("src_v2/build_v2_data.py", "src_v2/build_v2_data.py"),
    ("data_v2/sinensup_hashes.json", "data_v2/sinensup_hashes.json"),
    ("data_v2/dataset_v2.js", "data_v2/dataset_v2.js"),
    ("data_v2/dataset_v2.json", "data_v2/dataset_v2.json"),
    ("favicon.svg", "favicon.svg"),
    ("favicon-32x32.png", "favicon-32x32.png"),
    ("favicon-192x192.png", "favicon-192x192.png")
]

sys.path.insert(0, SRC_V2_DIR)
from build_v2_data import build_all_v2_datasets, discover_ssn_retiro_asegurados_urls


def notify_system(title, message, is_error=False):
    """Muestra una notificación nativa en macOS o Windows (silenciosa en Linux CI)."""
    try:
        if sys.platform == "darwin":
            safe_title = title.replace('"', '\\"')
            safe_msg = message.replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display notification "{safe_msg}" with title "{safe_title}"'],
                capture_output=True,
                text=True,
                timeout=5
            )
        elif sys.platform.startswith("win"):
            ps_script = f"""
            [reflection.assembly]::loadwithpartialname('System.Windows.Forms') | Out-Null
            $notify = New-Object System.Windows.Forms.NotifyIcon
            $notify.Icon = [System.Drawing.SystemIcons]::Information
            $notify.BalloonTipTitle = "{title}"
            $notify.BalloonTipText = "{message}"
            $notify.BalloonTipIcon = [System.Drawing.Forms.ToolTipIcon]::{"Error" if is_error else "Info"}
            $notify.Visible = $True
            $notify.ShowBalloonTip(10000)
            Start-Sleep -Seconds 1
            $notify.Dispose()
            """
            subprocess.run(["powershell", "-Command", ps_script], capture_output=True, text=True, timeout=15)
    except Exception:
        pass


def compute_file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(131072)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def get_local_periods():
    """Devuelve la lista ordenada de períodos (.mdb) disponibles localmente en Bases/."""
    os.makedirs(BASES_DIR, exist_ok=True)
    mdb_files = glob.glob(os.path.join(BASES_DIR, "*.mdb"))
    periods = []
    for f in mdb_files:
        base = os.path.basename(f).replace(".mdb", "").strip()
        if "-" in base:
            periods.append(base)
    return sorted(periods)


def get_compiled_periods_from_dataset():
    """Devuelve los períodos ya presentes en data_v2/dataset_v2.json (útil en ejecución cloud CI)."""
    if not os.path.exists(DATASET_JSON_FILE):
        return []
    try:
        with open(DATASET_JSON_FILE, "r", encoding="utf-8") as f:
            meta = json.load(f)
        return sorted(meta.get("available_periods") or list((meta.get("periods_data") or {}).keys()))
    except Exception:
        return []


def load_or_seed_hashes_manifest():
    """
    Carga data_v2/sinensup_hashes.json sin hidratar archivos históricos antiguos de Google Drive.
    Solo registra metadatos livianos (tamaño) para períodos antiguos y calcula SHA-256 únicamente
    sobre los trimestres recientes bajo verificación activa.
    """
    os.makedirs(DATA_V2_DIR, exist_ok=True)
    manifest = {"periods": {}, "updated_at": None}
    if os.path.exists(HASHES_FILE):
        try:
            with open(HASHES_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict) and isinstance(loaded.get("periods"), dict):
                manifest = loaded
        except Exception:
            pass

    for p in get_local_periods():
        mdb_path = os.path.join(BASES_DIR, f"{p}.mdb")
        if not os.path.exists(mdb_path):
            continue
        if p not in manifest["periods"]:
            manifest["periods"][p] = {
                "mdb_sha256": None,
                "mdb_size": os.path.getsize(mdb_path),
                "updated_at": None
            }
    return manifest


def wait_for_network_dns(host="sinensup.ssn.gob.ar", max_wait_s=25):
    """Espera hasta max_wait_s a que el DNS/Wi-Fi esté disponible (útil al despertar macOS en launchd)."""
    import socket
    deadline = time.time() + max_wait_s
    while True:
        try:
            socket.getaddrinfo(host, 443)
            return True
        except OSError:
            if time.time() >= deadline:
                return False
            time.sleep(2)


def save_hashes_manifest(manifest):
    os.makedirs(DATA_V2_DIR, exist_ok=True)
    manifest["periods"] = dict(sorted(manifest.get("periods", {}).items()))
    manifest["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(HASHES_FILE, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
        f.write("\n")


def _extract_zip_form(html_text):
    """Extrae action_url, payload hidden/submit, select_name y períodos disponibles del formulario JSF."""
    soup = BeautifulSoup(html_text, "html.parser")
    for form in soup.find_all("form"):
        select = form.find("select", attrs={"name": lambda v: bool(v and v.endswith(":periodo"))}) or form.find("select")
        if not select:
            continue
        opts = [opt.get("value", "").strip() for opt in select.find_all("option") if opt.get("value", "").strip()]
        if not opts:
            continue
        action = form.get("action") or "/Sinensup/facelets/archivoZipBalances.faces"
        payload = {}
        for inp in form.find_all("input"):
            itype = (inp.get("type") or "").lower()
            name = inp.get("name")
            if name and itype == "hidden":
                payload[name] = inp.get("value", "")
        submit_btn = None
        for inp in form.find_all("input", attrs={"type": "submit"}):
            if "descargar" in (inp.get("value") or "").lower():
                submit_btn = inp
                break
        if submit_btn is None:
            submit_btn = form.find("input", attrs={"type": "submit"})
        if submit_btn and submit_btn.get("name"):
            payload[submit_btn["name"]] = submit_btn.get("value", "Descargar")
        else:
            fid = form.get("id", "j_id33")
            payload[f"{fid}:j_id39"] = "Descargar"
        return urljoin(BASE_SSN_URL, action), payload, select.get("name", "j_id33:periodo"), opts
    raise RuntimeError("No se encontró el formulario JSF de descarga de balances en SINENSUP.")


def connect_ssn_portal():
    """Conecta al portal SINENSUP de la SSN con hasta 3 reintentos y devuelve sesión + períodos publicados."""
    last_err = None
    for attempt in range(1, 4):
        try:
            s = requests.Session()
            s.headers.update(HEADERS)
            s.get(PORTAL_URL, verify=False, timeout=25)
            s.get(FRAME_CENTRAL_URL, verify=False, timeout=25)
            r_menu2 = s.get(MENU2_URL, verify=False, timeout=25)

            soup = BeautifulSoup(r_menu2.text, "html.parser")
            vs_el = soup.find("input", {"name": "javax.faces.ViewState"})
            if not vs_el:
                raise RuntimeError("No se pudo obtener javax.faces.ViewState en menu2.faces.")

            post_data = {
                "j_id6": "j_id6",
                "j_id6_SUBMIT": "1",
                "javax.faces.ViewState": vs_el["value"],
                "jscook_action": "j_id6_j_id19_menu:A]archivozipbalances"
            }
            r_zip_page = s.post(MENU2_URL, data=post_data, verify=False, timeout=25)
            action_url, payload, select_name, available_periods = _extract_zip_form(r_zip_page.text)
            return {
                "session": s,
                "action_url": action_url,
                "payload": payload,
                "select_name": select_name,
                "available_periods": available_periods
            }
        except Exception as exc:
            last_err = exc
            if attempt < 3:
                time.sleep(2 * attempt)
    raise RuntimeError(f"No se pudo conectar a SINENSUP tras 3 intentos: {last_err}")


def fetch_remote_period_zip_bytes(session, target_period):
    """Descarga en memoria los bytes del ZIP oficial de un período desde SINENSUP con hasta 3 reintentos."""
    last_err = None
    cur_session = session
    for attempt in range(1, 4):
        try:
            r_page = cur_session.get(ZIP_PAGE_URL, verify=False, timeout=25)
            if r_page.status_code == 200 and ":periodo" in r_page.text:
                action_url, payload, select_name, _ = _extract_zip_form(r_page.text)
            else:
                info = connect_ssn_portal()
                cur_session = info["session"]
                action_url, payload, select_name = info["action_url"], dict(info["payload"]), info["select_name"]

            payload[select_name] = target_period
            r_file = cur_session.post(action_url, data=payload, verify=False, timeout=120)
            r_file.raise_for_status()
            zbytes = r_file.content
            if len(zbytes) < 10000 or not zbytes.startswith(b"PK"):
                raise RuntimeError(f"Respuesta no es un ZIP válido para {target_period} ({len(zbytes)} bytes).")
            return cur_session, zbytes
        except Exception as exc:
            last_err = exc
            if attempt < 3:
                time.sleep(2 * attempt)
                try:
                    cur_session = connect_ssn_portal()["session"]
                except Exception:
                    pass
    raise RuntimeError(f"Fallo al descargar {target_period}.zip tras 3 intentos: {last_err}")


def inspect_mdb_from_zip_bytes(zbytes):
    """Extrae los bytes y metadatos SHA-256 de la base .mdb contenida en el ZIP de SINENSUP."""
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        for member in zf.namelist():
            if member.lower().endswith(".mdb"):
                mbytes = zf.read(member)
                sha = hashlib.sha256(mbytes).hexdigest()
                return mbytes, sha, len(mbytes)
    raise RuntimeError("El archivo ZIP de SINENSUP no contiene ninguna base .mdb.")


def write_mdb_and_invalidate_cache(target_period, mdb_bytes):
    """Escribe Bases/{target_period}.mdb de forma atómica e invalida su caché Parquet."""
    os.makedirs(BASES_DIR, exist_ok=True)
    target_mdb_path = os.path.join(BASES_DIR, f"{target_period}.mdb")
    tmp_mdb_path = os.path.join(BASES_DIR, f"{target_period}.mdb.tmp")
    with open(tmp_mdb_path, "wb") as wf:
        wf.write(mdb_bytes)
    os.replace(tmp_mdb_path, target_mdb_path)

    for ext in (".parquet", ".meta.json"):
        cache_p = os.path.join(BASE_DIR, ".cache", "v2_parquet", f"{target_period}{ext}")
        if os.path.exists(cache_p):
            try:
                os.remove(cache_p)
            except Exception:
                pass
    return target_mdb_path


def download_and_extract_period_to_bases(portal_info, target_period):
    """Compatibilidad directa: descarga y guarda Bases/{target_period}.mdb."""
    _, zbytes = fetch_remote_period_zip_bytes(portal_info["session"], target_period)
    mbytes, sha, sz = inspect_mdb_from_zip_bytes(zbytes)
    path = write_mdb_and_invalidate_cache(target_period, mbytes)
    print(f"[SINENSUP] Base Access guardada: {path} ({sz:,} bytes | sha256={sha[:16]}...)")
    return path, sha, sz


def check_pending_retiro_asegurados_update(known_periods):
    """Verifica si la SSN publicó un nuevo Excel de Asegurados de Retiro aún no reflejado en dataset_v2.json."""
    if not os.path.exists(DATASET_JSON_FILE):
        return []
    try:
        discovered = discover_ssn_retiro_asegurados_urls()
        with open(DATASET_JSON_FILE, "r", encoding="utf-8") as f:
            master = json.load(f)
        p_data = master.get("periods_data") or {}
        pending = []
        for p_key, (expected_lbl, _) in discovered.items():
            if p_key in p_data:
                cur_lbl = ((p_data[p_key].get("retiro_details") or {}).get("asegurados_periodo") or "").strip()
                if cur_lbl != expected_lbl:
                    pending.append((p_key, cur_lbl, expected_lbl))
        return pending
    except Exception:
        return []


def deploy_to_github_pages(commit_msg=None, force_upload_datasets=True):
    """Sube los archivos actualizados a GitHub Pages usando Git Data API y base_tree."""
    if not os.path.exists(TOKEN_FILE):
        print("[GitHub] No se encontró 'GitHub token.txt', omitiendo despliegue por API REST.")
        return False

    with open(TOKEN_FILE, "r", encoding="utf-8") as f:
        lines = [l.strip() for l in f.read().splitlines() if l.strip().startswith(("ghp_", "github_pat_"))]
        token = lines[0] if lines else None

    if not token:
        print("[GitHub] Token inválido o vacío en 'GitHub token.txt'.")
        return False

    shutil.copyfile(os.path.join(BASE_DIR, "tablero_v2.html"), os.path.join(BASE_DIR, "index.html"))

    session = requests.Session()
    retries = Retry(total=5, backoff_factor=1, status_forcelist=[500, 502, 503, 504, 429])
    session.mount("https://", HTTPAdapter(max_retries=retries))

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"
    }

    user_resp = session.get("https://api.github.com/user", headers=headers, timeout=30)
    user_resp.raise_for_status()
    user_login = user_resp.json()["login"]
    repo_full = f"{user_login}/{REPO_NAME}"

    ref_resp = session.get(f"https://api.github.com/repos/{repo_full}/git/ref/heads/main", headers=headers, timeout=30)
    ref_resp.raise_for_status()
    latest_commit_sha = ref_resp.json()["object"]["sha"]
    print(f"[GitHub] Rama base 'main' (Commit: {latest_commit_sha[:7]})")

    commit_resp = session.get(f"https://api.github.com/repos/{repo_full}/git/commits/{latest_commit_sha}", headers=headers, timeout=30)
    commit_resp.raise_for_status()
    base_tree_sha = commit_resp.json()["tree"]["sha"]

    tree_resp = session.get(f"https://api.github.com/repos/{repo_full}/git/trees/{base_tree_sha}?recursive=1", headers=headers, timeout=30)
    tree_resp.raise_for_status()
    existing_tree_map = {item["path"]: item["sha"] for item in tree_resp.json().get("tree", []) if item.get("type") == "blob"}

    always_upload = {
        "index.html",
        "tablero_v2.html",
        ".gitignore",
        "requirements.txt",
        ".github/workflows/auto_update_ssn.yml",
        "actualizar_tablero_v2.py",
        "src_v2/db_engine_v2.py",
        "src_v2/build_v2_data.py",
        "src_v2/insurance_kpis_v2.py",
        "data_v2/sinensup_hashes.json"
    }
    if force_upload_datasets:
        always_upload.update({"data_v2/dataset_v2.js", "data_v2/dataset_v2.json"})

    def git_blob_sha1(raw_bytes):
        hdr = f"blob {len(raw_bytes)}\0".encode("ascii")
        return hashlib.sha1(hdr + raw_bytes).hexdigest()

    def create_blob(raw_bytes, repo_rel):
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        url = f"https://api.github.com/repos/{repo_full}/git/blobs"
        for attempt in range(1, 6):
            try:
                resp = session.post(url, headers=headers, json={"content": encoded, "encoding": "base64"}, timeout=180)
                if resp.status_code in (200, 201):
                    return resp.json()["sha"]
            except Exception as e:
                print(f"    Reintento {attempt} subiendo blob {repo_rel} ({e})...")
            time.sleep(2 * attempt)
        raise RuntimeError(f"No se pudo subir blob para {repo_rel}")

    tree_items = []
    changed_blobs = 0
    for local_rel, repo_rel in FILES_TO_DEPLOY:
        full_src = os.path.join(BASE_DIR, local_rel)
        if not os.path.exists(full_src):
            continue

        with open(full_src, "rb") as bf:
            raw_bytes = bf.read()
        local_git_sha = git_blob_sha1(raw_bytes)
        remote_git_sha = existing_tree_map.get(repo_rel)

        if remote_git_sha == local_git_sha:
            print(f"  -> Sin cambios en {repo_rel} (SHA: {local_git_sha[:7]})")
            continue

        if repo_rel in always_upload or remote_git_sha is None or force_upload_datasets:
            print(f"  -> Subiendo {repo_rel} ({len(raw_bytes):,} bytes)...")
            sha = create_blob(raw_bytes, repo_rel)
            tree_items.append({
                "path": repo_rel,
                "mode": "100644",
                "type": "blob",
                "sha": sha
            })
            changed_blobs += 1

    if changed_blobs == 0:
        print("[GitHub] Todos los archivos remotos en 'main' ya coinciden exactamente con la copia local.")
        return True

    tree_create_resp = session.post(
        f"https://api.github.com/repos/{repo_full}/git/trees",
        headers=headers,
        json={"base_tree": base_tree_sha, "tree": tree_items},
        timeout=60
    )
    tree_create_resp.raise_for_status()
    new_tree_sha = tree_create_resp.json()["sha"]

    if new_tree_sha == base_tree_sha:
        print("[GitHub] El árbol Git no cambió; no se requiere nuevo commit.")
        return True

    msg = commit_msg or f"Actualización automática Tablero de Seguros V2 ({datetime.datetime.now().strftime('%Y-%m-%d %H:%M')})"
    new_commit_resp = session.post(
        f"https://api.github.com/repos/{repo_full}/git/commits",
        headers=headers,
        json={"message": msg, "tree": new_tree_sha, "parents": [latest_commit_sha]},
        timeout=60
    )
    new_commit_resp.raise_for_status()
    new_commit_sha = new_commit_resp.json()["sha"]

    patch_resp = session.patch(
        f"https://api.github.com/repos/{repo_full}/git/refs/heads/main",
        headers=headers,
        json={"sha": new_commit_sha},
        timeout=60
    )
    if patch_resp.status_code == 200:
        print("\n===========================================================================")
        print(f"  [OK] DESPLIEGUE EXITOSO EN GITHUB PAGES (Commit: {new_commit_sha[:7]})")
        print(f"  URL Pública: https://{user_login.lower()}.github.io/{REPO_NAME}/")
        print("===========================================================================\n")
        return True
    else:
        print(f"[Error GitHub] {patch_resp.text}")
        return False


def main():
    parser = argparse.ArgumentParser(description="Monitor Autónomo SINENSUP, Verificador SHA-256, Compilador y Desplegador del Tablero de Seguros V2")
    parser.add_argument("--check", action="store_true", help="Solo consultar SINENSUP (nuevos períodos + SHA-256 recientes + boletín Retiro) sin modificar archivos")
    parser.add_argument("--force", action="store_true", help="Forzar recompilación completa de todas las bases y despliegue")
    parser.add_argument("--period", type=str, help="Forzar descarga de un período específico desde SINENSUP (ej: 2026-3)")
    parser.add_argument("--deploy-only", action="store_true", help="Solo sincronizar los archivos actuales a GitHub Pages")
    parser.add_argument("--auto", action="store_true", help="Modo autónomo desatendido (nuevos períodos + rectificaciones SHA-256 + boletín Retiro)")
    parser.add_argument("--scheduled", action="store_true", help="Alias compatible de --auto (siempre verifica nuevos períodos y rectificaciones SHA-256)")
    parser.add_argument("--ci", action="store_true", help="Ejecución dentro de GitHub Actions (omite deploy vía API REST para que el workflow haga git push)")
    args = parser.parse_args()

    local_mdb_periods = get_local_periods()
    compiled_periods = get_compiled_periods_from_dataset()
    known_periods = sorted(set(local_mdb_periods) | set(compiled_periods))
    latest_known = known_periods[-1] if known_periods else "Ninguno"
    manifest = load_or_seed_hashes_manifest()

    print("=" * 80)
    print("  TABLERO DE SEGUROS V2 - MONITOR AUTÓNOMO SINENSUP (SSN)")
    print(f"  Fecha de ejecución         : {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  Períodos compilados        : {len(known_periods)} ({known_periods[0] if known_periods else '-'} a {latest_known})")
    print(f"  Bases .mdb locales         : {len(local_mdb_periods)}")
    print(f"  Control rectificaciones    : SHA-256 sobre últimos {RECENT_HASH_CHECK_COUNT} trimestres publicados")
    print("=" * 80)

    if args.deploy_only:
        save_hashes_manifest(manifest)
        deploy_to_github_pages(commit_msg="Sync Tablero de Seguros V2", force_upload_datasets=False)
        return

    changed_periods = []
    change_reasons = []
    manifest_dirty = False

    try:
        wait_for_network_dns("sinensup.ssn.gob.ar", max_wait_s=25)
        portal_info = connect_ssn_portal()
        session = portal_info["session"]
        remote_periods = [p for p in portal_info["available_periods"] if p >= "2021-2"]
        latest_remote = remote_periods[0] if remote_periods else None
        print(f"[SINENSUP Web] Períodos publicados en SSN: {', '.join(remote_periods[:8])}...")
        print(f"[SINENSUP Web] Último período en SSN: {latest_remote} | Último en tablero: {latest_known}")

        if args.period:
            targets_to_download = [args.period]
        else:
            # 1. Períodos nuevos (o faltantes localmente si corremos en la Mac con carpeta Bases/ poblada)
            has_local_archive = (not args.ci) and len(local_mdb_periods) >= 10
            missing = [
                p for p in remote_periods
                if (p not in known_periods) or (has_local_archive and p not in local_mdb_periods)
            ]
            # 2. Últimos RECENT_HASH_CHECK_COUNT trimestres publicados para verificar rectificaciones por SHA-256
            recent_to_verify = [p for p in remote_periods[:RECENT_HASH_CHECK_COUNT] if p not in missing]
            targets_to_download = sorted(missing) + recent_to_verify

        for p_target in targets_to_download:
            is_explicit = (args.period == p_target)
            is_missing = (p_target not in known_periods) or ((not args.ci) and len(local_mdb_periods) >= 10 and p_target not in local_mdb_periods)

            if args.check and is_missing:
                print(f"  [NOVEDAD] Período nuevo pendiente de descarga: {p_target}")
                changed_periods.append(p_target)
                change_reasons.append(f"nuevo período {p_target}")
                continue

            print(f"[SINENSUP SHA-256] Verificando '{p_target}.zip' en origen...")
            session, zbytes = fetch_remote_period_zip_bytes(session, p_target)
            mbytes, remote_sha, remote_size = inspect_mdb_from_zip_bytes(zbytes)

            recorded_sha = (manifest.get("periods", {}).get(p_target) or {}).get("mdb_sha256")
            local_mdb_path = os.path.join(BASES_DIR, f"{p_target}.mdb")
            local_sha = compute_file_sha256(local_mdb_path) if os.path.exists(local_mdb_path) else None

            sha_matches_manifest = bool(recorded_sha) and (recorded_sha == remote_sha)
            if args.ci:
                is_up_to_date = sha_matches_manifest
            else:
                is_up_to_date = (local_sha == remote_sha)

            if not is_explicit and not is_missing and is_up_to_date:
                if not sha_matches_manifest:
                    manifest.setdefault("periods", {})[p_target] = {
                        "mdb_sha256": remote_sha,
                        "mdb_size": remote_size,
                        "zip_size": len(zbytes),
                        "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    }
                    manifest_dirty = True
                print(f"  [OK] {p_target}: sin cambios en SSN ({remote_size:,} bytes | sha256={remote_sha[:16]})")
                continue

            reason = "nuevo trimestre" if p_target not in known_periods else (
                "descarga manual" if is_explicit else "rectificación/incorporación de balances SSN"
            )
            print(f"  [ACTUALIZACIÓN DETECTADA] {p_target} ({reason}): {remote_size:,} bytes | sha256={remote_sha[:16]}")

            if not args.check:
                write_mdb_and_invalidate_cache(p_target, mbytes)
                manifest.setdefault("periods", {})[p_target] = {
                    "mdb_sha256": remote_sha,
                    "mdb_size": remote_size,
                    "zip_size": len(zbytes),
                    "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                }

            changed_periods.append(p_target)
            change_reasons.append(f"{p_target} ({reason})")

    except Exception as e:
        print(f"\n[Aviso SINENSUP] Error consultando el portal en vivo: {e}")
        if args.check or args.ci:
            if args.ci:
                print("[CI] Se aborta sin fallo duro por indisponibilidad temporal del portal SINENSUP.")
            return

    pending_retiro = check_pending_retiro_asegurados_update(known_periods)
    if pending_retiro:
        for p_ret, old_lbl, new_lbl in pending_retiro:
            print(f"[SSN Retiro Asegurados] Nuevo boletín detectado para {p_ret}: '{old_lbl}' -> '{new_lbl}'")
            change_reasons.append(f"boletín Retiro {new_lbl}")

    if args.check:
        if changed_periods or pending_retiro:
            print(f"\n[RESUMEN CHECK] Actualizaciones disponibles en SSN: {', '.join(change_reasons)}")
        else:
            print("\n[AL DÍA] Todos los períodos y hashes SHA-256 coinciden 100% con SINENSUP y Estadísticas SSN.")
        return

    if changed_periods or pending_retiro or args.force:
        save_hashes_manifest(manifest)
        start_time = time.time()
        print("\n>> Ejecutando compilación multi-trimestral con Emisión Directa Neta e IPC INDEC...")
        if args.force:
            build_all_v2_datasets(force_full=True)
        else:
            build_all_v2_datasets(changed_periods=changed_periods, force_full=False)
        save_hashes_manifest(manifest)
        elapsed = time.time() - start_time
        print(f"[OK] Compilación finalizada en {elapsed:.1f}s.")

        summary_txt = ", ".join(change_reasons) if change_reasons else "recompilación completa"
        commit_title = f"Actualización automática SSN: {summary_txt}"

        if not args.ci:
            deploy_to_github_pages(commit_msg=commit_title, force_upload_datasets=True)
            notify_system(
                "Tablero de Seguros v2 Actualizado",
                f"Novedades SSN publicadas: {summary_txt}",
                is_error=False
            )
    else:
        if manifest_dirty or not os.path.exists(HASHES_FILE):
            save_hashes_manifest(manifest)
        print("\n[AL DÍA] El tablero ya está 100% sincronizado con los últimos balances y rectificaciones de la SSN.")


if __name__ == "__main__":
    main()

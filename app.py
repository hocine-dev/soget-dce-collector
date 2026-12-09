"""Recherche de consultations et collecte de leurs documents."""
import hashlib
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from archive_extractor import document_write_lock, extract_archives
from catalogue import register_catalogue
from dossier_analysis import analyse_pending, document_files, document_folder, dossier_folders, load_analyses

ROOT = Path(os.environ.get("DCE_DATA_DIR", "./data")).resolve()
ROOT.mkdir(parents=True, exist_ok=True)
DB = ROOT / "collector.sqlite3"
API = "https://boamp-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/boamp/records"
EXTENSIONS = {".pdf", ".zip", ".doc", ".docx", ".xls", ".xlsx", ".odt", ".ods", ".rtf", ".jpg", ".jpeg", ".png"}
app = FastAPI(title="Dossiers d’appels d’offres", version="0.1.0")


def connection():
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def init():
    with connection() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS tenders (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, source TEXT NOT NULL,
            notice_url TEXT, dce_url TEXT, status TEXT NOT NULL DEFAULT 'a_verifier',
            instruction TEXT, files_count INTEGER DEFAULT 0, updated TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS files (
            tender_id TEXT NOT NULL, name TEXT NOT NULL, sha256 TEXT NOT NULL,
            origin TEXT NOT NULL, PRIMARY KEY (tender_id,name))""")
init()


def now():
    return datetime.now(timezone.utc).isoformat()


def slug(value):
    value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", value)[:90].strip("._") or "document"


def is_public_https(url):
    """Reject non-HTTPS/private IP endpoints, including DNS resolving to private networks."""
    try:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return False
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
        return bool(addresses) and all(ipaddress.ip_address(a[4][0]).is_global for a in addresses)
    except (ValueError, OSError):
        return False


def extract_urls(obj):
    raw = json.dumps(obj, ensure_ascii=False)
    raw = html.unescape(raw).replace("\\/", "/")
    urls = re.findall(r'https?://[^\s<>"\\]+', raw)
    result = []
    for u in urls:
        clean = u.rstrip("'),.;]}")
        if clean not in result:
            result.append(clean)
    return result


def valid_consultation_link(url):
    if not isinstance(url, str):
        return False
    try:
        u = urlparse(html.unescape(url).strip())
        host = (u.hostname or "").lower()
        if u.scheme != "https" or not host or u.username or u.password:
            return False
        path = unquote(u.path).lower().rstrip("/")
        params = {k.lower(): v.strip() for k, v in parse_qsl(u.query, keep_blank_values=True)}

        if Path(path).suffix.lower() in EXTENSIONS:
            return True

        if host in {"marchespublics.gouv.fr", "www.marchespublics.gouv.fr",
                    "marches-publics.gouv.fr", "www.marches-publics.gouv.fr"}:
            if re.fullmatch(r"/entreprise/consultation/[0-9]+", path):
                return True
            return (
                params.get("page", "").lower() in {
                    "entreprise.entreprisedetailsconsultation",
                    "entreprise.entreprisedemandetelechargementdce"
                }
                and bool(params.get("id"))
            )

        if host == "achatpublic.com" or host.endswith(".achatpublic.com"):
            return (
                ("ent_detail.do" in path or "fichecsl.action" in path)
                and bool(params.get("pcslid"))
            )

        if any(s in path for s in
               ("search", "recherche", "connexion", "login", "advancedsearch")):
            return False

        return (
            bool(re.search(r"/(?:consultation|consultations|dce)/[^/]+", path))
            or any(params.get(k) for k in
                   ("idconsultation", "refconsultation", "pcslid", "consultationid"))
        )
    except (ValueError, TypeError):
        return False

def _dce_field_urls(node):
    if isinstance(node, str):
        try:
            node = json.loads(node)
        except (ValueError, TypeError):
            return

    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).lower() == "urldocconsul" and isinstance(value, str):
                yield html.unescape(value).strip()
            else:
                yield from _dce_field_urls(value)

    elif isinstance(node, list):
        for value in node:
            yield from _dce_field_urls(value)

def clean_invalid_links():
    with connection() as db:
        rows = db.execute(
            "SELECT id, dce_url FROM tenders "
            "WHERE dce_url IS NOT NULL AND dce_url != ''"
        ).fetchall()

        for row in rows:
            if not valid_consultation_link(row["dce_url"]):
                db.execute(
                    "UPDATE tenders SET dce_url='', instruction=?, updated=? "
                    "WHERE id=?",
                    (
                        "Lien DCE invalide. Relancer la recherche BOAMP "
                        "ou ouvrir l'avis officiel.",
                        now(),
                        row["id"]
                    )
                )

def pick_id(rec):
    for key in ("idweb", "id", "identifiant", "numero", "idavis"):
        value = rec.get(key)
        if value:
            return slug(value)
    return hashlib.sha256(json.dumps(rec, sort_keys=True, default=str).encode()).hexdigest()[:20]


def pick_title(rec):
    for key in ("objet", "objetmarche", "nom", "titre", "intitule", "description"):
        value = rec.get(key)
        if isinstance(value, str) and value.strip():
            return BeautifulSoup(value, "html.parser").get_text(" ", strip=True)[:240]
    return "Avis BOAMP " + pick_id(rec)


def pick_notice_url(rec):
    for key in ("url_avis", "url"):
        value = rec.get(key)
        if isinstance(value, str) and value.strip():
            candidate = urljoin("https://www.boamp.fr", value.strip())
            if (urlparse(candidate).hostname or "").lower() in {
                "boamp.fr", "www.boamp.fr"
            }:
                return candidate

    if rec.get("idweb"):
        return "https://www.boamp.fr/pages/avis/?q=idweb:" + quote(
            str(rec["idweb"]), safe="-"
        )

    return "https://www.boamp.fr/"



def candidate_dce_urls(rec):
    links = []
    explicit = _dce_field_urls(rec.get("donnees", rec.get("DONNEES")))

    for url in list(explicit) + extract_urls(rec):
        if valid_consultation_link(url) and url not in links:
            links.append(url)

    return links



def upsert_notice(rec):
    ident = pick_id(rec)
    title = pick_title(rec)
    links = candidate_dce_urls(rec)
    dce_url = links[0] if links else ""
    with connection() as db:
        db.execute("""INSERT INTO tenders (id,title,source,notice_url,dce_url,status,instruction,updated)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            title=excluded.title, notice_url=excluded.notice_url,
            dce_url=CASE WHEN excluded.dce_url!='' THEN excluded.dce_url ELSE tenders.dce_url END,
            updated=excluded.updated""",
            (ident, title, "BOAMP (DILA)", pick_notice_url(rec), dce_url,
             "a_verifier", "Ouvrir la consultation et télécharger son DCE si disponible.", now()))
    return ident


def request_json(url, params):
    with httpx.Client(timeout=25.0, follow_redirects=False, headers={"User-Agent": "DCE-Collector/0.1"}) as client:
        r = client.get(url, params=params)
        r.raise_for_status()
        return r.json()


class SearchRequest(BaseModel):
    keywords: str = "logistique, transport de marchandises, manutention, entreposage, fret, portuaire"
    max_notices: int = 150


@app.post("/api/search")
def search(body: SearchRequest):
    terms = [v.strip() for v in body.keywords.split(",") if v.strip()]
    if not terms:
        raise HTTPException(400, "Au moins un mot-clé est nécessaire")
    max_notices = min(max(body.max_notices, 1), 500)
    found = set()
    errors = []
    # OpenDataSoft Explore v2.1 search() text predicate, 100 results per request.
    for term in terms:
        if len(found) >= max_notices:
            break
        where = "search('" + term.replace("'", "''") + "')"
        offset = 0
        for _ in range(3):
            if len(found) >= max_notices:
                break
            try:
                payload = request_json(API, {"where": where, "limit": min(100, max_notices - len(found)), "offset": offset})
                results = payload.get("results", [])
                if not results:
                    break
                for rec in results:
                    found.add(upsert_notice(rec))
                offset += len(results)
                if len(results) < 100:
                    break
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                errors.append(f"{term}: {exc}")
                break
        time.sleep(0.2)
    return {"unique_notices": len(found), "errors": errors, "warning": "Annonces seulement : aucun DCE n'est validé sans fichiers réels."}


def set_status(ident, status, instruction):
    with connection() as db:
        db.execute("UPDATE tenders SET status=?,instruction=?,updated=? WHERE id=?",
                   (status, instruction, now(), ident))


@contextmanager
def staged_document(ident):
    folder = ROOT / "documents" / slug(ident)
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder, prefix=".incoming-") as temporary:
        yield Path(temporary) / "piece"


def store_file(ident, original_name, source, origin):
    if source.stat().st_size == 0:
        raise ValueError("Fichier vide")
    filename = slug(Path(original_name).name)
    if Path(filename).suffix.lower() not in EXTENSIONS:
        raise ValueError("Format non autorisé")
    folder = ROOT / "documents" / slug(ident)
    with source.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    with document_write_lock(ROOT):
        folder.mkdir(parents=True, exist_ok=True)
        existing = folder / filename
        if existing.exists():
            with existing.open("rb") as file:
                existing_digest = hashlib.file_digest(file, "sha256").hexdigest()
            if existing_digest != digest:
                filename = f"{Path(filename).stem}_{digest[:8]}{Path(filename).suffix}"
        source.replace(folder / filename)
        with connection() as db:
            db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?)", (ident, filename, digest, origin))
            count = db.execute("SELECT COUNT(*) FROM files WHERE tender_id=?", (ident,)).fetchone()[0]
            db.execute("UPDATE tenders SET files_count=?, status=?, instruction=?, updated=? WHERE id=?",
                       (count, "fichiers_recuperes", "Fichiers présents ; vérifier la complétude du DCE.", now(), ident))
    return filename


@app.post("/api/download/{ident}")
def download(ident: str):
    with connection() as db:
        row = db.execute("SELECT * FROM tenders WHERE id=?", (ident,)).fetchone()
    if not row:
        raise HTTPException(404, "Consultation introuvable")
    url = row["dce_url"]
    if not url:
        set_status(ident, "manuel", "Aucun lien DCE trouvé : ouvrir l'avis BOAMP et rechercher la rubrique DCE / Documents de consultation.")
        return {"status": "manuel", "reason": "Aucun lien DCE", "notice_url": row["notice_url"]}
    ext = Path(unquote(urlparse(url).path)).suffix.lower()
    if ext not in EXTENSIONS:
        set_status(ident, "manuel", "Le lien mène à une page de consultation. Ouvrir cette page, accéder aux documents, télécharger le ZIP/DCE et l'importer ici.")
        return {"status": "manuel", "reason": "Page de consultation (non fichier direct)", "url": url}
    if not is_public_https(url):
        set_status(ident, "manuel", "Lien non vérifiable ou URL HTTPS publique indisponible. Télécharger depuis le navigateur.")
        return {"status": "manuel", "url": url}
    try:
        # Do not follow redirects: no requests to unexpected/private hosts.
        with staged_document(ident) as temporary:
            with httpx.Client(timeout=40.0, follow_redirects=False, headers={"User-Agent": "DCE-Collector/0.1"}) as client:
                with client.stream("GET", url) as response, temporary.open("wb") as file:
                    response.raise_for_status()
                    if response.status_code != 200:
                        raise ValueError(f"Redirection/statut inattendu : {response.status_code}")
                    for chunk in response.iter_bytes(chunk_size=64 * 1024):
                        file.write(chunk)

            with temporary.open("rb") as file:
                for block in iter(lambda: file.read(8192), b""):
                    if prefix := block.lstrip():
                        prefix = (prefix + file.read(14)).lower()
                        if prefix.startswith((b"<!doctype html", b"<html")):
                            raise ValueError("Page HTML reçue au lieu d'un document")
                        break
            filename = store_file(ident, Path(urlparse(url).path).name, temporary, url)
        return {"status": "fichiers_recuperes", "filename": filename, "note": "Vérifier la complétude du DCE."}
    except (httpx.HTTPError, ValueError, OSError) as exc:
        set_status(ident, "manuel", f"Téléchargement automatique impossible ({str(exc)[:180]}). Ouvrir la consultation, télécharger les documents et les importer.")
        return {"status": "manuel", "error": str(exc), "url": url}


@app.post("/api/upload/{ident}")
def upload(ident: str, file: UploadFile = File(...)):
    with connection() as db:
        if not db.execute("SELECT 1 FROM tenders WHERE id=?", (ident,)).fetchone():
            raise HTTPException(404, "Consultation introuvable")
    try:
        with staged_document(ident) as temporary:
            with temporary.open("wb") as target:
                shutil.copyfileobj(file.file, target)
            filename = store_file(ident, file.filename or "unknown", temporary, "import_manuel")
        return {"filename": filename, "status": "fichiers_recuperes"}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/tenders")
def tenders():
    with connection() as db:
        rows = [dict(x) for x in db.execute("SELECT * FROM tenders ORDER BY updated DESC LIMIT 1000")]
    return {"items": rows, "total": len(rows), "with_files": sum(x["files_count"] > 0 for x in rows),
            "verified_complete": sum(x["status"] == "complet" for x in rows)}


@app.get("/api/tenders/saved")
def saved_tenders():
    with connection() as db:
        titles = {slug(row["id"]): row["title"] for row in db.execute("SELECT id, title FROM tenders")}
    analyses = load_analyses(ROOT)
    items = []
    for folder in dossier_folders(ROOT):
        if next(document_files(folder), None) is None:
            continue
        analysis = analyses.get(folder.relative_to(ROOT).as_posix(), {})
        title = analysis.get("title") or titles.get(folder.name, folder.name)
        items.append({"title": title, "folder": folder.name})
    return {"items": items, "titles": [item["title"] for item in items]}


@app.post("/api/tenders/saved/refresh")
def refresh_saved_tenders(request: Request):
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/json":
        raise HTTPException(415, "Utilisez le bouton Actualiser.")

    def update_index(archive: Path, extracted: dict[Path, str]):
        parts = archive.relative_to(ROOT).parts
        if len(parts) < 3 or parts[0] != "documents" or parts[1] not in tenders_by_folder:
            return
        ident = tenders_by_folder[parts[1]]
        folder = ROOT / "documents" / parts[1]
        archive_name = archive.relative_to(folder).as_posix()
        with connection() as db:
            record = db.execute(
                "SELECT origin FROM files WHERE tender_id=? AND name=?", (ident, archive_name)
            ).fetchone()
            origin = record["origin"] if record else archive.relative_to(ROOT).as_posix()
            db.executemany(
                """INSERT INTO files (tender_id, name, sha256, origin) VALUES (?, ?, ?, ?)
                   ON CONFLICT (tender_id, name) DO UPDATE SET sha256=excluded.sha256""",
                [(ident, file.relative_to(folder).as_posix(), digest, origin) for file, digest in extracted.items()],
            )
            db.execute("DELETE FROM files WHERE tender_id=? AND name=?", (ident, archive_name))
            db.execute(
                "UPDATE tenders SET files_count=(SELECT COUNT(*) FROM files WHERE tender_id=?) WHERE id=?",
                (ident, ident),
            )

    with document_write_lock(ROOT, ".analyses.lock"):
        with document_write_lock(ROOT):
            with connection() as db:
                tenders = db.execute("SELECT id, title FROM tenders").fetchall()
            tenders_by_folder = {slug(row["id"]): row["id"] for row in tenders}
            archives = extract_archives(ROOT, update_index)
        titles = {slug(row["id"]): row["title"] for row in tenders}
        return {**archives, **analyse_pending(ROOT, titles)}


@app.post("/api/tenders/saved/{folder_name}/open")
def open_saved_folder(folder_name: str, request: Request):
    local_hosts = {"localhost", "127.0.0.1", "::1"}
    if request.url.hostname not in local_hosts or request.client is None or request.client.host not in local_hosts:
        raise HTTPException(403, "Ouvrez l’application depuis cette machine.")
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/json":
        raise HTTPException(415, "Utilisez le bouton Ouvrir le dossier.")

    folder = document_folder(ROOT, folder_name)
    if folder is None:
        raise HTTPException(404, "Dossier introuvable")
    try:
        opener = subprocess.Popen(
            ["xdg-open", str(folder)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        raise HTTPException(503, "Impossible de lancer le gestionnaire de fichiers Linux.") from error
    try:
        status = opener.wait(timeout=1)
    except subprocess.TimeoutExpired:
        # Some desktop environments keep the opener alive until the window closes.
        Thread(target=opener.wait, daemon=True).start()
    else:
        if status != 0:
            raise HTTPException(503, "Le gestionnaire de fichiers Linux n’a pas ouvert le dossier.")
    return {"opened": True}


@app.get("/api/files/{ident}")
def files(ident: str):
    with connection() as db:
        return {"items": [dict(x) for x in db.execute("SELECT * FROM files WHERE tender_id=?", (ident,))]}


@app.post("/api/complete/{ident}")
def mark_complete(ident: str):
    with connection() as db:
        row = db.execute("SELECT files_count FROM tenders WHERE id=?", (ident,)).fetchone()
    if not row or row["files_count"] < 1:
        raise HTTPException(400, "Au moins un fichier doit être présent")
    set_status(ident, "complet", "Complétude validée manuellement par un opérateur (pas de vérification automatique).")
    return {"status": "complet"}


@app.get("/", response_class=HTMLResponse)
def homepage():
    return (Path(__file__).parent / "index.html").read_text(encoding="utf-8")

clean_invalid_links()
register_catalogue(app, connection, now, store_file, ROOT)

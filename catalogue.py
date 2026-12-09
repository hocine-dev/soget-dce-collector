import logging
import os
import re
import shutil
import threading
import unicodedata

from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse, parse_qs
from zipfile import ZipFile, BadZipFile

import httpx
from bs4 import BeautifulSoup
from fastapi import HTTPException
from pydantic import BaseModel
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

HOSTS = {
    "marches-publics.gouv.fr",
    "www.marches-publics.gouv.fr"
}

BASE = "https://www.marches-publics.gouv.fr"
DETAIL = BASE + "/app.php/entreprise/consultation/"
FORM = (
    BASE + "/index.php?"
    "page=Entreprise.EntrepriseDemandeTelechargementDce"
)

KEYWORDS = (
    "logistique", "transport", "stockage", "manutention",
    "entreposage", "fret", "portuaire", "conteneur",
    "livraison", "distribution"
)

download_lock = threading.Lock()
logger = logging.getLogger(__name__)


def normalize(value):
    value = unicodedata.normalize("NFKD", str(value).casefold())
    return "".join(
        c for c in value
        if not unicodedata.combining(c)
    )


def parse_place_url(url):
    try:
        p = urlparse(url or "")

        if (
            p.scheme != "https"
            or p.hostname not in HOSTS
            or p.username
            or p.password
        ):
            return None

        params = parse_qs(p.query)
        org = (
            params.get("orgAcronyme")
            or params.get("orgacronyme")
            or [""]
        )[0]

        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,25}", org):
            return None

        match = re.fullmatch(
            r"/app\.php/entreprise/consultation/(\d{4,12})/?",
            p.path
        )

        if match:
            return match.group(1), org

        page_name = params.get("page", [""])[0].lower()

        if (
            p.path in ("/", "/index.php")
            and page_name in (
                "entreprise.entreprisedemandetelechargementdce",
                "entreprise.entreprisedetailsconsultation"
            )
        ):
            ident = params.get("id", [""])[0]

            if re.fullmatch(r"\d{4,12}", ident):
                return ident, org

    except (ValueError, TypeError):
        pass

    return None


def verify_place_page(ident, org):
    url = f"{DETAIL}{ident}?orgAcronyme={org}"

    try:
        with httpx.Client(
            timeout=12,
            follow_redirects=False
        ) as client:
            response = client.get(url)

        if response.status_code != 200:
            return False

        if "html" not in response.headers.get(
            "content-type", ""
        ).lower():
            return False

        soup = BeautifulSoup(response.text, "html.parser")
        text = normalize(soup.get_text(" ", strip=True))
        html = response.text.lower()

        return (
            "dossier de consultation" in text
            and (
                "entreprisedemandetelechargementdce" in html
                or "dossier de consultation -" in text
            )
        )

    except (httpx.HTTPError, ValueError):
        return False


def check_zip(path):
    if path.stat().st_size == 0:
        raise ValueError("Archive téléchargée vide")

    try:
        with ZipFile(path) as archive:
            files = [
                info for info in archive.infolist()
                if not info.is_dir()
            ]

            if not files:
                raise ValueError("Archive ZIP sans fichiers")

            if archive.testzip() is not None:
                raise ValueError("ZIP corrompu")

            return len(files)

    except BadZipFile as exc:
        raise ValueError("Fichier non ZIP") from exc


def find_download_button(page):
    controls = page.locator(
        'a, button, input[type="submit"], '
        'input[type="button"], [role="button"]'
    )

    candidates = []

    for i in range(min(controls.count(), 300)):
        control = controls.nth(i)

        if not control.is_visible() or not control.is_enabled():
            continue

        label = " ".join(
            [control.inner_text(timeout=1000)] +
            [
                control.get_attribute(attr) or ""
                for attr in ("value", "title", "aria-label")
            ]
        )

        text = normalize(label)

        if "telecharg" not in text:
            continue

        score = 1

        if "dossier de consultation" in text or "dce" in text:
            score += 12

        if any(x in text for x in (
            "pieces selectionnees", "reglement", "avis"
        )):
            score -= 15

        candidates.append((score, control))

    candidates.sort(key=lambda x: x[0], reverse=True)

    if not candidates or candidates[0][0] < 10:
        raise ValueError("Bouton DCE introuvable")

    if (
        len(candidates) > 1
        and candidates[0][0] == candidates[1][0]
    ):
        raise ValueError("Plusieurs boutons DCE ambigus")

    return candidates[0][1]


def download_place(ident, org, destination):
    url = f"{FORM}&id={ident}&orgAcronyme={org}"

    with sync_playwright() as pw:
        chrome = next(
            (
                shutil.which(name)
                for name in (
                    "google-chrome",
                    "chromium",
                    "chromium-browser"
                )
                if shutil.which(name)
            ),
            None
        )

        options = {
            "headless": os.environ.get(
                "PLACE_HEADLESS", "0"
            ) == "1"
        }

        if chrome:
            options["executable_path"] = chrome

        browser = pw.chromium.launch(**options)

        try:
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()

            response = page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=45000
            )

            if not response or response.status != 200:
                raise ValueError("Formulaire inaccessible")

            page.locator(
                'input[id$="_choixAnonyme"]'
            ).check(timeout=15000)

            checkbox = page.locator(
                'input[id$="_accepterConditions"]'
            )

            try:
                checkbox.check(timeout=5000)
            except PWTimeout:
                if not checkbox.is_enabled():
                    raise ValueError("Case CGU désactivée")

                checkbox.dispatch_event("click")

            if not checkbox.is_checked():
                raise ValueError("Conditions non acceptées")

            page.locator(
                'input[id$="_validateButton"]'
            ).click(timeout=15000)

            for _ in range(10):
                try:
                    button = find_download_button(page)
                    break
                except ValueError:
                    page.wait_for_timeout(750)
            else:
                raise ValueError("Bouton final introuvable")

            with page.expect_download(timeout=90000) as info:
                button.click(timeout=20000)

            download = info.value

            if download.failure():
                raise ValueError(download.failure())

            download.save_as(str(destination))

            return url

        finally:
            browser.close()


class SearchParams(BaseModel):
    keywords: str = (
        "logistique, transport, stockage, "
        "manutention, portuaire"
    )
    max_notices: int = 150


def register_catalogue(app, connection, now, store_file, root):
    with connection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_place (
                place_id TEXT PRIMARY KEY,
                org TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                notice_url TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'disponible',
                last_error TEXT DEFAULT '',
                updated TEXT NOT NULL
            )
        """)


    @app.post("/api/catalogue/chercher")
    def chercher(req: SearchParams):
        from place_search import discover

        terms = [
            x.strip()
            for x in req.keywords.split(",")
            if x.strip()
        ]

        if not terms:
            raise HTTPException(400, "Mot-cle obligatoire")

        limit = min(80, max(1, req.max_notices))
        with connection() as db:
            downloaded = {
                row["place_id"]
                for row in db.execute("""
                    SELECT place_id FROM catalogue_place WHERE status='telecharge'
                    UNION
                    SELECT substr(id, 7) FROM tenders
                    WHERE id GLOB 'PLACE-*' AND files_count>0
                """)
            }
            records = [
                dict(x)
                for x in db.execute(
                    "SELECT * FROM tenders "
                    "WHERE files_count=0 "
                    "ORDER BY updated DESC LIMIT 1000"
                )
            ]

        candidates, diagnostic = discover(terms, limit=limit, excluded_ids=downloaded)
        seen_ids = downloaded | {ident for ident, _ in candidates}
        for row in records:
            if len(candidates) >= limit:
                break
            if not any(
                word in normalize(row["title"])
                for word in KEYWORDS
            ):
                continue

            for url in (row["dce_url"], row["notice_url"]):
                ref = parse_place_url(url)

                if ref:
                    ident, org = ref
                    if ident not in seen_ids:
                        seen_ids.add(ident)
                        candidates[(ident, org)] = row["title"]
                    break

        verified = []

        with ThreadPoolExecutor(max_workers=5) as pool:
            jobs = {
                pool.submit(verify_place_page, ident, org):
                    (ident, org, title)
                for (ident, org), title in candidates.items()
            }

            for future in as_completed(jobs):
                ident, org, title = jobs[future]

                try:
                    if future.result():
                        verified.append((ident, org, title))
                except Exception:
                    pass

        added = 0

        with connection() as db:
            for ident, org, title in verified:
                existing = db.execute(
                    "SELECT status FROM catalogue_place "
                    "WHERE place_id=?",
                    (ident,)
                ).fetchone()

                if existing and existing["status"] == "telecharge":
                    continue

                saved = db.execute(
                    "SELECT 1 FROM tenders "
                    "WHERE id=? AND files_count>0",
                    ("PLACE-" + ident,)
                ).fetchone()

                if saved:
                    continue

                url = f"{DETAIL}{ident}?orgAcronyme={org}"

                db.execute("""
                    INSERT INTO catalogue_place
                    (place_id,org,title,url,notice_url,status,updated)
                    VALUES (?,?,?,?,?,'disponible',?)
                    ON CONFLICT(place_id) DO UPDATE SET
                    org=excluded.org,
                    title=excluded.title,
                    url=excluded.url,
                    notice_url=excluded.notice_url,
                    updated=excluded.updated
                """, (
                    ident, org, title, url, url, now()
                ))

                added += 1

        return {
            "boamp": 0,
            "verifies": added,
            "examines": len(candidates),
            "erreurs": [],
            "diagnostic": " | ".join(diagnostic)
        }

    @app.get("/api/catalogue/propositions")
    def propositions(page: int = 1):
        page = max(1, page)

        condition = """
            p.status != 'telecharge'
            AND NOT EXISTS (
                SELECT 1 FROM tenders t
                WHERE t.id = ('PLACE-' || p.place_id)
                AND t.files_count > 0
            )
        """

        with connection() as db:
            total = db.execute(
                f"SELECT COUNT(*) FROM catalogue_place p "
                f"WHERE {condition}"
            ).fetchone()[0]

            records = [
                dict(x)
                for x in db.execute(
                    f"""
                    SELECT p.* FROM catalogue_place p
                    WHERE {condition}
                    ORDER BY p.updated DESC, p.place_id DESC
                    LIMIT 5 OFFSET ?
                    """,
                    ((page - 1) * 5,)
                )
            ]

        return {
            "items": records,
            "total": total,
            "page": page,
            "pages": max(1, (total + 4) // 5),
            "per_page": 5
        }

    @app.post("/api/catalogue/telecharger/{place_id}")
    def telecharger(place_id: str):
        if not re.fullmatch(r"\d{4,12}", place_id):
            raise HTTPException(400, "Identifiant incorrect")

        with download_lock:
            with connection() as db:
                row = db.execute(
                    "SELECT * FROM catalogue_place "
                    "WHERE place_id=?",
                    (place_id,)
                ).fetchone()

                if not row:
                    raise HTTPException(404, "DCE introuvable")

                already = db.execute(
                    "SELECT 1 FROM tenders "
                    "WHERE id=? AND files_count>0",
                    ("PLACE-" + place_id,)
                ).fetchone()

                if row["status"] == "telecharge" or already:
                    return {
                        "status": "telecharge",
                        "already": True
                    }

            ident = "PLACE-" + place_id
            folder = root / "documents" / ident
            temp = folder / f".incoming-{place_id}.zip"
            step = "Préparation du dossier local"

            try:
                folder.mkdir(parents=True, exist_ok=True)
                step = "Récupération du dossier sur PLACE"
                origin = download_place(
                    place_id, row["org"], temp
                )

                step = "Vérification de l’archive téléchargée"
                count = check_zip(temp)

                step = "Enregistrement du dossier"
                with connection() as db:
                    db.execute("""
                        INSERT INTO tenders
                        (id,title,source,notice_url,dce_url,
                         status,instruction,updated)
                        VALUES (
                            ?,?,?,?,?,
                            'a_verifier',
                            'DCE en cours de sauvegarde',?
                        )
                        ON CONFLICT(id) DO NOTHING
                    """, (
                        ident, row["title"], "PLACE",
                        row["url"], origin, now()
                    ))

                filename = store_file(
                    ident,
                    f"DCE-{place_id}.zip",
                    temp,
                    origin
                )

                with connection() as db:
                    db.execute("""
                        UPDATE catalogue_place
                        SET status='telecharge',
                            last_error='',
                            updated=?
                        WHERE place_id=?
                    """, (now(), place_id))

                return {
                    "status": "telecharge",
                    "fichier": filename,
                    "pieces": count,
                    "chemin": str(folder / filename)
                }

            except Exception as exc:
                error = (str(exc).strip() or type(exc).__name__)[:1200]

                with connection() as db:
                    db.execute("""
                        UPDATE catalogue_place
                        SET status='erreur',
                            last_error=?,
                            updated=?
                        WHERE place_id=?
                    """, (error, now(), place_id))

                return {
                    "status": "erreur",
                    "etape": step,
                    "message": error,
                    "instruction": (
                        "Ouvrir la consultation officielle "
                        "et télécharger le DCE manuellement."
                    ),
                    "url": row["url"]
                }

            finally:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Impossible de supprimer le ZIP temporaire %s", temp, exc_info=True)

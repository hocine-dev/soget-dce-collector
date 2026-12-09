import html
import re
from collections import deque
from contextlib import ExitStack
from itertools import count
from urllib.parse import unquote

import httpx
from bs4 import BeautifulSoup

BASE = "https://www.marches-publics.gouv.fr"
NEXT_PAGE_LINK = '[id$="_resultSearch_PagerTop"] a:has([title="Aller à la page suivante"])'

ID_RE = re.compile(
    r"(?:/app\.php/entreprise/consultation/|[?&]id=)"
    r"(\d{4,12})", re.I
)

ORG_RE = re.compile(
    r"orgAcronyme=([a-zA-Z0-9_-]{1,25})", re.I
)

LINK_RE = re.compile(
    r"(?:https?://(?:www\.)?marches-publics\.gouv\.fr)?"
    r"(?:/(?:app\.php/entreprise/consultation/|index\.php\?)"
    r"|index\.php\?)"
    r"""[^\s'"<>]{0,450}""",
    re.I
)


def parse_list(markup):
    soup = BeautifulSoup(markup, "html.parser")
    found = {}

    for node in soup.select(
        "tr, article, .consultation, .resultat, .result"
    ):
        raw = html.unescape(str(node)).replace(r"\/", "/")
        ids = set(ID_RE.findall(raw))
        orgs = set(ORG_RE.findall(raw))

        if len(ids) != 1 or len(orgs) != 1:
            continue

        ident = next(iter(ids))
        org = next(iter(orgs))

        cells = [
            x.get_text(" ", strip=True)
            for x in node.select("td")
        ]

        title = max(
            (x for x in cells if len(x) > 24),
            key=len,
            default=""
        )

        if not title:
            title = node.get_text(" ", strip=True)

        if title:
            found[(ident, org)] = re.sub(
                r"\s+", " ", title
            )[:230]

    raw = html.unescape(markup).replace(r"\/", "/")

    for match in LINK_RE.finditer(raw):
        value = unquote(match.group(0))
        ids = ID_RE.findall(value)
        orgs = ORG_RE.findall(value)

        if len(set(ids)) == 1 and len(set(orgs)) == 1:
            key = (ids[0], orgs[0])
            found.setdefault(
                key, "Consultation PLACE " + ids[0]
            )

    return found


def _form_data(form):
    data = {}
    for field in form.select("input[name], select[name], textarea[name]"):
        kind = field.get("type", "").lower()
        if field.has_attr("disabled") or kind in {"submit", "button", "reset", "image", "file"}:
            continue
        if kind in {"checkbox", "radio"} and not field.has_attr("checked"):
            continue
        if field.name == "select":
            selected = field.select("option[selected]")
            if not selected and not field.has_attr("multiple"):
                selected = field.select("option:not([disabled])")[:1]
            values = [option.get("value", option.get_text()) for option in selected]
        elif field.name == "textarea":
            values = [field.get_text()]
        else:
            values = [field.get("value", "on" if kind in {"checkbox", "radio"} else "")]
        data.setdefault(field["name"], []).extend(values)
    return data


def _next_page_request(response):
    link = BeautifulSoup(response.text, "html.parser").select_one(NEXT_PAGE_LINK)
    if link is None or not link.get("id"):
        return None
    form = link.find_parent("form")
    target = re.search(
        r"""['"]ID['"]\s*:\s*['"]"""
        + re.escape(link["id"])
        + r"""['"]\s*,\s*['"]EventTarget['"]\s*:\s*['"]([^'"]+)['"]""",
        response.text,
    )
    if form is None or target is None:
        return None
    url = response.url.join(form.get("action") or str(response.url))
    if url.scheme != "https" or url.netloc != httpx.URL(BASE).netloc or url.userinfo:
        return None

    data = _form_data(form)
    data["PRADO_POSTBACK_TARGET"] = [target.group(1)]
    return url, data


def _pages(client, term):
    response = client.get(
        BASE + "/index.php",
        params={
            "page": "Entreprise.EntrepriseAdvancedSearch",
            "AllCons": "",
            "keyWord": term,
        },
    )
    seen_pages = set()
    for number in count(1):
        response.raise_for_status()
        entries = parse_list(response.text)
        signature = frozenset(entries)
        if signature in seen_pages:
            return
        seen_pages.add(signature)
        yield number, response.status_code, entries

        request = _next_page_request(response)
        if request is None:
            return
        url, data = request
        response = client.post(url, data=data, follow_redirects=False)


def discover(terms, limit=80, *, excluded_ids=()):
    found = {}
    diagnostics = []
    seen_ids = set(excluded_ids)

    # Each search has its own form state. Read the first page of each term
    # before requesting further pages, as the original search did.
    with ExitStack() as sessions:
        pending = deque()
        for term in terms[:6]:
            client = sessions.enter_context(httpx.Client(
                timeout=22,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 (DCE-Collector)"},
            ))
            pending.append((term, _pages(client, term)))

        while pending and len(found) < limit:
            term, pages = pending.popleft()
            try:
                page, status, entries = next(pages)
            except StopIteration:
                continue
            except httpx.HTTPError as error:
                diagnostics.append(
                    f"{term}: {type(error).__name__}: "
                    f"{str(error)[:110]}"
                )
                continue

            diagnostics.append(f"{term}: HTTP {status}, page {page}, {len(entries)} ID PLACE")
            for (ident, org), title in entries.items():
                if ident in seen_ids:
                    continue
                seen_ids.add(ident)
                found[(ident, org)] = title
                if len(found) >= limit:
                    break
            pending.append((term, pages))

    return found, diagnostics

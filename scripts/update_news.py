"""Met à jour data/articles.json à partir de flux RSS.

Usage : python scripts/update_news.py
Pour ajouter une source, complétez FEEDS. Le fichier n'est réécrit que s'il y a du nouveau.
"""
from __future__ import annotations

import html
import json
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
from calendar import timegm
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser

OUTPUT = Path(__file__).resolve().parent.parent / "data" / "articles.json"
PER_FEED = 10  # derniers articles lus dans chaque flux
MAX_ARTICLES = 60  # au-delà, les plus anciens sont retirés
SUMMARY_LENGTH = 180  # sur les cartes
TEXT_LENGTH = 1500  # sur la page de l'article : l'essentiel seulement, le reste se lit chez son auteur
TIMEOUT = 20
MAX_BYTES = 5_000_000
USER_AGENT = "eFootArenaNews/1.0 (lecteur RSS)"
# Service gratuit, sans compte : environ 5 000 caractères par jour. Le reste attend le passage suivant.
TRANSLATOR = "https://api.mymemory.translated.net/get"
TRANSLATION_BUDGET = 4500  # caractères par passage
TRANSLATION_BYTES = 450  # taille maximale d'une demande

# Les sites généralistes ne sont gardés que si le titre parle de football.
FOOTBALL = re.compile(r"e-?football|ea sports fc|football|\bufl\b", re.I)
ESPORT = re.compile(r"championship|e-?sports?\b|tournament|tournoi|\bfinals?\b|\bfinales?\b|\bvs\.?\s", re.I)

# « langue » est celle des articles ; « filtre » s'applique au titre.
FEEDS = [
    # Chaîne mondiale de Konami. Attention : « @eFootball » est un homonyme sans rapport.
    {"source": "eFootball sur YouTube", "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCQdSC4folRoUuPC3iiRkfFQ", "categorie": "Vidéos", "langue": "en"},
    {"source": "eFootball sur Steam", "url": "https://store.steampowered.com/feeds/news/app/1665460/", "categorie": "Actualités du jeu", "langue": "en"},
    {"source": "ActuGaming", "url": "https://www.actugaming.net/feed/", "categorie": "Jeux de foot", "langue": "fr", "filtre": FOOTBALL},
    {"source": "Jeuxvideo.com", "url": "https://www.jeuxvideo.com/rss/rss.xml", "categorie": "Jeux de foot", "langue": "fr", "filtre": FOOTBALL},
    {"source": "Gamekult", "url": "https://www.gamekult.com/feed.xml", "categorie": "Jeux de foot", "langue": "fr", "filtre": FOOTBALL},
]


def clean_text(value: str) -> str:
    """Texte simple : sans balises, adresses ni mots-dièse."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", value or ""))
    text = re.sub(r"https?://\S+|(?<!\w)#\w+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def shorten(text: str, length: int = SUMMARY_LENGTH) -> str:
    if len(text) <= length:
        return text
    return text[:length].rsplit(" ", 1)[0].rstrip(" ,;:.-") + "…"


def clean_link(link: str) -> str | None:
    """Adresse sans paramètres de suivi, ou None si ce n'est pas une adresse web."""
    parts = urlsplit((link or "").strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not k.lower().startswith("utm_")])
    return urlunsplit(("https", parts.netloc.lower(), parts.path, query, ""))


def title_key(title: str) -> str:
    plain = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    # Un titre sans lettre latine garde sa forme d'origine : sinon ils se ressembleraient tous
    return re.sub(r"[^a-z0-9]+", " ", plain).strip() or title


# Fin des descriptions de vidéos : liens et réseaux sociaux, toujours les mêmes
FOOTER = re.compile(r"^(【|for (all the latest|more (details|info))|website\s*:|follow us)", re.I)


def paragraphs(value: str) -> list[str]:
    """Premiers paragraphes d'un texte officiel, sans dépasser TEXT_LENGTH."""
    lines, result, total = [], [], 0
    for raw in re.sub(r"<br\s*/?>|</(p|li|div|h\d)>", "\n", value or "").split("\n"):
        line = clean_text(raw).replace("\\", "").lstrip("*・• ")
        if FOOTER.match(line):
            break
        if line:
            lines.append(line)
    title = ""
    for i, line in enumerate(lines):
        # Un intertitre (« Period ») est réuni à la ligne qu'il annonce
        if len(line) < 40 and not re.search(r"[.!?:…]$", line) and i + 1 < len(lines):
            title = title or line
            continue
        text, title = (f"{title} : {line}" if title else line), ""
        if total + len(text) > TEXT_LENGTH:
            if not result:
                result.append(shorten(text, TEXT_LENGTH))
            break
        result.append(text)
        total += len(text)
    return result


def find_image(entry, link: str) -> str | None:
    video = re.search(r"youtube\.com/(?:watch\?v=|shorts/)([\w-]{11})", link)
    if video:
        return f"https://i.ytimg.com/vi/{video[1]}/hqdefault.jpg"
    found = [m.get("url", "") for m in entry.get("media_content", []) if m.get("medium") == "image"]
    found += re.findall(r'<img[^>]+src="([^"]+)"', entry.get("summary", ""))
    return next((html.unescape(u) for u in found if u.startswith("https://")), None)


def to_article(entry, feed: dict, now: datetime) -> dict | None:
    title, link = clean_text(entry.get("title", "")), clean_link(entry.get("link", ""))
    if not title or not link:
        return None
    if feed.get("filtre") and not feed["filtre"].search(title):
        return None
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    date = min(datetime.fromtimestamp(timegm(parsed), timezone.utc), now) if parsed else now
    # WordPress termine l'extrait par « […] L'article … est apparu en premier sur … »
    summary = re.sub(r"\s*\[(?:…|\.\.\.)\].*$", "…", clean_text(entry.get("summary", "")))
    # Certains sites commencent leur résumé par leur nom et le titre
    summary = re.sub(rf"^(?:\S+ )?{re.escape(title)}\s*", "", summary)
    official = feed["categorie"] != "Jeux de foot"
    # Le flux des autres sites ne donne qu'un extrait, complété ensuite par page_description
    text = paragraphs(entry.get("summary", "")) if official else [summary] if summary else []
    return {
        "titre": shorten(title, 140),
        "resume": shorten(" ".join(text)),
        "texte": text,
        "image": find_image(entry, link),
        "lien": link,
        "date": date.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "categorie": "Esport" if official and ESPORT.search(title) else feed["categorie"],
        "source": feed["source"],
        "langue": feed["langue"],
    }


def read_feed(content: bytes, feed: dict, now: datetime) -> list[dict]:
    parsed = feedparser.parse(content)
    if not parsed.entries:
        raise ValueError("aucun article lisible")
    articles = [a for a in (to_article(e, feed, now) for e in parsed.entries) if a]
    return sorted(articles, key=lambda a: a["date"], reverse=True)[:PER_FEED]


def page_description(content: bytes) -> str:
    """Présentation écrite par l'auteur pour les partages, plus complète que l'extrait du flux."""
    page = content.decode("utf-8", "replace")
    for tag in re.findall(r"<meta\s[^>]*>", page):
        if re.search(r"""(?:property|name)=["'](?:og:)?description["']""", tag):
            value = re.search(r"""content=(["'])(.*?)\1""", tag, re.S)
            if value and clean_text(value[2]):
                return clean_text(value[2])
    return ""


def complete(articles: list[dict], known: set[str], reader=None) -> list[dict]:
    """Lit la page des nouveaux articles de presse. En cas d'échec, l'extrait du flux est gardé."""
    result = []
    for article in articles:
        if article["categorie"] == "Jeux de foot" and article["lien"] not in known:
            try:
                text = shorten(page_description((reader or download)(article["lien"])), 600)
                if len(text) > len(" ".join(article["texte"]).rstrip("…")):
                    article = {**article, "resume": shorten(text), "texte": [text]}
            except Exception as error:
                print(f"Page illisible ({error})", file=sys.stderr)
        result.append(article)
    return result


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        content = response.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise ValueError("flux trop volumineux")
    return content


def translate(text: str, source: str) -> str:
    """Traduit un court texte en français. Lève une erreur si le service ne répond pas correctement."""
    if not text:
        return ""
    query = urllib.parse.urlencode({"q": text, "langpair": f"{source}|fr", "mt": 1})
    answer = json.loads(download(f"{TRANSLATOR}?{query}"))
    result = clean_text((answer.get("responseData") or {}).get("translatedText") or "")
    if str(answer.get("responseStatus")) != "200" or answer.get("quotaFinished") or not result or "MYMEMORY WARNING" in result.upper():
        raise ValueError("traduction refusée ou limite du jour atteinte")
    # Mots du jeu que le service traduit mal
    if text.startswith("Epic:"):
        result = re.sub(r"^[^:]+:\s*", "Épique : ", result)
    if re.search(r"\bgoals?\b", text, re.I):
        result = re.sub(r"objectif", lambda m: "BUT" if m[0].isupper() else "but", result, flags=re.I)
    return result


def translate_long(text: str, source: str, translator=translate) -> str:
    """Le service refuse plus de 500 octets : on traduit par groupes de phrases."""
    parts = [""]
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        joined = f"{parts[-1]} {sentence}".strip()
        if len(joined.encode()) <= TRANSLATION_BYTES:
            parts[-1] = joined
        else:
            parts.append(shorten(sentence, TRANSLATION_BYTES // 2) if len(sentence.encode()) > TRANSLATION_BYTES else sentence)
    return " ".join(translator(p, source) for p in parts if p)


def to_french(articles: list[dict], translator=translate) -> list[dict]:
    """Traduit les articles étrangers. En cas de panne, ils restent tels quels et seront repris au prochain passage."""
    result, done, spent, stopped = [], 0, 0, False
    for article in articles:
        cost = len(article["titre"]) + sum(map(len, article.get("texte", [])))
        if article["langue"] != "fr" and not stopped and spent + cost <= TRANSLATION_BUDGET:
            try:
                spent += cost
                title = translator(article["titre"], article["langue"])
                text = [translate_long(p, article["langue"], translator) for p in article.get("texte", [])]
                article = {**article, "titre": shorten(title, 160), "resume": shorten(" ".join(text)), "texte": text, "langue": "fr", "titre_original": article["titre"]}
                done += 1
            except Exception as error:
                stopped = True
                print(f"Traduction interrompue ({error})", file=sys.stderr)
        result.append(article)
    print(f"{done} article(s) traduit(s)")
    return result


def merge(known: list[dict], found: list[dict]) -> list[dict]:
    """Ajoute les nouveaux articles. Un doublon a le même lien ou le même titre ; la version connue est gardée."""
    links, titles, result = set(), set(), []
    for article in [*known, *found]:
        key = title_key(article.get("titre_original") or article["titre"])
        if article["lien"] in links or key in titles:
            continue
        links.add(article["lien"])
        titles.add(key)
        result.append(article)
    return sorted(result, key=lambda a: a["date"], reverse=True)[:MAX_ARTICLES]


def main() -> int:
    known = json.loads(OUTPUT.read_text(encoding="utf-8")) if OUTPUT.exists() else []
    now = datetime.now(timezone.utc)
    found, failures = [], 0
    for feed in FEEDS:
        try:
            articles = read_feed(download(feed["url"]), feed, now)
            found += articles
            print(f"{feed['source']} : {len(articles)} article(s) lu(s)")
        except Exception as error:  # une source en panne n'arrête pas les autres
            failures += 1
            print(f"{feed['source']} : indisponible ({error})", file=sys.stderr)
    if failures == len(FEEDS):
        print("Aucune source disponible : fichier inchangé.", file=sys.stderr)
        return 1

    articles = to_french(complete(merge(known, found), {a["lien"] for a in known}))
    if articles == known:
        print("Rien de nouveau.")
        return 0
    links = {a["lien"] for a in known}
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.write_text(json.dumps(articles, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"{sum(a['lien'] not in links for a in articles)} nouvel(s) article(s), {len(articles)} au total.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

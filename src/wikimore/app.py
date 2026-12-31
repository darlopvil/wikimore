from flask import (
    render_template as flask_render_template,
    Flask,
    request,
    redirect,
    url_for,
    Response,
    stream_with_context,
)

import http.client
import urllib.request
from urllib.parse import urlencode, urlparse, quote, unquote
from html import escape
import json
import re
import os
import sys
import logging
import pathlib
import importlib.metadata
from typing import Dict, Union, Tuple, Text

from bs4 import BeautifulSoup

import time

from .cache import cache


# Prefixes of the "File" namespace (namespace 6) in the most common languages.
# "File:" and "Image:" are canonical aliases that work on ANY Wikimedia wiki
# (including Commons), but links inside articles in other languages use the
# localized namespace name. Detecting these lets file pages from es/de/fr/etc.
# also go through the image viewer.
FILE_NAMESPACE_PREFIXES = (
    "File:", "Image:",                  # canonical (EN + alias, valid everywhere)
    "Archivo:", "Imagen:",              # es
    "Datei:", "Bild:",                  # de
    "Fichier:",                         # fr
    "Immagine:",                        # it
    "Ficheiro:", "Arquivo:", "Imagem:", # pt / pt-br
    "Bestand:", "Afbeelding:",          # nl
    "Plik:",                            # pl
    "Soubor:",                          # cs
    "Tiedosto:",                        # fi
    "Fil:",                             # sv / da / no
    "Berkas:",                          # id
    "Tập tin:", "Tập_tin:", "Hình:",    # vi
    "Файл:",                            # ru / uk / bg / sr (cirilico)
    "ファイル:",                         # ja
    "파일:",                             # ko
    "文件:", "檔案:", "圖像:", "图像:",     # zh (variantes)
    "ملف:",                             # ar
    "קובץ:",                            # he
)


def env_flag(name: str, fallback: str | None = None) -> bool:
    """Parse a boolean-like environment variable."""
    value = os.environ.get(name)
    if value is None and fallback:
        value = os.environ.get(fallback)
    if value is None:
        return False

    return value.strip().lower() not in {"", "0", "false", "no", "off"}


DEBUG_ENABLED = env_flag("WIKIMORE_DEBUG", "DEBUG")
LOG_LEVEL = logging.DEBUG if DEBUG_ENABLED else logging.INFO

logger = logging.getLogger(__name__)
logger.setLevel(LOG_LEVEL)
logger.propagate = False
logger.handlers.clear()

handler = logging.StreamHandler()
handler.setLevel(LOG_LEVEL)
logger.addHandler(handler)


def get_version() -> str:
    """Get the current version of the application."""
    try:
        version = importlib.metadata.version("wikimore")
    except importlib.metadata.PackageNotFoundError:
        version = "dev"
    return version


def get_instance_hostname() -> str:
    """Get the hostname of the current instance.

    Checks the `WIKIMORE_INSTANCE_HOSTNAME` environment variable first,
    then the `X-Forwarded-Host` header, and finally falls back to `request.host`.

    Args:
        request: The Flask request object.

    Returns:
        str: The hostname of the current instance.
    """
    if env_host := os.environ.get("WIKIMORE_INSTANCE_HOSTNAME"):
        return env_host
    try:
        if "X-Forwarded-Host" in request.headers:
            return request.headers["X-Forwarded-Host"]
        return request.host
    except RuntimeError:
        return "unknown"


def get_admin_email() -> str:
    """Parse the admin email from the environment variable.

    Returns:
        str: The admin email address.
    """
    return os.environ.get("WIKIMORE_ADMIN_EMAIL")


# Connecting to Wikimedia takes milliseconds. When it doesn't, waiting is
# useless (Linux keeps trying the same connection for over two minutes), but a
# new connection often gets through. All the attempts for the two requests a
# page needs, its metadata and its text, add up to 30 seconds
CONNECT_TIMEOUT = 5
CONNECT_ATTEMPTS = 3
# For the answer, once connected
READ_TIMEOUT = 10


class RetryingHTTPSConnection(http.client.HTTPSConnection):
    """An HTTPS connection that gives up on connecting early, and tries again."""

    def connect(self):
        read_timeout = self.timeout
        try:
            self.timeout = CONNECT_TIMEOUT
            for attempt in range(1, CONNECT_ATTEMPTS + 1):
                try:
                    super().connect()
                    break
                except OSError as e:
                    # Not self.close(): it would also drop the request that
                    # is waiting for this connection
                    if self.sock:
                        self.sock.close()
                        self.sock = None
                    logger.warning(
                        f"Could not connect to {self.host} "
                        f"(attempt {attempt}/{CONNECT_ATTEMPTS}): {e}"
                    )
                    if attempt == CONNECT_ATTEMPTS:
                        raise
        finally:
            self.timeout = read_timeout
        self.sock.settimeout(read_timeout)


class RetryingHTTPSHandler(urllib.request.HTTPSHandler):
    def do_open(self, http_class, req, **kwargs):
        return super().do_open(RetryingHTTPSConnection, req, **kwargs)


url_opener = urllib.request.build_opener(RetryingHTTPSHandler)


def urlopen(url, headers={}, **kwargs):
    """A wrapper around `urllib.request.urlopen` that adds a User-Agent header.

    The User-Agent includes the application name, version, hostname, and admin email if available.

    Args:
        url (str): The URL to open.
        headers (dict): Additional headers to include in the request.
        **kwargs: Additional keyword arguments for the opener. Without a timeout,
            READ_TIMEOUT is used: urllib's default is to wait forever.

    Returns:
        HTTPResponse: The response from the URL.

    Raises:
        urllib.error.URLError: If there is an error opening the URL.
    """
    user_agent = f"Wikimore/{get_version()} (instance: {get_instance_hostname()}; admin: {get_admin_email() or 'not set'}; source: https://git.private.coffee/privatecoffee/wikimore)"

    req = urllib.request.Request(
        url,
        headers={"User-Agent": user_agent, **headers},
    )
    kwargs.setdefault("timeout", READ_TIMEOUT)
    return url_opener.open(req, **kwargs)


def urlopen_with_retry(url, headers=None, max_retries=3, base_delay=2, **kwargs):
    """Wrapper around `urlopen` with retries for HTTP 429 (Too Many Requests).

    Reuses `urlopen` (which already injects Wikimore's descriptive User-Agent),
    so that ALL requests — including retries and fallbacks — identify themselves
    properly to Wikimedia. Exponential backoff: 2s, 4s, 8s. Any other error is
    raised immediately.

    Args:
        url: The URL to open.
        headers: Optional dict of extra headers.
        max_retries: Maximum number of retries.
        base_delay: Base delay in seconds (doubled on each attempt).
        **kwargs: Additional args passed to `urlopen` (e.g. timeout).

    Returns:
        The HTTP response object.

    Raises:
        urllib.error.HTTPError: If retries are exhausted or the error is not 429.
    """
    headers = headers or {}
    last_error = None

    for attempt in range(max_retries + 1):
        try:
            return urlopen(url, headers=headers, **kwargs)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < max_retries:
                delay = base_delay * (2 ** attempt)
                logger.warning(
                    f"HTTP 429 on {url[:80]}... Retrying in {delay}s "
                    f"(attempt {attempt + 1}/{max_retries})"
                )
                time.sleep(delay)
                last_error = e
                continue
            raise

    raise last_error


def create_app():
    """Create and configure the Flask app."""
    # TODO: Make this a little more configurable
    app = Flask(__name__)
    app.static_folder = pathlib.Path(__file__).parent / "static"
    # No removeHandler here: app.logger is the same "wikimore.app" logger set
    # up above, and Flask adds no default handler to a logger that already has
    # one, so handlers[0] was ours. Removing it left only WARNING and above,
    # printed unformatted by Python's last-resort handler
    cache.init_app(app)
    return app


app = create_app()

formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
handler.setFormatter(formatter)


@cache.cached(timeout=86400, key_prefix="wikimedia_projects")
def get_wikimedia_projects() -> (
    Tuple[Dict[str, str], Dict[str, Dict[str, Union[str, Dict[str, str]]]]]
):
    """Fetch Wikimedia projects and languages from the Wikimedia API.

    Returns:
        Tuple[Dict[str, str], Dict[str, Dict[str, Union[str, Dict[str, str]]]]]:
            A tuple containing two dictionaries:
            - The first dictionary maps Wikimedia project codes to project names.
            - The second dictionary maps language codes to dictionaries containing:
                - A dictionary mapping Wikimedia project codes to project URLs.
                - The language name.
    """
    url = "https://meta.wikimedia.org/w/api.php?action=sitematrix&format=json"
    with urlopen(url, timeout=30) as response:
        try:
            data = json.loads(response.read().decode())
        except json.JSONDecodeError as e:
            logger.fatal("Error decoding JSON response")
            raise
        except urllib.error.HTTPError as e:
            logger.fatal(f"HTTP error fetching Wikimedia projects and languages: {e}")
            raise
        except urllib.error.URLError as e:
            logger.fatal(f"URL error fetching Wikimedia projects and languages: {e}")
            raise
        except Exception as e:
            logger.fatal("Error fetching Wikimedia projects and languages")
            raise

    projects = {}
    languages = {}

    for key, value in data["sitematrix"].items():
        if key.isdigit():
            language = value["name"]
            language_code = value["code"]
            language_projects = {}

            for site in value["site"]:
                language_projects[site["code"]] = site["url"]

                if language_code == "en":
                    projects[site["code"]] = site["sitename"]

            if language_projects:
                languages[language_code] = {
                    "projects": language_projects,
                    "name": language,
                }

    languages["special"] = {
        "projects": {},
        "name": "Special",
    }

    for special in data["sitematrix"]["specials"]:
        sitename = special["sitename"]
        code = special["code"]
        language_code = special["lang"]

        if sitename == "Wikipedia":
            logger.warning(
                f"Wikipedia special project {code} in {language_code} has site name {sitename}"
            )
            sitename = code

        if language_code not in languages:
            language_code = "special"

        if code not in projects:
            projects[code] = sitename

        languages[language_code]["projects"][code] = special["url"]

    return projects, languages


def get_wikimedia_projects_safe():
    """Fetch Wikimedia projects with a fallback for rate limiting.

    If the API request fails (429, IP block, network outage, etc.), returns a
    minimal set of common projects so the server can still start, and says so
    in the third value: refresh_fallback_projects() keeps retrying until the
    full list arrives (the cache only stores successful results).
    """
    try:
        projects, languages = get_wikimedia_projects()
        return projects, languages, False
    except (urllib.error.URLError, json.JSONDecodeError, KeyError) as e:
        logger.warning(
            f"Could not fetch Wikimedia projects from the API ({e}). "
            f"Using fallback list; it will refresh once the API is accessible."
        )
        projects = {
            "wiki": "Wikipedia",
            "commons": "Wikimedia Commons",
            "wiktionary": "Wiktionary",
            "wikiquote": "Wikiquote",
            "wikibooks": "Wikibooks",
            "wikisource": "Wikisource",
            "wikinews": "Wikinews",
            "wikivoyage": "Wikivoyage",
        }
        languages = {
            "en": {"name": "English", "projects": {"wiki": "https://en.wikipedia.org", "wiktionary": "https://en.wiktionary.org", "wikiquote": "https://en.wikiquote.org", "wikibooks": "https://en.wikibooks.org", "wikisource": "https://en.wikisource.org", "wikinews": "https://en.wikinews.org", "wikivoyage": "https://en.wikivoyage.org"}},
            "es": {"name": "Spanish", "projects": {"wiki": "https://es.wikipedia.org", "wiktionary": "https://es.wiktionary.org", "wikiquote": "https://es.wikiquote.org", "wikibooks": "https://es.wikibooks.org"}},
            "fr": {"name": "French", "projects": {"wiki": "https://fr.wikipedia.org", "wiktionary": "https://fr.wiktionary.org", "wikiquote": "https://fr.wikiquote.org", "wikibooks": "https://fr.wikibooks.org"}},
            "de": {"name": "German", "projects": {"wiki": "https://de.wikipedia.org", "wiktionary": "https://de.wiktionary.org", "wikiquote": "https://de.wikiquote.org", "wikibooks": "https://de.wikibooks.org"}},
            "ja": {"name": "Japanese", "projects": {"wiki": "https://ja.wikipedia.org"}},
            "zh": {"name": "Chinese", "projects": {"wiki": "https://zh.wikipedia.org"}},
            "ru": {"name": "Russian", "projects": {"wiki": "https://ru.wikipedia.org"}},
            "pt": {"name": "Portuguese", "projects": {"wiki": "https://pt.wikipedia.org"}},
            "it": {"name": "Italian", "projects": {"wiki": "https://it.wikipedia.org"}},
            "ar": {"name": "Arabic", "projects": {"wiki": "https://ar.wikipedia.org"}},
            "special": {"name": "Special", "projects": {"commons": "https://commons.wikimedia.org"}},
        }
        return projects, languages, True


app.wikimedia_projects, app.languages, app.projects_fallback = get_wikimedia_projects_safe()
app.licenses = {}

logger.debug(
    f"Loaded {len(app.wikimedia_projects)} Wikimedia projects and {len(app.languages)} languages"
)


# Get number of active Wikipedia users for each language
def get_active_users() -> Dict[str, int]:
    """Fetch the number of active Wikipedia users for each language.

    Returns:
        Dict[str, int]: A dictionary mapping language codes to the number of active Wikipedia users.
    """
    path = "/w/api.php?action=query&format=json&meta=siteinfo&siprop=statistics"

    active_users = {}

    for lang, data in app.languages.items():
        try:
            url = f"{data['projects']['wiki']}{path}"
            with urlopen(url) as response:
                data = json.loads(response.read().decode())
                active_users[lang] = data["query"]["statistics"]["activeusers"]
        except Exception as e:
            logger.error(f"Error fetching active users for {lang}: {e}")

    return sorted(active_users.items(), key=lambda x: x[1], reverse=True)


# The parentheses around the walrus matter: without them, langsort_env got
# the result of the == "auto" comparison (False), and a custom list was ignored
if env_flag("WIKIMORE_NO_LANGSORT", "NO_LANGSORT"):
    LANGSORT = []
elif (
    langsort_env := os.environ.get("WIKIMORE_LANGSORT", os.environ.get("LANGSORT"))
) == "auto":
    LANGSORT = [lang for lang, _ in get_active_users()[:50]]
elif langsort_env:
    LANGSORT = [lang.strip() for lang in langsort_env.split(",") if lang.strip()]
else:
    # Opinionated sorting of languages
    LANGSORT = [
        "en",
        "es",
        "ja",
        "de",
        "fr",
        "zh",
        "ru",
        "it",
        "pt",
        "pl",
        "nl",
        "ar",
    ]


def langsort(input: list[dict], key: str = "lang") -> list[dict]:
    """Sorting of language data.

    Sorts a list of dictionaries containing "lang" keys such that the most common languages are first.

    Allows specifying a custom order using the `LANGSORT` environment variable.

    Args:
        input (list[dict]): A list of dictionaries containing "lang" keys.

    Returns:
        list[dict]: The sorted list of dictionaries.
    """

    if not LANGSORT:
        return input

    output = []

    for lang in LANGSORT:
        for item in input:
            if item[key] == lang:
                output.append(item)

    for item in input:
        if item[key] not in LANGSORT:
            output.append(item)

    return output


logger.debug("Initialized language sort order")


def sort_languages(languages: dict) -> dict:
    """Orders the languages dictionary by langsort()."""
    order = langsort([{"lang": lang} for lang in languages])
    return {item["lang"]: languages[item["lang"]] for item in order}


app.languages = sort_languages(app.languages)

# How often to retry the full project list while running on the fallback one
PROJECTS_RETRY_SECONDS = 300
app.projects_retry_at = time.monotonic() + PROJECTS_RETRY_SECONDS


@app.before_request
def refresh_fallback_projects() -> None:
    """Retries the full Wikimedia project list while on the fallback one.

    The list is loaded once at startup. If Wikimedia didn't answer then (the
    network not up yet after a reboot, a rate limit), the instance kept the
    reduced list (no Wikiversity, few languages, "Project does not exist")
    until it was restarted.
    """
    if not app.projects_fallback or time.monotonic() < app.projects_retry_at:
        return

    # Set first, so concurrent requests don't all retry at once
    app.projects_retry_at = time.monotonic() + PROJECTS_RETRY_SECONDS

    projects, languages, fallback = get_wikimedia_projects_safe()
    if fallback:
        return

    app.wikimedia_projects = projects
    app.languages = sort_languages(languages)
    app.projects_fallback = False
    # A warning, like the fallback one, so both show up in the logs
    logger.warning(
        f"Loaded the full Wikimedia project list: {len(projects)} projects "
        f"and {len(languages)} languages"
    )


def default_language() -> str:
    """The first language in LANGSORT that the instance knows, or English."""
    for lang in LANGSORT:
        if lang in app.languages:
            return lang
    return "en"


def render_template(*args, **kwargs) -> Text:
    """A wrapper around Flask's `render_template` that adds the `languages` and `wikimedia_projects` context variables.

    Args:
        *args: Positional arguments to pass to `flask.render_template`.
        **kwargs: Keyword arguments to pass to `flask.render_template`.

    Returns:
        Text: The rendered template.
    """
    # Pages that don't say their language (error pages, mostly) preselect
    # this one in the search form
    kwargs.setdefault("lang", default_language())
    kwargs.setdefault("project", "wiki")

    return flask_render_template(
        *args,
        **kwargs,
        languages=app.languages,
        wikimedia_projects=app.wikimedia_projects,
    )


# Single source of truth for what the local proxy is allowed to fetch.
# Used both when rewriting URLs (get_proxy_url) and when serving them (/proxy).
PROXY_ALLOWED_PREFIXES = (
    "https://upload.wikimedia.org/",  # original files and legacy thumbnails
    "https://thumb.wikimedia.org/",  # article thumbnails
    "https://maps.wikimedia.org/",  # map tiles and static maps
    "https://wikimedia.org/api/rest_v1/media/math/render/",  # rendered <math> formulas
    "https://commons.wikimedia.org/wiki/Special:Redirect/file/",  # badges (redirects to upload.)
)


def is_proxyable_url(url: str) -> bool:
    """Check whether a URL may be fetched through the local proxy."""
    return url.startswith(PROXY_ALLOWED_PREFIXES)


def get_proxy_url(url: str) -> str:
    """Generate a proxy URL for a given URL.

    Will only generate a proxy URL for URLs covered by PROXY_ALLOWED_PREFIXES.
    For other URLs, the original URL is returned.

    Args:
        url (str): The URL to generate a proxy URL for.

    Returns:
        str: The proxy URL, or the original URL if it should not be proxied.
    """
    if url.startswith("//"):
        url = "https:" + url

    if not is_proxyable_url(url):
        logger.debug(f"Not generating proxy URL for {url}")
        return url

    logger.debug(f"Generating proxy URL for {url}")
    return f"/proxy?{urlencode({'url': url})}"


def get_proxy_srcset(srcset: str) -> str:
    """Rewrite every candidate of a srcset attribute through the local proxy.

    Candidates that cannot be proxied are dropped rather than kept, so the
    browser never picks a direct Wikimedia URL (e.g. on high-DPI screens).
    Parsing follows the HTML srcset rules: the URL runs until whitespace
    (a trailing comma ends the candidate), then an optional descriptor
    ("2x", "250w") runs until the next comma.

    Args:
        srcset (str): The original srcset value.

    Returns:
        str: The rewritten srcset, or an empty string if no candidate is left.
    """
    candidates = []
    pos, length = 0, len(srcset)

    while pos < length:
        while pos < length and (srcset[pos].isspace() or srcset[pos] == ","):
            pos += 1
        if pos >= length:
            break

        start = pos
        while pos < length and not srcset[pos].isspace():
            pos += 1
        url = srcset[start:pos]
        descriptor = ""

        if url.endswith(","):
            url = url.rstrip(",")
        else:
            start = pos
            while pos < length and srcset[pos] != ",":
                pos += 1
            descriptor = srcset[start:pos].strip()

        proxied = get_proxy_url(url) if url else ""
        if proxied.startswith("/proxy?"):
            candidates.append(f"{proxied} {descriptor}".strip())
        else:
            logger.debug(f"Dropping unproxyable srcset candidate: {url}")

    return ", ".join(candidates)


PROXY_CACHE_MAX_BYTES = 256 * 1024
PROXY_CHUNK_SIZE = 64 * 1024
PROXY_CACHE_TIMEOUT = 86400  # 24 hours


@app.route("/proxy")
def proxy() -> Response:
    """A simple proxy for the Wikimedia media hosts in PROXY_ALLOWED_PREFIXES.

    Forwards the upstream Content-Type (SVGs are not rendered in <img>
    without image/svg+xml) and lets the browser cache the result, so
    reloads don't hit Wikimedia again.

    Returns:
        Response: The content of the proxied URL.
    """
    url = request.args.get("url")

    if not url or not is_proxyable_url(url):
        logger.error(f"Invalid URL for proxying: {url}")
        return Response("Invalid URL", status=400, mimetype="text/plain")

    logger.debug(f"Proxying {url}")

    # Forward the browser's Accept header so Wikimedia can negotiate
    # lighter formats (WebP) just like it would for a direct request.
    # Normalised down to the negotiated format so it can be part of a
    # cache key without splitting it per browser.
    accept = request.headers.get("Accept", "")
    accept_key = "webp" if "image/webp" in accept else "any"
    headers = {"Accept": accept or "image/*,*/*;q=0.8"}

    # Range requests are what make <video> playable: without them the
    # browser has to download the whole file before it can start, and
    # cannot seek. They are passed straight through and never cached.
    range_header = request.headers.get("Range")
    if range_header:
        headers["Range"] = range_header

    cache_key = f"proxy:{accept_key}:{url}"
    cached = None if range_header else cache.get(cache_key)

    if cached:
        data, content_type = cached
        proxied = Response(data, content_type=content_type)
    else:
        try:
            upstream = urlopen_with_retry(url, headers=headers, max_retries=1, timeout=30)
        except urllib.error.HTTPError as e:
            logger.warning(f"Upstream HTTP {e.code} while proxying {url}")
            return Response(status=e.code)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            # ValueError covers malformed URLs (spaces, control characters),
            # which urlopen rejects before any request is made
            logger.warning(f"Upstream error while proxying {url}: {e}")
            return Response(status=502)

        content_type = upstream.headers.get("Content-Type", "application/octet-stream")
        status = getattr(upstream, "status", 200) or 200

        def stream():
            """Relay the body in chunks, caching it if it turns out to be small.

            Buffering whole responses would stall a worker for the entire
            download (and blow up on a 100 MB video), so nothing is held in
            memory beyond the cache cap.
            """
            buffered = []
            buffered_size = 0
            cacheable = not range_header and status == 200

            try:
                while True:
                    chunk = upstream.read(PROXY_CHUNK_SIZE)
                    if not chunk:
                        break

                    if cacheable:
                        buffered_size += len(chunk)
                        if buffered_size <= PROXY_CACHE_MAX_BYTES:
                            buffered.append(chunk)
                        else:
                            cacheable = False
                            buffered = []

                    yield chunk
            finally:
                upstream.close()

            # Small files (rendered formulas, icons, thumbnails) are worth
            # caching: they are requested in bursts and every miss is a
            # round trip to Wikimedia. Big ones would just fill up Redis.
            if cacheable and buffered:
                cache.set(
                    cache_key,
                    (b"".join(buffered), content_type),
                    timeout=PROXY_CACHE_TIMEOUT,
                )

        proxied = Response(
            stream_with_context(stream()), status=status, content_type=content_type
        )

        for header in ("Content-Length", "Content-Range", "Accept-Ranges"):
            value = upstream.headers.get(header)
            if value:
                proxied.headers[header] = value

    proxied.headers.setdefault("Accept-Ranges", "bytes")
    proxied.headers["Cache-Control"] = "public, max-age=604800"
    proxied.headers["X-Content-Type-Options"] = "nosniff"
    # Proxied SVGs are served from our origin: never let them run scripts
    # if opened directly. Has no effect on normal <img> rendering.
    proxied.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    return proxied


@app.route("/")
def home(project=None, lang=None) -> Text:
    """Renders the home page.

    Returns:
        Text: The rendered home page.
    """
    return render_template("home.html", project=project, lang=lang)


@app.errorhandler(urllib.error.URLError)
@app.errorhandler(http.client.HTTPException)
@app.errorhandler(ConnectionError)
@app.errorhandler(TimeoutError)
def wikimedia_unreachable(error: Exception) -> Tuple[Text, int]:
    """Says that Wikimedia is the one not answering, instead of a bare 500."""
    logger.error(f"Wikimedia did not answer for {request.path}: {error}")
    return (
        render_template(
            "article.html",
            title="Wikimedia is not responding",
            content="This page could not be fetched from Wikimedia. Please try again in a few minutes.",
        ),
        504,
    )


@app.route("/search", methods=["GET", "POST"])
def search() -> Union[Text, Response]:
    """Renders the search page.

    If a search query is submitted, redirects to the search results page.

    Returns:
        str|Response: The rendered search page, or a redirect to the search results page.
    """
    if request.method == "POST":
        query = request.form["query"]
        lang = request.form["lang"]
        project = request.form["project"]

        if not lang or not project:
            return render_template(
                "article.html",
                title="Error",
                content="Please select a language and a project.",
            )

        if not query:
            return redirect(url_for("index_php_redirect", project=project, lang=lang))

        return redirect(
            url_for("search_results", project=project, lang=lang, query=query)
        )
    return render_template("search.html")


MOBILE_DOMAIN_PATTERN = re.compile(r"^([a-z0-9-]+)\.m\.")
# Wikis that live on www. have nothing in front of the mobile "m."
WWW_DOMAIN_PATTERN = re.compile(r"^(?:m\.)?(wikidata|mediawiki)\.org$")


@app.route("/<domain>/<path:url>")
def inbound_redirect(domain: str, url: str) -> Union[Text, Response, Tuple[Text, int]]:
    """Redirects to the appropriate project/language combination given the domain name of a Wikimedia project

    Args:
        domain (str): The domain of the Wikimedia project.
        url (str): The URL path.

    Returns:
        Response: A redirect to the corresponding route
    """
    # TODO: Make this the default route scheme instead of a redirect

    # Mobile domains (en.m.wikipedia.org, commons.m.wikimedia.org) are the
    # same wiki as their desktop counterpart. LibRedirect and links shared
    # from phones send them here as they are.
    domain = MOBILE_DOMAIN_PATTERN.sub(r"\1.", domain.lower())
    domain = WWW_DOMAIN_PATTERN.sub(r"www.\1.org", domain)

    # Keep the query string (?title=..., ?oldid=...), or index.php links
    # lose the page they point to
    query = request.query_string.decode()
    suffix = f"?{query}" if query else ""

    for language, language_projects in app.languages.items():
        for project_name, project_url in language_projects["projects"].items():
            if project_url == f"https://{domain}":
                return redirect(
                    f"{url_for('home')}{project_name}/{language}/{url}{suffix}"
                )

    # TODO / IDEA: Handle non-Wikimedia Mediawiki projects here?

    return (
        render_template(
            "article.html",
            title="Project does not exist",
            content=f"Sorry, the project {domain} does not exist.",
        ),
        404,
    )


@cache.memoize(timeout=3600)  # 1 hour
def fetch_article_content(base_url, title, variant=None):
    """Fetches article content from the Wikimedia API with caching."""
    logger.debug(f"Fetching article content for {title} from {base_url}")

    api_request_url = f"{base_url}/api/rest_v1/page/html/{escape(quote(title.replace(' ', '_')), True).replace('/', '%2F')}"

    logger.debug(f"Article content URL: {api_request_url}")

    headers = {}

    if variant:
        headers["Accept-Language"] = variant

    try:
        # Long articles that Wikimedia has to render again take their time
        with urlopen_with_retry(
            api_request_url, headers=headers, max_retries=3, timeout=30
        ) as response:
            article_html = response.read().decode()
            return article_html
    except urllib.error.HTTPError as e:
        # Re-raise the error to be handled by the calling function
        raise


# Wikidata's items, properties and lexemes: structured data, not wikitext
WIKIBASE_ENTITY_PATTERN = re.compile(r"^(?:Q|Property:P|Lexeme:L)\d+$", re.IGNORECASE)

# Wikidata's data is public domain, unlike the text of its other pages
WIKIDATA_LICENSE = {
    "url": "https://creativecommons.org/publicdomain/zero/1.0/",
    "title": "Creative Commons CC0 License",
}


@cache.memoize(timeout=3600)  # 1 hour
def fetch_wikibase_entity(base_url, title, lang):
    """Fetches a Wikidata entity rendered in the given language, with caching.

    The REST API has these pages too, but only in English. action=parse takes
    the language, and also returns the entity's label, which isn't part of
    the page's HTML.

    Returns:
        Tuple[str, str]: The page's HTML and its title, as HTML too.
    """
    query = urlencode(
        {
            "action": "parse",
            "page": title,
            "prop": "text|displaytitle",
            "uselang": lang,
            "redirects": 1,  # merged items
            "format": "json",
            "formatversion": 2,
        }
    )
    url = f"{base_url}/w/api.php?{query}"

    with urlopen_with_retry(url, max_retries=3, timeout=30) as response:
        data = json.loads(response.read().decode())

    # This API reports its errors with a 200
    if "error" in data:
        code = 404 if data["error"].get("code") == "missingtitle" else 502
        raise urllib.error.HTTPError(url, code, data["error"].get("info", ""), None, None)

    return data["parse"]["text"], data["parse"].get("displaytitle", "")


def wikibase_entity_title(displaytitle: str, title: str) -> str:
    """Turns an entity's displaytitle into plain text: "Label (Q42)"."""
    soup = BeautifulSoup(displaytitle, "html.parser")
    # The name of the language the label is in, when it's not the one we want
    for indicator in soup.find_all(class_="wb-language-fallback-indicator"):
        indicator.decompose()
    return " ".join(soup.get_text(" ").split()) or title


def clean_wikibase_entity(soup: BeautifulSoup) -> None:
    """Makes a Wikidata entity page readable without Wikidata's JavaScript.

    The API returns the page before Wikidata's last step: with the edit
    buttons, and with internal markers where the table of languages goes.
    Its scripts then fold the references; that is done with <details> here.

    Args:
        soup (BeautifulSoup): The parsed page, modified in place.
    """
    for element in soup.find_all("wb:sectionedit") + soup.find_all(
        class_=[
            "wikibase-toolbar-container",
            "wikibase-entitytermsview-entitytermsforlanguagelistview",
            "wikibase-pageImage",
        ]
    ):
        # Some are nested inside another one that is already gone
        if not element.decomposed:
            element.decompose()

    for container in soup.find_all(class_="wikibase-statementview-references-container"):
        heading = container.find(class_="wikibase-statementview-references-heading")
        if heading is None or not container.find(class_="wikibase-referenceview"):
            container.decompose()
            continue
        heading.name = "summary"
        container.name = "details"

    # Links to each wiki: the whole group folds, open by default
    for group in soup.find_all(class_="wikibase-sitelinkgroupview"):
        heading = group.find(class_="wb-sitelinks-heading")
        if heading is None or not group.find(class_="wikibase-sitelinkview"):
            group.decompose()
            continue
        group["class"] = ["wikibase-sitelinkgroupview"]
        group.name = "details"
        group["open"] = ""
        summary = soup.new_tag("summary")
        summary.append(heading.extract())
        group.find(class_="wikibase-sitelinkgroupview-heading-section").decompose()
        group.insert(0, summary)

    # Maps open Wikidata's own viewer, which is JavaScript
    for map_link in soup.find_all("a", class_="mw-kartographer-map"):
        latitude, longitude = map_link.get("data-lat"), map_link.get("data-lon")
        if latitude and longitude:
            map_link["href"] = (
                f"https://www.openstreetmap.org/?mlat={latitude}&mlon={longitude}"
                f"#map=13/{latitude}/{longitude}"
            )
            map_link["target"] = "_blank"
            map_link["rel"] = "noopener noreferrer"


@cache.memoize(timeout=3600)  # 1 hour
def fetch_file_page_fallback(base_url, title):
    """Build an HTML viewer for files not hosted on the local wiki.

    Handles Commons files by fetching their metadata via the API (imageinfo)
    and building a simple but useful description page. The thumbnail
    (upload.wikimedia.org) is served through the local proxy so the user's IP
    is not leaked.
    """
    logger.debug(f"Building file page fallback for {title} from {base_url}")

    # Normalize the namespace prefix to the canonical "File:". This way the
    # query works both on the local wiki (which accepts "File:" as an alias)
    # and on Commons (which does NOT understand "Archivo:", "Datei:", etc.).
    if ":" in title:
        filename = title.split(":", 1)[1]
    else:
        filename = title
    canonical_title = f"File:{filename}"
    encoded_title = quote(canonical_title.replace(" ", "_")).replace("/", "%2F")

    # Try the local wiki first (fair-use files), then Commons
    urls_to_try = [
        f"{base_url}/w/api.php?action=query&titles={encoded_title}"
        f"&prop=imageinfo&iiprop=url|size|mime|extmetadata|thumburl|thumbsize"
        f"&iiurlwidth=800&format=json",
        f"https://commons.wikimedia.org/w/api.php?action=query&titles={encoded_title}"
        f"&prop=imageinfo&iiprop=url|size|mime|extmetadata|thumburl|thumbsize"
        f"&iiurlwidth=800&format=json",
    ]

    for api_url in urls_to_try:
        try:
            with urlopen_with_retry(api_url, max_retries=3, timeout=30) as response:
                data = json.loads(response.read().decode())
                pages = data.get("query", {}).get("pages", {})

                for page_id, page_info in pages.items():
                    if "missing" in page_info:
                        continue  # Try next URL

                    imageinfo = page_info.get("imageinfo", [{}])[0]
                    if not imageinfo:
                        continue

                    img_url = imageinfo.get("url", "")
                    thumb_url = imageinfo.get("thumburl", img_url)
                    mime = imageinfo.get("mime", "")
                    width = imageinfo.get("width", "")
                    height = imageinfo.get("height", "")
                    size = imageinfo.get("size", "")

                    extmetadata = imageinfo.get("extmetadata", {})
                    description = extmetadata.get("ImageDescription", {}).get("value", "")
                    artist = extmetadata.get("Artist", {}).get("value", "")
                    license_name = extmetadata.get("LicenseShortName", {}).get("value", "")
                    license_url = extmetadata.get("LicenseUrl", {}).get("value", "")
                    credit = extmetadata.get("Credit", {}).get("value", "")

                    html_parts = ['<div class="mw-parser-output">']

                    html_parts.append('<div class="fullImageLink">')
                    if thumb_url:
                        # The full-size file opens in a new tab, through the
                        # proxy like everything else
                        html_parts.append(
                            f'<a href="{escape(get_proxy_url(img_url))}" '
                            f'target="_blank" rel="noopener noreferrer">'
                            f'<img src="{get_proxy_url(thumb_url)}" '
                            f'alt="{escape(title)}" style="max-width:100%;"/>'
                            f"</a>"
                        )
                    html_parts.append("</div>")

                    html_parts.append('<table class="fileinfo">')
                    if description:
                        html_parts.append(f"<tr><th>Description</th><td>{description}</td></tr>")
                    if artist:
                        html_parts.append(f"<tr><th>Author</th><td>{artist}</td></tr>")
                    if credit:
                        html_parts.append(f"<tr><th>Source</th><td>{credit}</td></tr>")
                    if license_name:
                        license_link = (
                            f'<a href="{escape(license_url)}">{escape(license_name)}</a>'
                            if license_url
                            else escape(license_name)
                        )
                        html_parts.append(f"<tr><th>License</th><td>{license_link}</td></tr>")
                    html_parts.append(f"<tr><th>Dimensions</th><td>{width} &times; {height} pixels</td></tr>")
                    html_parts.append(f"<tr><th>File size</th><td>{size} bytes</td></tr>")
                    html_parts.append(f"<tr><th>MIME type</th><td>{escape(mime)}</td></tr>")
                    html_parts.append("</table>")

                    html_parts.append("</div>")
                    return "\n".join(html_parts)
        except Exception as e:
            logger.warning(f"Failed to fetch file info from {api_url}: {e}")
            continue  # Try next URL

    # EMERGENCY FALLBACK: if all APIs are blocked, use Special:Redirect/file
    # (redirects straight to the file). It is in PROXY_ALLOWED_PREFIXES, so
    # the image still goes through the local proxy.
    filename = filename.replace(" ", "_")  # namespace prefix already stripped
    encoded_filename = quote(filename)
    direct_image_url = get_proxy_url(
        f"https://commons.wikimedia.org/wiki/Special:Redirect/file/{encoded_filename}"
    )
    commons_page_url = f"https://commons.wikimedia.org/wiki/File:{encoded_filename}"

    logger.info(f"Using emergency fallback for {title} — APIs are blocked")

    return (
        f'<div class="mw-parser-output">'
        f'<div class="fullImageLink">'
        f'<img src="{escape(direct_image_url)}" '
        f'alt="{escape(title)}" style="max-width:100%;"/>'
        f"</div>"
        f'<table class="fileinfo">'
        f'<tr><th>View on</th><td><a href="{escape(commons_page_url)}">Wikimedia Commons</a></td></tr>'
        f'<tr><th>Direct link</th><td><a href="{escape(direct_image_url)}" '
        f'target="_blank" rel="noopener noreferrer">Full resolution image</a></td></tr>'
        f"</table>"
        f"</div>"
    )


@cache.memoize(timeout=1800)  # 30 minutes
def fetch_search_results(base_url, query):
    """Fetches search results from the Wikimedia API with caching."""
    srquery = escape(quote(query.replace(" ", "_")), True)
    url = (
        f"{base_url}/w/api.php?action=query&format=json&list=search&srsearch={srquery}"
    )

    logger.debug(f"Fetching search results from {url}")

    try:
        with urlopen_with_retry(url, max_retries=3) as response:
            data = json.loads(response.read().decode())
        # This API reports its errors with a 200
        if "error" in data:
            raise ValueError(data["error"].get("info", data["error"]))
        return data["query"]["search"]
    except Exception as e:
        logger.error(f"Error fetching search results: {e}")
        raise


@cache.memoize(timeout=3600)  # 1 hour
def fetch_article_info(base_url, title):
    """Fetches article metadata from the Wikimedia API with caching."""
    logger.debug(f"Fetching article info for {title} from {base_url}")

    article_info_url = f"{base_url}/w/api.php?action=query&format=json&titles={escape(quote(title.replace(' ', '_')), True)}&prop=info|pageprops|categoryinfo|langlinks|categories&lllimit=500&llprop=url&cllimit=500&clshow=!hidden"

    with urlopen_with_retry(article_info_url, max_retries=3) as response:
        logger.debug(f"Tried to fetch info for {title} from {article_info_url}")
        data = json.loads(response.read().decode())
        return data


@cache.memoize(timeout=86400)  # 24 hours
def fetch_badge_data(badge_id, lang):
    """Fetches badge data from Wikidata with caching."""
    badge_url = f"https://www.wikidata.org/w/api.php?action=wbgetentities&format=json&ids={badge_id}&languages={lang}"

    with urlopen(badge_url) as badge_response:
        logger.debug(f"Tried to fetch badge {badge_id} from {badge_url}")
        return json.loads(badge_response.read().decode())


@cache.memoize(timeout=3600)  # 1 hour
def fetch_category_members(base_url, title, project, lang):
    """Fetches category members with caching."""
    category_api_url = f"{base_url}/w/api.php?action=query&format=json&list=categorymembers&cmtitle={escape(quote(title.replace(' ', '_')), True)}&cmlimit=500"

    all_members = []

    with urlopen(category_api_url) as category_api_response:
        logger.debug(
            f"Tried to fetch category members for {title} from {category_api_url}"
        )
        data = json.loads(category_api_response.read().decode())
        category_members = data["query"]["categorymembers"]
        all_members += category_members

        if "continue" in data:
            continue_params = f"&cmcontinue={data['continue']['cmcontinue']}"
            category_api_url = category_api_url + continue_params

            with urlopen(category_api_url) as category_api_response:
                data = json.loads(category_api_response.read().decode())
                all_members += data["query"]["categorymembers"]

    for member in all_members:
        member["url"] = url_for(
            "wiki_article",
            project=project,
            lang=lang,
            title=member["title"],
        )

    return all_members


@cache.memoize(timeout=86400)  # 24 hours
def fetch_license_info(base_url, title):
    """Fetches license information with caching."""
    if base_url not in app.licenses:
        try:
            mediawiki_api_url = f"{base_url}/w/rest.php/v1/page/{escape(quote(title.replace(' ', '_')), True)}"
            mediawiki_api_response = urlopen(mediawiki_api_url)
            mediawiki_api_data = json.loads(mediawiki_api_response.read().decode())
            app.licenses[base_url] = license = mediawiki_api_data["license"]
        except Exception:
            license = None
    else:
        license = app.licenses[base_url]

    return license


# Inline background colors (template styles like "background-color:#eee")
# are designed for a light theme. They are classified here so dark mode can
# restyle them in CSS: light neutral grays become the theme's dark surface,
# light colored backgrounds keep their color but get dark text.
INLINE_BG_PATTERN = re.compile(r"background(?:-color)?\s*:\s*([^;]+)", re.IGNORECASE)

NAMED_LIGHT_COLORS = {
    "white": (255, 255, 255),
    "whitesmoke": (245, 245, 245),
    "gainsboro": (220, 220, 220),
    "lightgray": (211, 211, 211),
    "lightgrey": (211, 211, 211),
    "silver": (192, 192, 192),
    "ghostwhite": (248, 248, 255),
    "snow": (255, 250, 250),
    "ivory": (255, 255, 240),
    "beige": (245, 245, 220),
    "lavender": (230, 230, 250),
    "aliceblue": (240, 248, 255),
    "azure": (240, 255, 255),
    "honeydew": (240, 255, 240),
    "mintcream": (245, 255, 250),
    "linen": (250, 240, 230),
    "lightblue": (173, 216, 230),
    "lightcyan": (224, 255, 255),
    "lightgreen": (144, 238, 144),
    "lightyellow": (255, 255, 224),
    "lightpink": (255, 182, 193),
    "lemonchiffon": (255, 250, 205),
    "papayawhip": (255, 239, 213),
    "wheat": (245, 222, 179),
}


# MediaWiki emits Codex custom properties with a literal fallback, e.g.
# "background-color:var(--background-color-neutral-subtle, #f8f9fa)".
# We don't define those variables, so the fallback is what actually renders.
CSS_VAR_PATTERN = re.compile(r"var\(\s*--[\w-]+\s*,\s*([^()]+?)\s*\)", re.IGNORECASE)


def parse_css_color(value: str):
    """Parse a CSS color token into an (r, g, b) tuple, or None if unsupported."""
    value = CSS_VAR_PATTERN.sub(r"\1", value).strip().lower()

    if value.startswith("#"):
        hex_digits = value[1:]
        if len(hex_digits) in (3, 4):
            hex_digits = "".join(c * 2 for c in hex_digits[:3])
        elif len(hex_digits) in (6, 8):
            hex_digits = hex_digits[:6]
        else:
            return None
        try:
            return tuple(int(hex_digits[i : i + 2], 16) for i in (0, 2, 4))
        except ValueError:
            return None

    rgb_match = re.search(r"rgba?\(\s*(\d+)[\s,]+(\d+)[\s,]+(\d+)", value)
    if rgb_match:
        return tuple(min(int(c), 255) for c in rgb_match.groups())

    return NAMED_LIGHT_COLORS.get(value)


def classify_inline_background(style: str):
    """Classify an inline style's background for dark mode.

    Returns:
        "wm-bg-neutral" for light grays/whites, "wm-bg-light" for other light
        colors, or None (no background, dark background, or unparseable).
    """
    # Templates can emit several background declarations on the same element,
    # e.g. "background-color: ignore transparent; background-color:
    # var(--background-color-base, #fff)". The browser applies the last valid
    # one, so walk them all instead of stopping at the first.
    rgb = None
    for match in INLINE_BG_PATTERN.finditer(style):
        value = match.group(1).replace("!important", " ")
        candidate = parse_css_color(value)  # single token or rgb(...) with spaces
        for token in value.split():
            if candidate:
                break
            candidate = parse_css_color(token)

        if candidate:
            rgb = candidate
        elif "transparent" in value.lower() or "none" in value.lower():
            rgb = None  # an explicit reset also overrides earlier declarations

    if not rgb:
        return None

    highest, lowest = max(rgb), min(rgb)
    lightness = (highest + lowest) / 2 / 255

    if lightness < 0.7:
        return None  # dark enough: the template already expects light text

    if highest - lowest <= 24:
        return "wm-bg-neutral"

    return "wm-bg-light"


COLLAPSIBLE_FALLBACK_SUMMARY = "Show/hide"


def make_collapsibles_native(soup: BeautifulSoup) -> None:
    """Turn MediaWiki's JS-driven collapsibles into native <details> elements.

    MediaWiki builds the toggle button client-side, so without its JavaScript
    a .mw-collapsible element is rendered fully expanded and can't be
    collapsed. <details>/<summary> gives the same behaviour with no scripts.

    Args:
        soup (BeautifulSoup): The parsed article, modified in place.
    """
    # "collapsible"/"collapsed" are the legacy classes, still used by plenty
    # of templates (es.wiki's climate tables, for one); MediaWiki's JS is
    # what adds the mw- prefixed ones, so we must match both
    for element in soup.find_all(class_=["mw-collapsible", "collapsible"]):
        classes = element.get("class", [])
        collapsed = "mw-collapsed" in classes or "collapsed" in classes

        details = soup.new_tag("details")
        details["class"] = ["wm-collapsible"]
        if not collapsed:
            details["open"] = ""
        summary = soup.new_tag("summary")

        if element.name == "table":
            # The first row holds the title; the rest is the collapsible body
            body = element.find("tbody") or element
            rows = body.find_all("tr", recursive=False)
            if len(rows) < 2:
                continue

            title_cell = rows[0].find(["th", "td"], recursive=False)
            if title_cell is None:
                continue

            for toggle in title_cell.find_all(class_="mw-collapsible-toggle"):
                toggle.decompose()
            # Keep the title cell's classes (navbox-title, for one) so the
            # stylesheet can still style the title bar
            if title_cell.get("class"):
                summary["class"] = title_cell["class"]
            for child in list(title_cell.contents):
                summary.append(child.extract())
            rows[0].decompose()

            # The table carries the box width, either as width="75%" or in
            # its inline style; move it to the <details> so the summary bar
            # and the body line up
            width = element.get("width")
            if width:
                del element["width"]
            else:
                style = element.get("style", "")
                width_match = re.search(r"(?:^|;)\s*width\s*:\s*([^;]+)", style)
                if width_match:
                    width = width_match.group(1).strip()
                    # Drop it from the table, or its inline width would beat
                    # the stylesheet rule that makes it fill the <details>
                    element["style"] = (
                        style[: width_match.start()] + style[width_match.end() :]
                    ).lstrip("; ")
            if width:
                details["style"] = f"width: {width};"

            element.insert_before(details)
            details.append(summary)
            details.append(element.extract())
            continue

        # Non-table collapsibles keep their title visible and only fold the
        # .mw-collapsible-content block
        content = element.find(class_="mw-collapsible-content")
        if content is None:
            continue

        toggle = element.find(class_="mw-collapsible-toggle")
        if toggle is not None:
            for child in list(toggle.contents):
                summary.append(child.extract())
            toggle.decompose()
        if not summary.get_text(strip=True):
            summary.string = COLLAPSIBLE_FALLBACK_SUMMARY

        content.insert_before(details)
        details.append(summary)
        details.append(content.extract())


# GeoHack links carry the coordinates in their "params" argument, either as
# degrees/minutes/seconds ("37_17_01_N_5_55_20_W") or decimal ("37.28_-5.92"),
# optionally followed by modifiers (region:ES, type:city...).
GEOHACK_PARAMS_PATTERN = re.compile(r"[?&]params=([^&#]+)", re.IGNORECASE)
GEOHACK_NUMBER_PATTERN = re.compile(r"-?\d+(?:\.\d+)?$")
# "O" is Spanish for west, and es.wiki uses it in some coordinates
GEOHACK_HEMISPHERES = {"N": 1, "S": -1, "E": 1, "W": -1, "O": -1}


def parse_geohack_coordinates(href: str):
    """Extract (latitude, longitude) in decimal degrees from a GeoHack URL.

    Args:
        href (str): The GeoHack link target.

    Returns:
        tuple[float, float] | None: The coordinates, or None if unparseable.
    """
    match = GEOHACK_PARAMS_PATTERN.search(href)
    if not match:
        return None

    latitude = longitude = None
    numbers = []

    for token in match.group(1).split("_"):
        if not token:
            continue

        if GEOHACK_NUMBER_PATTERN.match(token):
            numbers.append(float(token))
            continue

        sign = GEOHACK_HEMISPHERES.get(token.upper())
        if sign is None:
            break  # a modifier such as region:ES; nothing useful after it

        if not numbers:
            return None

        # degrees, then optional minutes and seconds
        value = sum(part / 60**i for i, part in enumerate(numbers[:3]))
        value *= sign
        numbers = []

        if token.upper() in ("N", "S"):
            latitude = value
        else:
            longitude = value

    if latitude is None and longitude is None and len(numbers) >= 2:
        latitude, longitude = numbers[0], numbers[1]  # decimal form

    if latitude is None or longitude is None:
        return None
    if not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
        return None

    return latitude, longitude


def add_coordinate_map_links(soup: BeautifulSoup) -> None:
    """Put a map icon in front of every coordinate link.

    Wikipedia shows one through the WikiMiniAtlas gadget, which is
    JavaScript and therefore absent here. This adds a plain link to
    OpenStreetMap instead, leaving the original GeoHack link untouched.

    Args:
        soup (BeautifulSoup): The parsed article, modified in place.
    """
    icon_url = url_for("static", filename="img/globe.svg")

    for link in soup.find_all("a", href=True):
        if "geohack" not in link["href"].lower():
            continue

        coordinates = parse_geohack_coordinates(link["href"])
        if not coordinates:
            continue

        latitude, longitude = coordinates
        map_link = soup.new_tag(
            "a",
            href=(
                f"https://www.openstreetmap.org/?mlat={latitude:.5f}"
                f"&mlon={longitude:.5f}#map=13/{latitude:.5f}/{longitude:.5f}"
            ),
            target="_blank",
            rel="noopener noreferrer",
            title="Show this location on OpenStreetMap",
        )
        map_link["class"] = ["wm-geo-map"]

        icon = soup.new_tag("img", src=icon_url, alt="", width="16", height="16")
        map_link.append(icon)
        link.insert_before(map_link)


# Browsers play the first <source> they support, and Parsoid puts the
# original file first: for a video that can be a 100+ MB 1080p webm.
# MediaWiki's own player picks a transcode instead, so we reorder them.
PREFERRED_VIDEO_HEIGHT = 480


def prefer_light_video_sources(soup: BeautifulSoup) -> None:
    """Reorder <video> sources so a transcode comes before the original.

    Args:
        soup (BeautifulSoup): The parsed article, modified in place.
    """
    for video in soup.find_all("video"):
        sources = video.find_all("source", recursive=False)
        if len(sources) < 2:
            continue

        def rank(source):
            try:
                height = int(source.get("data-height") or source.get("data-file-height"))
            except (TypeError, ValueError):
                height = 0
            # transcodes first, then whichever is closest to 480p
            is_original = source.get("data-transcodekey") is None
            return (is_original, abs(height - PREFERRED_VIDEO_HEIGHT) if height else 10**6)

        for source in sorted(sources, key=rank):
            video.append(source.extract())


# Classes Wiktionary's quotation templates (quote-book, RQ:...) put on
# each quotation. Plain "* year, source:" lines carry none, but they share
# the list with templated ones, so one match is enough for the whole list.
WIKTIONARY_QUOTATION_CLASSES = ["citation-whole", "h-quotation", "cited-source"]


def fold_wiktionary_quotations(soup: BeautifulSoup) -> None:
    """Fold each sense's list of quotations into a native <details>.

    Wiktionary hides them behind a "quotations" toggle added by one of its
    JavaScript gadgets, so here every quotation was always on display and
    pushed the definitions apart. Usage examples are left alone: Wiktionary
    shows those too.

    Args:
        soup (BeautifulSoup): The parsed article, modified in place.
    """
    for quotations in soup.find_all("ul"):
        sense = quotations.parent
        if sense is None or sense.name != "li":
            continue
        if sense.parent is None or sense.parent.name != "ol":
            continue
        if not quotations.find(class_=WIKTIONARY_QUOTATION_CLASSES):
            continue

        details = soup.new_tag("details")
        details["class"] = ["wm-quotations"]
        summary = soup.new_tag("summary")
        summary.string = "quotations"

        quotations.insert_before(details)
        details.append(summary)
        details.append(quotations.extract())


ISBN_STRIP_PATTERN = re.compile(r"[^0-9X]")


@cache.memoize(timeout=86400)  # 1 day: these names hardly ever change
def fetch_book_sources_names(base_url):
    """Fetches what Special:BookSources is called on a wiki and the page it shows.

    The namespace and the page have local names (Especial:FuentesDeLibros on
    es.wiki) besides the canonical ones, and the page MediaWiki fills in with
    the ISBN is named by the "booksources" message in the project namespace
    (Wikipedia:Book sources on en.wiki).
    """
    url = (
        f"{base_url}/w/api.php?action=query&format=json&meta=siteinfo|allmessages"
        f"&siprop=namespaces|namespacealiases|specialpagealiases&ammessages=booksources"
    )
    with urlopen_with_retry(url, max_retries=3, timeout=30) as response:
        query = json.loads(response.read().decode())["query"]

    namespaces = query["namespaces"]
    special_names = {namespaces["-1"]["*"], namespaces["-1"].get("canonical", "Special")}
    special_names.update(
        alias["*"] for alias in query.get("namespacealiases", []) if alias["id"] == -1
    )

    page_names = ["BookSources"]
    for alias in query.get("specialpagealiases", []):
        if alias["realname"] == "BookSources":
            page_names = alias["aliases"]

    message = query["allmessages"][0].get("*") or "Book sources"

    return {
        "special": sorted(name.replace("_", " ").lower() for name in special_names),
        "pages": sorted(name.replace(" ", "_").lower() for name in page_names),
        "project_page": f"{namespaces['4']['*']}:{message}",
    }


def match_book_sources(base_url, title):
    """Recognises Special:BookSources[/ISBN] under any of its names on the wiki.

    Returns (project page, ISBN as typed) or None.
    """
    namespace, _, rest = title.partition(":")
    page, _, isbn = rest.partition("/")

    try:
        names = fetch_book_sources_names(base_url)
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        logger.warning(f"Could not fetch the Special:BookSources names from {base_url}: {e}")
        return None

    if namespace.replace("_", " ").strip().lower() not in names["special"]:
        return None
    if page.replace(" ", "_").strip().lower() not in names["pages"]:
        return None

    return names["project_page"], (isbn or request.args.get("isbn", "")).strip()


def book_sources_form(action, isbn):
    """The ISBN search box MediaWiki puts at the top of Special:BookSources."""
    return (
        f'<form class="wm-booksources" method="get" action="{escape(action)}">'
        f'<label for="wm-isbn">ISBN:</label>'
        f'<input type="text" id="wm-isbn" name="isbn" value="{escape(isbn)}">'
        f'<button type="submit">Search</button>'
        f"</form>"
    )


@app.route("/<project>/<lang>/wiki/<path:title>")
def wiki_article(
    project: str, lang: str, title: str
) -> Union[Text, Response, Tuple[Text, int]]:
    """Fetches and renders a Wikimedia article.

    Handles redirects and links to other Wikimedia projects, and proxies images and videos.

    Args:
        project (str): The Wikimedia project code.
        lang (str): The language code.
        title (str): The article title.

    Returns:
        str|Response|Tuple[str, int]: The rendered article, a redirect to another article, or an error message with a status code.
    """
    # Check if the project and language are valid
    language_projects = app.languages.get(lang, {}).get("projects", {})
    base_url = language_projects.get(project)

    if not base_url:
        special_projects = app.languages.get("special", {}).get("projects", {})
        base_url = special_projects.get(project)

    if not base_url:
        return (
            render_template(
                "article.html",
                title="Project does not exist",
                content=f"Sorry, the project {project} does not exist in the {lang} language.",
            ),
            404,
        )

    # Special:BookSources, where every ISBN links, is not an article but a
    # special page, and the REST API only serves articles (it 404'd). MediaWiki
    # builds it from the project's "Book sources" page, replacing each
    # MAGICNUMBER with the ISBN, so do the same. Only titles that could be it
    # (a namespace plus /ISBN, the ?isbn= of the search box, or the bare
    # canonical name) cost a lookup
    book_sources_isbn = None
    book_sources_header = ""
    display_title = None
    if ":" in title and (
        "/" in title
        or "isbn" in request.args
        or title.split(":", 1)[1].lower() == "booksources"
    ):
        book_sources = match_book_sources(base_url, title)
        if book_sources:
            project_page, typed_isbn = book_sources
            book_sources_isbn = ISBN_STRIP_PATTERN.sub("", typed_isbn.upper())
            book_sources_header = book_sources_form(
                url_for(
                    "wiki_article",
                    project=project,
                    lang=lang,
                    title=title.split("/", 1)[0],
                ),
                typed_isbn,
            )
            display_title = project_page.split(":", 1)[1]
            # Without an ISBN Wikipedia shows only the search box
            if not book_sources_isbn:
                return render_template(
                    "article.html",
                    title=display_title,
                    content=book_sources_header,
                    lang=lang,
                    project=project,
                )
            title = project_page

    # Get article info using cached function.
    # File:/Image: pages (especially those hosted on Wikimedia Commons) often
    # 404/429 on this metadata endpoint, so we skip it for them and build the
    # page from the imageinfo API further down
    # (see fetch_file_page_fallback, which builds the viewer via imageinfo).
    category_members = []
    interwiki = []
    badges = []
    categories = []
    is_file_page = title.startswith(FILE_NAMESPACE_PREFIXES)
    # Wikidata entities have none of that metadata
    is_entity = project == "wikidata" and bool(WIKIBASE_ENTITY_PATTERN.match(title))

    if not is_file_page and not is_entity:
        try:
            article_info = fetch_article_info(base_url, title)
            page = article_info["query"]["pages"].popitem()[1]

            langlinks = page.get("langlinks", [])

            logger.debug(f"Original Interwiki links for {title}: {langlinks}")

            # langlinks name each wiki by its language code (nb, lzh...), which
            # doesn't always match its subdomain (no., zh-classical.), and our
            # languages come keyed by subdomain from the sitematrix. The link's
            # URL (llprop=url) says which wiki it really is
            wiki_languages = {
                data["projects"][project]: code
                for code, data in app.languages.items()
                if project in data["projects"]
            }

            # Get interwiki links and translate them to internal links where possible
            for link in langlinks:
                try:
                    target_wiki = urlparse(link.get("url", "")).netloc
                    interwiki_lang = wiki_languages.get(f"https://{target_wiki}", link["lang"])
                    link["lang"] = interwiki_lang
                    interwiki_title = link["*"]

                    logger.debug(
                        f"Generating interwiki link for: {interwiki_lang}.{project}/{interwiki_title}"
                    )

                    interwiki_url = url_for(
                        "wiki_article",
                        project=project,
                        lang=interwiki_lang,
                        title=interwiki_title,
                    )
                    link["url"] = interwiki_url

                    link["langname"] = app.languages[interwiki_lang]["name"]

                    interwiki.append(link)

                except KeyError as e:
                    logger.error(
                        f"Error processing interwiki link for title {title} in language {lang}: {e}"
                    )

            # Get badges (e.g. "Good Article", "Featured Article")
            props = page.get("pageprops", {})

            for prop in props:
                if prop.startswith("wikibase-badge-"):
                    try:
                        badge_id = prop.replace("wikibase-badge-", "")

                        # Fetch the badge data from Wikidata
                        badge_data = fetch_badge_data(badge_id, lang)

                        badge = badge_data["entities"][badge_id]["labels"][lang]["value"]
                        badge_image = badge_data["entities"][badge_id]["claims"]["P18"][0][
                            "mainsnak"
                        ]["datavalue"]["value"]
                        badges.append(
                            {
                                "title": badge,
                                "url": f"https://www.wikidata.org/wiki/{badge_id}",
                                "image": get_proxy_url(
                                    "https://commons.wikimedia.org/wiki/"
                                    f"Special:Redirect/file/{quote(badge_image)}"
                                ),
                            }
                        )

                    except Exception as e:
                        logger.error(f"Error fetching badge {prop}: {e}")

            # If the article is a category, fetch the category members
            if "categoryinfo" in page:
                category_members = fetch_category_members(base_url, title, project, lang)

            # Get categories the article is in
            if "categories" in page:
                categories = page["categories"]

                for category in categories:
                    category["url"] = url_for(
                        "wiki_article",
                        project=project,
                        lang=lang,
                        title=category["title"],
                    )
                    # "Category:Foo" / "Categoría:Foo" -> "Foo"; only the
                    # first colon is the namespace ("Category:en:Housing")
                    category["name"] = category["title"].split(":", 1)[-1]

        except Exception as e:
            # Metadata (interwiki, badges, categories) is optional. If this
            # call fails (e.g. HTTP 429 from rate limiting), we do NOT take the
            # article down: we continue and render the content without it. The
            # content comes from a different API (REST), with more generous limits.
            logger.warning(
                f"Could not fetch metadata for {title} ({e}); "
                f"rendering the article without it."
            )

    # The other languages' book sources pages need the ISBN too
    if book_sources_isbn:
        for link in interwiki:
            link["url"] = url_for(
                "wiki_article",
                project=project,
                lang=link["lang"],
                title=f"Special:BookSources/{book_sources_isbn}",
            )

    interwiki = langsort(interwiki)

    # Fetch article content using cached function
    try:
        variant = request.args.get("variant", None)
        # File:/Image: pages are built with a viewer based on the imageinfo
        # API, which DOES embed the actual image — both for local fair-use files
        # (hosted on the wiki itself) and for Wikimedia Commons files.
        # (action=parse only returned the description text, without the image,
        # which is exactly what the user wants to see.)
        if is_file_page:
            article_html = fetch_file_page_fallback(base_url, title)
        elif is_entity:
            # Wikidata is a single wiki for all languages, so the one in the
            # URL (always "en") says nothing: use the instance's default
            article_html, entity_title = fetch_wikibase_entity(
                base_url, title, default_language()
            )
            display_title = wikibase_entity_title(entity_title, title)
        else:
            article_html = fetch_article_content(base_url, title, variant)
            if book_sources_isbn:
                article_html = article_html.replace("MAGICNUMBER", book_sources_isbn)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return (
                render_template(
                    "article.html",
                    title="Article not found",
                    content=f"Sorry, the article {title} was not found in the {project} project in the {lang} language.",
                    lang=lang,
                    project=project,
                ),
                404,
            )
        else:
            logger.error(f"Error fetching article {title} from {lang}.{project}: {e}")
            try:
                error_body = e.read()
                if isinstance(error_body, bytes):
                    error_body = error_body.decode("utf-8", errors="replace")[:500]
                logger.debug(f"Response: {error_body}")
            except Exception:
                pass
            return (
                render_template(
                    "article.html",
                    title="Error",
                    content=f"An error occurred while fetching the article {title} from the {project} project in the {lang} language.",
                    lang=lang,
                    project=project,
                ),
                500,
            )

    soup = BeautifulSoup(article_html, "html.parser")

    body = soup.find("body")

    if not body:
        article_html = f"<div class='mw-body-content parsoid-body mediawiki mw-parser-output'>{article_html}</div>"
        soup = BeautifulSoup(article_html, "html.parser")
        body = soup.find("div", class_="mw-body-content")

    # Turn the body into a div
    body.name = "div"

    # If the article is a redirect, follow the redirect, unless the `redirect=no` query parameter is present
    redirect_message = soup.find("div", class_="redirectMsg")
    if redirect_message and not (request.args.get("redirect") == "no"):
        redirect_dest = redirect_message.find("a")["title"]
        logger.debug(f"Redirecting to {redirect_dest}")
        destination = url_for(
            "wiki_article", project=project, lang=lang, title=redirect_dest
        )
        logger.debug(f"Redirect URL: {destination}")
        return redirect(destination)

    # Update links to other articles
    for a in soup.find_all("a", href=True) + soup.find_all("area", href=True):
        href = a["href"]

        # Internal links
        if href.startswith("/wiki/"):
            a["href"] = f"/{project}/{lang}{href}"

        # External links
        elif href.startswith("//") or href.startswith("https://"):
            parts = urlparse(href)

            target_domain = f"https://{parts.netloc}"
            path_parts = parts.path.split("/")

            target_title = None

            if len(path_parts) >= 3:
                # Decoded: url_for() encodes it again
                target_title = unquote("/".join(path_parts[2:]))

            found = False

            # Check if it is an interwiki link
            for language, language_projects in app.languages.items():
                for project_name, project_url in language_projects["projects"].items():
                    if project_url == target_domain:
                        if target_title:
                            a["href"] = url_for(
                                "wiki_article",
                                project=project_name,
                                lang=language,
                                title=target_title,
                            )
                        else:
                            a["href"] = url_for(
                                "index_php_redirect",
                                project=project_name,
                                lang=language,
                            )
                        found = True

                    # Try to check if it is a link to the "main page" of a project
                    elif (
                        language == "en"
                        and project_url.replace("en.", "www.") == target_domain
                    ):
                        a["href"] = url_for("home", project=project_name, lang=language)
                if found:
                    break

    # Remove edit sections and styles
    for span in soup.find_all("span", class_="mw-editsection"):
        span.decompose()

    for style in soup.find_all("style"):
        style.decompose()

    if is_entity:
        clean_wikibase_entity(soup)

    # MediaWiki's collapsibles need JS; make them native <details> instead
    make_collapsibles_native(soup)

    # Wiktionary folds quotations with a JS gadget; do it with <details>
    if project == "wiktionary":
        fold_wiktionary_quotations(soup)

    # WikiMiniAtlas is a JS gadget; add our own map link instead
    add_coordinate_map_links(soup)

    # Without MediaWiki's player, the browser would pick the original file
    prefer_light_video_sources(soup)

    # Tag light inline backgrounds so dark mode can restyle them
    for element in soup.find_all(style=True):
        bg_class = classify_inline_background(element["style"])
        if bg_class:
            element["class"] = element.get("class", []) + [bg_class]

    # Proxy images and videos (src, srcset and poster)
    for img in soup.find_all("img"):
        if img.get("src"):
            img["src"] = get_proxy_url(img["src"])

        # While we're at it, ensure that images are loaded lazily
        img["loading"] = "lazy"

    for source in soup.find_all("source"):
        if source.get("src"):
            source["src"] = get_proxy_url(source["src"])

    for element in soup.find_all(["img", "source"], srcset=True):
        proxied_srcset = get_proxy_srcset(element["srcset"])
        if proxied_srcset:
            element["srcset"] = proxied_srcset
        else:
            del element["srcset"]

    for video in soup.find_all("video"):
        if video.get("poster"):
            video["poster"] = get_proxy_url(video["poster"])

    # Convert category elements to links. They come in the page's own order,
    # the one Wikipedia shows, while the API sorts them alphabetically: note
    # it so the category box can follow it
    category_order = {}
    for link in soup.find_all("link", rel="mw:PageProp/Category"):
        category_title = unquote(link["href"][2:].split("#", 1)[0]).replace("_", " ")
        category_order.setdefault(category_title, len(category_order))
        link.name = "a"
        link.string = link["href"][2:].replace("_", " ")
        link["class"] = "category-link"

    # Stable sort: anything the HTML doesn't list keeps its API order, last
    categories.sort(key=lambda c: category_order.get(c["title"], len(category_order)))

    # Remove meta links
    for li in soup.find_all("li"):
        if any(cls in li.get("class", []) for cls in ["nv-view", "nv-talk", "nv-edit"]):
            li.decompose()

    # Without its v·t·e links the navbar is an empty box; drop it
    for navbar in soup.find_all("div", class_="navbar"):
        if not navbar.find("li"):
            navbar.decompose()

    # Add classes to reference links
    for span in soup.find_all(class_="mw-reflink-text"):
        parent = span.parent
        if parent.attrs.get("data-mw-group", None):
            span["class"] = span.get("class", []) + [parent.attrs["data-mw-group"]]

    # Check if the article is in a right-to-left language
    rtl = bool(soup.find("div", class_="mw-parser-output", dir="rtl"))

    # Edge case: When passing the `ku-arab` variant, the article is in Arabic
    # script but the direction returned in the API response is still LTR.
    if request.args.get("variant") == "ku-arab":
        rtl = True
        body["dir"] = "rtl"

    processed_html = book_sources_header + str(body)

    # Get license information for the article
    license = WIKIDATA_LICENSE if is_entity else fetch_license_info(base_url, title)

    # Render the article
    return render_template(
        "article.html",
        title=(display_title or title).replace("_", " "),
        content=processed_html,
        lang=lang,
        project=project,
        rtl=rtl,
        license=license,
        interwiki=interwiki,
        badges=badges,
        categories=categories,
        category_members=category_members,
    )


@app.route("/<project>/<lang>/search/<path:query>")
def search_results(project, lang, query):
    language_projects = app.languages.get(lang, {}).get("projects", {})
    base_url = language_projects.get(project)

    if not base_url:
        special_projects = app.languages.get("special", {}).get("projects", {})
        base_url = special_projects.get(project)

    if not base_url:
        return (
            render_template(
                "article.html",
                title="Project does not exist",
                content=f"Sorry, the project {project} does not exist in the {lang} language.",
            ),
            404,
        )

    logger.debug(f"Searching {base_url} for {query}")

    try:
        search_results = fetch_search_results(base_url, query)
    except Exception:
        return (
            render_template(
                "article.html",
                title="Search Error",
                content="An error occurred while fetching search results. Please try again later.",
            ),
            500,
        )

    return render_template(
        "search_results.html",
        query=query,
        search_results=search_results,
        project=project,
        lang=lang,
    )


@app.route("/<project>/<lang>/wiki/Special:Search/<query>")
def search_redirect(project: str, lang: str, query: str) -> Response:
    """Redirects to the search results page.

    Args:
        project (str): The Wikimedia project code.
        lang (str): The language code.
        query (str): The search query.

    Returns:
        Response: A redirect to the search results page.
    """
    return redirect(url_for("search_results", project=project, lang=lang, query=query))


@app.route("/<project>/<lang>/w/index.php")
def index_php_redirect(project, lang) -> Response:
    """Redirects to the main page of a Wikimedia project.

    Args:
        project (str): The Wikimedia project code.
        lang (str): The language code.

    Returns:
        Response: A redirect to the main page of the Wikimedia project.
    """
    # index.php?title=X is just another way to link to an article: send it
    # there directly (no need to ask Wikimedia for the main page)
    title = request.args.get("title")
    if title:
        return redirect(url_for("wiki_article", project=project, lang=lang, title=title))

    try:
        url = f"{app.languages[lang]['projects'][project]}/w/api.php?action=query&format=json&meta=siteinfo&siprop=general"
    except KeyError:
        try:
            url = f"{app.languages['special']['projects'][project]}/w/api.php?action=query&format=json&meta=siteinfo&siprop=general"
        except KeyError:
            return (
                render_template(
                    "article.html",
                    title="Project does not exist",
                    content=f"Sorry, the project {project} does not exist in the {lang} language.",
                ),
            )
    with urlopen(url) as response:
        data = json.loads(response.read().decode())
    main_page = data["query"]["general"]["mainpage"]

    return redirect(
        url_for("wiki_article", project=project, lang=lang, title=main_page)
    )


@app.route("/version")
def version() -> Text:
    """Returns the current version of the application as JSON."""
    return Response(
        json.dumps({"version": get_version()}),
        mimetype="application/json",
    )


def main():
    """Start the Flask app."""
    port = int(os.environ.get("WIKIMORE_PORT", os.environ.get("PORT", 8109)))
    host = os.environ.get("WIKIMORE_HOST", os.environ.get("HOST", "0.0.0.0"))
    debug = DEBUG_ENABLED
    socket = os.environ.get("WIKIMORE_SOCKET", os.environ.get("SOCKET", None))

    if socket:
        if os.path.exists(socket):
            os.remove(socket)
        if not socket.startswith("unix:"):
            if not socket.startswith("/"):
                logger.fatal("Socket path must be absolute")
                sys.exit(1)
            socket = f"unix://{socket}"
        app.run(debug=debug, host=socket)
    else:
        app.run(port=port, host=host, debug=debug)


if __name__ == "__main__":
    main()
"""SharkLive: publish links, never download or restream video."""
import concurrent.futures
from collections import Counter
import datetime as dt
import html
import json
import os
import pathlib
import re
import sys
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parent
SOURCES = json.loads((ROOT / "sources.json").read_text())
STATE = ROOT / "state.json"
MADRID = ZoneInfo("Europe/Madrid")
UTC = dt.timezone.utc
ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
EXCLUDE = re.compile(r"highlights?|melhores momentos|resumen|özet|beach|praia|plaj|snow|watch.along|watch party|reaction|podcast|press conference|interview|entrevista|training|warm.up|u[\s-]?(?:1[456789]|2[0123])\b|under[\s-]?(?:1[456789]|2[0123])\b|junior|youth|cadet|sub[\s-]?(?:1[456789]|2[0123])\b|members.only|pay.per.view", re.I)
MATCH = re.compile(r"\s(?:vs?\.?|x|×|–|—|-)\s", re.I)
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36", "Accept-Language": "en-US,en;q=0.8"}

def fetch(url):
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=18) as response:
        return response.read(12_000_000).decode("utf-8", "replace")

def embedded(page, name):
    marker = re.search(r'(?:var\s+)?'+re.escape(name)+r'\s*=\s*', page)
    if not marker:
        raise ValueError("metadata missing")
    return json.JSONDecoder().raw_decode(page[marker.end():])[0]

def walk(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from walk(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from walk(value)

def candidates(source):
    page = fetch("https://www.youtube.com/channel/"+source["id"]+"/streams?hl=en&gl=ES")
    data = embedded(page, "ytInitialData")
    ids = []
    for node in walk(data):
        for key in ("videoRenderer", "gridVideoRenderer", "lockupViewModel"):
            item = node.get(key)
            if not isinstance(item, dict):
                continue
            vid = item.get("videoId") or item.get("contentId", "")
            if not ID.fullmatch(vid) or vid in ids:
                continue
            blob = json.dumps(item, ensure_ascii=False).lower()
            # Upcoming/live renderer metadata, not title text alone.
            if any(x in blob for x in ("badge_style_type_live_now", "thumbnail_overlay_time_status_style_live", '"style": "live"', '"style": "upcoming"', "upcomingeventdata", '"text": "live"', '"text": "upcoming"', '"label": "live"', '"label": "upcoming"', "live now", "scheduled for", "live_badge", "livebadge")):
                ids.append(vid)
    # Check first few stream entries as a fallback for new YouTube layouts.
    for node in walk(data):
        for key in ("videoRenderer", "gridVideoRenderer", "lockupViewModel"):
            item = node.get(key)
            if isinstance(item, dict):
                vid = item.get("videoId") or item.get("contentId", "")
                if ID.fullmatch(vid) and vid not in ids and len(ids) < 5:
                    ids.append(vid)
    return ids[:20]

def parse_time(value):
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except (ValueError, AttributeError, TypeError):
        return None

def assess(player, source, vid, now, rejected=None):
    def reject(reason):
        if rejected is not None:
            rejected[reason] += 1
        return None
    details = player.get("videoDetails", {})
    micro = player.get("microformat", {}).get("playerMicroformatRenderer", {})
    broadcast = micro.get("liveBroadcastDetails", {})
    status = player.get("playabilityStatus", {})
    title = details.get("title") or ""
    if details.get("videoId") != vid or details.get("channelId") != source["id"]:
        return reject("channel_or_video_mismatch")
    if not title or EXCLUDE.search(title) or not MATCH.search(title) or not re.search(source["pattern"], title, re.I):
        return reject("title_or_competition")
    if details.get("isPrivate") or broadcast.get("endTimestamp") or status.get("reason") or micro.get("isFamilySafe") is False:
        return reject("private_ended_or_restricted")
    # Public, playable live video only; no speculative alerts for upcoming
    # streams whose free playback has not yet been established.
    if status.get("status") != "OK" or not (broadcast.get("isLiveNow") is True or (details.get("isLive") is True and not broadcast.get("endTimestamp"))):
        return reject("not_live_or_not_public")
    if not player.get("streamingData"):
        return reject("no_playable_stream")
    countries = micro.get("availableCountries")
    if countries is not None and "ES" not in countries:
        return reject("Spain_excluded")
    # Public playback is evidence of free access, but missing territory data
    # must be disclosed, never described as verified in Spain.
    access = "Acceso público en YouTube; España incluida en metadatos territoriales." if countries else "Acceso público en YouTube; disponibilidad desde España no confirmada."
    start = parse_time(broadcast.get("startTimestamp"))
    if not start or start > now or (now-start).total_seconds() > 5*3600:
        return reject("start_time_missing_or_old")
    # Reject known paid/premium markers without treating ordinary mentions
    # of subscription in a channel description as proof of a paywall.
    if details.get("isPaid") or micro.get("isPaid") or status.get("requiresPurchase") or status.get("isPlayable") is False:
        return reject("paid_or_unplayable")
    lower = title.lower()
    if re.search(r"feminin|femenin|women|kadın|sultanlar|damen", lower):
        gender = "Femenino"
    elif re.search(r"masculin|\bmen\b|erkek|efeler|herren", lower):
        gender = "Masculino"
    else:
        gender = "No indicado por la fuente"
    return {"id":vid, "title":title, "source":source["name"], "country":source["country"], "competition":source["competition"], "gender":gender, "start":start.isoformat(), "access":access}

def scan(source, now):
    try:
        ids = candidates(source)
    except Exception as exc:
        print(f"Fuente {source['name']}: {type(exc).__name__}; sin datos verificables")
        return [], False
    matches = []
    errors = 0
    rejected = Counter()
    for vid in ids:
        try:
            page = fetch("https://www.youtube.com/watch?v="+vid+"&hl=en&gl=ES")
            match = assess(embedded(page, "ytInitialPlayerResponse"), source, vid, now, rejected)
            if match:
                matches.append(match)
        except Exception:
            errors += 1
    print(f"{source['name']}: {len(ids)} candidatos, {len(matches)} válidos, {errors} errores; descartes: {dict(rejected)}")
    return matches, not ids or errors < len(ids)

def telegram(text, token, chat):
    payload = json.dumps({"chat_id":chat, "text":text, "link_preview_options":{"is_disabled":True}}).encode()
    request = urllib.request.Request("https://api.telegram.org/bot"+token+"/sendMessage", data=payload, headers={"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.load(response)
        if not result.get("ok"):
            raise RuntimeError("Telegram rechazó el envío")
    except Exception:
        # Never print a URL containing the bot token.
        raise RuntimeError("Telegram: envío fallido; revisar secretos y permisos del canal") from None

def message(match):
    stamp = parse_time(match["start"]).astimezone(MADRID).strftime("%d/%m/%Y · %H:%M")
    status = match.get("status", "EN DIRECTO")
    symbol = "\U0001f534" if status == "EN DIRECTO" else "\U0001f7e0"
    url = match.get("url") or "https://www.youtube.com/watch?v="+match["id"]
    access = match.get("access", "Acceso público en YouTube; España incluida en metadatos territoriales.")
    return ("\U0001f3d0 SHARKLIVE VOLLEYBALL\n"+symbol+" "+status+"\n\n"+match["title"]+
            "\n\n"+match["country"]+" | "+match["competition"]+"\n"+match["gender"]+
            "\nInicio: "+stamp+" (España)\n"+access+
            "\nFuente: "+match["source"]+"\n\n\u25b6\ufe0f "+url)


# Public discovery pages: only inspect their links to known official YouTube
# broadcasters. Do not copy third-party playback URLs or bypass access controls.
DISCOVERY_PAGES = {
    "Voley Libre": "https://www.voleylibre.com/?m=1",
    "VoleyCentral": "https://voleycentral.com/directo",
}
YOUTUBE_LINK = re.compile(r"(?:youtube(?:-nocookie)?\.com/(?:watch\?v=|embed/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])", re.I)

def discover_page(name, url):
    try:
        page = html.unescape(fetch(url)).replace("\\/", "/")
        ids = list(dict.fromkeys(YOUTUBE_LINK.findall(page)))[:25]
        # Dynamic public agendas may require a browser to render their links.
        # Inspect the resulting DOM only; do not capture media streams.
        browser = shutil.which("google-chrome") or shutil.which("chromium")
        if not ids and browser:
            try:
                with tempfile.TemporaryDirectory() as profile:
                    result = subprocess.run([browser, "--headless", "--no-sandbox",
                        "--disable-dev-shm-usage", "--disable-gpu",
                        "--user-data-dir="+profile, "--dump-dom",
                        "--virtual-time-budget=10000", url],
                        capture_output=True, text=True, timeout=30, check=False)
                    rendered = html.unescape(result.stdout).replace("\\/", "/")
                    ids = list(dict.fromkeys(YOUTUBE_LINK.findall(rendered)))[:25]
            except (OSError, subprocess.TimeoutExpired):
                pass
        print(f"{name}: {len(ids)} enlaces candidatos en página pública")
        return ids
    except Exception as exc:
        print(f"{name}: {type(exc).__name__}; consulta no disponible")
        return []

def inspect_discovered(vid, now):
    try:
        page = fetch("https://www.youtube.com/watch?v="+vid+"&hl=en&gl=ES")
        player = embedded(page, "ytInitialPlayerResponse")
        channel = player.get("videoDetails", {}).get("channelId")
        source = next((s for s in SOURCES if s["id"] == channel), None)
        if source is not None:
            return assess(player, source, vid, now)
    except Exception:
        pass
    return None



SIROKO_PAGES = (
    "https://www.siroko.com/tv/es/en-directo",
    "https://www.siroko.com/tv/esvoley",
)
SIROKO_COMPETITION = re.compile(r"\b(?:SM2|SF2|SVM|SVF|superliga|superleague|super league|liga iberdrola|iberdrola league|copa (?:del rey|de la reina)|supercopa|primera nacional)\b", re.I)
SIROKO_VIDEO = re.compile(r"""href\s*=\s*["']([^"']*/(?:video|live|directo)/[^"'?#\s]+)""", re.I)
SIROKO_PAY = re.compile(r"\b(?:pay.per.view|premium only|subscription required|suscripci[oó]n obligatoria|de pago|comprar acceso)\b", re.I)

def siroko_links(page, base):
    urls = []
    for path in SIROKO_VIDEO.findall(html.unescape(page)):
        url = urllib.parse.urljoin(base, path)
        p = urllib.parse.urlsplit(url)
        if p.scheme != "https" or p.netloc != "www.siroko.com" or not p.path.startswith("/tv/"):
            continue
        if not SIROKO_COMPETITION.search(p.path.replace("-", " ")):
            continue
        urls.append(urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "", "")))
    return list(dict.fromkeys(urls))

def siroko_metadata(page):
    for script in re.finditer(r"""<script\b[^>]*type\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script>""", page, re.I | re.S):
        try:
            yield from walk(json.loads(script.group(1)))
        except ValueError:
            continue

def aware_time(value):
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return t.astimezone(UTC) if t.tzinfo else None
    except (ValueError, AttributeError, TypeError):
        return None

def assess_siroko(page, url, now):
    for obj in siroko_metadata(page):
        types = obj.get("@type", [])
        if "VideoObject" not in ([types] if isinstance(types, str) else types or []):
            continue
        title = html.unescape(str(obj.get("name") or ""))
        if not SIROKO_COMPETITION.search(title) or not MATCH.search(title) or EXCLUDE.search(title):
            continue
        desc = str(obj.get("description") or "")
        if SIROKO_PAY.search(title+" "+desc):
            continue
        publisher = obj.get("publisher") or obj.get("author") or {}
        # Require the official federation identity on the video or its page.
        official = re.search(r"esv[oó]ley|rfevb|federaci[oó]n espa[ñn]ola de voleibol", json.dumps(publisher, ensure_ascii=False), re.I)
        if not official and not re.search(r'href=["\x27](?:https://www\.siroko\.com)?/tv/(?:es/)?esvoley(?:[/"\x27?])', page, re.I):
            continue
        # An official listing is not proof of free playback. Require a
        # positive free-access declaration and explicit live metadata.
        if obj.get("isAccessibleForFree") not in (True, "true", "True"):
            continue
        regions = obj.get("regionsAllowed")
        if regions and "ES" not in re.findall(r"\b[A-Z]{2}\b", json.dumps(regions)):
            continue
        if "ES" in re.findall(r"\b[A-Z]{2}\b", json.dumps(obj.get("ineligibleRegion", []))):
            continue
        events = obj.get("publication") or []
        if isinstance(events, dict):
            events = [events]
        for event in events:
            if not isinstance(event, dict) or event.get("isLiveBroadcast") not in (True, "true", "True"):
                continue
            start = aware_time(event.get("startDate"))
            end = aware_time(event.get("endDate"))
            if not start or not end or end <= now or end <= start or end-start > dt.timedelta(hours=6):
                continue
            if start > now + dt.timedelta(minutes=60):
                continue
            # A scheduled window does not itself establish actual playback.
            # Only alert before start, or with a separate current live flag.
            if start <= now and event.get("isLiveNow") is not True:
                continue
            gender = "Femenino" if re.search(r"SF2|femenin|iberdrola|women", title, re.I) else "Masculino" if re.search(r"SM2|SVM|masculin|\bmen", title, re.I) else "No indicado"
            competition = "Superliga 2" if re.search(r"\b(?:SM2|SF2)\b", title, re.I) else "Liga Iberdrola" if re.search(r"iberdrola", title, re.I) else "Competiciones RFEVB"
            return {"id":"siroko:"+urllib.parse.urlsplit(url).path.split("/")[-1], "url":url, "title":title, "source":"Siroko TV / EsVóley", "country":"España", "competition":competition, "gender":gender, "start":start.isoformat(), "status":"EN DIRECTO" if start <= now else "PRÓXIMO PARTIDO", "access":"Acceso gratuito declarado por la plataforma; disponibilidad territorial no comprobada desde una conexión española."}
    return None

def scan_siroko(now, fresh):
    urls = []
    ok = False
    for base in SIROKO_PAGES:
        try:
            urls.extend(siroko_links(fetch(base), base))
            ok = True
        except Exception as exc:
            print("Siroko TV: agenda no disponible:", type(exc).__name__)
    urls = list(dict.fromkeys(urls))
    urls = [u for u in urls if "siroko:"+urllib.parse.urlsplit(u).path.split("/")[-1] not in fresh][:35]
    def inspect(url):
        try:
            return assess_siroko(fetch(url), url, now)
        except Exception:
            return None
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        matches = [m for m in pool.map(inspect, urls) if m is not None]
    print(f"Siroko TV: {len(urls)} candidatos, {len(matches)} con gratuidad y horario verificables")
    return matches, ok


def main():
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise SystemExit("Faltan secretos TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID")
    if "--test-telegram" in sys.argv:
        telegram("\U0001f3d0 SharkLive Volleyball: prueba de conexión correcta. Los avisos de partidos se publicarán solo cuando se verifiquen retransmisiones públicas gratuitas.", token, chat)
        print("Prueba Telegram enviada")
        return
    now = dt.datetime.now(UTC)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if not isinstance(state, dict):
        raise SystemExit("Estado inválido; se evita publicar duplicados")
    fresh = {k:v for k,v in state.items() if isinstance(v,(int,float)) and now.timestamp()-v < 30*86400}
    successes = 0
    matches = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for items, ok in pool.map(lambda s: scan(s, now), SOURCES):
            matches.extend(items)
            successes += int(ok)
    # Search public discovery pages as a complementary source. A JavaScript
    # agenda may not expose links in HTML; zero results are not evidence of
    # zero matches. Continue checking official YouTube channels independently.
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        groups = list(pool.map(lambda p: discover_page(*p), DISCOVERY_PAGES.items()))
        discovered = list(dict.fromkeys(vid for group in groups for vid in group))
        already_found = {m["id"] for m in matches}
        new_ids = [vid for vid in discovered if vid not in already_found and vid not in fresh][:25]
        for item in pool.map(lambda vid: inspect_discovered(vid, now), new_ids):
            if item is not None:
                matches.append(item)
    siroko_matches, siroko_ok = scan_siroko(now, fresh)
    matches.extend(siroko_matches)
    successes += int(siroko_ok)
    for match in matches:
        if match["id"] in fresh:
            continue
        telegram(message(match), token, chat)
        fresh[match["id"]] = int(now.timestamp())
        STATE.write_text(json.dumps(fresh, sort_keys=True, indent=2)+"\n")
    if fresh != state:
        STATE.write_text(json.dumps(fresh, sort_keys=True, indent=2)+"\n")
    if not successes:
        raise SystemExit("Ninguna fuente pudo consultarse correctamente; no se enviaron enlaces sin verificar")
    print(f"Fuentes directas con respuesta: {successes}/{len(SOURCES)+1}")

if __name__ == "__main__":
    main()

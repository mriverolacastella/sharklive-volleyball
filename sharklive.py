"""SharkLive: publish links, never download or restream video."""
import concurrent.futures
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

def assess(player, source, vid, now):
    details = player.get("videoDetails", {})
    micro = player.get("microformat", {}).get("playerMicroformatRenderer", {})
    broadcast = micro.get("liveBroadcastDetails", {})
    status = player.get("playabilityStatus", {})
    title = details.get("title") or ""
    if details.get("videoId") != vid or details.get("channelId") != source["id"]:
        return None
    if not title or EXCLUDE.search(title) or not MATCH.search(title) or not re.search(source["pattern"], title, re.I):
        return None
    if details.get("isPrivate") or broadcast.get("endTimestamp") or status.get("reason") or micro.get("isFamilySafe") is False:
        return None
    # Public, playable live video only; no speculative alerts for upcoming
    # streams whose free playback has not yet been established.
    if status.get("status") != "OK" or not broadcast.get("isLiveNow") or not details.get("isLive"):
        return None
    if not player.get("streamingData"):
        return None
    countries = micro.get("availableCountries")
    if countries is not None and "ES" not in countries:
        return None
    # Fail closed when Spanish territorial metadata is unavailable.
    if not countries:
        return None
    start = parse_time(broadcast.get("startTimestamp"))
    if not start or start > now or (now-start).total_seconds() > 5*3600:
        return None
    # Reject known paid/premium markers without treating ordinary mentions
    # of subscription in a channel description as proof of a paywall.
    if details.get("isPaid") or micro.get("isPaid") or status.get("requiresPurchase") or status.get("isPlayable") is False:
        return None
    lower = title.lower()
    if re.search(r"feminin|femenin|women|kadın|sultanlar|damen", lower):
        gender = "Femenino"
    elif re.search(r"masculin|\bmen\b|erkek|efeler|herren", lower):
        gender = "Masculino"
    else:
        gender = "No indicado por la fuente"
    return {"id":vid, "title":title, "source":source["name"], "country":source["country"], "competition":source["competition"], "gender":gender, "start":start.isoformat()}

def scan(source, now):
    try:
        ids = candidates(source)
    except Exception as exc:
        print(f"Fuente {source['name']}: {type(exc).__name__}; sin datos verificables")
        return [], False
    matches = []
    errors = 0
    for vid in ids:
        try:
            page = fetch("https://www.youtube.com/watch?v="+vid+"&hl=en&gl=ES")
            match = assess(embedded(page, "ytInitialPlayerResponse"), source, vid, now)
            if match:
                matches.append(match)
        except Exception:
            errors += 1
    print(f"{source['name']}: {len(ids)} candidatos, {len(matches)} válidos, {errors} errores")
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
    return ("\U0001f3d0 SHARKLIVE VOLLEYBALL\n\U0001f534 EN DIRECTO\n\n"+match["title"]+
            "\n\n"+match["country"]+" | "+match["competition"]+"\n"+match["gender"]+
            "\nInicio: "+stamp+" (España)\nAcceso público en YouTube; España incluida en metadatos territoriales."+
            "\nFuente: "+match["source"]+"\n\n\u25b6\ufe0f https://www.youtube.com/watch?v="+match["id"])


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
    print(f"Fuentes con respuesta: {successes}/{len(SOURCES)}")

if __name__ == "__main__":
    main()

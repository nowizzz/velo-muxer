import asyncio
import io
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import aiohttp
from aiohttp import web

SUBDL_API_KEY = os.environ.get("SUBDL_API_KEY", "subdl_JEyS54oZ8FhcRX6mhr1Az09lXUoz-ju4tt8UzNstMCI")
SUBSOURCE_API_KEY = os.environ.get("SUBSOURCE_API_KEY", "sk_3f9fe25d05a2ac93b43e07fc6905241de02ca245b40d6d22a0c2f42563d39c6a")


def decode_arabic(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1256", "iso-8859-6"):
        try:
            return raw.decode(enc).replace("\r\n", "\n")
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_srt_ms(text: str) -> List[Tuple[int, int, str]]:
    pat = re.compile(
        r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*\n(.*?)(?=\n\s*\n|\Z)",
        re.DOTALL,
    )
    blocks = []
    for m in pat.finditer(text):
        h1, m1, s1, ms1, h2, m2, s2, ms2, body = m.groups()
        st = ((int(h1) * 3600 + int(m1) * 60 + int(s1)) * 1000) + int(ms1)
        en = ((int(h2) * 3600 + int(m2) * 60 + int(s2)) * 1000) + int(ms2)
        clean = re.sub(r"<[^>]+>", "", body).strip()
        if clean:
            blocks.append((st, en, clean))
    return blocks


def shift_srt(srt_text: str, offset_ms: int, scale: float = 1.0) -> str:
    def _ms_to_ts(ms: int) -> str:
        ms = max(0, int(round(ms)))
        h, rem = divmod(ms, 3600000)
        m, rem = divmod(rem, 60000)
        s, mmm = divmod(rem, 1000)
        return f"{h:02}:{m:02}:{s:02},{mmm:03}"

    def _repl(m):
        h, mi, s, ms = map(int, m.groups())
        orig = (h * 3600 + mi * 60 + s) * 1000 + ms
        return _ms_to_ts((orig * scale) + offset_ms)

    return re.sub(r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})", _repl, srt_text)


def sync_against_english(ar_text: str, en_text: str) -> str:
    ar_b = parse_srt_ms(ar_text)
    en_b = parse_srt_ms(en_text)
    if len(ar_b) < 5 or len(en_b) < 5:
        return ar_text
    spam = ("subdl", "subsource", "opensubtitles", "subscene", "ترجمة", "تعديل", "مزامنة", "www.", "http")
    v_ar = [b for b in ar_b if not any(k in b[2].lower() for k in spam)] or ar_b
    v_en = [b for b in en_b if not any(k in b[2].lower() for k in spam)] or en_b

    ar_s, ar_e = v_ar[min(2, len(v_ar) - 1)][0], v_ar[max(0, len(v_ar) - 3)][0]
    en_s, en_e = v_en[min(2, len(v_en) - 1)][0], v_en[max(0, len(v_en) - 3)][0]

    scale = 1.0
    if (ar_e - ar_s) > 60000 and (en_e - en_s) > 60000:
        ratio = (en_e - en_s) / (ar_e - ar_s)
        if 0.92 <= ratio <= 1.08 and abs(ratio - 1.0) > 0.0012:
            scale = ratio
    offset = int(round(en_s - (ar_s * scale)))
    if abs(offset) > 80 or scale != 1.0:
        return shift_srt(ar_text, offset, scale)
    return ar_text


def score_match(rel: str, grp: str, fname: str, prov: str) -> Tuple[int, bool]:
    sc = 10 if prov == "Subsource" else 6
    r_up, v_up = (rel or "").upper(), (fname or "").upper()
    eg = bool(grp and grp.upper() in r_up)
    if eg:
        sc += 150
    sm = False
    for tag in ("WEB-DL", "WEBRIP", "BLURAY", "REMUX", "HDTV"):
        if tag in v_up and tag in r_up:
            sc += 45
            sm = True
    for q in ("2160P", "1080P", "720P"):
        if q in v_up and q in r_up:
            sc += 15
    return sc, (eg and sm)


async def fetch_synced_srt(
    session: aiohttp.ClientSession,
    imdb_id: str,
    season: Optional[int],
    episode: Optional[int],
    grp: str,
    fname: str,
) -> Optional[str]:
    async def subdl(lang: str) -> List[Dict]:
        params = {
            "api_key": SUBDL_API_KEY,
            "imdb_id": imdb_id,
            "languages": lang.upper(),
            "subs_per_page": 30,
        }
        if season:
            params["season_number"] = season
        if episode:
            params["episode_number"] = episode
        try:
            async with session.get("https://api.subdl.com/api/v1/subtitles", params=params, timeout=12) as r:
                d = await r.json()
                out = []
                for s in d.get("subtitles", []):
                    rel = s.get("release_name", s.get("name", ""))
                    if episode:
                        m = re.search(r"[Ss](\d{1,2})[Ee](\d{1,3})", rel)
                        if m and (int(m.group(1)) != season or int(m.group(2)) != episode):
                            continue
                    u = s.get("url", "")
                    if u and not u.startswith("http"):
                        u = f"https://dl.subdl.com{u}"
                    out.append({"provider": "Subdl", "release": rel, "url": u})
                return out
        except Exception:
            return []

    async def subsource(lang: str) -> List[Dict]:
        t_lang = "arabic" if lang == "ar" else "english"
        headers = {"X-API-Key": SUBSOURCE_API_KEY, "Content-Type": "application/json"}
        try:
            async with session.post(
                "https://api.subsource.net/api/searchMovie",
                headers=headers,
                json={"query": imdb_id},
                timeout=12,
            ) as r:
                found = (await r.json()).get("found", [])
                if not found:
                    return []
                link_name = found[0].get("linkName")
            payload = {"movieName": link_name, "langs": [t_lang]}
            if season:
                payload["season"] = f"season-{season}"
            async with session.post(
                "https://api.subsource.net/api/getMovie",
                headers=headers,
                json=payload,
                timeout=12,
            ) as r:
                out = []
                for s in (await r.json()).get("subs", []):
                    rel = s.get("releaseName", "")
                    if episode:
                        m = re.search(r"[Ss](\d{1,2})[Ee](\d{1,3})", rel)
                        if m and (int(m.group(1)) != season or int(m.group(2)) != episode):
                            continue
                    out.append({
                        "provider": "Subsource",
                        "release": rel,
                        "sub_id": s.get("subId"),
                        "movie": link_name,
                        "t_lang": t_lang,
                    })
                return out
        except Exception:
            return []

    async def dl_cand(cand: Dict) -> Optional[str]:
        zbytes = None
        try:
            if cand["provider"] == "Subdl":
                async with session.get(cand["url"], timeout=12) as r:
                    if r.status == 200:
                        zbytes = await r.read()
            else:
                headers = {"X-API-Key": SUBSOURCE_API_KEY, "Content-Type": "application/json"}
                async with session.post(
                    "https://api.subsource.net/api/downloadSub",
                    headers=headers,
                    json={"movie": cand["movie"], "lang": cand["t_lang"], "id": cand["sub_id"]},
                    timeout=12,
                ) as r:
                    if r.status == 200:
                        zbytes = await r.read()
        except Exception:
            return None
        if not zbytes:
            return None
        try:
            with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
                srts = [n for n in zf.namelist() if n.lower().endswith((".srt", ".ass", ".vtt"))]
                if not srts:
                    return None
                if episode and len(srts) > 1:
                    ep_m = [n for n in srts if re.search(rf"E0?{episode}(?!\d)", Path(n).name, flags=re.I)]
                    if ep_m:
                        return decode_arabic(zf.read(ep_m[0]))
                return decode_arabic(zf.read(srts[0]))
        except zipfile.BadZipFile:
            return decode_arabic(zbytes)

    ar1, ar2, en1 = await asyncio.gather(subdl("ar"), subsource("ar"), subdl("en"))
    ar_all = [(score_match(s["release"], grp, fname, s["provider"]), s) for s in (ar1 + ar2)]
    ar_all.sort(key=lambda x: x[0][0], reverse=True)

    ar_text, is_exact = None, False
    for (_, ex), cand in ar_all[:4]:
        txt = await dl_cand(cand)
        if txt and len(txt.strip()) > 60:
            ar_text, is_exact = txt, ex
            break

    if not ar_text:
        return None

    if not is_exact and en1:
        en1.sort(key=lambda s: score_match(s["release"], grp, fname, "Subdl")[0], reverse=True)
        en_txt = await dl_cand(en1[0])
        if en_txt and len(en_txt.strip()) > 60:
            ar_text = sync_against_english(ar_text, en_txt)

    return ar_text


async def health(request: web.Request):
    return web.Response(text="OK", status=200)


async def mux_stream(request: web.Request):
    video_url = request.query.get("video", "").strip()
    imdb_id = request.query.get("imdb", "").strip()
    s_raw = request.query.get("s", "").strip()
    e_raw = request.query.get("e", "").strip()
    grp = request.query.get("grp", "").strip()
    fname = request.query.get("fn", "").strip()

    if not video_url:
        return web.Response(text="Missing ?video=", status=400)
    if not imdb_id or not shutil.which("ffmpeg"):
        raise web.HTTPFound(video_url)

    season = int(s_raw) if s_raw.isdigit() else None
    episode = int(e_raw) if e_raw.isdigit() else None

    srt_text = await fetch_synced_srt(request.app["session"], imdb_id, season, episode, grp, fname)
    if not srt_text:
        raise web.HTTPFound(video_url)

    fd, temp_file = tempfile.mkstemp(suffix=".srt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(srt_text)

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-user_agent",
        "Mozilla/5.0",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "5",
        "-i",
        video_url,
        "-sub_charenc",
        "UTF-8",
        "-i",
        temp_file,
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-map",
        "1:0",
        "-c:v",
        "copy",
        "-c:a",
        "copy",
        "-c:s",
        "srt",
        "-metadata:s:s:0",
        "language=ara",
        "-metadata:s:s:0",
        "title=Arabic (Velo Synced)",
        "-disposition:s:0",
        "default",
        "-f",
        "matroska",
        "pipe:1",
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "video/x-matroska",
            "Cache-Control": "no-cache",
            "Access-Control-Allow-Origin": "*",
        },
    )
    await resp.prepare(request)

    try:
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            await resp.write(chunk)
    except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
        pass
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
        if os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except Exception:
                pass
    return resp


async def on_startup(app: web.Application):
    app["session"] = aiohttp.ClientSession()


async def on_cleanup(app: web.Application):
    await app["session"].close()


app = web.Application()
app.on_startup.append(on_startup)
app.on_cleanup.append(on_cleanup)
app.router.add_get("/", health)
app.router.add_get("/mux", mux_stream)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))

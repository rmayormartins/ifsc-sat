#!/usr/bin/env python3
"""Coletor do ifsc-sat.

Le satellites.json, consulta a SatNOGS Network (e o SatNOGS DB, se houver
token), baixa os quadros demodulados e grava data/<norad>.json para o
dashboard estatico. So usa a biblioteca padrao do Python.

Variaveis de ambiente opcionais:
  SATNOGS_DB_TOKEN  token pessoal do db.satnogs.org (Settings / API Token)
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
NET = "https://network.satnogs.org/api"
DB = "https://db.satnogs.org/api"
UA = "ifsc-sat-collector/1.0 (+github pages dashboard)"
SKIP_EXT = re.compile(r"\.(png|jpe?g|gif|ogg|webp)(\?|$)", re.I)
TS_RX = re.compile(r"(\d{4}-\d{2}-\d{2})T(\d{2})-(\d{2})-(\d{2})")


def note(level, msg):
    """Imprime e gera anotacao visivel no resumo da execucao do GitHub Actions."""
    print(f"::{level}::{msg}" if os.environ.get("GITHUB_ACTIONS") else f"[{level}] {msg}", flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"- **{level}**: {msg}\n")


def explain(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code} {e.reason}"
    if isinstance(e, urllib.error.URLError):
        return f"sem conexao ({e.reason})"
    if isinstance(e, TimeoutError):
        return "tempo esgotado"
    return f"{type(e).__name__}: {e}"


class Throttled(RuntimeError):
    """O SatNOGS pediu uma pausa longa (HTTP 429). A coleta para e continua na proxima execucao."""


PAUSED = {}  # servidor -> mensagem; evita insistir no mesmo servidor durante a execucao


def http(url, headers=None, binary=False, tries=3, timeout=90):
    """GET com espera educada em 429/5xx. Retorna (corpo, cabecalhos)."""
    host = urllib.parse.urlsplit(url).netloc
    if host in PAUSED:
        raise Throttled(PAUSED[host])
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                return (body if binary else body.decode("utf-8")), r.headers
        except urllib.error.HTTPError as e:
            if e.code == 429 and int(e.headers.get("Retry-After") or 0) > 120:
                PAUSED[host] = f"{host} limitou os pedidos, liberado em {e.headers.get('Retry-After')} s"
                raise Throttled(PAUSED[host]) from e
            if e.code in (429, 500, 502, 503, 504) and attempt < tries - 1:
                wait = int(e.headers.get("Retry-After") or 0) or 5 * (attempt + 1)
                print(f"  HTTP {e.code}, esperando {wait}s", flush=True)
                time.sleep(min(wait, 120))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < tries - 1:
                time.sleep(3 * (attempt + 1))
                continue
            raise
    raise RuntimeError("sem resposta: " + url)


def next_link(headers):
    m = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("Link") or "")
    return m.group(1) if m else None


def frame_time(url, fallback):
    m = TS_RX.search(url)
    if m:
        return f"{m.group(1)}T{m.group(2)}:{m.group(3)}:{m.group(4)}Z"
    return fallback


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def sat_id_of(norad):
    """Identificador SatNOGS (sat_id) do satelite, usado como filtro alternativo."""
    try:
        body, _ = http(f"{DB}/satellites/?format=json&norad_cat_id={norad}", tries=2)
        for s in json.loads(body):
            if s.get("norad_cat_id") == norad and s.get("sat_id"):
                return s["sat_id"]
    except Exception as e:
        print(f"  sat_id indisponivel: {explain(e)}", flush=True)
    return None


GOOD_KEY = {}  # filtro que ja funcionou nesta execucao: pagina vazia com ele e resposta confiavel


def first_page(norad, cfg):
    """Descobre qual filtro de satelite a Network API respeita.

    A API ignora em silencio parametros que nao conhece e devolve observacoes
    de qualquer satelite. Por isso cada candidato so e aceito se TODAS as
    observacoes devolvidas forem do NORAD pedido.
    """
    base = {"format": "json"}
    if cfg.get("only_good", True):
        base["status"] = "good"
    if cfg.get("station"):
        base["ground_station"] = cfg["station"]
    if cfg.get("days"):
        since = datetime.now(timezone.utc) - timedelta(days=int(cfg["days"]))
        base["start"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    candidates = [("norad_cat_id", norad), ("satellite__norad_cat_id", norad), ("norad", norad)]
    empty, ignored = None, []
    for i in range(4):
        if i == 3:
            sid = sat_id_of(norad)
            if not sid:
                break
            key, val = "sat_id", sid
        else:
            key, val = candidates[i]
        url = f"{NET}/observations/?{urllib.parse.urlencode({**base, key: val})}"
        body, headers = http(url)
        page = json.loads(body)
        page = page if isinstance(page, list) else page.get("results", [])
        got = {o.get("norad_cat_id") for o in page}
        if page and got == {norad}:
            GOOD_KEY["key"] = key
            print(f"  filtro aceito: {key} ({len(page)} observacoes na 1a pagina)", flush=True)
            return page, headers
        if not page:
            empty = (page, headers)
            if GOOD_KEY.get("key") == key:
                return empty
            print(f"  filtro {key}: pagina vazia", flush=True)
        else:
            ignored.append(key)
            print(f"  filtro {key}: ignorado pela API (veio NORAD {sorted(x for x in got if x)[:5]})", flush=True)
        time.sleep(0.5)
    if empty:
        return empty
    raise RuntimeError("a API ignorou os filtros de satelite testados: " + ", ".join(ignored))


IMG_EXT = re.compile(r"\.(png|jpe?g|gif|webp)(\?|$)", re.I)


def product(o):
    """Produtos de uma observacao (imagens da estacao, waterfall, audio) para a secao DECODE_ESPECIAL."""
    img, nfr = [], 0
    for d in o.get("demoddata") or []:
        u = d.get("payload_demod")
        if not u:
            continue
        if IMG_EXT.search(u):
            img.append(u)
        else:
            nfr += 1
    p = {"id": o.get("id"), "t": o.get("start"), "gs": o.get("ground_station"), "station": o.get("station_name") or "",
         "mode": o.get("transmitter_mode") or "", "desc": o.get("transmitter_description") or "",
         "freq": o.get("observation_frequency") or o.get("transmitter_downlink_low"),
         "wf": o.get("waterfall"), "audio": o.get("payload"), "arch": o.get("archive_url"), "img": img[:6], "nfr": nfr}
    return p if p["id"] and (p["wf"] or p["audio"] or p["img"]) else None


def collect_network(norad, cfg, done_obs):
    """Lista observacoes do satelite, guarda os produtos e baixa os quadros das que ainda nao foram vistas."""
    frames, pages, seen, prods, ledger = [], 0, [], [], []
    budget = int(cfg.get("max_fetch", 1500))  # limite por execucao; o do painel (max_frames) nao descarta mais nada
    settle = (datetime.now(timezone.utc) - timedelta(hours=float(cfg.get("settle_hours", 6)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    page, headers = first_page(norad, cfg)
    while page and len(frames) < budget:
        pages += 1
        for obs in page:
            oid = obs.get("id")
            if obs.get("norad_cat_id") != norad:
                continue
            prod = product(obs)
            if prod:
                prods.append(prod)
            if oid in done_obs:
                continue
            ok, got = True, 0
            pub = sum(1 for d in obs.get("demoddata") or [] if d.get("payload_demod") and not SKIP_EXT.search(d["payload_demod"]))
            for item in obs.get("demoddata") or []:
                furl = item.get("payload_demod")
                if not furl or SKIP_EXT.search(furl):
                    continue
                if len(frames) >= budget:
                    ok = False
                    break
                try:
                    raw, _ = http(furl, binary=True)
                    got += 1
                except Exception as e:  # um quadro ruim nao derruba a coleta
                    print(f"  quadro falhou ({explain(e)}): {furl}", flush=True)
                    ok = False
                    continue
                if raw:
                    frames.append({
                        "t": frame_time(furl, obs.get("start")),
                        "hex": raw.hex(),
                        "obs": oid,
                        "gs": obs.get("ground_station"),
                        "station": obs.get("station_name") or "",
                        "src": "net",
                    })
                time.sleep(0.05)
            # so da a observacao por lida depois de "settle_hours": a estacao pode publicar quadros com atraso
            final = ok and obs.get("status") != "future" and (obs.get("end") or obs.get("start") or "") < settle
            if final:
                seen.append(oid)
            ledger.append({"obs": oid, "t": obs.get("start"), "gs": obs.get("ground_station"), "mode": obs.get("transmitter_mode") or "",
                           "published": pub, "read": got, "final": final})
        url = next_link(headers)
        if not url or pages >= int(cfg.get("max_pages", 6)):
            break
        time.sleep(0.5)
        try:
            body, headers = http(url)
        except Throttled as e:  # guarda o que ja veio
            note("warning", f"{norad}: {e}")
            break
        page = json.loads(body)
        page = page if isinstance(page, list) else page.get("results", [])
    return frames, seen, prods, ledger


def frame_urls(obs):
    return [d["payload_demod"] for d in obs.get("demoddata") or [] if d.get("payload_demod") and not SKIP_EXT.search(d["payload_demod"])]


def read_done(norad):
    """Observacoes que o registro em data/log/ ja da por lidas."""
    folder, out = os.path.join(DATA, "log"), set()
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        if name.startswith(f"{norad}-obs-"):
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                out |= {r["obs"] for r in map(json.loads, f) if r.get("final")}
    return out


def collect_history(cfg, sats, now, deadline):
    """Baixa o passado que ja esta no SatNOGS. Devolve True quando terminou.

    Uma pagina por satelite em cada rodada: se o limite de pedidos chegar no meio, a amostra
    continua equilibrada. O estado fica em data/log/historico.json e a proxima execucao continua dali.
    """
    h = cfg.get("history") or {}
    if not h:
        return True
    path = os.path.join(DATA, "log", "historico.json")
    state = load(path, None)
    if not state:
        since = datetime.now(timezone.utc) - timedelta(days=int(h.get("days", 30)))
        state = {"from": since.strftime("%Y-%m-%dT%H:%M:%SZ"), "until": now, "done": False, "sats": {}}
    if state.get("done"):
        return True
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pages_max, per_obs = int(h.get("pages", 4)), int(h.get("frames_per_obs", 60))
    total_obs = total_fr = 0

    def grab(job):
        o, u = job
        try:
            raw, _ = http(u, binary=True, timeout=40)
        except Exception as e:
            print(f"  quadro falhou ({explain(e)}): {u}", flush=True)
            return None
        return {"t": frame_time(u, o.get("start")), "hex": raw.hex(), "obs": o["id"], "gs": o.get("ground_station"),
                "station": o.get("station_name") or "", "src": "net"} if raw else None

    with ThreadPoolExecutor(6) as pool:
        for turn in range(pages_max):
            for sat in sats:
                n = sat["norad"]
                s = state["sats"].setdefault(str(n), {"pages": 0, "next": None, "end": False, "obs": 0, "frames": 0})
                if s["end"] or s["pages"] > turn:
                    continue
                if time.time() > deadline:
                    print("historico: tempo desta execucao acabou, continua na proxima", flush=True)
                    return False
                url = s["next"] or f"{NET}/observations/?" + urllib.parse.urlencode(
                    {"format": "json", "status": "good", "start": state["from"], "end": state["until"], "norad_cat_id": n})
                try:
                    body, headers = http(url)
                except Throttled as e:
                    note("notice", f"historico: {e}. {total_obs} observacoes e {total_fr} quadros nesta execucao; rode de novo depois disso")
                    return False
                except Exception as e:
                    note("warning", f"historico {n}: {explain(e)}")
                    s["errors"] = s.get("errors", 0) + 1
                    s["end"] = s["errors"] >= 3
                    continue
                page = json.loads(body)
                page = page if isinstance(page, list) else page.get("results", [])
                if any(o.get("norad_cat_id") != n for o in page):
                    note("warning", f"historico {n}: a API devolveu observacoes de outro satelite, nada foi gravado")
                    s["end"] = True
                    continue
                jobs, ledger = [], []
                for o in page:
                    us = frame_urls(o)
                    pick = us if len(us) <= per_obs else [us[i * len(us) // per_obs] for i in range(per_obs)]
                    jobs += [(o, u) for u in pick]
                    ledger.append({"obs": o["id"], "t": o.get("start"), "gs": o.get("ground_station"), "mode": o.get("transmitter_mode") or "",
                                   "published": len(us), "read": len(pick), "final": True,
                                   "station": o.get("station_name") or "", "el": o.get("max_altitude"), "baud": o.get("transmitter_baud"),
                                   "audio": o.get("payload"), "wf": bool(o.get("waterfall")),
                                   "img": sum(1 for d in o.get("demoddata") or [] if IMG_EXT.search(d.get("payload_demod") or ""))})
                frames = [f for f in pool.map(grab, jobs) if f]
                got = {}
                for f in frames:
                    got[f["obs"]] = got.get(f["obs"], 0) + 1
                for r in ledger:
                    r["read"] = got.get(r["obs"], 0)
                archive(n, now, frames, ledger)
                s["pages"] += 1
                s["next"] = next_link(headers)
                s["end"] = not s["next"] or s["pages"] >= pages_max
                s["obs"] += len(page)
                s["frames"] += len(frames)
                total_obs += len(page)
                total_fr += len(frames)
                print(f"historico {sat.get('name') or n}: pagina {s['pages']}, {len(page)} observacoes, {len(frames)} quadros", flush=True)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(state, f, indent=1)
                time.sleep(0.4)
    state["done"] = all(s["end"] for s in state["sats"].values())
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)
    note("notice", f"historico: {total_obs} observacoes e {total_fr} quadros nesta execucao" + ("; terminou" if state["done"] else ""))
    return state["done"]


def archive(norad, now, frames, ledger):
    """Acrescenta em data/log/ (JSON Lines, um arquivo por mes) sem apagar nada. E o registro para analise."""
    folder = os.path.join(DATA, "log")
    os.makedirs(folder, exist_ok=True)

    def append(name, rows, key):
        by_month = {}
        for r in rows:
            by_month.setdefault((r.get("t") or now)[:7], []).append(r)
        added = 0
        for month, items in by_month.items():
            path = os.path.join(folder, f"{norad}-{name}-{month}.jsonl")
            have = set()
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    have = {key(json.loads(line)) for line in f if line.strip()}
            with open(path, "a", encoding="utf-8") as f:
                for r in items:
                    if key(r) not in have:
                        have.add(key(r))
                        f.write(json.dumps({**r, "got": now}, separators=(",", ":"), ensure_ascii=False) + "\n")
                        added += 1
        return added

    n = append("frames", frames, lambda r: (r["t"], r["hex"], r.get("gs")))
    append("obs", ledger, lambda r: (r["obs"], r["published"], r["read"], r["final"]))
    return n


def collect_db(norad, token, budget):
    url = f"{DB}/telemetry/?format=json&satellite={norad}"
    frames = []
    while url and len(frames) < budget:
        body, _ = http(url, headers={"Authorization": "Token " + token})
        j = json.loads(body)
        rows = j.get("results", []) if isinstance(j, dict) else j
        if not rows:
            break
        for r in rows:
            if r.get("frame"):
                frames.append({
                    "t": r.get("timestamp"),
                    "hex": r["frame"].lower(),
                    "obs": r.get("observation_id"),
                    "gs": r.get("station_id"),
                    "station": r.get("observer") or "",
                    "src": "db",
                })
        url = j.get("next") if isinstance(j, dict) else None
        time.sleep(0.5)
    return frames


def collect_stations(now):
    """Grava data/stations.json (id -> nome, pais) no maximo uma vez por dia."""
    path = os.path.join(DATA, "stations.json")
    old = load(path, {})
    try:
        age = datetime.now(timezone.utc) - datetime.strptime(old["updated"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if old.get("stations") and age < timedelta(hours=24):
            print(f"estacoes: cache de {old['updated']} ainda valido", flush=True)
            return
    except (KeyError, ValueError):
        pass
    rows, url, pages = [], f"{NET}/stations/?format=json", 0
    while url and pages < 400:
        body, headers = http(url)
        page = json.loads(body)
        page = page if isinstance(page, list) else page.get("results", [])
        pages += 1
        for s in page:
            if s.get("id") is not None and s.get("lat") is not None and s.get("lng") is not None:
                rows.append((s["id"], s.get("name") or "", float(s["lat"]), float(s["lng"]), s.get("status") or ""))
        url = next_link(headers)
        if url:
            time.sleep(0.3)
    if not rows:
        raise RuntimeError("lista de estacoes vazia")
    codes = [""] * len(rows)
    try:
        import reverse_geocoder  # pacote opcional, instalado pelo workflow
        found = reverse_geocoder.search([(r[2], r[3]) for r in rows], mode=1, verbose=False)
        codes = [f.get("cc", "") for f in found]
    except Exception as e:
        note("warning", f"pais das estacoes indisponivel: {explain(e)}")
    out = {str(r[0]): {"n": r[1], "cc": c, "st": r[4]} for r, c in zip(rows, codes)}
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"updated": now, "stations": out}, f, separators=(",", ":"), ensure_ascii=False)
    print(f"estacoes: {len(out)} em {pages} paginas, {len(set(codes) - {''})} paises", flush=True)


def tle_name(t0):
    t0 = (t0 or "").strip()
    return t0[2:] if t0.startswith("0 ") else t0


def collect_tle(now, norads):
    """Grava data/tle.json (TLEs para passagens e Doppler no painel), no maximo a cada 12 h.

    Fonte principal: SatNOGS DB. Satelites do satellites.json que faltarem vem do Celestrak.
    """
    path = os.path.join(DATA, "tle.json")
    old = load(path, {})
    try:
        age = datetime.now(timezone.utc) - datetime.strptime(old["updated"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if old.get("tle") and age < timedelta(hours=12):
            print(f"TLE: cache de {old['updated']} ainda valido", flush=True)
            return
    except (KeyError, ValueError):
        pass
    out, url, pages = {}, f"{DB}/tle/?format=json", 0
    try:
        while url and pages < 50:
            body, _ = http(url, timeout=120)
            j = json.loads(body)
            rows = j if isinstance(j, list) else j.get("results", [])
            for t in rows:
                n = t.get("norad_cat_id")
                if n and t.get("tle1") and t.get("tle2"):
                    out[str(n)] = [tle_name(t.get("tle0")), t["tle1"].strip(), t["tle2"].strip(), "SatNOGS DB" + (" (" + t["tle_source"] + ")" if t.get("tle_source") else "")]
            url = j.get("next") if isinstance(j, dict) else None
            pages += 1
    except Exception as e:
        note("warning", f"TLE do SatNOGS DB falhou: {explain(e)}")
    for n in norads:
        if str(n) in out:
            continue
        try:
            body, _ = http(f"https://celestrak.org/NORAD/elements/gp.php?CATNR={n}&FORMAT=TLE", tries=2, timeout=40)
            ls = [x.strip() for x in body.splitlines() if x.strip()]
            i = next((k for k, x in enumerate(ls) if x.startswith("1 ")), -1)
            if i >= 0 and i + 1 < len(ls) and ls[i + 1].startswith("2 "):
                out[str(n)] = [ls[i - 1] if i > 0 else "", ls[i], ls[i + 1], "Celestrak"]
            time.sleep(0.3)
        except Exception as e:
            print(f"  TLE Celestrak {n}: {explain(e)}", flush=True)
    if not out:
        raise RuntimeError("nenhuma TLE obtida")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"updated": now, "tle": out}, f, separators=(",", ":"), ensure_ascii=False)
    print(f"TLE: {len(out)} satelites", flush=True)


STATION_KEYS = ("id", "name", "lat", "lng", "altitude", "min_horizon", "qthlocator", "antenna", "created", "last_seen",
                "observations", "future_observations", "client_version", "success_rate", "is_connected", "is_available",
                "testing", "status")


def station_item(o):
    """Observacao resumida para a secao ESTACAO_IFSC do painel (os mesmos campos que a pagina monta ao vivo)."""
    urls = [d.get("payload_demod") for d in o.get("demoddata") or [] if d.get("payload_demod")]
    frames = [u for u in urls if not SKIP_EXT.search(u)]
    return {"id": o.get("id"), "t": o.get("start"), "end": o.get("end"), "gs": o.get("ground_station"),
            "station": o.get("station_name") or "", "norad": o.get("norad_cat_id"), "tle": tle_name(o.get("tle0")),
            "mode": o.get("transmitter_mode") or "", "desc": o.get("transmitter_description") or "",
            "freq": o.get("observation_frequency") or o.get("transmitter_downlink_low"), "el": o.get("max_altitude"),
            "status": o.get("status") or "unknown", "wf": o.get("waterfall"), "audio": o.get("payload"),
            "arch": o.get("archive_url"), "img": [u for u in urls if IMG_EXT.search(u)][:6], "fr": frames[:40], "nfr": len(frames)}


def collect_my_station(now, sid):
    """Grava data/station.json: situacao, agenda de 12 h e observacoes recentes da estacao do site (campo my_station)."""
    body, _ = http(f"{NET}/stations/{sid}/?format=json")
    st = json.loads(body)
    st = st[0] if isinstance(st, list) else st
    later = (datetime.now(timezone.utc) + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = {}
    for window in ({"start": now, "end": later}, {"end": now}):
        url, pages = f"{NET}/observations/?{urllib.parse.urlencode({'format': 'json', 'ground_station': sid, **window})}", 0
        while url and pages < 3:
            body, headers = http(url)
            page = json.loads(body)
            page = page if isinstance(page, list) else page.get("results", [])
            for o in page:
                if o.get("ground_station") == sid and o.get("id"):  # a API ignora em silencio filtros que nao conhece
                    rows[o["id"]] = station_item(o)
            pages += 1
            url = next_link(headers)
            time.sleep(0.4)
    out = {"id": sid, "station": {k: st.get(k) for k in STATION_KEYS},
           "obs": sorted(rows.values(), key=lambda p: p["t"] or "", reverse=True)}
    path = os.path.join(DATA, "station.json")
    old = load(path, {})
    if {k: old.get(k) for k in out} != out:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"updated": now, **out}, f, separators=(",", ":"), ensure_ascii=False)
    print(f"estacao {sid} ({st.get('name')}): {st.get('status')}, {len(rows)} observacoes", flush=True)


def main():
    cfg = load(os.path.join(ROOT, "satellites.json"), None)
    if not cfg:
        sys.exit("satellites.json ausente ou invalido")
    os.makedirs(DATA, exist_ok=True)
    token = os.environ.get("SATNOGS_DB_TOKEN", "").strip()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index, errors, reasons = [], 0, []
    for label, probe in (("Network", f"{NET}/stations/?format=json&id=1"), ("DB", f"{DB}/modes/?format=json")):
        t0 = time.time()
        try:
            http(probe, tries=1, timeout=30)
            print(f"sonda {label}: OK em {time.time() - t0:.1f}s", flush=True)
        except Exception as e:
            note("warning", f"sonda SatNOGS {label} falhou em {time.time() - t0:.0f}s: {explain(e)}")
    sats = [s for s in cfg.get("satellites", []) if s.get("norad")]
    begin = time.time()
    ready = True
    try:
        ready = collect_history(cfg, sats, now, begin + 60 * float(cfg.get("history_minutes", 14)))
    except Exception as e:
        note("warning", f"historico falhou: {explain(e)}")
    turn = int(time.time() // 3600) % len(sats) if sats else 0  # reveza a ordem, para o limite de pedidos nao punir sempre os mesmos
    for sat in sats[turn:] + sats[:turn]:
        norad, name = sat.get("norad"), sat.get("name") or str(sat.get("norad"))
        if not norad:
            continue
        path = os.path.join(DATA, f"{norad}.json")
        old = load(path, {})
        if old.get("schema") != 2:  # caches antigos podiam misturar satelites
            old = {}
        frames = old.get("frames", [])
        done = set(old.get("obs_done", [])) | read_done(norad)
        print(f"{name} ({norad}): {len(frames)} quadros em cache", flush=True)
        new, seen, prods, ledger = [], [], [], []
        try:
            if not ready:
                raise Throttled("historico em andamento, a coleta normal volta depois dele")
            if time.time() - begin > 60 * float(cfg.get("run_minutes", 16)):
                raise Throttled("tempo desta execucao acabou")
            scfg = {**cfg, **{k: v for k, v in sat.items() if k in ("days", "station", "max_frames", "max_fetch", "max_pages", "only_good")}}
            new, seen, prods, ledger = collect_network(norad, scfg, done)
            print(f"  network: {len(new)} quadros novos em {len(seen)} observacoes, {len(prods)} com imagem, waterfall ou audio", flush=True)
        except Throttled as e:
            print(f"  adiado: {e}", flush=True)
        except Exception as e:
            errors += 1
            reasons.append(f"{name}: Network {explain(e)}")
            note("warning", f"{name} ({norad}): Network API falhou: {explain(e)}")
        if token:
            try:
                dbf = collect_db(norad, token, int(cfg.get("max_frames", 400)))
                print(f"  db: {len(dbf)} quadros", flush=True)
                new += dbf
            except Exception as e:
                errors += 1
                note("warning", f"{name} ({norad}): DB falhou: {explain(e)}")
        logdir = os.path.join(DATA, "log")
        first = not os.path.isdir(logdir) or not any(x.startswith(f"{norad}-frames") for x in os.listdir(logdir))
        added = archive(norad, now, frames + new if first else new, ledger)  # na estreia, leva tambem o cache atual
        print(f"  arquivo: {added} quadros acrescentados em data/log/", flush=True)
        merged = {}
        for f in frames + new:
            if f.get("hex") and f.get("t"):
                merged[(f["t"], f["hex"], f.get("gs"))] = f
        frames = sorted(merged.values(), key=lambda f: f["t"])[-int(cfg.get("max_frames", 400)):]
        obs = {p["id"]: p for p in old.get("obs", []) if p.get("id")}
        for p in prods:
            obs[p["id"]] = p
        obs_list = sorted(obs.values(), key=lambda p: p.get("t") or "", reverse=True)[:int(cfg.get("max_obs", 60))]
        changed = len(frames) != len(old.get("frames", [])) or bool(new) or obs_list != old.get("obs", [])
        out = {
            "schema": 2,
            "norad": norad,
            "name": name,
            "updated": now if changed else old.get("updated", now),
            "frames": frames,
            "obs_done": sorted(done | set(seen))[-3000:],
            "obs": obs_list,
        }
        if changed or not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                json.dump(out, f, separators=(",", ":"))
        index.append({"norad": norad, "name": name, "frames": len(frames), "obs": len(obs_list),
                      "last": frames[-1]["t"] if frames else None, "updated": out["updated"]})
    # catalogo para a busca do dashboard quando o navegador bloqueia o SatNOGS DB
    try:
        body, _ = http(f"{DB}/satellites/?format=json")
        items = [{"n": s["norad_cat_id"], "name": s.get("name") or "", "alt": s.get("names") or "",
                  "st": s.get("status") or "",
                  "dec": [t["decoder"] for t in (s.get("telemetries") or []) if t.get("decoder")]}
                 for s in json.loads(body) if s.get("norad_cat_id")]
        try:  # transmissores ativos por satelite, para o filtro "ativos" do painel
            tbody, _ = http(f"{DB}/transmitters/?format=json&alive=true&status=active", timeout=120)
            count = {}
            for t in json.loads(tbody):
                if t.get("alive") and t.get("status", "active") == "active" and t.get("downlink_low"):
                    count[t.get("norad_cat_id")] = count.get(t.get("norad_cat_id"), 0) + 1
            if count:
                for it in items:
                    it["tx"] = count.get(it["n"], 0)
            print(f"transmissores ativos: {sum(count.values())} em {len(count)} satelites", flush=True)
        except Exception as e:
            note("warning", f"lista de transmissores falhou: {explain(e)}")
        cat_path = os.path.join(DATA, "catalog.json")
        if items and load(cat_path, {}).get("items") != items:
            with open(cat_path, "w", encoding="utf-8") as f:
                json.dump({"updated": now, "items": items}, f, separators=(",", ":"), ensure_ascii=False)
        print(f"catalogo: {len(items)} satelites", flush=True)
    except Exception as e:
        note("warning", f"catalogo do SatNOGS DB falhou: {explain(e)}")
    try:
        collect_stations(now)
    except Exception as e:
        note("warning", f"lista de estacoes falhou: {explain(e)}")
    try:
        collect_tle(now, [s.get("norad") for s in cfg.get("satellites", []) if s.get("norad")] + list(cfg.get("tle_extra", [])))
    except Exception as e:
        note("warning", f"TLE falhou: {explain(e)}")
    if cfg.get("my_station"):
        try:
            collect_my_station(now, int(cfg["my_station"]))
        except Exception as e:
            note("warning", f"estacao {cfg['my_station']} falhou: {explain(e)}")
    old_index = load(os.path.join(DATA, "index.json"), {})
    order = {s["norad"]: i for i, s in enumerate(sats)}
    index.sort(key=lambda s: order[s["norad"]])
    if old_index.get("satellites") != index:
        with open(os.path.join(DATA, "index.json"), "w", encoding="utf-8") as f:
            json.dump({"updated": now, "satellites": index}, f, indent=1)
    total = sum(s["frames"] for s in index)
    note("notice", f"coleta terminou: {total} quadros em data/, {errors} erros")
    if errors and not total:
        note("error", "nenhum quadro coletado. Motivos: " + "; ".join(reasons[:4]))
        sys.exit(1)


if __name__ == "__main__":
    main()

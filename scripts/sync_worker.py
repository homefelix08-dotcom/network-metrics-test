"""
Módulo responsável por:
1. Geração e atualização automática do EPG unificado completo (local_meta.xml):
   - API REST oficial da Claro TV+ (Nacional + Belo Horizonte/MG em paralelo) para 4 dias reais.
   - Scraper HTML oficial da Claro apenas para Rede Minas (e fallback de regionais MG).
   - Scraper real do Tooncast via meuguia.tv (com fallback genérico honesto).
   - Agenda real de jogos ao vivo (futebolnatv.com.br) para canais OTT de esportes
     (Prime Video, HBO Max, Canal Goat, Apple TV, Paramount+, DAZN, Premiere 8),
     preenchendo intervalos vazios com texto genérico honesto (sem grade falsa).
2. Resolução do novo domínio de CDN do provedor de canais e atualização dos cabeçalhos Referer em export_data.txt.
3. Commit e push automáticos no repositório GitHub com trava de segurança e escrita atômica.
"""

import os
import re
import time
import unicodedata
import subprocess
import urllib.parse
import xml.sax.saxutils
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup

# ==========================================
# CONFIGURAÇÕES DE CAMINHOS & REPO
# ==========================================
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUT_XML_PATH = os.path.join(BASE_DIR, "local_meta.xml")
EXPORT_DATA_PATH = os.path.join(BASE_DIR, "export_data.txt")
REPO_PATH = os.path.join(BASE_DIR, "src", "repo.js")
ASSETS_BASE = "https://raw.githubusercontent.com/homefelix08-dotcom/network-metrics-test/main/assets"

GIT_BOT_NAME = "Data Sync Bot"
GIT_BOT_EMAIL = "bot@github.com"

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'application/json, text/plain, */*'
}
HTML_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'pt-BR,pt;q=0.9,en;q=0.8'
}
TIMEOUT_SECONDS = 30
CLARO_API_BASE_URL = "https://www.clarotvmais.com.br/avsclient/1.2/epg/livechannels"
MEUGUIA_TOONCAST_URL = "https://meuguia.tv/programacao/canal/TOC"
FUTEBOLNATV_URLS = [
    "https://www.futebolnatv.com.br/jogos-hoje/",
    "https://www.futebolnatv.com.br/jogos-amanha/",
]
EPG_DAYS_AHEAD = 4
MIN_CLARO_CHANNELS_GUARD = 50
MATCH_DURATION_SECONDS = 8100  # 2h15 padrão por partida

CHANNEL_ALIASES = {
    'SBT': ['SBT São Paulo'],
    'RECORD HD': ['RECORD - Sao Paulo'],
    'REDE TV! HD': ['REDE TV! São Paulo'],
    'GE TV HD': ['GE'],
}

# Mapeamento dos nomes retornados pela API da Claro (location=BELO HORIZONTE,MINAS GERAIS)
# para os IDs/nomes regionais esperados no XMLTV
BH_API_CHANNEL_MAP = {
    "GLOBO BH": {"id": "Globo MG", "name": "Globo MG", "logo": f"{ASSETS_BASE}/globo_mg.png"},
    "BAND MINAS": {"id": "Band MG", "name": "Band MG", "logo": f"{ASSETS_BASE}/band.png"},
    "RECORD MINAS": {"id": "Record MG", "name": "Record MG", "logo": f"{ASSETS_BASE}/record_mg.png"},
    "TV ALTEROSA": {"id": "SBT MG", "name": "TV Alterosa", "logo": f"{ASSETS_BASE}/tv_alterosa.png", "aliases": ["TV Alterosa"]},
}

# Scraper HTML mantido para Rede Minas (ausente na API BH) e como fallback caso algum canal BH falhe na API
LOCAL_EPG_CONFIGS = [
    {"id": "Rede Minas", "name": "Rede Minas", "url": "https://www.claro.com.br/tv-por-assinatura/programacao/grade/programa/tv-minas/23-2000", "logo": f"{ASSETS_BASE}/rede_minas.png"},
    {"id": "Globo MG", "name": "Globo MG", "url": "https://www.claro.com.br/tv-por-assinatura/programacao/grade/programa/globo-hd/23-2068", "logo": f"{ASSETS_BASE}/globo_mg.png"},
    {"id": "Record MG", "name": "Record MG", "url": "https://www.claro.com.br/tv-por-assinatura/programacao/grade/programa/record-hd/23-2084", "logo": f"{ASSETS_BASE}/record_mg.png"},
    {"id": "SBT MG", "name": "TV Alterosa", "url": "https://www.claro.com.br/tv-por-assinatura/programacao/grade/programa/sbt-tv-alterosa/23-1949", "logo": f"{ASSETS_BASE}/tv_alterosa.png"},
    {"id": "Band MG", "name": "Band MG", "url": "https://www.claro.com.br/tv-por-assinatura/programacao/grade/programa/band/23-408", "logo": f"{ASSETS_BASE}/band.png"}
]

REGIONAL_SHOWS_METADATA = {
    "mg1": "Principais notícias do dia em Minas Gerais, com serviço, saúde, cultura e cidadania.",
    "mg2": "Resumo dos principais fatos do dia em Minas Gerais, reportagens e séries especiais.",
    "bom dia minas": "As primeiras notícias da manhã em todo o estado de Minas Gerais.",
    "globo esporte": "As notícias do esporte e dos clubes de Minas Gerais.",
    "mg no ar": "Os principais destaques jornalísticos da manhã em Minas Gerais.",
    "balanco geral": "Jornalismo, entretenimento, prestação de serviço e assuntos do dia a dia.",
    "cidade alerta": "Cobertura policial, prestação de serviço e os assuntos de maior repercussão.",
    "mg record": "Telejornal dinâmico com as principais notícias do dia em Minas Gerais.",
    "alterosa agora": "Programa jornalístico e de entretenimento ao vivo com as notícias do momento.",
    "alterosa esporte": "Cobertura completa do cenário esportivo mineiro.",
    "alterosa alerta": "Jornalismo popular e comunitário de Minas Gerais.",
    "jornal da alterosa": "As principais notícias das cidades e regiões de Minas Gerais.",
    "band cidade": "Informações sobre saúde, política, educação e acontecimentos da região.",
    "os donos da bola": "Debate sobre o mundo do futebol e os clubes mineiros.",
    "brasil urgente": "Os principais acontecimentos do dia com foco em segurança e serviço."
}

OTT_SPORTS_CHANNELS = [
    {"id": "Canal Goat", "name": "Canal Goat", "category": "Esportes", "logo": f"{ASSETS_BASE}/canal_goat.png", "ott_key": "goat"},
    {"id": "Apple TV", "name": "Apple TV", "category": "Esportes", "logo": f"{ASSETS_BASE}/apple_tv.png", "ott_key": "appletv"},
    {"id": "Dazn", "name": "Dazn", "category": "Esportes", "logo": f"{ASSETS_BASE}/dazn.png", "ott_key": "dazn"},
    {"id": "Paramount+ Eventos", "name": "Paramount+", "category": "Esportes", "logo": f"{ASSETS_BASE}/paramount.png", "ott_key": "paramount"},
    {"id": "Premiere 8", "name": "Premiere 8", "category": "Esportes", "logo": f"{ASSETS_BASE}/premiere_8.png", "ott_key": "premiere"},
]

for idx in range(1, 6):
    OTT_SPORTS_CHANNELS.append({
        "id": f"Prime Video {idx}", "name": f"Prime Video {idx}", "category": "Esportes",
        "logo": f"{ASSETS_BASE}/amazon_prime_video_{idx}.png", "ott_key": "primevideo", "feed_index": idx
    })

for idx in range(1, 7):
    suffix = f" {idx}" if idx > 1 else ""
    logo = f"{ASSETS_BASE}/hbo_max_{idx}.png" if idx > 1 else f"{ASSETS_BASE}/hbo_max.png"
    OTT_SPORTS_CHANNELS.append({
        "id": f"HBO Max{suffix}", "name": f"HBO Max{suffix}", "category": "Esportes",
        "logo": logo, "ott_key": "hbomax", "feed_index": idx
    })


# ==========================================
# UTILITÁRIOS
# ==========================================
def create_session() -> requests.Session:
    session = requests.Session()
    retries = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504], raise_on_status=False)
    adapter = HTTPAdapter(max_retries=retries, pool_connections=16, pool_maxsize=16)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    return session


def escape_xml(text) -> str:
    return xml.sax.saxutils.escape(str(text)) if text else ""


def format_xmltv_date(ts: float, tz) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y%m%d%H%M%S %z")


def normalize_title(title: str) -> str:
    """Normaliza título para busca insensível a acentos, pontuação e sufixos regionais."""
    t = unicodedata.normalize('NFKD', title.lower()).encode('ASCII', 'ignore').decode('utf-8')
    t = re.sub(r'[^a-z0-9\s]', ' ', t)
    t = re.sub(r'\b(mg|minas|esportes)\b', lambda m: 'esporte' if m.group(1) == 'esportes' else '', t)
    return re.sub(r'\s+', ' ', t).strip()


def get_regional_metadata(title: str, program_lookup: dict) -> dict:
    t_clean = normalize_title(title)
    if t_clean in program_lookup:
        return program_lookup[t_clean]
    for key, desc in REGIONAL_SHOWS_METADATA.items():
        if key in t_clean:
            return {"desc": desc, "category": "Jornalismo", "rating": "L"}
    return {"category": "Jornalismo", "rating": "L"}


def classify_ott_channel_name(raw_name: str) -> Optional[str]:
    """Mapeia o nome do canal exibido no futebolnatv.com.br para a chave OTT interna."""
    norm = unicodedata.normalize('NFKD', raw_name.lower()).encode('ASCII', 'ignore').decode('utf-8').strip()
    if "prime video" in norm or "amazon prime" in norm:
        return "primevideo"
    if norm == "max" or "hbo max" in norm or "tnt sports" in norm and "max" in norm:
        return "hbomax"
    if "paramount" in norm:
        return "paramount"
    if "goat" in norm:
        return "goat"
    if "apple tv" in norm or "mls season pass" in norm:
        return "appletv"
    if "dazn" in norm:
        return "dazn"
    if "premiere 8" in norm:
        return "premiere"
    return None


# ==========================================
# 1. COLETADORES DE DADOS DE EPG
# ==========================================
def _fetch_claro_day(session: requests.Session, day_start: datetime, location: str) -> Tuple[str, List[dict]]:
    start_ts = int(day_start.timestamp())
    end_ts = int((day_start + timedelta(days=1)).timestamp())
    date_str = day_start.strftime("%d/%m/%Y")
    url = f"{CLARO_API_BASE_URL}?types=&channelIds=&startTime={start_ts}&endTime={end_ts}&location={urllib.parse.quote(location)}&channel=PCTV"
    try:
        resp = session.get(url, headers=HEADERS, timeout=TIMEOUT_SECONDS)
        if resp.status_code != 200:
            print(f"    [X] Erro HTTP {resp.status_code} na API Claro ({location}, {date_str}).")
            return date_str, []
        live_channels = resp.json().get('response', {}).get('liveChannels', [])
        return date_str, live_channels
    except Exception as e:
        print(f"    [X] Falha na requisição API Claro ({location}, {date_str}): {e}")
        return date_str, []


def fetch_claro_api_data(session: requests.Session, days_ahead: int, tz):
    now = datetime.now(tz)
    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    api_channels, api_programmes, program_info_lookup = {}, {}, {}

    print(f"  [API Claro Nacional] Coletando {days_ahead} dias em paralelo...")
    days = [start_of_today + timedelta(days=d) for d in range(days_ahead)]
    results_by_day: Dict[int, Tuple[str, List[dict]]] = {}

    with ThreadPoolExecutor(max_workers=min(4, days_ahead)) as pool:
        futures = {pool.submit(_fetch_claro_day, session, d, "SAO PAULO,AMAZONAS"): idx for idx, d in enumerate(days)}
        for fut in as_completed(futures):
            idx = futures[fut]
            results_by_day[idx] = fut.result()

    for idx in range(days_ahead):
        date_str, live_channels = results_by_day.get(idx, ("", []))
        print(f"    [OK] Nacional {date_str}: {len(live_channels)} canais.")
        for ch in live_channels:
            ch_name = ch.get('name')
            if not ch_name:
                continue
            if ch_name not in api_channels:
                api_channels[ch_name] = {
                    'id': ch_name,
                    'name': ch_name,
                    'logo': ch.get('logo') or ch.get('channelLogo'),
                    'type': ch.get('type')
                }
                api_programmes[ch_name] = []

            schedules = ch.get('schedules', [])
            api_programmes[ch_name].extend(schedules)

            for sch in schedules:
                t = sch.get('title')
                if t and t.strip():
                    t_norm = normalize_title(t)
                    if t_norm not in program_info_lookup:
                        img = (sch.get('image') or '').replace('{{image-size-placeholder}}', '420_236') or None
                        rating_val = str(sch['rating']['code']).strip() if isinstance(sch.get('rating'), dict) and sch['rating'].get('code') else None
                        program_info_lookup[t_norm] = {
                            'desc': sch.get('description'),
                            'icon': img,
                            'category': ch.get('type'),
                            'rating': rating_val
                        }

    return api_channels, api_programmes, program_info_lookup


def fetch_regional_mg_data(session: requests.Session, program_info_lookup: dict, days_ahead: int, tz):
    """Coleta 4 dias reais dos canais regionais de MG via API REST Claro (BH), com fallback HTML para Rede Minas."""
    now = datetime.now(tz)
    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    regional_channels, regional_programmes = {}, {}

    print(f"  [API Claro MG] Coletando {days_ahead} dias reais de Belo Horizonte/MG em paralelo...")
    days = [start_of_today + timedelta(days=d) for d in range(days_ahead)]
    results_by_day: Dict[int, Tuple[str, List[dict]]] = {}

    with ThreadPoolExecutor(max_workers=min(4, days_ahead)) as pool:
        futures = {pool.submit(_fetch_claro_day, session, d, "BELO HORIZONTE,MINAS GERAIS"): idx for idx, d in enumerate(days)}
        for fut in as_completed(futures):
            idx = futures[fut]
            results_by_day[idx] = fut.result()

    for idx in range(days_ahead):
        _, live_channels = results_by_day.get(idx, ("", []))
        for ch in live_channels:
            raw_name = (ch.get('name') or '').strip().upper()
            spec = BH_API_CHANNEL_MAP.get(raw_name)
            if not spec:
                continue
            target_ids = [spec['id']] + spec.get('aliases', [])
            for tid in target_ids:
                if tid not in regional_channels:
                    regional_channels[tid] = {'id': tid, 'name': spec['name'], 'logo': spec['logo']}
                    regional_programmes[tid] = []

            for sch in ch.get('schedules', []):
                st, et, title = sch.get('startTime'), sch.get('endTime'), sch.get('title')
                if not st or not et or not title:
                    continue
                img = (sch.get('image') or '').replace('{{image-size-placeholder}}', '420_236') or spec['logo']
                rating_val = str(sch['rating']['code']).strip() if isinstance(sch.get('rating'), dict) and sch['rating'].get('code') else None
                prog_entry = {
                    'startTime': st,
                    'endTime': et,
                    'title': title,
                    'sub_title': sch.get('episodeName'),
                    'description': sch.get('description'),
                    'icon': img,
                    'category': ch.get('type') or 'Variedades',
                    'rating': rating_val or 'L',
                    'season': sch.get('seasonNumber'),
                    'episode': sch.get('episodeNumber'),
                    'length': sch.get('duration'),
                }
                for tid in target_ids:
                    regional_programmes[tid].append(prog_entry)

    for cid in regional_channels:
        print(f"    [OK] API MG {cid}: {len(regional_programmes[cid])} programas reais ({days_ahead} dias).")

    # Scraper HTML apenas para canais regionais que NÃO vieram na API BH (ex.: Rede Minas)
    missing_configs = [c for c in LOCAL_EPG_CONFIGS if not regional_programmes.get(c["id"])]
    if missing_configs:
        print(f"  [Scraper Regional Fallback] Coletando via HTML Claro: {[c['id'] for c in missing_configs]}...")
        for config in missing_configs:
            c_id, c_name, c_url, c_logo = config["id"], config["name"], config["url"], config["logo"]
            regional_channels[c_id] = {'id': c_id, 'name': c_name, 'logo': c_logo}
            regional_programmes[c_id] = []

            try:
                resp = session.get(c_url, headers=HTML_HEADERS, timeout=TIMEOUT_SECONDS)
                if resp.status_code != 200:
                    print(f"    [X] Erro HTTP {resp.status_code} para {c_id}")
                    continue

                soup = BeautifulSoup(resp.text, 'html.parser')
                base_items = []
                for item in soup.find_all('div', class_='cell-item'):
                    try:
                        title_elem = item.find('p', class_='channel-program-item-title')
                        if title_elem and title_elem.text.strip():
                            st = int(item['data-start']) / 1000.0  # type: ignore
                            et = int(item['data-end']) / 1000.0    # type: ignore
                            base_items.append((st, et, title_elem.text.strip()))
                    except Exception:
                        continue

                print(f"    [OK] HTML {c_id}: {len(base_items)} programas na grade de hoje.")

                # Apenas hoje + amanhã no fallback HTML para evitar distorcer fim de semana distante
                for day_offset in range(min(2, days_ahead)):
                    shift = day_offset * 86400.0
                    for st, et, title in base_items:
                        info = get_regional_metadata(title, program_info_lookup)
                        regional_programmes[c_id].append({
                            'startTime': int(st + shift),
                            'endTime': int(et + shift),
                            'title': title,
                            'description': info.get('desc'),
                            'icon': info.get('icon') or c_logo,
                            'category': info.get('category') or 'Variedades',
                            'rating': info.get('rating') or 'L'
                        })
            except Exception as e:
                print(f"    [X] Falha ao raspar HTML de {c_id}: {e}")

    return regional_channels, regional_programmes


def fetch_tooncast_epg(session: requests.Session, tz, days_ahead: int) -> Tuple[dict, list]:
    """Coleta a grade real do Tooncast via meuguia.tv, com fallback genérico honesto."""
    logo = f"{ASSETS_BASE}/tooncast.png"
    ch_meta = {'id': 'Tooncast', 'name': 'Tooncast', 'logo': logo, 'type': 'Infantis'}
    progs = []

    print("  [Tooncast] Coletando grade real via meuguia.tv...")
    try:
        resp = session.get(MEUGUIA_TOONCAST_URL, headers=HTML_HEADERS, timeout=TIMEOUT_SECONDS)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, 'html.parser')
            now = datetime.now(tz)
            current_date = now.date()
            raw_entries: List[Tuple[int, str, str]] = []

            for li in soup.find_all('li'):
                classes = li.get('class') or []
                if 'subheader' in classes:
                    txt = li.get_text(" ", strip=True)
                    m = re.search(r'(\d{1,2})/(\d{1,2})', txt)
                    if m:
                        day, month = int(m.group(1)), int(m.group(2))
                        year = now.year
                        if month < now.month - 6:
                            year += 1
                        try:
                            current_date = datetime(year, month, day).date()
                        except ValueError:
                            pass
                    continue

                time_div = li.find('div', class_='time')
                h2 = li.find('h2')
                if not time_div or not h2:
                    continue

                t_txt = time_div.get_text(strip=True)
                title = h2.get_text(strip=True)
                h3 = li.find('h3')
                cat = h3.get_text(strip=True) if h3 else 'Infantis'
                m_time = re.match(r'^(\d{1,2}):(\d{2})$', t_txt)
                if not m_time or not title:
                    continue

                hh, mm = int(m_time.group(1)), int(m_time.group(2))
                dt_local = tz.localize(datetime(current_date.year, current_date.month, current_date.day, hh, mm, 0))
                raw_entries.append((int(dt_local.timestamp()), title, cat))

            # Ordena e calcula endTime como o início do próximo programa
            raw_entries.sort(key=lambda x: x[0])
            for i, (st, title, cat) in enumerate(raw_entries):
                if i + 1 < len(raw_entries):
                    et = raw_entries[i + 1][0]
                    if et <= st:
                        continue
                    if et - st > 14400:  # corta lacuna maior que 4h
                        et = st + 1800
                else:
                    et = st + 1800
                progs.append({
                    'startTime': st,
                    'endTime': et,
                    'title': title,
                    'description': f"Programação Tooncast ({cat}).",
                    'icon': logo,
                    'category': 'Infantis',
                    'rating': 'L'
                })
            print(f"    [OK] Tooncast: {len(progs)} programas reais coletados.")
        else:
            print(f"    [Aviso] meuguia.tv retornou HTTP {resp.status_code} para Tooncast.")
    except Exception as e:
        print(f"    [Aviso] Falha ao coletar Tooncast real: {e}")

    if not progs:
        # Fallback honesto e genérico (sem inventar títulos falsos de desenhos)
        start_of_today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        for day_offset in range(days_ahead):
            base_ts = int((start_of_today + timedelta(days=day_offset)).timestamp())
            for h in range(0, 24, 6):
                progs.append({
                    'startTime': base_ts + h * 3600,
                    'endTime': base_ts + (h + 6) * 3600,
                    'title': 'Programação Tooncast',
                    'description': 'Desenhos clássicos no Tooncast.',
                    'icon': logo,
                    'category': 'Infantis',
                    'rating': 'L'
                })
        print("    [INFO] Tooncast usando fallback genérico honesto.")

    return ch_meta, progs


def fetch_live_sports_schedule(session: requests.Session) -> Dict[str, List[dict]]:
    """Coleta a agenda real de jogos (hoje e amanhã) em futebolnatv.com.br agrupada por plataforma OTT."""
    matches_by_ott: Dict[str, List[dict]] = {}
    seen_slots = set()
    print("  [Agenda Esportiva] Coletando jogos reais em futebolnatv.com.br...")

    for url in FUTEBOLNATV_URLS:
        try:
            resp = session.get(url, headers=HTML_HEADERS, timeout=TIMEOUT_SECONDS)
            if resp.status_code != 200:
                print(f"    [Aviso] HTTP {resp.status_code} em {url}")
                continue

            soup = BeautifulSoup(resp.text, 'html.parser')
            for art in soup.find_all('article', class_='match'):
                ts_raw = art.get('data-ts')
                if not ts_raw or not str(ts_raw).isdigit():
                    continue
                st = int(str(ts_raw))
                slot = art.get('data-slot') or str(st)

                # Nome dos times
                link = art.find('a', class_='m-link')
                match_title = link.get('aria-label', '').strip() if link else ''
                if not match_title:
                    teams = [sp.get_text(strip=True) for sp in art.find_all('span', class_='m-name')]
                    match_title = " x ".join(teams) if len(teams) >= 2 else ""
                if not match_title:
                    continue

                # Campeonato
                head_p = art.select_one('.m-head p')
                league = head_p.get_text(" ", strip=True) if head_p else "Futebol ao Vivo"
                league = re.sub(r'\s+', ' ', league).strip()

                # Canais transmissores
                ch_div = art.find('div', class_='m-channels')
                if not ch_div:
                    continue
                matched_keys = set()
                for b in ch_div.find_all('b'):
                    ott_key = classify_ott_channel_name(b.get_text(strip=True))
                    if ott_key:
                        matched_keys.add(ott_key)

                for ott_key in matched_keys:
                    dedup_key = (ott_key, slot)
                    if dedup_key in seen_slots:
                        continue
                    seen_slots.add(dedup_key)
                    matches_by_ott.setdefault(ott_key, []).append({
                        'startTime': st,
                        'endTime': st + MATCH_DURATION_SECONDS,
                        'title': match_title,
                        'description': f"{league} — Transmissão ao vivo.",
                    })
        except Exception as e:
            print(f"    [Aviso] Falha ao coletar agenda esportiva ({url}): {e}")

    total_found = sum(len(v) for v in matches_by_ott.values())
    print(f"    [OK] {total_found} transmissões reais encontradas para canais OTT: { {k: len(v) for k, v in matches_by_ott.items()} }")
    return matches_by_ott


def _fill_gaps_honestly(events: List[dict], start_ts: int, end_ts: int, ch_name: str, logo: str) -> List[dict]:
    """Preenche lacunas entre jogos reais com blocos genéricos honestos (sem grade falsa)."""
    # Remove sobreposições dentro do mesmo feed e ordena
    ordered = sorted(events, key=lambda x: x['startTime'])
    merged: List[dict] = []
    for ev in ordered:
        st = max(start_ts, ev['startTime'])
        et = min(end_ts, ev['endTime'])
        if et <= st:
            continue
        if merged and st < merged[-1]['endTime']:
            st = merged[-1]['endTime']
            if et <= st:
                continue
        merged.append({
            'startTime': st,
            'endTime': et,
            'title': ev['title'],
            'description': ev['description'],
            'icon': logo,
            'category': 'Esportes',
            'rating': 'L'
        })

    filled: List[dict] = []
    cursor = start_ts
    block_size = 6 * 3600  # blocos genéricos de até 6h para barra de progresso limpa

    def append_generic(gap_start: int, gap_end: int):
        c = gap_start
        while c < gap_end:
            nxt = min(gap_end, c + block_size)
            filled.append({
                'startTime': c,
                'endTime': nxt,
                'title': f"{ch_name} - Eventos ao Vivo",
                'description': f"Canal sob demanda {ch_name}. Programação disponível durante transmissões esportivas ao vivo.",
                'icon': logo,
                'category': 'Esportes',
                'rating': 'L'
            })
            c = nxt

    for ev in merged:
        if ev['startTime'] > cursor:
            append_generic(cursor, ev['startTime'])
        filled.append(ev)
        cursor = ev['endTime']

    if cursor < end_ts:
        append_generic(cursor, end_ts)

    return filled


def generate_special_channels_data(session: requests.Session, tz, days_ahead: int):
    print("  [Canais Especiais] Montando Tooncast real + agenda OTT esportiva...")
    now = datetime.now(tz)
    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    window_start = int(start_of_today.timestamp())
    window_end = int((start_of_today + timedelta(days=days_ahead)).timestamp())

    special_channels, special_programmes = {}, {}

    # 1. Tooncast real (meuguia.tv)
    tc_meta, tc_progs = fetch_tooncast_epg(session, tz, days_ahead)
    special_channels['Tooncast'] = tc_meta
    special_programmes['Tooncast'] = tc_progs

    # 2. Agenda real de esportes OTT (futebolnatv.com.br)
    matches_by_ott = fetch_live_sports_schedule(session)

    # Agrupa os canais OTT por ott_key para distribuir jogos simultâneos entre feeds (ex: Prime Video 1..5, HBO Max 1..6)
    channels_by_key: Dict[str, List[dict]] = {}
    for spec in OTT_SPORTS_CHANNELS:
        channels_by_key.setdefault(spec["ott_key"], []).append(spec)

    for ott_key, specs in channels_by_key.items():
        # Alocação greedy de partidas simultâneas nos feeds disponíveis
        feed_buckets: List[List[dict]] = [[] for _ in specs]
        feed_end_times: List[int] = [0 for _ in specs]

        for match in sorted(matches_by_ott.get(ott_key, []), key=lambda x: x['startTime']):
            placed = False
            for idx in range(len(specs)):
                if feed_end_times[idx] <= match['startTime']:
                    feed_buckets[idx].append(match)
                    feed_end_times[idx] = match['endTime']
                    placed = True
                    break
            if not placed and specs:
                # Se todos os feeds estiverem ocupados, coloca no que termina mais cedo
                earliest_idx = min(range(len(specs)), key=lambda i: feed_end_times[i])
                feed_buckets[earliest_idx].append(match)
                feed_end_times[earliest_idx] = max(feed_end_times[earliest_idx], match['endTime'])

        for idx, spec in enumerate(specs):
            c_id, c_name, c_logo, c_cat = spec["id"], spec["name"], spec["logo"], spec["category"]
            special_channels[c_id] = {'id': c_id, 'name': c_name, 'logo': c_logo, 'type': c_cat}
            special_programmes[c_id] = _fill_gaps_honestly(
                feed_buckets[idx], window_start, window_end, c_name, c_logo
            )

    return special_channels, special_programmes


# ==========================================
# 2. MONTAGEM E GRAVAÇÃO DO XMLTV UNIFICADO
# ==========================================
def iter_unified_programmes(api_progs, api_channels, regional_progs, special_progs):
    """Gera um fluxo único e padronizado de programas para escrita no XML."""
    # 1. Canais da API Claro Nacional e Aliases
    for ch_name, progs in api_progs.items():
        cat_default = api_channels.get(ch_name, {}).get('type')
        target_ids = [ch_name] + CHANNEL_ALIASES.get(ch_name, [])
        for p in progs:
            st, et, title = p.get('startTime'), p.get('endTime'), p.get('title')
            if not st or not et or not title:
                continue
            img = (p.get('image') or '').replace('{{image-size-placeholder}}', '420_236') or None
            tv_chs = p.get('tvChannels')
            cat = (tv_chs[0].get('type') if tv_chs else None) or cat_default
            rating = str(p['rating']['code']).strip() if isinstance(p.get('rating'), dict) and p['rating'].get('code') else None

            prog_data = {
                'st': st, 'et': et, 'title': title,
                'sub_title': p.get('episodeName'), 'desc': p.get('description'),
                'icon': img, 'category': cat, 'length': p.get('duration'),
                'season': p.get('seasonNumber'), 'episode': p.get('episodeNumber'),
                'rating': rating
            }
            for ch in target_ids:
                yield ch, prog_data

    # 2. Canais Regionais MG e Canais Especiais
    for source in (regional_progs, special_progs):
        for ch_id, progs in source.items():
            for p in progs:
                st, et, title = p.get('startTime'), p.get('endTime'), p.get('title')
                if not st or not et or not title:
                    continue
                yield ch_id, {
                    'st': st, 'et': et, 'title': title,
                    'sub_title': p.get('sub_title'),
                    'desc': p.get('description'), 'icon': p.get('icon'),
                    'category': p.get('category'), 'length': p.get('length'),
                    'season': p.get('season'), 'episode': p.get('episode'),
                    'rating': p.get('rating')
                }


def build_and_save_xmltv(api_channels, api_progs, regional_channels, regional_progs, special_channels, special_progs, tz) -> bool:
    if len(api_channels) < MIN_CLARO_CHANNELS_GUARD:
        print(f"  [ERRO CRÍTICO] API Claro retornou apenas {len(api_channels)} canais (mínimo: {MIN_CLARO_CHANNELS_GUARD}).")
        print("  [PROTEÇÃO] Abortando gravação para não sobrescrever local_meta.xml com grade vazia!")
        return False

    print(f"  -> Consolidando dados no arquivo '{os.path.basename(OUTPUT_XML_PATH)}'...")
    xml = ['<?xml version="1.0" encoding="utf-8"?>\n',
           '<tv generator-info-name="ClaroEPG - Network Metrics" generator-info-url="https://github.com/homefelix08-dotcom/network-metrics-test">\n']

    all_channels = {}
    for ch_name, data in api_channels.items():
        all_channels[ch_name] = {'name': ch_name, 'logo': data.get('logo')}
        for alias in CHANNEL_ALIASES.get(ch_name, []):
            all_channels[alias] = {'name': alias, 'logo': data.get('logo')}

    for ch_id, data in {**regional_channels, **special_channels}.items():
        all_channels[ch_id] = {'name': data['name'], 'logo': data.get('logo')}

    for ch_id in sorted(all_channels.keys()):
        info = all_channels[ch_id]
        xml.append(f'  <channel id="{escape_xml(ch_id)}">\n    <display-name lang="pt">{escape_xml(info["name"])}</display-name>\n')
        if info.get('logo'):
            xml.append(f'    <icon src="{escape_xml(info["logo"])}" />\n')
        xml.append('  </channel>\n')

    written_count = 0
    seen = set()

    for ch_id, p in iter_unified_programmes(api_progs, api_channels, regional_progs, special_progs):
        key = (ch_id, p['st'], p['et'])
        if key in seen:
            continue
        seen.add(key)

        st_str, et_str = format_xmltv_date(p['st'], tz), format_xmltv_date(p['et'], tz)
        xml.append(f'  <programme start="{st_str}" stop="{et_str}" channel="{escape_xml(ch_id)}">\n')
        xml.append(f'    <title lang="pt">{escape_xml(p["title"])}</title>\n')

        if p.get('sub_title'):
            xml.append(f'    <sub-title lang="pt">{escape_xml(p["sub_title"])}</sub-title>\n')
        if p.get('desc'):
            xml.append(f'    <desc lang="pt">{escape_xml(p["desc"])}</desc>\n')
        if p.get('icon'):
            xml.append(f'    <icon src="{escape_xml(p["icon"])}" />\n')
        if p.get('category'):
            xml.append(f'    <category lang="pt">{escape_xml(p["category"])}</category>\n')
        if p.get('length'):
            xml.append(f'    <length units="seconds">{p["length"]}</length>\n')

        if p.get('season') is not None and p.get('episode') is not None:
            try:
                s_idx, e_idx = max(0, int(p['season']) - 1), max(0, int(p['episode']) - 1)
                xml.append(f'    <episode-num system="xmltv_ns">{s_idx}.{e_idx}.</episode-num>\n')
                xml.append(f'    <episode-num system="onscreen">T{p["season"]} E{p["episode"]}</episode-num>\n')
            except (ValueError, TypeError):
                pass

        if p.get('rating'):
            xml.append(f'    <rating system="Brazil">\n      <value>[{escape_xml(p["rating"])}]</value>\n    </rating>\n')

        xml.append('  </programme>\n')
        written_count += 1

    xml.append('</tv>\n')

    # Escrita atômica para evitar arquivo corrompido em caso de falha no disco/energia
    tmp_path = OUTPUT_XML_PATH + ".tmp"
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.writelines(xml)
    os.replace(tmp_path, OUTPUT_XML_PATH)

    file_size_mb = os.path.getsize(OUTPUT_XML_PATH) / (1024 * 1024)
    print(f"[SUCESSO] {os.path.basename(OUTPUT_XML_PATH)} gravado ({len(all_channels)} canais, {written_count} programas, {file_size_mb:.2f} MB).")
    return True


def update_epg(session: requests.Session, days_ahead: int = EPG_DAYS_AHEAD) -> bool:
    print(f"=== [1/2] ATUALIZAÇÃO DO EPG UNIFICADO ({days_ahead} DIAS) ===")
    t0 = time.time()
    tz = pytz.timezone('America/Sao_Paulo')

    api_channels, api_progs, prog_lookup = fetch_claro_api_data(session, days_ahead, tz)
    reg_channels, reg_progs = fetch_regional_mg_data(session, prog_lookup, days_ahead, tz)
    spec_channels, spec_progs = generate_special_channels_data(session, tz, days_ahead)

    success = build_and_save_xmltv(api_channels, api_progs, reg_channels, reg_progs, spec_channels, spec_progs, tz)
    print(f"Tempo total de atualização do EPG: {time.time() - t0:.2f} segundos.\n")
    return success


# ==========================================
# 3. SINCRONIZAÇÃO DO CDN REFERER EM EXPORT_DATA.TXT
# ==========================================
def get_sample_channel_url() -> str:
    default_url = "https://embedcanaisdetv.xyz/e/index.php?canal=globomg"
    if os.path.exists(REPO_PATH):
        try:
            with open(REPO_PATH, "r", encoding="utf-8") as f:
                content = f.read()
            base_m = re.search(r'siteBaseUrl\s*=\s*["\']([^"\']+)["\']', content)
            base_url = base_m.group(1) if base_m else "https://embedcanaisdetv.xyz/e/index.php?canal="
            slug_m = re.search(r'siteBaseUrl\}\s*([a-zA-Z0-9_\-]+)', content)
            slug = slug_m.group(1) if slug_m else "globomg"
            return f"{base_url}{slug}"
        except Exception as e:
            print(f"  [Aviso] Falha ao ler {REPO_PATH}: {e}")
    return default_url


def discover_cdn_base(sample_url: str, session: requests.Session) -> Optional[str]:
    print(f"  -> Rastreando CDN através do canal de teste: {sample_url}")
    current_url = sample_url

    for hop in range(5):
        try:
            resp = session.get(current_url, headers=HEADERS, allow_redirects=False, timeout=TIMEOUT_SECONDS)
        except Exception as e:
            print(f"  [X] Erro ao acessar {current_url}: {e}")
            break

        if resp.status_code in (301, 302, 303, 307, 308) and "Location" in resp.headers:
            current_url = urllib.parse.urljoin(current_url, resp.headers["Location"].strip())
            print(f"     Hop {hop + 1}: redirecionado para {current_url}")
            parsed = urllib.parse.urlparse(current_url)
            if "cdn" in parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}/"
        else:
            parsed = urllib.parse.urlparse(current_url)
            if "cdn" in parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}/"
            break

    parsed = urllib.parse.urlparse(current_url)
    if parsed.netloc and parsed.netloc != urllib.parse.urlparse(sample_url).netloc:
        return f"{parsed.scheme}://{parsed.netloc}/"
    return None


def update_referers_in_file(file_path: str, new_cdn_base: str) -> int:
    if not os.path.exists(file_path):
        print(f"  [Aviso] Arquivo não encontrado: {file_path}")
        return 0

    with open(file_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    epg_header = '#EXTM3U x-tvg-url="https://raw.githubusercontent.com/homefelix08-dotcom/network-metrics-test/main/local_meta.xml"\n'
    header_changed = lines and lines[0].startswith("#EXTM3U") and lines[0] != epg_header
    if header_changed:
        lines[0] = epg_header

    pattern = re.compile(r'\|Referer=https?://[^/\s|]+/(?:e/index\.php\?canal=)?([^\s|\r\n]+)')
    updated_lines, changes_count, total_refs = [], 0, 0

    for idx, line in enumerate(lines):
        if idx == 0 and line.startswith("#EXTM3U"):
            updated_lines.append(line)
            continue
        m = pattern.search(line)
        if m:
            total_refs += 1
            new_line = re.sub(r'\|Referer=https?://[^\s|\r\n]+', f"|Referer={new_cdn_base.rstrip('/')}/{m.group(1).strip('/')}/", line)
            if new_line != line:
                changes_count += 1
            updated_lines.append(new_line)
        else:
            updated_lines.append(line)

    if changes_count > 0 or header_changed:
        with open(file_path, "w", encoding="utf-8") as f:
            f.writelines(updated_lines)
        print(f"  [OK] '{os.path.basename(file_path)}': {changes_count} canais atualizados para {new_cdn_base} (Total: {total_refs}).")
    else:
        print(f"  [INFO] '{os.path.basename(file_path)}': Todos os {total_refs} Referers e cabeçalho já estavam atualizados.")
    return changes_count


def sync_cdn_referers(session: requests.Session) -> bool:
    print("=== [2/2] SINCRONIZAÇÃO DO CDN REFERER ===")
    sample_url = get_sample_channel_url()
    new_cdn = discover_cdn_base(sample_url, session)
    if not new_cdn:
        print("  [ERRO] Não foi possível obter o novo domínio base do CDN.\n")
        return False
    print(f"  -> Novo domínio base de CDN detectado: {new_cdn}")
    update_referers_in_file(EXPORT_DATA_PATH, new_cdn)
    print("[SUCESSO] Sincronização do CDN Referer concluída com sucesso.\n")
    return True


# ==========================================
# 4. SINCRONIZAÇÃO GIT (COMMIT & PUSH AUTOMÁTICO)
# ==========================================
def run_git(*args, timeout=30):
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "GIT_AUTHOR_NAME": GIT_BOT_NAME,
        "GIT_AUTHOR_EMAIL": GIT_BOT_EMAIL,
        "GIT_COMMITTER_NAME": GIT_BOT_NAME,
        "GIT_COMMITTER_EMAIL": GIT_BOT_EMAIL
    }
    return subprocess.run(["git", *args], cwd=BASE_DIR, capture_output=True, text=True, env=env, timeout=timeout)


def git_commit_and_push() -> bool:
    print("=== [3/3] SINCRONIZAÇÃO COM O GITHUB (GIT COMMIT & PUSH) ===")
    try:
        tracked_files = [
            f for f in ("local_meta.xml", "export_data.txt")
            if os.path.exists(os.path.join(BASE_DIR, f))
        ]
        if not tracked_files:
            print("  [INFO] Nenhum arquivo alvo encontrado para commit.\n")
            return False

        status_res = run_git("status", "--porcelain", "--", *tracked_files)
        changes = status_res.stdout.strip()
        if not changes:
            print("  [INFO] Nenhuma alteração detectada nos arquivos sincronizados. Nada a commitar.\n")
            return False

        print("  -> Alterações detectadas:")
        for line in changes.splitlines():
            print(f"     {line}")

        run_git("add", "--", *tracked_files)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        commit_msg = f"chore: auto-sync unified EPG (local_meta.xml) and CDN referers [{timestamp}]"

        commit_res = run_git(
            "-c", f"user.name={GIT_BOT_NAME}",
            "-c", f"user.email={GIT_BOT_EMAIL}",
            "commit",
            f"--author={GIT_BOT_NAME} <{GIT_BOT_EMAIL}>",
            "-m", commit_msg
        )
        if commit_res.returncode != 0:
            print(f"  [Aviso] Falha ou nada a commitar: {commit_res.stderr.strip()}\n")
            return False

        print(f"  [OK] Commit realizado: '{commit_msg}'")
        print("  -> Sincronizando com o remoto (git pull --rebase --autostash)...")
        pull_res = run_git("pull", "--rebase", "--autostash", timeout=60)
        if pull_res.returncode != 0:
            print(f"  [Aviso] Retorno do git pull: {pull_res.stderr.strip() or pull_res.stdout.strip()}")

        print("  -> Enviando alterações para o remoto (git push)...")
        push_res = run_git("push", timeout=60)
        if push_res.returncode == 0:
            print("  [OK] Git push realizado com sucesso!\n")
            return True

        print(f"  [X] Falha no git push: {push_res.stderr.strip()}\n")
        return False
    except Exception as e:
        print(f"  [X] Erro ao executar operações do Git: {e}\n")
        return False


# ==========================================
# PONTO DE ENTRADA PRINCIPAL
# ==========================================
def main():
    print(f"Iniciando rotina do sync_worker [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]...\n")
    session = create_session()
    epg_ok = update_epg(session)
    cdn_ok = sync_cdn_referers(session)
    if epg_ok or cdn_ok:
        git_commit_and_push()
    else:
        print("[AVISO] Nenhuma atualização bem-sucedida; pulando git commit/push.")
    print("Todas as rotinas foram finalizadas.")


if __name__ == "__main__":
    main()

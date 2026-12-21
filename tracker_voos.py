import argparse
import base64
import html as html_lib
import json
import os
import random
import re
import sqlite3
import statistics
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests

# ================= CONFIGURAÇÕES =================
ORIGIN = "MAO"
DESTINATION = "VCP"
DEPARTURE_DATES = ["2027-02-14", "2027-02-15", "2027-02-16"]
RETURN_DATES = ["2027-02-17", "2027-02-18"]

# Gatilhos de alerta instantâneo
TARGET_PRICE_BRL = 1450.0          # Alerta imediato se menor preço geral baixar deste valor
TARGET_DIRECT_PRICE_BRL = 1550.0   # Alerta imediato se voo direto (ida e volta) baixar deste valor
DROP_THRESHOLD_PCT = 12.0          # Ou se cair 12% ou mais abaixo da média móvel de 7 dias
COOLDOWN_HOURS = 6                 # Evita repetir o mesmo alerta por 6 horas
MIN_FURTHER_DROP_BRL = 50.0        # Reenvia antes das 6h se cair mais R$ 50

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
DB_PATH = "voos_mao_vcp.db"
KNOWN_AIRLINES = ["Azul", "LATAM", "GOL", "Gol", "Avianca", "Copa", "COPA", "Voepass"]

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Safari/537.36"
)
# Cookie SOCS padrão de consentimento do Google para evitar redirecionamento em runners EUA/UE
GOOGLE_SOCS_COOKIE = "CAESHAgBEhJnd3NfMjAyMzEwMTUtMF9SQzIaAnB0IAEaBgiA_LWoBg"
# =================================================


@dataclass
class FlightOption:
    price: float
    airline: str
    is_direct: bool
    stops: int
    duration_min: int | None = None
    flight_code: str | None = None


@dataclass
class PairQuote:
    dep_date: str
    ret_date: str
    min_price: float
    avg_top5_price: float
    best_airline: str
    min_direct_price: float | None
    direct_airline: str | None
    url: str
    direct_url: str
    source: str


def fmt_brl(value: float | None) -> str:
    if value is None:
        return "N/D"
    formatted = f"{value:,.0f}".replace(",", ".")
    return f"R$ {formatted}"


def sanitize_header_ascii(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    return normalized.encode("ascii", "ignore").decode("ascii")


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                checked_at TEXT NOT NULL,
                dep_date TEXT NOT NULL,
                ret_date TEXT NOT NULL,
                min_price REAL NOT NULL,
                avg_price REAL NOT NULL,
                best_airline TEXT,
                min_direct_price REAL,
                direct_airline TEXT
            )
        """)
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(price_history)").fetchall()
        }
        if "min_direct_price" not in existing_cols:
            conn.execute("ALTER TABLE price_history ADD COLUMN min_direct_price REAL")
        if "direct_airline" not in existing_cols:
            conn.execute("ALTER TABLE price_history ADD COLUMN direct_airline TEXT")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS alerts_sent (
                pair_key TEXT PRIMARY KEY,
                last_alert_at TEXT NOT NULL,
                last_alert_price REAL NOT NULL
            )
        """)


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _field_varint(field_num: int, value: int) -> bytes:
    return _varint((field_num << 3) | 0) + _varint(value)


def _field_bytes(field_num: int, data: bytes) -> bytes:
    return _varint((field_num << 3) | 2) + _varint(len(data)) + data


def _encode_airport(iata: str) -> bytes:
    return _field_varint(1, 1) + _field_bytes(2, iata.encode("utf-8"))


def _encode_leg(
    date_str: str,
    origin: str,
    destination: str,
    max_stops: int | None = None,
) -> bytes:
    out = _field_bytes(2, date_str.encode("utf-8"))
    if max_stops is not None:
        # No Protobuf do Google Voos, field 5 = max_stops (0 = somente voos diretos / sem escalas)
        out += _field_varint(5, max_stops)
    out += _field_bytes(13, _encode_airport(origin))
    out += _field_bytes(14, _encode_airport(destination))
    return out


def build_google_flights_url(
    dep_date: str,
    ret_date: str,
    direct_only: bool = False,
    for_browser_click: bool = True,
) -> str:
    max_stops = 0 if direct_only else None
    # Bytes idênticos aos gerados pela UI oficial do Google Voos:
    # field 16 = { field 1 = -1 (int64 varint de 10 bytes) }, field 19 = 1 (ida e volta)
    field16_default = b"\x82\x01\x0b\x08\xff\xff\xff\xff\xff\xff\xff\xff\xff\x01"
    payload = (
        _field_varint(1, 28)
        + _field_varint(2, 2)
        + _field_bytes(3, _encode_leg(dep_date, ORIGIN, DESTINATION, max_stops=max_stops))
        + _field_bytes(3, _encode_leg(ret_date, DESTINATION, ORIGIN, max_stops=max_stops))
        + _field_varint(8, 1)            # 1 passageiro adulto
        + _field_varint(9, 1)            # Classe econômica
        + _field_varint(14, 1)           # Flag padrão da UI
        + field16_default
        + _field_varint(19, 1)           # Ida e volta (ROUND_TRIP)
    )
    tfs = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    path = "/travel/flights/search" if for_browser_click else "/travel/flights"
    return f"https://www.google.com{path}?tfs={tfs}&curr=BRL&hl=pt-BR&gl=BR"


def normalize_airline_name(name: str) -> str:
    upper = name.strip().upper()
    if upper == "GOL":
        return "GOL"
    if upper == "LATAM":
        return "LATAM"
    if upper == "AZUL":
        return "Azul"
    if upper == "COPA":
        return "Copa"
    return name.strip() or "Companhia"


def extract_ds1_from_html(raw_html: str) -> list | None:
    """Extrai o array JSON do bloco AF_initDataCallback({key: 'ds:1', ..., data: [...]}) via raw_decode."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"AF_initDataCallback\(\s*\{", raw_html):
        header_window = raw_html[match.start() : match.start() + 260]
        if not re.search(r"key\s*:\s*['\"]ds:1['\"]", header_window):
            continue
        data_match = re.search(r"\bdata\s*:\s*", raw_html[match.start() : match.start() + 400])
        if not data_match:
            continue
        json_start = match.start() + data_match.end()
        try:
            parsed, _ = decoder.raw_decode(raw_html, json_start)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def parse_flights_from_dataset(dataset: list) -> list[FlightOption]:
    """Interpreta a estrutura oficial de voos (data[2][0] = melhores voos, data[3][0] = outros voos)."""
    options: list[FlightOption] = []
    if not isinstance(dataset, list):
        return options

    for group_idx in (2, 3):
        if group_idx >= len(dataset):
            continue
        group = dataset[group_idx]
        if not (isinstance(group, list) and group and isinstance(group[0], list)):
            continue

        for item in group[0]:
            if not (isinstance(item, list) and len(item) >= 2):
                continue
            flight_info = item[0]
            price_wrapper = item[1]
            if not (isinstance(flight_info, list) and isinstance(price_wrapper, list) and price_wrapper):
                continue

            price_tuple = price_wrapper[0]
            price_val = None
            if isinstance(price_tuple, list) and len(price_tuple) >= 2 and isinstance(price_tuple[1], (int, float)):
                price_val = float(price_tuple[1])
            if not price_val or not (200 <= price_val <= 50000):
                continue

            raw_airlines = flight_info[1] if len(flight_info) > 1 and isinstance(flight_info[1], list) else []
            airlines = [normalize_airline_name(str(a)) for a in raw_airlines if a]
            airline_str = " / ".join(airlines) if airlines else normalize_airline_name(str(flight_info[0] or "Companhia"))

            segments = flight_info[2] if len(flight_info) > 2 and isinstance(flight_info[2], list) else []
            num_segments = len(segments) if segments else 1
            stops = max(0, num_segments - 1)
            is_direct = num_segments == 1

            duration_min = (
                int(flight_info[9])
                if len(flight_info) > 9 and isinstance(flight_info[9], (int, float))
                else None
            )

            flight_code = None
            if segments and isinstance(segments[0], list) and len(segments[0]) > 22:
                carrier_info = segments[0][22]
                if isinstance(carrier_info, list) and len(carrier_info) >= 2:
                    flight_code = f"{carrier_info[0]} {carrier_info[1]}"

            options.append(
                FlightOption(
                    price=price_val,
                    airline=airline_str,
                    is_direct=is_direct,
                    stops=stops,
                    duration_min=duration_min,
                    flight_code=flight_code,
                )
            )

    return options


def parse_flights_from_rpc_body(body_text: str) -> list[FlightOption]:
    """Extrai voos da resposta XHR interna GetShoppingResults (formato batchexecute wrb.fr)."""
    options: list[FlightOption] = []
    cleaned = body_text.lstrip(")]}'\n\r ")
    for line in cleaned.splitlines():
        line = line.strip()
        if not line.startswith("["):
            continue
        try:
            outer = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(outer, list):
            continue
        for entry in outer:
            if (
                isinstance(entry, list)
                and len(entry) >= 3
                and entry[0] == "wrb.fr"
                and isinstance(entry[2], str)
            ):
                try:
                    inner = json.loads(entry[2])
                    options.extend(parse_flights_from_dataset(inner))
                except json.JSONDecodeError:
                    continue
    return options


def fetch_flights_via_http(
    session: requests.Session,
    url: str,
) -> list[FlightOption] | None:
    """Camada 1 (rápida): busca HTML SSR do Google Voos e extrai o dataset JSON ds:1."""
    resp = session.get(url, timeout=25)
    resp.raise_for_status()
    raw_html = resp.text
    if "sgsync" in resp.url or "<title>Verifying...</title>" in raw_html:
        return None
    ds1 = extract_ds1_from_html(raw_html)
    if not ds1:
        return None
    flights = parse_flights_from_dataset(ds1)
    return flights if flights else None


def extract_price_from_text(text: str) -> float | None:
    unescaped = html_lib.unescape(text).replace("\xa0", " ")
    matches = re.findall(r"(?:R\$|BRL)\s*([\d\.,]+)", unescaped, flags=re.IGNORECASE)
    prices = []
    for raw in matches:
        cleaned = re.sub(r"[.,]\d{2}$", "", raw.strip())
        digits = re.sub(r"[^\d]", "", cleaned)
        if digits:
            val = float(digits)
            if 200 <= val <= 50000:
                prices.append(val)
    return min(prices) if prices else None


def extract_airline_from_text(text: str) -> str:
    found = []
    for name in KNOWN_AIRLINES:
        if re.search(rf"\b{re.escape(name)}\b", text, re.IGNORECASE):
            norm = normalize_airline_name(name)
            if norm not in found:
                found.append(norm)
    return " / ".join(found) if found else "Companhia"


class PlaywrightFallbackFetcher:
    """Camadas 2 e 3: Chromium nativo (headed via Xvfb no CI) + /search?tfs=... + fallback UI."""

    def __init__(self):
        self._pw_cm = None
        self._pw = None
        self._browser = None
        self._context = None
        self._native_ua = None
        self.page = None

    def start(self):
        if self.page is not None:
            return
        from playwright.sync_api import sync_playwright

        use_headed = os.environ.get("PLAYWRIGHT_HEADED", "").strip() == "1"
        headless = not use_headed

        self._pw_cm = sync_playwright()
        self._pw = self._pw_cm.start()
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ]
        try:
            self._browser = self._pw.chromium.launch(headless=headless, args=launch_args)
        except Exception:
            self._browser = self._pw.chromium.launch(channel="chrome", headless=headless, args=launch_args)

        # Usa exatamente a versão/OS real do Chromium instalado para não acionar BotGuard
        probe_page = self._browser.new_page()
        self._native_ua = probe_page.evaluate("() => navigator.userAgent").replace(
            "HeadlessChrome/", "Chrome/"
        )
        probe_page.close()

        self._reset_context()

    def _reset_context(self):
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
        self._context = self._browser.new_context(
            locale="pt-BR",
            timezone_id="America/Sao_Paulo",
            viewport={"width": 1366, "height": 900},
            user_agent=self._native_ua,
        )
        self._context.add_cookies([
            {
                "name": "SOCS",
                "value": GOOGLE_SOCS_COOKIE,
                "domain": ".google.com",
                "path": "/",
            }
        ])
        self.page = self._context.new_page()

    def close(self):
        try:
            if self._context:
                self._context.close()
            if self._browser:
                self._browser.close()
        finally:
            if self._pw:
                self._pw.stop()
            self._browser = None
            self._context = None
            self._pw = None
            self._pw_cm = None
            self.page = None

    def _accept_consent_if_present(self):
        for label in ["Aceitar tudo", "Accept all", "Rejeitar tudo", "Reject all"]:
            try:
                btn = self.page.get_by_role("button", name=label).first
                if btn.is_visible(timeout=1200):
                    btn.click()
                    self.page.wait_for_timeout(1200)
                    return
            except Exception:
                pass

    def _select_airport(self, field_selector: str, iata_code: str):
        page = self.page
        box = page.locator(field_selector).first
        box.click(timeout=10000)
        page.wait_for_timeout(350)
        # Limpa qualquer cidade pré-preenchida por GeoIP (comum em runners nos EUA)
        page.keyboard.press("Control+A")
        page.keyboard.press("Backspace")
        page.wait_for_timeout(150)
        page.keyboard.type(iata_code, delay=65)
        page.wait_for_timeout(900)
        option = page.locator(f'[role="option"]:has-text("{iata_code}")').first
        option.click(timeout=8000)
        page.wait_for_timeout(350)

    def _select_dates_in_calendar(self, dep_date: str, ret_date: str):
        page = self.page
        dep_input = page.locator(
            'input[aria-label*="Partida"]:visible, '
            'input[placeholder*="Partida"]:visible, '
            'input[aria-label*="Departure"]:visible'
        ).first
        dep_input.click(timeout=10000)
        page.wait_for_timeout(550)

        # Se houver botão Redefinir/Reset visível no diálogo, limpa datas anteriores
        reset_btn = page.locator(
            'button:has-text("Redefinir"):visible, button:has-text("Reset"):visible'
        ).first
        if reset_btn.count() > 0:
            try:
                reset_btn.click(timeout=1500)
                page.wait_for_timeout(250)
            except Exception:
                pass

        for target_iso in (dep_date, ret_date):
            for _ in range(18):
                cell = page.locator(f'[data-iso="{target_iso}"]:visible')
                if cell.count() > 0:
                    break
                next_btn = page.locator(
                    'button[aria-label*="Próximo"]:visible, '
                    'button[aria-label*="Next"]:visible, '
                    'button[jsname="KpyLEe"]:visible'
                ).first
                next_btn.click(timeout=5000)
                page.wait_for_timeout(250)

            page.locator(f'[data-iso="{target_iso}"]:visible').first.click(timeout=8000)
            page.wait_for_timeout(300)

        done_btn = page.locator(
            'button:has-text("Concluído"):visible, button:has-text("Done"):visible'
        ).first
        if done_btn.count() > 0:
            done_btn.click(timeout=5000)
            page.wait_for_timeout(350)

    def _extract_dom_cards(self) -> list[FlightOption]:
        raw_cards = self.page.evaluate(r"""() => {
            let items = Array.from(document.querySelectorAll('li.pIav2d'));
            if (items.length === 0) {
                items = Array.from(document.querySelectorAll('li')).filter(li => {
                    const text = (li.innerText || '').trim();
                    return text.length > 20 && text.length < 600;
                });
            }
            const out = [];
            for (const li of items) {
                const text = (li.innerText || '').replace(/\u00a0/g, ' ').trim();
                const aria = (li.getAttribute('aria-label') || '').replace(/\u00a0/g, ' ').trim();
                const combined = text + '\n' + aria;
                if (!/(R\$|BRL|reais)\s*[\d\.,]*/i.test(combined)) continue;
                if (!/(MAO|VCP|\d+\s*h|\d+\s*hr|parada|escalas|direto|stop|nonstop)/i.test(combined)) continue;
                out.push({ text, aria });
            }
            return out;
        }""")

        dom_options: list[FlightOption] = []
        seen = set()
        for card in raw_cards:
            combined = f"{card['text']}\n{card['aria']}"
            price = extract_price_from_text(card["text"]) or extract_price_from_text(card["aria"])
            if not price:
                continue
            sig = (price, card["text"][:45])
            if sig in seen:
                continue
            seen.add(sig)
            is_direct = bool(
                re.search(r"\b(sem escalas|voo direto|direto|nonstop)\b", combined, re.IGNORECASE)
            ) and not bool(re.search(r"\b\d+\s*(parada|escala|stop)", combined, re.IGNORECASE))
            dom_options.append(
                FlightOption(
                    price=price,
                    airline=extract_airline_from_text(combined),
                    is_direct=is_direct,
                    stops=0 if is_direct else 1,
                )
            )
        return dom_options

    def fetch_search_or_interactive(self, dep_date: str, ret_date: str) -> list[FlightOption]:
        """Tenta primeiro a URL oficial /travel/flights/search?tfs=... e, se cair na home vazia, preenche a UI."""
        self.start()
        page = self.page
        search_url = build_google_flights_url(
            dep_date, ret_date, direct_only=False, for_browser_click=True
        )

        page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
        self._accept_consent_if_present()

        # Aguarda eventual redirecionamento sgsync ("Verifying...") terminar
        for _ in range(10):
            title = page.title()
            if "Verifying" not in title and "sgsync" not in page.url:
                break
            page.wait_for_timeout(1200)

        try:
            page.wait_for_selector("li.pIav2d", timeout=16000)
            page.wait_for_timeout(1000)
        except Exception:
            pass

        ds1 = extract_ds1_from_html(page.content())
        if ds1:
            flights = parse_flights_from_dataset(ds1)
            if flights:
                return flights

        dom_options = self._extract_dom_cards()
        if dom_options:
            return dom_options

        # Fallback final: contexto limpo preenchendo o formulário interativo na home
        print(f"[INFO] /search?tfs sem cards em {dep_date}->{ret_date}; tentando busca via formulário...")
        self._reset_context()
        page = self.page
        home_url = "https://www.google.com/travel/flights?curr=BRL&hl=pt-BR&gl=BR"
        page.goto(home_url, wait_until="domcontentloaded", timeout=45000)
        self._accept_consent_if_present()
        page.wait_for_timeout(1500)

        self._select_airport(
            'input[aria-label*="De onde"], input[placeholder*="De onde"], input[aria-label*="Where from"]',
            ORIGIN,
        )
        self._select_airport(
            'input[aria-label*="Para onde"], input[placeholder*="Para onde"], input[aria-label*="Where to"]',
            DESTINATION,
        )
        self._select_dates_in_calendar(dep_date, ret_date)

        search_btn = page.locator(
            'button[aria-label*="Pesquisar"]:visible, '
            'button:has-text("Pesquisar"):visible, '
            'button[aria-label*="Search"]:visible, '
            'button:has-text("Search"):visible'
        ).first
        search_btn.click(timeout=10000)

        try:
            page.wait_for_selector("li.pIav2d", timeout=18000)
            page.wait_for_timeout(1200)
        except Exception:
            pass

        ds1 = extract_ds1_from_html(page.content())
        if ds1:
            flights = parse_flights_from_dataset(ds1)
            if flights:
                return flights

        dom_options = self._extract_dom_cards()
        if not dom_options:
            title = page.title()
            snippet = (page.inner_text("body") or "")[:240].replace("\n", " ")
            print(
                f"[DEBUG] Sem precos no Playwright | URL: {page.url[:95]} | "
                f"Titulo: {title} | Trecho: {snippet}"
            )
        return dom_options


def build_http_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        "Cache-Control": "no-cache",
    })
    session.cookies.set("SOCS", GOOGLE_SOCS_COOKIE, domain=".google.com", path="/")
    return session


def fetch_pair_quote(
    session: requests.Session,
    pw_fetcher: PlaywrightFallbackFetcher,
    dep_date: str,
    ret_date: str,
) -> PairQuote | None:
    click_url = build_google_flights_url(dep_date, ret_date, direct_only=False, for_browser_click=True)
    direct_click_url = build_google_flights_url(dep_date, ret_date, direct_only=True, for_browser_click=True)
    http_url = build_google_flights_url(dep_date, ret_date, direct_only=False, for_browser_click=False)
    http_direct_url = build_google_flights_url(dep_date, ret_date, direct_only=True, for_browser_click=False)

    source = "http-ds1"
    flights = None
    # Se o primeiro par já precisou do Playwright (ex.: IP de datacenter do GitHub Actions),
    # pula tentativas HTTP SSR repetidas nos próximos pares para economizar tempo.
    if pw_fetcher.page is None:
        try:
            flights = fetch_flights_via_http(session, http_url)
        except Exception as exc:
            print(f"[WARN] HTTP SSR falhou em {dep_date}->{ret_date} ({exc}); usando Playwright...")

    if not flights:
        source = "playwright"
        flights = pw_fetcher.fetch_search_or_interactive(dep_date, ret_date)

    if not flights:
        return None

    flights.sort(key=lambda f: (f.price, 0 if f.is_direct else 1))
    min_opt = flights[0]
    top5_prices = [f.price for f in flights[:5]]
    avg_top5 = round(statistics.mean(top5_prices), 2)

    direct_opt: FlightOption | None = None
    if source == "http-ds1":
        try:
            time.sleep(random.uniform(0.5, 1.0))
            strict_direct = fetch_flights_via_http(session, http_direct_url)
            if strict_direct:
                strict_direct.sort(key=lambda f: f.price)
                direct_opt = strict_direct[0]
        except Exception:
            pass

    if direct_opt is None:
        in_list_direct = [f for f in flights if f.is_direct]
        if in_list_direct:
            in_list_direct.sort(key=lambda f: f.price)
            direct_opt = in_list_direct[0]

    return PairQuote(
        dep_date=dep_date,
        ret_date=ret_date,
        min_price=min_opt.price,
        avg_top5_price=avg_top5,
        best_airline=min_opt.airline,
        min_direct_price=direct_opt.price if direct_opt else None,
        direct_airline=direct_opt.airline if direct_opt else None,
        url=click_url,
        direct_url=direct_click_url,
        source=source,
    )


def send_ntfy(
    title: str,
    message: str,
    priority: str = "default",
    tags: str = "airplane",
    click_url: str | None = None,
    dry_run: bool = False,
):
    safe_title = sanitize_header_ascii(title)
    if dry_run:
        print(f"\n[DRY-RUN NTFY] Title: {safe_title} | Priority: {priority} | Click: {click_url}")
        print(message)
        print("-" * 60)
        return

    if not NTFY_TOPIC:
        raise RuntimeError("Secret NTFY_TOPIC nao configurado no GitHub.")
    url = f"https://ntfy.sh/{NTFY_TOPIC}"
    headers = {
        "Title": safe_title,
        "Priority": priority,
        "Tags": tags,
    }
    if click_url:
        headers["Click"] = click_url
    resp = requests.post(
        url,
        data=message.encode("utf-8"),
        headers=headers,
        timeout=15,
    )
    resp.raise_for_status()


def get_7d_baseline(
    conn: sqlite3.Connection,
    dep_date: str,
    ret_date: str,
    column: str = "min_price",
) -> float | None:
    if column not in {"min_price", "min_direct_price"}:
        raise ValueError("Coluna invalida para baseline.")
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    row = conn.execute(
        f"""
        SELECT AVG({column})
        FROM price_history
        WHERE dep_date = ? AND ret_date = ? AND checked_at >= ? AND {column} IS NOT NULL
        """,
        (dep_date, ret_date, since),
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else None


def should_alert(conn: sqlite3.Connection, pair_key: str, current_price: float) -> bool:
    row = conn.execute(
        "SELECT last_alert_at, last_alert_price FROM alerts_sent WHERE pair_key = ?",
        (pair_key,),
    ).fetchone()
    if not row:
        return True

    last_time = datetime.fromisoformat(row[0])
    if last_time.tzinfo is None:
        last_time = last_time.replace(tzinfo=timezone.utc)
    last_price = float(row[1])

    if current_price <= (last_price - MIN_FURTHER_DROP_BRL):
        return True
    if datetime.now(timezone.utc) - last_time >= timedelta(hours=COOLDOWN_HOURS):
        return True
    return False


def record_alert(conn: sqlite3.Connection, pair_key: str, now_iso: str, price: float):
    conn.execute(
        """
        INSERT OR REPLACE INTO alerts_sent
        (pair_key, last_alert_at, last_alert_price)
        VALUES (?, ?, ?)
        """,
        (pair_key, now_iso, price),
    )
    conn.commit()


def run_check(dry_run: bool = False):
    now_iso = datetime.now(timezone.utc).isoformat()
    session = build_http_session()
    pw_fetcher = PlaywrightFallbackFetcher()
    collected = 0

    try:
        with sqlite3.connect(DB_PATH) as conn:
            for dep in DEPARTURE_DATES:
                for ret in RETURN_DATES:
                    d_fmt = f"{dep[8:]}/{dep[5:7]}"
                    r_fmt = f"{ret[8:]}/{ret[5:7]}"
                    try:
                        quote = fetch_pair_quote(session, pw_fetcher, dep, ret)
                        if not quote:
                            print(f"[FALHA] Sem dados para {dep} -> {ret}")
                            continue

                        collected += 1
                        baseline_general = get_7d_baseline(conn, dep, ret, "min_price")
                        baseline_direct = get_7d_baseline(conn, dep, ret, "min_direct_price")

                        conn.execute(
                            """
                            INSERT INTO price_history
                            (checked_at, dep_date, ret_date, min_price, avg_price, best_airline,
                             min_direct_price, direct_airline)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                now_iso,
                                dep,
                                ret,
                                quote.min_price,
                                quote.avg_top5_price,
                                quote.best_airline,
                                quote.min_direct_price,
                                quote.direct_airline,
                            ),
                        )
                        conn.commit()

                        direct_label = (
                            f"{fmt_brl(quote.min_direct_price)} ({quote.direct_airline})"
                            if quote.min_direct_price is not None
                            else "N/D"
                        )
                        print(
                            f"[OK:{quote.source}] {dep} -> {ret}: "
                            f"min={fmt_brl(quote.min_price)} ({quote.best_airline}) | "
                            f"direto={direct_label} | top5={fmt_brl(quote.avg_top5_price)}"
                        )

                        # 1) Avaliação de alerta de queda no menor preço geral
                        drop_pct = (
                            ((baseline_general - quote.min_price) / baseline_general) * 100.0
                            if baseline_general
                            else 0.0
                        )
                        is_general_drop = (quote.min_price <= TARGET_PRICE_BRL) or (
                            baseline_general is not None and drop_pct >= DROP_THRESHOLD_PCT
                        )
                        pair_key = f"{dep}_{ret}"
                        alerted_general = False

                        if is_general_drop and should_alert(conn, pair_key, quote.min_price):
                            reason = (
                                f"{drop_pct:.1f}% abaixo da média 7d ({fmt_brl(baseline_general)})"
                                if baseline_general and drop_pct >= DROP_THRESHOLD_PCT
                                else f"abaixo do alvo de {fmt_brl(TARGET_PRICE_BRL)}"
                            )
                            msg = (
                                f"Trecho: {ORIGIN} -> {DESTINATION}\n"
                                f"Datas: {d_fmt} a {r_fmt}\n"
                                f"Menor preço agora: {fmt_brl(quote.min_price)} ({quote.best_airline})\n"
                                f"Menor voo direto: {direct_label}\n"
                                f"Média top 5 agora: {fmt_brl(quote.avg_top5_price)}\n"
                                f"Motivo: {reason}\n"
                                f"Link: {quote.url}"
                            )
                            send_ntfy(
                                title=f"QUEDA DE PRECO: {fmt_brl(quote.min_price)} ({d_fmt}->{r_fmt})",
                                message=msg,
                                priority="urgent",
                                tags="rotating_light,airplane",
                                click_url=quote.url,
                                dry_run=dry_run,
                            )
                            if not dry_run:
                                record_alert(conn, pair_key, now_iso, quote.min_price)
                            alerted_general = True

                        # 2) Avaliação opcional de queda expressiva em voo direto (Azul)
                        if not alerted_general and quote.min_direct_price is not None:
                            direct_drop_pct = (
                                ((baseline_direct - quote.min_direct_price) / baseline_direct) * 100.0
                                if baseline_direct
                                else 0.0
                            )
                            is_direct_drop = (quote.min_direct_price <= TARGET_DIRECT_PRICE_BRL) or (
                                baseline_direct is not None and direct_drop_pct >= DROP_THRESHOLD_PCT
                            )
                            direct_key = f"{dep}_{ret}_direct"
                            if is_direct_drop and should_alert(conn, direct_key, quote.min_direct_price):
                                reason = (
                                    f"{direct_drop_pct:.1f}% abaixo da média 7d do direto ({fmt_brl(baseline_direct)})"
                                    if baseline_direct and direct_drop_pct >= DROP_THRESHOLD_PCT
                                    else f"abaixo do alvo de voo direto ({fmt_brl(TARGET_DIRECT_PRICE_BRL)})"
                                )
                                msg = (
                                    f"Trecho DIRETO: {ORIGIN} -> {DESTINATION}\n"
                                    f"Datas: {d_fmt} a {r_fmt}\n"
                                    f"Menor direto agora: {fmt_brl(quote.min_direct_price)} ({quote.direct_airline})\n"
                                    f"Menor geral (c/ escala): {fmt_brl(quote.min_price)} ({quote.best_airline})\n"
                                    f"Motivo: {reason}\n"
                                    f"Link direto: {quote.direct_url}"
                                )
                                send_ntfy(
                                    title=f"VOO DIRETO EM QUEDA: {fmt_brl(quote.min_direct_price)} ({d_fmt}->{r_fmt})",
                                    message=msg,
                                    priority="urgent",
                                    tags="rotating_light,airplane",
                                    click_url=quote.direct_url,
                                    dry_run=dry_run,
                                )
                                if not dry_run:
                                    record_alert(conn, direct_key, now_iso, quote.min_direct_price)

                    except Exception as exc:
                        print(f"[ERRO] {dep} -> {ret}: {exc}")

                    time.sleep(random.uniform(1.0, 2.2))
    finally:
        pw_fetcher.close()
        session.close()

    print(f"[RESUMO CHECK] Combinações coletadas com sucesso: {collected}/6")


def run_daily_summary(dry_run: bool = False):
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT dep_date, ret_date,
                   ROUND(AVG(min_price), 0) AS avg_min_24h,
                   ROUND(AVG(avg_price), 0) AS avg_top5_24h,
                   MIN(min_price) AS lowest_24h,
                   MIN(min_direct_price) AS lowest_direct_24h
            FROM price_history
            WHERE checked_at >= ?
            GROUP BY dep_date, ret_date
            ORDER BY lowest_24h ASC
            """,
            (since,),
        ).fetchall()

    if not rows:
        send_ntfy(
            "Resumo Diario MAO -> VCP",
            "Nenhum dado coletado nas últimas 24h. Verifique a aba Actions no GitHub.",
            priority="low",
            dry_run=dry_run,
        )
        return

    lines = ["Resumo das últimas 24h (MAO -> VCP):\n"]
    for dep, ret, avg_min, avg_top5, lowest, lowest_direct in rows:
        d_fmt = f"{dep[8:]}/{dep[5:7]}"
        r_fmt = f"{ret[8:]}/{ret[5:7]}"
        direct_part = f" | direto {fmt_brl(lowest_direct)}" if lowest_direct is not None else ""
        lines.append(
            f"• {d_fmt}->{r_fmt}: mín {fmt_brl(lowest)}{direct_part} | "
            f"méd. mín {fmt_brl(avg_min)} | top 5 {fmt_brl(avg_top5)}"
        )

    best_dep, best_ret = rows[0][0], rows[0][1]
    send_ntfy(
        title="Resumo Diario de Voos MAO -> VCP",
        message="\n".join(lines),
        priority="default",
        tags="bar_chart,airplane",
        click_url=build_google_flights_url(best_dep, best_ret),
        dry_run=dry_run,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Coleta preços e avalia alertas de queda")
    parser.add_argument("--daily", action="store_true", help="Envia resumo consolidado das últimas 24h")
    parser.add_argument("--dry-run", action="store_true", help="Imprime notificações no console sem enviar ao ntfy.sh")
    args = parser.parse_args()

    init_db()
    if args.check:
        run_check(dry_run=args.dry_run)
    if args.daily:
        run_daily_summary(dry_run=args.dry_run)

import argparse
import base64
import os
import random
import re
import sqlite3
import statistics
import time
from datetime import datetime, timedelta, timezone
import requests
from playwright.sync_api import sync_playwright

# ================= CONFIGURAÇÕES =================
ORIGIN = "MAO"
DESTINATION = "VCP"
DEPARTURE_DATES = ["2027-02-14", "2027-02-15", "2027-02-16"]
RETURN_DATES = ["2027-02-17", "2027-02-18"]

# Gatilhos de alerta instantâneo
TARGET_PRICE_BRL = 1450.0      # Alerta imediato se baixar deste valor
DROP_THRESHOLD_PCT = 12.0      # Ou se cair 12% ou mais abaixo da média de 7 dias
COOLDOWN_HOURS = 6             # Evita repetir o mesmo alerta por 6 horas
MIN_FURTHER_DROP_BRL = 50.0    # Reenvia antes das 6h se cair mais R$ 50

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
DB_PATH = "voos_mao_vcp.db"
KNOWN_AIRLINES = ["Azul", "LATAM", "GOL", "Avianca", "Copa", "Voepass"]
# =================================================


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
                best_airline TEXT
            )
        """)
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


def _encode_leg(date_str: str, origin: str, destination: str) -> bytes:
    return (
        _field_bytes(2, date_str.encode("utf-8"))
        + _field_bytes(13, _encode_airport(origin))
        + _field_bytes(14, _encode_airport(destination))
    )


def build_google_flights_url(dep_date: str, ret_date: str) -> str:
    payload = (
        _field_varint(1, 28)
        + _field_varint(2, 2)
        + _field_bytes(3, _encode_leg(dep_date, ORIGIN, DESTINATION))
        + _field_bytes(3, _encode_leg(ret_date, DESTINATION, ORIGIN))
        + _field_varint(8, 1)   # 1 adulto
        + _field_varint(9, 1)   # Econômica
        + _field_varint(14, 1)  # Ida e volta
    )
    tfs = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"https://www.google.com/travel/flights/search?tfs={tfs}&curr=BRL&hl=pt-BR&gl=BR"


def extract_price_from_text(text: str) -> float | None:
    matches = re.findall(r"(?:R\$|BRL)\s*([\d\.,]+)", text, flags=re.IGNORECASE)
    prices = []
    for raw in matches:
        cleaned = re.sub(r"[.,]\d{2}$", "", raw.strip())
        digits = re.sub(r"[^\d]", "", cleaned)
        if digits:
            val = float(digits)
            if 300 <= val <= 30000:
                prices.append(val)
    return min(prices) if prices else None


def extract_airline_from_text(text: str) -> str:
    found = [name for name in KNOWN_AIRLINES if re.search(rf"\b{name}\b", text, re.IGNORECASE)]
    return " / ".join(found) if found else "Companhia"


def accept_consent_if_present(page):
    for label in ["Aceitar tudo", "Accept all", "Rejeitar tudo", "Reject all"]:
        try:
            btn = page.get_by_role("button", name=label).first
            if btn.is_visible(timeout=1500):
                btn.click()
                page.wait_for_timeout(1500)
                return
        except Exception:
            pass


def send_ntfy(
    title: str,
    message: str,
    priority: str = "default",
    tags: str = "airplane",
    click_url: str | None = None,
):
    if not NTFY_TOPIC:
        raise RuntimeError("Secret NTFY_TOPIC nao configurado no GitHub.")
    url = f"https://ntfy.sh/{NTFY_TOPIC}"
    headers = {
        "Title": title,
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


def fetch_pair_prices(page, dep_date: str, ret_date: str):
    url = build_google_flights_url(dep_date, ret_date)
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    accept_consent_if_present(page)

    try:
        page.wait_for_function(
            r"""() => {
                const t = document.body ? document.body.innerText : '';
                const m = t.match(/(R\$|BRL)\s*[\d\.,]+/g);
                return m && m.length >= 2;
            }""",
            timeout=20000,
        )
    except Exception:
        pass

    page.wait_for_timeout(3000)

    raw_cards = page.evaluate(r"""() => {
        let items = Array.from(document.querySelectorAll('li.pIav2d'));
        if (items.length === 0) {
            items = Array.from(document.querySelectorAll('li')).filter(li => {
                const text = (li.innerText || '').trim();
                return text.length > 20 && text.length < 600;
            });
        }
        const results = [];
        for (const li of items) {
            const text = (li.innerText || '').trim();
            const aria = (li.getAttribute('aria-label') || '').trim();
            const combined = text + '\n' + aria;
            if (!/(R\$|BRL)\s*[\d\.,]+/i.test(combined)) continue;
            if (!/(MAO|VCP|\d+\s*h|\d+\s*hr|parada|direto|stop|nonstop)/i.test(combined)) continue;
            results.push({ text, aria });
        }
        return results;
    }""")

    parsed = []
    seen = set()
    for card in raw_cards:
        combined = f"{card['text']}\n{card['aria']}"
        price = extract_price_from_text(card["text"]) or extract_price_from_text(card["aria"])
        if not price:
            continue
        airline = extract_airline_from_text(combined)
        sig = (price, card["text"][:40])
        if sig in seen:
            continue
        seen.add(sig)
        parsed.append((price, airline))

    if not parsed:
        aria_labels = page.evaluate(r"""() => {
            return Array.from(document.querySelectorAll('[aria-label]'))
                .map(el => el.getAttribute('aria-label') || '')
                .filter(a => /(reais|R\$|BRL)/i.test(a) && /(ida e volta|round trip|voo|flight)/i.test(a));
        }""")
        for label in aria_labels:
            m = re.search(r"(\d[\d\.,]*)\s*reais", label, flags=re.IGNORECASE)
            price = None
            if m:
                digits = re.sub(r"[^\d]", "", re.sub(r"[.,]\d{2}$", "", m.group(1)))
                if digits and 300 <= float(digits) <= 30000:
                    price = float(digits)
            if not price:
                price = extract_price_from_text(label)
            if price:
                parsed.append((price, extract_airline_from_text(label)))

    if not parsed:
        title = page.title()
        snippet = (page.inner_text("body") or "")[:250].replace("\n", " ")
        print(f"[DEBUG] Sem precos em {dep_date}->{ret_date} | URL: {page.url[:90]} | Titulo: {title} | Trecho: {snippet}")
        return None

    parsed.sort(key=lambda x: x[0])
    top_prices = [p for p, _ in parsed[:5]]
    min_price, best_airline = parsed[0]
    avg_price = round(statistics.mean(top_prices), 2)
    return min_price, avg_price, best_airline, url


def get_7d_baseline(conn, dep_date: str, ret_date: str) -> float | None:
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    row = conn.execute(
        """
        SELECT AVG(min_price)
        FROM price_history
        WHERE dep_date = ? AND ret_date = ? AND checked_at >= ?
        """,
        (dep_date, ret_date, since),
    ).fetchone()
    return row[0] if row and row[0] else None


def should_alert(conn, pair_key: str, current_price: float) -> bool:
    row = conn.execute(
        "SELECT last_alert_at, last_alert_price FROM alerts_sent WHERE pair_key = ?",
        (pair_key,),
    ).fetchone()
    if not row:
        return True

    last_time = datetime.fromisoformat(row[0])
    last_price = row[1]

    if current_price <= (last_price - MIN_FURTHER_DROP_BRL):
        return True
    if datetime.now(timezone.utc) - last_time >= timedelta(hours=COOLDOWN_HOURS):
        return True
    return False


def run_check():
    now_iso = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn, sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="pt-BR",
            timezone_id="America/Sao_Paulo",
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()
        try:
            for dep in DEPARTURE_DATES:
                for ret in RETURN_DATES:
                    try:
                        result = fetch_pair_prices(page, dep, ret)
                        if not result:
                            continue

                        min_price, avg_price, airline, url = result
                        baseline_7d = get_7d_baseline(conn, dep, ret)

                        conn.execute(
                            """
                            INSERT INTO price_history
                            (checked_at, dep_date, ret_date, min_price, avg_price, best_airline)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (now_iso, dep, ret, min_price, avg_price, airline),
                        )
                        conn.commit()
                        print(f"[OK] {dep} -> {ret}: min=R$ {min_price:.0f} avg=R$ {avg_price:.0f} ({airline})")

                        drop_pct = (
                            ((baseline_7d - min_price) / baseline_7d) * 100
                            if baseline_7d
                            else 0.0
                        )
                        is_drop = (min_price <= TARGET_PRICE_BRL) or (
                            baseline_7d is not None and drop_pct >= DROP_THRESHOLD_PCT
                        )

                        pair_key = f"{dep}_{ret}"
                        if is_drop and should_alert(conn, pair_key, min_price):
                            reason = (
                                f"{drop_pct:.1f}% abaixo da média 7d (R$ {baseline_7d:.0f})"
                                if baseline_7d and drop_pct >= DROP_THRESHOLD_PCT
                                else f"abaixo do alvo de R$ {TARGET_PRICE_BRL:.0f}"
                            )
                            msg = (
                                f"Trecho: {ORIGIN} -> {DESTINATION}\n"
                                f"Datas: {dep[8:]}/{dep[5:7]} a {ret[8:]}/{ret[5:7]}\n"
                                f"Menor preço agora: R$ {min_price:,.0f} ({airline})\n"
                                f"Média top 5 agora: R$ {avg_price:,.0f}\n"
                                f"Motivo: {reason}\n"
                                f"Link: {url}"
                            )
                            send_ntfy(
                                title=f"QUEDA DE PRECO: R$ {min_price:,.0f} ({dep[8:]}/{dep[5:7]}->{ret[8:]}/{ret[5:7]})",
                                message=msg,
                                priority="urgent",
                                tags="rotating_light,airplane",
                                click_url=url,
                            )
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO alerts_sent
                                (pair_key, last_alert_at, last_alert_price)
                                VALUES (?, ?, ?)
                                """,
                                (pair_key, now_iso, min_price),
                            )
                            conn.commit()

                    except Exception as e:
                        print(f"[ERRO] {dep} -> {ret}: {e}")

                    time.sleep(random.uniform(2.0, 4.0))
        finally:
            browser.close()


def run_daily_summary():
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT dep_date, ret_date,
                   ROUND(AVG(min_price), 0) AS avg_min_24h,
                   ROUND(AVG(avg_price), 0) AS avg_top5_24h,
                   MIN(min_price) AS lowest_24h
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
        )
        return

    lines = ["Resumo das últimas 24h (MAO -> VCP):\n"]
    for dep, ret, avg_min, avg_top5, lowest in rows:
        d_fmt = f"{dep[8:]}/{dep[5:7]}"
        r_fmt = f"{ret[8:]}/{ret[5:7]}"
        lines.append(
            f"• {d_fmt} -> {r_fmt}: menor R$ {lowest:,.0f} | média mín. R$ {avg_min:,.0f} | média top 5 R$ {avg_top5:,.0f}"
        )

    best_dep, best_ret = rows[0][0], rows[0][1]
    send_ntfy(
        title="Resumo Diario de Voos MAO -> VCP",
        message="\n".join(lines),
        priority="default",
        tags="bar_chart,airplane",
        click_url=build_google_flights_url(best_dep, best_ret),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--daily", action="store_true")
    args = parser.parse_args()

    init_db()
    if args.check:
        run_check()
    if args.daily:
        run_daily_summary()

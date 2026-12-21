import argparse
import inspect
import os
import random
import re
import sqlite3
import statistics
import time
from datetime import datetime, timedelta, timezone
import fast_flights as ff
import requests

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


def parse_price(raw_price) -> float | None:
    if raw_price is None:
        return None
    if isinstance(raw_price, (int, float)):
        return float(raw_price)
    text = str(raw_price).strip()
    text = re.sub(r"[.,]\d{2}$", "", text)
    digits = re.sub(r"[^\d]", "", text)
    return float(digits) if digits else None


def send_ntfy(title: str, message: str, priority: str = "default", tags: str = "airplane"):
    if not NTFY_TOPIC:
        raise RuntimeError("Secret NTFY_TOPIC nao configurado no GitHub.")
    url = f"https://ntfy.sh/{NTFY_TOPIC}"
    resp = requests.post(
        url,
        data=message.encode("utf-8"),
        headers={
            "Title": title,
            "Priority": priority,
            "Tags": tags,
        },
        timeout=15,
    )
    resp.raise_for_status()


def fetch_pair_prices(dep_date: str, ret_date: str):
    if hasattr(ff, "create_query") and hasattr(ff, "FlightQuery"):
        kwargs = dict(
            flights=[
                ff.FlightQuery(date=dep_date, from_airport=ORIGIN, to_airport=DESTINATION),
                ff.FlightQuery(date=ret_date, from_airport=DESTINATION, to_airport=ORIGIN),
            ],
            seat="economy",
            trip="round-trip",
            passengers=ff.Passengers(adults=1),
        )
        if "currency" in inspect.signature(ff.create_query).parameters:
            kwargs["currency"] = "BRL"
        res = ff.get_flights(ff.create_query(**kwargs))
    else:
        kwargs = dict(
            flight_data=[
                ff.FlightData(date=dep_date, from_airport=ORIGIN, to_airport=DESTINATION),
                ff.FlightData(date=ret_date, from_airport=DESTINATION, to_airport=ORIGIN),
            ],
            trip="round-trip",
            seat="economy",
            passengers=ff.Passengers(adults=1),
        )
        sig = inspect.signature(ff.get_flights).parameters
        if "fetch_mode" in sig:
            kwargs["fetch_mode"] = "common"
        if "currency" in sig:
            kwargs["currency"] = "BRL"
        res = ff.get_flights(**kwargs)

    flights = getattr(res, "flights", res) or []
    parsed = []
    for f in flights:
        price = parse_price(getattr(f, "price", None))
        if price and price > 0:
            airline = (
                getattr(f, "name", None)
                or ", ".join(getattr(f, "airlines", []))
                or "Companhia"
            )
            parsed.append((price, airline))

    if not parsed:
        return None

    parsed.sort(key=lambda x: x[0])
    top_prices = [p for p, _ in parsed[:5]]
    min_price, best_airline = parsed[0]
    avg_price = round(statistics.mean(top_prices), 2)
    return min_price, avg_price, best_airline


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
    with sqlite3.connect(DB_PATH) as conn:
        for dep in DEPARTURE_DATES:
            for ret in RETURN_DATES:
                try:
                    result = fetch_pair_prices(dep, ret)
                    if not result:
                        print(f"[AVISO] Sem resultados para {dep} -> {ret}")
                        continue

                    min_price, avg_price, airline = result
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
                    print(f"[OK] {dep} -> {ret}: min={min_price:.0f} avg={avg_price:.0f} ({airline})")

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
                            f"Datas: {dep} a {ret}\n"
                            f"Menor preço agora: R$ {min_price:,.0f} ({airline})\n"
                            f"Média top 5 agora: R$ {avg_price:,.0f}\n"
                            f"Motivo: {reason}"
                        )
                        send_ntfy(
                            title=f"QUEDA DE PRECO: R$ {min_price:,.0f} ({dep[8:]}/{dep[5:7]}->{ret[8:]}/{ret[5:7]})",
                            message=msg,
                            priority="urgent",
                            tags="rotating_light,airplane",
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

                time.sleep(random.uniform(3.0, 6.0))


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

    send_ntfy(
        title="Resumo Diario de Voos MAO -> VCP",
        message="\n".join(lines),
        priority="default",
        tags="bar_chart,airplane",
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

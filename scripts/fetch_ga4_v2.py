"""
fetch_ga4_v2.py — Coleta diária da propriedade NOVA do GA4 (546037076).

Propriedade criada a partir do Plano de Mensuração da Métricas Boss.
  - Site: fluxo web G-V49N6Z7S8T, no ar desde 16/12/2026.
  - App: entra na mesma propriedade em janeiro de 2027.

Este script NÃO substitui o fetch_ga4.py nem o fetch_ga4_app.py. As duas coletas
rodam em paralelo enquanto a tag antiga estiver ativa, para comparar as propriedades
nos mesmos dias. O histórico da propriedade antiga continua em data/history.ndjson
e data/history_app.ndjson, sem alteração.

Grão: um registro por dia e por plataforma do GA4 (web, android, ios). Assim o app
aparece sozinho quando passar a enviar para esta propriedade.

Saídas:
  data/history_v2.ndjson  → histórico bruto (append; dedup por data + plataforma)
  data_v2.json            → export consolidado lido pela importação do Supabase

Modos:
  HISTÓRICO — FORCE_REPROCESS=true ou arquivo vazio: coleta de 16/12/2026 até ontem
  DIÁRIO    — padrão: recoleta os últimos 3 dias (dados do GA4 fecham em ~72h)

Secrets:
  GA4_CREDENTIALS_JSON → JSON da conta de serviço
  (ga4-dashboard-github@analytics-dashboard-497114.iam.gserviceaccount.com,
   com papel Leitor na propriedade 546037076)
"""

import datetime
import json
import os
import sys
import time

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

GA4_PROPERTY_ID = os.environ.get("GA4_V2_PROPERTY_ID", "546037076")
HISTORY_START = datetime.date(2026, 12, 16)
HISTORY_FILE = "data/history_v2.ndjson"
EXPORT_FILE = "data_v2.json"
DAILY_REFRESH_DAYS = 3
MAX_RETRIES = 3
SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]

# Funil do Plano de Mensuração, na ordem da jornada.
FUNIL = [
    "search", "view_result_search", "view_item", "select_item",
    "seat_selection", "seat_upgrade", "add_to_cart", "login_checkout",
    "begin_checkout", "add_payment_info", "purchase", "nps_transaction",
]

CANAIS = {
    "organic search": "organico",
    "direct": "direto",
    "paid search": "pago",
    "organic social": "social",
    "email": "email",
    "referral": "referral",
}


def plataforma_de(valor):
    v = (valor or "").strip().lower()
    return {"web": "web", "android": "android", "ios": "ios"}.get(v, v or "outra")


def get_service():
    info = json.loads(os.environ["GA4_CREDENTIALS_JSON"])
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    return build("analyticsdata", "v1beta", credentials=creds, cache_discovery=False)


def run_report(service, start, end, dimensions, metrics, dim_filter=None):
    """RunReport com paginação e retry em erros transitórios."""
    rows, offset = [], 0
    while True:
        body = {
            "dateRanges": [{"startDate": start, "endDate": end}],
            "dimensions": [{"name": d} for d in dimensions],
            "metrics": [{"name": m} for m in metrics],
            "limit": 100000,
            "offset": offset,
        }
        if dim_filter:
            body["dimensionFilter"] = dim_filter
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                resp = (
                    service.properties()
                    .runReport(property=f"properties/{GA4_PROPERTY_ID}", body=body)
                    .execute()
                )
                break
            except HttpError as e:
                if e.resp.status in (429, 500, 503) and attempt < MAX_RETRIES:
                    time.sleep(2 ** attempt)
                else:
                    raise
        page = resp.get("rows", [])
        rows.extend(page)
        total = int(resp.get("rowCount", 0))
        offset += len(page)
        if not page or offset >= total:
            return rows


def num(v, cast=int):
    try:
        return cast(float(v))
    except (TypeError, ValueError):
        return cast(0)


def iso(ga_date):
    return f"{ga_date[:4]}-{ga_date[4:6]}-{ga_date[6:]}"


def novo_registro(data, plataforma):
    r = {
        "data": data, "plataforma": plataforma, "propriedade": GA4_PROPERTY_ID,
        "sessoes": 0, "usuarios": 0, "novos_usuarios": 0, "compras": 0,
        "taxa_rejeicao_pct": 0.0, "duracao_media_seg": 0.0, "pageviews": 0,
        "dispositivo": {}, "canal_sessoes": {}, "canal_compras": {},
        "funil": {e: 0 for e in FUNIL}, "funil_dispositivo": {},
        "nps": {},
    }
    return r


def coletar(service, start, end):
    reg = {}

    def get(row, n_dims):
        d = [x["value"] for x in row["dimensionValues"]]
        key = (iso(d[0]), plataforma_de(d[1]))
        if key not in reg:
            reg[key] = novo_registro(*key)
        return reg[key], d[2:], row["metricValues"]

    # 1. Métricas gerais
    for row in run_report(service, start, end, ["date", "platform"],
                          ["sessions", "totalUsers", "newUsers", "transactions",
                           "bounceRate", "averageSessionDuration", "screenPageViews"]):
        r, _, v = get(row, 2)
        r["sessoes"] = num(v[0]["value"])
        r["usuarios"] = num(v[1]["value"])
        r["novos_usuarios"] = num(v[2]["value"])
        r["compras"] = num(v[3]["value"])
        r["taxa_rejeicao_pct"] = round(num(v[4]["value"], float) * 100, 2)
        r["duracao_media_seg"] = round(num(v[5]["value"], float), 2)
        r["pageviews"] = num(v[6]["value"])

    # 2. Por dispositivo
    for row in run_report(service, start, end, ["date", "platform", "deviceCategory"],
                          ["sessions", "transactions", "totalUsers"]):
        r, d, v = get(row, 2)
        r["dispositivo"][d[0].lower()] = {
            "sessoes": num(v[0]["value"]), "compras": num(v[1]["value"]),
            "usuarios": num(v[2]["value"]),
        }

    # 3. Por canal
    for row in run_report(service, start, end, ["date", "platform", "sessionDefaultChannelGroup"],
                          ["sessions", "transactions"]):
        r, d, v = get(row, 2)
        canal = CANAIS.get(d[0].lower(), "outros")
        r["canal_sessoes"][canal] = r["canal_sessoes"].get(canal, 0) + num(v[0]["value"])
        r["canal_compras"][canal] = r["canal_compras"].get(canal, 0) + num(v[1]["value"])

    # 4. Funil por evento e dispositivo
    filtro = {"filter": {"fieldName": "eventName",
                         "inListFilter": {"values": FUNIL}}}
    for row in run_report(service, start, end,
                          ["date", "platform", "eventName", "deviceCategory"],
                          ["eventCount"], dim_filter=filtro):
        r, d, v = get(row, 2)
        evento, dev = d[0], d[1].lower()
        n = num(v[0]["value"])
        r["funil"][evento] = r["funil"].get(evento, 0) + n
        r["funil_dispositivo"].setdefault(dev, {})
        r["funil_dispositivo"][dev][evento] = n

    # 5. NPS (depende da dimensão personalizada nps_number na propriedade nova)
    try:
        filtro = {"filter": {"fieldName": "eventName",
                             "stringFilter": {"value": "nps_transaction"}}}
        for row in run_report(service, start, end,
                              ["date", "platform", "customEvent:nps_number"],
                              ["eventCount"], dim_filter=filtro):
            r, d, v = get(row, 2)
            nota = num(d[0], int) if d[0] not in ("(not set)", "") else None
            if nota is None:
                continue
            r["nps"][str(nota)] = r["nps"].get(str(nota), 0) + num(v[0]["value"])
    except HttpError as e:
        print(f"  AVISO: NPS sem dados na propriedade nova ({e.resp.status}). "
              "Conferir a dimensão personalizada nps_number.")

    return list(reg.values())


def ler_historico():
    if not os.path.exists(HISTORY_FILE):
        return []
    out = []
    with open(HISTORY_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def main():
    ontem = datetime.date.today() - datetime.timedelta(days=1)
    reprocessar = os.environ.get("FORCE_REPROCESS", "false").lower() == "true"
    historico = [] if reprocessar else ler_historico()

    if not historico:
        inicio = HISTORY_START
        print(f"Modo histórico: {inicio} a {ontem}")
    else:
        inicio = max(HISTORY_START, ontem - datetime.timedelta(days=DAILY_REFRESH_DAYS - 1))
        print(f"Modo diário: {inicio} a {ontem}")

    if inicio > ontem:
        print("Nada a coletar.")
        return

    service = get_service()
    novos = coletar(service, inicio.isoformat(), ontem.isoformat())
    print(f"  {len(novos)} registros dia-plataforma coletados")

    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    modo = "w" if reprocessar else "a"
    with open(HISTORY_FILE, modo, encoding="utf-8") as f:
        for r in sorted(novos, key=lambda x: (x["data"], x["plataforma"])):
            r["coletado_em"] = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")

    # Export: último registro por data + plataforma
    final = {}
    for r in ler_historico():
        final[(r["data"], r["plataforma"])] = r
    daily = [final[k] for k in sorted(final)]
    export = {
        "propriedade": GA4_PROPERTY_ID,
        "gerado_em": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "funil_eventos": FUNIL,
        "daily": daily,
    }
    with open(EXPORT_FILE, "w", encoding="utf-8") as f:
        json.dump(export, f, ensure_ascii=False, separators=(",", ":"))
    print(f"  {EXPORT_FILE}: {len(daily)} registros, último dia {daily[-1]['data'] if daily else '-'}")


if __name__ == "__main__":
    try:
        main()
    except HttpError as e:
        print(f"ERRO GA4 {e.resp.status}: {e}")
        if e.resp.status == 403:
            print("A conta de serviço não tem acesso à propriedade 546037076.")
        sys.exit(1)

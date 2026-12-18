"""
fetch_funil_sessoes_antigo.py — Sessões com cada evento do funil nas propriedades ANTIGAS.

Complementa data.json e data_app.json, que contam o total de eventos por etapa.
Aqui cada sessão conta uma vez por etapa, para o painel ler o funil por sessões
também no histórico desde 01/01/2025.

  Site: propriedade 326912205, etapas do site, por deviceCategory.
  App:  propriedade 256859064, etapas do app, por platform
        (android → mobile, ios → desktop, como no data_app.json).

Saída: data/funil_sessoes_antigo.json
  {"site": {"AAAA-MM-DD": {"fs_search": n, "fs_search_mobile": n, ...}}, "app": {...}}

Primeira execução (arquivo ausente) ou FORCE_REPROCESS=true: desde 01/01/2025.
Depois: recoleta os últimos 5 dias.
"""

import datetime
import json
import os
import time

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SAIDA = "data/funil_sessoes_antigo.json"
INICIO = datetime.date(2025, 1, 1)
DIAS_RECOLETA = 5
SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]

PROPRIEDADES = {
    "site": {
        "id": "326912205",
        "eventos": ["search", "view_result_search", "select_item", "seat_selection",
                    "add_to_cart", "login_checkout", "begin_checkout", "purchase"],
        "dim_dev": "deviceCategory",
        "dev": lambda v: v.lower() if v.lower() in ("mobile", "desktop", "tablet") else None,
    },
    "app": {
        "id": os.environ.get("GA4_APP_PROPERTY_ID", "256859064"),
        "eventos": ["search", "view_item", "add_to_cart", "seat_selection",
                    "login_checkout", "begin_checkout", "purchase"],
        "dim_dev": "platform",
        "dev": lambda v: {"android": "mobile", "ios": "desktop"}.get(v.lower(), "tablet"),
    },
}


def servico():
    info = json.loads(os.environ["GA4_CREDENTIALS_JSON"])
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    return build("analyticsdata", "v1beta", credentials=creds, cache_discovery=False)


def relatorio(svc, prop, ini, fim, dims, eventos):
    linhas, offset = [], 0
    while True:
        body = {
            "dateRanges": [{"startDate": ini, "endDate": fim}],
            "dimensions": [{"name": d} for d in dims],
            "metrics": [{"name": "sessions"}],
            "dimensionFilter": {"filter": {"fieldName": "eventName",
                                           "inListFilter": {"values": eventos}}},
            "limit": 100000, "offset": offset,
        }
        for tentativa in range(1, 4):
            try:
                resp = svc.properties().runReport(property=f"properties/{prop}", body=body).execute()
                break
            except HttpError as e:
                if e.resp.status in (429, 500, 503) and tentativa < 3:
                    time.sleep(2 ** tentativa)
                else:
                    raise
        pag = resp.get("rows", [])
        linhas.extend(pag)
        offset += len(pag)
        if not pag or offset >= int(resp.get("rowCount", 0)):
            return linhas


def main():
    reprocessar = os.environ.get("FORCE_REPROCESS", "false").lower() == "true"
    dados = {"site": {}, "app": {}}
    if os.path.exists(SAIDA) and not reprocessar:
        with open(SAIDA, encoding="utf-8") as f:
            dados = json.load(f)
    ontem = datetime.date.today() - datetime.timedelta(days=1)
    svc = servico()

    for plat, cfg in PROPRIEDADES.items():
        ja = dados.get(plat) or {}
        ini = INICIO if not ja else ontem - datetime.timedelta(days=DIAS_RECOLETA - 1)
        print(f"[{plat}] {cfg['id']}: {ini} a {ontem}")
        novos = {}
        for row in relatorio(svc, cfg["id"], ini.isoformat(), ontem.isoformat(),
                             ["date", "eventName", cfg["dim_dev"]], cfg["eventos"]):
            d, ev, dv_raw = (x["value"] for x in row["dimensionValues"])
            dia = f"{d[:4]}-{d[4:6]}-{d[6:]}"
            n = int(float(row["metricValues"][0]["value"]))
            reg = novos.setdefault(dia, {f"fs_{e}": 0 for e in cfg["eventos"]})
            reg[f"fs_{ev}"] += n
            dv = cfg["dev"](dv_raw)
            if dv:
                reg[f"fs_{ev}_{dv}"] = reg.get(f"fs_{ev}_{dv}", 0) + n
        ja.update(novos)
        dados[plat] = dict(sorted(ja.items()))
        print(f"  {len(novos)} dias atualizados, {len(dados[plat])} no arquivo")

    os.makedirs("data", exist_ok=True)
    with open(SAIDA, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    main()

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

# Funil fechado: etapas obrigatórias, em ordem, na mesma visita (no máximo 30 min
# entre uma etapa e a seguinte, o tempo de inatividade que encerra uma sessão no GA4).
# Ficam de fora as etapas opcionais ou condicionais do plano: view_item (só quem abre
# "mais detalhes"), seat_upgrade (só quando há oferta), login_checkout (a definir no
# plano) e add_payment_info (no PIX dispara junto com o purchase, sem ordem garantida).
FUNIL_FECHADO = ["search", "view_result_search", "select_item", "seat_selection",
                 "add_to_cart", "begin_checkout", "purchase"]
INTERVALO_MAX_ETAPAS = "1800s"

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
        "funil_sessoes": {e: 0 for e in FUNIL}, "funil_sessoes_dispositivo": {},
        "funil_fechado": {}, "funil_fechado_dispositivo": {},
        "nps": {}, "nps_dispositivo": {},
        "top_origem": [], "top_destino": [],
    }
    return r


def coletar_funil_fechado(start, end, reg):
    """runFunnelReport (Data API v1alpha), um dia e uma plataforma por chamada.
    Conta usuários que passaram pelas etapas em ordem no dia, com no máximo 30 min
    entre etapas. Se a API recusar, segue sem o funil fechado e avisa no log."""
    try:
        info = json.loads(os.environ["GA4_CREDENTIALS_JSON"])
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        from google.auth.transport.requests import AuthorizedSession
        sessao = AuthorizedSession(creds)
        url = f"https://analyticsdata.googleapis.com/v1alpha/properties/{GA4_PROPERTY_ID}:runFunnelReport"
    except Exception as e:  # noqa: BLE001
        print(f"  AVISO: funil fechado indisponível ({e})")
        return
    plataformas = {"web": ["web"], "android": ["Android"], "ios": ["iOS"]}
    dias = sorted({k[0] for k in reg})
    for dia in dias:
        for plat, valores in plataformas.items():
            if (dia, plat) not in reg:
                continue
            steps = []
            for i, ev in enumerate(FUNIL_FECHADO):
                st = {"name": ev, "filterExpression": {"funnelEventFilter": {"eventName": ev}}}
                if i:
                    st["isDirectlyFollowedBy"] = False
                    st["withinDurationFromPriorStep"] = INTERVALO_MAX_ETAPAS
                steps.append(st)
            body = {
                "dateRanges": [{"startDate": dia, "endDate": dia}],
                "funnel": {"isOpenFunnel": False, "steps": steps},
                "funnelBreakdown": {"breakdownDimension": {"name": "deviceCategory"}},
                "dimensionFilter": {"filter": {"fieldName": "platform",
                                               "inListFilter": {"values": valores}}},
            }
            resp = None
            for tentativa in range(1, MAX_RETRIES + 1):
                http = sessao.post(url, json=body, timeout=120)
                if http.status_code == 200:
                    resp = http.json()
                    break
                if http.status_code in (429, 500, 503) and tentativa < MAX_RETRIES:
                    time.sleep(2 ** tentativa)
                    continue
                print(f"  AVISO: funil fechado {dia} {plat} recusado ({http.status_code}): {http.text[:300]}")
                return
            r = reg[(dia, plat)]
            tab = resp.get("funnelTable", {})
            heads = [h["name"] for h in tab.get("metricHeaders", [])]
            col = heads.index("activeUsers") if "activeUsers" in heads else 0
            for row in tab.get("rows", []):
                dims = [x.get("value", "") for x in row.get("dimensionValues", [])]
                etapa = dims[0].split(". ", 1)[-1] if dims else ""
                if etapa not in FUNIL_FECHADO:
                    continue
                n = num(row["metricValues"][col]["value"])
                dev = dims[1].lower() if len(dims) > 1 else "reserved_total"
                if dev == "reserved_total":
                    r["funil_fechado"][etapa] = n
                else:
                    r["funil_fechado_dispositivo"].setdefault(dev, {})[etapa] = n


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
                          ["sessions", "transactions", "totalUsers", "newUsers",
                           "bounceRate", "averageSessionDuration"]):
        r, d, v = get(row, 2)
        r["dispositivo"][d[0].lower()] = {
            "sessoes": num(v[0]["value"]), "compras": num(v[1]["value"]),
            "usuarios": num(v[2]["value"]), "novos_usuarios": num(v[3]["value"]),
            "taxa_rejeicao_pct": round(num(v[4]["value"], float) * 100, 2),
            "duracao_media_seg": round(num(v[5]["value"], float), 2),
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

    # 4b. Sessões com cada evento do funil (cada sessão conta uma vez por etapa)
    for row in run_report(service, start, end,
                          ["date", "platform", "eventName", "deviceCategory"],
                          ["sessions"], dim_filter=filtro):
        r, d, v = get(row, 2)
        evento, dev = d[0], d[1].lower()
        n = num(v[0]["value"])
        r["funil_sessoes"][evento] = r["funil_sessoes"].get(evento, 0) + n
        r["funil_sessoes_dispositivo"].setdefault(dev, {})
        r["funil_sessoes_dispositivo"][dev][evento] = n

    # 4c. Funil fechado por plataforma e dia
    coletar_funil_fechado(start, end, reg)

    # 5. NPS por nota e dispositivo (dimensão personalizada nps_number)
    try:
        filtro = {"filter": {"fieldName": "eventName",
                             "stringFilter": {"value": "nps_transaction"}}}
        for row in run_report(service, start, end,
                              ["date", "platform", "customEvent:nps_number", "deviceCategory"],
                              ["eventCount"], dim_filter=filtro):
            r, d, v = get(row, 2)
            if d[0] in ("(not set)", ""):
                continue
            nota, dev, n = str(num(d[0])), d[1].lower(), num(v[0]["value"])
            r["nps"][nota] = r["nps"].get(nota, 0) + n
            r["nps_dispositivo"].setdefault(dev, {})
            r["nps_dispositivo"][dev][nota] = r["nps_dispositivo"][dev].get(nota, 0) + n
    except HttpError as e:
        print(f"  AVISO: NPS sem dados na propriedade nova ({e.resp.status}). "
              "Conferir a dimensão personalizada nps_number.")

    # 6. Top 5 origens e destinos por sessões
    for campo, dim in (("top_origem", "customEvent:originCity"),
                       ("top_destino", "customEvent:destinationCity")):
        try:
            for row in run_report(service, start, end, ["date", "platform", dim], ["sessions"]):
                r, d, v = get(row, 2)
                if d[0] in ("(not set)", ""):
                    continue
                r[campo].append([d[0], num(v[0]["value"])])
        except HttpError as e:
            print(f"  AVISO: {dim} sem dados ({e.resp.status}).")
    for r in reg.values():
        for campo in ("top_origem", "top_destino"):
            r[campo] = sorted(r[campo], key=lambda x: -x[1])[:5]

    return list(reg.values())


DISP_APP = {"android": "mobile", "ios": "desktop"}  # convenção do painel antigo
FUNIL_ANTIGO = FUNIL  # todas as etapas do plano; o painel escolhe quais mostrar


def compat(registros, plataforma):
    """Converte registros da propriedade nova para as chaves do data.json antigo,
    para o painel e a base lerem as duas propriedades no mesmo formato.
    Site = plataforma web. App = android + ios, com android em 'mobile' e ios em
    'desktop', como no data_app.json antigo."""
    m = {"sessoes": 0, "usuarios": 0, "novos_usuarios": 0, "pageviews": 0, "compras": 0}
    soma_rej = soma_dur = 0.0
    devs = ("mobile", "desktop", "tablet")
    for k in ("sessoes", "compras", "usuarios", "novos_usuarios"):
        for dv in devs:
            m[f"{k}_{dv}"] = 0
    pond = {dv: [0.0, 0.0] for dv in devs}  # rejeição e duração ponderadas por sessões
    for c in list(CANAIS.values()) + ["outros_canais"]:
        m[f"sessoes_{c}"] = 0
        m[f"compras_{c}"] = 0
    for e in FUNIL_ANTIGO:
        for pre in ("funil_", "fs_"):
            m[f"{pre}{e}"] = 0
            for dv in devs:
                m[f"{pre}{e}_{dv}"] = 0
    tem_fechado = any(r.get("funil_fechado") for r in registros)
    if tem_fechado:
        for e in FUNIL_FECHADO:
            m[f"ff_{e}"] = 0
            for dv in devs:
                m[f"ff_{e}_{dv}"] = 0
    nps_total, nps_dev = {}, {"mobile": {}, "desktop": {}}
    origens, destinos = {}, {}

    for r in registros:
        for k in ("sessoes", "usuarios", "novos_usuarios", "pageviews", "compras"):
            m[k] += r[k]
        soma_rej += r["taxa_rejeicao_pct"] * r["sessoes"]
        soma_dur += r["duracao_media_seg"] * r["sessoes"]
        for dv_raw, x in r["dispositivo"].items():
            dv = DISP_APP.get(r["plataforma"], dv_raw) if plataforma == "app" else dv_raw
            if dv in devs:
                m[f"sessoes_{dv}"] += x["sessoes"]
                m[f"compras_{dv}"] += x["compras"]
                m[f"usuarios_{dv}"] += x["usuarios"]
                m[f"novos_usuarios_{dv}"] += x.get("novos_usuarios", 0)
                pond[dv][0] += x.get("taxa_rejeicao_pct", 0) * x["sessoes"]
                pond[dv][1] += x.get("duracao_media_seg", 0) * x["sessoes"]
        for c, n in r["canal_sessoes"].items():
            m["sessoes_" + ("outros_canais" if c == "outros" else c)] += n
        for c, n in r["canal_compras"].items():
            m["compras_" + ("outros_canais" if c == "outros" else c)] += n
        for e in FUNIL_ANTIGO:
            m[f"funil_{e}"] += r["funil"].get(e, 0)
        for dv_raw, ev in r["funil_dispositivo"].items():
            dv = DISP_APP.get(r["plataforma"], dv_raw) if plataforma == "app" else dv_raw
            if dv in devs:
                for e in FUNIL_ANTIGO:
                    m[f"funil_{e}_{dv}"] += ev.get(e, 0)
        for e in FUNIL_ANTIGO:
            m[f"fs_{e}"] += r.get("funil_sessoes", {}).get(e, 0)
        for dv_raw, ev in r.get("funil_sessoes_dispositivo", {}).items():
            dv = DISP_APP.get(r["plataforma"], dv_raw) if plataforma == "app" else dv_raw
            if dv in devs:
                for e in FUNIL_ANTIGO:
                    m[f"fs_{e}_{dv}"] += ev.get(e, 0)
        if tem_fechado:
            for e in FUNIL_FECHADO:
                m[f"ff_{e}"] += r.get("funil_fechado", {}).get(e, 0)
            for dv_raw, ev in r.get("funil_fechado_dispositivo", {}).items():
                dv = DISP_APP.get(r["plataforma"], dv_raw) if plataforma == "app" else dv_raw
                if dv in devs:
                    for e in FUNIL_FECHADO:
                        m[f"ff_{e}_{dv}"] += ev.get(e, 0)
        for nota, n in r["nps"].items():
            nps_total[nota] = nps_total.get(nota, 0) + n
        for dv_raw, notas in r.get("nps_dispositivo", {}).items():
            dv = DISP_APP.get(r["plataforma"], dv_raw) if plataforma == "app" else dv_raw
            if dv in nps_dev:
                for nota, n in notas.items():
                    nps_dev[dv][nota] = nps_dev[dv].get(nota, 0) + n
        for cidade, n in r.get("top_origem", []):
            origens[cidade] = origens.get(cidade, 0) + n
        for cidade, n in r.get("top_destino", []):
            destinos[cidade] = destinos.get(cidade, 0) + n

    m["taxa_rejeicao_pct"] = round(soma_rej / m["sessoes"], 2) if m["sessoes"] else 0.0
    m["duracao_media_seg"] = round(soma_dur / m["sessoes"], 2) if m["sessoes"] else 0.0
    m["taxa_conversao_pct"] = round(100 * m["compras"] / m["sessoes"], 2) if m["sessoes"] else 0.0
    for dv in devs:
        s_dv = m[f"sessoes_{dv}"]
        m[f"taxa_rejeicao_{dv}"] = round(pond[dv][0] / s_dv, 2) if s_dv else 0.0
        m[f"duracao_media_{dv}"] = round(pond[dv][1] / s_dv, 2) if s_dv else 0.0
    def nps_campos(notas, suf):
        resp = sum(notas.values())
        prom = sum(n for k, n in notas.items() if int(k) >= 9)
        neut = sum(n for k, n in notas.items() if 7 <= int(k) <= 8)
        detr = resp - prom - neut
        soma = sum(int(k) * n for k, n in notas.items())
        return {
            f"nps_respostas{suf}": resp, f"nps_promotores{suf}": prom,
            f"nps_neutros{suf}": neut, f"nps_detratores{suf}": detr,
            f"nps_score{suf}": round(100 * (prom - detr) / resp, 1) if resp else 0.0,
            f"nps_nota_media{suf}": round(soma / resp, 2) if resp else 0.0,
        }
    m.update(nps_campos(nps_total, ""))
    m.update(nps_campos(nps_dev["mobile"], "_mobile"))
    m.update(nps_campos(nps_dev["desktop"], "_desktop"))

    for campo, d in (("top_origem", origens), ("top_destino", destinos)):
        top = sorted(d.items(), key=lambda x: -x[1])[:5]
        for i in range(1, 6):
            m[f"{campo}_{i}"] = top[i - 1][0] if i <= len(top) else ""
            m[f"{campo}_{i}_sessoes"] = top[i - 1][1] if i <= len(top) else 0
    return m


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
    por_dia = {}
    for r in daily:
        plat = "site" if r["plataforma"] == "web" else ("app" if r["plataforma"] in DISP_APP else None)
        if plat:
            por_dia.setdefault((r["data"], plat), []).append(r)
    compativel = [dict(data=d, plataforma=p, **compat(rs, p)) for (d, p), rs in sorted(por_dia.items())]
    export = {
        "propriedade": GA4_PROPERTY_ID,
        "gerado_em": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "funil_eventos": FUNIL,
        "daily": daily,
        "compat": compativel,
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

"""Coletor do Suco do Mercado: busca os dados e grava os arquivos que o site lê.

Uso: python coletor/coletar.py [--fluxo]
  sem opção: cotações, candles e ajuste (Yahoo) e US 2Y (Tesouro dos EUA)
  --fluxo:   também o fluxo cambial semanal (Banco Central, tabela 13)
  sempre:    calendário econômico e juros do Brasil (no máximo uma leitura por hora)
             e a hora em que o mapa de gama mudou pela última vez

Regra: cada fonte falha sozinha. Se uma não responder, o valor anterior fica
no arquivo com a hora antiga; nunca se grava valor velho com hora nova.
"""
import csv, datetime as dt, io, json, pathlib, re, subprocess, sys, time, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

RAIZ = pathlib.Path(__file__).resolve().parent.parent
BRT = ZoneInfo("America/Sao_Paulo")
SIMBOLOS = {
    "t-10y": "^TNX", "t-dxy": "DX-Y.NYB", "t-vix": "^VIX", "t-wti": "CL=F",
    "t-brl": "BRL=X", "t-ibov": "^BVSP", "t-btc": "BTC-USD", "t-eth": "ETH-USD",
    "tre-5y": "^FVX", "tre-10y": "^TNX", "tre-30y": "^TYX",
}
BC = "https://www.bcb.gov.br/content/indeco/indicadoresselecionados/ies-13.xlsx"


def baixar(url, tentativas=3):
    for n in range(tentativas):
        try:
            pedido = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (SucoDoMercado)"})
            with urllib.request.urlopen(pedido, timeout=30) as r:
                return r.read()
        except Exception:
            if n == tentativas - 1:
                raise
            time.sleep(3 * (n + 1))


def agora():
    return dt.datetime.now(BRT).replace(microsecond=0)


def ler(nome, padrao):
    try:
        return json.loads((RAIZ / nome).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return padrao


def gravar(nome, dados, indent=2):
    (RAIZ / nome).write_text(json.dumps(dados, ensure_ascii=False, indent=indent) + "\n", encoding="utf-8")


def yahoo(simbolo, periodo="1d", intervalo="5m"):
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(simbolo)}"
           f"?range={periodo}&interval={intervalo}")
    return json.loads(baixar(url))["chart"]["result"][0]


def cotacoes():
    doc = ler("cotacoes.json", {"quotes": {}})
    quotes, lidos, falhas = doc.get("quotes", {}), {}, []
    for chave, simbolo in SIMBOLOS.items():
        try:
            if simbolo not in lidos:
                m = yahoo(simbolo)["meta"]
                anterior = m.get("previousClose") or m.get("chartPreviousClose")
                preco = m["regularMarketPrice"]
                lidos[simbolo] = {
                    "preco": preco,
                    "chg_pct": round((preco / anterior - 1) * 100, 3) if anterior else None,
                    "ts": m["regularMarketTime"], "simbolo": simbolo}
            quotes[chave] = dict(lidos[simbolo])
        except Exception as e:
            falhas.append(f"{simbolo}: {e}")
    try:
        quotes["tre-2y"] = tesouro_2y()
    except Exception as e:
        falhas.append(f"US 2Y: {e}")
    if lidos:
        gravar("cotacoes.json", {
            "gerado_em": agora().isoformat(),
            "fonte": "Yahoo Finance (delay da fonte); US 2Y: Tesouro dos EUA, taxa diária",
            "quotes": quotes})
    return falhas


def tesouro_2y():
    hoje = agora().date()
    linhas = []
    for ano in (hoje.year, hoje.year - 1):
        url = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
               f"daily-treasury-rates.csv/{ano}/all?type=daily_treasury_yield_curve"
               f"&field_tdr_date_value={ano}&page&_format=csv")
        for l in csv.DictReader(io.StringIO(baixar(url).decode("utf-8-sig"))):
            if l.get("2 Yr"):
                linhas.append((dt.datetime.strptime(l["Date"], "%m/%d/%Y").date(), float(l["2 Yr"])))
        if len(linhas) >= 2:
            break
    linhas.sort(reverse=True)
    (data, taxa), (_, antes) = linhas[0], linhas[1]
    return {"preco": taxa, "chg_pct": round((taxa / antes - 1) * 100, 3),
            "data": data.isoformat(), "simbolo": "UST 2Y (diária)"}


def candles_e_ajuste():
    r = yahoo("MNQ=F", "5d", "5m")
    q, velas = r["indicators"]["quote"][0], []
    for i, t in enumerate(r["timestamp"]):
        o, h, l, c = (q[k][i] for k in ("open", "high", "low", "close"))
        if None not in (o, h, l, c) and t % 300 == 0:   # a vela em formação vem com hora quebrada
            velas.append({"time": t, "open": o, "high": h, "low": l, "close": c})
    if not velas:
        raise RuntimeError("sem candles")
    gravar("candles.json", {
        "gerado_em": agora().isoformat(),
        "fonte": "Yahoo Finance (MNQ=F, futuro micro Nasdaq), delay ~10 min da fonte",
        "simbolo": "MNQ=F", "intervalo": "5m", "candles": velas[-460:]}, indent=None)
    ajuste()


def deslocamento():
    """Diferença MNQ - NDX do último pregão (mediana das barras de 5 min), com sinal negativo.
    Encolhe até o vencimento do contrato; quem lê é o indicador do MT5, no US100."""
    series = []
    for s in ("MNQ=F", "^NDX"):
        r = yahoo(s, "5d", "5m")
        series.append({t: c for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]) if c})
    m, n = series
    comuns = sorted(set(m) & set(n))
    ultimo = dt.datetime.fromtimestamp(comuns[-1], ZoneInfo("America/New_York")).date()
    v = sorted(m[t] - n[t] for t in comuns
               if dt.datetime.fromtimestamp(t, ZoneInfo("America/New_York")).date() == ultimo)
    if len(v) < 20 or not -100 < v[len(v) // 2] < 900:
        return None
    return -round(v[len(v) // 2])


def ajuste():
    """Fechamento oficial anterior do MNQ no Yahoo = settlement da CME. Mantém o
    formato chave=valor, porque o mesmo arquivo pode ser lido fora do site."""
    r = yahoo("MNQ=F", "10d", "1d")
    novo = r["meta"].get("previousClose") or yahoo("MNQ=F")["meta"].get("previousClose")
    if not novo:
        raise RuntimeError("sem fechamento anterior")
    datas = [dt.datetime.fromtimestamp(t, ZoneInfo("America/New_York")).date()
             for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"])
             if c is not None and abs(c - novo) < 0.13]
    arq = RAIZ / "ajuste_auto.txt"
    d = dict(l.split("=", 1) for l in arq.read_text(encoding="utf-8").splitlines() if "=" in l) if arq.exists() else {}
    def salvar():
        ordem = [k for k in ("ajuste", "ajuste_anterior", "deslocamento", "data", "fonte") if k in d]
        arq.write_text("".join(f"{k}={d[k]}\n" for k in ordem), encoding="utf-8")

    try:
        novo_desl = deslocamento()
    except Exception:
        novo_desl = None          # sem a medida, fica o último valor
    if novo_desl is not None and abs(novo_desl - float(d.get("deslocamento", 0))) >= 3:
        d["deslocamento"] = str(novo_desl)
        salvar()
    mesmo = abs(float(d.get("ajuste", 0)) - novo) < 0.01
    if mesmo and (not datas or datas[-1].isoformat() <= d.get("data", "")):
        return
    if not datas:
        # À noite o Yahoo troca o fechamento do dia pelo preço ao vivo e a data some
        # da série. Aí vale o último pregão encerrado: a CME encerra às 17h de Nova York.
        ny = dt.datetime.now(ZoneInfo("America/New_York"))
        dia = ny.date() if ny.hour >= 17 else ny.date() - dt.timedelta(1)
        while dia.weekday() > 4:
            dia -= dt.timedelta(1)
        preco = r["meta"].get("regularMarketPrice")
        if not preco or abs(novo / preco - 1) > 0.07 or dia.isoformat() <= d.get("data", ""):
            return
        datas = [dia]
    if d.get("ajuste") and not mesmo:
        d["ajuste_anterior"] = d["ajuste"]
    d.update({"ajuste": f"{novo:.2f}", "data": datas[-1].isoformat(),
              "fonte": "Fechamento anterior do MNQ no Yahoo (settlement CME)"})
    salvar()


def fluxo():
    import openpyxl
    aba = openpyxl.load_workbook(io.BytesIO(baixar(BC)), data_only=True, read_only=True).worksheets[0]
    dias, divulgado = {}, None
    for linha in aba.iter_rows(values_only=True):
        v = [x for x in linha if x is not None]
        if not v:
            continue
        if divulgado is None and isinstance(v[0], str) and "Selecionados de" in v[0]:
            divulgado = dt.datetime.strptime(v[0].split(" de ")[-1].strip(), "%d/%m/%Y").date()
        if isinstance(v[0], dt.datetime) and len(v) >= 11:
            dias[v[0].date()] = (v[6], v[9], v[10])   # comercial, financeiro, total (US$ milhões)
    if len(dias) < 1000 or not divulgado:
        raise RuntimeError("planilha do BC mudou de formato")
    ult = max(dias)
    for d, (c, f, t) in dias.items():
        if d.year == ult.year and abs(c + f - t) > 0.5:
            raise RuntimeError(f"comercial + financeiro não fecha com o total em {d}")

    def soma(ini, fim, rotulo):
        s = [sum(v[i] for d, v in dias.items() if ini <= d <= fim) / 1000 for i in range(3)]
        return {"rotulo": rotulo, "comercial": round(s[0], 3), "financeiro": round(s[1], 3), "total": round(s[2], 3)}

    def rot(ds):
        a, b = min(ds), max(ds)
        return f"{a.day} a {b:%d/%m}".replace(" 0", " ") if a.month == b.month else f"{a.day}/{a:%m} a {b.day}/{b:%m}"

    semanas = {}
    for d in dias:
        semanas.setdefault(d - dt.timedelta(d.weekday()), []).append(d)
    ultimas = sorted(semanas)[-9:]
    lista = [[rot(semanas[s]), soma(min(semanas[s]), max(semanas[s]), "")["total"]] for s in ultimas]
    sem = semanas[ultimas[-1]]
    meses = "Janeiro Fevereiro Março Abril Maio Junho Julho Agosto Setembro Outubro Novembro Dezembro".split()
    S = soma(min(sem), max(sem), rot(sem))
    A = soma(dt.date(ult.year, 1, 1), ult, f"{ult.year}, até {ult:%d/%m}")
    c, f = S["comercial"], S["financeiro"]
    if c < 0 and f < 0:
        txt = "Os dois canais ficaram negativos na semana."
    elif c >= 0 and f >= 0:
        txt = "Os dois canais ficaram positivos na semana."
    else:
        txt = f"Na semana, entrou dólar pelo {'comercial' if c > 0 else 'financeiro'} e saiu pelo {'financeiro' if c > 0 else 'comercial'}."
    txt += f" O ano tem {'entrada' if A['total'] >= 0 else 'saída'} líquida de dólares."
    gravar("fluxo_cambial.json", {
        "dados_ate": ult.isoformat(), "divulgado_em": divulgado.isoformat(),
        "proxima": (divulgado + dt.timedelta(7)).isoformat(),
        "semana": S, "mes": soma(ult.replace(day=1), ult, f"{meses[ult.month - 1]}, até {ult.day}"), "ano": A,
        "semanas": lista, "leitura": txt, "edicoes": ler("fluxo_cambial.json", {}).get("edicoes", [])})


# ---------- calendário econômico ----------
FF = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
IBGE = "https://servicodados.ibge.gov.br/api/v3/calendario/"
PAISES = {"USD": "EUA", "EUR": "Zona do euro", "CNY": "China", "JPY": "Japão", "GBP": "Reino Unido"}
# Segundo dia de cada reunião de 2027 (calendário do Banco Central); decisão a partir das 18h30
COPOM = ["2027-01-27", "2027-03-17", "2027-04-28", "2027-06-16",
         "2027-08-04", "2027-09-22", "2027-10-27", "2027-12-08"]
IBGE_PRODUTOS = {   # nome do produto no IBGE: (nome no site, impacto)
    "Índice Nacional de Preços ao Consumidor Amplo": ("IPCA", 3),
    "Índice Nacional de Preços ao Consumidor Amplo 15": ("IPCA-15", 3),
    "Sistema de Contas Nacionais Trimestrais": ("PIB do Brasil", 3),
    "Divulgação mensal": ("Desemprego (PNAD Contínua)", 2),
    "Pesquisa Mensal de Comércio": ("Vendas no varejo (PMC)", 2),
    "Pesquisa Mensal de Serviços": ("Volume de serviços (PMS)", 2),
    "PIM-PF Brasil": ("Produção industrial (PIM)", 2),
}
TRADUCAO = [   # trecho em inglês -> português; o primeiro que casar vale
    ("FOMC Meeting Minutes", "Ata do Fomc"), ("FOMC Statement", "Comunicado do Fomc"),
    ("FOMC Press Conference", "Coletiva do Fed"), ("FOMC Economic Projections", "Projeções do Fomc"),
    ("Federal Funds Rate", "Decisão de juros do Fed"), ("FOMC Member", "Discurso de membro do Fomc"),
    ("Fed Chair", "Discurso do presidente do Fed"), ("ECB President", "Discurso da presidência do BCE"), ("President Trump", "Discurso do presidente dos EUA"),
    ("Non-Farm Employment Change", "Payroll"), ("ADP", "Emprego privado (ADP)"),
    ("Unemployment Claims", "Pedidos de auxílio-desemprego"), ("Unemployment Rate", "Taxa de desemprego"),
    ("Average Hourly Earnings", "Ganho médio por hora"), ("JOLTS", "Vagas abertas (JOLTS)"),
    ("Core CPI", "CPI núcleo"), ("CPI", "CPI"), ("Core PPI", "PPI núcleo"), ("PPI", "PPI"),
    ("Core PCE", "PCE núcleo"), ("Core Retail Sales", "Vendas no varejo, núcleo"), ("Retail Sales", "Vendas no varejo"),
    ("ISM Manufacturing PMI", "ISM industrial"), ("ISM Services PMI", "ISM de serviços"),
    ("Chicago PMI", "PMI de Chicago"), ("Crude Oil Inventories", "Estoques de petróleo"),
    ("Natural Gas Storage", "Estoques de gás natural"), ("API Weekly", "Estoques de petróleo (API)"),
    ("Core Durable Goods", "Bens duráveis, núcleo"), ("Durable Goods", "Bens duráveis"),
    ("Goods Trade Balance", "Balança comercial de bens"), ("Wholesale Inventories", "Estoques no atacado"),
    ("S&P/CS Composite-20 HPI", "Preço de imóveis (Case-Shiller)"), ("HPI", "Preço de imóveis (FHFA)"),
    ("CB Consumer Confidence", "Confiança do consumidor (CB)"), ("UoM Consumer Sentiment", "Confiança do consumidor (Michigan)"),
    ("UoM Inflation", "Expectativa de inflação (Michigan)"), ("Bank Holiday", "Feriado bancário"),
]


def traduzir(titulo):
    for en, pt in TRADUCAO:
        if en in titulo:
            fim = re.search(r" ([mqy]/[mqy])$", titulo)
            prefixo = "Prévia: " if titulo.startswith(("Prelim", "Flash", "Advance")) else ""
            sufixo = {"m/m": " (mês)", "q/q": " (trimestre)", "y/y": " (12 meses)"}.get(fim.group(1), "") if fim else ""
            return prefixo + pt + sufixo
    return titulo


def eventos_ff():
    lista = json.loads(baixar(FF))
    if not isinstance(lista, list) or not lista:
        raise RuntimeError("calendário vazio")
    saida = []
    for e in lista:
        pais, imp = e.get("country"), {"High": 3, "Medium": 2, "Low": 1, "Holiday": 1}.get(e.get("impact"), 1)
        if pais not in PAISES or (pais != "USD" and imp < 3):
            continue
        quando, feriado = dt.datetime.fromisoformat(e["date"]), e.get("impact") == "Holiday"
        saida.append({
            "quando": quando.date().isoformat() if feriado else quando.astimezone(BRT).isoformat(),
            "evento": traduzir(e["title"]), "original": e["title"], "pais": PAISES[pais], "impacto": imp,
            "projecao": e.get("forecast") or "", "anterior": e.get("previous") or ""})
    return saida


def eventos_ibge():
    hoje = agora().date()
    fim = hoje + dt.timedelta(21)
    itens = json.loads(baixar(f"{IBGE}?qtd=200&de={hoje:%m-%d-%Y}&ate={fim:%m-%d-%Y}"))["items"]
    saida = {}
    for i in itens:
        nome = IBGE_PRODUTOS.get(str(i.get("nome_produto", "")).split("#")[0].strip())
        if not nome:
            continue
        # A API do IBGE informa a hora em UTC (12h = 9h de Brasília)
        q = dt.datetime.strptime(i["data_divulgacao"], "%d/%m/%Y %H:%M:%S").replace(tzinfo=dt.timezone.utc)
        mes = i.get("mes_referencia_inicio") or 0
        saida[(nome[0], q)] = {
            "quando": q.astimezone(BRT).isoformat(), "evento": nome[0] + (f" ({mes:02d}/{i['ano_referencia_inicio']})" if mes else ""),
            "original": i.get("titulo", ""), "pais": "Brasil", "impacto": nome[1], "projecao": "", "anterior": ""}
    return list(saida.values())


def recente(lido_em, minutos=50):
    try:
        return agora() - dt.datetime.fromisoformat(lido_em) < dt.timedelta(minutes=minutos)
    except (TypeError, ValueError):
        return False


def calendario():
    doc, erros, mudou = ler("calendario.json", {"fontes": {}}), [], False
    for nome, f in (("eua", eventos_ff), ("ibge", eventos_ibge)):
        if recente(doc["fontes"].get(nome, {}).get("lido_em")):
            continue
        try:
            doc["fontes"][nome] = {"lido_em": agora().isoformat(), "eventos": f()}
            mudou = True
        except Exception as e:
            erros.append(f"{nome}: {e}")     # fica a leitura anterior, com a hora dela
    if mudou:
        hoje = agora().date().isoformat()
        doc["copom"] = [{"quando": f"{d}T18:30:00-03:00", "evento": "Decisão do Copom (Selic)", "original": "",
                         "pais": "Brasil", "impacto": 3, "projecao": "", "anterior": ""} for d in COPOM if d >= hoje][:2]
        gravar("calendario.json", doc)
    if erros:
        raise RuntimeError("; ".join(erros))


# ---------- juros do Brasil (dados abertos do Tesouro e do Banco Central) ----------
TD = ("https://www.tesourotransparente.gov.br/ckan/dataset/df56aa42-484a-4a59-8184-7676580c81e3/"
      "resource/796d2059-14e9-44e3-80c9-2d9e30b405c1/download/precotaxatesourodireto.csv")
SELIC = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.432/dados?formato=json"


def juros_br():
    if recente(ler("juros_br.json", {}).get("lido_em")):
        return
    bases = {}
    for l in csv.DictReader(io.StringIO(baixar(TD).decode("latin-1")), delimiter=";"):
        if l["Tipo Titulo"] != "Tesouro Prefixado":
            continue
        base = dt.datetime.strptime(l["Data Base"], "%d/%m/%Y").date()
        if (agora().date() - base).days <= 20:
            venc = dt.datetime.strptime(l["Data Vencimento"], "%d/%m/%Y").date()
            bases.setdefault(base, {})[venc] = float(l["Taxa Compra Manha"].replace(",", "."))
    if len(bases) < 2:
        raise RuntimeError("Tesouro sem duas datas recentes")
    antes, ult = sorted(bases)[-2:]
    taxas = [{"vencimento": v.isoformat(), "taxa": t,
              "var_pb": round((t - bases[antes][v]) * 100, 1) if v in bases[antes] else None}
             for v, t in sorted(bases[ult].items()) if (v - ult).days > 60]
    hoje = agora().date()
    url = f"{SELIC}&dataInicial={hoje - dt.timedelta(20):%d/%m/%Y}&dataFinal={hoje:%d/%m/%Y}"
    try:
        metas = [(dt.datetime.strptime(x["data"], "%d/%m/%Y").date(), float(x["valor"])) for x in json.loads(baixar(url))]
        selic = max(m for m in metas if m[0] <= hoje)[1]
    except Exception as e:              # o BC oscila; a Selic antiga não derruba as taxas
        print(f"::warning::Selic: {e}")
        selic = ler("juros_br.json", {}).get("selic")
    gravar("juros_br.json", {
        "lido_em": agora().isoformat(), "data_base": ult.isoformat(), "comparado_com": antes.isoformat(),
        "fonte": "Tesouro Direto, taxas de compra da manhã (dados abertos, ODbL); Selic: Banco Central, SGS 432",
        "selic": selic, "taxas": taxas})


def gama_meta():
    """Hora da última mudança do gama_auto.txt (só leitura: quem escreve o arquivo é outra rotina)."""
    h = subprocess.run(["git", "log", "-1", "--format=%cI", "--", "gama_auto.txt"],
                       cwd=RAIZ, capture_output=True, text=True, check=True).stdout.strip()
    if h and h != ler("gama_meta.json", {}).get("publicado_em"):
        gravar("gama_meta.json", {"publicado_em": h})


def main():
    falhas = cotacoes()
    for nome, f in [("candles/ajuste", candles_e_ajuste), ("calendário", calendario),
                    ("juros BR", juros_br), ("hora do gama", gama_meta)] + ([("fluxo", fluxo)] if "--fluxo" in sys.argv else []):
        try:
            f()
        except Exception as e:
            falhas.append(f"{nome}: {e}")
    for f in falhas:
        print("::warning::" + f.replace("\n", " "))
    print(f"Fim às {agora():%H:%M}, {len(falhas)} falha(s)")
    return 1 if len(falhas) >= len(set(SIMBOLOS.values())) else 0


if __name__ == "__main__":
    sys.exit(main())

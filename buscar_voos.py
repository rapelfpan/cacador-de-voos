"""
Caçador de voos baratos — Google Flights (aba Explorar, via SerpApi) → e-mail (SMTP).

Uso:
  python buscar_voos.py                busca e envia por e-mail
  python buscar_voos.py --seco         busca e só mostra na tela (não envia, não grava histórico)
  python buscar_voos.py --teste-email  manda um e-mail de teste
"""
import html
import json
import os
import re
import smtplib
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path

PASTA = Path(__file__).resolve().parent
CONFIG = PASTA / "config.json"
HISTORICO = PASTA / "historico_enviados.json"
ESTADO = PASTA / "estado_rodizio.json"
LOG = PASTA / "log.txt"


def log(msg):
    linha = f"[{datetime.now():%Y-%m-%d %H:%M}] {msg}"
    if not os.environ.get("GITHUB_ACTIONS"):  # repositório público: no GitHub, destinos e preços só no log.txt (cache)
        print(linha)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(linha + "\n")


def carregar_json(caminho, padrao):
    if caminho.exists():
        return json.loads(caminho.read_text(encoding="utf-8"))
    return padrao


def http_get(url, params, timeout=60):
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers={"User-Agent": "cacador-voos/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


MUNDO = "/m/02j71"  # "qualquer lugar" no Google Flights


def normalizar(texto):
    sem_acento = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return sem_acento.strip().lower()


EUROPA = "/m/02j9z"


def buscar_area(cfg, area_id, ida, volta, teto, mes=None, duracao=2):
    # com `mes`, o Google escolhe as datas mais baratas do mês (só aceita até 6 meses à frente)
    datas = ({"month": int(mes[5:]), "travel_duration": duracao} if mes  # API só aceita o número do mês (24/11)
             else {"type": 1, "outbound_date": ida, "return_date": volta})
    params = {
        "engine": "google_travel_explore",
        "api_key": cfg["serpapi_key"],
        "departure_id": cfg["origens"],
        "arrival_area_id": area_id,
        **datas,
        "currency": "BRL",
        "gl": "br",
        "hl": "pt-BR",
        "travel_mode": 1,  # só voo
        "max_price": teto,
    }
    dados = json.loads(http_get("https://serpapi.com/search.json", params))
    if "error" in dados:
        raise RuntimeError(dados["error"])
    return dados.get("destinations", [])


def link_google_flights(destino, ida, volta, origens):
    if destino.get("link"):
        return destino["link"]
    aeroporto = destino.get("destination_airport", {})
    codigo = aeroporto.get("code") if isinstance(aeroporto, dict) else aeroporto
    alvo = codigo or destino.get("name", "")
    q = f"Flights to {alvo} from {origens} on {ida} through {volta}"
    return "https://www.google.com/travel/flights?" + urllib.parse.urlencode(
        {"q": q, "curr": "BRL", "hl": "pt-BR", "gl": "br"}
    )


def dias_entre(ida, volta):
    return (date.fromisoformat(volta) - date.fromisoformat(ida)).days


def fmt_brl(v):
    return "R$ " + f"{v:,.0f}".replace(",", ".")


def fmt_data(iso):
    d = date.fromisoformat(iso)
    return f"{d.day:02d}/{d.month:02d}"


def meses_europa(eu, hoje):
    """Meses de 2027 liberados (a partir de março) que já estão dentro dos 6 meses do Google."""
    meses = []
    for i in range(6):
        a, m = divmod(hoje.month - 1 + i, 12)
        ano_mes = f"{hoje.year + a}-{m + 1:02d}"
        if eu["de"][:7] <= ano_mes <= eu["ate"][:7]:
            meses.append(ano_mes)
    return meses


TIPO_IMOVEL = {"apartment": "Apartamento", "home": "Casa", "house": "Casa", "loft": "Loft",
               "condo": "Apartamento", "guesthouse": "Casa de hóspedes", "guest suite": "Suíte independente",
               "townhouse": "Sobrado", "cottage": "Chalé", "cabin": "Cabana", "villa": "Vila",
               "bungalow": "Bangalô", "tiny home": "Casinha"}


def buscar_airbnb(cfg, cidade, pais, check_in, check_out):
    """Imóvel inteiro (nunca quarto na casa de alguém) com banheiro e cozinha; estúdio vale."""
    ab = cfg["airbnb"]
    params = {
        "engine": "airbnb",
        "api_key": cfg["serpapi_key"],
        "q": f"{cidade}, {pais}",
        "check_in_date": check_in,
        "check_out_date": check_out,
        "currency": "BRL",
        "adults": ab["hospedes"],
        # no Airbnb, quarto de hotel e quarto na casa de alguém vêm iguais ("Room in ..."),
        # por isso aqui é só imóvel inteiro e hotel vem do Google Hotels
        "room_type": "entire_home",
        "property_types": ab["tipos"],
        "bathrooms": ab["banheiros_min"],
        "amenities": ab["comodidades"],
    }
    if ab["quartos_min"]:
        params["bedrooms"] = ab["quartos_min"]
    dados = json.loads(http_get("https://serpapi.com/search.json", params, timeout=90))
    if "error" in dados:
        if "hasn't returned any results" in dados["error"]:
            return []
        raise RuntimeError(dados["error"])
    achados = []
    for r in dados.get("organic_results", []):
        preco = r.get("extracted_price")
        if not preco:
            continue
        tipo_en = (r.get("title") or "").split(" in ")[0].strip().lower()
        if "room" in tipo_en or "hotel" in tipo_en:
            continue
        detalhes = [d.lower() for d in r.get("details") or []]
        if any("shared" in d for d in detalhes):
            continue
        detalhes_pt = []
        if any("studio" in d for d in detalhes):
            detalhes_pt.append("estúdio")
        elif r.get("bedrooms"):
            detalhes_pt.append(f"{r['bedrooms']} quarto(s)")
        if r.get("bathrooms"):
            detalhes_pt.append(f"{r['bathrooms']:g} banheiro(s)")
        detalhes_pt.append("cozinha")
        achados.append({
            "preco": preco, "origem": "Airbnb",
            "tipo": TIPO_IMOVEL.get(tipo_en, tipo_en.capitalize() or "Imóvel"),
            "detalhes": detalhes_pt, "nota": r.get("rating"), "avaliacoes": r.get("reviews"),
            "link": (r.get("link") or "").replace("www.airbnb.com/", "www.airbnb.com.br/"),
        })
    return achados


def buscar_hoteis(cfg, cidade, pais, check_in, check_out):
    """Hotel (quarto privativo) pelo Google Hotels; hostel fora, porque o preço é de cama em quarto coletivo."""
    ab, ht = cfg["airbnb"], cfg["hoteis"]
    params = {
        "engine": "google_hotels",
        "api_key": cfg["serpapi_key"],
        "q": f"{cidade}, {pais}",
        "check_in_date": check_in,
        "check_out_date": check_out,
        "currency": "BRL",
        "gl": "br",
        "hl": "pt-BR",
        "adults": ab["hospedes"],
        "sort_by": 3,  # menor preço
        "hotel_class": ",".join(str(e) for e in range(ht["estrelas_min"], 6)),
    }
    dados = json.loads(http_get("https://serpapi.com/search.json", params, timeout=90))
    if "error" in dados:
        if "hasn't returned any results" in dados["error"]:
            return []
        raise RuntimeError(dados["error"])
    achados = []
    for h in dados.get("properties", []):
        preco = (h.get("total_rate") or {}).get("extracted_lowest")
        nome = h.get("name") or "?"
        if not preco or h.get("type") != "hotel":
            continue
        # olha também o site: "Aji" é hostel, só o endereço (ajihostel.com) entrega
        if any(p in normalizar(nome + " " + (h.get("link") or "")) for p in ht["excluir_nomes"]):
            continue
        estrelas = h.get("extracted_hotel_class")
        busca = urllib.parse.urlencode({"q": f"{nome} {cidade}", "hl": "pt-BR", "curr": "BRL"})
        achados.append({
            "preco": preco, "origem": "Hotel", "tipo": nome,
            "detalhes": [f"{estrelas} estrelas"] if estrelas else [],
            "nota": h.get("overall_rating"), "avaliacoes": h.get("reviews"),
            "link": "https://www.google.com/travel/search?" + busca,
        })
    return achados


def custo_dia(cfg, regiao_nome, pais):
    """[comida por pessoa/dia, hospedagem estimada/noite do casal] — país vence a região."""
    cd = cfg["custos_diarios"]
    por_pais = {normalizar(k): v for k, v in cd["pais"].items()}
    return por_pais.get(normalizar(pais)) or cd["regiao"].get(regiao_nome) or [250, 350]


def serpapi_restantes(cfg):
    """Buscas que ainda sobram no mês, direto da conta (essa consulta não gasta busca)."""
    try:
        dados = json.loads(http_get("https://serpapi.com/account.json", {"api_key": cfg["serpapi_key"]}, timeout=30))
        return dados.get("total_searches_left", 0)
    except Exception as e:
        log(f"ERRO consultando saldo SerpApi: {e}")
        return None


AEROPORTOS = {"GIG": "Rio de Janeiro (Galeão)", "SDU": "Rio de Janeiro (Santos Dumont)",
              "GRU": "São Paulo (Guarulhos)", "CGH": "São Paulo (Congonhas)", "VCP": "Campinas (Viracopos)"}


# 07/12/2026: ela tem 5 mil pontos Azul Fidelidade (não compram um trecho, mas dão desconto)
AVISO_AZUL = ("💙 *Voo da Azul: lembre dos seus 5 mil pontos Azul Fidelidade* — "
              "na compra pelo site/app da Azul, escolha 'Pontos + Dinheiro' para abater do preço")


def cidade_saida(aeroporto):
    return "SAO" if aeroporto in ("GRU", "CGH", "VCP") else "RIO"


def origem_google(cfg, iata, ida, volta):
    """Aeroporto de saída e preço do voo mais barato nas datas exatas (google_flights)."""
    params = {"engine": "google_flights", "api_key": cfg["serpapi_key"], "departure_id": cfg["origens"],
              "arrival_id": iata, "outbound_date": ida, "return_date": volta, "type": 1,
              "currency": "BRL", "gl": "br", "hl": "pt-BR"}
    dados = json.loads(http_get("https://serpapi.com/search.json", params, timeout=90))
    if "error" in dados:
        raise RuntimeError(dados["error"])
    voos = [v for v in (dados.get("best_flights") or []) + (dados.get("other_flights") or []) if v.get("price")]
    if not voos:
        return None
    v = min(voos, key=lambda v: v["price"])
    return {"aeroporto": v["flights"][0]["departure_airport"]["id"], "preco": v["price"]}


def link_decolar(cfg, o):
    """Decolar bloqueia robô (07/12), então vai o link pronto com rota, datas e 2 adultos."""
    if not o.get("iata"):
        return ""
    return (f"https://www.decolar.com/shop/flights/results/roundtrip/{cidade_saida(o.get('saida'))}/{o['iata']}/"
            f"{o['ida']}/{o['volta']}/{cfg.get('pessoas', 2)}/0/0")


def mensagens_hospedagem(o, achados):
    """Um bloco por opção de hospedagem (no e-mail cada um vira um cartão)."""
    noites = o["dias"]
    titulo = f"🏠 *Hospedagem em {o['cidade']}*"
    cabecalho = (f"{titulo} — {fmt_data(o['ida'])} → {fmt_data(o['volta'])}, {noites} noite(s)\n"
                 f"Airbnb inteiro ou hotel · as {len(achados)} mais baratas\n\n")
    mensagens = []
    for i, a in enumerate(achados, 1):
        detalhes = list(a["detalhes"])
        if a["nota"]:
            detalhes.append(f"⭐ {a['nota']}" + (f" ({a['avaliacoes']})" if a["avaliacoes"] else ""))
        icone = "🏨" if a["origem"] == "Hotel" else "🏡"
        mensagens.append(
            (cabecalho if i == 1 else titulo + "\n") +
            f"{i}. 💰 {fmt_brl(a['preco'])} a estadia toda (~{fmt_brl(a['preco'] / noites)}/noite)\n"
            f"{icone} {a['origem']}: {a['tipo']}{' · ' + ' · '.join(detalhes) if detalhes else ''}\n"
            f"🔗 {a['link']}"
        )
    return mensagens


def texto_para_html(texto):
    """*negrito* vira <b>, link vira clicável, quebra de linha vira <br>."""
    t = html.escape(texto)
    t = re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", t)
    t = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">abrir link</a>', t)
    return t.replace("\n", "<br>")


def enviar_email(cfg, assunto, blocos):
    """Um e-mail só por rodada: no e-mail não tem o corte de tamanho do CallMeBot."""
    em = cfg["email"]
    texto = "\n\n".join(b.replace("*", "") for b in blocos)
    corpo = "".join(
        f'<div style="margin:0 0 18px;padding:12px 14px;border:1px solid #ddd;border-radius:8px">'
        f"{texto_para_html(b)}</div>" for b in blocos)
    corpo_html = (f'<div style="font-family:Arial,sans-serif;font-size:15px;line-height:1.5;max-width:640px">'
                  f"{corpo}</div>")
    if em.get("apps_script_url"):
        # Google Apps Script publicado como app da web: manda do próprio Gmail, sem senha de app
        dados = json.dumps({"token": em["apps_script_token"], "para": em.get("para", ""),
                            "assunto": assunto, "texto": texto, "html": corpo_html}).encode("utf-8")
        req = urllib.request.Request(em["apps_script_url"], data=dados,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=90) as r:
            resp = r.read().decode("utf-8")
        if resp.strip() != "ok":
            raise RuntimeError("Apps Script respondeu: " + resp[:300])
        return
    msg = EmailMessage()
    msg["Subject"] = assunto
    msg["From"] = f"Caçador de Voos <{em['usuario']}>"
    msg["To"] = em["para"]
    msg.set_content(texto)
    msg.add_alternative(corpo_html, subtype="html")
    with smtplib.SMTP(em["smtp_host"], em["smtp_porta"], timeout=60) as smtp:
        smtp.starttls()
        smtp.login(em["usuario"], em["senha_app"])
        smtp.send_message(msg)


def main():
    cfg = carregar_json(CONFIG, None)
    # sem senha de app nem Apps Script ainda, roda como --seco: mostra na tela e não grava histórico
    seco = "--seco" in sys.argv or not (cfg["email"].get("senha_app") or cfg["email"].get("apps_script_url"))

    if "--teste-email" in sys.argv:
        enviar_email(cfg, "✈️ Teste do caçador de voos",
                     ["✈️ *Teste do caçador de voos*\nE-mail funcionando!\n🔗 https://www.google.com/travel/flights"])
        log("E-mail de teste enviado.")
        return

    hoje = date.today()
    eu = cfg["europa_2027"]
    fim_de_ano = hoje <= date.fromisoformat(cfg["buscar_ate"])
    eu_ativo = hoje <= date.fromisoformat(eu["buscar_ate"])
    if not fim_de_ano and not eu_ativo:
        log("Janela de busca encerrada; nada a fazer.")
        return

    historico = carregar_json(HISTORICO, {})
    regiao_do_pais = {normalizar(p): r for r in cfg["regioes"] for p in r["paises"]}
    brasil = cfg["brasil_norte_nordeste"]
    cidades_nn = {normalizar(c) for c in brasil["cidades"]}
    br_ignoradas = set()
    teto_geral = max(r["orcamento_total"] for r in cfg["regioes"]) // cfg.get("pessoas", 2)
    queda_min = cfg["reavisar_se_cair_percentual"] / 100
    ofertas = []
    nao_classificados = set()
    consultas = erros = 0

    # rodízio: cada rodada faz 1 busca "mundo" e 1 busca regional, continuando de onde parou
    estado = carregar_json(ESTADO, {"rodada": 0, "mes": "", "buscas_no_mes": 0})
    mes_atual = f"{date.today():%Y-%m}"
    if estado["mes"] != mes_atual:
        estado["mes"], estado["buscas_no_mes"] = mes_atual, 0
    pares = cfg["pares_de_datas"]
    areas = cfg["buscas_regionais"]
    n = estado["rodada"]
    ida_m, volta_m = pares[n % len(pares)]
    area = areas[n % len(areas)]
    ida_r, volta_r = pares[(n // len(areas)) % len(pares)]
    fila = []
    if fim_de_ano:
        fila += [
            ("Mundo", MUNDO, ida_m, volta_m, teto_geral, None),
            (area["nome"], area["id"], ida_r, volta_r, area["limite"], None),
        ]
        if n % brasil["a_cada_rodadas"] == 0:  # 1x por dia
            pares_br = pares + brasil.get("pares_extra", [])  # datas só do Brasil (viagens curtas)
            ida_b, volta_b = pares_br[(n // brasil["a_cada_rodadas"]) % len(pares_br)]
            fila.append(("Brasil", brasil["id"], ida_b, volta_b, brasil["orcamento_total"] // 2, None))
    # Europa 2027: 1x por dia enquanto roda o fim de ano; depois, toda rodada
    meses_eu = meses_europa(eu, hoje) if eu_ativo else []
    if meses_eu and (not fim_de_ano or n % eu["a_cada_rodadas"] == 1):
        k = estado.get("rodada_eu", 0)
        ano_mes = meses_eu[k % len(meses_eu)]
        fila.append((eu["nome"], EUROPA, max(eu["de"], hoje.isoformat()), eu["ate"], eu["orcamento_total"] // 2, ano_mes))
        if "--seco" not in sys.argv:
            estado["rodada_eu"] = k + 1
    # Cancún, Colômbia, Peru e Chile 2027 (07/12): só achadinho; 1x por dia no fim de ano, depois toda rodada
    am = cfg.get("americas_2027")
    am_ativo = am and hoje <= date.fromisoformat(am["buscar_ate"])
    meses_am = meses_europa(am, hoje) if am_ativo else []
    combos_am = [(b, m) for m in meses_am for b in am["buscas"]]
    if combos_am and (not fim_de_ano or n % am["a_cada_rodadas"] == 2):
        k = estado.get("rodada_am", 0)
        b, ano_mes = combos_am[k % len(combos_am)]
        fila.append((b["nome"], b["area_id"], max(am["de"], hoje.isoformat()), am["ate"], 3000, ano_mes))
        if "--seco" not in sys.argv:
            estado["rodada_am"] = k + 1
    if "--seco" not in sys.argv:
        estado["rodada"] = n + 1
    if "--tudo" in sys.argv:  # rodada completa à mão: todas as regiões em todas as datas
        fila = []
        if fim_de_ano:
            for ida, volta in pares:
                fila.append(("Mundo", MUNDO, ida, volta, teto_geral, None))
                fila += [(a["nome"], a["id"], ida, volta, a["limite"], None) for a in areas]
            for ida, volta in pares + brasil.get("pares_extra", []):
                fila.append(("Brasil", brasil["id"], ida, volta, brasil["orcamento_total"] // 2, None))
        fila += [(eu["nome"], EUROPA, max(eu["de"], hoje.isoformat()), eu["ate"], eu["orcamento_total"] // 2, m)
                 for m in meses_eu]
        fila += [(b["nome"], b["area_id"], max(am["de"], hoje.isoformat()), am["ate"], 3000, m)
                 for b, m in combos_am]

    nomes_am = {b["nome"] for b in am["buscas"]} if am else set()
    paises_am = {normalizar(p): v | {"nome": "Achadinho 2027", "sem_regra_viagem_longa": True}
                 for p, v in (am["paises"].items() if am else [])}
    saldo = serpapi_restantes(cfg)  # o contador local subnotifica; o saldo real da conta manda
    for nome_busca, area_id, ida, volta, teto, ano_mes in fila:
        if estado["buscas_no_mes"] >= cfg["limite_buscas_mes"] or (saldo is not None and saldo <= cfg.get("minimo_serpapi", 10)):
            log(f"Trava: SerpApi com {saldo} buscas sobrando ({estado['buscas_no_mes']} contadas aqui); pausado até virar o mês.")
            break
        if saldo is not None:
            saldo -= 1
        rotulo = f"{nome_busca} {ano_mes or ida + '->' + volta}"
        try:
            estado["buscas_no_mes"] += 1
            destinos = buscar_area(cfg, area_id, ida, volta, teto,
                                   mes=ano_mes or None, duracao=eu["duracao"])
            consultas += 1
            log(f"{rotulo}: {len(destinos)} destinos devolvidos pelo Google")
        except Exception as e:
            erros += 1
            log(f"ERRO {rotulo}: {e}")
            continue

        for d in destinos:
            preco = d.get("flight_price")
            pais = (d.get("country") or "").strip()
            if nome_busca in nomes_am:  # Cancún/Colômbia/Peru/Chile 2027: só o que ela pediu
                regiao = paises_am.get(normalizar(pais))
                if regiao is None or (regiao.get("cidades") and
                                      normalizar(d.get("name")) not in {normalizar(c) for c in regiao["cidades"]}):
                    continue
                if not preco or preco > regiao["teto_passagem"]:
                    continue  # não é achadinho
            elif ano_mes:  # busca Europa 2027: só países da Europa, teto fixo (sem regra de viagem longa)
                if regiao_do_pais.get(normalizar(pais), {}).get("nome") != "Europa":
                    continue
                regiao = eu | {"sem_regra_viagem_longa": True}
            elif normalizar(pais) == "brasil":  # só Norte/Nordeste, reconhecidos pela cidade
                regiao = brasil if normalizar(d.get("name")) in cidades_nn else None
                if regiao is None:
                    br_ignoradas.add(d.get("name") or "?")
                    continue
            else:
                regiao = regiao_do_pais.get(normalizar(pais))
            if regiao is None:  # América do Norte, África, Oceania ou país fora da lista
                nao_classificados.add(pais)
                continue
            if not preco:
                continue
            inicio = d.get("start_date") or ("" if ano_mes else ida)
            fim = d.get("end_date") or ("" if ano_mes else volta)
            if not inicio or not fim:
                continue
            if inicio < ida or fim > volta:  # ida e volta sempre dentro da janela
                continue
            # vale a pena = passagens + hospedagem + comida cabem no orçamento total da região
            dias_v = dias_entre(inicio, fim)
            comida_pp, hosp_noite = custo_dia(cfg, regiao["nome"], pais)
            pessoas = cfg.get("pessoas", 2)
            est_total = preco * pessoas + hosp_noite * dias_v + comida_pp * pessoas * dias_v
            if est_total > regiao["orcamento_total"] * cfg["folga_estimativa"]:
                continue
            chave = f"{d.get('name')}|{pais}|{inicio}|{fim}"
            anterior = historico.get(chave)
            if anterior and preco > anterior * (1 - queda_min):
                continue  # já avisado e não caiu o suficiente
            ofertas.append({
                "chave": chave, "regiao": regiao["nome"], "cidade": d.get("name", "?"),
                "pais": pais, "preco": preco, "ida": inicio, "volta": fim,
                "dias": dias_entre(inicio, fim), "paradas": d.get("number_of_stops"),
                "cia": d.get("airline") or "", "caiu_de": anterior,
                "iata": (d.get("destination_airport") or {}).get("code") if isinstance(d.get("destination_airport"), dict) else d.get("destination_airport"),
                "comida_pp": comida_pp, "hosp_noite": hosp_noite, "est_total": est_total,
                "orcamento": regiao["orcamento_total"],
                "link": link_google_flights(d, inicio, fim, cfg["origens"]),
            })
        time.sleep(1)

    ESTADO.write_text(json.dumps(estado, indent=1), encoding="utf-8")
    if br_ignoradas:
        log("Cidades do Brasil ignoradas (não estão na lista Norte/Nordeste): " + ", ".join(sorted(br_ignoradas)))
    if nao_classificados:
        log("Ignorados (fora das regiões ou não estão na lista): " + ", ".join(sorted(nao_classificados)))

    # mesma cidade/datas pode aparecer em mais de uma consulta: fica a mais barata
    melhores = {}
    for o in ofertas:
        if o["chave"] not in melhores or o["preco"] < melhores[o["chave"]]["preco"]:
            melhores[o["chave"]] = o
    ofertas = list(melhores.values())

    log(f"{consultas} consultas, {erros} erros, {len(ofertas)} ofertas novas.")
    if not ofertas:
        return

    # uma oferta por cidade: a de menor custo total estimado (as outras datas viram "mais N opções")
    por_cidade = {}
    for o in sorted(ofertas, key=lambda o: o["est_total"]):
        por_cidade.setdefault((o["cidade"], o["pais"]), []).append(o)
    candidatas = sorted((v[0] | {"outras": len(v) - 1} for v in por_cidade.values()),
                        key=lambda o: o["est_total"] / o["orcamento"])

    restantes = serpapi_restantes(cfg)
    buscas = []
    if cfg.get("airbnb", {}).get("ativo"):
        buscas.append(("Airbnb", buscar_airbnb))
    if cfg.get("hoteis", {}).get("ativo"):
        buscas.append(("Hotéis", buscar_hoteis))
    pessoas = cfg.get("pessoas", 2)
    aprovadas = []
    for i, o in enumerate(candidatas):
        opcoes = []
        pode = (i < cfg["max_hospedagens_por_rodada"]
                and (restantes is None or restantes > cfg["reserva_serpapi"] + len(buscas)))
        if pode:
            for nome_busca, buscar in buscas:
                try:
                    estado["buscas_no_mes"] += 1
                    if restantes is not None:
                        restantes -= 1
                    achados = buscar(cfg, o["cidade"], o["pais"], o["ida"], o["volta"])
                    log(f"{nome_busca} {o['cidade']} {o['ida']}->{o['volta']}: {len(achados)} opções")
                    opcoes += achados
                except Exception as e:
                    log(f"ERRO {nome_busca} {o['cidade']}: {e}")
            ESTADO.write_text(json.dumps(estado, indent=1), encoding="utf-8")
        nota_min = cfg.get("nota_min_hospedagem", 4.0)  # 07/12: o mais barato de Lisboa tinha nota 2,5
        opcoes = [a for a in opcoes if not a["nota"] or float(a["nota"]) >= nota_min]
        opcoes.sort(key=lambda a: a["preco"])
        hosp_real =opcoes[0]["preco"] if opcoes else None
        hosp = hosp_real if hosp_real is not None else o["hosp_noite"] * o["dias"]
        o = o | {"kayak": None, "preco_usado": o["preco"], "saida": None}
        passagens = o["preco_usado"] * pessoas
        comida = o["comida_pp"] * pessoas * o["dias"]
        total = passagens + hosp + comida
        rotulo = f"{o['cidade']} {o['ida']}->{o['volta']}"
        if total <= o["orcamento"] and pode and o.get("iata"):
            # de onde sai (Rio ou SP): a busca Explorar não diz; google_flights diz (1 busca, só p/ quem passou)
            try:
                saida = origem_google(cfg, o["iata"], o["ida"], o["volta"])
                if saida:
                    o["saida"] = saida["aeroporto"]
                    log(f"Saída {o['cidade']}: {saida['aeroporto']} R$ {saida['preco']}")
            except Exception as e:
                log(f"ERRO origem {o['cidade']}: {e}")
            # confere em outro site, saindo da mesma cidade (Kayak compara agências; traz a Decolar quando ela anuncia)
            if cfg.get("decolar", {}).get("ativo") and not os.environ.get("GITHUB_ACTIONS"):  # Kayak bloqueia o GitHub; lá o PC confere depois
                try:
                    from conferir_precos import conferir_kayak
                    k = conferir_kayak(cidade_saida(o["saida"]), o["iata"], o["ida"], o["volta"], pessoas)
                    o["kayak"] = k
                    log(f"Kayak {cidade_saida(o['saida'])}-{o['iata']} {o['ida']}->{o['volta']}: R$ {k['kayak']}/pessoa"
                        f"{', Decolar R$ ' + str(k['decolar']) if k['decolar'] else ''} (Google R$ {o['preco']})")
                except Exception as e:
                    log(f"ERRO Kayak {o['cidade']}: {e}")
            o["preco_usado"] = min([o["preco"]] + ([o["kayak"]["kayak"]] if o["kayak"] else []))
            passagens = o["preco_usado"] * pessoas
            total = passagens + hosp + comida
        if total > o["orcamento"]:
            log(f"Não vale: {rotulo} total {fmt_brl(total)} > orçamento {fmt_brl(o['orcamento'])}"
                f" (passagens {fmt_brl(passagens)}, hospedagem {fmt_brl(hosp)}{'' if hosp_real else ' estimada'},"
                f" comida {fmt_brl(comida)})")
            continue
        if hosp_real is None and pode is False and i >= cfg["max_hospedagens_por_rodada"]:
            log(f"Fica pra próxima rodada (limite de hospedagens): {rotulo} estimado {fmt_brl(total)}")
            continue
        aprovadas.append(o | {"total": total, "passagens": passagens, "hosp": hosp,
                              "hosp_real": hosp_real is not None, "comida": comida, "opcoes": opcoes})

    corpo_email = []
    for o in sorted(aprovadas, key=lambda o: o["total"]):
        escalas = "direto" if o["paradas"] == 0 else f"{o['paradas']} escala(s)" if o["paradas"] else ""
        extra = f" (antes {fmt_brl(o['caiu_de'])})" if o["caiu_de"] else ""
        sobra = o["orcamento"] - o["total"]
        dec = link_decolar(cfg, o)
        corpo_email.append(
            f"✅ *{o['cidade']}, {o['pais']}* ({o['regiao']}) — VALE A PENA\n"
            f"💵 *Total p/ {pessoas}: {fmt_brl(o['total'])}* · sobra {fmt_brl(sobra)} do orçamento de {fmt_brl(o['orcamento'])}\n"
            f"✈️ Passagens: {fmt_brl(o['preco_usado'])}/pessoa{extra} → {fmt_brl(o['passagens'])}\n"
            f"🔎 Conferido (por pessoa): Google Flights {fmt_brl(o['preco'])}"
            + (f" · Kayak {fmt_brl(o['kayak']['kayak'])}" if o.get("kayak") else " · Kayak não conferiu")
            + (f" · Decolar {fmt_brl(o['kayak']['decolar'])}" if o.get("kayak") and o["kayak"]["decolar"] else "")
            + "\n"
            f"🏠 Hospedagem: {fmt_brl(o['hosp'])} ({o['dias']} noites{'' if o['hosp_real'] else ', ESTIMADA'})\n"
            f"🍽️ Comida: {fmt_brl(o['comida'])} (~{fmt_brl(o['comida_pp'])}/dia por pessoa)\n"
            f"🛫 Saída: {AEROPORTOS.get(o['saida'], o['saida']) if o.get('saida') else 'Rio ou São Paulo (confira no link)'}"
            f"{'  ⚠️ SAI DE SÃO PAULO' if cidade_saida(o.get('saida')) == 'SAO' else ''}\n"
            f"📅 {fmt_data(o['ida'])} → {fmt_data(o['volta'])} ({o['dias']} dias)"
            f"{' · ' + o['cia'] if o['cia'] else ''}{' · ' + escalas if escalas else ''}\n"
            f"{AVISO_AZUL + chr(10) if 'azul' in (o['cia'] or '').lower() else ''}"
            f"{'➕ mais ' + str(o['outras']) + ' opção(ões) de data' + chr(10) if o['outras'] else ''}"
            f"🔗 Google Flights: {o['link']}"
            + (f"\n🔗 Kayak: {o['kayak']['link']}" if o.get("kayak") else "")
            + (f"\n🔗 Decolar: {dec}" if dec else "")
        )
        if o["opcoes"]:
            corpo_email += mensagens_hospedagem(o, o["opcoes"][:cfg["airbnb"]["quantos"]])
    destaque = aprovadas
    if not destaque:
        log("Nenhuma viagem cabe no orçamento total nesta rodada.")
        return

    if seco:
        for texto in corpo_email:
            print("\n" + texto + "\n" + "-" * 40)
    else:
        barato = min(o["total"] for o in destaque)
        cidades = ", ".join(o["cidade"] + (" (saindo de SP)" if cidade_saida(o.get("saida")) == "SAO" else "") for o in sorted(destaque, key=lambda o: o["total"])[:3]) + ("…" if len(destaque) > 3 else "")
        enviar_email(cfg, f"✅ Vale a pena: {cidades} (viagem toda a partir de {fmt_brl(barato)})", corpo_email)
        for o in destaque:
            historico[o["chave"]] = o["preco"]
        HISTORICO.write_text(json.dumps(historico, ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"{len(destaque)} cidades ({len(ofertas)} ofertas) enviadas por e-mail.")
    # no GitHub: deixa a lista pro PC conferir na Kayak/Decolar (o workflow criptografa antes de publicar)
    if os.environ.get("GITHUB_ACTIONS"):
        campos = ("cidade", "pais", "iata", "ida", "volta", "saida", "preco", "total", "orcamento", "dias", "cia")
        (PASTA / "pendentes_kayak.json").write_text(json.dumps(
            [{k: o.get(k) for k in campos} for o in destaque], ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"FALHA GERAL: {e}")
        raise

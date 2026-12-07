"""
Radar de milhas Smiles (roda no PC: precisa do Edge com a Smiles logada em perfil_smiles/).
A API da Smiles recusa chamada direta (406) e o preço em milhas só aparece logado, por isso
abre a página de resultado e captura a resposta de api-air-flightsearch (fareList SMILES / SMILES_CLUB).

Uso:
  python buscar_milhas.py           busca a fila do dia e manda e-mail se achar
  python buscar_milhas.py --seco    só mostra
  python buscar_milhas.py --login   abre a Smiles para logar de novo
"""
import json, random, sys, time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PASTA = Path(__file__).resolve().parent
PERFIL = PASTA / "perfil_smiles"
CONFIG = PASTA / "config.json"
ESTADO = PASTA / "estado_milhas.json"
HIST = PASTA / "historico_milhas.json"
sys.path.insert(0, str(PASTA))
from buscar_voos import enviar_email, log, fmt_brl, fmt_data, AVISO_AZUL  # noqa: E402

AEROPORTOS_BR = set(json.loads(CONFIG.read_text(encoding="utf-8"))["milhas"]["destinos_brasil"])


def ms(d):
    return int(datetime.fromisoformat(d + "T12:00:00").replace(tzinfo=timezone(timedelta(hours=-3))).timestamp() * 1000)


def url(o, d, ida, volta):
    tipo = "g3" if d in AEROPORTOS_BR else "congenere"
    return ("https://www.smiles.com.br/mfe/emissao-passagem/?adults=1&cabin=ALL&children=0"
            f"&departureDate={ms(ida)}&returnDate={ms(volta)}&infants=0&isElegible=false&isFlexibleDateChecked=false"
            f"&searchType={tipo}&segments=1&tripType=1&originAirport={o}&originCity=&originCountry=&originAirportIsAny=true"
            f"&destinationAirport={d}&destinCity=&destinCountry=&destinAirportIsAny=false&novo-resultado-voos=true")


def melhor(seg, tipo):
    best = None
    for f in seg.get("flightList", []):
        for fa in f.get("fareList", []):
            if fa.get("type") == tipo and fa.get("miles"):
                c = {"milhas": fa["miles"], "taxa": float((fa.get("g3") or {}).get("costTax") or 0),
                     "escalas": f.get("stops"), "hora": f["departure"]["date"][11:16],
                     "de": f["departure"]["airport"]["code"], "para": f["arrival"]["airport"]["code"],
                     "cia": (f.get("airline") or {}).get("name", "")}
                if best is None or c["milhas"] < best["milhas"]:
                    best = c
    return best


def montar_fila(mc, hoje):
    """Fim de ano primeiro (até buscar_ate_fim_de_ano); depois 2027 em sábados de 15 em 15 dias."""
    fila = []
    if hoje.isoformat() <= mc["buscar_ate_fim_de_ano"]:
        for o in mc["origens"]:  # preferência pelo Rio: todo o Rio primeiro, depois SP
            for ida, volta in mc["pares_fim_de_ano"]:
                for d in mc["destinos_fim_de_ano"]:
                    fila.append((o, d, ida, volta))
    ini = max(date.fromisoformat(mc["2027_de"]), hoje + timedelta(days=3))
    ini += timedelta(days=(5 - ini.weekday()) % 7)  # sábado
    fim = date.fromisoformat(mc["2027_ate"])
    datas = []
    while ini <= fim:
        datas.append((ini.isoformat(), (ini + timedelta(days=mc["dias_2027"])).isoformat()))
        ini += timedelta(days=14)
    for o in mc["origens"]:
        for ida, volta in datas:
            for d in mc["destinos_2027"]:
                fila.append((o, d, ida, volta))
    return fila


def login():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PERFIL), channel="msedge", headless=False, locale="pt-BR")
        pg = ctx.pages[0] if ctx.pages else ctx.new_page()
        pg.goto("https://www.smiles.com.br/login")
        print("Faça o login (marque 'não pedir código'). Feche a janela quando terminar.")
        try:
            pg.wait_for_event("close", timeout=0)
        except Exception:
            pass
        ctx.close()


def main():
    if "--login" in sys.argv:
        return login()
    from playwright.sync_api import sync_playwright
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    mc = cfg["milhas"]
    seco = "--seco" in sys.argv
    hoje = date.today()
    estado = json.loads(ESTADO.read_text(encoding="utf-8")) if ESTADO.exists() else {"pos": 0}
    hist = json.loads(HIST.read_text(encoding="utf-8")) if HIST.exists() else {}
    fila = montar_fila(mc, hoje)
    if not fila:
        log("Milhas: fila vazia.")
        return
    pos = estado["pos"] % len(fila)
    lote = (fila[pos:] + fila[:pos])[:mc["buscas_por_rodada"]]
    achados, erros, deslogado = [], 0, False
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PERFIL), channel="msedge", headless=mc.get("headless", False),
                                                   locale="pt-BR", viewport={"width": 1280, "height": 900})
        pg = ctx.pages[0] if ctx.pages else ctx.new_page()
        for o, d, ida, volta in lote:
            rot = f"Smiles {o}->{d} {ida}->{volta}"
            try:
                with pg.expect_response(lambda r: "airlines/search" in r.url, timeout=90000) as ri:
                    pg.goto(url(o, d, ida, volta), wait_until="domcontentloaded", timeout=60000)
                r = ri.value
                if "memberNumber=&" in r.url:
                    deslogado = True
                    log("Milhas: Smiles DESLOGADA — rode: python buscar_milhas.py --login")
                    break
                segs = json.loads(r.body()).get("requestedFlightSegmentList") or []
                if r.status != 200 or len(segs) < 2:
                    raise RuntimeError(f"status {r.status}, {len(segs)} trechos")
                for tipo, nome in (("SMILES", "normal"), ("SMILES_CLUB", "Clube")):
                    if tipo == "SMILES_CLUB" and not mc.get("clube"):
                        continue
                    a, v = melhor(segs[0], tipo), melhor(segs[1], tipo)
                    if not a:
                        continue
                    pp = a["milhas"] + v["milhas"] if v else None
                    log(f"{rot} {nome}: ida {a['milhas']}" + (f" + volta {v['milhas']} = {pp}" if v else "") + " milhas (1 pessoa)")
                    base = {"o": o, "d": d, "ida": ida, "volta": volta, "tipo": nome, "a": a, "v": v,
                            "link": url(o, d, ida, volta)}
                    if pp and pp <= mc["saldo"]:  # ida e volta com milhas
                        achados.append(base | {"modo": "ida e volta", "milhas": pp, "taxas": a["taxa"] + v["taxa"]})
                    elif a["milhas"] <= mc["saldo"]:  # ida com milhas, volta paga em dinheiro
                        achados.append(base | {"modo": "só ida", "milhas": a["milhas"], "taxas": a["taxa"]})
            except Exception as e:
                erros += 1
                log(f"ERRO {rot}: {e}")
            time.sleep(random.uniform(6, 11))
        ctx.close()
    if not seco and not deslogado:
        estado["pos"] = pos + len(lote)
        ESTADO.write_text(json.dumps(estado), encoding="utf-8")
    novos = []
    for a in sorted(achados, key=lambda a: a["milhas"]):
        chave = f"{a['o']}-{a['d']}|{a['ida']}|{a['volta']}|{a['tipo']}|{a['modo']}"
        if chave in hist and a["milhas"] >= hist[chave]:
            continue
        novos.append(a | {"chave": chave})
    mostrar = mc.get("mostrar_por_tipo", 10)
    rt = [a for a in novos if a["modo"] == "ida e volta"][:mostrar]
    so_ida = [a for a in novos if a["modo"] == "só ida"][:mostrar]
    log(f"Milhas: {len(lote)} buscas, {erros} erros, {len(novos)} achados novos "
        f"({len(rt)} ida e volta, {len(so_ida)} só ida mostrados; até {mc['saldo']} milhas, 1 pessoa).")
    if deslogado and not seco:
        enviar_email(cfg, "⚠️ Radar de milhas: Smiles deslogada",
                     ["⚠️ *A Smiles deslogou*\nNo PC, rode: python buscar_milhas.py --login (na pasta VOOS_BARATOS) e entre de novo."])
    if not (rt or so_ida):
        return
    # volta em dinheiro na Kayak (aqui no PC, não gasta SerpApi) para as idas mais baratas
    from conferir_precos import conferir_kayak
    for a in so_ida[:mc.get("conferir_volta_kayak", 3)]:
        try:
            k = conferir_kayak(a["d"], "RIO", a["volta"], None, 1)
            a["volta_kayak"] = k
            log(f"Volta em dinheiro {a['d']}->RIO {a['volta']}: Kayak R$ {k['kayak']}")
        except Exception as e:
            log(f"ERRO Kayak volta {a['d']}: {e}")
    # vale a pena gastar milhas? quanto a ida custaria em dinheiro → R$ por mil milhas
    for a in (rt + so_ida)[:mc.get("conferir_volta_kayak", 3) * 2]:
        try:
            k = conferir_kayak("RIO", a["d"], a["ida"], a["volta"] if a["modo"] == "ida e volta" else None, 1)
            a["dinheiro_kayak"] = k["kayak"]
            a["milheiro"] = (k["kayak"] - a["taxas"]) / (a["milhas"] / 1000)
            log(f"Em dinheiro Rio->{a['d']} ({a['modo']}): R$ {k['kayak']} → R$ {a['milheiro']:.0f} por mil milhas")
        except Exception as e:
            log(f"ERRO Kayak dinheiro {a['d']}: {e}")

    def valor_txt(a):
        if "milheiro" not in a:
            return ""
        bom = mc.get("milheiro_bom", 18)
        aval = "✅ bom uso das milhas" if a["milheiro"] >= bom else "⚠️ melhor pagar em dinheiro e guardar as milhas"
        return (f"\n⚖️ Em dinheiro sairia {fmt_brl(a['dinheiro_kayak'])} → suas milhas valem "
                f"{fmt_brl(a['milheiro'])} a cada mil ({aval}; referência: acima de {fmt_brl(bom)})")

    def milhas_fmt(n):
        return f"{n:,}".replace(",", ".")
    blocos = []
    if rt:
        blocos.append(f"✈️✈️ *IDA E VOLTA COM MILHAS* (1 pessoa, até {milhas_fmt(mc['saldo'])} milhas)")
    for a in rt:
        blocos.append(
            f"🎯 *Rio → {a['d']}* · {fmt_data(a['ida'])} → {fmt_data(a['volta'])}\n"
            f"💳 *{milhas_fmt(a['milhas'])} milhas* (ida {milhas_fmt(a['a']['milhas'])} + volta {milhas_fmt(a['v']['milhas'])})"
            f" · sobra {milhas_fmt(mc['saldo'] - a['milhas'])}\n"
            f"💵 Taxas: {fmt_brl(a['taxas'])}\n"
            f"🛫 Ida {a['a']['hora']} {a['a']['de']}→{a['a']['para']} · {a['a']['cia']} · {a['a']['escalas']} escala(s)\n"
            f"🛬 Volta {a['v']['hora']} {a['v']['de']}→{a['v']['para']} · {a['v']['cia']}"
            f"{valor_txt(a)}\n"
            f"🔗 {a['link']}")
    if so_ida:
        blocos.append("✈️💵 *IDA COM MILHAS + VOLTA PAGA EM DINHEIRO* (1 pessoa)")
    for a in so_ida:
        k = a.get("volta_kayak")
        volta_txt = (f"🛬 Volta {fmt_data(a['volta'])} em dinheiro: *{fmt_brl(k['kayak'])}* na Kayak"
                     f"{' (Decolar ' + fmt_brl(k['decolar']) + ')' if k and k['decolar'] else ''}\n🔗 Volta: {k['link']}"
                     if k else f"🛬 Volta {fmt_data(a['volta'])}: preço em dinheiro não conferido (só as 3 idas mais baratas são conferidas)")
        if k and k.get("cia"):
            volta_txt = volta_txt.replace(" na Kayak", f" na Kayak ({k['cia']})", 1)
        if k and k.get("cia") == "Azul":
            volta_txt += "\n" + AVISO_AZUL
        blocos.append(
            f"🎯 *Rio → {a['d']}* · ida {fmt_data(a['ida'])} {a['a']['hora']} · {a['a']['cia']} · {a['a']['escalas']} escala(s)\n"
            f"💳 *Ida: {milhas_fmt(a['milhas'])} milhas* + {fmt_brl(a['taxas'])} de taxa · sobra {milhas_fmt(mc['saldo'] - a['milhas'])}\n"
            f"{volta_txt}{valor_txt(a)}\n"
            f"🔗 Ida (Smiles): {a['link']}")
    if seco:
        print("\n\n".join(blocos))
        return
    destinos = ", ".join(dict.fromkeys(a["d"] for a in rt + so_ida))
    enviar_email(cfg, f"🎯 Milhas Smiles saindo do Rio: {destinos}", blocos)
    for a in rt + so_ida:
        hist[a["chave"]] = a["milhas"]
    HIST.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"FALHA GERAL milhas: {e}")
        raise

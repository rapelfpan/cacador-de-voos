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
from buscar_voos import enviar_email, log, fmt_brl, fmt_data  # noqa: E402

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
    pessoas = cfg.get("pessoas", 2)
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
                    a, v = melhor(segs[0], tipo), melhor(segs[1], tipo)
                    if not (a and v):
                        continue
                    pp = a["milhas"] + v["milhas"]
                    total = pp * pessoas
                    log(f"{rot} {nome}: {pp} milhas/pessoa, {total} p/ {pessoas}, taxas R$ {a['taxa'] + v['taxa']:.0f}/pessoa")
                    if total <= mc["saldo"] and (tipo == "SMILES" or mc.get("clube")):
                        achados.append({"o": o, "d": d, "ida": ida, "volta": volta, "tipo": nome, "pp": pp,
                                        "total": total, "taxas": (a["taxa"] + v["taxa"]) * pessoas, "a": a, "v": v,
                                        "link": url(o, d, ida, volta)})
            except Exception as e:
                erros += 1
                log(f"ERRO {rot}: {e}")
            time.sleep(random.uniform(6, 11))
        ctx.close()
    if not seco and not deslogado:
        estado["pos"] = pos + len(lote)
        ESTADO.write_text(json.dumps(estado), encoding="utf-8")
    novos = []
    for a in sorted(achados, key=lambda a: (a["o"] != "RIO", a["total"])):
        chave = f"{a['o']}-{a['d']}|{a['ida']}|{a['volta']}|{a['tipo']}"
        if chave in hist and a["total"] >= hist[chave]:
            continue
        novos.append(a | {"chave": chave})
    log(f"Milhas: {len(lote)} buscas, {erros} erros, {len(novos)} achados novos (cabem em {mc['saldo']} milhas p/ {pessoas}).")
    if deslogado and not seco:
        enviar_email(cfg, "⚠️ Radar de milhas: Smiles deslogada",
                     ["⚠️ *A Smiles deslogou*\nNo PC, rode: python buscar_milhas.py --login (na pasta VOOS_BARATOS) e entre de novo."])
    if not novos:
        return
    blocos = []
    for a in novos:
        sp = "  ⚠️ SAI DE SÃO PAULO" if a["o"] == "SAO" else ""
        blocos.append(
            f"🎯 *{a['d']} com milhas Smiles* ({a['tipo']})\n"
            f"💳 *{a['total']:,} milhas p/ {pessoas}* (ida+volta) · sobra {mc['saldo'] - a['total']:,} das suas {mc['saldo']:,}\n".replace(",", ".") +
            f"💵 Taxas: {fmt_brl(a['taxas'])} no total\n"
            f"🛫 Ida {fmt_data(a['ida'])} {a['a']['hora']} {a['a']['de']}→{a['a']['para']} · {a['a']['cia']} · {a['a']['escalas']} escala(s){sp}\n"
            f"🛬 Volta {fmt_data(a['volta'])} {a['v']['hora']} {a['v']['de']}→{a['v']['para']} · {a['v']['cia']}\n"
            f"🔗 {a['link']}")
    if seco:
        print("\n\n".join(blocos))
        return
    enviar_email(cfg, f"🎯 Milhas: {', '.join(sorted({a['d'] for a in novos}))} cabe nas suas milhas", blocos)
    for a in novos:
        hist[a["chave"]] = a["total"]
    HIST.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"FALHA GERAL milhas: {e}")
        raise

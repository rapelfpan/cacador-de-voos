"""
Confere o preço da passagem na Kayak (compara várias agências e companhias; quando a Decolar
anuncia ali, pega o preço dela também). Decolar direto bloqueia robô (07/12/2026).

Uso solto: python conferir_precos.py RIO LIS 2027-03-07 2027-03-13
"""
import os
import re
import sys
import time
from pathlib import Path

PERFIL = Path(__file__).resolve().parent / "perfil_navegador"


def _reais(txt):
    return int(txt.replace(".", "").replace(",", "").strip())


def conferir_kayak(origem, iata, ida, volta, pessoas=2, headless=True, espera_max=60):
    """Devolve {'kayak': preço/pessoa, 'decolar': preço/pessoa ou None, 'link': url} ou levanta erro.
    Com volta=None, busca só ida (usado na volta paga em dinheiro das viagens com milhas)."""
    from playwright.sync_api import sync_playwright
    datas = f"{ida}/{volta}" if volta else ida
    url = (f"https://www.kayak.com.br/flights/{origem}-{iata}/{datas}/{pessoas}adults"
           f"?sort=price_a")
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PERFIL), channel=None if os.environ.get("GITHUB_ACTIONS") else "msedge", headless=headless, locale="pt-BR",
            viewport={"width": 1280, "height": 900})
        try:
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            pg.goto(url, wait_until="domcontentloaded", timeout=60000)
            texto = ""
            inicio = time.time()
            while time.time() - inicio < espera_max:
                time.sleep(5)
                texto = pg.inner_text("body")
                if "Mais barato" in texto and "% concluído" not in texto:
                    break
            m = re.search(r"Mais barato\s*\n?\s*R\$\s*([\d.]+)", texto)
            if not m:
                raise RuntimeError("Kayak sem preço (bloqueio ou página mudou): " + texto[:150].replace("\n", " | "))
            dec = re.search(r"decolar.{0,400}?R\$\s*([\d.]+)", texto, re.I | re.S)
            # companhia do 1º resultado (lista ordenada pelo menor preço): o nome fica antes do 1º "/ pessoa"
            cia = None
            p1 = texto.find("/ pessoa")
            if p1 > 0:
                trecho = texto[max(0, p1 - 600):p1].lower()
                achadas = [(trecho.rfind(n.lower()), n) for n in ("Azul", "GOL", "LATAM", "TAP", "Copa", "Aerolíneas", "Avianca", "JetSMART", "Sky")]
                achadas = [a for a in achadas if a[0] >= 0]
                cia = max(achadas)[1] if achadas else None
            return {"kayak": _reais(m.group(1)), "decolar": _reais(dec.group(1)) if dec else None, "link": url, "cia": cia}
        finally:
            ctx.close()


if __name__ == "__main__":
    o, d, i, v = sys.argv[1:5]
    print(conferir_kayak(o, d, i, v, headless="--janela" not in sys.argv))

"""
Roda no PC depois das rodadas do GitHub: baixa a lista criptografada das viagens aprovadas,
confere na Kayak (e Decolar, quando anuncia lá) e manda um e-mail curto com a conferência.
A Kayak bloqueia os servidores do GitHub, por isso essa parte fica aqui.
"""
import json, os, subprocess, sys, tempfile
from pathlib import Path

PASTA = Path(__file__).resolve().parent
sys.path.insert(0, str(PASTA))
from buscar_voos import enviar_email, log, fmt_brl, fmt_data, cidade_saida, AEROPORTOS, AVISO_AZUL  # noqa: E402
from conferir_precos import conferir_kayak  # noqa: E402

CONFIG = PASTA / "config.json"
FEITOS = PASTA / "estado_conferencia.json"
REPO = "rapelfpan/cacador-de-voos"
OPENSSL = r"C:\Program Files\Git\usr\bin\openssl.exe"


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def main():
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    feitos = json.loads(FEITOS.read_text(encoding="utf-8")) if FEITOS.exists() else []
    runs = json.loads(gh("run", "list", "-R", REPO, "--workflow", "radar.yml", "--status", "success",
                         "-L", "10", "--json", "databaseId"))
    pessoas = cfg.get("pessoas", 2)
    for run in reversed(runs):
        rid = run["databaseId"]
        if rid in feitos:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run(["gh", "run", "download", str(rid), "-R", REPO, "-n", "pendentes", "-D", tmp],
                               capture_output=True, text=True)
            enc = Path(tmp) / "pendentes.enc"
            if r.returncode != 0 or not enc.exists():
                feitos.append(rid)  # rodada sem viagem aprovada
                continue
            claro = subprocess.run([OPENSSL, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-pass", "env:CHAVE", "-in", str(enc)],
                                   capture_output=True, env={**os.environ, "CHAVE": cfg["chave_pendentes"]}, check=True).stdout
        itens = json.loads(claro.decode("utf-8"))
        blocos = []
        for o in itens:
            org = cidade_saida(o.get("saida"))
            try:
                k = conferir_kayak(org, o["iata"], o["ida"], o["volta"], pessoas)
            except Exception as e:
                log(f"ERRO Kayak (PC) {o['cidade']}: {e}")
                blocos.append(f"🔎 *{o['cidade']}* {fmt_data(o['ida'])}→{fmt_data(o['volta'])}: Kayak não abriu agora; confira no link do e-mail anterior.")
                continue
            melhor = min(o["preco"], k["kayak"])
            total = o["total"] - (o["preco"] - melhor) * pessoas
            log(f"Kayak (PC) {org}-{o['iata']} {o['ida']}->{o['volta']}: R$ {k['kayak']}, Decolar {k['decolar']} (Google {o['preco']})")
            blocos.append(
                f"🔎 *Conferência: {o['cidade']}, {o['pais']}* — {fmt_data(o['ida'])} → {fmt_data(o['volta'])}\n"
                f"🛫 Saída: {AEROPORTOS.get(o.get('saida'), 'Rio ou São Paulo')}{'  ⚠️ SAI DE SÃO PAULO' if org == 'SAO' else ''}\n"
                f"✈️ Por pessoa: Google {fmt_brl(o['preco'])} · Kayak {fmt_brl(k['kayak'])}"
                f"{' · Decolar ' + fmt_brl(k['decolar']) if k['decolar'] else ' · Decolar não anunciou'}\n"
                f"💵 Total p/ {pessoas} com o mais barato: {fmt_brl(total)} "
                f"({'✅ cabe' if total <= o['orcamento'] else '❌ passou'} no orçamento de {fmt_brl(o['orcamento'])})\n"
                f"{AVISO_AZUL + chr(10) if 'azul' in (o.get('cia') or '').lower() else ''}"
                f"🔗 Kayak: {k['link']}")
        if blocos:
            enviar_email(cfg, "🔎 Conferido na Kayak/Decolar: " + ", ".join(o["cidade"] for o in itens), blocos)
            log(f"Conferência da rodada {rid} enviada ({len(itens)} viagem(ns)).")
        feitos.append(rid)
    FEITOS.write_text(json.dumps(feitos[-50:]), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"FALHA GERAL conferência: {e}")
        raise

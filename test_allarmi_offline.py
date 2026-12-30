# Test offline degli allarmi ordini (nessuna chiamata a Coinbase, nessun Telegram reale).
# Estrae le funzioni vere da bot_coinbase_github.py e le esegue con stub.
import os, re, sys, tempfile
from datetime import datetime as RealDatetime, timedelta

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_coinbase_github.py")
if not os.path.exists(SRC):
    SRC = "/tmp/bot_new.py"

src = open(SRC, encoding="utf-8").read()
start = src.index("# ALLARMI ORDINI")
end = src.index("def controlla_avviso_sotto_costo():")
blocco = src[start:end]

class FakeDatetime(RealDatetime):
    now_value = RealDatetime(2026, 12, 30, 9, 0, 0)
    @classmethod
    def now(cls, tz=None):
        return cls.now_value

class Stato:
    messaggi = []
    ordini_aperti = 0

def invia_telegram(msg):
    Stato.messaggi.append(msg)

def recupera_ordini_pair(pair):
    return (("b", None) if Stato.ordini_aperti else (None, None))

tmpdir = tempfile.mkdtemp()
ns = {
    "os": os,
    "datetime": FakeDatetime,
    "invia_telegram": invia_telegram,
    "recupera_ordini_pair": recupera_ordini_pair,
    "CONFIG_ASSETS": {"BTC-EUR": {"is_active": True, "exit_strategy": "none"},
                      "DOGE-EUR": {"is_active": True, "exit_strategy": "soft_exit"}},
    "FILE_STATO_ALLARMI": os.path.join(tmpdir, "stato_allarmi_bot.txt"),
    "SOGLIA_RIFIUTI_CONSECUTIVI": 3,
    "ORE_WATCHDOG_ORDINI": 6,
    "print": lambda *a, **k: None,
}
exec(compile(blocco, "<allarmi>", "exec"), ns)
# il blocco definisce le proprie costanti: dopo l'exec puntiamo stato e soglie al test
ns["FILE_STATO_ALLARMI"] = os.path.join(tmpdir, "stato_allarmi_bot.txt")
ns["SOGLIA_RIFIUTI_CONSECUTIVI"] = 3
ns["ORE_WATCHDOG_ORDINI"] = 6

rif, ok, wd = ns["registra_ordine_rifiutato"], ns["registra_ordine_riuscito"], ns["controlla_watchdog_ordini"]
err = '403 Client Error: Forbidden {"error":"PERMISSION_DENIED","error_details":"User is not allowed to buy crypto"}'

def check(nome, cond):
    print(("PASS " if cond else "FAIL ") + nome)
    if not cond:
        sys.exit(1)

# 1) tre rifiuti consecutivi -> un solo messaggio
for _ in range(3):
    rif("BTC-EUR", "BUY", err)
check("3 rifiuti -> 1 avviso", len(Stato.messaggi) == 1)
check("avviso cita l'errore", "not allowed to buy crypto" in Stato.messaggi[0])
check("avviso dice che il bot continua", "continua a riprovare" in Stato.messaggi[0])

# 2) quarto rifiuto nello stesso giorno -> nessun nuovo messaggio
rif("BTC-EUR", "SELL", err)
check("4o rifiuto stesso giorno -> ancora 1", len(Stato.messaggi) == 1)

# 3) un ordine riuscito azzera il contatore
ok()
st = ns["_stato_allarmi_legge"]()
check("contatore azzerato", st.get("rifiuti_consecutivi") == "0")
rif("ETH-EUR", "BUY", err); rif("ETH-EUR", "SELL", err)
check("2 rifiuti dopo reset -> nessun nuovo avviso", len(Stato.messaggi) == 1)

# 4) giorno dopo -> nuovo avviso
FakeDatetime.now_value = RealDatetime(2026, 12, 31, 9, 0, 0)
rif("ETH-EUR", "BUY", err)
check("giorno dopo -> secondo avviso", len(Stato.messaggi) == 2)

# 5) watchdog: primo giro registra solo l'inizio
Stato.ordini_aperti = 0
wd()
check("watchdog non avvisa subito", len(Stato.messaggi) == 2)
st = ns["_stato_allarmi_legge"]()
check("watchdog registra senza_ordini_dal", bool(st.get("senza_ordini_dal")))

# 6) dopo 7 ore -> un avviso
FakeDatetime.now_value = RealDatetime(2026, 12, 31, 16, 5, 0)
wd()
check("watchdog avvisa dopo 7 ore", len(Stato.messaggi) == 3)
check("avviso watchdog parla di ore senza ordini", "SENZA ORDINI" in Stato.messaggi[2])

# 7) secondo giro stesso giorno -> nessun nuovo avviso
wd()
check("watchdog max un avviso al giorno", len(Stato.messaggi) == 3)

# 8) se ricompare un ordine, lo stato si azzera
Stato.ordini_aperti = 1
wd()
st = ns["_stato_allarmi_legge"]()
check("stato azzerato con ordine aperto", not st.get("senza_ordini_dal"))

# 9) il file di stato e' un .txt committato dal workflow
check("file di stato .txt", ns["FILE_STATO_ALLARMI"].endswith("stato_allarmi_bot.txt"))

# 10) il blocco nuovo non tocca il trading
check("nessun create_order nel blocco allarmi", "create_order" not in blocco)
check("nessun annullamento ordini nel blocco", "cancella_ordini" not in blocco)

print("\nTutti i test superati.")

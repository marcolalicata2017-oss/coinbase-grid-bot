import os
import time
import uuid
import json
import requests
import joblib
import subprocess
import math
import numpy as np
import pandas as pd
from datetime import datetime, timezone, timedelta
import csv
from coinbase.rest import RESTClient

# ==========================================
# CONFIGURAZIONE GENERALE & CARICAMENTO DINAMICO
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
COINBASE_KEY_NAME = os.getenv("COINBASE_KEY_NAME")
COINBASE_KEY_SECRET = os.getenv("COINBASE_KEY_SECRET")

FILE_CONFIG = "config.json"
FILE_DIARIO = "diario_di_bordo.csv"
FILE_PORTAFOGLIO_GIORNALIERO = "storico_portafoglio_giornaliero.csv"
FILE_MODELLO_ML = "modello_volatilta.pkl"

EMOJI_MAP = {
    "BTC": "🪙",
    "ETH": "🔷",
    "SOL": "🟣",
    "DOGE": "🐕",
    "LINK": "🔗",
    "ADA": "🔵",
    "AVAX": "🔺",
    "NEAR": "🟢",
    "SUI": "💧",
    "DEFAULT": "📊"
}

CONFIG_ASSETS = {}
FORCE_GRID_REALIGN = False

def ottieni_decimali_asset(pair):
    try:
        url = f"https://api.exchange.coinbase.com/products/{pair}"
        headers = {"User-Agent": "Python-Bot"}
        resp = requests.get(url, headers=headers, timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            base_increment = data.get("base_increment", "0.01")
            if "." in base_increment:
                return len(base_increment.split(".")[1].rstrip("0"))
    except Exception as e:
        print(f"⚠️ Errore lettura decimali per {pair} da API Coinbase: {e}", flush=True)
    fallback_map = {"BTC-EUR": 8, "ETH-EUR": 4, "SOL-EUR": 2, "LINK-EUR": 2, "DOGE-EUR": 1}
    return fallback_map.get(pair, 2)
    

# ==========================================
# FEE-AWARE, GUARDRAILS E PRECISIONE PREZZI
# ==========================================
FEE_MAKER_DEFAULT = 0.0025   # usate solo se Coinbase non risponde
FEE_TAKER_DEFAULT = 0.0050
FEE_MULT_SELL = 3.0          # sell minimo = round-trip fee * 3
MAX_BUY_DIST = 0.02          # tetto distanza buy (anche in downtrend / alta vol)
MAX_SELL_DIST = 0.05
STALE_BUY_ORE = 36           # ordine BUY "vecchio": si riallinea
STALE_RANGE_ORE = 12         # in range (|prezzo-EMA50| <= 1 ATR) il BUY si riallinea dopo 12h
STALE_RANGE_DRIFT = 0.025    # e con deriva 2.5% (in range)
STALE_RANGE_MIN_SHIFT = 0.006  # ricentro in range solo se il nuovo BUY si sposta di almeno 0.6% (> costo round-trip 0.5%)
STALE_RANGE_MAX_GIORNO = 2   # max ricentri in range per pair nelle ultime 24h (contati dal diario)
STALE_RANGE_GRID_DIST = 0.018  # distanza BUY stimata per il controllo dello spostamento
STALE_DRIFT = 0.04           # prezzo piu' di 4% sopra il BUY (cioe' +2% dal piazzamento): si riallinea
MAX_OVERWEIGHT = 1.25        # niente nuovi BUY se l'asset vale gia' >= 125% del suo peso target
CASH_ALTO_SOGLIA = 0.70      # cash > 70% del portafoglio
CASH_ALTO_GIORNI = 3         # per almeno 3 giorni consecutivi
TRANCHE_PCT_CASH = 0.10      # tranche = 10% del cash libero per asset

SELL_DECADIMENTO_GIORNI = 7     # SELL ancorato al PMC: dopo 7 giorni dall'ultimo acquisto il margine scende
SELL_MARGINE_DECADUTO = 0.010   # a 1,0% lordo (+0,5% netto con maker 0,25% per lato), mai sotto costo
SELL_PMC_COPERTURA_MIN = 0.90   # i lotti noti devono coprire almeno il 90% della quantita' posseduta, altrimenti SELL a prezzo corrente
SELL_TOLLERANZA_KEEP = 0.003    # ricentro solo-BUY: SELL tenuto se entro 0,3% dal target PMC

_FEE_CACHE = None
_PREC_CACHE = {}

def ottieni_fee_coinbase():
    """Legge maker/taker dal tier reale dell'account (una volta per run)."""
    global _FEE_CACHE
    if _FEE_CACHE is not None:
        return _FEE_CACHE
    maker, taker = FEE_MAKER_DEFAULT, FEE_TAKER_DEFAULT
    try:
        res = client.get_transaction_summary()
        ft = res.get('fee_tier', {}) if isinstance(res, dict) else getattr(res, 'fee_tier', {})
        def _g(o, k):
            return o.get(k) if isinstance(o, dict) else getattr(o, k, None)
        m, t = _g(ft, 'maker_fee_rate'), _g(ft, 'taker_fee_rate')
        if m is not None and t is not None:
            maker, taker = float(m), float(t)
            if maker >= 0.05 or taker >= 0.05:   # ricevute in % invece che in frazione
                maker, taker = maker / 100.0, taker / 100.0
    except Exception as e:
        print(f"⚠️ Fee Coinbase non lette, uso default {maker*100:.2f}%/{taker*100:.2f}%: {e}", flush=True)
    _FEE_CACHE = (maker, taker)
    print(f"💸 [FEE] maker={maker*100:.3f}% taker={taker*100:.3f}%", flush=True)
    return _FEE_CACHE

def limiti_distanze():
    """Restituisce (min_buy, max_buy, min_sell, max_sell) in frazione, calibrati sulle fee."""
    maker, taker = ottieni_fee_coinbase()
    round_trip = 2.0 * maker              # BUY limit + SELL limit
    min_sell = max(round_trip * FEE_MULT_SELL, 0.018 if maker >= 0.0025 else 0.0)
    min_buy = round_trip                  # buy mai piu' vicino del costo di andata e ritorno
    max_buy = max(MAX_BUY_DIST, min_buy)
    max_sell = max(MAX_SELL_DIST, min_sell)
    return min_buy, max_buy, min_sell, max_sell

def ottieni_decimali_prezzo(pair):
    """Decimali del prezzo da quote_increment (es. 0.0001 per ADA-EUR)."""
    if pair in _PREC_CACHE:
        return _PREC_CACHE[pair]
    dec = 2
    try:
        resp = requests.get(f"https://api.exchange.coinbase.com/products/{pair}", headers={"User-Agent": "Python-Bot"}, timeout=5)
        if resp.status_code == 200:
            qi = resp.json().get("quote_increment", "0.01")
            dec = len(qi.split(".")[1].rstrip("0")) if "." in qi else 0
    except Exception as e:
        print(f"⚠️ Errore quote_increment {pair}: {e}", flush=True)
    _PREC_CACHE[pair] = dec
    return dec

def formatta_prezzo(pair, prezzo):
    return f"{prezzo:.{ottieni_decimali_prezzo(pair)}f}"

def cash_alto_da_giorni(giorni=CASH_ALTO_GIORNI, soglia=CASH_ALTO_SOGLIA):
    try:
        with open(FILE_PORTAFOGLIO_GIORNALIERO, "r", encoding="utf-8") as f:
            righe = list(csv.DictReader(f))[-giorni:]
        if len(righe) < giorni:
            return False
        for r in righe:
            tot = float(r["Valore_Totale_EUR"])
            if tot <= 0 or float(r["Saldo_EUR"]) / tot <= soglia:
                return False
        return True
    except Exception as e:
        print(f"⚠️ Controllo cash alto fallito: {e}", flush=True)
        return False

def dettagli_buy_aperto(product_id):
    """(prezzo_limite, eta_ore) del BUY aperto, oppure (None, None)."""
    try:
        res = client.list_orders(product_id=product_id, order_status=["OPEN"])
        ordini = res.get('orders', []) if isinstance(res, dict) else getattr(res, 'orders', [])
        for o in ordini or []:
            g = (lambda k: o.get(k)) if isinstance(o, dict) else (lambda k: getattr(o, k, None))
            if g('side') != "BUY":
                continue
            conf = g('order_configuration') or {}
            lim = conf.get('limit_limit_gtc') if isinstance(conf, dict) else getattr(conf, 'limit_limit_gtc', None)
            px = lim.get('limit_price') if isinstance(lim, dict) else getattr(lim, 'limit_price', None)
            created = g('created_time')
            eta = None
            if created:
                dt = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
                eta = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
            return (float(px) if px else None), eta
    except Exception as e:
        print(f"⚠️ Errore dettagli BUY ({product_id}): {e}", flush=True)
        return "ERR", None
    return None, None

def ricentri_range_ultime_24h(pair):
    """Quante volte il diario registra 'Riallineamento BUY Obsoleto' per la pair nelle ultime 24h."""
    try:
        limite = datetime.now() - timedelta(hours=24)
        n = 0
        with open("diario_di_bordo.csv", newline="", encoding="utf-8") as f:
            for r in csv.reader(f):
                if len(r) < 14 or r[1] != pair or "Riallineamento BUY Obsoleto" not in r[13]:
                    continue
                try:
                    if datetime.strptime(r[0], "%Y-%m-%d %H:%M:%S") >= limite:
                        n += 1
                except ValueError:
                    continue
        return n
    except Exception:
        return 0

def ordine_buy_obsoleto(pair, prezzo_attuale, richiedi_esistente=False, ema50=None, atr=None):
    """True se il BUY aperto e' vecchio o il prezzo e' scappato. Se non c'e' nessun BUY
    ritorna True solo con richiedi_esistente=False. In caso di errore API non fa nulla.
    Con ema50 e atr (solo dal punto 9b): se |prezzo-EMA50| <= ATR (range) soglie 12h / 2.5%,
    con ricentro solo se il nuovo BUY si sposta >= 0.6% e max 2 ricentri/giorno per pair."""
    px, eta = dettagli_buy_aperto(pair)
    if px == "ERR":
        return False
    if px is None:
        return not richiedi_esistente
    in_range = bool(ema50 and atr and ema50 > 0 and atr > 0 and abs(prezzo_attuale - ema50) <= atr)
    ore_max, drift_max = (STALE_RANGE_ORE, STALE_RANGE_DRIFT) if in_range else (STALE_BUY_ORE, STALE_DRIFT)
    obsoleto = False
    if eta is not None and eta >= ore_max:
        obsoleto = True
    if prezzo_attuale > 0 and (prezzo_attuale - px) / prezzo_attuale > drift_max:
        obsoleto = True
    if not obsoleto:
        return False
    if in_range:
        # soglie normali ancora superate: nessun limite (comportamento di oggi)
        normale = (eta is not None and eta >= STALE_BUY_ORE) or \
                  (prezzo_attuale > 0 and (prezzo_attuale - px) / prezzo_attuale > STALE_DRIFT)
        if not normale:
            nuovo = prezzo_attuale * (1.0 - STALE_RANGE_GRID_DIST)
            if px <= 0 or (nuovo - px) / px < STALE_RANGE_MIN_SHIFT:
                return False
            if ricentri_range_ultime_24h(pair) >= STALE_RANGE_MAX_GIORNO:
                return False
    return True

def e_sovrappesato(valore_asset, valore_totale, target_pct):
    budget_asset = valore_totale * target_pct / 100.0
    return target_pct > 0 and budget_asset > 0 and valore_asset >= budget_asset * MAX_OVERWEIGHT

def carica_e_sincronizza_config():
    global CONFIG_ASSETS, FORCE_GRID_REALIGN
    if os.path.exists(FILE_CONFIG):
        try:
            with open(FILE_CONFIG, "r", encoding="utf-8") as f:
                cfg_json = json.load(f)
            
            FORCE_GRID_REALIGN = cfg_json.get("force_grid_realign", False)
            assets_json = cfg_json.get("assets", {})
            nuovo_config = {}
            
            for pair, data in assets_json.items():
                sym = pair.split("-")[0]
                emoji = EMOJI_MAP.get(sym, EMOJI_MAP["DEFAULT"])
                decimals = ottieni_decimali_asset(pair)
                
                nuovo_config[pair] = {
                    "grid_dist": data.get("grid_dist_buy", 0.015),
                    "grid_dist_sell": data.get("grid_dist_sell", 0.020),
                    "emoji": emoji,
                    "min_order_eur": 5.0,
                    "decimals": decimals,
                    "target_weight_pct": float(data.get("target_weight_pct", 25.0)),
                    "buy_conviction": float(data.get("buy_conviction", 1.0)),
                    "sell_action": str(data.get("sell_action", "tranche")),
                    "is_active": data.get("is_active", True),
                    "exit_strategy": data.get("exit_strategy", "none")
                }
            
            if nuovo_config:
                CONFIG_ASSETS = nuovo_config
                print(f"✅ [CONFIG] Caricati {len(CONFIG_ASSETS)} asset attivi: {list(CONFIG_ASSETS.keys())}", flush=True)
        except Exception as e:
            print(f"⚠️ [CONFIG] Errore caricamento config.json: {e}", flush=True)

carica_e_sincronizza_config()

client = RESTClient(api_key=COINBASE_KEY_NAME, api_secret=COINBASE_KEY_SECRET, timeout=10)
ULTIMO_STATO_CB = {}

MODELLO_ML = None
if os.path.exists(FILE_MODELLO_ML):
    try:
        MODELLO_ML = joblib.load(FILE_MODELLO_ML)
        print("🤖 [ML INFERENCE] Modello di volatilità caricato con successo!", flush=True)
    except Exception as e:
        print(f"⚠️ [ML INFERENCE] Errore caricamento modello: {e}", flush=True)

# ==========================================
# UTILITIES TELEGRAM & DIARIO DI BORDO
# ==========================================
def invia_telegram(messaggio):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID: return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        data = {"chat_id": TELEGRAM_CHAT_ID, "text": messaggio, "parse_mode": "Markdown"}
        resp = requests.post(url, data=data, timeout=5)
        if resp.status_code != 200:
            data_plain = {"chat_id": TELEGRAM_CHAT_ID, "text": messaggio}
            requests.post(url, data=data_plain, timeout=5)
    except Exception as e:
        print(f"⚠️ Errore invio Telegram: {e}", flush=True)

def registra_su_diario_di_bordo(pair, prezzo_pivot, ema50, saldo_eur, crypto_posseduta, motivo, trend_ok,
                                rsi=50.0, vol_ratio=1.0, target_buy=0.0, target_sell=0.0, 
                                grid_buy_pct=0.0, grid_sell_pct=0.0):
    ora_corrente = time.strftime("%Y-%m-%d %H:%M:%S")
    file_esistente = os.path.exists(FILE_DIARIO)
    
    if "Riallineamento" in motivo and "SELL" in motivo:
        motivo = "SELL Eseguito su Exchange (Saldo Riallineato)"

    HEADER_CSV = "Data_Ora,Pair,Prezzo_Pivot,EMA50,Saldo_EUR_Pool,Crypto_Posseduta,Trend_OK,RSI,Vol_Ratio,Target_BUY,Target_SELL,Grid_BUY_Pct,Grid_SELL_Pct,Motivo\n"
    riga = f'{ora_corrente},{pair},{prezzo_pivot:.2f},{ema50:.2f},{saldo_eur:.2f},{crypto_posseduta:.5f},{trend_ok},{rsi:.1f},{vol_ratio:.2f},{target_buy:.2f},{target_sell:.2f},{grid_buy_pct*100:.2f},{grid_sell_pct*100:.2f},"{motivo}"\n'

    try:
        with open(FILE_DIARIO, "a", encoding="utf-8") as f:
            if not file_esistente:
                f.write(HEADER_CSV)
            f.write(riga)
    except Exception as e:
        print(f"⚠️ Errore scrittura diario ({pair}): {e}", flush=True)

# ==========================================
# GESTIONE AUTO-RESET ONE-SHOT & REALIGN
# ==========================================
def resetta_sell_action_in_config(pair):
    try:
        if os.path.exists(FILE_CONFIG):
            with open(FILE_CONFIG, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            
            if pair in cfg.get("assets", {}):
                cfg["assets"][pair]["sell_action"] = "tranche"
                with open(FILE_CONFIG, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=2)
                
                subprocess.run(["git", "config", "user.name", "Trading-Bot-AutoReset"], check=True)
                subprocess.run(["git", "config", "user.email", "bot@local.autoreset"], check=True)
                subprocess.run(["git", "add", FILE_CONFIG], check=True)
                
                result = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True)
                if result.stdout.strip():
                    subprocess.run(["git", "commit", "-m", f"⚡ [ONE-SHOT] {pair} ripristinato a 'tranche'"], check=True)
                    subprocess.run(["git", "push"], check=True)
                    print(f"✅ [ONE-SHOT RESET] {pair} ripristinato a 'tranche' su GitHub!", flush=True)
    except Exception as e:
        print(f"⚠️ Errore durante il reset di sell_action per {pair}: {e}", flush=True)

def resetta_flag_force_realign():
    try:
        if os.path.exists(FILE_CONFIG):
            with open(FILE_CONFIG, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            
            cfg["force_grid_realign"] = False
            with open(FILE_CONFIG, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
            
            subprocess.run(["git", "config", "user.name", "Trading-Bot-Realign"], check=True)
            subprocess.run(["git", "config", "user.email", "bot@local.realign"], check=True)
            subprocess.run(["git", "add", FILE_CONFIG], check=True)
            result = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True)
            if result.stdout.strip():
                subprocess.run(["git", "commit", "-m", "🔄 [AUDIT RESET] force_grid_realign completato e resettato"], check=True)
                subprocess.run(["git", "push"], check=True)
                print("✅ [REALIGN RESET] Flag force_grid_realign impostato a false su GitHub!", flush=True)
    except Exception as e:
        print(f"⚠️ Errore disattivazione flag force_grid_realign: {e}", flush=True)

# ==========================================
# TRACCIAMENTO PORTAFOGLIO
# ==========================================
def genera_barra_progresso(percentuale, lung=10):
    p = max(0.0, min(1.0, percentuale))
    pieni = int(round(p * lung))
    vuoti = lung - pieni
    return "█" * pieni + "░" * vuoti

# ==========================================
# KPI ESECUZIONE & ALLARME ANTI-CASSA (SOLO REPORT, NESSUN IMPATTO SUL TRADING)
# ==========================================
SOGLIA_ALLARME_CASSA = 0.80      # quota cassa oltre la quale scatta l'allarme
GIORNI_ALLARME_CASSA = 3         # giorni consecutivi richiesti
FILE_FLAG_ALERT_CASSA = "alert_cassa_inviato.txt"

# Avviso vendite sotto costo (fase "solo avviso" voluta da Marco per un mese, poi si valuta il blocco)
AVVISO_SOTTO_COSTO_ATTIVO_FINO_AL = "2026-12-28"
FILE_FLAG_AVVISO_SC = "avviso_sotto_costo_inviato.txt"

def _normalizza_fill(f):
    g = (lambda k: f.get(k)) if isinstance(f, dict) else (lambda k: getattr(f, k, None))
    try:
        return {
            "time": str(g("trade_time") or ""),
            "product": str(g("product_id") or ""),
            "side": str(g("side") or "").upper(),
            "size": float(g("size") or 0.0),
            "price": float(g("price") or 0.0),
            "commission": float(g("commission") or 0.0),
            "liquidity": str(g("liquidity_indicator") or "").upper(),
        }
    except (TypeError, ValueError):
        return None

def recupera_fills(data_inizio):
    """Legge gli eseguiti da Coinbase (sola lettura) da data_inizio (YYYY-MM-DD) a ora.
    Ritorna lista normalizzata (vuota in caso di errore: il report si invia comunque)."""
    fills = []
    try:
        inizio = datetime.strptime(data_inizio, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        fine = datetime.now(timezone.utc)
        cursor = None
        for _ in range(10):  # al massimo 10 pagine da 1000 fill
            kwargs = dict(start_sequence_timestamp=inizio.isoformat(),
                          end_sequence_timestamp=fine.isoformat(), limit=1000)
            if cursor:
                kwargs["cursor"] = cursor
            res = client.get_fills(**kwargs)
            grezzo = res.get("fills", []) if isinstance(res, dict) else getattr(res, "fills", [])
            for f in grezzo:
                nf = _normalizza_fill(f)
                if nf:
                    fills.append(nf)
            cursor = res.get("cursor") if isinstance(res, dict) else getattr(res, "cursor", None)
            if not cursor or not grezzo:
                break
    except Exception as e:
        print(f"⚠️ Lettura fill Coinbase per KPI fallita: {e}", flush=True)
    return fills

def calcola_kpi_fills(fills, giorni=7):
    """KPI dagli eseguiti: conteggi, fee, quota taker, P/L realizzato FIFO (fee incluse),
    carico medio dei lotti aperti e vendite sotto costo (solo avviso, nessun blocco).
    Il P/L realizzato di ogni vendita è attribuito alla data della vendita."""
    kpi = {"n_fill": 0, "n_buy": 0, "n_sell": 0, "fee": 0.0, "taker_pct": 0.0,
           "pnl_7d": 0.0, "pnl_tot": 0.0, "fee_tot": 0.0,
           "vendite_sotto_costo_7d": 0, "perdita_sotto_costo_7d": 0.0,
           "vendite_sotto_costo_recenti": [], "carico": {},
           "vendite_senza_costo_7d": 0, "valore_senza_costo_7d": 0.0,
           "vendite_parziali_7d": 0, "carico_ultimo_acquisto": {}}
    if not fills:
        return kpi
    try:
        fills = sorted(fills, key=lambda f: f["time"])
        adesso = datetime.now(timezone.utc)
        cutoff = (adesso - timedelta(days=giorni)).isoformat()
        cutoff_recenti = (adesso - timedelta(hours=48)).isoformat()
        lotti = {}
        pnl_7d = 0.0
        vol_taker = 0.0
        vol_tot = 0.0
        for f in fills:
            q = f["size"] * f["price"]
            vol_tot += q
            if f["liquidity"] == "TAKER":
                vol_taker += q
            kpi["fee_tot"] += f["commission"]
            if f["time"] >= cutoff:
                kpi["n_fill"] += 1
                kpi["fee"] += f["commission"]
                if f["side"] == "BUY": kpi["n_buy"] += 1
                if f["side"] == "SELL": kpi["n_sell"] += 1
            a = f["product"]
            if f["side"] == "BUY":
                if f["size"] > 0:
                    lotti.setdefault(a, []).append([f["size"], (q + f["commission"]) / f["size"], f["time"]])
            elif f["side"] == "SELL":
                rem = f["size"]
                pnl_lordo = 0.0
                costo_consumato = 0.0
                qta_consumata = 0.0
                while rem > 1e-12 and lotti.get(a):
                    lot = lotti[a][0]
                    take = min(rem, lot[0])
                    pnl_lordo += take * (f["price"] - lot[1])
                    costo_consumato += take * lot[1]
                    qta_consumata += take
                    lot[0] -= take
                    rem -= take
                    if lot[0] <= 1e-12:
                        lotti[a].pop(0)
                # P/L confermato SOLO sulla quantità abbinata a lotti noti, con la sua quota di fee
                # (pro-rata sulla quantità). La quantità senza lotto noto ha costo SCONOSCIUTO:
                # non è una perdita, non entra nel P/L realizzato e non deve mai essere usata
                # per avvisi o futuri blocchi.
                quota_abbinata = (qta_consumata / f["size"]) if f["size"] > 0 else 0.0
                pnl_vendita = pnl_lordo - f["commission"] * quota_abbinata
                if qta_consumata > 0:
                    kpi["pnl_tot"] += pnl_vendita
                    if f["time"] >= cutoff:
                        pnl_7d += pnl_vendita
                        if rem > 1e-9:
                            kpi["vendite_parziali_7d"] += 1
                elif f["time"] >= cutoff:
                    kpi["vendite_senza_costo_7d"] += 1
                    kpi["valore_senza_costo_7d"] += f["size"] * f["price"]
                # vendita sotto costo: pnl negativo sulla parte abbinata (se non ci sono lotti noti
                # il costo è ignoto: niente avviso, niente perdita confermata)
                if qta_consumata > 0 and pnl_vendita < -1e-9:
                    if f["time"] >= cutoff:
                        kpi["vendite_sotto_costo_7d"] += 1
                        kpi["perdita_sotto_costo_7d"] += pnl_vendita
                    if f["time"] >= cutoff_recenti:
                        kpi["vendite_sotto_costo_recenti"].append({
                            "time": f["time"], "product": a, "size": f["size"],
                            "qta_abbinata": qta_consumata,
                            "price": f["price"], "costo_medio": costo_consumato / qta_consumata,
                            "pnl": pnl_vendita})
        kpi["pnl_7d"] = pnl_7d
        kpi["taker_pct"] = (vol_taker / vol_tot * 100.0) if vol_tot > 0 else 0.0
        for a, ls in lotti.items():
            qta = sum(l[0] for l in ls)
            if qta > 1e-12:
                kpi["carico"][a] = [qta, sum(l[0] * l[1] for l in ls) / qta]
                kpi["carico_ultimo_acquisto"][a] = max(l[2] for l in ls)
    except Exception as e:
        print(f"⚠️ Calcolo KPI fill fallito: {e}", flush=True)
    return kpi

_CARICO_CACHE = {"t": 0.0, "v": None}

def carico_posizioni(max_eta_s=120):
    """{pair: (quantita_lotti_aperti, prezzo_medio_carico_con_fee, data_ultimo_acquisto)} dai fill reali (sola lettura).
    Vuoto se i fill non sono leggibili: chi usa il valore ripiega sul prezzo corrente."""
    adesso = time.time()
    if _CARICO_CACHE["v"] is not None and adesso - _CARICO_CACHE["t"] < max_eta_s:
        return _CARICO_CACHE["v"]
    try:
        fills = recupera_fills(prima_data_storico())
        if not fills:
            return {}
        k = calcola_kpi_fills(fills)
        v = {a: (c[0], c[1], k["carico_ultimo_acquisto"].get(a)) for a, c in k["carico"].items()}
    except Exception as e:
        print(f"⚠️ Calcolo PMC fallito: {e}", flush=True)
        return {}
    _CARICO_CACHE["t"], _CARICO_CACHE["v"] = adesso, v
    return v

def prezzo_sell_target(spot, dist_sell, carico, qta_posseduta, ora=None):
    """(prezzo_sell, usa_pmc). Normale: spot*(1+dist). Con PMC noto: max(spot, PMC)*(1+dist), cioe'
    in calo il SELL resta su PMC*(1+margine) e non scende sotto il guadagno previsto; in rialzo e'
    identico a oggi. Dopo SELL_DECADIMENTO_GIORNI dall'ultimo acquisto il margine sul ramo PMC scende
    a SELL_MARGINE_DECADUTO (sempre sopra le fee). Lotti non noti o insufficienti: prezzo corrente."""
    base = spot * (1.0 + dist_sell)
    if not carico or qta_posseduta <= 0:
        return base, False
    q, pmc, ultimo = carico
    if pmc <= 0 or q < SELL_PMC_COPERTURA_MIN * qta_posseduta:
        return base, False
    m = dist_sell
    if ultimo:
        try:
            dt = datetime.fromisoformat(str(ultimo).replace("Z", "+00:00"))
            eta_g = ((ora or datetime.now(timezone.utc)) - dt).total_seconds() / 86400.0
            if eta_g >= SELL_DECADIMENTO_GIORNI:
                m = min(m, SELL_MARGINE_DECADUTO)
        except ValueError:
            pass
    pmc_t = pmc * (1.0 + m)
    if pmc_t > base:
        return pmc_t, True
    return base, False

def dettagli_sell_aperto(product_id):
    """Prezzo limite del SELL aperto, None se non c'e', "ERR" se l'API fallisce."""
    try:
        res = client.list_orders(product_id=product_id, order_status=["OPEN"])
        ordini = res.get('orders', []) if isinstance(res, dict) else getattr(res, 'orders', [])
        for o in ordini or []:
            g = (lambda k: o.get(k)) if isinstance(o, dict) else (lambda k: getattr(o, k, None))
            if g('side') != "SELL":
                continue
            conf = g('order_configuration') or {}
            lim = conf.get('limit_limit_gtc') if isinstance(conf, dict) else getattr(conf, 'limit_limit_gtc', None)
            px = lim.get('limit_price') if isinstance(lim, dict) else getattr(lim, 'limit_price', None)
            return float(px) if px else None
    except Exception as e:
        print(f"⚠️ Errore dettagli SELL ({product_id}): {e}", flush=True)
        return "ERR"
    return None

def distanza_sell_dinamica(grid_dist_sell_base, rsi, volume_ratio):
    """Dynamic Profit Progression (rialzo: profitti crescenti). Ritorna (distanza, etichetta)."""
    if rsi >= 75 and volume_ratio >= 2.0:
        return max(grid_dist_sell_base * 2.2, 0.038), "P"
    elif rsi >= 65 and volume_ratio >= 1.5:
        return max(grid_dist_sell_base * 1.5, 0.028), "H"
    elif rsi <= 40:
        return max(grid_dist_sell_base * 0.75, 0.018), "F"
    return max(grid_dist_sell_base, 0.018), ""

def sell_resta_valido(pair, prezzo, rsi, volume_ratio, qta_posseduta):
    """Ricentro solo-BUY: True se il SELL esistente puo' restare dov'e'. Se il ramo PMC non domina
    (rialzo o lotti non noti) resta com'e' (PR #8); altrimenti deve essere entro la tolleranza dal target PMC."""
    try:
        cfg = CONFIG_ASSETS[pair]
        dist, _ = distanza_sell_dinamica(cfg.get("grid_dist_sell", 0.020), rsi, volume_ratio)
        _, _, min_sell, max_sell = limiti_distanze()
        dist = min(max(dist, min_sell), max_sell)
        target, usa_pmc = prezzo_sell_target(prezzo, dist, carico_posizioni().get(pair), qta_posseduta)
        if not usa_pmc:
            return True
        px = dettagli_sell_aperto(pair)
        if px is None or px == "ERR":
            return True
        return abs(px - target) / target <= SELL_TOLLERANZA_KEEP
    except Exception as e:
        print(f"⚠️ Controllo SELL vs PMC fallito ({pair}): {e}", flush=True)
        return True

def statistiche_cassa(giorni=7, soglia=SOGLIA_ALLARME_CASSA):
    """Legge lo storico giornaliero: quota cassa media negli ultimi `giorni`, giorni sopra soglia
    e giorni consecutivi (dalla fine) con cassa >= soglia."""
    stat = {"media_pct": 0.0, "giorni_sopra_soglia": 0, "consecutivi_sopra_soglia": 0, "n_giorni": 0}
    try:
        if not os.path.exists(FILE_PORTAFOGLIO_GIORNALIERO):
            return stat
        quote = []
        with open(FILE_PORTAFOGLIO_GIORNALIERO, "r", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                try:
                    tot = float(r["Valore_Totale_EUR"])
                    cash = float(r["Saldo_EUR"])
                    if tot > 0:
                        quote.append(cash / tot)
                except (KeyError, TypeError, ValueError):
                    continue
        recenti = quote[-giorni:]
        stat["n_giorni"] = len(recenti)
        if recenti:
            stat["media_pct"] = sum(recenti) / len(recenti) * 100.0
            stat["giorni_sopra_soglia"] = sum(1 for q in recenti if q >= soglia)
        cons = 0
        for q in reversed(quote):
            if q >= soglia:
                cons += 1
            else:
                break
        stat["consecutivi_sopra_soglia"] = cons
    except Exception as e:
        print(f"⚠️ Statistiche cassa fallite: {e}", flush=True)
    return stat

def prima_data_storico():
    """Prima data presente nello storico giornaliero (fallback: 30 giorni fa)."""
    try:
        if os.path.exists(FILE_PORTAFOGLIO_GIORNALIERO):
            with open(FILE_PORTAFOGLIO_GIORNALIERO, "r", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    if r.get("Data"):
                        return r["Data"]
    except Exception:
        pass
    return (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")

def controlla_allarme_cassa():
    """Invia un alert Telegram (max 1 al giorno) se la cassa resta >= soglia per N giorni consecutivi.
    Solo notifica: nessuna azione di trading."""
    try:
        stat = statistiche_cassa(giorni=GIORNI_ALLARME_CASSA)
        if stat["consecutivi_sopra_soglia"] < GIORNI_ALLARME_CASSA:
            return False
        oggi = datetime.now().strftime("%Y-%m-%d")
        if os.path.exists(FILE_FLAG_ALERT_CASSA):
            try:
                with open(FILE_FLAG_ALERT_CASSA, "r", encoding="utf-8") as f:
                    if f.read().strip() == oggi:
                        return False
            except Exception:
                pass
        invia_telegram(f"⚠️ *ALLARME CASSA ALTA*\n"
                       f"La cassa è da *{stat['consecutivi_sopra_soglia']} giorni consecutivi* oltre il "
                       f"{SOGLIA_ALLARME_CASSA*100:.0f}% del portafoglio (media ultimi giorni: {stat['media_pct']:.0f}%).\n"
                       f"Il bot non sta investendo: conviene controllare griglie e auditor.")
        with open(FILE_FLAG_ALERT_CASSA, "w", encoding="utf-8") as f:
            f.write(oggi)
        return True
    except Exception as e:
        print(f"⚠️ Allarme cassa fallito: {e}", flush=True)
        return False


# ==========================================
# ALLARMI ORDINI (solo notifiche, nessun blocco del trading)
# ==========================================
FILE_STATO_ALLARMI = "stato_allarmi_bot.txt"
SOGLIA_RIFIUTI_CONSECUTIVI = 3   # rifiuti consecutivi prima dell'avviso
ORE_WATCHDOG_ORDINI = 6          # ore senza nessun ordine aperto prima dell'avviso

def _stato_allarmi_legge():
    st = {}
    try:
        if os.path.exists(FILE_STATO_ALLARMI):
            with open(FILE_STATO_ALLARMI, "r", encoding="utf-8") as f:
                for riga in f:
                    if "=" in riga:
                        k, v = riga.rstrip("\n").split("=", 1)
                        st[k.strip()] = v.strip()
    except Exception as e:
        print(f"⚠️ Lettura stato allarmi fallita: {e}", flush=True)
    return st

def _stato_allarmi_scrive(st):
    try:
        with open(FILE_STATO_ALLARMI, "w", encoding="utf-8") as f:
            for k in ("rifiuti_consecutivi", "ultimo_errore", "ultimo_avviso_rifiuti",
                      "senza_ordini_dal", "ultimo_avviso_ordini"):
                if st.get(k):
                    f.write(f"{k}={st[k]}\n")
    except Exception as e:
        print(f"⚠️ Scrittura stato allarmi fallita: {e}", flush=True)

def registra_ordine_rifiutato(pair, lato, errore):
    """Avvisa su Telegram dopo N rifiuti consecutivi di ordine (max un avviso al giorno).
    Solo notifica: il bot continua a ritentare e non cambia nessuna regola di trading."""
    try:
        st = _stato_allarmi_legge()
        n = int(st.get("rifiuti_consecutivi", "0") or 0) + 1
        st["rifiuti_consecutivi"] = str(n)
        st["ultimo_errore"] = f"{pair} {lato}: {str(errore)}".replace("\n", " ")[:300]
        oggi = datetime.now().strftime("%Y-%m-%d")
        if n >= SOGLIA_RIFIUTI_CONSECUTIVI and st.get("ultimo_avviso_rifiuti") != oggi:
            invia_telegram(
                f"🚫 *ORDINI RIFIUTATI DALLO SCAMBIO* ({n} di fila)\n"
                f"Ultimo errore: {st['ultimo_errore']}\n\n"
                f"ℹ️ Il bot continua a riprovare a ogni ciclo e non cambia nulla da solo. "
                f"Finché lo scambio rifiuta, nessun acquisto e nessuna vendita possono essere eseguiti: "
                f"conviene controllare il conto (notifiche, verifica, assistenza).")
            st["ultimo_avviso_rifiuti"] = oggi
            print(f"🚫 Allarme rifiuti ordini inviato ({n} di fila)", flush=True)
        _stato_allarmi_scrive(st)
    except Exception as e:
        print(f"⚠️ Allarme rifiuti ordini fallito: {e}", flush=True)

def registra_ordine_riuscito():
    """Azzera il contatore dei rifiuti dopo un ordine piazzato con successo."""
    try:
        st = _stato_allarmi_legge()
        if st.get("rifiuti_consecutivi") not in (None, "", "0"):
            st["rifiuti_consecutivi"] = "0"
            st.pop("ultimo_errore", None)
            _stato_allarmi_scrive(st)
    except Exception as e:
        print(f"⚠️ Reset contatore rifiuti fallito: {e}", flush=True)

def controlla_watchdog_ordini():
    """Se non c'è NESSUN ordine aperto per ORE_WATCHDOG_ORDINI ore mentre il config ha asset
    attivi, avvisa su Telegram (max un avviso al giorno). Solo notifica."""
    try:
        aperti = 0
        for pair in list(CONFIG_ASSETS.keys()):
            cfg = CONFIG_ASSETS[pair]
            if not cfg.get("is_active", True) or cfg.get("exit_strategy") == "soft_exit":
                continue
            id_buy, id_sell = recupera_ordini_pair(pair)
            if id_buy or id_sell:
                aperti += 1
        st = _stato_allarmi_legge()
        adesso = datetime.now()
        oggi = adesso.strftime("%Y-%m-%d")
        if aperti > 0:
            if st.pop("senza_ordini_dal", None):
                _stato_allarmi_scrive(st)
            return
        dal = st.get("senza_ordini_dal")
        if not dal:
            st["senza_ordini_dal"] = adesso.isoformat(timespec="seconds")
            _stato_allarmi_scrive(st)
            return
        ore = (adesso - datetime.fromisoformat(dal)).total_seconds() / 3600.0
        if ore >= ORE_WATCHDOG_ORDINI and st.get("ultimo_avviso_ordini") != oggi:
            invia_telegram(
                f"🛑 *BOT SENZA ORDINI APERTI* da {ore:.0f} ore\n"
                f"Nessuna griglia attiva su nessun asset, mentre il config li ha attivi.\n\n"
                f"ℹ️ Solo segnalazione: il bot continua a girare. Se gli ordini vengono rifiutati, "
                f"l'errore esatto è nel log del workflow su GitHub.")
            st["ultimo_avviso_ordini"] = oggi
            _stato_allarmi_scrive(st)
            print(f"🛑 Allarme watchdog ordini inviato ({ore:.1f} ore senza ordini)", flush=True)
    except Exception as e:
        print(f"⚠️ Watchdog ordini fallito: {e}", flush=True)

def controlla_avviso_sotto_costo():
    """Avvisa su Telegram quando una vendita chiude SOTTO il costo medio (fee incluse) dei lotti
    che sta smobilizzando. Fase "solo avviso" voluta da Marco: NON blocca nessuna vendita,
    il trading non cambia. Attivo fino ad AVVISO_SOTTO_COSTO_ATTIVO_FINO_AL, poi si valuta
    con Marco la fase successiva. Ogni eseguito sotto costo e notificato una sola volta
    (timestamp salvato nel file flag)."""
    try:
        if datetime.now(timezone.utc).date().isoformat() > AVVISO_SOTTO_COSTO_ATTIVO_FINO_AL:
            return
        gia_notificati = set()
        if os.path.exists(FILE_FLAG_AVVISO_SC):
            try:
                with open(FILE_FLAG_AVVISO_SC, "r", encoding="utf-8") as f:
                    gia_notificati = set(f.read().split())
            except Exception:
                gia_notificati = set()
        fills = recupera_fills(prima_data_storico())
        kpi = calcola_kpi_fills(fills, giorni=7)
        nuove = [v for v in kpi["vendite_sotto_costo_recenti"] if v["time"] not in gia_notificati]
        if not nuove:
            return
        nuove.sort(key=lambda v: v["time"])
        linee = []
        for v in nuove:
            data_v = v["time"][:16].replace("T", " ")
            nota_parz = "" if abs(v["qta_abbinata"] - v["size"]) <= 1e-9 else \
                        f" (P/L solo su {v['qta_abbinata']:g} di {v['size']:g}, il resto senza costo noto)"
            linee.append(f"• {data_v} UTC - {v['product']}: venduto {v['size']:g} a {v['price']:.4f}€ "
                         f"(costo medio {v['costo_medio']:.4f}€, fee incl.) → {v['pnl']:+.2f} EUR{nota_parz}")
        msg = "⚠️ *AVVISO: vendita sotto costo (fee incluse)*\n" + "\n".join(linee) + \
              "\n\nℹ️ Solo segnalazione: il bot NON blocca vendite. Il controllo resta in osservazione fino al " \
              + AVVISO_SOTTO_COSTO_ATTIVO_FINO_AL + "."
        invia_telegram(msg)
        gia_notificati.update(v["time"] for v in nuove)
        with open(FILE_FLAG_AVVISO_SC, "w", encoding="utf-8") as f:
            f.write("\n".join(sorted(gia_notificati)))
        print(f"⚠️ Avviso sotto costo inviato ({len(nuove)} vendite)", flush=True)
    except Exception as e:
        print(f"⚠️ Errore controlla_avviso_sotto_costo: {e}", flush=True)


def traccia_portafoglio_giornaliero(prezzi_attuali, saldo_eur_totale, dict_cripto_totale, stati_cb):
    ora_dt = datetime.now()
    oggi = ora_dt.strftime("%Y-%m-%d")

    valore_cripto_totale = 0.0
    dettagli_cripto_val = {}
    
    for pair, prezzo in prezzi_attuali.items():
        sym = pair.split("-")[0]
        qta = dict_cripto_totale.get(sym, 0.0)
        val = qta * (prezzo if prezzo else 0.0)
        dettagli_cripto_val[sym] = (val, qta)
        valore_cripto_totale += val

    valore_totale = saldo_eur_totale + valore_cripto_totale
    file_esiste = os.path.exists(FILE_PORTAFOGLIO_GIORNALIERO)
    gia_registrato_oggi = False

    if file_esiste:
        try:
            with open(FILE_PORTAFOGLIO_GIORNALIERO, "r", encoding="utf-8") as f:
                righe = f.readlines()
                if any(riga.startswith(oggi) for riga in righe):
                    gia_registrato_oggi = True
        except: pass

    if not gia_registrato_oggi:
        print(f"📊 [CSV] Registrazione portafoglio per il giorno {oggi}...", flush=True)
        intestazione = "Data,Saldo_EUR,Valore_Crypto_EUR,Valore_Totale_EUR\n"
        riga = f"{oggi},{saldo_eur_totale:.2f},{valore_cripto_totale:.2f},{valore_totale:.2f}\n"
        try:
            with open(FILE_PORTAFOGLIO_GIORNALIERO, "a", encoding="utf-8") as f:
                if not file_esiste:
                    f.write(intestazione)
                f.write(riga)
        except Exception as e:
            print(f"Errore registrazione CSV portafoglio: {e}", flush=True)

    is_domenica = (ora_dt.weekday() == 6)
    is_sera = (ora_dt.hour >= 20)
    
    file_flag_domenica = "report_domenica_inviato.txt"
    gia_inviato_domenica = False
    if os.path.exists(file_flag_domenica):
        try:
            with open(file_flag_domenica, "r", encoding="utf-8") as f:
                if f.read().strip() == oggi:
                    gia_inviato_domenica = True
        except: pass

    if is_domenica and is_sera and not gia_inviato_domenica:
        valore_7_gg_fa = valore_totale
        valore_iniziale = valore_totale
        
        try:
            if os.path.exists(FILE_PORTAFOGLIO_GIORNALIERO):
                df = pd.read_csv(FILE_PORTAFOGLIO_GIORNALIERO)
                if not df.empty:
                    valore_iniziale = float(df.iloc[0]["Valore_Totale_EUR"])
                    valore_7_gg_fa = float(df.iloc[-7]["Valore_Totale_EUR"]) if len(df) >= 7 else valore_iniziale
        except Exception as e:
            print(f"Avviso lettura storico: {e}", flush=True)

        diff_sett = valore_totale - valore_7_gg_fa
        pct_sett = ((diff_sett) / valore_7_gg_fa * 100) if valore_7_gg_fa > 0 else 0.0
        emoji_sett = "🟢" if diff_sett >= 0 else "🔴"
        segno_sett = "+" if diff_sett >= 0 else ""

        diff_overall = valore_totale - valore_iniziale
        pct_overall = ((diff_overall) / valore_iniziale * 100) if valore_iniziale > 0 else 0.0
        emoji_overall = "🟢" if diff_overall >= 0 else "🔴"
        segno_overall = "+" if diff_overall >= 0 else ""

        pct_eur = (saldo_eur_totale / valore_totale) if valore_totale > 0 else 1.0
        barra_eur = genera_barra_progresso(pct_eur)

        msg_report = f"📊 *REPORT SETTIMANALE PORTAFOGLIO*\n" \
                     f"📅 Domenica {ora_dt.strftime('%d/%m/%Y')}\n\n" \
                     f"💰 Valore Totale: *{valore_totale:.2f} EUR*\n" \
                     f"📈 Rispetto a Dom. Scorsa: *{segno_sett}{pct_sett:.2f}%* ({emoji_sett} {segno_sett}{diff_sett:.2f} EUR)\n" \
                     f"🚀 Crescita Overall: *{segno_overall}{pct_overall:.2f}%* ({emoji_overall} {segno_overall}{diff_overall:.2f} EUR)\n\n" \
                     f"📊 *Composizione Portafoglio:*\n" \
                     f"`[{barra_eur}]` {pct_eur*100:.0f}% Saldo EUR ({saldo_eur_totale:.2f} EUR)\n"

        for pair, cfg in CONFIG_ASSETS.items():
            sym = pair.split("-")[0]
            val, qta = dettagli_cripto_val.get(sym, (0.0, 0.0))
            pct_asset = (val / valore_totale) if valore_totale > 0 else 0.0
            barra_asset = genera_barra_progresso(pct_asset)
            msg_report += f"`[{barra_asset}]` {pct_asset*100:.0f}% {cfg['emoji']} {sym} ({val:.2f} EUR | {qta:.{cfg['decimals']}f} {sym})\n"

        # KPI di esecuzione dagli eseguiti reali Coinbase (sola lettura; il report si invia anche se fallisce)
        try:
            fills = recupera_fills(prima_data_storico())
            kpi = calcola_kpi_fills(fills, giorni=7)
            cassa = statistiche_cassa(giorni=7)
            segno_7d = "+" if kpi["pnl_7d"] >= 0 else ""
            segno_tot = "+" if kpi["pnl_tot"] >= 0 else ""
            msg_report += f"\n📉 *KPI settimana (eseguiti reali Coinbase):*\n" \
                          f"• Fill: {kpi['n_fill']} (buy {kpi['n_buy']} / sell {kpi['n_sell']})\n" \
                          f"• Fee pagate: {kpi['fee']:.2f} EUR (taker {kpi['taker_pct']:.0f}% dei volumi)\n" \
                          f"• P/L realizzato: *{segno_7d}{kpi['pnl_7d']:.2f} EUR* (totale {segno_tot}{kpi['pnl_tot']:.2f} EUR, fee totali {kpi['fee_tot']:.2f} EUR)\n" \
                          f"• Cassa media: {cassa['media_pct']:.0f}% (giorni ≥80%: {cassa['giorni_sopra_soglia']})\n" \
                          f"• Vendite sotto costo: {kpi['vendite_sotto_costo_7d']} ({kpi['perdita_sotto_costo_7d']:+.2f} EUR)\n"
            if kpi["vendite_senza_costo_7d"] > 0 or kpi["vendite_parziali_7d"] > 0:
                msg_report += f"• Vendite senza costo noto: {kpi['vendite_senza_costo_7d']} " \
                              f"(+{kpi['vendite_parziali_7d']} parziali): escluse dal P/L, mai contate come perdita\n"
            carichi = []
            for pair, (qta_c, costo_c) in kpi["carico"].items():
                sym = pair.split("-")[0]
                prezzo_now = prezzi_attuali.get(pair)
                if prezzo_now and qta_c * prezzo_now >= 1.0:
                    diff_pct = (prezzo_now - costo_c) / costo_c * 100.0 if costo_c > 0 else 0.0
                    carichi.append(f"{sym} {costo_c:.2f}€ ({diff_pct:+.1f}%)")
            if carichi:
                msg_report += f"• Carico medio posizioni: {', '.join(carichi)}\n"
        except Exception as e:
            print(f"⚠️ Sezione KPI del report fallita: {e}", flush=True)

        invia_telegram(msg_report)
        try:
            with open(file_flag_domenica, "w", encoding="utf-8") as f:
                f.write(oggi)
        except: pass

    # Allarme anti-cassa (solo notifica, max 1 al giorno)
    controlla_allarme_cassa()
    # Avviso vendite sotto costo medio + fee (solo notifica, nessun blocco)
    controlla_avviso_sotto_costo()

# ==========================================
# API COINBASE & MERCATO (CON CALCOLO ATR)
# ==========================================
def ottieni_dati_mercato_avanzati(product_id):
    url = f"https://api.exchange.coinbase.com/products/{product_id}/candles?granularity=3600"
    headers = {"User-Agent": "Python-Bot"}
    for tentativo in range(3):
        try:
            resp = requests.get(url, headers=headers, timeout=8)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list) and len(data) >= 20:
                    candele = list(reversed(data))
                    highs = pd.Series([float(c[2]) for c in candele])
                    lows = pd.Series([float(c[1]) for c in candele])
                    prezzi_chiusura = pd.Series([float(c[4]) for c in candele])
                    volumi = pd.Series([float(c[5]) for c in candele])

                    prezzo_attuale = prezzi_chiusura.iloc[-1]
                    span_ema = min(50, len(prezzi_chiusura))
                    ema50 = prezzi_chiusura.ewm(span=span_ema, adjust=False).mean().iloc[-1]

                    # CALCOLO ATR (Average True Range a 14 periodi)
                    prev_close = prezzi_chiusura.shift(1)
                    tr1 = highs - lows
                    tr2 = (highs - prev_close).abs()
                    tr3 = (lows - prev_close).abs()
                    true_range = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
                    atr = true_range.rolling(14).mean().iloc[-1]
                    if pd.isna(atr) or atr <= 0:
                        atr = prezzo_attuale * 0.02  # Fallback al 2%

                    # RSI
                    delta = prezzi_chiusura.diff()
                    window_rsi = min(14, len(prezzi_chiusura) - 1)
                    gain = (delta.where(delta > 0, 0)).rolling(window=max(1, window_rsi)).mean()
                    loss = (-delta.where(delta < 0, 0)).rolling(window=max(1, window_rsi)).mean()
                    rs = gain / loss
                    rsi_series = 100 - (100 / (1 + rs))
                    rsi_attuale = rsi_series.iloc[-1] if not pd.isna(rsi_series.iloc[-1]) else 50.0

                    # Volumi
                    vol_ora_attuale = volumi.iloc[-1]
                    vol_medio = volumi.tail(min(24, len(volumi))).mean()
                    volume_ratio = (vol_ora_attuale / vol_medio) if vol_medio > 0 else 1.0

                    returns = prezzi_chiusura.pct_change()
                    returns_ultimo = returns.iloc[-1] if not pd.isna(returns.iloc[-1]) else 0.0
                    vol_24h = returns.tail(min(24, len(returns))).std()
                    vol_24h = 0.0 if pd.isna(vol_24h) else vol_24h

                    return prezzo_attuale, ema50, atr, returns_ultimo, vol_24h, rsi_attuale, volume_ratio
        except Exception as e:
            print(f"⚠️ Errore API candele ({product_id}): {e}", flush=True)
        time.sleep(1)
    
    try:
        url_ticker = f"https://api.exchange.coinbase.com/products/{product_id}/ticker"
        resp_t = requests.get(url_ticker, headers=headers, timeout=5)
        if resp_t.status_code == 200:
            px = float(resp_t.json().get('price', 0.0))
            if px > 0: return px, px, px * 0.02, 0.0, 0.0, 50.0, 1.0
    except Exception as e:
        print(f"❌ Fallito recupero ticker per {product_id}: {e}", flush=True)

    return None, None, 0.0, 0.0, 0.0, 50.0, 1.0

def controlla_saldi_globali():
    saldo_eur_totale = 0.0
    saldo_eur_disp = 0.0
    cripto_dict_totale = {}
    cripto_dict_disp = {}
    
    for tentativo in range(3):
        try:
            conti = client.get_accounts()
            lista_conti = conti.get('accounts', []) if isinstance(conti, dict) else getattr(conti, 'accounts', [])
            
            for conto in lista_conti:
                valuta = conto.get('currency') if isinstance(conto, dict) else getattr(conto, 'currency', None)
                disp_obj = conto.get('available_balance', {}) if isinstance(conto, dict) else getattr(conto, 'available_balance', {})
                hold_obj = conto.get('hold', {}) if isinstance(conto, dict) else getattr(conto, 'hold', {})
                
                def estrai_valore(obj):
                    if not obj: return 0.0
                    if isinstance(obj, dict): return float(obj.get('value', 0.0))
                    elif hasattr(obj, 'value'): return float(getattr(obj, 'value', 0.0))
                    try: return float(obj)
                    except: return 0.0

                v_disp = estrai_valore(disp_obj)
                v_hold = estrai_valore(hold_obj)
                valore_totale = v_disp + v_hold
                
                if valuta == "EUR":
                    saldo_eur_totale = valore_totale
                    saldo_eur_disp = v_disp
                elif valuta:
                    cripto_dict_totale[valuta] = valore_totale
                    cripto_dict_disp[valuta] = v_disp
                    
            return saldo_eur_totale, saldo_eur_disp, cripto_dict_totale, cripto_dict_disp
        except Exception as e:
            print(f"⚠️ Errore lettura saldi (tentativo {tentativo+1}): {e}", flush=True)
            time.sleep(2)
            
    return 0.0, 0.0, cripto_dict_totale, cripto_dict_disp

def recupera_ordini_pair(product_id):
    id_buy, id_sell = None, None
    for tentativo in range(3):
        try:
            res = client.list_orders(product_id=product_id, order_status=["OPEN"])
            ordini = res.get('orders', []) if isinstance(res, dict) else getattr(res, 'orders', [])
            if ordini:
                for o in ordini:
                    side = o.get('side') if isinstance(o, dict) else getattr(o, 'side', None)
                    o_id = o.get('order_id') if isinstance(o, dict) else getattr(o, 'order_id', None)
                    if side == "BUY": id_buy = o_id
                    elif side == "SELL": id_sell = o_id
            return id_buy, id_sell
        except Exception as e:
            print(f"⚠️ Errore lettura ordini ({product_id}): {e}", flush=True)
            time.sleep(2)
    return None, None

def cancella_ordini_pair(product_id, cancella_solo_buy=False):
    try:
        res = client.list_orders(product_id=product_id, order_status=["OPEN"])
        ordini = res.get('orders', []) if isinstance(res, dict) else getattr(res, 'orders', [])
        ids_da_cancellare = []
        if ordini:
            for o in ordini:
                side = o.get('side') if isinstance(o, dict) else getattr(o, 'side', None)
                o_id = o.get('order_id') if isinstance(o, dict) else getattr(o, 'order_id', None)
                if cancella_solo_buy:
                    if side == "BUY" and o_id: ids_da_cancellare.append(o_id)
                else:
                    if o_id: ids_da_cancellare.append(o_id)

        if ids_da_cancellare:
            client.cancel_orders(order_ids=ids_da_cancellare)
            print(f"-> [DEBUG] Cancellati ordini per {product_id}", flush=True)
    except Exception as e:
        print(f"⚠️ Errore cancellazione ordini {product_id}: {e}", flush=True)

# ==========================================
# LOGICA DI PIAZZAMENTO GRIGLIA CON BANDA ATR
# ==========================================
def piazza_nuova_griglia(pair, prezzo_rif, autorizza_buy=True, motivo_reset="Reset", 
                         ema50=0.0, atr=0.0, returns_24h=0.0, vol_24h=0.0, rsi=50.0, volume_ratio=1.0,
                         valore_totale_portafoglio=0.0, solo_buy=False):
    global ULTIMO_STATO_CB
    cfg = CONFIG_ASSETS[pair]
    symbol_crypto = pair.split("-")[0]
    grid_dist_base = cfg.get("grid_dist", 0.015)
    grid_dist_sell_base = cfg.get("grid_dist_sell", 0.020)
    min_order_eur = cfg["min_order_eur"]
    dec = cfg["decimals"]
    emoji = cfg["emoji"]
    
    target_weight_pct = cfg.get("target_weight_pct", 25.0)
    buy_conviction = max(0.0, min(2.0, cfg.get("buy_conviction", 1.0)))
    sell_action = cfg.get("sell_action", "tranche")

    # 1. Spaziatura Dinamica Buy basata su ATR e Downtrend
    grid_dist_buy = grid_dist_base
    if prezzo_rif < ema50 and ema50 > 0:
        # Se siamo sotto la media mobile, allarghiamo lo spread per comprare solo sui veri minimi
        distanza_ema_pct = (ema50 - prezzo_rif) / ema50
        grid_dist_buy = max(grid_dist_base * 1.5, min(0.045, distanza_ema_pct * 1.2))
        motivo_reset += " 🌊[Downtrend Buy Ladder]"

    if MODELLO_ML is not None and ema50 > 0:
        try:
            dist_ema50 = (prezzo_rif - ema50) / ema50
            input_ml = [[returns_24h, vol_24h, dist_ema50]]
            if MODELLO_ML.predict(input_ml)[0] == 1:
                grid_dist_buy = max(grid_dist_buy, grid_dist_base * 1.5)
                motivo_reset += " ⚡[ML High Vol]"
        except: pass

    # 2. Dynamic Profit Progression (Adattato alle nuove fee 0.25% maker / 0.50% taker)
    grid_dist_sell, _k = distanza_sell_dinamica(grid_dist_sell_base, rsi, volume_ratio)
    label_profit = {
        "P": f" 🚀[Parabolic Momentum: +{grid_dist_sell*100:.1f}%]",
        "H": f" 📈[Dynamic Profit HIGH: +{grid_dist_sell*100:.1f}%]",
        "F": f" 🎯[Fast Harvesting: +{grid_dist_sell*100:.1f}%]",
        "": "",
    }[_k]

    motivo_reset += label_profit

    # 3. Distanze calibrate sulle fee reali + tetti (override di widening ATR/ML)
    min_buy, max_buy, min_sell, max_sell = limiti_distanze()
    grid_dist_buy = min(max(grid_dist_buy, min_buy), max_buy)
    grid_dist_sell = min(max(grid_dist_sell, min_sell), max_sell)

    cancella_ordini_pair(pair, cancella_solo_buy=solo_buy)

    saldo_eur_totale, saldo_eur_disp, dict_cripto_totale, dict_cripto_disp = controlla_saldi_globali()
    crypto_posseduta_disp = dict_cripto_disp.get(symbol_crypto, 0.0)

    if (crypto_posseduta_disp * prezzo_rif) < 0.50:
        crypto_posseduta_disp = 0.0
    if solo_buy:
        crypto_posseduta_disp = 0.0   # ricentro solo-BUY: il SELL esistente resta com'e'

    # 4. Anti-cash: cash alto da giorni (storico) E adesso (saldi live), non in downtrend
    tranche_anti_cash = False
    cash_live_pct = (saldo_eur_totale / valore_totale_portafoglio) if valore_totale_portafoglio > 0 else 1.0
    if (autorizza_buy and buy_conviction > 0 and target_weight_pct > 0 and cash_live_pct > CASH_ALTO_SOGLIA
            and ema50 > 0 and prezzo_rif >= ema50 * 0.995 and cash_alto_da_giorni()):
        grid_dist_buy = max(min_buy, 0.005)
        tranche_anti_cash = True
        motivo_reset += " 💧[Anti-Cash Tranche]"

    # Sizing Dinamico a Bande Flessibili
    budget_totale_asset = (valore_totale_portafoglio * target_weight_pct) / 100.0 if valore_totale_portafoglio > 0 else saldo_eur_totale
    budget_buy_raw = budget_totale_asset * 0.20 * buy_conviction

    budget_buy_protetto = max(budget_buy_raw, min_order_eur) if buy_conviction > 0 else 0.0
    if saldo_eur_disp > 0 and budget_buy_protetto > 0:
        budget_buy_protetto = min(budget_buy_protetto, max(min_order_eur, saldo_eur_disp * 0.25))

    budget_riferimento_sell = budget_buy_protetto   # i SELL restano a tranche normale anche se il BUY e' ridotto/bloccato
    if e_sovrappesato(dict_cripto_totale.get(symbol_crypto, 0.0) * prezzo_rif, valore_totale_portafoglio, target_weight_pct):
        budget_buy_protetto = 0.0
        motivo_reset += " ⚖️[Asset sovrappesato: no nuovi BUY]"
    if tranche_anti_cash and budget_buy_protetto > 0:
        budget_buy_protetto = max(min_order_eur, min(budget_buy_protetto, saldo_eur_disp * TRANCHE_PCT_CASH))

    prezzo_buy_grid = prezzo_rif * (1.0 - grid_dist_buy)
    prezzo_sell = prezzo_rif * (1.0 + grid_dist_sell)
    if sell_action != "liquidate_all" and not solo_buy and crypto_posseduta_disp > 0:
        prezzo_sell, _sell_pmc = prezzo_sell_target(prezzo_rif, grid_dist_sell, carico_posizioni().get(pair), crypto_posseduta_disp)
        if _sell_pmc:
            motivo_reset += " 🧮[SELL su PMC]"

    quantita_buy = (budget_buy_protetto / prezzo_buy_grid) if budget_buy_protetto > 0 else 0.0
    quantita_token_tranche = (budget_riferimento_sell / prezzo_buy_grid) if budget_riferimento_sell > 0 else 0.0

    buy_eseguito_ok = False
    sell_eseguito_ok = False

    # A. ORDINE BUY (Autorizzato se cassa sufficiente e conviction > 0)
    if autorizza_buy and buy_conviction > 0 and saldo_eur_disp >= min_order_eur and budget_buy_protetto >= min_order_eur:
        try:
            id_buy = f"lbuy_{uuid.uuid4().hex[:8]}"
            client.create_order(
                client_order_id=id_buy, product_id=pair, side="BUY",
                order_configuration={"limit_limit_gtc": {"base_size": f"{quantita_buy:.{dec}f}", "limit_price": formatta_prezzo(pair, prezzo_buy_grid), "post_only": False}}
            )
            buy_eseguito_ok = True
        except Exception as e:
            print(f"⚠️ Errore ordine BUY limite ({pair}): {e}", flush=True)
            registra_ordine_rifiutato(pair, "BUY", e)

    # B. ORDINE SELL
    valore_crypto_disp = crypto_posseduta_disp * prezzo_sell
    if valore_crypto_disp >= min_order_eur:
        molt = 10 ** dec

        if sell_action == "liquidate_all":
            quantita_sell = math.floor(crypto_posseduta_disp * molt) / molt
            motivo_reset += " [AI: Liquidazione Totale]"
        elif sell_action == "scale_out":
            quantita_sell = math.floor((crypto_posseduta_disp * 0.50) * molt) / molt
            motivo_reset += " [AI: Scale-Out 50%]"
        else:
            quantita_sell = min(quantita_token_tranche, crypto_posseduta_disp) if quantita_token_tranche > 0 else crypto_posseduta_disp

        rimanente = crypto_posseduta_disp - quantita_sell
        if (quantita_sell * prezzo_sell < min_order_eur) or (rimanente * prezzo_sell < min_order_eur):
            quantita_sell = math.floor(crypto_posseduta_disp * molt) / molt

        quantita_sell_str = f"{quantita_sell:.{dec}f}"
        if float(quantita_sell_str) * prezzo_sell >= min_order_eur:
            try:
                id_sell = f"lsell_{uuid.uuid4().hex[:8]}"
                client.create_order(
                    client_order_id=id_sell, product_id=pair, side="SELL",
                    order_configuration={"limit_limit_gtc": {"base_size": quantita_sell_str, "limit_price": formatta_prezzo(pair, prezzo_sell), "post_only": False}}
                )
                sell_eseguito_ok = True
                
                if sell_action in ["scale_out", "liquidate_all"]:
                    resetta_sell_action_in_config(pair)
                    CONFIG_ASSETS[pair]["sell_action"] = "tranche"

            except Exception as e:
                print(f"⚠️ Errore ordine SELL limite ({pair}): {e}", flush=True)
                registra_ordine_rifiutato(pair, "SELL", e)

    if buy_eseguito_ok or sell_eseguito_ok:
        registra_ordine_riuscito()
        dettagli_ordini = []
        if buy_eseguito_ok: dettagli_ordini.append(f"🟢 BUY @ {prezzo_buy_grid:.2f} EUR (Conviction: {buy_conviction}x)")
        if sell_eseguito_ok: dettagli_ordini.append(f"🔴 SELL @ {prezzo_sell:.2f} EUR (Action: {sell_action})")

        msg_telegram = f"🔄 *COINBASE: UPDATE GRIGLIA {pair}* {emoji}\n" \
                       f"Evento: _{motivo_reset}_\n" \
                       f"Ordini: {', '.join(dettagli_ordini)}\n" \
                       f"Prezzo Pivot: *{prezzo_rif:.2f} EUR*\n" \
                       f"Pool EUR: *{saldo_eur_totale:.2f} EUR* (Disp: *{saldo_eur_disp:.2f} EUR*)"

        # Telegram: nessuna notifica per ordini limite solo piazzati (non eseguiti). Il diario resta aggiornato.
        print(f"📝 [{pair}] Griglia aggiornata (nessuna notifica Telegram): {', '.join(dettagli_ordini)}", flush=True)
        registra_su_diario_di_bordo(
            pair=pair, prezzo_pivot=prezzo_rif, ema50=ema50, saldo_eur=saldo_eur_totale, 
            crypto_posseduta=crypto_posseduta_disp, motivo=motivo_reset, trend_ok=autorizza_buy,
            rsi=rsi, vol_ratio=volume_ratio, target_buy=prezzo_buy_grid, target_sell=prezzo_sell,
            grid_buy_pct=grid_dist_buy, grid_sell_pct=grid_dist_sell
        )
        return True
    else:
        print(f"ℹ️ [{pair}] Nessun ordine piazzato (Fondi insufficienti o buy congelato).", flush=True)
        return False

def rimuovi_asset_dismesso_da_config(pair_da_rimuovere):
    try:
        if os.path.exists(FILE_CONFIG):
            with open(FILE_CONFIG, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if pair_da_rimuovere in cfg.get("assets", {}):
                del cfg["assets"][pair_da_rimuovere]
                with open(FILE_CONFIG, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=2)
                
                subprocess.run(["git", "config", "user.name", "Trading-Bot-AutoClean"], check=True)
                subprocess.run(["git", "config", "user.email", "bot@local.cleaner"], check=True)
                subprocess.run(["git", "add", FILE_CONFIG], check=True)
                result = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True)
                if result.stdout.strip():
                    subprocess.run(["git", "commit", "-m", f"🧹 [AUTO-CLEAN] Rimosso {pair_da_rimuovere} a saldo zero"], check=True)
                    subprocess.run(["git", "push"], check=True)
                    print(f"✅ [AUTO-CLEAN] {pair_da_rimuovere} rimosso da config.json!", flush=True)
    except Exception as e:
        print(f"⚠️ Errore pulizia config.json: {e}", flush=True)

# ==========================================
# ESECUZIONE CICLO PRINCIPALE
# ==========================================
def esegui_gestione_asset(pair, valore_totale_portafoglio, forza_realign=False):
    cfg = CONFIG_ASSETS[pair]
    symbol_crypto = pair.split("-")[0]
    exit_strategy = cfg.get("exit_strategy", "none")
    is_active = cfg.get("is_active", True)
    min_order_eur = cfg["min_order_eur"]
    sell_action = cfg.get("sell_action", "tranche")
    buy_conviction = cfg.get("buy_conviction", 1.0)

    prezzo_attuale, ema50, atr, returns_24h, vol_24h, rsi, volume_ratio = ottieni_dati_mercato_avanzati(pair)
    if not prezzo_attuale or not ema50: return None, False

    saldo_eur_totale, saldo_eur_disp, dict_cripto_totale, dict_cripto_disp = controlla_saldi_globali()
    crypto_posseduta_disp = dict_cripto_disp.get(symbol_crypto, 0.0)

    if (crypto_posseduta_disp * prezzo_attuale) < 0.50:
        crypto_posseduta_disp = 0.0

    # 1. Market Sell
    if exit_strategy == "market_sell":
        cancella_ordini_pair(pair)
        if (crypto_posseduta_disp * prezzo_attuale) >= min_order_eur:
            try:
                dec = cfg["decimals"]
                molt = 10 ** dec
                qta_raw = math.floor(crypto_posseduta_disp * molt) / molt
                client.create_order(
                    client_order_id=f"msell_{uuid.uuid4().hex[:8]}",
                    product_id=pair, side="SELL",
                    order_configuration={"market_market_ioc": {"base_size": f"{qta_raw:.{dec}f}"}}
                )
                invia_telegram(f"🚨 *COINBASE: MARKET SELL ESEGUITO PER {pair}*\nPosizione liquidata.")
                rimuovi_asset_dismesso_da_config(pair)
            except Exception as e:
                print(f"⚠️ Errore Market Sell ({pair}): {e}", flush=True)
        else:
            rimuovi_asset_dismesso_da_config(pair)
            carica_e_sincronizza_config()
        return prezzo_attuale, False

    # 2. Soft exit o asset disattivato
    if exit_strategy == "soft_exit" or not is_active:
        cancella_ordini_pair(pair, cancella_solo_buy=True)
        return prezzo_attuale, False

    # 3. BANDA DINAMICA ATR: Tolleranza basata sull'escursione media (EMA50 - 2*ATR)
    soglia_protezione_atr = ema50 - (2.0 * atr)
    trend_ok = (prezzo_attuale >= soglia_protezione_atr)
    
    id_buy, id_sell = recupera_ordini_pair(pair)
    ha_crypto_per_sell = (crypto_posseduta_disp * prezzo_attuale) >= min_order_eur
    sovrappesato = e_sovrappesato(dict_cripto_totale.get(symbol_crypto, 0.0) * prezzo_attuale, valore_totale_portafoglio, cfg.get("target_weight_pct", 25.0))

    print(f"-> [DEBUG {pair}] Prezzo: {prezzo_attuale:.2f} | EMA50: {ema50:.2f} | ATR: {atr:.2f} | Floor ATR: {soglia_protezione_atr:.2f} | TrendOK: {trend_ok}", flush=True)

    # 4. RESET FORZATO POST-AUDIT: Spazza e ripiazza sempre se richiesto
    realign_necessario = forza_realign and (ordine_buy_obsoleto(pair, prezzo_attuale) or (id_sell is None and ha_crypto_per_sell))
    if forza_realign and not realign_necessario:
        print(f"⏭️ [REALIGN SKIP {pair}] Ordine BUY ancora valido (recente e vicino a spot): non azzero il pivot.", flush=True)
    if realign_necessario:
        print(f"🔄 [FORCE REALIGN {pair}] Richiesto riallineamento totale ordini dall'Audit...", flush=True)
        piazza_nuova_griglia(pair=pair, prezzo_rif=prezzo_attuale, autorizza_buy=trend_ok, 
                             motivo_reset="Riallineamento Totale Post-Audit", 
                             ema50=ema50, atr=atr, returns_24h=returns_24h, vol_24h=vol_24h, 
                             rsi=rsi, volume_ratio=volume_ratio, 
                             valore_totale_portafoglio=valore_totale_portafoglio)
        return prezzo_attuale, not trend_ok

    # 5. AUTO-CLEANUP: Cancella ordini BUY se la convinzione è zero
    if buy_conviction == 0.0 and id_buy is not None:
        print(f"🧹 [CLEANUP {pair}] buy_conviction è 0.0: cancello ordine BUY pendente {id_buy}", flush=True)
        cancella_ordini_pair(pair, cancella_solo_buy=True)
        id_buy = None

    # 6. CLIMAX TAKE PROFIT SENTINEL
    dist_ema_pct = (prezzo_attuale - ema50) / ema50 if ema50 > 0 else 0.0
    if rsi >= 80.0 and dist_ema_pct >= 0.15 and ha_crypto_per_sell and sell_action == "tranche":
        print(f"🚨 [CLIMAX TAKE-PROFIT {pair}] Rilevato picco parabolico (RSI: {rsi:.1f}, Dist EMA: +{dist_ema_pct*100:.1f}%): forzo SCALE-OUT 50%!", flush=True)
        sell_action = "scale_out"

    # 7. OVERRIDE SCALE-OUT / LIQUIDATE-ALL
    if sell_action in ["scale_out", "liquidate_all"] and ha_crypto_per_sell:
        print(f"⚡ [OVERRIDE {pair}] Richiesta azione speciale '{sell_action}': aggiornamento forzato della griglia...", flush=True)
        piazza_nuova_griglia(pair=pair, prezzo_rif=prezzo_attuale, autorizza_buy=trend_ok, 
                             motivo_reset=f"Esecuzione Speciale AI ({sell_action.upper()})", 
                             ema50=ema50, atr=atr, returns_24h=returns_24h, vol_24h=vol_24h, 
                             rsi=rsi, volume_ratio=volume_ratio, 
                             valore_totale_portafoglio=valore_totale_portafoglio)
        return prezzo_attuale, not trend_ok

    # 8. Inizializzazione griglia
    if id_buy is None and id_sell is None:
        piazza_nuova_griglia(pair=pair, prezzo_rif=prezzo_attuale, autorizza_buy=trend_ok, motivo_reset="Inizializzazione Griglia", 
                             ema50=ema50, atr=atr, returns_24h=returns_24h, vol_24h=vol_24h, rsi=rsi, volume_ratio=volume_ratio,
                             valore_totale_portafoglio=valore_totale_portafoglio)
        return prezzo_attuale, not trend_ok

    # 9. Circuit Breaker su rottura della banda ATR
    if not trend_ok and id_buy is not None:
        piazza_nuova_griglia(pair=pair, prezzo_rif=prezzo_attuale, autorizza_buy=False, motivo_reset="Attivazione Circuit Breaker (Rottura ATR Floor)", 
                             ema50=ema50, atr=atr, returns_24h=returns_24h, vol_24h=vol_24h, rsi=rsi, volume_ratio=volume_ratio,
                             valore_totale_portafoglio=valore_totale_portafoglio)
        return prezzo_attuale, True

    # 9b. BUY esistente ma vecchio (>=36h) o prezzo scappato: si riallinea anche senza flag AI
    if id_buy is not None and trend_ok and not sovrappesato and buy_conviction > 0 and ordine_buy_obsoleto(pair, prezzo_attuale, richiedi_esistente=True, ema50=ema50, atr=atr):
        # ricentro "veloce" (solo grazie alla regola range): tocca SOLO il BUY, il SELL esistente resta
        solo_buy_veloce = (id_sell is not None) and not ordine_buy_obsoleto(pair, prezzo_attuale, richiedi_esistente=True)
        if solo_buy_veloce:
            solo_buy_veloce = sell_resta_valido(pair, prezzo_attuale, rsi, volume_ratio, crypto_posseduta_disp)
        print(f"♻️ [STALE BUY {pair}] BUY vecchio o lontano dal prezzo: riallineo{' (solo BUY, SELL invariato)' if solo_buy_veloce else ''}.", flush=True)
        piazza_nuova_griglia(pair=pair, prezzo_rif=prezzo_attuale, autorizza_buy=trend_ok, motivo_reset="Riallineamento BUY Obsoleto", solo_buy=solo_buy_veloce,
                             ema50=ema50, atr=atr, returns_24h=returns_24h, vol_24h=vol_24h, rsi=rsi, volume_ratio=volume_ratio,
                             valore_totale_portafoglio=valore_totale_portafoglio)
        return prezzo_attuale, not trend_ok

    # 10. Manca BUY (Riallineamento). Solo se il buy e' consentito: evita di rimettere il SELL a ogni run durante il circuit breaker
    if id_buy is None and id_sell is not None:
        if saldo_eur_disp >= min_order_eur and buy_conviction > 0 and trend_ok and not sovrappesato:
            print(f"⚠️ [DEBUG {pair}] Manca BUY. Riallineamento griglia...", flush=True)
            piazza_nuova_griglia(pair=pair, prezzo_rif=prezzo_attuale, autorizza_buy=trend_ok, motivo_reset="Ripristino Ordine BUY", 
                                 ema50=ema50, atr=atr, returns_24h=returns_24h, vol_24h=vol_24h, rsi=rsi, volume_ratio=volume_ratio,
                                 valore_totale_portafoglio=valore_totale_portafoglio)
        return prezzo_attuale, not trend_ok

    # 11. Manca SELL con crypto posseduta
    if id_buy is not None and id_sell is None:
        if ha_crypto_per_sell:
            print(f"⚠️ [DEBUG {pair}] Manca SELL con crypto in carico. Riallineamento...", flush=True)
            piazza_nuova_griglia(pair=pair, prezzo_rif=prezzo_attuale, autorizza_buy=trend_ok, motivo_reset="Riallineamento Ordine SELL", 
                                 ema50=ema50, atr=atr, returns_24h=returns_24h, vol_24h=vol_24h, rsi=rsi, volume_ratio=volume_ratio,
                                 valore_totale_portafoglio=valore_totale_portafoglio)
        return prezzo_attuale, not trend_ok

    return prezzo_attuale, not trend_ok

def main():
    print("🚀 [DEBUG] Avvio Bot Multi-Asset (Banda Dinamica ATR & Realign Support)...", flush=True)
    carica_e_sincronizza_config()

    saldo_eur_totale, saldo_eur_disp, dict_cripto_totale, dict_cripto_disp = controlla_saldi_globali()
    prezzi_attuali = {}
    stati_cb = {}

    valore_crypto_stimato = 0.0
    for pair in list(CONFIG_ASSETS.keys()):
        p, _, _, _, _, _, _ = ottieni_dati_mercato_avanzati(pair)
        if p:
            prezzi_attuali[pair] = p
            sym = pair.split("-")[0]
            valore_crypto_stimato += dict_cripto_totale.get(sym, 0.0) * p

    valore_totale_portafoglio = saldo_eur_totale + valore_crypto_stimato
    print(f"💰 Valore Totale Portafoglio: {valore_totale_portafoglio:.2f} EUR (EUR liberi: {saldo_eur_disp:.2f} EUR)", flush=True)

    realign_eseguito = False
    for pair in list(CONFIG_ASSETS.keys()):
        try:
            prezzo, cb_attivo = esegui_gestione_asset(pair, valore_totale_portafoglio, forza_realign=FORCE_GRID_REALIGN)
            if prezzo: prezzi_attuali[pair] = prezzo
            stati_cb[pair] = cb_attivo
            if FORCE_GRID_REALIGN:
                realign_eseguito = True
        except Exception as e:
            print(f"❌ Errore su {pair}: {e}", flush=True)

    if realign_eseguito:
        resetta_flag_force_realign()
    
    try:
        saldo_eur_totale, _, dict_cripto_totale, _ = controlla_saldi_globali()
        traccia_portafoglio_giornaliero(prezzi_attuali, saldo_eur_totale, dict_cripto_totale, stati_cb)
    except Exception as e:
        print(f"⚠️ Errore tracciamento portafoglio: {e}", flush=True)

    controlla_watchdog_ordini()

    print("✅ Ciclo completato!", flush=True)

if __name__ == "__main__":
    main()



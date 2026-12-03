"""Test offline SELL ancorato al prezzo medio di carico (PMC). Esegui: python -m unittest -v test_sell_pmc"""
import os, unittest
from datetime import datetime, timezone, timedelta
import test_offline_stub as T
from test_offline_stub import bot, reset, balances, sides, px, qty, grid, order

NOW = datetime.now(timezone.utc)
def iso(days_ago=0): return (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")
def fill(side, size, price, days_ago, comm=None, product="ADA-EUR"):
    return {"time": iso(days_ago), "product": product, "side": side, "size": size, "price": price,
            "commission": size * price * 0.0025 if comm is None else comm, "liquidity": "MAKER"}

class TestPMC(unittest.TestCase):
    def test_media_due_acquisti_con_fee(self):
        k = bot.calcola_kpi_fills([fill("BUY", 100, 1.0, 3), fill("BUY", 100, 0.8, 2)])
        q, pmc = k["carico"]["ADA-EUR"]
        self.assertAlmostEqual(q, 200.0)
        self.assertAlmostEqual(pmc, (100 * 1.0 * 1.0025 + 100 * 0.8 * 1.0025) / 200, places=6)
    def test_vendita_parziale_consuma_i_lotti_vecchi(self):
        k = bot.calcola_kpi_fills([fill("BUY", 100, 1.0, 3), fill("BUY", 100, 0.8, 2), fill("SELL", 100, 1.1, 1)])
        q, pmc = k["carico"]["ADA-EUR"]
        self.assertAlmostEqual(q, 100.0); self.assertAlmostEqual(pmc, 0.8 * 1.0025, places=6)
    def test_vendita_di_meta_lotto(self):
        k = bot.calcola_kpi_fills([fill("BUY", 100, 1.0, 3), fill("SELL", 40, 1.1, 1)])
        self.assertAlmostEqual(k["carico"]["ADA-EUR"][0], 60.0)
        self.assertAlmostEqual(k["carico"]["ADA-EUR"][1], 1.0025, places=6)
    def test_data_ultimo_acquisto(self):
        f2 = fill("BUY", 100, 0.8, 2)
        k = bot.calcola_kpi_fills([fill("BUY", 100, 1.0, 3), f2])
        self.assertEqual(k["carico_ultimo_acquisto"]["ADA-EUR"], f2["time"])
    def test_vendita_senza_lotto_non_inventa_carico(self):
        k = bot.calcola_kpi_fills([fill("SELL", 50, 1.0, 1)])
        self.assertNotIn("ADA-EUR", k["carico"])

class TestTarget(unittest.TestCase):
    def tgt(self, spot, dist, carico, qta=100.0): return bot.prezzo_sell_target(spot, dist, carico, qta)
    def test_senza_carico_prezzo_corrente(self):
        p, u = self.tgt(1.0, 0.02, None); self.assertAlmostEqual(p, 1.02); self.assertFalse(u)
    def test_calo_vince_il_pmc(self):
        p, u = self.tgt(0.90, 0.02, (100, 1.0, iso(1))); self.assertAlmostEqual(p, 1.02); self.assertTrue(u)
    def test_rialzo_identico_a_oggi(self):
        p, u = self.tgt(1.2, 0.02, (100, 1.0, iso(1))); self.assertAlmostEqual(p, 1.2 * 1.02); self.assertFalse(u)
    def test_rialzo_parabolic_intatto(self):
        p, u = self.tgt(1.2, 0.038, (100, 1.0, iso(1))); self.assertAlmostEqual(p, 1.2 * 1.038); self.assertFalse(u)
    def test_lotti_insufficienti_ripiega_su_spot(self):
        p, u = self.tgt(0.90, 0.02, (50, 1.0, iso(1))); self.assertAlmostEqual(p, 0.90 * 1.02); self.assertFalse(u)
    def test_copertura_al_90_percento_ok(self):
        p, u = self.tgt(0.90, 0.02, (90, 1.0, iso(1))); self.assertTrue(u)
    def test_decadimento_dopo_7_giorni(self):
        p, u = self.tgt(0.90, 0.02, (100, 1.0, iso(8))); self.assertAlmostEqual(p, 1.01); self.assertTrue(u)
    def test_no_decadimento_prima_di_7_giorni(self):
        p, u = self.tgt(0.90, 0.02, (100, 1.0, iso(6))); self.assertAlmostEqual(p, 1.02)
    def test_decadimento_non_alza_margine_basso(self):
        p, u = self.tgt(0.90, 0.008, (100, 1.0, iso(9))); self.assertAlmostEqual(p, 1.008)
    def test_mai_sotto_costo_fee_incluse(self):
        for spot in (0.5, 0.9, 1.0, 1.3):
            for dist in (0.018, 0.02, 0.028, 0.038):
                for g in (0, 3, 8, 30):
                    p, u = self.tgt(spot, dist, (100, 1.0, iso(g)))
                    if u: self.assertGreater(p * (1 - 0.0025), 1.0 * 1.0049)   # cost + fee vendita, margine >= 0,5% netto
    def test_data_ultimo_acquisto_illeggibile(self):
        p, u = self.tgt(0.90, 0.02, (100, 1.0, "boh")); self.assertAlmostEqual(p, 1.02)

class TestDistanza(unittest.TestCase):
    def test_scaglioni(self):
        self.assertEqual(bot.distanza_sell_dinamica(0.02, 80, 2.5)[1], "P")
        self.assertAlmostEqual(bot.distanza_sell_dinamica(0.02, 80, 2.5)[0], 0.044)
        self.assertEqual(bot.distanza_sell_dinamica(0.02, 70, 1.6), (0.03, "H"))
        self.assertEqual(bot.distanza_sell_dinamica(0.02, 30, 1.0)[1], "F")
        self.assertEqual(bot.distanza_sell_dinamica(0.02, 50, 1.0), (0.02, ""))
        self.assertEqual(bot.distanza_sell_dinamica(0.01, 50, 1.0), (0.018, ""))

class TestGriglia(unittest.TestCase):
    def setUp(self):
        reset(); self._orig = bot.carico_posizioni
    def tearDown(self): bot.carico_posizioni = self._orig
    def carico(self, q=100.0, pmc=1.10, g=1): bot.carico_posizioni = lambda *a, **k: {"ADA-EUR": (q, pmc, iso(g))}
    def test_calo_sell_su_pmc(self):
        self.carico(); balances(crypto=100.0); grid(price=1.0, ema50=1.0)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.10 * 1.02, places=4)
    def test_rialzo_sell_su_spot_come_oggi(self):
        self.carico(pmc=0.90); balances(crypto=100.0); grid(price=1.0, ema50=1.0)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.02, places=4)
    def test_rialzo_parabolic_intatto_nella_griglia(self):
        self.carico(pmc=0.90); balances(crypto=100.0); grid(price=1.0, ema50=1.0, rsi=80.0, volume_ratio=2.5)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.044, places=4)
    def test_rsi_basso_sell_su_pmc_fast_harvesting(self):
        self.carico(); balances(crypto=100.0); grid(price=1.0, ema50=1.0, rsi=30.0)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.10 * 1.018, places=4)
    def test_downtrend_ladder_usa_pmc(self):
        self.carico(); balances(crypto=100.0); grid(price=0.95, ema50=1.0)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.10 * 1.02, places=4)
    def test_high_vol_ml_usa_pmc(self):
        from unittest import mock
        self.carico(); balances(crypto=100.0)
        bot.MODELLO_ML = mock.Mock(); bot.MODELLO_ML.predict.return_value = [1]
        grid(price=0.95, ema50=1.0)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.10 * 1.02, places=4)
    def test_liquidate_all_non_vincolato_al_pmc(self):
        self.carico(); bot.CONFIG_ASSETS["ADA-EUR"]["sell_action"] = "liquidate_all"
        balances(crypto=100.0); grid(price=1.0, ema50=1.0)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.02, places=4)
    def test_scale_out_usa_pmc_se_in_calo(self):
        self.carico(); bot.CONFIG_ASSETS["ADA-EUR"]["sell_action"] = "scale_out"
        balances(crypto=100.0); grid(price=1.0, ema50=1.0)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.10 * 1.02, places=4)
        self.assertAlmostEqual(qty(sides("SELL")[0]), 50.0, places=1)
    def test_senza_lotti_prezzo_corrente(self):
        bot.carico_posizioni = lambda *a, **k: {}
        balances(crypto=100.0); grid(price=1.0, ema50=1.0)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.02, places=4)
    def test_lotti_insufficienti_prezzo_corrente(self):
        self.carico(q=30.0); balances(crypto=100.0); grid(price=1.0, ema50=1.0)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.02, places=4)
    def test_decadimento_a_7_giorni_nella_griglia(self):
        self.carico(g=9); balances(crypto=100.0); grid(price=1.0, ema50=1.0)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.10 * 1.01, places=4)
    def test_quantita_tranche_invariata(self):
        bot.carico_posizioni = lambda *a, **k: {}
        balances(crypto=100.0); grid(price=1.0, ema50=1.0); q0 = qty(sides("SELL")[0])
        bot.client.orders_created.clear(); self.carico(); grid(price=1.0, ema50=1.0)
        self.assertAlmostEqual(qty(sides("SELL")[0]), q0, places=1)
    def test_senza_crypto_nessun_sell(self):
        self.carico(); balances(crypto=0.0); grid(price=1.0, ema50=1.0)
        self.assertEqual(len(sides("SELL")), 0)
    def test_tick_arrotondato(self):
        self.carico(pmc=1.1234567); balances(crypto=100.0); grid(price=1.0, ema50=1.0)
        s = bot.formatta_prezzo("ADA-EUR", 1.1234567 * 1.02)
        self.assertEqual(sides("SELL")[0]["order_configuration"]["limit_limit_gtc"]["limit_price"], s)

class TestRicentro9b(unittest.TestCase):
    def setUp(self):
        reset()
        if os.path.exists("diario_di_bordo.csv"): os.remove("diario_di_bordo.csv")
        self._orig = bot.carico_posizioni
        self.cancelled = []
        bot.cancella_ordini_pair = T._ORIG["cancella_ordini_pair"]
        bot.client.cancel_orders = lambda order_ids: self.cancelled.extend(order_ids)
    def tearDown(self): bot.carico_posizioni = self._orig
    def run9b(self, sell_px, pmc=1.10, price=1.0, rsi=50.0, buy_h=13, conosciuto=True):
        def o(side, p, h, i):
            d = order(side, p, h, ); d["order_id"] = i; return d
        bot.client.open_orders = [o("BUY", 0.972, buy_h, "BUYID"), o("SELL", sell_px, 13, "SELLID")]
        bot.carico_posizioni = (lambda *a, **k: {"ADA-EUR": (100.0, pmc, iso(1))}) if conosciuto else (lambda *a, **k: {})
        bot.ottieni_dati_mercato_avanzati = lambda p: (price, 1.0, 0.02, 0, 0.01, rsi, 1.0)
        balances(eur_tot=400, eur_disp=400, crypto=100.0)
        bot.recupera_ordini_pair = lambda p: ("BUYID", "SELLID")
        bot.esegui_gestione_asset("ADA-EUR", 1000.0)
    def test_sell_sotto_il_target_pmc_viene_riallineato(self):
        self.run9b(1.05)       # target = 1.10*1.02 = 1.122
        self.assertEqual(sorted(self.cancelled), ["BUYID", "SELLID"])
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.122, places=3)
    def test_sell_gia_sul_target_resta(self):
        self.run9b(1.1215)
        self.assertEqual(self.cancelled, ["BUYID"]); self.assertEqual(len(sides("SELL")), 0)
    def test_sell_sopra_il_target_dopo_media_al_ribasso_viene_abbassato(self):
        self.run9b(1.30, pmc=1.05)   # target PMC 1.071, SELL a 1.30 e lontano: viene abbassato
        self.assertEqual(sorted(self.cancelled), ["BUYID", "SELLID"])
    def test_rialzo_sell_resta_come_pr8(self):
        self.run9b(1.05, pmc=0.80)
        self.assertEqual(self.cancelled, ["BUYID"]); self.assertEqual(len(sides("SELL")), 0)
    def test_lotti_ignoti_come_pr8(self):
        self.run9b(1.05, conosciuto=False)
        self.assertEqual(self.cancelled, ["BUYID"]); self.assertEqual(len(sides("SELL")), 0)
    def test_errore_api_sell_non_tocca(self):
        orig = bot.dettagli_sell_aperto; bot.dettagli_sell_aperto = lambda p: "ERR"
        try: self.run9b(1.05)
        finally: bot.dettagli_sell_aperto = orig
        self.assertEqual(self.cancelled, ["BUYID"])
    def test_percorso_36h_reset_completo_su_pmc(self):
        self.run9b(1.05, buy_h=40)
        self.assertEqual(sorted(self.cancelled), ["BUYID", "SELLID"])
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.122, places=3)
    def test_force_realign_su_pmc(self):
        def o(side, p, h, i):
            d = order(side, p, h); d["order_id"] = i; return d
        bot.client.open_orders = [o("BUY", 0.972, 40, "BUYID"), o("SELL", 1.05, 13, "SELLID")]
        bot.carico_posizioni = lambda *a, **k: {"ADA-EUR": (100.0, 1.10, iso(1))}
        bot.ottieni_dati_mercato_avanzati = lambda p: (1.0, 1.0, 0.02, 0, 0.01, 50.0, 1.0)
        balances(eur_tot=400, eur_disp=400, crypto=100.0)
        bot.recupera_ordini_pair = lambda p: ("BUYID", "SELLID")
        bot.esegui_gestione_asset("ADA-EUR", 1000.0, forza_realign=True)
        self.assertAlmostEqual(px(sides("SELL")[0]), 1.122, places=3)

class TestCaricoPosizioni(unittest.TestCase):
    def setUp(self):
        reset(); bot._CARICO_CACHE.update({"t": 0.0, "v": None}); self._o = bot.recupera_fills
    def tearDown(self): bot.recupera_fills = self._o; bot._CARICO_CACHE.update({"t": 0.0, "v": None})
    def test_fills_vuoti_o_errore_ripiega(self):
        bot.recupera_fills = lambda d: []
        self.assertEqual(bot.carico_posizioni(), {})
        def boom(d): raise RuntimeError("api")
        bot.recupera_fills = boom
        self.assertEqual(bot.carico_posizioni(), {})
    def test_calcolo_e_cache(self):
        n = []
        def rf(d): n.append(1); return [fill("BUY", 100, 1.0, 3)]
        bot.recupera_fills = rf
        v = bot.carico_posizioni(); self.assertAlmostEqual(v["ADA-EUR"][1], 1.0025, places=6)
        bot.carico_posizioni(); self.assertEqual(len(n), 1)

if __name__ == "__main__":
    unittest.main()

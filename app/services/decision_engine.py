from __future__ import annotations

from datetime import datetime, timedelta
import hashlib

from app.config import settings
from app.models import Decision, SimulatedTrade
from app.services.risk_management import RiskManager
from app.services.runtime_state import RuntimeStateService
from app.services.symbol_learning import get_symbol_threshold_adjustment


class DecisionEngine:
    # Class-level cache shared across instances (refreshed every 10 min)
    _quality_cache: dict | None = None
    _quality_cache_at: datetime | None = None

    def __init__(self) -> None:
        self.runtime_state = RuntimeStateService()
        self.risk_manager = RiskManager()
        self._risk_snapshot: dict | None = None

    @classmethod
    def _refresh_quality_cache(cls) -> dict:
        """Refresh blacklists from DB. Cached 10 min.

        Returns dict with:
          - bad_symbols: set of symbols with WR<25% AND >=8 closed trades
          - bad_signals: set of signal names with WR<25% AND >=10 fires
          - bad_hours_utc: hardcoded set based on historical analysis
        """
        now = datetime.utcnow()
        if (
            cls._quality_cache is not None
            and cls._quality_cache_at is not None
            and (now - cls._quality_cache_at).total_seconds() < 600
        ):
            return cls._quality_cache

        bad_symbols: set[str] = set()
        bad_signals: set[str] = set()
        try:
            from app.models import SignalPerformance
            from app.services.learning import paper_outcomes
            # Per-symbol stats from evaluated paper trades only.
            sym_stats: dict[str, list[int]] = {}
            for row in paper_outcomes().exclude(symbol__isnull=True).only("symbol", "was_profitable"):
                if not row.symbol:
                    continue
                s = sym_stats.setdefault(row.symbol, [0, 0])
                s[0] += 1
                if row.was_profitable:
                    s[1] += 1
            for sym, (total, wins) in sym_stats.items():
                if total >= 8 and (wins / total) < 0.25:
                    bad_symbols.add(sym)
            # Per-signal stats
            for sp in SignalPerformance.objects.all().only("signal_name", "total_fired", "wins"):
                if sp.total_fired >= 10 and (sp.wins / sp.total_fired) < 0.25:
                    bad_signals.add(sp.signal_name)
        except Exception:
            pass

        cls._quality_cache = {
            "bad_symbols": bad_symbols,
            "bad_signals": bad_signals,
            "bad_hours_utc": {4, 8, 9, 11, 15},  # historycznie ujemne (analiza 188 trans.)
        }
        cls._quality_cache_at = now
        return cls._quality_cache

    def _is_symbol_blacklisted(self, symbol: str) -> bool:
        return symbol in self._refresh_quality_cache()["bad_symbols"]

    def _count_low_quality_signals(self, signals: list[str]) -> int:
        bad = self._refresh_quality_cache()["bad_signals"]
        return sum(1 for s in signals if s in bad)

    def _is_bad_hour(self) -> int:
        return datetime.utcnow().hour in self._refresh_quality_cache()["bad_hours_utc"]

    def evaluate(self, symbol: str, feature_row: dict[str, float | str], backtest_rankings: dict | None = None) -> Decision:
        profile = self.runtime_state.get_active_profile()
        # Risk assessment (cached per cycle via runtime state would be ideal; here re-eval per symbol is cheap)
        risk = self.risk_manager.assess()
        self._risk_snapshot = risk
        reasons: list[str] = []
        decision_value = "HOLD"
        confidence = 0.45
        # Learning mode: always use profile thresholds so agent adapts from experience
        learning_mode = settings.learning_mode
        # Exploration trades: only in PAPER mode (too risky for real money)
        exploration_mode = settings.trading_mode == "PAPER" and settings.learning_mode

        # ── Extract all indicators ──
        close = float(feature_row["close"])
        rsi = float(feature_row["rsi"])
        macd = float(feature_row["macd"])
        macd_signal = float(feature_row["macd_signal"])
        macd_hist = float(feature_row["macd_hist"])
        ema20 = float(feature_row["ema20"])
        ema50 = float(feature_row["ema50"])
        trend = str(feature_row["trend"])
        volume_change = float(feature_row["volume_change"])
        up_probability = float(feature_row.get("up_probability", 50.0))
        bottom_probability = float(feature_row.get("bottom_probability", 50.0))
        top_probability = float(feature_row.get("top_probability", 50.0))
        bb_upper = float(feature_row.get("bb_upper", close))
        bb_lower = float(feature_row.get("bb_lower", close))
        sma20 = float(feature_row.get("sma20", close))
        vwap = float(feature_row.get("vwap", close))
        bb_width = float(feature_row.get("bb_width", 0.0))
        prev_close = float(feature_row.get("prev_close", close))
        prev_rsi = float(feature_row.get("prev_rsi", rsi))
        prev_macd_hist = float(feature_row.get("prev_macd_hist", macd_hist))
        prev_macd = float(feature_row.get("prev_macd", macd))
        prev_macd_signal = float(feature_row.get("prev_macd_signal", macd_signal))

        # ── BUY SIGNAL SCORING (tiered, no double-counting) ──
        # Tier 1: TREND (max +4) — EMA alignment, golden cross
        # Tier 2: MOMENTUM (max +5) — MACD crossover, histogram flip
        # Tier 3: MEAN-REVERSION (max +5) — RSI extremes, Bollinger, SMA divergence
        # Tier 4: CONFIRMATION (max +4) — volume, VWAP, probability engine
        # Tier 5: WHALE/ANOMALY (max +5) — whale signals, OBV divergence
        # Penalties reduce score but don't count toward confluence
        buy_score = 0
        buy_signals: list[str] = []

        # ═══ TIER 1: TREND (EMA structure) ═══
        tier1_score = 0
        if trend == "UP":
            tier1_score += 2
            buy_signals.append("Trend wzrostowy EMA20 > EMA50")
        elif close > ema20 and ema20 > ema50 * 0.998:
            tier1_score += 1
            buy_signals.append("EMA zbiegaja sie w gore")
        # Golden Cross (fresh UP crossover)
        if trend == "UP" and ema20 > ema50 and (ema20 - ema50) / ema50 < 0.005:
            tier1_score += 2
            buy_signals.append("Golden Cross: EMA20 wlasnie przecielo EMA50 w gore")
        buy_score += min(tier1_score, 4)  # cap tier

        # ═══ TIER 2: MOMENTUM (MACD) ═══
        tier2_score = 0
        if macd > macd_signal and prev_macd <= prev_macd_signal:
            tier2_score += 3
            buy_signals.append("MACD przeciecie bycze (swiezy sygnal)")
        elif macd > macd_signal:
            tier2_score += 1
            buy_signals.append("MACD powyzej linii sygnalu")
        if macd_hist > 0 and prev_macd_hist <= 0:
            tier2_score += 2
            buy_signals.append("Histogram MACD przeszedl na plus")
        elif macd_hist > prev_macd_hist and macd_hist > 0:
            tier2_score += 1
            buy_signals.append("Histogram MACD rosnie")
        buy_score += min(tier2_score, 5)  # cap tier

        # ═══ TIER 3: MEAN-REVERSION (RSI + Bollinger + SMA) ═══
        tier3_score = 0
        if rsi < 30:
            tier3_score += 3
            buy_signals.append(f"RSI mocno wyprzedany ({rsi:.0f})")
        elif rsi < 40:
            tier3_score += 1
            buy_signals.append(f"RSI w strefie wyprzedania ({rsi:.0f})")

        if bb_lower > 0:
            bb_position = (close - bb_lower) / (bb_upper - bb_lower) if bb_upper != bb_lower else 0.5
            if bb_position <= 0.05:
                tier3_score += 2
                buy_signals.append("Cena na dolnej wstedze Bollingera (silne wyprzedanie)")
            elif bb_position <= 0.20:
                tier3_score += 1
                buy_signals.append("Cena blisko dolnej wstegi Bollingera")

        if bb_width < 2.0 and bb_width > 0:
            tier3_score += 1
            buy_signals.append(f"Bollinger Squeeze: niska zmiennosc ({bb_width:.1f}%) - mozliwy breakout")

        # RSI Bullish Divergence
        prev2_close = float(feature_row.get("prev2_close", prev_close))
        prev2_rsi = float(feature_row.get("prev2_rsi", prev_rsi))
        if close < prev2_close and rsi > prev2_rsi and rsi < 45:
            tier3_score += 2
            buy_signals.append("Dywergencja bycza RSI (cena spada ale momentum rosnie)")

        if sma20 > 0:
            price_vs_sma = (close - sma20) / sma20 * 100
            if price_vs_sma < -3.0:
                tier3_score += 2
                buy_signals.append(f"Odchylenie od SMA20: {price_vs_sma:.1f}% (mean reversion)")

        buy_score += min(tier3_score, 5)  # cap tier

        # ═══ TIER 4: CONFIRMATION (volume + VWAP + probability engine) ═══
        # Probability engine already incorporates RSI/MACD/trend internally,
        # so we use it as ONE consolidated signal here (not re-scoring same indicators)
        tier4_score = 0
        if volume_change > 0.15:
            tier4_score += 1
            buy_signals.append(f"Potwierdzenie wolumenem (+{volume_change*100:.0f}%)")

        if close > vwap and vwap > 0:
            tier4_score += 1
            buy_signals.append("Cena powyzej VWAP (wsparcie instytucjonalne)")

        # Probability engine — only use its STRONGEST signal (avoid stacking)
        if up_probability >= 62 and bottom_probability >= 58:
            tier4_score += 2
            buy_signals.append(f"Silny sygnal prawdopodobienstwa: wzrost {up_probability:.0f}% + dno {bottom_probability:.0f}%")
        elif up_probability >= 60:
            tier4_score += 1
            buy_signals.append(f"Wysoka szansa wzrostu ({up_probability:.0f}%)")
        elif bottom_probability >= 62:
            tier4_score += 1
            buy_signals.append(f"Sygnal dna ({bottom_probability:.0f}%)")

        buy_score += min(tier4_score, 4)  # cap tier

        # ═══ TIER 5: WHALE / ANOMALY SIGNALS ═══
        whale_score = float(feature_row.get("whale_score", 0))
        whale_signal = str(feature_row.get("whale_signal", "NONE"))
        vol_zscore = float(feature_row.get("vol_zscore", 0))
        vol_ratio_val = float(feature_row.get("vol_ratio", 1))
        obv_divergence = str(feature_row.get("obv_divergence", "NONE"))

        if whale_signal == "WHALE_BUY" and whale_score >= 5.0:
            buy_score += 3
            buy_signals.append(f"🐋 Wieloryb kupuje! Score={whale_score:.1f}, wolumen {vol_ratio_val:.1f}x sredniej")
        elif whale_signal == "WHALE_ACCUMULATE" and whale_score >= 4.0:
            buy_score += 2
            buy_signals.append(f"🐋 Akumulacja wieloryba: duzy wolumen bez ruchu ceny (score={whale_score:.1f})")
        elif whale_signal == "SPIKE_UP":
            buy_score += 2
            buy_signals.append(f"Nagly wzrost +{float(feature_row.get('price_change_pct', 0)):.1f}% przy wolumenie {vol_zscore:.1f}σ")
        elif whale_signal == "HIGH_VOLUME":
            buy_score += 1
            buy_signals.append(f"Wysoki wolumen: {vol_ratio_val:.1f}x sredniej")

        if whale_signal == "WHALE_SELL" and whale_score >= 5.0:
            buy_score -= 3
            buy_signals.append(f"🐋 UWAGA: Wieloryb sprzedaje! Score={whale_score:.1f} (kara -3)")
        elif whale_signal == "SPIKE_DOWN":
            buy_score -= 2
            buy_signals.append(f"UWAGA: Nagly spadek {float(feature_row.get('price_change_pct', 0)):.1f}% (kara -2)")

        if obv_divergence == "BULLISH_DIV":
            buy_score += 2
            buy_signals.append("OBV dywergencja bycza: smart money akumuluje mimo spadku ceny")
        elif obv_divergence == "BEARISH_DIV":
            buy_score -= 2
            buy_signals.append("UWAGA: OBV dywergencja niedzwiedzia: smart money dystrybuuje (kara -2)")

        # ── PENALTY: Don't buy in strong downtrend without reversal signals ──
        if trend == "DOWN":
            buy_score -= 2
            buy_signals.append("UWAGA: Trend spadkowy (kara -2)")
            if rsi > 40 and macd < macd_signal:
                buy_score -= 2
                buy_signals.append("Lapanie noza: trend DOWN + brak potwierdzenia momentum")

        # ── Knowledge playbooks ──
        knowledge_score, knowledge_reasons = self._apply_knowledge_playbooks(feature_row)
        buy_score += knowledge_score
        buy_signals.extend(knowledge_reasons)

        # ── Backtest ranking penalty ──
        if backtest_rankings and backtest_rankings.get("rankings"):
            _bt_neg_count = 0
            _bt_total = 0
            for strat in backtest_rankings["rankings"]:
                for sym_row in strat.get("top_symbols", []):
                    if sym_row.get("symbol") == symbol:
                        _bt_total += 1
                        if sym_row["roi"] < -5:
                            _bt_neg_count += 1
            if _bt_total > 0 and _bt_neg_count == _bt_total:
                buy_score -= 2
                buy_signals.append(f"UWAGA: Backtest ujemny ROI we wszystkich strategiach (kara -2)")

        # ── Check for open trade (SELL logic) ──
        open_trade = SimulatedTrade.objects.filter(symbol=symbol, status="OPEN").order_by('-opened_at').first()

        if open_trade is not None:
            sell_reasons: list[str] = []
            current_value = open_trade.quantity * close * (1 - settings.slippage)
            profit_pct = (current_value - (open_trade.buy_value + open_trade.buy_fee)) / (open_trade.buy_value + open_trade.buy_fee)
            hold_hours = (datetime.utcnow() - open_trade.opened_at).total_seconds() / 3600

            profit_target = float(profile["profit_target"]) if learning_mode else 0.04
            stop_loss = float(profile["stop_loss"]) if learning_mode else 0.03

            # ── SELL SIGNALS ──
            sell_score = 0

            # 1. Take Profit
            if profit_pct >= profit_target:
                sell_score += 3
                sell_reasons.append(f"Take profit {profit_pct*100:.1f}% >= {profit_target*100:.0f}%")

            # 2. Stop Loss
            if profit_pct <= -stop_loss:
                sell_score += 4
                sell_reasons.append(f"Stop loss {profit_pct*100:.1f}% <= -{stop_loss*100:.0f}%")

            # 3. RSI Overbought
            if rsi > 70:
                sell_score += 3
                sell_reasons.append(f"RSI wykupiony ({rsi:.0f})")
            elif rsi > 65:
                sell_score += 1
                sell_reasons.append(f"RSI blisko strefy wykupienia ({rsi:.0f})")

            # 4. MACD Bearish Crossover
            if macd < macd_signal and prev_macd >= prev_macd_signal:
                sell_score += 3
                sell_reasons.append("MACD przeciecie niedzwiedzie (swiezy sygnal sprzedazy)")
            elif macd < macd_signal:
                sell_score += 1
                sell_reasons.append("MACD ponizej linii sygnalu")

            # 5. Bollinger upper band (overbought)
            if bb_upper > 0 and bb_lower > 0:
                bb_pos = (close - bb_lower) / (bb_upper - bb_lower) if bb_upper != bb_lower else 0.5
                if bb_pos >= 0.95:
                    sell_score += 2
                    sell_reasons.append("Cena na gornej wstedze Bollingera (wykupienie)")

            # 6. Price below VWAP (institutional selling)
            if close < vwap and vwap > 0 and profit_pct > 0:
                sell_score += 1
                sell_reasons.append("Cena ponizej VWAP (presja sprzedazy)")

            # 7. Bearish RSI divergence
            if close > prev2_close and rsi < prev2_rsi and rsi > 55:
                sell_score += 2
                sell_reasons.append("Dywergencja niedzwiedzia RSI")

            # 8. Top probability
            if top_probability >= 65:
                sell_score += 2
                sell_reasons.append(f"Szansa lokalnego szczytu ({top_probability:.0f}%)")

            # 9. Momentum loss
            if up_probability <= 40:
                sell_score += 2
                sell_reasons.append(f"Utrata momentum ({up_probability:.0f}% szansy na wzrost)")

            # 10. Trailing stop: if was profitable but now losing momentum
            if profit_pct > profit_target * 0.5 and macd_hist < 0 and macd_hist < prev_macd_hist:
                sell_score += 2
                sell_reasons.append("Trailing: zysk maleje, momentum slabnie")

            # 10b. Hard trailing stop — jeśli był zysk >2% a teraz spadł <1%, zamknij (chron zysk)
            # Aproksymacja peak: jeśli hold > 2h i obecny zysk jest w [0%, 1%] ale w sesji był >2% (szacowane przez bb_upper vs close)
            _entry_cost = open_trade.buy_value + open_trade.buy_fee
            _max_price_seen = open_trade.buy_price * (1 + max(profit_target * 0.7, 0.02))
            if close >= _max_price_seen * 0.99 and hold_hours > 1:
                # Już dotknął okolic target — ustaw trailing 1.5% poniżej obecnej ceny
                pass  # placeholder, decyzja sprzedaży powyżej
            # Drastyczny trailing: jesli byl w zielonym >+1.5% i teraz spadl o >1% od peak
            # (uzywamy close vs bb_upper jako proxy dla recent high gdy nie ma pola peak_price)
            if profit_pct > 0.005 and bb_upper > close * 1.015 and macd_hist < 0:
                sell_score += 2
                sell_reasons.append(f"Trailing stop: zysk {profit_pct*100:.1f}% spada od szczytu")

            # 11. Time-based rotation (learning mode)
            if learning_mode and hold_hours >= float(profile["max_hold_hours"]):
                sell_score += 3
                sell_reasons.append(f"Rotacja po {hold_hours:.0f}h")

            # 12. WHALE SELL SIGNALS
            if whale_signal == "WHALE_SELL" and whale_score >= 5.0:
                sell_score += 3
                sell_reasons.append(f"🐋 Wieloryb sprzedaje! Score={whale_score:.1f} - zagrozenie spadkiem")
            elif whale_signal == "SPIKE_DOWN":
                sell_score += 2
                sell_reasons.append(f"Nagly spadek {float(feature_row.get('price_change_pct', 0)):.1f}% przy duzym wolumenie")
            if obv_divergence == "BEARISH_DIV":
                sell_score += 2
                sell_reasons.append("OBV dywergencja: smart money wychodzi z pozycji")
            # Whale buy while holding = hold longer (negative sell pressure)
            if whale_signal == "WHALE_BUY" and whale_score >= 5.0:
                sell_score -= 2
                sell_reasons.append(f"🐋 Wieloryb kupuje - trzymaj pozycje (bonus -2 do sell)")

            # Decision: require confluence for sell too
            if sell_score >= 3:
                decision_value = "SELL"
                confidence = min(0.95, 0.50 + sell_score * 0.06 + max(top_probability - 50, 0) / 100)
                reasons = sell_reasons
            else:
                # ── PARTIAL TAKE-PROFIT ──
                # Jezeli zysk >= +1.5% i pozycja nie byla jeszcze czesciowo zamknieta,
                # sprzedaj 50% (zabezpiecz zysk), reszta zostaje z trailing stop.
                _partial_threshold = 0.015
                _already_partial = False
                if open_trade.decision_id:
                    _already_partial = SimulatedTrade.objects.filter(
                        decision_id=open_trade.decision_id,
                        status="CLOSED",
                    ).exists()
                if (
                    profit_pct >= _partial_threshold
                    and not _already_partial
                    and hold_hours >= 0.2
                ):
                    decision_value = "PARTIAL_SELL"
                    confidence = 0.75
                    reasons = [
                        f"Partial TP: zysk {profit_pct*100:.2f}% - sprzedaj 50% zabezpieczajac zysk, reszta z trailing stop",
                    ]
                else:
                    reasons = ["Trzymaj pozycje: brak sygnalu sprzedazy"]
        else:
            # ── BUY DECISION: require multi-tier confluence ──
            # Tightened thresholds to reduce overtrading: base 7 (was 6), min 3 tiers (was 2)
            buy_threshold = max(int(profile["buy_score_threshold"]) if learning_mode else 6, 7)

            # ── HTF (4h) confluence: kara za kupowanie wbrew wyzszemu trendowi ──
            htf_trend = str(feature_row.get("htf_trend", "SIDEWAYS"))
            htf_macd_hist = float(feature_row.get("htf_macd_hist", 0.0))
            htf_rsi = float(feature_row.get("htf_rsi", 50.0))
            if htf_trend == "DOWN":
                buy_score -= 3
                buy_signals.append(f"UWAGA HTF: 4h trend DOWN (kara -3)")
            elif htf_trend == "UP" and htf_macd_hist > 0:
                buy_score += 2
                buy_signals.append("HTF 4h: trend UP + dodatni MACD hist (bonus +2)")
            elif htf_trend == "UP":
                buy_score += 1
                buy_signals.append("HTF 4h: trend UP (bonus +1)")
            if htf_rsi >= 75:
                buy_score -= 1
                buy_signals.append(f"UWAGA HTF: RSI 4h wykupiony ({htf_rsi:.0f}) (kara -1)")

            # ── Per-symbol learning adjustment ──
            sym_delta, sym_reason = get_symbol_threshold_adjustment(symbol)
            if sym_delta != 0:
                buy_threshold += sym_delta
                if sym_reason:
                    buy_signals.append(sym_reason)

            # ── QUALITY FILTERS: blacklist + hour + signal-quality ──
            # (na podstawie analizy 188 zamknietych trans.: WR=23%, profit_factor=0.22)
            if self._is_symbol_blacklisted(symbol):
                buy_threshold += 2
                buy_signals.append(f"UWAGA: {symbol} z ujemna historia (WR<25%, +2 do progu)")
            if self._is_bad_hour():
                buy_threshold += 1
                _h = datetime.utcnow().hour
                buy_signals.append(f"UWAGA: zla godzina UTC {_h:02d} (historycznie ujemna, +1 do progu)")
            _low_q = self._count_low_quality_signals(buy_signals)
            if _low_q > 0:
                buy_score -= _low_q
                buy_signals.append(f"UWAGA: {_low_q} sygnalow z WR<25% (kara -{_low_q})")

            # Require minimum 4 different confirming (non-penalty) signals
            positive_signals = [s for s in buy_signals if "kara" not in s.lower() and "uwaga" not in s.lower()]
            # Count how many tiers contributed (min 3 tiers must fire for strong confluence)
            _active_tiers = sum(1 for t in [tier1_score, tier2_score, tier3_score, tier4_score] if t > 0)

            # ── RISK MANAGEMENT GATE ──
            if not risk.get("allow_new_buys", True):
                decision_value = "HOLD"
                confidence = 0.5
                reasons = [f"RISK-OFF ({risk.get('level')})"] + (risk.get("reasons") or [])
            elif buy_score >= buy_threshold and len(positive_signals) >= 4 and _active_tiers >= 3:
                decision_value = "BUY"
                # Confidence: base 35% + score contribution + tier diversity bonus + probability bonus
                _tier_bonus = (_active_tiers - 2) * 0.04  # 0.04 per extra tier beyond minimum 2
                confidence = min(0.92, 0.35 + buy_score * 0.035 + _tier_bonus + max(up_probability - 50, 0) / 120)
                # Reduce confidence when risk-cautious
                if risk.get("level") == "CAUTIOUS":
                    confidence = max(0.5, confidence - 0.1)
                reasons = buy_signals
                if risk.get("reasons"):
                    reasons = list(reasons) + [f"RISK: {r}" for r in risk["reasons"]]
            elif exploration_mode:
                experiment = self._learning_experiment(symbol, feature_row, buy_score, profile)
                if experiment is not None:
                    decision_value = "BUY"
                    confidence = experiment["confidence"]
                    reasons = [experiment["reason"]]
                else:
                    reasons = buy_signals or ["Brak wystarczajacej konfluencji sygnalow"]
            else:
                reasons = buy_signals or ["Brak wystarczajacej konfluencji sygnalow"]

        # ── Daily trade limit ──
        if decision_value == "BUY" and self._daily_trade_count() >= int(profile["max_trades_per_day"]):
            decision_value = "HOLD"
            confidence = 0.52
            reasons = [f"Osiagnieto limit {int(profile['max_trades_per_day'])} transakcji dziennie"]

        decision = Decision(
            symbol=symbol,
            timestamp=datetime.utcnow(),
            decision=decision_value,
            confidence=round(confidence, 3),
            reason="; ".join(reasons),
            score=buy_score if open_trade is None else 0,
        )
        decision.save()

        # Store entry snapshot on BUY decisions for learning feedback
        if decision_value == "BUY":
            from app.services.learning import LearningService
            # Fix signals=0 w LEARN logach: jesli BUY przez exploration ma pusty buy_signals,
            # zapisz syntetyczny marker zeby pozniej mozna bylo odroznic explorację od konfluencji.
            snapshot_signals = list(buy_signals) if buy_signals else []
            if not snapshot_signals:
                snapshot_signals = [f"EXPLORATION BUY (score={buy_score}, conf={confidence:.2f})"]
            LearningService.store_entry_snapshot(decision, feature_row, snapshot_signals)

        return decision

    def _daily_trade_count(self) -> int:
        start_of_day = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        end_of_day = start_of_day + timedelta(days=1)
        paper_count = SimulatedTrade.objects.filter(
            opened_at__gte=start_of_day,
            opened_at__lt=end_of_day,
        ).count()
        # Also count LIVE buy orders to prevent over-trading
        try:
            from app.models import LiveOrderLog
            live_count = LiveOrderLog.objects.filter(
                created_at__gte=start_of_day,
                created_at__lt=end_of_day,
                action="BUY",
            ).count()
        except Exception:
            live_count = 0
        return int(paper_count) + int(live_count)

    def _learning_experiment(self, symbol: str, feature_row: dict[str, float | str], score: int, profile: dict[str, object]) -> dict[str, float | str] | None:
        up_probability = float(feature_row.get("up_probability", 50.0))
        bottom_probability = float(feature_row.get("bottom_probability", 50.0))
        rsi = float(feature_row["rsi"])
        macd = float(feature_row["macd"])
        macd_signal = float(feature_row["macd_signal"])
        volume_change = float(feature_row["volume_change"])
        trend = str(feature_row["trend"])

        signal_points = 0
        if rsi <= 42:
            signal_points += 1
        if macd >= macd_signal:
            signal_points += 1
        if bottom_probability >= 48:
            signal_points += 1
        if up_probability >= 51:
            signal_points += 1
        if volume_change >= -0.08:
            signal_points += 1

        if trend == "DOWN" and signal_points < 4:
            return None
        if signal_points < 3 and score < int(profile["buy_score_threshold"]) - 1:
            return None

        cycle_bucket = datetime.utcnow().strftime("%Y%m%d%H")
        sample = hashlib.sha256(f"{symbol}:{cycle_bucket}:{score}".encode("utf-8")).hexdigest()
        gate = int(sample[:8], 16) / 0xFFFFFFFF
        if gate > float(profile["exploration_rate"]):
            return None

        confidence = min(0.72, 0.43 + signal_points * 0.04 + max(up_probability - 50, 0) / 150)
        return {
            "confidence": round(confidence, 3),
            "reason": "Eksperymentalne wejscie paper trading do nauki na bledach i slabszych setupach",
        }

    def _apply_knowledge_playbooks(self, feature_row: dict[str, float | str]) -> tuple[int, list[str]]:
        score = 0
        reasons: list[str] = []
        rsi = float(feature_row["rsi"])
        macd = float(feature_row["macd"])
        macd_signal = float(feature_row["macd_signal"])
        volume_change = float(feature_row["volume_change"])
        trend = str(feature_row["trend"])
        up_probability = float(feature_row.get("up_probability", 50.0))
        bottom_probability = float(feature_row.get("bottom_probability", 50.0))

        if trend == "UP" and macd >= macd_signal and volume_change >= -0.03:
            score += 1
            reasons.append("Playbook trend continuation: trend i momentum nadal wspieraja pozycje")
        if rsi <= 38 and bottom_probability >= 55:
            score += 1
            reasons.append("Playbook mean reversion: rynek zbliza sie do strefy odbicia")
        if up_probability >= 60 and volume_change > 0.05:
            score += 1
            reasons.append("Playbook breakout validation: ruch ma potwierdzenie w prawdopodobienstwie i wolumenie")
        if trend == "DOWN" and rsi > 45 and up_probability < 55:
            score -= 1
            reasons.append("Playbook no-trade zone: unikaj lapania slabego odbicia w trendzie spadkowym")

        return score, reasons
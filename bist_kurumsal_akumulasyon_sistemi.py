"""
BIST Kantitatif Kurumsal Akümülasyon Tarama, Hipotez Testi ve Portföy Backtest Sistemi
=====================================================================================
Özellikler:
1. Yanlışlanabilir Kurumsal Akümülasyon Sinyali:
   - Bollinger Bant Genişliği (BBW) 120 günlük yüzdelik dilim sıkışması (<= %20)
   - Chaikin Money Flow (CMF) pozitif para akışı (> 0.10)
   - Opsiyonel T+2 Takas Konsantrasyonu Z-Skoru (> 2.0)
   - Endeks revizyonu / KAP özel durum tarihleri dışlama filtresi
2. İstatistiksel Doğrulama:
   - Fama-MacBeth kesitsel günlük ortalama fark testi (aynı gün korelasyon düzeltmeli)
     + Newey-West (HAC) standart hata: örtüşen 40 günlük getirilerin otokorelasyonu için
   - Hisse bazlı Mann-Whitney testi yalnızca örtüşmeyen (>= 40 gün aralıklı) gözlemlerle
   - Benjamini-Hochberg (FDR) çoklu hipotez testi düzeltmesi
   - XU100 al-tut benchmark karşılaştırması (toplam, yıllık, max DD)
3. ATR Tabanlı Dinamik Risk Yönetimi ve Portföy Yöneticisi:
   - Ertesi gün açılış fiyatından giriş (Look-ahead bias korumalı)
   - Başlangıç zarar kes (2.0x ATR) ve iz süren kâr al (2.5x ATR Chandelier Exit)
   - Zaman bazlı çıkış (60 işlem günü) ve %0.25 gidiş-dönüş işlem maliyeti
   - Endeks Rejimi Kalkanı: XU100 < SMA(200) iken maksimum eşzamanlı hisse sayısını 5'ten 2'ye düşürür
4. Ayı Piyasası (Bear Market) Monte Carlo Stres Testi (Win Rate: %35)
"""

import warnings
import numpy as np
import pandas as pd
import yfinance as yf
from scipy import stats
import statsmodels.api as sm
from statsmodels.stats.multitest import multipletests

FORWARD_HORIZON = 40  # ileri dönük getiri ufku (işlem günü)

warnings.filterwarnings("ignore")

BIST100_TICKERS = [
    "AEFES", "AGHOL", "AKBNK", "AKCNS", "AKFGY", "AKFYE", "AKSA", "AKSEN", "ALARK", "ALBRK",
    "ALFAS", "ARCLK", "ASELS", "ASTOR", "ASUZU", "AYDEM", "BAGFS", "BERA", "BIMAS", "BIOEN",
    "BRSAN", "BRYAT", "BUCIM", "CANTE", "CCOLA", "CEMTS", "CIMSA", "CWENE", "DOAS", "DOHOL",
    "ECILC", "ECZYT", "EGEEN", "EKGYO", "ENJSA", "ENKAI", "EREGL", "EUPWR", "EUREN", "FROTO",
    "GARAN", "GENIL", "GESAN", "GLYHO", "GSDHO", "GUBRF", "GWIND", "HALKB", "HEKTS", "IPEKE",
    "ISCTR", "ISDMR", "ISGYO", "ISMEN", "IZMDC", "KARSN", "KAYSE", "KCAER", "KCHOL", "KONTR",
    "KONYA", "KORDS", "KOZAA", "KOZAL", "KRDMD", "KZBGY", "MAVI", "MGROS", "MIATK", "ODAS",
    "OTKAR", "OYAKC", "PENTA", "PETKM", "PGSUS", "PSGYO", "QUAGR", "SAHOL", "SASA", "SDTTR",
    "SELEC", "SISE", "SKBNK", "SMRTG", "SNGYO", "SOKM", "TAVHL", "TCELL", "THYAO", "TKFEN",
    "TOASO", "TSKB", "TTKOM", "TTRAK", "TUKAS", "TUPRS", "ULKER", "VAKBN", "VESBE", "VESTL",
    "YEOTK", "YKBNK", "YYLGD", "ZOREN"
]


class BistAccumulationPipeline:
    """Veri hazırlama, mikro-yapı metrikleri ve hipotez testlerini yöneten ana sınıf."""

    def __init__(self, tickers: list, start_date: str, end_date: str):
        self.tickers = [t if t.endswith(".IS") else f"{t}.IS" for t in tickers]
        self.start_date = start_date
        self.end_date = end_date
        self.stock_dfs = {}
        self.xu100_df = pd.DataFrame()

    def fetch_and_prepare_data(
        self,
        custody_csv_path: str = None,
        exclude_dates: list = None,
        bb_window: int = 20,
        cmf_window: int = 20,
        atr_window: int = 14,
        z_window: int = 60,
        regime_sma_window: int = 200,
    ):
        """BIST hisseleri ve XU100 verilerini indirir, teknik/takas metriklerini hesaplar."""
        print(f"[1/4] Veri İndiriliyor: {len(self.tickers)} hisse + XU100 benchmark...")
        all_symbols = self.tickers + ["XU100.IS"]
        raw_data = yf.download(
            all_symbols,
            start=self.start_date,
            end=self.end_date,
            group_by="ticker",
            progress=False,
            threads=True,
        )

        # XU100 Endeks ve Rejim Verisi (200 Günlük Hareketli Ortalama Kalkanı)
        xu100 = raw_data["XU100.IS"][["Close"]].dropna().copy()
        xu100["XU100_SMA200"] = xu100["Close"].rolling(regime_sma_window).mean()
        xu100["Is_Bull_Regime"] = xu100["Close"] >= xu100["XU100_SMA200"]
        self.xu100_df = xu100

        # Opsiyonel Panel Takas CSV (Sütunlar: Date, Ticker, Top5_Share_Pct)
        custody_panel = None
        if custody_csv_path:
            custody_panel = pd.read_csv(custody_csv_path, parse_dates=["Date"])
            custody_panel["Ticker"] = custody_panel["Ticker"].apply(
                lambda x: x if x.endswith(".IS") else f"{x}.IS"
            )

        # Hariç tutulacak tarihler (+/- 3 iş günü penceresi)
        excluded_set = set()
        if exclude_dates:
            for dt in pd.to_datetime(exclude_dates):
                for offset in range(-3, 4):
                    excluded_set.add(dt + pd.offsets.BDay(offset))

        for ticker in self.tickers:
            if ticker not in raw_data.columns.get_level_values(0):
                continue

            df = raw_data[ticker][["Open", "High", "Low", "Close", "Volume"]].copy()
            df.dropna(inplace=True)
            if len(df) < 210:
                continue

            df["XU100_Close"] = xu100["Close"].reindex(df.index).ffill()
            df["Is_Bull_Regime"] = xu100["Is_Bull_Regime"].reindex(df.index).ffill().fillna(True)

            if custody_panel is not None:
                sub_c = custody_panel[custody_panel["Ticker"] == ticker].set_index("Date")
                df["Top5_Share_Pct"] = sub_c["Top5_Share_Pct"].reindex(df.index).ffill()
            else:
                df["Top5_Share_Pct"] = np.nan

            # 1. Bollinger Bant Genişliği (BBW) ve 120 Günlük Yüzdelik Dilim
            sma = df["Close"].rolling(bb_window).mean()
            std = df["Close"].rolling(bb_window).std()
            df["BBW"] = (4 * std) / sma
            df["BBW_Percentile"] = (
                df["BBW"]
                .rolling(120)
                .apply(lambda x: stats.percentileofscore(x, x.iloc[-1]) / 100.0, raw=False)
            )

            # 2. Chaikin Money Flow (CMF)
            hl_range = (df["High"] - df["Low"]).replace(0, np.nan)
            mf_mult = ((df["Close"] - df["Low"]) - (df["High"] - df["Close"])) / hl_range
            mf_vol = mf_mult.fillna(0) * df["Volume"]
            df["CMF"] = mf_vol.rolling(cmf_window).sum() / df["Volume"].rolling(cmf_window).sum()

            # 3. Average True Range (ATR - 14 Günlük)
            prev_close = df["Close"].shift(1)
            tr = pd.concat([
                df["High"] - df["Low"],
                (df["High"] - prev_close).abs(),
                (df["Low"] - prev_close).abs()
            ], axis=1).max(axis=1)
            df["ATR"] = tr.rolling(atr_window).mean()

            # 4. T+2 Takas Konsantrasyonu Z-Skoru
            if df["Top5_Share_Pct"].notna().sum() > z_window:
                diff_20 = df["Top5_Share_Pct"].diff(20)
                roll_mean = diff_20.rolling(z_window).mean()
                roll_std = diff_20.rolling(z_window).std().replace(0, np.nan)
                df["Custody_ZScore"] = (diff_20 - roll_mean) / roll_std
            else:
                df["Custody_ZScore"] = np.nan

            # 5. İleri Dönük T+40 Rölatif Getiri (Hipotez testi için)
            s_ret_40 = df["Close"].shift(-40) / df["Close"] - 1
            b_ret_40 = df["XU100_Close"].shift(-40) / df["XU100_Close"] - 1
            df["Excess_Return_40d"] = s_ret_40 - b_ret_40

            # 6. Yanlışlanabilir Giriş ve Kontrol Sinyalleri
            is_excluded = df.index.isin(excluded_set)
            squeeze = (df["BBW_Percentile"] <= 0.20) & (~is_excluded)

            if df["Custody_ZScore"].notna().sum() > 30:
                df["Entry_Signal"] = squeeze & (df["CMF"] > 0.10) & (df["Custody_ZScore"] > 2.0)
                df["Control_Signal"] = squeeze & ((df["CMF"] <= 0.0) | (df["Custody_ZScore"] <= 0.5))
            else:
                df["Entry_Signal"] = squeeze & (df["CMF"] > 0.10)
                df["Control_Signal"] = squeeze & (df["CMF"] <= 0.0)

            self.stock_dfs[ticker] = df

        print(f"[2/4] Veri Hazırlığı Tamamlandı: {len(self.stock_dfs)} hisse işleme hazır.\n")
        return self

    @staticmethod
    def _non_overlapping(t_df: pd.DataFrame, signal_col: str, gap: int = FORWARD_HORIZON) -> pd.Series:
        """Sinyal günlerinden, aralarında en az `gap` işlem günü olanları seçer.

        Ardışık sinyal günlerinin 40 günlük getirileri neredeyse aynıdır; hepsini ayrı
        gözlem saymak örneklem boyutunu yapay olarak şişirir ve p-değerini küçültür.
        """
        positions = np.flatnonzero(t_df[signal_col].values)
        keep, last = [], -gap
        for p in positions:
            if p - last >= gap:
                keep.append(p)
                last = p
        return t_df["Excess_Return_40d"].iloc[keep]

    def run_fdr_hypothesis_test(self, min_signals: int = 5):
        """Fama-MacBeth kesitsel p-değeri ve Benjamini-Hochberg (FDR) düzeltmesini hesaplar."""
        panel_list = []
        for ticker, df in self.stock_dfs.items():
            sub = df.dropna(subset=["BBW_Percentile", "CMF", "Excess_Return_40d"]).copy()
            sub["Ticker"] = ticker.replace(".IS", "")
            sub["Date"] = sub.index
            panel_list.append(sub[["Date", "Ticker", "Entry_Signal", "Control_Signal", "Excess_Return_40d"]])

        panel = pd.concat(panel_list, ignore_index=True)
        grp_a = panel[panel["Entry_Signal"]]
        grp_b = panel[panel["Control_Signal"]]

        daily_a = grp_a.groupby("Date")["Excess_Return_40d"].mean()
        daily_b = grp_b.groupby("Date")["Excess_Return_40d"].mean()
        common_dates = daily_a.index.intersection(daily_b.index)

        diff_series = daily_a.loc[common_dates] - daily_b.loc[common_dates]
        # Naif t-testi (otokorelasyonu yok sayar, yalnızca referans için)
        t_naive, p_naive = stats.ttest_1samp(diff_series, 0.0, alternative="greater")
        # Newey-West HAC: ardışık günlerin 40 günlük getirileri üst üste bindiği için
        # gecikme sayısı ileri dönük ufka eşit alınır.
        nw = sm.OLS(diff_series.values, np.ones(len(diff_series))).fit(
            cov_type="HAC", cov_kwds={"maxlags": FORWARD_HORIZON}
        )
        t_fm = float(nw.tvalues[0])
        p_fm = float(stats.norm.sf(t_fm))  # tek yönlü (fark > 0)

        print("=" * 76)
        print("[3/4] İSTATİSTİKSEL HİPOTEZ TESTİ (FAMA-MACBETH & BENJAMINI-HOCHBERG FDR)")
        print("=" * 76)
        print(f"Grup A (Akümülasyon Sinyali) Gözlem : {len(grp_a):,}")
        print(f"Grup B (Kontrol / Nötr Sıkışma)     : {len(grp_b):,}")
        print(f"Ortak Gün Sayısı                    : {len(diff_series):,}")
        print(f"Fama-MacBeth Kesitsel Fark Ort.     : %{diff_series.mean()*100:+.2f}")
        print(f"  Naif t-testi (geçersiz, referans) : t={t_naive:.2f}, p={p_naive:.5f}")
        print(f"  Newey-West HAC (lag={FORWARD_HORIZON})       : t={t_fm:.2f}, p={p_fm:.5f}")

        stock_rows = []
        for ticker, t_df in panel.groupby("Ticker"):
            t_df = t_df.sort_values("Date").reset_index(drop=True)
            a_t = self._non_overlapping(t_df, "Entry_Signal")
            b_t = self._non_overlapping(t_df, "Control_Signal")
            if len(a_t) >= min_signals and len(b_t) >= min_signals:
                _, p_t = stats.mannwhitneyu(a_t, b_t, alternative="greater")
                stock_rows.append({
                    "Hisse": ticker,
                    "Sinyal": len(a_t),
                    "Kontrol": len(b_t),
                    "Fark_%": round((a_t.mean() - b_t.mean()) * 100, 2),
                    "Ham_p": p_t
                })

        summary_df = pd.DataFrame(stock_rows)
        print(f"Hisse bazlı test: örtüşmeyen gözlemler (>= {FORWARD_HORIZON} gün aralık), min {min_signals} sinyal")
        if not summary_df.empty:
            summary_df = summary_df.sort_values("Ham_p").reset_index(drop=True)
            reject, q_vals, _, _ = multipletests(summary_df["Ham_p"], alpha=0.05, method="fdr_bh")
            summary_df["BH_q_degeri"] = np.round(q_vals, 5)
            summary_df["FDR_Anlamli"] = reject
            print(f"FDR (q < 0.05) Geçen Hisse Sayısı   : {summary_df['FDR_Anlamli'].sum()} / {len(summary_df)}\n")
        return summary_df


class BistPortfolioManager:
    """
    Endeks Rejimi Kalkanı (XU100 < SMA200 iken max 2 hisse, üstündeyken max 5 hisse)
    ve ATR tabanlı dinamik stop/trailing-stop ile portföy simülasyonu yürütür.
    """

    def __init__(
        self,
        stock_dfs: dict,
        xu100_df: pd.DataFrame,
        initial_capital: float = 100_000.0,
        bull_max_positions: int = 5,
        bear_max_positions: int = 2,
        init_stop_atr: float = 2.0,
        trail_stop_atr: float = 2.5,
        max_hold_days: int = 60,
        roundtrip_cost: float = 0.0025,
    ):
        self.stock_dfs = stock_dfs
        self.xu100_df = xu100_df
        self.initial_capital = initial_capital
        self.bull_max_positions = bull_max_positions
        self.bear_max_positions = bear_max_positions
        self.init_stop_atr = init_stop_atr
        self.trail_stop_atr = trail_stop_atr
        self.max_hold_days = max_hold_days
        self.roundtrip_cost = roundtrip_cost

    def run_portfolio_backtest(self):
        """Kronolojik portföy simülasyonu ve Endeks Rejimi Kalkanı uygulaması."""
        all_dates = sorted(list(set().union(*(df.index for df in self.stock_dfs.values()))))

        cash = self.initial_capital
        active_positions = {}
        closed_trades = []
        equity_curve = []

        for idx, current_date in enumerate(all_dates):
            # 1. MEVCUT POZİSYONLARI GÜNCELLE VE ÇIKIŞLARI KONTROL ET
            tickers_to_close = []
            for ticker, pos in active_positions.items():
                df = self.stock_dfs[ticker]
                if current_date not in df.index:
                    continue

                row = df.loc[current_date]
                pos["hold_days"] += 1
                exit_price = None
                exit_reason = None

                if row["Low"] <= pos["stop_price"]:
                    exit_price = min(row["Open"], pos["stop_price"])
                    exit_reason = "Trailing_Stop" if exit_price > pos["entry_price"] else "Stop_Loss"
                elif pos["hold_days"] >= self.max_hold_days:
                    exit_price = row["Close"]
                    exit_reason = f"Time_Stop_{self.max_hold_days}d"

                if exit_price is not None:
                    gross_val = pos["shares"] * exit_price
                    net_proceeds = gross_val * (1 - self.roundtrip_cost / 2)
                    cash += net_proceeds
                    net_ret = (net_proceeds / pos["cost_basis"]) - 1

                    closed_trades.append({
                        "Hisse": ticker.replace(".IS", ""),
                        "Giris_Tarihi": pos["entry_date"],
                        "Cikis_Tarihi": current_date,
                        "Rejim": pos["regime"],
                        "Tutma_Gunu": pos["hold_days"],
                        "Net_Getiri_Pct": round(net_ret * 100, 2),
                        "Kar_Zarar_TL": round(net_proceeds - pos["cost_basis"], 2),
                        "Cikis_Nedeni": exit_reason,
                    })
                    tickers_to_close.append(ticker)
                else:
                    if row["High"] > pos["highest_high"]:
                        pos["highest_high"] = row["High"]
                    if not np.isnan(row["ATR"]):
                        candidate_stop = pos["highest_high"] - (self.trail_stop_atr * row["ATR"])
                        pos["stop_price"] = max(pos["stop_price"], candidate_stop)

            for t in tickers_to_close:
                del active_positions[t]

            # 2. ENDEKS REJİMİ KALKANI İLE MAKSİMUM POZİSYON KOTASI BELİRLEME
            is_bull = True
            if idx > 0 and all_dates[idx - 1] in self.xu100_df.index:
                is_bull = bool(self.xu100_df.loc[all_dates[idx - 1], "Is_Bull_Regime"])

            current_max_pos = self.bull_max_positions if is_bull else self.bear_max_positions
            available_slots = current_max_pos - len(active_positions)

            # 3. YENİ GİRİŞ SİNYALLERİNİ DEĞERLENDİR
            if available_slots > 0 and idx > 0:
                prev_date = all_dates[idx - 1]
                candidates = []

                for ticker, df in self.stock_dfs.items():
                    if ticker in active_positions:
                        continue
                    if prev_date in df.index and current_date in df.index:
                        prev_row = df.loc[prev_date]
                        curr_row = df.loc[current_date]

                        if prev_row["Entry_Signal"] and not np.isnan(prev_row["ATR"]) and curr_row["Open"] > 0:
                            candidates.append((prev_row["CMF"], ticker, prev_row, curr_row))

                candidates.sort(key=lambda x: x[0], reverse=True)
                selected = candidates[:available_slots]

                for _, ticker, prev_row, curr_row in selected:
                    total_eq = self._calculate_equity(cash, active_positions, current_date, "Open")
                    # Pozisyon büyüklüğü daima ana tavan (bull_max_positions) üzerinden %20 sabitlenir
                    # Böylece ayı piyasasında kalan nakit kalkan olarak korunur
                    target_alloc = min(cash, total_eq / self.bull_max_positions)

                    if target_alloc < 1000:
                        continue

                    entry_price = curr_row["Open"]
                    investable = target_alloc * (1 - self.roundtrip_cost / 2)
                    shares = investable / entry_price
                    cash -= target_alloc

                    active_positions[ticker] = {
                        "entry_date": current_date,
                        "entry_price": entry_price,
                        "shares": shares,
                        "cost_basis": target_alloc,
                        "stop_price": entry_price - (self.init_stop_atr * prev_row["ATR"]),
                        "highest_high": curr_row["High"],
                        "hold_days": 1,
                        "regime": "Boga_XU100>SMA200" if is_bull else "Ayi_XU100<SMA200",
                    }

            eod_equity = self._calculate_equity(cash, active_positions, current_date, "Close")
            equity_curve.append({
                "Tarih": current_date,
                "Portfoy_Degeri_TL": round(eod_equity, 2),
                "Nakit_TL": round(cash, 2),
                "Acik_Pozisyon": len(active_positions),
                "Aktif_Kota": current_max_pos,
            })

        eq_df = pd.DataFrame(equity_curve).set_index("Tarih")
        if not eq_df.empty:
            xu = self.xu100_df["Close"].reindex(eq_df.index).ffill().bfill()
            eq_df["XU100_AlTut_TL"] = (self.initial_capital * xu / xu.iloc[0]).round(2)
        trades_df = pd.DataFrame(closed_trades)
        self._print_report(eq_df, trades_df)
        return eq_df, trades_df

    def _calculate_equity(self, cash, active_positions, date, price_col="Close"):
        pos_val = 0.0
        for ticker, pos in active_positions.items():
            df = self.stock_dfs[ticker]
            price = df.loc[date, price_col] if date in df.index else pos["entry_price"]
            pos_val += pos["shares"] * price
        return cash + pos_val

    def _print_report(self, eq_df: pd.DataFrame, trades_df: pd.DataFrame):
        if eq_df.empty or trades_df.empty:
            print("Simülasyon döneminde işlem oluşmadı.")
            return

        final_val = eq_df["Portfoy_Degeri_TL"].iloc[-1]
        total_ret = (final_val / self.initial_capital - 1) * 100
        rolling_max = eq_df["Portfoy_Degeri_TL"].cummax()
        max_dd = ((eq_df["Portfoy_Degeri_TL"] - rolling_max) / rolling_max).min() * 100

        wins = trades_df[trades_df["Net_Getiri_Pct"] > 0]["Net_Getiri_Pct"]
        losses = trades_df[trades_df["Net_Getiri_Pct"] <= 0]["Net_Getiri_Pct"]
        win_rate = len(wins) / len(trades_df) * 100
        pf = (wins.sum() / abs(losses.sum())) if not losses.empty and losses.sum() != 0 else np.inf

        print("=" * 76)
        print(f"[4/4] ENDEKS REJİMİ KALKANLI PORTFÖY RAPORU (BAŞLANGIÇ: {self.initial_capital:,.0f} TL)")
        print(f"      Boğa Kotası: Max {self.bull_max_positions} Hisse | Ayı Kotası (XU100<SMA200): Max {self.bear_max_positions} Hisse")
        print("=" * 76)
        print(f"Dönem Sonu Portföy Değeri : {final_val:,.2f} TL")
        print(f"Toplam Net Getiri         : %{total_ret:.2f}")
        print(f"Maksimum Düşüş (Max DD)   : %{max_dd:.2f}")
        print(f"Tamamlanan İşlem Sayısı   : {len(trades_df)}")
        print(f"Kazanma Oranı (Win Rate)  : %{win_rate:.2f}")
        print(f"Kâr Faktörü (Profit Factor): {pf:.2f}")
        print(f"Ort. Kazanç / Ort. Kayıp  : +%{wins.mean():.2f} / %{losses.mean():.2f}")

        print("\n--- Piyasa Rejimine Göre İşlem Dağılımı ---")
        regime_grp = trades_df.groupby("Rejim").agg(
            Islem=("Net_Getiri_Pct", "count"),
            Ort_Getiri_Pct=("Net_Getiri_Pct", lambda x: round(x.mean(), 2)),
            Kazanma_Orani_Pct=("Net_Getiri_Pct", lambda x: round((x > 0).mean() * 100, 1)),
        )
        print(regime_grp.to_string())

        self._print_benchmark(eq_df)

    def _print_benchmark(self, eq_df: pd.DataFrame):
        """Stratejiyi aynı dönemde XU100 al-tut ile karşılaştırır."""
        if "XU100_AlTut_TL" not in eq_df.columns:
            return
        strat = eq_df["Portfoy_Degeri_TL"]
        bench = eq_df["XU100_AlTut_TL"]
        years = (eq_df.index[-1] - eq_df.index[0]).days / 365.25

        def summary(s):
            tot = s.iloc[-1] / s.iloc[0] - 1
            cagr = (1 + tot) ** (1 / years) - 1 if years > 0 else np.nan
            dd = (s / s.cummax() - 1).min()
            daily = s.pct_change().dropna()
            sharpe = daily.mean() / daily.std() * np.sqrt(252) if daily.std() > 0 else np.nan
            return tot, cagr, dd, sharpe

        st, sc, sd, ss = summary(strat)
        bt, bc, bd, bs = summary(bench)
        cash_ratio = (eq_df["Nakit_TL"] / strat).mean()

        print("\n--- XU100 Al-Tut Karşılaştırması (aynı dönem, TL bazında) ---")
        print(f"Dönem: {eq_df.index[0].date()} -> {eq_df.index[-1].date()} ({years:.1f} yıl)")
        print(f"{'':22}{'Strateji':>12}{'XU100':>12}")
        print(f"{'Toplam Getiri':22}{st*100:>11.1f}%{bt*100:>11.1f}%")
        print(f"{'Yıllık Bileşik (CAGR)':22}{sc*100:>11.1f}%{bc*100:>11.1f}%")
        print(f"{'Maksimum Düşüş':22}{sd*100:>11.1f}%{bd*100:>11.1f}%")
        print(f"{'Sharpe (rf=0)':22}{ss:>12.2f}{bs:>12.2f}")
        print(f"Ortalama Nakit Oranı  : %{cash_ratio*100:.0f}")
        verdict = "ÜSTÜN" if st > bt else "GERİDE"
        print(f"Sonuç: Strateji XU100 al-tut'a göre {verdict} ({(st - bt)*100:+.1f} puan)")

        yearly = pd.DataFrame({
            "Strateji_%": strat.resample("YE").last().pct_change(),
            "XU100_%": bench.resample("YE").last().pct_change(),
        })
        # İlk (kısmi) yıl: başlangıç değerine göre
        first_year_end = yearly.index[0]
        yearly.iloc[0] = [
            strat.loc[:first_year_end].iloc[-1] / strat.iloc[0] - 1,
            bench.loc[:first_year_end].iloc[-1] / bench.iloc[0] - 1,
        ]
        yearly = (yearly * 100).round(1)
        yearly["Fark_puan"] = (yearly["Strateji_%"] - yearly["XU100_%"]).round(1)
        yearly.index = yearly.index.year
        print("\nYıllık Getiri:")
        print(yearly.to_string())

    def run_bear_market_stress_test(
        self,
        trades_df: pd.DataFrame,
        bear_win_rate: float = 0.35,
        n_simulations: int = 1000,
    ):
        """Kazanma oranını %35'e düşürerek 1.000 Monte Carlo stres testi uygular."""
        if trades_df.empty:
            return

        wins = trades_df[trades_df["Net_Getiri_Pct"] > 0]["Net_Getiri_Pct"].values / 100.0
        losses = trades_df[trades_df["Net_Getiri_Pct"] <= 0]["Net_Getiri_Pct"].values / 100.0

        if len(wins) == 0 or len(losses) == 0:
            return

        n_trades = len(trades_df)
        final_caps = []
        max_dds = []

        for _ in range(n_simulations):
            cap = self.initial_capital
            peak = cap
            m_dd = 0.0

            for _ in range(n_trades):
                # Stres testinde ayı piyasası kalkanı nedeniyle sermayenin en fazla %40'ı (2x%20) risktedir
                pos_size = cap / self.bull_max_positions
                ret = np.random.choice(wins) if np.random.rand() < bear_win_rate else np.random.choice(losses)
                cap += pos_size * ret
                peak = max(peak, cap)
                m_dd = min(m_dd, (cap - peak) / peak)

            final_caps.append(cap)
            max_dds.append(m_dd * 100)

        print("\n" + "=" * 76)
        print(f"AYI PİYASASI STRES TESTİ (WIN RATE: %{bear_win_rate*100:.0f} | {n_simulations} MONTE CARLO)")
        print("=" * 76)
        print(f"Medyan Dönem Sonu Bakiye  : {np.median(final_caps):,.2f} TL")
        print(f"En Kötü %5 Senaryo (VaR)  : {np.percentile(final_caps, 5):,.2f} TL")
        print(f"Ortalama Max Drawdown     : %{np.mean(max_dds):.2f}")
        print(f"En Kötü %5 Max Drawdown   : %{np.percentile(max_dds, 5):.2f}")


# ==============================================================================
# ANA ÇALIŞTIRMA BLOĞU
# ==============================================================================
ENDEKS_REVIZYON_TARIHLERI = [
    "2023-02-28", "2023-05-31", "2023-08-31", "2023-11-30",
    "2024-02-29", "2024-05-31", "2024-08-30", "2024-11-29",
    "2025-02-28", "2025-05-30", "2025-08-29", "2025-11-28",
    "2026-02-27", "2026-05-29", "2026-08-31", "2026-11-30",
]

if __name__ == "__main__":
    endeks_revizyon_tarihleri = ENDEKS_REVIZYON_TARIHLERI

    # 1. Veri Hazırlama ve Hipotez Testi
    pipeline = BistAccumulationPipeline(
        tickers=BIST100_TICKERS,
        start_date="2021-01-01",
        end_date="2026-12-01"
    )
    pipeline.fetch_and_prepare_data(
        custody_csv_path=None,  # Takas panel CSV'niz varsa dosya yolunu yazın
        exclude_dates=endeks_revizyon_tarihleri
    )
    fdr_summary = pipeline.run_fdr_hypothesis_test(min_signals=5)

    # 2. Endeks Rejimi Kalkanlı Portföy Backtesti (100.000 TL)
    pm = BistPortfolioManager(
        stock_dfs=pipeline.stock_dfs,
        xu100_df=pipeline.xu100_df,
        initial_capital=100_000.0,
        bull_max_positions=5,   # XU100 >= SMA(200) iken max 5 hisse (%100 yatırım)
        bear_max_positions=2,   # XU100 <  SMA(200) iken max 2 hisse (%40 yatırım, %60 nakit kalkan)
        init_stop_atr=2.0,
        trail_stop_atr=2.5,
        max_hold_days=60,
        roundtrip_cost=0.0025
    )
    equity_curve_df, trades_df = pm.run_portfolio_backtest()

    # 3. Ayı Piyasası Stres Testi (Win Rate %35)
    pm.run_bear_market_stress_test(trades_df, bear_win_rate=0.35, n_simulations=1000)

    # 4. Çıktıları CSV Olarak Kaydet
    if not equity_curve_df.empty:
        equity_curve_df.to_csv("bist_portfoy_bakiye_egrisi.csv")
    if not trades_df.empty:
        trades_df.to_csv("bist_portfoy_islem_gecmisi.csv", index=False)
    if not fdr_summary.empty:
        fdr_summary.to_csv("bist_fdr_hipotez_ozeti.csv", index=False)

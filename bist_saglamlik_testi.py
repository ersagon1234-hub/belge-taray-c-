"""
BIST Akümülasyon Sistemi — Sağlamlık (Robustness) Testi
========================================================
quanttro kütüphanesinin araçlarıyla stratejinin parametrelere ne kadar bağlı
olduğunu ve backtest sonucunun aşırı uyum (overfitting) içerip içermediğini ölçer.

1. Parametre ızgarası: BBW yüzdelik eşiği × CMF eşiği × başlangıç stop (ATR) ×
   iz süren stop (ATR) kombinasyonlarının hepsi için tam portföy backtesti.
2. Her kombinasyon XU100 al-tut ile karşılaştırılır (kaçı endeksi geçiyor?).
3. Parametre hassasiyeti (quanttro.parameter_sensitivity / classify_sensitivity):
   her parametre tek tek değiştirilirken Sharpe "plato" mu (dayanıklı),
   "uçurum" mu (kırılgan)?
4. Backtest aşırı uyum olasılığı — PBO (quanttro.probability_of_backtest_overfitting,
   Bailey ve ark. 2017): örneklem içinde en iyi görünen parametre seti, örneklem
   dışında ne sıklıkla medyanın altında kalıyor? PBO > 0.5 → seçim şansa dayalı.

Kullanım:
    pip install quanttro
    python bist_saglamlik_testi.py            # ~10-20 dk (4 çekirdek)
Çıktı: bist_saglamlik_izgara.csv
"""

import contextlib
import io
import itertools
import multiprocessing as mp
import os
import pickle
import sys
import time

import numpy as np
import pandas as pd
from quanttro.robustness.overfitting import probability_of_backtest_overfitting
from quanttro.robustness.sensitivity import classify_sensitivity, parameter_sensitivity

from bist_kurumsal_akumulasyon_sistemi import (
    BIST100_TICKERS,
    ENDEKS_REVIZYON_TARIHLERI,
    BistAccumulationPipeline,
    BistPortfolioManager,
)

START, END = "2021-01-01", "2026-12-01"
CACHE = os.environ.get("BIST_CACHE", "bist_veri_onbellek.pkl")

PARAM_GRID = {
    "bbw_max": [0.10, 0.20, 0.30],       # BBW yüzdelik sıkışma eşiği
    "cmf_min": [0.05, 0.10, 0.15],       # CMF para girişi eşiği
    "init_stop_atr": [1.5, 2.0, 3.0],    # başlangıç zarar kes
    "trail_stop_atr": [2.0, 2.5, 3.5],   # iz süren stop
}
BASE = {"bbw_max": 0.20, "cmf_min": 0.10, "init_stop_atr": 2.0, "trail_stop_atr": 2.5}

_DATA = {}  # fork ile işçilere aktarılır


def load_data():
    if os.path.exists(CACHE):
        with open(CACHE, "rb") as f:
            return pickle.load(f)
    pipe = BistAccumulationPipeline(BIST100_TICKERS, START, END)
    with contextlib.redirect_stdout(io.StringIO()):
        pipe.fetch_and_prepare_data(exclude_dates=ENDEKS_REVIZYON_TARIHLERI)
    # Endeks revizyonu dışlama maskesi (v1 ile aynı: ±3 iş günü)
    excluded = {d + pd.offsets.BDay(o) for d in pd.to_datetime(ENDEKS_REVIZYON_TARIHLERI)
                for o in range(-3, 4)}
    for df in pipe.stock_dfs.values():
        df["Excluded"] = df.index.isin(excluded)
    data = {"stock_dfs": pipe.stock_dfs, "xu100_df": pipe.xu100_df}
    with open(CACHE, "wb") as f:
        pickle.dump(data, f)
    return data


def run_config(params: dict) -> dict:
    """Tek parametre seti için tam portföy backtesti; günlük getiri serisi döndürür."""
    dfs = {}
    for t, df in _DATA["stock_dfs"].items():
        d = df.copy()
        d["Entry_Signal"] = (
            (d["BBW_Percentile"] <= params["bbw_max"])
            & (~d["Excluded"])
            & (d["CMF"] > params["cmf_min"])
        )
        dfs[t] = d
    pm = BistPortfolioManager(
        dfs, _DATA["xu100_df"],
        init_stop_atr=params["init_stop_atr"],
        trail_stop_atr=params["trail_stop_atr"],
    )
    with contextlib.redirect_stdout(io.StringIO()):
        eq, trades = pm.run_portfolio_backtest()
    s = eq["Portfoy_Degeri_TL"]
    daily = s.pct_change().fillna(0.0)
    return {
        **params,
        "toplam_getiri_pct": (s.iloc[-1] / s.iloc[0] - 1) * 100,
        "xu100_getiri_pct": (eq["XU100_AlTut_TL"].iloc[-1] / eq["XU100_AlTut_TL"].iloc[0] - 1) * 100,
        "max_dd_pct": ((s / s.cummax()) - 1).min() * 100,
        "sharpe": daily.mean() / daily.std() * np.sqrt(252) if daily.std() > 0 else np.nan,
        "islem": len(trades),
        "_daily": daily,
    }


def key(p):
    return tuple(p[k] for k in PARAM_GRID)


def main():
    t0 = time.time()
    _DATA.update(load_data())
    print(f"Veri hazır: {len(_DATA['stock_dfs'])} hisse ({time.time()-t0:.0f} sn)")

    combos = [dict(zip(PARAM_GRID, v)) for v in itertools.product(*PARAM_GRID.values())]
    print(f"{len(combos)} parametre kombinasyonu test ediliyor...")
    with mp.get_context("fork").Pool(os.cpu_count()) as pool:
        results = []
        for i, r in enumerate(pool.imap_unordered(run_config, combos), 1):
            results.append(r)
            if i % 10 == 0 or i == len(combos):
                print(f"  {i}/{len(combos)}  ({time.time()-t0:.0f} sn)", flush=True)

    by_key = {key(r): r for r in results}
    grid = pd.DataFrame([{k: v for k, v in r.items() if k != "_daily"} for r in results])
    grid = grid.sort_values("sharpe", ascending=False).reset_index(drop=True)
    grid.round(3).to_csv("bist_saglamlik_izgara.csv", index=False)

    xu_ret = grid["xu100_getiri_pct"].iloc[0]
    xu_daily = _DATA["xu100_df"]["Close"].pct_change()
    any_daily = results[0]["_daily"]
    xu_daily = xu_daily.reindex(any_daily.index).fillna(0.0)
    xu_sharpe = xu_daily.mean() / xu_daily.std() * np.sqrt(252)

    print("\n" + "=" * 72)
    print("1) PARAMETRE IZGARASI — XU100 AL-TUT İLE KARŞILAŞTIRMA")
    print("=" * 72)
    print(f"XU100 al-tut: toplam %{xu_ret:.1f}, Sharpe {xu_sharpe:.2f}")
    beat_ret = (grid["toplam_getiri_pct"] > xu_ret).sum()
    beat_sh = (grid["sharpe"] > xu_sharpe).sum()
    print(f"Toplam getiride XU100'ü geçen kombinasyon : {beat_ret} / {len(grid)}")
    print(f"Sharpe'ta XU100'ü geçen kombinasyon       : {beat_sh} / {len(grid)}")
    print(f"Toplam getiri dağılımı: min %{grid.toplam_getiri_pct.min():.0f}, "
          f"medyan %{grid.toplam_getiri_pct.median():.0f}, maks %{grid.toplam_getiri_pct.max():.0f}")
    cols = list(PARAM_GRID) + ["toplam_getiri_pct", "sharpe", "max_dd_pct", "islem"]
    print("\nEn iyi 5 (Sharpe):")
    print(grid[cols].head(5).round(2).to_string(index=False))
    print("\nEn kötü 3 (Sharpe):")
    print(grid[cols].tail(3).round(2).to_string(index=False))
    base_row = grid[(grid[list(BASE)] == pd.Series(BASE)).all(axis=1)].iloc[0]
    rank = grid.index[(grid[list(BASE)] == pd.Series(BASE)).all(axis=1)][0] + 1
    print(f"\nOrijinal ayar {BASE}: %{base_row.toplam_getiri_pct:.0f}, "
          f"Sharpe {base_row.sharpe:.2f} → {len(grid)} içinde {rank}. sırada")

    print("\n" + "=" * 72)
    print("2) PARAMETRE HASSASİYETİ (quanttro) — diğerleri orijinalde sabit")
    print("=" * 72)
    sens = parameter_sensitivity(lambda **p: by_key[key(p)]["sharpe"], PARAM_GRID, BASE)
    for name in PARAM_GRID:
        sub = sens.xs(name, level="param_name")["score"]
        cls = classify_sensitivity(sens, name)
        vals = ", ".join(f"{v}→{s:.2f}" for v, s in sub.items())
        label = "PLATO (dayanıklı)" if cls == "plateau" else "UÇURUM (kırılgan)"
        print(f"{name:<15} {label:<18} Sharpe: {vals}")

    print("\n" + "=" * 72)
    print("3) BACKTEST AŞIRI UYUM OLASILIĞI — PBO (quanttro, CSCV)")
    print("=" * 72)
    mat = pd.DataFrame({str(key(r)): r["_daily"] for r in results}).fillna(0.0)
    mat_ex = mat.sub(xu_daily, axis=0)  # XU100'e göre fazla getiri
    for label, m in [("Ham getiri", mat), ("XU100'e göre fazla getiri", mat_ex)]:
        res = probability_of_backtest_overfitting(m, n_partitions=10)
        print(f"{label:<27}: PBO = {res['pbo']:.2f}  ({res['n_combinations_tested']} bölünme)")
    print("Yorum: PBO ~0 → seçilen ayar örneklem dışında da iyi; ~0.5 → yazı-tura; "
          ">0.5 → aşırı uyum.")
    print(f"\nToplam süre: {time.time()-t0:.0f} sn. Izgara: bist_saglamlik_izgara.csv")


if __name__ == "__main__":
    sys.exit(main())

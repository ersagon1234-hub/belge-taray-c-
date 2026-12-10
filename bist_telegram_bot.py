"""
BIST Kurumsal Akümülasyon Sistemi v2 — Telegram Botu
=====================================================
v1'deki tarama ve backtest motorunu (bist_kurumsal_akumulasyon_sistemi.py) Telegram'a bağlar.

Özellikler
----------
- Her işlem günü 18:45'te (İstanbul) otomatik günlük tarama mesajı
- /tara        : Son kapanışa göre giriş sinyalleri + izleme listesi + endeks rejimi
- /hisse THYAO : Tek hisse detayı (BBW yüzdeliği, CMF, ATR, önerilen stop)
- /rapor       : Tam backtest + hipotez testi + XU100 karşılaştırması (~1 dk sürer)
- /id          : Bu sohbetin chat id'sini gösterir (kurulum için)
- /yardim      : Komut listesi
Bot yalnızca TELEGRAM_CHAT_ID'de listelenen sohbetlere yanıt verir.

Kurulum
-------
1. Telegram'da @BotFather'a yaz -> /newbot -> bota isim ver -> verdiği TOKEN'ı kopyala.
2. pip install -r requirements.txt
3. Token'ı ortam değişkenine koy ve botu başlat:
       export TELEGRAM_BOT_TOKEN="123456:ABC..."
       python bist_telegram_bot.py
4. Telegram'da bota /id yaz; dönen sayıyı TELEGRAM_CHAT_ID olarak ekleyip botu yeniden başlat:
       export TELEGRAM_CHAT_ID="123456789"        (birden fazla ise virgülle)
5. Telegram'sız deneme (mesajları konsola yazar):
       python bist_telegram_bot.py --test

UYARI: v1 analizinde bu sinyalin XU100'e göre istatistiksel olarak anlamlı bir üstünlüğü
bulunamadı (Newey-West p≈0.35). Mesajlar yatırım tavsiyesi değildir.
"""

import asyncio
import contextlib
import datetime as dt
import html
import io
import logging
import os
import sys
import threading
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from bist_kurumsal_akumulasyon_sistemi import (
    BIST100_TICKERS,
    ENDEKS_REVIZYON_TARIHLERI,
    BistAccumulationPipeline,
    BistPortfolioManager,
)

IST = ZoneInfo("Europe/Istanbul")
DAILY_SCAN_TIME = dt.time(18, 45, tzinfo=IST)
SCAN_LOOKBACK_DAYS = 800        # BBW yüzdeliği (20+120) ve SMA200 için yeterli geçmiş
BACKTEST_START = "2021-01-01"
INIT_STOP_ATR = 2.0
WATCH_CMF_MIN = 0.05             # İzleme listesi: sıkışma var, CMF 0.05–0.10 arası
TG_MAX_LEN = 4000                # Telegram mesaj sınırı 4096

DISCLAIMER = (
    "<i>Not: Backtestte bu sinyal XU100 al-tut'u geçemedi ve istatistiksel olarak "
    "anlamlı bulunmadı. Yatırım tavsiyesi değildir.</i>"
)

log = logging.getLogger("bist_bot")


# ==============================================================================
# VERİ / TARAMA KATMANI (Telegram'dan bağımsız, test edilebilir)
# ==============================================================================
class ScanEngine:
    """Günlük veriyi indirir, gün içinde önbellekte tutar ve mesaj metinlerini üretir."""

    def __init__(self, tickers=BIST100_TICKERS):
        self.tickers = tickers
        self._lock = threading.Lock()
        self._scan_cache = None          # (tarih, pipeline)
        self._report_cache = None        # (tarih, metin)

    # ---------------- veri ----------------
    def _pipeline(self, force: bool = False) -> BistAccumulationPipeline:
        today = dt.datetime.now(IST).date()
        with self._lock:
            if not force and self._scan_cache and self._scan_cache[0] == today:
                return self._scan_cache[1]
            start = (today - dt.timedelta(days=SCAN_LOOKBACK_DAYS)).isoformat()
            end = (today + dt.timedelta(days=1)).isoformat()
            pipe = BistAccumulationPipeline(self.tickers, start, end)
            with contextlib.redirect_stdout(io.StringIO()):
                pipe.fetch_and_prepare_data(exclude_dates=ENDEKS_REVIZYON_TARIHLERI)
            self._scan_cache = (today, pipe)
            return pipe

    @staticmethod
    def _latest_rows(pipe: BistAccumulationPipeline):
        """Her hissenin son satırı; yalnızca en güncel tarihte verisi olan hisseler."""
        if not pipe.stock_dfs:
            return pd.DataFrame(), None
        last_date = max(df.index[-1] for df in pipe.stock_dfs.values())
        rows = []
        for ticker, df in pipe.stock_dfs.items():
            if df.index[-1] != last_date:
                continue
            r = df.iloc[-1]
            rows.append({
                "Hisse": ticker.replace(".IS", ""),
                "Kapanis": r["Close"],
                "BBW_Pct": r["BBW_Percentile"],
                "CMF": r["CMF"],
                "ATR": r["ATR"],
                "Sinyal": bool(r["Entry_Signal"]),
            })
        return pd.DataFrame(rows), last_date

    @staticmethod
    def _regime_text(pipe: BistAccumulationPipeline) -> str:
        xu = pipe.xu100_df.dropna(subset=["XU100_SMA200"])
        if xu.empty:
            return "XU100 rejimi: veri yetersiz"
        last = xu.iloc[-1]
        bull = bool(last["Is_Bull_Regime"])
        diff = (last["Close"] / last["XU100_SMA200"] - 1) * 100
        label = "🟢 BOĞA (max 5 hisse)" if bull else "🔴 AYI (max 2 hisse)"
        return (f"XU100: <b>{last['Close']:,.0f}</b> | SMA200: {last['XU100_SMA200']:,.0f} "
                f"({diff:+.1f}%)\nRejim: {label}")

    # ---------------- mesajlar ----------------
    def daily_scan_message(self, force: bool = False) -> str:
        pipe = self._pipeline(force=force)
        latest, last_date = self._latest_rows(pipe)
        if latest.empty:
            return "Veri indirilemedi. Daha sonra tekrar deneyin."

        signals = latest[latest["Sinyal"]].sort_values("CMF", ascending=False)
        watch = latest[
            (~latest["Sinyal"])
            & (latest["BBW_Pct"] <= 0.20)
            & (latest["CMF"] > WATCH_CMF_MIN)
            & (latest["CMF"] <= 0.10)
        ].sort_values("CMF", ascending=False)

        lines = [
            f"📊 <b>BIST Akümülasyon Taraması</b> — {last_date:%d.%m.%Y} kapanışı",
            self._regime_text(pipe),
            f"Taranan hisse: {len(latest)}",
            "",
        ]
        if signals.empty:
            lines.append("✅ Bugün <b>giriş sinyali yok</b>.")
        else:
            lines.append(f"🚀 <b>Giriş sinyalleri ({len(signals)})</b> — ertesi gün açılışta giriş:")
            body = ["Hisse   Kapanış   CMF  BBW%    ~Stop"]
            for _, r in signals.iterrows():
                stop = r["Kapanis"] - INIT_STOP_ATR * r["ATR"]
                body.append(f"{r['Hisse']:<7}{r['Kapanis']:>8.2f} {r['CMF']:>5.2f} "
                            f"{r['BBW_Pct']*100:>5.0f}  {stop:>7.2f}")
            lines.append("<pre>" + "\n".join(body) + "</pre>")
            lines.append("<i>~Stop = kapanış − 2×ATR (giriş açılıştan yeniden hesaplanır)</i>")

        if not watch.empty:
            names = ", ".join(f"{h} ({c:.2f})" for h, c in zip(watch["Hisse"], watch["CMF"]))
            lines += ["", f"👀 <b>İzleme listesi</b> (sıkışma + CMF 0.05–0.10): {html.escape(names)}"]

        lines += ["", DISCLAIMER]
        return "\n".join(lines)

    def stock_message(self, code: str) -> str:
        code = code.upper().replace(".IS", "").strip()
        pipe = self._pipeline()
        df = pipe.stock_dfs.get(f"{code}.IS")
        if df is None:
            return f"<b>{html.escape(code)}</b> bulunamadı (listede yok ya da verisi yetersiz)."
        r = df.iloc[-1]
        squeeze = r["BBW_Percentile"] <= 0.20
        stop = r["Close"] - INIT_STOP_ATR * r["ATR"]
        chg20 = (df["Close"].iloc[-1] / df["Close"].iloc[-21] - 1) * 100 if len(df) > 21 else np.nan
        recent = df["Entry_Signal"].iloc[-20:]
        last_sig = recent[recent].index.max() if recent.any() else None
        lines = [
            f"🔎 <b>{code}</b> — {df.index[-1]:%d.%m.%Y}",
            f"Kapanış: <b>{r['Close']:.2f}</b> TL (20 gün: {chg20:+.1f}%)",
            f"BBW yüzdeliği (120g): {r['BBW_Percentile']*100:.0f}% "
            f"{'→ SIKIŞMA ✅' if squeeze else ''}",
            f"CMF (20g): {r['CMF']:+.3f} {'→ para girişi ✅' if r['CMF'] > 0.10 else ''}",
            f"ATR (14g): {r['ATR']:.2f} TL ({r['ATR']/r['Close']*100:.1f}%)",
            f"Giriş sinyali: <b>{'VAR 🚀' if r['Entry_Signal'] else 'yok'}</b>",
            f"Son 20 günde sinyal: {last_sig:%d.%m.%Y}" if last_sig is not None
            else "Son 20 günde sinyal: yok",
            f"Önerilen başlangıç stop (kapanış−2×ATR): {stop:.2f} TL",
            "",
            self._regime_text(pipe),
        ]
        return "\n".join(lines)

    def backtest_report(self) -> str:
        """Tam dönem backtest; v1'in konsol raporunu aynen döndürür (gün içinde önbellekli)."""
        today = dt.datetime.now(IST).date()
        if self._report_cache and self._report_cache[0] == today:
            return self._report_cache[1]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            pipe = BistAccumulationPipeline(
                self.tickers, BACKTEST_START, (today + dt.timedelta(days=1)).isoformat()
            )
            pipe.fetch_and_prepare_data(exclude_dates=ENDEKS_REVIZYON_TARIHLERI)
            pipe.run_fdr_hypothesis_test(min_signals=5)
            pm = BistPortfolioManager(pipe.stock_dfs, pipe.xu100_df)
            pm.run_portfolio_backtest()
        text = buf.getvalue().replace("=" * 76, "=" * 30)
        self._report_cache = (today, text)
        return text


def split_message(text: str, limit: int = TG_MAX_LEN) -> list:
    """Uzun metni satır sınırlarından bölerek Telegram limitine uydurur."""
    parts, cur = [], ""
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) > limit:
            parts.append(cur)
            cur = ""
        cur += line
    if cur:
        parts.append(cur)
    return parts


# ==============================================================================
# TELEGRAM KATMANI
# ==============================================================================
def build_application(token: str, allowed_chats: set, engine: ScanEngine):
    from telegram import Update
    from telegram.constants import ParseMode
    from telegram.ext import Application, CommandHandler, ContextTypes

    def authorized(update: Update) -> bool:
        return update.effective_chat is not None and update.effective_chat.id in allowed_chats

    async def send_html(bot, chat_id, text):
        for part in split_message(text):
            await bot.send_message(chat_id, part, parse_mode=ParseMode.HTML,
                                   disable_web_page_preview=True)

    async def send_pre(bot, chat_id, text):
        for part in split_message(text, TG_MAX_LEN - 20):
            await bot.send_message(chat_id, f"<pre>{html.escape(part)}</pre>",
                                   parse_mode=ParseMode.HTML)

    async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(f"Chat id: {update.effective_chat.id}")

    async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not authorized(update):
            return
        await update.message.reply_text(
            "/tara – son kapanışa göre sinyaller\n"
            "/hisse THYAO – tek hisse detayı\n"
            "/rapor – tam backtest ve XU100 karşılaştırması (~1 dk)\n"
            "/id – chat id\n"
            f"Otomatik tarama: hafta içi {DAILY_SCAN_TIME:%H:%M} (İstanbul)"
        )

    async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not authorized(update):
            return
        await update.message.reply_text("⏳ Veri indiriliyor, ~30 sn...")
        try:
            text = await asyncio.to_thread(engine.daily_scan_message)
        except Exception as e:  # noqa: BLE001
            log.exception("tarama hatası")
            text = f"Tarama hatası: {html.escape(str(e))}"
        await send_html(context.bot, update.effective_chat.id, text)

    async def cmd_stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not authorized(update):
            return
        if not context.args:
            await update.message.reply_text("Kullanım: /hisse THYAO")
            return
        try:
            text = await asyncio.to_thread(engine.stock_message, context.args[0])
        except Exception as e:  # noqa: BLE001
            log.exception("hisse hatası")
            text = f"Hata: {html.escape(str(e))}"
        await send_html(context.bot, update.effective_chat.id, text)

    async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not authorized(update):
            return
        await update.message.reply_text("⏳ Backtest çalışıyor, ~1 dk...")
        try:
            text = await asyncio.to_thread(engine.backtest_report)
            await send_pre(context.bot, update.effective_chat.id, text)
        except Exception as e:  # noqa: BLE001
            log.exception("rapor hatası")
            await update.message.reply_text(f"Rapor hatası: {e}")

    async def daily_job(context: ContextTypes.DEFAULT_TYPE):
        try:
            text = await asyncio.to_thread(engine.daily_scan_message, True)
        except Exception as e:  # noqa: BLE001
            log.exception("günlük tarama hatası")
            text = f"Günlük tarama hatası: {html.escape(str(e))}"
        for chat_id in allowed_chats:
            await send_html(context.bot, chat_id, text)

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler(["start", "yardim", "help"], cmd_help))
    app.add_handler(CommandHandler("tara", cmd_scan))
    app.add_handler(CommandHandler("hisse", cmd_stock))
    app.add_handler(CommandHandler("rapor", cmd_report))
    if allowed_chats:
        # PTB: 0=Pazar ... 6=Cumartesi -> 1..5 = Pazartesi..Cuma
        app.job_queue.run_daily(daily_job, time=DAILY_SCAN_TIME, days=(1, 2, 3, 4, 5))
    return app


def main():
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    engine = ScanEngine()

    if "--test" in sys.argv:
        print(engine.daily_scan_message())
        print("\n" + "-" * 40 + "\n")
        print(engine.stock_message(sys.argv[-1] if len(sys.argv) > 2 else "THYAO"))
        return

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("TELEGRAM_BOT_TOKEN ortam değişkeni tanımlı değil (bkz. dosya başındaki kurulum).")
    allowed = {int(x) for x in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if x.strip()}
    if not allowed:
        log.warning("TELEGRAM_CHAT_ID boş: yalnızca /id çalışır. Bota /id yazıp dönen sayıyı ekleyin.")

    app = build_application(token, allowed, engine)
    log.info("Bot başladı. Yetkili sohbetler: %s", allowed or "-")
    app.run_polling(allowed_updates=["message"])


if __name__ == "__main__":
    main()

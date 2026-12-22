"""Backfill and update the embedded daily snapshot in index.html."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import csv
import json
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

NOW = datetime.now(timezone.utc)
PAGE = Path(__file__).with_name("index.html")
MARKER = "<!-- SNAPSHOT -->"
TAG = '<script type="application/json" id="snapshot">'
START_YEARS = {"^GSPC": 1927, "^IXIC": 1970, "^SOX": 1994, "^TWII": 1997,
               "2330.TW": 2000, "0050.TW": 2009, "GC=F": 2000, "BTC-USD": 2014, "TWD=X": 2008, "DX-Y.NYB": 1985}

def get_json(url):
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=25) as response:
        return json.load(response)

GOLD_CSV = "https://www.goldprice.com/gold-price-history.csv"

def gold_rows(lines):
    rows = {}
    records = csv.DictReader(line for line in lines if line.strip() and not line.startswith("#"))
    for row in records:
        day = datetime.fromisoformat(row["date"])
        close = float(row["close_usd_per_troy_oz"])
        if day.weekday() < 5 and day.date() < NOW.date() and close > 0:
            rows[day.date().isoformat()] = close
    if len(rows) < 14000 or min(rows)[:4] != "1968":
        raise ValueError("incomplete GoldPrice.com history")
    return rows

def spot_gold():
    request = Request(GOLD_CSV, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=25) as response:
        return gold_rows(response.read().decode("utf-8-sig").splitlines())

def january(year):
    return int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp())

def yahoo(job):
    symbol, start, end = job
    encoded = quote(symbol, safe="")
    errors = []
    for host in ("query2", "query1"):
        try:
            url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/{encoded}"
                   f"?period1={start}&period2={end}&interval=1d")
            result = get_json(url)["chart"]["result"][0]
            if result["meta"]["dataGranularity"] != "1d":
                raise ValueError("daily candles were not returned")
            zone = ZoneInfo(result["meta"]["exchangeTimezoneName"])
            today = NOW.astimezone(zone).date().isoformat()
            closes = result["indicators"]["quote"][0]["close"]
            rows = {}
            for stamp, close in zip(result["timestamp"], closes, strict=True):
                day = datetime.fromtimestamp(stamp, zone).date().isoformat()
                if start <= stamp < end and day < today and close is not None and close > 0:
                    rows[day] = round(close, 6)
            if not rows:
                raise ValueError("no daily closes")
            return symbol, rows
        except (OSError, KeyError, ValueError, TypeError, IndexError) as error:
            errors.append(str(error))
    raise RuntimeError(f"{symbol} {start}–{end}: {errors}")

def early_bitcoin():
    url = ("https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
           "?assets=btc&metrics=PriceUSD&start_time=2010-01-01&end_time=2014-12-31&page_size=1000")
    rows = {}
    while url:
        result = get_json(url)
        rows.update({item["time"][:10]: float(item["PriceUSD"]) for item in result["data"] if item.get("PriceUSD")})
        url = result.get("next_page_url")
    if len(rows) < 1400 or "2010-12-31" not in rows or "2014-12-31" not in rows:
        raise ValueError("incomplete Coin Metrics BTC history")
    return rows

def kraken_daily_closes(after_date):
    # Kraken's open 00:00 UTC candle is returned alongside completed daily bars.
    since = datetime.fromisoformat(after_date).replace(tzinfo=timezone.utc)
    url = ("https://api.kraken.com/0/public/OHLC"
           f"?pair=XBTUSD&interval=1440&since={int(since.timestamp())}")
    report = get_json(url)
    if report.get("error"):
        raise ValueError(f"Kraken data unavailable: {report['error']}")
    today = NOW.date().isoformat()
    rows = {}
    for candle in report["result"]["XXBTZUSD"]:
        date = datetime.fromtimestamp(candle[0], timezone.utc).date().isoformat()
        close = float(candle[4])
        if after_date < date < today and close > 0:
            rows[date] = close
    return rows


TWSE_SYMBOLS = {"^TWII", "0050.TW", "2330.TW"}

def twse_closes(report, date):
    if report.get("stat") != "OK" or report.get("date") != date:
        return {}
    closes = {}
    for table in report.get("tables", []):
        fields = table.get("fields", [])
        if "指數" in fields and "收盤指數" in fields:
            for row in table["data"]:
                if row[fields.index("指數")] == "發行量加權股價指數":
                    closes["^TWII"] = float(row[fields.index("收盤指數")].replace(",", ""))
        if "證券代號" in fields and "收盤價" in fields:
            for row in table["data"]:
                symbol = row[fields.index("證券代號")] + ".TW"
                if symbol in TWSE_SYMBOLS:
                    price = row[fields.index("收盤價")].replace(",", "")
                    if price not in ("", "--", "---"):
                        closes[symbol] = float(price)
    return closes

def recent_twse(assets):
    today = NOW.astimezone(ZoneInfo("Asia/Taipei")).date()
    latest = min(datetime.fromisoformat(a["rows"][-1][0]).date()
                 for a in assets if a["symbol"] in TWSE_SYMBOLS)
    updates = defaultdict(dict)
    for offset in range(min(max((today-latest).days, 7), 14), -1, -1):
        day = today - timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        date = day.strftime("%Y%m%d")
        url = ("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
               f"?date={date}&type=ALLBUT0999&response=json")
        try:
            for symbol, close in twse_closes(get_json(url), date).items():
                if close > 0:
                    updates[symbol][day.isoformat()] = close
        except (OSError, ValueError, KeyError) as error:
            print(f"TWSE {date} skipped: {error}", flush=True)
    return updates

def latest_quote(symbol):
    if symbol == "XAUUSD":
        feed = get_json("https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD")
        item = max(feed, key=lambda row: row["ts"])
        q = item["spreadProfilePrices"][0]
        if not 0 < q["bid"] <= q["ask"] < q["bid"]*1.01:
            raise ValueError("invalid spread")
        price, ts = (q["bid"]+q["ask"])/2, item["ts"]/1000
    elif symbol == "BTC-USD":
        trade = get_json("https://api.kraken.com/0/public/Trades?pair=XBTUSD&count=1")["result"]["XXBTZUSD"][-1]
        price, ts = float(trade[0]), trade[2]
    else:
        meta = get_json("https://query1.finance.yahoo.com/v8/finance/chart/"
                        +quote(symbol,safe="")+"?range=5d&interval=1d")["chart"]["result"][0]["meta"]
        if meta["symbol"] != symbol:
            raise ValueError("unexpected symbol")
        price, ts = meta["regularMarketPrice"], meta["regularMarketTime"]
    stamp = datetime.fromtimestamp(ts, timezone.utc)
    age = (datetime.now(timezone.utc)-stamp).total_seconds()
    if not (0 < price < 1e10 and -60 <= age <= 7200):
        raise ValueError("no recent trade or quote")
    zone = ZoneInfo("America/New_York") if symbol.startswith("^") else timezone.utc
    day = stamp.astimezone(zone)
    if symbol != "BTC-USD" and day.weekday() >= 5:
        raise ValueError("weekend")
    return day.date().isoformat(), [round(price, 6), stamp.isoformat(timespec="seconds")]


def refresh_quotes(assets):
    by_symbol = {a["symbol"]: a for a in assets}
    symbols = ["XAUUSD","BTC-USD","TWD=X","^GSPC","^IXIC","^SOX"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {s: pool.submit(latest_quote,s) for s in symbols}
        for symbol, job in jobs.items():
            asset = by_symbol[symbol]
            confirmed = dict(asset["rows"])
            # Never make an intraday quote a daily close. Retire it when the daily data arrives.
            samples = {d:v for d,v in asset.get("samples",{}).items() if d not in confirmed}
            try:
                day, sample = job.result()
                if day > asset["rows"][-1][0] and (day not in samples or samples[day][1] < sample[1]):
                    samples[day] = sample
                    print(symbol,day,sample,flush=True)
            except Exception as error:
                print(f"{symbol} quote skipped: {error}",flush=True)
            if samples:
                asset["samples"] = samples
            else:
                asset.pop("samples",None)


if __name__ == "__main__":
    before, snapshot, after = PAGE.read_text(encoding="utf-8").split(MARKER)
    assets = json.loads(snapshot.removeprefix(TAG).removesuffix("</script>"))
    jobs = []
    for asset in assets:
        symbol = asset["symbol"]
        if symbol in ("XAUUSD", "BTC-USD"):
            continue
        first = int(asset["rows"][0][0][:4])
        for year in range(START_YEARS[symbol], first, 10):
            jobs.append((symbol, january(year), january(min(year+10, first+1))))
        latest = datetime.fromisoformat(asset["rows"][-1][0]).replace(tzinfo=timezone.utc)
        if int(NOW.timestamp()-latest.timestamp()) > 86400:
            jobs.append((symbol, int(latest.timestamp()), int(NOW.timestamp())))
    extended = defaultdict(dict)
    with ThreadPoolExecutor(max_workers=10) as pool:
        bitcoin = next(asset for asset in assets if asset["symbol"] == "BTC-USD")
        btc = pool.submit(early_bitcoin) if bitcoin["rows"][0][0] > "2010-12-31" else None
        gold = pool.submit(spot_gold) if any(asset["symbol"] == "XAUUSD" for asset in assets) else None
        btc_recent_task = pool.submit(kraken_daily_closes, bitcoin["rows"][-1][0])
        for job, task in [(job,pool.submit(yahoo,job)) for job in jobs]:
            try:
                symbol, rows = task.result()
                extended[symbol].update(rows)
            except RuntimeError as error:
                print(error, flush=True)
        if gold:
            try:
                extended["XAUUSD"].update(gold.result())
            except (OSError, ValueError, KeyError) as error:
                print(f"GoldPrice.com update skipped: {error}", flush=True)
        if btc:
            try:
                extended["BTC-USD"].update(btc.result())
            except (OSError, ValueError, KeyError) as error:
                print(f"Coin Metrics backfill skipped: {error}", flush=True)
        try:
            btc_recent = btc_recent_task.result()
            print("Kraken BTC/USD dates:", ", ".join(btc_recent) or "no new completed UTC candles", flush=True)
        except (OSError, ValueError, KeyError, IndexError) as error:
            btc_recent = {}
            print(f"Kraken BTC/USD update skipped: {error}", flush=True)
    official = recent_twse(assets)
    official["BTC-USD"] = btc_recent
    for asset in assets:
        symbol = asset["symbol"]
        old = dict(asset["rows"])
        new = extended[symbol]
        if symbol == "BTC-USD" and btc and "2010-12-31" in new:
            old = {day: close for day, close in old.items() if day >= "2015-01-01"}
        ordered = sorted((new | old | official.get(symbol, {})).items())
        asset["rows"] = ordered
        print(symbol, ordered[0][0], ordered[-1][0], len(ordered), flush=True)
    refresh_quotes(assets)
    payload = json.dumps(assets, ensure_ascii=False, separators=(",", ":"))
    temp = PAGE.with_suffix(".tmp")
    temp.write_text(MARKER.join((before, TAG+payload+"</script>", after)), encoding="utf-8")
    temp.replace(PAGE)


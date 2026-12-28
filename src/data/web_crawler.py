"""
网页爬虫模块
从公开网站获取股票真实数据
"""

import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
from bs4 import BeautifulSoup

from ..ah_quotes import (
    ADJUSTED_KLINE,
    EAST_HISTORY,
    KLINE,
    east_params,
    east_secid,
    kline_params,
    tencent_rows,
    tencent_symbol,
)
from .etf_valuation import ETFValuationResolver

logger = logging.getLogger(__name__)


def _safe_float(val: str):
    """安全转换字符串为 float，无效或为 0 返回 None"""
    try:
        v = float(val)
        return v if v != 0 else None
    except (ValueError, TypeError):
        return None


def raw_close_bars(code: str) -> list[list]:
    """Two completed bars plus the possible opening auction bar, unadjusted."""
    symbol = tencent_symbol(code)
    response = requests.get(
        KLINE,
        params=kline_params(symbol, "day", 3),
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
        timeout=10,
    )
    response.raise_for_status()
    return tencent_rows(response.json(), symbol, "day")


def _hk_quote(response, symbol: str, observed: datetime):
    """Pick one entire Tencent snapshot. Never mix OHLC across clocks."""
    from ..data_hub.quotes import parse_tencent_quotes
    from .quote_time import parse_quote_time

    quotes = parse_tencent_quotes(response)
    candidates = []
    for key in ("r_" + symbol, symbol):
        item = quotes.get(key)
        if not item or len(item.fields) < 40 or item.text(2).strip() != symbol[2:]:
            continue
        stamp = parse_quote_time(item.source_clock, symbol[2:], market="hk")
        if not stamp or stamp > observed:
            continue
        close, prev, opening, high, low = (
            item.number(idx) for idx in (3, 4, 5, 33, 34)
        )
        if not all(
            price is not None and math.isfinite(price) and price > 0
            for price in (close, prev, opening, high, low)
        ):
            continue
        if not (low <= close <= high and low <= opening <= high):
            continue
        candidates.append((stamp, item))
    if not candidates:
        raise ValueError("no valid Tencent HK quote")
    return max(candidates, key=lambda pair: pair[0])[1]


class StockWebCrawler:
    """股票网页爬虫"""

    def __init__(self, config):
        """
        初始化爬虫

        Args:
            config: 配置字典
        """
        self.config = config
        self.user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        self.timeout = 30
        self.retry_times = 3
        self.retry_delay = 2
        # 记录最后一次成功的数据源名称（供 DataSource 交叉验证使用）
        self._last_source_name = None
        # ETF PE/PB 必须基于跟踪指数或成分股，而不是把基金交易价格误作企业估值。
        self._etf_valuation_resolver = ETFValuationResolver(
            timeout=self.timeout, user_agent=self.user_agent
        )

    def _detect_market(self, stock_code):
        """
        检测股票市场类型

        Args:
            stock_code: 股票代码

        Returns:
            str: "a_share", "us", "hk", "sg", or "unknown"
        """
        stock_code = str(stock_code).upper()

        # 新加坡股市检测 (包含.SI或si后缀，或SG前缀优先)
        if stock_code.endswith((".SI", "-SI")) or stock_code.startswith(("SG", "sg")):
            return "sg"

        # 港股检测 (5位数字，或包含hk/HK前缀)
        if stock_code.startswith(("HK", "hk")) or (
            len(stock_code) == 5 and stock_code.isdigit()
        ):
            return "hk"

        # A股检测 (6位数字)
        if stock_code.isdigit() and len(stock_code) == 6:
            return "a_share"

        # 美股检测 (字母开头或包含us/US前缀，长度<=5，且不是其他市场)
        if stock_code.startswith(("US", "us")) or (
            not stock_code[0].isdigit() and len(stock_code) <= 5
        ):
            # 特殊处理：某些股票代码同时符合美股和新股市特征，需要看配置或更智能的判断
            # 这里先默认美股，用户可以通过添加.SI后缀明确指定新加坡
            return "us"

        return "unknown"

    def _normalize_stock_code(self, stock_code, market=None):
        """
        标准化股票代码为数据源所需格式

        Args:
            stock_code: 原始股票代码
            market: 市场类型（可选，自动检测）

        Returns:
            tuple: (market, qq_symbol, sina_symbol, eastmoney_secid, yahoo_symbol)
        """
        stock_code = str(stock_code).upper()

        if market is None:
            market = self._detect_market(stock_code)

        qq_symbol = ""
        sina_symbol = ""
        eastmoney_secid = ""
        yahoo_symbol = ""

        if market == "us":
            # 去除us前缀
            code = stock_code.replace("US", "").replace("us", "")
            qq_symbol = f"us{code}" if not code.startswith("us") else code
            sina_symbol = f"gb_{code.lower()}"
            # 美股代码通常需要后缀，如.OQ, .N等，这里先简化处理
            eastmoney_secid = f"105.{code}"
            yahoo_symbol = code

        elif market == "hk":
            # 去除hk前缀
            code = stock_code.replace("HK", "").replace("hk", "")
            # 确保5位数字
            if code.isdigit() and len(code) < 5:
                code = code.zfill(5)
            qq_symbol = tencent_symbol(code)
            sina_symbol = f"hk{code}"
            eastmoney_secid = east_secid(qq_symbol)
            # 雅虎港股统一补齐4位，如00883→0883.HK
            if code.isdigit():
                yahoo_code = code.lstrip("0") or "0"
                yahoo_code = yahoo_code.zfill(4)
            else:
                yahoo_code = code
            yahoo_symbol = f"{yahoo_code}.HK"

        elif market == "sg":
            # 新加坡股市：去除SG前缀和.SI后缀
            code = stock_code.removesuffix(".SI").removesuffix("-SI")
            if code == stock_code:
                code = code.removeprefix("SG")
            qq_symbol = f"sg{code}"
            sina_symbol = f"sg_{code}"
            eastmoney_secid = f"117.{code}"
            yahoo_symbol = f"{code}.SI"

        elif market == "a_share":
            qq_symbol = tencent_symbol(stock_code)
            sina_symbol = qq_symbol
            eastmoney_secid = east_secid(qq_symbol)
            yahoo_suffix = "SS" if qq_symbol.startswith("sh") else "SZ"
            yahoo_symbol = f"{stock_code}.{yahoo_suffix}"

        return market, qq_symbol, sina_symbol, eastmoney_secid, yahoo_symbol

    def _is_etf(self, stock_code):
        """
        判断是否为ETF基金

        Args:
            stock_code: 股票代码

        Returns:
            bool: True如果是ETF，否则False
        """
        from ..utils.etf_detector import is_etf

        stock_code = str(stock_code).upper()
        market = self._detect_market(stock_code)

        if market == "a_share":
            # A股ETF检测使用统一工具
            code = stock_code.replace("SH", "").replace("SZ", "")
            return is_etf(code)

        elif market == "us":
            # 美股常见ETF代码
            us_etfs = {
                "VOO",
                "SPY",
                "QQQ",
                "DIA",
                "IWM",
                "EFA",
                "EEM",
                "VTI",
                "BND",
                "XLF",
            }
            code = stock_code.replace("US", "")
            if code in us_etfs:
                return True

        elif market == "hk":
            # 港股ETF检测 (简化版)
            code = stock_code.replace("HK", "")
            if code.startswith(("2800", "3033", "2822", "2828")):
                return True

        return False

    def fetch_stock_data(self, stock_code, days=120, source_name=None):
        """
        获取股票历史数据

        Args:
            stock_code: 股票代码
            days: 需要的历史天数
            source_name: 指定数据源名称（如 "_fetch_from_qq"），跳过 fallback 链直接使用该源

        Returns:
            pandas.DataFrame: 股票历史数据
        """
        self._last_source_name = None  # 重置
        stock_code = str(stock_code)

        # 指定数据源模式：跳过 fallback，直接调用指定源
        if source_name is not None:
            source_func = getattr(self, source_name, None)
            if source_func is None:
                logger.error(f"未知数据源: {source_name}")
                return pd.DataFrame()
            try:
                logger.info(f"指定数据源 {source_name} 获取股票 {stock_code} 数据")
                data = source_func(stock_code, days)
                if data is not None and not data.empty:
                    self._last_source_name = source_name
                    data["stock_code"] = stock_code
                    logger.info(
                        f"从 {source_name} 成功获取股票 {stock_code} 的 {len(data)} 条数据"
                    )
                    return data
                logger.warning(f"指定数据源 {source_name} 返回空数据: {stock_code}")
            except Exception as e:
                logger.warning(f"指定数据源 {source_name} 失败: {e}")
            return pd.DataFrame()

        market = self._detect_market(stock_code)
        logger.info(f"检测到股票 {stock_code} 属于 {market} 市场")

        # 根据市场选择数据源
        if market in ("us", "hk", "sg"):
            # 美港股新：
            #   东方财富（支持美股secid=105.*、港股secid=116.*，国内可访问）
            #   雅虎财经（真实历史数据，但国内服务器可能被屏蔽）
            #   腾讯财经国际版（备用，仅返回1条实时数据）
            if market == "sg":
                # SGX public delayed feed supplies actual, unadjusted daily OHLC.
                data_sources = [self._fetch_from_sgx]
            else:
                # 美股：新浪美股K线优先 → Yahoo（备用）— Eastmoney 已被 GFW 阻断，已移除
                if market == "us":
                    data_sources = [
                        self._fetch_from_sina_us,
                        self._fetch_from_yahoo,
                        self._fetch_from_qq_international,
                    ]
                    logger.info(f"美股 {stock_code} 使用新浪美股+雅虎数据源")
                else:
                    # 港股：新浪港股优先 → 腾讯财经 → Yahoo — Eastmoney 已被 GFW 阻断，已移除
                    data_sources = [
                        self._fetch_from_sina_hk,
                        self._fetch_from_qq,
                        self._fetch_from_yahoo,
                        self._fetch_from_qq_international,
                    ]
                    logger.info(f"港股 {stock_code} 使用新浪港股+腾讯+雅虎数据源")
        elif market == "a_share":
            # A股原有逻辑 — Eastmoney 已被 GFW 阻断，已移除
            if self._is_etf(stock_code):
                data_sources = [
                    self._fetch_from_qq,
                    self._fetch_from_sina,
                ]
                logger.info(
                    f"ETF {stock_code} 检测到，调整数据源顺序优先使用复权数据源"
                )
            else:
                data_sources = [
                    self._fetch_from_sina,
                    self._fetch_from_qq,
                ]
        else:
            logger.warning(f"无法识别股票 {stock_code} 的市场类型，尝试默认数据源")
            data_sources = [
                self._fetch_from_qq_international,
                self._fetch_from_sina,
                self._fetch_from_qq,
            ]

        source_func_name = ""
        for source_func in data_sources:
            try:
                source_func_name = source_func.__name__
                logger.info(f"尝试从 {source_func_name} 获取股票 {stock_code} 数据")
                data = source_func(stock_code, days)
                if data is not None and not data.empty:
                    logger.info(
                        f"从 {source_func_name} 成功获取股票 {stock_code} 的 {len(data)} 条数据"
                    )
                    self._last_source_name = source_func_name
                    data["stock_code"] = stock_code

                    return data
            except Exception as e:
                logger.warning(
                    f"从 {source_func_name} 获取股票 {stock_code} 数据失败: {e}"
                )
                continue

        logger.error(f"所有数据源都失败，无法获取股票 {stock_code} 数据")
        return pd.DataFrame()

    def _fetch_from_eastmoney(self, stock_code, days):
        """
        从东方财富获取股票数据

        Args:
            stock_code: 股票代码
            days: 历史天数

        Returns:
            pandas.DataFrame: 股票数据
        """
        try:
            # 统一使用标准化函数获取东方财富secid（支持A股/美股/港股/新加坡）
            market, _, _, eastmoney_secid, _ = self._normalize_stock_code(stock_code)
            if not eastmoney_secid:
                logger.warning(f"无法确定股票 {stock_code} 的东方财富secid")
                return pd.DataFrame()

            # 构建待尝试的secid列表（美股可能有不同市场前缀：105=NASDAQ, 106=NYSE, 107=AMEX）
            secids_to_try = [eastmoney_secid]
            if market == "us":
                code = stock_code.upper().replace("US", "")
                for prefix in ["106", "107", "108"]:
                    alt_secid = f"{prefix}.{code}"
                    if alt_secid not in secids_to_try:
                        secids_to_try.append(alt_secid)

            # 东方财富日线数据API
            end_date = datetime.now().strftime("%Y%m%d")
            start_date = (datetime.now() - timedelta(days=days + 30)).strftime(
                "%Y%m%d"
            )  # 多取一些

            url = EAST_HISTORY

            headers = {
                "User-Agent": self.user_agent,
                "Referer": "http://quote.eastmoney.com/",
            }

            last_error = None
            for secid in secids_to_try:
                try:
                    params = east_params(secid, start_date, end_date, adjusted=True)

                    response = requests.get(
                        url, params=params, headers=headers, timeout=self.timeout
                    )
                    response.raise_for_status()

                    data_json = response.json()
                    if data_json.get("data") and data_json["data"].get("klines"):
                        klines = data_json["data"]["klines"]

                        data_list = []
                        for kline in klines:
                            items = kline.split(",")
                            if len(items) >= 11:
                                data_list.append(
                                    {
                                        "date": items[0],
                                        "open": float(items[1]),
                                        "close": float(items[2]),
                                        "high": float(items[3]),
                                        "low": float(items[4]),
                                        "volume": float(items[5]),
                                        "amount": float(items[6]),
                                        "amplitude": float(items[7])
                                        if items[7]
                                        else 0.0,
                                        "change_pct": float(items[8])
                                        if items[8]
                                        else 0.0,
                                        "change": float(items[9]) if items[9] else 0.0,
                                        "turnover": float(items[10])
                                        if len(items) > 10 and items[10]
                                        else 0.0,
                                    }
                                )

                        if data_list:
                            df = pd.DataFrame(data_list)
                            df["date"] = pd.to_datetime(df["date"])
                            df = df.sort_values("date")
                            logger.info(
                                f"从东方财富({secid})成功获取股票 {stock_code} 的 {len(df)} 条数据"
                            )
                            return df
                    else:
                        logger.debug(f"东方财富secid={secid} 返回空数据，尝试下一个")

                except Exception as e:
                    last_error = e
                    logger.debug(f"东方财富secid={secid} 请求失败: {e}，尝试下一个")
                    continue

            # 所有secid都失败了
            if last_error:
                logger.warning(
                    f"从东方财富获取股票 {stock_code} 数据失败(已尝试{len(secids_to_try)}个secid): {last_error}"
                )

        except Exception as e:
            logger.warning(f"从东方财富获取股票 {stock_code} 数据失败: {e}")

        # 如果API失败，返回空DataFrame（不生成模拟数据）
        logger.warning("东方财富API失败，不生成模拟数据")
        return pd.DataFrame()

    def _parse_eastmoney_web(self, stock_code, days):
        """
        解析东方财富网页获取数据（备用方案）
        """
        try:
            market = "SZ" if stock_code.startswith(("0", "3")) else "SH"
            url = f"http://quote.eastmoney.com/{market}{stock_code}.html"

            headers = {
                "User-Agent": self.user_agent,
                "Referer": f"http://quote.eastmoney.com/{market}{stock_code}.html",
            }

            response = requests.get(url, headers=headers, timeout=self.timeout)
            response.raise_for_status()

            soup = BeautifulSoup(response.text, "html.parser")

            # 尝试找到价格信息（简化版，实际需要更复杂的解析）
            # 这里只获取最新价格作为示例
            price_elem = soup.find("span", class_="price")
            if price_elem:
                current_price = float(price_elem.text)

                # 无法获取真实历史数据，返回空DataFrame（不生成模拟数据）
                logger.warning(
                    f"获取到股票 {stock_code} 当前价格 {current_price}，但无法获取真实历史数据"
                )
                return pd.DataFrame()

        except Exception as e:
            logger.warning(f"解析东方财富网页失败: {e}")

        return pd.DataFrame()

    def _fetch_from_sina(self, stock_code, days):
        """
        从新浪财经获取股票数据（使用历史数据API）
        只使用真实历史数据，不生成模拟数据
        """
        try:
            # 只尝试获取历史数据
            historical_data = self._fetch_historical_from_sina(stock_code, days)
            if historical_data is not None and not historical_data.empty:
                logger.info(
                    f"从新浪财经历史API成功获取股票 {stock_code} 的 {len(historical_data)} 条真实历史数据"
                )
                return historical_data
            else:
                logger.warning("新浪财经历史数据API返回空数据，跳过该数据源")
                return pd.DataFrame()

        except Exception as e:
            logger.warning(f"从新浪财经获取股票 {stock_code} 数据失败: {e}")
            return pd.DataFrame()

    def _fetch_historical_from_sina(self, stock_code, days):
        """
        从新浪财经历史数据API获取真实历史数据
        """
        try:
            market = (
                "sh"
                if stock_code.startswith("6") or stock_code.startswith("5")
                else "sz"
            )
            symbol = f"{market}{stock_code}"

            # 新浪财经历史数据API
            url = "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
            params = {
                "symbol": symbol,
                "scale": "240",  # 日线
                "datalen": str(days),  # 数据长度
            }

            headers = {
                "User-Agent": self.user_agent,
                "Referer": "http://finance.sina.com.cn/",
            }

            response = requests.get(
                url, params=params, headers=headers, timeout=self.timeout
            )
            response.raise_for_status()

            # 解析JSON数据
            data_list = response.json()

            if not data_list:
                logger.warning("新浪财经历史数据API返回空数据")
                return pd.DataFrame()

            # 转换为DataFrame
            records = []
            for item in data_list:
                record = {
                    "date": item["day"],
                    "open": float(item["open"]),
                    "close": float(item["close"]),
                    "high": float(item["high"]),
                    "low": float(item["low"]),
                    "volume": float(item["volume"]),
                    "amount": float(item["volume"])
                    * float(item["close"]),  # 估算成交额
                    "amplitude": (float(item["high"]) - float(item["low"]))
                    / float(item["open"])
                    * 100
                    if float(item["open"]) > 0
                    else 0.0,
                    "change_pct": 0.0,  # 稍后计算
                    "change": float(item["close"]) - float(item["open"]),
                    "turnover": 0.0,  # 新浪不提供换手率
                }
                records.append(record)

            df = pd.DataFrame(records)
            df["date"] = pd.to_datetime(df["date"])

            # 计算涨跌幅（基于前一日收盘价）
            if len(df) > 1:
                df["change_pct"] = df["close"].pct_change() * 100
                # 第一天的涨跌幅用当天变化计算
                if len(df) > 0:
                    df.loc[0, "change_pct"] = (
                        (df.loc[0, "close"] - df.loc[0, "open"])
                        / df.loc[0, "open"]
                        * 100
                    )

            # 按日期排序
            df = df.sort_values("date")

            # 获取股票名称（通过实时行情API提取简称）
            try:
                name_url = f"http://hq.sinajs.cn/list={market}{stock_code}"
                name_headers = {
                    "User-Agent": self.user_agent,
                    "Referer": "http://finance.sina.com.cn/",
                }
                name_resp = requests.get(name_url, headers=name_headers, timeout=5)
                name_resp.raise_for_status()
                name_match = re.search(r'="(.+)"', name_resp.text)
                if name_match:
                    name_items = name_match.group(1).split(",")
                    if name_items and name_items[0].strip():
                        df["stock_name"] = name_items[0].strip()
            except Exception as e:
                logger.debug(f"名称获取失败 (不影响数据): {e}")

            logger.info(
                f"从新浪财经历史API获取股票 {stock_code} 的 {len(df)} 条真实历史数据"
            )
            return df

        except Exception as e:
            logger.warning(f"从新浪财经历史数据API获取股票 {stock_code} 数据失败: {e}")
            return pd.DataFrame()

    def _fetch_realtime_from_sina(self, stock_code, days):
        """
        从新浪财经获取实时数据（备用方案）
        """
        try:
            market = "sz" if stock_code.startswith(("0", "3")) else "sh"
            url = f"http://hq.sinajs.cn/list={market}{stock_code}"

            headers = {
                "User-Agent": self.user_agent,
                "Referer": "http://finance.sina.com.cn/",
            }

            response = requests.get(url, headers=headers, timeout=self.timeout)
            response.raise_for_status()

            # 解析新浪财经格式
            content = response.text
            match = re.search(r'="(.+)"', content)
            if match:
                data_str = match.group(1)
                items = data_str.split(",")

                if len(items) >= 30:
                    # 最新数据
                    current_data = {
                        "date": datetime.now().strftime("%Y-%m-%d"),
                        "open": float(items[1]),
                        "close": float(items[3]),  # 当前价
                        "high": float(items[4]),
                        "low": float(items[5]),
                        "volume": float(items[8]),  # 成交量
                        "amount": float(items[9]),  # 成交额
                        "amplitude": (float(items[4]) - float(items[5]))
                        / float(items[1])
                        * 100
                        if float(items[1]) > 0
                        else 0.0,
                        "change_pct": (float(items[3]) - float(items[2]))
                        / float(items[2])
                        * 100
                        if float(items[2]) > 0
                        else 0.0,
                        "change": float(items[3]) - float(items[2]),
                        "turnover": 0.0,  # 新浪不直接提供换手率
                    }

                    # 获取历史数据（新浪历史数据API比较复杂，这里只返回最新数据）
                    df = pd.DataFrame([current_data])
                    df["date"] = pd.to_datetime(df["date"])
                    df["stock_name"] = items[0].strip()

                    # 无法获取真实历史数据，返回空DataFrame（不生成模拟数据）
                    logger.warning(
                        f"获取到股票 {stock_code} 当前数据，但无法获取真实历史数据，无法计算MA60"
                    )
            return pd.DataFrame()

        except Exception as e:
            logger.warning(f"从新浪财经实时数据获取股票 {stock_code} 数据失败: {e}")

        return pd.DataFrame()

    def _fetch_from_qq_international(self, stock_code, days):
        """
        从腾讯财经获取国际市场（美股/港股）数据

        Args:
            stock_code: 股票代码
            days: 历史天数

        Returns:
            pandas.DataFrame: 股票数据
        """
        try:
            market, qq_symbol, _, _, _ = self._normalize_stock_code(stock_code)

            # 第一步：获取实时数据
            url = f"http://qt.gtimg.cn/q={qq_symbol}"
            headers = {"User-Agent": self.user_agent}
            response = requests.get(url, headers=headers, timeout=self.timeout)
            response.raise_for_status()

            content = response.text
            if "=" not in content:
                logger.warning(f"腾讯财经国际实时数据格式异常: {content[:100]}")
                return pd.DataFrame()

            from ..data_hub.quotes import require_tencent_quote
            from .quote_time import parse_quote_time

            items = require_tencent_quote(content, qq_symbol, min_fields=38).fields
            stamp = parse_quote_time(items[30], stock_code, market=market)
            if stamp is None:
                return pd.DataFrame()

            current_data = {
                "date": stamp.date().isoformat(),
                "open": float(items[5]) if items[5] else 0.0,
                "close": float(items[3]) if items[3] else 0.0,
                "high": float(items[33]) if (len(items) > 33 and items[33]) else 0.0,
                "low": float(items[34]) if (len(items) > 34 and items[34]) else 0.0,
                "volume": float(items[6]) if items[6] else 0.0,
                "amount": float(items[37]) if (len(items) > 37 and items[37]) else 0.0,
                "amplitude": (float(items[33]) - float(items[34]))
                / float(items[5])
                * 100
                if (len(items) > 34 and items[5] and float(items[5]) > 0)
                else 0.0,
                "change_pct": float(items[32])
                if (len(items) > 32 and items[32])
                else 0.0,
                "change": float(items[31]) if (len(items) > 31 and items[31]) else 0.0,
                "turnover": 0.0,
            }

            # 提取股票名称（腾讯格式 items[1] 为股票简称）
            stock_name = (
                items[1].strip() if len(items) > 1 and items[1].strip() else stock_code
            )

            # This is one timestamped observation, never a historical series.
            records = [current_data]

            df = pd.DataFrame(records)
            df["date"] = pd.to_datetime(df["date"])
            df["stock_name"] = stock_name
            df = df.sort_values("date").reset_index(drop=True)

            # 计算涨跌幅
            if len(df) > 1:
                df["change_pct"] = df["close"].pct_change() * 100
                df.loc[0, "change_pct"] = current_data["change_pct"]

            logger.info(f"从腾讯财经国际版获取股票 {stock_code} 的 {len(df)} 条数据")
            return df

        except Exception as e:
            logger.warning(f"从腾讯财经国际版获取股票 {stock_code} 数据失败: {e}")
            return pd.DataFrame()

    def _fetch_from_yahoo(self, stock_code, days):
        """
        从雅虎财经获取股票数据（备用方案）

        Args:
            stock_code: 股票代码
            days: 历史天数

        Returns:
            pandas.DataFrame: 股票数据
        """
        try:
            # 使用新的代码标准化方法获取雅虎格式
            market, _, _, _, yahoo_symbol = self._normalize_stock_code(stock_code)

            # 雅虎财经API
            end_date = int(datetime.now().timestamp())
            start_date = int((datetime.now() - timedelta(days=days + 30)).timestamp())

            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}"
            params = {
                "period1": start_date,
                "period2": end_date,
                "interval": "1d",
                "events": "history",
            }
            headers = {
                "User-Agent": self.user_agent,
            }

            response = requests.get(
                url, params=params, headers=headers, timeout=self.timeout
            )
            response.raise_for_status()

            data = response.json()
            chart_data = data.get("chart", {}).get("result", [])

            if not chart_data:
                logger.warning(f"雅虎财经返回空数据: {yahoo_symbol}")
                return pd.DataFrame()

            quotes = chart_data[0].get("indicators", {}).get("quote", [{}])[0]
            timestamps = chart_data[0].get("timestamp", [])

            if not timestamps or not quotes:
                return pd.DataFrame()

            records = []
            for i, ts in enumerate(timestamps):
                date = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
                records.append(
                    {
                        "date": date,
                        "open": quotes.get("open", [])[i]
                        if i < len(quotes.get("open", []))
                        else None,
                        "close": quotes.get("close", [])[i]
                        if i < len(quotes.get("close", []))
                        else None,
                        "high": quotes.get("high", [])[i]
                        if i < len(quotes.get("high", []))
                        else None,
                        "low": quotes.get("low", [])[i]
                        if i < len(quotes.get("low", []))
                        else None,
                        "volume": quotes.get("volume", [])[i]
                        if i < len(quotes.get("volume", []))
                        else 0.0,
                        "amount": 0.0,
                        "amplitude": 0.0,
                        "change_pct": 0.0,
                        "change": 0.0,
                        "turnover": 0.0,
                    }
                )

            # 过滤无效数据
            valid_records = [r for r in records if r["close"] is not None]
            if not valid_records:
                return pd.DataFrame()

            df = pd.DataFrame(valid_records)
            df["date"] = pd.to_datetime(df["date"])
            df = df.sort_values("date").reset_index(drop=True)

            # 计算振幅和涨跌幅
            if len(df) > 1:
                df["amplitude"] = (df["high"] - df["low"]) / df["open"] * 100
                df["change_pct"] = df["close"].pct_change() * 100
                df["change"] = df["close"].diff()

            # 通过Yahoo search API获取股票名称（v7 quote已锁，search可正常使用）
            try:
                search_url = f"https://query1.finance.yahoo.com/v1/finance/search?q={yahoo_symbol}"
                search_resp = requests.get(
                    search_url, headers=headers, timeout=self.timeout
                )
                search_resp.raise_for_status()
                search_data = search_resp.json()
                quotes = search_data.get("quotes", [])
                if quotes:
                    stock_name = quotes[0].get(
                        "shortname", quotes[0].get("longname", "")
                    )
                    if stock_name:
                        df["stock_name"] = stock_name
            except Exception as e:
                logger.debug(f"名称获取失败 (不影响数据): {e}")

            logger.info(f"从雅虎财经获取股票 {stock_code} 的 {len(df)} 条数据")
            return df

        except Exception as e:
            logger.warning(f"从雅虎财经获取股票 {stock_code} 数据失败: {e}")
            return pd.DataFrame()

    def _fetch_from_sina_us(self, stock_code, days):
        """
        从新浪财经美股K线API获取历史数据

        接口：US_MinKService.getDailyK
        参数 symbol 直接使用原始股票代码（如 VOO, UPRO）
        返回完整历史数据，适合用作东方财富/雅虎的备用源

        Args:
            stock_code: 美股股票代码（如 VOO, UPRO, AAPL）
            days: 需要的天数（接口本身返回全部历史，此参数仅控制截取行数）

        Returns:
            pandas.DataFrame: 股票历史数据
        """
        try:
            # 去除可能的 US 前缀
            code = stock_code.upper().replace("US", "")

            url = (
                "http://stock.finance.sina.com.cn/usstock/"
                "api/json_v2.php/US_MinKService.getDailyK"
            )
            params = {
                "symbol": code,
                "type": "daily",
            }
            headers = {
                "User-Agent": self.user_agent,
                "Referer": "http://finance.sina.com.cn",
            }

            response = requests.get(
                url, params=params, headers=headers, timeout=self.timeout
            )
            response.raise_for_status()

            data_json = response.json()
            if not data_json or not isinstance(data_json, list):
                logger.warning(f"新浪美股K线API返回空数据: {code}")
                return pd.DataFrame()

            records = []
            for item in data_json:
                try:
                    records.append(
                        {
                            "date": item["d"],
                            "open": float(item["o"]),
                            "close": float(item["c"]),
                            "high": float(item["h"]),
                            "low": float(item["l"]),
                            "volume": int(float(item["v"])),
                            "amount": float(item["a"]) if item.get("a") else 0.0,
                        }
                    )
                except (KeyError, ValueError, TypeError) as parse_err:
                    logger.debug(f"解析新浪美股K线行失败: {parse_err}, item={item}")
                    continue

            if not records:
                logger.warning(f"新浪美股K线API无有效数据: {code}")
                return pd.DataFrame()

            df = pd.DataFrame(records)
            df["date"] = pd.to_datetime(df["date"])
            df = df.sort_values("date").reset_index(drop=True)

            # 只保留需要的天数（+30天确保有足够数据计算指标）
            if len(df) > days + 30:
                df = df.tail(days + 30).reset_index(drop=True)

            # 计算派生字段（与雅虎数据源一致）
            if len(df) > 1:
                df["amplitude"] = (df["high"] - df["low"]) / df["open"] * 100
                df["change_pct"] = df["close"].pct_change() * 100
                df["change"] = df["close"].diff()
            else:
                df["amplitude"] = 0.0
                df["change_pct"] = 0.0
                df["change"] = 0.0
            df["turnover"] = 0.0

            # 通过新浪实时行情获取股票名称
            try:
                name_url = f"http://hq.sinajs.cn/list=gb_{code.lower()}"
                name_resp = requests.get(
                    name_url,
                    headers={"Referer": "http://finance.sina.com.cn"},
                    timeout=self.timeout,
                )
                if name_resp.status_code == 200:
                    # 响应格式: var hq_str_gb_voo="名称,价格,..."
                    text = name_resp.text
                    if "=" in text:
                        quote_str = text.split("=", 1)[1].strip().strip('"').strip("'")
                        parts = quote_str.split(",")
                        if parts and parts[0]:
                            stock_name = parts[0].strip()
                            if stock_name:
                                df["stock_name"] = stock_name
            except Exception as e:
                logger.debug(f"名称获取失败 (不影响数据): {e}")

            logger.info(f"从新浪美股K线API获取股票 {stock_code} 的 {len(df)} 条数据")
            return df

        except Exception as e:
            logger.warning(f"从新浪美股K线API获取股票 {stock_code} 数据失败: {e}")
            return pd.DataFrame()

    def _fetch_from_sina_hk(self, stock_code, days):
        """
        从新浪财经获取港股历史数据

        接口：CN_MarketData.getKLineData（与A股历史API相同）
        参数 symbol 使用 hk 前缀（如 hk00883）
        返回完整历史数据，适合用作东方财富/雅虎的备用源

        Args:
            stock_code: 港股股票代码（如 00883, 01816）
            days: 需要的天数

        Returns:
            pandas.DataFrame: 股票历史数据
        """
        try:
            # 获取港股 symbol（hk + 5位数字代码）
            market, _, sina_symbol, _, _ = self._normalize_stock_code(stock_code)
            if market != "hk":
                logger.warning(f"非港股代码: {stock_code}")
                return pd.DataFrame()

            code = stock_code.replace("HK", "").replace("hk", "")

            # 新浪财经港股历史数据API（与A股同一接口，symbol不同）
            url = "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
            params = {
                "symbol": sina_symbol,  # 如 hk00883
                "scale": "240",  # 日线
                "datalen": str(days),
            }
            headers = {
                "User-Agent": self.user_agent,
                "Referer": "http://finance.sina.com.cn/",
            }

            response = requests.get(
                url, params=params, headers=headers, timeout=self.timeout
            )
            if response.status_code != 200:
                logger.warning(
                    f"新浪港股历史API返回状态码 {response.status_code}: {code}"
                )
                return pd.DataFrame()

            data_list = response.json()
            if not data_list or not isinstance(data_list, list):
                logger.warning(f"新浪港股历史API返回空数据: {code}")
                return pd.DataFrame()

            # 转换为DataFrame（格式与A股一致）
            records = []
            for item in data_list:
                try:
                    records.append(
                        {
                            "date": item["day"],
                            "open": float(item["open"]),
                            "close": float(item["close"]),
                            "high": float(item["high"]),
                            "low": float(item["low"]),
                            "volume": float(item["volume"]),
                            "amount": float(item["volume"])
                            * float(item["close"]),  # 估算成交额
                            "amplitude": (float(item["high"]) - float(item["low"]))
                            / float(item["open"])
                            * 100
                            if float(item["open"]) > 0
                            else 0.0,
                            "change_pct": 0.0,  # 稍后计算
                            "change": float(item["close"]) - float(item["open"]),
                            "turnover": 0.0,
                        }
                    )
                except (KeyError, ValueError, TypeError) as parse_err:
                    logger.debug(f"解析新浪港股K线行失败: {parse_err}, item={item}")
                    continue

            if not records:
                logger.warning(f"新浪港股历史API无有效数据: {code}")
                return pd.DataFrame()

            df = pd.DataFrame(records)
            df["date"] = pd.to_datetime(df["date"])

            # 计算涨跌幅
            if len(df) > 1:
                df["change_pct"] = df["close"].pct_change() * 100
                if len(df) > 0:
                    df.loc[0, "change_pct"] = (
                        (df.loc[0, "close"] - df.loc[0, "open"])
                        / df.loc[0, "open"]
                        * 100
                    )

            df = df.sort_values("date")

            # 通过新浪实时行情获取股票名称（港股 symbol 为 hk00883）
            try:
                name_url = f"http://hq.sinajs.cn/list={sina_symbol}"
                name_headers = {
                    "User-Agent": self.user_agent,
                    "Referer": "http://finance.sina.com.cn/",
                }
                name_resp = requests.get(name_url, headers=name_headers, timeout=5)
                name_resp.raise_for_status()
                name_match = re.search(r'="(.+)"', name_resp.text)
                if name_match:
                    name_items = name_match.group(1).split(",")
                    if name_items and name_items[0].strip():
                        df["stock_name"] = name_items[0].strip()
            except Exception as e:
                logger.debug(f"名称获取失败 (不影响数据): {e}")

            logger.info(f"从新浪港股历史API获取股票 {stock_code} 的 {len(df)} 条数据")
            return df

        except Exception as e:
            logger.warning(f"从新浪港股历史API获取股票 {stock_code} 数据失败: {e}")
            return pd.DataFrame()

    def _fetch_from_qq(self, stock_code, days):
        """
        从腾讯财经获取股票数据
        只使用真实历史数据，不生成模拟数据
        """
        try:
            # 只尝试获取历史数据
            historical_data = self._fetch_historical_from_qq(stock_code, days)
            if historical_data is not None and not historical_data.empty:
                logger.info(
                    f"从腾讯财经历史API成功获取股票 {stock_code} 的 {len(historical_data)} 条真实历史数据"
                )
                return historical_data
            else:
                logger.warning("腾讯财经历史数据API返回空数据，跳过该数据源")
                return pd.DataFrame()

        except Exception as e:
            logger.warning(f"从腾讯财经获取股票 {stock_code} 数据失败: {e}")
            return pd.DataFrame()

    def _qq_kline_windows(
        self, url: str, headers: dict, symbol: str, days: int, *, raw: bool = False
    ) -> list[list]:
        """按日历窗口分页拉取腾讯历史 K 线，返回合并后的原始行列表。

        腾讯单次请求最多返回约 600-1000 根 K 线；超过上限时接口返回
        ``{"code":0,"msg":"param error","data":[]}``（data 为 list），
        因此大 lookback从今天起按 2 个日历年的窗口
        逐段回退请求，窗口内交易日约 480-500 根，稳低于接口上限。
        qfq 复权锚定最新数据（实测不同窗口结束日价格完全一致），
        窗口拼接不会产生价格断层。
        """
        window_days = 730  # 2 个日历年的交易日约 500 根，低于单次上限
        end = datetime.now()
        earliest = end - timedelta(days=days * 2)  # 日历日上限（交易日约 0.7 倍）
        chunks: list[list] = []
        while len(chunks) == 0 or (
            sum(len(chunk) for chunk in chunks) < days and end > earliest
        ):
            start = end - timedelta(days=window_days)
            params = kline_params(
                symbol, "day", 800, start.date(), end.date(), "" if raw else "qfq"
            )
            try:
                response = requests.get(
                    url,
                    params=params if raw else {**params, "_var": "kline_day"},
                    headers=headers,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                content = response.text
                data = json.loads(content.removeprefix("kline_day="))
                # Some unadjusted instruments return day even for a qfq request.
                # This crawler reads daily prices, never certifies a total return.
                series = data.get("data") or {}
                quote = series.get(symbol) if isinstance(series, dict) else None
                adjustment = "qfq" if not raw and quote and quote.get("qfqday") else ""
                kline_data = tencent_rows(data, symbol, "day", adjustment)
                if not kline_data:
                    break
                chunks.append(list(kline_data))
            except Exception as exc:
                logger.warning(
                    f"腾讯分页拉取 {symbol} 失败 ({start:%Y-%m-%d}~{end:%Y-%m-%d}): {exc}"
                )
                break
            end = start - timedelta(days=1)

        merged: list[list] = []
        seen: set[str] = set()
        for chunk in reversed(chunks):
            for row in chunk:
                if len(row) >= 1 and row[0] not in seen:
                    seen.add(row[0])
                    merged.append(row)
        return merged

    def _fetch_historical_from_qq(self, stock_code, days):
        """
        从腾讯财经历史数据API获取真实历史数据
        支持 A 股（sh/sz 前缀）和港股（hk 前缀）
        """
        try:
            if self._detect_market(stock_code) not in ("hk", "a_share"):
                return pd.DataFrame()
            symbol = tencent_symbol(str(stock_code))
            url = ADJUSTED_KLINE
            headers = {"User-Agent": self.user_agent, "Referer": "https://gu.qq.com/"}

            # 腾讯单次最多返回约 600-1000 根 K 线；超出上限会返回
            # {"code":0,"msg":"param error","data":[]}（data 为 list），
            # 大 lookback必须按日历窗口分页拉取后合并。
            # qfq 复权锚定最新数据（实测跨窗口价格一致），拼接不会产生断层。
            rows = self._qq_kline_windows(url, headers, symbol, days)
            # Only the report crawler accepts ordinary OHLC. Retry the entire
            # history, never append raw bars to an adjusted series. Corporate
            # action and valuation paths keep their own adjustment requirements.
            from ..instruments.classifier import classify_instrument
            from ..instruments.models import InstrumentType

            if not rows and classify_instrument(str(stock_code)) == InstrumentType.EQUITY:
                rows = self._qq_kline_windows(
                    KLINE,
                    headers,
                    symbol,
                    days,
                    raw=True,
                )
                if rows:
                    logger.info("%s 使用腾讯未复权日线", symbol)
            if not rows:
                logger.warning("腾讯财经历史数据API返回数据格式异常")
                return pd.DataFrame()

            records = []
            for item in rows:
                # 每个item格式: ["2025-08-29","7.379","7.429","7.439","7.359","1237045.000"]
                # 可能还有额外字段，我们只取前6个
                if len(item) >= 5:
                    record = {
                        "date": item[0],
                        "open": float(item[1]),
                        "close": float(item[2]),
                        "high": float(item[3]),
                        "low": float(item[4]),
                        "volume": float(item[5]) if len(item) > 5 else 0.0,
                        "amount": 0.0,  # 腾讯不直接提供成交额
                        "amplitude": (float(item[3]) - float(item[4]))
                        / float(item[1])
                        * 100
                        if float(item[1]) > 0
                        else 0.0,
                        "change_pct": 0.0,  # 稍后计算
                        "change": float(item[2]) - float(item[1]),
                        "turnover": 0.0,  # 腾讯不直接提供换手率
                    }
                    records.append(record)

            df = pd.DataFrame(records)
            df["date"] = pd.to_datetime(df["date"])

            # 计算涨跌幅（基于前一日收盘价）
            if len(df) > 1:
                df["change_pct"] = df["close"].pct_change() * 100
                if len(df) > 0:
                    df.loc[0, "change_pct"] = (
                        (df.loc[0, "close"] - df.loc[0, "open"])
                        / df.loc[0, "open"]
                        * 100
                    )

            df = df.sort_values("date")
            df = df.drop_duplicates(subset="date", keep="last")
            if len(df) > days:
                df = df.tail(days)

            # 获取股票名称（通过QQ实时行情API提取简称）
            try:
                name_url = f"http://qt.gtimg.cn/q={symbol}"
                name_resp = requests.get(name_url, headers=headers, timeout=5)
                name_items = name_resp.text.split("~")
                if len(name_items) > 1 and name_items[1].strip():
                    df["stock_name"] = name_items[1].strip()
            except Exception as e:
                logger.debug(f"名称获取失败 (不影响数据): {e}")

            logger.info(
                f"从腾讯财经历史API获取股票 {stock_code} 的 {len(df)} 条真实历史数据"
            )
            return df

        except json.JSONDecodeError as e:
            logger.warning(f"解析腾讯财经历史数据JSON失败: {e}")
            return pd.DataFrame()
        except Exception as e:
            logger.warning(f"从腾讯财经历史数据API获取股票 {stock_code} 数据失败: {e}")
            return pd.DataFrame()

    def _sgx_source(self):
        from ..platform_composition import collection_expiry
        from .sgx import SGXSource

        return SGXSource(
            self.config, timeout=self.timeout,
            cache_until=lambda observed: collection_expiry(self.config, observed),
        )

    def _fetch_from_sgx(self, stock_code, days=120):
        symbol = self._normalize_stock_code(stock_code, market="sg")[-1]
        return self._sgx_source().history(symbol, days)

    def fetch_realtime_quote(self, stock_code):
        """Keep a single source for all fields. Only US quotes have a Sina retry."""
        import time
        from pathlib import Path

        from ..core.report_quotes import assess_quote
        from ..data_hub.quotes import fetch_sina_us
        from ..platform_composition import authority_for

        deadline = time.monotonic() + self.timeout
        quote = self._primary_quote(stock_code)
        if not stock_code or self._detect_market(stock_code) != "us":
            return quote
        check = assess_quote(stock_code, quote, datetime.now(timezone.utc))
        if check["quote_status"] != "unavailable":
            return quote
        reason = check["quote_reason"]
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("美股行情查询已超时")
            alternate = fetch_sina_us(
                str(stock_code),
                authority=authority_for(
                    Path(__file__).resolve().parents[2], self.config
                ),
                http=requests,
                timeout=min(remaining, 10),
                agent=self.user_agent,
            )
            check = assess_quote(stock_code, alternate, datetime.now(timezone.utc))
            if check["quote_status"] == "unavailable":
                raise ValueError(check["quote_reason"])
            logger.warning(
                "%s 腾讯行情不可用（%s），改用新浪整条报价", stock_code, reason
            )
            return {**alternate, "fallback_reason": reason}
        except (
            ValueError,
            TimeoutError,
            RuntimeError,
            OSError,
            requests.RequestException,
        ) as exc:
            logger.warning(
                "%s 腾讯行情不可用（%s），新浪报价也不可用（%s）",
                stock_code,
                reason,
                exc,
            )
            return None

    def _primary_quote(self, stock_code):
        try:
            raw_market, qq_symbol, _, _, _ = self._normalize_stock_code(stock_code)
            if raw_market == "sg":
                symbol = self._normalize_stock_code(stock_code, market="sg")[-1]
                return self._sgx_source().quote(symbol)
            # The ordinary HK stream can still show the morning close after
            # trading resumes. Request both streams in a single admitted call.
            url = (
                f"https://qt.gtimg.cn/q=r_{qq_symbol},{qq_symbol}"
                if raw_market == "hk"
                else f"http://qt.gtimg.cn/q={qq_symbol}"
            )

            headers = {"User-Agent": self.user_agent}
            from pathlib import Path

            from ..data_hub.quotes import fetch_tencent
            from ..platform_composition import authority_for

            response = fetch_tencent(
                requests.get,
                url,
                authority=authority_for(
                    Path(__file__).resolve().parents[2], self.config
                ),
                headers=headers,
                timeout=10,
            )
            response.raise_for_status()

            from ..data_hub.quotes import require_tencent_quote

            quote = (
                _hk_quote(response, qq_symbol, datetime.now(timezone.utc))
                if raw_market == "hk"
                else require_tencent_quote(response, qq_symbol, min_fields=40)
            )
            items = quote.fields

            if raw_market == "us" and any(mark in str(stock_code) for mark in ".-"):
                returned = items[2].strip().upper()
                expected = str(stock_code).strip().upper().replace(".", "-")
                identities = {returned.replace(".", "-")}
                head, separator, suffix = returned.rpartition(".")
                if separator and suffix in {"N", "O", "OQ", "A", "P", "K", "B", "Z"}:
                    identities.add(head.replace(".", "-"))
                if expected not in identities:
                    raise ValueError("quote security identity mismatch")

            if len(items) < 40:
                logger.warning(
                    f"QQ 实时行情 {stock_code} 返回字段不足 (len={len(items)})"
                )
                return None

            # 字段映射（腾讯实时行情 API ~ 分隔）：
            #   [1]=名称 [3]=现价 [4]=昨收 [5]=今开
            #   [6]=成交量 [30]=时间戳 [31]=涨跌额 [32]=涨跌幅%
            #   [33]=最高 [34]=最低 [37]=成交额 [38]=换手率 [43]=振幅

            from .quote_time import parse_quote_time

            quote_time = parse_quote_time(items[30], str(stock_code), market=raw_market)
            if quote_time is None:
                logger.warning("QQ 实时行情 %s 缺少有效源时间戳", stock_code)
                return None

            result = {
                "date": quote_time.date().isoformat(),
                "quote_time": quote_time.isoformat(),
                "source": "tencent",
                "stock_code": str(stock_code),
                "prev_close": _safe_float(items[4]),
                "open": _safe_float(items[5]),
                "close": _safe_float(items[3]),
                "high": _safe_float(items[33]),
                "low": _safe_float(items[34]),
                "volume": _safe_float(items[6]),
                "amount": _safe_float(items[37]),
                "change_pct": _safe_float(items[32]),
                "change": _safe_float(items[31]),
                "turnover": _safe_float(items[38]),
                "name": items[1] if items[1] else stock_code,
                "time": items[30] if len(items) > 30 else "",
            }
            # A fresh timestamp can be a zero-trade bulletin. Missing
            # fields are not evidence of zero: check the original wire values.
            if raw_market == "a_share" and all(
                quote.number(i) == 0 for i in (5, 6, 33, 34, 37)
            ):
                result["no_trade"] = True
            if raw_market == "hk":
                result["source_symbol"] = quote.symbol
                if quote.symbol == qq_symbol:
                    result["timestamp_kind"] = "delayed_market_snapshot"
            if raw_market == "us" and any(mark in str(stock_code) for mark in ".-"):
                result["stock_code"] = stock_code

            if result["close"] is None or result["close"] == 0:
                logger.warning(f"QQ 实时行情 {stock_code} close 无效")
                return None

            logger.debug(f"QQ 实时行情 {stock_code}: close={result['close']:.2f}")
            return result

        except Exception as e:
            logger.warning(f"QQ 实时行情 {stock_code} 失败: {e}")
            return None

    def fetch_dividend_data(self, stock_code):
        """
        获取股票分红数据（从公开财报或利润分配公告扒取）

        Args:
            stock_code: 股票代码

        Returns:
            dict: 包含分红数据的字典，键包括：
                - dividend_per_share: 最近一年每股分红（元）
                - dividend_yield: 当前股息率（%）（由data_fetcher计算）
                - last_dividend_date: 最近分红日期
                - dividend_history: 历史分红列表
        """
        stock_code = str(stock_code)
        logger.info(f"尝试获取股票 {stock_code} 的分红数据")

        # 尝试多个数据源
        data_sources = [
            self._fetch_dividend_from_sina,
            self._fetch_dividend_from_eastmoney,
        ]

        for source_func in data_sources:
            try:
                logger.info(
                    f"尝试从 {source_func.__name__} 获取股票 {stock_code} 分红数据"
                )
                dividend_data = source_func(stock_code)
                if (
                    dividend_data
                    and dividend_data.get("dividend_per_share") is not None
                ):
                    logger.info(
                        f"从 {source_func.__name__} 成功获取股票 {stock_code} 分红数据"
                    )
                    return dividend_data
            except Exception as e:
                logger.warning(
                    f"从 {source_func.__name__} 获取股票 {stock_code} 分红数据失败: {e}"
                )
                continue

        logger.warning(f"所有数据源都失败，无法获取股票 {stock_code} 分红数据")
        return None

    def fetch_valuation_data(self, stock_code):
        """
        获取股票估值指标数据（PE, PB）
        多源降级: QQ 实时 → Yahoo 估值

        Args:
            stock_code: 股票代码

        Returns:
            dict: {'pe_ratio': float|None, 'pb_ratio': float|None}
        """
        stock_code = str(stock_code)
        logger.info(f"尝试获取股票 {stock_code} 的估值指标数据")

        if stock_code.upper().endswith((".SI", "-SI")):
            from .sgx import REIT_OVERVIEW, ZONE, reit_multiple, reit_quote_sessions

            result = {"pe_ratio": None, "pb_ratio": None}
            code = stock_code.upper().replace("-SI", ".SI")
            try:
                now = datetime.now(ZONE)
                sessions = reit_quote_sessions(code, now)
                if getattr(self, "_reit_session", None) != sessions:
                    response = requests.get(REIT_OVERVIEW, timeout=self.timeout)
                    response.raise_for_status()
                    self._reit_overview = response.text
                    self._reit_session = sessions
                result.update(reit_multiple(self._reit_overview, code[:-3], *sessions))
            except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
                logger.warning("%s P/NAV 不可用: %s", code, type(exc).__name__)
            return result

        # ── 源 1: QQ 实时行情 ──
        def fetch_from_qq(code):
            """从腾讯实时行情获取 PE/PB，按市场解释字段。"""
            for attempt in range(2):
                try:
                    market, qq_symbol, _, _, _ = self._normalize_stock_code(code)
                    url = f"http://qt.gtimg.cn/q={qq_symbol}"
                    headers = {"User-Agent": self.user_agent}
                    response = requests.get(url, headers=headers, timeout=self.timeout)
                    response.raise_for_status()
                    content = response.text
                    if "=" in content:
                        data_str = content.split("=")[1].strip('";')
                        items = data_str.split("~")
                        if len(items) > 46:
                            pe = _safe_float(items[39])
                            # QQ valuation positions differ by market.  Field
                            # 46 is A-share PB, while HK and US expose PB at
                            # 58 and 51 respectively.
                            pb_index = {
                                "a_share": 46,
                                "hk": 58,
                                "us": 51,
                            }.get(market)
                            pb = (
                                _safe_float(items[pb_index])
                                if pb_index is not None and len(items) > pb_index
                                else None
                            )
                            if pe is not None and (pe <= 0 or pe > 1000):
                                raise ValueError(f"{stock_code} PE={pe} 超出合理范围")
                            if pb is not None and (pb <= 0 or pb > 50):
                                raise ValueError(f"{stock_code} PB={pb} 超出合理范围")
                            return {"pe_ratio": pe, "pb_ratio": pb}
                except Exception as e:
                    if attempt == 0:
                        import time

                        time.sleep(0.5)
                        continue
                    logger.info(f"QQ 估值 {code} 失败: {e}")
                if attempt == 0:
                    import time

                    time.sleep(0.5)
            return None

        # Yahoo quoteSummary currently requires a cookie/crumb and the old
        # implementation read PE/PB from the wrong ``price`` module.  The
        # instrument audit derives fallback valuation from financial
        # statements instead of returning misparsed values here.
        try:
            valuation_data = fetch_from_qq(stock_code)
        except Exception as e:
            logger.warning(f"估值: fetch_from_qq {stock_code} 失败: {e}")
            valuation_data = None
        # Known equity ETFs resolve through their tracked index constituents.
        # This happens after the cheap direct lookup so an unexpected direct
        # exchange field can never be mistaken for an ETF company multiple.
        if self._etf_valuation_resolver.supports(stock_code):
            resolved = self._etf_valuation_resolver.resolve(stock_code)
            # A fund's own quote cannot replace its benchmark's PE/PB.
            return resolved or {"pe_ratio": None, "pb_ratio": None}
        if valuation_data and any(valuation_data.values()):
            return {
                "pe_ratio": valuation_data.get("pe_ratio"),
                "pb_ratio": valuation_data.get("pb_ratio"),
            }
        logger.warning(f"估值: QQ无有效字段 {stock_code}")
        return {"pe_ratio": None, "pb_ratio": None}

    def _fetch_dividend_from_sina(self, stock_code):
        """
        从新浪财经获取分红数据

        Args:
            stock_code: 股票代码

        Returns:
            dict: 分红数据
        """
        try:
            # 新浪财经分红页面
            market = "sh" if stock_code.startswith(("6", "5")) else "sz"
            url = f"http://vip.stock.finance.sina.com.cn/corp/go.php/vISSUE_ShareBonus/stockid/{stock_code}.phtml"

            headers = {
                "User-Agent": self.user_agent,
                "Referer": f"http://finance.sina.com.cn/realstock/company/{market}{stock_code}/nc.shtml",
            }

            response = requests.get(url, headers=headers, timeout=self.timeout)
            response.encoding = "gb2312"  # 新浪页面使用gb2312编码

            if response.status_code != 200:
                logger.warning(f"新浪财经分红页面请求失败: {response.status_code}")
                return None

            # 解析HTML，查找分红表格
            soup = BeautifulSoup(response.text, "html.parser")

            # 查找所有表格
            tables = soup.find_all("table")

            dividend_history = []
            latest_dividend = None
            latest_date = None

            # 寻找分红表格 - 首先尝试通过ID查找
            dividend_table = soup.find("table", id="sharebonus_1")
            if not dividend_table:
                # 回退到旧方法：寻找包含"分红"和"派息"文本的表格
                for table in tables:
                    table_text = table.get_text()
                    if "分红" in table_text and "派息" in table_text:
                        dividend_table = table
                        break

            if not dividend_table:
                logger.warning(f"未在新浪财经页面找到股票 {stock_code} 的分红表格")
                return None

            # 解析表格行
            rows = dividend_table.find_all("tr")

            # 寻找表头行（包含"送股"、"转增"、"派息"等关键词）
            header_row_index = -1
            for i, row in enumerate(rows):
                row_text = row.get_text()
                if "派息" in row_text and ("送股" in row_text or "转增" in row_text):
                    header_row_index = i
                    break

            if header_row_index < 0:
                logger.warning("未找到分红表格的表头行")
                return None

            # 解析数据行（表头行之后的行）
            for i in range(header_row_index + 1, len(rows)):
                row = rows[i]
                cols = row.find_all("td")
                if len(cols) >= 4:
                    try:
                        # 列结构：日期, 送股, 转增, 派息(税前), 状态, 除权除息日, 股权登记日, ...
                        date = cols[0].text.strip()
                        stock_div = cols[1].text.strip()
                        cap_div = cols[2].text.strip()
                        cash_div_per_10 = cols[3].text.strip()

                        # 跳过没有现金分红的数据
                        if not cash_div_per_10 or cash_div_per_10 == "--":
                            continue

                        # 转换现金分红（从每10股到每股）
                        try:
                            cash_div_per_10_float = float(cash_div_per_10)
                            dividend_per_share = cash_div_per_10_float / 10.0

                            dividend_info = {
                                "date": date,
                                "stock_dividend": stock_div,
                                "capitalization": cap_div,
                                "cash_dividend_per_10": cash_div_per_10_float,
                                "dividend_per_share": dividend_per_share,
                                "scheme": f"10派{cash_div_per_10_float}元",
                                "dividend_per_10": cash_div_per_10_float,
                            }

                            dividend_history.append(dividend_info)

                            # 更新最新分红
                            if not latest_dividend or date > latest_date:
                                latest_dividend = dividend_per_share
                                latest_date = date

                        except ValueError as e:
                            logger.debug(
                                f"解析分红数值失败: {cash_div_per_10}, 错误: {e}"
                            )
                            continue

                    except Exception as e:
                        logger.debug(f"解析行 {i} 失败: {e}")
                        continue

            if latest_dividend:
                # 计算过去365天的分红总和
                one_year_ago = datetime.now() - timedelta(days=365)
                annual_dividend_sum = 0.0

                for dividend_info in dividend_history:
                    try:
                        # 解析分红日期，尝试多种格式
                        date_str = dividend_info.get("date")
                        if not date_str:
                            continue

                        # 尝试常见日期格式
                        dividend_date = None
                        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d", "%Y年%m月%d日"):
                            try:
                                dividend_date = datetime.strptime(date_str, fmt)
                                break
                            except ValueError:
                                continue

                        if dividend_date is None:
                            logger.debug(f"无法解析分红日期格式: {date_str}")
                            continue

                        # 检查是否在过去365天内
                        if dividend_date >= one_year_ago:
                            annual_dividend_sum += dividend_info.get(
                                "dividend_per_share", 0.0
                            )

                    except Exception as e:
                        logger.debug(f"处理分红记录时出错: {e}")
                        continue

                # 使用年度分红总和作为dividend_per_share（符合"最近一年每股分红"定义）
                dividend_per_share = (
                    annual_dividend_sum if annual_dividend_sum > 0 else None
                )

                logger.info(
                    f"从新浪财经成功获取股票 {stock_code} 的分红数据: 年度总和={annual_dividend_sum:.4f}元/股, 最新单次={latest_dividend:.4f}元/股 (日期: {latest_date})"
                )
                return {
                    "dividend_per_share": dividend_per_share,
                    "last_dividend_date": latest_date,
                    "dividend_history": dividend_history,
                    "latest_dividend": latest_dividend,  # 保留最新单次分红供参考
                }
            else:
                logger.warning(f"未在新浪财经页面找到股票 {stock_code} 的分红数据")
                return None

        except Exception as e:
            logger.warning(f"从新浪财经获取分红数据失败: {e}")
            return None

    def _fetch_dividend_from_eastmoney(self, stock_code):
        """
        从东方财富获取分红数据

        Args:
            stock_code: 股票代码

        Returns:
            dict: 分红数据
        """
        try:
            # 东方财富分红API
            market = "0" if stock_code.startswith(("0", "3")) else "1"
            url = "http://f10.eastmoney.com/BonusFinancingAjax/CompanyBonusDetail"
            params = {
                "code": f"{market}.{stock_code}",
                "type": "1",  # 分红类型
            }

            headers = {
                "User-Agent": self.user_agent,
                "Referer": f"http://f10.eastmoney.com/f10_v2/CashDividend.aspx?code={market}.{stock_code}",
            }

            response = requests.get(
                url, params=params, headers=headers, timeout=self.timeout
            )

            if response.status_code != 200:
                logger.warning(f"东方财富分红API请求失败: {response.status_code}")
                return

            # 尝试解析响应（可能是JSON格式）
            try:
                data = response.json()
                # 东方财富API返回格式可能变化，需要根据实际响应调整
                logger.debug(f"东方财富分红API响应: {data}")

                # 这里需要根据实际API响应解析分红数据
                # 暂时返回None，需要进一步分析API格式
                logger.info(
                    "东方财富分红API返回数据，但解析逻辑需要根据实际API格式实现"
                )
                return

            except Exception as e:
                logger.warning(f"解析东方财富分红API响应失败: {e}")
                return

        except Exception as e:
            logger.warning(f"从东方财富获取分红数据失败: {e}")
            return

    def fetch_placement_data(self, stock_code):
        """获取最近一次定向增发(定增)数据。

        数据源：东方财富 RPT_SEO_DETAIL 报表。
        仅对 A 股（6位纯数字）有效，其余返回 None。

        Returns:
            dict | None: {
                "issue_num": 定增数量(股),
                "issue_price": 定增价格(元),
                "share_after": 发行后总股本(股),
                "pct_of_total": 占发行后总股本(%),
                "listing_date": 上市日期(YYYY-MM-DD),
                "lockin_period": 锁定期文本(如 "3年"),
                "unlock_date": 解禁日期(YYYY-MM-DD) 或 None,
                "issue_object": 认购方,
                "is_locked": 是否仍在锁定期,
            }
        """
        code = str(stock_code).strip()
        if not (code.isdigit() and len(code) == 6):
            return None  # 仅 A 股

        try:
            url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
            params = {
                "reportName": "RPT_SEO_DETAIL",
                "columns": "ALL",
                "filter": f'(SECURITY_CODE="{code}")',
                "pageSize": "10",
                "source": "WEB",
                "client": "WEB",
            }
            headers = {
                "User-Agent": self.user_agent,
                "Referer": "https://data.eastmoney.com/",
            }
            resp = requests.get(
                url, params=params, headers=headers, timeout=self.timeout
            )
            if resp.status_code != 200:
                logger.warning(f"东方财富定增API请求失败: {resp.status_code}")
                return None

            data = resp.json()
            if not data.get("success"):
                logger.debug(f"东方财富定增API无数据 {code}: {data.get('message')}")
                return None
            result = data.get("result") or {}
            rows = result.get("data") or []
            if not rows:
                logger.debug(f"股票 {code} 无定增记录")
                return None

            # 选最近一次：按上市日期(或发行日期)降序取第一条
            def _row_date(r):
                return r.get("ISSUE_LISTING_DATE") or r.get("ISSUE_DATE") or ""

            rows.sort(key=_row_date, reverse=True)
            row = rows[0]

            return self._parse_placement_row(row)

        except Exception as e:
            logger.warning(f"从东方财富获取定增数据失败 {code}: {e}")
            return None

    def _parse_placement_row(self, row: dict):
        """解析东方财富定增记录行，计算占比 + 解禁日期。"""
        from datetime import datetime as _dt

        def _num(key):
            v = row.get(key)
            try:
                return float(v) if v is not None else None
            except (ValueError, TypeError):
                return None

        def _date(key):
            v = row.get(key)
            if not v:
                return None
            return str(v)[:10]  # "2026-03-16 00:00:00" -> "2026-03-16"

        issue_num = _num("ISSUE_NUM")
        issue_price = _num("ISSUE_PRICE")
        share_after = _num("ISSUE_SHARE_AFTER")
        listing_date = _date("ISSUE_LISTING_DATE") or _date("ISSUE_DATE")
        lockin = row.get("LOCKIN_PERIOD")
        issue_object = row.get("ISSUE_OBJECT")

        # 占发行后总股本
        pct_of_total = None
        if issue_num and share_after and share_after > 0:
            pct_of_total = round(issue_num / share_after * 100, 2)

        # 解禁日期 = 上市日期 + 锁定期(年)
        unlock_date = None
        is_locked = None
        if listing_date and lockin:
            years = self._parse_lockin_years(lockin)
            if years is not None:
                try:
                    d = _dt.strptime(listing_date, "%Y-%m-%d")
                    # 解禁 = 上市日 + 年数（近似按 365 天/年）
                    unlock = (
                        d.replace(year=d.year + int(years))
                        if years == int(years)
                        else d + timedelta(days=int(years * 365))
                    )
                    unlock_date = unlock.strftime("%Y-%m-%d")
                    is_locked = _dt.now() < unlock
                except (OverflowError, TypeError, ValueError) as exc:
                    logger.debug(
                        "Unable to derive placement unlock date from %s / %s: %s",
                        listing_date,
                        lockin,
                        exc,
                    )

        return {
            "issue_num": issue_num,
            "issue_price": issue_price,
            "share_after": share_after,
            "pct_of_total": pct_of_total,
            "listing_date": listing_date,
            "lockin_period": lockin,
            "unlock_date": unlock_date,
            "issue_object": issue_object,
            "is_locked": is_locked,
        }

    @staticmethod
    def _parse_lockin_years(text):
        """解析锁定期文本为年数。'3年'→3, '18个月'→1.5, '6个月'→0.5。"""
        if not text:
            return None
        s = str(text)
        m = re.search(r"([\d.]+)\s*年", s)
        if m:
            return float(m.group(1))
        m = re.search(r"([\d.]+)\s*个?月", s)
        if m:
            return float(m.group(1)) / 12.0
        return None


# End of file

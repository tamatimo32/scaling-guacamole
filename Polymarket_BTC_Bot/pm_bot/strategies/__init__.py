"""Pluggable strategy & quantitative math modules for Polymarket BTC 5-min trading."""

from pm_bot.strategies.base import BaseStrategy, create_strategy
from pm_bot.strategies.classic_late_entry import ClassicLateEntryStrategy
from pm_bot.strategies.quant_pdf_strategy import QuantPdfStrategy

__all__ = [
    "BaseStrategy",
    "ClassicLateEntryStrategy",
    "QuantPdfStrategy",
    "create_strategy",
]

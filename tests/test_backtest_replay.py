import unittest
from decimal import Decimal
from mexc_beast.market.candles import Candle
from mexc_beast.research.backtest import ReplayConfig, ReplayError, ReplaySignal, run_replay, walk_forward_replay
START = 1_800_000_000

def bars(closes, opens=None):
    opens = opens or closes
    return [Candle('BTC_USDT', 'Min1', START+i*60, Decimal(str(opens[i])), Decimal(str(max(opens[i],closes[i])+1)), Decimal(str(min(opens[i],closes[i])-1)), Decimal(str(closes[i])), Decimal('100')) for i in range(len(closes))]

class BacktestReplayTests(unittest.TestCase):
    def test_entry_executes_on_next_bar_open_not_signal_close(self):
        candles=bars([100,100,100],[100,101,100]); sig=ReplaySignal(candles[0].close_timestamp,'LONG',90); report=run_replay(candles,[sig]); self.assertEqual(report.trades[0].entry_timestamp,candles[1].timestamp); self.assertGreater(report.trades[0].entry_price,candles[1].open); self.assertLess(report.net_pnl,Decimal('0'))
    def test_emergency_loss_exits_on_following_bar_open(self):
        candles=bars([100,96,95],[100,100,94]); report=run_replay(candles,[ReplaySignal(candles[0].close_timestamp,'LONG',90)]); self.assertEqual(report.trades[0].exit_reason,'EMERGENCY_LOSS_LIMIT'); self.assertEqual(report.trades[0].exit_timestamp,candles[2].timestamp)
    def test_trailing_profit_retrace_exit(self):
        candles=bars([100,103,102,101],[100,100,103,101.5]); report=run_replay(candles,[ReplaySignal(candles[0].close_timestamp,'LONG',90)]); self.assertEqual(report.trades[0].exit_reason,'TRAILING_PROFIT_RETRACE'); self.assertEqual(report.trades[0].exit_timestamp,candles[3].timestamp)
    def test_max_holding_bars_exit(self):
        candles=bars([100,100,100],[100,100,101]); report=run_replay(candles,[ReplaySignal(candles[0].close_timestamp,'LONG',90)],config=ReplayConfig(max_holding_bars=1)); self.assertEqual(report.trades[0].exit_reason,'MAX_HOLDING_BARS'); self.assertEqual(report.trades[0].exit_timestamp,candles[2].timestamp)
    def test_candle_gap_is_rejected(self):
        candles=bars([100,100,100]); broken=[candles[0],candles[2]]
        with self.assertRaisesRegex(ReplayError,'GAP_OR_DUPLICATE'): run_replay(broken,[])
    def test_signal_must_match_closed_candle_timestamp(self):
        candles=bars([100,100,100])
        with self.assertRaisesRegex(ReplayError,'signal timestamp'): run_replay(candles,[ReplaySignal(candles[0].timestamp,'LONG',90)])
    def test_walk_forward_uses_non_overlapping_chronological_folds(self):
        candles=bars([100]*8); signals=[ReplaySignal(c.close_timestamp,'LONG',90) for c in candles[::2]]; result=walk_forward_replay(candles,signals,folds=2); self.assertEqual(len(result.folds),2); self.assertEqual(result.total_trades,sum(len(f.trades) for f in result.folds))
    def test_walk_forward_rejects_too_many_folds(self):
        with self.assertRaises(ReplayError): walk_forward_replay(bars([100,100,100]),[],folds=2)

if __name__=='__main__': unittest.main()

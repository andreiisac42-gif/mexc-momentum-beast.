import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from mexc_beast.market.order_book import OrderBook
from mexc_beast.paper.market_data_journal import MarketDataJournal, MarketDataJournalError
from mexc_beast.cli import run_market_replay


def make_book(received_at_ms=10_000):
    book = OrderBook('BTC_USDT')
    book.load_snapshot(
        {'symbol': 'BTC_USDT', 'data': {
            'version': received_at_ms, 'timestamp': received_at_ms,
            'bids': [[100, 2], [99, 3], [98, 4]],
            'asks': [[101, 2], [102, 3], [103, 4]],
        }},
        received_at_ms=received_at_ms,
    )
    return book


class MarketDataJournalTests(unittest.TestCase):
    def test_records_self_contained_synchronized_book_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'market.jsonl'
            journal = MarketDataJournal(path, min_interval_ms=0)
            journal.record_book(make_book(), source='websocket')
            rows = list(MarketDataJournal.iter_records(path))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['symbol'], 'BTC_USDT')
            self.assertEqual(rows[0]['version'], 10_000)
            self.assertEqual(rows[0]['source'], 'websocket')
            self.assertEqual(rows[0]['bids'][0], ['100', '2'])
            self.assertEqual(rows[0]['asks'][0], ['101', '2'])

    def test_rejects_unsynchronized_book(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = MarketDataJournal(Path(directory) / 'market.jsonl')
            with self.assertRaises(MarketDataJournalError):
                journal.record_book(OrderBook('BTC_USDT'), source='rest')

    def test_rejects_unknown_source(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = MarketDataJournal(Path(directory) / 'market.jsonl')
            with self.assertRaises(MarketDataJournalError):
                journal.record_book(make_book(), source='unknown')

    def test_samples_each_symbol_at_configured_interval(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'market.jsonl'
            journal = MarketDataJournal(path, min_interval_ms=250)
            journal.record_book(make_book(10_000), source='websocket')
            journal.record_book(make_book(10_100), source='websocket')
            journal.record_book(make_book(10_250), source='websocket')
            rows = list(MarketDataJournal.iter_records(path))
            self.assertEqual(len(rows), 2)
            self.assertEqual([row['received_at_ms'] for row in rows], [10_000, 10_250])

    def test_rotation_bounds_file_count_and_size(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'market.jsonl'
            journal = MarketDataJournal(path, max_bytes=1024, max_files=3, min_interval_ms=0)
            for index in range(20):
                journal.record_book(make_book(10_000 + index * 300), source='rest')
            segments = [Path(str(path) + suffix) for suffix in ('', '.1', '.2') if Path(str(path) + suffix).exists()]
            self.assertLessEqual(len(segments), 3)
            self.assertTrue(all(segment.stat().st_size <= 1024 for segment in segments))
            self.assertGreater(sum(len(list(MarketDataJournal.iter_records(p))) for p in segments), 0)

    def test_single_file_rotation_does_not_leave_extra_segment(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'market.jsonl'
            journal = MarketDataJournal(path, max_bytes=1024, max_files=1, min_interval_ms=0)
            for index in range(20):
                journal.record_book(make_book(10_000 + index * 300), source='rest')
            self.assertTrue(path.exists())
            self.assertFalse(Path(str(path) + '.1').exists())
            self.assertLessEqual(path.stat().st_size, 1024)

    def test_ignores_only_truncated_final_line(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'market.jsonl'
            journal = MarketDataJournal(path, min_interval_ms=0)
            journal.record_book(make_book(), source='rest')
            with path.open('ab') as handle:
                handle.write(b'{\"schema\":')
            self.assertEqual(len(list(MarketDataJournal.iter_records(path))), 1)

    def test_rejects_corrupt_complete_line(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'market.jsonl'
            path.write_text('{bad json}\n', encoding='utf-8')
            with self.assertRaises(MarketDataJournalError):
                list(MarketDataJournal.iter_records(path))

    def test_replay_reads_segments_in_supplied_order(self):
        with tempfile.TemporaryDirectory() as directory:
            older = Path(directory) / 'older.jsonl'
            newer = Path(directory) / 'newer.jsonl'
            for path, timestamp in ((older, 10_000), (newer, 11_000)):
                journal = MarketDataJournal(path, min_interval_ms=0)
                journal.record_book(make_book(timestamp), source='rest')
            rows = list(MarketDataJournal.replay([older, newer]))
            self.assertEqual([row['received_at_ms'] for row in rows], [10_000, 11_000])

    def test_cli_replay_validates_rotated_segments(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'market.jsonl'
            for suffix, timestamp in (('.1', 10_000), ('', 11_000)):
                journal = MarketDataJournal(Path(str(path) + suffix), min_interval_ms=0)
                journal.record_book(make_book(timestamp), source='websocket')
            output = StringIO()
            with redirect_stdout(output):
                result = run_market_replay(Namespace(journal_path=str(path), journal_max_files=3))
            self.assertEqual(result, 0)
            self.assertIn('Replay validation: OK', output.getvalue()) 
    def test_replay_rejects_invalid_snapshot_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bad.jsonl'
            path.write_text(
                '{"schema":1,"type":"order_book_snapshot","source":"websocket",'
                '"symbol":"BTC_USDT","version":1,"received_at_ms":0,'
                '"exchange_timestamp_ms":1,"bids":[],"asks":[]}\n',
                encoding='utf-8',
            )
            with self.assertRaises(MarketDataJournalError):
                list(MarketDataJournal.iter_records(path))

if __name__ == '__main__':
    unittest.main()

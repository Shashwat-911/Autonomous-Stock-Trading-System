import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import pandas as pd
from analytics.decision_trace import record_tick, replay_tick
from analytics.private_evidence import upload, upload_batch, upload_session_log, flush, EvidenceError
from broker.alpaca import AlpacaPaperBroker
from strategy.indicators import add_all_indicators
from strategy.signals import SignalGenerator


class TraceTests(unittest.TestCase):
    def trace(self):
        b=object.__new__(AlpacaPaperBroker); b.ticker='TEST'; b.min_confidence=.7
        b._last_buy_time={}; b.client=Mock()
        b.risk_manager=Mock(); b.risk_manager.can_trade.return_value=(True,'OK')
        b.signal_generator=SignalGenerator(b.risk_manager)
        for name,result in [('get_account_info',{'portfolio_value':100000}),
                ('get_current_position',None),('get_all_positions',{}),
                ('is_market_open',True),('_has_pending_buy_order',False),
                ('_update_trailing_stop',None),('submit_buy',{}),('submit_sell',{}),('submit_bracket_buy',{})]:
            setattr(b,name,Mock(return_value=result))
        frame=pd.DataFrame({'Open':[100+i*.1 for i in range(100)],
            'High':[101+i*.1 for i in range(100)],'Low':[99+i*.1 for i in range(100)],
            'Close':[100+i*.1 for i in range(100)],'Volume':[1000]*100},
            index=pd.date_range('2026-01-01',periods=100,tz='UTC'))
        return record_tick(b,add_all_indicators(frame),{'allow_new_entries':False,'daily_trend_bullish':None,'market_regime_bullish':True})[1]

    def test_actual_signal_and_broker_path_replays_without_client(self):
        trace=self.trace()
        self.assertNotIn('error',trace)
        self.assertEqual(replay_tick(trace)['status'],'MATCH')
        next(c for c in trace['calls'] if c['method']=='broker.get_account_info')['result']['portfolio_value']=5
        self.assertEqual(replay_tick(trace)['status'],'MISMATCH')

    def test_code_drift_blocks_replay(self):
        trace=self.trace(); trace['code_sha256']={}
        self.assertEqual(replay_tick(trace)['status'],'BLOCKED_CODE_MISMATCH')

    def test_public_destination_cannot_receive_evidence(self):
        with patch.dict('os.environ',{'GIT_TOKEN':'test'}), patch('analytics.private_evidence._request',return_value={'private':False}) as request:
            with self.assertRaises(EvidenceError): upload(Path('missing'))
            self.assertEqual(request.call_count,1)

    def test_upload_conflict_requires_identical_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'20261127-test.json.gz';path.write_bytes(b'test')
            with patch.dict('os.environ',{'GIT_TOKEN':'test'}), patch('analytics.private_evidence._request',side_effect=[{'private':True},EvidenceError('github_http_422'),{'sha':'wrong'}]):
                with self.assertRaisesRegex(EvidenceError,'remote_content_conflict'): upload(path)
                self.assertFalse(path.with_suffix('.gz.uploaded').exists())

    def test_upload_session_log_verifies_private_and_allows_same_day_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp)/'session_2026_12_04.txt'; log.write_text('LIVE PAPER TRADING\n', encoding='utf-8')
            with patch.dict('os.environ',{'GIT_TOKEN':'test'}), patch('analytics.private_evidence._request',side_effect=[{'private':True},EvidenceError('github_http_422'),{'sha':'old'},{}]) as req:
                self.assertTrue(upload_session_log(log))
                self.assertEqual(req.call_count, 4)
            with patch.dict('os.environ',{'GIT_TOKEN':'test'}), patch('analytics.private_evidence._request',return_value={'private':False}):
                with self.assertRaisesRegex(EvidenceError,'destination_not_private'): upload_session_log(log)

    def test_flush_without_token_returns_immediately(self):
        with patch.dict('os.environ',{'GIT_TOKEN':''}):
            self.assertEqual(flush(timeout=1.0), 0)

    def test_upload_batch_commits_multiple_bundles_in_one_tree_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp)/'20261209T143000-a.json.gz'; p1.write_bytes(b'a')
            p2 = Path(tmp)/'20261209T143001-b.json.gz'; p2.write_bytes(b'b')
            responses = [
                {'private': True, 'default_branch': 'main'},
                {'sha': 'blob1'},
                {'sha': 'blob2'},
                {'object': {'sha': 'head1'}},
                {'tree': {'sha': 'base1'}},
                {'sha': 'tree1'},
                {'sha': 'commit1'},
                {},
            ]
            with patch.dict('os.environ', {'GIT_TOKEN': 'test'}), patch('analytics.private_evidence._request', side_effect=responses) as req:
                count = upload_batch([p1, p2, p1])
                self.assertEqual(count, 2)
                self.assertEqual(req.call_count, 8)
                self.assertTrue(p1.with_suffix('.gz.uploaded').exists())
                self.assertTrue(p2.with_suffix('.gz.uploaded').exists())

    def test_upload_batch_retries_on_ref_conflict_without_reuploading_blobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp)/'20261209T143000-a.json.gz'; p1.write_bytes(b'a')
            p2 = Path(tmp)/'20261209T143001-b.json.gz'; p2.write_bytes(b'b')
            responses = [
                {'private': True, 'default_branch': 'main'},
                {'sha': 'blob1'},
                {'sha': 'blob2'},
                {'object': {'sha': 'head1'}},
                {'tree': {'sha': 'base1'}},
                {'sha': 'tree1'},
                {'sha': 'commit1'},
                EvidenceError('github_http_422'),
                {'object': {'sha': 'head2'}},
                {'tree': {'sha': 'base2'}},
                {'sha': 'tree2'},
                {'sha': 'commit2'},
                {},
            ]
            with patch.dict('os.environ', {'GIT_TOKEN': 'test'}), patch('analytics.private_evidence._request', side_effect=responses) as req:
                count = upload_batch([p1, p2])
                self.assertEqual(count, 2)
                self.assertEqual(req.call_count, 13)
                self.assertTrue(p1.with_suffix('.gz.uploaded').exists())
                self.assertTrue(p2.with_suffix('.gz.uploaded').exists())

    def test_meta_predictor_fails_closed_when_missing_or_nan(self):
        from ml.predictor import MetaLabelPredictor
        pred = MetaLabelPredictor(model_path='nonexistent_model_path.pkl')
        self.assertEqual(pred.should_trade(pd.DataFrame({'Close': [100.0]})), (False, 0.0))
        pred.model = Mock()
        pred.features = ['rsi']
        self.assertEqual(pred.should_trade(pd.DataFrame({'Close': [100.0]})), (False, 0.0))

    def test_deferred_archive_batches_on_enqueue_pending(self):
        import analytics.private_evidence as pe
        with tempfile.TemporaryDirectory() as tmp:
            old_root, old_deferred = pe.ROOT, list(pe._deferred)
            pe.ROOT = Path(tmp)
            pe._deferred.clear()
            with patch.object(pe, '_tasks', pe.queue.Queue()), patch.object(pe, '_started', True):
                pe.archive_payload({'ticker': 'AAPL'}, enqueue=False)
                pe.archive_payload({'ticker': 'MSFT'}, enqueue=False)
                self.assertEqual(len(pe._deferred), 2)
                self.assertEqual(pe._tasks.qsize(), 0)
                pe.enqueue_pending()
                self.assertEqual(len(pe._deferred), 0)
                self.assertEqual(pe._tasks.qsize(), 2)
            pe.ROOT = old_root
            pe._deferred[:] = old_deferred

    def test_worker_coalesces_deferred_scan_into_single_batch(self):
        import analytics.private_evidence as pe
        seen_batches = []
        with tempfile.TemporaryDirectory() as tmp:
            old_root, old_deferred = pe.ROOT, list(pe._deferred)
            pe.ROOT = Path(tmp)
            pe._deferred.clear()
            fresh_q = pe.queue.Queue()
            with patch.object(pe, '_tasks', fresh_q), patch.object(pe, '_started', True):
                for tkr in ('AAPL', 'MSFT', 'NVDA'):
                    pe.archive_payload({'ticker': tkr}, enqueue=False)
                pe.enqueue_pending()
                self.assertEqual(fresh_q.qsize(), 3)

                def fake_upload_batch(batch):
                    seen_batches.append([p.name for p in batch])
                    for p in batch:
                        p.with_suffix(p.suffix + '.uploaded').write_text('ok', encoding='utf-8')
                    raise SystemExit('stop_worker')

                with patch.object(pe, 'upload_batch', side_effect=fake_upload_batch), \
                     patch.object(pe.time, 'sleep', return_value=None):
                    with self.assertRaises(SystemExit):
                        pe.worker()
            pe.ROOT = old_root
            pe._deferred[:] = old_deferred
        self.assertEqual(len(seen_batches), 1)
        self.assertEqual(len(seen_batches[0]), 3)

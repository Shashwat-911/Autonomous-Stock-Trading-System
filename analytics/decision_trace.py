"""Record/replay actual broker decision paths without replaying broker orders.

Dependency responses are a tape, not a market simulator. A match establishes
decision parity for recorded inputs, never hypothetical fills or profitability.
"""
import copy
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

BROKER_METHODS = ('get_account_info','get_current_position','get_all_positions',
    'is_market_open','_has_pending_buy_order','_update_trailing_stop',
    'submit_buy','submit_bracket_buy','submit_sell')
RISK_METHODS = ('can_trade','check_stop_loss','check_portfolio_heat',
    'get_position_size_atr','get_position_size')
CODE_FILES = ('broker/alpaca.py','strategy/signals.py','strategy/data_quality.py',
              'strategy/macro_core.py','strategy/swing_daily.py',
              'analytics/decision_trace.py','strategy/indicators.py','risk/manager.py')


def code_hashes():
    root=Path(__file__).resolve().parents[1]
    return {p:hashlib.sha256((root/p).read_bytes()).hexdigest() for p in CODE_FILES}


def clean(value):
    return json.loads(json.dumps(value, default=lambda v: {'__model__':v.model_dump(mode='json')} if hasattr(v,'model_dump') else v.isoformat() if isinstance(v,datetime)
        else v.item() if hasattr(v,'item') else str(v)))


class Recorder:
    def __init__(self):
        self.calls=[]; self.originals=[]

    def wrap(self, obj, name, label):
        original=getattr(obj,name)
        def call(*args,**kwargs):
            item={'method':label,'args':clean(args),'kwargs':clean(kwargs)}
            self.calls.append(item)
            try:
                result=original(*args,**kwargs)
                item['result']=clean(result)
                return result
            except Exception as exc:
                item['error']=type(exc).__name__
                raise
        self.originals.append((obj,name,original)); setattr(obj,name,call)

    def restore(self):
        for obj,name,original in reversed(self.originals): setattr(obj,name,original)


def record_tick(broker, frame, context):
    import config
    import broker.alpaca as module
    now=module.datetime.now()
    trace={'schema':2,'recorded_at':datetime.now(timezone.utc).isoformat(),
        'revision':os.getenv('RENDER_GIT_COMMIT',os.getenv('GITHUB_SHA','unknown')),
        'code_sha256':code_hashes(),'symbol':broker.ticker,'bars_csv':frame.to_csv(),
        'context':clean(context),'config':{k:clean(getattr(config,k)) for k in ('SIGNAL','RISK','TRADING','BRACKET','MARKET_REGIME')},
        'min_confidence':broker.min_confidence,'last_buy_time':clean(broker._last_buy_time),
        'decision_clock':now.isoformat(),
        'generator':{k:clean(v) for k,v in vars(broker.signal_generator).items() if isinstance(v,(str,int,float,bool,type(None)))}}
    recorder=Recorder()
    try:
        for method in BROKER_METHODS: recorder.wrap(broker,method,'broker.'+method)
        for method in RISK_METHODS:
            if hasattr(broker.risk_manager,method): recorder.wrap(broker.risk_manager,method,'risk.'+method)
        # SELL and trailing-stop paths read/replace open bracket legs directly.
        recorder.wrap(broker.client,'get_orders','client.get_orders')
        if hasattr(broker.client,'replace_order_by_id'):
            recorder.wrap(broker.client,'replace_order_by_id','client.replace_order_by_id')
        result=broker.run_tick(frame,**context)
        trace['result']=clean(result)
        return result,trace
    except Exception as exc:
        trace['error']=type(exc).__name__
        return {'action':'ERROR','reason':type(exc).__name__},trace
    finally:
        recorder.restore(); trace['calls']=recorder.calls
        trace['proposed_orders']=[]
        for call in recorder.calls:
            if call['method'] not in ('broker.submit_buy','broker.submit_bracket_buy','broker.submit_sell'):
                continue
            request=call['kwargs']; receipt=call.get('result') or {}
            price=request.get('current_price'); atr=request.get('atr')
            trace['proposed_orders'].append({
                'method':call['method'],'entry_reference':price,
                'quantity':request.get('qty',request.get('quantity')),
                'stop':round(price-request['stop_loss_mult']*atr,2) if atr and price and 'stop_loss_mult' in request else None,
                'target':round(price+request['take_profit_mult']*atr,2) if atr and price and 'take_profit_mult' in request else None,
                'reason':request.get('reason',call['args'][1] if len(call['args'])>1 else None),
                'acknowledged':bool(receipt.get('order_id') or receipt.get('id')),
                'execution_status':'acknowledgement_is_not_a_fill'})


def replay_tick(payload):
    if payload.get('schema') == 3:
        return replay_swing_decision(payload)
    import io
    from types import SimpleNamespace
    from unittest.mock import patch
    import pandas as pd
    import broker.alpaca as module
    from strategy.signals import SignalGenerator
    if payload.get('code_sha256') != code_hashes():
        return {'status':'BLOCKED_CODE_MISMATCH'}
    if payload.get('error'):
        return {'status':'INCOMPLETE_ERROR_PATH','error':payload['error']}
    tape=copy.deepcopy(payload['calls']); cursor=0
    def restore(value):
        if isinstance(value,list): return [restore(v) for v in value]
        if isinstance(value,dict):
            if '__model__' in value:
                return SimpleNamespace(**{k:restore(v) for k,v in value['__model__'].items()})
            return {k:restore(v) for k,v in value.items()}
        return value
    def dependency(label):
        def call(*args,**kwargs):
            nonlocal cursor
            if cursor >= len(tape): raise AssertionError('Unrecorded dependency')
            item=tape[cursor]; cursor+=1
            if (label,clean(args),clean(kwargs)) != (item['method'],item['args'],item['kwargs']):
                raise AssertionError('Dependency request differs')
            if 'error' in item: raise RuntimeError(item['error'])
            return restore(item['result'])
        return call
    b=object.__new__(module.AlpacaPaperBroker)
    b.ticker=payload['symbol']; b.min_confidence=payload['min_confidence']
    b._last_buy_time={k:datetime.fromisoformat(v) for k,v in payload['last_buy_time'].items()}
    b.risk_manager=SimpleNamespace(**{n:dependency('risk.'+n) for n in RISK_METHODS})
    b.signal_generator=SignalGenerator(b.risk_manager,**payload['config']['SIGNAL'])
    for k,v in payload['generator'].items(): setattr(b.signal_generator,k,v)
    for method in BROKER_METHODS: setattr(b,method,dependency('broker.'+method))
    b.client=SimpleNamespace(
        get_orders=dependency('client.get_orders'),
        replace_order_by_id=dependency('client.replace_order_by_id'),
    )
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            value=datetime.fromisoformat(payload['decision_clock'])
            return value if tz is None else value.replace(tzinfo=timezone.utc).astimezone(tz)
    frame=pd.read_csv(io.StringIO(payload['bars_csv']),index_col=0,float_precision='round_trip')
    # Compare semantic result; wall-clock logging is not a trading decision.
    def semantic(value): return {k:v for k,v in clean(value).items() if k!='time'}
    try:
        with patch.object(module,'datetime',Clock), patch.multiple('config',**payload['config']):
            result=b.run_tick(frame,**payload['context'])
        match=cursor==len(tape) and semantic(result)==semantic(payload['result'])
        return {'status':'MATCH' if match else 'MISMATCH','scope':'recorded_decision_path_not_counterfactual_execution'}
    except (AssertionError,RuntimeError,KeyError,ValueError) as exc:
        return {'status':'MISMATCH','error':type(exc).__name__}


def record_swing_decision(symbol: str, daily_df, completed_session: str | None,
                          market_regime_bullish: bool | None, decision: dict,
                          min_momentum_20d: float = 0.02, atr_period: int = 14) -> dict:
    """Create replayable schema=3 evidence bundle for Multi-Day Daily Swing decisions."""
    import config
    return {
        'schema': 3,
        'kind': 'swing_daily_v1',
        'recorded_at': datetime.now(timezone.utc).isoformat(),
        'revision': os.getenv('RENDER_GIT_COMMIT', os.getenv('GITHUB_SHA', 'unknown')),
        'code_sha256': code_hashes(),
        'symbol': symbol,
        'completed_session': completed_session,
        'market_regime_bullish': market_regime_bullish,
        'min_momentum_20d': min_momentum_20d,
        'atr_period': atr_period,
        'daily_bars_csv': daily_df.to_csv() if daily_df is not None else None,
        'config': {k: clean(getattr(config, k)) for k in ('SWING', 'RISK', 'TRADING', 'BRACKET', 'MARKET_REGIME', 'MACRO_CORE') if hasattr(config, k)},
        'decision': clean(decision),
    }


def replay_swing_decision(payload: dict) -> dict:
    """Deterministic parity check for schema=3 daily swing decision bundles."""
    import io
    import pandas as pd
    from strategy.swing_daily import evaluate_daily_swing
    if payload.get('code_sha256') != code_hashes():
        return {'status': 'BLOCKED_CODE_MISMATCH'}
    csv_text = payload.get('daily_bars_csv')
    frame = pd.read_csv(io.StringIO(csv_text), index_col=0, float_precision='round_trip') if csv_text else None
    if frame is not None and not frame.empty:
        try:
            parsed = pd.to_datetime(frame.index)
            frame.index = parsed if isinstance(parsed, pd.DatetimeIndex) else pd.to_datetime(frame.index, utc=True)
        except ValueError:
            frame.index = pd.to_datetime(frame.index, utc=True)
    recomputed = evaluate_daily_swing(
        frame,
        completed_session=payload.get('completed_session'),
        market_regime_bullish=payload.get('market_regime_bullish'),
        min_momentum_20d=float(payload.get('min_momentum_20d', 0.02)),
        atr_period=int(payload.get('atr_period', 14)),
    )
    match = clean(recomputed) == clean(payload.get('decision'))
    return {'status': 'MATCH' if match else 'MISMATCH', 'scope': 'swing_daily_decision_parity'}

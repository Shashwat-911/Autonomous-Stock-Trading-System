"""Read-only scheduled research; public summaries only, no trading imports."""
import argparse
from datetime import datetime, timezone, timedelta
import hashlib
import json
from pathlib import Path
import subprocess
from zoneinfo import ZoneInfo
from scripts.reconcile_paper_account import PaperReader, collect
from research.attribution import attribute
from research.download import download
from research.compare import compare


def run(output, weekly=False, private_store=None):
    output=Path(output); output.mkdir(parents=True,exist_ok=True)
    now=datetime.now(timezone.utc)
    day=now.astimezone(ZoneInfo('America/New_York')).date()
    protocol=Path('research/protocol.json').read_bytes()
    status={'observed_at':now.isoformat(), 'git_sha':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
            'protocol_sha256':hashlib.sha256(protocol).hexdigest(), 'promotion_eligible':False,
            'limitations':['Historical entry versions and unknown exit reasons cannot be reconstructed',
                          'Prospective holdout incomplete; no replacement is approved']}
    try:
        reader=PaperReader()
        snapshot=collect(reader,day-timedelta(days=30),day)
        rows,_=attribute(snapshot,'2026-10-19',day.isoformat())
        from collections import Counter
        from decimal import Decimal
        status.update(status='OBSERVED_NOT_VALIDATED_STRATEGY',completed_episodes=len(rows),
            gross_pnl=str(sum((Decimal(r['pnl']) for r in rows),Decimal(0))),
            unknown_entry_versions=sum(r['entry_version']=='unknown' for r in rows),
            exit_evidence=dict(Counter('+'.join(r['exit_evidence']) for r in rows)))
        if private_store:
            storage=Path(private_store); storage.mkdir(parents=True,exist_ok=True)
            (storage/('account-'+now.strftime('%Y%m%dT%H%M%SZ')+'.json')).write_text(json.dumps(snapshot,default=str))
        if weekly:
            private=(Path(private_store) if private_store else Path('outputs/private_reconciliation'))/'frozen-daily-2015-2025'
            if not (private/'manifest.json').exists(): download(private)
            comparison=compare(private,'2023-01-01','2025-12-31')
            (output/'comparison.json').write_text(json.dumps(comparison,indent=2))
            import pandas as pd
            from research.random_control import compare_random
            from research.simulator import Costs
            from research.register import record
            protocol_data=json.loads(protocol)
            frames={}
            for symbol in protocol_data['universe']:
                frame=pd.read_csv(private/(symbol+'.csv'),index_col=0)
                frame.index=pd.to_datetime(frame.index,utc=True)
                frames[symbol]=frame.loc['2023-01-01':'2025-12-31']
            spec={'kind':'daily_random_control','trials':100,'source_sha256':comparison['source_sha256'],
                  'period':['2023-01-01','2025-12-31'],'cost_multipliers':[1,2,4]}
            register=output.parent/'tried.jsonl'
            record(register,spec,{'status':'STARTED'})
            try:
                controls={str(m):compare_random(frames,trials=100,costs=Costs(**{k:v*m for k,v in protocol_data['costs'].items()})) for m in (1,2,4)}
                (output/'random_controls.json').write_text(json.dumps(controls,indent=2))
                record(register,spec,{'status':'COMPLETED','automatic_promotion':False})
            except Exception as exc:
                record(register,spec,{'status':'FAILED','error_type':type(exc).__name__})
                raise

            # Evaluate 8-ETF CoreBlend candidate (M2 Dual-Momentum + PAA Breadth) on frozen 2014-2025 history
            from research.macro_controls import _download_macro_frames, run_macro_evaluation
            macro_dir = (Path(private_store) if private_store else Path('outputs/private_reconciliation')) / 'frozen-macro-2014-2025'
            macro_manifest = macro_dir / 'manifest.json'
            if macro_manifest.exists():
                macro_frames = {}
                for sym in json.loads(macro_manifest.read_text())['universe']:
                    mf = pd.read_csv(macro_dir / f'{sym}.csv', index_col=0)
                    mf.index = pd.to_datetime(mf.index, utc=True)
                    macro_frames[sym] = mf
            else:
                macro_dir.mkdir(parents=True, exist_ok=True)
                macro_frames = _download_macro_frames(start='2014-01-01', end='2025-12-31')
                for sym, mf in macro_frames.items():
                    mf.to_csv(macro_dir / f'{sym}.csv')
                macro_manifest.write_text(json.dumps({'universe': sorted(macro_frames), 'period': ['2014-01-01', '2025-12-31']}, indent=2))
            macro_spec = {'kind': 'macro_core_blend_controls', 'trials': 100, 'period': ['2015-01-01', '2025-12-31'], 'cost_multipliers': [1, 2, 4]}
            record(register, macro_spec, {'status': 'STARTED'})
            try:
                macro_eval = run_macro_evaluation(macro_frames, eval_start='2015-01-01', eval_end='2025-12-31', holdout_start='2026-12-15', trials=100)
                (output / 'macro_comparison.json').write_text(json.dumps(macro_eval, indent=2))
                record(register, macro_spec, {'status': 'COMPLETED', 'automatic_promotion': False})
            except Exception as exc:
                record(register, macro_spec, {'status': 'FAILED', 'error_type': type(exc).__name__})
                raise
        (output/'status.json').write_text(json.dumps(status,indent=2))
    except Exception as exc:
        status.update(status='FAILED',error_type=type(exc).__name__)
        (output/'status.json').write_text(json.dumps(status,indent=2))
        raise RuntimeError('Research failed; inspect status.json. No promotion permitted.') from None

if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('--output',required=True); p.add_argument('--weekly',action='store_true'); p.add_argument('--private-store')
    a=p.parse_args(); run(a.output,a.weekly,a.private_store)

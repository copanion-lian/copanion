"""Run and verify all six original baselines on explicitly selected GPUs."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1] / 'run')
    parser.add_argument('--gpus', default='0', help='Available physical GPU IDs, comma separated; at most four')
    parser.add_argument('--dataset', help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = args.root.resolve()
    sys.path.insert(0, str(root / 'agent-data/skills/ml-trainer-light/scripts'))
    from evolve import Study
    record = json.loads((root / 'ops/baseline-plans.json').read_text())
    study = Study(root / 'workspace/study')
    if args.dataset:
        run = next(row for row in record['runs'] if row['dataset'] == args.dataset)
        assert not (study.root / 'runs' / run['run_id'] / 'result.json').exists(), 'Run already completed'
        assert not any(row['plan']['run_id'] == run['run_id'] for row in study.history('launch')), 'Run already launched'
        result = study.run(run['run_id'])
        if result['status'] != 'success':
            raise SystemExit(f'Baseline failed: {args.dataset}; inspect the run evidence.')
        return
    gpus = args.gpus.split(',')
    if not 1 <= len(gpus) <= 4 or any(not g.isdigit() for g in gpus) or len(set(gpus)) != len(gpus):
        parser.error('--gpus needs one to four distinct nonnegative integer IDs')
    # Exclusive creation prevents duplicate batch dispatch, including after an interrupted run.
    with (root / 'ops/baseline-training-launch.json').open('x') as receipt:
        json.dump({'utc': datetime.now(timezone.utc).isoformat(), 'gpus': gpus, 'runs': record['runs']}, receipt, indent=2)
    lanes = [(gpu, record['runs'][index::len(gpus)]) for index, gpu in enumerate(gpus)]

    def lane(pair):
        gpu, runs = pair
        rows = []
        for run in runs:
            dataset = run['dataset']
            env = dict(os.environ, CUDA_VISIBLE_DEVICES=gpu, OMP_NUM_THREADS='4', PYTHONUNBUFFERED='1')
            with (root / f'ops/baseline-{dataset}.log').open('w') as log:
                result = subprocess.run([sys.executable, '-u', str(Path(__file__).resolve()), '--root', str(root), '--dataset', dataset],
                                        cwd=root / 'workspace', env=env, stdout=log, stderr=subprocess.STDOUT)
            rows.append({'dataset': dataset, 'gpu': gpu, 'returncode': result.returncode})
            print(json.dumps(rows[-1]), flush=True)
        return rows

    with ThreadPoolExecutor(max_workers=len(gpus)) as pool:
        rows = [row for results in pool.map(lane, lanes) for row in results]
    assert all(row['returncode'] == 0 for row in rows), 'Inspect failed cells; do not launch research'
    for run in record['runs']:
        directory = study.root / 'runs' / run['run_id']
        scorer = json.loads((directory / 'metrics.json').read_text())
        official = json.loads((directory / 'adapter-verification.json').read_text())['official_metrics']
        assert all(abs(scorer[key] - official[key]) < 2e-7 for key in scorer), 'Official metric parity failed'
    study.settle([record['candidate_id']])
    study.analyze([record['candidate_id']], conclusion='All six original validation baselines completed under the official protocol. Test remains unscored.',
                  questions=['Which mechanisms improve generalization across datasets?'])
    prepared = json.loads((root / 'ops/prepared.json').read_text())
    prepared.update(baseline_ready_for_agent=True, official_metric_parity=True, baseline_run_results=rows,
                    baseline_completed_utc=datetime.now(timezone.utc).isoformat())
    (root / 'ops/prepared.json').write_text(json.dumps(prepared, indent=2) + '\n')
    print('All six baselines verified. The study is ready for Copanion.')


if __name__ == '__main__':
    main()

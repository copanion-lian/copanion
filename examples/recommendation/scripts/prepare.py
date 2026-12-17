"""Fetch the pinned FLAME inputs and prepare a fresh, untrained study."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.request import Request, urlopen
import zipfile

EXAMPLE = Path(__file__).resolve().parents[1]
COMMIT = '9e874bb0f7f462251755a57cc34596db2cadcd05'
SKILL_SHA256 = '5e121369e6827b7997215662cd76649b5244b9eb495caa7f45134c7be5d5d3f6'
DATASETS = ['amazon-beauty', 'amazon-sports', 'amazon-toys', 'amazon-games', 'yelp', 'ml-1m']


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=EXAMPLE / 'run')
    parser.add_argument('--fetch-only', action='store_true', help='Verify inputs without initializing a study')
    args = parser.parse_args()
    root = args.root.resolve()
    study_root = root / 'workspace/study'
    if (study_root / 'study.json').exists():
        parser.error('An initialized study exists here. Use a fresh directory; never overwrite research.')
    method = root / 'workspace/methods/flame-original'
    official = method / 'official'
    tree = json.loads((EXAMPLE / 'baseline/official-files.json').read_text())
    assert tree['commit'] == COMMIT and not tree['truncated']
    entries = [entry for entry in tree['files'] if not entry['path'].startswith('figures/')]

    def fetch(entry):
        rel = entry['path']
        target = (study_root / 'data' if rel.startswith(('datasets/', 'frozen_weights/')) else official) / rel
        if target.exists():
            payload = target.read_bytes()
        else:
            url = f'https://raw.githubusercontent.com/woo-joo/FLAME_SIGIR26/{COMMIT}/{rel}'
            with urlopen(Request(url, headers={'User-Agent': 'Copanion-reproduction'}), timeout=60) as response:
                payload = response.read()
        blob = hashlib.sha1(f'blob {len(payload)}\0'.encode() + payload).hexdigest()
        if blob != entry['sha'] or len(payload) != entry['size']:
            raise ValueError(f'Official file verification failed: {rel}')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return {'path': rel, 'git_blob': blob, 'sha256': hashlib.sha256(payload).hexdigest(), 'bytes': len(payload)}

    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(fetch, entries))
    write(root / 'ops/source-provenance.json', {'repository': tree['repository'], 'commit': COMMIT, 'files': rows})
    archive = EXAMPLE / 'baseline/ml-trainer-light-0.2.4.zip'
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == SKILL_SHA256, 'Skill archive mismatch'
    with zipfile.ZipFile(archive) as bundle:
        destination = root / 'agent-data/skills'
        for member in bundle.infolist():
            target = (destination / member.filename).resolve()
            assert target.is_relative_to(destination.resolve()), 'Invalid archive path'
        bundle.extractall(destination)
    for name in ['recipe.json', 'train_bound.py']:
        shutil.copyfile(EXAMPLE / 'baseline' / name, method / name)
    (study_root / 'eval').mkdir(parents=True, exist_ok=True)
    shutil.copyfile(EXAMPLE / 'baseline/score.py', study_root / 'eval/score.py')
    print(f'Verified {len(rows)} official files ({sum(row["bytes"] for row in rows):,} bytes) and Skill 0.2.4.', flush=True)

    datasets, stats = {}, []
    for dataset in DATASETS:
        path = study_root / f'data/datasets/{dataset}.txt'
        sequences = {}
        for line in path.read_text().splitlines():
            user, *items = map(int, line.split())
            assert user not in sequences and len(items) >= 3
            sequences[user] = items
        assert list(sequences) == list(range(1, len(sequences) + 1))
        catalog = max(max(items) for items in sequences.values())
        common = {'dataset': dataset, 'source_commit': COMMIT, 'catalog_size': catalog,
                  'users': list(sequences), 'max_len': 50, 'data_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        files = {'train': f'data/datasets/{dataset}.txt', 'teacher': f'data/frozen_weights/{dataset}.pt'}
        datasets[dataset] = {}
        for scope, split, offset in [('search', 'Val', -2), ('full', 'Test', -1)]:
            write(study_root / f'data/{dataset}-{scope}.json',
                  {**common, 'split': split, 'targets': [items[offset] for items in sequences.values()]})
            description = ('Official penultimate-item validation; train items[:-2] of the final max_len+3 interactions.'
                           if scope == 'search' else 'Official last-item test, reserved until explicit user authorization; validation item is inference context.')
            datasets[dataset][scope] = {'description': description, 'files': {**files, 'evaluation': f'data/{dataset}-{scope}.json'}}
        stats.append({'dataset': dataset, 'users': len(sequences), 'catalog_size': catalog,
                      'interactions': sum(map(len, sequences.values()))})
    write(root / 'ops/data-audit.json', stats)
    if args.fetch_only:
        return
    subprocess.run(['git', 'init', '-b', 'ruifeng/flame-original'], cwd=method, check=True)
    subprocess.run(['git', 'config', 'core.autocrlf', 'false'], cwd=method, check=True)
    subprocess.run(['git', 'add', '.'], cwd=method, check=True)
    subprocess.run(['git', '-c', 'user.name=Copanion Example', '-c', 'user.email=example@localhost',
                    'commit', '-m', 'Pin official FLAME baseline and evidence adapter'], cwd=method, check=True)
    sys.path.insert(0, str(root / 'agent-data/skills/ml-trainer-light/scripts'))
    from evolve import Study
    contract = json.loads((EXAMPLE / 'baseline/task-contract.json').read_text())
    config = {'goal': contract['goal'], 'task_contract': contract, 'datasets': datasets,
              'seeds': [42], 'full_seeds': [42], 'objectives': {'NDCG@10': 'higher', 'HR@10': 'higher'},
              'scoring': {'files': ['eval/score.py'],
                          'command': ['{python}', '{scoring}/eval/score.py', '--output', '{output}',
                                      '--data', '{data:train}', '--evaluation', '{data:evaluation}', '--metrics', '{metrics}'],
                          'semantics': {'NDCG@10': 'Full-catalog next-item NDCG@10, user mean, scale 0-1.',
                                        'HR@10': 'Full-catalog next-item hit rate@10, user mean, scale 0-1.'}}}
    study = Study.init(study_root, config)
    candidate = study.propose({'hypothesis': 'Reproduce the supplied original FLAME reference before innovation.',
                              'mechanism': 'Official trainable/frozen SASRec modules with annealed diversity-weighted contrastive objectives.',
                              'intervention': 'None: original official architecture, loss, data handling, checkpoints and defaults.',
                              'falsifier': 'Official-adapter metric mismatch or invalid coverage.', 'role': 'baseline', 'parent_id': None})
    cid = candidate['candidate_id']
    sources = ['train_bound.py', 'recipe.json'] + ['official/' + e['path'] for e in entries
                                                    if not e['path'].startswith(('datasets/', 'frozen_weights/'))]
    study.bind(cid, {'code_root': str(method), 'implementation_files': sources,
                     'configuration_files': ['recipe.json'], 'config': {'official_commit': COMMIT},
                     'command': ['{python}', '{code}/train_bound.py', '--dataset', '{dataset}',
                                 '--data', '{data:train}', '--teacher', '{data:teacher}', '--evaluation', '{data:evaluation}',
                                 '--scope', '{scope}', '--seed', '{seed}', '--recipe', '{code}/recipe.json', '--output', '{output}', '--gpu', '0']})
    plans = [study.prepare(cid, dataset_id=dataset, seed=42) for dataset in DATASETS]
    write(root / 'ops/baseline-plans.json', {'candidate_id': cid, 'runs': [{'dataset': p['dataset_id'], 'run_id': p['run_id']} for p in plans]})
    write(root / 'ops/prepared.json', {'baseline_ready_for_agent': False, 'baseline_candidate_id': cid,
                                     'datasets': DATASETS, 'official_commit': COMMIT, 'skill_version': '0.2.4'})
    (study_root / 'user-task.txt').write_text(json.dumps(contract, indent=2) + '\n', encoding='utf-8')
    prompt = (EXAMPLE / 'prompts/start-research.txt').read_text(encoding='utf-8')
    locations = (f'Workspace: {root / "workspace"}\nStudy: {study_root}\n'
                 f'Skill directory: {root / "agent-data/skills/ml-trainer-light"}\n'
                 f'Prepared baseline record: {root / "ops/prepared.json"}\n'
                 f'Training Python bound during preparation: {sys.executable}\n'
                 'Resolve the relative paths below against this workspace; use absolute paths with file tools.\n\n')
    (root / 'ops/research-prompt.txt').write_text(locations + prompt, encoding='utf-8')
    print(f'Prepared {study_root}. Run baselines before launching Copanion. No training or LLM call has started.')


if __name__ == '__main__':
    main()

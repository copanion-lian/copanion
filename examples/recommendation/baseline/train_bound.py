"""Evidence/output adapter around the pinned official FLAME implementation."""
import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sys
import time

import numpy as np
import torch


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def atomic_json(path, value):
    temporary = Path(str(path) + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--dataset', required=True)
    p.add_argument('--data', required=True)
    p.add_argument('--teacher', required=True)
    p.add_argument('--evaluation', required=True)
    p.add_argument('--scope', choices=['search', 'full'], default='search')
    p.add_argument('--seed', type=int, required=True)
    p.add_argument('--recipe', required=True)
    p.add_argument('--output', required=True)
    p.add_argument('--gpu', type=int, default=0)
    p.add_argument('--smoke', action='store_true')
    cli = p.parse_args()
    root = Path(__file__).resolve().parent
    output = Path(cli.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(root / 'official'))
    # One quote-only compatibility change permits importing the official
    # Python 3.12 entry point in the existing Python 3.10 torch environment.
    original = (root / 'official/train.py').read_text()
    old = "print(f'Loading best model from epoch {best['epoch']}...')"
    new = 'print(f"Loading best model from epoch {best[\'epoch\']}...")'
    assert original.count(old) == 1
    namespace = {'__name__': 'official_flame_training_adapter'}
    exec(compile(original.replace(old, new), 'official/train.py', 'exec'), namespace)
    from utils import get_dataloader, set_seed
    from models.flame import FLAME
    from metrics import metrics, metric_funcs
    recipe = json.loads(Path(cli.recipe).read_text())
    args = argparse.Namespace(**recipe, dataset=cli.dataset, seed=cli.seed, gpu=cli.gpu)
    data = Path(cli.data).resolve()
    teacher = Path(cli.teacher).resolve()
    os.chdir(data.parent.parent)
    assert data == Path(f'datasets/{cli.dataset}.txt').resolve()
    assert teacher == Path(f'frozen_weights/{cli.dataset}.pt').resolve()
    set_seed(args.seed)
    torch.set_num_threads(int(os.environ.get('OMP_NUM_THREADS', '4')))
    loaders = get_dataloader(args)
    train_loader, val_loader, test_loader = loaders
    device = f'cuda:{cli.gpu}' if cli.gpu >= 0 else 'cpu'
    model = FLAME(args).to(device)
    optimizer = torch.optim.Adam(model.parameters(), lr=args.learning_rate)
    best = {'result': 0.0, 'epoch': 0, 'state_dict': None}
    start = time.time()
    num_epochs = 1 if cli.smoke else args.num_epoch
    if cli.smoke:
        train_loader = [next(iter(train_loader))]
        val_loader = [next(iter(val_loader))]
    for epoch in range(1, num_epochs + 1):
        if epoch > best['epoch'] + args.patience:
            print('Early Stopped!!!', flush=True)
            break
        namespace['train'](train_loader, model, optimizer, epoch, device)
        result = namespace['eval']('Val', val_loader, model, args.val_rating_matrix, device)
        if best['state_dict'] is None or best['result'] < result:
            best = {'result': result, 'epoch': epoch, 'state_dict': deepcopy(model.state_dict())}
        atomic_json(output.parent / 'progress.json', {
            'dataset': cli.dataset, 'epoch': epoch, 'planned_max_epochs': args.num_epoch,
            'best_epoch': best['epoch'], 'best_validation_ndcg20': best['result'] / 100,
            'elapsed_seconds': time.time() - start, 'smoke_only': cli.smoke,
        })
        print(json.dumps({'epoch_complete': epoch, 'best_epoch': best['epoch'],
                          'elapsed_seconds': time.time() - start}), flush=True)
    model.load_state_dict(best['state_dict'])
    model.eval()
    torch.save({'model': best['state_dict'], 'best_epoch': best['epoch'],
                'best_validation_ndcg20': best['result'] / 100,
                'recipe': recipe, 'seed': args.seed}, output.parent / 'best.pt')
    split = 'Val' if cli.scope == 'search' else 'Test'
    loader = loaders[1] if cli.scope == 'search' else loaders[2]
    rating = args.val_rating_matrix if cli.scope == 'search' else args.test_rating_matrix
    users, tops, ranks = [], [], []
    with torch.no_grad():
        for user, seq, pos in loader:
            seq, pos = seq.to(device), pos.to(device)
            logit = model.predict(seq)
            assert torch.isfinite(logit).all()
            # Preserve the official seen-item zeroing and argsort tie semantics.
            logit[rating[user - 1].toarray() == 1] = 0
            order = torch.argsort(logit, descending=True)
            rank = torch.argsort(order)[torch.arange(len(pos), device=device), pos - 1]
            users.append(user.numpy())
            tops.append((order[:, :20] + 1).cpu().numpy())
            ranks.append(rank.cpu())
    users = np.concatenate(users).astype(np.int32)
    tops = np.concatenate(tops).astype(np.int32)
    ranks = torch.cat(ranks)
    with output.open('wb') as stream:
        np.savez_compressed(stream, users=users, top_items=tops,
                            data_sha256=np.array(digest(data)),
                            evaluation_sha256=np.array(digest(cli.evaluation)))
    exact = {metric: metric_funcs[metric](ranks).item() for metric in metrics}
    atomic_json(output.parent / 'adapter-verification.json', {
        'split': split, 'seed': args.seed, 'smoke_only': cli.smoke,
        'official_metrics': exact, 'best_epoch': best['epoch'],
        'teacher_sha256': digest(teacher), 'data_sha256': digest(data),
        'original_train_sha256': digest(root / 'official/train.py'),
        'quote_only_python310_compatibility_patch': True,
        'torch_version': torch.__version__, 'seconds': time.time() - start,
    })
    print(json.dumps({'finished': True, 'dataset': cli.dataset, 'metrics': exact,
                      'best_epoch': best['epoch'], 'seconds': time.time() - start}), flush=True)


if __name__ == '__main__':
    main()

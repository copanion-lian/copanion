"""Recompute FLAME metrics from compact predictions and the frozen labels."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--output', required=True)
    p.add_argument('--data', required=True)
    p.add_argument('--evaluation', required=True)
    p.add_argument('--metrics', required=True)
    args = p.parse_args()
    labels = json.loads(Path(args.evaluation).read_text())
    with np.load(args.output, allow_pickle=False) as raw:
        assert str(raw['data_sha256']) == hashlib.sha256(Path(args.data).read_bytes()).hexdigest()
        assert str(raw['evaluation_sha256']) == hashlib.sha256(Path(args.evaluation).read_bytes()).hexdigest()
        users = raw['users']
        top = raw['top_items']
    expected = np.array(labels['users'])
    targets = np.array(labels['targets'])
    assert np.array_equal(users, expected), 'User coverage/order differs from official evaluation'
    assert top.shape == (len(expected), 20)
    assert np.all(top >= 1) and np.all(top <= labels['catalog_size'])
    assert all(len(np.unique(row)) == 20 for row in top)
    hit = top == targets[:, None]
    assert np.all(hit.sum(axis=1) <= 1)
    ranks = np.where(hit.any(axis=1), hit.argmax(axis=1), 20)
    scores = {}
    for k in (1, 5, 10, 20):
        scores[f'HR@{k}'] = float(np.mean(ranks < k))
    for k in (5, 10, 20):
        scores[f'NDCG@{k}'] = float(np.mean(np.where(ranks < k, 1 / np.log2(ranks + 2), 0)))
    Path(args.metrics).write_text(json.dumps(scores, indent=2) + '\n')
    print(json.dumps(scores))


if __name__ == '__main__':
    main()

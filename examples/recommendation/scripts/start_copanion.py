"""Start a steerable local Copanion API only after verified baseline completion."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1] / 'run')
    parser.add_argument('--env-file', type=Path, required=True)
    parser.add_argument('--port', type=int, default=18526)
    args = parser.parse_args()
    root = args.root.resolve()
    env_file = args.env_file.resolve()
    if not env_file.is_file():
        parser.error('--env-file must name an existing local configuration file')
    prepared = json.loads((root / 'ops/prepared.json').read_text())
    if not prepared.get('baseline_ready_for_agent') or not prepared.get('official_metric_parity'):
        parser.error('Complete and verify all six original baselines first')
    env = dict(os.environ, COPANION_ENV_FILE=str(env_file), FILE_BASE_PATH=str(root / 'agent-data'),
               SCHEDULER_ENABLED='false', OMP_NUM_THREADS='4', PYTHONUNBUFFERED='1')
    print(f'Open http://127.0.0.1:{args.port}/ and submit the prompt in {root / "ops/research-prompt.txt"}.', flush=True)
    print('This foreground API supports live user messages. No research is dispatched automatically.', flush=True)
    result = subprocess.run([sys.executable, '-m', 'copanion.main', '--api', '--host', '127.0.0.1', '--port', str(args.port)],
                            cwd=root / 'workspace', env=env)
    raise SystemExit(result.returncode)


if __name__ == '__main__':
    main()

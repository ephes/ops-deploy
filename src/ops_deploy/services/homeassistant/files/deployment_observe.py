"""Bounded normal-role prerequisite/selection metadata; no API or body export."""
import json
import sys
from pathlib import Path


def observe(payload):
    path = Path(payload['path'])
    if payload['kind'] == 'uv':
        return {'exists': path.exists()}
    if payload['kind'] not in ('custom', 'tokens'):
        raise ValueError('unknown observation')
    if not path.exists():
        return {'count': 0}
    value = json.loads(path.read_bytes())
    if payload['kind'] == 'tokens':
        tokens = (value.get('data') or {}).get('refresh_tokens') or []
        return {'count': sum(token.get('token_type') == 'long_lived_access_token' for token in tokens)}
    entries = (value.get('data') or {}).get('entries') or []
    return {'count': sum(entry.get('domain') == 'custom_conversation' for entry in entries)}


def main():
    try:
        result = observe(json.load(sys.stdin))
    except Exception:
        print(json.dumps({'success': False}))
        return 1
    print(json.dumps({'success': True, **result}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

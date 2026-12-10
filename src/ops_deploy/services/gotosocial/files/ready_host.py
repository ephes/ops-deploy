"""Wait for GoToSocial's readiness endpoint (host side, python3 -I): the role's health.yml.

The role polls ``GET /readyz`` with ``ansible.builtin.uri`` (Python), so the
host needs no curl; neither does this check. Argument: JSON with ``url``,
``retries``, ``delay`` and ``timeout``. Exits 0 on a direct HTTP 200. Redirects report the
attempt and status. Exits 1 when all attempts fail.
"""
import json
import sys
import time
import urllib.request


class DirectResponse(urllib.request.HTTPErrorProcessor):
    # Return the listener's response before urllib dispatches redirects or errors.
    def http_response(self, request, response):
        return response

    https_response = http_response


def main(cfg):
    # Loopback only: never through a proxy from the environment.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), DirectResponse())
    last = 'nothing'
    for attempt in range(cfg['retries']):
        try:
            with opener.open(cfg['url'], timeout=cfg['timeout']) as response:
                if response.status == 200:
                    return 0
                if 300 <= response.status < 400:
                    last = f'attempt {attempt + 1}: HTTP {response.status}'
                    if attempt + 1 < cfg['retries']:
                        print(last, file=sys.stderr)
                else:
                    last = cfg['url'] + ' answered ' + str(response.status) + ', expected 200'
        except Exception as exc:
            last = cfg['url'] + ' answered ' + type(exc).__name__ + ', expected 200'
        if attempt + 1 < cfg['retries']:
            time.sleep(cfg['delay'])
    print(last, file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main(json.loads(sys.argv[1])))

"""Shared public-page fetch: Python's urllib first, Windows' built-in curl.exe as fallback on HTTP 403.

Some sites (e.g. Gusto job pages) refuse urllib whatever the headers, yet serve the same public page to curl.
Only a plain 403 falls back; a bot-check challenge, 429 (rate limited) and other errors are raised unchanged so
callers can stop politely. The fallback is never used to get past a challenge.
"""
import shutil
import subprocess
from urllib.error import HTTPError
from urllib.request import Request, urlopen

USER_AGENT = 'Mozilla/5.0 (compatible; personal-recruiting-agent/2.0; single job seeker, light reads of public pages)'


def get(url, limit=2_000_000, accept='*/*', timeout=20, truncate=False):
    """(body bytes, content type, final url). A body over limit raises ValueError, or is cut to limit with truncate=True
    (enough for a page's head and embedded data)."""
    try:
        with urlopen(Request(url, headers={'User-Agent': USER_AGENT, 'Accept': accept}), timeout=timeout) as response:
            body = response.read(limit + 1)
            ctype, final = (response.headers.get_content_type() or '').lower(), response.geturl()
    except HTTPError as error:
        # A bot check (Cloudflare 'cf-mitigated: challenge') is a "no": never retried another way.
        challenged = error.headers is not None and error.headers.get('cf-mitigated')
        if error.code != 403 or challenged or not shutil.which('curl'):
            raise
        body, ctype, final = _curl(url, limit, accept, timeout)
    if len(body) > limit and not truncate:
        raise ValueError('response too large')
    return body[:limit], ctype, final


def _curl(url, limit, accept, timeout):
    marker = b'\n--curl-meta--'
    result = subprocess.run(['curl', '-sL', '--max-time', str(timeout), '--proto', '=https,http',
                             '-A', USER_AGENT, '-H', 'Accept: ' + accept,
                             '-w', marker.decode() + '%{http_code}\t%{content_type}\t%{url_effective}', url],
                            capture_output=True, timeout=timeout + 10,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    body, _, meta = result.stdout.rpartition(marker)
    parts = meta.decode('utf-8', 'replace').split('\t')
    code = int(parts[0]) if parts and parts[0].isdigit() else 0
    if result.returncode or not 200 <= code < 300:
        raise HTTPError(url, code or 403, f'curl fallback failed (HTTP {code}, exit {result.returncode})', None, None)
    ctype = (parts[1] if len(parts) > 1 else '').split(';')[0].strip().lower()
    return body, ctype, (parts[2] if len(parts) > 2 else url)

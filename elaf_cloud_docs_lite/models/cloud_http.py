"""HTTP layer shared by every cloud provider adapter (plain ``requests``, no provider SDK).

* One choke point (:meth:`CloudHttp._send`) for every network call: tests replace it with a mock
  and a guard makes any real network call fail.
* Transient errors (429, 5xx, network) are retried with exponential backoff that honours
  ``Retry-After`` (capped at 60 s, at most 5 tries). A 401 triggers one token refresh.
* Errors become :class:`CloudError` with a kind (auth, forbidden, not_found, conflict,
  rate_limited, server, network, bad_request) and a short provider message. Secrets are
  redacted from every message, and no message contains a request header or body.

Python 3.7 compatible (Odoo 14 runs on 3.7).
"""
import email.utils
import json
import logging
import re
import time

import requests

_logger = logging.getLogger(__name__)

TRANSIENT_STATUS = (429, 500, 502, 503, 504)
MAX_TRIES = 5
MAX_WAIT = 60.0
INTERACTIVE_TIMEOUT = 20
JOB_TIMEOUT = (15, 120)
REDACTED = '***'


class CloudError(Exception):
    """A provider call failed. ``kind`` drives the job state; ``message`` is safe to show."""

    TRANSIENT = ('rate_limited', 'server', 'network')

    def __init__(self, kind, message, status=None, retry_after=None, code=None):
        super(CloudError, self).__init__(message)
        self.kind = kind
        self.message = message
        self.status = status
        self.retry_after = retry_after
        self.code = code

    @property
    def transient(self):
        return self.kind in self.TRANSIENT

    def __str__(self):
        return self.message


def redact(text, secrets):
    """Replace every secret (and anything that looks like a bearer token) in ``text``."""
    if not text:
        return text or ''
    text = str(text)
    for secret in secrets or ():
        if secret and len(secret) >= 4:
            text = text.replace(secret, REDACTED)
    text = re.sub(r'(?i)(bearer|authorization|access_token|refresh_token|client_secret|code_verifier|'
                  r'x-amz-security-token|signature)(["\'=:\s]+)([A-Za-z0-9._~+/=\-]{8,})',
                  lambda m: m.group(1) + m.group(2) + REDACTED, text)
    return text


def parse_retry_after(value, now=None):
    """Seconds to wait from a ``Retry-After`` header (delta seconds or an HTTP date), or None."""
    if value is None or value == '':
        return None
    value = str(value).strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    now = time.time() if now is None else now
    return max(0.0, parsed.timestamp() - now)


def provider_message(response):
    """A short message from a provider error body (JSON or S3 XML); never the request."""
    text = ''
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - any body that is not JSON
        body = None
    if isinstance(body, dict):
        err = body.get('error')
        if isinstance(err, dict):
            text = err.get('message') or err.get('code') or ''
            reasons = [e.get('reason') for e in err.get('errors') or [] if isinstance(e, dict)]
            if reasons and reasons[0]:
                text = '%s (%s)' % (text, reasons[0])
        elif isinstance(err, str):
            text = body.get('error_description') or err
        text = text or body.get('error_summary') or body.get('message') or ''
    if not text:
        raw = getattr(response, 'text', '') or ''
        match = re.search(r'<Message>(.*?)</Message>', raw, re.S)
        if match:
            text = match.group(1)
        match = re.search(r'<Code>(.*?)</Code>', raw, re.S)
        if match:
            text = '%s (%s)' % (text, match.group(1)) if text else match.group(1)
    return (text or '').strip()[:300]


def provider_code(response):
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        return None
    if isinstance(body, dict):
        err = body.get('error')
        if isinstance(err, dict):
            reasons = [e.get('reason') for e in err.get('errors') or [] if isinstance(e, dict)]
            return (reasons and reasons[0]) or err.get('code') or err.get('status') or body.get('error_summary')
        if isinstance(err, str):
            return err
        return body.get('error_summary')
    return None


class CloudHttp(object):
    """Retrying HTTP client. ``secrets`` is a callable returning the strings to redact."""

    def __init__(self, provider_label='', timeout=JOB_TIMEOUT, max_tries=MAX_TRIES, max_wait=MAX_WAIT,
                 sleep=None, secrets=None, translate=None):
        self.provider_label = provider_label
        self.timeout = timeout
        self.max_tries = max(1, int(max_tries))
        self.max_wait = float(max_wait)
        self.sleep = sleep or time.sleep
        self.secrets = secrets or (lambda: ())
        self.translate = translate or (lambda text, *args: text % args if args else text)
        # False: error messages never quote the answer body (endpoints chosen by an administrator).
        self.echo_body = True
        self.calls = 0

    # The only place that touches the network. Tests replace it (see tests/common.py).
    def _send(self, method, url, **kwargs):
        # Never follow a redirect: every provider answers directly, and a redirect could lead a
        # signed request to another host.
        kwargs['allow_redirects'] = False
        return requests.request(method, url, **kwargs)

    def _wait(self, attempt, retry_after):
        if retry_after is not None:
            delay = retry_after
        else:
            delay = min(2 ** attempt, self.max_wait)
        delay = min(max(0.0, float(delay)), self.max_wait)
        if delay:
            self.sleep(delay)
        return delay

    def _error(self, kind, message, status=None, retry_after=None, code=None):
        label = self.provider_label
        text = redact(message, self.secrets())
        if label and not text.startswith(label):
            text = '%s: %s' % (label, text)
        return CloudError(kind, text, status=status, retry_after=retry_after, code=code)

    def classify(self, response):
        """Map a non-2xx response to an error kind."""
        status = response.status_code
        code = provider_code(response)
        if status == 401:
            return 'auth', code
        if status == 403:
            if code in ('rateLimitExceeded', 'userRateLimitExceeded', 'activityRateLimitExceeded',
                        'sharingRateLimitExceeded', 'SlowDown'):
                return 'rate_limited', code
            return 'forbidden', code
        if status == 404:
            return 'not_found', code
        if status in (409, 412):
            return 'conflict', code
        if status == 429 or status == 503 and code == 'SlowDown':
            return 'rate_limited', code
        if status >= 500:
            return 'server', code
        return 'bad_request', code

    def request(self, method, url, expect=None, on_unauthorized=None, ok_status=None, retry=True, **kwargs):
        """Send a request; return the response for a 2xx (or ``ok_status``) answer, else raise.

        ``on_unauthorized`` is called once on a 401 and must return new headers to merge (or
        None to give up). ``ok_status`` lists extra statuses returned as-is (e.g. 308 for
        resumable uploads, 404 for lookups). ``retry=False`` for a request that is not idempotent
        (creating a file): after a network error or a 5xx it is not sent again here, because the
        provider may have stored it; the job looks it up by name before sending it again.
        """
        _ = self.translate
        kwargs.setdefault('timeout', self.timeout)
        headers = dict(kwargs.pop('headers', None) or {})
        refreshed = False
        attempt = 0
        while True:
            attempt += 1
            self.calls += 1
            try:
                response = self._send(method, url, headers=headers, **kwargs)
            except requests.exceptions.RequestException as exc:
                if attempt >= self.max_tries or not retry:
                    raise self._error('network', _("network error (%s)", type(exc).__name__))
                self._wait(attempt, None)
                continue
            status = response.status_code
            if 200 <= status < 300 or (ok_status and status in ok_status):
                return response
            kind, code = self.classify(response)
            if kind == 'auth' and on_unauthorized and not refreshed:
                refreshed = True
                new_headers = on_unauthorized()
                if new_headers:
                    headers.update(new_headers)
                    continue
            retry_after = parse_retry_after(response.headers.get('Retry-After'))
            if kind in CloudError.TRANSIENT:
                # A 429 was refused before any processing: always safe to send again.
                if attempt < self.max_tries and (retry or kind == 'rate_limited'):
                    self._wait(attempt, retry_after)
                    continue
            message = (provider_message(response) if self.echo_body else '') or ('HTTP %s' % status)
            raise self._error(kind, '%s (HTTP %s)' % (message, status), status=status,
                              retry_after=retry_after, code=code)

    def json(self, method, url, **kwargs):
        _ = self.translate
        response = self.request(method, url, **kwargs)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            raise self._error('server', _("unreadable answer (HTTP %s)", response.status_code))


def dumps_ascii(value):
    """JSON for HTTP headers (Dropbox-API-Arg): non-ASCII characters escaped."""
    return json.dumps(value, ensure_ascii=True, separators=(',', ':'))

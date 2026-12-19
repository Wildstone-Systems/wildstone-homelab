"""Thin installation bridge, not an HTTP authentication or lifecycle layer.

Construct InstallController with trusted BackendConfig loaded outside HTTP.
Browser bodies are existing v2 request JSON (at most 16 KiB) and separate v1
approval JSON (at most 2 KiB); no wrapper fields or backend-config selectors.
Use plan(body, stage='publish'), then execute(body, human_approval). Publication
never deploys: obtain plan(body, stage='deploy') and a separate approval afterward.
Keep the same request ID/body and trusted state root for fresh status(body).
Return the backend artifact unchanged: its exact digest is human approval authority.
HTTP integration must enforce loopback-only access, exact Host and Origin and
CSRF protection BEFORE calling these methods. Never expose backend configuration.
"""
import json
import re

from catalog import install_operation
from catalog.installation import InstallRequestV1
from catalog.schema import ValidationError, load_bounded_json


MAX_REQUEST_BYTES = 16384
MAX_APPROVAL_BYTES = 2048


def _bounded(raw, limit):
    if type(raw) not in (str, bytes) or len(raw) > limit:
        raise ValidationError('installation input refused')
    try:
        if type(raw) is str and len(raw.encode('utf-8')) > limit:
            raise ValidationError('installation input refused')
    except UnicodeError:
        raise ValidationError('installation input refused') from None
    return raw


def _refused():
    return {'result': 'refused', 'state': 'unchanged', 'commit': None,
            'reason': 'installation request or approval refused'}


class InstallController:
    def __init__(self, config: install_operation.BackendConfig):
        self._config = config

    def _request(self, raw):
        request = InstallRequestV1.from_json(_bounded(raw, MAX_REQUEST_BYTES))
        if (request.schema_version != 2 or request.catalog.id != 'audiobookshelf'
                or request.project_name != 'audiobookshelf'
                or request.designated_host != self._config.observing_host):
            raise ValidationError('installation selection refused')
        # Backend selection verifies exact revision, declared bindings and route.
        return request

    def plan(self, request_json: str | bytes, *, stage='publish') -> dict:
        try:
            if type(stage) is not str or stage not in ('publish', 'deploy'):
                raise ValidationError('installation stage refused')
            request = self._request(request_json)
        except ValidationError:
            return _refused()
        return install_operation.plan(request.canonical_json, self._config, stage=stage)

    def execute(self, request_json: str | bytes, approval_json: str | bytes) -> dict:
        try:
            request = self._request(request_json)
            approval = load_bounded_json(_bounded(approval_json, MAX_APPROVAL_BYTES))
            if (type(approval) is not dict or set(approval) != {
                    'schema_version', 'stage', 'request_id', 'request_digest', 'plan_digest'}
                    or type(approval['schema_version']) is not int or approval['schema_version'] != 1
                    or type(approval['stage']) is not str or approval['stage'] not in ('publish', 'deploy')
                    or approval['request_id'] != request.request_id
                    or approval['request_digest'] != request.request_sha256
                    or type(approval['plan_digest']) is not str
                    or re.fullmatch(r'[0-9a-f]{64}', approval['plan_digest']) is None):
                raise ValidationError('installation approval refused')
            raw = json.dumps(approval, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        except ValidationError:
            return _refused()
        # Backend checks exact plan digest/fresh facts under its existing lock.
        # Never synthesize approval, plan automatically or chain into deployment.
        return install_operation.execute(request.canonical_json, raw, self._config)

    def status(self, request_json: str | bytes) -> dict:
        try:
            request = self._request(request_json)
        except ValidationError:
            return _refused()
        return install_operation.status(request.canonical_json, self._config)

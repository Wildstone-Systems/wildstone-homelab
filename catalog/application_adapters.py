"""Backend-only registry of checked-in adapters, never an input-selected import.

A second deployment entry's real qualification belongs to milestone 3. The
orchestrator consumes only review/deploy/verify, with no application names.
"""
from functools import lru_cache
from pathlib import Path
import types

from catalog.schema import ValidationError

_REGISTRY = {'audiobookshelf': 'bundled/projects/audiobookshelf/install.py'}


@lru_cache(maxsize=8)
def _module(identifier):
    relative = _REGISTRY.get(identifier)
    if relative is None:
        raise ValidationError('installation: application deployment unsupported')
    path = Path(__file__).parent / relative
    module = types.ModuleType('catalog_checked_in_installer')
    module.__file__ = str(path)
    exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
    return module


class Adapter:
    def __init__(self, identifier, config, request, model, transport):
        module = _module(identifier)
        self._error = module.InstallerError
        basic = request.schema_version == 2
        provider = None if basic else config.credential_provider
        if not basic and provider is None:
            if config.homarr_key_file is None:
                # Credentials are an adapter requirement, not a coordinator
                # prerequisite for every future application. ABS consumes this
                # provider during read-only review and still fails closed.
                def provider():
                    raise ValidationError('installation: credential provider not configured')
            else:
                provider = lambda: module.read_api_key(config.homarr_key_file)
        try:
            self._implementation = module.PublishedAdapter(
                Path(config.repository_root) / 'projects' / request.project_name,
                {b.id: b.path for b in request.bindings}, request.as_dict()['options'],
                request.designated_host, model,
                [config.docker_executable, '--config', transport._private, '--host', config.docker_endpoint],
                config.compose_executable, dict(transport._environment), provider,
                **({'basic': True} if basic else {}))
        except Exception:
            raise ValidationError('installation: application prerequisites refused') from None

    def _call(self, method, *args):
        try:
            return getattr(self._implementation, method)(*args)
        except Exception:
            raise ValidationError('installation: application stage refused') from None

    def review(self): return self._call('review')
    def deploy(self, checkpoint): return self._call('deploy', checkpoint)
    def verify(self): return self._call('verify')

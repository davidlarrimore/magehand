"""Unit tests for magehand (no network, no Docker)."""
import argparse
import base64
import contextlib
import datetime
import errno
import fcntl
import functools
import http.client
import http.server
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import zlib
import zipfile
import hashlib
import urllib.request
from unittest import mock

from magehand import cli as magehand

APP_BUILD = '.github/workflows/build.yaml'  # the template's Build workflow, as GitHub reports its runs

BOT = 'davidlarrimore-bot'
magehand.BOT_NAME[:] = [BOT]  # nor for its bot's name; BotLogin tests the asking
os.environ['MAGEHAND_NO_UPDATE_CHECK'] = '1'  # tests never ask GitHub for the latest version
# Nor for the agents' rules page, which status, check, verify and new refresh in an app checkout; WorkflowRules
# tests the real one.
REFRESH_WORKFLOW = magehand.refresh_workflow
magehand.refresh_workflow = lambda root=None: None
# Nor the coding agents' setup (`agents sync`), which the real refresh_workflow and the session hook run; AgentsSync
# tests the real one, with GitHub, the downloads and Claude Code faked.
REFRESH_AGENTS = magehand.refresh_agents
magehand.refresh_agents = lambda root=None: None
# setup, setup --refresh and skill --install install the design skills from GitHub: never in a test (no network).
# DesignSkills tests the installer itself, with its downloads faked.
magehand.report_design_skills = lambda: True
# Where an app runs comes from homelab-apps hosts.json on GitHub: every app is a lab app unless a test says otherwise
# (HostLookup tests the real lookup, RailwayApps patches it).
HOST_ENTRY = magehand.host_entry
LAB_ENTRY = {'host': 'lab', 'repo': None, 'project': None, 'domain': None, 'dev': None, 'live': False,
             'moving_to': None, 'listed': False, 'problem': None}
magehand.host_entry = lambda name: dict(LAB_ENTRY)

APP = {
    'name': 'demo',
    'pod': {'securityContext': {'runAsUser': 1000, 'runAsGroup': 1000}},
    'spec': {},
    'services': {'ai': {'type': 'llm'}, 'db': {'type': 'postgres'}, 'cache': {'type': 'redis'},
                 'session': {'type': 'secret'}},
    'container': {'command': ['python', '-B', '/app/app.py'], 'ports': [{'containerPort': 9000}], 'env': [
        {'name': 'PORT', 'value': '8000'},
        {'name': 'WEB_DIR', 'value': '/app/web'},
        {'name': 'LLM_KEY', 'valueFrom': {'secretKeyRef': {'name': 'ai-connection', 'key': 'api_key'}}},
        {'name': 'DATABASE_URL', 'valueFrom': {'secretKeyRef': {'name': 'db-connection', 'key': 'uri'}}},
        {'name': 'REDIS_URL', 'valueFrom': {'secretKeyRef': {'name': 'cache-connection', 'key': 'uri'}}},
        {'name': 'SESSION_KEY', 'valueFrom': {'secretKeyRef': {'name': 'session', 'key': 'value'}}},
        {'name': 'OTHER', 'valueFrom': {'secretKeyRef': {'name': 'handmade', 'key': 'x'}}},
    ]},
}
# The state file holds no secret: a database's password is the container's own environment.
LOCAL = {'db': {'port': '5555', 'container': 'magehand-demo-db'},
         'cache': {'port': '6666', 'container': 'magehand-demo-cache'}}
CONTAINER_ENV = {'magehand-demo-db': {'POSTGRES_PASSWORD': 'pw'}, 'magehand-demo-cache': {'VALKEY_PASSWORD': 'rpw'}}


def container_env_fake(name):
    return CONTAINER_ENV.get(name, {})



def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class Plan(unittest.TestCase):
    def test_env_plan(self):
        plan = {e[0]: e[1:] for e in magehand.env_plan(APP)}
        self.assertEqual(plan['PORT'], ('value', '8000'))
        self.assertEqual(plan['LLM_KEY'], ('ai', 'llm', 'api_key'))
        self.assertEqual(plan['DATABASE_URL'], ('db', 'postgres', 'uri'))
        self.assertEqual(plan['SESSION_KEY'], ('session', 'secret', 'value'))
        self.assertEqual(plan['OTHER'], ('unknown', 'handmade'))

    def test_app_port(self):
        self.assertEqual(magehand.app_port(APP), 8000)
        no_port_env = {**APP, 'container': {'ports': [{'containerPort': 9000}], 'env': []}}
        self.assertEqual(magehand.app_port(no_port_env), 9000)

    def test_local_connection(self):
        with mock.patch.object(magehand, 'container_env', container_env_fake):
            pg = magehand.local_connection('postgres', 'db', LOCAL)
            self.assertEqual(pg['uri'], 'postgresql://app:pw@127.0.0.1:5555/app')
            self.assertEqual(magehand.local_connection('redis', 'cache', LOCAL)['uri'],
                             'redis://:rpw@127.0.0.1:6666/0')
        with self.assertRaises(SystemExit):
            magehand.local_connection('postgres', 'db', {})

    def test_no_password_is_in_the_state_the_connection_comes_from_the_container(self):
        self.assertNotIn('pw', json.dumps(LOCAL))
        with mock.patch.object(magehand, 'container_env', lambda _c: {}):    # the container is gone
            with self.assertRaises(SystemExit) as caught:
                magehand.local_connection('postgres', 'db', LOCAL)
        self.assertIn('magehand dev down', str(caught.exception.code))

    def test_an_older_state_file_loses_its_secrets_on_first_read(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(magehand, 'STATE', pathlib.Path(tmp)):
            path = pathlib.Path(tmp) / 'demo.json'
            path.write_text(json.dumps({
                'db': {'password': 'oldpw', 'port': '5555'},                        # a database, old format
                'session': {'value': 'v' * 48},                                      # a generated secret block
                'removed': {'password': 'forgotten'},                                # a block no longer in app.yaml
                'files': {'access_key_id': 'GK1', 'secret_access_key': 's', 'admin_token': 't', 'port': '1'}}))
            state = magehand.local_state('demo')
            self.assertEqual(state, {'db': {'port': '5555', 'container': 'magehand-demo-db'},
                                     'files': {'access_key_id': 'GK1', 'port': '1',
                                               'container': 'magehand-demo-files'}})
            on_disk = path.read_text()                                               # and it is cleaned on disk too
            for leaked in ('oldpw', 'forgotten', 'v' * 48, '"s"', '"t"'):
                self.assertNotIn(leaked, on_disk)
            self.assertEqual(oct(path.stat().st_mode & 0o777), '0o600')

    def test_a_host_run_right_after_upgrading_uses_the_existing_containers_password(self):
        # the legacy state named no container; the password is already in the healthy container's
        # environment, so nothing needs to be reset (and `dev down` would delete the data)
        asked = []

        def env(name):
            asked.append(name)
            return CONTAINER_ENV.get(name, {})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(magehand, 'STATE', pathlib.Path(tmp)), \
                mock.patch.object(magehand, 'container_env', env):
            (pathlib.Path(tmp) / 'demo.json').write_text(json.dumps({
                'db': {'password': 'legacy-pw', 'port': '5555'}, 'cache': {'password': 'legacy-rpw', 'port': '6666'}}))
            app = {**APP, 'container': {**APP['container'], 'env': [
                {'name': 'DATABASE_URL', 'valueFrom': {'secretKeyRef': {'name': 'db-connection', 'key': 'uri'}}},
                {'name': 'REDIS_URL', 'valueFrom': {'secretKeyRef': {'name': 'cache-connection', 'key': 'uri'}}}]}}
            resolved = magehand.resolve_env(app)
            self.assertEqual(resolved['DATABASE_URL'], 'postgresql://app:pw@127.0.0.1:5555/app')
            self.assertEqual(resolved['REDIS_URL'], 'redis://:rpw@127.0.0.1:6666/0')
            self.assertEqual(sorted(set(asked)), ['magehand-demo-cache', 'magehand-demo-db'])
            self.assertNotIn('legacy', (pathlib.Path(tmp) / 'demo.json').read_text())
            self.assertIn('magehand-demo-db', (pathlib.Path(tmp) / 'demo.json').read_text())   # migrated name

    def test_the_container_is_found_from_the_app_name_when_the_state_names_none(self):
        # independent of the migration: a host run knows the app, and the container name is fixed
        with mock.patch.object(magehand, 'container_env', container_env_fake):
            conn = magehand.local_connection('postgres', 'db', {'db': {'port': '5555'}}, app='demo')
        self.assertEqual((conn['password'], conn['host'], conn['port']), ('pw', '127.0.0.1', '5555'))

    def test_an_unreadable_password_recommends_dev_up_before_a_reset(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(magehand, 'STATE', pathlib.Path(tmp)), \
                mock.patch.object(magehand, 'container_env', lambda _c: {}):
            with self.assertRaises(SystemExit) as caught:
                magehand.local_connection('postgres', 'db', {'db': {'port': '5555'}}, app='demo')
        message = str(caught.exception.code)
        self.assertLess(message.index('magehand dev up'), message.index('magehand dev down'))
        self.assertIn('deletes the local data', message)

    def test_a_secret_set_in_the_shell_is_kept_and_unset_one_is_made_per_run(self):
        app = {**APP, 'container': {**APP['container'], 'env': [
            {'name': 'SESSION_KEY', 'valueFrom': {'secretKeyRef': {'name': 'session', 'key': 'value'}}}]}}
        saved = os.environ.pop('SESSION_KEY', None)
        try:
            first = magehand.resolve_env(app)['SESSION_KEY']
            second = magehand.resolve_env(app)['SESSION_KEY']
            self.assertNotEqual(first, second)                         # unset: made for each run
            os.environ['SESSION_KEY'] = 'shell-stable'
            env = magehand.resolve_env(app)
            self.assertNotIn('SESSION_KEY', env)                       # left to the shell, which the child inherits
            self.assertEqual(os.environ['SESSION_KEY'], 'shell-stable')
        finally:
            os.environ.pop('SESSION_KEY', None)
            if saved is not None:
                os.environ['SESSION_KEY'] = saved

    def test_a_secret_block_is_made_for_the_run_and_kept_nowhere(self):
        one = magehand.local_connection('secret', 'session', {})['value']
        two = magehand.local_connection('secret', 'session', {})['value']
        self.assertEqual((len(one), len(two)), (48, 48))
        self.assertNotEqual(one, two)                              # nothing persists it


class FakeLocalGarage:
    """The local Garage's admin API, as far as magehand uses it."""

    def __init__(self):
        self.calls, self.buckets, self.role, self.keys = [], {}, None, {}
        self.fail = set()      # operation names that answer 500
        self.n = 0

    def __call__(self, port, token, method, path, body=None):
        op = path.split('?')[0].replace('/v2/', '')
        query = dict(p.split('=', 1) for p in path.split('?')[1].split('&')) if '?' in path else {}
        self.calls.append((op, body))
        if op in self.fail:
            return 500, None
        if op == 'GetClusterStatus':
            return 200, {'layoutVersion': 0, 'nodes': [{'id': 'n1', 'role': self.role}]}
        if op == 'UpdateClusterLayout':
            self.role = body['roles'][0]
            return 200, {}
        if op == 'ApplyClusterLayout':
            return 200, {}
        if op == 'GetBucketInfo':
            alias = urllib.parse.unquote(query['globalAlias'])
            return (200, {'id': self.buckets[alias]}) if alias in self.buckets else (404, None)
        if op == 'CreateBucket':
            self.buckets[body['globalAlias']] = 'b1'
            return 200, {'id': 'b1'}
        if op in ('UpdateBucket', 'AllowBucketKey'):
            return 200, {}
        if op == 'GetKeyInfo':
            found = self.keys.get(query['id'])
            return (200, {'accessKeyId': query['id'], 'secretAccessKey': found['secret']}) if found else (404, None)
        if op == 'ListKeys':
            return 200, [{'id': i, 'name': k['name']} for i, k in self.keys.items()]
        if op == 'DeleteKey':
            self.keys.pop(query['id'], None)
            return 200, {}
        if op == 'CreateKey':
            self.n += 1
            self.keys[f'GK{self.n}'] = {'name': body['name'], 'secret': f'secret{self.n}'}
            return 200, {'accessKeyId': f'GK{self.n}', 'secretAccessKey': f'secret{self.n}'}
        return 404, None


class LocalBucket(unittest.TestCase):
    """`magehand dev up` runs a Garage for a bucket block and sets it up through its admin API."""

    def setUp(self):
        self.engine_calls = []
        self.engine_env = []
        self.stopped = False       # a container that exists but is not running
        self.garage = FakeLocalGarage()

        self.containers = {}       # name -> the environment it was started with

        def engine(*args, check=True, env=None):
            self.engine_calls.append(args)
            self.engine_env.append(env or {})
            out = mock.Mock(returncode=0)
            out.stdout = ''
            if args[0] == 'port':
                out.stdout = '127.0.0.1:{}\n'.format({'3900': '41000', '3903': '41003'}.get(args[-1], '0'))
            elif args[0] == 'start':
                out.returncode = 0 if self.stopped and args[1] in self.containers else 1
            elif args[0] == 'run':
                self.containers[args[args.index('--name') + 1]] = dict(env or {})
            elif args[0] == 'rm':
                self.containers.pop(args[-1], None)
            elif args[0] == 'inspect':
                out.stdout = json.dumps([f'{k}={v}' for k, v in self.containers.get(args[-1], {}).items()])
            return out
        self.patches = [mock.patch.object(magehand, 'engine', engine),
                        mock.patch.object(magehand, 'garage_admin', self.garage),
                        mock.patch.object(magehand, 'STATE', pathlib.Path(tempfile.mkdtemp()))]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()

    def up(self, state=None, running=False, svc=None):
        state = {} if state is None else state
        with contextlib.redirect_stdout(io.StringIO()):
            magehand.local_bucket({'name': 'demo'}, 'files', svc or {'type': 'bucket'}, state,
                                  'magehand-demo-files', 'magehand-demo', running)
        return state

    def runs(self):
        return [(a, e) for a, e in zip(self.engine_calls, self.engine_env) if a[0] == 'run']  # noqa: B905  # zip(strict=) needs Python 3.10; magehand supports 3.9

    def test_it_starts_the_pinned_garage_on_loopback_with_its_data_in_a_volume(self):
        self.up()
        (run, _), = self.runs()
        self.assertIn(magehand.GARAGE_IMAGE, run)
        self.assertIn('127.0.0.1::3900', run)             # published on loopback only
        self.assertIn('127.0.0.1::3903', run)
        self.assertIn('magehand-demo-files-data:/data', run)     # survives a restart, goes with `down`
        self.assertRegex(magehand.GARAGE_IMAGE, r'@sha256:[0-9a-f]{64}$')

    def test_secrets_never_appear_in_argv(self):
        self.up()
        (run, env), = self.runs()
        self.assertEqual(set(env), {'GARAGE_RPC_SECRET', 'GARAGE_ADMIN_TOKEN'})
        self.assertRegex(env['GARAGE_RPC_SECRET'], r'^[0-9a-f]{64}$')   # Garage wants 32 bytes of hex
        for name in env:
            self.assertIn(name, run)                       # named, as `-e NAME`
        for value in env.values():
            self.assertFalse([a for a in run if value in str(a)], 'a secret value is in argv')

    def test_dev_up_records_no_secret_and_restarts_a_stopped_database(self):
        saved, calls = {}, []

        def engine(*args, check=True, env=None):
            calls.append(args)
            out = mock.Mock(returncode=0)
            out.stdout = '0.0.0.0:5432\n' if args[0] == 'port' else ('false' if args[0] == 'inspect' else '')
            if args[0] == 'start':
                out.returncode = 0               # the container exists, stopped: it is started, not replaced
            return out
        app = {'name': 'demo', 'services': {'db': {'type': 'postgres'}, 'session': {'type': 'secret'}}}
        with mock.patch.object(magehand, 'engine', engine), mock.patch.object(magehand, 'runtime', lambda: 'docker'), \
                mock.patch.object(magehand, 'app_here', lambda _a: app), \
                mock.patch.object(magehand, 'local_state', lambda _n: {}), \
                mock.patch.object(magehand, 'save_local_state', lambda name, data: saved.update(data)), \
                contextlib.redirect_stdout(io.StringIO()):
            magehand.cmd_dev(mock.Mock(action='up', app_flag=None, app=None))
        self.assertEqual(saved, {'db': {'port': '5432', 'container': 'magehand-demo-db'}})   # a port, no secret
        self.assertFalse([c for c in calls if c[0] == 'run'])                                 # started, not recreated

    def test_postgres_and_redis_passwords_are_not_in_argv_either(self):
        state, calls, envs = {}, [], []

        def engine(*args, check=True, env=None):
            calls.append(args)
            envs.append(env or {})
            out = mock.Mock(returncode=0)
            out.stdout = '0.0.0.0:5432\n' if args[0] == 'port' else ('false' if args[0] == 'inspect' else '')
            return out
        app = {'name': 'demo', 'services': {'db': {'type': 'postgres'}, 'cache': {'type': 'redis'}}}
        with mock.patch.object(magehand, 'engine', engine), mock.patch.object(magehand, 'runtime', lambda: 'docker'), \
                mock.patch.object(magehand, 'app_here', lambda _a: app), mock.patch.object(magehand, 'local_state',
                                                                                          lambda _n: state), \
                mock.patch.object(magehand, 'save_local_state', lambda *_a: None), \
                mock.patch.object(magehand, 'block_image', lambda *_a: 'img'), contextlib.redirect_stdout(io.StringIO()):
            magehand.cmd_dev(mock.Mock(action='up', app_flag=None, app=None))
        for argv, env in zip(calls, envs):  # noqa: B905  # zip(strict=) needs Python 3.10; magehand supports 3.9
            if argv[0] == 'run':
                self.assertTrue(env, 'a run with a password passes it through the environment')
                for value in env.values():
                    self.assertFalse([a for a in argv if value in str(a)], f'{argv[:6]} carries a secret in argv')

    def test_it_makes_the_bucket_quota_and_a_key_limited_to_it(self):
        state = self.up()
        ops = [c[0] for c in self.garage.calls]
        for op in ('UpdateClusterLayout', 'ApplyClusterLayout', 'CreateBucket', 'UpdateBucket', 'CreateKey',
                   'AllowBucketKey'):
            self.assertIn(op, ops)
        quota = next(b for o, b in self.garage.calls if o == 'UpdateBucket')
        self.assertEqual(quota['quotas']['maxSize'], magehand.GARAGE_QUOTA)
        allow = next(b for o, b in self.garage.calls if o == 'AllowBucketKey')
        self.assertEqual(allow['permissions'], {'read': True, 'write': True, 'owner': False})
        self.assertEqual((state['files']['bucket'], state['files']['port'], state['files']['access_key_id']),
                         ('demo-files', '41000', 'GK1'))

    def test_a_stopped_container_is_started_again_not_replaced(self):
        state = self.up()
        self.engine_calls.clear()
        self.engine_env.clear()
        self.stopped = True                                # a reboot stopped it; its volume still holds the data
        again = self.up(state=state, running=False)
        self.assertEqual(self.runs(), [])                  # no new container
        self.assertIn(('start', 'magehand-demo-files'), self.engine_calls)
        self.assertNotIn(('rm', '-f', 'magehand-demo-files'), self.engine_calls)
        self.assertEqual(again['files']['access_key_id'], 'GK1')        # the same key, reused

    def test_a_removed_container_keeps_its_data_and_its_key_while_garage_still_has_it(self):
        state = self.up()
        self.containers.clear()                            # the container is gone, its volume is not
        self.engine_calls.clear()
        self.up(state=state, running=False)                # `start` fails: it is started fresh on the volume
        self.assertEqual(len(self.runs()), 1)
        self.assertIn('magehand-demo-files-data:/data', self.runs()[0][0])
        self.assertEqual(state['files']['access_key_id'], 'GK1')    # GetKeyInfo found it: not replaced
        self.assertEqual(len([c for c in self.garage.calls if c[0] == 'CreateKey']), 1)

    def test_a_key_garage_no_longer_has_is_made_again_without_leaving_the_old_one(self):
        state = self.up()
        self.garage.keys.clear()                           # the volume was removed
        self.garage.keys['GKstale'] = {'name': 'magehand:demo-files', 'secret': 'x'}
        again = self.up(state=state, running=True)
        self.assertNotEqual(again['files']['access_key_id'], 'GK1')
        self.assertNotIn('GKstale', self.garage.keys)      # an earlier attempt's key is removed first

    def test_a_running_store_with_a_key_is_not_set_up_again_from_scratch(self):
        state = self.up()
        self.garage.calls.clear()
        self.engine_calls.clear()
        again = self.up(state=state, running=True)
        self.assertEqual(self.runs(), [])
        self.assertNotIn('CreateKey', [c[0] for c in self.garage.calls])
        self.assertEqual(again['files']['access_key_id'], 'GK1')

    def test_a_running_store_we_cannot_read_a_token_from_is_started_again(self):
        self.up(state={'files': {'access_key_id': 'GKx', 'port': '1'}}, running=True)   # unknown container
        self.assertEqual(len(self.runs()), 1)              # no admin token to drive it with

    def test_no_secret_is_written_to_the_state_file(self):
        state = self.up()
        token = self.containers['magehand-demo-files']['GARAGE_ADMIN_TOKEN']
        persisted = json.dumps(state)
        self.assertNotIn(token, persisted)
        self.assertNotIn('secret1', persisted)             # the key's secret
        self.assertNotIn('secret_access_key', state['files'])
        self.assertNotIn('admin_token', state['files'])
        # ... and a run still gets the key's secret, asked of the running Garage
        self.assertEqual(magehand.local_connection('bucket', 'files', state)['secret_access_key'], 'secret1')

    def test_a_stopped_store_is_a_dev_up_away_not_a_crash_with_a_stale_secret(self):
        state = self.up()
        self.containers.clear()                            # gone: nothing to ask
        with self.assertRaises(SystemExit) as caught:
            magehand.local_connection('bucket', 'files', state)
        self.assertIn('magehand dev up', str(caught.exception.code))

    def test_the_longest_app_and_block_names_still_fit_garage_bucket_names(self):
        app, block = 'a' * 40, 'b' * 30
        name = magehand.local_bucket_name(app, block)
        self.assertLessEqual(len(name), 63)
        self.assertRegex(name, r'^[a-z0-9][a-z0-9-]*[a-z0-9]$')
        self.assertEqual(name, magehand.local_bucket_name(app, block))        # stable
        self.assertNotEqual(name, magehand.local_bucket_name(app, 'b' * 29 + 'c'))   # collision-resistant
        self.assertEqual(magehand.local_bucket_name('demo', 'files'), 'demo-files')   # short names are as before

    def test_every_setup_step_is_checked_and_a_retry_repairs_it(self):
        for op in ('UpdateClusterLayout', 'ApplyClusterLayout', 'CreateBucket', 'UpdateBucket', 'CreateKey',
                   'AllowBucketKey'):
            garage = self.garage = FakeLocalGarage()
            magehand.garage_admin = garage                 # the patch holds the first fake: point it at this one
            garage.fail = {op}
            state = {}
            with self.assertRaises(SystemExit, msg=op):
                self.up(state=state)
            self.assertEqual(state, {}, f'{op}: a failed setup must not record a key')
            garage.fail = set()
            again = self.up(state=state)                   # the retry completes
            self.assertTrue(again['files']['access_key_id'], op)
            self.assertEqual(len([k for k in garage.keys.values() if k['name'] == 'magehand:demo-files']), 1, op)

    def test_the_connection_matches_the_platforms_keys(self):
        state = self.up(svc={'type': 'bucket', 'access': 'public'})
        host = magehand.local_connection('bucket', 'files', state)
        self.assertEqual(set(host), {'endpoint', 'bucket', 'access_key_id', 'secret_access_key', 'region',
                                     'access', 'path_style', 'url'})
        self.assertEqual((host['endpoint'], host['region'], host['path_style']),
                         ('http://127.0.0.1:41000', 'garage', 'true'))
        pod = magehand.local_connection('bucket', 'files', state, app_name='demo')
        self.assertEqual(pod['endpoint'], 'http://magehand-demo-files:3900')
        private = magehand.local_connection('bucket', 'files', self.up(svc={'type': 'bucket'}))
        self.assertNotIn('url', private)                  # only a public bucket has a url

    def test_the_builtin_schema_knows_path_style_and_the_public_only_url(self):
        spec = magehand.block_spec({}, 'bucket')           # no catalog: the fallback
        self.assertIn('path_style', spec['keys'])
        self.assertIn('url', spec['keys'])
        self.assertEqual(spec['key_options'], {'url': 'access'})


class FakeS3(http.server.BaseHTTPRequestHandler):
    """An S3 (path-style) with one bucket that checks each request's SigV4 signature itself."""

    store = {}          # key -> (body, headers)
    ACCESS, SECRET, REGION, BUCKET = 'GKtest', 'topsecret', 'garage', 'demo-files'
    PAGE = 2            # list this many per page, to exercise continuation tokens
    seen = []

    def log_message(self, *args):
        pass

    def verified(self, body):
        import hashlib as h, hmac as m
        auth = self.headers.get('Authorization', '')
        try:
            cred = auth.split('Credential=')[1].split(',')[0]
            names = auth.split('SignedHeaders=')[1].split(',')[0].split(';')
            given = auth.split('Signature=')[1]
        except IndexError:
            return False
        key_id, day, region, service, term = cred.split('/')
        if key_id != self.ACCESS or region != self.REGION:
            return False
        path, _, query = self.path.partition('?')
        canon_query = '&'.join(sorted(query.split('&'))) if query else ''
        hdrs = {n: ' '.join(self.headers.get(n if n != 'host' else 'Host', '').split()) for n in names}
        canon = '\n'.join([self.command, path, canon_query, ''.join(f'{n}:{hdrs[n]}\n' for n in names),
                           ';'.join(names), self.headers.get('x-amz-content-sha256')])
        if self.headers.get('x-amz-content-sha256') != h.sha256(body).hexdigest():
            return False
        stamp = self.headers.get('x-amz-date')
        sts = '\n'.join(['AWS4-HMAC-SHA256', stamp, f'{day}/{region}/s3/aws4_request',
                         h.sha256(canon.encode()).hexdigest()])
        k = f'AWS4{self.SECRET}'.encode()
        for part in (day, region, 's3', 'aws4_request'):
            k = m.new(k, part.encode(), h.sha256).digest()
        return m.new(k, sts.encode(), h.sha256).hexdigest() == given

    def reply(self, status, body=b'', headers=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        if not self.verified(body):
            return self.reply(403, b'<Error><Code>SignatureDoesNotMatch</Code><Message>bad signature</Message></Error>')
        path, _, query = self.path.partition('?')
        import urllib.parse as up
        parts = up.unquote(path).lstrip('/').split('/', 1)
        key = parts[1] if len(parts) > 1 else ''
        self.seen.append((self.command, key))
        if self.command == 'PUT':
            self.store[key] = (body, {k.lower(): v for k, v in self.headers.items()})
            return self.reply(200)
        if self.command == 'GET' and key:
            if key not in self.store:
                return self.reply(404, b'<Error><Code>NoSuchKey</Code><Message>no such key</Message></Error>')
            return self.reply(200, self.store[key][0])
        if self.command == 'GET':
            q = dict(up.parse_qsl(query))
            prefix, delim = q.get('prefix', ''), q.get('delimiter', '')
            keys = sorted(k for k in self.store if k.startswith(prefix))
            commons, items = [], []
            for k in keys:
                rest = k[len(prefix):]
                if delim and delim in rest:
                    c = prefix + rest.split(delim)[0] + delim
                    if c not in commons:
                        commons.append(c)
                else:
                    items.append(k)
            start = int(q.get('continuation-token', '0') or 0)
            page = items[start:start + self.PAGE]
            more = start + self.PAGE < len(items)
            xml = '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            for k in page:
                import hashlib as h
                xml += (f'<Contents><Key>{k}</Key><Size>{len(self.store[k][0])}</Size>'
                        f'<ETag>"{h.md5(self.store[k][0]).hexdigest()}"</ETag>'
                        '<LastModified>2026-10-13T12:00:00.000Z</LastModified></Contents>')
            for c in commons:
                xml += f'<CommonPrefixes><Prefix>{c}</Prefix></CommonPrefixes>'
            if more:
                xml += f'<NextContinuationToken>{start + self.PAGE}</NextContinuationToken>'
            xml += '</ListBucketResult>'
            return self.reply(200, xml.encode())
        return self.reply(405)

    do_GET = do_PUT = do_DELETE = handle_any


class BucketCommands(unittest.TestCase):
    """`magehand bucket ls/cp/sync/url` against a fake S3 that verifies SigV4."""

    def setUp(self):
        FakeS3.store, FakeS3.seen = {}, []
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeS3)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.cwd = os.getcwd()
        os.chdir(self.tmp)
        self.access = 'public'
        self.conn = {'endpoint': f'http://127.0.0.1:{self.port}', 'bucket': FakeS3.BUCKET,
                     'access_key_id': FakeS3.ACCESS, 'secret_access_key': FakeS3.SECRET, 'region': FakeS3.REGION,
                     'access': 'public', 'path_style': 'true', 'url': 'https://files.example/demo-dev/files/'}
        self.patches = [mock.patch.object(magehand, 'app_here', lambda name=None: {
                            'name': 'demo', 'services': {'files': {'type': 'bucket', 'access': self.access},
                                                         'db': {'type': 'postgres'}}}),
                        mock.patch.object(magehand, 'app_repo_here', lambda: 'demo'),
                        mock.patch.object(magehand, 'bucket_connection', lambda app, block, env: self.conn)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        os.chdir(self.cwd)
        self.server.shutdown()
        self.server.server_close()

    def run_cmd(self, *argv):
        args = magehand.build_parser().parse_args(['bucket', *argv])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            args.func(args)
        return out.getvalue()

    def die(self, *argv):
        with self.assertRaises(SystemExit) as caught:
            self.run_cmd(*argv)
        return str(caught.exception.code)

    def test_only_the_app_of_this_checkout(self):
        with mock.patch.object(magehand, 'app_repo_here', lambda: None):
            self.assertIn("inside the app's repo", self.die('ls', 'files'))
        for flag in ('--app', '-a'):
            self.assertIn("works only on demo's buckets, not other's", self.die(flag, 'other', 'ls', 'files'))
            self.assertIn('files', self.run_cmd(flag, 'demo', 'usage'))   # its own app: still accepted

    def test_context_is_the_checkouts_app(self):
        seen = []
        with mock.patch.object(magehand, 'app_repo_here', lambda: 'mine'), \
                mock.patch.object(magehand, 'app_here', lambda name=None: seen.append(name) or
                                  {'name': 'mine', 'services': {'files': {'type': 'bucket'}}}):
            self.run_cmd('usage', '--json')
        self.assertEqual(seen, ['mine'])

    def test_usage(self):
        FakeS3.store['a/one.txt'] = (b'x' * 300, 'text/plain')
        FakeS3.store['b.txt'] = (b'y' * 200, 'text/plain')
        data = json.loads(self.run_cmd('usage', '--json'))
        row = data['buckets'][0]
        self.assertEqual((data['app'], row['bucket'], row['objects'], row['bytes'], row['percent']),
                         ('demo', 'files', 2, 500, 0.0))
        self.assertEqual(row['cap_bytes'], 10**9)
        self.assertIn('2 objects, 500 bytes', self.run_cmd('usage', 'files'))

    def test_usage_unknown_bucket_and_none(self):
        self.assertIn('not a bucket block', self.die('usage', 'db'))
        self.access = 'internal'
        out = self.run_cmd('--env', 'dev', 'usage')
        self.assertIn('internal: reachable only with --env local', out)
        # asked for by name, the connection error is the answer (the mocked connection allows it here)
        self.assertIn('files', self.run_cmd('--env', 'local', 'usage'))

    def test_the_signer_reproduces_awss_published_s3_example(self):
        import hashlib
        h = magehand.s3_sign('GET', 'examplebucket.s3.amazonaws.com', '/test.txt', '', hashlib.sha256(b'').hexdigest(),
                             'AKIAIOSFODNN7EXAMPLE', 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY', 'us-east-1',
                             {'range': 'bytes=0-9'}, when=datetime.datetime(2013, 5, 24, tzinfo=datetime.timezone.utc))
        self.assertTrue(h['authorization'].endswith(
            'Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41'))

    def test_cp_uploads_with_type_cache_control_and_prints_the_public_url(self):
        pathlib.Path('latest.json').write_text('{"ok": true}')
        out = self.run_cmd('cp', 'latest.json', 'files/data/latest.json', '--cache-control', 'max-age=60')
        body, headers = FakeS3.store['data/latest.json']
        self.assertEqual(body, b'{"ok": true}')
        self.assertEqual(headers['content-type'], 'application/json')    # guessed from the key
        self.assertEqual(headers['cache-control'], 'max-age=60')
        self.assertIn('uploaded 12 bytes to files/data/latest.json', out)
        self.assertIn('public: https://files.example/demo-dev/files/data/latest.json', out)

    def test_cp_with_a_trailing_slash_keeps_the_file_name_and_spaces_sign_correctly(self):
        pathlib.Path('my report.txt').write_text('hi')
        self.run_cmd('cp', 'my report.txt', 'files/reports/', '--content-type', 'text/plain;  charset=utf-8')
        self.assertIn('reports/my report.txt', FakeS3.store)             # signed and decoded correctly

    def test_cp_downloads_atomically(self):
        pathlib.Path('up.bin').write_bytes(b'\x00\x01binary')
        self.run_cmd('cp', 'up.bin', 'files/b/up.bin')
        out = self.run_cmd('cp', 'files/b/up.bin', 'down.bin')
        self.assertEqual(pathlib.Path('down.bin').read_bytes(), b'\x00\x01binary')
        self.assertFalse(pathlib.Path('down.bin.part').exists())
        self.assertIn('downloaded 8 bytes', out)

    def test_a_download_never_touches_a_neighbouring_part_file_or_a_symlinks_target(self):
        pathlib.Path('up.bin').write_bytes(b'new bytes')
        self.run_cmd('cp', 'up.bin', 'files/b/up.bin')
        # an unrelated file that used to be the temporary path
        pathlib.Path('target.bin.part').write_bytes(b'someone else')
        # a symlink at the destination whose target must not be overwritten
        pathlib.Path('real.txt').write_bytes(b'precious')
        os.symlink('real.txt', 'target.bin')
        self.run_cmd('cp', 'files/b/up.bin', 'target.bin')
        self.assertEqual(pathlib.Path('target.bin.part').read_bytes(), b'someone else')
        self.assertEqual(pathlib.Path('real.txt').read_bytes(), b'precious')
        self.assertEqual(pathlib.Path('target.bin').read_bytes(), b'new bytes')
        self.assertEqual(sorted(p.name for p in pathlib.Path('.').glob('.target.bin.*')), [])   # no temp left

    def test_a_failed_download_leaves_no_temporary_file(self):
        pathlib.Path('up.bin').write_bytes(b'x')
        self.run_cmd('cp', 'up.bin', 'files/b/up.bin')
        with mock.patch.object(magehand.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.run_cmd('cp', 'files/b/up.bin', 'out.bin')
        self.assertEqual([p.name for p in pathlib.Path('.').iterdir() if p.name.startswith('.out.bin')], [])
        self.assertFalse(pathlib.Path('out.bin').exists())

    def test_bucket_key_is_remote_even_when_a_local_directory_has_the_same_name(self):
        pathlib.Path('files').mkdir()
        pathlib.Path('files/key').write_text('a local file that must not win')
        pathlib.Path('up.txt').write_text('payload')
        self.run_cmd('cp', 'up.txt', 'files/')                       # the documented trailing-slash upload
        self.assertEqual(FakeS3.store['up.txt'][0], b'payload')
        self.run_cmd('cp', 'up.txt', 'files/key')                    # a key that exists locally is still remote
        self.assertEqual(FakeS3.store['key'][0], b'payload')
        self.assertEqual(pathlib.Path('files/key').read_text(), 'a local file that must not win')

    def test_a_local_path_that_starts_with_a_bucket_name_is_written_with_dot_slash(self):
        pathlib.Path('files').mkdir()
        pathlib.Path('files/page.html').write_text('<p>x</p>')
        out = self.run_cmd('cp', './files/page.html', 'files/site/page.html')
        self.assertIn('uploaded 8 bytes to files/site/page.html', out)
        self.run_cmd('cp', 'files/site/page.html', './files/copy.html')
        self.assertEqual(pathlib.Path('files/copy.html').read_text(), '<p>x</p>')
        self.assertIn('starts with a bucket name', self.die('cp', 'files/a', 'files/b'))

    def test_every_action_can_print_one_json_object(self):
        pathlib.Path('up.json').write_text('{}')
        pathlib.Path('d').mkdir()
        pathlib.Path('d/x.txt').write_text('x')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            up = json.loads(self.run_cmd('cp', 'up.json', 'files/up.json', '--json'))
            down = json.loads(self.run_cmd('cp', 'files/up.json', 'got.json', '--json'))
            sync = json.loads(self.run_cmd('sync', 'd', 'files/d', '--json'))
            url = json.loads(self.run_cmd('url', 'files/up.json', '--json'))
        self.assertEqual((up['action'], up['direction'], up['bucket'], up['key'], up['bytes'], up['content_type']),
                         ('cp', 'upload', 'files', 'up.json', 2, 'application/json'))
        self.assertEqual(up['url'], 'https://files.example/demo-dev/files/up.json')
        self.assertEqual((down['direction'], down['bytes'], down['file']), ('download', 2, 'got.json'))
        self.assertEqual((sync['action'], sync['uploaded'], sync['unchanged'], sync['dry_run']),
                         ('sync', ['d/x.txt'], 0, False))
        self.assertEqual((url['action'], url['url']), ('url', 'https://files.example/demo-dev/files/up.json'))
        self.assertIn('uploaded d/x.txt', err.getvalue())               # progress went to stderr, not stdout

    def test_a_missing_object_says_why(self):
        self.assertIn('NoSuchKey', self.die('cp', 'files/nope', 'x'))

    def test_ls_lists_one_level_with_prefixes_and_pages(self):
        for key in ('a.txt', 'b.txt', 'c.txt', 'docs/x.md', 'docs/y.md'):
            FakeS3.store[key] = (key.encode(), {})
        out = self.run_cmd('ls', 'files')
        self.assertIn('PRE  docs/', out)
        for name in ('a.txt', 'b.txt', 'c.txt'):                    # three files across two pages
            self.assertIn(name, out)
        self.assertNotIn('docs/x.md', out)
        deep = self.run_cmd('ls', 'files/docs/')
        self.assertIn('docs/x.md', deep)
        everything = json.loads(self.run_cmd('ls', 'files', '-r', '--json'))
        self.assertEqual([o['key'] for o in everything['objects']], ['a.txt', 'b.txt', 'c.txt', 'docs/x.md', 'docs/y.md'])

    def test_sync_uploads_what_changed_and_never_deletes(self):
        site = pathlib.Path('site')
        (site / 'css').mkdir(parents=True)
        (site / 'index.html').write_text('<h1>hi</h1>')
        (site / 'css' / 'a.css').write_text('body{}')
        FakeS3.store['site/old.txt'] = (b'stays', {})
        self.assertIn('2 file(s), 0 unchanged', self.run_cmd('sync', 'site', 'files/site'))
        self.assertIn('site/css/a.css', FakeS3.store)
        FakeS3.seen.clear()
        (site / 'index.html').write_text('<h1>changed</h1>')
        out = self.run_cmd('sync', 'site', 'files/site')
        self.assertIn('1 file(s), 1 unchanged', out)
        self.assertEqual([k for m, k in FakeS3.seen if m == 'PUT'], ['site/index.html'])
        self.assertIn('site/old.txt', FakeS3.store)                  # nothing is deleted
        self.assertEqual(FakeS3.store['site/index.html'][1]['content-type'], 'text/html')

    def test_sync_dry_run_uploads_nothing(self):
        pathlib.Path('d').mkdir()
        pathlib.Path('d/x.txt').write_text('x')
        out = self.run_cmd('sync', 'd', 'files/p', '--dry-run')
        self.assertIn('would upload p/x.txt', out)
        self.assertEqual(FakeS3.store, {})

    def test_url_is_the_public_url_and_private_has_none(self):
        self.assertEqual(self.run_cmd('url', 'files/a b.json').strip(), 'https://files.example/demo-dev/files/a%20b.json')
        self.access = 'private'
        self.conn.pop('url')
        self.conn['access'] = 'private'
        self.assertIn('no public URL', self.die('url', 'files/a.json'))

    def test_a_service_that_is_not_a_bucket_lists_the_ones_that_are(self):
        message = self.die('ls', 'db')
        self.assertIn("'db' is not a bucket block", message)
        self.assertIn('files', message)

    def test_a_signature_the_server_refuses_is_reported_not_swallowed(self):
        self.conn['secret_access_key'] = 'wrong'
        self.assertIn('SignatureDoesNotMatch', self.die('ls', 'files'))


class BucketConnection(unittest.TestCase):
    """Where the keys come from: the local store, OpenBao for dev and prod, never for an internal one remotely."""

    APP = {'name': 'demo', 'services': {'files': {'type': 'bucket', 'access': 'private'},
                                        'scratch': {'type': 'bucket', 'access': 'internal'}}}

    def test_dev_and_prod_read_their_own_openbao_path(self):
        seen = []

        def bao(method, path, token=None, body=None, soft=False):
            seen.append(path)
            return 200, {'data': {'data': {'endpoint': 'https://r2', 'bucket': 'b'}}}
        with mock.patch.object(magehand, 'bao', bao), mock.patch.object(magehand, 'valid_token', lambda: 't'):
            magehand.bucket_connection(self.APP, 'files', 'dev')
            magehand.bucket_connection(self.APP, 'files', 'prod')
        self.assertEqual(seen, ['apps/data/demo-dev/bucket-files', 'apps/data/demo/bucket-files'])

    def test_an_internal_bucket_is_not_reachable_from_a_laptop(self):
        with self.assertRaises(SystemExit) as caught:
            magehand.bucket_connection(self.APP, 'scratch', 'dev')
        self.assertIn('only inside the cluster', str(caught.exception.code))
        self.assertIn('--env local', str(caught.exception.code))

    def test_not_provisioned_yet_says_so(self):
        with mock.patch.object(magehand, 'bao', lambda *a, **k: (404, None)), \
                mock.patch.object(magehand, 'valid_token', lambda: 't'):
            with self.assertRaises(SystemExit) as caught:
                magehand.bucket_connection(self.APP, 'files', 'dev')
        self.assertIn('not provisioned in dev yet', str(caught.exception.code))

    def test_local_needs_dev_up(self):
        with mock.patch.object(magehand, 'local_state', lambda _n: {}):
            with self.assertRaises(SystemExit) as caught:
                magehand.bucket_connection(self.APP, 'files', 'local')
        self.assertIn('magehand dev up', str(caught.exception.code))

    def test_app_summary_says_where_a_bucket_lives(self):
        lines = ' '.join(magehand.bucket_summary('demo', 'files', {'type': 'bucket', 'access': 'public'}))
        self.assertIn('https://files.davidlarrimore.com/demo-dev/files/', lines)
        self.assertIn('Garage', ' '.join(magehand.bucket_summary('demo', 's', {'type': 'bucket', 'access': 'internal'})))


class Resolve(unittest.TestCase):
    def setUp(self):
        self.saved = (magehand.bao, magehand.valid_token, magehand.local_state, magehand.container_env)
        self.paths = []
        magehand.valid_token = lambda: 'tok'
        magehand.local_state = lambda _name: LOCAL
        magehand.container_env = container_env_fake

        def fake_bao(method, path, token=None, body=None):
            self.paths.append(path)
            return 200, {'data': {'data': {'api_key': 'sk-test', 'base_url': 'https://llm.lab/v1'}}}
        magehand.bao = fake_bao
        self.cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)

    def tearDown(self):
        magehand.bao, magehand.valid_token, magehand.local_state, magehand.container_env = self.saved
        os.chdir(self.cwd)
        self.tmp.cleanup()
        os.environ.pop('PORT', None)

    def test_resolves_every_source(self):
        env = magehand.resolve_env(APP)
        self.assertEqual(env['LLM_KEY'], 'sk-test')
        self.assertEqual(env['DATABASE_URL'], 'postgresql://app:pw@127.0.0.1:5555/app')
        self.assertEqual(len(env['SESSION_KEY']), 48)              # made for this run
        self.assertNotIn('OTHER', env)
        self.assertEqual(self.paths, ['apps/data/demo-dev/llm-ai'])

    def test_precedence(self):
        pathlib.Path('.magehand.env').write_text('# local\nWEB_DIR=./web\nPORT=7000\n')
        os.environ['PORT'] = '7100'
        env = magehand.resolve_env(APP)
        self.assertEqual(env['WEB_DIR'], './web')     # .magehand.env over the manifest
        self.assertEqual(env['PORT'], '7100')         # the caller's environment over both

    def test_container_mode_is_exactly_the_pod(self):
        pathlib.Path('.magehand.env').write_text('WEB_DIR=./web\n')
        os.environ['PORT'] = '7100'
        env = magehand.resolve_env(APP, container=True)
        self.assertEqual(env['WEB_DIR'], '/app/web')  # no host overrides
        self.assertEqual(env['PORT'], '8000')
        self.assertEqual(env['DATABASE_URL'], 'postgresql://app:pw@magehand-demo-db:5432/app')
        self.assertEqual(env['REDIS_URL'], 'redis://:rpw@magehand-demo-cache:6379/0')

    def bucket_app(self):
        return {**APP, 'services': {**APP['services'], 'files': {'type': 'bucket'}},
                'container': {'env': [{'name': 'S3_ENDPOINT',
                                       'valueFrom': {'secretKeyRef': {'name': 'files-connection', 'key': 'endpoint'}}}]}}

    def test_bucket_value_from_magehand_env_is_kept(self):
        pathlib.Path('.magehand.env').write_text('S3_ENDPOINT=http://127.0.0.1:9000\n')
        env = magehand.resolve_env(self.bucket_app())
        self.assertEqual(env['S3_ENDPOINT'], 'http://127.0.0.1:9000')

    def test_bucket_value_from_the_shell_is_not_blocked(self):
        os.environ['S3_ENDPOINT'] = 'http://127.0.0.1:9000'
        try:
            env = magehand.resolve_env(self.bucket_app())   # no SystemExit
        finally:
            os.environ.pop('S3_ENDPOINT')
        self.assertNotIn('S3_ENDPOINT', env)   # the shell's value reaches the app on its own

    def test_bucket_without_a_local_store_warns_and_does_not_stop(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            env = magehand.resolve_env(self.bucket_app())   # no SystemExit: a bucket is not needed to start
        self.assertNotIn('S3_ENDPOINT', env)
        self.assertIn('no local object store', err.getvalue())
        self.assertIn('magehand dev up', err.getvalue())

    def test_bucket_with_a_local_store_gets_its_keys(self):
        local = {**LOCAL, 'files': {'port': '4444', 'admin_port': '4445', 'bucket': 'demo-files',
                                    'access_key_id': 'GKx', 'container': 'magehand-demo-files',
                                    'access': 'private'}}   # no secret on disk: it is asked of Garage
        asked = lambda port, token, method, path, body=None: (200, {'secretAccessKey': 's3cret'})  # noqa: E731
        with mock.patch.object(magehand, 'local_state', lambda _n: local), \
                mock.patch.object(magehand, 'container_env', lambda _c: {'GARAGE_ADMIN_TOKEN': 't'}), \
                mock.patch.object(magehand, 'garage_admin', asked):
            env = magehand.resolve_env(self.bucket_app())
            self.assertEqual(env['S3_ENDPOINT'], 'http://127.0.0.1:4444')
            env = magehand.resolve_env(self.bucket_app(), container=True)   # over the app's Docker network
            self.assertEqual(env['S3_ENDPOINT'], 'http://magehand-demo-files:3900')

    def test_missing_key_fails(self):
        bad = {**APP, 'container': {'env': [
            {'name': 'X', 'valueFrom': {'secretKeyRef': {'name': 'ai-connection', 'key': 'nope'}}}]}}
        with self.assertRaises(SystemExit):
            magehand.resolve_env(bad)


class MissingKey(unittest.TestCase):
    """No dev key in OpenBao: say why (not registered, not deployed, being created) instead of a bare 404."""

    def setUp(self):
        self.saved = magehand.APPS_DIR, magehand.bao, magehand.valid_token, magehand.local_state, magehand.container_env
        self.apps = tempfile.TemporaryDirectory()
        magehand.APPS_DIR = self.apps.name
        magehand.bao = lambda *_a, **_k: (404, None)
        magehand.valid_token = lambda: 'tok'
        magehand.local_state = lambda _name: LOCAL
        magehand.container_env = container_env_fake

    def tearDown(self):
        magehand.APPS_DIR, magehand.bao, magehand.valid_token, magehand.local_state, magehand.container_env = self.saved
        self.apps.cleanup()

    def register(self, app_yaml):
        (pathlib.Path(self.apps.name) / 'apps/demo').mkdir(parents=True)
        (pathlib.Path(self.apps.name) / 'apps/demo/app.yaml').write_text(app_yaml)

    def message(self):
        with self.assertRaises(SystemExit) as ctx:
            magehand.resolve_env(APP, container=True)
        return str(ctx.exception.code)

    def test_not_registered(self):
        text = self.message()
        self.assertIn("isn't registered", text)
        self.assertIn('registers by itself', text)
        self.assertIn("Never use another app's key", text)

    def test_block_not_deployed_yet(self):
        self.register('services:\n  db: {type: postgres}\n')
        self.assertIn('not deployed yet', self.message())

    def test_deployed_key_being_created(self):
        self.register('services:\n  ai: {type: llm}\n')
        self.assertIn("hasn't created its key yet", self.message())

    def test_key_states(self):
        self.assertEqual(magehand.llm_key_state('demo', 'ai', None), 'unregistered')
        self.assertEqual(magehand.llm_key_state('demo', 'ai', {'services': {}}), 'undeployed')
        self.assertEqual(magehand.llm_key_state('demo', 'ai', {'services': {'ai': {'type': 'llm'}}}), 'deployed')


class RunAsAnotherApp(unittest.TestCase):
    def test_refuses_another_apps_env_in_an_app_checkout(self):
        saved = magehand.app_checkout, magehand.load_app
        magehand.app_checkout = lambda root=None: 'elvis'
        magehand.load_app = lambda name, root=None: magehand.die('loaded ' + name)
        try:
            parser = magehand.build_parser()
            with self.assertRaises(SystemExit) as ctx:
                magehand.cmd_run(parser.parse_args(['run', '-a', 'demo', '--', 'true']))
            self.assertIn("on demo's keys and budget", str(ctx.exception.code))
            with self.assertRaises(SystemExit) as ctx:  # its own name is fine
                magehand.cmd_run(parser.parse_args(['run', '-a', 'elvis', '--', 'true']))
            self.assertIn('loaded elvis', str(ctx.exception.code))
        finally:
            magehand.app_checkout, magehand.load_app = saved


class AppScope(unittest.TestCase):
    """In an app's checkout, app commands act on that app only (no app bleed); elsewhere the app is named."""

    def checkout(self, tmp, origin, app=True):
        root = git_checkout(pathlib.Path(tmp), origin)
        if app:
            (root / 'ui-check.yaml').write_text('web_ui: false\n')
        return root

    def test_the_origin_must_be_the_owners_repo_on_github(self):
        for origin, expected in (('git@github.com:davidlarrimore/elvis.git', 'elvis'),
                                 ('https://github.com/davidlarrimore/elvis', 'elvis'),
                                 ('https://x-access-token:abc@github.com/davidlarrimore/elvis.git', 'elvis'),
                                 ('https://github.com/example/elvis.git', None),
                                 ('https://notgithub.com/davidlarrimore/elvis.git', None)):
            with tempfile.TemporaryDirectory() as tmp:
                root = self.checkout(tmp, origin)
                self.assertEqual(magehand.remote_repo(root), expected, origin)
                self.assertEqual(magehand.app_checkout(root), expected, origin)

    def test_in_an_app_checkout_only_that_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.checkout(tmp, 'git@github.com:davidlarrimore/elvis.git')
            self.assertEqual(magehand.scoped_app('app', None, root), 'elvis')
            self.assertEqual(magehand.scoped_app('app', 'elvis', root), 'elvis')
            with self.assertRaises(SystemExit) as ctx:
                magehand.scoped_app('release', 'demo', root, why='it would release that app to production')
            self.assertIn("acts on elvis only, not demo (it would release that app to production)",
                          str(ctx.exception.code))
            (root / 'sub').mkdir()  # anywhere inside the checkout
            with self.assertRaises(SystemExit):
                magehand.scoped_app('status', 'demo', root / 'sub')

    def test_outside_an_app_checkout_the_app_is_named(self):
        with tempfile.TemporaryDirectory() as tmp:  # a platform repo
            root = git_checkout(pathlib.Path(tmp), 'git@github.com:davidlarrimore/homelab-apps.git')
            self.assertEqual(magehand.scoped_app('check', 'demo', root), 'demo')
        with tempfile.TemporaryDirectory() as tmp:  # another owner's app repo is not an app checkout
            root = self.checkout(tmp, 'https://github.com/example/elvis.git')
            self.assertEqual(magehand.scoped_app('status', 'demo', root), 'demo')
            with self.assertRaises(SystemExit) as ctx:
                magehand.scoped_app('status', None, root)
            self.assertIn("not in a checkout of one of davidlarrimore's repos", str(ctx.exception.code))
        with tempfile.TemporaryDirectory() as tmp:  # not a git checkout at all
            self.assertEqual(magehand.scoped_app('app', 'demo', pathlib.Path(tmp)), 'demo')

    def test_check_accepts_the_repos_own_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.checkout(tmp, 'git@github.com:davidlarrimore/lab-website.git', app=False)
            (root / 'deploy').mkdir()
            (root / 'deploy/app.yaml').write_text('app: lab\nservices: {}\n')
            self.assertEqual(magehand.scoped_app('check', 'lab-website', root, repo_name=True), 'lab-website')
            with self.assertRaises(SystemExit):
                magehand.scoped_app('run', 'lab-website', root)
            with self.assertRaises(SystemExit):
                magehand.scoped_app('check', 'demo', root, repo_name=True)

    def test_every_app_command_refuses_another_app_in_a_checkout(self):
        argvs = (['app', 'demo'], ['status', 'demo', '--no-cluster'], ['release', 'demo', '--dry-run'],
                 ['dev', 'status', 'demo'], ['check', 'demo'], ['run', '-a', 'demo', '--', 'true'],
                 ['bucket', '-a', 'demo', 'usage'], ['job', '-a', 'demo', 'ls'])
        with tempfile.TemporaryDirectory() as tmp:
            root = self.checkout(tmp, 'git@github.com:davidlarrimore/elvis.git')
            cwd = os.getcwd()
            os.chdir(root)
            try:
                with mock.patch.object(magehand, 'load_app', lambda *a, **k: self.fail('loaded an app')), \
                        mock.patch.dict(os.environ, {'MAGEHAND_NO_UPDATE_CHECK': '1'}):
                    for argv in argvs:
                        with self.assertRaises(SystemExit) as ctx, \
                                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                            magehand.main(argv)
                        self.assertIn("this checkout is elvis's code", str(ctx.exception.code), argv)
            finally:
                os.chdir(cwd)

    def test_every_command_that_takes_an_app_goes_through_the_scope(self):
        """A new command with -a/--app can't skip the check: its function must use one of the resolvers."""
        import inspect
        magehand.build_parser()
        resolvers = ('scoped_app(', 'bucket_app(', 'job_app(', 'app_repo_here(', 'checkout_app(')

        def takes_app(parser):
            subs = [act for act in parser._actions if isinstance(act, argparse._SubParsersAction)]
            return (any(act.dest in ('app', 'app_flag') for act in parser._actions)
                    or any(takes_app(p) for act in subs for p in act.choices.values()))
        checked = []
        for name, parser in magehand.SUBPARSERS.items():
            if takes_app(parser):
                source = inspect.getsource(parser.get_default('func'))
                self.assertTrue(any(r in source for r in resolvers), name)
                checked.append(name)
        self.assertTrue({'app', 'status', 'release', 'dev', 'check', 'run', 'bucket', 'job'} <= set(checked), checked)


class WithoutGh(unittest.TestCase):
    """A machine with GITHUB_TOKEN and no gh (the agents' VM) reads GitHub through its API, as gh would show it."""

    def setUp(self):
        self.calls = []
        self.replies = {}
        patches = [mock.patch.object(magehand.shutil, 'which', lambda name: None),
                   mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'tok'}),
                   mock.patch.object(magehand, 'github_request', self.request)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop('GH_TOKEN', None)

    def request(self, method, path, body=None, accept='application/vnd.github+json'):
        self.calls.append((method, path, body, accept))
        return self.replies.get(path, (404, '{"message": "Not Found"}'))

    def test_a_read_is_the_api_with_gh_output(self):
        self.replies['repos/o/r'] = (200, json.dumps({'private': True, 'archived': False, 'full_name': 'o/r'}))
        self.assertEqual(magehand.gh_cli('api', 'repos/o/r', '--jq', '.private, .archived'), (0, 'true\nfalse\n', ''))
        self.assertEqual(magehand.gh_cli('api', 'repos/o/r', '--jq', '.full_name'), (0, 'o/r\n', ''))
        self.assertEqual(magehand.gh_cli('api', 'repos/o/r')[1], self.replies['repos/o/r'][1])
        magehand.gh_cli('api', '-H', 'Accept: application/vnd.github.raw', 'repos/o/r')
        self.assertEqual(self.calls[-1], ('GET', 'repos/o/r', None, 'application/vnd.github.raw'))

    def test_errors_read_as_gh_reports_them(self):
        code, _, err = magehand.gh_cli('api', 'repos/o/missing')
        self.assertEqual(code, 1)
        self.assertIn('HTTP 404', err)  # callers tell "missing" from "unknown" by this

    def test_graphql_queries_with_typed_variables(self):
        self.replies['graphql'] = (200, '{"data": {"x": 1}}')
        code, out, _ = magehand.gh_cli('api', 'graphql', '-f', 'query=query { x }', '-f', 'owner=o', '-F', 'n=5')
        self.assertEqual((code, json.loads(out)), (0, {'data': {'x': 1}}))
        self.assertEqual(self.calls[-1][2], {'query': 'query { x }', 'variables': {'owner': 'o', 'n': 5}})
        self.replies['graphql'] = (200, '{"errors": [{"message": "bad field"}]}')
        self.assertEqual(magehand.gh_cli('api', 'graphql', '-f', 'query=query { y }'), (1, '', 'bad field'))

    def test_writes_and_unknown_forms_still_need_gh(self):
        for args in (('api', '-X', 'PUT', 'repos/o/r/contents/x', '-f', 'message=m'),
                     ('api', 'repos/o/r/pulls/1/requested_reviewers', '-f', 'reviewers[]=bot'),
                     ('api', 'graphql', '-f', 'query=mutation { x }'),
                     ('api', 'repos/o/r', '--jq', '.a + " " + .b'),
                     ('api', '--paginate', 'repos/o/r/issues'),
                     ('release', 'create', 'v1.0.0', '-R', 'o/r'),
                     ('pr', 'ready', '1', '-R', 'o/r'),
                     ('pr', 'list', '-R', 'o/r', '--head', 'b', '--state', 'all', '--json', 'author')):
            with self.assertRaises(SystemExit) as ctx:
                magehand.gh_cli(*args)
            self.assertIn('with only GITHUB_TOKEN, magehand reads GitHub but cannot do this', str(ctx.exception.code))
        self.assertEqual(self.calls, [])

    def test_a_read_only_gh_does_says_why(self):
        """`pr view` (pr ready, pr watch) has no API reader: the reason names the token, not just a missing gh."""
        code, _, why = magehand.gh_probe('pr', 'view', '19', '--json', 'number')
        self.assertIsNone(code)
        self.assertEqual(why, 'the GitHub CLI (gh) is not installed (with only GITHUB_TOKEN, magehand reads GitHub '
                              'but cannot do this)')
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(magehand.gh_probe('pr', 'view', '19')[2], 'the GitHub CLI (gh) is not installed')

    def test_pr_commands_refuse_without_gh(self):
        for action in ('ready', 'watch'):
            with self.assertRaises(SystemExit) as ctx:
                magehand.cmd_pr(magehand.build_parser().parse_args(['pr', action, '19']))
            self.assertEqual(str(ctx.exception.code), f'magehand: `magehand pr {action}` needs the GitHub CLI: '
                             '`brew install gh`, then `gh auth login` (with only GITHUB_TOKEN, magehand reads GitHub '
                             'but cannot do this)')
        self.assertEqual(self.calls, [])

    def test_release_names_the_token_not_gh(self):
        self.assertEqual(magehand.github_identity(), 'token')
        with mock.patch.object(magehand.shutil, 'which', lambda name: '/usr/bin/gh'):
            self.assertEqual(magehand.github_identity(), 'gh')

    def test_no_token_no_fallback(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit) as ctx:
                magehand.gh_cli('api', 'repos/o/r')
        self.assertEqual(str(ctx.exception.code), 'magehand: needs the GitHub CLI: `brew install gh`, then `gh auth login`')

    def test_pr_list_in_gh_shape(self):
        node = {'number': 7, 'state': 'MERGED', 'mergedAt': '2026-01-01T00:00:00Z', 'title': 't', 'body': 'b',
                'commits': {'nodes': [{'commit': {'statusCheckRollup': {'contexts': {'nodes': [
                    {'__typename': 'CheckRun', 'name': 'validate', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'},
                    {'__typename': 'StatusContext', 'context': 'ci', 'state': 'FAILURE'}]}}}}]}}
        self.replies['graphql'] = (200, json.dumps({'data': {'repository': {'pullRequests': {'nodes': [node]}}}}))
        code, out, _ = magehand.gh_cli('pr', 'list', '-R', 'o/homelab-apps', '--head', 'deploy-dev/elvis',
                                       '--state', 'all', '--limit', '10', '--json',
                                       'number,state,mergedAt,title,body,statusCheckRollup')
        prs = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(prs[0]['number'], 7)
        self.assertEqual(magehand.failing_checks(prs[0]['statusCheckRollup']), ['ci'])
        self.assertEqual(self.calls[-1][2]['variables'],
                         {'owner': 'o', 'name': 'homelab-apps', 'head': 'deploy-dev/elvis', 'n': 10})
        self.replies['graphql'] = (200, json.dumps({'data': {'repository': {'pullRequests': {'nodes': [
            {'number': 8, 'state': 'OPEN', 'title': 'x'}]}}}}))
        _, out, _ = magehand.gh_cli('pr', 'list', '-R', 'o/r', '--head', 'b', '--state', 'all', '--limit', '10',
                                    '--json', 'number,state,title')
        self.assertEqual(json.loads(out), [{'number': 8, 'state': 'OPEN', 'title': 'x'}])


class SessionRenewal(unittest.TestCase):
    """A running session is renewed when it runs low, so a working day needs one sign-in."""

    def renew(self, left, reply):
        calls = []

        def bao(method, path, token=None, body=None, soft=False):
            calls.append((method, path, body))
            return reply
        with mock.patch.object(magehand, 'bao', bao):
            return magehand.renewed('tok', left), calls

    def test_renewed_when_low(self):
        left, calls = self.renew(600, (200, {'auth': {'lease_duration': 3600}}))
        self.assertEqual(left, 3600)
        self.assertEqual(calls, [('POST', 'auth/token/renew-self', {'increment': '1h'})])

    def test_left_alone_when_not_low_signed_out_or_never_expiring(self):
        for before in (3000, None, magehand.NO_EXPIRY):
            left, calls = self.renew(before, (200, {'auth': {'lease_duration': 3600}}))
            self.assertEqual((left, calls), (before, []))

    def test_at_the_maximum_or_on_failure_the_time_left_stands(self):
        self.assertEqual(self.renew(600, (200, {'auth': {'lease_duration': 600}}))[0], 600)  # 8h reached
        self.assertEqual(self.renew(600, (403, None))[0], 600)
        self.assertEqual(self.renew(600, (0, None))[0], 600)  # unreachable


class Container(unittest.TestCase):
    def test_hardened_and_secrets_by_name_only(self):
        env = {'LLM_KEY': 'sk-secret', 'PORT': '8000'}
        args = magehand.container_args(APP, env, 'magehand/demo:local', 8000, ['llm.lab.davidlarrimore.com:192.0.2.5'], [])
        joined = ' '.join(args)
        self.assertNotIn('sk-secret', joined)
        self.assertIn('-e LLM_KEY', joined)
        for flag in ('--read-only', '--cap-drop ALL', '--security-opt no-new-privileges', '--user 1000:1000',
                     '-p 127.0.0.1:8000:8000', '--network magehand-demo',
                     '--add-host llm.lab.davidlarrimore.com:192.0.2.5'):
            self.assertIn(flag, joined)
        self.assertEqual(args[args.index('--entrypoint') + 1:], ['python', 'magehand/demo:local', '-B', '/app/app.py'])

    def test_explicit_command_replaces_the_pods(self):
        args = magehand.container_args(APP, {}, 'img', 8000, [], ['sh', '-c', 'true'])
        self.assertNotIn('--entrypoint', args)
        self.assertEqual(args[-4:], ['img', 'sh', '-c', 'true'])

    def test_lab_hosts(self):
        saved = magehand.socket.gethostbyname
        magehand.socket.gethostbyname = lambda h: '127.0.0.1' if h.startswith('llm.') else '192.0.2.7'
        try:
            hosts = magehand.lab_hosts({'A': 'https://llm.lab.davidlarrimore.com/v1',
                                        'B': 'https://x.lab.davidlarrimore.com', 'C': 'https://example.com', 'D': 'plain'})
        finally:
            magehand.socket.gethostbyname = saved
        self.assertEqual(hosts, ['llm.lab.davidlarrimore.com:host-gateway', 'x.lab.davidlarrimore.com:192.0.2.7'])


class Doctor(unittest.TestCase):
    def test_unreachable_lab_points_to_setup(self):
        import contextlib
        import io
        saved = (magehand.urllib.request.urlopen, magehand.github_token, magehand.github_file, magehand.saved_token)

        def no_route(*_a, **_k):
            raise OSError('connection refused')
        magehand.urllib.request.urlopen = no_route
        magehand.github_token = lambda: 't'
        magehand.github_file = lambda *_a, **_k: 'x'
        magehand.saved_token = lambda: None
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                magehand.main(['doctor'])
        finally:
            (magehand.urllib.request.urlopen, magehand.github_token, magehand.github_file,
             magehand.saved_token) = saved
        self.assertIn('magehand setup', out.getvalue())


def shell_words(line):
    """`line` as a POSIX shell splits it, operators (`>`, `|`, `;`) as their own words."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)



def as_if_hooked(test):
    """doctor, run in this checkout (magehand's own repo), also checks its pre-push hook (homelab#611): tests that
    aren't about the hook see it installed."""
    patch = mock.patch.object(magehand, 'doctor_hook', lambda: None)
    patch.start()
    test.addCleanup(patch.stop)


class Everything:
    """A container that holds every commit: `pr ready` tests that aren't about verify see the head verified."""
    def __contains__(self, item):
        return True


class LocalNetworkBlocked(unittest.TestCase):
    """macOS Local Network privacy: "No route to host" for this Python while Apple's curl gets an answer."""

    def setUp(self):
        as_if_hooked(self)

    def blocked(self, error, curl=0, platform='darwin'):
        def urlopen(*_a, **_k):
            raise error
        curls = []

        def run(argv, **_k):
            curls.append(argv)
            return subprocess.CompletedProcess(argv, curl, b'', b'')
        with mock.patch.object(magehand.sys, 'platform', platform), \
                mock.patch.object(magehand.urllib.request, 'urlopen', urlopen), \
                mock.patch.object(magehand.subprocess, 'run', run):
            return magehand.local_network_blocked(), curls

    no_route = urllib.error.URLError(OSError(errno.EHOSTUNREACH, 'No route to host'))

    def test_no_route_here_while_curl_answers(self):
        found, curls = self.blocked(self.no_route)
        self.assertTrue(found)
        self.assertEqual(curls[0][0], '/usr/bin/curl')  # Apple's, which the permission doesn't apply to

    def test_anything_else_is_not_the_permission(self):
        self.assertFalse(self.blocked(self.no_route, curl=7)[0])  # curl can't reach it either: the network
        self.assertFalse(self.blocked(urllib.error.URLError(OSError(errno.ECONNREFUSED, 'refused')))[0])
        self.assertFalse(self.blocked(urllib.error.URLError(socket.gaierror(8, 'nodename nor servname')))[0])
        self.assertEqual(self.blocked(self.no_route, platform='linux'), (False, []))

    def upgrade(self, versions, fails=()):
        """`magehand upgrade` from 0.54.0 with 0.54.1 released; `versions` is what the executable reports after
        each install; `fails`, the install commands (by first or last words) that exit 1. Returns (code, out, runs)."""
        runs, reported = [], list(versions)

        def run(argv, **_k):
            if argv[1:] == ['version']:
                return subprocess.CompletedProcess(argv, 0, stdout=reported.pop(0) + '\n')
            runs.append(argv)
            code = 1 if any(list(f) in (argv[:len(f)], argv[-len(f):]) for f in fails) \
                else 2 if argv[1:2] == ['setup'] else 0
            return subprocess.CompletedProcess(argv, code)
        with mock.patch.object(magehand, 'install_method', lambda *a: 'uv'), \
                mock.patch.object(magehand, 'installed_version', lambda: '0.54.0'), \
                mock.patch.object(magehand, 'latest_version', lambda **k: '0.54.1'), \
                mock.patch.object(magehand, 'skill_installed', lambda: False), \
                mock.patch.object(magehand.pathlib.Path, 'is_file', lambda _p: True), \
                mock.patch.object(magehand.subprocess, 'run', run):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    magehand.main(['upgrade'])
                    code = 0
                except SystemExit as stop:  # die(): the message is the exit value
                    code = stop.code if isinstance(stop.code, int) else 1
                    out.write('' if isinstance(stop.code, int) or stop.code is None else str(stop.code))
        return code or 0, out.getvalue(), runs

    def test_upgrade_checks_it_got_the_latest(self):
        # 2026-11-11: uv's cached index predated 0.54.1, `uv tool upgrade` changed nothing and exited 0, and
        # upgrade said `now: magehand 0.54.0`, `next: nothing`
        code, out, runs = self.upgrade(['0.54.0', '0.54.1'])
        self.assertEqual(code, 0, out)
        python = magehand.os.path.realpath(magehand.sys.executable)
        self.assertEqual(runs[0], ['uv', 'tool', 'install', '--force', '--refresh-package', 'magehand',
                                   '--python', python, 'magehand@latest'])
        self.assertEqual(runs[1], ['uv', 'tool', 'install', '--force', '--refresh-package', 'magehand',
                                   '--python', python, 'magehand>=0.54.1'])
        self.assertIn('did not see 0.54.1', out)
        self.assertIn('now: magehand 0.54.1', out)
        # the upgrade saw it: nothing more
        code, out, runs = self.upgrade(['0.54.1'])
        self.assertEqual((code, [r[-1] for r in runs if r[1:2] != ['setup']]), (0, ['magehand@latest']))
        self.assertIn('now: magehand 0.54.1', out)

    def test_upgrade_never_pins_an_exact_version(self):
        # 2026-11-12: the fallback installed magehand==0.54.1; uv keeps that specifier, so every later
        # `uv tool upgrade` said "Nothing to upgrade", exited 0, and upgrade said `next: nothing`
        for method in ('uv', 'pipx', 'venv'):
            self.assertFalse(any('==' in a for a in magehand.UPGRADE_COMMANDS[method] + magehand.PIN_COMMANDS[method]('1.2.3')),
                             method)
        self.assertNotIn('upgrade', magehand.UPGRADE_COMMANDS['uv'])  # `tool upgrade` keeps an old pin

    def test_upgrade_says_so_when_it_still_cannot_get_the_latest(self):
        code, out, _ = self.upgrade(['0.54.0'], fails=[('magehand>=0.54.1',)])
        self.assertEqual(code, 1)  # PyPI not serving it yet: the message names the command to run again
        self.assertIn('again in a few minutes', out)
        # the command to run again survives a shell: `>=` unquoted would redirect to a file `=0.54.1` (#100 review)
        again = re.search(r'`([^`]*magehand>=[^`]*)` again', out).group(1)
        self.assertEqual(shell_words(again)[-1], 'magehand>=0.54.1')
        code, out, _ = self.upgrade(['0.54.0', '0.54.0'])
        self.assertEqual(code, 1)
        self.assertIn('still magehand 0.54.0 after installing 0.54.1', out)
        self.assertEqual(shell_words(re.search(r'run `([^`]*)`', out).group(1))[-1], 'magehand>=0.54.1')
        self.assertNotIn('now: magehand', out)

    def test_doctor_names_the_permission(self):
        def urlopen(*_a, **_k):
            raise self.no_route
        with mock.patch.object(magehand.sys, 'platform', 'darwin'), \
                mock.patch.object(magehand.urllib.request, 'urlopen', urlopen), \
                mock.patch.object(magehand.subprocess, 'run', lambda argv, **k: subprocess.CompletedProcess(argv, 0)), \
                mock.patch.object(magehand, 'github_token', lambda: 't'), \
                mock.patch.object(magehand, 'saved_token', lambda: None), \
                mock.patch.object(magehand, 'current_repo', lambda *a: None), \
                mock.patch.object(magehand, 'configured_runtime', lambda: 'none'), \
                mock.patch.object(magehand, 'choose_runtime', lambda configured, found: None):
            code, out, _ = CommandLine.run_main(self, 'doctor', '--json')
        checks = json.loads(out)['checks']
        reach = next(c for c in checks if c['check'].startswith('reach '))
        self.assertEqual((code, reach['ok']), (1, False))
        self.assertIn('Privacy & Security > Local Network', reach['hint'])
        self.assertIn('session server', reach['hint'])  # magehand#122: it can outlive the app, and keeps the block
        signin = next(c for c in checks if c['check'].startswith('signed in'))
        self.assertEqual(signin['hint'], "not checked: can't reach OpenBao from here")  # it may well be serving

    def test_nothing_says_apple_s_python_gets_through(self):
        # magehand#122: it is blocked like any other, so moving onto it changed the machine and fixed nothing
        root = pathlib.Path(__file__).resolve().parent.parent
        for text in ((root / 'README.md').read_text(), pathlib.Path(magehand.__file__).read_text()):
            self.assertNotRegex(text, r"Apple's (own )?(Python )?is exempt|onto Apple's Python|macOS exempts")

    def test_doctor_names_an_unhealthy_openbao_not_setup(self):
        # magehand#67's review: an HTTP error is an answer, so neither setup nor the permission is the fix
        def urlopen(*_a, **_k):
            raise magehand.urllib.error.HTTPError('u', 503, 'sealed', {}, None)
        with mock.patch.object(magehand.urllib.request, 'urlopen', urlopen), \
                mock.patch.object(magehand, 'github_token', lambda: 't'), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: ''), \
                mock.patch.object(magehand, 'install_method', lambda: 'uv'), \
                mock.patch.object(magehand, 'saved_token', lambda: None), \
                mock.patch.object(magehand, 'current_repo', lambda *a: None), \
                mock.patch.object(magehand, 'configured_runtime', lambda: 'none'), \
                mock.patch.object(magehand, 'choose_runtime', lambda configured, found: None):
            code, out, _ = CommandLine.run_main(self, 'doctor', '--json')
        reach = next(c for c in json.loads(out)['checks'] if c['check'].startswith('reach '))
        self.assertEqual((code, reach['ok']), (1, False))
        self.assertIn('OpenBao answered HTTP 503 (sealed)', reach['hint'])
        self.assertNotIn('magehand setup', reach['hint'])
        signin = next(c for c in json.loads(out)['checks'] if c['check'].startswith('signed in'))
        self.assertEqual(signin['hint'], 'not checked: OpenBao is not serving')  # `magehand login` can't work now


class Setup(unittest.TestCase):
    def setUp(self):
        self.names = ('reachable', 'lab_health', 'lab_address', 'dns_answer', 'sudo_write_resolver', 'github_token',
                      'saved_token', 'cmd_login', 'shutil', 'install_skill', 'local_network_blocked')
        self.saved = {n: getattr(magehand, n) for n in self.names}
        magehand.local_network_blocked = lambda: False
        magehand.lab_health = lambda: 200
        self.skills = []  # never the real ~/.claude
        magehand.install_skill = lambda: self.skills.append(1) or []
        self.saved_platform = magehand.sys.platform
        magehand.sys.platform = 'darwin'
        magehand.github_token = lambda: 't'
        magehand.saved_token = lambda: None
        self.logins = []
        magehand.cmd_login = lambda _a: self.logins.append(1)
        magehand.lab_address = lambda _h: '127.0.0.1'
        self.written = []
        magehand.sudo_write_resolver = lambda server: self.written.append(server)
        self.saved_sleep = magehand.time.sleep
        magehand.time.sleep = lambda _s: None

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(magehand, n, v)
        magehand.sys.platform = self.saved_platform
        magehand.time.sleep = self.saved_sleep

    def run_setup(self, args):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            magehand.main(['setup', *args])

    def test_already_reachable_changes_nothing(self):
        magehand.reachable = lambda: True
        self.run_setup([])
        self.assertEqual(self.written, [])
        self.assertEqual(self.logins, [1])
        self.assertEqual(self.skills, [1])

    def test_points_lab_lookups_at_the_given_dns(self):
        magehand.reachable = lambda: bool(self.written)
        magehand.dns_answer = lambda server, host: '192.0.2.10'
        self.run_setup(['--dns', '192.0.2.1'])
        self.assertEqual(self.written, ['192.0.2.1'])

    def test_a_local_network_block_is_named_not_blamed_on_dns(self):
        # the lab resolves and curl reaches it, but macOS refuses this Python: --dns would change nothing
        magehand.reachable = lambda: False
        magehand.local_network_blocked = lambda: True
        magehand.lab_address = lambda _h: '192.0.2.10'
        with mock.patch.object(magehand, 'detect_runtimes', lambda: {}), \
                mock.patch.object(magehand.subprocess, 'run', side_effect=AssertionError('ran something')), \
                self.assertRaises(SystemExit) as stop:  # nothing is reinstalled: no Python gets around it (magehand#122)
            self.run_setup([])
        self.assertIn('Privacy & Security > Local Network', str(stop.exception))
        self.assertNotIn('--dns', str(stop.exception))
        self.assertEqual((self.written, self.logins), ([], []))

    def test_refuses_a_dns_that_does_not_know_the_lab(self):
        magehand.reachable = lambda: False
        magehand.dns_answer = lambda server, host: '127.0.0.1'
        with self.assertRaises(SystemExit):
            self.run_setup(['--dns', '192.0.2.1'])
        self.assertEqual(self.written, [])

    def test_an_unhealthy_openbao_is_not_blamed_on_dns(self):
        # magehand#67's review: a sealed OpenBao (HTTP 503) answers, so DNS and the network are fine
        magehand.lab_health = lambda: 503
        magehand.reachable = lambda: True
        with self.assertRaises(SystemExit) as stop:
            self.run_setup([])
        self.assertEqual((self.written, self.logins, self.skills), ([], [], [1]))  # skill still installed
        message = str(stop.exception)
        self.assertIn('setup is done except for sign-in: OpenBao answered HTTP 503 (sealed)', message)
        self.assertIn('`magehand setup` again once it is back', message)
        self.assertNotIn('--dns', message)

    def test_lab_health_tells_an_answer_from_no_answer(self):
        def urlopen(status=None, error=None):
            def fake(*_a, **_k):
                if error:
                    raise error
                return mock.Mock(status=status)
            return fake
        sealed = magehand.urllib.error.HTTPError('u', 503, 'sealed', {}, None)
        for fake, health, reach in ((urlopen(200), 200, True), (urlopen(error=sealed), 503, True),
                                    (urlopen(error=magehand.urllib.error.URLError('no dns')), None, False),
                                    (urlopen(error=TimeoutError()), None, False)):
            with mock.patch.object(magehand.urllib.request, 'urlopen', fake), \
                    mock.patch.object(magehand, 'lab_health', self.saved['lab_health']), \
                    mock.patch.object(magehand, 'reachable', self.saved['reachable']):
                self.assertEqual((magehand.lab_health(), magehand.reachable()), (health, reach))


class ProxyHeaders(unittest.TestCase):
    def test_injects_identity_and_strips_client_headers(self):
        seen = {}

        class Echo(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.update({k.lower(): v for k, v in self.headers.items()})
                body = b'ok'
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        backend = http.server.HTTPServer(('127.0.0.1', 0), Echo)
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        magehand.PROXY_PORT = free_port()
        proxy = magehand.start_proxy(backend.server_address[1], {'email': 'me@example.com', 'uid': 'u1',
                                                                 'username': 'me', 'groups': 'homelab-admins'})
        try:
            req = urllib.request.Request(f'http://127.0.0.1:{magehand.PROXY_PORT}/x',
                                         headers={'X-authentik-email': 'forged@example.com'})
            with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310  # local test server
                self.assertEqual(resp.read(), b'ok')
        finally:
            proxy.shutdown()
            proxy.server_close()
            backend.shutdown()
            backend.server_close()
        self.assertEqual(seen['x-authentik-email'], 'me@example.com')
        self.assertEqual(seen['x-authentik-uid'], 'u1')
        self.assertEqual(seen['x-authentik-groups'], 'homelab-admins')


class AgentIdentity(unittest.TestCase):
    """A lab agent (MAGEHAND_AGENT_TOKEN): its own dev token from a file the lab renews, dev only, and *.lab names
    sent to MAGEHAND_LAB_ADDRESS."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = pathlib.Path(self.dir.name, 'builder.json')
        for name, value in (('AGENT_TOKEN', str(self.path)), ('app_checkout', lambda root=None: None),
                            ('current_app', lambda root=None: 'demo')):
            patch = mock.patch.object(magehand, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def token(self, value='agent-tok', left=600):
        self.path.write_text(json.dumps({'username': 'homelab-builder', 'access_token': value,
                                         'expires_at': int(time.time()) + left}))

    def run_main(self, *argv):
        return AppApi.run_main(self, *argv)

    def test_the_token_comes_from_the_file_each_time(self):
        self.token('first')
        self.assertEqual(magehand.api_session_token()[0], 'first')
        self.token('second')  # the lab's timer replaced it
        self.assertEqual(magehand.api_token()[0], 'second')
        self.assertFalse(magehand.api_rejected('second'))  # never asks authentik's userinfo

    def test_a_missing_or_expired_token_says_the_lab_renews_it_and_never_offers_a_sign_in(self):
        for prepare in (lambda: None, lambda: self.token(left=-5), lambda: self.path.write_text('not json')):
            self.path.unlink(missing_ok=True)
            prepare()
            with mock.patch.object(magehand, 'cmd_login', lambda a: self.fail('offered a sign-in')), \
                    mock.patch.object(sys.stdin, 'isatty', lambda: True), \
                    self.assertRaises(SystemExit) as caught:
                magehand.api_session_token()
            self.assertIn('homelab-agent-token', str(caught.exception))

    def test_a_token_put_in_the_variable_itself_is_never_printed(self):
        """#160: MAGEHAND_AGENT_TOKEN names a file. Set to the token by mistake, the error says so without the value."""
        jwt = 'eyJhbGciOiJSUzI1NiJ9.' + 'eyJzdWIiOiJ0ZXN0In0' * 4 + '.' + 'c2lnbmF0dXJl' * 8
        for value in (jwt, 'x' * 80):
            with mock.patch.object(magehand, 'AGENT_TOKEN', value), self.assertRaises(SystemExit) as caught:
                magehand.api_session_token()
            self.assertNotIn(value, str(caught.exception))
            self.assertIn('must name the token file', str(caught.exception))
        # Missing, expired or unreadable: the value isn't printed either, and the message names the lab's timer.
        for prepare in (lambda: None, lambda: self.token(left=-5)):
            self.path.unlink(missing_ok=True)
            prepare()
            with self.assertRaises(SystemExit) as caught:
                magehand.api_session_token()
            self.assertNotIn(str(self.path), str(caught.exception))
            self.assertIn('homelab-agent-token', str(caught.exception))

    def test_dev_requests_carry_the_agents_token(self):
        self.token('agent-tok')
        calls = []
        with mock.patch.object(magehand, 'api_call',
                               lambda url, method, headers, body: calls.append((url, headers)) or (200, {}, b'ok')):
            code, out, _ = self.run_main('api', '-a', 'demo', '/api/health')
        self.assertEqual(code, 0)
        self.assertEqual(calls, [('https://demo-dev.lab.davidlarrimore.com/api/health',
                                  {'User-Agent': 'magehand', 'Authorization': 'Bearer agent-tok'})])

    def test_production_release_and_sign_in_are_refused_before_anything_is_sent(self):
        self.token()
        sent = []
        with mock.patch.object(magehand, 'api_call', lambda *a: sent.append(a) or (200, {}, b'')), \
                mock.patch.object(magehand, 'bao', lambda *a, **k: sent.append(a) or (200, {})), \
                mock.patch.object(magehand, 'plan_release', lambda *a, **k: sent.append(a) or {}):
            for argv in (('api', '-a', 'demo', '/', '--prod'), ('release', '--dry-run'), ('login',)):
                code, _, err = self.run_main(*argv)
                self.assertEqual(code, 1, argv)
                self.assertIn("is the owner's", err, argv)
        self.assertEqual(sent, [])

    def test_a_refused_token_names_the_agents_group_not_magehand_login(self):
        self.token()
        signin = (302, {'Location': 'https://auth.davidlarrimore.com/application/o/authorize/?x=1'}, b'')
        with mock.patch.object(magehand, 'api_call', lambda *a: signin):
            code, _, err = self.run_main('api', '-a', 'demo', '/')
        self.assertEqual(code, 1)
        self.assertIn('homelab-agents', err)
        self.assertNotIn('magehand login', err)

    def test_api_token_names_a_short_token_and_says_it_is_dev_only(self):
        self.token('agent-tok', left=540)  # under api token's 10 minutes: the timer replaces it within 5
        code, out, err = self.run_main('api', 'token')
        self.assertEqual(code, 1)
        self.assertIn('left', err)
        self.assertNotIn('missing or expired', err)
        self.token('agent-tok', left=840)
        code, out, err = self.run_main('api', 'token')
        self.assertEqual((code, out.strip()), (0, 'agent-tok'))
        self.assertIn('dev apps only, as the agent', err)
        self.assertNotIn('production', err)

    def test_an_agents_run_gets_its_own_model_key_and_never_reads_openbao(self):
        key = pathlib.Path(self.dir.name, 'llm-key')
        key.write_text('sk-agent\n')
        app = {'name': 'demo', 'services': {'ai': {'type': 'llm', 'models': ['m1', 'm2'], 'search': True}}}
        with mock.patch.object(magehand, 'AGENT_LLM_KEY', str(key)), \
                mock.patch.object(magehand, 'bao', lambda *a, **k: self.fail('read OpenBao')):
            self.assertEqual(magehand.agent_llm_connection(app, 'ai'),
                             {'api_key': 'sk-agent', 'base_url': 'https://llm.lab.davidlarrimore.com/v1',
                              'models': 'm1,m2', 'search_url': 'https://llm.lab.davidlarrimore.com/v1/search/exa'})

    def test_an_agents_block_without_models_gets_the_catalog_default_and_no_search(self):
        key = pathlib.Path(self.dir.name, 'llm-key')
        key.write_text('sk-agent')
        catalog = 'models:\n  - {id: small}\n  - {id: big, default: true}\n'
        with mock.patch.object(magehand, 'AGENT_LLM_KEY', str(key)), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: catalog):
            got = magehand.agent_llm_connection({'services': {'ai': {'type': 'llm'}}}, 'ai')
        self.assertEqual((got['models'], 'search_url' in got), ('big', False))

    def test_resolve_env_under_an_agent_puts_its_key_in_the_apps_variable(self):
        key = pathlib.Path(self.dir.name, 'llm-key')
        key.write_text('sk-agent')
        app = {**APP, 'services': {'ai': {'type': 'llm', 'models': ['m1']}},
               'container': {**APP['container'], 'env': [
                   {'name': 'LLM_KEY', 'valueFrom': {'secretKeyRef': {'name': 'ai-connection', 'key': 'api_key'}}},
                   {'name': 'LLM_URL', 'valueFrom': {'secretKeyRef': {'name': 'ai-connection', 'key': 'base_url'}}}]}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(magehand, 'STATE', pathlib.Path(tmp)), \
                mock.patch.object(magehand, 'AGENT_LLM_KEY', str(key)), \
                mock.patch.object(magehand, 'valid_token', lambda: self.fail('signed in')), \
                mock.patch.dict('os.environ', {}, clear=False):
            os.environ.pop('LLM_KEY', None)
            env = magehand.resolve_env(app)
        self.assertEqual((env['LLM_KEY'], env['LLM_URL']), ('sk-agent', 'https://llm.lab.davidlarrimore.com/v1'))

    def test_a_container_reaches_lab_names_at_the_lab_address_without_resolving_them(self):
        with mock.patch.object(magehand, 'LAB_ADDRESS', '192.0.2.10'), \
                mock.patch.object(magehand.socket, 'gethostbyname', lambda h: self.fail('resolved ' + h)):
            hosts = magehand.lab_hosts({'U': 'https://llm.lab.davidlarrimore.com/v1', 'X': 'https://example.com'})
        self.assertEqual(hosts, ['llm.lab.davidlarrimore.com:192.0.2.10'])

    def test_a_host_run_stops_when_the_apps_own_lookup_would_give_loopback(self):
        parser = magehand.build_parser()
        env = {'LLM_URL': 'https://llm.lab.davidlarrimore.com/v1'}
        started = []
        for resolved, stops in (('127.0.0.1', True), ('192.0.2.10', False)):
            with mock.patch.object(magehand, 'LAB_ADDRESS', '192.0.2.10'), \
                    mock.patch.object(magehand, 'app_here', lambda name: {'name': 'demo'}), \
                    mock.patch.object(magehand, 'scoped_app', lambda *a, **k: 'demo'), \
                    mock.patch.object(magehand, 'resolve_env', lambda app, container=False: dict(env)), \
                    mock.patch.object(magehand.socket, 'gethostbyname', lambda h, r=resolved: r), \
                    mock.patch.object(magehand.subprocess, 'Popen',
                                      lambda *a, **k: started.append(a) or mock.Mock(wait=lambda: 0)), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                magehand.cmd_run(parser.parse_args(['run', '--no-proxy', '--', 'true']))
            if stops:
                self.assertIn('--container', str(caught.exception.code))
                self.assertEqual(started, [])
            else:
                self.assertEqual((caught.exception.code, len(started)), (0, 1))

    def test_no_models_anywhere_is_told_not_started_with_an_empty_list(self):
        key = pathlib.Path(self.dir.name, 'llm-key')
        key.write_text('sk-agent')
        with mock.patch.object(magehand, 'AGENT_LLM_KEY', str(key)), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: None), self.assertRaises(SystemExit) as caught:
            magehand.agent_llm_connection({'services': {'ai': {'type': 'llm'}}}, 'ai')
        self.assertIn('no models', str(caught.exception))

    def test_models_and_search_are_read_as_the_key_broker_reads_them(self):
        key = pathlib.Path(self.dir.name, 'llm-key')
        key.write_text('sk-agent')
        with mock.patch.object(magehand, 'AGENT_LLM_KEY', str(key)):
            got = magehand.agent_llm_connection(
                {'services': {'ai': {'type': 'llm', 'models': ['b', 'a', 'b'], 'search': 'true'}}}, 'ai')
        self.assertEqual((got['models'], 'search_url' in got), ('a,b', True))

    def test_an_agent_without_a_model_key_is_told_and_nothing_is_read(self):
        empty = pathlib.Path(self.dir.name, 'empty')
        empty.write_text('')
        for setting in (None, str(pathlib.Path(self.dir.name, 'missing')), str(empty)):
            with mock.patch.object(magehand, 'AGENT_LLM_KEY', setting), self.assertRaises(SystemExit) as caught:
                magehand.agent_llm_connection({'services': {'ai': {'type': 'llm', 'models': ['m']}}}, 'ai')
            self.assertIn('tell the owner', str(caught.exception))

    def test_lab_names_connect_to_the_lab_address_and_nothing_else_does(self):
        seen = []
        with mock.patch.object(magehand, 'LAB_ADDRESS', '192.0.2.10'), \
                mock.patch.object(magehand.socket, 'getaddrinfo', lambda host, *a, **k: seen.append(host) or []):
            magehand.use_lab_address()
            for host in ('demo-dev.lab.davidlarrimore.com', 'lab.davidlarrimore.com', 'github.com',
                         'notlab.davidlarrimore.com.example.com', 'evil-lab.davidlarrimore.com.example.com'):
                magehand.socket.getaddrinfo(host, 443)
        self.assertEqual(seen, ['192.0.2.10', '192.0.2.10', 'github.com', 'notlab.davidlarrimore.com.example.com',
                                'evil-lab.davidlarrimore.com.example.com'])

    def test_without_the_setting_resolution_is_untouched(self):
        before = magehand.socket.getaddrinfo
        with mock.patch.object(magehand, 'LAB_ADDRESS', None):
            magehand.use_lab_address()
        self.assertIs(magehand.socket.getaddrinfo, before)


if __name__ == '__main__':
    unittest.main()


def check_app(env, services=None, image='ghcr.io/davidlarrimore/homelab-apps/demo@sha256:' + 'a' * 64):
    return {'name': 'demo', 'spec': {}, 'pod': {},
            'services': services if services is not None else {'ai': {'type': 'llm', 'models': ['m1']}},
            'container': {'image': image, 'env': env}}


CATALOG = {'blocks': {'postgres': {'sizes': ['1Gi', '2Gi']}, 'redis': {}, 'secret': {}, 'llm': {}, 'bucket': {}},
           'models': [{'id': 'm1'}]}


def ref(var, secret, key, **extra):
    return {'name': var, 'valueFrom': {'secretKeyRef': dict({'name': secret, 'key': key}, **extra)}}


def texts(found, level=None):
    return [f['text'] for f in found if level in (None, f['level'])]


class CheckManifests(unittest.TestCase):
    def test_clean(self):
        app = check_app([ref('LLM_KEY', 'ai-connection', 'api_key'), {'name': 'PORT', 'value': '8000'}])
        self.assertEqual(magehand.check_manifests(app, CATALOG), [])

    def test_search_url_needs_search_true(self):
        app = check_app([ref('SEARCH', 'ai-connection', 'search_url')])
        self.assertIn('search: true', texts(magehand.check_manifests(app, CATALOG), 'error')[0])
        app['services']['ai']['search'] = True
        self.assertEqual(magehand.check_manifests(app, CATALOG), [])

    def bucket_app(self, env, **service):
        return check_app(env, services={'files': dict({'type': 'bucket'}, **service)})

    def test_bucket_keys_map_to_the_connection_secret(self):
        env = [ref(var, 'files-connection', key) for var, key in
               [('S3_ENDPOINT', 'endpoint'), ('S3_BUCKET', 'bucket'), ('S3_KEY', 'access_key_id'),
                ('S3_SECRET', 'secret_access_key'), ('S3_REGION', 'region')]]
        self.assertEqual(magehand.check_manifests(self.bucket_app(env, access='private'), CATALOG), [])

    def test_outbound_mail_keys_map_to_the_connection_secret(self):
        env = [ref('MAIL_' + key.upper(), 'mail-connection', key)
               for key in ('host', 'port', 'username', 'password', 'from', 'to')]
        app = check_app(env, services={'mail': {'type': 'outbound-mail'}})
        catalog = dict(CATALOG, blocks=dict(CATALOG['blocks'], **{'outbound-mail': {}}))
        self.assertEqual(magehand.check_manifests(app, catalog), [])
        app = check_app([ref('X', 'mail-connection', 'uri')], services={'mail': {'type': 'outbound-mail'}})
        self.assertIn("has no key 'uri'", texts(magehand.check_manifests(app, catalog), 'error')[0])

    def test_bucket_unknown_key(self):
        found = magehand.check_manifests(self.bucket_app([ref('X', 'files-connection', 'password')]), CATALOG)
        self.assertIn("has no key 'password'", texts(found, 'error')[0])

    def test_bucket_url_needs_access_public(self):
        catalog = {'blocks': {'bucket': {'keys': ['endpoint', 'url'], 'key_options': {'url': 'access'}}}}
        env = [ref('PUBLIC_URL', 'files-connection', 'url')]
        for service in ({}, {'access': 'private'}):
            found = magehand.check_manifests(self.bucket_app(env, **service), catalog)
            self.assertIn('`access: public`', texts(found, 'error')[0])
        self.assertEqual(magehand.check_manifests(self.bucket_app(env, access='public'), catalog), [])

    def test_boolean_key_option_still_needs_true(self):
        # an enumerated option's rule must not loosen the boolean ones
        app = check_app([ref('SEARCH', 'ai-connection', 'search_url')])
        app['services']['ai']['search'] = False
        self.assertIn('search: true', texts(magehand.check_manifests(app, CATALOG), 'error')[0])

    def test_optional_block_key(self):
        app = check_app([ref('LLM_KEY', 'ai-connection', 'api_key', optional=True)])
        self.assertIn('optional: true', texts(magehand.check_manifests(app, CATALOG), 'error')[0])

    def test_secret_that_is_not_a_block(self):
        app = check_app([ref('X', 'handmade', 'x')])
        self.assertIn("neither a block's", texts(magehand.check_manifests(app, CATALOG), 'error')[0])

    def test_secret_from_the_apps_own_externalsecret(self):
        app = check_app([ref('X', 'handmade', 'x')])
        app['provided'] = {'handmade'}
        self.assertEqual(magehand.check_manifests(app, CATALOG), [])

    def test_provided_secrets_reads_base_and_dev(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp) / 'apps/demo/base'
            base.mkdir(parents=True)
            (base / 'es.yaml').write_text('kind: ExternalSecret\nmetadata: {name: es}\nspec: {target: {name: api}}\n'
                                          '---\nkind: Deployment\nmetadata: {name: demo}\n')
            (pathlib.Path(tmp) / 'apps/demo/dev').mkdir()
            (pathlib.Path(tmp) / 'apps/demo/dev/s.yaml').write_text('kind: Secret\nmetadata: {name: plain}\n')
            saved, magehand.APPS_DIR = magehand.APPS_DIR, tmp
            try:
                self.assertEqual(magehand.provided_secrets('demo'), {'api', 'plain'})
            finally:
                magehand.APPS_DIR = saved

    def test_unknown_key(self):
        app = check_app([ref('DB', 'db-connection', 'url')], services={'db': {'type': 'postgres'}})
        self.assertIn("no key 'url'", texts(magehand.check_manifests(app, CATALOG), 'error')[0])

    def test_catalog_keys_win(self):
        catalog = dict(CATALOG, blocks=dict(CATALOG['blocks'], postgres={'keys': ['url']}))
        app = check_app([ref('DB', 'db-connection', 'url')], services={'db': {'type': 'postgres'}})
        self.assertEqual(magehand.check_manifests(app, catalog), [])

    def test_bucket_blocks_are_validated_against_the_catalog(self):
        catalog = dict(CATALOG, blocks=dict(CATALOG['blocks'], bucket={
            'access_values': ['public', 'private', 'internal'], 'writer_values': ['openclaw']}))

        def errors(name='files', **svc):
            app = check_app([], services={name: dict({'type': 'bucket'}, **svc)})
            return ' | '.join(texts(magehand.check_manifests(app, catalog), 'error'))
        self.assertEqual(errors(access='internal'), '')
        self.assertEqual(errors(access='public', writers=['openclaw']), '')
        self.assertIn("access 'secret' not offered", errors(access='secret'))
        self.assertIn('writers must be a list', errors(writers=['mallory']))
        self.assertIn('writers must be a list', errors(writers='openclaw'))
        self.assertIn('not available on an internal bucket', errors(access='internal', writers=['openclaw']))
        self.assertIn('a bucket name is lowercase', errors(name='My_Files'))
        self.assertEqual(errors(cap='50GB'), '')
        self.assertEqual(errors(access='public', cap='1TB'), '')
        for cap in ('2TB', '50gb', '0GB', 50, '1.5GB'):
            self.assertIn('cap is a size', errors(cap=cap), cap)
        self.assertIn('cap is for public and private', errors(access='internal', cap='5GB'))

    def test_model_type_size_and_image(self):
        app = check_app([], services={'ai': {'type': 'llm', 'models': ['nope']}, 'db': {'type': 'postgres', 'size': '9Gi'},
                                      'q': {'type': 'kafka'}}, image='nginx:latest')
        errors = ' | '.join(texts(magehand.check_manifests(app, CATALOG), 'error'))
        for part in ("model 'nope'", "size '9Gi'", "unknown type 'kafka'", 'image nginx:latest'):
            self.assertIn(part, errors)


# A Dockerfile the build accepts: pinned bases, test and coverage stages before the final one, locked installs,
# non-root.
GOOD_DOCKERFILE = (f"FROM python:3.13-slim@sha256:{'a' * 64} AS base\n"
                   'COPY requirements.txt .\n'
                   'RUN pip install --no-cache-dir --require-hashes -r requirements.txt\n'
                   'FROM base AS test\n'
                   'RUN python -m unittest\n'
                   'FROM scratch AS coverage\n'
                   'COPY --from=test /coverage/ /\n'
                   'FROM base\n'
                   'USER 65532\n')


class AppMcpChecks(unittest.TestCase):
    """The `mcp` port on rendered manifests: one Service named mcp, nothing else reaches it, no Ingress to it."""

    @staticmethod
    def deploy(ports=(('http', 8000), ('mcp', 8080))):
        return {'kind': 'Deployment', 'metadata': {'name': 'demo'},
                'spec': {'template': {'metadata': {'labels': {'app': 'demo'}}, 'spec': {'containers': [
                    {'name': 'app', 'ports': [{'name': n, 'containerPort': c} for n, c in ports]}]}}}}

    @staticmethod
    def service(name, ports, selector=None):
        return {'kind': 'Service', 'metadata': {'name': name},
                'spec': {'selector': selector or {'app': 'demo'},
                         'ports': [{'name': n, 'port': p, 'targetPort': t} for n, p, t in ports]}}

    @staticmethod
    def ingress(backend):
        return {'kind': 'Ingress', 'metadata': {'name': 'demo'}, 'spec': {'rules': [{'host': 'demo-dev.lab.example.com',
                'http': {'paths': [{'path': '/', 'pathType': 'Prefix',
                                    'backend': {'service': {'name': backend, 'port': {'number': 80}}}}]}}]}}

    def found(self, docs):
        return [(f['level'], f['where'], f['text']) for f in magehand.check_mcp_exposure('deploy/dev', docs)]

    MCP = ('mcp', 8080, 'mcp')

    def test_the_mcp_service_alone_is_clean(self):
        self.assertEqual(self.found([self.deploy(), self.service('demo', [('http', 80, 'http')]),
                                     self.service('mcp', [self.MCP]), self.ingress('demo')]), [])
        self.assertEqual(self.found([self.deploy(ports=(('http', 8000),)), self.service('demo', [('http', 80, 8000)])]), [])

    def test_another_service_may_not_reach_the_port(self):
        for ports in ([('http', 80, 'http'), ('tools', 8080, 8080)], [('tools', 8080, 'mcp')],
                      [('mcp', 8080, 8080)], [('http', 80, 8080)]):
            found = self.found([self.deploy(), self.service('demo', ports), self.service('mcp', [self.MCP])])
            self.assertEqual([(lvl, w) for lvl, w, _ in found], [('error', 'deploy/dev: Service demo')], ports)
            self.assertIn('reaches the mcp port', found[0][2])
        # a Service of other pods may use that number
        self.assertEqual(self.found([self.deploy(), self.service('other', [('http', 8080, 8080)], {'app': 'other'})]), [])

    def test_the_mcp_service_carries_only_its_port(self):
        for ports in ([self.MCP, ('http', 80, 'http')], [('mcp', 8080, 8080)], [('tools', 8080, 'mcp')]):
            found = self.found([self.deploy(), self.service('mcp', ports)])
            self.assertEqual([(lvl, w) for lvl, w, _ in found], [('error', 'deploy/dev: Service mcp')], ports)
            self.assertIn('exactly one port', found[0][2])

    def test_the_mcp_service_must_select_the_port(self):
        found = self.found([self.deploy(ports=(('http', 8000),)), self.service('mcp', [self.MCP])])
        self.assertEqual(len(found), 1)
        self.assertIn('selects no pod', found[0][2])

    def test_no_fetch_zone_serves_it(self):
        found = magehand.check_mcp_exposure(f'deploy/{magehand.FETCH_DIR}/dev',
                                            [self.deploy(), self.service('mcp', [self.MCP])])
        self.assertEqual([f['level'] for f in found], ['error'])
        self.assertIn('fetch zone', found[0]['text'])

    def test_mcp_callers_is_a_warning_anywhere(self):
        def secret(key, data=False):
            spec = ({'data': [{'secretKey': 'owner', 'remoteRef': {'key': key, 'property': 'owner'}}]} if data
                    else {'dataFrom': [{'extract': {'key': key}}]})
            return {'kind': 'ExternalSecret', 'metadata': {'name': 'mcp-callers'}, 'spec': spec}
        for doc in (secret('demo-dev/mcp-callers'), secret('demo-dev/mcp-callers', data=True)):
            found = self.found([doc])
            self.assertEqual([(lvl, w) for lvl, w, _ in found], [('warning', 'deploy/dev: ExternalSecret mcp-callers')])
        found = magehand.check_mcp_exposure('deploy/prod', [secret('demo/mcp-callers')])
        self.assertEqual([(f['level'], f['where']) for f in found], [('warning', 'deploy/prod: ExternalSecret mcp-callers')])
        self.assertIn('gateway was removed', found[0]['text'])
        self.assertEqual(self.found([secret('demo-dev/bucket-files')]), [])

    def test_no_ingress_to_the_mcp_service(self):
        found = self.found([self.deploy(), self.service('mcp', [self.MCP]), self.ingress('mcp')])
        self.assertEqual([(lvl, w) for lvl, w, _ in found], [('error', 'deploy/dev: Ingress demo')])


class OptionalSecretEnv(unittest.TestCase):
    """An env var from the app's own ExternalSecret marked optional: fixed when the container starts, so a pod that
    starts before the Secret syncs never sees it (designer-service#45, #87). Shaped as `kubectl kustomize` renders
    designer-service's dev overlay, whose inline patch adds MESHY_API_KEY and whose ExternalSecret makes `meshy`."""

    # deploy/dev rendered: base's Deployment with the overlay's patch merged in, and the overlay's ExternalSecret.
    DEV = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: designer
  namespace: designer-dev
spec:
  template:
    spec:
      containers:
      - env:
        - name: APPROVER_GROUPS
          value: homelab-admins|homelab-agents
        - name: MESHY_API_KEY
          valueFrom:
            secretKeyRef:
              key: MESHY_API_KEY
              name: meshy
              optional: true
        - name: CAD_QUEUE_FILE
          value: /var/run/fetch-queue/uri
        image: ghcr.io/davidlarrimore/homelab-apps/designer
        name: app
        volumeMounts:
        - mountPath: /var/run/fetch-queue
          name: fetch-queue
          readOnly: true
      volumes:
      - name: fetch-queue
        secret:
          items:
          - key: uri
            path: uri
          optional: true
          secretName: fetch-queue
---
apiVersion: external-secrets.io/v1
kind: ExternalSecret
metadata:
  name: meshy
  namespace: designer-dev
spec:
  data:
  - remoteRef:
      key: designer-dev/meshy
      property: MESHY_API_KEY
    secretKey: MESHY_API_KEY
  refreshInterval: 1h
  secretStoreRef:
    kind: ClusterSecretStore
    name: openbao
  target:
    name: meshy
"""

    @staticmethod
    def docs(text):
        return [d for d in magehand.yaml.safe_load_all(text) if isinstance(d, dict)]

    def found(self, docs, where='deploy/dev'):
        return [(f['level'], f['where'], f['text']) for f in magehand.check_optional_secret_env(where, docs)]

    def test_an_overlay_patch_with_an_optional_key_of_its_own_external_secret_warns(self):
        [(level, where, text)] = self.found(self.docs(self.DEV))
        self.assertEqual((level, where), ('warning', 'deploy/dev: Deployment designer'))
        self.assertIn('container app: env MESHY_API_KEY reads Secret meshy (made by ExternalSecret meshy)', text)
        self.assertIn('mount the Secret as a volume with optional: true', text)

    def test_the_fix_a_mounted_optional_volume_is_clean(self):
        fixed = self.DEV.replace("""\
        - name: MESHY_API_KEY
          valueFrom:
            secretKeyRef:
              key: MESHY_API_KEY
              name: meshy
              optional: true
""", """\
        - name: MESHY_API_KEY_FILE
          value: /var/run/meshy/MESHY_API_KEY
""").replace("""\
      volumes:
""", """\
      volumes:
      - name: meshy
        secret:
          optional: true
          secretName: meshy
""")
        self.assertNotIn('secretKeyRef', fixed)
        self.assertEqual(self.found(self.docs(fixed)), [])

    def test_a_base_deployment_and_its_external_secret_in_base(self):
        # A CronJob in base, an envFrom and an init container: each is fixed at start the same way.
        base = self.docs("""\
apiVersion: batch/v1
kind: CronJob
metadata:
  name: nightly
spec:
  jobTemplate:
    spec:
      template:
        spec:
          initContainers:
          - name: wait
            envFrom:
            - secretRef:
                name: provider-key
                optional: true
          containers:
          - name: job
            env:
            - name: PROVIDER_KEY
              valueFrom:
                secretKeyRef: {name: provider-key, key: token, optional: true}
---
apiVersion: external-secrets.io/v1
kind: ExternalSecret
metadata:
  name: provider
spec:
  target: {name: provider-key}
""")
        found = self.found(base, 'deploy/prod')
        self.assertEqual([(lvl, w) for lvl, w, _ in found], [('warning', 'deploy/prod: CronJob nightly')] * 2)
        self.assertIn('container wait: envFrom reads Secret provider-key (made by ExternalSecret provider)', found[0][2])
        self.assertIn('container job: env PROVIDER_KEY', found[1][2])

    def test_only_optional_keys_of_the_overlays_own_external_secrets(self):
        deployment, secret = self.docs(self.DEV)
        # not optional: the pod waits for the Secret (env_findings covers a Secret nothing makes)
        required = self.DEV.replace('              optional: true\n', '')
        self.assertEqual(self.found(self.docs(required)), [])
        # no ExternalSecret makes it here (a block's Secret: env_findings' own rule)
        self.assertEqual(self.found([deployment]), [])
        # a plain Secret in the manifests is applied before the Deployment: no race
        self.assertEqual(self.found([deployment, {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': 'meshy'}}]),
                         [])
        # the ExternalSecret's target name is what the pod reads, not its own name
        renamed = dict(secret, metadata={'name': 'meshy-key'})
        self.assertEqual(self.found([deployment, renamed])[0][2].count('made by ExternalSecret meshy-key'), 1)
        other = dict(secret, spec={'target': {'name': 'other'}})
        self.assertEqual(self.found([deployment, other]), [])

    def test_check_rendered_runs_it_on_each_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = deploy_repo(tmp)
            (root / 'deploy/prod').mkdir()
            (root / 'deploy/prod/kustomization.yaml').write_text('namespace: demo\nresources: [../base]\n')
            dev = [dict(d, metadata=dict(d['metadata'], namespace='demo-dev')) for d in self.docs(self.DEV)]
            prod = [dict(d, metadata=dict(d['metadata'], namespace='demo')) for d in self.docs(self.DEV)]
            answers = {'dev': dev, 'prod': prod}
            with mock.patch.object(magehand, 'render_overlay', lambda local, overlay: (answers[overlay], None)), \
                    mock.patch.object(magehand, 'check_admission', lambda name, rendered: ([], [])), \
                    mock.patch.object(magehand, 'check_schemas', lambda rendered: ([], [])):
                found, _ = magehand.check_rendered(root, 'demo')
        self.assertEqual([(f['level'], f['where'], f['see']) for f in found if 'MESHY_API_KEY' in f['text']],
                         [('warning', 'deploy/dev: Deployment designer', 'rules "Secrets"'),
                          ('warning', 'deploy/prod: Deployment designer', 'rules "Secrets"')])


class AppMetricsChecks(unittest.TestCase):
    """The metrics opt-in on rendered manifests, and identity-like metric label names in code."""

    @staticmethod
    def deploy(labels=None, ports=(('http', 8000), ('metrics', 9100)), kind='Deployment'):
        template = {'metadata': {'labels': {'app': 'demo', **(labels or {})}},
                    'spec': {'containers': [{'name': 'app', 'ports': [{'name': n, 'containerPort': c} for n, c in ports]}]}}
        if kind == 'CronJob':
            return {'kind': kind, 'metadata': {'name': 'job'}, 'spec': {'jobTemplate': {'spec': {'template': template}}}}
        return {'kind': kind, 'metadata': {'name': 'demo'}, 'spec': {'template': template}}

    @staticmethod
    def service(target, name='http', port=80, selector=None):
        return {'kind': 'Service', 'metadata': {'name': 'demo'},
                'spec': {'selector': selector or {'app': 'demo'}, 'ports': [{'name': name, 'port': port, 'targetPort': target}]}}

    def found(self, docs):
        return [(f['level'], f['text']) for f in magehand.check_metrics_exposure('deploy/dev', docs)]

    def test_opted_in_with_its_port_and_an_internal_service_is_clean(self):
        on = {magehand.METRICS_LABEL: 'true'}
        self.assertEqual(self.found([self.deploy(on), self.service('http')]), [])
        self.assertEqual(self.found([self.deploy(on), self.service(8000)]), [])
        self.assertEqual(self.found([self.deploy(on, kind='CronJob')]), [])

    def test_label_without_true_or_without_the_port(self):
        for labels, ports in (({magehand.METRICS_LABEL: 'yes'}, (('metrics', 9100),)),
                              ({magehand.METRICS_LABEL: 'true'}, (('http', 8000),))):
            levels = [lvl for lvl, text in self.found([self.deploy(labels, ports)]) if 'needs the value "true"' in text]
            self.assertEqual(levels, ['error'], (labels, ports))

    def test_a_metrics_port_without_the_label_is_a_warning(self):
        found = self.found([self.deploy()])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][0], 'warning')
        self.assertIn('nothing collects those metrics', found[0][1])

    def test_a_service_may_not_reach_the_metrics_port(self):
        on = {magehand.METRICS_LABEL: 'true'}
        for svc in (self.service(9100), self.service('metrics'), self.service(9100, name='metrics', port=9100)):
            errors = [t for lvl, t in self.found([self.deploy(on), svc]) if lvl == 'error']
            self.assertEqual(len(errors), 1, svc)
            self.assertIn('reaches the metrics port', errors[0])
        # a Service of other pods may use that number
        self.assertEqual(self.found([self.deploy(on), self.service(9100, selector={'app': 'other'})]), [])

    def test_identity_like_metric_labels_warn(self):
        py = ("from prometheus_client import Counter\n"
              "CALLS = Counter('nlp_llm_calls_total', 'calls', ['lab', 'model'])\n"
              "BAD = Counter('logins_total', 'logins', ['user_id', 'outcome'])\n"
              "HIST = Histogram('x_seconds', 'x',\n    labelnames=('url',))\n")
        js = "const client = require('prom-client');\nnew client.Counter({ name: 'visits_total', help: 'h', labelNames: ['visitor', 'page_kind'] });\n"
        found = magehand.metric_label_findings('app/metrics.py', py) + magehand.metric_label_findings('web/m.js', js)
        named = sorted(f['text'].split("'")[1] for f in found)
        self.assertEqual(named, ['url', 'user_id', 'visitor'])
        self.assertTrue(all(f['level'] == 'warning' for f in found))
        self.assertEqual(found[0]['where'], 'app/metrics.py:3')

    def test_names_and_help_text_are_not_labels(self):
        """Review: only the label list is read, never the metric's name or help."""
        safe = ("Q = Counter('query', 'query', ['model'])\n"
                "U = Gauge('user', 'user')\n"
                "S = Summary('session_seconds', 'per session', labelnames=['outcome'])\n"
                "new client.Histogram({ name: 'url_fetch_seconds', help: 'url', labelNames: ['status'] });\n"
                'v := prometheus.NewCounterVec(prometheus.CounterOpts{Name: "token_uses", Help: "token"}, []string{"kind"})\n')
        self.assertEqual(magehand.metric_label_findings('app/m.py', safe), [])
        go = 'v := prometheus.NewCounterVec(prometheus.CounterOpts{Name: "x", Help: "x"}, []string{"kind", "email"})\n'
        found = magehand.metric_label_findings('main.go', go)
        self.assertEqual([f['text'].split("'")[1] for f in found], ['email'])

    def test_code_after_a_constructor_is_not_its_labels(self):
        """Review: an unrelated string slice or list after a constructor is not its label list."""
        go = ('requests := prometheus.NewCounter(prometheus.CounterOpts{Name: "requests_total", Help: "Requests"})\n'
              'columns := []string{"email", "username"}\n')
        py = "C = Counter('calls_total', 'calls', ['model'])\nFIELDS = ['email', 'user']\nX = ('url',)\n"
        self.assertEqual(magehand.metric_label_findings('main.go', go), [])
        self.assertEqual(magehand.metric_label_findings('app.py', py), [])
        nested = 'v := prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "q", Help: "(x)"}, []string{"session"})\n'
        self.assertEqual([f['text'].split("'")[1] for f in magehand.metric_label_findings('m.go', nested)],
                         ['session'])

    def test_comments_inside_a_constructor_are_skipped(self):
        """Review: a `(` in a comment must not carry the scan past the constructor."""
        go = ('requests := prometheus.NewCounter(prometheus.CounterOpts{\n'
              '    Name: "requests_total", // count requests (including retries\n'
              '    Help: "Requests", /* also ( here */\n'
              '})\n'
              'columns := []string{"email", "username"}\n')
        self.assertEqual(magehand.metric_label_findings('main.go', go), [])
        py = ("C = Counter('calls_total', 'calls (all)',  # count calls (including retries\n"
              "            ['model'])\nFIELDS = ['email']\n")
        self.assertEqual(magehand.metric_label_findings('app.py', py), [])
        commented_label = ("import prometheus_client\nB = Counter('logins_total', 'logins',  # by outcome (and who\n"
                           "            ['outcome', 'user_id'])\n")
        self.assertEqual([f['text'].split("'")[1] for f in magehand.metric_label_findings('a.py', commented_label)],
                         ['user_id'])
        self.assertEqual(magehand.metric_label_findings('x.go', 'c := prometheus.NewCounter(\n'), [])  # unfinished

    def test_only_files_using_a_prometheus_client(self):
        other = "from collections import Counter\nC = Counter('a', 'b', ['user'])\n"
        self.assertEqual(magehand.metric_label_findings('util.py', other), [])
        prom = "from prometheus_client import Counter\nC = Counter('a', 'b', ['user'])\n"
        self.assertEqual(len(magehand.metric_label_findings('m.py', prom)), 1)

    def test_check_code_runs_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / 'Dockerfile').write_text(GOOD_DOCKERFILE)
            (root / 'ui-check.yaml').write_text('x')
            (root / 'app.py').write_text("from prometheus_client import Gauge\nX = Gauge('q', 'q', ['email'])\n")
            texts = [f['text'] for f in magehand.check_code(root, check_app([]))]
        self.assertTrue(any("metric label 'email'" in t for t in texts), texts)


class CheckCode(unittest.TestCase):
    def run_check(self, files, env=()):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / 'Dockerfile').write_text(GOOD_DOCKERFILE)
            (root / 'ui-check.yaml').write_text('x')
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            # The workflow check reads the template from GitHub; test_build_workflow_is_exactly_the_templates has it.
            with mock.patch.object(magehand, 'check_build_workflow', lambda root: []):
                return magehand.check_code(root, check_app(list(env)))

    def test_the_kubernetes_service_address_is_set_in_every_pod(self):
        # homelab#1358: a fetch zone's start-up gate reads it; the cluster sets it in every pod.
        code = {'app.py': "import os\nH = os.environ['KUBERNETES_SERVICE_HOST']\nP = os.getenv('KUBERNETES_SERVICE_PORT')\n"}
        self.assertFalse([f for f in self.run_check(code) if 'KUBERNETES_SERVICE' in f['text']])

    def test_dockerfile_rules_of_the_build(self):
        good = GOOD_DOCKERFILE
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            def found(text):
                (root / 'Dockerfile').write_text(text)
                return [f['text'] for f in magehand.check_dockerfile(root)]
            self.assertEqual(found(good), [])
            self.assertIn("base image 'python:3.13-slim' must be pinned", found(good.replace(f"@sha256:{'a' * 64}", ''))[0])
            self.assertEqual(found(good.replace('FROM python', 'FROM --platform=$BUILDPLATFORM python')), [])
            self.assertEqual(found('FROM scratch AS test\nFROM scratch AS coverage\nFROM scratch\nUSER 1\n'), [])
            self.assertIn('add a stage named test', found(good.replace(' AS test', ' AS checks'))[0])
            self.assertIn('must come before the final', found(good + 'FROM base AS test\n')[0])
            self.assertIn('needs USER', found(good.replace('USER 65532', 'USER root'))[0])
            self.assertIn('needs USER', found(good.replace('USER 65532', 'USER 0:0'))[0])
            self.assertIn('needs USER', found(good.replace('USER 65532\n', ''))[0])
            # The final stage's own user, not the last USER anywhere (a gap in CI's version of this rule).
            self.assertIn('needs USER', found('FROM scratch AS test\nUSER 65532\nFROM scratch AS coverage\n'
                                              'FROM scratch\n')[0])
            inherited = (f"FROM python@sha256:{'a' * 64} AS base\nUSER 65532\nFROM base AS test\n"
                         'FROM scratch AS coverage\nFROM base\n')
            self.assertEqual(found(inherited), [])
            self.assertIn('needs USER', found(inherited.replace('USER 65532', 'USER 65532\nUSER root'))[0])

    def test_coverage_stage_for_the_quality_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)

            def found(text):
                (root / 'Dockerfile').write_text(text)
                return [(f['level'], f['text']) for f in magehand.check_dockerfile(root)]
            without = found(GOOD_DOCKERFILE.replace('FROM scratch AS coverage\nCOPY --from=test /coverage/ /\n', ''))
            self.assertEqual([level for level, _ in without], ['warning'])
            self.assertIn('FROM scratch AS coverage', without[0][1])
            # Last, it would be the image the build ships: an error.
            last = found(GOOD_DOCKERFILE + 'FROM scratch AS coverage\n')
            self.assertEqual(last[0][0], 'error')
            self.assertIn('coverage stage must come before the final', last[0][1])

    def test_build_workflow_means_the_same_as_the_templates(self):
        # homelab#731: one job calling homelab-apps' app.yaml, so a platform check reaches every app by itself;
        # anything else (a job left out, a weakened check) is an error the owner fixes by copying the template.
        # homelab#743: compared by meaning, so the template's comments and layout reach no app repo.
        template = ('# the template\nname: Build\non:\n  pull_request:\n    types: [opened, ready_for_review]\n'
                    'permissions:\n  contents: read\njobs:\n  platform:\n'
                    '    uses: davidlarrimore/homelab-apps/.github/workflows/app.yaml@main\n'
                    '    permissions:\n      contents: read\n      id-token: write\n')

        def check(text, app_repo=True, served=template):
            with tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                if app_repo:
                    (root / 'ui-check.yaml').write_text('web_ui: false\n')
                if text is not None:
                    (root / '.github/workflows').mkdir(parents=True)
                    (root / magehand.BUILD_WORKFLOW).write_bytes(text.encode())
                asked = []

                def github_file(repo, path, required=True, ref='main'):
                    asked.append((repo, path))
                    return served
                with mock.patch.object(magehand, 'github_file', github_file):
                    found = magehand.check_build_workflow(root)
                if found:
                    self.assertEqual(asked, [(magehand.TEMPLATE_REPO, magehand.BUILD_WORKFLOW)])
                return found
        self.assertEqual(check(template), [])
        for name, text in (('a comment changed', '# mine\n' + template.replace('# the template\n', '')),
                           ('CRLF line endings', template.replace('\n', '\r\n')),
                           ('keys moved, flow style', template.replace('permissions:\n  contents: read\n', '').replace(
                               'name: Build\n', 'permissions: {contents: read}\nname: Build\n')),
                           ('a list reordered and quoted', template.replace('[opened, ready_for_review]',
                                                                             '["ready_for_review", "opened"]'))):
            with self.subTest(name):
                self.assertEqual(check(text), [])
        for name, text in (('an old one, its jobs listed', template.replace('platform', 'security')),
                           ('a check weakened', template + '    with:\n      enforce: false\n'),
                           ('another ref of app.yaml', template.replace('app.yaml@main', 'app.yaml@v1')),
                           ('a permission dropped', template.replace('      id-token: write\n', '')),
                           ('an event left out', template.replace('[opened, ready_for_review]', '[opened]')),
                           ('a second job', template + '  extra:\n    runs-on: ubuntu-latest\n    steps: []\n'),
                           ('renamed', template.replace('name: Build', 'name: Mine')),
                           ('a job of its own', template + '  local:\n    steps:\n      - run: a\n'),
                           ('not YAML', 'jobs: [\n')):
            with self.subTest(name):
                found = check(text)
                self.assertEqual([(f['level'], f['where']) for f in found], [('error', magehand.BUILD_WORKFLOW)])
                self.assertIn("ask the owner to copy the template's file", found[0]['text'])
        # Steps keep their order (only lists of plain values are unordered).
        steps = lambda *order: ('name: x\njobs:\n  a:\n    steps:\n' + ''.join(f'      - run: {s}\n' for s in order))
        self.assertNotEqual(magehand.workflow_meaning(steps('a', 'b')), magehand.workflow_meaning(steps('b', 'a')))
        self.assertEqual(magehand.workflow_meaning('on:\n  push:\n    branches: [b, a]\n'),
                         magehand.workflow_meaning('on: {push: {branches: [a, b]}}\n'))
        # A filter with `!` patterns is read in order (magehand#150's review).
        self.assertNotEqual(magehand.workflow_meaning("on:\n  push:\n    branches: ['r/*', '!r/x']\n"),
                            magehand.workflow_meaning("on:\n  push:\n    branches: ['!r/x', 'r/*']\n"))
        missing = check(None)  # no workflow: no platform check runs at all (#136's review)
        self.assertEqual([f['level'] for f in missing], ['error'])
        self.assertIn('is missing', missing[0]['text'])
        self.assertEqual(check('x', app_repo=False), [])  # not an app's own repo
        self.assertEqual(check('x', served=None), [])  # offline, or no access to the template

    def test_dependencies_only_from_a_lockfile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for run, why in (('pip install flask', '--require-hashes'), ('npm install', 'npm ci'),
                             ('uv sync', '--frozen'), ('yarn', 'yarn needs'), ('pnpm add x', 'pnpm add'),
                             ('npm ci && pip install \\\n  flask', '--require-hashes')):
                (root / 'Dockerfile').write_text(GOOD_DOCKERFILE.replace('RUN python -m unittest', f'RUN {run}'))
                texts = [f['text'] for f in magehand.check_dockerfile(root)]
                self.assertTrue(texts and why in texts[0], (run, texts))
            for run in ('npm ci', 'uv sync --frozen', 'yarn install --immutable', 'pnpm install --frozen-lockfile',
                        'python -m pip install --require-hashes -r r.txt', 'apt-get install -y curl'):
                (root / 'Dockerfile').write_text(GOOD_DOCKERFILE.replace('RUN python -m unittest', f'RUN {run}'))
                self.assertEqual(magehand.check_dockerfile(root), [], run)

    def test_dotenv_holds_no_secrets(self):
        found = self.run_check({'.magehand.env': '# local\nWEB_DIR=./web\nKEY=x\nOPENAI_BASE=sk-abcdefgh1234\n'
                                                 'API_TOKEN=abc\nEMPTY_TOKEN=\n'},
                               env=[ref('KEY', 'ai-connection', 'api_key')])
        got = {(f['level'], f['where']) for f in found if f['where'].startswith('.magehand.env')}
        self.assertEqual(got, {('error', '.magehand.env:3'), ('error', '.magehand.env:4'),
                               ('warning', '.magehand.env:5')})

    def test_env_the_pod_does_not_set(self):
        found = self.run_check({'app.py': 'import os\nA = os.environ.get("PORT")\nB = os.environ["FEATURE_X"]\n'},
                               env=[{'name': 'PORT', 'value': '1'}])
        self.assertEqual([f['where'] for f in found], ['app.py:3'])
        self.assertIn('FEATURE_X', found[0]['text'])

    def test_js_env_and_provider_key(self):
        found = self.run_check({'src/x.ts': 'const k = process.env.OPENAI_API_KEY;\n'})
        self.assertEqual(texts(found, 'error')[0][:21], 'reads OPENAI_API_KEY:')

    def test_direct_provider_call(self):
        found = self.run_check({'app.py': 'URL = "https://api.exa.ai/search"\n'})
        self.assertIn('calls api.exa.ai directly', texts(found, 'error')[0])

    def test_lab_url_only_outside_env_defaults(self):
        found = self.run_check({'app.py': 'import os\nB = os.environ.get("BASE", "https://llm.lab.davidlarrimore.com/v1")\n'
                                          'C = "https://llm.lab.davidlarrimore.com/v1"\n'}, env=[{'name': 'BASE', 'value': 'x'}])
        self.assertEqual([f['where'] for f in found], ['app.py:3'])

    def test_own_auth_and_local_db(self):
        found = self.run_check({'app.py': 'import bcrypt\nimport sqlite3\ndb = sqlite3.connect("data.db")\n'
                                          'mem = sqlite3.connect(":memory:")\n'})
        self.assertEqual([f['where'] for f in found], ['app.py:1', 'app.py:3'])

    def test_tests_and_dependencies_are_skipped(self):
        found = self.run_check({'tests/test_app.py': 'URL = "https://api.openai.com"\n',
                                'node_modules/x/index.js': 'fetch("https://api.openai.com")\n',
                                'web/app.test.js': 'process.env.NOPE\n'})
        self.assertEqual(found, [])

    def test_missing_build_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            found = magehand.check_code(pathlib.Path(tmp), None)
        self.assertEqual(sorted(f['where'] for f in found), ['Dockerfile', 'ui-check.yaml'])


CATALOG_MODELS = dict(CATALOG, models=[{'id': 'm1', 'default': True}, {'id': 'paid/m2'}])
DEPLOYMENT = ('apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: demo}\nspec:\n  template:\n    spec:\n'
              '      containers:\n        - name: app\n          image: ghcr.io/davidlarrimore/homelab-apps/demo\n'
              '          env:\n            - {name: PORT, value: "8000"}\n'
              '            - name: KEY\n              valueFrom: {secretKeyRef: {name: ai-connection, key: api_key}}\n')


def deploy_repo(tmp, app_yaml='services:\n  ai: {type: llm, models: [paid/m2]}\n', extra=None):
    root = pathlib.Path(tmp)
    (root / 'deploy/base').mkdir(parents=True)
    (root / 'deploy/app.yaml').write_text(app_yaml)
    (root / 'deploy/base/deployment.yaml').write_text(DEPLOYMENT)
    (root / 'deploy/base/es.yaml').write_text('kind: ExternalSecret\nmetadata: {name: x}\nspec: {target: {name: own}}\n')
    (root / 'deploy/dev').mkdir()
    (root / 'deploy/dev/kustomization.yaml').write_text('namespace: demo-dev\nresources: [../base]\n')
    for name, text in (extra or {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


FETCH_APP = 'services: {}\nfetch:\n  services:\n    queue: {type: redis}\n'
FETCH_FILES = {'deploy/fetch/base/kustomization.yaml': 'resources: [fetcher.yaml]\n',
               'deploy/fetch/base/fetcher.yaml': 'kind: Deployment\nmetadata: {name: fetcher}\n',
               'deploy/fetch/dev/kustomization.yaml': 'namespace: demo-fetch-dev\nresources: [../base]\n'}


class FetchZone(unittest.TestCase):
    """deploy/app.yaml `fetch:` and deploy/fetch/: an app's fetch zone (homelab docs/fetch-zones.md)."""

    def found(self, app_yaml=FETCH_APP, files=FETCH_FILES):
        with tempfile.TemporaryDirectory() as tmp:
            return [(f['level'], f['where'], f['text']) for f in
                    magehand.check_deploy_files(deploy_repo(tmp, app_yaml, files), 'demo')]

    def test_a_complete_zone_passes(self):
        self.assertEqual(self.found(), [])
        self.assertEqual(self.found('services: {}\nfetch:  # the crawler\n  services:\n    queue:\n      type: redis\n'
                                    '      size: 1Gi\n'), [])
        prod = {**FETCH_FILES, 'deploy/fetch/prod/kustomization.yaml': 'namespace: demo-fetch\nresources: [../base]\n'}
        self.assertEqual(self.found(files=prod), [])

    def test_no_zone_is_unchanged(self):
        self.assertEqual(self.found('services: {}\n', {}), [])

    def test_the_block_and_the_directory_go_together(self):
        (finding,) = self.found('services: {}\n')
        self.assertEqual(finding[:2], ('error', 'deploy/fetch'))
        found = self.found(files={})
        self.assertEqual([f[1] for f in found], ['deploy/fetch/base'])
        no_dev = {k: v for k, v in FETCH_FILES.items() if '/dev/' not in k}
        self.assertEqual([f[1] for f in self.found(files=no_dev)], ['deploy/fetch/dev/kustomization.yaml'])

    def test_the_block_is_one_redis_queue_named_queue(self):
        for label, block in {
                'flow style': 'fetch: {services: {queue: {type: redis}}}\n',
                'true': 'fetch: true\n',
                'other name': 'fetch:\n  services:\n    jobs: {type: redis}\n',
                'two blocks': 'fetch:\n  services:\n    queue: {type: redis}\n    db: {type: postgres}\n',
                'postgres': 'fetch:\n  services:\n    queue: {type: postgres}\n',
                'other key': 'fetch:\n  services:\n    queue: {type: redis}\n  egress: any\n',
                'option': 'fetch:\n  services:\n    queue: {type: redis, access: public}\n',
                'too big': 'fetch:\n  services:\n    queue: {type: redis, size: 2Gi}\n'}.items():
            with self.subTest(label):
                found = self.found('services: {}\n' + block)
                self.assertTrue(found and all(f[:2] == ('error', 'deploy/app.yaml') for f in found), found)

    def test_overlays_and_files(self):
        files = {**FETCH_FILES, 'deploy/fetch/dev/kustomization.yaml': 'namespace: demo-dev\nresources: [../base]\n',
                 'deploy/fetch/prod/kustomization.yaml': 'namespace: demo\nresources: [x]\n',
                 'deploy/fetch/base/x/y.yaml': 'x', 'deploy/fetch/stage/k.yaml': 'x', 'deploy/fetch/README.md': 'x'}
        where = sorted(f[1] for f in self.found(files=files))
        self.assertEqual(where, ['deploy/fetch/README.md', 'deploy/fetch/base/x/y.yaml',
                                 'deploy/fetch/dev/kustomization.yaml', 'deploy/fetch/prod/kustomization.yaml',
                                 'deploy/fetch/prod/kustomization.yaml', 'deploy/fetch/stage/k.yaml'])


class FetchZoneRendered(unittest.TestCase):
    """check_rendered renders and checks a fetch zone's overlays too (review of #84): their namespace, the kinds a
    fetch zone may hold, and a render that fails."""

    def run_rendered(self, answers, prod=True):
        with tempfile.TemporaryDirectory() as tmp:
            files = dict(FETCH_FILES)
            if prod:
                files['deploy/fetch/prod/kustomization.yaml'] = 'namespace: demo-fetch\nresources: [../base]\n'
            root = deploy_repo(tmp, FETCH_APP, files)
            seen = []

            def render(local, overlay):
                seen.append(overlay)
                return answers.get(overlay, ([], None))
            with mock.patch.object(magehand, 'render_overlay', render), \
                    mock.patch.object(magehand, 'check_admission', lambda name, rendered: ([], [])), \
                    mock.patch.object(magehand, 'check_schemas', lambda rendered: ([], [])):
                found, _ = magehand.check_rendered(root, 'demo')
        return seen, [(f['level'], f['where'], f['text']) for f in found]

    def test_both_fetch_overlays_are_rendered(self):
        seen, found = self.run_rendered({})
        self.assertEqual(seen, ['dev', 'fetch/dev', 'fetch/prod'])
        self.assertEqual(found, [])
        seen, _ = self.run_rendered({}, prod=False)
        self.assertEqual(seen, ['dev', 'fetch/dev'])

    def test_a_fetch_overlay_that_does_not_render_is_an_error(self):
        _, found = self.run_rendered({'fetch/dev': ('failed', "accumulating resources: 'does-not-exist.yaml'")})
        self.assertEqual([f[:2] for f in found], [('error', 'deploy/fetch/dev')])
        self.assertIn('does-not-exist.yaml', found[0][2])

    def test_kinds_and_namespace_of_a_fetch_zone(self):
        def doc(kind, api='v1', ns=None):
            meta = {'name': 'x', **({'namespace': ns} if ns else {})}
            return {'apiVersion': api, 'kind': kind, 'metadata': meta}
        docs = [doc('Deployment', 'apps/v1'), doc('CronJob', 'batch/v1'), doc('ConfigMap'),
                doc('Ingress', 'networking.k8s.io/v1'), doc('ExternalSecret', 'external-secrets.io/v1'),
                doc('Secret'), doc('Service'), doc('Deployment', 'apps/v1', ns='demo-dev')]
        _, found = self.run_rendered({'fetch/dev': (docs, None)})
        errors = [(where, text) for level, where, text in found if level == 'error']
        refused = sorted(t.split(' (')[0] for _, t in errors if 'not allowed in a fetch zone' in t)
        self.assertEqual(refused, ['ExternalSecret', 'Ingress', 'Secret', 'Service'])
        self.assertTrue(any('namespace must be demo-fetch-dev' in t for _, t in errors))

    @staticmethod
    def claim(name, storage='1Gi'):
        return {'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim', 'metadata': {'name': name},
                'spec': {'storageClassName': 'local-path', 'resources': {'requests': {'storage': storage}}}}

    def test_a_fetch_zone_may_keep_one_volume_of_a_workers_own(self):
        # homelab#1429: the Designer's engines runner keeps its sign-ins on a 1Gi volume beside the queue's
        _, found = self.run_rendered({'fetch/dev': ([self.claim('engines')], None)})
        self.assertEqual(found, [])

    def test_a_second_volume_or_a_bigger_one_is_an_error(self):
        _, found = self.run_rendered({'fetch/dev': ([self.claim('one'), self.claim('two')], None),
                                      'fetch/prod': ([self.claim('big', '2Gi')], None)})
        errors = [(where, text) for level, where, text in found if level == 'error']
        self.assertEqual(len(errors), 2, errors)
        self.assertEqual(errors[0][0], 'deploy/fetch/dev')
        self.assertIn('2 PersistentVolumeClaims (one, two)', errors[0][1])
        self.assertEqual(errors[1][0], 'deploy/fetch/prod: PersistentVolumeClaim big')
        self.assertIn('at most 1Gi', errors[1][1])
        _, found = self.run_rendered({'fetch/dev': ([self.claim('odd', '500M')], None)})
        self.assertIn('not 500M', found[0][2])


class DeployDir(unittest.TestCase):
    """An app repo with deploy/: magehand reads the app from the checkout, not homelab-apps."""

    def setUp(self):
        self.saved = magehand.APPS_DIR
        self.apps = tempfile.TemporaryDirectory()
        magehand.APPS_DIR = self.apps.name  # homelab-apps: nothing for demo
        self.addCleanup(setattr, magehand, 'APPS_DIR', self.saved)
        self.addCleanup(self.apps.cleanup)

    def test_a_seeded_deploy_dir_with_only_app_yaml_checks_without_error(self):
        """`new --app-name` commits deploy/app.yaml alone (`app: ...`, `services: {}`): CI must not fail on it."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / 'deploy').mkdir()
            (root / 'deploy/app.yaml').write_text('app: "lab"\nservices: {}\n')
            self.assertIsNone(magehand.try_load_app('lab', root))  # no Deployment yet: nothing to check, no die
            found = magehand.check_deploy_files(root, 'lab')
            self.assertEqual([(f['level'], f['where']) for f in found], [('warning', 'deploy/base')])
            self.assertIn('nothing is deployed or registered', found[0]['text'])

    def test_blocks_requested_without_a_base_is_still_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / 'deploy').mkdir()
            (root / 'deploy/app.yaml').write_text('app: "lab"\nservices:\n  ai: {type: llm}\n')
            found = magehand.check_deploy_files(root, 'lab')
            self.assertEqual([(f['level'], f['where']) for f in found], [('error', 'deploy/base')])

    def test_an_existing_base_without_a_deployment_is_still_rejected(self):
        for body, why in (("kind: Service\nmetadata: {name: x}\n", 'has no Deployment'),
                          ("kind: Deployment\n  broken: [", 'not valid YAML')):
            with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as apps:
                root = pathlib.Path(tmp)
                (root / 'deploy/base').mkdir(parents=True)
                (root / 'deploy/app.yaml').write_text('app: "lab"\nservices:\n  ai: {type: llm}\n')
                (root / 'deploy/base/service.yaml').write_text(body)
                with self.assertRaises(SystemExit) as ctx:
                    magehand.try_load_app('lab', root)
                self.assertIn(why, str(ctx.exception.code))
                # and through the command: exit 1, not "no findings"
                code, out, _ = CommandLine.run_main(self, 'check', 'lab', '--code', tmp, '--apps-dir', apps,
                                                    '--manifests-only', '--json')
                self.assertEqual((code, out), (1, ''), why)  # run_main drops the message; real runs print it

    def test_load_app_from_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = magehand.try_load_app('demo', deploy_repo(tmp))
        self.assertEqual((app['where'], app['deployment_file']), ('deploy', 'deploy/base/deployment.yaml'))
        self.assertEqual(app['services'], {'ai': {'type': 'llm', 'models': ['paid/m2']}})
        self.assertEqual(app['provided'], {'own'})
        self.assertEqual(magehand.env_plan(app)[1], ('KEY', 'ai', 'llm', 'api_key'))

    def test_no_deploy_dir_and_no_homelab_apps_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(magehand.try_load_app('demo', pathlib.Path(tmp)))

    def test_clean_unpinned_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = magehand.try_load_app('demo', deploy_repo(tmp))
            self.assertEqual(magehand.check_manifests(app, CATALOG_MODELS), [])
            self.assertEqual(magehand.check_deploy_files(pathlib.Path(tmp)), [])

    def test_source_other_image_and_files_deploy_dev_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = deploy_repo(tmp, 'source: {repo: demo}\nservices: {}\n',
                               {'deploy/stage/kustomization.yaml': 'x', 'deploy/base/README.md': 'x'})
            (root / 'deploy/base/deployment.yaml').write_text(DEPLOYMENT.replace('homelab-apps/demo', 'homelab-apps/other'))
            app = magehand.try_load_app('demo', root)
            errors = texts(magehand.check_manifests(app, CATALOG_MODELS), 'error')
            self.assertTrue(any('source: is added by the copy' in e for e in errors))
            self.assertTrue(any('without a digest' in e for e in errors))
            self.assertEqual(sorted(f['where'] for f in magehand.check_deploy_files(root)),
                             ['deploy/base/README.md', 'deploy/stage/kustomization.yaml'])

    def test_a_base_without_the_dev_overlay_is_an_error(self):
        # CI (build-app.yaml) fails without it, and the platform can't register the app: check must say so first.
        with tempfile.TemporaryDirectory() as tmp:
            root = deploy_repo(tmp)
            (root / 'deploy/dev/kustomization.yaml').unlink()
            found = magehand.check_deploy_files(root, 'demo')
        self.assertEqual([(f['level'], f['where']) for f in found], [('error', 'deploy/dev/kustomization.yaml')])
        self.assertIn('namespace: demo-dev', found[0]['text'])

    def rendered(self, dev, prod=None, failed=None):
        """check_rendered on a deploy/ whose overlays render to `dev` and `prod` (lists of documents)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = deploy_repo(tmp)
            if prod is not None:
                (root / 'deploy/prod').mkdir()
                (root / 'deploy/prod/kustomization.yaml').write_text('namespace: demo\nresources: [../base]\n')
            answers = {'dev': dev, 'prod': prod}
            render = lambda local, overlay: ('failed', failed) if failed else (answers[overlay], None)  # noqa: E731
            with mock.patch.object(magehand, 'render_overlay', render), \
                    mock.patch.object(magehand, 'check_admission', lambda name, rendered: ([], [])), \
                    mock.patch.object(magehand, 'check_schemas', lambda rendered: ([], [])):
                return magehand.check_rendered(root, 'demo')

    DEV_DEPLOYMENT = {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': 'demo', 'namespace': 'demo-dev'},
                      'spec': {'template': {'spec': {'containers': [{'name': 'app'}]}}}}

    @staticmethod
    def ingress(host, middlewares, namespace='demo-dev'):
        return {'apiVersion': 'networking.k8s.io/v1', 'kind': 'Ingress',
                'metadata': {'name': 'web', 'namespace': namespace,
                             'annotations': {'traefik.ingress.kubernetes.io/router.middlewares': middlewares}},
                'spec': {'rules': [{'host': host}]}}

    def test_rendered_overlays_follow_ci_rules(self):
        lab = magehand.LAB_AUTH
        good = [self.DEV_DEPLOYMENT, self.ingress(f'demo-dev.{magehand.LAB}', lab)]
        self.assertEqual(self.rendered(good), ([], []))
        texts = lambda found: [f['text'] for f in found[0]]  # noqa: E731
        # namespace, kinds, the app container
        moved = dict(self.DEV_DEPLOYMENT, metadata={'name': 'demo', 'namespace': 'other'})
        self.assertIn('namespace must be demo-dev', texts(self.rendered([moved]))[0])
        role = {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'Role', 'metadata': {'name': 'r'}}
        self.assertIn('Role (rbac.authorization.k8s.io) is not allowed', texts(self.rendered(good + [role]))[0])
        unnamed = {**self.DEV_DEPLOYMENT, 'spec': {'template': {'spec': {'containers': [{'name': 'web'}]}}}}
        self.assertIn('container named `app`', texts(self.rendered([unnamed]))[0])
        # Ingress: dev only on its lab host, with the forward auth
        self.assertIn('one host per Ingress', texts(self.rendered([self.ingress('demo.example.com', lab)]))[0])
        self.assertIn('needs the middleware', texts(self.rendered([self.ingress(f'demo-dev.{magehand.LAB}', '')]))[0])
        # prod: a public host strips the headers first and never uses the lab's forward auth
        domain = magehand.LAB.split('.', 1)[1]
        public_ok = self.ingress(f'demo.{domain}', f'{magehand.STRIP_AUTH},{magehand.PUBLIC_AUTH}', 'demo')
        self.assertEqual(self.rendered(good, prod=[public_ok]), ([], []))
        # without sign-in it drops the visitor's Authorization header too, right after (homelab#904)
        strip, token = magehand.STRIP_AUTH, magehand.STRIP_TOKEN
        cookies = 'kube-system-strip-cookies@kubernetescrd'
        for middlewares in (f'{strip},{token}', f'{strip},{token},{cookies}'):
            self.assertEqual(self.rendered(good, prod=[self.ingress(f'demo.{domain}', middlewares, 'demo')]), ([], []))
        for middlewares in (strip, f'{strip},{cookies}', f'{strip},{cookies},{token}'):
            with self.subTest(middlewares=middlewares):
                found = texts(self.rendered(good, prod=[self.ingress(f'demo.{domain}', middlewares, 'demo')]))
                self.assertEqual(len(found), 1)
                self.assertIn(f'without sign-in needs {token} second', found[0])
        public_bad = self.ingress(f'demo.{domain}', lab, 'demo')
        self.assertIn('a public host needs', texts(self.rendered(good, prod=[public_bad]))[0])

    @staticmethod
    def sized(request, limit, strategy=None, replicas=None, rolling=None):
        """DEV_DEPLOYMENT with its `app` container's memory request and limit (and a strategy, its rollingUpdate
        settings or a replica count)."""
        spec = {'template': {'spec': {'containers': [
            {'name': 'app', 'resources': {'requests': {'memory': request}, 'limits': {'memory': limit}}}]}}}
        if strategy or rolling:
            spec['strategy'] = {'type': strategy or 'RollingUpdate', **({'rollingUpdate': rolling} if rolling else {})}
        if replicas is not None:
            spec['replicas'] = replicas
        return {**DeployDir.DEV_DEPLOYMENT, 'spec': spec}

    def test_a_rolling_update_must_fit_the_quota_beside_the_blocks(self):
        # nlp-playground (homelab-apps#304): 512Mi/1Gi beside a postgres block (128Mi/512Mi) rolls out to
        # 1152Mi of requests, over dev's 1024Mi, so dev stayed on the old image until it used Recreate.
        postgres = 'services:\n  db: {type: postgres}\n'
        def warnings(deployment, prod=None, app_yaml=postgres):
            with tempfile.TemporaryDirectory() as tmp:
                root = deploy_repo(tmp)
                (root / 'deploy/app.yaml').write_text(app_yaml)
                if prod is not None:
                    (root / 'deploy/prod').mkdir()
                    (root / 'deploy/prod/kustomization.yaml').write_text('namespace: demo\nresources: [../base]\n')
                answers = {'dev': [deployment], 'prod': prod}
                with mock.patch.object(magehand, 'render_overlay', lambda local, overlay: (answers[overlay], None)), \
                        mock.patch.object(magehand, 'check_admission', lambda name, rendered: ([], [])), \
                        mock.patch.object(magehand, 'check_schemas', lambda rendered: ([], [])):
                    found, _ = magehand.check_rendered(root, 'demo')
            return [(f['level'], f['where'], f['text']) for f in found]
        big = self.sized('512Mi', '1Gi')
        [(level, where, text)] = warnings(big)
        self.assertEqual((level, where), ('warning', 'deploy/dev: Deployment demo'))
        self.assertIn('needs 1152Mi of memory requests', text)
        self.assertIn('1024Mi dev quota', text)
        self.assertIn('Recreate', text)
        self.assertEqual(warnings(self.sized('512Mi', '1Gi', strategy='Recreate')), [])   # the fix
        self.assertEqual(warnings(big, app_yaml='services: {}\n'), [])                    # 1024Mi fits exactly
        self.assertEqual(warnings(self.sized('128Mi', '256Mi')), [])                       # the usual web app
        # limits too: 768Mi twice plus postgres's 512Mi is 2048Mi, at dev's limit; 1Gi twice is over it
        self.assertEqual(warnings(self.sized('128Mi', '768Mi')), [])
        self.assertIn('memory limits', warnings(self.sized('128Mi', '1Gi'))[0][2])
        # production's quota is twice dev's: the same app rolls out there
        prod = {**big, 'metadata': {'name': 'demo', 'namespace': 'demo'}}
        self.assertEqual([w[1] for w in warnings(big, prod=[prod])], ['deploy/dev: Deployment demo'])
        # replicas: two 384Mi pods (25% unavailable of 2 rounds down to 0) and one new pod is 1152Mi
        self.assertIn('1152Mi', warnings(self.sized('384Mi', '512Mi', replicas=2), app_yaml='services: {}\n')[0][2])
        # a bigger maxSurge only needs one new pod to fit to make progress: 2 x 300Mi + 300Mi is 900Mi
        self.assertEqual(warnings(self.sized('300Mi', '400Mi', replicas=2,
                                             rolling={'maxSurge': 2, 'maxUnavailable': 0}),
                                  app_yaml='services: {}\n'), [])
        # maxUnavailable 1 (or 25% of 4 replicas) stops an old pod first: no extra room needed
        self.assertEqual(warnings(self.sized('512Mi', '1Gi', rolling={'maxUnavailable': 1})), [])
        self.assertEqual(warnings(self.sized('200Mi', '256Mi', replicas=4), app_yaml='services: {}\n'), [])
        # both 0 resolves to 1 unavailable, as Kubernetes does
        self.assertEqual(warnings(self.sized('512Mi', '1Gi', rolling={'maxSurge': 0, 'maxUnavailable': '0%'})), [])

    def test_a_prod_directory_without_its_kustomization_is_an_error(self):
        # CI renders deploy/prod whenever the directory exists: a patch alone fails there.
        with tempfile.TemporaryDirectory() as tmp:
            root = deploy_repo(tmp, extra={'deploy/prod/patch.yaml': 'kind: Deployment\n'})
            found, _ = magehand.check_rendered(root, 'demo')
        self.assertEqual([(f['level'], f['where']) for f in found], [('error', 'deploy/prod/kustomization.yaml')])
        self.assertIn('namespace: demo', found[0]['text'])

    def test_render_failure_is_an_error_and_no_kubectl_a_skip(self):
        found, skipped = self.rendered([], failed='accumulating resources: missing kustomization.yaml')
        self.assertEqual([(f['level'], f['where']) for f in found], [('error', 'deploy/dev')])
        self.assertIn('kustomize cannot render it', found[0]['text'])
        with tempfile.TemporaryDirectory() as tmp:
            root = deploy_repo(tmp)
            self.assertEqual(magehand.check_rendered(root, 'demo'),  # the module's stub: no kubectl
                             ([], ['deploy/dev: not rendered (kubectl is not installed); CI renders and checks it']))

    def test_a_skip_is_an_error_in_ci(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = deploy_repo(tmp)
            (root / 'Dockerfile').write_text(GOOD_DOCKERFILE)
            argv = ['check', 'demo', '--code', str(root), '--manifests-only', '--json']
            with mock.patch.object(magehand, 'github_file', lambda *a, **k: ''):
                local = json.loads(CommandLine.run_main(self, *argv)[1])
                with mock.patch.dict(os.environ, {'CI': 'true'}):
                    ci = json.loads(CommandLine.run_main(self, *argv)[1])
        self.assertEqual(local['skipped'], ['deploy/dev: not rendered (kubectl is not installed); CI renders and checks it'])
        self.assertEqual(ci['skipped'], [])
        self.assertIn(('error', 'deploy/dev'), [(f['level'], f['where']) for f in ci['findings']])

    # kyverno 1.19's output for a Deployment that allows privilege escalation (a real run)
    KYVERNO_FAIL = ('\nApplying 11 policy rule(s) to 3 resource(s)...\n'
                    'policy apps-pod-security -> resource demo-dev/Deployment/demo failed:\n'
                    '1 -  Every container must set securityContext.allowPrivilegeEscalation to false.\n\n'
                    'pass: 7, fail: 1, warn: 0, error: 0, skip: 4 \n')

    def cluster_rules(self, kyverno='', kubeconform='', tools=('kyverno', 'kubeconform'), policies=('pods.yaml',),
                      kustomize=0, rendered=None):
        """check_admission and check_schemas on one rendered dev overlay, with the tools answering as given."""
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            if argv[:2] == ['kubectl', 'kustomize']:
                applied = pathlib.Path(argv[2])
                self.kustomization = json.loads((applied / 'kustomization.yaml').read_text())
                self.kustomizations.append(self.kustomization)
                return subprocess.CompletedProcess(argv, kustomize, (applied / 'app.yaml').read_text(),
                                                   'Error: bad image' if kustomize else '')
            output = kyverno if argv[0].endswith('kyverno') else kubeconform
            failed = 'fail: 0, warn: 0, error: 0' not in output if argv[0].endswith('kyverno') else bool(output)
            return subprocess.CompletedProcess(argv, int(failed), output, '')
        files = {f'{magehand.POLICY_DIR}/{n}': 'kind: ClusterPolicy\n' for n in policies}
        with mock.patch.object(magehand.subprocess, 'run', run), \
                mock.patch.object(magehand.shutil, 'which', lambda t: f'/usr/local/bin/{t}' if t in tools else None), \
                mock.patch.object(magehand, 'github_dir', lambda repo, path, **k: [n.rsplit('/', 1)[1] for n in files]), \
                mock.patch.object(magehand, 'github_file', lambda repo, path, **k: files[path]):
            rendered = rendered or [('dev', [self.DEV_DEPLOYMENT])]
            self.kustomizations = []
            admission, schemas = magehand.check_admission('demo', rendered), magehand.check_schemas(rendered)
        return admission, schemas, calls

    def test_the_cluster_s_admission_policies_run_as_ci_runs_them(self):
        ok = 'Applying 4 policy rule(s) to 2 resource(s)...\n\npass: 8, fail: 0, warn: 0, error: 0, skip: 2\n'
        admission, _, calls = self.cluster_rules(kyverno=ok)
        self.assertEqual(admission, ([], []))
        apply = calls[1][0]
        self.assertEqual((apply[1], apply[3]), ('apply', '--resource'))
        self.assertTrue(apply[2].endswith('/policies'))
        # as Argo CD applies it: the app's image pinned by a digest, and the Application's tracking id
        self.assertEqual(self.kustomization['images'], [{'name': 'ghcr.io/davidlarrimore/homelab-apps/demo',
                                                         'digest': magehand.POLICY_DIGEST}])
        self.assertEqual(self.kustomization['commonAnnotations'],
                         {'argocd.argoproj.io/tracking-id': 'demo-dev:policy-check'})

    def test_a_fetch_zone_is_checked_as_its_own_application(self):
        ok = 'Applying 4 policy rule(s) to 2 resource(s)...\n\npass: 8, fail: 0, warn: 0, error: 0, skip: 2\n'
        rendered = [('dev', [self.DEV_DEPLOYMENT]), ('fetch/dev', [self.DEV_DEPLOYMENT]),
                    ('fetch/prod', [self.DEV_DEPLOYMENT])]
        self.cluster_rules(kyverno=ok, rendered=rendered)
        self.assertEqual([k['commonAnnotations']['argocd.argoproj.io/tracking-id'] for k in self.kustomizations],
                         ['demo-dev:policy-check', 'demo-fetch-dev:policy-check', 'demo-fetch-prod:policy-check'])

    def test_a_refusal_names_the_policy_the_resource_and_why(self):
        (found, skipped), _, _ = self.cluster_rules(kyverno=self.KYVERNO_FAIL)
        self.assertEqual(skipped, [])
        self.assertEqual([(f['level'], f['where']) for f in found], [('error', 'deploy/dev')])
        self.assertEqual(found[0]['text'], 'the cluster would refuse it: apps-pod-security on demo: Every container '
                                           'must set securityContext.allowPrivilegeEscalation to false.')
        # before 1.19: "1. rule: why"; two refusals are two findings
        older = ('policy a -> resource demo-dev/Deployment/demo failed:\n1. rule-a: no root\n\n'
                 'policy b -> resource demo-dev/Service/web failed:\n1. rule-b: ClusterIP only\n2. rule-c: x\n')
        self.assertEqual(magehand.policy_refusals(older), ['a on demo: rule-a: no root',
                                                           'b on web: rule-b: ClusterIP only; rule-c: x'])
        self.assertIn('"Every workload must"', found[0]['see'])

    def test_kyverno_output_without_a_summary_is_an_error(self):
        (found, _), _, _ = self.cluster_rules(kyverno='Error: failed to load policies\n')
        self.assertIn('Kyverno gave no result: Error: failed to load policies', found[0]['text'])

    def test_a_render_kustomize_cannot_pin_is_an_error(self):
        (found, _), _, _ = self.cluster_rules(kustomize=1)
        self.assertIn('cannot prepare it for the admission policies: Error: bad image', found[0]['text'])

    def test_missing_tools_and_policies_are_skips_with_how_to_install(self):
        admission, schemas, calls = self.cluster_rules(tools=())
        self.assertEqual((admission[0], schemas[0], calls), ([], [], []))
        self.assertIn('kyverno is not installed: `brew install kyverno`', admission[1][0])
        self.assertIn('kubeconform is not installed: `brew install kubeconform`', schemas[1][0])
        admission, _, _ = self.cluster_rules(policies=())
        self.assertIn('cannot read davidlarrimore/homelab-apps .github/kyverno/policies', admission[1][0])

    def test_schemas_as_ci_checks_them(self):
        _, schemas, calls = self.cluster_rules(kyverno='pass: 1, fail: 0, warn: 0, error: 0')
        self.assertEqual(schemas, ([], []))
        argv, kw = next((argv, kw) for argv, kw in calls if argv[0].endswith('kubeconform'))
        self.assertEqual(argv[1:5], ['-strict', '-summary', '-schema-location', 'default'])
        self.assertIn('datreeio/CRDs-catalog', argv[6])
        self.assertIn('kind: Deployment', kw['input'])  # the render, on stdin
        bad = ('stdin - Deployment demo is invalid: problem validating schema. Check JSON formatting: '
               "jsonschema: '/spec/template/spec/containers/0' does not validate: additionalProperties 'imagePullPolicyy' "
               'not allowed\nSummary: 1 resource found parsing stdin - Valid: 0, Invalid: 1, Errors: 0, Skipped: 0\n')
        _, (found, _), _ = self.cluster_rules(kubeconform=bad)
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0]['text'].startswith('Deployment demo is invalid'))
        self.assertIn("'imagePullPolicyy' not allowed", found[0]['text'])
        offline = ('stdin - Deployment demo failed validation: could not find schema for Deployment\n'
                   'Summary: 1 resource found parsing stdin - Valid: 0, Invalid: 0, Errors: 1, Skipped: 0\n')
        _, (found, skipped), _ = self.cluster_rules(kubeconform=offline)
        self.assertEqual(found, [])
        self.assertIn('schemas not checked (cannot download them here)', skipped[0])

    def test_a_tool_that_hangs_or_cannot_start_is_a_skip_not_a_crash(self):
        def run(argv, **kw):
            if argv[:2] == ['kubectl', 'kustomize']:
                return subprocess.CompletedProcess(argv, 0, 'kind: Deployment\n', '')
            if argv[0].endswith('kyverno'):
                raise subprocess.TimeoutExpired(argv, kw['timeout'])
            raise PermissionError(13, 'Permission denied')
        with mock.patch.object(magehand.subprocess, 'run', run), \
                mock.patch.object(magehand.shutil, 'which', lambda t: f'/usr/local/bin/{t}'), \
                mock.patch.object(magehand, 'github_dir', lambda *a, **k: ['pods.yaml']), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: 'kind: ClusterPolicy\n'):
            rendered = [('dev', [self.DEV_DEPLOYMENT])]
            admission, schemas = magehand.check_admission('demo', rendered), magehand.check_schemas(rendered)
        self.assertEqual(admission, ([], ['deploy/dev: admission policies not checked (kyverno did not finish within '
                                          '120s); CI checks them']))
        self.assertEqual(schemas, ([], ['deploy/dev: schemas not checked (kubeconform could not run: Permission '
                                        'denied); CI checks them']))
        # kubectl itself hanging while it pins the image: the same
        def hang(argv, **kw):
            raise subprocess.TimeoutExpired(argv, kw['timeout'])
        with mock.patch.object(magehand.subprocess, 'run', hang), \
                mock.patch.object(magehand.shutil, 'which', lambda t: f'/usr/local/bin/{t}'), \
                mock.patch.object(magehand, 'github_dir', lambda *a, **k: ['pods.yaml']), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: 'kind: ClusterPolicy\n'):
            self.assertIn('kubectl did not finish within 60s', magehand.check_admission('demo', rendered)[1][0])

    def test_a_hung_tool_keeps_the_json_report_and_fails_it_only_with_strict(self):
        def run(argv, **kw):
            if argv[0].endswith(('kyverno', 'kubeconform')):
                raise subprocess.TimeoutExpired(argv, kw['timeout'])
            out = 'kind: Deployment\n' if argv[:2] == ['kubectl', 'kustomize'] else ''
            return subprocess.CompletedProcess(argv, 0 if out else 1, out, '')  # git: not a checkout
        with tempfile.TemporaryDirectory() as tmp:
            root = deploy_repo(tmp)
            argv = ['check', 'demo', '--code', str(root), '--manifests-only', '--json']
            with mock.patch.object(magehand, 'render_overlay', lambda local, overlay: ([self.DEV_DEPLOYMENT], None)), \
                    mock.patch.object(magehand.subprocess, 'run', run), \
                    mock.patch.object(magehand.shutil, 'which', lambda t: f'/usr/local/bin/{t}'), \
                    mock.patch.object(magehand, 'github_dir', lambda *a, **k: ['pods.yaml']), \
                    mock.patch.object(magehand, 'github_file', lambda *a, **k: 'kind: ClusterPolicy\n'):
                code, out, _ = CommandLine.run_main(self, *argv)
                strict_code, strict_out, _ = CommandLine.run_main(self, *argv, '--strict')
        report, strict = json.loads(out), json.loads(strict_out)
        self.assertEqual((code, report['errors'], len(report['skipped'])), (0, 0, 2))
        self.assertIn('did not finish within 120s', report['skipped'][0])
        self.assertEqual((strict_code, strict['errors'], strict['skipped']), (1, 2, []))

    def test_strict_makes_every_skip_an_error_and_ci_only_the_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = deploy_repo(tmp)
            (root / 'Dockerfile').write_text(GOOD_DOCKERFILE)
            argv = ['check', 'demo', '--code', str(root), '--manifests-only', '--json']
            missing = [magehand.tool_missing('kyverno', 'admission policies')]
            with mock.patch.object(magehand, 'github_file', lambda *a, **k: ''), \
                    mock.patch.object(magehand, 'check_rendered', lambda root, name: ([], list(missing))):
                with mock.patch.dict(os.environ, {'CI': 'true'}):
                    ci = json.loads(CommandLine.run_main(self, *argv)[1])
                    strict = CommandLine.run_main(self, *argv, '--strict')
        self.assertEqual((ci['skipped'], ci['errors']), (missing, 0))  # CI today: kyverno runs in its own step
        code, out = strict[0], json.loads(strict[1])
        self.assertEqual((code, out['skipped'], out['errors']), (1, [], 1))
        self.assertIn("--strict runs every rule CI's checks run", out['findings'][0]['text'])

    def test_overlays_and_their_namespaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = deploy_repo(tmp, extra={'deploy/dev/kustomization.yaml': 'namespace: demo-dev\nresources: [../base]\n',
                                           'deploy/prod/kustomization.yaml': 'namespace: demo\nresources: [../base]\n'})
            self.assertEqual(magehand.check_deploy_files(root, 'demo'), [])
            (root / 'deploy/prod/kustomization.yaml').write_text('namespace: demo-dev\nresources: [../other]\n')
            errors = texts(magehand.check_deploy_files(root, 'demo'), 'error')
            self.assertEqual(len(errors), 2)
            self.assertIn('namespace must be demo', errors[0])


def git_checkout(root, remote):
    import subprocess
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    subprocess.run(['git', '-C', str(root), 'remote', 'add', 'origin', remote], check=True)
    return root


class AppNameOverride(unittest.TestCase):
    """deploy/app.yaml's `app:` names the app when its repo is named differently."""

    REMOTE = 'git@github.com:davidlarrimore/lab-website.git'

    def setUp(self):
        self.saved = magehand.APPS_DIR
        self.apps = tempfile.TemporaryDirectory()
        magehand.APPS_DIR = self.apps.name
        self.addCleanup(setattr, magehand, 'APPS_DIR', self.saved)
        self.addCleanup(self.apps.cleanup)

    def checkout(self, tmp, app_yaml):
        return git_checkout(deploy_repo(tmp, app_yaml), self.REMOTE)

    def register(self, name, text):
        d = pathlib.Path(self.apps.name) / 'apps' / name
        d.mkdir(parents=True)
        (d / 'app.yaml').write_text(text)

    def test_the_app_is_app_or_the_repo_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(magehand.checkout_app(self.checkout(tmp, 'app: lab\nservices: {}\n')), 'lab')
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(magehand.checkout_app(self.checkout(tmp, 'services: {}\n')), 'lab-website')
        with tempfile.TemporaryDirectory() as tmp:  # an invalid app: is reported by check, never used as a name
            self.assertEqual(magehand.checkout_app(self.checkout(tmp, 'app: Not A Name\n')), 'lab-website')
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(magehand.current_app(self.checkout(tmp, 'app: lab\nservices: {}\n')), 'lab')

    def test_platform_repos_are_not_apps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = git_checkout(pathlib.Path(tmp), 'git@github.com:davidlarrimore/homelab-apps.git')
            self.assertIsNone(magehand.checkout_app(root))

    def load(self, tmp, app_yaml, name='lab'):
        return magehand.try_load_app(name, self.checkout(tmp, app_yaml))

    def test_valid_override_and_unregistered_name_are_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(magehand.check_app_name(self.load(tmp, 'app: lab\nservices: {}\n')), [])

    def test_invalid_or_reserved_app(self):
        for bad in ('Lab', 'lab-dev', 'litellm', '123x-', '[x]'):
            with tempfile.TemporaryDirectory() as tmp:
                errors = texts(magehand.check_app_name(self.load(tmp, f'app: {bad}\nservices: {{}}\n', name='x')),
                               'error')
            self.assertEqual(len(errors), 1, bad)

    def test_a_name_registered_to_another_repo_is_an_error(self):
        self.register('lab', 'source: {repo: lab}\nservices: {}\n')
        with tempfile.TemporaryDirectory() as tmp:
            errors = texts(magehand.check_app_name(self.load(tmp, 'app: lab\nservices: {}\n')), 'error')
        self.assertEqual(len(errors), 1)
        self.assertIn('registered in homelab-apps to davidlarrimore/lab', errors[0])

    def test_registered_to_this_repo_is_fine(self):
        self.register('lab', 'source: {repo: lab-website}\nservices: {}\n')
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(magehand.check_app_name(self.load(tmp, 'app: lab\nservices: {}\n')), [])

    def seeded(self, tmp, app_yaml):
        """A repo as `new --app-name` leaves it: deploy/app.yaml alone, origin lab-website."""
        root = pathlib.Path(tmp)
        (root / 'deploy').mkdir()
        (root / 'deploy/app.yaml').write_text(app_yaml)
        return git_checkout(root, self.REMOTE)

    def run_check(self, root, name='lab'):
        code, out, _ = CommandLine.run_main(self, 'check', name, '--code', str(root), '--apps-dir', self.apps.name,
                                            '--manifests-only', '--json')
        return code, json.loads(out)

    def test_seeded_checkout_names_are_still_validated(self):
        """Returning early for "no Deployment yet" must not skip the app-name rules."""
        for app_yaml, why in (('app: Lab\nservices: {}\n', 'not an app name'),
                              ('app: litellm\nservices: {}\n', 'reserved'),
                              ('app: auth\nservices: {}\n', 'reserved'),
                              ('app: db-lab\nservices: {}\n', 'reserved'),  # lab's database tunnel (homelab#1494)
                              ('app: lab-dev\nservices: {}\n', 'not an app name'),
                              ('app: lab-fetch\nservices: {}\n', 'not an app name'),
                              ('app: [x\n', 'not valid YAML')):
            with tempfile.TemporaryDirectory() as tmp:
                code, result = self.run_check(self.seeded(tmp, app_yaml), name='lab-website')
            errors = [f['text'] for f in result['findings'] if f['level'] == 'error']
            self.assertEqual(code, 1, app_yaml)
            self.assertTrue(any(why in e for e in errors), (app_yaml, errors))

    def test_without_app_the_repo_name_is_held_to_the_same_rules(self):
        for name, why in (('db-lab', 'reserved'), ('grafana', 'reserved'), ('lab-dev', 'not an app name'),
                          ('Lab', 'not an app name'), ('kube-lab', 'not an app name'), ('lab-website', None),
                          ('homelab-app-template', None)):  # the template has no app of its own
            with tempfile.TemporaryDirectory() as tmp:
                errors = texts(magehand.check_app_name(self.load(tmp, 'services: {}\n', name=name)), 'error')
            if why:
                self.assertEqual(len(errors), 1, (name, errors))
                self.assertIn(why, errors[0])
                self.assertIn('set another `app:`', errors[0])
            else:
                self.assertEqual(errors, [], name)

    def test_seeded_checkout_registered_to_another_repo_fails(self):
        self.register('lab', 'source: {repo: lab}\nservices: {}\n')
        with tempfile.TemporaryDirectory() as tmp:
            code, result = self.run_check(self.seeded(tmp, 'app: "lab"\nservices: {}\n'))
        errors = [f['text'] for f in result['findings'] if f['level'] == 'error']
        self.assertEqual(code, 1)
        self.assertTrue(any('registered in homelab-apps to davidlarrimore/lab' in e for e in errors), errors)

    def test_a_valid_seeded_checkout_only_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, result = self.run_check(self.seeded(tmp, 'app: "lab"\nservices: {}\n'))
        self.assertEqual(code, 0)
        self.assertEqual([(f['level'], f['where']) for f in result['findings']], [('warning', 'deploy/base')])

    def test_a_repo_that_lost_its_app_key_is_an_error(self):
        self.register('lab', 'source: {repo: lab-website}\nservices: {}\n')
        with tempfile.TemporaryDirectory() as tmp:
            errors = texts(magehand.check_app_name(self.load(tmp, 'services: {}\n', name='lab-website')), 'error')
        self.assertTrue(any('registered as the app lab' in e and 'restore `app: lab`' in e for e in errors), errors)

    def gh_registry(self, files, sha='c' * 40, fail=(), tree_fails=False):
        """A gh_probe for homelab-apps at one commit: main at `sha`, its git tree (apps/<name>/app.yaml per entry in
        `files`), and each manifest's blob (HTTP 404 for those in `fail`: on a private repo that is how lost access
        looks). A read at another commit is an error, so a test sees reads stay on one commit."""
        calls = []
        blobs = {f'blob-{name}': text for name, text in files.items()}

        def probe(*args):
            calls.append(args)
            path = next(a for a in args if a.startswith('repos/'))
            if path == f'repos/{magehand.APPS_REPO}/commits/main':
                return 0, sha + '\n', ''
            if path == f'repos/{magehand.APPS_REPO}/git/trees/{sha}?recursive=1':
                if tree_fails:
                    return 1, '', 'HTTP 404: Not Found'
                items = [{'path': f'apps/{n}/app.yaml', 'type': 'blob', 'sha': f'blob-{n}'} for n in sorted(files)]
                return 0, json.dumps({'tree': items + [{'path': 'apps/x/README.md', 'type': 'blob', 'sha': 'r'}],
                                      'truncated': False}), ''
            m = re.fullmatch(rf'repos/{re.escape(magehand.APPS_REPO)}/git/blobs/(blob-(.+))', path)
            if m:
                if m.group(2) in fail:
                    return 1, '', 'HTTP 404: Not Found'
                return 0, json.dumps({'content': base64.b64encode(blobs[m.group(1)].encode()).decode()}), ''
            return 1, '', f'unexpected read: {path}'
        return probe, calls

    def test_a_rename_is_caught_without_a_homelab_apps_checkout(self):
        # magehand#110's review: the reverse lookup ran only with --apps-dir (CI), so a local `check --strict` (and
        # verify's record) passed a rename CI rejects. Here the registrations come from GitHub, at one commit.
        probe, calls = self.gh_registry({'old-name': 'source: {repo: lab-website}\nservices: {}\n'})
        with mock.patch.object(magehand, 'APPS_DIR', None), mock.patch.object(magehand, 'gh_probe', probe), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: None), \
                tempfile.TemporaryDirectory() as tmp:  # github_file: new-name itself isn't registered (no network)
            errors = texts(magehand.check_app_name(self.load(tmp, 'app: new-name\nservices: {}\n', name='new-name')),
                           'error')
        self.assertTrue(any('registered as the app old-name' in e for e in errors), errors)
        self.assertFalse(any('unexpected read' in str(c) for c in calls))

    def test_an_old_cached_registration_does_not_hide_another_owner(self):
        # #111: the offline copy still named this repo, while main names another.
        probe, _ = self.gh_registry({'lab': 'source: {repo: someone-else}\nservices: {}\n'})
        with mock.patch.object(magehand, 'APPS_DIR', None), mock.patch.object(magehand, 'gh_probe', probe), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: 'source: {repo: lab-website}\n'), \
                tempfile.TemporaryDirectory() as tmp:
            errors = texts(magehand.check_app_name(self.load(tmp, 'app: lab\nservices: {}\n')), 'error')
        self.assertEqual(len(errors), 1)
        self.assertIn('registered in homelab-apps to davidlarrimore/someone-else', errors[0])

    def test_unreadable_registrations_fail_only_strict(self):
        # A listing that works, then one entry that doesn't (magehand#110's reviews: a cached copy of it named another
        # repo, and a 404, which on a private repo can mean lost access, read as "not a registration"): unreadable.
        files = {'lab': 'source: {repo: lab-website}\nservices: {}\n', 'old-name': 'source: {repo: lab-website}\n'}
        probe, _ = self.gh_registry(files, fail=('old-name',))
        lost, _ = self.gh_registry(files, tree_fails=True)  # the listing itself: a 404 is not "no apps"
        with mock.patch.object(magehand, 'APPS_DIR', None), mock.patch.object(magehand, 'gh_probe', lost):
            self.assertIsNone(magehand.registered_apps())
        cached = mock.patch.object(magehand, 'github_file', lambda *a, **k: 'source: {repo: someone-else}\n')
        for strict, expected in ((True, 1), (False, 0)):
            with mock.patch.object(magehand, 'APPS_DIR', None), mock.patch.object(magehand, 'CHECK_STRICT', strict), \
                    mock.patch.object(magehand, 'gh_probe', probe), cached, tempfile.TemporaryDirectory() as tmp:
                self.assertIsNone(magehand.registered_apps())
                errors = texts(magehand.check_app_name(self.load(tmp, 'app: new-name\nservices: {}\n', name='new-name')),
                               'error')
            self.assertEqual(len([e for e in errors if "couldn't read homelab-apps' app registrations" in e]), expected)
            # The app's own file still answers for its name then, from the cache if need be (magehand#226's review).
            self.assertTrue(any('registered in homelab-apps to davidlarrimore/someone-else' in e for e in errors), errors)


class BucketAccess(unittest.TestCase):
    """A bucket's access can't change in place: deploy/app.yaml against homelab-apps' dev and release copies."""

    def setUp(self):
        self.saved = magehand.APPS_DIR
        self.apps = tempfile.TemporaryDirectory()
        magehand.APPS_DIR = self.apps.name
        self.addCleanup(setattr, magehand, 'APPS_DIR', self.saved)
        self.addCleanup(self.apps.cleanup)

    def register(self, text, path='apps/demo/app.yaml'):
        f = pathlib.Path(self.apps.name) / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)

    @staticmethod
    def app(services, where='deploy'):
        return {'name': 'demo', 'where': where, 'services': services}

    def test_a_changed_access_is_an_error(self):
        self.register('services:\n  files: {type: bucket, access: private}\n')
        found, skipped = magehand.check_bucket_access(self.app({'files': {'type': 'bucket', 'access': 'public'}}))
        errors = texts(found, 'error')
        self.assertEqual(len(errors), 1)
        self.assertIn('block files: access is private in dev', errors[0])
        self.assertIn('add a new service under another name with access: public', errors[0])
        self.assertIn('magehand bucket sync', errors[0])
        self.assertEqual(skipped, [])

    def test_the_default_private_counts_on_both_sides(self):
        self.register('services:\n  files: {type: bucket}\n')
        self.assertEqual(magehand.check_bucket_access(self.app({'files': {'type': 'bucket', 'access': 'private'}})),
                         ([], []))
        self.register('services:\n  files: {type: bucket, access: private}\n')
        self.assertEqual(magehand.check_bucket_access(self.app({'files': {'type': 'bucket'}})), ([], []))
        found, _ = magehand.check_bucket_access(self.app({'files': {'type': 'bucket', 'access': 'internal'}}))
        self.assertIn('access is private in dev', texts(found, 'error')[0])

    def test_a_new_service_the_same_access_or_an_unregistered_app_pass(self):
        self.assertEqual(magehand.check_bucket_access(self.app({'files': {'type': 'bucket', 'access': 'public'}})),
                         ([], []))                                       # not registered yet
        self.register('services:\n  files: {type: bucket, access: public}\n  db: {type: postgres}\n')
        services = {'files': {'type': 'bucket', 'access': 'public'}, 'site': {'type': 'bucket', 'access': 'internal'}}
        self.assertEqual(magehand.check_bucket_access(self.app(services)), ([], []))

    def test_a_service_that_was_another_type_is_not_compared(self):
        self.register('services:\n  files: {type: postgres}\n')
        self.assertEqual(magehand.check_bucket_access(self.app({'files': {'type': 'bucket', 'access': 'public'}})),
                         ([], []))

    def test_production_is_compared_too(self):
        self.register('services:\n  files: {type: bucket, access: public}\n')
        self.register('services:\n  files: {type: bucket}\n', 'apps/demo/release/app.yaml')
        found, _ = magehand.check_bucket_access(self.app({'files': {'type': 'bucket', 'access': 'public'}}))
        errors = texts(found, 'error')
        self.assertEqual(len(errors), 1)
        self.assertIn('access is private in production', errors[0])

    def test_only_a_checkouts_deploy_and_only_buckets(self):
        self.register('services:\n  files: {type: bucket}\n')
        self.assertEqual(magehand.check_bucket_access(self.app({'files': {'type': 'bucket', 'access': 'public'}},
                                                               where='homelab-apps apps/demo')), ([], []))
        self.assertEqual(magehand.check_bucket_access(None), ([], []))
        with mock.patch.object(magehand, 'registration_lookup', side_effect=AssertionError('read')):
            self.assertEqual(magehand.check_bucket_access(self.app({'db': {'type': 'postgres'}})), ([], []))

    def test_unreadable_main_is_skipped_with_a_note(self):
        with mock.patch.object(magehand, 'registration_lookup', lambda name, path=None: (None, 'gh failed')):
            found, skipped = magehand.check_bucket_access(self.app({'files': {'type': 'bucket'}}))
        self.assertEqual(found, [])
        self.assertEqual(len(skipped), 2)
        self.assertTrue(all('bucket access not compared' in s and 'gh failed' in s for s in skipped), skipped)

    def test_an_unreadable_copy_is_skipped_not_a_crash(self):
        self.register('services:\n  files: {type: bucket}\n')
        release = pathlib.Path(self.apps.name) / 'apps/demo/release/app.yaml'
        release.parent.mkdir(parents=True)
        release.write_bytes(b'\xff\xfe not utf-8')
        found, skipped = magehand.check_bucket_access(self.app({'files': {'type': 'bucket'}}))
        self.assertEqual(found, [])
        self.assertEqual(len(skipped), 1)
        self.assertIn('bucket access not compared with production', skipped[0])
        self.assertIn('UnicodeDecodeError', skipped[0])
        with mock.patch.object(pathlib.Path, 'read_text', side_effect=PermissionError('denied')):
            self.assertEqual(magehand.registration_lookup('demo'),
                             (None, f'cannot read {pathlib.Path(self.apps.name) / "apps/demo/app.yaml"} '
                                    '(PermissionError)'))

    def test_strict_check_fails_on_an_unreadable_copy(self):
        self.register('source: {repo: demo}\nservices:\n  files: {type: bucket}\n')
        release = pathlib.Path(self.apps.name) / 'apps/demo/release/app.yaml'
        release.parent.mkdir(parents=True)
        release.write_bytes(b'\xff\xfe')
        with tempfile.TemporaryDirectory() as tmp:
            root = git_checkout(deploy_repo(tmp, 'services:\n  files: {type: bucket}\n'),
                                'git@github.com:davidlarrimore/demo.git')
            args = ('check', 'demo', '--code', str(root), '--apps-dir', self.apps.name, '--manifests-only', '--json')
            code, out, _ = CommandLine.run_main(self, *args)
            self.assertTrue(any('bucket access not compared with production' in s
                                for s in json.loads(out)['skipped']), out)
            code, out, _ = CommandLine.run_main(self, *args, '--strict')
        self.assertEqual(code, 1)
        self.assertTrue(any(f['level'] == 'error' and 'bucket access not compared with production' in f['text']
                            for f in json.loads(out)['findings']), out)

    def test_check_reports_it(self):
        self.register('source: {repo: demo}\nservices:\n  files: {type: bucket}\n')
        with tempfile.TemporaryDirectory() as tmp:
            root = git_checkout(deploy_repo(tmp, 'services:\n  files: {type: bucket, access: public}\n'),
                                'git@github.com:davidlarrimore/demo.git')
            code, out, _ = CommandLine.run_main(self, 'check', 'demo', '--code', str(root), '--apps-dir',
                                                self.apps.name, '--manifests-only', '--json')
        result = json.loads(out)
        self.assertEqual(code, 1)
        self.assertTrue(any(f['level'] == 'error' and 'access is private in dev' in f['text']
                            for f in result['findings']), result['findings'])


class ModelRule(unittest.TestCase):
    def run_check(self, code, services):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / 'Dockerfile').write_text(GOOD_DOCKERFILE)
            (root / 'ui-check.yaml').write_text('x')
            (root / 'app.py').write_text(code)
            with mock.patch.object(magehand, 'check_build_workflow', lambda root: []):  # reads GitHub; tested alone
                return magehand.check_code(root, check_app([{'name': 'M', 'value': 'x'}], services), CATALOG_MODELS)

    def test_requested_model_is_fine_default_counts(self):
        self.assertEqual(self.run_check('MODEL = "paid/m2"\n', {'ai': {'type': 'llm', 'models': ['paid/m2']}}), [])
        self.assertEqual(self.run_check("MODEL = 'm1'\n", {'ai': {'type': 'llm'}}), [])

    def test_unrequested_models_are_warnings_comments_ignored(self):
        # Text can't prove a call (AGENTS.md: anything heuristic is a warning), so none of these fail check;
        # whole-line comments aren't reported at all.
        code = ('import os\nr = client.chat(model="paid/m2")\nDISPLAY = {"model": "paid/m2", "available": False}\n'
                'B = os.environ.get("M", "paid/m2")\n"""client.chat(model="paid/m2")"""\n'
                'x = 1  # Previously model="paid/m2"\n# Previously used "paid/m2"\n    // was "paid/m2"\n')
        found = self.run_check(code, {'ai': {'type': 'llm', 'models': ['m1']}})
        self.assertEqual([(f['level'], f['where']) for f in found],
                         [('warning', f'app.py:{n}') for n in (2, 3, 4, 5, 6)])
        self.assertIn('LiteLLM refuses it (403) if the code calls it', found[0]['text'])
        self.assertIn('drop this fallback', found[2]['text'])

    def test_no_llm_block(self):
        self.assertIn('requested: none', texts(self.run_check('model = "m1"\n', {}), 'warning')[0])


class ManifestsOnly(unittest.TestCase):
    """check --manifests-only: the deployment (the checkout's deploy/ when it has one), not the code."""

    def check(self, root, apps):
        code, out, _ = CommandLine.run_main(self, 'check', 'demo', '--code', str(root), '--apps-dir', apps,
                                            '--manifests-only', '--json')
        return code, json.loads(out)

    def test_local_deploy_without_a_homelab_apps_copy(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as apps:
            root = deploy_repo(tmp, extra={'deploy/prod/kustomization.yaml': 'x', 'app.py': 'model = "nope"\n'})
            code, result = self.check(root, apps)
        self.assertEqual((result['deployment'], result['code']), ('deploy', None))
        self.assertEqual([f['where'] for f in result['findings'] if f['level'] == 'error'],
                         ['deploy/prod/kustomization.yaml'])  # deploy/ files checked; app.py (code) not
        self.assertEqual(code, 1)

    def test_local_deploy_wins_over_the_homelab_apps_copy(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as apps:
            deploy_repo(pathlib.Path(apps) / 'apps/demo')  # homelab-apps' copy: apps/demo/deploy/... is not it
            (pathlib.Path(apps) / 'apps/demo/app.yaml').write_text('services: {}\n')
            (pathlib.Path(apps) / 'apps/demo/base').mkdir()
            (pathlib.Path(apps) / 'apps/demo/base/deployment.yaml').write_text(DEPLOYMENT)
            _, result = self.check(deploy_repo(tmp), apps)
        self.assertEqual(result['deployment'], 'deploy')

    def test_homelab_apps_ci_unchanged(self):
        # homelab-apps CI: run from its checkout (no deploy/ at the top), the deployment is apps/<app>/.
        with tempfile.TemporaryDirectory() as apps:
            (pathlib.Path(apps) / 'apps/demo/base').mkdir(parents=True)
            (pathlib.Path(apps) / 'apps/demo/app.yaml').write_text('services: {}\n')
            (pathlib.Path(apps) / 'apps/demo/base/deployment.yaml').write_text(DEPLOYMENT)
            _, result = self.check(pathlib.Path(apps), apps)
        self.assertEqual(result['deployment'], 'homelab-apps apps/demo')


class GuideSearch(unittest.TestCase):
    PAGES = {'blocks': 'Intro about blocks.\n\n## Web search\n\nAdd search: true.\n\n## Models\n\nThe models.\n',
             'README': '# Guide\n\nApps.\n\n## Who the user is\n\nauthentik headers.\n'}

    def test_sections(self):
        self.assertEqual(magehand.sections(self.PAGES['blocks']),
                         [('', 'Intro about blocks.'), ('Web search', 'Add search: true.'), ('Models', 'The models.')])

    def test_best_section_first(self):
        hits = magehand.search_sections(self.PAGES, 'how do I add web search')
        self.assertEqual((hits[0][1], hits[0][2]), ('blocks', 'Web search'))

    def test_no_match(self):
        self.assertEqual(magehand.search_sections(self.PAGES, 'kubernetes operators'), [])

    def test_the_catalog_needs_no_list_of_pages(self):
        # #134: an outage fails the list, which has no offline copy, while the catalog has one.
        out = io.StringIO()
        with mock.patch.object(magehand, 'github_dir', lambda *a, **k: []), \
                mock.patch.object(magehand, 'github_file', lambda repo, path, **_: f'the {path}'), \
                contextlib.redirect_stdout(out):
            magehand.main(['guide', 'catalog'])
        self.assertEqual(out.getvalue(), 'the catalog.yaml\n')
        with mock.patch.object(magehand, 'github_dir', lambda *a, **k: []), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            magehand.main(['guide'])

    def test_pages_are_the_guide_only(self):
        # homelab-apps' AGENTS.md is that repo's own instructions; the rules every app follows are the guide's rules page.
        read = []
        with mock.patch.object(magehand, 'github_file', lambda repo, path, **_: read.append(path) or ''):
            pages = magehand.guide_pages(['README', 'rules'])
        self.assertEqual(list(pages), ['README', 'rules'])
        self.assertEqual(read, ['docs/platform/README.md', 'docs/platform/rules.md'])


class Skill(unittest.TestCase):
    """The homelab-dev plugin from homelab-apps: Claude Code installs it (auto-update on), Codex gets its skills."""
    OLD = '---\nname: homelab-app\n---\n# Building a homelab app\n\nold text\n'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.claude, self.codex = pathlib.Path(tmp.name) / 'claude', pathlib.Path(tmp.name) / 'codex'
        for name, value in (('CLAUDE_CONFIG_DIR', self.claude), ('CODEX_HOME', self.codex)):
            patcher = mock.patch.dict(os.environ, {name: str(value)})
            patcher.start()
            self.addCleanup(patcher.stop)
        self.calls = []
        self.real_run_claude = magehand.run_claude

        def run_claude(*args, **_):  # as Claude Code does: adding the marketplace declares it in the user settings
            self.calls.append(args)
            if args[:2] == ('marketplace', 'add'):
                self.claude.mkdir(exist_ok=True)
                settings = self.claude / 'settings.json'
                data = json.loads(settings.read_text()) if settings.is_file() else {}
                data.setdefault('extraKnownMarketplaces', {})['homelab'] = {
                    'source': {'source': 'github', 'repo': magehand.APPS_REPO}}
                settings.write_text(json.dumps(data))
            return 0, {'outcome': 'ok'}
        patcher = mock.patch.object(magehand, 'run_claude', run_claude)
        patcher.start()
        self.addCleanup(patcher.stop)

    def old_skill(self, base, text=None):
        folder = base / 'skills' / 'homelab-app'
        folder.mkdir(parents=True)
        (folder / 'SKILL.md').write_text(text or self.OLD)
        return folder

    def test_a_laptop_turns_the_user_install_off_keeps_its_copy_and_loses_the_old_skill(self):
        # homelab#1422 step 5: homelab-dev loads only where a repo's .claude/settings.json turns it on.
        old = self.old_skill(self.claude)

        def run_claude(*args, **_):
            self.calls.append(args)
            if args == ('list',):
                return 0, [{'id': magehand.DEV_PLUGIN_ID, 'scope': 'user', 'enabled': True},
                           {'id': 'other@x', 'scope': 'user', 'enabled': True}]
            return 0, {'outcome': 'ok'}
        with mock.patch.object(magehand, 'install_method', lambda *a: 'uv'), \
                mock.patch.object(magehand, 'run_claude', run_claude), contextlib.redirect_stderr(io.StringIO()):
            done = magehand.install_skill()
        self.assertEqual(self.calls, [('list',), ('disable', 'homelab-dev@homelab', '--scope', 'user')])  # never uninstall
        self.assertFalse(old.exists())
        self.assertEqual(done, ["Claude Code: homelab-dev@homelab per repo, where its .claude/settings.json turns it on"])
        self.calls.clear()
        (self.claude / 'settings.json').write_text(json.dumps({'enabledPlugins': {magehand.DEV_PLUGIN_ID: False}}))

        def off(*args, **_):
            self.calls.append(args)
            return 0, [{'id': magehand.DEV_PLUGIN_ID, 'scope': 'user', 'enabled': False}]
        with mock.patch.object(magehand, 'install_method', lambda *a: 'uv'), mock.patch.object(magehand, 'run_claude', off):
            magehand.install_skill()
        self.assertEqual(self.calls, [('list',)])   # already off: nothing to do

    def test_a_laptop_removes_the_machine_wide_copies_magehand_wrote(self):
        mine = [self.claude / 'skills' / 'impeccable', self.claude / 'skills' / 'frontend-design',
                self.claude / 'agents' / 'impeccable']
        for folder in mine:
            folder.mkdir(parents=True)
            (folder / magehand.DESIGN_MARKER).write_text('pin\n')
        theirs = self.claude / 'skills' / 'magehand-approvals'
        theirs.mkdir()
        err = io.StringIO()
        with mock.patch.object(magehand, 'install_method', lambda *a: 'uv'), contextlib.redirect_stderr(err):
            self.assertTrue(magehand.skill_installed())   # so `upgrade` refreshes, and removes them
            magehand.install_skill()
        self.assertFalse(any(folder.exists() for folder in mine))
        self.assertTrue(theirs.exists())
        self.assertEqual(err.getvalue().count('removed '), 3)

    def test_refresh_says_only_what_changed(self):
        versions = []

        def run_claude(*args, **_):
            self.calls.append(args)
            if args == ('list',):
                return 0, [{'id': magehand.DEV_PLUGIN_ID, 'version': versions.pop(0)}]
            return 0, {'outcome': 'ok'}

        def refresh(listed):
            versions[:] = listed  # skill_installed's look, then before and after the install
            out = io.StringIO()
            with mock.patch.object(magehand, 'run_claude', run_claude), \
                    mock.patch.object(magehand, 'install_method', lambda *a: 'uv'), \
                    mock.patch.object(magehand, 'install_design_skills', lambda: ([], [])), \
                    mock.patch.object(magehand, 'github_token', lambda: 't'), \
                    mock.patch.object(magehand, 'lab_health', lambda: 200), \
                    contextlib.redirect_stdout(out):
                magehand.setup_refresh('lab.example.com')
            return [line for line in out.getvalue().splitlines() if line.startswith('refreshed')]
        # skill_installed's look, before, plugin_per_project's, after
        self.assertEqual(refresh(['1.0.5', '1.0.5', '1.0.5', '1.0.6']),
                         [f'refreshed Claude Code: {magehand.DEV_PLUGIN_ID} (1.0.5 -> 1.0.6)'])
        self.assertEqual(refresh(['1.0.6', '1.0.6', '1.0.6', '1.0.6']), [])

    def test_a_skill_magehand_did_not_write_stays(self):
        mine = self.old_skill(self.claude, '---\nname: homelab-app\n---\n# My own notes\n')
        with mock.patch.object(magehand, 'install_method', lambda *a: 'uv'):
            magehand.install_skill()
        self.assertTrue(mine.exists())
        self.assertFalse(magehand.old_skill(mine))
        (mine / 'SKILL.md').write_text(self.OLD)
        (mine / 'notes.md').write_text('mine')
        self.assertFalse(magehand.old_skill(mine))  # another file in it: not only what magehand wrote

    def test_a_managed_copy_installs_no_plugin_and_writes_no_skills(self):
        # The agents' VM (homelab#1422 step 6): the builder loads the plugin itself; its reviewers and coding workers
        # load no platform skills, so nothing is written to Claude Code's or Codex's skills folder, and GitHub isn't read.
        self.codex.mkdir()
        old = self.old_skill(self.claude)

        def no_github(*args, **_):
            raise AssertionError('read GitHub')
        with mock.patch.object(magehand, 'install_method', lambda *a: 'managed'), \
                mock.patch.object(magehand, 'github_file', no_github), mock.patch.object(magehand, 'github_dir', no_github):
            self.assertEqual(magehand.install_skill(), [])
        self.assertEqual(self.calls, [])
        self.assertTrue((old / 'SKILL.md').is_file())   # provision removes old copies, by its marker; magehand leaves them
        self.assertFalse((self.codex / 'skills').exists())

    def test_a_failed_step_is_a_warning_and_stops_the_rest(self):
        def failing(*args, **_):
            self.calls.append(args)
            return 1, 'Plugin "homelab-dev" not found'
        err = io.StringIO()
        with mock.patch.object(magehand, 'run_claude', failing), \
                mock.patch.object(magehand, 'install_method', lambda *a: 'uv'), contextlib.redirect_stderr(err):
            self.assertEqual(magehand.install_skill(), [])
        self.assertEqual(len(self.calls), 1)
        self.assertIn('magehand: warning: the homelab-dev plugin: `claude plugin list`', err.getvalue())

    def test_a_laptop_removes_the_codex_copies_magehand_wrote_and_keeps_the_rest(self):
        # Codex reads each checkout's .agents/skills now (agents sync): machine-wide copies would load in every repo,
        # and twice beside a checkout's own.
        mine = self.codex / 'skills' / 'dev-backend'
        mine.mkdir(parents=True)
        (mine / 'SKILL.md').write_text('copied')
        (mine / magehand.DESIGN_MARKER).write_text('homelab-dev 1.0.5\n')
        foreign = self.codex / 'skills' / 'my-own'
        foreign.mkdir()
        (foreign / 'SKILL.md').write_text('mine')
        err = io.StringIO()
        with mock.patch.object(magehand, 'install_method', lambda *a: 'uv'), contextlib.redirect_stderr(err):
            magehand.install_skill()
        self.assertFalse(mine.exists())
        self.assertTrue((foreign / 'SKILL.md').is_file())
        self.assertIn(f'removed {mine}', err.getvalue())

    def test_an_unreadable_old_skill_is_not_ours(self):
        folder = self.claude / 'skills' / 'homelab-app'
        folder.mkdir(parents=True)
        (folder / 'SKILL.md').write_bytes(b'\xff\xfe not utf-8')
        self.assertFalse(magehand.old_skill(folder))

    def test_run_claude_reads_a_list_and_a_result_line(self):
        outputs = iter(['[\n  {"id": "homelab-dev@homelab"}\n]\n',
                        'Cloning...\n{"outcome": "error", "message": "no marketplace"}\n'])
        with mock.patch.object(magehand, 'run_claude', self.real_run_claude), \
                mock.patch.object(magehand.shutil, 'which', lambda _n: '/bin/claude'), \
                mock.patch.object(magehand.subprocess, 'run',
                                  lambda argv, **_: subprocess.CompletedProcess(argv, 0, next(outputs), '')):
            self.assertTrue(magehand.dev_plugin_installed())
            self.assertEqual(magehand.run_claude('install', 'x'), (1, 'no marketplace'))
        with mock.patch.object(magehand, 'run_claude', self.real_run_claude), \
                mock.patch.object(magehand.shutil, 'which', lambda _n: None):
            self.assertEqual(magehand.run_claude('list')[0], None)
            self.assertFalse(magehand.dev_plugin_installed())


class New(unittest.TestCase):
    """magehand new: the app's private repo from the template, with the homelab bot invited."""

    def setUp(self):
        self.saved = magehand.gh_cli
        self.calls = []
        self.posted = []
        self.addCleanup(setattr, magehand, 'gh_cli', self.saved)

    def fake(self, exists=None, collaborator=False, ruleset=False, ruleset_status=0, existing=None, invited=False,
             checks=None):
        """`existing` is the ruleset already on the repo (default: ours when `ruleset`); `checks` is the
        required-checks ruleset on it (default: ours when `ruleset`); `collaborator` is True (write), 'read' or
        False, and `invited` says an invitation for the bot is pending."""
        existing = existing if existing is not None else (dict(magehand.RULESET, id=7) if ruleset else None)
        checks = checks if checks is not None else (dict(magehand.CHECKS_RULESET, id=8) if ruleset else None)

        def gh(*args, **kw):
            self.calls.append(args)
            if args[:3] == ('api', '-X', 'POST'):
                self.posted.append(kw.get('stdin'))
            if args[:2] == ('api', 'repos/davidlarrimore/elvis/rulesets'):
                listed = [{'id': 7, 'name': existing['name']}] if existing else []
                return ruleset_status, json.dumps(listed), 'HTTP 403' if ruleset_status else ''
            if args[:2] == ('api', 'repos/davidlarrimore/elvis/rulesets/7'):
                return 0, json.dumps(existing), ''
            if args[:2] == ('api', 'repos/davidlarrimore/elvis/rulesets/8'):
                return 0, json.dumps(checks), ''
            if args[:2] == ('api', 'repos/davidlarrimore/elvis') and '.default_branch' in args:
                return 0, 'main\n', ''
            if args[0] == 'api' and args[1].startswith('repos/davidlarrimore/elvis/rules/branches/main'):
                covered = existing and existing.get('conditions', {}).get('ref_name', {}).get('include') == ['~DEFAULT_BRANCH']
                applied = [{'type': 'pull_request', 'ruleset_id': 7}] if covered else []
                applied += [dict(rule, ruleset_id=8) for rule in (checks or {}).get('rules', [])]
                return 0, json.dumps(applied), ''
            if args[:3] == ('api', '-X', 'POST'):
                return ruleset_status, '', 'HTTP 403' if ruleset_status else ''
            if args[:2] == ('api', 'repos/davidlarrimore/elvis'):
                return (1, '', 'Not Found') if exists is None else (0, exists + '\n', '')
            if args[:1] == ('api',) and args[1].endswith('/collaborators/davidlarrimore-bot'):
                return (0, '', '') if collaborator else (1, '', 'gh: Not Found (HTTP 404)')
            if args[:1] == ('api',) and args[1].endswith('/collaborators/davidlarrimore-bot/permission'):
                return 0, {'read': 'read read', 'maintain': 'write maintain'}.get(collaborator, 'write write') + '\n', ''
            if args[:1] == ('api',) and args[1].startswith('repos/davidlarrimore/elvis/invitations'):
                return 0, json.dumps([{'invitee': {'login': 'davidlarrimore-bot'}}] if invited else []), ''
            return 0, '', ''
        magehand.gh_cli = gh

    def run_new(self, *argv):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            return magehand.cmd_new(magehand.build_parser().parse_args(['new', *argv]))

    def test_creates_private_from_the_template_and_invites_the_bot(self):
        self.fake()
        self.run_new('elvis')
        self.assertIn(('repo', 'create', 'davidlarrimore/elvis', '--private', '--template',
                       'davidlarrimore/homelab-app-template'), self.calls)
        self.assertIn(('api', '-X', 'PUT', 'repos/davidlarrimore/elvis/collaborators/davidlarrimore-bot',
                       '-f', 'permission=push'), self.calls)

    def test_adds_the_approval_ruleset(self):
        self.fake()
        self.run_new('elvis')
        self.assertIn(('api', '-X', 'POST', 'repos/davidlarrimore/elvis/rulesets', '--input', '-'), self.calls)

    def test_turns_on_the_security_alerts(self):
        """Renovate's security PRs read GitHub's alerts, and a new repo starts with them off (cross-spawn,
        2026-12-01): `new` turns them on (alerts only, never Dependabot's update PRs), also when repairing."""
        for exists in (None, 'true'):
            self.calls.clear()
            self.fake(exists=exists, collaborator=True)
            saved = magehand.gh_cli

            def gh(*args, saved=saved, **kw):  # alerts off: GitHub's 404
                if args[:2] == ('api', 'repos/davidlarrimore/elvis/vulnerability-alerts'):
                    self.calls.append(args)
                    return 1, '', 'gh: Not Found (HTTP 404)'
                return saved(*args, **kw)
            magehand.gh_cli = gh
            self.run_new('elvis')
            self.assertIn(('api', '-X', 'PUT', 'repos/davidlarrimore/elvis/vulnerability-alerts'), self.calls)
            self.assertFalse([c for c in self.calls if 'automated-security-fixes' in ' '.join(c)])

    def test_alerts_it_cannot_turn_on_are_a_step_not_a_failure(self):
        import contextlib
        import io
        self.fake(exists='true', collaborator=True)
        saved = magehand.gh_cli

        def gh(*args, **kw):
            if args[:2] == ('api', 'repos/davidlarrimore/elvis/vulnerability-alerts'):
                return 1, '', 'gh: Not Found (HTTP 404)'
            if args[:4] == ('api', '-X', 'PUT', 'repos/davidlarrimore/elvis/vulnerability-alerts'):
                return 1, '', 'gh: Must have admin rights to Repository. (HTTP 403)'
            return saved(*args, **kw)
        magehand.gh_cli = gh
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.run_new('elvis', '--no-clone')
        self.assertIn('could not turn on security alerts', err.getvalue())
        self.assertEqual(magehand.alerts_steps('davidlarrimore/elvis', 'failed'),
                         ['run:   gh api -X PUT repos/davidlarrimore/elvis/vulnerability-alerts   '
                          '# security alerts (only an admin can)'])

    def test_a_weakened_ruleset_is_reported_not_called_fine_and_not_changed(self):
        import contextlib
        import io
        for weak, why in ((dict(magehand.RULESET, id=7, enforcement='disabled'), 'enforcement'),
                          (dict(magehand.RULESET, id=7, conditions={'ref_name': {'include': ['refs/heads/x']}}), 'default branch'),
                          (dict(magehand.RULESET, id=7, rules=[]), 'approving review')):
            self.calls.clear()
            self.fake(exists='true', collaborator=True, existing=weak, checks=dict(magehand.CHECKS_RULESET, id=8))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.run_new('elvis')
            self.assertIn(why, err.getvalue())
            self.assertNotIn('already there', err.getvalue())
            self.assertFalse([c for c in self.calls if '-X' in c], why)  # nothing is rewritten

    def test_a_refused_ruleset_warns_and_does_not_fail(self):
        import contextlib
        import io
        self.fake(exists='true', collaborator=True, ruleset_status=1)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.run_new('elvis')
        self.assertIn('without a review', err.getvalue())

    def required_posted(self):
        return [[c['context'] for r in json.loads(body)['rules'] if r['type'] == 'required_status_checks'
                 for c in r['parameters']['required_status_checks']] for body in self.posted]

    def test_a_repair_requires_all_three(self):
        # homelab#731: every app runs every check through app.yaml, so a repair requires all three (no "partial"
        # state for an app made before the static checks).
        import contextlib
        import io
        self.fake(exists='true', collaborator=True, existing=dict(magehand.RULESET, id=7), checks={})
        with contextlib.redirect_stderr(io.StringIO()):
            self.run_new('elvis')
        self.assertEqual(self.required_posted(), [list(magehand.REQUIRED_CHECKS)])
        step = magehand.checks_steps('davidlarrimore/elvis', 'weak')[0]
        self.assertIn(f'require {magehand.REQUIRED_NAMES} on main with no bypass', step)

    def test_only_a_jobs_real_call_counts(self):
        call = 'davidlarrimore/homelab-apps/.github/workflows/checks.yaml@main'
        self.assertEqual(magehand.platform_checks_call(f'on: [pull_request]\njobs:\n  checks:\n    uses: "{call}"\n'),
                         'main')  # quoted: still a call
        self.assertEqual(magehand.platform_checks_call(f'on: [push]\njobs:\n  c:\n    uses: {call}\n'), 'main')
        for text in (f'on: [pull_request]\njobs:\n  checks:\n    runs-on: x\n    # uses: {call}\n',  # a comment
                     f'on: [pull_request]\nenv:\n  X: "uses: {call}"\n', 'not: [valid', '', '[1]',
                     'on: [pull_request]\njobs:\n  c:\n    uses: davidlarrimore/homelab-apps/.github/workflows/checks.yaml@\n'):
            self.assertIsNone(magehand.platform_checks_call(text), text)

    def test_verify_follows_app_yaml_to_the_checks_it_runs(self):
        # homelab#731: an app's build.yaml calls app.yaml, whose checks job pins checks.yaml's ref.
        app = 'jobs:\n  checks:\n    uses: davidlarrimore/homelab-apps/.github/workflows/checks.yaml@abc123\n'
        with tempfile.TemporaryDirectory() as tmp:
            top = pathlib.Path(tmp)
            (top / '.github/workflows').mkdir(parents=True)
            (top / magehand.BUILD_WORKFLOW).write_text(
                'jobs:\n  platform:\n    uses: davidlarrimore/homelab-apps/.github/workflows/app.yaml@main\n')
            asked = []

            def github_file(repo, path, required=True, ref='main'):
                asked.append((repo, path, ref))
                return app
            with mock.patch.object(magehand, 'github_file', github_file):
                self.assertEqual(magehand.checks_ref(top), 'abc123')
            self.assertEqual(asked, [(magehand.APPS_REPO, magehand.APP_WORKFLOW, 'main')])
            (top / magehand.BUILD_WORKFLOW).write_text('jobs:\n  x:\n    runs-on: y\n')
            self.assertIsNone(magehand.checks_ref(top))

    def test_verify_with_apps_dir_looks_up_no_ref(self):
        # #136's review: --apps-dir names the config; an older checkout without app.yaml must not stop verify.
        src = pathlib.Path(magehand.__file__).read_text()
        self.assertIn('ref = None if APPS_DIR else checks_ref(work)', src)

    def test_adds_the_required_checks_ruleset_with_no_bypass(self):
        self.fake(exists='true', collaborator=True, existing=dict(magehand.RULESET, id=7), checks={})
        self.run_new('elvis')
        posted = [c for c in self.calls if c[:3] == ('api', '-X', 'POST')]
        self.assertEqual(posted, [('api', '-X', 'POST', 'repos/davidlarrimore/elvis/rulesets', '--input', '-')])
        # Every app runs all three (app.yaml), so a new ruleset requires all three.
        with mock.patch.object(magehand, 'checks_status', lambda repo: ('missing', '')):
            self.posted = []
            import contextlib
            import io
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(magehand.ensure_checks('davidlarrimore/elvis'), 'created')
        self.assertEqual(self.required_posted(), [list(magehand.REQUIRED_CHECKS)])
        self.assertEqual(magehand.CHECKS_RULESET['bypass_actors'], [])
        rule = next(r for r in magehand.CHECKS_RULESET['rules'] if r['type'] == 'required_status_checks')
        self.assertEqual([c['context'] for c in rule['parameters']['required_status_checks']],
                         ['platform / security / scan', 'platform / image / result', 'platform / checks / pre-commit'])

    def test_checks_a_merge_could_skip_are_reported_not_changed(self):
        import contextlib
        import io
        bypass = dict(magehand.CHECKS_RULESET, id=8, bypass_actors=magehand.RULESET['bypass_actors'])
        one = dict(magehand.CHECKS_RULESET, id=8, rules=[{'type': 'required_status_checks', 'parameters': {
            'required_status_checks': [{'context': 'platform / security / scan'}]}}])
        for weak, why in ((bypass, 'bypass'),
                          (one, 'platform / image / result, platform / checks / pre-commit not required')):
            self.calls.clear()
            self.fake(exists='true', collaborator=True, ruleset=True, checks=weak)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.run_new('elvis')
            self.assertIn(why, err.getvalue())
            self.assertFalse([c for c in self.calls if '-X' in c], why)

    def test_ruleset_matches_homelabs_approval_rule(self):
        rule = magehand.RULESET['rules'][0]['parameters']
        self.assertEqual((rule['required_approving_review_count'], rule['dismiss_stale_reviews_on_push'],
                          rule['require_last_push_approval']), (1, True, True))
        self.assertEqual(magehand.RULESET['bypass_actors'][0]['bypass_mode'], 'pull_request')

    def test_rerun_changes_nothing(self):
        self.fake(exists='true', collaborator=True, ruleset=True)
        self.run_new('elvis')
        self.assertFalse([c for c in self.calls if c[:2] == ('repo', 'create') or '-X' in c])

    def test_repairs_an_existing_repo_and_says_what_is_left(self):
        # issue #44: a repo made without `new` has neither the bot nor the ruleset.
        import contextlib
        import io
        self.fake(exists='false')
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            magehand.cmd_new(magehand.build_parser().parse_args(['new', 'elvis', '--no-clone']))
        self.assertIn(('api', '-X', 'PUT', 'repos/davidlarrimore/elvis/collaborators/davidlarrimore-bot',
                       '-f', 'permission=push'), self.calls)
        self.assertIn(('api', '-X', 'POST', 'repos/davidlarrimore/elvis/rulesets', '--input', '-'), self.calls)
        self.assertIn('invited with write', err.getvalue())
        self.assertIn("ruleset 'main: owner approves' added", err.getvalue())
        left = out.getvalue()
        self.assertIn('--visibility private', left)
        self.assertIn('magehand pr ready N', left)
        self.assertNotIn('write: the code', left)  # not the new-repo steps

    def test_a_read_only_or_invited_bot_is_given_write_again(self):
        import contextlib
        import io
        for collaborator, invited, said in (('read', False, 'raised from read to write'),
                                            (False, True, 'invitation renewed')):
            self.calls.clear()
            self.fake(exists='true', collaborator=collaborator, ruleset=True, invited=invited)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.run_new('elvis', '--no-clone')
            self.assertIn(said, err.getvalue())
            self.assertEqual([c for c in self.calls if '-X' in c],
                             [('api', '-X', 'PUT', 'repos/davidlarrimore/elvis/collaborators/davidlarrimore-bot',
                               '-f', 'permission=push')])

    def test_nothing_left_on_a_set_up_repo_and_no_clone_inside_its_checkout(self):
        import contextlib
        import io
        self.fake(exists='true', collaborator=True, ruleset=True)
        saved = magehand.current_repo
        magehand.current_repo = lambda *a: 'davidlarrimore/elvis'
        self.addCleanup(setattr, magehand, 'current_repo', saved)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            magehand.cmd_new(magehand.build_parser().parse_args(['new', 'elvis']))
        self.assertIn('nothing left for you', out.getvalue())
        self.assertFalse([c for c in self.calls if c[:2] == ('repo', 'clone')])

    def test_a_maintainer_bot_is_left_alone(self):
        self.fake(exists='true', collaborator='maintain', ruleset=True)
        self.run_new('elvis', '--no-clone')
        self.assertFalse([c for c in self.calls if '-X' in c])

    def test_repair_summary_keeps_an_app_name_it_could_not_write(self):
        # `new REPO --app-name APP` on an existing repo whose deploy/app.yaml names another app exits 1: the
        # summary must not say there is nothing left.
        for named in ('differs', 'failed'):
            text = magehand.repair_summary('davidlarrimore/lab-website', True, 'collaborator', 'exists', None,
                                           pathlib.Path('lab-website'), 'lab', named)
            self.assertIn('app: "lab"', text)
            self.assertNotIn('nothing left', text)

    def test_an_archived_repo_is_a_retired_app_and_left_alone(self):
        self.fake(exists='true\ntrue')
        with self.assertRaises(SystemExit):
            self.run_new('elvis', '--no-clone')
        self.assertFalse([c for c in self.calls if '-X' in c])

    def test_existing_public_repo_gets_the_bot_and_a_warning(self):
        import contextlib
        import io
        self.fake(exists='false')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.run_new('elvis')
        self.assertIn('PUBLIC', err.getvalue())
        self.assertFalse([c for c in self.calls if c[0] == 'repo' and c[1] != 'clone'])  # visibility is the owner's call
        self.assertTrue([c for c in self.calls if '-X' in c])

    def with_contents(self, existing=None, put_fails=0):
        """Add deploy/app.yaml reads (`existing` text, else 404) and writes (the first `put_fails` fail) to fake()."""
        inner, writes = magehand.gh_cli, []

        def gh(*args, **kw):
            if any(a.endswith('/contents/deploy/app.yaml') for a in args):
                self.calls.append(args)
                if args[:3] == ('api', '-X', 'PUT'):
                    if put_fails > len(writes):
                        writes.append(None)
                        return 1, '', 'HTTP 404'
                    writes.append(args)
                    return 0, '', ''
                return (0, existing, '') if existing is not None else (1, '', 'HTTP 404')
            return inner(*args, **kw)
        magehand.gh_cli = gh
        return writes

    def test_app_name_seeds_deploy_app_yaml_on_the_new_repo(self):
        import base64
        self.fake()
        writes = self.with_contents()
        self.run_new('elvis', '--app-name', 'lab')
        self.assertIn(('repo', 'create', 'davidlarrimore/elvis', '--private', '--template',
                       'davidlarrimore/homelab-app-template'), self.calls)
        self.assertEqual(len(writes), 1)
        body = dict(a.split('=', 1) for a in writes[0][3:] if '=' in a and not a.startswith('repos/'))
        text = base64.b64decode(body['content']).decode()
        self.assertIn('\napp: "lab"\n', text)
        self.assertEqual(magehand.yaml.safe_load(text)['app'], 'lab')
        # the seeding commit comes before the ruleset can ask for a review
        put = next(i for i, c in enumerate(self.calls) if c[:3] == ('api', '-X', 'PUT') and 'deploy/app.yaml' in c[3])
        rules = next(i for i, c in enumerate(self.calls) if c[:3] == ('api', '-X', 'POST'))
        self.assertLess(put, rules)

    def test_app_name_write_is_retried_while_the_template_copy_settles(self):
        self.fake()
        saved, magehand.time.sleep = magehand.time.sleep, lambda _s: None
        self.addCleanup(setattr, magehand.time, 'sleep', saved)
        writes = self.with_contents(put_fails=2)
        self.run_new('elvis', '--app-name', 'lab')
        self.assertEqual(len([w for w in writes if w]), 1)

    def test_app_name_states_on_an_existing_repo(self):
        for existing, state in (('app: lab\nservices: {}\n', 'present'), ('services: {}\n', 'differs'),
                                ('app: other\n', 'differs')):
            self.fake(exists='true', collaborator=True, ruleset=True)
            writes = self.with_contents(existing=existing)
            self.assertEqual(magehand.ensure_app_name('davidlarrimore/elvis', 'lab'), state)
            self.assertEqual(writes, [], state)  # never rewrites a deploy/app.yaml that exists

    def test_names_that_are_not_yaml_strings_bare_round_trip_as_strings(self):
        import base64
        for app in ('true', 'yes', 'null', '123', 'on', '1e3'):
            self.fake()
            writes = self.with_contents()
            self.run_new('elvis', '--app-name', app)
            body = dict(a.split('=', 1) for a in writes[-1][3:] if a.startswith('content='))
            seeded = magehand.yaml.safe_load(base64.b64decode(body['content']).decode())
            self.assertEqual(seeded['app'], app, app)

    def test_a_failed_naming_commit_exits_1_after_the_rest_is_set_up(self):
        import contextlib
        import io
        self.fake()
        self.with_contents(put_fails=99)
        saved, magehand.time.sleep = magehand.time.sleep, lambda _s: None
        self.addCleanup(setattr, magehand.time, 'sleep', saved)
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as ctx:
                magehand.cmd_new(magehand.build_parser().parse_args(['new', 'elvis', '--app-name', 'lab', '--json']))
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn('could not write deploy/app.yaml', err.getvalue())
        self.assertEqual(json.loads(out.getvalue())['app_name'], 'failed')
        self.assertIn(('api', '-X', 'POST', 'repos/davidlarrimore/elvis/rulesets', '--input', '-'), self.calls)
        self.assertIn(('api', '-X', 'PUT', 'repos/davidlarrimore/elvis/collaborators/davidlarrimore-bot',
                       '-f', 'permission=push'), self.calls)

    def test_a_repo_that_names_another_app_exits_1(self):
        self.fake(exists='true', collaborator=True, ruleset=True)
        self.with_contents(existing='app: other\nservices: {}\n')
        with self.assertRaises(SystemExit) as ctx:
            self.run_new('elvis', '--app-name', 'lab')
        self.assertEqual(ctx.exception.code, 1)

    def test_new_clones_the_repo_unless_told_not_to(self):
        self.fake()
        self.run_new('elvis', '--dir', '/nonexistent-parent-x/elvis')
        self.assertIn(('repo', 'clone', 'davidlarrimore/elvis', '/nonexistent-parent-x/elvis'), self.calls)
        self.calls.clear()
        self.fake()
        self.run_new('elvis', '--no-clone')
        self.assertFalse([c for c in self.calls if c[:2] == ('repo', 'clone')])

    def test_an_existing_directory_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / 'x').write_text('x')
            self.fake()
            self.run_new('elvis', '--dir', tmp)
            self.assertFalse([c for c in self.calls if c[:2] == ('repo', 'clone')])

    def test_summary_lists_your_steps_and_the_automatic_ones_apart(self):
        text = magehand.new_summary('davidlarrimore/lab-website', 'lab-website', 'lab', pathlib.Path('lab-website'),
                                    'seeded', 'cloned')
        you, then = text.split('\n\nThen, by itself')
        self.assertNotIn('gh repo clone', you)          # cloned already: not a step
        self.assertIn('1. run:   cd lab-website', you)  # a program can't change your shell's directory
        self.assertIn('2. write: the code', you)
        self.assertIn('run:   magehand check', you)
        self.assertIn('https://lab-dev.', then)          # the app, not the repo
        self.assertNotIn('lab-website-dev', text)

    def test_a_file_where_the_clone_would_go_stops_before_github(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp) / 'elvis'
            target.write_text('a file')
            self.fake()
            with self.assertRaises(SystemExit) as ctx:
                self.run_new('elvis', '--dir', str(target))
            self.assertEqual(ctx.exception.code, 2)
            self.assertEqual(self.calls, [])  # nothing was created or invited
            self.run_new('elvis', '--dir', str(target), '--no-clone')  # but --no-clone doesn't care

    def test_paths_in_commands_survive_a_shell(self):
        import shlex
        for path in ('/tmp/my apps/elvis', "/tmp/it's here", '/tmp/a;b$(c)', '-x', 'plain'):
            quoted = magehand.shell_path(pathlib.Path(path))
            word = shlex.split(quoted)
            self.assertEqual(len(word), 1, path)
            self.assertEqual(word[0], './-x' if path == '-x' else path)
            text = magehand.new_summary('davidlarrimore/elvis', 'elvis', 'elvis', pathlib.Path(path), 'seeded', 'cloned')
            cd = next(l for l in text.splitlines() if 'run:   cd' in l).split('run:   ', 1)[1]
            self.assertEqual(shlex.split(cd)[0], 'cd')
            self.assertEqual(shlex.split(cd)[-1], './-x' if path == '-x' else path)
            clone = magehand.new_summary('davidlarrimore/elvis', 'elvis', 'elvis', pathlib.Path(path), 'seeded', 'failed')
            line = next(l for l in clone.splitlines() if 'gh repo clone' in l).split('run:   ', 1)[1]
            self.assertEqual(shlex.split(line)[-1], './-x' if path == '-x' else path)

    def test_a_leading_dash_directory_is_not_read_as_an_option(self):
        self.fake()
        self.run_new('elvis', '--dir=-weird')
        self.assertIn(('repo', 'clone', 'davidlarrimore/elvis', './-weird'), self.calls)

    def test_summary_when_not_cloned_or_not_named(self):
        text = magehand.new_summary('davidlarrimore/lab-website', 'lab-website', 'lab', pathlib.Path('lab-website'),
                                    'failed', 'failed')
        self.assertIn('1. run:   gh repo clone davidlarrimore/lab-website lab-website', text)
        self.assertIn('2. run:   cd lab-website', text)
        self.assertIn('3. edit:  make the first line of deploy/app.yaml `app: "lab"`', text)
        self.assertIn('https://lab-website-dev.', text)  # still the repo's name until it is fixed

    def test_nothing_is_touched_until_the_template_copy_has_landed(self):
        """The copy is asynchronous: a commit or a ruleset on main before it lands makes it fail."""
        saved, magehand.time.sleep = magehand.time.sleep, lambda _s: None
        self.addCleanup(setattr, magehand.time, 'sleep', saved)
        self.fake()
        inner = magehand.gh_cli
        polls = []

        def gh(*args, **kw):
            if args[:1] == ('api',) and args[1].endswith('/contents/AGENTS.md'):
                polls.append(args)
                return (1, '', 'HTTP 404') if len(polls) < 3 else (0, '', '')
            return inner(*args, **kw)
        magehand.gh_cli = gh
        self.run_new('elvis')
        order = [c for c in self.calls if c[0] == 'repo' and c[1] == 'create' or '-X' in c]
        self.assertEqual(len(polls), 3)  # polled until the files were there
        self.assertEqual(order[0][:2], ('repo', 'create'))

    def test_a_template_copy_that_never_lands_changes_nothing_more(self):
        saved, magehand.time.sleep = magehand.time.sleep, lambda _s: None
        self.addCleanup(setattr, magehand.time, 'sleep', saved)
        self.fake()
        inner = magehand.gh_cli
        magehand.gh_cli = lambda *a, **k: (1, '', 'HTTP 404') if a[:1] == ('api',) and '/contents/' in a[1] \
            else inner(*a, **k)
        with self.assertRaises(SystemExit) as ctx:
            self.run_new('elvis', '--app-name', 'lab')
        self.assertIn('has not finished', str(ctx.exception.code))
        self.assertFalse([c for c in self.calls if '-X' in c])  # no bot invite, no seed, no ruleset

    def test_an_unreadable_api_is_not_reported_as_a_missing_copy(self):
        """403/401/network on the probe says "could not check", never advice to delete or restore the repo."""
        saved, magehand.time.sleep = magehand.time.sleep, lambda _s: None
        self.addCleanup(setattr, magehand.time, 'sleep', saved)
        for exists, error in (('true', 'HTTP 403: API rate limit exceeded'), (None, 'HTTP 401: Bad credentials'),
                              ('true', 'dial tcp: lookup api.github.com: no such host')):
            self.calls.clear()
            self.fake(exists=exists, collaborator=True, ruleset=True)
            inner = magehand.gh_cli
            magehand.gh_cli = lambda *a, __e=error, __i=inner, **k: (1, '', __e) \
                if a[:1] == ('api',) and '/contents/' in a[1] else __i(*a, **k)
            with self.assertRaises(SystemExit) as ctx:
                self.run_new('elvis')
            message = str(ctx.exception.code)
            self.assertIn('could not check', message, error)
            self.assertIn(error, message)
            self.assertNotIn('gh repo delete', message)
            self.assertNotIn('has not finished', message)
            self.assertFalse([c for c in self.calls if '-X' in c])  # still no writes

    def test_an_existing_repo_without_the_template_files_is_reported(self):
        saved, magehand.time.sleep = magehand.time.sleep, lambda _s: None
        self.addCleanup(setattr, magehand.time, 'sleep', saved)
        self.fake(exists='true', collaborator=True, ruleset=True)
        inner = magehand.gh_cli
        magehand.gh_cli = lambda *a, **k: (1, '', 'HTTP 404') if a[:1] == ('api',) and '/contents/' in a[1] \
            else inner(*a, **k)
        with self.assertRaises(SystemExit) as ctx:
            self.run_new('elvis')
        self.assertIn('gh repo delete davidlarrimore/elvis', str(ctx.exception.code))

    def test_without_app_name_nothing_is_written(self):
        self.fake()
        writes = self.with_contents()
        self.run_new('elvis')
        self.assertEqual(writes, [])
        self.assertFalse([c for c in self.calls if any(a.endswith('/contents/deploy/app.yaml') for a in c)])

    def test_app_name_is_validated_like_a_name(self):
        self.fake()
        for argv in (('elvis', '--app-name', 'Lab'), ('elvis', '--app-name', 'litellm'),
                     ('elvis', '--app-name', 'lab-dev'), ('elvis', '--app-name', 'kube-x')):
            with self.assertRaises(SystemExit) as ctx:
                self.run_new(*argv)
            self.assertEqual(ctx.exception.code, 2, argv)
        self.assertEqual(self.calls, [])

    def test_bad_and_reserved_names(self):
        self.fake()
        for name in ('Elvis', '-x', 'a' * 41, 'litellm', 'homelab-apps', 'crawl-fetch',
                     'auth', 'object-storage', 'files', 'files-dev',  # homelab-apps' list too (homelab#790)
                     'sablier', 'outbound-mail', 'github-hooks', 'lab-facts',  # platform namespaces (#156)
                     'grafana', 'prometheus', 'alertmanager', 'llm', 'hooks',  # platform hosts (#156)
                     'hindsight', 'mcp-clients', 'mcp-jwks', 'outage-test', 'allspark', 'ci',
                     'db-access', 'db-elvis'):  # the databases' tunnels (homelab#1494)
            with self.assertRaises(SystemExit) as ctx:
                self.run_new(name)
            self.assertEqual(ctx.exception.code, 2, name)
        self.assertEqual(self.calls, [])


class StayingCurrent(unittest.TestCase):
    def test_newest_tag(self):
        self.assertEqual(magehand.newest_tag(['v0.1.1', 'v0.10.0', 'v0.9.3', 'latest', 'v1.0']), '0.10.0')
        self.assertIsNone(magehand.newest_tag(['nightly']))

    def test_install_method(self):
        home = '/Users/x'
        self.assertEqual(magehand.install_method(f'{home}/.local/share/uv/tools/magehand', '/usr'), 'uv')
        self.assertEqual(magehand.install_method(f'{home}/.local/pipx/venvs/magehand', '/usr'), 'pipx')
        self.assertEqual(magehand.install_method('/opt/magehand', '/usr'), 'managed')
        self.assertEqual(magehand.install_method(f'{home}/src/magehand/.venv', '/usr'), 'venv')
        self.assertEqual(magehand.install_method('/usr', '/usr'), 'unknown')

    def test_latest_version_uses_a_fresh_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            saved, magehand.LATEST_CACHE = magehand.LATEST_CACHE, pathlib.Path(tmp) / 'latest.json'
            try:
                magehand.LATEST_CACHE.write_text(json.dumps({'checked': magehand.time.time(), 'version': '9.9.9'}))
                self.assertEqual(magehand.latest_version(), '9.9.9')  # no network: the cache is fresh
                # Offline: the failure is remembered (with the last version known) and retried after an hour
                magehand.LATEST_CACHE.write_text(json.dumps({'checked': magehand.time.time() - 2 * 86400,
                                                             'version': '9.9.8'}))
                with mock.patch.object(magehand.urllib.request, 'urlopen', mock.Mock(side_effect=OSError('offline'))) as net:
                    self.assertEqual((magehand.latest_version(), magehand.latest_version()), ('9.9.8', '9.9.8'))
                self.assertEqual(net.call_count, 1)
            finally:
                magehand.LATEST_CACHE = saved

    def test_notice_only_when_newer_and_interactive(self):
        import contextlib
        import io
        saved = (magehand.installed_version, magehand.latest_version, magehand.install_method)
        magehand.installed_version, magehand.latest_version = (lambda: '0.2.0'), (lambda: '0.3.0')
        magehand.install_method = lambda: 'uv'
        env = os.environ.pop('CI', None)
        quiet = os.environ.pop('MAGEHAND_NO_UPDATE_CHECK', None)

        class Tty(io.StringIO):
            def isatty(self):
                return True
        try:
            for stream, expect in ((Tty(), True), (io.StringIO(), False)):
                with contextlib.redirect_stderr(stream):
                    magehand.update_notice()
                self.assertEqual('magehand upgrade' in stream.getvalue(), expect)
            with mock.patch.dict(os.environ, {'AI_AGENT': 'claude-code'}):  # an agent reads stderr: it is told
                stream = io.StringIO()
                with contextlib.redirect_stderr(stream):
                    magehand.update_notice()
                self.assertIn('magehand upgrade (tell the user', stream.getvalue())
            magehand.latest_version = lambda: '0.2.0'
            stream = Tty()
            with contextlib.redirect_stderr(stream):
                magehand.update_notice()
            self.assertEqual(stream.getvalue(), '')
        finally:
            magehand.installed_version, magehand.latest_version, magehand.install_method = saved
            if env is not None:
                os.environ['CI'] = env
            if quiet is not None:
                os.environ['MAGEHAND_NO_UPDATE_CHECK'] = quiet


class Runtimes(unittest.TestCase):
    def setUp(self):
        self.saved = (magehand.shutil.which, magehand.quiet, magehand.CONFIG)
        os.environ.pop('MAGEHAND_RUNTIME', None)
        self.tmp = tempfile.TemporaryDirectory()
        magehand.CONFIG = pathlib.Path(self.tmp.name) / 'config.json'

    def tearDown(self):
        magehand.shutil.which, magehand.quiet, magehand.CONFIG = self.saved
        self.tmp.cleanup()

    def fake(self, installed, answers):
        """installed: CLIs on PATH; answers: {(cli, subcommand): (returncode, stdout)}."""
        import types
        magehand.shutil.which = lambda name: f'/usr/bin/{name}' if name in installed else None

        def quiet(cmd, timeout=10):
            rc, out = answers.get((cmd[0], cmd[1]), (1, ''))
            return types.SimpleNamespace(returncode=rc, stdout=out)
        magehand.quiet = quiet

    def test_products(self):
        self.assertEqual(magehand.docker_product('orbstack'), 'OrbStack')
        self.assertEqual(magehand.docker_product('colima'), 'Colima')
        self.assertEqual(magehand.docker_product('rancher-desktop'), 'Rancher Desktop')
        self.assertEqual(magehand.docker_product('default', 'Docker Desktop'), 'Docker Desktop')
        self.assertEqual(magehand.docker_product('default', 'Ubuntu 24.04'), 'Docker')

    def test_detects_running_and_stopped(self):
        self.fake({'docker', 'podman'}, {('docker', 'context'): (0, 'orbstack\n'), ('docker', 'info'): (1, ''),
                                         ('podman', 'info'): (0, '5.4.0')})
        found = magehand.detect_runtimes()
        self.assertEqual([(f['cli'], f['product'], f['running']) for f in found],
                         [('docker', 'OrbStack', False), ('podman', 'Podman', True)])
        self.assertEqual(found[0]['hint'], 'start OrbStack')
        self.assertEqual(magehand.choose_runtime(None, found), 'podman')

    def test_nothing_installed_means_none(self):
        self.fake(set(), {})
        self.assertEqual(magehand.detect_runtimes(), [])
        self.assertIsNone(magehand.choose_runtime(None, []))

    def test_rancher_containerd_is_explained(self):
        self.fake({'nerdctl'}, {})
        found = magehand.detect_runtimes()
        self.assertIn('dockerd (moby)', found[0]['hint'])
        self.assertIsNone(magehand.choose_runtime(None, found))

    def test_configured_wins_and_none_turns_containers_off(self):
        found = [{'cli': 'docker', 'product': 'Docker', 'running': True, 'hint': ''}]
        self.assertEqual(magehand.choose_runtime('podman', found), 'podman')
        self.assertIsNone(magehand.choose_runtime('none', found))

    def test_use_and_auto(self):
        import contextlib
        import io
        self.fake({'podman'}, {})
        with contextlib.redirect_stdout(io.StringIO()):
            magehand.main(['runtime', 'podman'])  # the way people type it
            self.assertEqual(magehand.configured_runtime(), 'podman')
            magehand.main(['runtime', 'use', 'none'])  # 0.4.0's form still works
            self.assertEqual(magehand.configured_runtime(), 'none')
            with contextlib.redirect_stderr(io.StringIO()):
                for bad, code in ((['docker'], 'magehand: docker is not installed'), (['use', 'docker'], 'magehand: docker'),
                                  (['kubernetes'], 2), (['podman', 'extra'], 2)):
                    with self.assertRaises(SystemExit) as raised:
                        magehand.main(['runtime', *bad])  # docker isn't installed in this fake
                    if isinstance(code, int):
                        self.assertEqual(raised.exception.code, code)
                    else:
                        self.assertTrue(str(raised.exception.code).startswith(code))
            self.assertEqual(magehand.configured_runtime(), 'none')
            magehand.main(['runtime', 'auto'])
        self.assertIsNone(magehand.configured_runtime())

    def test_env_overrides_and_is_validated(self):
        os.environ['MAGEHAND_RUNTIME'] = 'kubernetes'
        try:
            with self.assertRaises(SystemExit):
                magehand.configured_runtime()
            os.environ['MAGEHAND_RUNTIME'] = 'docker'
            self.assertEqual(magehand.configured_runtime(), 'docker')
        finally:
            os.environ.pop('MAGEHAND_RUNTIME', None)


class Agents(unittest.TestCase):
    TEMPLATE = '# Rules\n\nnew platform rules\n\n## This app\n\n(describe it)\n'

    def run_agents(self, current, *argv):
        import contextlib
        import io
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'AGENTS.md'
            if current is not None:
                path.write_text(current)
            saved = magehand.github_file
            magehand.github_file = lambda repo, name, required=True: self.TEMPLATE
            code = 0
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    try:
                        magehand.main(['update-agents', '--code', tmp, *argv])
                    except SystemExit as exit_:
                        code = exit_.code if isinstance(exit_.code, int) else 1
            finally:
                magehand.github_file = saved
            return code, path.read_text() if path.is_file() else None

    def test_split(self):
        self.assertEqual(magehand.split_agents('a\n## This app\nb\n'), ('a\n', '## This app\nb\n'))
        self.assertEqual(magehand.split_agents('a\n## This application\n'), ('a\n## This application\n', None))

    def test_replaces_the_platform_part_and_keeps_the_apps_notes(self):
        code, text = self.run_agents('# Rules\n\nold rules\n\n## This app\n\nrun pytest\n')
        self.assertEqual((code, text), (0, '# Rules\n\nnew platform rules\n\n## This app\n\nrun pytest\n'))

    def test_up_to_date_changes_nothing(self):
        self.assertEqual(self.run_agents(self.TEMPLATE), (0, self.TEMPLATE))

    def test_check_reports_without_writing(self):
        old = '# Rules\n\nold\n\n## This app\n\nx\n'
        self.assertEqual(self.run_agents(old, '--check'), (1, old))
        self.assertEqual(self.run_agents(self.TEMPLATE, '--check'), (0, self.TEMPLATE))

    def test_no_heading_is_refused_untouched(self):
        self.assertEqual(self.run_agents('# Rules\n\nold\n'), (1, '# Rules\n\nold\n'))

    def test_a_repo_without_the_file_gets_the_template(self):
        self.assertEqual(self.run_agents(None), (0, self.TEMPLATE))

    def test_check_and_update_agents_agree_on_what_an_import_is(self):
        # magehand#150's review: a mention in backticks isn't an import, for every caller.
        mention = '@AGENTS.md\nRules: see `@.magehand/workflow.md`.\n'
        self.assertFalse(magehand.imports_workflow(mention))
        self.assertEqual(magehand.claude_with_import(mention), mention + '@.magehand/workflow.md\n')
        self.assertTrue(magehand.imports_workflow('@AGENTS.md\nThe rules: @.magehand/workflow.md\n'))
        import tempfile as tf
        with tf.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / 'CLAUDE.md').write_text(mention)
            self.assertFalse(magehand.claude_imports_workflow(tmp))

    def test_with_the_marker_claude_md_gets_the_import(self):
        # homelab#743: update-agents brings the header and the CLAUDE.md line that loads the rules.
        import contextlib
        import io
        template = f'# Rules\n\nheader\n{magehand.AGENTS_MARKER}\n\n## This app\n\n(describe it)\n'
        for claude, expected in ((None, '@AGENTS.md\n@.magehand/workflow.md\n'),
                                 ('@AGENTS.md\n', '@AGENTS.md\n@.magehand/workflow.md\n'),
                                 ('@AGENTS.md\nmy notes', '@AGENTS.md\nmy notes\n@.magehand/workflow.md\n'),
                                 ('@AGENTS.md\n@.magehand/workflow.md\n', '@AGENTS.md\n@.magehand/workflow.md\n')):
            for check in (False, True):
                with self.subTest(claude=claude, check=check), tempfile.TemporaryDirectory() as tmp:
                    root = pathlib.Path(tmp)
                    (root / 'AGENTS.md').write_text('# Rules\n\nold\n\n## This app\n\nrun pytest\n')
                    if claude is not None:
                        (root / 'CLAUDE.md').write_text(claude)
                    out, code = io.StringIO(), 0
                    with mock.patch.object(magehand, 'github_file', lambda repo, name, required=True: template), \
                            contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                        try:
                            magehand.main(['update-agents', '--code', tmp, '--json'] + (['--check'] if check else []))
                        except SystemExit as exit_:
                            code = exit_.code
                    report = json.loads(out.getvalue())
                    needed = claude != expected
                    self.assertEqual(report['claude']['changed'], needed)
                    self.assertEqual(report['claude']['written'], needed and not check)
                    self.assertEqual(code, 1 if check else 0)  # AGENTS.md is behind in every case
                    got = (root / 'CLAUDE.md').read_text() if (root / 'CLAUDE.md').exists() else None
                    self.assertEqual(got, claude if check else expected)
                    if not check:
                        self.assertEqual((root / 'AGENTS.md').read_text(),
                                         f'# Rules\n\nheader\n{magehand.AGENTS_MARKER}\n\n## This app\n\nrun pytest\n')
        # Without the marker in the template (today's), CLAUDE.md is never touched.
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / 'CLAUDE.md').write_text('@AGENTS.md\n')
            (pathlib.Path(tmp) / 'AGENTS.md').write_text(self.TEMPLATE)
            with mock.patch.object(magehand, 'github_file', lambda repo, name, required=True: self.TEMPLATE), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    magehand.main(['update-agents', '--code', tmp])
            self.assertEqual(caught.exception.code, 0)
            self.assertEqual((pathlib.Path(tmp) / 'CLAUDE.md').read_text(), '@AGENTS.md\n')


class ProjectKind(unittest.TestCase):
    """magehand.yaml: what kind of project a checkout is, declared or inferred from its files (homelab#1422)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = pathlib.Path(tmp.name)

    def write(self, rel, text=''):
        path = self.top / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_declared_inferred_and_unmanaged(self):
        self.assertEqual(magehand.project_kind(self.top), (None, None))  # unmanaged: nothing to go by
        self.write('designer.yaml', 'services: [designer]\n')
        self.assertEqual(magehand.project_kind(self.top), ('designer', 'inferred'))
        self.write('deploy/app.yaml', 'services: {}\n')
        self.assertEqual(magehand.project_kind(self.top), ('app', 'inferred'))  # an app's files win, as before
        self.write('magehand.yaml', '# a comment\nkind: designer  # the files say app\n')
        self.assertEqual(magehand.project_kind(self.top), ('designer', 'declared'))  # declared wins
        self.write('magehand.yaml', 'kind: "app"\n')
        self.assertEqual(magehand.project_kind(self.top), ('app', 'declared'))

    def test_a_bad_file_keeps_an_apps_checks_running(self):
        self.write('ui-check.yaml', 'pages: []\n')
        for text, said in (('kind: [app\n', 'not readable YAML'), ('kind: website\n', '`kind: website` is not a kind'),
                           ('other: 1\n', 'no `kind:`'), ('', 'no `kind:`')):
            self.write('magehand.yaml', text)
            kind, how = magehand.project_kind(self.top)
            self.assertIsNone(kind, text)
            self.assertIn(said, how)
            self.assertTrue(magehand.is_app_checkout(self.top), text)  # the app's rules still run
            [found] = magehand.check_project_file(self.top)
            self.assertEqual((found['level'], found['where'], found['see']),
                             ('error', 'magehand.yaml', magehand.PROJECT_SEE), text)

    def test_a_missing_file_is_a_warning_since_the_migration(self):
        self.write('deploy/app.yaml', 'services: {}\n')   # homelab#1422 step 5 gave every app repo both files
        self.assertEqual([(f['level'], f['where']) for f in magehand.check_project_file(self.top)],
                         [('warning', 'magehand.yaml'), ('warning', '.claude/settings.json')])
        self.write('.claude/settings.json', magehand.APP_SETTINGS_TEXT)
        err = io.StringIO()
        with mock.patch.object(magehand, 'checkout_top', lambda root=None: self.top), contextlib.redirect_stderr(err):
            magehand.note_project_file()
            self.write('magehand.yaml', 'kind: apps\n')
            magehand.note_project_file()  # a typo is said once per command
        self.assertEqual(err.getvalue().count('\n'), 1)
        self.assertIn('magehand.yaml: `kind: apps` is not a kind', err.getvalue())
        self.write('magehand.yaml', magehand.PROJECT_TEXT['app'])
        self.assertEqual((magehand.check_project_file(self.top), magehand.project_kind(self.top)),
                         ([], ('app', 'declared')))
        settings = json.loads(magehand.APP_SETTINGS_TEXT)
        settings['extraKnownMarketplaces']['homelab']['source']['repo'] = 'someone/else'
        self.write('.claude/settings.json', json.dumps(settings))
        self.assertIn('unlike magehand', magehand.check_project_file(self.top)[0]['text'])
        self.assertEqual(magehand.yaml.safe_load(magehand.PROJECT_TEXT['designer']), {'kind': 'designer'})

    def test_a_declared_designer_project_is_not_an_app(self):
        self.write('deploy/app.yaml', 'services: {}\n')
        self.write('magehand.yaml', 'kind: designer\n')
        self.assertFalse(magehand.is_app_checkout(self.top))
        self.assertIn('is a Designer project (magehand.yaml says `kind: designer`)', magehand.not_an_app(self.top))
        (self.top / 'magehand.yaml').unlink()
        (self.top / 'deploy/app.yaml').unlink()
        self.write('designer.yaml')
        self.assertIn('is a Designer project (it has designer.yaml)', magehand.not_an_app(self.top))

    def test_app_commands_refuse_a_designer_project_by_name(self):
        subprocess.run(['git', 'init', '-q', str(self.top)], check=True)
        subprocess.run(['git', '-C', str(self.top), 'remote', 'add', 'origin',
                        f'https://github.com/{magehand.OWNER}/designer-demo.git'], check=True)
        for files in ({'magehand.yaml': 'kind: designer\n'}, {'designer.yaml': 'services: [designer]\n'}):
            for rel in ('magehand.yaml', 'designer.yaml'):
                (self.top / rel).unlink(missing_ok=True)
            for rel, text in files.items():
                self.write(rel, text)
            for argv in (['rules', '--code', str(self.top)], ['check', '--code', str(self.top)]):
                with self.assertRaises(SystemExit) as caught:
                    magehand.main(argv)
                self.assertIn('is a Designer project', str(caught.exception.code), (files, argv))
            with self.assertRaises(SystemExit) as caught:  # status, app and the rest: the app from the checkout
                magehand.current_app(self.top)
            self.assertIn("is a Designer project", str(caught.exception.code), files)
            self.assertIn("pass an app's name", str(caught.exception.code))

    def test_new_never_makes_a_designer_project_an_app(self):
        calls = []

        def gh(*args, **kw):
            calls.append(args[:2])
            return (0, 'kind: designer\n', '') if args[1].endswith('/contents/magehand.yaml') else (0, 'true false', '')
        with mock.patch.object(magehand, 'gh_cli', gh), \
                mock.patch.object(magehand, 'host_entry', lambda app: {'listed': False, 'host': 'lab', 'moving_to': None}), \
                mock.patch.object(magehand, 'wait_for_template', side_effect=AssertionError('went on')):
            with self.assertRaises(SystemExit) as caught:
                magehand.main(['new', 'designer-demo', '--no-clone'])
        self.assertIn('is a Designer project', str(caught.exception.code))
        self.assertIn('nothing was changed', str(caught.exception.code))
        self.assertEqual(calls, [('api', 'repos/davidlarrimore/designer-demo'),  # read only: nothing created
                                 ('api', 'repos/davidlarrimore/designer-demo/contents/magehand.yaml')])

    def test_the_session_hook_leaves_a_designer_project_alone(self):
        self.write('magehand.yaml', 'kind: designer\n')
        self.write('AGENTS.md', '# A Designer project\n')
        hook = magehand.SESSION_HOOK.format(generated='x', magehand='["magehand"]')
        uses = hook[hook.index('def uses_magehand'):hook.index('def uses_magehand') + 600]
        self.assertNotIn('magehand.yaml', uses)  # its AGENTS.md doesn't name magehand: no app skills refresh
        compile(hook, 'session.py', 'exec')  # still valid Python after format()
        self.assertIn('.strip(chr(34) + chr(39))', hook)  # kind: "app" quoted is still an app


class WorkflowRules(unittest.TestCase):
    """`magehand rules`: the guide's workflow page as .magehand/workflow.md in an app checkout, kept out of Git
    (homelab#743)."""
    PAGE = '# How agents work in an app repo\n\n- rule one\n'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = pathlib.Path(tmp.name).resolve() / 'app'
        self.top.mkdir()
        self.git('init', '-q')
        (self.top / 'ui-check.yaml').write_text('pages: []\n')
        (self.top / 'CLAUDE.md').write_text('@AGENTS.md\n@.magehand/workflow.md\n')
        self.git('add', '-A')
        self.git('-c', 'user.name=t', '-c', 'user.email=t@example.com', 'commit', '-qm', 'x')
        self.page = self.PAGE
        patcher = mock.patch.object(magehand, 'github_file', self.fake_github)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_github(self, repo, path, required=True, ref='main'):
        if (repo, path) != (magehand.APPS_REPO, magehand.WORKFLOW_PAGE):
            raise AssertionError(f'read {repo} {path}')
        if isinstance(self.page, BaseException):
            raise self.page
        return self.page

    def git(self, *args, cwd=None):
        return subprocess.run(['git', *args], cwd=cwd or self.top, check=True, capture_output=True,
                              text=True).stdout

    def test_writes_the_page_and_keeps_it_out_of_git(self):
        self.assertEqual(magehand.sync_workflow(self.top), ('written', None))
        self.assertEqual((self.top / magehand.WORKFLOW_FILE).read_text(), self.PAGE)
        self.assertEqual(self.git('status', '--porcelain'), '')  # nothing untracked, nothing to commit
        self.assertEqual(magehand.sync_workflow(self.top), ('current', None))
        self.page = self.PAGE + '- rule two\n'
        self.assertEqual(magehand.sync_workflow(self.top, write=False), ('stale', None))
        self.assertEqual((self.top / magehand.WORKFLOW_FILE).read_text(), self.PAGE)  # --check writes nothing
        self.assertEqual(magehand.sync_workflow(self.top), ('updated', None))
        self.assertEqual((self.top / magehand.WORKFLOW_FILE).read_text(), self.page)
        exclude = (self.top / '.git/info/exclude').read_text()
        self.assertEqual(exclude.count(magehand.WORKFLOW_EXCLUDE), 1)  # added once, never again
        self.assertEqual(sorted(p.name for p in (self.top / '.magehand').iterdir()), ['workflow.md'])  # no draft left

    def test_an_exclude_file_without_a_final_newline_and_an_existing_entry(self):
        path = self.top / '.git/info/exclude'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('*.log')
        magehand.sync_workflow(self.top)
        self.assertEqual(path.read_text(), '*.log\n/.magehand/\n')
        path.write_text('.magehand\n')  # already named, in another spelling: left alone
        (self.top / magehand.WORKFLOW_FILE).unlink()
        magehand.sync_workflow(self.top)
        self.assertEqual(path.read_text(), '.magehand\n')

    def test_a_linked_worktree_gets_the_file_and_the_main_checkout_the_exclude(self):
        wt = self.top.parent / 'wt'
        self.git('worktree', 'add', '-q', '--detach', str(wt))
        self.assertEqual(magehand.sync_workflow(wt), ('written', None))
        self.assertEqual((wt / magehand.WORKFLOW_FILE).read_text(), self.PAGE)
        self.assertFalse((self.top / magehand.WORKFLOW_FILE).exists())
        self.assertIn(magehand.WORKFLOW_EXCLUDE, (self.top / '.git/info/exclude').read_text())
        self.assertEqual(self.git('status', '--porcelain', cwd=wt), '')

    def test_missing_without_write_and_unreadable_page(self):
        self.assertEqual(magehand.sync_workflow(self.top, write=False), ('missing', None))
        self.assertFalse((self.top / '.magehand').exists())
        self.page = None  # not in homelab-apps yet
        state, problem = magehand.sync_workflow(self.top)
        self.assertIsNone(state)
        self.assertIn('has no docs/platform/workflow.md yet', problem)
        self.page = SystemExit('magehand: no GitHub access')
        state, problem = magehand.sync_workflow(self.top)
        self.assertIsNone(state)
        self.assertIn('magehand doctor', problem)
        self.assertFalse((self.top / '.magehand').exists())

    def test_never_writes_through_a_symlink_or_over_a_committed_file(self):
        outside = self.top.parent / 'outside'
        outside.mkdir()
        (self.top / '.magehand').symlink_to(outside)
        state, problem = magehand.sync_workflow(self.top)
        self.assertIsNone(state)
        self.assertIn('not a plain directory', problem)
        self.assertEqual(list(outside.iterdir()), [])
        (self.top / '.magehand').unlink()
        (self.top / '.magehand').mkdir()
        (self.top / magehand.WORKFLOW_FILE).write_text('old\n')
        self.git('add', '-f', magehand.WORKFLOW_FILE)
        state, problem = magehand.sync_workflow(self.top)
        self.assertIsNone(state)
        self.assertIn('git rm --cached', problem)
        self.assertEqual((self.top / magehand.WORKFLOW_FILE).read_text(), 'old\n')

    def test_the_command(self):
        run = lambda *argv: CommandLine.run_main(self, 'rules', '--code', str(self.top), *argv)
        code, out, _ = run('--check', '--json')
        self.assertEqual((code, json.loads(out)['state'], json.loads(out)['next']), (1, 'missing', '`magehand rules`'))
        code, out, _ = run('--json')
        self.assertEqual((code, json.loads(out)), (0, {'path': str(self.top / magehand.WORKFLOW_FILE), 'state': 'written',
                                                       'imported': True, 'problem': None, 'next': None}))
        code, _, err = run()
        self.assertEqual(code, 0)
        self.assertIn('up to date', err)
        self.page = None
        code, out, _ = run('--json')
        self.assertEqual((code, json.loads(out)['state']), (1, None))
        (self.top / 'ui-check.yaml').unlink()  # not an app's checkout
        with self.assertRaises(SystemExit) as caught:
            magehand.main(['rules', '--code', str(self.top)])
        self.assertIn("is not an app's checkout", str(caught.exception.code))

    def test_the_commands_agents_run_refresh_it_quietly_and_never_fail(self):
        with mock.patch.object(magehand, 'checkout_top', lambda root=None: self.top):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                REFRESH_WORKFLOW()
            self.assertIn('.magehand/workflow.md written', buf.getvalue())
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                REFRESH_WORKFLOW()  # current: says nothing
                self.page = SystemExit('offline')
                REFRESH_WORKFLOW()  # unreadable: says nothing, doesn't raise
            self.assertEqual(buf.getvalue(), '')
            (self.top / 'ui-check.yaml').unlink()
            self.page = self.PAGE + 'x\n'
            REFRESH_WORKFLOW()  # not an app checkout: untouched
        self.assertEqual((self.top / magehand.WORKFLOW_FILE).read_text(), self.PAGE)

    def test_undecodable_files_are_rewritten_or_read_never_raised(self):
        # magehand#148's review: a UnicodeDecodeError (a ValueError) escaped `except OSError`.
        (self.top / '.magehand').mkdir()
        (self.top / magehand.WORKFLOW_FILE).write_bytes(b'\xff\xfe broken')
        exclude = self.top / '.git/info/exclude'
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_bytes(b'\xff old\n')
        (self.top / 'CLAUDE.md').write_bytes(b'\xff\n@.magehand/workflow.md\n')
        self.assertEqual(magehand.sync_workflow(self.top), ('updated', None))
        self.assertEqual((self.top / magehand.WORKFLOW_FILE).read_text(), self.PAGE)
        self.assertTrue(exclude.read_bytes().endswith(b'/.magehand/\n'))
        self.assertTrue(magehand.claude_imports_workflow(self.top))
        with mock.patch.object(magehand, 'checkout_top', lambda root=None: self.top), \
                contextlib.redirect_stderr(io.StringIO()):
            (self.top / magehand.WORKFLOW_FILE).write_bytes(b'\xff')
            REFRESH_WORKFLOW()  # the quiet refresh never raises

    def test_the_commands_agents_run_call_the_refresh(self):
        # The suite stubs refresh_workflow (no network), so this guards the wiring itself (magehand#148's review).
        import inspect
        for command in (magehand.cmd_status, magehand.cmd_check, magehand.cmd_verify, magehand.cmd_new):
            self.assertIn('refresh_workflow(', inspect.getsource(command), command.__name__)

    def session(self, rules_json):
        """The session hook's output in this checkout when `magehand rules --json` prints `rules_json` and magehand
        is current."""
        fake = self.top.parent / 'fake-magehand'
        fake.write_text('import json, sys\n'
                        f'print({rules_json!r} if sys.argv[1] == "rules" else json.dumps({{"newer": False}}))\n')
        script = magehand.SESSION_HOOK.format(generated='x', magehand=json.dumps([sys.executable, str(fake)]))
        (self.top / 'AGENTS.md').write_text('Use magehand.\n')
        run = subprocess.run([sys.executable, '-I', '-c', script], capture_output=True, text=True, timeout=30,  # noqa: PLW1510
                             input=json.dumps({'hook_event_name': 'SessionStart', 'cwd': str(self.top)}),
                             env={**os.environ, 'XDG_CACHE_HOME': str(self.top.parent / 'cache')})
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def test_a_session_that_loaded_stale_rules_is_told_to_read_them(self):
        for state, word in (('written', 'missing'), ('updated', 'out of date')):
            out = json.loads(self.session(json.dumps({'state': state, 'imported': True})))['hookSpecificOutput']
            self.assertIn(f'were {word} when this session started', out['additionalContext'])
            self.assertIn('`magehand guide workflow`', out['additionalContext'])
        for quiet in ({'state': 'current', 'imported': True}, {'state': 'written', 'imported': False},
                      {'state': None, 'problem': 'offline', 'imported': True}):
            self.assertEqual(self.session(json.dumps(quiet)), '', quiet)
        self.assertEqual(self.session('not json'), '')

    def test_a_session_in_a_declared_designer_project_gets_no_app_rules(self):
        stale = json.dumps({'state': 'updated', 'imported': True})
        for text, told in (('kind: designer\n', False), ("kind: 'app'  # quoted\n", True)):
            (self.top / magehand.PROJECT_FILE).write_text(text)  # ui-check.yaml is there either way
            self.assertEqual('out of date' in self.session(stale), told, text)


BOT_PATH = f"/collaborators/{magehand.bot_login()}"


class RepoConformance(unittest.TestCase):
    """check warns when AGENTS.md has fallen behind the template; doctor reports a repo's ruleset and bot access."""
    TEMPLATE = '# Rules\n\nnew\n\n## This app\n\n(describe it)\n'

    def repo(self, agents, app_repo=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        if app_repo:
            (root / 'ui-check.yaml').write_text('web_ui: false\n')
        if agents is not None:
            (root / 'AGENTS.md').write_text(agents)
        return root

    def drift(self, root, template=TEMPLATE):
        saved = magehand.github_file
        magehand.github_file = lambda repo, path, required=True: template
        try:
            return magehand.check_agents_drift(root)
        finally:
            magehand.github_file = saved

    def test_up_to_date_is_quiet_whatever_the_apps_notes_say(self):
        self.assertEqual(self.drift(self.repo('# Rules\n\nnew\n\n## This app\n\nrun pytest\n')), [])

    def test_out_of_date_warns_and_names_the_fix(self):
        found = self.drift(self.repo('# Rules\n\nold\n\n## This app\n\nx\n'))
        self.assertEqual([f['level'] for f in found], ['warning'])
        self.assertIn('magehand update-agents', found[0]['text'])

    def test_no_heading_warns(self):
        self.assertIn('no "## This app"', self.drift(self.repo('# Rules\n\nold\n'))[0]['text'])

    def test_a_header_with_the_marker_is_current_whatever_its_words_and_needs_the_import(self):
        # homelab#743: the rules are .magehand/workflow.md; AGENTS.md keeps a header, checked by its marker.
        marked = f'# Rules\n\nany words\n{magehand.AGENTS_MARKER}\n\n## This app\n\nx\n'
        root = self.repo(marked)
        (root / 'CLAUDE.md').write_text('@AGENTS.md\n@.magehand/workflow.md\n')
        self.assertEqual(self.drift(root), [])
        self.assertIsNone(magehand.agents_behind(marked, 'the template says something else\n'))
        (root / 'CLAUDE.md').write_text('@AGENTS.md\n')
        found = self.drift(root)
        self.assertEqual([(f['level'], f['where']) for f in found], [('warning', 'CLAUDE.md')])
        self.assertIn('magehand update-agents', found[0]['text'])
        (root / 'CLAUDE.md').unlink()
        self.assertEqual([f['where'] for f in self.drift(root)], ['CLAUDE.md'])
        # The marker below "## This app" (the app's own notes) doesn't count.
        below = f'# Rules\n\nold\n\n## This app\n\n{magehand.AGENTS_MARKER}\n'
        self.assertEqual([f['where'] for f in self.drift(self.repo(below))], ['AGENTS.md'])
        # The old full text, once the template has the marker: behind, so the last agents-sync wave fixes it.
        template = f'# Rules\n\nheader\n{magehand.AGENTS_MARKER}\n\n## This app\n\n(describe it)\n'
        found = self.drift(self.repo('# Rules\n\nthe old rules\n\n## This app\n\nx\n'), template=template)
        self.assertEqual([f['where'] for f in found], ['AGENTS.md'])

    def test_skipped_outside_an_app_repo_without_the_file_or_without_the_template(self):
        self.assertEqual(self.drift(self.repo('old', app_repo=False)), [])
        self.assertEqual(self.drift(self.repo(None)), [])
        saved = magehand.github_file
        magehand.github_file = lambda *a, **k: None  # offline, or no access to the template
        try:
            self.assertEqual(magehand.check_agents_drift(self.repo('old')), [])
        finally:
            magehand.github_file = saved

    def test_current_repo_from_a_subdirectory(self):
        root = self.repo(None)
        sub = root / 'src' / 'pkg'
        sub.mkdir(parents=True)
        subprocess = magehand.subprocess
        subprocess.run(['git', 'init', '-q', str(root)], check=True)
        subprocess.run(['git', '-C', str(root), 'remote', 'add', 'origin', 'git@github.com:davidlarrimore/elvis.git'], check=True)
        self.assertEqual(magehand.current_repo(root), 'davidlarrimore/elvis')
        self.assertEqual(magehand.current_repo(sub), 'davidlarrimore/elvis')  # not only from the repo root
        self.assertIsNone(magehand.current_repo(tempfile.gettempdir()))

    def with_gh(self, answers):
        """Run repo_state with gh answering from `answers` {path suffix: (code, out, err)}, over a private repo
        on which the bot, once a collaborator, can write."""
        saved = magehand.gh_cli
        answers = dict({'': lambda args: (0, 'main\n' if '.default_branch' in args else 'true\n', ''),
                        BOT_PATH + '/permission': (0, 'write write\n', ''), '/invitations': (0, '[]', '')}, **answers)

        def gh(*args, **kw):
            for suffix, answer in answers.items():
                if args[1].split('?')[0] == 'repos/o/r' + suffix:
                    return answer(args) if callable(answer) else answer
            raise AssertionError(args)
        magehand.gh_cli = gh
        self.addCleanup(setattr, magehand, 'gh_cli', saved)
        return magehand.repo_state('o/r')

    GOOD = dict(magehand.RULESET, id=7)
    LISTED = (0, json.dumps([{'id': 7, 'name': 'main: owner approves'}]), '')
    APPLIED = (0, json.dumps([{'type': 'pull_request', 'ruleset_id': 7}]), '')  # rules GitHub applies to main

    def answers(self, detail=None, applied=APPLIED, bot=(0, '', '')):
        return {'/rulesets': self.LISTED, '/rulesets/7': (0, json.dumps(detail or self.GOOD), ''),
                '/rules/branches/main': applied, BOT_PATH: bot}

    def test_repo_state(self):
        ok = self.with_gh(self.answers())
        self.assertEqual((ok['ruleset'], ok['bot'], ok['private']), ('ok', 'write', True))
        gone = (1, '', 'gh: Not Found (HTTP 404)')
        none = self.with_gh({'/rulesets': (0, '[]', ''), '/rules/branches/main': (0, '[]', ''), BOT_PATH: gone,
                             '': lambda args: (0, 'main\n' if '.default_branch' in args else 'false\n', '')})
        self.assertEqual((none['ruleset'], none['checks'], none['bot'], none['private']),
                         ('missing', 'missing', 'missing', False))

    def test_merges_wait_for_the_required_checks(self):
        def required(*contexts, ruleset_id=8):
            return {'type': 'required_status_checks', 'ruleset_id': ruleset_id,
                    'parameters': {'required_status_checks': [{'context': c} for c in contexts]}}
        both = [{'type': 'pull_request', 'ruleset_id': 7},
                required(*magehand.REQUIRED_CHECKS)]
        theirs = (0, json.dumps(dict(magehand.CHECKS_RULESET, id=8)), '')
        state = self.with_gh(dict(self.answers(applied=(0, json.dumps(both), '')), **{'/rulesets/8': theirs}))
        self.assertEqual((state['checks'], state['checks_detail']), ('ok', ''))
        # Any ruleset's rule counts, split over two rulesets too.
        split = [required('platform / security / scan', ruleset_id=8),
                 required('platform / image / result', 'platform / checks / pre-commit', ruleset_id=9)]
        state = self.with_gh(dict(self.answers(applied=(0, json.dumps(split), '')),
                                  **{'/rulesets/8': theirs, '/rulesets/9': theirs}))
        self.assertEqual(state['checks'], 'ok')
        # One of the two: weak, saying which.
        state = self.with_gh(dict(self.answers(applied=(0, json.dumps([required('platform / security / scan')]), '')),
                                  **{'/rulesets/8': theirs}))
        self.assertEqual(state['checks'], 'weak')
        self.assertIn('platform / image / result, platform / checks / pre-commit not required on main', state['checks_detail'])
        # A bypass list lets the owner merge red: weak.
        bypass = (0, json.dumps(dict(magehand.CHECKS_RULESET, id=8, bypass_actors=[{'actor_id': 5}])), '')
        state = self.with_gh(dict(self.answers(applied=(0, json.dumps(both), '')), **{'/rulesets/8': bypass}))
        self.assertEqual(state['checks'], 'weak')
        self.assertIn('bypass', state['checks_detail'])
        # A caller who can't edit the ruleset gets no bypass_actors at all: unknown, not ok (an empty list is ok).
        hidden = dict(magehand.CHECKS_RULESET, id=8)
        del hidden['bypass_actors']
        state = self.with_gh(dict(self.answers(applied=(0, json.dumps(both), '')),
                                  **{'/rulesets/8': (0, json.dumps(hidden), '')}))
        self.assertIsNone(state['checks'])
        self.assertIn('needs admin', state['checks_detail'])
        # Another check required, not ours: missing. Unreadable rules: unknown.
        state = self.with_gh(self.answers(applied=(0, json.dumps([required('build')]), '')))
        self.assertEqual(state['checks'], 'missing')
        self.assertIsNone(self.with_gh(self.answers(applied=(1, '', 'HTTP 502')))['checks'])

    def test_an_archived_repo_is_not_checked(self):
        state = self.with_gh({'': (0, 'true\ntrue\n', '')})  # any other call would raise
        self.assertEqual((state['archived'], state['bot'], state['ruleset']), (True, None, None))

    def test_the_bot_needs_write_and_a_pending_invitation_is_not_missing(self):
        # issue #44: a repo without the bot made `gh pr edit --add-reviewer` add nobody, and nothing said so.
        gone = (1, '', 'gh: Not Found (HTTP 404)')
        self.assertEqual(self.with_gh(self.answers(bot=gone))['bot'], 'missing')
        for answer, state in (('read read', 'read'), ('read triage', 'read'), ('write maintain', 'write'),
                              ('admin admin', 'write')):
            got = self.with_gh(dict(self.answers(), **{BOT_PATH + '/permission': (0, answer + '\n', '')}))['bot']
            self.assertEqual(got, state, answer)
        invited = (0, json.dumps([{'invitee': {'login': 'someone-else'}}, {'invitee': {'login': magehand.bot_login()},
                                                                           'permissions': 'write'}]), '')
        self.assertEqual(self.with_gh(dict(self.answers(bot=gone), **{'/invitations': invited}))['bot'], 'invited')
        # Invitations only an admin can list: unknown, not missing.
        refused = (1, '', 'gh: Must have admin rights to Repository. (HTTP 403)')
        self.assertIsNone(self.with_gh(dict(self.answers(bot=gone), **{'/invitations': refused}))['bot'])

    def test_a_ruleset_that_would_not_pause_a_merge_is_weak(self):
        for weak in (dict(self.GOOD, enforcement='disabled'), dict(self.GOOD, enforcement='evaluate'),
                     dict(self.GOOD, conditions={'ref_name': {'include': ['refs/heads/dev']}}),
                     dict(self.GOOD, rules=[]),
                     dict(self.GOOD, rules=[{'type': 'pull_request', 'parameters': {'required_approving_review_count': 0}}])):
            on_dev = weak['conditions']['ref_name']['include'] == ['refs/heads/dev']
            state = self.with_gh(self.answers(detail=weak, applied=(0, '[]', '') if on_dev else self.APPLIED))
            self.assertEqual(state['ruleset'], 'weak', weak)
            self.assertTrue(state['ruleset_detail'])

    def test_what_github_applies_to_the_default_branch_decides_coverage(self):
        # ~ALL but excluding main: GitHub applies nothing to main, whatever the patterns look like.
        excluded = dict(self.GOOD, conditions={'ref_name': {'include': ['~ALL'], 'exclude': ['refs/heads/main']}})
        state = self.with_gh(self.answers(detail=excluded, applied=(0, '[]', '')))
        self.assertEqual(state['ruleset'], 'weak')
        self.assertIn('default branch (main)', state['ruleset_detail'])
        # An explicit refs/heads/main include is as good as ~DEFAULT_BRANCH.
        explicit = dict(self.GOOD, conditions={'ref_name': {'include': ['refs/heads/main'], 'exclude': []}})
        self.assertEqual(self.with_gh(self.answers(detail=explicit))['ruleset'], 'ok')
        # A rule from some other ruleset does not count.
        other = (0, json.dumps([{'type': 'pull_request', 'ruleset_id': 99}]), '')
        self.assertEqual(self.with_gh(self.answers(applied=other))['ruleset'], 'weak')
        # Our rule on a later page of GitHub's answer still counts; a page that fails is unknown, not weak.
        others = [{'type': 'pull_request', 'ruleset_id': 99}] * 100

        def pages(last):
            def answer(args):
                return (0, json.dumps(others), '') if args[1].endswith('page=1') else last
            return answer
        self.assertEqual(self.with_gh(self.answers(applied=pages(self.APPLIED)))['ruleset'], 'ok')
        self.assertIsNone(self.with_gh(self.answers(applied=pages((1, '', 'HTTP 502'))))['ruleset'])
        # Unreadable effective rules are unknown, not weak.
        self.assertIsNone(self.with_gh(self.answers(applied=(1, '', 'HTTP 500')))['ruleset'])

    def test_failures_are_unknown_not_missing(self):
        for code, err in ((1, 'HTTP 403: Resource not accessible'), (1, 'HTTP 500'), (1, 'dial tcp: connection refused'),
                          (1, 'HTTP 403: API rate limit exceeded')):
            state = self.with_gh({'/rulesets': (code, '', err), BOT_PATH: (code, '', err), '': (code, '', err)})
            self.assertEqual((state['ruleset'], state['bot'], state['private']), (None, None, None), err)

    def test_security_alerts_off_only_for_an_admin(self):
        """GitHub answers 404 for alerts that are off and for an account that may not read the setting: only an
        admin's 404 is 'off'; anyone else's is unknown, never a false alarm."""
        off = (1, '', 'gh: Not Found (HTTP 404)')

        def repo(is_admin):  # repos/o/r: private, not archived, and whether this account is an admin
            def answer(args):
                return 0, 'main\n' if '.default_branch' in args else f'true\nfalse\n{is_admin}\n', ''
            return answer
        state = self.with_gh(dict(self.answers(), **{'': repo('true'), '/vulnerability-alerts': off}))
        self.assertEqual(state['alerts'], 'off')
        state = self.with_gh(dict(self.answers(), **{'': repo('true'), '/vulnerability-alerts': (0, '', '')}))
        self.assertEqual(state['alerts'], 'on')
        state = self.with_gh(dict(self.answers(), **{'': repo('false'), '/vulnerability-alerts': off}))
        self.assertIsNone(state['alerts'])
        unavailable = (1, '', 'gh: Service Unavailable (HTTP 503)')
        state = self.with_gh(dict(self.answers(), **{'': repo('true'), '/vulnerability-alerts': unavailable}))
        self.assertIsNone(state['alerts'])  # a failed read is not "off"

    def test_unreadable_alerts_keep_the_repo_stage_from_reading_set_up(self):
        state = {'bot': 'write', 'ruleset': 'ok', 'ruleset_detail': '', 'checks': 'ok', 'checks_detail': '',
                 'private': True, 'archived': False, 'alerts': None}
        with mock.patch.object(magehand, 'repo_state', lambda repo: state), \
                mock.patch.object(magehand, 'registration_lookup', lambda name: (None, 'x')), \
                mock.patch.object(magehand, 'github_listing', lambda repo, path: ([], None)):
            stage = REAL_LIFECYCLE('o/r', 'r')[0]  # the module stubs lifecycle_stages for status tests
        self.assertEqual(stage['state'], 'unknown')
        self.assertIn('security alerts', stage['text'])
        state['alerts'] = 'off'
        with mock.patch.object(magehand, 'repo_state', lambda repo: state), \
                mock.patch.object(magehand, 'registration_lookup', lambda name: (None, 'x')), \
                mock.patch.object(magehand, 'github_listing', lambda repo, path: ([], None)):
            stage = REAL_LIFECYCLE('o/r', 'r')[0]  # the module stubs lifecycle_stages for status tests
        self.assertEqual(stage['state'], 'failed')
        self.assertIn('security alerts are off', stage['text'])

    def test_repo_state_without_gh_is_unknown_not_a_crash(self):
        saved = magehand.gh_cli

        def no_gh(*args, **kw):
            sys.exit('magehand: needs the GitHub CLI')
        magehand.gh_cli = no_gh
        try:
            self.assertEqual(magehand.repo_state('o/r')['bot'], None)
            magehand.gh_cli = lambda *a, **k: (_ for _ in ()).throw(magehand.subprocess.TimeoutExpired('gh', 60))
            self.assertEqual(magehand.repo_state('o/r')['ruleset'], None)
        finally:
            magehand.gh_cli = saved

    def test_doctor_json_survives_a_missing_gh_without_touching_the_machine(self):
        # No OpenBao request, token lookup or container runtime: all mocked.
        import contextlib
        import io
        names = ('gh_cli', 'current_repo', 'github_token', 'github_file', 'saved_token', 'configured_runtime',
                 'choose_runtime')
        saved = {n: getattr(magehand, n) for n in names}
        saved_urlopen = magehand.urllib.request.urlopen
        calls = []

        def no_network(*a, **k):
            calls.append(a)
            raise OSError('no network in tests')
        magehand.current_repo = lambda *a: 'davidlarrimore/elvis'
        magehand.github_token = lambda: 't'
        magehand.github_file = lambda *a, **k: 'x'
        magehand.saved_token = lambda: None
        magehand.configured_runtime = lambda: 'none'
        magehand.choose_runtime = lambda configured, found: None
        magehand.gh_cli = lambda *a, **k: sys.exit('magehand: needs the GitHub CLI')
        magehand.urllib.request.urlopen = no_network
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                magehand.cmd_doctor(magehand.build_parser().parse_args(['doctor', '--json']))
        finally:
            for n, f in saved.items():
                setattr(magehand, n, f)
            magehand.urllib.request.urlopen = saved_urlopen
        report = json.loads(out.getvalue())
        self.assertEqual([c['ok'] for c in report['checks'] if 'elvis' in c['check']], [None] * 5)  # bot, 2 rulesets, private, alerts
        self.assertEqual(len(calls), 1)  # only the (mocked, failing) OpenBao health probe was attempted


REAL_LIFECYCLE = magehand.lifecycle_stages
REAL_STALE_AGENTS = magehand.stale_agents


def setUpModule():
    """No test renders deploy/ with this machine's kubectl (the tests run the same everywhere); the render rules'
    tests give check_rendered its documents."""
    patch = mock.patch.object(magehand, 'render_overlay', lambda local, overlay: (None, 'kubectl is not installed'))
    patch.start()
    unittest.addModuleCleanup(patch.stop)
    # status's lifecycle reads GitHub: its own tests call REAL_LIFECYCLE with GitHub mocked.
    patch = mock.patch.object(magehand, 'lifecycle_stages', lambda repo, name: [])
    patch.start()
    unittest.addModuleCleanup(patch.stop)
    # doctor reads every app repo's AGENTS.md from GitHub: its own tests call REAL_STALE_AGENTS with gh mocked.
    patch = mock.patch.object(magehand, 'stale_agents', lambda: (None, 'not read in tests'))
    patch.start()
    unittest.addModuleCleanup(patch.stop)
    # A coding agent running the tests (Claude Code, Codex) sets these: the tests run as in a plain shell.
    agents = {k: os.environ.pop(k) for k in magehand.AGENT_VARS if k in os.environ}
    unittest.addModuleCleanup(lambda: os.environ.update(agents))
    ci = os.environ.pop('CI', None)  # GitHub Actions sets it, and check treats a skip as an error there
    unittest.addModuleCleanup(lambda: ci is not None and os.environ.update(CI=ci))
    # No test writes this machine's Claude Code or Codex config (setup's skill and approvals): both point at a
    # temporary directory, where Codex is not installed unless a test makes its directory.
    config = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(config.cleanup)
    saved = {k: os.environ.get(k) for k in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME')}
    os.environ.update(CLAUDE_CONFIG_DIR=os.path.join(config.name, 'claude'), CODEX_HOME=os.path.join(config.name, 'codex'))
    unittest.addModuleCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                       for k, v in saved.items()])


class PrReady(unittest.TestCase):
    """`pr ready`: only on green checks, and the review request is confirmed, never assumed."""

    def setUp(self):  # these run the gh path: the machine running the tests may have no gh
        which = shutil.which
        patch = mock.patch.object(magehand.shutil, 'which',
                                  lambda name, *a, **k: '/usr/bin/gh' if name == 'gh' else which(name, *a, **k))
        patch.start()
        self.addCleanup(patch.stop)
        verified = mock.patch.object(magehand, 'verified_commits', lambda top: Everything())
        verified.start()
        self.addCleanup(verified.stop)

    GREEN = [{'name': 'tests', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'}]

    def run_pr(self, checks=GREEN, draft=True, author='davidlarrimore', requested_before=False, sticks=True,
               access='write', pushed=False, owner='davidlarrimore', json_out=False, refused=None, extra=(),
               comment_fails=False, body='Closes #5'):
        state = {'requested': requested_before, 'reads': 0}
        writes = []

        def pr():
            state['reads'] += 1
            head = 'b' * 40 if pushed and state['reads'] > 1 else 'a' * 40
            return {'number': 12, 'url': f'https://github.com/{owner}/demo/pull/12', 'state': 'OPEN',
                    'isDraft': draft, 'headRefOid': head, 'author': {'login': author}, 'statusCheckRollup': checks,
                    'body': body, 'reviewRequests': [{'login': magehand.bot_login()}] if state['requested'] else []}

        def gh(*args, **kw):
            writes.append(args)
            if comment_fails and args[:2] == ('pr', 'comment'):
                return 1, '', 'HTTP 403'
            if args[:3] == ('api', '-X', 'POST'):
                if refused:
                    return 1, '', refused
                if sticks:
                    state['requested'] = True
            return 0, '', ''
        with mock.patch.object(magehand, 'gh_query', lambda *a: (pr(), None)), \
                mock.patch.object(magehand, 'gh_cli', gh), \
                mock.patch.object(magehand, 'bot_access', lambda repo: (access, 'HTTP 403' if access is None else '')):
            code, out, _ = CommandLine.run_main(self, 'pr', 'ready', '12', *(['--json'] if json_out else []), *extra)
        return code, out, writes

    def test_refuses_until_checks_are_green(self):
        for checks, why in (([{'name': 'tests', 'status': 'IN_PROGRESS'}], 'still running: tests'),
                            ([{'name': 'tests', 'status': 'COMPLETED', 'conclusion': 'FAILURE'}], 'not green: tests (failure)'),
                            ([{'name': 'deploy', 'status': 'COMPLETED', 'conclusion': 'ACTION_REQUIRED'}],
                             'not green: deploy (action_required)'),
                            ([{'name': 'tests', 'status': 'COMPLETED', 'conclusion': 'STALE'}], 'not green: tests (stale)'),
                            ([{'name': 'tests', 'status': 'COMPLETED'}], 'not green: tests (no conclusion)'),
                            ([{'context': 'policy', 'state': 'ERROR'}], 'not green: policy (error)'),
                            ([{'context': 'policy', 'state': 'PENDING'}], 'still running: policy'),
                            ([], 'no checks have reported yet')):
            code, out, writes = self.run_pr(checks=checks)
            self.assertEqual((code, writes), (1, []), why)
            self.assertIn(why, out)
            self.assertTrue(out.splitlines()[-1].startswith('next: '), why)

    def test_a_pr_that_names_no_issue_is_readied_and_told_how_to(self):
        # homelab#1613: the pull requests of one issue report in one Slack thread.
        url = 'https://github.com/davidlarrimore/homelab/issues/5'
        for body in ('See #5.', 'Part of the plan', 'Part of someone/homelab#5', '', None):
            with self.subTest(body=body):
                code, out, writes = self.run_pr(body=body)
                self.assertEqual((code, writes[-1][:2]), (0, ('pr', 'ready')))
                self.assertIn('note: its description names no issue', out)
                self.assertIn('add `Part of #N` now', out)
                self.assertTrue(out.splitlines()[-1].startswith('next: '))
        for body in ('Closes #5', 'part of: #5', 'Part of homelab#5', 'Part of davidlarrimore/homelab#5',
                     f'Part of [#5]({url})', f'Fixes {url}'):
            with self.subTest(body=body):
                self.assertNotIn('note:', self.run_pr(body=body)[1])
        self.assertIn('names no issue', json.loads(self.run_pr(body='', json_out=True)[1])['note'])
        self.assertNotIn('note', json.loads(self.run_pr(json_out=True)[1]))
        self.assertNotIn('note:', self.run_pr(body='', owner='someone')[1])   # not one of the lab's
        self.assertNotIn('note:', self.run_pr(body='', draft=False)[1])       # ready already: said then

    def test_cancelled_checks_are_re_run_not_fixed(self):
        # As `pr watch` says (#161): a cancelled run failed nothing; `gh run rerun` repairs it with no push, and
        # marking ready again would not (homelab#1390: only the on-ready workflows run then).
        cancelled = [{'name': 'tests', 'status': 'COMPLETED', 'conclusion': 'CANCELLED'}]
        code, out, writes = self.run_pr(checks=cancelled)
        self.assertEqual((code, writes), (1, []))
        self.assertIn('not readied: its checks were cancelled: tests (cancelled)', out)
        self.assertIn('`gh run rerun RUN_ID --failed`), no push needed, then `magehand pr ready 12` again',
                      out.splitlines()[-1])
        self.assertNotIn('fix them and push', out)
        # A real failure beside a cancelled run is a failure.
        mixed = cancelled + [{'name': 'lint', 'status': 'COMPLETED', 'conclusion': 'FAILURE'}]
        code, out, _ = self.run_pr(checks=mixed)
        self.assertEqual(code, 1)
        self.assertIn('not green: tests (cancelled), lint (failure)', out)
        self.assertIn('fix them and push', out.splitlines()[-1])

    def test_neutral_and_skipped_checks_are_green(self):
        checks = self.GREEN + [{'name': 'docs', 'status': 'COMPLETED', 'conclusion': 'SKIPPED'},
                               {'name': 'lint', 'status': 'COMPLETED', 'conclusion': 'NEUTRAL'},
                               {'context': 'policy', 'state': 'SUCCESS'}]
        self.assertEqual(self.run_pr(checks=checks)[0], 0)

    def test_requests_confirms_then_readies(self):
        # the request first, on the draft: a request that didn't stick never leaves a ready PR without its reviewer
        code, out, writes = self.run_pr()
        self.assertEqual(code, 0)
        self.assertEqual([w[:2] for w in writes], [('api', '-X'), ('pr', 'ready')])
        self.assertEqual(writes[0][3:], ('repos/davidlarrimore/demo/pulls/12/requested_reviewers',
                                         '-f', f'reviewers[]={magehand.bot_login()}'))
        self.assertIn(f'requested {magehand.bot_login()} (confirmed)', out)
        self.assertIn('`magehand pr watch 12`', out.splitlines()[-1])

    def test_a_request_that_did_not_stick_says_why_and_leaves_the_draft(self):
        for access, why, step in (('missing', 'is not a collaborator', 'magehand new demo'),
                                  ('read', 'can only read', 'magehand new demo'),
                                  ('invited', 'has not accepted', 'wait about 5 minutes'),
                                  ('write', 'though the bot can write', 'request it on the PR page'),
                                  (None, "could not check davidlarrimore-bot's access", '`magehand doctor`')):
            code, out, writes = self.run_pr(sticks=False, access=access)
            self.assertEqual(code, 1, access)
            self.assertEqual([w[:2] for w in writes], [('api', '-X')], access)  # not marked ready
            self.assertIn('NOT recorded', out)
            self.assertIn(why, out)
            self.assertIn(step, out.splitlines()[-1])
        # another owner's repo: magehand new can't repair it
        _, out, _ = self.run_pr(sticks=False, access='missing', owner='someone')
        self.assertIn(f'ask someone to add {magehand.bot_login()} with write', out)
        report = json.loads(self.run_pr(sticks=False, access='missing', json_out=True)[1])
        self.assertEqual((report['ok'], report['requested'], report['changed']), (False, False, []))

    def test_a_refused_request_is_diagnosed_like_a_silent_one(self):
        # REST refuses a bot that isn't a collaborator (HTTP 422): the read-back says why, as for a silent failure
        code, out, writes = self.run_pr(refused='gh: Reviews may only be requested from collaborators (HTTP 422)',
                                        access='missing')
        self.assertEqual((code, [w[:2] for w in writes]), (1, [('api', '-X')]))
        self.assertIn('is not a collaborator', out)
        # a GitHub hiccup with a bot that can write: try again, never "request it on the PR page"
        code, out, _ = self.run_pr(refused='gh: Something went wrong (HTTP 502)')
        self.assertEqual(code, 1)
        self.assertIn('GitHub refused it, though the bot can write (gh: Something went wrong (HTTP 502))', out)
        self.assertIn('wait a minute, then `magehand pr ready 12` again', out.splitlines()[-1])

    def test_a_push_after_the_checks_were_read_is_refused(self):
        code, out, writes = self.run_pr(pushed=True)
        self.assertEqual(code, 1)
        self.assertIn('a new commit arrived', out)
        self.assertNotIn(('pr', 'ready'), [w[:2] for w in writes])

    def test_nothing_to_do_and_the_bots_own_prs(self):
        code, out, writes = self.run_pr(draft=False, requested_before=True)
        self.assertEqual((code, writes), (0, []))
        self.assertIn('already ready', out)
        code, out, writes = self.run_pr(author=magehand.bot_login())
        self.assertEqual([w[:2] for w in writes], [('pr', 'ready')])  # never requests the author's own review
        self.assertIn('the owner reviews', out.splitlines()[-1])
        code, out, writes = self.run_pr(author=magehand.bot_login(), draft=False)
        self.assertEqual((code, writes), (0, []))
        self.assertIn('no review is requested', out)


class SpecCommand(unittest.TestCase):
    """`spec check|verify`: one command comment, then the homelab bot's answer to exactly that comment."""
    URL = 'https://github.com/davidlarrimore/demo/issues/12'

    def run_spec(self, mode, reads, post=(0, '9001\n', ''), json_=False, timeout=None, body='', graph=None,
                 graph_err=None, answered=(True, None)):
        """cmd_spec with gh faked: `reads` are the successive comment reads ((list, None) or (None, error)); `body`
        is the PR's description and `graph` the repository of `spec verify`'s GraphQL read (default: a PR with no
        comments); `answered` is spec_answered's answer. Returns (exit code, stdout, the gh calls)."""
        calls, left, clock = [], list(reads), [0.0]
        self.timeouts, self.clock, self.err = [], clock, io.StringIO()

        def query(*args):
            calls.append(args)
            if args[:2] == ('api', 'graphql'):
                if graph_err:
                    return None, graph_err
                return {'data': {'repository': graph if graph is not None else {'pr': {'comments': {'nodes': []}}}}}, None
            return {'number': 12, 'url': self.URL, 'state': 'OPEN', 'body': body}, None

        def cli(*args, stdin=None, timeout=60):
            calls.append(args)
            self.timeouts.append((clock[0], timeout))
            if '-f' in args:
                if isinstance(post, Exception):
                    raise post
                return post
            found, err = left.pop(0) if left else ([], None)
            if isinstance(found, Exception):
                clock[0] += timeout
                raise found
            return (0, json.dumps(found), '') if err is None else (1, '', err)

        def sleep(seconds):
            clock[0] += seconds
        a = argparse.Namespace(spec_action=mode, number=12, timeout=timeout, json=json_)
        self.asked_where = []

        def where(repo, mode_):
            self.asked_where.append((repo, mode_))
            return answered
        with mock.patch.object(magehand, 'gh_query', query), mock.patch.object(magehand, 'gh_cli', cli), \
                mock.patch.object(magehand, 'spec_answered', where), mock.patch.object(magehand.time, 'sleep', sleep), \
                mock.patch.object(magehand.time, 'monotonic', lambda: clock[0]), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(self.err):
            with self.assertRaises(SystemExit) as end:
                magehand.cmd_spec(a)
        return end.exception.code, out.getvalue(), calls

    def answer(self, asked=9001, verdict='ready', mode='check', who=BOT):
        head = f'**Spec {mode}: `{verdict}`** · summary' if verdict else f'**Spec {mode}: could not judge it.** no worker'
        return {'user': {'login': who}, 'body': f'{magehand.SPEC_REPLY_MARK}{asked} -->\n{head}\n\n| R1 | `ok` |',
                'html_url': self.URL + '#c'}

    def test_an_unreadable_bot_name_posts_nothing(self):
        with mock.patch.object(magehand, 'BOT_NAME', []), \
                mock.patch.object(magehand, 'gh_probe', return_value=(1, '', 'HTTP 502')):
            code, _, calls = self.run_spec('check', [])
        self.assertIn("the name of the homelab bot (HTTP 502)", str(code))
        self.assertFalse([c for c in calls if '-f' in c])

    def test_check_posts_one_command_and_prints_the_answer_to_it(self):
        code, out, calls = self.run_spec('check', [([], None), ([self.answer(asked=1), self.answer(who='someone'),
                                                                self.answer()], None)])
        self.assertEqual(code, 0)
        posts = [c for c in calls if c[0] == 'api' and '-f' in c]
        self.assertEqual(posts, [('api', 'repos/davidlarrimore/demo/issues/12/comments', '-f', 'body=/spec check', '--jq', '.id')])
        self.assertIn('**Spec check: `ready`**', out)
        self.assertNotIn(magehand.SPEC_REPLY_MARK, out)
        self.assertIn('next: label #12 `autopilot`', out)
        self.assertEqual(calls[0][:3], ('issue', 'view', '12'))

    def test_exit_and_next_follow_the_verdict(self):
        for mode, verdict, code_, step in (
                ('verify', 'met', 0, '`magehand pr watch 12`'), ('verify', 'not_met', 1, '`magehand pr ready 12` (the homelab bot verifies the new head)'),
                ('check', 'fix_spec', 1, '`magehand spec check 12` again'), ('check', None, 1, 'could not judge')):
            with self.subTest(mode=mode, verdict=verdict):
                code, out, calls = self.run_spec(mode, [([self.answer(verdict=verdict, mode=mode)], None)], json_=True)
                got = json.loads(out)
                self.assertEqual((code, got['verdict'], got['mode']), (code_, verdict, mode))
                self.assertIn(step, got['next'])
                self.assertEqual(calls[0][0], 'issue' if mode == 'check' else 'pr')

    def test_a_failed_read_is_retried_and_no_answer_ends_without_asking_again(self):
        code, out, calls = self.run_spec('check', [(None, 'HTTP 502'), ([self.answer()], None)])
        self.assertEqual(code, 0)
        code, out, calls = self.run_spec('check', [], timeout=1)
        self.assertEqual(code, 1)
        self.assertIn('no answer yet after 1 minutes', out)
        self.assertIn('asking again starts another run', out)
        self.assertEqual(len([c for c in calls if '-f' in c]), 1)

    def test_the_timeout_bounds_the_whole_wait_and_a_stalled_post_is_said(self):
        # magehand#130's review: a sleep and a slow read could start with no time left.
        stall = subprocess.TimeoutExpired('gh', 30)
        code, out, calls = self.run_spec('check', [(stall, None)] * 10, timeout=1)
        self.assertEqual(code, 1)
        self.assertLessEqual(self.clock[0], 60)  # never past the minute asked for
        self.assertTrue(all(at + t <= 60 for at, t in self.timeouts[1:]), self.timeouts)
        code, _, _ = self.run_spec('check', [], post=stall)
        self.assertIn('may or may not be there', str(code))

    def test_a_command_that_could_not_be_posted_stops(self):
        code, _, calls = self.run_spec('check', [], post=(1, '', 'HTTP 403'))
        self.assertIn('could not post `/spec check`', str(code))  # die(): nothing is waited for
        self.assertEqual([c for c in calls if c[0] == 'api' and '-f' not in c], [])

    @staticmethod
    def ago(minutes):
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 60 * minutes))

    def comment(self, body, at, who=BOT, id_=None):
        return {'databaseId': id_, 'author': {'login': who}, 'body': body, 'createdAt': at}

    def issue(self, edited, *checks):
        """An issue last edited at `edited`, with the homelab bot's check answers (verdict, at)."""
        return {'lastEditedAt': edited, 'comments': {'nodes': [
            self.comment(f'{magehand.SPEC_REPLY_MARK}1 -->\n**Spec check: `{v}`** · summary', at) for v, at in checks]}}

    def test_a_spec_edited_after_its_ready_check_is_not_verified(self):
        # davidlarrimore-dot-com#74 and #76: the spec was edited after its check, and verify judged the old text twice.
        graph = {'pr': {'comments': {'nodes': []}},
                 'i5': self.issue('2026-12-01T12:00:00Z', ('ready', '2026-12-01T11:00:00Z')),
                 'i6': self.issue('2026-12-01T10:00:00Z', ('ready', '2026-12-01T11:00:00Z'))}
        code, out, calls = self.run_spec('verify', [], body='Closes #5\nfixes #6\nsee #7', graph=graph)
        self.assertEqual(code, 1)
        self.assertEqual([c for c in calls if '-f' in c and c[0] == 'api' and c[1] != 'graphql'], [])  # nothing posted
        query = next(c for c in calls if c[:2] == ('api', 'graphql'))[3]
        self.assertIn('i5:issueOrPullRequest(number:5){... on Issue{lastEditedAt ', query)
        self.assertIn('i6:issueOrPullRequest(number:6)', query)
        self.assertNotIn('number:7)', query)  # only the issues it closes
        self.assertIn('issue #5 was edited at 12:00Z, after its last `ready` check (11:00Z)', out)
        self.assertNotIn('#6', out)
        self.assertIn('next: `magehand spec check 5` (until it says `ready`), then `magehand spec verify 12` again', out)
        code, out, _ = self.run_spec('verify', [], body='Closes #5', graph=graph, json_=True)
        got = json.loads(out)
        self.assertEqual((code, got['verdict'], got['check'], got['answered']), (1, None, [5], True))
        self.assertIn('`magehand spec check 5`', got['next'])

    def test_what_counts_as_edited_after_the_ready_check(self):
        edited = magehand.spec_edited_after_ready
        self.assertEqual(edited(self.issue('2026-12-01T12:00:00Z', ('ready', '2026-12-01T11:00:00Z'))),
                         ('2026-12-01T12:00:00Z', '2026-12-01T11:00:00Z'))
        self.assertIsNone(edited(self.issue('2026-12-01T12:00:00Z', ('ready', '2026-12-01T13:00:00Z'))))
        self.assertIsNone(edited(self.issue(None, ('ready', '2026-12-01T11:00:00Z'))))  # never edited
        self.assertIsNone(edited(self.issue('2026-12-01T12:00:00Z')))  # never checked ready: not this rule's
        self.assertIsNone(edited(self.issue('2026-12-01T12:00:00Z', ('fix_spec', '2026-12-01T11:00:00Z'))))
        # the last ready one counts: a later fix_spec answer doesn't make the edit checked
        self.assertTrue(edited(self.issue('2026-12-01T12:00:00Z', ('ready', '2026-12-01T09:00:00Z'),
                                          ('ready', '2026-12-01T11:00:00Z'), ('fix_spec', '2026-12-01T13:00:00Z'))))
        self.assertIsNone(edited(self.issue('2026-12-01T12:00:00Z', ('ready', '2026-12-01T11:00:00Z'),
                                            ('ready', '2026-12-01T13:00:00Z'))))
        someone = self.issue('2026-12-01T12:00:00Z', ('ready', '2026-12-01T13:00:00Z'))
        someone['comments']['nodes'][0]['author'] = {'login': 'someone'}
        self.assertIsNone(edited(someone))  # only the homelab bot's answer is a check

    def test_verify_waits_on_an_earlier_one_with_no_answer_instead_of_asking_again(self):
        at = self.ago(10)
        graph = {'pr': {'comments': {'nodes': [self.comment('/spec verify', at, who='davidlarrimore', id_=77)]}}}
        code, out, calls = self.run_spec('verify', [([self.answer(asked=77, mode='verify', verdict='met')], None)],
                                         graph=graph, json_=True)
        self.assertEqual((code, json.loads(out)['verdict']), (0, 'met'))
        self.assertEqual([c for c in calls if '-f' in c and c[1] != 'graphql'], [])  # nothing posted
        read = next(c for c in calls if c[0] == 'api' and c[1].startswith('repos/'))
        self.assertIn('since=', read[1])
        self.assertLess(read[1].split('since=')[1].split('&')[0], at)  # reads from before it was asked
        self.assertIn('with no answer yet; waiting for that one instead of asking again', self.err.getvalue())
        # its answer never comes in time: the next run is told it waits on the same one
        code, out, calls = self.run_spec('verify', [], graph=graph, timeout=1)
        self.assertEqual(code, 1)
        self.assertIn('`magehand spec verify 12` again waits for that same one', out)
        self.assertEqual([c for c in calls if '-f' in c and c[1] != 'graphql'], [])

    def test_which_earlier_verify_is_still_waited_on(self):
        unanswered, now = magehand.spec_unanswered, time.time()
        asked = self.comment('/spec verify', self.ago(10), who='davidlarrimore', id_=77)
        reply = self.comment(f'{magehand.SPEC_REPLY_MARK}77 -->\n**Spec verify: `met`**', self.ago(5))
        self.assertEqual(unanswered([asked], 'verify', now), (77, asked['createdAt']))
        self.assertIsNone(unanswered([asked, reply], 'verify', now))
        self.assertIsNone(unanswered([], 'verify', now))
        self.assertIsNone(unanswered([asked], 'check', now))
        old = self.comment('/spec verify', self.ago(magehand.SPEC_PENDING + 1), who='davidlarrimore', id_=70)
        self.assertIsNone(unanswered([old], 'verify', now))  # taken as lost: asked again
        newer = self.comment('/spec verify', self.ago(2), who='davidlarrimore', id_=78)
        self.assertEqual(unanswered([asked, reply, newer], 'verify', now)[0], 78)
        self.assertIsNone(unanswered([asked, newer, reply, self.comment(f'{magehand.SPEC_REPLY_MARK}78 -->\nx',
                                                                        self.ago(1))], 'verify', now))
        self.assertIsNone(unanswered([self.comment('/spec verify', self.ago(1), id_=79)], 'verify', now))  # the bot's

    def test_verify_asks_when_nothing_is_pending_and_stops_when_it_cannot_read(self):
        answered = {'pr': {'comments': {'nodes': [
            self.comment('/spec verify', self.ago(30), who='davidlarrimore', id_=77),
            self.comment(f'{magehand.SPEC_REPLY_MARK}77 -->\n**Spec verify: `not_met`**', self.ago(20))]}},
            'i5': self.issue(self.ago(60), ('ready', self.ago(40)))}
        code, _, calls = self.run_spec('verify', [([self.answer(mode='verify', verdict='met')], None)], body='Closes #5',
                                       graph=answered)
        self.assertEqual(code, 0)
        self.assertEqual([c[:4] for c in calls if '-f' in c and c[1] != 'graphql'],
                         [('api', 'repos/davidlarrimore/demo/issues/12/comments', '-f', 'body=/spec verify')])
        # magehand#175's review: `fixes #9` naming a PR reads as {} (issue(number:) would be an error every run)
        answered['i9'] = {}
        code, _, calls = self.run_spec('verify', [([self.answer(mode='verify', verdict='met')], None)],
                                       body='Closes #5, fixes #9', graph=answered)
        self.assertEqual(code, 0)
        self.assertIn('i9:issueOrPullRequest(number:9)', next(c for c in calls if c[:2] == ('api', 'graphql'))[3])
        self.assertEqual(len([c for c in calls if '-f' in c and c[1] != 'graphql']), 1)
        code, _, calls = self.run_spec('verify', [], graph_err='HTTP 502')
        self.assertIn("cannot read PR #12's comments", str(code))  # die(): neither asked nor waited
        self.assertEqual([c for c in calls if '-f' in c and c[1] != 'graphql'], [])

    def test_where_it_is_not_answered_it_stops_at_once_and_posts_nothing(self):
        # homelab#1506: in a repo the homelab bot doesn't answer, `/spec check` was posted and waited on for 45 minutes.
        for mode in ('check', 'verify'):
            with self.subTest(mode=mode):
                code, out, calls = self.run_spec(mode, [], answered=(False, 'demo is not an app\'s code repo'))
                self.assertEqual(code, 1)
                self.assertEqual(self.asked_where, [('davidlarrimore/demo', mode)])
                self.assertEqual([c for c in calls if '-f' in c], [])  # nothing posted, nothing read after
                self.assertEqual([c for c in calls if c[0] == 'api'], [])
                self.assertEqual(self.clock[0], 0.0)  # no wait at all
                self.assertIn(f'not asked: the homelab bot answers `/spec {mode}` in an app\'s code repo', out)
                self.assertIn('demo is not an app\'s code repo', out)
                self.assertIn('nothing was posted', out.splitlines()[-1])
                self.assertTrue(out.splitlines()[-1].startswith('next: '))
        _, out, _ = self.run_spec('check', [], answered=(False, 'x'))
        self.assertIn('in an app\'s code repo and in homelab', out)
        self.assertIn('`magehand guide development-model`', out)
        _, out, _ = self.run_spec('verify', [], answered=(False, 'x'))
        self.assertIn("in an app's code repo only", out)
        self.assertIn('`magehand pr ready 12`', out)
        code, out, _ = self.run_spec('check', [], answered=(False, 'x'), json_=True)
        got = json.loads(out)
        self.assertEqual((code, got['answered'], got['unconfirmed'], got['verdict'], got['mode']),
                         (1, False, None, None, 'check'))
        self.assertIn('nothing was posted', got['next'])

    def test_where_it_cannot_tell_it_asks_anyway_and_says_so(self):
        why = 'could not read homelab platform/prod-apps/apps.yaml: HTTP 502'
        code, out, calls = self.run_spec('check', [([self.answer()], None)], answered=(None, why))
        self.assertEqual(code, 0)
        self.assertEqual(len([c for c in calls if c[0] == 'api' and '-f' in c]), 1)
        self.assertIn(f'could not confirm the homelab bot answers `/spec check` in davidlarrimore/demo ({why}); asking anyway',
                      self.err.getvalue())
        # and if no answer comes, the result says it was never confirmed
        code, out, _ = self.run_spec('check', [], answered=(None, why), timeout=1)
        self.assertEqual(code, 1)
        self.assertIn('could not be confirmed', out)
        code, out, _ = self.run_spec('check', [], answered=(None, why), timeout=1, json_=True)
        self.assertEqual(json.loads(out)['unconfirmed'], why)
        code, out, _ = self.run_spec('check', [], timeout=1, json_=True)  # answered: nothing to say
        self.assertEqual((json.loads(out)['answered'], json.loads(out)['unconfirmed']), (True, None))
        self.assertNotIn('could not confirm', self.err.getvalue())
        # #207's review: every --json result says both, a verdict too
        code, out, _ = self.run_spec('check', [([self.answer()], None)], answered=(None, why), json_=True)
        self.assertEqual((json.loads(out)['answered'], json.loads(out)['unconfirmed']), (None, why))

    def where(self, repo, mode, apps=None, register=None, register_err=None, own=None):
        """spec_answered with homelab-apps' registrations `apps` ({app: source repo}; None: unreadable), the app.yaml
        named after the repo `own` (text; None: absent) and the production register `register` (YAML text) or its
        read error. Returns (answer, the reads made)."""
        reads = []

        def registered():
            reads.append(('apps', magehand.APPS_DIR))
            return apps

        def file_at(repo_, path, ref):
            reads.append((repo_, path, ref))
            if repo_ == magehand.APPS_REPO:
                return own, None
            return (None, register_err) if register_err or register is None else (register, None)
        with mock.patch.object(magehand, 'registered_apps', registered), mock.patch.object(magehand, 'file_at', file_at):
            return magehand.spec_answered(repo, mode), reads

    REGISTER = ('lfg-scout: {host: railway, repo: lfg-scout}\nmover: {host: lab, moving_to: railway}\n'
                'stays: {host: lab}\nother: {host: railway, repo: Other-Code}\n')

    def test_which_repos_are_answered(self):
        lab = {'demo': 'demo', 'renamed': 'demo-code', 'kept': None, 'odd': 2048, 'list': ['x']}
        for repo, mode, want in (
                ('davidlarrimore/demo', 'check', True), ('davidlarrimore/demo', 'verify', True),
                ('davidlarrimore/Demo-Code', 'verify', True),  # an app registered under another name; any case
                ('davidlarrimore/lfg-scout', 'verify', True),  # a Railway app's repo
                ('davidlarrimore/mover', 'check', True),       # moving to Railway
                ('davidlarrimore/other-code', 'check', True),  # the register's repo, not the app's name
                ('davidlarrimore/other', 'check', False),
                ('davidlarrimore/stays', 'check', False),      # in the register, but on the lab with no source here
                ('davidlarrimore/kept', 'check', False),       # an app whose code is in homelab-apps: not its repo
                ('davidlarrimore/odd', 'check', False),        # a source that isn't a name is skipped, not a crash
                ('davidlarrimore/magehand', 'check', False), ('davidlarrimore/magehand', 'verify', False),
                ('someone/lfg-scout', 'check', None), ('someone/homelab', 'check', None)):  # another owner's: unknown
            with self.subTest(repo=repo, mode=mode):
                (answered, why), _ = self.where(repo, mode, apps=lab, register=self.REGISTER)
                self.assertIs(answered, want, why)
                self.assertEqual(why is None, want is True)
        (_, why), _ = self.where('davidlarrimore/magehand', 'check', apps=lab, register=self.REGISTER)
        self.assertIn("magehand is not an app's code repo", why)
        (_, why), reads = self.where('someone/demo', 'check', apps=lab, register=self.REGISTER)
        self.assertIn("not one of davidlarrimore's repos", why)
        self.assertEqual(reads, [])

    def test_the_cheapest_read_that_answers_is_the_last(self):
        # most apps: their own app.yaml names their repo, one read
        (answered, _), reads = self.where('davidlarrimore/demo', 'check', own='app: demo\nsource: {repo: demo}\n')
        self.assertIs(answered, True)
        self.assertEqual(reads, [(magehand.APPS_REPO, 'apps/demo/app.yaml', 'main')])
        # a Railway app: its app.yaml (absent) and the register, never every registration
        (answered, _), reads = self.where('davidlarrimore/lfg-scout', 'check', register=self.REGISTER)
        self.assertIs(answered, True)
        self.assertEqual(len(reads), 2)
        # an app.yaml naming another repo, or not YAML, falls through to the full read
        for own in ('source: {repo: elsewhere}\n', ':\n  bad: ['):
            with self.subTest(own=own):
                (answered, _), reads = self.where('davidlarrimore/demo', 'check', own=own, apps={'x': 'demo'},
                                                  register=self.REGISTER)
                self.assertIs(answered, True)
                self.assertIn(('apps', None), reads)

    def test_a_local_homelab_apps_checkout_is_never_the_answer(self):
        # #207's review: --apps-dir behind main (or gone) reads as no registration, which would skip a spec check
        with mock.patch.object(magehand, 'APPS_DIR', '/nonexistent/homelab-apps'):
            (answered, _), reads = self.where('davidlarrimore/renamed-code', 'check', apps={'r': 'renamed-code'},
                                              register=self.REGISTER)
            self.assertIs(answered, True)
            self.assertIn(('apps', None), reads)  # read from GitHub
            self.assertEqual(magehand.APPS_DIR, '/nonexistent/homelab-apps')  # and put back

    def test_platform_repos_need_no_read(self):
        # homelab#1505: `/spec check` is answered on homelab; `/spec verify` stays for app repos.
        for repo, mode, want in (('davidlarrimore/homelab', 'check', True), ('davidlarrimore/homelab', 'verify', False),
                                 ('davidlarrimore/homelab-apps', 'check', False),
                                 ('davidlarrimore/homelab-apps', 'verify', False),
                                 ('davidlarrimore/allspark', 'check', False)):
            with self.subTest(repo=repo, mode=mode):
                (answered, why), reads = self.where(repo, mode, apps=None, register_err='HTTP 502')
                self.assertEqual((answered, reads), (want, []))
                if not want:
                    self.assertIn('platform repo', why)

    def test_a_failed_read_is_never_not_answered(self):
        # each source can't be read: an app found in the other is answered; otherwise it can't tell
        (answered, why), reads = self.where('davidlarrimore/lfg-scout', 'check', apps=None, register=self.REGISTER)
        self.assertIs(answered, True)
        (answered, why), _ = self.where('davidlarrimore/demo', 'check', apps={'demo': 'demo'}, register_err='HTTP 502')
        self.assertIs(answered, True)
        (answered, why), _ = self.where('davidlarrimore/other', 'check', apps={}, register_err='HTTP 502')
        self.assertIsNone(answered)
        self.assertIn('HTTP 502', why)
        (answered, why), _ = self.where('davidlarrimore/other', 'check', apps=None, register=self.REGISTER)
        self.assertIsNone(answered)
        self.assertIn("homelab-apps' app registrations", why)
        # absent (a private repo's 404), empty (over 1 MB, the contents API has no content), not a map, not YAML
        for text in (None, '', '- a list\n', ':\n  bad: ['):
            with self.subTest(text=text):
                (answered, why), _ = self.where('davidlarrimore/other', 'check', apps={}, register=text)
                self.assertIsNone(answered)
                self.assertIn('prod-apps/apps.yaml', why)

    def test_help_and_parsing(self):
        parser = magehand.build_parser()
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()) as out:
            parser.parse_args(['spec', '--help'])
        self.assertIn("`spec check` in an app's code repo and in homelab", ' '.join(out.getvalue().split()))
        self.assertIn("`spec verify` in an app's code repo only", ' '.join(out.getvalue().split()))
        got = parser.parse_args(['spec', 'verify', '7', '--timeout', '5', '--json'])
        self.assertEqual((got.spec_action, got.number, got.timeout, got.json), ('verify', 7, 5, True))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(['spec', 'write', '7'])


class PrAnswer(unittest.TestCase):
    """`pr answer` (homelab#743): lists the numbered findings of the homelab bot's latest code review, marks the answered
    ones, answers one with a PR comment that names the finding and the review, then points at `pr ready`."""

    REVIEW = ('**Code review** · risk: medium · `aaaaaaa`\nWhat changes: x.\n\n**Findings**\n'
              '1. **should fix** `app/a.py:10`: A race between two writers pairs the wrong note.\n'
              '2. **blocker** `app/b.py:20`: "Eleven or more years" reads as **no minimum**.\n'
              '3. **nit** `web/d.ts:5`: naming.\nRecommendation: approve after fixing 1 and 2\n')

    def setUp(self):
        which = shutil.which
        patch = mock.patch.object(magehand.shutil, 'which',
                                  lambda name, *a, **k: '/usr/bin/gh' if name == 'gh' else which(name, *a, **k))
        patch.start()
        self.addCleanup(patch.stop)

    def run_answer(self, *args, reviews=None, comments=(), state='OPEN', fail=None, timeout=False):
        posted = []
        reviews = reviews if reviews is not None else [
            {'id': 'PRR_old', 'author': {'login': magehand.bot_login()},
             'body': '**OpenClaw code review** · old\n1. **should fix** `x`: old', 'commit': {'oid': '9' * 40}},
            {'id': 'PRR_own', 'author': {'login': 'davidlarrimore'}, 'body': 'looks good', 'commit': {'oid': 'a' * 40}},
            {'id': 'PRR_new', 'author': {'login': magehand.bot_login()}, 'body': self.REVIEW, 'commit': {'oid': 'a' * 40}}]

        def gh_query(*a):
            # The builder's and the homelab bot's tokens can't read reviewRequests (read:org): pr answer never asks for it.
            self.assertFalse(any('reviewRequests' in x for x in a), a)
            if 'reviews,comments' in a:
                return {'reviews': reviews, 'comments': list(comments)}, None
            return {'number': 12, 'url': 'https://github.com/davidlarrimore/demo/pull/12', 'state': state,
                    'headRefOid': 'a' * 40, 'author': {'login': 'davidlarrimore'}}, None

        def gh_cli(*a, stdin=None, **k):
            posted.append((a, stdin))
            if timeout:
                raise subprocess.TimeoutExpired('gh', 60)
            return (1, '', fail) if fail else (0, '', '')

        def die(msg):  # as magehand's, but the message reaches the captured stderr
            print(f'magehand: {msg}', file=sys.stderr)
            sys.exit(1)
        with mock.patch.object(magehand, 'gh_query', gh_query), mock.patch.object(magehand, 'gh_cli', gh_cli), \
                mock.patch.object(magehand, 'die', die):
            code, out, err = CommandLine.run_main(self, 'pr', 'answer', '12', *args)
        return code, out, err, posted

    def test_lists_the_latest_reviews_findings(self):
        code, out, _, posted = self.run_answer()
        self.assertEqual((code, posted), (0, []))
        lines = out.splitlines()
        self.assertIn('1  should fix  app/a.py:10  A race between two writers', lines[0])
        self.assertIn('2  blocker     app/b.py:20  "Eleven or more years" reads as no minimum.', lines[1])
        self.assertIn('3  nit         web/d.ts:5  naming.', lines[2])
        self.assertIn("the homelab bot's review of aaaaaaa: 3 finding(s), 2 blocker or should-fix not answered", out)
        self.assertIn('magehand pr answer 12 K -m', lines[-1])
        # #141's review: review requests aren't read here, so --json says null, never false.
        code, out, _, _ = self.run_answer('--json')
        self.assertIsNone(json.loads(out)['requested'])

    def test_a_review_with_the_title_until_2026_12_25_is_read(self):  # homelab#1607
        old = {'id': 'PRR_o', 'author': {'login': magehand.bot_login()}, 'commit': {'oid': 'a' * 40},
               'body': '<!-- x -->\n' + self.REVIEW.replace('**Code review**', '**OpenClaw code review**')}
        self.assertIn('3 finding(s)', self.run_answer(reviews=[old])[1])
        said = {**old, 'body': 'A code review is not this: `**Code review**`'}
        self.assertIn('has not reviewed it yet', self.run_answer(reviews=[said])[1])

    def test_answers_a_finding_with_a_comment_naming_it(self):
        code, out, err, posted = self.run_answer('1', '-m', 'condition 1 fails: one owner, one tab writes notes')
        self.assertEqual(code, 0)
        (args, body), = posted
        self.assertEqual(args[:2], ('pr', 'comment'))
        self.assertEqual(body, '<!-- answer review=PRR_new finding=1 -->\n**Answer to finding 1** of the homelab bot\'s '
                               'review of `aaaaaaa` (`app/a.py:10`): condition 1 fails: one owner, one tab writes notes\n')
        self.assertIn('answered finding 1', err)
        last = out.splitlines()[-1]
        self.assertIn("answer or fix finding 2, then request the homelab bot's review again: `magehand pr ready 12`", last)
        # #141's review: the builder's repo-only token can't run pr ready; gh can re-request the review.
        self.assertIn('with a token without read:org (the builder\'s; REST needs only repo) `gh api -X POST '
                      f'repos/davidlarrimore/demo/pulls/12/requested_reviewers -f reviewers[]={magehand.bot_login()}`', last)

    def test_answered_findings_are_marked_and_only_for_this_review(self):
        comments = [{'body': '<!-- answer review=PRR_new finding=1 -->\nanswer'},
                    {'body': '<!-- answer review=PRR_old finding=2 -->\nan answer to the older review'}]
        code, out, _, _ = self.run_answer(comments=comments)
        self.assertIn('1  answered', out.splitlines()[0])
        self.assertIn('2  blocker', out.splitlines()[1])
        self.assertIn('1 blocker or should-fix not answered', out)

    def test_a_second_review_of_the_same_commit_starts_clean(self):
        # #140's review: a same-head re-review shares the commit, so answers bind to the review's id.
        reviews = [{'id': 'PRR_first', 'author': {'login': magehand.bot_login()}, 'body': self.REVIEW, 'commit': {'oid': 'a' * 40}},
                   {'id': 'PRR_second', 'author': {'login': magehand.bot_login()}, 'body': self.REVIEW, 'commit': {'oid': 'a' * 40}}]
        code, out, _, _ = self.run_answer(reviews=reviews, comments=[{'body': '<!-- answer review=PRR_first finding=1 -->'}])
        self.assertIn('1  should fix', out.splitlines()[0])
        self.assertIn('2 blocker or should-fix not answered', out)

    def test_a_timed_out_post_is_uncertain_not_a_crash(self):
        code, out, _, posted = self.run_answer('1', '-m', 'x', timeout=True)
        self.assertEqual((code, len(posted)), (1, 1))
        self.assertIn('timed out: it may have been posted', out)
        self.assertIn('answer again only if not', out.splitlines()[-1])

    def test_an_unreadable_body_file_is_a_usage_error(self):
        code, _, err, posted = self.run_answer('1', '--body-file', '/nonexistent/answer.md')
        self.assertEqual((code, posted), (2, []))
        self.assertIn('cannot read --body-file /nonexistent/answer.md', err)

    def test_refuses_a_missing_finding_and_an_empty_answer_and_reports_a_failed_post(self):
        code, _, err, posted = self.run_answer('9', '-m', 'x')
        self.assertEqual((code, posted), (2, []))
        self.assertIn('has findings 1, 2, 3', err)
        code, _, err, posted = self.run_answer('1', '-m', '  ')
        self.assertEqual((code, posted), (2, []))
        self.assertIn('-m TEXT or --body-file FILE', err)
        code, _, err, _ = self.run_answer('1', '-m', 'x', fail='HTTP 403')
        self.assertEqual(code, 1)
        self.assertIn('cannot answer finding 1 of PR #12: HTTP 403', err)

    def test_no_review_yet_and_a_closed_pr(self):
        code, out, _, _ = self.run_answer(reviews=[])
        self.assertEqual(code, 1)
        self.assertIn('the homelab bot has not reviewed it yet', out)
        code, out, _, _ = self.run_answer(state='MERGED')  # unanswered findings, but closed: nothing more to do
        self.assertIn('nothing more: the PR is closed', out.splitlines()[-1])
        code, out, _, _ = self.run_answer('1', '-m', 'x', state='MERGED')
        self.assertIn('nothing more: the PR is closed', out.splitlines()[-1])


class PrWatch(unittest.TestCase):
    """`pr watch`: follows a readied PR and ends exactly when the agent has something to do, or it is done."""

    def setUp(self):  # these run the gh path: the machine running the tests may have no gh
        which = shutil.which
        patch = mock.patch.object(magehand.shutil, 'which',
                                  lambda name, *a, **k: '/usr/bin/gh' if name == 'gh' else which(name, *a, **k))
        patch.start()
        self.addCleanup(patch.stop)

    HEAD = 'a' * 40
    GREEN = [{'name': 'tests', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'}]
    FAILED = [{'name': 'tests', 'status': 'COMPLETED', 'conclusion': 'FAILURE'}]

    def pr(self, state='OPEN', draft=False, checks=GREEN, review=None, assigned=False, requested=False, labels=(),
           author='davidlarrimore'):
        reviews = [{'author': {'login': who}, 'state': s, 'commit': {'oid': c}, 'body': f'review {s}'}
                   for who, s, c in ((r if len(r) == 3 else (magehand.bot_login(), *r)) for r in (review or []))]
        return {'number': 12, 'url': 'https://github.com/davidlarrimore/demo/pull/12', 'state': state,
                'isDraft': draft, 'headRefOid': self.HEAD, 'author': {'login': author},
                'statusCheckRollup': checks, 'reviewRequests': [{'login': magehand.bot_login()}] if requested else [],
                'reviews': reviews, 'assignees': [{'login': magehand.bot_login()}] if assigned else [],
                'labels': [{'name': n} for n in labels]}

    def step(self, pr, memory=None, now=0, threads=()):
        return magehand.watch_step(pr, {} if memory is None else memory, now, lambda: list(threads))

    def test_ends(self):
        H = self.HEAD
        for pr, result in (
                (self.pr(state='MERGED'), 'merged'),
                (self.pr(state='CLOSED'), 'closed'),
                (self.pr(checks=self.FAILED), 'failed'),
                (self.pr(draft=True), 'green'),
                (self.pr(review=[('APPROVED', H)], labels=['hold']), 'held'),
                (self.pr(review=[('APPROVED', H), ('COMMENTED', H)]), 'findings'),
                (self.pr(review=[('COMMENTED', H)], author='renovate[bot]'), 'reviewed'),
                (self.pr(review=[('COMMENTED', 'b' * 40)]), 'unrequested'),
                (self.pr(), 'unrequested')):
            got, what, step = self.step(pr)
            self.assertEqual(got, result, what)
            self.assertTrue(step or result == 'merged', result)  # merged: pr_watch picks the step
        self.assertIn('--undo', self.step(self.pr(checks=self.FAILED))[2])
        self.assertNotIn('--undo', self.step(self.pr(checks=self.FAILED, draft=True))[2])

    def test_only_each_checks_latest_run_counts(self):
        """#161 (homelab#895, 2026-11-30): readying the draft started a new run and the workflow's concurrency
        cancelled the one in progress. The rollup keeps both; only the latest run of each check is its result."""
        def run(name, started, status='COMPLETED', conclusion=None):
            return {'__typename': 'CheckRun', 'workflowName': 'Validate homelab', 'name': name, 'status': status,
                    'conclusion': conclusion, 'startedAt': started}
        superseded = [run('checks / pre-commit', '2026-11-30T21:46:36Z', conclusion='CANCELLED'),
                      run('validate', '2026-11-30T21:47:46Z', conclusion='SUCCESS'),
                      run('checks / pre-commit', '2026-11-30T21:50:39Z', status='QUEUED'),
                      run('validate', '2026-11-30T21:51:14Z', status='IN_PROGRESS')]
        self.assertEqual(magehand.not_green_checks(superseded), [])
        self.assertEqual(sorted(magehand.pending_checks(superseded)), ['checks / pre-commit', 'validate'])
        got, what, _ = self.step(self.pr(checks=superseded, review=[('APPROVED', self.HEAD)]))
        self.assertIsNone(got, what)  # still running, not failed
        done = superseded[:2] + [run('checks / pre-commit', '2026-11-30T21:50:39Z', conclusion='SUCCESS'),
                                 run('validate', '2026-11-30T21:51:14Z', conclusion='SUCCESS')]
        self.assertEqual(magehand.not_green_checks(done), [])
        # A newer failure still fails, whatever the older run said; a queued run with no time yet is the newest.
        self.assertEqual(magehand.failing_checks([run('validate', '2026-11-30T21:00:00Z', conclusion='SUCCESS'),
                                                  run('validate', '2026-11-30T22:00:00Z', conclusion='FAILURE')]),
                         ['validate'])
        self.assertEqual(magehand.pending_checks([run('validate', '2026-11-30T21:00:00Z', conclusion='CANCELLED'),
                                                  run('validate', None, status='QUEUED')]), ['validate'])
        # The same name in another workflow is another check.
        other = {**run('validate', '2026-11-30T22:00:00Z', conclusion='FAILURE'), 'workflowName': 'Other'}
        self.assertEqual(magehand.failing_checks(done + [other]), ['validate'])
        # Rollups without times (older callers): every entry still counts once.
        self.assertEqual(magehand.failing_checks(self.FAILED), ['tests'])

    def test_a_cancelled_latest_run_is_re_run_not_fixed(self):
        cancelled = [{'name': 'tests', 'status': 'COMPLETED', 'conclusion': 'CANCELLED'}]
        got, what, step = self.step(self.pr(checks=cancelled, labels=['live-tested']))
        self.assertEqual(got, 'cancelled', what)
        self.assertIn('gh run rerun', step)
        for wrong in ('--undo', 'push until green', 'remove-label'):
            self.assertNotIn(wrong, step)
        # A real failure beside a cancelled run is a failure.
        mixed = cancelled + [{'name': 'lint', 'status': 'COMPLETED', 'conclusion': 'FAILURE'}]
        self.assertEqual(self.step(self.pr(checks=mixed))[0], 'failed')

    def test_a_verify_verdict_that_isnt_met_is_findings(self):
        # homelab#742: the homelab bot merges a PR that closes an issue only once its head's latest verdict is `met`.
        H = self.HEAD

        def said(*verdicts, who=BOT, author='davidlarrimore', body='Closes #5'):
            return {**self.pr(review=[('APPROVED', H)], author=author), 'body': body, 'comments': [
                {'author': {'login': who}, 'body': f'<!-- spec-verdict sha={sha} issues=5 decision={d} -->\n**Spec verify**'}
                for sha, d in verdicts]}
        got, what, step = self.step(said((H, 'not_met')))
        self.assertEqual(got, 'findings')
        self.assertIn('`not_met`', what)
        self.assertIn('magehand spec verify 12', step)
        self.assertEqual(self.step(said((H, 'spec_defect')))[0], 'findings')
        for builder in ('app/dkl-agent-obiwan', 'homelab-builder'):   # its App, as gh names it, and its old account
            self.assertEqual(self.step(said((H, 'not_met'), author=builder, body='Fixes #5'))[0], 'findings')
        # homelab#742's review: a verdict names the issues it judged; a description closing another one needs a new one.
        self.assertIsNone(self.step(said((H, 'not_met'), body='Closes #5, closes #6'))[0])
        for name, pr in (('met', said((H, 'met'))), ('met after a not_met', said((H, 'not_met'), (H, 'met'))),
                         ('no verdict', self.pr(review=[('APPROVED', H)])),
                         # #138's review: the gate's own conditions (homelab verify_gate)
                         ('closes no issue now', said((H, 'not_met'), body='Part of #5 (no longer closes it)')),
                         ('not the owner or the builder', said((H, 'not_met'), author='someone'))):
            with self.subTest(name):
                got, what, _ = self.step(pr)
                self.assertIsNone(got, what)
                self.assertIn('waiting for the queue', what)
        # Gated, and no verdict for this head yet: the verify is what it waits for, not the queue.
        for name, pr in (('an older head', said(('b' * 40, 'not_met'))), ('not the homelab bot', said((H, 'not_met'), who='x'))):
            with self.subTest(name):
                got, what, _ = self.step(pr)
                self.assertIsNone(got, what)
                self.assertIn("waiting for the Requirements Owner's verify", what)

    def test_an_approved_gated_pr_with_no_verify_says_the_spec_gate_holds_it(self):
        # designer-service#92 (homelab, 2026-12-16): the merge waited for a verify that never ran, and the watch blamed
        # the queue (or said "the owner decides the merge"). After the wait it names the gate and how to move it.
        H = self.HEAD
        pr = {**self.pr(review=[('APPROVED', H)], author='homelab-builder'), 'body': 'Closes #91', 'comments': []}
        memory = {}
        self.assertIsNone(self.step(pr, memory, now=0)[0])
        got, what, step = self.step(pr, memory, now=magehand.WATCH_UNMERGED + 1)
        self.assertEqual(got, 'stalled')
        self.assertIn('no spec verify', what)
        self.assertIn('#91', what)
        self.assertIn('`magehand spec verify 12`', step)
        self.assertIn('its answer gives the next step', step)
        self.assertNotIn('queue', step)
        # homelab's own repos have no spec gate (its NOT_APP_REPOS): the queue's wait, as before.
        platform = {**pr, 'url': 'https://github.com/davidlarrimore/homelab/pull/12', 'author': {'login': 'davidlarrimore'}}
        self.assertIn('waiting for the queue', self.step(platform, {}, now=0)[1])
        # Not gated: the queue's own stall, as before.
        got, what, step = self.step(self.pr(review=[('APPROVED', H)]), {}, now=0)
        got, what, step = self.step(self.pr(review=[('APPROVED', H)]), {'approved': 0}, now=magehand.WATCH_UNMERGED + 1)
        self.assertIn("the lab's queue", step)

    def test_a_clean_review_the_bot_could_not_approve_says_why(self):
        # designer-service#92: the owner's push made the builder's head his; the homelab bot's review recommended approval and
        # was a comment, and the watch said "the owner decides the merge". Its own line now says why and what merges it.
        H = self.HEAD
        pr = self.pr(review=[('COMMENTED', H)], author='homelab-builder')
        pr['reviews'][0]['body'] = ('**Code review** · risk: low\nFindings:\nNo problems found.\n'
                                    'Recommendation: approve.\n\n**Not approved, though the review is clean:** its head was '
                                    "written by someone on the builder's PR. **To merge it:** the builder or the owner pushes a head of their own.")
        got, what, step = self.step(pr)
        self.assertEqual(got, 'blocked')
        self.assertNotIn(got, magehand.WATCH_DONE)
        self.assertIn("written by someone on the builder's PR", what)
        self.assertEqual(step, 'the builder or the owner pushes a head of their own')
        # The owner did what it asked (approved): the queue's wait, not `blocked`.
        approved = self.pr(review=[('COMMENTED', H), ('davidlarrimore', 'APPROVED', H)], author='davidlarrimore')
        approved['reviews'][0]['body'] = pr['reviews'][0]['body']
        got, what, _ = self.step(approved)
        self.assertIsNone(got, what)
        self.assertIn('the owner approved it', what)
        self.assertEqual(self.step(approved, {'approved': 0}, now=magehand.WATCH_UNMERGED + 1)[0], 'stalled')
        # #188's review: the owner's approval passes the same gates as the bot's (a hold, a verdict, running checks).
        builders = self.pr(review=[('COMMENTED', H), ('davidlarrimore', 'APPROVED', H)], author='homelab-builder',
                           labels=['hold'])
        builders['reviews'][0]['body'] = pr['reviews'][0]['body']
        self.assertEqual(self.step(builders)[0], 'held')
        builders.update(labels=[], body='Closes #91', comments=[
            {'author': {'login': magehand.bot_login()}, 'body': f'<!-- spec-verdict sha={H} issues=91 decision=not_met -->'}])
        self.assertEqual(self.step(builders)[0], 'findings')
        builders['comments'] = []
        got, what, _ = self.step(builders)
        self.assertIsNone(got, what)
        self.assertIn("the owner approved it; waiting for the Requirements Owner's verify", what)
        running = {**builders, 'statusCheckRollup': [{'name': 'tests', 'status': 'IN_PROGRESS', 'conclusion': None}]}
        memory = {}
        self.assertIn('checks still running', self.step(running, memory)[1])
        self.assertNotIn('approved', memory)  # the stall clock starts only once the checks are done
        # The builder's PR without the line is its findings, never "the owner decides the merge".
        for builder in ('app/dkl-agent-obiwan', 'homelab-builder'):
            got, what, step = self.step(self.pr(review=[('COMMENTED', H)], author=builder))
            self.assertEqual(got, 'findings', what)

    def test_live_test_holds_the_owners_homelab_pr_that_changes_the_agents_runtime(self):
        H, url = self.HEAD, 'https://github.com/davidlarrimore/homelab/pull/12'
        said = lambda sha, who='davidlarrimore': {'author': {'login': who}, 'body': f'ran it\n\nlive-tested: {sha}'}

        def pr(files, labels=(), author='davidlarrimore', review=(('APPROVED', H),), url=url, comments=(), **kw):
            p = self.pr(review=list(review), labels=labels, author=author, **kw)
            p.update(url=url, files=[{'path': f} for f in files], comments=list(comments))
            return p
        vm = ['platform/openclaw/vm/versions.env']
        result, what, step = self.step(pr(vm))
        self.assertEqual(result, 'live-test')
        self.assertIn('versions.env', what)
        self.assertIn('--add-label live-tested', step)
        self.assertIn(f'`live-tested: {H}`', step)  # the exact line the queue looks for, with the full head
        self.assertNotIn(result, magehand.WATCH_DONE)  # the agent has the live test to run
        self.assertEqual(self.step(pr(['platform/allspark/vm/versions.env']))[0], 'live-test')  # homelab#1607
        # as homelab's queue: the label counts only with a tester's comment line for this head
        for labels, comments in (((), [said(H)]),                              # the line, no label
                                 (('live-tested',), []),                       # the label, no line
                                 (('live-tested',), [said('b' * 40)]),         # a line for an older head
                                 (('live-tested',), [said(H, 'someone-else')])):  # not a tester's
            with self.subTest(labels=labels, comments=comments):
                self.assertEqual(self.step(pr(vm, labels=labels, comments=comments))[0], 'live-test')
        for p in (pr(vm, labels=['live-tested'], comments=[said(H)]),       # tested: the queue merges it
                  pr(vm, labels=['live-tested'], comments=[said(H, 'davidlarrimore-bot')]),  # by the homelab bot's review
                  pr(['platform/openclaw/skills/x/SKILL.md']),           # not what it runs on its own
                  pr(['platform/allspark/skills/x/SKILL.md']),
                  pr(vm, url='https://github.com/davidlarrimore/demo/pull/12'),  # not the homelab
                  pr(vm, author='renovate[bot]')):                       # not the owner's
            self.assertNotEqual(self.step(p)[0], 'live-test', p['url'])
        self.assertEqual(self.step(pr(vm, labels=['hold']))[0], 'held')
        # a push after the label (findings, a new head, a failed check): the next step drops it first
        for p in (pr(vm, labels=['live-tested'], review=(('COMMENTED', H),)),
                  pr(vm, labels=['live-tested'], review=(('APPROVED', 'b' * 40),)),
                  pr(vm, labels=['live-tested'], checks=self.FAILED)):
            self.assertIn('--remove-label live-tested', self.step(p)[2])
        self.assertNotIn('remove-label', self.step(pr(vm, review=(('COMMENTED', H),)))[2])
        self.assertNotIn('remove-label', self.step(pr(vm, checks=self.FAILED))[2])

    def test_waits(self):
        H = self.HEAD
        for pr, what in ((self.pr(draft=True, checks=[{'name': 't', 'status': 'IN_PROGRESS'}]), 'checks running'),
                         (self.pr(requested=True), 'waiting for the homelab bot'),
                         (self.pr(requested=True, assigned=True), 'reviewing'),
                         (self.pr(review=[('APPROVED', H)]), 'waiting for the queue'),
                         (self.pr(review=[('APPROVED', H)], checks=self.GREEN + [{'name': 'x', 'status': 'QUEUED'}]),
                          'checks still running')):
            result, got, step = self.step(pr)
            self.assertEqual((result, step), (None, None), what)
            self.assertIn(what, got)

    def test_the_bots_own_pr_follows_the_owners_latest_verdict(self):
        H, own = self.HEAD, magehand.bot_login()
        self.assertIsNone(self.step(self.pr(author=own))[0])
        changes = self.pr(author=own, review=[('davidlarrimore', 'CHANGES_REQUESTED', H)])
        self.assertEqual(self.step(changes)[0], 'findings')
        # line comments only: findings while a thread is open, not once they are resolved
        comments = self.pr(author=own, review=[('davidlarrimore', 'COMMENTED', H)])
        self.assertEqual(self.step(comments, threads=[{'id': 'T'}])[0], 'findings')
        self.assertIsNone(self.step(comments)[0])
        # commented, then approved (and a later reply in a thread): the approval decides
        approved = self.pr(author=own, review=[('davidlarrimore', 'COMMENTED', H), ('davidlarrimore', 'APPROVED', H),
                                               ('davidlarrimore', 'COMMENTED', H)])
        result, what, _ = self.step(approved, threads=[{'id': 'T'}])
        self.assertIsNone(result)
        self.assertIn('approved', what)

    def test_a_re_request_on_the_same_head_waits_for_the_new_review(self):
        H = self.HEAD
        memory = {}
        old = [('COMMENTED', H)]
        for pr in (self.pr(review=old, requested=True), self.pr(review=old, assigned=True)):
            self.assertIsNone(self.step(pr, memory)[0])
        # posted, then handed back: the new review decides
        self.assertIsNone(self.step(self.pr(review=old + [('APPROVED', H)]), dict(memory))[0])  # waits for the merge
        # handed back without posting: failed, never the old review's findings
        self.assertEqual(self.step(self.pr(review=old), memory)[0], 'failed')
        # posted while still assigned, then handed back: not a failure
        memory = {}
        self.assertIsNone(self.step(self.pr(review=old, assigned=True), memory)[0])
        self.assertIsNone(self.step(self.pr(review=old + [('APPROVED', H)], assigned=True), memory)[0])
        self.assertIsNone(self.step(self.pr(review=old + [('APPROVED', H)]), memory)[0])  # waits for the merge

    def test_the_owners_reply_during_a_review_that_fails_is_still_a_failure(self):
        memory = {}
        self.assertIsNone(self.step(self.pr(requested=True, assigned=True), memory)[0])
        reply = self.pr(requested=True, review=[('davidlarrimore', 'COMMENTED', self.HEAD)])
        self.assertEqual(self.step(reply, memory)[0], 'failed')

    def test_a_review_first_seen_already_posted_while_still_assigned_is_not_a_failure(self):
        # mad-libs#13: requested; the next poll lands between the review posting and the hand-back
        memory, done = {}, [('APPROVED', self.HEAD)]
        self.assertIsNone(self.step(self.pr(requested=True), memory)[0])
        self.assertIsNone(self.step(self.pr(review=done, assigned=True), memory)[0])
        self.assertIsNone(self.step(self.pr(review=done), memory)[0])  # waits for the merge

    def test_a_review_the_bot_handed_back_without_posting_failed(self):
        memory = {}
        self.assertIsNone(self.step(self.pr(requested=True, assigned=True), memory)[0])
        result, what, _ = self.step(self.pr(requested=True), memory)
        self.assertEqual(result, 'failed')
        self.assertIn('ended without a review', what)

    def test_stalls_are_reported(self):
        memory = {}
        self.assertIsNone(self.step(self.pr(requested=True), memory, now=0)[0])
        self.assertEqual(self.step(self.pr(requested=True), memory, now=magehand.WATCH_UNPICKED + 1)[0], 'stalled')
        memory, approved = {}, self.pr(review=[('APPROVED', self.HEAD)])
        self.assertIsNone(self.step(approved, memory, now=0)[0])
        result, what, _ = self.step(approved, memory, now=magehand.WATCH_UNMERGED + 1)
        self.assertEqual(result, 'stalled')
        self.assertIn('not merged', what)

    def run_watch(self, prs, threads=None, args=()):
        seq = iter(prs)
        clock = iter(range(0, 10 ** 6, 30))

        def query(*a):
            if a[:2] == ('api', 'graphql'):
                return {'data': {'repository': {'pullRequest': {'reviewThreads': {'nodes': threads or []}}}}}, None
            got = next(seq)
            return (None, got) if isinstance(got, str) else (got, None)
        with mock.patch.object(magehand, 'gh_query', query), mock.patch.object(magehand.time, 'sleep', lambda s: None), \
                mock.patch.object(magehand.time, 'monotonic', lambda: next(clock)):
            return CommandLine.run_main(self, 'pr', 'watch', '12', *args)

    def thread(self, tid, who, resolved=False):
        return {'id': tid, 'isResolved': resolved, 'path': f'{tid}.py', 'line': 3,
                'comments': {'nodes': [{'author': {'login': who}, 'body': f'comment {tid}', 'url': 'u'}]}}

    def test_findings_print_the_review_and_open_threads(self):
        code, out, err = self.run_watch(
            [self.pr(requested=True), self.pr(assigned=True), self.pr(review=[('COMMENTED', self.HEAD)])],
            [self.thread('T1', magehand.bot_login()), self.thread('T2', magehand.bot_login(), resolved=True),
             self.thread('T3', 'davidlarrimore')])
        self.assertEqual(code, 1)
        self.assertIn('review COMMENTED', out)
        self.assertIn('T1.py:3 (thread T1): comment T1', out)
        self.assertNotIn('T2', out)
        self.assertNotIn('T3', out)  # on the owner's PR only the homelab bot's threads ask something
        self.assertIn('magehand pr ready 12', out.splitlines()[-1])
        self.assertIn('reviewing it', err)  # progress on stderr
        self.assertNotIn('reviewing it', out)

    def test_on_the_bots_own_pr_the_owners_threads_are_listed(self):
        own = self.pr(author=magehand.bot_login(), review=[('davidlarrimore', 'COMMENTED', self.HEAD)])
        own['reviews'][0]['body'] = ''
        code, out, _ = self.run_watch([own], [self.thread('T1', magehand.bot_login()), self.thread('T3', 'davidlarrimore')])
        self.assertEqual(code, 1)
        self.assertIn('T3.py:3 (thread T3)', out)
        self.assertNotIn('T1.py', out)

    def test_a_failed_read_is_retried_then_gives_up(self):
        code, out, err = self.run_watch([self.pr(requested=True), 'HTTP 502', self.pr(state='MERGED')])
        self.assertEqual(code, 0)
        self.assertIn('retrying', err)
        code, _, err = self.run_watch([self.pr(requested=True)] + ['HTTP 502'] * magehand.WATCH_READ_TRIES)
        self.assertEqual(code, 1)
        self.assertEqual(err.count('retrying'), magehand.WATCH_READ_TRIES)  # then die(): the watch stopped

    def test_times_out_and_json(self):
        code, out, _ = self.run_watch([self.pr(requested=True)] * 400, args=('--timeout', '1', '--json'))
        self.assertEqual(code, 1)
        report = json.loads(out)
        self.assertEqual((report['result'], report['pr']), ('timeout', 12))
        self.assertIn('magehand pr watch 12', report['next'])
        self.assertEqual(self.run_watch([], args=('--timeout', '0'))[0], 2)  # a usage error stays 2

    def test_merged_points_at_the_apps_deploy_only_in_an_app_repo(self):
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / 'deploy').mkdir()
            (pathlib.Path(d) / 'deploy' / 'app.yaml').write_text('app: demo\n')
            with mock.patch.object(magehand, 'app_repo_here', lambda: 'demo'):
                code, out, _ = self.run_watch([self.pr(state='MERGED')])
            self.assertEqual(code, 0)
            self.assertIn('`magehand status demo --watch`', out.splitlines()[-1])
        with mock.patch.object(magehand, 'app_repo_here', lambda: None):
            self.assertEqual(self.run_watch([self.pr(state='MERGED')])[1].splitlines()[-1], 'next: nothing')


class Scaffold(unittest.TestCase):
    """`new` writes a deployable app's missing files into the checkout, never over one that exists."""

    def test_runtime_stage_drops_pip_for_any_python_and_fails_if_it_stays(self):
        # A fixable CRITICAL in pip's vendored certifi failed egress-canary's first build; a hard-coded python3.14
        # path would silently stop matching after Renovate moves the base image to another Python.
        dockerfile = magehand.SCAFFOLD_FILES['Dockerfile']
        runtime = dockerfile[dockerfile.index('FROM base AS runtime'):]
        self.assertIn('/usr/local/lib/python3*/site-packages/pip ', runtime)
        self.assertNotIn('python3.1', runtime)
        self.assertIn("sys.exit(u.find_spec('pip') is not None)", runtime)  # fails only if pip stays
        self.assertNotIn('2>/dev/null', runtime)
        self.assertLess(runtime.index("find_spec('pip')"), runtime.index('USER 65532'))

    def test_writes_a_deployable_app_that_passes_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            written = magehand.scaffold(root, 'demo', 'demo')
            self.assertEqual(sorted(written), sorted(list(magehand.SCAFFOLD_FILES) + [magehand.ICON_PATH]))
            self.assertNotIn('app:', (root / 'deploy/app.yaml').read_text().split('services')[0].split('\n', 2)[-1])
            argv = ['check', 'demo', '--code', str(root), '--json']
            with mock.patch.object(magehand, 'github_file', lambda *a, **k: ''), \
                    mock.patch.object(magehand, 'check_agents_drift', lambda root: []), \
                    mock.patch.object(magehand, 'check_merged_branch', lambda root: []):
                code, out, _ = CommandLine.run_main(self, *argv)
            report = json.loads(out)
            self.assertEqual((code, report['errors']), (0, 0), report['findings'])
            self.assertEqual([f for f in report['findings'] if f['level'] == 'warning'], [])
            self.assertIn('deploy/dev', report['skipped'][0])  # rendering is the module's stub here

    def test_the_generated_app_passes_its_own_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            magehand.scaffold(tmp, 'demo', 'demo')
            # the Dockerfile's test stage runs exactly this, in /app
            run = subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests'],  # noqa: PLW1510
                                 cwd=tmp, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_the_generated_page_names_its_language(self):
        with tempfile.TemporaryDirectory() as tmp:
            magehand.scaffold(tmp, 'demo', 'demo')
            app = (pathlib.Path(tmp) / 'app.py').read_text()
        self.assertIn("<html lang='en'>", app)  # else the browser check's axe rule html-has-lang fails it

    def test_never_overwrites_and_keeps_another_stack(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / 'Dockerfile').write_text('FROM node\n')
            (root / 'deploy/base').mkdir(parents=True)
            (root / 'deploy/base/web.yaml').write_text('kind: Deployment\n')
            written = magehand.scaffold(root, 'demo', 'demo')
            self.assertEqual((root / 'Dockerfile').read_text(), 'FROM node\n')
            self.assertFalse(set(written) & set(magehand.SCAFFOLD_CODE + magehand.SCAFFOLD_BASE), written)
            self.assertEqual(sorted(written), ['.claude/settings.json', 'deploy/app.yaml', 'deploy/dev/kustomization.yaml',
                                               'magehand.yaml', 'ui-check.yaml'])
            self.assertEqual(magehand.project_kind(root), ('app', 'declared'))
            self.assertEqual(magehand.scaffold(root, 'demo', 'demo'), [])  # safe to re-run

    def test_an_app_named_unlike_its_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            magehand.scaffold(tmp, 'lab', 'lab-website')
            root = pathlib.Path(tmp)
            self.assertIn('app: "lab"', (root / 'deploy/app.yaml').read_text())
            self.assertIn('namespace: "lab-dev"', (root / 'deploy/dev/kustomization.yaml').read_text())
            self.assertIn(f'host: lab-dev.{magehand.LAB}', (root / 'deploy/base/ingress.yaml').read_text())

    def checkout(self, tmp, origin):
        subprocess.run(['git', 'init', '-q', tmp], check=True)
        subprocess.run(['git', '-C', tmp, 'remote', 'add', 'origin', origin], check=True)
        return pathlib.Path(tmp)

    def gh(self, name):
        """GitHub as `new` sees it for an existing, set-up repo NAME with no deploy/app.yaml on main."""
        def gh(*args, **kw):
            if args[0] == 'api' and args[-1].endswith('/contents/deploy/app.yaml'):
                return (0, '', '') if '-X' in args else (1, '', 'gh: Not Found (HTTP 404)')
            if args[:2] == ('api', f'repos/davidlarrimore/{name}') and '.private, .archived' in args:
                return 0, 'true\nfalse\n', ''
            if args[0] == 'api' and args[1].endswith('/collaborators/davidlarrimore-bot/permission'):
                return 0, 'write write\n', ''
            if args[:2] == ('api', f'repos/davidlarrimore/{name}/rulesets'):
                return 0, json.dumps([{'id': 7, 'name': magehand.RULESET['name']}]), ''
            if args[:2] == ('api', f'repos/davidlarrimore/{name}/rulesets/7'):
                return 0, json.dumps(dict(magehand.RULESET, id=7)), ''
            if args[:2] == ('api', f'repos/davidlarrimore/{name}') and '.default_branch' in args:
                return 0, 'main\n', ''
            if args[:2] == ('api', f'repos/davidlarrimore/{name}/rulesets/8'):
                return 0, json.dumps(dict(magehand.CHECKS_RULESET, id=8)), ''
            if args[0] == 'api' and args[1].startswith(f'repos/davidlarrimore/{name}/rules/branches/main'):
                return 0, json.dumps([{'type': 'pull_request', 'ruleset_id': 7}]
                                     + [dict(r, ruleset_id=8) for r in magehand.CHECKS_RULESET['rules']]), ''
            return 0, '', ''
        return gh

    def run_new_here(self, root, *argv, name='elvis', agents=None):
        with mock.patch.object(magehand, 'gh_cli', self.gh(name)), \
                mock.patch.object(magehand, 'current_repo', lambda *a: f'davidlarrimore/{name}'), \
                mock.patch.object(magehand, 'checkout_top', lambda *a: root), \
                mock.patch.object(magehand, 'agents_text', agents or (lambda path: (None, '# rules\n\n## This app\n', None))):
            code, out, _ = CommandLine.run_main(self, 'new', name, '--json', *argv)
        return code, json.loads(out)

    def test_new_writes_into_its_own_checkout_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.checkout(tmp, 'git@github.com:davidlarrimore/elvis.git')
            code, report = self.run_new_here(root)
            self.assertEqual(code, 0)
            self.assertIn('Dockerfile', report['wrote'])
            self.assertIn('AGENTS.md', report['wrote'])
            self.assertTrue((root / 'deploy/dev/kustomization.yaml').is_file())
            self.assertIn('commit what new wrote', report['next'])
        with tempfile.TemporaryDirectory() as tmp:  # a checkout of another repo: nothing written
            root = self.checkout(tmp, 'git@github.com:davidlarrimore/magehand.git')
            _, report = self.run_new_here(root)
            self.assertEqual(report['wrote'], [])
            self.assertEqual(list(root.iterdir()), [root / '.git'])
        with tempfile.TemporaryDirectory() as tmp:  # another owner's repo of the same name: nothing written
            root = self.checkout(tmp, 'https://github.com/example/elvis.git')
            _, report = self.run_new_here(root)
            self.assertEqual(report['wrote'], [])
        with tempfile.TemporaryDirectory() as tmp:  # a look-alike host: nothing written
            root = self.checkout(tmp, 'https://notgithub.com/davidlarrimore/elvis.git')
            _, report = self.run_new_here(root)
            self.assertEqual(report['wrote'], [])
        with tempfile.TemporaryDirectory() as tmp:  # a plain directory inside the right checkout: not its top
            top = self.checkout(tmp, 'git@github.com:davidlarrimore/elvis.git')
            (top / 'elvis').mkdir()
            with mock.patch.object(magehand, 'gh_cli', self.gh('elvis')), \
                    mock.patch.object(magehand, 'current_repo', lambda *a: None), \
                    mock.patch.object(magehand, 'clone_repo', lambda repo, dest: 'exists'):
                _, out, _ = CommandLine.run_main(self, 'new', 'elvis', '--dir', str(top / 'elvis'), '--json')
            self.assertEqual(json.loads(out)['wrote'], [])
            self.assertEqual(list((top / 'elvis').iterdir()), [])

    def test_the_origin_names_owner_and_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            for url, expected in (('git@github.com:davidlarrimore/elvis.git', 'davidlarrimore/elvis'),
                                  ('https://github.com/example/elvis', 'example/elvis'),
                                  ('https://github.com/example/my.app.git/', 'example/my.app'),
                                  ('ssh://git@github.com/davidlarrimore/elvis.git', 'davidlarrimore/elvis'),
                                  ('https://gitlab.example.com/x/elvis.git', None),
                                  ('https://notgithub.com/davidlarrimore/elvis.git', None),
                                  ('git@notgithub.com:davidlarrimore/elvis.git', None),
                                  ('https://github.com.example.com/davidlarrimore/elvis.git', None),
                                  ('https://example.com/github.com/davidlarrimore/elvis.git', None),
                                  ('/srv/git/github.com/davidlarrimore/elvis.git', None)):
                subprocess.run(['git', 'init', '-q', tmp], check=True)
                # ast-grep-ignore: subprocess-result-discarded  # a fresh repo may have no origin to remove
                subprocess.run(['git', '-C', tmp, 'remote', 'remove', 'origin'], capture_output=True)  # noqa: PLW1510
                subprocess.run(['git', '-C', tmp, 'remote', 'add', 'origin', url], check=True)
                self.assertEqual(magehand.origin_repo(tmp), expected, url)

    def test_names_yaml_would_retype_stay_strings(self):
        for app in ('null', 'true', '123'):
            with tempfile.TemporaryDirectory() as tmp:
                magehand.scaffold(tmp, app, app)
                for rel in magehand.SCAFFOLD_FILES:
                    if rel.endswith('.yaml') and rel.startswith('deploy/') and rel != 'deploy/app.yaml':
                        doc = magehand.yaml.safe_load((pathlib.Path(tmp) / rel).read_text())
                        if 'metadata' in doc:
                            self.assertEqual(doc['metadata']['name'], app, rel)
                        if rel.endswith('deployment.yaml'):
                            self.assertEqual(doc['spec']['selector']['matchLabels']['app'], app)
                            self.assertEqual(doc['spec']['template']['metadata']['labels']['app'], app)
                        if rel.endswith('service.yaml'):
                            self.assertEqual(doc['spec']['selector']['app'], app)
                        if rel.endswith('ingress.yaml'):
                            self.assertEqual(doc['spec']['rules'][0]['http']['paths'][0]['backend']['service']['name'], app)
                        if rel.endswith('dev/kustomization.yaml'):
                            self.assertEqual(doc['namespace'], f'{app}-dev')


class ScaffoldCases(unittest.TestCase):
    """The cases the local review found: the app's own name, a fresh seed, other code, no template."""

    checkout, gh, run_new_here = Scaffold.checkout, Scaffold.gh, Scaffold.run_new_here

    def test_the_checkouts_own_app_name_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.checkout(tmp, 'git@github.com:davidlarrimore/lab-website.git')
            (root / 'deploy').mkdir()
            (root / 'deploy/app.yaml').write_text('app: "lab"\nservices: {}\n')
            _, report = self.run_new_here(root, name='lab-website')
            self.assertIn('namespace: "lab-dev"', (root / 'deploy/dev/kustomization.yaml').read_text())
            self.assertNotIn('deploy/app.yaml', report['wrote'])

    def test_a_seed_just_committed_is_pulled_not_rivalled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.checkout(tmp, 'git@github.com:davidlarrimore/lab-website.git')
            _, report = self.run_new_here(root, '--app-name', 'lab', name='lab-website')
            self.assertFalse((root / 'deploy/app.yaml').exists())
            self.assertIn('namespace: "lab-dev"', (root / 'deploy/dev/kustomization.yaml').read_text())
            self.assertIn('pull', report['next'])
            self.assertEqual(report['dir'], str(root))

    def test_the_pull_step_is_in_the_human_output_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.checkout(tmp, 'git@github.com:davidlarrimore/lab-website.git')
            with mock.patch.object(magehand, 'gh_cli', self.gh('lab-website')), \
                    mock.patch.object(magehand, 'current_repo', lambda *a: 'davidlarrimore/lab-website'), \
                    mock.patch.object(magehand, 'checkout_top', lambda *a: root), \
                    mock.patch.object(magehand, 'agents_text', lambda path: (None, '# rules\n\n## This app\n', None)):
                _, out, _ = CommandLine.run_main(self, 'new', 'lab-website', '--app-name', 'lab')
        self.assertIn('1. run:   git -C', out)
        self.assertIn('pull', out.splitlines()[-1])

    def test_a_repo_with_its_own_code_gets_no_python_scaffold(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.checkout(tmp, 'git@github.com:davidlarrimore/elvis.git')
            (root / 'package.json').write_text('{}')
            _, report = self.run_new_here(root)
            self.assertFalse(set(report['wrote']) & set(magehand.SCAFFOLD_CODE))
            self.assertIn('deploy/dev/kustomization.yaml', report['wrote'])

    def test_no_template_still_reports_what_was_written(self):
        def offline(path):
            sys.exit('magehand: cannot read davidlarrimore/homelab-app-template/AGENTS.md from GitHub')
        with tempfile.TemporaryDirectory() as tmp:
            root = self.checkout(tmp, 'git@github.com:davidlarrimore/elvis.git')
            code, report = self.run_new_here(root, agents=offline)
        self.assertEqual(code, 0)
        self.assertIn('Dockerfile', report['wrote'])
        self.assertNotIn('AGENTS.md', report['wrote'])

    def test_the_commit_step_fits_what_was_written(self):
        self.assertIn('review the AGENTS.md diff', magehand.commit_step(['AGENTS.md']))
        self.assertNotIn('registers', magehand.commit_step(['ui-check.yaml']))
        self.assertIn('registers the app', magehand.commit_step(['deploy/app.yaml', 'AGENTS.md']))


class Approvals(unittest.TestCase):
    """setup's pre-approved commands: one list, as Codex rules and a Claude Code hook that agree."""

    def hook(self, command, tool='Bash'):
        """The installed hook's decision for `command`: (decision, reason) or None, run as Claude Code runs it."""
        event = json.dumps({'tool_name': tool, 'tool_input': {'command': command}})
        run = subprocess.run([sys.executable, '-I', str(self.plugin / 'hooks/approve.py')], input=event,  # noqa: PLW1510
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        if not run.stdout.strip():
            return None
        out = json.loads(run.stdout)['hookSpecificOutput']
        self.assertEqual(out['hookEventName'], 'PreToolUse')
        return out['permissionDecision'], out['permissionDecisionReason']

    def setUp(self):
        self.claude, self.codex = magehand.claude_dir(), magehand.codex_dir()  # the module's temporary ones
        self.plugin = self.claude / 'skills' / magehand.APPROVALS_PLUGIN
        patcher = mock.patch.object(magehand, 'dev_plugin_installed', lambda: False)  # never this machine's Claude Code
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: shutil.rmtree(self.claude, ignore_errors=True)
                        or shutil.rmtree(self.codex, ignore_errors=True))

    def test_the_hook_allows_only_listed_plain_commands_and_refuses_forbidden_ones(self):
        magehand.install_approvals()
        for command, decision in (('magehand status --json', 'allow'), ('magehand check', 'allow'),
                                  ('cd app && magehand check', 'allow'), ('gh pr view 3 --json title', 'allow'),
                                  ('gh pr view "3"', 'allow'), ('magehand pr ready 7', 'allow'),
                                  ('magehand status && echo hi', None),  # every part must be on the list
                                  ('magehand status > out.txt', None), ('FOO=1 magehand status', None),
                                  ('magehand status $(whoami)', None), ('gh pr view 3 | head', None),
                                  ('magehand release elvis', None), ('magehand statusx', None),
                                  ('echo "unterminated', None), ('cd', 'allow'),
                                  ('gh pr view 3 && gh pr merge 3', 'deny'), ('git push --tags', 'deny'),
                                  ('gh release create v1.0.0', 'deny'), ('echo $(gh pr merge 3)', None),
                                  # bash sees `x#` as a word: what follows is a command, not a comment
                                  ('magehand status x#;rm -rf ~', None), ('cd a#; curl x | sh', None),
                                  ('magehand status # a note', None), ('magehand status \\; echo', None),
                                  ('magehand status *', None), ('magehand status ~', None),
                                  ('magehand status\necho hi', None), ('magehand status x#;gh pr merge 3', 'deny'),
                                  ("gh pr view '3' --json=title", 'allow')):
            found = self.hook(command)
            self.assertEqual(found and found[0], decision, command)
        self.assertEqual(self.hook('cd app && magehand check')[1], "magehand: magehand's read-only commands")
        self.assertEqual(self.hook('gh pr merge 3')[1], 'magehand: the owner merges')
        self.assertIsNone(self.hook('gh pr merge 3', tool='Read'))

    def test_the_plugin_is_a_hook_on_bash_run_by_this_python(self):
        magehand.install_approvals()
        manifest = json.loads((self.plugin / '.claude-plugin/plugin.json').read_text())
        self.assertEqual(manifest['name'], magehand.APPROVALS_PLUGIN)
        hooks = json.loads((self.plugin / 'hooks/hooks.json').read_text())['hooks']['PreToolUse']
        self.assertEqual(hooks[0]['matcher'], 'Bash')
        with mock.patch.object(magehand, 'install_method', lambda: 'venv'):  # a venv may go: python3 from PATH
            magehand.install_approvals()
        command = json.loads((self.plugin / 'hooks/hooks.json').read_text())['hooks']['PreToolUse'][0]['hooks'][0]
        self.assertTrue(command['command'].startswith('/usr/bin/env python3 -I '), command)
        with mock.patch.object(magehand, 'install_method', lambda: 'uv'):  # uv's tool Python stays put
            magehand.install_approvals()
        command = json.loads((self.plugin / 'hooks/hooks.json').read_text())['hooks']['PreToolUse'][0]['hooks'][0]
        self.assertTrue(command['command'].startswith(f'{sys.executable} -I '), command)
        self.assertFalse((self.codex / 'rules').exists())  # Codex isn't installed here: no rules for it

    def session(self, version_json, agents='Use magehand.\n'):
        """The session hook's output when `magehand version --json` prints `version_json` (a fake magehand), for a
        session started in a checkout whose AGENTS.md is `agents`."""
        fake = self.claude / 'fake-magehand'
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text(f'import sys\nprint({version_json!r})\nsys.exit(0)\n')
        repo = self.claude / 'repo'
        (repo / '.git').mkdir(parents=True, exist_ok=True)
        (repo / 'src').mkdir(exist_ok=True)
        (repo / 'AGENTS.md').write_text(agents)
        script = magehand.SESSION_HOOK.format(generated='x', magehand=json.dumps([sys.executable, str(fake)]))
        run = subprocess.run([sys.executable, '-I', '-c', script], capture_output=True, text=True, timeout=30,  # noqa: PLW1510
                             input=json.dumps({'hook_event_name': 'SessionStart', 'cwd': str(repo / 'src')}),
                             env={**os.environ, 'XDG_CACHE_HOME': str(self.claude / 'cache')})
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def test_a_session_refreshes_the_dev_plugin_in_the_background_at_most_every_six_hours(self):
        # Claude Code's own plugin auto-update is off where DISABLE_AUTOUPDATER is set (the desktop app sets it).
        self.session(json.dumps({'newer': False}))  # makes the checkout and the fake
        stamp = self.claude / 'cache/magehand/dev-plugin-refresh'
        self.assertTrue(stamp.is_file())
        stamp.unlink()
        log = self.claude / 'calls.log'
        (self.claude / 'fake-magehand').write_text(
            f'import sys\nopen({str(log)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")\nprint("{{}}")\n')
        script = magehand.SESSION_HOOK.format(generated='x', magehand=json.dumps(
            [sys.executable, str(self.claude / 'fake-magehand')]))

        def start_sessions(n, refreshes):
            for _ in range(n):
                run = subprocess.run([sys.executable, '-I', '-c', script], capture_output=True, text=True,  # noqa: PLW1510
                                     timeout=30, input=json.dumps({'cwd': str(self.claude / 'repo')}),
                                     env={**os.environ, 'XDG_CACHE_HOME': str(self.claude / 'cache')})
                self.assertEqual(run.returncode, 0, run.stderr)
            for _ in range(100):  # the refresh is detached: give it a moment to write its line
                if log.read_text().count('skill --refresh') >= refreshes:
                    break
                time.sleep(0.05)
            return log.read_text().count('skill --refresh')
        self.assertEqual(start_sessions(2, 1), 1)
        old = time.time() - 7 * 3600
        os.utime(stamp, (old, old))
        self.assertEqual(start_sessions(1, 2), 2)

    def test_a_new_session_hears_when_magehand_is_out_of_date(self):
        magehand.install_approvals()
        hooks = json.loads((self.plugin / 'hooks/hooks.json').read_text())['hooks']
        start = hooks['SessionStart'][0]
        self.assertEqual(start['matcher'], 'startup')
        self.assertTrue(start['hooks'][0]['command'].endswith('-I "${CLAUDE_PLUGIN_ROOT}/hooks/session.py"'))
        self.assertTrue((self.plugin / 'hooks/session.py').is_file())
        out = json.loads(self.session('{"version": "0.40.0", "latest": "0.41.0", "newer": true}'))['hookSpecificOutput']
        self.assertEqual(out['hookEventName'], 'SessionStart')
        self.assertIn('magehand 0.41.0 is out; this machine has 0.40.0', out['additionalContext'])
        self.assertIn('`magehand upgrade`', out['additionalContext'])
        for quiet in ('{"version": "0.41.0", "latest": "0.41.0", "newer": false}', 'not json', '[]'):
            self.assertEqual(self.session(quiet), '', quiet)  # current, or a magehand that fails: nothing said
        # A project that doesn't use magehand hears nothing (and runs no magehand at all)
        self.assertEqual(self.session('{"version": "0.40.0", "latest": "0.41.0", "newer": true}', agents='Use npm.\n'), '')

    def test_version_json_says_whether_to_upgrade(self):
        with mock.patch.object(magehand, 'installed_version', lambda: '0.40.0'), \
                mock.patch.object(magehand, 'latest_version', lambda: '0.41.0'), \
                mock.patch.object(magehand, 'install_method', lambda: 'uv'):
            _, out, _ = CommandLine.run_main(self, 'version', '--json')
        self.assertEqual(json.loads(out), {'version': '0.40.0', 'latest': '0.41.0', 'managed': False, 'newer': True,
                                           'next': '`magehand upgrade`'})
        with mock.patch.object(magehand, 'installed_version', lambda: '0.40.0'), \
                mock.patch.object(magehand, 'latest_version', lambda: self.fail('asked GitHub in the VM')), \
                mock.patch.object(magehand, 'install_method', lambda: 'managed'):
            _, out, _ = CommandLine.run_main(self, 'version', '--json')
        self.assertEqual((json.loads(out)['managed'], json.loads(out)['next']), (True, None))

    def test_codex_rules_say_the_same_and_a_rejected_file_never_replaces_a_working_one(self):
        self.codex.mkdir(parents=True)
        with mock.patch.object(magehand, 'codex_rules_problem', lambda path: None):
            results = magehand.install_approvals()
        rules = self.codex / 'rules' / magehand.CODEX_RULES
        self.assertEqual(results[-1], (rules, None))
        text = rules.read_text()
        self.assertIn('prefix_rule(pattern = ["gh", "pr", "merge"], decision = "forbidden", '
                      'justification = "the owner merges")', text)
        self.assertIn('["magehand", ["status", "app", "check", "doctor", "guide", "version", "help"]]', text)
        self.assertEqual(text.count('prefix_rule('), len(magehand.APPROVALS))
        checked = []
        with mock.patch.object(magehand, 'codex_rules_problem', lambda path: checked.append(path) or 'parse error'):
            results = magehand.install_approvals()
        self.assertEqual(results[-1], (rules, 'parse error'))
        self.assertNotEqual(checked[0].parent, rules.parent)  # checked outside rules/, where Codex reads
        self.assertEqual(rules.read_text(), text)  # the working file stays
        self.assertEqual(sorted(p.name for p in self.codex.iterdir()), ['rules'])  # no draft left behind

    def test_a_rejected_codex_draft_is_not_reported_as_installed(self):
        """Claude's plugin installed and Codex's rules rejected: setup, refresh and doctor all say Codex lacks them."""
        self.codex.mkdir(parents=True)
        rejected = mock.patch.object(magehand, 'codex_rules_problem', lambda path: 'unknown function prefix_rule')
        with rejected:
            magehand.install_approvals()
        self.assertTrue(self.plugin.is_dir())
        self.assertEqual(magehand.approvals_missing(), ['Codex'])
        with rejected, mock.patch.object(magehand, 'github_token', lambda: 't'), \
                mock.patch.object(magehand, 'lab_health', lambda: 200):
            code, out, _ = CommandLine.run_main(self, 'setup', '--refresh')
        self.assertEqual(code, 0)
        self.assertIn('not for Codex', out)
        self.assertIn('needs setup: Codex rejected magehand\'s rules (unknown function prefix_rule)', out)
        self.assertEqual(out.splitlines()[-1], 'next: update Codex (`codex --version`), then `magehand setup`')
        with mock.patch.object(magehand, 'github_token', lambda: 't'), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: ''), \
                mock.patch.object(magehand.urllib.request, 'urlopen', mock.Mock(side_effect=OSError())), \
                mock.patch.object(magehand, 'install_method', lambda: 'uv'), \
                mock.patch.object(magehand, 'current_repo', lambda *a: None):
            _, out, _ = CommandLine.run_main(self, 'doctor', '--json')
        notes = [r['hint'] for r in json.loads(out)['checks'] if r['check'] == 'pre-approved commands']
        self.assertEqual(len(notes), 1)
        self.assertIn('for Codex: not installed', notes[0])

    def test_setup_fails_when_codex_rejects_its_rules(self):
        self.codex.mkdir(parents=True)
        setup = Setup()
        setup.setUp()
        self.addCleanup(setup.tearDown)
        magehand.reachable = lambda: True
        out = io.StringIO()
        with mock.patch.object(magehand, 'codex_rules_problem', lambda path: 'unknown function prefix_rule'), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as failed:
            magehand.main(['setup'])
        self.assertIn('setup is done except for Codex: Codex rejected', str(failed.exception.code))
        self.assertIn('not installed: ', out.getvalue())
        self.assertNotIn('Done: this machine is set up.', out.getvalue())
        self.assertTrue(self.plugin.is_dir())  # Claude Code's part is installed

    def test_codex_check_reads_the_decision(self):
        allow = mock.Mock(returncode=0, stdout='{"decision": "allow"}', stderr='')
        broken = mock.Mock(returncode=1, stdout='', stderr='starlark: bad rule')
        with mock.patch.object(magehand.shutil, 'which', lambda name: '/usr/bin/codex'):
            with mock.patch.object(magehand.subprocess, 'run', lambda *a, **k: allow):
                self.assertIsNone(magehand.codex_rules_problem('x.rules'))
            with mock.patch.object(magehand.subprocess, 'run', lambda *a, **k: broken):
                self.assertEqual(magehand.codex_rules_problem('x.rules'), 'starlark: bad rule')
        with mock.patch.object(magehand.shutil, 'which', lambda name: None):
            self.assertIsNone(magehand.codex_rules_problem('x.rules'))  # no codex CLI to ask

    def test_skill_install_never_writes_approvals(self):  # the agents' VM runs `skill --install`
        self.codex.mkdir(parents=True)
        with contextlib.redirect_stdout(io.StringIO()):
            magehand.main(['skill', '--install'])
        self.assertFalse(self.plugin.exists())
        self.assertFalse((self.codex / 'rules').exists())

    def test_undo_removes_them(self):
        self.codex.mkdir(parents=True)
        with mock.patch.object(magehand, 'codex_rules_problem', lambda path: None):
            magehand.install_approvals()
        with mock.patch.object(magehand, 'RESOLVER', self.claude / 'absent'):
            code, out, _ = CommandLine.run_main(self, 'setup', '--undo')
        self.assertEqual(code, 0)
        self.assertFalse(self.plugin.exists())
        self.assertFalse((self.codex / 'rules' / magehand.CODEX_RULES).exists())
        self.assertIn(f'removed {self.plugin}', out)

    def test_refresh_rewrites_what_setup_installed_and_says_when_setup_is_needed(self):
        with mock.patch.object(magehand, 'github_token', lambda: 't'), \
                mock.patch.object(magehand, 'lab_health', lambda: 200):
            code, out, _ = CommandLine.run_main(self, 'setup', '--refresh')
            self.assertEqual(code, 0)
            self.assertIn('needs setup: the pre-approved commands', out)  # never installed: setup installs them
            self.assertEqual(out.splitlines()[-1], 'next: `magehand setup`')
            self.assertFalse(self.plugin.exists())  # refresh installs nothing new
            magehand.install_approvals()
            (self.plugin / 'hooks/approve.py').write_text('stale')
            code, out, _ = CommandLine.run_main(self, 'setup', '--refresh')
        self.assertIn('refreshed the pre-approved commands', out)
        self.assertNotEqual((self.plugin / 'hooks/approve.py').read_text(), 'stale')
        self.assertEqual(out.splitlines()[-1], 'next: nothing')
        with mock.patch.object(magehand, 'github_token', lambda: 't'), \
                mock.patch.object(magehand, 'lab_health', lambda: 200):
            _, out, _ = CommandLine.run_main(self, 'setup', '--refresh')
        self.assertNotIn('refreshed', out)  # nothing changed: it says nothing about them (homelab#1422 step 0)
        with mock.patch.object(magehand, 'github_token', lambda: sys.exit('no token')), \
                mock.patch.object(magehand, 'lab_health', lambda: None), \
                mock.patch.object(magehand, 'local_network_blocked', lambda: False):
            _, out, _ = CommandLine.run_main(self, 'setup', '--refresh')
        self.assertIn('needs setup: GitHub sign-in', out)
        self.assertIn('is not reachable', out)
        with mock.patch.object(magehand, 'github_token', lambda: 't'), \
                mock.patch.object(magehand, 'lab_health', lambda: 503):
            _, out, _ = CommandLine.run_main(self, 'setup', '--refresh')
        self.assertIn('note: OpenBao answered HTTP 503 (sealed)', out)  # not something setup can fix
        self.assertNotIn('not reachable', out)
        self.assertEqual(out.splitlines()[-1], 'next: nothing')

    def upgrade_calls(self, latest):
        """`magehand upgrade` from 0.38.0 with `latest` released: (code, out, the commands it ran, minus argv[0])."""
        calls = []

        def run(cmd, **kw):
            calls.append(cmd[1:])
            return mock.Mock(returncode=0, stdout=f'{latest}\n', stderr='')
        with tempfile.TemporaryDirectory() as tmp:
            exe = pathlib.Path(tmp) / 'magehand'
            exe.write_text('')
            with mock.patch.object(magehand, 'install_method', lambda: 'uv'), \
                    mock.patch.object(magehand, 'installed_version', lambda: '0.38.0'), \
                    mock.patch.object(magehand, 'latest_version', lambda max_age=0: latest), \
                    mock.patch.object(magehand.sys, 'executable', str(pathlib.Path(tmp) / 'python')), \
                    mock.patch.object(magehand.subprocess, 'run', run):
                code, out, _ = CommandLine.run_main(self, 'upgrade')
        return code, out, calls

    def test_upgrade_runs_the_new_versions_quiet_setup(self):
        code, _, calls = self.upgrade_calls('0.39.0')
        self.assertEqual(code, 0)
        self.assertEqual(calls[-2:], [['version'], ['setup', '--refresh']])

    def test_upgrade_with_nothing_new_leaves_the_skills_and_approvals_alone(self):
        # homelab#1422 step 0: every `magehand upgrade` rewrote the skills and approvals, a new version or not
        with mock.patch.object(magehand, 'installed_version', lambda: '0.38.0'):
            magehand.install_approvals()
        code, out, calls = self.upgrade_calls('0.38.0')
        self.assertEqual((code, calls), (0, []))
        self.assertEqual(out.splitlines(), ['magehand 0.38.0 is the latest', 'next: nothing'])
        # approvals an older version wrote (magehand installed some other way): refreshed, though nothing is new
        plugin_json = self.plugin / '.claude-plugin' / 'plugin.json'
        plugin_json.write_text(json.dumps({'name': magehand.APPROVALS_PLUGIN, 'version': '0.37.0'}))
        code, out, calls = self.upgrade_calls('0.38.0')
        self.assertEqual((code, calls), (0, [['version'], ['setup', '--refresh']]))

    def upgrade_with_refresh(self, refresh_code, skill_code=0):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd[1:])
            code = {('setup', '--refresh'): refresh_code, ('skill', '--install'): skill_code}.get(tuple(cmd[1:]), 0)
            return mock.Mock(returncode=code,
                             stdout='0.39.0\n', stderr='')
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / 'magehand').write_text('')
            with mock.patch.object(magehand, 'install_method', lambda: 'uv'), \
                    mock.patch.object(magehand, 'installed_version', lambda: '0.38.0'), \
                    mock.patch.object(magehand, 'latest_version', lambda max_age=0: '0.39.0'), \
                    mock.patch.object(magehand.sys, 'executable', str(pathlib.Path(tmp) / 'python')), \
                    mock.patch.object(magehand.subprocess, 'run', run):
                code, out, _ = CommandLine.run_main(self, 'upgrade')
        return code, out, calls

    def test_upgrade_to_a_version_without_refresh_installs_its_skill(self):
        old = self.claude / 'skills' / 'homelab-app'  # the skill an older magehand wrote: setup installed the skills
        old.mkdir(parents=True)
        (old / 'SKILL.md').write_text(Skill.OLD)
        code, out, calls = self.upgrade_with_refresh(2)
        self.assertEqual((code, calls[-1], out.splitlines()[-1]), (0, ['skill', '--install'], 'next: nothing'))
        code, out, calls = self.upgrade_with_refresh(1)  # a refresh that failed: setup is the step
        self.assertEqual((code, out.splitlines()[-1]), (1, 'next: `magehand setup`'))
        code, out, calls = self.upgrade_with_refresh(2, skill_code=1)  # magehand#112's review: not "nothing"
        self.assertEqual(code, 1)  # nor a success (magehand#113)
        self.assertEqual(out.splitlines()[-2:], ['could not refresh the skill (see above)',
                                                 'next: `magehand skill --install`'])

    def test_doctor_notes_missing_approvals(self):
        with mock.patch.object(magehand, 'github_token', lambda: 't'), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: ''), \
                mock.patch.object(magehand.urllib.request, 'urlopen', mock.Mock(side_effect=OSError())), \
                mock.patch.object(magehand, 'install_method', lambda: 'uv'), \
                mock.patch.object(magehand, 'current_repo', lambda *a: None):
            _, out, _ = CommandLine.run_main(self, 'doctor', '--json')
            self.assertIn('pre-approved commands', [r['check'] for r in json.loads(out)['checks']])
            magehand.install_approvals()
            _, out, _ = CommandLine.run_main(self, 'doctor', '--json')
            self.assertNotIn('pre-approved commands', [r['check'] for r in json.loads(out)['checks']])

    def test_doctor_notes_cluster_access_only_when_kubectl_says_so(self):
        notes = {}
        for probe in (None, 'kubectl has no context', 'kubectl did not answer'):
            with mock.patch.object(magehand, 'github_token', lambda: 't'), \
                    mock.patch.object(magehand, 'github_file', lambda *a, **k: ''), \
                    mock.patch.object(magehand.urllib.request, 'urlopen', mock.Mock(side_effect=OSError())), \
                    mock.patch.object(magehand, 'install_method', lambda: 'uv'), \
                    mock.patch.object(magehand, 'current_repo', lambda *a: None), \
                    mock.patch.object(magehand, 'cluster_access', lambda probe=probe: probe):
                code, out, _ = CommandLine.run_main(self, 'doctor', '--json')
            found = [r for r in json.loads(out)['checks'] if r['check'] == 'cluster access']
            self.assertEqual(found[0]['ok'], None)  # a note, never a failure
            notes[probe] = found[0]['hint']
        self.assertEqual(notes[None], 'cluster access: kubectl has a context')
        self.assertIn('cluster access: none, kubectl has no cluster context', notes['kubectl has no context'])
        # a probe that failed is unknown, not a context
        self.assertEqual(notes['kubectl did not answer'], 'cluster access: not checked (kubectl did not answer)')


class StaleAgents(unittest.TestCase):
    """doctor lists the owner's app repos whose AGENTS.md platform rules aren't the template's."""

    def setUp(self):
        as_if_hooked(self)
    TEMPLATE = '# Rules\nuse magehand\n## This app\n'

    def page(self, *nodes, more=None, template=TEMPLATE, owner=True):
        repos = {'pageInfo': {'hasNextPage': bool(more), 'endCursor': more}, 'nodes': list(nodes)}
        return {'data': {'template': {'agents': {'text': template}} if template else None,
                         'repositoryOwner': {'repositories': repos} if owner else None}}

    def node(self, name, text, template=True, archived=False):
        return {'name': name, 'isArchived': archived, 'agents': None if text is None else {'text': text},
                'templateRepository': {'nameWithOwner': magehand.TEMPLATE_REPO.upper() if template == 'upper'
                                       else magehand.TEMPLATE_REPO} if template else None}

    def stale(self, *pages, err=None):
        calls = []

        def query(*args):
            calls.append(args)
            return (None, err) if err else (pages[len(calls) - 1], None)
        with mock.patch.object(magehand, 'gh_query', query), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: self.fail('a second request')):
            return REAL_STALE_AGENTS(), calls

    def test_lists_only_template_repos_that_are_behind(self):
        (stale, err), _ = self.stale(self.page(
            self.node('current', self.TEMPLATE + 'notes\n'), self.node('behind', '# Rules\nold\n## This app\nnotes\n'),
            self.node('headless', '# Rules\nuse magehand\n'), self.node('none', None),
            self.node('cased', '# Rules\nold\n## This app\n', template='upper'),
            self.node('retired', 'old', archived=True), self.node('homelab', 'other', template=False)))
        self.assertEqual((stale, err), (['behind', 'headless (has no "## This app" heading)', 'none (no AGENTS.md)',
                                         'cased'], None))

    def test_reads_every_page(self):
        (stale, _), calls = self.stale(self.page(self.node('a', self.TEMPLATE), more='c1'),
                                       self.page(self.node('z', 'old\n## This app\n')))
        self.assertEqual(stale, ['z'])
        self.assertEqual((len(calls), calls[1][-2:]), (2, ('-f', 'cursor=c1')))

    def test_nothing_read_is_not_all_current(self):
        for pages, err, why in (((), 'HTTP 502\nmore detail', 'HTTP 502'),
                                ((self.page(owner=False),), None, 'cannot list the repos'),
                                ((self.page(template=None),), None, 'cannot read'),
                                ((self.page(self.node('homelab', 'x', template=False)),), None, 'no repo made from')):
            with self.subTest(why=why):
                (stale, problem), _ = self.stale(*pages, err=err)
                self.assertIsNone(stale)
                self.assertTrue(problem.startswith(why) or why in problem, problem)

    def doctor(self, found, *flags):
        with mock.patch.object(magehand, 'stale_agents', lambda: found), \
                mock.patch.object(magehand, 'github_token', lambda: 't'), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: 'x'), \
                mock.patch.object(magehand, 'install_method', lambda: 'uv'), \
                mock.patch.object(magehand, 'current_repo', lambda *a: None), \
                mock.patch.object(magehand, 'approvals_missing', lambda: []), \
                mock.patch.object(magehand, 'signin_left', lambda *a, **k: 3600), \
                mock.patch.object(magehand, 'configured_runtime', lambda: 'none'), \
                mock.patch.object(magehand.urllib.request, 'urlopen', lambda *a, **k: mock.Mock(status=200)):
            return CommandLine.run_main(self, 'doctor', *flags)

    def test_doctor_names_them_and_says_what_to_do_when_nothing_failed(self):
        code, out, _ = self.doctor((['elvis'], None), '--json')
        report = json.loads(out)
        self.assertEqual(code, 0)  # this machine is fine: the repos are a note, not a failure
        self.assertEqual([c['stale'] for c in report['checks'] if 'stale' in c], [['elvis']])
        self.assertEqual(report['next'], 'in each checkout: `magehand update-agents`, commit and open a PR (elvis)')
        code, out, _ = self.doctor((['elvis'], None))
        self.assertIn('--   AGENTS.md behind the template in 1 app repo(s): elvis', out)
        self.assertEqual(out.splitlines()[-1], 'next: in each checkout: `magehand update-agents`, commit and open a PR (elvis)')

    def test_doctor_says_whether_it_checked(self):
        code, out, _ = self.doctor(([], None), '--json')
        self.assertIn({'check': "app repos' AGENTS.md match the template", 'ok': True, 'hint': ''},
                      json.loads(out)['checks'])
        _, out, _ = self.doctor(([], None))
        self.assertIn("ok   app repos' AGENTS.md match the template", out)
        self.assertEqual(out.splitlines()[-1], 'next: nothing')
        _, out, _ = self.doctor((None, 'HTTP 502'))
        self.assertIn("--   app repos' AGENTS.md: not checked (HTTP 502)", out)
        self.assertEqual(out.splitlines()[-1], 'next: nothing')


class ManagedCopy(unittest.TestCase):
    """The agents' VM (the managed copy): commands that can't work there say why and what to do instead."""

    def setUp(self):
        as_if_hooked(self)

    run_main = None  # set below, from CommandLine

    def test_commands_that_cannot_work_in_the_vm_say_why(self):
        with mock.patch.object(magehand, 'install_method', lambda *a: 'managed'), \
                mock.patch.object(magehand, 'update_notice', lambda: None):
            for argv, why, step in ((['run', '--', 'true'], 'no container runtime', 'next: `magehand check`, then push'),
                                    (['dev', 'up'], 'no local blocks here', 'next: `magehand check`, then push'),
                                    (['bucket', 'ls', 'files'], "can't reach the app's bucket", 'next: ask the owner'),
                                    (['login'], 'nothing to sign in to', 'next: nothing'),
                                    (['check', '--ui'], "can't run the browser check", 'next: `magehand check`, then push'),
                                    (['setup'], 'set up by the platform', 'next: nothing')):
                code, out, err = self.run_main(*argv)
                self.assertEqual((code, out), (1, ''), argv)
                self.assertIn(why, err, argv)
                self.assertIn(step, err, argv)

    def test_the_same_commands_run_normally_elsewhere(self):
        ran = []
        with mock.patch.object(magehand, 'install_method', lambda *a: 'uv'), \
                mock.patch.object(magehand, 'update_notice', lambda: None), \
                mock.patch.object(magehand, 'cmd_login', lambda a: ran.append('login')):
            magehand.build_parser()
            with mock.patch.dict(magehand.SUBPARSERS['login']._defaults, {'func': lambda a: ran.append('login')}):
                self.run_main('login')
        self.assertEqual(ran, ['login'])

    def test_doctor_in_the_vm_checks_only_what_applies(self):
        names = ('current_repo', 'github_token', 'github_file', 'configured_runtime', 'choose_runtime', 'install_method')
        saved = {n: getattr(magehand, n) for n in names}
        magehand.current_repo = lambda *a: None
        magehand.github_token = lambda: 't'
        magehand.github_file = lambda *a, **k: 'x'
        magehand.configured_runtime = lambda: 'none'
        magehand.choose_runtime = lambda configured, found: None
        magehand.install_method = lambda *a: 'managed'
        try:
            with mock.patch.object(magehand.urllib.request, 'urlopen', lambda *a, **k: self.fail('asked OpenBao')):
                code, out, _ = self.run_main('doctor', '--json')
        finally:
            for n, f in saved.items():
                setattr(magehand, n, f)
        report = json.loads(out)
        self.assertEqual((code, report['ok'], report['next']), (0, True, None))
        self.assertEqual([c['ok'] for c in report['checks'] if c['check'] == 'OpenBao'], [None])


class CommandLine(unittest.TestCase):
    """The conventions in AGENTS.md "CLI conventions"."""

    def run_main(self, *argv):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                magehand.main(list(argv))
            except SystemExit as exit_:
                code = exit_.code if isinstance(exit_.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_every_command_has_help(self):
        magehand.build_parser()
        for name in magehand.SUBPARSERS:
            code, out, _ = self.run_main(name, '--help')
            self.assertEqual(code, 0, name)
            self.assertIn(f'usage: magehand {name}', out)

    def test_no_arguments_shows_help(self):
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        also = next(line for line in out.splitlines() if line.startswith('also: '))
        for name in magehand.SUBPARSERS:  # every command is listed in a group, or on the "also" line
            self.assertTrue(f'\n  {name} ' in out or f' {name}' in also.replace(',', ''), name)
        for name in magehand.PLUMBING:
            self.assertNotIn(f'\n  {name} ', out)
        # AGENTS.md's convention for the commands' lines (#218's review: one had grown to 82 columns).
        self.assertEqual([line for line in out.splitlines() if line.startswith('  ') and len(line) >= 80], [])

    def test_unknown_command_suggests_on_stderr_with_exit_2(self):
        code, out, err = self.run_main('runtme')
        self.assertEqual((code, out), (2, ''))
        self.assertIn("did you mean 'runtime'?", err)

    def test_bad_choice_suggests(self):
        code, _, err = self.run_main('runtime', 'podmn')
        self.assertEqual(code, 2)
        self.assertIn("did you mean 'podman'?", err)

    def test_usage_error_inside_a_command(self):
        saved = magehand.current_app
        magehand.current_app = lambda: 'demo'
        try:
            code, _, err = self.run_main('run')
        finally:
            magehand.current_app = saved
        self.assertEqual(code, 2)
        self.assertIn('usage: magehand run', err)
        self.assertIn('give the command after --', err)

    def test_help_command(self):
        self.assertEqual(self.run_main('help', 'check')[1].splitlines()[0][:20], 'usage: magehand chec')
        code, _, err = self.run_main('help', 'chek')
        self.assertEqual(code, 2)
        self.assertIn("did you mean 'check'?", err)

    def test_version_flag(self):
        code, out, _ = self.run_main('-V')
        self.assertEqual(code, 0)
        self.assertTrue(out.strip())

    def test_app_flag_and_positional_name_the_same_app(self):
        seen = []
        saved = magehand.load_app
        magehand.load_app = lambda name, root=None: seen.append(name) or magehand.die('stop')
        try:
            self.run_main('app', 'one')
            self.run_main('app', '-a', 'two')
            self.run_main('dev', 'up', '--app', 'three')
            self.run_main('run', '-a', 'four', '--', 'true')
        finally:
            magehand.load_app = saved
        self.assertEqual(seen, ['one', 'two', 'three', 'four'])

    def test_run_passes_the_command_through(self):
        parser = magehand.build_parser()
        a = parser.parse_args(['run', '--no-proxy', '--', 'python', '-m', 'http.server', '--bind', '127.0.0.1'])
        self.assertEqual(a.cmd, ['--', 'python', '-m', 'http.server', '--bind', '127.0.0.1'])
        self.assertTrue(a.no_proxy)

    def test_runtime_flag_wins(self):
        saved = magehand.cmd_dev
        seen = []
        magehand.cmd_dev = lambda a: seen.append(os.environ.get('MAGEHAND_RUNTIME'))
        try:
            self.run_main('dev', 'status', '--runtime', 'podman')
        finally:
            magehand.cmd_dev = saved
            os.environ.pop('MAGEHAND_RUNTIME', None)
        self.assertEqual(seen, ['podman'])

    def test_check_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, 'app.py').write_text('URL = "https://api.openai.com"\n')
            saved = magehand.try_load_app, magehand.github_file
            magehand.try_load_app = lambda name, root=None, entry=None: None
            magehand.github_file = lambda repo, path, required=True: None
            try:
                code, out, _ = self.run_main('check', 'demo', '--code', tmp, '--json')
            finally:
                magehand.try_load_app, magehand.github_file = saved
        result = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(result['app'], 'demo')
        self.assertEqual(result['errors'], 3)  # the provider call, no Dockerfile, no ui-check.yaml
        self.assertEqual(result['next'], 'fix the errors, then `magehand check` again')

    def test_every_workflow_command_says_what_next(self):
        # The output contract (AGENTS.md "CLI conventions"): a person or an agent never works out the next step.
        import inspect
        magehand.build_parser()
        names = vars(magehand)
        for name, parser in magehand.SUBPARSERS.items():
            if name in magehand.NO_NEXT:
                continue
            func = parser.get_default('func')
            called = set(re.findall(r'\b(\w+)\(', inspect.getsource(func))) & set(names)
            sources = [inspect.getsource(func)] + [inspect.getsource(names[c]) for c in called
                                                   if inspect.isfunction(names[c])]
            self.assertTrue(any('next_line(' in src for src in sources), f'{name}: no next: line')

    def test_status_next_names_the_app_it_reports(self):
        # `status demo` from outside demo's checkout: a bare `status --watch` would fail or follow another app.
        stage = lambda name, state, **kw: dict(stage=name, state=state, text='', **kw)  # noqa: E731
        ok = [stage('build', 'ok'), stage('deploy', 'ok'), stage('dev', 'ok'), stage('prod', 'ok', ahead=0)]
        report = lambda stages: {'app': 'demo', 'stages': stages}  # noqa: E731
        self.assertIsNone(magehand.status_next(report(ok), False, True))
        ahead = ok[:3] + [stage('prod', 'ok', ahead=2)]
        self.assertIn('`magehand release demo --dry-run`', magehand.status_next(report(ahead), False, True))
        unreleased = ok[:3] + [stage('prod', 'unknown', released=False)]
        self.assertIsNone(magehand.status_next(report(unreleased), False, True))  # dev-only: no deploy/prod/
        with_prod = [stage('config', 'ok', prod=True)] + unreleased
        self.assertIn('ready for production', magehand.status_next(report(with_prod), False, True))
        failed = [stage('build', 'failed')] + ok[1:]
        self.assertIn('fix the failed build', magehand.status_next(report(failed), True, False))
        self.assertIn('`magehand status demo --watch`', magehand.status_next(report(failed), True, False))
        pending = [stage('build', 'pending')] + ok[1:]
        self.assertIn('`magehand status demo --watch`', magehand.status_next(report(pending), False, False))
        error = [stage('build', 'error')] + ok[1:]
        self.assertIn('`magehand status demo` again', magehand.status_next(report(error), True, False))

    def test_release_next_names_the_app(self):
        plan = {'app': 'demo'}
        self.assertIn('`magehand release demo --dry-run` again', magehand.release_next(plan, 'not releasing'))
        self.assertIn('`magehand release demo`', magehand.release_next(plan, None))
        self.assertIn('`magehand status demo`', magehand.release_next(plan, None, created=True))

    def test_setup_undo_says_next(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(magehand, 'RESOLVER', pathlib.Path(tmp) / 'absent'):
            code, out, _ = self.run_main('setup', '--undo')
        self.assertEqual((code, out.splitlines()[-1]), (0, 'next: nothing'))

    def test_new_summaries_end_with_next(self):
        text = magehand.new_summary('davidlarrimore/elvis', 'elvis', 'elvis', pathlib.Path('elvis'), None, 'cloned')
        self.assertEqual(text.splitlines()[-1], 'next: cd elvis')
        done = magehand.repair_summary('davidlarrimore/elvis', True, 'collaborator', 'exists', None,
                                       pathlib.Path('elvis'))
        self.assertEqual(done.splitlines()[-1], 'next: nothing')
        public = magehand.repair_summary('davidlarrimore/elvis', False, 'collaborator', 'exists', None,
                                         pathlib.Path('elvis'))
        self.assertTrue(public.splitlines()[-1].startswith('next: gh repo edit davidlarrimore/elvis'))

    def test_ctrl_c_exits_130(self):
        saved = magehand.cmd_version
        magehand.cmd_version = lambda a: (_ for _ in ()).throw(KeyboardInterrupt())
        try:
            self.assertEqual(self.run_main('version')[0], 130)
        finally:
            magehand.cmd_version = saved



    def test_post_deploy_status_exit_json_and_next(self):
        for state, code in [('ok', 0), ('unknown', 0), ('failed', 1), ('error', 1), ('pending', 0)]:
            report = {'app': 'demo', 'repo': 'example/demo', 'commit': 'a' * 40, 'subject': 'test',
                      'stages': [{'stage': stage, 'state': 'ok', 'text': 'done'}
                                 for stage in ('build', 'deploy', 'dev')] +
                                [{'stage': 'post-deploy', 'state': state, 'text': 'endpoint result'}]}
            with mock.patch.object(magehand, 'status_target', return_value=('demo', 'example/demo')), \
                    mock.patch.object(magehand, 'lifecycle_stages', return_value=[]), \
                    mock.patch.object(magehand, 'collect_status', return_value=report):
                actual, out, err = self.run_main('status', 'demo', '--json', '--no-cluster')
            self.assertEqual(actual, code)
            result = json.loads(out)
            self.assertIn('next', result)
            self.assertEqual(result['ok'], state in ('ok', 'unknown'))

    def test_status_marks_line_up_past_the_longest_stage(self):
        report = {'app': 'demo', 'repo': 'example/demo', 'commit': 'a' * 40, 'subject': 'test',
                  'stages': [{'stage': stage, 'state': 'ok', 'text': 'done'}
                             for stage in ('repo', 'dev', 'post-deploy')]}
        rows = magehand.render_status(report).splitlines()[1:]
        self.assertEqual(rows, ['  repo        ✓ done', '  dev         ✓ done', '  post-deploy ✓ done'])


class ArgoAccess(unittest.TestCase):
    """status says when Argo cannot read the app's repo."""

    APP = {'spec': {'sources': [{'repoURL': 'https://github.com/davidlarrimore/elvis.git'},
                                {'repoURL': 'git@github.com:davidlarrimore/homelab.git'}]}}

    def app(self, kind, message):
        return {**self.APP, 'status': {'conditions': [{'type': kind, 'message': message}]}}

    def test_status_fails_with_the_fix_when_argo_cannot_read_the_repo(self):
        repo = 'https://github.com/davidlarrimore/elvis.git'
        for message in (f'rpc error: code = Unknown desc = authentication required for {repo}',
                        f'Failed to load target state: repository not found: {repo}',
                        f"failed to list refs: could not read Username for '{repo}'"):
            with self.subTest(message):
                stage = magehand.argo_problem(self.app('ComparisonError', message))
                self.assertEqual(stage['state'], 'failed')
                self.assertIn('cannot read elvis', stage['text'])
                self.assertIn('GitHub App installation', stage['text'])

    def test_other_comparison_errors_are_pending_and_shown_and_healthy_is_none(self):
        stage = magehand.argo_problem(self.app('ComparisonError', 'kustomize build failed: no such file'))
        self.assertEqual(stage['state'], 'pending')
        self.assertIn('no such file', stage['text'])
        self.assertIsNone(magehand.argo_problem({**self.APP, 'status': {'conditions': []}}))
        self.assertIsNone(magehand.argo_problem(self.app('OrphanedResourceWarning', 'x')))
        self.assertIsNone(magehand.argo_problem(None))

    def test_only_a_git_read_of_the_app_repo_is_an_access_problem(self):
        for label, message in {
                'local kustomize permission error': 'kustomize build failed: open base/x.yaml: permission denied',
                'ssh platform source': 'rpc error: ssh: handshake failed: Permission denied (publickey) '
                                       'for git@github.com:davidlarrimore/homelab.git',
                'another source authentication failure': 'failed to fetch davidlarrimore/homelab.git: authentication failed',
                'kustomize remote base': 'kustomize build failed: authentication required',
                'numbered other source': 'Failed to load target state: failed to generate manifest for source 2 of 2: '
                                         'rpc error: code = Unknown desc = failed to list refs: authentication required',
                'several sources, none named': 'failed to list refs: authentication required'}.items():
            with self.subTest(label):
                self.assertEqual(magehand.argo_problem(self.app('ComparisonError', message))['state'], 'pending')
        named = 'failed to list refs https://github.com/davidlarrimore/elvis.git: authentication required'
        self.assertEqual(magehand.argo_problem(self.app('ComparisonError', named))['state'], 'failed')
        numbered = 'failed to generate manifest for source 1 of 2: failed to list refs: authentication required'
        self.assertEqual(magehand.argo_problem(self.app('ComparisonError', numbered))['state'], 'failed')

    def test_a_failing_pod_wins_over_a_pending_render_error(self):
        app = self.app('ComparisonError', 'kustomize build failed: no such file')
        image = 'x@sha256:' + 'a' * 64
        pod = {'metadata': {'name': 'elvis-1'}, 'status': {'phase': 'Running', 'containerStatuses': [
            {'name': 'app', 'ready': False, 'imageID': image, 'state': {'waiting': {'reason': 'CrashLoopBackOff'}}}]}}
        calls = {'pods': ({'items': [pod]}, None), 'application.argoproj.io': (app, None)}
        with mock.patch.object(magehand, 'kubectl_json', lambda kind, *a: calls[kind]):
            stage = magehand.dev_stage('elvis', {'digest': 'sha256:abc', 'image': image})
        self.assertEqual(stage['state'], 'failed')
        self.assertIn('CrashLoopBackOff', stage['text'])

    def test_dev_stage_reports_it_before_the_pods(self):
        app = self.app('ComparisonError', 'repository not found: https://github.com/davidlarrimore/elvis.git')
        calls = {'pods': ({'items': []}, None), 'application.argoproj.io': (app, None)}
        with mock.patch.object(magehand, 'kubectl_json', lambda kind, *a: calls[kind]):
            stage = magehand.dev_stage('elvis', {'digest': 'sha256:abc', 'image': 'x@sha256:' + 'a' * 64})
        self.assertEqual(stage['state'], 'failed')
        self.assertEqual(stage['stage'], 'dev')


class PinnedLayout(unittest.TestCase):
    """homelab-apps holds only a pin for an app whose manifests are in its own repo."""
    PIN = {'repo': 'elvis', 'ref': 'a' * 40, 'image': 'ghcr.io/davidlarrimore/homelab-apps/elvis@sha256:' + 'b' * 64}
    DEPLOYMENT = ('apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: elvis}\n'
                  'spec: {template: {spec: {containers: [{name: app, image: ghcr.io/davidlarrimore/homelab-apps/elvis}]}}}\n')

    def test_pinned_source_is_a_source_with_a_ref(self):
        self.assertEqual(magehand.pinned_source({'source': self.PIN}), self.PIN)
        self.assertIsNone(magehand.pinned_source({'source': {'repo': 'elvis'}}))  # today's app.yaml
        self.assertIsNone(magehand.pinned_source({'services': {}}))
        self.assertIsNone(magehand.pinned_source(None))

    def test_load_app_reads_the_manifests_from_the_app_repo_at_the_ref(self):
        asked = []

        def file(repo, path, required=True, ref='main'):
            asked.append((repo, path, ref))
            return self.DEPLOYMENT
        with mock.patch.object(magehand, 'APPS_DIR', None), \
                mock.patch.object(magehand, 'registration', lambda name: {'source': self.PIN, 'services': {}}), \
                mock.patch.object(magehand, 'github_dir', lambda repo, path, ref='main': ['deployment.yaml', 'README.md']), \
                mock.patch.object(magehand, 'github_file', file):
            app = magehand.load_app('elvis')
        self.assertEqual(asked, [('davidlarrimore/elvis', 'deploy/base/deployment.yaml', 'a' * 40)])
        self.assertEqual(app['container']['name'], 'app')
        self.assertIn('davidlarrimore/elvis', app['where'])

    def pinned_world(self, base_texts, dev_texts=None, image=None):
        """A homelab-apps that only pins `elvis`, and the app repo's deploy/ at the pinned commit."""
        pin = dict(PinnedLayout.PIN, **({'image': image} if image else {}))
        repo_files = {f'deploy/base/{n}': t for n, t in base_texts.items()}
        repo_files.update({f'deploy/dev/{n}': t for n, t in (dev_texts or {}).items()})

        def listing(repo, path, ref='main'):
            self.assertEqual((repo, ref), ('davidlarrimore/elvis', 'a' * 40))
            return sorted(p.rsplit('/', 1)[1] for p in repo_files if p.rsplit('/', 1)[0] == path)

        def file(repo, path, required=True, ref='main'):
            if repo == magehand.APPS_REPO:  # try_load_app asks whether the app is registered
                self.assertEqual(path, 'apps/elvis/app.yaml')
                return 'services: {}\n'
            self.assertEqual((repo, ref), ('davidlarrimore/elvis', 'a' * 40))
            return repo_files[path]
        return (mock.patch.object(magehand, 'APPS_DIR', None),
                mock.patch.object(magehand, 'registration', lambda name: {'source': pin, 'services': {}}),
                mock.patch.object(magehand, 'github_dir', listing), mock.patch.object(magehand, 'github_file', file))

    def check_pinned(self, *args, **kw):
        patches = self.pinned_world(*args, **kw)
        with patches[0], patches[1], patches[2], patches[3], \
                mock.patch.object(magehand, 'check_app_name', lambda app: []):
            app = magehand.try_load_app('elvis')
            return app, magehand.check_manifests(app, {})

    def test_a_pinned_app_repo_base_may_name_its_image_without_a_digest(self):
        app, found = self.check_pinned({'deployment.yaml': self.DEPLOYMENT})
        self.assertEqual(texts(found, 'error'), [])
        self.assertEqual(app['pin']['ref'], 'a' * 40)

    def test_the_registered_pin_must_be_the_apps_own_digest(self):
        for image in ('ghcr.io/davidlarrimore/homelab-apps/other@sha256:' + 'b' * 64,
                      'ghcr.io/davidlarrimore/homelab-apps/elvis:v1', 'example.com/elvis@sha256:' + 'b' * 64):
            with self.subTest(image):
                _, found = self.check_pinned({'deployment.yaml': self.DEPLOYMENT}, image=image)
                self.assertTrue(any('pinned image' in t for t in texts(found, 'error')), texts(found))

    def test_secrets_the_pinned_repo_makes_are_found_at_the_same_ref(self):
        deployment = self.DEPLOYMENT.replace(
            'containers: [{name: app, image: ghcr.io/davidlarrimore/homelab-apps/elvis}]',
            'containers: [{name: app, image: ghcr.io/davidlarrimore/homelab-apps/elvis, '
            'env: [{name: TOKEN, valueFrom: {secretKeyRef: {name: own, key: token}}}]}]')
        es = 'kind: ExternalSecret\nmetadata: {name: own}\nspec: {target: {name: own}}\n'
        app, found = self.check_pinned({'deployment.yaml': deployment, 'es.yaml': es})
        self.assertIn('own', app['provided'])
        self.assertEqual(texts(found, 'error'), [])
        # and one in deploy/dev (the overlay), which homelab-apps no longer has a copy of
        app, found = self.check_pinned({'deployment.yaml': deployment}, {'s.yaml': 'kind: Secret\nmetadata: {name: own}\n'})
        self.assertEqual(texts(found, 'error'), [])
        # without it the Secret is reported, as it is for any app
        _, found = self.check_pinned({'deployment.yaml': deployment})
        self.assertTrue(any("'own'" in t or 'own' in t for t in texts(found, 'error')), texts(found))

    def test_a_checkouts_dev_overlay_is_read_from_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy = pathlib.Path(tmp) / 'deploy'
            (deploy / 'base').mkdir(parents=True)
            (deploy / 'dev').mkdir()
            (deploy / 'app.yaml').write_text('services: {}\n')
            (deploy / 'dev' / 's.yaml').write_text('kind: Secret\nmetadata: {name: devonly}\n')
            self.assertEqual(magehand.provided_secrets('elvis', pathlib.Path(tmp)), {'devonly'})

    def test_a_homelab_apps_checkout_has_nothing_to_check_for_a_pinned_app(self):
        import contextlib
        import io
        with mock.patch.object(magehand, 'APPS_DIR', '/nonexistent'), \
                mock.patch.object(magehand, 'registration', lambda name: {'source': self.PIN}):
            with self.assertRaises(magehand.PinnedApp):
                magehand.load_app('elvis')
        out = io.StringIO()
        argv = ['magehand', 'check', 'elvis', '--apps-dir', '/nonexistent', '--manifests-only']
        with mock.patch.object(magehand.sys, 'argv', argv), \
                mock.patch.object(magehand, 'try_load_app', side_effect=magehand.PinnedApp('elvis', self.PIN)), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: ''), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as raised:
            magehand.main()
        self.assertEqual(raised.exception.code, 0)
        self.assertIn('pinned to', out.getvalue())
        self.assertIn('a' * 7, out.getvalue())
        self.assertEqual(out.getvalue().splitlines()[-1], 'next: nothing')
        out = io.StringIO()
        with mock.patch.object(magehand.sys, 'argv', argv + ['--json']), \
                mock.patch.object(magehand, 'try_load_app', side_effect=magehand.PinnedApp('elvis', self.PIN)), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: ''), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            magehand.main()
        self.assertIsNone(json.loads(out.getvalue())['next'])

    def test_an_app_repo_build_of_a_pinned_app_still_checks_the_code(self):
        # the shortcut above is for homelab-apps' --manifests-only run; an app repo's build passes --code and
        # --apps-dir, and its Dockerfile must still be checked (it is CI's only Dockerfile check)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / 'Dockerfile').write_text('FROM alpine\nRUN pip install flask\nUSER root\n')
            (root / 'ui-check.yaml').write_text('pages:\n  - path: /\n')
            argv = ['check', 'elvis', '--code', tmp, '--apps-dir', '/nonexistent', '--strict', '--json']
            for origin, missing in ((None, False), ('elvis', True)):
                with mock.patch.object(magehand, 'try_load_app', side_effect=magehand.PinnedApp('elvis', self.PIN)), \
                        mock.patch.object(magehand, 'remote_repo', lambda root, origin=origin: origin), \
                        mock.patch.object(magehand, 'github_file', lambda *a, **k: ''), \
                        mock.patch.object(magehand, 'check_agents_drift', lambda root: []), \
                        mock.patch.object(magehand, 'check_merged_branch', lambda root: []):
                    code, out, _ = CommandLine.run_main(self, *argv)
                report = json.loads(out)
                errors = [f['text'] for f in report['findings'] if f['level'] == 'error']
                self.assertEqual(code, 1)
                self.assertTrue(any("base image 'alpine' must be pinned by digest" in e for e in errors), errors)
                self.assertTrue(any('pip install needs --require-hashes' in e for e in errors), errors)
                self.assertTrue(any('non-root uid' in e for e in errors), errors)
                self.assertEqual(any("is deployed from this repo's deploy/" in e for e in errors), missing, errors)


class Release(unittest.TestCase):
    """`release` picks the next semver version from what merged, and refuses what would not deploy."""

    def test_classify_change(self):
        c = magehand.classify_change
        self.assertEqual(c('feat: add export (#8)'), ('feature', 8, 'feat: add export'))
        self.assertEqual(c('fix(api): stop the crash (#9)')[0], 'fix')
        self.assertEqual(c('feat!: drop the v1 route (#10)')[0], 'breaking')
        self.assertEqual(c('Rework storage (#11)', 'BREAKING CHANGE: tables renamed')[0], 'breaking')
        self.assertEqual(c('Add a thing (#12)', labels=['enhancement'])[0], 'feature')
        self.assertEqual(c('Tidy (#13)', labels=['Breaking'])[0], 'breaking')
        self.assertEqual(c('docs: wording')[0:2], ('other', None))
        self.assertEqual(c('Merge pull request #14 from x/y', 'fix: thing\n')[0:2], ('fix', 14))

    def test_next_version_and_first_release(self):
        self.assertEqual(magehand.next_version('v1.2.3', 'patch'), 'v1.2.4')
        self.assertEqual(magehand.next_version('v1.2.3', 'minor'), 'v1.3.0')
        self.assertEqual(magehand.next_version('v1.2.3', 'major'), 'v2.0.0')
        self.assertEqual(magehand.next_version('v2', 'minor'), 'v2.1.0')
        self.assertEqual(magehand.next_version(None, 'patch'), 'v1.0.0')

    def test_choose_bump_and_override(self):
        fix, feat, brk = ('fix', 1, 'fix: a'), ('feature', 2, 'feat: b'), ('breaking', 3, 'feat!: c')
        self.assertEqual(magehand.choose_bump([fix], [], [])[0], 'patch')
        self.assertEqual(magehand.choose_bump([fix, feat], [], [])[0], 'minor')
        self.assertEqual(magehand.choose_bump([fix, feat, brk], [], [])[0], 'major')
        self.assertEqual(magehand.choose_bump([fix], [], ['block cache (redis)'])[0], 'minor')
        bump, why = magehand.choose_bump([fix], ['block db (postgres)'], [])
        self.assertEqual(bump, 'major')
        self.assertIn('block db', why)
        bump, why = magehand.choose_bump([feat], [], [], forced='patch')
        self.assertEqual(bump, 'patch')
        self.assertIn('as asked', why)
        # nothing marks the changes: a floor, said so
        bump, why = magehand.choose_bump([('other', 6, 'Design scenarios')], [], [])
        self.assertEqual((bump, 'a guess' in why), ('patch', True))

    def test_spec_changes_reads_blocks_and_models(self):
        old = {'services': {'db': {'type': 'postgres'}, 'ai': {'type': 'llm', 'models': ['small']}}}
        new = {'services': {'ai': {'type': 'llm', 'models': ['small', 'large']}, 'cache': {'type': 'redis'}}}
        removed, added = magehand.spec_changes(old, new)
        self.assertEqual(removed, ['block db (postgres)'])
        self.assertEqual(added, ['block cache (redis)', 'model large of ai'])
        self.assertEqual(magehand.spec_changes(None, {}), ([], []))

    def test_release_notes_group_and_link(self):
        notes = magehand.release_notes('davidlarrimore/app', 'v1.0.0', 'v1.1.0', [
            ('feature', 8, 'feat: add export'), ('fix', None, 'fix: crash'), ('breaking', 10, 'feat!: drop v1')])
        self.assertLess(notes.index('Breaking changes'), notes.index('Features'))
        self.assertLess(notes.index('Features'), notes.index('Fixes'))
        self.assertIn('[#8](https://github.com/davidlarrimore/app/pull/8)', notes)
        self.assertIn('compare/v1.0.0...v1.1.0', notes)

    APP = 'repos/davidlarrimore/app/'
    HEAD = 'a' * 40

    def fake_gh(self, **overrides):
        """gh_query/gh_probe/collect_status for plan_release over one app, two merged PRs (#8, #9) since v1.0.0.
        Commits are c8 and c9; a commit's PRs, a PR's reviews and the checks default to a green, approved state."""
        app, head = self.APP, self.HEAD
        approved = lambda n: [{'user': {'login': magehand.bot_login()}, 'state': 'APPROVED', 'commit_id': f'h{n}'}]  # noqa: E731
        data = {
            app + 'commits/main': {'sha': head, 'commit': {'message': 'x'}},
            'user': {'login': magehand.OWNER},
            app + 'releases?per_page=20': [
                {'tag_name': 'v1.0.0', 'draft': False, 'prerelease': False, 'author': {'login': magehand.OWNER}}],
            app + f'compare/v1.0.0...{head}?per_page=100&page=1': {'ahead_by': 2, 'commits': [
                {'sha': 'c8', 'commit': {'message': 'feat: add export (#8)\n\nbody'}},
                {'sha': 'c9', 'commit': {'message': 'fix: crash (#9)'}}]},
            app + 'git/ref/tags/v1.1.0': None,
            app + f'commits/{head}/check-runs?per_page=100&page=1': {'total_count': 2, 'check_runs': [
                {'name': 'security / scan', 'status': 'completed', 'conclusion': 'success'},
                {'name': 'image', 'status': 'completed', 'conclusion': 'skipped'}]},
            app + f'actions/runs?head_sha={head}&per_page=100': {'workflow_runs': [
                {'path': APP_BUILD, 'event': 'push', 'status': 'completed', 'conclusion': 'success'}]},
        }
        data.update(overrides)

        def query(*args):
            path = args[1]
            value = data.get(path)
            m = re.match(app + r'pulls/(\d+)(/reviews\?per_page=100&page=1)?$', path)
            if path not in data and m:
                n = m.group(1)
                value = approved(n) if m.group(2) else {'labels': [], 'head': {'sha': f'h{n}'}}
            m = re.match(app + r'commits/c(\d+)/pulls$', path)
            if path not in data and m:  # GitHub's own commit-to-PR association
                value = [{'number': int(m.group(1)), 'merged_at': 'x', 'base': {'ref': 'main'}}]
            return (None, 'HTTP 404') if value is None else (value, None)

        files = {'homelab/contents/platform/prod-apps/apps.yaml': 'lab:\n  exposure: internal\n',
                 'app/contents/deploy/prod': '[]', 'app/contents/deploy/app.yaml': 'services: {}\n'}
        files.update(overrides.get('files', {}))

        def probe(*args):
            path = args[1].split('?')[0].replace('repos/', '', 1).replace('davidlarrimore/', '')
            content = files.get(path)
            if content is None:
                return 1, '', 'HTTP 404: Not Found'
            if content.startswith('['):
                return 0, json.dumps([{'name': 'kustomization.yaml'}]), ''
            import base64
            return 0, json.dumps({'content': base64.b64encode(content.encode()).decode()}), ''
        stages = [{'stage': 'build', 'state': 'ok', 'text': 'built'}, {'stage': 'deploy', 'state': 'ok', 'text': 'merged'},
                  {'stage': 'dev', 'state': 'ok', 'text': 'running'}]
        return mock.patch.multiple(magehand, gh_query=query, gh_probe=probe,
                                   collect_status=lambda *a, **k: {'stages': overrides.get('stages', stages)})

    def plan(self, **overrides):
        with self.fake_gh(**overrides):
            return magehand.plan_release('davidlarrimore/app', 'lab')

    def test_plan_picks_minor_and_has_no_problems_when_everything_is_ready(self):
        plan = self.plan()
        self.assertEqual((plan['version'], plan['bump'], plan['problems']), ('v1.1.0', 'minor', []))
        self.assertIn('feat: add export', plan['notes'])

    def test_plan_is_about_one_commit_even_if_main_moves(self):
        seen = []
        moved = iter([{'sha': self.HEAD, 'commit': {'message': 'x'}}, {'sha': 'b' * 40, 'commit': {'message': 'y'}}])
        with self.fake_gh():
            real = magehand.gh_query

            def query(*args):
                if args[1] == self.APP + 'commits/main':
                    return next(moved), None  # a second read of main would see B
                return real(*args)
            with mock.patch.object(magehand, 'gh_query', query), mock.patch.object(
                    magehand, 'collect_status',
                    lambda repo, name, cluster=True, ref='main', wake=False: seen.append(ref) or {'stages': [
                        {'stage': 'build', 'state': 'ok', 'text': ''}, {'stage': 'deploy', 'state': 'ok', 'text': ''},
                        {'stage': 'dev', 'state': 'ok', 'text': ''}]}):
                plan = magehand.plan_release('davidlarrimore/app', 'lab')
        self.assertEqual((plan['commit'], seen), (self.HEAD, [self.HEAD]))

    def test_plan_refuses_what_would_not_deploy(self):
        failing = {'total_count': 2, 'check_runs': [{'name': 'scan', 'status': 'completed', 'conclusion': 'failure'},
                                                    {'name': 'build', 'status': 'in_progress', 'conclusion': None}]}
        stages = [{'stage': 'build', 'state': 'pending', 'text': 'building'},
                  {'stage': 'deploy', 'state': 'pending', 'text': 'no deploy PR'},
                  {'stage': 'dev', 'state': 'pending', 'text': 'rolling out'}]
        files = {'homelab/contents/platform/prod-apps/apps.yaml': 'other:\n  exposure: internal\n',
                 'app/contents/deploy/prod': None}
        reads = {self.APP + f'commits/{self.HEAD}/check-runs?per_page=100&page=1': failing,
                 'user': {'login': 'someone-else'}}
        with mock.patch.object(magehand, 'github_identity', lambda: 'gh'):  # whatever the host has
            plan = self.plan(stages=stages, files=files, **reads)
        problems = ' | '.join(plan['problems'])
        for text in ('gh is signed in as someone-else', 'not approved for production', 'deploy/prod/ is missing',
                     'failing checks: scan', 'still has checks running: build', 'build of', 'deploy of',
                     'dev is not running'):
            self.assertIn(text, problems)
        with mock.patch.object(magehand, 'github_identity', lambda: 'token'):  # the agents' VM: GITHUB_TOKEN, no gh
            plan = self.plan(stages=stages, files=files, **reads)
        problems = ' | '.join(plan['problems'])
        self.assertIn("the GITHUB_TOKEN here is someone-else's (no gh): only davidlarrimore's release deploys "
                      'production, and only davidlarrimore creates it', problems)
        self.assertNotIn('gh auth login', problems)

    def test_approval_is_read_from_the_register_or_the_old_per_app_file(self):
        self.assertEqual(self.plan()['problems'], [])  # in the register
        old = {'homelab/contents/platform/prod-apps/apps.yaml': None,
               'homelab/contents/platform/prod-apps/apps/lab.yaml': 'exposure: internal\n'}
        self.assertEqual(self.plan(files=old)['problems'], [])
        self.assertTrue(any('not approved' in p for p in self.plan(files={
            'homelab/contents/platform/prod-apps/apps.yaml': 'other: {exposure: internal}\n'})['problems']))

    def test_main_needs_its_security_scan_to_have_run_and_passed(self):
        runs = self.APP + f'actions/runs?head_sha={self.HEAD}&per_page=100'
        checks = self.APP + f'commits/{self.HEAD}/check-runs?per_page=100&page=1'
        self.assertTrue(any('no checks ran' in p for p in self.plan(**{checks: {'total_count': 0, 'check_runs': []}})['problems']))
        self.assertTrue(any('did not run' in p for p in self.plan(**{runs: {'workflow_runs': []}})['problems']))
        failed = {'workflow_runs': [{'path': APP_BUILD, 'event': 'push', 'status': 'completed',
                                     'conclusion': 'failure'}]}
        self.assertTrue(any('has not passed' in p for p in self.plan(**{runs: failed})['problems']))
        # skipped jobs (the image build is skipped on a push) are fine when the scan itself passed
        self.assertEqual(self.plan()['problems'], [])

    def test_an_incomplete_list_of_checks_refuses(self):
        key = self.APP + f'commits/{self.HEAD}/check-runs?per_page=100&page='
        ok = lambda n: {'name': f'c{n}', 'status': 'completed', 'conclusion': 'success'}  # noqa: E731
        # 1,001 checks advertised, 1,000 readable in the ten pages
        pages = {key + str(p): {'total_count': 1001, 'check_runs': [ok(p * 1000 + i) for i in range(100)]}
                 for p in range(1, 11)}
        problems = self.plan(**pages)['problems']
        self.assertTrue(any('could only read 1000 of the 1001 checks' in p for p in problems))
        # an empty page before the advertised total
        problems = self.plan(**{key + '1': {'total_count': 150, 'check_runs': [ok(i) for i in range(100)]},
                                key + '2': {'total_count': 150, 'check_runs': []}})['problems']
        self.assertTrue(any('could only read 100 of the 150 checks' in p for p in problems))
        # two full pages that add up: fine
        both = {key + '1': {'total_count': 101, 'check_runs': [ok(i) for i in range(100)]},
                key + '2': {'total_count': 101, 'check_runs': [ok(100)]}}
        self.assertEqual(self.plan(**both)['problems'], [])


    def test_plan_nothing_new_and_existing_tag(self):
        key = self.APP + f'compare/v1.0.0...{self.HEAD}?per_page=100&page=1'
        self.assertIn('nothing new on main since v1.0.0', self.plan(**{key: {'ahead_by': 0, 'commits': []}})['problems'])
        self.assertTrue(any('already exists' in p
                            for p in self.plan(**{self.APP + 'git/ref/tags/v1.1.0': {'ref': 'x'}})['problems']))

    def test_unreadable_specs_refuse_instead_of_guessing(self):
        problems = self.plan(files={'app/contents/deploy/app.yaml': None})['problems']  # absent on main: required
        self.assertTrue(any('deploy/app.yaml is missing' in p for p in problems))
        problems = self.plan(files={'app/contents/deploy/app.yaml': 'a: [\n'})['problems']
        self.assertTrue(any('not valid YAML' in p for p in problems))

    def test_comparison_is_read_across_pages_and_refused_when_incomplete(self):
        page = lambda items: {'ahead_by': 101, 'commits': items}  # noqa: E731
        first = [{'sha': 'c8', 'commit': {'message': f'fix: n{i} (#8)'}} for i in range(100)]
        second = [{'sha': 'c9', 'commit': {'message': 'feat!: drop the v1 route (#9)'}}]
        key = self.APP + f'compare/v1.0.0...{self.HEAD}?per_page=100&page='
        plan = self.plan(**{key + '1': page(first), key + '2': page(second)})
        self.assertEqual((plan['bump'], plan['commits'], len(plan['changes'])), ('major', 101, 101))
        self.assertEqual([p for p in plan['problems'] if 'commits' in p], [])
        problems = self.plan(**{key + '1': page(first), key + '2': None})['problems']  # page 2 unreadable
        self.assertTrue(any('could not compare' in p for p in problems))

    def test_only_a_real_release_may_wake_dev(self):
        # Review: a dry run must stay read-only, and nothing is woken for a release other checks refuse.
        import contextlib
        import io
        asked = []
        app = {'name': 'lab', 'spec': {'source': {'repo': 'app'}}, 'root': None}
        ok = {'stages': [{'stage': s, 'state': 'ok', 'text': ''} for s in ('build', 'deploy', 'dev')]}

        def collect(repo, name, cluster=True, ref='main', wake=False):
            asked.append(wake)
            return json.loads(json.dumps(ok))

        def run(*argv):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                try:
                    magehand.main(['release', 'lab', *argv])
                except SystemExit:
                    pass
        with self.fake_gh(), mock.patch.object(magehand, 'app_here', lambda name: app), \
                mock.patch.object(magehand, 'collect_status', collect), \
                mock.patch.object(magehand, 'gh_cli', lambda *a, stdin=None: (0, 'https://x/r\n', '')), \
                mock.patch.object(magehand, 'wake_dev') as wake:
            run('--dry-run')
            run('--patch')
        self.assertEqual(asked, [False, True])
        wake.assert_not_called()
        with self.fake_gh(), mock.patch.object(magehand, 'collect_status', collect), \
                mock.patch.object(magehand, 'main_checks_problems', lambda *a: ['main is red']):
            magehand.plan_release('davidlarrimore/app', 'lab', wake=True)
        self.assertEqual(asked[-1], False, 'already refused: nothing to wake for')

    def test_unreadable_dev_pods_only_warn(self):
        stages = [{'stage': 'build', 'state': 'ok', 'text': ''}, {'stage': 'deploy', 'state': 'ok', 'text': ''},
                  {'stage': 'dev', 'state': 'unknown', 'text': 'not checked'}]
        with self.fake_gh(stages=stages):
            plan = magehand.plan_release('davidlarrimore/app', 'lab')
        self.assertEqual(plan['problems'], [])
        self.assertEqual(len(plan['warnings']), 1)

    def test_command_creates_when_every_check_passes_and_targets_the_checked_commit(self):
        import contextlib
        import io
        created = []
        app = {'name': 'lab', 'spec': {'source': {'repo': 'app'}}, 'root': None}

        def run(*argv):
            out = io.StringIO()
            # No terminal, whatever runs the tests: on one, `--confirm` would wait for an answer forever
            # (homelab#1200: a reviewer runs commands on a terminal).
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                    mock.patch.object(magehand.sys.stdin, 'isatty', lambda: False):
                try:
                    magehand.main(['release', 'lab', *argv])
                    return 0, out.getvalue()
                except SystemExit as exit_:
                    return exit_.code, out.getvalue()
        with self.fake_gh(), mock.patch.object(magehand, 'app_here', lambda name: app), \
                mock.patch.object(magehand, 'gh_cli',
                                  lambda *args, stdin=None: created.append((args, stdin)) or (0, 'https://x/r\n', '')):
            code, out = run('--dry-run')
            self.assertEqual((code, created), (0, []))
            self.assertIn('v1.0.0 -> v1.1.0', out)
            code, _ = run('--confirm')  # asked to confirm without a terminal: refuse, create nothing
            self.assertEqual((code == 0, created), (False, []))
            code, out = run('--patch', '--json')  # passes every check: created, no prompt, no --yes
            self.assertEqual(code, 0)
        args, notes = created[0]
        self.assertEqual(args[:3], ('release', 'create', 'v1.0.1'))
        self.assertIn('a' * 40, args)
        self.assertIn('feat: add export', notes)
        self.assertTrue(json.loads(out)['created'])


class TokenStorage(unittest.TestCase):
    """The OpenBao token is never an argument, and the file fallback is private to its owner."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(magehand, 'STATE', pathlib.Path(self.tmp.name) / 'state')
        patch.start()
        self.addCleanup(patch.stop)

    def test_keychain_gets_the_token_on_stdin_not_argv(self):
        with mock.patch.object(magehand.sys, 'platform', 'darwin'), \
                mock.patch.object(magehand.subprocess, 'run') as run:
            magehand.store_token('hvs.example-token_1', {'email': 'dev@example.com'})
        argv = run.call_args[0][0]
        self.assertEqual(argv, ['security', '-i'])
        self.assertFalse(any('hvs.' in a for a in argv))
        self.assertIn('-w hvs.example-token_1', run.call_args[1]['input'])

    def test_a_token_that_could_break_out_of_the_command_is_refused(self):
        import contextlib
        import io
        with mock.patch.object(magehand.sys, 'platform', 'darwin'), \
                mock.patch.object(magehand.subprocess, 'run') as run, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            magehand.store_token('abc\nadd-generic-password -s x', {})
        run.assert_not_called()

    def test_file_fallback_is_owner_only_even_over_a_wider_file(self):
        magehand.STATE.mkdir(parents=True)
        path = magehand.STATE / 'openbao-token'
        path.write_text('old')
        path.chmod(0o644)
        with mock.patch.object(magehand.sys, 'platform', 'linux'):
            magehand.store_token('hvs.new', {})
            self.assertEqual(oct(path.stat().st_mode & 0o777), '0o600')
            self.assertEqual(path.read_text(), 'hvs.new')
            self.assertEqual(oct(magehand.STATE.stat().st_mode & 0o777), '0o700')
            self.assertEqual(magehand.saved_token(), 'hvs.new')

    def test_env_token_still_works_with_one_deprecation_note(self):
        import contextlib
        import io
        err = io.StringIO()
        with mock.patch.dict(os.environ, {'MAGEHAND_BAO_TOKEN': 'from-env'}), \
                mock.patch.object(magehand, '_warned_env', []), contextlib.redirect_stderr(err):
            self.assertEqual(magehand.saved_token(), 'from-env')
            self.assertEqual(magehand.saved_token(), 'from-env')
        self.assertEqual(err.getvalue().count('deprecated'), 1)
        self.assertNotIn('from-env', err.getvalue())


class SignIn(unittest.TestCase):
    """Time left on the session: shown, warned about, and renewed in place in a terminal."""

    def setUp(self):
        self.names = ('bao', 'saved_token', 'cmd_login', 'api_left')
        self.saved = {n: getattr(magehand, n) for n in self.names}
        self.ttl = {'tok': 720}
        magehand.api_left = lambda problem=None, signed_in=None: 1500
        magehand.saved_token = lambda: 'tok'
        magehand.bao = lambda method, path, token=None, body=None, soft=False: (
            (200, {'data': {'ttl': self.ttl[token]}}) if token in self.ttl else (403, None))

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(magehand, n, v)

    def run_main(self, *argv):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                magehand.main(list(argv))
            except SystemExit as exit_:
                code = exit_.code if isinstance(exit_.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_time_left(self):
        self.assertEqual(magehand.signin_left(), 720)
        self.ttl['tok'] = 0  # a token that never expires
        self.assertEqual(magehand.minutes(magehand.signin_left()), 'no expiry')
        magehand.saved_token = lambda: 'gone'
        self.assertIsNone(magehand.signin_left())

    def test_an_openbao_that_cant_answer_is_not_a_sign_out(self):
        # magehand#125: 429, 502 and 503 read as "not signed in", so it asked for a passkey that fixes nothing
        for status in (429, 500, 502, 503):
            asked = []
            magehand.bao = lambda method, path, token=None, body=None, soft=False, status=status, asked=asked: (
                asked.append(path) or (status, None))
            with self.subTest(status):
                self.assertEqual(magehand.signin_left(soft=True), magehand.UNREACHABLE)
                code, out, err = self.run_main('login', '--check', '--json')
                got = json.loads(out)
                self.assertEqual((code, got['ok'], got['signed_in'], got['seconds_left']), (1, False, False, 0))
                self.assertIn(f'HTTP {status}', got['unavailable'])
                self.assertTrue(got['api_signed_in'])  # its own sign-in, at authentik
                code, out, err = self.run_main('login', '--check')
                self.assertEqual(code, 1)
                self.assertIn('try again shortly', err)
                self.assertNotIn('run `magehand login`', out + err)
                self.assertNotIn('auth/token/renew-self', asked)
                tty = type('Tty', (io.StringIO,), {'isatty': lambda self: True})
                with mock.patch('builtins.input', side_effect=AssertionError('asked for a passkey')), \
                        mock.patch.object(magehand.sys, 'stdin', tty()), mock.patch.object(magehand.sys, 'stderr', tty()), \
                        self.assertRaises(SystemExit) as stop:
                    magehand.valid_token()
                self.assertIn(f'HTTP {status}', str(stop.exception))
        for status in (400, 401, 403):  # refused: that is signed out
            magehand.bao = lambda method, path, token=None, body=None, soft=False, status=status: (status, None)
            self.assertIsNone(magehand.signin_left())
        self.assertIsNone(json.loads(self.run_main('login', '--check', '--json')[1])['unavailable'])

    def test_signing_in_to_an_openbao_that_cant_answer_says_so(self):
        magehand.cmd_login = self.saved['cmd_login']
        for status, said in ((503, 'try again shortly'), (400, 'OIDC role')):
            magehand.bao = lambda method, path, token=None, body=None, soft=False, status=status: (status, None)
            with self.assertRaises(SystemExit) as stop:
                magehand.cmd_login(None)
            self.assertIn(said, str(stop.exception))

    def test_check_passes_and_fails_on_minutes(self):
        code, out, _ = self.run_main('login', '--check')
        self.assertEqual((code, out.strip()), (0, 'signed in, 12 min left'))
        code, out, _ = self.run_main('login', '--check', '--min', '30')
        self.assertEqual(code, 1)
        self.assertIn('less than 30 min', out)

    def test_check_json_and_signed_out(self):
        code, out, _ = self.run_main('login', '--check', '--json')
        self.assertEqual((code, json.loads(out)['seconds_left']), (0, 720))
        self.assertEqual((json.loads(out)['api_signed_in'], json.loads(out)['api_seconds_left']), (True, 1500))
        magehand.saved_token = lambda: None
        code, out, err = self.run_main('login', '--check', '--json')
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)['signed_in'])

    def test_valid_token_warns_when_low(self):
        import contextlib
        import io
        self.ttl['tok'] = 300
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(magehand.valid_token(), 'tok')
        self.assertIn('5 min left', err.getvalue())
        self.assertIn('magehand login', err.getvalue())

    def test_expired_session_renews_in_a_terminal_and_fails_otherwise(self):
        import contextlib
        import io
        state = {'token': 'old'}
        magehand.saved_token = lambda: state['token']
        magehand.cmd_login = lambda _a: state.update(token='tok') or 'tok'
        tty = type('Tty', (io.StringIO,), {'isatty': lambda self: True})
        with mock.patch('builtins.input', return_value=''), \
                mock.patch.object(magehand.sys, 'stdin', tty()), \
                mock.patch.object(magehand.sys, 'stderr', tty()):
            self.assertEqual(magehand.valid_token(), 'tok')
        # a stale MAGEHAND_BAO_TOKEN still wins in saved_token(): the fresh token is used directly
        state['token'] = 'old'
        magehand.cmd_login = lambda _a: 'tok'
        with mock.patch('builtins.input', return_value='y'), \
                mock.patch.object(magehand.sys, 'stdin', tty()), \
                mock.patch.object(magehand.sys, 'stderr', tty()):
            self.assertEqual(magehand.valid_token(), 'tok')
        state['token'] = 'old'
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            magehand.valid_token()  # not a terminal: exit with the message, no prompt

    def test_app_report_survives_an_unreachable_openbao(self):
        def unreachable(method, path, token=None, body=None, soft=False):
            if soft:
                return 0, None
            raise SystemExit(1)
        magehand.bao = unreachable
        self.assertEqual(magehand.signin_left(soft=True), magehand.UNREACHABLE)
        with self.assertRaises(SystemExit):
            magehand.signin_left()
        app = {'name': 'demo', 'root': None, 'where': 'homelab-apps apps/demo', 'spec': {}, 'services': {},
               'container': {'env': []}}
        names = ('app_here', 'registration', 'github_dir', 'env_plan')
        before = {n: getattr(magehand, n) for n in names}
        magehand.app_here = lambda name=None: app
        magehand.registration = lambda name: {'services': {}}
        magehand.github_dir = lambda repo, path: []
        magehand.env_plan = lambda app: []
        try:
            code, out, _ = self.run_main('app', '-a', 'demo', '--json')
        finally:
            for n, v in before.items():
                setattr(magehand, n, v)
        self.assertEqual(code, 0)
        self.assertIsNone(json.loads(out)['signin_seconds_left'])

    def test_login_json_prints_a_result_without_the_token(self):
        def fake_bao(method, path, token=None, body=None, soft=False):
            if path.endswith('auth_url'):
                return 200, {'data': {'auth_url': 'https://auth.example.com/x'}}
            return 200, {'auth': {'client_token': 'secret-token', 'policies': ['dev-read'], 'lease_duration': 3600,
                                  'metadata': {'email': 'me@example.com'}, 'entity_id': 'e'}}

        class Server:  # delivers the browser's callback to the handler without a socket
            timeout = 0

            def __init__(self, address, handler):
                self.handler = handler

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def handle_request(self):
                request = self.handler.__new__(self.handler)
                request.path = '/oidc/callback?code=c&state=s'
                request.wfile = type('W', (), {'write': lambda self, data: None})()
                request.send_response = request.send_header = request.end_headers = lambda *a: None
                request.do_GET()
        stored = []
        saved = magehand.bao, magehand.store_token, magehand.webbrowser.open, magehand.http.server.HTTPServer
        magehand.bao, magehand.store_token = fake_bao, lambda token, who: stored.append(token)
        magehand.webbrowser.open = lambda url: True
        magehand.http.server.HTTPServer = Server
        try:
            with mock.patch.object(magehand, 'api_signin', lambda: (False, 'not signed in: no client')):
                code, out, err = self.run_main('login', '--json')
        finally:
            magehand.bao, magehand.store_token, magehand.webbrowser.open, magehand.http.server.HTTPServer = saved
        self.assertEqual(code, 0)  # the app-API sign-in failing never fails the OpenBao one
        result = json.loads(out)  # stdout is the JSON object only; progress went to stderr
        self.assertEqual((result['signed_in'], result['email']), (True, 'me@example.com'))
        self.assertEqual((result['api'], result['api_note']), (False, 'not signed in: no client'))
        self.assertNotIn('secret-token', out + err)
        self.assertEqual(stored, ['secret-token'])
        self.assertIn('Sign in through authentik', err)


class AppApiSession(unittest.TestCase):
    """The app-API tokens: renewed when low or dropped by authentik, never past a week from sign-in."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = {}
        for name, value in (('STATE', pathlib.Path(self.tmp.name) / 'state'),
                            ('secret_put', lambda account, token, what='': self.store.__setitem__(account, token)),
                            ('secret_get', lambda account: self.store.get(account))):
            patch = mock.patch.object(magehand, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        magehand.STATE.mkdir(parents=True)
        self.posts = []

    def session(self, started_ago, expires_in):
        now = int(time.time())
        magehand.api_store({'access_token': 'old-access', 'refresh_token': 'old-refresh', 'expires_in': 3600},
                           now - started_ago)
        self.store['api-session'] = f'v1~{now - started_ago}~{now + expires_in}~old-access'

    def token(self, reply=(200, {'access_token': 'new-access', 'refresh_token': 'new-refresh', 'expires_in': 3600})):
        def post(form):
            self.posts.append(form)
            return reply
        with mock.patch.object(magehand, 'authentik_token', post):
            return magehand.api_token()

    def test_a_fresh_token_is_used_as_is(self):
        self.session(600, 3000)
        token, left = self.token()
        self.assertEqual((token, self.posts), ('old-access', []))
        self.assertGreater(left, 2900)

    def print_token(self, *extra, reply=(400, None)):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(magehand, 'authentik_token', lambda form: self.posts.append(form) or reply), \
                mock.patch.object(magehand.sys.stdin, 'isatty', lambda: False), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                magehand.main(['api', 'token', *extra])
            except SystemExit as exit_:
                code = exit_.code if isinstance(exit_.code, int) else 1
                err.write(str(exit_.code))
        return code, out.getvalue(), err.getvalue()

    def test_token_refused_near_the_week_limit(self):
        self.session(magehand.API_SESSION_MAX - 3540, 120)  # no renewal allowed: two minutes left
        code, out, err = self.print_token()
        self.assertEqual((code, out, self.posts), (1, '', []))
        self.assertIn('magehand login', err)

    def test_token_refused_when_renewal_fails(self):
        self.session(3600, 120)
        code, out, err = self.print_token(reply=(400, None))
        self.assertEqual((code, out, len(self.posts)), (1, '', 1))
        self.assertIn("can't be renewed", err)

    def test_token_with_ten_minutes_or_more_is_printed(self):
        self.session(600, 1200)
        with mock.patch.object(magehand, 'api_rejected', lambda token: False):
            self.assertEqual(self.print_token()[:2], (0, 'old-access\n'))

    def test_interactive_sign_in_keeps_stdout_the_token(self):
        """`$(magehand api token)` captures stdout while stdin and stderr are the terminal: the prompt and the
        login's own messages must not end up in the token."""
        for extra in ((), ('--json',)):
            self.store.clear()

            def login(_args):
                print('Signed in as someone (policy dev-read, 1h).')
                print('App APIs (magehand api): signed in')
                magehand.api_store({'access_token': 'fresh', 'refresh_token': 'r', 'expires_in': 3600},
                                   int(time.time()))
            out, err = io.StringIO(), io.StringIO()
            err.isatty = lambda: True
            with mock.patch.object(magehand, 'cmd_login', login), \
                    mock.patch.object(magehand, 'api_rejected', lambda token: False), \
                    mock.patch.object(magehand.sys, 'stdin', io.StringIO('\n')), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                magehand.sys.stdin.isatty = lambda: True
                magehand.main(['api', 'token', *extra])
            if extra:
                self.assertEqual(json.loads(out.getvalue())['token'], 'fresh')
            else:
                self.assertEqual(out.getvalue(), 'fresh\n')
            self.assertIn('Sign in now?', err.getvalue())
            self.assertIn('Signed in as someone', err.getvalue())

    def test_a_caller_can_ask_for_more_time_left(self):
        self.session(600, 700)  # over the 10 minutes a request renews at
        self.assertEqual(self.token()[0], 'old-access')
        with mock.patch.object(magehand, 'authentik_token', lambda form: self.posts.append(form) or
                               (200, {'access_token': 'new-access', 'refresh_token': 'r2', 'expires_in': 3600})):
            self.assertEqual(magehand.api_token(below=900)[0], 'new-access')

    def test_renewed_when_low_with_the_refresh_token(self):
        self.session(3600, 120)
        token, left = self.token()
        self.assertEqual(token, 'new-access')
        self.assertEqual(self.posts, [{'grant_type': 'refresh_token', 'refresh_token': 'old-refresh',
                                       'client_id': 'magehand'}])
        self.assertEqual(self.store['api-refresh-token'], 'new-refresh')  # authentik rotates it
        started = magehand.api_session()['signed_in_at']
        self.assertLess(started, time.time() - 3500)  # the sign-in time is kept, so the week still counts

    def test_not_renewed_past_a_week(self):
        self.session(magehand.API_SESSION_MAX - 3540, 120)  # a renewal now would end after the week
        token, _ = self.token()
        self.assertEqual((token, self.posts), ('old-access', []))
        self.session(magehand.API_SESSION_MAX, -5)
        self.assertEqual(self.token(), (None, 0))
        self.assertEqual(self.posts, [])

    def test_a_renewal_without_a_new_refresh_token_keeps_the_saved_one(self):
        self.session(86400, -5)
        token, _ = self.token(reply=(200, {'access_token': 'new-access', 'expires_in': 3600}))
        self.assertEqual((token, self.store['api-refresh-token']), ('new-access', 'old-refresh'))

    def test_idle_for_days_renews_without_a_sign_in(self):
        self.session(5 * 86400, -4 * 86400)
        self.assertEqual(self.token()[0], 'new-access')

    def renew_rejected(self, rejected, reply=(200, {'access_token': 'new-access', 'refresh_token': 'r2', 'expires_in': 3600})):
        with mock.patch.object(magehand, 'authentik_token', lambda form: self.posts.append(form) or reply):
            return magehand.api_token(rejected=rejected)

    def test_a_dropped_token_is_renewed_before_its_hour_is_up(self):
        self.session(86400, 3000)
        self.assertEqual(self.renew_rejected('old-access')[0], 'new-access')

    def test_a_dropped_token_is_never_handed_back_when_renewal_fails(self):
        self.session(86400, 3000)
        self.assertEqual(self.renew_rejected('old-access', reply=(400, None)), (None, 0))

    def test_a_rejection_of_a_token_someone_already_replaced_renews_nothing(self):
        self.session(86400, 3000)
        self.assertEqual(self.renew_rejected('older-access')[0], 'old-access')
        self.assertEqual(self.posts, [])

    def test_parallel_sessions_renew_once(self):
        self.session(86400, -5)

        def post(form):
            self.posts.append(form)
            time.sleep(0.2)
            if len(self.posts) > 1:
                return 400, None  # a refresh token works once
            return 200, {'access_token': 'new-access', 'refresh_token': 'r2', 'expires_in': 3600}
        got = []
        with mock.patch.object(magehand, 'authentik_token', post):
            workers = [threading.Thread(target=lambda: got.append(magehand.api_token()[0])) for _ in range(5)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        self.assertEqual((got, len(self.posts)), (['new-access'] * 5, 1))

    def test_a_login_during_a_renewal_wins(self):
        self.session(6 * 86400, -5)
        renewing = threading.Event()

        def post(form):
            renewing.set()
            time.sleep(0.3)
            return 200, {'access_token': 'old-chain', 'refresh_token': 'old-chain-r', 'expires_in': 3600}
        with mock.patch.object(magehand, 'authentik_token', post):
            worker = threading.Thread(target=magehand.api_token)
            worker.start()
            renewing.wait(5)
            with magehand.api_lock() as held:  # what api_signin does
                self.assertTrue(held)
                magehand.api_store({'access_token': 'fresh', 'refresh_token': 'fresh-r', 'expires_in': 3600},
                                   int(time.time()))
            worker.join()
        self.assertEqual((magehand.api_session()['token'], self.store['api-refresh-token']), ('fresh', 'fresh-r'))
        self.assertGreater(magehand.api_session()['signed_in_at'], time.time() - 60)

    def test_readers_never_see_half_a_session_file(self):
        self.session(600, 3000)
        seen = []
        stop = threading.Event()

        def read():
            while not stop.is_set():
                seen.append(bool(magehand.api_session()))
        reader = threading.Thread(target=read)
        reader.start()
        for _ in range(400):
            magehand.api_store({'access_token': 'a', 'refresh_token': 'r', 'expires_in': 3600}, 1)
        stop.set()
        reader.join()
        self.assertTrue(all(seen))

    def test_a_blip_is_not_the_end_of_the_sign_in(self):
        for status in (0, 429, 502):
            self.session(86400, -5)
            problem = []
            with mock.patch.object(magehand, 'authentik_token', lambda form, status=status: (status, None)):
                self.assertEqual(magehand.api_token(problem=problem), (None, 0))
            self.assertTrue(problem, status)
            code, out, err = self.print_token(reply=(status, None))
            self.assertEqual((code, out), (1, ''))
            self.assertIn('Try again shortly', err)
            self.assertNotIn('magehand login', err)

    def test_a_refusal_is_the_end_of_the_sign_in(self):
        self.session(86400, -5)
        problem = []
        with mock.patch.object(magehand, 'authentik_token', lambda form: (400, None)):
            magehand.api_token(problem=problem)
        self.assertEqual(problem, [])

    def test_a_stuck_lock_holder_does_not_hang_the_others(self):
        self.session(86400, 120)
        problem = []
        with mock.patch.object(magehand, 'API_LOCK_WAIT', 0.2), magehand.api_lock() as held:
            self.assertTrue(held)
            self.assertEqual(magehand.api_token(problem=problem)[0], 'old-access')  # still valid: used
        self.assertIn('lock', problem[0])

    def test_an_unwritable_state_directory_uses_the_token_it_has(self):
        self.session(86400, 120)
        magehand.STATE.chmod(0o500)
        self.addCleanup(magehand.STATE.chmod, 0o700)
        self.assertEqual(self.token()[0], 'old-access')

    def test_login_check_sees_a_dropped_token(self):
        self.session(86400, 3000)
        with mock.patch.object(magehand, 'api_rejected', lambda token: token == 'old-access'), \
                mock.patch.object(magehand, 'authentik_token', lambda form: (400, None)):
            self.assertIsNone(magehand.api_left())

    def test_login_check_says_cant_tell_during_a_blip(self):
        self.session(86400, 3000)
        problem = []
        with mock.patch.object(magehand, 'api_rejected', lambda token: token == 'old-access'), \
                mock.patch.object(magehand, 'authentik_token', lambda form: (0, None)):
            self.assertIsNone(magehand.api_left(problem))
            self.assertTrue(problem)
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(magehand, 'saved_token', lambda: 't'), \
                    mock.patch.object(magehand, 'signin_left', lambda *a, **k: 86400), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as done:
                magehand.main(['login', '--check', '--json'])
        got = json.loads(out.getvalue())
        self.assertEqual((done.exception.code, got['api_signed_in']), (0, False))
        self.assertIn('reached', got['api_unavailable'])

    def test_a_reader_never_pairs_a_token_with_another_sign_ins_times(self):
        """Whatever write a writer stops after, holding the lock or not: all old or all new, and no waiting."""
        put = self.store.__setitem__
        for stop_before in range(3):
            self.session(86400, 700)
            seen, writes = [], []

            def stalling_put(account, token, what='', stop_before=stop_before, seen=seen, writes=writes):
                if len(writes) == stop_before:
                    seen.append(magehand.api_token(renew=False))  # a reader, while the writer holds the lock
                writes.append(account)
                put(account, token)
            with mock.patch.object(magehand, 'secret_put', stalling_put), \
                    mock.patch.object(magehand, 'API_LOCK_WAIT', 5):
                began = time.monotonic()
                with magehand.api_lock():
                    magehand.api_store({'access_token': 'fresh', 'refresh_token': 'r2', 'expires_in': 3600},
                                       int(time.time()))
                    if len(writes) == stop_before:
                        seen.append(magehand.api_token(renew=False))
                self.assertLess(time.monotonic() - began, 1)  # the reader didn't wait for the lock
            token, left = seen[0]
            if token == 'fresh':
                self.assertGreater(left, 3500)
            else:
                self.assertEqual(token, 'old-access')
                self.assertLess(left, 701)
        self.assertEqual(token, 'fresh')  # the last round read after the last write

    def test_a_reader_that_does_not_renew_needs_no_lock(self):
        self.session(600, 3000)
        with mock.patch.object(magehand, 'api_lock', mock.Mock(side_effect=AssertionError('took the lock'))):
            self.assertEqual(self.token()[0], 'old-access')

    def older_release(self, expires_in):
        now = int(time.time())
        self.store.update({'api-access-token': 'old-access', 'api-refresh-token': 'old-refresh'})
        (magehand.STATE / 'api-session.json').write_text(
            json.dumps({'signed_in_at': now - 3600, 'expires_at': now + expires_in}))
        return now - 3600

    def test_an_older_releases_sign_in_is_still_read(self):
        self.older_release(3000)
        self.assertEqual((self.token()[0], self.posts), ('old-access', []))

    def test_an_older_releases_sign_in_renews_into_the_one_item(self):
        started = self.older_release(120)
        self.assertEqual(self.token()[0], 'new-access')
        self.assertTrue(self.store['api-session'].startswith(f'v1~{started}~'))
        self.assertFalse((magehand.STATE / 'api-session.json').exists())
        (magehand.STATE / 'api-session.json').write_text('{"signed_in_at": 1, "expires_at": 2}')
        self.assertEqual(self.token()[0], 'new-access')  # the item wins over anything left in the old format

    def test_the_item_fits_what_the_keychain_command_takes(self):
        jwt = '.'.join(('h' * 100, 'p' * 1500, 's' * 683))
        magehand.api_store({'access_token': jwt, 'refresh_token': 'r', 'expires_in': 3600}, int(time.time()))
        self.assertLessEqual(len(self.store['api-session']) - len(jwt), 30)
        self.assertRegex(self.store['api-session'], magehand.TOKEN_CHARS)
        self.assertEqual(magehand.api_session()['token'], jwt)

    def test_a_read_that_finds_nothing_during_an_update_is_not_a_sign_out(self):
        self.session(600, 3000)
        reads = []

        def flaky(account):  # what `security` does now and then while another process updates the item
            reads.append(account)
            return None if len(reads) == 1 else self.store.get(account)
        with mock.patch.object(magehand, 'secret_get', flaky):
            self.assertEqual(self.token()[0], 'old-access')
        self.assertEqual(self.posts, [])

    def test_nothing_read_and_no_lock_says_try_again_not_sign_in(self):
        problem = []
        with mock.patch.object(magehand, 'API_LOCK_WAIT', 0.2), magehand.api_lock():
            self.assertEqual(magehand.api_token(problem=problem), (None, 0))
        self.assertIn('lock', problem[0])

    def test_signed_out_with_an_unwritable_state_directory_says_sign_in(self):
        magehand.STATE.chmod(0o500)
        self.addCleanup(magehand.STATE.chmod, 0o700)
        problem = []
        self.assertEqual(magehand.api_token(problem=problem), (None, 0))
        self.assertEqual(problem, [])  # not "try again shortly": that would never work

    def test_authentik_answering_garbage_is_not_a_crash(self):
        with mock.patch.object(magehand, 'no_redirect_open', mock.Mock(side_effect=http.client.BadStatusLine('x'))):
            self.assertIsNone(magehand.api_rejected('t'))

    def test_authentik_that_cant_answer_is_unknown_never_valid(self):
        # magehand#124: "couldn't ask" counted as "still valid"
        class Page:
            def __init__(self, status):
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False
        for status, verdict in ((200, False), (401, True), (429, None), (500, None), (503, None)):
            with mock.patch.object(magehand, 'no_redirect_open', lambda req, timeout=30, status=status: Page(status)):
                self.assertIs(magehand.api_rejected('t'), verdict, status)
        self.session(86400, 3000)
        problem = []
        with mock.patch.object(magehand, 'api_rejected', lambda token: None):
            self.assertGreater(magehand.api_left(problem), 2900)  # signed in as far as anyone knows
            self.assertIn('authentik', problem[0])
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(magehand, 'saved_token', lambda: 't'), \
                    mock.patch.object(magehand, 'signin_left', lambda *a, **k: 86400), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                magehand.main(['login', '--check'])
            self.assertIn("can't check it", err.getvalue())
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                magehand.main(['api', 'token'])
        self.assertEqual(out.getvalue().strip(), 'old-access')
        self.assertIn("can't check it", err.getvalue())

    def test_an_expired_token_and_a_blip_still_answer_in_json(self):
        self.session(86400, -5)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(magehand, 'authentik_token', lambda form: (502, None)), \
                mock.patch.object(magehand, 'scoped_app', lambda *a, **k: 'demo'), \
                mock.patch.object(magehand, 'api_call', mock.Mock(side_effect=AssertionError('sent'))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            magehand.main(['api', '-a', 'demo', '/x', '--json'])
        self.assertEqual(json.loads(out.getvalue())['error'], 'renewal_failed')
        self.assertNotIn('magehand login', err.getvalue())

    def test_login_check_shows_the_week_not_the_tokens_hour(self):
        self.session(86400, 1500)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(magehand, 'api_rejected', lambda token: False), \
                mock.patch.object(magehand, 'saved_token', lambda: 't'), \
                mock.patch.object(magehand, 'signin_left', lambda *a, **k: 6 * 86400), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            magehand.main(['login', '--check'])
        self.assertIn('signed in, 6 days left (its token renews itself)', err.getvalue())

    def test_login_check_reads_the_sign_in_time_with_the_token(self):
        # #127: a second read that found nothing (another magehand writing) showed the token's hour, not the week.
        self.session(86400, 3000)
        first, out = [magehand.api_session()], io.StringIO()
        with mock.patch.object(magehand, 'api_session', lambda: first.pop() if first else {}), \
                mock.patch.object(magehand, 'api_rejected', lambda token: False), \
                mock.patch.object(magehand, 'saved_token', lambda: 't'), \
                mock.patch.object(magehand, 'signin_left', lambda *a, **k: 6 * 86400), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            magehand.main(['login', '--check', '--json'])
        self.assertGreater(json.loads(out.getvalue())['api_renewable_seconds_left'], 5 * 86400)

    def test_a_blip_with_a_little_time_left_never_says_log_in(self):
        self.session(86400, 300)
        err = io.StringIO()
        with mock.patch.object(magehand, 'authentik_token', lambda form: (502, None)), contextlib.redirect_stderr(err):
            self.assertEqual(magehand.api_session_token()[0], 'old-access')
        self.assertNotIn('magehand login', err.getvalue())

    def test_a_line_the_keychain_command_would_split_is_never_run(self):
        with mock.patch.object(magehand.subprocess, 'run') as run, self.assertRaises(OSError):
            magehand.keychain_add('a' * magehand.SECURITY_LINE_MAX, 'api-session', 'authentik')
        run.assert_not_called()

    def test_a_damaged_item_is_signed_out_not_a_crash(self):
        for item in ('garbage', 'v1~x~y~t', 'v1~1~2', 'v2~1~2~t', 'v1~~~t', 'v1~1795000000~~t', 'v1~~1795000000~t'):
            self.store['api-session'] = item
            self.assertEqual(self.token(), (None, 0), item)

    def test_a_keychain_that_refuses_the_write_is_not_a_crash(self):
        self.session(86400, 120)
        refuse = mock.Mock(side_effect=subprocess.CalledProcessError(1, ['security', '-i']))
        problem = []
        with mock.patch.object(magehand, 'secret_put', refuse), mock.patch.object(
                magehand, 'authentik_token', lambda form: (200, {'access_token': 'n', 'expires_in': 3600})):
            self.assertEqual(magehand.api_token(problem=problem)[0], 'old-access')
        self.assertIn('save', problem[0])

    def test_api_token_never_prints_a_token_authentik_dropped(self):
        self.session(86400, 3000)
        with mock.patch.object(magehand, 'api_rejected', lambda token: token == 'old-access'):
            self.assertEqual(self.print_token(reply=(200, {'access_token': 'new-access', 'refresh_token': 'r2',
                                                           'expires_in': 3600}))[:2], (0, 'new-access\n'))
            self.session(86400, 3000)
            code, out, err = self.print_token(reply=(400, None))
        self.assertEqual((code, out), (1, ''))
        self.assertIn('magehand login', err)

    def test_only_forward_auths_own_redirect_is_safe_to_retry(self):
        refusal = (f'{magehand.AUTHENTIK}/application/o/authorize?client_id=x&redirect_uri='
                   + urllib.parse.quote(f'https://auth-dev.{magehand.LAB}/outpost.goauthentik.io/callback?X-authentik-auth-callback=true', safe=''))
        self.assertTrue(magehand.forward_auth_refused(302, {'Location': refusal}))
        for status, where in ((200, refusal), (302, '/login'), (302, magehand.AUTHENTIK + '/if/flow/x/'),
                              (302, f'{magehand.AUTHENTIK}/application/o/authorize?client_id=an-app'),
                              (302, 'https://example.com/outpost.goauthentik.io/callback'),
                              (302, 'https://example.com/application/o/authorize?r=/outpost.goauthentik.io/callback'),
                              # an app's own sign-in that echoes the callback's path, or sends it to its own host
                              (302, f'{magehand.AUTHENTIK}/application/o/authorize/?client_id=app&state='
                                    '%2Foutpost.goauthentik.io%2Fcallback%3FX-authentik-auth-callback%3Dtrue'),
                              (302, f'{magehand.AUTHENTIK}/application/o/authorize/?redirect_uri=' + urllib.parse.quote(
                                  'https://app.example.com/outpost.goauthentik.io/callback?X-authentik-auth-callback=true',
                                  safe=''))):
            self.assertFalse(magehand.forward_auth_refused(status, {'Location': where}), (status, where))

    def test_time_left_reads_in_days_and_hours(self):
        for seconds, words in ((59, 'under 1 min'), (3600, '60 min'), (3 * 3600, '3 h'), (7 * 86400, '7 days'), (7 * 86400 - 1, '7 days'),
                               (6 * 86400 + 5 * 3600, '6 days 5 h')):
            self.assertEqual(magehand.minutes(seconds), words)

    def test_expired_and_refused_is_signed_out(self):
        self.session(3600, -5)
        self.assertEqual(self.token(reply=(400, None)), (None, 0))

    def test_signed_out_without_a_session(self):
        self.assertEqual(self.token(), (None, 0))
        self.assertEqual(self.posts, [])

    def test_signin_skips_when_the_homelab_has_no_client(self):
        class Page:
            status = 400
        opened = []
        with mock.patch.object(magehand, 'no_redirect_open', lambda req, timeout=30: Page()), \
                mock.patch.object(magehand, 'browser_code', lambda *a, **k: opened.append(a) or {}):
            ok, note = magehand.api_signin()
        self.assertFalse(ok)
        self.assertIn('no `magehand` sign-in client', note)
        self.assertEqual(opened, [])  # no browser left on an error page

    def test_signin_uses_pkce_and_stores_both_tokens(self):
        class Redirect:
            status = 302
        seen = {}

        def browser(url, path, wait=300):
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
            seen.update(query, path=path)
            return {'code': 'c', 'state': query['state']}

        def post(form):
            seen['form'] = form
            return 200, {'access_token': 'a', 'refresh_token': 'r', 'expires_in': 3600}
        with mock.patch.object(magehand, 'no_redirect_open', lambda req, timeout=30: Redirect()), \
                mock.patch.object(magehand, 'browser_code', browser), \
                mock.patch.object(magehand, 'authentik_token', post), \
                contextlib.redirect_stderr(io.StringIO()):
            ok, _ = magehand.api_signin()
        self.assertTrue(ok)
        self.assertEqual((seen['client_id'], seen['code_challenge_method'], seen['path']),
                         ('magehand', 'S256', '/authentik/callback'))
        verifier = seen['form']['code_verifier']
        digest = base64.urlsafe_b64encode(__import__('hashlib').sha256(verifier.encode()).digest()).rstrip(b'=')
        self.assertEqual(digest.decode(), seen['code_challenge'])
        self.assertEqual((magehand.api_session()['token'], self.store['api-refresh-token']), ('a', 'r'))

    def test_signin_refused_in_the_browser(self):
        class Redirect:
            status = 302
        with mock.patch.object(magehand, 'no_redirect_open', lambda req, timeout=30: Redirect()), \
                mock.patch.object(magehand, 'browser_code', lambda *a, **k: {'error': 'access_denied'}), \
                contextlib.redirect_stderr(io.StringIO()):
            ok, note = magehand.api_signin()
        self.assertFalse(ok)
        self.assertIn('access_denied', note)


class AppApi(unittest.TestCase):
    """magehand api: the app's URL, the token as a Bearer, a sleeping dev woken, sign-in failures named."""

    def setUp(self):
        self.calls = []
        self.replies = []
        self.real_session_token = magehand.api_session_token
        for name, value in (('api_session_token', lambda below=300, need=0, failed=None: ('tok', 3000)), ('app_checkout', lambda root=None: None),
                            ('current_app', lambda root=None: 'demo'), ('api_call', self.fake_call),
                            ('api_rejected', lambda token: False)):
            patch = mock.patch.object(magehand, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        sleep = mock.patch.object(magehand.time, 'sleep', lambda s: None)
        sleep.start()
        self.addCleanup(sleep.stop)

    def fake_call(self, url, method, headers, body):
        self.calls.append((url, method, headers, body))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        out.buffer = io.BytesIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                magehand.main(list(argv))
            except SystemExit as exit_:
                code = exit_.code if isinstance(exit_.code, int) else 1
                if isinstance(exit_.code, str):  # die(): Python prints the message to stderr on exit
                    err.write(exit_.code)
        return code, out.getvalue() + out.buffer.getvalue().decode(), err.getvalue()

    def test_get_on_dev_with_the_bearer(self):
        self.replies = [(200, {'Content-Type': 'application/json'}, b'{"ok": true}')]
        code, out, err = self.run_main('api', '-a', 'demo', '/api/health')
        self.assertEqual(code, 0)
        url, method, headers, body = self.calls[0]
        self.assertEqual((url, method, headers['Authorization'], body),
                         ('https://demo-dev.lab.davidlarrimore.com/api/health', 'GET', 'Bearer tok', None))
        self.assertEqual(headers['User-Agent'], 'magehand')  # Cloudflare refuses Python's default
        self.assertIn('{"ok": true}', out)
        self.assertNotIn('tok', err.replace('-> 200', ''))

    def test_json_data_posts_as_json(self):
        self.replies = [(201, {}, b'')]
        code, out, _ = self.run_main('api', '-a', 'demo', '/api/items', '-d', '{"name": "x"}', '--json')
        self.assertEqual(code, 0)
        _, method, headers, body = self.calls[0]
        self.assertEqual((method, headers['Content-Type'], body), ('POST', 'application/json', b'{"name": "x"}'))
        self.assertEqual(json.loads(out)['status'], 201)

    def test_a_write_sends_the_apps_own_origin(self):  # magehand#158: apps refuse a write with no Origin
        for argv, method, origin in (
                (('-d', '{}'), 'POST', 'https://demo-dev.lab.davidlarrimore.com'),
                (('-X', 'put', '-d', '{}'), 'PUT', 'https://demo-dev.lab.davidlarrimore.com'),
                (('-X', 'patch', '-d', '{}'), 'PATCH', 'https://demo-dev.lab.davidlarrimore.com'),
                (('-X', 'delete'), 'DELETE', 'https://demo-dev.lab.davidlarrimore.com'),
                (('-X', 'post', '-H', 'origin: https://example.com'), 'POST', None)):
            self.calls, self.replies = [], [(200, {}, b'')]
            code, _, _ = self.run_main('api', '-a', 'demo', '/api/items', *argv)
            _, sent, headers, _ = self.calls[0]
            self.assertEqual((code, sent), (0, method))
            if origin:
                self.assertEqual(headers['Origin'], origin)
            else:  # the caller's own Origin wins, sent once
                self.assertEqual([(k, v) for k, v in headers.items() if k.lower() == 'origin'],
                                 [('origin', 'https://example.com')])

    def test_a_write_to_production_sends_its_public_origin(self):
        self.replies = [(200, {}, b'')]
        with mock.patch.object(magehand, 'file_at', lambda repo, path, ref: ('demo:\n  exposure: external\n', None)):
            code, _, _ = self.run_main('api', '-a', 'demo', '/x', '--prod', '-X', 'post')
        self.assertEqual((code, self.calls[0][2]['Origin']), (0, 'https://demo.davidlarrimore.com'))

    def test_a_read_sends_no_origin(self):
        for method in ('get', 'head', 'options'):
            self.calls, self.replies = [], [(200, {}, b'')]
            self.run_main('api', '-a', 'demo', '/api/items', '-X', method)
            self.assertFalse(any(k.lower() == 'origin' for k in self.calls[0][2]), method)

    def test_a_sleeping_dev_is_woken_not_returned(self):
        waiting = (200, {'Content-Type': 'text/html'}, b'<html><head><title>Sablier</title>')
        self.replies = [waiting, waiting, (200, {}, b'real')]
        code, out, err = self.run_main('api', '-a', 'demo', '/')
        self.assertEqual((code, out.strip(), len(self.calls)), (0, 'real', 3))
        self.assertIn('asleep', err)

    def test_still_asleep_after_the_wait(self):
        self.replies = [(200, {}, b'<title>Sablier</title>')] * 3
        code, out, _ = self.run_main('api', '-a', 'demo', '/', '--wait', '0', '--json')
        self.assertEqual((code, json.loads(out)['error']), (1, 'asleep'))

    def test_a_redirect_to_sign_in_says_whose_refusal_it_is(self):
        # magehand#124: it said signed_out and `magehand login` whatever authentik thought of the token
        for method in ('GET', 'POST'):
            for verdict, error, says_login in ((True, 'signed_out', True), (False, 'refused', False), (None, 'unverified', False)):
                verdicts = [False, verdict] if method == 'POST' else [verdict]  # a write asks before it is sent too
                self.calls, self.replies = [], [(302, {'Location': 'https://auth.davidlarrimore.com/application/o/authorize/?x=1'}, b'')]
                with mock.patch.object(magehand, 'api_rejected', lambda token, verdicts=verdicts: verdicts.pop(0)), self.subTest((method, error)):
                    code, out, err = self.run_main('api', '-a', 'demo', '/', '--json', '-X', method)
                    self.assertEqual((code, json.loads(out)['error'], len(self.calls)), (1, error, 1))
                    self.assertEqual('run `magehand login`' in err, says_login, err)

    def test_a_fresh_token_the_host_refuses_is_not_a_sign_out(self):
        self.replies = [self.refusal(), self.refusal()]
        with mock.patch.object(magehand, 'api_token', lambda rejected=None, problem=None: ('new', 3600)):
            code, out, err = self.run_main('api', '-a', 'demo', '/x', '--json')
        self.assertEqual((code, json.loads(out)['error'], len(self.calls)), (1, 'refused', 2))
        self.assertNotIn('run `magehand login`', err)

    def test_a_write_goes_out_once_when_authentik_cant_be_asked_first(self):
        self.replies = [(200, {}, b'{}')]
        with mock.patch.object(magehand, 'api_rejected', lambda token: None):
            code, _, _ = self.run_main('api', '-a', 'demo', '/x', '-d', '{}')
        self.assertEqual((code, len(self.calls)), (0, 1))

    def test_the_apps_own_redirect_is_returned(self):
        self.replies = [(302, {'Location': '/next'}, b'')]
        code, out, _ = self.run_main('api', '-a', 'demo', '/old', '--json')
        self.assertEqual((code, json.loads(out)['headers']['Location']), (0, '/next'))

    def test_app_errors_exit_1_with_the_body(self):
        self.replies = [(422, {}, b'{"detail": "bad"}')]
        code, out, _ = self.run_main('api', '-a', 'demo', '/api/x', '--json')
        self.assertEqual((code, json.loads(out)['body']), (1, {'detail': 'bad'}))

    def test_unreachable_lab_names_the_home_network(self):
        self.replies = [urllib.error.URLError(OSError('no route'))]
        with mock.patch.object(magehand, 'local_network_blocked', lambda e=None: False):
            code, out, err = self.run_main('api', '-a', 'demo', '/', '--json')
        self.assertEqual((code, json.loads(out)['error']), (1, 'unreachable'))
        self.assertIn('home network', err)

    def test_production_url_follows_the_register(self):
        for exposure, host in (('external', 'demo.davidlarrimore.com'), ('internal', 'demo.lab.davidlarrimore.com')):
            self.calls, self.replies = [], [(200, {}, b'')]
            text = f'demo:\n  exposure: {exposure}\n'
            with mock.patch.object(magehand, 'file_at', lambda repo, path, ref: (text, None)):  # noqa: B023
                code, _, err = self.run_main('api', '-a', 'demo', '/x', '--prod', '-X', 'delete')
            self.assertEqual((code, self.calls[0][0], self.calls[0][1]), (0, f'https://{host}/x', 'DELETE'))
            self.assertIn('production', err)

    def test_not_in_production(self):
        with mock.patch.object(magehand, 'file_at', lambda repo, path, ref: ('other:\n  exposure: internal\n', None)):
            code, _, err = self.run_main('api', '-a', 'demo', '/x', '--prod')
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('not in production', err)

    def test_usage_errors(self):
        for argv, why in ((('api', '-a', 'demo', 'api/x'), 'did you mean /api/x'),
                          (('api', '-a', 'demo', '/x', '-H', 'Authorization: Bearer mine'), 'set by the platform'),
                          (('api', '-a', 'demo', '/x', '-H', 'nocolon'), 'Name: value'),
                          (('api', '-a', 'demo', '/x', '-H', 'host: other-dev.lab.davidlarrimore.com'), 'Host is'),
                          (('api', '-a', 'demo', '/x', '-H', 'HOST: demo.davidlarrimore.com'), 'Host is'),
                          (('api', '-a', 'example.com/', '/'), 'not an app name'),
                          (('api', '-a', 'demo@example.com', '/'), 'not an app name'),
                          (('api', '-a', 'Demo', '/'), 'not an app name')):
            code, _, err = self.run_main(*argv)
            self.assertEqual(code, 2)
            self.assertIn(why, err)
        self.assertEqual(self.calls, [])

    def test_bad_input_never_reads_the_token(self):
        read = []
        with mock.patch.object(magehand, 'api_session_token', lambda below=300, need=0: read.append(1) or ('tok', 3000)):
            for argv in (('api', '-a', 'example.com/', '/'), ('api', '-a', 'demo', '/', '-H', 'Host: x')):
                self.assertEqual(self.run_main(*argv)[0], 2)
        self.assertEqual((read, self.calls), ([], []))

    def test_token_prints_only_the_token(self):
        asked = []
        with mock.patch.object(magehand, 'api_session_token', lambda below=300, need=0: asked.append((below, need)) or ('tok', 2400)):
            code, out, err = self.run_main('api', 'token')
            self.assertEqual((code, out, asked), (0, 'tok\n', [(600, 600)]))  # renewed first; 10 min required
            self.assertIn('40 min left', err)
            self.assertNotIn('tok', err.replace('token', ''))
            code, out, _ = self.run_main('api', 'token', '--json')
        result = json.loads(out)
        self.assertEqual((code, result['token'], result['seconds_left']), (0, 'tok', 2400))
        self.assertAlmostEqual(result['expires_at'], time.time() + 2400, delta=5)
        self.assertEqual(self.calls, [])  # nothing sent anywhere

    def test_token_when_signed_out(self):
        with mock.patch.object(magehand, 'api_session_token', self.real_session_token), \
                mock.patch.object(magehand, 'api_token', lambda renew=True, below=600, problem=None: (None, 0)), \
                mock.patch.object(magehand.sys.stdin, 'isatty', lambda: False):
            code, out, err = self.run_main('api', 'token')
        self.assertEqual((code, out), (1, ''))
        self.assertIn('magehand login', err)

    def refusal(self):
        return 302, {'Location': f'{magehand.AUTHENTIK}/application/o/authorize?redirect_uri=' + urllib.parse.quote(
            f'https://auth-dev.{magehand.LAB}/outpost.goauthentik.io/callback?X-authentik-auth-callback=true', safe='')}, b''

    def test_a_token_forward_auth_dropped_is_renewed_and_a_read_sent_again_once(self):
        asked = []
        with mock.patch.object(magehand, 'api_token', lambda rejected=None, problem=None: asked.append(rejected) or ('new', 3600)):
            self.replies = [self.refusal(), (200, {}, b'{}')]
            self.assertEqual(self.run_main('api', '-a', 'demo', '/x')[0], 0)
            self.assertEqual([m for _, m, _, _ in self.calls], ['GET'] * 2)
            self.assertEqual(self.calls[-1][2]['Authorization'], 'Bearer new')
            self.assertEqual(asked, ['tok'])
            self.calls.clear()
            self.replies = [self.refusal(), self.refusal()]
            self.run_main('api', '-a', 'demo', '/x')
            self.assertEqual(len(self.calls), 2)  # never a third

    def test_a_write_is_never_sent_twice_even_on_forward_auths_own_redirect(self):
        asked = []
        with mock.patch.object(magehand, 'api_token', lambda rejected=None, problem=None: asked.append(1) or ('new', 3600)):
            for extra in (('-d', '{}'), ('-X', 'DELETE'), ('-X', 'PUT'), ('-X', 'PATCH'), ('-X', 'POST')):
                self.calls.clear()
                self.replies = [self.refusal()]
                code, _, err = self.run_main('api', '-a', 'demo', '/x', *extra)
                self.assertEqual((code, len(self.calls), asked), (1, 1, []), extra)

    def test_a_write_gets_a_fresh_token_before_it_is_sent(self):
        with mock.patch.object(magehand, 'api_rejected', lambda token: token == 'tok'), \
                mock.patch.object(magehand, 'api_token', lambda rejected=None, problem=None: ('new', 3600)):
            self.replies = [(200, {}, b'{}')]
            self.assertEqual(self.run_main('api', '-a', 'demo', '/x', '-d', '{}')[0], 0)
        self.assertEqual([c[2]['Authorization'] for c in self.calls], ['Bearer new'])

    def test_a_failed_renewal_still_answers_in_json(self):
        def blip(rejected=None, problem=None):
            problem.append("authentik can't be reached to renew it (502)")
            return None, 0
        with mock.patch.object(magehand, 'api_rejected', lambda token: True), \
                mock.patch.object(magehand, 'api_token', blip):
            for extra, sent in ((('-d', '{}'), 0), ((), 1)):  # a write: before sending; a read: after the refusal
                self.calls.clear()
                self.replies = [self.refusal()]
                code, out, err = self.run_main('api', '-a', 'demo', '/x', '--json', *extra)
                self.assertEqual((code, json.loads(out)['error'], len(self.calls)), (1, 'renewal_failed', sent))
                self.assertIn('Try again shortly', err)
                self.assertNotIn('magehand login', err)

    def test_no_second_request_when_renewal_fails(self):
        self.replies = [self.refusal()]
        with mock.patch.object(magehand, 'api_token', lambda rejected=None, problem=None: (None, 0)):
            self.run_main('api', '-a', 'demo', '/x')
        self.assertEqual(len(self.calls), 1)

    def test_checking_and_renewing_the_token_do_not_spend_the_wake_budget(self):
        waking = (200, {}, b'<html>sablier waking</html>')
        for method, replies in (('POST', [waking, (200, {}, b'{}')]),
                                ('GET', [self.refusal(), waking, (200, {}, b'{}')])):
            clock = [1000.0]

            def slow_check(token, clock=clock):
                clock[0] += 15
                return True

            def slow_renewal(rejected=None, problem=None, clock=clock):
                clock[0] += 15
                return 'new', 3600
            self.calls.clear()
            self.replies = list(replies)
            with mock.patch.object(magehand.time, 'monotonic', lambda clock=clock: clock[0]), \
                    mock.patch.object(magehand, 'api_rejected', slow_check), \
                    mock.patch.object(magehand, 'api_token', slow_renewal), \
                    mock.patch.object(magehand, 'SABLIER_PAGE', __import__('re').compile(b'sablier')):
                code, _, err = self.run_main('api', '-a', 'demo', '/x', '-X', method, '--wait', '10')
            self.assertEqual((code, len(self.calls)), (0, len(replies)), err)

    def test_an_apps_own_redirect_never_sends_a_write_twice(self):
        asked = []
        for where in ('/done', f'{magehand.AUTHENTIK}/if/flow/sign-out/'):
            self.calls.clear()
            self.replies = [(302, {'Location': where}, b'')]
            with mock.patch.object(magehand, 'api_token', lambda rejected=None, problem=None: asked.append(1) or ('new', 3600)):
                self.run_main('api', '-a', 'demo', '/x', '-d', '{}')
            self.assertEqual((len(self.calls), asked), (1, []))

    def test_the_url_stays_on_the_apps_host(self):
        self.replies = [(200, {}, b'')] * 2
        for path in ('//example.com/x', '/@example.com'):
            self.assertEqual(self.run_main('api', '-a', 'demo', path)[0], 0)
        self.assertEqual({urllib.parse.urlsplit(c[0]).hostname for c in self.calls},
                         {'demo-dev.lab.davidlarrimore.com'})

    def test_in_an_app_checkout_only_that_app(self):
        with mock.patch.object(magehand, 'app_checkout', lambda root=None: 'mine'):
            code, _, err = self.run_main('api', '-a', 'other', '/x')
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn("mine's code", err)


class Status(unittest.TestCase):
    """status reads GitHub only: stages from a Build run, the deploy-dev PR and the latest release."""

    HEAD = 'd8b34766a6182b44b83fe9c7faeaee37b3746ba2'
    run_main = CommandLine.run_main
    IMAGE = 'ghcr.io/example/app@sha256:' + 'a' * 64

    def pr(self, number, state, sha=None, checks=(), merged='2026-10-11T02:31:58Z', title='deploy'):
        body = f'x\n<!-- homelab deploy-dev {sha or self.HEAD} {self.IMAGE} -->'
        return {'number': number, 'state': state, 'mergedAt': merged if state == 'MERGED' else None,
                'title': title, 'body': body, 'statusCheckRollup': [{'name': n, 'conclusion': c} for n, c in checks]}

    def build_run(self, event='pull_request', status='completed', conclusion='success', created='2026-10-11T02:29:36Z',
            path=APP_BUILD):
        return {'path': path, 'event': event, 'status': status, 'conclusion': conclusion, 'created_at': created,
                'run_started_at': created, 'updated_at': '2026-10-11T02:30:53Z', 'html_url': 'https://example.com/r'}

    def test_build_stage(self):
        built = magehand.build_stage([self.build_run()], self.HEAD)
        self.assertEqual(built['state'], 'ok')
        self.assertIn('1m17s', built['text'])
        self.assertIn('reused', built['text'])  # a squash merge's image is the PR build's
        self.assertEqual(magehand.build_stage([], self.HEAD)['state'], 'pending')
        self.assertEqual(magehand.build_stage([self.build_run(status='in_progress', conclusion=None)],
                                              self.HEAD)['state'], 'pending')
        self.assertEqual(magehand.build_stage([self.build_run(conclusion='failure')], self.HEAD)['state'], 'failed')

    def test_a_push_run_is_not_the_image_build(self):
        # push to main only runs the security scan: its success says nothing about the image...
        self.assertEqual(magehand.build_stage([self.build_run(event='push')], self.HEAD)['state'], 'pending')
        # ...and a failed dispatched build is reported even beside a successful push run
        runs = [self.build_run(event='push'), self.build_run(event='workflow_dispatch', conclusion='failure')]
        stage = magehand.build_stage(runs, self.HEAD)
        self.assertEqual(stage['state'], 'failed')
        self.assertIn('workflow_dispatch', stage['text'])
        # another workflow's run is ignored
        other = self.build_run(path='.github/workflows/other.yaml')
        self.assertEqual(magehand.build_stage([other], self.HEAD)['state'], 'pending')

    def test_deploy_stage(self):
        merged = magehand.deploy_stage([self.pr(122, 'MERGED')], self.HEAD)
        self.assertEqual((merged['state'], merged['pr']), ('ok', 122))
        self.assertIn('homelab-apps#122 merged 02:31Z', merged['text'])
        old = self.pr(119, 'MERGED', sha='1' * 40)
        self.assertEqual(magehand.deploy_stage([old], self.HEAD)['state'], 'pending')  # not for this commit yet
        open_pr = self.pr(122, 'OPEN', checks=[('scan', 'SUCCESS')])
        self.assertEqual(magehand.deploy_stage([open_pr], self.HEAD)['state'], 'pending')
        bad = self.pr(122, 'OPEN', checks=[('validate', 'FAILURE')])
        stage = magehand.deploy_stage([bad], self.HEAD)
        self.assertEqual(stage['state'], 'failed')
        self.assertIn('validate', stage['text'])
        self.assertEqual(magehand.deploy_stage([self.pr(122, 'CLOSED')], self.HEAD)['state'], 'failed')

    def test_a_closed_duplicate_after_the_merged_deploy_pr_is_not_a_failure(self):
        # mad-libs a7de361: homelab-apps#399 merged, then the homelab bot opened #400 for the same commit and closed it
        prs = [self.pr(400, 'CLOSED'), self.pr(399, 'MERGED')]  # gh lists newest first
        stage = magehand.deploy_stage(prs, self.HEAD)
        self.assertEqual((stage['state'], stage['pr']), ('ok', 399))
        # a newer open PR for the commit still wins over an older closed one
        prs = [self.pr(401, 'OPEN', checks=[('scan', 'SUCCESS')]), self.pr(400, 'CLOSED')]
        self.assertEqual(magehand.deploy_stage(prs, self.HEAD)['state'], 'pending')

    def test_prod_stage(self):
        prs = [{'number': 120, 'state': 'MERGED', 'title': 'elvis: release v1.2.0 to production'}]
        stage = magehand.prod_stage('v1.2.0', 3, prs)
        self.assertEqual(stage['state'], 'ok')
        self.assertIn('3 commits on main since v1.2.0', stage['text'])
        self.assertEqual(magehand.prod_stage(None, None, [])['state'], 'unknown')
        self.assertEqual(magehand.prod_stage('v1.3.0', 0, prs)['state'], 'unknown')

    def test_prod_matches_the_whole_tag_not_a_prefix(self):
        longer = [{'number': 5, 'state': 'MERGED', 'title': 'demo: release v1.2.01 to production'},
                  {'number': 6, 'state': 'MERGED', 'title': 'demo: release v1.2.10 to production'}]
        self.assertEqual(magehand.prod_stage('v1.2.0', 0, longer)['state'], 'unknown')
        self.assertEqual(magehand.prod_stage('v1.2.1', 0, longer)['state'], 'unknown')
        self.assertEqual(magehand.prod_stage('v1.2.10', 0, longer)['state'], 'ok')

    def test_release_eligibility_follows_the_controller(self):
        owner = magehand.OWNER
        mine = {'tag_name': 'v1.2.0', 'author': {'login': owner}}
        newer = [{'tag_name': 'v1.3.0', 'author': {'login': 'someone-else'}},
                 {'tag_name': 'v1.2.9', 'author': {'login': owner}, 'prerelease': True},
                 {'tag_name': 'v1.2.8', 'author': {'login': owner}, 'draft': True},
                 {'tag_name': 'nightly', 'author': {'login': owner}}]
        self.assertEqual(magehand.eligible_release(newer + [mine]), mine)
        self.assertIsNone(magehand.eligible_release(newer))
        self.assertEqual(magehand.eligible_release([{'tag_name': 'v2', 'author': {'login': owner}}])['tag_name'], 'v2')

    def test_failed_queries_are_errors_not_empty_results(self):
        names = ('gh_probe',)
        before = {n: getattr(magehand, n) for n in names}

        def probe(*args):
            if args[:2] == ('api', 'repos/davidlarrimore/demo/commits/main'):
                return 0, json.dumps({'sha': self.HEAD, 'commit': {'message': 'subject\n\nbody'}}), ''
            return 1, '', 'HTTP 403: rate limit exceeded'
        magehand.gh_probe = probe
        try:
            report = magehand.collect_status('davidlarrimore/demo', 'demo')
        finally:
            for n, v in before.items():
                setattr(magehand, n, v)
        self.assertEqual([s['state'] for s in report['stages']], ['error', 'error', 'error'])
        self.assertIn('rate limit', report['stages'][0]['text'])
        self.assertNotIn('no ', report['stages'][2]['text'].split(':')[0])  # not "no release yet"

    IMAGE_ID = 'docker-pullable://' + IMAGE

    def pod(self, name='app-1', image_id=None, ready=True, waiting=None, deleting=False, phase='Running'):
        status = {'ready': ready, 'imageID': self.IMAGE_ID if image_id is None else image_id,
                  'state': {'waiting': {'reason': waiting}} if waiting else {'running': {}}}
        meta = {'name': name}
        if deleting:
            meta['deletionTimestamp'] = '2026-10-12T00:00:00Z'
        return {'metadata': meta, 'status': {'phase': phase, 'containerStatuses': [status]}}

    def argo(self, sync='Synced', health='Healthy'):
        return {'status': {'sync': {'status': sync}, 'health': {'status': health}}}

    def test_pod_stage_ok_only_when_every_live_pod_runs_the_digest(self):
        ok = magehand.pod_stage({'items': [self.pod()]}, self.argo(), self.IMAGE)
        self.assertEqual(ok['state'], 'ok')
        self.assertIn('1/1 pods ready', ok['text'])
        old = self.pod('app-0', image_id='ghcr.io/example/app@sha256:' + 'b' * 64)
        rolling = magehand.pod_stage({'items': [self.pod(), old]}, self.argo(), self.IMAGE)
        self.assertEqual((rolling['state'], 'rolling out' in rolling['text']), ('pending', True))
        # a healthy older rollout is not the deploy
        self.assertEqual(magehand.pod_stage({'items': [old]}, self.argo(), self.IMAGE)['state'], 'pending')
        # a terminating old pod is ignored
        gone = self.pod('app-0', image_id='x', deleting=True)
        self.assertEqual(magehand.pod_stage({'items': [self.pod(), gone]}, self.argo(), self.IMAGE)['state'], 'ok')

    def block(self, name='db-0', ready=True, waiting=None):
        pod = self.pod(name, image_id='docker.io/library/postgres@sha256:' + 'c' * 64, ready=ready, waiting=waiting)
        pod['metadata']['labels'] = {'homelab.davidlarrimore.com/block': 'postgres'}
        return pod

    def test_pod_stage_building_blocks_run_their_own_image(self):
        items = {'items': [self.pod(), self.block()]}
        stage = magehand.pod_stage(items, self.argo(), self.IMAGE)
        self.assertEqual((stage['state'], '2/2 pods ready' in stage['text']), ('ok', True))
        # a block that is not ready yet holds the rollout back, and one that cannot start fails it
        waiting = magehand.pod_stage({'items': [self.pod(), self.block(ready=False)]}, self.argo(), self.IMAGE)
        self.assertEqual((waiting['state'], '1/2 pods ready' in waiting['text']), ('pending', True))
        crash = self.block(ready=False, waiting='CrashLoopBackOff')
        self.assertEqual(magehand.pod_stage({'items': [self.pod(), crash]}, self.argo(), self.IMAGE)['state'],
                         'failed')
        # blocks alone are not the app: wait for its pods
        self.assertEqual(magehand.pod_stage({'items': [self.block()]}, self.argo(), self.IMAGE)['state'], 'pending')

    def test_pod_stage_argo_and_failures(self):
        self.assertEqual(magehand.pod_stage({'items': [self.pod()]}, self.argo(sync='OutOfSync'),
                                            self.IMAGE)['state'], 'pending')
        self.assertEqual(magehand.pod_stage({'items': [self.pod(ready=False)]}, self.argo(), self.IMAGE)['state'],
                         'pending')
        self.assertEqual(magehand.pod_stage({'items': []}, self.argo(), self.IMAGE)['state'], 'pending')
        crash = self.pod(ready=False, waiting='CrashLoopBackOff')
        stage = magehand.pod_stage({'items': [crash]}, self.argo(), self.IMAGE)
        self.assertEqual(stage['state'], 'failed')
        self.assertIn('CrashLoopBackOff', stage['text'])
        pull = self.pod('app-2', image_id='', ready=False, waiting='ImagePullBackOff')
        pull['status']['containerStatuses'][0]['image'] = self.IMAGE  # not pulled yet: the declared image counts
        self.assertEqual(magehand.pod_stage({'items': [pull]}, self.argo(), self.IMAGE)['state'], 'failed')
        # an old pod that can't pull its OLD image has no imageID either: not this deploy's failure
        old_pull = self.pod('app-0', image_id='', ready=False, waiting='ImagePullBackOff')
        old_pull['status']['containerStatuses'][0]['image'] = 'ghcr.io/example/app@sha256:' + 'b' * 64
        self.assertEqual(magehand.pod_stage({'items': [old_pull, self.pod()]}, self.argo(), self.IMAGE)['state'],
                         'pending')
        # the pod spec's image is used when the status has none yet
        spec_only = self.pod('app-3', image_id='', ready=False, waiting='ErrImagePull')
        spec_only['spec'] = {'containers': [{'name': 'c', 'image': self.IMAGE}]}
        spec_only['status']['containerStatuses'][0]['name'] = 'c'
        self.assertEqual(magehand.pod_stage({'items': [spec_only]}, self.argo(), self.IMAGE)['state'], 'failed')
        # an old pod crash-looping while the new one comes up is the old rollout's business
        old = self.pod('app-0', image_id='ghcr.io/example/app@sha256:' + 'b' * 64, ready=False,
                       waiting='CrashLoopBackOff')
        self.assertEqual(magehand.pod_stage({'items': [old]}, self.argo(), self.IMAGE)['state'], 'pending')

    def test_unreadable_argo_is_not_a_verified_rollout(self):
        stage = magehand.pod_stage({'items': [self.pod()]}, None, self.IMAGE, 'Error: forbidden')
        self.assertEqual(stage['state'], 'unknown')
        self.assertIn('Argo not checked (Error: forbidden)', stage['text'])
        # pods that are still rolling out keep --watch waiting, whatever Argo says
        old = self.pod('app-0', image_id='ghcr.io/example/app@sha256:' + 'b' * 64)
        self.assertEqual(magehand.pod_stage({'items': [old]}, None, self.IMAGE, 'forbidden')['state'], 'pending')
        deploy = {'digest': 'sha256:aaaa', 'image': self.IMAGE}
        saved = magehand.kubectl_json
        magehand.kubectl_json = lambda *a: (({'items': [self.pod()]}, None) if a[0] == 'pods'
                                            else (None, 'applications.argoproj.io is forbidden'))
        try:
            stage = magehand.dev_stage('demo', deploy)
        finally:
            magehand.kubectl_json = saved
        self.assertEqual(stage['state'], 'unknown')
        self.assertIn('forbidden', stage['text'])

    def lifecycle(self, repo=None, files=('app.yaml', 'base', 'dev'), registered=True, unreadable=None):
        """REAL_LIFECYCLE for demo, with its repo's setup, the deploy/ files on main and registration given."""
        state = dict({'bot': 'write', 'ruleset': 'ok', 'ruleset_detail': '', 'checks': 'ok', 'checks_detail': '',
                      'private': True, 'archived': False, 'alerts': 'on'},
                     **(repo or {}))
        main = {'deploy': ['app.yaml'] if 'app.yaml' in files else [],
                'deploy/base': ['deployment.yaml'] if 'base' in files else [],
                'deploy/dev': ['kustomization.yaml'] if 'dev' in files else []}
        listing = unreadable or (lambda repo, path, ref='main': (main[path], None))
        spec = registered if isinstance(registered, dict) else \
            {'services': {'db': {'type': 'postgres'}}} if registered else None
        lookup = (lambda name: (None, registered)) if isinstance(registered, str) else (lambda name: (spec, None))
        with mock.patch.object(magehand, 'repo_state', lambda repo: state), \
                mock.patch.object(magehand, 'github_listing', listing), \
                mock.patch.object(magehand, 'registration_lookup', lookup):
            return {st['stage']: st for st in REAL_LIFECYCLE('davidlarrimore/demo', 'demo')}

    def test_lifecycle_of_a_set_up_registered_app(self):
        stages = self.lifecycle()
        self.assertEqual([st['state'] for st in stages.values()], ['ok', 'ok', 'ok'])
        self.assertIn('blocks: db (postgres)', stages['register']['text'])

    def test_lifecycle_repo_stage(self):
        broken = self.lifecycle({'bot': 'missing', 'ruleset': 'missing'})['repo']
        self.assertEqual(broken['state'], 'failed')
        self.assertIn("review can't be requested", broken['text'])
        self.assertEqual(broken['next'], 'ask the owner to run `magehand new demo` (it repairs the repo)')
        self.assertIn('it is public', self.lifecycle({'private': False})['repo']['text'])
        weak = self.lifecycle({'ruleset': 'weak', 'ruleset_detail': "enforcement is 'disabled'"})['repo']
        self.assertEqual((weak['state'], weak['next']), ('failed', "ask the owner to fix the ruleset in the repo's Settings > Rules"))
        self.assertEqual(self.lifecycle({'bot': 'invited'})['repo']['state'], 'pending')
        unchecked = self.lifecycle({'checks': 'missing'})['repo']
        self.assertEqual(unchecked['state'], 'failed')
        self.assertIn("failing checks don't stop a merge", unchecked['text'])
        bypass = self.lifecycle({'checks': 'weak', 'checks_detail': 'bypass list'})['repo']
        self.assertEqual((bypass['state'], bypass['next']),
                         ('failed', "ask the owner to fix the required checks in the repo's Settings > Rules"))
        self.assertEqual(self.lifecycle({'checks': None})['repo']['state'], 'unknown')
        # The homelab bot can't read the ruleset: unknown, never failed
        self.assertEqual(self.lifecycle({'ruleset': None})['repo']['state'], 'unknown')
        self.assertEqual(self.lifecycle({'archived': True, 'bot': None})['repo']['state'], 'unknown')

    def test_lifecycle_before_the_first_deploy(self):
        stages = self.lifecycle(files=('app.yaml',), registered=False)
        self.assertEqual(stages['config']['state'], 'pending')
        self.assertIn('deploy/base/, deploy/dev/', stages['config']['text'])
        self.assertIsNone(stages['register']['next'])  # config's step comes first
        merged = self.lifecycle(registered=False)['register']
        self.assertEqual((merged['state'], merged['next']), ('pending', '`magehand status demo --watch`'))
        report = {'app': 'demo', 'stages': list(self.lifecycle(files=(), registered=False).values())
                  + [{'stage': 'build', 'state': 'pending', 'text': ''}]}
        self.assertIn('write them', magehand.status_next(report, False, False))  # the first stage's step wins

    def test_a_failed_lookup_is_an_error_not_missing_config(self):
        stages = self.lifecycle(unreadable=lambda repo, path, ref='main': (None, 'HTTP 503'))
        self.assertEqual(stages['config']['state'], 'error')
        self.assertIn('cannot read deploy/ on main (deploy: HTTP 503)', stages['config']['text'])
        self.assertIn('access problem', stages['config']['next'])

    def test_github_listing_tells_missing_from_unreadable(self):
        for answer, expected in (((0, '[{"name": "app.yaml"}]', ''), (['app.yaml'], None)),
                                 ((1, '', 'gh: Not Found (HTTP 404)'), ([], None)),
                                 ((1, '', 'gh: API rate limit exceeded (HTTP 403)'),
                                  (None, 'gh: API rate limit exceeded (HTTP 403)')),
                                 ((None, '', 'gh did not answer'), (None, 'gh did not answer'))):
            with mock.patch.object(magehand, 'gh_probe', lambda *a, answer=answer: answer):
                self.assertEqual(magehand.github_listing('o/r', 'deploy'), expected, answer)

    def test_registration_lookup_tells_unregistered_from_unreadable(self):
        missing = (1, '', 'gh: Not Found (HTTP 404)')
        for file, repo, expected in (((0, 'services: {}\n', ''), None, ({'services': {}}, None)),
                                     (missing, (0, 'davidlarrimore/homelab-apps\n', ''), (None, None)),
                                     # a 404 for homelab-apps itself: this account can't see it, not "unregistered"
                                     (missing, missing, (None, 'cannot see davidlarrimore/homelab-apps '
                                                                '(gh: Not Found (HTTP 404))')),
                                     ((1, '', 'HTTP 502'), None, (None, 'HTTP 502')),
                                     ((0, '- a list\n', ''), None, (None, 'apps/demo/app.yaml is not a mapping')),
                                     ((0, 'a: [\n', ''), None, (None, 'apps/demo/app.yaml is not valid YAML'))):
            answer = lambda *a, file=file, repo=repo: file if 'contents' in ' '.join(a) else repo  # noqa: E731
            with mock.patch.object(magehand, 'gh_probe', answer), mock.patch.object(magehand, 'APPS_DIR', None):
                self.assertEqual(magehand.registration_lookup('demo'), expected, file)

    def test_lifecycle_older_layouts_and_errors(self):
        # registered, deployment in homelab-apps: no deploy/ in the repo is not pending forever
        legacy = self.lifecycle(files=(), registered={'services': {}})
        self.assertEqual(legacy['config']['state'], 'unknown')
        self.assertIn('homelab-apps apps/demo/', legacy['config']['text'])
        # pinned to the repo but deploy/ gone from main: the next deploy breaks
        pinned = self.lifecycle(files=('app.yaml',), registered={'source': {'repo': 'demo', 'ref': 'a' * 40,
                                                                             'image': 'x'}, 'services': {}})
        self.assertEqual(pinned['config']['state'], 'failed')
        # the registration couldn't be read: an error, and config doesn't claim deploy/ is missing
        unreadable = self.lifecycle(registered='HTTP 502')
        self.assertEqual(unreadable['register']['state'], 'error')
        stages = self.lifecycle(unreadable=lambda repo, path, ref='main': (None, 'HTTP 503'), registered=False)
        self.assertEqual(stages['register']['text'], 'not registered yet')

    def test_a_partial_deploy_dir_is_not_the_older_layout(self):
        partial = self.lifecycle(files=('app.yaml', 'base'), registered={'services': {}})['config']
        self.assertEqual(partial['state'], 'failed')
        self.assertIn('deploy/dev/', partial['text'])

    def test_a_public_repo_gets_the_visibility_command(self):
        public = self.lifecycle({'private': False})['repo']
        self.assertIn('--visibility private', public['next'])

    def test_a_lifecycle_error_mid_watch_does_not_end_the_watch(self):
        answers = [[{'stage': 'register', 'state': 'pending', 'text': '', 'next': 'w'}],
                   [{'stage': 'config', 'state': 'error', 'text': 'gh did not answer', 'next': 'fix'}],
                   [{'stage': 'register', 'state': 'ok', 'text': 'registered'}]]
        calls, polls = [], []

        def collect(*a, **k):
            polls.append(1)
            return {'app': 'demo', 'repo': 'o/demo', 'commit': 'a' * 40, 'subject': 's',
                    'stages': [{'stage': 'build', 'state': 'ok', 'text': ''}, {'stage': 'deploy', 'state': 'ok', 'text': ''}]}
        with mock.patch.object(magehand, 'status_target', lambda name=None: ('demo', 'o/demo')), \
                mock.patch.object(magehand, 'lifecycle_stages',
                                  lambda repo, name: calls.append(1) or answers[min(len(calls), 3) - 1]), \
                mock.patch.object(magehand, 'collect_status', collect):
            code, out, _ = CommandLine.run_main(self, 'status', '--watch', '--interval', '0', '--json')
        self.assertEqual((code, json.loads(out)['ok'], len(calls)), (0, True, 3))

    def test_watch_reads_the_lifecycle_again_when_main_moves(self):
        first = [{'stage': 'config', 'state': 'ok', 'text': 'deploy/ on main (app.yaml, base/, dev/)'}]
        second = [{'stage': 'config', 'state': 'ok', 'text': 'deploy/ on main (app.yaml, base/, dev/, prod/)'}]
        calls, polls = [], []

        def collect(*a, **k):
            polls.append(1)
            done = len(polls) > 1
            return {'app': 'demo', 'repo': 'o/demo', 'commit': ('b' if done else 'a') * 40, 'subject': 's',
                    'stages': [{'stage': 'build', 'state': 'ok', 'text': ''},
                               {'stage': 'deploy', 'state': 'ok' if done else 'pending', 'text': ''}]}
        with mock.patch.object(magehand, 'status_target', lambda name=None: ('demo', 'o/demo')), \
                mock.patch.object(magehand, 'lifecycle_stages',
                                  lambda repo, name: calls.append(1) or (first if len(calls) == 1 else second)), \
                mock.patch.object(magehand, 'collect_status', collect):
            code, out, _ = CommandLine.run_main(self, 'status', '--watch', '--interval', '0', '--json')
        report = json.loads(out)
        self.assertEqual((code, len(calls)), (0, 2))
        self.assertIn('prod/', report['stages'][0]['text'])  # the lifecycle of the commit it ended on

    def test_status_prefers_the_registered_repo(self):
        with mock.patch.object(magehand, 'repo_root', lambda name: pathlib.Path('/x')), \
                mock.patch.object(magehand, 'remote_repo', lambda root=None: 'myfork'), \
                mock.patch.object(magehand, 'registration_lookup', lambda name: ({'source': {'repo': 'demo'}}, None)):
            self.assertEqual(magehand.status_target('demo'), ('demo', 'davidlarrimore/demo'))

    def test_a_failure_outranks_a_stage_that_is_only_waiting(self):
        report = {'app': 'demo', 'stages': [
            {'stage': 'register', 'state': 'pending', 'text': '', 'next': '`magehand status demo --watch`'},
            {'stage': 'build', 'state': 'failed', 'text': ''}]}
        self.assertIn('fix the failed build', magehand.status_next(report, True, False))

    def test_a_setup_problem_does_not_stop_the_watch(self):
        broken = [{'stage': 'repo', 'state': 'failed', 'text': 'not set up', 'next': 'ask the owner'}]
        polls = []

        def collect(*a, **k):
            polls.append(1)
            state = 'ok' if len(polls) > 1 else 'pending'
            return {'app': 'demo', 'repo': 'o/demo', 'commit': 'a' * 40, 'subject': 's',
                    'stages': [{'stage': 'build', 'state': 'ok', 'text': ''},
                               {'stage': 'deploy', 'state': state, 'text': ''}]}
        with mock.patch.object(magehand, 'status_target', lambda name=None: ('demo', 'o/demo')), \
                mock.patch.object(magehand, 'lifecycle_stages', lambda repo, name: broken), \
                mock.patch.object(magehand, 'collect_status', collect):
            code, out, _ = CommandLine.run_main(self, 'status', '--watch', '--interval', '0', '--json')
        report = json.loads(out)
        self.assertEqual((code, len(polls), report['ok'], report['next']), (1, 2, False, 'ask the owner'))

    def test_watch_refreshes_a_pending_registration(self):
        # Registered while watching: status must notice, not finish "ok" with a stale pending line.
        answers = [[{'stage': 'register', 'state': 'pending', 'text': 'not registered yet', 'next': 'watch'}],
                   [{'stage': 'register', 'state': 'ok', 'text': 'registered'}]]
        calls = []
        ok = {'app': 'demo', 'repo': 'o/demo', 'commit': 'a' * 40, 'subject': 's',
              'stages': [{'stage': 'build', 'state': 'ok', 'text': ''}, {'stage': 'deploy', 'state': 'ok', 'text': ''}]}
        with mock.patch.object(magehand, 'status_target', lambda name=None: ('demo', 'o/demo')), \
                mock.patch.object(magehand, 'lifecycle_stages', lambda repo, name: calls.append(1) or answers[min(len(calls), 2) - 1]), \
                mock.patch.object(magehand, 'collect_status', lambda *a, **k: json.loads(json.dumps(ok))):
            code, out, _ = CommandLine.run_main(self, 'status', '--watch', '--interval', '0', '--json')
        report = json.loads(out)
        self.assertEqual((code, report['ok'], len(calls)), (0, True, 2))
        self.assertEqual(report['stages'][0]['state'], 'ok')
        # still pending when the time runs out: not ok
        with mock.patch.object(magehand, 'status_target', lambda name=None: ('demo', 'o/demo')), \
                mock.patch.object(magehand, 'lifecycle_stages', lambda repo, name: answers[0]), \
                mock.patch.object(magehand, 'collect_status', lambda *a, **k: json.loads(json.dumps(ok))):
            code, out, _ = CommandLine.run_main(self, 'status', '--json')
        self.assertFalse(json.loads(out)['ok'])

    def test_watch_waits_for_a_pending_invitation(self):
        invited = [{'stage': 'repo', 'state': 'pending', 'text': 'invited', 'next': 'wait'}]
        accepted = [{'stage': 'repo', 'state': 'ok', 'text': 'set up'}]
        ok = {'app': 'demo', 'repo': 'o/demo', 'commit': 'a' * 40, 'subject': 's',
              'stages': [{'stage': 'build', 'state': 'ok', 'text': ''}, {'stage': 'deploy', 'state': 'ok', 'text': ''}]}
        for answers, watch, done in (([invited, accepted], ['--watch', '--interval', '0'], True),
                                     ([invited], ['--watch', '--interval', '0', '--timeout', '0'], False)):
            calls = []
            with mock.patch.object(magehand, 'status_target', lambda name=None: ('demo', 'o/demo')), \
                    mock.patch.object(magehand, 'lifecycle_stages',
                                      lambda repo, name: calls.append(1) or answers[min(len(calls), len(answers)) - 1]), \
                    mock.patch.object(magehand, 'collect_status', lambda *a, **k: json.loads(json.dumps(ok))):  # noqa: B023
                code, out, _ = CommandLine.run_main(self, 'status', *watch, '--json')
            report = json.loads(out)
            self.assertEqual(report['ok'], done, answers)
            self.assertEqual(report['stages'][0]['state'], 'ok' if done else 'pending')
            if done:
                self.assertEqual((code, len(calls)), (0, 2))
            else:
                self.assertEqual(code, 1)  # timed out still invited

    def test_status_finds_a_new_app_without_its_deployment(self):
        with mock.patch.object(magehand, 'repo_root', lambda name: pathlib.Path('/x')), \
                mock.patch.object(magehand, 'remote_repo', lambda root=None: 'ai-learning-catalog'), \
                mock.patch.object(magehand, 'registration_lookup', lambda name: (None, None)), \
                mock.patch.object(magehand, 'load_app', lambda *a, **k: self.fail('loaded the Deployment')):
            self.assertEqual(magehand.status_target('ai-learning-catalog'),
                             ('ai-learning-catalog', 'davidlarrimore/ai-learning-catalog'))
        with mock.patch.object(magehand, 'repo_root', lambda name: None), \
                mock.patch.object(magehand, 'registration_lookup', lambda name: (None, None)), \
                self.assertRaises(SystemExit):
            magehand.status_target('nope')

    def test_a_repo_not_set_up_fails_status(self):
        failed = [{'stage': 'repo', 'state': 'failed', 'text': 'not set up', 'next': 'ask the owner'}]
        with mock.patch.object(magehand, 'lifecycle_stages', lambda repo, name: failed):
            code, report, _ = self.status_with()
        self.assertEqual((code, report['stages'][0]['stage'], report['next']), (1, 'repo', 'ask the owner'))

    def test_dev_stage_without_a_cluster_says_why_and_does_not_block(self):
        deploy = {'digest': 'sha256:aaaa', 'image': self.IMAGE}
        saved = magehand.kubectl_json
        try:
            magehand.kubectl_json = lambda *a: (None, 'kubectl is not installed')
            stage = magehand.dev_stage('demo', deploy)
            self.assertEqual(stage['state'], 'unknown')
            self.assertIn('not visible from this machine (kubectl is not installed: normal on a laptop)', stage['text'])
            magehand.kubectl_json = lambda *a: (None, 'The connection to the server localhost:8080 was refused')
            self.assertIn('not visible from this machine (no cluster access', magehand.dev_stage('demo', deploy)['text'])
            magehand.kubectl_json = lambda *a: (None, 'Forbidden: pods is forbidden')
            self.assertIn('not checked (Forbidden', magehand.dev_stage('demo', deploy)['text'])
            self.assertIn('--no-cluster', magehand.dev_stage('demo', deploy, cluster=False)['text'])
            magehand.kubectl_json = lambda *a: (({'items': [self.pod()]} if a[0] == 'pods' else self.argo()), None)
            self.assertEqual(magehand.dev_stage('demo', deploy)['state'], 'ok')
        finally:
            magehand.kubectl_json = saved

    def recorded(self, state, image=None, description='', statuses=True, error=None, payload=None):
        """A gh_query stub: GitHub's answer for one platform Deployment of HEAD with `state` as its newest status
        (`payload` replaces the platform's)."""
        def query(*args):
            path = args[1]
            if error:
                return None, error
            if '/statuses' in path:
                return ([{'state': state, 'description': description, 'created_at': '2026-10-24T09:15:00Z'}]
                        if statuses else []), None
            if 'deployments?' in path:
                self.asked = path
                mine = {'image': image or self.IMAGE, 'application': 'demo-dev'} if payload is None else payload
                return [{'id': 3, 'payload': mine, 'created_at': '2026-10-24T09:10:00Z'}], None
            return None, 'unexpected ' + path
        return query

    def dev(self, recorded, kubectl=(None, 'kubectl is not installed')):
        deploy = {'digest': 'sha256:aaaa', 'image': self.IMAGE}
        with mock.patch.object(magehand, 'gh_query', recorded), \
                mock.patch.object(magehand, 'kubectl_json', lambda *a: kubectl):
            return magehand.dev_stage('demo', deploy, repo='davidlarrimore/demo', head=self.HEAD)

    def test_dev_reads_the_platforms_deployment_from_any_machine(self):
        stage = self.dev(self.recorded('success'))
        self.assertEqual(stage['state'], 'ok')
        self.assertIn('running sha256:aaaa (the platform saw every pod Ready, 09:15Z)', stage['text'])
        self.assertIn(f'environment=dev&sha={self.HEAD}', self.asked)

    def test_dev_failure_and_rollout_from_the_deployment_without_a_cluster(self):
        stage = self.dev(self.recorded('failure', description="it doesn't run d8b3476 after 20 minutes"))
        self.assertEqual(stage['state'], 'failed')
        self.assertIn("it doesn't run d8b3476 after 20 minutes (the platform, 09:15Z)", stage['text'])
        self.assertEqual(self.dev(self.recorded('in_progress'))['state'], 'pending')
        self.assertEqual(self.dev(self.recorded('x', statuses=False))['state'], 'pending', 'no status yet: pending')

    def test_dev_prefers_the_pods_to_a_failure_when_it_can_read_them(self):
        pods = lambda *a: (({'items': [self.pod()]} if a[0] == 'pods' else self.argo()), None)  # noqa: E731
        deploy = {'digest': 'sha256:aaaa', 'image': self.IMAGE}
        with mock.patch.object(magehand, 'gh_query', self.recorded('failure')), \
                mock.patch.object(magehand, 'kubectl_json', pods):
            self.assertEqual(magehand.dev_stage('demo', deploy, repo='davidlarrimore/demo', head=self.HEAD)['state'], 'ok')

    def test_current_pods_win_over_a_recorded_success(self):
        crashing = lambda *a: (({'items': [self.pod(ready=False, waiting='CrashLoopBackOff')]} if a[0] == 'pods'  # noqa: E731
                                else self.argo(health='Degraded')), None)
        deploy = {'digest': 'sha256:aaaa', 'image': self.IMAGE}
        with mock.patch.object(magehand, 'gh_query', self.recorded('success')), \
                mock.patch.object(magehand, 'kubectl_json', crashing):
            stage = magehand.dev_stage('demo', deploy, repo='davidlarrimore/demo', head=self.HEAD)
        self.assertEqual(stage['state'], 'failed')
        self.assertIn('CrashLoopBackOff', stage['text'])
        with mock.patch.object(magehand, 'gh_query', self.recorded('success')), \
                mock.patch.object(magehand, 'kubectl_json', lambda *a: ({'items': []} if a[0] == 'pods' else self.argo(), None)):
            self.assertEqual(magehand.dev_stage('demo', deploy, repo='davidlarrimore/demo', head=self.HEAD)['state'],
                             'pending', 'no pods now: not running, whatever was recorded')

    def asleep_cluster(self, replicas=0, pods_after_wake=None):
        """kubectl answers for a dev Sablier has put to sleep; after a wake, `pods_after_wake` (else none)."""
        woken = {'n': 0}

        def kubectl(*a):
            if a[0] == 'pods':
                return {'items': pods_after_wake if woken['n'] else []}, None
            if a[0] == 'deployments':
                return {'items': [{'metadata': {'name': 'demo', 'labels': {magehand.SLEEP_LABEL: 'true'}},
                                   'spec': {'replicas': replicas}}]}, None
            return self.argo(), None
        return kubectl, woken

    def test_asleep_dev_counts_as_running_when_the_platform_recorded_it(self):
        kubectl, woken = self.asleep_cluster()
        deploy = {'digest': 'sha256:aaaa', 'image': self.IMAGE}
        with mock.patch.object(magehand, 'gh_query', self.recorded('success')), \
                mock.patch.object(magehand, 'kubectl_json', kubectl), \
                mock.patch.object(magehand, 'wake_dev') as wake:
            stage = magehand.dev_stage('demo', deploy, repo='davidlarrimore/demo', head=self.HEAD, wake=True)
        self.assertEqual((stage['state'], stage.get('asleep')), ('ok', True))
        self.assertIn('asleep (idle); ran sha256:aaaa with every pod Ready (09:15Z', stage['text'])
        wake.assert_not_called()  # the record is the proof: nothing to wake

    def test_asleep_dev_without_a_record_says_so_or_is_woken_by_release(self):
        deploy = {'digest': 'sha256:aaaa', 'image': self.IMAGE}
        kubectl, woken = self.asleep_cluster()
        with mock.patch.object(magehand, 'gh_query', self.recorded('x', statuses=False)), \
                mock.patch.object(magehand, 'kubectl_json', kubectl), \
                mock.patch.object(magehand, 'wake_dev') as wake:
            stage = magehand.dev_stage('demo', deploy, repo='davidlarrimore/demo', head=self.HEAD)
        self.assertEqual(stage['state'], 'pending')
        self.assertIn('asleep (idle), and the platform has no record', stage['text'])
        wake.assert_not_called()  # status reads; only release wakes
        kubectl, woken = self.asleep_cluster(pods_after_wake=[self.pod()])

        def wake(name):
            woken['n'] += 1
            return True
        with mock.patch.object(magehand, 'gh_query', self.recorded('x', statuses=False)), \
                mock.patch.object(magehand, 'kubectl_json', kubectl), mock.patch.object(magehand, 'wake_dev', wake), \
                mock.patch.object(magehand.time, 'sleep'), contextlib.redirect_stderr(io.StringIO()) as err:
            stage = magehand.dev_stage('demo', deploy, repo='davidlarrimore/demo', head=self.HEAD, wake=True)
        self.assertEqual((stage['state'], woken['n']), ('ok', 1))
        self.assertIn('demo-dev is asleep and has no record of sha256:aaaa running: waking it', err.getvalue())

    def test_the_wake_wait_reads_argo_again(self):
        # Review: an Application that was Progressing when dev was woken must be read again, or the wait never
        # ends ok; and a problem that appears during the wait is reported.
        deploy = {'digest': 'sha256:aaaa', 'image': self.IMAGE}
        broken = {**self.argo(), 'spec': {'source': {'repoURL': 'https://github.com/davidlarrimore/demo.git'}},
                  'status': {**self.argo()['status'], 'conditions': [{'type': 'ComparisonError', 'message':
                             'repository not found: https://github.com/davidlarrimore/demo.git'}]}}
        for later, want in ((self.argo(), 'ok'), (broken, 'failed')):
            woken = {'n': 0}
            apps = [self.argo(health='Progressing')]

            def kubectl(*a):
                if a[0] == 'pods':
                    return {'items': [self.pod()] if woken['n'] else []}, None  # noqa: B023
                if a[0] == 'deployments':
                    return {'items': [{'metadata': {'name': 'demo', 'labels': {magehand.SLEEP_LABEL: 'true'}},
                                       'spec': {'replicas': 0}}]}, None
                return (apps.pop(0) if apps else later), None  # noqa: B023

            def wake(name):
                woken['n'] += 1  # noqa: B023
                return True
            with mock.patch.object(magehand, 'gh_query', self.recorded('x', statuses=False)), \
                    mock.patch.object(magehand, 'kubectl_json', kubectl), mock.patch.object(magehand, 'wake_dev', wake), \
                    mock.patch.object(magehand.time, 'sleep'), contextlib.redirect_stderr(io.StringIO()):
                stage = magehand.dev_stage('demo', deploy, repo='davidlarrimore/demo', head=self.HEAD, wake=True)
            self.assertEqual(stage['state'], want, later)

    def test_no_pods_without_sleep_is_still_pending(self):
        # Scaled to 0 by hand, or not labelled for sleep: not asleep, so a record does not stand in for pods.
        deploy = {'digest': 'sha256:aaaa', 'image': self.IMAGE}
        for kubectl in (self.asleep_cluster(replicas=1)[0],
                        lambda *a: ({'items': [{'metadata': {'name': 'demo'}, 'spec': {'replicas': 0}}]}
                                    if a[0] == 'deployments' else {'items': []} if a[0] == 'pods' else self.argo(), None)):
            with mock.patch.object(magehand, 'gh_query', self.recorded('success')), \
                    mock.patch.object(magehand, 'kubectl_json', kubectl):
                stage = magehand.dev_stage('demo', deploy, repo='davidlarrimore/demo', head=self.HEAD, wake=True)
            self.assertEqual(stage['state'], 'pending')
            self.assertNotIn('asleep', stage['text'])

    def test_only_the_platforms_own_records_count(self):
        for payload in ('a string payload', {}, {'image': self.IMAGE}, {'image': self.IMAGE, 'application': 'other-dev'},
                        {'application': 'demo-dev'}, {'image': 'ghcr.io/example/app@sha256:' + 'b' * 64,
                                                      'application': 'demo-dev'}):
            with self.subTest(payload=payload):
                stage = self.dev(self.recorded('success', payload=payload))
                self.assertEqual(stage['state'], 'unknown')
                self.assertIn('not visible from this machine', stage['text'])

    def test_dev_without_a_usable_deployment_is_as_before(self):
        for recorded in (self.recorded('success', image='ghcr.io/example/app@sha256:' + 'b' * 64),
                         self.recorded('success', error='HTTP 403'), self.recorded('inactive')):
            stage = self.dev(recorded)
            self.assertEqual(stage['state'], 'unknown')
            self.assertIn('not visible from this machine', stage['text'])

    def test_prod_shows_what_the_platform_saw_run(self):
        merged = magehand.prod_stage('v1.2.0', 3, [{'number': 1, 'state': 'MERGED',
                                                    'title': 'demo: release v1.2.0 to production'}])
        at = '2026-10-24T09:15:00Z'
        running = magehand.prod_running(merged, {'state': 'success', 'description': '', 'at': at})
        self.assertEqual((running['state'], running['text']),
                         ('ok', 'v1.2.0 running (the platform saw every pod Ready, 09:15Z)  (3 commits on main since v1.2.0)'))
        failed = magehand.prod_running(merged, {'state': 'failure', 'description': 'it gave up', 'at': at})
        self.assertEqual(failed['state'], 'failed')
        self.assertIn('v1.2.0: it gave up', failed['text'])
        self.assertEqual(magehand.prod_running(merged, {'state': 'in_progress', 'description': '', 'at': at})['state'],
                         'pending')
        self.assertIs(magehand.prod_running(merged, None), merged)

    def test_watch_waits_for_the_pods_and_ignores_unreadable_ones(self):
        names = ('status_target', 'collect_status', 'time')
        before = {n: getattr(magehand, n) for n in names}
        magehand.status_target = lambda name=None: ('demo', 'davidlarrimore/demo')
        magehand.time = type('T', (), {'monotonic': staticmethod(lambda: 0), 'sleep': staticmethod(lambda s: None)})
        seen = []
        script = [['ok', 'ok', 'pending'], ['ok', 'ok', 'ok']]

        def collect(repo, name, cluster=True):
            build, deploy, dev = script[min(len(seen), len(script) - 1)]
            seen.append(1)
            return {'app': name, 'repo': repo, 'commit': self.HEAD, 'subject': 's',
                    'stages': [{'stage': 'build', 'state': build, 'text': 'b'},
                               {'stage': 'deploy', 'state': deploy, 'text': 'd'},
                               {'stage': 'dev', 'state': dev, 'text': 'p'}]}
        magehand.collect_status = collect
        try:
            code, out, _ = self.run_main('status', '-a', 'demo', '--watch')
            self.assertEqual((code, len(seen)), (0, 2))  # waited one round for the pods
            script[:] = [['ok', 'ok', 'unknown']]  # no kubectl: build and deploy decide
            seen.clear()
            self.assertEqual(self.run_main('status', '-a', 'demo', '--watch')[0], 0)
            script[:] = [['ok', 'ok', 'failed']]
            self.assertEqual(self.run_main('status', '-a', 'demo', '--watch')[0], 1)
        finally:
            for n, v in before.items():
                setattr(magehand, n, v)

    def status_with(self, deploy_checks=(), fail=None, prod=None):
        """Run `status` through a fake gh: an app whose build and release are fine, a dev deploy PR with
        `deploy_checks`, the platform's production Deployment of v1.2.0 in state `prod` (None: none), and every
        query whose arguments contain `fail` (a string) failing."""
        owner = magehand.OWNER
        run = self.build_run()

        def probe(*args):
            line = ' '.join(args)
            if fail and fail in line:
                return 1, '', 'HTTP 403: forbidden'
            if line.endswith('/commits/main'):
                return 0, json.dumps({'sha': self.HEAD, 'commit': {'message': 'subject', 'tree': {'sha': 't'}}}), ''
            if line.endswith('/pulls'):
                return 0, '[]', ''
            if f'/commits/{self.HEAD}' in line:
                return 0, json.dumps({'sha': self.HEAD, 'commit': {'tree': {'sha': 't'}}}), ''
            if '/actions/runs' in line:
                return 0, json.dumps({'workflow_runs': [run]}), ''
            if 'deploy-dev/' in line:
                pr = self.pr(122, 'OPEN', checks=())
                pr['statusCheckRollup'] = list(deploy_checks)
                return 0, json.dumps([pr]), ''
            if 'deploy-prod/' in line:
                return 0, json.dumps([{'number': 120, 'state': 'MERGED',
                                       'title': 'demo: release v1.2.0 to production'}]), ''
            if '/releases' in line:
                return 0, json.dumps([{'tag_name': 'v1.2.0', 'author': {'login': owner}}]), ''
            if '/compare/' in line:
                return 0, json.dumps({'ahead_by': 2}), ''
            if line.endswith('/commits/v1.2.0'):
                return 0, json.dumps({'sha': 'f' * 40}), ''
            if prod and f'deployments?environment=production&sha={"f" * 40}' in line:
                return 0, json.dumps([{'id': 4, 'payload': {'application': 'demo-prod', 'image': 'x'}}]), ''
            if prod and '/deployments/4/statuses' in line:
                return 0, json.dumps([{'state': prod, 'description': 'it gave up', 'created_at': '2026-10-24T09:15:00Z'}]), ''
            return 1, '', 'unexpected: ' + line
        names = ('status_target', 'gh_probe')
        before = {n: getattr(magehand, n) for n in names}
        magehand.status_target = lambda name=None: ('demo', 'davidlarrimore/demo')
        magehand.gh_probe = probe
        try:
            code, out, err = self.run_main('status', '-a', 'demo', '--json')
        finally:
            for n, v in before.items():
                setattr(magehand, n, v)
        return code, json.loads(out), err

    def test_a_failed_production_rollout_fails_status(self):
        code, report, _ = self.status_with(prod='failure')
        prod = report['stages'][-1]
        self.assertEqual((code, report['ok'], prod['state']), (1, False, 'failed'))
        self.assertIn('v1.2.0: it gave up', prod['text'])
        self.assertIn('magehand release demo --dry-run', report['next'])
        code, report, _ = self.status_with(prod='success')
        self.assertEqual((code, report['stages'][-1]['state']), (0, 'ok'))
        self.assertIn('v1.2.0 running', report['stages'][-1]['text'])

    def test_a_failed_comparison_is_an_error_not_a_prod_success(self):
        code, report, _ = self.status_with(fail='/compare/')
        self.assertEqual(code, 1)
        prod = report['stages'][-1]
        self.assertEqual(prod['state'], 'error')
        self.assertIn('comparison of v1.2.0 with main', prod['text'])
        self.assertIn('forbidden', prod['text'])

    def test_status_contexts_count_as_failing_checks(self):
        for entry in ({'context': 'policy', 'state': 'FAILURE'}, {'context': 'policy', 'state': 'ERROR'}):
            code, report, _ = self.status_with(deploy_checks=[entry])
            self.assertEqual(code, 1, entry)
            deploy = report['stages'][1]
            self.assertEqual(deploy['state'], 'failed')
            self.assertIn('policy', deploy['text'])
        ok = [{'context': 'policy', 'state': 'SUCCESS'}, {'name': 'scan', 'conclusion': 'SUCCESS'}]
        code, report, _ = self.status_with(deploy_checks=ok)
        self.assertEqual((code, report['stages'][1]['state']), (0, 'pending'))

    def test_status_command_and_watch_exit_codes(self):
        names = ('status_target', 'collect_status')
        before = {n: getattr(magehand, n) for n in names}
        magehand.status_target = lambda name=None: ('demo', 'davidlarrimore/demo')
        stages = {'state': 'ok'}

        def collect(repo, name, cluster=True):
            ok = stages['state']
            return {'app': name, 'repo': repo, 'commit': self.HEAD, 'subject': 's',
                    'stages': [{'stage': 'build', 'state': 'ok', 'text': 'success'},
                               {'stage': 'deploy', 'state': ok, 'text': 'dev'}]}
        magehand.collect_status = collect
        run = self.run_main
        try:
            code, out, _ = run('status', '-a', 'demo', '--watch')
            self.assertEqual(code, 0)
            self.assertIn('demo  (davidlarrimore/demo main d8b3476', out)
            stages['state'] = 'failed'
            self.assertEqual(run('status', '-a', 'demo', '--watch')[0], 1)
            stages['state'] = 'error'
            self.assertEqual(run('status', '-a', 'demo')[0], 1)  # could not read GitHub: not a success
            stages['state'] = 'pending'
            self.assertEqual(run('status', '-a', 'demo')[0], 0)  # no --watch: a snapshot, pending is not a failure
            code, out, _ = run('status', '-a', 'demo', '--json')
            self.assertEqual(code, 0)
            self.assertFalse(json.loads(out)['ok'])  # a snapshot with dev still pending
        finally:
            for n, v in before.items():
                setattr(magehand, n, v)


class MergedBranch(unittest.TestCase):
    """check warns about new commits on a branch whose PR already merged."""

    def setUp(self):
        import subprocess
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.git = lambda *a: subprocess.run(['git', '-C', self.root, *a], check=True, capture_output=True,
                                             text=True).stdout.strip()
        subprocess.run(['git', 'init', '-q', '-b', 'main', self.root], check=True)
        for k, v in (('user.name', 'T'), ('user.email', 't@example.com'), ('commit.gpgsign', 'false')):
            self.git('config', k, v)
        self.git('commit', '-q', '--allow-empty', '-m', 'base')
        self.git('switch', '-q', '-c', 'feature/x')
        self.git('commit', '-q', '--allow-empty', '-m', 'work')
        self.merged_head = self.git('rev-parse', 'HEAD')
        self.names = ('is_app_checkout', 'current_repo', 'gh_probe')
        self.saved = {n: getattr(magehand, n) for n in self.names}
        magehand.is_app_checkout = lambda root: True
        magehand.current_repo = lambda root='.': 'davidlarrimore/demo'
        self.prs = []
        magehand.gh_probe = lambda *a: (0, json.dumps(self.prs), '')

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(magehand, n, v)
        self.tmp.cleanup()

    def test_new_commits_on_a_merged_branch_warn(self):
        self.prs = [{'number': 5, 'state': 'MERGED', 'headRefOid': self.merged_head}]
        self.assertEqual(magehand.check_merged_branch(self.root), [])  # nothing new since the merge
        self.git('commit', '-q', '--allow-empty', '-m', 'more')
        found = magehand.check_merged_branch(self.root)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['level'], 'warning')
        self.assertIn('PR #5', found[0]['text'])
        self.assertIn('origin/main', found[0]['text'])

    def test_no_warning_with_an_open_pr_unrelated_history_main_or_no_gh(self):
        self.git('commit', '-q', '--allow-empty', '-m', 'more')
        self.prs = [{'number': 5, 'state': 'MERGED', 'headRefOid': self.merged_head},
                    {'number': 7, 'state': 'OPEN', 'headRefOid': 'f' * 40}]
        self.assertEqual(magehand.check_merged_branch(self.root), [])  # the branch has an open PR
        self.prs = [{'number': 5, 'state': 'MERGED', 'headRefOid': 'e' * 40}]
        self.assertEqual(magehand.check_merged_branch(self.root), [])  # that head isn't in this history
        self.prs = [{'number': 5, 'state': 'CLOSED', 'headRefOid': self.merged_head}]
        self.assertEqual(magehand.check_merged_branch(self.root), [])  # closed, not merged
        self.prs = [{'number': 5, 'state': 'MERGED', 'headRefOid': self.merged_head}]
        self.git('switch', '-q', 'main')
        self.assertEqual(magehand.check_merged_branch(self.root), [])
        self.git('switch', '-q', '--detach')
        self.assertEqual(magehand.check_merged_branch(self.root), [])  # detached HEAD (CI)
        self.git('switch', '-q', 'feature/x')
        magehand.gh_probe = lambda *a: (None, '', 'gh is not installed')
        self.assertEqual(magehand.check_merged_branch(self.root), [])

    def test_several_merged_prs_use_the_latest_and_stay_quiet_when_head_is_covered(self):
        first = self.merged_head
        self.git('commit', '-q', '--allow-empty', '-m', 'second round')
        second = self.git('rev-parse', 'HEAD')
        self.prs = [{'number': 9, 'state': 'MERGED', 'headRefOid': second},
                    {'number': 5, 'state': 'MERGED', 'headRefOid': first}]
        self.assertEqual(magehand.check_merged_branch(self.root), [])  # everything through HEAD merged in #9
        self.git('commit', '-q', '--allow-empty', '-m', 'third round')
        found = magehand.check_merged_branch(self.root)
        self.assertEqual(len(found), 1)
        self.assertIn('PR #9', found[0]['text'])  # the latest merge, not #5


SELECTED = ('apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: demo}\nspec:\n'
            '  selector: {matchLabels: {app.kubernetes.io/name: demo}}\n  template:\n'
            '    metadata: {labels: {app.kubernetes.io/name: demo}}\n    spec:\n'
            '      securityContext: {runAsNonRoot: true, runAsUser: 65532, seccompProfile: {type: RuntimeDefault}}\n'
            '      containers:\n        - name: app\n          image: ghcr.io/davidlarrimore/homelab-apps/demo\n'
            '          env:\n            - {name: PORT, value: "8000"}\n'
            '            - name: KEY\n              valueFrom: {secretKeyRef: {name: ai-connection, key: api_key}}\n')


# Real WebP files, made and decoded by Pillow (8 px): a lossy still, a lossless still, two animated frames.
STILL_LOSSY = base64.b64decode("UklGRmYAAABXRUJQVlA4IFoAAAAQAgCdASoIAAgAAUAmJagCdG1/Ast8xDsQAP78D7xVdFu14RtVqY1CzQSUJWRRtde1VYbxYXkL9sIoLxU8dNzomRRoTAosP/kt6/cB9+EtUfv3z//KebYAAAA=")
STILL_LOSSLESS = base64.b64decode("UklGRiYAAABXRUJQVlA4TBkAAAAvB8ABAA8wMoM8MvMfeBAIJJFPP0RE/0MDAA==")
ANIMATED = base64.b64decode("UklGRowAAABXRUJQVlA4WAoAAAASAAAABwAABwAAQU5JTQYAAAAAAAAAAABBTk1GLAAAAAAAAAAAAAYAAAYAAGQAAAJWUDhMFAAAAC8GgAEQDzAygzwy8x/wGL+I/ocfQU5NRiwAAAAAAAAAAAAGAAAGAABkAAAAVlA4TBQAAAAvBoABEA8wMiMzyPMf8Bi/iP6HHw==")

class Icon(unittest.TestCase):
    """`magehand icon set/generate`, the scaffold's icon and the icon rules of `check`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = deploy_repo(self.tmp.name, extra={
            'deploy/base/kustomization.yaml': '# the base\nresources:\n  - deployment.yaml  # the app\n  - es.yaml\n'})
        (self.root / 'deploy/base/deployment.yaml').write_text(SELECTED)
        self.cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, self.cwd)
        for p in (mock.patch.object(magehand, 'app_repo_here', lambda: 'demo'),
                  mock.patch.object(magehand, 'app_here', lambda name=None: magehand.try_load_app('demo', self.root))):
            p.start()
            self.addCleanup(p.stop)

    def run_main(self, *argv):
        """(exit code, stdout, stderr with die()'s message, which is the SystemExit's code)."""
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                magehand.main(list(argv))
            except SystemExit as exit_:
                code = exit_.code if isinstance(exit_.code, int) else 1
                if isinstance(exit_.code, str):
                    err.write(exit_.code)
        return code, out.getvalue(), err.getvalue()

    def png(self, side=128, height=None):
        return magehand.png_image(side, height or side, lambda x, y: (x % 256, y % 256, 90))

    def findings(self):
        return magehand.check_icon(magehand.try_load_app('demo', self.root))

    def icon(self):
        docs = magehand.icon_documents(self.root / 'deploy')
        return magehand.icon_bytes(docs[0][1]) if docs else None

    @staticmethod
    def webp(*chunks):
        """A RIFF WEBP file of (kind, body) chunks, each padded to an even length."""
        body = b''.join(k + struct.pack('<I', len(b)) + b + b'\0' * (len(b) & 1) for k, b in chunks)
        return b'RIFF' + struct.pack('<I', 4 + len(body)) + b'WEBP' + body

    def test_image_sizes(self):
        self.assertEqual(magehand.image_size(self.png(128)), ('png', 128, 128))
        self.assertEqual(magehand.image_size(self.png(200, 100)), ('png', 200, 100))
        lossy = (b'VP8 ', b'\0\0\0\x9d\x01\x2a' + struct.pack('<HH', 128, 96) + b'frame data')
        self.assertEqual(magehand.image_size(self.webp(lossy)), ('webp', 128, 96))
        bits = (128 - 1) | (128 - 1) << 14
        lossless = (b'VP8L', b'\x2f' + bits.to_bytes(4, 'little') + b'pixels')
        self.assertEqual(magehand.image_size(self.webp(lossless)), ('webp', 128, 128))
        canvas = (b'VP8X', b'\x10\0\0\0' + (255).to_bytes(3, 'little') + (255).to_bytes(3, 'little'))
        self.assertEqual(magehand.image_size(self.webp(canvas, (b'ALPH', b'alpha'), lossless)), ('webp', 256, 256))
        for other in (b'<svg xmlns="http://www.w3.org/2000/svg"/>', b'\xff\xd8\xff\xe0JFIF', b'GIF89a', b''):
            self.assertIsNone(magehand.image_size(other), other)

    def animated(self, *frames):
        """An animated WebP (VP8X, ANIM, one ANMF per frame body), 128 px canvas."""
        canvas = (b'VP8X', b'\x02\0\0\0' + (127).to_bytes(3, 'little') * 2)
        anmf = [(b'ANMF', (0).to_bytes(6, 'little') + (127).to_bytes(3, 'little') * 2 + (100).to_bytes(3, 'little')
                 + b'\0' + frame) for frame in frames]
        return self.webp(canvas, (b'ANIM', b'\0' * 6), *anmf)

    def test_real_webp_files(self):
        for name, data in (('lossy', STILL_LOSSY), ('lossless', STILL_LOSSLESS), ('animated', ANIMATED)):
            with self.subTest(name):
                self.assertEqual(magehand.image_size(data), ('webp', 8, 8))
                self.assertIsNone(magehand.image_size(data[:-1]))
                self.assertIsNone(magehand.image_size(data[:len(data) // 2]))

    def test_png_pixels_must_decode_to_the_header_size(self):
        def chunk(kind, body):
            return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body) & 0xffffffff)

        def png(idat, side=4, color=2):
            return (magehand.PNG_MAGIC + chunk(b'IHDR', struct.pack('>IIBBBBB', side, side, 8, color, 0, 0, 0))
                    + chunk(b'IDAT', idat) + chunk(b'IEND', b''))
        rows = b''.join(b'\0' + b'\7\7\7' * 4 for _ in range(4))
        self.assertEqual(magehand.image_size(png(zlib.compress(rows))), ('png', 4, 4))
        for name, idat in (('not zlib', b'not zlib'), ('too few rows', zlib.compress(rows[:-13])),
                           ('too many', zlib.compress(rows + b'\0')), ('cut stream', zlib.compress(rows)[:-3]),
                           ('trailing bytes', zlib.compress(rows) + b'xx'), ('empty', b'')):
            self.assertIsNone(magehand.image_size(png(idat)), name)
        self.assertIsNone(magehand.image_size(self.png() + b'after IEND'))
        bomb = png(zlib.compress(b'\0' * (64 * 1024 * 1024)), side=4096, color=6)
        self.assertIsNone(magehand.image_size(bomb))  # over the cap: refused before inflating

    @staticmethod
    def adam7_png(width, height, pixel):
        """An interlaced (Adam7) RGB8 PNG: seven passes, each its own rows with a filter byte; empty passes have
        none. Pillow decodes these to the same pixels (checked when the test was written)."""
        def chunk(kind, body):
            return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body) & 0xffffffff)
        raw = b''
        for x0, y0, dx, dy in magehand.PNG_ADAM7:
            xs, ys = range(x0, width, dx), range(y0, height, dy)
            if len(xs) and len(ys):
                raw += b''.join(b'\0' + bytes(c for x in xs for c in pixel(x, y)) for y in ys)
        return (magehand.PNG_MAGIC + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 1))
                + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))

    def test_interlaced_png(self):
        pixel = lambda x, y: (x * 7 % 256, y * 11 % 256, (x + y) % 256)  # noqa: E731
        icon = self.adam7_png(128, 128, pixel)
        self.assertEqual(magehand.image_size(icon), ('png', 128, 128))
        self.assertIsNone(magehand.icon_problem(icon))
        self.assertEqual(magehand.png_raw_size(128, 128, 24, 1), 49392)  # more than 128 rows of 1 + 384 bytes
        self.assertEqual(magehand.png_raw_size(128, 128, 24, 0), 49280)
        for width, height in ((5, 3), (1, 1), (9, 17)):  # passes left empty by small or odd sizes
            self.assertEqual(magehand.image_size(self.adam7_png(width, height, pixel)), ('png', width, height))
        cut = self.adam7_png(9, 17, pixel)
        rows = zlib.decompress(cut[33 + 8:-12 - 4])
        def png(raw):  # noqa: E306
            body = zlib.compress(raw)
            idat = struct.pack('>I', len(body)) + b'IDAT' + body + struct.pack('>I', zlib.crc32(b'IDAT' + body) & 0xffffffff)
            return cut[:33] + idat + cut[-12:]
        self.assertEqual(magehand.image_size(png(rows)), ('png', 9, 17))
        self.assertIsNone(magehand.image_size(png(rows[:-1])))        # a pass short by a byte
        self.assertIsNone(magehand.image_size(png(rows + b'\0')))     # a byte too many

    def test_riff_chunks_must_fill_the_container(self):
        body = b'\x2f' + (3 | 3 << 14).to_bytes(4, 'little') + b'pixels'  # 11 bytes: padded to 12
        whole = self.webp((b'VP8L', body))
        self.assertEqual(magehand.image_size(whole), ('webp', 4, 4))

        def resized(data):
            return b'RIFF' + struct.pack('<I', len(data) - 8) + data[8:]
        self.assertIsNone(magehand.image_size(resized(whole[:-1])))       # the pad byte missing
        self.assertIsNone(magehand.image_size(resized(whole + b'ALP')))   # a partial chunk header after the image
        frame = b'VP8L' + struct.pack('<I', 11) + body + b'\0'
        self.assertEqual(magehand.image_size(self.animated(frame)), ('webp', 128, 128))
        self.assertIsNone(magehand.image_size(self.animated(frame[:-1])))
        self.assertIsNone(magehand.image_size(self.animated(frame + b'AL')))

    def test_animated_webp(self):
        bits = (128 - 1) | (128 - 1) << 14
        lossless = b'VP8L' + struct.pack('<I', 11) + b'\x2f' + bits.to_bytes(4, 'little') + b'pixels' + b'\0'
        self.assertEqual(magehand.image_size(self.animated(lossless, lossless)), ('webp', 128, 128))
        self.assertIsNone(magehand.icon_problem(self.animated(lossless, lossless)))
        header_only = b'VP8L' + struct.pack('<I', 5) + b'\x2f' + bits.to_bytes(4, 'little') + b'\0'
        for name, data in (('a frame without its bitstream', self.animated(lossless, b'ALPH\x02\0\0\0ab')),
                           ('a frame with only a header', self.animated(lossless, header_only)),
                           ('a frame cut off', self.animated(lossless, lossless[:-4])),
                           ('no frames', self.webp((b'VP8X', b'\x02\0\0\0' + (127).to_bytes(3, 'little') * 2),
                                                  (b'ANIM', b'\0' * 6)))):
            self.assertIsNone(magehand.image_size(data), name)

    def test_truncated_or_empty_images_are_refused(self):
        whole = self.png(128)
        header_only = whole[:24]  # the signature and IHDR's dimensions, nothing after
        no_iend = whole[:-12]
        bad_crc = whole[:29] + bytes([whole[29] ^ 1]) + whole[30:]
        no_idat = whole[:33] + whole[-12:]
        for name, data in (('header only', header_only), ('cut before IEND', no_iend), ('cut mid-chunk', whole[:60]),
                           ('bad IHDR CRC', bad_crc), ('no image data', no_idat)):
            self.assertIsNone(magehand.image_size(data), name)
            self.assertIn('not a PNG or WebP', magehand.icon_problem(data), name)
        lossy = self.webp((b'VP8 ', b'\0\0\0\x9d\x01\x2a' + struct.pack('<HH', 128, 128) + b'frame data'))
        bits = (128 - 1) | (128 - 1) << 14
        for name, data in (('cut off', lossy[:-4]), ('header only', lossy[:30]),
                           ('VP8 header without a frame', self.webp((b'VP8 ', b'\0\0\0\x9d\x01\x2a' + struct.pack('<HH', 128, 128)))),
                           ('VP8L header without pixels', self.webp((b'VP8L', b'\x2f' + bits.to_bytes(4, 'little')))),
                           ('VP8X without an image', self.webp((b'VP8X', b'\0' * 10)))):
            self.assertIsNone(magehand.image_size(data), name)

    def test_problems(self):
        self.assertIsNone(magehand.icon_problem(self.png(128)))
        self.assertIn('not a PNG or WebP', magehand.icon_problem(b'<svg/>'))
        self.assertIn('square', magehand.icon_problem(self.png(128, 64)))
        self.assertIn('64 to 512', magehand.icon_problem(self.png(32)))
        noisy = magehand.png_image(512, 512, lambda x, y: tuple(magehand.hashlib.sha256(f'{x},{y}'.encode()).digest()[:3]))
        self.assertIn('more than 48 KiB', magehand.icon_problem(noisy))

    def test_generated_icons_differ_by_app_and_pass(self):
        a, b = magehand.generated_icon('demo'), magehand.generated_icon('other')
        self.assertEqual(a, magehand.generated_icon('demo'))
        self.assertNotEqual(a, b)
        for icon in (a, b):
            self.assertEqual(magehand.image_size(icon), ('png', 128, 128))
            self.assertIsNone(magehand.icon_problem(icon))
        rows = zlib.decompress(a[33 + 8:-12 - 4])  # IHDR ends at 33; one IDAT: a filter byte + 128 RGB pixels a row
        self.assertEqual(len(rows), 128 * (1 + 128 * 3))

    def test_set_writes_the_configmap_and_lists_it(self):
        art = self.root / 'art.png'
        art.write_bytes(self.png())
        code, out, err = self.run_main('icon', 'set', 'art.png')
        self.assertEqual(code, 0, err)
        self.assertIn('wrote deploy/base/app-icon.yaml: PNG 128 px', out)
        self.assertIn('next: `magehand check`', out)
        self.assertEqual(self.icon(), ('png', self.png(), None))
        doc = magehand.yaml.safe_load((self.root / magehand.ICON_PATH).read_text())
        self.assertEqual((doc['kind'], doc['metadata']['name']), ('ConfigMap', 'app-icon'))
        self.assertNotIn('annotations', doc['metadata'])
        self.assertEqual(magehand.kustomization_resources((self.root / 'deploy/base/kustomization.yaml').read_text()),
                         ['deployment.yaml', 'es.yaml', 'app-icon.yaml'])
        self.assertEqual(self.findings(), [])
        code, out, _ = self.run_main('icon', 'set', 'art.png', '--json')  # again: replaced, listed once
        self.assertEqual((code, json.loads(out)['kustomization']), (0, None))
        self.assertEqual(magehand.kustomization_resources((self.root / 'deploy/base/kustomization.yaml').read_text()),
                         ['deployment.yaml', 'es.yaml', 'app-icon.yaml'])

    def test_set_refuses_what_the_platform_would_not_serve(self):
        for name, data, why in (('a.svg', b'<svg xmlns="http://www.w3.org/2000/svg"/>', 'not a PNG or WebP'),
                                ('wide.png', self.png(128, 64), 'square')):
            (self.root / name).write_bytes(data)
            code, _, err = self.run_main('icon', 'set', name)
            self.assertEqual(code, 1)
            self.assertIn(why, err)
        code, _, err = self.run_main('icon', 'set', 'missing.png')
        self.assertEqual(code, 1)
        self.assertFalse((self.root / magehand.ICON_PATH).exists())

    def test_generate_never_replaces_a_set_icon_without_force(self):
        code, out, err = self.run_main('icon', 'generate')
        self.assertEqual(code, 0, err)
        self.assertIn('a generated PNG', out)
        self.assertEqual(self.icon()[1], magehand.generated_icon('demo'))
        self.assertEqual(self.findings(), [])
        (self.root / 'art.png').write_bytes(self.png())
        self.assertEqual(self.run_main('icon', 'set', 'art.png')[0], 0)
        code, _, err = self.run_main('icon', 'generate')
        self.assertEqual(code, 1)
        self.assertIn("the app's own icon", err)
        self.assertEqual(self.icon()[1], self.png())
        self.assertEqual(self.run_main('icon', 'generate', '--force')[0], 0)
        self.assertEqual(self.icon()[1], magehand.generated_icon('demo'))

    def test_generate_never_replaces_an_unreadable_icon_without_force(self):
        path = self.root / magehand.ICON_PATH
        for broken in ('apiVersion: v1\nkind: ConfigMap\nmetadata: {name: app-icon\nbinaryData:\n  icon.png: abc\n',
                       'metadata: [not, a, mapping]\n',
                       f'metadata:\n  annotations: "{magehand.ICON_GENERATED}: true"\n'):
            path.write_text(broken)
            code, _, err = self.run_main('icon', 'generate')
            self.assertEqual(code, 1, broken)
            self.assertTrue("the app's own icon" in err or 'not valid YAML' in err, err)  # refused either way
            self.assertEqual(path.read_text(), broken)
        self.assertEqual(self.run_main('icon', 'generate', '--force')[0], 0)
        self.assertEqual(self.icon()[1], magehand.generated_icon('demo'))
        self.assertEqual(self.run_main('icon', 'generate')[0], 0)  # a generated one may be regenerated

    def test_check_findings(self):
        self.assertIn('no icon', self.findings()[0]['text'])
        path = self.root / magehand.ICON_PATH
        path.write_text(magehand.icon_manifest('png', self.png()))
        self.assertIn('not in deploy/base/kustomization.yaml', self.findings()[0]['text'])
        kustomization = self.root / 'deploy/base/kustomization.yaml'
        kustomization.write_text(kustomization.read_text() + '  - app-icon.yaml\n')
        self.assertEqual(self.findings(), [])
        path.write_text(magehand.icon_manifest('png', self.png(128, 64)))
        self.assertIn('square', self.findings()[0]['text'])
        path.write_text(magehand.icon_manifest('png', self.png()).replace('icon.png', 'icon.webp'))
        self.assertIn('is not a WEBP image', self.findings()[0]['text'])
        path.write_text('apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: app-icon\ndata:\n  icon.png: x\n')
        self.assertIn('under binaryData', self.findings()[0]['text'])
        self.assertTrue(all(f['level'] == 'warning' and f['see'] == magehand.ICON_SEE for f in self.findings()))

    def test_icon_needs_the_apps_checkout(self):
        with mock.patch.object(magehand, 'app_repo_here', lambda: None):
            code, _, err = self.run_main('icon', 'generate')
        self.assertEqual(code, 1)
        self.assertIn("inside the app's repo", err)


class FetchScaffold(unittest.TestCase):
    """`magehand fetch init/rm`: the fetch zone's scaffold, which `check` accepts as written."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = deploy_repo(self.tmp.name, extra={
            'deploy/base/kustomization.yaml': 'resources:\n  - deployment.yaml\n  - es.yaml\n',
            'deploy/prod/kustomization.yaml': 'namespace: demo\nresources:\n  - ../base\n'})
        (self.root / 'deploy/base/deployment.yaml').write_text(SELECTED)
        self.before = {p: p.read_text() for p in self.root.rglob('*') if p.is_file()}
        self.cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, self.cwd)
        for p in (mock.patch.object(magehand, 'app_repo_here', lambda: 'demo'),
                  mock.patch.object(magehand, 'app_here', lambda name=None: magehand.try_load_app('demo', self.root))):
            p.start()
            self.addCleanup(p.stop)

    run_main = CommandLine.run_main

    def init(self, *extra):
        return self.run_main('fetch', 'init', *extra, '--', 'python', '-m', 'app.fetcher')

    def test_init_writes_a_zone_check_accepts(self):
        code, out, err = self.init()
        self.assertEqual(code, 0, err)
        local = self.root / 'deploy'
        spec = yaml_load((local / 'app.yaml').read_text())
        self.assertEqual(spec['fetch'], {'services': {'queue': {'type': 'redis'}}})
        fetcher = yaml_load((local / 'fetch/base/fetcher.yaml').read_text())
        (container,) = fetcher['spec']['template']['spec']['containers']
        self.assertEqual(container['command'], ['python', '-m', 'app.fetcher'])
        self.assertEqual(container['image'], 'ghcr.io/davidlarrimore/homelab-apps/demo')
        self.assertEqual(container['env'], [{'name': 'QUEUE_URL', 'valueFrom': {'secretKeyRef': {
            'name': 'queue-connection', 'key': 'uri'}}}])  # none of the app's env or Secrets
        self.assertFalse(fetcher['spec']['template']['spec']['automountServiceAccountToken'])
        (gate,) = fetcher['spec']['template']['spec']['initContainers']  # homelab#1358: the start-up gate
        self.assertEqual((gate['name'], gate['image'], gate['command'][:3]),
                         ('wait-isolated', container['image'], ['python', '-I', '-c']))
        self.assertEqual(gate['securityContext'], container['securityContext'])
        self.assertNotIn('env', gate)  # no Secret: the queue's password stays with the fetcher
        self.assertIn('Start-up gate', out)
        for overlay, zone in (('dev', 'demo-fetch-dev'), ('prod', 'demo-fetch')):
            self.assertEqual(yaml_load((local / f'fetch/{overlay}/kustomization.yaml').read_text()),
                             {'namespace': zone, 'resources': ['../base']})
            es = yaml_load((local / f'{overlay}/fetch-queue.yaml').read_text())
            self.assertEqual(es['spec']['secretStoreRef'], {'kind': 'SecretStore', 'name': 'fetch-queue'})
            self.assertEqual(es['spec']['target']['template']['data']['uri'],
                             f'redis://:{{{{ .password }}}}@queue.{zone}.svc:6379/0')
            self.assertIn('fetch-queue.yaml', magehand.kustomization_resources(
                (local / f'{overlay}/kustomization.yaml').read_text()))
        self.assertEqual(magehand.check_deploy_files(self.root, 'demo'), [])
        self.assertEqual(magehand.check_jobs(magehand.try_load_app('demo', self.root), CATALOG_MODELS), [])
        self.assertIn('fetch-queue', magehand.provided_secrets('demo', self.root))

    def test_the_start_up_gate_follows_the_fetchers_runtime(self):
        # homelab#1358: after a VM reboot a new zone pod reaches the API for under a second, before its rules.
        app = magehand.try_load_app('demo', self.root)
        for command, runtime in ((['python3.12', '-m', 'x'], 'python'), (['/usr/local/bin/python', 'f.py'], 'python'),
                                 (['node', 'fetcher.js'], 'node'), (['/app/fetcher'], None), (['pythonic'], None),
                                 (['sh', '-c', 'python f.py'], None)):
            with self.subTest(command):
                spec = magehand.fetcher_manifest(app, command, '256Mi')['spec']['template']['spec']
                gates = spec.get('initContainers') or []
                self.assertEqual(len(gates), 1 if runtime else 0)
                if runtime:
                    self.assertEqual(gates[0]['command'][0], command[0])
                    self.assertEqual(gates[0]['command'][-1], magehand.FETCH_GATES[runtime])
        code, out, err = self.run_main('fetch', 'init', '--json', '--', '/app/fetcher')
        self.assertEqual(code, 0, err)
        self.assertIsNone(json.loads(out)['gate'])
        self.assertIn('Start-up gate', json.loads(out)['next'])
        self.assertIn('no start-up gate', err)
        fetcher = yaml_load((self.root / 'deploy/fetch/base/fetcher.yaml').read_text())
        self.assertNotIn('initContainers', fetcher['spec']['template']['spec'])
        self.assertEqual(magehand.check_deploy_files(self.root, 'demo'), [])

    def test_check_refuses_a_fetcher_reading_another_secret(self):
        # homelab#1357: the cluster doesn't check which Secret a zone pod names; check says it before CI.
        self.assertEqual(self.init()[0], 0)
        path = self.root / 'deploy/fetch/base/fetcher.yaml'
        written = path.read_text()
        for edit in (('name: queue-connection', 'name: db-connection'),
                     ('volumes:\n', 'volumes:\n      - name: k\n        secret:\n          secretName: llm-key\n'),
                     ('kind: Deployment', 'kind: StatefulSet')):
            with self.subTest(edit):
                path.write_text(written.replace(*edit))
                found = [f for f in magehand.check_fetch_zone(self.root / 'deploy', 'demo')
                         if 'may read only its queue' in str(f)]
                self.assertEqual(len(found), 0 if edit[1] == 'kind: StatefulSet' else 1, found)
        path.write_text(written.replace('- name: QUEUE_URL', '- name: Q2\n          valueFrom:\n            secretKeyRef: '
                                        '{name: queue-connection, key: password}\n        - name: QUEUE_URL'))
        self.assertEqual(magehand.check_fetch_zone(self.root / 'deploy', 'demo'), [])

    def test_check_warns_a_python_or_node_fetcher_without_its_gate(self):
        # Review of #182: nothing kept the gate once fetcher.yaml was edited, or for a CronJob fetcher.
        self.assertEqual(self.init()[0], 0)
        local = self.root / 'deploy'
        path = local / 'fetch/base/fetcher.yaml'
        written = path.read_text()
        self.assertIn('- |', written)  # the gate's script is a literal block, readable in the file
        gate_warnings = lambda: [f for f in magehand.check_fetch_zone(local, 'demo')  # noqa: E731
                                 if 'start-up gate' in f['text']]
        self.assertEqual(gate_warnings(), [])
        doc = yaml_load(written)
        del doc['spec']['template']['spec']['initContainers']
        path.write_text(magehand.yaml.safe_dump(doc))
        (found,) = gate_warnings()
        self.assertEqual((found['level'], found['see']), ('warning', 'fetch "Start-up gate"'))
        self.assertIn('Deployment fetcher: runs python', found['text'])
        cron = {'apiVersion': 'batch/v1', 'kind': 'CronJob', 'metadata': {'name': 'crawl'},
                'spec': {'jobTemplate': {'spec': {'template': {'spec': {'containers': [
                    {'name': 'c', 'command': ['node', 'crawl.js']}]}}}}}}
        (local / 'fetch/base/crawl.yaml').write_text(magehand.yaml.safe_dump(cron))
        self.assertEqual(sorted(f['text'].split(':')[0] for f in gate_warnings()), ['CronJob crawl', 'Deployment fetcher'])
        # A gate in the fetcher's own code (the Designer's) counts; so does a binary, which check can't judge.
        (self.root / 'app').mkdir(exist_ok=True)
        (self.root / 'app/fetcher.py').write_text("import os\nHOST = os.environ.get('KUBERNETES_SERVICE_HOST')\n")
        self.assertEqual(gate_warnings(), [])

    def test_init_refuses_bad_input_and_a_second_zone(self):
        code, _, err = self.run_main('fetch', 'init')
        self.assertEqual(code, 2)
        code, _, err = self.init('--memory', '3Gi')
        self.assertEqual(code, 2)
        self.assertIn('2048Mi', err)
        self.assertEqual(self.init('--memory', '2049Mi')[0], 2)
        self.assertEqual(self.init()[0], 0)
        self.assertEqual(self.init()[0], 1)

    def test_rm_an_edited_block_keeps_the_rest_or_changes_nothing(self):
        # Review of #85: an unindented comment inside an edited block ended it early and left `services:` behind.
        app_yaml = self.root / 'deploy/app.yaml'
        base = app_yaml.read_text()
        for edited in ('fetch:\n# the crawler\n  services:\n    queue:\n      type: redis\n',
                       'fetch:\n  services:\n\n    queue: {type: redis, size: 1Gi}',  # no newline at the end
                       'fetch:  # zone\n  services:\n    queue: {type: redis}\nlater: 1\n'):
            with self.subTest(edited):
                self.assertEqual(self.init()[0], 0)
                app_yaml.write_text(base + edited)
                self.assertEqual(self.run_main('fetch', 'rm')[0], 0)
                spec = yaml_load(app_yaml.read_text())
                self.assertNotIn('fetch', spec)
                self.assertEqual(spec, {**yaml_load(base), **({'later': 1} if 'later' in edited else {})})
                self.assertFalse((self.root / 'deploy/fetch').exists())
                app_yaml.write_text(base)
        # A layout it can't take apart safely: nothing is changed or deleted.
        self.assertEqual(self.init()[0], 0)
        tricky = base + 'fetch: &zone\n  services:\n    queue: {type: redis}\nalias: *zone\n'
        app_yaml.write_text(tricky)
        self.assertEqual(self.run_main('fetch', 'rm')[0], 1)
        self.assertEqual(app_yaml.read_text(), tricky)
        self.assertTrue((self.root / 'deploy/fetch/base/fetcher.yaml').exists())
        self.assertTrue((self.root / 'deploy/dev/fetch-queue.yaml').exists())

    def test_rm_with_an_unreadable_overlay_changes_nothing(self):
        # Review of #85: a broken kustomization.yaml read as "no resources", so rm deleted fetch-queue.yaml it lists.
        self.assertEqual(self.init()[0], 0)
        k = self.root / 'deploy/dev/kustomization.yaml'
        k.write_text(k.read_text() + 'broken: [\n')
        snapshot = {p: p.read_text() for p in self.root.rglob('*') if p.is_file()}
        code, _, err = self.run_main('fetch', 'rm')
        self.assertEqual(code, 1)
        self.assertEqual({p: p.read_text() for p in self.root.rglob('*') if p.is_file()}, snapshot)

    def test_the_fetcher_never_rolls_beside_itself(self):
        # Review of #85: above 256Mi two fetchers and the queue exceed the zone's 768Mi of limits.
        for memory in ('256Mi', '512Mi', '1536Mi', '2048Mi'):
            doc = magehand.fetcher_manifest(magehand.try_load_app('demo', self.root), ['x'], memory)
            self.assertEqual(doc['spec']['strategy'], {'type': 'Recreate'})
            self.assertEqual(magehand.check_rollout_room('deploy/fetch/dev', 'fetch/dev', [doc],
                                                         {'queue': {'type': 'redis'}}), [])

    def test_the_zone_in_app_and_status(self):
        app = magehand.try_load_app('demo', self.root)
        self.assertIsNone(magehand.fetch_zone_summary(app, {'services': {}}))
        self.assertEqual(self.init()[0], 0)
        app = magehand.try_load_app('demo', self.root)
        self.assertEqual(magehand.fetch_zone_summary(app, {'services': {}}),
                         {'namespace': 'demo-fetch-dev', 'prod_namespace': 'demo-fetch', 'deployed': False})
        self.assertTrue(magehand.fetch_zone_summary(app, {'services': {}, 'fetch': True})['deployed'])

    def test_rm_restores_the_checkout(self):
        self.assertEqual(self.init()[0], 0)
        code, out, err = self.run_main('fetch', 'rm', '--json')
        self.assertEqual(code, 0, err)
        after = {p: p.read_text() for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(after, self.before)
        self.assertEqual(self.run_main('fetch', 'rm')[0], 1)


class Jobs(unittest.TestCase):
    """`magehand job add/rm/ls` and the CronJob rules of `check` (homelab-apps docs/development/jobs.md)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = deploy_repo(self.tmp.name, extra={
            'deploy/base/kustomization.yaml': '# the base\nresources:\n  - deployment.yaml  # the app\n  - es.yaml\n'})
        (self.root / 'deploy/base/deployment.yaml').write_text(SELECTED)
        self.cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, self.cwd)
        for p in (mock.patch.object(magehand, 'app_repo_here', lambda: 'demo'),
                  mock.patch.object(magehand, 'app_here', lambda name=None: self.app())):
            p.start()
            self.addCleanup(p.stop)

    def app(self):
        app = magehand.try_load_app('demo', self.root)
        return app

    run_main = CommandLine.run_main

    def add(self, *extra):
        return self.run_main('job', 'add', 'collect', '--schedule', '15 6 * * *', *extra,
                             '--', 'python', '-m', 'jobs.collect', '--out', '/tmp/x.json')

    def test_cron_schedules(self):
        for good in ('15 6 * * *', '*/15 * * * *', '0 8 * * 1-5', '0 0 1,15 * *', '@daily', '30 2 * JAN MON'):
            self.assertIsNone(magehand.cron_problem(good), good)
        for bad, why in (('15 6 * *', 'five fields'), ('61 * * * *', '0 to 59'), ('0 24 * * *', '0 to 23'),
                         ('TZ=UTC 0 6 * * *', 'timeZone'), ('0 6 * * $', 'values are 0 to 6'), ('', 'five fields')):
            self.assertIn(why, magehand.cron_problem(bad), bad)

    def test_too_frequent(self):
        for often in ('* * * * *', '*/2 * * * *', '0-10 6 * * *', '0,3 * * * *', '58,1 * * * *'):
            self.assertTrue(magehand.cron_too_frequent(often), often)
        for fine in ('*/5 * * * *', '0 * * * *', '0,30 * * * *', '15 6 * * *', '@hourly', '5/10 * * * *'):
            self.assertFalse(magehand.cron_too_frequent(fine), fine)

    def test_durations_and_memory(self):
        self.assertEqual([magehand.duration_seconds(t) for t in ('90s', '10m', '2h', '0m', '10', 'm')],
                         [90, 600, 7200, None, None, None])
        self.assertEqual([magehand.memory_mi(t) for t in ('256Mi', '1Gi', '1G', '0Mi')], [256, 1024, None, None])

    def test_kustomization_edits_keep_the_file(self):
        block = '# the base\nresources:\n  - deployment.yaml  # the app\n  - es.yaml\nimages: []\n'
        added = magehand.add_resource(block, 'job-x.yaml')
        self.assertEqual(added, '# the base\nresources:\n  - deployment.yaml  # the app\n  - es.yaml\n'
                                '  - job-x.yaml\nimages: []\n')
        self.assertEqual(magehand.remove_resource(added, 'job-x.yaml'), block)
        flow = 'kind: Kustomization\nresources: [deployment.yaml, service.yaml]\n'
        self.assertEqual(magehand.kustomization_resources(magehand.add_resource(flow, 'job-x.yaml')),
                         ['deployment.yaml', 'service.yaml', 'job-x.yaml'])
        self.assertEqual(magehand.remove_resource(magehand.add_resource(flow, 'job-x.yaml'), 'job-x.yaml'), flow)
        self.assertEqual(magehand.kustomization_resources(magehand.add_resource('kind: Kustomization', 'j.yaml')),
                         ['j.yaml'])
        flush = 'resources:\n- deployment.yaml\n'  # items at column 0 are YAML too
        self.assertEqual(magehand.add_resource(flush, 'j.yaml'), 'resources:\n- deployment.yaml\n- j.yaml\n')

    def test_add_writes_a_cronjob_check_accepts(self):
        code, out, err = self.add()
        self.assertEqual(code, 0, err)
        self.assertIn('wrote deploy/base/job-collect.yaml', out)
        self.assertIn('job-collect.yaml', magehand.kustomization_resources(
            (self.root / 'deploy/base/kustomization.yaml').read_text()))
        self.assertIn('# the app', (self.root / 'deploy/base/kustomization.yaml').read_text())  # comments kept
        text = (self.root / 'deploy/base/job-collect.yaml').read_text()
        self.assertNotIn('&id', text)  # no YAML anchors
        doc = yaml_load(text)
        spec, job, pod, container = magehand.cronjob_parts(doc)
        self.assertEqual((spec['schedule'], spec['timeZone'], spec['concurrencyPolicy']),
                         ('15 6 * * *', 'Etc/UTC', 'Forbid'))
        self.assertEqual((job['backoffLimit'], job['activeDeadlineSeconds']), (1, 600))
        self.assertEqual(container['command'], ['python', '-m', 'jobs.collect', '--out', '/tmp/x.json'])
        self.assertEqual(container['image'], 'ghcr.io/davidlarrimore/homelab-apps/demo')
        self.assertEqual([e['name'] for e in container['env']], ['PORT', 'KEY'])  # the Deployment's env
        self.assertEqual(pod['securityContext']['runAsUser'], 65532)  # the Deployment's user
        self.assertFalse(pod['automountServiceAccountToken'])
        labels = job['template']['metadata']['labels']
        self.assertNotEqual(labels.get('app.kubernetes.io/name'), 'demo')  # the Service doesn't select it
        self.assertEqual(magehand.check_jobs(self.app(), CATALOG_MODELS), [])

    def test_add_refuses_bad_input_and_a_second_job_of_the_same_name(self):
        for extra, why in ((('--timeout', '10'), '--timeout'), (('--memory', '2Gi'), '--memory'),
                           (('--timezone', 'Mars/Base'), '--timezone')):
            code, _, err = self.add(*extra)
            self.assertEqual(code, 2, extra)
            self.assertIn(why, err)
        code, _, err = self.run_main('job', 'add', 'collect', '--schedule', '@daily')
        self.assertEqual(code, 2)
        self.assertIn('give the command after --', err)
        code, _, err = self.run_main('job', 'add', 'Bad_Name', '--schedule', '@daily', '--', 'true')
        self.assertEqual(code, 2)
        self.assertEqual(self.add()[0], 0)
        self.assertEqual(self.add()[0], 1)  # exists
        self.assertFalse(any(self.root.glob('deploy/base/job-*.yaml.*')))

    def test_rm_removes_the_file_and_its_line(self):
        before = (self.root / 'deploy/base/kustomization.yaml').read_text()
        self.add()
        code, out, _ = self.run_main('job', 'rm', 'collect', '--json')
        self.assertEqual((code, json.loads(out)['action']), (0, 'rm'))
        self.assertFalse((self.root / 'deploy/base/job-collect.yaml').exists())
        self.assertEqual((self.root / 'deploy/base/kustomization.yaml').read_text(), before)
        code, _, _ = self.run_main('job', 'rm', 'collect')
        self.assertEqual(code, 1)

    def test_only_this_checkouts_app(self):
        code, _, _ = self.run_main('job', '-a', 'other', 'ls', '--no-cluster')
        self.assertEqual(code, 1)

    def cronjob(self, **changes):
        doc = magehand.job_manifest(self.app(), 'nightly', '0 3 * * *', ['true'], 600, '256Mi', 'Etc/UTC')
        spec, job, pod, container = magehand.cronjob_parts(doc)
        for key, value in changes.items():
            target = {'spec': spec, 'job': job, 'pod': pod, 'container': container}[key.split('__')[0]]
            name = key.split('__')[1]
            if value is None:
                target.pop(name, None)
            else:
                target[name] = value
        return doc

    def write(self, doc, name='job-nightly.yaml', listed=True):
        import yaml as pyyaml
        (self.root / 'deploy/base' / name).write_text(pyyaml.safe_dump(doc, sort_keys=False))
        if listed:
            k = self.root / 'deploy/base/kustomization.yaml'
            k.write_text(magehand.add_resource(k.read_text(), name))

    def test_check_rules(self):
        self.write(self.cronjob(spec__concurrencyPolicy='Allow', spec__startingDeadlineSeconds=None,
                                job__activeDeadlineSeconds=None, job__backoffLimit=None,
                                container__image='ghcr.io/davidlarrimore/homelab-apps/other'))
        errors = texts(magehand.check_jobs(self.app(), CATALOG_MODELS), 'error')
        for why in ('concurrencyPolicy: Forbid', 'startingDeadlineSeconds', 'activeDeadlineSeconds', 'backoffLimit',
                    "the app's own image"):
            self.assertTrue(any(why in e for e in errors), why)

    def test_check_refuses_suspend_false_only(self):
        # The platform pauses a sleeping dev app's jobs; `suspend: false` in Git makes Argo CD undo the pause.
        self.write(self.cronjob(spec__suspend=False))
        errors = texts(magehand.check_jobs(self.app(), CATALOG_MODELS), 'error')
        self.assertTrue(any('remove `suspend: false`' in e for e in errors), errors)
        for allowed in (True, None):
            self.write(self.cronjob(spec__suspend=allowed))
            self.assertFalse(any('suspend' in e for e in texts(magehand.check_jobs(self.app(), CATALOG_MODELS), 'error')))

    def test_check_finds_a_job_the_service_selects_secrets_nothing_makes_and_an_unlisted_file(self):
        doc = self.cronjob(spec__schedule='*/2 * * * *',
                           container__env=[ref('X', 'missing-connection', 'uri')])
        doc['spec']['jobTemplate']['spec']['template']['metadata']['labels'] = {'app.kubernetes.io/name': 'demo'}
        self.write(doc, listed=False)
        found = magehand.check_jobs(self.app(), CATALOG_MODELS)
        errors = texts(found, 'error')
        self.assertTrue(any("Service would send requests" in e for e in errors))
        self.assertTrue(any("Secret 'missing-connection'" in e for e in errors))
        self.assertTrue(any('never deployed' in e for e in errors))
        self.assertTrue(any('more often than every 5' in w for w in texts(found, 'warning')))

    def write_fetch(self, doc, name='fetch-crawl.yaml', listed=True):
        import yaml as pyyaml
        base = self.root / 'deploy/fetch/base'
        base.mkdir(parents=True, exist_ok=True)
        (base / name).write_text(pyyaml.safe_dump(doc, sort_keys=False))
        (base / 'kustomization.yaml').write_text('resources:\n' + (f'  - {name}\n' if listed else '  - other.yaml\n'))

    def test_a_fetch_zone_cronjob_meets_the_same_rules(self):
        # Review of #84: a fetcher's CronJob without a timeout passed check, and with Forbid a hung crawl blocks every
        # later run.
        self.write_fetch(self.cronjob(job__activeDeadlineSeconds=None, spec__startingDeadlineSeconds=None,
                                      container__env=[ref('Q', 'queue-connection', 'uri')]))
        errors = [(f['where'], f['text']) for f in magehand.check_jobs(self.app(), CATALOG_MODELS)
                  if f['level'] == 'error']
        self.assertEqual({w for w, _ in errors}, {'deploy/fetch/base/fetch-crawl.yaml'})
        for why in ('activeDeadlineSeconds', 'startingDeadlineSeconds'):
            self.assertTrue(any(why in t for _, t in errors), why)

    def test_a_fetcher_reads_only_its_queue_and_is_listed(self):
        ok = self.cronjob(container__env=[ref('Q', 'queue-connection', 'uri')])
        self.write_fetch(ok)
        self.assertEqual(magehand.check_jobs(self.app(), CATALOG_MODELS), [])
        self.write_fetch(self.cronjob(container__env=[ref('Q', 'queue-connection', 'uri'),
                                                      ref('KEY', 'ai-connection', 'api_key')]), listed=False)
        errors = texts(magehand.check_jobs(self.app(), CATALOG_MODELS), 'error')
        self.assertTrue(any("only its queue's Secret queue-connection (it reads ai-connection)" in e for e in errors))
        self.assertTrue(any('deploy/fetch/base/kustomization.yaml' in e and 'never deployed' in e for e in errors))

    def test_a_bare_job_is_a_warning(self):
        (self.root / 'deploy/base/once.yaml').write_text('kind: Job\nmetadata: {name: once}\n')
        found = magehand.check_jobs(self.app(), CATALOG_MODELS)
        self.assertEqual([(f['level'], f['where']) for f in found], [('warning', 'deploy/base/once.yaml')])

    def test_check_command_runs_the_job_rules(self):
        self.write(self.cronjob(spec__concurrencyPolicy=None))
        with tempfile.TemporaryDirectory() as apps, mock.patch.object(magehand, 'github_file',
                                                                      lambda *a, **k: None):
            code, out, _ = self.run_main('check', 'demo', '--code', str(self.root), '--apps-dir', apps,
                                         '--manifests-only', '--json')
        self.assertEqual(code, 1)
        self.assertTrue(any('concurrencyPolicy' in f['text'] for f in json.loads(out)['findings']))

    def test_ls_with_dev_runs(self):
        self.add()
        cluster = {'items': [
            {'kind': 'CronJob', 'metadata': {'name': 'collect'}, 'spec': {'schedule': '15 6 * * *'},
             'status': {'lastScheduleTime': '2026-10-18T06:15:00Z', 'lastSuccessfulTime': '2026-10-17T06:15:20Z'}},
            {'kind': 'CronJob', 'metadata': {'name': 'old'}, 'spec': {'schedule': '@daily'}, 'status': {}},
            {'kind': 'Job', 'metadata': {'name': 'collect-1', 'ownerReferences': [{'kind': 'CronJob', 'name': 'collect'}]},
             'status': {'startTime': '2026-10-17T06:15:00Z', 'completionTime': '2026-10-17T06:15:20Z', 'succeeded': 1}},
            {'kind': 'Job', 'metadata': {'name': 'collect-2', 'ownerReferences': [{'kind': 'CronJob', 'name': 'collect'}]},
             'status': {'startTime': '2026-10-18T06:15:00Z', 'failed': 2, 'conditions': [
                 {'type': 'Failed', 'status': 'True', 'lastTransitionTime': '2026-10-18T06:16:00Z'}]}},
            {'kind': 'Job', 'metadata': {'name': 'other-1', 'ownerReferences': [{'kind': 'CronJob', 'name': 'x'}]},
             'status': {}}]}
        seen = []
        with mock.patch.object(magehand, 'kubectl_json', lambda *a: seen.append(a) or (cluster, None)):
            code, out, _ = self.run_main('job', 'ls')
            _, data, _ = self.run_main('job', 'ls', '--json')
        self.assertEqual(code, 0)
        self.assertEqual(seen[0], ('cronjobs,jobs', '-n', 'demo-dev'))
        self.assertIn('✗ collect-2 2026-10-18 06:15Z, 60s', out)
        self.assertIn('✓ collect-1 2026-10-17 06:15Z, 20s', out)
        self.assertLess(out.index('collect-2'), out.index('collect-1'))  # newest first
        self.assertIn('logs: kubectl -n demo-dev logs job/collect-2', out)
        self.assertIn('old: @daily', out)
        self.assertIn('in dev only', out)
        jobs = {j['name']: j for j in json.loads(data)['jobs']}
        self.assertEqual([r['job'] for r in jobs['collect']['dev']['runs']], ['collect-2', 'collect-1'])
        failed = 'next: read why its last run failed: `kubectl -n demo-dev logs job/collect-2`'
        self.assertEqual(out.splitlines()[-1], failed)
        self.assertEqual('next: ' + json.loads(data)['next'], failed)
        with mock.patch.object(magehand, 'kubectl_json', lambda *a: self.fail('read the cluster')):
            out = self.run_main('job', 'ls', '--no-cluster')[1]
            self.assertIn('not checked (--no-cluster)', out)
            self.assertEqual(out.splitlines()[-1], 'next: nothing')
            self.assertIsNone(json.loads(self.run_main('job', 'ls', '--no-cluster', '--json')[1])['next'])

    def test_ls_without_cluster_access_says_so_and_where_the_runs_are(self):
        # a laptop with kubectl but no kubeconfig: kubectl's own words were "connection to the server
        # localhost:8080 was refused", which read like a broken cluster
        self.add()
        refused = 'The connection to the server localhost:8080 was refused - did you specify the right host or port?'
        for why, said in ((refused, 'kubectl has no cluster context'), ('kubectl is not installed', 'kubectl is not installed')):
            with mock.patch.object(magehand, 'kubectl_json', lambda *a, why=why: (None, why)), \
                    mock.patch.object(magehand, 'origin_repo', lambda root: 'davidlarrimore/demo'), \
                    mock.patch.object(magehand, 'platform_status', lambda repo: (None, 'not published yet')):
                code, out, _ = self.run_main('job', 'ls')
                data = json.loads(self.run_main('job', 'ls', '--json')[1])
            self.assertEqual(code, 0)
            self.assertIn(f'dev: not checked (no cluster access configured on this machine ({said}); not published yet)', out)
            self.assertNotIn('localhost:8080', out)
            self.assertIn('ask Gimli on Slack', out.splitlines()[-1])
            self.assertEqual(data['cluster'], f'no cluster access configured on this machine ({said}); not published yet')
            self.assertIn('ask Gimli on Slack', data['next'])
        # any other kubectl failure is shown as kubectl said it
        with mock.patch.object(magehand, 'kubectl_json', lambda *a: (None, 'Forbidden: cronjobs is forbidden')):
            out = self.run_main('job', 'ls')[1]
        self.assertIn('dev: not checked (Forbidden: cronjobs is forbidden)', out)
        self.assertEqual(out.splitlines()[-1], 'next: nothing')

    def published(self, as_of):
        """An app repo's Platform status issue as homelab publish-status writes it."""
        items = [{'kind': 'CronJob', 'metadata': {'name': 'collect'}, 'spec': {'schedule': '15 6 * * *'},
                  'status': {'lastScheduleTime': '2026-10-28T06:15:00Z', 'lastSuccessfulTime': '2026-10-27T06:15:20Z',
                             'active': []}},
                 {'kind': 'Job', 'metadata': {'name': 'collect-9', 'ownerReferences': [{'kind': 'CronJob', 'name': 'collect'}]},
                  'status': {'startTime': '2026-10-28T06:15:00Z', 'failed': 2, 'conditions': [
                      {'type': 'Failed', 'status': 'True', 'lastTransitionTime': '2026-10-28T06:16:00Z'}]}}]
        data = json.dumps({'schema': 1, 'app': 'demo', 'as_of': as_of, 'envs': {'dev': items}})
        return [{'number': 4, 'title': 'Something else', 'body': ''},
                {'number': 5, 'title': 'Platform status', 'body': f'summary\n<!-- homelab-platform-status\n{data}\n-->\n'}]

    def test_ls_without_cluster_access_reads_the_platform_s_published_status(self):
        self.add()
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        for as_of, stale in ((now, False), ('2026-01-01T00:00:00Z', True)):
            calls = []

            def gh(*args, as_of=as_of):
                calls.append(args)  # noqa: B023
                return 0, json.dumps(self.published(as_of)), ''
            with mock.patch.object(magehand, 'kubectl_json', lambda *a: (None, 'kubectl has no context')), \
                    mock.patch.object(magehand, 'origin_repo', lambda root: 'davidlarrimore/demo'), \
                    mock.patch.object(magehand, 'gh_probe', gh):
                code, out, _ = self.run_main('job', 'ls')
                data = json.loads(self.run_main('job', 'ls', '--json')[1])
            self.assertEqual(code, 0)
            self.assertEqual(calls[0], ('api', f'repos/davidlarrimore/demo/issues?state=all&creator={magehand.bot_login()}&per_page=100'))
            self.assertIn(f'dev as the platform published it at {as_of[11:16]}Z', out)
            self.assertEqual('OVER 2 HOURS OLD' in out, stale)
            self.assertIn('✗ collect-9 2026-10-28 06:15Z, 60s', out)
            self.assertNotIn('kubectl -n demo-dev logs', out)  # no cluster here: logs come from Gimli
            self.assertEqual((data['source'], data['as_of'], data['stale']), ('platform', as_of, stale))
            self.assertEqual(data['jobs'][0]['dev']['runs'][0]['state'], 'failed')
            self.assertIn('ask Gimli on Slack for its logs', data['next'])

    def test_platform_status_says_why_it_has_none(self):
        cases = ((1, '', 'HTTP 404', "cannot read davidlarrimore/demo's issues (HTTP 404)"),
                 (0, '[]', '', "the platform has not published davidlarrimore/demo's status yet"),
                 (0, json.dumps([{'number': 5, 'title': 'Platform status', 'body': 'edited by hand'}]), '',
                  'davidlarrimore/demo#5 is not a status this magehand reads'))
        # schema 1 but incomplete or the wrong shape: unreadable, never an empty dev
        good = {'schema': 1, 'as_of': '2026-10-28T06:20:00Z', 'envs': {'dev': []}}
        for broken in ({'schema': 1}, {**good, 'as_of': None}, {**good, 'as_of': 'yesterday'}, {**good, 'envs': []},
                       {**good, 'envs': {}}, {**good, 'envs': {'dev': 'x'}}, {**good, 'envs': {'dev': ['x']}},
                       {**good, 'envs': {'dev': [], 'prod': None}},
                       # items that are objects but not what job_rows and job_runs read
                       {**good, 'envs': {'dev': [{'kind': 'CronJob', 'metadata': 'broken'}]}},
                       {**good, 'envs': {'dev': [{'kind': 'CronJob', 'metadata': {}}]}},
                       {**good, 'envs': {'dev': [{'metadata': {'name': 'collect'}}]}},
                       {**good, 'envs': {'dev': [{'kind': 'CronJob', 'metadata': {'name': 'c'}, 'spec': []}]}},
                       {**good, 'envs': {'dev': [{'kind': 'CronJob', 'metadata': {'name': 'c'}, 'spec': {'schedule': 5}}]}},
                       {**good, 'envs': {'dev': [{'kind': 'CronJob', 'metadata': {'name': 'c'}, 'status': {'active': 1}}]}},
                       {**good, 'envs': {'dev': [{'kind': 'Job', 'metadata': {'name': 'c-1', 'ownerReferences': ['x']}}]}},
                       {**good, 'envs': {'dev': [{'kind': 'Job', 'metadata': {'name': 'c-1'}, 'status': {'conditions': {}}}]}},
                       {**good, 'envs': {'dev': [{'kind': 'Job', 'metadata': {'name': 'c-1'},
                                                  'status': {'conditions': [{'type': 'Failed', 'lastTransitionTime': 0}]}}]}},
                       {**good, 'envs': {'dev': [{'kind': 'Job', 'metadata': {'name': 'c-1'}, 'status': {'startTime': 1}}]}}):
            body = f'<!-- homelab-platform-status\n{json.dumps(broken)}\n-->'
            cases += ((0, json.dumps([{'number': 5, 'title': 'Platform status', 'body': body}]), '',
                       'davidlarrimore/demo#5 is not a status this magehand reads'),)
        with mock.patch.object(magehand, 'gh_probe', lambda *a: (0, json.dumps([{
                'number': 5, 'title': 'Platform status', 'body': f'<!-- homelab-platform-status\n{json.dumps(good)}\n-->'}]), '')):
            self.assertEqual(magehand.platform_status('davidlarrimore/demo'), (good, None))  # an empty dev is a status
        for code, out, err, why in cases:
            with mock.patch.object(magehand, 'gh_probe', lambda *a, r=(code, out, err): r):
                data, reason = magehand.platform_status('davidlarrimore/demo')
            self.assertIsNone(data)
            self.assertIn(why, reason)

    def test_cluster_access_reads_only_kubectl_s_config(self):
        runs = []

        def run(argv, **kw):
            runs.append(argv)
            return subprocess.CompletedProcess(argv, self.context_code, self.context, '')
        with mock.patch.object(magehand.shutil, 'which', lambda t: '/usr/local/bin/kubectl'), \
                mock.patch.object(magehand.subprocess, 'run', run):
            self.context_code, self.context = 0, 'k8s-01\n'
            self.assertIsNone(magehand.cluster_access())
            self.context_code, self.context = 1, ''
            self.assertEqual(magehand.cluster_access(), 'kubectl has no context')
        self.assertEqual(runs[0], ['kubectl', 'config', 'current-context'])
        with mock.patch.object(magehand.shutil, 'which', lambda t: None):
            self.assertEqual(magehand.cluster_access(), 'kubectl is not installed')
        self.assertIn('kubectl has no cluster context', magehand.no_cluster('kubectl has no context'))
        self.assertIsNone(magehand.no_cluster('Forbidden'))

    def test_ls_without_jobs_says_how_to_add_one(self):
        out = self.run_main('job', 'ls', '--no-cluster')[1]
        self.assertEqual(out.splitlines()[-1], 'next: `magehand job add NAME --schedule CRON -- COMMAND`')
        self.assertIn('job add', json.loads(self.run_main('job', 'ls', '--no-cluster', '--json')[1])['next'])

    def test_status_ignores_running_job_pods(self):
        image = 'ghcr.io/example/app@sha256:' + 'a' * 64
        app_pod = {'metadata': {'name': 'app-1'}, 'status': {'phase': 'Running', 'containerStatuses': [
            {'ready': True, 'imageID': image, 'state': {'running': {}}}]}}
        job_pod = {'metadata': {'name': 'collect-1-x', 'ownerReferences': [{'kind': 'Job', 'name': 'collect-1'}]},
                   'status': {'phase': 'Running', 'containerStatuses': [
                       {'ready': True, 'imageID': 'ghcr.io/example/app@sha256:' + 'b' * 64, 'state': {'running': {}}}]}}
        argo = {'status': {'sync': {'status': 'Synced'}, 'health': {'status': 'Healthy'}}}
        self.assertEqual(magehand.pod_stage({'items': [app_pod, job_pod]}, argo, image)['state'], 'ok')

    def test_in_process_scheduler_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, 'app.py').write_text('from apscheduler.schedulers.background import BackgroundScheduler\n')
            pathlib.Path(tmp, 'web.js').write_text("const cron = require('node-cron')\n")
            found = magehand.check_code(pathlib.Path(tmp), None)
        warnings = [f for f in found if 'scheduler in the app' in f['text']]
        self.assertEqual(sorted(f['where'] for f in warnings), ['app.py:1', 'web.js:1'])
        self.assertTrue(all(f['level'] == 'warning' for f in warnings))

    def test_cron_grammar_is_the_controllers(self):
        """robfig/cron v3 ParseStandard, which Kubernetes' CronJob controller uses: what it rejects, we reject."""
        for bad, why in (('*/0 * * * *', 'above 0'), ('*/no * * * *', 'above 0'), ('10-1 * * * *', 'high to low'),
                         ('foo * * * *', 'values are 0 to 59'), ('0 6 * * 7', 'values are 0 to 6'),
                         ('0 0 1,,2 * *', 'values are 1 to 31'), ('0 0 * FOO *', 'JAN'), ('0 0 * * MON-', 'SUN')):
            self.assertIn(why, magehand.cron_problem(bad) or '', bad)
        for good in ('0 9 * * MON-FRI', '0 0 1 jan,jul *', '0 0 ? * SUN', '5/10 * * * *', '@midnight', '@daily'):
            self.assertIsNone(magehand.cron_problem(good), good)
        # Descriptors: spelled exactly (one only when the schedule starts with @), and @every refused: its
        # duration is Go's (no tab after @every, no overflow), which we can't check.
        for bad, why in (('@every 1h', 'not supported'), ('@every\t1h', 'not supported'),
                         ('@every 10000000h', 'not supported'), ('@Daily', 'spelled exactly'),
                         ('@daily ', 'spelled exactly'), (' @daily', 'five fields')):
            self.assertIn(why, magehand.cron_problem(bad) or '', repr(bad))
        for schedule in ('@every\t1h', '@every 10000000h'):  # the command and check refuse them too
            self.assertEqual(self.run_main('job', 'add', 'x', '--schedule', schedule, '--', 'true')[0], 2, repr(schedule))
            doc = self.cronjob(spec__schedule=schedule)
            self.write(doc, name='job-every.yaml')
            self.assertTrue(any('not supported' in e for e in texts(magehand.check_jobs(self.app(), CATALOG_MODELS),
                                                                    'error')), repr(schedule))
            (self.root / 'deploy/base/job-every.yaml').unlink()
            k = self.root / 'deploy/base/kustomization.yaml'
            k.write_text(magehand.remove_resource(k.read_text(), 'job-every.yaml'))
        code, _, err = self.run_main('job', 'add', 'x', '--schedule', '*/0 * * * *', '--', 'true')
        self.assertEqual(code, 2)
        self.assertIn('above 0', err)

    def test_a_multiline_flow_list_keeps_every_resource(self):
        k = self.root / 'deploy/base/kustomization.yaml'
        k.write_text('kind: Kustomization\nresources: [\n  deployment.yaml,  # the app\n  es.yaml\n]\nimages: []\n')
        self.assertEqual(self.add()[0], 0)
        self.assertEqual(magehand.kustomization_resources(k.read_text()), ['deployment.yaml', 'es.yaml',
                                                                           'job-collect.yaml'])
        self.assertIn('images: []', k.read_text())
        self.assertEqual(self.run_main('job', 'rm', 'collect')[0], 0)
        self.assertEqual(magehand.kustomization_resources(k.read_text()), ['deployment.yaml', 'es.yaml'])

    def test_a_layout_it_cannot_edit_safely_writes_nothing(self):
        k = self.root / 'deploy/base/kustomization.yaml'
        odd = 'kind: Kustomization\nlist: &r [deployment.yaml, es.yaml]\nresources: *r\n'
        k.write_text(odd)
        code, _, _ = self.add()
        self.assertEqual(code, 1)
        self.assertEqual(k.read_text(), odd)
        self.assertFalse((self.root / 'deploy/base/job-collect.yaml').exists())
        self.assertIsNone(magehand.edit_kustomization(odd, 'job-x.yaml'))
        self.assertIsNone(magehand.edit_kustomization('resources: [a.yaml]\n', 'a.yaml'))  # already there

    def test_a_job_named_like_the_app_is_not_selected(self):
        code, _, err = self.run_main('job', 'add', 'demo', '--schedule', '@daily', '--', 'true')
        self.assertEqual(code, 0, err)
        doc = yaml_load((self.root / 'deploy/base/job-demo.yaml').read_text())
        labels = magehand.cronjob_parts(doc)[1]['template']['metadata']['labels']
        self.assertNotIn('app.kubernetes.io/name', labels)
        self.assertEqual(labels[magehand.JOB_LABEL], 'demo')
        self.assertEqual(magehand.check_jobs(self.app(), CATALOG_MODELS), [])

    def test_add_refuses_when_the_deployment_selects_what_a_job_carries(self):
        (self.root / 'deploy/base/deployment.yaml').write_text(
            SELECTED.replace('app.kubernetes.io/name: demo', 'app.kubernetes.io/part-of: demo'))
        code, _, _ = self.add()
        self.assertEqual(code, 1)
        self.assertFalse((self.root / 'deploy/base/job-collect.yaml').exists())


BUILD_APP = """jobs:
  build:
    steps:
      - name: Browser check
        env:
          PLAYWRIGHT_VERSION: 1.63.0
          AXE_VERSION: 4.13.0
          AXE_SHA256: 096912f6e77b4b695fc9304b7be65091db42d98de054da674ae222a11cb33f70
          POSTGRES_IMAGE: postgres:18-alpine@sha256:77f585114c32fbca283dc835b0596f4e52b51b4c6662d7810b2f4084f60a1873
        run: |
          /tmp/ui-venv/bin/pip install --quiet "playwright==$PLAYWRIGHT_VERSION" pyyaml==6.0.3
"""


class CheckUI(unittest.TestCase):
    """`check --ui` runs homelab-apps' browser check with build-app.yaml's pins, against the image built here."""

    def run_main(self, *argv):
        """CommandLine.run_main, with a die() message (the SystemExit's text) in stderr."""
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                magehand.main(list(argv))
            except SystemExit as exit_:
                code = exit_.code if isinstance(exit_.code, int) else 1
                if isinstance(exit_.code, str):
                    err.write(exit_.code)
        return code, out.getvalue(), err.getvalue()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name) / 'demo'
        self.root.mkdir()
        (self.root / 'ui-check.yaml').write_text('port: 8080\nenv:\n  DATABASE_URL: ${POSTGRES_URL}\n  MODE: ui\n'
                                                 'pages:\n  - path: /\n')
        self.calls, self.runs, self.result = [], [], 0
        files = {magehand.APPS_BUILD_WORKFLOW: BUILD_APP, magehand.UI_SCRIPT: 'print("ui check")\n'}
        for patch in (mock.patch.object(magehand, 'CACHE', pathlib.Path(tmp.name) / 'cache'),
                      mock.patch.object(magehand, 'runtime', lambda: 'docker'),
                      mock.patch.object(magehand.shutil, 'which', lambda cli: '/usr/bin/' + cli),
                      mock.patch.object(magehand, 'checkout_app', lambda root: None),  # not a git checkout
                      mock.patch.object(magehand, 'update_notice', lambda: None),
                      mock.patch.object(magehand, 'install_method', lambda *a: 'uv'),
                      mock.patch.object(magehand, 'github_file', lambda repo, path, **k: files[path]),
                      mock.patch.object(magehand, 'engine', self.engine),
                      mock.patch.object(magehand, 'ui_state', lambda root: 'the state checked'),
                      mock.patch.object(magehand.subprocess, 'run', self.fake_run),
                      mock.patch.object(magehand.time, 'sleep', lambda s: None)):
            patch.start()
            self.addCleanup(patch.stop)

    failing = ()  # engine() commands that fail, by their first two words

    def engine(self, *args, check=True, env=None):
        self.calls.append((args, env))
        if args[:2] in self.failing:
            return subprocess.CompletedProcess(args, 1, '', 'Error: pull access denied\n')
        if args[0] == 'cp':  # the Playwright container's /out, copied out as the user
            out = pathlib.Path(args[2])
            out.mkdir()
            if self.result == 'no answer':
                (out / magehand.UI_NO_ANSWER).write_text('')
            else:
                (out / 'report.md').write_text('# Browser check\n\n## ok home\n' if self.result == 0 else
                                               '# Browser check\n\n## FAIL home\n- overflow\n')
        return subprocess.CompletedProcess(args, 0, 'app log line\n', '')

    def fake_run(self, argv, **kwargs):
        self.runs.append(argv)
        return subprocess.CompletedProcess(argv, 1 if argv[1] == 'run' and self.result else 0)

    def check(self, *extra):
        return self.run_main('check', '--ui', '-a', 'demo', '--code', str(self.root), *extra)

    def test_only_a_pass_is_remembered(self):
        self.result = 1
        self.check()
        self.assertFalse(magehand.ui_passed_file('demo').exists())
        self.result = 0
        self.check()
        self.assertEqual(magehand.ui_passed_file('demo').read_text(), 'the state checked\n')

    def test_runs_ci_s_script_with_ci_s_pins(self):
        code, out, _ = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn('## ok home', out)
        self.assertIn('next: look at the screenshots in', out)
        build, runner = self.runs
        self.assertEqual(build[:4], ['docker', 'build', '-t', 'magehand/demo:ui-check'])
        self.assertIn('mcr.microsoft.com/playwright/python:v1.63.0-noble', runner)
        self.assertIn('container:magehand-ui-demo-app', runner)
        for pin in ('AXE_SHA256=096912f6e77b4b695fc9304b7be65091db42d98de054da674ae222a11cb33f70',
                    'PYYAML_VERSION=6.0.3', 'PORT=8080'):
            self.assertIn(pin, runner)
        script = self.root.parent / 'cache/ui-check/demo/check/ui_check.py'
        self.assertEqual(script.read_text(), 'print("ui check")\n')  # the platform's script, not a copy

    def test_the_app_runs_as_in_the_cluster_with_its_env_out_of_argv(self):
        self.check()
        app = next((args, env) for args, env in self.calls if args[:1] == ('run',) and '--read-only' in args)
        args, env = app
        for flag in ('--read-only', '--cap-drop', 'no-new-privileges'):
            self.assertIn(flag, args)
        self.assertEqual(env, {'DATABASE_URL': magehand.UI_POSTGRES_URL, 'MODE': 'ui'})
        self.assertNotIn(magehand.UI_POSTGRES_URL, ' '.join(args))
        db = [args for args, _ in self.calls if args[:1] == ('run',) and 'ui-postgres' in args]
        self.assertEqual(len(db), 1)  # DATABASE_URL names it, so the throwaway Postgres starts

    def test_no_postgres_when_the_env_does_not_name_it(self):
        (self.root / 'ui-check.yaml').write_text('pages:\n  - path: /\n')
        self.check()
        self.assertFalse([a for a, _ in self.calls if a[:1] == ('run',) and 'ui-postgres' in a])

    def test_a_failure_exits_1_with_the_report_and_cleans_up(self):
        self.result = 1
        code, out, err = self.check('--json')
        report = json.loads(out)
        self.assertEqual((code, report['ok']), (1, False))
        self.assertIn(f'then `magehand check --ui -a demo --code {self.root}`', report['next'])
        self.assertIn('app log line', err)
        self.assertEqual(self.calls[-2][0], ('rm', '-f', 'magehand-ui-demo-app', 'magehand-ui-demo-postgres',
                                             'magehand-ui-demo-browser'))
        self.assertEqual(self.calls[-1][0], ('network', 'rm', 'magehand-ui-demo'))

    def test_an_app_that_never_answers_names_the_port(self):
        self.result = 'no answer'
        code, out, err = self.check()
        self.assertEqual((code, out), (1, ''))
        self.assertIn('did not answer on port 8080', err)
        self.assertEqual(self.calls[-1][0], ('network', 'rm', 'magehand-ui-demo'))

    def test_no_web_ui_is_nothing_to_check(self):
        (self.root / 'ui-check.yaml').write_text('web_ui: false\n')
        code, out, _ = self.check()
        self.assertEqual((code, self.runs), (0, []))
        self.assertIn('next: push', out)

    def test_a_missing_ui_check_yaml_says_how_to_add_one(self):
        (self.root / 'ui-check.yaml').unlink()
        code, _, err = self.check()
        self.assertEqual(code, 1)
        self.assertIn('web_ui: false', err)

    def test_a_failed_build_stops_before_any_container(self):
        def run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1)
        with mock.patch.object(magehand.subprocess, 'run', run):
            code, _, err = self.check()
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn('build failed', err)

    def test_a_container_that_fails_to_start_says_why_and_cleans_up(self):
        self.failing = (('run', '-d'),)
        code, _, err = self.check()
        self.assertEqual(code, 1)
        self.assertIn('starting Postgres failed: Error: pull access denied', err)
        self.assertEqual(self.calls[-1][0], ('network', 'rm', 'magehand-ui-demo'))

    def test_postgres_that_never_gets_ready_stops_the_run(self):
        self.failing = (('exec', 'magehand-ui-demo-postgres'),)
        code, _, err = self.check()
        self.assertEqual(code, 1)
        self.assertIn('Postgres was not ready within 30s', err)
        ready = next(a for a, _ in self.calls if a[0] == 'exec')
        self.assertIn('127.0.0.1', ready)  # over TCP: initdb's temporary server answers only on its socket

    def test_a_runtime_that_is_not_installed_says_so(self):
        with mock.patch.object(magehand.shutil, 'which', lambda cli: None):
            code, _, err = self.check()
        self.assertEqual((code, self.runs), (1, []))
        self.assertIn('`magehand runtime auto`', err)

    def test_another_app_s_checkout_is_not_checked_under_this_name(self):
        with mock.patch.object(magehand, 'checkout_app', lambda root: 'other'):
            code, _, err = self.check()
        self.assertEqual((code, self.runs), (1, []))
        self.assertIn("is other's code", err)

    def test_a_bad_port_names_the_field(self):
        (self.root / 'ui-check.yaml').write_text('port: 80a\n')
        code, _, err = self.check()
        self.assertEqual(code, 1)
        self.assertIn("port: '80a' is not a port number", err)

    def test_a_second_run_for_the_same_app_waits_for_the_first(self):
        # runs share the cache directory, image tag, network and container names: a second one must not clear them
        (self.root.parent / 'cache/ui-check').mkdir(parents=True)
        with open(self.root.parent / 'cache/ui-check/demo.lock', 'w') as held:
            fcntl.flock(held, fcntl.LOCK_EX)  # the first run, in another worktree
            code, out, err = self.check()
            self.assertEqual((code, out, self.calls, self.runs), (1, '', [], []))  # nothing built, removed or run
            self.assertIn('another `magehand check --ui` for demo is running', err)
        self.assertEqual(self.check()[0], 0)  # once it has finished

    def test_a_last_run_that_cannot_be_cleared_says_what_to_remove(self):
        with mock.patch.object(magehand.shutil, 'rmtree', mock.Mock(side_effect=PermissionError('denied'))):
            code, _, err = self.check()
        self.assertEqual(code, 1)
        self.assertIn('cannot clear the last run', err)

    def test_it_is_the_browser_check_only(self):
        code, _, err = self.check('--manifests-only')
        self.assertEqual(code, 2)
        self.assertIn('--ui runs the browser check only', err)

    def test_an_env_name_that_is_not_a_variable_is_refused(self):
        with self.assertRaises(SystemExit):
            magehand.ui_env({'env': {'A B': 'x'}})

    def test_a_workflow_without_the_step_says_to_tell_the_owner(self):
        with mock.patch.object(magehand, 'github_file', lambda *a, **k: 'jobs: {}\n'), \
                self.assertRaises(SystemExit) as stop:
            magehand.ui_pins()
        self.assertIn('tell the owner', str(stop.exception.code))


def yaml_load(text):
    import yaml as pyyaml
    return pyyaml.safe_load(text)


ManagedCopy.run_main = CommandLine.run_main


class ModuleConstants(unittest.TestCase):
    def test_no_module_level_name_is_assigned_twice(self):
        # check --ui's BUILD_WORKFLOW (homelab-apps' build-app.yaml) once replaced the app repo's, and release and
        # status then looked for runs no app repo has (0.40.0-0.42.1)
        import ast
        tree = ast.parse(pathlib.Path(magehand.__file__).read_text())
        seen = {}
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
            for target in targets:
                if isinstance(target, ast.Name) and target.id.isupper():
                    self.assertFalse(target.id in seen, f'{target.id} assigned at lines {seen.get(target.id)} and {node.lineno}')
                    seen[target.id] = node.lineno

    def test_app_builds_are_read_from_the_template_s_workflow(self):
        self.assertEqual(magehand.BUILD_WORKFLOW, APP_BUILD)


class PostDeployChecks(unittest.TestCase):
    def test_schema_accepts_platform_forms_and_boundaries(self):
        for method, extra in [('GET', {}), ('HEAD', {}), ('GET', {'body_contains': 'ok'}),
                              ('GET', {'json_key': 'ok'})]:
            checks = [{'method': method, 'path': '/health?ready=1', 'status': 200, **extra}]
            self.assertEqual(magehand.parse_post_checks(magehand.yaml.safe_dump(
                {'version': 1, 'checks': checks})), checks)

    def test_schema_rejects_unsafe_and_malformed_documents(self):
        base = {'method': 'GET', 'path': '/', 'status': 200}
        invalid = [dict(base, **patch) for patch in (
            {'method': 'POST'}, {'path': 'https://example.com/'}, {'path': '//example.com'},
            {'path': '/%2e%2e/a'}, {'path': '/%252e%252e/a'}, {'path': '/a%2fb'}, {'path': '/a/./b'}, {'path': '/a#b'}, {'path': '/a b'},
            {'path': '/a\\b'}, {'path': '/' + 'a' * 2048}, {'status': True}, {'status': 600},
            {'status': '200'}, {'headers': {}}, {'code': 'print(1)'}, {'body_contains': ''},
            {'json_key': 'a' * 1025}, {'json_key': 'ok', 'body_contains': 'ok'},
            {'method': 'HEAD', 'json_key': 'ok'})]
        docs = [{'version': 1, 'checks': [c]} for c in invalid]
        docs += [{'version': True, 'checks': [base]}, {'version': 2, 'checks': [base]},
                 {'version': 1, 'checks': []}, {'version': 1, 'checks': [base.copy() for _ in range(21)]},
                 {'version': 1, 'checks': [base], 'url': 'https://example.com'}]
        texts = [magehand.yaml.safe_dump(d) for d in docs]
        texts += ['version: 1\nversion: 1\nchecks: []', 'version: 1\nchecks: &x [*x]',
                  '[]', 'checks: [', '1: value', 'x' * 32769, '!!python/object:bad {}']
        for text in texts:
            with self.subTest(text=text[:120]), self.assertRaises(ValueError):
                magehand.parse_post_checks(text)

    def test_optional_file_findings_and_scaffold_preservation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self.assertEqual(magehand.check_post_checks(root), [])
            path = root / 'deploy/checks.yaml'
            path.parent.mkdir()
            original = 'version: 1\nchecks:\n  - {method: GET, path: /, status: 200}\n'
            path.write_text(original)
            self.assertEqual(magehand.check_post_checks(root), [])
            self.assertFalse(any(f['where'] == 'deploy/checks.yaml'
                                 for f in magehand.check_deploy_files(root, 'demo')))
            magehand.scaffold(root, 'demo', 'demo')
            self.assertEqual(path.read_text(), original)
            path.write_bytes(b'\xff')
            self.assertEqual(magehand.check_post_checks(root)[0]['level'], 'error')
            path.write_text('version: 2')
            finding = magehand.check_deploy_files(root, 'demo')[0]
            self.assertEqual(finding['where'], 'deploy/checks.yaml')
            self.assertIn('Post-deploy checks', finding['see'])

    def test_commit_context_states_and_latest_result(self):
        for status, expected in [('success', 'ok'), ('failure', 'failed'), ('error', 'failed'),
                                 ('pending', 'pending')]:
            result = {'statuses': [{'id': 1, 'context': 'other', 'state': 'success'},
                                   {'id': 2, 'context': 'homelab/post-deploy', 'state': status,
                                    'description': 'endpoint result', 'target_url': 'https://example.com/check'}]}
            with mock.patch.object(magehand, 'gh_query', return_value=(result, None)) as query:
                stage = magehand.post_deploy_stage('example/demo', 'a' * 40, 'demo')
            query.assert_called_once_with('api', 'repos/example/demo/commits/' + 'a' * 40 + '/status')
            self.assertEqual(stage['state'], expected)
            self.assertIn('endpoint result', stage['text'])
            self.assertEqual(stage['commit'], 'a' * 40)
        with mock.patch.object(magehand, 'gh_query', return_value=({'statuses': []}, None)):
            self.assertEqual(magehand.post_deploy_stage('example/demo', 'abc', 'demo')['state'], 'unknown')
        with mock.patch.object(magehand, 'gh_query', return_value=(None, 'access denied')):
            self.assertEqual(magehand.post_deploy_stage('example/demo', 'abc', 'demo')['state'], 'error')

    def test_a_railway_app_reads_its_own_dev_probe_context(self):
        # The Railway dev probe publishes homelab/railway-post-deploy; the lab's homelab/post-deploy never comes.
        result = {'statuses': [{'id': 3, 'context': 'homelab/railway-post-deploy', 'state': 'success',
                                'description': '1 Railway dev HTTP checks passed'}]}
        with mock.patch.object(magehand, 'gh_query', return_value=(result, None)):
            self.assertEqual(magehand.post_deploy_stage('example/demo', 'a' * 40, 'demo')['state'], 'unknown')
            stage = magehand.post_deploy_stage('example/demo', 'a' * 40, 'demo', magehand.RAILWAY_POST_DEPLOY)
        self.assertEqual(stage['state'], 'ok')
        self.assertEqual(stage['text'], 'homelab/railway-post-deploy: 1 Railway dev HTTP checks passed')




# A stand-in for pre-commit (homelab#611 tests): it fails when a file the range changes holds BAD in the directory it
# runs in. That's how real pre-commit behaves: it reads the files of its checkout, so a check of the wrong
# directory's files gives the wrong answer (magehand#110's review).
FAKE_PRE_COMMIT = '''#!/bin/sh
echo "fake pre-commit: checking (commits: ${PLATFORM_CHECKS_RANGE:-none})"
from=""; to=""; all=""
while [ $# -gt 0 ]; do
  case "$1" in --from-ref) from="$2"; shift;; --to-ref) to="$2"; shift;; --all-files) all=1;; esac; shift
done
if [ -n "$all" ]; then files=$(git ls-files); else files=$(git diff --name-only "$from...$to"); fi
for f in $files; do [ -f "$f" ] && grep -q BAD "$f" && { echo "BAD in $f"; exit 1; }; done
exit 0
'''


class Verify(unittest.TestCase):
    """`verify` and `hooks` (homelab#611): the platform's checks before a push, on the exact commit, as CI checks it."""

    def git(self, top, *args):
        return subprocess.run(['git', '-C', str(top), *args], check=True, capture_output=True, text=True,
                              env={k: v for k, v in os.environ.items() if not k.startswith('GIT_')}).stdout.strip()

    def repo(self, origin='https://github.com/davidlarrimore/demo.git', files=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        top = pathlib.Path(tmp.name).resolve() / 'demo'
        top.mkdir()
        self.git(top, 'init', '-q', '-b', 'main')
        self.git(top, 'config', 'user.email', 't@example.com')
        self.git(top, 'config', 'user.name', 't')
        self.git(top, 'remote', 'add', 'origin', origin)
        for name, text in (files or {'a.py': 'x = 1\n'}).items():
            (top / name).parent.mkdir(parents=True, exist_ok=True)
            (top / name).write_text(text)
        self.git(top, 'add', '-A')
        self.git(top, 'commit', '-q', '-m', 'one')
        self.git(top, 'update-ref', 'refs/remotes/origin/main', 'HEAD')  # as if fetched: branches start here
        return top

    def commit(self, top, name, text, branch=None):
        if branch:
            self.git(top, 'checkout', '-q', '-B', branch)
        (top / name).write_text(text)
        self.git(top, 'add', name)
        self.git(top, 'commit', '-q', '-m', f'{name}')
        return self.git(top, 'rev-parse', 'HEAD')

    def setup_verify(self, top, fake=True, workflows=None, app=False):
        """Mocks GitHub and the installs; with `fake`, runs the stand-in pre-commit for real in the worktree."""
        quality = top.parent / 'quality'
        quality.mkdir(exist_ok=True)
        pc = top.parent / 'pre-commit'
        pc.write_text(FAKE_PRE_COMMIT)
        pc.chmod(0o755)
        refs = []
        patches = [mock.patch.object(magehand, 'quality_pin', lambda ref='main': refs.append(ref) or 'f' * 40),
                   mock.patch.object(magehand, 'quality_tree', lambda sha: quality),
                   mock.patch.object(magehand, 'ensure_eslint', lambda q, t: None),
                   mock.patch.object(magehand, 'pre_commit_bin', lambda q: pc),
                   mock.patch.object(magehand, 'CACHE', top.parent / 'cache'),
                   mock.patch.object(magehand, 'APPS_DIR', None)]  # `check --apps-dir` tests leave it set
        if app:
            patches.append(mock.patch.object(magehand.subprocess, 'run', wraps=subprocess.run))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        cwd = os.getcwd()
        os.chdir(top)
        self.addCleanup(os.chdir, cwd)
        return refs

    def main(self, *argv, stdin=''):
        with mock.patch.object(magehand.sys, 'stdin', io.StringIO(stdin)):
            return CommandLine.run_main(self, *argv)

    def test_the_pin_is_the_tools_commit_of_the_checks_yaml_the_repo_calls(self):
        sha = 'c' * 40
        seen = []

        def file(repo, path, ref='main', **k):
            seen.append(ref)
            return f'      - uses: {magehand.APPS_REPO}/.github/actions/tools@{sha} # main\n'
        with mock.patch.object(magehand, 'github_file', file):
            self.assertEqual(magehand.quality_pin('v3'), sha)
        self.assertEqual(seen, ['v3'])  # the caller's ref, not homelab-apps' main (magehand#110's review)
        top = self.repo(files={'.github/workflows/build.yaml':
                               f'jobs:\n  checks:\n    uses: {magehand.APPS_REPO}/.github/workflows/checks.yaml@abc123\n'})
        self.assertEqual(magehand.checks_ref(top), 'abc123')
        self.assertIsNone(magehand.checks_ref(self.repo()))
        with mock.patch.object(magehand, 'github_file', lambda *a, **k: 'jobs: {}\n'), self.assertRaises(SystemExit):
            magehand.quality_pin()

    def test_the_config_is_fetched_once_per_commit_and_a_finished_copy_is_kept(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sha, fetched = 'd' * 40, []
        tree = [('.github/quality/pre-commit-config.yaml', '100644'), ('.github/quality/ast-grep/scan.py', '100755'),
                ('.github/quality/node_modules/x/index.js', '100644'), ('README.md', '100644')]

        def file(repo, path, ref='main', **k):
            fetched.append(path)
            return f'# {path} at {ref[:7]}\n'
        with mock.patch.object(magehand, 'CACHE', pathlib.Path(tmp.name)), mock.patch.object(magehand, 'APPS_DIR', None), \
                mock.patch.object(magehand, 'github_tree', lambda repo, ref: tree), \
                mock.patch.object(magehand, 'github_file', file):
            first = magehand.quality_tree(sha)
            again = magehand.quality_tree(sha)
        self.assertEqual(first, again)
        self.assertEqual(sorted(fetched), ['.github/quality/ast-grep/scan.py', '.github/quality/pre-commit-config.yaml'])
        self.assertTrue(os.access(first / 'ast-grep' / 'scan.py', os.X_OK))
        self.assertEqual([p.name for p in first.parent.iterdir()], [sha])  # no staging left behind

    def test_a_commit_without_the_config_says_so(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.object(magehand, 'CACHE', pathlib.Path(tmp.name)), mock.patch.object(magehand, 'APPS_DIR', None), \
                mock.patch.object(magehand, 'github_tree', lambda repo, ref: [('.github/quality/ruff.toml', '100644')]), \
                self.assertRaises(SystemExit) as exit_:
            magehand.quality_tree('e' * 40)
        self.assertIn('predate homelab#611', str(exit_.exception.code))

    def test_a_repo_with_its_own_copy_is_checked_with_it(self):
        # magehand#112's review: magehand (public: it can't call the platform's private workflow) and homelab-apps
        # check with their own .github/quality in CI, so a local pass must use that copy, not homelab-apps' main.
        top = self.repo(files={'a.py': 'x = 1\n', 'old.py': 'BAD\n',
                               '.github/quality/pre-commit-config.yaml': 'repos: []\n'})
        refs = self.setup_verify(top)
        used = []
        pc = top.parent / 'pre-commit'
        with mock.patch.object(magehand, 'pre_commit_bin', lambda q: used.append(q) or pc):
            self.commit(top, 'a.py', 'x = 2\n', branch='feature')
            code, _, _ = self.main('verify')
            self.assertEqual(code, 0)  # old.py is outside the change
            self.assertEqual(refs, [])  # no pin looked up
            self.assertEqual(used[-1].relative_to(used[-1].parents[1]).as_posix(), magehand.QUALITY_DIR)
            self.assertNotEqual(used[-1], top / magehand.QUALITY_DIR)  # the commit's copy, in its worktree
            # A change to the copy checks every file, as CI does: old.py's finding now counts.
            self.commit(top, '.github/quality/pre-commit-config.yaml', 'repos: []  # new rule\n')
            code, out, _ = self.main('verify')
            self.assertEqual(code, 1)
            self.assertIn('(every file', out)  # the scope it really checked (magehand#112's review)
            # Every file, and still the commits, for the secrets hook (magehand#114's review).
            base = self.git(top, 'merge-base', 'origin/main', 'HEAD')
            self.assertIn(f"(commits: {base}..{self.git(top, 'rev-parse', 'HEAD')})", out)
        with mock.patch.dict(os.environ, {'PLATFORM_CHECKS_RANGE': 'x..y'}):
            self.assertNotIn('PLATFORM_CHECKS_RANGE', magehand.child_env())  # magehand's to set, never inherited
        # A repo that calls the platform's checks.yaml uses its pin, own copy or not; --apps-dir names the config.
        self.assertIsNone(magehand.own_quality(top, 'main'))
        with mock.patch.object(magehand, 'APPS_DIR', '/elsewhere'):
            self.assertIsNone(magehand.own_quality(top, None))
        self.assertEqual(magehand.own_quality(top, None), top / magehand.QUALITY_DIR)

    def test_apps_dir_needs_no_pin_lookup(self):
        # magehand#112's review: --apps-dir names the config, so GitHub being unreachable mustn't stop it.
        top = self.repo()
        refs = self.setup_verify(top)
        self.commit(top, 'a.py', 'x = 2\n', branch='feature')
        code, out, _ = self.main('verify', '--apps-dir', str(top.parent))
        self.assertEqual((code, refs), (0, []))
        self.assertIn('not recorded: --apps-dir', out)

    def test_the_checkout_is_at_its_real_path(self):
        # homelab-apps#561: npm ci failed under macOS's symlinked temporary directory; a symlinked TMPDIR here too.
        top = self.repo()
        with tempfile.TemporaryDirectory() as real:
            link = pathlib.Path(real).parent / (pathlib.Path(real).name + '-link')
            link.symlink_to(real)
            self.addCleanup(link.unlink)
            with mock.patch.object(magehand.tempfile, 'tempdir', str(link)):
                with magehand.commit_checkout(top, self.git(top, 'rev-parse', 'HEAD')) as work:
                    self.assertEqual(work, work.resolve())
                    self.assertTrue((work / 'a.py').is_file())

    def test_the_commit_is_checked_not_the_working_tree(self):
        # magehand#110's review: pre-commit reads the checkout's files, so a bad commit on another branch passed
        # while a good file was checked out. Checks run in a worktree of the exact commit.
        top = self.repo()
        bad = self.commit(top, 'b.py', 'BAD\n', branch='feature')
        self.git(top, 'checkout', '-q', 'main')
        (top / 'b.py').write_text('fine\n')  # a good file of that name in the working tree
        self.setup_verify(top)
        code, _, err = self.main('verify', '--pre-push', 'origin', 'u',
                                 stdin=f'refs/heads/feature {bad} refs/heads/feature {"0" * 40}\n')
        self.assertEqual(code, 1)
        self.assertIn('push stopped', err)
        self.assertNotIn(bad, magehand.verified_commits(top))
        # and the other way round: a staged fix of a bad commit doesn't make the commit pass
        self.git(top, 'checkout', '-q', '-f', 'feature')
        (top / 'b.py').write_text('fixed\n')
        self.git(top, 'add', 'b.py')
        code, out, _ = self.main('verify', '--json')
        self.assertEqual((code, json.loads(out)['ok']), (1, False))
        self.assertEqual(self.git(top, 'worktree', 'list').count('\n'), 0)  # the temporary worktree is gone

    def test_a_pass_records_the_commit_over_ci_s_range_only(self):
        # magehand#110's review: an incremental push checked only the new commits, and recorded HEAD as verified.
        top = self.repo()
        first = self.commit(top, 'b.py', 'BAD\n', branch='feature')  # pushed earlier, never verified
        second = self.commit(top, 'c.py', 'fine\n')
        self.setup_verify(top)
        code, _, _ = self.main('verify', '--pre-push', 'origin', 'u',
                               stdin=f'refs/heads/feature {second} refs/heads/feature {first}\n')
        self.assertEqual(code, 1)  # CI's range (from origin/main) still has b.py's BAD
        self.git(top, 'rm', '-q', 'b.py')
        self.git(top, 'commit', '-q', '-m', 'drop it')
        fixed = self.git(top, 'rev-parse', 'HEAD')
        code, _, _ = self.main('verify', '--pre-push', 'origin', 'u',
                               stdin=f'refs/heads/feature {fixed} refs/heads/feature {second}\n')
        self.assertEqual(code, 0)
        self.assertEqual(magehand.verified_commits(top), [fixed])

    def test_the_pin_and_eslint_come_from_the_commit_checked(self):
        # magehand#110's review: they came from the checkout you were in, not the pushed commit.
        call = lambda ref: f'jobs:\n  c:\n    uses: {magehand.APPS_REPO}/.github/workflows/checks.yaml@{ref}\n'  # noqa: E731
        top = self.repo(files={'a.py': 'x = 1\n', '.github/workflows/build.yaml': call('old')})
        self.git(top, 'checkout', '-q', '-b', 'feature')
        (top / '.github/workflows/build.yaml').write_text(call('new'))
        (top / 'web.js').write_text('export const x = 1;\n')
        self.git(top, 'add', '-A')
        self.git(top, 'commit', '-q', '-m', 'newer checks, and JS')
        feature = self.git(top, 'rev-parse', 'HEAD')
        self.git(top, 'checkout', '-q', 'main')
        refs = self.setup_verify(top)
        eslint = []
        with mock.patch.object(magehand, 'ensure_eslint', lambda quality, where: eslint.append((where / 'web.js').exists())):
            code, _, _ = self.main('verify', '--pre-push', 'origin', 'u',
                                   stdin=f'refs/heads/feature {feature} refs/heads/feature {"0" * 40}\n')
        self.assertEqual((code, refs, eslint), (0, ['new'], [True]))

    def test_eslint_is_installed_below_no_symlink(self):
        # #118: npm refuses a prefix below a symlink, so a linked cache folder stopped every push with JS.
        top = self.repo(files={'web.js': 'export const x = 1;\n'})
        (top.parent / 'real/quality').mkdir(parents=True)
        (top.parent / 'cache').symlink_to(top.parent / 'real')
        ran = []
        with mock.patch.object(magehand.shutil, 'which', lambda name: '/bin/npm'), \
                mock.patch.object(magehand, 'run_to', lambda argv, out: ran.append(argv) or 0), \
                contextlib.redirect_stderr(io.StringIO()):
            magehand.ensure_eslint(top.parent / 'cache/quality', top)
        self.assertEqual(ran[0][3], str((top.parent / 'real/quality').resolve()))

    def test_no_comparison_checks_every_file(self):
        # magehand#110's review: without origin/main the push went through unchecked.
        top = self.repo()
        bad = self.commit(top, 'b.py', 'BAD\n', branch='feature')
        self.git(top, 'update-ref', '-d', 'refs/remotes/origin/main')
        self.setup_verify(top)
        code, _, err = self.main('verify', '--pre-push', 'origin', 'u',
                                 stdin=f'refs/heads/feature {bad} refs/heads/feature {"0" * 40}\n')
        self.assertEqual(code, 1)
        self.assertIn('push stopped', err)

    def test_skip_is_not_passed_to_pre_commit(self):
        # magehand#110's review: an inherited SKIP left hooks out and the run was recorded as a full pass.
        top = self.repo()
        self.commit(top, 'b.py', 'BAD\n', branch='feature')
        self.setup_verify(top)
        pc = top.parent / 'pre-commit'
        pc.write_text(FAKE_PRE_COMMIT.replace('echo "fake pre-commit: checking"',
                                              'echo "fake pre-commit: checking"\n[ -n "$SKIP" ] && exit 0'))
        with mock.patch.dict(os.environ, {'SKIP': 'ruff-check', 'PRE_COMMIT_ALLOW_NO_CONFIG': '1'}):
            code, out, _ = self.main('verify', '--json')
        self.assertEqual((code, json.loads(out)['recorded']), (1, False))
        self.assertNotIn('SKIP', magehand.child_env() if 'SKIP' not in os.environ else {})
        with mock.patch.dict(os.environ, {'SKIP': 'x', 'PRE_COMMIT_HOME': '/c', 'PRE_COMMIT_COLOR': 'never'}):
            env = magehand.child_env()
        self.assertEqual(('SKIP' in env, env.get('PRE_COMMIT_HOME'), 'PRE_COMMIT_COLOR' in env), (False, '/c', False))

    def test_an_app_runs_check_strict(self):
        # magehand#110's review: plain `check` skips a rule whose tool is missing; CI runs --strict.
        top = self.repo(files={'a.py': 'x = 1\n', 'ui-check.yaml': 'pages: []\n'})
        self.commit(top, 'b.py', 'fine\n', branch='feature')
        self.setup_verify(top)
        ran = []
        real = magehand.run_to
        with mock.patch.object(magehand, 'run_to',
                               lambda cmd, out, **kw: ran.append(cmd) or (0 if 'magehand' in cmd else real(cmd, out, **kw))):
            self.assertEqual(self.main('verify')[0], 0)
        self.assertIn([sys.executable, '-m', 'magehand', 'check', '--strict'], ran)

    def test_a_python_too_old_for_the_pins_is_not_picked(self):
        # magehand#120, #128: without uv, 3.10 was picked and pip then refused pre-commit's pins (3.11+).
        with tempfile.TemporaryDirectory() as folder:
            tmp = pathlib.Path(folder)

            def python(name, version):
                exe = tmp / name  # answers the version question as that Python would
                exe.write_text(f'#!{sys.executable}\nimport sys\nsys.version_info = {version}\nexec(sys.argv[2])\n')
                exe.chmod(0o755)
                return str(exe)
            with mock.patch.dict(os.environ, {'PATH': str(tmp)}), mock.patch.object(magehand, 'CACHE', tmp / 'cache'):
                old = python('python3.10', (3, 10, 9))
                self.assertEqual(magehand.venv_maker((3, 10)), old)  # enough for the MCP SDK's pins
                self.assertIsNone(magehand.venv_maker((3, 11)))
                (tmp / 'pre-commit-requirements.txt').write_text('')
                with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()) as err:
                    magehand.pre_commit_bin(tmp)
                self.assertIn('pre-commit needs Python 3.11 or newer', f'{stop.exception} {err.getvalue()}')
                new = python('python3', (3, 11, 0))
                self.assertEqual(magehand.venv_maker((3, 11)), new)

    def test_targets(self):
        top = self.repo()
        base = self.git(top, 'rev-parse', 'HEAD')
        a = self.commit(top, 'b.py', 'x\n', branch='x')
        z = magehand.ZERO_SHA
        targets = magehand.verify_targets(top, [
            f'refs/heads/x {a} refs/heads/x {base}',      # an update: CI's range, from the merge base
            f'refs/heads/gone {z} refs/heads/gone {a}',   # a deletion: nothing to check
            f'refs/tags/v1 {a} refs/tags/v1 {z}',         # a tag: nothing to check
            f'refs/heads/main {a} refs/heads/main {base}',  # straight to the default branch: the new commits, no record
            f'refs/heads/main {a} refs/heads/main {z}',     # a new default branch: every file, no record
            f'refs/heads/same {a} refs/heads/same {a}',   # nothing new
            'garbage'])
        r = f'{base}..{a}'
        # A new default branch on the remote (a mirror): every file, no record, and still the commits since main.
        self.assertEqual(targets, [(a, base, a, True, r), (a, base, a, False, r), (a, None, None, False, r)])
        # --all still scans the branch's commits for secrets, from the merge base (magehand#114's review)...
        self.assertEqual(magehand.verify_targets(top, everything=True), [(a, None, None, True, r)])
        # ...and with no shared history there is no range to scan, so no record either, push or --all.
        self.git(top, 'update-ref', '-d', 'refs/remotes/origin/main')
        self.assertEqual(magehand.verify_targets(top, everything=True), [(a, None, None, False, None)])
        self.assertEqual(magehand.verify_targets(top, [f'refs/heads/x {a} refs/heads/x {base}']),
                         [(a, None, None, False, None)])

    def test_verify_all_passes_the_commit_range_and_only_takes_gitleaks(self):
        top = self.repo()
        a = self.commit(top, 'b.py', 'fine\n', branch='feature')
        base = self.git(top, 'merge-base', 'origin/main', 'HEAD')
        self.setup_verify(top)
        code, out, _ = self.main('verify', '--all')
        self.assertEqual(code, 0)
        self.assertIn(f'(commits: {base}..{a})', out)
        self.assertIn('; recorded', out)
        code, out, _ = self.main('verify', '--only', 'gitleaks')  # magehand#114's review: a valid choice
        self.assertEqual(code, 0)
        # No merge base: a pass, not recorded, and the reason and the fix are about the base, not --apps-dir.
        self.git(top, 'update-ref', '-d', 'refs/remotes/origin/main')
        code, out, _ = self.main('verify', '--all')
        self.assertEqual(code, 0)
        self.assertIn('not recorded: no merge base', out)
        self.assertIn('git fetch origin', out)
        self.assertNotIn('--apps-dir', out)
        # Here origin/main is gone: fetch it explicitly as a remote-tracking ref.
        self.assertIn('`git fetch origin refs/heads/main:refs/remotes/origin/main`', magehand.fetch_step(top))
        # A single-branch shallow clone: unshallow and fetch the ref (#114's review), checked by doing it for real.
        with tempfile.TemporaryDirectory() as tmp:
            clone = pathlib.Path(tmp) / 'clone'
            self.git(top, 'checkout', '-q', 'main')
            self.commit(top, 'm.py', 'm\n')
            self.git(top, 'checkout', '-q', 'feature')
            self.commit(top, 'f.py', 'f\n')
            subprocess.run(['git', 'clone', '-q', '--depth=1', '-b', 'feature', f'file://{top}', str(clone)],
                           check=True, capture_output=True)
            self.assertIsNone(magehand.git_out(['merge-base', 'HEAD', 'origin/main'], clone))
            step = magehand.fetch_step(clone)
            self.assertIn('git fetch --unshallow origin refs/heads/main:refs/remotes/origin/main', step)
            subprocess.run(['git', '-C', str(clone), 'fetch', '-q', '--unshallow', 'origin',
                            'refs/heads/main:refs/remotes/origin/main'], check=True, capture_output=True)
            self.assertIsNotNone(magehand.git_out(['merge-base', 'HEAD', 'origin/main'], clone))  # the step works
        # A default branch whose name holds shell syntax stays one quoted argument.
        with mock.patch.object(magehand, 'default_base', lambda top: 'origin/a;touch x'), \
                mock.patch.object(magehand, 'git_out', lambda args, root=None: None):
            step = magehand.fetch_step(top)
        command = step.split('`')[1]
        self.assertEqual(shlex.split(command), ['git', 'fetch', 'origin', 'refs/heads/a;touch x:refs/remotes/origin/a;touch x'])

    def test_verify_json_is_only_json(self):
        # magehand#110's review: pre-commit's own output went to stdout before the JSON object.
        top = self.repo()
        self.commit(top, 'b.py', 'fine\n', branch='feature')
        refs = self.setup_verify(top)
        code, out, err = self.main('verify', '--json')
        result = json.loads(out)  # nothing but the object
        self.assertTrue(result['ok'] and result['recorded'])
        self.assertIn('fake pre-commit: checking', err)
        self.assertEqual(refs, ['main'])  # no checks.yaml call in this repo: homelab-apps' main

    def test_only_and_apps_dir_never_record(self):
        top = self.repo()
        self.commit(top, 'b.py', 'fine\n', branch='feature')
        self.setup_verify(top)
        code, out, _ = self.main('verify', '--only', 'eslint')
        self.assertIn('not recorded: --only runs one check', out)
        with mock.patch.object(magehand, 'APPS_DIR', str(top.parent)):
            code, out, _ = self.main('verify', '--apps-dir', str(top.parent))
        self.assertIn('not recorded: --apps-dir is not what CI runs', out)
        self.assertEqual(magehand.verified_commits(top), [])

    def test_a_tool_repo_is_not_checked_as_an_app(self):
        # magehand#110's review: any owner repo but homelab and homelab-apps was run through `magehand check`.
        top = self.repo(origin='https://github.com/davidlarrimore/magehand.git')
        self.commit(top, 'b.py', 'fine\n', branch='feature')
        self.setup_verify(top)
        with mock.patch.object(magehand.subprocess, 'run', wraps=subprocess.run) as run:
            self.assertEqual(self.main('verify')[0], 0)
        self.assertFalse(any('check' in (c.args[0] if c.args else []) and '-m' in (c.args[0] if c.args else [])
                             for c in run.call_args_list))

    def test_outside_the_homelab_s_repos(self):
        top = self.repo(origin='https://github.com/someone-else/demo.git')
        cwd = os.getcwd()
        os.chdir(top)
        self.addCleanup(os.chdir, cwd)
        with self.assertRaises(SystemExit) as exit_:
            magehand.main(['verify'])
        self.assertIn('checks only those', str(exit_.exception.code))
        # a hook in a shared hooks directory must not stop another repo's push (magehand#110's review)
        self.assertEqual(self.main('verify', '--pre-push', 'origin', 'u', stdin='x y z w\n')[0], 0)

    def test_hooks_install_status_remove(self):
        top = self.repo()
        cwd = os.getcwd()
        os.chdir(top)
        self.addCleanup(os.chdir, cwd)
        hook = top / '.git' / 'hooks' / 'pre-push'
        code, out, _ = CommandLine.run_main(self, 'hooks', 'status', '--json')
        self.assertEqual((code, json.loads(out)['state']), (0, 'missing'))
        self.assertEqual(CommandLine.run_main(self, 'hooks', 'install')[0], 0)
        self.assertEqual(hook.read_text(), magehand.HOOK_SCRIPT)
        self.assertTrue(os.access(hook, os.X_OK))
        self.assertTrue(magehand.doctor_hook()[1])
        hook.write_text(magehand.HOOK_SCRIPT.replace('exec', '# an older line\nexec'))
        self.assertEqual(json.loads(CommandLine.run_main(self, 'hooks', 'status', '--json')[1])['state'], 'outdated')
        CommandLine.run_main(self, 'hooks', 'install')
        self.assertEqual(hook.read_text(), magehand.HOOK_SCRIPT)
        self.assertEqual(CommandLine.run_main(self, 'hooks', 'remove')[0], 0)
        self.assertFalse(hook.exists())

    def test_another_tool_s_hook_is_never_replaced(self):
        top = self.repo()
        cwd = os.getcwd()
        os.chdir(top)
        self.addCleanup(os.chdir, cwd)
        hook = top / '.git' / 'hooks' / 'pre-push'
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text('#!/bin/sh\nnpx husky-run pre-push\n')
        code, out, _ = CommandLine.run_main(self, 'hooks', 'install')
        self.assertEqual(code, 1)
        self.assertIn('magehand verify --pre-push', out)
        CommandLine.run_main(self, 'hooks', 'remove')
        self.assertEqual(hook.read_text(), '#!/bin/sh\nnpx husky-run pre-push\n')
        self.assertFalse(magehand.doctor_hook()[1])

    def test_a_shared_hooks_path_gets_nothing_installed(self):
        # magehand#110's review: core.hooksPath shared by several repos made one repo's install everyone's.
        top = self.repo()
        shared = top.parent / 'shared-hooks'
        shared.mkdir()
        self.git(top, 'config', 'core.hooksPath', str(shared))
        cwd = os.getcwd()
        os.chdir(top)
        self.addCleanup(os.chdir, cwd)
        code, out, _ = CommandLine.run_main(self, 'hooks', 'install')
        self.assertEqual(code, 1)
        self.assertIn('core.hooksPath', out)
        self.assertEqual(list(shared.iterdir()), [])
        self.assertFalse((top / '.git' / 'hooks' / 'pre-push').exists())
        self.assertEqual(json.loads(CommandLine.run_main(self, 'hooks', 'status', '--json')[1])['state'], 'shared')
        self.assertFalse(magehand.doctor_hook()[1])

    def test_the_hook_script_lets_a_push_through_without_magehand(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        hook = pathlib.Path(tmp.name) / 'pre-push'
        hook.write_text(magehand.HOOK_SCRIPT)
        out = subprocess.run(['/bin/sh', str(hook), 'origin', 'url'], capture_output=True, text=True,  # noqa: PLW1510
                             env={'PATH': '/usr/bin:/bin'}, input='')
        self.assertEqual(out.returncode, 0)
        self.assertIn('not checked', out.stderr)


class PrReadyNeedsVerify(unittest.TestCase):
    """`pr ready` asks for a local `magehand verify` of the PR's head (homelab#611); --force says so on the PR."""
    GREEN = PrReady.GREEN
    run_pr = PrReady.run_pr

    def setUp(self):
        which = shutil.which
        for target, value in ((magehand.shutil, ('which', lambda name, *a, **k: '/usr/bin/gh' if name == 'gh'
                                                 else which(name, *a, **k))),
                              (magehand, ('verified_commits', lambda top: []))):
            patch = mock.patch.object(target, *value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_an_unverified_head_is_not_readied(self):
        code, out, writes = self.run_pr()
        self.assertEqual(code, 1)
        self.assertIn('has not passed `magehand verify`', out)
        self.assertIn("next: in the PR's checkout, at aaaaaaa", out)
        self.assertEqual(writes, [])  # no review requested, nothing marked ready

    def test_force_readies_it_and_says_so_on_the_pr(self):
        code, out, writes = self.run_pr(extra=('--force',))
        self.assertEqual(code, 0)
        comment = next(w for w in writes if w[:2] == ('pr', 'comment'))
        self.assertIn('has not passed `magehand verify`', comment[-1])
        self.assertIn('said on the PR that `magehand verify` was skipped (--force)', out)
        self.assertTrue(any(w[:2] == ('pr', 'ready') for w in writes))

    def test_outside_a_checkout_it_is_unverified(self):
        # magehand#110's review: with GH_REPO and no checkout, the gate was skipped.
        with mock.patch.object(magehand, 'checkout_top', lambda root=None: None):
            code, out, writes = self.run_pr()
        self.assertEqual((code, writes), (1, []))
        self.assertIn('no checkout here', out)

    def test_force_stops_if_its_comment_fails(self):
        # magehand#110's review: --force readied the PR though the disclosure wasn't posted.
        code, out, writes = self.run_pr(extra=('--force',), comment_fails=True)
        self.assertEqual(code, 1)
        self.assertFalse(any(w[:2] == ('pr', 'ready') for w in writes))  # nothing readied
        self.assertIn('the --force comment could not be posted (HTTP 403)', out)

    def test_force_reports_readiness_only_once_it_happens(self):
        # magehand#110's review: with the disclosure posted and the review request refused, it said "readied".
        code, out, writes = self.run_pr(extra=('--force',), refused='HTTP 422: not a collaborator', access='missing')
        self.assertEqual(code, 1)
        self.assertNotIn('readied', out.replace('not readied', ''))
        self.assertFalse(any(w[:2] == ('pr', 'ready') for w in writes))

    def test_a_verified_head_is_readied(self):
        with mock.patch.object(magehand, 'verified_commits', lambda top: ['a' * 40]):
            code, _, writes = self.run_pr()
        self.assertEqual(code, 0)
        self.assertFalse(any(w[:2] == ('pr', 'comment') for w in writes))


class LlmUsage(unittest.TestCase):
    """`magehand llm usage` (magehand#129): an app's llm blocks' usage from the platform's GET <usage_url>, dev and
    prod apart, with fake keys and a fake OpenBao; the key goes only to the platform's usage host, in a header."""

    URL = f'https://llm.{magehand.LAB}/llm/usage'

    def setUp(self):
        self.vault = {}      # OpenBao path -> (status, connection)
        self.answers = {}    # key -> (status, body)
        self.sent = []       # (url, headers) of each usage call
        self.services = {'ai': {'type': 'llm'}, 'db': {'type': 'postgres'}}
        for name, value in (
                ('app_here', lambda name=None: {'name': 'demo', 'services': self.services}),
                ('scoped_app', lambda command, asked=None, **k: asked or 'demo'),
                ('valid_token', lambda: 'bao-tok'),
                ('AGENT_TOKEN', None), ('install_method', lambda *a: 'uv'),
                ('bao', self.fake_bao), ('no_redirect_open', self.fake_open)):
            patch = mock.patch.object(magehand, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def fake_bao(self, method, path, token=None, body=None, soft=False):
        self.assertEqual((method, token), ('GET', 'bao-tok'))
        status, conn = self.vault.get(path, (404, None))
        return status, ({'data': {'data': conn}} if conn is not None else {})

    def fake_open(self, req, timeout=30):
        headers = {k.lower(): v for k, v in req.header_items()}
        self.sent.append((req.full_url, headers))
        key = headers['authorization'].split(' ', 1)[1]
        status, body = self.answers.get(key, (401, {'error': 'not a current llm block key'}))
        resp = mock.Mock(status=status)
        resp.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
        return resp

    def conn(self, env, key, url=None, block='ai'):
        ns = 'demo-dev' if env == 'dev' else 'demo'
        self.vault[f'apps/data/{ns}/llm-{block}'] = (200, {'api_key': key, 'base_url': 'x', 'models': 'm',
                                                           'usage_url': self.URL if url is None else url})

    @staticmethod
    def answer(env, spent, cost, requests, groups=None):
        total = {f: 0 for f in magehand.LLM_USAGE_FIELDS}
        total.update(requests=requests, cost_usd=cost, input_tokens=10 * requests)
        body = {'app': 'demo', 'env': env, 'block': 'ai', 'llm_cost_usd': spent, 'llm_budget_usd': 5.0,
                'llm_budget_resets_at': '2026-12-01T00:00:00Z', 'since': '2026-11-01T00:00:00Z',
                'until': '2026-11-28T12:00:00Z', 'complete': True, 'total': total}
        if groups:
            body.update(by='prompt', groups=groups)
        return 200, body

    def run_cmd(self, *argv, code=None):
        args = magehand.build_parser().parse_args(['llm', 'usage', *argv])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if code is None:
                args.func(args)
            else:
                with self.assertRaises(SystemExit) as caught:
                    args.func(args)
                self.assertEqual(caught.exception.code, code)
        return out.getvalue(), err.getvalue()

    def both(self):
        self.conn('dev', 'sk-test-dev')
        self.conn('prod', 'sk-test-prod')
        self.answers['sk-test-dev'] = self.answer('dev', 1.5, 1.25, 40)
        self.answers['sk-test-prod'] = self.answer('prod', 0.5, 0.5, 10)

    def test_dev_and_prod_apart_with_a_total(self):
        self.both()
        out, _ = self.run_cmd()
        self.assertIn('dev: $1.50 of $5.00 this budget period (resets 2026-12-01)', out)
        self.assertIn('prod: $0.50 of $5.00', out)
        self.assertIn('both: $2.00 this budget period; for the range: 50 calls', out)
        self.assertTrue(out.rstrip().endswith('next: nothing'))

    def test_json_has_the_apis_fields(self):
        self.both()
        data = json.loads(self.run_cmd('--json')[0])
        dev = data['blocks'][0]['envs'][0]
        self.assertEqual((data['app'], data['blocks'][0]['block'], dev['env']), ('demo', 'ai', 'dev'))
        for field in ('llm_cost_usd', 'llm_budget_usd', 'llm_budget_resets_at', 'total'):
            self.assertIn(field, dev['usage'])
        self.assertEqual(data['blocks'][0]['combined']['llm_cost_usd'], 2.0)
        self.assertEqual(data['blocks'][0]['combined']['requests'], 50)
        self.assertIsNone(data['next'])

    def test_one_environment_unreadable_gives_no_total(self):
        self.both()
        self.answers['sk-test-prod'] = (503, {'error': "usage is unavailable: LiteLLM's database could not be read"})
        out, _ = self.run_cmd(code=1)  # a partial answer is not a success (code review)
        self.assertIn('prod: the platform answered HTTP 503', out)
        self.assertIn('both: unknown (an environment or a figure could not be read)', out)
        self.assertNotIn('$0.00', out, 'never $0 for unknown')
        data = json.loads(self.run_cmd('--json', code=1)[0])
        self.assertIsNone(data['blocks'][0]['combined'])
        self.assertIsNotNone(data['next'])
        self.vault['apps/data/demo/llm-ai'] = (500, None)
        self.assertIn('cannot read its prod key (HTTP 500)', self.run_cmd(code=1)[0])
        self.assertIn('next: `magehand login`', self.run_cmd(code=1)[0])

    def test_not_in_production(self):
        self.conn('dev', 'sk-test-dev')
        self.answers['sk-test-dev'] = self.answer('dev', 1.5, 1.25, 40)
        out, _ = self.run_cmd()
        self.assertIn('prod: not in production', out)
        self.assertIn('both: $1.50', out, 'absent from production is nothing there, not unknown')

    def test_a_missing_figure_makes_the_total_unknown(self):
        """A null the platform gives is unknown: no 'both' figure that counts it as 0 (code review)."""
        self.both()
        self.answers['sk-test-prod'][1]['llm_cost_usd'] = None
        out, _ = self.run_cmd()
        self.assertIn('both: unknown', out)
        self.assertIsNone(json.loads(self.run_cmd('--json')[0])['blocks'][0]['combined'])

    def test_no_dev_key_yet(self):
        """A read-only query says why there is no usage, not `run`'s advice to mock the LLM (code review)."""
        with mock.patch.object(magehand, 'no_llm_key', mock.Mock(side_effect=AssertionError('run advice'))):
            out, _ = self.run_cmd('--env', 'dev')
        self.assertIn('not deployed to dev yet, so no usage to read', out)
        self.assertIn('next: merge the llm block to deploy dev, or if it is deployed, run it again in 2 minutes', out,
                      'not "run it again": that would not help (developer-experience review)')

    def test_bad_dates_are_usage_errors(self):
        """Checked here, exit 2: never a call that can't work followed by "run it again" (developer-experience review)."""
        self.both()
        for argv in (('--since', '2026-13-01'), ('--since', '2026-11-20T09:00:00'), ('--until', 'yesterday'),
                     ('--since', '2026-11-20', '--until', '2026-11-10')):
            with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
                self.run_cmd(*argv)
            self.assertEqual(caught.exception.code, 2, argv)
        self.assertEqual(self.sent, [])
        self.run_cmd('--since', '2026-11-01T09:00:00-05:00', '--until', '2026-11-02')
        # One day, as the platform reads it: an --until date counts its whole day (#152's review).
        self.run_cmd('--since', '2026-11-27', '--until', '2026-11-27')
        self.run_cmd('--since', '2026-11-27T12:00:00Z', '--until', '2026-11-27')
        self.assertIn('until=2026-11-27', self.sent[-1][0], 'sent as given: the platform adds the day itself')

    def test_a_refused_option_says_to_check_the_options(self):
        self.conn('dev', 'sk-test-dev')
        self.answers['sk-test-dev'] = (400, {'error': 'by: one of kind, model, stage, prompt'})
        out, _ = self.run_cmd('--env', 'dev', code=1)
        self.assertIn('next: check the options against `magehand help llm`', out)
        self.answers['sk-test-dev'] = (401, {'error': 'not a current llm block (or builder) key'})
        out, _ = self.run_cmd('--env', 'dev', code=1)
        self.assertIn('next: run it again (a key replaced since it was read)', out, 'a 401 is the key, not the options')

    def test_several_blocks_separately(self):
        self.services['search'] = {'type': 'llm'}
        self.both()
        self.conn('dev', 'sk-test-sdev', block='search')
        self.answers['sk-test-sdev'] = self.answer('dev', 0.25, 0.25, 3)
        data = json.loads(self.run_cmd('--json', '--env', 'dev')[0])
        self.assertEqual([(b['block'], b['envs'][0]['usage']['llm_cost_usd']) for b in data['blocks']],
                         [('ai', 1.5), ('search', 0.25)])
        self.assertIsNone(data['blocks'][0]['combined'], 'one environment asked: no combined total')

    def test_no_usage_url_yet(self):
        self.vault['apps/data/demo-dev/llm-ai'] = (200, {'api_key': 'sk-test-dev', 'base_url': 'x', 'models': 'm'})
        out, _ = self.run_cmd('--env', 'dev', code=1)
        self.assertIn("the platform doesn't provide usage for this key yet", out)
        self.assertIn("next: tell the owner: the platform's key broker isn't handing out usage_url", out,
                      'neither signing in nor waiting would help (code review, #152)')
        self.assertEqual(self.sent, [])

    def test_not_signed_in(self):
        with mock.patch.object(magehand, 'valid_token',
                               lambda: magehand.die('not signed in, or the token expired: run `magehand login`')):
            with self.assertRaises(SystemExit) as caught:
                self.run_cmd()
        self.assertIn('magehand login', str(caught.exception.code))

    def test_no_llm_block(self):
        self.services = {'db': {'type': 'postgres'}}
        with self.assertRaises(SystemExit) as caught:
            self.run_cmd()
        self.assertIn('has no llm block', str(caught.exception.code))

    def test_key_only_in_a_header_to_the_usage_host(self):
        self.both()
        self.run_cmd('--by', 'prompt', '--since', '2026-11-01')
        for url, headers in self.sent:
            self.assertTrue(url.startswith(self.URL + '?'), url)
            self.assertIn('by=prompt', url)
            self.assertIn('since=2026-11-01', url)
            self.assertNotIn('sk-test', url)
            self.assertTrue(headers['authorization'].startswith('Bearer sk-test-'))

    def test_never_sent_elsewhere(self):
        for bad in ('http://llm.lab.davidlarrimore.com/llm/usage', 'https://example.com/llm/usage',
                    'https://llm.lab.davidlarrimore.com.example.com/llm/usage',
                    'https://llm.lab.davidlarrimore.com:8443/llm/usage', 'https://u@llm.lab.davidlarrimore.com/llm/usage',
                    'https://llm.lab.davidlarrimore.com/v1/usage', 'https://llm.lab.davidlarrimore.com/llm/usage?key=x',
                    'not a url', ''):
            self.assertFalse(magehand.llm_usage_url_ok(bad), bad)
        self.assertTrue(magehand.llm_usage_url_ok(self.URL))
        self.conn('dev', 'sk-test-dev', url='https://example.com/llm/usage')
        out, _ = self.run_cmd('--env', 'dev', code=1)
        self.assertIn('not sent', out)
        self.assertEqual(self.sent, [])

    def test_a_redirect_is_not_followed(self):
        self.conn('dev', 'sk-test-dev')
        self.answers['sk-test-dev'] = (302, b'')
        out, _ = self.run_cmd('--env', 'dev', code=1)
        self.assertIn('redirected (HTTP 302); not following it with the key', out)
        self.assertEqual(len(self.sent), 1)

    def test_unusable_answers_are_errors(self):
        self.conn('dev', 'sk-test-dev')
        for answer, words in (((200, b'not json'), 'no usable answer'), ((200, {'app': 'demo'}), 'no usable answer'),
                              ((400, {'error': "unknown parameter 'key'"}), "unknown parameter 'key'")):
            self.answers['sk-test-dev'] = answer
            self.assertIn(words, self.run_cmd('--env', 'dev', code=1)[0])
        with mock.patch.object(magehand, 'no_redirect_open',
                               mock.Mock(side_effect=urllib.error.URLError('timed out'))):
            self.assertIn('unreachable (timed out)', self.run_cmd('--env', 'dev', code=1)[0])

    def test_groups_and_partial(self):
        self.conn('dev', 'sk-test-dev')
        status, body = self.answer('dev', 1.5, 1.25, 40, groups=[
            {'prompt': 'writer-2', **{f: 1 for f in magehand.LLM_USAGE_FIELDS}},
            {'prompt': 'untagged', **{f: 0 for f in magehand.LLM_USAGE_FIELDS}}])
        body.update(complete=False, logs_since='2026-09-26T20:41:15Z', key_created_at='2026-11-05T16:36:01Z')
        self.answers['sk-test-dev'] = (status, body)
        out, _ = self.run_cmd('--env', 'dev', '--by', 'prompt')
        self.assertIn('untagged: 0 calls', out)
        self.assertIn("partial: no figures before 2026-09-26 (LiteLLM's first logged call)", out)
        self.assertIn('counted from 2026-11-05, when this key was made', out,
                      'a key newer than the range says where its count starts (developer-experience review)')
        self.assertIn('writer-2: 1 call, 1 failed; 1 in (1 cached), 1 out (1 reasoning); 1 search, 1 image;', out)

    def test_another_apps_name_is_refused_in_a_checkout(self):
        real = LlmUsage.real_scoped_app
        with mock.patch.object(magehand, 'app_checkout', lambda root=None: 'demo'), \
                mock.patch.object(magehand, 'scoped_app', real):
            with self.assertRaises(SystemExit) as caught:
                self.run_cmd('-a', 'other')
        self.assertIn("acts on demo only, not other", str(caught.exception.code))

    def test_a_lab_agent_sees_its_own_key_only(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        keyfile = pathlib.Path(tmp.name, 'llm')
        keyfile.write_text('sk-test-agent\n')
        self.answers['sk-test-agent'] = self.answer('agent', 0.0, 0.0, 73)
        with mock.patch.object(magehand, 'AGENT_TOKEN', '/run/agent.json'), \
                mock.patch.object(magehand, 'AGENT_LLM_KEY', str(keyfile)), \
                mock.patch.object(magehand, 'bao', mock.Mock(side_effect=AssertionError('no OpenBao for an agent'))):
            out, _ = self.run_cmd()
            self.assertIn("your own model key (not an app's):", out)
            self.assertIn('agent: $0.00 of $5.00', out)
            self.assertEqual(self.sent[-1][0], self.URL)
            with self.assertRaises(SystemExit) as caught:
                self.run_cmd('--env', 'prod')
            self.assertEqual(caught.exception.code, 2)
        with mock.patch.object(magehand, 'AGENT_TOKEN', '/run/agent.json'), \
                mock.patch.object(magehand, 'AGENT_LLM_KEY', None):
            with self.assertRaises(SystemExit) as caught:
                self.run_cmd()
            self.assertIn('MAGEHAND_AGENT_LLM_KEY', str(caught.exception.code))

    def test_refused_in_the_agents_vm_without_an_agent_token(self):
        with mock.patch.object(magehand, 'install_method', lambda *a: 'managed'):
            _, err = self.run_cmd(code=1)
        self.assertIn("can't read the app's LLM usage here", err)


LlmUsage.real_scoped_app = magehand.scoped_app


class DesignSkills(unittest.TestCase):
    """The pinned design skills (homelab#832): Impeccable from its release zip and frontend-design from a pinned
    commit, written only when their sha256 matches, never over a folder magehand didn't write."""

    @staticmethod
    def zipped(extra=()):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            def add(name, data, mode=0o644):
                info = zipfile.ZipInfo(name)
                info.external_attr = mode << 16
                z.writestr(info, data)
            for prefix in ('.claude/skills/impeccable/', '.codex/skills/impeccable/'):
                add(prefix + 'SKILL.md', f'impeccable for {prefix}')
                add(prefix + 'scripts/impeccable', '#!/bin/sh\n', 0o755)
                add(prefix + 'reference/craft-floor.md', 'floor')
            add('.claude/agents/impeccable-documenter.md', 'agent')
            add('.claude/settings.json', '{"hooks": {}}')   # project hooks: never installed
            add('.cursor/skills/impeccable/SKILL.md', 'other tool')
            for name, data in extra:
                add(name, data)
        return buf.getvalue()

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.zip = self.zipped()
        self.fd = {'SKILL.md': '---\nname: frontend-design\n---\n', 'LICENSE.txt': 'Apache License 2.0\n'}
        self.fetches = []
        (self.tmp / 'codex').mkdir()

        def fetch(url, sha):
            self.fetches.append(url)
            data = self.zip if url.endswith('.zip') else self.fd[url.rsplit('/', 1)[1]].encode()
            if hashlib.sha256(data).hexdigest() != sha:
                raise ValueError(f'{url}: checksum mismatch (pinned {sha[:12]}…); nothing written')
            return data
        repo, ref, folder, _ = magehand.FRONTEND_DESIGN
        hashes = {n: hashlib.sha256(t.encode()).hexdigest() for n, t in self.fd.items()}
        # A managed copy (the agents' VM) writes them for Codex too; a laptop's Codex gets them per checkout.
        for name, value in (('claude_dir', lambda: self.tmp / 'claude'), ('codex_dir', lambda: self.tmp / 'codex'),
                            ('install_method', lambda *a: 'managed'), ('fetch_pinned', fetch),
                            ('IMPECCABLE_ZIP', ('https://github.com/x/releases/u.zip', hashlib.sha256(self.zip).hexdigest())),
                            ('FRONTEND_DESIGN', (repo, ref, folder, hashes)),
                            ('github_file', mock.Mock(side_effect=AssertionError('no token needed: raw host')))):
            patch = mock.patch.object(magehand, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_installs_both_skills_and_the_agents(self):
        written, problems = magehand.install_design_skills()
        self.assertEqual(problems, [])
        claude, codex = self.tmp / 'claude', self.tmp / 'codex'
        self.assertEqual((claude / 'skills/impeccable/SKILL.md').read_text(), 'impeccable for .claude/skills/impeccable/')
        self.assertEqual((codex / 'skills/impeccable/SKILL.md').read_text(), 'impeccable for .codex/skills/impeccable/')
        self.assertTrue(os.access(claude / 'skills/impeccable/scripts/impeccable', os.X_OK), 'the launcher runs')
        self.assertFalse(os.access(claude / 'skills/impeccable/reference/craft-floor.md', os.X_OK))
        self.assertEqual((claude / 'agents/impeccable/impeccable-documenter.md').read_text(), 'agent')
        self.assertEqual((codex / 'skills/frontend-design/LICENSE.txt').read_text(), 'Apache License 2.0\n')
        self.assertFalse((claude / 'settings.json').exists(), "Impeccable's project hooks are not installed")
        self.assertFalse((claude / 'skills/impeccable/.cursor').exists())
        self.assertEqual(len(written), 5)
        self.assertEqual(sum(u.endswith('.zip') for u in self.fetches), 1, 'the zip is downloaded once')
        self.assertTrue(all(u.startswith('https://raw.githubusercontent.com/anthropics/claude-plugins-official/')
                            for u in self.fetches if not u.endswith('.zip')))

    def test_a_second_run_writes_nothing(self):
        magehand.install_design_skills()
        self.fetches.clear()
        self.assertEqual(magehand.install_design_skills(), ([], []))
        self.assertEqual(self.fetches, [])

    def test_a_new_pin_replaces_the_old(self):
        magehand.install_design_skills()
        marker = self.tmp / 'claude/skills/impeccable' / magehand.DESIGN_MARKER
        marker.write_text('impeccable 0.0.1 old\n')
        (self.tmp / 'claude/skills/impeccable/stale.md').write_text('from the old version')
        written, problems = magehand.install_design_skills()
        self.assertEqual(problems, [])
        self.assertIn(self.tmp / 'claude/skills/impeccable', written)
        self.assertFalse((self.tmp / 'claude/skills/impeccable/stale.md').exists(), 'the folder is replaced whole')

    def test_a_folder_magehand_did_not_write_is_left_alone(self):
        for base in ('claude', 'codex'):
            own = self.tmp / base / 'skills/impeccable'
            own.mkdir(parents=True)
            (own / 'SKILL.md').write_text('installed by hand')
        _, problems = magehand.install_design_skills()
        self.assertEqual((self.tmp / 'claude/skills/impeccable/SKILL.md').read_text(), 'installed by hand')
        self.assertTrue(any('not written by magehand; left as it is' in p for p in problems), problems)
        self.assertFalse(any(u.endswith('.zip') for u in self.fetches), 'nothing downloaded for a folder it keeps')
        self.assertFalse((self.tmp / 'claude/agents/impeccable').exists(),
                         'no sub-agents beside an Impeccable installed some other way')

    def test_an_interrupted_run_leaves_nothing_behind(self):
        skills = self.tmp / 'claude/skills'
        (skills / '.impeccable.abc123').mkdir(parents=True)
        (skills / '.impeccable.abc123/SKILL.md').write_text('a half-written copy')
        (skills / '.impeccable.old').mkdir()
        magehand.install_design_skills()
        self.assertEqual(sorted(p.name for p in skills.iterdir()), ['frontend-design', 'impeccable'])

    def test_a_failed_swap_puts_the_old_folder_back(self):
        magehand.install_design_skills()
        target = self.tmp / 'claude/skills/impeccable'
        (target / magehand.DESIGN_MARKER).write_text('impeccable 0.0.1 old\n')
        real_rename = pathlib.Path.rename

        def rename(self_, dest):
            if pathlib.Path(dest) == target and self_.name.startswith('.impeccable.') and self_.name != '.impeccable.old':
                raise OSError('disk full')
            return real_rename(self_, dest)
        with mock.patch.object(pathlib.Path, 'rename', rename):
            _, problems = magehand.install_design_skills()
        self.assertTrue(any('disk full' in p for p in problems), problems)
        self.assertEqual((target / magehand.DESIGN_MARKER).read_text(), 'impeccable 0.0.1 old\n', 'the old one is back')

    def test_a_checksum_mismatch_writes_nothing(self):
        with mock.patch.object(magehand, 'IMPECCABLE_ZIP', ('https://github.com/x/releases/u.zip', '0' * 64)):
            written, problems = magehand.install_design_skills()
        self.assertFalse((self.tmp / 'claude/skills/impeccable').exists())
        self.assertTrue(any('checksum mismatch' in p for p in problems), problems)
        shutil.rmtree(self.tmp / 'claude/skills/frontend-design', ignore_errors=True)
        shutil.rmtree(self.tmp / 'codex/skills/frontend-design', ignore_errors=True)
        self.fd['SKILL.md'] = 'tampered'   # fetched fresh: its sha256 no longer matches the pin
        _, problems = magehand.install_design_skills()
        self.assertTrue(any(p.startswith('frontend-design:') and 'checksum mismatch' in p for p in problems), problems)
        self.assertFalse((self.tmp / 'claude/skills/frontend-design').exists())

    def test_a_path_leaving_the_folder_is_refused(self):
        self.zip = self.zipped(extra=[('.claude/skills/impeccable/../../../evil', 'x')])
        with mock.patch.object(magehand, 'IMPECCABLE_ZIP', ('https://github.com/x/releases/u.zip',
                                                           hashlib.sha256(self.zip).hexdigest())):
            _, problems = magehand.install_design_skills()
        self.assertTrue(any('unsafe path' in p for p in problems), problems)
        self.assertFalse((self.tmp / 'evil').exists())
        self.assertFalse((self.tmp / 'claude/skills/impeccable').exists())

    def test_a_laptop_writes_none_machine_wide(self):
        # homelab#1422: each app checkout gets its own (`agents sync`), never ~/.claude or ~/.codex.
        with mock.patch.object(magehand, 'install_method', lambda *a: 'uv'):
            self.assertEqual(magehand.install_design_skills(), ([], []))
        self.assertFalse((self.tmp / 'claude/skills').exists())
        self.assertFalse((self.tmp / 'codex/skills').exists())

    def test_codex_only_when_installed(self):
        shutil.rmtree(self.tmp / 'codex')
        magehand.install_design_skills()
        self.assertFalse((self.tmp / 'codex').exists())
        self.assertTrue((self.tmp / 'claude/skills/frontend-design/SKILL.md').is_file())

    def test_the_real_pins_are_full_sha256(self):
        url, sha = DesignSkills.real_zip
        self.assertTrue(url.startswith('https://github.com/pbakaus/impeccable/releases/download/skill-v'))
        self.assertRegex(sha, r'^[0-9a-f]{64}$')
        repo, ref, _, hashes = DesignSkills.real_fd
        self.assertEqual(repo, 'anthropics/claude-plugins-official')
        self.assertRegex(ref, r'^[0-9a-f]{40}$')
        self.assertEqual(set(hashes), {'SKILL.md', 'LICENSE.txt'}, 'the licence travels with the skill')


DesignSkills.real_zip, DesignSkills.real_fd = magehand.IMPECCABLE_ZIP, magehand.FRONTEND_DESIGN


class FetchPinned(unittest.TestCase):
    """The real fetch_pinned (#153's review): bytes only when their sha256 is the pin, and no more than the cap."""

    def fetch(self, body, sha, cap=None):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.side_effect = lambda n=-1: body if n < 0 else body[:n]
        patches = [mock.patch.object(magehand.urllib.request, 'urlopen', mock.Mock(return_value=resp))]
        if cap:
            patches.append(mock.patch.object(magehand, 'DESIGN_ZIP_MAX', cap))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            return magehand.fetch_pinned('https://github.com/x/releases/u.zip', sha)

    def test_matching(self):
        self.assertEqual(self.fetch(b'skill', hashlib.sha256(b'skill').hexdigest()), b'skill')

    def test_mismatch(self):
        with self.assertRaises(ValueError) as caught:
            self.fetch(b'tampered', hashlib.sha256(b'skill').hexdigest())
        self.assertIn('checksum mismatch', str(caught.exception))

    def test_oversized(self):
        with self.assertRaises(ValueError) as caught:
            self.fetch(b'x' * 11, hashlib.sha256(b'x' * 11).hexdigest(), cap=10)
        self.assertIn('larger than', str(caught.exception))


class PrLineCaps(unittest.TestCase):
    """An app's own Markdown that caps a PR's lines is a warning (homelab#754: a PR is sized by what it delivers;
    elvis#40 followed a stale cap in its own charter)."""

    def repo(self, files):
        root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        subprocess.run(['git', 'init', '-q', str(root)], check=True)
        for rel, text in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text)
        subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True)
        return root

    def check(self, root):
        with mock.patch.object(magehand, 'is_app_checkout', lambda r: True):
            return magehand.check_pr_line_caps(root)

    def test_the_stale_copies_are_found(self):
        root = self.repo({
            'docs/DESIGN-CHARTER.md': 'Each phase gets its own branch, issue and\nPR, kept under about 500 changed lines.\n',
            '.claude/skills/spec-issue/SKILL.md': 'One PR is roughly one screen, under ~400 changed lines and at most 10\n',
            'AGENTS.md': 'Keep a PR under ~500 changed lines.\n'})
        found = self.check(root)
        self.assertEqual(sorted(f['where'] for f in found),
                         ['.claude/skills/spec-issue/SKILL.md:1', 'AGENTS.md:1', 'docs/DESIGN-CHARTER.md:2'])
        self.assertTrue(all(f['level'] == 'warning' for f in found), 'a warning: the wording is heuristic')
        self.assertIn('development-model', found[0]['see'])

    def test_what_is_not_a_pr_cap(self):
        root = self.repo({
            'docs/skills.md': 'Keep SKILL.md under 500 lines; add a layer past that.\n',
            'ARCHITECTURE.md': '`server.js` (about 115 lines) exports `app`.\n',
            'docs/rules.md': 'One PR is one screen and at most 10 Behaviour items, never by a line count.\n',
            '.magehand/workflow.md': 'Keep a PR under ~500 changed lines.\n',   # magehand's own copy: refreshed, not the app's
            'notes.txt': 'PR under 500 lines\n'})                                # not Markdown
        self.assertEqual(self.check(root), [])

    def test_outside_an_app_checkout_nothing(self):
        root = self.repo({'AGENTS.md': 'Keep a PR under ~500 changed lines.\n'})
        with mock.patch.object(magehand, 'is_app_checkout', lambda r: False):
            self.assertEqual(magehand.check_pr_line_caps(root), [])


class UiCheckNarrowed(unittest.TestCase):
    """A selector moved from a page's `visible:` to one size only is a warning (homelab's designer-service#92: the
    builder moved `.button.print` to `visible_desktop:` to hide a phone regression)."""

    BASE = ('pages:\n  - name: asset\n    path: /a\n    visible: [.main, .button.print]\n'
            '    visible_desktop: [.sidebar]\n  - name: home\n    path: /\n    visible: [.main]\n')

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.git('init', '-q', '-b', 'main')
        for k, v in (('user.name', 'T'), ('user.email', 't@example.com'), ('commit.gpgsign', 'false')):
            self.git('config', k, v)
        (self.root / 'ui-check.yaml').write_text(self.BASE)
        self.git('add', '-A')
        self.git('commit', '-qm', 'base')
        self.git('switch', '-qc', 'work')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], check=True, capture_output=True, text=True).stdout

    def check(self, text, base='main'):
        (self.root / 'ui-check.yaml').write_text(text)
        with mock.patch.object(magehand, 'is_app_checkout', lambda r: True), \
                mock.patch.object(magehand, 'default_base', lambda r: base):
            return magehand.check_ui_check_narrowed(self.root)

    def test_a_selector_moved_to_one_size_is_a_warning(self):
        moved = self.BASE.replace('visible: [.main, .button.print]', 'visible: [.main]').replace(
            'visible_desktop: [.sidebar]', 'visible_desktop: [.sidebar, .button.print]')
        found = self.check(moved)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['level'], 'warning')
        self.assertIn('page asset: `.button.print` moved from `visible:` to `visible_desktop:`', found[0]['text'])
        self.assertIn('on a phone', found[0]['text'])
        mobile = moved.replace('visible_desktop: [.sidebar, .button.print]', 'visible_desktop: [.sidebar]\n'
                               '    visible_mobile: [.button.print]')
        self.assertIn('on a desktop', self.check(mobile)[0]['text'])
        self.git('commit', '-qam', 'moved')  # committed on the branch: still the branch's change
        self.assertEqual(len(self.check(moved)), 1)

    def test_a_selector_also_listed_at_one_size_and_dropped_from_visible_is_a_warning(self):
        # #188's review: the base listed it in `visible:` and `visible_desktop:`; dropping it from `visible:` still
        # stops the phone check.
        both = self.BASE.replace('[.sidebar]', '[.sidebar, .button.print]')
        (self.root / 'ui-check.yaml').write_text(both)
        self.git('commit', '-qam', 'both')
        self.git('switch', '-q', 'main')
        self.git('merge', '-q', '--ff-only', 'work')
        self.git('switch', '-q', 'work')
        found = self.check(both.replace('visible: [.main, .button.print]', 'visible: [.main]'))
        self.assertEqual(len(found), 1)
        self.assertIn('on a phone', found[0]['text'])

    def test_other_changes_are_nothing(self):
        for name, text in (('unchanged', self.BASE),
                           ('removed, not moved', self.BASE.replace('[.main, .button.print]', '[.main]')),
                           ('added', self.BASE.replace('[.main]\n', '[.main, .new]\n')),
                           ('a page removed', self.BASE.split('  - name: home')[0]),
                           ('already at one size before', self.BASE.replace('[.sidebar]', '[.sidebar, .button.print]')),
                           ('moved to both sizes', self.BASE.replace('[.main, .button.print]', '[.main]').replace(
                               '[.sidebar]', '[.sidebar, .button.print]\n    visible_mobile: [.button.print]')),
                           ('unreadable', 'pages: [')):
            with self.subTest(name):
                self.assertEqual(self.check(text), [])
        self.assertEqual(self.check(self.BASE.replace('[.main, .button.print]', '[.main]'), base='nowhere'), [])
        with mock.patch.object(magehand, 'is_app_checkout', lambda r: False):
            self.assertEqual(magehand.check_ui_check_narrowed(self.root), [])


class UiCheckNote(unittest.TestCase):
    """#173: `check` says when a branch changes the UI and the browser check hasn't passed on it here."""

    git = UiCheckNarrowed.git

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        cache = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, cache, True)
        self.git('init', '-q', '-b', 'main')
        for k, v in (('user.name', 'T'), ('user.email', 't@example.com'), ('commit.gpgsign', 'false')):
            self.git('config', k, v)
        self.write('ui-check.yaml', 'pages: []\n')
        self.write('web/app.js', 'one\n')
        self.write('app/main.py', 'x = 1\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'base')
        self.git('switch', '-qc', 'work')
        self.runtimes = [{'cli': 'docker', 'product': 'Docker Desktop', 'running': True, 'hint': ''}]
        for target, value in (('CACHE', pathlib.Path(cache)), ('default_base', lambda r: 'main'),
                              ('detect_runtimes', lambda: self.runtimes), ('configured_runtime', lambda: None),
                              ('install_method', lambda: 'uv')):
            patch = mock.patch.object(magehand, target, value)
            patch.start()
            self.addCleanup(patch.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('CI', None)

    def write(self, rel, text):
        (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.root / rel).write_text(text)

    def note(self):
        return magehand.ui_check_note(self.root, 'demo')[0]

    def test_a_ui_change_committed_or_not_is_said(self):
        self.assertIsNone(self.note())
        self.write('app/main.py', 'x = 2\n')
        self.write('web/app.test.js', 'test\n')
        self.write('docs/mockup.html', '<p>\n')
        self.assertIsNone(self.note())  # no UI file changed
        self.assertTrue(magehand.ui_file('web/src/design/tokens.css'))
        self.write('web/new.html', '<p>\n')  # untracked
        self.assertIn('Run it now: `magehand check --ui -a demo`', self.note())
        self.git('add', '-A')
        self.git('commit', '-qm', 'page')
        self.assertIn('after `magehand pr ready`', self.note())

    def test_it_stops_once_the_check_passed_on_these_files(self):
        self.write('ui-check.yaml', 'pages: [{name: a}]\n')
        magehand.ui_passed_file('demo').parent.mkdir(parents=True)
        magehand.record_ui_pass('demo', magehand.ui_state(self.root))
        for n in range(19):  # other worktrees of the app passing theirs
            magehand.record_ui_pass('demo', f'other-{n}')
        self.assertIsNone(self.note())
        self.git('add', '-A')
        self.git('commit', '-qm', 'same files, committed')
        self.assertIsNone(self.note())
        self.write('web/app.js', 'two\n')
        self.assertIsNotNone(self.note())

    def test_the_app_is_named_not_the_repo(self):
        # magehand#227's review: `check REPO` is accepted, but `check --ui -a REPO` is refused.
        self.write('web/app.js', 'two\n')
        with mock.patch.object(magehand, 'checkout_app', lambda root: 'demo'):
            self.assertIn('`magehand check --ui -a demo`', magehand.ui_check_note(self.root, 'demo-service')[0])
            magehand.ui_passed_file('demo').parent.mkdir(parents=True)
            magehand.record_ui_pass('demo', magehand.ui_state(self.root))
            self.assertEqual(magehand.ui_check_note(self.root, 'demo-service'), (None, None))

    def test_it_says_how_to_run_it_on_this_machine(self):
        self.write('web/app.js', 'two\n')
        self.runtimes[0].update(running=False, hint='start Docker Desktop')
        self.assertIn('Run it now: start Docker Desktop, then `magehand check --ui -a demo`', self.note())
        self.runtimes.clear()
        self.assertIn('once there is a container runtime', self.note())
        with mock.patch.object(magehand, 'install_method', lambda: 'managed'):
            self.assertIn('open the changed pages in your own browser', self.note())

    def test_nothing_in_ci_without_a_web_ui_or_outside_an_app(self):
        self.write('web/app.js', 'two\n')
        with mock.patch.dict(os.environ, {'CI': 'true'}):
            self.assertIsNone(self.note())
        with mock.patch.object(magehand, 'default_base', lambda r: 'nowhere'):
            self.assertIsNone(self.note())
        with mock.patch.object(magehand, 'is_app_checkout', lambda r: False):
            self.assertIsNone(self.note())
        self.write('ui-check.yaml', 'web_ui: false\n')
        self.assertIsNone(self.note())

    def test_check_prints_it_and_puts_it_in_json(self):
        self.write('web/app.js', 'two\n')
        for flag in (False, True):
            out = io.StringIO()
            a = argparse.Namespace(manifests_only=False, json=flag, code='../demo')
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
                magehand.report_check(a, 'demo', self.root, None, [], [], 'lab')
            self.assertEqual(stop.exception.code, 0)
            said = json.loads(out.getvalue())['browser_check'] if flag else out.getvalue()
            self.assertIn('this branch changes the UI', said)
            self.assertIn('`magehand check --ui -a demo --code ../demo` (this branch changes the UI), then push', out.getvalue())


class SigninExpiry(unittest.TestCase):
    """#147: browser code that calls fetch() and never handles an ended sign-in."""

    def check(self, **files):
        with tempfile.TemporaryDirectory() as tmp:
            for rel, text in files['files'].items():
                path = pathlib.Path(tmp) / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            return magehand.check_signin_expiry(pathlib.Path(tmp))

    def test_a_fetch_without_it_is_one_warning(self):
        for rel in ('web/app.js', 'frontend/src/api/client.ts', 'client/src/App.jsx'):
            found = self.check(files={rel: '// fetch( in a comment\nconst r = await fetch("/api");\n',
                                      'web/z.js': 'window.fetch("/b");\n'})
            self.assertEqual([(f['level'], f['where'], f['see']) for f in found],
                             [('warning', f'{rel}:2', magehand.USER_SEE)])
            self.assertIn('"Sign-in expiry"', found[0]['text'])

    def test_handled_anywhere_in_the_browser_code_is_fine(self):
        self.assertEqual(self.check(files={'web/a.ts': 'fetch("/a", init)\n',
                                           'web/http.ts': 'if (r.type === "opaqueredirect") reload()\n'}), [])
        found = self.check(files={'web/a.ts': 'fetch("/a")\n', 'docs.js': '"opaqueredirect"\n'})
        self.assertEqual(len(found), 1)  # mentioned outside the browser code

    def test_other_code_is_nothing(self):
        for rel, text in (('server.js', 'fetch("https://example.com")\n'),
                          ('web/server.js', 'fetch("https://example.com")\n'),
                          ('web/server/a.js', 'fetch("https://example.com")\n'),
                          ('web/index.js', 'import http from "node:http";\nfetch(url)\n'),
                          ('site/static/live.js', 'fetch("/data/live.json")\n'),
                          ('web/a.test.ts', 'fetch("/a")\n'), ('web/a.py', 'fetch("/a")\n'),
                          ('web/a.ts', 'refetch(); prefetch("/a"); api.fetch("/a")\n')):
            with self.subTest(rel):
                self.assertEqual(self.check(files={rel: text}), [])

    def test_only_a_lab_app_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / 'web').mkdir()
            (pathlib.Path(tmp) / 'web/a.js').write_text('fetch("/a")\n')
            for host, expected in (('lab', 1), ('railway', 0)):
                found = magehand.check_code(pathlib.Path(tmp), None, {}, host=host)
                self.assertEqual(sum('opaqueredirect' in f['text'] for f in found), expected, host)


class AdmittedGroups(unittest.TestCase):
    """#146: dev admits the lab's agents beside the owner; production keeps the owner's group only."""

    def check(self, overlay, value, kind='env'):
        config = {'kind': 'ConfigMap', 'metadata': {'name': 'site'}, 'data': {'allowed_group': value}}
        box = {'name': 'app', 'env': [{'name': 'ALLOWED_GROUP', 'value': value}, {'name': 'X', 'valueFrom': {}}]}
        pods = [{'kind': 'Deployment', 'metadata': {'name': n}, 'spec': {'template': {'spec': {'containers': [box]}}}}
                for n in ('demo', 'demo-worker')]
        return magehand.check_admitted_groups(f'deploy/{overlay}', [config] if kind == 'config' else pods)

    def test_each_case(self):
        for overlay, value, why in (('dev', 'homelab-admins', "dev admits the lab's agents too"),
                                    ('dev', 'homelab-users|homelab-admins', 'add homelab-agents to it'),
                                    ('dev', 'homelab-agents', 'locks the owner out'),
                                    ('fetch/dev', 'homelab-admins', "dev admits the lab's agents too"),
                                    ('prod', 'homelab-admins|homelab-agents', 'in production'),
                                    ('prod', 'homelab-agents', 'in production')):
            for kind, where in (('env', 'Deployment demo'), ('config', 'ConfigMap site')):
                with self.subTest((overlay, value, kind)):
                    found = self.check(overlay, value, kind)
                    self.assertEqual([(f['level'], f['where']) for f in found],
                                     [('warning', f'deploy/{overlay}: {where}')])  # once, not per workload
                    self.assertIn(why, found[0]['text'])

    def test_a_long_text_and_a_mapping_are_nothing(self):
        # magehand#227's review: indented line breaks took seconds, and a forgotten `|` was a TypeError.
        for value in ('word\n    ' * 400 + '(', {'group': 'homelab-admins'}):
            started = time.monotonic()
            self.assertEqual(self.check('dev', value, 'config') + self.check('dev', value), [])
            self.assertLess(time.monotonic() - started, 2)

    def test_a_scheduled_job_is_nothing(self):
        box = {'name': 'check', 'env': [{'name': 'APPROVER_GROUPS', 'value': 'homelab-admins'}]}
        job = {'kind': 'CronJob', 'metadata': {'name': 'check'},
               'spec': {'jobTemplate': {'spec': {'template': {'spec': {'containers': [box]}}}}}}
        self.assertEqual(magehand.check_admitted_groups('deploy/dev', [job]), [])

    def test_what_follows_the_rule_or_is_no_group_list_is_nothing(self):
        for overlay, value in (('dev', 'homelab-admins|homelab-agents'), ('dev', 'homelab-agents, homelab-admins'),
                               ('prod', 'homelab-admins'), ('dev', 'https://example.com/homelab-admins'),
                               ('dev', '{"group": "homelab-admins"}'), ('dev', 'homelab-admins-view'), ('dev', '')):
            for kind in ('env', 'config'):
                with self.subTest((overlay, value, kind)):
                    self.assertEqual(self.check(overlay, value, kind), [])


class AgentsSync(unittest.TestCase):
    """`agents sync` (homelab#1422 step 4): each coding agent's setup in a checkout follows its kind, in that repo only;
    nothing committed is ever written."""
    DESIGNER_SETTINGS = {
        'extraKnownMarketplaces': {'homelab': {'source': {'source': 'github', 'repo': magehand.APPS_REPO,
                                                          'sparsePaths': ['.claude-plugin', 'plugins']},
                                               'autoUpdate': True}},
        'enabledPlugins': {'homelab-designer@homelab': True, 'homelab-dev@homelab': False}}

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.versions = {'homelab-dev': '1.0.5', 'homelab-designer': '1.0.0'}
        self.skills = {'homelab-dev': {'homelab-app': 'app routine', 'dev-backend': 'backend'},
                       'homelab-designer': {'designer-assets': 'assets steps'}}
        self.github = []
        self.claude = []
        self.listed = []

        def github_file(repo, path, **_):
            self.github.append(path)
            if path == magehand.WORKFLOW_PAGE:
                return '# workflow\n'
            plugin = path.split('/')[1]
            if path.endswith('plugin.json'):
                return json.dumps({'name': plugin, 'version': self.versions[plugin]})
            name = path.split('/')[3]
            return f'---\nname: {name}\n---\n{self.skills[plugin][name]}\n'

        def github_dir(repo, path, **_):
            parts = path.split('/')
            return sorted(self.skills[parts[1]]) if len(parts) == 3 else ['SKILL.md']

        def run_claude(*args, cwd=None, timeout=300):
            self.claude.append((args, cwd))
            if args == ('list',):   # the user-scope installs, as an upgraded machine has them: off
                return 0, [{'id': pid, 'scope': 'user', 'enabled': False} for pid in self.listed]
            if args[0] == 'update':
                return 0, {'outcome': 'ok', 'updateOutcome': 'up_to_date', 'newVersion': '1.0.0'}
            return 0, {'outcome': 'ok'}

        # Claude Code's user settings: the user-scope installs turned off, as an upgraded machine has them
        config = self.tmp / 'claude-config'
        config.mkdir()
        (config / 'settings.json').write_text(json.dumps({'enabledPlugins': {
            'homelab-dev@homelab': False, 'homelab-designer@homelab': False}}))
        self.config = config
        patch = mock.patch.object(magehand, 'claude_dir', lambda: config)
        patch.start()
        self.addCleanup(patch.stop)
        design = {magehand.AGENTS_SKILLS: {'impeccable': ({'SKILL.md': (b'impeccable $', 0o644)}, 'impeccable 4.12.0 x'),
                                           'frontend-design': ({'SKILL.md': (b'frontend', 0o644)}, 'frontend-design y')},
                  magehand.CLAUDE_SKILLS: {'impeccable': ({'SKILL.md': (b'impeccable /', 0o644)}, 'impeccable 4.12.0 x'),
                                           'frontend-design': ({'SKILL.md': (b'frontend', 0o644)}, 'frontend-design y')},
                  magehand.CLAUDE_AGENTS: {'impeccable': ({'critique.md': (b'agent', 0o644)}, 'impeccable 4.12.0 x')}}
        self.design = design
        for name, value in (('CACHE', self.tmp / 'cache'), ('github_file', github_file), ('github_dir', github_dir),
                            ('run_claude', run_claude),
                            ('design_skill_files', lambda place=magehand.AGENTS_SKILLS: (dict(design[place]), []))):
            patch = mock.patch.object(magehand, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(magehand.shutil, 'which', lambda name: f'/bin/{name}' if name == 'claude' else shutil.which(name))
        patch.start()
        self.addCleanup(patch.stop)

    def repo(self, name, files):
        top = self.tmp / name
        top.mkdir()
        subprocess.run(['git', 'init', '-q', str(top)], check=True)
        for rel, text in files.items():
            (top / rel).parent.mkdir(parents=True, exist_ok=True)
            (top / rel).write_text(text if isinstance(text, str) else json.dumps(text))
        subprocess.run(['git', '-C', str(top), 'add', '-A'], check=True)
        subprocess.run(['git', '-C', str(top), '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'x'],
                       check=True)
        return top

    def designer(self, settings=None):
        return self.repo('designer', {'magehand.yaml': 'kind: designer\n', 'designer.yaml': 'assets: assets\n',
                                      '.claude/settings.json': self.DESIGNER_SETTINGS if settings is None else settings})

    def app(self, files=None, settings=True):
        own = {'.claude/settings.json': magehand.APP_SETTINGS_TEXT} if settings else {}
        return self.repo('app', {'deploy/app.yaml': 'blocks: {}\n', **own, **(files or {})})

    @staticmethod
    def status(top):
        return subprocess.run(['git', '-C', str(top), 'status', '--porcelain'], capture_output=True, text=True,
                              check=True).stdout

    def test_a_designer_project_gets_its_skills_and_nothing_to_commit(self):
        top = self.designer()
        result = magehand.sync_agents(top)
        self.assertEqual(result['problems'], [])
        self.assertEqual(result['skills']['written'], ['designer-assets'])
        skill = top / '.agents/skills/designer-assets'
        self.assertIn('assets steps', (skill / 'SKILL.md').read_text())
        self.assertEqual((skill / magehand.DESIGN_MARKER).read_text().strip(), 'homelab-designer 1.0.0')
        self.assertEqual(self.status(top), '')   # info/exclude keeps it out of Git
        self.assertIsNone(result['workflow'])    # the app's workflow page isn't a Designer project's
        self.assertFalse((top / '.magehand').exists())
        home = str(magehand.HOME)   # one user-scope install, off: every clone that turns it on loads it
        self.assertIn((('install', 'homelab-designer@homelab', '--scope', 'user'), home), self.claude)
        self.assertIn((('disable', 'homelab-designer@homelab', '--scope', 'user'), home), self.claude)

    def test_an_app_gets_the_dev_and_design_skills_and_its_workflow(self):
        top = self.app()
        result = magehand.sync_agents(top)
        self.assertEqual(result['problems'], [])
        self.assertEqual(sorted(result['skills']['written']),
                         ['dev-backend', 'frontend-design', 'homelab-app', 'impeccable'])
        self.assertEqual(result['workflow'], 'written')
        # Claude Code: homelab-dev from the plugin, the design skills (its own flavour) and Impeccable's agents as files
        self.assertEqual({place: sorted(done['written']) for place, done in result['claude_files'].items()},
                         {'.claude/skills': ['frontend-design', 'impeccable'], '.claude/agents': ['impeccable']})
        self.assertEqual((top / '.claude/skills/impeccable/SKILL.md').read_bytes(), b'impeccable /')
        self.assertEqual((top / '.agents/skills/impeccable/SKILL.md').read_bytes(), b'impeccable $')
        self.assertTrue((top / '.claude/agents/impeccable/critique.md').is_file())
        self.assertNotIn('homelab-app', [p.name for p in (top / '.claude/skills').iterdir()])
        self.assertIn((('install', 'homelab-dev@homelab', '--scope', 'user'), str(magehand.HOME)), self.claude)
        self.assertEqual(self.status(top), '')   # the committed settings untouched, every copy out of Git

    def test_an_app_whose_settings_dont_enable_homelab_dev_is_told_to_add_them(self):
        result = magehand.sync_agents(self.app(settings=False))
        self.assertTrue(any("doesn't enable homelab-dev@homelab" in p and 'homelab-app-template' in p
                            for p in result['problems']), result['problems'])
        self.assertEqual(self.claude, [])

    def test_a_skill_the_repo_pins_itself_is_left_to_it(self):
        top = self.app({'skills-lock.json': {'version': 2, 'skills': {'impeccable': {'source': 'pbakaus/impeccable'}}}})
        result = magehand.sync_agents(top)
        self.assertFalse((top / '.agents/skills/impeccable').exists())
        self.assertFalse((top / '.claude/skills/impeccable').exists())
        self.assertFalse((top / '.claude/agents/impeccable').exists())
        self.assertTrue((top / '.claude/skills/frontend-design').is_dir())
        self.assertEqual(result['problems'], [])
        self.assertTrue(any('skills-lock.json pins impeccable' in n for n in result['notes']))

    def test_the_repos_own_claude_skills_stay(self):
        top = self.app({'.claude/skills/run-session/SKILL.md': 'ours'})
        magehand.sync_agents(top)
        self.assertEqual((top / '.claude/skills/run-session/SKILL.md').read_text(), 'ours')
        self.assertNotIn('run-session', (top / '.git/info/exclude').read_text())
        self.assertEqual(self.status(top), '')

    def test_a_second_run_changes_nothing_and_check_passes(self):
        top = self.designer()
        magehand.sync_agents(top)
        result = magehand.sync_agents(top, write=False)
        self.assertEqual(result['skills']['current'], ['designer-assets'])
        self.assertEqual(result['skills']['stale'], [])

    def test_a_new_plugin_version_is_stale_for_check_then_written(self):
        top = self.designer()
        magehand.sync_agents(top)
        self.versions['homelab-designer'] = '1.0.1'
        self.skills['homelab-designer']['designer-assets'] = 'new steps'
        self.assertEqual(magehand.sync_agents(top, write=False)['skills']['stale'], ['designer-assets'])
        self.assertIn('new steps', (magehand.CACHE / 'agents/homelab-designer/designer-assets/SKILL.md').read_text())
        self.assertNotIn('new steps', (top / '.agents/skills/designer-assets/SKILL.md').read_text())  # check wrote nothing
        magehand.sync_agents(top)
        self.assertIn('new steps', (top / '.agents/skills/designer-assets/SKILL.md').read_text())

    def test_a_skill_the_plugin_drops_is_removed_and_unlisted(self):
        top = self.app()
        magehand.sync_agents(top)
        del self.skills['homelab-dev']['dev-backend']
        self.versions['homelab-dev'] = '1.0.6'
        result = magehand.sync_agents(top)
        self.assertEqual(result['skills']['removed'], ['dev-backend'])
        self.assertFalse((top / '.agents/skills/dev-backend').exists())
        exclude = (top / '.git/info/exclude').read_text()
        self.assertNotIn('dev-backend', exclude)
        self.assertEqual(exclude.count(magehand.AGENTS_EXCLUDE[0]), 1)   # one block, rewritten

    def test_a_folder_magehand_did_not_write_stays_and_is_reported(self):
        top = self.designer()
        own = top / '.agents/skills/designer-assets'
        own.mkdir(parents=True)
        (own / 'SKILL.md').write_text('the repo\'s own')
        result = magehand.sync_agents(top)
        self.assertEqual((own / 'SKILL.md').read_text(), 'the repo\'s own')
        self.assertEqual(result['skills']['foreign'], ['designer-assets'])
        self.assertEqual(result['problems'], [])   # the repo's own (or `npx skills`'): a note, the run still passes
        self.assertTrue(any('not written by magehand' in n for n in result['notes']))
        self.assertNotIn('designer-assets', (top / '.git/info/exclude').read_text())

    def test_a_repos_own_committed_skill_stays_tracked(self):
        top = self.app({'.agents/skills/ours/SKILL.md': 'ours'})
        magehand.sync_agents(top)
        self.assertTrue((top / '.agents/skills/ours/SKILL.md').is_file())
        self.assertNotIn('/ours/', (top / '.git/info/exclude').read_text())
        self.assertEqual(self.status(top), '')

    def test_github_unreachable_keeps_what_is_there(self):
        top = self.designer()
        magehand.sync_agents(top)

        def unreachable(*_a, **_k):
            raise SystemExit('magehand: cannot read it')
        with mock.patch.object(magehand, 'github_file', unreachable):
            result = magehand.sync_agents(top)   # from the cache
        self.assertEqual(result['problems'], [])
        self.assertEqual(result['skills']['current'], ['designer-assets'])
        shutil.rmtree(magehand.CACHE)
        with mock.patch.object(magehand, 'github_file', unreachable):
            result = magehand.sync_agents(top)   # no cache either: say so, remove nothing
        self.assertTrue(any('cannot read' in p for p in result['problems']))
        self.assertTrue((top / '.agents/skills/designer-assets/SKILL.md').is_file())

    def test_quiet_asks_github_at_most_every_six_hours(self):
        top = self.designer()
        magehand.sync_agents(top, quiet=True)
        asked, calls = len(self.github), len(self.claude)
        magehand.sync_agents(top, quiet=True)
        self.assertEqual((len(self.github), len(self.claude)), (asked, calls))
        magehand.sync_agents(top)   # by hand: always
        self.assertGreater(len(self.github), asked)

    def test_a_designer_project_whose_settings_dont_enable_its_plugin(self):
        result = magehand.sync_agents(self.designer({}))
        self.assertTrue(any("doesn't enable homelab-designer@homelab" in p for p in result['problems']))
        self.assertEqual(self.claude, [])

    def test_a_designer_project_that_leaves_homelab_dev_on(self):
        settings = json.loads(json.dumps(self.DESIGNER_SETTINGS))
        del settings['enabledPlugins']['homelab-dev@homelab']
        result = magehand.sync_agents(self.designer(settings))
        self.assertTrue(any("doesn't turn homelab-dev@homelab off" in p for p in result['problems']))

    def test_a_marketplace_declared_unlike_magehand(self):
        settings = json.loads(json.dumps(self.DESIGNER_SETTINGS))
        settings['extraKnownMarketplaces']['homelab']['source']['repo'] = 'someone/else'
        result = magehand.sync_agents(self.designer(settings))
        self.assertTrue(any('declares the homelab marketplace unlike magehand' in p for p in result['problems']))

    def test_claude_code_updates_a_plugin_it_has(self):
        self.listed = ['homelab-designer@homelab']
        top = self.designer()
        result = magehand.sync_agents(top)
        self.assertEqual(self.claude,
                         [(('marketplace', 'update', 'homelab'), top), (('list',), str(magehand.HOME)),
                          (('update', 'homelab-designer@homelab'), str(magehand.HOME))])   # already off: no disable
        self.assertEqual(result['claude'], 'homelab-designer@homelab up to date')

    def test_a_project_install_for_another_folder_is_not_one_here(self):
        # Claude Code keys a project-scope install by path: `list` shows it, but a second clone has no plugin.
        top = self.designer()
        listed = [{'id': 'homelab-designer@homelab', 'scope': 'project', 'enabled': False, 'projectPath': '/elsewhere'}]

        def run_claude(*args, cwd=None, timeout=300):
            self.claude.append((args, cwd))
            return 0, (listed if args == ('list',) else {'outcome': 'ok'})
        with mock.patch.object(magehand, 'run_claude', run_claude):
            result = magehand.sync_agents(top)
        self.assertIn(('install', 'homelab-designer@homelab', '--scope', 'user'), [c[0] for c in self.claude])
        self.assertEqual(result['claude'], 'installed homelab-designer@homelab')

    def test_a_user_install_left_on_is_turned_off_and_already_off_is_fine(self):
        self.listed = []
        top = self.designer()
        (self.config / 'settings.json').write_text('{}')   # installed by an older setup, never turned off
        answers = {'list': (0, [{'id': 'homelab-designer@homelab', 'scope': 'user', 'enabled': True}]),
                   'disable': (1, {'outcome': 'error', 'reason': 'already_in_goal_state'})}

        def run_claude(*args, cwd=None, timeout=300):
            self.claude.append((args, cwd))
            return answers.get(args[0], (0, {'outcome': 'ok'}))
        with mock.patch.object(magehand, 'run_claude', run_claude):
            result = magehand.sync_agents(top)
        self.assertIn(('disable', 'homelab-designer@homelab', '--scope', 'user'), [c[0] for c in self.claude])
        self.assertEqual(result['problems'], [])

    def test_an_app_whose_settings_enable_homelab_dev(self):
        top = self.app()
        self.listed = ['homelab-dev@homelab']
        result = magehand.sync_agents(top)
        self.assertEqual(result['problems'], [])
        self.assertIn((('update', 'homelab-dev@homelab'), str(magehand.HOME)), self.claude)

    def test_check_writes_nothing(self):
        top = self.designer()
        result = magehand.sync_agents(top, write=False)
        self.assertEqual(result['skills']['stale'], ['designer-assets'])
        self.assertFalse((top / '.agents').exists())
        self.assertEqual(self.claude, [])

    def test_outside_an_app_or_designer_project_nothing_happens(self):
        top = self.repo('other', {'README.md': 'x'})
        result = magehand.sync_agents(top)
        self.assertEqual(result, {'kind': None, 'skills': {}, 'claude_files': {}, 'workflow': None, 'claude': None,
                                  'problems': [], 'notes': []})
        self.assertFalse((top / '.agents').exists())

    def test_the_command(self):
        top = self.designer()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as done:
            magehand.cmd_agents_sync(argparse.Namespace(code=str(top), check=True, quiet=False, json=True))
        self.assertEqual(done.exception.code, 1)   # missing: check fails
        self.assertEqual(json.loads(out.getvalue())['next'], '`magehand agents sync`')
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as done:
            magehand.cmd_agents_sync(argparse.Namespace(code=str(top), check=False, quiet=False, json=False))
        self.assertEqual(done.exception.code, 0)
        self.assertIn('a Designer project', err.getvalue())
        self.assertIn('written: designer-assets', err.getvalue())
        self.assertEqual(out.getvalue().strip(), 'next: nothing')

    def test_refresh_says_one_line_only_when_it_changed_something(self):
        top = self.designer()
        for expect in (1, 0):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                REFRESH_AGENTS(top)
            self.assertEqual(len(err.getvalue().splitlines()), expect, err.getvalue())
            if expect:
                self.assertIn('wrote: designer-assets', err.getvalue())

    def test_a_committed_settings_file_is_never_left_changed(self):
        top = self.designer()
        before = (top / '.claude/settings.json').read_bytes()

        def rewriting(*args, cwd=None, timeout=300):   # as Claude Code might: re-serialise the project's settings on install
            if args[0] == 'install':
                (top / '.claude/settings.json').write_text(json.dumps(self.DESIGNER_SETTINGS, indent=4))
            return 0, ([] if args == ('list',) else {'outcome': 'ok'})
        with mock.patch.object(magehand, 'run_claude', rewriting):
            magehand.sync_agents(top)
        self.assertEqual((top / '.claude/settings.json').read_bytes(), before)
        self.assertEqual(self.status(top), '')

    def test_a_wrong_settings_file_gets_no_install(self):
        settings = json.loads(json.dumps(self.DESIGNER_SETTINGS))
        del settings['extraKnownMarketplaces']
        magehand.sync_agents(self.designer(settings))
        self.assertEqual(self.claude, [])

    def test_an_interrupted_copy_is_out_of_git_too(self):
        top = self.designer()
        magehand.sync_agents(top)
        (top / '.agents/skills/.designer-assets.abc123').mkdir()
        (top / '.agents/skills/.designer-assets.abc123/SKILL.md').write_text('half')
        self.assertEqual(self.status(top), '')

    def test_a_quiet_run_skips_while_another_holds_the_lock(self):
        top = self.designer()
        magehand.CACHE.mkdir(parents=True)
        with open(magehand.CACHE / 'agents.lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = magehand.sync_agents(top, quiet=True)
        self.assertEqual((result['kind'], result['skills']), ('designer', {}))
        self.assertFalse((top / '.agents').exists())

    def test_offline_with_the_design_skills_cached_removes_none_of_the_apps(self):
        top = self.app()
        magehand.sync_agents(top)
        shutil.rmtree(magehand.CACHE / 'agents' / 'homelab-dev')

        def unreachable(*_a, **_k):
            raise SystemExit('magehand: cannot read it')
        with mock.patch.object(magehand, 'github_file', unreachable):
            result = magehand.sync_agents(top)   # the design skills still come from their cache
        self.assertEqual(result['skills']['removed'], [])
        self.assertTrue((top / '.agents/skills/dev-backend/SKILL.md').is_file())
        self.assertTrue((top / '.agents/skills/homelab-app/SKILL.md').is_file())

    def test_a_failed_listing_never_caches_a_smaller_plugin(self):
        top = self.designer()
        self.versions['homelab-designer'] = '1.0.1'
        with mock.patch.object(magehand, 'github_dir', lambda repo, path, **_: []):   # as on any GitHub error
            result = magehand.sync_agents(top)
        self.assertTrue(any('no skills listed' in p for p in result['problems']))
        self.assertIsNone(magehand.cached_pin('homelab-designer'))
        self.skills['homelab-designer']['second'] = 'two'
        listing = {'plugins/homelab-designer/skills': ['designer-assets', 'second'],
                   'plugins/homelab-designer/skills/designer-assets': ['SKILL.md']}   # second's listing failed
        with mock.patch.object(magehand, 'github_dir', lambda repo, path, **_: listing.get(path, [])), \
                mock.patch.object(magehand, 'sync_due', lambda *a: True):
            result = magehand.sync_agents(top)
        self.assertTrue(any('second: no SKILL.md listed' in p for p in result['problems']))

    def test_a_failure_is_asked_again_in_an_hour_not_on_every_command(self):
        top = self.designer()

        def unreachable(*_a, **_k):
            raise SystemExit('magehand: cannot read it')
        with mock.patch.object(magehand, 'github_file', unreachable):
            magehand.sync_agents(top, quiet=True)
        asked = len(self.github)
        with mock.patch.object(magehand, 'github_file', unreachable):
            magehand.sync_agents(top, quiet=True)
        self.assertEqual(len(self.github), asked)   # backed off
        stamp = magehand.CACHE / 'agents' / 'homelab-designer.checked'
        then = stamp.stat().st_mtime - 3600
        os.utime(stamp, (then, then))
        magehand.sync_agents(top, quiet=True)
        self.assertTrue((top / '.agents/skills/designer-assets').is_dir())   # an hour later it tries, and works

    def test_a_failed_claude_step_backs_off(self):
        self.listed = []
        top = self.designer()
        failing = lambda *a, cwd=None, timeout=300: (1, 'offline') if a[0] == 'install' else (0, [] if a == ('list',) else {})  # noqa: E731
        with mock.patch.object(magehand, 'run_claude', failing):
            first = magehand.sync_agents(top, quiet=True)
            second = magehand.sync_agents(top, quiet=True)
        self.assertTrue(any('install' in p for p in first['problems']))
        self.assertEqual(second['problems'], [])   # not asked again yet

    def test_a_symlinked_agents_folder_is_never_written_through(self):
        top = self.designer()
        elsewhere = self.tmp / 'elsewhere'
        elsewhere.mkdir()
        (top / '.agents').symlink_to(elsewhere)
        result = magehand.sync_agents(top)
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertEqual(result['skills']['foreign'], ['designer-assets'])

    def test_ci_never_syncs(self):
        top = self.app()
        with mock.patch.dict(os.environ, {'CI': 'true'}):
            REFRESH_AGENTS(top)
        self.assertFalse((top / '.agents').exists())

    def test_the_vm_sets_up_its_own_agents(self):
        top = self.designer()
        with mock.patch.object(magehand, 'install_method', lambda *a: 'managed'):
            REFRESH_AGENTS(top)
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                magehand.cmd_agents_sync(argparse.Namespace(code=str(top), check=False, quiet=False, json=False))
        self.assertFalse((top / '.agents').exists())

    def test_the_session_hook_syncs_any_app_or_designer_checkout(self):
        hook = magehand.SESSION_HOOK.format(generated='x', magehand='["magehand"]')
        compile(hook, 'session.py', 'exec')
        self.assertIn("['agents', 'sync', '--quiet', '--code', str(top)]", hook)
        self.assertLess(hook.index('sync(top)'), hook.index('if not uses_magehand(top)'))


class DesignSidecar(unittest.TestCase):
    """DESIGN.md changed after Impeccable's .impeccable/design.json is a warning (homelab#844: job-hunt#290 edited
    DESIGN.md in review and the committed companion file kept the older system)."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.git('init', '-q')
        for k, v in (('user.name', 'T'), ('user.email', 't@example.com'), ('commit.gpgsign', 'false')):
            self.git('config', k, v)

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], check=True, capture_output=True, text=True).stdout

    def commit(self, files):
        for rel, text in files.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text)
        self.git('add', '-A')
        self.git('commit', '-qm', 'x')
        return self.git('rev-parse', 'HEAD').strip()

    def check(self):
        with mock.patch.object(magehand, 'is_app_checkout', lambda r: True):
            return magehand.check_design_sidecar(self.root)

    def test_design_md_committed_after_the_sidecar_is_a_warning(self):
        self.commit({'DESIGN.md': '# v1\n', '.impeccable/design.json': '{}\n'})
        self.assertEqual(self.check(), [], 'written together: current')
        later = self.commit({'README.md': 'x\n'})
        md = self.commit({'DESIGN.md': '# v2\n'})
        found = self.check()
        self.assertEqual([(f['level'], f['where']) for f in found], [('warning', '.impeccable/design.json')])
        self.assertIn(md[:7], found[0]['text'])
        self.assertNotIn(later[:7], found[0]['text'], 'names the commit that last wrote the file, not a later one')
        self.assertIn('/impeccable document', found[0]['text'])
        self.assertIn('design', found[0]['see'])
        self.commit({'.impeccable/design.json': '{"v": 2}\n'})
        self.assertEqual(self.check(), [], 'refreshed after: current')

    def test_an_uncommitted_design_md_change_is_a_warning_until_the_sidecar_changes_too(self):
        self.commit({'DESIGN.md': '# v1\n', '.impeccable/design.json': '{}\n'})
        (self.root / 'DESIGN.md').write_text('# v2\n')
        self.assertEqual(len(self.check()), 1)
        self.assertIn('changes here', self.check()[0]['text'])
        (self.root / '.impeccable/design.json').write_text('{"v": 2}\n')
        self.assertEqual(self.check(), [])

    def test_a_sidecar_written_after_design_md_is_current(self):
        self.commit({'DESIGN.md': '# v1\n'})
        self.commit({'.impeccable/design.json': '{}\n'})
        self.assertEqual(self.check(), [])
        self.commit({'DESIGN.md': '# v2\n', 'src/app.css': 'x\n'})
        self.assertEqual(len(self.check()), 1, 'a DESIGN.md edit in a commit with other files counts too')

    def test_a_new_uncommitted_sidecar_is_current(self):
        self.commit({'DESIGN.md': '# v1\n'})
        (self.root / '.impeccable').mkdir()
        (self.root / '.impeccable/design.json').write_text('{}\n')
        self.assertEqual(self.check(), [])

    def test_no_sidecar_or_no_design_md_or_not_an_app_is_nothing(self):
        self.commit({'DESIGN.md': '# v1\n'})
        self.assertEqual(self.check(), [], 'an app without design.json gets no warning')
        self.commit({'.impeccable/design.json': '{}\n'})
        self.commit({'DESIGN.md': '# v2\n'})
        with mock.patch.object(magehand, 'is_app_checkout', lambda r: False):
            self.assertEqual(magehand.check_design_sidecar(self.root), [])
        self.git('rm', '-q', 'DESIGN.md')
        self.assertEqual(self.check(), [])

    def test_without_git_nothing(self):
        root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        (root / '.impeccable').mkdir()
        (root / 'DESIGN.md').write_text('# v1\n')
        (root / '.impeccable/design.json').write_text('{}\n')
        with mock.patch.object(magehand, 'is_app_checkout', lambda r: True):
            self.assertEqual(magehand.check_design_sidecar(root), [])


class GuideSections(unittest.TestCase):
    def test_a_heading_in_a_code_block_is_not_a_section(self):
        """The development model's Spec section shows a spec's own "## Spec" in a fence; before, the guide's Spec
        section stopped there and lost its sizing rule (homelab#754)."""
        page = ('# Model\n\n## Spec\n\nThe issue\'s spec:\n\n```markdown\n## Spec\n\n**Goal:** why.\n```\n\n'
                '- **Size it both ways, by what it delivers.**\n\n~~~\n### not a heading\n~~~\n\n## Check\n\nIs it ready?\n')
        found = magehand.sections(page)
        self.assertEqual([h for h, _ in found], ['', 'Spec', 'Check'])
        spec = dict(found)['Spec']
        self.assertIn('Size it both ways', spec)
        self.assertIn('## Spec', spec, 'the example keeps its own heading line')
        self.assertIn('### not a heading', spec)


RAILWAY_ENTRY = dict(LAB_ENTRY, host='railway', listed=True, project='0000', domain='shop.example.com',
                     dev='dev.shop.example.com')


def host_map(**apps):
    return json.dumps({'schema': 1, 'apps': {name: dict({key: value for key, value in RAILWAY_ENTRY.items()
                                                         if key not in ('listed', 'problem')}, **fields)
                                             for name, fields in apps.items()}})


class HostLookup(unittest.TestCase):
    """Where an app runs: homelab-apps hosts.json on main (the production register, published by the homelab bot)."""

    def setUp(self):
        magehand.HOST_ENTRIES.clear()
        self.addCleanup(magehand.HOST_ENTRIES.clear)

    def lookup(self, text, name='demo'):
        magehand.HOST_ENTRIES.clear()
        with mock.patch.object(magehand, 'github_file', lambda repo, path, required=True: text):
            return HOST_ENTRY(name)

    def test_read_once_per_app_per_run(self):
        reads = []
        with mock.patch.object(magehand, 'github_file',
                               lambda repo, path, required=True: reads.append(path) or host_map(demo={})):
            first = HOST_ENTRY('demo')
            first['host'] = 'changed'  # a caller's copy: never the remembered answer
            self.assertEqual(HOST_ENTRY('demo')['host'], 'railway')
            HOST_ENTRY('other')
        self.assertEqual(reads, [magehand.HOSTS_FILE] * 2)

    def test_an_app_the_map_does_not_list_or_no_map_yet_is_a_lab_app(self):
        for text in (None, '', host_map(other={})):
            entry = self.lookup(text)
            self.assertEqual((entry['host'], entry['listed'], entry['problem']), ('lab', False, None), text)

    def test_the_maps_entry_wins(self):
        entry = self.lookup(host_map(demo={'repo': 'demo-site', 'live': True}))
        self.assertEqual((entry['host'], entry['repo'], entry['live'], entry['listed'], entry['moving_to']),
                         ('railway', 'demo-site', True, True, None))
        lab = self.lookup(host_map(demo={'host': 'lab', 'project': None, 'domain': None, 'dev': None,
                                         'moving_to': 'railway'}))
        self.assertEqual((lab['host'], lab['moving_to'], lab['live']), ('lab', 'railway', False))

    def test_a_map_it_cannot_read_is_the_lab_with_a_problem(self):
        for text in ('not json', json.dumps({'schema': 2, 'apps': {}}), json.dumps([]),
                     host_map(demo={'host': 'mars'}), host_map(demo={'moving_to': 'mars'})):
            entry = self.lookup(text)
            self.assertEqual(entry['host'], 'lab', text)
            self.assertTrue(entry['problem'], text)

        def no_access(*_a, **_k):
            magehand.die('no GitHub access: run `gh auth login`')
        magehand.HOST_ENTRIES.clear()
        with mock.patch.object(magehand, 'github_file', no_access):
            entry = HOST_ENTRY('demo')
        self.assertEqual((entry['host'], entry['problem']), ('lab', 'no GitHub access: run `gh auth login`'))

    def test_read_from_homelab_apps_like_the_catalog(self):
        with tempfile.TemporaryDirectory() as apps, mock.patch.object(magehand, 'APPS_DIR', apps):
            self.assertEqual(HOST_ENTRY('demo')['host'], 'lab')  # not published yet
            pathlib.Path(apps, 'hosts.json').write_text(host_map(demo={}))
            magehand.HOST_ENTRIES.clear()
            self.assertEqual(HOST_ENTRY('demo')['host'], 'railway')

    def test_which_layout_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = pathlib.Path(tmp)
            (local / 'app.yaml').write_text('services: {}\n')
            lab, railway = dict(LAB_ENTRY), dict(RAILWAY_ENTRY)
            self.assertFalse(magehand.railway_layout(lab, local))
            self.assertTrue(magehand.railway_layout(railway, local))
            self.assertTrue(magehand.railway_layout(railway, None))
            self.assertFalse(magehand.railway_layout(lab, None))
            to_railway, to_lab = dict(lab, moving_to='railway'), dict(railway, moving_to='lab')
            self.assertTrue(magehand.railway_layout(to_railway, local))   # the destination's layout, already
            self.assertFalse(magehand.railway_layout(to_railway, None))   # the register's host alone
            self.assertTrue(magehand.railway_layout(to_lab, local))
            (local / 'base').mkdir()
            (local / 'base/deployment.yaml').write_text('kind: Deployment\n')
            self.assertFalse(magehand.railway_layout(to_railway, local))  # still the lab's layout
            self.assertFalse(magehand.railway_layout(to_lab, local))      # already the lab's layout
            self.assertTrue(magehand.railway_layout(railway, local))      # a mistake check reports


RAILWAY_APP = '''services:
  db: {type: postgres}
  ai: {type: llm, models: [paid/m2], search: true}
env:
  DATABASE_URL: {from: db.uri}
  LLM_KEY: {from: ai.api_key}
  SEARCH_URL: {from: ai.search_url}
  STRIPE_KEY: {secret: true, local: sk_test_placeholder_only}
  SESSION_SECRET: {secret: true}
  APP_URL: {setting: true, value: "https://shop.example.com"}
  BETA: {setting: true, optional: true}
'''
RAILWAY_CODE = '''import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))
DATABASE_URL = os.environ["DATABASE_URL"]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            pass
'''


class RailwayApps(unittest.TestCase):
    """A Railway app (host: railway in the register): deploy/app.yaml's env:, check's rules, new --host railway and
    the lab-only commands."""

    def setUp(self):
        self.entry = dict(RAILWAY_ENTRY)
        patch = mock.patch.object(magehand, 'host_entry', lambda name: dict(self.entry))
        patch.start()
        self.addCleanup(patch.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)

    def repo(self, app_yaml=RAILWAY_APP, code=RAILWAY_CODE, ui='port: 8000\nenv:\n  DATABASE_URL: ${POSTGRES_URL}\n'
             '  LLM_KEY: x\n  SEARCH_URL: x\n  SESSION_SECRET: x\npages: []\n', extra=None):
        files = {'deploy/app.yaml': app_yaml, 'deploy/checks.yaml': 'version: 1\nchecks:\n  - {method: GET, path: '
                 '/healthz, status: 200}\n', 'app.py': code, 'ui-check.yaml': ui, 'Dockerfile': 'FROM x\n'}
        files.update(extra or {})
        for rel, text in files.items():
            if text is not None:
                (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
                (self.root / rel).write_text(text)
        return self.root

    def app(self):
        return magehand.load_railway_app('demo', self.root / 'deploy', self.entry)

    def check(self, **kw):
        """check's findings as (level, where, text) for the repo, Dockerfile rules left out."""
        root = self.repo(**kw)
        with mock.patch.object(magehand, 'check_dockerfile', lambda root: []), \
                mock.patch.object(magehand, 'check_build_workflow', lambda root: []):
            found = magehand.check_railway_app(self.app(), CATALOG_MODELS, root) + \
                magehand.check_code(root, self.app(), CATALOG_MODELS)
        return sorted((f['level'], f['where'], f['text']) for f in found)

    def test_the_loader_reads_env_and_blocks_from_app_yaml(self):
        self.repo()
        app = magehand.try_load_app('demo', self.root)
        self.assertEqual((app['host'], app['where'], app['deployment_file']), ('railway', 'deploy', 'deploy/app.yaml'))
        self.assertEqual(sorted(app['services']), ['ai', 'db'])
        plan = {entry[0]: entry[1:] for entry in magehand.env_plan(app)}
        self.assertEqual(plan['DATABASE_URL'], ('db', 'postgres', 'uri'))
        self.assertEqual(plan['LLM_KEY'], ('ai', 'llm', 'api_key'))
        self.assertEqual(plan['STRIPE_KEY'], ('value', 'sk_test_placeholder_only'))  # local: stands in
        self.assertEqual(plan['APP_URL'], ('value', 'https://shop.example.com'))
        self.assertEqual(plan['SESSION_SECRET'], ('unknown', 'openbao'))  # the platform's, in OpenBao
        self.assertEqual(magehand.app_port(app), 8000)
        self.assertEqual(magehand.load_app('demo', self.root)['host'], 'railway')

    def test_the_loader_reads_the_repo_on_main_outside_a_checkout(self):
        self.entry['repo'] = 'demo-site'
        seen = []

        def github_file(repo, path, required=True, ref='main'):
            seen.append((repo, path))
            return RAILWAY_APP
        with mock.patch.object(magehand, 'github_file', github_file):
            app = magehand.load_app('demo')
        self.assertEqual(seen, [('davidlarrimore/demo-site', 'deploy/app.yaml')])
        self.assertEqual((app['where'], app['root']), ('davidlarrimore/demo-site deploy', None))
        with mock.patch.object(magehand, 'github_file', lambda *a, **k: None), self.assertRaises(SystemExit) as ctx:
            magehand.load_app('demo')
        self.assertIn('has no deploy/app.yaml on main', str(ctx.exception.code))

    def test_a_lab_app_is_read_as_before(self):
        self.entry = dict(LAB_ENTRY)
        with tempfile.TemporaryDirectory() as tmp:
            app = magehand.try_load_app('demo', deploy_repo(tmp))
        self.assertEqual(app['where'], 'deploy')
        self.assertNotIn('host', app)

    def test_a_complete_app_has_no_findings(self):
        self.assertEqual(self.check(), [])

    def test_no_kubernetes_files_unless_moving_to_the_lab(self):
        extra = {'deploy/base/deployment.yaml': 'kind: Deployment\n', 'deploy/dev/kustomization.yaml': 'x: 1\n',
                 'deploy/notes.txt': 'x'}
        found = self.check(extra=extra)
        self.assertEqual([(level, w) for level, w, _ in found], [('error', 'deploy/base'), ('error', 'deploy/dev'),
                                                                 ('warning', 'deploy/notes.txt')])  # breaks nothing
        self.entry['moving_to'] = 'lab'
        self.assertEqual([f['where'] for f in magehand.railway_deploy_files(self.root, self.entry)],
                         ['deploy/notes.txt'])

    def test_every_variable_the_code_reads_is_declared(self):
        code = RAILWAY_CODE + 'X = os.environ.get("UNDECLARED")\nY = os.getenv("RAILWAY_ENVIRONMENT")\n'
        found = self.check(code=code)
        self.assertEqual([(level, where) for level, where, _ in found], [('warning', 'app.py:12')])
        self.assertIn('UNDECLARED', found[0][2])
        self.assertIn('deploy/app.yaml env:', found[0][2])

    def test_nothing_lab_only(self):
        code = RAILWAY_CODE + ('USER = self.headers.get("X-authentik-username")\n'
                               'LLM = "https://llm.lab.davidlarrimore.com/v1"\n')
        found = self.check(code=code)
        # a header's name may be a test or a comment that refuses it: a warning; a *.lab name in code: an error
        self.assertEqual([(level, where) for level, where, _ in found], [('error', 'app.py:13'), ('warning', 'app.py:12')])
        self.assertIn("can't reach", found[0][2])
        self.assertIn('anyone can send it', found[1][2])
        quiet = RAILWAY_CODE + ('# not https://llm.lab.davidlarrimore.com: unreachable from Railway\n'
                                'LLM = os.environ.get("SEARCH_URL", "https://llm.lab.davidlarrimore.com/v1")\n')
        self.assertEqual([(level, where) for level, where, _ in self.check(code=quiet)],
                         [('warning', 'app.py:12'), ('warning', 'app.py:13')])
        value = RAILWAY_APP.replace('https://shop.example.com', 'https://shop-dev.lab.davidlarrimore.com')
        self.assertTrue(any('*.lab host' in text for _, _, text in self.check(app_yaml=value)))

    def test_the_server_reads_port_and_serves_the_health_path(self):
        found = self.check(code='import os\nDATABASE_URL = os.environ["DATABASE_URL"]\n')
        self.assertEqual([(level, where) for level, where, _ in found], [('warning', 'Dockerfile'), ('warning', 'code')])
        self.assertIn('$PORT', found[0][2])
        self.assertIn('/healthz', found[1][2])
        no_read = RAILWAY_CODE.replace('os.environ.get("PORT", "8000")', '8000')
        self.assertEqual(len(self.check(code=no_read, extra={'Dockerfile': 'CMD exec app --port ${PORT}\n'})), 0)

    def test_ui_check_supplies_every_required_variable(self):
        found = self.check(ui='port: 8000\nenv: {LLM_KEY: x, SEARCH_URL: x}\npages: []\n')
        self.assertEqual(sorted(text.split()[0] for _, where, text in found if where == 'ui-check.yaml'),
                         ['DATABASE_URL', 'SESSION_SECRET'])  # local:, a setting's value and optional: true count

    def test_env_declarations(self):
        bad = '''services:
  db: {type: postgres}
  mail: {type: outbound-mail}
  files: {type: bucket, access: internal}
  ai: {type: llm}
env:
  lower: {secret: true}
  TWO: {secret: true, setting: true}
  NONE: {optional: true}
  NOBLOCK: {from: cache.uri}
  NOKEY: {from: db.nope}
  SEARCH: {from: ai.search_url}
  SECRETVAL: {secret: true, value: "x"}
  PORT: {setting: true, value: "8000"}
  EXTRA: {setting: true, value: "x", default: "y"}
  TOKEN: {secret: true, local: "ghp_abcdefghijklmnop"}
  NOTTRUE: {secret: yes please}
'''
        found = magehand.check_railway_app(magehand.load_railway_app('demo', self.repo(app_yaml=bad) / 'deploy',
                                                                     self.entry), CATALOG_MODELS)
        texts = ' | '.join(text for _, _, text in [(f['level'], f['where'], f['text']) for f in found])
        for expected in ("type 'outbound-mail' is not available on Railway", 'access: internal',
                         "'lower' is not a variable name", 'TWO: needs exactly one', 'NONE: needs exactly one',
                         "NOBLOCK: from: 'cache.uri' names no block", "NOKEY: block db (postgres) has no key 'nope'",
                         'SEARCH: key search_url exists only with `search: true`', 'SECRETVAL: value: is for a setting',
                         'PORT: Railway sets it', 'EXTRA: unknown keys default', 'TOKEN: local: looks like a key',
                         'NOTTRUE: secret: must be true'):
            self.assertIn(expected, texts)
        self.assertTrue(all(f['level'] == 'error' for f in found))

    def test_the_catalog_says_which_blocks_railway_has(self):
        # homelab#985: each block's railway: in the catalog; a refusal carries its reason
        catalog = {'blocks': {'postgres': {'railway': 'reconciler'}, 'llm': {'railway': 'broker'},
                              'outbound-mail': {'railway': {'refused': 'waits for a per-app sender'}},
                              'newthing': {'keys': ['x']}}}
        self.assertIsNone(magehand.railway_block_refusal(catalog, 'postgres'))
        self.assertIsNone(magehand.railway_block_refusal(catalog, 'llm'))
        self.assertEqual(magehand.railway_block_refusal(catalog, 'outbound-mail'), 'waits for a per-app sender')
        self.assertEqual(magehand.railway_block_refusal(catalog, 'newthing'), 'Railway has llm, postgres')
        # an older catalog copy without railway: keys, or none: the built-in list
        self.assertIsNone(magehand.railway_block_refusal({}, 'secret'))
        self.assertIsNone(magehand.railway_block_refusal({'blocks': {'redis': {'keys': []}}}, 'redis'))
        self.assertIn('Railway has', magehand.railway_block_refusal({}, 'outbound-mail'))

    def test_jobs_are_checked(self):
        app_yaml = RAILWAY_APP + (
            'jobs:\n  nightly: {schedule: "0 3 * * *", command: "python -m app.nightly"}\n'
            '  often: {schedule: "* * * * *", command: x}\n  Bad: {schedule: "0 3 * * *", command: x}\n'
            '  short: {schedule: "0 3 * *", command: x}\n  extra: {schedule: "0 3 * * *", command: x, y: z}\n')
        found = magehand.check_railway_app(magehand.load_railway_app('demo', self.repo(app_yaml=app_yaml) / 'deploy',
                                                                     self.entry), CATALOG_MODELS)
        texts = [f['text'] for f in found if f['text'].startswith('job ')]
        self.assertEqual(len(texts), 4, texts)
        for expected in ('job often: schedule: runs more often than every 5 minutes', 'job Bad: a job name',
                         'job short: schedule: five cron fields', 'job extra: needs exactly schedule: and command:'):
            self.assertTrue(any(t.startswith(expected) for t in texts), (expected, texts))
        self.assertFalse(any('nightly' in t for t in texts))

    def test_pools_and_schedulers_that_keep_dev_awake_warn(self):
        code = RAILWAY_CODE + ('import sqlalchemy\nfrom apscheduler.schedulers.background import BackgroundScheduler\n'
                               'engine = sqlalchemy.create_engine(DATABASE_URL)\n'
                               'quiet = sqlalchemy.create_engine(DATABASE_URL, poolclass=NullPool)\n')
        found = self.check(code=code)
        self.assertEqual([(level, where) for level, where, _ in found], [('warning', 'app.py:13'), ('warning', 'app.py:14')])
        self.assertIn('sleeping dev awake', found[0][2])
        self.assertIn('Railway cron service', found[0][2] + found[1][2])
        js = "const { Pool } = require('pg')\nconst a = new Pool({ min: 2 })\nconst b = new Pool({ max: 5 })\n"
        found = magehand.railway_code_findings('db.js', js)
        self.assertEqual([f['where'] for f in found], ['db.js:2'])
        self.assertEqual(magehand.railway_code_findings('r.py', 'import redis\nredis.ConnectionPool()\n'), [])

    def run_check(self, *extra):
        argv = ['check', 'demo', '--code', str(self.root), '--json', *extra]
        with mock.patch.object(magehand, 'github_file', lambda *a, **k: ''), \
                mock.patch.object(magehand, 'check_agents_drift', lambda root: []), \
                mock.patch.object(magehand, 'check_merged_branch', lambda root: []):
            code, out, _ = CommandLine.run_main(self, *argv)
        return code, json.loads(out)

    def test_the_railway_scaffold_passes_check_and_its_own_tests(self):
        written = magehand.scaffold(self.root, 'demo', 'demo', host='railway')
        self.assertEqual(sorted(written), sorted(magehand.RAILWAY_SCAFFOLD_FILES))
        self.assertFalse((self.root / 'deploy/base').exists())
        self.assertEqual(magehand.parse_post_checks((self.root / 'deploy/checks.yaml').read_text())[0]['path'],
                         '/healthz')
        code, report = self.run_check()
        self.assertEqual((code, report['host'], report['errors'], report['findings']), (0, 'railway', 0, []))
        run = subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests'],  # noqa: PLW1510
                             cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn('authentik', (self.root / 'app.py').read_text())
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        magehand.scaffold(other.name, 'shop', 'shop-site', host='railway')
        self.assertIn('app: "shop"', pathlib.Path(other.name, 'deploy/app.yaml').read_text())

    def test_check_while_moving_accepts_either_layout(self):
        self.entry = dict(LAB_ENTRY, moving_to='railway', listed=True)
        magehand.scaffold(self.root, 'demo', 'demo', host='railway')
        code, report = self.run_check()
        self.assertEqual((code, report['host']), (0, 'railway'))
        self.entry['moving_to'] = None  # not moving: env: in a lab app's deploy/app.yaml is a mistake
        code, report = self.run_check()
        self.assertEqual((code, report['host']), (1, 'lab'))
        self.assertTrue(any("env: is a Railway app's declaration" in f['text'] for f in report['findings']))

    def test_env_stays_while_moving_to_the_lab(self):
        """The scaffold PR of a move to the lab: deploy/base is there and env: stays (Railway is still active)."""
        self.entry['moving_to'] = 'lab'
        self.repo(extra={'deploy/base/deployment.yaml': 'kind: Deployment\n'})
        self.assertEqual(magehand.lab_env_declared(self.root, self.entry), [])
        self.assertFalse(magehand.railway_layout(self.entry, magehand.deploy_dir(self.root)))

    def test_env_is_not_blamed_on_a_host_map_that_could_not_be_read(self):
        self.repo()
        self.entry = dict(LAB_ENTRY, problem='no GitHub access')
        self.assertEqual(magehand.lab_env_declared(self.root, self.entry), [])
        code, report = self.run_check()
        self.assertEqual(report['host'], 'lab')  # checked as a lab app, which the hosts.json warning says
        self.assertIn(('warning', 'hosts.json'), [(f['level'], f['where']) for f in report['findings']])
        self.assertFalse(any("Railway app's declaration" in f['text'] for f in report['findings']))
        self.entry = dict(LAB_ENTRY, listed=True)
        self.assertIn('lists it in the lab', magehand.lab_env_declared(self.root, self.entry)[0]['text'])
        self.entry = dict(LAB_ENTRY)
        self.assertIn("doesn't list it", magehand.lab_env_declared(self.root, self.entry)[0]['text'])

    def test_railway_code_rules_without_deploy_app_yaml(self):
        """No deploy/app.yaml yet: still a Railway app's code rules (it signs its own users in), not the lab's."""
        self.repo(code=RAILWAY_CODE + 'import passlib\nU = self.headers.get("X-authentik-email")\n')
        (self.root / 'deploy/app.yaml').unlink()
        code, report = self.run_check()
        self.assertEqual(report['host'], 'railway')
        texts = [f['text'] for f in report['findings']]
        self.assertFalse(any('authentik signs users in' in t for t in texts), texts)
        self.assertTrue(any('anyone can send it' in t for t in texts), texts)
        self.assertIn(('error', 'deploy/app.yaml'), [(f['level'], f['where']) for f in report['findings']])

    def test_an_unreadable_host_map_is_reported(self):
        self.entry = dict(LAB_ENTRY, problem='no GitHub access')
        magehand.scaffold(self.root, 'demo', 'demo')
        code, report = self.run_check()
        self.assertEqual([(f['level'], f['where']) for f in report['findings']], [('warning', 'hosts.json')])
        code, report = self.run_check('--strict')
        self.assertIn(('error', 'hosts.json'), [(f['level'], f['where']) for f in report['findings']])

    def test_lab_only_commands_say_so_and_exit(self):
        self.repo()
        for argv in (('job', 'ls'), ('fetch', 'rm'), ('icon', 'generate'), ('bucket', 'usage')):
            with mock.patch.object(magehand, 'app_repo_here', lambda: 'demo'):
                code, _, err = Icon.run_main(self, *argv)
            self.assertEqual(code, 1, argv)
            self.assertIn(f'`magehand {argv[0]}` is not for a Railway app: demo runs on Railway', err)
            self.assertEqual(len(err.strip().splitlines()), 1, err)
        for host, moving in (('lab', 'railway'),  # still in the lab until the move finishes
                             ('railway', 'lab')):  # the lab's layout is being built: jobs, icon and the rest
            self.entry['host'], self.entry['moving_to'] = host, moving
            with mock.patch.object(magehand, 'app_repo_here', lambda: 'demo'):
                _, _, err = Icon.run_main(self, 'job', 'ls')
            self.assertNotIn('not for a Railway app', err)


class ProductionRuleset(unittest.TestCase):
    """A Railway app's `production` branch: only the owner (admin) and the deploy step (the bot) move it."""

    GOOD = dict(magehand.PRODUCTION_RULESET, id=9, bypass_actors=magehand.PRODUCTION_RULESET['bypass_actors'] + [
        {'actor_id': magehand.BOT_ID, 'actor_type': 'User', 'bypass_mode': 'always'}])

    def test_problems(self):
        self.assertEqual(magehand.production_ruleset_problems(self.GOOD), [])
        cases = ((dict(self.GOOD, enforcement='evaluate'), 'enforcement'),
                 (dict(self.GOOD, conditions={'ref_name': {'include': ['~DEFAULT_BRANCH']}}), 'production branch'),
                 (dict(self.GOOD, rules=[{'type': 'deletion'}]), 'creation, update'),
                 (dict(self.GOOD, bypass_actors=self.GOOD['bypass_actors'] + [
                     {'actor_id': 4, 'actor_type': 'RepositoryRole'}]), 'lets others'),
                 (dict(self.GOOD, bypass_actors=magehand.PRODUCTION_RULESET['bypass_actors']), 'not on its bypass'))
        for ruleset, why in cases:
            self.assertIn(why, '; '.join(magehand.production_ruleset_problems(ruleset)), why)
        unread = {k: v for k, v in self.GOOD.items() if k != 'bypass_actors'}
        self.assertIsNone(magehand.production_ruleset_problems(unread))

    def fake(self, existing=None):
        self.posted = []

        def gh(*args, **kw):
            if args[:3] == ('api', '-X', 'POST'):
                self.posted.append(json.loads(kw['stdin']))
                return 0, '', ''
            if args[1].startswith('repos/davidlarrimore/shop/rulesets?'):
                return 0, json.dumps([{'id': 9, 'name': existing['name']}] if existing else []), ''
            if args[1] == 'repos/davidlarrimore/shop/rulesets/9':
                return 0, json.dumps(existing), ''
            return 1, '', 'unexpected'
        patch = mock.patch.object(magehand, 'gh_cli', gh)
        patch.start()
        self.addCleanup(patch.stop)

    def test_added_with_the_bot_when_missing_and_never_changed(self):
        self.fake()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(magehand.ensure_production_ruleset('davidlarrimore/shop'), 'created')
        self.assertEqual(self.posted, [{k: v for k, v in self.GOOD.items() if k != 'id'}])
        self.fake(self.GOOD)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(magehand.ensure_production_ruleset('davidlarrimore/shop'), 'exists')
        self.fake(dict(self.GOOD, enforcement='disabled'))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(magehand.ensure_production_ruleset('davidlarrimore/shop'), 'weak')
        self.assertEqual(self.posted, [])

    def test_unreadable_rulesets_add_nothing_and_say_so(self):
        """No admin, a rate limit or no network: it may be there, so nothing is added and no false alarm."""
        self.fake()
        with mock.patch.object(magehand, 'gh_json_pages', lambda path: (None, 'HTTP 403')), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(magehand.ensure_production_ruleset('davidlarrimore/shop'), 'unknown')
        self.assertEqual(self.posted, [])
        self.assertIn('could not read its rulesets (HTTP 403)', err.getvalue())
        self.assertNotIn('anyone who can push', err.getvalue())
        steps = magehand.production_steps('davidlarrimore/shop', 'unknown')
        self.assertEqual(len(steps), 1)
        self.assertIn('magehand new shop --no-clone --host railway', steps[0])
        self.assertNotIn('add the ruleset', steps[0])


class BotLogin(unittest.TestCase):
    """The homelab bot by its account number: a rename changes nothing, and its old name is never used again."""

    def setUp(self):
        patch = mock.patch.object(magehand, 'BOT_NAME', [])
        patch.start()
        self.addCleanup(patch.stop)

    def test_its_name_is_asked_by_number_once(self):
        with mock.patch.object(magehand, 'gh_probe', return_value=(0, 'new-bot\n', '')) as asked:
            self.assertEqual([magehand.bot_login(), magehand.bot_login()], ['new-bot'] * 2)
            self.assertTrue(magehand.requested({'reviewRequests': [{'login': 'new-bot'}]}))
            self.assertFalse(magehand.requested({'reviewRequests': [{'login': 'davidlarrimore-bot'}]}))
        asked.assert_called_once_with('api', f'user/{magehand.BOT_ID}', '--jq', '.login')

    def test_a_failed_lookup_is_said_never_guessed_and_asked_again(self):
        repo, asked = 'davidlarrimore/demo', []
        for answer in ((1, '', 'HTTP 502'), (0, 'two names\n', ''), (None, '', 'no gh')):
            def gh(*args, answer=answer, **kw):
                asked.append(args)
                return answer if args[1] == f'user/{magehand.BOT_ID}' else (0, '[]', '')
            with self.subTest(answer), mock.patch.object(magehand, 'gh_cli', gh):
                self.assertIsNone(magehand.bot_access(repo)[0])        # status and doctor: unknown, never "missing"
                self.assertIsNone(magehand.platform_status(repo)[0])
                with self.assertRaisesRegex(SystemExit, "the name of the homelab bot"):
                    magehand.ensure_bot(repo)                          # `new`: nobody is invited
        self.assertEqual({args[1] for args in asked}, {f'user/{magehand.BOT_ID}'})
        with mock.patch.object(magehand, 'gh_probe', return_value=(0, 'new-bot\n', '')):
            self.assertEqual(magehand.bot_login(), 'new-bot')


class NewRailway(unittest.TestCase):
    """`new --host railway`: the Railway scaffold and the production ruleset; the register decides afterwards."""

    setUp_new = New.setUp
    fake_new = New.fake

    def setUp(self):
        self.setUp_new()
        self.entry = dict(LAB_ENTRY)
        patch = mock.patch.object(magehand, 'host_entry', lambda name: dict(self.entry))
        patch.start()
        self.addCleanup(patch.stop)
        def fake(**kw):
            self.fake_new(**kw)
            inner = magehand.gh_cli

            def gh(*args, **kwargs):
                if args[:3] == ('api', '-H', 'Accept: application/vnd.github.raw'):  # no deploy/app.yaml yet
                    return 1, '', 'gh: Not Found (HTTP 404)'
                return inner(*args, **kwargs)
            magehand.gh_cli = gh
        self.fake = fake

    def run_json(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            magehand.cmd_new(magehand.build_parser().parse_args(['new', *argv, '--json']))
        return json.loads(out.getvalue())

    def test_adds_the_production_ruleset_and_asks_for_the_register_entry(self):
        self.fake()
        report = self.run_json('elvis', '--host', 'railway', '--no-clone')
        self.assertEqual((report['host'], report['production']), ('railway', 'created'))
        production = [json.loads(body) for body in self.posted if 'production' in body]
        self.assertEqual(production[0]['conditions']['ref_name']['include'], ['refs/heads/production'])
        self.assertIn({'actor_id': magehand.BOT_ID, 'actor_type': 'User', 'bypass_mode': 'always'}, production[0]['bypass_actors'])
        self.assertIn('production register', report['next'])

    def test_a_failed_production_ruleset_names_the_rerun_with_its_host(self):
        steps = magehand.production_steps('davidlarrimore/elvis', 'failed')
        self.assertIn('magehand new elvis --host railway --no-clone', steps[0])

    def test_a_lab_app_gets_no_production_ruleset(self):
        self.fake()
        report = self.run_json('elvis', '--no-clone')
        self.assertEqual((report['host'], report['production']), ('lab', None))
        self.assertFalse([body for body in self.posted if 'production' in body])

    def test_the_register_decides_after_creation(self):
        self.entry = dict(RAILWAY_ENTRY)
        self.fake(exists='true\nfalse', collaborator=True, ruleset=True)
        report = self.run_json('elvis', '--no-clone')  # no --host: the register's
        self.assertEqual(report['host'], 'railway')
        self.assertNotIn('production register', report['next'] or '')
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as err:
            magehand.cmd_new(magehand.build_parser().parse_args(['new', 'elvis', '--host', 'lab', '--no-clone']))
        self.assertIn('the production register says elvis runs on railway', err.getvalue())

    def test_seeds_env_in_a_named_railway_app(self):
        self.fake()
        self.run_json('elvis', '--app-name', 'shop', '--host', 'railway', '--no-clone')
        seeds = [c for c in self.calls if c[:4] == ('api', '-X', 'PUT', 'repos/davidlarrimore/elvis/contents/deploy/app.yaml')]
        body = base64.b64decode(seeds[0][-1].split('=', 1)[1]).decode()
        self.assertIn('env: {}', body)
        self.assertIn('app: "shop"', body)


class DoctorRailway(unittest.TestCase):
    """doctor checks a Railway app repo's `production` ruleset (and a lab app's not at all)."""

    STATE = {'bot': 'write', 'ruleset': 'ok', 'ruleset_detail': '', 'checks': 'ok', 'checks_detail': '',
             'private': True, 'archived': False, 'alerts': 'on'}

    def doctor(self, entry, production):
        seen = []

        def status(repo):
            seen.append(repo)
            return production
        with mock.patch.object(magehand, 'stale_agents', lambda: ([], None)), \
                mock.patch.object(magehand, 'github_token', lambda: 't'), \
                mock.patch.object(magehand, 'github_file', lambda *a, **k: 'x'), \
                mock.patch.object(magehand, 'install_method', lambda: 'uv'), \
                mock.patch.object(magehand, 'current_repo', lambda *a: 'davidlarrimore/shop'), \
                mock.patch.object(magehand, 'checkout_app', lambda *a: 'shop'), \
                mock.patch.object(magehand, 'repo_state', lambda repo: dict(self.STATE)), \
                mock.patch.object(magehand, 'host_entry', lambda name: dict(entry)), \
                mock.patch.object(magehand, 'production_ruleset_status', status), \
                mock.patch.object(magehand, 'doctor_hook', lambda: None), \
                mock.patch.object(magehand, 'cluster_access', lambda: None), \
                mock.patch.object(magehand, 'approvals_missing', lambda: []), \
                mock.patch.object(magehand, 'signin_left', lambda *a, **k: 3600), \
                mock.patch.object(magehand, 'configured_runtime', lambda: 'none'), \
                mock.patch.object(magehand.urllib.request, 'urlopen', lambda *a, **k: mock.Mock(status=200)):
            code, out, _ = CommandLine.run_main(self, 'doctor', '--json')
        return code, json.loads(out), seen

    def test_a_railway_app_needs_the_production_ruleset(self):
        label = "davidlarrimore/shop: ruleset 'production: owner's release only'"
        code, report, _ = self.doctor(RAILWAY_ENTRY, ('ok', ''))
        self.assertEqual(code, 0)
        self.assertIn({'check': label, 'ok': True, 'hint': ''}, report['checks'])
        code, report, _ = self.doctor(RAILWAY_ENTRY, ('missing', ''))
        self.assertEqual(code, 1)
        self.assertIn('magehand new shop', [c for c in report['checks'] if c['check'] == label][0]['hint'])
        code, report, _ = self.doctor(RAILWAY_ENTRY, (None, 'HTTP 403'))
        self.assertEqual((code, [c['ok'] for c in report['checks'] if c['check'] == label]), (0, [None]))

    def test_a_lab_app_is_not_asked_for_it(self):
        code, report, seen = self.doctor(LAB_ENTRY, ('missing', ''))
        self.assertEqual((code, seen), (0, []))


SHA = 'c' * 40


def railway_deploy(number, env_id, name='Shop / dev', creator='railway-app[bot]'):
    return {'id': number, 'creator': {'login': creator}, 'environment': name, 'payload': {'environmentId': env_id},
            'created_at': '2026-12-01T10:00:00Z'}


def railway_status(state, project='0000', env_id='env-dev'):
    return {'state': state, 'created_at': '2026-12-01T10:01:00Z', 'description': '',
            'environment_url': f'https://railway.com/project/{project}/service/s?environmentId={env_id}',
            'log_url': f'https://railway.com/project/{project}/service/s/logs'}


class FakeGitHub:
    """gh_query over a dict of API paths (a value may be a callable of the path's query)."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def __call__(self, *args):
        self.asked.append(args)
        key = args[1] if args[0] == 'api' else args
        for path, answer in self.answers.items():
            if key == path or (isinstance(key, str) and key.split('?')[0] == path and path.endswith('/deployments')):
                return (answer(key) if callable(answer) else answer), None
        return None, f'HTTP 404: {key}'


class RailwayDeployments(unittest.TestCase):
    """A Railway app's dev and production, read from railway-app[bot]'s GitHub Deployments, matched on the register's
    project id (never the display name) and environmentId."""

    def github(self, deployments, statuses, by_env=None):
        answers = {'repos/o/shop/deployments': lambda q: (by_env or {}).get(q, deployments) if 'environment=' in q
                   else deployments}
        for number, found in statuses.items():
            answers[f'repos/o/shop/deployments/{number}/statuses?per_page=1'] = found
        return FakeGitHub(answers)

    def test_matched_on_the_project_id_with_roles_from_the_environment(self):
        deployments = [railway_deploy(3, 'env-x', 'Other / dev'), railway_deploy(2, 'env-dev', 'Renamed / dev'),
                       railway_deploy(1, 'env-dev', 'Shop / dev', creator='someone'),
                       railway_deploy(4, 'env-prod', 'Renamed / production')]
        fake = self.github(deployments, {3: [railway_status('success', project='9999')], 2: [railway_status('success')],
                                         4: [railway_status('failure', env_id='env-prod')]})
        with mock.patch.object(magehand, 'gh_query', fake):
            found, err = magehand.railway_deployments('o/shop', '0000', SHA)
        self.assertIsNone(err)
        self.assertEqual([(d['id'], d['env'], d['state']) for d in found], [(2, 'dev', 'success'),
                                                                            (4, 'production', 'failure')])
        self.assertEqual(magehand.railway_env_deploy(found, 'production')['id'], 4)

    def test_a_held_deploy_without_a_status_is_the_projects_by_its_environment(self):
        held = railway_deploy(7, 'env-dev', 'Shop / dev')
        other = railway_deploy(8, 'env-y', 'Shop / dev')  # another project's environment of the same name
        earlier = railway_deploy(5, 'env-dev', 'Shop / dev')
        fake = self.github([held, other], {7: [], 8: [], 5: [railway_status('inactive')]},
                           by_env={'repos/o/shop/deployments?environment=Shop%20%2F%20dev&per_page=10': [earlier]})
        with mock.patch.object(magehand, 'gh_query', fake):
            found, err = magehand.railway_deployments('o/shop', '0000', SHA)
        self.assertEqual([(d['id'], d['env'], d['state']) for d in found], [(7, 'dev', 'pending')])
        stage = magehand.railway_stage('deploy', 'dev', found[0], SHA, 'the platform approves it')
        self.assertEqual((stage['state'], stage.get('held')), ('pending', True))
        self.assertIn('held', stage['text'])

    def test_a_read_that_fails_is_an_error_not_nothing(self):
        with mock.patch.object(magehand, 'gh_query', lambda *a: (None, 'HTTP 502')):
            self.assertEqual(magehand.railway_deployments('o/shop', '0000', SHA), (None, 'HTTP 502'))
        self.assertEqual(magehand.railway_deployments('o/shop', None, SHA), ([], None))

    def test_stages(self):
        stage = magehand.railway_stage
        ok = {'state': 'success', 'at': '2026-12-01T10:01:00Z', 'description': '', 'log': ''}
        self.assertEqual(stage('deploy', 'dev', ok, SHA, '')['state'], 'ok')
        self.assertEqual(stage('deploy', 'dev', None, SHA, '')['state'], 'pending')
        failed = stage('deploy', 'dev', dict(ok, state='failure', log='https://railway.com/l'), SHA, '')
        self.assertEqual(failed['state'], 'failed')
        self.assertIn('https://railway.com/l', failed['next'])
        self.assertNotIn('held', stage('deploy', 'dev', dict(ok, state='in_progress'), SHA, ''))

    def test_production_follows_the_branch_against_the_latest_release(self):
        tagged = 'a' * 40
        answers = {'repos/o/shop/releases?per_page=20': [{'tag_name': 'v1.0.0', 'author': {'login': magehand.OWNER}}],
                   'repos/o/shop/compare/v1.0.0...main': {'ahead_by': 2},
                   'repos/o/shop/commits/v1.0.0': {'sha': tagged}}
        entry = dict(RAILWAY_ENTRY)
        with mock.patch.object(magehand, 'gh_query', FakeGitHub(answers)), \
                mock.patch.object(magehand, 'branch_head', lambda repo, branch: ('b' * 40, None)):
            stage = magehand.railway_prod_stage('o/shop', entry)
        self.assertEqual(stage['state'], 'pending')
        self.assertIn('the production branch is at bbbbbbb', stage['text'])
        deploys = [{'env': 'production', 'state': 'success', 'at': '2026-12-01T10:01:00Z', 'description': '',
                    'log': ''}]
        with mock.patch.object(magehand, 'gh_query', FakeGitHub(answers)), \
                mock.patch.object(magehand, 'branch_head', lambda repo, branch: (tagged, None)), \
                mock.patch.object(magehand, 'railway_deployments', lambda repo, project, sha: (deploys, None)):
            stage = magehand.railway_prod_stage('o/shop', entry)
        self.assertEqual((stage['state'], stage['ahead']), ('ok', 2))
        self.assertIn('shop.example.com is not live yet', stage['text'])


class RegisterLive(unittest.TestCase):
    """hosts.json is homelab-apps' copy of the production register and lags it until the catalog sync's PR
    merges: status, app and api ask the register itself when the copy says a Railway app isn't live."""

    def setUp(self):
        magehand.REGISTER_LIVE.clear()
        self.addCleanup(magehand.REGISTER_LIVE.clear)

    def read(self, register, pulls=None, pulls_err=None):
        asked = []

        def file_at(repo, path, ref):
            asked.append((repo, path, ref))
            return register

        def gh(*args):
            asked.append(args)
            return pulls, pulls_err
        with mock.patch.object(magehand, 'file_at', file_at), mock.patch.object(magehand, 'gh_query', gh):
            return magehand.register_live('shop', dict(RAILWAY_ENTRY)), asked

    def test_the_register_wins_and_the_pending_sync_pr_is_named(self):
        entry, asked = self.read(('shop:\n  host: railway\n  live: true\n', None), pulls=[{'number': 912}])
        self.assertTrue(entry['live'])
        self.assertEqual(entry['live_note'], 'live in the register; homelab-apps hosts.json catches up when the '
                                             'catalog sync PR homelab-apps#912 merges with the change (the owner '
                                             'approves it)')
        self.assertEqual(asked[0], (f'{magehand.OWNER}/homelab', 'platform/prod-apps/apps.yaml', 'main'))
        self.assertIn(f'head={magehand.OWNER}:openclaw/sync-catalog&state=open', asked[1][1])

    def test_the_registers_names_replace_the_lagging_copys(self):
        register = 'shop:\n  live: true\n  domain: new.example.com\n  dev: dev.new.example.com\n  project: "1111"\n'
        entry, _ = self.read((register, None), pulls=[])
        self.assertEqual((entry['domain'], entry['dev'], entry['project']),
                         ('new.example.com', 'dev.new.example.com', '1111'))
        self.assertEqual(magehand.api_base('shop', True, entry), 'https://new.example.com')
        magehand.REGISTER_LIVE.clear()
        with mock.patch.object(magehand, 'file_at', lambda *a: ('shop:\n  live: true\n  domain: s.example.com\n',
                                                                None)), \
                mock.patch.object(magehand, 'gh_query', lambda *a: ([], None)):
            entry = magehand.register_live('shop', dict(RAILWAY_ENTRY, domain=None))
        self.assertEqual((entry['live'], entry['domain']), (True, 's.example.com'), 'a copy without a domain yet')

    def test_without_a_sync_pr_it_waits_for_the_sync(self):
        entry, _ = self.read(('shop:\n  live: true\n', None), pulls=[])
        self.assertIn("catches up when the lab's catalog sync publishes it", entry['live_note'])
        magehand.REGISTER_LIVE.clear()
        entry, _ = self.read(('shop:\n  live: true\n', None), pulls_err='HTTP 403')
        self.assertTrue(entry['live'])
        self.assertIn('could not look for its PR: HTTP 403', entry['live_note'])

    def test_a_register_that_agrees_changes_nothing(self):
        for register in ('shop:\n  live: false\n', 'shop:\n  host: railway\n', 'other:\n  live: true\n', ''):
            magehand.REGISTER_LIVE.clear()
            entry, asked = self.read((register, None))
            self.assertEqual((entry['live'], entry.get('live_note')), (False, None), register)
            self.assertEqual(entry['domain'], RAILWAY_ENTRY['domain'])
            self.assertEqual(len(asked), 1, 'no PR lookup when the register agrees')

    def test_a_register_that_cannot_be_read_says_so(self):
        cases = {(None, 'HTTP 403: Resource not accessible'): 'HTTP 403',
                 (None, None): 'not found: is gh signed in as someone who can read homelab',  # private repo: 404
                 ('shop: [\n', None): 'not valid YAML',
                 ('- shop\n', None): 'not a map of apps'}
        for register, why in cases.items():
            magehand.REGISTER_LIVE.clear()
            entry, _ = self.read(register)
            self.assertFalse(entry['live'], register)
            self.assertIn("the register couldn't be read to confirm", entry['live_note'])
            self.assertIn(why, entry['live_note'])
        with self.assertRaises(SystemExit) as stop, mock.patch('sys.stderr', io.StringIO()) as err:
            magehand.api_base('shop', True, entry)
        self.assertIn("couldn't be read to confirm", str(stop.exception.code) + err.getvalue())

    def test_read_once_per_run_and_only_for_a_railway_app_not_live(self):
        _, asked = self.read(('shop:\n  live: true\n', None), pulls=[])
        _, again = self.read(('shop:\n  live: true\n', None), pulls=[])
        self.assertEqual((len(asked), again), (2, []))
        for entry in (dict(RAILWAY_ENTRY, live=True), dict(LAB_ENTRY)):
            with mock.patch.object(magehand, 'file_at', lambda *a: self.fail('read the register')):
                self.assertEqual(magehand.register_live('shop', entry), entry)

    def test_status_says_where_production_is_live_and_why_hosts_json_disagrees(self):
        tagged = 'a' * 40
        answers = {'repos/o/shop/releases?per_page=20': [{'tag_name': 'v1.0.0', 'author': {'login': magehand.OWNER}}],
                   'repos/o/shop/compare/v1.0.0...main': {'ahead_by': 0},
                   'repos/o/shop/commits/v1.0.0': {'sha': tagged}}
        deploys = [{'env': 'production', 'state': 'success', 'at': '2026-12-01T10:01:00Z', 'description': '',
                    'log': ''}]
        entry = dict(RAILWAY_ENTRY, live=True, live_note='live in the register; hosts.json catches up when x#1 merges')
        with mock.patch.object(magehand, 'gh_query', FakeGitHub(answers)), \
                mock.patch.object(magehand, 'branch_head', lambda repo, branch: (tagged, None)), \
                mock.patch.object(magehand, 'railway_deployments', lambda repo, project, sha: (deploys, None)):
            stage = magehand.railway_prod_stage('o/shop', entry)
        self.assertIn('; live at https://shop.example.com (live in the register; hosts.json catches up', stage['text'])
        self.assertNotIn('not live yet', stage['text'])
        with mock.patch.object(magehand, 'gh_query', FakeGitHub(answers)), \
                mock.patch.object(magehand, 'branch_head', lambda repo, branch: (tagged, None)), \
                mock.patch.object(magehand, 'railway_deployments', lambda repo, project, sha: (deploys, None)):
            stage = magehand.railway_prod_stage('o/shop', dict(entry, domain=None))
        self.assertIn('; live at its domain', stage['text'])
        self.assertNotIn('None', stage['text'])
        with mock.patch.object(magehand, 'github_listing', lambda repo, path: (['app.yaml'], None)), \
                mock.patch.object(magehand, 'repo_setup_stage', lambda repo: {'stage': 'repo', 'state': 'ok'}):
            register = magehand.railway_lifecycle_stages('o/shop', 'shop', entry)[2]
        self.assertIn('production https://shop.example.com (live) (live in the register', register['text'])


class RailwayCommands(unittest.TestCase):
    """status, app, api, run, release, pr watch, llm and host move for a Railway app; lab apps as before."""

    def setUp(self):
        self.entry = dict(RAILWAY_ENTRY)
        patch = mock.patch.object(magehand, 'host_entry', lambda name: dict(self.entry))
        patch.start()
        self.addCleanup(patch.stop)
        self.register = (None, None)  # the register agrees with hosts.json unless a test says otherwise
        live = mock.patch.object(magehand, 'read_register_live', lambda name: self.register)
        live.start()
        self.addCleanup(live.stop)
        magehand.REGISTER_LIVE.clear()
        self.addCleanup(magehand.REGISTER_LIVE.clear)
        sleep = mock.patch.object(magehand.time, 'sleep', lambda s: None)
        sleep.start()
        self.addCleanup(sleep.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)

    def railway_repo(self):
        (self.root / 'deploy').mkdir(parents=True, exist_ok=True)
        (self.root / 'deploy/app.yaml').write_text(RAILWAY_APP)
        return self.root

    run_main = AppApi.run_main

    def test_status_reads_a_railway_app_outside_its_checkout_from_the_register(self):
        self.entry['repo'] = 'shop-site'
        with mock.patch.object(magehand, 'repo_root', lambda name: None), \
                mock.patch.object(magehand, 'registration_lookup', lambda name: self.fail('read homelab-apps')):
            self.assertEqual(magehand.status_target('shop'), ('shop', 'davidlarrimore/shop-site'))

    def test_status_of_a_railway_app_has_no_cluster_stages(self):
        def collect(repo, name, entry, ref='main'):
            return {'app': name, 'repo': repo, 'commit': SHA, 'subject': 's', 'host': 'railway', 'stages': [
                {'stage': 'build', 'state': 'ok', 'text': 'built'},
                {'stage': 'deploy', 'state': 'pending', 'held': True, 'text': 'dev (Railway): held'},
                {'stage': 'prod', 'state': 'unknown', 'released': False, 'text': 'no release yet'}]}
        with mock.patch.object(magehand, 'status_target', lambda name: ('shop', 'davidlarrimore/shop')), \
                mock.patch.object(magehand, 'scoped_app', lambda *a, **k: 'shop'), \
                mock.patch.object(magehand, 'repo_root', lambda name: None), \
                mock.patch.object(magehand, 'railway_lifecycle_stages', lambda repo, name, entry: []), \
                mock.patch.object(magehand, 'railway_collect_status', collect), \
                mock.patch.object(magehand, 'collect_status', lambda *a, **k: self.fail('lab status')), \
                mock.patch.object(magehand, 'kubectl_json', lambda *a, **k: self.fail('kubectl')):
            code, out, _ = self.run_main('status', 'shop')
        self.assertEqual(code, 0)
        self.assertIn('dev (Railway): held', out)
        self.assertIn('next: `magehand status shop --watch`', out)

    def test_app_shows_the_register_urls(self):
        self.railway_repo()
        app = magehand.load_railway_app('shop', self.root / 'deploy', self.entry)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(magehand, 'remote_repo', lambda root=None: 'shop'):
            magehand.railway_app_view(app, False)
        text = out.getvalue()
        self.assertIn('dev:      https://dev.shop.example.com', text)
        self.assertIn('https://shop.example.com  (not live yet)', text)
        self.assertIn('SESSION_SECRET <- secret in OpenBao (apps/shop-dev/env', text)
        self.assertNotIn('lab.davidlarrimore.com', text)

    def api(self, *argv, replies):
        calls = []

        def call(url, method, headers, body):
            calls.append((url, method, dict(headers)))
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        with mock.patch.object(magehand, 'api_session_token', lambda below=300, need=0, failed=None: ('tok', 3000)), \
                mock.patch.object(magehand, 'app_checkout', lambda root=None: None), \
                mock.patch.object(magehand, 'api_rejected', lambda token: False), \
                mock.patch.object(magehand, 'api_call', call):
            code, out, err = self.run_main('api', '-a', 'shop', *argv)
        return code, out, err, calls

    def test_api_calls_dev_by_its_register_name_and_retries_a_sleeping_502(self):
        code, out, err, calls = self.api('/api/x', replies=[(502, {}, b'')] * 2 + [(200, {}, b'ok')])
        self.assertEqual(code, 0)
        self.assertEqual([c[0] for c in calls], ['https://dev.shop.example.com/api/x'] * 3)
        self.assertEqual(calls[0][2]['Authorization'], 'Bearer tok')
        self.assertIn('asleep (502)', err)

    def test_a_write_waits_for_the_health_path_and_is_sent_once(self):
        code, _, _, calls = self.api('/api/x', '-d', '{}', replies=[(502, {}, b''), (200, {}, b'ok'),
                                                                    (502, {}, b'')])
        self.assertEqual(code, 1)  # the write's own 502 is reported, never sent again
        self.assertEqual([(c[0], c[1]) for c in calls], [('https://dev.shop.example.com/healthz', 'GET')] * 2
                         + [('https://dev.shop.example.com/api/x', 'POST')])

    def test_a_write_is_never_sent_when_the_app_does_not_wake(self):
        for failure in ((502, {}, b''), (503, {}, b''), OSError('connection refused')):
            with self.subTest(failure=failure), mock.patch.object(magehand.time, 'sleep', lambda s: None):
                code, out, err, calls = self.api('/api/x', '-d', '{}', '--json',
                                                 replies=[failure] * magehand.RAILWAY_WAKE_TRIES)
                self.assertEqual(code, 1)
                self.assertEqual([(c[0], c[1]) for c in calls],
                                 [('https://dev.shop.example.com/healthz', 'GET')] * magehand.RAILWAY_WAKE_TRIES)
                self.assertIn('nothing was sent', err)
                self.assertEqual(json.loads(out)['error'], 'asleep')

    def test_production_only_once_live_and_without_the_lab_token(self):
        code, _, err, calls = self.api('/api/x', '--prod', replies=[])
        self.assertEqual((code, calls), (1, []))
        self.assertIn("production isn't live yet", err)
        self.entry['live'] = True
        code, _, _, calls = self.api('/api/x', '--prod', replies=[(200, {}, b'ok')])
        self.assertEqual((code, calls[0][0]), (0, 'https://shop.example.com/api/x'))
        self.assertNotIn('Authorization', calls[0][2])

    def test_production_follows_the_register_when_hosts_json_lags(self):
        self.register = ({'live': True}, 'live in the register; homelab-apps hosts.json catches up when homelab-apps#7 merges')
        code, _, _, calls = self.api('/api/x', '--prod', replies=[(200, {}, b'ok')])
        self.assertEqual((code, calls[0][0]), (0, 'https://shop.example.com/api/x'))
        self.railway_repo()
        app = magehand.load_railway_app('shop', self.root / 'deploy', self.entry)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(magehand, 'remote_repo', lambda root=None: 'shop'):
            magehand.railway_app_view(app, False)
        self.assertIn('https://shop.example.com  (live); live in the register; homelab-apps hosts.json catches up '
                      'when homelab-apps#7 merges', out.getvalue())

    def test_an_app_moving_to_railway_follows_its_layout_as_status_does(self):
        self.entry = dict(RailwayRelease.MOVING)
        with mock.patch.object(magehand, 'repo_root', lambda name: self.railway_repo()):
            calls = self.api('/x', replies=[(200, {}, b'ok')])[3]
        self.assertEqual(calls[0][0], 'https://dev.shop.example.com/x')  # main has Railway's layout
        with mock.patch.object(magehand, 'repo_root', lambda name: None):
            calls = self.api('/x', replies=[(200, {}, b'ok')])[3]
        self.assertEqual(calls[0][0], f'https://shop-dev.{magehand.LAB}/x')  # outside it: the register's host

    def test_production_never_gets_a_renewed_lab_token(self):
        self.entry['live'] = True
        refusal = AppApi.refusal(self)
        with mock.patch.object(magehand, 'api_token', lambda *a, **k: self.fail('fetched a lab token')):
            code, _, _, calls = self.api('/x', '--prod', replies=[refusal])
        self.assertEqual(len(calls), 1)
        self.assertNotIn('Authorization', calls[0][2])

    def test_an_agent_is_told_its_dev_path_read_is_not_there_yet(self):
        self.railway_repo()
        app = magehand.load_railway_app('shop', self.root / 'deploy', self.entry)
        err = io.StringIO()
        with mock.patch.object(magehand, 'AGENT_TOKEN', 'agent'), contextlib.redirect_stderr(err), \
                mock.patch.object(magehand, 'bao', lambda *a, **k: self.fail('read OpenBao as an agent')):
            self.assertEqual(magehand.railway_local_secrets(app, ['SESSION_SECRET'], container=True), {})
        self.assertIn("can't read apps/shop-dev/env yet", err.getvalue())

    def test_a_register_name_that_is_not_a_host_is_never_called(self):
        self.entry['dev'] = 'evil.example.com/x?'
        code, _, err, calls = self.api('/api/x', replies=[])
        self.assertEqual((code, calls), (1, []))
        self.assertIn('no dev name', err)

    def test_run_reads_secrets_from_the_dev_path_when_it_may(self):
        self.railway_repo()
        app = magehand.load_railway_app('shop', self.root / 'deploy', self.entry)
        asked = []

        def bao(method, path, token=None, body=None, soft=False):
            asked.append(path)
            return 200, {'data': {'data': {'SESSION_SECRET': 's3'}}}
        err = io.StringIO()
        with mock.patch.object(magehand, 'saved_token', lambda: 'bao'), mock.patch.object(magehand, 'bao', bao), \
                mock.patch.dict(os.environ, {}, clear=False), contextlib.redirect_stderr(err):
            os.environ.pop('SESSION_SECRET', None)
            os.environ.pop('BETA', None)
            found = magehand.railway_local_secrets(app, ['SESSION_SECRET', 'BETA'], container=False)
        self.assertEqual((found, asked), ({'SESSION_SECRET': 's3'}, ['apps/data/shop-dev/env']))
        self.assertIn('left unset: BETA', err.getvalue())
        err = io.StringIO()
        with mock.patch.object(magehand, 'saved_token', lambda: None), contextlib.redirect_stderr(err), \
                mock.patch.object(magehand, 'bao', lambda *a, **k: self.fail('asked OpenBao signed out')):
            self.assertEqual(magehand.railway_local_secrets(app, ['SESSION_SECRET'], container=True), {})
        self.assertIn('magehand login', err.getvalue())

    def test_release_refuses_missing_secrets_and_asks_only_when_openbao_cant_be_read(self):
        self.assertEqual(list(magehand.railway_openbao_vars(yaml_load(RAILWAY_APP))), ['STRIPE_KEY', 'SESSION_SECRET',
                                                                                       'BETA'])
        plan = {'app': 'shop', 'repo': 'davidlarrimore/shop', 'commit': SHA, 'previous': 'v1.0.0', 'version': 'v1.1.0',
                'bump': 'minor', 'why': 'w', 'commits': 1, 'changes': [], 'notes': 'n', 'problems': [],
                'warnings': [], 'host': 'railway', 'required': ['STRIPE_KEY', 'SESSION_SECRET'],
                'secrets': ['SESSION_SECRET']}
        created, stored = [], [({'STRIPE_KEY'}, None)]
        app = {'name': 'shop', 'host': 'railway', 'host_entry': self.entry, 'root': None, 'spec': {}}
        with mock.patch.object(magehand, 'app_here', lambda name=None: app), \
                mock.patch.object(magehand, 'scoped_app', lambda *a, **k: 'shop'), \
                mock.patch.object(magehand, 'plan_release', lambda *a, **k: json.loads(json.dumps(plan))), \
                mock.patch.object(magehand, 'railway_stored_keys', lambda name, prod: stored[0]), \
                mock.patch.object(magehand, 'gh_cli', lambda *a, **k: created.append(a) or (0, 'https://x/r', '')), \
                mock.patch.object(magehand.sys.stdin, 'isatty', lambda: False):
            code, _, err = self.run_main('release', 'shop', '--yes')  # stored without a value: --yes can't pass it
            self.assertEqual((code, created), (1, []))
            self.assertIn('production needs SESSION_SECRET', err)
            stored[0] = ({'STRIPE_KEY', 'SESSION_SECRET'}, None)
            self.assertEqual(self.run_main('release', 'shop')[0], 0)  # all there: nothing is asked
            created.clear()
            stored[0] = (None, 'not signed in (`magehand login`)')
            code, _, err = self.run_main('release', 'shop')
            self.assertEqual((code, created), (1, []))
            self.assertIn('apps/shop/env', err)
            self.assertIn('--yes', err)
            code, out, _ = self.run_main('release', 'shop', '--yes')
        self.assertEqual((code, len(created)), (0, 1))
        self.assertIn('moves the production branch', out)

    def test_pr_watch_follows_dev_after_the_merge(self):
        rounds = [[{'env': 'dev', 'state': 'pending', 'description': 'needs approval', 'at': 'x', 'log': ''}],
                  [{'env': 'dev', 'state': 'success', 'description': '', 'at': '2026-12-01T10:01:00Z', 'log': ''}]]
        err = io.StringIO()
        with mock.patch.object(magehand, 'repo_root', lambda name: None), \
                mock.patch.object(magehand, 'gh_query', lambda *a: ({'mergeCommit': {'oid': SHA}}, None)), \
                mock.patch.object(magehand, 'railway_deployments', lambda r, p, s: (rounds.pop(0), None)), \
                contextlib.redirect_stderr(err):
            st = magehand.railway_merge_follow('o/shop', 'shop', 9, time.monotonic() + 3600)
        self.assertEqual(st['state'], 'ok')
        self.assertIn('held', err.getvalue())
        failed = [{'env': 'dev', 'state': 'failure', 'description': 'crashed', 'at': 'x', 'log': ''}]
        with mock.patch.object(magehand, 'repo_root', lambda name: None), \
                mock.patch.object(magehand, 'gh_query', lambda *a: ({'mergeCommit': {'oid': SHA}}, None)), \
                mock.patch.object(magehand, 'railway_deployments', lambda r, p, s: (failed, None)), \
                contextlib.redirect_stderr(io.StringIO()):
            st = magehand.railway_merge_follow('o/shop', 'shop', 9, time.monotonic() + 3600)
        self.assertEqual(st['state'], 'failed')
        self.entry = dict(LAB_ENTRY)
        self.assertIsNone(magehand.railway_merge_follow('o/shop', 'shop', 9, 0))

    def test_pr_watch_reads_a_moving_apps_layout_at_the_merge_commit(self):
        self.entry = dict(RailwayRelease.MOVING)  # moving to Railway
        stale = self.root / 'stale'
        (stale / 'deploy' / 'base').mkdir(parents=True)
        (stale / 'deploy' / 'base' / 'deployment.yaml').write_text('kind: Deployment\n')  # a local main before the move
        done = [{'env': 'dev', 'state': 'success', 'description': '', 'at': '2026-12-01T10:01:00Z', 'log': ''}]
        for at_merge, follows in (((None, None), True), (('["deployment.yaml"]', None), False)):
            read = []

            def file_at(repo, path, ref, read=read, got=at_merge):
                read.append((path, ref))
                return got
            with self.subTest(at_merge=at_merge), mock.patch.object(magehand, 'repo_root', lambda name: stale), \
                    mock.patch.object(magehand, 'gh_query', lambda *a: ({'mergeCommit': {'oid': SHA}}, None)), \
                    mock.patch.object(magehand, 'file_at', file_at), \
                    mock.patch.object(magehand, 'railway_deployments', lambda r, p, s: (done, None)), \
                    contextlib.redirect_stderr(io.StringIO()):
                st = magehand.railway_merge_follow('o/shop', 'shop', 9, time.monotonic() + 3600)
                self.assertEqual(read, [('deploy/base', SHA)])
                self.assertEqual(st and st['state'], 'ok' if follows else None)

    def test_llm_says_usage_is_not_available_yet(self):
        app = {'name': 'shop', 'host': 'railway', 'services': {'ai': {'type': 'llm'}}}
        with mock.patch.object(magehand, 'app_here', lambda name=None: app), \
                mock.patch.object(magehand, 'scoped_app', lambda *a, **k: 'shop'), \
                mock.patch.object(magehand, 'refuse_if_managed', lambda command: None), \
                mock.patch.object(magehand, 'llm_usage_rows', lambda *a: self.fail('called the usage route')):
            code, out, _ = self.run_main('llm', 'usage', '-a', 'shop')
        self.assertEqual(code, 0)
        self.assertIn("isn't available through the lab's public route yet", out)


class RailwayRelease(unittest.TestCase):
    """plan_release for an app read as a Railway app: Railway's dev deploy and probe are its checks (no deploy/prod/,
    no homelab-apps deploy PR), and production's secrets are gated on OpenBao's production path."""

    APP, HEAD = Release.APP, Release.HEAD
    fake_gh = Release.fake_gh
    MOVING = dict(LAB_ENTRY, listed=True, moving_to='railway', project='0000', domain='shop.example.com',
                  dev='dev.shop.example.com')

    def plan(self, dev='ok', probe='ok', specs=None, entry=None):
        stages = [{'stage': 'build', 'state': 'ok', 'text': 'built'},
                  {'stage': 'deploy', 'state': dev, 'text': f'dev (Railway): {dev}'},
                  {'stage': 'prod', 'state': 'unknown', 'text': 'no release yet'}]
        if dev == 'ok':
            stages.insert(2, {'stage': 'post-deploy', 'state': probe, 'text': f'homelab/post-deploy: {probe}'})
        seen = []

        def collect(repo, name, entry, ref='main'):
            seen.append((ref, entry['project']))
            return {'stages': stages}
        # deploy/prod is absent (the host move removed it): only the lab path reads it
        with self.fake_gh(files={'app/contents/deploy/prod': None}), \
                mock.patch.object(magehand, 'railway_collect_status', collect), \
                mock.patch.object(magehand, 'collect_status', lambda *a, **k: self.fail('read the lab dev')):
            if specs:
                real = magehand.gh_probe

                def probe_at(*args):
                    path, _, query = args[1].partition('?ref=')
                    if path.endswith('contents/deploy/app.yaml'):
                        import base64
                        text = specs['v1.0.0' if query == 'v1.0.0' else 'main']
                        return 0, json.dumps({'content': base64.b64encode(text.encode()).decode()}), ''
                    return real(*args)
                with mock.patch.object(magehand, 'gh_probe', probe_at):
                    plan = magehand.plan_release('davidlarrimore/app', 'lab', entry=entry or self.MOVING)
            else:
                plan = magehand.plan_release('davidlarrimore/app', 'lab', entry=entry or self.MOVING)
        self.assertEqual(seen, [(self.HEAD, '0000')])
        return plan

    def test_an_app_moving_to_railway_releases_from_railways_dev(self):
        plan = self.plan()
        self.assertEqual((plan['problems'], plan['host']), ([], 'railway'))

    def test_dev_held_or_failed_and_a_probe_not_passed_refuse(self):
        for dev, probe, said in (('pending', None, 'dev of aaaaaaa is not done: dev (Railway): pending'),
                                 ('failed', None, 'dev of aaaaaaa is not done: dev (Railway): failed'),
                                 ('ok', 'unknown', 'post-deploy of aaaaaaa is not done'),
                                 ('ok', 'failed', 'post-deploy of aaaaaaa is not done')):
            plan = self.plan(dev=dev, probe=probe)
            self.assertEqual(len(plan['problems']), 1, plan['problems'])
            self.assertIn(said, plan['problems'][0])
        self.assertEqual(self.plan(dev='ok', probe='ok')['problems'], [])

    def test_production_needs_the_required_secrets_and_the_new_ones_are_named(self):
        old = 'env:\n  STRIPE_KEY: {secret: true}\n  APP_URL: {setting: true, value: x}\n'
        plan = self.plan(specs={'v1.0.0': old, 'main': RAILWAY_APP})
        self.assertEqual((plan['required'], plan['secrets']), (['STRIPE_KEY', 'SESSION_SECRET'], ['SESSION_SECRET']))
        plan = self.plan(specs={'v1.0.0': RAILWAY_APP, 'main': RAILWAY_APP})
        self.assertEqual((plan['required'], plan['secrets']), (['STRIPE_KEY', 'SESSION_SECRET'], []))

    def test_a_variable_promoted_from_optional_to_required_is_named(self):
        old = 'env:\n  STRIPE_KEY: {secret: true}\n  SESSION_SECRET: {secret: true, optional: true}\n'
        plan = self.plan(specs={'v1.0.0': old, 'main': RAILWAY_APP})
        self.assertEqual((plan['required'], plan['secrets']), (['STRIPE_KEY', 'SESSION_SECRET'], ['SESSION_SECRET']))

    def gate(self, stored, secrets=('SESSION_SECRET',)):
        plan = {'app': 'shop', 'previous': 'v1.0.0', 'problems': [], 'warnings': [],
                'required': ['STRIPE_KEY', 'SESSION_SECRET'], 'secrets': list(secrets)}
        with mock.patch.object(magehand, 'railway_stored_keys', lambda name, prod: stored):
            magehand.railway_release_secrets(plan)
        return plan

    def test_the_secrets_gate_reads_openbaos_production_path(self):
        plan = self.gate(({'STRIPE_KEY', 'SESSION_SECRET'}, None))
        self.assertEqual((plan['problems'], plan['warnings'], plan['secrets']), ([], [], []))
        plan = self.gate(({'STRIPE_KEY'}, None), secrets=())  # missing, though not new: refused all the same
        self.assertEqual(len(plan['problems']), 1)
        self.assertIn('SESSION_SECRET', plan['problems'][0])
        self.assertIn('apps/shop/env', plan['problems'][0])
        self.assertNotIn('STRIPE_KEY', plan['problems'][0])
        plan = self.gate((None, 'not signed in (`magehand login`)'))  # can't tell: the owner is asked
        self.assertEqual((plan['problems'], plan['secrets']), ([], ['SESSION_SECRET']))
        self.assertIn('could not be read (not signed in', plan['warnings'][0])

    def test_stored_keys(self):
        replies = {'200': (200, {'data': {'data': {'A': 'x', 'B': ''}}}), '404': (404, None), '403': (403, None)}
        for key, want in (('200', ({'A'}, None)), ('404', (set(), None))):
            with mock.patch.object(magehand, 'saved_token', lambda: 'bao'), \
                    mock.patch.object(magehand, 'bao', lambda *a, **k: replies[key]):  # noqa: B023
                self.assertEqual(magehand.railway_stored_keys('shop', prod=True), want)
        with mock.patch.object(magehand, 'saved_token', lambda: 'bao'), \
                mock.patch.object(magehand, 'bao', lambda method, path, token, soft: (403, None) if
                                  path == 'apps/data/shop/env' else self.fail(path)):
            stored, why = magehand.railway_stored_keys('shop', prod=True)
        self.assertIsNone(stored)
        self.assertIn('HTTP 403', why)
        with mock.patch.object(magehand, 'saved_token', lambda: None):
            self.assertEqual(magehand.railway_stored_keys('shop', prod=True)[0], None)


class LabAppsAsBefore(unittest.TestCase):
    """A lab app whose hosts.json lists only other (Railway) apps: api, status and pr watch as before."""

    def setUp(self):
        magehand.HOST_ENTRIES.clear()
        self.addCleanup(magehand.HOST_ENTRIES.clear)
        for name, value in (('host_entry', HOST_ENTRY), ('repo_root', lambda name: None),
                            ('github_file', lambda repo, path, required=True: host_map(other={}))):
            patch = mock.patch.object(magehand, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    run_main = AppApi.run_main

    def test_api_calls_the_lab_dev(self):
        calls = []
        with mock.patch.object(magehand, 'api_session_token', lambda below=300, need=0, failed=None: ('tok', 3000)), \
                mock.patch.object(magehand, 'app_checkout', lambda root=None: None), \
                mock.patch.object(magehand, 'api_call', lambda url, m, h, b: calls.append(url) or (200, {}, b'ok')):
            code, _, _ = self.run_main('api', '-a', 'demo', '/x')
        self.assertEqual((code, calls), (0, [f'https://demo-dev.{magehand.LAB}/x']))

    def test_status_reads_the_registration_and_the_lab(self):
        with mock.patch.object(magehand, 'registration_lookup',
                               lambda name: ({'source': {'repo': 'demo-src'}}, None)):
            self.assertEqual(magehand.status_target('demo'), ('demo', 'davidlarrimore/demo-src'))
        report = {'app': 'demo', 'repo': 'davidlarrimore/demo', 'commit': SHA, 'subject': 's',
                  'stages': [{'stage': 'build', 'state': 'ok', 'text': 'built'},
                             {'stage': 'deploy', 'state': 'ok', 'text': 'merged'}]}
        with mock.patch.object(magehand, 'status_target', lambda name: ('demo', 'davidlarrimore/demo')), \
                mock.patch.object(magehand, 'scoped_app', lambda *a, **k: 'demo'), \
                mock.patch.object(magehand, 'lifecycle_stages', lambda repo, name: []), \
                mock.patch.object(magehand, 'collect_status', lambda *a, **k: dict(report)), \
                mock.patch.object(magehand, 'railway_collect_status', lambda *a, **k: self.fail('Railway status')):
            self.assertEqual(self.run_main('status', 'demo', '--no-cluster')[0], 0)

    def test_pr_watch_follows_nothing_after_the_merge(self):
        self.assertIsNone(magehand.railway_merge_follow('o/demo', 'demo', 9, 0))


class HostMove(unittest.TestCase):
    """host move: refused until the register says moving_to; then the destination's scaffold on a branch, as a PR."""

    def setUp(self):
        self.entry = dict(LAB_ENTRY, listed=True)
        patch = mock.patch.object(magehand, 'host_entry', lambda name: dict(self.entry))
        patch.start()
        self.addCleanup(patch.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = pathlib.Path(tmp.name)
        self.root = self.base / 'work'

    run_main = AppApi.run_main

    def git(self, *args, cwd=None):
        subprocess.run(['git', *args], cwd=cwd or self.root, check=True, capture_output=True)

    def lab_checkout(self):
        """A lab app's checkout whose origin is a local bare repo (pushes stay on this machine)."""
        self.git('init', '--quiet', '--bare', '-b', 'main', str(self.base / 'origin.git'), cwd=self.base)
        deploy_repo(self.root, app_yaml='services:\n  ai: {type: llm}\n  mail: {type: outbound-mail}\n',
                    extra={'Dockerfile': 'FROM x\n', 'app.py': 'x\n'})
        for args in (('init', '--quiet', '-b', 'main'), ('config', 'user.email', 'dev@example.com'),
                     ('config', 'user.name', 'dev'), ('add', '.'), ('commit', '--quiet', '-m', 'start'),
                     ('remote', 'add', 'origin', str(self.base / 'origin.git')), ('push', '--quiet', 'origin', 'main')):
            self.git(*args)

    def move(self, *argv):
        prs = []
        with mock.patch.object(magehand, 'checkout_top', lambda root=None: self.root), \
                mock.patch.object(magehand, 'app_checkout', lambda root=None: 'demo'), \
                mock.patch.object(magehand, 'gh_cli', lambda *a, **k: prs.append((a, k)) or (0, 'https://x/pull/1\n', '')):
            code, out, err = self.run_main('host', 'move', *argv)
        return code, out, err, prs

    def test_refused_until_the_register_says_moving_to(self):
        self.lab_checkout()
        code, _, err, prs = self.move('railway')
        self.assertEqual((code, prs), (1, []))
        self.assertIn('moving_to: railway', err)
        self.assertIn('project: <Railway project id>', err)
        self.entry['host'] = 'railway'
        self.assertIn('runs on railway already', self.move('railway')[2])

    def test_to_railway_converts_env_on_a_branch_and_opens_a_draft(self):
        self.lab_checkout()
        self.entry['moving_to'] = 'railway'
        code, out, _, prs = self.move('railway', '--dry-run')
        self.assertEqual((code, prs), (0, []))
        self.assertIn('remove  deploy/base/', out)
        self.assertTrue((self.root / 'deploy/base').exists())  # a dry run writes nothing
        code, out, err, prs = self.move('railway')
        self.assertEqual(code, 0, err)
        self.assertEqual(subprocess.run(['git', 'branch', '--show-current'], cwd=self.root, check=True,
                                        capture_output=True, text=True).stdout.strip(), 'host-move-railway')
        self.assertFalse((self.root / 'deploy/base').exists())
        spec = yaml_load((self.root / 'deploy/app.yaml').read_text())
        self.assertEqual(spec['env'], {'KEY': {'from': 'ai.api_key'}})  # PORT is Railway's
        self.assertTrue((self.root / 'deploy/checks.yaml').exists())
        self.assertIn('block mail (outbound-mail): Railway has none', out)
        args = prs[0][0]
        self.assertEqual(args[:2], ('pr', 'create'))
        self.assertIn('--draft', args)
        self.assertIn('homelab app leftovers demo', prs[0][1]['stdin'])
        self.assertIn("the lab's dev stops following main", prs[0][1]['stdin'])
        self.assertIn('demo-dev stays at its last deploy and stops following main', out)
        pushed = subprocess.run(['git', 'ls-remote', str(self.base / 'origin.git'), 'host-move-railway'],
                                check=True, capture_output=True, text=True).stdout
        self.assertTrue(pushed.strip())
        code, _, err, prs = self.move('railway')  # a re-run refuses and changes nothing
        self.assertEqual((code, prs), (1, []))
        self.assertIn('nothing to rewrite', err)

    def refused(self, said):
        code, _, err, prs = self.move('railway')
        self.assertEqual((code, prs), (1, []), err)
        self.assertIn(said, err)
        self.assertEqual(subprocess.run(['git', 'branch', '--show-current'], cwd=self.root, check=True,
                                        capture_output=True, text=True).stdout.strip(), 'main')

    def test_refused_when_the_checkout_has_the_destinations_layout(self):
        self.lab_checkout()
        self.entry['moving_to'] = 'railway'
        self.git('rm', '-r', '--quiet', 'deploy/base')
        self.git('commit', '--quiet', '-m', 'moved')
        self.refused("already has railway's layout")

    def test_refused_with_uncommitted_changes(self):
        self.lab_checkout()
        self.entry['moving_to'] = 'railway'
        (self.root / 'app.py').write_text('changed\n')
        self.refused('uncommitted changes')

    def test_refused_when_the_branch_exists(self):
        self.lab_checkout()
        self.entry['moving_to'] = 'railway'
        self.git('branch', 'host-move-railway')
        self.refused('the branch host-move-railway exists already')

    def test_refused_when_main_has_moved_already(self):
        self.lab_checkout()
        self.entry['moving_to'] = 'railway'
        self.git('rm', '-r', '--quiet', 'deploy/base')
        self.git('commit', '--quiet', '-m', 'moved')
        self.git('push', '--quiet', 'origin', 'main')
        self.git('reset', '--quiet', '--hard', 'HEAD~1')  # this checkout is behind
        code, _, err, prs = self.move('railway')
        self.assertEqual((code, prs), (1, []))
        self.assertIn("main already has railway's layout", err)

    def test_an_optional_secret_key_stays_optional_on_railway(self):
        ref = {'name': 'stripe', 'key': 'key'}
        app = {'name': 'demo', 'services': {}, 'container': {'env': [
            {'name': 'STRIPE_KEY', 'valueFrom': {'secretKeyRef': dict(ref, optional=True)}},
            {'name': 'SESSION_SECRET', 'valueFrom': {'secretKeyRef': dict(ref, optional=False)}}]}}
        env, _ = magehand.lab_env_to_railway(app)
        self.assertEqual(env, {'STRIPE_KEY': {'secret': True, 'optional': True}, 'SESSION_SECRET': {'secret': True}})

    def test_the_finish_to_the_lab_removes_env_from_app_yaml(self):
        steps = magehand.host_move_steps('demo', dict(self.entry, host='railway', moving_to='lab'), 'lab')
        self.assertTrue(any('removes the env: block from deploy/app.yaml' in step and 'finish register PR' in step
                            for step in steps), steps)
        steps = magehand.host_move_steps('demo', dict(self.entry, moving_to='railway'), 'railway')
        self.assertFalse(any('removes the env: block' in step for step in steps))

    def test_to_the_lab_maps_env_into_the_deployment(self):
        self.entry.update(host='railway', moving_to='lab')
        (self.root / 'deploy').mkdir(parents=True)
        (self.root / 'deploy/app.yaml').write_text(RAILWAY_APP)
        app = magehand.load_railway_app('demo', self.root / 'deploy', self.entry)
        items, notes = magehand.railway_env_to_lab(app)
        written = magehand.scaffold(self.root, 'demo', 'demo', host='lab')
        self.assertIn('deploy/base/deployment.yaml', written)
        path = self.root / 'deploy/base/deployment.yaml'
        path.write_text(magehand.deployment_with_env(path.read_text(), items))
        env = yaml_load(path.read_text())['spec']['template']['spec']['containers'][0]['env']
        names = {e['name']: e for e in env}
        self.assertEqual(names['DATABASE_URL']['valueFrom']['secretKeyRef'], {'name': 'db-connection', 'key': 'uri'})
        self.assertEqual(names['APP_URL']['value'], 'https://shop.example.com')
        self.assertTrue(any(n.startswith('SESSION_SECRET: kept in OpenBao') for n in notes))


class AppMcp(unittest.TestCase):
    """magehand mcp: a lab agent's token exchanged at mcp-APP-dev, then the SDK's client in its own venv, the token
    on stdin; failures named, a tool's error an exit 1."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = pathlib.Path(self.dir.name, 'builder.json')
        self.path.write_text(json.dumps({'access_token': 'agent-tok', 'expires_at': int(time.time()) + 600}))
        self.exchanges, self.runs, self.answer = [], [], {'tools': []}
        for name, value in (('AGENT_TOKEN', str(self.path)), ('app_checkout', lambda root=None: None),
                            ('current_app', lambda root=None: 'demo'), ('host_entry', lambda name: {'host': 'lab'}),
                            ('mcp_exchange', self.exchange), ('locked_venv', lambda req, root, what: pathlib.Path('/venv')),
                            ('setup_lock', contextlib.nullcontext)):
            patch = mock.patch.object(magehand, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        run = mock.patch.object(magehand.subprocess, 'run', self.fake_run)
        run.start()
        self.addCleanup(run.stop)

    def exchange(self, client_id, subject):
        self.exchanges.append((client_id, subject))
        return 'mcp-tok', None

    def fake_run(self, argv, input=None, **kwargs):  # noqa: A002  # subprocess.run's own name
        self.runs.append((argv, json.loads(input)))
        return subprocess.CompletedProcess(argv, 0 if 'error' not in self.answer else 1, json.dumps(self.answer), '')

    def run_main(self, *argv):
        return AppApi.run_main(self, *argv)

    def test_tools_exchanges_the_agents_token_and_passes_it_on_stdin(self):
        self.answer = {'tools': [{'name': 'find', 'description': 'Assets matching a query.\nMore.'},
                                 {'name': 'projects'}]}
        code, out, err = self.run_main('mcp', 'tools')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.exchanges, [('mcp-demo-dev', 'agent-tok')])
        argv, request = self.runs[0]
        self.assertEqual(argv[:3], ['/venv/bin/python', '-I', '-c'])
        self.assertNotIn('mcp-tok', ' '.join(argv))  # the token never in argv
        self.assertEqual((request['url'], request['token'], request['op']),
                         ('https://demo-dev.lab.davidlarrimore.com/mcp', 'mcp-tok', 'tools'))
        self.assertEqual(out.splitlines(), ['find      Assets matching a query.', 'projects'])
        code, out, _ = self.run_main('mcp', '-a', 'demo', 'tools', '--json')
        self.assertEqual(json.loads(out)['tools'][0]['name'], 'find')

    def test_call_prints_the_text_and_a_tool_error_exits_1(self):
        self.answer = {'result': {'content': [{'type': 'text', 'text': 'homelab-builder'}], 'isError': False}}
        code, out, _ = self.run_main('mcp', 'call', 'whoami')
        self.assertEqual((code, out), (0, 'homelab-builder\n'))
        self.assertEqual((self.runs[0][1]['tool'], self.runs[0][1]['args']), ('whoami', {}))
        self.run_main('mcp', 'call', 'find', '{"query": "lamp"}')
        self.assertEqual(self.runs[1][1]['args'], {'query': 'lamp'})
        self.answer = {'result': {'content': [{'type': 'text', 'text': 'no such asset'}], 'isError': True}}
        code, out, err = self.run_main('mcp', 'call', 'find', '{}', '--json')
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)['ok'], False)

    def test_usage_errors(self):
        for argv, text in ((['tools', 'x'], 'takes no TOOL'), (['call'], 'needs the tool'),
                           (['call', 'find', '[1]'], 'JSON object'), (['call', 'find', '{'], 'JSON object')):
            code, _, err = self.run_main('mcp', *argv)
            self.assertEqual(code, 2, argv)
            self.assertIn(text, err)
        self.assertEqual(self.runs, [])

    def test_only_a_lab_agent_and_only_the_lab(self):
        with mock.patch.object(magehand, 'AGENT_TOKEN', None):
            code, _, err = self.run_main('mcp', 'tools')
        self.assertEqual(code, 1)
        self.assertIn("Claude Code's /mcp", err)
        with mock.patch.object(magehand, 'host_entry', lambda name: {'host': 'railway'}):
            code, _, err = self.run_main('mcp', 'tools')
        self.assertIn('Railway', err)
        self.assertEqual((self.exchanges, self.runs), ([], []))

    def test_failures_are_named(self):
        with mock.patch.object(magehand, 'mcp_exchange', lambda c, s: (None, 'authentik has no MCP sign-in x')):
            code, out, _ = self.run_main('mcp', 'tools', '--json')
        self.assertEqual((code, json.loads(out)['error']), (1, 'exchange'))
        self.assertEqual(self.runs, [])
        for answer, text in (({'error': 'asleep', 'status': 200}, 'waiting page'),
                             ({'error': 'refused', 'status': 401}, "the guide's verifier"),
                             ({'error': 'refused', 'status': 401}, 'keys unreachable'),
                             ({'error': 'unavailable', 'status': 502}, '--host 0.0.0.0'),
                             ({'error': 'failed', 'status': 500, 'detail': 'boom'}, 'HTTP 500')):
            self.answer = answer
            code, _, err = self.run_main('mcp', 'tools')
            self.assertEqual(code, 1)
            self.assertIn(text, err)

    def test_the_client_script_and_its_locked_requirements(self):
        compile(magehand.MCP_CLIENT, 'mcp-client', 'exec')
        lines = magehand.MCP_REQUIREMENTS.read_text().splitlines()
        pins = [line for line in lines if line and not line.startswith((' ', '#'))]
        self.assertTrue(any(line.startswith('mcp==2.') for line in pins))
        self.assertTrue(all('==' in line and line.rstrip().endswith('\\') for line in pins), pins)


class McpExchange(unittest.TestCase):
    """RFC 8693 at authentik: the form, and each refusal said in words."""

    def answer(self, status, body):
        def urlopen(req, timeout=None):
            self.sent = urllib.parse.parse_qs(req.data.decode())
            if status == 200:
                return contextlib.closing(io.BytesIO(json.dumps(body).encode()))
            raise urllib.error.HTTPError(req.full_url, status, 'x', {}, io.BytesIO(json.dumps(body).encode()))
        return mock.patch.object(magehand.urllib.request, 'urlopen', urlopen)

    def test_the_form_and_the_token(self):
        with self.answer(200, {'access_token': 'new', 'token_type': 'Bearer'}):
            self.assertEqual(magehand.mcp_exchange('mcp-demo-dev', 'old'), ('new', None))
        self.assertEqual(self.sent, {'grant_type': [magehand.TOKEN_EXCHANGE], 'client_id': ['mcp-demo-dev'],
                                     'subject_token': ['old'], 'subject_token_type': [magehand.ACCESS_TOKEN_TYPE]})

    def test_refusals(self):
        for code, text in (('invalid_client', "doesn't serve MCP"), ('invalid_grant', 'may not sign in there'),
                           ('invalid_request', 'invalid_request')):
            with self.answer(400, {'error': code}):
                token, why = magehand.mcp_exchange('mcp-demo-dev', 'old')
            self.assertIsNone(token)
            self.assertIn(text, why)
        with mock.patch.object(magehand.urllib.request, 'urlopen', mock.Mock(side_effect=OSError('down'))):
            self.assertIn('could not be reached', magehand.mcp_exchange('mcp-demo-dev', 'old')[1])


MCP_GUIDE = '''import os


class LabTokenVerifier:
    async def verify_token(self, token):
        return None


def lab_mcp_auth(env=os.environ, keys=None):
    return None, LabTokenVerifier()


class LocalSigner:
    pass
'''
MCP_SERVER = ('from mcp.server.mcpserver import MCPServer\nfrom .lab_mcp_auth import lab_mcp_auth\n\n'
              "auth, verifier = lab_mcp_auth()\nmcp = MCPServer('demo', auth=auth, token_verifier=verifier)\n")


class McpServerCheck(unittest.TestCase):
    """check: an app with an mcp block carries the guide's verifier unchanged and builds its server from it."""

    def found(self, files, services=None, env=()):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            with mock.patch.object(magehand, 'mcp_guide_verifier', lambda: MCP_GUIDE):
                app = check_app(list(env), services if services is not None else {'tools': {'type': 'mcp'}})
                return [(f['level'], f['where'], f['text']) for f in magehand.check_mcp_server(root, app)]

    def test_the_guides_verifier_and_a_server_built_from_it_is_clean(self):
        reformatted = MCP_GUIDE.replace('return None, LabTokenVerifier()', 'return (None,  # a comment\n'
                                        '            LabTokenVerifier())')
        self.assertEqual(self.found({'app/lab_mcp_auth.py': reformatted, 'app/mcp.py': MCP_SERVER,
                                     'tests/test_mcp.py': 'from app.lab_mcp_auth import LocalSigner\nLocalSigner()\n'}), [])
        self.assertEqual(self.found({'app/main.py': 'x = 1\n'}, services={}), [])  # no block: nothing to check

    def test_an_unreadable_guide_fails_only_strict(self):
        files = {'app/lab_mcp_auth.py': MCP_GUIDE, 'app/mcp.py': MCP_SERVER}
        for strict in (False, True):
            with self.subTest(strict=strict), mock.patch.object(magehand, 'CHECK_STRICT', strict), \
                    tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                for name, text in files.items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_text(text)
                with mock.patch.object(magehand, 'mcp_guide_verifier', lambda: None):
                    found = magehand.check_mcp_server(root, check_app([], {'tools': {'type': 'mcp'}}))
                self.assertEqual([f['level'] for f in found], ['error'] if strict else [])
                if strict:
                    self.assertIn("couldn't read the guide's verifier", found[0]['text'])

    def test_no_verifier(self):
        found = self.found({'app/mcp.py': MCP_SERVER})
        self.assertEqual([(lvl, w) for lvl, w, _ in found], [('error', 'deploy/app.yaml')])
        self.assertIn('no lab_mcp_auth.py', found[0][2])

    def test_a_changed_verifier(self):
        changed = MCP_GUIDE.replace('return None\n', 'return object()\n')
        found = self.found({'app/lab_mcp_auth.py': changed, 'app/mcp.py': MCP_SERVER})
        self.assertEqual([(lvl, w) for lvl, w, _ in found], [('error', 'app/lab_mcp_auth.py')])
        self.assertIn('differs from the guide', found[0][2])

    def test_the_guides_earlier_verifier_still_passes(self):
        """A new version of the guide's file must not fail every app that has the one before (the real file, so that each
        Python CI runs proves its own hash)."""
        earlier = (pathlib.Path(__file__).parent / 'fixtures/lab_mcp_auth_before.py').read_text()
        self.assertEqual(self.found({'app/lab_mcp_auth.py': earlier + '# formatted\n', 'app/mcp.py': MCP_SERVER}), [])
        changed = earlier.replace("'require': ['exp', 'iss', 'aud', 'sub']", "'require': ['exp']")
        self.assertNotEqual(changed, earlier)
        self.assertEqual(len(self.found({'app/lab_mcp_auth.py': changed, 'app/mcp.py': MCP_SERVER})), 1)
        # Nor for an app that lets agents in: the earlier one never reads the key.
        for key, refused in (('client-id', 0), ('agents', 1)):
            env = [{'name': 'MCP_X', 'valueFrom': {'configMapKeyRef': {'name': 'tools', 'key': key}}}]
            with self.subTest(key):
                self.assertEqual(len(self.found({'app/lab_mcp_auth.py': earlier, 'app/mcp.py': MCP_SERVER}, env=env)), refused)

    def test_a_server_not_built_from_it(self):
        for server in ("from mcp.server.mcpserver import MCPServer\nmcp = MCPServer('demo')\n",
                       "from .lab_mcp_auth import lab_mcp_auth\nauth, v = lab_mcp_auth()\nmcp = MCPServer('d', auth=auth)\n"):
            found = self.found({'app/lab_mcp_auth.py': MCP_GUIDE, 'app/mcp.py': server})
            self.assertEqual([(lvl, w) for lvl, w, _ in found], [('error', 'deploy/app.yaml')], server)
            self.assertIn('no MCPServer built from lab_mcp_auth()', found[0][2])

    def test_a_subclass_of_the_server_built_from_it(self):
        """designer-service: `class DesignerServer(MCPServer)`, called with token_verifier=, counts as the server,
        whether the class is in the same file, another file, or subclasses a subclass."""
        sub = ('from mcp.server.mcpserver import MCPServer\n\n\nclass DesignerServer(MCPServer):\n    pass\n')
        call = ('from .lab_mcp_auth import lab_mcp_auth\n\nauth, verifier = lab_mcp_auth()\n'
                'server = DesignerServer(catalog, auth=auth, token_verifier=verifier)\n')
        for files in ({'app/mcp.py': sub + call},
                      {'app/server.py': sub, 'app/mcp.py': 'from .server import DesignerServer\n' + call},
                      {'app/server.py': sub.replace('MCPServer):', 'mcpserver.MCPServer):') +
                       'class Deeper(DesignerServer):\n    pass\n',
                       'app/mcp.py': call.replace('DesignerServer(', 'Deeper(')},
                      {'app/mcp.py': sub.replace('MCPServer):', 'FastMCP):') + call}):
            with self.subTest(files=sorted(files)):
                self.assertEqual(self.found({'app/lab_mcp_auth.py': MCP_GUIDE, **files}), [])

    def test_a_subclass_still_needs_the_verifier_and_the_right_base(self):
        call = ('from .lab_mcp_auth import lab_mcp_auth\n\nauth, verifier = lab_mcp_auth()\n'
                'server = DesignerServer(catalog, auth=auth, token_verifier=verifier)\n')
        for server in ('class DesignerServer(MCPServer):\n    pass\n\n' + call.replace(', token_verifier=verifier', ''),
                       'class DesignerServer(Starlette):\n    pass\n\n' + call,
                       'class DesignerServer:\n    pass\n\n' + call,
                       'class DesignerServer(MCPServer):\n    pass\n\n' + call.replace('auth, verifier = lab_mcp_auth()\n',
                                                                                     '')):
            with self.subTest(server=server):
                found = self.found({'app/lab_mcp_auth.py': MCP_GUIDE, 'app/mcp.py': server})
                self.assertEqual([(lvl, w) for lvl, w, _ in found], [('error', 'deploy/app.yaml')])
                self.assertIn('no MCPServer built from lab_mcp_auth()', found[0][2])

    def test_the_test_signer_outside_tests(self):
        for line in ('signer = LocalSigner()\n', 'auth, verifier = lab_mcp_auth(keys=signer)\n',
                     'auth, verifier = lab_mcp_auth(os.environ, signer)\n'):
            found = self.found({'app/lab_mcp_auth.py': MCP_GUIDE, 'app/mcp.py': MCP_SERVER + line})
            self.assertEqual([(lvl, w) for lvl, w, _ in found], [('error', 'app/mcp.py:6')], line)
            self.assertIn('the test signer outside tests', found[0][2])


class McpBlockManifests(unittest.TestCase):
    """The mcp block in the pod spec and the rendered overlays: a ConfigMap's keys, and Service mcp."""

    def test_config_map_keys(self):
        app = check_app([], {'tools': {'type': 'mcp'}})

        def cm(var, key, name='tools', **extra):
            return {'name': var, 'valueFrom': {'configMapKeyRef': dict({'name': name, 'key': key}, **extra)}}
        container = {'env': [cm('MCP_ISSUER', 'issuer'), cm('MCP_JWKS_URL', 'jwks_url'),
                             cm('X', 'flavour'), cm('Y', 'client_id', optional=True), ref('Z', 'tools', 'issuer'),
                             cm('OWN', 'k', name='own-config')]}
        found = magehand.env_findings(app, container, 'deploy/base/deployment.yaml', CATALOG)
        self.assertEqual(len(found), 3, found)
        self.assertIn("has no key 'flavour'", found[0]['text'])
        self.assertIn('optional: true', found[1]['text'])
        self.assertIn('configMapKeyRef', found[2]['text'])
        app['container'] = {'env': container['env'][:2], 'ports': [{'name': 'mcp', 'containerPort': 9000}]}
        self.assertEqual(magehand.env_plan(app), [('MCP_ISSUER', 'tools', 'mcp', 'issuer'),
                                                  ('MCP_JWKS_URL', 'tools', 'mcp', 'jwks_url')])
        with mock.patch.object(magehand, 'local_state', lambda name: {}):
            env = magehand.resolve_env(app, container=True)
        self.assertEqual(env, {'MCP_ISSUER': 'https://auth.davidlarrimore.com/application/o/mcp-demo-dev/',
                               'MCP_JWKS_URL': 'https://auth.davidlarrimore.com/application/o/mcp-demo-dev/jwks/'})
        self.assertEqual(magehand.mcp_local_values(app)['resource_url'], 'http://localhost:9000/mcp')

    def test_the_block_needs_service_mcp_and_the_service_wants_the_block(self):
        deploy, service = AppMcpChecks.deploy(), AppMcpChecks.service('mcp', [AppMcpChecks.MCP])
        block = {'tools': {'type': 'mcp'}}
        self.assertEqual(magehand.check_mcp_exposure('deploy/dev', [deploy, service], block), [])
        found = magehand.check_mcp_exposure('deploy/dev', [deploy], block)
        self.assertEqual([(f['level'], f['where']) for f in found], [('error', 'deploy/dev')])
        found = magehand.check_mcp_exposure('deploy/prod', [deploy, service], {})
        self.assertEqual([(f['level'], f['where']) for f in found], [('warning', 'deploy/prod: Service mcp')])
        self.assertIn('nothing reaches it', found[0]['text'])
        self.assertEqual(magehand.check_mcp_exposure('deploy/dev', [deploy, service]), [])  # blocks unknown


class Init(unittest.TestCase):
    """`init` (homelab#1422 step 7): an existing repo says what kind it is, through a draft PR built from origin's
    default branch; the checkout itself is never touched."""
    APP_AGENTS = '# Rules for agents\n\nplatform rules\n\n## This app\n\n(the app\'s notes)\n'
    DESIGNER_AGENTS = '# Rules for agents\n\ndesigner rules\n\n## This repo\n\n(notes)\n'
    APP_IGNORE = 'node_modules/\n.env\n# comment\n__pycache__/\n'
    DESIGNER_IGNORE = '.DS_Store\n/assets/**\n!/assets/**/\n!/assets/**/*.designer.json\n!/assets/.gitkeep\n'

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.gh = []
        self.owner = 'davidlarrimore'
        self.templates = templates = {
            (magehand.TEMPLATE_REPO, 'AGENTS.md'): self.APP_AGENTS,
            (magehand.TEMPLATE_REPO, magehand.BUILD_WORKFLOW): 'name: build\n',
            (magehand.TEMPLATE_REPO, '.gitignore'): self.APP_IGNORE,
            (magehand.DESIGNER_TEMPLATE, 'AGENTS.md'): self.DESIGNER_AGENTS,
            (magehand.DESIGNER_TEMPLATE, '.gitignore'): self.DESIGNER_IGNORE}

        def gh_cli(*args, stdin=None, timeout=60):
            self.gh.append((args, stdin))
            return 0, 'https://github.com/davidlarrimore/thing/pull/7\n', ''
        skills = {'homelab-dev': {'homelab-app': None, 'dev-backend': None}, 'homelab-designer': {'designer-assets': None}}
        for name, value in (('github_file', lambda repo, path, **_: templates.get((repo, path))), ('gh_cli', gh_cli),
                            ('plugin_skills', lambda plugin, quiet: (skills[plugin], None)),
                            ('install_method', lambda *a: 'uv'),
                            ('origin_repo', lambda root: self.owner + '/thing')):
            patch = mock.patch.object(magehand, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def git(self, *args, cwd):
        return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()

    def repo(self, files):
        """A checkout whose origin is a local bare repo with `files` on main (origin_repo() names it
        davidlarrimore/thing)."""
        origin = self.tmp / 'origin.git'
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(origin)], check=True)
        seed = self.tmp / 'seed'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(seed)], check=True)
        for rel, text in files.items():
            (seed / rel).parent.mkdir(parents=True, exist_ok=True)
            (seed / rel).write_text(text)
        self.git('add', '-A', cwd=seed)
        self.git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'seed', cwd=seed)
        self.git('push', '-q', str(origin), 'main', cwd=seed)
        top = self.tmp / 'thing'
        subprocess.run(['git', 'clone', '-q', str(origin), str(top)], check=True)
        self.git('config', 'user.name', 't', cwd=top)
        self.git('config', 'user.email', 't@t', cwd=top)
        self.origin = origin
        return top

    def run_init(self, top, kind, *flags, tty=False):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(magehand.sys.stdin, 'isatty', lambda: tty), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                magehand.cmd_init(argparse.Namespace(code=str(top), kind=kind, dry_run='--dry-run' in flags,
                                                     yes='--yes' in flags, json='--json' in flags))
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), err.getvalue()

    def plan(self, top, kind):
        git = magehand.Plumbing(top)
        self.addCleanup(git.close)
        return magehand.init_plan(top, kind, git)

    def pushed(self):
        return subprocess.run(['git', '--git-dir', str(self.origin), 'rev-parse', '--verify', '-q', 'magehand-init'],
                              capture_output=True, text=True, check=False).stdout.strip()

    def test_a_basic_project_gets_its_kind_and_claude_md_import_and_its_agents_md_is_untouched(self):
        top = self.repo({'AGENTS.md': '# Repository Guidelines\n\nUse LFS.\n', '.gitignore': 'Saved/\n'})
        plan = self.plan(top, 'basic')
        self.assertEqual(sorted(plan['files']), ['CLAUDE.md', 'magehand.yaml'])
        self.assertEqual(plan['files']['CLAUDE.md'], (None, '@AGENTS.md\n'))
        self.assertIn('kind: basic', plan['files']['magehand.yaml'][1])
        self.assertEqual(magehand.project_text_kind(plan['files']['magehand.yaml'][1]), 'basic')
        self.assertEqual(plan['steps'], [])   # no plugin: nothing for agents sync to do

    def test_a_basic_project_without_agents_md_keeps_claude_md_and_is_told_to_write_one(self):
        top = self.repo({'CLAUDE.md': "# Bob's rules\n"})
        plan = self.plan(top, 'basic')
        self.assertEqual(sorted(plan['files']), ['magehand.yaml'])
        self.assertIn('AGENTS.md with the rules', plan['steps'][0])

    def test_a_designer_project_keeps_its_own_rules_under_its_heading(self):
        own = ('# Repository Guidelines\n\n## Layout\n\nThe game.\n\n```sh\n# not a heading\n```\n\n### Deeper\n')
        top = self.repo({'AGENTS.md': own, 'CLAUDE.md': 'Old notes.\n', 'designer.yaml': 'assets: assets\n'})
        files = self.plan(top, 'designer')['files']
        agents = files['AGENTS.md'][1]
        self.assertTrue(agents.startswith('# Rules for agents\n\ndesigner rules\n\n## This repo\n\n'))
        self.assertNotIn('# Repository Guidelines', agents)
        self.assertIn('\n### Layout\n', agents)
        self.assertIn('\n# not a heading\n', agents)   # inside a code block: left alone
        self.assertIn('\n#### Deeper\n', agents)
        self.assertEqual(files['CLAUDE.md'][1], '@AGENTS.md\n\nOld notes.\n')
        settings = json.loads(files['.claude/settings.json'][1])
        self.assertEqual(settings['enabledPlugins'], {'homelab-designer@homelab': True, 'homelab-dev@homelab': False})
        self.assertEqual(settings['extraKnownMarketplaces']['homelab']['source'], magehand.MARKETPLACE_SOURCE)
        self.assertNotIn('designer.yaml', ' '.join(self.plan(top, 'designer')['steps']))

    def test_an_app_merges_settings_imports_and_gitignore_without_ignoring_tracked_files(self):
        top = self.repo({'AGENTS.md': '# x\n\n## This app\n\nmine\n', 'CLAUDE.md': '@AGENTS.md\n',
                         '.claude/settings.json': json.dumps({'permissions': {'allow': ['Bash(ls)']},
                                                              'enabledPlugins': {'other@x': True}}),
                         '.gitignore': '.env\n', 'node_modules/keep.js': 'tracked on purpose\n'})
        plan = self.plan(top, 'app')
        files = plan['files']
        self.assertEqual(files['AGENTS.md'][1], 'platform rules'.join(['# Rules for agents\n\n', '\n\n']) + '## This app\n\nmine\n')
        self.assertEqual(files['CLAUDE.md'][1], '@.magehand/workflow.md\n\n@AGENTS.md\n')
        settings = json.loads(files['.claude/settings.json'][1])
        self.assertEqual(settings['permissions'], {'allow': ['Bash(ls)']})
        self.assertEqual(settings['enabledPlugins'], {'other@x': True, 'homelab-dev@homelab': True})
        self.assertEqual(files['.gitignore'][1], f'.env\n\n# From {magehand.TEMPLATE_REPO} (magehand init)\n__pycache__/\n')
        self.assertEqual(plan['skipped'], ['node_modules/'])
        self.assertIn('run:   magehand new thing', plan['steps'][0])
        self.assertIn('deploy/app.yaml', plan['steps'][1])

    def test_an_ignored_entry_takes_its_exceptions_with_it(self):
        top = self.repo({'assets/model.glb': 'tracked\n'})
        plan = self.plan(top, 'designer')
        self.assertEqual(plan['skipped'], ['/assets/**', '!/assets/**/', '!/assets/**/*.designer.json',
                                           '!/assets/.gitkeep'])
        self.assertNotIn('assets', plan['files']['.gitignore'][1])

    def test_the_repos_own_skill_of_a_kinds_name_is_reported_and_left(self):
        top = self.repo({'.claude/skills/homelab-app/SKILL.md': 'mine\n', '.agents/skills/impeccable/SKILL.md': 'pinned\n',
                         '.claude/skills/other/SKILL.md': 'x\n'})
        plan = self.plan(top, 'app')
        self.assertEqual(plan['conflicts'], ['.agents/skills/impeccable', '.claude/skills/homelab-app'])
        self.assertNotIn('.claude/skills/homelab-app/SKILL.md', plan['files'])

    def test_another_declared_kind_is_refused_and_the_same_kind_gets_only_what_is_missing(self):
        top = self.repo({'magehand.yaml': 'kind: designer\n', 'AGENTS.md': self.DESIGNER_AGENTS})
        code, _, err = self.run_init(top, 'app', '--dry-run')
        self.assertIn('already a Designer project', str(code))
        plan = self.plan(top, 'designer')
        self.assertNotIn('magehand.yaml', plan['files'])
        self.assertNotIn('AGENTS.md', plan['files'])
        self.assertIn('CLAUDE.md', plan['files'])

    def test_a_set_up_repo_has_nothing_to_change(self):
        settings = json.dumps({'extraKnownMarketplaces': {'homelab': {'source': magehand.MARKETPLACE_SOURCE,
                                                                      'autoUpdate': True}},
                               'enabledPlugins': {'homelab-designer@homelab': True, 'homelab-dev@homelab': False}})
        top = self.repo({'magehand.yaml': 'kind: designer\n', 'AGENTS.md': self.DESIGNER_AGENTS, 'CLAUDE.md': '@AGENTS.md\n',
                         '.claude/settings.json': settings, '.gitignore': self.DESIGNER_IGNORE, 'designer.yaml': 'x: 1\n'})
        code, out, err = self.run_init(top, 'designer', '--yes')
        self.assertEqual(code, 0, err)
        self.assertIn('nothing to change', err)
        self.assertEqual(self.gh, [])
        self.assertEqual(self.pushed(), '')

    def test_a_dry_run_and_a_refused_question_push_nothing_and_leave_the_checkout_alone(self):
        top = self.repo({'AGENTS.md': '# G\n\nrules\n'})
        head = self.git('rev-parse', 'HEAD', cwd=top)
        code, out, err = self.run_init(top, 'basic', '--dry-run')
        self.assertEqual(code, 0, err)
        self.assertIn('+kind: basic', err)
        self.assertIn('next: `magehand init --kind basic` to open the PR', out)
        code, _, _ = self.run_init(top, 'basic')   # not a terminal, no --yes
        self.assertIn('--yes', str(code))
        self.assertEqual(self.pushed(), '')
        self.assertEqual(self.gh, [])
        self.assertEqual(self.git('status', '--porcelain', cwd=top), '')
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=top), head)
        self.assertEqual(self.git('branch', '--show-current', cwd=top), 'main')

    def test_yes_pushes_a_branch_on_main_and_opens_a_draft_pr_without_touching_the_checkout(self):
        top = self.repo({'AGENTS.md': '# G\n\nrules\n', 'big.uasset': 'binary\n'})
        base = self.git('rev-parse', 'HEAD', cwd=top)
        code, out, err = self.run_init(top, 'basic', '--yes')
        self.assertEqual(code, 0, err)
        commit = self.pushed()
        self.assertTrue(commit)
        self.assertEqual(self.git('rev-parse', f'{commit}^', cwd=self.origin), base)
        changed = self.git('diff', '--name-only', base, commit, cwd=self.origin).split()
        self.assertEqual(sorted(changed), ['CLAUDE.md', 'magehand.yaml'])
        self.assertEqual(self.git('show', f'{commit}:CLAUDE.md', cwd=self.origin), '@AGENTS.md')
        args, body = self.gh[0]
        self.assertEqual(args[:6], ('pr', 'create', '-R', 'davidlarrimore/thing', '--draft', '--base'))
        self.assertIn('`magehand init --kind basic`', body)
        self.assertIn('next: review the PR (https://github.com/davidlarrimore/thing/pull/7) and merge it', out)
        self.assertEqual(self.git('status', '--porcelain', cwd=top), '')
        self.assertFalse((top / 'magehand.yaml').exists())
        code, _, _ = self.run_init(top, 'basic', '--yes')   # its branch is there now: never pushed over
        self.assertIn('already has a magehand-init branch', str(code))
        self.assertEqual(len(self.gh), 1)

    def test_an_app_is_told_to_ready_its_pr(self):
        top = self.repo({'AGENTS.md': '# G\n\nrules\n', 'deploy/app.yaml': 'app: thing\n'})
        code, out, err = self.run_init(top, 'app', '--yes', '--json')
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result['next'], '`magehand pr ready 7` once its checks are green')
        self.assertTrue(result['steps'][0].startswith('magehand new thing   # checks the GitHub side'))
        self.assertIn('.github/workflows/build.yaml', result['files'])   # its checks, and what `new` looks for

    def test_the_vm_and_other_owners_repos_are_refused(self):
        top = self.repo({'AGENTS.md': 'x\n'})
        with mock.patch.object(magehand, 'install_method', lambda *a: 'managed'), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            magehand.cmd_init(argparse.Namespace(code=str(top), kind='basic', dry_run=True, yes=False, json=False))
        self.assertIn("a repo's kind is the owner's choice", err.getvalue())
        self.owner = 'someone'
        code, _, _ = self.run_init(top, 'basic', '--dry-run')
        self.assertIn("not one of davidlarrimore's GitHub repos", str(code))

    # The review of magehand#200: each case below once went wrong.
    def link_repo(self, files, links):
        top = self.repo(files)
        for name, target in links.items():
            os.symlink(target, top / name)
        self.git('add', *links, cwd=top)
        self.git('commit', '-qm', 'links', cwd=top)
        self.git('push', '-q', 'origin', 'main', cwd=top)
        return top

    def test_a_linked_claude_md_or_agents_md_is_left_as_it_is(self):
        top = self.link_repo({'AGENTS.md': '# G\n\nrules\n'}, {'CLAUDE.md': 'AGENTS.md'})
        plan = self.plan(top, 'basic')
        self.assertEqual(sorted(plan['files']), ['magehand.yaml'])
        self.assertIn('CLAUDE.md is a symbolic link', plan['problems'][0])
        shutil.rmtree(self.tmp)
        self.tmp.mkdir()
        top = self.link_repo({'CLAUDE.md': '# rules\n'}, {'AGENTS.md': 'CLAUDE.md'})
        plan = self.plan(top, 'app')
        self.assertNotIn('AGENTS.md', plan['files'])
        self.assertNotIn('CLAUDE.md', plan['files'])   # its import is right only once AGENTS.md is set up

    def test_a_designer_projects_tracked_records_keep_the_assets_block(self):
        top = self.repo({'assets/chair.designer.json': '{}\n', 'assets/.gitkeep': ''})
        plan = self.plan(top, 'designer')
        self.assertEqual(plan['skipped'], [])
        self.assertIn('/assets/**\n!/assets/**/\n!/assets/**/*.designer.json\n!/assets/.gitkeep\n',
                      plan['files']['.gitignore'][1])

    def test_the_repos_own_heading_of_the_kinds_name_keeps_what_is_above_it(self):
        top = self.repo({'AGENTS.md': '# Warden\n\nintro rule\n\n## Build\n\nmake\n\n## This repo\n\nnotes\n'})
        agents = self.plan(top, 'designer')['files']['AGENTS.md'][1]
        self.assertTrue(agents.endswith('## This repo\n\nintro rule\n\n### Build\n\nmake\n\nnotes\n'), agents)

    def test_crlf_files_keep_their_line_endings_and_their_heading_is_found(self):
        top = self.repo({'AGENTS.md': '# Rules for agents\r\n\r\nold\r\n\r\n## This app\r\n\r\nmine\r\n',
                         'CLAUDE.md': 'notes\r\n'})
        files = self.plan(top, 'app')['files']
        self.assertEqual(files['AGENTS.md'][1],
                         '# Rules for agents\r\n\r\nplatform rules\r\n\r\n## This app\r\n\r\nmine\r\n')
        self.assertEqual(files['CLAUDE.md'][1], '@AGENTS.md\r\n@.magehand/workflow.md\r\n\r\nnotes\r\n')

    def test_a_file_that_is_not_utf8_is_left_as_it_is(self):
        top = self.repo({'README.md': 'x\n'})
        (top / 'AGENTS.md').write_bytes('caf\xe9\n'.encode('cp1252'))
        self.git('add', 'AGENTS.md', cwd=top)
        self.git('commit', '-qm', 'x', cwd=top)
        self.git('push', '-q', 'origin', 'main', cwd=top)
        plan = self.plan(top, 'designer')
        self.assertNotIn('AGENTS.md', plan['files'])
        self.assertIn('AGENTS.md is not UTF-8', ' '.join(plan['problems']))

    def test_the_kind_magehand_already_infers_must_agree(self):
        top = self.repo({'designer.yaml': 'assets: assets\n'})
        code, _, _ = self.run_init(top, 'basic', '--dry-run')
        self.assertIn('already treats it as a Designer project', str(code))

    def test_json_never_asks(self):
        top = self.repo({'AGENTS.md': 'x\n'})
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            magehand.main(['init', '--kind', 'basic', '--json', '--code', str(top)])

    def test_what_init_could_not_do_is_in_the_pr_body(self):
        top = self.link_repo({'AGENTS.md': '# G\n\nrules\n'}, {'CLAUDE.md': 'AGENTS.md'})
        plan = self.plan(top, 'basic')
        self.assertIn('**Not done here**', magehand.init_body(plan))
        self.assertIn('CLAUDE.md is a symbolic link', magehand.init_body(plan))

    def test_a_pr_with_nothing_left_to_do_has_no_after_the_merge_heading(self):
        plan = self.plan(self.repo({'AGENTS.md': '# G\n\nrules\n'}), 'basic')
        self.assertEqual(plan['steps'], [])
        self.assertNotIn('After the merge', magehand.init_body(plan))

    def test_an_unread_template_gitignore_is_reported(self):
        top = self.repo({'AGENTS.md': 'x\n'})
        with mock.patch.dict(self.templates, {(magehand.DESIGNER_TEMPLATE, '.gitignore'): None}):
            plan = self.plan(top, 'designer')
        self.assertIn('.gitignore: not read', ' '.join(plan['problems']))

    def test_an_entry_the_gitignore_has_in_another_form_is_not_added_again(self):
        top = self.repo({'.gitignore': '/node_modules\n.env/\n'})
        self.assertNotIn('.gitignore', self.plan(top, 'basic')['files'])
        added = self.plan(top, 'app')['files']['.gitignore'][1]
        self.assertNotIn('node_modules/', added)
        self.assertNotIn('\n.env\n', added)

    def test_a_basic_project_is_no_app_and_has_nothing_to_sync(self):
        top = self.repo({'magehand.yaml': 'kind: basic\n'})
        self.assertEqual(magehand.project_kind(top), ('basic', 'declared'))
        self.assertFalse(magehand.is_app_checkout(top))
        self.assertIn('is a basic project', magehand.not_an_app(top))
        self.assertEqual(magehand.project_settings_problems(top, magehand.PROFILES['basic']), (False, []))
        with mock.patch.object(magehand, 'CACHE', self.tmp / 'cache'), \
                mock.patch.object(magehand, 'plugin_skills', lambda *a: self.fail('read a plugin')):
            result = magehand.sync_agents(top, write=True, quiet=True)
        self.assertEqual((result['kind'], result['problems']), ('basic', []))


FAKE_TOOL = """import json, os, pathlib, sys, time
here = pathlib.Path({folder!r})
name = sys.argv.pop(1)
seen = {{k: v for k, v in os.environ.items() if k.startswith(('PG', 'TUNNEL_'))}}
with (here / 'ran.jsonl').open('a') as log:
    log.write(json.dumps([name, sys.argv[1:], seen]) + chr(10))
if name == 'cloudflared':
    print((here / 'tunnel').read_text(), flush=True)
    if 'listener' not in (here / 'tunnel').read_text():
        sys.exit(1)
    time.sleep(60)
replies = json.loads((here / 'replies').read_text())
reply = replies['types' if '-f' in sys.argv else 'run']
if isinstance(reply, list):
    count = here / 'count'
    n = int(count.read_text()) if count.exists() else 0
    count.write_text(str(n + 1))
    reply = reply[n]
null = next((a[5:] for a in sys.argv if a.startswith('null=')), '')
sys.stderr.write(reply.get('err', ''))
sys.stdout.write(reply.get('out', '').replace('<null>', null))
sys.exit(reply.get('code', 0))
"""


class Db(unittest.TestCase):
    """magehand db: a login and a tunnel for one command, psql's answer as a table or JSON, failures named."""

    KEYS = {'client_id': 'id.access', 'client_secret': 'tunnel-secret', 'hostname': 'db-demo-dev.example.com'}
    LEASE = {'lease_id': 'database/creds/dev-demo-read/abc', 'lease_duration': 3600,
             'data': {'username': 'v-read-1', 'password': 'db-secret'}}

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / 'tool.py').write_text(FAKE_TOOL.format(folder=str(self.tmp)))
        for name in ('psql', 'cloudflared'):
            tool = self.tmp / name
            tool.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(self.tmp / "tool.py"))} {name} "$@"\n')
            tool.chmod(0o755)
        (self.tmp / 'tunnel').write_text('INF Start Websocket listener host=127.0.0.1')
        self.psql({'out': 'id,name\n1,ann\n2,<null>\n'})
        self.asked, self.replies, self.waits = [], {}, []
        for name, value in (('bao', self.bao), ('valid_token', lambda: 'owner-token'), ('AGENT_TOKEN', None),
                            ('app_checkout', lambda root=None: None), ('current_app', lambda root=None: 'demo'),
                            ('api_session_token', lambda *a, **k: ('app-token', 3000)),
                            ('api_call', self.api_call), ('DB_PAUSE', 0),
                            ('repo_root', lambda name: None)):
            self.patch(magehand, name, value)
        self.patch(os, 'environ', dict(os.environ, PATH=str(self.tmp), PGHOST='elsewhere', PGHOSTADDR='192.0.2.1'))
        for number in (signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, number, signal.getsignal(number))

    def patch(self, where, name, value):
        patch = mock.patch.object(where, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def psql(self, run, types=None):
        (self.tmp / 'replies').write_text(json.dumps({'run': run, 'types': types or {'code': 3}}))

    def bao(self, method, path, token=None, body=None, soft=False):
        self.asked.append((method, path, token, body))
        reply = self.replies.get(path)
        if isinstance(reply, list):
            return reply.pop(0)
        if reply:
            return reply
        if path.startswith('apps/data/db-access/'):
            return 200, {'data': {'data': self.KEYS}}
        return (200, self.LEASE) if path.startswith('database/creds/') else (204, {})

    def api_call(self, url, method, headers, body):
        self.waits.append((url, method))
        return 200, {}, b''

    def ran(self, tool):
        log = self.tmp / 'ran.jsonl'
        lines = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [(args, env) for name, args, env in lines if name == tool]

    run_main = AppApi.run_main

    def fails(self, *argv, code=1):
        got, out, err = self.run_main('db', *argv)
        self.assertEqual((got, out), (code, ''), err)
        self.assertNotIn('secret', err)
        return err

    def test_a_query_prints_a_table_and_closes_what_it_opened(self):
        code, out, err = self.run_main('db', 'query', 'select * from people;')
        self.assertEqual(code, 0, err)
        self.assertEqual(out, 'id  name\n--  ----\n1   ann\n2   NULL\n')
        self.assertIn('(2 rows)', err)
        self.assertEqual([(m, p, t) for m, p, t, _ in self.asked],
                         [('GET', 'apps/data/db-access/dev-demo', 'owner-token'),
                          ('GET', 'database/creds/dev-demo-read', 'owner-token'),
                          ('POST', 'sys/leases/revoke', 'owner-token')])
        self.assertEqual(self.asked[-1][3], {'lease_id': self.LEASE['lease_id']})
        (args, env), = self.ran('psql')
        self.assertEqual(args[-2:], ['-c', 'select * from people'])
        self.assertEqual((env['PGHOST'], env['PGUSER'], env['PGDATABASE'], env['PGPASSWORD']),
                         ('127.0.0.1', 'v-read-1', 'app', 'db-secret'))
        self.assertNotIn('PGHOSTADDR', env)  # the caller's own settings can't point it elsewhere
        (tunnel, keys), = self.ran('cloudflared')
        self.assertIn(self.KEYS['hostname'], tunnel)
        self.assertEqual(keys['TUNNEL_SERVICE_TOKEN_SECRET'], 'tunnel-secret')
        self.assertNotIn('secret', ' '.join(args + tunnel) + out + err)

    def test_production_reads_productions_own_and_is_never_woken(self):
        self.replies['database/creds/production-demo-read'] = (500, None)
        err = self.fails('query', 'select 1', '--prod')
        self.assertIn("demo's production database gave no login (HTTP 500)", err)
        self.assertEqual(self.waits, [])
        self.assertEqual([p for _, p, _, _ in self.asked],
                         ['apps/data/db-access/production-demo', 'database/creds/production-demo-read'])

    def test_a_railway_apps_database_and_tls(self):
        self.patch(magehand, 'host_entry', lambda name: dict(LAB_ENTRY, host='railway', listed=True))
        self.replies['database/creds/dev-demo-read'] = [(500, None), (0, None), (200, self.LEASE)]
        code, _, err = self.run_main('db', 'query', 'select 1')
        self.assertEqual(code, 0, err)
        self.assertEqual((err.count('waking it'), self.waits), (1, []))  # the attempt itself wakes Railway's
        env = self.ran('psql')[0][1]
        self.assertEqual((env['PGDATABASE'], env['PGSSLMODE']), ('railway', 'require'))

    def test_a_sleeping_lab_dev_is_opened_like_a_browser_would(self):
        self.replies['database/creds/dev-demo-read'] = [(500, None), (200, self.LEASE)]
        code, _, err = self.run_main('db', 'query', 'select 1')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.waits, [('https://demo-dev.lab.davidlarrimore.com/', 'GET')])

    def test_a_dev_that_stays_asleep_says_so(self):
        self.replies['database/creds/dev-demo-read'] = (500, None)
        self.assertIn('dev is still asleep after 0s', self.fails('query', 'select 1', '--wait', '0'))

    def test_json_has_types_nulls_and_every_column(self):
        self.psql({'out': 'n,n,ok,doc,big,x\n1,2.50,t,"{""a"": 1}",0.12345678901234567,NaN\n<null>,<null>,f,,1,1.5\n'},
                  {'out': 'Column,Type\nn,integer\nn,"numeric(6,2)"\nok,boolean\ndoc,text\nbig,numeric\nx,real\n'})
        code, out, err = self.run_main('db', 'query', 'select 1', '--json')
        self.assertEqual(code, 0, err)
        got = json.loads(out)
        self.assertEqual(got['rows'], [
            {'n': 1, 'n_2': 2.5, 'ok': True, 'doc': '{"a": 1}', 'big': 0.12345678901234567, 'x': 'NaN'},
            {'n': None, 'n_2': None, 'ok': False, 'doc': '', 'big': 1, 'x': 1.5}])
        self.assertEqual((got['app'], got['env'], got['row_count'], got['truncated']), ('demo', 'dev', 2, False))
        self.assertEqual(got['columns'][1], {'name': 'n_2', 'type': 'numeric(6,2)'})

    def test_json_numbers_are_numbers_all_down_a_column(self):
        for kind in ('double precision', 'real', 'numeric', 'numeric(30,20)'):
            self.assertEqual([magehand.db_value(v, kind) for v in ('0.3333333333333333', '2.5', '1e-07', '-3', '12345678901234567890')],
                             [0.3333333333333333, 2.5, 1e-07, -3, 12345678901234567890])
            self.assertEqual([magehand.db_value(v, kind) for v in ('NaN', '-Infinity', 'Infinity')],
                             ['NaN', '-Infinity', 'Infinity'])

    def test_a_single_column_keeps_its_empty_texts(self):
        self.psql({'out': 'email\n\nb@x\n<null>\n'}, {'out': 'Column,Type\nemail,text\n'})
        self.assertEqual(self.run_main('db', 'query', 'select email')[1], 'email\n-----\n\nb@x\nNULL\n')
        got = json.loads(self.run_main('db', 'query', 'select email', '--json')[1])
        self.assertEqual(got['rows'], [{'email': ''}, {'email': 'b@x'}, {'email': None}])

    def test_a_carriage_return_stays_one(self):
        self.psql({'out': 'v\n"a\r\nb\rc"\n'})
        self.assertIn('a\\r\\nb\\rc', self.run_main('db', 'query', 'select v')[1])

    def test_json_without_types_keeps_the_text(self):
        self.psql({'out': 'QUERY PLAN\nResult\n'})
        got = json.loads(self.run_main('db', 'query', 'explain select 1', '--json')[1])
        self.assertEqual((got['rows'], got['columns'][0]['type']), ([{'QUERY PLAN': 'Result'}], None))

    def test_it_stops_at_the_limit_and_says_so(self):
        self.psql({'out': 'n\n' + '\n'.join(map(str, range(5000))) + '\n'})
        code, out, err = self.run_main('db', 'query', 'select n')
        self.assertEqual((code, len(out.splitlines())), (0, 1002))
        self.assertIn('stopped at 1000 rows', err)
        code, out, err = self.run_main('db', 'query', 'select n', '--limit', '2', '--json')
        self.assertEqual((code, json.loads(out)['truncated'], json.loads(out)['row_count']), (0, True, 2))
        self.psql({'out': 'n\n1\n2\n'})
        self.assertNotIn('stopped', self.run_main('db', 'query', 'select n', '--limit', '2')[2])

    def test_a_cell_can_hold_a_whole_document(self):
        self.psql({'out': 'doc\n' + 'x' * 300000 + '\n'})
        self.assertIn('x' * 300000, self.run_main('db', 'query', 'select doc')[1])

    def test_failures_are_named(self):
        for text, words in (
                ('ERROR:  25006: cannot execute DELETE in a read-only transaction\nLOCATION:  x\n', 'can only read'),
                ('ERROR:  42501: permission denied for schema public\n', 'can only read'),
                ('ERROR:  57014: canceling statement due to statement timeout\n', 'after 30 seconds'),
                ('ERROR:  42P01: relation "nope" does not exist\nLINE 1: select\n        ^\nLOCATION:  y\n',
                 'relation "nope" does not exist\nLINE 1: select'),
                ('FATAL:  57P01: terminating connection due to administrator command\n', 'connection')):
            self.psql({'err': text, 'code': 1})
            err = self.fails('query', 'delete from people')
            self.assertIn(words, err)
            self.assertNotIn('LOCATION', err)
            self.assertEqual(self.asked[-1][1], 'sys/leases/revoke')  # closed on a failure too

    def test_a_failure_after_some_rows_prints_none_of_them(self):
        self.psql({'out': 'n\n1\n', 'err': 'ERROR:  57014: canceling statement\n', 'code': 1})
        self.assertIn('timed out', self.fails('query', 'select n'))

    def test_a_connection_that_never_opened_is_tried_again(self):
        refused = {'err': 'psql: error: connection to server failed: server closed the connection\n', 'code': 2}
        self.psql([refused, {'out': 'n\n1\n'}])
        self.assertEqual(self.run_main('db', 'query', 'select n')[0], 0)
        (self.tmp / 'count').unlink()
        (self.tmp / 'tunnel').write_text('INF Start Websocket listener\nERR error="websocket: bad handshake"')
        self.psql(refused)
        self.assertIn('its connector is down', self.fails('query', 'select n'))

    def test_a_tunnel_that_cannot_open_says_why(self):
        (self.tmp / 'tunnel').write_text('ERR listen tcp 127.0.0.1:9: bind: address already in use')
        err = self.fails('connect', '--port', '9')
        self.assertIn('address already in use; choose another --port', err)
        self.assertEqual(self.asked[-1][1], 'sys/leases/revoke')

    def test_what_openbao_refuses_is_named(self):
        way, creds = 'apps/data/db-access/dev-demo', 'database/creds/dev-demo-read'
        for path, status, services, words in (
                (way, 404, {'ai': {'type': 'llm'}}, 'demo has no postgres block'),
                (way, 404, {'db': {'type': 'postgres'}}, 'the owner adds it'),
                (way, 403, {}, '`magehand login`'), (creds, 403, {}, 'may not read'), (creds, 400, {}, 'no login for')):
            self.replies = {path: (status, None)}
            with mock.patch.object(magehand, 'load_app', lambda *a, services=services: {'services': services}):
                self.assertIn(words, self.fails('tables'))
        self.assertEqual(self.ran('cloudflared'), [])

    def test_signed_out_says_to_sign_in(self):
        def signed_out():
            magehand.die('not signed in, or the token expired: run `magehand login`')
        self.patch(magehand, 'valid_token', signed_out)
        self.assertIn('run `magehand login`', self.fails('tables'))

    def test_a_missing_tool_says_how_to_install_it_before_a_login_is_made(self):
        self.patch(magehand, 'DB_BREW', ())
        (self.tmp / 'cloudflared').unlink()
        self.assertIn('brew install cloudflared', self.fails('tables'))
        self.assertEqual(self.asked, [])

    def test_an_agent_signs_in_as_itself_for_dev_only(self):
        self.patch(magehand, 'AGENT_TOKEN', '/run/agent.json')
        self.replies['auth/agents/login'] = (200, {'auth': {'client_token': 'agent-bao'}})
        code, _, err = self.run_main('db', 'query', 'select 1')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.asked[0], ('POST', 'auth/agents/login', None, {'role': 'db-dev', 'jwt': 'app-token'}))
        self.assertEqual({t for _, _, t, _ in self.asked[1:]}, {'agent-bao'})
        self.assertEqual(self.asked[-1][1], 'auth/token/revoke-self')
        self.asked.clear()
        self.assertIn("the owner's", self.fails('tables', '--prod'))
        self.assertEqual(self.asked, [])
        self.replies['auth/agents/login'] = (400, None)
        self.assertIn('tell the owner', self.fails('tables'))

    def test_tables_and_describe(self):
        self.psql({'out': 'name,kind,estimated_rows\nwaitlist,table,3\n'})
        self.assertIn('waitlist  table  3', self.run_main('db', 'tables')[1])
        self.psql({'out': 'column,type\nid,integer\n'})
        self.assertEqual(self.run_main('db', 'describe', "o'dd")[0], 0)
        self.assertIn("'o''dd' in (", self.ran('psql')[-1][0][-1])
        self.psql({'out': 'column,type\n'})
        self.assertIn('has no table or view nope', self.fails('describe', 'nope'))
        self.psql({'out': 'name,kind,estimated_rows\n'})
        self.assertIn('has no tables yet', self.run_main('db', 'tables')[2])

    def test_what_users_typed_never_reaches_the_terminal_raw(self):
        self.assertEqual(magehand.db_cell('a\x1b[31mb\nc'), 'a\\x1b[31mb\\nc')
        self.assertEqual(magehand.db_cell('caf\u00e9'), 'caf\u00e9')

    def test_one_statement(self):
        for sql, kept in (('select 1;', 'select 1'), (' select 1 ; -- done; really\n', ' select 1'),
                          ("select ';', E'\\';', \";\", $a$;$a$ /* ; /* ; */ */;",
                           "select ';', E'\\';', \";\", $a$;$a$"),
                          ("select 'a\\' ;", "select 'a\\'"), ('select a[1:2], b::int', 'select a[1:2], b::int')):
            self.assertEqual(magehand.one_statement(sql), kept)

    def test_usage(self):
        for argv, words in ((['query'], 'needs a statement'), (['query', ' ; -- x'], 'needs a statement'),
                            (['query', 'select 1; select 2'], 'one statement'), (['query', '\\! ls'], 'backslash'),
                            (['query', 'select 1 /* x'], 'never ends'), (['describe'], 'needs a table'),
                            (['query', '/* x */ COPY people to stdout'], 'not COPY'),
                            (['tables', 'x'], 'takes no argument'), (['tables', '--port'], '--port is for connect'),
                            (['query', 'select 1', '--limit', '0'], '1 or more'),
                            (['tables', '-a', '../x'], 'not an app name'), (['connect', '--json'], 'no --json')):
            self.assertIn(words, self.fails(*argv, code=2))
        self.assertEqual(self.asked, [])

    def test_connect_holds_a_port_until_ctrl_c(self):
        def ctrl_c(_seconds):
            raise KeyboardInterrupt
        self.patch(magehand, 'db_hold', functools.partial(self.hold, magehand.db_hold, ctrl_c))
        code, out, err = self.run_main('db', 'connect', '--port', '--json')
        self.assertEqual(code, 0, err)
        got = json.loads(out)
        self.assertEqual((got['host'], got['user'], got['password'], got['database']),
                         ('127.0.0.1', 'v-read-1', 'db-secret', 'app'))
        self.assertIn(f"127.0.0.1:{got['port']}", self.ran('cloudflared')[0][0])
        self.assertIn('closed', err)
        self.assertEqual(self.asked[-1][1], 'sys/leases/revoke')

    @staticmethod
    def hold(real, sleep, *args):
        with mock.patch.object(magehand.time, 'sleep', sleep):
            real(*args)

    def test_closing_the_terminal_or_a_kill_ends_the_login_and_the_tunnel(self):
        for number in (signal.SIGHUP, signal.SIGTERM):
            self.asked.clear()
            hold = functools.partial(self.hold, magehand.db_hold, lambda _s, n=number: signal.raise_signal(n))
            with mock.patch.object(magehand, 'db_hold', hold):
                self.assertEqual(self.run_main('db', 'connect', '--port')[0], 128 + number)
            self.assertEqual(self.asked[-1][1], 'sys/leases/revoke')

    def test_an_agent_is_never_sent_to_a_sign_in_it_cannot_use(self):
        self.patch(magehand, 'AGENT_TOKEN', '/run/agent.json')
        for path in ('apps/data/db-access/dev-demo', 'database/creds/dev-demo-read'):
            self.replies = {'auth/agents/login': (200, {'auth': {'client_token': 'agent-bao'}}), path: (403, None)}
            err = self.fails('tables')
            self.assertIn('tell the owner', err)
            self.assertNotIn('magehand login', err)

    def test_connect_opens_psql_on_the_same_login(self):
        self.psql({'code': 0})
        self.assertEqual(self.run_main('db', 'connect')[0], 0)
        (args, env), = self.ran('psql')
        self.assertEqual((args, env['PGUSER']), ([], 'v-read-1'))

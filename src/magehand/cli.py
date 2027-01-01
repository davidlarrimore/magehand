"""magehand: build homelab apps from anywhere, the same way everywhere.

The developer CLI for apps on the homelab, used by the owner (Claude Code on
the MacBook) and by the lab's coding workers. `magehand --help` lists the
commands; `magehand COMMAND --help` explains each, with examples.

Its writes are `magehand new` (an app's repo on GitHub) and `magehand release` (a tag and release on an
app's repo), both as the owner, and `magehand pr ready` (a PR marked ready and its review requested), as
whoever gh is signed in as.

Private by design: it talks only to GitHub and the private *.lab network,
never to a public homelab endpoint (`db` goes through the databases' Cloudflare
tunnels). Everyday commands assume they can
connect; `magehand setup` checks that once per machine and, if needed, points
this Mac's *.lab lookups at the homelab's DNS. Its OpenBao role `dev` can
only read the LiteLLM keys and bucket keys of agent apps and get read-only,
one-hour logins to their databases (homelab
platform/openbao/policies/dev-read.hcl).
"""
import argparse
import ast
import base64
import colorsys
import contextlib
import csv
import datetime
import difflib
import errno
import fcntl
import hashlib
import mimetypes
import hmac
import http.client
import http.server
import io
import itertools
import json
import math
import os
import pathlib
import re
import secrets
import shlex
import shutil
import signal
import socket
import struct
import subprocess  # nosec B404  # runs docker, git, gh and the user's own command
import sys
import tempfile
import zipfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET  # nosec B405  # parses only S3 responses from the bucket's own endpoint
import zlib
from importlib.metadata import PackageNotFoundError, version as package_version

import yaml

HOMELAB_REPO = 'davidlarrimore/homelab'
APPS_REPO = 'davidlarrimore/homelab-apps'
OPENBAO = os.environ.get('MAGEHAND_OPENBAO', 'https://openbao.lab.davidlarrimore.com')
LAB = 'lab.davidlarrimore.com'
# A lab agent (the homelab's builder or Assistant) has a developer's access to dev apps as itself: a file of its own
# 15-minute dev-only token, which a timer outside the agent replaces (homelab docs/builder-testing-plan.md phase 7).
# The path, never the token, is in the environment. Production, releases and sign-in stay the owner's: magehand
# refuses them early, and authentik and the apps refuse them anyway.
AGENT_TOKEN = os.environ.get('MAGEHAND_AGENT_TOKEN')
# Where *.lab names connect when public DNS can't help (they resolve to 127.0.0.1 publicly): the lab's ingress
# address as seen from an agent's VM. TLS still checks the real host name.
LAB_ADDRESS = os.environ.get('MAGEHAND_LAB_ADDRESS')
# A lab agent's own model key (a file's path, never the key): `run`/`dev` give the app that key and the gateway
# address in place of the app's own key, which an agent can't read. The key has its own budget.
AGENT_LLM_KEY = os.environ.get('MAGEHAND_AGENT_LLM_KEY')
HOME = pathlib.Path.home()
STATE = pathlib.Path(os.environ.get('XDG_STATE_HOME', HOME / '.local/state')) / 'magehand'
CACHE = pathlib.Path(os.environ.get('XDG_CACHE_HOME', HOME / '.cache')) / 'magehand'
KEYCHAIN_SERVICE = 'magehand'
CALLBACK = 'http://localhost:8250/oidc/callback'
PROXY_PORT = int(os.environ.get('MAGEHAND_PROXY_PORT', '8080'))
# Block type -> the Secret its chart hands over (platform/building-blocks/*).
NOT_SET_UP = "this machine isn't set up for the homelab: run `magehand setup`"
# macOS 15+ Local Network privacy: a program that isn't part of macOS gets the permission of the app it runs under
# (iTerm, Terminal, VS Code), and a refused connection fails as "No route to host", which reads like DNS. That goes
# for every Python, Apple's developer-tools one too (magehand#122), so no other interpreter is a way around it.
LOCAL_NETWORK = ("macOS's Local Network privacy is keeping magehand's Python off your home network (Apple's own "
                 "curl gets through)")
LOCAL_NETWORK_PERMISSION = ('allow the app you run magehand in (iTerm, Terminal, VS Code...) in System Settings > '
                            'Privacy & Security > Local Network, then quit and reopen that app, with any background '
                            "session server it left running (iTerm2's iTermServer, tmux; stopping one ends its "
                            "sessions). To check, run the same command in Apple's Terminal")
RESOLVER = pathlib.Path('/etc/resolver') / LAB
SECRET_NAME = {'postgres': '{}-connection', 'redis': '{}-connection', 'llm': '{}-connection', 'secret': '{}',
               'bucket': '{}-connection', 'outbound-mail': '{}-connection'}
# Block types whose values come in a ConfigMap named after the block (nothing secret in them): configMapKeyRef.
CONFIGMAP_BLOCKS = {'mcp'}
# Local object storage for `bucket` blocks: the same Garage the platform runs for `internal`
# buckets (one node, in a container, one bucket and key per block), so code written against it
# works in the cluster. Pinned by digest; Garage's admin API sets it up (the image has no shell).
GARAGE_IMAGE = ('dxflrs/garage:v2.4.1@sha256:'
                '9c96caa2612d3411acc5b0e6701fb238dbfba33e533a6d7d3d811a4b12d0d020')
GARAGE_CONFIG = '''metadata_dir = "/data/meta"
data_dir = "/data/data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "127.0.0.1:3901"
rpc_public_addr = "127.0.0.1:3901"

[s3_api]
s3_region = "garage"
api_bind_addr = "[::]:3900"

[admin]
api_bind_addr = "[::]:3903"
'''
GARAGE_QUOTA = 1_000_000_000   # the platform's per-bucket cap, so a local run hits it too
# A homelab-apps checkout to read instead of GitHub (CI has one; `magehand check --apps-dir`).
APPS_DIR = os.environ.get('MAGEHAND_APPS_DIR')


def die(msg):
    sys.exit(f'magehand: {msg}')


def next_line(step):
    """The last line of a command's human output: the one thing to do next, so neither a person nor an agent
    has to work it out ('nothing' when there is nothing to do). --json carries the same as "next" (null)."""
    return f'next: {step or "nothing"}'


# --- GitHub (read-only: the guide, app manifests, block images) ---------------

def github_token():
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if token:
        return token
    if shutil.which('gh'):
        out = subprocess.run(['gh', 'auth', 'token'], capture_output=True, text=True)  # nosec B603 B607  # gh on PATH, fixed arguments, no shell  # noqa: PLW1510
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    die('no GitHub access: run `gh auth login` (or set GITHUB_TOKEN)')


def github_file(repo, path, required=True, ref='main'):
    """A file on main (or at `ref`), cached for offline use; None if it doesn't exist."""
    if repo == APPS_REPO and APPS_DIR:
        local = pathlib.Path(APPS_DIR) / path
        if local.is_file():
            return local.read_text()
        if required:
            die(f'{local} not found')
        return None
    cached = CACHE / repo / (path if ref == 'main' else f'@{ref}/{path}')
    req = urllib.request.Request(
        f'https://api.github.com/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref)}',
        headers={'Authorization': f'Bearer {github_token()}', 'Accept': 'application/vnd.github.raw',
                 'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'magehand'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310  # fixed https URL
            text = resp.read().decode()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            if required:
                die(f'{repo}: {path} not found at {ref}')
            return None
        text = None
    except OSError:
        text = None
    if text is None:
        if cached.is_file():
            print(f'magehand: GitHub unreachable, using the cached {path}', file=sys.stderr)
            return cached.read_text()
        die(f'cannot read {repo}/{path} from GitHub and nothing is cached')
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_text(text)
    return text


def github_dir(repo, path, ref='main'):
    """Names in a directory on main (or at `ref`) ([] if it doesn't exist)."""
    if repo == APPS_REPO and APPS_DIR:
        local = pathlib.Path(APPS_DIR) / path
        return sorted(child.name for child in local.iterdir()) if local.is_dir() else []
    req = urllib.request.Request(
        f'https://api.github.com/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref)}',
        headers={'Authorization': f'Bearer {github_token()}', 'Accept': 'application/vnd.github+json',
                 'User-Agent': 'magehand'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310  # fixed https URL
            return sorted(item['name'] for item in json.load(resp) if isinstance(item, dict))
    except (urllib.error.HTTPError, OSError, ValueError):
        return []


def github_listing(repo, path, ref='main'):
    """(names, None) in a directory on main through gh, as the rest of status reads GitHub; ([], None) when it
    doesn't exist (HTTP 404); (None, why) when it couldn't be read. github_dir() reports both as empty."""
    code, out, err = gh_probe('api', f'repos/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref)}')
    if code != 0:
        return ([], None) if code is not None and 'HTTP 404' in err else (None, err or 'gh failed')
    try:
        got = json.loads(out or '[]')
    except ValueError:
        return None, 'unreadable answer from GitHub'
    return (sorted(item['name'] for item in got if isinstance(item, dict)), None) if isinstance(got, list) else ([], None)


def registration_lookup(name, path=None):
    """(spec, None) of the app's homelab-apps apps/<name>/app.yaml on main (or `path` there, such as its
    release/app.yaml); (None, None) when it doesn't exist (HTTP 404); (None, why) when it couldn't be read.
    registration() exits on that, which status and check's skippable rules can't afford."""
    path = path or f'apps/{name}/app.yaml'
    if APPS_DIR:
        local = pathlib.Path(APPS_DIR) / path
        if not local.is_file():
            return None, None
        try:
            out = local.read_text()
        except (OSError, UnicodeDecodeError) as error:
            return None, f'cannot read {local} ({error.__class__.__name__})'
    else:
        code, out, err = gh_probe('api', '-H', 'Accept: application/vnd.github.raw',
                                  f'repos/{APPS_REPO}/contents/{path}')
        if code != 0:
            if code is None or 'HTTP 404' not in err:
                return None, err or 'gh failed'
            # GitHub answers 404 for a repo this account can't see, too: "not registered" only if it can
            seen, _, why = gh_probe('api', f'repos/{APPS_REPO}', '--jq', '.full_name')
            return (None, None) if seen == 0 else (None, f'cannot see {APPS_REPO} ({why or "gh failed"})')
    try:
        spec = yaml.safe_load(out) or {}
    except yaml.YAMLError:
        return None, f'{path} is not valid YAML'
    return (spec, None) if isinstance(spec, dict) else (None, f'{path} is not a mapping')


# --- The app ------------------------------------------------------------------

def current_app(root=None):
    """The app this checkout is: its deploy/app.yaml `app:` if it sets one, else the repo's name."""
    if remote_repo(root) is None:
        die(f'not in a checkout of one of {OWNER}\'s repos (origin github.com/{OWNER}/REPO); pass the app name')
    top = checkout_top(root)
    if top and project_kind(top)[0] in ('designer', 'basic'):
        die(f'{not_an_app(top)}: pass an app\'s name to act on one')
    name = checkout_app(root)
    if not name:
        die('this is a platform repo; pass the app name')
    return name


# An app repo with deploy/app.yaml keeps its deployment config there:
# deploy/app.yaml (its block requests) and deploy/base/ (its Kustomize base).
# Merging copies them into homelab-apps apps/<app>/ (homelab app deploy-dev).
DEPLOY = 'deploy'
DEPLOY_DIRS = ('base', 'dev', 'prod')


def deploy_dir(root):
    """root/deploy if the checkout at `root` keeps its deployment config there, else None."""
    path = pathlib.Path(root) / DEPLOY
    return path if (path / 'app.yaml').is_file() else None


def repo_root(name):
    """The top of this git checkout if it is app `name`'s repo, else None."""
    top = checkout_top()
    return top if top and checkout_app() == name else None


class PinnedApp(Exception):
    """The app's deployment is not in homelab-apps: apps/<name>/app.yaml pins a commit of its own repo, and
    this homelab-apps checkout (--apps-dir) has no copy of the manifests to read."""

    def __init__(self, name, pin):
        super().__init__(name)
        self.name, self.pin = name, pin


def pinned_source(spec):
    """The `source: {repo, ref, image}` of a pinned app.yaml (homelab docs/app-deployment.md), or None."""
    source = (spec or {}).get('source')
    return source if isinstance(source, dict) and source.get('ref') else None


def load_app(name, root=None, entry=None):
    """The app's block requests and pod spec: from `root`/deploy/ when that checkout has one, else from
    homelab-apps apps/<name>/. `where` says which. A Railway app (the register's host, hosts.json) has no
    Kubernetes files: its blocks and env come from deploy/app.yaml's env: (load_railway_app)."""
    local = deploy_dir(root) if root else None
    if not has_base(local):  # only then can it be a Railway app's layout: a lab app's base needs no lookup
        entry = entry or host_entry(name)
        if railway_layout(entry, local):
            return load_railway_app(name, local, entry)
    pinned = None
    if local:
        where = DEPLOY
        spec = yaml.safe_load((local / 'app.yaml').read_text()) or {}
        files = [(f'{DEPLOY}/base/{f.name}', f.read_text()) for f in sorted((local / 'base').glob('*.y*ml'))]
    else:
        where = f'homelab-apps apps/{name}'
        spec = registration(name)
        if spec is None:
            die(f'{name} has no deployment yet: no deploy/app.yaml in this checkout and not registered on the platform '
                f'(no homelab-apps apps/{name}/). Write deploy/app.yaml and deploy/base/ (`magehand guide search '
                'deploy`); the platform registers the app by itself when they are merged to main')
        pin = pinned_source(spec)
        if pin:
            if APPS_DIR:  # a homelab-apps checkout holds only the pin; the app repo's build checks the manifests
                raise PinnedApp(name, pin)
            repo = f"{OWNER}/{pin.get('repo') or name}"
            ref = str(pin['ref'])
            where = f'{repo} deploy/ at {ref[:7]}'
            names = [n for n in github_dir(repo, 'deploy/base', ref) if n.endswith(('.yaml', '.yml'))]
            if not names:
                die(f'{name} is pinned to {repo} at {ref[:7]}, which has no deploy/base/*.yaml')
            files = [(f'{DEPLOY}/base/{n}', github_file(repo, f'deploy/base/{n}', ref=ref)) for n in names]
            pinned = pin
        else:
            files = [(f'{where}/base/deployment.yaml', github_file(APPS_REPO, f'apps/{name}/base/deployment.yaml'))]
    found = []
    for path, text in files:
        try:
            found += [(path, d) for d in yaml.safe_load_all(text) if isinstance(d, dict) and d.get('kind') == 'Deployment']
        except yaml.YAMLError as error:
            die(f'{path} is not valid YAML: {str(error).splitlines()[0] if str(error) else error}')
    if not found:
        die(f'{where}/base has no Deployment')
    path, deployment = found[0]
    pod = deployment['spec']['template']['spec']
    return {'name': name, 'spec': spec, 'services': spec.get('services') or {}, 'container': pod['containers'][0],
            'pod': pod, 'where': where, 'deployment_file': path, 'root': local.parent if local else None,
            'pin': pinned, 'selector': ((deployment['spec'].get('selector') or {}).get('matchLabels') or {})}


def app_here(name=None):
    """load_app for `name` (default: this checkout's app), from this checkout's deploy/ when it is that app's repo.
    Commands pass scoped_app()'s answer: a name given here is not checked against the checkout."""
    name = name or current_app()
    return load_app(name, repo_root(name))


def registration(name):
    """The app's spec as deployed (homelab-apps apps/<name>/app.yaml on main), or None if it isn't registered."""
    text = github_file(APPS_REPO, f'apps/{name}/app.yaml', required=False)
    return None if text is None else (yaml.safe_load(text) or {})


def registered_apps():
    """{app: its source repo (None: code kept in homelab-apps)} for every app in homelab-apps apps/: the checkout's
    with --apps-dir, else GitHub's, all read at one commit of main and never from the offline cache (a cached copy
    of one entry could name another repo; magehand#110's review). None when any of it couldn't be read."""
    def source(spec):
        src = spec.get('source') if isinstance(spec, dict) else None
        return src.get('repo') if isinstance(src, dict) else None
    if APPS_DIR:
        found = {}
        for f in sorted(pathlib.Path(APPS_DIR, 'apps').glob('*/app.yaml')):
            try:
                found[f.parent.name] = source(yaml.safe_load(f.read_text()) or {})
            except (OSError, yaml.YAMLError):
                return None
        return found
    code, sha, _ = gh_probe('api', f'repos/{APPS_REPO}/commits/main', '--jq', '.sha')
    sha = (sha or '').strip()
    if code != 0 or not re.fullmatch(r'[0-9a-f]{40}', sha):
        return None
    # The manifests come from the commit's git tree, one complete listing: a 404 for a private repo can mean lost
    # access, so a missing listing or a manifest that can't be read is never "no registration" (magehand#110's review).
    code, out, _ = gh_probe('api', f'repos/{APPS_REPO}/git/trees/{sha}?recursive=1')
    try:
        tree = json.loads(out) if code == 0 else None
    except ValueError:
        tree = None
    if not isinstance(tree, dict) or tree.get('truncated') or not isinstance(tree.get('tree'), list):
        return None
    found = {}
    for item in tree['tree']:
        m = re.fullmatch(r'apps/([^/]+)/app\.yaml', str(item.get('path', '')))
        if not m or item.get('type') != 'blob':
            continue
        code, out, _ = gh_probe('api', f'repos/{APPS_REPO}/git/blobs/{item.get("sha")}')
        try:
            blob = json.loads(out) if code == 0 else None
            text = base64.b64decode(blob['content']).decode() if isinstance(blob, dict) else None
        except (ValueError, KeyError, TypeError):
            text = None
        if text is None:
            return None
        try:
            found[m.group(1)] = source(yaml.safe_load(text) or {})
        except yaml.YAMLError:
            return None
    return found


# --- where an app runs: the lab or Railway ------------------------------------
# The production register (homelab platform/prod-apps/apps.yaml) decides where each app runs; the homelab bot's
# catalog-sync publishes it to homelab-apps as hosts.json, beside catalog.yaml, so magehand and CI read it
# without access to homelab. An app the map doesn't list runs in the lab. No command asks.
HOSTS_FILE = 'hosts.json'
HOSTS = ('lab', 'railway')
HOST_FIELDS = ('repo', 'project', 'domain', 'dev', 'moving_to')
RAILWAY_SEE = 'railway'  # the guide's topic for Railway apps


HOST_ENTRIES = {}  # host_entry's answers for this run: one read of hosts.json per app per command


def host_entry(name):
    """Where app `name` runs, from homelab-apps hosts.json on main (read as catalog.yaml is): {'host': 'lab' or
    'railway', 'repo', 'project', 'domain', 'dev', 'live', 'moving_to', 'listed' (the map names the app),
    'problem' (why the map couldn't be read, else None)}. An app the map doesn't list, a map not published yet
    and a map that can't be read all mean the lab; 'problem' tells the last apart (check reports it). Read once
    per app per run (HOST_ENTRIES): agents call `api` often, and every read counts against GitHub's API budget."""
    if name not in HOST_ENTRIES:
        HOST_ENTRIES[name] = read_host_entry(name)
    return dict(HOST_ENTRIES[name])


def read_host_entry(name):
    entry = {'host': 'lab', 'repo': None, 'project': None, 'domain': None, 'dev': None, 'live': False,
             'moving_to': None, 'listed': False, 'problem': None}
    try:
        text = github_file(APPS_REPO, HOSTS_FILE, required=False)
    except SystemExit as error:  # no GitHub token, or offline with nothing cached
        return dict(entry, problem=str(error.code).replace('magehand: ', ''))
    if not (text or '').strip():
        return entry
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    apps = data.get('apps') if isinstance(data, dict) and data.get('schema') == 1 else None
    if not isinstance(apps, dict):
        return dict(entry, problem=f'{APPS_REPO} {HOSTS_FILE} is not a schema 1 host map')
    found = apps.get(name)
    if found is None:
        return entry
    if not isinstance(found, dict) or found.get('host') not in HOSTS or found.get('moving_to') not in (None,) + HOSTS:
        return dict(entry, problem=f'{APPS_REPO} {HOSTS_FILE}: the entry for {name} is not understood')
    entry.update({key: found.get(key) for key in HOST_FIELDS})
    entry.update(host=found['host'], live=found.get('live') is True, listed=True)
    return entry


SYNC_BRANCH = 'openclaw/sync-catalog'  # where the lab's catalog sync keeps its PR in homelab-apps
REGISTER_LIVE = {}  # register_live's answers for this run: one read of the register per app per command


def register_live(name, entry):
    """`entry` (host_entry's) as the production register has it, when hosts.json says a Railway app is not live
    yet. hosts.json is homelab-apps' copy of the register: the lab's catalog sync publishes it through a PR the
    owner approves, so it lags the register until that PR merges, and an app the owner had switched live read
    "not live yet" for hours (lfg-scout, 2026-12-03). When the register says live, its `live` and its names
    (`domain`, `dev`, `project`: they lag through the same PR) replace the copy's, and 'live_note' says why the
    copy disagrees and what brings it level. When the register can't be read, the copy's answer stands and
    'live_note' says it couldn't be confirmed. Read once per run, so a `status --watch` shows the answer from
    its start. For status, app and api only: `check` and CI read hosts.json alone (they may have no access to
    homelab)."""
    if entry.get('host') != 'railway' or entry.get('live'):
        return entry
    if name not in REGISTER_LIVE:
        REGISTER_LIVE[name] = read_register_live(name)
    found, note = REGISTER_LIVE[name]
    if not found:
        return dict(entry, live_note=note)
    names = {key: found[key] for key in ('domain', 'dev', 'project') if isinstance(found.get(key), str)}
    return dict(entry, **names, live=True, live_note=note)


def read_register_live(name):
    """(the app's register entry, why hosts.json still says not live) when the register says live; (None, None)
    when the register agrees with the copy; (None, why) when it can't be read. GitHub answers 404 for a private
    repo the token can't see, so an absent register is a failed read, never agreement: a failed read never
    reads as "not live" without saying so."""
    unconfirmed = "hosts.json says not live; the register couldn't be read to confirm"
    text, err = file_at(f'{OWNER}/homelab', 'platform/prod-apps/apps.yaml', 'main')
    if err or text is None:
        why = err or 'not found: is gh signed in as someone who can read homelab? `gh auth status`'
        return None, f'{unconfirmed} ({why})'
    try:
        register = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return None, f'{unconfirmed} (platform/prod-apps/apps.yaml is not valid YAML)'
    if not isinstance(register, dict):
        return None, f'{unconfirmed} (platform/prod-apps/apps.yaml is not a map of apps)'
    found = register.get(name)
    if not isinstance(found, dict) or found.get('live') is not True:
        return None, None
    pulls, err = gh_query('api', f'repos/{APPS_REPO}/pulls?head={OWNER}:{SYNC_BRANCH}&state=open')
    number = pulls[0].get('number') if not err and isinstance(pulls, list) and pulls else None
    when = (f'the catalog sync PR {APPS_REPO.split("/")[1]}#{number} merges with the change (the owner approves it)'
            if number else "the lab's catalog sync publishes it" + (f' (could not look for its PR: {err})'
                                                                     if err else ''))
    return found, f'live in the register; homelab-apps hosts.json catches up when {when}'


def on_railway(name):
    """True when app `name` runs on Railway and stays there (the register's host: an app moving to Railway still
    runs in the lab until the move finishes, and one moving to the lab needs the lab's commands to build the
    destination's layout: jobs, icon, fetch zone, buckets)."""
    entry = host_entry(name)
    return entry['host'] == 'railway' and entry.get('moving_to') != 'lab'


def not_on_railway(command, name, why):
    """Exit with one line when `name` runs on Railway, where `command` (a lab feature) doesn't apply."""
    if on_railway(name):
        die(f'`magehand {command}` is not for a Railway app: {name} runs on Railway, where {why} '
            f'(`magehand guide {RAILWAY_SEE}`)')


def has_base(local):
    """True when deploy/ (`local`) has Kubernetes manifests in base/."""
    return bool(local) and any((pathlib.Path(local) / 'base').glob('*.y*ml'))


def railway_layout(entry, local):
    """True when the app's deployment is read as a Railway app's (deploy/app.yaml's env:, no Kubernetes files):
    it runs on Railway, or is moving there and its checkout already has the destination's layout (no base/).
    While it moves either way, the other host's layout is accepted too. Without a checkout's deploy/ (`local`
    None), the register's host alone decides."""
    if not local:
        return entry['host'] == 'railway'
    return railway_layout_with(entry, has_base(local))


def railway_layout_with(entry, base):
    """railway_layout for a deploy/ that has Kubernetes manifests in base/ (`base`) or not, wherever it was read."""
    if entry['host'] == 'railway':
        return not (entry.get('moving_to') == 'lab' and base)
    return entry.get('moving_to') == 'railway' and not base


ENV_VAR = re.compile(r'^[A-Z][A-Z0-9_]*$')


def railway_container_env(spec):
    """deploy/app.yaml's env: as a container's env list, so env_plan, app and check read a Railway app as they
    read a lab one: `from: BLOCK.KEY` maps the block's key, a setting gives its value, and `local:` (a non-secret
    placeholder) stands in for a value only the platform has. A secret without one is the platform's (OpenBao),
    unknown here. Entries that aren't understood are skipped: check reports them."""
    declared = spec.get('env') if isinstance(spec.get('env'), dict) else {}
    services = spec.get('services') if isinstance(spec.get('services'), dict) else {}
    env = []
    for var, item in declared.items():
        if not isinstance(var, str) or not isinstance(item, dict):
            continue
        if 'from' in item:
            block, _, key = str(item['from']).partition('.')
            svc = services.get(block)
            kind = svc.get('type') if isinstance(svc, dict) else None
            secret = SECRET_NAME[kind].format(block) if kind in SECRET_NAME else block
            env.append({'name': var, 'valueFrom': {'secretKeyRef': {'name': secret, 'key': key}}})
        elif 'local' in item:
            env.append({'name': var, 'value': str(item['local'])})
        elif item.get('setting') is True and 'value' in item:
            env.append({'name': var, 'value': str(item['value'])})
        else:  # a secret (or a setting without a value): the platform's, in OpenBao
            env.append({'name': var, 'valueFrom': {'secretKeyRef': {'name': 'openbao', 'key': var}}})
    return env


def load_railway_app(name, local, entry):
    """A Railway app's blocks and env from deploy/app.yaml (app:, services:, env:): from the checkout's deploy/
    (`local`) when it has one, else from the app's repo on main. The same shape as load_app's, with a container
    made from env: (there are no Kubernetes files: Railway runs the Dockerfile), and `host` 'railway'."""
    if local:
        where, root = DEPLOY, pathlib.Path(local).parent
        text = (pathlib.Path(local) / 'app.yaml').read_text()
    else:
        repo = f"{OWNER}/{entry.get('repo') or name}"
        where, root = f'{repo} {DEPLOY}', None
        text = github_file(repo, f'{DEPLOY}/app.yaml', required=False)
        if text is None:
            die(f'{name} runs on Railway, but {repo} has no {DEPLOY}/app.yaml on main: write it (app:, services:, '
                f'env:; `magehand guide {RAILWAY_SEE}`) and merge it')
    try:
        spec = yaml.safe_load(text) or {}
    except yaml.YAMLError as error:
        die(f'{where}/app.yaml is not valid YAML: {str(error).splitlines()[0] if str(error) else error}')
    if not isinstance(spec, dict):
        die(f'{where}/app.yaml must be a mapping (app:, services:, env:)')
    port = 8000  # the port local runs use (Railway sets PORT itself): ui-check.yaml's, as CI's browser check
    try:
        ui = yaml.safe_load((root / 'ui-check.yaml').read_text()) if root else None
    except (OSError, yaml.YAMLError):
        ui = None
    if isinstance(ui, dict) and isinstance(ui.get('port'), int) and not isinstance(ui.get('port'), bool):
        port = ui['port']
    container = {'name': 'app', 'env': railway_container_env(spec), 'ports': [{'containerPort': port}]}
    services = spec.get('services') if isinstance(spec.get('services'), dict) else {}
    return {'name': name, 'spec': spec, 'services': services, 'container': container,
            'pod': {'containers': [container]}, 'where': where, 'deployment_file': f'{DEPLOY}/app.yaml',
            'root': root, 'pin': None, 'selector': {}, 'host': 'railway', 'host_entry': entry}


CHECK_STRICT = False  # cmd_check's --strict, for a rule that couldn't run


def llm_key_state(name, block, deployed):
    """Where block's dev key stands, from the deployed spec (None: not registered): 'unregistered',
    'undeployed' (the block isn't on main yet) or 'deployed' (the key exists or is being created)."""
    if deployed is None:
        return 'unregistered'
    return 'deployed' if ((deployed.get('services') or {}).get(block) or {}).get('type') == 'llm' else 'undeployed'


def no_llm_key(name, block, path, status):
    """Why OpenBao has no dev key at `path`, and what to do instead of borrowing another app's."""
    state = llm_key_state(name, block, registration(name))
    if state == 'unregistered':
        why = (f'{name} isn\'t registered on the platform yet (no homelab-apps apps/{name}/), so it has no dev key. '
               'It registers by itself when deploy/ (app.yaml and base/) is merged to main, within about 5 '
               'minutes. Until then run without the LLM (mock it, as the tests do)')
    elif state == 'undeployed':
        why = (f'block {block} is in deploy/app.yaml but not deployed yet: its key is created when the change is '
               'merged and dev deploys (`magehand app` shows the state). Until then mock the LLM')
    else:
        why = (f'block {block} is deployed, but the key broker hasn\'t created its key yet (about 2 minutes after the '
               'deploy); try again shortly')
    return (f'cannot read {path} (HTTP {status}): {why}. Never use another app\'s key: its budget and models '
            'are that app\'s (`magehand guide local-dev`)')


def git_out(args, root=None):
    """Stdout of `git [-C root] ARGS` (stripped), or None if git fails."""
    cmd = ['git', *(['-C', str(root)] if root else []), *args]
    out = subprocess.run(cmd, capture_output=True, text=True)  # nosec B603 B607  # git on PATH, no shell  # noqa: PLW1510
    return out.stdout.strip() if out.returncode == 0 else None


def remote_repo(root=None):
    """The repo name (no owner, no .git) of the checkout's origin when it is github.com/OWNER/NAME, else None:
    another owner's repo of the same name, a look-alike host or no origin is not one of the homelab's checkouts,
    so it never stands for an app."""
    found = origin_repo(root)
    if not found:
        return None
    owner, name = found.split('/', 1)
    return name if owner.lower() == OWNER.lower() else None


def origin_repo(root):
    """OWNER/NAME of the GitHub repo that the checkout at `root` has as origin, or None (another host, none)."""
    url = git_out(['remote', 'get-url', 'origin'], root)
    # github.com exactly, in each form git accepts: https, ssh:// and scp-style (never a look-alike host or a path)
    m = re.match(r'(?:https://(?:[^@/]+@)?github\.com/|ssh://git@github\.com(?::22)?/|git@github\.com:)'
                 r'([\w.-]+)/([\w.-]+?)(?:\.git)?/?$', url or '')
    return f'{m.group(1)}/{m.group(2)}' if m else None


def checkout_top(root=None):
    """The top directory of the git checkout at `root` (default: here), or None outside one."""
    top = git_out(['rev-parse', '--show-toplevel'], root)
    return pathlib.Path(top) if top else None


def app_override(root):
    """deploy/app.yaml's optional top-level `app:` (a string) in the checkout at `root`, or None. It names
    the app when its repo is named differently (`magehand new REPO --app-name APP`)."""
    local = deploy_dir(root) if root else None
    if not local:
        return None
    try:
        spec = yaml.safe_load((local / 'app.yaml').read_text())
    except (OSError, yaml.YAMLError):
        return None
    value = spec.get('app') if isinstance(spec, dict) else None
    return value if isinstance(value, str) else None


def checkout_app(root=None):
    """The app whose repo this checkout is: deploy/app.yaml's `app:` when it sets a valid one, else the
    repo's name. None outside a git checkout and in the platform repos."""
    repo = remote_repo(root)
    if repo is None or repo in ('homelab', 'homelab-apps'):
        return None
    top = checkout_top(root)
    override = app_override(top) if top else None
    return override if override and APP_NAME.match(override) else repo


def app_checkout(root=None):
    """The app whose code the checkout at `root` (default: here) is, or None: an app repo (ui-check.yaml or
    deploy/app.yaml at its top) whose origin is github.com/OWNER/REPO. Not the platform repos, not any other
    directory."""
    top = checkout_top(root)
    if not top or not is_app_checkout(top):
        return None
    return checkout_app(top)


def app_repo_here():
    """The app whose code this checkout is, or None (app_checkout of the current directory)."""
    return app_checkout()


def scoped_app(command, asked=None, root=None, why='', repo_name=False):
    """The app an app command acts on. In an app's checkout it is that app, and naming another app is refused,
    so nothing run there reaches another app's keys, data, release or deployment (no app bleed). Outside an app
    checkout (a platform repo, any other directory) the app is the one named, or the checkout's own. With
    repo_name, the repo's own name also counts as this checkout (`check` reports a bad deploy/app.yaml `app:`
    on the checkout CI names by its repo)."""
    own = app_checkout(root)
    if own and asked and repo_name and asked == remote_repo(checkout_top(root)):
        return asked
    if own and asked and asked != own:
        die(f'this checkout is {own}\'s code: `magehand {command}` here acts on {own} only, not {asked}'
            + (f' ({why})' if why else '') + f'. Run it in {asked}\'s checkout, or outside any app checkout')
    return own or asked or current_app(root)


def block_of(app, secret_name):
    """(block name, type) whose Secret this is, or (None, None)."""
    for name, svc in app['services'].items():
        kind = (svc or {}).get('type')
        if kind in SECRET_NAME and SECRET_NAME[kind].format(name) == secret_name:
            return name, kind
    return None, None


def configmap_block(app, item):
    """(block, type, key) when env `item` maps a key of a block delivered as a ConfigMap (the mcp block's, named
    after the block), else None."""
    ref = ((item.get('valueFrom') or {}).get('configMapKeyRef')) or {}
    svc = app['services'].get(ref.get('name')) if ref else None
    kind = svc.get('type') if isinstance(svc, dict) else None
    return (ref['name'], kind, ref.get('key')) if kind in CONFIGMAP_BLOCKS else None


def env_plan(app):
    """[(VAR, 'value', text) | (VAR, block, type, key)] from the pod spec."""
    plan = []
    for item in app['container'].get('env') or []:
        if 'value' in item:
            plan.append((item['name'], 'value', str(item['value'])))
            continue
        mapped = configmap_block(app, item)
        if mapped:
            plan.append((item['name'],) + mapped)
            continue
        ref = ((item.get('valueFrom') or {}).get('secretKeyRef')) or {}
        block, kind = block_of(app, ref.get('name'))
        plan.append((item['name'], block, kind, ref.get('key')) if block
                    else (item['name'], 'unknown', ref.get('name') or '?'))
    return plan


def app_port(app):
    for item in app['container'].get('env') or []:
        if item.get('name') == 'PORT' and 'value' in item:
            return int(item['value'])
    ports = app['container'].get('ports') or []
    return int(ports[0]['containerPort']) if ports else 8000


# --- OpenBao (role dev: read-only LiteLLM keys) ---------------------------------

def bao(method, path, token=None, body=None, soft=False):
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['X-Vault-Token'] = token
    req = urllib.request.Request(f'{OPENBAO}/v1/{path}', method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310  # OpenBao URL (https, *.lab)
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as error:
        return error.code, None
    except OSError as error:
        if soft:  # an optional lookup: the caller reports it as unknown
            return 0, None
        die(f'cannot reach {OPENBAO}: ' + (f'{LOCAL_NETWORK}: {LOCAL_NETWORK_PERMISSION}' if local_network_blocked(error)
                                            else NOT_SET_UP))


TOKEN_CHARS = re.compile(r'^[A-Za-z0-9._~+/=-]+$')  # what an OpenBao token is made of
_warned_env = []


SECURITY_LINE_MAX = 4000  # `security -i` splits a longer line and runs its first part: a truncated write


def keychain_add(token, account='openbao-token', what='OpenBao'):
    """Put the token in the macOS Keychain without it ever being an argument: `security -i` reads the
    command from stdin, so `ps` never shows the token."""
    if not TOKEN_CHARS.match(token):
        die(f'{what} returned a token in a form magehand will not store; sign in again: magehand login')
    command = f'add-generic-password -U -s {KEYCHAIN_SERVICE} -a {account} -w {token}\n'
    if len(command) > SECURITY_LINE_MAX:
        raise OSError(f'{what} returned a token too long for the Keychain command; nothing was written')
    subprocess.run(['security', '-i'], input=command, text=True,  # nosec B603 B607  # macOS's security on PATH; the command goes in on stdin, checked above
                   check=True, capture_output=True)


def replace_file(path, text):
    """Replace a file whole, readable only by its owner: several sessions read these, and one must never see half."""
    fd, temp = tempfile.mkstemp(dir=str(path.parent), prefix=f'.{path.name}.')  # created 0600
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(text)
        os.replace(temp, path)
    except BaseException:
        pathlib.Path(temp).unlink(missing_ok=True)
        raise


def secret_put(account, token, what='OpenBao'):
    """Keep a token: the Keychain on macOS, else a file in STATE only its owner can read."""
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.chmod(0o700)  # an older release made it world-readable
    if sys.platform == 'darwin':
        keychain_add(token, account, what)
        return
    if not TOKEN_CHARS.match(token):
        die(f'{what} returned a token in a form magehand will not store; sign in again: magehand login')
    # No credential store in the standard library: a file only its owner can read, never created wider.
    replace_file(STATE / account, token)


def secret_get(account):
    if sys.platform == 'darwin':
        out = subprocess.run(['security', 'find-generic-password', '-s', KEYCHAIN_SERVICE,  # nosec B603 B607  # macOS's security on PATH, no shell  # noqa: PLW1510
                              '-a', account, '-w'], capture_output=True, text=True)
        return out.stdout.strip() if out.returncode == 0 else None
    path = STATE / account
    return path.read_text().strip() if path.is_file() else None


def store_token(token, identity):
    secret_put('openbao-token', token)
    (STATE / 'identity.json').write_text(json.dumps(identity))


def saved_token():
    if os.environ.get('MAGEHAND_BAO_TOKEN'):
        if not _warned_env:  # still honoured (it was released), but a secret in the environment is exposed
            _warned_env.append(True)
            print('magehand: MAGEHAND_BAO_TOKEN is deprecated and will be ignored in 1.0; '
                  'unset it and sign in with `magehand login`', file=sys.stderr)
        return os.environ['MAGEHAND_BAO_TOKEN']
    return secret_get('openbao-token')


SIGNIN_WARN = 600  # seconds: warn when the session has less than this left
NO_EXPIRY = 10 ** 9
UNREACHABLE = -1


def no_answer(status):
    """Whether an HTTP status (0: none at all) says nothing about the sign-in: busy, or not serving for now."""
    return status == 0 or status == 429 or status >= 500


def openbao_busy(status):
    """What an OpenBao that can't answer for now means for a sign-in: nothing a passkey fixes (magehand#125)."""
    state = {503: ', sealed or restarting', 429: ', too many requests'}.get(status, '')
    return f"OpenBao can't check the sign-in right now (HTTP {status}{state}); try again shortly"


def signin_left(token=None, soft=False, problem=None):
    """Seconds left on the OpenBao session, or None when not signed in (no token, or OpenBao refused it). When
    OpenBao can't tell for now (429, 5xx): UNREACHABLE with soft (informational output; then also when nothing
    answers) or with `problem` (a list), which gets why; else exit saying so."""
    token = token or saved_token()
    if not token:
        return None
    status, body = bao('GET', 'auth/token/lookup-self', token, soft=soft)
    if no_answer(status):
        if problem is not None:
            problem.append(openbao_busy(status))
        elif not soft:
            die(openbao_busy(status))
        return UNREACHABLE
    if status != 200:
        return None
    ttl = ((body or {}).get('data') or {}).get('ttl')
    return ttl if isinstance(ttl, int) and ttl > 0 else NO_EXPIRY  # ttl 0: the token never expires


def minutes(seconds):
    if seconds >= NO_EXPIRY:
        return 'no expiry'
    if seconds < 60:
        return 'under 1 min'
    if seconds < 2 * 3600:
        return f'{seconds // 60} min'
    if seconds < 2 * 86400:
        return f'{seconds // 3600} h'
    days, hours = divmod((seconds + 1800) // 3600, 24)  # to the nearest hour: a new week isn't "6 days"
    return f'{days} days' + (f' {hours} h' if hours else '')


RENEW_BELOW = 1800  # seconds: a session with less than this left is renewed (for an hour, up to the role's maximum)
RENEW_FOR = '1h'


def renewed(token, left):
    """Seconds left after renewing a session that is running low (renew-self, as OpenBao's default policy allows),
    for a homelab whose role gives short tokens. OpenBao never renews past the role's maximum: then the time left
    stays what it was. Unchanged when it isn't low or the renewal fails."""
    if left is None or left == UNREACHABLE or left >= RENEW_BELOW or left >= NO_EXPIRY:
        return left
    status, body = bao('POST', 'auth/token/renew-self', token, body={'increment': RENEW_FOR}, soft=True)
    lease = ((body or {}).get('auth') or {}).get('lease_duration')
    return lease if status == 200 and isinstance(lease, int) and lease > left else left


def valid_token():
    """The session token, renewed when it runs low (renewed()). Reports the time left (a warning under 10 minutes);
    an expired session in a terminal offers to sign in again and carries on, otherwise it says how to."""
    token = saved_token()
    left = renewed(token, signin_left(token))
    if left is None and sys.stdin.isatty() and sys.stderr.isatty():
        answer = input('magehand: not signed in, or the session expired. Sign in again now? [Y/n] ').strip().lower()
        if answer in ('', 'y', 'yes'):
            token = cmd_login(None)  # use the fresh token: a stale MAGEHAND_BAO_TOKEN would win in saved_token()
            left = signin_left(token)
    if left is None:
        die('not signed in, or the token expired: run `magehand login`')
    note = f'magehand: signed in, {minutes(left)} left'
    if left < SIGNIN_WARN:
        note += '; `magehand login` renews it before a long task'
    print(note, file=sys.stderr)
    return token


def identity():
    path = STATE / 'identity.json'
    return json.loads(path.read_text()) if path.is_file() else {}


def login_check(a):
    token = saved_token()
    busy = []
    left = renewed(token, signin_left(token, problem=busy)) if token else None
    need = a.min * 60
    ok = left is not None and left >= need
    problem, signed_in = [], []
    api = api_left(problem, signed_in) if left is not None else None
    unavailable = problem[0] if problem else None  # for now: signing in would fix nothing
    until = 0  # how long it keeps renewing itself: what decides whether to ask for a sign-in
    if api is not None:
        # Not read again: the Keychain can find nothing for an instant while another magehand writes (#127).
        until = max(api, (signed_in[0] if signed_in else 0) + API_SESSION_MAX - int(time.time()))
    if a.json:
        known = left if left != UNREACHABLE else None
        print(json.dumps({'signed_in': known is not None, 'seconds_left': known or 0, 'min_minutes': a.min, 'ok': ok,
                          'unavailable': busy[0] if busy else None,
                          'api_signed_in': api is not None, 'api_seconds_left': api or 0,
                          'api_renewable_seconds_left': until, 'api_unavailable': unavailable}))
    elif left is None:
        print('magehand: not signed in: run `magehand login`', file=sys.stderr)
    else:
        if busy:
            print(f'magehand: {busy[0]}', file=sys.stderr)
        else:
            print(f'signed in, {minutes(left)} left'
                  + ('' if ok else f' (less than {a.min} min): run `magehand login`'))
        print('app APIs: ' + (f'signed in, {minutes(until)} left (its token renews itself)'
                              + (f' ({unavailable})' if unavailable else '') if api is not None
                              else f"can't tell right now ({unavailable}); try again shortly" if unavailable
                              else 'signed out (`magehand login`)'), file=sys.stderr)
    sys.exit(0 if ok else 1)


def browser_code(url, path, wait=300):
    """Open `url` in the browser and wait for authentik to send it back to http://localhost:8250`path`: the
    callback's query parameters ({} when it timed out)."""
    params = {}

    class Callback(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != path:
                self.send_response(404)
                self.end_headers()
                return
            params.update(urllib.parse.parse_qsl(parsed.query))
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.end_headers()
            self.wfile.write(b'magehand: signed in. Return to the terminal.')

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(('localhost', 8250), Callback) as server:
        server.timeout = 5
        webbrowser.open(url)
        deadline = time.monotonic() + wait
        while not params and time.monotonic() < deadline:
            server.handle_request()
    return params


def cmd_login(args):
    """Sign in through authentik; returns the new token (kept in the Keychain, never printed)."""
    agent_refuses('login', 'signing in')
    if getattr(args, 'check', False):
        login_check(args)
    as_json = getattr(args, 'json', False)
    status, body = bao('POST', 'auth/oidc/oidc/auth_url', body={'role': 'dev', 'redirect_uri': CALLBACK})
    url = ((body or {}).get('data') or {}).get('auth_url')
    if no_answer(status):
        die(openbao_busy(status))
    if status != 200 or not url:
        die(f'OpenBao gave no login URL (HTTP {status}); is the `dev` OIDC role set up? (scripts/setup-openbao.py)')
    print('Sign in through authentik in your browser (passkey)...', file=sys.stderr)
    params = browser_code(url, '/oidc/callback')
    if 'code' not in params:
        die('sign-in timed out or was refused')
    query = urllib.parse.urlencode({k: params[k] for k in ('state', 'code') if k in params})
    status, body = bao('GET', f'auth/oidc/oidc/callback?{query}')
    if no_answer(status):
        die(openbao_busy(status))
    if status != 200:
        die(f'OpenBao refused the sign-in (HTTP {status})')
    auth = body['auth']
    meta = auth.get('metadata') or {}
    email = meta.get('email') or auth.get('display_name', '').removeprefix('oidc-')
    who = {'email': email, 'uid': auth.get('entity_id', ''), 'username': email.split('@')[0],
           'name': meta.get('name') or email.split('@')[0], 'groups': 'homelab-admins'}
    store_token(auth['client_token'], who)
    lease = auth.get('lease_duration', 3600)
    api_ok, api_note = api_signin()
    if as_json:
        print(json.dumps({'signed_in': True, 'email': email, 'policies': auth.get('policies', []),
                          'seconds_left': lease, 'api': api_ok, 'api_note': api_note}))
    else:
        print(f'Signed in as {email or "?"} (policy {", ".join(auth.get("policies", []))}, {minutes(lease)}).')
        print(f'App APIs (magehand api): {api_note}')
    return auth['client_token']


# --- App APIs (authentik client `magehand`: homelab platform/authentik/blueprints/magehand.yaml) -----------
# `magehand login` signs in to authentik a second time, as magehand's own client, right after the OpenBao
# sign-in (same browser, step-up just done: no second passkey tap). The access token goes to apps as
# `Authorization: Bearer` through their forward auth, which accepts it; the app sees the owner's usual
# X-authentik-* headers. The access token and its two times are one Keychain item, written in one call, so a
# reader needs no lock and can never pair one sign-in's token with another's times.

AUTHENTIK = os.environ.get('MAGEHAND_AUTHENTIK', 'https://auth.davidlarrimore.com')
API_CLIENT = 'magehand'
API_CALLBACK_PATH = '/authentik/callback'
API_CALLBACK = 'http://localhost:8250' + API_CALLBACK_PATH
API_SESSION_MAX = 7 * 86400  # renewed while used, never past a week from sign-in (authentik may end it sooner)
API_RENEW_BELOW = SIGNIN_WARN  # seconds left on the access token below which it is renewed (before any warning)
API_LOCK_WAIT = 20          # seconds to wait for another session's renewal (its request times out after 15)
API_CALLBACK_SIGNATURE = 'X-authentik-auth-callback'
API_SIGNIN_WAIT = 60        # the second sign-in should pass by itself; don't keep the person waiting


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def no_redirect_open(req, timeout=30):
    """urlopen that returns 3xx responses instead of following them (an HTTPError carrying the response)."""
    opener = urllib.request.build_opener(NoRedirect)
    try:
        return opener.open(req, timeout=timeout)  # nosec B310  # https URLs magehand builds
    except urllib.error.HTTPError as error:
        return error


def authentik_token(form):
    """POST to authentik's token endpoint: (status, body)."""
    req = urllib.request.Request(f'{AUTHENTIK}/application/o/token/', method='POST',
                                 data=urllib.parse.urlencode(form).encode(),
                                 headers={'Content-Type': 'application/x-www-form-urlencoded',
                                          'User-Agent': 'magehand'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310  # the homelab's authentik (https)
            return resp.status, json.loads(resp.read() or b'{}')
    except urllib.error.HTTPError as error:
        return error.code, None
    except (OSError, ValueError, http.client.HTTPException):
        return 0, None


API_ITEM = 'api-session'  # 'v1~<signed in at>~<expires at>~<access token>'. Not JSON: a `security -i` line has
                          # SECURITY_LINE_MAX characters, and quoting or base64 would spend that on a JWT.


def api_session():
    """The app-API sign-in, from one read: {'signed_in_at', 'expires_at', 'token'}; {} when there is none."""
    item = secret_get(API_ITEM)
    if item:
        parts = item.split('~', 3)
        if len(parts) != 4 or parts[0] != 'v1' or not (parts[1].isdecimal() and parts[2].isdecimal()):
            return {}
        return {'signed_in_at': int(parts[1]), 'expires_at': int(parts[2]), 'token': parts[3]}
    path = STATE / 'api-session.json'  # 0.62 and older: the times here, the token in an item of its own
    try:
        data = json.loads(path.read_text()) if path.is_file() else {}
    except (OSError, ValueError):
        return {}
    return dict(data, token=secret_get('api-access-token')) if isinstance(data, dict) and data else {}


def api_store(tokens, signed_in_at):
    """Save a sign-in or a renewal (call it holding api_lock). Readers see all of the old one or all of the new:
    the refresh token, which only a lock holder reads, goes first and the session item last."""
    if not tokens.get('access_token') or not tokens.get('refresh_token'):
        return False
    expires = int(time.time()) + int(tokens.get('expires_in') or 3600)
    secret_put('api-refresh-token', tokens['refresh_token'], 'authentik')
    secret_put(API_ITEM, f"v1~{int(signed_in_at)}~{expires}~{tokens['access_token']}", 'authentik')
    with contextlib.suppress(OSError):  # the older format's times: an item that reads as missing mustn't revive them
        (STATE / 'api-session.json').unlink()
    return True


def api_signin():
    """Sign in to authentik as magehand's client (PKCE). (True, note) or (False, why): a failure never fails
    `magehand login`, whose OpenBao session stands on its own."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    state = secrets.token_urlsafe(16)
    url = f'{AUTHENTIK}/application/o/authorize/?' + urllib.parse.urlencode({
        'client_id': API_CLIENT, 'response_type': 'code', 'redirect_uri': API_CALLBACK,
        'scope': 'openid email profile offline_access', 'state': state,
        'code_challenge': challenge, 'code_challenge_method': 'S256'})
    # A known client answers with a redirect into the sign-in flow; an unknown one (a homelab without the
    # client yet) with an error page the browser would sit on. Ask first.
    try:
        probe = no_redirect_open(urllib.request.Request(url, headers={'User-Agent': 'magehand'}), timeout=15)
        known = probe.status in (301, 302, 303, 307, 308)
    except OSError:
        return False, f'not signed in: cannot reach {AUTHENTIK}'
    if not known:
        return False, "not signed in: the homelab has no `magehand` sign-in client yet"
    print('Signing in for app APIs (should pass by itself)...', file=sys.stderr)
    params = browser_code(url, API_CALLBACK_PATH, wait=API_SIGNIN_WAIT)
    if params.get('state') != state or 'code' not in params:
        return False, ('not signed in: ' + (params.get('error_description') or params.get('error')
                                             or 'the browser did not come back') + '; run `magehand login` again')
    status, tokens = authentik_token({'grant_type': 'authorization_code', 'code': params['code'],
                                      'redirect_uri': API_CALLBACK, 'client_id': API_CLIENT,
                                      'code_verifier': verifier})
    if status != 200:
        return False, f'not signed in: authentik refused the token (HTTP {status})'
    with api_lock() as held:  # not while a renewal of the old sign-in is in flight: it would write over this one
        if held is None:
            return False, f"not signed in: {STATE} can't be written; fix that, then run `magehand login` again"
        if not held:
            return False, "not signed in: another magehand holds the sign-in's lock; run `magehand login` again"
        try:
            stored = api_store(tokens or {}, int(time.time()))
        except (OSError, subprocess.SubprocessError) as error:
            return False, f"not signed in: can't save the sign-in ({type(error).__name__})"
        if not stored:
            return False, f'not signed in: authentik returned no refresh token (HTTP {status})'
    return True, 'signed in (1h tokens, renewed while you use it, for up to a week)'


@contextlib.contextmanager
def api_lock():
    """The app-API sign-in's lock, shared by every magehand on the machine: True once held, False when it can't be
    had in API_LOCK_WAIT seconds, None when the state directory can't be written (waiting won't fix that)."""
    try:
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = (STATE / 'api-session.lock').open('a')
    except OSError:
        yield None
        return
    with lock:
        deadline, held = time.monotonic() + API_LOCK_WAIT, False
        while not held:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield held


def agent_token():
    """(token, seconds left) from a lab agent's token file (MAGEHAND_AGENT_TOKEN), read on every call because
    the lab's timer replaces it; (None, 0) when it is missing, unreadable or expired."""
    try:
        doc = json.loads(pathlib.Path(AGENT_TOKEN).read_text())
        token, left = doc['access_token'], int(doc['expires_at']) - int(time.time())
    except (OSError, ValueError, KeyError, TypeError):
        return None, 0
    return (token, left) if isinstance(token, str) and token and left > 0 else (None, 0)


def agent_token_problem():
    """Why there is no agent token, never quoting MAGEHAND_AGENT_TOKEN: it names a file, and a mistake that puts the
    token itself there would otherwise print a credential (#160)."""
    value = AGENT_TOKEN.strip()
    # A JWT (base64url JSON, so 'eyJ', in three parts) or a long opaque string with no path in it.
    if (value.startswith('eyJ') and value.count('.') == 2) or (os.sep not in value and len(value) > 64):
        return ('MAGEHAND_AGENT_TOKEN holds what looks like a token itself: it must name the token file the lab '
                'renews (in an agent\'s VM, /run/homelab-agents/<agent>.json), never the token')
    if not os.path.isfile(value):
        return ("the agent's dev token file (the file MAGEHAND_AGENT_TOKEN names) isn't there: the lab writes it every "
                '5 minutes (homelab-agent-token.timer in its VM); if it stays missing, tell the owner')
    return ("the agent's dev token is unreadable or expired: the lab replaces it every 5 minutes "
            '(homelab-agent-token.timer in its VM); if it stays that way, tell the owner')


def agent_refuses(command, what):
    """An agent's command that is the owner's alone: exit before anything is sent."""
    if AGENT_TOKEN:
        die(f"{command}: {what} is the owner's; a lab agent has a developer's access to dev apps only")


def use_lab_address():
    """With MAGEHAND_LAB_ADDRESS, connect *.lab names to that address (an agent's VM, where they resolve to
    127.0.0.1 publicly). Only the address changes: the request's host name and TLS check stay the real ones."""
    if not LAB_ADDRESS:
        return
    resolve = socket.getaddrinfo

    def lab_getaddrinfo(host, *args, **kwargs):
        if isinstance(host, str) and (host == LAB or host.endswith('.' + LAB)):
            host = LAB_ADDRESS
        return resolve(host, *args, **kwargs)
    socket.getaddrinfo = lab_getaddrinfo


def api_token(renew=True, below=API_RENEW_BELOW, rejected=None, problem=None, signed_in=None):
    """(access token, seconds left) for app APIs, renewed when under `below` seconds are left, or when the saved
    token is `rejected` (authentik deletes access tokens with the browser session they came from, which ends
    within the week), and the week isn't up; (None, 0) when signed out or expired. One process renews at a
    time: a refresh token works once, so a second one waiting for the lock takes the first one's result.
    A renewal that failed for now, while the sign-in itself may be fine, appends why to `problem` (a list).
    `signed_in` (a list) gets when the returned token's sign-in began, from the same read as the token.
    A lab agent's token comes from its file, which the lab renews."""
    if AGENT_TOKEN:
        return agent_token()
    def saved():
        session, now = api_session(), int(time.time())
        expires, started = session.get('expires_at') or 0, session.get('signed_in_at') or 0
        token = session.get('token') if expires > now else None
        dead = bool(rejected) and token == rejected
        # The last renewal must end by the week's end: an access token lasts an hour.
        wanted = renew and (dead or expires - now < below) and now + 3600 <= started + API_SESSION_MAX
        return None if dead else token, expires - now, started, wanted

    def later(why):
        if problem is not None:
            problem.append(why)

    def answer():
        if token and signed_in is not None:
            signed_in[:] = [started]
        return (token, left) if token else (None, 0)

    token, left, started, wanted = saved()
    if token and not wanted:  # reading takes no lock: the token and its times are one item
        return answer()
    # To renew, and when nothing was read: macOS's `security` can find nothing (or crash) for an instant while
    # another process updates the item. Never a mix, but not a sign-out either: wait for the writer, read again.
    with api_lock() as held:
        token, left, started, wanted = saved()  # again: someone may have renewed while this waited
        if held is None and wanted:
            later(f"{STATE} can't be written (fix that)")
        elif held is False and (wanted or not api_session()):
            later(f"can't lock {STATE / 'api-session.lock'} (another magehand is renewing)")
        elif held and wanted:
            refresh = secret_get('api-refresh-token')
            if refresh:
                status, tokens = authentik_token({'grant_type': 'refresh_token', 'refresh_token': refresh,
                                                  'client_id': API_CLIENT})
                if status == 200:
                    try:
                        # authentik may keep the same refresh token (no new one in the answer): then the week it
                        # was issued for is the server's own limit, and the saved one stays in use.
                        if api_store({'refresh_token': refresh, **(tokens or {})}, started):
                            rejected = None
                            token, left, started, wanted = saved()
                    except (OSError, subprocess.SubprocessError) as error:
                        later(f"can't save the renewed sign-in ({type(error).__name__})")
                elif no_answer(status):
                    later(f"authentik can't be reached to renew it ({status or 'no answer'})")
    return answer()


UNVERIFIED = "authentik can't check it right now"


def api_rejected(token):
    """Whether authentik says it no longer knows this access token (it can be gone before its hour is up): None
    when authentik can't be asked, which is neither. False for a lab agent's token (the lab replaces it; the dev
    host decides)."""
    if AGENT_TOKEN:
        return False
    req = urllib.request.Request(f'{AUTHENTIK}/application/o/userinfo/',
                                 headers={'Authorization': f'Bearer {token}', 'User-Agent': 'magehand'})
    try:
        with no_redirect_open(req, timeout=15) as resp:
            return None if no_answer(resp.status) else resp.status == 401
    except (OSError, http.client.HTTPException):
        return None


def api_left(problem=None, signed_in=None):
    """Seconds left on the app-API sign-in (renewing it, and asking authentik whether it still knows the token),
    or None when signed out, or when it can't be renewed for now (then why is appended to `problem`, as it is when
    authentik can't check the token: signed in, as far as anyone knows). `signed_in`: as api_token's."""
    token, left = api_token(problem=problem, signed_in=signed_in)
    rejected = api_rejected(token) if token else False
    if rejected:
        token, left = api_token(rejected=token, problem=problem, signed_in=signed_in)
    elif rejected is None and not problem and problem is not None:
        problem.append(UNVERIFIED)
    return left if token else None


def api_session_token(below=API_RENEW_BELOW, need=0, failed=None):
    """(app-API access token, seconds left), with at least `need` seconds left, or exit saying how to sign in. In
    a terminal it offers to sign in now; that dialogue and the login's output go to stderr, so stdout stays the
    command's result (a token captured by `$(magehand api token)`, a response body, JSON). With `failed` (a list),
    a renewal that failed for now is appended there and (None, 0) returned, for a caller that reports it itself."""
    if AGENT_TOKEN:
        token, left = agent_token()
        if not token:
            die(agent_token_problem())
        if left < need:
            die(f"the agent's dev token has only {minutes(left)} left: the lab replaces it (homelab-agent-token.timer); "
                'try again shortly, and if it stays short, tell the owner')
        return token, left
    problem = []
    token, left = api_token(below=below, problem=problem)
    if (not token or left < need) and problem:  # for now only: a passkey tap would fix nothing
        if failed is not None:
            failed.append(problem[0])
            return None, 0
        die(f'the app-API sign-in can\'t be renewed right now: {problem[0]}. Try again shortly')
    if (not token or left < need) and sys.stdin.isatty() and sys.stderr.isatty():
        why = 'not signed in for app APIs' if not token else (
            f'the app-API sign-in has only {minutes(left)} left and can\'t be renewed')
        print(f'magehand: {why}. Sign in now? [Y/n] ', end='', file=sys.stderr, flush=True)
        if sys.stdin.readline().strip().lower() in ('', 'y', 'yes'):
            with contextlib.redirect_stdout(sys.stderr):
                cmd_login(None)
            token, left = api_token(below=below)
    if not token:
        die('not signed in for app APIs, or the sign-in ended (a week at most): run `magehand login` '
            '(an agent: ask the owner to run it)')
    if left < need:
        die(f'the app-API sign-in has only {minutes(left)} left and can\'t be renewed (the week since '
            'sign-in is nearly up, or authentik refused): run `magehand login` (an agent: ask the owner)')
    if left < SIGNIN_WARN:
        print(f'magehand: app-API token has {minutes(left)} left and '
              + (f"can't be renewed right now ({problem[0]}); it is tried again at the next command" if problem
                 else "can't be renewed; `magehand login` renews it"), file=sys.stderr)
    return token, left


def api_print_token(a):
    """`magehand api token`: the access token on stdout, for your own HTTP client (like `gh auth token`). Only
    the 1-hour access token, renewed first so at least 10 minutes are left; the refresh token never leaves
    the Keychain."""
    token, left = api_session_token(below=SIGNIN_WARN, need=SIGNIN_WARN)
    rejected = api_rejected(token)
    if rejected is None:
        print(f'magehand: {UNVERIFIED}: if an app refuses it, try again shortly', file=sys.stderr)
    if rejected:
        problem = []
        token, left = api_token(below=SIGNIN_WARN, rejected=token, problem=problem)
        if not token and problem:
            die(f'the app-API sign-in can\'t be renewed right now: {problem[0]}. Try again shortly')
        if not token:
            die('authentik ended the app-API sign-in: run `magehand login` (an agent: ask the owner to run it)')
    expires = int(time.time()) + left
    if a.json:
        print(json.dumps({'token': token, 'expires_at': expires, 'seconds_left': left}))
    else:
        print(token)
    reach = 'dev apps only, as the agent' if AGENT_TOKEN else 'every app (dev and production) as you'
    print(f'magehand: app-API token, {minutes(left)} left: works on {reach}; '
          "keep it out of files, logs and commits", file=sys.stderr)


def production_exposure(name):
    """'internal' or 'external' from homelab's production register, or exit when the app isn't in it."""
    text, err = file_at(f'{OWNER}/homelab', 'platform/prod-apps/apps.yaml', 'main')
    if err:
        die(f'cannot read the production register: {err}')
    try:
        entry = (yaml.safe_load(text or '') or {}).get(name)
    except (yaml.YAMLError, AttributeError):
        die('platform/prod-apps/apps.yaml is not valid YAML')
    if not isinstance(entry, dict):
        die(f'{name} is not in production (homelab platform/prod-apps/apps.yaml); drop --prod to call dev')
    return 'external' if entry.get('exposure') == 'external' else 'internal'


def api_base(name, prod, entry=None):
    """The app's base URL: dev's, or production's. A Railway app's (`entry`, its register entry, given only for an
    app read as a Railway app: railway_now) are its register names: dev's, and production's domain once the owner
    has made it live."""
    if entry:
        if not prod:
            return railway_url(entry, 'dev') or die(f'{name} runs on Railway and its register entry has no dev name '
                                                    'yet: tell the owner')
        if not entry.get('live'):
            die(f"{name}'s production isn't live yet (" + (entry.get('live_note') or "the register's live: false "
                'until the owner switches it on') + '): drop --prod to call dev')
        return railway_url(entry, 'domain') or die(f'{name} runs on Railway and its register entry has no domain')
    if not prod:
        return f'https://{name}-dev.{LAB}'
    return f'https://{name}.davidlarrimore.com' if production_exposure(name) == 'external' else f'https://{name}.{LAB}'


SABLIER_PAGE = re.compile(rb'<title>[^<]*sablier', re.I)  # dev's waiting page while the app wakes (a 200)
# A sleeping Railway service's first request can get a 502 at each hop (gate, app, database): Railway doesn't queue
# while it wakes (homelab docs/plans/railway-hosted-apps.md, "Dev"). So a GET is sent again, a few seconds apart,
# and a write is sent only once dev answers its health path.
RAILWAY_WAKE_TRIES = 6
RAILWAY_WAKE_PAUSE = 5  # seconds


def railway_wake(base, headers):
    """GET dev's health path until it answers 2xx (at most RAILWAY_WAKE_TRIES), before a write that must not be sent
    twice. Returns why it is not awake (None when it is): the write is never sent to an app that has not answered."""
    why = None
    for attempt in range(RAILWAY_WAKE_TRIES):
        try:
            status = api_call(base + RAILWAY_HEALTH, 'GET', headers, None)[0]
            why = f'{RAILWAY_HEALTH} answered {status}'
        except OSError as failed:
            status, why = 0, f'{RAILWAY_HEALTH} unreachable: {getattr(failed, "reason", failed)}'
        if 200 <= status < 300:
            return None
        if attempt == 0:
            print(f'magehand: dev is not answering ({why}); waking it...', file=sys.stderr)
        if attempt + 1 < RAILWAY_WAKE_TRIES:
            time.sleep(RAILWAY_WAKE_PAUSE)
    return why


def api_body(data, command='api'):
    if data is None:
        return None
    if data == '@-':
        return sys.stdin.buffer.read()
    if data.startswith('@'):
        try:
            return pathlib.Path(data[1:]).read_bytes()
        except OSError as error:
            usage(command, f'cannot read {data[1:]}: {error.strerror}')
    return data.encode()


def api_call(url, method, headers, body):
    """One request without following redirects: (status, headers, body bytes)."""
    req = urllib.request.Request(url, method=method, headers=headers, data=body)
    resp = no_redirect_open(req, timeout=60)
    with resp:
        return resp.status if hasattr(resp, 'status') else resp.code, dict(resp.headers.items()), resp.read()


def signin_redirect(status, headers):
    """Whether a response is forward auth sending the client to sign in (the token was not accepted)."""
    where = headers.get('Location') or headers.get('location') or ''
    return 300 <= status < 400 and ('/application/o/authorize' in where or 'outpost.goauthentik.io' in where
                                    or where.startswith(AUTHENTIK))


def forward_auth_refused(status, headers):
    """Whether a response looks like forward auth refusing the token: its redirect has an outpost's own callback as
    the redirect_uri. An app could answer the same, so this only ever re-sends a GET or HEAD."""
    try:
        where = urllib.parse.urlsplit(headers.get('Location') or headers.get('location') or '')
        query = urllib.parse.parse_qs(where.query)
        (target,) = query.get('redirect_uri', [''])
        back = urllib.parse.urlsplit(target)
    except ValueError:
        return False
    sign_in = urllib.parse.urlsplit(AUTHENTIK).netloc
    return (300 <= status < 400 and where.netloc == sign_in
            and where.path.rstrip('/') == '/application/o/authorize'
            and back.netloc in (sign_in, f'auth.{LAB}', f'auth-dev.{LAB}')
            and back.path == '/outpost.goauthentik.io/callback'
            and API_CALLBACK_SIGNATURE in urllib.parse.parse_qs(back.query))


def cmd_api(a):
    if a.path == 'token':
        api_print_token(a)
        return
    if not a.path.startswith('/'):
        usage('api', f'PATH starts with /: did you mean /{a.path}?')
    if a.prod:
        agent_refuses('api', 'production (--prod)')
    name = scoped_app('api', a.app_flag, why='it would call that app as you')
    if not APP_NAME.fullmatch(name or ''):  # the name becomes the host: nothing else may reach the URL
        usage('api', f'{name!r} is not an app name (lowercase letters, digits and -)')
    extra = {}
    for item in a.header or []:
        key, sep, value = item.partition(':')
        if not sep or not key.strip():
            usage('api', f'a header is "Name: value", not {item!r}')
        if key.strip().lower() == 'authorization' or key.strip().lower().startswith('x-authentik-'):
            usage('api', f'{key.strip()} is set by the platform from your sign-in; leave it out')
        if key.strip().lower() == 'host':  # Traefik routes by Host: it would reach another app with your token
            usage('api', 'Host is the app\'s own; choose the app with -a and production with --prod')
        extra[key.strip()] = value.strip()
    body = api_body(a.data)
    method = (a.method or ('POST' if body is not None else 'GET')).upper()
    if body is not None and not any(k.lower() == 'content-type' for k in extra):
        try:
            json.loads(body)
            extra['Content-Type'] = 'application/json'
        except ValueError:
            pass
    entry = host_entry(name)
    railway = railway_now(entry, repo_root(name))  # as status and pr watch: an app moving follows its layout
    if railway and a.prod:
        entry = register_live(name, entry)  # the register's live, not hosts.json's copy of it, decides --prod
    base = api_base(name, a.prod, entry if railway else None)
    url = base + a.path
    if urllib.parse.urlsplit(url).netloc != urllib.parse.urlsplit(base).netloc:  # the token goes to the app only
        usage('api', f'{a.path!r} would leave {urllib.parse.urlsplit(base).netloc}')
    if a.prod and method not in ('GET', 'HEAD', 'OPTIONS'):
        print(f'magehand: {method} to production: this changes {name}\'s real data, as you', file=sys.stderr)
    # Cloudflare (public production hosts) refuses Python's default User-Agent with a 403.
    headers = dict({'User-Agent': 'magehand'}, **extra)
    # Apps refuse a write whose Origin isn't their own host (the platform's CSRF rule), and a browser always sends
    # one: send the app's own, as a browser on its page would (magehand#158). A caller's -H Origin wins.
    if method not in ('GET', 'HEAD', 'OPTIONS', 'TRACE') and not any(k.lower() == 'origin' for k in extra):
        where = urllib.parse.urlsplit(url)
        headers['Origin'] = f'{where.scheme}://{where.netloc}'
    failed = []
    # A Railway app's production signs its own users in (Better Auth): the lab's token is never sent there.
    sign_in = not (railway and a.prod)
    token = api_session_token(failed=failed)[0] if sign_in else None
    started = time.monotonic()
    status, got, data, error = 0, {}, b'', None
    if not token and failed:
        error = 'renewal_failed'
        print(f"magehand: the app-API sign-in can't be renewed right now: {failed[0]}. Try again shortly"
              ' (nothing was sent)', file=sys.stderr)
    replayable = method in ('GET', 'HEAD')
    # A write is never sent twice: a redirect can't prove the app didn't run it. So its token is checked first.
    if sign_in and not error and not replayable and api_rejected(token):
        problem = []
        token = api_token(rejected=token, problem=problem)[0]
        if not token:
            error = 'renewal_failed' if problem else 'signed_out'
            print('magehand: ' + (f"the app-API sign-in can't be renewed right now: {problem[0]}. Try again shortly"
                                  if problem else 'authentik ended the app-API sign-in; run `magehand login`')
                  + ' (nothing was sent)', file=sys.stderr)
    if sign_in:
        headers['Authorization'] = f'Bearer {token}'
    retried, wakes = False, 0
    if railway and not a.prod and not replayable and not error:
        why = railway_wake(base, headers)
        if why:
            error = 'asleep'
            print(f'magehand: {name}\'s dev did not wake ({why} after {RAILWAY_WAKE_TRIES} tries); nothing was sent.'
                  ' Try again shortly', file=sys.stderr)
    deadline = time.monotonic() + a.wait  # from here: checking and renewing the token can't wake the app
    while not error or error == 'waking':
        try:
            status, got, data = api_call(url, method, headers, body)
        except OSError as failed:
            on_lab = urllib.parse.urlparse(url).hostname.endswith(LAB)
            why = (f'{LOCAL_NETWORK}: {LOCAL_NETWORK_PERMISSION}' if local_network_blocked(failed)
                   else 'the *.lab names work only on the home network (or its VPN)' if on_lab
                   else str(getattr(failed, 'reason', failed)))
            status, got, data, error = 0, {}, b'', 'unreachable'
            print(f'magehand: cannot reach {url}: {why}', file=sys.stderr)
            break
        if sign_in and replayable and not retried and forward_auth_refused(status, got):
            retried = True
            problem = []
            fresh = api_token(rejected=token, problem=problem)[0]
            if fresh and fresh != token:
                token = fresh
                headers['Authorization'] = f'Bearer {token}'
                deadline = time.monotonic() + a.wait  # the refused request never reached the app to wake it
                continue
            if problem:
                error = 'renewal_failed'
                print(f"magehand: the app-API sign-in can't be renewed right now: {problem[0]}. Try again shortly",
                      file=sys.stderr)
                break
        if railway and not a.prod and replayable and status == 502 and wakes < RAILWAY_WAKE_TRIES:
            if not wakes:
                print(f'magehand: {name}\'s dev was asleep (502); waking it...', file=sys.stderr)
            wakes += 1
            time.sleep(RAILWAY_WAKE_PAUSE)
            continue
        asleep = not a.prod and status == 200 and SABLIER_PAGE.search(data[:4096])
        if not asleep:
            break
        if time.monotonic() >= deadline:
            error = 'asleep'
            print(f'magehand: {name}-dev is still waking after {a.wait}s; try again shortly (or --wait more)',
                  file=sys.stderr)
            break
        if not error:
            print(f'magehand: {name}-dev was asleep; waking it...', file=sys.stderr)
            error = 'waking'
        time.sleep(5)
    if error == 'waking':
        error = None
    if not error and signin_redirect(status, got):
        # Whose refusal it is decides what fixes it (magehand#124): only a token authentik has dropped is a sign-out.
        rejected = AGENT_TOKEN or not sign_in or api_rejected(token)
        error = 'signed_out' if rejected else 'unverified' if rejected is None else 'refused'
        print('magehand: ' + ("the dev host did not accept the agent's token (it sent it to sign in): the agent "
                              'may be out of homelab-agents; tell the owner' if AGENT_TOKEN else
                              'the app did not accept your sign-in (it sent you to sign in); run `magehand login`'
                              if rejected else
                              f'the app did not accept your sign-in, and {UNVERIFIED}: try again shortly'
                              if rejected is None else
                              f"{urllib.parse.urlsplit(url).netloc} did not accept your sign-in, though authentik does: "
                              'try again shortly. If it stays, the host doesn\'t let magehand in, and signing in again '
                              'won\'t change that'), file=sys.stderr)
    elif not error and status == 403 and not data.strip().startswith((b'{', b'[')):
        print(f'magehand: 403 from the platform: your user may not be allowed on {name}'
              + (' (an app admits lab agents on dev only if it lets homelab-agents in)' if AGENT_TOKEN else ''),
              file=sys.stderr)
    ok = not error and 200 <= status < 400
    took = time.monotonic() - started
    if a.json:
        text = data.decode('utf-8', 'replace')
        try:
            parsed = json.loads(text) if text.strip() else None
        except ValueError:
            parsed = text
        keep = ('Content-Type', 'Location', 'Retry-After')
        print(json.dumps({'ok': ok, 'status': status, 'method': method, 'url': url, 'error': error,
                          'headers': {k: v for k, v in got.items() if k.title() in keep},
                          'body': parsed}))
    else:
        print(f'magehand: {method} {url} -> {status or "no answer"} ({took:.1f}s)', file=sys.stderr)
        if data:
            sys.stdout.buffer.write(data)
            if not data.endswith(b'\n') and sys.stdout.isatty():
                sys.stdout.buffer.write(b'\n')
            sys.stdout.flush()
    sys.exit(0 if ok else 1)


# --- db: read an app's database (homelab platform/db-access, homelab#1486) -------------
# Three things put together, all from the sign-in magehand already has: OpenBao makes a login that can only read and
# ends within an hour (homelab#1495), OpenBao keeps the token of the database's Cloudflare tunnel (homelab#1494), and
# cloudflared opens a port on this machine to it. psql is the client. What refuses a write is Postgres (the login has
# no right to one), never a reading of the SQL here.
DB_ROWS = 1000        # rows a query prints unless --limit says otherwise
DB_WAIT = 120         # seconds to wait for a sleeping dev database
DB_PAUSE = 5          # seconds between two tries
DB_GUARD = 90         # seconds a query's psql may take in all; the database stops a statement at 30
DB_NAMES = {'lab': 'app', 'railway': 'railway'}  # what each host's postgres block calls its database
DB_TOOLS = {'psql': 'brew install libpq', 'cloudflared': 'brew install cloudflared'}
DB_BREW = tuple(pathlib.Path(p) for p in ('/opt/homebrew/opt/libpq/bin', '/usr/local/opt/libpq/bin',
                                          '/opt/homebrew/bin', '/usr/local/bin'))
DB_INTS = ('smallint', 'integer', 'bigint', 'oid')
DB_FLOATS = ('real', 'double precision')
DB_SKIP = "n.nspname not in ('pg_catalog', 'information_schema') and n.nspname not like 'pg\\_%'"
DB_NAME_SQL = "case when n.nspname = 'public' then c.relname else n.nspname || '.' || c.relname end"
# No estimate is NULL, never 0: Postgres has none for a view, nor for a table it has not counted yet.
DB_TABLES_SQL = f"""select {DB_NAME_SQL} as name,
  case c.relkind when 'v' then 'view' when 'm' then 'materialized view' when 'f' then 'foreign table'
    else 'table' end as kind,
  case when c.relkind in ('v', 'f') then null when c.reltuples >= 0 then c.reltuples::bigint
    else nullif(pg_stat_get_live_tuples(c.oid), 0) end as estimated_rows
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where c.relkind in ('r', 'p', 'v', 'm', 'f') and not c.relispartition and {DB_SKIP} order by 1"""  # nosec B608  # built from the constants above alone
DB_DESCRIBE_SQL = f"""select a.attname as column, format_type(a.atttypid, a.atttypmod) as type,
  not a.attnotnull as nullable, pg_get_expr(d.adbin, d.adrelid) as default,
  coalesce((select true from pg_index i where i.indrelid = c.oid and i.indisprimary
    and a.attnum = any(i.indkey)), false) as primary_key
from pg_class c join pg_namespace n on n.oid = c.relnamespace
join pg_attribute a on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
left join pg_attrdef d on d.adrelid = c.oid and d.adnum = a.attnum
where c.relkind in ('r', 'p', 'v', 'm', 'f') and {DB_SKIP}
  and {{name}} in ({DB_NAME_SQL}, n.nspname || '.' || c.relname) order by a.attnum"""  # nosec B608  # constants; {name} is filled as a quoted literal
SQL_TOKEN = re.compile(r"""(?P<skip>\s+|--[^\n]*)|(?P<comment>/\*)|(?P<text>
    \b[eE]'(?:[^'\\]|\\.|'')*'|'(?:[^']|'')*'|"(?:[^"]|"")*"|(?P<dollar>\$(?:[^\W\d]\w*)?\$).*?(?P=dollar)|\w+)
    |(?P<end>;)|(?P<other>.)""", re.VERBOSE | re.DOTALL)
SQL_COMMENT = re.compile(r'/\*|\*/')


def one_statement(sql):
    """`sql` without what follows its one statement (semicolons, comments), or a usage error. psql would run several,
    printing one result after another, and takes a leading backslash for a command of its own."""
    at, last, ended = 0, 0, False
    while at < len(sql):
        token = SQL_TOKEN.match(sql, at)
        at = token.end()
        if token['comment']:  # comments nest in Postgres
            depth = 1
            while depth:
                mark = SQL_COMMENT.search(sql, at)
                if not mark:
                    usage('db', 'the SQL has a /* comment that never ends')
                depth, at = depth + (1 if mark[0] == '/*' else -1), mark.end()
        elif token['end']:
            ended = True
        elif not token['skip']:
            if ended:
                usage('db', 'query runs one statement at a time (`magehand db connect` opens psql)')
            if not last and token[0].lower() == 'copy':
                usage('db', 'query prints what a select returns, not COPY: use `select ...` (--json or --limit N for scripts)')
            if token['other'] == '\\' and not last:
                usage('db', "query takes SQL, not psql's backslash commands (`magehand db tables` and "
                            '`describe NAME` list what is there; `connect` opens psql)')
            last = at
    if not last:
        usage('db', 'query needs a statement: magehand db query "select ..."')
    return sql[:last]


def db_tool(name):
    """Where `name` is on this machine, or exit saying how to install it."""
    found = shutil.which(name) or next((str(d / name) for d in DB_BREW if (d / name).is_file()), None)
    if not found:
        die(f"{name} is not installed on this machine: " + (
            "tell the owner (the platform installs it in the agents' VM)" if AGENT_TOKEN else f'`{DB_TOOLS[name]}`'))
    return found


def db_has_postgres(name):
    """Whether app `name` has a postgres block; None when its app.yaml can't be read."""
    try:
        services = load_app(name, repo_root(name))['services']
    except (SystemExit, PinnedApp, OSError, KeyError, yaml.YAMLError):
        return None
    return any((svc or {}).get('type') == 'postgres' for svc in services.values())


def db_token():
    """(an OpenBao token, whether it is this command's own): the owner's session, or for a lab agent one it gets for
    its dev token, which can read dev databases only and is given back afterwards."""
    if not AGENT_TOKEN:
        return valid_token(), False
    status, body = bao('POST', 'auth/agents/login', body={'role': 'db-dev', 'jwt': api_session_token()[0]})
    token = ((body or {}).get('auth') or {}).get('client_token')
    if status != 200 or not token:
        die(f"OpenBao did not accept the agent's dev token (HTTP {status}): the agent may be out of homelab-agents; "
            'tell the owner')
    return token, True


def db_wake(name):
    """Ask a lab app's sleeping dev to start, as opening it in a browser would: its database sleeps with it."""
    try:
        api_call(f'https://{name}-dev.{LAB}/', 'GET',
                 {'User-Agent': 'magehand', 'Authorization': f'Bearer {api_session_token()[0]}'}, None)
    except OSError:
        pass  # the database is asked again either way


def db_login(token, name, env, railway, wait):
    """A read-only login OpenBao makes in the database: its lease. A sleeping dev database can't make one, so dev is
    woken and asked again for `wait` seconds."""
    deadline, told = time.monotonic() + (wait if env == 'dev' else 0), False
    while True:
        status, body = bao('GET', f'database/creds/{env}-{name}-read', token, soft=True)
        data = (body or {}).get('data') or {}
        if status == 200 and data.get('username') and data.get('password'):
            return body
        if status == 403:
            die(f"your sign-in may not read {name}'s {env} database: " + (
                'tell the owner' if AGENT_TOKEN else '`magehand login` picks up new rights; if it stays refused, see')
                + ' (homelab platform/db-access/README.md)')
        if status in (400, 404):
            die(f'OpenBao has no login for {name}\'s {env} database yet: the platform makes a new one within about '
                '10 minutes; if it stays that way, tell the owner (homelab platform/db-access/README.md)')
        if time.monotonic() >= deadline:
            why = f'HTTP {status}' if status else 'no answer in time'
            die(f"{name}'s {env} database gave no login ({why}): " + (
                f'dev is still asleep after {wait}s, or its database is down; open the app and try again '
                '(or --wait more)' if env == 'dev' else 'it is down or can\'t be reached; nothing was read'))
        if not told:
            print(f"magehand: {name}'s dev database is not answering; waking it...", file=sys.stderr)
            told = True
        if not railway:  # on Railway the attempt itself wakes it
            db_wake(name)
        time.sleep(DB_PAUSE)


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


@contextlib.contextmanager
def db_tunnel(host, keys, port):
    """cloudflared holding 127.0.0.1:`port` open to the database behind `host`; gives (process, its log's text)."""
    env = dict({k: v for k, v in os.environ.items() if not k.startswith('TUNNEL_')},
               TUNNEL_SERVICE_TOKEN_ID=keys['client_id'], TUNNEL_SERVICE_TOKEN_SECRET=keys['client_secret'])
    with tempfile.TemporaryFile() as out:
        # A session of its own: Ctrl+C in psql cancels a query and must not close the tunnel under it.
        proc = subprocess.Popen([db_tool('cloudflared'), 'access', 'tcp', '--hostname', host,  # nosec B603  # fixed argv, no shell
                                 '--url', f'127.0.0.1:{port}'], env=env, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=out, start_new_session=True)

        def log():
            return os.pread(out.fileno(), 65536, 0).decode('utf-8', 'replace')
        try:
            deadline = time.monotonic() + 5
            while 'listener' not in log() and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.05)
            if proc.poll() is not None:
                last = (log().strip().splitlines() or ['no message'])[-1]
                die(f'cloudflared could not open 127.0.0.1:{port}: {last}'
                    + ('; choose another --port' if 'in use' in last else ''))
            yield proc, log
        finally:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


@contextlib.contextmanager
def db_open(name, env, wait, port=0):
    """The way to one database for as long as the block runs: {port, user, password, database, sslmode, until, proc,
    log}. The login and the tunnel both end with it."""
    for tool in DB_TOOLS:
        db_tool(tool)  # before a login is made
    entry = host_entry(name)
    if entry.get('problem'):
        die(f'cannot tell where {name} runs: {entry["problem"]}')
    railway = entry['host'] == 'railway'
    token, own = db_token()
    lease = None
    try:
        status, body = bao('GET', f'apps/data/db-access/{env}-{name}', token)
        if status == 404:
            die(f'{name} has no postgres block, so no database to read' if db_has_postgres(name) is False else
                f'{name}\'s {env} database is not open to `magehand db`: the owner adds it (homelab '
                'platform/db-access/README.md, "Adding a database")')
        if status != 200:
            die(f"cannot read the way to {name}'s {env} database (HTTP {status}): "
                + ('tell the owner' if AGENT_TOKEN else '`magehand login` and try again'))
        keys = body['data']['data']
        if not HOSTNAME.match(str(keys.get('hostname'))) or not keys.get('client_id') or not keys.get('client_secret'):
            die(f"OpenBao's entry for the tunnel to {name}'s {env} database is incomplete: tell the owner")
        lease = db_login(token, name, env, railway, wait)
        port = port or free_port()
        with db_tunnel(keys['hostname'], keys, port) as (proc, log):
            yield {'port': port, 'user': lease['data']['username'], 'password': lease['data']['password'],
                   'database': DB_NAMES[entry['host']], 'sslmode': 'require' if railway else 'prefer',
                   'until': time.time() + int(lease.get('lease_duration') or 3600), 'proc': proc, 'log': log}
    finally:
        if lease and lease.get('lease_id'):
            status, _ = bao('POST', 'sys/leases/revoke', token, {'lease_id': lease['lease_id']}, soft=True)
            if status not in (200, 204) and not own:
                print('magehand: the login could not be ended early; it ends by itself within the hour',
                      file=sys.stderr)
        if own:  # and every login it asked for
            bao('POST', 'auth/token/revoke-self', token, {}, soft=True)


def psql_env(way):
    """psql's settings, the password among them, in its environment: never in its arguments. None of the caller's own
    PG* settings, which could point it at another database."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('PG')}
    return dict(env, PGHOST='127.0.0.1', PGPORT=str(way['port']), PGUSER=way['user'], PGPASSWORD=way['password'],
                PGDATABASE=way['database'], PGSSLMODE=way['sslmode'], PGCONNECT_TIMEOUT='20', PGAPPNAME='magehand')


def psql_rows(way, args, limit, text=None):
    """(exit code, header, up to `limit` rows, whether there were more, stderr) of one psql run printing CSV. NULL is
    None. It reads no further than the rows it keeps: the rest stay in the database."""
    null = f'null-{secrets.token_hex(8)}'
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen([db_tool('psql'), '-Xq', '--csv', '-P', f'null={null}', '-v', 'ON_ERROR_STOP=1',  # nosec B603  # fixed argv, no shell
                                 '-v', 'VERBOSITY=verbose', '-v', 'FETCH_COUNT=500', *args], env=psql_env(way),
                                stdin=subprocess.PIPE if text else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=err, encoding='utf-8', errors='replace', start_new_session=True)
        guard = threading.Timer(DB_GUARD, proc.kill)
        guard.start()
        try:
            if text:
                with contextlib.suppress(BrokenPipeError):
                    proc.stdin.write(text)
                    proc.stdin.close()
            csv.field_size_limit(2 ** 31 - 1)  # a cell may hold a whole document; the default stops at 128 KB
            proc.stdout.reconfigure(newline='')  # a carriage return in a value stays one
            reader = csv.reader(proc.stdout)
            header = next(reader, None)
            # One column holding an empty text is a blank line, which csv reads as a row of no cells.
            rows = [[None if cell == null else cell for cell in row or ['']]
                    for row in itertools.islice(reader, limit + 1)]
            more = len(rows) > limit
            if more:
                proc.terminate()
            code = proc.wait()
        finally:
            guard.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        return 0 if more else code, header, rows[:limit], more, os.pread(err.fileno(), 65536, 0).decode('utf-8', 'replace')


def db_error(text, code, way):
    """Why a statement failed, in words that say what to do. psql's text never has the password in it."""
    found = re.search(r'^(?:psql: error: )?(?:.*?: )?(?:ERROR|FATAL):  (?:(\w{5}): )?(.*)', text, re.MULTILINE)
    state, message = (found[1], found[2]) if found else (None, None)
    if state in ('25006', '42501'):
        return f'refused: this login can only read ({message})'
    if state == '57014':
        return 'the statement timed out: the database stops one after 30 seconds. Narrow it (a WHERE, a LIMIT)'
    if code < 0:
        return f'no answer in {DB_GUARD} seconds; stopped'
    if state and state[:2] not in ('57', '08', '28'):
        lines = [line for line in text.splitlines() if line.strip() and not line.startswith(('LOCATION:', 'ERROR:'))]
        return '\n'.join([f'the database says: {message}'] + lines)
    if 'bad handshake' in way['log']():
        return ("the database's tunnel did not let the connection through: its connector is down, or its token was "
                'just replaced. Try again in a minute; if it stays that way, tell the owner '
                '(homelab docs/cloudflare.md)')
    return 'the connection to the database failed' + (f': {message}' if message else '; try again shortly')


def db_run(way, sql, limit, dev=False):
    """(columns, rows, whether there were more) of one statement, or exit saying why it failed."""
    for attempt in range(3):
        code, header, rows, more, err = psql_rows(way, ['-c', sql], limit)
        # psql exits 2 when it has no connection (dev may still be starting). It only reads, so asking again is safe.
        if code != 2 or attempt == 2 or way['proc'].poll() is not None:
            break
        time.sleep(DB_PAUSE if dev else 1)
    if code != 0:
        die(db_error(err, code, way))
    for line in err.splitlines():  # a NOTICE or WARNING
        if not line.startswith('LOCATION:'):
            print(line, file=sys.stderr)
    return header or [], rows, more


def db_types(way, sql, count):
    """The columns' types, from Postgres without running the statement; empty when it can't say (EXPLAIN, SHOW)."""
    code, _, rows, _, _ = psql_rows(way, ['-f', '-'], 5000, text=f'{sql}\n\\gdesc\n')
    return [row[1] for row in rows] if code == 0 and len(rows) == count else [''] * count


def db_value(text, kind):
    """One cell for --json: a number, boolean or JSON value where the column is one, else its text."""
    if text is None:
        return None
    try:
        if kind in DB_INTS:
            return int(text)
        if kind in DB_FLOATS or kind.startswith('numeric'):
            # Always a number, so a column never mixes numbers and text. A numeric keeps the 17 digits a JSON number
            # does (cast it to text in the query for all of them); a whole one keeps every digit.
            number = float(text) if '.' in text or 'e' in text or not text[-1].isdigit() else int(text)
            return number if math.isfinite(number) else text  # JSON has no NaN or Infinity
        if kind == 'boolean':
            return text == 't'
        if kind in ('json', 'jsonb'):
            return json.loads(text)
    except ValueError:
        pass
    return text


def db_unique(columns):
    """Column names for JSON objects: a second `id` becomes `id_2`, so no value is lost."""
    names = []
    for column in columns:
        name, n = column, 1
        while name in names:
            n += 1
            name = f'{column}_{n}'
        names.append(name)
    return names


def db_cell(text):
    """A cell on one line. Control characters are shown, not sent: the text is whatever an app's users typed, and a
    terminal would act on it."""
    if text is None:
        return 'NULL'
    return ''.join(c if c.isprintable() else c.encode('unicode_escape').decode() for c in text)


def db_print(columns, rows):
    table = [[db_cell(cell) for cell in row] for row in [columns, *rows]]
    widths = [max(map(len, column)) for column in zip(*table)]  # noqa: B905  # zip(strict=) needs Python 3.10; magehand supports 3.9
    table.insert(1, ['-' * width for width in widths])
    for row in table:
        print('  '.join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())  # noqa: B905  # zip(strict=) needs Python 3.10; magehand supports 3.9


def db_hold(way, name, env, as_json):
    """Keep the port open for another client until Ctrl+C, or until the login ends."""
    ends = datetime.datetime.fromtimestamp(way['until']).astimezone()
    shown = {'host': '127.0.0.1', 'port': way['port'], 'user': way['user'], 'password': way['password'],
             'database': way['database'], 'sslmode': way['sslmode'], 'ends': ends.isoformat(timespec='seconds')}
    if as_json:
        print(json.dumps({'app': name, 'env': env, **shown}), flush=True)
    else:
        for key, value in shown.items():
            print(f'{key + ":":10} {ends:%H:%M} (the login stops working then)' if key == 'ends'
                  else f'{key + ":":10} {value}')
        sys.stdout.flush()
    print(f"magehand: {name}'s {env} database, read-only. Ctrl+C closes it", file=sys.stderr)
    try:
        while time.time() < way['until']:
            if way['proc'].poll() is not None:
                die('the tunnel closed; run it again')
            time.sleep(1)
    except KeyboardInterrupt:
        print('\nmagehand: closed', file=sys.stderr)
        return
    print('magehand: the login has ended; run it again for a new one', file=sys.stderr)


def db_psql(way):
    """psql in this terminal. Ctrl+C there cancels a query, so it is psql's alone until psql ends."""
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        proc = subprocess.Popen([db_tool('psql')], env=psql_env(way),  # nosec B603  # fixed argv, no shell
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        return proc.wait()
    finally:
        signal.signal(signal.SIGINT, before)


def cmd_db(a):
    action, target = a.action, a.target
    if action == 'query':
        if target is None:
            usage('db', 'query needs a statement: magehand db query "select ..."')
        sql = one_statement(api_body(target, 'db').decode('utf-8', 'replace'))
    elif action == 'describe':
        if not target:
            usage('db', 'describe needs a table or view: magehand db describe NAME (`magehand db tables` lists them)')
        sql = DB_DESCRIBE_SQL.format(name="'" + target.replace("'", "''") + "'")
    elif target is not None:
        usage('db', f'{action} takes no argument ({target!r})')
    else:
        sql = DB_TABLES_SQL
    if a.port is not None and (action != 'connect' or not 0 <= a.port <= 65535):
        usage('db', '--port is for connect, with a port up to 65535 (or none, for any free one)')
    if a.limit < 1:
        usage('db', '--limit is 1 or more')
    if a.json and action == 'connect' and a.port is None:
        usage('db', "connect opens psql, which has no --json; `connect --port --json` prints the port and login")
    if a.prod:
        agent_refuses('db', 'production (--prod)')
    name = scoped_app('db', a.app_flag, why="it would read that app's data")
    if not APP_NAME.fullmatch(name or ''):  # the name becomes a path in OpenBao
        usage('db', f'{name!r} is not an app name (lowercase letters, digits and -)')
    env = 'production' if a.prod else 'dev'

    def stop(number, _frame):  # `kill`, or the terminal's window closed: end the login and the tunnel first
        sys.exit(128 + number)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    with db_open(name, env, a.wait, a.port or 0) as way:
        if action == 'connect':
            if a.port is not None:
                db_hold(way, name, env, a.json)
                return
            print(f"magehand: {name}'s {env} database, read-only, until "
                  f'{datetime.datetime.fromtimestamp(way["until"]):%H:%M}', file=sys.stderr)
            if db_psql(way) != 0:
                sys.exit(1)
            return
        # The app's own schema is never cut short: --limit is for a query's rows.
        columns, rows, more = db_run(way, sql, a.limit if action == 'query' else 5000, dev=not a.prod)
        types = db_types(way, sql, len(columns)) if a.json and columns else []
    if action == 'describe' and not rows:
        die(f"{name}'s {env} database has no table or view {target}: `magehand db tables` lists them")
    if a.json:
        names = db_unique(columns)
        shape = list(zip(names, types))  # noqa: B905  # zip(strict=) needs Python 3.10; magehand supports 3.9
        print(json.dumps({'app': name, 'env': env, 'columns': [{'name': n, 'type': t or None} for n, t in shape],
                          'rows': [{n: db_value(cell, t) for (n, t), cell in zip(shape, row)} for row in rows],  # noqa: B905  # zip(strict=) needs Python 3.10; magehand supports 3.9
                          'row_count': len(rows), 'truncated': more}, indent=1))
    elif columns:
        db_print(columns, rows)
        sys.stdout.flush()  # before the count, also when both go to one file
        print(f'({len(rows)} row{"" if len(rows) == 1 else "s"})', file=sys.stderr)
    else:
        print('magehand: done; the statement returns no rows', file=sys.stderr)
    if action == 'tables' and not rows:
        print(f"magehand: {name}'s {env} database has no tables yet", file=sys.stderr)
    if more:
        print(f'magehand: stopped at {len(rows)} rows; there are more (--limit N prints more)', file=sys.stderr)


# --- mcp: call a dev app's MCP server as a lab agent ------------------------------------
# An app's MCP server (homelab-apps docs/platform/mcp.md) accepts only authentik's tokens for its own provider,
# mcp-<namespace>. A lab agent gets one by token exchange (RFC 8693): its own dev token, posted to authentik's token
# endpoint for that public client, comes back with the provider's issuer and audience, if the provider admits the
# agent (homelab docs/plans/mcp-block.md). The call itself runs on the official SDK's client, in a venv of its own
# (the SDK needs Python 3.10+, magehand runs on 3.9): the token goes to it on stdin, never in argv.
TOKEN_EXCHANGE = 'urn:ietf:params:oauth:grant-type:token-exchange'
MCP_PREFIX = 'mcp-'  # an MCP server's authentik provider and client id: mcp-<namespace>
ACCESS_TOKEN_TYPE = 'urn:ietf:params:oauth:token-type:access_token'
MCP_REQUIREMENTS = pathlib.Path(__file__).with_name('mcp-client-requirements.txt')
MCP_WAIT = 60  # a sleeping dev woke in about 19 s (docs/plans/mcp-block.md, "Proved in step 1")
MCP_SEE_TESTING = 'magehand guide mcp "Testing"'
MCP_CLIENT = r'''
import json
import logging
import socket
import sys
import time


def main():
    req = json.loads(sys.stdin.read())
    logging.getLogger().addHandler(logging.NullHandler())  # the SDK's own log lines: magehand reports instead
    if req.get('lab_address'):  # an agent's VM: *.lab names connect to the lab's address; TLS checks the real name
        resolve, lab = socket.getaddrinfo, req['lab']

        def lab_getaddrinfo(host, *args, **kwargs):
            # anyio hands the name over IDNA-encoded (bytes); TLS still checks the original str name
            name = host.decode('ascii', 'ignore') if isinstance(host, (bytes, bytearray)) else host
            if isinstance(name, str) and (name == lab or name.endswith('.' + lab)):
                host = req['lab_address']
            return resolve(host, *args, **kwargs)
        socket.getaddrinfo = lab_getaddrinfo
    import anyio
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    seen = {}

    async def note(response):
        seen['status'] = response.status_code
        seen['type'] = response.headers.get('content-type', '').split(';')[0].strip().lower()

    def dump(model):
        return model.model_dump(mode='json', by_alias=True, exclude_none=True)

    async def attempt():
        async with httpx2.AsyncClient(headers={'Authorization': 'Bearer ' + req['token'], 'User-Agent': 'magehand'},
                                      timeout=httpx2.Timeout(30, read=req['timeout']),
                                      event_hooks={'response': [note]}) as http:
            async with Client(streamable_http_client(req['url'], http_client=http)) as client:
                seen['ready'] = True  # past the handshake: the server is awake, so a failing call isn't repeated
                if req['op'] == 'tools':
                    tools, cursor = [], None
                    while True:
                        page = await client.list_tools(cursor=cursor)
                        tools += [dump(tool) for tool in page.tools]
                        cursor = page.next_cursor
                        if not cursor:
                            return {'tools': tools}
                return {'result': dump(await client.call_tool(req['tool'], req['args']))}

    deadline, told = time.monotonic() + req['wait'], False
    while True:
        seen.clear()
        try:
            print(json.dumps(anyio.run(attempt)))
            return 0
        except Exception as error:  # every failure goes back to magehand as JSON
            # Sablier's waiting page (200 text/html; MCP answers JSON or an event stream) or a pod still starting.
            # Only `tools` (read-only) retries once the server has answered the handshake.
            waking = ((seen.get('type') == 'text/html' or seen.get('status') in (502, 503, 504))
                      and (req['op'] == 'tools' or not seen.get('ready')))
            if waking and time.monotonic() < deadline:
                if not told:
                    print(f"magehand: the app is waking up; trying again for up to {req['wait']}s", file=sys.stderr,
                          flush=True)
                    told = True
                time.sleep(3)
                continue
            pending, leaves = [error], []
            while pending:
                e = pending.pop()
                inner = getattr(e, 'exceptions', None)
                pending += list(inner or ())
                leaves += [] if inner else [e]
            html = seen.get('type') == 'text/html'
            print(json.dumps({'error': 'asleep' if html else 'unavailable' if waking
                              else 'refused' if seen.get('status') in (401, 403) else 'failed',
                              'status': seen.get('status'), 'content_type': seen.get('type'),
                              'detail': '; '.join(f'{type(e).__name__}: {e}' for e in leaves)[:500]}))
            return 1


sys.exit(main())
'''


def locked_venv(req, root, what, minimum=(3, 10)):
    """A venv in the cache holding `req`'s hash-locked requirements (one per requirements file), made with uv or a
    Python on PATH that is at least `minimum` (what the pins need); exits saying how to get one when there is neither."""
    venv = CACHE / root / hashlib.sha256(req.read_bytes()).hexdigest()[:16]
    if (venv / '.complete').is_file():
        return venv
    maker = venv_maker(minimum)
    if maker is None:
        die(f'{what} needs Python {".".join(map(str, minimum))} or newer: `brew install uv` (magehand makes its venv with it)')
    print(f'magehand: installing {what} (hash-locked, once)', file=sys.stderr)
    shutil.rmtree(venv, ignore_errors=True)
    steps = ([['uv', 'venv', '-q', '--python', '3.12', str(venv)],
              ['uv', 'pip', 'install', '-q', '--python', str(venv / 'bin' / 'python'), '--require-hashes', '--no-deps',
               '-r', str(req)]] if maker == 'uv' else
             [[maker, '-m', 'venv', str(venv)],
              [str(venv / 'bin' / 'pip'), 'install', '-q', '--require-hashes', '--no-deps', '-r', str(req)]])
    for step in steps:
        if run_to(step, sys.stderr) != 0:
            shutil.rmtree(venv, ignore_errors=True)
            die(f'could not install {what} ({" ".join(step[:3])} failed)')
    (venv / '.complete').write_text('')
    return venv


def mcp_exchange(client_id, subject):
    """(access token, None) for the MCP provider `client_id`, exchanged from `subject` (RFC 8693), or (None, why)."""
    form = {'grant_type': TOKEN_EXCHANGE, 'client_id': client_id, 'subject_token': subject,
            'subject_token_type': ACCESS_TOKEN_TYPE}
    req = urllib.request.Request(f'{AUTHENTIK}/application/o/token/', method='POST',
                                 data=urllib.parse.urlencode(form).encode(),
                                 headers={'Content-Type': 'application/x-www-form-urlencoded', 'User-Agent': 'magehand'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310  # the homelab's authentik (https)
            body = json.loads(resp.read() or b'{}')
    except urllib.error.HTTPError as error:
        try:
            refusal = json.loads(error.read() or b'{}')
        except ValueError:
            refusal = {}
        code = refusal.get('error') if isinstance(refusal, dict) else None
        if code == 'invalid_client':
            return None, (f'authentik has no MCP sign-in {client_id}: the app\'s dev doesn\'t serve MCP (no `mcp` '
                          'block deployed yet; the platform adds the sign-in within minutes of the deploy)')
        if code == 'invalid_grant':
            return None, (f'authentik refused to exchange the agent\'s token at {client_id} (invalid_grant): the '
                          'agent may not sign in there, or its token just expired; if it persists, tell the owner')
        return None, f'authentik refused the token exchange at {client_id} (HTTP {error.code}' + (
            f', {code})' if code else ')')
    except (OSError, ValueError, http.client.HTTPException) as error:
        return None, f'authentik ({AUTHENTIK}) could not be reached: {getattr(error, "reason", error)}'
    token = body.get('access_token') if isinstance(body, dict) else None
    return (token, None) if isinstance(token, str) and token else (None, 'authentik answered without an access token')


def mcp_arguments(text):
    """The tool's arguments: a JSON object (text, @FILE or @- for stdin), {} when none."""
    if text is None:
        return {}
    raw = api_body(text, 'mcp')
    try:
        value = json.loads(raw or b'{}')
    except ValueError as error:
        usage('mcp', f'ARGS is a JSON object, e.g. \'{{"query": "lamp"}}\' ({error})')
    if not isinstance(value, dict):
        usage('mcp', 'ARGS is a JSON object of the tool\'s arguments, e.g. \'{"query": "lamp"}\'')
    return value


def mcp_failed(a, name, url, kind, why):
    """Report a call that didn't happen (--json: a JSON object on stdout) and exit 1."""
    if a.json:
        print(json.dumps({'app': name, 'url': url, 'ok': False, 'error': kind, 'detail': why}))
        sys.exit(1)
    die(why)


def cmd_mcp(a):
    if a.action == 'tools' and (a.tool or a.arguments):
        usage('mcp', 'tools takes no TOOL or ARGS: magehand mcp tools')
    if a.action == 'call' and not a.tool:
        usage('mcp', 'call needs the tool: magehand mcp call TOOL [ARGS]')
    if a.wait < 0:
        usage('mcp', '--wait is seconds, 0 or more')
    arguments = mcp_arguments(a.arguments) if a.action == 'call' else {}
    if not AGENT_TOKEN:
        die('magehand mcp calls a dev MCP server as a lab agent (MAGEHAND_AGENT_TOKEN); you call one through '
            "Claude Code's /mcp with the server in .mcp.json (`magehand guide mcp Connecting`)")
    name = scoped_app('mcp', a.app_flag, why='it would call that app\'s MCP server')
    if not APP_NAME.fullmatch(name or ''):  # the name becomes the host: nothing else may get the token
        usage('mcp', f'{name!r} is not an app name (lowercase letters, digits and -)')
    if host_entry(name).get('host') == 'railway':
        die(f'{name} runs on Railway, which serves no MCP: an MCP server is home-network only (the lab)')
    url, client_id = f'https://{name}-dev.{LAB}/mcp', f'{MCP_PREFIX}{name}-dev'
    subject, _ = agent_token()
    if not subject:
        die(agent_token_problem())
    token, why = mcp_exchange(client_id, subject)
    if not token:
        mcp_failed(a, name, url, 'exchange', why)
    with setup_lock():  # one install at a time
        python = locked_venv(MCP_REQUIREMENTS, 'mcp-client', 'the MCP SDK') / 'bin' / 'python'
    request = {'url': url, 'token': token, 'op': a.action, 'tool': a.tool, 'args': arguments, 'wait': a.wait,
               'timeout': 120, 'lab': LAB, 'lab_address': LAB_ADDRESS}
    try:
        # the cache venv's own python (hash-locked) running this module's constant script; no shell
        done = subprocess.run([str(python), '-I', '-c', MCP_CLIENT], input=json.dumps(request), text=True,  # nosec B603  # the cache venv's Python, our constant script, no shell
                              stdout=subprocess.PIPE, timeout=a.wait + 300, check=False)
    except subprocess.TimeoutExpired:
        mcp_failed(a, name, url, 'timeout', f'{url} did not answer within {a.wait + 300}s')
    try:
        out = json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        out = {'error': 'failed', 'detail': f'the SDK client exited {done.returncode} without a result'}
    if 'error' in out:
        kind, detail = out['error'], out.get('detail') or ''
        why = {'asleep': f'{name}\'s dev answered with its waiting page for {a.wait}s: it didn\'t wake up '
                         '(`magehand status` shows its deploy); try again with a longer --wait',
               'unavailable': f'{url} answered HTTP {out.get("status")} for {a.wait}s: nothing listens on the mcp '
                              'port on all addresses (uvicorn --host 0.0.0.0), or the pod isn\'t up (`magehand '
                              'status`)',
               'refused': f'{url} refused the exchanged token (HTTP {out.get("status")}): the server can\'t read its '
                          'sign-in keys (its log says "MCP sign-in keys unreachable"), or its token check disagrees '
                          f'with {client_id} (is it built from the guide\'s verifier? {MCP_SEE_TESTING})'}.get(kind) or (
            f'{url}: HTTP {out.get("status")} {out.get("content_type") or ""}: {detail}' if out.get('status')
            and out.get('status') >= 400 else f'{url}: {detail}')
        mcp_failed(a, name, url, kind, why)
    if a.action == 'tools':
        if a.json:
            print(json.dumps({'app': name, 'url': url, 'ok': True, 'tools': out['tools']}))
            return
        if not out['tools']:
            print(f'magehand: {name}\'s dev MCP server lists no tools', file=sys.stderr)
        width = max([len(t.get('name', '')) for t in out['tools']] + [0])
        for tool in out['tools']:
            summary = (tool.get('description') or '').strip().splitlines()
            print(f'{tool.get("name", "?"):{width}}  {summary[0] if summary else ""}'.rstrip())
        return
    result = out['result']
    failed = bool(result.get('isError'))
    if a.json:
        print(json.dumps({'app': name, 'url': url, 'ok': not failed, 'tool': a.tool, 'result': result}))
        sys.exit(1 if failed else 0)
    for item in result.get('content') or []:
        print(item.get('text') if item.get('type') == 'text' else json.dumps(item))
    if not result.get('content') and 'structuredContent' in result:
        print(json.dumps(result['structuredContent'], indent=1))
    if failed:
        print(f'magehand: {a.tool} returned an error (isError): its text is above', file=sys.stderr)
    sys.exit(1 if failed else 0)


# --- guide and app --------------------------------------------------------------

STOP_WORDS = {'the', 'and', 'for', 'how', 'can', 'what', 'with', 'app', 'apps', 'does', 'into', 'from', 'this',
              'that', 'use', 'get', 'add', 'make', 'need', 'want', 'should', 'when', 'why', 'are', 'not', 'you'}


def sections(text):
    """[(heading, body)] of a Markdown page, split at its ## and ### headings (the intro is ""). A heading inside
    a fenced code block is an example's text, not the page's: the development model's Spec section shows a spec's
    own "## Spec", which used to cut that section off before its sizing rule (homelab#754)."""
    out, heading, lines, fence = [], '', [], None
    for line in text.splitlines():
        marker = re.match(r'\s*(`{3,}|~{3,})', line)
        if marker and (fence is None or marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence)):
            fence = marker.group(1) if fence is None else None
        if fence is None and not marker and re.match(r'#{2,3} ', line):
            out.append((heading, '\n'.join(lines).strip()))
            heading, lines = line.lstrip('#').strip(), []
        else:
            lines.append(line)
    out.append((heading, '\n'.join(lines).strip()))
    return [(h, b) for h, b in out if b]


def search_sections(pages, query, limit=3):
    """The best-matching sections [(score, page, heading, body)] for a free-text query."""
    terms = [t for t in re.findall(r'[a-z0-9_]+', query.lower()) if len(t) > 2 and t not in STOP_WORDS]
    scored = []
    for page, text in pages.items():
        for heading, body in sections(text):
            head, low = heading.lower(), body.lower()
            hits = [t for t in terms if t in head or t in low]
            if hits:
                score = len(hits) * 10 + sum(3 * head.count(t) + min(low.count(t), 5) for t in hits)
                scored.append((score, page, heading, body))
    return sorted(scored, key=lambda s: -s[0])[:limit]


def guide_pages(topics):
    return {t: github_file(APPS_REPO, f'docs/platform/{t}.md') for t in topics}


def cmd_guide(a):
    args = ([a.topic] if a.topic else []) + a.rest
    if args and args[0] == 'catalog':  # needs no list of pages, which has no offline copy; the catalog has one (#134)
        print(github_file(APPS_REPO, 'catalog.yaml'))
        return
    topics = [n[:-3] for n in github_dir(APPS_REPO, 'docs/platform') if n.endswith('.md')]
    if not topics:
        die(f'cannot read {APPS_REPO} docs/platform/; check your GitHub access with `magehand doctor`')
    topic = args[0] if args else 'README'
    if topic == 'search':
        if len(args) < 2:
            usage('guide', 'search needs words, e.g. magehand guide search web search')
        hits = search_sections(guide_pages(topics), ' '.join(args[1:]))
        if not hits:
            die('nothing in the guide matches; try other words, `magehand guide` for the topics, or ask the owner '
                '(and say in your PR what you looked for)')
        for _, page, heading, body in hits:
            print(f'=== {page}' + (f', "{heading}"' if heading else '') + ' ===')
            lines = body.splitlines()
            print('\n'.join(lines[:60]) + (f'\n[... {len(lines) - 60} more lines: magehand guide {page} '
                                             f'"{heading}"]' if len(lines) > 60 else ''))
            print()
        return
    if topic not in topics:
        close = difflib.get_close_matches(topic, topics + ['catalog', 'search'], n=1)
        usage('guide', f'no topic {topic!r}' + (f"; did you mean '{close[0]}'?" if close else '')
              + f' (topics: {", ".join(topics)}, catalog; or: magehand guide search WORDS)')
    text = github_file(APPS_REPO, f'docs/platform/{topic}.md')
    if len(args) > 1:  # one section: magehand guide blocks "Web search"
        want = ' '.join(args[1:]).lower()
        found = [(h, b) for h, b in sections(text) if h.lower() == want] or \
                [(h, b) for h, b in sections(text) if want in h.lower()]
        if not found:
            die(f'no section {want!r} in {topic}; sections: {", ".join(h for h, _ in sections(text) if h)}')
        print(f'## {found[0][0]}\n\n{found[0][1]}')
        return
    print(text)
    if not args:
        print(f'\nMore: magehand guide <topic> ["section"]  ({", ".join(t for t in topics if t != "README")}, '
              'catalog), or magehand guide search WORDS')


def cmd_app(a):
    app = app_here(scoped_app('app', a.app_flag or a.app))
    if app.get('host') == 'railway':
        return railway_app_view(app, a.json)
    name = app['name']
    source = (app['spec'].get('source') or {}).get('repo') or (remote_repo(app['root']) if app['root'] else None)
    deployed = registration(name) if app['root'] else app['spec']
    keys = {block: llm_key_state(name, block, deployed)
            for block, svc in app['services'].items() if (svc or {}).get('type') == 'llm'}
    left = None if install_method() == 'managed' else signin_left(soft=True)
    step = ('merge deploy/ (app.yaml, base/, dev/) to main; the platform then registers the app '
            '(`magehand status` follows it)' if deployed is None else None)
    if a.json:
        env = []
        for entry in env_plan(app):
            if entry[1] == 'value':
                env.append({'name': entry[0], 'value': entry[2]})
            elif entry[1] == 'unknown':
                env.append({'name': entry[0], 'secret': entry[2]})
            else:
                env.append({'name': entry[0], 'block': entry[1], 'type': entry[2], 'key': entry[3]})
        print(json.dumps({'name': name, 'code': f'davidlarrimore/{source}' if source or app['root'] else f'homelab-apps apps/{name}/image',
                          'deployment': app['where'], 'dev_url': f'https://{name}-dev.{LAB}',
                          'port': app_port(app), 'registered': deployed is not None, 'blocks': app['services'],
                          'fetch_zone': fetch_zone_summary(app, deployed),
                          'llm_keys': keys, 'env': env,
                          'signin_seconds_left': left if left != UNREACHABLE else None, 'next': step}, indent=1))
        return
    deployment = ('deploy/ in this repo (merging copies it to homelab-apps apps/%s)' % name if app['root']
                  else app['where'])
    print(f'{name}  (code: {"davidlarrimore/" + source if source else "homelab-apps apps/" + name + "/image"};'
          f' deployment: {deployment})')
    print(f'  dev:      https://{name}-dev.{LAB}')
    if install_method() == 'managed':
        pass  # the agents' VM: no sign-in to report, and nothing it does needs one
    elif left == UNREACHABLE:
        print(f'  sign-in:  unknown ({OPENBAO} can\'t be asked right now)')
    elif left is None:
        print('  sign-in:  not signed in (`magehand login`; run needs it for LLM keys)')
    else:
        print(f'  sign-in:  {minutes(left)} left' + ('  (`magehand login` renews it)' if left < SIGNIN_WARN else ''))
    if deployed is None:
        print(f'  not registered yet (no homelab-apps apps/{name}/): no dev deploy and no LLM key until deploy/ '
              'is merged to main (the platform then registers it, within about 5 minutes)')
    for preview in github_dir(APPS_REPO, f'previews/{name}'):
        if preview.endswith('.yaml'):
            print(f'  preview:  https://{name}-dev-{preview[:-5]}.{LAB}')
    print('Blocks (app.yaml services:):')
    if not app['services']:
        print('  none; request one in ' + ('deploy/app.yaml' if app['root'] else 'homelab-apps apps/%s/app.yaml' % name)
              + ' (`magehand guide blocks`)')
    for block, svc in app['services'].items():
        opts = ', '.join(f'{k}={v}' for k, v in (svc or {}).items() if k != 'type')
        state = {'undeployed': '  not deployed yet: no key until merged', 'unregistered': '  no key: app not registered'}
        print(f'  {block}: {(svc or {}).get("type")}{"  (" + opts + ")" if opts else ""}{state.get(keys.get(block), "")}')
        if (svc or {}).get('type') == 'bucket':
            for line in bucket_summary(name, block, svc):
                print('      ' + line)
    zone = fetch_zone_summary(app, deployed)
    if zone:
        print(f"Fetch zone (`magehand guide fetch`): {zone['namespace']} (production {zone['prod_namespace']}), "
              f"queue: redis{'' if zone['deployed'] else '  not deployed yet: merge deploy/'}")
    print(f'Env (the pod spec; locally: magehand run, app port {app_port(app)}):')
    for entry in env_plan(app):
        if entry[1] == 'value':
            print(f'  {entry[0]} = {entry[2]}')
        elif entry[1] == 'unknown':
            print(f'  {entry[0]} <- Secret {entry[2]} (not a block; magehand run leaves it unset)')
        else:
            print(f'  {entry[0]} <- block {entry[1]} ({entry[2]}) key {entry[3]}')
    print(next_line(step))


# --- status: where a merge to main has got to ---------------------------------------
# Everything comes from GitHub through gh (read-only), following the platform's own rules (homelab
# `homelab app deploy-dev` / `deploy-prod`): the image is the Build workflow's pull_request or
# workflow_dispatch run for main's commit (or for the merged PR's head when it has main's exact tree: a
# push to main only runs the security scan); dev's deploy PR is deploy-dev/<app> marked with the commit;
# prod follows the owner's latest published vX.Y.Z release and its deploy-prod/<app> PR.

BUILD_WORKFLOW = '.github/workflows/build.yaml'
BUILD_EVENTS = ('pull_request', 'workflow_dispatch')
RELEASE_TAG = re.compile(r'^v\d+(\.\d+){0,2}$')
DEPLOY_MARK = re.compile(r'<!-- homelab deploy-dev (\w+) (\S+)')
PROD_TITLE = re.compile(r': release (\S+) to production$')
STATUS_MARK = {'ok': '✓', 'pending': '…', 'failed': '✗', 'unknown': '?', 'error': '!'}


def gh_query(*args):
    """(parsed JSON, None) of `gh ARGS`, or (None, why) when gh fails (no access, rate limit, offline): a failed
    query is not an empty result."""
    code, out, err = gh_probe(*args)
    if code != 0:
        return None, err or 'gh failed'
    try:
        return json.loads(out), None
    except ValueError:
        return None, 'gh returned something that is not JSON'


def clock(stamp):
    """HH:MMZ of an ISO-8601 UTC time from GitHub."""
    return (stamp or '')[11:16] + 'Z'


def seconds_between(start, end):
    fmt = '%Y-%m-%dT%H:%M:%SZ'
    try:
        return int((datetime.datetime.strptime(end, fmt) - datetime.datetime.strptime(start, fmt)).total_seconds())
    except (TypeError, ValueError):
        return None


def query_error(stage, what, why):
    return {'stage': stage, 'state': 'error',
            'text': f'could not read {what}: {why} (`gh auth status`; is this one of your repos?)'}


def build_stage(runs, head):
    """The image build of `head`, from the app repo's Build runs (API workflow_runs; those for main's commit
    and for the merged PR's head with main's tree). Mirrors the controller: any success is built, else a
    running one is building, else the newest failed one failed."""
    builds = [r for r in runs if r.get('path') == BUILD_WORKFLOW and r.get('event') in BUILD_EVENTS]
    newest = lambda rs: max(rs, key=lambda r: r.get('created_at') or '', default=None)  # noqa: E731
    done = newest([r for r in builds if r.get('status') == 'completed' and r.get('conclusion') == 'success'])
    if done:
        took = seconds_between(done.get('run_started_at') or done.get('created_at'), done.get('updated_at'))
        span = f' {took // 60}m{took % 60:02d}s' if took is not None else ''
        why = ('built for the PR, reused: main has its exact tree' if done['event'] == 'pull_request'
               else 'built by a dispatched build of main')
        return {'stage': 'build', 'state': 'ok', 'text': f'image built{span} ({why})'}
    running = newest([r for r in builds if r.get('status') != 'completed'])
    if running:
        return {'stage': 'build', 'state': 'pending', 'text': f'building: {running.get("html_url", "")}'}
    failed = newest(builds)
    if failed:
        return {'stage': 'build', 'state': 'failed',
                'text': f'the image build of {head[:7]} failed ({failed["event"]}): {failed.get("html_url", "")}'}
    return {'stage': 'build', 'state': 'pending',
            'text': f'no image build of {head[:7]} yet (the platform starts one when no PR build has main\'s tree)'}


def failing_checks(rollup):
    """Names of the finished entries of a PR's statusCheckRollup that aren't a pass (not_green_checks without
    the result): CheckRuns (conclusion, name) and StatusContexts (state, context) both appear in it."""
    return [entry.rsplit(' (', 1)[0] for entry in not_green_checks(rollup)]


# A finished check is a pass only with one of these conclusions (GitHub's CheckConclusionState): anything
# else, ACTION_REQUIRED and STALE included, or one GitHub adds later, is not green.
GREEN_CONCLUSIONS = ('SUCCESS', 'NEUTRAL', 'SKIPPED')


def latest_checks(rollup):
    """A PR's statusCheckRollup with only the latest run of each check, as `gh pr checks` shows it (#161). The
    rollup keeps every run on the head: a run a newer one superseded (cancelled when a draft was readied, or re-run)
    is history, not the check's result. A check is its workflow and name (a StatusContext: its context); the latest
    is the one started last, and one not started yet (no time) is newer than any that has."""
    latest = {}
    for i, c in enumerate(rollup or []):
        key = (c.get('__typename'), c.get('workflowName'), c.get('name') or c.get('context') or '?')
        when = c.get('startedAt') or c.get('createdAt')
        rank = (when is None and c.get('status') not in (None, 'COMPLETED'), when or '', -i)
        if key not in latest or rank > latest[key][0]:
            latest[key] = (rank, c)
    keep = {id(c) for _, c in latest.values()}
    return [c for c in rollup or [] if id(c) in keep]


def not_green_checks(rollup):
    """'name (result)' for each finished entry of a PR's statusCheckRollup that isn't a pass: a CheckRun whose
    conclusion isn't in GREEN_CONCLUSIONS, a StatusContext in FAILURE or ERROR. Only each check's latest run
    counts (latest_checks)."""
    out = []
    for c in latest_checks(rollup):
        name = c.get('name') or c.get('context') or '?'
        if c.get('state') in ('FAILURE', 'ERROR'):
            out.append(f'{name} ({c["state"].lower()})')
        elif (c.get('conclusion') or c.get('status') == 'COMPLETED') and c.get('conclusion') not in GREEN_CONCLUSIONS:
            out.append(f'{name} ({(c.get("conclusion") or "no conclusion").lower()})')
    return out


def pending_checks(rollup):
    """Names of the entries of a PR's statusCheckRollup that haven't finished: CheckRuns not COMPLETED and
    StatusContexts still PENDING or EXPECTED."""
    return [c.get('name') or c.get('context') or '?' for c in latest_checks(rollup)
            if (c.get('status') and c.get('status') != 'COMPLETED') or c.get('state') in ('PENDING', 'EXPECTED')]


def deploy_marks(prs):
    """[(pr, commit sha, image)] for the deploy PRs whose body carries the deploy-dev marker."""
    out = []
    for pr in prs or []:
        m = DEPLOY_MARK.search(pr.get('body') or '')
        if m:
            out.append((pr, m.group(1), m.group(2)))
    return out


def deploy_stage(prs, head):
    """Dev's deploy PR for the commit `head`: one that merged deployed it, whatever came after (the homelab bot can
    open a duplicate for a commit just deployed and close it seconds later: homelab-apps#399 merged, #400
    closed); otherwise the newest."""
    marks = [m for m in deploy_marks(prs) if m[1] == head]
    marks.sort(key=lambda m: m[0].get('state') != 'MERGED')  # stable: newest first within each group
    for pr, sha, image in marks:  # noqa: B007
        ref = f'homelab-apps#{pr["number"]}'
        digest = image.rsplit('@', 1)[-1][:19]
        if pr.get('state') == 'MERGED':
            return {'stage': 'deploy', 'state': 'ok', 'text': f'dev: {ref} merged {clock(pr.get("mergedAt"))}',
                    'image': image, 'pr': pr['number'], 'digest': digest}
        if pr.get('state') == 'CLOSED':
            return {'stage': 'deploy', 'state': 'failed', 'text': f'dev: {ref} was closed without merging'}
        bad = failing_checks(pr.get('statusCheckRollup'))
        if bad:
            return {'stage': 'deploy', 'state': 'failed', 'text': f'dev: {ref} has failing checks: {", ".join(bad)}'}
        return {'stage': 'deploy', 'state': 'pending', 'text': f'dev: {ref} open, it merges itself once its checks pass'}
    return {'stage': 'deploy', 'state': 'pending',
            'text': f'dev: no deploy PR for {head[:7]} yet (opened after the build, within a few minutes)'}


def eligible_release(releases):
    """The owner's newest published release vX.Y.Z (drafts, prereleases, other tags and other authors'
    releases never deploy production), or None. `releases` is GitHub's list, newest first."""
    for r in releases or []:
        if r.get('draft') or r.get('prerelease') or not RELEASE_TAG.match(r.get('tag_name') or ''):
            continue
        if (r.get('author') or {}).get('login') == OWNER:
            return r
    return None


def prod_running(prod, recorded):
    """A merged production deploy (`prod`, an ok prod stage) with what the platform's GitHub Deployment for the
    release's commit says (`recorded`, platform_deployment's answer): running, failed, or still rolling out.
    Without one, the merge is all there is to show."""
    if not recorded or prod.get('state') != 'ok':
        return prod
    since = prod['text'].split(' deployed', 1)[1]
    if recorded['state'] == 'success':
        return {**prod, 'text': f'{prod["tag"]} running (the platform saw every pod Ready, '
                                f'{clock(recorded["at"])}){since}'}
    if recorded['state'] == 'failure':
        return {**prod, 'state': 'failed',
                'text': f'{prod["tag"]}: {recorded["description"] or "the rollout failed"} (the platform, '
                        f'{clock(recorded["at"])}){since}'}
    if recorded['state'] in ('in_progress', 'queued', 'pending'):
        return {**prod, 'state': 'pending', 'text': f'{prod["tag"]} rolling out{since}'}
    return prod


def prod_stage(tag, ahead, prs):
    """Prod: the latest eligible release, whether its deploy PR merged, and the commits on main since."""
    if not tag:
        return {'stage': 'prod', 'state': 'unknown',
                'text': "no release yet (the owner's GitHub Release vX.Y.Z deploys to prod)", 'released': False}
    since = f'  ({ahead} commit{"" if ahead == 1 else "s"} on main since {tag})' if ahead else ''
    mine = [p for p in prs or [] if (PROD_TITLE.search(p.get('title') or '') or [None, None])[1] == tag]
    if mine and mine[0].get('state') == 'MERGED':
        return {'stage': 'prod', 'state': 'ok', 'text': f'{tag} deployed{since}', 'tag': tag, 'ahead': ahead, 'released': True}
    if mine and mine[0].get('state') == 'OPEN':
        return {'stage': 'prod', 'state': 'pending', 'text': f'{tag}: homelab-apps#{mine[0]["number"]} is open{since}',
                'tag': tag, 'ahead': ahead, 'released': True}
    return {'stage': 'prod', 'state': 'unknown', 'text': f'{tag} released; its deploy PR was not found{since}',
            'tag': tag, 'ahead': ahead, 'released': True}


BLOCK_LABEL = 'homelab.davidlarrimore.com/block'  # on a building block's pods (postgres, redis): not the app's image
# Dev sleeps after two idle hours (homelab platform/sablier): Sablier labels the app's workloads and scales them to 0.
SLEEP_LABEL = 'sablierapp.dev/enable'
SABLIER_POKE = ('/api/v1/namespaces/sablier/services/http:sablier:10000/proxy/api/strategies/poke'
                '?group={name}-dev&session_duration=30m')
WAKE_WAIT = 240  # seconds: a sleeping app with a database is usually ready in one to two minutes

STUCK_PODS = ('CrashLoopBackOff', 'ImagePullBackOff', 'ErrImagePull', 'CreateContainerConfigError',
              'InvalidImageName', 'RunContainerError')


def kubectl_json(*args):
    """(parsed JSON, None) of a read-only `kubectl get ARGS -o json`, or (None, why): no kubectl, no context,
    no access. magehand's cluster calls only read, except wake_dev (`release` waking a sleeping dev)."""
    if not shutil.which('kubectl'):
        return None, 'kubectl is not installed'
    try:
        out = subprocess.run(['kubectl', 'get', *args, '-o', 'json', '--request-timeout=10s'],  # nosec B603 B607  # kubectl on PATH, read only, no shell  # noqa: PLW1510
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None, 'kubectl did not answer'
    if out.returncode != 0:
        return None, out.stderr.strip().splitlines()[-1] if out.stderr.strip() else 'kubectl failed'
    try:
        return json.loads(out.stdout), None
    except ValueError:
        return None, 'kubectl returned something that is not JSON'


def pod_stage(pods, application, image, argo_error=None):
    """What dev's pods run: `pods` and `application` are kubectl's JSON (application may be None), `image` the
    deploy PR's pinned ref. ok when every live app pod is ready on that digest and every building-block pod
    (postgres, redis: they run their own images) is ready (and Argo reports synced and healthy), failed when
    a pod can't start, otherwise a rollout in progress. Without the
    application (`argo_error`: why) pods that are ready are 'unknown', never a verified rollout."""
    digest = image.rsplit('@', 1)[-1]
    # A CronJob's run (a pod owned by a Job) is not the app's rollout: it may run the previous image until it ends.
    live = [p for p in (pods or {}).get('items') or []
            if not (p.get('metadata') or {}).get('deletionTimestamp')
            and (p.get('status') or {}).get('phase') not in ('Succeeded', 'Failed')
            and not any(o.get('kind') == 'Job' for o in (p.get('metadata') or {}).get('ownerReferences') or [])]
    if not any(BLOCK_LABEL not in ((p.get('metadata') or {}).get('labels') or {}) for p in live):
        return {'stage': 'dev', 'state': 'pending', 'text': f'no pods yet for {digest[:19]}'}
    ready = stuck = 0
    for pod in live:
        block = BLOCK_LABEL in ((pod.get('metadata') or {}).get('labels') or {})
        statuses = (pod.get('status') or {}).get('containerStatuses') or []
        declared = {c.get('name'): c.get('image') or '' for c in (pod.get('spec') or {}).get('containers') or []}

        def ident(c):
            """The image a container runs, or (not pulled yet: no imageID) is declared to run."""
            return c.get('imageID') or c.get('image') or declared.get(c.get('name'), '')  # noqa: B023
        on_new = bool(statuses) and (block or all(digest in ident(c) for c in statuses))
        if on_new and all(c.get('ready') for c in statuses):
            ready += 1
        for c in statuses:
            reason = ((c.get('state') or {}).get('waiting') or {}).get('reason')
            if reason in STUCK_PODS and (block or digest in ident(c)):
                stuck += 1
                why = f'{pod["metadata"]["name"]}: {reason}'
    if stuck:
        return {'stage': 'dev', 'state': 'failed',
                'text': f'{why}; `kubectl logs` and `kubectl describe pod` in the app\'s dev namespace say why'}
    argo = ((application or {}).get('status') or {})
    sync, health = (argo.get('sync') or {}).get('status'), (argo.get('health') or {}).get('status')
    if ready == len(live) and application is None:
        return {'stage': 'dev', 'state': 'unknown',
                'text': f'{ready}/{len(live)} pods ready on {digest[:19]}; Argo not checked '
                        f'({argo_error or "no application"})'}
    if ready == len(live) and (sync, health) == ('Synced', 'Healthy'):
        return {'stage': 'dev', 'state': 'ok',
                'text': f'running {digest[:19]} ({ready}/{len(live)} pods ready, Argo synced/healthy)'}
    return {'stage': 'dev', 'state': 'pending',
            'text': f'rolling out {digest[:19]}: {ready}/{len(live)} pods ready on it'
                    + (f', Argo {sync}/{health}' if application else '')}


ARGO_REPO_ACCESS = re.compile(r'repository not found|authentication (required|failed)|could not read username'
                              r'|remote: not found|invalid username or password', re.IGNORECASE)


def repo_names(url):
    """The spellings Argo's errors use for a repo URL: owner/name and name, without .git."""
    path = re.sub(r'^(https://[^/]+/|git@[^:]+:|ssh://[^/]+/)', '', str(url or '')).removesuffix('.git')
    return {n for n in (path, path.rsplit('/', 1)[-1]) if n}


def argo_problem(application):
    """What Argo CD says stops it rendering or syncing the app (a stage dict without the name), or None. A
    refused Git read of the app's repo (not in the GitHub App installation) is a failure with the fix; it has
    to be a Git transport error that is not Kustomize's and not about another source (the platform repo is
    read over SSH). Any other comparison error may clear by itself, so it is only pending (and shown)."""
    for condition in ((application or {}).get('status') or {}).get('conditions') or []:
        if condition.get('type') not in ('ComparisonError', 'InvalidSpecError'):
            continue
        message = ' '.join(str(condition.get('message') or '').split())
        spec = application.get('spec') or {}
        sources = spec.get('sources') or [spec.get('source') or {}]
        repo = next((str(s.get('repoURL')) for s in sources if 'github.com/' in str(s.get('repoURL')) and
                     str(s.get('repoURL')).startswith('https://')), '')
        shown = repo.rsplit('/', 1)[-1].removesuffix('.git') if repo else 'the app repo'
        lower = message.lower()
        # Which source failed: Argo's "source N of M" when it says, else the app repo must be named in the
        # message when there are several sources (the platform repo is another, read over SSH). Ambiguous
        # errors stay pending.
        numbered = re.search(r'source (\d+) of (\d+)', lower)
        if numbered:
            index = int(numbered.group(1)) - 1
            ours = 0 <= index < len(sources) and str(sources[index].get('repoURL')) == repo
        elif len(sources) > 1:
            ours = any(n.lower() in lower for n in repo_names(repo) if '/' in n)
        else:
            ours = bool(repo)
        about_other = not ours
        if ARGO_REPO_ACCESS.search(message) and 'kustomize' not in lower and not about_other:
            return {'state': 'failed',
                    'text': f'Argo CD cannot read {shown}: add it to the GitHub App installation it reads app repos '
                            f'through (GitHub > Settings > Applications > Configure > Repository access). '
                            f'Argo says: {message[:160]}'}
        return {'state': 'pending', 'text': f'Argo CD cannot render the app yet: {message[:200]}'}
    return None


# kubectl's answers when this machine has no cluster to ask (a laptop): not a problem, so said plainly.
NO_CLUSTER = re.compile(r'kubectl is not installed|localhost:8080|no configuration has been provided|'
                        r'current-context is not set|context was not found|kubectl has no context', re.I)
# Where dev's job runs can be read when neither kubectl nor the platform's status issue has them.
RUNS_ELSEWHERE = ("for dev's job runs, ask Gimli on Slack (it reads dev), or run `magehand job ls` where kubectl "
                  'reaches the cluster; failed and missed runs alert the owner either way')
# The platform's copy of what only the cluster knows (homelab `homelab app publish-status`, every 5 minutes):
# one bot-owned issue per app repo, its JSON (kubectl's CronJobs, Jobs and Pods, trimmed) in an HTML comment.
PLATFORM_STATUS_TITLE = 'Platform status'
PLATFORM_STATUS_MARK = 'homelab-platform-status'
PLATFORM_STATUS_STALE = 2 * 3600  # it is rewritten at least hourly: older than this, the publisher has stopped
# What job ls reads of each published item (job_rows, job_runs) and the type each must have when present.
PLATFORM_STATUS_ITEM = {
    'kind': str, 'metadata': {'name': str, 'ownerReferences': [{'kind': str, 'name': str}]},
    'spec': {'schedule': str, 'timeZone': str, 'suspend': bool},
    'status': {'lastScheduleTime': str, 'lastSuccessfulTime': str, 'active': list, 'startTime': str,
               'completionTime': str, 'succeeded': int,
               'conditions': [{'type': str, 'status': str, 'lastTransitionTime': str}]}}


def shaped(value, shape):
    """True when `value` fits `shape`: a type, a dict of key: shape (an absent or null key fits), or a
    one-item list [shape] for a list of those."""
    if isinstance(shape, dict):
        return isinstance(value, dict) and all(value.get(k) is None or shaped(value[k], s) for k, s in shape.items())
    if isinstance(shape, list):
        return isinstance(value, list) and all(shaped(v, shape[0]) for v in value)
    return isinstance(value, shape)


def platform_status(repo):
    """(the published status {'as_of', 'envs': {env: items}}, None) from the app repo's Platform status issue,
    or (None, why not). Read through gh, as the rest of magehand reads GitHub."""
    bot, err = bot_lookup()
    if not bot:
        return None, err
    code, out, err = gh_probe('api', f'repos/{repo}/issues?state=all&creator={bot}&per_page=100')
    if code != 0:
        return None, f'cannot read {repo}\'s issues ({err or "gh failed"})'
    try:
        issue = next((i for i in json.loads(out) if i.get('title') == PLATFORM_STATUS_TITLE and not i.get('pull_request')), None)
    except ValueError:
        return None, 'gh returned something that is not JSON'
    if not issue:
        return None, f'the platform has not published {repo}\'s status yet'
    m = re.search(rf'<!-- {PLATFORM_STATUS_MARK}\n(.*?)\n-->', issue.get('body') or '', re.S)
    try:
        data = json.loads(m.group(1)) if m else None
    except ValueError:
        data = None
    unreadable = f'{repo}#{issue.get("number")} is not a status this magehand reads (`magehand upgrade`?)'
    if not isinstance(data, dict) or data.get('schema') != 1:
        return None, unreadable
    # Schema 1 as publish-status writes it: a timestamp, and dev's items, each named and shaped as job ls reads
    # them (an empty list is a dev with no jobs; a missing one is no status at all, never an empty dev).
    envs = data.get('envs')
    if seconds_between(data.get('as_of'), data.get('as_of')) is None or not isinstance(envs, dict) or 'dev' not in envs \
            or not all(shaped(items, [PLATFORM_STATUS_ITEM]) and all(
                isinstance(i.get('kind'), str) and isinstance((i.get('metadata') or {}).get('name'), str)
                for i in items) for items in envs.values()):
        return None, unreadable
    return data, None


def no_cluster(why):
    """Plain words for a kubectl failure that means this machine has no cluster to ask (NO_CLUSTER), else None."""
    if not why or not NO_CLUSTER.search(why):
        return None
    return 'no cluster access configured on this machine (' + (
        'kubectl is not installed' if 'not installed' in why else 'kubectl has no cluster context') + ')'


def cluster_access():
    """None when kubectl has a current context, else why not. Reads kubectl's config only: no network call."""
    if not shutil.which('kubectl'):
        return 'kubectl is not installed'
    try:
        out = subprocess.run(['kubectl', 'config', 'current-context'], capture_output=True, text=True,  # nosec B603 B607  # kubectl on PATH, read only, no shell  # noqa: PLW1510
                             timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return 'kubectl did not answer'
    return None if out.returncode == 0 and (out.stdout or '').strip() else 'kubectl has no context'


def platform_deployment(repo, environment, sha, application, image=None):
    """The newest GitHub Deployment the platform recorded in the app's repo for `sha` in `environment` (dev or
    production: its deploy timer writes one per deploy, homelab#403), as {'state', 'description', 'at'}, or
    None when there is none or it can't be read: callers then do what they did before Deployments existed, so
    an unreadable one is never a failure. Only the platform's records count: a payload object naming the
    Argo CD `application` (and the pinned `image`, when given); anyone else's Deployment is skipped. `state`
    is GitHub's (in_progress, success, failure, inactive, ...)."""
    found, err = gh_query('api', f'repos/{repo}/deployments?environment={environment}&sha={sha}&per_page=5')
    if err or not isinstance(found, list):
        return None
    payload = lambda d: d.get('payload') if isinstance(d, dict) and isinstance(d.get('payload'), dict) else {}  # noqa: E731
    mine = [d for d in found if payload(d).get('application') == application
            and (image is None or payload(d).get('image') == image)]
    if not mine:
        return None
    statuses, err = gh_query('api', f'repos/{repo}/deployments/{mine[0]["id"]}/statuses?per_page=1')
    if err or not isinstance(statuses, list):
        return None
    latest = statuses[0] if statuses and isinstance(statuses[0], dict) else {}
    return {'state': latest.get('state') or 'pending', 'description': latest.get('description') or '',
            'at': latest.get('created_at') or mine[0].get('created_at')}


def dev_asleep(name):
    """True when the platform has put <name>-dev to sleep: its Sablier-labelled Deployments are all at 0."""
    found, err = kubectl_json('deployments', '-n', f'{name}-dev')
    managed = [d for d in (found or {}).get('items') or []
               if ((d.get('metadata') or {}).get('labels') or {}).get(SLEEP_LABEL) == 'true']
    return not err and bool(managed) and all((d.get('spec') or {}).get('replicas') == 0 for d in managed)


def wake_dev(name):
    """Ask Sablier (through the API server's Service proxy) to start <name>-dev for 30 minutes. Like opening
    the app: it changes nothing but how long dev stays up. True when the request was accepted."""
    try:
        out = subprocess.run(['kubectl', 'get', '--raw', SABLIER_POKE.format(name=name), '--request-timeout=10s'],  # nosec B603 B607  # kubectl on PATH, one fixed read path, no shell  # noqa: PLW1510
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0


def dev_stage(name, deploy, cluster=True, repo=None, head=None, wake=False):
    """The running pods for a merged dev deploy, read through kubectl when this machine can (current, and the
    most specific). When it can't, the platform's GitHub Deployment for `head` says how the rollout ended
    (readable from any machine: running, failed, or still rolling out), else an unknown stage says why the
    pods weren't read."""
    recorded = platform_deployment(repo, 'dev', head, f'{name}-dev', deploy['image']) if repo and head else None
    unknown = lambda why: {'stage': 'dev', 'state': 'unknown',  # noqa: E731
                           'text': f'config deployed ({deploy["digest"]}); ' + (
                               'its pods are not visible from this machine ('
                               + ('kubectl is not installed' if 'not installed' in why else 'no cluster access')
                               + ': normal on a laptop)' if NO_CLUSTER.search(why) else
                               f'the running pod is not checked ({why})')}
    if recorded and recorded['state'] == 'success':
        unknown = lambda why: {'stage': 'dev', 'state': 'ok',  # noqa: E731
                               'text': f'running {deploy["digest"]} (the platform saw every pod Ready, '
                                       f'{clock(recorded["at"])})'}
    elif recorded and recorded['state'] == 'failure':
        unknown = lambda why: {'stage': 'dev', 'state': 'failed',  # noqa: E731
                               'text': f'{recorded["description"] or "the rollout failed"} (the platform, '
                                       f'{clock(recorded["at"])})'}
    elif recorded and recorded['state'] in ('in_progress', 'queued', 'pending'):
        unknown = lambda why: {'stage': 'dev', 'state': 'pending',  # noqa: E731
                               'text': f'rolling out {deploy["digest"]} (the platform reports when every pod is Ready)'}
    if not cluster:
        return unknown('--no-cluster')
    pods, err = kubectl_json('pods', '-n', f'{name}-dev')
    if err:
        return unknown(err)
    application, argo_error = kubectl_json('application.argoproj.io', f'{name}-dev', '-n', 'argocd')
    problem = argo_problem(application)
    stage = pod_stage(pods, application, deploy['image'], argo_error)
    if problem and not (stage['state'] == 'failed' and problem['state'] != 'failed'):
        return {'stage': 'dev', **problem}  # a pod that cannot start is more specific than a render still pending
    if stage['state'] == 'pending' and stage['text'].startswith('no pods yet') and dev_asleep(name):
        # Asleep is not "not deployed": the platform recorded the rollout when it happened, and that record is
        # the proof `release` needs. Only without one is dev woken (release) or the reader told how.
        if recorded and recorded['state'] == 'success':
            return {'stage': 'dev', 'state': 'ok', 'asleep': True,
                    'text': f'asleep (idle); ran {deploy["digest"]} with every pod Ready '
                            f'({clock(recorded["at"])}, the platform\'s record)'}
        if not wake:
            return {'stage': 'dev', 'state': 'pending', 'asleep': True,
                    'text': f'asleep (idle), and the platform has no record of {deploy["digest"]} running: '
                            f'`magehand release` (not --dry-run) wakes it first, or open https://{name}-dev.{LAB}/'}
        print(f'{name}-dev is asleep and has no record of {deploy["digest"]} running: waking it '
              f'(up to {WAKE_WAIT // 60} minutes)', file=sys.stderr)
        if not wake_dev(name):
            return {'stage': 'dev', 'state': 'pending', 'asleep': True,
                    'text': f'asleep, and it could not be woken from here: open https://{name}-dev.{LAB}/ '
                            'and run this again'}
        deadline = time.monotonic() + WAKE_WAIT
        while stage['state'] == 'pending' and time.monotonic() < deadline:
            time.sleep(10)
            pods, err = kubectl_json('pods', '-n', f'{name}-dev')
            if err:
                return unknown(err)
            application, argo_error = kubectl_json('application.argoproj.io', f'{name}-dev', '-n', 'argocd')
            problem = argo_problem(application)
            stage = pod_stage(pods, application, deploy['image'], argo_error)
            if problem and not (stage['state'] == 'failed' and problem['state'] != 'failed'):
                return {'stage': 'dev', **problem}
    return stage


def build_runs(repo, head):
    """(workflow_runs, error) for main's commit and, when the PR that merged it has main's exact tree, for
    that PR's head too (the image of a squash merge is the PR's build)."""
    commit, err = gh_query('api', f'repos/{repo}/commits/{head}')
    if err:
        return None, err
    shas = [head]
    pulls, err = gh_query('api', f'repos/{repo}/commits/{head}/pulls')
    if err:
        return None, err
    merged = next((p for p in pulls if p.get('merge_commit_sha') == head), None)
    if merged:
        pr_head = merged['head']['sha']
        tip, err = gh_query('api', f'repos/{repo}/commits/{pr_head}')
        if err:
            return None, err
        if tip['commit']['tree']['sha'] == commit['commit']['tree']['sha']:
            shas.append(pr_head)
    runs = []
    for sha in shas:
        found, err = gh_query('api', f'repos/{repo}/actions/runs?head_sha={sha}&per_page=50')
        if err:
            return None, err
        runs += found.get('workflow_runs', [])
    return runs, None


RAILWAY_POST_DEPLOY = 'homelab/railway-post-deploy'  # homelab tools/homelab POST_DEPLOY_CONTEXT for Railway dev


def post_deploy_stage(repo, sha, name, context='homelab/post-deploy'):
    """Read the context on this deployed commit, never an unrelated branch tip. A Railway app's dev probe publishes
    `homelab/railway-post-deploy` (homelab's Railway dev probe), a lab app's `homelab/post-deploy`."""
    result, err = gh_query('api', f'repos/{repo}/commits/{sha}/status')
    if err:
        return query_error('post-deploy', context, err)
    statuses = [s for s in result.get('statuses', []) if s.get('context') == context]
    if not statuses:
        return {'stage': 'post-deploy', 'state': 'unknown', 'commit': sha,
                'text': f'{context}: no result for this commit yet'}
    latest = max(statuses, key=lambda s: s.get('id', 0))
    state = {'success': 'ok', 'failure': 'failed', 'error': 'failed', 'pending': 'pending'}.get(
        latest.get('state'), 'unknown')
    return {'stage': 'post-deploy', 'state': state, 'commit': sha,
            'text': f'{context}: ' + (latest.get('description') or latest.get('state', 'unknown')),
            'url': latest.get('target_url'),
            **({'next': f'fix deploy/checks.yaml or the failing endpoint, push, then `magehand status {name} --watch`'}
               if state == 'failed' else {})}


def collect_status(repo, name, cluster=True, ref='main', wake=False):
    """The stages for the app `name` whose code is `repo` (OWNER/NAME) at `ref` (main, or the one commit
    `release` is about to tag); a failed query is a stage in state 'error' naming what could not be read."""
    commit, err = gh_query('api', f'repos/{repo}/commits/{ref}')
    if err:
        die(f'cannot read {repo} through gh: {err} (is it yours, and are you signed in: `gh auth login`)')
    head = commit['sha']
    subject = commit['commit']['message'].splitlines()[0]
    runs, err = build_runs(repo, head)
    build = query_error('build', f"{repo}'s Build runs", err) if err else build_stage(runs, head)
    pr_fields = 'number,state,mergedAt,title,body,statusCheckRollup'
    dev, err = gh_query('pr', 'list', '-R', APPS_REPO, '--head', f'deploy-dev/{name}', '--state', 'all',
                        '--limit', '10', '--json', pr_fields)
    deploy = query_error('deploy', f'{APPS_REPO} deploy PRs', err) if err else deploy_stage(dev, head)
    prod_prs, err_prs = gh_query('pr', 'list', '-R', APPS_REPO, '--head', f'deploy-prod/{name}', '--state', 'all',
                                 '--limit', '10', '--json', 'number,state,title')
    releases, err = gh_query('api', f'repos/{repo}/releases?per_page=20')
    if err or err_prs:
        prod = query_error('prod', 'the releases or their deploy PRs', err or err_prs)
    else:
        release = eligible_release(releases)
        tag, ahead = (release or {}).get('tag_name'), None
        err = None
        if tag:
            compare, err = gh_query('api', f'repos/{repo}/compare/{tag}...main')
            ahead = None if err else compare.get('ahead_by')
        prod = (query_error('prod', f'the comparison of {tag} with main', err) if err
                else prod_stage(tag, ahead, prod_prs))
        if prod['state'] == 'ok':
            tagged, err = gh_query('api', f'repos/{repo}/commits/{tag}')
            if not err:
                prod = prod_running(prod, platform_deployment(repo, 'production', tagged['sha'], f'{name}-prod'))
    stages = [build, deploy, prod]
    if deploy['state'] == 'ok':
        stages.insert(2, dev_stage(name, deploy, cluster, repo, head, wake=wake))
        stages.insert(3, post_deploy_stage(repo, head, name))
    return {'app': name, 'repo': repo, 'commit': head, 'subject': subject, 'stages': stages}


# --- Railway apps: dev and production as Railway reports them to GitHub ---------------
# Railway's GitHub integration (railway-app[bot]) writes a GitHub Deployment for each deploy, named
# "<project display name> / <environment>", with the payload {"environmentId": ...}; its statuses link to the
# project (railway.com/project/<id>/...). The register's project id says which deployments are the app's (the
# display name changes with a rename, so it is never matched). Within the project, deployments are grouped by
# environmentId, and the environment's own name, the part after " / " (the platform names them dev and
# production on every Railway app), says which group is dev and which is production (homelab
# docs/plans/railway-hosted-apps.md, "The path of a change").
RAILWAY_BOT = 'railway-app[bot]'
RAILWAY_PROJECT = re.compile(r'/project/([0-9A-Za-z-]+)')
RAILWAY_ENVS = ('dev', 'production')
RAILWAY_HELD = ('pending', 'queued')  # a deploy Railway hasn't started: held for approval, waiting for CI or queued
HOSTNAME = re.compile(r'^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$')


def railway_deployments(repo, project, sha):
    """([{id, environment_id, env, state, description, at, log}], None) of Railway's GitHub Deployments of `sha`
    in the register's Railway project `project`, newest first, or (None, why) when GitHub couldn't be read. `env`
    is the environment's role (dev or production) by its environmentId (railway_env_roles). A deployment is the
    project's when its latest status links to the project id; one with no status yet (held before it started) when
    its environmentId is one the project's other deployments link to (railway_project_envs). One whose project
    can't be told is skipped, never guessed."""
    if not project:
        return [], None
    found, err = gh_query('api', f'repos/{repo}/deployments?sha={sha}&per_page=20')
    if err:
        return None, err
    if not isinstance(found, list):
        return None, 'GitHub answered with something that is not a list'
    out, envs = [], {}
    for d in found:
        env_id = railway_env_id(d)
        if not env_id:
            continue
        latest, err = railway_latest_status(repo, d)
        if err:
            return None, err
        ids = railway_project_ids(d, latest)
        if not ids and not latest:  # no status yet: the environment's other deployments say whose it is
            name = str(d.get('environment') or '')
            if name not in envs:
                envs[name], err = railway_project_envs(repo, project, name)
                if err:
                    return None, err
            if env_id not in envs[name]:
                continue
        elif project not in ids:
            continue
        name = str(d.get('environment') or '')
        out.append({'id': d.get('id'), 'environment_id': env_id,
                    'named': name.rsplit(' / ', 1)[-1].strip().lower() if ' / ' in name else None,
                    'state': latest.get('state') or 'pending', 'description': latest.get('description') or '',
                    'at': latest.get('created_at') or d.get('created_at'), 'log': latest.get('log_url') or ''})
    roles = railway_env_roles(out)
    for d in out:
        d['env'] = roles.get(d['environment_id'])
        del d['named']
    return out, None


def railway_env_id(deployment):
    """The Railway environmentId of one of railway-app[bot]'s GitHub Deployments, or None (anyone else's)."""
    if not isinstance(deployment, dict) or login_of(deployment.get('creator')) != RAILWAY_BOT:
        return None
    payload = deployment.get('payload') if isinstance(deployment.get('payload'), dict) else {}
    env_id = payload.get('environmentId')
    return env_id if isinstance(env_id, str) and env_id else None


def railway_latest_status(repo, deployment):
    """({the deployment's latest status} or {} when it has none, None), or (None, why)."""
    statuses, err = gh_query('api', f'repos/{repo}/deployments/{deployment.get("id")}/statuses?per_page=1')
    if err:
        return None, err
    return (statuses[0] if isinstance(statuses, list) and statuses and isinstance(statuses[0], dict) else {}), None


def railway_project_ids(deployment, latest):
    """The Railway project ids a deployment's latest status links to (and its payload's projectId, if any)."""
    links = [latest.get('environment_url'), latest.get('log_url'), latest.get('target_url')]
    ids = {m for link in links for m in RAILWAY_PROJECT.findall(str(link or ''))}
    payload = deployment.get('payload') if isinstance(deployment.get('payload'), dict) else {}
    if payload.get('projectId'):
        ids.add(str(payload['projectId']))
    return ids


def railway_project_envs(repo, project, environment):
    """({environmentIds of GitHub environment `environment` whose recent deployments link to `project`}, None), or
    (None, why): what tells a held deploy with no status yet apart from another project's."""
    if not environment:
        return set(), None
    named = urllib.parse.quote(environment, safe='')
    found, err = gh_query('api', f'repos/{repo}/deployments?environment={named}&per_page=10')
    if err:
        return None, err
    ids = set()
    for d in found if isinstance(found, list) else []:
        env_id = railway_env_id(d)
        if not env_id or env_id in ids:
            continue
        latest, err = railway_latest_status(repo, d)
        if err:
            return None, err
        if project in railway_project_ids(d, latest):
            ids.add(env_id)
    return ids, None


def railway_env_roles(deployments):
    """{environmentId: 'dev' | 'production'} from the deployments' environment names (the part after " / ")."""
    roles = {}
    for d in reversed(deployments):  # oldest first: the newest name wins
        if d.get('named') in RAILWAY_ENVS:
            roles[d['environment_id']] = d['named']
    return roles


def railway_env_deploy(deployments, env):
    """The newest of `deployments` (railway_deployments's) in Railway's environment `env`, or None."""
    return next((d for d in deployments or [] if d.get('env') == env), None)


def railway_stage(stage, env, deploy, sha, held_by):
    """A status stage for Railway's deploy of commit `sha` in environment `env` (dev or production): running,
    failed, deploying, or held (reported, not started: `held_by` says what releases it)."""
    where = f'{env} (Railway)'
    if deploy is None:
        return {'stage': stage, 'state': 'pending',
                'text': f'{where}: no deploy of {sha[:7]} reported yet (Railway starts one when the commit reaches '
                        f'{"main" if env == "dev" else "the production branch"})'}
    at, why = clock(deploy['at']), deploy['description']
    log = f' ({deploy["log"]})' if deploy['log'] else ''
    if deploy['state'] == 'success':
        return {'stage': stage, 'state': 'ok', 'text': f'{where}: running {sha[:7]} (Railway, {at})'}
    if deploy['state'] == 'inactive':  # Railway marks a deploy inactive once a newer one replaces it
        return {'stage': stage, 'state': 'ok', 'text': f'{where}: ran {sha[:7]}, since replaced by a newer deploy'}
    if deploy['state'] in ('failure', 'error'):
        return {'stage': stage, 'state': 'failed',
                'text': f"{where}: Railway's deploy of {sha[:7]} failed{': ' + why if why else ''}{log}",
                'next': (f'read the deploy log{log}, fix it, push, then `magehand status --watch`' if env == 'dev' else
                         "tell the owner: Railway's production deploy failed (Railway keeps the previous one serving)")}
    if deploy['state'] not in RAILWAY_HELD:  # in_progress, or a state GitHub adds later
        return {'stage': stage, 'state': 'pending', 'text': f'{where}: deploying {sha[:7]} (Railway, since {at})'}
    return {'stage': stage, 'state': 'pending', 'held': True,
            'text': f'{where}: held, {sha[:7]} not deployed yet ({why or "waiting for an approval or for CI"}); '
                    f'{held_by}'}


def branch_head(repo, branch):
    """(the commit at `branch`, None), (None, None) when the branch doesn't exist, or (None, why)."""
    code, out, err = gh_probe('api', f'repos/{repo}/git/ref/heads/{branch}', '--jq', '.object.sha')
    if code == 0 and re.fullmatch(r'[0-9a-f]{40}', (out or '').strip()):
        return out.strip(), None
    if code is not None and ('HTTP 404' in (err or '') or 'Not Found' in (err or '')):
        return None, None
    return None, err or 'gh failed'


def railway_prod_stage(repo, entry):
    """Production of a Railway app: the owner's latest release, whether the production branch (which Railway's
    production environment deploys) is at its commit, and Railway's deploy of that commit."""
    releases, err = gh_query('api', f'repos/{repo}/releases?per_page=20')
    if err:
        return query_error('prod', 'the releases', err)
    tag = (eligible_release(releases) or {}).get('tag_name')
    if not tag:
        return {'stage': 'prod', 'state': 'unknown', 'released': False,
                'text': f"no release yet (the owner's GitHub Release vX.Y.Z moves the {PRODUCTION_BRANCH} branch, "
                        "which Railway's production deploys)"}
    compare, err = gh_query('api', f'repos/{repo}/compare/{tag}...main')
    if err:
        return query_error('prod', f'the comparison of {tag} with main', err)
    ahead = compare.get('ahead_by')
    since = f'  ({ahead} commit{"" if ahead == 1 else "s"} on main since {tag})' if ahead else ''
    tagged, err = gh_query('api', f'repos/{repo}/commits/{tag}')
    if err:
        return query_error('prod', f'the commit of {tag}', err)
    branch, err = branch_head(repo, PRODUCTION_BRANCH)
    if err:
        return query_error('prod', f'the {PRODUCTION_BRANCH} branch', err)
    base = {'stage': 'prod', 'tag': tag, 'ahead': ahead, 'released': True}
    if branch != tagged['sha']:
        return {**base, 'state': 'pending',
                'text': f'{tag} released ({tagged["sha"][:7]}); the {PRODUCTION_BRANCH} branch is at '
                        f'{branch[:7] if branch else "nothing yet"}: the platform moves it to the release once its '
                        f'gates pass, and tells the owner when they fail{since}'}
    deployments, err = railway_deployments(repo, entry.get('project'), branch)
    if err:
        return query_error('prod', "Railway's production deployments", err)
    stage = railway_stage('prod', 'production', railway_env_deploy(deployments, 'production'), branch,
                          'the platform approves it once the release gates pass')
    live = (f'; live at {railway_url(entry, "domain") or "its domain"}' if entry.get('live') else
            f'; {entry.get("domain") or "its domain"} is not live yet (the owner sets live: true in the register '
            'after checking it)')
    if entry.get('live_note'):
        live += f' ({entry["live_note"]})'
    return {**base, **stage, 'text': f'{tag}: {stage["text"]}{live}{since}'}


def railway_collect_status(repo, name, entry, ref='main'):
    """collect_status for a Railway app: main's build as for a lab app, then Railway's dev deploy of the commit
    and its post-deploy probe, and production; from GitHub only (no kubectl, no homelab-apps deploy PRs)."""
    commit, err = gh_query('api', f'repos/{repo}/commits/{ref}')
    if err:
        die(f'cannot read {repo} through gh: {err} (is it yours, and are you signed in: `gh auth login`)')
    head = commit['sha']
    subject = commit['commit']['message'].splitlines()[0]
    runs, err = build_runs(repo, head)
    build = query_error('build', f"{repo}'s Build runs", err) if err else build_stage(runs, head)
    if not entry.get('project'):
        missing = {'state': 'error', 'text': f'the production register has no Railway project id for {name}',
                   'next': f'tell the owner: {name} needs `project:` in its register entry'}
        deploy, prod = {'stage': 'deploy', **missing}, {'stage': 'prod', **missing}
    else:
        deployments, err = railway_deployments(repo, entry['project'], head)
        deploy = (query_error('deploy', "Railway's deployments (GitHub Deployments)", err) if err else
                  railway_stage('deploy', 'dev', railway_env_deploy(deployments, 'dev'), head,
                                "the platform approves it once main's checks are green"))
        prod = railway_prod_stage(repo, entry)
    stages = [build, deploy, prod]
    if deploy['state'] == 'ok':
        stages.insert(2, post_deploy_stage(repo, head, name, RAILWAY_POST_DEPLOY))
    return {'app': name, 'repo': repo, 'commit': head, 'subject': subject, 'stages': stages, 'host': 'railway'}


def railway_lifecycle_stages(repo, name, entry):
    """lifecycle_stages for a Railway app: its repo set up, deploy/app.yaml on main (no Kubernetes files), and
    its production register entry (a Railway app has no homelab-apps registration)."""
    names, why = github_listing(repo, DEPLOY)
    if why:
        config = {'state': 'error', 'text': f'cannot read {DEPLOY}/ on main ({why})',
                  'next': f'fix the access problem it names, then `magehand status {name}` again'}
    elif 'app.yaml' not in names:
        config = {'state': 'pending', 'text': f'not on main yet: {DEPLOY}/app.yaml',
                  'next': f'write it (app:, services:, env:; `magehand guide {RAILWAY_SEE}`), `magehand check`, then '
                          'merge a PR'}
    elif 'base' in names and entry.get('moving_to') != 'lab':
        config = {'state': 'failed', 'text': f'{DEPLOY}/base/ on main: a Railway app has no Kubernetes files',
                  'next': f'remove {DEPLOY}/base/ (`magehand check` lists the rest), then merge a PR'}
    else:
        config = {'state': 'ok', 'text': f'{DEPLOY}/app.yaml on main (Railway: no Kubernetes files)'}
    if not entry.get('project'):
        register = {'state': 'failed', 'text': 'in the production register (host: railway), without a project id',
                    'next': f'tell the owner: {name} needs `project:` in its register entry'}
    else:
        urls = ', '.join(part for part in (
            f'dev https://{entry["dev"]}' if entry.get('dev') else 'no dev name yet',
            f'production https://{entry["domain"]} ' + ('(live)' if entry.get('live') else '(not live yet)')
            + (f' ({entry["live_note"]})' if entry.get('live_note') else '')
            if entry.get('domain') else 'no production domain yet') if part)
        moving = f'; moving to {entry["moving_to"]}' if entry.get('moving_to') else ''
        register = {'state': 'ok', 'text': f'in the production register on Railway: {urls}{moving}'}
    return [repo_setup_stage(repo), {'stage': 'config', **config}, {'stage': 'register', **register}]


def railway_now(entry, root=None):
    """True when the app's dev and production are read as a Railway app's: railway_layout of the checkout at
    `root` (an app moving either way follows its layout), or the register's host alone outside one."""
    return railway_layout(entry, deploy_dir(root) if root else None)


def railway_url(entry, which):
    """https://NAME for the register's `dev` or `domain` name of a Railway app, or None when it has none (or the
    value isn't a plain host name: nothing else may become the host a token is sent to)."""
    host = (entry or {}).get(which)
    return f'https://{host}' if isinstance(host, str) and HOSTNAME.match(host) else None


def railway_secrets_path(name, prod=False):
    """Where a Railway app's secrets and settings are kept in OpenBao, one key per variable: apps/<app>-dev/env
    for dev (and local runs), apps/<app>/env for production (the owner's). The KV path as people write it; the
    API reads it under apps/data/."""
    return f'apps/{name}{"" if prod else "-dev"}/env'


def railway_openbao_vars(spec):
    """The variables of deploy/app.yaml's env: whose value is the platform's, kept in OpenBao (a secret, or a
    setting without a value), {VAR: {'secret': bool, 'optional': bool}} in declaration order."""
    declared = spec.get('env') if isinstance(spec, dict) and isinstance(spec.get('env'), dict) else {}
    found = {}
    for var, item in declared.items():
        if not isinstance(var, str) or not isinstance(item, dict) or 'from' in item:
            continue
        if item.get('secret') is True or (item.get('setting') is True and 'value' not in item):
            found[var] = {'secret': item.get('secret') is True, 'optional': item.get('optional') is True}
    return found


def railway_app_view(app, as_json):
    """`magehand app` for a Railway app: its URLs from the register, its blocks and env: (no Kubernetes, no
    homelab-apps registration)."""
    name = app['name']
    entry = register_live(name, app.get('host_entry') or host_entry(name))
    source = remote_repo(app['root']) if app['root'] else (entry.get('repo') or name)
    dev, prod = railway_url(entry, 'dev'), railway_url(entry, 'domain')
    kept = railway_openbao_vars(app['spec'])
    step = None if dev else f'tell the owner: {name} needs `dev:` in its production register entry'
    if as_json:
        env = []
        for item in env_plan(app):
            if item[1] == 'value':
                env.append({'name': item[0], 'value': item[2]})
            elif item[1] == 'unknown':
                env.append({'name': item[0], 'openbao': railway_secrets_path(name),
                            'secret': (kept.get(item[0]) or {}).get('secret', True)})
            else:
                env.append({'name': item[0], 'block': item[1], 'type': item[2], 'key': item[3]})
        print(json.dumps({'name': name, 'host': 'railway', 'code': f'{OWNER}/{source}', 'deployment': app['where'],
                          'dev_url': dev, 'prod_url': prod, 'live': entry.get('live') is True,
                          'live_note': entry.get('live_note'),
                          'moving_to': entry.get('moving_to'), 'project': entry.get('project'),
                          'port': app_port(app), 'blocks': app['services'], 'env': env, 'next': step}, indent=1))
        return
    print(f'{name}  (code: {OWNER}/{source}; runs on Railway; deployment: {app["where"]}/app.yaml)')
    print(f'  dev:      {dev or "no dev name in the register yet"}  (behind the lab\'s sign-in; asleep when idle)')
    print(f'  prod:     {prod or "no domain in the register yet"}'
          + ('' if not prod else '  (live)' if entry.get('live') else '  (not live yet)')
          + (f'; {entry["live_note"]}' if prod and entry.get('live_note') else ''))
    if entry.get('moving_to'):
        print(f'  moving:   to {entry["moving_to"]} (`magehand host move {entry["moving_to"]}`)')
    print('Blocks (app.yaml services:):')
    if not app['services']:
        print('  none; request one in deploy/app.yaml (`magehand guide blocks`)')
    for block, svc in app['services'].items():
        opts = ', '.join(f'{k}={v}' for k, v in (svc or {}).items() if k != 'type')
        print(f'  {block}: {(svc or {}).get("type")}{"  (" + opts + ")" if opts else ""}')
    where = railway_secrets_path(name)
    print(f'Env (deploy/app.yaml env:; locally: magehand run, app port {app_port(app)}):')
    for item in env_plan(app):
        if item[1] == 'value':
            print(f'  {item[0]} = {item[2]}')
        elif item[1] == 'unknown':
            what = 'secret' if (kept.get(item[0]) or {}).get('secret', True) else 'setting'
            print(f'  {item[0]} <- {what} in OpenBao ({where}, key {item[0]}; magehand run reads it when you may)')
        else:
            print(f'  {item[0]} <- block {item[1]} ({item[2]}) key {item[3]}')
    print(next_line(step))


def repo_setup_stage(repo):
    """status's `repo` stage: the app's repo set up for the platform (private, the bot can write, both rulesets,
    security alerts), with what to do in `next` when it isn't."""
    short = repo.split('/', 1)[1]
    state = repo_state(repo)
    problems = [text for bad, text in (
        (state['bot'] == 'missing', "the homelab bot is not a collaborator, so its review can't be requested"),
        (state['bot'] == 'read', "the homelab bot can only read"),
        (state['ruleset'] == 'missing', f"no ruleset '{RULESET['name']}'"),
        (state['checks'] == 'missing', f"no ruleset '{CHECKS_RULESET['name']}' (failing checks don't stop a merge)"),
        (state['private'] is False, 'it is public'),
        (state.get('alerts') == 'off', "security alerts are off (Renovate's security PRs read them)")) if bad]
    if state['archived']:
        repo_stage = {'state': 'unknown', 'text': 'archived (a retired app)'}
    elif problems:
        only_public = problems == ['it is public']
        repo_stage = {'state': 'failed', 'text': 'not set up: ' + '; '.join(problems),
                      'next': (f'ask the owner to make it private: `gh repo edit {repo} --visibility private '
                               '--accept-visibility-change-consequences`' if only_public else
                               f'ask the owner to run `magehand new {short}` (it repairs the repo)')}
    elif state['ruleset'] == 'weak':
        repo_stage = {'state': 'failed', 'text': f"ruleset '{RULESET['name']}' would not pause a merge "
                      f"({state['ruleset_detail']})", 'next': "ask the owner to fix the ruleset in the repo's Settings > Rules"}
    elif state['checks'] == 'weak':
        repo_stage = {'state': 'failed', 'text': f"failing checks could still be merged ({state['checks_detail']})",
                      'next': "ask the owner to fix the required checks in the repo's Settings > Rules"}
    elif state['bot'] == 'invited':
        repo_stage = {'state': 'pending', 'text': "the homelab bot is invited; it accepts within about 5 minutes",
                      'next': 'wait, then `magehand pr ready N` on open PRs'}
    elif None in (state['bot'], state['ruleset'], state['checks'], state['private'], state.get('alerts')):
        repo_stage = {'state': 'unknown', 'text': 'setup not fully readable from this account (the rulesets, '
                      'invitations and security alerts need admin)'}
    else:
        repo_stage = {'state': 'ok', 'text': "set up: private, the homelab bot can write, main needs an approval and "
                      'green checks'}
    return {'stage': 'repo', **repo_stage}


def lifecycle_stages(repo, name):
    """Where the app is before main's build and deploy, as status stages: its repo set up for the platform,
    deploy/ on main, and registered. Each that isn't ok says what to do in `next`."""
    repo_stage = repo_setup_stage(repo)
    spec, unregistered_why = registration_lookup(name)
    listings = {path: github_listing(repo, path) for path in (DEPLOY, f'{DEPLOY}/base', f'{DEPLOY}/dev')}
    unread = next((f'{path}: {why}' for path, (_, why) in listings.items() if why), None)
    names = {path: names or [] for path, (names, _) in listings.items()}
    missing = [path for path, there in (
        (f'{DEPLOY}/app.yaml', 'app.yaml' in names[DEPLOY]),
        (f'{DEPLOY}/base/', any(n.endswith(('.yaml', '.yml')) for n in names[f'{DEPLOY}/base'])),
        (f'{DEPLOY}/dev/', 'kustomization.yaml' in names[f'{DEPLOY}/dev'])) if not there]
    pinned = bool(pinned_source(spec or {}))
    if unread:  # a failed lookup is not a missing file
        config = {'state': 'error', 'text': f'cannot read {DEPLOY}/ on main ({unread})',
                  'next': f'fix the access problem it names, then `magehand status {name}` again'}
    elif not missing:
        config = {'state': 'ok', 'text': f'{DEPLOY}/ on main (app.yaml, base/, dev/'
                  + (', prod/)' if 'prod' in names[DEPLOY] else ')'), 'prod': 'prod' in names[DEPLOY]}
    elif spec is not None and not pinned and len(missing) == 3:  # an older layout: the deployment is in homelab-apps
        config = {'state': 'unknown', 'text': f'no {DEPLOY}/ on main: the deployment is homelab-apps apps/{name}/'}
    elif spec is not None:
        config = {'state': 'failed', 'text': f'missing on main: {", ".join(missing)} (the next deploy reads them)',
                  'next': 'restore them (`magehand guide search deploy`), `magehand check`, then merge a PR'}
    else:
        config = {'state': 'pending', 'text': f'not on main yet: {", ".join(missing)}',
                  'next': 'write them (`magehand guide search deploy`), `magehand check`, then merge a PR'}
    if unregistered_why:
        register = {'state': 'error', 'text': f'cannot read the registration ({unregistered_why})',
                    'next': f'fix the access problem it names, then `magehand status {name}` again'}
    elif spec is None:
        on_main = config['state'] == 'ok'
        register = {'state': 'pending', 'text': 'not registered yet' + (
            ': the platform registers it within about 5 minutes of the merge' if on_main else
            f': it registers itself once {DEPLOY}/ is on main' if config['state'] == 'pending' else ''),
            'next': f'`magehand status {name} --watch`' if on_main else None}
    else:
        blocks = ', '.join(f'{b} ({(svc or {}).get("type")})' for b, svc in (spec.get('services') or {}).items())
        zone = f'; fetch zone {name}-fetch-dev' if spec.get('fetch') is True else ''
        register = {'state': 'ok', 'text': f'registered; blocks: {blocks or "none"}{zone}'}
    return [repo_stage, {'stage': 'config', **config}, {'stage': 'register', **register}]


def status_next(report, failed, done):
    """What to do about a status report: fix the first stage that failed, wait for one in progress, or release
    what dev runs and production doesn't yet. Commands name the app: the report may be about another app than
    the checkout's."""
    app = report['app']
    watch = f'magehand status {app} --watch'
    for st in report['stages']:  # a failure anywhere comes before anything that is only waiting
        if st['state'] in ('failed', 'error'):
            if st.get('next'):
                return st['next']
            if st['state'] == 'error':
                return f'fix the access problem it names, then `magehand status {app}` again'
            return {'build': f'fix the failed build (its run is linked above), push, then `{watch}`',
                    'deploy': "tell the owner: the platform's dev deploy PR failed",
                    'dev': f'fix what the dev line says, push, then `{watch}`',
                    'prod': f'fix what the prod line says on main, then `magehand release {app} --dry-run` '
                            '(a new release redeploys production)'}.get(st['stage'], 'fix what that line says')
    for st in report['stages']:  # then the lifecycle's own steps (config to write, an invitation to accept)
        if st['state'] == 'pending' and st.get('next'):
            return st['next']
    if report.get('timeout') or not done:
        return f'`{watch}` (waits for the build and the dev deploy)'
    prod = next((st for st in report['stages'] if st['stage'] == 'prod'), None)
    if prod and prod.get('ahead'):
        return f'`magehand release {app} --dry-run`: dev runs commits production does not have yet'
    config = next((st for st in report['stages'] if st['stage'] == 'config'), {})
    if prod and prod.get('released') is False and config.get('prod'):  # a dev-only app has no deploy/prod/
        return f'when it is ready for production: `magehand release {app} --dry-run`'
    return None


def render_status(report):
    lines = [f'{report["app"]}  ({report["repo"]} main {report["commit"][:7]}: {report["subject"]})']
    width = max((len(st['stage']) for st in report['stages']), default=0) + 1
    for st in report['stages']:
        lines.append(f'  {st["stage"]:<{width}}{STATUS_MARK[st["state"]]} {st["text"]}')
    return '\n'.join(lines)


def code_repo(app):
    """OWNER/NAME of the app's code repo, or exits: an app built in homelab-apps has no main of its own."""
    if app.get('host') == 'railway':  # its repo is the checkout's, else the register's
        return f"{OWNER}/{remote_repo(app['root']) if app['root'] else (app['host_entry'].get('repo') or app['name'])}"
    spec = app['spec'].get('source') or {}
    source = spec.get('repo') or (remote_repo(app['root']) if app['root'] else None)
    if not source:
        die(f'{app["name"]} has no code repo (its image is built in homelab-apps), so there is no main to follow')
    return f'{OWNER}/{source}'


def status_target(name=None):
    """(app name, OWNER/REPO) for status, without loading the app's Deployment: a new app's checkout has none yet,
    and status is where it learns what's missing. A Railway app's repo is the register's (hosts.json `repo`, else
    the app's name) outside its checkout: it has no homelab-apps registration."""
    name = name or current_app()
    root = repo_root(name)
    entry = host_entry(name)
    if railway_now(entry, root):
        source = remote_repo(root) if root else (entry.get('repo') or name)
        return name, f'{OWNER}/{source}'
    spec, _ = registration_lookup(name)
    source = ((spec or {}).get('source') or {}).get('repo') or (remote_repo(root) if root else None)
    if not source:
        die(f'{name} is not registered yet and this is not its checkout: run `magehand status` in its repo'
            if spec is None else
            f'{name} has no code repo (its image is built in homelab-apps), so there is no main to follow')
    return name, f'{OWNER}/{source}'


def cmd_status(a):
    name, repo = status_target(scoped_app('status', a.app_flag or a.app))
    refresh_workflow()
    note_project_file()
    deadline = time.monotonic() + a.timeout * 60
    last = None
    # A Railway app's dev and production are Railway's, read from its GitHub Deployments: no kubectl, no
    # homelab-apps deploy PRs (homelab docs/plans/railway-hosted-apps.md, "The path of a change").
    entry = host_entry(name)
    railway = railway_now(entry, repo_root(name))
    if railway:
        entry = register_live(name, entry)

    def lifecycle_of():
        return railway_lifecycle_stages(repo, name, entry) if railway else lifecycle_stages(repo, name)
    lifecycle, polls, seen = lifecycle_of(), 0, None
    while True:
        report = (railway_collect_status(repo, name, entry) if railway else
                  collect_status(repo, name, cluster=not a.no_cluster))
        # Read again when main moved (a merge can add deploy/prod/ or change the blocks) or while a stage can
        # still change (a registration, an invitation or a repair can land mid-watch).
        if polls and (report['commit'] != seen or any(st['state'] in ('pending', 'failed', 'error') for st in lifecycle)):
            lifecycle = lifecycle_of()
        seen = report['commit']
        report['stages'] = lifecycle + report['stages']
        # Build and deploy count; dev and post-deploy count when readable (unknown is optional).
        states = [st['state'] for st in report['stages'] if st['stage'] in ('build', 'deploy', 'dev', 'post-deploy')]
        stopped = 'failed' in states or any(st['state'] == 'error' for st in report['stages'] if st not in lifecycle)
        waiting = [st['stage'] for st in report['stages'] if st['state'] == 'pending'
                   and (st['stage'] in ('build', 'deploy', 'dev', 'post-deploy') or st in lifecycle)]
        done = all(st == 'ok' for st in states if st != 'unknown') and len(
            [st for st in report['stages'] if st['stage'] in ('build', 'deploy') and st['state'] == 'ok']) == 2 \
            and not any(st['state'] in ('pending', 'error') for st in lifecycle)  # waiting, or not read yet
        if not a.watch or stopped or done:  # a repo-setup problem doesn't stop the watch: the deploy goes on
            break
        if time.monotonic() > deadline:
            report['timeout'] = True
            break
        text = render_status(report)
        if text != last:
            print(text, file=sys.stderr)
            last = text
        time.sleep(a.interval)
        polls += 1
    # production's rollout failing (the platform's Deployment) fails status too; it never holds up a dev watch
    failed = stopped or any(st['state'] in ('failed', 'error') for st in lifecycle) or any(
        st['stage'] == 'prod' and st['state'] == 'failed' for st in report['stages'])
    report['ok'] = done and not failed  # set up, registered, and built and deployed to dev for the newest commit
    report['next'] = status_next(report, failed, done)
    if a.json:
        print(json.dumps(report, indent=1))
    else:
        print(render_status(report))
        print(next_line(report['next']))
        if report.get('timeout'):
            print(f'magehand: still waiting after {a.timeout} min for: {", ".join(waiting) or "the dev deploy"}; '
                  'run it again to keep waiting', file=sys.stderr)
    sys.exit(1 if failed or report.get('timeout') else 0)


# --- release: cut an app's production release ----------------------------------------
# The second write magehand makes, to GitHub as the owner (through gh): a tag and release on the app's
# repo. The platform deploys production from the owner's published release vX.Y.Z (see `status`), so
# this only picks the version, writes the notes and refuses when the release would not deploy.

CONVENTIONAL = re.compile(r'^(\w+)(\([^)]*\))?(!)?:\s*(.*)$')
PR_SUFFIX = re.compile(r'\s*\(#(\d+)\)\s*$')
PR_MERGE = re.compile(r'^Merge pull request #(\d+)')
BREAKING_FOOTER = re.compile(r'^BREAKING[ -]CHANGE:', re.MULTILINE)
KINDS = (('breaking', 'Breaking changes'), ('feature', 'Features'), ('fix', 'Fixes'), ('other', 'Other changes'))
BUMP_OF = {'breaking': 'major', 'feature': 'minor', 'fix': 'patch', 'other': 'patch'}
# A finished run (the REST API's lowercase conclusion) that isn't a pass: the same rule as GREEN_CONCLUSIONS.
FAILED_CHECK = ('failure', 'cancelled', 'timed_out', 'startup_failure', 'action_required', 'stale')


def classify_change(subject, body='', labels=()):
    """(kind, number or None, title) of one commit on main: breaking | feature | fix | other, from a
    Conventional Commit prefix (`!` or a BREAKING CHANGE footer) or the PR's labels."""
    names = {str(label).lower() for label in labels}
    number = None
    merge = PR_MERGE.match(subject)
    if merge:  # a merge commit: the PR's title is the first line of its body
        number = int(merge.group(1))
        subject, body = (body or '').strip().splitlines()[0] if (body or '').strip() else subject, ''
    tail = PR_SUFFIX.search(subject)
    if tail:
        number = int(tail.group(1))
        subject = subject[:tail.start()]
    m = CONVENTIONAL.match(subject)
    kind_word = m.group(1).lower() if m else ''
    if (m and m.group(3)) or BREAKING_FOOTER.search(body or '') or names & {'breaking', 'breaking change'}:
        kind = 'breaking'
    elif kind_word == 'feat' or names & {'enhancement', 'feature'}:
        kind = 'feature'
    elif kind_word in ('fix', 'perf') or 'bug' in names:
        kind = 'fix'
    else:
        kind = 'other'
    return kind, number, subject


def spec_changes(old, new):
    """(removed, added): what a release takes out of or puts into deploy/app.yaml that an app's users or its
    data would notice: building blocks (by name and type) and the llm models they request."""
    def items(spec):
        found = {}
        for block, svc in ((spec or {}).get('services') or {}).items():
            svc = svc if isinstance(svc, dict) else {}  # noqa: PLW2901
            found[f'block {block} ({svc.get("type")})'] = None
            for model in svc.get('models') or []:
                found[f'model {model} of {block}'] = None
        return found
    before, after = items(old), items(new)
    return sorted(set(before) - set(after)), sorted(set(after) - set(before))


def next_version(tag, bump):
    """The tag after `tag` (None: no release yet, so v1.0.0) for a major | minor | patch bump."""
    m = re.match(r'^v(\d+)(?:\.(\d+))?(?:\.(\d+))?$', tag or '')
    if not m:
        return 'v1.0.0'
    major, minor, patch = (int(g or 0) for g in m.groups())
    if bump == 'major':
        return f'v{major + 1}.0.0'
    if bump == 'minor':
        return f'v{major}.{minor + 1}.0'
    return f'v{major}.{minor}.{patch + 1}'


def choose_bump(changes, removed, added, forced=None):
    """(bump, why) from the classified changes [(kind, number, title)] and the deploy/app.yaml delta. An
    explicit bump wins and is shown next to what was found."""
    def refs(kind):
        return ', '.join(f'#{n}' if n else f'"{t[:40]}"' for k, n, t in changes if k == kind)
    breaking = [c for c in changes if c[0] == 'breaking']
    features = [c for c in changes if c[0] == 'feature']
    if breaking or removed:
        found = 'major', ('breaking: ' + refs('breaking') if breaking else 'deploy/app.yaml removes ' + ', '.join(removed))
    elif features or added:
        found = 'minor', ('features: ' + refs('feature') if features else 'deploy/app.yaml adds ' + ', '.join(added))
    elif any(c[0] == 'fix' for c in changes) or not changes:
        found = 'patch', 'only fixes and other changes; no features or breaking changes found'
    else:  # nothing marks these as fixes or features: say it is a floor, not a finding
        found = 'patch', (f'{len(changes)} change{"" if len(changes) == 1 else "s"} with no feat/fix prefix or '
                          'label to read: a guess; pass --minor if they add features')
    if forced and forced != found[0]:
        return forced, f'{forced} as asked (the changes read as {found[0]}: {found[1]})'
    return found[0], f'{found[0]}: {found[1]}'


def release_notes(repo, previous, version, changes):
    """Markdown release notes grouped by kind, each change linking its PR."""
    lines = []
    for kind, heading in KINDS:
        mine = [c for c in changes if c[0] == kind]
        if mine:
            lines += [f'## {heading}', ''] + [
                f'- {t}' + (f' ([#{n}](https://github.com/{repo}/pull/{n}))' if n else '') for _, n, t in mine] + ['']
    if previous:
        lines.append(f'**Full changelog**: https://github.com/{repo}/compare/{previous}...{version}')
    return '\n'.join(lines).strip() + '\n'


def file_at(repo, path, ref):
    """(text, None) of a file at a ref, (None, None) when it is absent, (None, why) when it can't be read."""
    code, out, err = gh_probe('api', f'repos/{repo}/contents/{path}?ref={ref}')
    if code != 0:
        return (None, None) if '404' in err or 'Not Found' in err else (None, err or 'gh failed')
    try:
        listing = json.loads(out)
        if isinstance(listing, list):
            return json.dumps([f.get('name') for f in listing]), None
        return base64.b64decode(listing.get('content') or '').decode(), None
    except (ValueError, UnicodeDecodeError):
        return None, 'gh returned something unreadable'


def compare_commits(repo, base, head):
    """(commits, ahead_by, None) of base...head across every page of GitHub's comparison (it returns at most
    250 commits, and `ahead_by` is the whole count), or ([], 0, why) when a page can't be read or the
    result is incomplete: a release must not be versioned from part of its changes."""
    commits, ahead, page = [], 0, 1
    while page <= 30:
        found, err = gh_query('api', f'repos/{repo}/compare/{base}...{head}?per_page=100&page={page}')
        if err:
            return [], 0, f'could not compare {base} with main: {err}'
        ahead = found.get('ahead_by') or 0
        got = found.get('commits') or []
        commits += got
        if len(commits) >= ahead or len(got) < 100:
            break
        page += 1
    if len(commits) < ahead:
        return [], ahead, f'only {len(commits)} of the {ahead} commits since {base} could be read'
    return commits, ahead, None


def gh_pages(path, per_page=100, max_pages=10):
    """(items, None) of every page of a GitHub list endpoint, or ([], why): a read error, or a list still
    full after max_pages, is refused rather than used in part (reviews and commits are in date order, so the
    last page can overturn the first)."""
    items = []
    sep = '&' if '?' in path else '?'
    for page in range(1, max_pages + 1):
        found, err = gh_query('api', f'{path}{sep}per_page={per_page}&page={page}')
        if err:
            return [], err
        if not isinstance(found, list):
            return [], 'GitHub answered with something that is not a list'
        items += found
        if len(found) < per_page:
            return items, None
    return [], f'more than {per_page * max_pages} entries'


def production_approval(name):
    """(True | False, None), or (None, why): is `name` in homelab's production register
    (platform/prod-apps/apps.yaml)? A repo that still has a file per app in platform/prod-apps/apps/ is read
    too, so this works on either side of that move."""
    home = f'{OWNER}/homelab'
    text, err = file_at(home, 'platform/prod-apps/apps.yaml', 'main')
    if err:
        return None, err
    if text is not None:
        try:
            registered = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            return None, 'platform/prod-apps/apps.yaml is not valid YAML'
        return isinstance(registered, dict) and name in registered, None
    text, err = file_at(home, f'platform/prod-apps/apps/{name}.yaml', 'main')
    return (None, err) if err else (text is not None, None)


def main_checks_problems(repo, head):
    """Reasons main's own checks don't certify `head`: none ran, one failed or is running, or the Build
    workflow's push run (the security scan; its image job is skipped on a push) is missing or not green."""
    problems = []
    runs, total, page = [], None, 1
    while page <= 10:
        found, err = gh_query('api', f'repos/{repo}/commits/{head}/check-runs?per_page=100&page={page}')
        if err:
            return [f'could not read the checks of main: {err}']
        total = found.get('total_count', 0)
        runs += found.get('check_runs') or []
        if len(runs) >= total or not found.get('check_runs'):
            break
        page += 1
    if total is not None and len(runs) < total:  # a failing or running check may be in the part not read
        return [f'could only read {len(runs)} of the {total} checks on main {head[:7]}']
    if not runs:
        problems.append(f'no checks ran on main {head[:7]}: its security scan has not run')
    bad = [r.get('name') for r in runs if r.get('conclusion') in FAILED_CHECK]
    busy = [r.get('name') for r in runs if r.get('status') != 'completed']
    if bad:
        problems.append(f'main {head[:7]} has failing checks: {", ".join(bad)}')
    if busy:
        problems.append(f'main {head[:7]} still has checks running: {", ".join(busy)}')
    workflows, err = gh_query('api', f'repos/{repo}/actions/runs?head_sha={head}&per_page=100')
    if err:
        problems.append(f'could not read the workflow runs of main: {err}')
    else:
        pushes = [w for w in workflows.get('workflow_runs') or []
                  if w.get('path') == BUILD_WORKFLOW and w.get('event') == 'push']
        if not pushes:
            problems.append(f"the security scan of main {head[:7]} did not run (no push run of {BUILD_WORKFLOW})")
        elif not any(w.get('status') == 'completed' and w.get('conclusion') == 'success' for w in pushes):
            problems.append(f"the security scan of main {head[:7]} has not passed ({pushes[0].get('html_url', '')})")
    return problems


def read_spec(repo, ref, problems, required):
    """deploy/app.yaml at `ref`, parsed: {} when the file is absent and not required. A read or parse error
    is a problem, never an empty spec (an empty one would invent removals or hide them)."""
    text, err = file_at(repo, 'deploy/app.yaml', ref)
    if err:
        problems.append(f'could not read deploy/app.yaml at {ref[:12]}: {err}')
        return {}
    if text is None:
        if required:
            problems.append('deploy/app.yaml is missing on main (production needs deploy/app.yaml, base/ and prod/)')
        return {}
    try:
        return yaml.safe_load(text) or {}
    except yaml.YAMLError as error:
        problems.append(f'deploy/app.yaml at {ref[:12]} is not valid YAML: {str(error).splitlines()[0]}')
        return {}


def plan_release(repo, name, forced=None, cluster=True, wake=False, entry=None):
    """Everything `release` decides, from reads only: {app, repo, commit, previous, version, bump, why,
    changes, notes, problems, warnings}. A problem is a reason the release would not deploy. A Railway app
    (`entry`, its register entry, given only for an app read as a Railway app: load_app's host, which an app moving
    to Railway has once its main has the Railway layout) has no deploy/prod/: its dev is Railway's deploy of the
    commit. `required` lists the env: secrets and settings production must have (not the optional ones), and
    `secrets` those of them the last release didn't need."""
    railway = entry is not None
    problems, warnings = [], []
    commit, err = gh_query('api', f'repos/{repo}/commits/main')
    if err:
        die(f'cannot read {repo} through gh: {err} (is it yours, and are you signed in: `gh auth login`)')
    head = commit['sha']
    who, err = gh_query('api', 'user')
    if err or (who or {}).get('login') != OWNER:
        login = (who or {}).get('login') or 'nobody'
        problems.append(f'gh is signed in as {login}: only {OWNER}\'s release deploys production (`gh auth login`)'
                        if github_identity() == 'gh' else
                        f'the GITHUB_TOKEN here is {login}\'s (no gh): only {OWNER}\'s release deploys production, '
                        f'and only {OWNER} creates it')
    approved, err = production_approval(name)
    if err:
        problems.append(f'could not read the production approval of {name}: {err}')
    elif not approved:
        problems.append(f'{name} is not approved for production: add it to homelab platform/prod-apps/apps.yaml '
                        f'(the owner approves that PR; see the guide, "Going to production")')
    prod_dir, err = (True, None) if railway else file_at(repo, 'deploy/prod', head)
    if prod_dir is None:
        problems.append('deploy/prod/ is missing on main (production needs deploy/app.yaml, base/ and prod/)'
                        if not err else f'could not read deploy/prod: {err}')
    releases, err = gh_query('api', f'repos/{repo}/releases?per_page=20')
    if err:
        die(f'cannot read {repo} releases through gh: {err}')
    last = eligible_release(releases)
    previous = (last or {}).get('tag_name')
    changes, ahead, old_spec = [], 0, None
    if previous:
        commits, ahead, err = compare_commits(repo, previous, head)
        if err:
            problems.append(err)
        old_spec = read_spec(repo, previous, problems, required=False)
    else:
        commits, err = gh_pages(f'repos/{repo}/commits?sha={head}')
        if err:
            problems.append(f'could not read the history of main: {err}')
        ahead = len(commits)
    for c in commits:
        message = (c.get('commit') or {}).get('message') or ''
        subject, _, body = message.partition('\n')
        changes.append(classify_change(subject, body))
    new_spec = read_spec(repo, head, problems, required=True)
    removed, added = spec_changes(old_spec, new_spec) if previous else ([], [])
    before = railway_openbao_vars(old_spec) if previous else {}
    required = [var for var, kind in railway_openbao_vars(new_spec).items() if not kind['optional']] if railway else []
    # New names and names promoted from optional: production must have each before the release (a promotion too)
    secrets = [var for var in required if var not in before or before[var]['optional']]
    bump, why = choose_bump(changes, removed, added, forced) if previous else ('major', 'major: the first release')
    version = next_version(previous, bump)
    if previous and ahead == 0:
        problems.append(f'nothing new on main since {previous}')
    ref, err = gh_query('api', f'repos/{repo}/git/ref/tags/{version}')
    if ref and not err:
        problems.append(f'the tag {version} already exists (a draft or prerelease?): delete it or pick a bump')
    problems += main_checks_problems(repo, head)
    if railway:  # Railway's dev deploy of this commit, and its probe: the platform's deploy step checks both
        stages = {st['stage']: st for st in railway_collect_status(repo, name, entry, ref=head)['stages']}
        for stage in ('build', 'deploy', 'post-deploy'):
            st = stages.get(stage)
            if st is None:  # the probe runs once dev has the commit: the deploy's own problem says it hasn't
                continue
            if st.get('state') != 'ok':
                problems.append(f'{"dev" if stage == "deploy" else stage} of {head[:7]} is not done: {st["text"]}')
    else:
        # Wake a sleeping dev only for a real release that nothing else already refuses: a dry run stays read-only.
        stages = {st['stage']: st for st in collect_status(repo, name, cluster, ref=head,
                                                           wake=wake and not problems)['stages']}
        for stage in ('build', 'deploy'):
            if stages[stage]['state'] != 'ok':
                problems.append(f'{stage} of {head[:7]} is not done: {stages[stage]["text"]}')
        dev = stages.get('dev')
        if dev and dev['state'] in ('failed', 'pending'):
            problems.append(f'dev is not running {head[:7]}: {dev["text"]}')
        elif not dev or dev['state'] == 'unknown':
            warnings.append("dev's pods were not read (no kubectl, or --no-cluster): only its deploy PR merged")
    notes = release_notes(repo, previous, version, changes)
    plan = {'app': name, 'repo': repo, 'commit': head, 'previous': previous, 'version': version, 'bump': bump,
            'why': why, 'commits': ahead, 'changes': [{'kind': k, 'pr': n, 'title': t} for k, n, t in changes],
            'notes': notes, 'problems': problems, 'warnings': warnings}
    if railway:
        plan.update(host='railway', required=required, secrets=secrets)
    return plan


def railway_stored_keys(name, prod):
    """(the keys set in OpenBao's path for a Railway app's env, None), or (None, why it can't be read). An empty
    value counts as unset; a path that doesn't exist yet has no keys."""
    path = railway_secrets_path(name, prod)
    token = None if AGENT_TOKEN else saved_token()
    if not token:
        return None, 'not signed in (`magehand login`)'
    status, body = bao('GET', path.replace('/', '/data/', 1), token, soft=True)
    if status == 404:
        return set(), None
    if status == 200:
        data = ((body or {}).get('data') or {}).get('data')
        if isinstance(data, dict):
            return {key for key, value in data.items() if value not in (None, '')}, None
        return None, f'{path} is not a key-value secret'
    return None, (f'{OPENBAO} could not be reached' if status == 0 else
                  f'your sign-in may not read {path} (HTTP {status})' if status in (401, 403) else f'HTTP {status}')


def railway_release_secrets(plan):
    """The release's secrets gate (homelab docs/plans/railway-hosted-apps.md, "A new variable must never be a silent
    stall"): every required env: secret and setting must be in OpenBao's production path, or the release is
    refused. When the path can't be read, the ones new since the last release are left for the owner to confirm
    (plan['secrets']: the question, or --yes); when it can, nothing is asked."""
    where = railway_secrets_path(plan['app'], prod=True)
    if not plan.get('required'):
        plan['secrets'] = []
        return
    stored, why = railway_stored_keys(plan['app'], prod=True)
    if stored is None:
        if plan['secrets']:
            plan['warnings'].append(f'OpenBao {where} could not be read ({why}): production needs '
                                    f'{", ".join(plan["secrets"])} there (new since '
                                    f'{plan["previous"] or "nothing was released"}); you are asked before it is created')
        return
    plan['secrets'] = []
    missing = [var for var in plan['required'] if var not in stored]
    if missing:
        plan['problems'].append(f'production needs {", ".join(missing)} (deploy/app.yaml env:) in OpenBao {where}, '
                                'which has no value for them: the owner sets them there first')


def render_release(plan):
    lines = [f'{plan["app"]}  {plan["previous"] or "no release yet"} -> {plan["version"]}'
             f'  ({plan["repo"]} main {plan["commit"][:7]}, {plan["commits"]} commit'
             f'{"" if plan["commits"] == 1 else "s"})', f'  {plan["why"]}']
    lines += [f'  ! {w}' for w in plan['warnings']]
    lines += [f'  ✗ {p}' for p in plan['problems']]
    lines += ['', plan['notes'].rstrip()]
    return '\n'.join(lines)


def release_next(plan, refuse, created=False):
    """The next step after a release plan, naming its app (not whatever app the checkout is)."""
    if created and plan.get('host') == 'railway':
        return (f'`magehand status {plan["app"]}`: the platform moves the {PRODUCTION_BRANCH} branch to it once its '
                "gates pass, and Railway deploys production")
    if created:
        return f'`magehand status {plan["app"]}`: the platform deploys it to production within minutes'
    if refuse:
        return f'fix what blocks it (above), then `magehand release {plan["app"]} --dry-run` again'
    return (f'`magehand release {plan["app"]}` (it deploys {plan["app"]} to production: run it when the owner '
            'asks for the release)')


def cmd_release(a):
    agent_refuses('release', 'releasing to production')
    if sum(map(bool, (a.major, a.minor, a.patch))) > 1:
        usage('release', 'choose one of --major, --minor, --patch')
    forced = 'major' if a.major else 'minor' if a.minor else 'patch' if a.patch else None
    app = app_here(scoped_app('release', a.app_flag or a.app, why='it would release that app to production'))
    plan = plan_release(code_repo(app), app['name'], forced, cluster=not a.no_cluster, wake=not a.dry_run,
                        entry=app.get('host_entry') if app.get('host') == 'railway' else None)
    if plan.get('host') == 'railway':
        railway_release_secrets(plan)
    plan['created'] = False
    refuse = f'not releasing {plan["version"]}: ' + '; '.join(plan['problems']) if plan['problems'] else None
    plan['next'] = release_next(plan, refuse)
    if a.dry_run or refuse:
        if a.json:
            print(json.dumps(plan, indent=1))
        else:
            print(render_release(plan))
            print(next_line(plan['next']))
        if refuse:
            print(f'magehand: {refuse}', file=sys.stderr)
        sys.exit(1 if refuse else 0)
    if not a.json:
        print(render_release(plan))
    if plan.get('secrets') and not a.yes:  # OpenBao couldn't be read: only the owner knows the new ones are set
        where = railway_secrets_path(plan['app'], prod=True)
        if not sys.stdin.isatty():
            die(f'not a terminal: production needs {", ".join(plan["secrets"])} in OpenBao {where}; once they are '
                'set, run it again with --yes')
        if input(f'\nProduction needs {", ".join(plan["secrets"])} in OpenBao {where} (new since '
                 f'{plan["previous"] or "nothing was released"}). Are they set? [y/N] ').strip().lower() not in ('y', 'yes'):
            die(f'cancelled; nothing was created. Set them in {where}, then `magehand release {plan["app"]}` again')
    if a.confirm:
        if not sys.stdin.isatty():
            die('not a terminal: drop --confirm (a release that passes every check is created without asking)')
        if input(f'\nCreate release {plan["version"]} of {plan["repo"]} (deploys {plan["app"]} to production)? '
                 '[y/N] ').strip().lower() not in ('y', 'yes'):
            die('cancelled; nothing was created')
    code, out, err = gh_cli('release', 'create', plan['version'], '-R', plan['repo'], '--target', plan['commit'],
                            '--title', plan['version'], '--notes-file', '-', stdin=plan['notes'])
    if code != 0:
        die(f'gh could not create the release: {err}')
    plan['created'], plan['url'] = True, out.strip()
    plan['next'] = release_next(plan, None, created=True)
    if a.json:
        print(json.dumps(plan, indent=1))
    else:
        print(f'released {plan["version"]}: {plan["url"]}')
        print(next_line(plan['next']))


# --- new: start an app's repo --------------------------------------------------------
# A write magehand makes, to GitHub as the owner (never to the homelab): the
# app's private repo from the template, with the homelab bot as a collaborator.

OWNER = APPS_REPO.split('/')[0]
TEMPLATE_REPO = f'{OWNER}/homelab-app-template'
DESIGNER_TEMPLATE = f'{OWNER}/designer-project-template'
# The automation's GitHub account, by its number: its name can change (homelab#1320), and a freed name can be anyone's.
BOT_ID = 334040262
BOT_NAME = []  # its login, once this run has asked
APP_NAME = re.compile(r'^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$')  # homelab-apps validate.yaml
# The platform's names (homelab scripts/sync-prod-apps.py RESERVED, homelab-apps validate.yaml: an app's name is
# its namespace and its host, so these would collide; a homelab test checks every platform host is there) and the
# platform's own repos.
RESERVED = {'argocd', 'authentik', 'cloudflared', 'external-secrets', 'ingress', 'kyverno', 'litellm', 'outbound-mail',
            'monitoring', 'openbao', 'openclaw', 'trivy-system', 'default', 'agent-app-groups', 'auth', 'llm', 'www',
            'tunnel-test', 'mail', 'api', 'status', 'object-storage', 'files', 'files-dev', 'github-hooks', 'lab-facts',
            'sablier', 'grafana', 'prometheus', 'alertmanager', 'hooks', 'staging', 'db-access', 'hindsight',
            'mcp-clients', 'mcp-jwks', 'outage-test', 'allspark', 'ci', 'platform-backups',
            'homelab', 'homelab-apps', 'homelab-app-template', 'homelab-events', 'magehand'}


GITHUB_API = 'https://api.github.com/'
# The `gh pr list --json` fields magehand reads, as GraphQL: the same names and shapes gh returns.
PR_LIST_FIELDS = {'number': 'number', 'state': 'state', 'mergedAt': 'mergedAt', 'title': 'title', 'body': 'body',
                  'statusCheckRollup': 'commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) '
                                       '{ nodes { __typename ... on CheckRun { name status conclusion startedAt } '
                                       '... on StatusContext { context state createdAt } } } } } } }'}


def github_request(method, path, body=None, accept='application/vnd.github+json'):
    """(HTTP status, text) of GitHub's API at `path` (relative to api.github.com, never another host), with
    GITHUB_TOKEN or GH_TOKEN."""
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    headers = {'Authorization': f'Bearer {token}', 'Accept': accept, 'X-GitHub-Api-Version': '2022-11-28',
               'User-Agent': 'magehand'}
    if body is not None:
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(GITHUB_API + path.lstrip('/'), method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310  # fixed https URL (api.github.com)
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(errors='replace')


JQ_PATHS = re.compile(r'^\s*(\.[A-Za-z_][A-Za-z0-9_]*)+(\s*,\s*(\.[A-Za-z_][A-Za-z0-9_]*)+)*\s*$')


def jq_paths(expr, value):
    """gh's output for `--jq EXPR` when EXPR is plain paths, comma-separated (`.a.b, .c`), the only filters
    magehand uses: each value on its own line, a string as is, anything else as JSON."""
    lines = []
    for path in expr.split(','):
        found = value
        for key in path.strip()[1:].split('.'):
            found = found.get(key) if isinstance(found, dict) else None
        lines.append(found if isinstance(found, str) else json.dumps(found))
    return '\n'.join(lines) + '\n'


def gh_api_read(args):
    """`gh api ...` for a read, through GitHub's API with the token: (status, stdout, stderr) as gh gives them,
    or None for a call it doesn't do (a write, a mutation, an option it doesn't know)."""
    path, accept, fields, jq, rest = None, 'application/vnd.github+json', {}, None, list(args[1:])
    while rest:
        arg = rest.pop(0)
        if arg == '-H' and rest:
            name, _, value = rest.pop(0).partition(':')
            if name.strip().lower() != 'accept':
                return None
            accept = value.strip()
        elif arg in ('-f', '-F') and rest:
            key, _, value = rest.pop(0).partition('=')
            fields[key] = int(value) if arg == '-F' and re.match(r'^-?\d+$', value) else value
        elif arg == '--jq' and rest:
            jq = rest.pop(0)
            if not JQ_PATHS.match(jq):
                return None  # a filter only gh's jq does: never a guess
        elif arg.startswith('-') or path:
            return None  # -X (a write), --paginate, ...: only gh does those
        else:
            path = arg
    if not path:
        return None
    if path == 'graphql':
        query = fields.pop('query', '')
        if not query or query.lstrip().startswith('mutation'):
            return None
        code, text = github_request('POST', 'graphql', {'query': query, 'variables': fields})
        try:
            if code == 200 and json.loads(text).get('errors'):
                return 1, '', json.loads(text)['errors'][0].get('message', 'GraphQL error')
        except (ValueError, AttributeError):
            return 1, '', 'GitHub returned something that is not JSON'
    elif fields:
        return None  # gh sends fields as a POST: a write
    else:
        code, text = github_request('GET', path, accept=accept)
    if not 200 <= code < 300:
        try:
            message = json.loads(text).get('message') or 'error'
        except (ValueError, AttributeError):
            message = 'error'
        return 1, '', f'{message} (HTTP {code})'
    if jq:
        try:
            text = jq_paths(jq, json.loads(text))
        except ValueError:
            return 1, '', 'GitHub returned something that is not JSON'
    return 0, text, ''


def gh_pr_list(args):
    """`gh pr list -R OWNER/REPO --head BRANCH --state all --limit N --json FIELDS` through GraphQL with the
    token, in gh's JSON shape; None for any other form."""
    opts, rest = {}, list(args[2:])
    while rest:
        arg = rest.pop(0)
        if arg not in ('-R', '--head', '--state', '--limit', '--json') or not rest:
            return None
        opts[arg] = rest.pop(0)
    fields = opts.get('--json', '').split(',')
    if '-R' not in opts or '--head' not in opts or opts.get('--state', 'open') != 'all' \
            or not all(f in PR_LIST_FIELDS for f in fields):
        return None
    owner, name = opts['-R'].split('/', 1)
    query = ('query($owner: String!, $name: String!, $head: String!, $n: Int!) { repository(owner: $owner, '
             'name: $name) { pullRequests(headRefName: $head, first: $n, orderBy: {field: CREATED_AT, '
             'direction: DESC}) { nodes { ' + ' '.join(PR_LIST_FIELDS[f] for f in fields) + ' } } } }')
    found = gh_api_read(['api', 'graphql', '-f', f'query={query}', '-f', f'owner={owner}', '-f', f'name={name}',
                         '-f', f'head={opts["--head"]}', '-F', f'n={int(opts.get("--limit", "30"))}'])
    if found[0] != 0:
        return found
    nodes = ((((json.loads(found[1]).get('data') or {}).get('repository') or {}).get('pullRequests') or {})
             .get('nodes') or [])
    prs = []
    for node in nodes:
        pr = {f: node.get(f) for f in fields if f != 'statusCheckRollup'}
        if 'statusCheckRollup' in fields:
            commits = (node.get('commits') or {}).get('nodes') or [{}]
            rollup = ((commits[-1].get('commit') or {}).get('statusCheckRollup') or {})
            pr['statusCheckRollup'] = ((rollup.get('contexts') or {}).get('nodes') or [])
        prs.append(pr)
    return 0, json.dumps(prs), ''


NO_GH = 'the GitHub CLI (gh) is not installed'
TOKEN_ONLY = ' (with only GITHUB_TOKEN, magehand reads GitHub but cannot do this)'


def github_env_token():
    return os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')


def github_identity():
    """What GitHub access magehand is using, for a message: 'gh' (signed in), or 'token' (GITHUB_TOKEN, no gh)."""
    return 'token' if github_env_token() and not shutil.which('gh') else 'gh'


def gh_without_gh(args):
    """What `gh ARGS` would give, on a machine with a GitHub token and no gh (the agents' VM: GitHub through the
    bot's GITHUB_TOKEN, no gh by design). Reads only, None for anything else: magehand's writes (a release, a
    PR marked ready, a repo) go through gh, as whoever it is signed in as."""
    if not (os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')):
        return None
    if args[:1] == ('api',):
        return gh_api_read(args)
    if args[:2] == ('pr', 'list'):
        return gh_pr_list(args)
    return None


def gh_cli(*args, stdin=None, timeout=60):
    """`gh ARGS` as the signed-in user: (exit status, stdout, stderr). Without gh, a read goes to GitHub's
    API with GITHUB_TOKEN (gh_without_gh). A gh that doesn't answer in `timeout` seconds raises TimeoutExpired."""
    if not shutil.which('gh'):
        found = None if stdin is not None else gh_without_gh(args)
        if found is not None:
            return found
        die('needs the GitHub CLI: `brew install gh`, then `gh auth login`' + (TOKEN_ONLY if github_env_token() else ''))
    out = subprocess.run(['gh', *args], capture_output=True, text=True, timeout=timeout, input=stdin)  # nosec B603 B607  # gh on PATH, no shell  # noqa: PLW1510
    return out.returncode, out.stdout, out.stderr.strip()


# The ruleset every app code repo carries (the same as homelab's "main: owner approves"): a PR needs one
# approval of its latest push, so a merge is a pause for the owner; repo admins (the owner) can bypass it
# through a pull request. The homelab bot's review (as the bot) or the owner's own approval satisfies it.
RULESET = {
    'name': 'main: owner approves', 'target': 'branch', 'enforcement': 'active',
    'conditions': {'ref_name': {'include': ['~DEFAULT_BRANCH'], 'exclude': []}},
    'rules': [{'type': 'pull_request', 'parameters': {
        'required_approving_review_count': 1, 'dismiss_stale_reviews_on_push': True, 'required_reviewers': [],
        'require_code_owner_review': False, 'require_last_push_approval': True,
        'required_review_thread_resolution': False, 'require_extra_approval_for_unattributed_changes': True,
        'allowed_merge_methods': ['squash']}}],
    'bypass_actors': [{'actor_id': 5, 'actor_type': 'RepositoryRole', 'bypass_mode': 'pull_request'}],
}


# The checks every app PR must pass before it merges. The template's .github/workflows/build.yaml is one job,
# `platform`, calling homelab-apps' app.yaml (homelab#731), so each check is `platform / <its job> / <check>`:
# the security scan, `image / result` (it passes only when every job of the image build did) and the static
# checks (homelab#611). The ruleset requiring them has no bypass (as homelab's own "main: checks must pass"):
# the owner's bypass of the approval never skips CI.
REQUIRED_CHECKS = ('platform / security / scan', 'platform / image / result', 'platform / checks / pre-commit')
REQUIRED_NAMES = ', '.join(REQUIRED_CHECKS[:-1]) + ' and ' + REQUIRED_CHECKS[-1]
CHECKS_RULESET = {
    'name': 'main: checks must pass', 'target': 'branch', 'enforcement': 'active',
    'conditions': {'ref_name': {'include': ['~DEFAULT_BRANCH'], 'exclude': []}},
    'rules': [{'type': 'deletion'}, {'type': 'non_fast_forward'},
              {'type': 'required_status_checks', 'parameters': {
                  'required_status_checks': [{'context': check} for check in REQUIRED_CHECKS],
                  'strict_required_status_checks_policy': False, 'do_not_enforce_on_create': False}}],
    'bypass_actors': [],
}


def ruleset_problems(ruleset):
    """Why a ruleset named like ours would not give the approval pause (a list, empty when it would): not
    active, or no approving review. Whether it applies to the default branch is asked of GitHub
    (ruleset_status), not worked out from its include/exclude patterns."""
    found = []
    if ruleset.get('enforcement') != 'active':
        found.append(f"enforcement is {ruleset.get('enforcement')!r}, not 'active'")
    rules = [r for r in ruleset.get('rules') or [] if r.get('type') == 'pull_request']
    if not rules or int((rules[0].get('parameters') or {}).get('required_approving_review_count') or 0) < 1:
        found.append('it does not require an approving review')
    return found


def gh_json_pages(path, per_page=100, max_pages=20):
    """(items, None) from every page of a GitHub list endpoint, or (None, reason) if any page can't be read
    (no gh, an HTTP error, bad JSON, or more than max_pages pages: never a partial answer)."""
    items = []
    for page in range(1, max_pages + 1):
        code, out, err = gh_probe('api', f'{path}?per_page={per_page}&page={page}')
        if code != 0:
            return None, err or 'gh api failed'
        try:
            got = json.loads(out or '[]')
        except ValueError:
            return None, 'unreadable answer from GitHub'
        items += got
        if len(got) < per_page:
            return items, None
    return None, f'more than {max_pages * per_page} entries'


def ruleset_status(repo):
    """(state, detail) of the repo's approval ruleset: 'ok', 'missing', 'weak' (detail says why) or None when it
    could not be read (no gh, no admin, rate limit, network: detail has the reason)."""
    code, out, err = gh_probe('api', f'repos/{repo}/rulesets')
    if code != 0:
        return None, err or 'gh api failed'
    try:
        listed = [r for r in json.loads(out or '[]') if r.get('name') == RULESET['name']]
    except ValueError:
        return None, 'unreadable answer from GitHub'
    if not listed:
        return 'missing', ''
    code, out, err = gh_probe('api', f"repos/{repo}/rulesets/{listed[0]['id']}")
    if code != 0:
        return None, err or 'gh api failed'
    try:
        problems = ruleset_problems(json.loads(out))
    except ValueError:
        return None, 'unreadable answer from GitHub'
    # The rules GitHub applies to the default branch today (includes, excludes and ref patterns resolved).
    code, out, err = gh_probe('api', f'repos/{repo}', '--jq', '.default_branch')
    branch = out.strip()
    if code == 0 and branch:
        rules, err = gh_json_pages(f'repos/{repo}/rules/branches/{urllib.parse.quote(branch, safe="")}')
        if rules is None:
            return None, err
    if code != 0 or not branch:
        return None, err or 'could not read the default branch'
    applied = [r for r in rules if r.get('ruleset_id') == listed[0]['id']]
    if not any(r.get('type') == 'pull_request' for r in applied):
        problems.append(f'it does not apply to the default branch ({branch})')
    return ('weak', '; '.join(problems)) if problems else ('ok', '')


def default_branch_rules(repo):
    """(branch, rules, None) with the rules GitHub applies to the repo's default branch (any ruleset's, includes
    and excludes resolved), or (None, None, reason) when they can't be read."""
    code, out, err = gh_probe('api', f'repos/{repo}', '--jq', '.default_branch')
    branch = out.strip()
    if code != 0 or not branch:
        return None, None, err or 'could not read the default branch'
    rules, err = gh_json_pages(f'repos/{repo}/rules/branches/{urllib.parse.quote(branch, safe="")}')
    return (branch, rules, None) if rules is not None else (None, None, err)


def checks_status(repo):
    """(state, detail) of the checks a merge waits for: 'ok' when the default branch requires every
    REQUIRED_CHECKS context through rulesets nobody can bypass, 'missing' when it requires none of them, 'weak'
    (detail says why) otherwise, or None when it could not be read (detail has the reason). Any ruleset counts,
    whatever its name: it is what GitHub enforces that matters."""
    branch, rules, err = default_branch_rules(repo)
    if rules is None:
        return None, err
    required = {}  # context -> the ruleset that requires it
    for rule in rules:
        if rule.get('type') == 'required_status_checks':
            for check in (rule.get('parameters') or {}).get('required_status_checks') or []:
                required.setdefault(check.get('context'), rule.get('ruleset_id'))
    missing = [check for check in REQUIRED_CHECKS if check not in required]
    if len(missing) == len(REQUIRED_CHECKS):
        return 'missing', ''
    problems = [f"{', '.join(missing)} not required on {branch}"] if missing else []
    for ruleset_id in sorted({required[check] for check in REQUIRED_CHECKS if check in required}, key=str):
        code, out, err = gh_probe('api', f'repos/{repo}/rulesets/{ruleset_id}')
        if code != 0:
            return None, err or 'gh api failed'
        try:
            ruleset = json.loads(out)
        except ValueError:
            return None, 'unreadable answer from GitHub'
        # GitHub sends bypass_actors only to callers who can edit the ruleset: without it, a bypass can't be
        # ruled out (unknown, as for the approval ruleset), never taken as an empty list.
        if 'bypass_actors' not in ruleset:
            return None, f"ruleset '{ruleset.get('name')}': its bypass list needs admin to read"
        if ruleset['bypass_actors']:
            problems.append(f"ruleset '{ruleset.get('name')}' lets someone merge past the checks (bypass list)")
    return ('weak', '; '.join(problems)) if problems else ('ok', '')


def bot_access(repo):
    """(state, detail) of the homelab bot on the repo: 'write' (write, maintain or admin), 'read' (a collaborator
    that can't push), 'invited' (an invitation is pending), 'missing', or None when it could not be read (no gh,
    no admin, rate limit, network: detail has the reason). A request for the bot's review only works on 'write':
    on the others `gh pr edit --add-reviewer` exits 0 and adds nobody."""
    bot, err = bot_lookup()
    if not bot:
        return None, err
    code, _, err = gh_probe('api', f'repos/{repo}/collaborators/{bot}')
    if code == 0:
        # permission is the legacy level (maintain reads as write, triage as read); role_name is the role itself.
        code, out, err = gh_probe('api', f'repos/{repo}/collaborators/{bot}/permission', '--jq',
                                  '.permission, .role_name')
        if code != 0:
            return None, err or 'gh api failed'
        levels = [level for level in out.split() if level != 'null']
        return ('write', '') if set(levels) & {'admin', 'maintain', 'write', 'push'} else ('read', ' '.join(levels))
    if code is None or 'HTTP 404' not in err:
        return None, err or 'gh api failed'
    invitations, err = gh_json_pages(f'repos/{repo}/invitations')
    if invitations is None:
        return None, err
    pending = [i for i in invitations if (i.get('invitee') or {}).get('login', '').lower() == bot.lower()]
    if pending:
        return 'invited', pending[0].get('permissions') or ''
    return 'missing', ''


def ensure_bot(repo):
    """Make sure the homelab bot can write to the repo: 'collaborator' (it already can), 'invited' (an invitation
    is pending: new, renewed, or raised from read to write). Dies when GitHub refuses the invitation."""
    state, _ = bot_access(repo)
    if state == 'write':
        print(f'{bot_login()}: already a collaborator with write', file=sys.stderr)
        return 'collaborator'
    # PUT invites a missing bot, raises a read-only one to write and renews a pending invitation.
    code, _, err = gh_cli('api', '-X', 'PUT', f'repos/{repo}/collaborators/{bot_login()}', '-f', 'permission=push')
    if code != 0:
        die(f'cannot invite {bot_login()} to {repo}: {err or "gh api failed"}')
    if state == 'read':
        print(f'{bot_login()}: raised from read to write', file=sys.stderr)
        return 'collaborator'
    print(f'{bot_login()}: {"invitation renewed" if state == "invited" else "invited"} with write; the homelab bot accepts it '
          'within about 5 minutes', file=sys.stderr)
    return 'invited'


def ensure_ruleset(repo):
    """Make sure the repo has the approval ruleset: 'exists', 'created', 'weak' or 'failed' (a warning, not an
    error: the owner can fix it by hand). An existing ruleset is never changed: if it is weaker than ours
    (disabled, another branch, no approval needed) it says so."""
    state, detail = ruleset_status(repo)
    if state == 'ok':
        print(f"{repo}: ruleset '{RULESET['name']}' already there", file=sys.stderr)
        return 'exists'
    if state == 'weak':
        print(f"{repo}: ruleset '{RULESET['name']}' exists but would not pause a merge ({detail}); fix it in the "
              "repo's Settings > Rules (magehand leaves an existing ruleset alone)", file=sys.stderr)
        return 'weak'
    if state == 'missing':
        code, _, detail = gh_cli('api', '-X', 'POST', f'repos/{repo}/rulesets', '--input', '-', stdin=json.dumps(RULESET))
        if code == 0:
            print(f"{repo}: ruleset '{RULESET['name']}' added (a PR needs one approval; you can bypass it as admin)",
                  file=sys.stderr)
            return 'created'
    print(f"{repo}: could not add the ruleset '{RULESET['name']}' ({detail or 'gh api failed'}); "
          'PRs can merge without a review until it exists', file=sys.stderr)
    return 'failed'


def platform_checks_call(text):
    """The ref of homelab-apps' checks.yaml that a workflow's job calls (`jobs.<id>.uses`, parsed: a comment or a
    string elsewhere doesn't count), or None; None for a workflow that isn't valid YAML."""
    return workflow_call_ref(text, CHECKS_WORKFLOW)


def workflow_call_ref(text, workflow):
    """The ref at which a workflow's job calls homelab-apps' `workflow` (a path under .github/workflows), or None."""
    try:
        flow = yaml.safe_load(text or '')
    except yaml.YAMLError:
        return None
    jobs = flow.get('jobs') if isinstance(flow, dict) and isinstance(flow.get('jobs'), dict) else {}
    prefix = f'{APPS_REPO}/{workflow}@'
    for job in jobs.values():
        uses = job.get('uses') if isinstance(job, dict) else None
        if isinstance(uses, str) and uses.startswith(prefix) and len(uses) > len(prefix):
            return uses[len(prefix):]
    return None


def ensure_checks(repo):
    """Make sure a merge waits for the required checks: 'exists', 'created', 'weak' or 'failed' (a warning, as
    for the approval ruleset). Adds the ruleset only when no rule requires any of them; never changes one."""
    state, detail = checks_status(repo)
    name = CHECKS_RULESET['name']
    if state == 'ok':
        print(f"{repo}: the checks {REQUIRED_NAMES} are already required", file=sys.stderr)
        return 'exists'
    if state == 'weak':
        print(f"{repo}: required checks are incomplete ({detail}); fix it in the repo's Settings > Rules "
              "(magehand leaves an existing ruleset alone)", file=sys.stderr)
        return 'weak'
    if state == 'missing':
        code, _, detail = gh_cli('api', '-X', 'POST', f'repos/{repo}/rulesets', '--input', '-',
                                 stdin=json.dumps(CHECKS_RULESET))
        if code == 0:
            print(f"{repo}: ruleset '{name}' added (a PR merges only when {REQUIRED_NAMES} pass; "
                  'nobody can bypass it)', file=sys.stderr)
            return 'created'
    print(f"{repo}: could not add the ruleset '{name}' ({detail or 'gh api failed'}); PRs can merge with failing "
          'checks until it exists', file=sys.stderr)
    return 'failed'


# A Railway app's production environment deploys the `production` branch, so whoever moves it deploys production
# (homelab docs/plans/railway-hosted-apps.md). Nobody may create, update or delete it but the owner (the admin role)
# and the lab's deploy step, which moves it as the homelab bot on the owner's release. The builder has the same write
# role as the bot, so the bypass names the bot's account, not a role. Creation matters: before the first release the
# branch doesn't exist, and whoever pushes it first deploys production.
PRODUCTION_BRANCH = 'production'
PRODUCTION_RULESET = {
    'name': "production: owner's release only", 'target': 'branch', 'enforcement': 'active',
    'conditions': {'ref_name': {'include': [f'refs/heads/{PRODUCTION_BRANCH}'], 'exclude': []}},
    'rules': [{'type': 'creation'}, {'type': 'update'}, {'type': 'deletion'}, {'type': 'non_fast_forward'}],
    'bypass_actors': [{'actor_id': 5, 'actor_type': 'RepositoryRole', 'bypass_mode': 'always'}],  # + the bot's account
}
PRODUCTION_RULES = ('creation', 'update', 'deletion')


def production_ruleset_problems(ruleset):
    """Why a ruleset named like PRODUCTION_RULESET would not keep `production` to the owner and the deploy step
    (a list, empty when it would): not active, not on refs/heads/production, a rule missing, a bypass for
    anyone else, or none for the bot. None when its bypass list can't be read (GitHub
    sends it only to an admin)."""
    found = []
    if ruleset.get('enforcement') != 'active':
        found.append(f"enforcement is {ruleset.get('enforcement')!r}, not 'active'")
    include = ((ruleset.get('conditions') or {}).get('ref_name') or {}).get('include') or []
    if f'refs/heads/{PRODUCTION_BRANCH}' not in include:
        found.append(f'it does not apply to the {PRODUCTION_BRANCH} branch')
    types = {rule.get('type') for rule in ruleset.get('rules') or []}
    missing = [rule for rule in PRODUCTION_RULES if rule not in types]
    if missing:
        found.append(f'it does not restrict {", ".join(missing)}')
    if 'bypass_actors' not in ruleset:
        return None
    actors = {(actor.get('actor_id'), actor.get('actor_type')) for actor in ruleset['bypass_actors'] or []}
    if actors - {(5, 'RepositoryRole'), (BOT_ID, 'User')}:
        found.append('its bypass list lets others than the owner and the deploy step through')
    if (BOT_ID, 'User') not in actors:
        found.append("the homelab bot (the deploy step) is not on its bypass list, so a release never reaches production")
    return found


def production_ruleset_status(repo):
    """(state, detail) of the repo's `production` ruleset: 'ok', 'missing', 'weak' (detail says why) or None when
    it could not be read (no gh, no admin, rate limit, network: detail has the reason)."""
    listed, err = gh_json_pages(f'repos/{repo}/rulesets')
    if listed is None:
        return None, err
    listed = [r for r in listed if isinstance(r, dict) and r.get('name') == PRODUCTION_RULESET['name']]
    if not listed:
        return 'missing', ''
    code, out, err = gh_probe('api', f"repos/{repo}/rulesets/{listed[0]['id']}")
    if code != 0:
        return None, err or 'gh api failed'
    try:
        ruleset = json.loads(out)
    except ValueError:
        return None, 'unreadable answer from GitHub'
    problems = production_ruleset_problems(ruleset)
    if problems is None:
        return None, 'its bypass list needs admin to read'
    return ('weak', '; '.join(problems)) if problems else ('ok', '')


def ensure_production_ruleset(repo):
    """Make sure a Railway app's repo keeps `production` to the owner and the deploy step: 'exists', 'created',
    'weak', 'unknown' (the rulesets couldn't be read, so it may be there) or 'failed' (a warning, as for the other
    rulesets). An existing ruleset is never changed."""
    state, detail = production_ruleset_status(repo)
    name = PRODUCTION_RULESET['name']
    if state is None:  # never add one blind: it may exist, and a second would be a duplicate
        print(f"{repo}: could not read its rulesets ({detail or 'gh api failed'}), so whether '{name}' is there is "
              'unknown', file=sys.stderr)
        return 'unknown'
    if state == 'ok':
        print(f"{repo}: ruleset '{name}' already there", file=sys.stderr)
        return 'exists'
    if state == 'weak':
        print(f"{repo}: ruleset '{name}' exists but would not keep {PRODUCTION_BRANCH} to your releases ({detail}); "
              "fix it in the repo's Settings > Rules (magehand leaves an existing ruleset alone)", file=sys.stderr)
        return 'weak'
    if state == 'missing':
        body = dict(PRODUCTION_RULESET, bypass_actors=PRODUCTION_RULESET['bypass_actors'] + [
            {'actor_id': BOT_ID, 'actor_type': 'User', 'bypass_mode': 'always'}])
        code, _, detail = gh_cli('api', '-X', 'POST', f'repos/{repo}/rulesets', '--input', '-', stdin=json.dumps(body))
        if code == 0:
            print(f"{repo}: ruleset '{name}' added (only you and the deploy step, the homelab bot, may create, move or "
                  f'delete {PRODUCTION_BRANCH})', file=sys.stderr)
            return 'created'
    print(f"{repo}: could not add the ruleset '{name}' ({detail or 'gh api failed'}); anyone who can push may "
          f'deploy production by pushing {PRODUCTION_BRANCH} until it exists', file=sys.stderr)
    return 'failed'


def production_steps(repo, production):
    """What the production ruleset leaves you, from ensure_production_ruleset's result."""
    name = PRODUCTION_RULESET['name']
    if production == 'weak':
        return [f"do:    fix the ruleset '{name}' in the repo's Settings > Rules: only the admin role and the homelab bot may "
                f'create, move or remove the {PRODUCTION_BRANCH} branch (magehand leaves an existing ruleset alone)']
    if production == 'failed':
        # --host railway: until the register lists the app, a rerun without it would resolve to the lab and skip this.
        return [f"do:    add the ruleset '{name}' (only an admin can): run `magehand new {repo.split('/', 1)[1]} "
                "--host railway --no-clone` again, or add it in Settings > Rules"]
    if production == 'unknown':
        return [f"run:   magehand new {repo.split('/', 1)[1]} --no-clone --host railway   # its rulesets could not be "
                f"read just now: this reads them again and adds '{name}' only if it is missing"]
    return []


# GitHub's security alerts (Dependabot alerts only, never its update PRs: Renovate is the one source of dependency
# PRs). Renovate's `vulnerabilityAlerts` reads them, transitive lockfile entries included, and opens a fix at once,
# outside its schedule; with them off an advisory reaches nobody until a scan fails the builds (homelab, cross-spawn,
# 2026-12-01). A repo starts with them off.
def ensure_alerts(repo):
    """Make sure the repo's security alerts are on: 'exists', 'enabled' or 'failed' (a warning, as for the
    rulesets: only an admin can). Read first, so a re-run changes nothing."""
    code, _, err = gh_cli('api', f'repos/{repo}/vulnerability-alerts')
    if code == 0:
        print(f'{repo}: security alerts already on', file=sys.stderr)
        return 'exists'
    code, _, err = gh_cli('api', '-X', 'PUT', f'repos/{repo}/vulnerability-alerts')
    if code == 0:
        print(f"{repo}: security alerts on (Renovate's security PRs read them)", file=sys.stderr)
        return 'enabled'
    print(f"{repo}: could not turn on security alerts ({err or 'gh api failed'}); a vulnerable dependency gets no "
          'Renovate fix until a scan fails', file=sys.stderr)
    return 'failed'


def alerts_status(repo, admin):
    """'on', 'off' or None (can't tell). GitHub answers 404 both for alerts that are off and for an account that may
    not read the setting, so 'off' only for an admin: never a false alarm."""
    if not admin:
        return None
    code, _, err = gh_probe('api', f'repos/{repo}/vulnerability-alerts')
    if code == 0:
        return 'on'
    return 'off' if 'HTTP 404' in (err or '') else None


def alerts_steps(repo, alerts):
    """What turning on the security alerts leaves you, from ensure_alerts' result."""
    if alerts == 'failed':
        return [f'run:   gh api -X PUT repos/{repo}/vulnerability-alerts   # security alerts (only an admin can)']
    return []


# --- the scaffold: a deployable app on day one -----------------------------------------
# `new` writes these into the repo's checkout when they are missing (never over a file that exists), so the
# first PR can register the app and create its blocks before any feature code. The app is a small Python
# server (stdlib only) with /healthz, laid out like the platform's other apps; replace it freely.

SCAFFOLD_PYTHON = ('python:3.14-alpine@sha256:'
                   'a18b20ad69e74df6cf6d2e1b1a260d7a1ecf5380fd83b310f83ba88c461cf894')

# The project file, magehand.yaml (homelab#1422): how it is read is under "the project file" below.
PROJECT_FILE = 'magehand.yaml'
PROJECT_KINDS = ('app', 'designer', 'basic')
DESIGNER_FILE = 'designer.yaml'
PROJECT_SEE = 'recipes "Say what kind of project this is"'
# An app's committed .claude/settings.json (homelab-app-template's): homelab-dev for Claude Code in this repo only
# (homelab#1422 step 5). As `claude plugin install --scope project` formats it, so an install leaves it unchanged.
APP_SETTINGS_TEXT = """{
  "extraKnownMarketplaces": {
    "homelab": {
      "source": {
        "source": "github",
        "repo": "davidlarrimore/homelab-apps",
        "sparsePaths": [".claude-plugin", "plugins"]
      },
      "autoUpdate": true
    }
  },
  "enabledPlugins": {
    "homelab-dev@homelab": true
  }
}
"""
PROJECT_TEXT = {
    'app': ('# What kind of project this repo is, for magehand and the coding agents it sets up (`magehand guide\n'
            '# recipes "Say what kind of project this is"`). Keep it.\nkind: app\n'),
    'designer': ('# What kind of project this repo is, for magehand and the coding agents it sets up: a Designer project\n'
                 "# (its agents work with the lab's Designer), not an app. Keep it.\nkind: designer\n"),
    'basic': ('# What kind of project this repo is, for magehand and the coding agents it sets up: a basic project,\n'
              '# neither an app nor a Designer project, with no platform plugin. Keep it.\nkind: basic\n'),
}


SCAFFOLD_FILES = {
    'magehand.yaml': PROJECT_TEXT['app'],
    '.claude/settings.json': APP_SETTINGS_TEXT.replace('{', '{{').replace('}', '}}'),   # a format template
    'Dockerfile': """\
FROM {python} AS base
WORKDIR /app
COPY app.py /app/app.py

# Test-only tools (coverage.py, hash-locked), installed apart so the runtime image never has them.
FROM {python} AS test-tools
COPY requirements-test.txt /tmp/requirements-test.txt
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: --target /test-tools \\
    -r /tmp/requirements-test.txt

# The build runs this stage's tests before it builds the image (homelab-apps build-app.yaml), under
# coverage.py: its report is what the platform's quality check reads.
FROM base AS test
COPY --from=test-tools /test-tools /test-tools
COPY .coveragerc /app/.coveragerc
COPY tests/ /app/tests/
ENV PYTHONPATH=/test-tools
RUN mkdir -p /coverage \\
    && python -B -m coverage run -m unittest discover -s tests \\
    && python -B -m coverage xml -o /coverage/python.xml \\
    && python -B -m coverage report

# The test stage's coverage report, for the platform's quality check (homelab-apps quality.yaml).
FROM scratch AS coverage
COPY --from=test /coverage/ /

FROM base AS runtime
# The app installs nothing at run time: drop pip and its vendored libraries (certifi, urllib3, ...), which
# the image scan flags (a fixable CRITICAL in pip's certifi failed egress-canary's first build).
RUN rm -rf /usr/local/lib/python3*/site-packages/pip /usr/local/lib/python3*/site-packages/pip-* \\
    /usr/local/lib/python3*/site-packages/setuptools* /usr/local/bin/pip* \\
    && python -c "import importlib.util as u, sys; sys.exit(u.find_spec('pip') is not None)"
USER 65532
CMD ["python", "-B", "/app/app.py"]
""",
    '.dockerignore': '.git\n.github\n.venv\n__pycache__\n**/__pycache__\n.env\n.env.*\n',
    # coverage.py for the test stage: the wheels for the scaffold's Python on arm64 (the build) and amd64.
    'requirements-test.txt': """\
# Test-only tools (the Dockerfile's test stage; never in the runtime image), hash-locked.
coverage==7.17.2 \\
    --hash=sha256:df0a34d445eea64f3766e9ca2ff57bcde600a89c7c0330434a7a37e8d6e2549f \\
    --hash=sha256:460ba2139866e758c3a8e9d9422fdc889942bcbc5ccaf710dc4fbd8707d14aa8
""",
    '.coveragerc': """\
# coverage.py for the Dockerfile's test stage: paths relative to the repo root
# so the platform's quality check (diff-cover) can match them to the PR.
[run]
branch = true
relative_files = true
source = .
omit =
    tests/*

[report]
skip_empty = true
""",
    'app.py': '''\
"""{app}: a starting point written by `magehand new`. Replace it freely; keep /healthz (the pod's probes)."""
import html
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            return self.reply(200, "text/plain", "ok")
        if self.path in ("/", "/index.html"):
            # authentik signs the user in and sets X-authentik-* headers (magehand guide search user)
            user = html.escape(self.headers.get("X-authentik-name") or "there")
            return self.reply(200, "text/html; charset=utf-8",
                              "<!doctype html><html lang='en'><meta name='viewport' content='width=device-width'>"
                              f"<title>{app}</title><h1>{app}</h1><p>Hello, {{user}}.</p>")
        return self.reply(404, "text/plain", "not found")

    def reply(self, status, kind, body):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # quiet: the pod's log is for the app's own messages
        pass


if __name__ == "__main__":
    with ThreadingHTTPServer(("0.0.0.0", PORT), Handler) as server:
        print(f"{app} listening on :{{PORT}}", flush=True)
        server.serve_forever()
''',
    'tests/test_app.py': '''\
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

import app


class App(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{{self.server.server_address[1]}}"

    def test_healthz(self):
        with urllib.request.urlopen(self.url + "/healthz") as reply:
            self.assertEqual(reply.read(), b"ok")

    def test_home_greets_the_signed_in_user(self):
        request = urllib.request.Request(self.url + "/", headers={{"X-authentik-name": "Ada"}})
        with urllib.request.urlopen(request) as reply:
            self.assertIn(b"Hello, Ada.", reply.read())


if __name__ == "__main__":
    unittest.main()
''',
    'ui-check.yaml': """\
# The browser check CI runs on every PR (homelab-apps .github/ui-check): each page must render, with these
# elements visible. Add a page for every screen and the main action (magehand guide search ui-check).
port: 8000
headers:
  X-authentik-uid: ui-check
  X-authentik-name: UI Check
pages:
  - name: home
    path: /
    visible: [h1]
    text: [h1]
""",
    'deploy/app.yaml': """\
# The blocks this app asks the platform for (magehand guide catalog): add them here and map their keys in
# deploy/base/deployment.yaml env. Merging this file with base/ and dev/ registers the app.
{app_line}services: {{}}
""",
    'deploy/base/kustomization.yaml': """\
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - deployment.yaml
  - service.yaml
  - ingress.yaml
  - app-icon.yaml  # the app's icon: `magehand icon set FILE`
""",
    'deploy/base/deployment.yaml': """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: "{app}"
spec:
  replicas: 1
  selector:
    matchLabels:
      app: "{app}"
  template:
    metadata:
      labels:
        app: "{app}"
    spec:
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        runAsUser: 65532
        runAsGroup: 65532
        fsGroup: 65532
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: app  # the platform pins the commit and image on the container named app
          image: ghcr.io/davidlarrimore/homelab-apps/{app}
          imagePullPolicy: IfNotPresent
          ports:
            - name: http
              containerPort: 8000
          env:
            - name: PORT
              value: "8000"
            - name: SOURCE_COMMIT
              value: unknown
          resources:
            requests:
              cpu: 50m
              memory: 64Mi
            limits:
              cpu: 500m
              memory: 256Mi
          securityContext:
            allowPrivilegeEscalation: false
            capabilities:
              drop:
                - ALL
            readOnlyRootFilesystem: true
          readinessProbe:
            httpGet:
              path: /healthz
              port: http
            initialDelaySeconds: 2
            periodSeconds: 10
            timeoutSeconds: 2
          livenessProbe:
            httpGet:
              path: /healthz
              port: http
            initialDelaySeconds: 5
            periodSeconds: 30
            timeoutSeconds: 2
""",
    'deploy/base/service.yaml': """\
apiVersion: v1
kind: Service
metadata:
  name: "{app}"
spec:
  selector:
    app: "{app}"
  ports:
    - name: http
      port: 80
      targetPort: http
""",
    'deploy/base/ingress.yaml': """\
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: "{app}"
  annotations:
    traefik.ingress.kubernetes.io/router.middlewares: authentik-forward-auth@kubernetescrd
spec:
  ingressClassName: traefik
  rules:
    # dev's host: a deploy/prod/ overlay patches it (magehand guide search production)
    - host: {app}-dev.{lab}
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: "{app}"
                port:
                  name: http
""",
    'deploy/dev/kustomization.yaml': """\
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: "{app}-dev"
resources:
  - ../base
""",
}
# Every app-name scalar above is quoted: true, null and 123 are valid app names, and not YAML strings bare.
# The code files belong together: written only into a repo with no code of its own yet (another stack keeps its own).
SCAFFOLD_CODE = ('Dockerfile', '.dockerignore', 'requirements-test.txt', '.coveragerc', 'app.py', 'tests/test_app.py')
OWN_CODE = ('Dockerfile', 'app.py', 'main.py', 'tests', 'src', 'package.json', 'pyproject.toml', 'requirements.txt',
            'go.mod', 'Cargo.toml', 'Gemfile', 'pom.xml')
SCAFFOLD_BASE = tuple(f for f in SCAFFOLD_FILES if f.startswith('deploy/base/'))
# A Railway app's scaffold (`new --host railway`): the same Dockerfile and tests, an app that needs no sign-in
# headers (nothing sets them on Railway) and listens on $PORT, deploy/app.yaml with env:, the post-deploy probe, and
# no Kubernetes files. Nothing in it keeps a sleeping dev awake: no database pool, nothing on a timer.
RAILWAY_SCAFFOLD_FILES = dict(
    {rel: SCAFFOLD_FILES[rel] for rel in ('magehand.yaml', '.claude/settings.json', 'Dockerfile', '.dockerignore',
                                          'requirements-test.txt', '.coveragerc')},
    **{
        'app.py': '''\
"""{app}: a starting point written by `magehand new --host railway`. Replace it freely; keep /healthz (Railway's
health check and the post-deploy probe) and the PORT Railway gives."""
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            return self.reply(200, "text/plain", "ok")
        if self.path in ("/", "/index.html"):
            return self.reply(200, "text/html; charset=utf-8",
                              "<!doctype html><html lang='en'><meta name='viewport' content='width=device-width'>"
                              "<title>{app}</title><h1>{app}</h1><p>Hello.</p>")
        return self.reply(404, "text/plain", "not found")

    def reply(self, status, kind, body):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # quiet: the log is for the app's own messages
        pass


if __name__ == "__main__":
    with ThreadingHTTPServer(("0.0.0.0", PORT), Handler) as server:
        print(f"{app} listening on :{{PORT}}", flush=True)
        server.serve_forever()
''',
        'tests/test_app.py': '''\
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

import app


class App(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{{self.server.server_address[1]}}"

    def test_healthz(self):
        with urllib.request.urlopen(self.url + "/healthz") as reply:
            self.assertEqual(reply.read(), b"ok")

    def test_home(self):
        with urllib.request.urlopen(self.url + "/") as reply:
            self.assertIn(b"Hello.", reply.read())


if __name__ == "__main__":
    unittest.main()
''',
        'ui-check.yaml': """\
# The browser check CI runs on every PR (homelab-apps .github/ui-check): each page must render, with these
# elements visible. Add a page for every screen and the main action (magehand guide search ui-check).
# env: gives the image every variable deploy/app.yaml declares that isn't optional and has no local:.
port: 8000
env: {{}}
pages:
  - name: home
    path: /
    visible: [h1]
    text: [h1]
""",
        'deploy/app.yaml': """\
# This app runs on Railway (the production register's host: railway). services: the blocks it asks the
# platform for (magehand guide catalog). env: every variable the code reads, each one of
#   NAME: {{from: BLOCK.KEY}}               a block's key, e.g. DATABASE_URL: {{from: db.uri}}
#   NAME: {{secret: true}}                  a value the owner keeps in OpenBao (never in Git)
#   NAME: {{setting: true, value: "..."}}   a plain setting
# with optional: true for one an environment may leave unset, and local: "..." for a non-secret placeholder that
# local runs and CI's browser check use. No deploy/base or deploy/dev: Railway builds and runs the Dockerfile.
{app_line}services: {{}}
env: {{}}
""",
        'deploy/checks.yaml': """\
# Read-only dev checks run after each dev deploy. Keep /healthz as the app's health path.
version: 1
checks:
  - method: GET
    path: /healthz
    status: 200
    body_contains: ok
""",
    })


def scaffold(root, app, repo_name, skip=(), host='lab', dry=False):
    """Write the scaffold's missing files into the checkout at `root` for app `app` (a lab app's, or with
    host='railway' a Railway app's): never over a file that exists, the code only into a repo with no code of its
    own (OWN_CODE), the Kustomize base only when deploy/base/ has no manifests, nothing in `skip`. Returns the
    paths written (relative); with `dry`, the paths it would write, writing nothing."""
    root = pathlib.Path(root)
    files = RAILWAY_SCAFFOLD_FILES if host == 'railway' else SCAFFOLD_FILES
    skip = set(skip or ())
    if any((root / own).exists() for own in OWN_CODE):
        skip.update(SCAFFOLD_CODE)
    if any((root / 'deploy' / 'base').glob('*.y*ml')):
        skip.update(SCAFFOLD_BASE)
    values = {'app': app, 'lab': LAB, 'python': SCAFFOLD_PYTHON,
              'app_line': f'app: "{app}"  # the repo is {repo_name}; keep this line\n' if app != repo_name else ''}
    written = []
    for rel, text in files.items():
        path = root / rel
        if rel in skip or path.exists():
            continue
        if not dry:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text.format(**values))
        written.append(rel)
    icon = root / ICON_PATH
    if f'{DEPLOY}/base/kustomization.yaml' in written and not icon.exists():  # the base lists it
        if not dry:
            icon.write_text(icon_manifest('png', generated_icon(app), generated=True))
        written.append(ICON_PATH)
    return written


APP_SEED = ('# This repo is {repo}; the app it deploys is named {app} (its hostnames, namespace and image).\n'
            '# Keep `app:` here: without it the platform names the app after the repo.\n'
            'app: "{app}"\n'  # quoted: true, null and 123 are valid names and not YAML strings bare
            'services: {{}}\n')
RAILWAY_SEED = APP_SEED + 'env: {{}}\n'  # a Railway app declares every variable it reads (`magehand guide railway`)


def ensure_app_name(repo, app, host='lab'):
    """Make the repo's deploy/app.yaml say `app: APP`: 'seeded' (written, as the owner, on main), 'present'
    (already says it), 'differs' (says another app, left alone) or 'failed' (couldn't write). deploy/ with only
    app.yaml is not deployed: registration waits for deploy/base/."""
    code, out, _ = gh_cli('api', '-H', 'Accept: application/vnd.github.raw', f'repos/{repo}/contents/deploy/app.yaml')
    if code == 0:
        try:
            spec = yaml.safe_load(out) or {}
        except yaml.YAMLError:
            spec = {}
        found = spec.get('app') if isinstance(spec, dict) else None
        return 'present' if found == app else 'differs'
    body = (RAILWAY_SEED if host == 'railway' else APP_SEED).format(repo=repo.split('/', 1)[1], app=app)
    for attempt in range(6):  # a repo made from a template has its files a moment later
        code, _, err = gh_cli('api', '-X', 'PUT', f'repos/{repo}/contents/deploy/app.yaml',
                              '-f', f'message=Name the app {app} (deploy/app.yaml app:)',
                              '-f', 'content=' + base64.b64encode(body.encode()).decode())
        if code == 0:
            return 'seeded'
        time.sleep(2 if attempt < 5 else 0)
    print(f'{repo}: could not write deploy/app.yaml ({err or "gh api failed"}); add `app: {app}` to it yourself '
          '(first line) before the first deploy', file=sys.stderr)
    return 'failed'


# GitHub copies a template into a new repo asynchronously, as a push to main. Anything that lands on main
# first (our deploy/app.yaml) or a ruleset that requires a pull request makes the copy fail ("Changes must
# be made through a pull request") and leaves the repo without the template's files. So we wait for them.
TEMPLATE_FILES = ('AGENTS.md', '.github/workflows/build.yaml')


def template_state(repo):
    """('ready', ''), ('missing', path) when GitHub says a template file isn't there (HTTP 404), or
    ('unknown', reason) when it can't be told (rate limit, authorization, network): never "missing"."""
    for path in TEMPLATE_FILES:
        code, _, err = gh_cli('api', f'repos/{repo}/contents/{path}')
        if code != 0:
            if re.search(r'HTTP 404|Not Found', err or ''):
                return 'missing', path
            return 'unknown', err or 'gh api failed'
    return 'ready', ''


def wait_for_template(repo, tries=30, delay=2):
    """The last template_state after polling until the template's files are on the repo's main (about
    tries*delay seconds). A copy in progress reads as missing; an unreadable API is retried too."""
    state = ('missing', '')
    for attempt in range(tries):
        state = template_state(repo)
        if state[0] == 'ready':
            return state
        if attempt < tries - 1:
            time.sleep(delay)
    return state


def shell_path(path):
    """`path` as one safe word for a command the user pastes: quoted, and never starting with a dash (it
    would be read as an option)."""
    text = str(path)
    return shlex.quote('./' + text if text.startswith('-') else text)


def clone_repo(repo, dest):
    """'cloned', 'exists' (dest is a non-empty directory: left alone) or 'failed'. A repo made from a
    template has its files a moment later, so a first failure is retried briefly. (cmd_new has already
    refused a destination that is a file.)"""
    try:
        if dest.is_dir() and any(dest.iterdir()):
            return 'exists'
    except OSError:  # unreadable directory: let git say what is wrong
        return 'failed'
    target = './' + str(dest) if str(dest).startswith('-') else str(dest)
    for attempt in range(5):
        code, _, _ = gh_cli('repo', 'clone', repo, target)
        if code == 0:
            return 'cloned'
        time.sleep(2 if attempt < 4 else 0)
    return 'failed'


def cmd_new(a):
    name = a.name
    app = a.app_name or name
    for label, value in (('repo', name), ('app', app)):
        if not APP_NAME.match(value):
            usage('new', f"bad {label} name '{value}': lowercase letters, digits and dashes, at most 40, "
                         'starting and ending with a letter or digit')
        if value in RESERVED or (label == 'app' and (value.endswith(('-dev', '-prod', '-fetch'))
                                                     or value.startswith(('kube-', 'db-')))):
            usage('new', f"'{value}' is reserved for the platform; choose another")
    repo = f'{OWNER}/{name}'
    dest = pathlib.Path(a.dir or name)
    if not a.no_clone and dest.exists() and not dest.is_dir():  # before anything is created on GitHub
        usage('new', f'{dest} exists and is not a directory: pick another with --dir, or use --no-clone')
    # Where the app runs: --host for a new app; after that the production register (hosts.json) decides.
    entry = host_entry(app)
    if a.host and entry['listed'] and a.host not in (entry['host'], entry['moving_to']):
        usage('new', f"the production register says {app} runs on {entry['host']}, and only the register changes "
                     'that (a move starts with its moving_to:); leave out --host')
    host = a.host or entry['host']
    code, out, _ = gh_cli('api', f'repos/{repo}', '--jq', '.private, .archived')
    created = code != 0
    if created:
        code, _, err = gh_cli('repo', 'create', repo, '--private', '--template', TEMPLATE_REPO)
        if code != 0:
            die(f'cannot create {repo}: {err or "gh repo create failed"} (only the owner can; `gh auth status`)')
        print(f'{repo}: created (private, from {TEMPLATE_REPO})', file=sys.stderr)
        private = True
    else:
        flags = out.split() + ['false', 'false']
        private, archived = flags[0] == 'true', flags[1] == 'true'
        if archived:  # how an app is retired: magehand leaves it alone
            die(f'{repo} is archived (a retired app), so magehand changes nothing on it. To work on it again, '
                f'unarchive it (`gh repo unarchive {repo}`) and run `magehand new` again')
        code, declared, _ = gh_cli('api', f'repos/{repo}/contents/{PROJECT_FILE}', '-H',
                                   'Accept: application/vnd.github.raw')  # like every other read here: gh's login
        was = project_text_kind(declared) if code == 0 and declared.strip() else None
        if was in ('designer', 'basic'):
            die(f'{repo} is {KIND_NAMES[was]} ({PROJECT_FILE} says `kind: {was}`), not an app: `magehand new` '
                'sets up apps, so nothing was changed')
        print(f'{repo}: exists' + ('' if private else
              f'; it is PUBLIC, app repos are private: gh repo edit {repo} --visibility private '
              '--accept-visibility-change-consequences'), file=sys.stderr)
    # The template's files first: a commit or a ruleset on main before GitHub's asynchronous copy lands makes
    # the copy fail. Nothing else is touched until they are there.
    ready, detail = wait_for_template(repo, tries=30 if created else 4)
    if ready == 'unknown':
        die(f"could not check whether {repo} has the template's files ({detail}). Nothing else was changed; "
            'fix the access problem (`gh auth status`, rate limits, network) and run `magehand new` again: '
            'it is safe to re-run, and the repo is not known to be broken')
    if ready != 'ready':
        die(f"{repo} has not got the template's files ({', '.join(TEMPLATE_FILES)}) "
            + ("after about a minute: GitHub's copy of " + TEMPLATE_REPO + ' has not finished. '
               'Nothing else was changed (no ruleset yet); run `magehand new` again in a minute'
               if created else
               'on main: its template copy did not complete (a ruleset or an early commit blocks it). '
               'An app repo with nothing in it yet is quickest to recreate: `gh repo delete '
               f'{repo}` and run `magehand new` again; otherwise restore the files through a pull request'))
    bot = ensure_bot(repo)
    # Before the ruleset: the owner's one commit to main, so deploy/app.yaml names the app from the start.
    named = ensure_app_name(repo, app, host) if app != name else None
    if named == 'seeded':
        print(f'{repo}: deploy/app.yaml says `app: {app}` (the repo keeps its name)', file=sys.stderr)
    elif named == 'differs':
        print(f'{repo}: deploy/app.yaml names another app; make its first line `app: {app}` or run without '
              '--app-name', file=sys.stderr)
    ruleset = ensure_ruleset(repo)
    checks = ensure_checks(repo)
    railway = 'railway' in (host, entry['moving_to'])  # a move to Railway needs it before its first release there
    production = ensure_production_ruleset(repo) if railway else None
    alerts = ensure_alerts(repo)
    unnamed = named in ('failed', 'differs')  # the repo does not say `app: APP`: its app is still the repo's name
    here = not a.dir and current_repo() == repo  # repairing the checkout you are in: no second copy inside it
    cloned = None if a.no_clone or here else clone_repo(repo, dest)
    if cloned == 'cloned':
        print(f'{repo}: cloned to {dest}', file=sys.stderr)
    elif cloned == 'exists':
        print(f'{dest}: already exists; not cloned (is it {repo}?)', file=sys.stderr)
    elif cloned == 'failed':
        print(f'{repo}: could not clone it; run `gh repo clone {repo} {shell_path(dest)}`', file=sys.stderr)
    # The checkout's own files: the scaffold's missing ones, and AGENTS.md's platform rules (local writes only).
    candidate = checkout_top() if here else dest if cloned in ('cloned', 'exists') else None
    # Only into the top of a checkout of this very repo (its origin, owner and name, says so): never a directory
    # that merely has the name, another owner's repo of that name, or a plain directory inside some checkout.
    work = candidate if (candidate and pathlib.Path(candidate).is_dir()
                         and pathlib.Path(checkout_top(candidate) or '/nowhere').resolve()
                         == pathlib.Path(candidate).resolve()
                         and (origin_repo(candidate) or '').lower() == repo.lower()) else None
    wrote, pull = [], False
    if work:
        # The app's name: the checkout's own `app:` if it has one, else the one asked for (a failed seed is
        # what the printed step tells you to write, so the manifests already match it).
        live = app_override(work) or app
        # A seed `new` just committed to main isn't in a checkout made before it: pull it, don't write a rival.
        pull = named == 'seeded' and not (pathlib.Path(work) / DEPLOY / 'app.yaml').exists()
        if entry['moving_to'] and not a.host:  # mid-move: the layout the checkout already has
            host = 'railway' if railway_layout(entry, deploy_dir(work)) else 'lab'
        wrote = [] if named == 'differs' else scaffold(work, live, name, skip={f'{DEPLOY}/app.yaml'} if pull else (),
                                                       host=host)
        try:
            current, text, problem = agents_text(pathlib.Path(work) / 'AGENTS.md')
        except SystemExit as error:  # GitHub unreachable and nothing cached: report it, keep what was written
            current, text, problem = None, None, str(error.code).replace('magehand: ', '')
        if problem:
            print(f'magehand: AGENTS.md not refreshed: {problem}', file=sys.stderr)
        elif text != current:
            (pathlib.Path(work) / 'AGENTS.md').write_text(text)
            wrote.append('AGENTS.md')
        # The pre-push hook that runs `magehand verify` (homelab#611): into .git/hooks, never over another's hook.
        before, what = install_hook(pathlib.Path(work))
        if before in ('missing', 'outdated'):
            wrote.append('.git/hooks/pre-push')
        elif before in ('other', 'shared'):
            print(f'{work}: {what}', file=sys.stderr)
        refresh_workflow(work)  # the agents' rules, kept out of Git: never in `wrote`, nothing to commit
        if wrote:
            print(f'{work}: wrote {", ".join(wrote)} (nothing existing was changed but AGENTS.md\'s platform rules)'
                  if 'AGENTS.md' in wrote else f'{work}: wrote {", ".join(wrote)}', file=sys.stderr)
    elif cloned == 'exists':
        print(f'{dest}: not touched (it is not a checkout of {repo})', file=sys.stderr)
    if named == 'differs' and work:
        print(f'{work}: no scaffold written: deploy/app.yaml on main names another app', file=sys.stderr)
    steps = (new_steps(repo, name, app, dest, named, cloned, wrote, host) + checks_steps(repo, checks) if created else
             repair_steps(repo, private, bot, ruleset, cloned, dest, app, named, wrote, checks, host))
    steps += production_steps(repo, production) + alerts_steps(repo, alerts)
    if host == 'railway' and not entry['listed']:  # the register goes first: until then everything reads `lab`
        steps.insert(0, register_step(app))
    if pull:
        steps.insert(0, f'run:   git -C {shell_path(work)} pull   # new committed deploy/app.yaml (`app: {app}`) to main')
    if a.json:
        print(json.dumps({'repo': repo, 'app': app, 'host': host, 'created': created, 'private': private, 'bot': bot,
                          'ruleset': ruleset, 'checks': checks, 'production': production, 'alerts': alerts,
                          'app_name': named, 'clone': cloned,
                          'dir': str(work or dest) if work or cloned in ('cloned', 'exists') else None, 'wrote': wrote,
                          'next': step_text(steps[0]) if steps else None}, indent=1))
    elif created:
        print(new_summary(repo, name, app, dest, named, cloned, wrote, steps, host))
    else:
        print(repair_summary(repo, private, bot, ruleset, cloned, dest, app, named, wrote, steps, checks))
    if unnamed:  # everything else is set up; a script must not carry on as if the app were named
        sys.exit(1)


def register_step(app):
    """The step a new Railway app needs first: its production register entry, which only the owner approves."""
    return (f'do:    add {app} to the production register (homelab platform/prod-apps/apps.yaml: host: railway, '
            'domain:, dev:, live: false) in a PR the owner approves; until it merges, the platform and check treat '
            f'{app} as a lab app')


def commit_step(wrote, host='lab'):
    """The step after `new` wrote files into the checkout, worded for what it wrote."""
    deploy = any(path.startswith('deploy/') for path in wrote)
    if wrote == ['AGENTS.md']:
        return 'do:    review the AGENTS.md diff (its platform rules were refreshed) and commit it'
    return ('do:    commit what new wrote, `magehand check`, `gh pr create --draft`, then `magehand pr ready`'
            + ('; merging it registers the app' if deploy and host != 'railway' else ''))


def step_text(step):
    """A summary step without its marker ("run:   cd elvis" -> "cd elvis"), for the `next:` line."""
    return step.split(':', 1)[1].strip() if re.match(r'^[a-z]+:\s', step) else step


def new_steps(repo, name, app, dest, named, cloned, wrote=(), host='lab'):
    """The steps `new` leaves you after creating a repo, in order."""
    # run: a command to type, write:/edit: work in the repo, do: a decision or action of yours. A program
    # can't change its parent shell's directory, so `cd` is a step even when it cloned.
    steps = [f'run:   gh repo clone {repo} {shell_path(dest)}'] if cloned not in ('cloned', 'exists') else []
    steps.append(f'run:   cd -- {shell_path(dest)}' if str(dest).startswith('-') else f'run:   cd {shell_path(dest)}')
    if named in ('failed', 'differs'):
        steps.append(f'edit:  make the first line of deploy/app.yaml `app: "{app}"` (the repo still names the app '
                     f'{name})')
    if wrote:  # the scaffold deploys as it is: the first PR registers the app before any feature code
        steps += [commit_step(wrote, host), 'write: the app' + (' (app.py is a starting point)' if 'app.py' in wrote else '')
                  + '   guide: magehand guide search new app']
    elif host == 'railway':
        steps += [f'write: the code, a Dockerfile, and {DEPLOY}/app.yaml (app:, services:, env:)   guide: magehand '
                  f'guide {RAILWAY_SEE}',
                  'run:   magehand check          # the platform\'s rules, before you push',
                  'do:    open a PR and merge it  # a merge to main deploys dev on Railway']
    else:
        steps += ['write: the code, and deploy/ (app.yaml, base/ and dev/)   guide: magehand guide search new app',
                  'run:   magehand check          # the platform\'s rules, before you push',
                  'do:    open a PR and merge it  # the platform deploys what is on main']
    return steps


def new_summary(repo, name, app, dest, named, cloned, wrote=(), steps=None, host='lab'):
    """What `new` leaves for you, in two lists: the steps that are yours (commands first, plainly marked) and
    what the platform does by itself afterwards, then the first step as `next:`. Everything already done went
    to stderr as it happened."""
    live = name if named in ('failed', 'differs') else app
    steps = new_steps(repo, name, app, dest, named, cloned, wrote, host) if steps is None else steps
    lines = ['You:'] + [f'  {i}. {step}' for i, step in enumerate(steps, 1)]
    if host == 'railway':
        return '\n'.join(lines + [
            '', 'Then, by itself (once its register entry is merged):',
            f'  - the platform sets up {live}\'s Railway project: dev (behind the lab\'s sign-in, asleep when idle) and '
            'production',
            '  - each merge to main deploys dev; your release (`magehand release`) deploys production',
            next_line(step_text(steps[0]))])
    lines += ['', 'Then, by itself (about 5 minutes after deploy/ with base/ is merged to main):',
              f'  - {live} is registered and deployed to https://{live}-dev.{LAB}/',
              '  - its blocks and its own LLM key are created (until then, mock the LLM)',
              next_line(step_text(steps[0]))]
    return '\n'.join(lines)


def repair_steps(repo, private, bot, ruleset, cloned, dest, app=None, named=None, wrote=(), checks=None, host='lab'):
    """The steps `new` on an existing repo leaves you: only what it could not do itself."""
    steps = []
    if named in ('failed', 'differs'):
        steps.append(f'edit:  make the first line of deploy/app.yaml `app: "{app}"` (until then the app is named '
                     f"{repo.split('/', 1)[1]})")
    if not private:
        steps.append(f'run:   gh repo edit {repo} --visibility private --accept-visibility-change-consequences')
    if bot == 'invited':
        steps.append('wait:  the homelab bot accepts the invitation within about 5 minutes; then `magehand pr ready N` '
                     'on open PRs (it requests the review and confirms it)')
    if ruleset == 'weak':
        steps.append(f"do:    fix the ruleset '{RULESET['name']}' in the repo's Settings > Rules (magehand leaves an "
                     'existing ruleset alone)')
    elif ruleset == 'failed':
        steps.append(f"do:    add the ruleset '{RULESET['name']}' (only an admin can): run `magehand new "
                     f"{repo.split('/', 1)[1]} --no-clone` again, or add it in Settings > Rules")
    steps += checks_steps(repo, checks)
    if cloned == 'failed':
        steps.append(f'run:   gh repo clone {repo} {shell_path(dest)}')
    if wrote:
        steps.append(commit_step(list(wrote), host))
    return steps


def checks_steps(repo, checks):
    """What the required-checks ruleset leaves you, from ensure_checks' result."""
    if checks == 'weak':
        return [f"do:    require {REQUIRED_NAMES} on main with no bypass in the repo's Settings > Rules (magehand "
                "leaves an existing ruleset alone)"]
    if checks == 'failed':
        return [f"do:    add the ruleset '{CHECKS_RULESET['name']}' (only an admin can): run `magehand new "
                f"{repo.split('/', 1)[1]} --no-clone` again, or add it in Settings > Rules"]
    return []


def repair_summary(repo, private, bot, ruleset, cloned, dest, app=None, named=None, wrote=(), steps=None,
                   checks=None):
    """What `new` on an existing repo leaves for you (its changes went to stderr as it made them)."""
    if steps is None:
        steps = repair_steps(repo, private, bot, ruleset, cloned, dest, app, named, wrote, checks)
    if not steps:
        return (f'{repo}: set up (private, the homelab bot can write, main needs an approval and green checks); nothing '
                'left for you\n'
                + next_line(None))
    return '\n'.join(['You:'] + [f'  {i}. {step}' for i, step in enumerate(steps, 1)]
                     + [next_line(step_text(steps[0]))])


# --- the container runtime: what runs local blocks and `run --container` -------------
# magehand drives a docker-compatible CLI: `docker` (Docker Desktop, OrbStack,
# Colima, Rancher Desktop with dockerd) or `podman`. Detection only runs
# `<cli> info`, as the user (no sudo). `magehand runtime docker|podman|none` pins the choice;
# `none` means no containers: `magehand run` still works for apps whose blocks
# are llm and secret only.

RUNTIMES = ('docker', 'podman')
CONFIG = pathlib.Path(os.environ.get('XDG_CONFIG_HOME', HOME / '.config')) / 'magehand' / 'config.json'
DOCKER_PRODUCTS = (('orbstack', 'OrbStack'), ('colima', 'Colima'), ('rancher-desktop', 'Rancher Desktop'),
                   ('desktop-linux', 'Docker Desktop'))
SUPPORTED = 'Docker Desktop, OrbStack, Colima, Rancher Desktop (dockerd) or Podman'
_runtime = []  # memo: [cli or None]


def quiet(cmd, timeout=10):
    """A read-only probe; None if the command is missing or hangs."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)  # nosec B603  # fixed probes  # noqa: PLW1510
    except (OSError, subprocess.TimeoutExpired):
        return None


def docker_product(context, os_name=''):
    for key, label in DOCKER_PRODUCTS:
        if key in context:
            return label
    return 'Docker Desktop' if 'Docker Desktop' in os_name else 'Docker'


def detect_runtimes():
    """[{cli, product, running, hint}] for the container CLIs on PATH."""
    found = []
    if shutil.which('docker'):
        ctx = quiet(['docker', 'context', 'show'])
        context = ctx.stdout.strip() if ctx and ctx.returncode == 0 else ''
        info = quiet(['docker', 'info', '--format', '{{.OperatingSystem}}'])
        running = bool(info and info.returncode == 0)
        product = docker_product(context, info.stdout if running else '')
        hint = {'Colima': '`colima start`', 'Rancher Desktop': 'start Rancher Desktop, with Preferences > '
                'Container Engine set to dockerd (moby)'}.get(product, f'start {product}')
        found.append({'cli': 'docker', 'product': product, 'running': running, 'hint': '' if running else hint})
    if shutil.which('podman'):
        info = quiet(['podman', 'info', '--format', '{{.Version.Version}}'])
        running = bool(info and info.returncode == 0)
        found.append({'cli': 'podman', 'product': 'Podman', 'running': running,
                      'hint': '' if running else '`podman machine start`'})
    if shutil.which('nerdctl') and not shutil.which('docker'):
        found.append({'cli': 'nerdctl', 'product': 'Rancher Desktop (containerd)', 'running': False,
                      'hint': 'not supported: set Rancher Desktop > Preferences > Container Engine to dockerd (moby)'})
    return found


def configured_runtime():
    """The user's choice (MAGEHAND_RUNTIME, else `magehand runtime NAME`), or None for automatic."""
    value = os.environ.get('MAGEHAND_RUNTIME')
    if not value:
        try:
            value = json.loads(CONFIG.read_text()).get('runtime')
        except (OSError, ValueError, AttributeError):
            value = None
    if value and value not in RUNTIMES + ('none',):
        die(f'unknown container runtime {value!r} (MAGEHAND_RUNTIME or `magehand runtime NAME`): '
            f'{", ".join(RUNTIMES)} or none')
    return value


def choose_runtime(configured, found):
    """The CLI to use: the configured one, else the first running supported one; None means no containers."""
    if configured == 'none':
        return None
    if configured:
        return configured
    return next((f['cli'] for f in found if f['running'] and f['cli'] in RUNTIMES), None)


def runtime():
    if not _runtime:
        configured = configured_runtime()
        _runtime.append(choose_runtime(configured, [] if configured else detect_runtimes()))
    return _runtime[0]


def no_runtime(what):
    configured = configured_runtime()
    reason = 'set to none (`magehand runtime`)' if configured == 'none' else 'none is running'
    return (f'{what} needs a container runtime, and {reason}. Supported: {SUPPORTED}; '
            '`magehand runtime` shows what this machine has. Without one, `magehand run -- CMD` works for apps '
            'whose blocks are llm and secret only.')


def engine(*args, check=True, env=None):
    """Run the container CLI. Secret values go in `env` and are named in args as `-e NAME`: docker
    reads them from its own environment, so they never appear in argv."""
    cli = runtime()
    if not cli:
        die(no_runtime('this'))
    if not shutil.which(cli):
        die(f'container runtime {cli} is configured but not installed: `magehand runtime auto` or install it')
    return subprocess.run([cli, *args], capture_output=True, text=True, check=check,  # nosec B603  # docker/podman
                          env={**os.environ, **env} if env else None)


def save_config(**changes):
    try:
        data = json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        data = {}
    data.update(changes)
    data = {k: v for k, v in data.items() if v is not None}
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(data, indent=1) + '\n')


def runtime_lines(found, configured, chosen):
    lines = [f"  {f['cli']:7} {f['product']}: {'running' if f['running'] else 'not running -> ' + f['hint']}"
             for f in found] or ['  none found']
    how = f'set with `magehand runtime {configured}`' if configured else 'automatic'
    lines.append(f"Using: {chosen or 'none (no containers)'} ({how})")
    return lines


def cmd_runtime(a):
    choice = a.runtime
    if choice == 'auto':
        save_config(runtime=None)
        print('container runtime: automatic (the first running of docker, podman)')
        return
    if choice:
        if choice != 'none' and not shutil.which(choice):
            die(f'{choice} is not installed here. Install one of {SUPPORTED} first; '
                '`magehand runtime` shows what this machine has')
        save_config(runtime=choice)
        print(f'container runtime: {choice}' + (' (local postgres/redis blocks and run --container are off)'
                                               if choice == 'none' else ''))
        return
    configured = configured_runtime()
    found = detect_runtimes()
    if a.json:
        print(json.dumps({'using': choose_runtime(configured, found), 'configured': configured,
                          'found': found, 'supported': list(RUNTIMES)}, indent=1))
        return
    print('Container runtimes (for local postgres/redis blocks and run --container):')
    print('\n'.join(runtime_lines(found, configured, choose_runtime(configured, found))))
    print(f'Supported: {SUPPORTED}. Change: magehand runtime docker|podman|none|auto')


# What an older magehand wrote into the state file and a newer one never does: secrets belong to the
# containers (and are made per run), not to disk.
STATE_SECRET_KEYS = ('password', 'value', 'secret_access_key', 'admin_token')


def local_state(app_name):
    """The app's local state ({block: {port, container, ...}}). A file written by an older magehand that
    still holds a password, a generated secret value or a key's secret is cleaned on first read, and
    rewritten, so upgrading removes them from disk (a removed block's too)."""
    path = STATE / f'{app_name}.json'
    if not path.is_file():
        return {}
    state = json.loads(path.read_text())
    dirty = False
    for block, entry in list(state.items()):
        if not isinstance(entry, dict):
            continue
        for key in STATE_SECRET_KEYS:
            if key in entry:
                del entry[key]
                dirty = True
        if not entry:   # a generated secret block held nothing else
            del state[block]
        elif 'port' in entry and 'container' not in entry:
            # an older state named no container, and the password now lives in it: its name is fixed
            entry['container'] = f'magehand-{app_name}-{block}'
            dirty = True
    if dirty:
        save_local_state(app_name, state)
    return state


def save_local_state(app_name, data):
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / f'{app_name}.json'
    path.touch(mode=0o600)
    path.chmod(0o600)   # touch never narrows a file that already exists
    path.write_text(json.dumps(data, indent=1))


def block_image(kind, svc):
    values = yaml.safe_load(github_file(HOMELAB_REPO, f'platform/building-blocks/{kind}/values.yaml'))
    if kind == 'postgres' and (svc or {}).get('vector') in (True, 'true'):
        return values['pgvector']['image']
    return values['image']


def garage_admin(port, token, method, path, body=None):
    """(status, JSON or None) from the local Garage's admin API on 127.0.0.1:port."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=data, method=method,
                                 headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310  # 127.0.0.1, a container we started
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as error:
        return error.code, None


def garage_setup(port, token, bucket, key_id=None, wait=30):
    """Layout, bucket, quota and a key limited to it on the local Garage; (access key id, secret).
    Every step is checked and the whole is idempotent, so a half-finished setup is repaired by
    running `dev up` again. A key that already works (key_id) is reused."""
    deadline = time.time() + wait
    while True:
        try:
            status, cluster = garage_admin(port, token, 'GET', '/v2/GetClusterStatus')
        except OSError:
            status, cluster = 0, None
        if status == 200 and cluster and cluster.get('nodes'):
            break
        if time.time() > deadline:
            die('the local object store did not start (check `docker logs`)')
        time.sleep(0.5)

    def need(result, what):
        if result[0] not in (200, 204):
            die(f'local object store: {what} failed (HTTP {result[0]}); run `magehand dev up` again, '
                'or `magehand dev down` to start clean')
        return result[1]
    node = cluster['nodes'][0]
    if not node.get('role'):
        need(garage_admin(port, token, 'POST', '/v2/UpdateClusterLayout',
                          {'roles': [{'id': node['id'], 'zone': 'local', 'capacity': 10 * 1024 ** 3, 'tags': []}]}),
             'staging the layout')
        need(garage_admin(port, token, 'POST', '/v2/ApplyClusterLayout',
                          {'version': (cluster.get('layoutVersion') or 0) + 1}), 'applying the layout')
    status, info = garage_admin(port, token, 'GET', f'/v2/GetBucketInfo?globalAlias={urllib.parse.quote(bucket)}')
    if status == 404:
        info = need(garage_admin(port, token, 'POST', '/v2/CreateBucket', {'globalAlias': bucket}), 'making the bucket')
    elif status != 200:
        die(f'local object store: reading the bucket failed (HTTP {status})')
    need(garage_admin(port, token, 'POST', f'/v2/UpdateBucket?id={info["id"]}',
                      {'quotas': {'maxSize': GARAGE_QUOTA, 'maxObjects': None}}), 'setting the quota')
    name = f'magehand:{bucket}'
    key = None
    if key_id:   # the recorded key, if this Garage still has it (its volume may have been removed)
        status, found = garage_admin(port, token, 'GET',
                                     f'/v2/GetKeyInfo?id={urllib.parse.quote(key_id)}&showSecretKey=true')
        if status == 200 and found and found.get('secretAccessKey'):
            key = found
    if key is None:
        listed = need(garage_admin(port, token, 'GET', '/v2/ListKeys'), 'listing keys') or []
        for old in listed:   # a key from an earlier, half-finished attempt
            if old.get('name') == name:
                need(garage_admin(port, token, 'POST', f'/v2/DeleteKey?id={urllib.parse.quote(old["id"])}'),
                     'removing an old key')
        key = need(garage_admin(port, token, 'POST', '/v2/CreateKey', {'name': name}), 'making a key')
        if not key or not key.get('secretAccessKey'):
            die('local object store: it returned no key secret')
    need(garage_admin(port, token, 'POST', '/v2/AllowBucketKey', {
        'bucketId': info['id'], 'accessKeyId': key['accessKeyId'],
        'permissions': {'read': True, 'write': True, 'owner': False}}), 'allowing the key on the bucket')
    return key['accessKeyId'], key['secretAccessKey']


def cmd_dev(a):
    action = a.action
    app = app_here(scoped_app('dev', a.app_flag or a.app, why="its local blocks and secrets are that app's"))
    state = local_state(app['name'])
    network = f'magehand-{app["name"]}'
    contained = [b for b, svc in app['services'].items() if (svc or {}).get('type') in ('postgres', 'redis', 'bucket')]
    cli = runtime() if contained else None
    if action == 'up' and contained and not cli:
        die(no_runtime(f'the local {", ".join(contained)} block' + ('s' if len(contained) > 1 else '')))
    if action == 'up' and cli:  # blocks and `run --container` share it, like a namespace
        engine('network', 'create', network, check=False)
    for block, svc in app['services'].items():
        kind = (svc or {}).get('type')
        container = f'magehand-{app["name"]}-{block}'
        if kind not in ('postgres', 'redis', 'bucket'):
            continue
        if not cli:
            print(f'{block} ({kind}): no container runtime')
            continue
        if action == 'down':
            engine('rm', '-f', '-v', container, check=False)
            if kind == 'bucket':
                engine('volume', 'rm', '-f', f'{container}-data', check=False)
            state.pop(block, None)
            print(f'{block}: removed')
            continue
        running = engine('inspect', '-f', '{{.State.Running}}', container, check=False).stdout.strip() == 'true'
        if action == 'status':
            print(f'{block} ({kind}): {"running" if running else "not running"}')
            continue
        if kind == 'bucket':
            local_bucket(app, block, svc, state, container, network, running)
            continue
        # The password is the container's own environment (read back with container_env when a run needs
        # it), never the state file: a stopped container is started again with it, a new one gets a new one.
        if not running and engine('start', container, check=False).returncode != 0:
            password = secrets.token_urlsafe(24)
            engine('rm', '-f', container, check=False)
            if kind == 'postgres':
                engine('run', '-d', '--name', container, '--network', network, '-p', '127.0.0.1::5432',
                       '-e', 'POSTGRES_USER=app', '-e', 'POSTGRES_DB=app', '-e', 'POSTGRES_PASSWORD',
                       block_image(kind, svc), env={'POSTGRES_PASSWORD': password})
            else:   # read by sh from the container's own environment, not argv
                engine('run', '-d', '--name', container, '--network', network, '-p', '127.0.0.1::6379',
                       '-e', 'VALKEY_PASSWORD', block_image(kind, svc),
                       'sh', '-c', 'exec valkey-server --requirepass "$VALKEY_PASSWORD" --maxmemory 200mb '
                       '--maxmemory-policy allkeys-lru --appendonly yes', env={'VALKEY_PASSWORD': password})
        inner = '5432' if kind == 'postgres' else '6379'
        port = engine('port', container, inner).stdout.strip().splitlines()[0].rsplit(':', 1)[-1]
        state[block] = {'port': port, 'container': container}
        print(f'{block} ({kind}): 127.0.0.1:{port}')
    if not contained and action in ('up', 'status'):
        print(f"{app['name']} has no postgres/redis/bucket blocks: nothing runs locally "
              + ("(llm keys: the agent's own, when the app runs)" if AGENT_TOKEN else
                 '(llm keys come from OpenBao when the app runs)'))
    if action == 'up':
        save_local_state(app['name'], state)
    elif action == 'down':
        (STATE / f'{app["name"]}.json').unlink(missing_ok=True)
        if cli:
            engine('network', 'rm', network, check=False)
    print(next_line('`magehand run -- <your run command>` (the app with these blocks and its pod\'s env)'
                    if action == 'up' else None))


def local_bucket_name(app_name, block):
    """The bucket's name on the local Garage: <app>-<block>, bounded to Garage's 63 characters
    (an app name is up to 40 and a block up to 30) with a stable hash when it must be cut."""
    name = f'{app_name}-{block}'
    if len(name) <= 63:
        return name
    return f'{name[:52].rstrip("-")}-{hashlib.sha256(name.encode()).hexdigest()[:10]}'


def container_env(container):
    """The environment a container was started with ({} if it does not exist). The admin token
    lives only there: it is read back when needed, never written to the state file."""
    out = engine('inspect', '-f', '{{json .Config.Env}}', container, check=False)
    try:
        return dict(item.split('=', 1) for item in json.loads(out.stdout or '[]') if '=' in item)
    except ValueError:
        return {}


def local_bucket(app, block, svc, state, container, network, running):
    """Start (or keep) the app's local Garage for one bucket block and record how to reach it.
    Its data is a named volume that only `dev down` removes, so a stopped container (a reboot) is
    started again with its objects, and the key is reused while Garage still has it. No secret is
    kept in the state file: the admin token is the container's own environment and the key's
    secret is asked of Garage when a run needs it (see local_connection)."""
    mine = state.get(block, {})
    bucket = local_bucket_name(app['name'], block)
    if running and not container_env(container).get('GARAGE_ADMIN_TOKEN'):
        running = False   # not ours (or gone): start it again
    if not running and engine('start', container, check=False).returncode != 0:
        engine('rm', '-f', container, check=False)
        STATE.mkdir(parents=True, exist_ok=True)
        config = STATE / f'{app["name"]}-{block}-garage.toml'
        config.write_text(GARAGE_CONFIG)
        engine('run', '-d', '--name', container, '--network', network,
               '-p', '127.0.0.1::3900', '-p', '127.0.0.1::3903',
               '-v', f'{config}:/etc/garage.toml:ro', '-v', f'{container}-data:/data',
               '-e', 'GARAGE_RPC_SECRET', '-e', 'GARAGE_ADMIN_TOKEN', GARAGE_IMAGE, '/garage', 'server',
               env={'GARAGE_RPC_SECRET': secrets.token_hex(32), 'GARAGE_ADMIN_TOKEN': secrets.token_urlsafe(24)})
    token = container_env(container).get('GARAGE_ADMIN_TOKEN')
    if not token:
        die(f'cannot read the local object store\'s admin token from {container}: `magehand dev down` and up again')
    published = {}
    for inner, label in (('3900', 'port'), ('3903', 'admin_port')):
        published[label] = engine('port', container, inner).stdout.strip().splitlines()[0].rsplit(':', 1)[-1]
    key_id, _secret = garage_setup(published['admin_port'], token, bucket, key_id=mine.get('access_key_id'))
    state[block] = {'access_key_id': key_id, **published, 'bucket': bucket, 'container': container,
                    'access': (svc or {}).get('access') or 'private'}
    print(f'{block} (bucket): http://127.0.0.1:{published["port"]}/{bucket}  (local Garage)')


def local_connection(kind, block, local, app_name=None, app=None):
    """A block's Secret keys for a local run: on the host (published port), or
    with app_name, from a container on the app's Docker network. `app` is the app's name when it is
    needed to find the container (it is fixed: magehand-APP-BLOCK) and the run is on the host."""
    app = app or app_name
    if kind == 'secret':
        # Made for this run and kept nowhere (a secret never touches disk): a session key, say, is new
        # each run. Set the variable in your shell to keep one.
        return {'value': secrets.token_urlsafe(36)[:48]}
    if block not in local:
        die(f'block {block} ({kind}) has no local container: run `magehand dev up`')
    conn = local[block]
    if kind == 'bucket':
        endpoint = f'http://magehand-{app_name}-{block}:3900' if app_name else f'http://127.0.0.1:{conn["port"]}'
        # The key's secret is not in the state file: ask the running Garage (its admin token is the
        # container's environment). A stopped or removed store is a `dev up` away.
        token = container_env(conn.get('container') or f'magehand-{app}-{block}').get('GARAGE_ADMIN_TOKEN')
        found = None
        if token:
            try:
                status, found = garage_admin(conn['admin_port'], token, 'GET',
                                             f'/v2/GetKeyInfo?id={urllib.parse.quote(conn["access_key_id"])}'
                                             '&showSecretKey=true')
            except OSError:
                status, found = 0, None  # noqa: F841
        if not found or not found.get('secretAccessKey'):
            die(f'block {block} (bucket): the local object store is not running: `magehand dev up`')
        data = {'endpoint': endpoint, 'bucket': conn['bucket'], 'access_key_id': conn['access_key_id'],
                'secret_access_key': found['secretAccessKey'], 'region': 'garage',
                'access': conn.get('access', 'private'), 'path_style': 'true'}
        if data['access'] == 'public':   # the platform's URL is the data Worker's; here it is the S3 path
            data['url'] = f'{endpoint}/{conn["bucket"]}/'
        return data
    var = 'POSTGRES_PASSWORD' if kind == 'postgres' else 'VALKEY_PASSWORD'
    container = conn.get('container') or (f'magehand-{app}-{block}' if app else None)
    pw = container_env(container).get(var) if container else None
    if not pw:
        die(f'block {block} ({kind}): cannot read its password from the local container {container or "(unknown)"}: '
            'run `magehand dev up` (it starts a stopped one and refreshes this state). If it still cannot be '
            'read (a container from a much older magehand, or it is gone), `magehand dev down` then `dev up` '
            'makes a new one and deletes the local data')
    inner = '5432' if kind == 'postgres' else '6379'
    host, port = (f'magehand-{app_name}-{block}', inner) if app_name else ('127.0.0.1', conn['port'])
    if kind == 'postgres':
        return {'host': host, 'port': port, 'username': 'app', 'database': 'app', 'password': pw,
                'uri': f'postgresql://app:{pw}@{host}:{port}/app'}
    return {'host': host, 'port': port, 'password': pw, 'uri': f'redis://:{pw}@{host}:{port}/0'}


# --- run: the secrets adapter ---------------------------------------------------------

def dotenv(path):
    """KEY=VALUE lines from the repo's committed .magehand.env (local, non-secret overrides)."""
    values = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()  # noqa: PLW2901
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                values[key.strip()] = os.path.expandvars(value.strip().strip('"\''))
    return values


def agent_llm_connection(app, block):
    """An llm block's connection for a lab agent: its own key (MAGEHAND_AGENT_LLM_KEY) and the gateway, with the
    models the block requests (the catalog's default when it names none), shaped like the app's Secret."""
    if not AGENT_LLM_KEY:
        die(f"llm block {block}: a lab agent runs the app with its own model key (MAGEHAND_AGENT_LLM_KEY), which "
            "isn't set; the app's own key is the owner's (tell the owner)")
    try:
        key = pathlib.Path(AGENT_LLM_KEY).read_text().strip()
    except OSError as error:
        die(f"llm block {block}: can't read the agent's model key ({type(error).__name__}); tell the owner")
    if not key:
        die(f'llm block {block}: the agent\'s model key file is empty; tell the owner')
    svc = (app.get('services') or {}).get(block) or {}
    catalog = None if svc.get('models') else (
        yaml.safe_load(github_file(APPS_REPO, 'catalog.yaml', required=False) or '') or {})
    models = block_models(svc, catalog)
    if not models:
        die(f'llm block {block}: no models (it names none and the catalog has no default); tell the owner')
    base = f'https://llm.{LAB}/v1'
    connection = {'api_key': key, 'base_url': base, 'models': ','.join(models)}
    if svc.get('search') in (True, 'true'):  # as the key broker: search_url exists only when the block asks
        connection['search_url'] = f'{base}/search/exa'
    return connection


def resolve_env(app, container=False):
    """The pod's env, resolved for this machine. On the host, precedence is:
    manifest values < .magehand.env < the caller's environment < secrets
    (OpenBao, local blocks). In a container it is exactly the pod's: manifest
    values and secrets, with blocks reached over the app's Docker network."""
    plan = env_plan(app)
    env = {e[0]: e[2] for e in plan if e[1] == 'value'}
    if not container:
        env.update(dotenv(pathlib.Path('.magehand.env')))
        env.update({k: v for k, v in os.environ.items() if k in env})
    local, fetched, token = local_state(app['name']), {}, None
    if app.get('host') == 'railway':
        env.update(railway_local_secrets(app, [e[0] for e in plan if e[1] == 'unknown'], container))
    for entry in plan:
        if entry[1] in ('value', 'unknown'):
            continue
        var, block, kind, key = entry
        if kind == 'secret' and not container and var in os.environ:
            continue   # a value you set in your shell wins: it is how to keep a generated secret stable
        if kind == 'outbound-mail':
            # The relay is in the cluster only: locally the app runs without mail, unless .magehand.env or the
            # shell supplies the values (an app must start without them, as it does with no bucket).
            continue
        if kind == 'mcp':
            fetched.setdefault(block, mcp_local_values(app))
        if kind == 'bucket' and block not in local:
            # No local object store running: keep a value supplied in .magehand.env or the shell,
            # and say how to get one when there is none (it is optional: a bucket is not needed to start).
            if var not in env and var not in os.environ:
                print(f'magehand: {var}: bucket block {block} has no local object store; run `magehand dev up` '
                      '(or set the value in .magehand.env or your shell)', file=sys.stderr)
            continue
        if block not in fetched:  # (an mcp block's are set above)
            if kind == 'llm' and AGENT_TOKEN:
                fetched[block] = agent_llm_connection(app, block)
            elif kind == 'llm':
                token = token or valid_token()
                path = f'apps/data/{app["name"]}-dev/llm-{block}'
                status, body = bao('GET', path, token)
                if status == 404:
                    die(no_llm_key(app['name'], block, path, status))
                if status != 200:
                    die(f'cannot read {path} (HTTP {status}); `magehand login` and try again')
                fetched[block] = body['data']['data']
            else:
                fetched[block] = local_connection(kind, block, local, app['name'] if container else None,
                                                  app=app['name'])
        if key not in fetched[block]:
            die(f'{var}: block {block} has no key {key!r} (keys: {", ".join(sorted(fetched[block]))})')
        env[var] = str(fetched[block][key])
    return env


def mcp_local_values(app):
    """An mcp block's values for a local run: dev's sign-in (its issuer and client id, its keys from authentik's
    own host) and the server on this machine's mcp port as the resource, so a dev token is checked as in dev."""
    port = next((p.get('containerPort') for p in app['container'].get('ports') or [] if p.get('name') == 'mcp'), 8080)
    issuer = f'{AUTHENTIK}/application/o/{MCP_PREFIX}{app["name"]}-dev/'
    return {'issuer': issuer, 'client_id': f'{MCP_PREFIX}{app["name"]}-dev',
            'resource_url': f'http://localhost:{port}/mcp', 'jwks_url': f'{issuer}jwks/',
            'agents': ''}   # an agent acting for a person calls the deployed app, never a local run


def railway_local_secrets(app, names, container):
    """A Railway app's secrets and settings (deploy/app.yaml env:, kept in OpenBao) for a local run: from OpenBao's
    dev path (railway_secrets_path) when you are signed in and may read it. Never required: one your shell sets
    wins on the host (the run inherits it), and one that can't be read stays unset, with a note saying how to set
    it (an app should start without an optional one, and say which required one is missing)."""
    wanted = [var for var in names if container or var not in os.environ]
    if not wanted:
        return {}
    path = railway_secrets_path(app['name'])
    token = None if AGENT_TOKEN else saved_token()
    status, body = bao('GET', path.replace('/', '/data/', 1), token, soft=True) if token else (None, None)
    values = {}  # a read that failed (an outage, a refusal) is named below, never taken for "not stored"
    if status == 200 and isinstance(((body or {}).get('data') or {}).get('data'), dict):
        values = body['data']['data']
    found = {var: str(values[var]) for var in wanted if var in values}
    missing = [var for var in wanted if var not in found]
    if missing:
        why = (f"a lab agent can't read {path} yet (the agents' access to dev's test-mode keys is the platform's "
               'to add)' if AGENT_TOKEN
               else 'not signed in (`magehand login`)' if not token
               else f'{OPENBAO} could not be reached' if status == 0
               else f'{path} does not exist yet (the owner stores it)' if status == 404
               else f'your sign-in may not read {path} (HTTP {status})' if status in (401, 403)
               else f'{path} has no key for them' if status == 200 else f'{path}: HTTP {status}')
        print(f'magehand: left unset: {", ".join(missing)}: {why}; set test values in your shell to run with them',
              file=sys.stderr)
    return found


def start_proxy(app_port_, who):
    """127.0.0.1:PROXY_PORT -> the app, adding the X-authentik-* headers Traefik would."""
    headers = {'X-authentik-uid': who.get('uid', 'local'), 'X-authentik-email': who.get('email', ''),
               'X-authentik-name': who.get('name', 'Local developer'),
               'X-authentik-username': who.get('username', 'local'), 'X-authentik-groups': who.get('groups', '')}

    class Proxy(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def forward(self):
            body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
            out = {k: v for k, v in self.headers.items()
                   if not k.lower().startswith('x-authentik-') and k.lower() not in ('connection', 'host')}
            out.update(headers)
            out['Host'] = self.headers.get('Host', f'127.0.0.1:{PROXY_PORT}')
            conn = http.client.HTTPConnection('127.0.0.1', app_port_, timeout=300)
            try:
                conn.request(self.command, self.path, body=body or None, headers=out)
                resp = conn.getresponse()
                data = resp.read()
            except OSError:
                self.send_error(502, 'app not reachable yet')
                return
            finally:
                conn.close()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in ('transfer-encoding', 'connection', 'content-length'):
                    self.send_header(k, v)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = forward

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', PROXY_PORT), Proxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


LAB_SUFFIX = '.' + LAB


def lab_env_hosts(env):
    """The *.lab host names in env values (URLs), sorted."""
    hosts = set()
    for value in env.values():
        host = urllib.parse.urlparse(value).hostname if '://' in value else None
        if host and host.endswith(LAB_SUFFIX):
            hosts.add(host)
    return sorted(hosts)


def lab_hosts(env):
    """--add-host entries for the *.lab names in env values. Inside a container,
    public DNS's 127.0.0.1 would be the container: use MAGEHAND_LAB_ADDRESS when it is set (an agent's VM), else
    what the host resolves (the Studio's LAN address on the MacBook) or, on the Studio, the host itself."""
    out = []
    for host in lab_env_hosts(env):
        if LAB_ADDRESS:
            out.append(f'{host}:{LAB_ADDRESS}')
            continue
        try:
            address = socket.gethostbyname(host)
        except OSError:
            die(f'cannot resolve {host}: {NOT_SET_UP}')
        out.append(f'{host}:{"host-gateway" if address.startswith("127.") else address}')
    return out


def container_args(app, env, image, port, hosts, extra):
    """docker run arguments for the app as its pod runs: read-only, non-root,
    no capabilities. Secrets are passed by name only (-e NAME): docker reads
    the values from its own environment, so they are never in argv or on disk."""
    pod_sc = app['pod'].get('securityContext') or {}
    user = f'{pod_sc.get("runAsUser", 65532)}:{pod_sc.get("runAsGroup", 65532)}'
    args = ['run', '--rm', '--name', f'magehand-{app["name"]}-app', '--network', f'magehand-{app["name"]}',
            '-p', f'127.0.0.1:{port}:{port}', '--read-only', '--tmpfs', '/tmp', '--user', user,  # nosec B108  # the container's own tmpfs
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges']
    if sys.stdin.isatty():
        args.append('-it')
    for host in hosts:
        args += ['--add-host', host]
    for name in sorted(env):
        args += ['-e', name]
    command = extra or (app['container'].get('command') or []) + (app['container'].get('args') or [])
    if command and not extra:
        args += ['--entrypoint', command[0], image, *command[1:]]
    else:
        args += [image, *command]
    return args


def cmd_run(a):
    proxy, container, build = not a.no_proxy, a.container, not a.no_build
    args = a.cmd[1:] if a.cmd[:1] == ['--'] else a.cmd
    if not args and not container:
        usage('run', 'give the command after --, e.g. magehand run -- python app.py (or --container)')
    app = app_here(scoped_app('run', a.app_flag, why=f"this code would run on {a.app_flag}'s keys and budget"))
    env = resolve_env(app, container=container)
    if LAB_ADDRESS and not container:
        # MAGEHAND_LAB_ADDRESS reaches magehand's own lookups only: the app, a child process, resolves *.lab
        # names itself, so they must resolve to the lab here already (an agent VM's /etc/hosts), not 127.0.0.1.
        for host in lab_env_hosts(env):
            try:
                address = socket.gethostbyname(host)
            except OSError:
                address = ''
            if not address or address.startswith('127.'):
                die(f"the app would call {host}, which resolves to {address or 'nothing'} here and MAGEHAND_LAB_ADDRESS "
                    "can't change the app's own lookups: use `magehand run --container`, or tell the owner to map "
                    'it in this machine\'s /etc/hosts')
    print(f'magehand: {app["name"]} env: {", ".join(sorted(env))}', file=sys.stderr)
    if proxy:
        port = int(env.get('PORT') or app_port(app))
        start_proxy(port, identity())
        print(f'magehand: open http://127.0.0.1:{PROXY_PORT} (signed in as '
              f'{identity().get("email") or "local"}; the app itself listens on {port})', file=sys.stderr)
    if container:
        cli = runtime()
        if not cli:
            die(no_runtime('run --container'))
        image = f'magehand/{app["name"]}:local'
        if build:
            print(f'magehand: {cli} build -t {image} .', file=sys.stderr)
            if subprocess.run([cli, 'build', '-t', image, '.']).returncode:  # nosec B603  # docker/podman  # noqa: PLW1510
                die(f'{cli} build failed')
        engine('network', 'create', f'magehand-{app["name"]}', check=False)
        engine('rm', '-f', f'magehand-{app["name"]}-app', check=False)
        port = int(env.get('PORT') or app_port(app))
        args = [cli, *container_args(app, env, image, port, lab_hosts(env), args)]
    child = subprocess.Popen(args, env={**os.environ, **env})  # nosec B603  # the user's own command
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda s, _f: child.send_signal(s))
    sys.exit(child.wait())


# --- doctor and update ---------------------------------------------------------------

def checkout_root(path='.'):
    """The top of the Git checkout containing `path`, or None outside one."""
    out = quiet(['git', '-C', str(path), 'rev-parse', '--show-toplevel'])
    return pathlib.Path(out.stdout.strip()) if out and out.returncode == 0 and out.stdout.strip() else None


def current_repo(path='.'):
    """OWNER/NAME of the app repo whose checkout contains `path` (from its origin remote; works from any
    subdirectory), or None outside one."""
    root = checkout_root(path)
    if not root or not is_app_checkout(root):
        return None
    out = quiet(['git', '-C', str(root), 'remote', 'get-url', 'origin'])
    m = re.search(rf'github\.com[:/]{OWNER}/([\w.-]+?)(?:\.git)?\s*$', out.stdout) if out and out.returncode == 0 else None
    return f'{OWNER}/{m.group(1)}' if m else None


def bot_lookup():
    """(the automation's GitHub login as it is now, None), asked once a run, or (None, why not). Never a remembered
    name instead: after a rename the old one is free, and whoever takes it would be asked, or invited with write."""
    if not BOT_NAME:
        code, out, err = gh_probe('api', f'user/{BOT_ID}', '--jq', '.login')
        name = (out or '').strip()
        if code != 0 or not re.fullmatch(r'[A-Za-z0-9](?:-?[A-Za-z0-9]){0,38}', name):
            return None, f"could not read the name of the homelab bot ({err or 'an unexpected answer from GitHub'})"
        BOT_NAME.append(name)
    return BOT_NAME[0], None


def bot_login():
    """bot_lookup's login, for a command that can't go on without it."""
    name, err = bot_lookup()
    return name or die(f'{err}; try again')


def gh_probe(*args):
    """gh_cli for a diagnostic: (None, '', reason) when gh is missing or hangs, instead of exiting, so doctor
    still reports (a machine that signs in with GITHUB_TOKEN has no gh)."""
    try:
        return gh_cli(*args)
    except SystemExit:
        return None, '', NO_GH + (TOKEN_ONLY if github_env_token() else '')
    except (OSError, subprocess.TimeoutExpired):
        return None, '', 'gh did not answer'


def repo_state(repo):
    """{'ruleset': 'ok'|'missing'|'weak'|None, 'ruleset_detail': str, 'checks' and 'checks_detail' (the same,
    for the required checks), 'bot': 'write'|'read'|'invited'|'missing'|None,
    'private': True|False|None, 'archived': bool, 'alerts': 'on'|'off'|None}: the repo's approval ruleset, whether the homelab bot can write
    to it, and whether it is private (an archived repo, a retired app, is not checked further). None means unknown (no gh, no admin, rate limit, a server or network error), which is not
    the same as a confirmed 'missing' (HTTP 404)."""
    code, out, _ = gh_probe('api', f'repos/{repo}', '--jq', '.private, .archived, .permissions.admin')
    flags = out.split() if code == 0 else []
    private = {'true': True, 'false': False}.get(flags[0]) if flags else None
    if flags[1:2] == ['true']:  # archived: a retired app, nothing to check or repair
        return {'ruleset': None, 'ruleset_detail': '', 'checks': None, 'checks_detail': '', 'bot': None,
                'private': private, 'archived': True, 'alerts': None}
    ruleset, detail = ruleset_status(repo)
    checks, checks_detail = checks_status(repo)
    bot, _ = bot_access(repo)
    return {'ruleset': ruleset, 'ruleset_detail': detail, 'checks': checks, 'checks_detail': checks_detail,
            'bot': bot, 'private': private, 'archived': False, 'alerts': alerts_status(repo, flags[2:3] == ['true'])}


def cmd_doctor(a):
    ok = True
    results = []

    def check(label, passed, hint=''):
        nonlocal ok
        ok = ok and passed
        results.append({'check': label, 'ok': bool(passed), 'hint': '' if passed else hint})
        if not a.json:
            print(f'{"ok  " if passed else "FAIL"} {label}{"" if passed else "  -> " + hint}')

    try:
        github_token()
        check('GitHub access', github_file(APPS_REPO, 'catalog.yaml', required=False) is not None)
    except SystemExit:
        check('GitHub access', False, '`gh auth login`')
    managed = install_method() == 'managed'
    if managed:  # the agents' VM: no OpenBao and no passkey, and nothing it does needs them
        note = 'OpenBao and sign-in: not used in the agents\' VM (the platform gives apps their keys)'
        results.append({'check': 'OpenBao', 'ok': None, 'hint': note})
        if not a.json:
            print(f'--   {note}')
        left = None
    else:
        blocked = status = False
        try:
            status = urllib.request.urlopen(f'{OPENBAO}/v1/sys/health', timeout=5).status  # nosec B310  # the lab's own address (OPENBAO)
        except urllib.error.HTTPError as error:
            status = error.code
        except OSError as error:
            blocked = local_network_blocked(error)
        reach = status == 200
        check(f'reach {OPENBAO}', reach, unhealthy(status) if status else
              f'{LOCAL_NETWORK}: {LOCAL_NETWORK_PERMISSION}' if blocked else NOT_SET_UP)
        problem = []
        left = signin_left(problem=problem) if reach else None
        left = None if left == UNREACHABLE else left
        check('signed in to OpenBao' + (f', {minutes(left)} left' if left is not None else ''), left is not None,
              f'not checked: {problem[0]}' if problem else
              '`magehand login`' if reach else 'not checked: OpenBao is not serving' if status
              else "not checked: can't reach OpenBao from here")
    if left is not None and left < SIGNIN_WARN:
        note = f'sign-in has {minutes(left)} left; `magehand login` renews it before a long task'
        results.append({'check': 'sign-in time left', 'ok': None, 'hint': note})
        if not a.json:
            print(f'--   {note}')
    missing = [] if managed else approvals_missing()
    if missing:
        note = (f'pre-approved commands for {" and ".join(missing)}: not installed (`magehand setup` installs them, '
                'so routine magehand and gh commands need no prompt)')
        results.append({'check': 'pre-approved commands', 'ok': None, 'hint': note})
        if not a.json:
            print(f'--   {note}')
    repo = current_repo()
    state = repo_state(repo) if repo else None
    if state and state['archived']:
        note = 'archived (a retired app): its setup is not checked'
        results.append({'check': repo, 'ok': None, 'hint': note})
        if not a.json:
            print(f'--   {repo}: {note}')
    elif state:
        # Run in the checkout, `new` repairs the repo it is in and clones nothing.
        fix = f'`magehand new {repo.split("/", 1)[1]}` (safe to re-run; it repairs an existing repo)'
        weak = f'{state["ruleset_detail"]}; fix it in the repo\'s Settings > Rules (magehand new leaves it alone)'
        unread = 'could not be read (needs gh, and admin for the ruleset and invitations)'
        bot = state['bot']
        for label, value, hint, note in (
                (f"{repo}: the homelab bot can write", None if bot in (None, 'invited') else bot == 'write',
                 f'it can only read: {fix}' if bot == 'read' else
                 f'not a collaborator and not invited, so a review request adds nobody: {fix}',
                 'invited; the homelab bot accepts it within about 5 minutes, then request its review again'
                 if bot == 'invited' else unread),
                (f"{repo}: ruleset '{RULESET['name']}'", None if state['ruleset'] is None else state['ruleset'] == 'ok',
                 weak if state['ruleset'] == 'weak' else fix, unread),
                (f"{repo}: merges wait for {REQUIRED_NAMES}",
                 None if state['checks'] is None else state['checks'] == 'ok',
                 f'{state["checks_detail"]}; fix it in the repo\'s Settings > Rules (magehand new leaves it alone)'
                 if state['checks'] == 'weak' else fix, unread),
                (f'{repo}: private', state['private'],
                 f'app repos are private: gh repo edit {repo} --visibility private '
                 '--accept-visibility-change-consequences', unread),
                (f'{repo}: security alerts on', None if state.get('alerts') is None else state['alerts'] == 'on',
                 f"Renovate's security PRs read them: {fix}", 'could not be read (needs admin)')):
            if value is None:  # pending, or unknown (no gh, no admin, rate limit, network): a note, never a failure
                results.append({'check': label, 'ok': None, 'hint': note})
                if not a.json:
                    print(f'--   {label}: {note}')
            else:
                check(label, value, hint)
        entry = host_entry(checkout_app() or repo.split('/', 1)[1])
        if 'railway' in (entry['host'], entry['moving_to']):  # a Railway app: production deploys its own branch
            production, detail = production_ruleset_status(repo)
            label = f"{repo}: ruleset '{PRODUCTION_RULESET['name']}'"
            if production is None:
                results.append({'check': label, 'ok': None, 'hint': f'{unread} ({detail})'})
                if not a.json:
                    print(f'--   {label}: {unread} ({detail})')
            else:
                check(label, production == 'ok', f"{detail}; fix it in the repo's Settings > Rules (magehand new "
                      'leaves it alone)' if production == 'weak' else fix)
    hook = doctor_hook()
    if hook:
        check(*hook)
    # The owner's other app repos: their AGENTS.md changes only through a PR in each, so doctor lists the ones
    # behind the template (not a failure of this machine; the managed copy works on whatever repo it was given).
    stale, unread = (None, None) if managed else stale_agents()
    agents_step = None
    if stale:
        agents_step = (f'in each checkout: `magehand update-agents`, commit and open a PR ({", ".join(stale)})')
        note = f'AGENTS.md behind the template in {len(stale)} app repo(s): {", ".join(stale)}'
        results.append({'check': 'app repos\' AGENTS.md', 'ok': None, 'hint': note, 'stale': stale})
        if not a.json:
            print(f'--   {note}')
    elif unread:
        note = f"app repos' AGENTS.md: not checked ({unread})"
        results.append({'check': 'app repos\' AGENTS.md', 'ok': None, 'hint': note})
        if not a.json:
            print(f'--   {note}')
    elif stale == []:
        check("app repos' AGENTS.md match the template", True)
    # Cluster access is a note, never a failure: only `job ls` and status's per-pod detail use it, and a laptop
    # normally has none (dev's state is in GitHub Deployments; Gimli reads the cluster).
    # Only no answer at all means a context: a probe that failed is unknown, not reassurance.
    probe = cluster_access()
    absent = no_cluster(probe)
    note = ('cluster access: kubectl has a context' if probe is None else
            f'cluster access: none, {absent.split("(", 1)[1].rstrip(")")}: `magehand job ls` and status\'s pod detail '
            "can't read dev here (normal on a laptop; Gimli can)" if absent else f'cluster access: not checked ({probe})')
    results.append({'check': 'cluster access', 'ok': None, 'hint': note})
    if not a.json:
        print(f'--   {note}')
    configured = configured_runtime()
    found = [] if configured else detect_runtimes()
    chosen = choose_runtime(configured, found)
    # Not a failure without one: only postgres/redis blocks and run --container need it.
    step = next((r['hint'] for r in results if r['ok'] is False), agents_step)
    if a.json:
        print(json.dumps({'ok': ok, 'checks': results, 'runtime': chosen, 'next': step}, indent=1))
    elif managed:
        print('--   container runtime: not used in the agents\' VM (CI builds and tests the app)')
        print(next_line(step))
    else:
        print(f'{"ok  " if chosen else "--  "} container runtime: {chosen or "none"}'
              + ('' if chosen else f' (needed only for local postgres/redis blocks and run --container: '
                                   f'{SUPPORTED}; `magehand runtime`)'))
        print(next_line(step))
    sys.exit(0 if ok else 1)


# --- check: the platform's rules for an app's code and deployment -------------------
# Run before every push (the homelab-app skill says so) and in CI (homelab-apps
# build-app.yaml). Each rule is a mistake an app can make about the platform;
# every finding names the guide section that explains it. Errors fail (exit 1),
# warnings are for the author to fix or explain in the PR.

# The keys each block's Secret holds, when catalog.yaml doesn't list them.
BLOCK_KEYS = {
    'postgres': {'keys': ['host', 'port', 'username', 'password', 'database', 'uri']},
    'redis': {'keys': ['host', 'port', 'password', 'uri']},
    'secret': {'keys': ['value']},
    'llm': {'keys': ['api_key', 'base_url', 'models', 'search_url'], 'key_options': {'search_url': 'search'}},
    'bucket': {'keys': ['endpoint', 'bucket', 'access_key_id', 'secret_access_key', 'region', 'access',
                        'path_style', 'url'],
               'key_options': {'url': 'access'}},   # url exists only for access: public (ENUM_OPTION_VALUES)
    'outbound-mail': {'keys': ['host', 'port', 'username', 'password', 'from', 'to']},
    'mcp': {'keys': ['issuer', 'client_id', 'resource_url', 'jwks_url', 'agents']},
}
# key_options naming an enumerated option: the value that makes the key exist (a boolean option needs true).
ENUM_OPTION_VALUES = {'access': 'public'}
CODE_SUFFIXES = ('.py', '.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx', '.go', '.rb', '.php', '.java', '.kt', '.rs')
SKIP_DIRS = {'.git', 'node_modules', '.venv', 'venv', '__pycache__', 'dist', 'build', '.next', 'vendor', 'target',
             'tests', 'test', '__tests__', 'spec', 'e2e', 'ui-fixtures', 'fixtures'}
ENV_READ = re.compile(r'''(?:os\.environ\.get|os\.getenv|environ\.get|os\.Getenv|Deno\.env\.get|ENV\.fetch)\(\s*["']([A-Z][A-Z0-9_]*)["']'''
                      r'''|(?:os\.environ|process\.env|ENV)\[\s*["']([A-Z][A-Z0-9_]*)["']\s*\]'''
                      r'''|process\.env\.([A-Z][A-Z0-9_]*)''')
# Set by the runtime or the image, not the pod spec.
RUNTIME_ENV = {'HOME', 'PATH', 'HOSTNAME', 'USER', 'PWD', 'SHELL', 'LANG', 'LC_ALL', 'TZ', 'TERM', 'TMPDIR',
               'NODE_ENV', 'PYTHONPATH', 'PYTHONUNBUFFERED', 'CI', 'DEBUG'}
# Set in every pod of the lab's cluster (not on Railway); a fetch zone's start-up gate reads them (homelab#1358).
KUBE_ENV = {'KUBERNETES_SERVICE_HOST', 'KUBERNETES_SERVICE_PORT'}
PROVIDER_HOSTS = ('api.openai.com', 'api.anthropic.com', 'generativelanguage.googleapis.com', 'api.mistral.ai',
                  'api.groq.com', 'openrouter.ai', 'api.cohere.com', 'api.cohere.ai', 'api.together.xyz',
                  'api.perplexity.ai', 'api.deepseek.com', 'api.x.ai', 'api.exa.ai', 'api.tavily.com', 'serpapi.com',
                  'api.search.brave.com', 'api.bing.microsoft.com', 'customsearch.googleapis.com')
PROVIDER_KEY = re.compile(r'^(OPENAI|ANTHROPIC|GEMINI|GOOGLE_AI|MISTRAL|GROQ|OPENROUTER|COHERE|TOGETHER|PERPLEXITY|'
                          r'DEEPSEEK|XAI|EXA|TAVILY|SERPAPI|BRAVE)_[A-Z_]*KEY$')
OWN_AUTH = re.compile(r'''^\s*(?:import|from)\s+(passlib|bcrypt|argon2|flask_login|flask_security|authlib|jose)\b'''
                      r'''|require\(\s*["'](bcrypt|bcryptjs|passport[\w-]*|next-auth|jsonwebtoken|express-session)["']\s*\)'''
                      r'''|from\s+["'](bcrypt|bcryptjs|passport[\w-]*|next-auth|@auth/[\w-]+|jsonwebtoken|express-session)["']''',
                      re.MULTILINE)
LOCAL_DB = re.compile(r'''sqlite3\.connect\(\s*(?!["']:memory:)|better-sqlite3|new\s+sqlite3\.Database\(|gorm\.Open\(\s*sqlite''')
# A scheduler inside the app's process: it runs once per replica and stops with the pod.
IN_PROCESS_SCHEDULER = re.compile(r'''^\s*(?:import|from)\s+(apscheduler|schedule|crontab|rq_scheduler)\b'''
                                  r'''|require\(\s*["'](node-cron|node-schedule|cron|croner)["']\s*\)'''
                                  r'''|from\s+["'](node-cron|node-schedule|cron|croner)["']''', re.MULTILINE)
SECRET_NAME_RE = re.compile(r'(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?)$')
SECRET_VALUE_RE = re.compile(r'^(sk-|ghp_|github_pat_|xox[bp]-|hvs\.)[A-Za-z0-9_-]{8,}')
LAB_URL = re.compile(r'https?://[a-z0-9.-]+\.lab\.davidlarrimore\.com')


def finding(level, where, text, see):
    return {'level': level, 'where': where, 'text': text, 'see': see}


def block_spec(catalog, kind):
    """{'keys': [...], 'key_options': {key: option}} for a block type: catalog.yaml's, else built in."""
    spec = ((catalog or {}).get('blocks') or {}).get(kind) or {}
    return {'keys': spec.get('keys') or BLOCK_KEYS.get(kind, {}).get('keys') or [],
            'key_options': spec.get('key_options') or BLOCK_KEYS.get(kind, {}).get('key_options') or {}}


def check_app_name(app):
    """The app's name against its repo and homelab-apps (only for a checkout's deploy/): `app:` is a valid
    name, no other repo registered the name, and a repo registered under another name still says so."""
    found = []
    root = app.get('root')
    if app.get('where') != DEPLOY or not root:
        return found
    at, guide = f'{DEPLOY}/app.yaml', 'README "How an app is put together"'
    name, repo = app['name'], remote_repo(root)
    given = 'app' in app['spec']
    if given or name != 'homelab-app-template':  # the template: no app of its own, never deployed
        value = app['spec']['app'] if given else name
        # Without `app:` the repo's name is the app's, held to the same rules.
        said, fix = (f'app: {value!r}', '') if given else (f"the repo's name {value!r}", ': set another `app:`')
        if not isinstance(value, str) or not APP_NAME.match(value) or value.endswith(('-dev', '-prod', '-fetch')) \
                or value.startswith('kube-'):
            return [finding('error', at, f'{said} is not an app name (lowercase letters, digits and dashes, '
                            f'at most 40, not ending in -dev, -prod or -fetch){fix}', guide)]
        if value in RESERVED or value.startswith('db-'):  # db-<app>.davidlarrimore.com: <app>'s database tunnel
            return [finding('error', at, f'{said} is reserved for the platform{fix}', guide)]
    if not repo:
        return found
    # Every registration at one commit: homelab-apps' checkout in CI, GitHub here. One app's own file is read only when
    # that failed: it can come from the offline cache, and an old copy named another owner (#111).
    try:
        regs = registered_apps()
    except (OSError, yaml.YAMLError, AttributeError):
        regs = None
    if regs is None:
        registered = registration(name)
        known, owner = registered is not None, ((registered or {}).get('source') or {}).get('repo')
    else:
        known, owner = name in regs, regs.get(name)
    if known and owner != repo:
        found.append(finding('error', at, f'the app name {name} is registered in homelab-apps to '
                             f'{"davidlarrimore/" + owner if owner else "code kept there"}, not to this repo '
                             f'({repo}): set another `app:`', guide))
    # A repo registered under another name (a rename CI would reject): homelab-apps' apps/ from its checkout in CI,
    # from GitHub here, so a local check (and `magehand verify`'s record) catches it too (magehand#110's review).
    if regs is None:
        if CHECK_STRICT:
            found.append(finding('error', at, "couldn't read homelab-apps' app registrations to check this repo's app "
                                 'name (--strict: every rule must run); `gh auth status`, then check again', guide))
        return found
    for other, owner in sorted(regs.items()):
        if other != name and owner == repo:
            found.append(finding('error', at, f'this repo is registered as the app {other}, but '
                                 f'{at} names {name}: restore `app: {other}` (the image is named '
                                 'after the app)', guide))
    return found


def seeded_name_findings(name, root):
    """The app-name rules for a checkout whose deploy/ has only app.yaml (no Deployment yet, so no pod to
    check): `app:` is a valid, unreserved name that homelab-apps hasn't registered to another repo."""
    local = deploy_dir(root)
    if not local:
        return []
    try:
        spec = yaml.safe_load((local / 'app.yaml').read_text()) or {}
    except (OSError, yaml.YAMLError) as error:
        return [finding('error', f'{DEPLOY}/app.yaml', f'not valid YAML: {str(error).splitlines()[0]}',
                        'README "How an app is put together"')]
    if not isinstance(spec, dict):
        return [finding('error', f'{DEPLOY}/app.yaml', 'must be a mapping (app:, services:)',
                        'README "How an app is put together"')]
    return check_app_name({'name': name, 'spec': spec, 'where': DEPLOY, 'root': local.parent})


def check_manifests(app, catalog):
    """Rules for homelab-apps apps/<app>/: the blocks requested and the pod's env."""
    found = check_app_name(app)
    where = app.get('where') or f"homelab-apps apps/{app['name']}"
    deployment_file = app.get('deployment_file') or f'{where}/base/deployment.yaml'
    if where == DEPLOY and 'source' in app['spec']:
        found.append(finding('error', f'{where}/app.yaml', 'source: is added by the copy in homelab-apps; '
                             'remove it here', 'README "How an app is put together"'))
    blocks = (catalog or {}).get('blocks') or {}
    models = {m.get('id') for m in (catalog or {}).get('models') or [] if isinstance(m, dict)}
    for name, svc in app['services'].items():
        svc = svc or {}  # noqa: PLW2901
        kind = svc.get('type')
        if blocks and kind not in blocks:
            found.append(finding('error', f'{where}/app.yaml', f'block {name}: unknown type {kind!r}; types: '
                                 f'{", ".join(sorted(blocks))}', 'blocks'))
            continue
        options = blocks.get(kind) or {}
        if svc.get('size') and options.get('sizes') and svc['size'] not in options['sizes']:
            found.append(finding('error', f'{where}/app.yaml', f'block {name}: size {svc["size"]!r} not offered '
                                 f'({", ".join(options["sizes"])})', 'blocks'))
        if kind == 'llm':
            for model in svc.get('models') or []:
                if models and model not in models:
                    found.append(finding('error', f'{where}/app.yaml', f'block {name}: model {model!r} is not in '
                                         'the catalog (magehand guide catalog)', 'blocks "Models"'))
            if 'search' in svc and not isinstance(svc['search'], bool):
                found.append(finding('error', f'{where}/app.yaml', f'block {name}: search must be true or false',
                                     'blocks "Web search"'))
        if kind == 'bucket':
            if not re.fullmatch(r'[a-z]([a-z0-9-]{0,28}[a-z0-9])?', str(name)):
                found.append(finding('error', f'{where}/app.yaml', f'block {name}: a bucket name is lowercase '
                                     'letters, digits and dashes, starting with a letter (at most 30)',
                                     'blocks "Object storage"'))
            offered = options.get('access_values') or []
            if 'access' in svc and offered and svc['access'] not in offered:
                found.append(finding('error', f'{where}/app.yaml', f'block {name}: access {svc["access"]!r} not '
                                     f'offered ({", ".join(offered)})', 'blocks "Object storage"'))
            if 'writers' in svc:
                allowed = options.get('writer_values') or []
                writers = svc['writers']
                if not isinstance(writers, list) or (allowed and not set(map(str, writers)) <= set(allowed)):
                    found.append(finding('error', f'{where}/app.yaml', f'block {name}: writers must be a list '
                                         f'within [{", ".join(allowed)}]', 'blocks "Object storage"'))
                elif writers and svc.get('access') == 'internal':
                    found.append(finding('error', f'{where}/app.yaml', f'block {name}: writers are not available '
                                         'on an internal bucket (it is in-cluster only)', 'blocks "Object storage"'))
            cap = svc.get('cap')
            if cap is not None and not re.fullmatch(r'[1-9][0-9]{0,3}(?:MB|GB)|1TB', str(cap)):
                found.append(finding('error', f'{where}/app.yaml', f'block {name}: cap is a size like 50GB (MB, GB '
                                     'or TB, at most 1TB)', 'blocks "Object storage"'))
            if cap and svc.get('access') == 'internal':
                found.append(finding('error', f'{where}/app.yaml', f'block {name}: cap is for public and private '
                                     'buckets; an internal bucket has a fixed 1 GB quota',
                                     'blocks "Object storage"'))
    container = app['container']
    image = container.get('image') or ''
    own = r'ghcr\.io/davidlarrimore/homelab-apps/' + re.escape(app['name'])
    pin = app.get('pin')
    if pin and not re.fullmatch(own + r'@sha256:[0-9a-f]{64}', str(pin.get('image') or '')):
        found.append(finding('error', f"homelab-apps apps/{app['name']}/app.yaml",
                             f'the pinned image {pin.get("image") or "(none)"} is not the app\'s own '
                             f'ghcr.io/davidlarrimore/homelab-apps/{app["name"]}@sha256:...', 'README "How an app is put together"'))
    # An app repo's deploy/base (the checkout's, or the one a pin points at) names the image without a digest:
    # the pin's `image` is applied on top of it by the ApplicationSet.
    if (where == DEPLOY or pin) and not re.fullmatch(own + r'(@sha256:[0-9a-f]{64})?', image):
        found.append(finding('error', deployment_file, f'image {image or "(none)"}: write the app\'s own image '
                             f'without a digest (ghcr.io/davidlarrimore/homelab-apps/{app["name"]}); merging pins '
                             'the build of that commit', 'README "How an app is put together"'))
    elif where != DEPLOY and not pin and not re.fullmatch(own + r'(:[\w.-]+)?@sha256:[0-9a-f]{64}', image):
        found.append(finding('error', deployment_file, f'image {image or "(none)"}: an app runs only '
                             f'its own image, pinned by digest (ghcr.io/davidlarrimore/homelab-apps/{app["name"]}@sha256:...)',
                             'README "How an app is put together"'))
    return found + env_findings(app, container, deployment_file, catalog)


def bucket_access(svc):
    """A bucket block's `access`, with the platform's default."""
    return str((svc or {}).get('access') or 'private')


def check_bucket_access(app):
    """A checkout's deploy/app.yaml against what the platform already made: a bucket's `access` decides where
    its data lives, so the bucket broker refuses to change it on an existing bucket (the app would keep the old
    bucket while its code expects the new kind). Compared with homelab-apps apps/<app>/app.yaml (dev) and
    release/app.yaml (production). (findings, skipped)."""
    found, skipped = [], []
    if not app or app.get('where') != DEPLOY:
        return found, skipped
    buckets = {name: bucket_access(svc) for name, svc in app['services'].items()
               if isinstance(svc, dict) and svc.get('type') == 'bucket'}
    if not buckets:
        return found, skipped
    for env, path in (('dev', f"apps/{app['name']}/app.yaml"), ('production', f"apps/{app['name']}/release/app.yaml")):
        spec, why = registration_lookup(app['name'], path)
        if why:
            skipped.append(f'{DEPLOY}/app.yaml: bucket access not compared with {env} (cannot read homelab-apps '
                           f'{path}: {why}); CI compares it')
            continue
        services = (spec or {}).get('services') or {}
        if not isinstance(services, dict):
            continue
        for name, access in sorted(buckets.items()):
            old = services.get(name)
            if not isinstance(old, dict) or old.get('type') != 'bucket' or bucket_access(old) == access:
                continue
            found.append(finding('error', f'{DEPLOY}/app.yaml', f'block {name}: access is {bucket_access(old)} in '
                                 f'{env} and can\'t change on an existing bucket (the platform refuses it, and the app '
                                 f'would keep the {bucket_access(old)} bucket): add a new service under another name '
                                 f'with access: {access}, copy the data (`magehand bucket sync`), then remove {name}',
                                 'blocks "Object storage"'))
    return found, skipped


def env_findings(app, container, deployment_file, catalog):
    """Rules for a container's env (the Deployment's, or a CronJob's): each Secret it maps is a block's or the
    app's own, a block key exists with the block's options, and nothing is optional or bulk-mapped."""
    found = []
    for item in container.get('env') or []:
        mapped = configmap_block(app, item)
        if mapped:
            block, kind, key = mapped
            cm = item['valueFrom']['configMapKeyRef']
            spec = block_spec(catalog, kind)
            if cm.get('optional'):
                found.append(finding('error', deployment_file, f'env {item.get("name")}: optional: true on a block key. '
                                     'The pod would start without the value and keep that for its whole life; use a '
                                     'plain configMapKeyRef (the pod waits until the block is ready)', 'blocks'))
            if spec['keys'] and key not in spec['keys']:
                found.append(finding('error', deployment_file, f'env {item.get("name")}: block {block} ({kind}) has no '
                                     f'key {key!r}; keys: {", ".join(spec["keys"])}', 'mcp "Opting in"'))
            continue
        ref = ((item.get('valueFrom') or {}).get('secretKeyRef')) or {}
        if not ref:
            continue
        var, secret, key = item.get('name'), ref.get('name'), ref.get('key')
        svc = app['services'].get(secret)
        if isinstance(svc, dict) and svc.get('type') in CONFIGMAP_BLOCKS:
            found.append(finding('error', deployment_file, f'env {var}: block {secret} ({svc["type"]}) is a ConfigMap '
                                 f'named {secret}, not a Secret: map it with configMapKeyRef', 'mcp "Opting in"'))
            continue
        block, kind = block_of(app, secret)
        if not block and secret in app.get('provided', ()):
            continue  # the app's own ExternalSecret (guide: rules "Secrets")
        if not block:
            found.append(finding('error', deployment_file, f'env {var}: Secret {secret!r} is neither '
                                 'a block\'s nor made by an ExternalSecret in the app\'s manifests, so the pod would '
                                 'wait for it forever. Request a block in app.yaml (type secret for a generated value)',
                                 'blocks'))
            continue
        if ref.get('optional'):
            found.append(finding('error', deployment_file, f'env {var}: optional: true on a block key. '
                                 'The pod would start with an empty value and keep it for its whole life; use a plain '
                                 'secretKeyRef (the pod waits until the block is ready)', 'blocks'))
        spec = block_spec(catalog, kind)
        if spec['keys'] and key not in spec['keys']:
            found.append(finding('error', deployment_file, f'env {var}: block {block} ({kind}) has no '
                                 f'key {key!r}; keys: {", ".join(spec["keys"])}', 'blocks'))
        option = spec['key_options'].get(key)
        wanted = ENUM_OPTION_VALUES.get(option, True)
        if option and (app['services'].get(block) or {}).get(option) != wanted:
            shown = f'{option}: {"true" if wanted is True else wanted}'
            found.append(finding('error', deployment_file, f'env {var}: key {key} exists only with '
                                 f'`{shown}` on block {block}; without it the pod waits forever',
                                 'blocks "Web search"' if option == 'search' else 'blocks'))
    for source in container.get('envFrom') or []:
        found.append(finding('warning', deployment_file, f'envFrom {source}: map each variable with '
                             'env + secretKeyRef instead, so `magehand app` and `magehand run` can see it', 'blocks'))
    return found


# What the platform lets an app deploy (the only copy of this list: app CI runs `check --strict`; Argo CD's
# agent-app-bundles project and Kyverno enforce it in the cluster): namespace, quota, limits and network policy come from the platform.
# What an app's own deploy/fetch overlays may hold (homelab docs/fetch-zones.md, "Admission rules"): the
# fetcher's workloads and config, and one volume of a worker's own (homelab#1429, decision 8: a sign-in the worker
# made in the zone, the Designer's engines runner). The platform adds the queue, its Secret and the zone's policies.
FETCH_ALLOWED_KINDS = {
    ('', 'ConfigMap'), ('', 'PersistentVolumeClaim'), ('apps', 'Deployment'), ('batch', 'Job'), ('batch', 'CronJob'),
    ('policy', 'PodDisruptionBudget'),
}
FETCH_MAX_VOLUMES = 1  # the zone's quota: 2 PVCs, one of them the queue block's (homelab#1429)
FETCH_MAX_VOLUME_MI = 1024  # the zone's LimitRange: a PVC of at most 1Gi
ALLOWED_KINDS = {
    ('', 'ConfigMap'), ('', 'Secret'), ('', 'Service'), ('', 'ServiceAccount'), ('', 'PersistentVolumeClaim'),
    ('apps', 'Deployment'), ('apps', 'StatefulSet'), ('batch', 'Job'), ('batch', 'CronJob'),
    ('networking.k8s.io', 'Ingress'), ('policy', 'PodDisruptionBudget'), ('autoscaling', 'HorizontalPodAutoscaler'),
    ('external-secrets.io', 'ExternalSecret'),
}
# Ingress middlewares (Kyverno enforces the same in the cluster).
LAB_AUTH = 'authentik-forward-auth@kubernetescrd'
STRIP_AUTH = 'kube-system-strip-authentik-headers@kubernetescrd'
PUBLIC_AUTH = 'authentik-public-forward-auth@kubernetescrd'
STRIP_TOKEN = 'kube-system-strip-authorization@kubernetescrd'  # nosec B105  # a middleware's name
# The cluster's admission policies, as homelab-apps keeps a copy for CI (the homelab's sync-catalog.py --apps).
POLICY_DIR = '.github/kyverno/policies'
POLICY_DIGEST = 'sha256:' + '0' * 64  # any digest passes the same rules: Argo CD applies the pinned one
# kubeconform's schemas: Kubernetes' own, and the CRD catalog for ExternalSecret (as build-app.yaml runs it).
CRD_SCHEMAS = 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
TOOL_INSTALL = {'kyverno': '`brew install kyverno`', 'kubeconform': '`brew install kubeconform`'}


def render_overlay(local, overlay):
    """(docs, None) from `kubectl kustomize deploy/<overlay>`, as CI renders it; (None, why) when it can't be
    rendered on this machine (no kubectl: skipped), or ('failed', message) when kustomize refuses it."""
    if not shutil.which('kubectl'):
        return None, 'kubectl is not installed'
    try:
        out = subprocess.run(['kubectl', 'kustomize', str(local / overlay)], capture_output=True, text=True,  # nosec B603 B607  # kubectl on PATH, no shell; it only renders  # noqa: PLW1510
                             timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None, 'kubectl kustomize did not answer'
    if out.returncode != 0:
        return 'failed', (out.stderr.strip().splitlines() or ['kubectl kustomize failed'])[-1]
    try:
        return [d for d in yaml.safe_load_all(out.stdout) if isinstance(d, dict)], None
    except yaml.YAMLError as error:
        return 'failed', str(error).splitlines()[0]


# Memory (requests, limits) in MiB: each namespace's quota (homelab platform/agent-apps-baseline{,-prod}/
# resource-quota.yaml) and each block's pod (platform/building-blocks/<type>/templates/statefulset.yaml).
NAMESPACE_MEMORY_MI = {'dev': (1024, 2048), 'prod': (2048, 4096),
                      # a fetch zone's (platform/agent-apps-baseline-fetch/resource-quota.yaml), dev and production
                      'fetch/dev': (768, 4096), 'fetch/prod': (768, 4096)}
BLOCK_MEMORY_MI = {'postgres': (128, 512), 'redis': (64, 256)}


def pod_memory_mi(pod):
    """(requests, limits) MiB of a pod spec: its containers summed, or its largest init container if that is more.
    A size not written in Mi or Gi counts as 0, so the rollout check only warns on what it can read."""
    def of(container, kind):
        return memory_mi(((container.get('resources') or {}).get(kind) or {}).get('memory')) or 0
    return tuple(max(sum(of(c, kind) for c in pod.get('containers') or []),
                     max((of(c, kind) for c in pod.get('initContainers') or []), default=0))
                 for kind in ('requests', 'limits'))


def rollout_pods(spec, replicas):
    """(maxSurge, maxUnavailable) of a Deployment's RollingUpdate as pod counts, as Kubernetes resolves them: a
    percentage of the replicas (default 25% each), surge rounded up and unavailable rounded down; both 0 means 1
    unavailable."""
    rolling = (spec.get('strategy') or {}).get('rollingUpdate') or {}
    def resolve(key, round_up):
        value = str(rolling.get(key, '25%'))
        if value.endswith('%') and value[:-1].isdigit():
            scaled = replicas * int(value[:-1])
            return -(-scaled // 100) if round_up else scaled // 100
        return int(value) if value.isdigit() else 1
    surge, unavailable = resolve('maxSurge', True), resolve('maxUnavailable', False)
    return surge, (1 if surge == 0 and unavailable == 0 else unavailable)


def check_rollout_room(where, overlay, docs, services):
    """A RollingUpdate that may not stop an old pod first (maxUnavailable 0, the default for fewer than 4 replicas)
    must start a new pod beside the old ones, so the namespace quota has to hold one more pod, with the blocks'.
    When it can't, every new pod is refused and the old image keeps running. With maxUnavailable 1 or more the
    controller frees room first, and a larger surge only slows it down, so neither warns."""
    quota = NAMESPACE_MEMORY_MI.get(overlay)
    if not quota:
        return []
    steady = [0, 0]
    for block in (services or {}).values():
        for i, mi in enumerate(BLOCK_MEMORY_MI.get((block or {}).get('type') if isinstance(block, dict) else None,
                                                   (0, 0))):
            steady[i] += mi
    rolling = []
    for doc in docs:
        spec = doc.get('spec') or {}
        if doc.get('kind') not in ('Deployment', 'StatefulSet'):
            continue
        replicas = spec.get('replicas', 1) if isinstance(spec.get('replicas', 1), int) else 1
        pod = pod_memory_mi((spec.get('template') or {}).get('spec') or {})
        for i in (0, 1):
            steady[i] += pod[i] * replicas
        if doc.get('kind') == 'Deployment' and (spec.get('strategy') or {}).get('type', 'RollingUpdate') == 'RollingUpdate':
            if rollout_pods(spec, replicas)[1] == 0:
                rolling.append(((doc.get('metadata') or {}).get('name', '?'), list(pod)))
    found = []
    for name, extra in rolling:
        for i, kind in enumerate(('requests', 'limits')):
            need = steady[i] + extra[i]
            if extra[i] and need > quota[i]:
                found.append(finding('warning', f'{where}: Deployment {name}',
                                     f'a rolling update needs {need}Mi of memory {kind} (one new pod beside the old '
                                     f'ones, the rest of the app and its blocks), more than the {quota[i]}Mi {overlay} '
                                     f'quota: the new pod is refused and the old image keeps running. Lower the '
                                     f'{kind}, allow the rollout to stop an old pod first (rollingUpdate.maxUnavailable: 1), '
                                     f'or use spec.strategy.type: Recreate (about a minute of downtime per deploy)', 'rules "Storage and resources"'))
                break
    return found


def check_fetch_volumes(where, docs):
    """A fetch zone's own volumes (homelab#1429): at most one beside the queue's (the zone's quota holds 2 PVCs) and at
    most 1Gi (its LimitRange); the cluster refuses anything more, so the deploy would never finish."""
    claims = [d for d in docs if d.get('kind') == 'PersistentVolumeClaim']
    found = []
    if len(claims) > FETCH_MAX_VOLUMES:
        names = ', '.join(sorted(str((c.get('metadata') or {}).get('name', '?')) for c in claims))
        found.append(finding('error', where, f'{len(claims)} PersistentVolumeClaims ({names}): a fetch zone holds one '
                             'volume of a worker\'s own beside the queue\'s (the zone\'s quota)', 'fetch'))
    for claim in claims:
        size = (((claim.get('spec') or {}).get('resources') or {}).get('requests') or {}).get('storage')
        mi = memory_mi(size)
        if mi is None or mi > FETCH_MAX_VOLUME_MI:
            found.append(finding('error', f'{where}: PersistentVolumeClaim {(claim.get("metadata") or {}).get("name", "?")}',
                                 f'a fetch zone\'s volume is at most 1Gi (the zone\'s LimitRange), not {size or "unset"}',
                                 'fetch'))
    return found


def app_services(local):
    """deploy/app.yaml's `services:` in the deploy/ directory `local`, or {} when it can't be read."""
    try:
        spec = yaml.safe_load((local / 'app.yaml').read_text())
    except (OSError, yaml.YAMLError):
        return {}
    services = spec.get('services') if isinstance(spec, dict) else None
    return services if isinstance(services, dict) else {}


def check_rendered(root, name):
    """The rules CI applies to deploy/ rendered by kustomize (build-app.yaml "Render and check deploy/"): each
    overlay's namespace, the kinds an app may deploy, Ingress hosts and middlewares, and the `app` container the
    platform pins the commit on. Returns (findings, skipped): skipped names what couldn't be rendered here."""
    local = deploy_dir(root)
    if not local or not name or not any((local / 'base').glob('*.y*ml')):
        return [], []
    found, skipped, rendered = [], [], []
    domain = LAB.split('.', 1)[1]
    overlays = [('dev', f'{name}-dev'), ('prod', name)]
    if any((local / FETCH_DIR / 'base').glob('*.y*ml')):  # the fetch zone (check_fetch_zone reports the layout)
        overlays += [(f'{FETCH_DIR}/dev', f'{name}-fetch-dev'), (f'{FETCH_DIR}/prod', f'{name}-fetch')]
    for overlay, namespace in overlays:
        where = f'{DEPLOY}/{overlay}'
        fetch = overlay.startswith(f'{FETCH_DIR}/')
        if overlay.endswith('dev') and not (local / overlay / 'kustomization.yaml').is_file():
            continue  # check_deploy_files reports a missing dev overlay
        if overlay.endswith('prod') and not (local / overlay).is_dir():
            continue  # production is optional, but CI renders deploy/prod whenever it exists
        if not (local / overlay / 'kustomization.yaml').is_file():
            found.append(finding('error', f'{where}/kustomization.yaml', f'missing: CI renders {where} because it '
                                 f'exists (namespace: {namespace}, resources: [../base]), or remove {where}',
                                 'README "How an app is put together"'))
            continue
        docs, why = render_overlay(local, overlay)
        if docs == 'failed':
            found.append(finding('error', where, f'kustomize cannot render it: {why}', 'README "How an app is put together"'))
            continue
        if docs is None:
            skipped.append(f'{where}: not rendered ({why}); CI renders and checks it')
            continue
        rendered.append((overlay, docs))
        if fetch:
            found += check_fetch_volumes(where, docs)
        found += check_rollout_room(where, overlay, docs,
                                    {'queue': {'type': 'redis'}} if fetch else app_services(local))
        found += check_metrics_exposure(where, docs)
        found += check_mcp_exposure(where, docs, None if fetch else app_services(local))
        found += check_optional_secret_env(where, docs)
        found += check_admitted_groups(where, docs)
        lab, public = f'{namespace}.{LAB}', f'{namespace}.{domain}'
        for doc in docs:
            meta = doc.get('metadata') or {}
            kind, label = doc.get('kind', ''), f'{where}: {doc.get("kind", "?")} {meta.get("name", "?")}'
            group = str(doc.get('apiVersion', '')).rpartition('/')[0]
            if meta.get('namespace') not in (None, namespace):
                found.append(finding('error', label, f'namespace must be {namespace} (found {meta["namespace"]})',
                                     'README "How an app is put together"'))
            if fetch and (group, kind) not in FETCH_ALLOWED_KINDS:
                found.append(finding('error', label, f'{kind} ({group or "core"}) is not allowed in a fetch zone '
                                     f'(its workloads, ConfigMaps, PodDisruptionBudgets and one volume of a worker\'s '
                                     f'own only; the platform adds the queue)', 'fetch'))
            elif (group, kind) not in ALLOWED_KINDS:
                found.append(finding('error', label, f'{kind} ({group or "core"}) is not allowed in an app',
                                     'rules "Not allowed"'))
            if kind == 'Ingress':
                hosts = {r.get('host') for r in (doc.get('spec') or {}).get('rules') or []}
                middlewares = [m.strip() for m in (meta.get('annotations') or {}).get(
                    'traefik.ingress.kubernetes.io/router.middlewares', '').split(',') if m.strip()]
                allowed = {lab, public} if overlay == 'prod' else {lab}
                see = 'rules "Networking and access"'
                if len(hosts) != 1 or not hosts <= allowed:
                    found.append(finding('error', label, f'one host per Ingress, one of {", ".join(sorted(allowed))} '
                                         f'(found {", ".join(sorted(h or "none" for h in hosts)) or "none"})', see))
                elif hosts == {lab} and LAB_AUTH not in middlewares:
                    found.append(finding('error', label, f'an internal host needs the middleware {LAB_AUTH}', see))
                elif hosts == {public} and (not middlewares or middlewares[0] != STRIP_AUTH or LAB_AUTH in middlewares):
                    found.append(finding('error', label, f'a public host needs {STRIP_AUTH} first (then {PUBLIC_AUTH} '
                                         f'on signed-in paths), never {LAB_AUTH}', see))
                elif hosts == {public} and PUBLIC_AUTH not in middlewares and middlewares[1:2] != [STRIP_TOKEN]:
                    found.append(finding('error', label, f'a public host without sign-in needs {STRIP_TOKEN} second, right '
                                         f'after {STRIP_AUTH}: a visitor\'s Authorization header never reaches the app', see))
            if overlay == 'dev' and kind == 'Deployment' and meta.get('name') == name:
                containers = [c.get('name') for c in ((doc.get('spec') or {}).get('template') or {}).get('spec', {})
                              .get('containers') or []]
                if 'app' not in containers:
                    found.append(finding('error', label, f'needs a container named `app` (it has {containers}): the '
                                         'platform pins the commit and image on it',
                                         'rules "Apps with their own repo"'))
    if rendered:
        more, missed = check_admission(name, rendered)
        found, skipped = found + more, skipped + missed
        more, missed = check_schemas(rendered)
        found, skipped = found + more, skipped + missed
    return found, skipped


# App metrics (homelab docs/app-metrics.md): a pod opts in with this label and a container port named
# `metrics`; the platform's PodMonitor scrapes that port for the apps' own Prometheus, which alone may reach it.
METRICS_LABEL = 'homelab.davidlarrimore.com/metrics'
METRICS_SEE = 'metrics "Opting in"'
POD_KINDS = ('Deployment', 'StatefulSet', 'DaemonSet', 'ReplicaSet', 'Job')


def pod_templates(docs):
    """(doc, pod template) for each workload in a rendered overlay (a CronJob's through its jobTemplate)."""
    for doc in docs:
        spec = doc.get('spec') or {}
        if doc.get('kind') in POD_KINDS:
            yield doc, spec.get('template') or {}
        elif doc.get('kind') == 'CronJob':
            yield doc, ((spec.get('jobTemplate') or {}).get('spec') or {}).get('template') or {}


def check_metrics_exposure(where, docs):
    """The metrics opt-in on a rendered overlay: the label needs the value "true" and a container port named
    `metrics`; a `metrics` port without the label is never scraped (a warning); and no Service may reach the
    metrics port, by its name or its number (the cluster's Kyverno sees only the name)."""
    found, exposed = [], []  # exposed: (pod labels, metrics container port numbers)
    for doc, template in pod_templates(docs):
        label = f'{where}: {doc.get("kind")} {(doc.get("metadata") or {}).get("name", "?")}'
        labels = (template.get('metadata') or {}).get('labels') or {}
        ports = [port for c in (template.get('spec') or {}).get('containers') or [] for port in c.get('ports') or []]
        numbers = [port.get('containerPort') for port in ports if port.get('name') == 'metrics']
        if METRICS_LABEL in labels:
            if str(labels[METRICS_LABEL]) != 'true' or not numbers:
                found.append(finding('error', label, f'the pod label {METRICS_LABEL} needs the value "true" and a '
                                     'container port named `metrics` (the port Prometheus scrapes, path /metrics)',
                                     METRICS_SEE))
        elif numbers:
            found.append(finding('warning', label, f'has a container port named `metrics` but its pods lack the label '
                                 f'{METRICS_LABEL}: "true", so nothing collects those metrics. Add the label to the '
                                 'pod template, or rename the port', METRICS_SEE))
        if numbers:
            exposed.append((labels, set(numbers)))
    for doc in docs:
        if doc.get('kind') != 'Service':
            continue
        spec = doc.get('spec') or {}
        selector = spec.get('selector') or {}
        for port in spec.get('ports') or []:
            target = port.get('targetPort', port.get('port'))
            for labels, numbers in exposed:
                if selector and all(labels.get(k) == v for k, v in selector.items()) and \
                        (port.get('name') == 'metrics' or target == 'metrics' or target in numbers):
                    found.append(finding('error', f'{where}: Service {(doc.get("metadata") or {}).get("name", "?")}',
                                         f'reaches the metrics port (port {port.get("port")} → {target}): metrics are '
                                         'scraped inside the cluster only, never served through a Service or Ingress. '
                                         'Remove that port from the Service', METRICS_SEE))
    return found


# An app's MCP port (homelab-apps docs/platform/mcp.md): a container port named `mcp`, carried by one Service named
# `mcp` with only that port. The mcp block's route (/mcp on the app's .lab host) is the only Ingress to it, made by
# the platform, never by the app; the cluster's Kyverno sees names only, so numbers are compared here.
MCP_SEE = 'mcp "Opting in"'


def check_mcp_exposure(where, docs, blocks=None):
    """The `mcp` port on a rendered overlay: only Service `mcp` reaches it, that Service carries nothing else and
    selects pods that have the port, no Ingress of the app's routes to it, and no fetch zone serves it. With the
    app's blocks (`services:`), an mcp block needs Service `mcp`, and a Service `mcp` without the block is reached
    by nothing (LiteLLM's MCP gateway was removed; a warning). A warning for an `mcp-callers` ExternalSecret,
    anywhere: only the gateway wrote one, so it has nothing to read."""
    found, serving = [], []  # serving: (pod labels, mcp container port numbers)
    requested = sorted(name for name, svc in (blocks or {}).items() if isinstance(svc, dict) and svc.get('type') == 'mcp')
    has_service = any(doc.get('kind') == 'Service' and (doc.get('metadata') or {}).get('name') == 'mcp' for doc in docs)
    if requested and not has_service:
        found.append(finding('error', where, f'block {requested[0]} (mcp) is requested but there is no Service `mcp`: '
                             "the block's /mcp route would reach nothing. Add the Service and the container port "
                             'named `mcp`', MCP_SEE))
    elif blocks is not None and has_service and not requested:
        found.append(finding('warning', f'{where}: Service mcp', 'serves MCP without the mcp block, so nothing '
                             'reaches it (LiteLLM\'s MCP gateway was removed): request `type: mcp` in deploy/app.yaml '
                             'and check tokens with the guide\'s verifier', MCP_SEE))
    fetch = f'/{FETCH_DIR}/' in f'{where}/'
    for _doc, template in pod_templates(docs):
        ports = [port for c in (template.get('spec') or {}).get('containers') or [] for port in c.get('ports') or []]
        numbers = {port.get('containerPort') for port in ports if port.get('name') == 'mcp'}
        if numbers:
            serving.append(((template.get('metadata') or {}).get('labels') or {}, numbers))
    for doc in docs:
        meta = doc.get('metadata') or {}
        if doc.get('kind') == 'Service':
            spec, name = doc.get('spec') or {}, meta.get('name', '?')
            selector, ports = spec.get('selector') or {}, spec.get('ports') or []
            selected = [numbers for labels, numbers in serving
                        if selector and all(labels.get(k) == v for k, v in selector.items())]
            reaching = [port for port in ports if port.get('name') == 'mcp' or
                        port.get('targetPort', port.get('port')) == 'mcp' or
                        any(port.get('targetPort', port.get('port')) in numbers for numbers in selected)]
            if fetch and (name == 'mcp' or reaching):
                found.append(finding('error', f'{where}: Service {name}', 'a fetch zone can\'t serve MCP: the mcp '
                                     'block\'s route reaches only the app\'s own namespace; serve it from deploy/base',
                                     MCP_SEE))
            elif name != 'mcp' and reaching:
                found.append(finding('error', f'{where}: Service {name}',
                                     f'reaches the mcp port (port {reaching[0].get("port")} → '
                                     f'{reaching[0].get("targetPort", reaching[0].get("port"))}): the MCP port is '
                                     'served only by its own Service named `mcp`, which only the mcp block\'s '
                                     '/mcp route reaches. Remove that port from this Service', MCP_SEE))
            elif name == 'mcp':
                if len(ports) != 1 or ports[0].get('name') != 'mcp' or ports[0].get('targetPort') != 'mcp':
                    found.append(finding('error', f'{where}: Service mcp', 'carries exactly one port, named `mcp`, '
                                         'with targetPort `mcp` (the container port), and nothing else', MCP_SEE))
                elif not selected:
                    found.append(finding('error', f'{where}: Service mcp', 'selects no pod with a container port '
                                         'named `mcp`, so /mcp would reach nothing', MCP_SEE))
        elif doc.get('kind') == 'ExternalSecret':
            spec = doc.get('spec') or {}
            keys = [((item.get('extract') or {}).get('key') or '') for item in spec.get('dataFrom') or []] + [
                ((item.get('remoteRef') or {}).get('key') or '') for item in spec.get('data') or []]
            if any(str(key).rstrip('/').endswith('/mcp-callers') for key in keys):
                found.append(finding('warning', f'{where}: ExternalSecret {meta.get("name", "?")}',
                                     'reads mcp-callers, which only LiteLLM\'s MCP gateway wrote, and the gateway '
                                     'was removed: delete it, and its volume; the caller is the token\'s subject',
                                     MCP_SEE))
        elif doc.get('kind') == 'Ingress':
            spec = doc.get('spec') or {}
            backends = [((spec.get('defaultBackend') or {}).get('service') or {}).get('name')] + [
                ((path.get('backend') or {}).get('service') or {}).get('name')
                for rule in spec.get('rules') or [] for path in (rule.get('http') or {}).get('paths') or []]
            if 'mcp' in backends:
                found.append(finding('error', f'{where}: Ingress {meta.get("name", "?")}',
                                     'routes to Service `mcp`: the mcp block makes the only route to it (/mcp on the '
                                     'app\'s .lab host, the token checked by the server); request the block instead',
                                     MCP_SEE))
    return found


def check_optional_secret_env(where, docs):
    """An env var from a Secret that the rendered overlay's own ExternalSecret makes, marked optional (env's
    secretKeyRef, or envFrom's secretRef): env is fixed when the container starts, and Argo CD applies the
    ExternalSecret and the Deployment in one sync, so the pod can start before the Secret exists (designer-service#45
    and #87: the pod started at :52, the Secret at :53). The pod then runs without the value until something restarts it. A warning:
    the sync usually wins the race. The fix, a volume of that Secret with optional: true, is updated in the running
    pod once the Secret exists, and is never reported."""
    made = {}  # Secret name: the ExternalSecret that makes it
    for doc in docs:
        if doc.get('kind') == 'ExternalSecret':
            meta = doc.get('metadata') or {}
            target = ((doc.get('spec') or {}).get('target') or {}).get('name') or meta.get('name')
            made[target] = meta.get('name', '?')
    found = []
    for doc, template in pod_templates(docs) if made else ():
        spec = template.get('spec') or {}
        label = f'{where}: {doc.get("kind")} {(doc.get("metadata") or {}).get("name", "?")}'
        for container in (spec.get('initContainers') or []) + (spec.get('containers') or []):
            refs = [(f'env {item.get("name")}', ((item.get('valueFrom') or {}).get('secretKeyRef')) or {})
                    for item in container.get('env') or [] if isinstance(item, dict)]
            refs += [('envFrom', source.get('secretRef') or {})
                     for source in container.get('envFrom') or [] if isinstance(source, dict)]
            for what, ref in refs:
                if ref.get('optional') is True and ref.get('name') in made:
                    found.append(finding('warning', label, f'container {container.get("name")}: {what} reads Secret '
                                         f'{ref["name"]} (made by ExternalSecret {made[ref["name"]]}) with optional: '
                                         'true. Env is fixed when the container starts, so a pod that starts before '
                                         'the ExternalSecret syncs runs without the value until it restarts: mount '
                                         'the Secret as a volume with optional: true and read the file when the '
                                         'value is needed', 'rules "Secrets"'))
    return found


def tool_missing(tool, what):
    """The `skipped` line for a check whose tool isn't installed here."""
    return f'{DEPLOY}: {what} not checked ({tool} is not installed: {TOOL_INSTALL[tool]}); CI checks them'


def run_tool(argv, timeout, **kwargs):
    """(result, None) from running a check's tool, or (None, why) when it couldn't start or didn't finish: the
    caller reports that as a skipped check (an error with --strict), never a crash that loses the other findings."""
    tool = pathlib.Path(argv[0]).name
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kwargs), None  # nosec B603  # a check's tool as a list, no shell  # noqa: PLW1510
    except subprocess.TimeoutExpired:
        return None, f'{tool} did not finish within {timeout}s'
    except OSError as error:
        return None, f'{tool} could not run: {error.strerror or error}'


OWNER_GROUP, AGENT_GROUP = 'homelab-admins', 'homelab-agents'
GROUP_LIST = re.compile(r'[\w.-]+(?:[\s|,;]+[\w.-]+)*')
USER_SEE = 'rules "Knowing who the user is"'  # `magehand guide` finds sections; the two rules are paragraphs of this one


def check_admitted_groups(where, docs):
    """A setting that lists sign-in groups (an env value or a ConfigMap's, its whole value group names) and doesn't
    follow "Who reaches dev and production": dev admits the lab's agents beside the owner, production the owner only.
    Warnings: a setting can hold a group for something else (an area that is the owner's alone even on dev)."""
    settings = {}  # name -> (value, first place), once however many containers repeat it
    for doc in docs:
        label = f'{doc.get("kind", "?")} {(doc.get("metadata") or {}).get("name", "?")}'
        if doc.get('kind') == 'ConfigMap':
            for key, value in (doc.get('data') or {}).items():
                if isinstance(value, str):  # a forgotten `|` leaves a mapping here
                    settings.setdefault((key, value), label)
    for doc, template in pod_templates(docs):
        if doc.get('kind') in ('Job', 'CronJob'):  # no signed-in request reaches one (designer-service's share base's env)
            continue
        label = f'{doc.get("kind", "?")} {(doc.get("metadata") or {}).get("name", "?")}'
        spec = template.get('spec') or {}
        for container in (spec.get('initContainers') or []) + (spec.get('containers') or []):
            for item in container.get('env') or []:
                if isinstance(item.get('value'), str):
                    settings.setdefault((item.get('name'), item['value']), label)
    found = []
    for (name, value), label in settings.items():
        if not GROUP_LIST.fullmatch(value.strip()):
            continue
        groups = set(re.split(r'[\s|,;]+', value.strip()))
        owner, agents = OWNER_GROUP in groups, AGENT_GROUP in groups
        if where.endswith('/prod'):
            text = (f'{name} admits {AGENT_GROUP} in production, where signed-in areas are the owner\'s only: keep '
                    f'{AGENT_GROUP} to {where[:-len("prod")]}dev') if agents else None
        elif owner and not agents:
            text = (f'{name} is {value}, without {AGENT_GROUP}. If it guards an area that is the owner\'s alone even on '
                    f'dev (an admin API), leave it and say so in the PR. If it decides who may use the app, dev admits '
                    f'the lab\'s agents too: add {AGENT_GROUP} to it in {where} (the app must accept several groups, '
                    'separated by |)')
        elif agents and not owner:
            text = (f'{name} is {value}, which locks the owner out of dev: add {OWNER_GROUP} to it (the '
                    'app must accept several groups, separated by |)')
        else:
            text = None
        if text:
            found.append(finding('warning', f'{where}: {label}', f'{text} (the guide\'s "Who reaches dev and production")', USER_SEE))
    return found


def check_admission(name, rendered):
    """The cluster's admission policies (Kyverno) on each rendered overlay, as homelab-apps CI runs them: the
    render made to look as Argo CD applies it (the app's own image pinned by a digest, and the Application's
    tracking id, which the production policies match on). (findings, skipped)."""
    kyverno = shutil.which('kyverno')
    if not kyverno:
        return [], [tool_missing('kyverno', 'admission policies')]
    names = [n for n in github_dir(APPS_REPO, POLICY_DIR) if n.endswith(('.yaml', '.yml'))]
    if not names:
        return [], [f'{DEPLOY}: admission policies not checked (cannot read {APPS_REPO} {POLICY_DIR}); CI checks them']
    found, skipped, see = [], [], 'rules "Every workload must"'
    with tempfile.TemporaryDirectory() as tmp:
        policies = pathlib.Path(tmp) / 'policies'
        policies.mkdir()
        for n in names:
            (policies / n).write_text(github_file(APPS_REPO, f'{POLICY_DIR}/{n}'))
        for overlay, docs in rendered:
            where, env = f'{DEPLOY}/{overlay}', 'prod' if overlay.endswith('prod') else 'dev'
            # The Application Argo CD applies it as: <app>-dev / <app>-prod, a fetch zone <app>-fetch-dev / -prod.
            application = f'{name}-fetch-{env}' if overlay.startswith(f'{FETCH_DIR}/') else f'{name}-{env}'
            kdir = pathlib.Path(tmp) / overlay.replace('/', '-')
            kdir.mkdir()
            (kdir / 'app.yaml').write_text(yaml.safe_dump_all(docs, sort_keys=False))
            (kdir / 'kustomization.yaml').write_text(json.dumps({
                'resources': ['app.yaml'],
                'images': [{'name': f'ghcr.io/davidlarrimore/homelab-apps/{name}', 'digest': POLICY_DIGEST}],
                'commonAnnotations': {'argocd.argoproj.io/tracking-id': f'{application}:policy-check'}}))
            applied, why = run_tool(['kubectl', 'kustomize', str(kdir)], 60)
            if why:
                skipped.append(f'{where}: admission policies not checked ({why}); CI checks them')
                continue
            if applied.returncode:
                found.append(finding('error', where, 'cannot prepare it for the admission policies: '
                                     + (applied.stderr.strip().splitlines() or ['kubectl kustomize failed'])[-1], see))
                continue
            (kdir / 'applied.yaml').write_text(applied.stdout)
            out, why = run_tool([kyverno, 'apply', str(policies), '--resource', str(kdir / 'applied.yaml')], 120)
            if why:
                skipped.append(f'{where}: admission policies not checked ({why}); CI checks them')
                continue
            text = out.stdout + out.stderr
            m = re.search(r'pass: (\d+), fail: (\d+), warn: \d+, error: (\d+)', text)
            if not m:
                found.append(finding('error', where, 'Kyverno gave no result: '
                                     + (text.strip().splitlines() or ['no output'])[-1], see))
            elif int(m.group(2)) or int(m.group(3)):
                found += [finding('error', where, f'the cluster would refuse it: {refusal}', see)
                          for refusal in policy_refusals(text)]
    return found, skipped


def policy_refusals(text):
    """Each refusal in `kyverno apply`'s output ("policy P -> resource R failed:" and its numbered reasons,
    "1 -  why" in 1.19, "1. rule: why" before), one string each; the output's own lines when it has none."""
    refusals, current = [], None
    for line in text.splitlines():
        line = line.strip()  # noqa: PLW2901
        head = re.match(r'policy (\S+) -> resource (\S+) (?:failed|error)', line)
        if head:
            current = [f'{head.group(1)} on {head.group(2).strip("/").rsplit("/", 1)[-1]}']
            refusals.append(current)
        elif current is not None and re.match(r'\d+(?:\.|\s+-)\s', line):
            current.append(re.sub(r'^\d+(?:\.|\s+-)\s+', '', line))
        elif not line:
            current = None
    if refusals:
        return [': '.join([r[0], '; '.join(r[1:])]) if len(r) > 1 else r[0] for r in refusals]
    lines = [line for line in text.strip().splitlines() if line.strip() and not line.startswith('Applying')]
    return ['\n          '.join(lines[-15:]) or 'Kyverno reported a failure']


def check_schemas(rendered):
    """Each rendered overlay against the Kubernetes and CRD schemas (kubeconform -strict, as CI runs it): an
    unknown or misspelled field fails here instead of at deploy. (findings, skipped)."""
    kubeconform = shutil.which('kubeconform')
    if not kubeconform:
        return [], [tool_missing('kubeconform', 'schemas')]
    found, skipped, see = [], [], 'README "How an app is put together"'
    for overlay, docs in rendered:
        where = f'{DEPLOY}/{overlay}'
        out, why = run_tool([kubeconform, '-strict', '-summary', '-schema-location', 'default', '-schema-location',
                             CRD_SCHEMAS], 120, input=yaml.safe_dump_all(docs, sort_keys=False))
        if why:
            skipped.append(f'{where}: schemas not checked ({why}); CI checks them')
            continue
        if out.returncode == 0:
            continue
        lines = [line.strip() for line in (out.stdout + out.stderr).splitlines()
                 if line.strip() and not line.startswith('Summary:')]
        if lines and all(re.search(r'failed downloading schema|could not find schema', line) for line in lines):
            skipped.append(f'{where}: schemas not checked (cannot download them here); CI checks them')
            continue
        found += [finding('error', where, re.sub(r'^stdin - ', '', line), see) for line in lines] or \
            [finding('error', where, f'kubeconform failed (exit {out.returncode})', see)]
    return found, skipped


def parse_post_checks(text):
    """Version 1: a bounded, declarative YAML document. No app code or YAML constructors."""
    if len(text.encode()) > 32768:
        raise ValueError('checks.yaml exceeds 32 KiB')
    class Loader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            if self.check_event(yaml.AliasEvent):
                raise ValueError('checks.yaml aliases are forbidden')
            return super().compose_node(parent, index)

        def construct_mapping(self, node, deep=False):
            keys = [self.construct_object(k, deep=deep) for k, _ in node.value]
            if any(not isinstance(k, str) for k in keys) or len(set(keys)) != len(keys):
                raise ValueError('checks.yaml requires unique string keys')
            return super().construct_mapping(node, deep=deep)
    try:
        doc = yaml.load(text, Loader=Loader)  # nosec B506  # Loader subclasses SafeLoader and rejects aliases/duplicate keys
    except (yaml.YAMLError, RecursionError, ValueError, TypeError):
        raise ValueError('invalid checks.yaml YAML') from None
    if not isinstance(doc, dict) or set(doc) != {'version', 'checks'} or type(doc['version']) is not int \
            or doc['version'] != 1 or not isinstance(doc['checks'], list) or not 1 <= len(doc['checks']) <= 20:
        raise ValueError('checks.yaml needs version: 1 and 1–20 checks')
    for c in doc['checks']:
        if not isinstance(c, dict) or not {'method', 'path', 'status'} <= set(c) \
                or set(c) - {'method', 'path', 'status', 'body_contains', 'json_key'}:
            raise ValueError('check needs method, path, status; optional body_contains OR json_key')
        path = c['path']
        if c['method'] not in ('GET', 'HEAD') or not isinstance(path, str) or len(path) > 2048 \
                or not path.startswith('/') or path.startswith('//') or '#' in path \
                or any(ord(ch) < 33 or ch == '\\' for ch in path) \
                or re.search(r'%25|%2f|%5c', path, re.IGNORECASE) \
                or any(part in ('.', '..') for part in urllib.parse.unquote(path).split('/')):
            raise ValueError('check needs GET/HEAD and an absolute local path without traversal')
        if type(c['status']) is not int or not 100 <= c['status'] <= 599:
            raise ValueError('check status must be an HTTP status integer')
        assertions = set(c) & {'body_contains', 'json_key'}
        if len(assertions) > 1 or (assertions and c['method'] == 'HEAD') \
                or any(not isinstance(c[k], str) or not c[k] or len(c[k]) > 1024 for k in assertions):
            raise ValueError('GET permits one nonempty body_contains or top-level json_key')
    return doc['checks']


def check_post_checks(root):
    path = pathlib.Path(root) / DEPLOY / 'checks.yaml'
    if not path.exists():
        return []  # optional
    try:
        with path.open('rb') as stream:
            raw = stream.read(32769)
        if len(raw) > 32768:
            raise ValueError('checks.yaml exceeds 32 KiB')
        parse_post_checks(raw.decode('utf-8'))
    except (OSError, UnicodeError, ValueError) as error:
        return [finding('error', f'{DEPLOY}/checks.yaml',
                        f'{error}; fix deploy/checks.yaml or remove it to skip dev checks',
                        'rules "Post-deploy checks"')]
    return []


def check_deploy_files(root, name=None):
    """deploy/ holds app.yaml, optional dev checks.yaml, base/ (the Kustomize base), the dev/ overlay (namespace <app>-dev: Argo CD deploys
    it, and registration and CI need it once base/ exists) and the optional prod/ (namespace <app>, needed for
    production releases): merging copies exactly those."""
    local = deploy_dir(root)
    if not local:
        return []
    found = check_post_checks(root)
    for path in sorted(local.rglob('*')):
        rel = path.relative_to(local)
        overlay_file = rel.suffix in ('.yaml', '.yml') and (
            len(rel.parts) == 2 and rel.parts[0] in DEPLOY_DIRS
            or len(rel.parts) == 3 and rel.parts[0] == FETCH_DIR and rel.parts[1] in DEPLOY_DIRS)
        if path.is_file() and not (rel.as_posix() in ('app.yaml', 'checks.yaml') or overlay_file):
            found.append(finding('error', f'{DEPLOY}/{rel.as_posix()}', 'not deployed: deploy/ holds app.yaml, checks.yaml and '
                                 'base/, dev/, prod/ *.yaml only (a fetch zone also fetch/base/, fetch/dev/, '
                                 'fetch/prod/ *.yaml), and a merge with anything else is not deployed',
                                 'README "How an app is put together"'))
    if not any((local / 'base').glob('*.y*ml')):
        try:
            requested = (yaml.safe_load((local / 'app.yaml').read_text()) or {}).get('services')
        except (OSError, yaml.YAMLError, AttributeError):
            requested = True
        # `new --app-name` commits deploy/app.yaml alone (naming the app): that is not yet a deployment, and
        # nothing registers or deploys until base/ exists; asking for blocks without a base is a mistake.
        found.append(finding('error' if requested else 'warning', f'{DEPLOY}/base',
                             'missing: the Kustomize base (Deployment, Service, ...) goes here'
                             + ('' if requested else '; until it exists nothing is deployed or registered'),
                             'README "How an app is put together"'))
    elif not (local / 'dev' / 'kustomization.yaml').is_file():
        # build-app.yaml fails on it and the platform can't register or deploy the app without it.
        found.append(finding('error', f'{DEPLOY}/dev/kustomization.yaml',
                             f'missing: the dev overlay (namespace: {name or "<app>"}-dev, resources: [../base]); '
                             'nothing registers or deploys without it', 'README "How an app is put together"'))
    found += check_fetch_zone(local, name)
    for overlay, namespace in (('dev', f'{name}-dev'), ('prod', name), (f'{FETCH_DIR}/dev', f'{name}-fetch-dev'),
                               (f'{FETCH_DIR}/prod', f'{name}-fetch')):
        path = local / overlay / 'kustomization.yaml'
        if not name or not path.is_file():
            continue
        try:
            spec = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError as error:
            spec = f'not YAML: {error}'
        if not isinstance(spec, dict):
            found.append(finding('error', f'{DEPLOY}/{overlay}/kustomization.yaml', 'not a Kustomization (a YAML '
                                 'mapping with namespace and resources)', 'README "How an app is put together"'))
            continue
        if spec.get('namespace') != namespace:
            found.append(finding('error', f'{DEPLOY}/{overlay}/kustomization.yaml', f'namespace must be {namespace} '
                                 f'(found {spec.get("namespace")!r})', 'README "How an app is put together"'))
        if '../base' not in (spec.get('resources') or []):
            found.append(finding('error', f'{DEPLOY}/{overlay}/kustomization.yaml', 'resources must include ../base',
                                 'README "How an app is put together"'))
    return found


# --- check for a Railway app (homelab docs/plans/railway-hosted-apps.md) --------------
# No Kubernetes files: Railway builds the Dockerfile; deploy/app.yaml's env: is the one declaration of what the app
# reads. The blocks Railway has (postgres and redis as Railway databases, bucket on R2, llm through the lab's public
# LiteLLM route, secret from OpenBao); everything else is a lab feature.
RAILWAY_BLOCKS = ('postgres', 'redis', 'bucket', 'llm', 'secret')  # when the catalog says nothing (an older copy)
RAILWAY_JOB_NAME = re.compile(r'^[a-z0-9]([a-z0-9-]{0,28}[a-z0-9])?$')
RAILWAY_JOB_MIN_MINUTES = 5  # Railway runs a cron service at most every 5 minutes


def railway_block_refusal(catalog, kind):
    """Why block type `kind` isn't available on Railway, or None when it is. The catalog says, per block
    (homelab#985: `railway: reconciler`, `broker` or `{refused: why}`); a catalog without it (an older copy, or none
    read) falls back on RAILWAY_BLOCKS."""
    blocks = (catalog or {}).get('blocks') or {}
    block = blocks.get(kind)
    how = block.get('railway') if isinstance(block, dict) else None
    if how in ('reconciler', 'broker'):
        return None
    if isinstance(how, dict) and how.get('refused'):
        return str(how['refused'])
    if how is None and kind in RAILWAY_BLOCKS:
        return None
    available = sorted(k for k, b in blocks.items() if isinstance(b, dict) and b.get('railway') in
                       ('reconciler', 'broker')) or list(RAILWAY_BLOCKS)
    return f'Railway has {", ".join(available)}'


def railway_job_problem(name, item):
    """Why a deploy/app.yaml `jobs:` entry can't run on Railway, or None (the homelab reconciler's own rules,
    railway_job_problem there: it leaves such a job out). An entry is {schedule: five cron fields in UTC, at least
    RAILWAY_JOB_MIN_MINUTES apart; command: what the app's image runs, then exits}."""
    if not isinstance(name, str) or not RAILWAY_JOB_NAME.match(name):
        return 'a job name is lowercase letters, digits and dashes (30 at most)'
    if not isinstance(item, dict) or set(item) != {'schedule', 'command'}:
        return 'needs exactly schedule: and command:'
    fields = str(item['schedule']).split()
    if len(fields) != 5 or not all(re.fullmatch(r'[0-9*,/-]+', f) for f in fields):
        return 'schedule: five cron fields (minute hour day month weekday), digits and * , / - only'
    minute = fields[0]
    step = re.fullmatch(r'(?:\*|\d+-\d+)/(\d+)', minute)
    if minute == '*' or (step and int(step.group(1)) < RAILWAY_JOB_MIN_MINUTES) or (
            ',' in minute and len(minute.split(',')) > 60 // RAILWAY_JOB_MIN_MINUTES):
        return f"schedule: runs more often than every {RAILWAY_JOB_MIN_MINUTES} minutes (Railway's limit)"
    if not str(item['command']).strip():
        return 'command: is empty'
    return None
RAILWAY_ENV = {'PORT'}  # Railway sets it
RAILWAY_HEALTH = '/healthz'  # the platform's health path for every Railway app (Railway's health check, the probe)
RAILWAY_ENTRY_KEYS = {'from', 'secret', 'setting', 'value', 'optional', 'local'}
LAB_HOST = re.compile(r'\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.lab\.davidlarrimore\.com\b')
AUTHENTIK_HEADER = re.compile(r'x[-_]authentik[-_][a-z]+', re.IGNORECASE)
# A connection pool that keeps idle connections open keeps a sleeping dev (and its database) awake:
# (the library, its pool call, what makes the pool close idle connections, advice).
LONG_LIVED_POOLS = [
    (re.compile(r'\bsqlalchemy\b'), re.compile(r'\bcreate(?:_async)?_engine\s*\('), re.compile(r'\bNullPool\b'),
     'SQLAlchemy keeps idle connections open: pass poolclass=NullPool'),
    (re.compile(r'\bpsycopg_pool\b'), re.compile(r'\b(?:Async)?ConnectionPool\s*\('),
     re.compile(r'\bmin_size\s*=\s*0\b'), 'the pool keeps min_size connections open: pass min_size=0 and a short '
     'max_idle'),
    (re.compile(r'\basyncpg\b'), re.compile(r'\bcreate_pool\s*\('), re.compile(r'\bmin_size\s*=\s*0\b'),
     'the pool keeps min_size connections open: pass min_size=0 and a short max_inactive_connection_lifetime'),
    (re.compile(r'''(?:require\(\s*|from\s+)["']pg["']'''), re.compile(r'\bnew\s+Pool\s*\('),
     re.compile(r'^(?![\s\S]*\b(?:idleTimeoutMillis\s*:\s*0\b|min\s*:\s*[1-9]))'),
     'the pool keeps idle connections open: leave min at 0 and idleTimeoutMillis at about 10000'),
]


def railway_code_findings(rel, text, defaults=()):
    """The rules for a Railway app's code file: nothing lab-only (authentik's headers, *.lab names), and no pool
    that keeps idle database connections open (it keeps a sleeping dev awake). Text can't prove the code uses what
    it names, so only a *.lab name in code (not a comment, not an env read's fallback in `defaults`) is an error."""
    found = []
    for match in LAB_HOST.finditer(text):
        line_start = text.rfind('\n', 0, match.start()) + 1
        quiet = COMMENT_LINE.match(text[line_start:match.start()]) or any(
            start <= match.start() <= end for start, end in defaults)
        found.append(finding('warning' if quiet else 'error', f'{rel}:{line_of(text, match.start())}',
                             f'{match.group(0)}: *.lab names are the lab\'s private network, which a Railway app '
                             "can't reach; read URLs from env (the llm block's base_url is the public route)",
                             RAILWAY_SEE))
    for match in AUTHENTIK_HEADER.finditer(text):
        found.append(finding('warning', f'{rel}:{line_of(text, match.start())}', f'{match.group(0)}: nothing signs a '
                             "Railway app's users in with authentik, and nothing strips the header, so anyone can "
                             'send it: never trust it; sign customers in in the app (Better Auth)', RAILWAY_SEE))
    for library, call, closes, advice in LONG_LIVED_POOLS:
        for match in call.finditer(text) if library.search(text) else ():
            args = call_arguments(text, match.start())
            if args is not None and not closes.search(args[0]):
                found.append(finding('warning', f'{rel}:{line_of(text, match.start())}', f'{advice}: open idle '
                                     'connections keep a sleeping dev awake, and it costs while idle', RAILWAY_SEE))
    return found


def railway_deploy_files(root, entry):
    """deploy/ of a Railway app holds app.yaml and checks.yaml only: no base/, dev/, prod/ or fetch/ (Kubernetes
    files), except while it moves to the lab (moving_to: lab), when the destination's layout is accepted."""
    local = pathlib.Path(root) / DEPLOY
    if not (local / 'app.yaml').is_file():
        return [finding('error', f'{DEPLOY}/app.yaml', 'missing: a Railway app declares its blocks and every '
                        'variable it reads there (app:, services:, env:)', RAILWAY_SEE)]
    found = check_post_checks(root)
    if not (local / 'checks.yaml').is_file():
        found.append(finding('warning', f'{DEPLOY}/checks.yaml', f'missing: the post-deploy probe (GET '
                             f'{RAILWAY_HEALTH}, status 200) runs from it', 'rules "Post-deploy checks"'))
    reported = set()
    for path in sorted(local.rglob('*')):
        rel = path.relative_to(local)
        if not path.is_file() or rel.as_posix() in ('app.yaml', 'checks.yaml'):
            continue
        top = rel.parts[0] if len(rel.parts) > 1 else None
        if top in DEPLOY_DIRS + (FETCH_DIR,):
            if entry.get('moving_to') == 'lab' or top in reported:
                continue
            reported.add(top)
            found.append(finding('error', f'{DEPLOY}/{top}', 'a Railway app has no Kubernetes files (Railway '
                                 f'runs the Dockerfile): remove {DEPLOY}/{top}/', RAILWAY_SEE))
        else:
            found.append(finding('warning', f'{DEPLOY}/{rel.as_posix()}', 'not used: deploy/ of a Railway app holds '
                                 'app.yaml and checks.yaml only', RAILWAY_SEE))
    return found


def railway_env_entry(var, item, services, catalog):
    """Why deploy/app.yaml env: VAR's entry is wrong (a list of texts, empty when it is fine)."""
    if not isinstance(var, str) or not ENV_VAR.match(var):
        return [f'{var!r} is not a variable name (capitals, digits and _)']
    if not isinstance(item, dict):
        return [f'{var}: must be a mapping: {{from: BLOCK.KEY}}, {{secret: true}} or {{setting: true, value: ...}}']
    problems = []
    unknown = sorted(set(map(str, item)) - RAILWAY_ENTRY_KEYS)
    if unknown:
        problems.append(f'{var}: unknown keys {", ".join(unknown)} (from, secret, setting, value, optional, local)')
    kinds = [k for k in ('from', 'secret', 'setting') if k in item]
    if len(kinds) != 1:
        return problems + [f'{var}: needs exactly one of from: BLOCK.KEY, secret: true, setting: true']
    if var in RAILWAY_ENV:
        problems.append(f'{var}: Railway sets it; leave it out')
    if kinds == ['from']:
        block, _, key = str(item['from']).partition('.')
        svc = services.get(block)
        kind = svc.get('type') if isinstance(svc, dict) else None
        if not key or kind is None:
            problems.append(f'{var}: from: {item["from"]!r} names no block of services: (BLOCK.KEY)')
        else:
            spec = block_spec(catalog, kind)
            if spec['keys'] and key not in spec['keys']:
                problems.append(f'{var}: block {block} ({kind}) has no key {key!r}; keys: {", ".join(spec["keys"])}')
            option = spec['key_options'].get(key)
            wanted = ENUM_OPTION_VALUES.get(option, True)
            if option and svc.get(option) != wanted:
                problems.append(f'{var}: key {key} exists only with `{option}: '
                                f'{"true" if wanted is True else wanted}` on block {block}')
    elif item[kinds[0]] is not True:
        problems.append(f'{var}: {kinds[0]}: must be true')
    if 'value' in item and kinds != ['setting']:
        problems.append(f'{var}: value: is for a setting only (a secret\'s value is in OpenBao, never in Git)')
    if 'value' in item and not isinstance(item['value'], (str, int, float, bool)):
        problems.append(f'{var}: value: must be one plain value')
    if isinstance(item.get('value'), str) and LAB_HOST.search(item['value']):
        problems.append(f'{var}: value: names a *.lab host, which a Railway app can\'t reach')
    for field in ('value', 'local'):
        if field in item and SECRET_VALUE_RE.match(str(item[field])):
            problems.append(f'{var}: {field}: looks like a key or token: this file is in Git; a secret is '
                            '{secret: true} and its value goes in OpenBao')
    if 'optional' in item and not isinstance(item['optional'], bool):
        problems.append(f'{var}: optional: must be true or false')
    if 'local' in item and not isinstance(item['local'], (str, int, float, bool)):
        problems.append(f'{var}: local: must be one plain value')
    return problems


def check_railway_app(app, catalog, root=None):
    """The rules for a Railway app's deploy/app.yaml: its name, the blocks Railway has, and env: (every variable
    the app reads, each from a block's key, a secret or a setting); with the checkout (`root`), also its deploy/
    files and whether ui-check.yaml gives CI's browser check every variable the app needs."""
    at = f'{DEPLOY}/app.yaml'
    found = check_app_name(app)
    spec = app['spec']
    if 'source' in spec:
        found.append(finding('error', at, 'source: is added by the copy in homelab-apps; remove it here',
                             'README "How an app is put together"'))
    if 'fetch' in spec:
        found.append(finding('error', at, 'fetch: fetch zones are a lab feature; a Railway app has none',
                             RAILWAY_SEE))
    services = spec.get('services', {})
    if not isinstance(services, dict):
        found.append(finding('error', at, 'services: must be a mapping of block name to {type: ...}', 'blocks'))
        services = {}
    for block, svc in sorted(services.items(), key=lambda kv: str(kv[0])):
        kind = svc.get('type') if isinstance(svc, dict) else None
        refused = railway_block_refusal(catalog, kind)
        if refused:
            found.append(finding('error', at, f'block {block}: type {kind!r} is not available on Railway: {refused}',
                                 RAILWAY_SEE))
        elif kind == 'bucket' and svc.get('access') == 'internal':
            found.append(finding('error', at, f'block {block}: access: internal is the lab\'s own object store; '
                                 'a Railway app\'s buckets are on R2 (private or public)', RAILWAY_SEE))
    declared = spec.get('env', {})
    if not isinstance(declared, dict):
        found.append(finding('error', at, 'env: must be a mapping of VAR to {from: BLOCK.KEY}, {secret: true} or '
                             '{setting: true, value: ...}', RAILWAY_SEE))
        declared = {}
    for var, item in declared.items():
        for problem in railway_env_entry(var, item, services, catalog):
            found.append(finding('error', at, f'env {problem}', RAILWAY_SEE))
    jobs = spec.get('jobs', {})
    if not isinstance(jobs, dict):
        found.append(finding('error', at, 'jobs: must be a mapping of NAME to {schedule: ..., command: ...}',
                             RAILWAY_SEE))
        jobs = {}
    for job, item in jobs.items():
        problem = railway_job_problem(job, item)
        if problem:
            found.append(finding('error', at, f'job {job}: {problem}; the platform leaves it out', RAILWAY_SEE))
    if root is None:
        return found
    found += railway_deploy_files(root, app.get('host_entry') or {})
    path = pathlib.Path(root) / 'ui-check.yaml'
    try:
        ui = yaml.safe_load(path.read_text()) if path.is_file() else None
    except (OSError, yaml.YAMLError):
        ui = None  # the browser check reports it
    supplied = set(map(str, ui.get('env') or {})) if isinstance(ui, dict) and isinstance(ui.get('env') or {}, dict) else set()
    for var, item in declared.items():
        if not isinstance(item, dict) or item.get('optional') is True or var in supplied or 'local' in item \
                or (item.get('setting') is True and 'value' in item):
            continue
        found.append(finding('error', 'ui-check.yaml', f'{var} is required ({at} env:, not optional) and nothing '
                             "gives it to CI's browser check, so the image can't start there: add it to "
                             f'ui-check.yaml env:, or give it a non-secret local: placeholder in {at}', RAILWAY_SEE))
    return found


def lab_env_declared(root, entry):
    """A lab app's deploy/app.yaml with env: (a Railway app's declaration), when the register certainly says the
    lab: it lists the app there, or doesn't list it, and no move involves Railway. Never when the host map couldn't
    be read (check reports that), nor for a Railway app moving to the lab (Railway is still active, so env: stays
    until the move finishes)."""
    if entry.get('problem') or 'railway' in (entry.get('host'), entry.get('moving_to')):
        return []
    local = deploy_dir(root)
    try:
        spec = yaml.safe_load((local / 'app.yaml').read_text()) if local else None
    except (OSError, yaml.YAMLError):
        return []
    if not isinstance(spec, dict) or 'env' not in spec:
        return []
    where = 'lists it in the lab' if entry.get('listed') else "doesn't list it, so it runs in the lab"
    return [finding('error', f'{DEPLOY}/app.yaml', f"env: is a Railway app's declaration, but the production "
                    f'register {where}, and no move to Railway is under way (homelab platform/prod-apps/apps.yaml, '
                    'published as homelab-apps hosts.json): add its register entry first, or map env in deploy/base',
                    RAILWAY_SEE)]


FETCH_DIR = 'fetch'
FETCH_QUEUE_SIZES = ('1Gi',)  # the zone's quota: one 1Gi volume


def check_fetch_zone(local, name):
    """An app's fetch zone (homelab docs/fetch-zones.md): deploy/app.yaml's `fetch:` block, written as a
    block mapping holding exactly `services: {queue: {type: redis}}` (the platform's deploy controller copies it as
    text, and the queue's Secret queue-connection is the only one the app's store may read), and the fetcher in
    deploy/fetch/base/ with the overlays fetch/dev/ (and fetch/prod/ for production). Either both or neither."""
    at, guide = f'{DEPLOY}/app.yaml', 'fetch'
    try:
        text = (local / 'app.yaml').read_text()
        spec = yaml.safe_load(text) or {}
    except (OSError, yaml.YAMLError):
        return []  # reported where app.yaml is loaded
    zone_files = [p for p in (local / FETCH_DIR).rglob('*') if p.is_file()] if (local / FETCH_DIR).is_dir() else []
    if not isinstance(spec, dict) or 'fetch' not in spec:
        if zone_files:
            return [finding('error', f'{DEPLOY}/{FETCH_DIR}', 'a fetch zone without `fetch:` in deploy/app.yaml: add '
                            'the block (services: {queue: {type: redis}}) or remove deploy/fetch/', guide)]
        return []
    found = []
    fetch = spec['fetch']
    if not re.search(r'(?m)^fetch:[ \t]*(?:#.*)?$', text):
        found.append(finding('error', at, '`fetch:` must be a block (fetch:, then services: indented below it); the '
                             'platform copies it as text', guide))
    services = fetch.get('services') if isinstance(fetch, dict) else None
    queue = services.get('queue') if isinstance(services, dict) else None
    if not isinstance(fetch, dict) or set(fetch) != {'services'} or not isinstance(services, dict) \
            or set(services) != {'queue'} or not isinstance(queue, dict) or queue.get('type') != 'redis' \
            or set(queue) - {'type', 'size'}:
        found.append(finding('error', at, '`fetch:` holds exactly `services: {queue: {type: redis}}`: one redis queue '
                             'named queue, the zone\'s only block (its Secret queue-connection is what the app reads)',
                             guide))
    elif 'size' in queue and queue['size'] not in FETCH_QUEUE_SIZES:
        found.append(finding('error', at, f"the fetch queue's size must be {', '.join(FETCH_QUEUE_SIZES)} (the zone's "
                             'quota)', guide))
    if not any((local / FETCH_DIR / 'base').glob('*.y*ml')):
        found.append(finding('error', f'{DEPLOY}/{FETCH_DIR}/base', 'missing: the fetcher\'s Kustomize base (its '
                             'Deployment or CronJobs, the app\'s own image)', guide))
    elif not (local / FETCH_DIR / 'dev' / 'kustomization.yaml').is_file():
        found.append(finding('error', f'{DEPLOY}/{FETCH_DIR}/dev/kustomization.yaml',
                             f'missing: the fetch zone\'s dev overlay (namespace: {name or "<app>"}-fetch-dev, '
                             'resources: [../base])', guide))
    # A fetcher reads only its queue's Secret (homelab#1357): the cluster doesn't check pods' references, and in the
    # zone another name can only stop the pod starting, so say it here (CronJobs: check_jobs). And a python or node
    # fetcher keeps its start-up gate (homelab#1358), unless the app's code gates itself (it reads the API's address).
    gated_in_code = None
    for where, doc in deploy_documents(local, FETCH_DIR):
        kind = doc.get('kind')
        if kind not in POD_KINDS and kind not in ('Pod', 'CronJob'):
            continue
        spec = doc.get('spec') or {}
        pod = spec if kind == 'Pod' else cronjob_parts(doc)[2] if kind == 'CronJob' else \
            ((spec.get('template') or {}).get('spec') or {})
        label = f"{kind} {(doc.get('metadata') or {}).get('name') or ''}".strip()
        other = sorted(fetch_secret_refs(pod) - {FETCH_SECRET})
        if other and kind != 'CronJob':
            found.append(finding('error', where, f'{label}: a fetcher may read only its queue\'s Secret '
                                 f'{FETCH_SECRET} (it reads {", ".join(other)})', guide))
        runtimes = {fetch_gate_runtime((c or {}).get('command') or []) for c in pod.get('containers') or []} - {None}
        if not runtimes or any((c or {}).get('name') == 'wait-isolated' for c in pod.get('initContainers') or []):
            continue
        if gated_in_code is None:
            gated_in_code = fetch_gated_in_code(local.parent)
        if not gated_in_code:
            found.append(finding('warning', where, f'{label}: runs {"/".join(sorted(runtimes))} with no start-up gate: '
                                 'give its pod the init container wait-isolated (copy it from the fetcher.yaml '
                                 '`magehand fetch init` writes), or wait in the code until the Kubernetes API is '
                                 'unreachable', 'fetch "Start-up gate"'))
    return found


def fetch_gated_in_code(root):
    """Whether the app's code reads the Kubernetes API's address, as a start-up gate in the fetcher's own code does
    (the Designer's CAD runner)."""
    for _, path in code_files(root):
        try:
            if 'KUBERNETES_SERVICE_HOST' in path.read_text(errors='ignore'):
                return True
        except OSError:
            continue
    return False


def block_models(svc, catalog):
    """The models one llm block requests, as the key broker reads them: its `models`, or the catalog's default."""
    default = [m.get('id') for m in (catalog or {}).get('models') or [] if isinstance(m, dict) and m.get('default')]
    models = (svc or {}).get('models') or default
    return sorted({models} if isinstance(models, str) else set(models))


def requested_models(app, catalog):
    """Models the app's llm blocks request (a block without `models` gets the catalog's default)."""
    out = set()
    for svc in app['services'].values():
        if (svc or {}).get('type') == 'llm':
            out.update(block_models(svc, catalog))
    return out


def code_files(root):
    for path in sorted(root.rglob('*')):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS or part.startswith('.') for part in rel.parts[:-1]):
            continue
        name = rel.name
        if (path.is_file() and name.endswith(CODE_SUFFIXES) and not name.startswith('test_')
                and not re.search(r'(_test\.py|\.(test|spec)\.[jt]sx?|_test\.go)$', name)):
            yield rel, path


def line_of(text, index):
    return text.count('\n', 0, index) + 1


COMMENT_LINE = re.compile(r'^\s*(#|//|/?\*|--)')


# A dependency install must come from a lockfile (app CI's only copy of this rule): a floating one
# can pull a different, possibly malicious, version on every build. (match, what it must also contain, advice)
LOCKED_INSTALLS = [
    (re.compile(r'\b(?:python\d*(?:\.\d+)?\s+-m\s+)?pip3?\s+install\b'), re.compile(r'--require-hashes\b'),
     'pip install needs --require-hashes -r requirements.txt (lock it with pip-compile --generate-hashes)'),
    (re.compile(r'\buv\s+pip\s+(?:install|sync)\b'), re.compile(r'--require-hashes\b'),
     'uv pip install/sync needs --require-hashes -r requirements.txt'),
    (re.compile(r'\buv\s+sync\b'), re.compile(r'--(?:frozen|locked)\b'), 'uv sync needs --frozen or --locked (commit uv.lock)'),
    (re.compile(r'\bnpm\s+(?:install|i|add)\b'), re.compile(r'(?!)'),
     'use npm ci (with a committed package-lock.json), not npm install'),
    (re.compile(r'\byarn(?:\s+install)?\s*(?:$|&&|;|\|)'), re.compile(r'(?!)'),
     'yarn needs install --frozen-lockfile (v1) or --immutable (berry)'),
    (re.compile(r'\byarn\s+install\b'), re.compile(r'--(?:frozen-lockfile|immutable)\b'),
     'yarn install needs --frozen-lockfile (v1) or --immutable (berry)'),
    (re.compile(r'\byarn\s+add\b'), re.compile(r'(?!)'), 'yarn add changes the lockfile; add dependencies locally'),
    (re.compile(r'\bpnpm\s+(?:install|i)\b'), re.compile(r'--frozen-lockfile\b'), 'pnpm install needs --frozen-lockfile'),
    (re.compile(r'\bpnpm\s+add\b'), re.compile(r'(?!)'), 'pnpm add changes the lockfile; add dependencies locally'),
]


def dockerfile_runs(text):
    """(line number, command) of each RUN instruction, its continuation lines joined."""
    out, buf, start = [], None, 0
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if buf is None:
            if not re.match(r'^\s*RUN\s', line, re.I):
                continue
            buf, start = re.sub(r'^\s*RUN\s+', '', line, flags=re.I), n
        elif line.lstrip().startswith('#'):
            continue
        else:
            buf += ' ' + line.strip()
        if buf.endswith('\\'):
            buf = buf[:-1]
            continue
        out.append((start, buf))
        buf = None
    if buf is not None:
        out.append((start, buf))
    return out


def check_dockerfile(root):
    """The build's Dockerfile rules (homelab-apps build-app.yaml "Check the Dockerfile follows the rules"): base
    images pinned by digest, a `test` stage before the final one, dependencies only from a lockfile, and a
    non-root USER."""
    path = root / 'Dockerfile'
    if not path.is_file():
        return []  # check_code reports it missing
    text = path.read_text(errors='replace')
    see = 'rules "Your own code (container images)"'
    found = []
    froms = [(n, line.split()) for n, line in enumerate(text.splitlines(), 1) if re.match(r'^\s*FROM\s', line, re.I)]
    stages = {words[-1] for _, words in froms if len(words) >= 4 and words[-2].upper() == 'AS'}
    for n, words in froms:
        image = next((w for w in words[1:] if not w.startswith('--')), '')
        if '@sha256:' not in image and image != 'scratch' and image not in stages:
            found.append(finding('error', f'Dockerfile:{n}', f"base image '{image}' must be pinned by digest "
                                 '(image@sha256:...)', see))
    tests = [n for n, words in froms if len(words) >= 4 and words[-2].upper() == 'AS' and words[-1].lower() == 'test']
    if not tests:
        found.append(finding('error', 'Dockerfile', "add a stage named test (FROM ... AS test) that runs the app's "
                             'tests', see))
    elif froms and froms[-1][0] in tests:
        found.append(finding('error', f'Dockerfile:{froms[-1][0]}', 'the test stage must come before the final '
                             '(runtime) stage', see))
    covers = [n for n, words in froms if len(words) >= 4 and words[-2].upper() == 'AS' and words[-1].lower() == 'coverage']
    if not covers:
        found.append(finding('warning', 'Dockerfile', "add a stage `FROM scratch AS coverage` holding the test "
                             "stages' coverage reports (*.xml from coverage.py, *.lcov): the platform's quality "
                             'check reads them', QUALITY_SEE))
    elif froms[-1][0] in covers:
        found.append(finding('error', f'Dockerfile:{froms[-1][0]}', 'the coverage stage must come before the final '
                             '(runtime) stage: the build ships the last stage as the app', QUALITY_SEE))
    for n, command in dockerfile_runs(text):
        for part in re.split(r'&&|\|\||;', command):  # one locked install doesn't excuse another
            for match, required, advice in LOCKED_INSTALLS:
                if match.search(part) and not required.search(part):
                    found.append(finding('error', f'Dockerfile:{n}', f'{advice}: {part.strip()[:120]}', see))
                    break
    user = final_user(text)
    if not user or user == 'root' or user.split(':')[0] == '0':
        found.append(finding('error', 'Dockerfile', 'the final stage needs USER <non-root uid>, e.g. USER 65532 '
                             '(after its FROM, or in the stage it builds on)', see))
    return found


def final_user(text):
    """The user the final stage runs as: its last USER, else the user of the earlier stage it is built FROM;
    None when nothing sets one (an outside base image's own user isn't known here, so it counts as root)."""
    stages = []  # [name, base, user] in order
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        if words[0].upper() == 'FROM':
            base = next((w for w in words[1:] if not w.startswith('--')), '')
            stages.append([words[-1] if len(words) >= 4 and words[-2].upper() == 'AS' else None, base, None])
        elif words[0].upper() == 'USER' and len(words) > 1 and stages:
            stages[-1][2] = words[1]
    seen = set()
    stage = stages[-1] if stages else None
    while stage and not stage[2] and stage[1] not in seen:  # inherit from an earlier stage, never loop
        seen.add(stage[1])
        stage = next((s for s in stages if s[0] == stage[1]), None)
    return stage[2] if stage else None


QUALITY_SEE = 'homelab-apps docs/development/quality.md "Quality check"'


def workflow_meaning(text):
    """A workflow's parsed YAML for comparing by meaning: comments, layout, quoting, key order and the order of a
    list of plain values (event types, branches; not a filter with `!` patterns) don't count; everything else does (the name, triggers,
    permissions, jobs and what they call, and the order of steps). None if it isn't a YAML mapping. PyYAML reads
    the key `on` as True: named back."""
    def norm(value):
        if isinstance(value, dict):
            return {('on' if k is True else str(k)): norm(v) for k, v in value.items()}
        if isinstance(value, list):
            items = [norm(v) for v in value]
            plain = all(not isinstance(v, (dict, list)) for v in items)
            # GitHub reads `branches`/`paths` filters with `!` patterns in order (magehand#150's review).
            negated = any(isinstance(v, str) and v.startswith('!') for v in items)
            return sorted(items, key=lambda v: json.dumps(v, default=str)) if plain and not negated else items
        return value
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return norm(doc) if isinstance(doc, dict) else None


def check_build_workflow(root):
    """build.yaml means the same as the template's: one job calling homelab-apps' app.yaml, which runs every
    platform check, so a check the platform adds reaches the app by itself (homelab#731). Any difference in
    meaning is an error (a job left out, an edit that weakens a check); agents can't change workflows, so the
    owner copies the template's. Compared by meaning (workflow_meaning), not bytes, so a change to the template's
    comments or layout reaches no app repo (homelab#743). A missing file runs no check at all: an error too.
    Which jobs run for which event is app.yaml's decision (its `if:`), never the caller's. Skipped without a
    readable template (offline, or CI without access to it) and outside an app's own repo, as for AGENTS.md."""
    path = pathlib.Path(root) / BUILD_WORKFLOW
    if not is_app_checkout(root):
        return []
    try:
        template = github_file(TEMPLATE_REPO, BUILD_WORKFLOW, required=False)
    except SystemExit:  # no GitHub token: nothing to compare with
        return []
    if not template:
        return []
    if not path.is_file():
        return [finding('error', BUILD_WORKFLOW, f"is missing, so no platform check runs: ask the owner to restore "
                        f"{TEMPLATE_REPO}'s file (agents can't change workflows)", 'rules "Apps with their own repo"')]
    expected = workflow_meaning(template)
    if expected is not None and workflow_meaning(path.read_text(errors='replace')) == expected:
        return []
    return [finding('error', BUILD_WORKFLOW, f"differs from {TEMPLATE_REPO}'s: ask the owner to copy the "
                    "template's file over it (agents can't change workflows)", 'rules "Apps with their own repo"')]


# A Prometheus metric definition (Python prometheus_client, JS prom-client, Go client_golang) and the label names
# that would put a person or a document into a series label (homelab-apps docs/platform/metrics.md "Labels").
METRIC_DEFINITION = re.compile(r'\b(?:New)?(?:Counter|Gauge|Histogram|Summary)(?:Vec)?\s*\(|\blabel_?[nN]ames\b')
# Where a definition lists its label names: Python `labelnames=[...]`/`(...)`, JS `labelNames: [...]`, Go
# `[]string{...}`; and Python's positional form `Counter('name', 'help', ['a', 'b'])`.
LABEL_LISTS = re.compile(r'\blabel_?[nN]ames\s*[=:]\s*[\[(]([^\])]*)[\])]|\[\]string\s*\{([^}]*)\}')
PY_POSITIONAL_LABELS = re.compile(r'(?:Counter|Gauge|Histogram|Summary)\s*\(\s*(?:"[^"]*"|\'[^\']*\')\s*,\s*'
                                  r'(?:"[^"]*"|\'[^\']*\')\s*,\s*[\[(]([^\])]*)[\])]')
PROMETHEUS_CLIENT = re.compile(r'prometheus|prom-client', re.I)  # files that use a Prometheus client
IDENTITY_LABELS = {'user', 'user_id', 'userid', 'username', 'email', 'visitor', 'visitor_id', 'customer',
                   'customer_id', 'account', 'account_id', 'url', 'query', 'session', 'session_id', 'ip',
                   'client_ip', 'token', 'document'}


def call_arguments(text, start, limit=2000):
    """The text of the call whose `(` is the first one at or after `start`, through its matching `)`, with its
    comments (`//`, `/* */`, `#`) removed: brackets and braces are counted, quoted strings and comments skipped.
    None when the call doesn't close within `limit` characters: an unfinished span is never read as a call."""
    open_at = text.find('(', start, start + 200)
    if open_at == -1:
        return None
    depth, quote, i, stop, kept = 0, None, open_at, min(len(text), open_at + limit), []
    while i < stop:
        ch = text[i]
        if quote:
            kept.append(ch)
            if ch == '\\' and i + 1 < stop:
                kept.append(text[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif text.startswith('//', i) or ch == '#':
            newline = text.find('\n', i)
            i = stop if newline == -1 else newline
            continue
        elif text.startswith('/*', i):
            close = text.find('*/', i + 2)
            i = stop if close == -1 else close + 2
            continue
        else:
            kept.append(ch)
            if ch in '"\'`':
                quote = ch
            elif ch in '([{':
                depth += 1
            elif ch in ')]}':
                depth -= 1
                if depth == 0:
                    return ''.join(kept), i + 1 - open_at
        i += 1
    return None


def metric_label_findings(rel, text):
    """Warnings for metric label names that identify a person or carry content (a scrape can't tell an ID from
    a category, so this reads the code). Only a metric constructor's own label list is read, never its name or
    help text nor the code after it: Python's third positional argument or `labelnames=`, JS's `labelNames:`,
    Go's `[]string{...}` argument."""
    found, read_to = [], 0
    if not PROMETHEUS_CLIENT.search(text):
        return found  # a Counter() or Summary() of another library is not a metric
    for match in METRIC_DEFINITION.finditer(text):
        if match.start() < read_to:
            continue  # inside a constructor already read (`Histogram(... labelnames=...)`)
        if match.group(0).rstrip().endswith('('):
            call = call_arguments(text, match.start())
            if call is None:
                continue  # no matching `)` close by: nothing certain to read
            args, length = call
            span = match.group(0).rstrip('(').rstrip() + args
            read_to = text.find('(', match.start()) + length
        else:  # a bare labelnames/labelNames (outside a recognised constructor): only the list after it
            span = text[match.start():match.start() + 300]
        lists = [m.group(1) or m.group(2) or '' for m in LABEL_LISTS.finditer(span)]
        positional = PY_POSITIONAL_LABELS.match(span)
        if positional:
            lists.append(positional.group(1))
        for name in dict.fromkeys(n for chunk in lists for n in re.findall(r'["\']([A-Za-z_][A-Za-z0-9_]*)["\']', chunk)):
            if name.lower() in IDENTITY_LABELS:
                found.append(finding('warning', f'{rel}:{line_of(text, match.start())}', f'metric label {name!r}: '
                                     'a label is a bounded category (a lab, a model, an outcome), never a person, a '
                                     'URL, a query or a token. Each value makes a new series, and series are kept '
                                     'for days; keep per-person detail in the database', 'metrics "Labels"'))
    return found


def check_code(root, app, catalog=None, host=None):
    """Rules for the app's code (the repo checkout); `app` is None before it has a deployment. `host` is where the
    app runs ('railway' or 'lab'); by default the loaded app says (a Railway app's has host: railway)."""
    found = []
    models = {m.get('id') for m in (catalog or {}).get('models') or [] if isinstance(m, dict) and m.get('id')}
    model_re = re.compile(r'["\'](' + '|'.join(re.escape(m) for m in sorted(models, key=len, reverse=True)) + r')["\']') \
        if models else None
    requested = requested_models(app, catalog) if app else set()
    railway = host == 'railway' if host else bool(app) and app.get('host') == 'railway'
    pod_env = ({item.get('name') for item in (app['container'].get('env') or [])} | (RAILWAY_ENV if railway else set())
               if app else set())
    for name in ('Dockerfile', 'ui-check.yaml'):
        if not (root / name).is_file():
            found.append(finding('error', name, 'missing: the build needs it at the repo root',
                                 'rules "Apps with their own repo"'))
    found += check_dockerfile(root) + check_build_workflow(root) + check_dotenv(root, app)
    reported = set()
    reads_port, health = False, False
    for rel, path in code_files(root):
        try:
            text = path.read_text(errors='replace')
        except OSError:
            continue
        health = health or RAILWAY_HEALTH.strip('/') in text
        defaults = []  # spans of env reads, whose fallback values may name a lab URL
        for match in ENV_READ.finditer(text):
            end = text.find(')', match.end())
            defaults.append((match.start(), end if end != -1 else match.end()))
            var = next(g for g in match.groups() if g)
            where = f'{rel}:{line_of(text, match.start())}'
            reads_port = reads_port or var == 'PORT'
            if PROVIDER_KEY.match(var):
                found.append(finding('error', where, f'reads {var}: apps never hold provider keys; AI and web search '
                                     'go through the llm block (base_url + api_key, search_url)', 'blocks'))
            elif railway and app and var not in pod_env and var not in RUNTIME_ENV \
                    and not var.startswith('RAILWAY_') and var not in reported:
                reported.add(var)
                found.append(finding('warning', where, f'reads {var}, which {DEPLOY}/app.yaml env: doesn\'t declare, '
                                     'so Railway never sets it and the code\'s default applies. Declare it there '
                                     '(from: a block\'s key, secret: true or setting: true), or drop it', RAILWAY_SEE))
            elif app and not railway and var not in pod_env and var not in RUNTIME_ENV | KUBE_ENV \
                    and var not in reported:
                reported.add(var)
                found.append(finding('warning', where, f'reads {var}, which the pod doesn\'t set, so the code\'s '
                                     f'default applies in the cluster. Set it in {app.get("deployment_file") or "homelab-apps apps/" + app["name"] + "/base/deployment.yaml"} '
                                     'env (or drop it); local-only values go in .magehand.env',
                                     'README "What the platform provides"'))
        if railway:
            found += railway_code_findings(rel, text, defaults)
        for match in model_re.finditer(text) if model_re and app else ():
            model = match.group(1)
            line_start = text.rfind('\n', 0, match.start()) + 1
            before = text[line_start:match.start()]
            if model in requested or COMMENT_LINE.match(before):
                continue
            fallback = any(start <= match.start() <= end for start, end in defaults)
            # A warning: text can't prove the code calls the model (a docstring, a display list, a trailing
            # comment look the same), and errors are only for what certainly breaks.
            found.append(finding('warning', f'{rel}:{line_of(text, match.start())}',
                                 f'model {model} is not requested by an llm block in {app.get("where") or "app.yaml"}'
                                 f'/app.yaml (requested: {", ".join(sorted(requested)) or "none"}): LiteLLM refuses '
                                 'it (403) if the code calls it. Add it to the block\'s models'
                                 + (', or drop this fallback' if fallback else ''), 'blocks "Models"'))
        found += metric_label_findings(rel, text)
        for host in PROVIDER_HOSTS:
            for match in re.finditer(re.escape(host), text):
                found.append(finding('error', f'{rel}:{line_of(text, match.start())}', f'calls {host} directly: '
                                     'AI and web search go through the llm block (LiteLLM: base_url, search_url)',
                                     'blocks'))
        for match in LAB_URL.finditer(text) if not railway else ():  # Railway: railway_code_findings
            if any(start <= match.start() <= end for start, end in defaults):
                continue
            found.append(finding('warning', f'{rel}:{line_of(text, match.start())}', f'hardcoded {match.group(0)}: '
                                 'read URLs from the env the pod gets (a block\'s base_url/search_url); they differ '
                                 'locally and in production', 'blocks'))
        for match in OWN_AUTH.finditer(text) if not railway else ():  # Railway: the app signs its users in
            lib = next(g for g in match.groups() if g)
            found.append(finding('warning', f'{rel}:{line_of(text, match.start())}', f'{lib}: authentik signs users '
                                 'in before a request reaches the app; read the X-authentik-* headers instead of '
                                 'building login, sessions or password storage',
                                 'rules "Knowing who the user is"'))
        for match in LOCAL_DB.finditer(text):
            found.append(finding('warning', f'{rel}:{line_of(text, match.start())}',
                                 'a database file: Railway replaces the filesystem on every deploy; keep data in a '
                                 'postgres block' if railway else 'a database file: the pod\'s '
                                 'root filesystem is read-only and replaced on every deploy; keep data in a postgres '
                                 'block, or on a mounted volume (PVC) if it must be a file',
                                 RAILWAY_SEE if railway else 'rules "Storage and resources"'))
        for match in IN_PROCESS_SCHEDULER.finditer(text):
            lib = next(g for g in match.groups() if g)
            found.append(finding('warning', f'{rel}:{line_of(text, match.start())}', f'{lib}: a scheduler in the '
                                 "app's process keeps a sleeping dev awake (it costs while idle) and runs once per "
                                 'replica; run scheduled work as a Railway cron service' if railway else
                                 f'{lib}: a scheduler in the '
                                 "app's process runs once per replica and stops when the pod restarts; run scheduled "
                                 'work as a CronJob (`magehand job add`)', RAILWAY_SEE if railway else JOB_SEE))
    if not railway:  # there the app signs its users in itself
        found += check_signin_expiry(root)
    if app and not railway:
        found += check_mcp_server(root, app)
    if railway and not reads_port and not re.search(r'\$\{?PORT\b', dockerfile_text(root)):
        found.append(finding('warning', 'Dockerfile', 'nothing reads PORT: Railway tells the server which port to '
                             'listen on in $PORT (read it, with a default for local runs)', RAILWAY_SEE))
    if railway and not health:  # a warning: text can't prove the server serves it, nor that it doesn't
        found.append(finding('warning', 'code', f'no {RAILWAY_HEALTH} in the code: Railway\'s health check '
                             f'asks for it before a deploy takes traffic (and the post-deploy probe reads it); serve '
                             f'200 there', RAILWAY_SEE))
    return found


# Browser source is told by its folder: `static/` is left out (often a public page's own data files, which no sign-in
# guards), and so is server code beside it (Node's own fetch never meets forward auth).
BROWSER_DIRS = {'frontend', 'web', 'client'}
BROWSER_SUFFIXES = ('.js', '.mjs', '.ts', '.tsx', '.jsx')
SERVER_CODE = re.compile(r'''["'](?:node:[\w/]+|express|fastify|koa|hono|server-only|next/server)["']|["']use server["']''')
BROWSER_FETCH = re.compile(r'(?:(?<![\w.$])|\b(?:window|globalThis|self)\.)fetch\(')


def check_signin_expiry(root):
    """One warning when the app's browser code calls fetch() and never mentions `opaqueredirect`: when a session ends,
    forward auth answers with a 302 to sign-in, which reads as a network error (job-hunt#282). By app, not by call:
    the `redirect` option is often in a variable."""
    first = None
    for rel, path in code_files(root):
        if not (BROWSER_DIRS & set(rel.parts[:-1]) and rel.name.endswith(BROWSER_SUFFIXES)) or \
                'server' in rel.parts[:-1] or rel.name.startswith('server.'):
            continue
        try:
            text = path.read_text(errors='replace')
        except OSError:
            continue
        if SERVER_CODE.search(text):
            continue
        if 'opaqueredirect' in text:
            return []
        for match in BROWSER_FETCH.finditer(text) if first is None else ():
            if not COMMENT_LINE.match(text[text.rfind('\n', 0, match.start()) + 1:match.start()]):
                first = f'{rel}:{line_of(text, match.start())}'
                break
    return [finding('warning', first, 'the browser code calls fetch() and never handles an ended sign-in (dev always has '
                    'one): forward auth then answers with a redirect, which looks like a network error. Send requests with redirect: '
                    '"manual" and treat response.type === "opaqueredirect" as an expired session (the guide\'s '
                    '"Sign-in expiry")', USER_SEE)] if first else []


# The verifier an app's MCP server is built from (homelab-apps docs/platform/mcp.md, "The verifier"): the guide's copy,
# which the platform tests against the SDK, kept unchanged in the app as lab_mcp_auth.py.
MCP_VERIFIER = 'lab_mcp_auth.py'
MCP_VERIFIER_SEE = 'mcp "The verifier"'
MCP_GUIDE_COPY = re.compile(r'```python\n# lab_mcp_auth\.py\n(.*?)```', re.DOTALL)
# The guide's verifier before this one, still a right check for an app no agent acts in for a person: the sha256 of its
# code as ast.unparse writes it, in Python 3.9 and 3.10, then from 3.11 on (tuples without their parentheses). Without
# it, a new version would fail every such app's next build.
MCP_VERIFIER_BEFORE = ('7fd37741ea6d23897fb5ab1562746023db9f686ffdd8daefbaf96a553be7efd9',
                       '561fccc7584175616c6d31ec8b87fc5e58812fa70ae9b05c208d4b4c91411e7d')
MCP_SERVERS = ('MCPServer', 'FastMCP')


def mcp_guide_verifier():
    """The guide's lab_mcp_auth.py (homelab-apps docs/platform/mcp.md, read as catalog.yaml is), or None."""
    match = MCP_GUIDE_COPY.search(github_file(APPS_REPO, 'docs/platform/mcp.md', required=False) or '')
    return match.group(1) if match else None


def called(node):
    """The name a call calls (`f(...)`, `m.f(...)`), or None."""
    func = node.func if isinstance(node, ast.Call) else None
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def mcp_server_classes(trees):
    """MCP_SERVERS and the app's own classes that subclass one of them, directly or through another such class
    (`class DesignerServer(MCPServer)`): building one of those builds an MCPServer."""
    bases = {}
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                bases.setdefault(node.name, set()).update(
                    b.id if isinstance(b, ast.Name) else b.attr for b in node.bases
                    if isinstance(b, (ast.Name, ast.Attribute)))
    servers, grew = set(MCP_SERVERS), True
    while grew:
        more = {name for name, of in bases.items() if of & servers} - servers
        servers |= more
        grew = bool(more)
    return servers


def check_mcp_server(root, app):
    """An app with an mcp block serves /mcp without forward auth in front: its server is the only check. So it
    must carry the guide's verifier unchanged and build its MCPServer from lab_mcp_auth() with that verifier; and
    the test signer (LocalSigner, or lab_mcp_auth's keys=) never runs outside tests."""
    blocks = sorted(n for n, svc in app['services'].items() if isinstance(svc, dict) and svc.get('type') == 'mcp')
    if not blocks:
        return []
    found, verifier, built, parsed = [], None, False, []
    for rel, path in code_files(root):
        if rel.suffix != '.py' or rel.name == 'conftest.py':
            continue
        try:
            parsed.append((rel, ast.parse(path.read_text(errors='replace'))))
        except (OSError, SyntaxError, ValueError):
            continue
    server_classes = mcp_server_classes(tree for _, tree in parsed)
    for rel, tree in parsed:
        defined = {n.name for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef))}
        if {'LabTokenVerifier', 'lab_mcp_auth', 'LocalSigner'} <= defined:
            verifier = verifier or (rel, tree)
            continue
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
        servers = [n for n in calls if called(n) in server_classes]
        if any(called(n) == 'lab_mcp_auth' for n in calls) and any(
                k.arg == 'token_verifier' for n in servers for k in n.keywords):
            built = True
        for node in calls:
            if called(node) == 'LocalSigner' or (called(node) == 'lab_mcp_auth' and (len(node.args) > 1 or any(
                    k.arg == 'keys' or k.arg is None for k in node.keywords))):
                found.append(finding('error', f'{rel}:{node.lineno}', 'the test signer outside tests: a server '
                                     'checking tokens with LocalSigner (or lab_mcp_auth\'s keys=) accepts tokens '
                                     'anyone can sign. Only tests pass keys; the server calls lab_mcp_auth()',
                                     MCP_VERIFIER_SEE))
    at = f'{DEPLOY}/app.yaml'
    if verifier is None:
        return found + [finding('error', at, f'block {blocks[0]} (mcp): no {MCP_VERIFIER} in the code. /mcp has no '
                                'forward auth in front, so the server checks every token: copy the guide\'s verifier '
                                'unchanged and build the MCPServer from lab_mcp_auth()', MCP_VERIFIER_SEE)]
    guide = mcp_guide_verifier()
    if guide is None and CHECK_STRICT:
        found.append(finding('error', at, "couldn't read the guide's verifier (homelab-apps docs/platform/mcp.md, its "
                             f'`# {MCP_VERIFIER}` block) to compare the copy with (--strict: every rule must run)',
                             MCP_VERIFIER_SEE))
    # The one before never reads `agents`: an app that maps the key would refuse every agent with a 401.
    agents = any(len(e) == 4 and e[1] in blocks and e[3] == 'agents' for e in env_plan(app))
    try:
        same = (guide is None or ast.dump(ast.parse(guide)) == ast.dump(verifier[1]) or not agents and
                hashlib.sha256(ast.unparse(verifier[1]).encode()).hexdigest() in MCP_VERIFIER_BEFORE)
    except SyntaxError:
        same = True  # the guide's own copy is broken: the platform's tests catch that, not this app's check
    if not same:
        found.append(finding('error', str(verifier[0]), 'differs from the guide\'s verifier (the copy the platform '
                             'tests against the SDK): copy it again, unchanged (formatting and comments may differ)',
                             MCP_VERIFIER_SEE))
    if not built:
        found.append(finding('error', at, f'block {blocks[0]} (mcp): no MCPServer built from lab_mcp_auth(): pass its '
                             'AuthSettings and verifier, MCPServer(..., auth=auth, token_verifier=verifier), so the '
                             'SDK refuses every call without a valid token', MCP_VERIFIER_SEE))
    return found


def dockerfile_text(root):
    """The checkout's Dockerfile, or '' without one."""
    try:
        return (pathlib.Path(root) / 'Dockerfile').read_text(errors='replace')
    except OSError:
        return ''


def check_dotenv(root, app):
    """.magehand.env is committed and holds only non-secret, container-only values (paths)."""
    path = root / '.magehand.env'
    if not path.is_file():
        return []
    from_secrets = {e[0] for e in env_plan(app) if e[1] != 'value'} if app else set()
    found = []
    for number, line in enumerate(path.read_text(errors='replace').splitlines(), 1):
        line = line.strip()  # noqa: PLW2901
        if not line or line.startswith('#') or '=' not in line:
            continue
        var, value = (part.strip() for part in line.split('=', 1))
        value = value.strip('"\'')
        where = f'.magehand.env:{number}'
        if var in from_secrets:
            found.append(finding('error', where, f'sets {var}, which the pod gets from a Secret: magehand run fills '
                                 'it from OpenBao or a local block. This file is committed and holds no secrets',
                                 'local-dev'))
        elif SECRET_VALUE_RE.match(value):
            found.append(finding('error', where, f'{var} looks like a key or token: this file is committed and holds '
                                 'no secrets; an app\'s keys come from its own blocks (never another app\'s)',
                                 'local-dev'))
        elif value and SECRET_NAME_RE.search(var):
            found.append(finding('warning', where, f'{var} looks like a secret: this file is committed and holds only '
                                 'container-only values such as paths; secrets come from blocks', 'local-dev'))
    return found


def provided_secrets(name, root=None, pin=None):
    """Secrets the app's own manifests make (ExternalSecrets from OpenBao, plain Secrets): in base/ and dev/ of
    the checkout's deploy/ when `root` has one, else of the app repo at the commit homelab-apps pins (`pin`),
    else (an app whose manifests are in homelab-apps) of homelab-apps apps/<app>/."""
    local = deploy_dir(root) if root else None
    texts = []
    if local:
        for part in ('base', 'dev'):
            if (local / part).is_dir():
                texts += [f.read_text() for f in sorted((local / part).glob('*.y*ml'))]
    elif pin:
        repo, ref = f"{OWNER}/{pin.get('repo') or name}", str(pin['ref'])
        for part in ('base', 'dev'):
            for file in github_dir(repo, f'deploy/{part}', ref):
                if file.endswith(('.yaml', '.yml')):
                    texts.append(github_file(repo, f'deploy/{part}/{file}', ref=ref) or '')
    else:
        for part in ('base', 'dev'):
            for file in github_dir(APPS_REPO, f'apps/{name}/{part}'):
                if file.endswith(('.yaml', '.yml')):
                    texts.append(github_file(APPS_REPO, f'apps/{name}/{part}/{file}') or '')
    names = set()
    for text in texts:
        try:
            docs = list(yaml.safe_load_all(text))
        except yaml.YAMLError:
            continue
        for doc in docs:
            if isinstance(doc, dict) and doc.get('kind') == 'ExternalSecret':
                names.add(((doc.get('spec') or {}).get('target') or {}).get('name')
                          or (doc.get('metadata') or {}).get('name'))
            elif isinstance(doc, dict) and doc.get('kind') == 'Secret':
                names.add((doc.get('metadata') or {}).get('name'))
    return names - {None}


def try_load_app(name, root=None, entry=None):
    """load_app (with the Secrets its manifests make): from `root`'s deploy/ when it has one, else homelab-apps';
    None when neither has a deployment for it yet. A Railway app's comes from its deploy/app.yaml (load_app)."""
    local = deploy_dir(root) if root else None
    entry = None if has_base(local) else entry or host_entry(name)
    if entry and railway_layout(entry, local):
        return dict(load_app(name, root, entry), provided=set())
    if local and not any((local / 'base').glob('*.y*ml')):
        # deploy/app.yaml alone (`new --app-name` seeds it): no deployment to check yet. A base that has
        # manifests but no (valid) Deployment is a mistake, and load_app says so.
        return None
    if not local and github_file(APPS_REPO, f'apps/{name}/app.yaml', required=False) is None:
        return None
    app = load_app(name, root, entry)
    app['provided'] = provided_secrets(name, root, pin=app.get('pin'))
    return app


# --- the project file: what kind of project a checkout is (homelab#1422) ----------------------------------------
# magehand.yaml at the checkout's top, committed (each kind's template has it): `kind: app` or `kind: designer`.
# Read only at the top of the checkout, never above it. Until a repo has one, the kind is inferred from the files
# each kind already has (an app's deploy/app.yaml or ui-check.yaml, a Designer project's designer.yaml), and
# `check` warns. A declared kind wins over the files; an unreadable file or an unknown kind leaves the old
# inference in place (an app's checks never stop running because of a typo) and is an error in `check`.
# (PROJECT_FILE, PROJECT_KINDS and the rest are defined above SCAFFOLD_FILES, which writes magehand.yaml.)

def has_app_files(root):
    """Whether the checkout at `root` has an app's own files: the template's ui-check.yaml or a deploy/app.yaml."""
    root = pathlib.Path(root)
    return (root / 'ui-check.yaml').is_file() or (root / DEPLOY / 'app.yaml').is_file()


def project_kind(root):
    """(kind, how) for the checkout whose top is `root`. how: 'declared' (magehand.yaml says so), 'inferred' (no
    magehand.yaml: from the kind's own files, an app's first), or a problem (kind None: magehand.yaml unreadable
    or naming no kind this magehand knows). (None, None): no kind at all (unmanaged)."""
    root = pathlib.Path(root)
    path = root / PROJECT_FILE
    if path.is_file():
        try:
            text = path.read_text()
        except (OSError, ValueError) as error:
            return None, f'not readable ({error})'
        kind = project_text_kind(text)
        if kind in PROJECT_KINDS:
            return kind, 'declared'
        return None, kind
    # No file yet: an app's files win (as before the file existed), then designer.yaml.
    if has_app_files(root):
        return 'app', 'inferred'
    return ('designer', 'inferred') if (root / DESIGNER_FILE).is_file() else (None, None)


def project_text_kind(text):
    """The kind magehand.yaml's text declares, or, when it declares none this magehand knows, why not."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        return f'not readable YAML ({str(error).splitlines()[0]})'
    kind = data.get('kind') if isinstance(data, dict) else None
    if kind in PROJECT_KINDS:
        return kind
    if kind is None:
        return f"no `kind:` ({' or '.join(PROJECT_KINDS)})"
    return (f"`kind: {kind}` is not a kind this magehand knows ({', '.join(PROJECT_KINDS)}): fix it, or "
            '`magehand upgrade` if a newer magehand added it')


def is_app_checkout(root):
    """True for an app's own repo (not a homelab-apps checkout): magehand.yaml says `kind: app`, or without a
    readable one, it has the template's ui-check.yaml or a deploy/app.yaml."""
    kind, how = project_kind(root)
    return kind == 'app' if how == 'declared' else has_app_files(root)


def not_an_app(root):
    """Why the checkout at `root` isn't an app's, for a command that needs one: a Designer project says so."""
    kind, how = project_kind(root)
    if kind == 'designer':
        said = f'{PROJECT_FILE} says `kind: designer`' if how == 'declared' else f'it has {DESIGNER_FILE}'
        return f'{pathlib.Path(root).resolve()} is a Designer project ({said}), not an app'
    if kind == 'basic':
        return f'{pathlib.Path(root).resolve()} is a basic project ({PROJECT_FILE} says `kind: basic`), not an app'
    return (f"{pathlib.Path(root).resolve()} is not an app's checkout (no {DEPLOY}/app.yaml or ui-check.yaml; "
            '`magehand init --kind app` makes an existing repo one)')


def check_project_file(root):
    """check's findings on the files that say what a checkout is for its coding agents: magehand.yaml (an error
    when it can't be read or names no kind this magehand knows; a warning when missing) and an app's committed
    .claude/settings.json (a warning when it doesn't turn homelab-dev on, or declares the marketplace unlike
    magehand: nothing machine-wide gives Claude Code the skills since homelab#1422 step 5). (check refuses a
    Designer project.)"""
    kind, how = project_kind(root)
    if kind is None and how:
        return [finding('error', PROJECT_FILE, how, PROJECT_SEE)]
    found = []
    if how == 'inferred':
        found.append(finding('warning', PROJECT_FILE, 'missing: `magehand init --kind app` adds it in a PR (with the '
                             'rest of an app\'s agent setup), so magehand and the coding agents know what this repo is',
                             PROJECT_SEE))
    if kind == 'app':
        _, problems = project_settings_problems(root, PROFILES['app'])
        found += [finding('warning', '.claude/settings.json', problem.split(': ', 1)[1], PROJECT_SEE)
                  for problem in problems]
    return found


def note_project_file(root=None):
    """For status and verify (check reports it as a finding): one line on stderr when the checkout's
    magehand.yaml can't be read or names no kind this magehand knows; never fails the command."""
    top = checkout_top(root)
    kind, how = project_kind(top) if top else (None, None)
    if kind is None and how:
        print(f'magehand: {PROJECT_FILE}: {how} (`magehand guide search "kind of project"`)', file=sys.stderr)


def check_agents_drift(root):
    """A warning when the repo's AGENTS.md platform part (above "## This app") is behind the template's: the
    platform moved on and `magehand update-agents` brings it in. A platform part with the marker is current,
    whatever its words: the rules themselves are .magehand/workflow.md (homelab#743), so only its CLAUDE.md
    import is checked then. Skipped without a readable template (offline, or CI without access to it) and
    outside an app's own repo."""
    path = pathlib.Path(root) / 'AGENTS.md'
    if not is_app_checkout(root) or not path.is_file():
        return []
    if AGENTS_MARKER in split_agents(path.read_text(errors='replace'))[0]:
        if claude_imports_workflow(root):
            return []
        return [finding('warning', 'CLAUDE.md', f"doesn't import {WORKFLOW_FILE} (`{WORKFLOW_IMPORT}`), so Claude "
                        'Code sessions here load none of the platform\'s working rules: run `magehand update-agents` '
                        'and commit the diff', 'recipes "Keep this repo\'s rules current"')]
    try:
        template = github_file(TEMPLATE_REPO, 'AGENTS.md', required=False)
    except SystemExit:  # no GitHub token: nothing to compare with
        return []
    platform, app = split_agents(template or '')
    if not template or app is None:
        return []
    why = agents_behind(path.read_text(), platform)
    if not why:
        return []
    return [finding('warning', 'AGENTS.md', f'{why}: run `magehand update-agents` and commit the diff',
                    'recipes "Keep this repo\'s rules current"')]


def agents_behind(text, platform):
    """Why an AGENTS.md (None: there is none) isn't up to date with the template's platform rules, or None. A
    platform part with the marker is up to date whatever its words (the rules are .magehand/workflow.md)."""
    if text is None:
        return 'no AGENTS.md'
    current, own = split_agents(text)
    if own is None:
        return f'has no "{APP_HEADING}" heading'
    if AGENTS_MARKER in current or current == platform:
        return None
    return f'the platform rules above "{APP_HEADING}" are out of date'


# Every repo the owner owns, with its template and its AGENTS.md on the default branch, and the template's own
# AGENTS.md, a page at a time: one query per 100 repos.
APP_REPOS_QUERY = """query($owner: String!, $template: String!, $cursor: String) {
  template: repository(owner: $owner, name: $template) { agents: object(expression: "HEAD:AGENTS.md") { ... on Blob { text } } }
  repositoryOwner(login: $owner) { repositories(first: 100, after: $cursor, isFork: false, ownerAffiliations: [OWNER],
    orderBy: {field: NAME, direction: ASC}) { pageInfo { hasNextPage endCursor } nodes { name isArchived
    templateRepository { nameWithOwner } agents: object(expression: "HEAD:AGENTS.md") { ... on Blob { text } } } } } }"""


def stale_agents(max_pages=10):
    """(['repo (why)', ...] of the owner's app repos (made from the template, not archived) whose AGENTS.md isn't
    up to date with the template's platform rules, None), or (None, why) when they couldn't all be read."""
    platform, nodes, cursor = None, [], None
    for _ in range(max_pages):
        args = ['api', 'graphql', '-f', f'query={APP_REPOS_QUERY}', '-f', f'owner={OWNER}',
                '-f', f'template={TEMPLATE_REPO.split("/", 1)[1]}'] + (['-f', f'cursor={cursor}'] if cursor else [])
        found, err = gh_query(*args)
        if err:
            return None, (err.strip().splitlines() or ['gh failed'])[0]
        data = (found or {}).get('data') or {}
        if platform is None:
            text = ((data.get('template') or {}).get('agents') or {}).get('text')
            platform, app = split_agents(text or '')
            if not text or app is None:
                return None, f'cannot read {TEMPLATE_REPO} AGENTS.md (or it has no "{APP_HEADING}" heading)'
        repos = (data.get('repositoryOwner') or {}).get('repositories')
        if repos is None:
            return None, f'cannot list the repos of {OWNER}'
        nodes += repos.get('nodes') or []
        cursor = (repos.get('pageInfo') or {}).get('endCursor')
        if not (repos.get('pageInfo') or {}).get('hasNextPage'):
            break
    else:
        return None, f'more than {100 * max_pages} repos'
    apps = [r for r in nodes if ((r.get('templateRepository') or {}).get('nameWithOwner') or '').lower()
            == TEMPLATE_REPO.lower() and not r.get('isArchived')]
    if not apps:
        return None, f'no repo made from {TEMPLATE_REPO}'
    stale = []
    for repo in apps:
        why = agents_behind((repo.get('agents') or {}).get('text'), platform)
        if why:
            stale.append(repo['name'] if why.startswith('the platform rules') else f'{repo["name"]} ({why})')
    return stale, None


# A PR line cap written in an app's own files (homelab#754: the platform sizes a PR by what it delivers, never by a
# line count). Agents follow what the repo says, so a stale copy brings the cap back (elvis#40, 2026-11-29). A cap
# word and a line count, with "PR" on that line or the one before: a file's own length ("SKILL.md under 500
# lines") is not a PR's.
PR_LINE_CAP = re.compile(r'\b(?:under|below|less than|at most|no more than|max(?:imum)?|limit(?:ed)? to|cap(?:ped)? at)'
                         r'\s+(?:about\s+|roughly\s+|around\s+)?~?\s*\d{3,4}\s*(?:changed\s+|added\s+|new\s+)?lines\b'
                         r'|~\s*\d{3,4}[- ](?:changed[- ])?lines?\b', re.IGNORECASE)
PR_WORD = re.compile(r'\bPRs?\b|pull requests?', re.IGNORECASE)


def check_pr_line_caps(root):
    """Warnings for the app's own Markdown (git-tracked, .claude/ skills and agents included) that caps a PR's
    changed lines. Outside an app's own checkout, or without git, nothing."""
    if not is_app_checkout(root):
        return []
    try:
        out = subprocess.run(['git', '-C', str(root), 'ls-files', '-z', '--', '*.md'], capture_output=True,
                             text=True, timeout=10, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for rel in sorted(n for n in out.split('\0') if n and not n.startswith(('.magehand/', 'node_modules/'))):
        try:
            lines = (pathlib.Path(root) / rel).read_text(errors='replace').splitlines()
        except OSError:
            continue
        for n, line in enumerate(lines):
            cap = PR_LINE_CAP.search(line)
            if cap and (PR_WORD.search(line) or (n and PR_WORD.search(lines[n - 1]))):
                found.append(finding('warning', f'{rel}:{n + 1}', f'sets a PR line cap ("{cap.group(0).strip()}"): the '
                                     'platform sizes a PR by what it delivers, never by a line count, and agents '
                                     'follow what this file says; point it at the platform\'s rule instead',
                                     'development-model "Spec"'))
    return found


DESIGN_SIDECAR = '.impeccable/design.json'


def check_design_sidecar(root):
    """A warning when DESIGN.md changed after Impeccable's companion file, .impeccable/design.json, was written
    (homelab#844): its ramps, shadows, motion tokens and component snippets may then contradict DESIGN.md, and
    nothing else notices, since a DESIGN.md edit is an ordinary PR. Impeccable's own doctor compares the files'
    modification times, which a clone or CI resets, so this compares Git's history: DESIGN.md's last commit not
    in design.json's history, or DESIGN.md changed in the working tree and design.json not. Skipped outside an
    app's own repo, without either file or without git; a shallow clone that has only HEAD sees nothing."""
    root = pathlib.Path(root)
    if not is_app_checkout(root) or not (root / 'DESIGN.md').is_file() or not (root / DESIGN_SIDECAR).is_file():
        return []
    paths = ['DESIGN.md', DESIGN_SIDECAR]
    edited = git_out(['diff', '--name-only', 'HEAD', '--', *paths], root)
    new = git_out(['ls-files', '--others', '--exclude-standard', '--', *paths], root)
    if edited is None or new is None:
        return []
    local = set((edited + '\n' + new).split())
    if DESIGN_SIDECAR in local:
        return []  # being written now: it is as new as this checkout's DESIGN.md
    fix = ('run `/impeccable document`, asking it to refresh only the sidecar from DESIGN.md (it then keeps DESIGN.md '
           'as it is), and commit it with the DESIGN.md change')
    see = 'design "The app\'s design files"'
    if 'DESIGN.md' in local:
        return [finding('warning', DESIGN_SIDECAR, 'DESIGN.md has changes here that this file doesn\'t, so its '
                        f'tokens and component snippets may contradict DESIGN.md: {fix}', see)]
    md, sidecar = (git_out(['log', '-1', '--format=%H', '--', p], root) for p in paths)
    if not md or not sidecar or md == sidecar:
        return []
    if git_out(['merge-base', '--is-ancestor', md, sidecar], root) is not None:
        return []
    return [finding('warning', DESIGN_SIDECAR, f'DESIGN.md changed ({md[:7]}) after this file was last written '
                    f'({sidecar[:7]}), so its tokens and component snippets may contradict DESIGN.md: {fix}', see)]


UI_CHECK_SIZES = ('visible_desktop', 'visible_mobile')


def ui_check_pages(text):
    """{page name: {key: set of selectors}} from ui-check.yaml's text, for `visible` and UI_CHECK_SIZES; {} when it
    can't be read (the browser check itself reports a broken file)."""
    try:
        doc = yaml.safe_load(text or '') or {}
    except yaml.YAMLError:
        return {}
    pages = doc.get('pages') if isinstance(doc, dict) else None
    found = {}
    for page in pages if isinstance(pages, list) else []:
        if isinstance(page, dict) and isinstance(page.get('name'), str):
            found[page['name']] = {key: {str(x) for x in page.get(key) or [] if isinstance(x, str)}
                                   if isinstance(page.get(key), list) else set()
                                   for key in ('visible',) + UI_CHECK_SIZES}
    return found


def check_ui_check_narrowed(root):
    """A warning for each selector this branch moved from a page's `visible:` to `visible_desktop:` or
    `visible_mobile:` in ui-check.yaml (homelab's designer-service#92, 2026-12-16: a fix moved `.button.print` to
    `visible_desktop:` to hide that an approver's new controls pushed it below a phone's first screen). The browser
    check then no longer checks it at the other size, which hides the layout bug instead of fixing it. A warning: a
    page may mean to hide it at one size (a sidebar that collapses on a phone), and then the PR says so. Compared
    with the merge base on origin's default branch; skipped outside an app's own repo, without git or that base."""
    root = pathlib.Path(root)
    if not is_app_checkout(root) or not (root / 'ui-check.yaml').is_file():
        return []
    head = git_out(['rev-parse', 'HEAD'], root)
    base = git_out(['merge-base', head, default_base(root)], root) if head else None
    before = git_out(['show', f'{base}:ui-check.yaml'], root) if base else None
    if before is None:
        return []
    try:
        now = ui_check_pages((root / 'ui-check.yaml').read_text())
    except OSError:
        return []
    found = []
    for name, was in sorted(ui_check_pages(before).items()):
        page = now.get(name)
        if not page:
            continue
        for selector in sorted(was['visible'] - page['visible']):
            sizes = [key for key in UI_CHECK_SIZES if selector in page[key]]
            if len(sizes) != 1:  # not moved, or moved to both sizes: still checked at both
                continue
            other = 'a phone' if sizes == ['visible_desktop'] else 'a desktop'
            found.append(finding('warning', 'ui-check.yaml', f'page {name}: `{selector}` moved from `visible:` to '
                                 f'`{sizes[0]}:` on this branch, so the browser check no longer checks it on '
                                 f'{other}: if the change pushed it off that screen, fix the layout and keep it in '
                                 '`visible:`; if the page means to move it there, check it where it went (a `steps` '
                                 'click that opens it) and say so in the PR',
                                 'rules "Web UI"'))
    return found


def check_merged_branch(root):
    """A warning when the checked-out branch already had a pull request merged (squash merges keep other
    hashes, so `git log main..` still lists its commits) and has gone on since: new work on a merged branch
    is a new PR from a fresh branch off origin/main. Skipped outside an app's own repo, on a detached HEAD
    (CI), without gh or a merged PR for this branch's history, and while the branch has an open PR."""
    if not is_app_checkout(root):
        return []
    branch, tip = git_out(['branch', '--show-current'], root), git_out(['rev-parse', 'HEAD'], root)
    repo = current_repo(root)
    if not branch or not tip or not repo or branch in ('main', 'master'):
        return []
    code, out, _ = gh_probe('pr', 'list', '-R', repo, '--head', branch, '--state', 'all', '--limit', '20',
                            '--json', 'number,state,headRefOid')
    try:
        prs = json.loads(out) if code == 0 else []
    except ValueError:
        return []
    if any(p.get('state') == 'OPEN' for p in prs):
        return []
    covered = []  # merged PRs whose head is in this branch's history (HEAD itself included)
    for pr in prs:
        old = pr.get('headRefOid') or ''
        if pr.get('state') != 'MERGED' or not old:
            continue
        if old == tip:
            return []  # a merged PR already covers HEAD: nothing new to move
        ancestor = subprocess.run(['git', '-C', str(root), 'merge-base', '--is-ancestor', old, tip],  # nosec B603 B607  # git on PATH, no shell  # noqa: PLW1510
                                  capture_output=True)
        if ancestor.returncode == 0:
            covered.append(pr)
    if not covered:
        return []
    pr = max(covered, key=lambda p: p.get('number') or 0)  # the latest merge the new commits follow
    return [finding('warning', f'branch {branch}',
                    f'its PR #{pr["number"]} was already merged (a squash merge keeps other hashes, so '
                    f'`git log main..` still lists these commits) and the branch has new commits since: '
                    f'start a fresh branch from origin/main (`git fetch && git switch -c NAME '
                    f'origin/main`) and cherry-pick the new commits', 'recipes')]


# --- check --ui: CI's browser check, here ---------------------------------------------

UI_SCRIPT = '.github/ui-check/ui_check.py'
APPS_BUILD_WORKFLOW = '.github/workflows/build-app.yaml'  # homelab-apps' shared build (its pins)
UI_PINS = ('PLAYWRIGHT_VERSION', 'AXE_VERSION', 'AXE_SHA256', 'POSTGRES_IMAGE')
UI_POSTGRES_URL = 'postgresql://ui:ui@ui-postgres:5432/ui'  # the throwaway database, named as CI names it
UI_CACHE_VOLUME = 'magehand-ui-check-cache'  # pip's wheels and axe-core between runs (a volume: no host file owners)
UI_NO_ANSWER = 'no-answer'  # the runner's marker in /out: the app never answered
# Runs in the pinned Playwright image: build-app.yaml's "Browser check" installs and checks, then its script.
UI_RUNNER = r'''import hashlib, os, subprocess, sys, tarfile, time, urllib.error, urllib.request
e = os.environ
subprocess.run([sys.executable, '-m', 'pip', 'install', '--quiet', '--disable-pip-version-check',
                '--root-user-action=ignore', '--cache-dir', '/cache/pip', 'playwright==' + e['PLAYWRIGHT_VERSION'],
                'pyyaml==' + e['PYYAML_VERSION']], check=True)
tgz = '/cache/axe-core-%s.tgz' % e['AXE_VERSION']
data = open(tgz, 'rb').read() if os.path.isfile(tgz) else b''
if hashlib.sha256(data).hexdigest() != e['AXE_SHA256']:
    data = urllib.request.urlopen('https://registry.npmjs.org/axe-core/-/axe-core-%s.tgz' % e['AXE_VERSION'],
                                  timeout=60).read()
    if hashlib.sha256(data).hexdigest() != e['AXE_SHA256']:
        sys.exit('axe-core %s does not match the SHA-256 build-app.yaml pins' % e['AXE_VERSION'])
    open(tgz, 'wb').write(data)
with tarfile.open(tgz) as t, open('/tmp/axe.min.js', 'wb') as f:
    f.write(t.extractfile('package/axe.min.js').read())
os.makedirs('/out', exist_ok=True)
url = 'http://127.0.0.1:' + e['PORT']
deadline = time.monotonic() + 60
while True:
    try:
        urllib.request.urlopen(url + '/', timeout=2)
        break
    except urllib.error.HTTPError:  # it answered
        break
    except OSError:
        if time.monotonic() > deadline:
            open('/out/no-answer', 'w').close()
            sys.exit(1)
        time.sleep(1)
sys.exit(subprocess.run([sys.executable, '/check/ui_check.py', '--app-dir', '/app', '--base-url', url,
                         '--axe', '/tmp/axe.min.js', '--out', '/out'],
                        stdout=subprocess.DEVNULL).returncode)  # magehand prints report.md
'''


def ui_pins():
    """The "Browser check" step's pins in homelab-apps build-app.yaml (and its PyYAML), so this run is CI's."""
    flow = yaml.safe_load(github_file(APPS_REPO, APPS_BUILD_WORKFLOW)) or {}
    for job in (flow.get('jobs') or {}).values():
        for step in (job or {}).get('steps') or []:
            if step.get('name') != 'Browser check':
                continue
            pins = {k: str((step.get('env') or {}).get(k) or '') for k in UI_PINS}
            m = re.search(r'pyyaml==([\w.]+)', step.get('run') or '')
            pins['PYYAML_VERSION'] = m.group(1) if m else ''
            if all(re.fullmatch(r'[\w.:@/-]+', v) for v in pins.values()):
                return pins
    die(f'{APPS_REPO} {APPS_BUILD_WORKFLOW} has no "Browser check" step with its pins; tell the owner')


def ui_env(cfg):
    """ui-check.yaml's env for the app, with ${POSTGRES_URL} the throwaway database (as CI expands it)."""
    env = {}
    for k, v in (cfg.get('env') or {}).items():
        if not re.fullmatch(r'[A-Za-z_]\w*', str(k)):
            die(f'ui-check.yaml env: {k!r} is not a variable name')
        env[str(k)] = re.sub(r'\$\{POSTGRES_URL\}|\$POSTGRES_URL\b', UI_POSTGRES_URL, str(v))
    return env


def ui_config(path):
    """ui-check.yaml as a mapping with a valid port, or exit saying which field is wrong."""
    try:
        cfg = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as error:
        die(f'{path} is not valid YAML: {error}')
    if not isinstance(cfg, dict):
        die(f'{path}: the top level must be a mapping (port:, env:, pages:)')
    port = cfg.get('port', 8000)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        die(f'{path}: port: {port!r} is not a port number (the one the app listens on)')
    if not isinstance(cfg.get('env') or {}, dict):
        die(f'{path}: env: must be a mapping of NAME: value')
    return cfg


def ui_engine(what, *args, env=None):
    """engine() for a step of the browser check: exit saying what failed and docker's own words."""
    result = engine(*args, check=False, env=env)
    if result.returncode:
        die(f'{what} failed: {(result.stderr or result.stdout).strip() or "no output"}')
    return result


UI_SUFFIXES = ('.html', '.css', '.scss', '.jsx', '.tsx', '.vue', '.svelte')
UI_DIRS = BROWSER_DIRS | {'static', 'templates', 'public'}
NOT_UI_DIRS = SKIP_DIRS - {'ui-fixtures'}


def ui_file(rel):
    """True for a file the browser check depends on: ui-check.yaml, its fixtures, or a page's source."""
    *folders, name = rel.split('/')
    if any(part in NOT_UI_DIRS or part.startswith('.') for part in folders) or \
            folders[:1] in (['docs'], ['design']) or re.search(r'\.(test|spec)\.[jt]sx?$', name):
        return False
    return (rel == 'ui-check.yaml' or 'ui-fixtures' in folders or name.endswith(UI_SUFFIXES)
            or (bool(UI_DIRS & set(folders)) and name.endswith(BROWSER_SUFFIXES)))


def ui_state(root):
    """A digest of the checkout's UI files as they are now, or None outside git."""
    listed = git_out(['ls-files', '-z', '--cached', '--others', '--exclude-standard'], root)
    if listed is None:
        return None
    digest = hashlib.sha256()
    for rel in sorted({n for n in listed.split('\0') if n and ui_file(n)}):
        try:
            data = (pathlib.Path(root) / rel).read_bytes()
        except OSError:  # deleted, not committed yet
            continue
        digest.update(f'{rel}\0{len(data)}\0'.encode() + data)
    return digest.hexdigest()


def ui_passed_file(name):
    """Where the UI states that passed `check --ui` are kept, one per line."""
    return CACHE / 'ui-check' / (re.sub(r'[^a-z0-9-]', '-', name.lower()) + '.passed')


def ui_passed(name):
    try:
        return ui_passed_file(name).read_text().split()
    except OSError:
        return []


def record_ui_pass(name, state):
    """Keeps the last 20: an app's worktrees share the file, each with its own state."""
    ui_passed_file(name).write_text('\n'.join([s for s in ui_passed(name) if s != state][-19:] + [state]) + '\n')


def ui_check_command(name, code):
    return shlex.join(['magehand', 'check', '--ui', '-a', name] + (['--code', code] if code != '.' else []))


def ui_check_note(root, name, code='.'):
    """(what to say, the command to run or None) when this branch changes the UI and the browser check hasn't passed on
    it here, else (None, None). #173: two PRs found a failure only in the image build, after the review had begun.
    Nothing in CI, which runs it itself."""
    if os.environ.get('CI') or not name or not is_app_checkout(root):
        return None, None
    try:
        if ui_config(pathlib.Path(root) / 'ui-check.yaml').get('web_ui') is False:
            return None, None
    except (OSError, SystemExit):  # missing or unreadable: check's own findings say so
        return None, None
    name = checkout_app(root) or name  # `check` also takes the repo's name; `check --ui` and its record use the app's
    base = git_out(['merge-base', 'HEAD', default_base(root)], root)
    changed = git_out(['diff', '--name-only', '-z', base], root) if base else None
    if changed is None:
        return None, None
    changed += '\0' + (git_out(['ls-files', '-z', '--others', '--exclude-standard'], root) or '')
    if not any(ui_file(n) for n in changed.split('\0') if n):
        return None, None
    if ui_state(root) in ui_passed(name):
        return None, None
    text = ('this branch changes the UI, and the browser check hasn\'t passed on it here; without that it first runs in '
            'the image build, after `magehand pr ready`. ')
    if install_method() == 'managed':
        return text + 'It can\'t run on this machine: open the changed pages in your own browser, at desktop and phone '\
            'size, before that', None
    command = f'`{ui_check_command(name, code)}`'
    configured = configured_runtime()
    runtimes = detect_runtimes()
    if configured == 'none' or not runtimes:
        return text + f'{command} runs it here once there is a container runtime (`magehand runtime`)', None
    chosen = [f for f in runtimes if f['cli'] == configured] or runtimes
    start = '' if any(f['running'] for f in chosen) else f'{chosen[0]["hint"]}, then '
    run = f'{start}{command}'
    return text + f'Run it now: {run} (about a minute)', run


def cmd_check_ui(a):
    refuse_if_managed('check --ui')
    root = pathlib.Path(a.code).resolve()
    asked, own = a.app_flag or a.app, checkout_app(root)
    if asked and own and asked != own:
        die(f'{root} is {own}\'s code: checking it as {asked} would report {asked} on code it isn\'t. '
            f'Run it in {asked}\'s checkout, or as itself (`magehand check --ui`)')
    name = asked or own
    if not name:
        usage('check', 'name the app: magehand check --ui -a APP --code DIR')
    again = ui_check_command(name, a.code)
    path = root / 'ui-check.yaml'
    if not path.is_file():
        die(f'{path} is missing, and CI requires it: add it (magehand guide search ui-check; '
            '`web_ui: false` in it if the app has no web UI)')
    cfg = ui_config(path)
    if cfg.get('web_ui') is False:
        step = 'push (CI skips the browser check too)'
        if a.json:
            print(json.dumps({'app': name, 'ok': True, 'skipped': 'web_ui: false', 'next': step}, indent=1))
        else:
            print(f'magehand check --ui {name}: no web UI (web_ui: false), nothing to check')
            print(next_line(step))
        sys.exit(0)
    cli = runtime()
    if not cli:
        die(no_runtime('check --ui'))
    if not shutil.which(cli):
        die(f'container runtime {cli} is configured but not installed: `magehand runtime auto` or install it')
    pins, script, env = ui_pins(), github_file(APPS_REPO, UI_SCRIPT), ui_env(cfg)
    port = cfg.get('port', 8000)
    tag = re.sub(r'[^a-z0-9-]', '-', name.lower())
    work = CACHE / 'ui-check' / tag
    out = work / 'out'
    # One run per app at a time, from any checkout: runs share this directory, the image tag, the network and
    # the container names. Held until magehand exits (the kernel drops it then, even on a crash).
    work.parent.mkdir(parents=True, exist_ok=True)
    lock = open(work.parent / f'{tag}.lock', 'w')  # held for the whole run  # noqa: SIM115
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        die(f'another `magehand check --ui` for {name} is running (perhaps in another worktree): '
            f'wait for it to finish, then `{again}`')
    try:
        shutil.rmtree(work)
    except FileNotFoundError:
        pass
    except OSError as error:
        die(f'cannot clear the last run ({error}): remove {shell_path(work)}, then `{again}` again')
    (work / 'check').mkdir(parents=True)
    (work / 'check' / 'ui_check.py').write_text(script)
    (work / 'check' / 'run.py').write_text(UI_RUNNER)
    image, net = f'magehand/{tag}:ui-check', f'magehand-ui-{tag}'
    app_box, db_box, check_box = f'{net}-app', f'{net}-postgres', f'{net}-browser'
    checked = ui_state(root)  # before the build: an edit while it runs isn't what was checked
    print(f'magehand: {cli} build -t {image} {shell_path(root)}', file=sys.stderr)
    if subprocess.run([cli, 'build', '-t', image, str(root)], stdout=sys.stderr).returncode:  # nosec B603  # docker/podman  # noqa: PLW1510
        die(f'{cli} build failed (CI builds the same Dockerfile): fix it, then `{again}`')

    def clean():
        engine('rm', '-f', app_box, db_box, check_box, check=False)
        engine('network', 'rm', net, check=False)

    clean()
    try:
        ui_engine(f'{cli} network create', 'network', 'create', net)
        if any('ui-postgres' in v for v in env.values()):
            print(f'magehand: a throwaway Postgres ({pins["POSTGRES_IMAGE"].split("@")[0]})', file=sys.stderr)
            ui_engine('starting Postgres', 'run', '-d', '--name', db_box, '--network', net, '--network-alias',
                      'ui-postgres', '-e', 'POSTGRES_USER=ui', '-e', 'POSTGRES_PASSWORD=ui', '-e', 'POSTGRES_DB=ui',
                      pins['POSTGRES_IMAGE'])
            # Over TCP: during initdb the image's temporary server answers only on its socket.
            for _ in range(30):
                if engine('exec', db_box, 'pg_isready', '-h', '127.0.0.1', '-U', 'ui', '-q', check=False).returncode == 0:
                    break
                time.sleep(1)
            else:
                logs = engine('logs', '--tail', '20', db_box, check=False)
                die('the throwaway Postgres was not ready within 30s:\n' + (logs.stdout + logs.stderr).rstrip())
        # As CI starts it: the cluster's read-only root and dropped capabilities.
        ui_engine('starting the app', 'run', '-d', '--name', app_box, '--network', net,
                  *[x for k in env for x in ('-e', k)], '--read-only', '--tmpfs', '/tmp',  # nosec B108  # the container's own tmpfs
                  '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', image, env=env)
        print(f'magehand: {UI_SCRIPT} from {APPS_REPO}, Playwright {pins["PLAYWRIGHT_VERSION"]}, '
              f'axe-core {pins["AXE_VERSION"]}', file=sys.stderr)
        values = {**pins, 'PORT': str(port)}
        code = subprocess.run([  # nosec B603  # docker/podman  # noqa: PLW1510
            cli, 'run', '--name', check_box, '--network', f'container:{app_box}', '-v', f'{work / "check"}:/check:ro',
            '-v', f'{root}:/app:ro', '-v', f'{UI_CACHE_VOLUME}:/cache',
            *[x for k, v in values.items() for x in ('-e', f'{k}={v}')],
            f'mcr.microsoft.com/playwright/python:v{pins["PLAYWRIGHT_VERSION"]}-noble', 'python', '/check/run.py'],
            stdout=sys.stderr).returncode
        # Copied out, not mounted: the files are then yours, whoever the container's root maps to.
        engine('cp', f'{check_box}:/out', str(out), check=False)
        report = out / 'report.md'
        if code or not report.is_file():
            logs = engine('logs', '--tail', '50', app_box, check=False)
            print('--- app logs\n' + (logs.stdout + logs.stderr).rstrip(), file=sys.stderr)
        if (out / UI_NO_ANSWER).exists():
            die(f'the app did not answer on port {port} within 60s (its logs are above): is ui-check.yaml\'s '
                '`port` the one it listens on?')
        if not report.is_file():
            die('the browser check could not run (see above)')
    finally:
        clean()
    ok = code == 0
    if ok and checked:
        record_ui_pass(name, checked)
    step = (f'look at the screenshots in {shell_path(out)}, then push' if ok else
            f'fix what the report lists (screenshots in {shell_path(out)}), then `{again}`')
    if a.json:
        print(json.dumps({'app': name, 'ok': ok, 'report': str(report), 'screenshots': str(out), 'next': step}, indent=1))
    else:
        print(report.read_text().rstrip())
        print(f'screenshots: {out}')
        print(next_line(step))
    sys.exit(0 if ok else 1)


def cmd_check(a):
    global APPS_DIR, CHECK_STRICT
    CHECK_STRICT = bool(a.strict)
    if a.ui:
        if a.manifests_only or a.apps_dir or a.strict:
            usage('check', '--ui runs the browser check only: leave out --manifests-only, --apps-dir and --strict')
        cmd_check_ui(a)
    manifests_only = a.manifests_only
    if a.apps_dir:
        APPS_DIR = a.apps_dir
    root = pathlib.Path(a.code)
    top = checkout_top(root)
    if top and project_kind(top)[0] in ('designer', 'basic'):
        die(f'{not_an_app(top)}: `magehand check` checks apps')
    name = scoped_app('check', a.app_flag or a.app, root, repo_name=True)
    refresh_workflow(root)
    catalog = yaml.safe_load(github_file(APPS_REPO, 'catalog.yaml', required=False) or '') or {}
    # Where the app runs (the register, through homelab-apps hosts.json) decides which rules apply.
    entry = host_entry(name)
    hosted = []
    if entry['problem']:
        hosted.append(finding('error' if a.strict else 'warning', HOSTS_FILE, f"couldn't read where {name} runs "
                              f"({entry['problem']}), so it is checked as a lab app", RAILWAY_SEE))
    if railway_layout(entry, deploy_dir(root)):
        check_railway(a, name, root, entry, catalog, hosted)
    # The deployment is the checkout's deploy/ when it has one (else homelab-apps'), with or without the code rules.
    pinned_here = hosted  # and a pinned app checked with --apps-dir from a checkout without deploy/app.yaml
    try:
        app = try_load_app(name, root, entry)
    except PinnedApp as pinned:
        repo, ref = pinned.pin.get('repo') or name, str(pinned.pin['ref'])
        if manifests_only:  # homelab-apps' own CI: only the pin is there, and the app repo's build checks the rest
            note = (f'{name} is pinned to {OWNER}/{repo} at {ref[:7]}: its manifests are in that repo and are checked by '
                    'its build (`magehand check` there); nothing to check in this homelab-apps checkout')
            if a.json:
                print(json.dumps({'app': name, 'pinned': {'repo': repo, 'ref': ref}, 'errors': 0, 'findings': [],
                                  'next': None}, indent=1))
            else:
                print(f'magehand check {name}: {note}')
                print(next_line(None))
            sys.exit(0)
        # An app repo's build (or any --code): the code rules still apply. In the pinned repo's own checkout, a
        # missing deploy/app.yaml is an error: the platform deploys this repo's deploy/ at the pinned commit.
        app = None
        if remote_repo(root) == repo:
            pinned_here.append(finding('error', f'{DEPLOY}/app.yaml', f'missing: {name} is deployed from this repo\'s '
                                       f'{DEPLOY}/ (pinned at {ref[:7]}), so every commit needs it',
                                       'README "How an app is put together"'))
    found = pinned_here + (check_manifests(app, catalog) + check_jobs(app, catalog) + check_icon(app) if app
                           else seeded_name_findings(name, root)) + check_deploy_files(root, name)
    found += lab_env_declared(root, entry)
    rendered, skipped = check_rendered(root, name)
    found += rendered
    access, missed = check_bucket_access(app)
    found, skipped = found + access, skipped + missed
    # CI must check everything a merge deploys: there a render that was skipped is a failure, and with --strict
    # (CI, once it installs kyverno and kubeconform) so is any rule that couldn't run.
    hard = skipped if a.strict else [s for s in skipped if ': not rendered (' in s] if os.environ.get('CI') else []
    for s in hard:
        where, why = s.split(': ', 1)
        found.append(finding('error', where, why.replace('; CI renders and checks it', ': CI needs kubectl to render '
                                                         'deploy/').replace('; CI checks them', ': --strict runs every '
                                                                            "rule CI's checks run"),
                             'README "How an app is put together"'))
    skipped = [s for s in skipped if s not in hard]
    if not manifests_only:
        found += (check_code(root, app, catalog) + check_agents_drift(root) + check_merged_branch(root)
                  + check_pr_line_caps(root) + check_design_sidecar(root) + check_ui_check_narrowed(root)
                  + (check_project_file(top) if top else []))
    report_check(a, name, root, app, found, skipped, 'lab')


def check_railway(a, name, root, entry, catalog, found):
    """check for a Railway app (or one moving there whose checkout has Railway's layout): deploy/app.yaml's
    blocks and env:, deploy/ without Kubernetes files, and the code rules for Railway; then exit."""
    local = deploy_dir(root)
    app = load_railway_app(name, local, entry) if local else None
    found = found + (check_railway_app(app, catalog, root) if app else railway_deploy_files(root, entry))
    if not a.manifests_only:
        top = checkout_top(root)
        found += (check_code(root, app, catalog, host='railway') + check_agents_drift(root)
                  + check_merged_branch(root) + check_pr_line_caps(root) + check_design_sidecar(root)
                  + check_ui_check_narrowed(root) + (check_project_file(top) if top else []))
    report_check(a, name, root, app, found, [], 'railway')


def report_check(a, name, root, app, found, skipped, host):
    """Print check's findings (or --json) and exit 1 when any is an error."""
    manifests_only = a.manifests_only
    errors = sum(f['level'] == 'error' for f in found)
    step = ('fix the errors, then `magehand check` again' if errors else
            'fix each warning or say in the PR why it is fine, then push' if found else
            'push (CI runs this check too)')
    note, run = (None, None) if manifests_only else ui_check_note(root, name, a.code)
    if run and not errors:
        step = f'{run} (this branch changes the UI), then {step}'
    if a.json:
        print(json.dumps({'app': name, 'host': host, 'browser_check': note,
                          'code': None if manifests_only else str(root.resolve()),
                          'deployment': app['where'] if app else None, 'errors': errors,
                          'findings': sorted(found, key=lambda f: (f['level'] != 'error', f['where'])),
                          'skipped': skipped, 'next': step}, indent=1))
        sys.exit(1 if errors else 0)
    print(f'magehand check {name}: code {"(skipped)" if manifests_only else root.resolve()}, deployment '
          + (app['where'] if app else 'none yet (code rules only)') + (' (Railway)' if host == 'railway' else ''))
    for f in sorted(found, key=lambda f: (f['level'] != 'error', f['where'])):
        print(f"{f['level']:7} {f['where']}: {f['text']}\n        -> magehand guide {f['see']}")
    for line in skipped:
        print(f'skipped {line}')
    if note:
        print(f'browser check: {note}')
    print(f'{len(found)} finding(s), {errors} error(s)' if found else 'no findings')
    print(next_line(step))
    sys.exit(1 if errors else 0)


# --- agents: keep a repo's AGENTS.md current -----------------------------------------

APP_HEADING = '## This app'  # the template's AGENTS.md: platform rules above it, the app's own notes from it down
# In the template's AGENTS.md header since the rules moved to .magehand/workflow.md (homelab#743): a platform part
# with it is current whatever its words, so a change to the header's wording reaches no app repo by itself.
AGENTS_MARKER = '<!-- magehand: the platform rules are .magehand/workflow.md -->'


def split_agents(text):
    """(platform part, app part) of an AGENTS.md, split at its "## This app" line; (text, None) without one."""
    m = re.search(r'^## This app[ \t]*$', text, re.MULTILINE)
    return (text[:m.start()], text[m.start():]) if m else (text, None)


def agents_text(path):
    """(current text or None, the text AGENTS.md should have, problem or None): the template's platform rules
    above "## This app", this repo's own notes from it down."""
    template = github_file(TEMPLATE_REPO, 'AGENTS.md')
    platform, app = split_agents(template)
    if app is None:
        return None, None, f'{TEMPLATE_REPO} AGENTS.md has no "{APP_HEADING}" heading; tell the owner'
    current = path.read_text() if path.is_file() else None
    if current is None:
        return None, template, None
    _, own = split_agents(current)
    if own is None:
        return current, None, (f'{path} has no "{APP_HEADING}" heading, so magehand can\'t tell the platform rules '
                               f'from this app\'s notes. Put the heading above the app\'s own notes (see '
                               f'{TEMPLATE_REPO}), then run it again')
    return current, platform + own, None


# --- rules: the platform's working rules in each app checkout (homelab#743) ------------------------------------
# The rules every coding agent follows in an app repo are one guide page, homelab-apps docs/platform/workflow.md.
# magehand writes it into the checkout as .magehand/workflow.md, kept out of Git through .git/info/exclude, and the
# app's CLAUDE.md imports it. It has to be inside the checkout: a headless Claude Code run skips an import from
# outside its working directory without a word (homelab#743, tested 2026-11-27).

WORKFLOW_PAGE = 'docs/platform/workflow.md'
WORKFLOW_FILE = '.magehand/workflow.md'
WORKFLOW_IMPORT = '@' + WORKFLOW_FILE
WORKFLOW_EXCLUDE = '/.magehand/'
WORKFLOW_STATES = {'current': 'up to date', 'written': 'written from the guide', 'updated': 'updated from the guide',
                   'missing': 'missing', 'stale': 'out of date'}


def exclude_workflow(top):
    """Adds /.magehand/ to the checkout's info/exclude (a linked worktree's is its main checkout's) unless a line
    already names the directory. Local to this clone: no app-repo change."""
    found = git_out(['rev-parse', '--git-path', 'info/exclude'], top)
    if not found:
        raise OSError('not a git checkout')
    path = pathlib.Path(found) if os.path.isabs(found) else pathlib.Path(top) / found
    text = path.read_text(errors='replace') if path.is_file() else ''
    if any(line.strip().strip('/') == '.magehand' for line in text.splitlines()):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as out:
        out.write(('\n' if text and not text.endswith('\n') else '') + WORKFLOW_EXCLUDE + '\n')


def sync_workflow(top, write=True):
    """(state, problem) of the checkout's .magehand/workflow.md against the guide page. state: 'current', 'written'
    (it was missing), 'updated' (it was out of date), or with write=False 'missing' or 'stale'; None with the
    problem when the page can't be read or the file can't be written safely."""
    try:
        page = github_file(APPS_REPO, WORKFLOW_PAGE, required=False)
    except SystemExit:  # no GitHub access and nothing cached
        return None, f'cannot read {APPS_REPO} {WORKFLOW_PAGE} (`magehand doctor` checks GitHub access)'
    if not page:
        return None, f'{APPS_REPO} has no {WORKFLOW_PAGE} yet'
    top = pathlib.Path(top)
    folder, path = top / '.magehand', top / WORKFLOW_FILE
    if folder.is_symlink() or path.is_symlink() or (folder.exists() and not folder.is_dir()):
        return None, f'{folder} is not a plain directory; remove it and run `magehand rules` again'
    if git_out(['ls-files', '--', WORKFLOW_FILE], top):
        return None, f'{WORKFLOW_FILE} is committed to this repo; `git rm --cached {WORKFLOW_FILE}` and commit'
    try:
        # Undecodable bytes read as replacement characters: a corrupt file differs from the page and is rewritten.
        current = path.read_text(errors='replace') if path.is_file() else None
        if current == page:
            if write:
                exclude_workflow(top)
            return 'current', None
        if not write:
            return ('missing' if current is None else 'stale'), None
        exclude_workflow(top)  # first, so the file never shows as untracked
        folder.mkdir(exist_ok=True)
        # A draft of its own, then a rename: two magehand runs at once never mix their writes.
        fd, draft = tempfile.mkstemp(dir=folder, prefix='.workflow.', suffix='.new')
        try:
            with os.fdopen(fd, 'w') as out:
                out.write(page)
            os.replace(draft, path)
        except OSError:
            pathlib.Path(draft).unlink(missing_ok=True)
            raise
    except (OSError, ValueError) as error:
        return None, f'cannot write {path}: {error}'
    return ('written' if current is None else 'updated'), None


def imports_workflow(text):
    """Whether a CLAUDE.md's text imports .magehand/workflow.md: the import as a word of its own, as Claude Code
    reads one (a mention in backticks, `@.magehand/workflow.md`, is not an import). check, update-agents and the
    session hook all ask this (magehand#150's review); the homelab bot's review rules ask the same (homelab tools)."""
    return WORKFLOW_IMPORT in (text or '').split()


def claude_imports_workflow(top):
    """Whether the checkout's CLAUDE.md imports .magehand/workflow.md."""
    try:
        return imports_workflow((pathlib.Path(top) / 'CLAUDE.md').read_text(errors='replace'))
    except OSError:
        return False


def refresh_workflow(root=None):
    """For the commands agents run anyway (status, check, verify, new): in an app's checkout, brings
    .magehand/workflow.md up to date, with one line on stderr when it changed, then the rest of the coding agents'
    setup (`agents sync`, quietly). Never fails the command."""
    top = checkout_top(root)
    if not top or not is_app_checkout(top):
        return
    state, _ = sync_workflow(top)
    if state in ('written', 'updated'):
        print(f'magehand: {WORKFLOW_FILE} {WORKFLOW_STATES[state]} (the platform\'s working rules: '
              '`magehand guide workflow`)', file=sys.stderr)
    refresh_agents(top)


def cmd_rules(a):
    top = checkout_top(a.code)
    if not top or not is_app_checkout(top):
        die(not_an_app(top or a.code))
    state, problem = sync_workflow(top, write=not a.check)
    if not a.check and not a.json:   # by hand (the session hook's --json run syncs separately, in the background)
        refresh_agents(top)   # the rest of the coding agents' setup: a fresh clone's Codex needs its skills too
    path = top / WORKFLOW_FILE
    behind = state in ('missing', 'stale')
    step = '`magehand rules`' if behind else None  # a problem's message names its own fix
    if a.json:
        print(json.dumps({'path': str(path), 'state': state, 'imported': claude_imports_workflow(top),
                          'problem': problem, 'next': step}))
    elif problem:
        print(f'magehand: {problem}', file=sys.stderr)
    else:
        print(f'{path}: {WORKFLOW_STATES[state]}', file=sys.stderr)
    if not a.json:
        print(next_line(step))
    sys.exit(1 if problem or behind else 0)


# --- verify and hooks: the platform's checks before a push (homelab#611) --------------------------------------
# One definition of the static checks: homelab-apps' .github/quality/pre-commit-config.yaml (ruff's bug rules,
# ESLint's, shellcheck, the lab's own ast-grep rules). CI runs it through homelab-apps' reusable checks.yaml; verify
# runs the same config, at the same homelab-apps commit (the tools pin of the checks.yaml ref this repo's workflows
# call), on this machine, so a local pass predicts CI's.
# Each check runs in a temporary worktree of the exact commit (pre-commit reads the files of the checkout it runs in,
# so the working tree or another branch's files would give another commit's result), over the range CI checks: the
# commit's merge base on origin's default branch to the commit (--all: every file). A pass is recorded for that
# commit (.git/magehand/verified), which `pr ready` asks for. The config is fetched once per commit into the cache;
# pre-commit (Python 3.11+, hash-locked) gets a venv of its own there; ESLint and its plugins come from the config's
# package-lock.json (npm ci), only in a repo with JS/TS. First-use setup holds a lock, so two runs don't race.
# The pre-push hook (`hooks install`) runs `verify --pre-push` on the commits being pushed.

QUALITY_DIR = '.github/quality'
CHECKS_WORKFLOW = '.github/workflows/checks.yaml'
APP_WORKFLOW = '.github/workflows/app.yaml'  # every app check; an app's build.yaml calls it (homelab#731)
TOOLS_PIN = re.compile(r'\b' + re.escape(APPS_REPO) + r'/\.github/actions/tools@([0-9a-f]{40})\b')
PLATFORM_LINK = '.platform-quality'
PRE_COMMIT_CONFIG = f'{PLATFORM_LINK}/pre-commit-config.yaml'
JS_TS = ('.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx', '.mts', '.cts')
HOOKS = ('ruff-check', 'eslint', 'shellcheck', 'gitleaks', 'platform-rules')
ZERO_SHA = '0' * 40
VERIFIED_KEEP = 20  # commits kept in .git/magehand/verified
# Git's own variables point a child git at this checkout; the worktree's checks must see their own.
GIT_ENV = ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES',
           'GIT_PREFIX', 'GIT_COMMON_DIR')
HOOK_MARK = '# magehand pre-push hook (homelab#611)'
HOOK_SCRIPT = f'''#!/bin/sh
{HOOK_MARK}: the platform's checks on the commits you push, as CI runs them.
# `magehand hooks remove` takes it out. In an emergency, `git push --no-verify` skips it (CI still checks the PR).
if ! command -v magehand >/dev/null 2>&1; then
  echo "magehand pre-push: magehand is not on PATH, so this push is not checked (CI still checks the PR)" >&2
  exit 0
fi
exec magehand verify --pre-push "$@"
'''


def lab_checkout(command, quiet=False):
    """The top of this checkout when it is one of the homelab's repos (origin github.com/OWNER/NAME); else exits
    (quietly with 0 when `quiet`: a hook in a shared hooks directory must not stop another repo's push)."""
    top = checkout_top()
    if top is None or remote_repo(top) is None:
        if quiet:
            sys.exit(0)
        if top is None:
            usage(command, "run it in a git checkout of one of the homelab's repos")
        die(f"{top} isn't a checkout of {OWNER}'s repos (its origin): `magehand {command}` checks only those")
    return top


def checks_ref(top):
    """The ref of homelab-apps' checks.yaml this checkout's CI runs, or None: called by one of its own workflows,
    or by homelab-apps' app.yaml, which an app repo's build.yaml calls (homelab#731)."""
    workflows = top / '.github' / 'workflows'
    for path in sorted(workflows.glob('*.y*ml')) if workflows.is_dir() else []:
        text = path.read_text(errors='replace')
        ref = platform_checks_call(text)
        if ref:
            return ref
        app = workflow_call_ref(text, APP_WORKFLOW)
        if app:
            return platform_checks_call(github_file(APPS_REPO, APP_WORKFLOW, ref=app))
    return None


def own_quality(work, ref):
    """The commit's own .github/quality, for a repo whose CI checks with its own copy and calls no checks.yaml
    (homelab-apps itself; magehand, which is public and can't call the platform's private workflow), or None.
    --apps-dir still wins: it names the config to use."""
    own = work / QUALITY_DIR
    if APPS_DIR or ref is not None or not (own / 'pre-commit-config.yaml').is_file():
        return None
    return own


def quality_pin(ref='main'):
    """The homelab-apps commit whose .github/quality checks.yaml at `ref` uses: its tools pin."""
    text = github_file(APPS_REPO, CHECKS_WORKFLOW, ref=ref)
    m = TOOLS_PIN.search(text or '')
    if not m:
        die(f'{APPS_REPO}: {CHECKS_WORKFLOW} at {ref} pins no tools commit, so there are no platform checks to run')
    return m.group(1)


def github_tree(repo, sha):
    """[(path, mode)] of the blobs in `repo` at commit `sha` (the git trees API, recursive)."""
    req = urllib.request.Request(f'https://api.github.com/repos/{repo}/git/trees/{sha}?recursive=1',
                                 headers={'Authorization': f'Bearer {github_token()}', 'User-Agent': 'magehand',
                                          'Accept': 'application/vnd.github+json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310  # fixed https URL
            tree = json.load(resp)
    except (urllib.error.HTTPError, OSError, ValueError) as error:
        die(f'cannot list {repo} at {sha[:7]} on GitHub: {error}')
    if tree.get('truncated'):
        die(f'{repo} at {sha[:7]}: GitHub truncated the file list')
    return [(item['path'], item.get('mode', '100644')) for item in tree.get('tree', []) if item.get('type') == 'blob']


@contextlib.contextmanager
def setup_lock():
    """Held while the shared cache is filled (the config, pre-commit's venv, ESLint): one run at a time."""
    CACHE.mkdir(parents=True, exist_ok=True)
    with open(CACHE / 'verify.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def quality_tree(sha):
    """A directory holding homelab-apps' .github/quality at commit `sha`: the cache's copy (a commit never
    changes, so it is fetched once), or with --apps-dir / MAGEHAND_APPS_DIR that checkout's own, as it is."""
    if APPS_DIR:
        local = pathlib.Path(APPS_DIR) / QUALITY_DIR
        if not (local / 'pre-commit-config.yaml').is_file():
            die(f'{local}: no pre-commit-config.yaml (is {APPS_DIR} a homelab-apps checkout?)')
        return local.resolve()
    root = CACHE / 'quality'
    target = root / sha
    if (target / '.complete').is_file():
        return target
    prefix = QUALITY_DIR + '/'
    files = [(p, m) for p, m in github_tree(APPS_REPO, sha) if p.startswith(prefix) and '/node_modules/' not in p]
    if not any(p == prefix + 'pre-commit-config.yaml' for p, _ in files):
        die(f'{APPS_REPO} at {sha[:7]} has no {prefix}pre-commit-config.yaml: its checks predate homelab#611')
    root.mkdir(parents=True, exist_ok=True)
    staging = pathlib.Path(tempfile.mkdtemp(prefix=f'.{sha[:7]}-', dir=root))
    for path, mode in files:
        out = staging / path[len(prefix):]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(github_file(APPS_REPO, path, ref=sha))
        if mode == '100755':
            out.chmod(0o755)
    (staging / '.complete').write_text(sha + '\n')
    if (target / '.complete').is_file():  # completed meanwhile: keep that one
        shutil.rmtree(staging, ignore_errors=True)
    else:
        shutil.rmtree(target, ignore_errors=True)  # an incomplete one, from a run that was stopped
        staging.rename(target)
    return target


def venv_maker(minimum):
    """How to make a venv for Python `minimum` or newer: uv (it fetches a Python if there is none), else a python3.1x
    on PATH. None if neither is there."""
    if shutil.which('uv'):
        return 'uv'
    for name in ('python3.13', 'python3.12', 'python3.11', 'python3.10', 'python3'):
        exe = shutil.which(name)
        if not exe:
            continue
        out = subprocess.run([exe, '-c', f'import sys; print(sys.version_info >= {minimum})'],  # nosec B603  # a Python found on PATH, a constant script  # noqa: PLW1510
                             capture_output=True, text=True)
        if out.stdout.strip() == 'True':
            return exe
    return None


def pre_commit_bin(quality):
    """pre-commit, installed from the config's hash-locked requirements into a venv of its own in the cache (one
    per requirements file). Its pins need Python 3.11 (magehand#120)."""
    return locked_venv(quality / 'pre-commit-requirements.txt', 'pre-commit', 'pre-commit',
                       minimum=(3, 11)) / 'bin' / 'pre-commit'


def ensure_eslint(quality, top):
    """npm ci the config's ESLint and plugins (hash-locked, no scripts) when the checkout has JS/TS to check."""
    quality = quality.resolve()  # npm fails on a prefix below a symlink (a cache folder kept elsewhere; #118)
    if (quality / 'node_modules' / '.bin' / 'eslint').exists():
        return
    tracked = git_out(['ls-files'], top) or ''
    if not any(name.endswith(JS_TS) for name in tracked.splitlines()):
        return
    if not shutil.which('npm'):
        die("this repo has JavaScript/TypeScript, and the platform's ESLint check needs npm: `brew install node`")
    print('magehand: installing ESLint and its plugins (hash-locked, once)', file=sys.stderr)
    if run_to(['npm', 'ci', '--prefix', str(quality), '--ignore-scripts', '--no-audit', '--no-fund',
               '--loglevel', 'error'], sys.stderr) != 0:
        die(f'npm ci in {quality} failed')


def default_base(top):
    """The ref a branch is compared with: origin's default branch (origin/HEAD), else origin/main."""
    head = git_out(['symbolic-ref', '--quiet', '--short', 'refs/remotes/origin/HEAD'], top)
    return head or 'origin/main'


def verify_targets(top, pre_push_lines=None, everything=False):
    """[(commit, from, to, ci_range, commits)] to check. A commit is checked over the range CI checks (its merge base
    on origin's default branch to it; with `everything`, every file: from and to None), which is what a record may
    stand for. `commits` (BASE..COMMIT) is what the secrets hook scans, resolved once here with the record's
    eligibility: no merge base, no commit scan, so no record (magehand#114's review). For a pre-push hook's stdin
    lines (`local_ref local_sha remote_ref remote_sha`): a deleted ref and a tag have nothing to check; a push to the
    default branch itself checks the commits it adds (not a CI range)."""
    base_ref = default_base(top)
    if pre_push_lines is None:
        head = git_out(['rev-parse', 'HEAD'], top)
        base = git_out(['merge-base', head, base_ref], top) if head else None
        if everything:
            return [(head, None, None, base is not None, f'{base}..{head}' if base and base != head else None)]
        if not head or not base:
            die(f'cannot find where this branch starts on {base_ref}: `git fetch`, or `magehand verify --all`')
        return [(head, base, head, True, f'{base}..{head}')]
    default_branch = 'refs/heads/' + base_ref.split('/', 1)[-1]
    targets = []
    for line in pre_push_lines:
        parts = line.split()
        if len(parts) != 4:
            continue
        local_ref, local_sha, remote_ref, remote_sha = parts
        if local_sha == ZERO_SHA or local_ref.startswith('refs/tags/') or local_sha == remote_sha:
            continue
        if remote_ref == default_branch:  # the commits it adds (every file for a new default branch), no record
            if remote_sha == ZERO_SHA:  # still the commits since origin's default branch, when there is one
                base = git_out(['merge-base', local_sha, base_ref], top)
                targets.append((local_sha, None, None, False,
                                f'{base}..{local_sha}' if base and base != local_sha else None))
            else:
                targets.append((local_sha, remote_sha, local_sha, False, f'{remote_sha}..{local_sha}'))
            continue
        base = git_out(['merge-base', local_sha, base_ref], top)
        if base is None:  # no origin/<default> or no shared history: every file (magehand#110's review), no record
            targets.append((local_sha, None, None, False, None))
        elif base != local_sha:
            targets.append((local_sha, base, local_sha, True, f'{base}..{local_sha}'))
    return targets


def fetch_step(top):
    """The step when a branch has no merge base with origin's default branch: a shallow clone needs its history;
    otherwise fetch, and check the branch is the one you meant (unrelated history has no base to find)."""
    base = default_base(top)
    remote, _, branch = base.partition('/')
    shallow = git_out(['rev-parse', '--is-shallow-repository'], top) == 'true'
    if git_out(['rev-parse', '--verify', '--quiet', f'refs/remotes/{base}'], top) is None:
        # A single-branch clone (`git clone -b feature`, shallow or not) never fetches it (#114's review).
        # Quoted as arguments: a branch name may hold shell syntax (#114's review).
        fetch = ['git', 'fetch', *(['--unshallow'] if shallow else []), remote,
                 f'refs/heads/{branch}:refs/remotes/{base}']
        return f'`{shlex.join(fetch)}` (this clone has no {base} to compare with), then `magehand verify` again'
    if shallow:
        return (f"`{shlex.join(['git', 'fetch', '--unshallow', remote])}` (a shallow clone has no merge base with "
                f'{base}), then `magehand verify` again')
    return (f"`{shlex.join(['git', 'fetch', remote])}`, then `magehand verify` again; if there is still no merge base, "
            f'this branch has no history in common with {base}: check it is the branch you meant')


def verified_path(top):
    git_dir = git_out(['rev-parse', '--git-common-dir'], top)
    if not git_dir:
        return None
    git_dir = pathlib.Path(git_dir)
    return (git_dir if git_dir.is_absolute() else top / git_dir) / 'magehand' / 'verified'


def verified_commits(top):
    path = verified_path(top)
    try:
        return [line.split()[0] for line in path.read_text().splitlines() if line.strip()] if path else []
    except OSError:
        return []


def record_verified(top, sha):
    path = verified_path(top)
    if path is None:
        return False
    kept = [s for s in verified_commits(top) if s != sha][-(VERIFIED_KEEP - 1):] + [sha]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(kept) + '\n')
    return True


def clean_checkout(top):
    """True when no tracked file differs from HEAD (then the commit checked is what you have)."""
    out = subprocess.run(['git', '-C', str(top), 'status', '--porcelain', '--untracked-files=no'],  # nosec B603 B607  # git on PATH, no shell  # noqa: PLW1510
                         capture_output=True, text=True)
    return out.returncode == 0 and not out.stdout.strip()


def child_env():
    """The environment for the checks: without git's variables (the worktree's checks see their own repo) and
    without the ones that change what pre-commit runs (SKIP leaves hooks out; magehand#110's review). PRE_COMMIT_HOME
    (where its tools are cached) stays. PLATFORM_CHECKS_RANGE is magehand's to set (run_pre_commit)."""
    return {k: v for k, v in os.environ.items()
            if k not in GIT_ENV and k not in ('SKIP', 'PLATFORM_CHECKS_RANGE')
            and not (k.startswith('PRE_COMMIT_') and k != 'PRE_COMMIT_HOME')}


def run_to(cmd, out, **kwargs):
    """subprocess.run with the child's output sent to `out` (a stream): straight through when it is a file, else
    captured and written (a test's StringIO). Returns the exit code."""
    try:
        out.fileno()
    except (AttributeError, OSError, ValueError):
        done = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **kwargs)  # nosec B603  # the caller's command as a list, no shell  # noqa: PLW1510
        out.write(done.stdout or '')
        return done.returncode
    return subprocess.run(cmd, stdout=out, **kwargs).returncode  # nosec B603  # the caller's command as a list, no shell  # noqa: PLW1510


@contextlib.contextmanager
def commit_checkout(top, sha):
    """A temporary worktree of commit `sha` (detached, removed afterwards), at its real path: macOS's temporary
    directory is behind a symlink (/var -> /private/var), and npm ci given the symlinked path of a repo's own
    .github/quality failed with "Missing: quality@ from lock file" (homelab-apps#561, verifying homelab-apps)."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='magehand-verify-')).resolve()
    path = tmp / 'src'
    out = subprocess.run(['git', '-C', str(top), 'worktree', 'add', '--detach', '--quiet', str(path), sha],  # nosec B603 B607  # git on PATH, no shell  # noqa: PLW1510
                         capture_output=True, text=True, env=child_env())
    if out.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        die(f'cannot check out {sha[:7]} to check it: {out.stderr.strip()[:200]}')
    try:
        yield path
    finally:
        # ast-grep-ignore: subprocess-result-discarded  # best effort: the directory is removed below either way
        subprocess.run(['git', '-C', str(top), 'worktree', 'remove', '--force', str(path)],  # nosec B603 B607  # git on PATH, no shell  # noqa: PLW1510
                       capture_output=True, env=child_env())
        shutil.rmtree(tmp, ignore_errors=True)


def run_pre_commit(pc, work, rng, only, out, commits=None):
    """pre-commit with the platform's config, then the repo's own (CI runs both), in `work`; True if all passed.
    `commits` (FROM..TO) is the range the secrets hook scans even when every file runs, as CI's
    PLATFORM_CHECKS_RANGE (magehand#114's review)."""
    env = child_env()
    if commits:
        env['PLATFORM_CHECKS_RANGE'] = commits
    configs = [PRE_COMMIT_CONFIG] + (['.pre-commit-config.yaml'] if (work / '.pre-commit-config.yaml').is_file() else [])
    ok = True
    for config in configs:
        if only and config != PRE_COMMIT_CONFIG:
            continue
        cmd = [str(pc), 'run', '--config', config, *([only] if only else []), *rng, '--color',
               'always' if out.isatty() else 'never']
        ok = run_to(cmd, out, cwd=work, env=env) == 0 and ok
    return ok


def cmd_verify(a):
    global APPS_DIR
    if a.apps_dir:
        APPS_DIR = a.apps_dir
    top = lab_checkout('verify', quiet=a.pre_push)
    refresh_workflow(top)
    if not a.pre_push:  # the push hook stays quiet
        note_project_file(top)
    targets = verify_targets(top, sys.stdin.read().splitlines() if a.pre_push else None, a.all)
    if not targets:
        if a.pre_push:
            sys.exit(0)  # a tag, a deleted branch or nothing new: nothing to check
    out = sys.stderr if a.json or a.pre_push else sys.stdout  # --json: the tools' output must not mix with the JSON
    results = []
    for sha, frm, to, ci_range, commits in targets:
        with commit_checkout(top, sha) as work:
            # Everything about the checks comes from the commit itself: the checks.yaml ref its workflows call, and
            # whether it has JS/TS for ESLint (magehand#110's review), not from the checkout you are in.
            # --apps-dir names the config itself: no ref to find (#136's review: an older checkout has no app.yaml).
            ref = None if APPS_DIR else checks_ref(work)
            own = own_quality(work, ref)
            with setup_lock():
                # --apps-dir names the config: no pin to look up (magehand#112's review).
                quality = own or quality_tree(None if APPS_DIR else quality_pin(ref or 'main'))
                ensure_eslint(quality, work)
                pc = pre_commit_bin(quality)
            (work / PLATFORM_LINK).symlink_to(quality, target_is_directory=True)
            # A repo with its own copy checks every file when the copy or its workflows change, as its CI does (a new
            # rule must hold for code the change didn't touch; magehand#112's review).
            everything = frm is None or (own is not None and git_out(
                ['diff', '--name-only', f'{frm}...{to}', '--', QUALITY_DIR, '.github/workflows'], work) != '')
            rng = ['--all-files'] if everything else ['--from-ref', frm, '--to-ref', to]
            ok = run_pre_commit(pc, work, rng, a.only, out, commits=commits)
            if ok and not a.only and is_app_checkout(work):
                # An app repo: the platform's rules too, strict as CI runs them (a rule whose tool is missing here
                # fails instead of being skipped, so a record means they all ran; magehand#110's review).
                ok = run_to([sys.executable, '-m', 'magehand', 'check', '--strict'], out, cwd=work,
                            env=child_env()) == 0
        # A record stands for "CI's checks pass on this commit": the CI range, every check, the config CI uses.
        recorded = bool(ok and ci_range and not a.only and not APPS_DIR and record_verified(top, sha))
        results.append({'commit': sha, 'ok': ok, 'recorded': recorded, 'ci_ref': ref, 'everything': everything,
                        'commits': commits})
    ok = all(r['ok'] for r in results)
    if a.pre_push:
        if not ok:
            print('magehand: push stopped: fix what the checks found, commit, and push again (`magehand verify` '
                  'shows the same; in an emergency `git push --no-verify`, and CI still checks the PR)', file=sys.stderr)
        sys.exit(0 if ok else 1)
    head = results[0]
    scope = 'every file' if head['everything'] else f'the files changed since {default_base(top)}'
    dirty = not clean_checkout(top)
    no_base = not head['commits']
    why_not = ('--only runs one check' if a.only else '--apps-dir is not what CI runs' if APPS_DIR else
               f'no merge base with {default_base(top)}, so the commits were not scanned for secrets (only the files)'
               if no_base else None)
    step = ('`magehand pr ready` once the PR\'s checks are green' if ok and head['recorded'] and not dirty else
            'commit your changes, then `magehand verify` again (it checks commits, not uncommitted edits)' if ok and dirty else
            f'`magehand verify` without {"--only" if a.only else "--apps-dir"} to record a pass'
            if ok and (a.only or APPS_DIR) else
            fetch_step(top) if ok and no_base else
            '`magehand verify` again' if ok else
            'fix what the checks found (each names its file and line), commit, then `magehand verify` again')
    if a.json:
        print(json.dumps({'ok': ok, 'checked': scope, 'commit': head['commit'], 'only': a.only,
                          'recorded': head['recorded'], 'ci_ref': head['ci_ref'], 'uncommitted': dirty, 'next': step}))
    else:
        print(f'checks {"passed" if ok else "FAILED"} on {head["commit"][:7]} ({scope}'
              f'{", " + a.only + " only" if a.only else ""})'
              + ('; recorded' if head['recorded'] else f'; not recorded: {why_not}' if ok and why_not else '')
              + ('; uncommitted changes are not checked' if dirty else ''))
        print(next_line(step))
    sys.exit(0 if ok else 1)


def hook_path(top):
    """The pre-push hook's path in this repo's own hooks directory, and core.hooksPath if one is set (then the
    hooks directory may be shared with other repos: magehand doesn't install there)."""
    custom = git_out(['config', '--get', 'core.hooksPath'], top)
    git_dir = git_out(['rev-parse', '--git-common-dir'], top) or '.git'
    git_dir = pathlib.Path(git_dir) if os.path.isabs(git_dir) else top / git_dir
    return git_dir / 'hooks' / 'pre-push', custom


def hook_state(path):
    """'missing', 'installed', 'outdated' (ours, older text) or 'other' (someone else's hook)."""
    if not path.is_file():
        return 'missing'
    text = path.read_text(errors='replace')
    if HOOK_MARK not in text:
        return 'other'
    return 'installed' if text == HOOK_SCRIPT else 'outdated'


SHARED_HOOKS = ('this repo runs its hooks from core.hooksPath ({}), which other repos may share: magehand installs '
                'nothing there; add `magehand verify --pre-push "$@"` to its pre-push hook')


def install_hook(top):
    """Write magehand's pre-push hook unless another hook is there; returns (state before, what happened)."""
    path, custom = hook_path(top)
    if custom:
        return 'shared', SHARED_HOOKS.format(custom)
    state = hook_state(path)
    if state == 'installed':
        return state, f'already installed ({path})'
    if state == 'other':
        return state, f"{path} is another tool's hook, left as it is: add `magehand verify --pre-push \"$@\"` to it"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(HOOK_SCRIPT)
    path.chmod(0o755)
    return state, f'{"updated" if state == "outdated" else "installed"} {path}'


def doctor_hook():
    """doctor's line for the pre-push hook (homelab#611) in one of the homelab's checkouts: (label, ok, fix), or
    None outside one."""
    top = checkout_top()
    repo = remote_repo(top) if top else None
    if repo is None:
        return None
    path, custom = hook_path(top)
    state = hook_state(path)
    return (f'{repo}: pre-push hook runs `magehand verify`', state == 'installed' and not custom,
            SHARED_HOOKS.format(custom) if custom else '`magehand hooks install`' if state != 'other' else
            "another tool's pre-push hook is there: add `magehand verify --pre-push \"$@\"` to it")


def cmd_hooks(a):
    top = lab_checkout('hooks')
    path, custom = hook_path(top)
    state = 'shared' if custom else hook_state(path)
    if a.hooks_action == 'install':
        before, what = install_hook(top)
        ok = before not in ('other', 'shared')
        step = ('push as usual: the hook checks what you push' if ok else
                'add that line to the hook, or remove it and run `magehand hooks install` again'
                if before == 'other' else 'add that line to the shared pre-push hook')
    elif a.hooks_action == 'remove':
        if state in ('installed', 'outdated'):
            path.unlink()
            what, ok, step = f'removed {path}', True, '`magehand hooks install` puts it back'
        else:
            what = ('no magehand hook to remove' + (f" ({path} is another tool's, left as it is)" if state == 'other' else
                                                     f' (hooks come from core.hooksPath {custom})' if custom else ''))
            ok, step = True, None
    else:
        ok = state == 'installed'
        what = {'installed': f'installed ({path})', 'missing': 'not installed',
                'outdated': f'installed, but older than this magehand ({path})',
                'other': f"{path} is another tool's hook (magehand's is not in it)",
                'shared': SHARED_HOOKS.format(custom)}[state]
        step = None if ok else ('`magehand hooks install`' if state in ('missing', 'outdated') else
                                'add `magehand verify --pre-push "$@"` to that pre-push hook')
    if a.json:
        print(json.dumps({'hook': str(path), 'state': 'shared' if custom else hook_state(path), 'ok': ok,
                          'result': what, 'next': step}))
    else:
        print(f'pre-push hook: {what}')
        print(next_line(step))
    sys.exit(0 if ok or a.hooks_action == 'status' else 1)  # status reports; --json carries ok

def claude_with_import(text):
    """CLAUDE.md's text with the platform rules' import added, or None when it already has it. A missing or
    empty file gets the template's two pointers."""
    if imports_workflow(text):
        return None
    if not (text or '').strip():
        return f'@AGENTS.md\n{WORKFLOW_IMPORT}\n'
    return text + ('' if text.endswith('\n') else '\n') + WORKFLOW_IMPORT + '\n'


def cmd_agents(a):
    path = pathlib.Path(a.code) / 'AGENTS.md'
    current, new, problem = agents_text(path)
    if problem:
        die(problem)
    changed = new != current
    # With the marker, the rules are .magehand/workflow.md: CLAUDE.md must import it (homelab#743).
    claude = pathlib.Path(a.code) / 'CLAUDE.md'
    claude_new = None
    if AGENTS_MARKER in split_agents(new)[0]:
        try:
            claude_new = claude_with_import(claude.read_text(errors='replace') if claude.is_file() else None)
        except OSError as error:
            die(f'cannot read {claude}: {error}')
    paths = [str(p) for p, c in ((path, changed), (claude, claude_new is not None)) if c]
    step = (('`magehand update-agents`' if a.check else f'review the diff (`git diff {" ".join(paths)}`) and commit it')
            if paths else None)
    if a.json:
        print(json.dumps({'path': str(path), 'changed': changed, 'written': changed and not a.check,
                          'claude': {'path': str(claude), 'changed': claude_new is not None,
                                     'written': claude_new is not None and not a.check}, 'next': step}))
    elif not paths:
        print(f'{path}: up to date', file=sys.stderr)
    elif a.check:
        print(f'{", ".join(paths)}: the platform rules are out of date; run `magehand update-agents`', file=sys.stderr)
    if not a.check:
        if changed:
            path.write_text(new)
            if not a.json:
                print(f'{path}: updated from {TEMPLATE_REPO}', file=sys.stderr)
        if claude_new is not None:
            claude.write_text(claude_new)
            if not a.json:
                print(f'{claude}: imports {WORKFLOW_FILE} now', file=sys.stderr)
    if not a.json:
        print(next_line(step))
    sys.exit(1 if paths and a.check else 0)


# --- the skill: when coding agents should ask the platform ------------------------

# --- the homelab-dev plugin: what coding agents load to build an app (homelab-apps plugins/homelab-dev) -------------
# One copy, in homelab-apps, for the owner's coding agents and the homelab builder (the owner, 2026-12-12: every app
# the same, and a change to the standard needs no PR in each app and no magehand release): the homelab-app skill, the
# dev-* disciplines and the app-* agents. Claude Code installs it with homelab-apps as a marketplace, auto-update on,
# so a merged change reaches the next session; homelab-apps raises the plugin's version with each change (its CI).
# Codex, Antigravity and opencode get the skills per checkout (`agents sync`, .agents/skills/). The builder in the agents' VM
# loads the plugin from its own checkout (--plugin-dir), so a managed copy of magehand installs neither the plugin nor
# its skills: the lab's reviewers and coding workers load no platform skills, their briefs are their rules
# (homelab#1422 step 6), and the VM's provision removes the copies an older magehand wrote there.
SKILL_NAME = 'homelab-app'
DEV_MARKETPLACE = 'homelab'
DEV_PLUGIN = 'homelab-dev'
DEV_PLUGIN_ID = f'{DEV_PLUGIN}@{DEV_MARKETPLACE}'
DEV_PLUGIN_PATH = f'plugins/{DEV_PLUGIN}'
OLD_SKILL_HEADING = '# Building a homelab app'   # the skill magehand 0.82 and older wrote as a file of its own


def claude_dir():
    return pathlib.Path(os.environ.get('CLAUDE_CONFIG_DIR') or HOME / '.claude')


def codex_dir():
    return pathlib.Path(os.environ.get('CODEX_HOME') or HOME / '.codex')


def skill_dirs():
    """Where magehand writes skills machine-wide: only on a managed copy (the agents' VM), Claude Code's skills folder
    and Codex's, if it is installed. A laptop gets every skill per checkout, from `agents sync` (homelab#1422): a
    machine-wide copy loads in every repo, the platform's and Designer projects' too."""
    if install_method() != 'managed':
        return []
    return [claude_dir() / 'skills', *((codex_dir() / 'skills',) if codex_dir().is_dir() else ())]


def machine_copies():
    """The folders an older magehand wrote machine-wide on a laptop (each carries its marker; a folder without it is
    someone else's and stays): the skills in Claude Code's and Codex's skills folders, Impeccable's sub-agents."""
    if install_method() == 'managed':
        return []
    found = []
    for base in (claude_dir() / 'skills', codex_dir() / 'skills', claude_dir() / 'agents'):
        found += [marker.parent for marker in sorted(base.glob(f'*/{DESIGN_MARKER}'))] if base.is_dir() else []
    return found


def remove_machine_copies():
    """Remove machine_copies(): `agents sync` writes them per checkout now. Returns the paths removed."""
    removed = []
    for path in machine_copies():
        shutil.rmtree(path, ignore_errors=True)
        removed.append(path)
    return removed


def run_claude(*args, cwd=None, timeout=300):
    """(exit code, the last JSON line or the output) of `claude plugin ARGS --json` (in `cwd`, for a project's
    plugins); (None, why) without Claude Code."""
    if not shutil.which('claude'):
        return None, 'Claude Code (`claude`) is not on PATH'
    try:
        out = subprocess.run(['claude', 'plugin', *args, '--json'], capture_output=True, text=True,  # nosec B603 B607  # claude on PATH, no shell  # noqa: PLW1510
                             timeout=timeout, stdin=subprocess.DEVNULL, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, str(error)
    found = {}
    lines = [line for line in out.stdout.splitlines() if line.strip()]
    for text in (out.stdout, lines[-1] if lines else ''):   # `list`: one JSON document; the others: the last line
        try:
            found = json.loads(text)
            break
        except ValueError:
            continue
    if isinstance(found, dict) and found.get('outcome', 'ok' if out.returncode == 0 else 'error') != 'ok':
        return 1, found.get('message') or out.stderr.strip()
    return out.returncode, found if isinstance(found, (dict, list)) and found else (out.stderr.strip() or out.stdout.strip())


def dev_plugin_version():
    """The homelab-dev plugin's version in Claude Code ('?' if it gives none), or None if it isn't installed."""
    code, found = run_claude('list')
    if code != 0 or not isinstance(found, list):
        return None
    return next((str(p.get('version') or '?') for p in found if isinstance(p, dict) and p.get('id') == DEV_PLUGIN_ID),
                None)


def dev_plugin_installed():
    return dev_plugin_version() is not None


def old_skill(folder):
    """Whether `folder` is the homelab-app skill an older magehand wrote (only SKILL.md, its heading): ours to remove."""
    skill = folder / 'SKILL.md'
    try:
        return (folder.is_dir() and not (folder / DESIGN_MARKER).exists() and skill.is_file()
                and [p.name for p in folder.iterdir()] == ['SKILL.md'] and OLD_SKILL_HEADING in skill.read_text())
    except (OSError, ValueError):   # unreadable or not UTF-8: not the file magehand wrote
        return False


def skill_installed():
    """Whether setup installed the skills here (upgrade refreshes them only then): the plugin, the copies (a managed
    copy's; on a laptop, an older magehand's, which the refresh removes), or the skill an older magehand wrote."""
    return (any(old_skill(base / SKILL_NAME) or (base / SKILL_NAME / DESIGN_MARKER).is_file() for base in skill_dirs())
            or old_skill(claude_dir() / 'skills' / SKILL_NAME) or bool(machine_copies()) or dev_plugin_installed())


def plugin_per_project():
    """On a laptop, homelab-dev loads only where a repo's .claude/settings.json turns it on (homelab#1422 step 5):
    a user-scope install an older setup made is turned off at user scope, never uninstalled, so its copy stays for
    the repos that enable it (a project's `true` beats the user's `false`; an uninstall would take the copy from
    them too). Returns (done, problem or None)."""
    code, users = user_installed({DEV_PLUGIN_ID})
    if code is None:
        return None, None   # no Claude Code: nothing machine-wide
    if code != 0:
        return None, f'`claude plugin list`: {users}'
    if users.get(DEV_PLUGIN_ID):
        code, found = run_claude('disable', DEV_PLUGIN_ID, '--scope', 'user', cwd=str(HOME))
        if code != 0 and not gone_already(found):
            return None, f'`claude plugin disable {DEV_PLUGIN_ID} --scope user`: {found}'
        print(f'turned {DEV_PLUGIN_ID} off machine-wide: it loads in the repos whose .claude/settings.json turns it '
              'on (`magehand agents sync`)', file=sys.stderr)
    old = claude_dir() / 'skills' / SKILL_NAME
    if old_skill(old):
        shutil.rmtree(old)   # the plugin's homelab-dev:homelab-app replaces it
    return f'Claude Code: {DEV_PLUGIN_ID} per repo, where its .claude/settings.json turns it on', None


def install_skill():
    """Install or refresh the homelab-dev plugin (Claude Code): [what is current]; a problem is a warning (stderr),
    never a failure. A managed copy (the agents' VM) does nothing: its builder loads the plugin itself, and its
    reviewers and coding workers load no platform skills (homelab#1422 step 6). On a laptop Codex gets them per
    checkout (`agents sync`), and the copies an older magehand left in its skills folder go."""
    done, problems = [], []
    if install_method() != 'managed':
        current, problem = plugin_per_project()
        if current:
            done.append(current)
        if problem:
            problems.append(problem)
        for path in remove_machine_copies():
            print(f'removed {path} (each repo gets its own now: `magehand agents sync`)', file=sys.stderr)
    for problem in problems:
        print(f'magehand: warning: the {DEV_PLUGIN} plugin: {problem}', file=sys.stderr)
    return done


# --- design skills: Impeccable and frontend-design for UI work (homelab#832) -------------------------------------
# Pinned here by sha256, one place to update (the owner, 2026-11-29): a release we didn't pin is never written, and
# no app repo commits a copy. A laptop gets them per app checkout, generated and kept out of Git (`agents sync`,
# homelab#1422 step 5); a managed copy (the agents' VM) machine-wide, as before. Impeccable's pinned launcher
# downloads its engine on first use and checks it against engine-checksums.txt inside the skill; an engine already
# on the machine (IMPECCABLE_BIN, ~/.impeccable/bin, PATH) it runs unhashed. Its project hooks (auto-running the
# detector after every edit) are not installed.
IMPECCABLE_VERSION = '4.12.0'
IMPECCABLE_ZIP = (f'https://github.com/pbakaus/impeccable/releases/download/skill-v{IMPECCABLE_VERSION}/universal.zip',
                  'b8bc3b6056ad6ebeebbb35cd7790a2328d5ad04bbcf7e45d1f45b593cb3a3b33')
FRONTEND_DESIGN = ('anthropics/claude-plugins-official', '30202c767cfaf325212b3921ab484f83adaec850',
                   'plugins/frontend-design/skills/frontend-design',
                   {'SKILL.md': 'd91970639e9f5c37682ac7ab60094d35f1c7c1f38d731bd56396563aee10c1d3',
                    'LICENSE.txt': '0d542e0c8804e39aa7f37eb00da5a762149dc682d7829451287e11b938e94594'})
DESIGN_MARKER = '.magehand-pin'   # in each folder magehand wrote: what it pinned, and that it may replace it
DESIGN_ZIP_MAX = 64 * 1024 * 1024


def design_pins():
    return {'impeccable': f'impeccable {IMPECCABLE_VERSION} {IMPECCABLE_ZIP[1]}',
            'frontend-design': f'frontend-design {FRONTEND_DESIGN[1]}'}


def fetch_pinned(url, sha256):
    """The bytes at `url` if their sha256 is `sha256`; anything else is an error, never written."""
    req = urllib.request.Request(url, headers={'User-Agent': 'magehand'})
    with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310  # a fixed https GitHub release URL
        data = resp.read(DESIGN_ZIP_MAX + 1)
    if len(data) > DESIGN_ZIP_MAX:
        raise ValueError(f'{url}: larger than {DESIGN_ZIP_MAX // 2**20} MiB')
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError(f'{url}: checksum mismatch (pinned {sha256[:12]}…); nothing written')
    return data


def zip_members(archive, prefix):
    """[(relative path, info)] of the files under `prefix` in the zip; a path that could leave it is an error."""
    found = []
    for info in archive.infolist():
        if not info.filename.startswith(prefix) or info.is_dir():
            continue
        rel = pathlib.PurePosixPath(info.filename[len(prefix):])
        if rel.is_absolute() or '..' in rel.parts or not rel.parts:
            raise ValueError(f'unsafe path in the archive: {info.filename!r}')
        found.append((rel, info))
    return found


def replace_dir(target, files, pin):
    """Write `files` ({relative path: (bytes, mode)}) as the folder `target`, via a sibling temp folder renamed into
    place, so a failure leaves the old one. A folder magehand didn't write (no marker) is left alone: False."""
    if target.exists() and not (target / DESIGN_MARKER).is_file():
        return False
    if (target / DESIGN_MARKER).is_file() and (target / DESIGN_MARKER).read_text().strip() == pin:
        return True   # already this pin
    target.parent.mkdir(parents=True, exist_ok=True)
    for stale in target.parent.glob(f'.{target.name}.*'):   # an interrupted earlier run's temp or old folder
        if stale.is_dir():
            shutil.rmtree(stale, ignore_errors=True)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix=f'.{target.name}.', dir=target.parent))
    try:
        for rel, (data, mode) in files.items():
            path = tmp / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o755 if mode & 0o111 else 0o644)
        (tmp / DESIGN_MARKER).write_text(pin + '\n')
        old = target.with_name(f'.{target.name}.old')
        if target.exists():
            target.rename(old)
        try:
            tmp.rename(target)
        except OSError:
            if old.exists():
                old.rename(target)   # the swap failed: the old folder is back
            raise
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return True


def impeccable_files(data, prefix):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {rel: (archive.read(info), info.external_attr >> 16) for rel, info in zip_members(archive, prefix)}


def install_design_skills():
    """Install or refresh the pinned design skills in every machine-wide skills folder (skill_dirs()) and
    Impeccable's sub-agents for Claude Code. Returns (written paths, problems); a problem never stops setup.
    A folder magehand didn't write is skipped before anything is downloaded."""
    written, problems, cache = [], [], {}
    pins = design_pins()

    def state(target, pin):
        """'current', 'foreign' (not magehand's: leave it), or 'write'."""
        marker = target / DESIGN_MARKER
        if marker.is_file():
            return 'current' if marker.read_text().strip() == pin else 'write'
        return 'foreign' if target.exists() else 'write'

    def impeccable_zip():
        if 'zip' not in cache:
            print(f'    downloading Impeccable {IMPECCABLE_VERSION} (about 20 MB, once)', file=sys.stderr)
            cache['zip'] = fetch_pinned(*IMPECCABLE_ZIP)
        return cache['zip']

    def install(target, pin, files_of, label):
        status = state(target, pin)
        if status == 'foreign':
            problems.append(f'{target}: not written by magehand; left as it is')
        if status != 'write':
            return status
        try:
            files = files_of()
            if not files:
                raise ValueError('nothing to install in the pinned release')
            replace_dir(target, files, pin)
            written.append(target)
            return 'current'
        except (OSError, ValueError, zipfile.BadZipFile, urllib.error.URLError) as error:
            problems.append(f'{label}: {error}')
            return 'failed'

    repo, ref, folder, hashes = FRONTEND_DESIGN

    def frontend_files():   # a public repo: GitHub's raw host, no token needed; each file checked against its pin
        return {pathlib.PurePosixPath(name): (fetch_pinned(
            f'https://raw.githubusercontent.com/{repo}/{ref}/{folder}/{name}', sha), 0o644) for name, sha in hashes.items()}

    claude_skill = None
    for base in skill_dirs():
        prefix = '.codex/skills/impeccable/' if base.parent == codex_dir() else '.claude/skills/impeccable/'
        result = install(base / 'impeccable', pins['impeccable'],
                         lambda prefix=prefix: impeccable_files(impeccable_zip(), prefix), f'impeccable {IMPECCABLE_VERSION}')
        if base.parent == claude_dir():
            claude_skill = result
        install(base / 'frontend-design', pins['frontend-design'], frontend_files, 'frontend-design')
    # Impeccable's sub-agents (critique, documenter, ...), only beside a Claude Code skill magehand keeps at the same
    # pin: never next to an Impeccable installed some other way, perhaps another version. Claude Code reads
    # ~/.claude/agents/ recursively, so they live in a folder of their own.
    if claude_skill == 'current':
        install(claude_dir() / 'agents' / 'impeccable', pins['impeccable'],
                lambda: impeccable_files(impeccable_zip(), '.claude/agents/'), 'impeccable agents')
    return written, problems

def report_design_skills():
    """Install the design skills and say what happened; a problem is a warning (stderr), never a failure."""
    written, problems = install_design_skills()
    for path in written:
        print(f'installed {path}')
    for problem in problems:
        print(f'magehand: warning: design skills: {problem}', file=sys.stderr)
    return not problems


def cmd_skill(a):
    if a.refresh:   # the session hook's, in the background: the plugin, quietly
        install_skill()
        return
    if a.install:
        for path in install_skill():
            print(f'ok: {path}')
        report_design_skills()
        return
    print(github_file(APPS_REPO, f'{DEV_PLUGIN_PATH}/skills/{SKILL_NAME}/SKILL.md'))


# --- agents sync: a checkout's coding-agent setup, by its kind (homelab#1422 step 4) ------------------------------
# What each coding agent gets in a checkout follows its kind (magehand.yaml): an app gets homelab-dev and the design
# skills, a Designer project homelab-designer. In this repo only, never machine-wide:
# - Codex, Antigravity and opencode read skills from the checkout's .agents/skills/: `agents sync` copies the kind's
#   skills there, kept out of Git through .git/info/exclude (this clone only: nothing to commit).
# - Claude Code loads the kind's plugin where the repo's committed .claude/settings.json enables it; sync installs
#   and updates it (Claude Code's own plugin auto-update is off in the desktop app). On a laptop nothing loads
#   machine-wide (#1422 step 5): an app's design skills are copied into .claude/skills/ (and Impeccable's agents
#   into .claude/agents/), out of Git as above. A skill the repo pins itself (skills-lock.json) is left to it.
# - An app's checkout also gets the workflow page (`magehand rules`).
# Committed files are never written: what is wrong in them is reported, with the fix. The file-by-file facts for
# each tool: docs/coding-agent-files.md.

PROFILES = {
    'app': {'plugin': DEV_PLUGIN, 'off': None, 'design': True, 'workflow': True},
    'designer': {'plugin': 'homelab-designer', 'off': DEV_PLUGIN, 'design': False, 'workflow': False},
    'basic': {'plugin': None, 'off': None, 'design': False, 'workflow': False},   # its own AGENTS.md and skills only
}
KIND_NAMES = {'app': 'an app', 'designer': 'a Designer project', 'basic': 'a basic project'}
AGENTS_SKILLS = '.agents/skills'
CLAUDE_SKILLS = '.claude/skills'   # an app's design skills for Claude Code (its homelab-dev comes from the plugin)
CLAUDE_AGENTS = '.claude/agents'   # Impeccable's sub-agents, in a folder of their own (Claude Code reads it recursively)
PLACE_NAMES = {AGENTS_SKILLS: 'Codex, Antigravity, opencode', CLAUDE_SKILLS: 'Claude Code', CLAUDE_AGENTS: 'Claude Code'}
LOCK_FILE = 'skills-lock.json'   # the `skills` CLI's (npx skills): a skill a repo pins itself is never ours to write
AGENTS_EXCLUDE = ('# magehand agents sync: the generated skills (homelab#1422)', '# end of magehand agents sync')
SYNC_HOURS = 6
MARKETPLACE_SOURCE = {'source': 'github', 'repo': APPS_REPO, 'sparsePaths': ['.claude-plugin', 'plugins']}


def plugin_id(plugin):
    return f'{plugin}@{DEV_MARKETPLACE}'


def sync_due(name, quiet):
    """Whether to ask the network about `name` now: always when asked by hand, else at most every SYNC_HOURS."""
    if not quiet:
        return True
    try:
        return time.time() - (CACHE / 'agents' / f'{name}.checked').stat().st_mtime >= SYNC_HOURS * 3600
    except OSError:
        return True


def mark_checked(name, failed=False):
    """Record that `name` was asked about now; a failed ask is asked again in an hour, not on every command."""
    stamp = CACHE / 'agents' / f'{name}.checked'
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()
    if failed:
        then = time.time() - max(SYNC_HOURS - 1, 0) * 3600
        os.utime(stamp, (then, then))


def cached_tree(key, pin, files_of):
    """{relative path: (bytes, mode)} of the folder cached as `key` at `pin`, fetched with files_of() when the cache
    holds another pin (or none). The cache is magehand's: CACHE/agents/KEY, with its marker."""
    target = CACHE / 'agents' / key
    marker = target / DESIGN_MARKER
    if not (marker.is_file() and marker.read_text().strip() == pin):
        files = files_of()
        if not files:
            raise ValueError(f'{key}: nothing to install')
        target.parent.mkdir(parents=True, exist_ok=True)
        replace_dir(target, files, pin)
    return {path.relative_to(target).as_posix(): (path.read_bytes(), path.stat().st_mode)
            for path in sorted(target.rglob('*')) if path.is_file() and path.name != DESIGN_MARKER}


def cached_pin(key):
    try:
        return (CACHE / 'agents' / key / DESIGN_MARKER).read_text().strip() or None
    except OSError:
        return None


def plugin_skills(plugin, quiet):
    """({skill: (files, pin)}, problem) of the plugin's skills on homelab-apps main: from the cache, asking GitHub
    for its version at most every SYNC_HOURS when quiet."""
    path = f'plugins/{plugin}'
    pin = cached_pin(plugin)
    if pin is None or sync_due(plugin, quiet):
        try:
            version = json.loads(github_file(APPS_REPO, f'{path}/.claude-plugin/plugin.json')).get('version')
            if not version:
                raise ValueError(f'{path}/.claude-plugin/plugin.json has no version')
            pin = f'{plugin} {version}'

            def files_of():   # github_dir answers [] on any failure: a skill without its SKILL.md is a failed read
                files, names = {}, github_dir(APPS_REPO, f'{path}/skills')
                if not names:
                    raise ValueError(f'{path}/skills: no skills listed')
                for name in names:
                    listed = github_dir(APPS_REPO, f'{path}/skills/{name}')
                    if 'SKILL.md' not in listed:
                        raise ValueError(f'{path}/skills/{name}: no SKILL.md listed')
                    for file in listed:
                        if file.endswith('.md'):   # what homelab-apps' check-plugins.py allows in a skill
                            files[f'{name}/{file}'] = (github_file(APPS_REPO, f'{path}/skills/{name}/{file}').encode(),
                                                       0o644)
                return files
            tree = cached_tree(plugin, pin, files_of)
            mark_checked(plugin)
        except (SystemExit, OSError, ValueError, AttributeError) as error:
            mark_checked(plugin, failed=True)
            if cached_pin(plugin) is None:
                return {}, f'cannot read {APPS_REPO} {path} ({error or "no GitHub access"})'
            pin, tree = cached_pin(plugin), cached_tree(plugin, cached_pin(plugin), dict)
    else:
        tree = cached_tree(plugin, pin, dict)
    skills = {}
    for rel, data in tree.items():
        name, _, file = rel.partition('/')
        skills.setdefault(name, ({}, pin))[0][file] = data
    return skills, None


def design_skill_files(place=AGENTS_SKILLS):
    """({folder: (files, pin)}, problems) of the pinned design skills (Impeccable, frontend-design) in the form the
    tools reading `place` take: Impeccable's release has a copy per tool (.agents/skills for Codex and the others,
    .claude/skills and .claude/agents for Claude Code). Downloaded once per pin, then cached."""
    pins, skills, problems = design_pins(), {}, []
    repo, ref, folder, hashes = FRONTEND_DESIGN
    data = {}

    def release():   # one download for every flavour a run needs
        if 'zip' not in data:
            data['zip'] = fetch_pinned(*IMPECCABLE_ZIP)
        return data['zip']
    frontend = (lambda: {name: (fetch_pinned(f'https://raw.githubusercontent.com/{repo}/{ref}/{folder}/{name}', sha),
                                0o644) for name, sha in hashes.items()})
    sources = {
        AGENTS_SKILLS: {'impeccable': ('design/impeccable', lambda: impeccable_files(release(), '.agents/skills/impeccable/')),
                        'frontend-design': ('design/frontend-design', frontend)},
        CLAUDE_SKILLS: {'impeccable': ('design-claude/impeccable',
                                       lambda: impeccable_files(release(), '.claude/skills/impeccable/')),
                        'frontend-design': ('design/frontend-design', frontend)},
        CLAUDE_AGENTS: {'impeccable': ('design-claude/impeccable-agents',
                                       lambda: impeccable_files(release(), '.claude/agents/'))},
    }[place]
    for name, (key, files_of) in sources.items():
        pin = pins[name]
        try:
            skills[name] = (cached_tree(key, pin, files_of), pin)
        except (OSError, ValueError, zipfile.BadZipFile, urllib.error.URLError) as error:
            problems.append(f'{name}: {error}')
    return skills, problems


def exclude_skills(top, places):
    """Keep each generated folder out of Git: one block in the clone's info/exclude, rewritten to list exactly the
    folders in `places` ({place: [names]}; a repo's own files there stay tracked)."""
    found = git_out(['rev-parse', '--git-path', 'info/exclude'], top)
    if not found:
        raise OSError('not a git checkout')
    path = pathlib.Path(found) if os.path.isabs(found) else pathlib.Path(top) / found
    lines = path.read_text(errors='replace').splitlines() if path.is_file() else []
    start, end = AGENTS_EXCLUDE
    if start in lines and end in lines[lines.index(start):]:
        first = lines.index(start)
        last = first + lines[first:].index(end)
        lines = lines[:first] + lines[last + 1:]
    # A copy in progress (replace_dir's .NAME.* folders) is covered too, so an interrupted run leaves nothing to commit.
    block = [f'/{place}/{name}/' for place, names in sorted(places.items()) if names
             for name in ['.*', *sorted(names)]]
    block = [start, *block, end] if block else []
    if not path.is_file() and not block:
        return
    text = '\n'.join(lines + block) + ('\n' if lines or block else '')
    if not path.is_file() or path.read_text(errors='replace') != text:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def outside(base):
    """Whether a place's folder (or its parent) is a link: it points outside the checkout, never written through."""
    return base.parent.is_symlink() or base.is_symlink()


def sync_skill_folders(top, skills, write, remove=True, place=AGENTS_SKILLS):
    """Bring the checkout's `place` folder to `skills` ({name: (files, pin)}): {'written', 'current', 'removed',
    'stale', 'foreign'} lists of names. A folder magehand didn't write is never touched ('foreign'); one it wrote
    for a skill no longer in the kind is removed. With write=False nothing changes: 'stale' lists what would.
    The caller keeps them out of Git (sync_places)."""
    base = pathlib.Path(top) / place
    found = {key: [] for key in ('written', 'current', 'removed', 'stale', 'foreign')}
    if outside(base):
        found['foreign'] = sorted(skills)
        return found
    for name, (files, pin) in sorted(skills.items()):
        target = base / name
        marker = target / DESIGN_MARKER
        if target.exists() and not marker.is_file():
            found['foreign'].append(name)
        elif marker.is_file() and marker.read_text().strip() == pin:
            found['current'].append(name)
        elif not write:
            found['stale'].append(name)
        else:
            replace_dir(target, files, pin)
            found['written'].append(name)
    for marker in sorted(base.glob(f'*/{DESIGN_MARKER}')) if base.is_dir() and remove else []:
        if marker.parent.name not in skills:
            if write:
                shutil.rmtree(marker.parent, ignore_errors=True)
                found['removed'].append(marker.parent.name)
            else:
                found['stale'].append(marker.parent.name)
    if write and base.is_dir() and not any(base.iterdir()):
        base.rmdir()
        with contextlib.suppress(OSError):
            base.parent.rmdir()   # .agents/ (or .claude/) only if nothing else is in it
    return found


def locked_skills(top):
    """The skills the repo pins itself in skills-lock.json (the `skills` CLI's): magehand writes none of them."""
    try:
        data = json.loads((pathlib.Path(top) / LOCK_FILE).read_text())
        return set(data.get('skills') or {}) if isinstance(data, dict) else set()
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def sync_places(top, places, write, remove):
    """sync_skill_folders for each place ({place: skills}), with one info/exclude block for them all, written
    before any copy (so a folder being written never shows as untracked) and again after. {place: found}."""
    top = pathlib.Path(top)

    def ours(place, skills, foreign=()):
        base = top / place
        return [] if outside(base) else [name for name in skills if name not in foreign and (
            (base / name / DESIGN_MARKER).is_file() or not (base / name).exists())]
    if write:
        exclude_skills(top, {place: ours(place, skills) for place, skills in places.items()})
    found = {place: sync_skill_folders(top, skills, write, remove, place) for place, skills in places.items()}
    if write:
        exclude_skills(top, {place: ours(place, skills, found[place]['foreign']) for place, skills in places.items()})
    return found


def project_settings_problems(top, profile):
    """(enabled, problems): whether the repo's committed .claude/settings.json enables the kind's plugin, and what is
    wrong in it for this kind (it is fixed in a PR, never by sync)."""
    if not profile['plugin']:   # a basic project: no platform plugin, nothing of the platform's in its settings
        return False, []
    path = pathlib.Path(top) / '.claude' / 'settings.json'
    rel, mine = '.claude/settings.json', plugin_id(profile['plugin'])
    try:
        data = json.loads(path.read_text()) if path.is_file() else {}
        if not isinstance(data, dict):
            raise ValueError('not a JSON object')
    except (OSError, ValueError) as error:
        return False, [f'{rel}: not read ({error})']
    plugins = data.get('enabledPlugins') if isinstance(data.get('enabledPlugins'), dict) else {}
    enabled = plugins.get(mine) is True
    problems = []
    if enabled:
        market = (data.get('extraKnownMarketplaces') or {}).get(DEV_MARKETPLACE)
        if not isinstance(market, dict) or market.get('source') != MARKETPLACE_SOURCE:
            problems.append(f'{rel}: declares the {DEV_MARKETPLACE} marketplace unlike magehand '
                            f'(extraKnownMarketplaces.{DEV_MARKETPLACE}.source must be {json.dumps(MARKETPLACE_SOURCE)})')
        if profile['off'] and plugins.get(plugin_id(profile['off'])) is not False:
            problems.append(f'{rel}: doesn\'t turn {plugin_id(profile["off"])} off (enabledPlugins: false), so this '
                            "machine's install loads it here too")
    else:   # nothing machine-wide gives a checkout its kind's plugin (homelab#1422 step 5)
        template = 'designer-project-template' if profile['off'] else 'homelab-app-template'
        problems.append(f'{rel}: doesn\'t enable {mine}, so Claude Code loads none of its skills here; add '
                        f'{template}\'s .claude/settings.json in a PR')
    return enabled, problems


def user_installed(plugin_ids):
    """(code, {id: enabled} of the user-scope installs among `plugin_ids`, or the error). Whether one is turned on
    is read from Claude Code's user settings, not from `list`: inside a repo that turns it on, `list` reports it on."""
    code, listed = run_claude('list', cwd=str(HOME))
    if code != 0 or not isinstance(listed, list):
        return code, listed
    try:
        enabled = json.loads((claude_dir() / 'settings.json').read_text()).get('enabledPlugins') or {}
    except (OSError, ValueError, AttributeError):
        enabled = {}
    return code, {p.get('id'): enabled.get(p.get('id')) is not False for p in listed
                  if isinstance(p, dict) and p.get('scope') == 'user' and p.get('id') in plugin_ids}


def gone_already(found):
    """Whether a `claude plugin` answer says the step had nothing to do (it exits 1 for that)."""
    text = json.dumps(found) if isinstance(found, (dict, list)) else str(found)
    return 'already_in_goal_state' in text or 'alreadyInGoalState' in text or 'already disabled' in text


def sync_claude_plugin(top, plugin, quiet):
    """Make the repo's plugin load here and update it (at most every SYNC_HOURS when quiet): one install per
    machine, at user scope and turned off there, which every repo whose .claude/settings.json turns it on loads (a
    project's `true` beats the user's `false`) and no other repo does. A project-scope install would load in that
    one folder only: Claude Code keys it by path, so a second clone or a moved checkout would find "not installed"
    while `list` still shows it. (what happened, problem); nothing without Claude Code."""
    mine = plugin_id(plugin)
    if not shutil.which('claude') or not sync_due(mine, quiet):
        return None, None
    wait = 60 if quiet else 300

    def claude(*args):
        return run_claude(*args, cwd=top, timeout=wait)
    code, found = claude('marketplace', 'update', DEV_MARKETPLACE)
    if code != 0:   # never added on this machine: as setup adds it
        code, found = claude('marketplace', 'add', APPS_REPO, '--sparse', '.claude-plugin', 'plugins')
        if code != 0:
            mark_checked(mine, failed=True)
            return None, f'`claude plugin marketplace add {APPS_REPO}`: {found}'
    code, users = user_installed({mine})
    if code != 0:
        mark_checked(mine, failed=True)
        return None, f'`claude plugin list`: {users}'
    have = mine in users
    steps = [('update', mine)] if have else [('install', mine, '--scope', 'user')]
    if not have or users[mine]:
        steps.append(('disable', mine, '--scope', 'user'))   # on only where a repo turns it on
    for step in steps:
        code, found = run_claude(*step, cwd=str(HOME), timeout=wait)
        if code != 0 and not (step[0] == 'disable' and gone_already(found)):
            mark_checked(mine, failed=True)
            return None, f'`claude plugin {" ".join(step)}`: {found}'
        if step[0] in ('update', 'install'):
            outcome = found
    found = outcome
    mark_checked(mine)
    if not have:
        return f'installed {mine}', None
    if isinstance(found, dict) and found.get('updateOutcome') not in (None, 'up_to_date'):
        return f'updated {mine} to {found.get("newVersion")} (a new session loads it)', None
    return f'{mine} up to date', None


def sync_agents(top, write=True, quiet=False, workflow=True):
    """The checkout's coding-agent setup brought to its kind. A dict: kind, skills (sync_skill_folders's lists),
    workflow (its state; not with workflow=False, when the caller refreshed it), claude (what happened), problems;
    kind None outside a managed checkout. One run at a time on a machine (the cache and a checkout's folders are
    shared): a quiet run skips while another holds the lock, one by hand waits for it."""
    CACHE.mkdir(parents=True, exist_ok=True)
    with open(CACHE / 'agents.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if quiet else 0))
        except BlockingIOError:
            return {'kind': project_kind(top)[0], 'skills': {}, 'claude_files': {}, 'workflow': None, 'claude': None,
                    'problems': [], 'notes': ['another sync is running']}
        try:
            return sync_agents_locked(pathlib.Path(top), write, quiet, workflow)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def sync_agents_locked(top, write, quiet, workflow):
    kind, why = project_kind(top)
    result = {'kind': kind, 'skills': {}, 'claude_files': {}, 'workflow': None, 'claude': None, 'problems': [],
              'notes': []}
    if kind is None:
        if why and why not in ('declared', 'inferred'):
            result['problems'].append(why)
        return result
    profile = PROFILES[kind]
    problems = result['problems']
    skills, problem = plugin_skills(profile['plugin'], quiet) if profile['plugin'] else ({}, None)
    if problem:
        problems.append(problem)
    places, failed = {AGENTS_SKILLS: skills}, []
    if profile['design']:   # Claude Code's homelab-dev is the plugin; its design skills are copies, as the others'
        for place in (AGENTS_SKILLS, CLAUDE_SKILLS, CLAUDE_AGENTS):
            design, missed = design_skill_files(place)
            places.setdefault(place, {}).update(design)
            failed += [m for m in missed if m not in failed]
        problems += failed
    own = top / CLAUDE_SKILLS / 'impeccable'
    if CLAUDE_AGENTS in places and own.exists() and not (own / DESIGN_MARKER).is_file():
        places[CLAUDE_AGENTS].pop('impeccable', None)   # its sub-agents only beside the Impeccable magehand pinned
    locked = locked_skills(top)
    if locked:   # pinned by the repo itself (skills-lock.json): its own tool writes them
        places = {place: {k: v for k, v in found.items() if k not in locked} for place, found in places.items()}
        result['notes'].append(f'{LOCK_FILE} pins {", ".join(sorted(locked))}: the repo\'s own, not written by magehand')
    # Remove only what a clean read of every source no longer lists: never because GitHub was unreachable.
    found = sync_places(top, places, write, remove=not problem and not failed)
    result['skills'] = found.pop(AGENTS_SKILLS)
    result['claude_files'] = found
    for place, done in [(AGENTS_SKILLS, result['skills']), *found.items()]:
        if done['foreign']:   # the repo's own (or another tool's, like `npx skills`): a note, not a problem
            result['notes'].append(f'{place}/: {", ".join(done["foreign"])} not written by magehand (the repo\'s own '
                                   'or another tool\'s); left as they are')
    if profile['workflow'] and workflow:
        result['workflow'], problem = sync_workflow(top, write=write)
        if problem:
            problems.append(problem)
    enabled, failed = project_settings_problems(top, profile)
    problems += failed
    if enabled and write and not failed:   # a wrong settings file is fixed in a PR first: an install could edit it
        settings = top / '.claude' / 'settings.json'
        before = settings.read_bytes()
        result['claude'], problem = sync_claude_plugin(top, profile['plugin'], quiet)
        if settings.read_bytes() != before:   # Claude Code rewrote the committed file: put it back
            settings.write_bytes(before)
        if problem:
            problems.append(problem)
    return result


def refresh_agents(root=None):
    """For the commands agents run anyway (status, check, verify, new) and the session hook: `agents sync`, quietly.
    One stderr line when it changed something; never fails the command."""
    top = checkout_top(root)
    # Not the VM (its agents are the platform's: MANAGED_REFUSALS), nor CI, whose agents are none and whose home is
    # wiped after every job (it would download the design skills each time).
    if not top or install_method() == 'managed' or os.environ.get('CI'):
        return
    try:
        result = sync_agents(top, quiet=True, workflow=False)
    except Exception:  # noqa: BLE001  # a quiet refresh never breaks the command it rides on
        return
    places = {AGENTS_SKILLS: result['skills'], **result.get('claude_files', {})}
    what = [f'{place}/ {verb}: {", ".join(done[key])}' for place, done in places.items()
            for key, verb in (('written', 'wrote'), ('removed', 'removed')) if done.get(key)]
    if what or (result['claude'] or '').startswith(('installed', 'updated')):
        if (result['claude'] or '').startswith(('installed', 'updated')):
            what.append(f'Claude Code: {result["claude"]}')
        print(f'magehand: the coding agents\' setup refreshed ({"; ".join(what)})', file=sys.stderr)


def cmd_agents_sync(a):
    refuse_if_managed('agents')
    top = checkout_top(a.code)
    if not top:
        usage('agents', 'run it in a git checkout of an app or a Designer project')
    result = sync_agents(top, write=not a.check, quiet=a.quiet)
    kind = result['kind']
    places = {AGENTS_SKILLS: result['skills'], **result.get('claude_files', {})}
    behind = any(done.get('stale') for done in places.values()) or result['workflow'] in ('missing', 'stale')
    step = None
    if result['problems']:
        step = 'fix what it lists (a committed file in a PR), then `magehand agents sync` again'
    elif behind:
        step = '`magehand agents sync`'
    if a.json:
        print(json.dumps({'path': str(top), **result, 'next': step}))
    elif not a.quiet:
        if kind is None and not result['problems']:
            print(f'{top}: no {PROJECT_FILE}, so nothing to set up (`magehand init --kind app|designer|basic` says '
                  'what it is, in a PR)', file=sys.stderr)
        else:
            if kind:
                print(f'{top}: {KIND_NAMES[kind]}', file=sys.stderr)
            for place, done in places.items():
                for key, label in (('written', 'written'), ('removed', 'removed'), ('stale', 'out of date'),
                                   ('current', 'up to date')):
                    if done.get(key):
                        print(f'  {place}/ ({PLACE_NAMES[place]}) {label}: {", ".join(done[key])}', file=sys.stderr)
            if result['workflow']:
                print(f'  {WORKFLOW_FILE}: {WORKFLOW_STATES[result["workflow"]]}', file=sys.stderr)
            if result['claude']:
                print(f'  Claude Code: {result["claude"]}', file=sys.stderr)
            for note in result.get('notes', []):
                print(f'  note: {note}', file=sys.stderr)
            for problem in result['problems']:
                print(f'  problem: {problem}', file=sys.stderr)
        print(next_line(step))
    sys.exit(1 if result['problems'] or (a.check and behind) else 0)


# --- init: an existing repo says what kind of project it is (homelab#1422 step 7) ----------------------------------
# `new` makes a repo from its kind's template; `init` brings an existing one to the same shape, through a PR only:
# magehand.yaml, AGENTS.md's platform part above the repo's own rules, CLAUDE.md's imports, .claude/settings.json's
# plugin and .gitignore's entries, each merged into what the repo has. The commit is built from origin's default
# branch with git's plumbing and a private index (never the checkout, its branch or its files: a Git LFS repo's
# assets are never fetched), pushed as its own branch, and opened as a draft PR after a preview. A `basic` project
# (homelab#1422, the owner, 2026-12-19: a repo that is neither yet, such as a game) gets only magehand.yaml and
# CLAUDE.md's import of its own AGENTS.md: no platform plugin, no platform rules. The GitHub side of an app (the bot,
# rulesets, checks) stays `new`'s: init names it in the steps left.
KIND_TEMPLATES = {'app': TEMPLATE_REPO, 'designer': DESIGNER_TEMPLATE, 'basic': None}
OWN_HEADINGS = {'app': APP_HEADING, 'designer': '## This repo'}
INIT_BRANCH = 'magehand-init'
INIT_FILES = (PROJECT_FILE, 'AGENTS.md', 'CLAUDE.md', '.claude/settings.json', '.gitignore', BUILD_WORKFLOW)
FENCE = re.compile(r'^\s*(```|~~~)')


def split_at(text, heading):
    """(platform part, own part) of an AGENTS.md split at `heading`'s line; (text, None) without one."""
    m = re.search(rf'^{re.escape(heading)}[ \t]*\r?$', text, re.MULTILINE)
    return (text[:m.start()], text[m.start():]) if m else (text, None)


def as_own_part(text, heading):
    """A repo's own AGENTS.md as the part under `heading`: its leading `# title` dropped (the platform part has the
    file's title) and every other heading one level down, outside code blocks."""
    lines, out, fence = [], [], None
    for line in text.strip('\n').splitlines():   # the repo's own copy of the heading goes, with the blank line after it
        if line.rstrip() == heading:
            lines.append(None)
        elif not (lines and lines[-1] is None and not line.strip()):
            lines.append(line)
    lines = [line for line in lines if line is not None]
    if lines and re.match(r'^# \S', lines[0]):
        lines = lines[1:]
        while lines and not lines[0].strip():
            lines = lines[1:]
    for line in lines:
        opener = FENCE.match(line)
        if opener and fence in (None, opener.group(1)):
            fence = None if fence else opener.group(1)
        out.append('#' + line if not fence and re.match(r'^#{1,5} \S', line) else line)
    while out and not out[0].strip():
        out = out[1:]
    return f'{heading}\n\n' + '\n'.join(out) + '\n'


def init_agents(current, kind, template):
    """(the AGENTS.md text the kind wants, problem): its template's platform part above the repo's own rules (kept
    whole under the kind's heading); the repo's own file, untouched, for a basic project."""
    if kind == 'basic':
        return current, None
    heading = OWN_HEADINGS[kind]
    platform, own = split_at(template or '', heading)
    if own is None:
        return current, f'{KIND_TEMPLATES[kind]} AGENTS.md has no "{heading}" heading; tell the owner'
    if not (current or '').strip():
        return template, None
    above, mine = split_at(current, heading)
    title = (template.strip().splitlines() or [''])[0]
    # The split is the template's only when what is above the heading came from a template: otherwise the heading
    # is one of the repo's own, and everything in the file is the repo's.
    if mine is None or not (above.lstrip().startswith(title) or AGENTS_MARKER in above):
        mine = as_own_part(current, heading)
    return platform + mine, None


def init_claude(current, kind, agents):
    """The CLAUDE.md text with the kind's imports at the top (`@AGENTS.md`, and an app's workflow), the rest kept;
    `agents`: whether the repo will have an AGENTS.md."""
    want = (['@AGENTS.md'] if agents else []) + ([WORKFLOW_IMPORT] if kind == 'app' else [])
    have, fence = set(), None
    for line in (current or '').splitlines():
        opener = FENCE.match(line)
        if opener and fence in (None, opener.group(1)):
            fence = None if fence else opener.group(1)
        elif not fence:
            have.add(re.sub(r'^@\./', '@', line.strip()))
    missing = [line for line in want if line not in have]
    if not missing:
        return current
    if not (current or '').strip():
        return '\n'.join(want) + '\n'
    return '\n'.join(missing) + '\n\n' + current


def init_settings(current, kind):
    """(the .claude/settings.json text the kind wants, problem): the homelab marketplace as magehand declares it and
    the kind's plugin on (a Designer project's homelab-dev off), merged into the repo's own settings."""
    profile = PROFILES[kind]
    if not profile['plugin']:
        return current, None
    if current is None and kind == 'app':
        return APP_SETTINGS_TEXT, None
    try:
        data = json.loads(current) if current else {}
        if not isinstance(data, dict):
            raise ValueError('not a JSON object')
    except ValueError as error:
        return current, f".claude/settings.json: not read ({error}); add {KIND_TEMPLATES[kind]}'s entries by hand"
    before = json.loads(json.dumps(data))
    for key in ('extraKnownMarketplaces', 'enabledPlugins'):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    data['extraKnownMarketplaces'][DEV_MARKETPLACE] = {'source': MARKETPLACE_SOURCE, 'autoUpdate': True}
    data['enabledPlugins'][plugin_id(profile['plugin'])] = True
    if profile['off']:
        data['enabledPlugins'][plugin_id(profile['off'])] = False
    return (current if data == before else json.dumps(data, indent=2, ensure_ascii=False) + '\n'), None


def init_gitignore(current, template, source, ignores_tracked):
    """(.gitignore with the template's entries it lacks, the entries left out): an entry that, with the exceptions
    (`!…`) right after it, would ignore a file the repo tracks (`ignores_tracked([patterns])`) is left out, with them."""
    if not template:
        return current, []
    def same(entry):   # /node_modules, node_modules/ and node_modules: one entry for this purpose
        return entry.strip().strip('/')
    have = {same(line) for line in (current or '').splitlines()}
    groups = []
    for line in template.splitlines():
        entry = line.strip()
        if not entry or entry.startswith('#'):
            continue
        if entry.startswith('!') and groups:
            groups[-1].append(entry)
        else:
            groups.append([entry])
    added, skipped = [], []
    for group in groups:
        if ignores_tracked(group):
            skipped += group
        else:
            added += [entry for entry in group if same(entry) not in have]
    if not added:
        return current, skipped
    head = (current or '') + ('\n' if current and not current.endswith('\n') else '')
    return head + ('\n' if head else '') + f'# From {source} (magehand init)\n' + '\n'.join(added) + '\n', skipped


class Plumbing:
    """git in a checkout, on a private index: reads origin's default branch and builds a commit on it, touching
    neither the checkout's files, its index nor its branch. Git LFS never smudges (cat-file and hash-object only)."""

    def __init__(self, top):
        self.top = pathlib.Path(top)
        self.index = pathlib.Path(tempfile.mkdtemp(prefix='magehand-init.')) / 'index'
        self.env = {**os.environ, 'GIT_INDEX_FILE': str(self.index), 'GIT_LFS_SKIP_SMUDGE': '1'}

    def git(self, *args, stdin=None, check=True):
        """(exit status, stdout as text) of `git ARGS` here; a failure raises RuntimeError unless check is off."""
        out = subprocess.run(['git', '-C', str(self.top), *args], capture_output=True, input=stdin,  # nosec B603 B607  # git on PATH, no shell
                             env=self.env, check=False)
        if check and out.returncode != 0:
            raise RuntimeError(f"git {' '.join(args[:2])}: {out.stderr.decode(errors='replace').strip() or 'failed'}")
        return out.returncode, out.stdout.decode(errors='replace')

    def base(self):
        """(default branch, its commit on origin), fetched now."""
        _, head = self.git('ls-remote', '--symref', 'origin', 'HEAD')
        m = re.search(r'^ref: refs/heads/(\S+)\tHEAD', head, re.MULTILINE)
        if not m:
            raise RuntimeError("origin's default branch: not found (`git ls-remote --symref origin HEAD`)")
        branch = m.group(1)
        self.git('fetch', '-q', '--no-tags', 'origin', f'refs/heads/{branch}')
        commit = self.git('rev-parse', 'FETCH_HEAD^{commit}')[1].strip()
        self.git('read-tree', commit)
        return branch, commit

    def read(self, commit, path):
        """The file's text at `commit`, or None when there is none; a file that isn't UTF-8 raises
        UnicodeDecodeError (never rewritten with replacement characters)."""
        out = subprocess.run(['git', '-C', str(self.top), 'cat-file', 'blob', f'{commit}:{path}'],  # nosec B603 B607  # git on PATH, no shell
                             capture_output=True, env=self.env, check=False)
        return out.stdout.decode() if out.returncode == 0 else None

    def is_link(self, commit, path):
        """Whether `path`, or a folder above it, is a symbolic link at `commit`."""
        parts = path.split('/')
        for i in range(1, len(parts) + 1):
            mode = self.git('ls-tree', commit, '--', '/'.join(parts[:i]), check=False)[1].split(' ', 1)[0]
            if mode == '120000':
                return True
        return False

    def listed(self, commit, folder):
        """The names directly in `folder` at `commit` ([] when there is none)."""
        code, text = self.git('ls-tree', '--name-only', f'{commit}:{folder}', check=False)
        return text.split() if code == 0 else []

    def ignores_tracked(self, patterns):
        excludes = [f'--exclude={pattern}' for pattern in patterns]
        return bool(self.git('ls-files', '--cached', '--ignored', *excludes, check=False)[1].strip())

    def commit(self, base, files, message):
        for path, text in files.items():
            # --no-filters: the checkout's own .gitattributes (maybe not origin's) never changes the bytes
            blob = self.git('hash-object', '-w', '--stdin', '--no-filters', stdin=text.encode())[1].strip()
            self.git('update-index', '--add', '--cacheinfo', f'100644,{blob},{path}')
        tree = self.git('write-tree')[1].strip()
        return self.git('commit-tree', tree, '-p', base, '-m', message)[1].strip()

    def close(self):
        shutil.rmtree(self.index.parent, ignore_errors=True)


def init_conflicts(listed, kind):
    """(the repo's own skills that share a name with one the kind brings, problem): Codex and the other agents read
    only the repo's copy of such a skill (sync leaves it), and Claude Code loads both."""
    profile, names = PROFILES[kind], set()
    problem = None
    if profile['plugin']:
        skills, problem = plugin_skills(profile['plugin'], quiet=False)
        names |= set(skills)
    if profile['design']:
        names |= {'impeccable', 'frontend-design'}
    found = sorted(f'{place}/{name}' for place in (AGENTS_SKILLS, CLAUDE_SKILLS) for name in listed(place)
                   if name in names)
    return found, (f"the repo's own skills were not compared with the kind's ({problem})" if problem else None)


def init_steps(kind, repo, has):
    """What is left after the PR merges, for the kind: `has(path)` says whether the repo has a file."""
    steps = []
    if kind == 'app':
        steps.append(f'run:   magehand new {repo.split("/", 1)[1]}   # checks the GitHub side (the bot, rulesets, '
                     'checks) and sets up what is missing')
        if not has(f'{DEPLOY}/app.yaml'):
            steps.append(f'write: {DEPLOY}/app.yaml and the app\'s deployment   guide: magehand guide search new app')
    elif kind == 'designer' and not has(DESIGNER_FILE):
        steps.append(f"write: if the repo keeps the Designer's files, {DESIGNER_FILE} (from {DESIGNER_TEMPLATE}), "
                     'naming its assets folder; a repo that only makes or finds work in the Designer needs none')
    elif kind == 'basic' and not has('AGENTS.md'):
        steps.append('write: if Codex, Antigravity or opencode work here too, AGENTS.md with the rules they should '
                     'follow (they read only it), imported at the top of CLAUDE.md (`@AGENTS.md`)')
    if PROFILES[kind]['plugin']:
        steps.append('run:   magehand agents sync   # in each checkout, once the PR is merged')
    return steps


def init_plan(top, kind, git):
    """What init would change: {repo, kind, base, branch, files: {path: (old, new)}, conflicts, skipped, problems,
    steps}."""
    repo = origin_repo(top)
    branch, base = git.base()
    def read(path):
        return git.read(base, path)
    problems = []
    declared = read(PROJECT_FILE)
    if declared is not None:
        was = project_text_kind(declared)
        if was not in PROJECT_KINDS:
            die(f'{PROJECT_FILE} on {branch}: {was}; fix it in a PR first')
        if was != kind:
            die(f'{repo} is already {KIND_NAMES[was]} ({PROJECT_FILE} on {branch} says `kind: {was}`): another kind '
                'is a change you make by hand, in a PR')
    elif declared is None:   # the kind magehand already infers from the repo's files (project_kind) must agree
        has = {path: read(path) is not None for path in (f'{DEPLOY}/app.yaml', 'ui-check.yaml', DESIGNER_FILE)}
        inferred = ('app' if has[f'{DEPLOY}/app.yaml'] or has['ui-check.yaml'] else
                    'designer' if has[DESIGNER_FILE] else None)
        if inferred and inferred != kind:
            why = DESIGNER_FILE if inferred == 'designer' else f'{DEPLOY}/app.yaml or ui-check.yaml'
            die(f'{repo} has {why}, so magehand already treats it as {KIND_NAMES[inferred]}: run it with '
                f'--kind {inferred}, or remove that first in a PR')
    template = KIND_TEMPLATES[kind]
    tfile = (lambda path: github_file(template, path, required=False)) if template else (lambda path: None)
    old, kept, crlf = {}, set(), set()
    for path in INIT_FILES:
        if git.is_link(base, path):
            problems.append(f'{path} is a symbolic link: left as it is (set it up by hand)')
            kept.add(path)
            continue
        try:
            text = read(path)
        except UnicodeDecodeError:
            problems.append(f'{path} is not UTF-8: left as it is (set it up by hand)')
            kept.add(path)
            continue
        if text is not None and '\r\n' in text:   # worked on with \n, written back with the file's own \r\n
            crlf.add(path)
            text = text.replace('\r\n', '\n')
        old[path] = text
    old.update({path: None for path in kept})
    new = dict(old)
    new[PROJECT_FILE] = declared if declared is not None else PROJECT_TEXT[kind]
    new['AGENTS.md'], problem = init_agents(old['AGENTS.md'], kind, tfile('AGENTS.md') if template else None)
    problems += [problem] if problem else []
    new['CLAUDE.md'] = init_claude(old['CLAUDE.md'], kind, agents=bool((new['AGENTS.md'] or '').strip()))
    if kind == 'app' and old[BUILD_WORKFLOW] is None:   # its checks, and what `new` looks for before it repairs
        new[BUILD_WORKFLOW] = tfile(BUILD_WORKFLOW)
        if new[BUILD_WORKFLOW] is None:
            problems.append(f'{TEMPLATE_REPO} {BUILD_WORKFLOW}: not read; add it by hand')
    new['.claude/settings.json'], problem = init_settings(old['.claude/settings.json'], kind)
    problems += [problem] if problem else []
    ignore = tfile('.gitignore') if template else None
    if template and ignore is None:
        problems.append(f'{template} .gitignore: not read; its entries are not added')
    new['.gitignore'], skipped = init_gitignore(old['.gitignore'], ignore, template, git.ignores_tracked)
    conflicts, problem = init_conflicts(lambda folder: git.listed(base, folder), kind)
    problems += [problem] if problem else []
    new.update({path: old[path] for path in kept})
    if kept & {'AGENTS.md'} and 'CLAUDE.md' not in kept:   # its import is right only if AGENTS.md is set up
        new['CLAUDE.md'] = old['CLAUDE.md']
    files = {}
    for path in INIT_FILES:
        if new[path] is None or new[path] == old[path] or path in kept:
            continue
        back = (lambda text: text.replace('\n', '\r\n')) if path in crlf else (lambda text: text)
        files[path] = (None if old[path] is None else back(old[path]), back(new[path]))
    steps = init_steps(kind, repo, lambda path: read(path) is not None)
    return {'repo': repo, 'kind': kind, 'branch': branch, 'base': base, 'files': files, 'conflicts': conflicts,
            'skipped': skipped, 'problems': problems, 'steps': steps}


def init_diff(files):
    """The preview: each file's unified diff."""
    out = []
    for path, (old, new) in files.items():
        out += difflib.unified_diff((old or '').splitlines(keepends=True), new.splitlines(keepends=True),
                                    f'a/{path}' if old is not None else '/dev/null', f'b/{path}')
    return ''.join(line if line.endswith('\n') else line + '\n' for line in out)


def init_body(plan):
    """The PR's description."""
    lines = [f'`magehand init --kind {plan["kind"]}`: this repo says it is {KIND_NAMES[plan["kind"]]}, so magehand '
             'and the coding agents set it up as one.', '', '**What changes:**']
    lines += [f'- `{path}`: {"new" if old is None else "updated"}' for path, (old, _) in plan['files'].items()]
    if plan['conflicts']:
        lines += ['', "**The repo's own skills with the name of one the kind brings** (left as they are: rename or "
                  'remove each, or keep it on purpose):'] + [f'- `{c}`' for c in plan['conflicts']]
    if plan['skipped']:
        lines += ['', '**.gitignore entries left out** (each would ignore files this repo tracks):'] + \
                 [f'- `{s}`' for s in plan['skipped']]
    if plan['problems']:
        lines += ['', '**Not done here** (set up by hand, in this PR or after it):'] + [f'- {p}' for p in plan['problems']]
    if plan['steps']:
        lines += ['', '**After the merge:**'] + [f'- {step_text(s)}' for s in plan['steps']]
    return '\n'.join(lines) + '\n'


def cmd_init(a):
    refuse_if_managed('init')
    if a.json and not (a.yes or a.dry_run):
        usage('init', '--json needs --dry-run (the preview) or --yes (open the PR): it never asks')
    top = checkout_top(a.code)
    if not top:
        usage('init', 'run it in a git checkout of the repo')
    repo = origin_repo(top)
    if not repo or repo.split('/')[0].lower() != OWNER.lower():
        die(f"{top}: its origin is not one of {OWNER}'s GitHub repos, so there is no PR to open")
    git = Plumbing(top)
    try:
        try:
            plan = init_plan(top, a.kind, git)
        except RuntimeError as error:
            die(str(error))
        files = plan['files']
        step = None
        if not files:
            step = plan['steps'][0] if plan['steps'] else None
        elif a.dry_run:
            step = f'`magehand init --kind {a.kind}` to open the PR'
        if not a.json:
            print(f'{repo}: {KIND_NAMES[a.kind]}, from {plan["branch"]} ({plan["base"][:7]})', file=sys.stderr)
            if not files:
                print('  nothing to change: it is set up for its kind', file=sys.stderr)
            else:
                sys.stderr.write(init_diff(files))
            for c in plan['conflicts']:
                print(f"  conflict: {c} is the repo's own, and the kind brings a skill of that name (left as it is)",
                      file=sys.stderr)
            for s in plan['skipped']:
                print(f'  .gitignore: `{s}` left out (it would ignore files the repo tracks)', file=sys.stderr)
            for p in plan['problems']:
                print(f'  problem: {p}', file=sys.stderr)
        pr = None
        if files and not a.dry_run:
            if not a.yes:
                if not sys.stdin.isatty():
                    die('not a terminal: the preview above is what the PR would hold; run it again with --yes to '
                        'open it, or --dry-run to only preview')
                if input(f'\nOpen a draft PR on {repo} with these changes? [y/N] ').strip().lower() not in ('y', 'yes'):
                    die('cancelled; nothing was pushed')
            try:
                if git.git('ls-remote', 'origin', f'refs/heads/{INIT_BRANCH}')[1].strip():
                    die(f'{repo} already has a {INIT_BRANCH} branch (an earlier init\'s PR?): `gh pr list -R {repo} '
                        f'--head {INIT_BRANCH}`; delete the branch once that PR is closed, then run it again')
                commit = git.commit(plan['base'], {path: new for path, (_, new) in files.items()},
                                    f'Say what kind of project this is: {a.kind} (magehand init)')
                # No hooks: the commit is init's few text files on origin's own branch (no Git LFS object, nothing
                # for `magehand verify` to judge), and a pre-push hook would check the checkout instead.
                git.git('push', '-q', '--no-verify', 'origin', f'{commit}:refs/heads/{INIT_BRANCH}')
            except RuntimeError as error:
                die(f'{error}; nothing was opened')
            code, out, err = gh_cli('pr', 'create', '-R', repo, '--draft', '--base', plan['branch'], '--head',
                                    INIT_BRANCH, '--title', f'Say what kind of project this is: {a.kind}',
                                    '--body-file', '-', stdin=init_body(plan))
            if code != 0:
                die(f'pushed {INIT_BRANCH}, but gh could not open the PR: {err}; open it from that branch')
            pr = out.strip().splitlines()[-1] if out.strip() else None
            number = pr.rstrip('/').rsplit('/', 1)[-1] if pr else None
            step = (f'`magehand pr ready {number}` once its checks are green' if a.kind == 'app' and number else
                    f'review the PR ({pr}) and merge it')
            if not a.json:
                print(f'{repo}: opened {pr}', file=sys.stderr)
        if a.json:
            print(json.dumps({'repo': repo, 'kind': a.kind, 'base': plan['base'], 'files': sorted(files),
                              'conflicts': plan['conflicts'], 'skipped': plan['skipped'], 'problems': plan['problems'],
                              'steps': [step_text(s) for s in plan['steps']], 'pr': pr, 'next': step}))
        else:
            if plan['steps'] and files:
                print('after the merge:', file=sys.stderr)
                for s in plan['steps']:
                    print(f'  {s}', file=sys.stderr)
            print(next_line(step))
    finally:
        git.close()


# --- pre-approved commands: one list, for Claude Code and Codex ------------------------
# `setup` installs it (never `skill --install`, which the agents' VM runs): Codex reads every
# $CODEX_HOME/rules/*.rules, and Claude Code loads a plugin from its skills directory with no install step,
# whose PreToolUse hook applies the same list. A command the list doesn't name prompts as before; forbidden
# beats allow in both. Not a boundary (main's ruleset is: only the owner's approval merges), only fewer prompts.
APPROVALS = (
    (('magehand', ('status', 'app', 'check', 'doctor', 'guide', 'version', 'help')), 'allow',
     "magehand's read-only commands"),
    (('magehand', 'job', 'ls'), 'allow', "lists the app's scheduled jobs"),
    (('magehand', 'pr', 'ready'), 'allow', "readies a green PR and requests the homelab bot's review (the PR routine)"),
    (('magehand', 'pr', 'watch'), 'allow', 'follows a PR until its review or merge (reads only)'),
    (('gh', 'pr', ('view', 'checks', 'list', 'diff', 'status')), 'allow', 'reads PRs'),
    (('gh', 'run', ('view', 'list', 'watch')), 'allow', 'reads CI runs'),
    (('gh', 'issue', ('view', 'list')), 'allow', 'reads issues'),
    (('gh', 'repo', 'view'), 'allow', 'reads a repo'),
    (('cd',), 'allow', 'changes directory (so `cd app && magehand check` needs no prompt)'),
    (('gh', 'pr', 'merge'), 'forbidden', 'the owner merges'),
    (('gh', 'release', ('create', 'edit', 'delete', 'upload')), 'forbidden',
     'releases go through `magehand release`, which checks first'),
    (('gh', 'repo', 'delete'), 'forbidden', 'the owner deletes repos'),
    (('git', 'push', '--tags'), 'forbidden', 'the owner tags releases'),
    (('git', 'push', 'origin', '--tags'), 'forbidden', 'the owner tags releases'),
)
APPROVALS_PLUGIN = 'magehand-approvals'
CODEX_RULES = 'magehand.rules'
GENERATED = 'Written by `magehand setup` from its approvals list; `magehand upgrade` rewrites it. Remove: magehand setup --undo'

# The Claude Code session hook: at the start of a session, tells the agent when magehand is out of date (its
# commands' output isn't a terminal, so the update notice alone may never be seen), and refreshes the homelab-dev
# plugin in the background at most every REFRESH_HOURS: Claude Code's own plugin auto-update is off wherever
# DISABLE_AUTOUPDATER is set, as the desktop app sets it. A new version loads in the next session. Stdlib only;
# quiet on any error.
SESSION_HOOK = '''\
# {generated}
import json
import os
import pathlib
import subprocess
import sys
import time

REFRESH_HOURS = 6


def checkout(cwd):
    """The top of the git checkout holding `cwd`, or None."""
    for d in [cwd, *cwd.parents]:
        if (d / '.git').exists():
            return d
    return None


def uses_magehand(top):
    """True in a checkout whose AGENTS.md or CLAUDE.md names magehand (app repos and the platform's). A Designer
    project's don't: it gets none of the app skills' refresh, only its own kind's setup (sync)."""
    return any('magehand' in (top / n).read_text(errors='replace') for n in ('AGENTS.md', 'CLAUDE.md')
               if (top / n).is_file())


def refresh():
    """`magehand skill --refresh` in the background, detached, unless one started in the last REFRESH_HOURS."""
    stamp = pathlib.Path(os.environ.get('XDG_CACHE_HOME') or pathlib.Path.home() / '.cache') / 'magehand' / 'dev-plugin-refresh'
    try:
        if time.time() - stamp.stat().st_mtime < REFRESH_HOURS * 3600:
            return
    except OSError:
        pass
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        subprocess.Popen({magehand} + ['skill', '--refresh'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def managed(top):
    """An app's or a Designer project's checkout: what `agents sync` sets up (it decides the rest itself)."""
    return any((top / name).is_file() for name in ('magehand.yaml', 'designer.yaml', 'ui-check.yaml',
                                                   'deploy/app.yaml'))


def sync(top):
    """`magehand agents sync --quiet` for this checkout, in the background, detached: each coding agent's setup for
    its kind (homelab#1422). It asks the network at most every 6 hours itself; a change loads in the next session."""
    try:
        subprocess.Popen({magehand} + ['agents', 'sync', '--quiet', '--code', str(top)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def ask(args):
    """magehand's --json answer to `args` (a dict), or {{}} on any failure."""
    try:
        out = subprocess.run({magehand} + args, capture_output=True, text=True, timeout=8)
        found = json.loads(out.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {{}}
    return found if isinstance(found, dict) else {{}}


try:
    top = checkout(pathlib.Path(json.load(sys.stdin).get('cwd') or '.'))
    if not top:
        sys.exit(0)
    if managed(top):
        sync(top)
    if not uses_magehand(top):
        sys.exit(0)
except (OSError, ValueError, AttributeError):
    sys.exit(0)
refresh()
said = []
found = ask(['version', '--json'])
if found.get('newer'):
    said.append('magehand ' + str(found.get('latest')) + ' is out; this machine has ' + str(found.get('version')) +
                '. Tell the user before any platform work: `magehand upgrade` updates it, and with it the '
                'pre-approved commands.')
# An app's checkout: the agents' rules (.magehand/workflow.md), which CLAUDE.md imports. This session has already
# loaded whatever was there, so a refresh reaches the next session; this one is told to read the page now.
project = ''
try:
    project = (top / 'magehand.yaml').read_text(errors='replace')
except OSError:
    pass
declared = [line.split(':', 1)[1].split('#')[0].strip().strip(chr(34) + chr(39)) for line in project.splitlines()
            if line.startswith('kind:')]
if declared[:1] == ['app'] or (not declared and ((top / 'ui-check.yaml').is_file()
                                                 or (top / 'deploy' / 'app.yaml').is_file())):
    rules = ask(['rules', '--json', '--code', str(top)])
    if rules.get('imported') and rules.get('state') in ('written', 'updated'):
        said.append("The platform's working rules for agents (.magehand/workflow.md) were " +
                    ('missing' if rules.get('state') == 'written' else 'out of date') + ' when this session '
                    'started, so what you loaded from CLAUDE.md lacks them. magehand has now refreshed the file. '
                    'Read them now with `magehand guide workflow`, before any work in this repo.')
if said:
    print(json.dumps({{'hookSpecificOutput': {{'hookEventName': 'SessionStart', 'additionalContext': ' '.join(said)}}}}))
'''

# The Claude Code hook: stdlib only (it runs before every Bash call), the list baked in as JSON.
APPROVE_HOOK = '''\
# {generated}
import json
import re
import shlex
import sys

RULES = json.loads({rules!r})
SEPARATOR = set(';&|')


def matches(words, pattern):
    return len(words) >= len(pattern) and all(w == p or (isinstance(p, list) and w in p)
                                              for w, p in zip(words, pattern))


def decide(command):
    """('deny', why) when any part is forbidden; ('allow', why) when the command is a chain of plain
    commands (no redirect, substitution, subshell or assignment) and the list allows every part; else None."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|')
        lexer.whitespace_split = True
        lexer.commenters = ''  # bash starts a comment only at a word's start: `x#;rm` is two commands
        tokens = list(lexer)
    except ValueError:
        return None
    parts, current = [], []
    for token in tokens:
        if token and set(token) <= SEPARATOR:
            parts.append(current)
            current = []
        else:
            current.append(token)
    parts = [part for part in parts + [current] if part]
    allowed = []
    for part in parts:
        hits = [(decision, why) for pattern, decision, why in RULES if matches(part, pattern)]
        for decision, why in hits:
            if decision == 'forbidden':
                return 'deny', why
        allowed.append(next((why for decision, why in hits if decision == 'allow'), None))
    # Only characters with no meaning to bash beyond words, quotes and the separators: no redirect, substitution,
    # subshell, glob, comment, escape or newline; and no assignment (`FOO=1 cmd`).
    plain = (re.fullmatch(r'[A-Za-z0-9_ ./:@%+,=\\x27"&|;-]*', command)
             and not re.search(r'(^|[\\s;&|])[A-Za-z_][A-Za-z0-9_]*=', command))
    if plain and parts and all(allowed):
        return 'allow', allowed[-1]
    return None


def main():
    event = json.load(sys.stdin)
    command = (event.get('tool_input') or {{}}).get('command')
    found = decide(command) if event.get('tool_name') == 'Bash' and isinstance(command, str) else None
    if found:
        print(json.dumps({{'hookSpecificOutput': {{'hookEventName': 'PreToolUse', 'permissionDecision': found[0],
                                                  'permissionDecisionReason': 'magehand: ' + found[1]}}}}))


if __name__ == '__main__':
    main()
'''


def approval_rules():
    """APPROVALS as JSON-able lists (alternatives as lists), for both harnesses."""
    return [[[list(word) if isinstance(word, tuple) else word for word in pattern], decision, why]
            for pattern, decision, why in APPROVALS]


def codex_rules_text():
    lines = [f'# {GENERATED}']
    for pattern, decision, why in approval_rules():
        lines.append(f'prefix_rule(pattern = {json.dumps(pattern)}, decision = "{decision}", '
                     f'justification = {json.dumps(why)})')
    return '\n'.join(lines) + '\n'


def approvals_installed():
    """Whether setup installed the approvals here, for either harness (refresh rewrites them only then)."""
    return (claude_dir() / 'skills' / APPROVALS_PLUGIN).is_dir() or (codex_dir() / 'rules' / CODEX_RULES).is_file()


def approvals_missing():
    """The harnesses on this machine that lack their part of the approvals: Claude Code always applies, Codex
    when it is installed. Each is checked on its own: a Claude plugin says nothing about Codex's rules."""
    missing = [] if (claude_dir() / 'skills' / APPROVALS_PLUGIN).is_dir() else ['Claude Code']
    if codex_dir().is_dir() and not (codex_dir() / 'rules' / CODEX_RULES).is_file():
        missing.append('Codex')
    return missing


def rejected_rules_step(problem):
    return f'Codex rejected magehand\'s rules ({problem}): update Codex (`codex --version`), then `magehand setup`'


def codex_rules_problem(path):
    """Why Codex rejects the rules file at `path`, or None (also None when the codex CLI isn't on PATH)."""
    if not shutil.which('codex'):
        return None
    try:
        out = subprocess.run(['codex', 'execpolicy', 'check', f'--rules={path}', '--', 'magehand', 'status'],  # nosec B603 B607  # codex on PATH, no shell; it only checks the file  # noqa: PLW1510
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f'codex execpolicy check failed ({error})'
    try:
        decision = json.loads(out.stdout).get('decision') if out.returncode == 0 else None
    except ValueError:
        decision = None
    return None if decision == 'allow' else (out.stderr.strip() or out.stdout.strip() or 'codex rejected it')[:300]


def install_approvals():
    """Writes the approvals for Claude Code and (if installed) Codex; returns [(path, problem or None)]."""
    results = []
    plugin = claude_dir() / 'skills' / APPROVALS_PLUGIN
    (plugin / '.claude-plugin').mkdir(parents=True, exist_ok=True)
    (plugin / 'hooks').mkdir(exist_ok=True)
    (plugin / '.claude-plugin' / 'plugin.json').write_text(json.dumps({
        'name': APPROVALS_PLUGIN, 'version': installed_version() or '0.0.0', 'author': {'name': 'magehand'},
        'license': 'MIT', 'homepage': f'https://github.com/{MAGEHAND_REPO}',
        'description': "magehand's pre-approved commands: read-only magehand and gh run without a prompt; "
                       'merges, releases and tag pushes are refused. A new session hears when magehand is out of '
                       'date. ' + GENERATED}, indent=2) + '\n')
    (plugin / 'hooks' / 'approve.py').write_text(APPROVE_HOOK.format(generated=GENERATED,
                                                                     rules=json.dumps(approval_rules())))
    # uv's and pipx's own Python stays put across upgrades; any other (a uvx run, a venv) may not: python3. -I keeps
    # the user's PYTHONPATH and the project's files out of the hook that decides what runs.
    python = shlex.quote(sys.executable) if install_method() in ('uv', 'pipx') else '/usr/bin/env python3'
    command = f'{python} -I "${{CLAUDE_PLUGIN_ROOT}}/hooks/approve.py"'
    # This install's own magehand (uv and pipx keep it put), else the one on PATH.
    exe = pathlib.Path(sys.executable).with_name('magehand')
    magehand = [str(exe)] if install_method() in ('uv', 'pipx') and exe.is_file() else ['magehand']
    (plugin / 'hooks' / 'session.py').write_text(SESSION_HOOK.format(generated=GENERATED, magehand=json.dumps(magehand)))
    session = f'{python} -I "${{CLAUDE_PLUGIN_ROOT}}/hooks/session.py"'
    (plugin / 'hooks' / 'hooks.json').write_text(json.dumps({'hooks': {
        'PreToolUse': [{'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': command, 'timeout': 10}]}],
        'SessionStart': [{'matcher': 'startup', 'hooks': [{'type': 'command', 'command': session, 'timeout': 20}]}]}},
        indent=2) + '\n')
    results.append((plugin, None))
    if codex_dir().is_dir():
        rules = codex_dir() / 'rules' / CODEX_RULES
        rules.parent.mkdir(parents=True, exist_ok=True)
        # Checked outside rules/ (Codex reads every file there), then moved in: a rules file Codex can't load
        # would break Codex itself, so a rejected one never replaces the file there.
        draft = codex_dir() / f'{CODEX_RULES}.new'
        draft.write_text(codex_rules_text())
        problem = codex_rules_problem(draft)
        if problem:
            draft.unlink()
        else:
            os.replace(draft, rules)
        results.append((rules, problem))
    return results


def remove_approvals():
    """Removes what install_approvals wrote; returns the paths removed."""
    removed = []
    plugin = claude_dir() / 'skills' / APPROVALS_PLUGIN
    if plugin.is_dir():
        shutil.rmtree(plugin)
        removed.append(plugin)
    rules = codex_dir() / 'rules' / CODEX_RULES
    if rules.is_file():
        rules.unlink()
        removed.append(rules)
    return removed


# --- setup: once per machine ---------------------------------------------------------

def lab_address(host):
    try:
        return socket.gethostbyname(host)
    except OSError:
        return None


def dns_answer(server, host):
    """What `server` answers for `host` (A record), or None. Uses dig (macOS)."""
    if not shutil.which('dig'):
        return None
    out = subprocess.run(['dig', '+short', '+time=3', '+tries=1', f'@{server}', host],  # nosec B603 B607  # dig on PATH, no shell  # noqa: PLW1510
                         capture_output=True, text=True)
    lines = [line for line in out.stdout.split() if line and line[0].isdigit()]
    return lines[0] if out.returncode == 0 and lines else None


def lab_health():
    """OpenBao's health answer: 200 when it serves, another HTTP status when it answered but can't serve (503
    sealed, 501 not initialized), None when nothing answered (DNS, the network, Local Network privacy)."""
    try:
        return urllib.request.urlopen(f'{OPENBAO}/v1/sys/health', timeout=5).status  # nosec B310  # the lab's own address (OPENBAO)
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return None


def reachable():
    """Whether anything answers at OpenBao's address, healthy or not: DNS and the network work."""
    return lab_health() is not None


def unhealthy(status):
    """What an answer other than 200 means. Nothing on this machine fixes it, so it never points at setup or DNS."""
    state = {503: 'sealed', 501: 'not initialized'}.get(status, 'not serving')
    return f'OpenBao answered HTTP {status} ({state}): the homelab needs it fixed, not this machine'


def local_network_blocked(error=None):
    """Whether macOS Local Network privacy keeps this Python off the homelab: a Mac, "No route to host" from
    here (`error`, the failed request's, or a new request's), and Apple's own curl (exempt from the permission)
    gets an answer from the same URL."""
    if sys.platform != 'darwin':
        return False
    if error is None:
        try:
            urllib.request.urlopen(f'{OPENBAO}/v1/sys/health', timeout=5)  # nosec B310  # the lab's own address (OPENBAO)
            return False
        except urllib.error.HTTPError:  # it answered
            return False
        except OSError as failed:
            error = failed
    if getattr(getattr(error, 'reason', error), 'errno', None) != errno.EHOSTUNREACH:  # urlopen wraps it
        return False
    curl = subprocess.run(['/usr/bin/curl', '-sS', '-o', '/dev/null', '--max-time', '5',  # nosec B603  # curl by its full path, fixed arguments  # noqa: PLW1510
                           f'{OPENBAO}/v1/sys/health'], capture_output=True)
    return curl.returncode == 0


def sudo_write_resolver(server):
    """/etc/resolver/<lab domain>: macOS asks `server` for *.lab names only."""
    print(f'Pointing *.{LAB} lookups (only those) at {server}; macOS asks for your password once.')
    subprocess.run(['sudo', 'mkdir', '-p', str(RESOLVER.parent)], check=True)  # nosec B603 B607  # sudo on PATH, a fixed command, no shell
    subprocess.run(['sudo', 'tee', str(RESOLVER)], input=f'nameserver {server}\n', text=True,  # nosec B603 B607  # sudo on PATH, a fixed command, no shell
                   stdout=subprocess.DEVNULL, check=True)
    # ast-grep-ignore: subprocess-result-discarded  # best effort: mDNSResponder re-reads resolvers on its own
    subprocess.run(['sudo', 'killall', '-HUP', 'mDNSResponder'], check=False)  # nosec B603 B607  # sudo on PATH, a fixed command, no shell


def cmd_setup(a):
    host = urllib.parse.urlparse(OPENBAO).hostname
    if a.undo:
        if RESOLVER.exists():
            subprocess.run(['sudo', 'rm', '-f', str(RESOLVER)], check=True)  # nosec B603 B607  # sudo on PATH, a fixed command, no shell
            print(f'removed {RESOLVER}')
        for path in remove_approvals():
            print(f'removed {path}')
        print(next_line(None))
        return
    if a.refresh:
        return setup_refresh(host)
    print('1/6 GitHub')
    try:
        github_token()
        print('    ok')
    except SystemExit:
        die('sign in to GitHub first: `gh auth login`, then run `magehand setup` again')
    print('2/6 container runtime (only for local postgres/redis blocks and run --container)')
    configured = configured_runtime()
    found = detect_runtimes()
    for line in runtime_lines(found, configured, choose_runtime(configured, found)):
        print('  ' + line)
    print(f'    Supported: {SUPPORTED}. Change: magehand runtime docker|podman|none')
    print(f'3/6 the homelab network (*.{LAB})')
    if reachable():
        print(f'    ok: {host} -> {lab_address(host)}')
    elif sys.platform != 'darwin':
        die(f'{host} is not reachable and only macOS is set up automatically')
    elif local_network_blocked():  # DNS and the network are fine: --dns would change nothing
        print(f'    {host} resolves to {lab_address(host)}, the homelab, but {LOCAL_NETWORK}.')
        die(f'{LOCAL_NETWORK_PERMISSION}; then `magehand setup` again')
    else:
        current = lab_address(host)
        print(f'    {host} resolves to {current or "nothing"} here, which is not the homelab.')
        if not a.dns and not sys.stdin.isatty():  # prompt only in a terminal
            die(f'{host} does not resolve to the homelab here: run `magehand setup --dns ADDRESS` '
                '(the homelab\'s DNS, your home gateway)')
        server = a.dns or input('    Homelab DNS address (your home gateway, e.g. 192.168.1.1): ').strip()
        answer = dns_answer(server, host)
        if not answer or answer.startswith('127.'):
            die(f'{server} did not answer for {host} with a homelab address ({answer or "no answer"}); '
                'is it the right address, and can this Mac reach it right now?')
        sudo_write_resolver(server)
        for _ in range(10):
            if reachable():
                break
            time.sleep(1)
        else:
            die(f'{host} now resolves via {server} but https still fails; is this Mac on a network that reaches it?')
        print(f'    ok: {host} -> {lab_address(host)} (undo: magehand setup --undo)')
    unfinished = []  # steps that can fail without stopping setup: said at the end, with how to fix them
    print('4/6 sign in')
    status = lab_health()
    if status not in (200, None):
        print(f'    not signed in: {unhealthy(status)}')
        unfinished.append(f'sign-in: {unhealthy(status)}; run `magehand setup` again once it is back')
    elif signin_left() is not None:
        print('    ok (already signed in)')
    else:
        cmd_login(None)
    print(f'5/6 the coding agents\' skills: per repo, never machine-wide ({DEV_PLUGIN} and the design skills in each '
          'app checkout, from `magehand agents sync`, which a new Claude Code session there runs)')
    for path in install_skill():
        print(f'    ok: {path}')
    report_design_skills()
    print('6/6 pre-approved commands for Claude Code and Codex (read-only magehand and gh; merges, releases '
          'and tag pushes refused)')
    rejected = None
    for path, problem in install_approvals():
        print(f'    not installed: {path}: {problem}' if problem else f'    ok: {path}')
        rejected = rejected or problem
    if rejected:
        unfinished.append('Codex: ' + rejected_rules_step(rejected))
    if unfinished:
        die('setup is done except for ' + '; and '.join(unfinished))
    print('Done: this machine is set up.')
    print(next_line('in an app repo, `magehand status` (or `magehand new REPO` to start one)'))


def skills_state():
    """What refreshing the skills can change, so a refresh says only what it changed: the homelab-dev plugin's
    version in Claude Code, and the pin of each skill folder magehand copied (Codex's; a managed copy's)."""
    state = {} if install_method() == 'managed' else {f'Claude Code: {DEV_PLUGIN_ID}': dev_plugin_version()}
    for base in skill_dirs():
        for marker in sorted(base.glob(f'*/{DESIGN_MARKER}')):
            with contextlib.suppress(OSError, ValueError):
                state[str(marker.parent)] = marker.read_text().strip()
    return state


def approvals_state():
    """The bytes of every file the approvals are written to, so a refresh says only whether it changed them."""
    plugin = claude_dir() / 'skills' / APPROVALS_PLUGIN
    files = sorted(p for p in plugin.rglob('*') if p.is_file()) if plugin.is_dir() else []
    files.append(codex_dir() / 'rules' / CODEX_RULES)
    state = {}
    for path in files:
        with contextlib.suppress(OSError):
            state[str(path)] = path.read_bytes()
    return state


def setup_behind():
    """Whether this machine's approvals were written by another magehand version than the installed one (installed
    some other way than `upgrade`, or an upgrade whose refresh failed): `upgrade` refreshes them then even when
    there is no new version. The approvals' plugin.json carries the version that wrote it."""
    plugin = claude_dir() / 'skills' / APPROVALS_PLUGIN / '.claude-plugin' / 'plugin.json'
    try:
        return json.loads(plugin.read_text()).get('version') != installed_version()
    except (OSError, ValueError, AttributeError):
        return False


def setup_refresh(host):
    """`setup --refresh`, which `upgrade` runs from the new version: rewrite the skill and the approvals where
    setup installed them, check what can break without asking anything, and say whether setup is needed. It
    says only what changed: a refresh that finds everything current prints none of it."""
    if skill_installed():
        before = skills_state()
        install_skill()
        after = skills_state()
        for what, now in after.items():
            if now != before.get(what):
                print(f'refreshed {what}' + (f' ({before.get(what) or "none"} -> {now})' if now else ''))
        report_design_skills()
    rejected = None
    if approvals_installed():
        before = approvals_state()
        rejected = next((problem for _, problem in install_approvals() if problem), None)
        if rejected or approvals_state() != before:
            print('refreshed the pre-approved commands' + (' (not for Codex: it rejected them)' if rejected else ''))
    needs = []
    try:
        github_token()
    except SystemExit:
        needs.append('GitHub sign-in (`gh auth login`)')
    status = lab_health()
    if status is None:
        needs.append(f'{LOCAL_NETWORK}: {LOCAL_NETWORK_PERMISSION}' if local_network_blocked()
                     else f'{host} is not reachable')
    elif status != 200:
        print(f'note: {unhealthy(status)}')  # nothing setup can do about it
    missing = approvals_missing()
    if rejected:
        needs.append(rejected_rules_step(rejected))
    elif missing:
        needs.append(f'the pre-approved commands for {" and ".join(missing)}')
    for need in needs:
        print(f'needs setup: {need}')
    print(next_line(('update Codex (`codex --version`), then `magehand setup`' if rejected else '`magehand setup`')
                    if needs else None))


# --- staying current -------------------------------------------------------------
# Releases are the repo's vX.Y.Z tags (the release workflow publishes each to
# PyPI), so the version check asks GitHub, like every other call here. Upgrading
# is one command the user runs, never automatic: a release runs on their Mac.

MAGEHAND_REPO = 'davidlarrimore/magehand'
LATEST_CACHE = STATE / 'latest.json'


def installed_version():
    try:
        return package_version('magehand')
    except PackageNotFoundError:
        return None


def version_tuple(text):
    parts = (text or '').lstrip('v').split('.')
    return tuple(int(p) for p in parts) if len(parts) == 3 and all(p.isdigit() for p in parts) else None


def newest_tag(names):
    """The highest vX.Y.Z among tag names, without the v; None if there is none."""
    versions = [v for v in (version_tuple(n) for n in names if n.startswith('v')) if v]
    return '.'.join(map(str, max(versions))) if versions else None


def latest_version(max_age=86400):
    """The newest released version (cached for a day); None when GitHub can't be asked."""
    try:
        cached = json.loads(LATEST_CACHE.read_text())
        # A failed lookup (offline) is retried after an hour, not on every command and session start.
        if time.time() - cached['checked'] < (min(max_age, 3600) if cached.get('failed') else max_age):
            return cached['version']
    except (OSError, ValueError, KeyError, TypeError):
        cached = {}
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'magehand'}
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if token:
        headers['Authorization'] = f'Bearer {token}'
    req = urllib.request.Request(f'https://api.github.com/repos/{MAGEHAND_REPO}/tags?per_page=100', headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:  # nosec B310  # fixed https URL
            latest = newest_tag([t.get('name', '') for t in json.load(resp) if isinstance(t, dict)])
    except (OSError, ValueError):
        latest = cached.get('version') if isinstance(cached, dict) else None
        try:
            LATEST_CACHE.parent.mkdir(parents=True, exist_ok=True)
            LATEST_CACHE.write_text(json.dumps({'checked': time.time(), 'version': latest, 'failed': True}))
        except OSError:
            pass
        return latest
    try:
        LATEST_CACHE.parent.mkdir(parents=True, exist_ok=True)
        LATEST_CACHE.write_text(json.dumps({'checked': time.time(), 'version': latest}))
    except OSError:
        pass
    return latest


def install_method(prefix=None, base_prefix=None):
    """How this copy was installed: uv, pipx, venv, managed (the agents' VM pins it) or unknown."""
    prefix = str(prefix or sys.prefix)
    base_prefix = str(base_prefix or getattr(sys, 'base_prefix', sys.prefix))
    if prefix.startswith('/opt/magehand'):
        return 'managed'
    if '/uv/tools/' in prefix + '/':
        return 'uv'
    if '/pipx/venvs/' in prefix + '/':
        return 'pipx'
    return 'venv' if prefix != base_prefix else 'unknown'


# The agents' VM (the managed copy) has GitHub as the bot and read-only kubectl, but no container runtime, no
# route to OpenBao and no passkey: these commands can't work there. Each says why and what does the job instead.
NOT_IN_VM = 'the agents\' VM has no container runtime and no OpenBao sign-in'
MANAGED_REFUSALS = {
    'run': (f"can't run the app here: {NOT_IN_VM}. CI runs its tests (the Dockerfile's test stage) and the "
            'browser check on every push', '`magehand check`, then push'),
    'dev': (f"no local blocks here: {NOT_IN_VM}. The app's dev deploy has real ones", '`magehand check`, then push'),
    'bucket': (f"can't reach the app's bucket here: {NOT_IN_VM} for its keys", 'ask the owner to run it'),
    'llm': (f"can't read the app's LLM usage here: {NOT_IN_VM} for its keys (a lab agent with "
            "MAGEHAND_AGENT_TOKEN sees its own key's usage)", 'ask the owner to run it'),
    'login': ("nothing to sign in to here: only the owner's passkey signs in, and the platform gives the app its "
              'keys itself', None),
    'check --ui': (f"can't run the browser check here: {NOT_IN_VM}. CI runs it on every push",
                   '`magehand check`, then push'),
    'setup': ('this machine is set up by the platform (homelab platform/allspark/vm/provision.sh)', None),
    'init': ("a repo's kind is the owner's choice: run `magehand init` on the owner's own machine", None),
    'agents': ("the platform sets up this machine's coding agents itself: the builder loads its plugin and design "
               "skills each run, and the lab's reviewers and coding workers load no platform skills (homelab#1422)",
               None),
}


def refuse_if_managed(command):
    """Exit 1 with why and what to do instead when `command` can't work in the managed copy."""
    if install_method() == 'managed' and command in MANAGED_REFUSALS:
        why, step = MANAGED_REFUSALS[command]
        print(f'magehand: {why}\n{next_line(step)}', file=sys.stderr)  # why first, then what to do
        sys.exit(1)


# Set by coding agents in the commands they run (Claude Code: AI_AGENT, CLAUDECODE; Codex: CODEX_SANDBOX when it
# sandboxes one): their output isn't a terminal, but an agent reads stderr and can tell the user.
AGENT_VARS = ('AI_AGENT', 'CLAUDECODE', 'CODEX_SANDBOX')


def run_by_agent():
    return any(os.environ.get(k) for k in AGENT_VARS)


def newer_available():
    """(installed, latest, whether latest is newer): latest is None when GitHub can't be asked."""
    current, latest = installed_version(), latest_version()
    now, then = version_tuple(current), version_tuple(latest)
    return current, latest, bool(now and then and then > now)


def update_notice():
    """One line on stderr when a newer magehand exists, in a terminal or for a coding agent; quiet in CI, other
    scripts and the managed copy."""
    if os.environ.get('CI') or os.environ.get('MAGEHAND_NO_UPDATE_CHECK') \
            or not (sys.stderr.isatty() or run_by_agent()) or install_method() == 'managed':
        return
    current, latest, newer = newer_available()
    if newer:
        print(f'magehand {latest} is available (you have {current}): magehand upgrade'
              + (' (tell the user: it updates the skill and pre-approved commands too)' if run_by_agent() else ''),
              file=sys.stderr)


# uv: `tool install magehand@latest`, not `tool upgrade`. `tool upgrade` answers from uv's cached package index (a
# release newer than the cache isn't seen: 0.54.1 on 2026-11-11, `now: magehand 0.54.0`, `next: nothing`) and keeps
# the version the tool was installed with: after an exact `magehand==X` install it says "Nothing to upgrade" forever
# and exits 0 (2026-11-12, stuck on 0.54.1). `@latest` with --refresh-package asks the index again and leaves no pin.
# On the interpreter this copy runs on, so a reinstall never changes it.
UPGRADE_COMMANDS = {'uv': ['uv', 'tool', 'install', '--force', '--refresh-package', 'magehand',
                           '--python', os.path.realpath(sys.executable), 'magehand@latest'],
                    'pipx': ['pipx', 'upgrade', 'magehand'],
                    'venv': [sys.executable, '-m', 'pip', 'install', '--upgrade', 'magehand']}
# When that still didn't get the latest: install at least that version. Never `==`: uv and pipx keep the
# specifier, and an exact one blocks every later upgrade.
PIN_COMMANDS = {'uv': lambda v: ['uv', 'tool', 'install', '--force', '--refresh-package', 'magehand',
                                 '--python', os.path.realpath(sys.executable), f'magehand>={v}'],
                'pipx': lambda v: ['pipx', 'install', '--force', '--python', os.path.realpath(sys.executable),
                                   f'magehand>={v}'],
                'venv': lambda v: [sys.executable, '-m', 'pip', 'install', f'magehand>={v}']}


def exe_version(exe):
    """The version an installed magehand executable reports, or None."""
    out = subprocess.run([str(exe), 'version'], capture_output=True, text=True)  # nosec B603  # our own executable  # noqa: PLW1510
    return out.stdout.splitlines()[0] if out.returncode == 0 and out.stdout else None


def cmd_upgrade(_a):
    method = install_method()
    if method == 'managed':
        die('this copy is pinned by the platform (homelab platform/allspark/vm/versions.env); '
            'a PR there upgrades it')
    if method not in UPGRADE_COMMANDS:
        die('not installed with uv, pipx or a venv; reinstall with `uv tool install magehand`')
    current, latest = installed_version(), latest_version(max_age=0)
    upgraded = False
    if current and latest and version_tuple(latest) <= (version_tuple(current) or ()):
        print(f'magehand {current} is the latest')
        if not setup_behind():   # nothing new: the skills and approvals stay as they are (homelab#1422 step 0)
            print(next_line(None))
            return
    else:
        upgraded, cmd = True, UPGRADE_COMMANDS[method]
        print(f'magehand {current or "?"} -> {latest or "latest"}: {shlex.join(cmd)}', flush=True)
        if subprocess.run(cmd).returncode != 0:  # nosec B603  # fixed commands above  # noqa: PLW1510
            die('the upgrade failed (see above)')
    # The new version, from this install's own bin (not whatever is first on PATH).
    exe = pathlib.Path(sys.executable).with_name('magehand')
    if not exe.is_file():
        print('upgraded')
        print(next_line('`magehand skill --install`, if you use the skill'))
        return
    now = exe_version(exe)
    behind = lambda v: bool(latest and version_tuple(v) and version_tuple(latest) and
                            version_tuple(v) < version_tuple(latest))
    if upgraded and behind(now):
        pin = PIN_COMMANDS[method](latest)
        print(f'still {now}: `{shlex.join(cmd)}` did not see {latest} (its package index is older than the release); '
              f'installing it by version: {shlex.join(pin)}', flush=True)
        if subprocess.run(pin).returncode != 0:  # nosec B603  # fixed commands above, a version from our tags  # noqa: PLW1510
            die(f'could not install magehand {latest} (PyPI has it a few minutes after the tag): '
                f'`{shlex.join(pin)}` again in a few minutes')
        now = exe_version(exe)
        if behind(now):
            die(f'still magehand {now} after installing {latest}: run `{shlex.join(pin)}` and read its output')
    print(f'now: magehand {now or "?"}', flush=True)
    # The new version's own setup, quietly: it refreshes the skill and the approvals where setup put them, and
    # says (with the `next:` line) whether `magehand setup` needs you. A version without --refresh: its skill.
    code = subprocess.run([str(exe), 'setup', '--refresh']).returncode  # nosec B603  # the magehand just installed, fixed arguments  # noqa: PLW1510
    if code == 2:
        if skill_installed() and subprocess.run([str(exe), 'skill', '--install'], stdout=subprocess.DEVNULL,  # nosec B603  # the magehand just installed, fixed arguments
                                                check=False).returncode != 0:
            # The skill keeps the old version's text (magehand#112's review).
            print('could not refresh the skill (see above)')
            print(next_line('`magehand skill --install`'))
            sys.exit(1)  # not a success to whoever reads the exit code (magehand#113)
        print(next_line(None))
    elif code != 0:  # its own `next:` may not have been printed
        print("the new version's quiet setup failed (see above)")
        print(next_line('`magehand setup`'))
        sys.exit(1)


def cmd_version(a):
    managed = install_method() == 'managed'  # no network call there: provisioning runs this on every sync
    current, latest, newer = (installed_version(), None, False) if managed else newer_available()
    if getattr(a, 'json', False):
        print(json.dumps({'version': current, 'latest': latest, 'managed': managed, 'newer': newer,
                          'next': '`magehand upgrade`' if newer else None}))
        return
    print(current or 'unknown (not installed as a package)')
    if managed:
        print('pinned by the platform (homelab platform/allspark/vm/versions.env)')
    elif newer:
        print(f'{latest} is available: magehand upgrade')
    else:
        print('upgrade: magehand upgrade')


# --- the command line ----------------------------------------------------------------
# Conventions (clig.dev, POSIX, the Heroku CLI style guide; AGENTS.md "CLI
# conventions"): -h/--help on every command, -V/--version; usage errors on stderr
# with exit 2 and a suggestion; failures exit 1; data on stdout, messages on
# stderr; --json where a script or agent reads the result; one flag name per
# idea (-a/--app); flag > environment > config file; prompts only in a terminal.

class Parser(argparse.ArgumentParser):
    def error(self, message):
        match = re.search(r"argument (\S+): invalid choice: '([^']*)' \(choose from (.*)\)", message)
        if match:
            choices = [c.strip().strip("'") for c in match.group(3).split(', ')]  # quoted before Python 3.14
            close = difflib.get_close_matches(match.group(2), choices, n=1)
            hint = f"; did you mean '{close[0]}'?" if close else ''
            if match.group(1) == 'COMMAND':  # 13 choices: point to the list instead of printing it
                message = f"unknown command '{match.group(2)}'{hint} (magehand --help lists them)"
            else:
                message += hint
        self.print_usage(sys.stderr)
        self.exit(2, f'{self.prog}: error: {message}\n')


# --- bucket: ls, cp, sync, url ---------------------------------------------------------
# Read and write the app's buckets with the keys the platform hands the app (the same
# <service>-connection values): the local Garage after `dev up`, or OpenBao's copy for dev and prod.
# One small SigV4 client (stdlib), path-style, so R2 and Garage are the same to it.

S3_MAX_BODY = 256 * 1024 * 1024   # one request, held in memory: a bigger file is `sync`'s to split later
BUCKET_ENVS = ('local', 'dev', 'prod')
BUCKET_CAP_BYTES = 10**9   # the platform's per-bucket cap; it alerts at 80% and 100%
FILES_HOST = 'files.davidlarrimore.com'


def s3_sign(method, host, path, query, payload_hash, key_id, secret, region, extra=None, when=None):
    """SigV4 request headers for S3 (`path` and `query` already encoded; `extra` are more headers
    to sign, lowercase names). Values are trimmed and runs of spaces collapse, as SigV4 requires."""
    when = when or datetime.datetime.now(datetime.timezone.utc)
    stamp = when.strftime('%Y%m%dT%H%M%SZ')
    headers = {'host': host, 'x-amz-date': stamp, 'x-amz-content-sha256': payload_hash, **(extra or {})}
    names = sorted(headers)
    canonical = '\n'.join([method, path, query,
                           ''.join(f"{n}:{' '.join(str(headers[n]).split())}\n" for n in names),
                           ';'.join(names), payload_hash])
    day = stamp[:8]
    scope = f'{day}/{region}/s3/aws4_request'
    to_sign = '\n'.join(['AWS4-HMAC-SHA256', stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = f'AWS4{secret}'.encode()
    for part in (day, region, 's3', 'aws4_request'):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    headers['authorization'] = (f'AWS4-HMAC-SHA256 Credential={key_id}/{scope}, '
                                f'SignedHeaders={";".join(names)}, '
                                f'Signature={hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()}')
    return headers


def s3_call(conn, method, key='', params=None, body=b'', headers=None):
    """(status, response headers, body bytes). `key` is the object key ('' for the bucket)."""
    endpoint = conn['endpoint'].rstrip('/')
    host = urllib.parse.urlsplit(endpoint).netloc
    path = '/' + urllib.parse.quote(f'{conn["bucket"]}/{key}' if key else conn['bucket'], safe='/~')
    query = '&'.join(f'{urllib.parse.quote(k, safe="~")}={urllib.parse.quote(str(v), safe="~")}'
                     for k, v in sorted((params or {}).items()))
    signed = s3_sign(method, host, path, query, hashlib.sha256(body).hexdigest(), conn['access_key_id'],
                     conn['secret_access_key'], conn.get('region') or 'auto', {k.lower(): v for k, v in (headers or {}).items()})
    req = urllib.request.Request(f'{endpoint}{path}' + (f'?{query}' if query else ''), data=body or None, method=method,
                                 headers={k.title() if k != 'authorization' else 'Authorization': v
                                          for k, v in signed.items() if k != 'host'})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:  # nosec B310  # the bucket's own S3 endpoint
            return resp.status, dict(resp.getheaders()), resp.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), error.read()
    except OSError as error:
        die(f'cannot reach {endpoint}: {error}')


def s3_error(status, body):
    """A short reason for a failed S3 call (its <Code> and <Message>)."""
    try:
        root = ET.fromstring(body)  # nosec B314  # the bucket endpoint's own error document
        found = {child.tag.split('}')[-1]: (child.text or '') for child in root}
        return f'HTTP {status} {found.get("Code", "")}: {found.get("Message", "")}'.strip()
    except ET.ParseError:
        return f'HTTP {status}'


def bucket_summary(app_name, block, svc):
    """Lines for `magehand app`: where a bucket lives and how it is reached."""
    access = (svc or {}).get('access') or 'private'
    backend = {'public': 'Cloudflare R2, served read-only over HTTP', 'private': 'Cloudflare R2, S3 API only',
               'internal': 'Garage in the cluster, never on the internet, 1 GB quota'}.get(access, access)
    lines = [f'backend: {backend}']
    if access == 'public':
        lines.append(f'url: dev https://{FILES_HOST}/{app_name}-dev/{block}/   prod https://{FILES_HOST}/{app_name}/{block}/')
    lines.append(f'use: magehand bucket ls {block}   (local: magehand dev up, then --env local)')
    return lines


def bucket_blocks(app):
    return {block: svc for block, svc in app['services'].items() if (svc or {}).get('type') == 'bucket'}


def bucket_target(app, text):
    """(block, key) from 'BLOCK' or 'BLOCK/KEY'; dies unless BLOCK is one of the app's bucket blocks."""
    block, _, key = text.partition('/')
    blocks = bucket_blocks(app)
    if block not in blocks:
        have = ', '.join(sorted(blocks)) or 'none: request one with `type: bucket` in app.yaml'
        die(f'{block!r} is not a bucket block of {app["name"]} (buckets: {have})')
    return block, key


def bucket_connection(app, block, env):
    """The keys for one bucket block in one environment, as the app's pod would get them."""
    access = (bucket_blocks(app)[block] or {}).get('access') or 'private'
    if env == 'local':
        local = local_state(app['name'])
        if block not in local:
            die(f'block {block} has no local object store: run `magehand dev up` (or use --env dev)')
        return local_connection('bucket', block, local, app=app['name'])
    namespace = f'{app["name"]}-dev' if env == 'dev' else app['name']
    if access == 'internal':
        die(f'{block} is an internal bucket: it exists only inside the cluster, so it cannot be reached from '
            f'here in {env}. Use --env local (magehand dev up), or code running in the app')
    status, body = bao('GET', f'apps/data/{namespace}/bucket-{block}', valid_token())
    if status == 404:
        die(f'{block} is not provisioned in {env} yet (the platform makes it within about 2 minutes of the '
            f'merge; production needs a release)')
    if status != 200:
        die(f'cannot read the {env} keys for {block} (HTTP {status}); `magehand login` and try again')
    return body['data']['data']


def bucket_url(app, block, env, conn, key):
    """The public URL for an object, or None (only a public bucket has one)."""
    if conn.get('url'):
        return conn['url'].rstrip('/') + '/' + urllib.parse.quote(key, safe='/~') if key else conn['url']
    if (bucket_blocks(app)[block] or {}).get('access') == 'public' and env != 'local':
        ns = f'{app["name"]}-dev' if env == 'dev' else app['name']
        return f'https://{FILES_HOST}/{ns}/{block}/' + urllib.parse.quote(key, safe='/~')
    return None


def bucket_list(conn, prefix='', delimiter='/'):
    """([(key, size, etag, modified)], [common prefixes]) for everything under `prefix`."""
    objects, prefixes, token = [], [], None
    while True:
        params = {'list-type': 2, 'prefix': prefix}
        if delimiter:
            params['delimiter'] = delimiter
        if token:
            params['continuation-token'] = token
        status, _, body = s3_call(conn, 'GET', '', params)
        if status != 200:
            die(f'listing failed: {s3_error(status, body)}')
        root = ET.fromstring(body)  # nosec B314  # the bucket endpoint's own listing
        token = None
        for node in root:
            tag = node.tag.split('}')[-1]
            fields = {c.tag.split('}')[-1]: (c.text or '') for c in node}
            if tag == 'Contents':
                objects.append((fields.get('Key', ''), int(fields.get('Size') or 0),
                                fields.get('ETag', '').strip('"'), fields.get('LastModified', '')))
            elif tag == 'CommonPrefixes':
                prefixes.append(fields.get('Prefix', ''))
            elif tag == 'NextContinuationToken':
                token = node.text
        if not token:
            return objects, prefixes


def put_object(conn, key, path, content_type=None, cache_control=None):
    size = path.stat().st_size
    if size > S3_MAX_BODY:
        die(f'{path}: {size // (1024 * 1024)} MiB is over the {S3_MAX_BODY // (1024 * 1024)} MiB a single upload takes')
    ctype = content_type or mimetypes.guess_type(key)[0] or mimetypes.guess_type(str(path))[0] or 'application/octet-stream'
    extra = {'content-type': ctype}
    if cache_control:
        extra['cache-control'] = cache_control
    status, _, body = s3_call(conn, 'PUT', key, body=path.read_bytes(), headers=extra)
    if status not in (200, 204):
        die(f'upload of {key} failed: {s3_error(status, body)}')
    return size, ctype


def bucket_env(a):
    return a.env or 'dev'


def bucket_app(named=None):
    """The app of the checkout you are in: `magehand bucket` works on that app's buckets and nothing else.
    `--app` stays for scripts that name their own app; another app is refused, as `run` refuses its keys."""
    here = app_repo_here()
    if not here:
        die("run `magehand bucket` inside the app's repo: it works on the buckets of the app whose code this is "
            "(`magehand app` shows them)")
    if named and named != here:
        die(f"this checkout is {here}'s code: `magehand bucket` works only on {here}'s buckets, not {named}'s. "
            f'Run it from {named}\'s own repo')
    not_on_railway('bucket', here, RAILWAY_NOT['bucket'])
    return app_here(here)


def bucket_usage(app, blocks, env):
    """Per bucket block: objects, bytes and the share of the 1 GB cap. An internal bucket is only
    reachable locally; asked for by name it is an error, found by sweeping it is reported as unreachable."""
    rows = []
    for block, explicit in blocks:
        row = {'bucket': block, 'env': env, 'access': (bucket_blocks(app)[block] or {}).get('access') or 'private',
               'cap_bytes': BUCKET_CAP_BYTES}
        if env != 'local' and row['access'] == 'internal' and not explicit:
            row['error'] = 'internal: reachable only with --env local'
        else:
            objects, _ = bucket_list(bucket_connection(app, block, env), '', delimiter='')
            row['objects'] = len(objects)
            row['bytes'] = sum(size for _, size, _, _ in objects)
            row['percent'] = round(100 * row['bytes'] / BUCKET_CAP_BYTES, 1)
        rows.append(row)
    return rows


def cmd_bucket(a):
    app = bucket_app(a.app_flag)
    env = bucket_env(a)
    action = a.bucket_action
    if action == 'usage':
        names = sorted(bucket_blocks(app))
        if a.target:
            block, _ = bucket_target(app, a.target)
            blocks = [(block, True)]
        elif names:
            blocks = [(n, False) for n in names]
        else:
            die(f'{app["name"]} has no bucket blocks: request one with `type: bucket` in app.yaml')
        rows = bucket_usage(app, blocks, env)
        if a.json:
            print(json.dumps({'app': app['name'], 'env': env, 'buckets': rows}, indent=1))
            return
        for row in rows:
            if 'error' in row:
                print(f'{row["bucket"]}: {row["error"]}')
                continue
            print(f'{row["bucket"]} ({env}, {row["access"]}): {row["objects"]} objects, {row["bytes"]} bytes '
                  f'({row["percent"]}% of the {BUCKET_CAP_BYTES // 10**6} MB cap)')
        return
    if action == 'ls':
        block, prefix = bucket_target(app, a.target)
        conn = bucket_connection(app, block, env)
        objects, prefixes = bucket_list(conn, prefix, delimiter='' if a.recursive else '/')
        if a.json:
            print(json.dumps({'bucket': block, 'env': env, 'prefix': prefix,
                              'prefixes': prefixes, 'objects': [{'key': k, 'size': n, 'etag': e, 'modified': m}
                                                                for k, n, e, m in objects]}, indent=1))
            return
        for name in prefixes:
            print(f'{"PRE":>10}  {name}')
        for key, size, _etag, modified in objects:
            print(f'{size:>10}  {modified[:19].replace("T", " ")}  {key}')
        if not objects and not prefixes:
            print(f'(nothing under {block}/{prefix})')
        return
    if action == 'url':
        block, key = bucket_target(app, a.target)
        conn = bucket_connection(app, block, env)
        url = bucket_url(app, block, env, conn, key)
        if url:
            print(json.dumps({'action': 'url', 'bucket': block, 'key': key, 'env': env, 'url': url})
                  if a.json else url)
            return
        access = (bucket_blocks(app)[block] or {}).get('access') or 'private'
        die(f'{block} is {access}: it has no public URL (only access: public does). Read it through the S3 API '
            f'with its keys, or serve it from the app')
    if action == 'cp':
        src, dst = a.source, a.dest
        names = set(bucket_blocks(app))

        def remote(text):
            # Deterministic, whatever is on disk: BUCKET/KEY is remote when BUCKET is one of the app's
            # bucket blocks. A local file or directory that has that name is written ./BUCKET/... or
            # with an absolute path.
            if text.startswith(('./', '../', '/', '~')):
                return False
            return text.split('/', 1)[0] in names
        if remote(src) == remote(dst):
            die('one side is a file and the other BUCKET/KEY (a bucket block of the app; write a local path '
                f'that starts with a bucket name as ./PATH): buckets: {", ".join(sorted(names)) or "none"}')
        if remote(dst):   # upload
            block, key = bucket_target(app, dst)
            path = pathlib.Path(src)
            if not path.is_file():
                die(f'{src}: not a file')
            if not key or key.endswith('/'):
                key = key + path.name
            conn = bucket_connection(app, block, env)
            size, ctype = put_object(conn, key, path, a.content_type, a.cache_control)
            url = bucket_url(app, block, env, conn, key)
            if a.json:
                print(json.dumps({'action': 'cp', 'direction': 'upload', 'bucket': block, 'key': key, 'env': env,
                                  'file': str(path), 'bytes': size, 'content_type': ctype, 'url': url}))
                return
            print(f'uploaded {size} bytes to {block}/{key} ({ctype}, {env})')
            if url:
                print(f'public: {url}')
            return
        block, key = bucket_target(app, src)   # download
        if not key:
            die(f'give the object key: {block}/KEY')
        conn = bucket_connection(app, block, env)
        status, _, body = s3_call(conn, 'GET', key)
        if status != 200:
            die(f'download of {key} failed: {s3_error(status, body)}')
        out = pathlib.Path(dst).expanduser()
        if out.is_dir():
            out = out / pathlib.PurePosixPath(key).name
        # A unique file made exclusively in the destination's directory, written through its
        # descriptor and then renamed over the destination: never an existing `NAME.part`, a symlink's
        # target, or another download's temporary file.
        fd, tmp_name = tempfile.mkstemp(dir=str(out.parent), prefix=f'.{out.name}.', suffix='.part')
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(body)
            os.replace(tmp_name, out)
        except BaseException:
            pathlib.Path(tmp_name).unlink(missing_ok=True)
            raise
        if a.json:
            print(json.dumps({'action': 'cp', 'direction': 'download', 'bucket': block, 'key': key, 'env': env,
                              'file': str(out), 'bytes': len(body)}))
        else:
            print(f'downloaded {len(body)} bytes to {out}')
        return
    if action == 'sync':
        block, prefix = bucket_target(app, a.dest)
        root = pathlib.Path(a.source)
        if not root.is_dir():
            die(f'{a.source}: not a directory')
        if prefix and not prefix.endswith('/'):
            prefix += '/'
        conn = bucket_connection(app, block, env)
        have = {k: e for k, _n, e, _m in bucket_list(conn, prefix, delimiter='')[0]}
        files = [f for f in sorted(root.rglob('*')) if f.is_file() and '.git' not in f.relative_to(root).parts]
        sent, skipped, keys = 0, 0, []
        progress = sys.stderr if a.json else sys.stdout    # a JSON object is all that goes to stdout
        for path in files:
            key = prefix + path.relative_to(root).as_posix()
            if have.get(key) == hashlib.md5(path.read_bytes()).hexdigest():  # nosec B324  # S3's ETag is an MD5, not a secret
                skipped += 1
                continue
            if a.dry_run:
                print(f'would upload {key}', file=progress)
            else:
                put_object(conn, key, path, None, a.cache_control)
                print(f'uploaded {key}', file=progress)
            keys.append(key)
            sent += 1
        if a.json:
            print(json.dumps({'action': 'sync', 'bucket': block, 'prefix': prefix, 'env': env,
                              'dry_run': bool(a.dry_run), 'uploaded': keys, 'unchanged': skipped}))
            return
        verb = 'would upload' if a.dry_run else 'uploaded'
        print(f'{verb} {sent} file(s), {skipped} unchanged, in {block}/{prefix} ({env})')
        return


# --- llm usage: an llm block's tokens and LLM cost, from the platform (homelab#699) --------------------------
# The platform answers GET <usage_url> (https://llm.<lab>/llm/usage, in every llm connection) for the key it is
# sent, and for that key only. magehand reads the app's dev and production connections with the sign-in `run`
# and `bucket` use, and sends each key only to that host, in a header, never following a redirect with it.
LLM_USAGE_ENVS = ('dev', 'prod')
LLM_USAGE_BY = ('kind', 'model', 'stage', 'prompt')
LLM_USAGE_FIELDS = ('requests', 'failed_requests', 'input_tokens', 'cached_tokens', 'output_tokens',
                    'reasoning_tokens', 'search_queries', 'images', 'cost_usd')


def llm_blocks(app):
    return sorted(block for block, svc in app['services'].items() if (svc or {}).get('type') == 'llm')


def llm_usage_url_ok(url):
    """True only for the platform's own usage endpoint: a key is never sent anywhere else."""
    try:
        parts = urllib.parse.urlsplit(url or '')
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == 'https' and parts.hostname == f'llm.{LAB}' and port is None and not parts.username
            and parts.path == '/llm/usage' and not parts.query and not parts.fragment)


def llm_usage_call(url, key, params):
    """(the platform's answer, None) or (None, why it couldn't be read). Never zeros for unknown."""
    if not llm_usage_url_ok(url):
        return None, f"its usage_url isn't the platform's usage endpoint (https://llm.{LAB}/llm/usage); not sent"
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v})
    req = urllib.request.Request(url + (f'?{query}' if query else ''), headers={
        'Authorization': f'Bearer {key}', 'Accept': 'application/json', 'User-Agent': 'magehand'})
    try:
        resp = no_redirect_open(req, timeout=20)
        try:
            status, raw = resp.status if hasattr(resp, 'status') else resp.code, resp.read()
        finally:
            resp.close()
    except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
        return None, f'the usage endpoint is unreachable ({getattr(error, "reason", error)})'
    if 300 <= status < 400:
        return None, f'the usage endpoint redirected (HTTP {status}); not following it with the key'
    try:
        body = json.loads(raw or b'null')
    except ValueError:
        body = None
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get('total'), dict):
        why = body.get('error') if isinstance(body, dict) and body.get('error') else 'no usable answer'
        return None, f'the platform answered HTTP {status}: {why}'
    return body, None


def llm_usage_connection(app, block, env, token):
    """(the env's connection, None) or (None, why there is none) from OpenBao, as the app's pod gets it."""
    namespace = f'{app["name"]}-dev' if env == 'dev' else app['name']
    path = f'apps/data/{namespace}/llm-{block}'
    status, body = bao('GET', path, token)
    if status == 404:
        if env == 'prod':
            return None, f'not in production (no release of {app["name"]} with this block yet)'
        return None, (f'not deployed to dev yet, so no usage to read: block {block} gets its key once it is '
                      'merged and dev deploys, about 2 minutes after the deploy (`magehand app` shows the state)')
    if status != 200:
        return None, f'cannot read its {env} key (HTTP {status}); `magehand login` and try again'
    conn = (body.get('data') or {}).get('data') or {}
    if not conn.get('api_key'):
        return None, f'its {env} connection has no key yet; try again in a few minutes'
    if not conn.get('usage_url'):
        return None, "the platform doesn't provide usage for this key yet (its connection has no usage_url)"
    return conn, None


def llm_combined(entries):
    """The sum of every environment's figures, or None when any of them couldn't be read: never a total that
    leaves out what is unknown. A block not in production counts as nothing there, not as unknown."""
    read = [e for e in entries if 'usage' in e]
    if any('error' in e and not e.get('absent') for e in entries) or not read:
        return None
    figures = [e['usage'].get('llm_cost_usd') for e in read]
    figures += [e['usage']['total'].get(field) for e in read for field in LLM_USAGE_FIELDS]
    if any(not isinstance(v, (int, float)) or isinstance(v, bool) for v in figures):
        return None  # a figure the platform didn't give is unknown, not 0
    total = {'llm_cost_usd': round(sum(e['usage']['llm_cost_usd'] for e in read), 6)}
    for field in LLM_USAGE_FIELDS:
        total[field] = sum(e['usage']['total'][field] for e in read)
    total['cost_usd'] = round(total['cost_usd'], 6)
    return total


def llm_usage_rows(app, envs, params):
    """[{block, envs: [{env, usage} or {env, error}], combined}] for each llm block of the app."""
    rows, token = [], valid_token()  # once: it reports the sign-in's time left
    for block in llm_blocks(app):
        entries = []
        for env in envs:
            conn, why = llm_usage_connection(app, block, env, token)
            entry = {'env': env}
            if conn:
                usage, why = llm_usage_call(conn['usage_url'], conn['api_key'], params)
                if usage is not None:
                    entry['usage'] = usage
            if why:
                entry['error'] = why
                entry['absent'] = why.startswith(('not in production', 'not deployed to dev yet'))
            entries.append(entry)
        rows.append({'block': block, 'envs': entries, 'combined': llm_combined(entries) if len(envs) > 1 else None})
    return rows


def llm_agent_rows(params):
    """A lab agent (the builder) has no OpenBao sign-in: it reads its own key's usage, never an app's."""
    if not AGENT_LLM_KEY:
        die("a lab agent reads its own model key's usage (MAGEHAND_AGENT_LLM_KEY), which isn't set; tell the owner")
    try:
        key = pathlib.Path(AGENT_LLM_KEY).read_text().strip()
    except OSError as error:
        die(f"can't read the agent's model key ({type(error).__name__}); tell the owner")
    usage, why = llm_usage_call(f'https://llm.{LAB}/llm/usage', key, params)
    entry = {'env': 'agent', **({'usage': usage} if usage is not None else {'error': why})}
    return [{'block': None, 'envs': [entry], 'combined': None}]


def money(value):
    return '$?' if value is None else f'${value:,.4f}' if 0 < value < 0.01 else f'${value:,.2f}'


def usage_figures(total):
    """One line of a total's figures (the platform's fields, in words)."""
    tokens = (f"{total.get('input_tokens', 0):,} in ({total.get('cached_tokens', 0):,} cached), "
              f"{total.get('output_tokens', 0):,} out ({total.get('reasoning_tokens', 0):,} reasoning)")
    extra = [f"{total[k]:,} {one if total[k] == 1 else many}"
             for k, one, many in (('search_queries', 'search', 'searches'), ('images', 'image', 'images')) if total.get(k)]
    failed = f", {total['failed_requests']:,} failed" if total.get('failed_requests') else ''
    calls = total.get('requests', 0)
    return (f"{calls:,} call{'' if calls == 1 else 's'}{failed}; {tokens}" + (f"; {', '.join(extra)}" if extra else '')
            + f"; {money(total.get('cost_usd'))}")


def print_llm_usage(name, rows, by):
    for row in rows:
        print(f"{name} llm block {row['block']}:" if row['block'] else 'your own model key (not an app\'s):')
        for entry in row['envs']:
            if 'error' in entry:
                print(f"  {entry['env']}: {entry['error']}")
                continue
            u = entry['usage']
            budget = '' if u.get('llm_budget_usd') is None else f" of {money(u['llm_budget_usd'])}"
            resets = (u.get('llm_budget_resets_at') or '')[:10]
            print(f"  {entry['env']}: {money(u.get('llm_cost_usd'))}{budget} this budget period"
                  + (f' (resets {resets})' if resets else ''))
            print(f"    {(u.get('since') or '')[:16].replace('T', ' ')} to {(u.get('until') or '')[:16].replace('T', ' ')}"
                  f" UTC: {usage_figures(u['total'])}")
            if not u.get('complete', True):
                print(f"    partial: no figures before {(u.get('logs_since') or '?')[:10]} (LiteLLM's first logged call)")
            if (u.get('key_created_at') or '') > (u.get('since') or ''):
                print(f"    counted from {u['key_created_at'][:10]}, when this key was made (an earlier key's calls "
                      'are not included)')
            for group in u.get('groups') or []:
                print(f"    {group.get(by) or '?'}: {usage_figures(group)}")
        if row['combined']:
            print(f"  both: {money(row['combined']['llm_cost_usd'])} this budget period; for the range: "
                  f"{usage_figures(row['combined'])}")
        elif len(row['envs']) > 1 and any('usage' in e for e in row['envs']):
            print('  both: unknown (an environment or a figure could not be read)')


def llm_usage_date(text, option):
    """The datetime of a --since/--until value (as the platform reads it), or a usage error (exit 2)."""
    if text is None:
        return None
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
            day = datetime.datetime.strptime(text, '%Y-%m-%d').replace(tzinfo=datetime.timezone.utc)
            # As the platform reads it: an --until date counts its whole day (#152's review).
            return day + datetime.timedelta(days=1) if option == '--until' else day
        moment = datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        moment = None
    if moment is None or moment.tzinfo is None:
        usage('llm', f'{option} {text!r}: use YYYY-MM-DD (UTC) or an ISO time with a zone, '
                     'e.g. 2026-11-01 or 2026-11-01T09:00:00-05:00')
    return moment


def cmd_llm(a):
    since, until = llm_usage_date(a.since, '--since'), llm_usage_date(a.until, '--until')
    if since and until and since >= until:
        usage('llm', f'--since {a.since} is not before --until {a.until}')
    params = {'by': a.by, 'since': a.since, 'until': a.until}
    if AGENT_TOKEN:  # the builder: no OpenBao sign-in, its own key only
        if a.env or a.app_flag:
            usage('llm', "a lab agent sees its own model key's usage only: --env and --app don't apply")
        name, rows = None, llm_agent_rows(params)
    else:
        refuse_if_managed('llm')
        app = app_here(scoped_app('llm', a.app_flag, why="its keys and budget are that app's"))
        name = app['name']
        if app.get('host') == 'railway':  # its usage would come through LiteLLM's public route, which has none yet
            why = f"{name} runs on Railway: its LLM usage isn't available through the lab's public route yet"
            if a.json:
                print(json.dumps({'app': name, 'by': a.by, 'blocks': [], 'available': False, 'why': why,
                                  'next': None}, indent=1))
            else:
                print(why)
                print(next_line(None))
            return
        if not llm_blocks(app):
            die(f'{name} has no llm block: request one with `type: llm` in deploy/app.yaml '
                f'(`magehand guide blocks`)')
        rows = llm_usage_rows(app, (a.env,) if a.env else LLM_USAGE_ENVS, params)
    failed = [e for row in rows for e in row['envs'] if 'error' in e and not e.get('absent')]
    signin = any('magehand login' in e['error'] for e in failed)
    key_refused = any('answered HTTP 401' in e['error'] for e in failed)
    refused = any('answered HTTP 4' in e['error'] for e in failed)
    no_url = any("doesn't provide usage" in e['error'] for e in failed)
    undeployed = any(e.get('error', '').startswith('not deployed to dev yet') for row in rows for e in row['envs'])
    step = ('`magehand login`, then run it again' if signin else 'tell the owner' if failed and AGENT_TOKEN
            else 'run it again (a key replaced since it was read); if it stays, tell the owner' if key_refused
            else 'check the options against `magehand help llm`' if refused
            else "tell the owner: the platform's key broker isn't handing out usage_url" if no_url
            else 'run it again in a few minutes (what failed is above)' if failed
            else (f'merge the llm block to deploy dev, or if it is deployed, run it again in 2 minutes '
                  f'(`magehand app {name}` shows the state)') if undeployed else None)
    if a.json:
        print(json.dumps({'app': name, 'by': a.by, 'blocks': rows, 'next': step}, indent=1))
    else:
        print_llm_usage(name, rows, a.by)
        print(next_line(step))
    if failed:  # a partial answer is not a success: scripts and agents read the exit status
        sys.exit(1)


# --- job: scheduled work, a CronJob in the app's own deploy/base ---------------------------
# The hosted-platform model (homelab-apps docs/development/jobs.md): a job is the app's image run with another command
# on a schedule, with the app's env. `job add` writes the CronJob; merging deploys it like the rest of deploy/.

JOB_NAME = re.compile(r'^[a-z]([a-z0-9-]{0,50}[a-z0-9])?$')  # a CronJob name: its Jobs add 11 characters (63 at most)
# The schedule grammar of Kubernetes' CronJob controller (robfig/cron v3 ParseStandard): five fields, each a
# list of `*`, `?`, a value or a low-high range, optionally /step (a whole number above 0); months and days of
# the week also by name; days of the week 0-6 (Sunday is 0). Or a descriptor, spelled exactly (a schedule is
# one only when it starts with @). `@every DURATION` is refused: its duration is Go's, which we can't check.
CRON_MACROS = ('@yearly', '@annually', '@monthly', '@weekly', '@daily', '@midnight', '@hourly')
CRON_MONTHS = {m: i + 1 for i, m in enumerate(('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct',
                                               'nov', 'dec'))}
CRON_DAYS = {d: i for i, d in enumerate(('sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'))}
CRON_FIELDS = (('minute', 0, 59, {}), ('hour', 0, 23, {}), ('day of month', 1, 31, {}), ('month', 1, 12, CRON_MONTHS),
               ('day of week', 0, 6, CRON_DAYS))
JOB_LABEL = 'homelab.davidlarrimore.com/job'  # on a job's pods; never app.kubernetes.io/name, the app's selector
JOB_TIMEOUT, JOB_MEMORY, JOB_TIMEZONE = '10m', '256Mi', 'Etc/UTC'
JOB_MAX_MEMORY_MI = 1024   # a container's memory limit at most (homelab platform/agent-apps-baseline limit-range)
JOB_START_DEADLINE = 3600  # a run that can't start within an hour is skipped, and the controller never gives up
JOB_HISTORY = 3            # finished runs kept per CronJob, for `job ls`
JOB_MIN_INTERVAL = 5       # minutes: more often than this is a warning
JOB_SEE = 'recipes "Run background or scheduled work"'


def cron_problem(schedule):
    """Why `schedule` is not a CronJob schedule, or None. Five fields or a macro; the time zone goes in
    timeZone, not the schedule."""
    text = str(schedule or '')
    if text.startswith('@'):
        if text in CRON_MACROS:
            return None
        if text.startswith('@every'):
            return '@every is not supported: write five cron fields (*/30 * * * * for every 30 minutes)'
        return f'{text!r} is not a descriptor: {", ".join(CRON_MACROS)}, spelled exactly'
    if text.startswith(('TZ=', 'CRON_TZ=')):
        return 'set the time zone with timeZone (--timezone), not in the schedule'
    fields = text.split()
    if len(fields) != 5:
        return (f'{text!r} is not a cron schedule: five fields (minute hour day-of-month month day-of-week), '
                f'or one of {", ".join(CRON_MACROS)}')
    for field, (what, low, high, names) in zip(fields, CRON_FIELDS):  # noqa: B905  # zip(strict=) needs Python 3.10; magehand supports 3.9
        problem = cron_field_problem(field, low, high, names)
        if problem:
            return f'{what} {field!r}: {problem}'
    return None


def cron_field_problem(field, low, high, names):
    """Why one cron field is not valid for the controller's parser, or None."""
    def value(text):
        number = int(text) if text.isdigit() else names.get(text.lower())
        return number if number is not None and low <= number <= high else None
    named = f' or {", ".join(n.upper() for n in names)}' if names else ''
    for part in field.split(','):
        span, slash, step = part.partition('/')
        if slash and not (step.isdigit() and int(step) > 0):
            return 'a step (after /) is a whole number above 0'
        if span in ('*', '?'):
            continue
        start, dash, end = span.partition('-')
        first, last = value(start), (value(end) if dash else value(start))
        if first is None or last is None:
            return f'values are {low} to {high}{named}; parts are *, a value or a range (1-5), with an optional /step'
        if first > last:
            return f'the range {span} goes from high to low'
    return None


def cron_too_frequent(schedule):
    """True when the schedule's minute field runs more often than every JOB_MIN_INTERVAL minutes."""
    fields = str(schedule or '').split()
    if len(fields) != 5:
        return False
    minutes = set()
    for part in fields[0].split(','):
        base, slash, step = part.partition('/')
        step = int(step) if step.isdigit() and int(step) > 0 else 1
        if base == '*':
            low, high = 0, 59
        elif '-' in base and all(n.isdigit() for n in base.split('-', 1)):
            low, high = (int(n) for n in base.split('-', 1))
        elif base.isdigit():
            low, high = int(base), (59 if slash else int(base))  # "5/10": from minute 5, every 10
        else:
            return False
        minutes.update(range(low, high + 1, step))
    ordered = sorted(minutes)
    if len(ordered) < 2:
        return False
    gaps = [b - a for a, b in zip(ordered, ordered[1:])] + [60 - ordered[-1] + ordered[0]]  # noqa: B905  # zip(strict=) needs Python 3.10; magehand supports 3.9
    return min(gaps) < JOB_MIN_INTERVAL


def duration_seconds(text):
    """Seconds in '90s', '10m' or '2h', or None."""
    match = re.fullmatch(r'(\d+)([smh])', str(text or ''))
    if not match or int(match.group(1)) == 0:
        return None
    return int(match.group(1)) * {'s': 1, 'm': 60, 'h': 3600}[match.group(2)]


def memory_mi(text):
    """MiB in '256Mi' or '1Gi', or None."""
    match = re.fullmatch(r'(\d+)(Mi|Gi)', str(text or ''))
    if not match or int(match.group(1)) == 0:
        return None
    return int(match.group(1)) * (1024 if match.group(2) == 'Gi' else 1)


def job_manifest(app, name, schedule, command, timeout, memory, timezone):
    """The CronJob for job `name`: the Deployment's image, env and security settings with `command`, and the
    settings the platform needs (no overlapping runs, deadlines, one retry, kept history). Its pods have their
    own labels, without app.kubernetes.io/name (the app's selector), so the app's Service never sends them
    requests whatever the job is called."""
    container, pod = app['container'], app['pod']
    labels = {JOB_LABEL: name, 'app.kubernetes.io/part-of': app['name'], 'app.kubernetes.io/component': 'job'}
    job = {'name': 'app', 'image': container.get('image') or f'ghcr.io/davidlarrimore/homelab-apps/{app["name"]}',
           'command': list(command)}
    for key in ('env', 'envFrom'):
        if container.get(key):
            job[key] = json.loads(json.dumps(container[key]))
    job['resources'] = {'requests': {'cpu': '10m', 'memory': f'{min(memory_mi(memory), 64)}Mi'},
                        'limits': {'memory': memory}}
    job['securityContext'] = json.loads(json.dumps(container.get('securityContext') or {
        'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True, 'capabilities': {'drop': ['ALL']}}))
    job['volumeMounts'] = [{'name': 'tmp', 'mountPath': '/tmp'}]  # nosec B108  # an emptyDir: the root is read-only
    spec = {'restartPolicy': 'Never', 'automountServiceAccountToken': False,
            'securityContext': json.loads(json.dumps(pod.get('securityContext') or {
                'runAsNonRoot': True, 'seccompProfile': {'type': 'RuntimeDefault'}})),
            'containers': [job], 'volumes': [{'name': 'tmp', 'emptyDir': {'sizeLimit': '256Mi'}}]}
    return {'apiVersion': 'batch/v1', 'kind': 'CronJob', 'metadata': {'name': name, 'labels': dict(labels)},
            'spec': {'schedule': schedule, 'timeZone': timezone, 'concurrencyPolicy': 'Forbid',
                     'startingDeadlineSeconds': JOB_START_DEADLINE, 'successfulJobsHistoryLimit': JOB_HISTORY,
                     'failedJobsHistoryLimit': JOB_HISTORY,
                     'jobTemplate': {'spec': {'backoffLimit': 1, 'activeDeadlineSeconds': timeout,
                                              'template': {'metadata': {'labels': labels}, 'spec': spec}}}}}


def kustomization_resources(text):
    """The resources of a kustomization.yaml's text (a list), or None when it is not a Kustomization."""
    try:
        spec = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(spec, dict) or not isinstance(spec.get('resources') or [], list):
        return None
    return [str(r) for r in spec.get('resources') or []]


# resources as a flow list, on one line or several: `resources: [a.yaml, b.yaml]`.
FLOW_RESOURCES = re.compile(r'^resources:[ \t]*\[(?P<items>[^\]]*)\]', re.MULTILINE)


def flow_items(match):
    try:
        items = yaml.safe_load('[' + match.group('items') + ']')
    except yaml.YAMLError:
        return None
    return [str(r) for r in items] if isinstance(items, list) else None


def add_resource(text, entry):
    """kustomization.yaml's text with `entry` added to resources, keeping its comments and layout (a flow list
    is rewritten on one line). edit_kustomization checks the result."""
    flow = FLOW_RESOURCES.search(text)
    if flow:
        items = flow_items(flow)
        if items is None:
            return text
        return text[:flow.start()] + 'resources: [' + ', '.join(items + [entry]) + ']' + text[flow.end():]
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if not re.match(r'^resources:\s*(#.*)?$', line.rstrip('\n')):
            continue
        last, indent = i, '  '
        for j in range(i + 1, len(lines)):
            stripped = lines[j].strip()
            if stripped.startswith('-') and lines[j][:1] in (' ', '-'):
                last, indent = j, lines[j][:len(lines[j]) - len(lines[j].lstrip())]
            elif stripped and not stripped.startswith('#'):
                break
        if not lines[last].endswith('\n'):
            lines[last] += '\n'
        lines.insert(last + 1, f'{indent}- {entry}\n')
        return ''.join(lines)
    return text + ('\n' if text and not text.endswith('\n') else '') + f'resources:\n  - {entry}\n'


def remove_resource(text, entry):
    """kustomization.yaml's text without `entry` in resources. edit_kustomization checks the result."""
    flow = FLOW_RESOURCES.search(text)
    if flow:
        items = flow_items(flow)
        if items is None:
            return text
        return text[:flow.start()] + 'resources: [' + ', '.join(i for i in items if i != entry) + ']' + text[flow.end():]
    return ''.join(line for line in text.splitlines(keepends=True)
                   if not re.match(r'^\s*-\s*["\']?' + re.escape(entry) + r'["\']?\s*(#.*)?$', line.rstrip('\n')))


def edit_kustomization(text, entry, add=True):
    """kustomization.yaml's text with `entry` added to (or removed from) resources, or None when the edit
    would change anything else: every other resource and key must come out the same."""
    try:
        before = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return None
    old = kustomization_resources(text)
    if not isinstance(before, dict) or old is None or (entry in old) == add:
        return None
    new = (add_resource if add else remove_resource)(text, entry)
    try:
        after = yaml.safe_load(new) or {}
    except yaml.YAMLError:
        return None
    wanted = old + [entry] if add else [r for r in old if r != entry]
    rest = lambda spec: {k: v for k, v in spec.items() if k != 'resources'}  # noqa: E731
    if not isinstance(after, dict) or kustomization_resources(new) != wanted or rest(after) != rest(before):
        return None
    return new


def deploy_documents(local, zone=''):
    """(file, document) for every YAML document in deploy/base, dev and prod; with zone='fetch', in the fetch zone's
    deploy/fetch/base, dev and prod instead."""
    for part in DEPLOY_DIRS:
        part = f'{zone}/{part}' if zone else part  # noqa: PLW2901
        for path in sorted((local / part).glob('*.y*ml')) if (local / part).is_dir() else ():
            try:
                docs = list(yaml.safe_load_all(path.read_text()))
            except (OSError, yaml.YAMLError):
                continue  # load_app and check_deploy_files report a file that isn't YAML
            for doc in docs:
                if isinstance(doc, dict):
                    yield f'{DEPLOY}/{part}/{path.name}', doc


def cronjob_parts(doc):
    """(CronJob spec, Job spec, pod spec, first container) of a CronJob document, each {} when missing."""
    spec = doc.get('spec') or {}
    job = (spec.get('jobTemplate') or {}).get('spec') or {}
    pod = (job.get('template') or {}).get('spec') or {}
    return spec, job, pod, ((pod.get('containers') or [{}])[0] or {})


def fetch_secret_refs(pod):
    """Names of the Secrets a pod spec reads: env valueFrom, envFrom and secret volumes (projected ones too)."""
    names = set()
    for c in (pod.get('containers') or []) + (pod.get('initContainers') or []):
        for e in (c or {}).get('env') or []:
            ref = ((e or {}).get('valueFrom') or {}).get('secretKeyRef') or {}
            if ref:
                names.add(str(ref.get('name')))
        for e in (c or {}).get('envFrom') or []:
            if (e or {}).get('secretRef'):
                names.add(str(e['secretRef'].get('name')))
    for v in pod.get('volumes') or []:
        if (v or {}).get('secret'):
            names.add(str(v['secret'].get('secretName')))
        for source in ((v or {}).get('projected') or {}).get('sources') or []:
            if (source or {}).get('secret'):
                names.add(str(source['secret'].get('name')))
    return names


FETCH_SECRET = 'queue-connection'


def check_jobs(app, catalog):
    """Rules for the CronJobs (and bare Jobs) in a checkout's deploy/, and in its fetch zone's deploy/fetch/: the
    settings the platform needs, the app's own image, Secrets that exist (a fetcher: only its queue's), pods the
    app's Service doesn't select, and listed in the base."""
    if app.get('where') != DEPLOY or not app.get('root'):
        return []
    local = pathlib.Path(app['root']) / DEPLOY
    found = []
    own = r'ghcr\.io/davidlarrimore/homelab-apps/' + re.escape(app['name']) + r'(@sha256:[0-9a-f]{64})?'
    for zone in ('', FETCH_DIR):
        base = f'{zone}/base' if zone else 'base'
        kustomization = local / base / 'kustomization.yaml'
        listed = kustomization_resources(kustomization.read_text()) if kustomization.is_file() else None
        found += check_job_documents(app, catalog, deploy_documents(local, zone), own, base, listed, fetch=bool(zone))
    return found


def check_job_documents(app, catalog, documents, own, base, listed, fetch=False):
    """check_jobs for one set of documents: the app's (base/, dev/, prod/) or its fetch zone's."""
    found = []
    for where, doc in documents:
        kind, name = doc.get('kind'), str((doc.get('metadata') or {}).get('name') or '')
        if kind == 'Job':
            found.append(finding('warning', where, f'Job {name}: one-off Jobs are not supported yet (it runs once, '
                                 'when first synced, and Argo CD keeps re-creating it); scheduled work is a CronJob '
                                 '(`magehand job add`)', JOB_SEE))
            continue
        if kind != 'CronJob':
            continue
        spec, job, pod, container = cronjob_parts(doc)
        label = f'CronJob {name}'
        if not JOB_NAME.match(name):
            found.append(finding('error', where, f'{label}: a job name is lowercase letters, digits and dashes, '
                                 'starting with a letter (at most 52)', JOB_SEE))
        problem = cron_problem(spec.get('schedule'))
        if problem:
            found.append(finding('error', where, f'{label}: schedule {problem}', JOB_SEE))
        elif cron_too_frequent(spec.get('schedule')):
            found.append(finding('warning', where, f'{label}: runs more often than every {JOB_MIN_INTERVAL} '
                                 'minutes; a loop in a worker suits that better than a new pod each time', JOB_SEE))
        if spec.get('concurrencyPolicy') != 'Forbid':
            found.append(finding('error', where, f'{label}: concurrencyPolicy: Forbid is required: without it a '
                                 'slow run and the next one run at the same time', JOB_SEE))
        if not spec.get('startingDeadlineSeconds'):
            found.append(finding('error', where, f'{label}: startingDeadlineSeconds is required: without it the '
                                 'controller stops scheduling the job for good after 100 missed runs', JOB_SEE))
        if spec.get('suspend') is False:
            found.append(finding('error', where, f'{label}: remove `suspend: false`: the platform suspends a dev '
                                 "app's jobs while it sleeps, and with the field written Argo CD undoes that, so "
                                 'the job starts without its database and fails. Leave `suspend` out; '
                                 '`suspend: true` switches a job off', JOB_SEE))
        if not job.get('activeDeadlineSeconds'):
            found.append(finding('error', where, f'{label}: jobTemplate.spec.activeDeadlineSeconds (the timeout) is '
                                 'required: with Forbid, a run that hangs blocks every later run', JOB_SEE))
        if job.get('backoffLimit') is None or int(job.get('backoffLimit') or 0) > 2:
            found.append(finding('error', where, f'{label}: jobTemplate.spec.backoffLimit 0 to 2 is required (the '
                                 'default, 6, retries a failing run for hours)', JOB_SEE))
        image = str(container.get('image') or '')
        if not re.fullmatch(own, image):
            found.append(finding('error', where, f'{label}: image {image or "(none)"}: a job runs the app\'s own image '
                                 f'(ghcr.io/davidlarrimore/homelab-apps/{app["name"]}, without a digest)', JOB_SEE))
        if fetch:
            # A fetcher holds no credential but its queue's (homelab docs/fetch-zones.md); the app's blocks
            # and their Secrets are in the app's namespace, out of its reach.
            other = sorted(fetch_secret_refs(pod) - {FETCH_SECRET})
            if other:
                found.append(finding('error', where, f'{label}: a fetcher may read only its queue\'s Secret '
                                     f'{FETCH_SECRET} (it reads {", ".join(other)})', 'fetch'))
            if where.startswith(f'{DEPLOY}/{base}/') and listed is not None and where.rsplit('/', 1)[1] not in listed:
                found.append(finding('error', where, f'{label}: not in {DEPLOY}/{base}/kustomization.yaml resources, '
                                     'so it is never deployed', JOB_SEE))
            continue
        labels = ((job.get('template') or {}).get('metadata') or {}).get('labels') or {}
        selector = app.get('selector') or {}
        if selector and all(labels.get(k) == v for k, v in selector.items()):
            found.append(finding('error', where, f'{label}: its pods carry the Deployment\'s labels '
                                 f'({", ".join(f"{k}={v}" for k, v in selector.items())}), so the app\'s Service would '
                                 'send requests to a job; give them their own (`magehand job add` does)', JOB_SEE))
        found += env_findings(app, container, where, catalog)
        if where.startswith(f'{DEPLOY}/{base}/') and listed is not None and where.rsplit('/', 1)[1] not in listed:
            found.append(finding('error', where, f'{label}: not in deploy/base/kustomization.yaml resources, so it '
                                 'is never deployed', JOB_SEE))
    return found


RAILWAY_NOT = {  # the lab features a Railway app doesn't have: what it has instead
    'job': 'scheduled work is a `jobs:` entry in deploy/app.yaml (NAME: {schedule: "0 3 * * *", command: "..."}), '
           'which the platform runs as a Railway cron service, at least 5 minutes apart',
    'fetch': 'fetch zones are a lab feature',
    'icon': "it has no tile in the lab's app library",
    'bucket': "its buckets are on R2 and set up by the platform's Railway reconciler",
}


def job_app(named=None, command='job'):
    """The app of this checkout, from its deploy/: `magehand job` edits and lists that app's jobs only."""
    here = app_repo_here()
    if not here:
        die(f"run `magehand {command}` inside the app's repo: its jobs are files in that repo's deploy/base")
    if named and named != here:
        die(f"this checkout is {here}'s code: `magehand {command}` works only on {here}'s jobs, not {named}'s")
    not_on_railway(command, here, RAILWAY_NOT[command])
    app = app_here(here)
    if app.get('where') != DEPLOY or not app.get('root'):
        die(f'{here} has no deploy/ with a base in this checkout: its jobs go in deploy/base next to the Deployment')
    return app


def local_jobs(app):
    """The CronJobs in the checkout's deploy/ as rows: name, file, schedule, time zone, command."""
    rows = []
    for where, doc in deploy_documents(pathlib.Path(app['root']) / DEPLOY):
        if doc.get('kind') == 'CronJob':
            spec, _, _, container = cronjob_parts(doc)
            rows.append({'name': str((doc.get('metadata') or {}).get('name') or ''), 'file': where,
                         'schedule': spec.get('schedule'), 'timezone': spec.get('timeZone') or 'UTC',
                         'command': container.get('command') or container.get('args') or []})
    return rows


def job_runs(jobs, cronjob):
    """The finished and running Jobs of `cronjob`, newest first: name, state, start, seconds."""
    runs = []
    for job in jobs:
        meta = job.get('metadata') or {}
        if not any(o.get('kind') == 'CronJob' and o.get('name') == cronjob for o in meta.get('ownerReferences') or []):
            continue
        status = job.get('status') or {}
        failed = next((c for c in status.get('conditions') or []
                       if c.get('type') == 'Failed' and c.get('status') == 'True'), None)
        state = 'ok' if status.get('succeeded') else 'failed' if failed else 'pending'
        end = status.get('completionTime') or (failed or {}).get('lastTransitionTime')
        runs.append({'job': meta.get('name'), 'state': state, 'started': status.get('startTime'),
                     'seconds': seconds_between(status.get('startTime'), end) if end else None})
    return sorted(runs, key=lambda r: r['started'] or '', reverse=True)


def job_rows(local, cluster):
    """The checkout's jobs with what dev has (cluster: kubectl's JSON of cronjobs and jobs, or None)."""
    rows = {r['name']: dict(r, dev=None) for r in local}
    items = (cluster or {}).get('items') or []
    jobs = [i for i in items if i.get('kind') == 'Job']
    for cron in (i for i in items if i.get('kind') == 'CronJob'):
        name = (cron.get('metadata') or {}).get('name')
        status, spec = cron.get('status') or {}, cron.get('spec') or {}
        row = rows.setdefault(name, {'name': name, 'file': None, 'schedule': spec.get('schedule'),
                                     'timezone': spec.get('timeZone') or 'UTC', 'command': [], 'dev': None})
        row['dev'] = {'suspended': bool(spec.get('suspend')), 'last_schedule': status.get('lastScheduleTime'),
                      'last_success': status.get('lastSuccessfulTime'), 'active': len(status.get('active') or []),
                      'runs': job_runs(jobs, name)}
    return sorted(rows.values(), key=lambda r: r['name'])


def when(stamp):
    """YYYY-MM-DD HH:MMZ of a Kubernetes timestamp."""
    return f'{stamp[:10]} {clock(stamp)}' if stamp else 'never'


def job_add(a, app, base):
    command = list(getattr(a, 'cmd', None) or [])
    if not command:
        usage('job', 'give the command after --, e.g. magehand job add collect --schedule "15 6 * * *" '
                     '-- python -m jobs.collect')
    if not JOB_NAME.match(a.name):
        usage('job', f'job name {a.name!r}: lowercase letters, digits and dashes, starting with a letter (at most 52)')
    problem = cron_problem(a.schedule)
    if problem:
        usage('job', f'--schedule {problem}')
    timeout = duration_seconds(a.timeout)
    if not timeout:
        usage('job', f'--timeout {a.timeout!r}: a number with s, m or h (90s, 10m, 2h)')
    mi = memory_mi(a.memory)
    if not mi or mi > JOB_MAX_MEMORY_MI:
        usage('job', f'--memory {a.memory!r}: Mi or Gi, at most {JOB_MAX_MEMORY_MI}Mi (a container\'s limit)')
    try:
        import zoneinfo
        zoneinfo.ZoneInfo(a.timezone)
    except (ImportError, ValueError, LookupError, OSError):
        usage('job', f'--timezone {a.timezone!r}: an IANA zone such as Etc/UTC or America/New_York')
    if any(r['name'] == a.name for r in local_jobs(app)):
        die(f'job {a.name} exists: edit its file, or `magehand job rm {a.name}` first')
    path = base / f'job-{a.name}.yaml'
    if path.exists():
        die(f'{DEPLOY}/base/{path.name} exists: pick another name or remove the file')
    if cron_too_frequent(a.schedule):
        print(f'warning: {a.schedule!r} runs more often than every {JOB_MIN_INTERVAL} minutes', file=sys.stderr)
    manifest = job_manifest(app, a.name, a.schedule, command, timeout, a.memory, a.timezone)
    pod_labels = manifest['spec']['jobTemplate']['spec']['template']['metadata']['labels']
    selector = app.get('selector') or {}
    if selector and all(pod_labels.get(k) == v for k, v in selector.items()):
        die(f'the Deployment selects pods by {", ".join(f"{k}={v}" for k, v in selector.items())}, which a job\'s '
            "pods would match, so the app's Service would send them requests: select the app's pods by "
            'app.kubernetes.io/name')
    # Every check before any write: the kustomization edit is made (and verified) first, written last.
    kustomization = base / 'kustomization.yaml'
    listed = new = None
    if kustomization.is_file():
        new = edit_kustomization(kustomization.read_text(), path.name)
        if new is None:
            die(f'could not add {path.name} to {DEPLOY}/base/kustomization.yaml without changing its other '
                'resources (an unusual layout): nothing written. Add the job by hand, or write resources as a '
                'block list (`resources:` then `  - deployment.yaml` lines)')
        listed = f'{DEPLOY}/base/kustomization.yaml'
    header = (f'# Job {a.name}: written by `magehand job add`. Edit it freely; `magehand check` checks it.\n'
              f'# The app\'s image and env with another command; `magehand job ls` shows its runs in dev.\n')
    path.write_text(header + yaml.safe_dump(manifest, sort_keys=False, default_flow_style=False))
    if new is not None:
        kustomization.write_text(new)
    step = '`magehand check`, then commit and merge: the platform deploys it to dev with the rest of deploy/'
    if a.json:
        print(json.dumps({'action': 'add', 'job': a.name, 'file': f'{DEPLOY}/base/{path.name}', 'kustomization': listed,
                          'schedule': a.schedule, 'timezone': a.timezone, 'command': command,
                          'timeout_seconds': timeout, 'memory': a.memory, 'next': step}, indent=1))
        return
    print(f'wrote {DEPLOY}/base/{path.name}: {a.schedule} ({a.timezone}), {shlex.join(command)}, '
          f'timeout {a.timeout}, memory {a.memory}')
    print(f'added it to {listed}' if listed else
          f'warning: no {DEPLOY}/base/kustomization.yaml: list {path.name} in the base\'s resources', file=sys.stderr)
    print(next_line(step))


def job_rm(a, app, base):
    path = base / f'job-{a.name}.yaml'
    if not path.is_file():
        names = [r['name'] for r in local_jobs(app)]
        close = difflib.get_close_matches(a.name, names, n=1)
        die(f'no {DEPLOY}/base/{path.name}' + (f"; did you mean '{close[0]}'?" if close else '')
            + (f' (jobs: {", ".join(names)}; a job not written by `job add` is removed by hand)' if names else ''))
    kustomization = base / 'kustomization.yaml'
    listed = new = None
    if kustomization.is_file():
        text = kustomization.read_text()
        if path.name in (kustomization_resources(text) or []):
            new = edit_kustomization(text, path.name, add=False)
            if new is None:
                die(f'could not take {path.name} out of {DEPLOY}/base/kustomization.yaml without changing its other '
                    'resources: nothing removed. Remove the file and its entry by hand')
            listed = f'{DEPLOY}/base/kustomization.yaml'
    path.unlink()
    if new is not None:
        kustomization.write_text(new)
    step = 'commit and merge: that removes the CronJob from dev (its finished runs go with it)'
    if a.json:
        print(json.dumps({'action': 'rm', 'job': a.name, 'file': f'{DEPLOY}/base/{path.name}', 'kustomization': listed,
                          'next': step}))
        return
    print(f'removed {DEPLOY}/base/{path.name}' + (f' and its line in {listed}' if listed else ''))
    print(next_line(step))


def job_ls(a, app):
    namespace = f'{app["name"]}-dev'
    cluster, why = (None, '--no-cluster') if a.no_cluster else kubectl_json('cronjobs,jobs', '-n', namespace)
    absent = no_cluster(why)  # a laptop: the platform's published copy instead, else say where the runs are
    source, as_of = 'cluster', None
    if absent:
        repo = origin_repo(app['root'])
        published, missing = platform_status(repo) if repo else (None, 'this checkout has no GitHub origin')
        if published:
            cluster, source, as_of = {'items': published['envs']['dev']}, 'platform', published['as_of']
        else:
            absent = f'{absent}; {missing}'
    rows = job_rows(local_jobs(app), cluster)
    failed = [run['job'] for row in rows for run in ((row['dev'] or {}).get('runs') or [])[:1] if run['state'] == 'failed']
    stale = bool(as_of) and (seconds_between(as_of, time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())) or 0) > PLATFORM_STATUS_STALE
    logs = (f'`kubectl -n {namespace} logs job/{failed[0]}`' if source == 'cluster' else
            'ask Gimli on Slack for its logs (this machine has no cluster access)') if failed else None
    step = ('`magehand job add NAME --schedule CRON -- COMMAND`' if not rows else
            f'read why its last run failed: {logs}' if failed else
            "the platform's status is over 2 hours old: tell the owner (the lab's publish-status timer stopped?)"
            if stale else RUNS_ELSEWHERE if cluster is None and absent else None)
    if a.json:
        print(json.dumps({'app': app['name'], 'namespace': namespace,
                          'cluster': f'published by the platform as of {as_of}' if source == 'platform' else
                          absent or why or 'read', 'source': source, 'as_of': as_of, 'stale': stale, 'jobs': rows,
                          'next': step}, indent=1))
        return
    if not rows:
        print(f'{app["name"]} has no jobs')
        print(next_line(step))
        return
    if source == 'platform':
        print(f"dev as the platform published it at {clock(as_of)} (this machine has no cluster access)"
              + (': OVER 2 HOURS OLD' if stale else ''))
    for row in rows:
        where = row['file'] or 'in dev only: not in this checkout\'s deploy/ (removed on this branch?)'
        command = shlex.join(map(str, row['command'])) if row['command'] else '-'
        print(f'{row["name"]}: {row["schedule"]} ({row["timezone"]}), {command} [{where}]')
        dev = row['dev']
        if cluster is None:
            print(f'  dev: not checked ({absent or why})')
        elif dev is None:
            print('  dev: not deployed yet (it deploys when merged)')
        else:
            state = 'suspended' if dev['suspended'] else f'{dev["active"]} running' if dev['active'] else 'idle'
            print(f'  dev: {state}; last run {when(dev["last_schedule"])}, last success {when(dev["last_success"])}')
            for run in dev['runs']:
                took = f', {run["seconds"]}s' if run['seconds'] is not None else ''
                print(f'    {STATUS_MARK[run["state"]]} {run["job"]} {when(run["started"])}{took}')
            if dev['runs'] and source == 'cluster':
                print(f'  logs: kubectl -n {namespace} logs job/{dev["runs"][0]["job"]}')
    print(next_line(step))


# --- pr ready: the one step of the review routine that can fail silently ---------------------------
# A write magehand makes as the user, through gh: it marks a green PR ready for review and requests
# the homelab bot, then reads the PR back, because a request can leave GitHub recording nobody (a bot that
# isn't a collaborator: #44; `gh pr edit --add-reviewer` even exits 0 then). The request goes through REST:
# `gh pr edit`'s GraphQL query fails now and then ("Something went wrong while executing your query").

PR_FIELDS = 'number,url,state,isDraft,headRefOid,author,statusCheckRollup,reviewRequests,body'
ANSWER_FIELDS = 'number,url,state,headRefOid,author'  # no reviewRequests: it needs read:org (see cmd_pr)


def requested(pr):
    """Whether the homelab bot is among the PR's requested reviewers."""
    return any((r.get('login') or '').lower() == bot_login().lower() for r in pr.get('reviewRequests') or [])


# --- spec: the Requirements Owner's check and verify, asked for ----------------
# The development model (homelab-apps docs/platform/development-model.md, `magehand guide development-model`): spec, check, plan, build, verify. `spec check`
# and `spec verify` ask the lab's Requirements Owner for the two judgements a person or agent waits on: one
# comment as you (`/spec check` on an issue, `/spec verify` on a PR), and the homelab bot answers on the same issue or PR
# with a line that names that comment. Reads only after that one write.

SPEC_POLL = 20          # seconds between reads of the answer
SPEC_READ_TIMEOUT = 30  # seconds one GitHub call may take
SPEC_TIMEOUT = 45       # minutes, by default: a check takes 1-3, but it waits its turn behind reviews
SPEC_REPLY_MARK = '<!-- spec-reply to='
SPEC_VERDICT = re.compile(r'\*\*Spec (?:check|verify)(?::\s*`([a-z_]+)`)?')
SPEC_PASS = {'check': 'ready', 'verify': 'met'}
SPEC_READY = re.compile(r'\*\*Spec check:\s*`ready`')
# A `/spec verify` the homelab bot hasn't answered this many minutes after it was asked is taken as lost, and asked again;
# until then another `spec verify` waits on it (a second run would judge the same thing twice: davidlarrimore-dot-com
# #74 and #76). Twice the default wait, so a run that timed out and is started again still finds it.
SPEC_PENDING = 2 * SPEC_TIMEOUT
SPEC_COMMENTS = 'comments(last:100){nodes{databaseId author{login} body createdAt}}'


def spec_verify_query(number, issues):
    """One GraphQL read for `spec verify`: the PR's comments, and each closed issue's last edit and comments. A
    `fixes #N` can name a PR, where `issue(number:)` is an error that would stop every run (magehand#175's review):
    issueOrPullRequest gives a PR as {}, which has nothing to check."""
    parts = [f'pr:pullRequest(number:{int(number)}){{{SPEC_COMMENTS}}}']
    parts += [f'i{int(n)}:issueOrPullRequest(number:{int(n)}){{... on Issue{{lastEditedAt {SPEC_COMMENTS}}}}}'
              for n in issues]
    return ('query($owner:String!,$repo:String!){repository(owner:$owner,name:$repo){' + ' '.join(parts) + '}}')


def spec_edited_after_ready(issue):
    """(edited, checked) when the issue's text was edited after the homelab bot's last `ready` check of it, else None. Verify
    holds a PR to the spec as it was when checked ready, so a later edit is judged only after a new check (the
    development model's "A ready spec is frozen"). An issue never checked ready isn't this rule's to stop."""
    ready = [c.get('createdAt') or '' for c in ((issue or {}).get('comments') or {}).get('nodes') or []
             if login_of((c or {}).get('author')) == bot_login().lower() and SPEC_READY.search((c or {}).get('body') or '')]
    edited = (issue or {}).get('lastEditedAt')
    return (edited, max(ready)) if ready and edited and edited > max(ready) else None


def spec_unanswered(comments, mode, now):
    """(id, asked at) of the latest `/spec MODE` among a PR's or issue's comments when the homelab bot hasn't answered it and
    it is less than SPEC_PENDING minutes old at `now` (epoch seconds), else None."""
    asked = [c for c in comments or [] if ((c or {}).get('body') or '').strip() == f'/spec {mode}'
             and login_of(c.get('author')) != bot_login().lower() and c.get('databaseId')]
    if not asked:
        return None
    last = max(asked, key=lambda c: c.get('createdAt') or '')
    answered = any(login_of((c or {}).get('author')) == bot_login().lower()
                   and ((c or {}).get('body') or '').startswith(f'{SPEC_REPLY_MARK}{last["databaseId"]} -->')
                   for c in comments)
    cutoff = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now - 60 * SPEC_PENDING))
    return None if answered or (last.get('createdAt') or '') < cutoff else (last['databaseId'], last['createdAt'])


def spec_answer(comments, asked):
    """The bot's answer to the command comment `asked` among these comments, or None."""
    for c in comments:
        if login_of(c.get('user')) == bot_login().lower() and (c.get('body') or '').startswith(f'{SPEC_REPLY_MARK}{asked} -->'):
            return c
    return None


def spec_next(mode, number, verdict):
    """The step after an answer."""
    if verdict == SPEC_PASS[mode]:
        return (f'label #{number} `autopilot` for the builder, or build it yourself with each requirement mapped in the '
                'PR description' if mode == 'check' else f'`magehand pr watch {number}`')
    if verdict is None:
        return f'the answer says why it could not judge; `magehand spec {mode} {number}` again later'
    return (f'change the spec as the answer says, then `magehand spec check {number}` again' if mode == 'check' else
            f'fix what the answer lists, push, then `magehand pr ready {number}` (the homelab bot verifies the new head); for '
            f'a spec_defect with nothing to push, `magehand spec verify {number}` again once the spec is fixed')


def spec_verify_ready(a, number, repo, pr, since, where=None):
    """Before `/spec verify` on PR `number`: (the id of an earlier `/spec verify` still unanswered, and the time to
    read its answer from), or (None, since) to ask. It stops, without asking, when an issue the PR closes was edited
    after its last `ready` check: verify would judge the old text (davidlarrimore-dot-com#74 and #76). `where` is
    put in its --json (whether the command is answered in this repo: cmd_spec)."""
    closes = sorted({int(n) for n in CLOSING.findall(pr.get('body') or '')})
    owner, name = repo.split('/', 1)
    found, err = gh_query('api', 'graphql', '-f', f'query={spec_verify_query(number, closes)}', '-f', f'owner={owner}',
                          '-f', f'repo={name}')
    data = ((found or {}).get('data') or {}).get('repository') if not err else None
    if not data or not data.get('pr'):
        die(f"cannot read PR #{number}'s comments and the edits of the issues it closes: "
            f'{err or (found or {}).get("errors") or "no data"}; `magehand spec verify {number}` again')
    edited = [(n, spec_edited_after_ready(data.get(f'i{n}'))) for n in closes]
    edited = [(n, times) for n, times in edited if times]
    if edited:
        why = 'not asked: ' + '; '.join(f'issue #{n} was edited at {clock(at)}, after its last `ready` check ({clock(ok)})'
                                        for n, (at, ok) in edited)
        why += ', and verify holds the PR to the spec as it was checked ready'
        checks = ' and '.join(f'`magehand spec check {n}`' for n, _ in edited)
        step = f'{checks} (until it says `ready`), then `magehand spec verify {number}` again'
        if a.json:
            print(json.dumps({'number': number, 'mode': 'verify', 'verdict': None, 'answer': None, 'url': pr['url'],
                              'why': why, 'check': [n for n, _ in edited], **(where or {}), 'next': step}))
        else:
            print(f'#{number}: {why}')
            print(next_line(step))
        sys.exit(1)
    pending = spec_unanswered((data['pr'].get('comments') or {}).get('nodes'), 'verify', time.time())
    if pending is None:
        return None, since
    asked, at = pending
    print(f'{time.strftime("%H:%M")} #{number} ({repo}) has a `/spec verify` from {clock(at)} with no answer yet; '
          'waiting for that one instead of asking again', file=sys.stderr, flush=True)
    fmt = '%Y-%m-%dT%H:%M:%SZ'
    return asked, (datetime.datetime.strptime(at, fmt) - datetime.timedelta(seconds=60)).strftime(fmt)


# Where the homelab bot answers a spec command (allspark's hint_comment; homelab#1505, #1506): `/spec check` and
# `/spec verify` in an app's code repo (allspark's is_app_repo: homelab-apps' apps/*/app.yaml names it as an app's
# `source: {repo:}`, or it is the repo of an app the production register has on Railway, or moving there), and
# `/spec check` in homelab too. Anywhere else nothing answers, and a run would wait its whole --timeout for nothing.
SPEC_ALSO = {'check': ('homelab',), 'verify': ()}  # platform repos answered besides the app repos
SPEC_NEVER = ('homelab', 'homelab-apps', 'allspark')  # allspark's NOT_APP_REPOS: never an app's code repo
SPEC_REGISTER = 'platform/prod-apps/apps.yaml'  # the production register, in homelab


def spec_railway_repos():
    """({repo name, lowercased} of every app the production register has on Railway or moving there, None), or
    (None, why) when the register can't be read. GitHub answers 404 for a private repo the token can't see, so an
    absent register is a failed read (as read_register_live), never "no Railway apps"; so is an empty one (the
    contents API gives a file over 1 MB with no content)."""
    text, err = file_at(f'{OWNER}/homelab', SPEC_REGISTER, 'main')
    if err or not (text or '').strip():
        return None, f'homelab {SPEC_REGISTER}: {err or "not found or empty (can gh read homelab? `gh auth status`)"}'
    try:
        register = yaml.safe_load(text)
    except yaml.YAMLError:
        register = None
    if not isinstance(register, dict):
        return None, f'homelab {SPEC_REGISTER} is not a map of apps'
    return {str(e.get('repo') or app).lower() for app, e in register.items() if isinstance(e, dict) and
            (e.get('host') == 'railway' or e.get('moving_to') == 'railway')}, None


def spec_source(spec):
    """The `source: {repo:}` of an app.yaml's parsed text, lowercased, or None."""
    src = spec.get('source') if isinstance(spec, dict) else None
    repo = src.get('repo') if isinstance(src, dict) else None
    return repo.lower() if isinstance(repo, str) else None


def spec_answered(repo, mode):
    """(answered, why) for `/spec MODE` in `repo` (owner/name): (True, None) where the homelab bot answers it, (False, why)
    where it never will, and (None, why) when that couldn't be read (the caller asks anyway and says so: a failed
    read never stops a check that may be answered). Reads what allspark's is_app_repo does, from GitHub's main,
    cheapest first: the app.yaml named after the repo (most apps), the production register (one file), then every
    registration (an app registered under another name; 2 calls and one per app)."""
    global APPS_DIR
    owner, _, name = repo.partition('/')
    name = name.lower()
    if owner.lower() != OWNER.lower():  # the registrations name repos of OWNER's; whether the homelab bot hears another's
        return None, f'{repo} is not one of {OWNER}\'s repos, which the registrations name'  # isn't known here
    if name in SPEC_ALSO[mode]:
        return True, None
    if name in SPEC_NEVER:
        return False, f'{name} is a platform repo, not an app\'s code repo'
    text, _ = file_at(APPS_REPO, f'apps/{name}/app.yaml', 'main')
    try:
        if text and spec_source(yaml.safe_load(text)) == name:
            return True, None
    except yaml.YAMLError:
        pass  # the full read below decides
    unread = []
    railway, err = spec_railway_repos()
    if railway is None:
        unread.append(err)
    elif name in railway:
        return True, None
    # GitHub's main, never a local homelab-apps checkout (--apps-dir): one behind main would make a new app's repo a
    # firm "not answered", which skips its spec check instead of only waiting for it.
    saved, APPS_DIR = APPS_DIR, None
    try:
        apps = registered_apps()
    finally:
        APPS_DIR = saved
    if apps is None:
        unread.append("homelab-apps' app registrations (apps/*/app.yaml)")
    elif any(isinstance(src, str) and src.lower() == name for src in apps.values()):
        return True, None
    if unread:
        return None, 'could not read ' + '; '.join(unread)
    return False, (f'{name} is not an app\'s code repo: no homelab-apps apps/*/app.yaml names it as its source, '
                   'and the production register has no Railway app there')


def spec_where(mode):
    """Where the homelab bot answers `/spec MODE`, in words."""
    also = SPEC_ALSO[mode]
    return "an app's code repo" + (' and in ' + ', '.join(also) if also else ' only')


def spec_unanswered_step(mode, number):
    """What to do instead, where `/spec MODE` isn't answered."""
    if mode == 'check':
        return ("judge the spec yourself against the development model's Check (`magehand guide development-model`): "
                'buildable as written, by one PR, now; nothing was posted')
    return (f"check each requirement against its change and test in PR #{number}'s `## Requirements` yourself; "
            f"the homelab bot's code review (`magehand pr ready {number}`) still reads the PR; nothing was posted")


def cmd_spec(a):
    mode, number = a.spec_action, a.number
    if a.timeout is not None and a.timeout <= 0:
        usage('spec', '--timeout is minutes, more than 0')
    kind = 'issue' if mode == 'check' else 'pr'
    item, err = gh_query(kind, 'view', str(number), '--json', 'number,url,state' + (',body' if kind == 'pr' else ''))
    if err:
        die(f'cannot read {kind} #{number}: {err}' + (' (`magehand spec check` is for an issue, `spec verify` for a PR)'
                                                       if 'Could not resolve' in err or 'not found' in err else
                                                       ' (`gh auth status`; is it in this repo?)'))
    repo = '/'.join(item['url'].split('/')[3:5])
    answered, unsure = spec_answered(repo, mode)
    where = {'answered': answered, 'unconfirmed': unsure if answered is None else None}  # in every --json result
    if answered is False:  # nothing would answer: say so now, post nothing (homelab#1506)
        why = f'not asked: the homelab bot answers `/spec {mode}` in {spec_where(mode)}, and {unsure}'
        step = spec_unanswered_step(mode, number)
        if a.json:
            print(json.dumps({'number': number, 'mode': mode, 'verdict': None, 'answer': None, 'url': item['url'],
                              **where, 'why': why, 'next': step}))
        else:
            print(f'#{number} ({repo}): {why}')
            print(next_line(step))
        sys.exit(1)
    if answered is None:
        print(f'{time.strftime("%H:%M")} could not confirm the homelab bot answers `/spec {mode}` in {repo} ({unsure}); '
              'asking anyway', file=sys.stderr, flush=True)
    since = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 60))
    bot_login()  # known before anything is posted: the wait reads its answers by it
    asked = None
    if mode == 'verify':
        asked, since = spec_verify_ready(a, number, repo, item, since, where)
    if asked is None:
        try:
            code, out, err = gh_cli('api', f'repos/{repo}/issues/{number}/comments', '-f', f'body=/spec {mode}', '--jq',
                                    '.id', timeout=SPEC_READ_TIMEOUT)
        except subprocess.TimeoutExpired:  # GitHub may have taken it: asking again could start a second run
            die(f'posting `/spec {mode}` on #{number} got no answer from GitHub, so it may or may not be there: look at '
                f'{item["url"]} before asking again (its answer will appear there if it was posted)')
        if code != 0 or not out.strip().isdigit():
            die(f'could not post `/spec {mode}` on #{number}: {err or "gh failed"}')
        asked = int(out.strip())
        print(f'{time.strftime("%H:%M")} asked for the spec {mode} of #{number} ({repo}); waiting for its answer',
              file=sys.stderr, flush=True)
    deadline = time.monotonic() + 60 * (a.timeout or SPEC_TIMEOUT)
    answer = None
    # --timeout bounds the whole wait: each sleep and each read gets only the time left (magehand#130's review).
    while answer is None and deadline - time.monotonic() > 1:
        time.sleep(min(SPEC_POLL, max(0, deadline - time.monotonic() - 1)))
        left = deadline - time.monotonic()
        if left <= 1:
            break
        try:
            code, out, err = gh_cli('api', f'repos/{repo}/issues/{number}/comments?since={since}&per_page=100',
                                    timeout=max(1, min(SPEC_READ_TIMEOUT, left)))
            comments = json.loads(out) if code == 0 else None
        except (subprocess.TimeoutExpired, ValueError):
            code, comments, err = 1, None, 'no answer, or not JSON'
        if comments is None:
            print(f'{time.strftime("%H:%M")} could not read the comments ({err or "gh failed"}); retrying', file=sys.stderr)
            continue
        answer = spec_answer(comments if isinstance(comments, list) else [], asked)
    if answer is None:
        step = (f'its answer will appear on #{number} ({item["url"]}); ' +
                (f'`magehand spec verify {number}` again waits for that same one' if mode == 'verify' else
                 'asking again starts another run, so wait for it there'))
        if a.json:
            print(json.dumps({'number': number, 'mode': mode, 'verdict': None, 'answer': None, 'url': item['url'],
                              **where, 'next': step}))
        else:
            print(f'#{number}: no answer yet after {a.timeout or SPEC_TIMEOUT} minutes'
                  + (f' (whether the homelab bot answers `/spec {mode}` in {repo} could not be confirmed: {unsure})'
                     if answered is None else ''))
            print(next_line(step))
        sys.exit(1)
    body = answer['body'].split('\n', 1)[1] if '\n' in answer['body'] else ''
    match = SPEC_VERDICT.search(body)
    verdict = match.group(1) if match else None
    step = spec_next(mode, number, verdict)
    if a.json:
        print(json.dumps({'number': number, 'mode': mode, 'verdict': verdict, 'answer': body,
                          'url': answer.get('html_url') or item['url'], **where, 'next': step}))
    else:
        print(body.strip())
        print('\n' + next_line(step))
    sys.exit(0 if verdict == SPEC_PASS[mode] else 1)



def cmd_pr(a):
    if not shutil.which('gh'):  # it reads and changes the PR through gh: no API reader stands in for that
        die(f'`magehand pr {a.pr_action}` needs the GitHub CLI: `brew install gh`, then `gh auth login`'
            + (TOKEN_ONLY if github_env_token() else ''))
    if a.pr_action == 'watch':
        return pr_watch(a)
    target = [str(a.number)] if a.number else []
    # `pr answer` reads only what it uses: PR_FIELDS' reviewRequests needs read:org, which the agents' repo-scoped
    # tokens (the builder's, the homelab bot's) don't have, and it isn't needed to answer a finding.
    pr, err = gh_query('pr', 'view', *target, '--json', ANSWER_FIELDS if a.pr_action == 'answer' else PR_FIELDS)
    if err:
        die(f'cannot read {"PR #" + str(a.number) if a.number else "the PR for this branch"}: {err}'
            + (' (open one with `gh pr create --draft`, or pass its number)' if 'no pull requests found' in err
               else ' (`gh auth status`; is the PR in this repo?)'))
    number, repo, head = pr['number'], '/'.join(pr['url'].split('/')[3:5]), pr.get('headRefOid')
    changed, note = [], None

    def finish(ok, why, step, recorded=None, extra=None):
        """The result: what changed, why it stopped (if it did) and the next step; exit 1 unless ok."""
        if a.json:
            print(json.dumps({'pr': number, 'url': pr['url'], 'ok': ok, 'changed': changed,
                              # null when the review requests weren't read (`pr answer`: ANSWER_FIELDS), never false
                              'requested': recorded if recorded is not None else
                              requested(pr) if 'reviewRequests' in pr else None, 'why': why, 'next': step,
                              **({'note': note} if note else {}), **(extra or {})}))
        else:
            print(f'PR #{number}: ' + '; '.join(changed + ([why] if why else [])) if changed or why else
                  f'PR #{number}: nothing to do')
            if note:
                print(f'note: {note}')
            print(next_line(step))
        sys.exit(0 if ok else 1)

    if a.pr_action == 'answer':
        return pr_answer(a, pr, repo, finish)
    if pr['state'] != 'OPEN':
        die(f'PR #{number} is {pr["state"].lower()}: only an open PR can be readied')
    rollup = pr.get('statusCheckRollup')
    failing, running = not_green_checks(rollup), pending_checks(rollup)
    # Only cancelled runs: nothing failed, and re-running them needs no push (as `pr watch` says, #161). Marking the
    # PR ready again would not repair them: it reruns only the workflows that start on ready (homelab#1390).
    cancelled = failing and all(f.endswith(' (cancelled)') for f in failing)
    if failing or running or not rollup:
        finish(False, f'not readied: its checks were cancelled: {", ".join(failing)}' if cancelled else
               f'not readied: its checks are not green: {", ".join(failing)}' if failing else
               f'not readied: its checks are still running: {", ".join(running)}' if running else
               'not readied: no checks have reported yet',
               f're-run them (`gh pr checks {number}` links each run; `gh run rerun RUN_ID --failed`), no push '
               f'needed, then `magehand pr ready {number}` again' if cancelled else
               f'fix them and push, then `magehand pr ready {number}` again' if failing else
               f'`gh pr checks {number} --watch`, then `magehand pr ready {number}` again')
    # The platform's checks ran on this commit here first (homelab#611): a review or a CI run is not spent on a head
    # that `magehand verify` would have stopped. --force readies it anyway and says so on the PR.
    # Outside a checkout (gh found the repo through GH_REPO) or without a head there is nothing to verify against:
    # that is unverified too (magehand#110's review).
    top = checkout_top()
    if not (head and top and head in verified_commits(top)):
        if not a.force:
            where = (f'its head {head[:7]} has not passed `magehand verify` in this checkout' if head and top else
                     'there is no checkout here to look for its `magehand verify`' if head else
                     'its head commit could not be read')
            finish(False, f'not readied: {where}',
                   f'in the PR\'s checkout, at {head[:7] if head else "its head"} (`git pull`): `magehand verify`, then '
                   f'`magehand pr ready {number}` again (--force readies it without, and says so on the PR)')
        code, _, err = gh_cli('pr', 'comment', str(number), '-R', repo, '--body',
                              f'`magehand pr ready --force`: `{(head or "its head")[:7]}` has not passed `magehand verify` '
                              'locally; it is being readied without it (the platform\'s checks still run in CI).')
        if code != 0:  # the disclosure is the condition of --force: without it, nothing is readied
            finish(False, f'not readied: the --force comment could not be posted ({err or "gh failed"})',
                   f'`magehand pr ready {number} --force` again, or `magehand verify` first')
        # Only the disclosure so far: whether it gets readied is the steps below (magehand#110's review).
        changed.append('said on the PR that `magehand verify` was skipped (--force)')
    own = (pr.get('author') or {}).get('login', '').lower() == bot_login().lower()  # the homelab bot's own PR: the owner reviews it
    # The request first, on the draft (the homelab bot ignores drafts), confirmed; only then mark it ready, so a request
    # that didn't stick never leaves a ready PR without its reviewer.
    if not own and not requested(pr):
        # a refusal (HTTP 422 for a bot that isn't a collaborator) is diagnosed from the read-back like a silent one
        code, _, sent = gh_cli('api', '-X', 'POST', f'repos/{repo}/pulls/{number}/requested_reviewers',
                               '-f', f'reviewers[]={bot_login()}')
        back, err = gh_query('pr', 'view', str(number), '-R', repo, '--json', PR_FIELDS)
        if err:
            finish(False, f'requested {bot_login()}, but could not read the PR back to confirm it ({err})' if code == 0 else
                   f'could not request {bot_login()}: {sent or "gh failed"}', f'`magehand pr ready {number}` again',
                   recorded=None)
        pr = back
        if not requested(pr):  # the silent failure: say why, from the bot's access to the repo
            access, unread = bot_access(repo)
            mine = repo.split('/', 1)[0].lower() == OWNER.lower()
            fix = (f'ask the owner to run `magehand new {repo.split("/", 1)[1]}` (it repairs the repo)' if mine else
                   f"ask {repo.split('/', 1)[0]} to add {bot_login()} with write")
            why, step = {
                'missing': (f'{bot_login()} is not a collaborator on {repo}', fix),
                'read': (f'{bot_login()} can only read {repo}', fix),
                'invited': (f'{bot_login()} has not accepted its invitation to {repo} yet', 'wait about 5 minutes'),
                'write': ('GitHub did not record the request, though the bot can write', 'request it on the PR page')
                if code == 0 else (f'GitHub refused it, though the bot can write ({sent or "gh failed"})',
                                   'wait a minute'),
                None: (f"could not check {bot_login()}'s access to {repo} ({unread or 'gh failed'})",
                       f"ask the owner to check {bot_login()} has write on {repo} (`magehand doctor` in its checkout)")}[access]
            finish(False, f'review request NOT recorded: {why}; the PR stays as it was',
                   f'{step}, then `magehand pr ready {number}` again', recorded=False)
        changed.append(f'requested {bot_login()} (confirmed)')
    if pr.get('headRefOid') != head:  # a push since the checks were read: those checks are for another commit
        finish(False, 'a new commit arrived: its checks have not run', f'`gh pr checks {number} --watch`, then '
               f'`magehand pr ready {number}` again')
    if pr.get('isDraft'):
        code, _, err = gh_cli('pr', 'ready', str(number), '-R', repo)
        if code != 0:
            finish(False, f'could not mark it ready: {err or "gh failed"}', f'`magehand pr ready {number}` again')
        changed.append('marked ready for review')
        if repo.split('/', 1)[0].lower() == OWNER.lower() and not NAMES_ISSUE.search(pr.get('body') or ''):
            note = ("its description names no issue, so its reports can't join an issue's Slack thread. If it is "
                    f'part of one, add `Part of #N` now (another repo\'s: `Part of {OWNER}/REPO#N`; `gh pr edit {number} --body-file FILE`)')
    if own:
        finish(True, None if changed else "already ready; the homelab bot's own PR, so no review is requested",
               'the owner reviews and merges it (the homelab bot does not review its own PRs)')
    finish(True, None if changed else 'already ready, and its review requested',
           f'`magehand pr watch {number}`, in the background if you can (it ends when the review has findings, '
           'a check fails or the PR merges, and says what to do)')


# --- pr watch: the agent follows its PR instead of waiting for the owner to wake it ------------------------
# A coding agent that readied a PR used to stop there: the homelab bot's review with findings, a failed check or a
# review that never ran waited for the owner to notice. `pr watch` polls the PR (reads only) until something
# needs the agent or the PR is done, then prints what happened and the next step and exits, so an agent that
# runs it in the background (Claude Code wakes when it exits) or in the foreground (Codex) picks the work up.
# Exit 0: done (`result` merged, held, green, reviewed); 1: something to do, `next:` says what (findings,
# blocked, failed, cancelled, closed, stalled, unrequested, live-test, timeout). Usage errors exit 2, as everywhere.

WATCH_FIELDS = PR_FIELDS + ',reviews,assignees,labels,files,comments'
# The Requirements Owner's verdict on a head (homelab#742): the homelab bot's comment carries this mark, and a PR that closes
# an issue merges only once its head's latest verdict is `met`.
VERDICT_MARK = re.compile(r'<!-- spec-verdict sha=([0-9a-f]{40}) issues=([0-9,]+) decision=([a-z_]+) -->')
# Whose PRs the gate holds: the owner's and the builder's (its App, as gh names one, and the account it had before).
GATED_AUTHORS = (OWNER.lower(), 'app/dkl-agent-obiwan', 'homelab-builder')
CLOSING = re.compile(r'\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?[ \t]+#(\d+)\b', re.IGNORECASE)  # homelab's CLOSES


# A PR that closes an issue or is part of one reports in that issue's thread (homelab#1613): homelab's own reading of it
# (allspark's homelab_posts.issues_of), a number, a link or an address.
NAMES_ISSUE = re.compile(rf'\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|part of):?\s+\[?(?:(?:(?:{re.escape(OWNER)}/)?[\w.-]+)?#[0-9]'
                         rf'|https://github\.com/{re.escape(OWNER)}/[\w.-]+/(?:issues|pull)/[0-9])', re.IGNORECASE)


def gated_issues(pr):
    """The issues whose spec gates this PR's merge (homelab's verify_gate), sorted; [] where the gate doesn't apply:
    a PR that closes no issue, or someone else's (#138's review: a description edited to drop its `Closes #N` leaves
    the old verdict behind, and the queue no longer waits for it)."""
    if login_of(pr.get('author')) not in GATED_AUTHORS or pr_repo_name(pr) in UNGATED_REPOS:
        return []
    return sorted({int(n) for n in CLOSING.findall(pr.get('body') or '')})


UNGATED_REPOS = ('homelab', 'homelab-apps')  # homelab's NOT_APP_REPOS: the platform's own repos have no spec gate


def pr_repo_name(pr):
    """The repo name (no owner) of a PR from its URL, lowercased, or ''."""
    parts = (pr.get('url') or '').split('/')
    return parts[4].lower() if len(parts) > 4 else ''


def head_verdict(pr, head):
    """The latest verify decision the homelab bot's comments give for `head`, or None; None too where the gate doesn't apply
    (gated_issues)."""
    closes = gated_issues(pr)
    if not closes:
        return None
    want, found = ','.join(map(str, closes)), None  # a verdict for these issues: another list needs a new one
    for c in pr.get('comments') or []:
        if login_of(c.get('author')) == bot_login().lower():
            for sha, issues, decision in VERDICT_MARK.findall(c.get('body') or ''):
                if sha == head and issues == want:
                    found = decision
    return found
# The homelab bot's line in a review that recommends approval but isn't one (homelab's withheld_reason, designer-service#92:
# the owner's push made the builder's head his, and the watch said "the owner decides the merge"). Keep in step.
WITHHELD = re.compile(r'^\*\*Not approved, though the review is clean:\*\* (.+?)\.? \*\*To merge it:\*\* (.+?)\.?\s*$',
                      re.MULTILINE)
WATCH_POLL = 30           # seconds between reads
WATCH_TIMEOUT = 60        # minutes, by default
WATCH_UNPICKED = 15 * 60  # seconds a requested review may wait unqueued before it is reported
WATCH_UNMERGED = 20 * 60  # seconds an approved, green, unheld PR may wait for the queue's merge
WATCH_READ_TRIES = 5      # failed reads in a row before the watch gives up (GitHub's GraphQL fails now and then)
WATCH_DONE = ('merged', 'held', 'green', 'reviewed')
HOLD = 'hold'
# The homelab's queue holds the owner's PR that changes what the lab runs on its own until it is labelled
# `live-tested` and a tester's comment has the line `live-tested: <full head SHA>`: its real entry path ran in
# the agents' VM on live data, on that commit (homelab's tools/homelab needs_live_test, current_labels and
# live_testers, and its docs/working-with-allspark.md "Live tests"). Testers: the owner (Claude Code) and the homelab bot's
# review, which runs the test and records a pass (homelab#547). The queue counts the bot's line only once that is out
# of observe-only, and until then the bot posts none, so accepting it here is never early. Keep these in step.
LIVE_TESTED = 'live-tested'
LIVE_TEST_LINE = re.compile(r'^\s*live-tested: ([0-9a-f]{40})\s*$', re.MULTILINE)
LIVE_TEST_REPO = f'{OWNER}/homelab'
# homelab's folder under both names (homelab#1607): the old one is a link to the new, and a PR opened before has it.
LIVE_TEST_PATHS = tuple(f'platform/{folder}/{part}/' for folder in ('allspark', 'openclaw')
                        for part in ('tools', 'automations', 'vm'))
THREADS_QUERY = ('query($owner:String!,$repo:String!,$n:Int!){repository(owner:$owner,name:$repo){pullRequest(number:$n)'
                 '{reviewThreads(first:100){nodes{id isResolved path line comments(first:1){nodes{author{login} body url}}}}}}}')


def login_of(thing):
    return ((thing or {}).get('login') or '').lower()


def bot_review_of(pr, head):
    """The homelab bot's latest review of `head`, or None."""
    mine = [r for r in pr.get('reviews') or [] if login_of(r.get('author')) == bot_login().lower()
            and (r.get('commit') or {}).get('oid') == head]
    return mine[-1] if mine else None


def bot_reviews(pr):
    """How many reviews the homelab bot has posted on the PR."""
    return sum(login_of(r.get('author')) == bot_login().lower() for r in pr.get('reviews') or [])


def owner_approved_head(pr, head):
    """True if the owner's latest deciding review of `head` approves it."""
    mine = [r for r in pr.get('reviews') or [] if login_of(r.get('author')) == OWNER.lower()
            and (r.get('commit') or {}).get('oid') == head and r.get('state') in ('APPROVED', 'CHANGES_REQUESTED')]
    return bool(mine) and mine[-1].get('state') == 'APPROVED'


def owner_verdict(pr, head):
    """On the homelab bot's own PR: the latest review of `head` by someone other than the bot that decides something
    (APPROVED or CHANGES_REQUESTED), else the latest COMMENTED one (a review of line comments, or a reply in a
    thread: open threads decide whether it asks for anything), or None."""
    theirs = [r for r in pr.get('reviews') or [] if login_of(r.get('author')) != bot_login().lower()
              and (r.get('commit') or {}).get('oid') == head]
    decided = [r for r in theirs if r.get('state') in ('APPROVED', 'CHANGES_REQUESTED')]
    return (decided or theirs or [None])[-1]


def live_test_paths(pr):
    """The files of this PR that make the homelab's queue hold it for a live test (none: it doesn't)."""
    if '/'.join(pr.get('url', '').split('/')[3:5]).lower() != LIVE_TEST_REPO.lower() or \
            login_of(pr.get('author')) != OWNER.lower():
        return []
    return [f.get('path') or '' for f in pr.get('files') or [] if (f.get('path') or '').startswith(LIVE_TEST_PATHS)]


def live_tested(pr):
    """True if the queue counts this PR as live-tested: the label, and a tester's comment line for its head (the
    owner's, or the homelab bot's review's)."""
    head = pr.get('headRefOid') or ''
    return any((label.get('name') or '') == LIVE_TESTED for label in pr.get('labels') or []) and any(
        login_of(c.get('author')) in (OWNER.lower(), bot_login().lower()) and head in LIVE_TEST_LINE.findall(c.get('body') or '')
        for c in pr.get('comments') or [])


def watch_step(pr, memory, now, open_threads=lambda: []):
    """One look at the PR: (result, what, next). result None: still waiting; a WATCH_DONE result: done; any other:
    something for the agent to do. `memory` carries what earlier looks saw (the bot took the PR; since when the
    review has waited unpicked, or the approved PR unmerged). `open_threads()` lists the unresolved threads that
    ask something of the agent, read only when needed."""
    n, head = pr['number'], pr.get('headRefOid')
    rollup = pr.get('statusCheckRollup')
    failing, running = not_green_checks(rollup), pending_checks(rollup)
    again = f'`magehand pr ready {n}`, then `magehand pr watch {n}`'
    labels = [label.get('name') or '' for label in pr.get('labels') or []]
    held = HOLD in labels
    live = live_test_paths(pr)
    relabel = (f', remove `{LIVE_TESTED}` (`gh pr edit {n} --remove-label {LIVE_TESTED}`: the new head needs its own '
               f'live test)' if live and LIVE_TESTED in labels else '')
    if pr.get('state') == 'MERGED':
        return 'merged', 'merged', None
    if pr.get('state') == 'CLOSED':
        return 'closed', 'closed without merging', 'ask the owner why, if you did not close it'
    if failing and all(f.endswith(' (cancelled)') for f in failing):
        # Nothing failed: a run was stopped (a runner went away, someone cancelled it). Re-running it costs no push,
        # so the head, its review and its live test stay (#161).
        return 'cancelled', f'checks cancelled on {head[:7]}: {", ".join(failing)}', \
            (f're-run them (`gh pr checks {n}` links each run; `gh run rerun RUN_ID --failed`), no push needed, '
             f'then `magehand pr watch {n}`')
    if failing:
        undo = '' if pr.get('isDraft') else f'`gh pr ready {n} --undo`, '
        return 'failed', f'checks failed on {head[:7]}: {", ".join(failing)}', \
            f'{undo}read the failed run (`gh pr checks {n}`){relabel}, fix it and push until green, then {again}'
    if pr.get('isDraft'):
        if running or not rollup:
            return None, 'draft: checks running' if running else 'draft: no checks yet', None
        return 'green', f'draft: checks green on {head[:7]}', again
    author = login_of(pr.get('author'))
    if author == bot_login().lower():  # the homelab bot's own PR: the owner reviews it and merges it
        verdict = owner_verdict(pr, head)
        state = (verdict or {}).get('state')
        if state == 'CHANGES_REQUESTED' or (state == 'COMMENTED' and open_threads()):
            return 'findings', f"the owner's review of {head[:7]} asks for changes", \
                (f'fix them, push until green, answer and resolve each thread (AGENTS.md, "Review comments"), '
                 f'then `magehand pr watch {n}`')
        return None, ("the homelab bot's own PR: approved, waiting for the owner to merge it" if state == 'APPROVED' else
                      "the homelab bot's own PR: waiting for the owner's review"), None
    # A review in progress first: a head re-requested without a push already has the old review (GitHub drops the
    # request, and the homelab bot its assignment, when the review is posted)
    # the homelab bot's reviews before it took the PR: counted when the request is first seen, since a poll can first see
    # the assignment just after the review posted (it posts, then hands the PR back); only its own, so the owner's
    # reply in a thread meanwhile changes nothing
    if requested(pr):
        memory.setdefault('before', bot_reviews(pr))
    if any(login_of(a) == bot_login().lower() for a in pr.get('assignees') or []):
        memory.setdefault('taken', memory.get('before', bot_reviews(pr)))
        return None, 'the homelab bot is reviewing it (or has it queued)', None
    if 'taken' in memory and bot_reviews(pr) == memory['taken']:  # handed back without posting (the request
        # stays): failed
        return 'failed', f"the homelab bot's review of {head[:7]} ended without a review (it failed)", \
            f'{again}; if it fails twice, tell the owner'
    if requested(pr):
        memory.setdefault('requested', now)
        if now - memory['requested'] > WATCH_UNPICKED:
            return 'stalled', f'review requested, not picked up after {WATCH_UNPICKED // 60} minutes', \
                'tell the owner: the homelab bot has not taken the review (is it running?)'
        return None, 'review requested; waiting for the homelab bot to take it', None
    review = bot_review_of(pr, head)
    withheld = WITHHELD.search((review or {}).get('body') or '')
    # A clean review the homelab bot couldn't approve whose step was the owner's approval, and he gave it: the same gates
    # as the homelab bot's own approval (#188's review: a hold, a live test, a verdict still apply).
    by_owner = bool(withheld) and owner_approved_head(pr, head)
    if (review and review.get('state') == 'APPROVED') or by_owner:
        approved = 'the owner approved it' if by_owner else 'approved'
        if held:
            return 'held', f'{approved}; held (label `{HOLD}`): the queue will not merge it', \
                'nothing: the owner removes the label when it may merge'
        if live and not live_tested(pr):
            return 'live-test', (f'{approved}; held for a live test: it changes what the lab runs on its own '
                                 f'({", ".join(live[:3])}{", ..." if len(live) > 3 else ""}) and {head[:7]} has no '
                                 f'`{LIVE_TESTED}` label with a `{LIVE_TESTED}: <sha>` comment line for it'), \
                (f"run the change's real entry path in the agents' VM on live data (homelab "
                 f'docs/working-with-allspark.md, "Live tests"), comment what you ran ending with the line '
                 f'`{LIVE_TESTED}: {head}`, add the label (`gh pr edit {n} --add-label {LIVE_TESTED}`), then '
                 f'`magehand pr watch {n}`: the queue merges it')
        if running:
            return None, f'{approved}; checks still running', None
        verdict = head_verdict(pr, head)
        if verdict and verdict != 'met':  # homelab#742: the merge waits for `met`; this verdict holds it
            return 'findings', f"the Requirements Owner's verify of {head[:7]}: `{verdict}`; the merge waits for `met`", \
                (f'`gh pr ready {n} --undo`, fix what its answer on the PR lists, push '
                 f'until green, then `magehand pr ready {n}` and `magehand pr watch {n}`. Nothing to push (the owner '
                 f'fixed the spec or answered): `magehand spec verify {n}` judges the same head again')
        gate = gated_issues(pr) if not verdict else []  # approved, no verdict yet: the homelab bot's verify comes next
        memory.setdefault('approved', now)
        if now - memory['approved'] > WATCH_UNMERGED:
            if gate:  # the merge waits for `met`, and no verify of this head ever answered
                issues = ', '.join(f'#{i}' for i in gate)
                return 'stalled', (f'{approved} and green, but no spec verify of {head[:7]} after '
                                   f'{WATCH_UNMERGED // 60} minutes: the merge waits for `met` on {issues}'), \
                    f'`magehand spec verify {n}` asks for it now; its answer gives the next step'
            return 'stalled', f'{approved} and green, not merged after {WATCH_UNMERGED // 60} minutes', \
                "tell the owner: the lab's queue has not merged it"
        if gate:
            return None, f"{approved}; waiting for the Requirements Owner's verify (the merge waits for `met`)", None
        return None, f'{approved}; waiting for the queue to merge it', None
    if withheld:  # a clean review the homelab bot could not approve: its own line says why and what merges it
        return 'blocked', f'the homelab bot recommends {head[:7]} but did not approve it: {withheld.group(1)}', \
            withheld.group(2)
    if review and author not in GATED_AUTHORS:  # the homelab bot approves only the owner's and the builder's PRs
        return 'reviewed', f"the homelab bot reviewed {head[:7]} (it approves only the owner's and the builder's PRs)", \
            "read its review; the owner decides the merge"
    if review:
        return 'findings', f"the homelab bot's review of {head[:7]} has findings", \
            (f'sort each finding (`magehand pr answer {n}` lists them): answer the ones that fail one of the review\'s '
             f'conditions (`magehand pr answer {n} K -m ...`); for the rest, `gh pr ready {n} --undo`{relabel}, fix, push '
             f'until green and answer them too; then {again}')
    older = any(login_of(r.get('author')) == bot_login().lower() for r in pr.get('reviews') or [])
    return 'unrequested', ('pushed after the review: the new head has no review' if older else 'no review requested'), \
        f'{relabel.lstrip(", ").capitalize() + ", then " if relabel else ""}{again} (it requests the review)'


RAILWAY_FOLLOW = 15 * 60  # seconds pr watch follows a Railway app's dev deploy after the merge


def railway_merge_follow(repo, app, number, deadline):
    """After PR `number` merged: for a Railway app (the register's host; while the app moves, the merge commit's
    layout, read from GitHub), follow Railway's dev deploy of the merge commit (its GitHub Deployments) until it
    runs or fails, for RAILWAY_FOLLOW at most (and not past the watch's `deadline`), printing each change; returns the last dev stage (railway_stage's: ok, failed, pending with
    `held` while it waits for an approval, or error). None for a lab app."""
    entry = host_entry(app)
    if not entry.get('moving_to') and not railway_now(entry):
        return None
    found, err = gh_query('pr', 'view', str(number), '-R', repo, '--json', 'mergeCommit')
    sha = ((found or {}).get('mergeCommit') or {}).get('oid') if not err else None
    if not sha:
        return query_error('deploy', f'the merge commit of PR #{number}', err or 'GitHub has none')
    if entry.get('moving_to'):  # the merge commit's layout decides, never a local checkout's (main may be stale)
        listing, err = file_at(repo, 'deploy/base', sha)
        if err:
            return query_error('deploy', f'deploy/base at {sha[:7]}', err)
        try:
            names = json.loads(listing) if listing else []
        except ValueError:  # a file, not a directory
            names = []
        base = isinstance(names, list) and any(str(f).endswith(('.yaml', '.yml')) for f in names)
        if not railway_layout_with(entry, base):
            return None
    if not entry.get('project'):
        return {'stage': 'deploy', 'state': 'error', 'text': f'the production register has no Railway project id for '
                f'{app}', 'next': f'tell the owner: {app} needs `project:` in its register entry'}
    stop, last = min(deadline, time.monotonic() + RAILWAY_FOLLOW), None
    while True:
        deployments, err = railway_deployments(repo, entry['project'], sha)
        st = (query_error('deploy', "Railway's deployments (GitHub Deployments)", err) if err else
              railway_stage('deploy', 'dev', railway_env_deploy(deployments, 'dev'), sha,
                            "the platform approves it once main's checks are green"))
        if st['text'] != last:
            print(f'{time.strftime("%H:%M")} dev deploy: {st["text"]}', file=sys.stderr, flush=True)
            last = st['text']
        if st['state'] != 'pending' or time.monotonic() + WATCH_POLL > stop:
            return st
        time.sleep(WATCH_POLL)


def open_threads_of(repo, number, by_bot):
    """[{id, path, line, body, url}] of the PR's unresolved threads opened by the homelab bot (`by_bot`) or by anyone
    else, or None when GitHub can't say."""
    owner, name = repo.split('/', 1)
    found, err = gh_query('api', 'graphql', '-f', f'query={THREADS_QUERY}', '-f', f'owner={owner}', '-f',
                          f'repo={name}', '-F', f'n={number}')
    if err:
        return None
    nodes = ((((found.get('data') or {}).get('repository') or {}).get('pullRequest') or {}).get('reviewThreads')
             or {}).get('nodes') or []
    out = []
    for t in nodes:
        first = ((t.get('comments') or {}).get('nodes') or [{}])[0] or {}
        if not t.get('isResolved') and (login_of(first.get('author')) == bot_login().lower()) == by_bot:
            out.append({'id': t.get('id'), 'path': t.get('path'), 'line': t.get('line'), 'body': first.get('body') or '',
                        'url': first.get('url')})
    return out


# Answering a finding instead of fixing it (homelab#743): the review's bar lets the author answer a should-fix with
# the condition it fails and the fact that shows it, or the issue it is parked in. The homelab bot's findings are the
# numbered items of its review (not line comments); an answer is a PR comment that names the finding and the review,
# and the homelab bot judges each one on a re-review of the same head, which `pr ready` requests (no push, so no CI run).
FINDING = re.compile(r'^(\d+)\.\s+\*\*(blocker|should fix|nit|existing)\*\*\s*(?:`([^`]+)`)?\s*[:\u2014-]?\s*(.*)$',
                     re.MULTILINE | re.IGNORECASE)
# The title the bot's code reviews open with; it named the reviewer until 2026-12-25 (homelab#1607).
REVIEW_TITLE = re.compile(r'^\*\*(?:OpenClaw )?code review\*\*', re.MULTILINE | re.IGNORECASE)
ANSWER_MARK = re.compile(r'<!-- answer review=(\S+) finding=(\d+) -->')  # review: its GitHub id (a re-review of
# the same commit is another review, whose findings are new: #140's review)


def review_findings(body):
    """[{n, severity, where, text}] of the numbered findings in a code review's text."""
    return [{'n': int(m.group(1)), 'severity': m.group(2).lower(), 'where': m.group(3) or '',
             'text': re.sub(r'\s+', ' ', m.group(4).replace('**', '')).strip()} for m in FINDING.finditer(body or '')]


def pr_answer(a, pr, repo, finish):
    """List the findings of the homelab bot's latest code review on the PR, marking the ones answered, or answer finding K
    with a PR comment."""
    number = pr['number']
    full, err = gh_query('pr', 'view', str(number), '--repo', repo, '--json', 'reviews,comments')
    if err:
        die(f"cannot read PR #{number}'s reviews: {err}")
    reviews = [r for r in full.get('reviews') or [] if login_of(r.get('author')) == bot_login().lower()
               and REVIEW_TITLE.search(r.get('body') or '')]
    if not reviews:
        return finish(False, 'the homelab bot has not reviewed it yet', f'`magehand pr ready {number}` requests the review')
    review = reviews[-1]
    sha = ((review.get('commit') or {}).get('oid') or '')[:7]
    findings = review_findings(review.get('body'))
    rid = review.get('id') or ''
    answered = {int(k) for c in full.get('comments') or [] for r, k in ANSWER_MARK.findall(c.get('body') or '')
                if rid and r == rid}
    closed = pr.get('state') != 'OPEN'
    ready = 'nothing more: the PR is closed, and answers stay on it for the record' if closed else \
        (f'request the homelab bot\'s review again: `magehand pr ready {number}`, or with a token without read:org (the '
         f'builder\'s; REST needs only repo) `gh api -X POST repos/{repo}/pulls/{number}/requested_reviewers -f '
         f'reviewers[]={bot_login()}`. On this head it judges your answers (no push, so no CI run); after a push it reviews '
         'the new head')
    open_ = [f['n'] for f in findings if f['severity'] in ('blocker', 'should fix') and f['n'] not in answered]
    if a.thread is None:
        if not a.json:
            for f in findings:
                state = 'answered' if f['n'] in answered else f['severity']
                print(f"{f['n']:>3}  {state:<10}  {f['where'] or '(the PR)'}  {f['text'][:120]}")
        why = (f"the homelab bot's review of {sha}: {len(findings)} finding(s), {len(open_)} blocker or should-fix "
               'not answered')
        step = ready if closed else (f'for each: fix it, or answer it with `magehand pr answer {number} K -m "condition N fails: <the fact>"` '
                f'(or "parked as #N: <why it can wait>"); then {ready}' if open_ else ready)
        return finish(True, why, step, extra={'review': sha, 'findings': [{**f, 'answered': f['n'] in answered}
                                                                         for f in findings]})
    finding = next((f for f in findings if f['n'] == a.thread), None)
    if finding is None:
        usage('pr', f"the homelab bot's review of {sha} has findings {', '.join(str(f['n']) for f in findings) or '(none)'}")
    try:
        text = pathlib.Path(a.body_file).read_text() if a.body_file else (a.message or '')
    except (OSError, UnicodeDecodeError) as error:
        usage('pr', f'cannot read --body-file {a.body_file}: {error.strerror if isinstance(error, OSError) else error}; '
                    'give a readable file, or the answer with -m')
    if not text.strip():
        usage('pr', 'say the answer: -m TEXT or --body-file FILE')
    where = f" (`{finding['where']}`)" if finding['where'] else ''
    body = (f'<!-- answer review={rid} finding={finding["n"]} -->\n'
            f"**Answer to finding {finding['n']}** of the homelab bot's review of `{sha}`{where}: {text.strip()}\n")
    try:
        code, _, err = gh_cli('pr', 'comment', str(number), '--repo', repo, '--body-file', '-', stdin=body)
    except subprocess.TimeoutExpired:
        return finish(False, f"posting the answer to finding {finding['n']} timed out: it may have been posted",
                      f'`magehand pr answer {number}` shows it as answered if it was; answer again only if not')
    if code != 0:
        die(f"cannot answer finding {finding['n']} of PR #{number}: {err.strip() or 'gh failed'}")
    left = [k for k in open_ if k != finding['n']]
    print(f"PR #{number}: answered finding {finding['n']} of the homelab bot's review of {sha}", file=sys.stderr)
    return finish(True, None, (f"answer or fix finding{'s' if len(left) > 1 else ''} {', '.join(map(str, left))}, then "
                               + ready) if left and not closed else ready, extra={'review': sha, 'answered': finding['n'], 'open': left})


def pr_watch(a):
    if a.timeout is not None and a.timeout <= 0:
        usage('pr', '--timeout is minutes, more than 0')
    target = [str(a.number)] if a.number else []
    deadline = time.monotonic() + 60 * (a.timeout or WATCH_TIMEOUT)
    memory, last, pr, misses = {}, None, None, 0
    while True:
        found, err = gh_query('pr', 'view', *target, '--json', WATCH_FIELDS)
        if err and pr is None:
            die(f'cannot read {"PR #" + str(a.number) if a.number else "the PR for this branch"}: {err}'
                + (' (pass its number)' if 'no pull requests found' in err else ' (`gh auth status`)'))
        if err:  # a read that failed after a good one: GitHub's hiccup, not the PR's; retry, give up only on a run
            misses += 1
            print(f'{time.strftime("%H:%M")} could not read PR #{pr["number"]} ({err}); retrying', file=sys.stderr)
            if misses >= WATCH_READ_TRIES:
                die(f'could not read PR #{pr["number"]} {misses} times in a row ({err}): the watch stopped, the PR '
                    f'is as it was; `magehand pr watch {pr["number"]}` again')
        else:
            pr, misses = found, 0
            repo = '/'.join(pr['url'].split('/')[3:5])
            target = [str(pr['number']), '-R', repo]  # stay on this PR
            by_bot = login_of(pr.get('author')) != bot_login().lower()
            result, what, step = watch_step(pr, memory, time.monotonic(),
                                            lambda: open_threads_of(repo, pr['number'], by_bot) or [])  # noqa: B023
            if what != last:
                print(f'{time.strftime("%H:%M")} PR #{pr["number"]}: {what}', file=sys.stderr, flush=True)
            last = what
            if result is not None:
                break
        if time.monotonic() + WATCH_POLL > deadline:
            result, step = 'timeout', f'`magehand pr watch {pr["number"]}` again (still: {last})'
            break
        time.sleep(WATCH_POLL)
    n = pr['number']
    review = None
    if result == 'findings':
        review = bot_review_of(pr, pr.get('headRefOid')) or owner_verdict(pr, pr.get('headRefOid'))
    threads = (open_threads_of(repo, n, login_of(pr.get('author')) != bot_login().lower())
               if result in ('findings', 'merged', 'held', 'reviewed') else [])
    dev = None
    if result == 'merged':
        app = app_repo_here()
        answer = 'answer and resolve each open thread (AGENTS.md, "Review comments")' if threads else None
        deploy = f'`magehand status {app} --watch` (the build and the dev deploy)' if app else None
        dev = railway_merge_follow(repo, app, n, deadline) if app else None
        if dev and dev['state'] == 'failed':
            result, deploy = 'deploy-failed', dev.get('next')
        elif dev and dev['state'] == 'ok':
            deploy = f'`magehand status {app} --watch` (the post-deploy probe on dev)'
        elif dev and dev['state'] == 'error':
            deploy = dev.get('next') or f'fix the access problem it names, then `magehand status {app} --watch`'
        step = ', then '.join(s for s in (answer, deploy) if s) or None
    code = 0 if result in WATCH_DONE else 1
    if a.json:
        print(json.dumps({'pr': n, 'url': pr['url'], 'result': result, 'state': last, 'head': pr.get('headRefOid'),
                          'review': (review or {}).get('body'), 'threads': threads,
                          **({'dev_deploy': dev} if dev else {}), 'next': step}, indent=1))
        sys.exit(code)
    print(f'PR #{n}: {last}' if result != 'timeout' else f'PR #{n}: still waiting after the timeout ({last})')
    if dev:
        print(f'dev deploy: {dev["text"]}')
    if review:
        who = login_of(review.get('author'))
        print(f"\n{'the homelab bot' if who == bot_login().lower() else who or 'the'}'s review ({pr['url']}):\n\n"
              f"{(review.get('body') or '').strip()}\n")
    if threads:
        print(f'open line comments ({len(threads)}):')
        for t in threads:
            print(f"- {t['path']}:{t['line'] or '?'} (thread {t['id']}): {t['body'].strip()}")
    elif threads is None:
        print('could not read the line comments: read them on the PR page')
    print(next_line(step))
    sys.exit(code)


# --- icon: the app's tile in the homelab's app library (authentik) ---------------------------
# The app ships its icon in its own deploy/base as the ConfigMap app-icon (binaryData icon.png or icon.webp);
# homelab's app registrar copies it to authentik, which serves it to the library (homelab docs/authentication.md).
# A YAML file, not an image beside it: the platform deploys deploy/ *.yaml only. The registrar takes PNG or WebP
# bytes up to ICON_MAX_BYTES (never SVG, which would be served from the sign-in host); anything else is a cube.

ICON_NAME = 'app-icon'                     # the ConfigMap
ICON_PATH = f'{DEPLOY}/base/app-icon.yaml'
ICON_KEYS = {'png': 'icon.png', 'webp': 'icon.webp'}
ICON_MAX_BYTES = 48 * 1024                 # the registrar's limit
ICON_SIDES = (64, 512)                     # px; 128 is what the library needs (64 px at 2x)
ICON_GENERATED = 'homelab.davidlarrimore.com/icon-generated'
ICON_SEE = 'recipes "Give the app its icon"'
PNG_MAGIC = b'\x89PNG\r\n\x1a\n'


PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}  # by color type
PNG_MAX_PIXEL_BYTES = 4 * 1024 * 1024       # inflated image data at most (512 px RGBA16 is 2 MiB); the registrar's


PNG_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


def png_raw_size(width, height, bits, interlace):
    """Bytes a PNG's image data inflates to: each row a filter byte and its pixels padded to a byte; an interlaced
    image is the seven Adam7 passes, each with rows of its own (an empty pass has none)."""
    total = 0
    for x0, y0, dx, dy in PNG_ADAM7 if interlace else ((0, 0, 1, 1),):
        columns = (width - x0 + dx - 1) // dx if width > x0 else 0
        rows = (height - y0 + dy - 1) // dy if height > y0 else 0
        if columns and rows:
            total += rows * (1 + (columns * bits + 7) // 8)
    return total


def png_pixels_ok(header, compressed):
    """Whether the image data inflates, within PNG_MAX_PIXEL_BYTES (checked against the header first), to exactly
    the size IHDR implies, interlaced (Adam7) or not."""
    width, height = struct.unpack('>II', header[:8])
    depth, color, interlace = header[8], header[9], header[12]
    if not width or not height or color not in PNG_CHANNELS or depth not in (1, 2, 4, 8, 16) or interlace > 1:
        return False
    expected = png_raw_size(width, height, PNG_CHANNELS[color] * depth, interlace)
    if expected > PNG_MAX_PIXEL_BYTES:
        return False
    inflate = zlib.decompressobj()
    try:
        pixels = inflate.decompress(compressed, PNG_MAX_PIXEL_BYTES + 1)
    except zlib.error:
        return False
    return inflate.eof and not inflate.unconsumed_tail and not inflate.unused_data and len(pixels) == expected


def png_size(data):
    """(width, height) of a whole PNG, or None: IHDR first, every chunk complete with its CRC, image data that
    inflates to the header's size, IEND at the very end."""
    if data[:8] != PNG_MAGIC:
        return None
    pos, header, idat = 8, None, []
    while pos + 12 <= len(data):
        length, kind = int.from_bytes(data[pos:pos + 4], 'big'), data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > len(data):
            return None
        body = data[pos + 8:end - 4]
        if zlib.crc32(kind + body) & 0xffffffff != int.from_bytes(data[end - 4:end], 'big'):
            return None
        if header is None:
            if kind != b'IHDR' or length != 13:
                return None
            header = body
        elif kind == b'IDAT':
            idat.append(body)
        elif kind == b'IEND':
            if end != len(data) or not png_pixels_ok(header, b''.join(idat)):
                return None
            return struct.unpack('>II', header[:8])
        pos = end
    return None  # cut off before IEND


def riff_chunks(data, pos, end):
    """[(kind, body)] of the chunks in data[pos:end], or None unless they fill it exactly (each padded to even)."""
    chunks = []
    while pos + 8 <= end:
        kind, length = data[pos:pos + 4], int.from_bytes(data[pos + 4:pos + 8], 'little')
        if pos + 8 + length > end:
            return None
        chunks.append((kind, data[pos + 8:pos + 8 + length]))
        pos += 8 + length + (length & 1)
    return chunks if pos == end else None


def webp_bitstream_size(kind, body):
    """(width, height) of a VP8 or VP8L chunk that holds more than its header, else None."""
    if kind == b'VP8 ' and len(body) > 10 and body[3:6] == b'\x9d\x01\x2a':
        width, height = struct.unpack('<HH', body[6:10])
        return width & 0x3fff, height & 0x3fff
    if kind == b'VP8L' and len(body) > 5 and body[0] == 0x2f:
        bits = int.from_bytes(body[1:5], 'little')
        return (bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1
    return None


def webp_size(data):
    """(width, height) of a whole WebP, or None: the RIFF length matches, every chunk is complete, and its image
    data is there: the simple format's VP8 or VP8L chunk, or after VP8X (the extended format, whose canvas is the
    size) a VP8/VP8L chunk or animation frames (ANMF), each with its own bitstream (libwebp's container spec)."""
    if len(data) < 20 or data[:4] != b'RIFF' or data[8:12] != b'WEBP':
        return None
    riff = int.from_bytes(data[4:8], 'little')
    if riff < 12 or riff + 8 > len(data):
        return None  # cut off
    chunks = riff_chunks(data, 12, riff + 8)
    if not chunks:
        return None
    first, head = chunks[0]
    if first in (b'VP8 ', b'VP8L'):
        size = webp_bitstream_size(first, head)
        return size if size and all(size) else None
    if first != b'VP8X' or len(head) < 10:
        return None
    bitstreams = [(k, b) for k, b in chunks if k in (b'VP8 ', b'VP8L')]
    for kind, body in chunks:
        if kind == b'ANMF':  # 16 bytes of frame header, then the frame's own chunks
            frame = riff_chunks(body, 16, len(body)) if len(body) >= 16 else None
            images = [(k, b) for k, b in frame or () if k in (b'VP8 ', b'VP8L')]
            if not images:
                return None
            bitstreams += images
    if not bitstreams or not all(webp_bitstream_size(k, b) for k, b in bitstreams):
        return None
    size = (int.from_bytes(head[4:7], 'little') + 1, int.from_bytes(head[7:10], 'little') + 1)
    return size if all(size) else None


def image_size(data):
    """('png' or 'webp', width, height) of a whole, well-formed image, or None for anything else (SVG, JPEG,
    GIF, a truncated download, a header without image data)."""
    for kind, read in (('png', png_size), ('webp', webp_size)):
        size = read(data)
        if size:
            return (kind,) + tuple(size)
    return None


def icon_problem(data):
    """Why these bytes aren't a good app icon, or None: PNG or WebP, square, ICON_SIDES px, ICON_MAX_BYTES."""
    size = image_size(data)
    if not size:
        return 'not a PNG or WebP image (SVG, JPEG and others are not served): export a 128 px PNG'
    _, width, height = size
    if len(data) > ICON_MAX_BYTES:
        return (f'{len(data) // 1024} KiB, more than {ICON_MAX_BYTES // 1024} KiB: export it at 128 px '
                '(sips -Z 128 icon.png on a Mac) or as WebP')
    if width != height:
        return f'{width}x{height} px: an icon is square'
    if not ICON_SIDES[0] <= width <= ICON_SIDES[1]:
        return f'{width} px: {ICON_SIDES[0]} to {ICON_SIDES[1]} px a side (128 is best)'
    return None


def png_image(width, height, pixel):
    """PNG bytes (8-bit RGB) of a width x height image whose pixel(x, y) is an (r, g, b) tuple."""
    def chunk(kind, body):
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body) & 0xffffffff)
    rows = b''.join(b'\0' + bytes(c for x in range(width) for c in pixel(x, y)) for y in range(height))
    return (PNG_MAGIC + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows, 9)) + chunk(b'IEND', b''))


def generated_icon(app, side=128):
    """A 128 px PNG for an app without art of its own: a mirrored 5x5 pattern in a color, both from the app's
    name, so every app's differs and stays the same between runs."""
    digest = hashlib.sha256(str(app).encode()).digest()
    hue = digest[0] / 255
    fg = tuple(round(c * 255) for c in colorsys.hls_to_rgb(hue, 0.45, 0.65))
    bg = tuple(round(c * 255) for c in colorsys.hls_to_rgb(hue, 0.93, 0.45))
    bits = int.from_bytes(digest[1:4], 'big')
    on = {(col, row) for row in range(5) for col in range(3) if bits >> (row * 3 + col) & 1}
    on |= {(4 - col, row) for col, row in on}
    if not on:
        on = {(2, 2)}
    margin, cell = side // 8, (side - 2 * (side // 8)) // 5

    def pixel(x, y):
        col, row = (x - margin) // cell, (y - margin) // cell
        inside = margin <= x < margin + 5 * cell and margin <= y < margin + 5 * cell
        return fg if inside and (col, row) in on else bg
    return png_image(side, side, pixel)


def icon_manifest(kind, data, generated=False):
    """deploy/base/app-icon.yaml: the ConfigMap app-icon holding the image."""
    encoded = base64.b64encode(data).decode()
    how = '`magehand icon generate` (made from the app\'s name)' if generated else '`magehand icon set FILE`'
    lines = [f"# The app's icon: its tile in the homelab's app library. Written by {how}:",
             "# change it with `magehand icon set FILE`, not by hand (magehand guide search icon).",
             'apiVersion: v1', 'kind: ConfigMap', 'metadata:', f'  name: {ICON_NAME}']
    if generated:
        lines += ['  annotations:', f'    {ICON_GENERATED}: "true"']
    lines += ['binaryData:', f'  {ICON_KEYS[kind]}: |']
    lines += [f'    {encoded[i:i + 76]}' for i in range(0, len(encoded), 76)]
    return '\n'.join(lines) + '\n'


def icon_documents(local):
    """(file, document) of each app-icon ConfigMap in the checkout's deploy/."""
    return [(where, doc) for where, doc in deploy_documents(local)
            if doc.get('kind') == 'ConfigMap' and (doc.get('metadata') or {}).get('name') == ICON_NAME]


def icon_bytes(doc):
    """(kind, bytes, None) of an app-icon ConfigMap's image, or (None, None, why it has none)."""
    data = doc.get('binaryData') or {}
    for kind, key in ICON_KEYS.items():
        value = data.get(key) if isinstance(data, dict) else None
        if value is None:
            continue
        try:
            raw = base64.b64decode(''.join(str(value).split()), validate=True)
        except (ValueError, TypeError):
            return None, None, f'binaryData {key} is not base64'
        size = image_size(raw)
        if not size or size[0] != kind:
            return None, None, f'binaryData {key} is not a {kind.upper()} image'
        return kind, raw, None
    if any(k in (doc.get('data') or {}) for k in ICON_KEYS.values()):
        return None, None, 'the image is under data: it goes under binaryData (`magehand icon set FILE` writes it)'
    return None, None, 'no binaryData icon.png or icon.webp'


def check_icon(app):
    """The app's icon (its tile in the library): an app-icon ConfigMap in deploy/base, listed in the base, holding
    a PNG or WebP the registrar takes. Warnings: without one the tile is a generic cube, nothing breaks."""
    if app.get('where') != DEPLOY or not app.get('root'):
        return []
    local = pathlib.Path(app['root']) / DEPLOY
    if not any((local / 'base').glob('*.y*ml')):
        return []
    docs = icon_documents(local)
    if not docs:
        return [finding('warning', f'{DEPLOY}/base', "no icon: the app's tile in the homelab's app library is a "
                        'generic cube; `magehand icon set FILE` (a 128 px PNG) or `magehand icon generate`', ICON_SEE)]
    found = []
    where, doc = docs[0]
    if not where.startswith(f'{DEPLOY}/base/'):
        found.append(finding('warning', where, f'the {ICON_NAME} ConfigMap goes in {DEPLOY}/base (dev and '
                             'production share the icon)', ICON_SEE))
    kind, raw, why = icon_bytes(doc)
    problem = why or icon_problem(raw)
    if problem:
        found.append(finding('warning', where, f'icon: {problem}; until then the tile is a generic cube', ICON_SEE))
    kustomization = local / 'base' / 'kustomization.yaml'
    listed = kustomization_resources(kustomization.read_text()) if kustomization.is_file() else None
    name = where.rsplit('/', 1)[-1]
    if where.startswith(f'{DEPLOY}/base/') and listed is not None and name not in listed:
        found.append(finding('warning', where, f'not in {DEPLOY}/base/kustomization.yaml resources, so the icon is '
                             f'not deployed: add `  - {name}`', ICON_SEE))
    return found


def generated_icon_file(path):
    """Whether the file at `path` is, for certain, an icon `icon generate` wrote: it reads as YAML and carries the
    generated annotation. Anything unreadable counts as the app's own, so it is never replaced without --force."""
    try:
        doc = yaml.safe_load(path.read_text())
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return False
    meta = doc.get('metadata') if isinstance(doc, dict) else None
    notes = meta.get('annotations') if isinstance(meta, dict) else None
    return isinstance(notes, dict) and str(notes.get(ICON_GENERATED)) == 'true'


def cmd_icon(a):
    here = app_repo_here()
    if not here:
        die("run `magehand icon` inside the app's repo: the icon is a file in its deploy/base")
    not_on_railway('icon', here, RAILWAY_NOT['icon'])
    app = app_here(here)
    if app.get('where') != DEPLOY or not app.get('root'):
        die(f'{here} has no deploy/ with a base in this checkout: the icon goes in deploy/base next to the Deployment')
    root = pathlib.Path(app['root'])
    local, path = root / DEPLOY, root / ICON_PATH
    docs = icon_documents(local)
    if docs and docs[0][0] != ICON_PATH:
        die(f'the icon is in {docs[0][0]}: move it to {ICON_PATH} or remove it, then run this again')
    if a.icon_action == 'set':
        source = pathlib.Path(a.file).expanduser()
        try:
            raw = source.read_bytes()
        except OSError as error:
            die(f'{a.file}: {error.strerror or error}')
        problem = icon_problem(raw)
        if problem:
            die(f'{a.file}: {problem}')
        kind, generated = image_size(raw)[0], False
    else:
        if path.exists() and not a.force and not generated_icon_file(path):
            die(f"{ICON_PATH} is the app's own icon (or can't be read as a generated one): keep it, or --force to "
                'replace it with a generated one')
        raw, kind, generated = generated_icon(here), 'png', True
    kustomization = local / 'base' / 'kustomization.yaml'
    new = None
    if kustomization.is_file():
        text = kustomization.read_text()
        if path.name not in (kustomization_resources(text) or []):
            new = edit_kustomization(text, path.name)
            if new is None:
                die(f'could not add {path.name} to {DEPLOY}/base/kustomization.yaml without changing its other '
                    'resources (an unusual layout): nothing written. List it by hand, or write resources as a block '
                    'list (`resources:` then `  - deployment.yaml` lines)')
    path.write_text(icon_manifest(kind, raw, generated=generated))
    if new is not None:
        kustomization.write_text(new)
    size = image_size(raw)
    step = (f'`magehand check`, then commit {ICON_PATH} and merge: the tile shows it within minutes of the deploy')
    if a.json:
        print(json.dumps({'action': a.icon_action, 'file': ICON_PATH, 'format': kind, 'side': size[1],
                          'bytes': len(raw), 'generated': generated,
                          'kustomization': f'{DEPLOY}/base/kustomization.yaml' if new is not None else None,
                          'next': step}, indent=1))
        return
    print(f'wrote {ICON_PATH}: {"a generated " if generated else ""}{kind.upper()} {size[1]} px, '
          f'{max(1, len(raw) // 1024)} KiB')
    if new is not None:
        print(f'added it to {DEPLOY}/base/kustomization.yaml')
    elif not kustomization.is_file():
        print(f"warning: no {DEPLOY}/base/kustomization.yaml: list {path.name} in the base's resources",
              file=sys.stderr)
    print(next_line(step))


# `magehand fetch`: the scaffold of an app's fetch zone (homelab docs/fetch-zones.md; guide: fetch).
FETCH_BLOCK = ('\n# The fetch zone (magehand guide fetch): its own namespace, reaching only the public web on 80/443\n'
               '# and this queue; deploy/fetch/ holds the fetcher.\n'
               'fetch:\n  services:\n    queue: {type: redis}\n')
FETCH_MEMORY = '256Mi'
FETCH_MAX_MEMORY_MI = 2048  # the zone's LimitRange (a build worker: CAD, homelab B31; Blender, B34) (homelab platform/agent-apps-baseline-fetch/limit-range.yaml)
FETCH_QUEUE_FILE = 'fetch-queue.yaml'
FETCH_HEADER = '# Written by `magehand fetch init`. Edit it freely; `magehand check` checks it.\n'
# The start-up gate (homelab#1358): right after a VM reboot a new pod can reach the Kubernetes API, the node and the
# kubelet for under a second, before kube-router writes the zone's rules. An init container in the fetcher's own image
# waits until the API has been unreachable three times in a row (60 s at most, then it fails and the pod retries), so
# the fetcher never starts in that window. One script per runtime the app's image can run; another runtime gets none
# and a warning naming the guide's section.
FETCH_GATE_SECONDS = 60
FETCH_GATES = {
    'python': ("import os, socket, sys, time\n"
               "host, port = os.environ['KUBERNETES_SERVICE_HOST'], int(os.environ['KUBERNETES_SERVICE_PORT'])\n"
               f"closed, deadline = 0, time.monotonic() + {FETCH_GATE_SECONDS}\n"
               "while closed < 3:\n"
               "    try:\n"
               "        socket.create_connection((host, port), timeout=0.5).close()\n"
               "        closed = 0\n"
               "    except OSError:\n"
               "        closed += 1\n"
               "        if closed == 3:\n"
               "            break\n"
               "    if time.monotonic() > deadline:\n"
               "        sys.exit('the Kubernetes API is still reachable: the fetch zone has no network rules yet')\n"
               "    time.sleep(0.5)\n"),
    'node': ("const net = require('net');\n"
             "const host = process.env.KUBERNETES_SERVICE_HOST, port = Number(process.env.KUBERNETES_SERVICE_PORT);\n"
             "if (!host || !port) { console.error('no KUBERNETES_SERVICE_HOST/PORT'); process.exit(1); }\n"
             f"let closed = 0; const deadline = Date.now() + {FETCH_GATE_SECONDS * 1000};\n"
             "function probe() {\n"
             "  let settled = false;\n"
             "  const socket = net.connect({host, port});\n"
             "  const done = (open) => {\n"
             "    if (settled) return;\n"
             "    settled = true;\n"
             "    socket.destroy();\n"
             "    closed = open ? 0 : closed + 1;\n"
             "    if (closed === 3) process.exit(0);\n"
             "    if (Date.now() > deadline) {\n"
             "      console.error('the Kubernetes API is still reachable: the fetch zone has no network rules yet');\n"
             "      process.exit(1);\n"
             "    }\n"
             "    setTimeout(probe, 500);\n"
             "  };\n"
             "  socket.setTimeout(500, () => done(false));\n"
             "  socket.once('connect', () => done(true));\n"
             "  socket.once('error', () => done(false));\n"
             "}\n"
             "probe();\n"),
}


FETCH_NO_GATE = ('warning: the fetcher isn\'t started by python or node, so it has no start-up gate: make it wait '
                 'until the Kubernetes API is unreachable before it fetches anything (magehand guide fetch '
                 '"Start-up gate")')


def fetch_gate_runtime(command):
    """'python' or 'node' when the fetcher's command starts with that interpreter (python, python3, python3.12, a
    path to one), else None."""
    name = pathlib.PurePosixPath(str(command[0])).name if command else ''
    if re.fullmatch(r'python(3(\.\d+)?)?', name):
        return 'python'
    return 'node' if name in ('node', 'nodejs') else None


def fetch_gate_container(command, image, security):
    """The init container `wait-isolated`, or None for a runtime without a gate script."""
    runtime = fetch_gate_runtime(command)
    if not runtime:
        return None
    flags = ['-I', '-c'] if runtime == 'python' else ['-e']
    return {'name': 'wait-isolated', 'image': image, 'command': [str(command[0]), *flags, FETCH_GATES[runtime]],
            'resources': {'requests': {'cpu': '10m', 'memory': '32Mi'}, 'limits': {'memory': '64Mi'}},
            'securityContext': json.loads(json.dumps(security))}


def fetch_zone_summary(app, deployed):
    """The app's fetch zone, or None: its namespaces and whether the platform has it (`fetch: true` in the
    registered app.yaml)."""
    if 'fetch' not in (app.get('spec') or {}) and not (deployed or {}).get('fetch'):
        return None
    return {'namespace': f"{app['name']}-fetch-dev", 'prod_namespace': f"{app['name']}-fetch",
            'deployed': (deployed or {}).get('fetch') is True}


def fetch_zone_name(app, overlay):
    return f"{app['name']}-fetch-dev" if overlay == 'dev' else f"{app['name']}-fetch"


def fetcher_manifest(app, command, memory):
    """The fetcher: a Deployment running the app's image with `command`, the app pod's security settings, and only
    the queue's connection (QUEUE_URL from the zone's Secret queue-connection): none of the app's env, which may
    name its other Secrets. Started by python or node, it waits behind the start-up gate
    (`wait-isolated`, FETCH_GATES) until the zone's network rules are in place."""
    container, pod = app['container'], app['pod']
    labels = {'app.kubernetes.io/name': 'fetcher', 'app.kubernetes.io/part-of': app['name'],
              'app.kubernetes.io/component': 'fetcher'}
    fetcher = {'name': 'fetcher', 'image': container.get('image') or f'ghcr.io/davidlarrimore/homelab-apps/{app["name"]}',
               'command': list(command),
               'env': [{'name': 'QUEUE_URL', 'valueFrom': {'secretKeyRef': {'name': FETCH_SECRET, 'key': 'uri'}}}],
               'resources': {'requests': {'cpu': '10m', 'memory': f'{min(memory_mi(memory), 128)}Mi'},
                             'limits': {'memory': memory}},
               'securityContext': json.loads(json.dumps(container.get('securityContext') or {
                   'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True,
                   'capabilities': {'drop': ['ALL']}})),
               'volumeMounts': [{'name': 'tmp', 'mountPath': '/tmp'}]}  # nosec B108  # an emptyDir
    spec = {'automountServiceAccountToken': False,
            'securityContext': json.loads(json.dumps(pod.get('securityContext') or {
                'runAsNonRoot': True, 'seccompProfile': {'type': 'RuntimeDefault'}}))}
    gate = fetch_gate_container(command, fetcher['image'], fetcher['securityContext'])
    if gate:
        spec['initContainers'] = [gate]
    spec.update({'containers': [fetcher], 'volumes': [{'name': 'tmp', 'emptyDir': {'sizeLimit': '128Mi'}}]})
    return {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': 'fetcher', 'labels': dict(labels)},
            # Recreate: the zone's quota (2048Mi of limits, 256Mi of them the queue's) can't hold a second fetcher
            # beside the old one at most sizes, so a rolling update would never start the new pod.
            'spec': {'replicas': 1, 'strategy': {'type': 'Recreate'},
                     'selector': {'matchLabels': {'app.kubernetes.io/name': 'fetcher'}},
                     'template': {'metadata': {'labels': labels}, 'spec': spec}}}


def fetch_queue_secret(zone):
    """The app's copy of the queue's connection, read from the zone through the platform's store fetch-queue, with
    the queue's full name (the zone's Secret names it `queue`, which resolves only inside the zone)."""
    host = f'queue.{zone}.svc'
    return {'apiVersion': 'external-secrets.io/v1', 'kind': 'ExternalSecret', 'metadata': {'name': 'fetch-queue'},
            'spec': {'refreshInterval': '1h', 'secretStoreRef': {'kind': 'SecretStore', 'name': 'fetch-queue'},
                     'target': {'name': 'fetch-queue', 'template': {'data': {
                         'host': host, 'port': '6379', 'password': '{{ .password }}',
                         'uri': f'redis://:{{{{ .password }}}}@{host}:6379/0'}}},
                     'data': [{'secretKey': 'password',
                               'remoteRef': {'key': FETCH_SECRET, 'property': 'password'}}]}}


def cmd_fetch(a):
    app = job_app(getattr(a, 'app_flag', None), 'fetch')
    local = pathlib.Path(app['root']) / DEPLOY
    if a.fetch_action == 'init':
        fetch_init(a, app, local)
    else:
        fetch_rm(a, app, local)


class BlockDumper(yaml.SafeDumper):
    """safe_dump, with multi-line strings as literal blocks (the start-up gate's script stays readable)."""


BlockDumper.add_representer(str, lambda dumper, value: dumper.represent_scalar(
    'tag:yaml.org,2002:str', value, style='|' if '\n' in value else None))


def fetch_init(a, app, local):
    command = list(getattr(a, 'cmd', None) or [])
    if not command:
        usage('fetch', 'give the fetcher\'s command after --, e.g. magehand fetch init -- python -m app.fetcher')
    mi = memory_mi(a.memory)
    if not mi or mi > FETCH_MAX_MEMORY_MI:
        usage('fetch', f'--memory {a.memory!r}: Mi or Gi, at most {FETCH_MAX_MEMORY_MI}Mi (the zone\'s limit)')
    app_yaml = local / 'app.yaml'
    text = app_yaml.read_text()
    if re.search(r'(?m)^fetch:', text) or (local / FETCH_DIR).exists():
        die(f'{DEPLOY}/app.yaml or {DEPLOY}/{FETCH_DIR}/ already has a fetch zone: edit it, or '
            '`magehand fetch rm` first')
    overlays = [o for o in ('dev', 'prod') if (local / o / 'kustomization.yaml').is_file()]
    if 'dev' not in overlays:
        die(f'no {DEPLOY}/dev/kustomization.yaml: the app needs its dev overlay first (`magehand check` says how)')
    # Every check before any write: the overlays' kustomization edits are made (and verified) first.
    edits = {}
    for overlay in overlays:
        if (local / overlay / FETCH_QUEUE_FILE).exists():
            die(f'{DEPLOY}/{overlay}/{FETCH_QUEUE_FILE} exists: remove it first')
        new = edit_kustomization((local / overlay / 'kustomization.yaml').read_text(), FETCH_QUEUE_FILE)
        if new is None:
            die(f'could not add {FETCH_QUEUE_FILE} to {DEPLOY}/{overlay}/kustomization.yaml without changing its '
                'other resources: nothing written. Write resources as a block list and try again')
        edits[overlay] = new
    dump = lambda doc: yaml.dump(doc, Dumper=BlockDumper, sort_keys=False, default_flow_style=False)  # noqa: E731
    written = []

    def write(rel, content):
        path = local / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        written.append(f'{DEPLOY}/{rel}')
    write(f'{FETCH_DIR}/base/fetcher.yaml', FETCH_HEADER + '# The fetcher: the app\'s image with another command, '
          'reaching only the public web and its queue (QUEUE_URL).\n' + dump(fetcher_manifest(app, command, a.memory)))
    write(f'{FETCH_DIR}/base/kustomization.yaml', 'resources:\n  - fetcher.yaml\n')
    for overlay in overlays:
        zone = fetch_zone_name(app, overlay)
        write(f'{FETCH_DIR}/{overlay}/kustomization.yaml', f'namespace: {zone}\nresources:\n  - ../base\n')
        write(f'{overlay}/{FETCH_QUEUE_FILE}', FETCH_HEADER + f'# The fetch queue\'s connection for the app: Secret '
              f'fetch-queue (host, port, password, uri), reaching {zone}.\n' + dump(fetch_queue_secret(zone)))
        (local / overlay / 'kustomization.yaml').write_text(edits[overlay])
    app_yaml.write_text(text + ('' if text.endswith('\n') else '\n') + FETCH_BLOCK)
    written.append(f'{DEPLOY}/app.yaml')
    step = ('map the queue into the app: an env var from Secret fetch-queue key uri in deploy/base/deployment.yaml; '
            'then `magehand check`, commit and merge')
    if not fetch_gate_runtime(command):
        step = ('make the fetcher wait until the Kubernetes API is unreachable before it fetches anything (magehand '
                'guide fetch "Start-up gate"); ' + step)
    if a.json:
        print(json.dumps({'action': 'init', 'files': written, 'command': command, 'memory': a.memory,
                          'gate': fetch_gate_runtime(command), 'next': step}, indent=1))
        if not fetch_gate_runtime(command):
            print(FETCH_NO_GATE, file=sys.stderr)
        return
    print(f'wrote {len(written)} files: ' + ', '.join(written))
    print(f'the fetcher runs {shlex.join(command)} (memory {a.memory}) with QUEUE_URL; pop URLs from it, push results')
    if fetch_gate_runtime(command):
        print('it starts behind the init container wait-isolated, which waits until the zone\'s network rules are in '
              'place (magehand guide fetch "Start-up gate")')
    else:
        print(FETCH_NO_GATE, file=sys.stderr)
    print(next_line(step))


def without_fetch_block(text):
    """deploy/app.yaml's text without its top-level `fetch:` block, or None when the rest would not come out as the
    same request. The block `fetch init` wrote (with its comment) goes as written; an edited one runs until the
    next top-level key or the end of the file, a comment or blank line belonging to it when indented content
    follows (as the platform's deploy controller reads it)."""
    def same_request(kept):
        try:
            before, after = yaml.safe_load(text) or {}, yaml.safe_load(kept) or {}
        except yaml.YAMLError:
            return False
        return isinstance(before, dict) and isinstance(after, dict) and 'fetch' not in after \
            and after == {k: v for k, v in before.items() if k != 'fetch'}

    if FETCH_BLOCK in text and same_request(text.replace(FETCH_BLOCK, '', 1)):
        return text.replace(FETCH_BLOCK, '', 1)
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if re.match(r'^fetch:', line)), None)
    if start is None:
        return None
    filler = lambda line: not line.strip() or line.lstrip().startswith('#')  # noqa: E731
    end = start + 1
    while end < len(lines):
        if filler(lines[end]):
            nxt = next((line for line in lines[end + 1:] if not filler(line)), None)
            if nxt is None or nxt[0] not in ' \t':
                break
        elif lines[end][0] not in ' \t':
            break
        end += 1
    kept = ''.join(lines[:start] + lines[end:])
    return kept if same_request(kept) else None


def fetch_rm(a, app, local):
    # Every edit is prepared (and verified) before any file is changed or deleted.
    app_yaml = local / 'app.yaml'
    text = app_yaml.read_text()
    kept = without_fetch_block(text) if re.search(r'(?m)^fetch:', text) else text
    if kept is None:
        die(f'could not remove `fetch:` from {DEPLOY}/app.yaml without changing the rest of it: nothing changed. '
            'Remove the block by hand, then run `magehand fetch rm` again')
    edits = {}
    for overlay in ('dev', 'prod'):
        k = local / overlay / 'kustomization.yaml'
        if not k.is_file():
            continue
        listed = kustomization_resources(k.read_text())
        if listed is None:  # unreadable is not empty: it may still list fetch-queue.yaml
            die(f'{DEPLOY}/{overlay}/kustomization.yaml is not a readable Kustomization: nothing changed. Repair it, '
                'then run `magehand fetch rm` again')
        if FETCH_QUEUE_FILE in listed:
            new = edit_kustomization(k.read_text(), FETCH_QUEUE_FILE, add=False)
            if new is None:
                die(f'could not remove {FETCH_QUEUE_FILE} from {DEPLOY}/{overlay}/kustomization.yaml: nothing '
                    'changed. Remove it by hand, then run `magehand fetch rm` again')
            edits[k] = new
    removed = []
    for k, new in edits.items():
        k.write_text(new)
    for overlay in ('dev', 'prod'):
        if (local / overlay / FETCH_QUEUE_FILE).is_file():
            (local / overlay / FETCH_QUEUE_FILE).unlink()
            removed.append(f'{DEPLOY}/{overlay}/{FETCH_QUEUE_FILE}')
    zone = local / FETCH_DIR
    if zone.is_dir():
        shutil.rmtree(zone)
        removed.append(f'{DEPLOY}/{FETCH_DIR}/')
    if kept != text:
        app_yaml.write_text(kept)
        removed.append(f'{DEPLOY}/app.yaml fetch:')
    if not removed:
        die('no fetch zone in this checkout')
    step = 'remove the app\'s use of Secret fetch-queue, then `magehand check`, commit and merge: dev\'s zone goes ' \
           'with the next deploy'
    if a.json:
        print(json.dumps({'action': 'rm', 'removed': removed, 'next': step}, indent=1))
        return
    print('removed ' + ', '.join(removed))
    print(next_line(step))


def cmd_job(a):
    app = job_app(a.app_flag)
    base = pathlib.Path(app['root']) / DEPLOY / 'base'
    if a.job_action == 'add':
        job_add(a, app, base)
    elif a.job_action == 'rm':
        job_rm(a, app, base)
    else:
        job_ls(a, app)


# --- host move: change where an app runs, in stages ------------------------------------
# homelab docs/plans/railway-hosted-apps.md, "Choosing the host, and changing it". The register carries the move: the
# owner's PR adds moving_to (Start); this opens the PR that gives the repo the destination's scaffold (Build); the
# owner switches traffic (Switch) and a last register PR finishes it (Finish). Nothing on either host is removed
# here, and no data moves: the old host keeps serving until the owner switches.
HOST_MOVE_BRANCH = 'host-move-{host}'
KUBERNETES_DIRS = ('base', 'dev', 'prod', 'fetch')  # deploy/ directories a Railway app doesn't have


def register_move_lines(app, entry, dest):
    """The lines of `app`'s production register entry the owner's Start PR adds, for a move to `dest`."""
    lines = [] if entry.get('listed') else [f'{app}:', '  exposure: internal          # a lab app\'s entry needs one']
    lines.append(f'  moving_to: {dest}')
    if dest == 'railway':
        lines += ['  project: <Railway project id>', '  domain: <production host name>',
                  '  dev: <dev host name>', '  live: false']
    return lines


def lab_env_to_railway(app):
    """({VAR: deploy/app.yaml env: entry}, notes) from a lab app's Deployment env: a value becomes a setting, a
    block's Secret key `from: BLOCK.KEY`, any other Secret a secret kept in OpenBao. PORT is Railway's."""
    env, notes = {}, []
    for item in app['container'].get('env') or []:
        var = item.get('name')
        ref = ((item.get('valueFrom') or {}).get('secretKeyRef')) or {}
        if not isinstance(var, str):
            continue
        if var in RAILWAY_ENV:
            notes.append(f'{var}: Railway sets it, so env: leaves it out')
        elif 'value' in item:
            env[var] = {'setting': True, 'value': str(item['value'])}
        elif ref:
            block, _ = block_of(app, ref.get('name'))
            if block:
                env[var] = {'from': f'{block}.{ref.get("key")}'}
            else:
                # an optional key stays optional: required, Railway's deploy and release would refuse without it
                env[var] = {'secret': True, **({'optional': True} if ref.get('optional') is True else {})}
                notes.append(f'{var}: from the Secret {ref.get("name")}: now a secret, kept in OpenBao '
                             f'{railway_secrets_path(app["name"])} (dev) and {railway_secrets_path(app["name"], True)} '
                             '(production, the owner)')
        else:
            notes.append(f'{var}: neither a value nor a Secret key: declare it in env: by hand')
    for block, svc in app['services'].items():
        kind = (svc or {}).get('type')
        if kind not in RAILWAY_BLOCKS:
            notes.append(f'block {block} ({kind}): Railway has none (`magehand guide {RAILWAY_SEE}`): replace it '
                         'before the move finishes')
    return env, notes


def railway_env_to_lab(app):
    """(Deployment env items, notes) from a Railway app's env:: a block's key maps its Secret, a setting its value;
    a secret needs an ExternalSecret, which only the owner's OpenBao entry can back."""
    items, notes = [], []
    declared = app['spec'].get('env') if isinstance(app['spec'].get('env'), dict) else {}
    for var, item in declared.items():
        if not isinstance(item, dict):
            continue
        if 'from' in item:
            block, _, key = str(item['from']).partition('.')
            kind = (app['services'].get(block) or {}).get('type')
            secret = SECRET_NAME[kind].format(block) if kind in SECRET_NAME else block
            items.append({'name': var, 'valueFrom': {'secretKeyRef': {'name': secret, 'key': key}}})
        elif item.get('setting') is True and 'value' in item:
            items.append({'name': var, 'value': str(item['value'])})
        else:
            notes.append(f'{var}: kept in OpenBao: store it at apps/{app["name"]}-dev/<name> and map it with an '
                         'ExternalSecret (`magehand guide recipes "Add a secret value"`)')
    notes.append('the app signs its users in itself on Railway: in the lab, authentik does (`magehand guide '
                 'search sign-in`), and outbound mail is the outbound-mail block')
    return items, notes


def env_lines(env):
    """deploy/app.yaml's env: block for {VAR: entry}, one flow mapping per line."""
    return 'env:\n' + ''.join(f'  {var}: {yaml.safe_dump(item, default_flow_style=True, width=1000).strip()}\n'
                               for var, item in env.items())


def deployment_with_env(text, items):
    """The scaffold's deployment.yaml with `items` added to the app container's env, after SOURCE_COMMIT."""
    anchor = '            - name: SOURCE_COMMIT\n              value: unknown\n'
    block = yaml.safe_dump(items, default_flow_style=False, sort_keys=False, width=1000)
    return text.replace(anchor, anchor + ''.join(f'            {line}\n' for line in block.splitlines()), 1)


def host_move_plan(root, app, entry, dest, dry):
    """Rewrite the checkout at `root` for host `dest` (or, with `dry`, only say how): {removed: [deploy dirs],
    written: [files], env: ..., notes: [...]}."""
    local = deploy_dir(root)
    repo_name = remote_repo(root) or app
    if dest == 'railway':
        loaded = load_app(app, root, entry)
        env, notes = lab_env_to_railway(loaded)
        removed = [f'{DEPLOY}/{d}' for d in KUBERNETES_DIRS if (local / d).exists()]
        written = scaffold(root, app, repo_name, host='railway', dry=True)
        if not dry:
            text = (local / 'app.yaml').read_text()
            if 'env' in loaded['spec']:
                notes.append(f'{DEPLOY}/app.yaml already has env:, left as it is: check it against the list above')
            else:
                (local / 'app.yaml').write_text(text.rstrip('\n') + '\n' + env_lines(env))
            scaffold(root, app, repo_name, host='railway')
        return {'removed': removed, 'written': written, 'changed': [f'{DEPLOY}/app.yaml'], 'env': env, 'notes': notes}
    loaded = load_railway_app(app, local, entry)
    items, notes = railway_env_to_lab(loaded)
    written = scaffold(root, app, repo_name, host='lab', dry=True)
    if not dry:
        scaffold(root, app, repo_name, host='lab')
        deployment = pathlib.Path(root) / DEPLOY / 'base' / 'deployment.yaml'
        if f'{DEPLOY}/base/deployment.yaml' in written and items:
            deployment.write_text(deployment_with_env(deployment.read_text(), items))
    return {'removed': [], 'written': written, 'changed': [], 'env': items, 'notes': notes}


def host_move_steps(app, entry, dest):
    """What is left after the scaffold PR: the move's stages, as the plan has them."""
    old = entry['host']
    build = ("the platform's Railway reconciler sets up the project (dev behind the lab's sign-in, production); "
             if dest == 'railway' else 'merging it registers the app in the lab (Argo CD deploys dev); ')
    switch = ("the owner sets live: true in the register once production is verified on Railway's own address"
              if dest == 'railway' else "the owner adds the app's tunnel route (exposure) once production is "
                                        'verified on the lab')
    frozen = ([f"lab dev: once this merges, main has no deploy/base/, so {app}-dev stays at its last deploy and stops "
               "following main (the platform's dev deploy reports it until finish); Railway's dev takes over"]
              if dest == 'railway' and old == 'lab' else [])
    return frozen + [f'build: merge this PR; {build}cut a release there (`magehand release {app}`). Data moves now, with '
            "the owner's go-ahead, if production has any (dump and restore, copy the buckets): nothing here moves it",
            f'switch: {switch}',
            f'finish: a register PR sets host: {dest} and drops moving_to; the {old} registration goes '
            + ('(the homelab-apps apps/' + app + '/ PR)' if old == 'lab' else "(the register's Railway fields; "
               'the Railway project stays until the owner removes it)'),
            f'leftovers: `homelab app leftovers {app}` lists what is left on {old}; done when it shows only what '
            'the owner chose to keep'] + ([
                f"env: an app PR removes the env: block from {DEPLOY}/app.yaml (the lab reads env from "
                f'{DEPLOY}/base/deployment.yaml). Merge it with the finish register PR, as Railway is retired: Railway '
                'still reads env: until then, and once moving_to is gone `magehand check` refuses env: on a lab app']
                if dest == 'lab' else [])


def git_step(root, *args):
    """Run `git -C root ARGS`, or exit saying which step failed and what is left as it was."""
    out = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True)  # nosec B603 B607  # git on PATH, no shell  # noqa: PLW1510
    if out.returncode:
        said = (out.stderr or out.stdout).strip().splitlines()
        die(f'git {args[0]} failed: {said[-1] if said else "no output"}')
    return out.stdout.strip()


def cmd_host(a):
    dest = a.to
    root = checkout_top()
    app = app_checkout(root) if root else None
    if not app:
        die('run `magehand host move` in the app\'s checkout: it rewrites the checkout for the new host')
    entry = host_entry(app)
    if entry.get('problem'):
        die(f'cannot tell where {app} runs: {entry["problem"]}')
    if entry['host'] == dest:
        die(f'{app} runs on {dest} already' + (f' (moving to {entry["moving_to"]})' if entry.get('moving_to') else ''))
    if entry.get('moving_to') != dest:
        lines = '\n'.join('    ' + line for line in register_move_lines(app, entry, dest))
        die(f"the production register doesn't say {app} is moving to {dest} yet. The move starts with the owner's "
            f'homelab PR to platform/prod-apps/apps.yaml, adding to {app}\'s entry:\n{lines}\n'
            f'Once it merges and the platform publishes it (homelab-apps hosts.json, within minutes), run '
            f'`magehand host move {dest}` again. Nothing on {entry["host"]} changes until the owner switches')
    local = deploy_dir(root)
    if not local:
        die(f'{root} has no {DEPLOY}/app.yaml: nothing to move')
    if (dest == 'railway') != has_base(local):
        die(f'{app}\'s checkout already has {dest}\'s layout ({DEPLOY}/base/ '
            + ('absent' if dest == 'railway' else 'present') + '): nothing to rewrite (is the move PR merged?)')
    branch = HOST_MOVE_BRANCH.format(host=dest)
    steps = host_move_steps(app, entry, dest)
    if not a.dry_run:
        if git_out(['status', '--porcelain'], root):
            die('the checkout has uncommitted changes: commit or stash them first (the move gets a branch of its own)')
        if git_out(['rev-parse', '--verify', '--quiet', f'refs/heads/{branch}'], root) is not None:
            die(f'the branch {branch} exists already: finish its PR, or delete it (`git branch -D {branch}`)')
        git_step(root, 'fetch', '--quiet', 'origin', 'main')
        git_step(root, 'switch', '--quiet', '-c', branch, 'origin/main')
        if (dest == 'railway') != has_base(deploy_dir(root)):
            die(f"main already has {dest}'s layout: nothing to rewrite (the branch {branch} is left, empty)")
    plan = host_move_plan(root, app, entry, dest, a.dry_run)
    pr = None
    if not a.dry_run:
        if plan['removed']:
            git_step(root, 'rm', '-r', '--quiet', '--', *plan['removed'])
        git_step(root, 'add', '--', *plan['changed'], *plan['written'])
        title = f'Move {app} to {"Railway" if dest == "railway" else "the lab"}: its scaffold (magehand host move)'
        git_step(root, 'commit', '--quiet', '-m', title)
        git_step(root, 'push', '--quiet', '-u', 'origin', branch)
        body = '\n'.join([f'The scaffold for {dest}, from `magehand host move {dest}` (the register says '
                          f'`moving_to: {dest}`). Nothing on {entry["host"]} is removed and no data moves'
                          + ('; but once it merges, the lab\'s dev stops following main (it has no deploy/base/)'
                             if dest == 'railway' else '') + '.', '',
                          '**Before merging:** `magehand check`, and each note:', '',
                          *([f'- {note}' for note in plan['notes']] or ['- none']), '', '**After merging:**', '',
                          *[f'- {step}' for step in steps]])
        code, out, err = gh_cli('pr', 'create', '--draft', '--base', 'main', '--head', branch, '--title', title,
                                '--body-file', '-', stdin=body)
        if code != 0:
            die(f'the branch {branch} is pushed, but gh could not open the PR: {err}; open it with '
                f'`gh pr create --draft --head {branch}`')
        pr = out.strip()
    step = ('run it without --dry-run' if a.dry_run else
            f'`magehand check`, fix what it lists on {branch}, push until green, then `magehand pr ready`')
    if a.json:
        print(json.dumps({'app': app, 'from': entry['host'], 'to': dest, 'branch': branch, 'dry_run': a.dry_run,
                          **plan, 'pr': pr, 'steps': steps, 'next': step}, indent=1))
        return
    print(f'{app}: {entry["host"]} -> {dest}' + ('  (dry run: nothing written)' if a.dry_run else f'  (branch {branch})'))
    for rel in plan['removed']:
        print(f'  remove  {rel}/')
    for rel in plan['changed']:
        print(f'  change  {rel}  (env: from the Deployment)')
    for rel in plan['written']:
        print(f'  add     {rel}')
    for note in plan['notes']:
        print(f'  ! {note}')
    if pr:
        print(f'opened {pr} (a draft)')
    print('Then:')
    for line in steps:
        print(f'  {line}')
    print(next_line(step))


# The root help groups commands by task, most used first (each line from the
# command's short help).
GROUPS = (('start an app', ('new', 'init', 'icon', 'host')),
          ('learn the platform and check an app', ('guide', 'app', 'status', 'check', 'verify', 'api', 'db', 'mcp', 'llm')),
          ('ship an app', ('spec', 'pr', 'release', 'job', 'fetch')),
          ('run an app locally', ('run', 'dev', 'bucket', 'runtime', 'login')),
          ('this machine', ('setup', 'doctor', 'hooks', 'agents', 'upgrade')))
# Working, but not what a person needs to learn: -V and -h do version's and help's jobs, setup and upgrade
# install the skill (the agents' VM's provisioning runs `skill --install`), and check says when to update-agents.
PLUMBING = ('update-agents', 'rules', 'skill', 'version', 'help')
# Commands whose output is the result itself (data, or your own command's output): no `next:` line. Every
# other command ends its human output with next_line() and puts "next" in its --json.
NO_NEXT = ('guide', 'run', 'bucket', 'runtime', 'login', 'api', 'db', 'mcp', 'skill', 'version', 'help')
SHORT = {}


class RootParser(Parser):
    def format_help(self):
        lines = [self.format_usage().rstrip(), '', self.description, '']
        for title, names in GROUPS:
            lines.append(f'{title}:')
            lines += [f'  {name:14} {SHORT[name]}' for name in names]
            lines.append('')
        lines += [f'also: {", ".join(PLUMBING)} (rarely needed: `magehand help COMMAND`)', '', 'options:', '  -h, --help     show this help and exit', '  -V, --version  print the version and exit',
                  '', self.epilog, '']
        return '\n'.join(lines)


SUBPARSERS = {}
ROOT = []


def usage(command, message):
    """A usage error found inside a command: reported like argparse's (stderr, exit 2)."""
    SUBPARSERS[command].error(message)


def build_parser():
    root = RootParser(prog='magehand', formatter_class=argparse.RawDescriptionHelpFormatter,
                  description="build apps on the homelab: learn the platform, check an app, run it locally",
                  epilog='Run `magehand COMMAND --help` for its options and examples. '
                         'Docs: https://github.com/davidlarrimore/magehand')
    root.add_argument('-V', '--version', action='store_true', help='print the version and exit')
    sub = root.add_subparsers(dest='command', metavar='COMMAND', title='commands', parser_class=Parser)

    def command(name, func, short, text, epilog=''):
        SHORT[name] = short
        p = sub.add_parser(name, help=short, description=text, epilog=epilog,
                           formatter_class=argparse.RawDescriptionHelpFormatter)
        p.set_defaults(func=func)
        SUBPARSERS[name] = p
        return p

    def app_option(p, positional=True):
        if positional:
            p.add_argument('app', nargs='?', metavar='APP', help="the app (default: the app repo you are in; in an app's repo, only that app)")
        p.add_argument('-a', '--app', dest='app_flag', metavar='APP',
                       help="the app (default: the app repo you are in; in an app's repo, only that app)")

    def json_option(p):
        p.add_argument('--json', action='store_true', help='print JSON (for scripts and agents)')

    def runtime_option(p):
        p.add_argument('--runtime', dest='runtime_flag', choices=RUNTIMES + ('none',),
                       help='container runtime for this run (else MAGEHAND_RUNTIME, then `magehand runtime`)')

    # start an app
    p = command('new', cmd_new, "create an app's repo for the platform, or repair one",
                "create an app's private repo from homelab-app-template, invite the homelab bot (write) and add\n"
                "the rulesets 'main: owner approves' (an approval) and 'main: checks must pass' (green\n"
                f"{REQUIRED_NAMES}, no bypass); on an existing repo, add whichever is missing",
                'Uses gh as you (only the owner can create the repo).\n\n'
                'Repair: run it again on a repo made without it (`magehand doctor` says when one is). It\n'
                'invites a missing bot, gives a read-only one write, renews a pending invitation and adds a\n'
                'missing ruleset. It never removes anything, edits an existing ruleset or changes visibility\n'
                '(a public repo gets a warning and the command), leaves an archived repo (a retired app)\n'
                'alone, clones nothing when run in the repo\'s checkout, and lists only what is left for you.\n\n'
                'In the repo\'s checkout (the clone it makes, or the one you run it in) it writes the files a\n'
                'deployable app needs that are missing: deploy/ (app.yaml, base/, dev/), ui-check.yaml and, when\n'
                'there is no Dockerfile yet, a small Python app with /healthz, its tests and a Dockerfile with a\n'
                'test stage. It never overwrites a file, and it refreshes AGENTS.md\'s platform rules (what\n'
                '`update-agents` does). Commit them and open a PR: merging it registers the app and creates its\n'
                'blocks before any feature code. The homelab bot accepts the invitation by itself.\n\n'
                'The app is named after the repo unless --app-name says otherwise (the repo lab-website\n'
                'for the app lab: lab-dev.lab.davidlarrimore.com). It clones the repo into ./REPO (--dir\n'
                'DIR, or --no-clone), then lists what is left for you and what the platform does by itself.\n\n'
                'Where the app runs: --host lab (the default) or --host railway. A Railway app gets its own\n'
                'scaffold (the Dockerfile, deploy/app.yaml with env:, deploy/checks.yaml, ui-check.yaml; no\n'
                "Kubernetes files) and a third ruleset, 'production: owner's release only' (only the admin role\n"
                'and the homelab bot, the deploy step, may create, update or delete the production branch). Its entry in\n'
                'the production register (homelab platform/prod-apps/apps.yaml, host: railway) goes in by the\n'
                "owner's PR. Until it does, --host decides, for an existing repo too (it adds the missing\n"
                "Railway files and the ruleset, and removes nothing); once it does, the register decides and a\n"
                '--host that contradicts it is refused.\n\n'
                'examples:\n  magehand new elvis\n  magehand new lab-website --app-name lab\n'
                '  magehand new shop --host railway\n'
                '  magehand new elvis                 # in elvis\'s checkout: repair it, clone nothing\n'
                '  magehand new elvis --no-clone --json')
    p.add_argument('name', metavar='REPO', help="the repo's name (also the app's, unless --app-name)")
    p.add_argument('--no-clone', action='store_true', help="don't clone the new repo into ./REPO")
    p.add_argument('--dir', metavar='DIR', help='clone into DIR (default: ./REPO)')
    p.add_argument('--app-name', metavar='APP', dest='app_name',
                   help="name the app APP when the repo isn't named after it (hostnames, namespace and image "
                        'use APP); written to deploy/app.yaml as app:')
    p.add_argument('--host', choices=HOSTS, default=None,
                   help='where the app runs while the production register does not list it: lab (default) or railway; '
                        'once listed, the register decides')
    json_option(p)
    # learn the platform and check an app
    p = command('guide', cmd_guide, 'read the platform guide: search it, recipes, a topic', 'read the platform guide for apps (live from homelab-apps docs/platform)',
                'examples:\n'
                '  magehand guide                       the overview and its topics\n'
                '  magehand guide search web search     the sections that answer a question\n'
                '  magehand guide recipes               steps for common changes\n'
                '  magehand guide blocks "Web search"   one section of a topic\n'
                '  magehand guide catalog               block types and models')
    p.add_argument('topic', nargs='?', metavar='TOPIC', help='a topic, `search` or `catalog`')
    p.add_argument('rest', nargs='*', metavar='WORDS', help='a section of the topic, or what to search for')
    p = command('app', cmd_app, "an app's blocks, env vars and URLs", "show an app's blocks, the env vars its pod gets (and from where), its URLs",
                'examples:\n  magehand app                   in an app repo\n  magehand app scavenger-hunt\n'
                '  magehand app --json')
    app_option(p)
    json_option(p)
    p = command('status', cmd_status, 'where the app is: set up, registered, built, on dev and prod',
                "show where an app is: its repo's setup, deploy/ on main, registration, then its latest main "
                "commit's build, dev deploy and prod release",
                'One line per stage, each ok or saying what blocks it, then `next:`. First the lifecycle, from GitHub:\n'
                "repo (private, the homelab bot can write, the approval and required-checks rulesets), config\n"
                "(deploy/ on main) and\n"
                "register (the platform registered it). Then main's build, dev deploy and prod, and, when kubectl has\n"
                'a context, the dev pods and Argo application (read-only `kubectl get`; --no-cluster skips it).\n'
                "A Railway app (the production register's host): dev and production are Railway's deploys, read\n"
                "from its GitHub Deployments (held ones too, waiting for the platform's approval), and production\n"
                "is the production branch against the owner's latest release; no kubectl, no deploy PRs.\n"
                '--watch waits until the dev deploy (and, when readable, the pods) is done and nothing in the\n'
                'lifecycle is pending (an invitation, config, registration). Exit 1 on a failed stage, a repo\n'
                'that is not set up, or a timeout.\n\n'
                'examples:\n  magehand status\n  magehand status elvis --json\n'
                '  magehand status --watch            wait for the merge to reach dev')
    app_option(p)
    p.add_argument('--watch', action='store_true', help='wait for build and the dev deploy to finish')
    p.add_argument('--timeout', type=int, default=20, metavar='MIN', help='with --watch: give up after MIN (default: 20)')
    p.add_argument('--no-cluster', action='store_true', dest='no_cluster',
                   help="don't read the dev pods with kubectl (GitHub only)")
    p.add_argument('--interval', type=int, default=15, metavar='SEC', help=argparse.SUPPRESS)
    json_option(p)
    p = command('release', cmd_release, "cut an app's production release (the next vX.Y.Z)", "create an app's GitHub release: the next semver version, release notes, and the checks that it will deploy",
                "Picks the next version from what merged to main since the last release (Conventional Commit\n"
                "types, `!` or BREAKING CHANGE, blocks and models added or removed in deploy/app.yaml), drafts\n"
                "grouped notes and, when every check passes, creates the tag and release as you through gh,\n"
                "without asking (--confirm asks). Refuses unless main's checks and security scan are green, its\n"
                "image built and scanned, dev runs the commit, the app is approved for production and deploy/prod/\n"
                "exists. The platform deploys the release; follow it with `status`.\n\n"
                "A Railway app (the production register's host): dev is Railway's deploy of the commit and its\n"
                "post-deploy probe, and there is no deploy/prod/. The platform moves the production branch to the\n"
                "release (magehand doesn't). It refuses while a required env: secret or setting has no value in\n"
                "OpenBao's production path (apps/APP/env); when your sign-in can't read it, it asks whether the ones\n"
                "added since the last release are set (--yes: they are).\n\n"
                'examples:\n  magehand release --dry-run           the version, notes and checks only\n'
                '  magehand release                     create it when every check passes\n'
                '  magehand release --minor --confirm   force the bump, ask first')
    app_option(p)
    bump = p.add_mutually_exclusive_group()
    bump.add_argument('--major', action='store_true', help='release the next major version whatever the changes')
    bump.add_argument('--minor', action='store_true', help='release the next minor version whatever the changes')
    bump.add_argument('--patch', action='store_true', help='release the next patch version whatever the changes')
    p.add_argument('--dry-run', action='store_true', dest='dry_run', help='print the version, notes and checks; create nothing')
    p.add_argument('--confirm', action='store_true', help='ask before creating (default: a release that passes every check is created)')
    p.add_argument('--yes', action='store_true',
                   help="a Railway app whose OpenBao production path can't be read: don't ask whether the secrets "
                        'new in env: are set')
    p.add_argument('--no-cluster', action='store_true', dest='no_cluster',
                   help="don't read the dev pods with kubectl (GitHub only)")
    json_option(p)
    p = command('spec', cmd_spec, "ask the homelab bot if a spec is buildable, or a PR meets it",
                "ask the lab's Requirements Owner to check an issue's spec, or to verify a PR against it, and wait",
                'Two steps of the development model (spec, check, plan, build, verify; `magehand guide\n'
                'development-model`). `spec check N` asks whether issue N\'s `## Spec` can be built as\n'
                'written by one PR now: `ready`, or what is wrong with each requirement and the wording to fix\n'
                'it. A ready spec is what verify later holds the work to. `spec verify N` asks whether PR N\n'
                'meets every requirement of the issues it closes: `met`, or each one not met, with evidence.\n'
                'It posts one comment as you (`/spec check` or `/spec verify`), and the homelab bot answers there\n'
                'from a fresh run, usually in a few minutes; this waits for that answer (every 20 s, up to\n'
                f'--timeout, default {SPEC_TIMEOUT} minutes), prints it, and exits 0 when it is `ready` or `met`\n'
                'and 1 otherwise. Check before an issue gets `autopilot`. The homelab bot verifies an approved PR itself;\n'
                'run `spec verify` only to judge the same head again. It asks nothing while an issue the PR closes\n'
                "was edited after its last `ready` check (verify holds the PR to the checked text): it names the\n"
                '`magehand spec check N` to run first. While an earlier `/spec verify` on the PR has no answer\n'
                f'(for up to {SPEC_PENDING} minutes), it waits for that one instead of asking again.\n\n'
                "Where they work: the homelab bot answers `spec check` in an app's code repo and in homelab, and\n"
                "`spec verify` in an app's code repo only (an app's code repo: homelab-apps apps/*/app.yaml\n"
                "names it as the app's source, or the production register has a Railway app there).\n"
                'Anywhere else it posts nothing and exits 1 at once, saying what to do instead. When those\n'
                "can't be read, it asks anyway and says it couldn't confirm.\n\n"
                'examples:\n  magehand spec check 183\n  magehand spec verify 189\n  magehand spec verify 189 --json')
    ssub = p.add_subparsers(dest='spec_action', metavar='ACTION', required=True, parser_class=Parser)
    for name, short, what in (('check', "check an issue's spec: can it be built as written?", 'the issue'),
                              ('verify', 'verify a PR: does it meet every requirement of the issues it closes?', 'the PR')):
        q = ssub.add_parser(name, help=short)
        q.add_argument('number', type=int, metavar='N', help=what)
        q.add_argument('--timeout', type=int, metavar='MIN', help=f'stop waiting after MIN minutes (default {SPEC_TIMEOUT})')
        q.add_argument('--json', action='store_true', help='print a JSON object (for scripts and agents)')
    p = command('pr', cmd_pr, "mark a green PR ready and request the homelab bot's review",
                "mark a PR ready for review once its checks are green, request the homelab bot's review, and confirm it",
                'The step of the review routine that can fail silently: `gh pr edit --add-reviewer` exits 0 even\n'
                'when GitHub records nobody. `pr ready` refuses while checks are running or failed (say which),\n'
                "marks a draft ready, requests the homelab bot and reads the PR back: if the request did not stick it\n"
                'says why (the bot is not a collaborator, can only read, or has not accepted yet) and exits 1.\n'
                "On the homelab bot's own PRs it requests nobody: the owner reviews those. Open the PR with\n"
                '`gh pr create --draft`; after a push to a reviewed PR, run it again. A PR of the lab\'s that names no\n'
                'issue (`Closes #N`, `Part of #N`) is readied with a note saying so (`note` with --json).\n\n'
                '`pr answer` lists the findings of the homelab bot\'s latest review, or answers finding K with a PR comment:\n'
                'fix a finding, or answer it (which of the review\'s conditions it fails and the fact that shows it,\n'
                'or the issue it is parked in). Then `pr ready` again: the homelab bot judges the answers on the same head,\n'
                'with no push and no CI run.\n\n'
                '`pr watch` then follows the PR (reads only, every 30 s) until something needs you or it is done,\n'
                'and exits 0 when it is done (merged, approved and held, a draft gone green, or another\n'
                "author's PR reviewed) and 1 when there is something to do: the review has findings (printed with\n"
                'its open line comments), a check or the review failed, nothing picked the review up in 15\n'
                'minutes, no merge 20 minutes after the approval, or --timeout ran out (default 60). `next:`\n'
                'says what to do; --json adds `result`. Progress goes to stderr. A coding agent runs it in the\n'
                'background right after `pr ready` and works on what it reports.\n\n'
                'examples:\n  magehand pr ready          # the PR of this branch\n  magehand pr ready 12\n'
                '  magehand pr ready 12 --json\n  magehand pr answer 12\n'
                '  magehand pr answer 12 2 -m "condition 1 fails: the vendor sends digits only (fixtures/x.json)"\n'
                '  magehand pr watch 12\n  magehand pr watch 12 --timeout 10 --json')
    psub = p.add_subparsers(dest='pr_action', metavar='ACTION', required=True, parser_class=Parser)
    q = psub.add_parser('ready', help='ready a green PR and request the review, confirmed')
    q.add_argument('number', nargs='?', type=int, metavar='N', help='the PR (default: the PR of this branch)')
    q.add_argument('--force', action='store_true',
                   help="ready it though its head hasn't passed `magehand verify` here (says so on the PR)")
    q.add_argument('--json', action='store_true', help='print a JSON object (for scripts and agents)')
    q = psub.add_parser('answer', help="list the findings of the homelab bot's review, or answer one")
    q.add_argument('number', nargs='?', type=int, metavar='N', help='the PR (default: the PR of this branch)')
    q.add_argument('thread', nargs='?', type=int, metavar='K', help="the finding to answer (its number in the homelab bot's review)")
    q.add_argument('-m', '--message', metavar='TEXT', help='the answer')
    q.add_argument('--body-file', metavar='FILE', help='the answer, from a file (quotes and newlines survive)')
    q.add_argument('--json', action='store_true', help='print a JSON object (for scripts and agents)')
    q = psub.add_parser('watch', help='follow the PR until its review, a failure or the merge (for a Railway app, '
                                      "then Railway's dev deploy of it), then say what to do")
    q.add_argument('number', nargs='?', type=int, metavar='N', help='the PR (default: the PR of this branch)')
    q.add_argument('--timeout', type=int, metavar='MIN', help=f'stop waiting after MIN minutes (default {WATCH_TIMEOUT})')
    q.add_argument('--json', action='store_true', help='print a JSON object (for scripts and agents)')
    p = command('host', cmd_host, 'move an app between the lab and Railway, in stages',
                "move an app to another host (the lab or Railway): the repo's PR for the destination's scaffold",
                "Where an app runs is its production register entry (homelab platform/prod-apps/apps.yaml). A move\n"
                "goes in stages, and nothing is removed from the old host until the owner switches traffic:\n"
                "  1. start:  the owner's register PR adds moving_to: HOST (this prints it when it is missing)\n"
                "  2. build:  `host move HOST` opens the PR with the destination's scaffold (this command)\n"
                "  3. switch: the owner turns the destination on (live: true, or the tunnel route)\n"
                "  4. finish: a register PR sets host: HOST and drops moving_to; `homelab app leftovers APP`;\n"
                "     to the lab, an app PR with it removes deploy/app.yaml's env: (Railway reads it until then)\n\n"
                "Run it in the app's checkout, with no uncommitted changes: it makes the branch host-move-HOST\n"
                "from main, rewrites deploy/ for HOST, commits, pushes and opens a draft PR. To Railway: deploy/base,\n"
                "dev, prod and fetch go, and deploy/app.yaml gets env: from the Deployment's env. To the lab: the\n"
                "lab's deploy/base and dev/ are added with env: mapped into the Deployment. It lists what it can't\n"
                "convert (secrets, blocks the other host has none of). It never deletes data or anything outside\n"
                "the repo. Merging the PR changes what main deploys: to Railway, the lab's dev stays at its last\n"
                "deploy and stops following main (main has no deploy/base/); to the lab, main registers lab dev.\n\n"
                'examples:\n  magehand host move railway --dry-run\n  magehand host move railway\n'
                '  magehand host move lab --json')
    hsub = p.add_subparsers(dest='host_action', metavar='ACTION', required=True, parser_class=Parser)
    q = hsub.add_parser('move', help="open the PR that gives the app's repo the destination's scaffold")
    q.add_argument('to', choices=HOSTS, metavar='HOST', help='where the app is moving: lab or railway')
    q.add_argument('--dry-run', action='store_true', dest='dry_run', help='say what it would change; change nothing')
    q.add_argument('--json', action='store_true', help='print JSON (for scripts and agents)')
    p = command('job', cmd_job, 'add, remove and list scheduled jobs (CronJobs)', "add, remove or list the app's scheduled jobs: CronJobs in its deploy/base that run its image with another command",
                'A job is the app\'s own image run on a schedule with another command and the Deployment\'s env (its\n'
                'blocks, keys and settings), in a fresh pod that exits when the command does. `add` writes\n'
                'deploy/base/job-NAME.yaml with the settings the platform needs (no overlapping runs, a start\n'
                'deadline, the timeout, one retry, three runs kept) and lists it in the base\'s kustomization;\n'
                '`rm` removes both. Commit and merge: the platform deploys it to dev with the rest of deploy/.\n'
                'Failed and missed runs alert the owner by themselves. `ls` reads dev\'s CronJobs and runs with\n'
                'read-only `kubectl get` (--no-cluster skips it) and prints the command for the last run\'s logs.\n'
                'Make the command safe to run twice, exit non-zero on failure and write nothing then.\n\n'
                'examples:\n'
                '  magehand job add collect --schedule "15 6 * * *" -- python -m jobs.collect\n'
                '  magehand job add cleanup --schedule @hourly --timeout 2m --memory 128Mi -- python -m jobs.cleanup\n'
                '  magehand job add report --schedule "0 8 * * 1" --timezone America/New_York -- python -m jobs.report\n'
                '  magehand job ls\n'
                '  magehand job rm cleanup')
    p.add_argument('-a', '--app', dest='app_flag', metavar='APP',
                   help='the app of this checkout (kept for scripts; another app is refused)')
    jsub = p.add_subparsers(dest='job_action', metavar='ACTION', required=True, parser_class=Parser)
    q = jsub.add_parser('add', help='write a job (a CronJob) into deploy/base',
                        usage='magehand job add NAME --schedule CRON [--timezone ZONE] [--timeout DURATION] '
                              '[--memory SIZE] [--json] -- COMMAND...')
    q.add_argument('name', metavar='NAME', help='the job: lowercase letters, digits and dashes')
    q.add_argument('--schedule', required=True, metavar='CRON',
                   help='five cron fields ("15 6 * * *") or @hourly, @daily, ...; in --timezone')
    q.add_argument('--timezone', default=JOB_TIMEZONE, metavar='ZONE',
                   help='an IANA time zone for the schedule (default: %(default)s); avoid 01:00-03:00 where '
                        'clocks change')
    q.add_argument('--timeout', default=JOB_TIMEOUT, metavar='DURATION',
                   help='stop a run after this long: 90s, 10m, 2h (default: %(default)s)')
    q.add_argument('--memory', default=JOB_MEMORY, metavar='SIZE',
                   help=f'the memory limit, at most {JOB_MAX_MEMORY_MI}Mi (default: %(default)s)')
    q.add_argument('--json', action='store_true', help='print a JSON object (for scripts and agents)')
    q.set_defaults(cmd=[])  # the words after `--`: main() takes them off before parsing
    q = jsub.add_parser('rm', help='remove a job that `job add` wrote')
    q.add_argument('name', metavar='NAME')
    q.add_argument('--json', action='store_true', help='print a JSON object')
    q = jsub.add_parser('ls', help="the app's jobs and their runs in dev")
    q.add_argument('--no-cluster', action='store_true', dest='no_cluster',
                   help="don't read dev with kubectl (this checkout's files only)")
    q.add_argument('--json', action='store_true', help='print JSON')

    p = command('fetch', cmd_fetch, "scaffold the app's fetch zone (for URLs nobody vouches for)",
                "write (or remove) the app's fetch zone: a second namespace whose pods reach only the public web on\n"
                "80/443 and their queue, for work that fetches URLs a user or a crawled page supplies\n"
                '(magehand guide fetch).',
                'init writes deploy/app.yaml\'s `fetch:` block (one redis queue named queue), the fetcher in\n'
                'deploy/fetch/base (a Deployment: the app\'s image with COMMAND, its pod\'s security settings,\n'
                'QUEUE_URL from the zone\'s Secret queue-connection and nothing else; started by python or\n'
                'node, behind the init container wait-isolated, which waits until the zone\'s network rules\n'
                'are in place: magehand guide fetch "Start-up gate"), the overlays\n'
                'deploy/fetch/dev (and prod, when deploy/prod exists), and the app\'s copy of the queue\'s\n'
                'connection: Secret fetch-queue (an ExternalSecret in each of the app\'s overlays, listed in its\n'
                'kustomization). The app pushes URLs, the fetcher pops them and pushes results back; treat\n'
                'every result as untrusted. rm removes all of it.\n\n'
                'examples:\n'
                '  magehand fetch init -- python -m app.fetcher\n'
                '  magehand fetch init --memory 384Mi -- node fetcher.js\n'
                '  magehand fetch rm')
    p.add_argument('-a', '--app', dest='app_flag', metavar='APP',
                   help='the app of this checkout (another app is refused)')
    fsub = p.add_subparsers(dest='fetch_action', metavar='ACTION', required=True, parser_class=Parser)
    q = fsub.add_parser('init', help='write the fetch zone',
                        usage='magehand fetch init [--memory SIZE] [--json] -- COMMAND...')
    q.add_argument('--memory', default=FETCH_MEMORY, metavar='SIZE',
                   help=f'the fetcher\'s memory limit, at most {FETCH_MAX_MEMORY_MI}Mi (default: %(default)s)')
    q.add_argument('--json', action='store_true', help='print a JSON object (for scripts and agents)')
    q.set_defaults(cmd=[])
    q = fsub.add_parser('rm', help='remove what `fetch init` wrote')
    q.add_argument('--json', action='store_true', help='print a JSON object')
    p = command('icon', cmd_icon, "set the app's icon (its tile in the app library)", "set the app's icon: its tile in the homelab's app library",
                'The icon is deploy/base/app-icon.yaml, a ConfigMap holding the image, deployed with the rest of\n'
                'deploy/ (dev and production share it); the platform copies it to the app library within minutes.\n'
                '`set` takes the app\'s own art: a square PNG or WebP, 128 px is best (64 to 512), at most 48 KiB\n'
                '(on a Mac: sips -s format png -Z 128 art.png --out icon.png). `generate` makes one from the app\'s\n'
                'name (new apps start with it) and never replaces an icon you set unless --force. Both list the\n'
                "file in the base's kustomization.\n\n"
                'examples:\n  magehand icon set brand/icon-128.png\n  magehand icon generate\n'
                '  magehand icon set icon.webp --json')
    isub = p.add_subparsers(dest='icon_action', metavar='ACTION', required=True, parser_class=Parser)
    q = isub.add_parser('set', help="write the app's own image as its icon")
    q.add_argument('file', metavar='FILE', help='a square PNG or WebP, 128 px, at most 48 KiB')
    q.add_argument('--json', action='store_true', help='print a JSON object (for scripts and agents)')
    q = isub.add_parser('generate', help="write an icon made from the app's name")
    q.add_argument('--force', action='store_true', help='replace an icon that was set (not generated)')
    q.add_argument('--json', action='store_true', help='print a JSON object (for scripts and agents)')
    p = command('check', cmd_check, "check an app against the platform's rules (before every push)", "check an app's code and deployment against the platform's rules",
                'Run it before every push; CI runs the same check. Each finding names the guide section\n'
                'that explains it. Exit status 1 when there are errors; fix warnings or explain them in the PR.\n'
                "deploy/ is rendered with kubectl and run through the cluster's admission policies (kyverno) and\n"
                'schemas (kubeconform); a rule whose tool is missing here is skipped with a note (--strict: an error).\n\n'
                'examples:\n  magehand check                          in an app repo\n'
                '  magehand check --json\n'
                '  magehand check --ui                     CI\'s browser check, here (about a minute)\n'
                '  magehand check -a demo --code apps/demo/image --apps-dir .   in a homelab-apps checkout')
    app_option(p)
    p.add_argument('--code', default='.', metavar='DIR', help="the app's code (default: .)")
    p.add_argument('--apps-dir', metavar='DIR', help='read this homelab-apps checkout instead of GitHub (CI)')
    p.add_argument('--manifests-only', action='store_true', help='check the deployment only, not the code')
    p.add_argument('--strict', action='store_true',
                   help="a rule that can't run here (kubectl, kyverno or kubeconform missing) is an error (CI)")
    p.add_argument('--ui', action='store_true',
                   help="run CI's browser check here instead (builds the image; needs a container runtime)")
    json_option(p)
    p = command('verify', cmd_verify, "run the platform's checks on what you'll push, as CI does",
                "run the platform's static checks on this branch, as the PR's CI will",
                "The same checks as homelab-apps' checks.yaml (ruff's bug rules, ESLint's, shellcheck and the lab's\n"
                "own rules), at the commit CI uses, on the files changed since origin's default branch; then the\n"
                "repo's own .pre-commit-config.yaml, and in an app repo `magehand check`. A pass of a clean checkout\n"
                'is recorded for its commit: `magehand pr ready` asks for it. The first run installs pre-commit (and\n'
                'ESLint where there is JS/TS), hash-locked, into the cache; later runs take seconds. Exit 1 when a\n'
                "check fails. `magehand hooks install` runs it before every push.\n\n"
                'examples:\n  magehand verify\n  magehand verify --all          every file (the backlog, not only your change)\n'
                '  magehand verify --only eslint\n  magehand verify --json')
    p.add_argument('--all', action='store_true', help='check every file, not only the ones this branch changes')
    p.add_argument('--only', choices=HOOKS, metavar='CHECK', help=f'run one check: {", ".join(HOOKS)}')
    p.add_argument('--apps-dir', metavar='DIR', help="read this homelab-apps checkout's checks instead of GitHub's")
    p.add_argument('--pre-push', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('push_args', nargs='*', help=argparse.SUPPRESS)  # git gives the hook the remote's name and URL
    json_option(p)
    p = command('hooks', cmd_hooks, 'install the pre-push hook that runs verify', "install, check or remove the git pre-push hook that runs `magehand verify`",
                'The hook runs `magehand verify --pre-push` on the commits being pushed and stops the push when\n'
                'a check fails. It never replaces another tool\'s hook (it says what to add to it instead); without\n'
                'magehand on PATH it lets the push through with a warning (CI still checks the PR). `git push\n'
                '--no-verify` skips it in an emergency. `magehand new` installs it; `magehand doctor` reports it.\n\n'
                'examples:\n  magehand hooks install\n  magehand hooks status --json\n  magehand hooks remove')
    hsub = p.add_subparsers(dest='hooks_action', metavar='ACTION', required=True, parser_class=Parser)
    for name, short in (('install', 'write the pre-push hook (safe to re-run)'), ('status', 'say whether it is installed'),
                        ('remove', "remove magehand's hook (never another tool's)")):
        q = hsub.add_parser(name, help=short)
        q.add_argument('--json', action='store_true', help='print a JSON object (for scripts and agents)')
    p = command('agents', cmd_agents_sync, "set up this checkout's coding agents for its kind",
                "set up each coding agent in this checkout for its kind (magehand.yaml: an app or a Designer project)",
                'Gives Claude Code, Codex, Antigravity and opencode what this kind of project uses, in this repo only:\n'
                '- the kind\'s skills in .agents/skills/ (Codex, Antigravity and opencode read it), from homelab-apps\n'
                '  (an app: homelab-dev and the design skills; a Designer project: homelab-designer), kept out of Git\n'
                '  through .git/info/exclude (this clone only: nothing to commit);\n'
                "- Claude Code: the kind's plugin installed and updated, where the repo's .claude/settings.json\n"
                "  enables it, and an app's design skills in .claude/skills/ (out of Git too);\n"
                "- an app: the platform's working rules, .magehand/workflow.md (`magehand rules`).\n"
                'It never writes a committed file: what is wrong in one is reported, with the fix. `status`, `check`,\n'
                '`verify`, `new` and a new Claude Code session run it quietly, asking GitHub at most every 6 hours.\n'
                'Outside an app or a Designer project it does nothing.\n\n'
                'examples:\n  magehand agents sync\n  magehand agents sync --check          exit 1 if anything is missing or out of date, writes nothing\n'
                '  magehand agents sync --json')
    asub = p.add_subparsers(dest='agents_action', metavar='ACTION', required=True, parser_class=Parser)
    q = asub.add_parser('sync', help="bring this checkout's coding-agent setup to its kind")
    q.add_argument('--code', default='.', metavar='DIR', help='the checkout (default: .)')
    q.add_argument('--check', action='store_true',
                   help='only report what is missing or out of date (exit 1 if so; a fresh clone has it all missing)')
    q.add_argument('--quiet', action='store_true', help='print nothing; ask GitHub at most every 6 hours (hooks)')
    json_option(q)
    p = command('init', cmd_init, 'say what kind of project an existing repo is, in a PR',
                "set up an existing repo as an app, a Designer project or a basic project, through a draft PR",
                'Writes what a repo made from its kind\'s template has, merged into what the repo already has:\n'
                "- magehand.yaml (`kind: app`, `designer` or `basic`);\n"
                "- AGENTS.md: the template's platform part on top, the repo's own rules kept below it (an app's\n"
                '  under "## This app", a Designer project\'s under "## This repo"); a basic project\'s is untouched;\n'
                "- CLAUDE.md: `@AGENTS.md` (and an app's `@.magehand/workflow.md`) added at the top;\n"
                "- .claude/settings.json: the kind's plugin turned on (not for a basic project);\n"
                "- .gitignore: the template's entries it lacks (never one that would ignore a tracked file).\n"
                "It builds the commit from origin's default branch without touching your checkout (a Git LFS repo's\n"
                'assets are never fetched), shows the diff, asks, then pushes the branch magehand-init and opens a\n'
                "draft PR. It reports the repo's own skills that share a name with one the kind brings, and leaves\n"
                "them. An app's GitHub side (the bot, rulesets, checks) is `magehand new`'s: init lists it in the\n"
                'steps left. A repo that already says its kind gets only what it is missing.\n\n'
                'examples:\n  magehand init --kind basic --dry-run   the preview only\n'
                '  magehand init --kind designer\n  magehand init --kind app --yes         no question (scripts)')
    p.add_argument('--kind', required=True, choices=PROJECT_KINDS, help='what the repo is')
    p.add_argument('--code', default='.', metavar='DIR', help='the checkout (default: .)')
    p.add_argument('--dry-run', action='store_true', help='show what the PR would hold; push nothing')
    p.add_argument('--yes', action='store_true', help='open the PR without asking')
    json_option(p)
    p = command('update-agents', cmd_agents, "update this repo's AGENTS.md from the template", "update the platform rules in this repo's AGENTS.md from homelab-app-template",
                'Replaces everything above the "## This app" heading with the template\'s current text and keeps\n'
                "the heading and everything below it (the app's own notes). When the template's header has the marker\n"
                "(the rules are .magehand/workflow.md), it also adds `@.magehand/workflow.md` to CLAUDE.md. Writes only\n"
                "those two files; commit them yourself.\n\n"
                'examples:\n  magehand update-agents\n  magehand update-agents --check          exit 1 if out of date, writes nothing')
    p.add_argument('--code', default='.', metavar='DIR', help="the app's repo (default: .)")
    p.add_argument('--check', action='store_true', help='only report whether it is out of date (exit 1 if so)')
    json_option(p)
    p = command('rules', cmd_rules, "write the platform's working rules into this checkout", "write the platform's working rules for agents into this app checkout (.magehand/workflow.md)",
                'Writes the guide page `magehand guide workflow` to .magehand/workflow.md, which the app\'s CLAUDE.md\n'
                'imports, and keeps it out of Git through .git/info/exclude (this clone only; nothing to commit).\n'
                '`status`, `check`, `verify` and `new` do the same quietly, and a new Claude Code session refreshes\n'
                'it; run it yourself before a headless agent run on a fresh clone.\n\n'
                'examples:\n  magehand rules\n  magehand rules --check          exit 1 if missing or out of date, writes nothing\n'
                '  magehand rules --json')
    p.add_argument('--code', default='.', metavar='DIR', help="the app's checkout (default: .)")
    p.add_argument('--check', action='store_true', help='only report whether it is missing or out of date (exit 1 if so)')
    json_option(p)
    # run it locally
    p = command('login', cmd_login, 'sign in to OpenBao and app APIs with your passkey', 'sign in through authentik with your passkey: OpenBao (keys for `run`) and app APIs (`api`); up to a week',
                'One sign-in per machine, for every app, for as long as the homelab allows (up to a week; a\n'
                'shorter session is renewed while you use it). App-API tokens last an hour and renew by themselves.\n'
                'Commands that need it show the time left and, in a terminal, offer to sign in again when it\n'
                'has expired. An agent cannot tap the passkey: check first (a check renews too).\n\n'
                'examples:\n  magehand login\n  magehand login --check            exit 1 unless signed in, 10+ min left\n'
                '  magehand login --check --min 30 --json')
    p.add_argument('--check', action='store_true', help='only report the time left (exit 1 when signed out or low)')
    p.add_argument('--min', type=int, default=SIGNIN_WARN // 60, metavar='N',
                   help='with --check: minutes that must remain (default: %(default)s)')
    json_option(p)
    p = command('api', cmd_api, "call the app's API on dev or production, as you",
                "send one HTTP request to the app's dev (or --prod) URL, signed in as you (`magehand login`)",
                'The request goes through the platform\'s sign-in like your browser: the app sees you in its\n'
                'X-authentik-* headers. A sleeping dev app is woken first (its waiting page is never the answer).\n'
                'The body goes to stdout and a status line to stderr; exit 0 on 2xx/3xx, 1 otherwise (--json\n'
                'says why: signed_out; refused, by the host though authentik accepts you; unverified or\n'
                'renewal_failed, try again shortly; asleep; unreachable). Redirects are not followed. In an\n'
                'app\'s checkout it calls that app only. *.lab hosts need the home network. A write (POST, PUT,\n'
                'PATCH, DELETE) carries the app\'s own Origin, as a browser on its page would: apps refuse\n'
                'writes without it\n'
                '(-H "Origin: ..." replaces it).\n\n'
                "A Railway app (the production register's host): its register names, dev behind the lab's\n"
                "sign-in as above; a sleeping dev's 502 is retried (a write waits for its health path first);\n"
                '--prod only once production is live, and without your lab token (the app signs users in).\n\n'
                'examples:\n  magehand api /api/health\n  magehand api -a career-scout /api/jobs --json\n'
                "  magehand api /api/items -d '{\"name\": \"x\"}'          POST, JSON\n"
                '  magehand api /api/items/7 -X DELETE\n'
                '  magehand api /api/import -d @items.json --prod     production: real data\n\n'
                'Your own HTTP client (curl, requests, a test suite): `magehand api token` prints the access\n'
                'token (1h, renewed first so 10+ minutes are left; the same for every app). Send it as\n'
                '`Authorization: Bearer TOKEN` to the app\'s URL (`magehand app` lists them), and on a write\n'
                '`Origin: https://APP-HOST` too; get a new token when it expires. Keep it out of files, logs\n'
                'and commits.\n'
                '  curl -H "Authorization: Bearer $(magehand api token)" https://APP-dev.lab.davidlarrimore.com/api/x\n'
                '  magehand api token --json                          {token, expires_at, seconds_left}')
    p.add_argument('path', metavar='PATH', help="the path on the app, from / (with any ?query); or `token`")
    app_option(p, positional=False)
    p.add_argument('--prod', action='store_true', help='call production (default: dev)')
    p.add_argument('-X', '--method', metavar='METHOD', help='HTTP method (default: GET, or POST with --data)')
    p.add_argument('-d', '--data', metavar='DATA', help='request body: text, @FILE or @- for stdin')
    p.add_argument('-H', '--header', action='append', metavar='"NAME: VALUE"', help='an extra header (repeatable)')
    p.add_argument('--wait', type=int, default=120, metavar='SECONDS',
                   help='how long to wait for a sleeping dev app (default: %(default)s)')
    json_option(p)
    p = command('db', cmd_db, "read the app's database on dev or production, read-only",
                "read the app's postgres block on dev (or --prod production): run a query, list its tables,\n"
                "open psql or a port for another client. It can't write",
                'Uses your sign-in (`magehand login`): OpenBao makes a login that can only read and ends within\n'
                'the hour, and the connection goes through Cloudflare. Both are closed when the command ends. It\n'
                'is the same for a lab app and a Railway app. It needs the home network (or its VPN).\n'
                'A sleeping dev is woken first. The database stops a statement after 30 seconds. Needs psql and\n'
                'cloudflared (brew install libpq cloudflared).\n\n'
                'Results go to stdout, everything else to stderr; exit 1 on any failure, a refused write\n'
                'included. A lab agent reads dev only. Production is real people\'s data: --prod only when the\n'
                'owner asks for it.\n\n'
                'examples:\n  magehand db tables                          tables and views, with estimated rows\n'
                '  magehand db describe waitlist               its columns\n'
                '  magehand db query "select * from waitlist_summary"\n'
                '  magehand db query @report.sql --json        from a file (@- for stdin)\n'
                '  magehand db query -a career-scout "select count(*) from jobs" --prod\n'
                '  magehand db connect                         psql\n'
                '  magehand db connect --port                  a port and login for TablePlus, until Ctrl+C')
    p.add_argument('action', choices=('query', 'tables', 'describe', 'connect'),
                   metavar='query|tables|describe|connect', help='what to do (see the examples)')
    p.add_argument('target', nargs='?', metavar='SQL|NAME',
                   help='with query: one statement, @FILE or @- for stdin; with describe: a table or view')
    app_option(p, positional=False)
    p.add_argument('--prod', action='store_true', help='read production (default: dev)')
    p.add_argument('--limit', type=int, default=DB_ROWS, metavar='N',
                   help='with query: stop after N rows (default: %(default)s)')
    p.add_argument('--port', type=int, nargs='?', const=0, default=None, metavar='N',
                   help='with connect: hold local port N (default: a free one) open for another client')
    p.add_argument('--wait', type=int, default=DB_WAIT, metavar='SECONDS',
                   help='how long to wait for a sleeping dev database (default: %(default)s)')
    json_option(p)
    p = command('mcp', cmd_mcp, "list or call a dev app's MCP tools, as a lab agent",
                "list or call the tools of the app's dev MCP server (`magehand guide mcp`) on the official MCP\n"
                "SDK's client, as a lab agent",
                'The agent\'s own dev token (MAGEHAND_AGENT_TOKEN) is exchanged at authentik for one for the\n'
                'server\'s sign-in, mcp-APP-dev (RFC 8693); the server sees the agent as the caller. A sleeping dev\n'
                'answers with its waiting page until it is up: the call is retried for --wait seconds.\n'
                'Results go to stdout (a call: its text content; --json: the whole result); exit 1 when the call\n'
                'fails or the tool returns an error (isError). Dev only, home network (or the VM). The owner calls\n'
                "a dev server through Claude Code's /mcp, with it in .mcp.json (`magehand guide mcp Connecting`).\n\n"
                'examples:\n  magehand mcp tools\n  magehand mcp -a designer tools --json\n'
                "  magehand mcp call find '{\"query\": \"lamp\"}'\n"
                '  magehand mcp -a designer call projects --json\n'
                '  magehand mcp call save @args.json')
    p.add_argument('action', choices=('tools', 'call'), metavar='tools|call',
                   help='tools: list the tools; call: call one')
    p.add_argument('tool', nargs='?', metavar='TOOL', help='with call: the tool')
    p.add_argument('arguments', nargs='?', metavar='ARGS',
                   help="with call: the tool's arguments, a JSON object: text, @FILE or @- for stdin (default: {})")
    app_option(p, positional=False)
    p.add_argument('--wait', type=int, default=MCP_WAIT, metavar='SECONDS',
                   help='how long to wait for a sleeping dev app (default: %(default)s)')
    json_option(p)
    p = command('dev', cmd_dev, 'local postgres/redis/bucket blocks: up, down, status', "start, stop or show local containers for the app's postgres/redis/bucket blocks",
                'Also makes local values for secret blocks. llm keys need nothing here: they come from\n'
                'OpenBao when the app runs.\n\n'
                'A bucket block runs the platform\'s own Garage (one container, its data in a volume that\n'
                'survives a restart and goes only with `down`), with one bucket capped at 1 GB and a key limited\n'
                'to it. A public bucket\'s local `url` is the S3 path: it needs the key (no anonymous reads).\n\n'
                'examples:\n  magehand dev up\n  magehand dev            (status)\n'
                '  magehand dev down       (deletes the local data)')
    p.add_argument('action', nargs='?', default='status', choices=('up', 'down', 'status'),
                   help='up, down or status (default)')
    app_option(p)
    runtime_option(p)
    p = command('bucket', cmd_bucket, "list, copy, sync and link an app's object storage", "read and write the app's `bucket` blocks with the keys the platform hands the app",
                'Works only on the app whose repo you are in (--app may name it, never another). BUCKET is one of its\n'
                'bucket blocks\n'
                '(a service of type bucket in app.yaml). --env picks where:\n'
                'dev (default) and prod read the keys from OpenBao (`magehand login`); local uses the Garage\n'
                '`magehand dev up` started. An internal bucket exists only in the cluster, so use --env local.\n'
                'Prod writes are yours to decide: --env prod uploads to real data.\n\n'
                'examples:\n'
                '  magehand bucket ls files                 top level of the bucket\n'
                '  magehand bucket ls files/reports/        under a prefix (-r for everything)\n'
                '  magehand bucket cp latest.json files/data/latest.json\n'
                '  magehand bucket cp files/data/latest.json ./latest.json\n'
                '  magehand bucket sync ./site files/site   upload what changed (no deletes)\n'
                '  magehand bucket url files/data/latest.json   the public URL (access: public)\n'
                '  magehand bucket usage                    objects and bytes of each bucket against the cap\n'
                '  magehand bucket cp ./files/x files/x     a local path that starts with a bucket name: ./\n'
                '  magehand bucket --env local ls files     against the local store')
    p.add_argument('-a', '--app', dest='app_flag', metavar='APP',
                   help="the app of this checkout (kept for scripts; another app is refused)")
    p.add_argument('--env', choices=BUCKET_ENVS, help='local, dev (default) or prod')
    bsub = p.add_subparsers(dest='bucket_action', metavar='ACTION', required=True, parser_class=Parser)
    q = bsub.add_parser('ls', help='list objects')
    q.add_argument('target', metavar='BUCKET[/PREFIX]')
    q.add_argument('-r', '--recursive', action='store_true', help='everything under the prefix, not one level')
    q.add_argument('--json', action='store_true', help='print JSON')
    q = bsub.add_parser('cp', help='copy one file up or down')
    q.add_argument('source', metavar='SOURCE', help='a file, or BUCKET/KEY to download')
    q.add_argument('dest', metavar='DEST', help='BUCKET/KEY to upload to (a trailing / keeps the file name), or a file')
    q.add_argument('--content-type', help='Content-Type (default: guessed from the name)')
    q.add_argument('--cache-control', help='Cache-Control to store with the object')
    q.add_argument('--json', action='store_true', help='print a JSON object (for scripts and agents)')
    q = bsub.add_parser('sync', help='upload the files that changed (never deletes)')
    q.add_argument('source', metavar='DIR')
    q.add_argument('dest', metavar='BUCKET[/PREFIX]')
    q.add_argument('--dry-run', action='store_true', help='say what would be uploaded')
    q.add_argument('--cache-control', help='Cache-Control to store with each object')
    q.add_argument('--json', action='store_true', help='print a JSON object (progress goes to stderr)')
    q = bsub.add_parser('usage', help='objects and bytes against the 1 GB cap')
    q.add_argument('target', nargs='?', metavar='BUCKET', help='one bucket block (default: all of the app\'s)')
    q.add_argument('--json', action='store_true', help='print JSON')
    q = bsub.add_parser('url', help='the public URL of an object')
    q.add_argument('target', metavar='BUCKET/KEY')
    q.add_argument('--json', action='store_true', help='print a JSON object')
    p = command('llm', cmd_llm, "the app's LLM tokens and cost, dev and prod", "the app's LLM usage: tokens, "
                'calls and LLM cost of each llm block, from the platform',
                "The platform's own figures (LiteLLM, the gateway that bills the budget): the budget period's\n"
                'cost, the budget and when it resets, and for a range the calls, input (cached) and output\n'
                '(reasoning) tokens, searches, images and cost. Dev and production are shown apart, with a total\n'
                "for both only when both could be read. Read-only: no model call, nothing sent to the app. The\n"
                "keys come from OpenBao (`magehand login`) and go only to the platform's usage endpoint.\n"
                'Tag calls with `x-litellm-tags: stage:<step>,prompt:<id>` to group by them\n'
                '(`magehand guide blocks "LLM usage"`). A lab agent sees its own model key\'s usage only.\n\n'
                'examples:\n'
                '  magehand llm usage                     dev and prod, this budget period\n'
                '  magehand llm usage --env dev --by prompt\n'
                '  magehand llm usage --by model --since 2026-11-01 --until 2026-11-15\n'
                '  magehand llm usage --json              for agents')
    lsub = p.add_subparsers(dest='llm_action', metavar='ACTION', required=True, parser_class=Parser)
    q = lsub.add_parser('usage', help='tokens and LLM cost of each llm block, dev and prod')
    app_option(q, positional=False)
    q.add_argument('--env', choices=LLM_USAGE_ENVS, help='one environment (default: dev and prod)')
    q.add_argument('--by', choices=LLM_USAGE_BY, help='group the range by kind, model or the stage:/prompt: tag')
    q.add_argument('--since', metavar='DATE', help='YYYY-MM-DD (UTC) or an ISO time with a zone (default: the '
                   'start of the budget period)')
    q.add_argument('--until', metavar='DATE', help='YYYY-MM-DD (its whole day, UTC) or an ISO time (default: now)')
    json_option(q)
    p = command('run', cmd_run, "run a command or the app's image with its pod's env", "run a command, or the app's image, with the env the app's pod gets",
                'Secrets come from OpenBao and local containers, never from disk. A proxy on 127.0.0.1:8080\n'
                'adds the X-authentik-* headers Traefik would, as you.\n\n'
                'Keys are read from OpenBao once, when it starts (the time left on your sign-in is shown), so\n'
                'a run keeps working after the session expires; sign in again before starting a new one.\n\n'
                'examples:\n  magehand run -- python -B app.py\n  magehand run --no-proxy -- npm run dev\n'
                '  magehand run --container        build the Dockerfile and run the image as its pod runs')
    app_option(p, positional=False)
    p.add_argument('--no-proxy', action='store_true', help='no identity proxy; use the app port directly')
    p.add_argument('--container', action='store_true',
                   help="build the repo's Dockerfile and run the image as its pod runs")
    p.add_argument('--no-build', action='store_true', help='with --container: reuse the last build')
    runtime_option(p)
    p.add_argument('cmd', nargs=argparse.REMAINDER, metavar='-- CMD', help='the command to run')
    p = command('runtime', cmd_runtime, 'show or set the container runtime', 'show or set the container runtime for local blocks and run --container',
                f'Supported: {SUPPORTED}. Detection runs `<cli> info` as you (no sudo).\n'
                'Precedence: --runtime > MAGEHAND_RUNTIME > this setting > automatic.\n\n'
                'examples:\n  magehand runtime           what this machine has, and which one is used\n'
                '  magehand runtime docker    always use docker (or podman)\n'
                '  magehand runtime none      no containers\n'
                '  magehand runtime auto      the first running one (the default)')
    p.add_argument('runtime', nargs='?', choices=RUNTIMES + ('none', 'auto'), metavar='RUNTIME',
                   help=f'{", ".join(RUNTIMES)}, none or auto; omit it to show')
    json_option(p)
    # this machine
    p = command('setup', cmd_setup, 'set this machine up (once)', 'set this machine up once: GitHub, container runtime, *.lab names, '
                'sign-in, the skill, pre-approved commands',
                'Step 6 lets Claude Code and Codex run read-only magehand and gh commands without asking, and\n'
                'refuses merges, releases and tag pushes: one list, written as a Claude Code plugin\n'
                f'($CLAUDE_CONFIG_DIR or ~/.claude, skills/{APPROVALS_PLUGIN}/) and a Codex rules file ($CODEX_HOME\n'
                f'or ~/.codex, rules/{CODEX_RULES}). `magehand upgrade` refreshes them; --undo removes them.\n\n'
                'examples:\n  magehand setup\n  magehand setup --dns 192.0.2.1\n  magehand setup --undo')
    p.add_argument('--dns', metavar='ADDRESS', help="the homelab's DNS address, if *.lab doesn't resolve "
                   '(else it asks, in a terminal)')
    p.add_argument('--undo', action='store_true', help='remove the *.lab name resolution and the pre-approved commands '
                   'setup added')
    p.add_argument('--refresh', action='store_true', help=argparse.SUPPRESS)  # upgrade's quiet mode
    p = command('doctor', cmd_doctor, "check this machine, sign-in and this app repo's setup",
                "check GitHub access, homelab reach, sign-in, the app repo's setup and the container runtime",
                'In an app repo it also checks that the homelab bot can write to it (a pending invitation is\n'
                "a note), that it is private, that the ruleset 'main: owner approves' is active on the\n"
                f'default branch, and that merges wait for {REQUIRED_NAMES} with no bypass.\n'
                'Each failure names its fix (`magehand new REPO` repairs the repo). What\n'
                'needs admin to read (the ruleset, invitations) is a note when unreadable, not a failure;\n'
                'an archived repo is not checked. Run it at the start of a session. Exit 1 on a failure.\n\n'
                'examples:\n  magehand doctor\n  magehand doctor --json')
    json_option(p)
    p = command('skill', cmd_skill, 'print the homelab-app skill, or set this machine up for the coding agents',
                f'print the homelab-app skill (from {APPS_REPO}), or set this machine up for the coding agents (on a laptop '
                'nothing machine-wide: each repo gets its skills from `magehand agents sync`)')
    p.add_argument('--install', action='store_true', help="set this machine up for it (each repo then gets its own: `agents sync`)")
    p.add_argument('--refresh', action='store_true', help=argparse.SUPPRESS)  # the session hook's background run
    command('upgrade', cmd_upgrade, 'upgrade magehand, its skill and approvals',
            'upgrade magehand the way it was installed, then refresh what setup installed (the skill, the '
            'pre-approved commands)')
    p = command('version', cmd_version, 'print the version', 'print the version, and whether a newer one exists')
    json_option(p)
    p = command('help', cmd_help, 'help for magehand or a command', 'show help for magehand or a command')
    p.add_argument('topic', nargs='?', metavar='COMMAND')
    ROOT[:] = [root]
    return root


def cmd_help(a):
    if a.topic and a.topic not in SUBPARSERS:
        close = difflib.get_close_matches(a.topic, list(SUBPARSERS), n=1)
        usage('help', f"no command '{a.topic}'" + (f"; did you mean '{close[0]}'?" if close else ''))
    (SUBPARSERS[a.topic] if a.topic else ROOT[0]).print_help()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:2] == ['runtime', 'use']:  # the 0.4.0 form keeps working
        del argv[1]
    command = None
    if argv[:1] in (['job'], ['fetch']) and '--' in argv:  # `job add NAME --schedule ... -- COMMAND`: argparse can't take a
        cut = argv.index('--')                 # positional, then options, then everything after --
        argv, command = argv[:cut], argv[cut + 1:]
    parser = build_parser()
    a = parser.parse_args(argv)
    if command is not None:
        a.cmd = command
    if a.version:
        a.command, a.func = 'version', cmd_version
    if not a.command:
        parser.print_help()
        return
    if getattr(a, 'runtime_flag', None):  # flag > MAGEHAND_RUNTIME > config file
        os.environ['MAGEHAND_RUNTIME'] = a.runtime_flag
    if a.command not in ('upgrade', 'version', 'help'):
        update_notice()
    refuse_if_managed(a.command)
    use_lab_address()
    try:
        a.func(a)
    except KeyboardInterrupt:
        sys.exit(130)
    except PinnedApp as pinned:  # a homelab-apps checkout (--apps-dir) has no manifests for a pinned app
        die(f"{pinned.name} is pinned to {pinned.pin.get('repo') or pinned.name} at {str(pinned.pin['ref'])[:7]}: "
            'its deployment is in that repo; run this in its checkout, or without --apps-dir')


if __name__ == '__main__':
    main()

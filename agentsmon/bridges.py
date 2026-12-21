"""Optional Agent2Telegram integration, keyed by config path rather than bot secrets."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time

from . import config, detect


def _path(value):
    return str(Path(value).expanduser().absolute())


# Bridge kinds: Agent2Telegram (`a2t`, the default) and Agent2TelegramTopic (`a2tt`).
MODULES = {'a2t':'agent2telegram', 'a2tt':'agent2telegramtopic'}
CONFIG_ENV = {'a2t':'AGENT2TELEGRAM_CONFIG', 'a2tt':'AGENT2TELEGRAMTOPIC_CONFIG'}


def kind_of(spec):
    return spec.get('kind') or 'a2t'


def entry(config_path, python, pythonpath='', state='', kind='a2t'):
    if kind not in MODULES:
        raise ValueError('Bridge kind must be a2t or a2tt.')
    if kind == 'a2tt' and state:
        raise ValueError('A bridge state directory applies to a2t only.')
    path = _path(config_path)
    if not os.path.isabs(python):
        raise ValueError('Bridge interpreter must be an absolute path.')
    if any('\n' in s or '\0' in s for s in (path, python, pythonpath, state)):
        raise ValueError('Bridge paths must not contain control characters.')
    tag = hashlib.sha256(path.encode()).hexdigest()[:12]
    module = MODULES[kind]
    # An a2tt instance lives in <instance>/config.json, so the instance directory names the bot.
    name = 'Telegram Bridge: '+((Path(path).parent.name+' (topics)') if kind == 'a2tt'
                                else (_session_label(path) or Path(path).stem))
    argv = [python, '-m', module, 'run', '--config', path]
    env = [CONFIG_ENV[kind]+'='+path]
    if pythonpath:
        env.append('PYTHONPATH='+pythonpath)
    if state:
        env.append('AGENT2TELEGRAM_STATE='+_path(state))
    log = str(config.state_dir()/('bridge-'+tag+'.log'))
    pattern = r'(^|[ /])'+module+' run --config '+re.escape(path)+r'($|[[:space:]])'
    item = {'name':name, 'pattern':pattern, 'bridge_config':path, 'enabled':True,
            'restart':'nohup '+shlex.join(['env']+env+argv)+' >> '+shlex.quote(log)+' 2>&1 &'}
    return {**item, 'kind':kind} if kind != 'a2t' else item


CARD = 'Telegram Bridge'
LEGACY_NAME = re.compile(r'^Telegram Bridge: .+ \[[0-9a-f]{12}\]$')


def _session_label(path):
    """The bridged tmux session name (a non-secret field) for a readable title."""
    try:
        value = json.loads(Path(path).read_text('utf-8')).get('tmux_session')
    except (OSError, ValueError, AttributeError):
        return ''
    if not isinstance(value, str):
        return ''
    return ' '.join(value.split())[:60]


def process_env(pid):
    """Read only three restart fields; never log or retain the environment."""
    keys = ('PYTHONPATH','AGENT2TELEGRAM_CONFIG','AGENT2TELEGRAM_STATE','AGENT2TELEGRAMTOPIC_CONFIG')
    try:
        raw = Path(f'/proc/{pid}/environ').read_bytes()
        return {key.decode():value.decode('utf-8') for chunk in raw.split(b'\0')
                for key, sep, value in [chunk.partition(b'=')] if sep and key.decode('utf-8','ignore') in keys}
    except (OSError, UnicodeError):
        pass
    if sys.platform == 'darwin':
        r = detect._run(['ps','eww','-p',str(pid),'-o','command='])
        if r and r.returncode == 0:
            return {key:match.group(1) for key in keys if (match := re.search(
                r'(?:^| )'+key+r'=(.*?)(?= [A-Za-z_][A-Za-z0-9_]*=|$)',r.stdout.rstrip()))}
    return None


def process_info(pid, command):
    """Capture only restart-relevant nonsecret env keys, never serialize all environ."""
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    by_module = {module:kind for kind, module in MODULES.items()}
    i = next((i for i,w in enumerate(words) if w in by_module), -1)
    if i < 0:
        i = next((i for i,w in enumerate(words) if Path(w).name in by_module), -1)
    if i < 0 or words[i+1:i+2] != ['run']:
        return None
    kind = by_module[Path(words[i]).name]
    # Do not mistake a shell containing a quoted command for the actual bridge.
    if Path(words[0]).name in ('sh','bash','zsh','fish'):
        return None
    env = process_env(pid)
    tail = words[i+2:]
    explicit = '--config' in tail or any(w.startswith('--config=') for w in tail)
    if env is None and not explicit:
        return None  # Unknown env-only config cannot safely be treated as default.
    env = env or {}
    # Only a2t has a default config location; an a2tt bridge needs an explicit or env config.
    cfg = env.get(CONFIG_ENV[kind]) or (str(Path.home()/'.config/agent2telegram/config.json')
                                         if kind == 'a2t' else None)
    if '--config' in tail:
        index = tail.index('--config')
        if index+1 >= len(tail):
            return None
        cfg = tail[index+1]
    else:
        cfg = next((w.split('=',1)[1] for w in tail if w.startswith('--config=')), cfg)
    if not cfg:
        return None
    python = words[0] if Path(words[0]).name.startswith('python') else None
    if python and not os.path.isabs(python):
        from .wizard import find_cli
        python = find_cli(python)
    return {'kind':kind, 'config':_path(cfg), 'python':python, 'pythonpath':env.get('PYTHONPATH',''),
            'state':env.get('AGENT2TELEGRAM_STATE','')}


def processes():
    procs, _ = detect._proc_table()
    own = detect._run(['ps','-U',str(os.getuid()),'-o','pid='])
    allowed = {int(x) for x in own.stdout.split() if x.isdigit()} if own and own.returncode == 0 else set()
    return [(pid, info) for pid, cmd in procs.items() if pid in allowed
            if (info := process_info(pid, cmd))]


def running_pids(spec):
    return [pid for pid, info in processes()
            if info['config'] == spec['bridge_config'] and info.get('kind', 'a2t') == kind_of(spec)]


def candidates():
    found = {}
    for _, info in processes():
        if info['python']:
            item = entry(info['config'], info['python'], info['pythonpath'],
                         info['state'] if info['kind'] == 'a2t' else '', info['kind'])
            found[item['bridge_config']] = item
    return list(found.values())


def register(cfg, item):
    """Idempotent shared implementation for interactive add and the public CLI."""
    entries = cfg.setdefault('daemons', [])
    existing = next((d for d in entries if d.get('bridge_config') == item['bridge_config']), None)
    if item['name'] in {d.get('name') for d in entries if d is not existing}:
        # Two bridges for the same session/file name: keep them apart with the path hash.
        item = {**item, 'name':item['name']+' ['+hashlib.sha256(item['bridge_config'].encode()).hexdigest()[:12]+']'}
    if existing:
        # Preserve explicit stopped state and custom names; only automatic titles are renamed.
        keep = item['name'] if LEGACY_NAME.match(existing.get('name', '')) else existing['name']
        item = {**item, 'enabled':existing.get('enabled', True), 'name':keep}
        existing.update(item)
    else:
        entries.append(item)
    cfg['daemons'] = [d for d in entries if not (d.get('name') == 'Telegram Bridge'
                     and d.get('pattern') == 'agent2telegram run')]
    # One card for all bridges. It is up only when every enabled bridge runs, so a healthy bot
    # never hides a dead one; the detail names the missing bridge. Per-bridge cards and the
    # legacy shared card are folded into it.
    services = [s for s in cfg.get('services', [])
                if not s.get('bridge_config') and s.get('name') != 'Telegram Bridge Status']
    if not any(s.get('kind') == 'bridges' for s in services):
        services.append({'name':CARD, 'kind':'bridges'})
    cfg['services'] = services


def status_file(spec):
    """Where an a2tt bridge writes its status: ``status_file`` in the spec, else
    ``<instance>/state/<Bot>.status.json`` next to ``<instance>/config.json``."""
    if spec.get('status_file'):
        return Path(spec['status_file']).expanduser()
    instance = Path(spec['bridge_config']).parent
    return instance/'state'/(instance.name+'.status.json')


def read_status(spec):
    """The parsed status file, or None when it is missing or unreadable (never fatal)."""
    try:
        data = json.loads(status_file(spec).read_text('utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def stale_seconds(data, now):
    """Seconds since the last heartbeat when it is older than the contract allows
    (3 heartbeats + 30 s), else None. A file without a usable timestamp says nothing."""
    updated, beat = data.get('updated_at'), data.get('heartbeat_seconds')
    if type(updated) is not int:
        return None
    if type(beat) not in (int, float) or beat <= 0:
        beat = 15
    age = now - updated
    return int(age) if age > 3*beat+30 else None


def state(spec, now=None):
    """('running' | 'down' | 'stale', note) for one configured bridge. Stale means the process
    is there but an a2tt bridge stopped refreshing its status file (hung)."""
    if not running_pids(spec):
        return 'down', ''
    if kind_of(spec) == 'a2tt':
        data = read_status(spec)
        late = stale_seconds(data, time.time() if now is None else now) if data else None
        if late is not None:
            return 'stale', f'no heartbeat for {late} s'
    return 'running', ''


def states(cfg):
    """[(spec, state, note)] for every configured, enabled bridge. A kind that is not
    configured does not appear, so it can never count as an outage."""
    return [(d, *state(d)) for d in cfg.get('daemons', []) if d.get('bridge_config') and d.get('enabled', True)]


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _model_label(value):
    if not isinstance(value, str) or not value:
        return '—'
    match = re.fullmatch(r'claude-([a-z]+)-(\d+)-(\d+)(?:-.*)?', claude_alias(value) or value)
    if match:
        return match.group(1)[:2].capitalize()+' '+match.group(2)+'.'+match.group(3)
    match = re.fullmatch(r'gpt-(\d+(?:\.\d+)?)-([a-z]+)(?:-.*)?', value)
    return match.group(1)+' '+match.group(2).capitalize() if match else value


def _status_text(value, limit=40):
    return ' '.join(value.split())[:limit] if isinstance(value, str) and value.strip() else None


def claude_alias(value):
    return 'claude-'+value if isinstance(value, str) and re.fullmatch(r'(?:opus|sonnet|haiku|fable)(?:-\d+(?:-\d+)?)?', value) else None


def _age(stamp, now):
    return max(0, int(now-stamp)) if type(stamp) in (int, float) else None


def close_ref(spec, thread):
    return hashlib.sha256(str(spec.get('bridge_config', '')).encode()).hexdigest()[:16]+':'+str(thread)


def model_default_ref(spec):
    return hashlib.sha256(('model-default:'+str(spec.get('bridge_config', ''))).encode()).hexdigest()[:24]


def model_options(value):
    if not isinstance(value, dict) or not value or len(value) > 100:
        return None
    for model, efforts in value.items():
        if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,79}", model):
            return None
        if not isinstance(efforts, list) or not 1 <= len(efforts) <= 20:
            return None
        if any(not isinstance(e, str) or not re.fullmatch(r"[a-z]{1,24}", e) for e in efforts):
            return None
    return value


def _cli_prefix(spec):
    """Build the trusted CLI prefix and environment from the bridge configuration."""
    words = shlex.split(spec.get('cli', '')) if spec.get('cli') else shlex.split(spec.get('restart', ''))
    explicit = bool(spec.get('cli'))
    module = next((i for i in range(len(words)-2) if words[i:i+2] == ['-m', 'agent2telegramtopic']), None)
    has_module = module is not None
    if module is None or module == 0:
        if not explicit:
            raise ValueError('bridge CLI unknown: set "cli" for this bridge')
        # An explicit CLI prefix may invoke the module through a console script.
        module = len(words)
    env = os.environ.copy()
    start = 0
    if explicit and words and words[0] == 'env':
        start = 1
    elif not explicit:
        start = 2 if words[0] == 'nohup' and len(words) > 1 and words[1] == 'env' else 1
    i = start
    while i < module-(0 if explicit else 1) and '=' in words[i] and not words[i].startswith('-'):
        key, value = words[i].split('=', 1); env[key] = value; i += 1
    command = words[i:module+2] if explicit and has_module else (
        words[i:] if explicit else words[module-1:module+2])
    return command, env


def close_command(spec, thread, subcommand='close'):
    command, env = _cli_prefix(spec)
    return command + [subcommand, '--config', spec['bridge_config'], '--thread', str(thread)], env


def model_default_command(cfg, params):
    """Resolve an opaque dashboard reference and verify both choices against fresh state."""
    keys = ('ref', 'model', 'effort', 'expected_model', 'expected_effort')
    if not isinstance(params, dict) or set(params) != set(keys):
        raise ValueError('invalid request')
    if not all(isinstance(v, str) and len(v) <= 80 for v in params.values()):
        raise ValueError('invalid field')
    ref, model, effort, old_model, old_effort = (params[k] for k in keys)
    matches = [s for s in topic_specs(cfg) if model_default_ref(s) == ref]
    if len(matches) != 1 or not matches[0].get('cli'):
        raise ValueError('unknown bridge')
    target = matches[0]
    found = topics(target)
    if not found or found['stale'] or not found.get('model_options'):
        raise ValueError('options unavailable')
    if (found['default_model'] or '', found['default_effort'] or '') != (old_model, old_effort):
        raise ValueError('stale selection')
    if effort not in found['model_options'].get(model, ()) or (model, effort) == (old_model, old_effort):
        raise ValueError('invalid selection')
    prefix, env = _cli_prefix(target)
    if not prefix:
        raise ValueError('missing bridge command')
    return prefix + ['model-default', '--config', target['bridge_config'], '--model', model,
                     '--effort', effort, '--expected-model', old_model, '--expected-effort', old_effort], env


def topics(spec, now=None):
    """Read-only view of the topics (lanes) an a2tt bridge reports, or None without a status file.
    Only display fields are kept; chat ids, paths and session names are dropped."""
    data = read_status(spec)
    if data is None or not isinstance(data.get('lanes'), list):
        return None
    now = time.time() if now is None else now
    items = []
    for lane in data['lanes'][:100]:
        if not isinstance(lane, dict):
            continue
        used, window = _count(lane.get('ctx_tokens')), _count(lane.get('ctx_window'))
        title = lane.get('title')
        model = _status_text(lane.get('model'))
        selected_model = _status_text(lane.get('selected_model'))
        selected_effort = _status_text(lane.get('selected_effort'))
        display_model = selected_model or model
        display_vendor = 'claude' if display_model and (display_model.startswith('claude-') or claude_alias(display_model)) else (
            'gpt' if display_model and display_model.startswith('gpt-') else None)
        ref = close_ref(spec, lane.get('thread')) if type(lane.get('thread')) is int and lane.get('status') != 'archived' else None
        items.append({'thread':lane.get('thread'), 'close_ref':ref,
                      'restart_ref':ref if lane.get('status') == 'live' else None, '_tmux_session':lane.get('tmux_session'),
                      'title':' '.join(title.split())[:80] if isinstance(title, str) else None,
                      'agent':str(lane.get('agent') or '')[:30],
                      'status':str(lane.get('status') or '')[:20],
                      'alive':lane.get('alive') is True, 'busy':lane.get('busy') is True,
                      'last_activity_age':_age(lane.get('last_activity'), now),
                      'last_compact_age':_age(lane.get('last_compact'), now),
                      'ctx_tokens':used, 'ctx_window':window,
                      'model':model, 'model_label':_model_label(model),
                      'selected_model':selected_model, 'selected_model_label':_model_label(selected_model),
                      'selected_effort':selected_effort, 'model_vendor':display_vendor,
                      'ctx_percent':round(100*used/window, 1) if used is not None and window else None})
    stamp = data.get('updated_at')
    editable = (data.get('schema') == 1 and type(stamp) is int and stamp <= now + 30
                and stale_seconds(data, now) is None)
    return {'items':items, 'default_model':_status_text(data.get('default_model'), 80),
            'default_effort':_status_text(data.get('default_effort')),
            'model_options':model_options(data.get('model_options')) if editable else None,
            'stale':stale_seconds(data, now) is not None,
            'tmux_tmpdir':data.get('tmux_tmpdir')}


def master_specs(cfg):
    """Enabled a2tt bridges that name the agent whose row should carry their topics."""
    return [d for d in topic_specs(cfg) if d.get('master')]


def topic_specs(cfg):
    """Enabled a2tt bridges whose status files can supply topic rows."""
    return [d for d in cfg.get('daemons', []) if d.get('bridge_config') and d.get('enabled', True)
            and kind_of(d) == 'a2tt']


def health(cfg):
    """(up, detail) for the shared card; None when no bridge is configured."""
    found = states(cfg)
    if not found:
        return None
    good = [d['name'] for d, st, _ in found if st == 'running']
    detail = f"{len(good)}/{len(found)} bridges running"
    for label in ('down', 'stale'):
        names = [d['name'] for d, st, _ in found if st == label]
        if names:
            detail += f'; {label}: '+', '.join(names)
    known = {a.get('name') for a in cfg.get('agents', [])}
    for d in master_specs(cfg):
        if d['master'] not in known:
            detail += f"; master {d['master']} not found"
    return len(good) == len(found), detail


def rows(cfg):
    """One row per configured bridge for the shared card, in the module-row format."""
    return [{'name':d['name'], 'up':st == 'running', 'latency':None,
             'detail':(st+(' – '+note if note else '')), 'url':''} for d, st, note in states(cfg)]


def add_noninteractive(args):
    try:
        item = entry(args.bridge_config, args.bridge_python, args.bridge_pythonpath or '', args.bridge_state or '',
                     getattr(args, 'bridge_kind', None) or 'a2t')
        cfg = config.load()
        register(cfg, item)
        config.save(cfg)
    except (OSError, ValueError) as exc:
        print(json.dumps({'ok':False,'error':str(exc)}))
        return 1
    print(json.dumps({'ok':True,'name':item['name']}))
    return 0

import shutil, subprocess
import base64
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from agentsmon import bridges, dashboard


class ModelDefaultHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.status_file = root / 'status.json'
        self.spec = {'kind':'a2tt', 'enabled':True, 'bridge_config':str(root/'bridge-config.json'),
                     'status_file':str(self.status_file),
                     'cli':'/bridge/bin/python -m agent2telegramtopic', 'master':'Boss'}
        self.cfg = {'agents':[{'name':'Boss'}], 'daemons':[self.spec],
                    'dashboard':{'auth':{'user':'fixture', 'pwhash':dashboard.password_hash('test-password')}}}
        self.write_status()
        self.server = dashboard.make_server('127.0.0.1', 0, self.cfg)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(2)

    def write_status(self, *, updated=None, defaults=('gpt-6-sol', 'high'), options=None):
        self.status_file.write_text(json.dumps({
            'schema':1, 'updated_at':int(time.time()) if updated is None else updated,
            'heartbeat_seconds':15, 'lanes':[], 'default_model':defaults[0],
            'default_effort':defaults[1], 'model_options':options or {'gpt-6-sol':['medium','high']},
            'tmux_tmpdir':'/private/tmux/path'}))

    def request(self, path, payload=None, *, auth=True, action=True, raw=None):
        headers = {}
        if auth:
            headers['Authorization'] = 'Basic '+base64.b64encode(b'fixture:test-password').decode()
        if action:
            headers['X-Agentsmon'] = 'action'
        if payload is not None:
            headers['Content-Type'] = 'application/json'
        data = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else None)
        req = urllib.request.Request(f'http://127.0.0.1:{self.server.server_port}{path}', data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=2) as response:
                return response.status, json.load(response) if response.headers.get('Content-Type','').startswith('application/json') else None
        except urllib.error.HTTPError as error:
            body = error.read()
            return error.code, json.loads(body) if body and 'application/json' in error.headers.get('Content-Type','') else None

    def params(self, **changes):
        value = {'ref':bridges.model_default_ref(self.spec), 'model':'gpt-6-sol', 'effort':'medium',
                 'expected_model':'gpt-6-sol', 'expected_effort':'high'}
        return {**value, **changes}

    def test_authenticated_action_writes_exact_model_default_argv(self):
        with patch.object(dashboard.config, 'load', return_value=self.cfg), \
             patch.object(dashboard.subprocess, 'run', return_value=type('Result', (), {'returncode':0,'stdout':'Saved\nextra','stderr':''})()) as run:
            status, data = self.request('/api/topic/model-default', self.params())
        self.assertEqual((status, data), (200, {'ok':True, 'message':'Saved'}))
        run.assert_called_once_with(
            ['/bridge/bin/python','-m','agent2telegramtopic','model-default','--config',self.spec['bridge_config'],
             '--model','gpt-6-sol','--effort','medium','--expected-model','gpt-6-sol','--expected-effort','high'],
            env=run.call_args.kwargs['env'], capture_output=True, text=True, timeout=15)

    def test_authentication_and_action_header_precede_command(self):
        with patch.object(dashboard.config, 'load', return_value=self.cfg), \
             patch.object(dashboard.subprocess, 'run') as run:
            self.assertEqual(self.request('/api/topic/model-default', self.params(), auth=False)[0], 401)
            self.assertEqual(self.request('/api/topic/model-default', self.params(), action=False)[0], 403)
            run.assert_not_called()

    def test_invalid_or_stale_selection_never_runs_command(self):
        cases = [self.params(ref='unknown'), self.params(model='unknown'), self.params(effort='invalid'),
                 self.params(expected_model='old'), self.params(expected_effort='old')]
        with patch.object(dashboard.config, 'load', return_value=self.cfg), \
             patch.object(dashboard.subprocess, 'run') as run:
            for params in cases:
                self.request('/api/topic/model-default', params)
            self.write_status(updated=int(time.time())-300)
            self.request('/api/topic/model-default', self.params())
            self.write_status()
            self.cfg['daemons'] = [{**self.spec, 'enabled':False}]
            self.request('/api/topic/model-default', self.params())
            run.assert_not_called()

    def test_oversize_and_missing_action_header_never_run_command(self):
        with patch.object(dashboard.config, 'load', return_value=self.cfg), \
             patch.object(dashboard.subprocess, 'run') as run:
            self.request('/api/topic/model-default', raw=b' '*4097)
            self.request('/api/topic/model-default', self.params(), action=False)
            run.assert_not_called()

    def test_generic_command_error_hides_output(self):
        with patch.object(dashboard.config, 'load', return_value=self.cfg), \
             patch.object(dashboard.subprocess, 'run', return_value=type('Result', (), {'returncode':2,'stdout':'private stdout','stderr':'private stderr'})()):
            _, data = self.request('/api/topic/model-default', self.params())
        self.assertFalse(data['ok'])
        self.assertNotIn('private stdout', json.dumps(data))
        self.assertNotIn('private stderr', json.dumps(data))

    def test_state_exposes_only_read_only_model_selection_fields(self):
        row = {'name':'Bridge', 'vendor':'other'}
        dashboard._apply_bridge_default(row, self.spec, bridges.topics(self.spec))
        self.assertEqual({key:row[key] for key in ('model_default_ref','model_options','default_model','default_effort')},
                         {'model_default_ref':bridges.model_default_ref(self.spec),
                          'model_options':{'gpt-6-sol':['medium','high']},
                          'default_model':'gpt-6-sol', 'default_effort':'high'})
        self.assertFalse(set(row) & {'bridge_config','status_file','tmux_tmpdir'})

    @unittest.skipUnless(shutil.which('node'), 'requires node')
    def test_dialog_preselects_current_effort_and_saves_only_after_confirmation(self):
        source = dashboard.PAGE.split('const pendingDefaults =', 1)[1].split('document.addEventListener', 1)[0]
        script = 'const pendingDefaults =' + source + r"""
const assert = require("node:assert/strict");
const elements = {}, button = {};
const document = {getElementById(id) {
  return elements[id] ||= {replaceChildren(...args) {this.items=args; this.value=""},
    querySelector(){return button},showModal(){this.open=true},close(){this.open=false}};
}};
function Option(text,value){this.value=value}
let sent;
function refresh(){}
function setTimeout(){}
function showToast(){}
async function fetch(url,opts){
  assert.equal(url, "/api/topic/model-default");
  assert.equal(opts.headers["X-Agentsmon"], "action");
  sent=JSON.parse(opts.body);
  return {ok:true,json:async()=>({ok:true})};
}
(async()=>{
  const row = {name:"Master",model_default_ref:"ref",default_model:"m1",default_effort:"high",
               model_options:{m1:["medium","high"],m2:["high","max"]}};
  chooseMaster(row);
  const model=elements["default-model"],effort=elements["default-effort"],save=elements["default-save"];
  assert.equal(model.value,"m1"); assert.equal(effort.value,"high"); assert.ok(save.disabled);
  model.value="m2";model.onchange();
  assert.deepEqual(effort.items.map(o=>o.value),["high","max"]);
  effort.value="max";effort.onchange();assert.equal(sent,undefined);
  await save.onclick();
  assert.deepEqual(sent,{ref:"ref",model:"m2",effort:"max",expected_model:"m1",expected_effort:"high"});
  assert.ok(pendingDefault(row));assert.ok(!pendingDefault({...row,default_model:"m2"}));
})().catch(err=>{console.error(err);process.exitCode=1});
"""
        subprocess.run(['node', '-e', script], check=True, timeout=5)

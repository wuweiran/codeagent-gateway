"""Built-in CodeAgent connection settings, derived from W3 Provider 0.1.9.

No credentials or plugin runtime are included.
"""
from .errors import require

DEFAULTS = {'login_url': 'https://login.huawei.com/login1/rest/hwidcenter/login',
 'auth_base': 'https://ssoproxysvr.cd-cloud-ssoproxysvr.szv.dragon.tools.huawei.com/ssoproxysvr',
 'api_base': 'https://codeagentcli.rnd.huawei.com/codeAgentPro',
 'client_id': 'com.huawei.devmind.codebot.apibot',
 'scope': '1000:1002',
 'scope_resource': 'devuc',
 'client_version': '1.2615.01',
 'department': ''}
INFERENCE_HOSTS = {'yellow': 'https://snapengine.cida.cce.prod-szv-y.dragon.tools.huawei.com',
 'green': 'https://snapengine.cida.cce.prod-szv-g.dragon.tools.huawei.com'}


def w3_config(config):
    overrides = config.get('w3', {})
    region = config.get('region', overrides.get('region', 'auto'))
    require(region in ('auto', *INFERENCE_HOSTS), 'region must be auto, yellow or green')
    require(region != 'auto' or not overrides.get('inference_base'),
            'Set an explicit region when overriding inference_base')
    return {**DEFAULTS, 'inference_base': INFERENCE_HOSTS.get(region, ''), **overrides, 'region': region}

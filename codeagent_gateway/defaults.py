"""Built-in CodeAgent connection settings, derived from W3 Provider 0.1.9.

No credentials or plugin runtime are included.
"""
from .errors import require

DEFAULTS = {'auth_base': 'https://ssoproxysvr.cd-cloud-ssoproxysvr.szv.dragon.tools.huawei.com/ssoproxysvr',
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
    region = config.get('region', overrides.get('region'))
    require(region in INFERENCE_HOSTS, 'Select region: yellow or green')
    return {**DEFAULTS, 'inference_base': INFERENCE_HOSTS[region], **overrides, 'region': region}

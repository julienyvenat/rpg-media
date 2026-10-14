import json
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request
from uuid import uuid4

def run(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT).strip()

name = 'rpg-media-validation-' + uuid4().hex[:10]
volume = name + '-data'
created = False
try:
    run('docker', 'compose', '--env-file', '.env.example', 'config', '--quiet')
    run('docker', 'compose', '--env-file', '.env.example', '-f', 'compose.yaml', '-f', 'compose.traefik.yaml', 'config', '--quiet')
    print('Compose local et override Traefik : configuration PASS', flush=True)
    run('docker', 'volume', 'create', volume)
    run('docker', 'run', '-d', '--name', name, '--read-only', '--cap-drop', 'ALL',
        '--security-opt', 'no-new-privileges:true', '--tmpfs', '/tmp:mode=1777,size=256m',
        '-p', '127.0.0.1::8000', '-v', volume + ':/var/media',
        '-e', 'MEDIA_DEVELOPMENT=false', '-e', 'MEDIA_BUDGET_EUR=0', 'rpg-media:local')
    created = True
    address = run('docker', 'port', name, '8000/tcp')
    origin = 'http://' + address
    for attempt in range(60):
        try:
            with urllib.request.urlopen(origin + '/healthz', timeout=2) as response:
                assert json.load(response) == {'status': 'ok', 'service': 'rpg-media'}
            break
        except (urllib.error.URLError, ConnectionError):
            time.sleep(1)
    else:
        raise AssertionError('healthz timeout')
    print('healthz HTTP 200 : PASS', flush=True)
    with urllib.request.urlopen(origin + '/api/openapi.json', timeout=3) as response:
        spec = json.load(response)
        assert spec['info']['title'] == 'rpg-media'
        assert '/api/v1/images' in spec['paths'] and '/api/v1/speech' in spec['paths']
    try:
        urllib.request.urlopen(origin + '/api/v1/assets', timeout=3)
        raise AssertionError('anonymous access accepted')
    except urllib.error.HTTPError as error:
        assert error.code == 401, error.code
    print('OpenAPI et refus anonyme HTTP 401 : PASS', flush=True)
    assert run('docker', 'inspect', '--format', '{{.HostConfig.ReadonlyRootfs}}', name) == 'true'
    assert run('docker', 'inspect', '--format', '{{.Config.User}}', name) == 'rpg'
    assert run('docker', 'exec', name, 'python', '-c', 'import os; print(os.getuid())') == '10001'
    run('docker', 'exec', name, 'python', '-c', "from pathlib import Path; p=Path('/var/media/runtime-check.txt'); p.write_text('persistent'); assert Path('/var/media/media.sqlite').exists()")
    run('docker', 'restart', name)
    assert run('docker', 'exec', name, 'python', '-c', "from pathlib import Path; print(Path('/var/media/runtime-check.txt').read_text())") == 'persistent'
    print('UID 10001, rootfs readonly, volume conservé au restart : PASS', flush=True)
    for attempt in range(60):
        state = run('docker', 'inspect', '--format', '{{.State.Health.Status}}', name)
        if state == 'healthy':
            break
        if state == 'unhealthy':
            raise AssertionError('Docker healthcheck unhealthy')
        time.sleep(1)
    else:
        raise AssertionError('Docker healthcheck timeout')
    print('Docker HEALTHCHECK healthy : PASS', flush=True)
    print('Image : ' + run('docker', 'image', 'inspect', '--format', '{{.Id}}', 'rpg-media:local'), flush=True)
    print('Aucun fournisseur réel ni override Traefik exécuté.', flush=True)
except Exception:
    if created:
        print(run('docker', 'logs', name), flush=True)
    raise
finally:
    if created:
        run('docker', 'rm', '-f', name)
    run('docker', 'volume', 'rm', volume)
    print('Conteneur et volume temporaires dédiés supprimés.', flush=True)

import asyncio
import copy
import hashlib
import ipaddress
import json
import re
import secrets
import time

from .cascade_probe import _CLEANUP_SCRIPT, _command
from .remote import ROOT, owner_id
from .types import NODE_IMAGE, InstallError, InstallSpec, _domain


_SCRIPT = r"""import hashlib,ipaddress,json,os,pathlib,socket,subprocess,sys,time
folder=pathlib.Path(sys.argv[1]); name,image,expected,owner=sys.argv[2:]
configuration=json.loads((folder/'config.json').read_text())
with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as listener:
 listener.bind(('127.0.0.1',0)); port=listener.getsockname()[1]
configuration['inbounds'][0]['port']=port
runtime=folder/'runtime.json'
with runtime.open('x') as output:
 os.chmod(runtime,0o600); json.dump(configuration,output)
environment={key:value for key,value in os.environ.items() if key.lower() not in {'http_proxy','https_proxy','all_proxy','no_proxy','ssl_cert_file','ssl_cert_dir','curl_ca_bundle'} }
process=None
def request(url,proxy='',payload=None,timeout=15):
 command=['curl','--disable','--silent','--show-error','--fail','--connect-timeout','8','--max-time',str(timeout),'--max-filesize','262144','--noproxy','','--proxy',proxy,'--write-out','%{http_code}']
 if not proxy: command+=['--ipv4']
 if payload is not None: command+=['--header','Content-Type: text/plain','--data-binary','@-']
 result=subprocess.run(command+[url],input=payload,env=environment,capture_output=True,timeout=timeout+3)
 code=result.stdout[-3:]; body=result.stdout[:-3]
 return body,code.decode(errors='replace'),result.returncode
def trace(proxy=''):
 body,status,code=request('https://www.cloudflare.com/cdn-cgi/trace',proxy)
 fields=dict(line.split('=',1) for line in body.decode(errors='replace').splitlines() if '=' in line)
 return str(ipaddress.ip_address(fields['ip'])) if code==0 and status=='200' else ''
try:
 expected=str(ipaddress.ip_address(expected)) if expected else trace()
 if not expected: raise ValueError('baseline')
 process=subprocess.Popen(['docker','run','--rm','--pull=never','--network','host','--name',name,'--label','io.solobot.remnawave.owner='+owner,'--entrypoint','xray','--volume',str(runtime)+':/etc/xray/config.json:ro',image,'run','-c','/etc/xray/config.json'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
 deadline=time.monotonic()+15
 while time.monotonic()<deadline:
  if process.poll() is not None: raise ValueError('runtime')
  try:
   with socket.create_connection(('127.0.0.1',port),timeout=.2) as connection:
    connection.sendall(b'\x05\x01\x00')
    if connection.recv(2)==b'\x05\x00': break
  except OSError: pass
  time.sleep(.1)
 else: raise ValueError('runtime')
 proxy='socks5h://127.0.0.1:'+str(port)
 body,status,code=request('https://cp.cloudflare.com/generate_204',proxy)
 if code or status!='204' or body: raise ValueError('health')
 observed=trace(proxy)
 if not observed or observed!=expected: raise ValueError('exit_ip')
 body,status,code=request('https://speed.cloudflare.com/__down?bytes=131072',proxy)
 if code or status!='200' or len(body)!=131072: raise ValueError('download')
 payload=(b'solobot-xhttp-uplink-check\n'*3000)[:65536]
 body,status,code=request('https://httpbin.org/post',proxy,payload,timeout=25)
 if code or status!='200': raise ValueError('upload')
 echo=json.loads(body).get('data','').encode()
 if len(echo)!=len(payload) or hashlib.sha256(echo).digest()!=hashlib.sha256(payload).digest(): raise ValueError('upload')
 print(json.dumps({'observed_exit_ip':observed,'https_verified':True,'download_bytes':131072,'upload_bytes':65536,'upload_sha256_verified':True}))
except (OSError,subprocess.SubprocessError,ValueError,KeyError,TypeError,AttributeError):
 print(json.dumps({'error':'connection'}))
finally:
 if process is not None and process.poll() is None:
  process.terminate()
  try: process.wait(timeout=5)
  except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)
"""


def _target(spec: InstallSpec, artifacts: dict) -> tuple[str, str]:
    """Привязывает проверку к текущему маршруту CDN."""
    cloud = artifacts.get("cloud") or {}
    try:
        endpoint = _domain(cloud["cname_target"])
        domain = _domain(spec.domain)
        if domain != _domain(spec.cdn_domain) or cloud.get("domain") != domain:
            raise ValueError
        for field in ("resource_id", "certificate_id", "origin_group_id"):
            if not isinstance(cloud.get(field), str) or not cloud[field]:
                raise ValueError
        path = artifacts["xhttp_path"]
        if not isinstance(path, str) or not re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)+", path):
            raise ValueError
        extra = artifacts["xhttp_extra"]
        if (
            not isinstance(extra, dict)
            or extra.get("uplinkHTTPMethod") != "GET"
            or extra.get("uplinkDataPlacement") != "header"
            or extra.get("mode") != "packet-up"
        ):
            raise ValueError
        for field in ("node_uuid", "inbound_uuid"):
            from .panel import _uuid

            _uuid(artifacts.get(field), "проверяемый объект CDN")
        values = [
            spec.transport,
            spec.address,
            domain,
            endpoint,
            spec.exit_ip,
            NODE_IMAGE,
            artifacts.get("profile_config"),
            artifacts["node_uuid"],
            artifacts["inbound_uuid"],
            path,
            extra,
            *[cloud[field] for field in ("resource_id", "certificate_id", "origin_group_id")],
        ]
        target = hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise InstallError("cdn_probe", "Не подтверждены текущие параметры проверки CDN", retryable=False) from None
    return endpoint, target


def verification_current(spec: InstallSpec, artifacts: dict) -> bool:
    """Проверяет готовность именно текущей конфигурации CDN."""
    if spec.transport != "cdn_yandex_v2":
        return False
    try:
        _, target = _target(spec, artifacts)
    except InstallError:
        return False
    proof = artifacts.get("cdn_verification") or {}
    return bool(
        artifacts.get("cloud", {}).get("ready") is True
        and proof.get("target") == target
        and proof.get("status") == "passed"
        and proof.get("https_verified") is True
        and proof.get("upload_sha256_verified") is True
        and proof.get("download_bytes") == 131072
        and proof.get("upload_bytes") == 65536
        and proof.get("probe_cleaned") is True
    )


def _client(spec: InstallSpec, artifacts: dict, probe_uuid: str) -> dict:
    """Собирает клиент с явными TLS и GET-заголовками."""
    endpoint, _ = _target(spec, artifacts)
    return {
        "log": {"loglevel": "none"},
        "inbounds": [{"listen": "127.0.0.1", "port": 0, "protocol": "socks", "settings": {"udp": False}}],
        "outbounds": [
            {
                "protocol": "vless",
                "settings": {
                    "vnext": [{"address": endpoint, "port": 443, "users": [{"id": probe_uuid, "encryption": "none"}]}]
                },
                "streamSettings": {
                    "network": "xhttp",
                    "security": "tls",
                    "tlsSettings": {
                        "serverName": spec.cdn_domain,
                        "fingerprint": "firefox",
                        "allowInsecure": False,
                        "alpn": ["h2", "http/1.1"],
                    },
                    "xhttpSettings": {
                        "mode": "packet-up",
                        "host": spec.cdn_domain,
                        "path": artifacts["xhttp_path"],
                        "extra": copy.deepcopy(artifacts["xhttp_extra"]),
                    },
                },
            }
        ],
    }


async def _check_client(remote, spec: InstallSpec, artifacts: dict, probe_uuid: str) -> dict:
    """Проверяет передачу данных и удаляет собственный клиент."""
    token = secrets.token_hex(12)
    folder = ROOT + "/.cascade-probe-" + token
    container = "solobot-cdn-probe-" + token
    owner = owner_id(spec)
    cleanup = _command(_CLEANUP_SCRIPT, ROOT, folder, container, owner)
    probe = _command(_SCRIPT, folder, container, NODE_IMAGE, spec.exit_ip, owner)
    command = (
        "set -eu\ncleanup() { "
        + cleanup
        + "; }\ntrap cleanup EXIT\ntrap 'exit 143' TERM\ntrap 'exit 130' INT HUP\n"
        + probe
    )
    try:
        await remote.write(folder + "/config.json", json.dumps(_client(spec, artifacts, probe_uuid)), mode=0o600)
        raw = await remote.run(command, step="cdn_probe", timeout=120, secret=True)
        try:
            result = json.loads(raw)
            observed = str(ipaddress.ip_address(result["observed_exit_ip"]))
            if (
                result.get("error")
                or result.get("https_verified") is not True
                or result.get("download_bytes") != 131072
                or result.get("upload_bytes") != 65536
                or result.get("upload_sha256_verified") is not True
                or spec.exit_ip
                and observed != str(ipaddress.ip_address(spec.exit_ip))
            ):
                raise ValueError
            return {
                **{
                    key: result[key]
                    for key in ("https_verified", "download_bytes", "upload_bytes", "upload_sha256_verified")
                },
                "observed_exit_ip": observed,
            }
        except (ValueError, TypeError, KeyError, AttributeError):
            raise InstallError(
                "cdn_probe", "Клиентская HTTPS-проверка CDN не прошла; проверьте сертификат, XHTTP и передачу данных"
            ) from None
    finally:
        task = asyncio.create_task(remote.run(cleanup, step="cdn_probe", timeout=60, secret=True))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
        except Exception:
            raise InstallError("cdn_probe", "Не удалось удалить временный клиент проверки CDN") from None


async def verify_cdn_chain(remote, spec: InstallSpec, artifacts: dict, panel, checkpoint, log) -> None:
    """Подтверждает CDN изолированным служебным подключением."""
    if spec.transport != "cdn_yandex_v2" or verification_current(spec, artifacts):
        return
    if not artifacts.get("cloud", {}).get("ready"):
        raise InstallError("cdn_probe", "Сначала дождитесь сертификата и готовности CDN")
    _, target = _target(spec, artifacts)
    proof = {"target": target, "status": "running"}
    artifacts["cdn_verification"] = proof
    await checkpoint(artifacts)
    await log("Проверка HTTPS и передачи данных через Яндекс CDN", stage="cdn")
    try:
        async with panel.probe_access(artifacts["inbound_uuid"], artifacts) as access:
            result = await _check_client(remote, spec, artifacts, access["uuid"])
        proof.update(result, status="passed", probe_cleaned=True, checked_at=time.time())
    except BaseException:
        proof["status"] = "failed"
        await checkpoint(artifacts)
        raise
    await checkpoint(artifacts)

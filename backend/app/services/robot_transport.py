"""AsyncSSH transport; all user parameters travel over JSON stdin."""
import asyncio
import json
from pathlib import Path
import shlex
from typing import Protocol
import asyncssh
from app.models.schemas import ROS_BRINGUP_SERVICES, RobotResourceMetrics

class RobotTransport(Protocol):
    is_connected: bool
    host: str | None
    tunneled_port: int | None
    async def connect(self, host: str, port: int = 22, username: str = 'jetauto', auth_mode: str = 'key', key_path: str | None = None, password: str | None = None) -> None: ...
    async def disconnect(self) -> None: ...
    async def open_local_tunnel(self, remote_port: int = 9090) -> int: ...
    async def run_supervisor_cmd(self, payload: dict) -> dict: ...
    async def sftp_put_atomic(self, local_path: Path | str, remote_path: str) -> None: ...
    async def sftp_get_atomic(self, remote_path: str, local_path: Path | str) -> None: ...
    async def remote_sha256(self, remote_path: str) -> str: ...
    async def read_remote_text(self, path: str) -> str: ...
    async def write_remote_text_atomic(self, path: str, text: str) -> None: ...
    async def list_remote_files(self, path: str) -> list[str]: ...
    async def ensure_remote_dir(self, path: str) -> None: ...
    async def delete_remote_file(self, path: str) -> None: ...
    async def capture_goal(self, path: str, topic: str, overwrite: bool) -> dict: ...
    async def probe_system_health(self) -> RobotResourceMetrics: ...
    async def ssh_zero_velocity(self, reason: str = 'estop') -> None: ...
    async def restart_ros_service(self, service_name: str = 'start_app_node.service') -> str: ...


def parse_meminfo_mib(raw: str) -> tuple[int, int]:
    fields = {line.split(':')[0]: int(line.split()[1]) // 1024 for line in raw.splitlines() if ':' in line}
    return fields.get('MemAvailable', 0), fields.get('SwapFree', 0)


class AsyncSSHTransport:
    def __init__(self, connect_fn=None):
        self._connect_fn = connect_fn or asyncssh.connect
        self._conn = None
        self._listener = None
        self.host = None
        self.tunneled_port = None

    @property
    def is_connected(self):
        return self._conn is not None and (not hasattr(self._conn, 'is_closed') or not self._conn.is_closed())

    async def connect(self, host, port=22, username='jetauto', auth_mode='key', key_path=None, password=None):
        await self.disconnect()
        options = dict(host=host, port=port, username=username, login_timeout=10, keepalive_interval=2, keepalive_count_max=2)
        if auth_mode == 'password':
            options.update(password=password, client_keys=[])
        elif key_path:
            options['client_keys'] = [key_path]
        self._conn = await self._connect_fn(**options)
        self.host = host

    async def disconnect(self):
        if self._listener is not None:
            self._listener.close()
            await self._listener.wait_closed()
            self._listener = None
        self.tunneled_port = None
        if self._conn is not None:
            conn, self._conn = self._conn, None
            conn.close()
            await conn.wait_closed()
        self.host = None

    async def open_local_tunnel(self, remote_port=9090):
        if self._listener is not None:
            self._listener.close()
            await self._listener.wait_closed()
        self._listener = await self._conn.forward_local_port('127.0.0.1', 0, '127.0.0.1', remote_port)
        self.tunneled_port = self._listener.get_port()
        return self.tunneled_port

    async def run_supervisor_cmd(self, payload: dict) -> dict:
        if not self.is_connected:
            raise ConnectionError('SSH disconnected')
        result = await self._conn.run('/usr/bin/python3 /home/jetauto/jetauto_studio_agent/job_supervisor.py', input=json.dumps(payload), check=False)
        try:
            response = json.loads(result.stdout or '')
        except (TypeError, ValueError) as exc:
            raise RuntimeError('Supervisor command failed') from exc
        if not isinstance(response, dict) or not isinstance(response.get('ok'), bool):
            raise RuntimeError('Supervisor command failed')
        return response

    async def _python(self, code, payload=None, ros_environment=False):
        if not self.is_connected:
            raise ConnectionError('SSH disconnected')
        command = '/usr/bin/python3 -c ' + shlex.quote(code)
        if ros_environment:
            command = '/bin/bash -lc ' + shlex.quote('source /opt/ros/melodic/setup.bash && ' + command)
        result = await self._conn.run(command, input=json.dumps(payload or {}), check=True)
        return result.stdout

    async def sftp_put_atomic(self, local_path, remote_path):
        async with self._conn.start_sftp_client() as sftp:
            await sftp.put(str(local_path), remote_path + '.part')
            await sftp.posix_rename(remote_path + '.part', remote_path)

    async def read_remote_text(self, path):
        async with self._conn.start_sftp_client() as sftp:
            async with sftp.open(path, 'r', encoding='utf-8') as stream:
                return await stream.read()

    async def write_remote_text_atomic(self, path, text):
        async with self._conn.start_sftp_client() as sftp:
            async with sftp.open(path + '.part', 'w', encoding='utf-8') as stream:
                await stream.write(text)
            await sftp.posix_rename(path + '.part', path)

    async def list_remote_files(self, path):
        async with self._conn.start_sftp_client() as sftp:
            return [name for name in await sftp.listdir(path) if name not in ('.', '..')]

    async def ensure_remote_dir(self, path):
        async with self._conn.start_sftp_client() as sftp:
            await sftp.makedirs(path, exist_ok=True)

    async def delete_remote_file(self, path):
        """BagSessionManager must commit a VERIFIED receipt before calling this."""
        async with self._conn.start_sftp_client() as sftp:
            await sftp.remove(path)

    async def capture_goal(self, path, topic, overwrite):
        # Keep raw RGB off the safety tunnel. Publish a complete file via link
        # (exclusive create) or replace, even when two captures race.
        code = """
import json, os, sys, tempfile
import rospy
from cv_bridge import CvBridge
from PIL import Image
from sensor_msgs.msg import Image as Frame
p = json.load(sys.stdin)
target = p['path']
directory = os.path.dirname(target)
if os.path.realpath(directory) != directory:
    raise ValueError('Unexpected goal directory')
rospy.init_node('studio_capture_goal', anonymous=True, disable_signals=True)
frame = rospy.wait_for_message(p['topic'], Frame, timeout=5.0)
if not 0 <= rospy.get_time() - frame.header.stamp.to_sec() <= 1:
    raise ValueError('Stale image')
image = Image.fromarray(CvBridge().imgmsg_to_cv2(frame, 'rgb8'))
with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
    tmp = f.name
try:
    image.save(tmp, format='PNG' if target.lower().endswith('.png') else 'JPEG')
    if p['overwrite']:
        os.replace(tmp, target)
    else:
        os.link(tmp, target)
    print(json.dumps(dict(width=image.width, height=image.height)))
except FileExistsError:
    print(json.dumps(dict(exists=True)))
finally:
    if os.path.exists(tmp):
        os.unlink(tmp)
"""
        result = json.loads(await self._python(code, dict(path=path, topic=topic, overwrite=overwrite),
                                               ros_environment=True))
        if result.get('exists'):
            raise FileExistsError(path)
        return result

    async def sftp_get_atomic(self, remote_path, local_path):
        target = Path(local_path)
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        part = Path(str(target) + '.part')
        async with self._conn.start_sftp_client() as sftp:
            await sftp.get(remote_path, str(part))
        await asyncio.to_thread(part.replace, target)

    async def remote_sha256(self, remote_path):
        code = "import sys,json,hashlib; p=json.load(sys.stdin); h=hashlib.sha256(); f=open(p['path'],'rb');\nfor b in iter(lambda:f.read(1048576),b''): h.update(b)\nprint(h.hexdigest())"
        digest = (await self._python(code, {'path': remote_path})).strip()
        if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            raise ValueError('Invalid remote digest')
        return digest

    async def probe_system_health(self):
        code = "import json,shutil,subprocess; m={l.split(':')[0]:int(l.split()[1])//1024 for l in open('/proc/meminfo')}; r={'mem_available_mib':m.get('MemAvailable',0),'swap_free_mib':m.get('SwapFree',0),'disk_free_mib':shutil.disk_usage('/home/jetauto').free//1048576,'wifi_ssid':None};\ntry: r['wifi_ssid']=subprocess.check_output(['iwgetid','-r'],timeout=2).decode().strip() or None\nexcept Exception: pass\nprint(json.dumps(r))"
        return RobotResourceMetrics.model_validate_json(await self._python(code))

    async def restart_ros_service(self, service_name='start_app_node.service'):
        if service_name not in ROS_BRINGUP_SERVICES:
            raise ValueError('Unapproved ROS bringup service')
        code = "import sys,json,subprocess; p=json.load(sys.stdin); subprocess.run(['sudo','-n','systemctl','restart','--',p['service_name']],check=True,timeout=30); print('ROS service restarted')"
        return (await self._python(code, {'service_name': service_name})).strip()

    async def ssh_zero_velocity(self, reason='estop'):
        code = "import sys,json,rospy; from std_msgs.msg import String; from geometry_msgs.msg import Twist; rospy.init_node('studio_emergency',anonymous=True,disable_signals=True); a=rospy.Publisher('/jetauto_studio/safety_cmd',String,queue_size=1,latch=True); b=rospy.Publisher('/jetauto_studio/cmd_vel_teleop',String,queue_size=1,latch=True); rospy.sleep(0.15); z=Twist(); a.publish(String(data=json.dumps({'command':'ESTOP','reason':json.load(sys.stdin)['reason']}))); b.publish(String(data=json.dumps({'v':z.linear.x,'w':z.angular.z,'session_epoch':0,'seq':0,'lease_id':''}))); rospy.sleep(0.1)"
        await self._python(code, {'reason': reason}, ros_environment=True)

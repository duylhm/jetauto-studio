"""ROS bridge JSON wire client with conservative camera freshness tracking."""
import asyncio
from collections import deque
import inspect
import json
import math
from pathlib import Path
import time
import uuid
import websockets
import yaml
from app.models.schemas import TopicHealthStatus

# Astra publishes CameraInfo with the RGB frame stamp. Keep raw pixels off
# the safety tunnel. The robot's inference watchdog still checks Image itself.
CAMERA = '/astra_cam/rgb/camera_info'
CAMERA_FALLBACK = '/depth_cam/rgb/camera_info'
PREFIX = '/jetauto_studio/'
MAX_CLOCK_SKEW_SEC = 0.05
TOPIC_TYPES = {
    PREFIX + 'safety_state': 'std_msgs/String',
    PREFIX + 'runner_status': 'std_msgs/String',
    '/odom': 'nav_msgs/Odometry',
    '/scan': 'sensor_msgs/LaserScan',
    '/waypoint': 'std_msgs/Float32MultiArray',
    CAMERA: 'sensor_msgs/CameraInfo',
    CAMERA_FALLBACK: 'sensor_msgs/CameraInfo',
}


def robot_stamp(data):
    """Return robot time in seconds. The Melodic gate publishes stamp_ms."""
    for key in ('stamp_ms', 'timestamp', 'stamp'):
        value = data.get(key)
        if isinstance(value, dict):
            secs, nsecs = value.get('secs'), value.get('nsecs', 0)
            if type(secs) is not int or type(nsecs) is not int or not 0 <= nsecs < 1_000_000_000:
                continue
            value = secs + nsecs / 1e9
        if type(value) in (int, float) and value > 0 and math.isfinite(value):
            return value / 1000 if key == 'stamp_ms' else value
    return None


class RosbridgeClient:
    def __init__(self, clock_fn=time.monotonic, wall_clock_fn=time.time, extrinsics_path: Path | None = None):
        self._clock = clock_fn
        self._wall_clock = wall_clock_fn
        self._ws = None
        self._reader = None
        self.is_connected = False
        self.latest_robot_safety_state = None
        self._callbacks = {}
        self._pending = {}
        self._arrivals = deque(maxlen=5)
        self._stamps = deque(maxlen=5)
        self._scan_samples = deque(maxlen=5)
        self._last_fresh = None
        self._last_stamp = None
        self._stagnant = False
        self._fault_pc_mono = None
        self._fault_robot_stamp = 0.0
        self._robot_clock_offset = 0.0
        self._active_camera_info = CAMERA
        self.frame_count = 0
        self._fallback_extrinsics = self._load_extrinsics(
            extrinsics_path if extrinsics_path is not None else
            Path(__file__).resolve().parents[1] / 'config' / 'robot_extrinsics.yaml')
        self._transforms = {}
        self._scan_frame = ''
        self._telemetry = {'odom': None, 'scan': None, 'waypoint': None,
                           'extrinsics': dict(self._fallback_extrinsics)}
        self._last_radar = float('-inf')
        self._state_version = 0
        self._state_changed = asyncio.Event()
        self._command_lock = asyncio.Lock()

    @staticmethod
    def _load_extrinsics(path):
        fallback = dict(dx=0.0, dy=0.0, yaw_offset_rad=0.0)
        try:
            data = yaml.safe_load(path.read_text(encoding='utf-8'))
            if isinstance(data, dict) and all(
                    type(data.get(k)) in (int, float) and math.isfinite(data[k]) for k in fallback):
                return {k: float(data[k]) for k in fallback}
        except (OSError, ValueError, yaml.YAMLError, OverflowError):
            pass
        return fallback

    def set_callbacks(self, on_safety_state=None, on_runner_status=None, on_telemetry=None, on_disconnect=None):
        self._callbacks = dict(safety_state=on_safety_state, runner_status=on_runner_status,
                               telemetry=on_telemetry, disconnect=on_disconnect)

    async def _emit(self, name, *args):
        callback = self._callbacks.get(name)
        if callback:
            result = callback(*args)
            if inspect.isawaitable(result):
                await result

    async def _send(self, packet):
        if not self.is_connected:
            raise ConnectionError('Rosbridge disconnected')
        await self._ws.send(json.dumps(packet, allow_nan=False))

    async def connect(self, url):
        await self.disconnect()
        self._arrivals.clear()
        self._stamps.clear()
        self._scan_samples.clear()
        self._last_stamp = self._last_fresh = None
        self._stagnant = False
        self.latest_robot_safety_state = None
        self._robot_clock_offset = 0.0
        self._active_camera_info = CAMERA
        self.frame_count = 0
        self._transforms.clear()
        self._scan_frame = ''
        self._telemetry.update(odom=None, scan=None, waypoint=None, extrinsics=dict(self._fallback_extrinsics))
        self._last_radar = float('-inf')
        # ROS1 Melodic rosbridge_server (Autobahn/Twisted on Python 2.7) drops frames
        # when permessage-deflate compression is negotiated by Python websockets.
        self._ws = await websockets.connect(url, open_timeout=5, max_size=16 * 1024 * 1024, compression=None)
        self.is_connected = True
        self._reader = asyncio.create_task(self._receive())
        try:
            for topic in (PREFIX + 'safety_state', '/odom', '/scan', '/waypoint', CAMERA, CAMERA_FALLBACK, PREFIX + 'runner_status'):
                subscription = {'op': 'subscribe', 'topic': topic, 'type': TOPIC_TYPES[topic], 'queue_length': 1,
                                'throttle_rate': 100 if topic in ('/odom', '/scan', '/waypoint') else 0}
                await self._send(subscription)
            await self._send({'op': 'subscribe', 'topic': '/tf', 'type': 'tf2_msgs/TFMessage',
                              'queue_length': 1, 'throttle_rate': 500})
            await self._send({'op': 'subscribe', 'topic': '/tf_static', 'type': 'tf2_msgs/TFMessage',
                              'queue_length': 10, 'throttle_rate': 0})
            for topic in (PREFIX + 'cmd_vel_teleop', PREFIX + 'safety_cmd'):
                await self._send({'op': 'advertise', 'topic': topic, 'type': 'std_msgs/String'})
        except Exception:
            await self.disconnect()
            raise

    async def disconnect(self):
        self.is_connected = False
        reader, self._reader = self._reader, None
        if reader and reader is not asyncio.current_task():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if self._ws:
            await self._ws.close()
            self._ws = None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionError('Rosbridge disconnected'))
        self._pending.clear()

    async def publish_teleop(self, v, w, session_epoch, seq, lease_id):
        await self._publish(PREFIX + 'cmd_vel_teleop', dict(v=v, w=w, session_epoch=session_epoch, seq=seq, lease_id=lease_id))

    async def publish_safety_cmd(self, command, **fields):
        await self._publish(PREFIX + 'safety_cmd', dict(command=command, **fields))

    async def _publish(self, topic, data):
        await self._send({'op': 'publish', 'topic': topic, 'msg': {'data': json.dumps(data, allow_nan=False)}})

    async def query_cmd_vel_publishers(self):
        return await self._query_rosapi('publishers', {'topic': '/jetauto_controller/cmd_vel'})

    async def query_nodes(self):
        return await self._query_rosapi('nodes', {})

    async def query_topics(self):
        return await self._query_rosapi('topics', {})

    async def query_robot_time(self):
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send({'op': 'call_service', 'service': '/rosapi/get_time', 'id': request_id, 'args': {}})
            packet = await asyncio.wait_for(future, 5)
            t = packet.get('values', {}).get('time')
            if isinstance(t, dict) and type(t.get('secs')) is int and type(t.get('nsecs')) is int:
                return t['secs'] + t['nsecs'] / 1e9
        except Exception:
            return None
        finally:
            self._pending.pop(request_id, None)
        return None

    def sync_clock_offset(self, robot_wall_sec):
        if type(robot_wall_sec) in (int, float) and math.isfinite(robot_wall_sec) and robot_wall_sec > 0:
            offset = float(robot_wall_sec) - float(self._wall_clock())
            if abs(offset) > MAX_CLOCK_SKEW_SEC:
                self._robot_clock_offset = offset

    async def _query_rosapi(self, name, args):
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send({'op': 'call_service', 'service': '/rosapi/' + name, 'id': request_id,
                              'args': args})
            packet = await asyncio.wait_for(future, 5)
            if not packet.get('result', True) or not isinstance(packet.get('values', {}).get(name), list):
                raise ConnectionError('ROS audit unavailable')
            return packet['values'][name]
        finally:
            self._pending.pop(request_id, None)

    async def wait_for_safety_state(self, timeout=2.0):
        async def wait():
            while self.latest_robot_safety_state is None:
                self._state_changed.clear()
                if not self.is_connected:
                    raise ConnectionError('Rosbridge disconnected')
                await self._state_changed.wait()
            return self.latest_robot_safety_state
        return await asyncio.wait_for(wait(), timeout)

    async def command_and_wait(self, command, expected_state, timeout=2.0, *, before_send=None, **fields):
        async with self._command_lock:
            version = self._state_version
            # Synchronous revalidation after queuing. ESTOP bypasses this lock.
            if before_send:
                before_send()
            prior_ts = robot_stamp(self.latest_robot_safety_state or {})
            await self.publish_safety_cmd(command, **fields)

            async def wait():
                while True:
                    data = self.latest_robot_safety_state
                    if self._state_version > version and data:
                        stamp = robot_stamp(data)
                        ordered = prior_ts is None or (stamp is not None and stamp > prior_ts)
                        if (ordered and data.get('state') == expected_state
                            and ('config_revision' not in fields or data.get('config_revision') == fields['config_revision'])
                            and ('trial_id' not in fields or data.get('active_trial_id') == fields['trial_id'])
                            and ('generation_id' not in fields or data.get('generation_id') == fields['generation_id'])
                            and ('session_epoch' not in fields or data.get('session_epoch') == fields['session_epoch'])):
                            return data
                        if ordered and data.get('state') in ('ESTOP_LATCHED', 'FAULT_LOCKED'):
                            raise RuntimeError('Robot rejected safety transition')
                    self._state_changed.clear()
                    if not self.is_connected:
                        raise ConnectionError('Rosbridge disconnected')
                    await self._state_changed.wait()
            return await asyncio.wait_for(wait(), timeout)

    def mark_camera_fault(self, robot_stamp=None):
        # A buffered pre-fault capture can arrive after the PC saw the fault.
        # Preserve the capture floor across repeated runner and gate reports.
        self._fault_pc_mono = self._clock()
        if type(robot_stamp) not in (int, float) or not math.isfinite(robot_stamp) or robot_stamp <= 0:
            robot_stamp = self._wall_clock() + MAX_CLOCK_SKEW_SEC
        self._fault_robot_stamp = max(self._fault_robot_stamp, self._last_stamp or 0.0,
                                      robot_stamp)
        self._arrivals.clear()
        self._stamps.clear()
        self._last_fresh = None

    def get_camera_health(self):
        if self._last_fresh is None:
            return TopicHealthStatus(topic=CAMERA, hz=0.0, age_sec=1e9, status='fault')
        now = self._clock()
        age = max(0.0, now - self._last_fresh)
        # Measure completed intervals on both clocks. Allow one more interval
        # for the next frame before counting silence against the delivery rate.
        capture = self._stamps[-1] - self._stamps[0]
        delivery = self._arrivals[-1] - self._arrivals[0]
        count = len(self._arrivals)
        hz = 0.0
        if capture > 0 and delivery > 0 and now >= self._arrivals[-1]:
            hz = min((count - 1) / max(capture, delivery), count / (now - self._arrivals[0]))
            # ROS epoch stamps lose sub-microsecond precision as floats.
            hz = round(hz, 5)
        recovering = self._fault_pc_mono is not None and count < self._arrivals.maxlen
        if recovering or age > 1 or self._stagnant or not self.is_connected:
            status = 'fault'
        else:
            status = 'healthy' if hz >= 10 else 'warn' if hz >= 5 else 'fault'
        return TopicHealthStatus(topic=CAMERA, hz=hz if age <= 1 else 0.0, age_sec=age, status=status)

    @staticmethod
    def _stamp(msg):
        stamp = msg.get('header', {}).get('stamp', {})
        return stamp.get('secs', 0) + stamp.get('nsecs', 0) / 1e9

    def _observe_camera(self, msg):
        self.frame_count += 1
        self._stagnant = True
        stamp = self._stamp(msg)
        if not math.isfinite(stamp) or stamp <= 0 or (self._last_stamp is not None and stamp <= self._last_stamp):
            return
        # ROS header.stamp uses wall time. Carry the delay at receipt forward
        # on the monotonic clock so later wall-clock jumps cannot refresh it.
        arrival = self._clock()
        if self._fault_pc_mono is not None and (
                arrival <= self._fault_pc_mono or stamp <= self._fault_robot_stamp):
            return
        delay = (self._wall_clock() + self._robot_clock_offset) - stamp
        if not math.isfinite(delay) or delay < -MAX_CLOCK_SKEW_SEC:
            return
        self._stagnant = False
        self._last_stamp = stamp
        self._last_fresh = arrival - max(0.0, delay)
        self._arrivals.append(arrival)
        self._stamps.append(stamp)

    async def _receive(self):
        try:
            async for raw in self._ws:
                try:
                    packet = json.loads(raw)
                    if not isinstance(packet, dict):
                        continue
                    if packet.get('op') == 'service_response':
                        future = self._pending.get(packet.get('id'))
                        if future and not future.done():
                            future.set_result(packet)
                        continue
                    topic, msg = packet.get('topic'), packet.get('msg', {})
                    if topic == CAMERA:
                        self._active_camera_info = CAMERA
                        self._observe_camera(msg)
                    elif topic == CAMERA_FALLBACK and (self._active_camera_info == CAMERA_FALLBACK or self.frame_count == 0):
                        self._active_camera_info = CAMERA_FALLBACK
                        self._observe_camera(msg)
                    elif topic in (PREFIX + 'safety_state', PREFIX + 'runner_status'):
                        data = json.loads(msg['data'])
                        if topic.endswith('safety_state'):
                            self.latest_robot_safety_state = data
                            self._state_version += 1
                            self._state_changed.set()
                            await self._emit('safety_state', data)
                        else:
                            await self._emit('runner_status', data)
                    elif topic in ('/odom', '/scan', '/waypoint', '/tf', '/tf_static'):
                        await self._radar(topic, msg)
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
        except (websockets.ConnectionClosed, OSError):
            pass
        finally:
            self.is_connected = False
            self._state_changed.set()
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionError('Rosbridge disconnected'))
            await self._emit('disconnect')

    def get_topic_health(self, topic):
        if topic != '/scan' or len(self._scan_samples) < 2 or not self.is_connected:
            return None
        first, start = self._scan_samples[0]
        last, end = self._scan_samples[-1]
        now = self._clock()
        count = len(self._scan_samples)
        hz = min((count - 1) / max(end - start, last - first), count / max(now - first, 1e-9))
        age = max(now - last, self._wall_clock() - end)
        return TopicHealthStatus(topic=topic, hz=round(hz, 5), age_sec=age,
                                 status='healthy' if hz >= 5 and age <= 1 else 'fault')

    def _observe_transforms(self, msg):
        for item in msg.get('transforms', []):
            try:
                parent = item['header']['frame_id'].lstrip('/')
                child = item['child_frame_id'].lstrip('/')
                t, q = item['transform']['translation'], item['transform']['rotation']
                values = [t[k] for k in ('x', 'y', 'z')] + [q[k] for k in ('x', 'y', 'z', 'w')]
                if (not parent or not child or parent == child
                        or not all(type(v) in (int, float) and math.isfinite(v) for v in values)):
                    continue
                yaw = math.atan2(2*(q['w']*q['z'] + q['x']*q['y']), 1-2*(q['y']**2 + q['z']**2))
                self._transforms[parent, child] = (t['x'], t['y'], yaw)
            except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
                continue

    def _find_laser_transform(self, frame):
        # A ROS parent->child transform maps child coordinates into parent.
        graph = {}
        for (parent, child), (x, y, yaw) in self._transforms.items():
            graph.setdefault(parent, []).append((child, x, y, yaw))
            c, s = math.cos(yaw), math.sin(yaw)
            graph.setdefault(child, []).append((parent, -c*x-s*y, s*x-c*y, -yaw))
        pending, visited = deque([('base_link', 0.0, 0.0, 0.0)]), {'base_link'}
        while pending:
            current, x, y, yaw = pending.popleft()
            if current == frame:
                return dict(dx=x, dy=y, yaw_offset_rad=yaw)
            for child, tx, ty, angle in graph.get(current, []):
                if child in visited:
                    continue
                c, s = math.cos(yaw), math.sin(yaw)
                dx, dy = x + c*tx - s*ty, y + s*tx + c*ty
                theta = math.atan2(math.sin(yaw+angle), math.cos(yaw+angle))
                if all(math.isfinite(v) for v in (dx, dy, theta)):
                    visited.add(child)
                    pending.append((child, dx, dy, theta))
        return None

    def _resolve_laser_extrinsics(self, scan_frame_id: str):
        return self._find_laser_transform(scan_frame_id.lstrip('/')) or dict(self._fallback_extrinsics)

    def _refresh_extrinsics(self):
        frame = self._scan_frame
        if not frame:
            frame = next((name for name in ('lidar_frame', 'laser_frame', 'laser', 'base_laser_link')
                          if self._find_laser_transform(name) is not None), '')
        self._telemetry['extrinsics'] = self._resolve_laser_extrinsics(frame)

    async def _radar(self, topic, msg):
        if topic in ('/tf', '/tf_static'):
            self._observe_transforms(msg)
            self._refresh_extrinsics()
        elif topic == '/odom':
            pose, twist = msg['pose']['pose'], msg['twist']['twist']
            q = pose['orientation']
            self._telemetry['odom'] = dict(x=pose['position']['x'], y=pose['position']['y'],
                yaw_rad=math.atan2(2*(q['w']*q['z']+q['x']*q['y']), 1-2*(q['y']**2+q['z']**2)),
                vx=twist['linear']['x'], wz=twist['angular']['z'], stamp_sec=self._stamp(msg))
        elif topic == '/scan':
            self._scan_frame = msg['header'].get('frame_id', '').lstrip('/')
            self._refresh_extrinsics()
            stamp = self._stamp(msg)
            if (not math.isfinite(stamp) or stamp <= 0 or stamp > self._wall_clock() + MAX_CLOCK_SKEW_SEC
                    or (self._scan_samples and stamp <= self._scan_samples[-1][1])):
                self._scan_samples.clear()
            else:
                self._scan_samples.append((self._clock(), stamp))
            self._telemetry['scan'] = {k: msg[k] for k in ('angle_min', 'angle_max', 'angle_increment', 'range_min', 'range_max')}
            self._telemetry['scan'].update(frame_id=msg['header'].get('frame_id', ''), stamp_sec=self._stamp(msg),
                ranges=[r if isinstance(r, (int, float)) and math.isfinite(r) and 0 < r and msg['range_min'] <= r <= msg['range_max'] else None for r in msg['ranges']])
        else:
            data = json.loads(msg['data']) if 'data' in msg else msg
            stamp_ms = data.get('stamp_ms', int(data.get('obs_stamp', 0) * 1000))
            self._telemetry['waypoint'] = {key: data[key] for key in ('dx', 'dy', 'hx', 'hy', 'trial_id', 'generation_id')}
            # obs_stamp is ROS wall time; robot expiry_mono is not comparable to PC monotonic time.
            self._telemetry['waypoint'].update(stamp_ms=stamp_ms, expiry_ms=data.get('expiry_ms', stamp_ms + 1000))
        now = self._clock()
        if now - self._last_radar >= .1:
            self._last_radar = now
            await self._emit('telemetry', {'type': 'telemetry.radar', **self._telemetry})

"""Shared ViNT loading and observation freshness; ROS/Torch stay runtime-only."""
import math
import os
import sys

try:
    from .safety_constants import CAMERA_MAX_AGE_SEC
except ImportError:
    from safety_constants import CAMERA_MAX_AGE_SEC


class FreshnessGuard:
    def __init__(self, max_age_sec=CAMERA_MAX_AGE_SEC):
        if not math.isfinite(max_age_sec) or not 0 < max_age_sec <= CAMERA_MAX_AGE_SEC:
            raise ValueError("Invalid observation age limit")
        self.max_age_sec = max_age_sec
        self.last_header_stamp_sec = 0.0
        self.last_arrival_mono = None
        self.fault_reason = ""

    def record_observation(self, header_stamp_sec, arrival_mono):
        if (not math.isfinite(header_stamp_sec) or header_stamp_sec <= 0 or
                not math.isfinite(arrival_mono) or
                header_stamp_sec <= self.last_header_stamp_sec or
                (self.last_arrival_mono is not None and arrival_mono < self.last_arrival_mono)):
            self.fault_reason = "stagnant or invalid observation stamp"
            return False
        self.last_header_stamp_sec = header_stamp_sec
        self.last_arrival_mono = arrival_mono
        return not self.fault_reason

    def validate_post_inference(self, obs_header_stamp, obs_arrival_mono, now_mono):
        # Check selected frame's age even when newer frames arrived during inference.
        if not all(math.isfinite(x) for x in (obs_header_stamp, obs_arrival_mono, now_mono)):
            return False, "invalid observation time"
        age = now_mono - obs_arrival_mono
        if age > self.max_age_sec:
            return False, "stale observation after inference"
        if age < 0 or obs_header_stamp <= 0:
            return False, "invalid observation time"
        if self.fault_reason:
            return False, self.fault_reason
        if self.last_arrival_mono is None or obs_header_stamp > self.last_header_stamp_sec:
            return False, "unrecorded observation"
        return True, "fresh"


def deployment_paths():
    root = os.environ.get("VINT_DEPLOY_DIR")
    if not root or not root.strip() or not os.path.isdir(root):
        raise RuntimeError("VINT_DEPLOY_DIR must name an existing deployment directory")
    root = os.path.abspath(root)
    return dict(root=root, src=os.path.join(root, "src"),
                robot=os.path.join(root, "config", "robot.yaml"),
                models=os.path.join(root, "config", "models.yaml"),
                topomaps=os.path.join(root, "topomaps", "images"))


def load_model_config(model_name):
    import yaml
    paths = deployment_paths()
    with open(paths["models"]) as stream:
        registry = yaml.safe_load(stream)
    entry = registry[model_name]
    with open(os.path.join(paths["root"], entry["config_path"])) as stream:
        config = yaml.safe_load(stream)
    if config["model_type"] == "nomad":
        raise ValueError("nomad is unsupported by the ViNT short horizon runner")
    return config, os.path.join(paths["root"], entry["ckpt_path"])


def resolve_goal_path(filename):
    root = os.path.realpath(deployment_paths()["topomaps"])
    path = os.path.realpath(os.path.join(root, filename))
    if os.path.commonpath([root, path]) != root:
        raise ValueError("Goal must be inside topomaps/images")
    return path


def load_vint(model_name, waypoint=2):
    """Load existing deployment utilities without imposing Torch on safety nodes."""
    config, checkpoint = load_model_config(model_name)
    sys.path.insert(0, deployment_paths()["src"])
    import torch
    from utils import load_model, transform_images
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model = load_model(checkpoint, config, device)
    model.eval()

    def infer(context, goal):
        with torch.no_grad():
            obs = transform_images(context, config["image_size"], center_crop=False).to(device)
            target = transform_images(goal, config["image_size"], center_crop=False).to(device)
            distances, waypoints = model(obs, target)
            trajectory = waypoints[0].detach().cpu().numpy()
            dist_val = float(distances[0].detach().cpu().numpy().reshape(-1)[0])
            return dict(waypoint=trajectory[waypoint].tolist(), distance=dist_val)
    return config, infer


def capture_goal(image, filename):
    if not filename.lower().endswith(".png"):
        raise ValueError("Capture goal requires a PNG filename")
    path = os.path.join(deployment_paths()["root"], filename)
    # Exclusive creation protects existing goals. PIL accepts file objects.
    with open(path, "xb") as stream:
        image.save(stream, format="PNG")
    return path

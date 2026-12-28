import os
import re
import yaml
from pathlib import Path


class ConfigError(Exception):
    pass


def _substitute_env_vars(value: str) -> str:
    """Replace ${VAR_NAME} (or ${VAR_NAME:-default}) with environment variable values."""
    pattern = re.compile(r'\$\{([^}]+)\}')

    def replace(match):
        expr = match.group(1)
        if ":-" in expr:
            var_name, default = expr.split(":-", 1)
            val = os.environ.get(var_name)
            return default if val is None else val
        val = os.environ.get(expr)
        if val is None:
            raise ConfigError(f"Environment variable '{expr}' not set (referenced in config.yaml)")
        return val

    return pattern.sub(replace, value)


def _substitute_in_obj(obj):
    """Recursively substitute env vars in all string values."""
    if isinstance(obj, str):
        return _substitute_env_vars(obj)
    if isinstance(obj, dict):
        return {k: _substitute_in_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_substitute_in_obj(item) for item in obj]
    return obj


def parse_hosts(raw) -> list[dict[str, str]]:
    """
    Parse hosts from either a YAML list of dicts or a comma/semicolon-separated string.
    Accepted string items: "Name:+39 3331234567" or "+39 3331234567".
    """
    if isinstance(raw, list):
        return [h for h in raw if isinstance(h, dict) and (h.get("phone") or "").strip()]
    if not isinstance(raw, str):
        return []
    hosts: list[dict[str, str]] = []
    for idx, chunk in enumerate(re.split(r"[,;]", raw), start=1):
        entry = chunk.strip()
        if not entry:
            continue
        if ":" in entry:
            left, right = (part.strip() for part in entry.split(":", 1))
            if left and right:
                if left.startswith("+") or left[0].isdigit():
                    phone, name = left, right
                else:
                    name, phone = left, right
            else:
                phone = left or right
                name = f"Host {idx}"
        else:
            phone = entry
            name = f"Host {idx}"
        if phone:
            hosts.append({"phone": phone, "name": name})
    return hosts


def load_config(path: Path = None) -> dict:
    if path is None:
        path = Path("config.yaml")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"Config file not found: {path}")

    raw = yaml.safe_load(text)
    config = _substitute_in_obj(raw)
    if isinstance(config, dict) and "hosts" in config:
        config["hosts"] = parse_hosts(config["hosts"])
    return config

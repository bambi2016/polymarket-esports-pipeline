"""配置加载模块"""
import os
import yaml
from pathlib import Path
from typing import Any, Dict


def load_config(config_path: str = None) -> Dict[str, Any]:
    """加载配置文件，支持环境变量替换"""
    if config_path is None:
        config_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            "config", "config.yaml"
        )

    with open(config_path, "r", encoding="utf-8") as f:
        content = f.read()

    # 替换环境变量 ${VAR_NAME}
    import re
    env_pattern = re.compile(r'\$\{([^}]+)\}')

    def replace_env(match):
        env_var = match.group(1)
        return os.environ.get(env_var, "")

    content = env_pattern.sub(replace_env, content)
    config = yaml.safe_load(content)
    return config


config = load_config()
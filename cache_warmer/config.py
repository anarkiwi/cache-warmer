import dataclasses

import yaml


@dataclasses.dataclass
class ScheduleConfig:
    timezone: str
    window_start: str
    window_end: str


@dataclasses.dataclass
class AcngConfig:
    url: str
    matrix: list = dataclasses.field(default_factory=list)
    extras_dir: str = "/config/acng-extras"


@dataclasses.dataclass
class ProxpiConfig:
    url: str
    cache_dir: str
    workers: int = 8


@dataclasses.dataclass
class DockerRegistryConfig:
    url: str
    cache_dir: str
    exclude_prefixes: list[str] = dataclasses.field(
        default_factory=lambda: ["tactira/"]
    )
    hot_tags: list[str] = dataclasses.field(default_factory=list)
    platforms: list[str] = dataclasses.field(default_factory=lambda: ["linux/amd64"])
    layer_budget_bytes: int = 0


@dataclasses.dataclass
class WindowsUpdateConfig:
    url: str
    budget_bytes: int = 0
    timeout_seconds: int = 600
    msrt_x64: bool = False
    seeds: list[dict] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Config:
    schedule: ScheduleConfig
    apt_cacher_ng: AcngConfig
    proxpi: ProxpiConfig
    docker_registry: DockerRegistryConfig | None = None
    demand_file: str | None = None
    windows_update: WindowsUpdateConfig | None = None


def load(path: str) -> Config:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    dr = data.get("docker_registry")
    windows = data.get("windows_update")
    return Config(
        schedule=ScheduleConfig(**data["schedule"]),
        apt_cacher_ng=AcngConfig(**data["apt_cacher_ng"]),
        proxpi=ProxpiConfig(**data["proxpi"]),
        docker_registry=DockerRegistryConfig(**dr) if dr else None,
        demand_file=data.get("demand_file"),
        windows_update=WindowsUpdateConfig(**windows) if windows else None,
    )

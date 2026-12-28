"""The rig from the terraform outputs and provisioning."""

import ipaddress
import json
import shlex
import subprocess
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from rig.ssh import RIG_DIR, Host, SshClient, SshError


@dataclass(frozen=True)
class Rig:
    server: Host
    loaders: tuple[Host, ...]
    server_type: str
    loader_type: str
    image: str
    key_file: Path
    placement_policy: str = ""
    zone: str = ""
    db: Host | None = None
    db_type: str = ""

    @property
    def hosts(self) -> list[Host]:
        return [self.server, *self.loaders, *([self.db] if self.db is not None else [])]

    def ssh(self) -> SshClient:
        return SshClient(self.key_file)


def from_terraform(tf_dir: Path) -> Rig:
    """Read the rig from `terraform output -json`."""
    proc = subprocess.run(["terraform", f"-chdir={tf_dir}", "output", "-json"], capture_output=True, text=True, check=False)
    outputs = json.loads(proc.stdout or "{}") if proc.returncode == 0 else {}
    if "server_public_ip" not in outputs:
        raise RuntimeError("no rig: terraform has no outputs; run 'make up' first")
    value = {name: item["value"] for name, item in outputs.items()}
    key_file = tf_dir / value["key_file"]
    if not key_file.is_file():
        raise RuntimeError(f"no rig: {key_file} is missing; run 'make up' first")
    loaders = tuple(
        Host(f"loader-{i}", public_ip, private_ip)
        for i, (public_ip, private_ip) in enumerate(zip(value["loader_public_ips"], value["loader_private_ips"]), start=1)
    )
    db_public = value.get("db_public_ip") or ""
    db_private = value.get("db_private_ip") or ""
    db = Host("db", db_public, db_private) if db_public and db_private else None
    db_type = (value.get("db_machine_type") or "") if db is not None else ""
    return Rig(
        server=Host("server", value["server_public_ip"], value["server_private_ip"]),
        loaders=loaders,
        server_type=value["server_machine_type"],
        loader_type=value["loader_machine_type"],
        image=value["image"],
        key_file=key_file,
        placement_policy=value.get("placement_policy", ""),
        zone=value.get("zone", ""),
        db=db,
        db_type=db_type,
    )


def _gcloud_json(project: str, args: list[str]) -> object:
    proc = subprocess.run(["gcloud", f"--project={project}", *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"gcloud failed: {detail}")
    return json.loads(proc.stdout)


def _fetch_operator_ipv4() -> str:
    request = urllib.request.Request("https://api.ipify.org", headers={"User-Agent": "rapira-benchmarks"})
    with urllib.request.urlopen(request, timeout=10) as response:
        text = response.read().decode("ascii").strip()
    return str(ipaddress.IPv4Address(text))


def check_quota_and_write_tfvars(
    *,
    tf_dir: Path,
    project: str,
    region: str,
    zone: str,
    rig_name: str,
    server_type: str,
    loader_type: str,
    loader_count: int,
    enable_db: bool,
    db_type: str,
    ttl_minutes: int,
    image: str = "",
) -> Path:
    """Validate regional CPU quota and atomically write terraform/rig.auto.tfvars.json."""
    wanted = [(server_type, 1), (loader_type, loader_count)]
    if enable_db:
        wanted.append((db_type, 1))
    cpus_by_type: dict[str, int] = {}
    for machine_type, _ in wanted:
        if machine_type in cpus_by_type:
            continue
        doc = _gcloud_json(project, ["compute", "machine-types", "describe", machine_type, f"--zone={zone}", "--format=json(guestCpus)"])
        guest_cpus = int(doc["guestCpus"])
        if guest_cpus < 1:
            raise ValueError(f"unknown machine type {machine_type} in {zone}")
        cpus_by_type[machine_type] = guest_cpus

    region_doc = _gcloud_json(project, ["compute", "regions", "describe", region, "--format=json(quotas)"])
    available = {item["metric"]: int(item["limit"] - item["usage"]) for item in region_doc.get("quotas", [])}
    need: dict[str, int] = {}
    for machine_type, count in wanted:
        family_metric = machine_type.split("-", 1)[0].upper() + "_CPUS"
        pool = family_metric if family_metric in available else "CPUS"
        need[pool] = need.get(pool, 0) + cpus_by_type[machine_type] * count
    for metric, required in need.items():
        if metric not in available:
            raise RuntimeError(f"could not read {metric} quota in {region}")
        if required > available[metric]:
            raise RuntimeError(f"the rig needs {required} vCPUs in {metric}, {available[metric]} available in {region}")

    ip = _fetch_operator_ipv4()
    tfvars: dict[str, object] = {
        "project_id": project,
        "region": region,
        "zone": zone,
        "rig_name": rig_name,
        "server_machine_type": server_type,
        "loader_machine_type": loader_type,
        "loader_count": loader_count,
        "enable_db": enable_db,
        "db_machine_type": db_type,
        "ttl_minutes": ttl_minutes,
        "ssh_cidr": f"{ip}/32",
    }
    if image:
        tfvars["image"] = image
    out_path = tf_dir / "rig.auto.tfvars.json"
    tmp_path = tf_dir / ".rig.auto.tfvars.json.tmp"
    try:
        tmp_path.write_text(json.dumps(tfvars, indent=2) + "\n")
        tmp_path.replace(out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    stale = tf_dir / "rig.auto.tfvars"
    stale.unlink(missing_ok=True)
    return out_path


def stage_pgo_profile(server: Host, pgo_profile: Path, client: SshClient) -> str:
    """Copy a local PGO profdata file and optional sibling pgo.json to the server."""
    if not pgo_profile.is_file():
        raise ValueError(f"PGO_PROFILE {pgo_profile} does not exist")
    resolved = pgo_profile.resolve()
    client.run(server, "rm -rf pgo-profile && mkdir -p pgo-profile")
    client.copy_to(server, resolved, "pgo-profile/merged.profdata")
    sibling = resolved.with_name("pgo.json")
    if sibling.is_file():
        client.copy_to(server, sibling, "pgo-profile/pgo.json")
    return "pgo-profile/merged.profdata"


def provision(
    rig: Rig,
    *,
    server_env: dict[str, str],
    nightly_dir: Path | None = None,
    base_dir: Path | None = None,
    pgo_profile: Path | None = None,
    client: SshClient | None = None,
) -> None:
    """Prepare every box, stage the tree, and run the provisioning scripts in parallel."""
    if pgo_profile is not None and not pgo_profile.is_file():
        raise ValueError(f"PGO_PROFILE {pgo_profile} does not exist")
    ssh_client = client if client is not None else rig.ssh()
    for host in rig.hosts:
        ssh_client.wait_ssh(host)
    wait_boot = "if command -v cloud-init >/dev/null; then sudo cloud-init status --wait >/dev/null; fi"
    for result in ssh_client.run_many([(host, wait_boot) for host in rig.hosts]):
        if isinstance(result, SshError):
            raise result
    ssh_client.stage_tree(rig.hosts)
    if nightly_dir is not None:
        ssh_client.run(rig.server, "rm -rf nightly")
        ssh_client.copy_to(rig.server, nightly_dir, "nightly")
        server_env = {**server_env, "NIGHTLY_DIR": "nightly"}
    if base_dir is not None:
        ssh_client.run(rig.server, "rm -rf base")
        ssh_client.copy_to(rig.server, base_dir, "base")
        server_env = {**server_env, "BASE_DIR": "base"}
    if pgo_profile is not None:
        server_env = {**server_env, "PGO_PROFILE": stage_pgo_profile(rig.server, pgo_profile, ssh_client)}
    print(f"==> provisioning {len(rig.hosts)} boxes")
    env = " ".join(f"{name}={shlex.quote(value)}" for name, value in server_env.items())
    jobs = [(rig.server, f"{env} bash {RIG_DIR}/box/provision-server.sh")]
    jobs += [(loader, f"bash {RIG_DIR}/box/provision-loader.sh") for loader in rig.loaders]
    if rig.db is not None:
        jobs.append((rig.db, f"bash {RIG_DIR}/box/provision-db.sh"))
    failed = [result for result in ssh_client.run_many(jobs) if isinstance(result, SshError)]
    if failed:
        raise SshError("provisioning failed; the rig still bills, fix and rerun 'make provision' or run 'make down'\n" + "\n".join(str(exc) for exc in failed))
